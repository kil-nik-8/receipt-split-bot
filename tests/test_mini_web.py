"""Loopback HTTP integration with a real Ledger and fake Telegram and OCR."""
import asyncio
import hmac
import json
from decimal import Decimal
from io import BytesIO
from itertools import count
from time import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import urlencode

from aiohttp import test_utils
from PIL import Image
from telegram import Chat, ChatMemberLeft, ChatMemberMember, User
from telegram.error import Forbidden, TelegramError

from receiptbot.bot import Bot, Draft
from receiptbot.currency import Quote
from receiptbot.fx import NoRate, prepare_currency
from receiptbot.ledger import Ledger
from receiptbot.mini import Mini
from receiptbot.parser import parse
from receiptbot.types import Item, Receipt


ORIGIN = "https://example.org"
TOKEN = "101:local-test-token"
CHAT, TRIP, OTHER = -77, -88, -99
OWNER, FRIEND, FORMER, GUEST = 10, 20, 30, 40
TITLES = {CHAT: "Друзья", TRIP: "Поездка", OTHER: "Чужая группа"}
NAMES = {OWNER: "Маша", FRIEND: "Лёша", FORMER: "Иван", GUEST: "Алиса"}
EXPENSE = dict(action="expense", total=10001, title="Такси домой", people=[OWNER, FRIEND],
               nonce="af74ec8d-fce3-4f16-93b1-7060ff3264d3")


def headers(uid=OWNER, launch=""):
    fields = {"user": json.dumps({"id": uid}), "auth_date": str(int(time()))}
    if launch:
        fields["start_param"] = launch
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    fields["hash"] = hmac.digest(key, check.encode(), "sha256").hex()
    return {"Origin": ORIGIN, "X-Telegram-Init-Data": urlencode(fields), "X-Launch": launch}


def jpeg(color="white"):
    buffer = BytesIO()
    Image.new("RGB", (480, 640), color).save(buffer, "JPEG")
    return buffer.getvalue()


class MiniWebTest(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.db.close)
        self.bot = Bot(self.ledger, {CHAT})
        self.bot.scanner = Mock()
        self.active = {CHAT: {OWNER, FRIEND}, TRIP: {OWNER, GUEST}, OTHER: set()}
        # A previous interaction in the ledger must not grant continued access.
        for uid in (FRIEND, FORMER):
            self.ledger.join(CHAT, uid, NAMES[uid])
        self.ledger.join(TRIP, GUEST, NAMES[GUEST])
        # Telegram message IDs can collide across chats.
        ids = {cid: count(100) for cid in TITLES}

        def group(chat_id):
            return Chat(id=chat_id, type="supergroup", title=TITLES[chat_id])

        def member(chat_id, user_id):
            user = User(id=user_id, first_name=NAMES[user_id], is_bot=False)
            return ChatMemberMember(user) if user_id in self.active[chat_id] else ChatMemberLeft(user)

        def send(chat_id, text, **kwargs):
            self.assertIn(chat_id, self.bot.allowed)
            return SimpleNamespace(message_id=next(ids[chat_id]), chat=group(chat_id), text=text)

        self.telegram = SimpleNamespace(
            id=101, token=TOKEN, username="local_test_bot", get_chat=AsyncMock(side_effect=group),
            get_chat_member=AsyncMock(side_effect=member), send_message=AsyncMock(side_effect=send),
            edit_message_text=AsyncMock(return_value=True), delete_messages=AsyncMock(return_value=True),
        )
        application = SimpleNamespace(bot=self.telegram, bot_data={"receipt_bot": self.bot})
        self.bot.mini = Mini(application, ORIGIN, CHAT)
        server = test_utils.TestServer(self.bot.mini.web_app())
        self.client = await self.enterAsyncContext(test_utils.TestClient(server))

    def selected(self, user=OWNER, chat=CHAT, launch=""):
        h = headers(user, launch)
        if chat is not None:
            h["X-Group"] = self.bot.mini.key(chat)
        return h

    async def api(self, data, *, user=OWNER, chat=CHAT, launch="", status=200):
        async with self.client.post("/api", headers=self.selected(user, chat, launch), json=data) as response:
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
                    h = {**self.selected(), **invalid}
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

    async def test_group_picker_lists_only_current_memberships_and_opens_chat_links(self):
        self.bot.allowed.update({TRIP, OTHER, OWNER})  # A private chat is not a group.
        mini = self.bot.mini
        friends = {"key": mini.key(CHAT), "title": TITLES[CHAT]}
        trip = {"key": mini.key(TRIP), "title": TITLES[TRIP]}
        self.assertNotEqual(friends["key"], trip["key"])
        for action in ("state", "groups"):
            result = await self.api({"action": action}, chat=None)
            self.assertEqual(set(result), {"me", "groups"})
            self.assertEqual(result["me"], OWNER)
            self.assertCountEqual(result["groups"], [friends, trip])
        only = await self.api({"action": "groups"}, user=FRIEND, chat=None)
        self.assertEqual(only, {"me": FRIEND, "groups": [friends]})
        direct = await self.api({"action": "state"}, user=FRIEND, chat=None)
        self.assertEqual(direct["groupKey"], friends["key"])
        self.assertNotIn(NAMES[GUEST], json.dumps(direct, ensure_ascii=False))

        view = mini.keyboard(TRIP).inline_keyboard[0][0].url.split("=")[-1]
        self.assertEqual(view, "group_" + trip["key"])
        opened = await self.api({"action": "state"}, launch=view, chat=None)
        self.assertEqual((opened["group"], opened["groupKey"]), (TITLES[TRIP], trip["key"]))
        self.assertEqual({p["id"] for p in opened["people"]}, {OWNER, GUEST})
        self.assertNotIn(NAMES[FRIEND], json.dumps(opened, ensure_ascii=False))
        picker = await self.api({"action": "groups"}, launch=view, chat=TRIP)
        self.assertCountEqual(picker["groups"], [friends, trip])
        denied = await self.api({"action": "state"}, user=FRIEND, launch=view, chat=None, status=403)
        self.assertNotIn(TITLES[TRIP], json.dumps(denied, ensure_ascii=False))
        await self.api({"action": "state"}, chat=OTHER, status=403)
        await self.api({"action": "state"}, user=FRIEND, chat=TRIP, status=403)
        self.assertNotIn(FRIEND, self.ledger.members(TRIP))

    async def test_explicit_chat_required_for_writes_and_photos_even_with_a_signed_link(self):
        view = "group_" + self.bot.mini.key(CHAT)
        for key in (None, "", "unknown_key"):
            h = headers(OWNER, view)
            if key is not None:
                h["X-Group"] = key
            for path, body in (("/api", {"json": EXPENSE}), ("/photo", {"json": {"id": 100}}),
                               ("/scan", {"data": jpeg()})):
                with self.subTest(path=path, key=key):
                    request_headers = {**h, "Content-Type": "image/jpeg"} if path == "/scan" else h
                    async with self.client.post(path, headers=request_headers, **body) as response:
                        self.assertEqual(response.status, 403, await response.text())
        self.bot.scanner.scan.assert_not_called()
        self.telegram.send_message.assert_not_awaited()
        self.assertEqual(self.bot.drafts, {})

    async def test_left_or_disconnected_group_cannot_be_reopened_or_silently_replaced(self):
        self.bot.allowed.add(TRIP)
        state = {"action": "state"}
        await self.api(state, chat=TRIP)
        self.active[TRIP].remove(OWNER)
        groups = await self.api({"action": "groups"}, chat=None)
        self.assertEqual([g["key"] for g in groups["groups"]], [self.bot.mini.key(CHAT)])
        await self.api(state, chat=TRIP, status=403)
        await self.api({**EXPENSE, "people": [GUEST]}, chat=TRIP, status=403)
        self.active[TRIP].add(OWNER)
        self.bot.allowed.remove(TRIP)
        await self.api(state, chat=TRIP, status=403)
        self.assertEqual(self.bot.drafts, {})
        self.assertEqual(self.ledger.debts(CHAT), [])

    async def test_parallel_reads_use_their_own_chat_and_user(self):
        self.bot.allowed.add(TRIP)
        member = self.telegram.get_chat_member.side_effect

        async def delayed(chat_id, user_id):
            await asyncio.sleep(0)  # Simulate another HTTP request arriving while awaiting Telegram.
            return member(chat_id, user_id)

        self.telegram.get_chat_member.side_effect = delayed
        friends, trip = await asyncio.gather(
            self.api({"action": "state"}, chat=CHAT, user=FRIEND),
            self.api({"action": "state"}, chat=TRIP, user=GUEST),
        )
        self.assertEqual((friends["me"], friends["group"]), (FRIEND, TITLES[CHAT]))
        self.assertEqual((trip["me"], trip["group"]), (GUEST, TITLES[TRIP]))
        self.assertNotIn(NAMES[GUEST], json.dumps(friends, ensure_ascii=False))
        self.assertNotIn(NAMES[FRIEND], json.dumps(trip, ensure_ascii=False))

    async def test_unavailable_chats_do_not_hide_accessible_groups_or_reveal_titles(self):
        self.bot.allowed.update({TRIP, OTHER})
        self.active[OTHER].add(OWNER)
        member = self.telegram.get_chat_member.side_effect
        group = self.telegram.get_chat.side_effect

        def check_member(chat_id, user_id):
            if chat_id == TRIP:
                raise Forbidden(TITLES[TRIP])
            return member(chat_id, user_id)

        def get_group(chat_id):
            if chat_id == OTHER:
                raise Forbidden(TITLES[OTHER])
            return group(chat_id)

        self.telegram.get_chat_member.side_effect = check_member
        self.telegram.get_chat.side_effect = get_group
        picker = await self.api({"action": "groups"}, chat=None)
        self.assertEqual(picker["groups"], [{"key": self.bot.mini.key(CHAT), "title": TITLES[CHAT]}])
        for chat in (TRIP, OTHER):
            result = await self.api({"action": "state"}, chat=chat, status=403)
            self.assertNotIn(TITLES[chat], json.dumps(result, ensure_ascii=False))
            self.assertNotIn(OWNER, self.ledger.members(chat))

    async def test_same_message_and_receipt_ids_keep_photos_votes_and_debts_separate(self):
        self.bot.allowed.add(TRIP)
        # Two captures of one fiscal receipt, each shared in a different group.
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 12500)], 12500, receipt_id="same")
        photos = {CHAT: jpeg("white"), TRIP: jpeg("gray")}
        for chat, data in photos.items():
            upload = {**self.selected(chat=chat), "Content-Type": "image/jpeg"}
            async with self.client.post("/scan", headers=upload, data=data) as response:
                self.assertEqual(response.status, 200, await response.text())
                state = await response.json()
                self.assertEqual(state["groupKey"], self.bot.mini.key(chat))
                self.assertEqual(state["focus"], 100)
        self.assertEqual(set(self.bot.drafts), {(CHAT, 100), (TRIP, 100)})
        view = self.bot.drafts[CHAT, 100].app_url.split("=")[-1]
        first = await self.api({"action": "state"}, chat=None, launch=view)
        self.assertEqual((first["groupKey"], first["focus"]), (self.bot.mini.key(CHAT), 100))
        for chat, data in photos.items():
            switched = await self.api({"action": "state"}, chat=chat, launch=view)
            self.assertEqual(switched["groupKey"], self.bot.mini.key(chat))
            self.assertIsNone(switched["focus"])
            h = self.selected(chat=chat, launch=view)
            async with self.client.post("/photo", headers=h, json={"id": 100}) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.read(), data)
        forbidden = self.selected(user=FRIEND, chat=TRIP, launch=view)
        async with self.client.post("/photo", headers=forbidden, json={"id": 100}) as response:
            self.assertEqual(response.status, 403)
        choose = dict(action="currency", id=100, revision=0, currency="RUB")
        await self.api(choose, user=FRIEND, status=400)
        await self.api(dict(action="claim", id=100, revision=0, index=0, people=[FRIEND]), status=400)
        for chat in (TRIP, CHAT):
            self.assertTrue(self.bot.drafts[chat, 100].pending_currency)
            selected = await self.api(choose, chat=chat, launch=view)
            self.assertFalse(selected["drafts"][0]["pendingCurrency"])
        claim = dict(action="claim", id=100, revision=1, index=0, people=[FRIEND])
        await self.api(claim, chat=TRIP, launch=view, status=400)
        await self.api({**claim, "people": [GUEST]}, chat=TRIP, launch=view)
        self.assertEqual(self.bot.drafts[CHAT, 100].claims, {})
        self.assertEqual(self.bot.drafts[TRIP, 100].claims, {0: {GUEST}})
        self.assertEqual(self.telegram.edit_message_text.await_args.kwargs["chat_id"], TRIP)
        await self.api(claim, chat=CHAT, launch=view)

        for chat, debtor in ((TRIP, GUEST), (CHAT, FRIEND)):
            review = dict(action="review", id=100, revision=2)
            await self.api(review, chat=chat, launch=view)
            save = dict(action="save", id=100, revision=3)
            done = await self.api(save, chat=chat, launch=view)
            self.assertEqual(done["debts"], [{"from": debtor, "to": OWNER, "amount": 12500}])
            self.assertEqual(len(done["history"]), 1)
            await self.api(save, chat=chat, launch=view, status=409)
            if chat == TRIP:
                self.assertEqual(self.ledger.debts(CHAT), [])
                self.assertIn((CHAT, 100), self.bot.drafts)
        settle = {"action": "settle", "from": FRIEND, "version": self.ledger.version(CHAT)}
        await self.api(settle, chat=TRIP, launch=view, status=409)
        await self.api(settle, chat=CHAT, launch=view)
        self.assertEqual(self.ledger.debts(CHAT), [])
        self.assertEqual(self.ledger.debts(TRIP), [(GUEST, OWNER, 12500)])

    async def test_share_review_save_and_settle_once(self):
        opened = await self.api({"action": "state"}, chat=None)
        self.assertEqual(opened["me"], OWNER)
        self.assertEqual(opened["groupKey"], self.bot.mini.key(CHAT))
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

    async def test_fx_group_admin_and_legacy_requests(self):
        switch = dict(action="setCurrency", currency="JPY")
        await self.api(switch, user=FRIEND, status=400)
        lookup = self.telegram.get_chat_member.side_effect

        def admin(chat_id, user_id):
            member = lookup(chat_id, user_id)
            if user_id == OWNER:
                return SimpleNamespace(user=member.user, status="administrator")
            return member

        self.telegram.get_chat_member.side_effect = admin
        state = await self.api(switch)
        self.assertTrue(state["canSetCurrency"])
        self.assertEqual(state["groupCurrency"], "JPY")
        self.assertEqual(state["currencies"]["JPY"], 0)
        self.assertEqual(self.ledger.currency(TRIP), "RUB")
        await self.api(EXPENSE, status=409)
        await self.api({**switch, "currency": []}, status=400)
        request = dict(EXPENSE, currency="JPY", groupCurrency="JPY", total=101)
        state = await self.api(request)
        switch["currency"] = "EUR"
        await self.api(switch, status=400)
        rev = state["drafts"][0]["revision"]
        await self.api(dict(action="review", id=100, revision=rev))
        done = await self.api(dict(action="save", id=100, revision=rev + 1))
        self.assertEqual(done["debts"][0]["amount"], 50)
        await self.api(switch, status=400)
        await self.api(dict(action="settle", **{"from": FRIEND}, version=done["version"]))
        state = await self.api(switch)
        self.assertEqual(state["groupCurrency"], "EUR")
        self.assertEqual([e["groupCurrency"] for e in state["history"]], ["JPY", "JPY"])

    async def test_fx_chat_to_mini_quote_pinned_at_purchase_time_and_shared_once(self):
        draft = Draft(OWNER, "expense:unique", Receipt([], 6000), expense_name="Ужин")
        prepare_currency(draft, "RUB", 5001)
        self.bot.drafts[CHAT, 100] = draft
        self.bot.mini.attach(draft, CHAT)
        view = draft.app_url.split("=")[-1]
        initial = await self.api({"action": "state"}, chat=None, launch=view)
        self.assertEqual(initial["focus"], 100)
        self.assertEqual(initial["drafts"][0]["title"], "Ужин")
        self.assertTrue(initial["drafts"][0]["pendingCurrency"])
        data = dict(id=100, revision=0, currency="EUR", occurredAt=4501)
        quote = Quote("EUR", "RUB", Decimal("89.123"), 4501, 3600, "test")
        with patch("receiptbot.mini.get_quote", return_value=quote):
            preview = await self.api(dict(data, action="quote", total=6000))
            self.assertEqual(preview["convertedTotal"], 534738)
            self.assertEqual(preview["groupKey"], initial["groupKey"])
        with patch("receiptbot.fx.get_quote", return_value=quote) as lookup:
            await self.api(dict(data, action="currency"), user=FRIEND, status=400)
            selected = await self.api(dict(data, action="currency", rate="0.01", convertedTotal=1))
            lookup.assert_awaited_once_with("EUR", "RUB", 4501)
        self.assertEqual(selected["drafts"][0]["rate"], "89.123")
        self.assertEqual(selected["drafts"][0]["occurredAt"], 4501)
        self.assertIn("EUR", self.telegram.edit_message_text.await_args.args[0])
        self.telegram.send_message.assert_not_awaited()
        await self.api(dict(data, action="currency"), status=409)
        await self.api(dict(action="participants", id=100, revision=1, people=[OWNER, FRIEND]))
        await self.api(dict(action="review", id=100, revision=2))
        await self.api(dict(action="currency", id=100, revision=3, currency="RUB"), status=400)
        result = await self.api(dict(action="save", id=100, revision=3))
        self.assertEqual(result["debts"], [{"from": FRIEND, "to": OWNER, "amount": 267369}])
        record, = result["history"]
        self.assertEqual((record["originalTotal"], record["amount"]), (6000, 534738))
        for key, value in quote.as_dict().items():
            self.assertEqual(record[key], value)

    async def test_fx_unavailable_rate_preserves_draft_until_retry(self):
        request = dict(EXPENSE, currency="EUR", occurredAt=5000, groupCurrency="RUB")
        for bad in (False, -1, "123", 0, int(time()) + 3600):
            await self.api(dict(request, occurredAt=bad), status=400)
        await self.api(dict(request, currency="fake"), status=400)
        with patch("receiptbot.fx.get_quote", side_effect=NoRate("Нет курса")):
            data = await self.api(request)
            d, = data["drafts"]
            self.assertEqual(d["requestedCurrency"], "EUR")
            self.assertIsNone(d["convertedTotal"])
            self.assertTrue(d["pendingCurrency"])
            self.assertEqual(d["people"], [OWNER, FRIEND])
            self.assertEqual(data["history"], [])
            await self.api(dict(action="review", id=100, revision=0), status=400)
            await self.api(dict(action="currency", id=100, currency="EUR", revision=0), status=400)
        q = Quote("EUR", "RUB", Decimal("90"), 5000, 3600, "test")
        with patch("receiptbot.fx.get_quote", return_value=q):
            data = await self.api(dict(action="currency", id=100, currency="EUR", revision=0))
        self.assertEqual(data["drafts"][0]["convertedShares"], {"10": 450045, "20": 450045})
        self.assertEqual(data["debts"], [])
        self.telegram.send_message.assert_awaited_once()

    async def test_fx_slow_request_cannot_overwrite_another_choice(self):
        draft = Draft(OWNER, "key", Receipt([Item("Чай", 200)], 200))
        prepare_currency(draft, "RUB", 5000)
        self.bot.drafts[CHAT, 100] = draft
        async def change_while_loading(*args):
            self.assertFalse(self.bot.changes.locked())
            draft.revision += 1
            return Quote("USD", "RUB", Decimal(80), 5000, 3600, "test")
        with patch("receiptbot.fx.get_quote", side_effect=change_while_loading):
            await self.api(dict(action="currency", id=100, revision=0, currency="USD"), status=409)
        self.assertIs(self.bot.drafts[CHAT, 100], draft)
        self.assertTrue(draft.pending_currency)
        self.telegram.edit_message_text.assert_not_awaited()

    async def test_jpeg_scan_returns_one_ballot_and_protected_photo(self):
        data = jpeg()
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 12500)], 12500, receipt_id="test-id")
        upload = {**self.selected(), "Content-Type": "image/jpeg"}
        async with self.client.post("/scan", headers=upload, data=data) as response:
            self.assertEqual(response.status, 200, await response.text())
            result = await response.json()
        self.bot.scanner.scan.assert_called_once()
        draft, = result["drafts"]
        self.assertTrue(draft["photo"])
        self.assertEqual(result["focus"], draft["id"])
        self.assertEqual(draft["items"][0]["title"], "Чай")
        payload = {"id": draft["id"]}
        async with self.client.post("/photo", headers=self.selected(FRIEND), json=payload) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "image/jpeg")
            with Image.open(BytesIO(await response.read())) as photo:
                self.assertEqual(photo.size, (480, 640))
        async with self.client.post("/photo", headers=self.selected(FORMER), json=payload) as response:
            self.assertEqual(response.status, 403)
        async with self.client.post("/scan", headers=upload, data=data) as response:
            self.assertEqual(response.status, 200, await response.text())
            self.assertEqual((await response.json())["focus"], draft["id"])
        self.assertEqual(list(self.bot.drafts), [(CHAT, draft["id"])])
        self.telegram.send_message.assert_awaited_once()
        self.assertEqual(self.ledger.debts(CHAT), [])

    async def test_discounted_scan_to_individual_votes_then_net_debt(self):
        self.bot.scanner.scan.return_value = parse([
            "Блюдо Кол-во Сумма", "Салат 1.00 240.00", "Чай 1.00 160.00",
            "Всего: 400.00", "Клуб БОНУСЫ -50.00", "Предоплата", "Клуб Бонус 50.00 0.00",
            "Итого к оплате: 350.00", "Рубли 350.00"])
        upload = {**self.selected(), "Content-Type": "image/jpeg"}
        async with self.client.post("/scan", headers=upload, data=jpeg()) as response:
            self.assertEqual(response.status, 200, await response.text())
            draft, = (await response.json())["drafts"]
        self.assertTrue(draft["pendingCurrency"])
        self.assertEqual(draft["discount"], 5000)
        mid = draft["id"]
        data = await self.api(dict(action="currency", id=mid, currency="RUB", revision=draft["revision"]))
        draft, = data["drafts"]
        self.assertTrue(draft["byItem"] and draft["canAssign"])
        self.assertEqual([(i["title"], i["gross"], i["amount"]) for i in draft["items"]],
                         [("Салат", 24000, 21000), ("Чай", 16000, 14000)])
        for index, person in enumerate([OWNER, FRIEND]):
            data = await self.api(dict(action="claim", id=mid, revision=draft["revision"], index=index, people=[person]))
            draft, = data["drafts"]
        self.assertEqual(draft["shares"], {str(OWNER): 21000, str(FRIEND): 14000})
        data = await self.api(dict(action="review", id=mid, revision=draft["revision"]))
        self.assertEqual(self.ledger.debts(CHAT), [])
        await self.api(dict(action="save", id=mid, revision=data["drafts"][0]["revision"]))
        self.assertEqual(self.ledger.debts(CHAT), [(FRIEND, OWNER, 14000)])

    async def test_uploaded_mime_must_match_image_and_membership_must_survive_ocr(self):
        data = jpeg()
        async with self.client.post("/scan", headers={**self.selected(), "Content-Type": "image/png"},
                                    data=data) as response:
            self.assertEqual(response.status, 400)
        self.bot.scanner.scan.assert_not_called()
        owner = User(id=OWNER, first_name="Маша", is_bot=False)
        self.telegram.get_chat_member.side_effect = [ChatMemberMember(owner), ChatMemberLeft(owner)]
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 12500)], 12500)
        async with self.client.post("/scan", headers={**self.selected(), "Content-Type": "image/jpeg"},
                                    data=data) as response:
            self.assertEqual(response.status, 403)
        self.bot.scanner.scan.assert_called_once()
        self.telegram.send_message.assert_not_awaited()
        self.assertFalse(self.bot.drafts)

    async def test_telegram_draft_link_photo_claim_and_conflict_with_chat_vote(self):
        draft = Draft(OWNER, "secret", Receipt([Item("Чай", 12500)], 12500), photo_file_id="secret-file")
        self.bot.drafts[CHAT, 123] = draft
        self.bot.mini.attach(draft, CHAT)
        view = draft.app_url.split("=")[-1]
        self.assertTrue(view.startswith("receipt_" + self.bot.mini.key(CHAT) + "_"))
        first = await self.api({"action": "state"}, launch=view, chat=None)
        self.assertNotIn("secret", json.dumps(first))
        self.assertEqual(first["focus"], 123)
        launch = self.selected(launch=view)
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
