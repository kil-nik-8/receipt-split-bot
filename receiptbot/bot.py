"""Telegram interface. Only a confirmed split can change the ledger."""

import asyncio
import hashlib
import logging
import os
import re
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import time
from time import monotonic
from zoneinfo import ZoneInfo

from telegram import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, Defaults, MessageHandler, filters

from .ledger import Ledger, split
from .types import Item, Receipt, money

PAGE = 8
HELP = """Пришли фото одного чека или файл JPEG/PNG. В группе отправь его ответом на сообщение бота.
Плательщик — автор фото. Каждый участник один раз пишет /join в этой группе.
После проверки выбери участников и способ деления. Пока ты не подтвердишь, долги не изменятся.

/check — запросить фото
/balance — кто кому должен
/paid — отметить полученный перевод
/remind on или /remind off — напоминания в группе
/id — номер чата"""
EDIT = """Исправления отправляй ответом на черновик.
/total 1200,50 — заменить итог
/item 2 300 Чай — исправить строку
/item 2 0 — удалить строку
/item + 200 Сок — добавить позицию"""
PRIVATE_HELP = """Пришли фото одного чека или файл JPEG/PNG. Я покажу позиции, цены и расхождение с итогом.
В личном чате можно проверить распознавание без записи долгов. Кнопками оцени исходный результат.
/stats — твои оценки распознавания

""" + EDIT
RATINGS = ("Всё верно", "Ошибка в позициях", "Ошибка итога")


def parse_amount(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,8}([.,][0-9]{1,2})?", value):
        raise ValueError("Укажи рубли без пробелов, например 250,50.")
    rub, _, kop = value.replace(",", ".").partition(".")
    return int(rub) * 100 + int(kop.ljust(2, "0"))


def button(label: str, data: str):
    return InlineKeyboardButton(label, callback_data=data)


@dataclass
class Draft:
    owner: int
    token: str
    receipt: Receipt
    people: set[int] = field(default_factory=set)
    claims: dict[int, set[int]] = field(default_factory=dict)
    by_item: bool = False
    page: int = 0
    revision: int = 0
    expires: float = field(default_factory=lambda: monotonic() + 86400)
    private: bool = False
    rating: int | None = None

    def __post_init__(self):
        self.items = list(self.receipt.items)
        self.total = self.receipt.effective_total
        if self.total is not None and self.total <= 0:
            self.total = None
        self.people.add(self.owner)

    @property
    def subtotal(self):
        return sum(item.amount for item in self.items)

    @property
    def can_assign(self):
        return (self.total is not None and self.subtotal == self.total
                and all(i.amount >= 0 for i in self.items))

    def shares(self) -> dict[int, int]:
        if not self.by_item:
            return split(self.total, self.people)
        if not self.can_assign:
            raise ValueError("Сверь итог и позиции.")
        # Round once per group. Otherwise the same person gets every odd kopeck.
        groups = Counter()
        for i, item in enumerate(self.items):
            if item.amount == 0:
                continue
            groups[frozenset(self.claims.get(i) or self.people)] += item.amount
        result = dict.fromkeys(self.people, 0)
        for group, cost in groups.items():
            for user, amount in split(cost, group).items():
                result[user] += amount
        return result

    def correct(self, command: str, args: list[str]):
        if command == "total" and len(args) == 1:
            total = parse_amount(args[0])
            if not total:
                raise ValueError("Итог должен быть больше нуля.")
            self.total = total
        elif command == "item" and len(args) >= 2:
            index, price, *words = args
            if (price.isdigit() and words
                    and re.fullmatch(r"[0-9]{3}([.,][0-9]{1,2})?", words[0])):
                raise ValueError("Укажи сумму без пробелов, например /item + 1000 Рис.")
            amount = parse_amount(price)
            name = " ".join(words)[:80]
            if index == "+" and name and amount:
                self.items.append(Item(name, amount))
            elif re.fullmatch("[0-9]{1,4}", index) and 1 <= int(index) <= len(self.items):
                i = int(index) - 1
                if amount:
                    self.items[i] = Item(name or self.items[i].name, amount)
                else:
                    self.items.pop(i)
            else:
                raise ValueError(EDIT)
            # Changing or deleting a row can invalidate the existing assignments.
            self.claims.clear()
            self.by_item = False
            row = len(self.items) - 1 if index == "+" else min(int(index) - 1, len(self.items) - 1)
            self.page = max(0, row) // PAGE if self.private else 0
        else:
            raise ValueError(EDIT)
        if not self.can_assign:
            self.by_item = False
        self.revision += 1

    def click(self, action: str, arg: int, user: int, names: dict[int, str]):
        if action == "item" and self.by_item and 0 <= arg < len(self.items):
            if self.items[arg].amount == 0:
                raise ValueError("Бесплатную позицию делить не нужно.")
            if user not in self.people:
                raise ValueError("Попроси плательщика добавить тебя к чеку.")
            self.claims.setdefault(arg, set()).symmetric_difference_update({user})
        elif action == "page" and 0 <= arg * PAGE < len(self.items):
            self.page = arg
        elif user != self.owner:
            raise ValueError("Управлять чеком может только плательщик.")
        elif action == "person" and arg in names:
            self.people.symmetric_difference_update({arg})
            for users in self.claims.values():
                users.discard(arg)
        elif action == "mode" and self.can_assign:
            self.by_item = not self.by_item
        else:
            raise ValueError("Кнопка устарела.")
        self.revision += 1

    def private_preview(self):
        start = self.page * PAGE
        n = len(self.items)
        lines = [f"Проверка чека · строк {n}"]
        if n > PAGE:
            lines.append(f"Строки {start + 1}–{min(start + PAGE, n)} из {n}")
        for i, item in enumerate(self.items[start:start + PAGE], start + 1):
            lines.append(f"{i}. {' '.join(item.name.split())[:180]} · {item.display_price()}")
        if not n:
            lines.append("Позиции не найдены. Попробуй прислать более чёткое фото.")
        lines.extend(["", f"Сумма позиций {money(self.subtotal)}"])
        for label, amount in (("Итог из текста", self.receipt.total),
                              ("Итог по фискальному QR", self.receipt.qr_total)):
            lines.append(f"{label} · {money(amount) if amount is not None else 'не найден'}")
        if self.receipt.total and self.receipt.qr_total and self.receipt.total != self.receipt.qr_total:
            lines.append("⚠ Итоги по тексту и QR различаются.")
        if self.total:
            source = "QR" if self.receipt.qr_total else "текст"
            if self.total != self.receipt.effective_total:
                source = "вручную"
                lines.append(f"Исправленный итог · {money(self.total)}")
            delta = self.subtotal - self.total
            if delta:
                direction = "больше" if delta > 0 else "меньше"
                lines.append(f"⚠ Сумма позиций {direction} итога ({source}) на {money(abs(delta))}.")
            elif n:
                lines.append(f"Сумма позиций совпадает с итогом ({source}).")
        else:
            lines.append("Укажи итог командой /total в ответ на это сообщение.")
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
        keyboard.append([button("Закрыть", f"cancel:{self.revision}:0")])
        return "\n".join(lines), InlineKeyboardMarkup(keyboard)

    def preview(self, names: dict[int, str]):
        def key(label, action, arg=0):
            return button(label, f"{action}:{self.revision}:{arg}")

        lines = [f"Черновик · платит {names[self.owner]}"]
        keyboard = []
        start = self.page * PAGE
        claims = []
        for i, item in enumerate(self.items[start:start + PAGE], start):
            text = f"{i + 1}. {' '.join(item.name.split())[:55]} · {item.display_price()}"
            if self.by_item and item.amount > 0:
                users = self.claims.get(i, set())
                text += " · " + (", ".join(names[u] for u in sorted(users))[:90] or "всем")
                claims.append(key(str(i + 1), "item", i))
            lines.append(text)
        if not self.items:
            lines.append("Позиции не найдены. Проверь итог или пришли более чёткое фото.")
        lines.append(f"Сумма позиций {money(self.subtotal)}")
        lines.append(f"К оплате {money(self.total) if self.total else '— укажи /total'}")
        if self.receipt.qr_total:
            lines.append("По QR " + money(self.receipt.qr_total))
            if self.receipt.qr_total != self.total:
                lines.append("⚠ Исправленный итог отличается от QR.")
        if self.receipt.total and self.receipt.total != self.total:
            lines.append("⚠ На чеке распознано " + money(self.receipt.total))
        if any(i.amount < 0 for i in self.items):
            lines.append("⚠ Есть отрицательная сумма. Учти скидку в ценах или дели итог поровну.")
        elif not self.can_assign:
            lines.append("⚠ Сверь суммы. Можно делить только итог поровну.")
        else:
            lines.append("Сумма позиций совпала с итогом. Проверь названия и цены.")
        if self.by_item:
            lines.append("Нажимайте номера своих позиций. Платные позиции без отметок делим на всех выбранных.")
            keyboard += [claims[i:i + 4] for i in range(0, len(claims), 4)]
        else:
            lines.append("Поровну между выбранными участниками.")
        nav = []
        if start > 0:
            nav.append(key("← Назад", "page", self.page - 1))
        if start + PAGE < len(self.items):
            nav.append(key(f"Далее · всего {len(self.items)}", "page", self.page + 1))
        if nav:
            keyboard.append(nav)
        shares = self.shares() if self.people and self.total else {}
        summary = " · ".join(f"{names[u]} {money(shares[u])}" for u in sorted(shares))
        if 0 < len(summary) < 1600:
            lines.append(summary)
        buttons = []
        for user, name in names.items():
            label = ("✓ " if user in self.people else "○ ") + name
            if len(summary) >= 1600 and user in shares:
                label += " " + money(shares[user])
            buttons.append(key(label, "person", user))
        keyboard += [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        if len(names) == 1:
            lines.append("Для деления в группе друзьям нужно написать /join, затем нажми «Обновить».")
        if self.can_assign:
            keyboard.append([key("Делить поровну" if self.by_item else "По позициям", "mode")])
        lines.append("Исправить ответом /total или /item. Правка строки сбрасывает выбор позиций.")
        keyboard.append([key("Обновить", "refresh"), key("Отменить", "cancel")])
        if any(u != self.owner and amount for u, amount in shares.items()):
            keyboard.append([key(f"Подтвердить · {money(self.total)}", "save")])
        return "\n".join(lines), InlineKeyboardMarkup(keyboard)


class Bot:
    def __init__(self, ledger: Ledger, allowed: set[int]):
        self.ledger = ledger
        self.allowed = allowed
        self.drafts: dict[tuple[int, int], Draft] = {}
        self.lock = asyncio.Lock()
        self.scanner = None

    def scan(self, data: bytes):
        if self.scanner is None:
            from .ocr import Scanner
            self.scanner = Scanner()
        return self.scanner.scan(data)

    def names(self, chat: int) -> dict[int, str]:
        names = self.ledger.members(chat)
        counts = Counter(names.values())
        return {u: n if counts[n] == 1 else f"{n} ({u})" for u, n in names.items()}

    def balance(self, chat: int) -> str:
        names = self.names(chat)
        return "\n".join(f"{names[d]} → {names[c]}  {money(n)}"
                         for d, c, n in self.ledger.debts(chat)) or "Долгов нет."

    def accept(self, update):
        chat, user = update.effective_chat, update.effective_user
        return chat and user and not user.is_bot and chat.id in self.allowed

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
        media = msg.photo[-1] if msg.photo else msg.document
        if media.file_size and media.file_size > 10 * 1024 * 1024:
            await msg.reply_text("Отправь фото до 10 МБ.")
            return
        status = await msg.reply_text("Читаю чек…")
        try:
            async with self.lock:
                f = await media.get_file()
                data = bytes(await f.download_as_bytearray())
                receipt = await asyncio.to_thread(self.scan, data)
        except Exception as exc:
            logging.warning("Receipt scan failed (%s)", type(exc).__name__)
            await status.edit_text("Не удалось прочитать фото. Попробуй более чёткий снимок JPEG/PNG.")
            return
        private = msg.chat.type == "private"
        token = ""
        if not private:
            self.ledger.join(chat, user.id, " ".join(user.full_name.split())[:24])
            token = hashlib.sha256(receipt.receipt_id.encode() if receipt.receipt_id else data).hexdigest()
        draft = Draft(user.id, token, receipt, private=private)
        self.drafts[chat, status.message_id] = draft
        text, keyboard = draft.private_preview() if private else draft.preview(self.names(chat))
        await status.edit_text(text, reply_markup=keyboard)

    async def command(self, update, context):
        msg, chat, user = update.message, update.effective_chat.id, update.effective_user
        command = msg.text.split()[0].split("@")[0][1:].lower()
        if command == "id":
            await msg.reply_text(str(chat))
            return
        if not self.accept(update):
            if command == "start":
                await msg.reply_text(
                    "Чат ещё не подключён. Узнай его номер через /id и попроси владельца "
                    "бота добавить номер в ALLOWED_CHAT_IDS и перезапустить бота."
                )
            return
        args = context.args
        if command == "stats":
            if msg.chat.type != "private":
                await msg.reply_text("Статистика распознавания доступна в личном чате.")
                return
            counts = self.ledger.stats(chat)
            lines = [f"Оценено распознаваний · {sum(counts.values())}"]
            lines += [f"{label} · {counts.get(i, 0)}" for i, label in enumerate(RATINGS)]
            await msg.reply_text("\n".join(lines))
        elif msg.chat.type == "private" and command in ("join", "balance", "paid", "remind"):
            await msg.reply_text(PRIVATE_HELP)
        elif command == "join":
            self.ledger.join(chat, user.id, " ".join(user.full_name.split())[:24])
            await msg.reply_text("Готово. В открытом чеке нажми «Обновить».")
        elif command == "check":
            await msg.reply_text("Пришли фото чека в ответ.", do_quote=True, reply_markup=ForceReply(selective=True))
        elif command == "balance":
            await msg.reply_text(self.balance(chat))
        elif command == "paid":
            version = self.ledger.version(chat)
            names = self.names(chat)
            rows = [[button(f"Получено от {names[d]} · {money(n)}", f"paid:{version}:{d}:{user.id}")]
                    for d, c, n in self.ledger.debts(chat) if c == user.id]
            if rows:
                await msg.reply_text("Подтверди только полученный перевод целиком.",
                                     reply_markup=InlineKeyboardMarkup(rows))
            else:
                await msg.reply_text("Тебе никто не должен.")
        elif command == "remind":
            if args not in (["on"], ["off"]):
                await msg.reply_text("/remind on или /remind off")
                return
            if msg.chat.type != "private":
                admins = await msg.chat.get_administrators()
                if not any(a.user.id == user.id for a in admins):
                    await msg.reply_text("Напоминания настраивает администратор группы.")
                    return
            enabled = args == ["on"]
            self.ledger.reminders(chat, enabled)
            await msg.reply_text("Напомню в воскресенье в 18:00 МСК." if enabled else "Напоминания отключены.")
        elif command in ("total", "item"):
            reply = msg.reply_to_message
            draft = self.drafts.get((chat, reply.message_id)) if reply else None
            if not draft or draft.expires < monotonic() or draft.owner != user.id:
                await msg.reply_text("Ответь на свой открытый черновик.\n" + EDIT)
                return
            try:
                draft.correct(command, args)
            except ValueError as exc:
                await msg.reply_text(str(exc))
                return
            text, keyboard = draft.private_preview() if draft.private else draft.preview(self.names(chat))
            await reply.edit_text(text, reply_markup=keyboard)
        else:
            await msg.reply_text(PRIVATE_HELP if msg.chat.type == "private" else HELP)

    async def publish(self, query, context, key, text, keyboard=None):
        # A stale callback acknowledgement must not hide a successful change.
        with suppress(TelegramError):
            await query.answer()
        options = {"reply_markup": keyboard} if keyboard is not None else {}
        try:
            await query.edit_message_text(text, **options)
        except TelegramError:
            message = await context.bot.send_message(key[0], text, **options)
            if keyboard is not None and key in self.drafts:
                self.drafts[key[0], message.message_id] = self.drafts.pop(key)

    async def callback(self, update, context):
        query, user = update.callback_query, update.effective_user.id
        if not self.accept(update) or not query.message:
            await query.answer("Этот чат недоступен.")
            return
        chat = update.effective_chat.id
        key = chat, query.message.message_id
        fields = re.fullmatch(r"([a-z]+):([0-9]+):([0-9]+)(?::([0-9]+))?", query.data or "")
        if not fields:
            await query.answer("Команда устарела.")
            return
        action, rev, value, recipient = fields.groups()
        arg = int(value)
        draft = self.drafts.get(key)
        if action == "paid":
            if (getattr(update.effective_chat, "type", None) == "private" or draft
                    or recipient != str(user) or not self.ledger.settle(chat, arg, user, int(rev))):
                await query.answer("Только получатель может отметить перевод. Проверь /paid.")
                return
            await self.publish(query, context, key, "Возврат учтён.\n" + self.balance(chat))
            return
        if not draft or draft.expires < monotonic():
            await query.answer("Черновик закрыт. Пришли чек ещё раз.")
            return
        if draft.revision != int(rev) and action != "refresh":
            await query.answer("Чек изменился. Проверь его ещё раз.")
            return
        if draft.private:
            if user != draft.owner:
                await query.answer("Это чужой чек.")
                return
            if action == "cancel":
                del self.drafts[key]
                await self.publish(query, context, key, "Проверка завершена. Твои оценки — /stats")
                return
            if action == "rate" and draft.rating is None and arg < len(RATINGS):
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
        if action in ("save", "cancel"):
            if user != draft.owner:
                await query.answer("Доступно только плательщику.")
                return
            result = "Чек отменён."
            if action == "save":
                if not draft.total or not draft.people - {user}:
                    await query.answer("Укажи сумму и участников.")
                    return
                shares = draft.shares()
                if not any(u != user and amount for u, amount in shares.items()):
                    await query.answer("Другие участники ничего не должны.")
                    return
                if self.ledger.record(chat, draft.token, user, shares):
                    result = f"Чек учтён · {money(draft.total)}. Платит {names[user]}.\n"
                    result += "\n".join(f"{names[u]} · {money(n)}" for u, n in shares.items())
                    result += "\nПосмотреть долги — /balance"
                else:
                    result = "Этот чек уже учтён."
            del self.drafts[key]
            await self.publish(query, context, key, result)
            return
        if action == "refresh":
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
            text, keyboard = draft.preview(names)
        await self.publish(query, context, key, text, keyboard)

    async def remind(self, context):
        for chat in self.ledger.scheduled():
            if chat in self.allowed and self.ledger.debts(chat):
                try:
                    await context.bot.send_message(chat, "Остались переводы\n" + self.balance(chat))
                except TelegramError:
                    logging.warning("Could not send reminder")

    async def expire(self, context):
        self.drafts = {k: v for k, v in self.drafts.items() if v.expires > monotonic()}


def build_app(token: str, ledger: Ledger, allowed: set[int], *, client=None):
    defaults = Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True))
    builder = Application.builder()
    if client is None:
        builder = builder.token(token).defaults(defaults)
    else:
        builder = builder.bot(client)
    app = builder.build()
    bot = Bot(ledger, allowed)
    commands = ["start", "help", "check", "join", "balance", "paid", "total", "item", "remind", "id", "stats"]
    normal = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler(commands, bot.command, filters=normal))
    app.add_handler(CallbackQueryHandler(bot.callback))
    # Keep handling commands while the background OCR worker serializes scans.
    app.add_handler(MessageHandler(normal & (filters.PHOTO | filters.Document.IMAGE), bot.photo, block=False))
    app.job_queue.run_daily(bot.remind, time(18, tzinfo=ZoneInfo("Europe/Moscow")), days=(0,))
    app.job_queue.run_repeating(bot.expire, interval=3600)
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
