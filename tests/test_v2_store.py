from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest

from receiptbot.splits import apply_adjustment, simplify_debts, split_equal, split_weighted
from receiptbot.store import Store
from receiptbot.types import Item, Receipt


class TestV2SplitsAndStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "collector.sqlite3")
        self.store.upsert_user(10, "Артём", "artem")
        self.store.upsert_user(20, "Борис", "boris")
        self.store.upsert_user(30, "Вика", "vika")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_split_weighted_exact_kopecks(self):
        parts = split_weighted(100, {1: 1, 2: 2, 3: 1})
        self.assertEqual(parts, {1: 25, 2: 50, 3: 25})
        parts2 = split_weighted(100, {1: 1, 2: 1, 3: 1})
        self.assertEqual(sum(parts2.values()), 100)
        self.assertEqual(sorted(parts2.values()), [33, 33, 34])
        # Negative discount distribution
        disc = apply_adjustment({1: 1000, 2: 3000}, -400)
        self.assertEqual(disc, {1: 900, 2: 2700})

    def test_simplify_debts_reduces_chain(self):
        # A owes B 1000, B owes C 1000 -> net: A=-1000, B=0, C=+1000 -> 1 transfer A->C
        transfers = simplify_debts({1: -1000, 2: 0, 3: 1000})
        self.assertEqual(transfers, [(1, 3, 1000)])
        # Exact pair + remainder
        transfers2 = simplify_debts({1: -500, 2: -700, 3: 500, 4: 700})
        self.assertEqual(transfers2, [(2, 4, 700), (1, 3, 500)])

    def test_room_invite_guests_and_claim(self):
        room = self.store.create_room(10, "Пятница")
        artem_m = self.store.ensure_member(room["id"], 10)
        guest = self.store.add_guest(room["id"], "Боря (гость)")

        # Create 1-step expense with guest before Boris even has the bot
        self.store.create_expense(
            room["id"], 10, title="Такси", total=100000,
            payer_member_id=artem_m, split_mode="equal",
            splits=[{"memberId": artem_m}, {"memberId": guest["id"]}],
        )
        bal = self.store.room_balances(room["id"])
        self.assertEqual(bal["debts"], [{"from": guest["id"], "to": artem_m, "amount": 50000}])

        # Boris joins by invite and claims the guest slot
        joined = self.store.join_room(room["id"], 20, "Борис", "boris", claim_guest_id=guest["id"])
        self.assertEqual(joined["memberId"], guest["id"])
        members = self.store.room_members(room["id"])
        self.assertEqual(len(members), 2)
        self.assertFalse(any(m["isGuest"] for m in members))
        # Debt stays seamlessly attached to Boris's member_id
        self.assertEqual(self.store.room_balances(room["id"])["debts"][0]["from"], joined["memberId"])

    def test_one_step_expense_modes_and_edit_delete(self):
        room = self.store.create_room(10, "Поездка")
        m1 = self.store.ensure_member(room["id"], 10)
        m2 = self.store.join_room(room["id"], 20, "Борис")["memberId"]
        m3 = self.store.join_room(room["id"], 30, "Вика")["memberId"]

        # Shares mode: m1=1, m2=2, m3=1 on 4000 rub -> 1000 / 2000 / 1000
        exp = self.store.create_expense(
            room["id"], 10, title="Отель", total=400000,
            payer_member_id=m2, split_mode="shares",
            splits=[{"memberId": m1, "weight": 1}, {"memberId": m2, "weight": 2}, {"memberId": m3, "weight": 1}],
        )
        self.assertEqual(exp["status"], "committed")
        self.assertEqual(exp["payerMemberId"], m2)
        self.assertEqual(exp["shares"], {str(m1): 100000, str(m2): 200000, str(m3): 100000})

        # Edit committed expense to exact amounts
        exp2 = self.store.update_bill(
            exp["id"], split_mode="exact", total=300000,
            splits=[
                {"memberId": m1, "exactAmount": 50000},
                {"memberId": m2, "exactAmount": 150000},
                {"memberId": m3, "exactAmount": 100000},
            ],
        )
        self.assertEqual(exp2["total"], 300000)
        bal = self.store.room_balances(room["id"])
        self.assertEqual(bal["net"][m2], 150000)
        self.assertEqual(bal["net"][m1], -50000)
        self.assertEqual(bal["net"][m3], -100000)

        # Delete committed expense -> debts vanish
        self.store.delete_bill(exp["id"])
        self.assertEqual(self.store.room_balances(room["id"])["debts"], [])

    def test_receipt_portions_tips_edit_preserves_claims_and_restore_dropped(self):
        room = self.store.create_room(10, "Frank")
        m1 = self.store.ensure_member(room["id"], 10)
        m2 = self.store.join_room(room["id"], 20, "Борис")["memberId"]

        rec = Receipt(
            items=[Item("Пиво", 150000, 3, 50000), Item("Стейк", 100000, note="medium")],
            total=250000, qr_total=250000, title="Frank By Basta", source="fns",
            dropped=(Item("Соус", 20000),),
        )
        draft = self.store.create_receipt_draft(room["id"], 10, rec, payer_member_id=m1)
        self.assertEqual(len(draft["items"]), 2)
        self.assertEqual(len(draft["dropped"]), 1)
        beer_id, steak_id = draft["items"][0]["id"], draft["items"][1]["id"]
        dropped_id = draft["dropped"][0]["id"]

        # Portions: m1 had 2 beers, m2 had 1 beer -> 1000 vs 500; m2 had steak -> 1000
        self.store.set_item_claim(draft["id"], beer_id, m1, 2)
        self.store.set_item_claim(draft["id"], beer_id, m2, 1)
        self.store.set_item_claim(draft["id"], steak_id, m2, 1)

        # Edit receipt: rename steak + add 10% tip (+25000 kop) -> MUST preserve beer & steak claims!
        updated = self.store.update_bill(
            draft["id"],
            adjustment_amount=25000,
            adjustment_label="Чаевые 10%",
            items=[
                {"id": beer_id, "name": "Пиво 0.4", "amount": 150000},
                {"id": steak_id, "name": "Фланк стейк", "amount": 100000, "note": "medium"},
            ],
        )
        self.assertEqual(updated["unclaimedCount"], 0)
        # Base: m1=100000 (40%), m2=150000 (60%). Tip 25000 -> +10000 to m1, +15000 to m2!
        self.assertEqual(updated["shares"], {str(m1): 110000, str(m2): 165000})

        # Restore dropped item in 1 tap
        restored = self.store.update_bill(draft["id"], restore_item_id=dropped_id)
        self.assertEqual(len(restored["items"]), 3)
        self.assertEqual(len(restored["dropped"]), 0)
        self.assertEqual(restored["unclaimedCount"], 1)

        # Claim restored item & commit
        self.store.set_item_claim(draft["id"], dropped_id, m1, 1)
        committed = self.store.commit_bill(draft["id"])
        self.assertEqual(committed["status"], "committed")
        self.assertEqual(committed["total"], 295000)

    def test_partial_settlement_pending_confirm_and_sbp(self):
        self.store.update_sbp(10, "+7 999 123-45-67", "Т-Банк", "на карту")
        room = self.store.create_room(10, "Ужин")
        m1 = self.store.ensure_member(room["id"], 10)
        m2 = self.store.join_room(room["id"], 20, "Борис")["memberId"]

        self.store.create_expense(
            room["id"], 10, title="Ужин", total=200000,
            payer_member_id=m1, split_mode="equal",
            splits=[{"memberId": m1}, {"memberId": m2}],
        )
        # Debtor Boris reports a partial payment of 400 rub
        s = self.store.create_settlement(room["id"], m2, m1, 40000, initiated_by=20, confirm_now=False)
        self.assertEqual(s["status"], "pending")
        # Debt is still 1000 rub until confirmed
        self.assertEqual(self.store.room_balances(room["id"])["debts"][0]["amount"], 100000)

        # Creditor Artem confirms -> remaining debt is 600 rub
        self.store.update_settlement_status(s["id"], "confirmed")
        self.assertEqual(self.store.room_balances(room["id"])["debts"][0]["amount"], 60000)

        # SBP info is visible on room members
        m1_info = next(m for m in self.store.room_members(room["id"]) if m["id"] == m1)
        self.assertEqual(m1_info["sbp"]["phone"], "+7 999 123-45-67")
        self.assertEqual(m1_info["sbp"]["bank"], "Т-Банк")

    def test_debt_simplification_toggle(self):
        room = self.store.create_room(10, "Три друга")
        m1 = self.store.ensure_member(room["id"], 10)
        m2 = self.store.join_room(room["id"], 20, "Борис")["memberId"]
        m3 = self.store.join_room(room["id"], 30, "Вика")["memberId"]

        # m2 paid 1000 for m1; m3 paid 1000 for m2 -> simplified: m1 -> m3 1000!
        self.store.create_expense(room["id"], 20, title="A", total=100000, payer_member_id=m2,
                                  split_mode="exact", splits=[{"memberId": m1, "exactAmount": 100000}])
        self.store.create_expense(room["id"], 30, title="B", total=100000, payer_member_id=m3,
                                  split_mode="exact", splits=[{"memberId": m2, "exactAmount": 100000}])

        simplified = self.store.room_balances(room["id"])
        self.assertEqual(simplified["debts"], [{"from": m1, "to": m3, "amount": 100000}])

        # Toggle off simplification -> 2 pairwise transfers
        self.store.update_room(room["id"], simplify_debts=False)
        pairwise = self.store.room_balances(room["id"])
        self.assertEqual(len(pairwise["debts"]), 2)

    def test_orphan_dm_draft_and_assign_room(self):
        rec = Receipt(items=[Item("Кофе", 30000)], total=30000, title="Кофейня", source="ocr")
        orphan = self.store.create_receipt_draft(None, 10, rec)
        self.assertIsNone(orphan["roomId"])
        self.assertEqual(len(self.store.list_orphan_drafts(10)), 1)

        room = self.store.create_room(10, "Мои чеки")
        assigned = self.store.assign_bill_room(orphan["id"], room["id"], 10)
        self.assertEqual(assigned["roomId"], room["id"])
        self.assertEqual(assigned["payerMemberId"], self.store.ensure_member(room["id"], 10))

    def test_fns_quota_is_thread_safe(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            can = pool.submit(self.store.fns_can_use, "2026-12-21", 2).result()
            self.assertTrue(can)
            self.assertEqual(pool.submit(self.store.fns_record_use, "2026-12-21").result(), 1)
            self.assertEqual(pool.submit(self.store.fns_record_use, "2026-12-21").result(), 2)
            self.assertFalse(pool.submit(self.store.fns_can_use, "2026-12-21", 2).result())


if __name__ == "__main__":
    unittest.main()
