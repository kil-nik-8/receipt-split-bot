import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from time import monotonic

from receiptbot.bot import Bot, Draft
from receiptbot.ledger import Ledger
from receiptbot.mini_logic import MAX_ITEMS, MAX_TOTAL, create_draft, mutate, state
from receiptbot.types import Item, Receipt


NAMES = {1: "Лена", 2: "Маша", 3: "Саша"}
NONCE = "c25de6bd-db5d-49cc-a03f-ab16782acac7"
EXPENSE = dict(action="expense", total=10001, title="Такси домой", people=[3, 2], nonce=NONCE)
ITEMS = [{"title": "Вода", "amount": 0}, {"title": "Пицца", "amount": 500}]
MANUAL = dict(action="manual", total=500, items=ITEMS, nonce=NONCE)


class MiniAppDraftTest(unittest.TestCase):
    def setUp(self):
        self.draft = Draft(1, "key", Receipt([Item("Вода", 0), Item("Пирог", 202, 2, 101)], 202))

    def rejected(self, user, **request):
        before = deepcopy(vars(self.draft))
        with self.assertRaises(ValueError):
            mutate(self.draft, user, NAMES, request)
        self.assertEqual(vars(self.draft), before)

    def test_only_owner_assigns_portions_without_review_or_reopen(self):
        d = self.draft
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[2, 3]))
        self.assertEqual((d.revision, d.generation), (1, 0))
        self.rejected(2, action="claim", index=2, people=[2])
        self.rejected(3, action="claim", index=1, people=[2])
        mutate(d, 1, NAMES, dict(action="claim", index=2, people=[2, 3]))
        self.assertEqual(d.validated_shares(), {1: 0, 2: 101, 3: 101})
        self.assertEqual((d.revision, d.generation), (2, 0))
        self.rejected(3, action="claim", index=1, people=[3])
        self.rejected(2, action="claim", index=1, people=[1, 2, 3])
        self.rejected(1, action="participants", people=[2])
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[2]))
        self.assertEqual(d.claims[1], {2})
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[]))
        self.assertEqual(d.unclaimed, 1)
        with self.assertRaises(ValueError):
            d.validated_shares()
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[3]))
        self.assertEqual(d.validated_shares(), {1: 0, 2: 51, 3: 151})
        for action in ("review", "reopen"):
            self.rejected(1, action=action)
            self.rejected(2, action=action)
        self.rejected(3, action="mode")
        mutate(d, 1, NAMES, dict(action="mode"))
        self.assertFalse(d.by_item)
        self.assertEqual((d.revision, d.generation), (6, 1))

    def test_free_rows_invalid_indices_members_and_unsupported_actions(self):
        for index in (None, False, 0, 1.0, -1, 3, "1", [], {}):
            with self.subTest(index=index):
                self.rejected(1, action="claim", index=index, people=[2])
        for ids in (None, [True], [1.0], [1, 1], [4], [[]], "2", [1, 2, 3, 4], {}):
            with self.subTest(ids=ids):
                self.rejected(1, action="claim", index=1, people=ids)
        self.rejected(4, action="claim", index=1, people=[1])
        self.rejected(True, action="claim", index=1, people=[1])
        self.rejected(1, action="save")
        self.rejected(1, action=["mode"])
        self.draft.private = True
        self.rejected(1, action="claim", index=1, people=[1])

    def test_bulk_corrections_validate_before_clearing_assignments(self):
        d = self.draft
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[2]))
        self.rejected(2, action="edit", items=ITEMS, total=500)
        self.rejected(1, action="edit", items=ITEMS, total=499)
        self.rejected(1, action="edit", items=ITEMS + [None], total=500)
        mutate(d, 1, NAMES, dict(action="edit", items=ITEMS, total=500))
        self.assertEqual((d.revision, d.generation, d.people, d.claims), (2, 1, {1}, {}))
        self.assertEqual(d.unclaimed, 1)
        self.assertEqual(d.total, 500)
        self.assertTrue(d.by_item)
        self.assertIn("Пицца", d.preview(NAMES)[0])
        self.draft = Draft(1, "x", Receipt([], 600, qr_total=500, skipped=("Пропуск",)))
        self.rejected(1, action="edit", items=[{"title": "Рис", "amount": 600}], total=600)
        mutate(self.draft, 1, NAMES, dict(action="edit", items=ITEMS, total=500))
        self.assertEqual(self.draft.skipped, [])
        self.assertTrue(self.draft.by_item)

    def test_expense_payer_can_opt_out_and_friends_cannot_change_even_their_own_choice(self):
        self.draft = d = create_draft(-1, 1, NAMES, EXPENSE)
        self.assertEqual(d.validated_shares(), {2: 5001, 3: 5000})
        self.rejected(2, action="participants", people=[2])
        self.rejected(3, action="participants", people=[2])
        self.rejected(1, action="claim", index=0, people=[2])
        mutate(d, 1, NAMES, dict(action="participants", people=[2]))
        self.assertEqual(d.validated_shares(), {2: 10001})
        mutate(d, 1, NAMES, dict(action="participants", people=[]))
        with self.assertRaises(ValueError):
            d.validated_shares()
        mutate(d, 1, NAMES, dict(action="participants", people=[1, 3]))
        self.assertEqual((d.revision, d.generation), (3, 0))
        self.rejected(1, action="edit", items=ITEMS, total=500)
        mutate(d, 1, NAMES, dict(action="edit", items=[], total=500))
        self.assertEqual((d.total, d.people, d.expense_name), (500, {1, 3}, "Такси домой"))
        self.assertEqual(d.validated_shares(), {1: 250, 3: 250})
        mutate(d, 1, NAMES, dict(action="participants", people=[1]))
        with self.assertRaises(ValueError):
            d.validated_shares()

    def test_manual_discount_and_gross_edits_use_net_target_and_keep_qr_fixed(self):
        data = dict(MANUAL, total=402, discount=98)
        self.draft = d = create_draft(-1, 1, NAMES, data)
        self.assertEqual((d.options[1].amount, d.options[1].gross), (402, 500))
        self.assertTrue(d.by_item)
        for value in (True, "98", 98.0, -1, 500, 99):
            with self.assertRaises(ValueError):
                create_draft(-1, 1, NAMES, {**data, "discount": value})
        with self.assertRaises(ValueError):
            create_draft(-1, 1, NAMES, dict(EXPENSE, discount=35))
        self.draft = d = Draft(1, "key", Receipt([Item("Чай", 500)], 402, qr_total=402))
        self.rejected(2, action="edit", items=ITEMS, total=402, discount=98)
        self.rejected(1, action="edit", items=ITEMS, total=401, discount=99)
        self.rejected(1, action="edit", items=ITEMS, total=402, discount=99)
        mutate(d, 1, NAMES, dict(action="edit", items=ITEMS, total=402, discount=98))
        self.assertEqual((d.discount, d.options[1].amount, d.options[1].gross), (98, 402, 500))
        mutate(d, 1, NAMES, dict(action="claim", index=1, people=[2, 3]))
        self.assertEqual(d.validated_shares(), {1: 0, 2: 201, 3: 201})
        mutate(d, 1, NAMES, dict(action="edit", items=[dict(title="Чай", amount=402)], total=402, discount=0))
        self.assertEqual((d.discount, d.options[0].gross), (0, None))

    def test_create_idempotency_scope_and_validation(self):
        token = create_draft(-1, 1, NAMES, EXPENSE).token
        self.assertEqual(token, create_draft(-1, 1, NAMES, {**EXPENSE, "nonce": NONCE.upper()}).token)
        self.assertNotEqual(token, create_draft(-2, 1, NAMES, EXPENSE).token)
        self.assertNotEqual(token, create_draft(-1, 3, NAMES, EXPENSE).token)
        self.assertNotEqual(token, create_draft(-1, 1, NAMES, MANUAL).token)
        self.assertTrue(create_draft(-1, 1, NAMES, MANUAL).can_assign)
        for invalid in [dict(nonce=""), dict(nonce=1), dict(action="save"), dict(title=["Я"]),
                        dict(title=" \t"), dict(title="а"*81), dict(title="\ud800"), dict(people=[]),
                        dict(people=[True]), dict(people=[999]), dict(total=0), dict(total=True),
                        dict(total=-1), dict(total="123"), dict(total=1.5), dict(total=MAX_TOTAL+1)]:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                create_draft(-1, 1, NAMES, {**EXPENSE, **invalid})
        for items in (None, [], [None], [ITEMS[0]]*MAX_ITEMS+ITEMS,
                      [dict(title="", amount=500)], [dict(title="A", amount=500.0)],
                      [dict(title="A", amount=501), dict(title="B", amount=-1)]):
            with self.assertRaises(ValueError):
                create_draft(-1, 1, NAMES, {**MANUAL, "items": items})


class MiniAppStateTest(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.addCleanup(self.ledger.db.close)
        self.bot = Bot(self.ledger, {-1, -2})
        for uid, name in NAMES.items():
            self.ledger.join(-1, uid, name)
        self.ledger.join(-2, 1, "Другой чат")

    def test_other_owners_private_expired_and_other_chat_are_hidden(self):
        d = Draft(1, "private-token", Receipt([Item("Вода", 0), Item("Пирог", 202, 2, 101)],
                                             202, qr_total=202, receipt_id="private-id"))
        d.photo_file_id = "private-photo"
        d.photo_data = b"private-bytes"
        mutate(d, 1, NAMES, dict(action="claim", index=2, people=[2]))
        self.bot.drafts = {
            (-1, 4): d, (-1, 5): Draft(1, "old", d.receipt, expires=monotonic()-1),
            (-1, 6): Draft(1, "own", d.receipt, private=True), (-2, 99): d,
            (-1, 8): Draft(1, "unread", Receipt([], None)),
        }
        self.ledger.record(-2, "expense:private", 1, {1: 10}, title="Другой чат")
        other = state(self.bot, -1, 2, "Друзья", 4)
        self.assertEqual((other["drafts"], other["focus"], other["history"]), ([], None, []))
        result = state(self.bot, -1, 1, "Друзья", 4)
        self.assertEqual((result["me"], result["focus"], result["history"]), (1, 4, []))
        blank, check = result["drafts"]
        self.assertEqual(blank["shares"], {})
        self.assertEqual(check["id"], 4)
        self.assertEqual(check["revision"], 1)
        self.assertEqual(check["items"][2], dict(title="Пирог (2/2)", amount=101, issue=None, people=[2]))
        self.assertEqual(check["shares"], {1: 0, 2: 101})
        self.assertIs(check["photo"], True)
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("Другой чат", json.dumps(result, ensure_ascii=False))
        self.assertIsNone(state(self.bot, -1, 1, "Друзья", 99)["focus"])
        with self.assertRaises(ValueError):
            state(self.bot, -2, 3, "Другой чат")
        self.bot.allowed.clear()
        with self.assertRaises(ValueError):
            state(self.bot, -1, 2, "Друзья")

    def test_manual_title_round_trips_without_telegram_truncation(self):
        data = {**MANUAL, "items": [dict(title="я" * 80, amount=500)]}
        self.bot.drafts[-1, 5] = create_draft(-1, 1, NAMES, data)
        draft = state(self.bot, -1, 1, "Группа")["drafts"][0]
        self.assertEqual(draft["items"][0]["title"], "я" * 80)

    def test_history_contains_titles_and_payments_without_tokens(self):
        l = self.ledger
        self.assertTrue(l.record(-1, "expense:secret", 1, {1: 50, 2: 51}, title="Такси"))
        self.assertFalse(l.record(-1, "expense:secret", 1, {2: 102}, title="Другое"))
        self.assertEqual(state(self.bot, -1, 2, "Группа")["debts"], [{"from": 2, "to": 1, "amount": 51}])
        self.assertTrue(l.settle(-1, 2, 1, l.version(-1)))
        result = state(self.bot, -1, 1, "Группа")
        self.assertEqual(result["debts"], [])
        payment, taxi = result["history"]
        self.assertTrue(payment["payment"])
        self.assertFalse(payment["canDelete"])
        self.assertTrue(taxi["canDelete"])
        self.assertFalse(any(row["canDelete"] for row in state(self.bot, -1, 2, "Группа")["history"]))
        self.assertEqual((payment["payer"], payment["shares"], payment["amount"]), (2, {1: 51}, 51))
        self.assertEqual((taxi["payment"], taxi["title"], taxi["amount"]), (False, "Такси", 101))
        self.assertIsInstance(taxi["date"], int)
        self.assertNotIn("secret", json.dumps(result))
        self.assertEqual(result["version"], payment["id"])
        with self.assertRaises(ValueError):
            l.record(-1, "expense:invalid", 1, {3: 123}, title="я"*81)
        self.assertEqual(l.version(-1), payment["id"])

    def test_existing_database_migration_and_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"ledger.sqlite3")
            l = Ledger(path)
            l.join(-1, 1, "Лена")
            l.join(-1, 2, "Маша")
            l.record(-1, "expense:old", 2, {1: 50})
            l.db.execute("DROP TABLE event_titles")
            l.db.close()
            upgraded = Ledger(path)
            self.addCleanup(upgraded.db.close)
            self.assertEqual(upgraded.recent_events(-1)[0]["title"], "Расход")
            self.assertEqual(upgraded.debts(-1), [(1, 2, 50)])
            for i in range(101):
                upgraded.record(-1, f"manual-{i}", 1, {1: 50, 2: 51})
            recent = upgraded.recent_events(-1)
            self.assertEqual(len(recent), 100)
            self.assertEqual(recent[-1]["amount"], 101)
            self.assertEqual(recent[-1]["title"], "Чек")
            self.assertEqual(upgraded.db.execute("PRAGMA foreign_key_check").fetchall(), [])
