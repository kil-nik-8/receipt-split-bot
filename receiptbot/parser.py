"""Parse Russian cash-register and restaurant lines. Never infer the grand total from items."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
import re
from .types import Item, Receipt, money

# Match a printed amount, but not a weight (0.350 kg), time or date.
MONEY = re.compile(r"(?<!\d)(?:(?<![.,])\b\d{1,2} \d{3}|\d{1,8})[.,]\s?\d{2}(?!\d|[.,]\d)")
WHOLE = re.compile(r"(?<!\d)\d{1,7}(?=\s*(?:₽|р\.?|руб\.?)?\s*$)", re.I)
TOTAL = re.compile(r"(?<![а-яa-z])(?:[иi][тt][оo0][гrп][оo0]?|к\s*оплате|всего\s+к\s+оплате|сумма\s+заказа)", re.I)
PAID = re.compile(r"^(?:оплачено|безналичн|банковской картой|получено безналич)", re.I)
META = re.compile(
    r"^(?:[нh][дaа][сc]\b|сумм[аы]|без ндс|[тt]овар\b|сдача|ски[дл]к|ск[ин][ндл]к|ск[ин]ак|ит[оo]$|тог\b|"
    r"акци[яи]|цена|сэконом|балл|накопл|начисл|списан|бонус|оплата|наличн|безнал|"
    r"инн|фн\b|фп\b|фд\b|рн\s*ккт|зн\s*ккт|сно\b|наименован|кол-?во|к[ао]сс|"
    r"онлайн|атол|ооо\b|ип\b|банк|чек\b|продажа|заказ\b|официант|покупат|терминал|"
    r"место расчет|итог|подытог|полный расч|платеж|адрес|сайт|www\.|телефон|смена|приход|"
    r"\d{1,2}[./-]\d{1,2}[./-]\d{2})", re.I)
MULTIPLIER = re.compile(r"(?:\s+|^)(\d{1,5}(?:[.,:]\d{1,3})?)\s*(?:шт|кг|л)?\.?\s*[xх×*]\s*$", re.I)
POST_QUANTITY = re.compile(r"[*x×х]\s*(\d{1,5}(?:[.,]\d{1,3})?)\s*(?:шт|кг|л)?\.?", re.I)
LETTERS = re.compile(r"[а-яёa-z]", re.I)


def kopecks(token: str) -> int:
    rubles, _, fraction = token.replace(" ", "").replace(",", ".").partition(".")
    return int(rubles) * 100 + int(fraction.ljust(2, "0"))


def money_tokens(line: str, whole: bool = False):
    found = list(MONEY.finditer(line))
    if not found and whole:
        return list(WHOLE.finditer(line))
    return found


# Keep obvious service lines, loyalty bonuses and card metadata out of the preview.
SERVICE = re.compile(
    r"скидк|балл|балоов|начисл|сумма без|сумма до|без ски|за ед[:.]|сбербанк|"
    r"комисси|карт[аые]|кассир|это не|мобильн|спасиб|терминал|телефон|"
    r"(?:^|\s)(?:visa|mastercard|mir|фнс|инн|ккт)(?:$|\W)|\d{10,}|@|://", re.I)


def totals(lines: list[str]) -> tuple[int, int | None]:
    candidates = []
    end = len(lines)
    for n, line in enumerate(lines):
        match = TOTAL.search(line)
        if not match:
            continue
        end = min(end, n)
        # A large bold total may be vertically offset and detected separately.
        values = money_tokens(line[match.end():], whole=True)
        if not values and n + 1 < len(lines) and re.match(r"^[=:\s]*\d", lines[n + 1]):
            values = money_tokens(lines[n + 1])
        if not values and n and re.search(r"оплате", line, re.I):
            before = lines[n - 1]
            if re.search(r"[:%]|^[=\d]", before):
                values = money_tokens(before)
        if values:
            candidates.append(kopecks(values[-1].group()))
    for n, line in enumerate(lines):
        if PAID.match(line):
            end = min(end, n)
            if not candidates and (values := money_tokens(line)):
                candidates.append(kopecks(values[-1].group()))
    positive = Counter(v for v in candidates if v > 0)
    return end, positive.most_common(1)[0][0] if positive else None


VAT_NOTE = re.compile(
    r"(?<!\w)(?:(?:[нh](?:[дaа][сc]?|[сc])?\s*)?(?:не?\s*)?обла(?:га)?ется|[нh][дaа]ется)\b", re.I)
ZERO_TAIL = re.compile(r"(?:\s+|^)\d+[*хx×.,][\d*хx×., ]*(?:шт\.?)?$", re.I)


def as_item(name: str, amount: int | None, unit_price: int, qty: str) -> Item:
    """Keep the printed charge even when it conflicts with price × quantity."""
    if qty and ":" not in qty:
        units = Decimal(qty.replace(",", "."))
        expected = int((unit_price * units).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        if amount is None:
            amount = expected
        if expected != amount:
            issue = f"{qty.replace('.', ',')} × {money(unit_price)} = {money(expected)}"
            if len(issue) > 40:
                issue = "Проверь цену и количество"
            return Item(name[:100], amount, issue=issue)
        if qty.isdigit() and int(qty) > 1:
            return Item(name[:100], amount, int(qty), unit_price)
    return Item(name[:100], amount if amount is not None else unit_price)


def partial_charge(line: str, name: str, unit: int, qty: str) -> Item | None:
    """Only accept a shortened/fragmented charge if both operands corroborate it."""
    charge = re.search(r"=\s*(\d{1,8})(?:[.,](\d)| (\d{2}))?$", line)
    if charge:
        amount = kopecks(f"{charge[1]}.{charge[2] or charge[3] or '00'}")
        candidate = as_item(name, amount, unit, qty)
        if not candidate.issue:
            return candidate
    if (unit and qty == "1" and "=" in line and (not charge or charge[2])
            and not re.search(r"[−-]\s*\d", line[line.find("="):])):
        # A single unit with garbled kopecks: disclose which figure is used.
        return Item(name[:100], unit, issue="Сумма неясна, указана цена за единицу")
    return None


def parse(lines: list[str], qr_total: int | None = None, receipt_id: str | None = None) -> Receipt:
    lines = [" ".join(line.split()) for line in lines if line.strip()]
    end, total = totals(lines)
    items, skipped = [], []
    pending = ""
    for i, line in enumerate(lines[:end]):
        # A separate charge belongs to the previous price × weight expression.
        if (pending and re.match(r"^=\s*\d", line)
                and re.search(r"\d\s*(?:кг|шт|л)?\.?\s*[*x×х]\s*\d", lines[i - 1], re.I)
                and money_tokens(lines[i - 1])):
            line = lines[i - 1] + " " + line
        # A tax label from the neighbouring line can be joined to the item.
        line = " ".join(VAT_NOTE.sub(" ", line).split())
        if not line:
            pending = ""
            continue
        line = re.sub(r"^Н[ДAА]С\s*\d+%\s*", "", line, flags=re.I)
        line = re.split(r"\s+Н[ДAА]С\b", line, flags=re.I)[0].strip()
        if META.match(line) or SERVICE.search(line):
            pending = ""
            continue
        amounts = money_tokens(line, whole=bool(re.search(r"(?:=\s*\d+$|₽|\sруб[. ]*$)", line, re.I)))
        if not amounts:
            pending = line if len(LETTERS.findall(line)) >= 3 else ""
            continue
        if len(amounts) > 1 and re.match(r"\s*(?:кг|шт|л)\.?\s*[*x×х]", line[amounts[0].end():], re.I):
            amounts = amounts[1:]  # A weight like "0,50 кг ×" resembles a price.
        first = amounts[0]
        # A weight/quantity with two decimals also matches MONEY. Never
        # confuse it with the charge, even if the last column lost its dot.
        following = line[first.end():]
        post = POST_QUANTITY.match(following.lstrip())
        if post:
            stop = first.end() + len(following) - len(following.lstrip()) + post.end()
            amounts = [first, *(m for m in amounts[1:] if m.start() >= stop)]
        last = amounts[-1]
        before = line[:first.start()]
        name = MULTIPLIER.sub("", before).strip(" =:|")
        if re.search(r"[-−]\s*$", line[:last.start()]):
            continue
        if len(LETTERS.findall(name)) < 2 or name.casefold().rstrip(".") == "шт":
            name = pending
        pending = ""
        if i + 1 < end and re.match(r"^=\s*\d", lines[i + 1]) and "=" not in line:
            # Price × weight and the charged amount on two consecutive lines.
            pending = name
            continue
        # Missing text is shown explicitly if a fiscal subtotal is clearly printed.
        if not name and "=" in line and (len(amounts) > 1 or re.fullmatch(r"шт\.?\s*=", before.strip(), re.I)):
            name = "Без названия"
        if not name or META.match(name) or SERVICE.search(name):
            continue
        unit = kopecks(first.group())
        suffix = line[first.end():].strip()
        has_charge = len(amounts) > 1
        tail = line[first.end():last.start()].strip(" =") if has_charge else suffix
        prefix = MULTIPLIER.search(before)
        qty = prefix or POST_QUANTITY.fullmatch(tail)
        broken_suffix = not qty and re.match(r"^[*x×х]", suffix, re.I)
        if not has_charge and (broken_suffix or (prefix and re.search(r"[=\d]", suffix))):
            # A damaged subtotal is not a unit charge. Keep only a short label
            # for review, never the OCR line, numbers or payment details.
            partial = qty or POST_QUANTITY.match(suffix)
            if not partial or ":" in partial[1]:
                continue
            item = partial_charge(line, name, unit, partial[1])
            if item is None:
                if unit and re.fullmatch(r"[а-яёa-z][а-яёa-z .,«»'()–—-]+", name, re.I):
                    skipped.append(name[:36].strip())
                continue
        else:
            amount = kopecks(last.group()) if has_charge else None
            item = as_item(name, amount, unit, qty[1] if qty else "")
        if item.amount == 0:
            # Keep clearly labelled free items, not zero VAT, payment or discount totals.
            if "=" not in line or name == "Без названия":
                continue
            name = ZERO_TAIL.sub("", name).strip()
            if len(LETTERS.findall(name)) < 2:
                continue
            item = replace(item, name=name[:100])
        items.append(item)
    return Receipt(items, total, qr_total, receipt_id, tuple(skipped))
