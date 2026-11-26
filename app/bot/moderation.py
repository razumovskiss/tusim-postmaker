from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message

from app.services.entities import utf16_offset_to_python_index


logger = logging.getLogger(__name__)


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


def build_moderation_router(chat_id: int, owner_id: int, check: Callable[[str], Awaitable[bool]]) -> Router:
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
        if not text or not await check(text):
            return
        try:
            membership = await bot.get_chat_member(chat_id=chat_id, user_id=author.id)
            if membership.status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
                return
            if membership.status == ChatMemberStatus.RESTRICTED and not membership.is_member:
                return
            # Telegram revokes the banned user's messages in supergroups as part of this call.
            await bot.ban_chat_member(chat_id=chat_id, user_id=author.id, revoke_messages=True)
        except TelegramAPIError:
            logger.warning("Telegram could not confirm group moderation")

    return router
