"""Rate snapshots and changing the denomination of a shared draft.

The only input to the data provider is the public UTC hour. In particular,
neither the Telegram identity nor the purchase amount leaves Collector.
"""
import asyncio
import json
from collections import Counter, OrderedDict
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from time import monotonic, time

import requests

from .currency import CURRENCIES, Quote, require_currency, rescale
from .ledger import split

SOURCE = "ExchangeRate.fun"
BASE = "https://raw.githubusercontent.com/haxqer/FreeExchangeRateStatic/refs/heads/main/"
HOUR = 3600
MAX_AGE = 3 * HOUR
_cache = OrderedDict()
_pending = {}


class NoRate(ValueError):
    """Keep the bill editable if there is no trustworthy quote for that time."""


def operation_time(value=None) -> int:
    now = int(time())
    if value is None:
        return now
    if type(value) is not int or not 0 < value <= now:
        raise ValueError("Укажите дату и время покупки не позднее текущего момента.")
    return value


def _read(path):
    with requests.get(BASE + path, timeout=(2, 3), stream=True, allow_redirects=False) as response:
        if response.status_code != 200:
            return None
        data = bytearray()
        for chunk in response.iter_content(8192):
            data.extend(chunk)
            if len(data) > 65536:
                return None
    info = json.loads(data, parse_float=Decimal, parse_int=Decimal)
    if not isinstance(info, dict) or info.get("base") != "USD" or not isinstance(info.get("rates"), dict):
        return None
    ts = info.get("timestamp")
    if not isinstance(ts, Decimal) or not ts.is_finite() or not 0 < ts < 2**40 or int(ts) != ts:
        return None
    ts = int(ts)
    collected = ts
    if path != "latest.json":
        stamp = datetime.fromisoformat(info["collected_at"])
        if stamp.tzinfo is None:
            return None
        collected = int(stamp.timestamp())
        if collected < ts:
            return None
    rates = {code: value for code, value in info["rates"].items()
             if code in CURRENCIES and isinstance(value, Decimal) and value.is_finite()
             and Decimal("0.000001") <= value <= 10_000_000}
    if rates.get("USD") != 1:
        return None
    return ts, collected, rates


async def _load(path):
    try:
        snapshot = await asyncio.to_thread(_read, path)
    except (requests.RequestException, ValueError, TypeError, ArithmeticError, KeyError, OSError, RecursionError):
        snapshot = None
    if snapshot:
        ttl = 120 if path == "latest.json" else 86400
        _cache[path] = (monotonic() + ttl, snapshot)
        if len(_cache) > 96:
            _cache.popitem(last=False)
    return snapshot


async def _snapshot(path):
    cached = _cache.get(path)
    if cached and cached[0] > monotonic():
        _cache.move_to_end(path)
        return cached[1]
    if path not in _pending:
        if len(_pending) >= 6:
            return None
        task = asyncio.create_task(_load(path))
        _pending[path] = task
        task.add_done_callback(lambda _: _pending.pop(path, None))
    return await asyncio.shield(_pending[path])


async def get_quote(currency, group_currency, occurred_at=None) -> Quote:
    require_currency(currency)
    require_currency(group_currency)
    at = operation_time(occurred_at)
    if currency == group_currency:
        return Quote(currency, group_currency, Decimal(1), at, at, "")
    paths = ["latest.json"] if int(time()) - at < HOUR else []
    for offset in range(3):
        hour = datetime.fromtimestamp(at - offset * HOUR, UTC)
        paths.append(hour.strftime("history/%Y/%m/%d/%H.json"))
    # Archive files are named after collection time, not necessarily quotation
    # time. At the start of an hour the last available file can be yesterday's.
    try:
        async with asyncio.timeout(6):
            for path in paths:
                result = await _snapshot(path)
                if not result:
                    continue
                ts, collected, rates = result
                if not at - MAX_AGE <= ts <= collected <= at:
                    continue
                if currency in rates and group_currency in rates:
                    return Quote(currency, group_currency, rates[group_currency] / rates[currency],
                                 at, ts, SOURCE)
    except TimeoutError:
        pass
    raise NoRate(f"Нет курса {currency} → {group_currency} на время покупки. "
                 "Проверьте дату или повторите позже.")


def prepare_currency(draft, group_currency, occurred_at=None, *, input_currency="RUB"):
    """Store the input precision separately from choosing what the numbers mean."""
    draft.currency = require_currency(input_currency)
    draft.group_currency = require_currency(group_currency)
    draft.occurred_at = operation_time(occurred_at)
    draft.pending_currency = True
    draft.quote = None


def check_total(quote, total):
    if total is not None:
        converted = quote.convert(total)
        if not 0 < converted < 2**53:
            raise ValueError("Итог в валюте группы слишком мал или слишком велик.")
        return converted
    return None


async def select_currency(draft, currency, occurred_at=None):
    """Only update after validating the entire receipt and obtaining a rate."""
    from .voting import portions

    if draft.reviewing:
        raise ValueError("Сначала вернитесь к выбору участников.")
    require_currency(currency)
    when = draft.occurred_at if occurred_at is None else operation_time(occurred_at)
    if draft.quote and draft.currency == currency and draft.occurred_at == when:
        return

    def amount(value):
        return None if value is None else rescale(value, draft.currency, currency)

    def item(row):
        issue = row.issue
        if currency != "RUB" and issue and "₽" in issue:
            issue = "Проверь цену и количество"
        return replace(row, amount=amount(row.amount), unit_price=amount(row.unit_price), issue=issue)

    total = amount(draft.total)
    discount = amount(draft.discount)
    items = [item(row) for row in draft.items]
    try:
        printed = amount(draft.receipt.total)
    except ValueError:
        # A corrected OCR guess with extra decimal places must not block a
        # whole-unit currency. The actual draft and any fiscal QR stay strict.
        printed = None
    receipt = replace(draft.receipt, items=items, discount=discount, total=total if draft.expense_name else printed,
                      qr_total=amount(draft.receipt.qr_total))
    options = portions(items, discount)
    quote = await get_quote(currency, draft.group_currency, when)
    check_total(quote, total)
    draft.receipt, draft.items, draft.total, draft.options = receipt, items, total, options
    draft.discount = discount
    if discount:
        # A coarser currency can round a discounted portion down to zero.
        draft.claims = {i: voters for i, voters in draft.claims.items() if options[i].amount > 0}
    draft.currency, draft.occurred_at, draft.quote = currency, when, quote
    draft.pending_currency = False
    draft.requested_currency = None
    draft.generation += 1
    draft.revision += 1


def debt_shares(draft) -> dict[int, int]:
    """Split in group minor units. Keep fractions until the last rounding step."""
    if draft.pending_currency:
        raise ValueError("Сначала плательщик должен выбрать валюту.")
    if draft.quote is None or draft.currency == draft.group_currency:
        return draft.shares()
    if not draft.by_item:
        total = draft.quote.convert(draft.total)
        return split(total, draft.people) if total else {uid: 0 for uid in draft.people}
    amounts = Counter({draft.owner: 0})
    for index, option in enumerate(draft.options):
        users = draft.claims.get(index)
        if users and option.amount > 0:
            part = Fraction(option.amount, len(users))
            for uid in users:
                amounts[uid] += part
    return draft.quote.allocate(dict(amounts))
