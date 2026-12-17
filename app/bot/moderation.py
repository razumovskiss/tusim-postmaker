from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter,
)
from aiogram.types import Message

from app.db.ban_journal import BanJournal
from app.services.entities import utf16_offset_to_python_index


logger = logging.getLogger(__name__)
REJECTED = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter)


def telegram_timestamp(value: int | datetime) -> int:
    return int(value.timestamp()) if isinstance(value, datetime) else int(value)


def authored_text(message: Message) -> str:
    text = message.text or message.caption or ""
    entities = message.entities if message.text else message.caption_entities
    quotes = sorted(
        (entity for entity in entities or () if entity.type in ("blockquote", "expandable_blockquote")),
        key=lambda entity: entity.offset, reverse=True,
    )
    for quote in quotes:
        try:
            start = utf16_offset_to_python_index(text, quote.offset)
            end = utf16_offset_to_python_index(text, quote.offset + quote.length)
        except ValueError:
            return ""
        text = text[:start] + " " + text[end:]
    return text.strip()


def build_moderation_router(
    chat_id: int, owner_id: int, check: Callable[[str], Awaitable[bool]], journal: BanJournal,
    *, revision: Callable[[], object | None] | None = None,
) -> Router:
    if journal.chat_id != chat_id:
        raise ValueError("Mismatched moderation chat")
    router = Router(name="discussion_moderation")
    target = (F.chat.id == chat_id) & (F.chat.type == ChatType.SUPERGROUP)

    @router.message(target)
    @router.edited_message(target)
    async def moderate(message: Message, bot: Bot) -> None:
        author = message.from_user
        if (author is None or author.id in (owner_id, bot.id) or message.sender_chat is not None
                or message.is_automatic_forward or message.forward_origin is not None):
            return
        # Never append someone else's reply, quote or linked page to the author's text.
        text = authored_text(message)
        checked_with = revision() if revision else None
        if not text or not await check(text):
            return
        try:
            source_date = telegram_timestamp(message.edit_date or message.date)
            async with journal.checking_member(bot.id, author.id, source_date) as changed:
                membership = await bot.get_chat_member(chat_id=chat_id, user_id=author.id)
                if changed.is_set() or getattr(getattr(membership, "user", None), "id", None) != author.id:
                    return
                status = getattr(membership, "status", None)
                if status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
                    return
                if status == ChatMemberStatus.RESTRICTED and getattr(membership, "is_member", None) is not True:
                    return
                ban_id = await journal.begin(bot.id, author.id, message.message_id, author.full_name, source_date)
                if ban_id is None:
                    return
                # The owner may correct a label, or a sample may expire during the lookup.
                if changed.is_set() or (revision and (checked_with is None or revision() is not checked_with)):
                    await journal.finish(ban_id, "banning", "failed")
                    return
                try:
                    result = await bot.ban_chat_member(chat_id=chat_id, user_id=author.id, revoke_messages=True)
                except REJECTED:
                    result = False
                # Only a positive Telegram receipt can become an actionable card.
                if isinstance(result, bool):
                    state = "external" if changed.is_set() else "open"
                    await journal.finish(ban_id, "banning", state if result else "failed")
        except (TelegramAPIError, OSError, aiosqlite.Error, RuntimeError):
            logger.warning("Could not confirm group moderation")

    return router
