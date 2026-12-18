from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
import unittest
from unittest.mock import AsyncMock, Mock, patch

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
        self.app = S(bot=self.bot, stop_running=Mock(), add_handler=Mock())
        self.allowed = set()
        service.add_pairing(self.app, self.allowed, "my_test_bot")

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
        start, guard = [c.args[0].callback for c in self.app.add_handler.call_args_list]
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
