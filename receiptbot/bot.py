"""Telegram interface. Only a confirmed split can change the ledger."""

import asyncio
import hashlib
import logging
import os
import re
from collections import Counter, defaultdict
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, time
from functools import partial
from time import monotonic, time as timestamp
from zoneinfo import ZoneInfo

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, Defaults, MessageHandler, filters

from .amounts import parse_amount, parse_expense
from .currency import Quote
from .fx import check_total, debt_shares, prepare_currency, select_currency
from .ledger import Ledger, split
from .mentions import compose, mention, send_text
from .replies import (
    DRAFT_TTL, PHOTO_PROMPT_TTL, delete_bills, delete_group_input, delete_user_command, money_text, reply_to_command,
    topic_id, track_bill,
)
from .types import Item, Receipt, money
from .voting import (
    EDIT_EXAMPLES, PAGE, RESULT_PAGE, button, currency_choices, item_line, portions, preview, summary, tally,
)

ROSTER_NOTICE = ("Для списка участников я запоминаю только имя и Telegram ID автора, "
                 "когда получаю обычное сообщение в группе. Переписку не сохраняю.")
HELP = """Как разделить расходы в группе

/expense — ответьте боту суммой и назначением или напишите сразу /expense 1200 Такси. Автор команды оплатил расход.
/check — отправить фото чека в ответ. Каждый отмечает свои блюда. Общее блюдо делится между теми, кто его выбрал.

Перед голосованием плательщик выбирает валюту покупки. Для другой валюты или даты откройте расход в Collector. Долги считаются по курсу на момент покупки в валюте группы.

Плательщик нажимает «Подвести итог» и проверяет суммы. Долги изменятся только после подтверждения.

/join — добавиться в список участников
/balance — кто кому должен
/paid — отметить полученный перевод
/remind on или /remind off — напоминания в группе
/id — номер чата

""" + ROSTER_NOTICE + " В открытом расчёте нажмите «Обновить», чтобы увидеть новые имена."
APP_HELP = """Расходы группы

/app — открыть Collector для этой группы
/balance — посмотреть текущие долги
/join — добавиться в список участников

Отправьте фото с подписью /check или напишите /expense 1200 Такси. Затем откройте /app. Черновик видит только плательщик. Он распределяет сумму и подтверждает расчёт в Collector. В чат придёт только итог.

В Collector можно также добавить расход с нуля, отметить получение перевода и удалить свою трату в «Истории».

""" + ROSTER_NOTICE
EDIT = "Исправления отправляй ответом на черновик. Примеры команд\n" + EDIT_EXAMPLES
PRIVATE_HELP = """Пришли фото одного чека или файл JPEG/PNG. Я покажу позиции, цены и расхождение с итогом.
В личном чате можно проверить распознавание без записи долгов. Кнопками оцени исходный результат.
/stats — твои оценки распознавания
Для расхода без чека напиши в группе /expense 1200 Такси.

""" + EDIT
RATINGS = ("Всё верно", "Ошибка в позициях", "Ошибка итога")


def display_name(user):
    return " ".join(user.full_name.split())[:24] or str(user.id)


def message_time(message):
    sent = getattr(message, "date", None)
    now = int(timestamp())
    # Telegram may be just ahead of our clock. Never fetch a future quote.
    return min(now, int(sent.timestamp())) if isinstance(sent, datetime) else now


@dataclass
class Draft:
    owner: int
    token: str
    receipt: Receipt
    people: set[int] = field(default_factory=set)
    claims: dict[int, set[int]] = field(default_factory=dict)
    by_item: bool = field(init=False)
    reviewing: bool = False
    generation: int = 0
    share_enabled: bool = False
    destinations: dict[int, str] = field(default_factory=dict)
    shared_to: str | None = None
    page: int = 0
    revision: int = 0
    expires: float = field(default_factory=lambda: monotonic() + DRAFT_TTL)
    private: bool = False
    rating: int | None = None
    expense_name: str | None = None
    expense_reply_id: int | None = None
    thread_id: int | None = None
    app_url: str | None = None
    photo_file_id: str | None = field(default=None, repr=False)
    photo_data: bytes | None = field(default=None, repr=False)
    currency: str = "RUB"
    group_currency: str = "RUB"
    occurred_at: int = field(default_factory=lambda: int(timestamp()))
    quote: Quote | None = None
    pending_currency: bool = False
    requested_currency: str | None = None

    def __post_init__(self):
        self.items = list(self.receipt.items)
        self.discount = self.receipt.discount
        self.skipped = list(self.receipt.skipped)
        self.total = self.receipt.effective_total
        if self.total is not None and self.total <= 0:
            self.total = None
        self.people.add(self.owner)
        self.options = portions(self.items, self.discount)
        self.by_item = not self.private and self.can_assign

    @property
    def subtotal(self):
        return sum(item.amount for item in self.items) - self.discount

    @property
    def can_assign(self):
        return (self.expense_name is None and self.total is not None and self.subtotal == self.total
                and self.discount >= 0 and all(i.amount >= 0 for i in self.items))

    @property
    def unclaimed(self):
        if not self.by_item:
            return 0
        return sum(1 for i, opt in enumerate(self.options) if opt.amount > 0 and not self.claims.get(i))

    @property
    def page_count(self):
        if self.reviewing:
            size = RESULT_PAGE
            count = sum(u != self.owner and amount > 0 for u, amount in debt_shares(self).items())
        else:
            size, count = PAGE, len(self.options if self.by_item else self.items)
        return max(1, (count + size - 1) // size)

    def shares(self) -> dict[int, int]:
        if not self.by_item:
            return split(self.total, self.people)
        if not self.can_assign:
            raise ValueError("Сверь итог и позиции.")
        return tally(self.options, self.claims, self.owner)

    def has_transfer(self, shares: dict[int, int]) -> bool:
        return any(u != self.owner and n > 0 for u, n in shares.items())

    def validated_shares(self):
        if self.pending_currency:
            raise ValueError("Сначала плательщик должен выбрать валюту.")
        if self.currency != self.group_currency and not self.quote:
            raise ValueError("Нет курса для расчёта. Выбери валюту ещё раз.")
        if not self.total or (not self.by_item and not self.people):
            raise ValueError("Укажи сумму и участников.")
        if self.unclaimed:
            raise ValueError("Сначала отметьте все платные позиции.")
        shares = self.shares()
        if sum(shares.values()) != self.total:
            raise ValueError("Сумма долей не совпадает с итогом.")
        converted = debt_shares(self)
        total = self.quote.convert(self.total) if self.quote else self.total
        if not total or sum(converted.values()) != total:
            raise ValueError("Проверь сумму в валюте группы.")
        if self.expense_name and not self.has_transfer(converted):
            raise ValueError("Выбери, кто должен вернуть деньги плательщику.")
        return shares

    def correct(self, command: str, args: list[str]):
        if self.reviewing:
            raise ValueError("Сначала нажми «Вернуться к выбору».")
        if self.shared_to:
            if self.app_url:
                raise ValueError("Исправьте черновик в Collector.")
            raise ValueError("Чек уже отправлен. Исправь его ответом в группе.")
        if self.expense_name and (command != "total" or len(args) != 1):
            raise ValueError("У расхода нет позиций. Чтобы изменить сумму, ответь /total 1200,50.")
        if command == "total" and len(args) == 1:
            total = parse_amount(args[0], self.currency)
            if not total:
                raise ValueError("Итог должен быть больше нуля.")
            if self.quote:
                check_total(self.quote, total)
            self.total = total
        elif command == "item" and len(args) >= 2:
            index, price, *words = args
            if (price.isdigit() and words
                    and re.fullmatch(r"[0-9]{3}([.,][0-9]{1,3})?", words[0])):
                raise ValueError("Укажи сумму без пробелов, например /item + 1000 Рис.")
            amount = parse_amount(price, self.currency)
            name = " ".join(words)[:80]
            if index == "+" and name and amount:
                self.items.append(Item(name, amount))
            elif re.fullmatch("[0-9]{1,4}", index) and 1 <= int(index) <= len(self.items):
                i = int(index) - 1
                if amount:
                    original = self.items[i]
                    self.items[i] = (Item(name or original.name, amount, original.quantity, original.unit_price)
                                     if amount == original.amount else Item(name or original.name, amount))
                else:
                    self.items.pop(i)
            else:
                raise ValueError(EDIT)
            # Keep the remaining suggestions only if we can identify the added row.
            if self.skipped:
                match = next((s for s in self.skipped if s.casefold() == name.casefold()), None)
                if index == "+" and match:
                    self.skipped.remove(match)
                else:
                    self.skipped.clear()
            row = len(self.items) - 1 if index == "+" else min(int(index) - 1, len(self.items) - 1)
            self.page = max(0, row) // PAGE if self.private else 0
        else:
            raise ValueError(EDIT)
        self.options = portions(self.items, self.discount)
        if self.can_assign:
            self.skipped.clear()
        self.claims.clear()
        self.destinations.clear()
        self.people = {self.owner}
        self.by_item = not self.private and self.can_assign
        if not self.private:
            self.page = 0
        self.generation += 1
        self.revision += 1

    def click(self, action: str, arg: int, user: int, names: dict[int, str]):
        if self.pending_currency:
            raise ValueError("Сначала плательщик должен выбрать валюту.")
        if action == "page" and 0 <= arg < self.page_count:
            self.page = arg
        elif action == "reopen" and self.reviewing and user == self.owner:
            self.reviewing = False
            self.page = 0
            self.generation += 1
        elif self.reviewing:
            raise ValueError("Голосование закрыто. Вернуться к выбору может плательщик.")
        elif action == "item" and self.by_item and 0 <= arg < len(self.options):
            if self.options[arg].amount <= 0:
                raise ValueError("Бесплатную позицию делить не нужно.")
            self.claims.setdefault(arg, set()).symmetric_difference_update({user})
        elif action == "participate" and not self.by_item:
            self.people.symmetric_difference_update({user})
        elif user != self.owner:
            raise ValueError("Управлять расчётом может только плательщик.")
        elif action == "review":
            self.validated_shares()
            self.reviewing = True
            self.page = 0
            self.generation += 1
        elif action == "person" and not self.by_item and arg in names:
            self.people.symmetric_difference_update({arg})
        elif action == "mode" and self.can_assign:
            if self.by_item:
                self.people = set(self.shares())
            self.by_item = not self.by_item
            self.page = 0
            self.generation += 1
        else:
            raise ValueError("Кнопка устарела.")
        self.revision += 1

    def gap_hint(self, delta):
        if delta > 0:
            return "Проверьте скидки и повторяющиеся строки."
        if not self.skipped:
            return "Сверьте количество и проверьте, все ли позиции на месте."
        labels = [f"«{name[:36]}»" for name in self.skipped[:3]]
        if len(self.skipped) > 3:
            labels.append(f"ещё {len(self.skipped) - 3}")
        return "Возможные пропуски — " + ", ".join(labels) + "."

    def receipt_checks(self):
        """Refer to the original row numbers, even when a quantity expands into portions."""
        lines = []
        if self.discount:
            lines.append(f"Скидка или бонусы · −{money(self.discount, self.currency)}. "
                         "При делении по позициям вычет распределяется пропорционально их стоимости.")
            if not self.shared_to:
                lines.append("Для /item укажите сумму строки до общей скидки.")
        if self.total:
            source = "QR" if self.receipt.qr_total else "текст"
            if self.total != self.receipt.effective_total:
                source = "вручную"
                if self.private:
                    lines.append(f"Исправленный итог · {money(self.total)}")
            delta = self.subtotal - self.total
            if delta:
                direction = "больше" if delta > 0 else "меньше"
                lines.append(f"⚠ Сумма позиций {direction} итога ({source}) на {money(abs(delta), self.currency)}.")
                lines.append(self.gap_hint(delta))
            elif self.private:
                lines.append(f"Сумма позиций совпадает с итогом ({source}).")
        else:
            lines.append("⚠ Итог не найден. Укажите его командой /total в ответ на это сообщение.")

        suspect = [f"№{i}" for i, item in enumerate(self.items, 1)
                   if item.issue or item.name == "Без названия" or item.amount < 0]
        if suspect:
            more = f" и ещё {len(suspect) - 6}" if len(suspect) > 6 else ""
            lines.append("⚠ Проверьте позиции " + ", ".join(suspect[:6]) + more + ".")
        return lines

    def private_preview(self):
        start = self.page * PAGE
        n = len(self.items)
        lines = [f"Проверка чека · строк {n}"]
        if n > PAGE:
            lines.append(f"Строки {start + 1}–{min(start + PAGE, n)} из {n}")
        for i, item in enumerate(self.items[start:start + PAGE], start + 1):
            lines.append(item_line(i, item, width=100))
        if not n:
            lines.append("Позиции не найдены. Попробуй прислать более чёткое фото.")
        label = "Сумма позиций после вычета" if self.discount else "Сумма позиций"
        lines.extend(["", f"{label} {money(self.subtotal)}"])
        for label, amount in (("Итог из текста", self.receipt.total),
                              ("Итог по фискальному QR", self.receipt.qr_total)):
            lines.append(f"{label} · {money(amount) if amount is not None else 'не найден'}")
        if self.receipt.total and self.receipt.qr_total and self.receipt.total != self.receipt.qr_total:
            lines.append("⚠ Итоги по тексту и QR различаются.")
        lines.extend(self.receipt_checks())
        if not self.shared_to:
            lines += ["", EDIT]
        keyboard, nav = [], []
        if start:
            nav.append(button("← Назад", f"page:{self.revision}:{self.page - 1}"))
        if start + PAGE < n:
            nav.append(button("Далее →", f"page:{self.revision}:{self.page + 1}"))
        if nav:
            keyboard.append(nav)
        if self.rating is None:
            lines.append("\nКак распознан исходный чек? Выбери одну оценку.")
            keyboard += [[button(label, f"rate:{self.revision}:{i}")] for i, label in enumerate(RATINGS)]
        else:
            lines.append(f"\nОценка · {RATINGS[self.rating]}. Посмотреть все — /stats")
        if self.shared_to and self.app_url:
            lines.append(f"\nЧерновик для «{self.shared_to}» готов. Распределите позиции в Collector.")
            keyboard.insert(0, [InlineKeyboardButton("Открыть черновик", url=self.app_url)])
        elif self.shared_to:
            lines.append(f"\nЧек отправлен в «{self.shared_to}». Выбор валюты и правки доступны в группе.")
        elif self.share_enabled:
            if self.can_assign:
                keyboard.insert(0, [button("Разделить с друзьями", f"groups:{self.revision}:0")])
            else:
                lines.append("\nЧтобы разделить чек, исправь расхождение в суммах.")
        keyboard.append([button("Закрыть", f"cancel:{self.revision}:0")])
        return money_text("\n".join(lines)), InlineKeyboardMarkup(keyboard)

    def preview(self, names: dict[int, str]):
        text, keyboard = preview(self, names)
        if self.app_url and not self.private and not self.pending_currency:
            label = "Открыть расход в Collector" if self.expense_name else "Открыть и разделить чек"
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(label, url=self.app_url)],
                                             *keyboard.inline_keyboard])
        return money_text(text), keyboard


class Bot:
    def __init__(self, ledger: Ledger, allowed: set[int], *, group_sharing=False):
        self.ledger = ledger
        self.allowed = allowed
        self.group_sharing = group_sharing
        self.drafts: dict[tuple[int, int], Draft] = {}
        self.lock = asyncio.Lock()
        self.changes = asyncio.Lock()
        self.mini = None
        self.scanner = None
        self.access_version = Counter()

    def forget_chat(self, chat):
        self.access_version[chat] += 1
        if self.mini:
            self.mini.entries = {key: value for key, value in self.mini.entries.items() if key[0] != chat}
        for key in list(self.drafts):
            if key[0] == chat:
                del self.drafts[key]
            else:
                self.drafts[key].destinations.pop(chat, None)

    def scan(self, data: bytes):
        if self.scanner is None:
            from .ocr import Scanner
            self.scanner = Scanner()
        return self.scanner.scan(data)

    def names(self, chat: int) -> dict[int, str]:
        names = self.ledger.members(chat)
        counts = Counter(names.values())
        return {u: n if counts[n] == 1 else f"{n} ({u})" for u, n in names.items()}

    def balance_messages(self, chat: int, prefix: str = "") -> list[str]:
        names = self.names(chat)
        currency = self.ledger.currency(chat)
        lines = [compose(mention(d, names), " → ", mention(c, names), "  ", money(n, currency))
                 for d, c, n in self.ledger.debts(chat)] or ["Долгов нет."]
        if prefix:
            lines[0] = compose(prefix, "\n", lines[0])
        return [compose(*lines[i:i + RESULT_PAGE], sep="\n") for i in range(0, len(lines), RESULT_PAGE)]

    def accept(self, update):
        chat, user = update.effective_chat, update.effective_user
        return chat and user and not user.is_bot and chat.id in self.allowed

    async def remember_sender(self, update, context):
        if self.accept(update) and not update.message.sender_chat:
            user = update.effective_user
            self.ledger.join(update.effective_chat.id, user.id, display_name(user))

    def queue_scan(self, update, context, media):
        chat, user = update.effective_chat.id, update.effective_user
        ticket = self.mini.start_here(chat, user.id, entry="scanning")
        context.application.create_task(
            self.scan_for_app(chat, user, update.message, media, self.access_version[chat], ticket), update=update)

    async def scan_for_app(self, chat, user, msg, media, version, ticket):
        """An explicit /check imports a photo. Never post progress or errors to the group."""
        def active():
            return self.mini.enabled(chat) and self.access_version[chat] == version

        try:
            if (media.file_size or 0) > 10 * 1024 * 1024:
                raise ValueError("Photo too large")
            async with self.lock:
                if not active():
                    return
                f = await media.get_file()
                data = bytes(await f.download_as_bytearray())
                receipt = await asyncio.to_thread(self.scan, data)
        except Exception as exc:
            logging.warning("Receipt scan failed (%s)", type(exc).__name__)
            if active():
                self.mini.start_here(chat, user.id, entry="check", ticket=ticket,
                                     notice="Не удалось прочитать чек. Загрузите чёткое фото до 10 МБ.")
            return
        async with self.changes:
            if not active():
                return
            self.ledger.join(chat, user.id, display_name(user))
            token = hashlib.sha256(receipt.receipt_id.encode() if receipt.receipt_id else data).hexdigest()
            draft = Draft(user.id, token, receipt, photo_file_id=media.file_id, thread_id=topic_id(msg))
            prepare_currency(draft, self.ledger.currency(chat), message_time(msg))
            self.mini.stage_from_chat(chat, draft, ticket=ticket)

    async def queue_photo(self, update, context):
        if not self.accept(update):
            return
        msg, chat = update.message, update.effective_chat.id
        if self.mini and self.mini.enabled(chat):
            caption = (msg.caption or "").lower().strip()
            if not msg.sender_chat and caption in ("/check", f"/check@{context.bot.username.lower()}"):
                media = msg.photo[-1] if msg.photo else msg.document
                self.queue_scan(update, context, media)
            return
        context.application.create_task(self.photo(update, context), update=update)

    async def photo(self, update, context):
        if not self.accept(update):
            return
        msg, chat, user = update.message, update.effective_chat.id, update.effective_user
        reply = msg.reply_to_message
        if msg.chat.type != "private" and not (
            (reply and reply.from_user and reply.from_user.id == context.bot.id)
            or (msg.caption or "").lower().strip() in ("/check", f"/check@{context.bot.username.lower()}")
        ):
            return
        track = partial(track_bill, self.ledger, context.bot, chat, msg, user.id, "check")
        version = self.access_version[chat]

        def connected():
            return self.accept(update) and version == self.access_version[chat]

        media = msg.photo[-1] if msg.photo else msg.document
        if media.file_size and media.file_size > 10 * 1024 * 1024:
            notice = await msg.reply_text("Отправь фото до 10 МБ.")
            if connected():
                await track(notice.message_id)
            return
        status = await msg.reply_text("Читаю чек…")
        if not connected():
            return
        await track(status.message_id, draft=True, lifetime=DRAFT_TTL)
        try:
            async with self.lock:
                if not connected():
                    return
                f = await media.get_file()
                data = bytes(await f.download_as_bytearray())
                receipt = await asyncio.to_thread(self.scan, data)
        except Exception as exc:
            logging.warning("Receipt scan failed (%s)", type(exc).__name__)
            if connected():
                await track(status.message_id)
                if connected():
                    await status.edit_text("Не удалось прочитать фото. Попробуй более чёткий снимок JPEG/PNG.")
            return
        if not connected():
            return
        private = msg.chat.type == "private"
        if private:
            # A personal OCR review is useful on its own, even without a group expense.
            self.ledger.forget_bills(context.bot.id, chat, [status.message_id])
        else:
            self.ledger.join(chat, user.id, display_name(user))
        token = hashlib.sha256(receipt.receipt_id.encode() if receipt.receipt_id else data).hexdigest()
        draft = Draft(user.id, token, receipt, private=private, share_enabled=private and self.group_sharing)
        draft.occurred_at = message_time(msg)
        if not private:
            prepare_currency(draft, self.ledger.currency(chat), draft.occurred_at)
        self.drafts[chat, status.message_id] = draft
        text, keyboard = draft.private_preview() if private else draft.preview(self.names(chat))
        await send_text(status.edit_text, text, reply_markup=keyboard)

    @staticmethod
    def expense_button():
        return InlineKeyboardMarkup([[button("＋ Добавить расход", "expense:0:0")]])

    async def ask_expense(self, msg, user, track, *, from_button=False, error=None):
        text = error or "Укажи сумму и назначение расхода. Например, 1 200,50 Такси до дома"
        text += "\n\nОтветь на это сообщение в течение 2 минут."
        # A button has no user message to quote, and the original command can be deleted.
        username = getattr(user, "username", None)
        name = f"@{username}" if username else mention(user.id, {user.id: display_name(user)})
        text = compose(name, "\n", text)
        prompt = await send_text(msg.reply_text, text, do_quote=not from_button,
                                 reply_markup=ForceReply(selective=True,
                                                         input_field_placeholder="1 200,50 Такси до дома"))
        await track(prompt.message_id, expense_prompt=True)

    async def expense_reply(self, update, context):
        msg, user, chat = update.message, update.effective_user, update.effective_chat.id
        reply = msg.reply_to_message
        if self.mini and self.mini.enabled(chat):
            return  # Do not consume replies to legacy expense prompts.
        if (not self.accept(update) or msg.sender_chat or not reply or not reply.from_user
                or reply.from_user.id != context.bot.id or msg.text.lstrip().startswith("/")):
            return
        # A concurrent Mini App settings change must not change currency between
        # rendering a new prompt and registering it in self.drafts.
        async with self.changes:
            if not self.accept(update) or not self.ledger.accepts_expense_reply(
                    context.bot.id, chat, topic_id(msg) or 0, user.id, reply.message_id):
                return
            track = partial(track_bill, self.ledger, context.bot, chat, msg, user.id, "expense")
            await self.expense(msg, user, msg.text.split(), track, from_reply=True)

    async def expense(self, msg, user, args, track, *, from_reply=False):
        error = None
        if msg.chat.type not in ("group", "supergroup"):
            error = "Отправь команду в подключённой группе, например /expense 1200 Такси."
        elif msg.sender_chat:
            error = "Отправь команду от своего имени, чтобы я знал, кто заплатил."
        if error:
            notice = await msg.reply_text(error)
            await track(notice.message_id)
            return
        if not args:
            await self.ask_expense(msg, user, track)
            return
        try:
            amount, name, scale = parse_expense(args, for_reply=True)
        except ValueError as exc:
            await self.ask_expense(msg, user, track, error=str(exc))
            return
        chat = msg.chat.id
        # A redelivered command is the same expense. Two identical taxi rides are not.
        token = f"expense:{msg.message_id}"
        draft = Draft(user.id, token, Receipt([], amount), expense_name=name,
                      expense_reply_id=msg.message_id if from_reply else None)
        prepare_currency(draft, self.ledger.currency(chat), message_time(msg), input_currency=scale)
        self.ledger.join(chat, user.id, display_name(user))
        text, keyboard = draft.preview(self.names(chat))
        sent = await send_text(msg.reply_text, text, reply_markup=keyboard)
        self.drafts[chat, sent.message_id] = draft
        await track(sent.message_id, draft=True, lifetime=DRAFT_TTL)

    async def app_command(self, command, update, context, respond):
        msg, chat, user = update.message, update.effective_chat.id, update.effective_user
        if command in ("app", "balance", "help", "start"):
            await self.mini.refresh_launch()
            texts = (APP_HELP,) if command in ("help", "start") else ("Collector · Чеки, расходы и баланс группы",)
            if command == "balance":
                texts = self.balance_messages(chat)
            await respond(*texts, reply_markup=self.mini.keyboard(chat))
            return
        if msg.sender_chat:
            return
        self.ledger.join(chat, user.id, display_name(user))
        if command == "check":
            reply = msg.reply_to_message
            if reply and (reply.photo or (reply.document and (reply.document.mime_type or "").startswith("image/"))):
                media = reply.photo[-1] if reply.photo else reply.document
                self.queue_scan(update, context, media)
            else:
                self.mini.start_here(chat, user.id, entry="check")
        elif command == "expense":
            if not context.args:
                self.mini.start_here(chat, user.id, entry="expense")
                return
            try:
                amount, name, scale = parse_expense(context.args, for_reply=True)
            except ValueError as exc:
                self.mini.start_here(chat, user.id, entry="expense", notice=str(exc))
                return
            draft = Draft(user.id, f"expense:{msg.message_id}", Receipt([], amount),
                          expense_name=name, thread_id=topic_id(msg))
            prepare_currency(draft, self.ledger.currency(chat), message_time(msg), input_currency=scale)
            self.mini.stage_from_chat(chat, draft)
        elif command == "paid":
            self.mini.start_here(chat, user.id, entry="balance")
        elif command in ("item", "total"):
            self.mini.start_here(chat, user.id, entry="check", notice="Откройте черновик и исправьте чек в Collector.")

    async def command(self, update, context):
        async with self.changes:
            await self.handle_command(update, context)
        if self.accept(update):
            await delete_user_command(update, context)

    async def handle_command(self, update, context):
        msg, chat, user = update.message, update.effective_chat.id, update.effective_user
        command = msg.text.split()[0].split("@")[0][1:].lower()
        respond = partial(reply_to_command, self.ledger, update, context, command)
        if command == "id":
            await respond(str(chat))
            return
        if not self.accept(update):
            if command == "start":
                await respond(
                    "Чат ещё не подключён. Узнай его номер через /id и попроси владельца "
                    "бота добавить номер в ALLOWED_CHAT_IDS и перезапустить бота."
                )
            return
        if self.mini and self.mini.enabled(chat) and command not in ("remind", "stats"):
            await self.app_command(command, update, context, respond)
            return
        args = context.args
        track = partial(track_bill, self.ledger, context.bot, chat, msg, user.id, command)
        if command == "app":
            await respond("Откройте /app в подключённой группе с миниаппом.")
        elif command == "expense":
            await self.expense(msg, user, args, track)
        elif command == "stats":
            if msg.chat.type != "private":
                await respond("Статистика распознавания доступна в личном чате.")
                return
            counts = self.ledger.stats(chat)
            lines = [f"Оценено распознаваний · {sum(counts.values())}"]
            lines += [f"{label} · {counts.get(i, 0)}" for i, label in enumerate(RATINGS)]
            await respond("\n".join(lines))
        elif msg.chat.type == "private" and command in ("join", "balance", "paid", "remind"):
            await respond(PRIVATE_HELP)
        elif command == "join":
            self.ledger.join(chat, user.id, display_name(user))
            await respond("Готово. В открытом расчёте нажми «Обновить».")
        elif command == "check":
            prompt = await msg.reply_text("Пришли фото чека в ответ.", do_quote=True,
                                          reply_markup=ForceReply(selective=True))
            await track(prompt.message_id, lifetime=PHOTO_PROMPT_TTL)
        elif command == "balance":
            await respond(*self.balance_messages(chat), reply_markup=self.expense_button())
        elif command == "paid":
            version = self.ledger.version(chat)
            names = self.names(chat)
            currency = self.ledger.currency(chat)
            rows = [[button(f"Получено от {names[d]} · {money(n, currency)}", f"paid:{version}:{d}:{user.id}")]
                    for d, c, n in self.ledger.debts(chat) if c == user.id]
            if rows:
                await respond("Подтверди только полученный перевод целиком.",
                              reply_markup=InlineKeyboardMarkup(rows))
            else:
                await respond("Тебе никто не должен.")
        elif command == "remind":
            if args not in (["on"], ["off"]):
                await respond("/remind on или /remind off")
                return
            if msg.chat.type != "private":
                admins = await msg.chat.get_administrators()
                if not any(a.user.id == user.id for a in admins):
                    await respond("Напоминания настраивает администратор группы.")
                    return
            enabled = args == ["on"]
            self.ledger.reminders(chat, enabled)
            await respond("Напомню в воскресенье в 18:00 МСК." if enabled else "Напоминания отключены.")
        elif command in ("total", "item"):
            reply = msg.reply_to_message
            draft = self.drafts.get((chat, reply.message_id)) if reply else None
            if not draft or draft.expires < monotonic() or draft.owner != user.id:
                await respond("Ответь на свой открытый черновик.\n" + EDIT)
                return
            try:
                draft.correct(command, args)
            except ValueError as exc:
                await respond(str(exc))
                return
            text, keyboard = draft.private_preview() if draft.private else draft.preview(self.names(chat))
            await send_text(reply.edit_text, text, reply_markup=keyboard)
            await respond()  # Clear previous validation errors, never the edited bill.
        else:
            if self.group_sharing and msg.chat.type == "private":
                await respond(PRIVATE_HELP + "\n\nПосле проверки нажми «Разделить с друзьями».",
                              reply_markup=InlineKeyboardMarkup([[self.connect_button(context)]]))
            elif msg.chat.type == "private":
                await respond(PRIVATE_HELP)
            else:
                await respond(HELP, reply_markup=self.expense_button())

    @staticmethod
    def connect_button(context):
        return InlineKeyboardButton("Подключить группу",
                                    url=f"https://t.me/{context.bot.username}?startgroup=split")

    async def choose_group(self, draft, context):
        draft.destinations.clear()
        draft.revision += 1
        keyboard = []
        for chat in sorted(c for c in self.allowed if c < 0):
            try:
                group = await context.bot.get_chat(chat)
            except TelegramError:
                continue
            title = " ".join((group.title or str(chat)).split())[:42]
            draft.destinations[chat] = title
        counts = Counter(draft.destinations.values())
        for chat, title in draft.destinations.items():
            label = title if counts[title] == 1 else f"{title} ({chat})"
            verb = "Создать черновик для" if self.mini else "Отправить в"
            keyboard.append([button(f"{verb} «{label}»", f"share:{draft.revision}:{-chat}")])
        keyboard += [[self.connect_button(context)],
                     [button("Обновить список", f"groups:{draft.revision}:0"),
                      button("К чеку", f"back:{draft.revision}:0")]]
        prompt = (f"Чек на {money(draft.total).rsplit(' ', 1)[0]}. Куда отправить чек?\n"
                  "Валюту можно будет выбрать в группе. Участники увидят позиции, суммы и имя плательщика. "
                  "Фото останется в личке.\n"
                  "Если группы нет, подключи её и обнови список.")
        if self.mini:
            prompt = (f"Чек на {money(draft.total).rsplit(' ', 1)[0]}. Выберите группу для расчёта. "
                      "Черновик видите только вы. В группу придёт итог после подтверждения в Collector.")
        return money_text(prompt), InlineKeyboardMarkup(keyboard)

    async def share(self, draft, chat, user, context):
        """Publish only a checked list after an explicit destination choice."""
        if chat not in draft.destinations or chat not in self.allowed or chat >= 0:
            raise ValueError("Сначала выбери подключённую группу.")
        group = Draft(user.id, draft.token, Receipt(list(draft.items), draft.total, discount=draft.discount))
        prepare_currency(group, self.ledger.currency(chat), draft.occurred_at)
        if self.mini and self.mini.enabled(chat):
            mid, _ = self.mini.stage(chat, group)
            self.ledger.join(chat, user.id, display_name(user))
            draft.app_url = self.drafts[chat, mid].app_url
            draft.shared_to = draft.destinations[chat]
            draft.destinations.clear()
            draft.revision += 1
            return
        payer = display_name(user)
        text, keyboard = group.preview({user.id: payer})
        message = await send_text(context.bot.send_message, text, chat_id=chat, reply_markup=keyboard)
        self.ledger.join(chat, user.id, payer)
        self.drafts[chat, message.message_id] = group
        draft.shared_to = draft.destinations[chat]
        draft.destinations.clear()
        draft.revision += 1
        await track_bill(self.ledger, context.bot, chat, message, user.id, "check",
                         message.message_id, draft=True, lifetime=DRAFT_TTL)

    async def publish(self, query, context, key, text, keyboard=None, *, notice=None):
        # A stale callback acknowledgement must not hide a successful change.
        with suppress(TelegramError):
            await query.answer(notice)
        options = {"reply_markup": keyboard} if keyboard is not None else {}
        try:
            await send_text(query.edit_message_text, text, **options)
        except TelegramError:
            message = await send_text(context.bot.send_message, text, chat_id=key[0],
                                      message_thread_id=topic_id(query.message), **options)
            if keyboard is not None and key in self.drafts:
                draft = self.drafts.pop(key)
                self.drafts[key[0], message.message_id] = draft
                if not draft.private:
                    track = partial(track_bill, self.ledger, context.bot, key[0], query.message,
                                    draft.owner, "expense" if draft.expense_name else "check", replaces=key[1])
                    await track(key[1])
                    await track(message.message_id, draft=True,
                                lifetime=max(0, int(draft.expires - monotonic())))
            return message

    async def close_without_debt(self, query, context, key, draft, text):
        track = partial(track_bill, self.ledger, context.bot, key[0], query.message,
                        draft.owner, "expense" if draft.expense_name else "check", replaces=key[1])
        await track(key[1])
        replacement = await self.publish(query, context, key, text)
        if replacement:
            await track(replacement.message_id)

    async def publish_result(self, query, context, key, messages, *, paid=False):
        first = await self.publish(query, context, key, messages[0])
        extra_ids = [first.message_id] if first else []
        try:
            for text in messages[1:]:
                sent = await send_text(context.bot.send_message, text, chat_id=key[0],
                                       message_thread_id=topic_id(query.message))
                extra_ids.append(sent.message_id)
        finally:
            if paid and extra_ids:
                # The original /paid prompt is already tracked, including when edited in place.
                scope = context.bot.id, key[0], topic_id(query.message) or 0, "paid"
                self.ledger.remember_replies(scope, extra_ids)

    def finish(self, key, user, bot_id, action, *, from_app=False):
        """One commit path for both Telegram buttons and the web UI, with no awaits."""
        chat, message = key
        draft = self.drafts.get(key)
        if (not draft or draft.private or draft.expires <= monotonic() or chat not in self.allowed
                or action not in ("save", "cancel")):
            raise ValueError("Этот расчёт уже закрыт.")
        if user != draft.owner:
            raise ValueError("Доступно только плательщику.")
        kind = "Расход" if draft.expense_name else "Чек"
        notice = f"{kind} отменён."
        if action == "save":
            if not from_app and not draft.reviewing:
                raise ValueError("Сначала подведи итог и проверь доли.")
            if draft.group_currency != self.ledger.currency(chat):
                raise ValueError("Валюта группы изменилась. Создай расчёт заново.")
            draft.validated_shares()
            shares = debt_shares(draft)
            names = self.names(chat)
            if not draft.has_transfer(shares):
                notice = compose(*summary(draft, names), sep="\n")
            elif self.ledger.record(chat, draft.token, user, shares, bill=None if from_app else (bot_id, message),
                                    title=draft.expense_name, quote=draft.quote, original_total=draft.total):
                del self.drafts[key]
                lines = [f"{kind} учтён", *summary(draft, names), "Все долги — /balance"]
                return True, [money_text(compose(*lines[i:i + RESULT_PAGE], sep="\n"))
                              for i in range(0, len(lines), RESULT_PAGE)]
            else:
                notice = f"Этот {kind.lower()} уже учтён."
        del self.drafts[key]
        return False, [notice]

    async def callback(self, update, context):
        async with self.changes:
            await self._callback(update, context)

    async def _callback(self, update, context):
        query, user = update.callback_query, update.effective_user.id
        if not self.accept(update) or not query.message:
            await query.answer("Этот чат недоступен.")
            return
        chat = update.effective_chat.id
        if self.mini and self.mini.enabled(chat):
            await query.answer("Откройте /app в группе. Все изменения теперь в Collector.")
            return
        key = chat, query.message.message_id
        fields = re.fullmatch(r"([a-z]+):([0-9]+):([0-9]+|[A-Z]{3})(?::([0-9]+))?", query.data or "")
        if not fields or (fields[1] != "currency" and not fields[3].isdigit()):
            await query.answer("Команда устарела.")
            return
        action, rev, value, recipient = fields.groups()
        arg = value if action == "currency" else int(value)
        draft = self.drafts.get(key)
        if query.data == "expense:0:0" and not draft and update.effective_chat.type in ("group", "supergroup"):
            if not query.message.is_accessible:
                await query.answer("Открой /balance заново.")
                return
            await query.answer()
            track = partial(track_bill, self.ledger, context.bot, chat, query.message, user, "expense")
            await self.ask_expense(query.message, update.effective_user, track, from_button=True)
            return
        if action == "paid":
            if (getattr(update.effective_chat, "type", None) == "private" or draft
                    or recipient != str(user) or not self.ledger.settle(chat, arg, user, int(rev))):
                await query.answer("Только получатель может отметить перевод. Проверь /paid.")
                return
            messages = self.balance_messages(chat, "Возврат учтён.")
            await self.publish_result(query, context, key, messages, paid=True)
            return
        if not draft or draft.expires < monotonic():
            await query.answer("Черновик закрыт. Проверь /balance перед повторной отправкой.")
            return
        vote = action in ("item", "participate")
        version = draft.generation if vote else draft.revision
        if version != int(rev) and action != "refresh":
            await query.answer("Расчёт изменился. Проверь его ещё раз.")
            return
        if draft.private:
            if user != draft.owner:
                await query.answer("Это чужой чек.")
                return
            if action == "cancel":
                del self.drafts[key]
                await self.close_without_debt(query, context, key, draft, "Проверка завершена. Твои оценки — /stats")
                return
            if (action in ("groups", "share", "back") and draft.share_enabled
                    and self.group_sharing and chat == user and draft.can_assign and not draft.shared_to):
                if action == "groups":
                    await self.publish(query, context, key, *await self.choose_group(draft, context))
                    return
                if action == "back":
                    draft.destinations.clear()
                    draft.revision += 1
                else:
                    try:
                        await self.share(draft, -arg, update.effective_user, context)
                    except ValueError as exc:
                        await query.answer(str(exc))
                        return
                    except TelegramError:
                        await query.answer("Не смог подтвердить отправку. Проверь группу и права бота.",
                                           show_alert=True)
                        return
            elif action == "rate" and draft.rating is None and arg < len(RATINGS):
                self.ledger.rate(chat, arg)
                draft.rating = arg
                draft.revision += 1
            elif action == "page" and arg * PAGE < len(draft.items):
                draft.click(action, arg, user, {})
            else:
                await query.answer("Кнопка устарела.")
                return
            await self.publish(query, context, key, *draft.private_preview())
            return
        names = self.names(chat)
        notice = None
        if action in ("save", "cancel"):
            try:
                recorded, messages = self.finish(key, user, context.bot.id, action)
            except ValueError as exc:
                await query.answer(str(exc))
                return
            if recorded:
                await self.publish_result(query, context, key, messages)
                if draft.expense_reply_id is not None:
                    await delete_group_input(context.bot, update.effective_chat, draft.expense_reply_id)
            else:
                await self.close_without_debt(query, context, key, draft, messages[0])
            return
        if action == "currency":
            if user != draft.owner:
                await query.answer("Валюту выбирает плательщик.")
                return
            if not draft.pending_currency or draft.reviewing or recipient or arg not in currency_choices(draft):
                await query.answer("Кнопка устарела.")
                return
            try:
                await select_currency(draft, arg)
            except ValueError as exc:
                await query.answer(str(exc)[:190], show_alert=True)
                return
            if self.drafts.get(key) is not draft or draft.expires <= monotonic() or chat not in self.allowed:
                await query.answer("Черновик закрыт.")
                return
            text, keyboard = draft.preview(self.names(chat))
        elif action == "refresh":
            # Keep current callbacks when the roster has not changed.
            text, keyboard = draft.preview(names)
            if query.message.text == text and query.message.reply_markup == keyboard:
                await query.answer("Список уже актуален.")
                return
        else:
            try:
                draft.click(action, arg, user, names)
            except ValueError as exc:
                await query.answer(str(exc))
                return
            if vote:
                self.ledger.join(chat, user, display_name(update.effective_user))
                names = self.names(chat)
                if action == "item":
                    selected = user in draft.claims[arg]
                    notice = "Выбрано" if selected else "Выбор снят"
                    notice += f" · твоя сумма {money(debt_shares(draft).get(user, 0), draft.group_currency)}"
                else:
                    notice = "Ты участвуешь" if user in draft.people else "Ты больше не участвуешь"
            text, keyboard = draft.preview(names)
        await self.publish(query, context, key, text, keyboard, notice=notice)

    async def remind(self, context):
        for chat in self.ledger.scheduled():
            if chat in self.allowed and self.ledger.debts(chat):
                try:
                    for text in self.balance_messages(chat, "Остались переводы"):
                        await send_text(context.bot.send_message, text, chat_id=chat)
                except TelegramError:
                    logging.warning("Could not send reminder")

    async def expire(self, context):
        if self.mini:
            self.mini.entries = {key: value for key, value in self.mini.entries.items() if value[0] > monotonic()}
        self.drafts = {k: v for k, v in self.drafts.items() if v.expires > monotonic()}
        due = defaultdict(list)
        for chat, mid in self.ledger.due_bills(context.bot.id):
            if chat in self.allowed and (chat, mid) not in self.drafts:
                due[chat].append(mid)
        for chat, messages in due.items():
            if chat in self.allowed:
                await delete_bills(self.ledger, context.bot, chat, messages)


def build_app(token: str, ledger: Ledger, allowed: set[int], *, client=None, group_sharing=False):
    defaults = Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True))
    builder = Application.builder()
    if client is None:
        builder = builder.token(token).defaults(defaults)
    else:
        builder = builder.bot(client)
    app = builder.build()
    bot = Bot(ledger, allowed, group_sharing=group_sharing)
    app.bot_data["receipt_bot"] = bot
    commands = ["start", "help", "app", "check", "expense", "join", "balance", "paid",
                "total", "item", "remind", "id", "stats"]
    normal = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler(commands, bot.command, filters=normal))
    app.add_handler(CallbackQueryHandler(bot.callback))
    expense_reply = normal & filters.ChatType.GROUPS & filters.REPLY & filters.TEXT & ~filters.COMMAND
    app.add_handler(MessageHandler(expense_reply, bot.expense_reply))
    # Keep handling commands while the background OCR worker serializes scans.
    app.add_handler(MessageHandler(normal & (filters.PHOTO | filters.Document.IMAGE), bot.queue_photo))
    # A separate handler group also sees ordinary photos ignored by the scanner.
    ordinary = normal & filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL & ~filters.COMMAND
    app.add_handler(MessageHandler(ordinary, bot.remember_sender), group=1)
    app.job_queue.run_daily(bot.remind, time(18, tzinfo=ZoneInfo("Europe/Moscow")), days=(0,))
    app.job_queue.run_repeating(bot.expire, interval=30)
    return app


def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Задай BOT_TOKEN в переменных окружения.")
    allowed = {int(s) for s in os.getenv("ALLOWED_CHAT_IDS", "").split(",") if s.strip()}
    ledger = Ledger(os.getenv("DB_PATH", "data/ledger.sqlite3"))
    try:
        app = build_app(token, ledger, allowed)
        app.run_polling(allowed_updates=["message", "callback_query"])
    except InvalidToken:
        raise SystemExit("Telegram отклонил BOT_TOKEN.") from None
    finally:
        ledger.db.close()


if __name__ == "__main__":
    main()
