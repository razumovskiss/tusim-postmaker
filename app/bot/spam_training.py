"""Short-lived, owner-only confirmation in private chat, separate from poster state."""
from __future__ import annotations

import asyncio
import logging
import secrets
from contextlib import suppress
from dataclasses import dataclass, field

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.access import command_name, direct_command, private_actor
from app.bot.commands import TRAINING, example_text
from app.db.spam_samples import normalize
from app.services.han import han_delete_only
from app.services.spam_learning import LearningFilter


logger = logging.getLogger(__name__)
ACTIONS = {"/spam": "Спам", "/ham": "Обычное сообщение", "/forget": "Удаление примера"}
TIMEOUT = 300
STALE = "Запрос устарел. Отправь команду заново."


@dataclass
class Prompt:
    command: str
    message_id: int
    token: str
    text: str | None = field(repr=False)


def build_training_router(owner_id: int, learning: LearningFilter | None) -> Router:
    router = Router(name="spam_training")
    pending: Prompt | None = None
    timer: asyncio.TimerHandle | None = None
    lock = asyncio.Lock()

    def clear() -> None:
        nonlocal pending, timer
        pending = None
        if timer:
            timer.cancel()
            timer = None

    async def prompt(message: Message, command: str, raw: str | None) -> None:
        nonlocal pending, timer
        clear()
        if command in ("/spam", "/ham") and raw and han_delete_only(raw):
            await message.answer(
                "В группе я автоматически удаляю сообщения с 4 и более иероглифами без бана. "
                "Обучение это правило не меняет. Пример не сохранён."
            )
            return
        text = normalize(raw) if raw is not None else None
        token = secrets.token_urlsafe(16)
        buttons = []
        if text is None:
            hint = next(h for h in TRAINING if h.name == command[1:])
            notice = "Пришли скопированный текст одним сообщением в течение 5 минут.\n\n" + example_text(hint)
        else:
            if len(text) > 4096 or "\x00" in text or len(text) < 25 or not any(c.isalpha() for c in text):
                await message.answer("Нужен текст с буквами от 25 до 4096 символов. Повтори команду с текстом.")
                return
            removing = command == "/forget"
            notice = (
                f"Удалить этот пример из обучения? Длина текста — {len(text)} символов."
                if removing else
                f"Обучить фильтр на этом примере? Текст сохранится на 15 дней. Длина — {len(text)} символов. "
                "Если была другая метка, я заменю её. Прошлые баны не изменятся."
            )
            buttons.append(InlineKeyboardButton(
                text="Удалить пример" if removing else "Подтвердить", callback_data="learn:yes:" + token,
            ))
        buttons.append(InlineKeyboardButton(text="Отмена", callback_data="learn:no:" + token))
        sent = await message.answer(
            ACTIONS[command] + "\n" + notice, protect_content=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[buttons]),
        )
        pending = Prompt(command, sent.message_id, token, text)
        timer = asyncio.get_running_loop().call_later(TIMEOUT, clear)

    @router.message(F.chat.type == ChatType.PRIVATE)
    async def receive(message: Message, bot: Bot) -> None:
        command = command_name(message)
        if not private_actor(message) or message.from_user.id != owner_id:
            if command in ACTIONS:
                return
            raise SkipHandler
        async with lock:
            if command in ACTIONS or command == "/cancel":
                if not direct_command(message):
                    return
                head, *args = message.text.split(maxsplit=1)
                if "@" in head and head.lower() != f"{command}@{(await bot.me()).username}".lower():
                    return
                if command == "/cancel":
                    if not pending:
                        await message.answer("Нет активного запроса на обучение.")
                        return
                    clear()
                    await message.answer("Обучение отменено.")
                    return
                if learning is None:
                    await message.answer("Обучение недоступно. Проверь ANTISPAM_CHAT_ID и запуск TG-Spam.")
                    return
                await prompt(message, command, args[0] if args else None)
                return
            if pending is None or pending.text is not None:
                raise SkipHandler
            if command or not message.text:
                clear()
                raise SkipHandler
            if message.forward_origin or message.via_bot or message.is_automatic_forward:
                await message.answer("Скопируй текст и пришли его обычным сообщением.")
                return
            await prompt(message, pending.command, message.text)

    @router.callback_query(~F.data.startswith("learn:"))
    async def other_action(callback: CallbackQuery) -> None:
        if private_actor(callback) and callback.from_user.id == owner_id:
            async with lock:
                if pending and pending.text is None:
                    clear()
        raise SkipHandler

    @router.callback_query(F.data.startswith("learn:"))
    async def confirm(callback: CallbackQuery, bot: Bot) -> None:
        if not private_actor(callback) or callback.from_user.id != owner_id or learning is None:
            return
        message = callback.message
        if (message.forward_origin or message.is_automatic_forward or message.via_bot
                or not message.from_user or message.from_user.id != bot.id):
            return
        async with lock:
            card = pending
            if (not card or card.message_id != message.message_id
                    or callback.data not in {"learn:no:" + card.token, "learn:yes:" + card.token}
                    or (card.text is None and callback.data.startswith("learn:yes:"))):
                await callback.answer(STALE)
                return
            clear()
            with suppress(TelegramAPIError):
                await callback.answer()
            if callback.data.startswith("learn:no:"):
                notice = "Обучение отменено."
            else:
                try:
                    changed, ready = await learning.change(card.command[1:], card.text)
                    if card.command == "/forget":
                        notice = "Пример удалён." if changed else "Такого примера нет."
                    elif changed:
                        notice = f"Пример «{ACTIONS[card.command]}» сохранён на 15 дней."
                        if ready:
                            notice = "Фильтр обучен. " + notice
                    else:
                        notice = "Эта метка уже есть. Срок хранения не изменился."
                    if not ready:
                        notice += " Фильтр временно недоступен. Повторю загрузку автоматически."
                except (aiosqlite.Error, OSError, RuntimeError, ValueError):
                    logger.warning("Could not confirm training example change")
                    notice = "Не удалось подтвердить изменение. Повтори команду с тем же текстом."
            try:
                await message.edit_text(notice, reply_markup=None)
            except TelegramAPIError:
                await message.answer(notice, protect_content=True)

    return router
