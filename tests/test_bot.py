import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import BadRequest, TelegramError

from receiptbot.bot import Bot, Draft, build_app, money, parse_amount
from receiptbot.fx import NoRate
from receiptbot.ledger import Ledger
from receiptbot.types import Item, Receipt

NAMES = {1: "Лена", 2: "Маша", 3: "Саша"}
RECEIPT = Receipt([Item("Чай", 9050), Item("Кофе", 12500)], 21550)


def callback(markup, prefix):
    return next(b.callback_data for row in markup.inline_keyboard for b in row
                if b.callback_data and b.callback_data.startswith(prefix + ":"))


def mentions(call):
    raw = call.args[-1].encode("utf-16-le")
    return [(e.url, raw[2 * e.offset:2 * (e.offset + e.length)].decode("utf-16-le"))
            for e in call.kwargs.get("entities", ())]


class TestDraft(unittest.TestCase):
    def test_receipt_hints_follow_rows_across_pages_and_corrections(self):
        items = [Item("Вода", 1000)] * 8 + [
            Item("Морс", 17000, issue="2 × 90,00 ₽ = 180,00 ₽"), Item("Без названия", 2000)]
        receipt = Receipt(items, 25000, skipped=("Чай",))
        for private in (True, False):
            with self.subTest(private=private):
                draft = Draft(1, "id", receipt, private=private)

                def text():
                    return draft.private_preview()[0] if private else draft.preview(NAMES)[0]

                self.assertIn("больше итога (текст) на 20,00 ₽", text())
                self.assertIn("скидки", text())
                self.assertNotIn("пропуски", text())
                self.assertIn("Проверьте позиции №9, №10", text())
                draft.click("page", 1, 1, NAMES)
                self.assertIn("9. Морс · 170,00 ₽ ⚠ 2 × 90,00 ₽ = 180,00 ₽", text())
                self.assertIn("10. Без названия · 20,00 ₽", text())
                draft.correct("item", ["9", "150"])
                self.assertTrue(draft.can_assign)
                self.assertNotIn("больше итога", text())
                self.assertIn("Проверьте позиции №10", text())
                draft.correct("item", ["10", "20", "Хлеб"])
                self.assertNotIn("⚠", text())

    def test_equal_totals_do_not_hide_an_arithmetic_warning_or_change_the_price(self):
        item = Item("Вода", 12000, issue="2 × 55,00 ₽ = 110,00 ₽")
        draft = Draft(1, "id", Receipt([item], 12000))
        self.assertIn("120,00 ₽ ⚠ 2 × 55,00 ₽ = 110,00 ₽", draft.preview(NAMES)[0])
        draft.click("item", 0, 2, NAMES)
        self.assertEqual(draft.validated_shares(), {1: 0, 2: 12000})

    def test_expanded_dish_warns_once_and_keeps_original_row_number(self):
        item = Item("Напиток", 60000, 3, 20000, issue="Сверьте название")
        draft = Draft(1, "id", Receipt([Item("Чай", 80000, 4, 20000), item], 140000))
        text, _ = draft.preview(NAMES)
        self.assertIn("2. Напиток (1/3) · 200,00 ₽ ⚠ Сверьте название", text)
        self.assertEqual(text.count("Сверьте название"), 1)
        self.assertIn("Проверьте позиции №2", text)
        draft.correct("item", ["2", "600", "Какао"])
        text, _ = draft.preview(NAMES)
        self.assertNotIn("⚠", text)
        self.assertIn("2. Какао (3/3)", text)

    def test_many_suspect_rows_and_skip_hints_stay_within_message_limit(self):
        rows = [Item("🍜" * 100, 10000, issue="2 × 55,00 ₽ = 110,00 ₽")] * 40
        receipt = Receipt(rows, 402000, skipped=("А" * 100,) * 30)
        for private in (False, True):
            draft = Draft(1, "id", receipt, private=private)
            text = draft.private_preview()[0] if private else draft.preview(NAMES)[0]
            self.assertIn("ещё 27", text)
            self.assertIn("ещё 34", text)
            self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)

    def test_ambiguous_prices_are_rejected_before_changing_a_draft(self):
        draft = Draft(1, "abc", RECEIPT)
        for args in (["+", "1", "000", "Рис"], ["2", "10", "123,50", "Чай"]):
            with self.assertRaisesRegex(ValueError, "без пробелов"):
                draft.correct("item", args)
        self.assertEqual(draft.items, RECEIPT.items)
        self.assertEqual(draft.revision, 0)

    def test_rounding_once_per_group(self):
        d = Draft(1, "abc", Receipt([Item("Чай", 10001)] * 3, 30003))
        for i in range(3):
            for user in NAMES:
                d.click("item", i, user, NAMES)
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
        self.assertTrue(d.by_item)
        d.click("item", 0, 2, NAMES)
        d.click("item", 0, 3, NAMES)
        self.assertEqual(d.shares(), {1: 0, 2: 4525, 3: 4525})
        with self.assertRaisesRegex(ValueError, "все платные"):
            d.click("review", 0, 1, NAMES)
        for u in NAMES:
            d.click("item", 1, u, NAMES)
        self.assertEqual(d.shares(), {1: 4167, 2: 4167 + 4525, 3: 4166 + 4525})
        for i in (0, 1):
            d.click("item", i, 2, NAMES)
        self.assertEqual(d.shares(), {1: 6250, 3: 9050 + 6250})
        with self.assertRaises(ValueError):
            d.click("review", 0, 2, NAMES)
        d.correct("item", ["1", "90.5", "Чай", "с", "молоком"])
        self.assertEqual(d.items[0].name, "Чай с молоком")
        self.assertTrue(d.by_item)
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
        group_text, layout = d.preview(NAMES)
        for text in (group_text, d.private_preview()[0]):
            self.assertIn("1. Вода · Бесплатно", text.splitlines())
            self.assertNotIn("⚠", text)
        self.assertIn("2. Пицца · 2 × 640,00 ₽ = 1 280,00 ₽", d.private_preview()[0])
        self.assertIn("2. Пицца (1/2) · 640,00 ₽", group_text)
        self.assertIn("2. Пицца (2/2) · 640,00 ₽", group_text)
        self.assertEqual([b.callback_data for row in layout.inline_keyboard for b in row
                          if b.callback_data.startswith("item:")], ["item:0:1", "item:0:2"])
        with self.assertRaises(ValueError):
            d.click("item", 0, 2, NAMES)
        d.click("item", 1, 2, NAMES)
        d.click("item", 2, 3, NAMES)
        self.assertEqual(d.validated_shares(), {1: 0, 2: 64000, 3: 64000})
        d.click("item", 2, 3, NAMES)
        d.click("item", 2, 2, NAMES)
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
        self.ctx = SimpleNamespace(bot=SimpleNamespace(id=111, username="Bot", send_message=AsyncMock(),
                                                     delete_messages=AsyncMock()))

    async def press(self, data, user):
        self.update.effective_user.id = user
        self.update.effective_user.full_name = NAMES.get(user, f"Участник {user}")
        self.update.callback_query = AsyncMock(message=self.status, data=data)
        await self.bot.callback(self.update, self.ctx)
        return self.update.callback_query

    async def expense(self, message_id=15, args="1250,01 Аренда дома"):
        self.msg.chat.id = self.update.effective_chat.id
        self.msg.message_id = message_id
        self.msg.sender_chat = None
        self.msg.text = "/expense " + args
        self.ctx.args = args.split()
        await self.bot.command(self.update, self.ctx)
        return self.msg.reply_text.call_args

    async def test_expense_payer_can_exclude_self_and_assign_others(self):
        await self.expense()
        draft = self.bot.drafts[-10, 7]
        self.assertTrue(draft.pending_currency)
        await self.press("participate:0:0", 2)
        await self.press("person:0:2", 1)
        await self.press("review:0:0", 1)
        self.assertFalse(draft.reviewing)
        self.assertEqual(draft.people, {1})
        await self.press("currency:0:RUB", 2)
        self.assertTrue(draft.pending_currency)
        pick = await self.press("currency:0:RUB", 1)
        self.assertFalse(draft.pending_currency)
        self.assertEqual(draft.currency, "RUB")
        response = pick.edit_message_text.call_args
        self.assertEqual(draft.people, {1})
        self.assertNotIn("чек", response.args[0].lower())
        self.assertNotIn("/item", response.args[0])
        buttons = response.kwargs["reply_markup"].inline_keyboard
        self.assertFalse(any(b.callback_data.startswith(("review:", "item:", "mode:"))
                             for row in buttons for b in row))
        await self.press("review:1:0", 1)
        await self.press("person:1:3", 2)
        self.assertFalse(draft.reviewing)
        self.assertEqual(draft.people, {1})
        await self.press("person:1:1", 1)
        await self.press("person:2:2", 1)
        await self.press("person:3:3", 1)
        await self.press("review:4:0", 1)
        self.assertEqual(draft.shares(), {2: 62501, 3: 62500})
        await self.press("save:5:0", 1)
        await self.press("save:5:0", 1)
        self.assertEqual(self.db.debts(-10), [(2, 1, 62501), (3, 1, 62500)])
        self.assertEqual(self.db.version(-10), 1)

    async def test_expense_idempotence_and_two_identical_trips(self):
        for message_id, expected in ((15, 5000), (15, 5000), (16, 10000)):
            await self.expense(message_id, "100 Такси")
            await self.press("currency:0:RUB", 1)
            await self.press("participate:1:0", 2)
            await self.press("review:2:0", 1)
            await self.press("save:3:0", 1)
            self.assertEqual(self.db.debts(-10), [(2, 1, expected)])
        self.assertTrue(self.db.record(-10, "receipt", 2, {1: 3000}))
        self.assertEqual(self.db.debts(-10), [(2, 1, 7000)])

    async def test_failed_currency_selection_preserves_the_original_keyboard_and_draft(self):
        response = await self.expense(args="75 Поездка")
        draft = self.bot.drafts[-10, 7]
        self.assertIn("Поездка · 75,00\n", response.args[0])
        self.assertNotIn("75,00 ₽", response.args[0])
        self.assertIn("₽ RUB", response.args[0])
        self.assertTrue(draft.pending_currency)
        with patch("receiptbot.fx.get_quote", side_effect=NoRate("Нет курса. Повторите позже.")) as rates:
            for value in ("currency:0:BTC", "currency:0:AAA", "currency:0:0", "currency:0:USD:1"):
                await self.press(value, 1)
            rates.assert_not_awaited()
            error = await self.press("currency:0:EUR", 1)
            rates.assert_awaited_once()
            self.assertTrue(error.answer.await_args.kwargs["show_alert"])
            self.assertIn("Нет курса", error.answer.await_args.args[0])
            error.edit_message_text.assert_not_awaited()
        self.assertTrue(draft.pending_currency)
        self.assertIsNone(draft.quote)
        self.assertEqual(draft.revision, 0)
        self.assertEqual(draft.total, 7500)
        self.assertEqual(self.db.debts(-10), [])
        await self.press("currency:0:RUB", 1)
        await self.press("currency:0:EUR", 1)  # Delayed duplicate.
        await self.press("currency:1:EUR", 1)  # Forged on the latest revision.
        self.assertFalse(draft.pending_currency)
        self.assertEqual(draft.currency, "RUB")
        self.assertEqual(draft.quote.currency, "RUB")

    async def test_three_digits_remain_exact_and_reject_a_two_digit_currency(self):
        self.db.set_currency(-10, "KWD")
        response = await self.expense(args="2,345 Проезд")
        self.assertIn("2,345", response.args[0])
        error = await self.press("currency:0:RUB", 1)
        self.assertIn("2 знаков", error.answer.await_args.args[0])
        draft = self.bot.drafts[-10, 7]
        self.assertTrue(draft.pending_currency)
        picked = await self.press("currency:0:KWD", 1)
        self.assertIn("2,345 KWD", picked.edit_message_text.await_args.args[0])
        draft.correct("total", ["2,355"])
        self.assertEqual(draft.total, 2355)

    async def test_pending_expense_can_be_corrected_before_choosing_currency(self):
        self.db.set_currency(-10, "JPY")
        await self.expense(args="22,30 Чай")
        draft = self.bot.drafts[-10, 7]
        await self.press("currency:0:JPY", 1)
        self.assertTrue(draft.pending_currency)
        draft.correct("total", ["22"])
        decision = await self.press("currency:1:JPY", 1)
        self.assertFalse(draft.pending_currency)
        self.assertIn("22 JPY", decision.edit_message_text.await_args.args[0])
        with self.assertRaisesRegex(ValueError, "целую"):
            draft.correct("total", ["22,50"])
        self.assertEqual(draft.total, 22)

    async def test_expense_correction_stale_vote_and_cancellation(self):
        await self.expense()
        draft = self.bot.drafts[-10, 7]
        await self.press("currency:0:RUB", 1)
        await self.press("participate:1:0", 2)
        self.update.effective_user.id = 1
        self.msg.reply_to_message = self.status
        self.msg.text, self.ctx.args = "/item + 30 Чай", ["+", "30", "Чай"]
        await self.bot.command(self.update, self.ctx)
        self.assertEqual(draft.items, [])
        self.assertEqual(draft.people, {1, 2})
        self.msg.text, self.ctx.args = "/total 510", ["510"]
        await self.bot.command(self.update, self.ctx)
        text = self.status.edit_text.call_args.args[0]
        self.assertIn("510,00", text)
        self.assertIn("Аренда дома", text)
        self.assertNotIn("распознано", text)
        self.assertEqual(mentions(self.status.edit_text.call_args),
                         [("tg://user?id=1", "Лена")] * 2)
        await self.press("participate:1:0", 2)
        self.assertEqual(draft.people, {1})
        await self.press("cancel:3:0", 2)
        self.assertIn((-10, 7), self.bot.drafts)
        await self.press("cancel:3:0", 1)
        self.assertFalse(self.bot.drafts)
        self.assertEqual(self.db.version(-10), 0)

    async def test_expense_validates_amount_and_group_before_joining(self):
        self.update.effective_user.id = 42
        self.update.effective_chat.id = -20
        await self.expense()
        self.msg.reply_text.assert_not_called()
        self.update.effective_chat.id = -10
        for invalid in ("", "0", "-100", "3 20 Такси"):
            reply = await self.expense(args=invalid)
            self.assertIn("Ответь на это сообщение", reply.args[0])
            self.assertTrue(reply.kwargs["reply_markup"].selective)
            self.assertNotIn("/expense", reply.args[0])
        self.assertNotIn(42, self.db.members(-10))
        self.msg.chat.type = "private"
        self.update.effective_chat.id = 42
        self.bot.allowed.add(42)
        reply = await self.expense()
        self.assertIn("группе", reply.args[0])
        self.assertEqual(self.db.members(42), {})
        self.assertFalse(self.bot.drafts)

    async def test_reply_only_review_and_confirm(self):
        await self.bot.photo(self.update, self.ctx)
        self.bot.scanner.scan.assert_not_called()
        self.msg.reply_to_message = SimpleNamespace(from_user=self.ctx.bot)
        await self.bot.photo(self.update, self.ctx)
        self.bot.scanner.scan.assert_called_once_with(b"receipt")
        self.assertIn("Кофе", self.status.edit_text.call_args.args[0])
        self.assertEqual(self.db.debts(-10), [])
        await self.press("currency:0:RUB", 1)

        self.msg.text = "/total 300"
        self.msg.reply_to_message = self.status
        self.ctx.args = ["300"]
        await self.bot.command(self.update, self.ctx)
        await self.press("person:2:2", 1)
        await self.press("save:3:0", 2)  # Only payer may commit.
        await self.press("save:2:0", 1)  # Stale version.
        self.assertEqual(self.db.debts(-10), [])
        await self.press("save:3:0", 1)
        self.assertEqual(self.db.debts(-10), [])
        await self.press("review:3:0", 1)
        await self.press("save:4:0", 1)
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
        self.assertNotIn("entities", self.status.edit_text.call_args.kwargs)
        await self.press("cancel:0:0", 1)
        self.assertEqual(self.bot.drafts, {})
        self.assertEqual(self.db.version(-10), 0)

    async def test_simultaneous_votes_withdrawal_and_owner_review(self):
        self.msg.caption = "/check@Bot"
        await self.bot.photo(self.update, self.ctx)
        draft = self.bot.drafts[-10, 7]
        pick = await self.press("currency:0:RUB", 1)
        original = pick.edit_message_text.await_args.kwargs["reply_markup"]
        first = callback(original, "item")
        # All three participants have the original keyboard, including two new members.
        await self.press(first, 4)
        await self.press(first, 5)
        self.assertEqual(draft.shares(), {1: 0, 4: 4525, 5: 4525})
        await self.press(first, 5)
        self.assertEqual(draft.shares(), {1: 0, 4: 9050})
        await self.press("review:4:0", 1)
        self.assertFalse(draft.reviewing)
        await self.press("item:1:1", 1)
        await self.press("review:5:0", 4)
        self.assertFalse(draft.reviewing)
        query = await self.press("review:5:0", 1)
        self.assertIn("Участник 4 → Лена · 90,50", query.edit_message_text.await_args.args[0])
        self.assertTrue(draft.reviewing)
        await self.press(first, 5)
        await self.press("item:2:0", 5)
        await self.press("save:6:0", 4)
        self.assertEqual(self.db.debts(-10), [])
        await self.press("reopen:6:0", 1)
        await self.press("save:6:0", 1)
        await self.press(first, 5)
        self.assertEqual(draft.shares(), {1: 12500, 4: 9050})
        await self.press("item:3:0", 5)
        await self.press("review:8:0", 1)
        await self.press("save:9:0", 1)
        await self.press("save:9:0", 1)
        self.assertEqual(self.db.debts(-10), [(4, 1, 4525), (5, 1, 4525)])
        self.assertEqual(self.db.version(-10), 1)

    async def test_correcting_invalidates_old_votes_and_buttons(self):
        self.msg.caption = "/check"
        await self.bot.photo(self.update, self.ctx)
        draft = self.bot.drafts[-10, 7]
        await self.press("currency:0:RUB", 1)
        await self.press("item:1:1", 2)
        draft.correct("item", ["1", "100", "Другой", "чай"])
        self.assertFalse(draft.by_item)
        draft.correct("total", ["225"])
        self.assertTrue(draft.by_item)
        await self.press("item:1:0", 4)
        await self.press("item:3:999", 4)
        self.assertNotIn(4, self.db.members(-10))
        self.assertEqual(draft.claims, {})
        await self.press("item:3:0", 4)
        self.assertEqual(draft.shares(), {1: 0, 4: 10000})

    async def test_one_explicit_publication_from_private_draft(self):
        self.bot.group_sharing = True
        self.bot.allowed.add(1)
        self.msg.chat.type = self.update.effective_chat.type = "private"
        self.update.effective_chat.id = 1
        self.ctx.bot.get_chat = AsyncMock(return_value=SimpleNamespace(title="Друзья"))
        self.ctx.bot.send_message.return_value.message_id = 55
        await self.bot.photo(self.update, self.ctx)
        draft = self.bot.drafts[1, 7]
        draft.correct("item", ["2", "125", "Какао"])
        await self.press("share:1:10", 1)  # No destination was offered.
        self.ctx.bot.send_message.assert_not_called()
        menu = await self.press("groups:1:0", 1)
        buttons = menu.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn("Друзья", buttons[0][0].text)
        self.assertEqual(buttons[1][0].url, "https://t.me/Bot?startgroup=split")
        await self.press("share:2:42", 1)
        self.ctx.bot.send_message.assert_not_called()
        share = buttons[0][0].callback_data
        await self.press(share, 1)
        await self.press(share, 1)
        self.ctx.bot.send_message.assert_awaited_once()
        chat, text = self.ctx.bot.send_message.await_args.args
        self.assertEqual(set(mentions(self.ctx.bot.send_message.await_args)), {("tg://user?id=1", "Лена")})
        self.assertEqual(chat, -10)
        self.assertIn("Какао", text)
        self.assertNotIn("Кофе", text)
        self.assertNotIn("/stats", text)
        group = self.bot.drafts[-10, 55]
        self.assertTrue(group.by_item)
        self.assertTrue(group.pending_currency)
        self.assertEqual(group.occurred_at, draft.occurred_at)
        self.assertEqual(group.token, draft.token)
        self.assertEqual(self.db.members(1), {})
        self.assertEqual(self.db.version(-10), 0)
        self.bot.forget_chat(-10)
        self.assertNotIn((-10, 55), self.bot.drafts)
        self.assertIn((1, 7), self.bot.drafts)

    async def test_disconnected_during_ocr_cannot_publish(self):
        self.msg.caption = "/check"
        def disconnected(data):
            self.bot.forget_chat(-10)
            return RECEIPT
        self.bot.scanner.scan.side_effect = disconnected
        await self.bot.photo(self.update, self.ctx)

        def disconnected_error(data):
            self.bot.forget_chat(-10)
            raise ValueError("unreadable")
        self.bot.scanner.scan.side_effect = disconnected_error
        await self.bot.photo(self.update, self.ctx)
        self.status.edit_text.assert_not_awaited()
        self.assertFalse(self.bot.drafts)

    async def test_mismatch_and_disabled_group_sharing(self):
        self.msg.caption = "/check"
        self.bot.scanner.scan.return_value = Receipt([Item("Чай", 3000)], 9000)
        await self.bot.photo(self.update, self.ctx)
        draft = self.bot.drafts[-10, 7]
        self.assertFalse(draft.by_item)
        await self.press("currency:0:RUB", 1)
        await self.press("item:1:0", 4)
        self.assertNotIn(4, self.db.members(-10))
        await self.press("participate:1:0", 4)
        self.assertEqual(draft.shares(), {1: 4500, 4: 4500})
        self.assertFalse(draft.claims)
        await self.press("participate:1:0", 4)
        self.assertEqual(draft.shares(), {1: 9000})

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
        # A newer request must survive replacement of this earlier draft.
        self.db.track_bill(111, -10, 8, 0, 1, "check", lifetime=900)
        query = self.update.callback_query = AsyncMock(message=self.status, data="mode:0:0")
        query.answer.side_effect = TelegramError("expired")
        await self.bot.callback(self.update, self.ctx)
        query.edit_message_text.assert_awaited_once()
        self.assertIn("поровну", query.edit_message_text.call_args.args[0])
        query.edit_message_text.side_effect = TelegramError("uneditable")
        self.ctx.bot.send_message.return_value.message_id = 9
        query.data = "person:1:2"
        await self.bot.callback(self.update, self.ctx)
        self.assertNotIn((-10, 7), self.bot.drafts)
        self.ctx.bot.delete_messages.assert_awaited_once_with(chat_id=-10, message_ids=[7])
        self.assertEqual(self.bot.drafts[-10, 9].shares(), {1: 10775, 2: 10775})
        query.message.message_id = 9
        query.data = "review:2:0"
        await self.bot.callback(self.update, self.ctx)
        query.data = "save:3:0"
        await self.bot.callback(self.update, self.ctx)
        self.ctx.bot.delete_messages.assert_awaited_once_with(chat_id=-10, message_ids=[7])
        self.assertIn("Чек учтён", self.ctx.bot.send_message.call_args.args[1])
        self.assertEqual(set(mentions(self.ctx.bot.send_message.call_args)),
                         {("tg://user?id=1", "Лена"), ("tg://user?id=2", "Маша")})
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
        self.assertEqual(mentions(self.ctx.bot.send_message.call_args),
                         [("tg://user?id=2", "Маша"), ("tg://user?id=1", "Лена")])
        self.db.settle(-10, 2, 1, self.db.version(-10))
        await self.bot.remind(self.ctx)
        self.ctx.bot.send_message.assert_awaited_once()

    async def test_balance_distinguishes_names_and_mentions_only_outstanding_debts_after_paid(self):
        for u in (2, 3):
            self.db.join(-10, u, "Лёша 🥨")
        self.db.record(-10, "a", 1, {2: 100, 3: 500})
        self.msg.text, self.ctx.args = "/balance", []
        await self.bot.command(self.update, self.ctx)
        payer = ("tg://user?id=1", "Лена")
        second = ("tg://user?id=2", "Лёша 🥨 (2)")
        third = ("tg://user?id=3", "Лёша 🥨 (3)")
        self.assertEqual(mentions(self.msg.reply_text.call_args), [second, payer, third, payer])
        query = await self.press(f"paid:{self.db.version(-10)}:2:1", 1)
        self.assertEqual(mentions(query.edit_message_text.call_args), [third, payer])
        query = await self.press(f"paid:{self.db.version(-10)}:3:1", 1)
        self.assertIn("Долгов нет", query.edit_message_text.call_args.args[0])
        self.assertNotIn("entities", query.edit_message_text.call_args.kwargs)

    async def test_balance_pages_restart_offsets_and_include_all_participants(self):
        for user in range(2, 49):
            self.db.join(-10, user, f"🛶 Участник {user}")
        self.db.record(-10, "large", 1, {user: 1800 for user in range(2, 49)})
        self.msg.text, self.ctx.args = "/balance", []
        await self.bot.command(self.update, self.ctx)
        calls = self.msg.reply_text.await_args_list
        self.assertGreater(len(calls), 1)
        debtors = []
        for call in calls:
            self.assertLessEqual(len(call.args[0]), 4096)
            self.assertEqual(len(mentions(call)), len(call.args[0].splitlines()) * 2)
            debtors.extend(mentions(call)[::2])
        self.assertEqual(debtors, [(f"tg://user?id={i}", f"🛶 Участник {i}") for i in range(2, 49)])

    async def test_balance_keeps_plain_debt_when_a_mention_is_rejected(self):
        self.db.record(-10, "a", 1, {2: 100})
        self.msg.text, self.ctx.args = "/balance", []
        self.msg.reply_text.side_effect = [BadRequest("Can't parse entities: user not found"), self.status]
        await self.bot.command(self.update, self.ctx)
        first, retry = self.msg.reply_text.await_args_list
        self.assertIn("entities", first.kwargs)
        self.assertNotIn("entities", retry.kwargs)
        self.assertEqual(first.args, retry.args)
        self.assertIn("Маша → Лена", retry.args[0])
        self.msg.reply_text.side_effect = BadRequest("Chat not found")
        with self.assertRaises(BadRequest):
            await self.bot.command(self.update, self.ctx)
        self.assertEqual(self.msg.reply_text.await_count, 3)

    async def test_telegram_application_can_be_built_offline(self):
        app = build_app("123:dummy", self.db, {-10})
        self.assertTrue(app.job_queue.get_jobs_by_name("remind"))
        # Register the intent in update order, before starting the background OCR task.
        bot = app.bot_data["receipt_bot"]
        self.assertIn(bot.queue_photo, [h.callback for h in app.handlers[0] if h.block])
