"""Parse Russian cash-register and restaurant lines. Never infer the grand total from items."""
from collections import Counter
from dataclasses import replace
from decimal import Decimal, ROUND_HALF_UP
import re
from .types import Item, Receipt, money

# Match a printed amount, but not a weight (0.350 kg), time or date.
MONEY = re.compile(r"(?<!\d)(?:(?<![.,])\b\d{1,2} \d{3}|\d{1,8})[.,]\s?\d{2}(?!\d|[.,]\d)")
WHOLE = re.compile(r"(?<!\d)\d{1,7}(?=\s*(?:₽|р\.?|руб\.?)?\s*$)", re.I)
ITOG = r"[иi][тt][оo0][гrп][оo0]?"
VSEGO = r"[вb]\s*[сc]\s*[еe]\s*[гr]\s*[оo0]"
DUE = re.compile(rf"(?<![а-яa-z])(?:{ITOG}|{VSEGO})?[кk]\s*[оo0]пл[аa][тt][еe](?![а-яa-z])", re.I)
TOTAL = re.compile(rf"(?<![а-яa-z]){ITOG}(?![а-яa-z])", re.I)
SUBTOTAL = re.compile(rf"^\W*(?:{VSEGO}|сумма\s+заказа)(?![а-яa-z])", re.I)
PAID = re.compile(r"^(?:оплачено|безналичн|банковской картой|получено безналич|рубли\b)", re.I)
_POINTS = re.compile(r"[б6][оo0]н[уy][сc]|балл", re.I)
ADJUSTMENT = re.compile(rf"скидо?к|{_POINTS.pattern}|списан|предоплат", re.I)
NOT_TOTAL = re.compile(
    r"позиц|товар|наименован|кол-?во|\bшт\b|ндс|начисл|накопл|списан|балл|бонус|"
    r"^[\W_]*(?:(?:сумма|по|без|до)\s+)?скидо?к", re.I)
PLAIN_AMOUNT = re.compile(r"[\s:=]*((?:\d{1,2} \d{3}|\d{1,8})(?:[.,]\s?\d{2})?)\s*(?:₽|р\.?|руб\.?)?", re.I)
META = re.compile(
    rf"{SUBTOTAL.pattern}|"
    r"^(?:[нh][дaа][сc]\b|сумм[аы]|без ндс|[тt]овар\b|сдача|ски[дл]к|ск[ин][ндл]к|ск[ин]ак|ит[оo]$|тог\b|"
    r"акци[яи]|цена|сэконом|балл|накопл|начисл|списан|бонус|оплата|оплачено|наличн|безнал|"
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
    rf"{ADJUSTMENT.pattern}|балоов|начисл|сумма без|сумма до|без ски|за ед[:.]|сбербанк|"
    r"комисси|карт[аые]|кассир|это не|мобильн|спасиб|терминал|телефон|"
    r"(?:^|\s)(?:visa|mastercard|mir|фнс|инн|ккт)(?:$|\W)|\d{10,}|@|://", re.I)


def totals(lines: list[str]) -> tuple[int, int | None]:
    # A restaurant may print «Всего» before loyalty deductions and a final
    # «К оплате» afterwards. The first ends the items, the latter sets the bill.
    candidates = {key: Counter() for key in ("due", "total", "subtotal", "paid")}
    last_adjustment = max((i for i, line in enumerate(lines) if ADJUSTMENT.search(line)
                           and not re.search(r"начисл|накопл|остаток|доступн", line, re.I)), default=-1)
    end = len(lines)
    for n, line in enumerate(lines):
        if match := DUE.search(line):
            key = "due"
        elif match := TOTAL.search(line):
            key = "total"
        elif match := SUBTOTAL.match(line):
            key = "subtotal"
        elif (match := PAID.match(line)) and not ADJUSTMENT.search(line):
            key = "paid"
        else:
            continue
        tail = line[match.end():]
        if NOT_TOTAL.search(tail):
            continue
        end = min(end, n)
        if key == "subtotal" and n < last_adjustment:
            continue
        if amount := PLAIN_AMOUNT.fullmatch(tail):
            candidates[key][kopecks(amount[1])] += 1
        elif values := money_tokens(tail):
            candidates[key][kopecks(values[-1].group())] += 1
        elif not re.search(r"\d", tail):
            # A large price can sit above the baseline of its label. OCR can
            # also attach it to the end of the service percentage above it.
            for i in (n + 1, n - 1):
                if not 0 <= i < len(lines):
                    continue
                adjacent = lines[i]
                if key == "due" and i < n and re.search(r"\+\d+\s*%\)?\s*:", adjacent):
                    adjacent = adjacent.rsplit(":", 1)[-1]
                if amount := PLAIN_AMOUNT.fullmatch(adjacent):
                    candidates[key][kopecks(amount[1])] += 1
                    break
    for values in candidates.values():
        if values:
            return end, values.most_common(1)[0][0] or None
    return end, None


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


_DEBIT = re.compile(r"списан|оплачено|оплат[аи]\s+(?:балл|бонус)|зачтено|использован", re.I)
_NOT_DEBIT = re.compile(
    r"начисл|накопл|кэшб[еэ]к|остат[оа]|доступн|баланс|предоплат|без скид|до скид|после скид|"
    r"с уч[её]том|можно|будет|к списанию|на товар|на позици|за ед", re.I)
_MINUS = re.compile(r"[-−–—]\s*$")
_DEDUCTION_AMOUNT = re.compile(
    r"(?<![\d.,])(?:\d{1,2} \d{3}|\d{1,8})(?:[.,]\s?\d{2})?"
    r"(?=\s*(?:₽|р\.?|руб\.?|бонус\w*|балл\w*)?\s*$)", re.I)


def _receipt_discount(lines: list[str], gross: int, paid: int | None) -> int:
    """Require a printed debit corroborated by the independently read amount due."""
    if not paid or paid >= gross:
        return 0
    amounts = []
    for i, line in enumerate(lines):
        # A conflicting printed subtotal can signal a missed or duplicate dish.
        subtotal = SUBTOTAL.match(line)
        if subtotal and not DUE.search(line):
            printed = PLAIN_AMOUNT.fullmatch(line[subtotal.end():])
            if printed and kopecks(printed[1]) not in (gross, paid):
                return 0
        if _NOT_DEBIT.search(line):
            continue
        is_discount = re.search(r"\bскидк[аиу]\b", line, re.I)
        if not is_discount and not _POINTS.search(line):
            continue
        value = _DEDUCTION_AMOUNT.search(line)
        if not value and i + 1 < len(lines) and re.fullmatch(
                r"[:=−–—\s-]*\d[\d ]*(?:[.,]\d{2})?\s*₽?", lines[i + 1]):
            line += " " + lines[i + 1]
            value = _DEDUCTION_AMOUNT.search(line)
        # A loyalty statement can repeat the redeemed points, their balance,
        # or a percentage. None of those constitutes another payment.
        if not value or line[:value.start()].rstrip().endswith("+"):
            continue
        if not (is_discount or _DEBIT.search(line) or _MINUS.search(line[:value.start()])):
            continue
        if deduction := kopecks(value.group()):
            amounts.append(deduction)
    difference = gross - paid
    if difference in amounts or sum(set(amounts)) == difference:
        return difference
    return 0


_MENU_ROW = re.compile(r"(.+?) ([1-9]\d?)[.,]00 (\d{1,2} \d{3}|\d{1,8})[.,](\d{2})$")
_WRAP = re.compile(r"[a-zа-яё0-9][a-zа-яё0-9 ,'«»()–—-]{1,60}", re.I)


def _menu_rows(rows: list[str]) -> list[str]:
    """Read name / quantity / amount tables with wrapped restaurant dish names."""
    # Avoid treating a second price column in a retail receipt as a quantity.
    if not any(re.search(r"\bблюдо\b|кол[- ]?во", s, re.I) for s in rows):
        return rows
    if not any(_MENU_ROW.fullmatch(s) for s in rows):
        return rows
    rows = rows.copy()
    for i, line in enumerate(rows):
        # On a tilted slip the next price can land on the preceding wrap.
        if i and re.fullmatch(r".+ [1-9]\d?[.,]00", line):
            shifted = re.fullmatch(r"(.+?) (\d{2,8}[.,]\d{2})", rows[i - 1])
            if shifted and _WRAP.fullmatch(shifted[1]) and i >= 2 and _MENU_ROW.fullmatch(rows[i - 2]):
                rows[i - 1], rows[i] = shifted[1], line + " " + shifted[2]
    for i, line in enumerate(rows):
        match = _MENU_ROW.fullmatch(line)
        if not match or META.match(line) or SERVICE.search(line):
            continue
        title, count, whole, cents = match.groups()
        for j in range(i + 1, min(i + 4, len(rows))):
            extra = rows[j]
            if (not _WRAP.fullmatch(extra) or META.match(extra) or SERVICE.search(extra)
                    or not LETTERS.search(extra) or VAT_NOTE.search(extra)):
                break
            title += " " + re.sub(r"(?<=\d)m1\b", "ml", extra, flags=re.I)
            rows[j] = ""
        price = whole + "." + cents
        unit, remainder = divmod(kopecks(price), int(count))
        if int(count) > 1 and not remainder:
            rows[i] = f"{title} {count} x {unit // 100}.{unit % 100:02d} ={price}"
        else:
            rows[i] = f"{title} ={price}"
    return rows


def parse(lines: list[str], qr_total: int | None = None, receipt_id: str | None = None) -> Receipt:
    lines = [" ".join(line.split()) for line in lines if line.strip()]
    end, total = totals(lines)
    items, skipped = [], []
    pending = ""
    body = _menu_rows(lines[:end])
    for i, line in enumerate(body):
        # A separate charge belongs to the previous price × weight expression.
        if (pending and re.match(r"^=\s*\d", line)
                and re.search(r"\d\s*(?:кг|шт|л)?\.?\s*[*x×х]\s*\d", body[i - 1], re.I)
                and money_tokens(body[i - 1])):
            line = body[i - 1] + " " + line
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
        if i + 1 < end and re.match(r"^=\s*\d", body[i + 1]) and "=" not in line:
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
    discount = 0
    if not skipped and not (qr_total and total and qr_total != total):
        discount = _receipt_discount(lines, sum(item.amount for item in items), qr_total or total)
    return Receipt(items, total, qr_total, receipt_id, tuple(skipped), discount)
