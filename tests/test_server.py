"""Use disposable state, synthetic credentials and a simulated Telegram client."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import Conflict, InvalidToken, NetworkError
from telegram.ext import ApplicationHandlerStop, ExtBot

from macos import connect, service
from receiptbot import server
from receiptbot.ledger import Ledger


class ServerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(root)}))
        self.addCleanup(logging.disable, logging.root.manager.disable)
        self.addCleanup(os.umask, os.umask(0o077))
        self.token = "123456:" + "q" * 36
        Path("bot_token").write_text(self.token + "\n")
        Path("config.json").write_text('{"username":"example_bot"}')
        connect.write_file(Path("data/owner.json"), {"bot": 123456, "user": 87})
        connect.write_file(service.groups_file(123456), {"owner": 87, "groups": [-30]})
        Ledger("data/ledger.sqlite3").db.close()

    def test_migration_requires_existing_valid_database(self):
        path = Path("data/ledger.sqlite3")
        path.unlink()
        with patch.object(server, "serve") as serve:
            self.assertEqual(server.run(), 78)
            self.assertFalse(path.exists())
            for value in (b"", b"invalid"):
                path.write_bytes(value)
                self.assertEqual(server.run(), 78)
                self.assertEqual(self.state(), "invalid_ledger")
                self.assertEqual(path.read_bytes(), value)
            serve.assert_not_called()

    def state(self):
        raw = Path("data/status.json").read_text()
        self.assertNotIn(self.token, raw)
        return json.loads(raw)["state"]

    def test_credentials_and_binding_required_before_connect(self):
        with patch.object(server, "serve") as serve:
            for record in ({"bot": 123455, "user": 87}, {"bot": 123456, "user": -87},
                           {"bot": 123456, "user": True}, {}):
                connect.write_file(Path("data/owner.json"), record)
                self.assertEqual(server.run(), 78)
                self.assertEqual(self.state(), "invalid_owner")
            Path("data/owner.json").unlink()
            self.assertEqual(server.run(), 78)
            self.assertEqual(self.state(), "invalid_owner")
            Path("bot_token").write_text("invalid")
            self.assertEqual(server.run(), 78)
            self.assertEqual(self.state(), "invalid_token")
            with patch.dict(os.environ, {"BOT_TOKEN": self.token}, clear=True):
                self.assertEqual(server.run(), 78)
                self.assertEqual(self.state(), "invalid_config")
            serve.assert_not_called()

    def test_exit_codes_and_redacted_status(self):
        log = StringIO()
        with patch.object(server, "serve", return_value=0) as serve, redirect_stderr(log), redirect_stdout(log):
            self.assertEqual(server.run(), 0)
            self.assertEqual(self.state(), "stopped")
            serve.assert_called_once_with(self.token, "example_bot", client_type=server.ServerBot,
                                          expected_id=123456)
            for exc, code, state in ((NetworkError, 1, "error_NetworkError"),
                                     (InvalidToken, 78, "invalid_token"), (Conflict, 78, "conflict")):
                serve.side_effect = exc(self.token)
                self.assertEqual(server.run(), code)
                self.assertEqual(self.state(), state)
        self.assertNotIn(self.token, log.getvalue())

    async def test_server_restores_only_migrated_chats(self):
        bot = S(id=123456, username="Example_bot", get_webhook_info=AsyncMock(return_value=S(url="")))
        db = Ledger("data/ledger.sqlite3")
        self.addCleanup(db.db.close)
        app = S(bot=bot, stop_running=Mock(), add_handler=Mock(), bot_data={"receipt_bot": S(ledger=db)})
        allowed = set()
        service.add_pairing(app, allowed, "example_bot", expected_id=123456)
        # No private pairing command is registered on a migrated installation.
        group, guard = [c.args[0].callback for c in app.add_handler.call_args_list]
        bot.id = 987654
        await app.post_init(app)
        self.assertEqual(self.state(), "wrong_bot")
        self.assertFalse(allowed)
        app.stop_running.assert_called_once()
        bot.id = 123456
        await app.post_init(app)
        self.assertEqual(self.state(), "ready")
        self.assertEqual(allowed, {87, -30})
        request = S(effective_chat=S(id=-90, type="group"), effective_user=S(id=87, is_bot=False),
                    message=S(sender_chat=None, text="/connect", reply_text=AsyncMock(return_value=S(message_id=81))))
        with self.assertRaises(ApplicationHandlerStop):
            await guard(request, None)
        with self.assertRaises(ApplicationHandlerStop):
            await group(request, S(bot=bot, args=[]))
        await guard(request, None)
        self.assertEqual(allowed, {87, -30, -90})
        self.assertEqual(db.remember_replies((bot.id, -90, 0, "connect"), []), [81])

    async def test_transient_polling_failure_and_recovery(self):
        class FakeBot(server.ServerBot):
            id = 123456
            username = "example_bot"
            can_join_groups = True

        bot = FakeBot(self.token)
        errors = [NetworkError(self.token), [], Conflict(self.token)]
        with patch.object(ExtBot, "get_updates", side_effect=errors), patch.object(
                service.os, "_exit", side_effect=SystemExit) as exit_now:
            with self.assertRaises(NetworkError):
                await bot.get_updates()
            self.assertEqual(self.state(), "error_NetworkError")
            self.assertEqual(await bot.get_updates(), [])
            self.assertEqual(self.state(), "polling")
            with self.assertRaises(SystemExit):
                await bot.get_updates()
            self.assertEqual(self.state(), "conflict")
            exit_now.assert_called_once_with(78)
