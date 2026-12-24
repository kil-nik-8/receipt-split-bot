"""Exercise the Telegram dispatcher and wire format without contacting Telegram."""
import asyncio
import json
from decimal import Decimal
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from telegram import ChatMemberMember, Message, MessageEntity, Update, User
from telegram.ext import ExtBot
from telegram.request import BaseRequest

from macos import connect, service
from receiptbot.bot import build_app
from receiptbot.currency import Quote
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
        self.requests = []
        self.replies = []
        self.deleted = []
        self.can_delete = False
        self.menus = {}

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        self.requests.append(endpoint)
        if endpoint == "receipt.jpg":
            return 200, b"photo"
        if endpoint in ("getMyCommands", "setMyCommands"):
            p = request_data.parameters
            assert p["scope"] == {"type": "chat", "chat_id": CHAT["id"]}
            if endpoint == "getMyCommands":
                result = self.menus.get(CHAT["id"], [])
            else:
                self.menus[CHAT["id"]] = p["commands"]
                result = True
        elif endpoint == "getChatMember":
            assert request_data.parameters["user_id"] == BOT["id"]
            result = dict(status="member", user=BOT)
            if self.can_delete:
                result.update(status="administrator", can_be_edited=False, is_anonymous=False,
                              can_manage_chat=True, can_delete_messages=True, can_manage_video_chats=False,
                              can_restrict_members=False, can_promote_members=False, can_change_info=False,
                              can_invite_users=False, can_post_stories=False, can_edit_stories=False,
                              can_delete_stories=False)
        elif endpoint in ("deleteMessage", "deleteMessages"):
            p = request_data.parameters
            assert p["chat_id"] == CHAT["id"]
            self.deleted.extend(p["message_ids"] if endpoint == "deleteMessages" else [p["message_id"]])
            result = True
        elif endpoint in ("sendMessage", "editMessageText"):
            p = request_data.parameters
            if p["chat_id"] == FRIEND["id"]:
                assert "web_app" in p["reply_markup"]["inline_keyboard"][0][0]
            else:
                assert p["chat_id"] == CHAT["id"]
            if endpoint == "sendMessage":
                self.last_send = p
            self.last = {"message_id": p.get("message_id") or next(self.ids), "date": 1,
                         "chat": CHAT if p["chat_id"] < 0 else {"type": "private", "id": p["chat_id"]},
                         "from": BOT, "text": p["text"]}
            if p.get("message_thread_id"):
                self.last.update(is_topic_message=True, message_thread_id=p["message_thread_id"])
            if p.get("entities"):
                assert not p.get("parse_mode")
                self.last["entities"] = p["entities"]
            if "inline_keyboard" in p.get("reply_markup", {}):
                self.last["reply_markup"] = p["reply_markup"]
            if endpoint == "editMessageText":
                self.edited.set()
            self.replies.append(self.last)
            result = self.last
        else:
            result = {"getMe": BOT, "getWebhookInfo": dict(url="", has_custom_certificate=False,
                                                           pending_update_count=0),
                      "getFile": dict(FILE, file_path="receipt.jpg"), "answerCallbackQuery": True}[endpoint]
        return 200, json.dumps({"ok": True, "result": result}).encode()


class GroupFlowTest(IsolatedAsyncioTestCase):
    def assert_expense_prompt(self, api, source):
        markup = api.last_send.get("reply_markup", {})
        self.assertTrue(markup.get("force_reply"))
        self.assertTrue(markup.get("selective"))
        self.assertEqual(api.last_send["reply_parameters"]["message_id"], source)
        self.assertNotIn("#деньги", api.last["text"])

    def assert_people(self, api, *expected):
        buttons = api.last["reply_markup"]["inline_keyboard"]
        persons = [b["text"] for row in buttons for b in row if b.get("callback_data", "").startswith("person:")]
        self.assertCountEqual(persons, expected)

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

    async def connected_group(self, *, connect_now=True):
        root = Path(self.enterContext(TemporaryDirectory()))
        for module in (service, connect):
            self.enterContext(patch.object(module, "DATA", root))
        self.assertTrue(connect.claim(connect.pairing_key(BOT["id"]), BOT["id"], OWNER["id"]))
        api = OfflineTelegram()
        client = ExtBot("101:test", request=api, get_updates_request=OfflineTelegram())
        db, allowed = Ledger(":memory:"), set()
        self.addCleanup(db.db.close)
        app = build_app("", db, allowed, client=client, group_sharing=True)
        self.app = app
        service.add_pairing(app, allowed, BOT["username"])
        scanner = app.bot_data["receipt_bot"].scanner = Mock()
        await self.enterAsyncContext(app)
        await app.post_init(app)
        await app.start()
        self.addAsyncCleanup(app.stop)
        ids = count(1)

        async def message(*, sender=OWNER, edited=False, **fields):
            n = next(ids)
            msg = {"message_id": n, "date": 1, "chat": CHAT, "from": sender, **fields}
            if msg.get("text", "").startswith("/"):
                command = msg["text"].split()[0]
                msg["entities"] = [dict(type="bot_command", offset=0, length=len(command))]
            kind = "edited_message" if edited else "message"
            await app.process_update(Update.de_json({"update_id": n, kind: msg}, client))
            return n

        async def press(user, action, arg=0):
            n = next(ids)
            buttons = api.last["reply_markup"]["inline_keyboard"]
            data, = [b["callback_data"] for row in buttons for b in row
                     if b.get("callback_data", "").split(":")[::2] == [action, str(arg)]]
            cb = {"id": str(n), "from": user, "chat_instance": "77", "message": api.last, "data": data}
            await app.process_update(Update.de_json(dict(update_id=n, callback_query=cb), client))

        if connect_now:
            await message(text="/connect@split_test_bot")
            self.assertIn(CHAT["id"], allowed)
        return api, db, scanner, message, press

    async def test_unlinked_group_gets_setup_help_without_access_or_recording_people(self):
        api, db, scanner, message, _ = await self.connected_group(connect_now=False)
        chat = CHAT["id"]
        for command in ("/app@split_test_bot", "/start", "/help@split_test_bot", "/balance@split_test_bot",
                        "/connect@split_test_bot лишнее", "/expense 1200 Такси"):
            before = len(api.replies)
            await message(text=command)
            self.assertEqual(len(api.replies), before + 1, command)
            self.assertIn("/connect@split_test_bot", api.last["text"])
            self.assertNotIn("reply_markup", api.last)
        await message(sender=FRIEND, text="/connect@split_test_bot")
        self.assertIn("владел", api.last["text"].lower())
        self.assertNotIn(OWNER["first_name"], api.last["text"])
        await message(sender=BOT, sender_chat=CHAT, text="/connect@split_test_bot")
        self.assertIn("личн", api.last["text"].lower())
        before = len(api.replies)
        await message(text="Привет")
        await message(text="/connect@another_bot")
        await message(text="/app@split_test_bot", edited=True)
        await message(sender=BOT, text="/connect@split_test_bot")
        await message(photo=[dict(FILE, width=80, height=80)])
        self.assertEqual(len(api.replies), before)
        self.assertNotIn(chat, self.app.bot_data["receipt_bot"].allowed)
        self.assertFalse(service.groups_file(BOT["id"]).exists())
        self.assertEqual(db.members(chat), {})
        self.assertEqual(db.version(chat), 0)
        self.assertFalse(api.deleted)
        scanner.scan.assert_not_called()
        await message(text="/connect@split_test_bot")
        self.assertIn("Группа подключена", api.last["text"])
        await message(text="/balance@split_test_bot")
        self.assertIn("Долгов нет", api.last["text"])

    async def test_only_stock_menu_is_updated_to_describe_silent_commands(self):
        api, _, _, _, _ = await self.connected_group()
        chat = CHAT["id"]
        previous = [command.to_dict() for command in service.PREVIOUS_GROUP_MENU]
        custom = [dict(previous[0], description="Наше меню"), *previous[1:]]
        api.menus[chat] = custom
        await service.ensure_group_menu(self.app.bot, chat)
        self.assertEqual(api.menus[chat], custom)
        api.menus[chat] = previous
        await service.ensure_group_menu(self.app.bot, chat)
        await service.ensure_group_menu(self.app.bot, chat)
        self.assertEqual(api.requests.count("setMyCommands"), 1)
        menu = {c["command"]: c["description"] for c in api.menus[chat]}
        for cmd in ("check", "expense", "paid"):
            self.assertIn("/app", menu[cmd])

    async def test_collector_group_and_private_launch(self):
        from aiohttp.web import TCPSite

        # Use the actual Telegram dispatcher and an ephemeral HTTP listener.
        with patch("receiptbot.mini.web.TCPSite", side_effect=lambda r, h, p: TCPSite(r, h, 0)):
            with patch.dict("os.environ", COLLECTOR_URL="https://example.org", COLLECTOR_CHAT=str(CHAT["id"])):
                api, db, _, message, press = await self.connected_group()
        self.addAsyncCleanup(self.app.post_stop, self.app)
        self.assertIn("app", [c["command"] for c in api.menus[CHAT["id"]]])
        await message(sender=FRIEND, text="/app@split_test_bot")
        button = api.last["reply_markup"]["inline_keyboard"][0][0]
        mini = self.app.bot_data["receipt_bot"].mini
        view = "group_" + mini.key(CHAT["id"])
        self.assertEqual(button["url"], "https://t.me/split_test_bot?start=" + view)
        friend = ChatMemberMember(User(**FRIEND))
        with patch.object(ExtBot, "get_chat_member", AsyncMock(return_value=friend)):
            await message(sender=FRIEND, chat={"type": "private", "id": FRIEND["id"]}, text="/start " + view)
        button = api.last["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button["web_app"]["url"], "https://example.org/?launch=" + view)
        with patch.dict(BOT, has_main_web_app=True):
            await message(text="/app")
        self.assertEqual(api.last["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://t.me/split_test_bot?startapp=" + view)
        chat, uid = CHAT["id"], OWNER["id"]
        before = len(api.replies)
        await message(text="/expense 150 Такси", is_topic_message=True, message_thread_id=42)
        self.assertEqual(len(api.replies), before)
        self.assertEqual(db.debts(chat), [])
        ((cid, mid), draft), = mini.bot.drafts.items()
        self.assertEqual((cid, draft.owner, draft.expense_name, draft.total), (chat, uid, "Такси", 15000))
        self.assertEqual(draft.thread_id, 42)
        self.assertEqual(mini.entries[chat, uid][2], mid)
        self.assertTrue(draft.pending_currency)
        self.assertTrue(draft.app_url.startswith("https://t.me/split_test_bot?startapp=receipt_" + mini.key(chat) + "_"))
        self.assertLessEqual(len(draft.app_url.split("=")[-1]), 64)
        await message(text="/check", sender=FRIEND)
        self.assertEqual(mini.entries[chat, FRIEND["id"]][1], "check")
        self.assertEqual(mini.entries[chat, uid][2], mid)
        await message(text="/expense", sender=FRIEND)
        self.assertEqual(mini.entries[chat, FRIEND["id"]][1], "expense")
        await message(text="/expense abc", sender=FRIEND)
        self.assertTrue(mini.entries[chat, FRIEND["id"]][3])
        await message(text="/join", sender=FRIEND)
        self.assertIn(FRIEND["id"], db.members(chat))
        await message(text="/paid")
        self.assertEqual(mini.entries[chat, uid][1], "balance")
        self.assertEqual(len(api.replies), before)
        with patch.dict(BOT, has_main_web_app=True):
            await message(text="/balance")
        self.assertIn("Долгов нет", api.last["text"])
        self.assertEqual(len(api.replies), before + 1)
        self.assertEqual(api.last["reply_markup"]["inline_keyboard"][0][0]["url"],
                         "https://t.me/split_test_bot?startapp=" + view)
        # A second chat can be connected while the same polling process is running.
        with patch.dict(CHAT, id=-81, title="Поездка"), patch.dict(BOT, has_main_web_app=True):
            await message(text="/connect")
            self.assertIn("/app@split_test_bot", api.last["text"])
            self.assertEqual(api.menus[-81], api.menus[-77])
            self.assertEqual(api.requests.count("setMyCommands"), 2)
            await message(text="/connect")
            self.assertEqual(api.requests.count("setMyCommands"), 2)
            await message(text="/app@split_test_bot")
            other = api.last["reply_markup"]["inline_keyboard"][0][0]["url"]
            self.assertEqual(other, "https://t.me/split_test_bot?startapp=group_" + mini.key(-81))
            self.assertNotIn(view, other)
            await message(text="/disconnect")
            self.assertFalse(mini.enabled(-81))
        self.assertTrue(mini.enabled(CHAT["id"]))

    async def test_mini_explicit_photos_and_private_share_are_silent(self):
        from receiptbot.bot import Draft
        from receiptbot.mini import Mini
        from types import SimpleNamespace
        api, db, scanner, message, _ = await self.connected_group()
        bot = self.app.bot_data["receipt_bot"]
        mini = bot.mini = Mini(self.app, "https://example.org")
        chat, user = CHAT["id"], OWNER["id"]
        before = len(api.replies)
        pic = [dict(FILE, width=80, height=80)]
        scanner.scan.return_value = Receipt([Item("Чай", 200)], 200)
        await message(photo=pic, caption="/check@another_bot")
        await message(photo=pic, reply_to_message=api.last)
        await asyncio.sleep(0)
        scanner.scan.assert_not_called()
        await message(photo=pic, caption="/check@split_test_bot")

        async def wait_for_scan():
            for _ in range(100):
                if (chat, user) in mini.entries and mini.entries[chat, user][1] != "scanning":
                    return mini.entries.pop((chat, user))
                await asyncio.sleep(0.01)
            self.fail("No silent draft after /check")
        mid = (await wait_for_scan())[2]
        self.assertEqual(bot.drafts[chat, mid].photo_file_id, "img")
        self.assertEqual(bot.drafts[chat, mid].owner, user)
        self.assertTrue(bot.drafts[chat, mid].pending_currency)
        original = dict(chat=CHAT, message_id=66, photo=pic, date=1, **{"from": OWNER})
        await message(text="/check", reply_to_message=original)
        self.assertEqual((await wait_for_scan())[2], mid)
        self.assertEqual(len(bot.drafts), 1)
        scanner.scan.side_effect = ValueError()
        await message(photo=pic, caption="/check")
        self.assertIn("прочитать", (await wait_for_scan())[3])
        personal = Draft(user, "private", Receipt([Item("Вода", 500)], 500), private=True,
                         destinations={chat: CHAT["title"]})
        await bot.share(personal, chat, User(**OWNER), SimpleNamespace(bot=self.app.bot))
        self.assertTrue(personal.app_url)
        self.assertEqual(len(bot.drafts), 2)
        self.assertEqual(len(api.replies), before)
        self.assertEqual(db.debts(chat), [])
        await message(text="/disconnect")
        self.assertFalse(bot.drafts)
        self.assertFalse(mini.entries)

    async def test_slow_chat_scan_does_not_replace_a_newer_expense_on_launch(self):
        from receiptbot.mini import Mini

        api, db, scanner, message, _ = await self.connected_group()
        bot = self.app.bot_data["receipt_bot"]
        mini = bot.mini = Mini(self.app, "https://example.org")
        chat, user = CHAT["id"], OWNER["id"]
        scanner.scan.return_value = Receipt([Item("Чай", 200)], 200)
        before = len(api.replies)
        async with bot.lock:
            await asyncio.wait_for(message(photo=[dict(FILE, width=80, height=80)], caption="/check"), 2)
            self.assertEqual(mini.entries[chat, user][1], "scanning")
            await message(text="/expense 150 Такси")
            expense = mini.entries[chat, user][2]
            self.assertEqual(bot.drafts[chat, expense].expense_name, "Такси")
        for _ in range(100):
            if len(bot.drafts) == 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(len(bot.drafts), 2)
        self.assertEqual(mini.entries[chat, user][2], expense)
        self.assertEqual(len(api.replies), before)
        self.assertEqual(db.debts(chat), [])

    async def test_latest_reply_per_command_shared_by_group_members(self):
        api, db, _, message, _ = await self.connected_group()
        connected = api.last["message_id"]
        await message(text="/balance@split_test_bot")
        balance = api.last["message_id"]
        await message(text="/help")
        help_id = api.last["message_id"]
        self.assertEqual(api.deleted, [])
        await message(text="/BALANCE", sender=FRIEND)
        requests = [r for r in api.requests if r != "getChatMember"]
        self.assertEqual(requests[-2:], ["sendMessage", "deleteMessages"])
        self.assertEqual(api.deleted, [balance])
        latest = api.last["message_id"]
        await message(text="/help@split_test_bot")
        await message(text="/connect")
        await message(text="/balance")
        self.assertEqual(api.deleted, [balance, help_id, connected, latest])
        self.assertFalse(any("#деньги" in m["text"] for m in api.replies))
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_expense_hints_are_replaced_per_person_and_topic_without_admin_rights(self):
        api, db, _, message, _ = await self.connected_group()
        topic = dict(is_topic_message=True, message_thread_id=42)
        await message(text="/expense", **topic)
        first = api.last["message_id"]
        self.assertNotIn("#деньги", api.last["text"])
        await message(text="/expense", sender=FRIEND, **topic)
        await message(text="/expense", is_topic_message=True, message_thread_id=43)
        self.assertEqual(api.deleted, [])
        await message(text="/expense@split_test_bot", **topic)
        second = api.last["message_id"]
        self.assertNotEqual(first, second)
        self.assertEqual(api.deleted, [first])
        await message(text="/expense 250 🚕 Такси", **topic)
        self.assertEqual(api.deleted, [first, second])
        self.assertEqual(api.last["text"].count("#деньги"), 1)
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_cancelled_expense_is_temporary_but_active_draft_survives(self):
        api, _, _, message, press = await self.connected_group()
        await message(text="/expense 250 Такси")
        cancelled = api.last["message_id"]
        await press(OWNER, "cancel")
        self.assertNotIn("#деньги", api.last["text"])
        await message(text="/expense 125 Кофе")
        self.assertEqual(api.deleted, [cancelled])
        await message(text="/expense 700 Обед")
        self.assertEqual(api.deleted, [cancelled])

    async def test_menu_expense_reply_starts_vote_only_for_author_in_same_topic_once(self):
        api, db, _, message, press = await self.connected_group()
        topic = dict(is_topic_message=True, message_thread_id=42)
        command = await message(text="/expense@split_test_bot", **topic)
        self.assert_expense_prompt(api, command)
        prompt = api.last
        answer = dict(text="1 200,50 Такси", reply_to_message=prompt)
        await message(text=answer["text"], **topic)
        await message(sender=FRIEND, **answer, **topic)
        await message(is_topic_message=True, message_thread_id=43, **answer)
        self.assertIs(api.last, prompt)
        self.assertEqual(api.deleted, [])

        await message(**answer, **topic)
        draft = api.last
        self.assertEqual(draft["message_thread_id"], 42)
        self.assertIn("1 200,50", draft["text"])
        self.assertIn("#деньги", draft["text"])
        self.assert_mentions(api, OWNER, label="Такси")
        self.assertIn("в какой валюте", draft["text"])
        self.assert_people(api)
        self.assertEqual(api.deleted, [prompt["message_id"]])
        await message(**answer, **topic)
        self.assertIs(api.last, draft)
        await press(FRIEND, "currency", "RUB")
        self.assertIs(api.last, draft)
        await press(OWNER, "currency", "RUB")
        self.assertEqual(api.last["message_id"], draft["message_id"])
        self.assert_people(api, "✓ Маша", "○ Лёша")
        await press(FRIEND, "participate")
        await press(OWNER, "review")
        self.assertEqual(db.version(CHAT["id"]), 0)
        await press(OWNER, "save")
        self.assertEqual(db.debts(CHAT["id"]), [(FRIEND["id"], OWNER["id"], 60025)])
        self.assertEqual(api.deleted, [prompt["message_id"]])

    async def test_admin_removes_only_the_accepted_input_after_publishing_the_debt(self):
        api, db, _, message, press = await self.connected_group()
        api.can_delete = True
        command = await message(text="/expense")
        prompt = api.last
        self.assertEqual(api.deleted, [command])
        await message(sender=FRIEND, text="1000 Мой расход", reply_to_message=prompt)
        answer = await message(text="1 200 Такси", reply_to_message=prompt)
        await press(OWNER, "currency", "RUB")
        await press(FRIEND, "participate")
        await press(OWNER, "review")
        await press(FRIEND, "save")
        self.assertEqual(api.deleted, [command, prompt["message_id"]])
        self.assertEqual(db.version(CHAT["id"]), 0)
        await press(OWNER, "save")
        self.assertIn("Расход учтён", api.last["text"])
        self.assertIn("Такси", api.last["text"])
        self.assertEqual(db.debts(CHAT["id"]), [(FRIEND["id"], OWNER["id"], 60000)])
        self.assertEqual(api.deleted, [command, prompt["message_id"], answer])
        self.assertEqual(api.requests[-3:], ["editMessageText", "getChatMember", "deleteMessage"])

    async def test_cancel_does_not_remove_the_expense_answer(self):
        api, db, _, message, press = await self.connected_group()
        api.can_delete = True
        await message(text="/balance")
        await press(FRIEND, "expense")
        answer = await message(sender=FRIEND, text="600 Метро", reply_to_message=api.last)
        await press(FRIEND, "cancel")
        self.assertNotIn(answer, api.deleted)
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_expense_invalid_reply_offers_a_new_prompt(self):
        api, db, _, message, _ = await self.connected_group()
        command = await message(text="/expense")
        self.assert_expense_prompt(api, command)
        first = api.last
        invalid = await message(text="0 Такси", reply_to_message=first)
        self.assert_expense_prompt(api, invalid)
        retry = api.last
        self.assertEqual(api.deleted, [first["message_id"]])
        await message(text="600 Такси", reply_to_message=first)
        self.assertIs(api.last, retry)
        await message(text="600 Такси", reply_to_message=retry)
        self.assertIn("600,00", api.last["text"])
        self.assertIn("#деньги", api.last["text"])
        self.assertEqual(api.deleted, [first["message_id"], retry["message_id"]])
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_reconnect_does_not_restore_stale_expense_prompt(self):
        api, _, _, message, _ = await self.connected_group()
        await message(text="/expense")
        previous = api.last
        await message(text="/disconnect")
        await message(text="/connect")
        connected = api.last
        await message(text="400 Чай", reply_to_message=previous)
        self.assertIs(api.last, connected)

    async def test_add_expense_button_targets_the_clicker_in_the_same_topic(self):
        api, db, _, message, press = await self.connected_group()
        topic = dict(is_topic_message=True, message_thread_id=42)
        for command in ("/balance", "/help"):
            await message(text=command, **topic)
            await press(FRIEND, "expense")
            prompt = api.last
            self.assertTrue(api.last_send["reply_markup"]["force_reply"])
            self.assertTrue(api.last_send["reply_markup"]["selective"])
            self.assert_mentions(api, FRIEND)
            self.assertEqual(prompt["message_thread_id"], 42)
            await message(text="800 Вода", reply_to_message=prompt, **topic)
            self.assertIs(api.last, prompt)
            await message(sender=FRIEND, text="800 Вода", reply_to_message=prompt, **topic)
            self.assertIn("Вода", api.last["text"])
            self.assert_mentions(api, FRIEND)
            self.assertIn(prompt["message_id"], api.deleted)
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_money_messages_are_tagged_and_survive_other_commands(self):
        api, _, _, message, _ = await self.connected_group()
        await message(text="/expense 125 Кофе")
        draft = api.last
        self.assertEqual(draft["text"].count("#деньги"), 1)
        await message(text="/total 350")
        error = api.last["message_id"]
        self.assertNotIn("#деньги", api.last["text"])
        await message(text="/total 350", reply_to_message=draft)
        self.assertEqual(api.deleted, [error])
        self.assertEqual(api.last["message_id"], draft["message_id"])
        self.assertIn("#деньги", api.last["text"])
        await message(text="/total 400", reply_to_message=api.last)
        await message(text="/expense 700 Обед")
        self.assertEqual(api.deleted, [error])

    async def test_each_remaining_command_replaces_its_own_reply(self):
        api, _, _, message, _ = await self.connected_group()
        for cmd in ("start", "join", "stats", "id", "remind", "item", "total", "disconnect"):
            with self.subTest(command=cmd):
                before = list(api.deleted)
                await message(text=f"/{cmd}")
                old = api.last["message_id"]
                self.assertEqual(api.deleted, before)
                await message(text=f"/{cmd}@split_test_bot")
                self.assertNotEqual(api.last["message_id"], old)
                self.assertEqual(api.deleted, [*before, old])

    async def test_paid_and_balance_keep_separate_sets_of_pages(self):
        api, db, _, message, press = await self.connected_group()
        chat = CHAT["id"]
        db.join(chat, OWNER["id"], OWNER["first_name"])
        shares = {i: 500 for i in range(20, 45)}
        for i in shares:
            db.join(chat, i, f"Участник {i}")
        db.record(chat, "large", OWNER["id"], shares)
        await message(text="/balance")
        balance = [m["message_id"] for m in api.replies[1:]]
        self.assertEqual(len(balance), 2)
        await message(text="/paid")
        await press(OWNER, "paid", FRIEND["id"])
        paid = [m["message_id"] for m in api.replies[-2:]]
        self.assertEqual(len(set(paid)), 2)
        await message(text="/balance")
        self.assertEqual(api.deleted, balance)
        await message(text="/paid")
        self.assertEqual(api.deleted, balance + paid)
        self.assertEqual(len(db.debts(chat)), len(shares) - 1)

    async def test_group_messages_update_people_without_changing_the_split(self):
        api, db, scanner, message, press = await self.connected_group()
        chat = CHAT["id"]
        await message(text="/expense 1200 Такси")
        await press(OWNER, "currency", "RUB")
        self.assert_people(api, "✓ Маша")
        api.requests.clear()
        await message(sender=FRIEND, text="Уже выхожу")
        self.assertEqual(api.requests, [])
        self.assertEqual(db.members(chat), {10: "Маша", 20: "Лёша"})
        await press(OWNER, "refresh")
        self.assert_people(api, "✓ Маша", "○ Лёша")
        self.assert_mentions(api, OWNER)
        await press(OWNER, "person", FRIEND["id"])

        renamed = dict(FRIEND, first_name="Алексей")
        third = dict(FRIEND, id=30, first_name="Ира")
        api.requests.clear()
        await message(sender=renamed, text="На месте")
        await message(sender=third, photo=[dict(FILE, width=80, height=80)])
        await asyncio.sleep(0)  # Let the non-blocking photo handler run.
        self.assertEqual(api.requests, [])
        scanner.scan.assert_not_called()
        self.assertEqual(db.members(chat), {10: "Маша", 20: "Алексей", 30: "Ира"})
        await press(OWNER, "refresh")
        self.assert_people(api, "✓ Маша", "✓ Алексей", "○ Ира")
        self.assert_mentions(api, OWNER, renamed)
        self.assertIn("Алексей 600,00", api.last["text"])
        self.assertEqual(db.version(chat), 0)
        self.assertEqual(db.debts(chat), [])

    async def test_text_reply_to_bot_also_registers_the_sender_silently(self):
        api, db, scanner, message, _ = await self.connected_group()
        api.requests.clear()
        await message(sender=FRIEND, text="Моя доля", reply_to_message=api.last)
        self.assertEqual(api.requests, [])
        self.assertEqual(db.members(CHAT["id"]), {FRIEND["id"]: FRIEND["first_name"]})
        self.assertNotIn("Моя доля", "\n".join(db.db.iterdump()))
        scanner.scan.assert_not_called()

    async def test_only_new_user_messages_in_connected_groups_update_people(self):
        api, db, scanner, message, _ = await self.connected_group()
        chat = CHAT["id"]
        initial = db.members(chat)
        api.requests.clear()
        await message(chat=dict(id=OWNER["id"], type="private"), text="Привет")
        self.assertEqual(db.members(OWNER["id"]), {})
        await message(sender=FRIEND, text="Правка", edited=True)
        await message(sender=BOT, text="От бота")
        await message(sender=FRIEND, text="От группы", sender_chat=CHAT)
        await message(sender=FRIEND, new_chat_members=[dict(FRIEND, id=30)])
        self.assertEqual(db.members(chat), initial)
        self.assertEqual(api.requests, [])

        await message(text="/disconnect")
        api.requests.clear()
        await message(sender=FRIEND, text="Привет")
        self.assertEqual(db.members(chat), initial)
        self.assertEqual(api.requests, [])
        scanner.scan.assert_not_called()

    async def test_only_owner_can_correct_a_short_receipt_before_item_voting(self):
        api, db, scanner, message, press = await self.connected_group()
        scanner.scan.return_value = Receipt([Item("Блюда", 1200000)], 1440000, 1440000,
                                            skipped=("Пирог", "Салат"))
        await message(caption="/check", photo=[dict(FILE, width=80, height=80)])
        await asyncio.wait_for(api.edited.wait(), 2)
        await press(OWNER, "currency", "RUB")
        draft = api.last
        self.assertIn("меньше итога (QR) на 2 400,00 ₽", draft["text"])
        self.assertIn("Возможные пропуски — «Пирог», «Салат»", draft["text"])
        self.assertIn("/item +", draft["text"])
        self.assertIn("/total", draft["text"])
        self.assertFalse(any(b["callback_data"].startswith("item:")
                             for row in draft["reply_markup"]["inline_keyboard"] for b in row))
        await message(sender=FRIEND, text="/total 12000", reply_to_message=draft)
        self.assertIn("свой открытый черновик", api.last["text"])
        await message(text="/item + 1300 Пирог", reply_to_message=draft)
        self.assertIn("меньше итога (QR) на 1 100,00 ₽", api.last["text"])
        self.assertNotIn("«Пирог»", api.last["text"])
        self.assertIn("Возможные пропуски — «Салат»", api.last["text"])
        await message(text="/item + 1100 Салат", reply_to_message=api.last)
        self.assertIn("Кто что заказал?", api.last["text"])
        self.assertNotIn("⚠", api.last["text"])
        self.assertNotIn("пропуски", api.last["text"])
        self.assertEqual(sum(b["callback_data"].startswith("item:")
                             for row in api.last["reply_markup"]["inline_keyboard"] for b in row), 3)
        self.assertEqual(db.version(CHAT["id"]), 0)

    async def test_failed_scan_and_receipt_without_transfers_are_temporary(self):
        api, db, scanner, message, press = await self.connected_group()
        scanner.scan.side_effect = [ValueError("invalid image"), Receipt([Item("Чай", 12500)], 12500)]
        await message(caption="/check", photo=[dict(FILE, width=80, height=80)])
        await asyncio.wait_for(api.edited.wait(), 2)
        failed = api.last["message_id"]
        self.assertNotIn("#деньги", api.last["text"])
        api.edited.clear()
        await message(caption="/check", photo=[dict(FILE, width=80, height=80)])
        await asyncio.wait_for(api.edited.wait(), 2)
        self.assertEqual(api.deleted, [failed])
        draft = api.last["message_id"]
        await press(OWNER, "currency", "RUB")
        await press(OWNER, "item")
        await press(OWNER, "review")
        await press(OWNER, "save")
        self.assertNotIn("#деньги", api.last["text"])
        self.assertEqual(db.version(CHAT["id"]), 0)
        await message(text="/check")
        self.assertEqual(api.deleted, [failed, draft])

    async def test_group_photo_votes_review_and_confirmation(self):
        api, db, scanner, message, press = await self.connected_group()
        scanner.scan.return_value = Receipt([Item("Чай", 12501), Item("Сырники", 21000)], 33501)
        await message(text="/check")
        first = api.last["message_id"]
        await message(sender=FRIEND, text="/check")
        self.assertEqual(api.deleted, [])
        await message(text="/check@split_test_bot")
        prompt = api.last["message_id"]
        self.assertEqual(api.deleted, [first])
        self.assertIn("фото", api.last["text"])
        self.assertNotIn("#деньги", api.last["text"])
        await message(reply_to_message=api.last, photo=[dict(FILE, width=80, height=80)])
        await asyncio.wait_for(api.edited.wait(), 2)  # OCR handler runs in the background.
        self.assertEqual(api.deleted, [first, prompt])
        preview = len(api.replies) - 1
        scanner.scan.assert_called_once_with(b"photo")
        self.assert_mentions(api, OWNER)
        self.assertIn("в какой валюте", api.last["text"])
        await press(OWNER, "currency", "RUB")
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
        self.assertTrue(all(m["text"].endswith("#деньги") for m in api.replies[preview:]))
        await message(text="/check")
        self.assertEqual(api.deleted, [first, prompt])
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
        await press(OWNER, "currency", "RUB")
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
        self.assertTrue(all(m["text"].endswith("#деньги") for m in api.replies[1:]))
        await message(text="/expense 200 Кофе")
        self.assertEqual(api.deleted, [])
        await message(text="/balance@split_test_bot")
        balance = api.last["message_id"]
        self.assert_mentions(api, OWNER, FRIEND)
        self.assertIn("Лёша → Маша", api.last["text"])
        self.assertIn("600,25", api.last["text"])
        await message(text="/paid@split_test_bot")
        paid = api.last["message_id"]
        await press(FRIEND, "paid", FRIEND["id"])
        self.assertEqual(db.debts(chat), [(FRIEND["id"], OWNER["id"], 60025)])
        await press(OWNER, "paid", FRIEND["id"])
        self.assertEqual(db.debts(chat), [])
        self.assertNotIn("#деньги", api.last["text"])
        await message(text="/balance@split_test_bot")
        self.assertIn("Долгов нет", api.last["text"])
        self.assert_mentions(api)
        self.assertEqual(api.deleted, [balance])
        await message(text="/paid", sender=FRIEND)
        self.assertEqual(api.deleted, [balance, paid])
        scanner.scan.assert_not_called()

    async def test_foreign_expense_in_non_ruble_group_through_settlement(self):
        api, db, _, message, press = await self.connected_group()
        chat = CHAT["id"]
        db.set_currency(chat, "JPY")
        # Entering an amount in reply to the menu prompt determines the time,
        # even if currency selection and confirmation happen much later.
        await message(text="/expense")
        at = 1_755_600_000
        await message(text="19,99 Ужин", date=at, reply_to_message=api.last)
        self.assertIn("Валюта долгов группы · JPY", api.last["text"])
        self.assertEqual(api.last["reply_markup"]["inline_keyboard"][0][0]["text"], "JPY")
        quote = Quote("EUR", "JPY", Decimal("150.01"), at, at - 90, "ExchangeRate.fun")
        with patch("receiptbot.fx.get_quote", return_value=quote) as lookup:
            await press(FRIEND, "currency", "EUR")
            lookup.assert_not_awaited()
            await press(OWNER, "currency", "EUR")
            self.assertIn("19,99 EUR → 2 999 JPY", api.last["text"])
            self.assertIn("ExchangeRate.fun", api.last["text"])
            self.assertNotIn("₽", api.last["text"])
            await press(FRIEND, "participate")
            await press(OWNER, "review")
            self.assertIn("Лёша → Маша · 1 499 JPY", api.last["text"])
            self.assertFalse(db.debts(chat))
            await press(OWNER, "save")
            self.assertIn("19,99 EUR → 2 999 JPY", api.last["text"])
            self.assertEqual(db.debts(chat), [(FRIEND["id"], OWNER["id"], 1499)])
            event, = db.recent_events(chat)
            self.assertEqual(event["amount"], 2999)
            self.assertEqual(event["originalTotal"], 1999)
            for key, value in quote.as_dict().items():
                self.assertEqual(event[key], value)
            await message(text="/balance")
            self.assertIn("1 499 JPY", api.last["text"])
            db.reminders(chat, True)
            await self.app.bot_data["receipt_bot"].remind(Mock(bot=self.app.bot))
            self.assertIn("1 499 JPY", api.last["text"])
            await message(text="/paid")
            self.assertIn("1 499 JPY", api.last["reply_markup"]["inline_keyboard"][0][0]["text"])
            await press(OWNER, "paid", FRIEND["id"])
            self.assertEqual(db.debts(chat), [])
            self.assertEqual(db.recent_events(chat)[0]["groupCurrency"], "JPY")
            lookup.assert_awaited_once_with("EUR", "JPY", at)

    async def test_conversion_keeps_ocr_item_votes_in_original_units(self):
        api, db, scanner, message, press = await self.connected_group()
        scanner.scan.return_value = Receipt([Item("Чай", 100), Item("Кофе", 200)], 300)
        at = 1_755_600_000
        await message(caption="/check", photo=[dict(FILE, width=80, height=80)], date=at)
        await asyncio.wait_for(api.edited.wait(), 2)
        quote = Quote("USD", "RUB", Decimal(90), at, at - 60, "ExchangeRate.fun")
        with patch("receiptbot.fx.get_quote", return_value=quote) as lookup:
            await press(OWNER, "currency", "USD")
            self.assertIn("3,00 USD → 270,00 ₽", api.last["text"])
            self.assertIn("Чай · 1,00 USD", api.last["text"])
            await press(FRIEND, "item", 0)
            self.assertIn("Лёша 90,00 ₽", api.last["text"])
            self.assertIn("Осталось распределить 2,00 USD", api.last["text"])
            await press(OWNER, "item", 1)
            await press(OWNER, "review")
            await press(OWNER, "save")
            self.assertEqual(db.debts(CHAT["id"]), [(FRIEND["id"], OWNER["id"], 9000)])
            lookup.assert_awaited_once_with("USD", "RUB", at)

    async def test_only_selected_people_are_mentioned_outside_expense_title(self):
        api, db, _, message, press = await self.connected_group()
        friend = dict(FRIEND, first_name="Лёша🦊")
        db.join(CHAT["id"], friend["id"], friend["first_name"])
        db.join(CHAT["id"], 30, "Ира")
        title = '🚕 Маша & <b>Лёша🦊</b> <a href="tg://user?id=30">Ира</a>'
        await message(text=f"/expense 1200 {title}")
        self.assert_mentions(api, OWNER, label=title)
        await press(OWNER, "currency", "RUB")
        self.assert_people(api, "✓ Маша", "○ Лёша🦊", "○ Ира")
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
