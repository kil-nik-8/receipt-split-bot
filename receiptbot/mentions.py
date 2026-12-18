"""Telegram mentions attached only to explicit participant names, never to free text."""
from telegram import MessageEntity
from telegram.error import BadRequest


class LinkedText(str):
    """Plain message text with its Telegram entities in UTF-16 coordinates."""

    def __new__(cls, text, entities=()):
        value = super().__new__(cls, text)
        value.entities = tuple(entities)
        return value


def mention(user: int, names: dict[int, str]) -> LinkedText:
    label = names[user]
    entity = MessageEntity(MessageEntity.TEXT_LINK, offset=0, length=len(label.encode("utf-16-le")) // 2,
                           url=f"tg://user?id={user}")
    return LinkedText(label, (entity,))


def compose(*parts: str, sep: str = "") -> LinkedText:
    """Join lines or fragments, keeping links aligned even after emoji and prefixes."""
    chunks = []
    for index, part in enumerate(parts):
        if index and sep:
            chunks.append((sep, ()))
        chunks.append((str(part), part.entities if isinstance(part, LinkedText) else ()))
    return LinkedText(*MessageEntity.concatenate(*chunks))


async def send_text(method, text: str, *, chat_id: int | None = None, **options):
    """Keep the bill readable if Telegram no longer recognizes a former member."""
    args = (str(text),) if chat_id is None else (chat_id, str(text))
    if not isinstance(text, LinkedText) or not text.entities:
        return await method(*args, **options)
    try:
        return await method(*args, entities=text.entities, **options)
    except BadRequest as exc:
        reason = str(exc).casefold()
        if not any(term in reason for term in ("entity", "entities", "user not found", "user_id_invalid",
                                               "user id", "mention")):
            raise
        # A rejected request was not delivered. Never retry a timeout as a new message.
        return await method(*args, **options)
