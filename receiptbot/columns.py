"""Re-read separate columns on condensed receipts using the existing OCR session."""
from copy import copy
from difflib import SequenceMatcher
from statistics import median
import re

import cv2
import numpy as np

from .parser import META, SERVICE, VAT_NOTE, as_item, kopecks, parse, totals

# The price and quantity must be independently visible in a single box.
_PRODUCT = re.compile(r"(\d{1,7}[.,]\d{2})\s*[*xх×]\s*(\d{1,4}(?:[.,]\d{1,3})?)", re.I)
_DAMAGED = re.compile(r"(?:(?:шт|кг|л)\.?)?\s*=?\s*\d{2,9}", re.I)
_CHARGE = re.compile(r"(?:(?:шт|кг|л)\.?)?\s*=\s*(\d{1,7}[.,]\d{2})", re.I)
_NAME = re.compile(r"[а-яёa-z][а-яёa-z .,'«»()–—-]{3,99}", re.I)


def _line_band(mask, center, height):
    """Find the local skew that best separates adjacent rows of ink."""
    ny, nx = mask.shape
    yy, xx = np.indices(mask.shape, dtype=np.float32)
    offsets = xx - nx / 2
    trim = round(ny * .16)

    def projection(slope):
        profile = cv2.remap(mask, xx, yy + slope * offsets, cv2.INTER_LINEAR).sum(axis=1)
        return profile[trim:-trim].std(), slope, profile

    _, slope, profile = max(projection(z) for z in np.linspace(-.08, .08, 17, dtype=np.float32))
    bands = np.flatnonzero(np.diff(np.r_[False, profile > profile.max() * .32, False]))
    candidates = []
    for start, end in bands.reshape(-1, 2):
        mid = (start + end) / 2
        offset = (mid - center) / height
        # Long names print immediately above the price, followed by a VAT row.
        if -1.2 < offset < .30 and .24 * height <= end - start <= .86 * height:
            weight = profile[start:end].mean() / (1 + abs(offset))
            candidates.append((weight, mid, end - start, offset))
    if candidates:
        _, mid, thickness, offset = max(candidates)
        return slope, mid, thickness, offset < -.42


def _label_crop(image, price, right, margins):
    """Crop the paper at this row, compensating for perspective and local folds."""
    x = int(price[:, 0].min())
    y = float(price[:, 1].mean())
    height = float(np.ptp(price[:, 1]))
    nearby = [left for center, left in margins
              if abs(center - y) < 4 * height and left < x - 3 * height]
    if not nearby or not 6 <= height <= 90:
        return
    left = max(0, round(round(median(nearby)) - height * .1))
    top = max(0, int(y - 2.2 * height))
    area = image[top:int(y + 1.5 * height), left:round(x - height * .35)]
    h, w = area.shape[:2]
    if h < 12 or not 10 <= w <= 1100:
        return
    gray = cv2.cvtColor(area, cv2.COLOR_BGR2GRAY)
    mask = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    band = _line_band(mask.astype(np.float32), y - top, height)
    if band is None:
        return
    slope, mid, thickness, above = band
    width = right - left if above else w
    high = max(9, round(thickness * 1.4))
    if not 10 <= width <= min(1450, high * 36):
        return
    origin = top + mid - .5 - high // 2 - slope * w * .5
    matrix = np.float32([[1, 0, left], [slope, 1, origin]])
    line = cv2.warpAffine(image, matrix, (width, high),
                          flags=cv2.WARP_INVERSE_MAP | cv2.INTER_CUBIC, borderValue=(255,) * 3)
    gray = cv2.cvtColor(line, cv2.COLOR_BGR2GRAY)
    ink = cv2.threshold(gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
    marks = np.flatnonzero(ink[1:-1].sum(axis=0) > 1)
    if len(marks) < 4:
        return
    # Ignore adjacent columns after a run of blank paper.
    stop = next((a for a, b in zip(marks, marks[1:]) if b - a > height * .55), marks[-1])
    return line[:, max(0, marks[0] - 3):stop + 4]


def _views(crop, numeric):
    if crop is None or min(crop.shape[:2]) < 4 or max(crop.shape[:2]) > 1450:
        return []
    height, width = crop.shape[:2]
    if width > height * (10 if numeric else 30):
        return []
    scale = min(3., 48 / height)
    views = []
    for factor, normalize in ((1.8 if numeric else 1.35, False), (2.1 if numeric else 1.35, True)):
        image = cv2.resize(crop, None, fx=scale * factor, fy=scale, interpolation=cv2.INTER_CUBIC)
        views.append(cv2.normalize(image, None, 0, 255, cv2.NORM_MINMAX) if normalize else image)
    return views


def _recognize(recognizer, crops, numeric):
    from rapidocr.ch_ppocr_rec.typings import TextRecInput

    if not crops:
        return
    reader = copy(recognizer)
    reader.rec_image_shape = [3, 48, 240 if numeric else 384]
    result = reader(TextRecInput([img for _, views in crops for img in views]))
    for (row, _), i in zip(crops, range(0, len(result.txts) - 1, 2)):
        yield row, result.txts[i:i+2], result.scores[i:i+2]


def _label(readings, scores, old, confidence):
    first, second = (' '.join(t.split()) for t in readings)

    def similar(a, b):
        return SequenceMatcher(None, a.casefold(), b.casefold()).ratio()

    if min(scores) < .80 or similar(first, second) < .80:
        return
    name = first if scores[0] >= scores[1] else second
    if (not _NAME.fullmatch(name) or META.match(name) or SERVICE.search(name)
            or VAT_NOTE.search(name) or re.search(r"облаг|[нh][дaа][сc]\b|кассовый", name, re.I)):
        return
    if old and (similar(name, old) < .65 or max(scores) <= confidence):
        return
    return name


def _improves(before, after):
    """A retry can fill missing charges but must preserve every existing amount."""
    if (not before.effective_total or before.total != after.total
            or not before.subtotal < after.subtotal <= before.effective_total):
        return False
    remaining = iter(after.items)
    return all(item in remaining for item in before.items)


def reread(image, boxes, texts, scores, rows, lines, recognizer, qr):
    """Only revisit uncertain rows. Never synthesize a charge from the difference."""
    end, _ = totals(lines)
    margins = [(float(boxes[row[0]][:, 1].mean()), float(boxes[row[0]][:, 0].min()))
               for row in rows[:end]]
    labels, charges, anchors = [], [], {}
    uncertain = set()
    for j, row in enumerate(rows[:end]):
        if len(row) < 2 or META.match(VAT_NOTE.sub("", lines[j]).strip()) or SERVICE.search(lines[j]):
            continue
        pos = next((k for k, i in enumerate(row[:-1]) if _PRODUCT.fullmatch(texts[i].strip())), None)
        if pos is None:
            continue
        i, last = row[pos], row[-1]
        product = _PRODUCT.fullmatch(texts[i].strip())
        expected = as_item("", None, kopecks(product[1]), product[2]).amount
        if not expected:
            continue
        suffix = " ".join(texts[k] for k in row[pos+1:]).strip()
        name = " ".join(VAT_NOTE.sub(" ", " ".join(texts[k] for k in row[:pos])).split())
        confidence = min((scores[k] for k in row[:pos]), default=0.)
        if not name and j and min(scores[k] for k in rows[j-1]) >= .87:
            # A good label on its own line takes precedence over nearby ink.
            pair = parse(lines[j-1:j+1]).items
            if len(pair) == 1 and pair[0].name != "Без названия":
                name, confidence = pair[0].name, 1.
        anchors[j] = pos, name, confidence, expected
        right = int(boxes[last][:, 0].max())
        if len(charges) < 12 and scores[i] >= .88 and _DAMAGED.fullmatch(suffix):
            box = boxes[last]
            x0, y0 = np.floor(box.min(axis=0)).astype(int)
            x1, y1 = np.ceil(box.max(axis=0)).astype(int)
            views = _views(image[max(0, y0):y1, max(0, x0):x1+1], True)
            if views:
                charges.append((j, views))
        if name and confidence < .87:
            uncertain.add(name)
        if (len(labels) < 16 and (not name or confidence < .87)
                and (not name or _NAME.fullmatch(name))):
            views = _views(_label_crop(image, boxes[i], right, margins), False)
            if views:
                labels.append((j, views))

    if not labels and not charges:
        return lines, uncertain
    before = parse(lines, qr)
    renamed = lines.copy()
    for j, readings, scores2 in _recognize(recognizer, labels, False):
        pos, name, confidence, _ = anchors[j]
        better = _label(readings, scores2, name, confidence)
        if better:
            renamed[j] = " ".join([better, *(texts[k] for k in rows[j][pos:])])
            if not name or min(scores2) < .90:
                uncertain.add(better)
    updated = parse(renamed, qr)
    if (before.total != updated.total
            or [x.amount for x in updated.items] != [x.amount for x in before.items]):
        renamed = lines.copy()
        updated = before
    repaired = renamed.copy()
    for j, readings, scores2 in _recognize(recognizer, charges, True):
        pos, _, _, expected = anchors[j]
        matches = [_CHARGE.fullmatch(t.strip()) for t in readings]
        if min(scores2) >= .9 and all(m and kopecks(m[1]) == expected for m in matches):
            prefix = renamed[j].rsplit(texts[rows[j][pos]], 1)[0]
            repaired[j] = prefix + texts[rows[j][pos]] + " =" + matches[0][1]
    if repaired != renamed and _improves(updated, parse(repaired, qr)):
        return repaired, uncertain
    return renamed, uncertain
