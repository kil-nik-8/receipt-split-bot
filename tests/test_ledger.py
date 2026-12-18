import sqlite3
import tempfile
import unittest
from pathlib import Path

from receiptbot.ledger import Ledger, split


class TestLedger(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.db.close)
        for group in (-2, -1):
            for user in (10, 20, 30):
                self.ledger.join(group, user, f"Пользователь {user}")

    def test_repeat_sender_only_updates_a_changed_name_in_that_chat(self):
        before = self.ledger.db.total_changes
        self.ledger.join(-1, 10, "Пользователь 10")
        self.assertEqual(self.ledger.db.total_changes, before)
        self.ledger.join(-1, 10, "Маша")
        self.assertEqual(self.ledger.db.total_changes, before + 1)
        self.assertEqual(self.ledger.members(-1)[10], "Маша")
        self.assertEqual(self.ledger.members(-2)[10], "Пользователь 10")

    def test_rounding(self):
        self.assertEqual(split(100, {20, 10, 30}), {10: 34, 20: 33, 30: 33})
        self.assertEqual(split(1, {10, 20}), {10: 1, 20: 0})
        for amount, people in [(0, {1}), (-1, {1}), (10.1, {1}), (10, set())]:
            with self.assertRaises(ValueError):
                split(amount, people)

    def test_ocr_ratings_counted_separately(self):
        for rating in (0, 0, 1, 2):
            self.ledger.rate(42, rating)
        self.assertEqual(self.ledger.stats(42), {0: 2, 1: 1, 2: 1})
        self.assertEqual(self.ledger.stats(52), {})
        self.assertEqual(self.ledger.members(42), {})
        self.assertEqual(self.ledger.version(42), 0)

    def test_duplicate_and_isolation(self):
        ledger = self.ledger
        self.assertTrue(ledger.record(-1, "x", 10, {10: 20, 20: 20}))
        self.assertFalse(ledger.record(-1, "x", 20, {10: 40}))
        self.assertTrue(ledger.record(-2, "x", 30, {20: 60}))
        ledger.record(-1, "y", 20, {10: 10})
        self.assertEqual(ledger.debts(-1), [(20, 10, 10)])
        self.assertEqual(ledger.debts(-2), [(20, 30, 60)])

    def test_old_balance_cannot_settle_new_debt(self):
        ledger = self.ledger
        ledger.record(-1, "x", 20, {10: 200})
        old = ledger.version(-1)
        self.assertFalse(ledger.settle(-1, 20, 10, old))
        self.assertTrue(ledger.settle(-1, 10, 20, old))
        self.assertEqual(ledger.debts(-1), [])
        ledger.record(-1, "y", 20, {10: 200})
        self.assertFalse(ledger.settle(-1, 10, 20, old))
        self.assertEqual(ledger.debts(-1), [(10, 20, 200)])

    def test_no_partial_insert(self):
        ledger = self.ledger
        for shares in ({}, {30: -2}, {40: 10}, {10: 20.1}):
            with self.assertRaises(ValueError):
                ledger.record(-1, "broken", 10, shares)
        with self.assertRaises(sqlite3.IntegrityError):
            ledger.record(-1, "broken", 77, {10: 15})
        self.assertEqual(ledger.version(-1), 0)

    def test_reminders_opt_in_and_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "db" / "test.sqlite3")
            ledger = Ledger(path)
            self.assertEqual(ledger.scheduled(), [])
            ledger.reminders(-3, True)
            ledger.join(-3, 10, "Катя")
            ledger.join(-3, 20, "Макс")
            ledger.record(-3, "id", 10, {20: 42})
            ledger.db.close()
            ledger = Ledger(path)
            self.addCleanup(ledger.db.close)
            self.assertEqual(ledger.debts(-3), [(20, 10, 42)])
            self.assertEqual(ledger.scheduled(), [-3])
            ledger.reminders(-3, False)
            self.assertEqual(ledger.scheduled(), [])
