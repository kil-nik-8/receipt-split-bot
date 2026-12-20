"""Mini App views and synchronous changes to the bot's shared group drafts.

The transport authenticates Telegram users, selects the chat and checks the
message revision before invoking these functions on the bot event loop.
"""
from __future__ import annotations

import re
from time import monotonic
from typing import TYPE_CHECKING

from .currency import CURRENCIES, require_currency
from .fx import check_total, debt_shares
from .types import Item, Receipt
from .voting import portions

if TYPE_CHECKING:
    from .bot import Bot, Draft

MAX_TOTAL = 9_999_999_999  # Default limit for RUB, in kopecks.
MAX_ITEMS = 200
NONCE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", re.ASCII | re.I)


def _portion_title(draft: Draft, label: str) -> str:
    # Keep expanded labels like "Пирог (1/2)" but avoid shortening user-entered
    # item titles to the Telegram button limit when reopening the editor.
    row, _, text = label.partition(". ")
    name = " ".join(draft.items[int(row) - 1].name.split())
    return name[:80] if name.startswith(text) else text


def _view(message: int, draft: Draft) -> dict:
    # Use the same portion indices (including free rows) as Telegram callback buttons.
    items = [
        {"title": _portion_title(draft, option.label), "amount": option.amount, "issue": option.issue,
         **({"gross": option.gross} if option.gross is not None else {}),
         "people": sorted(draft.claims.get(index, ()))}
        for index, option in enumerate(draft.options)
    ]
    has_shares = draft.total and (draft.by_item or draft.people) and not draft.pending_currency
    quote = draft.quote
    converted = quote.convert(draft.total) if quote and draft.total else draft.total
    return {
        "id": message, "revision": draft.revision, "owner": draft.owner,
        "title": draft.expense_name or f"Чек №{message}", "expense": bool(draft.expense_name),
        "total": draft.total, "qr": draft.receipt.qr_total, "discount": draft.discount,
        "byItem": draft.by_item, "canAssign": draft.can_assign, "reviewing": draft.reviewing,
        "people": sorted(draft.people), "items": items,
        "currency": draft.currency, "groupCurrency": draft.group_currency, "occurredAt": draft.occurred_at,
        "rate": str(quote.rate) if quote else None, "rateAt": quote.rate_at if quote else None,
        "source": quote.source if quote else "", "pendingCurrency": draft.pending_currency,
        "requestedCurrency": draft.requested_currency,
        "convertedTotal": None if draft.pending_currency else converted,
        "shares": draft.shares() if has_shares else {},
        "convertedShares": debt_shares(draft) if has_shares else {},
        "photo": bool(getattr(draft, "photo_file_id", None) or getattr(draft, "photo_data", None)),
    }


def state(bot: Bot, chat: int, user: int, group: str, focus: int | None = None) -> dict:
    if chat >= 0 or chat not in bot.allowed:
        raise ValueError("Группа не подключена.")
    names = bot.names(chat)
    if type(user) is not int or user not in names:
        raise ValueError("Участник не найден в группе.")
    now = monotonic()
    drafts = [_view(message, draft) for (cid, message), draft in bot.drafts.items()
              if cid == chat and not draft.private and draft.expires > now]
    return {
        "me": user, "group": group, "currencies": CURRENCIES, "groupCurrency": bot.ledger.currency(chat),
        "people": [{"id": uid, "name": name} for uid, name in names.items()],
        "version": bot.ledger.version(chat),
        "debts": [{"from": sender, "to": receiver, "amount": amount}
                  for sender, receiver, amount in bot.ledger.debts(chat)],
        "history": bot.ledger.recent_events(chat),
        "drafts": sorted(drafts, key=lambda row: row["id"], reverse=True),
        "focus": focus if any(row["id"] == focus for row in drafts) else None,
    }


def _title(value) -> str:
    if isinstance(value, str) and len(value) <= 80:
        name = " ".join(value.split())
        if name and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", name):
            return name
    raise ValueError("Укажите название от 1 до 80 символов.")


def amount(value, currency, *, free=False) -> int:
    minimum = 0 if free else 1
    if type(value) is not int or not minimum <= value < 10 ** (8 + CURRENCIES[require_currency(currency)]):
        raise ValueError("Проверьте сумму и валюту. Максимум 8 цифр до запятой.")
    return value


def _items(data: dict, total: int, currency: str, discount: int) -> list[Item]:
    rows = data.get("items")
    if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_ITEMS:
        raise ValueError(f"В чеке должно быть от 1 до {MAX_ITEMS} позиций.")
    items = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Проверьте позиции чека.")
        items.append(Item(_title(row.get("title")), amount(row.get("amount"), currency, free=True)))
    if sum(item.amount for item in items) - discount != total:
        raise ValueError("Сумма позиций за вычетом скидки не совпадает с итогом.")
    return items


def _people(data: dict, names: dict[int, str]) -> set[int]:
    ids = data.get("people")
    if (not isinstance(ids, list) or len(ids) > len(names)
            or any(type(uid) is not int or uid not in names for uid in ids)
            or len(ids) != len(set(ids))):
        raise ValueError("Проверьте список участников.")
    return set(ids)


def create_draft(chat: int, user: int, names: dict[int, str], data: dict) -> Draft:
    from .bot import Draft

    if chat >= 0 or type(user) is not int or user not in names or not isinstance(data, dict):
        raise ValueError("Проверьте группу и пользователя.")
    action, nonce = data.get("action"), data.get("nonce")
    if action not in ("manual", "expense") or not isinstance(nonce, str) or not NONCE.fullmatch(nonce):
        raise ValueError("Не удалось создать расход. Откройте форму заново.")
    token = f"mini:{action}:{chat}:{user}:{nonce.lower()}"
    currency = require_currency(data.get("currency", "RUB"))
    total = amount(data.get("total"), currency)
    discount = amount(data.get("discount", 0), currency, free=True)
    if action == "manual":
        items = _items(data, total, currency, discount)
        return Draft(user, token, Receipt(items, total, discount=discount), currency=currency)
    if discount:
        raise ValueError("Для расхода укажите сумму после скидки.")
    people = _people(data, names)
    if not people:
        raise ValueError("Выберите участников.")
    draft = Draft(user, token, Receipt([], total), expense_name=_title(data.get("title")), currency=currency)
    # A payer who bought something for friends can opt out of sharing the cost.
    draft.people = people
    return draft


def _edit(draft: Draft, data: dict):
    total = amount(data.get("total"), draft.currency)
    discount = amount(data.get("discount", draft.discount), draft.currency, free=True)
    if draft.quote:
        check_total(draft.quote, total)
    if draft.expense_name:
        if data.get("items") != [] or discount:
            raise ValueError("У расхода нет позиций и общей скидки.")
        items = []
    else:
        if draft.receipt.qr_total and total != draft.receipt.qr_total:
            raise ValueError("Итог должен совпадать с суммой из QR.")
        items = _items(data, total, draft.currency, discount)
    # Finish validation before invalidating any Telegram callbacks or votes.
    options = portions(items, discount)
    draft.items, draft.total, draft.options = items, total, options
    draft.discount = discount
    draft.skipped.clear()
    draft.claims.clear()
    draft.people = {draft.owner}
    draft.by_item = draft.can_assign
    draft.page = 0
    draft.generation += 1
    draft.revision += 1


def mutate(draft: Draft, user: int, names: dict[int, str], data: dict):
    if draft.private or type(user) is not int or user not in names or not isinstance(data, dict):
        raise ValueError("Нет доступа к расчёту.")
    action = data.get("action")
    if draft.pending_currency and action != "edit":
        raise ValueError("Сначала плательщик должен выбрать валюту.")
    if action in ("mode", "review", "reopen"):
        draft.click(action, 0, user, names)
        return
    if draft.reviewing:
        raise ValueError("Голосование закрыто. Плательщик может вернуться к выбору.")
    if action == "edit":
        if user != draft.owner:
            raise ValueError("Править чек может только плательщик.")
        _edit(draft, data)
        return
    if action == "claim" and draft.by_item:
        index = data.get("index")
        if type(index) is not int or not 0 <= index < len(draft.options):
            raise ValueError("Позиция не найдена.")
        if draft.options[index].amount <= 0:
            raise ValueError("Бесплатную позицию делить не нужно.")
        previous = draft.claims.get(index, set())
    elif action == "participants" and not draft.by_item:
        previous = draft.people
    else:
        raise ValueError("Действие недоступно для этого расчёта.")
    selected = _people(data, names)
    if user != draft.owner and (previous ^ selected) - {user}:
        raise ValueError("Менять выбор других участников может только плательщик.")
    if action == "participants":
        draft.people = selected
    elif selected:
        draft.claims[index] = selected
    else:
        draft.claims.pop(index, None)
    draft.revision += 1
