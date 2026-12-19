from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from telegram.error import TelegramError

from receiptbot.bot import Bot
from receiptbot.ledger import Ledger
from receiptbot.replies import DRAFT_TTL, NOTICE_TTL, PHOTO_PROMPT_TTL, reply_to_command, track_bill


class ReplyTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.path = str(Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite3")
        self.db = Ledger(self.path)
        self.addCleanup(self.db.db.close)
        self.bot = S(id=11, delete_messages=AsyncMock())
        self.msg = S(reply_text=AsyncMock(), is_topic_message=False, message_thread_id=40)
        self.update = S(message=self.msg, effective_chat=S(id=-22))

    async def send(self, *pages):
        self.msg.reply_text.side_effect = [S(message_id=i) if isinstance(i, int) else i for i in pages]
        await reply_to_command(self.db, self.update, S(bot=self.bot), "balance", *["page"] * len(pages))

    async def test_persistent_by_bot_chat_and_forum_topic_only(self):
        await self.send(10, 11)
        self.db.db.close()
        self.db = Ledger(self.path)
        self.addCleanup(self.db.db.close)
        self.bot.id = 12
        await self.send(12)
        self.bot.id, self.update.effective_chat.id = 11, -23
        await self.send(13)
        self.update.effective_chat.id = -22
        self.msg.is_topic_message = True
        await self.send(14)
        self.msg.message_thread_id = 41
        await self.send(15)
        self.bot.delete_messages.assert_not_awaited()
        self.msg.is_topic_message = False
        await self.send(16)
        self.bot.delete_messages.assert_awaited_once_with(chat_id=-22, message_ids=[10, 11])
        self.msg.is_topic_message = True
        await self.send(17)
        self.bot.delete_messages.assert_awaited_with(chat_id=-22, message_ids=[15])

    async def test_partial_send_and_failed_deletion_are_recoverable(self):
        await self.send(10)
        with self.assertRaises(TelegramError):
            await self.send(11, TelegramError("offline"))
        self.bot.delete_messages.assert_not_awaited()
        self.bot.delete_messages.side_effect = TelegramError("timeout")
        await self.send(12)
        self.bot.delete_messages.assert_awaited_once_with(chat_id=-22, message_ids=[10, 11])
        self.bot.delete_messages.side_effect = None
        await self.send(13)
        self.bot.delete_messages.assert_awaited_with(chat_id=-22, message_ids=[10, 11, 12])
        await self.send(14)
        self.bot.delete_messages.assert_awaited_with(chat_id=-22, message_ids=[13])

    async def test_expense_prompt_expires_and_is_single_use_even_when_deletion_fails(self):
        async def send(mid, **kwargs):
            await track_bill(self.db, self.bot, -22, self.msg, 7, "expense", mid, **kwargs)

        with patch("receiptbot.ledger.time", return_value=2000):
            await send(70, expense_prompt=True)
            self.db.db.close()
            self.db = Ledger(self.path)
            self.addCleanup(self.db.db.close)
            valid = self.db.accepts_expense_reply
            self.assertTrue(valid(11, -22, 0, 7, 70))
            self.assertFalse(valid(12, -22, 0, 7, 70))
            self.assertFalse(valid(11, -23, 0, 7, 70))
            self.bot.delete_messages.side_effect = TelegramError("timeout")
            await send(71, expense_prompt=True)
            self.assertFalse(valid(11, -22, 0, 7, 70))
            await send(72, draft=True, replaces=69)
            self.assertTrue(valid(11, -22, 0, 7, 71))
            await send(73, draft=True)
            self.assertFalse(valid(11, -22, 0, 7, 71))
            self.assertFalse(valid(11, -22, 0, 7, 73))
            await send(74, expense_prompt=True)
        with patch("receiptbot.ledger.time", return_value=2000 + NOTICE_TTL):
            self.assertFalse(valid(11, -22, 0, 7, 74))

    async def test_expired_replies_skipped_and_telegram_batch_limit_respected(self):
        await self.send(9)
        with self.db.db:
            self.db.db.execute("UPDATE command_replies SET created=datetime('now', '-48 hours')")
        await self.send(*range(10, 111))
        self.bot.delete_messages.assert_not_awaited()
        await self.send(111)
        self.assertEqual([c.kwargs["message_ids"] for c in self.bot.delete_messages.await_args_list],
                         [list(range(10, 110)), [110]])

    async def test_bill_cleanup_survives_restart_and_protects_recorded_debts(self):
        context = S(bot=self.bot)
        with patch("receiptbot.ledger.time", return_value=1000):
            await track_bill(self.db, self.bot, -22, self.msg, 1, "expense", 10)
            await track_bill(self.db, self.bot, -22, self.msg, 1, "check", 11, lifetime=PHOTO_PROMPT_TTL)
            for mid in (12, 13):
                await track_bill(self.db, self.bot, -22, self.msg, 2, "expense", mid,
                                 draft=True, lifetime=DRAFT_TTL)
            for user in (1, 2):
                self.db.join(-22, user, str(user))
            self.db.record(-22, "expense:6", 2, {1: 500}, bill=(self.bot.id, 13))
        self.db.db.close()
        self.db = Ledger(self.path)
        self.addCleanup(self.db.db.close)
        actual = Bot(self.db, {-22})
        with patch("receiptbot.ledger.time", return_value=1000 + NOTICE_TTL - 1):
            await actual.expire(context)
            self.bot.delete_messages.assert_not_awaited()
        for delay, mid in ((NOTICE_TTL, 10), (PHOTO_PROMPT_TTL, 11), (DRAFT_TTL, 12)):
            with patch("receiptbot.ledger.time", return_value=1000 + delay):
                await actual.expire(context)
                self.bot.delete_messages.assert_awaited_once_with(chat_id=-22, message_ids=[mid])
                self.bot.delete_messages.reset_mock()
        self.assertEqual(self.db.debts(-22), [(1, 2, 500)])
        self.assertEqual(self.db.due_bills(self.bot.id), [])

    async def test_late_scan_keeps_new_prompt_and_cleanup_retries_only_in_connected_groups(self):
        actual = Bot(self.db, {-22})
        with patch("receiptbot.ledger.time", return_value=2000):
            for chat in (-22, -23):
                await track_bill(self.db, self.bot, chat, self.msg, 1, "check", 25, lifetime=PHOTO_PROMPT_TTL)
                await track_bill(self.db, self.bot, chat, self.msg, 1, "check", 24)
        self.bot.delete_messages.assert_not_awaited()
        with patch("receiptbot.ledger.time", return_value=2000 + NOTICE_TTL):
            self.bot.delete_messages.side_effect = TelegramError("timeout")
            await actual.expire(S(bot=self.bot))
            self.bot.delete_messages.assert_awaited_once_with(chat_id=-22, message_ids=[24])
            self.bot.delete_messages.side_effect = None
            await actual.expire(S(bot=self.bot))
            self.assertEqual(self.db.due_bills(self.bot.id), [(-23, 24)])
        with patch("receiptbot.ledger.time", return_value=2000 + 48 * 3600):
            self.assertEqual(self.db.due_bills(self.bot.id), [])
