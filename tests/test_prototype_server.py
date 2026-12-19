"""Use real HTTP parsing on in-memory streams, without sockets, a model or a bot."""
from io import BytesIO
import json
import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from prototype import serve
from receiptbot.types import Item, Receipt


HOST = "127.0.0.1:8735"


def request(photo=b"", *, method="POST", path="/api/scan", headers=None, extra=""):
    fields = {"Host": HOST, "Origin": "http://" + HOST, "X-Collector": "prototype",
              "Content-Type": "image/png", "Content-Length": str(len(photo))}
    fields.update(headers or {})
    lines = "".join(f"{key}: {value}\r\n" for key, value in fields.items() if value is not None)
    source = f"{method} {path} HTTP/1.1\r\n{lines}{extra}\r\n".encode() + photo
    result = BytesIO()

    class MemoryHandler(serve.Handler):
        def setup(self):
            self.rfile = BytesIO(source)
            self.wfile = result

        def finish(self):
            pass

    MemoryHandler(None, ("127.0.0.1", 1), SimpleNamespace(server_port=8735))
    head, body = result.getvalue().split(b"\r\n\r\n", 1)
    assert b"Cache-Control: no-store" in head
    status = int(head.split()[1])
    return status, json.loads(body) if b"application/json" in head else body.decode()


def image(fmt="PNG", size=(40, 50)):
    photo = BytesIO()
    Image.new("RGB", size, "white").save(photo, fmt)
    return photo.getvalue()


class PrototypeTest(unittest.TestCase):
    def test_only_demo_served_with_same_origin_api(self):
        with patch.object(serve, "INDEX") as index:
            index.read_text.return_value = "connect-src 'none'; const localScanner = false;"
            for path in ("/", "/index.html", "/?demo=1"):
                self.assertEqual(request(method="GET", path=path),
                                 (200, "connect-src 'self'; const localScanner = true;"))
            self.assertEqual(request(method="GET", path="/../config.json")[0], 404)
            self.assertEqual(request(method="GET", path="/", headers={"Host": "other"})[0], 403)

    @patch.object(serve, "scanner")
    def test_scan_only_discloses_receipt_items_and_totals(self, scanner):
        receipt = Receipt([Item("Чай", 12500, 2, 6250, "Сверьте название")], 12000, 12500, "private")
        scanner.return_value.analyze.return_value = (receipt, ["private OCR lines"])
        for mime, fmt in serve.FORMATS.items():
            photo = image(fmt)
            self.assertEqual(request(photo, headers={"Content-Type": mime}), (200, {
                "items": [{"name": "Чай", "amount": 12500, "quantity": 2, "unit_price": 6250,
                           "issue": "Сверьте название"}],
                "total": 12500, "qr_total": 12500, "ocr_total": 12000,
            }))
            scanner.return_value.analyze.assert_called_with(photo)

    @patch.object(serve, "scanner")
    def test_rejects_foreign_or_malformed_requests_before_ocr(self, scanner):
        photo = image()
        for field in ("Origin", "Host", "X-Collector"):
            for value in (None, "other"):
                self.assertEqual(request(photo, headers={field: value})[0], 403)
        self.assertEqual(request(photo, headers={"Origin": "http://localhost:8735"})[0], 403)
        self.assertEqual(request(photo, path="/index.html")[0], 404)
        self.assertEqual(request(photo, headers={"Content-Type": "text/plain"})[0], 415)
        for length in (None, "-1", "abc", str(len(photo) + 1)):
            self.assertEqual(request(photo, headers={"Content-Length": length})[0], 400)
        for extra in ("Content-Length: 1\r\n", "Transfer-Encoding: chunked\r\n"):
            self.assertEqual(request(photo, extra=extra)[0], 400)
        self.assertEqual(request(headers={"Content-Length": serve.LIMIT + 1})[0], 413)
        self.assertEqual(request()[0], 413)
        self.assertEqual(request(b"not an image")[0], 422)
        self.assertEqual(request(image(size=(1, 100)))[0], 422)
        with serve.SCAN_LOCK:
            self.assertEqual(request(photo)[0], 429)
        scanner.assert_not_called()

    def test_missing_models_do_not_trigger_network_access(self):
        serve.scanner.cache_clear()
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"MODEL_DIR": directory}), \
                patch("receiptbot.models.requests.get") as get:
            self.assertEqual(request(image())[0], 503)
            get.assert_not_called()

    @patch.object(serve, "scanner")
    def test_ocr_errors_are_redacted_and_lock_is_released(self, scanner):
        scanner.return_value.analyze.side_effect = ValueError("private")
        code, result = request(image())
        self.assertEqual(code, 422)
        self.assertNotIn("private", result["error"])
        scanner.return_value.analyze.side_effect = None
        scanner.return_value.analyze.return_value = (Receipt([], None), [])
        self.assertEqual(request(image()), (200, {"items": [], "total": None, "ocr_total": None, "qr_total": None}))
