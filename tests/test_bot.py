import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from telegram.error import TelegramError

from receiptbot.bot import Bot, Draft, build_app, money, parse_amount
from receiptbot.ledger import Ledger
from receiptbot.types import Item, Receipt

NAMES = {1: "Лена", 2: "Маша", 3: "Саша"}
RECEIPT = Receipt([Item("Чай", 9050), Item("Кофе", 12500)], 21550)


def callback(markup, prefix):
    return next(b.callback_data for row in markup.inline_keyboard for b in row
                if b.callback_data.startswith(prefix + ":"))


class TestDraft(unittest.TestCase):
    def test_ambiguous_prices_are_rejected_before_changing_a_draft(self):
        draft = Draft(1, "abc", RECEIPT)
        for args in (["+", "1", "000", "Рис"], ["2", "10", "123,50", "Чай"]):
            with self.assertRaisesRegex(ValueError, "без пробелов"):
                draft.correct("item", args)
        self.assertEqual(draft.items, RECEIPT.items)
        self.assertEqual(draft.revision, 0)

    def test_rounding_once_per_group(self):
        d = Draft(1, "abc", Receipt([Item("Чай", 10001)] * 3, 30003))
        d.click("person", 2, 1, NAMES)
        d.click("person", 3, 1, NAMES)
        d.click("mode", 0, 1, NAMES)
        self.assertEqual(d.shares(), {1: 10001, 2: 10001, 3: 10001})

    def test_money(self):
        self.assertEqual(parse_amount("100.01"), 10001)
        self.assertEqual(parse_amount("2,1"), 210)
        self.assertEqual(money(2087657), "20 876,57 ₽")
        self.assertEqual(money(-199), "-1,99 ₽")
        for value in ("-10", "0.001", "nan", "1e10", "1.", "99 руб"):
            with self.assertRaises(ValueError):
                parse_amount(value)

    def test_line_shares_and_corrections(self):
        d = Draft(1, "abc", RECEIPT)
        d.click("person", 2, 1, NAMES)
        d.click("person", 3, 1, NAMES)
        d.click("mode", 0, 1, NAMES)
        d.click("item", 0, 2, NAMES)
        d.click("item", 0, 3, NAMES)
        self.assertEqual(d.shares(), {1: 4167, 2: 4167 + 4525, 3: 4166 + 4525})
        d.click("person", 2, 1, NAMES)
        self.assertEqual(d.shares(), {1: 6250, 3: 9050 + 6250})
        with self.assertRaises(ValueError):
            d.click("item", 0, 2, NAMES)
        d.correct("item", ["1", "90.5", "Чай", "с", "молоком"])
        self.assertEqual(d.items[0].name, "Чай с молоком")
        self.assertFalse(d.by_item)
        self.assertEqual(d.claims, {})
        d.correct("item", ["2", "0"])
        self.assertFalse(d.can_assign)
        d.correct("item", ["+", "125", "Какао"])
        self.assertTrue(d.can_assign)
        self.assertEqual(RECEIPT.items[1].name, "Кофе")

    def test_manual_total_and_qr(self):
        d = Draft(1, "abc", Receipt([], None))
        self.assertIn("/total", d.preview(NAMES)[0])
        d.correct("total", ["1,05"])
        self.assertEqual(d.shares(), {1: 105})
        d = Draft(1, "abc", Receipt(RECEIPT.items, RECEIPT.total, qr_total=50000))
        self.assertEqual(d.total, 50000)
        self.assertFalse(d.can_assign)
        self.assertIn("⚠", d.preview(NAMES)[0])
        d.correct("total", ["215,50"])
        self.assertTrue(d.can_assign)
        self.assertIn("отличается от QR", d.preview(NAMES)[0])

    def test_discounts_cannot_be_claimed_as_a_dish(self):
        d = Draft(1, "abc", Receipt([Item("Овощи", 30050), Item("Скидка", -150)], 29900))
        self.assertFalse(d.can_assign)
        self.assertIn("-1,50", d.preview(NAMES)[0])
        with self.assertRaises(ValueError):
            d.click("mode", 0, 1, NAMES)
        d.click("person", 2, 1, NAMES)
        self.assertEqual(d.shares(), {1: 14950, 2: 14950})

    def test_free_positions_visible_but_only_paid_rows_can_be_claimed(self):
        receipt = Receipt([Item("Вода", 0), Item("Пицца", 128000, quantity=2, unit_price=64000)], 128000)
        d = Draft(1, "abc", receipt)
        self.assertTrue(d.can_assign)
        d.click("person", 2, 1, NAMES)
        d.click("mode", 0, 1, NAMES)
        group_text, layout = d.preview(NAMES)
        for text in (group_text, d.private_preview()[0]):
            self.assertIn("1. Вода · Бесплатно", text.splitlines())
            self.assertIn("2. Пицца · 2 × 640,00 ₽ = 1 280,00 ₽", text)
            self.assertNotIn("⚠", text)
        self.assertEqual([b.text for row in layout.inline_keyboard for b in row
                          if b.callback_data.startswith("item:")], ["2"])
        with self.assertRaises(ValueError):
            d.click("item", 0, 2, NAMES)
        d.click("item", 1, 2, NAMES)
        self.assertEqual(d.shares(), {1: 0, 2: 128000})
        d.correct("item", ["1", "0"])
        self.assertEqual(d.items, receipt.items[1:])

    def test_pagination_and_owner_only(self):
        d = Draft(1, "abc", Receipt([Item("Сыр", 200)] * 100, 20000))
        with self.assertRaises(ValueError):
            d.click("person", 2, 3, NAMES)
        d.click("page", 12, 1, NAMES)
        text, layout = d.preview(NAMES)
        self.assertIn("100. Сыр", text)
        self.assertLess(len(text), 4096)
        self.assertTrue(all(len(b.callback_data.encode()) <= 64 for row in layout.inline_keyboard for b in row))


class TestBot(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Ledger(":memory:")
        self.addCleanup(self.db.db.close)
        for user, name in NAMES.items():
            self.db.join(-10, user, name)
        self.bot = Bot(self.db, {-10})
        self.bot.scanner = Mock()
        self.bot.scanner.scan.return_value = RECEIPT
        self.media = AsyncMock(file_size=200)
        self.media.get_file.return_value.download_as_bytearray.return_value = bytearray(b"receipt")
        self.status = AsyncMock(message_id=7)
        self.msg = SimpleNamespace(
            chat=SimpleNamespace(type="group"),
            text="", caption=None, photo=[self.media], document=None,
            reply_to_message=None, reply_text=AsyncMock(return_value=self.status),
        )
        self.update = SimpleNamespace(
            message=self.msg, effective_chat=SimpleNamespace(id=-10),
            effective_user=SimpleNamespace(id=1, full_name="Лена", is_bot=False),
        )
        self.ctx = SimpleNamespace(bot=SimpleNamespace(id=111, username="Bot", send_message=AsyncMock()))

    async def press(self, data, user):
        self.update.effective_user.id = user
        self.update.callback_query = AsyncMock(message=self.status, data=data)
        await self.bot.callback(self.update, self.ctx)
        return self.update.callback_query

    async def test_reply_only_review_and_confirm(self):
        await self.bot.photo(self.update, self.ctx)
        self.bot.scanner.scan.assert_not_called()
        self.msg.reply_to_message = SimpleNamespace(from_user=self.ctx.bot)
        await self.bot.photo(self.update, self.ctx)
        self.bot.scanner.scan.assert_called_once_with(b"receipt")
        self.assertIn("Кофе", self.status.edit_text.call_args.args[0])
        self.assertEqual(self.db.debts(-10), [])

        self.msg.text = "/total 300"
        self.msg.reply_to_message = self.status
        self.ctx.args = ["300"]
        await self.bot.command(self.update, self.ctx)
        await self.press("person:1:2", 1)
        await self.press("save:2:0", 2)  # Only payer may commit.
        await self.press("save:1:0", 1)  # Stale version.
        self.assertEqual(self.db.debts(-10), [])
        await self.press("save:2:0", 1)
        self.assertEqual(self.db.debts(-10), [(2, 1, 15000)])
        self.assertNotIn((-10, 7), self.bot.drafts)

        self.msg.text = "/paid"
        await self.bot.command(self.update, self.ctx)
        data = callback(self.msg.reply_text.call_args.kwargs["reply_markup"], "paid")
        await self.press(data, 2)
        self.assertTrue(self.db.debts(-10))
        await self.press(data, 1)
        self.assertEqual(self.db.debts(-10), [])

    async def test_private_document_and_cancel(self):
        self.msg.chat.type = "private"
        self.msg.document, self.msg.photo = self.media, []
        await self.bot.photo(self.update, self.ctx)
        await self.press("cancel:0:0", 1)
        self.assertEqual(self.bot.drafts, {})
        self.assertEqual(self.db.version(-10), 0)

    async def test_private_ocr_only_feedback_and_edits(self):
        self.msg.chat.type = self.update.effective_chat.type = "private"
        self.update.effective_chat.id = 42
        self.update.effective_user.id = 42
        self.bot.allowed.add(42)
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 100)] * 10, 900, 1100)
        for cmd in ("/join", "/balance", "/remind", "/paid", "/help"):
            self.msg.text = cmd
            self.ctx.args = ["on"]
            await self.bot.command(self.update, self.ctx)
            self.assertNotIn("/join", self.msg.reply_text.call_args.args[0])
        await self.bot.photo(self.update, self.ctx)
        text = self.status.edit_text.call_args.args[0]
        for part in ("строк 10", "Итог из текста · 9,00", "Итог по фискальному QR · 11,00",
                     "меньше итога (QR) на 1,00"):
            self.assertIn(part, text)
        markup = self.status.edit_text.call_args.kwargs["reply_markup"]
        self.assertEqual({b.callback_data.split(":")[0] for row in markup.inline_keyboard for b in row},
                         {"page", "rate", "cancel"})
        await self.press("save:0:0", 42)
        query = await self.press(callback(markup, "page"), 42)
        self.assertIn("10. Чай", query.edit_message_text.call_args.args[0])
        await self.press("rate:1:1", 1)  # Someone else's draft
        self.assertEqual(self.db.stats(42), {})
        await self.press("rate:1:1", 42)
        await self.press("rate:1:1", 42)  # Repeated click
        await self.press("rate:2:0", 42)  # Forged second rating
        self.msg.reply_to_message = self.status
        for cmd in ("/item 10 3 Сок", "/total 12", "/stats"):
            self.msg.text, *self.ctx.args = cmd.split()
            await self.bot.command(self.update, self.ctx)
        text = self.status.edit_text.call_args.args[0]
        self.assertIn("10. Сок · 3,00", text)
        self.assertIn("совпадает с итогом (вручную)", text)
        self.assertIn("Ошибка в позициях · 1", self.msg.reply_text.call_args.args[0])
        self.assertEqual(self.db.stats(42), {1: 1})
        self.assertEqual(self.db.members(42), {})
        self.assertEqual(self.db.version(42), 0)
        self.assertEqual(self.db.scheduled(), [])

    def test_private_empty_scan(self):
        text, _ = Draft(42, "", Receipt([], None), private=True).private_preview()
        self.assertIn("Позиции не найдены", text)
        self.assertIn("Итог по фискальному QR · не найден", text)
        self.assertNotIn("совпадает", text)

    async def test_disallowed_group(self):
        self.update.effective_chat.id = -11
        self.msg.caption = "/check@Bot"
        await self.bot.photo(self.update, self.ctx)
        self.media.get_file.assert_not_called()

    async def test_empty_allowlist_is_setup_only(self):
        self.bot.allowed.clear()
        self.update.effective_user.id = 42
        self.msg.caption = "/check@Bot"
        await self.bot.photo(self.update, self.ctx)
        self.media.get_file.assert_not_called()
        self.ctx.args = ["on"]
        for command in ("/join", "/check", "/balance", "/remind on", "/paid"):
            self.msg.text = command
            await self.bot.command(self.update, self.ctx)
        self.msg.reply_text.assert_not_called()
        self.assertNotIn(42, self.db.members(-10))
        self.assertFalse(self.db.scheduled())
        self.msg.text = "/start"
        await self.bot.command(self.update, self.ctx)
        self.assertIn("ALLOWED_CHAT_IDS", self.msg.reply_text.call_args.args[0])
        self.msg.text = "/id"
        await self.bot.command(self.update, self.ctx)
        self.msg.reply_text.assert_awaited_with("-10")
        self.db.record(-10, "a", 1, {2: 100})
        self.db.reminders(-10, True)
        await self.bot.remind(self.ctx)
        self.ctx.bot.send_message.assert_not_called()

    async def test_expired_acknowledgment_and_edit_fallbacks(self):
        self.bot.drafts[-10, 7] = Draft(1, "id", RECEIPT)
        query = self.update.callback_query = AsyncMock(message=self.status, data="person:0:2")
        query.answer.side_effect = TelegramError("expired")
        await self.bot.callback(self.update, self.ctx)
        query.edit_message_text.assert_awaited_once()
        self.assertIn("107,75", query.edit_message_text.call_args.args[0])
        query.edit_message_text.side_effect = TelegramError("uneditable")
        self.ctx.bot.send_message.return_value.message_id = 8
        query.data = "mode:1:0"
        await self.bot.callback(self.update, self.ctx)
        self.assertNotIn((-10, 7), self.bot.drafts)
        self.assertTrue(self.bot.drafts[-10, 8].by_item)
        query.message.message_id = 8
        query.data = "save:2:0"
        await self.bot.callback(self.update, self.ctx)
        self.assertIn("Чек учтён", self.ctx.bot.send_message.call_args.args[1])
        self.assertEqual(self.db.debts(-10), [(2, 1, 10775)])
        query.data = f"paid:{self.db.version(-10)}:2:1"
        await self.bot.callback(self.update, self.ctx)
        self.assertIn("Возврат учтён", self.ctx.bot.send_message.call_args.args[1])
        self.assertFalse(self.db.debts(-10))

    async def test_no_reminder_without_opt_in_or_debt(self):
        self.db.record(-10, "a", 1, {2: 100})
        await self.bot.remind(self.ctx)
        self.ctx.bot.send_message.assert_not_called()
        self.db.reminders(-10, True)
        await self.bot.remind(self.ctx)
        self.assertIn("Маша → Лена", self.ctx.bot.send_message.call_args.args[1])
        self.db.settle(-10, 2, 1, self.db.version(-10))
        await self.bot.remind(self.ctx)
        self.ctx.bot.send_message.assert_awaited_once()

    async def test_telegram_application_can_be_built_offline(self):
        app = build_app("123:dummy", self.db, {-10})
        self.assertTrue(app.job_queue.get_jobs_by_name("remind"))
        self.assertEqual(
            [h.callback.__name__ for h in app.handlers[0] if not h.block], ["photo"]
        )
