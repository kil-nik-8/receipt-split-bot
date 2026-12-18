from io import BytesIO
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
import numpy as np
from PIL import Image

from receiptbot.ocr import Scanner, fiscal_code, grouped_lines, receipt_indices
from receiptbot.types import Item

CODE = "t=20260105T1834&s=120.50&fn=0000000000000001&i=51&fp=12345&n=1"


def rect(x, y, w=60, h=15, slope=0.1):
    return [(u, v + u * slope) for u, v in
            ((x, y), (x+w, y), (x+w, y+h), (x, y+h))]


class TestOCR(TestCase):
    def test_scanner_threads(self):
        with (
            patch.dict(os.environ),
            patch("receiptbot.ocr.cv2.setNumThreads") as cv_threads,
            patch("receiptbot.ocr.cv2.getNumThreads", return_value=1) as cv_count,
            patch("receiptbot.ocr.weights", return_value={"det": "det", "rec": "rec"}),
            patch("rapidocr.RapidOCR") as engine,
        ):
            os.environ.pop("OCR_THREADS", None)
            Scanner()
            cv_threads.assert_not_called()
            params = engine.call_args.kwargs["params"]
            self.assertEqual(params["EngineConfig.onnxruntime.intra_op_num_threads"], 3)

            os.environ["OCR_THREADS"] = "1"
            Scanner()
            cv_threads.assert_called_once_with(1)
            params = engine.call_args.kwargs["params"]
            self.assertEqual(params["EngineConfig.onnxruntime.intra_op_num_threads"], 1)
            self.assertEqual(params["EngineConfig.onnxruntime.inter_op_num_threads"], 1)
            self.assertFalse(params["EngineConfig.onnxruntime.enable_cpu_mem_arena"])

            cv_count.return_value = 12
            Scanner()
            cv_threads.assert_called_with(0)

            for value in ("0", "-1", "invalid"):
                os.environ["OCR_THREADS"] = value
                with self.assertRaisesRegex(ValueError, "OCR_THREADS"):
                    Scanner()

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

    def test_cropped_slip_before_main_receipt(self):
        boxes = [rect(0, 5), rect(0, 80), rect(9, 100),
                 rect(101, 10), rect(99, 35), rect(100, 65), rect(102, 95), rect(330, 95)]
        texts = ["НДС", "Стол 2", "40.00", "Вода", "Чай", "Сок", "ИТОГ", "=300.00"]
        self.assertEqual(receipt_indices(boxes, texts, 450), [3, 4, 5, 6, 7])
        # A long label crossing the apparent margin could be part of a single receipt.
        boxes[1] = rect(0, 80, 175)
        self.assertEqual(receipt_indices(boxes, texts, 450), list(range(len(texts))))

    def test_ambiguous_margins_preserve_all_text(self):
        boxes = [rect(0, 0), rect(0, 20)] + [rect(120, i * 20) for i in range(4)]
        for texts in (["Вода", "Чай", "15.00", "25.00", "Сумма", "=40.00"],
                      ["Вода", "Чай", "15.00", "25.00", "ИТОГ", "ИТОГО"]):
            self.assertEqual(receipt_indices(boxes, texts, 400), list(range(6)))

    def test_scan_bytes_local(self):
        # Exercise decoding + grouping + QR + parser, no model download.
        scanner = Scanner.__new__(Scanner)
        scanner.engine = Mock(return_value=SimpleNamespace(
            boxes=[rect(0, 0), rect(50, 0)], txts=["Чай", "120.50"], scores=None))
        buffer = BytesIO()
        Image.new("RGB", (200, 300), "white").save(buffer, "PNG")
        with patch("receiptbot.ocr.zxingcpp.read_barcodes",
                   return_value=[SimpleNamespace(text=CODE, rotation=-90)]):
            result = scanner.scan(buffer.getvalue())
        self.assertTrue(result.matches)
        self.assertEqual(result.items, [Item("Чай", 12050)])
        self.assertAlmostEqual(scanner.engine.call_args[0][0].shape[0], 200, delta=1)

    def test_retry_requires_agreement_and_preserves_totals(self):
        readings = iter([["САЛАТ", "СОКИ", "0.00*4"], ["САЛАТ", "СОУСЫ", "0.00*4"]])

        class Recognize:
            rec_image_shape = [3, 48, 192]

            def __call__(self, request):
                assert len(request.img) == 3
                return SimpleNamespace(txts=next(readings), scores=[0.99] * 3)

        scanner = Scanner.__new__(Scanner)
        scanner.engine = SimpleNamespace(text_rec=Recognize())
        texts = ["САЛАГ", "100.00*2", "=200.00", "СОУСА", "4*000", "=0.00", "ИТОГО", "=200.00"]
        boxes = np.array([rect(8, 8, slope=0) for _ in texts], dtype=np.float32)
        scanner._refine(np.ones((80, 90, 3), dtype=np.uint8), boxes, texts, [0.8] * len(texts),
                        [[0, 1, 2], [3, 4, 5], [6, 7]])
        self.assertEqual(texts, ["САЛАТ", "100.00*2", "=200.00", "СОУСА", "0.00*4", "=0.00",
                                 "ИТОГО", "=200.00"])
        self.assertEqual(scanner.engine.text_rec.rec_image_shape, [3, 48, 192])

    def test_bad_image(self):
        with self.assertRaises((ValueError, OSError)):
            Scanner.__new__(Scanner).read(b"not an image")
