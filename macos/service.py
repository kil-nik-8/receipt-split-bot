"""Run an opt-in Mac installation. Work directory is under Application Support."""
import json
import logging
import os
import sys
import time
from contextlib import suppress

from pathlib import Path

from telegram import BotCommand, BotCommandScopeChat, LinkPreviewOptions, MessageEntity, Update
from telegram.error import Conflict, InvalidToken, TelegramError
from telegram.ext import (
    ApplicationHandlerStop, CommandHandler, Defaults, ExtBot, TypeHandler, filters,
)

from receiptbot.bot import PRIVATE_HELP, ROSTER_NOTICE, build_app
from receiptbot.ledger import Ledger
from receiptbot.replies import delete_user_command, reply_to_command
from .connect import DATA, claim, owner, write_file
from .secret import read_token


PREVIOUS_GROUP_MENU = (
    BotCommand("app", "Открыть Collector · чеки, расходы и баланс"),
    BotCommand("expense", "Добавить расход без чека"),
    BotCommand("check", "Разделить чек по фотографии"),
    BotCommand("balance", "Посмотреть долги"),
    BotCommand("paid", "Подтвердить получение перевода"),
    BotCommand("join", "Добавиться в список участников"),
    BotCommand("start", "Начать работу"),
    BotCommand("help", "Как пользоваться ботом"),
)


GROUP_MENU = (
    BotCommand("app", "Открыть Collector · чеки, расходы и баланс"),
    BotCommand("balance", "Посмотреть долги"),
    BotCommand("expense", "Черновик расхода · продолжить в /app"),
    BotCommand("check", "Фото чека · продолжить в /app"),
    BotCommand("paid", "Открыть возвраты при следующем входе в /app"),
    BotCommand("join", "Добавиться в список участников"),
    BotCommand("start", "Начать работу"),
    BotCommand("help", "Как пользоваться ботом"),
)


async def ensure_group_menu(bot, chat_id):
    """Keep custom menus and other chats intact. Menu failures must not break pairing."""
    scope = BotCommandScopeChat(chat_id)
    with suppress(TelegramError):
        commands = await bot.get_my_commands(scope=scope)
        if not commands or tuple(commands) == PREVIOUS_GROUP_MENU:
            await bot.set_my_commands(GROUP_MENU, scope=scope)


async def setup_hint(update, context, allowed):
    """Explain opt-in without persisting an unlinked chat or processing its contents."""
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if (not msg or not chat or chat.type not in ("group", "supergroup") or not user
            or not msg.text or not msg.entities or msg.entities[0].offset != 0
            or msg.entities[0].type != MessageEntity.BOT_COMMAND):
        return
    command, _, target = msg.parse_entity(msg.entities[0]).casefold().partition("@")
    if command not in ("/start", "/app", "/connect", "/check", "/expense", "/balance", "/help",
                       "/paid", "/join", "/total", "/item", "/remind", "/id", "/stats"):
        return
    bot = context.bot
    if target and target != bot.username.casefold():
        return
    anonymous = bool(msg.sender_chat and msg.sender_chat.id == chat.id)
    if (user.is_bot or msg.sender_chat) and not anonymous:
        return
    # Avoid replying to other bots' unaddressed commands in unfamiliar groups.
    if not target and user.id not in allowed and command != "/connect":
        return
    if anonymous:
        hint = "Не могу определить отправителя. Владелец бота должен написать с личного профиля"
    elif user.id in allowed:
        hint = "Чтобы подключить эту группу, отправь отдельным сообщением"
    else:
        hint = "Подключить группу может владелец бота. Попросите его отправить здесь"
    await msg.reply_text(f"Группа ещё не подключена. {hint} /connect@{bot.username}")


def status(state, bot=None):
    info = {"at": int(time.time()), "state": state, "pid": os.getpid()}
    if bot is not None:
        info.update(bot=bot.id, username=bot.username, paired=bool(owner(bot.id)),
                    can_join_groups=getattr(bot, "can_join_groups", None))
    write_file(DATA / "status.json", info)


def groups_file(bot_id):
    return DATA / f"groups-{bot_id}.json"


def linked_groups(bot_id, user_id):
    """Only restore groups authorized by this bot's current paired account."""
    try:
        record = json.loads(groups_file(bot_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if (not isinstance(record, dict) or type(record.get("owner")) is not int
            or record["owner"] != user_id or not isinstance(record.get("groups"), list)
            or not all(type(chat) is int and chat < 0 for chat in record["groups"])):
        return set()
    return set(record["groups"])


class LocalBot(ExtBot):
    # launchd is configured not to restart on a successful exit.
    config_exit = 0

    async def get_updates(self, *args, **kwargs):
        try:
            updates = await super().get_updates(*args, **kwargs)
        except (Conflict, InvalidToken) as exc:
            status("conflict" if isinstance(exc, Conflict) else "invalid_token", self)
            # Do not compete with another instance using the same bot.
            os._exit(self.config_exit)
        except TelegramError as exc:
            # Let the Telegram updater retry transient failures with backoff.
            status("error_" + type(exc).__name__, self)
            raise
        status("polling", self)
        return updates


def add_pairing(app, allowed, expected, *, expected_id=None):
    def activate(bot_id, user_id):
        allowed.clear()
        if user_id:
            allowed.add(user_id)
            allowed.update(linked_groups(bot_id, user_id))

    async def ready(application):
        bot = application.bot
        if ((expected_id is not None and bot.id != expected_id)
                or bot.username.casefold() != expected.casefold()):
            status("wrong_bot")
            application.stop_running()
            return
        current = owner(bot.id)
        if expected_id is not None and not current:
            status("invalid_owner")
            application.stop_running()
            return
        if (await bot.get_webhook_info()).url:
            status("webhook", bot)
            application.stop_running()
            return
        activate(bot.id, current)
        if os.getenv("COLLECTOR_URL"):
            from receiptbot.mini import start_mini
            legacy = os.getenv("COLLECTOR_CHAT")
            await start_mini(application, os.environ["COLLECTOR_URL"], int(legacy) if legacy else None)
            for chat in sorted(allowed):
                if chat < 0:
                    await ensure_group_menu(bot, chat)
        status("ready", bot)

    async def start(update, context):
        user, chat = update.effective_user, update.effective_chat
        if (not user or user.is_bot or chat.type != "private" or chat.id != user.id
                or len(context.args) != 1):
            return
        if claim(context.args[0], context.bot.id, user.id):
            activate(context.bot.id, user.id)
            status("polling", context.bot)
            await reply_to_command(app.bot_data["receipt_bot"].ledger, update, context, "start",
                                   "Этот Mac подключён.\n\n" + PRIVATE_HELP)
            raise ApplicationHandlerStop

    async def group(update, context):
        chat, user, bot = update.effective_chat, update.effective_user, context.bot
        if (chat.type not in ("group", "supergroup") or chat.id >= 0 or not user or user.is_bot
                or user.id not in allowed or user.id != owner(bot.id) or update.message.sender_chat):
            return
        command, addressed, target = update.message.text.split()[0].casefold().partition("@")
        if (command not in ("/start", "/connect", "/disconnect")
                or (addressed and target != bot.username.casefold())):
            return
        if (command == "/start" and context.args != ["split"]) or (command != "/start" and context.args):
            return
        groups = {c for c in allowed if c < 0}
        was_connected = chat.id in groups
        disconnect = command == "/disconnect"
        if disconnect:
            groups.discard(chat.id)
            # Revoke access immediately even when the file system is unavailable.
            allowed.discard(chat.id)
            if hasattr(app, "bot_data") and "receipt_bot" in app.bot_data:
                app.bot_data["receipt_bot"].forget_chat(chat.id)
                app.bot_data["receipt_bot"].ledger.discard_expense_prompts(bot.id, chat.id)
        else:
            groups.add(chat.id)
        try:
            write_file(groups_file(bot.id), {"owner": user.id, "groups": sorted(groups)})
        except OSError:
            text = ("Доступ закрыт до перезапуска. Не удалось сохранить отключение. Повтори /disconnect."
                    if disconnect else "Не удалось сохранить подключение. Повтори /connect.")
        else:
            if disconnect:
                text = "Группа отключена. Черновики закрыты, записанные долги сохранены."
            else:
                allowed.add(chat.id)
                text = (f"Группа подключена. Отправьте /check@{bot.username} и ответьте на запрос "
                        "фотографией чека. Каждый сможет отметить свои позиции.\n"
                        f"{ROSTER_NOTICE}\n"
                        f"Владелец может отключить группу командой /disconnect@{bot.username}.")
                if getattr(app.bot_data["receipt_bot"], "mini", None):
                    text = (f"Группа подключена. Открыть Collector — /app@{bot.username}. "
                            "Добавьте расход в приложении или отправьте фото с подписью /check. "
                            "Черновик увидит только автор. Итог появится здесь после подтверждения.\n"
                            f"{ROSTER_NOTICE}\nВладелец может отключить группу командой /disconnect@{bot.username}.")
        await reply_to_command(app.bot_data["receipt_bot"].ledger, update, context, command[1:], text)
        if was_connected or chat.id in allowed:
            await delete_user_command(update, context)
        if not disconnect and chat.id in allowed and getattr(app.bot_data["receipt_bot"], "mini", None):
            await ensure_group_menu(bot, chat.id)
        raise ApplicationHandlerStop

    async def guard(update, context):
        if not update.effective_chat or update.effective_chat.id not in allowed:
            if isinstance(update, Update) and allowed:
                with suppress(TelegramError):
                    await setup_hint(update, context, allowed)
            raise ApplicationHandlerStop

    app.post_init = ready
    normal = filters.UpdateType.MESSAGE
    if expected_id is None:
        # A migrated installation must never offer to pair a new owner.
        app.add_handler(CommandHandler("start", start, filters=normal & filters.ChatType.PRIVATE), group=-2)
    app.add_handler(CommandHandler(["start", "connect", "disconnect"], group,
                                   filters=normal & filters.ChatType.GROUPS), group=-2)
    app.add_handler(TypeHandler(Update, guard), group=-1)


def serve(token, expected, *, client_type=LocalBot, expected_id=None):
    """Run the same paired group bot on both platforms."""
    client = client_type(token, defaults=Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True)))
    ledger = Ledger(str(DATA / "ledger.sqlite3"))
    try:
        allowed = set()
        app = build_app(token, ledger, allowed, client=client, group_sharing=True)
        add_pairing(app, allowed, expected, expected_id=expected_id)
        app.run_polling(allowed_updates=["message", "callback_query"],
                        drop_pending_updates=False, timeout=10, bootstrap_retries=0)
        # post_init can stop the application before polling on a failed check.
        return 0 if allowed else client_type.config_exit
    finally:
        ledger.db.close()


def run():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    status("starting")
    try:
        expected = json.loads(Path("config.json").read_text(encoding="utf-8"))["username"]
        return serve(read_token(), expected)
    except InvalidToken:
        status("invalid_token")
        return 0
    except Exception as exc:
        # Never log Telegram URLs, credentials, update contents or traceback locals.
        status("error_" + type(exc).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(run())
