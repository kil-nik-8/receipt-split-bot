"""Run an opt-in Mac installation. Work directory is under Application Support."""
import json
import logging
import os
import sys
import time

from pathlib import Path

from telegram import LinkPreviewOptions, Update
from telegram.error import Conflict, InvalidToken
from telegram.ext import (
    ApplicationHandlerStop, CommandHandler, Defaults, ExtBot, TypeHandler,
)

from receiptbot.bot import PRIVATE_HELP, build_app
from receiptbot.ledger import Ledger
from .connect import DATA, claim, owner, write_file
from .secret import read_token


def status(state, bot=None):
    info = {"at": int(time.time()), "state": state, "pid": os.getpid()}
    if bot is not None:
        info.update(bot=bot.id, username=bot.username, paired=bool(owner(bot.id)))
    write_file(DATA / "status.json", info)


class LocalBot(ExtBot):
    async def get_updates(self, *args, **kwargs):
        try:
            updates = await super().get_updates(*args, **kwargs)
        except Conflict:
            status("conflict", self)
            # Do not compete with another instance using the same bot.
            os._exit(0)
        status("polling", self)
        return updates


def add_pairing(app, allowed, expected):
    async def ready(application):
        bot = application.bot
        if bot.username.casefold() != expected.casefold():
            status("wrong_bot")
            application.stop_running()
            return
        if (await bot.get_webhook_info()).url:
            status("webhook", bot)
            application.stop_running()
            return
        current = owner(bot.id)
        if current:
            allowed.add(current)
        status("ready", bot)

    async def start(update, context):
        user, chat = update.effective_user, update.effective_chat
        if (not user or user.is_bot or chat.type != "private" or chat.id != user.id
                or len(context.args) != 1):
            return
        if claim(context.args[0], context.bot.id, user.id):
            allowed.add(user.id)
            status("polling", context.bot)
            await update.message.reply_text("Этот Mac подключён.\n\n" + PRIVATE_HELP)
            raise ApplicationHandlerStop

    async def guard(update, context):
        if not update.effective_chat or update.effective_chat.id not in allowed:
            raise ApplicationHandlerStop

    app.post_init = ready
    app.add_handler(CommandHandler("start", start), group=-2)
    app.add_handler(TypeHandler(Update, guard), group=-1)


def run():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    status("starting")
    ledger = None
    try:
        expected = json.loads(Path("config.json").read_text(encoding="utf-8"))["username"]
        token = read_token()
        client = LocalBot(token, defaults=Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
        ledger = Ledger(str(DATA / "ledger.sqlite3"))
        allowed = {int(s) for s in os.getenv("ALLOWED_CHAT_IDS", "").split(",") if s.strip()}
        app = build_app(token, ledger, allowed, client=client)
        add_pairing(app, allowed, expected)
        app.run_polling(allowed_updates=["message", "callback_query"],
                        drop_pending_updates=False, timeout=10, bootstrap_retries=0)
        return 0
    except InvalidToken:
        status("invalid_token")
        return 0
    except Exception as exc:
        # Never log Telegram URLs, credentials, update contents or traceback locals.
        status("error_" + type(exc).__name__)
        return 1
    finally:
        if ledger:
            ledger.db.close()


if __name__ == "__main__":
    sys.exit(run())
