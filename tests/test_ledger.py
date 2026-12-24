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

    def test_only_payer_can_delete_in_the_right_chat_and_with_the_current_version(self):
        ledger = self.ledger
        token = "mini:expense:-1:10:nonce"
        ledger.record(-1, token, 10, {10: 50, 20: 51}, title="Такси")
        event = ledger.version(-1)
        ledger.record(-2, "other", 10, {20: 42})
        ledger.record(-1, "other", 10, {20: 25})
        current = ledger.version(-1)
        for args in [(-1, event, 20, current), (-2, event, 10, ledger.version(-2)),
                     (-1, event, 10, event), (-1, True, 10, current), (-1, event, 10.0, current),
                     (-1, event, 10, str(current)), (-1, 2**80, 10, current)]:
            self.assertFalse(ledger.delete_expense(*args))
        self.assertEqual(ledger.debts(-1), [(20, 10, 76)])
        self.assertTrue(ledger.delete_expense(-1, event, 10, current))
        self.assertGreater(ledger.version(-1), current)
        self.assertFalse(ledger.delete_expense(-1, event, 10, ledger.version(-1)))
        self.assertFalse(ledger.settle(-1, 20, 10, current))
        self.assertEqual(ledger.debts(-1), [(20, 10, 25)])
        self.assertEqual(ledger.debts(-2), [(20, 10, 42)])
        self.assertEqual([e["id"] for e in ledger.recent_events(-1)], [current])
        self.assertTrue(ledger.has_event(-1, token))
        self.assertFalse(ledger.record(-1, token, 10, {20: 51}))
        for table in ("shares", "event_titles", "event_fx"):
            self.assertIsNone(ledger.db.execute(f"SELECT 1 FROM {table} WHERE event=?", (event,)).fetchone())

    def test_legacy_expense_after_repayment_keeps_transfer_and_respects_currency(self):
        ledger = self.ledger
        ledger.record(-1, "old", 10, {20: 100})
        expense = ledger.version(-1)
        with ledger.db:
            ledger.db.execute("DELETE FROM event_fx")  # Pre-currency purchase.
        self.assertTrue(ledger.settle(-1, 20, 10, expense))
        payment = ledger.version(-1)
        self.assertFalse(ledger.delete_expense(-1, payment, 20, payment))
        self.assertFalse(ledger.remember_announcements(-1, payment, 1, [1]))
        ledger.set_currency(-1, "JPY")
        self.assertFalse(ledger.delete_expense(-1, expense, 10, ledger.version(-1)))
        ledger.set_currency(-1, "RUB")
        self.assertTrue(ledger.delete_expense(-1, expense, 10, ledger.version(-1)))
        self.assertEqual(ledger.debts(-1), [(10, 20, 100)])
        remaining, = ledger.recent_events(-1)
        self.assertTrue(remaining["payment"])
        self.assertEqual(remaining["id"], payment)

    def test_receipt_may_be_rescanned_without_reusing_the_old_id_or_its_announcements(self):
        ledger = self.ledger
        fingerprint = "a" * 64
        ledger.record(-1, fingerprint, 10, {20: 42})
        first = ledger.version(-1)
        self.assertTrue(ledger.remember_announcements(-1, first, 11, [23, 21, 21]))
        self.assertFalse(ledger.remember_announcements(-2, first, 11, [1]))
        self.assertEqual(ledger.announcement_ids(-1, first, 11), [21, 23])
        self.assertEqual(ledger.announcement_ids(-2, first, 11), [])
        self.assertEqual(ledger.announcement_ids(-1, first, 22), [])
        self.assertEqual(ledger.announcement_ids(-1, 2**80, 11), [])
        self.assertTrue(ledger.delete_expense(-1, first, 10, first))
        self.assertEqual(ledger.recent_events(-1), [])
        self.assertEqual(ledger.debts(-1), [])
        self.assertFalse(ledger.has_event(-1, fingerprint))
        self.assertFalse(ledger.remember_announcements(-1, first, 11, [25]))
        self.assertEqual(ledger.db.execute("SELECT * FROM event_announcements").fetchall(), [])
        deleted = ledger.version(-1)
        self.assertGreater(deleted, first)
        self.assertTrue(ledger.record(-1, fingerprint, 10, {20: 42}))
        self.assertFalse(ledger.record(-1, fingerprint, 10, {20: 42}))
        self.assertGreater(ledger.version(-1), deleted)
        self.assertFalse(ledger.delete_expense(-1, first, 10, ledger.version(-1)))
        self.assertFalse(ledger.settle(-1, 20, 10, first))
        self.assertEqual(ledger.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_unsafe_debt_rolls_back_the_whole_deletion(self):
        ledger = self.ledger
        ledger.record(-1, "base", 10, {20: 2**53 - 1})
        ledger.record(-1, "offset", 20, {10: 1})
        event = ledger.version(-1)
        ledger.remember_announcements(-1, event, 11, [1])
        ledger.record(-1, "extra", 10, {20: 1})
        current = ledger.version(-1)
        history = ledger.recent_events(-1)
        with self.assertRaises(ValueError):
            ledger.delete_expense(-1, event, 20, current)
        self.assertEqual(ledger.version(-1), current)
        self.assertEqual(ledger.recent_events(-1), history)
        self.assertEqual(ledger.announcement_ids(-1, event, 11), [1])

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
