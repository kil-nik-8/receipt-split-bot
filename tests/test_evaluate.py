import json
import unittest

from bench.evaluate import evaluate, load_rows


def receipt(key, *items, total=None):
    return json.dumps({
        "id": key,
        "items": [{"name": name, "amount": amount} for name, amount in items],
        "total": total,
    })


class EvaluateTests(unittest.TestCase):
    def test_duplicates_and_privacy(self):
        item = ("Мёд-1", 12500)
        reference = load_rows([receipt("private-id", item, item, total=25000)])
        actual = load_rows([receipt("private-id", ("МЕД 1", 12500), total=25000)])
        report = evaluate(reference, actual)
        for key in ("amount", "strict", "fuzzy"):
            self.assertEqual(report[key], {
                "matched": 1, "precision": 1, "recall": 0.5, "f1": 0.6667,
                "all_items": 0, "full_receipts": 0,
            })
        for value in ("private-id", "Мёд", "12500", "25000"):
            self.assertNotIn(value, json.dumps(report, ensure_ascii=False))

    def test_fuzzy_finds_maximum_not_greedy(self):
        gold = load_rows([receipt("1", ("abcde", 10), ("abcdf", 10), total=20)])
        # Both match the first prediction at >= 80%, only abcde matches the second.
        pred = load_rows([receipt("1", ("abcde", 10), ("xbcde", 10), total=20)])
        report = evaluate(gold, pred)
        self.assertEqual(report["strict"]["matched"], 1)
        self.assertEqual(report["fuzzy"]["matched"], 2)
        self.assertEqual(report["fuzzy"]["full_receipts"], 1)

    def test_wrong_amount_and_wrong_receipt(self):
        a, b = ("сок", 100), ("рис", 150)
        gold = load_rows([receipt("1", a, b), receipt("2", a), receipt("3", b)])
        pred = load_rows([
            receipt("3", a), receipt("2", b), receipt("1", ("сок", 150), ("рис", 100)),
        ])
        report = evaluate(gold, pred)
        self.assertEqual(report["amount"]["matched"], 2)
        self.assertEqual(report["fuzzy"]["matched"], 0)
        self.assertEqual(report["strict"]["matched"], 0)
        self.assertIsNone(report["totals"]["accuracy"])

    def test_coverage_missing_and_unknown_labels(self):
        item = ("чай", 200)
        gold = load_rows([receipt("a", item), receipt("b", item, total=200), receipt("c", total=600)])
        pred = load_rows([receipt("c", item, total=600), receipt("a", item, total=200)])
        report = evaluate(gold, pred)
        self.assertEqual(report["totals"], {
            "known": 2, "found": 1, "correct": 1, "coverage": 0.5, "accuracy": 0.5,
        })
        self.assertEqual(report["item_coverage"], 0.5)
        self.assertEqual(report["with_items_and_total"], 1)
        self.assertEqual(report["predicted_items"], 1)
        self.assertEqual(report["strict"]["all_items"], 1)
        self.assertEqual(report["strict"]["full_receipts"], 0)
        self.assertEqual(report["per_receipt"][1]["predicted"], 0)

    def test_reject_ambiguous_data(self):
        with self.assertRaises(ValueError):
            load_rows([receipt("x"), receipt("x")])
        with self.assertRaises(ValueError):
            load_rows([receipt("x", ("чай", 1.99))])
        with self.assertRaises(ValueError):
            evaluate(load_rows([receipt("x")]), load_rows([receipt("y")]))
