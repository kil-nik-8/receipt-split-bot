"""Collector transport. Run inside the single polling process, behind TLS on nginx."""
import asyncio
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import suppress
from copy import copy
from time import monotonic, time
from urllib.parse import urlsplit

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ApplicationHandlerStop, CommandHandler, filters

from . import mini_logic
from .bot import Draft, display_name
from .currency import require_currency
from .fx import NoRate, check_total, get_quote, operation_time, prepare_currency, select_currency
from .mentions import send_text
from .mini_auth import Denied, identity
from .replies import PHOTO_PROMPT_TTL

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


class DraftLimit(ValueError):
    pass


class Mini:
    def __init__(self, application, url, chat=None):
        self.bot = application.bot_data["receipt_bot"]
        self.tg = application.bot
        self.url = url.rstrip("/")
        parsed = urlsplit(self.url)
        if ((chat is not None and chat >= 0) or parsed.scheme != "https" or not parsed.hostname or parsed.username
                or self.url != "https://" + parsed.netloc):
            raise ValueError("Укажите группу и HTTPS-адрес без пути.")
        self.legacy_chat = chat  # Only for receipt links from the single-group version.
        self.titles = {}
        self.main = getattr(getattr(self.tg, "bot", None), "has_main_web_app", False) is True
        self.downloads = asyncio.Semaphore(2)
        self.entries = {}  # One short-lived launch request per (group, payer).
        # Stay outside Telegram message IDs and below the exact JS integer limit.
        self.next_id = (1 << 32) + secrets.randbits(51)

    def enabled(self, chat):
        return chat < 0 and chat in self.bot.allowed

    def key(self, chat):
        # This is an opaque route, never proof of access.
        return hmac.digest(self.tg.token.encode(), f"collector-group-v1:{chat}".encode(), "sha256").hex()[:32]

    def resolve(self, key):
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise Denied
        for chat in self.bot.allowed:
            if self.enabled(chat) and hmac.compare_digest(self.key(chat), key):
                return chat
        raise Denied

    def launch_chat(self, view):
        if view in ("", "collector"):
            return None
        if re.fullmatch(r"group_[a-f0-9]{32}|receipt_[a-f0-9]{32}_[A-Za-z0-9_-]{16}", view):
            return self.resolve(view.split("_", 2)[1])
        if (re.fullmatch(r"receipt_[A-Za-z0-9_-]{16}", view) and self.legacy_chat is not None
                and self.enabled(self.legacy_chat)):
            return self.legacy_chat
        raise Denied

    async def refresh_launch(self):
        # BotFather settings can change while the polling process is running.
        with suppress(TelegramError):
            self.main = getattr(await self.tg.get_me(), "has_main_web_app", False) is True

    def link(self, view):
        parameter = "startapp" if self.main else "start"
        return f"https://t.me/{self.tg.username}?{parameter}={view}"

    def attach(self, draft, chat):
        draft.app_url = self.link(f"receipt_{self.key(chat)}_{secrets.token_urlsafe(12)}")

    def start_here(self, chat, user, *, entry=None, focus=None, notice=None, ticket=None):
        # A slow scan still creates a draft, but must not take over a newer command.
        if ticket is not None and self.entries.get((chat, user)) is not ticket:
            return
        intent = (monotonic() + PHOTO_PROMPT_TTL, entry, focus, notice)
        self.entries[chat, user] = intent
        return intent

    def stage(self, chat, draft):
        """Create a payer-only draft without a Telegram message. Hold bot.changes."""
        if not self.enabled(chat) or draft.private:
            raise ValueError("Группа не подключена.")
        if self.bot.ledger.has_event(chat, draft.token):
            raise ValueError("Этот расчёт уже учтён. Проверьте историю.")
        for (cid, mid), old in self.bot.drafts.items():
            if (cid == chat and not old.private and old.owner == draft.owner and
                    old.token == draft.token and old.expires > monotonic()):
                return mid, "Открыт существующий расчёт."
        if draft.photo_data and sum(len(d.photo_data or b"") for d in self.bot.drafts.values()) + len(
                draft.photo_data) > 3 * MAX_PHOTO:
            raise DraftLimit("Завершите открытые чеки или пришлите фото в группу с подписью /check.")
        self.attach(draft, chat)
        self.next_id += 1
        self.bot.drafts[chat, self.next_id] = draft
        return self.next_id, None

    def stage_from_chat(self, chat, draft, *, ticket=None):
        try:
            focus, notice = self.stage(chat, draft)
        except ValueError as exc:
            self.start_here(chat, draft.owner, notice=str(exc), ticket=ticket)
        else:
            self.start_here(chat, draft.owner, focus=focus, notice=notice, ticket=ticket)

    def keyboard(self, chat):
        button = InlineKeyboardButton("Открыть Collector", url=self.link("group_" + self.key(chat)))
        return InlineKeyboardMarkup([[button]])

    async def visible(self, uid):
        """Check each membership before reading the title. Do not join groups on discovery."""
        async def inspect(chat):
            group = GroupRequest(self, chat, uid)
            try:
                await group.authorize()
                await group.load_title(refresh=True)
            except Denied:
                return None
            return group

        chats = sorted(chat for chat in self.bot.allowed if self.enabled(chat))
        visible = []
        for i in range(0, len(chats), 5):
            batch = await asyncio.gather(*(inspect(chat) for chat in chats[i:i + 5]))
            visible.extend(group for group in batch if group)
        # Another task may have run /disconnect while Telegram was answering.
        visible = [group for group in visible if group.connected()]
        if not visible:
            raise Denied
        return sorted(visible, key=lambda group: group.title.casefold())

    async def private_start(self, update, context):
        if len(context.args) != 1 or not re.fullmatch(r"collector|(?:group|receipt)_[A-Za-z0-9_-]{1,56}",
                                                      context.args[0]):
            return
        user = update.effective_user
        if not user or user.is_bot or update.effective_chat.id != user.id:
            return
        try:
            target = self.launch_chat(context.args[0])
            if target is None:
                await self.visible(user.id)
            else:
                await GroupRequest(self, target, user.id).authorize()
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

    @staticmethod
    async def json_body(request):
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
            return data
        except (ValueError, RecursionError):
            raise Problem(400, "Проверьте данные запроса.") from None

    async def dispatch(self, request):
        if request.headers.get("Origin") != self.url or request.headers.get("Content-Encoding"):
            raise Denied
        uid, view = identity(request.headers.get("X-Telegram-Init-Data", ""), self.tg.token,
                             request.headers.get("X-Launch", ""))
        if len(request.headers.getall("X-Group", [])) > 1:
            raise Denied
        key = request.headers.get("X-Group")
        data = {} if request.path == "/scan" else await self.json_body(request)
        action = data.get("action") if request.path == "/api" else None
        if action == "groups":
            groups = await self.visible(uid)
            return self.picker(uid, groups)
        # A stale client must never submit a mutation to a default or last-used group.
        if key is None and action != "state":
            raise Denied
        chat = self.resolve(key) if key is not None else self.launch_chat(view)
        if chat is None:
            groups = await self.visible(uid)
            if len(groups) != 1:
                return self.picker(uid, groups)
            group = groups[0]
            # The other membership checks may have taken time. Revalidate before returning data.
            await group.authorize()
        else:
            group = GroupRequest(self, chat, uid)
            await group.authorize()
            if request.path != "/photo":
                await group.load_title()
        return await group.respond(request, data, view if key is None else "")

    def picker(self, uid, groups):
        return web.json_response({"me": uid, "groups": [
            {"key": self.key(group.chat), "title": group.title} for group in groups
        ]})


class GroupRequest:
    """One user and one group per request. Never change the current chat on the shared bot."""

    def __init__(self, mini, chat, uid):
        self.mini, self.chat, self.uid = mini, chat, uid
        self.tg, self.bot = mini.tg, mini.bot
        self.version = self.bot.access_version[chat]

    def connected(self):
        return self.mini.enabled(self.chat) and self.version == self.bot.access_version[self.chat]

    def check_access(self):
        if not self.connected():
            raise Denied

    async def authorize(self):
        self.check_access()
        try:
            member = await self.tg.get_chat_member(chat_id=self.chat, user_id=self.uid)
        except (BadRequest, Forbidden):
            raise Denied from None
        self.check_access()
        if (member.user.id != self.uid or member.user.is_bot or
                not (member.status in ("creator", "administrator", "member") or
                     (member.status == "restricted" and member.is_member))):
            raise Denied
        self.person = member.user
        self.admin = member.status in ("creator", "administrator")

    async def load_title(self, *, refresh=False):
        self.check_access()
        # Cache only the chat title, never the user's membership or the group list.
        cached = self.mini.titles.get(self.chat)
        if not refresh and cached and cached[0] == self.version and cached[1] > monotonic():
            self.title = cached[2]
            return
        try:
            group = await self.tg.get_chat(self.chat)
        except (BadRequest, Forbidden):
            raise Denied from None
        self.check_access()
        if group.id != self.chat or group.type not in ("group", "supergroup"):
            raise Denied
        self.title = group.title or "Группа"
        self.mini.titles[self.chat] = (self.version, monotonic() + 60, self.title)

    async def respond(self, request, data, view):
        self.check_access()
        self.bot.ledger.join(self.chat, self.uid, display_name(self.person))
        if request.path == "/photo":
            return await self.photo(data.get("id"))
        entry = None
        if request.path == "/scan":
            uploaded = int(time())
            draft = await self.scan(request)
            async with self.bot.changes:
                await self.authorize()
                prepare_currency(draft, self.bot.ledger.currency(self.chat), uploaded)
                focus, notice = self.create(draft)
        elif data.get("action") == "state":
            focus = next((mid for (chat, mid), d in self.bot.drafts.items()
                          if chat == self.chat and d.owner == self.uid and view and d.app_url
                          and d.app_url.endswith("=" + view)), None)
            notice = None
            intent = self.mini.entries.get((self.chat, self.uid))
            if intent and intent[0] > monotonic() and not view.startswith("receipt_"):
                if data.get("open") is True:
                    _, entry, focus, notice = intent
                    if entry == "scanning":
                        entry = "check"
                    else:
                        del self.mini.entries[self.chat, self.uid]
        else:
            try:
                # Never wait for the public FX provider while holding the bot's write lock.
                if data.get("action") == "quote":
                    return await self.preview_quote(data)
                prepared = await self.prepare(data)
                queued = self.bot.changes.locked()
                async with self.bot.changes:
                    if queued or (prepared and prepared.currency != prepared.group_currency):
                        await self.authorize()
                    self.check_access()
                    focus, notice = await self.change(data, prepared)
            except ValueError as exc:
                raise Problem(400, str(exc)) from None
        self.check_access()
        result = mini_logic.state(self.bot, self.chat, self.uid, self.title, focus)
        result["groupKey"] = self.mini.key(self.chat)
        result["canSetCurrency"] = self.admin
        if self.admin:
            result["currencyLocked"] = self.has_open_drafts()
        intent = self.mini.entries.get((self.chat, self.uid))
        if intent and intent[0] > monotonic():
            if intent[1] == "scanning":
                result["scanning"] = True
            elif intent[3] and intent[1] != "expense":
                result["scanNotice"] = intent[3]
        if entry:
            result["entry"] = entry
        if notice:
            result["notice"] = notice
        return web.json_response(result)

    async def preview_quote(self, data):
        currency = require_currency(data.get("currency"))
        group = self.bot.ledger.currency(self.chat)
        draft = self.active(data["id"]) if "id" in data else None
        at = operation_time(data.get("occurredAt", draft.occurred_at if draft else None))
        total = mini_logic.amount(data["total"], currency) if "total" in data else None
        if draft and draft.quote and draft.currency == currency and draft.occurred_at == at:
            quote = draft.quote
        else:
            quote = await get_quote(currency, group, at)
        self.check_access()
        return web.json_response({**quote.as_dict(), "me": self.uid, "groupKey": self.mini.key(self.chat),
                                  "convertedTotal": check_total(quote, total)})

    def checked_draft(self, data):
        draft = self.active(data.get("id"))
        if type(data.get("revision")) is not int or data["revision"] != draft.revision:
            raise Problem(409, STALE)
        return draft

    async def prepare(self, data):
        """Calculate on a detached draft. Recheck revision and group before publishing."""
        action = data.get("action")
        if action not in ("expense", "manual", "currency"):
            return None
        group = self.bot.ledger.currency(self.chat)
        if action == "currency":
            draft = self.checked_draft(data)
            if draft.owner != self.uid:
                raise ValueError("Валюту выбирает плательщик.")
            updated = copy(draft)
            await select_currency(updated, data.get("currency"), data.get("occurredAt"))
            return updated
        # Older clients only supported RUB. Do not silently reinterpret their amounts.
        if data.get("groupCurrency", "RUB") != group:
            raise Problem(409, STALE)
        draft = mini_logic.create_draft(self.chat, self.uid, self.bot.names(self.chat), data)
        prepare_currency(draft, group, data.get("occurredAt"), input_currency=draft.currency)
        try:
            await select_currency(draft, draft.currency)
        except NoRate:
            draft.requested_currency = draft.currency
        return draft

    def active(self, mid):
        draft = self.bot.drafts.get((self.chat, mid)) if type(mid) is int else None
        if draft is None or draft.owner != self.uid or draft.private or draft.expires <= monotonic():
            raise Problem(409, STALE)
        return draft

    async def photo(self, mid):
        draft = self.active(mid)
        data = draft.photo_data
        if not data and draft.photo_file_id:
            if self.mini.downloads.locked():
                raise Problem(429, "Попробуйте открыть фото чуть позже.")
            async with self.mini.downloads:
                media = await self.tg.get_file(draft.photo_file_id)
                if (media.file_size or 0) > MAX_PHOTO:
                    raise Problem(413, "Фото больше 10 МБ.")
                data = bytes(await media.download_as_bytearray())
                await self.authorize()
                if self.active(mid) is not draft:
                    raise Problem(409, STALE)
        mime = image_type(data) if data else None
        if not mime:
            raise Problem(404, "Оригинал фото недоступен.")
        return web.Response(body=data, content_type=mime, headers={"Cache-Control": "no-store"})

    async def scan(self, request):
        if self.bot.lock.locked():
            raise Problem(429, BUSY)
        async with self.bot.lock:
            raw = await asyncio.wait_for(request.read(), timeout=30)
            if len(raw) > MAX_PHOTO:
                raise Problem(413, "Фото больше 10 МБ.")
            if image_type(raw) != request.content_type:
                raise Problem(400, "Нужно фото JPEG, PNG или WebP.")
            self.check_access()
            try:
                receipt = await asyncio.to_thread(self.bot.scan, raw)
            except Exception:
                raise Problem(422, "Не удалось прочитать фото. Попробуйте более чёткий снимок.") from None
        token = hashlib.sha256(receipt.receipt_id.encode() if receipt.receipt_id else raw).hexdigest()
        return Draft(self.uid, token, receipt, photo_data=raw)

    def create(self, draft):
        try:
            return self.mini.stage(self.chat, draft)
        except DraftLimit as exc:
            raise Problem(429, str(exc)) from None
        except ValueError as exc:
            raise Problem(409, str(exc)) from None

    async def announce(self, messages, thread):
        # The operation is already committed. Never retry a send after an ambiguous error.
        ledger = self.bot.ledger
        event_id = ledger.version(self.chat)
        ids = []
        notice = None
        try:
            for text in messages:
                self.check_access()
                sent = await send_text(self.tg.send_message, text, chat_id=self.chat, message_thread_id=thread)
                ids.append(sent.message_id)
        except TelegramError:
            notice = "Расход учтён, но отправить итог в группу не удалось. Не создавайте его повторно."
        if ids:
            try:
                ledger.remember_announcements(self.chat, event_id, self.tg.id, ids)
            except sqlite3.Error:
                notice = notice or "Расход учтён. При удалении расхода сообщение с итогом останется в чате."
        return notice

    async def delete_expense(self, data):
        ledger = self.bot.ledger
        event = data.get("id")
        ids = ledger.announcement_ids(self.chat, event, self.tg.id)
        if not ledger.delete_expense(self.chat, event, self.uid, data.get("version")):
            raise Problem(409, "Расход недоступен для удаления или баланс изменился. Обновите историю.")
        if ids:
            try:
                for start in range(0, len(ids), 100):
                    await self.tg.delete_messages(chat_id=self.chat, message_ids=ids[start:start + 100])
            except TelegramError:
                return None, "Расход удалён. Telegram не разрешил убрать прежний итог из чата."
        return None, None

    def has_open_drafts(self):
        return any(cid == self.chat and not d.private and d.expires > monotonic()
                   for (cid, _), d in self.bot.drafts.items())

    async def change(self, data, prepared=None):
        uid = self.uid
        action, chat, ledger = data.get("action"), self.chat, self.bot.ledger
        if prepared and prepared.group_currency != ledger.currency(chat):
            raise Problem(409, STALE)
        if action == "setCurrency":
            if not self.admin:
                raise Problem(400, "Менять валюту расчётов может только администратор группы.")
            if self.has_open_drafts():
                raise ValueError("Завершите или отмените открытые расчёты группы.")
            ledger.set_currency(chat, data.get("currency"))
            return None, None
        if action in ("expense", "manual"):
            mid, notice = self.create(prepared)
            if prepared.pending_currency and not notice:
                notice = "Курс недоступен. Черновик сохранён, повторите выбор валюты позже."
            return mid, notice
        if action == "deleteExpense":
            return await self.delete_expense(data)
        if action == "settle":
            debtor, current = data.get("from"), data.get("version")
            if type(debtor) is not int or type(current) is not int or not ledger.settle(chat, debtor, uid, current):
                raise Problem(409, "Баланс изменился или перевод уже учтён.")
            return None, None
        mid = data.get("id")
        draft = self.checked_draft(data)
        if action in ("save", "cancel"):
            if action == "save" and ledger.has_event(chat, draft.token):
                raise Problem(409, "Этот расчёт уже учтён. Закройте черновик и проверьте историю.")
            recorded, messages = self.bot.finish((chat, mid), uid, self.tg.id, action, from_app=True)
            if recorded:
                # A second payer may have privately scanned the same QR. Close that copy too,
                # so its old save button cannot recreate an intentionally deleted expense.
                for key, other in list(self.bot.drafts.items()):
                    if key[0] == chat and other.token == draft.token:
                        del self.bot.drafts[key]
                return None, await self.announce(messages, draft.thread_id)
            return None, str(messages[0])
        if action == "currency":
            if draft.token != prepared.token:
                raise Problem(409, STALE)
            self.bot.drafts[chat, mid] = prepared
        else:
            mini_logic.mutate(draft, uid, self.bot.names(chat), data)
        return mid, None


async def start_mini(application, url, chat=None):
    mini = Mini(application, url, chat)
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
