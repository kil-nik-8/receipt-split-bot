from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import cv2
import numpy as np
import zxingcpp

from receiptbot.qr import retry_codes


QR = zxingcpp.BarcodeFormat.QRCode


class TestQRRetry(TestCase):
    def setUp(self):
        self.payload = "TEST-RECEIPT-012345" * 4
        code = zxingcpp.create_barcode(self.payload, QR)
        self.gray = np.asarray(zxingcpp.write_barcode_to_image(code, scale=3))

    def test_curved_paper_and_orientation(self):
        # Distort only the interior, preserving the finder patterns.
        height, width = self.gray.shape
        y, x = np.indices(self.gray.shape, np.float32)

        def taper(axis, size):
            return np.sin(np.clip((axis - 12) / (size - 24), 0, 1) * np.pi) ** 2

        bend = 2 * taper(x, width) * taper(y, height)
        warped = cv2.remap(self.gray, x + np.sin(y / width * 2 * np.pi) * bend,
                           y + np.cos(x / width * 2 * np.pi) * bend, cv2.INTER_CUBIC)
        for turns in range(4):
            with self.subTest(turns=turns):
                image = np.ascontiguousarray(np.rot90(warped, turns))
                failed, = zxingcpp.read_barcodes(image, formats=QR, return_errors=True)
                self.assertFalse(failed.valid)
                restored, = retry_codes(image, [failed])
                self.assertTrue(restored.valid)
                self.assertEqual(restored.text, self.payload)
                self.assertEqual(round(restored.rotation / 90) % 4, -turns % 4)

    def test_no_retry_for_good_codes_or_unsuitable_geometry(self):
        good, = zxingcpp.read_barcodes(self.gray, formats=QR)
        invalid = SimpleNamespace(valid=False, format=QR, rotation=0,
                                  position=good.position, extra={"Version": "bad"})
        tiny = SimpleNamespace(valid=False, format=QR, rotation=0,
                               position=zxingcpp.create_barcode("A", QR).position, extra={"Version": "1"})
        with patch("receiptbot.qr.zxingcpp.read_barcodes") as read:
            self.assertEqual(list(retry_codes(self.gray, [good, invalid, tiny])), [])
            read.assert_not_called()

    def test_bound_attempts_and_ignore_unrecoverable_codes(self):
        good, = zxingcpp.read_barcodes(self.gray, formats=QR)
        failed = SimpleNamespace(valid=False, format=QR, rotation=0,
                                 position=good.position, extra=good.extra)
        with patch("receiptbot.qr.zxingcpp.read_barcodes", return_value=[failed]) as read:
            self.assertEqual(list(retry_codes(self.gray, [failed] * 100)), [])
            self.assertGreater(read.call_count, 0)
            self.assertLessEqual(read.call_count, 24)

    def test_fallback_does_not_break_the_scan_if_the_decoder_errors(self):
        good, = zxingcpp.read_barcodes(self.gray, formats=QR)
        failed = SimpleNamespace(valid=False, format=QR, rotation=0,
                                 position=good.position, extra=good.extra)
        with patch("receiptbot.qr.zxingcpp.read_barcodes", side_effect=RuntimeError):
            self.assertEqual(list(retry_codes(self.gray, [failed])), [])
