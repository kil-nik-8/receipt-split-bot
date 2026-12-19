"""Replace command responses without touching bills, votes or participants' messages."""
import logging

from telegram.error import TelegramError

from .mentions import compose, send_text


def money_text(text: str):
    return compose(text, "\n\n#деньги")


def topic_id(message):
    # Ordinary replies can also have a thread ID. Only forum topics need isolation.
    return message.message_thread_id if getattr(message, "is_topic_message", False) is True else None


async def reply_to_command(ledger, update, context, command, *texts, **options):
    """Only retire the previous response once every page of the new one was sent."""
    msg, chat, bot = update.message, update.effective_chat.id, context.bot
    scope = bot.id, chat, topic_id(msg) or 0, command
    ids = []
    try:
        for text in texts:
            sent = await send_text(msg.reply_text, text, **options)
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
