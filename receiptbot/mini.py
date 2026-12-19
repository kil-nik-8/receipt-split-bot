"""Collector transport. Run inside the single polling process, behind TLS on nginx."""
import asyncio
import hashlib
import json
import re
import secrets
from contextlib import suppress
from functools import partial
from time import monotonic
from urllib.parse import urlsplit

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import BadRequest, TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler, filters

from . import mini_logic
from .bot import Draft, display_name
from .mentions import send_text
from .mini_auth import Denied, identity
from .replies import DRAFT_TTL, delete_group_input, track_bill

MAX_PHOTO = 10 * 1024 * 1024
MAX_JSON = 96 * 1024
BUSY = "Распознаю другой чек. Попробуйте чуть позже."
STALE = "Расчёт уже изменился или закрыт. Проверьте обновлённые данные."


class Problem(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class Mini:
    def __init__(self, application, url, chat):
        self.bot = application.bot_data["receipt_bot"]
        self.tg = application.bot
        self.url = url.rstrip("/")
        parsed = urlsplit(self.url)
        if (chat >= 0 or parsed.scheme != "https" or not parsed.hostname or parsed.username
                or self.url != "https://" + parsed.netloc):
            raise ValueError("Укажите группу и HTTPS-адрес без пути.")
        self.chat = chat
        self.title = "Группа"
        self.main = getattr(getattr(self.tg, "bot", None), "has_main_web_app", False) is True
        self.downloads = asyncio.Semaphore(2)

    def enabled(self, chat):
        return chat == self.chat and chat in self.bot.allowed

    async def refresh_launch(self):
        # BotFather settings can change while the polling process is running.
        with suppress(TelegramError):
            self.main = getattr(await self.tg.get_me(), "has_main_web_app", False) is True

    def link(self, view):
        parameter = "startapp" if self.main else "start"
        return f"https://t.me/{self.tg.username}?{parameter}={view}"

    def attach(self, draft):
        draft.app_url = self.link("receipt_" + secrets.token_urlsafe(12))

    def keyboard(self):
        return InlineKeyboardMarkup([[InlineKeyboardButton("Открыть Collector", url=self.link("collector"))]])

    def check_access(self, version):
        if not self.enabled(self.chat) or version != self.bot.access_version[self.chat]:
            raise Denied

    async def member(self, uid, version):
        self.check_access(version)
        try:
            member = await self.tg.get_chat_member(chat_id=self.chat, user_id=uid)
        except BadRequest:
            raise Denied from None
        self.check_access(version)
        if (member.user.id != uid or member.user.is_bot or
                not (member.status in ("creator", "administrator", "member") or
                     (member.status == "restricted" and member.is_member))):
            raise Denied
        return member.user

    async def private_start(self, update, context):
        if len(context.args) != 1 or not re.fullmatch(r"collector|receipt_[A-Za-z0-9_-]{16}", context.args[0]):
            return
        user = update.effective_user
        if not user or user.is_bot or update.effective_chat.id != user.id:
            return
        try:
            await self.member(user.id, self.bot.access_version[self.chat])
        except (Denied, TelegramError):
            await update.message.reply_text("Не удалось подтвердить участие в подключённой группе.")
        else:
            app = WebAppInfo(url=self.url + "/?launch=" + context.args[0])
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Открыть Collector", web_app=app)]])
            await update.message.reply_text("Чеки, расходы и баланс группы", reply_markup=keyboard)
        raise ApplicationHandlerStop

    def web_app(self):
        app = web.Application(client_max_size=MAX_PHOTO + 1)
        for path in ("/api", "/scan", "/photo"):
            app.router.add_post(path, self.handle)
        return app

    async def handle(self, request):
        try:
            return await self.dispatch(request)
        except Denied:
            problem = Problem(403, "Откройте /app заново в подключённой группе Telegram.")
        except Problem as exc:
            problem = exc
        except web.HTTPRequestEntityTooLarge:
            problem = Problem(413, "Слишком большой файл.")
        except TelegramError:
            problem = Problem(503, "Telegram недоступен. Проверьте состояние расчёта в группе.")
        except Exception:
            # Never include the request, Telegram URLs or raw exception in a response.
            problem = Problem(500, "Ошибка сервера. Обновите данные перед повтором.")
        return web.json_response({"error": str(problem)}, status=problem.status)

    async def dispatch(self, request):
        if request.headers.get("Origin") != self.url or request.headers.get("Content-Encoding"):
            raise Denied
        uid, view = identity(request.headers.get("X-Telegram-Init-Data", ""), self.tg.token,
                             request.headers.get("X-Launch", ""))
        version = self.bot.access_version[self.chat]
        person = await self.member(uid, version)
        self.bot.ledger.join(self.chat, uid, display_name(person))
        if request.path == "/scan":
            draft = await self.scan(request, uid, version)
            async with self.bot.changes:
                self.check_access(version)
                focus, notice = await self.create(draft, version)
        else:
            if request.content_type != "application/json":
                raise Problem(400, "Ожидается JSON.")
            try:
                raw = bytearray()
                async for part in request.content.iter_chunked(8192):
                    if len(raw) + len(part) > MAX_JSON:
                        raise Problem(413, "Слишком много данных в запросе.")
                    raw.extend(part)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                raise Problem(400, "Проверьте данные запроса.") from None
            self.check_access(version)
            if request.path == "/photo":
                return await self.photo(data.get("id"), version)
            if data.get("action") == "state":
                focus = next((mid for (chat, mid), d in self.bot.drafts.items()
                              if chat == self.chat and view and d.app_url and d.app_url.endswith("=" + view)), None)
                notice = None
            else:
                async with self.bot.changes:
                    self.check_access(version)
                    try:
                        focus, notice = await self.change(uid, data, version)
                    except ValueError as exc:
                        raise Problem(400, str(exc)) from None
        self.check_access(version)
        result = mini_logic.state(self.bot, self.chat, uid, self.title, focus)
        if notice:
            result["notice"] = notice
        return web.json_response(result)

    def active(self, mid):
        draft = self.bot.drafts.get((self.chat, mid)) if type(mid) is int else None
        if draft is None or draft.private or draft.expires <= monotonic():
            raise Problem(409, STALE)
        return draft

    async def photo(self, mid, version):
        draft = self.active(mid)
        data = draft.photo_data
        if not data and draft.photo_file_id:
            if self.downloads.locked():
                raise Problem(429, "Попробуйте открыть фото чуть позже.")
            async with self.downloads:
                media = await self.tg.get_file(draft.photo_file_id)
                if (media.file_size or 0) > MAX_PHOTO:
                    raise Problem(413, "Фото больше 10 МБ.")
                data = bytes(await media.download_as_bytearray())
                self.check_access(version)
                if self.active(mid) is not draft:
                    raise Problem(409, STALE)
        mime = image_type(data) if data else None
        if not mime:
            raise Problem(404, "Оригинал фото недоступен.")
        return web.Response(body=data, content_type=mime, headers={"Cache-Control": "no-store"})

    async def scan(self, request, uid, version):
        if self.bot.lock.locked():
            raise Problem(429, BUSY)
        async with self.bot.lock:
            raw = await asyncio.wait_for(request.read(), timeout=30)
            if len(raw) > MAX_PHOTO:
                raise Problem(413, "Фото больше 10 МБ.")
            if image_type(raw) != request.content_type:
                raise Problem(400, "Нужно фото JPEG, PNG или WebP.")
            self.check_access(version)
            try:
                receipt = await asyncio.to_thread(self.bot.scan, raw)
            except Exception:
                raise Problem(422, "Не удалось прочитать фото. Попробуйте более чёткий снимок.") from None
        # The group may have been disconnected or the sender may have left during OCR.
        await self.member(uid, version)
        token = hashlib.sha256(receipt.receipt_id.encode() if receipt.receipt_id else raw).hexdigest()
        return Draft(uid, token, receipt, photo_data=raw)

    async def create(self, draft, version):
        chat, ledger = self.chat, self.bot.ledger
        if ledger.db.execute("SELECT 1 FROM events WHERE chat=? AND token=?", (chat, draft.token)).fetchone():
            raise Problem(409, "Этот расчёт уже учтён. Проверьте историю.")
        for (cid, mid), old in self.bot.drafts.items():
            if cid == chat and not old.private and old.token == draft.token and old.expires > monotonic():
                return mid, "Открыт существующий расчёт."
        if draft.photo_data and sum(len(d.photo_data or b"") for d in self.bot.drafts.values()) + len(
                draft.photo_data) > 3 * MAX_PHOTO:
            raise Problem(429, "Завершите открытые чеки или пришлите фото в группу с подписью /check.")
        self.attach(draft)
        text, keyboard = draft.preview(self.bot.names(chat))
        sent = await send_text(self.tg.send_message, text, chat_id=chat, reply_markup=keyboard)
        self.check_access(version)
        mid = sent.message_id
        self.bot.drafts[chat, mid] = draft
        await track_bill(ledger, self.tg, chat, sent, draft.owner, "expense" if draft.expense_name else "check",
                         mid, draft=True, lifetime=DRAFT_TTL)
        return mid, None

    async def change(self, uid, data, version):
        action, chat, ledger = data.get("action"), self.chat, self.bot.ledger
        if action in ("expense", "manual"):
            draft = mini_logic.create_draft(chat, uid, self.bot.names(chat), data)
            return await self.create(draft, version)
        if action == "settle":
            debtor, current = data.get("from"), data.get("version")
            if type(debtor) is not int or type(current) is not int or not ledger.settle(chat, debtor, uid, current):
                raise Problem(409, "Баланс изменился или перевод уже учтён.")
            return None, None
        mid = data.get("id")
        draft = self.active(mid)
        if type(data.get("revision")) is not int or data["revision"] != draft.revision:
            raise Problem(409, STALE)
        notice = None
        closing = action in ("save", "cancel")
        if closing:
            recorded, messages = self.bot.finish((chat, mid), uid, self.tg.id, action)
            if not recorded:
                await track_bill(ledger, self.tg, chat, None, uid, "expense" if draft.expense_name else "check",
                                 mid, replaces=mid)
                notice = str(messages[0])
            elif draft.expense_reply_id is not None:
                with suppress(TelegramError):
                    group = await self.tg.get_chat(chat)
                    await delete_group_input(self.tg, group, draft.expense_reply_id)
            keyboard = None
        else:
            mini_logic.mutate(draft, uid, self.bot.names(chat), data)
            text, keyboard = draft.preview(self.bot.names(chat))
            messages = [text]
        # A Telegram outage after a ledger commit must never trigger a second charge.
        self.check_access(version)
        edit = partial(self.tg.edit_message_text, chat_id=chat, message_id=mid)
        try:
            await send_text(edit, messages[0], reply_markup=keyboard)
            for message in messages[1:]:
                await send_text(self.tg.send_message, message, chat_id=chat)
        except TelegramError as exc:
            if "message is not modified" not in str(exc).casefold():
                notice = "Изменения приняты, но сообщение в группе не обновилось. Сверьте данные в Collector."
        return None if closing else mid, notice


async def start_mini(application, url, chat):
    mini = Mini(application, url, chat)
    if mini.enabled(chat):
        with suppress(TelegramError):
            mini.title = (await mini.tg.get_chat(chat)).title or mini.title
    runner = web.AppRunner(mini.web_app(), access_log=None, auto_decompress=False, shutdown_timeout=120)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8891).start()
    mini.bot.mini = mini
    normal = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    application.add_handler(CommandHandler("start", mini.private_start, filters=normal), group=-3)
    previous = application.post_stop

    async def stop(app):
        await runner.cleanup()
        if previous:
            await previous(app)

    application.post_stop = stop
