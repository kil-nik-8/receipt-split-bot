from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import Update
from telegram.ext import ApplicationHandlerStop

from macos import connect, service, secret


class MacServiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        for obj in (connect, service):
            field = patch.object(obj, "DATA", Path(work.name))
            field.start()
            self.addCleanup(field.stop)
        self.bot = S(id=123, username="my_test_bot",
                     get_webhook_info=AsyncMock(return_value=S(url="")))
        self.app = S(bot=self.bot, stop_running=Mock(), add_handler=Mock(),
                     bot_data={"receipt_bot": Mock(mini=None)})
        self.allowed = set()
        service.add_pairing(self.app, self.allowed, "my_test_bot")
        self.start, self.group, self.guard = [c.args[0] for c in self.app.add_handler.call_args_list]

    def test_expiry_and_renewal(self):
        with patch.object(connect.time, "time", return_value=100):
            key = connect.pairing_key(123)
        self.assertNotIn(key, (connect.DATA / "pair.json").read_text())
        self.assertFalse(connect.claim(key, 123, 44))
        key = connect.pairing_key(123)
        self.assertFalse(connect.claim(key, 77, 44))
        self.assertFalse(connect.claim("wrong", 123, 44))
        self.assertTrue(connect.claim(key, 123, 44))
        self.assertFalse(connect.claim(key, 123, 45))
        self.assertIsNone(connect.owner(999))
        self.assertEqual(connect.owner(123), 44)

    async def test_ignore_unpaired_updates_and_bind_only_a_private_chat(self):
        start, guard = self.start.callback, self.guard.callback
        context = S(bot=self.bot, args=[connect.pairing_key(123)])
        update = S(message=AsyncMock(), effective_chat=S(id=-2, type="group"),
                   effective_user=S(id=44, is_bot=False))
        await start(update, context)
        with self.assertRaises(ApplicationHandlerStop):
            await guard(update, context)
        self.assertFalse(self.allowed)
        update.effective_chat = S(id=44, type="private")
        with self.assertRaises(ApplicationHandlerStop):
            await start(update, context)
        await guard(update, context)
        self.assertEqual(self.allowed, {44})
        self.allowed.clear()
        await self.app.post_init(self.app)
        self.assertEqual(self.allowed, {44})
        self.app.stop_running.assert_not_called()
        update.effective_chat = S(id=99, type="private")
        with self.assertRaises(ApplicationHandlerStop):
            await guard(update, context)

    def group_command(self, command, user=44, chat=-2, kind="group"):
        update = S(effective_user=S(id=user, is_bot=False), effective_chat=S(id=chat, type=kind),
                   message=S(text=command, sender_chat=None, reply_text=AsyncMock()))
        return update, S(bot=self.bot, args=command.split()[1:])

    async def test_group_opt_in_and_revocation_survive_restart(self):
        self.assertTrue(connect.claim(connect.pairing_key(123), 123, 44))
        await self.app.post_init(self.app)
        first = self.group_command("/start@my_test_bot split")
        second = self.group_command("/connect@my_test_bot", chat=-1007, kind="supergroup")
        for update, context in (first, second):
            with self.assertRaises(ApplicationHandlerStop):
                await self.group.callback(update, context)
            self.assertIn("/check@my_test_bot", update.message.reply_text.await_args.args[0])
            await self.guard.callback(update, context)
        self.assertEqual(self.allowed, {44, -2, -1007})
        self.assertEqual(service.linked_groups(123, 44), {-2, -1007})
        self.assertFalse(service.linked_groups(777, 44))
        self.assertFalse(service.linked_groups(123, 55))
        self.assertEqual(service.groups_file(123).stat().st_mode & 0o777, 0o600)
        self.allowed.clear()
        await self.app.post_init(self.app)
        self.assertEqual(self.allowed, {44, -2, -1007})
        await self.group.callback(*self.group_command("/disconnect", user=55))
        self.assertIn(-2, self.allowed)
        self.app.bot_data["receipt_bot"].forget_chat.assert_not_called()
        with self.assertRaises(ApplicationHandlerStop):
            await self.group.callback(*self.group_command("/disconnect@my_test_bot"))
        self.app.bot_data["receipt_bot"].forget_chat.assert_called_once_with(-2)
        with self.assertRaises(ApplicationHandlerStop):
            await self.guard.callback(*first)
        await self.app.post_init(self.app)
        self.assertEqual(self.allowed, {44, -1007})
        self.assertEqual(service.linked_groups(123, 44), {-1007})

    async def test_group_commands_require_paired_owner_and_explicit_invitation(self):
        await self.group.callback(*self.group_command("/start split"))
        self.assertFalse(self.allowed)
        self.assertTrue(connect.claim(connect.pairing_key(123), 123, 44))
        await self.app.post_init(self.app)
        anonymous, ctx = self.group_command("/connect")
        anonymous.message.sender_chat = anonymous.effective_chat
        for update, context in (self.group_command("/start"), self.group_command("/start wrong"),
                                self.group_command("/connect", user=55), (anonymous, ctx),
                                self.group_command("/start split", user=55),
                                self.group_command("/connect", chat=55, kind="private")):
            await self.group.callback(update, context)
            update.message.reply_text.assert_not_awaited()
        self.assertEqual(self.allowed, {44})
        self.assertFalse(service.groups_file(123).exists())
        with self.assertRaises(ApplicationHandlerStop):
            await self.guard.callback(*self.group_command("/check"))

    async def test_invalid_group_file_and_failed_write_never_add_access(self):
        self.assertTrue(connect.claim(connect.pairing_key(123), 123, 44))
        path = service.groups_file(123)
        path.write_text("{", encoding="utf-8")
        await self.app.post_init(self.app)
        self.assertEqual(self.allowed, {44})
        connect.write_file(path, {"owner": 44, "groups": [-2, 55]})
        await self.app.post_init(self.app)
        self.assertEqual(self.allowed, {44})
        with patch.object(service, "write_file", side_effect=OSError):
            with self.assertRaises(ApplicationHandlerStop):
                await self.group.callback(*self.group_command("/connect"))
        self.assertEqual(self.allowed, {44})

    async def test_malformed_group_command_cannot_authorize_a_chat(self):
        self.assertTrue(connect.claim(connect.pairing_key(123), 123, 44))
        await self.app.post_init(self.app)
        for text in ("/disconnect.", "/start.", "/connect.", "/connect@", "/start@my_test_bot:", "/connect@other_bot"):
            await self.group.callback(*self.group_command(text))
            self.assertEqual(self.allowed, {44}, text)
            self.assertFalse(service.groups_file(123).exists())

    def test_group_command_dispatch(self):
        def update(text, key="message"):
            return Update.de_json({"update_id": 1, key: {
                "message_id": 2, "date": 1, "chat": {"id": -2, "type": "supergroup"},
                "from": {"id": 44, "is_bot": False, "first_name": "A"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}],
            }}, self.bot)
        data = update("/start@my_test_bot split")
        self.assertEqual(self.group.check_update(data)[0], ["split"])
        self.assertFalse(self.start.check_update(data))
        self.assertTrue(self.group.check_update(update("/connect@my_test_bot")))
        self.assertFalse(self.group.check_update(update("/connect@other_bot")))
        self.assertFalse(self.group.check_update(update("/connect", "edited_message")))

    async def test_wrong_bot_and_existing_webhook(self):
        self.bot.username = "other"
        await self.app.post_init(self.app)
        self.app.stop_running.assert_called_once()
        self.bot.get_webhook_info.assert_not_called()
        self.bot.username = "my_test_bot"
        self.bot.get_webhook_info.return_value = S(url="https://example.org/hook")
        await self.app.post_init(self.app)
        self.assertEqual(self.app.stop_running.call_count, 2)
        self.assertNotIn("example.org", (connect.DATA / "status.json").read_text())

    def test_keychain_command_never_contains_token_in_argv(self):
        value = "123456:" + "x" * 36
        with patch.object(secret.subprocess, "run") as call:
            call.return_value = S(returncode=0, stdout=value.encode())
            secret.store(value)
            for args in call.call_args_list:
                self.assertNotIn(value, str(args.args))
        with self.assertRaises(ValueError):
            secret.store(value + "\nhelp")
