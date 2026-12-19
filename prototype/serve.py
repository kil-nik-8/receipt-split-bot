"""Loopback-only Collector demo. Run from the repository with python -m prototype.serve."""
import argparse
from dataclasses import asdict
from functools import cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import threading

from PIL import Image


INDEX = Path(__file__).with_name("index.html")
LIMIT = 10 * 1024 * 1024
FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}
SCAN_LOCK = threading.Lock()


@cache
def scanner():
    from receiptbot.models import WEIGHTS, checksum
    from receiptbot.ocr import Scanner

    # Scanner normally downloads missing weights. Keep the demo offline.
    directory = Path(os.getenv("MODEL_DIR", "models"))
    for key, (_, _, digest) in WEIGHTS.items():
        if checksum(directory / f"{key}.onnx") != digest:
            raise ValueError("Invalid local model")
    return Scanner()


def scan(data, image_format):
    try:
        with Image.open(BytesIO(data), formats=[image_format]) as image:
            if image.width * image.height > 28_000_000 or min(image.size) < 30:
                return 422, {"error": "Выберите фото от 30 пикселей по каждой стороне и до 28 Мп."}
            image.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return 422, {"error": "Не удалось открыть фото. Выберите другой JPEG, PNG или WebP."}
    try:
        engine = scanner()
    except Exception:
        return 503, {"error": "Распознавание недоступно. Проверьте установку моделей PaddleOCR."}
    try:
        receipt, _ = engine.analyze(data)
    except Exception:
        return 422, {"error": "Не удалось прочитать чек. Попробуйте другое фото или ручной ввод."}
    return 200, {
        "items": [asdict(item) for item in receipt.items],
        "total": receipt.effective_total,
        "qr_total": receipt.qr_total,
        "ocr_total": receipt.total,
    }


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def log_message(self, *args):
        # Do not log request targets, filenames or OCR output.
        pass

    def reply(self, status, payload):
        if isinstance(payload, dict):
            mime = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode()
        else:
            mime = "text/html"
            body = payload.encode()
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def local_host(self):
        port = self.server.server_port
        suffix = "" if port == 80 else f":{port}"
        return self.headers.get_all("Host") in ([f"127.0.0.1{suffix}"], [f"localhost{suffix}"])

    def do_GET(self):
        if not self.local_host():
            return self.reply(403, {"error": "Откройте локальный адрес прототипа."})
        if self.path.partition("?")[0] not in ("/", "/index.html"):
            return self.reply(404, {"error": "Страница не найдена."})
        html = INDEX.read_text(encoding="utf-8")
        html = html.replace("const localScanner = false;", "const localScanner = true;")
        self.reply(200, html.replace("connect-src 'none'", "connect-src 'self'"))

    def do_POST(self):
        if (not self.local_host()
                or self.headers.get_all("Origin") != ["http://" + self.headers["Host"]]
                or self.headers.get_all("X-Collector") != ["prototype"]):
            return self.reply(403, {"error": "Откройте локальный адрес прототипа."})
        if self.path != "/api/scan":
            return self.reply(404, {"error": "Страница не найдена."})
        fmt = FORMATS.get(self.headers.get_content_type())
        if not fmt:
            return self.reply(415, {"error": "Поддерживаются только JPEG, PNG и WebP."})
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not lengths[0].isdecimal() or len(lengths[0]) > 10):
            return self.reply(400, {"error": "Не удалось определить размер фотографии."})
        size = int(lengths[0])
        if not 0 < size <= LIMIT:
            return self.reply(413, {"error": "Выберите непустую фотографию до 10 МБ."})
        if not SCAN_LOCK.acquire(blocking=False):
            return self.reply(429, {"error": "Другой чек ещё распознаётся. Попробуйте чуть позже."})
        try:
            data = self.rfile.read(size)
            if len(data) != size:
                return self.reply(400, {"error": "Фото загрузилось не полностью."})
            status, payload = scan(data, fmt)
        finally:
            SCAN_LOCK.release()
        self.reply(status, payload)


def main():
    parser = argparse.ArgumentParser(description="Локальный прототип Collector с распознаванием чеков")
    parser.add_argument("--port", type=int, default=8735)
    parser.add_argument("--open", action="store_true", help="Открыть демо в браузере")
    args = parser.parse_args()
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        url = f"http://127.0.0.1:{server.server_port}/"
        print(f"Collector · {url}", flush=True)
        if args.open:
            import webbrowser
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
