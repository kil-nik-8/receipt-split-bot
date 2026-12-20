"""Parse the printed amount before looking up the currency of an expense."""
import re

from .currency import CURRENCIES, require_currency


def parse_amount(value: str, currency: str = "RUB") -> int:
    digits = CURRENCIES[require_currency(currency)]
    if not re.fullmatch(r"[0-9]{1,8}([.,][0-9]{1,3})?", value):
        raise ValueError("Укажи сумму без пробелов, например 250.")
    whole, _, fraction = value.replace(",", ".").partition(".")
    if len(fraction) > digits:
        if not digits:
            raise ValueError(f"Для {currency} укажи целую сумму.")
        raise ValueError(f"Для {currency} укажи не более {digits} знаков после запятой.")
    return int(whole + fraction.ljust(digits, "0"))


def parse_expense(args: list[str], *, for_reply=False) -> tuple[int, str, str]:
    """Return amount, title and a temporary scale until the payer chooses the currency."""
    prefix = "" if for_reply else "/expense "
    example = f"Например, {prefix}1200,50 Такси до дома"
    text = " ".join(" ".join(args).split())
    match = re.fullmatch(
        r"((?:[0-9]{1,3}(?: [0-9]{3}){1,2}|[0-9]+)(?:[.,][0-9]{1,3})?)"
        r"( ?₽)?(?: (.+))?", text
    )
    if not match:
        raise ValueError("Укажи сумму и за что заплатил. " + example)
    value, currency, label = match.groups()
    label = label or "Общий расход"
    # Never silently interpret malformed amounts such as "1 20" as one ruble.
    if label.startswith("₽"):
        raise ValueError("Укажи знак ₽ один раз. " + example)
    if not currency and re.match(r"[0-9.,]", label):
        raise ValueError("Проверь пробелы в сумме. Если название начинается с цифры, "
                         f"отдели его знаком ₽. Например, {prefix}1200 ₽ 2 поездки")
    value = value.replace(" ", "")
    if len(re.split(r"[.,]", value)[0]) > 8:
        raise ValueError("Укажи не более 8 цифр до запятой. " + example)
    # KWD and RUB specify only the number of decimal places here. No FX rate
    # or currency is inferred from this input, even when it contains a ₽ sign.
    scale = "KWD" if re.search(r"[.,][0-9]{3}$", value) else "RUB"
    if currency and scale != "RUB":
        raise ValueError("Укажи до двух знаков после запятой для ₽. " + example)
    amount = parse_amount(value, scale)
    if not amount:
        raise ValueError("Сумма должна быть больше нуля. " + example)
    if len(label) > 80:
        raise ValueError("Сократи название до 80 символов. " + example)
    return amount, label, scale
