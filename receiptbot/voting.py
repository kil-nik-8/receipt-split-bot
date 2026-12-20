"""One shared ballot. Items are in purchase currency, transfers in group currency."""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .fx import debt_shares
from .ledger import split
from .mentions import compose, mention
from .types import Item, money

PAGE = 8
RESULT_PAGE = 20
MAX_PORTIONS = 20
QUICK_CURRENCIES = {
    "RUB": "₽ RUB", "USD": "$ USD", "EUR": "€ EUR",
    "GEL": "₾ GEL", "TRY": "₺ TRY", "AED": "AED",
}
EDIT_EXAMPLES = """/total 1200,50 — заменить итог
/item 2 300 Чай — исправить строку
/item 2 0 — удалить строку
/item + 200 Сок — добавить позицию"""


def item_line(row, item, width=55, *, currency="RUB"):
    name = " ".join(item.name.split())[:width]
    return f"{row}. {name} · {item.display_price(currency)}" + issue_note(item)


def issue_note(item):
    return f" ⚠ {item.issue[:40]}" if item.issue else ""


def button(label: str, data: str):
    return InlineKeyboardButton(label, callback_data=data)


@dataclass(frozen=True)
class Portion:
    label: str
    amount: int
    quantity: int | None = None
    issue: str | None = None
    gross: int | None = None

    def button_text(self, voters, currency="RUB"):
        name = self.label if len(self.label) <= 25 else self.label[:15] + "…" + self.label[-8:]
        price = money(self.amount, currency).replace(",00 ₽", " ₽")
        return f"{name} · {price}" + (f" · {voters} чел." if voters else "")


def portions(items: list[Item], discount: int = 0) -> list[Portion]:
    """Expand verified quantities before allocating a receipt-wide discount."""
    result = []
    for row, item in enumerate(items, 1):
        name = " ".join(item.name.split())[:55]
        qty, unit = item.quantity, item.unit_price
        if (qty and 1 < qty <= MAX_PORTIONS and unit and unit > 0
                and unit * qty == item.amount):
            for part in range(1, qty + 1):
                result.append(Portion(f"{row}. {name} ({part}/{qty})", unit,
                                      issue=item.issue if part == 1 else None))
        else:
            result.append(Portion(f"{row}. {name}", item.amount, qty, item.issue))
    if not discount:
        return result
    gross = sum(p.amount for p in result)
    if not 0 < discount < gross or any(p.amount < 0 for p in result):
        # A partial /item correction may temporarily leave too few priced rows.
        # Keep the original rows editable. Draft.can_assign blocks voting.
        return result
    net = gross - discount
    parts = [divmod(p.amount * net, gross) for p in result]
    extra = net - sum(whole for whole, _ in parts)
    # Stable ties use receipt order. A free row can never receive a spare unit.
    order = sorted(range(len(parts)), key=lambda i: -parts[i][1])
    rounded_up = set(order[:extra])
    return [replace(p, amount=parts[i][0] + (i in rounded_up), gross=p.amount)
            for i, p in enumerate(result)]


def tally(options, claims, owner):
    # Round once per group. No unclaimed amount is charged to anybody.
    groups = Counter()
    for i, option in enumerate(options):
        if option.amount > 0 and claims.get(i):
            groups[frozenset(claims[i])] += option.amount
    result = Counter({owner: 0})
    for voters, amount in groups.items():
        result.update(split(amount, voters))
    return dict(result)


def names_line(users, names):
    # Keep whole links when a dish is shared by many people.
    people = []
    length = 0
    for user in sorted(users):
        length += len(names[user]) + (2 if people else 0)
        if length > 68 or len(people) == 6:
            people.append(f"ещё {len(users) - len(people)}")
            break
        people.append(mention(user, names))
    return compose(*people, sep=", ")


def navigation(page, size, count, key):
    buttons = []
    if page > 0:
        buttons.append(key("← Назад", "page", page - 1))
    if (page + 1) * size < count:
        buttons.append(key("Далее →", "page", page + 1))
    return [buttons] if buttons else []


def currency_choices(draft):
    codes = [draft.group_currency, *QUICK_CURRENCIES]
    if draft.requested_currency:
        codes.append(draft.requested_currency)
    return list(dict.fromkeys(codes))


def currency_prompt(draft, names, key, cancel):
    # The temporary decimal scale is not a currency choice.
    amount = money(draft.total, draft.currency).rsplit(" ", 1)[0] if draft.total else "итог не найден"
    lines = [f"{draft.expense_name or 'Чек'} · {amount}"]
    if not draft.expense_name and draft.items:
        sample = ", ".join(" ".join(i.name.split())[:36] for i in draft.items[:3])
        lines.append(sample + ("…" if len(draft.items) > 3 else ""))
        if draft.discount:
            lines.append("Скидка или бонусы · −" + money(draft.discount, draft.currency).rsplit(" ", 1)[0])
    lines.append(compose(mention(draft.owner, names), ", в какой валюте платили?"))
    lines.append("Валюта долгов группы · " + QUICK_CURRENCIES.get(draft.group_currency, draft.group_currency))
    if draft.requested_currency:
        lines.append(f"Курс {draft.requested_currency} пока недоступен. Нажмите валюту, чтобы повторить.")
    # Encode the actual code. A stale keyboard can never select a different
    # currency merely because the order of the shortcuts changed.
    choices = [key(QUICK_CURRENCIES.get(code, code), "currency", code) for code in currency_choices(draft)]
    keyboard = [choices[i:i + 3] for i in range(0, len(choices), 3)]
    if draft.app_url:
        keyboard.append([InlineKeyboardButton("Другая валюта в миниаппе ↗", url=draft.app_url)])
    keyboard.append([cancel])
    return compose(*lines, sep="\n"), InlineKeyboardMarkup(keyboard)


def exchange_note(draft):
    quote = draft.quote
    if not quote or quote.currency == quote.group_currency:
        return ""
    as_of = datetime.fromtimestamp(quote.rate_at, ZoneInfo("Europe/Moscow"))
    rate = format(quote.rate, ".8g").replace(".", ",")
    target = money(quote.convert(draft.total), quote.group_currency) if draft.total else ""
    converted = f" → {target}" if target else ""
    return (f"{converted}\n1 {quote.currency} ≈ {rate} {quote.group_currency}"
            f" · {as_of:%d.%m.%Y %H:%M} мск · {quote.source}")


def summary(draft, names):
    shares = debt_shares(draft)
    payer = draft.owner
    title = f"{draft.expense_name} ·" if draft.expense_name else "Итого"
    payee = mention(payer, names)
    lines = [compose(f"{title} {money(draft.total, draft.currency)}{exchange_note(draft)}\nПлательщик · ", payee),
             f"Доля плательщика · {money(shares.get(payer, 0), draft.group_currency)}"]
    if draft.discount:
        lines[0] = compose(lines[0], "\nСкидка или бонусы · −", money(draft.discount, draft.currency))
    for user in sorted(shares):
        if user != payer and shares[user]:
            amount = money(shares[user], draft.group_currency)
            lines.append(compose(mention(user, names), " → ", payee, f" · {amount}"))
    if len(lines) == 2:
        lines.append("Переводов нет.")
    return lines


def participant_buttons(draft, names, key):
    people = [key(("✓ " if u in draft.people else "○ ") + n, "person", u)
              for u, n in list(names.items())[:40]]
    return [[key("Участвую / выйти", "participate")]] + [
        people[i:i + 2] for i in range(0, len(people), 2)
    ]


def preview(draft, names):
    def key(label, action, arg=0):
        # Votes survive other people's votes, but never a changed set of options.
        rev = draft.generation if action in ("item", "participate") else draft.revision
        return button(label, f"{action}:{rev}:{arg}")

    cancel = key("Отменить расход" if draft.expense_name else "Отменить чек", "cancel")
    if draft.pending_currency:
        return currency_prompt(draft, names, key, cancel)
    if draft.reviewing:
        entries = summary(draft, names)
        start = draft.page * RESULT_PAGE
        lines = ["Проверьте расчёт", *entries[:2], *entries[2 + start:2 + start + RESULT_PAGE],
                 "", "Голосование закрыто. Долги ещё не записаны."]
        keyboard = navigation(draft.page, RESULT_PAGE, len(entries) - 2, key)
        keyboard += [[key("Вернуться к выбору", "reopen")],
                     [key("Подтвердить расчёт", "save"), cancel]]
        return compose(*lines, sep="\n"), InlineKeyboardMarkup(keyboard)

    start = draft.page * PAGE
    payer = mention(draft.owner, names)
    currency = draft.currency
    total = money(draft.total, currency) if draft.total else "укажи /total"
    total += exchange_note(draft)
    if draft.expense_name:
        lines = [f"{draft.expense_name} · {total}", compose("Плательщик — ", payer),
                 "", "Делим поровну. Плательщик отмечает людей по имени и может убрать себя.",
                 "Чтобы присоединиться, нажми «Участвую / выйти»."]
    else:
        title = "Кто что заказал?" if draft.by_item else "Делим поровну"
        lines = [title, compose("Платит ", payer, " · ", total)]

    keyboard = [] if draft.by_item else participant_buttons(draft, names, key)
    count = 0
    if draft.by_item:
        lines += ["Отметьте свои блюда. Повторное нажатие снимает голос.",
                  "Общее блюдо делится между всеми, кто его отметил.", ""]
        count = len(draft.options)
        for i, option in enumerate(draft.options[start:start + PAGE], start):
            label = option.label
            if option.quantity:
                label += f" · {option.quantity} шт."
            if not option.amount:
                lines.append(f"{label} · Бесплатно" + issue_note(option))
                continue
            users = draft.claims.get(i, set())
            voters = names_line(users, names) if users else "не выбрано"
            lines.append(compose(f"{label} · {money(option.amount, currency)}{issue_note(option)} — ", voters))
            keyboard.append([key(option.button_text(len(users), currency), "item", i)])
    elif not draft.expense_name:
        count = len(draft.items)
        for i, item in enumerate(draft.items[start:start + PAGE], start + 1):
            lines.append(item_line(i, item, currency=currency))
        if not count:
            lines.append("Позиции не найдены.")
        label = "Сумма позиций после вычета" if draft.discount else "Сумма позиций"
        lines.append(f"{label} {money(draft.subtotal, currency)}")
    if not draft.expense_name:
        lines.extend(draft.receipt_checks())
    if not draft.by_item and not draft.expense_name and draft.total:
        if any(item.amount < 0 for item in draft.items):
            lines.append("Голосование по блюдам недоступно при отрицательных суммах.")
        elif not draft.can_assign:
            lines.append("Голосование по блюдам откроется, когда суммы совпадут.")
        lines.append("Нажмите «Участвую / выйти», чтобы изменить свой выбор. Плательщик может менять состав.")
    if count > PAGE:
        lines.append(f"Страница {draft.page + 1} из {(count + PAGE - 1) // PAGE}")
    keyboard += navigation(draft.page, PAGE, count, key)
    if draft.receipt.qr_total and draft.receipt.qr_total != draft.total:
        lines.append("⚠ Исправленный итог отличается от QR · " + money(draft.receipt.qr_total, currency))
    if not draft.expense_name and draft.receipt.total and draft.receipt.total != draft.total:
        lines.append("⚠ На чеке распознано " + money(draft.receipt.total, currency))

    shares = debt_shares(draft) if draft.total and (draft.by_item or draft.people) else {}
    if draft.by_item and draft.unclaimed:
        remaining = draft.total - sum(draft.shares().values())
        lines.append(f"\nОсталось распределить {money(remaining, currency)}"
                     f" · позиций {draft.unclaimed}")
    if shares:
        totals = compose(*(compose(mention(u, names), " ", money(shares[u], draft.group_currency))
                           for u in sorted(shares)), sep=" · ")
        lines.append("\nПо участникам")
        lines.append(totals if len(totals.encode("utf-16-le")) <= 2 * 950 and len(shares) <= 40 else
                     f"Участвуют {len(shares)} чел. Полный список в итогах.")
    if draft.expense_name and not draft.has_transfer(shares):
        lines.append("\nВыбери, кто вернёт деньги плательщику.")
    elif shares and not draft.unclaimed:
        keyboard.append([key("Подвести итог", "review")])
    if draft.can_assign:
        keyboard.append([key("Делить поровну" if draft.by_item else "По позициям", "mode")])
    if draft.expense_name:
        lines.append("\nЧтобы изменить сумму, ответь /total и укажи новую сумму. Выбор сбросится.")
    elif not draft.can_assign:
        lines += ["\nПлательщик может исправить чек ответом на это сообщение. Правки сбросят голоса.",
                  "Примеры команд", EDIT_EXAMPLES]
    else:
        lines.append("\nПлательщик может исправить чек ответом /item или /total. Правки сбросят голоса.")
    keyboard.append([key("Обновить", "refresh"), cancel])
    return compose(*lines, sep="\n"), InlineKeyboardMarkup(keyboard)
