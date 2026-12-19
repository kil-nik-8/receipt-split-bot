from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as S
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from telegram.error import TelegramError

from receiptbot.ledger import Ledger
from receiptbot.replies import reply_to_command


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

    async def test_expired_replies_skipped_and_telegram_batch_limit_respected(self):
        await self.send(9)
        with self.db.db:
            self.db.db.execute("UPDATE command_replies SET created=datetime('now', '-48 hours')")
        await self.send(*range(10, 111))
        self.bot.delete_messages.assert_not_awaited()
        await self.send(111)
        self.assertEqual([c.kwargs["message_ids"] for c in self.bot.delete_messages.await_args_list],
                         [list(range(10, 110)), [110]])
