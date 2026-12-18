"""Local PaddleOCR inference via RapidOCR + ONNX Runtime. No remote OCR."""
from copy import copy
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from itertools import chain
from statistics import median
from urllib.parse import parse_qs
import logging
import os
import re

import cv2
import zxingcpp
import numpy as np
from PIL import Image, ImageOps

from .columns import reread
from .models import weights
from .parser import parse
from .qr import retry_codes
from .types import Receipt

TEXT_STRETCH = 1.35


def straighten_paper(image):
    """Crop only an isolated, fully visible receipt. Keep ambiguous scenes intact."""
    h, w = image.shape[:2]
    scale = min(1., 800 / max(h, w))
    small = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    white = cv2.inRange(cv2.cvtColor(small, cv2.COLOR_BGR2HSV), (0, 0, 125), (180, 65, 255))
    mask = cv2.morphologyEx(white, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    large = [c for c in contours if cv2.contourArea(c) > .09 * mask.size]
    if len(large) != 1:
        return image
    c = large[0]
    x, y, cw, ch = cv2.boundingRect(c)
    if min(x, y, mask.shape[1] - x - cw, mask.shape[0] - y - ch) < 3:
        return image
    corners = cv2.approxPolyDP(c, cv2.arcLength(c, True) * .015, True)
    if len(corners) != 4 or not cv2.isContourConvex(corners):
        return image
    area = cv2.contourArea(c)
    if not .14 < area / mask.size < .85 or abs(cv2.contourArea(corners) - area) > .06 * area:
        return image
    points = corners.reshape(4, 2).astype(np.float32) / scale
    top, bottom = np.split(points[points[:, 1].argsort()], 2)
    tl, tr = top[top[:, 0].argsort()]
    bl, br = bottom[bottom[:, 0].argsort()]
    widths = np.linalg.norm([tr - tl, br - bl], axis=1)
    heights = np.linalg.norm([bl - tl, br - tr], axis=1)
    width, height = round(max(widths)), round(max(heights))
    if (width < 90 or not 1.2 * width <= height <= min(6 * width, 2400)
            or min(widths) < width * .65 or min(heights) < height * .65):
        return image
    # Keep a narrow margin so thermal print flush with an edge is not clipped.
    dest = np.float32([[0, 0], [width, 0], [width, height], [0, height]]) + 8
    matrix = cv2.getPerspectiveTransform(np.float32([tl, tr, br, bl]), dest)
    return cv2.warpPerspective(image, matrix, (width + 16, height + 16),
                               flags=cv2.INTER_CUBIC, borderValue=(255,) * 3)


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


def receipt_indices(boxes, texts, width):
    """Ignore a clipped left slip only when a clear gutter separates the receipts."""
    indices = list(range(len(texts)))
    anchors = [i for i, t in enumerate(texts) if re.fullmatch(r"ИТОГО?[:.]?", t.strip(), re.I)]
    if len(anchors) != 1:
        return indices
    bounds = [(min(p[0] for p in box), max(p[0] for p in box)) for box in boxes]
    h = median(max(1, box[3][1] - box[0][1]) for box in boxes)
    left = bounds[anchors[0]][0]
    if not 0.05 * width < left < 0.45 * width:
        return indices
    aligned = sum(abs(x - left) < h for x, _ in bounds)
    clipped = sum(x < h and right < left - h for x, right in bounds)
    if aligned < 4 or clipped < 2 or any(x < left - h < right for x, right in bounds):
        return indices
    return [i for i in indices if bounds[i][1] >= left - h]


def row_indices(boxes) -> list[list[int]]:
    """Group fragments after compensating for camera tilt."""
    fragments, slopes = [], []
    for i, box in enumerate(boxes):
        (x0, y0), (x1, y1), (x2, y2), (x3, y3) = box
        h = max(1, (y2 + y3 - y0 - y1) / 2)
        if x1 - x0 > h * 3:
            slopes.append((y1 - y0 + y2 - y3) / (2 * (x1 - x0)))
        fragments.append(((x0 + x1 + x2 + x3) / 4, (y0 + y1 + y2 + y3) / 4, h, i))
    tilt = median(slopes) if slopes else 0
    rows = []
    for y, x, height, idx in sorted((y - tilt * x, x, h, i) for x, y, h, i in fragments):
        if not rows or y - median(z[1] for z in rows[-1]) > 0.51 * min(
                height, median(z[2] for z in rows[-1])):
            rows.append([])
        rows[-1].append((x, y, height, idx))
    return [[z[-1] for z in sorted(row)] for row in rows]


def grouped_lines(boxes, texts) -> list[str]:
    return [" ".join(texts[i] for i in row) for row in row_indices(boxes)]


def retry_crops(crop, numeric):
    """Two complementary views of a single fragment on thermal paper."""
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)[1]
    first = cv2.normalize(gray, None, 0, 255, cv2.NORM_MINMAX) if numeric else binary
    return [cv2.resize(cv2.cvtColor(view, cv2.COLOR_GRAY2BGR), None, fx=scale, fy=1,
                       interpolation=cv2.INTER_CUBIC)
            for view, scale in ((first, 0.9 if numeric else 1.5), (binary, 1.8))]


class Scanner:
    def __init__(self):
        import onnxruntime as rt
        from rapidocr import RapidOCR

        rt.disable_telemetry_events()
        rt.set_default_logger_severity(3)
        threads = 3
        if (configured := os.getenv("OCR_THREADS")) is not None:
            if not re.fullmatch(r"[1-9][0-9]*", configured):
                raise ValueError("OCR_THREADS должен быть положительным целым числом")
            threads = min(int(configured), os.cpu_count() or 1)
            cv2.setNumThreads(threads)
            # The macOS GCD backend ignores positive limits. Zero disables its pool.
            if threads == 1 and cv2.getNumThreads() != 1:
                cv2.setNumThreads(0)
        files = weights()
        self.engine = RapidOCR(params={
            "Global.log_level": "error",
            "Global.use_cls": False, "Global.text_score": 0.37,
            "Det.model_path": files["det"], "Det.limit_type": "max",
            "Det.limit_side_len": 1440, "Det.unclip_ratio": 1.52, "Det.use_dilation": False,
            "Det.box_thresh": 0.37,
            "Det.mean": [0.485, 0.456, 0.406], "Det.std": [0.229, 0.224, 0.225],
            "Rec.model_path": files["rec"], "Rec.rec_img_shape": [3, 48, 192],
            "EngineConfig.onnxruntime.intra_op_num_threads": threads,
            "EngineConfig.onnxruntime.inter_op_num_threads": 1,
            "EngineConfig.onnxruntime.enable_cpu_mem_arena": False,
        })

    def _refine(self, image, boxes, texts, scores, rows):
        """Recheck ambiguous condensed type without replacing line totals."""
        from rapidocr.main import get_rotate_crop_image
        from rapidocr.ch_ppocr_rec.typings import TextRecInput

        candidates = []
        for row in rows:
            if not any("=" in texts[i] for i in row) or any(
                    re.fullmatch(r"ИТОГО?[:.]?", texts[i].strip(), re.I) for i in row):
                continue
            free = re.search(r"=\s*0[.,]00$", texts[row[-1]])
            for i in row:
                # Only retry a garbled multiplier before a separately printed zero.
                label = scores[i] < 0.99 and re.fullmatch(r"[А-ЯЁ][А-ЯЁ -]{4,36}", texts[i])
                multiplier = (free and i != row[-1] and scores[i] < 0.95
                              and re.fullmatch(r"\d[\d*хx×., ]{2,14}0", texts[i])
                              and not re.fullmatch(r"\d+[.,]\d{2}", texts[i]))
                if label or multiplier:
                    candidates.append(i)
        if not candidates:
            return
        # Reuse the ONNX session. Fixed minimum padding makes small crops less
        # sensitive to the width of other words in the batch.
        recognize = copy(self.engine.text_rec)
        recognize.rec_image_shape = [3, 48, 640]
        crops = []
        for i in candidates[:24]:
            crop = get_rotate_crop_image(image, boxes[i].copy())
            crops.append(retry_crops(crop, texts[i][0].isdigit()))
        first, second = [recognize(TextRecInput(list(batch))) for batch in zip(*crops)]
        for i, a, b, sa, sb in zip(candidates, first.txts, second.txts, first.scores, second.scores):
            if a != b or min(sa, sb) < 0.90 or max(sa, sb) < 0.95:
                continue
            old = texts[i]
            if old[0].isdigit():
                if re.fullmatch(r"0[.,]00\s*[*хx×]\s*[1-9]\d{0,3}", a):
                    texts[i] = a
            elif (min(sa, sb) >= 0.95 and len(old) == len(a) and re.fullmatch(r"[А-ЯЁ -]+", a)
                  and sum(x != y for x, y in zip(old, a)) == 1):
                texts[i] = a

    def _read(self, data: bytes):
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
        codes = zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode, return_errors=True)
        valid = (code for code in codes if getattr(code, "valid", True))
        for barcode in chain(valid, retry_codes(gray, codes)):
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
        del img, gray, codes
        bgr = straighten_paper(bgr)
        # Compensate for condensed type on thermal paper before detection.
        wide = cv2.resize(bgr, None, fx=TEXT_STRETCH, fy=1, interpolation=cv2.INTER_CUBIC)
        result = self.engine(wide)
        if not result.txts:
            return [], qr, key, set()
        indices = receipt_indices(result.boxes, result.txts, wide.shape[1])
        boxes = [result.boxes[i] for i in indices]
        texts = [result.txts[i] for i in indices]
        rows = row_indices(boxes)
        scores = [result.scores[i] for i in indices] if result.scores is not None else []
        if scores:
            self._refine(wide, boxes, texts, scores, rows)
        lines = [" ".join(texts[i] for i in row) for row in rows]
        uncertain = set()
        if scores:
            # Use original pixels for small print, not an already interpolated crop.
            original = np.array(boxes, dtype=np.float32)
            original[:, :, 0] /= TEXT_STRETCH
            del wide, result
            try:
                lines, uncertain = reread(bgr, original, texts, scores, rows, lines, self.engine.text_rec, qr)
            except Exception as exc:
                # Optional inference must not discard the first pass or log receipt data.
                logging.warning("Column retry failed (%s)", type(exc).__name__)
        return lines, qr, key, uncertain

    def read(self, data: bytes) -> tuple[list[str], int | None, str | None]:
        return self._read(data)[:3]

    def analyze(self, data: bytes) -> tuple[Receipt, list[str]]:
        lines, qr, key, uncertain = self._read(data)
        receipt = parse(lines, qr, key)
        if uncertain:
            items = [replace(item, issue="Сверьте название")
                     if not item.issue and item.name in uncertain else item for item in receipt.items]
            receipt = replace(receipt, items=items)
        return receipt, lines

    def scan(self, data: bytes) -> Receipt:
        return self.analyze(data)[0]
