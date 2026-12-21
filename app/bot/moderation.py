from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import (
    TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
    TelegramNotFound, TelegramRetryAfter, TelegramServerError,
)
from aiogram.types import Message

from app.db.ban_journal import BanJournal
from app.services.discussion_guard import Comment, GuardStats, RecentComments
from app.services.han import han_delete_only
from app.services.spam_review import SpamReview
from app.services.entities import utf16_offset_to_python_index


logger = logging.getLogger(__name__)
REJECTED = (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter)


@dataclass
class ModerationCounters:
    """Aggregate diagnostics for one running group router, without message data."""

    revision: Callable[[], object | None]
    received: int = 0
    submitted: int = 0
    paused: int = 0
    flagged: int = 0
    attempts: int = 0
    rejected: int = 0
    guests: int = 0
    deleted: int = 0
    han_deleted: int = 0
    absent: int = 0
    delete_failed: int = 0
    guard: GuardStats | None = None
    review: SpamReview | None = None

    def summary(self) -> str:
        status = "готов" if self.revision() is not None else "недоступен"
        return (
            f"Фильтр сейчас: {status}\n"
            "С запуска бота\n"
            f"Сообщений и правок из группы: {self.received}\n"
            f"Передано на проверку: {self.submitted}\n"
            f"Пропущено при недоступном фильтре: {self.paused}\n"
            f"Срабатываний: {self.flagged}\n"
            f"Запросов на бан: {self.attempts}\n"
            f"Из них без вступления: {self.guests}\n"
            f"Отказов Telegram: {self.rejected}\n"
            f"Удалено сообщений: {self.deleted}, уже отсутствовали: {self.absent}\n"
            f"Из них за иероглифы без бана: {self.han_deleted}\n"
            f"Не подтверждено удалений: {self.delete_failed}"
            + (self.guard.summary() if self.guard else "")
            + (self.review.summary() if self.review else "")
        )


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
    chat_id: int, owner_id: int, check: Callable[[str, int, int, bool], Awaitable[bool]], journal: BanJournal,
    *, revision: Callable[[], object | None] | None = None,
    counters: ModerationCounters | None = None,
) -> Router:
    if journal.chat_id != chat_id:
        raise ValueError("Mismatched moderation chat")
    router = Router(name="discussion_moderation")
    target = (F.chat.id == chat_id) & (F.chat.type == ChatType.SUPERGROUP)
    pending: dict[tuple[int, int], tuple[Message, asyncio.Event]] = {}
    recent = RecentComments()

    async def remove(bot: Bot, message_id: int, valid: Callable[[], bool], *, ban_id: int | None = None) -> bool:
        """Return whether the message was deleted or already absent."""
        for attempt in range(2):
            if not valid():
                return False
            try:
                deleted = await bot.delete_message(chat_id=chat_id, message_id=message_id)
            except TelegramBadRequest as error:
                if "message to delete not found" in error.message.casefold():
                    if counters:
                        counters.absent += 1
                    return True
            except (TelegramNetworkError, TelegramServerError, OSError):
                if not attempt:
                    await asyncio.sleep(0.5)
                    continue
            except (TelegramAPIError, RuntimeError):
                pass
            else:
                if deleted is True:
                    if counters:
                        counters.deleted += 1
                        if ban_id is None:
                            counters.han_deleted += 1
                    return True
            break
        logger.warning("Spam comment removal not confirmed (%s)", f"ban {ban_id}" if ban_id else "Han rule")
        if counters:
            counters.delete_failed += 1
        return False

    async def cleanup(bot: Bot, source: Comment, ban_id: int, valid: Callable[[], bool]) -> None:
        # A ban receipt does not establish that Telegram removed any comments.
        for item in recent.copies(source):
            if item.removed:
                continue
            item.removed = await remove(
                bot, item.message, lambda: valid() and recent.posts.get(item.message) is item, ban_id=ban_id,
            )

    @router.message(target)
    @router.edited_message(target)
    async def moderate(message: Message, bot: Bot) -> None:
        # A later edit can arrive while a paid review or Telegram lookup
        # is still in flight. Its predecessor must no longer issue a ban.
        key = (bot.id, message.message_id)
        if previous := pending.get(key):
            prior, stale = previous
            old_time = telegram_timestamp(prior.edit_date or prior.date)
            new_time = telegram_timestamp(message.edit_date or message.date)
            if old_time > new_time or prior == message:
                return
            stale.set()
        replaced = asyncio.Event()
        pending[key] = message, replaced
        try:
            await evaluate(message, bot, replaced)
        finally:
            if not replaced.is_set():
                pending.pop(key)

    async def evaluate(message: Message, bot: Bot, replaced: asyncio.Event) -> None:
        if counters:
            counters.received += 1
        author = message.from_user
        if message.is_automatic_forward or (author and author.id == bot.id):
            recent.posts.pop(message.message_id, None)
            return
        # Inspect the message itself, including manual forwards and formatted
        # text, never the replied-to post. Even a failed deletion ends here.
        if han_delete_only(message.text or message.caption or ""):
            recent.posts.pop(message.message_id, None)
            await remove(bot, message.message_id, lambda: not replaced.is_set())
            return
        if author is None or author.id == owner_id or message.sender_chat is not None or message.forward_origin is not None:
            recent.posts.pop(message.message_id, None)
            return
        # Never append someone else's reply, quote or linked page to the author's text.
        text = authored_text(message)
        if not text:
            recent.posts.pop(message.message_id, None)
            return
        checked_with = revision() if revision else None
        if revision and checked_with is None:
            recent.posts.pop(message.message_id, None)
            if counters:
                counters.paused += 1
            return
        if counters:
            counters.submitted += 1
        # A direct reply to an automatically forwarded post may have no
        # thread ID. Ordinary replies are not independent discussion roots.
        thread = message.message_thread_id
        if thread is None and message.reply_to_message and message.reply_to_message.is_automatic_forward:
            thread = message.reply_to_message.message_id
        item = recent.remember(text, author.id, message.message_id, thread)
        crosspost = len(text) >= 30 and recent.cross_posted(item)
        if not await check(text, author.id, message.message_id, crosspost) or replaced.is_set():
            return
        if counters:
            counters.flagged += 1
        try:
            source_date = telegram_timestamp(message.edit_date or message.date)
            async with journal.checking_member(bot.id, author.id, source_date) as changed:
                def valid() -> bool:
                    return not (replaced.is_set() or changed.is_set()) and (not revision or revision() is checked_with)

                membership = await bot.get_chat_member(chat_id=chat_id, user_id=author.id)
                if not valid() or getattr(getattr(membership, "user", None), "id", None) != author.id:
                    return
                status = getattr(membership, "status", None)
                if status == ChatMemberStatus.KICKED:
                    # A queued third copy may reach this lock after the ban.
                    prior = next((p.ban_id for p in recent.copies(item) if p.ban_id), None)
                    if prior and await journal.is_open(bot.id, prior):
                        await cleanup(bot, item, prior, valid)
                    return
                if status not in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED, ChatMemberStatus.LEFT):
                    return
                is_member = getattr(membership, "is_member", None)
                if status == ChatMemberStatus.RESTRICTED and type(is_member) is not bool:
                    return
                ban_id = await journal.begin(bot.id, author.id, message.message_id, author.full_name, source_date)
                if ban_id is None:
                    return
                # The owner may correct a label, or a sample may expire during the lookup.
                if not valid():
                    await journal.finish(ban_id, "banning", "failed")
                    return
                if counters:
                    counters.attempts += 1
                    if status == ChatMemberStatus.LEFT or (status == ChatMemberStatus.RESTRICTED and not is_member):
                        counters.guests += 1
                try:
                    result = await bot.ban_chat_member(chat_id=chat_id, user_id=author.id, revoke_messages=True)
                except REJECTED as error:
                    logger.warning("Telegram rejected group ban (%s)", type(error).__name__)
                    result = False
                # Only a positive Telegram receipt can become an actionable card.
                if isinstance(result, bool):
                    if not result and counters:
                        counters.rejected += 1
                    state = "external" if changed.is_set() else "open"
                    await journal.finish(ban_id, "banning", state if result else "failed")
                    if result:
                        logger.info("Telegram confirmed group ban")
                        if state == "open" and valid():
                            item.ban_id = ban_id
                            await cleanup(bot, item, ban_id, valid)
        except (TelegramAPIError, OSError, aiosqlite.Error, RuntimeError):
            logger.warning("Could not confirm group moderation")

    return router
