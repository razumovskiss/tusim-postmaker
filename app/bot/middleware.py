from __future__ import annotations

import asyncio
import weakref
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import replace
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, TelegramObject

from app.bot.access import command_name, direct_command, private_actor
from app.bot.states import EventStates
from app.db.database import Database
from app.models import DEFAULT_CITY
from app.services.event_parser import ticket_input


TEXT_QUESTIONS = {
    EventStates.waiting_url.state: "Ссылка",
    EventStates.waiting_artist.state: "Артист",
    EventStates.waiting_date.state: "Дата и время",
    EventStates.waiting_time.state: "Время",
    EventStates.waiting_reschedule.state: "Перенос",
    EventStates.waiting_promo.state: "Промокод",
    EventStates.waiting_venue_name.state: "Площадка",
    EventStates.waiting_venue_address.state: "Адрес",
    EventStates.waiting_source_city.state: "Адрес с городом",
}
STALE_PROMPT = "Этот запрос уже устарел. Проверь последнее уточнение по афише."


def _poster_context(state: FSMContext, job_id: int) -> FSMContext:
    return FSMContext(state.storage, replace(state.key, destiny=f"poster:{job_id}"))


def _single_link(message: Message) -> bool:
    text = message.text or ""
    ticket = ticket_input(text, message.entities)
    return bool(ticket.url or ticket.suggested_url) and any(
        not text[:start].strip() and not text[end:].strip() for start, end in ticket.spans
    )


def _quotes_start(message: Message) -> bool:
    quoted = message.reply_to_message
    if not quoted or not message.photo or not message.caption:
        return False
    text = quoted.text or ""
    welcome = text.startswith("Твой город: ") and "\n\nОтправь афишу со ссылкой" in text
    return (text == "/start" or welcome) and bool(ticket_input(message.caption, message.caption_entities).url)


class AllowedUserMiddleware(BaseMiddleware):
    def __init__(self, owner_id: int, database: Database) -> None:
        self.owner_id = owner_id
        self.database = database
        self._locks: weakref.WeakValueDictionary[tuple[int, int | str], asyncio.Lock] = weakref.WeakValueDictionary()
        self._choices: dict[tuple[int, int], tuple[Message, set[int]]] = {}
        self._uploads: dict[tuple[int, int], asyncio.Event] = {}

    async def _targets(
        self, state: FSMContext, user_id: int, message: Message, *, photo: bool, retry: bool,
    ) -> dict[int, str] | None:
        # Prompt IDs remain stable until a new question succeeds. Only text questions
        # compete for text input. Confirmation buttons do not consume messages.
        options = []
        link = not photo and not retry and _single_link(message)
        if link:
            # Only a standalone link waits for unfinished bare posters from this editor.
            for (owner, poster_id), ready in list(self._uploads.items()):
                if owner == user_id and poster_id < message.message_id:
                    await ready.wait()
                    if await _poster_context(state, poster_id).get_state() != EventStates.waiting_url.state:
                        return None
        if not photo:
            for job_id in await self.database.open_request_ids(user_id):
                if link and job_id > message.message_id:
                    # The next photo may have finished downloading first.
                    continue
                context = _poster_context(state, job_id)
                data = await context.get_data()
                if retry:
                    card = data.get("card_retry") or {}
                    prompt_id, label = card.get("message_id"), "Карточка"
                    pending = card.get("pending", {})
                else:
                    prompt_id = data.get("prompt_message_id")
                    question = await context.get_state()
                    retry_link = data.get("source_retry") and question == EventStates.waiting_artist.state
                    if link and question != EventStates.waiting_url.state and not retry_link:
                        continue
                    label = "Ссылка или артист" if retry_link else TEXT_QUESTIONS.get(question)
                    pending = data.get("pending", {})
                if prompt_id and label:
                    # A URL can be sent between a photo and the bot's first question.
                    # Do not relax ordering for a later correction or a changed prompt.
                    first_link = (
                        link and job_id < message.message_id and not pending.get("event_url")
                        and not pending.get("source_caption", "").strip()
                        and data.get("first_link_prompt")
                    )
                    if prompt_id >= message.message_id and not first_link:
                        return None
                    title = pending.get("artist") or pending.get("venue_name") or pending.get("unknown_venue_name")
                    options.append((job_id, prompt_id, label, title, pending.get("date")))
        if not retry and not link:
            for job_id, prompt_id, artist, date in await self.database.draft_edit_prompts(user_id, photo=photo):
                if prompt_id >= message.message_id:
                    return None
                options.append((job_id, prompt_id, "Заменить" if photo else "Изменить пост", artist, date))
        return {
            prompt_id: f"{index}. " + " · ".join(part for part in (label, title, date) if part)[:56]
            for index, (_, prompt_id, label, title, date) in enumerate(sorted(options), start=1)
        }

    async def _offer_choice(self, message: Message, targets: dict[int, str]) -> None:
        if message.photo:
            # A bare photo may be a new poster, even with one pending replacement.
            targets[0] = "Новая афиша"
        rows = [
            [InlineKeyboardButton(text=label, callback_data=f"input:{prompt_id}")]
            for prompt_id, label in targets.items()
        ]
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="input:cancel")])
        menu = await message.answer(
            "К какой афише относится сообщение? Афиши идут по порядку отправки.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )
        key = (message.from_user.id, menu.message_id)
        self._choices[key] = (message, set(targets))
        asyncio.get_running_loop().call_later(900, self._choices.pop, key, None)

    async def _select_target(self, callback: CallbackQuery, data: dict[str, Any]) -> Any:
        key = (callback.from_user.id, callback.message.message_id)
        option = self._choices.get(key)
        value = callback.data.partition(":")[2]
        if option and value == "cancel":
            # Consume only this deferred input before Telegram can deliver another tap.
            self._choices.pop(key)
            with suppress(TelegramAPIError):
                await callback.answer("Выбор отменён.")
            try:
                await callback.message.edit_text("Выбор отменён. Сообщение не добавлено ни к одной афише.")
            except TelegramAPIError:
                with suppress(TelegramAPIError):
                    await callback.message.edit_reply_markup(reply_markup=None)
            return None
        if not option or not value.isdecimal() or int(value) not in option[1]:
            await callback.answer("Выбор устарел. Пришли сообщение заново.", show_alert=True)
            return None
        if data.get("raw_state") == EventStates.waiting_template.state:
            await callback.answer("Сначала заверши настройку шаблона.", show_alert=True)
            return None
        original, _ = self._choices.pop(key)
        with suppress(TelegramAPIError):
            await callback.answer()
        menu_message_id = callback.message.message_id
        with suppress(TelegramAPIError):
            if await callback.message.delete():
                menu_message_id = None
        # Re-enter the normal message path with the original text, links and photo.
        # The destination is revalidated under its lock, never inferred a second time.
        return await data["event_router"].propagate_event(
            "message", original, bot=data["bot"], state=data["state"], selected_prompt=int(value),
            menu_message_id=menu_message_id,
        )

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        if not private_actor(event):
            return None
        if (isinstance(event, Message) and command_name(event) in {
            "/editor_add", "/editor_remove", "/editors", "/setup_template",
        } and (user.id != self.owner_id or not direct_command(event))):
            return None
        if (isinstance(event, Message) and event.photo and not event.reply_to_message and not event.media_group_id
                and not (event.caption or "").strip() and data.get("raw_state") != EventStates.waiting_template.state):
            key = (user.id, event.message_id)
            ready = self._uploads[key] = asyncio.Event()
            try:
                return await self._route(handler, event, data)
            finally:
                self._uploads.pop(key, None)
                ready.set()
        return await self._route(handler, event, data)

    async def _route(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Message | CallbackQuery,
        data: dict[str, Any],
    ) -> Any:
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        is_owner = user.id == self.owner_id
        city = DEFAULT_CITY if is_owner else await self.database.editor_city(user.id)
        if city is None:
            return None
        data.update(editor_city=city, is_owner=is_owner)

        state: FSMContext = data["state"]
        menu_message_id = data.get("menu_message_id")
        job_id = None
        prompt_id = None
        retry_request = False
        if isinstance(event, CallbackQuery):
            action, _, draft_id = (event.data or "").partition(":")
            if action == "input":
                return await self._select_target(event, data)
            if draft_id and action in {
                "regen", "edit", "cancel_edit", "verify", "verify_retry", "delete", "discard_pending", "deliver", "poster",
            }:
                async with self.database.draft_lock(draft_id):
                    return await handler(event, data)
            if event.data == "work:cancel":
                # Active work is not a prompt. Only a failed cleanup can
                # promote its progress message to a retryable receipt.
                job_id = await self.database.request_for_prompt(user.id, message.message_id)
            elif (event.data or "").startswith(("source:", "venue:")):
                job_id = await self.database.request_for_prompt(user.id, message.message_id)
                if job_id is None:
                    await event.answer("Эта карточка устарела.", show_alert=True)
                    return None
        elif message.text or message.photo:
            text = message.text or ""
            command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else None
            retry_request = command == "/retry_request"
            if (command or data.get("raw_state") == EventStates.waiting_template.state) and not retry_request:
                return await handler(event, data)
            photo = bool(message.photo)
            prompt_id = data.get("selected_prompt")
            if message.reply_to_message and not _quotes_start(message):
                # Voluntary replies to a superseded question must not reach another job.
                prompt_id = message.reply_to_message.message_id
            elif prompt_id is None and not (message.caption or "").strip():
                targets = await self._targets(state, user.id, message, photo=photo, retry=retry_request)
                if targets is None:
                    await message.answer(STALE_PROMPT)
                    return None
                if len(targets) > 1 or (targets and photo):
                    return await self._offer_choice(message, targets)
                prompt_id = next(iter(targets), None)
            if prompt_id and not retry_request:
                draft_id = await self.database.draft_for_edit_prompt(user.id, prompt_id, photo=photo)
                if draft_id:
                    async with self.database.draft_lock(draft_id):
                        if await self.database.draft_for_edit_prompt(user.id, prompt_id, photo=photo) != draft_id:
                            await message.answer("Это приглашение уже закрыто.")
                            return None
                        if menu_message_id:
                            await self.database.append_draft_message(draft_id, menu_message_id)
                        action = EventStates.waiting_draft_photo if photo else EventStates.waiting_full_edit
                        data.update(edit_draft_id=draft_id, edit_prompt_id=prompt_id, raw_state=action.state)
                        return await handler(event, data)
            if prompt_id:
                job_id = None if photo else await self.database.request_for_prompt(user.id, prompt_id)
                if job_id is None:
                    await message.answer(STALE_PROMPT)
                    return None
            elif photo:
                job_id = message.message_id

        if job_id is None:
            return await handler(event, data)
        state = _poster_context(state, job_id)
        key = (user.id, job_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            raw_state = await state.get_state()
            context = await state.get_data()
            current = context.get("prompt_message_id")
            if isinstance(event, CallbackQuery):
                cancelling_retry = (
                    event.data == "source:cancel"
                    and message.message_id == (context.get("card_retry") or {}).get("message_id")
                )
                if not cancelling_retry and (current != message.message_id or raw_state is None):
                    await event.answer("Эта карточка уже обработана.", show_alert=True)
                    return None
                if raw_state == EventStates.cancelling.state and event.data not in {"source:cancel", "work:cancel"}:
                    await event.answer("Заявка отменена.", show_alert=True)
                    return None
            elif retry_request:
                if prompt_id != (context.get("card_retry") or {}).get("message_id"):
                    await message.answer("Нет карточки для повторной отправки.")
                    return None
            elif prompt_id and (prompt_id != current or raw_state not in TEXT_QUESTIONS):
                await message.answer(STALE_PROMPT)
                return None
            if prompt_id and menu_message_id and context.get("pending"):
                pending = context["pending"]
                await state.update_data(pending={
                    **pending, "workflow_message_ids": [*pending["workflow_message_ids"], menu_message_id],
                })
            data.update(state=state, raw_state=raw_state)
            return await handler(event, data)
