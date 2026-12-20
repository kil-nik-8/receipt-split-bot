import hashlib
import hmac
from io import BytesIO
import json
from pathlib import Path
import tempfile
from time import time
import unittest
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

from aiohttp.test_utils import AioHTTPTestCase
from PIL import Image

from receiptbot.store import Store
from receiptbot.types import Item, Receipt
from receiptbot.v2_api import CollectorAPI

BOT_TOKEN = "123456:TEST_TOKEN_SECRET_VALUE"


def sign_init_data(user: dict, *, start_param: str = "", auth_date: int | None = None) -> str:
    fields = {
        "auth_date": str(int(time()) if auth_date is None else auth_date),
        "user": json.dumps(user, separators=(",", ":"), ensure_ascii=False),
    }
    if start_param:
        fields["start_param"] = start_param
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.digest(b"WebAppData", BOT_TOKEN.encode("utf-8"), "sha256")
    fields["hash"] = hmac.digest(secret, check.encode("utf-8"), "sha256").hex()
    return urlencode(fields)


def png_bytes() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (120, 180), "white").save(buf, "PNG")
    return buf.getvalue()


class TestCollectorV2API(AioHTTPTestCase):
    async def get_application(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "collector.sqlite3")
        self.scanner = Mock()
        self.scanner.scan_smart.return_value = Receipt(
            items=[
                Item("Стейк", 159000, note="medium"),
                Item("Пиво", 110000, 2, 55000),
            ],
            total=269000,
            qr_total=269000,
            receipt_id=hashlib.sha256(b"test-receipt").hexdigest(),
            title="Frank By Basta",
            source="fns",
            dropped=(Item("Стол", 4300),),
        )
        self.notify = AsyncMock()
        self.send_dm = AsyncMock()
        self.api = CollectorAPI(
            self.store,
            self.scanner,
            BOT_TOKEN,
            bot_username="collector_v2_bot",
            photo_dir=Path(self.tmp.name) / "photos",
            notify_chat=self.notify,
            send_dm=self.send_dm,
        )
        return self.api.build_web_app()

    async def tearDownAsync(self):
        await super().tearDownAsync()
        self.store.close()
        self.tmp.cleanup()

    async def _login(self, uid: int, name: str, launch: str = ""):
        init = sign_init_data({"id": uid, "first_name": name, "username": f"u{uid}"}, start_param=launch)
        resp = await self.client.post("/api/auth", headers={"X-Telegram-Init-Data": init})
        self.assertEqual(resp.status, 200)
        return await resp.json()

    async def test_full_app_first_flow(self):
        # 1. Artem logs in, sets SBP, creates a room, adds a guest for Boris
        a = await self._login(101, "Артём")
        a_hdr = {"Authorization": f"Bearer {a['token']}"}

        r = await self.client.post(
            "/api/profile/sbp",
            headers=a_hdr,
            json={"phone": "+7 999 000-11-22", "bank": "Т-Банк", "note": "СБП"},
        )
        self.assertEqual(r.status, 200)
        self.assertEqual((await r.json())["user"]["sbp"]["bank"], "Т-Банк")

        r = await self.client.post("/api/rooms", headers=a_hdr, json={"title": "Пятница"})
        self.assertEqual(r.status, 200)
        room_data = await r.json()
        room_id = room_data["room"]["id"]
        invite_code = room_data["room"]["inviteCode"]
        artem_m = room_data["myMemberId"]

        r = await self.client.post(f"/api/rooms/{room_id}/guests", headers=a_hdr, json={"name": "Боря"})
        self.assertEqual(r.status, 200)
        guest_id = (await r.json())["guest"]["id"]

        # 2. One-step expense (immediately committed, no draft ceremony)
        r = await self.client.post(
            f"/api/rooms/{room_id}/expenses",
            headers=a_hdr,
            json={
                "title": "Такси",
                "total": 100000,
                "payerMemberId": artem_m,
                "splitMode": "equal",
                "splits": [{"memberId": artem_m}, {"memberId": guest_id}],
            },
        )
        self.assertEqual(r.status, 200)
        exp = await r.json()
        self.assertEqual(exp["bill"]["status"], "committed")
        self.assertEqual(exp["balances"]["debts"], [{"from": guest_id, "to": artem_m, "amount": 50000}])

        # 2b. Optional photo attachment on an expense (e.g. taxi screenshot) + delete
        exp_id = exp["bill"]["id"]
        up = await self.client.post(
            f"/api/bills/{exp_id}/photo",
            headers={**a_hdr, "Content-Type": "image/png"},
            data=png_bytes(),
        )
        self.assertEqual(up.status, 200)
        self.assertTrue((await up.json())["bill"]["hasPhoto"])
        got_photo = await self.client.get(f"/api/bills/{exp_id}/photo", headers=a_hdr)
        self.assertEqual(got_photo.status, 200)
        del_photo = await self.client.delete(f"/api/bills/{exp_id}/photo", headers=a_hdr)
        self.assertEqual(del_photo.status, 200)
        self.assertFalse((await del_photo.json())["bill"]["hasPhoto"])

        # 3. Boris opens invite link, sees guest preview, and claims guest slot
        b = await self._login(202, "Борис", launch=f"join_{invite_code}")
        b_hdr = {"Authorization": f"Bearer {b['token']}"}
        self.assertIsNotNone(b["invite"])
        self.assertEqual(b["invite"]["guests"], [{"id": guest_id, "name": "Боря"}])

        r = await self.client.post(
            "/api/rooms/join",
            headers=b_hdr,
            json={"inviteCode": invite_code, "claimGuestId": guest_id},
        )
        self.assertEqual(r.status, 200)
        joined = await r.json()
        self.assertEqual(joined["myMemberId"], guest_id)

        # 4. Scan receipt photo -> saved on disk, FNS result returned
        r = await self.client.post(
            "/api/scan",
            headers={**a_hdr, "X-Room-Id": room_id, "Content-Type": "image/png"},
            data=png_bytes(),
        )
        self.assertEqual(r.status, 200)
        scanned = await r.json()
        bill = scanned["bill"]
        self.assertEqual(bill["title"], "Frank By Basta")
        self.assertEqual(bill["source"], "fns")
        self.assertTrue(bill["hasPhoto"])
        self.assertEqual(len(bill["dropped"]), 1)

        # Photo endpoint streams saved disk image
        photo_resp = await self.client.get(f"/api/bills/{bill['id']}/photo", headers=b_hdr)
        self.assertEqual(photo_resp.status, 200)
        self.assertEqual(photo_resp.content_type, "image/png")

        # 5. Notify selected room members to claim their dishes, then concurrent conflict-free claims
        nb = await self.client.post(
            f"/api/bills/{bill['id']}/notify-members",
            headers=a_hdr,
            json={"memberIds": [guest_id], "message": "Отметь что пил"},
        )
        self.assertEqual(nb.status, 200)
        nb_data = await nb.json()
        self.assertEqual([x["name"] for x in nb_data["sent"]], ["Борис"])
        self.send_dm.assert_awaited_once()
        self.assertEqual(self.send_dm.await_args.args[0], 202)
        self.assertIn("Отметь что пил", self.send_dm.await_args.args[1])
        self.assertEqual(self.send_dm.await_args.args[2], f"bill_{bill['id']}")
        self.send_dm.reset_mock()

        # 5b. Live SSE stream receives instant broadcast when another friend claims an item
        stream_resp = await self.client.get(f"/api/rooms/{room_id}/stream?token={a['token']}")
        self.assertEqual(stream_resp.status, 200)
        first_chunk = await stream_resp.content.readline()
        self.assertEqual(first_chunk, b": connected\n")
        await stream_resp.content.readline()  # empty SSE separator line

        steak_id, beer_id = bill["items"][0]["id"], bill["items"][1]["id"]
        r1 = await self.client.post(
            f"/api/bills/{bill['id']}/claim",
            headers=a_hdr,
            json={"itemId": steak_id, "memberId": artem_m, "weight": 1},
        )
        r2 = await self.client.post(
            f"/api/bills/{bill['id']}/claim",
            headers=b_hdr,
            json={"itemId": beer_id, "memberId": guest_id, "weight": 2},
        )
        self.assertEqual(r1.status, 200)
        self.assertEqual(r2.status, 200)

        sse_line = await stream_resp.content.readline()
        self.assertTrue(sse_line.startswith(b"data: "))
        event = json.loads(sse_line[6:].decode("utf-8"))
        self.assertEqual(event["type"], "claim")
        self.assertEqual(event["billId"], bill["id"])
        stream_resp.close()

        # 6. Add 10% tip without resetting claims, then commit
        r = await self.client.patch(
            f"/api/bills/{bill['id']}",
            headers=a_hdr,
            json={"adjustmentAmount": 26900, "adjustmentLabel": "Чаевые 10%"},
        )
        self.assertEqual(r.status, 200)
        patched = (await r.json())["bill"]
        self.assertEqual(patched["unclaimedCount"], 0)  # claims preserved!

        r = await self.client.post(f"/api/bills/{bill['id']}/commit", headers=a_hdr, json={})
        self.assertEqual(r.status, 200)
        committed = await r.json()
        self.assertEqual(committed["bill"]["status"], "committed")
        # Boris owes 500 (taxi) + 1100 (beer) + 110 (10% tip on beer) = 1710 rub = 171000 kop
        self.assertEqual(committed["balances"]["debts"], [{"from": guest_id, "to": artem_m, "amount": 171000}])

        # 7. Partial repayment initiated by debtor -> pending -> creditor confirms
        r = await self.client.post(
            f"/api/rooms/{room_id}/settlements",
            headers=b_hdr,
            json={"fromMemberId": guest_id, "toMemberId": artem_m, "amount": 71000},
        )
        self.assertEqual(r.status, 200)
        s_data = await r.json()
        sid = s_data["settlement"]["id"]
        self.assertEqual(s_data["settlement"]["status"], "pending")
        self.assertEqual(s_data["balances"]["debts"][0]["amount"], 171000)

        r = await self.client.post(
            f"/api/settlements/{sid}/respond",
            headers=a_hdr,
            json={"action": "confirm"},
        )
        self.assertEqual(r.status, 200)
        after = await r.json()
        self.assertEqual(after["balances"]["debts"], [{"from": guest_id, "to": artem_m, "amount": 100000}])

        # 8. Custom debtor reminder DM with SBP details + cooldown protection
        r = await self.client.post(
            f"/api/rooms/{room_id}/remind",
            headers=a_hdr,
            json={"memberIds": [guest_id], "message": "Скинь за пятницу, плиз"},
        )
        self.assertEqual(r.status, 200)
        rem = await r.json()
        self.assertEqual(len(rem["sent"]), 1)
        self.assertEqual(rem["sent"][0]["amount"], 100000)
        self.send_dm.assert_awaited_once()
        dm_uid, dm_text, dm_launch = self.send_dm.await_args.args
        self.assertEqual(dm_uid, 202)
        self.assertIn("Скинь за пятницу, плиз", dm_text)
        self.assertIn("1 000,00 ₽", dm_text)
        self.assertIn("+7 999 000-11-22", dm_text)
        self.assertEqual(dm_launch, f"room_{room_id}")

        # Immediate repeat hits 60s cooldown
        r_cd = await self.client.post(
            f"/api/rooms/{room_id}/remind",
            headers=a_hdr,
            json={"memberIds": [guest_id], "message": "Снова"},
        )
        self.assertEqual(r_cd.status, 200)
        cd_data = await r_cd.json()
        self.assertEqual(cd_data["sent"], [])
        self.assertEqual(len(cd_data["failed"]), 1)

        # 9. Unauthenticated / non-member rejected
        c = await self._login(303, "Чужой")
        c_hdr = {"Authorization": f"Bearer {c['token']}"}
        denied = await self.client.get(f"/api/rooms/{room_id}", headers=c_hdr)
        self.assertEqual(denied.status, 403)


if __name__ == "__main__":
    unittest.main()
