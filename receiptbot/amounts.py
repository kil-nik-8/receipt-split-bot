"""Parse explicit ruble amounts in Telegram commands as integer kopecks."""
import re


def parse_amount(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,8}([.,][0-9]{1,2})?", value):
        raise ValueError("Укажи рубли без пробелов, например 250,50.")
    rub, _, kop = value.replace(",", ".").partition(".")
    return int(rub) * 100 + int(kop.ljust(2, "0"))


def parse_expense(args: list[str], *, for_reply=False) -> tuple[int, str]:
    """Read an amount first, then an optional one-line expense description."""
    prefix = "" if for_reply else "/expense "
    example = f"Например, {prefix}1200,50 Такси до дома"
    text = " ".join(" ".join(args).split())
    match = re.fullmatch(
        r"((?:[0-9]{1,3}(?: [0-9]{3}){1,2}|[0-9]+)(?:[.,][0-9]{1,2})?)"
        r"( ?₽)?(?: (.+))?", text
    )
    if not match:
        raise ValueError("Укажи сумму в рублях и за что заплатил. " + example)
    value, currency, label = match.groups()
    label = label or "Общий расход"
    # Never silently interpret malformed amounts such as "1 20" as one ruble.
    if label.startswith("₽"):
        raise ValueError("Укажи знак ₽ один раз. " + example)
    if not currency and re.match(r"[0-9.,]", label):
        raise ValueError("Проверь пробелы в сумме. Если название начинается с цифры, "
                         f"отдели его знаком ₽. Например, {prefix}1200 ₽ 2 поездки")
    try:
        amount = parse_amount(value.replace(" ", ""))
    except ValueError:
        raise ValueError("Укажи не более 8 цифр до запятой. " + example) from None
    if not amount:
        raise ValueError("Сумма должна быть больше нуля. " + example)
    if len(label) > 80:
        raise ValueError("Сократи название до 80 символов. " + example)
    return amount, label
