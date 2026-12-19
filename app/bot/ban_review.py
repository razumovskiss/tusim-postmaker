from __future__ import annotations

import logging
import secrets
import unicodedata
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.access import command_name, direct_command, private_actor, telegram_id
from app.bot.commands import CommandMenus
from app.bot.moderation import REJECTED, ModerationCounters, telegram_timestamp
from app.db.ban_journal import BanJournal


logger = logging.getLogger(__name__)
MOSCOW = timezone(timedelta(hours=3))
COMMANDS = {"/bans", "/banstats", "/mod_add", "/mod_remove", "/mods"}
STALE = "Карточка устарела. Открой /bans."
UNAVAILABLE = "Не удалось проверить результат. Проверь журнал и статус в группе."
ERRORS = (TelegramAPIError, OSError, aiosqlite.Error, RuntimeError)


@dataclass
class Card:
    message_id: int
    ban_id: int
    grant: int
    buttons: dict[str, str]


def _name(raw: str) -> str:
    # Keep one plain line. Names are user input, including bidi controls and links.
    clean = "".join(c if c.isalpha() or c in "-'" else " " for c in unicodedata.normalize("NFKC", raw))
    return " ".join(clean.split())[:80] or "без имени"


def _statistics(counts: dict[str, int]) -> str:
    total = sum(counts.get(state, 0) for state in ("open", "kept", "revoked", "external", "unbanning"))
    return (
        f"Всего автобанов: {total}\nНа проверке: {counts.get('open', 0)}\n"
        f"Оставлены: {counts.get('kept', 0)}\nРазбанены: {counts.get('revoked', 0)}\n"
        f"Изменены вне бота: {counts.get('external', 0)}\n"
        f"Неподтверждённые операции: {counts.get('banning', 0) + counts.get('unbanning', 0)}"
    )


async def _unban(bot: Bot, journal: BanJournal, row: aiosqlite.Row, actor: int, grant: int) -> str:
    target = row["user_id"]
    member = await bot.get_chat_member(chat_id=journal.chat_id, user_id=target)
    if getattr(getattr(member, "user", None), "id", None) != target:
        return UNAVAILABLE
    status = getattr(member, "status", None)
    if status not in tuple(ChatMemberStatus):
        return UNAVAILABLE
    until = getattr(member, "until_date", None)
    if isinstance(until, datetime):
        until = until.timestamp()
    if status == ChatMemberStatus.KICKED and (type(until) not in (int, float) or not until >= 0):
        return UNAVAILABLE
    if status != ChatMemberStatus.KICKED or until != 0:
        await journal.invalidate(bot.id, target)
        return "Статус изменился. Ограничения не тронуты."

    # Revalidate both the exact ban and the original grant AFTER the Telegram lookup.
    # A committed unbanning intent prevents retries after a timeout or process crash.
    await journal.flush_changes(bot.id)
    async with journal.lock("changes", bot.id):
        if not await journal.decide(row["id"], actor, grant, keep=False):
            return STALE
        if journal.change_pending(bot.id, target):
            await journal.finish(row["id"], "unbanning", "open")
            return STALE
    try:
        result = await bot.unban_chat_member(chat_id=journal.chat_id, user_id=target, only_if_banned=True)
    except REJECTED:
        result = False
    if not isinstance(result, bool):
        return UNAVAILABLE
    await journal.finish(row["id"], "unbanning", "revoked" if result else "open")
    return "Бан снят." if result else "Telegram отклонил разбан."


def build_ban_review_router(
    journal: BanJournal, owner_id: int, menus: CommandMenus | None = None, *, counters: ModerationCounters | None = None,
) -> Router:
    router = Router(name="ban_review")
    cards: dict[int, Card] = {}

    async def access(bot: Bot, actor: int) -> int | None:
        return 0 if actor == owner_id else await journal.grant(bot.id, actor)

    @router.chat_member(F.chat.id == journal.chat_id, F.chat.type == ChatType.SUPERGROUP)
    async def changed(event: ChatMemberUpdated, bot: Bot) -> None:
        # getChatMember does not identify who issued a ban. Even a new permanent
        # ban by another administrator must invalidate the old, identical status.
        if event.from_user.id == bot.id:
            return
        target = event.new_chat_member.user.id
        date = telegram_timestamp(event.date)
        journal.interrupt_check(bot.id, target, date)
        if ChatMemberStatus.KICKED in (event.old_chat_member.status, event.new_chat_member.status):
            journal.observe_change(bot.id, target, date)
            await journal.retry_changes(bot.id)

    async def show(
        message: Message, bot: Bot, grant: int, *, index: int = 0, edit: bool = False, confirm: int | None = None,
    ) -> None:
        actor = message.chat.id
        rows = await journal.pending(bot.id)
        if await access(bot, actor) != grant:
            return
        cards.pop(actor, None)
        buttons = {}

        def button(label: str, action: str) -> InlineKeyboardButton:
            token = "ban:" + secrets.token_urlsafe(16)
            buttons[token] = action
            return InlineKeyboardButton(text=label, callback_data=token)

        markup = None
        text = "Нет автобанов на проверке."
        if rows:
            index = min(max(index, 0), len(rows) - 1)
            row = rows[index]
            when = datetime.fromtimestamp(row["created_at"], MOSCOW)
            text = (
                f"Автобан {index + 1} из {len(rows)}\nИмя: «{_name(row['display_name'])}»\n"
                f"ID: {row['user_id']}\nВремя: {when:%d.%m.%Y %H:%M} МСК"
            )
            if confirm == row["id"]:
                text += "\n\nСнять бан с этого пользователя?"
                keyboard = [[button("Подтвердить разбан", "confirm"), button("Отмена", "cancel")]]
            else:
                keyboard = [[button("Оставить бан", "keep"), button("Разбанить", "ask")]]
                navigation = []
                if index:
                    navigation.append(button("← Назад", "previous"))
                if index + 1 < len(rows):
                    navigation.append(button("Далее →", "next"))
                if navigation:
                    keyboard.append(navigation)
            markup = InlineKeyboardMarkup(inline_keyboard=keyboard)
        if edit:
            await message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
            message_id = message.message_id
        else:
            sent = await message.answer(text, reply_markup=markup, protect_content=True, disable_web_page_preview=True)
            message_id = sent.message_id
        if rows:
            cards[actor] = Card(message_id, row["id"], grant, buttons)

    @router.message(F.chat.type == ChatType.PRIVATE, F.text, lambda m: command_name(m) in COMMANDS)
    async def commands(message: Message, bot: Bot) -> None:
        if not direct_command(message):
            return
        actor = message.from_user.id
        command = command_name(message)
        if command not in {"/bans", "/banstats"} and actor != owner_id:
            return
        grant = None
        try:
            async with journal.lock("reviewer", actor):
                grant = await access(bot, actor)
                if grant is None:
                    return
                head, *args = message.text.split()
                if "@" in head and head.lower() != f"{command}@{(await bot.me()).username}".lower():
                    return
                if command in {"/mod_add", "/mod_remove"}:
                    target = telegram_id(args[0]) if len(args) == 1 else None
                    if target is None or target in (owner_id, bot.id):
                        await message.answer(f"Укажи Telegram ID цифрами, например {command} 123456789.")
                        return
                    adding = command == "/mod_add"
                    await journal.set_moderator(bot.id, target, adding)
                    cards.pop(target, None)
                    if menus:
                        await menus.sync(target)
                    await message.answer(f"Модератор {target} добавлен." if adding else f"Модератор {target} удалён.")
                elif args:
                    await message.answer(f"Используй {command} без аргументов.")
                elif command == "/mods":
                    ids = await journal.moderators(bot.id)
                    if not ids:
                        await message.answer("Назначенных модераторов нет.")
                    for start in range(0, len(ids), 200):
                        await message.answer("Модераторы\n" + "\n".join(map(str, ids[start:start + 200])))
                elif command == "/banstats":
                    await journal.flush_changes(bot.id)
                    stats = await journal.counts(bot.id)
                    if await access(bot, actor) == grant:
                        diagnostic = "\n\n" + counters.summary() if counters else ""
                        await message.answer(_statistics(stats) + diagnostic)
                else:
                    await journal.flush_changes(bot.id)
                    await show(message, bot, grant)
        except ERRORS:
            logger.warning("Ban review command failed")
            if grant is None:
                return
            with suppress(TelegramAPIError):
                await message.answer("Журнал недоступен. Проверь результат позже.")

    async def act(callback: CallbackQuery, bot: Bot, grant: int) -> str:
        actor = callback.from_user.id
        message = callback.message
        card = cards.get(actor)
        if (not card or card.message_id != message.message_id or callback.data not in card.buttons
                or grant != card.grant):
            return STALE
        cards.pop(actor, None)
        action = card.buttons[callback.data]
        rows = await journal.pending(bot.id)
        index = next((i for i, row in enumerate(rows) if row["id"] == card.ban_id), None)
        if index is None:
            return STALE
        row = rows[index]
        notice = ""
        if action in ("keep", "confirm"):
            if row["user_id"] in (bot.id, owner_id):
                return STALE
            async with journal.lock("target", row["user_id"]):
                if not await journal.is_open(bot.id, card.ban_id) or await access(bot, actor) != grant:
                    return STALE
                if action == "keep":
                    if not await journal.decide(card.ban_id, actor, card.grant, keep=True):
                        return STALE
                    notice = "Бан оставлен."
                else:
                    notice = await _unban(bot, journal, row, actor, card.grant)
        elif action in ("next", "previous"):
            index += 1 if action == "next" else -1
        await show(message, bot, card.grant, index=index, edit=True, confirm=card.ban_id if action == "ask" else None)
        return notice

    @router.callback_query(F.data.startswith("ban:"))
    async def review(callback: CallbackQuery, bot: Bot) -> None:
        if not private_actor(callback):
            return
        message = callback.message
        if (message.forward_origin or message.via_bot or message.is_automatic_forward
                or (message.from_user and message.from_user.id != bot.id)):
            return
        grant = None
        try:
            async with journal.lock("reviewer", callback.from_user.id):
                grant = await access(bot, callback.from_user.id)
                if grant is None:
                    return
                await journal.flush_changes(bot.id)
                notice = await act(callback, bot, grant)
        except ERRORS:
            logger.warning("Ban review action could not be confirmed")
            if grant is None:
                return
            notice = UNAVAILABLE
        with suppress(TelegramAPIError):
            await callback.answer(notice or None, show_alert=bool(notice))

    return router
