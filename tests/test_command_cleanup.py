"""Exercise command routing and deletion permissions without contacting Telegram."""
from types import SimpleNamespace as S
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, call

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import CommandHandler

from receiptbot.bot import build_app
from receiptbot.ledger import Ledger


class CommandCleanupTest(IsolatedAsyncioTestCase):
    def setUp(self):
        db = Ledger(":memory:")
        self.addCleanup(db.db.close)
        self.member = S(status="administrator", can_delete_messages=True)
        self.bot = S(id=101, username="split_test_bot", delete_message=AsyncMock(), delete_messages=AsyncMock(),
                     get_chat_member=AsyncMock(return_value=self.member),
                     send_message=AsyncMock(side_effect=[S(message_id=i) for i in range(500, 510)]))
        app = build_app("", db, {-77, 42}, client=self.bot)
        self.processor = app.bot_data["receipt_bot"]
        self.handler, = [h for h in app.handlers[0] if isinstance(h, CommandHandler)]

    async def command(self, text="/balance", kind="supergroup", message_id=15, **fields):
        chat = dict(id=42 if kind == "private" else -77, type=kind)
        user = dict(id=42, is_bot=False, first_name="Аня")
        msg = {"message_id": message_id, "date": 1, "chat": chat, "from": user, **fields}
        if text:
            msg["text"] = text
            if text.startswith("/"):
                msg["entities"] = [dict(type="bot_command", offset=0, length=len(text.split()[0]))]
        update = Update.de_json(dict(update_id=message_id, message=msg), self.bot)
        match = self.handler.check_update(update)
        if match:
            await self.handler.callback(update, S(bot=self.bot, args=match[0]))
        elif update.message.photo or update.message.document:
            await self.processor.photo(update, S(bot=self.bot))

    async def test_admin_removes_only_incoming_command_including_invalid_expense(self):
        await self.command("/balance@split_test_bot")
        self.bot.get_chat_member.assert_awaited_once_with(chat_id=-77, user_id=101)
        await self.command("/expense", message_id=16)
        self.assertIn("Укажи сумму", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.bot.delete_message.await_args_list, [
            call(chat_id=-77, message_id=15), call(chat_id=-77, message_id=16)])

    async def test_valid_expense_keeps_the_vote_and_the_message_it_replied_to(self):
        source = dict(message_id=10, date=1, chat=dict(id=-77, type="supergroup"), text="Кто за такси?")
        await self.command("/expense 500 Такси", reply_to_message=source)
        self.assertIn("#деньги", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn((-77, 500), self.processor.drafts)
        self.bot.delete_message.assert_awaited_once_with(chat_id=-77, message_id=15)

    async def test_alternate_spelling_shares_the_expense_prompt(self):
        await self.command("/expanse")
        await self.command("/expense 500", message_id=16)
        self.bot.delete_messages.assert_awaited_once_with(chat_id=-77, message_ids=[500])
        self.assertIn((-77, 501), self.processor.drafts)

    async def test_supergroup_needs_explicit_permission_basic_group_needs_admin(self):
        self.member.can_delete_messages = False
        await self.command()
        self.member.status = "member"
        await self.command("/help", kind="group", message_id=16)
        self.bot.delete_message.assert_not_awaited()
        self.member.status = "administrator"
        await self.command("/check", kind="group", message_id=17)
        self.bot.delete_message.assert_awaited_once_with(chat_id=-77, message_id=17)

    async def test_private_messages_other_bots_and_media_are_untouched(self):
        await self.command(kind="private")
        await self.command("/balance@another_bot")
        await self.command("/unhandled")
        await self.command("Вчера оплатил такси")
        await self.command("/help", sender_chat=dict(id=-77, type="supergroup"))
        media = dict(file_id="file", file_unique_id="unique", file_size=11 * 1024**2)
        await self.command(None, caption="/check", photo=[dict(media, width=5, height=5)], message_id=19)
        await self.command(None, caption="/check", document=dict(media, mime_type="image/jpeg"), message_id=20)
        self.bot.delete_message.assert_not_awaited()
        for batch in self.bot.delete_messages.await_args_list:
            self.assertTrue(all(i >= 500 for i in batch.kwargs["message_ids"]))

    async def test_telegram_errors_leave_command_handling_intact(self):
        self.bot.get_chat_member.side_effect = TelegramError("unavailable")
        await self.command()
        self.bot.delete_message.assert_not_awaited()
        self.bot.get_chat_member.side_effect = None
        self.bot.delete_message.side_effect = TelegramError("permission revoked")
        await self.command("/help", message_id=16)
        self.bot.delete_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_failed_reply_preserves_command(self):
        self.bot.send_message.side_effect = TelegramError("offline")
        with self.assertRaises(TelegramError):
            await self.command()
        self.bot.delete_message.assert_not_awaited()
