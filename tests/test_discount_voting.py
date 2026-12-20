"""Receipt-wide discounts use printed prices for edits and net prices for votes."""
from decimal import Decimal
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

from receiptbot.bot import Bot, Draft
from receiptbot.currency import Quote
from receiptbot.fx import debt_shares, select_currency
from receiptbot.ledger import Ledger
from receiptbot.types import Item, Receipt
from receiptbot.voting import portions


NAMES = {1: "Первый", 2: "Второй", 3: "Третий"}


class DiscountVotingTest(TestCase):
    def test_quantity_first_then_proportional_net_prices_including_free_rows(self):
        items = [Item("Чай", 200, 2, 100), Item("Вода", 0), Item("Пирог", 300)]
        draft = Draft(1, "test", Receipt(items, 399, qr_total=399, discount=101))
        self.assertTrue(draft.by_item)
        self.assertEqual(draft.subtotal, 399)
        self.assertEqual([p.gross for p in draft.options], [100, 100, 0, 300])
        self.assertEqual([p.amount for p in draft.options], [80, 80, 0, 239])
        self.assertEqual(draft.unclaimed, 3)
        text, _ = draft.preview(NAMES)
        self.assertIn("Чай (1/2) · 0,80 ₽", text)
        self.assertIn("−1,01 ₽", text)
        self.assertIn("пропорционально", text)
        draft.click("item", 0, 1, NAMES)
        draft.click("item", 1, 2, NAMES)
        with self.assertRaises(ValueError):
            draft.click("item", 2, 3, NAMES)
        for user in (2, 3):
            draft.click("item", 3, user, NAMES)
        self.assertEqual(draft.validated_shares(), {1: 80, 2: 200, 3: 119})
        draft.click("mode", 0, 1, NAMES)
        self.assertEqual(draft.validated_shares(), {1: 133, 2: 133, 3: 133})
        draft.click("mode", 0, 1, NAMES)
        draft.click("review", 0, 1, NAMES)
        self.assertIn("−1,01 ₽", draft.preview(NAMES)[0])

    def test_rounding_ties_use_receipt_order_without_float_arithmetic(self):
        unit = 9_999_999_999
        items = [Item("Вода", 0), Item("Сок", unit * 3, 3, unit)]
        self.assertEqual([p.amount for p in portions(items, 1)], [0, unit, unit, unit - 1])
        self.assertTrue(all(p.gross is None for p in portions(items)))

    def test_corrections_keep_the_discount_but_block_voting_until_reconciled(self):
        draft = Draft(1, "test", Receipt([Item("Чай", 200, 2, 100)], 125, discount=75))
        draft.click("item", 0, 1, NAMES)
        draft.correct("item", ["1", "2", "Сок"])
        self.assertEqual(draft.items, [Item("Сок", 200, 2, 100)])
        self.assertEqual([p.amount for p in draft.options], [63, 62])
        self.assertEqual(draft.claims, {})
        draft.correct("item", ["1", "0"])
        self.assertFalse(draft.can_assign)
        draft.correct("item", ["+", "3", "Сок"])
        self.assertFalse(draft.can_assign)
        draft.correct("total", ["2,25"])
        self.assertTrue(draft.by_item)
        self.assertEqual(draft.discount, 75)
        self.assertEqual(draft.options[0].amount, 225)


class DiscountCurrencyTest(IsolatedAsyncioTestCase):
    async def test_currency_reallocates_from_original_prices_and_then_converts(self):
        items = [Item("Чай", 200, 2, 100), Item("Кофе", 100)]
        draft = Draft(1, "test", Receipt(items, 200, qr_total=200, discount=100))
        self.assertEqual([p.amount for p in draft.options], [67, 67, 66])
        for i in range(3):
            draft.click("item", i, i + 1, NAMES)
        quote = Quote("JPY", "RUB", Decimal("0.515"), draft.occurred_at, draft.occurred_at, "test")
        with patch("receiptbot.fx.get_quote", return_value=quote):
            await select_currency(draft, "JPY")
        self.assertEqual((draft.total, draft.discount, draft.receipt.discount), (2, 1, 1))
        self.assertEqual(draft.receipt.qr_total, 2)
        self.assertEqual([p.amount for p in draft.options], [1, 1, 0])
        self.assertEqual(draft.claims, {0: {1}, 1: {2}})
        self.assertEqual(draft.validated_shares(), {1: 1, 2: 1})
        self.assertEqual(debt_shares(draft), {1: 52, 2: 51})
        await select_currency(draft, "RUB")
        self.assertEqual(draft.items, items)
        self.assertEqual([p.amount for p in draft.options], [67, 67, 66])
        self.assertEqual(draft.unclaimed, 1)

    async def test_sharing_a_checked_private_receipt_retains_discount(self):
        ledger = Ledger(":memory:")
        self.addCleanup(ledger.db.close)
        bot = Bot(ledger, {-1}, group_sharing=True)
        draft = Draft(1, "test", Receipt([Item("Сок", 500)], 450, discount=50), private=True)
        self.assertIn("−0,50 ₽", draft.private_preview()[0])
        draft.destinations = {-1: "Группа"}
        telegram = SimpleNamespace(id=42, send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
        await bot.share(draft, -1, SimpleNamespace(id=1, full_name=NAMES[1]), SimpleNamespace(bot=telegram))
        group = bot.drafts[-1, 7]
        self.assertTrue(group.pending_currency)
        self.assertTrue(group.by_item)
        self.assertEqual(group.discount, 50)
        self.assertIn("−0,50", telegram.send_message.await_args.args[1])
        await select_currency(group, "RUB")
        self.assertEqual(group.options[0].amount, 450)
