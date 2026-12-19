"""Housekeeping for bot replies and handled text commands in connected groups."""
import logging

from telegram.error import TelegramError

from .mentions import compose, send_text

NOTICE_TTL = 2 * 60
PHOTO_PROMPT_TTL = 15 * 60
DRAFT_TTL = 24 * 3600


def money_text(text: str):
    return compose(text, "\n\n#деньги")


def topic_id(message):
    # Ordinary replies can also have a thread ID. Only forum topics need isolation.
    return message.message_thread_id if getattr(message, "is_topic_message", False) is True else None


async def delete_user_command(update, context):
    """Called only after a command handler has delivered its response."""
    msg, chat, user, bot = update.message, update.effective_chat, update.effective_user, context.bot
    if (getattr(chat, "type", None) not in ("group", "supergroup")
            or not user or user.is_bot or getattr(msg, "sender_chat", None)
            or not getattr(msg, "message_id", None) or not msg.text or not msg.text.startswith("/")):
        return
    _, addressed, target = msg.text.split()[0].partition("@")
    if addressed and target.casefold() != bot.username.casefold():
        return
    await delete_group_input(bot, chat, msg.message_id)


async def delete_group_input(bot, chat, message_id):
    """Only for handled commands and the exact answer behind a published expense."""
    if chat.type not in ("group", "supergroup") or not message_id:
        return
    try:
        member = await bot.get_chat_member(chat_id=chat.id, user_id=bot.id)
        if member.status == "administrator" and (chat.type == "group" or member.can_delete_messages):
            await bot.delete_message(chat_id=chat.id, message_id=message_id)
    except TelegramError as exc:
        # A failed cleanup must never cause a second charge.
        logging.info("Could not remove group input (%s)", type(exc).__name__)


async def delete_bills(ledger, bot, chat, messages):
    """Only take IDs from the ledger's queue of temporary bot replies."""
    for i in range(0, len(messages), 100):
        batch = messages[i:i + 100]
        try:
            await bot.delete_messages(chat_id=chat, message_ids=batch)
        except TelegramError:
            break  # Expiration will retry, even after a restart.
        ledger.forget_bills(bot.id, chat, batch)


async def track_bill(ledger, bot, chat, source, author, command, message, *,
                     lifetime=NOTICE_TTL, draft=False, replaces=None, expense_prompt=False):
    if not isinstance(message, int) or message <= 0:
        return
    previous = ledger.track_bill(bot.id, chat, message, topic_id(source) or 0, author, command,
                                 lifetime=lifetime, draft=draft, expense_prompt=expense_prompt, replaces=replaces)
    await delete_bills(ledger, bot, chat, previous)


async def reply_to_command(ledger, update, context, command, *texts, **options):
    """Only retire the previous response once every page of the new one was sent."""
    msg, chat, bot = update.message, update.effective_chat.id, context.bot
    scope = bot.id, chat, topic_id(msg) or 0, command
    ids = []
    try:
        for index, text in enumerate(texts):
            page_options = dict(options)
            if index < len(texts) - 1:
                page_options.pop("reply_markup", None)
            sent = await send_text(msg.reply_text, text, **page_options)
            if isinstance(sent.message_id, int) and sent.message_id > 0:
                ids.append(sent.message_id)
    except TelegramError:
        # A partial response can be cleaned up on the next successful invocation.
        if ids:
            ledger.remember_replies(scope, ids)
        raise
    previous = ledger.remember_replies(scope, ids)
    if len(ids) != len(texts):
        return
    for i in range(0, len(previous), 100):
        batch = previous[i:i + 100]
        try:
            await bot.delete_messages(chat_id=chat, message_ids=batch)
        except TelegramError as exc:
            # Keep the IDs for a later attempt. Never retry the command itself.
            logging.info("Could not remove earlier /%s reply (%s)", command, type(exc).__name__)
            break
        ledger.forget_replies(scope, batch)
