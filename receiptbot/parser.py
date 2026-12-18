"""Parse Russian cash-register and restaurant lines. Never infer the grand total from items."""
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import re
from .types import Item, Receipt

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
MULTIPLIER = re.compile(r"(?:\s+|^)(\d{1,5}(?:[.,:]\d{1,3})?)\s*(?:шт\.?|кг)?\s*[xх×*]\s*$", re.I)
POST_QUANTITY = re.compile(r"^[*x×х]\s*(\d{1,5}(?:[.,]\d{1,3})?)(?:\s*(?:шт\.?|кг))?$", re.I)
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


def parse(lines: list[str], qr_total: int | None = None, receipt_id: str | None = None) -> Receipt:
    lines = [" ".join(line.split()) for line in lines if line.strip()]
    end, total = totals(lines)
    items = []
    pending = ""
    for i, line in enumerate(lines[:end]):
        # A tax label from the neighbouring line can be joined to the item.
        line = re.sub(r"^Н[ДAА]С\s*\d+%\s*", "", line, flags=re.I)
        line = re.split(r"\s+Н[ДAА]С\b", line, flags=re.I)[0].strip()
        if META.match(line) or SERVICE.search(line):
            pending = ""
            continue
        amounts = money_tokens(line, whole=bool(re.search(r"(?:=\s*\d+$|₽|\sруб[. ]*$)", line, re.I)))
        if not amounts:
            pending = line if len(LETTERS.findall(line)) >= 3 else ""
            continue
        first, last = amounts[0], amounts[-1]
        before = line[:first.start()]
        name = MULTIPLIER.sub("", before).strip(" =:|")
        if re.search(r"[-−]\s*$", line[:last.start()]):
            continue
        if len(LETTERS.findall(name)) < 2:
            name = pending
        pending = ""
        if i + 1 < end and re.match(r"^=\s*\d", lines[i + 1]) and "=" not in line:
            # Price × weight and the charged amount on two consecutive lines.
            pending = name
            continue
        # Missing text is shown explicitly if a fiscal subtotal is clearly printed.
        if not name and "=" in line and len(amounts) > 1:
            name = "Без названия"
        if not name or META.match(name) or SERVICE.search(name):
            continue
        amount = kopecks(last.group())
        if len(amounts) == 1 and "=" not in line:
            suffix = line[last.end():].strip()
            qty = MULTIPLIER.search(before) or POST_QUANTITY.fullmatch(suffix)
            if qty and ":" not in qty[1]:
                units = Decimal(qty[1].replace(",", "."))
                amount = int((amount * units).quantize(Decimal(1), rounding=ROUND_HALF_UP))
            elif re.match(r"^[*x×х]", suffix, re.I):
                continue
        if amount > 0:
            items.append(Item(name[:100], amount))
    return Receipt(items, total, qr_total, receipt_id)
