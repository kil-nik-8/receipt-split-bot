import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bench.report import summarize


class TestReport(unittest.TestCase):
    def test_qr_overrides_wrong_ocr_and_mismatch_kept(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ocr").mkdir()
            (root / "ocr" / "example.json").write_text(json.dumps({"seconds": 2}))
            line = {"name": "Чай", "amount": 10000}
            gold = {"id": "example", "items": [line, line], "total": 20000}
            pred = {**gold, "items": [line, {"name": "Сок", "amount": 10000}],
                    "ocr_total": 30000, "qr_total": 20000, "sum_matches": True}
            for key, doc in (("gold", gold), ("pred", pred)):
                (root / (key + ".jsonl")).write_text(json.dumps(doc))
            out = summarize(root)
            self.assertEqual(out["ocr_total"]["correct"], 0)
            self.assertEqual(out["qr_total"]["correct"], 1)
            self.assertEqual(out["totals"]["correct"], 1)
            self.assertEqual(out["balanced"], {"count": 1, "strict_all_items": 0, "fuzzy_all_items": 0})
            self.assertEqual(out["multi_item"]["receipts"], 1)
            self.assertEqual(out["strict"]["matched"], 1)
            self.assertNotIn("example", json.dumps(out))
