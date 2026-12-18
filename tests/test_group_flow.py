"""Exercise the Telegram dispatcher and wire format without contacting Telegram."""
import asyncio
import json
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from telegram import Message, MessageEntity, Update
from telegram.ext import ExtBot
from telegram.request import BaseRequest

from macos import connect, service
from receiptbot.bot import build_app
from receiptbot.ledger import Ledger
from receiptbot.types import Item, Receipt


BOT = dict(id=101, is_bot=True, first_name="Bot", username="split_test_bot")
CHAT = dict(id=-77, type="supergroup", title="Тест")
OWNER = dict(id=10, is_bot=False, first_name="Маша")
FRIEND = dict(id=20, is_bot=False, first_name="Лёша")
FILE = dict(file_id="img", file_unique_id="img1", file_size=5)


class OfflineTelegram(BaseRequest):
    read_timeout = 1

    async def initialize(self):
        self.ids = count(100)
        self.edited = asyncio.Event()

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint == "receipt.jpg":
            return 200, b"photo"
        if endpoint in ("sendMessage", "editMessageText"):
            p = request_data.parameters
            assert p["chat_id"] == CHAT["id"]
            self.last = {"message_id": p.get("message_id") or next(self.ids), "date": 1,
                         "chat": CHAT, "from": BOT, "text": p["text"]}
            if p.get("entities"):
                assert not p.get("parse_mode")
                self.last["entities"] = p["entities"]
            if "inline_keyboard" in p.get("reply_markup", {}):
                self.last["reply_markup"] = p["reply_markup"]
            if endpoint == "editMessageText":
                self.edited.set()
            result = self.last
        else:
            result = {"getMe": BOT, "getWebhookInfo": dict(url="", has_custom_certificate=False,
                                                           pending_update_count=0),
                      "getFile": dict(FILE, file_path="receipt.jpg"), "answerCallbackQuery": True}[endpoint]
        return 200, json.dumps({"ok": True, "result": result}).encode()


class GroupFlowTest(IsolatedAsyncioTestCase):
    def assert_mentions(self, api, *users, label=None):
        # PTB decodes the wire offsets as UTF-16, including emoji in names and titles.
        msg = Message.de_json(api.last, None)
        links = msg.parse_entities([MessageEntity.TEXT_LINK])
        self.assertEqual({(link.url, text) for link, text in links.items()},
                         {(f"tg://user?id={u['id']}", u["first_name"]) for u in users})
        if label:
            self.assertIn(label, msg.text)
            end = msg.text.index(label) + len(label)
            self.assertTrue(all(link.offset >= len(msg.text[:end].encode("utf-16-le")) // 2
                                for link in links))

    async def connected_group(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        for module in (service, connect):
            self.enterContext(patch.object(module, "DATA", root))
        self.assertTrue(connect.claim(connect.pairing_key(BOT["id"]), BOT["id"], OWNER["id"]))
        api = OfflineTelegram()
        client = ExtBot("101:test", request=api, get_updates_request=OfflineTelegram())
        db, allowed = Ledger(":memory:"), set()
        self.addCleanup(db.db.close)
        app = build_app("", db, allowed, client=client, group_sharing=True)
        service.add_pairing(app, allowed, BOT["username"])
        scanner = app.bot_data["receipt_bot"].scanner = Mock()
        await self.enterAsyncContext(app)
        await app.post_init(app)
        await app.start()
        self.addAsyncCleanup(app.stop)
        ids = count(1)

        async def message(**fields):
            n = next(ids)
            msg = {"message_id": n, "date": 1, "chat": CHAT, "from": OWNER, **fields}
            if "text" in msg:
                command = msg["text"].split()[0]
                msg["entities"] = [dict(type="bot_command", offset=0, length=len(command))]
            await app.process_update(Update.de_json(dict(update_id=n, message=msg), client))

        async def press(user, action, arg=0):
            n = next(ids)
            buttons = api.last["reply_markup"]["inline_keyboard"]
            data, = [b["callback_data"] for row in buttons for b in row
                     if b["callback_data"].split(":")[::2] == [action, str(arg)]]
            cb = {"id": str(n), "from": user, "chat_instance": "77", "message": api.last, "data": data}
            await app.process_update(Update.de_json(dict(update_id=n, callback_query=cb), client))

        await message(text="/connect@split_test_bot")
        self.assertIn(CHAT["id"], allowed)
        return api, db, scanner, message, press

    async def test_group_photo_votes_review_and_confirmation(self):
        api, db, scanner, message, press = await self.connected_group()
        scanner.scan.return_value = Receipt([Item("Чай", 12501), Item("Сырники", 21000)], 33501)
        await message(text="/check@split_test_bot")
        self.assertIn("фото", api.last["text"])
        await message(reply_to_message=api.last, photo=[dict(FILE, width=80, height=80)])
        await asyncio.wait_for(api.edited.wait(), 2)  # OCR handler runs in the background.
        scanner.scan.assert_called_once_with(b"photo")
        self.assert_mentions(api, OWNER)
        await press(OWNER, "item", 0)
        await press(FRIEND, "item", 0)
        self.assert_mentions(api, OWNER, FRIEND)
        await press(FRIEND, "item", 1)
        await press(OWNER, "review")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("62,51", api.last["text"])
        self.assertIn("272,50", api.last["text"])
        await press(FRIEND, "save")
        self.assertEqual(db.debts(CHAT["id"]), [])
        await press(OWNER, "save")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertEqual(db.debts(CHAT["id"]), [(FRIEND["id"], OWNER["id"], 27250)])
        await message(text="/balance@split_test_bot")
        self.assertIn("Лёша → Маша", api.last["text"])
        self.assert_mentions(api, OWNER, FRIEND)

    async def test_group_expense_without_photo_through_settlement(self):
        api, db, scanner, message, press = await self.connected_group()
        chat = CHAT["id"]
        await message(text="/expense@split_test_bot 1 200,50 Такси до дома")
        self.assert_mentions(api, OWNER)
        self.assertIn("Такси до дома", api.last["text"])
        self.assertIn("1 200,50", api.last["text"])
        await press(FRIEND, "participate")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("600,25", api.last["text"])
        self.assertEqual(db.version(chat), 0)
        await press(OWNER, "review")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("Такси до дома", api.last["text"])
        self.assertIn("Лёша → Маша", api.last["text"])
        self.assertIn("600,25", api.last["text"])
        self.assertEqual(db.version(chat), 0)
        await press(FRIEND, "save")
        self.assertEqual(db.version(chat), 0)
        await press(OWNER, "save")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("Такси до дома", api.last["text"])
        self.assertEqual(db.debts(chat), [(FRIEND["id"], OWNER["id"], 60025)])
        await message(text="/balance@split_test_bot")
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("Лёша → Маша", api.last["text"])
        self.assertIn("600,25", api.last["text"])
        await message(text="/paid@split_test_bot")
        await press(FRIEND, "paid", FRIEND["id"])
        self.assertEqual(db.debts(chat), [(FRIEND["id"], OWNER["id"], 60025)])
        await press(OWNER, "paid", FRIEND["id"])
        self.assertEqual(db.debts(chat), [])
        await message(text="/balance@split_test_bot")
        self.assertIn("Долгов нет", api.last["text"])
        self.assert_mentions(api)
        scanner.scan.assert_not_called()

    async def test_only_selected_people_are_mentioned_outside_expense_title(self):
        api, db, _, message, press = await self.connected_group()
        friend = dict(FRIEND, first_name="Лёша🦊")
        db.join(CHAT["id"], friend["id"], friend["first_name"])
        db.join(CHAT["id"], 30, "Ира")
        title = '🚕 Маша & <b>Лёша🦊</b> <a href="tg://user?id=30">Ира</a>'
        await message(text=f"/expense 1200 {title}")
        self.assert_mentions(api, OWNER, label=title)
        buttons = api.last["reply_markup"]["inline_keyboard"]
        persons = [b["text"] for row in buttons for b in row if b["callback_data"].startswith("person:")]
        self.assertCountEqual(persons, ["✓ Маша", "○ Лёша🦊", "○ Ира"])
        await press(OWNER, "person", 30)
        await press(OWNER, "person", 30)
        self.assert_mentions(api, OWNER, label=title)
        await press(OWNER, "person", friend["id"])
        self.assert_mentions(api, OWNER, friend, label=title)
        await press(OWNER, "review")
        self.assert_mentions(api, OWNER, friend, label=title)
        await press(OWNER, "save")
        self.assert_mentions(api, OWNER, friend, label=title)
        await message(text="/balance")
        self.assert_mentions(api, OWNER, friend)
