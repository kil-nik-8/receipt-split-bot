"""Small synthetic fixtures. No network, receipt photos or model files."""
from io import BytesIO
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image

from receiptbot.columns import _label, _label_crop, reread
from receiptbot.ocr import Scanner, straighten_paper
from receiptbot.parser import parse
from receiptbot.types import Item


def box(x, y, w=45, h=16):
    return [[x, y], [x+w, y], [x+w, y+h], [x, y+h]]


def retry(fragments, answers, *, total="300.00", qr=None, score=.98):
    texts = fragments + ["ИТОГ", "=" + total]
    boxes = np.float32([box(5, 15), box(95, 15), box(160, 15), box(5, 50), box(160, 50)])
    lines = [" ".join(fragments), "ИТОГ =" + total]
    reader = Mock(return_value=SimpleNamespace(txts=answers, scores=[score] * len(answers)))
    new, _ = reread(np.full((80, 220, 3), 255, np.uint8), boxes, texts, [.97] * 5,
                    [[0, 1, 2], [3, 4]], lines, reader, qr)
    return parse(new, qr)


class TestColumnRetry(TestCase):
    def test_isolated_paper_is_rectified_but_ambiguous_frames_are_untouched(self):
        image = np.zeros((500, 400, 3), np.uint8)
        cv2.fillConvexPoly(image, np.int32([[152, 20], [321, 54], [277, 470], [80, 459]]), (225,) * 3)
        crop = straighten_paper(image)
        self.assertLess(crop.shape[1], 230)
        self.assertGreater(crop[12:-12, 12:-12].mean(), 220)
        doubled = np.hstack([image, image])
        self.assertIs(straighten_paper(doubled), doubled)
        clipped = image[100:]
        self.assertIs(straighten_paper(clipped), clipped)

    def test_label_band_removes_adjacent_print_and_skew(self):
        img = np.full((100, 220, 3), 255, np.uint8)
        for y in (30, 45, 60):
            for x in range(12, 95, 5):
                dy = round((x-50) * .05)
                img[y+dy:y+dy+8, x:x+3] = 0
        crop = _label_crop(img, np.float32(box(125, 41)), 212, [(50, 10)])
        self.assertIsNotNone(crop)
        self.assertTrue(70 < crop.shape[1] < 110)
        self.assertLess(crop.shape[0], 16)
        self.assertGreater(((crop[:, :, 0] < 128).sum(axis=1) > 40).sum(), 5)
        self.assertIsNone(_label_crop(img, np.float32(box(0, 0)), 212, []))

    def test_independent_prices_recover_dropped_decimal_and_allow_portions(self):
        r = retry(["Сок", "100.00*3", "30000"], ["шт. =300.00", "=300,00"])
        self.assertTrue(r.matches)
        self.assertEqual(r.items, [Item("Сок", 30000, 3, 10000)])
        self.assertEqual(r.skipped, ())
        weighted = retry(["Сыр", "750.00*0.400", "30000"], ["кг =300,00", "=300.00"])
        self.assertEqual(weighted.items, [Item("Сыр", 30000)])

    def test_never_force_a_match_or_overwrite_a_printed_price(self):
        line = ["Сок", "100.00*3", "30000"]
        good = ["=300.00", "=300.00"]
        self.assertEqual(retry(line, good, score=.60).subtotal, 0)
        self.assertEqual(retry(line, good, qr=28000).subtotal, 0)
        self.assertEqual(retry(line, ["=300.00", "=30.00"]).subtotal, 0)
        self.assertEqual(retry(line, ["=90.00"] * 2, total="90.00").subtotal, 0)
        self.assertEqual(retry(["Сок", "100.00*3", "=280.00"], good).subtotal, 28000)
        self.assertEqual(retry(["Сок", "100.00*3", "-300.00"], good).subtotal, 0)

    def test_recovered_label_needs_agreement_and_must_not_be_metadata(self):
        for labels in (["НДС не облагается"] * 2, ["Кассовый чек"] * 2,
                       ["Чай чёрный", "Компот"], ["Карта банка"] * 2, ["ИНН 12345678"] * 2):
            self.assertIsNone(_label(labels, [.99, .99], "", 0))
        self.assertEqual(_label(["Равиоли"] * 2, [.89, .91], "", 0), "Равиоли")

    def test_multiline_name_has_priority_over_neighbouring_ink(self):
        texts = ["Суп с лапшой", "150.00*2", "=300.00"]
        rows = [[0], [1, 2]]
        boxes = np.float32([box(5, 10), box(95, 33), box(160, 33)])
        with patch("receiptbot.columns._label_crop") as find:
            lines, _ = reread(np.zeros((75, 220, 3), np.uint8), boxes, texts, [.99] * 3,
                              rows, [texts[0], " ".join(texts[1:])], Mock(), 30000)
        find.assert_not_called()
        self.assertEqual(parse(lines).items, [Item("Суп с лапшой", 30000, 2, 15000)])

    def test_second_pass_failure_preserves_first_pass_and_logs_no_text(self):
        scanner = Scanner.__new__(Scanner)
        scanner.engine = Mock(return_value=SimpleNamespace(
            boxes=np.float32([box(0, 0), box(60, 0)]), txts=["Чай", "120.50"], scores=[.99, .99]))
        buffer = BytesIO()
        Image.new("RGB", (200, 300), "white").save(buffer, "PNG")
        with (patch("receiptbot.ocr.reread", side_effect=RuntimeError("secret")),
              self.assertLogs(level="WARNING") as status):
            r = scanner.scan(buffer.getvalue())
        self.assertNotIn("secret", str(status.output))
        self.assertEqual(r.items, [Item("Чай", 12050)])
