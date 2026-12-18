"""Re-sample small QR symbols that ZXing located but could not decode."""
from collections.abc import Iterator

import cv2
import numpy as np
import zxingcpp


def _coordinates(shape, transform):
    y, x = np.indices(shape, dtype=np.float32)
    return cv2.perspectiveTransform(np.dstack((x, y)), transform).transpose(2, 0, 1)


def _displacement(edges, mask, sigma, pitch, x, y):
    """Estimate the local shift of the paper relative to a flat QR grid."""
    def smooth(a):
        return cv2.GaussianBlur(a, (0, 0), sigma, borderType=cv2.BORDER_CONSTANT)

    # Adjacent edges are whole modules apart, so their phases reinforce each
    # other. Unwrap the phase to follow gradual bending across the symbol.
    phase = np.angle(smooth(edges.real) + 1j * smooth(edges.imag))
    shift = np.unwrap(np.unwrap(phase, axis=0), axis=1) / (2 * np.pi)
    shift -= np.rint(np.median(shift[mask]))
    return cv2.remap(shift * pitch, x, y, cv2.INTER_LINEAR)


def _sample(gray, failed):
    version = int((failed.extra or {}).get("Version", 0))
    turns = round(failed.rotation / 90)
    if not 1 <= version <= 10 or abs(failed.rotation - 90 * turns) > 10:
        return
    n = 17 + 4 * version
    p = failed.position
    pts = np.float32([(z.x, z.y) for z in (p.top_left, p.top_right, p.bottom_right, p.bottom_left)])
    # Work in QR orientation. np.rot90 is a view, so only the small crop
    # below is ever copied. Points denote pixel boundaries.
    for _ in range(turns % 4):
        pts = np.column_stack((pts[:, 1], gray.shape[1] - pts[:, 0]))
        gray = np.rot90(gray)
    pitch = np.linalg.norm(pts - np.roll(pts, 1, axis=0), axis=1) / n
    if not (np.all((pitch > 1.5) & (pitch < 5)) and cv2.isContourConvex(pts)):
        return
    lo, hi = pts.min(axis=0).astype(int), pts.max(axis=0).astype(int)
    if np.any(lo < 0) or np.any(hi > gray.shape[::-1]) or np.any(hi - lo > 320):
        return
    lo = np.maximum(lo - 4, 0)
    src = np.ascontiguousarray(gray[lo[1]:hi[1] + 4, lo[0]:hi[0] + 4])
    # Corners describe boundaries, whereas OpenCV samples pixel centres.
    grid = np.float32([[0, 0], [n, 0], [n, n], [0, n]]) - .5
    transform = cv2.getPerspectiveTransform(grid, pts - lo.astype(np.float32) - .5)
    x, y = _coordinates((n, n), transform)
    u, v = _coordinates(src.shape, np.linalg.inv(transform))
    mask = (u > -.75) & (u < n - .25) & (v > -.75) & (v < n - .25)
    if not mask.any():
        return

    def edges(coord, dx, dy):
        gradient = cv2.Sobel(src, cv2.CV_32F, dx, dy, ksize=1)
        return mask * gradient**2 * np.exp(2j * np.pi * (coord + .5))

    horizontal, vertical = edges(u, 1, 0), edges(v, 0, 1)
    scale = pitch.mean()
    for sigma in (4., 3., 5.):
        dx = _displacement(horizontal, mask, sigma, scale, x, y)
        dy = _displacement(vertical, mask, sigma, scale, x, y)
        # Restore source orientation so the caller can rotate the receipt.
        yield np.rot90(cv2.remap(src, x + dx, y + dy, cv2.INTER_CUBIC), -turns)


def _retry(gray, failed):
    for pixels in _sample(gray, failed):
        for threshold in (120, 100, 140, 0):
            mode = cv2.THRESH_BINARY if threshold else cv2.THRESH_OTSU
            binary = cv2.threshold(pixels, threshold, 255, mode)[1]
            padded = np.pad(binary, 4, constant_values=255)
            clean = cv2.resize(padded, None, fx=2, fy=2, interpolation=cv2.INTER_NEAREST)
            for qr in zxingcpp.read_barcodes(clean, formats=zxingcpp.BarcodeFormat.QRCode,
                                             try_invert=False, try_downscale=False):
                if qr.valid:
                    return qr


def retry_codes(gray, barcodes) -> Iterator[zxingcpp.Barcode]:
    """Bound retries to two small crops. The caller validates fiscal fields."""
    attempts = 0
    for failed in barcodes:
        if failed.valid or failed.format != zxingcpp.BarcodeFormat.QRCode:
            continue
        attempts += 1
        try:
            qr = _retry(gray, failed)
        except (ValueError, TypeError, OverflowError, RuntimeError, cv2.error, np.linalg.LinAlgError):
            qr = None
        if qr is not None:
            yield qr
        if attempts >= 2:
            return
