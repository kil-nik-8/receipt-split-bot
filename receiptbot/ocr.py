"""Local PaddleOCR inference via RapidOCR + ONNX Runtime. No remote OCR."""
from hashlib import sha256
from io import BytesIO
from statistics import median
from urllib.parse import parse_qs
import re

import cv2
import zxingcpp
import numpy as np
from PIL import Image, ImageOps

from .models import weights
from .types import Receipt


def fiscal_code(text: str) -> tuple[int | None, str | None]:
    """Accept only Russian fiscal purchase codes, never open links in QR."""
    if len(text) > 512:
        return None, None
    fields = parse_qs(text)
    if any(len(fields.get(key, [])) != 1 for key in ("fn", "i", "fp", "n", "s", "t")):
        return None, None
    fn, i, fp, n, s, t = (fields[k][0] for k in ("fn", "i", "fp", "n", "s", "t"))
    if (n != "1" or not re.fullmatch(r"[0-9]{8}T[0-9]{4,6}", t)
            or not re.fullmatch(r"[0-9]{16}", fn)
            or not all(re.fullmatch(r"[0-9]{1,10}", v) for v in (i, fp))
            or not re.fullmatch(r"[0-9]{1,8}(\.[0-9]{1,2})?", s)):
        return None, None
    rub, _, kop = s.partition(".")
    return int(rub) * 100 + int(kop.ljust(2, "0")), sha256(f"{fn}/{i}/{fp}".encode()).hexdigest()


def grouped_lines(boxes, texts) -> list[str]:
    """Group fragments after compensating for camera tilt."""
    fragments, slopes = [], []
    for box, text in zip(boxes, texts):
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = box
        h = max(1, (y2 + y3 - y0 - y1) / 2)
        if x1 - x0 > h * 3:
            slopes.append((y1 - y0 + y2 - y3) / (2 * (x1 - x0)))
        fragments.append(((x0 + x1 + x2 + x3) / 4, (y0 + y1 + y2 + y3) / 4, h, text))
    tilt = median(slopes) if slopes else 0
    rows = []
    for y, x, height, text in sorted((y - tilt * x, x, h, t) for x, y, h, t in fragments):
        if not rows or y - median(z[1] for z in rows[-1]) > 0.51 * min(
                height, median(z[2] for z in rows[-1])):
            rows.append([])
        rows[-1].append((x, y, height, text))
    return [" ".join(z[-1] for z in sorted(row)) for row in rows]


class Scanner:
    def __init__(self):
        import onnxruntime as rt
        from rapidocr import RapidOCR

        rt.disable_telemetry_events()
        rt.set_default_logger_severity(3)
        files = weights()
        self.engine = RapidOCR(params={
            "Global.log_level": "error",
            "Global.use_cls": False, "Global.text_score": 0.37,
            "Det.model_path": files["det"], "Det.limit_type": "max",
            "Det.limit_side_len": 1440, "Det.unclip_ratio": 1.52, "Det.use_dilation": False,
            "Det.box_thresh": 0.37,
            "Det.mean": [0.485, 0.456, 0.406], "Det.std": [0.229, 0.224, 0.225],
            "Rec.model_path": files["rec"], "Rec.rec_img_shape": [3, 48, 192],
            "EngineConfig.onnxruntime.intra_op_num_threads": 3,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        })

    def read(self, data: bytes) -> tuple[list[str], int | None, str | None]:
        if len(data) > 15_000_000:
            raise ValueError("Размер фото превышает 15 МБ")
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as img:
            if img.width * img.height > 28_000_000 or min(img.size) < 30:
                raise ValueError("Неподходящий размер изображения")
            img = ImageOps.exif_transpose(img)
            img.thumbnail((2200, 2200))
            bgr = cv2.cvtColor(np.array(img.convert("RGB")), cv2.COLOR_RGB2BGR)
        qr, key = None, None
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        for barcode in zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode):
            qr, key = fiscal_code(barcode.text)
            if key:
                # The corners of the fiscal code indicate how the paper is rotated.
                angle = barcode.rotation
                if abs(angle) >= 5:
                    h, w = gray.shape
                    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
                    nw, nh = np.ceil(abs(m[:, :2]) @ [w, h]).astype(int)
                    m[:, 2] += [(nw - w) / 2, (nh - h) / 2]
                    bgr = cv2.warpAffine(bgr, m, (int(nw), int(nh)), borderValue=(255,)*3)
                break
        # Compensate for condensed type on thermal paper before detection.
        wide = cv2.resize(bgr, None, fx=1.35, fy=1, interpolation=cv2.INTER_CUBIC)
        result = self.engine(wide)
        lines = grouped_lines(result.boxes, result.txts) if result.txts else []
        return lines, qr, key

    def scan(self, data: bytes) -> Receipt:
        from .parser import parse
        return parse(*self.read(data))
