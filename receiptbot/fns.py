"""Tier-1 fiscal receipt lookup via proverkacheka.com using local QR extraction."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
from typing import Callable
from urllib.parse import parse_qs

import cv2
import requests
import zxingcpp

from .qr import retry_codes
from .types import Item, Receipt

LOG = logging.getLogger(__name__)
ENDPOINT = "https://proverkacheka.com/api/v1/check/get"
DEFAULT_DAILY_LIMIT = 15
_MODIFIER_PREFIX = re.compile(r"^[-–—+•*]\s*(.+)$")


def fiscal_code(text: str) -> tuple[int | None, str | None]:
    """Accept only Russian fiscal purchase codes, never open arbitrary URLs."""
    if not text or len(text) > 512:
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


def extract_fiscal_qr(gray) -> tuple[str | None, int | None, str | None, float]:
    """Extract raw fiscal QR string, total in kopecks, hash id, and rotation angle."""
    codes = zxingcpp.read_barcodes(gray, formats=zxingcpp.BarcodeFormat.QRCode, return_errors=True)
    for barcode in codes:
        if getattr(barcode, "valid", True):
            total, key = fiscal_code(barcode.text)
            if key:
                return barcode.text, total, key, float(getattr(barcode, "rotation", 0.0))
    for barcode in retry_codes(gray, codes):
        total, key = fiscal_code(barcode.text)
        if key:
            return barcode.text, total, key, float(getattr(barcode, "rotation", 0.0))

    # Targeted crop fallback for small/low-contrast fiscal QRs in bottom/top thirds.
    h, w = gray.shape[:2]
    if h >= 200 and w >= 150:
        crops = [
            gray[int(h * 0.65):, :],
            gray[int(h * 0.72):, int(w * 0.35):],
            gray[:int(h * 0.35), :],
        ]
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        for crop in crops:
            for variant in (clahe.apply(crop),
                            cv2.resize(crop, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)):
                found = zxingcpp.read_barcodes(variant, formats=zxingcpp.BarcodeFormat.QRCode,
                                               return_errors=True)
                for barcode in found:
                    if getattr(barcode, "valid", True):
                        total, key = fiscal_code(barcode.text)
                        if key:
                            return barcode.text, total, key, float(getattr(barcode, "rotation", 0.0))
                for barcode in retry_codes(variant, found):
                    total, key = fiscal_code(barcode.text)
                    if key:
                        return barcode.text, total, key, float(getattr(barcode, "rotation", 0.0))
    return None, None, None, 0.0


def extract_fiscal_from_text(lines: list[str], total: int | None) -> str | None:
    """Reconstruct fiscal QR query string from printed ФН/ФД/ФП/date lines if QR image failed."""
    if not total or total <= 0:
        return None
    joined = "\n".join(lines)
    fn_m = re.search(r"(?:ФН|FN)\s*[:№#]?\s*([0-9]{16})\b", joined, re.I)
    fd_m = re.search(r"(?:ФД|FD|Ф\.Д\.)\s*[:№#]?\s*0*([0-9]{1,10})\b", joined, re.I)
    fp_m = re.search(r"(?:ФП|ФПД|FP)\s*[:№#]?\s*0*([0-9]{1,10})\b", joined, re.I)
    dt_m = re.search(r"\b(\d{2})[./-](\d{2})[./-](\d{2,4})\s+(\d{2}):(\d{2})(?::(\d{2}))?\b", joined)
    if not (fn_m and fd_m and fp_m and dt_m):
        return None
    day, month, year, hour, minute, sec = dt_m.groups()
    if len(year) == 2:
        year = "20" + year
    rub, kop = divmod(total, 100)
    t_val = f"{year}{month}{day}T{hour}{minute}" + (sec or "")
    candidate = f"t={t_val}&s={rub}.{kop:02d}&fn={fn_m.group(1)}&i={fd_m.group(1)}&fp={fp_m.group(1)}&n=1"
    _, key = fiscal_code(candidate)
    return candidate if key else None


def merge_modifiers(items: list[Item]) -> list[Item]:
    """Attach zero-price modifier lines (e.g. '-medium', '-сырный') as notes on the previous dish."""
    merged: list[Item] = []
    for item in items:
        clean_name = " ".join(item.name.split())
        match = _MODIFIER_PREFIX.match(clean_name) if item.amount == 0 else None
        if match and merged and merged[-1].amount > 0:
            mod = match.group(1).strip()
            if mod:
                prev = merged[-1]
                note = f"{prev.note}, {mod}" if prev.note else mod
                merged[-1] = replace(prev, note=note[:80])
                continue
        merged.append(replace(item, name=clean_name) if clean_name != item.name else item)
    return merged


def _clean_place(retail_place: str | None, user: str | None) -> str | None:
    for raw in (retail_place, user):
        if not raw or not isinstance(raw, str):
            continue
        text = " ".join(raw.split()).strip()
        if not text:
            continue
        # Strip verbose legal prefix if falling back to legal entity name.
        cleaned = re.sub(
            r"^(?:ОБЩЕСТВО С ОГРАНИЧЕННОЙ ОТВЕТСТВЕННОСТЬЮ|ИНДИВИДУАЛЬНЫЙ ПРЕДПРИНИМАТЕЛЬ|ООО|ИП|АО|ПАО)\s+",
            "", text, flags=re.I,
        ).strip(' "«»\'')
        return (cleaned or text)[:80]
    return None


def parse_fns_payload(payload: dict, receipt_id: str | None = None) -> Receipt:
    """Convert proverkacheka.com JSON response into a validated Receipt."""
    if not isinstance(payload, dict) or payload.get("code") != 1:
        raise ValueError("Чек не найден в ответе ФНС.")
    data = payload.get("data")
    body = data.get("json") if isinstance(data, dict) else None
    if not isinstance(body, dict):
        raise ValueError("В ответе ФНС отсутствуют данные чека.")

    total_sum = body.get("totalSum")
    if not isinstance(total_sum, int) or total_sum <= 0:
        raise ValueError("Некорректная итоговая сумма ФНС.")

    raw_items = body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("В чеке ФНС нет позиций.")

    items: list[Item] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        name = " ".join(str(row.get("name") or "").split())[:100] or "Без названия"
        amount = row.get("sum")
        price = row.get("price")
        qty_raw = row.get("quantity")
        if not isinstance(amount, int):
            continue
        qty: int | None = None
        unit: int | None = None
        if isinstance(qty_raw, (int, float)) and not isinstance(qty_raw, bool):
            if qty_raw > 1 and float(qty_raw).is_integer() and isinstance(price, int) and price * int(qty_raw) == amount:
                qty = int(qty_raw)
                unit = price
        items.append(Item(name=name, amount=amount, quantity=qty, unit_price=unit))

    items = merge_modifiers(items)
    if not items:
        raise ValueError("В чеке ФНС нет корректных позиций.")

    if receipt_id is None:
        fn = str(body.get("fiscalDriveNumber") or "")
        fd = str(body.get("fiscalDocumentNumber") or "")
        fp = str(body.get("fiscalSign") or "")
        if fn and fd and fp:
            receipt_id = sha256(f"{fn}/{fd}/{fp}".encode()).hexdigest()

    subtotal = sum(i.amount for i in items)
    discount = total_sum - subtotal if subtotal != total_sum else 0
    title = _clean_place(body.get("retailPlace"), body.get("user"))
    date_str = str(body.get("dateTime"))[:32] if body.get("dateTime") else None

    return Receipt(
        items=items,
        total=total_sum,
        qr_total=total_sum,
        receipt_id=receipt_id,
        title=title,
        date=date_str,
        source="fns",
        discount=discount,
    )


class FnsClient:
    """Client for proverkacheka.com with daily quota guard and graceful fallback."""

    def __init__(
        self,
        token: str | None,
        *,
        daily_limit: int = DEFAULT_DAILY_LIMIT,
        timeout: float = 12.0,
        endpoint: str = ENDPOINT,
        quota_check: Callable[[str, int], bool] | None = None,
        quota_consume: Callable[[str], None] | None = None,
    ):
        self._token = (token or "").strip() or None
        self.daily_limit = max(0, int(daily_limit))
        self.timeout = timeout
        self.endpoint = endpoint
        self._quota_check = quota_check
        self._quota_consume = quota_consume
        self._local_day: str | None = None
        self._local_count: int = 0

    @classmethod
    def from_env(
        cls,
        *,
        quota_check: Callable[[str, int], bool] | None = None,
        quota_consume: Callable[[str], None] | None = None,
    ) -> FnsClient:
        token = os.getenv("PROVERKACHEKA_TOKEN", "").strip()
        if not token and (cred_dir := os.getenv("CREDENTIALS_DIRECTORY")):
            cred_path = Path(cred_dir) / "proverkacheka_token"
            if cred_path.is_file():
                try:
                    token = cred_path.read_text(encoding="utf-8").strip()
                except OSError:
                    token = ""
        if not token:
            token_file = os.getenv("PROVERKACHEKA_TOKEN_FILE", "").strip()
            if not token_file:
                default_path = Path("~/.proverkacheka_token").expanduser()
                if default_path.is_file():
                    token_file = str(default_path)
            if token_file:
                try:
                    token = Path(token_file).expanduser().read_text(encoding="utf-8").strip()
                except OSError:
                    token = ""
        raw_limit = os.getenv("PROVERKACHEKA_DAILY_LIMIT", str(DEFAULT_DAILY_LIMIT)).strip()
        try:
            limit = int(raw_limit)
        except ValueError:
            limit = DEFAULT_DAILY_LIMIT
        return cls(token, daily_limit=limit, quota_check=quota_check, quota_consume=quota_consume)

    @property
    def enabled(self) -> bool:
        return bool(self._token and self.daily_limit > 0)

    def _today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _has_quota(self) -> bool:
        if not self.enabled:
            return False
        day = self._today()
        if self._quota_check is not None:
            return self._quota_check(day, self.daily_limit)
        if self._local_day != day:
            self._local_day, self._local_count = day, 0
        return self._local_count < self.daily_limit

    def _record_usage(self) -> None:
        day = self._today()
        if self._quota_consume is not None:
            self._quota_consume(day)
        else:
            if self._local_day != day:
                self._local_day, self._local_count = day, 0
            self._local_count += 1

    def fetch(self, qr_raw: str, receipt_id: str | None = None) -> Receipt | None:
        """Fetch receipt details by fiscal QR string. Returns None on any error/quota limit."""
        if not qr_raw or not self._has_quota():
            return None
        try:
            response = requests.post(
                self.endpoint,
                data={"token": self._token, "qrraw": qr_raw},
                timeout=self.timeout,
            )
            if response.status_code != 200:
                LOG.info("FNS API returned HTTP %s", response.status_code)
                return None
            payload = response.json()
        except (requests.RequestException, ValueError, json.JSONDecodeError) as exc:
            LOG.info("FNS API request failed (%s)", type(exc).__name__)
            return None

        self._record_usage()
        try:
            return parse_fns_payload(payload, receipt_id=receipt_id)
        except ValueError as exc:
            LOG.info("FNS payload unusable: %s (code=%s)", exc, payload.get("code") if isinstance(payload, dict) else None)
            return None
