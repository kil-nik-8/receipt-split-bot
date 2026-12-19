"""Loopback HTTP integration with a real Ledger and fake Telegram and OCR."""
import hmac
import json
from io import BytesIO
from itertools import count
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode

from aiohttp import test_utils
from PIL import Image
from telegram import Chat, ChatMemberLeft, ChatMemberMember, User
from telegram.error import TelegramError

from receiptbot.bot import Bot, Draft
from receiptbot.ledger import Ledger
from receiptbot.mini import Mini
from receiptbot.types import Item, Receipt


ORIGIN = "https://example.org"
TOKEN = "101:local-test-token"
CHAT = -77
OWNER, FRIEND, FORMER = 10, 20, 30
EXPENSE = dict(action="expense", total=10001, title="Такси домой", people=[OWNER, FRIEND],
               nonce="af74ec8d-fce3-4f16-93b1-7060ff3264d3")


def headers(uid=OWNER):
    fields = {"user": json.dumps({"id": uid}), "auth_date": str(int(time()))}
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    fields["hash"] = hmac.digest(key, check.encode(), "sha256").hex()
    return {"Origin": ORIGIN, "X-Telegram-Init-Data": urlencode(fields), "X-Launch": ""}


def jpeg():
    buffer = BytesIO()
    Image.new("RGB", (480, 640), "white").save(buffer, "JPEG")
    return buffer.getvalue()


class MiniWebTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.db.close)
        self.bot = Bot(self.ledger, {CHAT})
        self.bot.scanner = Mock()
        names = {OWNER: "Маша", FRIEND: "Лёша", FORMER: "Иван"}
        # A previous interaction in the ledger must not grant continued access.
        for uid in (FRIEND, FORMER):
            self.ledger.join(CHAT, uid, names[uid])
        group = Chat(id=CHAT, type="supergroup", title="Друзья")
        ids = count(100)

        def member(chat_id, user_id):
            self.assertEqual(chat_id, CHAT)
            user = User(id=user_id, first_name=names[user_id], is_bot=False)
            return ChatMemberLeft(user) if user_id == FORMER else ChatMemberMember(user)

        def send(chat_id, text, **kwargs):
            self.assertEqual(chat_id, CHAT)
            return SimpleNamespace(message_id=next(ids), chat=group, text=text)

        self.telegram = SimpleNamespace(
            id=101, token=TOKEN, username="local_test_bot", get_chat=AsyncMock(return_value=group),
            get_chat_member=AsyncMock(side_effect=member), send_message=AsyncMock(side_effect=send),
            edit_message_text=AsyncMock(return_value=True), delete_messages=AsyncMock(return_value=True),
        )
        application = SimpleNamespace(bot=self.telegram, bot_data={"receipt_bot": self.bot})
        self.bot.mini = Mini(application, ORIGIN, CHAT)
        server = test_utils.TestServer(self.bot.mini.web_app())
        self.client = await self.enterAsyncContext(test_utils.TestClient(server))

    async def api(self, data, *, user=OWNER, status=200):
        async with self.client.post("/api", headers=headers(user), json=data) as response:
            self.assertEqual(response.status, status, await response.text())
            body = await response.json()
            if status != 200:
                self.assertIsInstance(body["error"], str)
                self.assertNotIn("people", body)
            return body

    async def test_access_checks_precede_all_reads_and_writes(self):
        for invalid in ({"Origin": "https://other.example"}, {"X-Telegram-Init-Data": "bad"}, headers(FORMER)):
            for path in ("/api", "/photo", "/scan"):
                with self.subTest(path=path, invalid=list(invalid)):
                    h = {**headers(), **invalid}
                    if path == "/scan":
                        h["Content-Type"] = "image/jpeg"
                        response = await self.client.post(path, headers=h, data=jpeg())
                    else:
                        response = await self.client.post(path, headers=h, json={"action": "state", "id": 100})
                    async with response:
                        self.assertEqual(response.status, 403, await response.text())
                        self.assertNotIn("Лёша", await response.text())
        self.bot.scanner.scan.assert_not_called()
        self.telegram.send_message.assert_not_awaited()
        self.assertNotIn(OWNER, self.ledger.members(CHAT))
        self.assertEqual(self.bot.drafts, {})

    async def test_share_review_save_and_settle_once(self):
        opened = await self.api({"action": "state"})
        self.assertEqual(opened["me"], OWNER)
        self.assertIn({"id": OWNER, "name": "Маша"}, opened["people"])
        expense = await self.api(EXPENSE)
        draft, = expense["drafts"]
        self.assertEqual(expense["focus"], draft["id"])
        self.assertIn((CHAT, draft["id"]), self.bot.drafts)
        self.assertEqual(draft["shares"], {"10": 5001, "20": 5000})
        duplicate = await self.api(EXPENSE)
        self.assertEqual(duplicate["focus"], draft["id"])
        self.telegram.send_message.assert_awaited_once()
        review = dict(action="review", id=draft["id"], revision=draft["revision"])
        await self.api(review, user=FRIEND, status=400)
        result = await self.api(review)
        self.assertTrue(result["drafts"][0]["reviewing"])
        await self.api(review, status=409)
        self.assertEqual(self.ledger.debts(CHAT), [])
        save = dict(action="save", id=draft["id"], revision=result["drafts"][0]["revision"])
        await self.api(save, user=FRIEND, status=400)
        self.assertEqual(self.ledger.debts(CHAT), [])
        self.telegram.edit_message_text.side_effect = TelegramError("temporary failure")
        result = await self.api(save)
        self.assertIn("notice", result)
        self.assertEqual(result["drafts"], [])
        self.assertEqual(result["history"][0]["title"], EXPENSE["title"])
        self.assertEqual(result["debts"], [{"from": FRIEND, "to": OWNER, "amount": 5000}])
        await self.api(save, status=409)
        await self.api(EXPENSE, status=409)
        self.assertEqual(len(self.ledger.recent_events(CHAT)), 1)
        self.assertEqual(self.ledger.debts(CHAT), [(FRIEND, OWNER, 5000)])
        self.assertTrue(self.telegram.edit_message_text.await_count)
        settle = {"action": "settle", "from": FRIEND, "version": result["version"]}
        await self.api(settle, user=FRIEND, status=409)
        paid = await self.api(settle)
        self.assertEqual(paid["debts"], [])
        self.assertTrue(paid["history"][0]["payment"])
        await self.api(settle, status=409)
        self.assertEqual(len(self.ledger.recent_events(CHAT)), 2)

    async def test_jpeg_scan_returns_one_ballot_and_protected_photo(self):
        data = jpeg()
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 12500)], 12500, receipt_id="test-id")
        upload = {**headers(), "Content-Type": "image/jpeg"}
        async with self.client.post("/scan", headers=upload, data=data) as response:
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
        self.bot.scanner.scan.assert_called_once()
        draft, = result["drafts"]
        self.assertTrue(draft["photo"])
        self.assertEqual(result["focus"], draft["id"])
        self.assertEqual(draft["items"][0]["title"], "Чай")
        payload = {"id": draft["id"]}
        async with self.client.post("/photo", headers=headers(FRIEND), json=payload) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "image/jpeg")
            with Image.open(BytesIO(await response.read())) as photo:
                self.assertEqual(photo.size, (480, 640))
        async with self.client.post("/photo", headers=headers(FORMER), json=payload) as response:
            self.assertEqual(response.status, 403)
        async with self.client.post("/scan", headers=upload, data=data) as response:
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual((await response.json())["focus"], draft["id"])
        self.assertEqual(list(self.bot.drafts), [(CHAT, draft["id"])])
        self.telegram.send_message.assert_awaited_once()
        self.assertEqual(self.ledger.debts(CHAT), [])

    async def test_uploaded_mime_must_match_image_and_membership_must_survive_ocr(self):
        data = jpeg()
        async with self.client.post("/scan", headers={**headers(), "Content-Type": "image/png"},
                                    data=data) as response:
            self.assertEqual(response.status, 400)
        self.bot.scanner.scan.assert_not_called()
        owner = User(id=OWNER, first_name="Маша", is_bot=False)
        self.telegram.get_chat_member.side_effect = [ChatMemberMember(owner), ChatMemberLeft(owner)]
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 12500)], 12500)
        async with self.client.post("/scan", headers={**headers(), "Content-Type": "image/jpeg"},
                                    data=data) as response:
            self.assertEqual(response.status, 403)
        self.bot.scanner.scan.assert_called_once()
        self.telegram.send_message.assert_not_awaited()
        self.assertFalse(self.bot.drafts)

    async def test_telegram_draft_link_photo_claim_and_conflict_with_chat_vote(self):
        draft = Draft(OWNER, "secret", Receipt([Item("Чай", 12500)], 12500), photo_file_id="secret-file")
        self.bot.drafts[CHAT, 123] = draft
        self.bot.mini.attach(draft)
        view = draft.app_url.split("=")[-1]
        launch = {**headers(), "X-Launch": view}
        async with self.client.post("/api", headers=launch, json={"action": "state"}) as response:
            self.assertEqual(response.status, 200)
            self.assertNotIn("secret", await response.text())
            self.assertEqual((await response.json())["focus"], 123)
        data = jpeg()
        file = SimpleNamespace(file_size=len(data), download_as_bytearray=AsyncMock(return_value=bytearray(data)))
        self.telegram.get_file = AsyncMock(return_value=file)
        async with self.client.post("/photo", headers=launch, json={"id": 123}) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), data)
            self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        claim = dict(action="claim", id=123, revision=draft.revision, index=0, people=[FRIEND])
        draft.click("item", 0, FRIEND, self.bot.names(CHAT))
        await self.api(claim, status=409)
        claim.update(revision=draft.revision, people=[OWNER, FRIEND])
        result = await self.api(claim)
        self.assertEqual(result["drafts"][0]["shares"], {"10": 6250, "20": 6250})
        await self.api(dict(action="cancel", id=123, revision=draft.revision))
        async with self.client.post("/photo", headers=launch, json={"id": 123}) as response:
            self.assertEqual(response.status, 409)
        self.telegram.get_file.assert_awaited_once_with("secret-file")
        self.assertEqual(self.ledger.debts(CHAT), [])
