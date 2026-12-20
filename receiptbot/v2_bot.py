"""Collector v2 Telegram entry point: quiet DM-first bot + embedded Mini App HTTP server."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import re
from time import time

from aiohttp import web
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.error import InvalidToken, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, Defaults, MessageHandler, filters

from .fns import FnsClient
from .ocr import Scanner
from .store import Store
from .types import Receipt, money
from .v2_api import MAX_PHOTO, CollectorAPI, detect_image_mime

LOG = logging.getLogger("collector.v2")
PHOTO_RETENTION_DAYS = 14


def _display_name(user) -> str:
    return " ".join((user.full_name or "").split())[:40] or str(user.id)


class CollectorV2Bot:
    def __init__(
        self,
        store: Store,
        scanner: Scanner,
        api: CollectorAPI,
        public_url: str | None,
    ):
        self.store = store
        self.scanner = scanner
        self.api = api
        self.public_url = public_url.rstrip("/") if public_url else None
        self.has_main_web_app = False

    def _dm_app_button(self, label: str, launch: str = "") -> InlineKeyboardMarkup | None:
        if not self.public_url:
            return None
        url = self.public_url + (f"/?launch={launch}" if launch else "/")
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, web_app=WebAppInfo(url=url))]])

    def _group_app_button(self, bot_username: str, label: str, launch: str) -> InlineKeyboardMarkup:
        param = "startapp" if self.has_main_web_app else "start"
        url = f"https://t.me/{bot_username}?{param}={launch}"
        return InlineKeyboardMarkup([[InlineKeyboardButton(label, url=url)]])

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user, chat = update.message, update.effective_user, update.effective_chat
        if not msg or not user or user.is_bot or not chat:
            return
        if chat.type != "private":
            await self.app_cmd(update, context)
            return

        self.store.upsert_user(user.id, _display_name(user), user.username)
        arg = context.args[0].strip() if context.args else ""
        if arg and re.fullmatch(r"(?:join|bill|room)_[A-Za-z0-9_-]{1,64}", arg):
            kb = self._dm_app_button("Открыть в Collector", arg)
            if arg.startswith("join_"):
                room = self.store.get_room_by_invite(arg[5:])
                title = f"«{room['title']}»" if room else "комнату"
                text = f"Приглашение в {title}. Нажми кнопку ниже, чтобы присоединиться."
            elif arg.startswith("bill_"):
                text = "Открой чек в приложении, чтобы отметить свои позиции."
            else:
                text = "Открой комнату в Collector."
            await msg.reply_text(text, reply_markup=kb)
            return

        kb = self._dm_app_button("Открыть Collector")
        text = (
            "Collector · общие расходы и чеки без спама в чатах.\n\n"
            "• Нажми кнопку ниже, чтобы открыть комнаты и баланс.\n"
            "• Или просто пришли сюда фото чека — я распознаю его и дам ссылку для деления."
        )
        await msg.reply_text(text, reply_markup=kb)

    async def help_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await self.start(update, context)

    async def dm_photo(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user, chat = update.message, update.effective_user, update.effective_chat
        if not msg or not user or user.is_bot or not chat or chat.type != "private":
            return

        self.store.upsert_user(user.id, _display_name(user), user.username)
        media = msg.photo[-1] if msg.photo else msg.document
        if not media:
            return
        if media.file_size and media.file_size > MAX_PHOTO:
            await msg.reply_text("Фото слишком большое (максимум 10 МБ).")
            return

        status = await msg.reply_text("Читаю чек…")
        try:
            tg_file = await media.get_file()
            raw = bytes(await tg_file.download_as_bytearray())
            mime = detect_image_mime(raw)
            if not mime:
                await status.edit_text("Нужно фото в формате JPEG, PNG или WebP.")
                return
            photo_name = self.api.save_photo_bytes(raw, mime)
            async with self.api._scan_lock:
                receipt = await asyncio.to_thread(self.scanner.scan_smart, raw)
        except Exception as exc:
            LOG.warning("DM receipt scan failed (%s)", type(exc).__name__)
            await status.edit_text("Не удалось прочитать фото. Попробуй более чёткий снимок.")
            return

        if not receipt.receipt_id:
            receipt = Receipt(
                items=receipt.items,
                total=receipt.total,
                qr_total=receipt.qr_total,
                receipt_id=hashlib.sha256(raw).hexdigest(),
                skipped=receipt.skipped,
                title=receipt.title,
                date=receipt.date,
                source=receipt.source,
                dropped=receipt.dropped,
                discount=receipt.discount,
            )

        rooms = self.store.list_user_rooms(user.id)
        target_room_id = rooms[0]["id"] if len(rooms) == 1 else None
        payer_mid = rooms[0]["myMemberId"] if len(rooms) == 1 else None

        bill = None
        duplicate = False
        if target_room_id and receipt.receipt_id:
            dup = self.store.find_duplicate_receipt(target_room_id, receipt.receipt_id)
            if dup is not None:
                bill, duplicate = dup, True

        if bill is None:
            bill = self.store.create_receipt_draft(
                target_room_id, user.id, receipt, payer_member_id=payer_mid, photo_path=photo_name,
            )

        src_label = "ФНС" if bill["source"] == "fns" else "OCR"
        total_txt = money(bill["total"]) if bill["total"] else "итог не найден"
        lines = [f"🧾 {bill['title']} · {total_txt}"]
        lines.append(f"Позиций: {len(bill['items'])} · источник: {src_label}")
        if duplicate:
            lines.append("Этот чек уже есть в комнате — открываю его.")
        elif target_room_id is None:
            lines.append("В приложении выбери комнату, чтобы разделить чек с друзьями.")

        kb = self._dm_app_button("Открыть и разделить", f"bill_{bill['id']}")
        await status.edit_text("\n".join(lines), reply_markup=kb)

    async def link_group(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user, chat = update.message, update.effective_user, update.effective_chat
        if not msg or not user or user.is_bot or not chat or chat.type not in ("group", "supergroup"):
            return
        if len(context.args) != 1:
            await msg.reply_text("Укажи код приглашения комнаты: /link <код>")
            return
        code = context.args[0].strip()
        room = self.store.get_room_by_invite(code)
        if not room:
            await msg.reply_text("Комната с таким кодом не найдена.")
            return
        if self.store.get_member_id(room["id"], user.id) is None:
            await msg.reply_text("Привязать чат может участник этой комнаты.")
            return
        self.store.update_room(room["id"], linked_chat_id=chat.id)
        kb = self._group_app_button(context.bot.username, f"Открыть «{room['title']}»", f"room_{room['id']}")
        await msg.reply_text(
            f"Чат привязан к комнате «{room['title']}». Сюда будут приходить только короткие карточки по запросу.",
            reply_markup=kb,
        )

    async def unlink_group(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user, chat = update.message, update.effective_user, update.effective_chat
        if not msg or not user or user.is_bot or not chat or chat.type not in ("group", "supergroup"):
            return
        room = self.store.get_room_by_chat(chat.id)
        if not room:
            await msg.reply_text("Этот чат не привязан ни к одной комнате.")
            return
        if self.store.get_member_id(room["id"], user.id) is None:
            await msg.reply_text("Отвязать чат может участник комнаты.")
            return
        self.store.update_room(room["id"], linked_chat_id=None)
        await msg.reply_text(f"Чат отвязан от комнаты «{room['title']}».")

    async def app_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg, chat = update.message, update.effective_chat
        if not msg or not chat:
            return
        if chat.type == "private":
            await self.start(update, context)
            return
        room = self.store.get_room_by_chat(chat.id)
        if room:
            kb = self._group_app_button(context.bot.username, f"Открыть «{room['title']}»", f"room_{room['id']}")
            await msg.reply_text(f"Collector · {room['title']}", reply_markup=kb)
        else:
            kb = self._group_app_button(context.bot.username, "Открыть Collector", "")
            await msg.reply_text("Открой Collector в личке или привяжи комнату командой /link <код>.", reply_markup=kb)

    async def cleanup_old_photos(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        cutoff = int(time()) - PHOTO_RETENTION_DAYS * 86400
        rows = self.store.db.execute(
            "SELECT id, photo_path FROM bills WHERE photo_path IS NOT NULL "
            "AND status IN ('committed', 'deleted') AND updated_at < ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            path = self.api.photo_dir / Path(row["photo_path"]).name
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            with self.store.db:
                self.store.db.execute("UPDATE bills SET photo_path=NULL WHERE id=?", (row["id"],))


def build_v2_app(
    bot_token: str,
    store: Store,
    *,
    public_url: str | None = None,
    photo_dir: Path | str = "data/photos",
    host: str = "127.0.0.1",
    port: int = 8891,
    serve_static: bool = False,
    dev_local_auth: bool = False,
) -> tuple[Application, CollectorV2Bot, CollectorAPI]:
    fns = FnsClient.from_env(
        quota_check=store.fns_can_use,
        quota_consume=store.fns_record_use,
    )
    scanner = Scanner(lazy=True, fns=fns)
    static_dir = (Path(__file__).resolve().parent.parent / "miniapp") if serve_static else None

    defaults = Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True))
    app = Application.builder().token(bot_token).defaults(defaults).build()

    api_holder: dict[str, CollectorAPI] = {}
    v2_holder: dict[str, CollectorV2Bot] = {}

    async def notify_chat(chat_id: int, text: str, launch: str) -> None:
        kb = v2_holder["bot"]._group_app_button(app.bot.username, "Открыть в Collector", launch)
        await app.bot.send_message(chat_id=chat_id, text=text, reply_markup=kb)

    async def send_dm(user_id: int, text: str, launch: str) -> None:
        kb = v2_holder["bot"]._dm_app_button("Открыть в Collector", launch)
        await app.bot.send_message(chat_id=user_id, text=text, reply_markup=kb)

    api = CollectorAPI(
        store,
        scanner,
        bot_token,
        public_url=public_url,
        photo_dir=photo_dir,
        notify_chat=notify_chat,
        send_dm=send_dm,
        static_dir=static_dir,
        dev_local_auth=dev_local_auth and host in ("127.0.0.1", "localhost"),
    )
    v2_bot = CollectorV2Bot(store, scanner, api, public_url=public_url)
    api_holder["api"] = api
    v2_holder["bot"] = v2_bot

    normal = filters.UpdateType.MESSAGE
    app.add_handler(CommandHandler("start", v2_bot.start, filters=normal))
    app.add_handler(CommandHandler("help", v2_bot.help_cmd, filters=normal))
    app.add_handler(CommandHandler("app", v2_bot.app_cmd, filters=normal))
    app.add_handler(CommandHandler("link", v2_bot.link_group, filters=normal & filters.ChatType.GROUPS))
    app.add_handler(CommandHandler("unlink", v2_bot.unlink_group, filters=normal & filters.ChatType.GROUPS))
    app.add_handler(
        MessageHandler(normal & filters.ChatType.PRIVATE & (filters.PHOTO | filters.Document.IMAGE),
                       v2_bot.dm_photo, block=False)
    )
    app.job_queue.run_repeating(v2_bot.cleanup_old_photos, interval=6 * 3600, first=300)

    runner_box: dict[str, web.AppRunner] = {}

    async def post_init(application: Application) -> None:
        me = await application.bot.get_me()
        api.bot_username = me.username or ""
        v2_bot.has_main_web_app = getattr(me, "has_main_web_app", False) is True
        if public_url:
            try:
                await application.bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(text="Collector", web_app=WebAppInfo(url=public_url.rstrip("/") + "/"))
                )
            except TelegramError as exc:
                LOG.info("Could not set WebApp menu button (%s)", type(exc).__name__)
        try:
            await application.bot.set_my_commands([
                BotCommand("start", "Открыть Collector"),
                BotCommand("app", "Открыть приложение"),
                BotCommand("link", "Привязать комнату к группе"),
                BotCommand("unlink", "Отвязать группу"),
            ])
        except TelegramError:
            pass

        runner = web.AppRunner(api.build_web_app(), access_log=None, shutdown_timeout=30)
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
        runner_box["runner"] = runner
        LOG.info("Collector v2 started as @%s | HTTP http://%s:%s | FNS=%s",
                 api.bot_username, host, port, "enabled" if fns.enabled else "disabled")

    async def post_stop(application: Application) -> None:
        runner = runner_box.get("runner")
        if runner:
            await runner.cleanup()

    app.post_init = post_init
    app.post_stop = post_stop
    return app, v2_bot, api


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Never let httpx/telegram dump URLs containing the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    token = os.getenv("BOT_TOKEN", "").strip()
    if not token and (cred_dir := os.getenv("CREDENTIALS_DIRECTORY")):
        cred_path = Path(cred_dir) / "bot_token"
        if cred_path.is_file():
            token = cred_path.read_text(encoding="ascii").strip()
    if not token:
        raise SystemExit("Задай BOT_TOKEN или LoadCredential=bot_token.")
    db_path = os.getenv("DB_PATH", "data/collector.sqlite3")
    photo_dir = os.getenv("PHOTO_DIR", "data/photos")
    public_url = os.getenv("COLLECTOR_URL", "").strip() or None
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8891"))
    serve_static = os.getenv("SERVE_STATIC", "0").strip().lower() in ("1", "true", "yes")
    dev_local_auth = os.getenv("DEV_LOCAL_AUTH", "0").strip().lower() in ("1", "true", "yes")

    store = Store(db_path)
    try:
        app, _, _ = build_v2_app(
            token, store,
            public_url=public_url, photo_dir=photo_dir,
            host=host, port=port, serve_static=serve_static, dev_local_auth=dev_local_auth,
        )
        app.run_polling(allowed_updates=["message"])
    except InvalidToken:
        raise SystemExit("Telegram отклонил BOT_TOKEN.") from None
    finally:
        store.close()


if __name__ == "__main__":
    main()
