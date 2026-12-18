from io import BytesIO
from unittest import TestCase
from unittest.mock import patch
from PIL import Image

from receiptbot.ocr import Scanner, fiscal_code, grouped_lines
from receiptbot.types import Item

CODE = "t=20260105T1834&s=120.50&fn=0000000000000001&i=51&fp=12345&n=1"


def rect(x, y, w=60, h=15, slope=0.1):
    return [(u, v + u * slope) for u, v in
            ((x, y), (x+w, y), (x+w, y+h), (x, y+h))]


class TestOCR(TestCase):
    def test_qr(self):
        total, code = fiscal_code(CODE)
        self.assertEqual(total, 12050)
        self.assertEqual(len(code), 64)
        self.assertEqual(fiscal_code("&".join(reversed(CODE.split("&")))), (total, code))
        for invalid in ("https://example.org", CODE + "&s=500", CODE[:-1] + "2",
                        CODE.replace("120.50", "-10.00"), CODE.replace("120.50", "1.222")):
            self.assertEqual(fiscal_code(invalid), (None, None))

    def test_rows(self):
        self.assertEqual(grouped_lines(
            [rect(290, 10), rect(20, 33), rect(15, 11), rect(280, 34)],
            ["50,20", "Чай", "Хлеб", "70,30"]), ["Хлеб 50,20", "Чай 70,30"])

    def test_scan_bytes_local(self):
        # Exercise decoding + grouping + QR + parser, no model download.
        from types import SimpleNamespace
        from unittest.mock import Mock
        scanner = Scanner.__new__(Scanner)
        scanner.engine = Mock(return_value=SimpleNamespace(
            boxes=[rect(0, 0), rect(50, 0)], txts=["Чай", "120.50"]))
        buffer = BytesIO()
        Image.new("RGB", (200, 300), "white").save(buffer, "PNG")
        with patch("receiptbot.ocr.zxingcpp.read_barcodes",
                   return_value=[SimpleNamespace(text=CODE, rotation=-90)]):
            result = scanner.scan(buffer.getvalue())
        self.assertTrue(result.matches)
        self.assertEqual(result.items, [Item("Чай", 12050)])
        self.assertAlmostEqual(scanner.engine.call_args[0][0].shape[0], 200, delta=1)

    def test_bad_image(self):
        with self.assertRaises((ValueError, OSError)):
            Scanner.__new__(Scanner).read(b"not an image")
