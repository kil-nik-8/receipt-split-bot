import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from receiptbot.currency import CURRENCIES, Quote, require_currency, rescale
from receiptbot.ledger import Ledger
from receiptbot.types import Item, money


RATE = Quote("EUR", "RUB", Decimal("89.125"), 4000, 3600, "test")


class CurrencyTest(unittest.TestCase):
    def test_precision_and_receipt_display(self):
        self.assertEqual(set(CURRENCIES.values()), {0, 2, 3})
        self.assertEqual(money(-300050), "-3 000,50 ₽")
        self.assertEqual(money(300050, "JPY"), "300 050 JPY")
        self.assertEqual(money(10, "KWD"), "0,010 KWD")
        self.assertEqual(Item("Чай", 1250, 2, 625).display_price("KWD"), "2 × 0,625 KWD = 1,250 KWD")
        self.assertEqual(Item("Вода", 0).display_price("USD"), "Бесплатно")
        for bad in (None, {}, [], "usd", "XAU", "EUR ", "XYZ", 1, False):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                require_currency(bad)

    def test_currency_selection_preserves_the_typed_number_exactly(self):
        self.assertEqual(rescale(1200, "RUB", "JPY"), 12)
        self.assertEqual(rescale(1234, "RUB", "KWD"), 12340)
        self.assertEqual(rescale(-12, "JPY", "KWD"), -12000)
        self.assertEqual(rescale(0, "JPY", "USD"), 0)
        for n, old, new in ((1, "KWD", "EUR"), (1, "USD", "JPY"), (1.1, "JPY", "USD")):
            with self.assertRaises(ValueError):
                rescale(n, old, new)

    def test_rounding_and_minor_units(self):
        self.assertEqual(RATE.convert(100), 8913)
        self.assertEqual(RATE.convert(-100), -8913)
        self.assertEqual(replace(RATE, currency="JPY", rate=Decimal("0.515")).convert(1), 52)
        self.assertEqual(replace(RATE, currency="KWD", rate=Decimal(250)).convert(1234), 30850)
        self.assertEqual(replace(RATE, group_currency="JPY", rate=Decimal(150)).convert(101), 152)
        self.assertEqual(replace(RATE, group_currency="KWD", rate=Decimal("0.360")).convert(101), 364)
        below_half = replace(RATE, rate=Decimal("0.4999999999999999999999999999999"))
        self.assertEqual(below_half.convert(1), 0)
        self.assertEqual(below_half.allocate({1: 1}), {1: 0})

    def test_invalid_quotes(self):
        for rate in ("0", "-1", "NaN", "Infinity", "1e10000000"):
            with self.assertRaises(ValueError):
                replace(RATE, rate=Decimal(rate))
        for changes in (dict(rate=1.5), dict(group_currency="EUR"), dict(currency="bad"), dict(rate_at=4001)):
            with self.assertRaises(ValueError):
                replace(RATE, **changes)

    def test_share_allocation_balances_once_and_is_order_independent(self):
        quote = replace(RATE, rate=Decimal("1.45"))
        shares = {10: 1, 50: 2, 40: 1, 30: 0}
        expected = {10: 2, 50: 3, 40: 1, 30: 0}
        self.assertEqual(quote.allocate(shares), expected)
        self.assertEqual(quote.allocate(dict(reversed(shares.items()))), expected)
        self.assertEqual(sum(expected.values()), quote.convert(sum(shares.values())))
        yen = replace(RATE, currency="JPY", rate=Decimal("0.50"))
        self.assertEqual(yen.allocate({i: Fraction(1, 3) for i in (3, 2, 1)}), {1: 17, 2: 17, 3: 16})
        self.assertEqual(quote.allocate({}), {})
        for bad in (-1, 1.0, False):
            with self.assertRaises(ValueError):
                quote.allocate({1: bad})


class CurrencyLedgerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = str(Path(folder.name) / "db")
        self.ledger = Ledger(self.path)
        self.addCleanup(self.ledger.db.close)
        for chat in (-1, -2):
            for uid in (10, 20):
                self.ledger.join(chat, uid, str(uid))

    def test_legacy_ruble_db_and_history_survive_currency_switches_and_restart(self):
        ledger = self.ledger
        # Simulate a pre-FX database with an unsettled ruble debt.
        ledger.record(-1, "old", 10, {10: 100, 20: 200})
        ledger.db.executescript("DROP TABLE event_fx; DROP TABLE group_currencies;")
        ledger.db.close()
        ledger = Ledger(self.path)
        with closing(ledger.db):
            self.assertEqual(ledger.currency(-1), "RUB")
            self.assertEqual(ledger.debts(-1), [(20, 10, 200)])
            with self.assertRaises(ValueError):
                ledger.set_currency(-1, "JPY")
            self.assertTrue(ledger.settle(-1, 20, 10, ledger.version(-1)))
            ledger.set_currency(-1, "JPY")
            self.assertEqual(ledger.currency(-2), "RUB")
            yen = replace(RATE, group_currency="JPY", rate=Decimal("150.001"))
            ledger.record(-1, "new", 10, {20: 150}, quote=yen, original_total=100)
            self.assertEqual(ledger.debts(-1), [(20, 10, 150)])
            self.assertTrue(ledger.settle(-1, 20, 10, ledger.version(-1)))
            ledger.set_currency(-1, "RUB")
            ledger.record(-1, "after", 10, {20: 10})
        upgraded = Ledger(self.path)
        with closing(upgraded.db):
            self.assertEqual(upgraded.debts(-1), [(20, 10, 10)])
            after, payment, purchase, paid_rub, old = upgraded.recent_events(-1)
            self.assertEqual(after["groupCurrency"], "RUB")
            self.assertTrue(payment["payment"])
            self.assertEqual((payment["currency"], payment["groupCurrency"], payment["amount"]), ("JPY", "JPY", 150))
            self.assertEqual((purchase["originalTotal"], purchase["amount"]), (100, 150))
            self.assertEqual({k: purchase[k] for k in yen.as_dict()}, yen.as_dict())
            self.assertEqual(paid_rub["currency"], "RUB")
            self.assertEqual((old["currency"], old["groupCurrency"], old["rate"]), ("RUB", "RUB", "1"))
            self.assertEqual(old["originalTotal"], 300)
            self.assertEqual(old["occurredAt"], old["date"])
            self.assertEqual(upgraded.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_atomic_record_rejects_mismatches_and_stale_group_currency(self):
        ledger = self.ledger
        for original in (None, True, 99, 100.0):
            with self.assertRaises(ValueError):
                ledger.record(-1, "receipt", 10, {20: 8913}, quote=RATE, original_total=original)
        ledger.set_currency(-1, "USD")
        with self.assertRaises(ValueError):
            ledger.record(-1, "receipt", 10, {20: 8913}, quote=RATE, original_total=100)
        self.assertEqual(ledger.version(-1), 0)
        self.assertEqual(ledger.recent_events(-1), [])
        self.assertEqual(ledger.debts(-1), [])
        ledger.set_currency(-1, "RUB")
        self.assertTrue(ledger.record(-1, "receipt", 10, {20: 8913}, quote=RATE, original_total=100))
        self.assertFalse(ledger.record(-1, "receipt", 10, {20: 50}))
        self.assertEqual(ledger.debts(-1), [(20, 10, 8913)])
        self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM event_fx").fetchone()[0], 1)

    def test_group_settings_are_persistent_and_isolated(self):
        self.ledger.set_currency(-1, "KWD")
        other = Ledger(self.path)
        with closing(other.db):
            self.assertEqual(other.currency(-1), "KWD")
            self.assertEqual(other.currency(-2), "RUB")
            with self.assertRaises(ValueError):
                other.set_currency(-1, "XXX")
            self.assertEqual(self.ledger.currency(-1), "KWD")

    def test_accumulated_debt_must_still_allow_a_full_payment(self):
        ledger = self.ledger
        ledger.record(-1, "one", 10, {20: 2**53 - 1})
        with self.assertRaises(ValueError):
            ledger.record(-1, "two", 10, {20: 1})
        self.assertEqual(ledger.debts(-1), [(20, 10, 2**53 - 1)])
        self.assertTrue(ledger.settle(-1, 20, 10, ledger.version(-1)))
        self.assertEqual(ledger.debts(-1), [])
