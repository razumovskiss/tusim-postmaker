from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message, TelegramObject

from app.bot.states import EventStates, REPLACEMENT_POSTER_PROMPT
from app.db.database import Database
from app.models import DEFAULT_CITY


class AllowedUserMiddleware(BaseMiddleware):
    def __init__(self, owner_id: int, database: Database) -> None:
        self.owner_id = owner_id
        self.database = database
        self._locks: weakref.WeakValueDictionary[tuple[int, int | str], asyncio.Lock] = weakref.WeakValueDictionary()

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        if user is None or not isinstance(message, Message) or message.chat.type != "private":
            return None
        is_owner = user.id == self.owner_id
        city = DEFAULT_CITY if is_owner else await self.database.editor_city(user.id)
        if city is None:
            return None
        data.update(editor_city=city, is_owner=is_owner)

        state: FSMContext = data["state"]
        job_id = None
        prompt_id = None
        retry_request = False
        if isinstance(event, CallbackQuery):
            action, _, draft_id = (event.data or "").partition(":")
            if action in {"regen", "edit", "verify", "verify_retry", "delete", "deliver", "poster"} and draft_id:
                async with self.database.draft_lock(draft_id):
                    return await handler(event, data)
            if (event.data or "").startswith(("source:", "venue:")):
                job_id = await self.database.request_for_prompt(user.id, message.message_id)
                if job_id is None:
                    await event.answer("Эта карточка устарела.", show_alert=True)
                    return None
        elif message.photo and data.get("raw_state") != "EventStates:waiting_template":
            if message.reply_to_message:
                reply_id = message.reply_to_message.message_id
                draft_id = await self.database.draft_for_edit_prompt(user.id, reply_id, photo=True)
                if draft_id:
                    async with self.database.draft_lock(draft_id):
                        if await self.database.draft_for_edit_prompt(user.id, reply_id, photo=True) != draft_id:
                            await message.answer("Это приглашение уже закрыто.")
                            return None
                        data.update(edit_draft_id=draft_id, raw_state=EventStates.waiting_draft_photo.state)
                        return await handler(event, data)
                replied_to = message.reply_to_message
                if (replied_to.text == REPLACEMENT_POSTER_PROMPT and replied_to.from_user
                        and replied_to.from_user.id == data["bot"].id):
                    await message.answer("Это приглашение уже закрыто. Открой /retry_preview, если нужна другая афиша.")
                    return None
            job_id = message.message_id
        elif message.reply_to_message:
            text = message.text or ""
            prompt_id = message.reply_to_message.message_id
            retry_request = text.startswith("/retry_request") and text.split(maxsplit=1)[0].split("@", 1)[0] == "/retry_request"
            if text.startswith("/") and not retry_request:
                return await handler(event, data)
            if text and not retry_request:
                draft_id = await self.database.draft_for_edit_prompt(user.id, prompt_id)
                if draft_id:
                    async with self.database.draft_lock(draft_id):
                        if await self.database.draft_for_edit_prompt(user.id, prompt_id) != draft_id:
                            await message.answer("Это приглашение уже закрыто.")
                            return None
                        data.update(edit_draft_id=draft_id, raw_state=EventStates.waiting_full_edit.state)
                        return await handler(event, data)
            job_id = await self.database.request_for_prompt(user.id, prompt_id)

        if job_id is None:
            return await handler(event, data)
        state = FSMContext(state.storage, replace(state.key, destiny=f"poster:{job_id}"))
        key = (user.id, job_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            raw_state = await state.get_state()
            current = (await state.get_data()).get("prompt_message_id")
            if isinstance(event, CallbackQuery):
                if current != message.message_id or raw_state is None:
                    await event.answer("Эта карточка уже обработана.", show_alert=True)
                    return None
                if raw_state == EventStates.cancelling.state and event.data != "source:cancel":
                    await event.answer("Заявка отменена.", show_alert=True)
                    return None
            elif prompt_id is not None and not retry_request and (prompt_id != current or raw_state is None):
                await message.answer("Этот запрос уже устарел. Ответь на последнее уточнение по афише.")
                return None
            data.update(state=state, raw_state=raw_state)
            return await handler(event, data)
