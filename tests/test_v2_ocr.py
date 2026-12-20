from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from receiptbot.fns import (
    FnsClient,
    extract_fiscal_from_text,
    merge_modifiers,
    parse_fns_payload,
)
from receiptbot.ocr import Scanner, enhance_illumination
from receiptbot.parser import parse
from receiptbot.types import Item


def _png_bytes(w=240, h=360) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "PNG")
    return buf.getvalue()


class TestV2OcrAndFns(unittest.TestCase):
    def test_merge_modifiers_attaches_notes(self):
        items = [
            Item("Фланк стейк", 159000),
            Item("-medium", 0),
            Item("Картофель фри", 76000, 2, 38000),
            Item("-перечно-сливочный", 0),
            Item(" -сырный", 0),
            Item("Вода бесплатно", 0),
        ]
        merged = merge_modifiers(items)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[0].name, "Фланк стейк")
        self.assertEqual(merged[0].note, "medium")
        self.assertEqual(merged[1].note, "перечно-сливочный, сырный")
        self.assertEqual(merged[2].name, "Вода бесплатно")

    def test_parse_fns_payload_success(self):
        payload = {
            "code": 1,
            "data": {
                "json": {
                    "retailPlace": "Frank By Basta",
                    "user": 'ООО "ШЕВИ"',
                    "dateTime": "2026-12-04T22:24:00",
                    "totalSum": 294000,
                    "fiscalDriveNumber": "7380440903131059",
                    "fiscalDocumentNumber": 30236,
                    "fiscalSign": 707370092,
                    "items": [
                        {"name": "Фланк стейк", "price": 159000, "quantity": 1, "sum": 159000},
                        {"name": "-medium", "price": 0, "quantity": 1, "sum": 0},
                        {"name": "КАКТУС - ЦИТРУС ", "price": 45000, "quantity": 3, "sum": 135000},
                    ],
                }
            },
        }
        receipt = parse_fns_payload(payload)
        self.assertEqual(receipt.source, "fns")
        self.assertEqual(receipt.title, "Frank By Basta")
        self.assertEqual(receipt.total, 294000)
        self.assertTrue(receipt.matches)
        self.assertEqual(len(receipt.items), 2)
        self.assertEqual(receipt.items[0].note, "medium")
        self.assertEqual(receipt.items[1], Item("КАКТУС - ЦИТРУС", 135000, 3, 45000))

    def test_extract_fiscal_from_printed_text(self):
        lines = [
            "Фланк стейк 1590.00*1 =1590.00",
            "ИТОГ =1590.00",
            "ФН 7380440903131059",
            "ФД 30236",
            "ФП 0707370092",
            "04.12.26 22:24",
        ]
        qr = extract_fiscal_from_text(lines, 159000)
        self.assertEqual(
            qr,
            "t=20261204T2224&s=1590.00&fn=7380440903131059&i=30236&fp=707370092&n=1",
        )

    def test_fns_client_respects_daily_quota(self):
        calls = 0

        def fake_post(url, data, timeout):
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "code": 1,
                    "data": {
                        "json": {
                            "retailPlace": "Кафе",
                            "totalSum": 50000,
                            "items": [{"name": "Кофе", "price": 50000, "quantity": 1, "sum": 50000}],
                        }
                    },
                },
            )

        client = FnsClient("secret-token", daily_limit=1)
        with patch("receiptbot.fns.requests.post", side_effect=fake_post):
            first = client.fetch("t=20261204T2224&s=500.00&fn=7380440903131059&i=1&fp=2&n=1")
            second = client.fetch("t=20261204T2224&s=500.00&fn=7380440903131059&i=2&fp=3&n=1")
        self.assertIsNotNone(first)
        self.assertIsNone(second)
        self.assertEqual(calls, 1)

    def test_parser_reconcile_drops_extra_suspect_line_and_keeps_it_restorable(self):
        lines = [
            "Стол 43.00",
            "Пицца 650.00*1 =650.00",
            "Паста 450.00*1 =450.00",
            "ИТОГ =1100.00",
        ]
        r = parse(lines, reconcile=True)
        self.assertTrue(r.matches)
        self.assertEqual([i.name for i in r.items], ["Пицца", "Паста"])
        self.assertEqual(len(r.dropped), 1)
        self.assertEqual(r.dropped[0].amount, 4300)

    def test_parser_column_geometry_ignores_left_header_numbers(self):
        lines = [
            "Версия 2.50",
            "Борщ 420.00",
            "Хлеб 80.00",
            "Чай 150.00",
            "Кофе 250.00",
            "ИТОГ 900.00",
        ]
        ratios = [0.35, 0.98, 0.97, 0.99, 0.96, 0.98]
        r = parse(lines, row_right_ratios=ratios, reconcile=True)
        self.assertTrue(r.matches)
        self.assertEqual([i.name for i in r.items], ["Борщ", "Хлеб", "Чай", "Кофе"])

    def test_parser_reconcile_tracks_discount(self):
        lines = [
            "Пельмени 350,00",
            "Купон -50,00",
            "Итог 300,00",
        ]
        r = parse(lines, reconcile=True)
        self.assertEqual(r.subtotal, 35000)
        self.assertEqual(r.discount, -5000)
        self.assertEqual(r.subtotal + r.discount, r.effective_total)

    def test_lazy_scanner_uses_fns_without_loading_onnx(self):
        fake_fns = Mock()
        fake_fns.enabled = True
        fake_fns.fetch.return_value = parse_fns_payload({
            "code": 1,
            "data": {
                "json": {
                    "retailPlace": "Кофейня",
                    "totalSum": 30000,
                    "items": [{"name": "Латте", "price": 30000, "quantity": 1, "sum": 30000}],
                }
            },
        })
        scanner = Scanner(lazy=True, fns=fake_fns)
        self.assertIsNone(scanner.engine)

        qr = "t=20261204T2224&s=300.00&fn=7380440903131059&i=1&fp=2&n=1"
        with patch("receiptbot.ocr.extract_fiscal_qr", return_value=(qr, 30000, "abc", 0.0)):
            receipt = scanner.scan_smart(_png_bytes())

        self.assertEqual(receipt.source, "fns")
        self.assertEqual(receipt.title, "Кофейня")
        self.assertIsNone(scanner.engine)  # ONNX never loaded!

    def test_enhance_illumination_preserves_shape(self):
        img = np.full((120, 100, 3), 180, dtype=np.uint8)
        out = enhance_illumination(img)
        self.assertEqual(out.shape, img.shape)
        self.assertEqual(out.dtype, np.uint8)


if __name__ == "__main__":
    unittest.main()
