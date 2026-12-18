from __future__ import annotations

import logging
import unicodedata
from collections.abc import Callable, Coroutine
from contextlib import suppress
from pathlib import Path
from typing import Any, TypeVar

from aiohttp import ClientResponseError
from aiogram import Bot, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
)
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.methods import SendPhoto
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardMarkup, Message

from app.agent.client import AgentResponseError, AgentUnavailableError, agent_error_message
from app.agent.schemas import AgentRequest
from app.bot.access import telegram_id
from app.bot.commands import CommandMenus
from app.bot.keyboards import (
    DEFAULT_PROMO,
    cancellation_retry_keyboard,
    delivery_retry_keyboard,
    draft_delete_retry_keyboard,
    draft_keyboard,
    event_option_keyboard,
    question_keyboard,
    source_artist_keyboard,
    source_choice,
    source_choice_keyboard,
    source_confirmation_keyboard,
    source_retry_keyboard,
    suggested_url_keyboard,
    venue_save_keyboard,
    verification_retry_keyboard,
    with_cancel,
)
from app.bot.middleware import AllowedUserMiddleware
from app.bot.states import EventStates, REPLACEMENT_POSTER_PROMPT
from app.bot.steps import opening_steps, record_step, URL_REQUEST_TEXT
from app.container import AppServices
from app.db.database import Database
from app.models import DraftStatus, EventDraft, PendingEvent, PreparedPreview, TemplateData, VerificationCleanup
from app.services.active_operations import Operation, OperationStopped
from app.services.entities import stored_entities, telegram_entities, utf16_length
from app.services.event_address import city_key, is_complete_address, is_local_address, parse_address, same_venue_address
from app.services.event_enrichment import require_local_time, source_confirmation_text
from app.services.event_parser import PROMO_CODE_RE, parse_editor_schedule, parse_reschedule, ticket_input
from app.services.post_builder import CaptionTooLongError, TicketLineError
from app.services.source_events import (
    BLOCKED_SESSION_STATUSES, SourceEvent, SourceFetchError, SourcePageError, SourceSessionUnavailable,
    UnsupportedSourceError, is_calendar_date, is_qtickets_url, matches_afisha_session, same_event_date,
)
from app.services.template_service import TemplateCaptureError, TemplateService
from app.services.venue_service import normalize_venue_key


logger = logging.getLogger(__name__)
Result = TypeVar("Result")

DELIVERY_RETRY_TEXT = "Превью готово, но Telegram не подтвердил отправку. Нажми «Повторить отправку»."

MANUAL_REGEN_UNAVAILABLE = (
    "«Новый текст» недоступен: в ручном тексте не удалось надёжно выделить описание "
    "между блоком события и строкой с билетами."
)


class PreviewPhotoUnavailable(ValueError):
    pass

START_TEXT = """Отправь афишу со ссылкой на QTickets, Яндекс Афишу, Афишу.ру или Ticketscloud.

Я попробую сам найти артиста, дату, время, площадку и адрес, а потом покажу всё для проверки.

Если страницы недостаточно, можно дописать:

артист
дата
площадка
ссылка

Время можно не писать — по умолчанию поставлю 19:00.
«Прошлый этап» вернёт к предыдущему вопросу без ответа на текущий.
Перенос и промокод можно добавить на карточке перед генерацией.

Введи / для подсказок или /help для примеров."""


def build_router(services: AppServices, menus: CommandMenus | None = None) -> Router:
    router = Router(name="tusim")
    allowed = AllowedUserMiddleware(services.settings.allowed_telegram_user_id, services.database)
    router.message.outer_middleware(allowed)
    router.callback_query.outer_middleware(allowed)

    @router.callback_query(F.data == "work:cancel")
    async def cancel_work(callback: CallbackQuery, state: FSMContext) -> None:
        # This callback must not wait behind the poster or draft lock held
        # by the operation. The original handler owns all cleanup.
        if await state.get_state() == EventStates.cancelling.state:
            await cancel_source_event(callback, state)
        elif callback.message and services.operations.stop(callback.from_user.id, callback.message.message_id):
            await callback.answer("Отменяю…")
        else:
            await callback.answer("Этот этап уже завершён.", show_alert=True)

    @router.callback_query(F.data.startswith("cancel_edit:"))
    async def cancel_edit(callback: CallbackQuery) -> None:
        draft_id = callback.data.partition(":")[2]
        if not callback.message or not await services.database.cancel_draft_edit_prompt(
            draft_id, callback.from_user.id, callback.message.message_id,
        ):
            await callback.answer("Это приглашение уже закрыто.", show_alert=True)
            return
        with suppress(TelegramAPIError):
            await callback.answer("Правка отменена.")
        with suppress(TelegramAPIError):
            await callback.message.edit_text("Правка отменена. Черновик сохранён.")

    @router.message(CommandStart())
    async def start(message: Message, state: FSMContext, editor_city: str) -> None:
        await state.clear()
        await message.answer(f"Твой город: {editor_city}.\n\n{START_TEXT}")

    @router.message(F.text, Command("editor_add", "editor_remove", "editors"))
    async def manage_editors(message: Message, is_owner: bool) -> None:
        if not is_owner:
            return
        command, *args = (message.text or "").split(maxsplit=2)
        command = command.split("@", 1)[0]
        if command == "/editors":
            editors = await services.database.list_editors()
            await message.answer("\n".join(f"{user_id} — {city}" for user_id, city in editors)
                                 or "Редакторов пока нет.")
            return
        adding = command == "/editor_add"
        try:
            user_id = telegram_id(args[0])
            if user_id is None or user_id == services.settings.allowed_telegram_user_id:
                raise ValueError
            if len(args) != (2 if adding else 1):
                raise ValueError
        except (IndexError, ValueError):
            await message.answer("Команды: /editor_add ID Город, /editor_remove ID, /editors")
            return
        city = None
        if adding:
            name = " ".join(unicodedata.normalize("NFKC", args[1]).split())
            if not name or len(name) > 80 or not any(char.isalpha() for char in name):
                await message.answer("Укажи название города длиной до 80 символов.")
                return
            city = await services.database.canonical_city(name)
        await services.database.set_editor(user_id, city)
        if menus:
            await menus.sync(user_id)
        await message.answer(f"Редактор {user_id}: {city}." if city else f"Доступ редактора {user_id} отозван.")

    @router.message(Command("retry_preview"))
    async def show_pending_previews(message: Message) -> None:
        user_id = message.from_user.id
        sent = False
        for draft_id, artist in await services.database.pending_deliveries(user_id):
            async with services.database.draft_lock(draft_id):
                draft = await services.database.get_draft(draft_id)
                if draft and draft.status in {DraftStatus.PENDING_DELIVERY, DraftStatus.PENDING_GENERATION}:
                    generation = draft.status == DraftStatus.PENDING_GENERATION
                    correction = bool(draft.pending_preview and draft.pending_preview.needs_correction)
                    needs_photo = bool(draft.pending_preview and draft.pending_preview.needs_photo)
                    text = f"Готовое превью для «{artist[:100]}»."
                    if generation:
                        text = f"Можно повторить генерацию для «{artist[:100]}»."
                    elif correction:
                        text = f"Правка для «{artist[:100]}» сохранена. Telegram просит исправить подпись."
                    elif needs_photo:
                        text = f"Подпись для «{artist[:100]}» сохранена. Для отправки нужна афиша."
                    await _answer_for_draft(
                        message, services, draft_id, text,
                        reply_markup=delivery_retry_keyboard(
                            draft_id, generation=generation, correction=correction, needs_photo=needs_photo,
                        ),
                    )
                    sent = True
        if not sent:
            await message.answer("Нет черновиков, ожидающих повтора.")

    @router.message(Command("retry_delete"))
    async def show_pending_deletions(message: Message) -> None:
        user_id = message.from_user.id
        pending = await services.database.pending_deletions(user_id)
        if not pending:
            await message.answer("Нет незавершённых удалений.")
            return
        for draft_id, artist in pending:
            async with services.database.draft_lock(draft_id):
                draft = await services.database.get_draft(draft_id)
                if draft and draft.status == DraftStatus.DELETING:
                    await _answer_for_draft(
                        message, services, draft_id, f"Незавершённое удаление «{artist[:100]}».",
                        reply_markup=draft_delete_retry_keyboard(draft_id),
                    )

    @router.message(Command("retry_verification"))
    async def show_pending_verifications(message: Message) -> None:
        user_id = message.from_user.id
        pending = await services.database.pending_verifications(user_id)
        if not pending:
            await message.answer("Нет незавершённых проверок.")
            return
        for draft_id, artist in pending:
            async with services.database.draft_lock(draft_id):
                draft = await services.database.get_draft(draft_id)
                if draft and draft.verified_message_id and draft.status != DraftStatus.VERIFIED:
                    await _answer_for_draft(
                        message, services, draft_id, f"Незавершённая проверка «{artist[:100]}».",
                        reply_markup=verification_retry_keyboard(draft_id),
                    )

    @router.message(Command("retry_request"))
    async def retry_request(message: Message, state: FSMContext) -> None:
        data = await state.get_data()
        card = data.get("card_retry")
        if not card:
            await message.answer("Нет карточки для повторной отправки.")
            return
        pending = PendingEvent.model_validate(card["pending"])
        previous = PendingEvent.model_validate(data["pending"])
        for message_id in previous.workflow_message_ids:
            _remember_message(pending, message_id)
        _remember_message(pending, message.message_id)
        try:
            await _answer_for_pending(
                message, services.database, state, pending, card["text"],
                next_state=card["next_state"], offer_retry=False,
                state_updates=card.get("state_updates"),
                reply_markup=InlineKeyboardMarkup.model_validate(card["keyboard"]),
            )
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await _answer_for_event(
                    message, pending, "Telegram не отправил карточку. Повтори /retry_request.",
                )
            previous.workflow_message_ids = pending.workflow_message_ids.copy()
            await state.update_data(pending=previous.model_dump(mode="json"),
                                    card_retry={**card, "pending": pending.model_dump(mode="json")})
            return
        with suppress(TelegramAPIError):
            await message.bot.delete_message(chat_id=message.chat.id, message_id=card["message_id"])

    @router.message(Command("venues"))
    async def venues_command(message: Message, editor_city: str) -> None:
        venues = await services.venues.for_city(editor_city).list_venues()
        await message.answer("\n".join(f"{venue.name} — {venue.address}" for venue in venues) or f"В городе {editor_city} пока нет площадок.")

    @router.message(Command("template"))
    async def template_command(message: Message) -> None:
        if await services.templates.is_configured():
            await message.answer("✅ Шаблон настроен")
        else:
            await message.answer("❌ Шаблон ещё не настроен\nИспользуй /setup_template")

    @router.message(F.text, Command("setup_template"))
    async def setup_template(message: Message, state: FSMContext, is_owner: bool) -> None:
        if not is_owner:
            await message.answer("Шаблон настраивает владелец бота.")
            return
        await state.set_state(EventStates.waiting_template)
        await message.answer("Перешли мне пост из канала, который будем использовать как шаблон.")

    @router.message(EventStates.waiting_template)
    async def receive_template(message: Message, state: FSMContext, is_owner: bool) -> None:
        if not is_owner:
            await state.clear()
            return
        text = message.text or message.caption
        entities = message.entities if message.text else message.caption_entities
        try:
            template = await services.templates.capture(text or "", entities, caption_limit=services.settings.caption_limit)
        except TemplateCaptureError as error:
            await message.answer(f"Не смог сохранить шаблон: {error}\nПопробуй переслать полный пост ещё раз.")
            return
        await state.clear()
        await message.answer(
            "✅ Шаблон сохранён. Footer и его Telegram entities сохранены отдельно. Теперь можно прислать афишу."
            if template.footer.text
            else "✅ Шаблон сохранён. В нём не найден нижний блок, но его можно настроить повторно через /setup_template.",
        )

    @router.message(StateFilter(None), F.photo)
    async def receive_poster(
        message: Message, bot: Bot, state: FSMContext, editor_city: str, menu_message_id: int | None = None,
    ) -> None:
        if not await services.templates.is_configured():
            await message.answer("Сначала настрой шаблон: /setup_template")
            return
        photo = message.photo[-1]
        upload = PendingEvent(
            telegram_user_id=message.from_user.id, telegram_message_id=message.message_id, city=editor_city,
            photo_file_id=photo.file_id, local_image_path="",
            workflow_message_ids=[message.message_id, menu_message_id] if menu_message_id else [message.message_id],
        )

        async def download() -> str:
            upload.local_image_path = str(await services.images.save_photo(bot, photo.file_id))
            return upload.local_image_path

        try:
            local_path = await _run_poster_step(message, state, upload, services, "Загружаю афишу…", download)
        except OperationStopped:
            return
        except Exception as error:
            status = error.status if isinstance(error, ClientResponseError) and isinstance(error.status, int) else None
            logger.warning("Could not save poster for message %s: %s (HTTP %s)",
                           message.message_id, type(error).__name__, status)
            await message.answer("Не получилось скачать афишу. Пришли её ещё раз.")
            return
        parsed = await services.parser.parse(message.caption, city=editor_city, entities=message.caption_entities)
        venue = parsed.venue
        address = getattr(parsed, "venue_address", None)
        ask_address = getattr(parsed, "address_needs_confirmation", False)
        unknown_name = parsed.unknown_venue_name
        if venue and (ask_address or (address and not same_venue_address(address, venue.address, editor_city))):
            unknown_name = venue.name
            venue = None
        pending = PendingEvent(
            telegram_user_id=message.from_user.id,
            city=editor_city,
            telegram_message_id=message.message_id,
            photo_file_id=photo.file_id,
            local_image_path=str(local_path),
            source_caption=parsed.raw_caption,
            artist=parsed.artist,
            date=parsed.date,
            invalid_date=getattr(parsed, "invalid_date", False),
            date_needs_confirmation=getattr(parsed, "date_needs_confirmation", False),
            time=parsed.time,
            time_needs_confirmation=getattr(parsed, "time_needs_confirmation", False),
            venue_key=venue.key if venue else None,
            venue_name=venue.name if venue else (unknown_name if address else None),
            venue_address=address or (venue.address if venue else None),
            address_needs_confirmation=ask_address,
            unknown_venue_name=unknown_name,
            venue_save_decided=not (address and unknown_name),
            event_url=parsed.event_url,
            source_url=parsed.event_url,
            user_fields=[
                name for name, present in (
                    ("artist", bool(parsed.artist)),
                    ("date", bool(parsed.date)),
                    ("time", parsed.time_explicit),
                    ("venue", bool(parsed.venue or parsed.unknown_venue_name)),
                    ("venue_address", bool(address)),
                ) if present
            ],
            workflow_message_ids=upload.workflow_message_ids,
        )
        logger.info("Incoming event message id=%s", message.message_id)
        suggestion = getattr(parsed, "suggested_url", None)
        await state.update_data(poster_steps=opening_steps(pending, has_link=bool(pending.event_url or suggestion)))
        if suggestion:
            await offer_url(message, state, pending, suggestion)
            return
        await _enrich_or_advance(message, state, pending, services)

    async def offer_url(message: Message, state: FSMContext, pending: PendingEvent, url: str) -> None:
        await _answer_for_pending(
            message, services.database, state, pending,
            f"В ссылке Qtickets есть пробелы. Проверь адрес без них.\n\n{url}\n\n"
            "Подтверди его кнопкой или пришли правильную ссылку.",
            next_state=EventStates.waiting_url, state_updates={"suggested_url": url},
            reply_markup=suggested_url_keyboard(),
        )

    @router.callback_query(EventStates.waiting_url, F.data == "source:accept_url")
    async def accept_suggested_url(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        if callback.message is None or not data.get("suggested_url"):
            await callback.answer("Пришли ссылку ещё раз.", show_alert=True)
            return
        with suppress(TelegramAPIError):
            await callback.answer()
        await apply_url(callback.message, state, await _pending(state), data["suggested_url"])
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)

    @router.message(EventStates.waiting_url, F.text)
    async def receive_url(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        ticket = ticket_input(message.text or "", message.entities)
        if ticket.suggested_url:
            await offer_url(message, state, pending, ticket.suggested_url)
            return
        if not ticket.url:
            await _answer_for_pending(
                message,
                services.database, state,
                pending,
                URL_REQUEST_TEXT,
            )
            return
        await apply_url(message, state, pending, ticket.url)

    async def apply_url(message: Message, state: FSMContext, pending: PendingEvent, url: str) -> None:
        if pending.event_url != url:
            await state.update_data(accepted_source=None, confirmed_artist_pair=None)
            if pending.source_provider:
                _clear_source_facts(pending, services.settings.default_time)
        pending.event_url = url
        pending.source_url = pending.event_url
        try:
            await _enrich_or_advance(message, state, pending, services)
        except TelegramAPIError:
            if await state.get_state() != EventStates.waiting_url.state and not (await state.get_data()).get("source_retry"):
                raise
            await _notify_lookup(
                message, state, pending,
                "Telegram не показал следующий шаг. Пришли билетную ссылку ещё раз.",
            )

    @router.message(EventStates.waiting_source_city, F.text)
    async def receive_source_city_address(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        source = SourceEvent.model_validate((await state.get_data())["source_city_event"])
        address = (message.text or "").strip()
        parts = parse_address(address, venue_name=pending.venue_name or source.venue_name)
        localities = {city_key(value) for value in (*parts.cities, parts.possible_city) if value}
        if localities != {city_key(pending.city)} or not is_complete_address(parts):
            await _ask_for_city_address(message, state, pending, source, services.database)
            return
        venue_name = pending.venue_name or pending.unknown_venue_name or source.venue_name
        if venue_name:
            keep_venue = pending.venue_key and pending.venue_address and same_venue_address(
                pending.venue_address, address, pending.city,
            )
            pending.venue_name = venue_name
            if not keep_venue:
                pending.venue_key = None
                pending.unknown_venue_name = venue_name
                pending.venue_save_decided = False
            pending.user_fields = list(dict.fromkeys([*pending.user_fields, "venue"]))
        pending.venue_address = address
        pending.address_needs_confirmation = False
        pending.user_fields = list(dict.fromkeys([*pending.user_fields, "venue_address"]))
        source = source.model_copy(update={
            "venue_city": pending.city, "venue_city_candidate": None, "venue_city_conflicts": (),
        })
        await _apply_source_or_ask(message, state, pending, source, services, selected=True)

    @router.callback_query(EventStates.waiting_artist, F.data == "source:retry_url")
    async def retry_source(callback: CallbackQuery, state: FSMContext) -> None:
        pending = await _pending(state)
        if not callback.message or not pending.event_url or not (await state.get_data()).get("source_retry"):
            await callback.answer("Запрос уже закрыт.", show_alert=True)
            return
        with suppress(TelegramAPIError):
            await callback.answer()
        await apply_url(callback.message, state, pending, pending.event_url)
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)

    @router.message(EventStates.waiting_artist, F.text)
    async def receive_artist(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        artist = (message.text or "").strip()
        data = await state.get_data()
        if data.get("source_retry"):
            ticket = ticket_input(message.text or "", message.entities)
            if ticket.url:
                await apply_url(message, state, pending, ticket.url)
                return
            if ticket.suggested_url:
                await offer_url(message, state, pending, ticket.suggested_url)
                return
            if ticket.spans:
                await _ask_for_source_url(message, state, pending, services.database, URL_REQUEST_TEXT)
                return
            # A retry may have uncovered a cancelled event or the wrong city
            # even if Telegram did not deliver the warning card.
            if data.get("card_retry"):
                await _notify_lookup(message, state, pending, "Сначала восстанови карточку командой /retry_request.")
                return
            if _requires_source_check(data, pending):
                await _ask_for_source_url(
                    message, state, pending, services.database, "Пришли ссылку на действующий сеанс в своём городе.",
                    allow_reset=True,
                )
                return
        if not artist:
            await _answer_for_pending(message, services.database, state, pending, "Кто выступает? Пришли название артиста.")
            return
        pending.artist = artist
        pending.user_fields = list(dict.fromkeys([*pending.user_fields, "artist"]))
        await _store_pending(state, pending)
        accepted = (await state.get_data()).get("accepted_source")
        if accepted:
            await _apply_source_or_ask(message, state, pending, SourceEvent.model_validate(accepted), services)
        else:
            await _advance_or_generate(message, state, services)

    @router.message(EventStates.waiting_reschedule, F.text)
    async def receive_reschedule(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        move = parse_reschedule(message.text or "", pending.date or "", pending.previous_date)
        if not move:
            await _answer_for_pending(
                message, services.database, state, pending,
                "Нужны разные даты. Пришли прежнюю дату или обе, например «с 5 мая на 8 июня».",
                reply_markup=event_option_keyboard(promo=False, enabled=bool(pending.previous_date)),
            )
            return
        pending.previous_date = move.previous_date
        if pending.date and not same_event_date(pending.date, move.date, known_year=pending.source_time_year):
            # A confirmed time from the old session may be wrong on the new day.
            if "time" in pending.user_fields:
                pending.time_needs_confirmation = True
            require_local_time(pending)
        pending.date = move.date
        if "date" in pending.source_fields:
            pending.source_fields.remove("date")
        if "date" not in pending.user_fields:
            pending.user_fields.append("date")
        if move.time:
            _set_editor_time(pending, move.time)
        await _advance_or_generate(message, state, services, pending=pending)

    @router.message(EventStates.waiting_promo, F.text)
    async def receive_promo(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        code = (message.text or "").strip()
        if not PROMO_CODE_RE.fullmatch(code):
            await _answer_for_pending(
                message, services.database, state, pending,
                "Пришли один промокод до 64 знаков. Подойдут буквы, цифры, дефис и подчёркивание.",
                reply_markup=event_option_keyboard(promo=True, enabled=bool(pending.promo_code)),
            )
            return
        pending.promo_code = code
        await _advance_or_generate(message, state, services, pending=pending)

    @router.callback_query(EventStates.waiting_promo, F.data.in_({"source:promo:default", "source:promo:clear"}))
    @router.callback_query(EventStates.waiting_reschedule, F.data == "source:reschedule:clear")
    async def choose_event_option(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        pending = await _pending(state)
        if callback.data == "source:reschedule:clear":
            pending.previous_date = None
        elif callback.data == "source:promo:default":
            pending.promo_code = DEFAULT_PROMO
        elif callback.data == "source:promo:clear":
            pending.promo_code = None
        with suppress(TelegramAPIError):
            await callback.answer()
        await _advance_or_generate(callback.message, state, services, pending=pending)
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)

    @router.message(StateFilter(EventStates.waiting_date, EventStates.waiting_time), F.text)
    async def receive_date(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        time_only = await state.get_state() == EventStates.waiting_time.state
        schedule = parse_editor_schedule(message.text or "", time_reply=time_only)
        date = schedule.date if not time_only or schedule.time else None
        if not (date or schedule.time or schedule.needs_time or schedule.needs_date):
            await _answer_for_pending(
                message, services.database, state, pending,
                "Пришли точное время, например: 19:00." if time_only
                else "Пришли дату, время или оба значения, например: 22 ноября, 19:00.",
            )
            return
        if schedule.needs_date:
            pending.date_needs_confirmation = True
        if date:
            pending.date_needs_confirmation = False
            pending.invalid_date = not is_calendar_date(date)
            if not pending.invalid_date:
                if pending.date and not same_event_date(pending.date, date, known_year=pending.source_time_year):
                    require_local_time(pending)
                pending.date = date
                pending.user_fields = list(dict.fromkeys([*pending.user_fields, "date"]))
        if schedule.needs_time:
            pending.time_needs_confirmation = True
        if schedule.time:
            _set_editor_time(pending, schedule.time)
        await _store_pending(state, pending)
        await _advance_or_generate(message, state, services)

    @router.message(EventStates.waiting_venue_name, F.text)
    async def receive_venue_name(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        name = (message.text or "").strip()
        if not name:
            await _answer_for_pending(message, services.database, state, pending, "На какой площадке будет мероприятие?")
            return
        pending.user_fields = list(dict.fromkeys([*pending.user_fields, "venue"]))
        known = await services.venues.for_city(pending.city).find(name, address=pending.venue_address)
        if known:
            name = known.name
        if pending.venue_address:
            if known and same_venue_address(known.address, pending.venue_address, pending.city):
                pending.venue_key = known.key
                pending.venue_name = known.name
                pending.unknown_venue_name = None
                pending.venue_save_decided = True
            else:
                pending.venue_key = None
                pending.venue_name = name
                pending.unknown_venue_name = name
                pending.venue_save_decided = False
            await _advance_or_generate(message, state, services, pending=pending)
            return
        if known and not pending.address_needs_confirmation:
            pending.venue_key, pending.venue_name, pending.venue_address = known.key, known.name, known.address
            pending.unknown_venue_name = None
            pending.venue_save_decided = True
            await _store_pending(state, pending)
            await _advance_or_generate(message, state, services)
            return
        pending.venue_key = None
        pending.venue_name = None
        pending.venue_address = None
        pending.unknown_venue_name = name
        pending.venue_save_decided = False
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            f"Не знаю эту площадку.\n\nПлощадка: «{name}»\n\nПришли её адрес.",
            next_state=EventStates.waiting_venue_address,
        )

    @router.message(EventStates.waiting_venue_address, F.text)
    async def receive_venue_address(message: Message, state: FSMContext) -> None:
        pending = await _pending(state)
        _remember_message(pending, message.message_id)
        address = (message.text or "").strip()
        if not is_local_address(address, pending.city, venue_name=pending.unknown_venue_name):
            await _answer_for_pending(
                message, services.database, state, pending,
                f"Пришли полный адрес площадки в городе «{pending.city}» с номером дома. "
                "Если номера нет, укажи «Ориентир:» и опиши, как найти площадку.",
            )
            return
        if not pending.unknown_venue_name:
            await state.clear()
            await message.answer("Черновик уточнений потерялся. Пришли афишу ещё раз.")
            return
        pending.venue_name = pending.unknown_venue_name
        pending.venue_address = address
        pending.address_needs_confirmation = False
        pending.user_fields = list(dict.fromkeys([*pending.user_fields, "venue", "venue_address"]))
        known = await services.venues.for_city(pending.city).find(pending.venue_name, address=address)
        if known and same_venue_address(known.address, address, pending.city):
            pending.venue_key = known.key
            pending.venue_name = known.name
            pending.unknown_venue_name = None
            pending.venue_save_decided = True
            await _advance_or_generate(message, state, services, pending=pending)
            return
        pending.venue_save_decided = False
        await _store_pending(state, pending)
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            "Сохранить площадку для будущих постов?",
            next_state=EventStates.waiting_venue_save,
            reply_markup=venue_save_keyboard(),
        )

    @router.callback_query(EventStates.waiting_venue_save, F.data.in_({"venue:save", "venue:once"}))
    async def choose_venue_save(callback: CallbackQuery, state: FSMContext) -> None:
        pending = await _pending(state)
        if (
            not pending.venue_save_decided and callback.data == "venue:save"
            and pending.venue_name and pending.venue_address
        ):
            venue = await services.venues.for_city(pending.city).add_custom_venue(pending.venue_name, pending.venue_address)
            pending.venue_key = venue.key
            pending.venue_name = venue.name
            if "venue_address" not in pending.user_fields:
                pending.venue_address = venue.address
            pending.unknown_venue_name = None
        pending.venue_save_decided = True
        await _store_pending(state, pending)
        with suppress(TelegramAPIError):
            await callback.answer("Площадка сохранена" if pending.venue_key else "Использую только в этом посте")
        if callback.message:
            await _advance_or_generate(callback.message, state, services)
            if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
                await _remove_card_buttons(callback.message)

    @router.callback_query(EventStates.waiting_source_choice, F.data.startswith("source:pick:"))
    async def choose_source_event(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        data = await state.get_data()
        try:
            index = int(callback.data.rsplit(":", 1)[1])
            if index < 0:
                raise ValueError
            source = SourceEvent.model_validate(data["source_candidates"][index])
        except (KeyError, IndexError, TypeError, ValueError):
            await callback.answer("Вариант события потерялся", show_alert=True)
            return
        if source.event_status in BLOCKED_SESSION_STATUSES:
            await callback.answer("Этот сеанс нельзя подтвердить. Выбери другой вариант или уточни ссылку.", show_alert=True)
            return
        pending = await _pending(state)
        try:
            if data.get("source_unavailable"):
                prompt = "Пришли ссылку именно на выбранный сеанс, чтобы дата, время и билеты совпали."
                await _ask_for_source_url(
                    callback.message, state, pending, services.database, prompt,
                    state_updates={"expected_source": source.model_dump(mode="json")},
                )
            else:
                await _apply_source_or_ask(callback.message, state, pending, source, services, selected=True)
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await callback.answer("Не удалось показать следующий шаг. Повтори выбор.", show_alert=True)
            return
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)
            with suppress(TelegramAPIError):
                await callback.answer("Выбрано")
        else:
            with suppress(TelegramAPIError):
                await callback.answer("Не удалось показать следующий шаг. Повтори выбор.", show_alert=True)

    @router.callback_query(
        StateFilter(EventStates.waiting_source_choice, EventStates.waiting_source_city, EventStates.waiting_source_artist,
                    EventStates.waiting_url),
        F.data == "source:change_url",
    )
    async def change_source_url(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            return
        pending = await _pending(state)
        try:
            await _ask_for_source_url(
                callback.message, state, pending, services.database, "Пришли ссылку на нужный сеанс.",
                state_updates={"expected_source": None},
            )
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await callback.answer("Не удалось показать запрос ссылки. Нажми кнопку ещё раз.", show_alert=True)
            return
        with suppress(TelegramAPIError):
            await callback.answer()
        await _remove_card_buttons(callback.message)

    @router.callback_query(EventStates.waiting_source_artist, F.data == "source:confirm_artist")
    async def confirm_source_artist(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            return
        pending = await _pending(state)
        source = SourceEvent.model_validate((await state.get_data())["source_artist_event"])
        await state.update_data(confirmed_artist_pair=_artist_pair(pending, source))
        with suppress(TelegramAPIError):
            await callback.answer()
        await _apply_source_or_ask(callback.message, state, pending, source, services, selected=True)
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)

    @router.callback_query(EventStates.waiting_source_confirmation, F.data == "source:confirm")
    async def confirm_source_event(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        pending = await _pending(state)
        pending.source_confirmed = True
        with suppress(TelegramAPIError):
            await callback.answer("Подтверждено")
        await _advance_or_generate(callback.message, state, services, pending=pending)
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)

    @router.callback_query(EventStates.waiting_poster_confirmation, F.data == "source:keep_poster")
    async def keep_poster(callback: CallbackQuery, state: FSMContext) -> None:
        if callback.message is None:
            return
        await _answer_for_pending(
            callback.message, services.database, state, await _pending(state),
            URL_REQUEST_TEXT, next_state=EventStates.waiting_url,
        )
        if (await state.get_data()).get("prompt_message_id") != callback.message.message_id:
            await _remove_card_buttons(callback.message)
        with suppress(TelegramAPIError):
            await callback.answer()

    @router.callback_query(F.data == "source:back")
    async def previous_question(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        steps = data.get("poster_steps", [])
        if callback.message is None or len(steps) < 2:
            await callback.answer("Это первый этап.", show_alert=True)
            return
        target = steps[-2]
        pending = PendingEvent.model_validate(target["pending"])
        pending.workflow_message_ids = list(data["pending"]["workflow_message_ids"])
        try:
            sent = await _answer_for_event(
                callback.message, pending, target["text"],
                reply_markup=InlineKeyboardMarkup.model_validate(target["keyboard"]),
                disable_web_page_preview=True if target["context"]["suggested_url"] else None,
            )
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await callback.answer("Не удалось вернуться. Нажми ещё раз.", show_alert=True)
            return
        # Commit only after Telegram accepts the new prompt. The poster lock
        # and fresh message ID make a second click on the older card stale.
        await services.database.remember_prompt(pending.telegram_user_id, sent.message_id, pending.telegram_message_id)
        await state.update_data(
            **target["context"], pending=pending.model_dump(mode="json"), prompt_message_id=sent.message_id,
            poster_steps=steps[:-1], first_link_prompt=False, card_retry=None,
        )
        await state.set_state(target["state"])
        with suppress(TelegramAPIError):
            await callback.answer()
        await _remove_card_buttons(callback.message)

    @router.callback_query(F.data == "source:cancel")
    async def cancel_source_event(callback: CallbackQuery, state: FSMContext) -> None:
        card = callback.message
        if card is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        pending = await _pending(state)
        await _cancel_request(card, state, pending, services, callback)


    @router.callback_query(EventStates.waiting_source_confirmation, F.data.startswith("source:edit:"))
    async def edit_source_event(callback: CallbackQuery, state: FSMContext) -> None:
        field = callback.data.rsplit(":", 1)[1]
        pending = await _pending(state)
        prompts = {
            "reschedule": (EventStates.waiting_reschedule,
                           f"Сейчас в карточке {pending.date}. Если это новая дата, пришли только прежнюю.\n"
                           "Чтобы поменять дату, напиши «на 8 июня» или «с 5 мая на 8 июня 20:00»."),
            "promo": (EventStates.waiting_promo, f"Выбери {DEFAULT_PROMO} или пришли свой промокод одним сообщением."),
            "artist": (EventStates.waiting_artist, "Пришли правильное название артиста."),
            "date": (EventStates.waiting_date, "Пришли правильную дату, время или оба значения."),
            "venue": (EventStates.waiting_venue_name, "Пришли правильное название площадки."),
            "address": (EventStates.waiting_venue_address, "Пришли правильный адрес этой площадки с номером дома."),
        }
        if field not in prompts or callback.message is None:
            await callback.answer("Уточнение недоступно", show_alert=True)
            return
        pending.source_confirmed = False
        if field in {"venue", "address"}:
            name = (pending.venue_name or pending.unknown_venue_name) if field == "address" else None
            if field == "address" and not name:
                await callback.answer("Сначала уточни название площадки.", show_alert=True)
                return
            pending.venue_key = None
            pending.venue_name = None
            pending.venue_address = None
            pending.unknown_venue_name = name
            pending.venue_save_decided = False
        next_state, text = prompts[field]
        options = None
        if field in {"reschedule", "promo"}:
            options = event_option_keyboard(
                promo=field == "promo", enabled=bool(pending.promo_code if field == "promo" else pending.previous_date),
            )
        try:
            sent = await _answer_for_pending(
                callback.message, services.database, state, pending, text, next_state=next_state, reply_markup=options,
            )
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await callback.answer("Не удалось показать уточнение. Повтори выбор.", show_alert=True)
            return
        if sent:
            await _remove_card_buttons(callback.message)
        with suppress(TelegramAPIError):
            await callback.answer()

    @router.callback_query(F.data.startswith("deliver:"))
    async def retry_preview(callback: CallbackQuery) -> None:
        draft_id = callback.data.split(":", 1)[1]
        draft = await services.database.get_draft(draft_id)
        if draft is None or draft.telegram_user_id != callback.from_user.id or callback.message is None:
            await callback.answer("Черновик не найден.", show_alert=True)
            return
        if draft.status not in {DraftStatus.PENDING_DELIVERY, DraftStatus.PENDING_GENERATION}:
            await callback.answer("Это превью уже отправлено.")
            return
        if draft.pending_preview and draft.pending_preview.needs_correction:
            await callback.answer("Исправь подпись. Для нового приглашения используй /retry_preview.", show_alert=True)
            return
        if draft.pending_preview and draft.pending_preview.needs_photo:
            await callback.answer("Для отправки нужна афиша. Открой /retry_preview.", show_alert=True)
            return
        if draft.status == DraftStatus.PENDING_GENERATION:
            status = await _draft_progress(callback, services, draft.id, "⚙️ Делаю пост…")
            if status is None:
                return
            with services.operations.track(draft.telegram_user_id, status.message_id) as operation:
                with suppress(TelegramAPIError):
                    await callback.answer("Повторяю генерацию…")
                await services.database.update_draft_status(draft.id, DraftStatus.CREATING)
                await _remove_card_buttons(callback.message)
                await _run_generation(callback.message, status, draft, services, operation)
        else:
            await callback.answer("Повторяю отправку…")
            if await _deliver_prepared_preview(callback.message, draft, services):
                await _remove_card_buttons(callback.message)

    @router.callback_query(F.data.startswith("regen:"))
    async def regenerate(callback: CallbackQuery) -> None:
        draft_id = callback.data.split(":", 1)[1]
        draft = await services.database.get_draft(draft_id)
        if draft is None or draft.telegram_user_id != callback.from_user.id or callback.message is None:
            await callback.answer("Черновик или шаблон не найден", show_alert=True)
            return
        if await _preview_is_pending(callback, draft):
            return
        if draft.verification_started:
            await callback.answer("Чистовое превью уже выбрано.", show_alert=True)
            return
        template = await _preview_template(services, draft, callback.message)
        if template is None:
            await callback.answer("Шаблон не найден", show_alert=True)
            return
        manual_caption = None
        if draft.caption_text is not None:
            manual_caption = services.builder.parse_manual_caption(draft.caption_text, draft, template)
            if manual_caption is None:
                await callback.answer(MANUAL_REGEN_UNAVAILABLE, show_alert=True)
                return
        event = manual_caption.event if manual_caption else draft
        status = await _draft_progress(callback, services, draft.id, "Готовлю новое описание…")
        if status is None:
            return
        try:
            with services.operations.track(draft.telegram_user_id, status.message_id) as operation:
                with suppress(TelegramAPIError):
                    await callback.answer("Делаю новый вариант…")
                await services.database.update_draft_status(draft.id, DraftStatus.CREATING)
                result = await operation.run(lambda: services.queue.run(
                    lambda: services.agent.regenerate_description(_agent_request(services, event, previous=event.description))
                ))
            if manual_caption:
                built = services.builder.replace_manual_description(manual_caption, result.description, template)
            else:
                built = services.builder.build(draft.model_copy(update={"description": result.description}), template)
        except OperationStopped:
            await services.database.update_draft_status(draft.id, draft.status)
            return
        except (CaptionTooLongError, TicketLineError) as error:
            await services.database.update_draft_status(draft.id, DraftStatus.ERROR)
            await _answer_for_draft(
                callback.message,
                services,
                draft.id,
                str(error) if isinstance(error, TicketLineError)
                else "Описание не помещается в caption. Попробуй отредактировать его вручную.",
            )
            return
        except (AgentUnavailableError, AgentResponseError) as error:
            logger.exception("Agent regeneration error for draft %s", draft.id)
            await services.database.update_draft_status(draft.id, DraftStatus.ERROR)
            await _answer_for_draft(callback.message, services, draft.id, agent_error_message(error))
            return
        finally:
            with suppress(TelegramAPIError):
                await status.delete()
        await services.database.record_preview_edit(draft.id, callback.message.message_id, built.text)
        try:
            await callback.message.edit_caption(
                caption=built.text, caption_entities=built.entities, reply_markup=draft_keyboard(draft.id),
            )
        except TelegramAPIError as error:
            if not _markup_unchanged(error):
                logger.warning("Preview edit for draft %s failed: %s", draft.id, type(error).__name__)
                await services.database.update_draft_status(draft.id, DraftStatus.READY)
                with suppress(TelegramAPIError):
                    await _answer_for_draft(
                        callback.message, services, draft.id,
                        "Telegram не подтвердил правку. Проверь текст в превью; можно снова нажать «Новый текст».",
                    )
                return
        await services.database.update_draft_description(
            draft.id, result.description, result.warnings, caption_text=built.text if manual_caption else None,
            preview_message_id=callback.message.message_id, preview_text=built.text,
        )

    @router.callback_query(F.data.startswith("edit:"))
    async def edit_draft(callback: CallbackQuery) -> None:
        draft_id = callback.data.split(":", 1)[1]
        draft = await services.database.get_draft(draft_id)
        if draft is None or draft.telegram_user_id != callback.from_user.id or callback.message is None:
            await callback.answer("Черновик не найден", show_alert=True)
            return
        correction = draft.status == DraftStatus.PENDING_DELIVERY and bool(
            draft.pending_preview and draft.pending_preview.needs_correction,
        )
        if not correction and await _preview_is_pending(callback, draft):
            return
        if draft.verification_started:
            await callback.answer("Чистовое превью уже выбрано.", show_alert=True)
            return
        if not correction:
            await _preview_template(services, draft, callback.message)
        await callback.answer()
        await _ask_for_full_edit(
            callback.message, services, draft_id,
            "Пришли исправленный пост целиком.",
        )

    @router.message(EventStates.waiting_full_edit, F.text)
    async def receive_full_edit(message: Message, edit_draft_id: str) -> None:
        draft = await services.database.get_draft(edit_draft_id)
        template = (draft.template or await services.templates.load()) if draft else None
        if draft is None or draft.telegram_user_id != message.from_user.id or template is None:
            await message.answer("Черновик или шаблон не найден. Пришли афишу ещё раз.")
            return
        text = (message.text or "").lstrip()
        footer = template.footer.text
        if not footer or not text.endswith(footer):
            text = text.rstrip()
        if draft.verification_started or draft.status == DraftStatus.DELETING:
            await message.answer("Чистовое превью уже выбрано.")
            return
        if draft.status == DraftStatus.PENDING_DELIVERY and not (draft.pending_preview and draft.pending_preview.needs_correction):
            await message.answer("Превью ещё отправляется. Для повтора используй /retry_preview.")
            return
        await services.database.append_draft_message(draft.id, message.message_id)
        if utf16_length(text) > services.settings.caption_limit:
            await _ask_for_full_edit(
                message,
                services,
                draft.id,
                "Подпись длиннее лимита Telegram. Пришли сокращённый пост.",
            )
            return
        try:
            entities = services.builder.reapply_known_entities(text, draft, template)
        except TicketLineError as error:
            await _ask_for_full_edit(
                message, services, draft.id, f"{error} Пришли исправленный пост целиком.",
            )
            return
        allow_regeneration = services.builder.parse_manual_caption(text, draft, template) is not None
        prepared = PreparedPreview(
            text=text, entities=stored_entities(entities), manual=True, allow_regeneration=allow_regeneration,
        )
        await services.database.prepare_draft_delivery(draft, prepared, template)
        draft = draft.model_copy(update={"pending_preview": prepared, "status": DraftStatus.PENDING_DELIVERY})
        if await _deliver_prepared_preview(message, draft, services) and not allow_regeneration:
            await _answer_for_draft(message, services, draft.id, MANUAL_REGEN_UNAVAILABLE)

    @router.callback_query(F.data.startswith("poster:"))
    async def ask_for_draft_photo(callback: CallbackQuery) -> None:
        draft_id = callback.data.split(":", 1)[1]
        draft = await services.database.get_draft(draft_id)
        if (draft is None or draft.telegram_user_id != callback.from_user.id or not callback.message
                or draft.status != DraftStatus.PENDING_DELIVERY or not (draft.pending_preview and draft.pending_preview.needs_photo)):
            await callback.answer("Это приглашение больше не нужно.", show_alert=True)
            return
        await callback.answer()
        await _ask_for_full_edit(callback.message, services, draft_id, REPLACEMENT_POSTER_PROMPT)

    @router.message(EventStates.waiting_draft_photo, F.photo)
    async def receive_draft_photo(message: Message, bot: Bot, edit_draft_id: str, edit_prompt_id: int) -> None:
        draft = await services.database.get_draft(edit_draft_id)
        if (draft is None or draft.telegram_user_id != message.from_user.id or draft.status != DraftStatus.PENDING_DELIVERY
                or not (draft.pending_preview and draft.pending_preview.needs_photo)):
            await message.answer("Это приглашение уже закрыто.")
            return
        await services.database.append_draft_message(draft.id, message.message_id)
        file_id = message.photo[-1].file_id
        local_path = None

        async def download() -> None:
            nonlocal local_path
            local_path = await services.images.save_photo(bot, file_id)

        try:
            status = await _answer_for_draft(
                message, services, draft.id, "Загружаю замену афиши…", reply_markup=with_cancel(action="work:cancel"),
            )
        except TelegramAPIError:
            with suppress(TelegramAPIError):
                await _ask_for_full_edit(message, services, draft.id, "Не удалось начать замену. " + REPLACEMENT_POSTER_PROMPT)
            return
        try:
            with services.operations.track(draft.telegram_user_id, status.message_id) as operation:
                await operation.run(download)
        except OperationStopped:
            await services.database.cancel_draft_edit_prompt(draft.id, draft.telegram_user_id, edit_prompt_id)
            if local_path and str(local_path) != draft.local_image_path:
                with suppress(OSError, ValueError):
                    services.images.delete_photo(str(local_path))
            with suppress(TelegramAPIError):
                await _answer_for_draft(message, services, draft.id, "Замена отменена. Подпись сохранена. "
                                        "Чтобы заменить фото позже, используй /retry_preview.")
            return
        except Exception as error:
            logger.warning("Could not save replacement poster for draft %s: %s", draft.id, type(error).__name__)
            await _ask_for_full_edit(message, services, draft.id, "Не удалось скачать афишу. " + REPLACEMENT_POSTER_PROMPT)
            return
        finally:
            with suppress(TelegramAPIError):
                await status.delete()
        assert local_path is not None
        await services.database.replace_preview_poster(draft.id, file_id, local_path)
        updated = draft.model_copy(update={
            "image_file_id": file_id, "local_image_path": str(local_path),
            "pending_preview": draft.pending_preview.model_copy(update={"needs_photo": False}),
        })
        await _deliver_prepared_preview(message, updated, services)

    @router.callback_query(F.data.startswith("verify:"))
    @router.callback_query(F.data.startswith("verify_retry:"))
    async def verify_draft(callback: CallbackQuery, bot: Bot) -> None:
        action, draft_id = callback.data.split(":", 1)
        draft = await services.database.get_draft(draft_id)
        if draft is None or draft.telegram_user_id != callback.from_user.id:
            await callback.answer("Черновик не найден", show_alert=True)
            return
        if await _preview_is_pending(callback, draft):
            return
        resume = action == "verify_retry"
        completed = await _finalize_draft(callback, bot, services.database, draft_id, resume=resume)
        if (resume and completed and callback.message and callback.message.message_id != draft.verified_message_id
                and callback.message.message_id not in draft.workflow_message_ids):
            with suppress(TelegramAPIError):
                await callback.message.delete()

    @router.callback_query(F.data.startswith("delete:"))
    @router.callback_query(F.data.startswith("discard_pending:"))
    async def delete_draft(callback: CallbackQuery) -> None:
        action, draft_id = callback.data.split(":", 1)
        draft = await services.database.get_draft(draft_id)
        if draft is None or draft.telegram_user_id != callback.from_user.id or callback.message is None:
            await callback.answer("Черновик не найден", show_alert=True)
            return
        if action == "discard_pending" and (
            draft.status not in {DraftStatus.PENDING_GENERATION, DraftStatus.PENDING_DELIVERY}
            or draft.workflow_message_ids[-1:] != [callback.message.message_id]
        ):
            await callback.answer("Эта карточка уже устарела.", show_alert=True)
            return
        if (action == "delete" and draft.status == DraftStatus.PENDING_DELIVERY
                and not (draft.pending_preview and (draft.pending_preview.needs_correction or draft.pending_preview.needs_photo))
                and await _preview_is_pending(callback, draft)):
            return
        if draft.verification_started:
            await callback.answer("Чистовое превью уже выбрано.", show_alert=True)
            return
        warning = await _discard_draft(callback.message, draft, services)
        await callback.answer(warning or "Черновик удалён", show_alert=bool(warning))

    @router.message(StateFilter(None), F.text)
    async def text_without_poster(message: Message) -> None:
        await message.answer("Пришли фото афиши со ссылкой в подписи.")

    return router


async def _discard_draft(message: Message, draft: EventDraft, services: AppServices) -> str | None:
    # Called under the draft lock. Persist the decision before any cleanup so
    # startup cannot resume a cancelled generation as a retryable draft.
    if draft.status != DraftStatus.DELETING:
        await services.database.update_draft_status(draft.id, DraftStatus.DELETING)
    progress = draft.verification_cleanup
    ids = progress.remaining_message_ids if progress else list(dict.fromkeys(
        [*draft.workflow_message_ids, message.message_id],
    ))
    image_failed = False
    try:
        services.images.delete_photo(draft.local_image_path)
    except ValueError:
        # A legacy path outside the managed image directory is never deleted.
        logger.warning("Skipped unmanaged image for draft %s", draft.id)
    except OSError:
        image_failed = True
    remaining, undeletable, _ = await _delete_workflow_messages(message.bot, message.chat.id, ids, clear_controls=True)
    undeletable = undeletable or bool(progress and progress.has_undeletable_messages)
    if remaining or image_failed:
        await services.database.save_verification_cleanup(
            draft.id, VerificationCleanup(remaining_message_ids=remaining, has_undeletable_messages=undeletable),
        )
        return "Очистка прервалась. Используй /retry_delete."
    await services.database.delete_draft(draft.id)
    if undeletable:
        return "Черновик закрыт. Telegram не дал удалить часть сообщений."
    return None


async def _cancel_request(
    card: Message, state: FSMContext, pending: PendingEvent, services: AppServices,
    callback: CallbackQuery | None = None,
) -> None:
    # Lock out generation before accessing the filesystem or Telegram.
    await state.set_state(EventStates.cancelling)
    await state.update_data(card_retry=None, prompt_message_id=card.message_id, pending=pending.model_dump(mode="json"))
    await services.database.remember_prompt(pending.telegram_user_id, card.message_id, pending.telegram_message_id)
    data = await state.get_data()
    ids = data.get("cancel_remaining_messages")
    if ids is None:
        ids = _message_ids_to_delete(pending.workflow_message_ids, keep_message_id=card.message_id)

    image_failed = False
    try:
        if pending.local_image_path:
            services.images.delete_photo(pending.local_image_path)
    except (OSError, ValueError):
        logger.warning("Could not delete image for cancelled request %s", pending.telegram_message_id)
        image_failed = True
    remaining, undeletable, retry_after = await _delete_workflow_messages(card.bot, card.chat.id, ids)
    undeletable = undeletable or data.get("cancel_undeletable", False)
    await state.update_data(cancel_remaining_messages=remaining, cancel_undeletable=undeletable)

    retry = bool(remaining) or image_failed
    text = "отменена реализация поста"
    if retry_after:
        text += f"\n\nTelegram ограничил запросы. Повтори очистку через {retry_after} сек."
    elif retry:
        text += "\n\nОчистка прервалась. Нажми «Повторить очистку»."
    elif undeletable:
        text += "\n\nTelegram не дал удалить часть сообщений этой заявки."
    try:
        await card.edit_text(text, reply_markup=cancellation_retry_keyboard() if retry else None)
    except TelegramAPIError as error:
        # A timeout may have occurred after Telegram saved the edit.
        if not isinstance(error, TelegramBadRequest) or "message is not modified" not in error.message.lower():
            if callback:
                with suppress(TelegramAPIError):
                    await callback.answer("Заявка отменена. Повтори очистку чуть позже.", show_alert=True)
            else:
                with suppress(TelegramAPIError):
                    notice = await card.answer(text, reply_markup=cancellation_retry_keyboard())
                    await services.database.remember_prompt(
                        pending.telegram_user_id, notice.message_id, pending.telegram_message_id,
                    )
                    # The fallback now serves as the receipt. The original
                    # progress message was previously excluded from cleanup.
                    await state.update_data(
                        prompt_message_id=notice.message_id,
                        cancel_remaining_messages=[*remaining, card.message_id],
                    )
            return
    if not retry:
        await services.database.forget_request_prompts(pending.telegram_user_id, pending.telegram_message_id)
        await state.clear()
    if callback:
        with suppress(TelegramAPIError):
            await callback.answer()


async def _run_poster_step(
    message: Message, state: FSMContext, pending: PendingEvent, services: AppServices,
    text: str, start: Callable[[], Coroutine[Any, Any, Result]],
) -> Result:
    try:
        status = await _answer_for_event(message, pending, text, reply_markup=with_cancel(action="work:cancel"))
    except TelegramAPIError:
        # A lost progress notice must not discard the editor's photo or URL.
        return await start()
    stopped = False
    try:
        with services.operations.track(pending.telegram_user_id, status.message_id) as operation:
            return await operation.run(start)
    except OperationStopped:
        stopped = True
        await _cancel_request(status, state, pending, services)
        raise
    finally:
        if not stopped:
            if pending.event_url:
                await _store_pending(state, pending)
            with suppress(TelegramAPIError):
                await status.delete()


def _requires_source_check(data: dict[str, Any], pending: PendingEvent) -> bool:
    return bool(data.get("expected_source") or data.get("needs_city_check") or data.get("needs_schedule_check")
                or data.get("artist_check_url") == pending.event_url)


def _qtickets_failure_notice(reason: str) -> str:
    if reason.startswith("http_"):
        return f"Qtickets вернул ошибку HTTP {reason[5:]}."
    return {
        "timeout": "Не удалось вовремя загрузить страницу Qtickets.",
        "dns": "Не удалось найти сервер Qtickets по имени.",
        "tls": "Не удалось установить защищённое соединение с Qtickets.",
        "connection": "Не удалось установить или сохранить соединение с Qtickets.",
        "incomplete": "Страница Qtickets загрузилась не полностью.",
        "size": "Страница Qtickets слишком большая.",
        "content_type": "Qtickets вернул данные в неожиданном формате.",
        "encoding": "Не удалось прочитать кодировку страницы Qtickets.",
        "no_facts": "Страница Qtickets открылась, но не удалось распознать данные события.",
        "unsupported": "Qtickets перенаправил на неподдерживаемый адрес.",
    }.get(reason, "Не удалось загрузить страницу Qtickets.")


async def _enrich_or_advance(
    message: Message,
    state: FSMContext,
    pending: PendingEvent,
    services: AppServices,
) -> None:
    await _store_pending(state, pending)
    if not pending.event_url:
        await _advance_or_generate(message, state, services)
        return
    source_state = await state.get_data()
    expected_data = source_state.get("expected_source")
    expected = SourceEvent.model_validate(expected_data) if expected_data else None
    unavailable = False
    changed_session = False
    try:
        events = await _run_poster_step(
            message, state, pending, services, "🔎 Читаю страницу события…",
            lambda: services.sources.fetch(pending.event_url),
        )
    except OperationStopped:
        return
    except SourceSessionUnavailable as error:
        events = error.alternatives
        unavailable = True
    except SourcePageError as error:
        qtickets = is_qtickets_url(pending.event_url)
        reason = error.reason if isinstance(error, SourceFetchError) else (
            "unsupported" if isinstance(error, UnsupportedSourceError) else "no_facts"
        )
        logger.info("Source enrichment unavailable for message id=%s qtickets=%s reason=%s",
                    pending.telegram_message_id, qtickets, reason if qtickets else type(error).__name__)
        if _requires_source_check(source_state, pending):
            await _ask_for_source_url(
                message, state, pending, services.database,
                (_qtickets_failure_notice(reason) + " " if qtickets else "")
                + "Не удалось проверить событие по ссылке. Пришли рабочую ссылку на нужный сеанс.",
                allow_reset=True,
            )
            return
        if qtickets and not pending.artist:
            await _answer_for_pending(
                message, services.database, state, pending,
                _qtickets_failure_notice(reason) + "\n\nПовтори загрузку или пришли другую ссылку. "
                "Чтобы заполнить данные вручную, напиши имя артиста.",
                next_state=EventStates.waiting_artist, state_updates={"source_retry": True},
                reply_markup=source_retry_keyboard(),
            )
            return
        await _notify_lookup(
            message, state, pending,
            (_qtickets_failure_notice(reason) if qtickets else "Не получилось заполнить всё по странице.")
            + " Уточню только недостающие данные.",
        )
        await _advance_or_generate(message, state, services)
        return
    if expected and not unavailable:
        if not matches_afisha_session(pending.event_url, events, expected):
            if any(event.session_key == expected.session_key for event in events):
                unavailable = True
                changed_session = True
            else:
                await _ask_for_source_url(
                    message, state, pending, services.database,
                    "Ссылка не подтверждает выбранный сеанс. Пришли прямую ссылку на этот сеанс.",
                    allow_reset=True,
                )
                return
    blocked = [event for event in events if event.event_status in BLOCKED_SESSION_STATUSES]
    if blocked:
        await state.update_data(blocked_source_sessions={
            "url": pending.event_url, "events": [event.model_dump(mode="json") for event in blocked],
        })
    if blocked and len(blocked) == len(events):
        await _apply_source_or_ask(message, state, pending, blocked[0], services)
        return
    if unavailable or len(events) > 1:
        if blocked or unavailable:
            # Remember unavailable sessions even if the chooser cannot be delivered.
            await state.update_data(needs_schedule_check=True)
        text = "На странице несколько сеансов. Выбери нужный:"
        if unavailable:
            text = "Сеанс из ссылки не удалось подтвердить. Уточни ссылку на нужный сеанс."
            events = [event for event in events if event.session_key]
            if events:
                text = "Сеанс из ссылки больше не найден. Уточни ссылку или выбери другой сеанс и пришли его ссылку."
                if changed_session:
                    text = "Расписание или площадка сеанса изменились. Проверь данные, выбери сеанс и пришли его ссылку."
        keyboard, details = source_choice(events, unavailable=unavailable)
        if details:
            text += "\n\n" + details[:3000]
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            text,
            next_state=EventStates.waiting_source_choice,
            state_updates={
                "source_candidates": [event.model_dump(mode="json") for event in events],
                "source_unavailable": unavailable,
                "expected_source": None,
            },
            reply_markup=keyboard,
        )
        return
    await _apply_source_or_ask(message, state, pending, events[0], services)


async def _notify_lookup(message: Message, state: FSMContext, pending: PendingEvent, text: str) -> None:
    with suppress(TelegramAPIError):
        await _answer_for_event(message, pending, text)
        await _store_pending(state, pending)


def _clear_source_facts(pending: PendingEvent, default_time: str) -> None:
    if "artist" not in pending.user_fields:
        pending.artist = None
    if "date" not in pending.user_fields:
        pending.date = None
    if "time" not in pending.user_fields:
        pending.time = default_time
    if "venue" not in pending.user_fields:
        pending.venue_name = pending.unknown_venue_name = None
    if "venue_address" not in pending.user_fields and (
        "venue" not in pending.user_fields or "venue_address" in pending.source_fields
    ):
        pending.unknown_venue_name = pending.venue_name or pending.unknown_venue_name
        pending.venue_key = pending.venue_name = pending.venue_address = None
        pending.venue_save_decided = True
    pending.source_provider = pending.source_description = None
    pending.source_notice = None
    pending.source_fetched_at = pending.age_restriction = None
    pending.source_fields = []
    pending.source_enriched = pending.source_confirmed = pending.source_time_needs_confirmation = False
    pending.source_time_venue_name = pending.source_time_venue_address = pending.source_time_year = None


def _artist_pair(pending: PendingEvent, source: SourceEvent) -> list[str | None]:
    source_artist = normalize_venue_key(source.artist or "")
    if source_artist in {"концерт", "выступление", "шоу", "фестиваль", "вечеринка", "мероприятие"}:
        # Generic page titles supply no performer identity.
        source_artist = ""
    return [pending.event_url, normalize_venue_key(pending.artist or ""), source_artist]


def _matches_effective_session(pending: PendingEvent, source: SourceEvent, *, require_time: bool = True) -> bool:
    if not pending.date or not source.date or (require_time and not source.time):
        return False
    if source.time and pending.time != source.time:
        return False
    if not same_event_date(pending.date, source.date, other_year=source.date_year):
        return False
    cities = {city_key(city) for city in (source.venue_city, source.venue_city_candidate, *source.venue_city_conflicts) if city}
    if cities and cities != {city_key(pending.city)}:
        return False
    _, editor_artist, source_artist = _artist_pair(pending, source)
    if editor_artist and source_artist and editor_artist != source_artist:
        return False
    venue = normalize_venue_key(pending.venue_name or pending.unknown_venue_name or "")
    source_venue = normalize_venue_key(source.venue_name or "")
    if venue and source_venue and venue != source_venue:
        return False
    if pending.venue_address and source.venue_address:
        return same_venue_address(pending.venue_address, source.venue_address, pending.city)
    return bool(venue and venue == source_venue)


def _matches_blocked_source_session(pending: PendingEvent, data: dict[str, Any], state_updates: dict[str, Any] | None) -> bool:
    evidence = data.get("blocked_source_sessions")
    if not evidence or evidence["url"] != pending.event_url:
        return False
    accepted = (state_updates or {}).get("accepted_source", data.get("accepted_source"))
    if accepted:
        selected = SourceEvent.model_validate(accepted)
        if (selected.source_url == pending.event_url and selected.event_status in {"eventscheduled", "eventrescheduled"}
                and _matches_effective_session(pending, selected)):
            return False
    return any(_matches_effective_session(pending, SourceEvent.model_validate(event), require_time=False)
               for event in evidence["events"])


async def _ask_for_city_address(
    message: Message, state: FSMContext, pending: PendingEvent, source: SourceEvent, database: Database,
) -> None:
    if source.venue_city_candidate and city_key(source.venue_city_candidate) != city_key(pending.city):
        await state.update_data(needs_city_check=True, city_address_check_url=pending.event_url)
    await _answer_for_pending(
        message, database, state, pending,
        f"Уточни город площадки. На странице указан адрес «{(source.venue_address or '')[:180]}». "
        f"Если событие в городе «{pending.city}», пришли полный адрес с названием города. "
        "Можно также уточнить ссылку или отменить заявку.",
        next_state=EventStates.waiting_source_city,
        state_updates={"source_city_event": source.model_dump(mode="json")},
        reply_markup=source_choice_keyboard([], unavailable=True),
    )


async def _ask_for_source_url(
    message: Message, state: FSMContext, pending: PendingEvent, database: Database, text: str,
    *, allow_reset: bool = False, state_updates: dict[str, Any] | None = None,
) -> None:
    if allow_reset:
        text += "\n\nЧтобы выбрать другой сеанс, нажми «Уточнить ссылку». Можно отменить заявку."
        keyboard = source_choice_keyboard([], unavailable=True)
    else:
        keyboard = None
    await _answer_for_pending(
        message, database, state, pending, text, next_state=EventStates.waiting_url,
        state_updates=state_updates, reply_markup=keyboard,
    )


async def _remove_card_buttons(message: Message) -> None:
    with suppress(TelegramAPIError):
        await message.edit_reply_markup(reply_markup=None)


async def _apply_source_or_ask(
    message: Message, state: FSMContext, pending: PendingEvent, source: SourceEvent, services: AppServices,
    *, selected: bool = False,
) -> None:
    if source.event_status == "conflicting":
        await state.update_data(needs_schedule_check=True)
        await _ask_for_source_url(
            message, state, pending, services.database,
            "На странице указаны противоречивые статусы одного сеанса. Пришли ссылку на действующий сеанс.",
            allow_reset=True,
        )
        return
    unavailable_status = {
        "eventcancelled": "отменённым",
        "eventpostponed": "отложенным без подтверждённого нового сеанса",
    }.get(source.event_status)
    if unavailable_status:
        await state.update_data(needs_schedule_check=True)
        await _answer_for_pending(
            message, services.database, state, pending,
            f"На странице событие отмечено как {unavailable_status}. Пришли ссылку на действующий сеанс.",
            next_state=EventStates.waiting_source_choice,
            reply_markup=source_choice_keyboard([], unavailable=True),
        )
        return
    source_city = city_key(source.venue_city)
    city = city_key(pending.city)
    candidate_matches = city_key(source.venue_city_candidate) == city
    data = await state.get_data()
    needs_city_check = data.get("needs_city_check")
    repeated_city_candidate = source.venue_city_candidate and data.get("city_address_check_url") == pending.event_url
    if (
        source.venue_city_conflicts or (source_city and source_city != city)
        or (needs_city_check and not source_city and not candidate_matches and not repeated_city_candidate)
    ):
        if source.venue_city_conflicts:
            cities = ", ".join(source.venue_city_conflicts)[:180]
            reason = f"На странице указаны разные города: {cities}. Заявка для города «{pending.city}»."
        elif source.venue_city and source_city:
            reason = f"На странице указан город «{source.venue_city[:100]}», а заявка для города «{pending.city}»."
        elif source.venue_city_candidate:
            reason = f"В адресе указан возможный город «{source.venue_city_candidate[:100]}» вместо «{pending.city}»."
        else:
            reason = f"По этой ссылке не удалось подтвердить город «{pending.city}»."
        await state.update_data(needs_city_check=True, city_address_check_url=None)
        await _answer_for_pending(
            message, services.database, state, pending,
            reason + " Нажми «Уточнить ссылку», чтобы прислать событие в своём городе, или отмени заявку.",
            next_state=EventStates.waiting_source_choice,
            reply_markup=source_choice_keyboard([], unavailable=True),
        )
        return
    if source.venue_city_candidate:
        await _ask_for_city_address(message, state, pending, source, services.database)
        return
    pair = _artist_pair(pending, source)
    if data.get("artist_check_url") == pending.event_url and not pair[2]:
        await _ask_for_source_url(
            message, state, pending, services.database,
            "Не удалось подтвердить артиста на странице. Пришли рабочую ссылку на нужный сеанс.", allow_reset=True,
        )
        return
    if (
        "artist" in pending.user_fields and pair[1] and pair[2] and pair[1] != pair[2]
        and data.get("confirmed_artist_pair") != pair
    ):
        await state.update_data(artist_check_url=pending.event_url)
        await _answer_for_pending(
            message, services.database, state, pending,
            f"На афише указан артист «{pending.artist[:150]}», а по ссылке — «{source.artist[:150]}». "
            "Подтверди, что это одно событие, или пришли другую билетную ссылку.",
            next_state=EventStates.waiting_source_artist,
            state_updates={"source_artist_event": source.model_dump(mode="json")},
            reply_markup=source_artist_keyboard(),
        )
        return
    pending = await services.enrichment.apply(pending, source)
    if source.event_status == "eventrescheduled":
        schedule = " · ".join(value for value in (source.date, source.time) if value)
        pending.source_notice = "На странице событие отмечено как перенесённое."
        if schedule:
            pending.source_notice += f" Новое расписание на странице: {schedule}."
        if not source.time:
            pending.source_time_needs_confirmation = True
        if not source.date and "date" not in pending.user_fields:
            pending.date = None
    if selected or pending.source_notice:
        pending.source_enriched = True
    logger.info(
        "Source facts message id=%s provider=%s fields=%s date=%s time=%s",
        pending.telegram_message_id,
        pending.source_provider,
        ",".join(pending.source_fields),
        pending.date,
        pending.time,
    )
    await _advance_or_generate(
        message, state, services, pending=pending,
        state_updates={"accepted_source": source.model_dump(mode="json"), "artist_check_url": None},
    )


def _set_editor_time(pending: PendingEvent, time: str) -> None:
    if "time" in pending.source_fields:
        pending.source_fields.remove("time")
    pending.time = time
    pending.time_needs_confirmation = False
    pending.source_time_needs_confirmation = False
    pending.user_fields = list(dict.fromkeys([*pending.user_fields, "time"]))


async def _advance_or_generate(
    message: Message, state: FSMContext, services: AppServices, *, pending: PendingEvent | None = None,
    state_updates: dict[str, Any] | None = None,
) -> None:
    pending = pending or await _pending(state)
    if not pending.event_url:
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            URL_REQUEST_TEXT,
            next_state=EventStates.waiting_url,
            state_updates={**(state_updates or {}), "first_link_prompt": True},
        )
        return
    if not pending.artist:
        await _answer_for_pending(
            message, services.database, state, pending, "Кто выступает? Пришли название артиста.",
            next_state=EventStates.waiting_artist,
            state_updates=state_updates,
        )
        return
    if pending.date_needs_confirmation:
        await _answer_for_pending(
            message, services.database, state, pending,
            "Вижу несколько возможных дат. Пришли одну точную дату.", next_state=EventStates.waiting_date,
            state_updates=state_updates,
        )
        return
    if pending.invalid_date or not pending.date:
        await _answer_for_pending(
            message, services.database, state, pending,
            "Такой даты в календаре нет. Пришли правильную дату." if pending.invalid_date else "Какая дата мероприятия?",
            next_state=EventStates.waiting_date,
            state_updates=state_updates,
        )
        return
    if pending.previous_date and same_event_date(pending.previous_date, pending.date):
        await _answer_for_pending(
            message, services.database, state, pending,
            "Старая и новая даты совпадают. Пришли другую новую дату.",
            next_state=EventStates.waiting_date, state_updates=state_updates,
        )
        return
    if pending.unknown_venue_name and not pending.venue_address:
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            f"Не знаю эту площадку.\n\nПлощадка: «{pending.unknown_venue_name}»\n\nПришли её адрес.",
            next_state=EventStates.waiting_venue_address,
            state_updates=state_updates,
        )
        return
    if not pending.venue_name:
        await _answer_for_pending(
            message, services.database, state, pending, "На какой площадке будет мероприятие?",
            next_state=EventStates.waiting_venue_name,
            state_updates=state_updates,
        )
        return
    if "time" in pending.source_fields and "time" not in pending.user_fields and (
        (pending.source_time_venue_name and
         normalize_venue_key(pending.source_time_venue_name) != normalize_venue_key(pending.venue_name))
        or (pending.source_time_venue_address and pending.venue_address and
            not same_venue_address(pending.source_time_venue_address, pending.venue_address, pending.city))
    ):
        require_local_time(pending)
    if pending.time_needs_confirmation or (pending.source_time_needs_confirmation and "time" not in pending.user_fields):
        await _answer_for_pending(
            message, services.database, state, pending,
            f"Не могу подтвердить время сеанса на площадке «{pending.venue_name}». Пришли точное время.",
            next_state=EventStates.waiting_time,
            state_updates=state_updates,
        )
        return
    if _matches_blocked_source_session(pending, await state.get_data(), state_updates):
        await _answer_for_pending(
            message, services.database, state, pending,
            "Дата, время и площадка совпадают с недоступным сеансом. Уточни дату и время действующего сеанса.",
            next_state=EventStates.waiting_date, state_updates=state_updates,
        )
        return
    if not pending.source_confirmed:
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            source_confirmation_text(pending),
            next_state=EventStates.waiting_source_confirmation,
            state_updates=state_updates,
            reply_markup=source_confirmation_keyboard(),
        )
        return
    if pending.unknown_venue_name and pending.venue_address and not pending.venue_save_decided:
        await _answer_for_pending(
            message,
            services.database, state,
            pending,
            f"Сохранить площадку для будущих постов?\n\n"
            f"{pending.venue_name} — {pending.venue_address}",
            next_state=EventStates.waiting_venue_save,
            state_updates=state_updates,
            reply_markup=venue_save_keyboard(),
        )
        return
    await _generate_preview(message, state, pending, services)


async def _generate_preview(message: Message, state: FSMContext, pending: PendingEvent, services: AppServices) -> None:
    template = await services.templates.load()
    if template is None:
        await message.answer("Сначала настрой шаблон: /setup_template")
        return
    ahead = await services.queue.position()
    status = f"Добавил в очередь. Перед тобой: {ahead}" if ahead else "⚙️ Делаю пост…"
    try:
        progress = await _answer_for_event(message, pending, status, reply_markup=with_cancel(action="work:cancel"))
    except TelegramAPIError as error:
        logger.warning("Could not send generation status for message %s: %s", pending.telegram_message_id, type(error).__name__)
        with suppress(TelegramAPIError):
            await _answer_for_event(message, pending, "Telegram прервал запуск. Повтори последнее действие по заявке.")
        await _store_pending(state, pending)
        return
    with services.operations.track(pending.telegram_user_id, progress.message_id) as operation:
        draft = await services.database.create_draft(
            pending, description="", age_restriction=None, extra_info=None, warnings=[], generation_template=template,
        )
        await services.database.forget_request_prompts(pending.telegram_user_id, pending.telegram_message_id)
        await state.clear()
        async with services.database.draft_lock(draft.id):
            await _run_generation(message, progress, draft, services, operation)


async def _build_preview(
    draft: EventDraft, services: AppServices, operation: Operation,
) -> tuple[EventDraft, PreparedPreview]:
    pending, template = draft.generation_request, draft.template
    assert pending is not None and template is not None
    logger.info("Agent started for event message id=%s", pending.telegram_message_id)
    result = await services.agent.generate_event_post(_agent_request(services, pending))
    operation.check_stopped()
    draft = draft.model_copy(update={
        "description": result.description,
        "extra_info": result.extra_info,
        "agent_warnings": result.warnings,
    })
    try:
        built = services.builder.build(draft, template)
    except CaptionTooLongError:
        shorter = await services.agent.regenerate_description(
            _agent_request(services, pending, previous=result.description, shorten=True)
        )
        draft = draft.model_copy(update={"description": shorter.description, "agent_warnings": shorter.warnings})
        built = services.builder.build(draft, template)
    prepared = PreparedPreview(text=built.text, entities=stored_entities(built.entities))
    return draft, prepared


async def _run_generation(
    message: Message, progress: Message, draft: EventDraft, services: AppServices, operation: Operation,
) -> None:
    pending, template = draft.generation_request, draft.template
    assert pending is not None and template is not None
    try:
        # Only the queue wait and model calls are interruptible. The result
        # must be recorded before handing off to Telegram.
        draft, prepared = await operation.run(lambda: services.queue.run(lambda: _build_preview(draft, services, operation)))
        await services.database.prepare_draft_delivery(draft, prepared, template)
        draft = draft.model_copy(update={"status": DraftStatus.PENDING_DELIVERY, "pending_preview": prepared})
    except OperationStopped:
        warning = await _discard_draft(progress, draft, services)
        if warning:
            with suppress(TelegramAPIError):
                await message.answer(warning)
        return
    except CaptionTooLongError:
        logger.warning("Generated caption exceeds Telegram limit for event message %s", pending.telegram_message_id)
        await services.database.update_draft_status(draft.id, DraftStatus.PENDING_GENERATION)
        with suppress(TelegramAPIError):
            await _ask_for_full_edit(
                message, services, draft.id,
                "Пост слишком длинный. Пришли короткий пост целиком "
                "или запусти генерацию снова через /retry_preview.",
            )
        return
    except (AgentUnavailableError, AgentResponseError) as error:
        logger.warning("Agent failed for event message %s: %s", pending.telegram_message_id, type(error).__name__)
        await _retry_generation_after_failure(message, draft.id, services, agent_error_message(error))
        return
    except Exception as error:
        logger.warning("Draft generation failed for event message %s: %s", pending.telegram_message_id, type(error).__name__)
        await _retry_generation_after_failure(message, draft.id, services, "Не получилось собрать черновик.")
        return
    finally:
        with suppress(TelegramAPIError):
            await progress.delete()
    await _deliver_prepared_preview(message, draft, services)


async def _retry_generation_after_failure(message: Message, draft_id: str, services: AppServices, text: str) -> None:
    await services.database.update_draft_status(draft_id, DraftStatus.PENDING_GENERATION)
    with suppress(TelegramAPIError):
        await _answer_for_draft(
            message, services, draft_id, text + "\n\nМожно повторить генерацию. Факты заявки сохранены.",
            reply_markup=delivery_retry_keyboard(draft_id, generation=True),
        )


async def _deliver_prepared_preview(message: Message, draft: EventDraft, services: AppServices) -> bool:
    prepared = draft.pending_preview
    assert prepared is not None
    try:
        delivered = await _publish_prepared_preview(message, draft, prepared, services.database)
        if not delivered and prepared.message_id is not None:
            delivered = await _publish_prepared_preview(
                message, draft, prepared.model_copy(update={"message_id": None}), services.database,
            )
    except PreviewPhotoUnavailable:
        await services.database.require_replacement_poster(draft.id)
        with suppress(TelegramAPIError):
            await _answer_for_draft(
                message, services, draft.id,
                "Не удалось отправить афишу. Подпись сохранена. Нажми «Заменить афишу» и пришли фото.",
                reply_markup=delivery_retry_keyboard(draft.id, needs_photo=True),
            )
        return False
    except TelegramAPIError as error:
        logger.warning("Preview delivery for draft %s failed: %s", draft.id, type(error).__name__)
        if isinstance(error, TelegramBadRequest) and isinstance(error.method, SendPhoto) and (
            prepared.manual or _caption_rejected(error)
        ):
            await services.database.require_preview_correction(draft.id)
            with suppress(TelegramAPIError):
                await _ask_for_full_edit(
                    message, services, draft.id,
                    "Telegram отклонил подпись. Текст сохранён. Пришли исправленный пост целиком. "
                    "Новое приглашение можно открыть через /retry_preview.",
                )
            return False
        if not prepared.manual and isinstance(error, (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound)):
            await services.database.finish_draft_delivery(draft.id, delivered=False)
            with suppress(TelegramAPIError):
                await _answer_for_draft(
                    message, services, draft.id,
                    "Telegram отклонил превью. Пришли афишу заново. Если ошибка повторится, сообщи владельцу бота.",
                )
            return False
        delivered = False
    if not delivered:
        await _offer_delivery_retry(message, draft.id, services)
        return False
    await services.database.finish_draft_delivery(draft.id, delivered=True)
    logger.info("Draft %s is ready", draft.id)
    return True


async def _publish_prepared_preview(
    message: Message, draft: EventDraft, prepared: PreparedPreview, database: Database,
) -> bool:
    message_id = prepared.message_id
    if message_id is None:
        preview = await _send_prepared_photo(message, draft, prepared)
        message_id = preview.message_id
        file_id = preview.photo[-1].file_id if preview.photo else draft.image_file_id
        await database.record_delivered_preview(draft.id, prepared.model_copy(update={"message_id": message_id}), file_id)
    try:
        await message.bot.edit_message_reply_markup(
            chat_id=message.chat.id, message_id=message_id,
            reply_markup=draft_keyboard(draft.id, allow_regeneration=prepared.allow_regeneration),
        )
    except TelegramAPIError as error:
        if _message_to_edit_missing(error):
            await database.forget_missing_preview(draft.id, message_id)
            return False
        if not _markup_unchanged(error):
            raise
    return True


async def _send_prepared_photo(message: Message, draft: EventDraft, prepared: PreparedPreview) -> Message:
    entities = telegram_entities(prepared.entities)
    try:
        return await message.answer_photo(photo=draft.image_file_id, caption=prepared.text, caption_entities=entities)
    except TelegramBadRequest as error:
        if not _photo_upload_rejected(error):
            raise
        image = Path(draft.local_image_path)
        try:
            if image.is_file():
                return await message.answer_photo(photo=FSInputFile(image), caption=prepared.text, caption_entities=entities)
        except TelegramBadRequest as upload_error:
            if not _photo_upload_rejected(upload_error):
                raise
        except OSError:
            pass
        raise PreviewPhotoUnavailable from None


def _photo_upload_rejected(error: TelegramBadRequest) -> bool:
    reason = error.message.casefold()
    return any(fragment in reason for fragment in (
        "file identifier", "file_id", "wrong remote file", "photo_invalid", "image_process_failed", "file must be non-empty",
    ))


def _caption_rejected(error: TelegramBadRequest) -> bool:
    reason = error.message.casefold()
    return any(fragment in reason for fragment in (
        "can't parse entities", "caption entities", "caption is too long", "caption_too_long", "entity bounds",
    ))


async def _preview_is_pending(callback: CallbackQuery, draft: EventDraft) -> bool:
    if draft.status == DraftStatus.PENDING_DELIVERY:
        await callback.answer("Превью ещё отправляется. Для повтора используй /retry_preview.", show_alert=True)
        return True
    if draft.status == DraftStatus.DELETING:
        await callback.answer("Черновик удаляется. Для повтора используй /retry_delete.", show_alert=True)
        return True
    if draft.status == DraftStatus.PENDING_GENERATION:
        await callback.answer("Черновик ждёт генерации. Для повтора используй /retry_preview.", show_alert=True)
        return True
    return False


async def _preview_template(services: AppServices, draft: EventDraft, preview: Message) -> TemplateData | None:
    if draft.template is not None:
        return draft.template
    if preview.caption:
        with suppress(TemplateCaptureError):
            template = TemplateService.parse(preview.caption, preview.caption_entities)
            await services.database.remember_draft_template(draft.id, template)
            return template
    return await services.templates.load()


async def _offer_delivery_retry(message: Message, draft_id: str, services: AppServices) -> None:
    try:
        await _answer_for_draft(
            message, services, draft_id, DELIVERY_RETRY_TEXT, reply_markup=delivery_retry_keyboard(draft_id),
        )
    except TelegramAPIError as error:
        # The command can recover this prepared draft if the notice also fails.
        logger.warning("Could not show retry for draft %s: %s", draft_id, type(error).__name__)


async def _pending(state: FSMContext) -> PendingEvent:
    data = await state.get_data()
    return PendingEvent.model_validate(data["pending"])


async def _store_pending(state: FSMContext, pending: PendingEvent) -> None:
    await state.update_data(pending=pending.model_dump(mode="json"))


def _remember_message(pending: PendingEvent, message_id: int) -> None:
    if message_id not in pending.workflow_message_ids:
        pending.workflow_message_ids.append(message_id)


async def _answer_for_event(
    message: Message,
    pending: PendingEvent,
    text: str,
    **kwargs: Any,
) -> Message:
    sent = await message.answer(text, **kwargs)
    _remember_message(pending, sent.message_id)
    return sent


async def _answer_for_pending(
    message: Message,
    database: Database,
    state: FSMContext,
    pending: PendingEvent,
    text: str,
    *,
    next_state: State | str | None = None,
    offer_retry: bool = True,
    state_updates: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Message | None:
    keyboard = kwargs["reply_markup"] = question_keyboard(kwargs.get("reply_markup"))
    if state_updates and state_updates.get("suggested_url"):
        kwargs["disable_web_page_preview"] = True
    try:
        sent = await _answer_for_event(message, pending, text, **kwargs)
    except TelegramAPIError:
        if not offer_retry:
            raise
        snapshot = {
            "next_state": next_state.state if isinstance(next_state, State) else next_state,
            "pending": pending.model_dump(mode="json"),
            "text": text,
            "keyboard": keyboard.model_dump(mode="json") if keyboard is not None else None,
            "state_updates": state_updates,
        }
        current_data = await state.get_data()
        current_retry = current_data.get("card_retry")
        if current_retry and _retry_card_evidence({key: current_retry.get(key) for key in snapshot}) != _retry_card_evidence(snapshot):
            await state.update_data(card_retry=None)
        text = "Telegram не отправил карточку. Чтобы повторить отправку, пришли /retry_request."
        try:
            notice = await _answer_for_event(message, pending, text, reply_markup=with_cancel())
        except TelegramAPIError:
            # Keep command recovery available even if Telegram rejects inline controls.
            notice = await _answer_for_event(message, pending, text)
        await database.remember_prompt(pending.telegram_user_id, notice.message_id, pending.telegram_message_id)
        previous_data = current_data.get("pending")
        previous = PendingEvent.model_validate(previous_data) if previous_data else pending
        for message_id in pending.workflow_message_ids:
            _remember_message(previous, message_id)
        await state.update_data(pending=previous.model_dump(mode="json"), card_retry={
            **snapshot,
            "message_id": notice.message_id,
            "pending": pending.model_dump(mode="json"),
        })
        return None
    await database.remember_prompt(pending.telegram_user_id, sent.message_id, pending.telegram_message_id)
    updates = {"suggested_url": None, "source_retry": False, "first_link_prompt": False, **(state_updates or {})}
    if next_state is not None:
        state_name = next_state.state if isinstance(next_state, State) else next_state
        if state_name == EventStates.waiting_source_choice.state:
            updates.setdefault("source_candidates", [])
        updates["poster_steps"] = record_step({**await state.get_data(), **updates}, state_name, pending, text, keyboard)
    await state.update_data(pending=pending.model_dump(mode="json"), prompt_message_id=sent.message_id,
                            card_retry=None, **updates)
    if next_state is not None:
        await state.set_state(next_state)
    return sent


def _retry_card_evidence(value: Any) -> Any:
    # A new fetch timestamp or an additional tracked message does not change the proposed card.
    if isinstance(value, dict):
        return {key: _retry_card_evidence(item) for key, item in value.items()
                if key not in {"fetched_at", "source_fetched_at", "workflow_message_ids"}}
    if isinstance(value, list):
        return [_retry_card_evidence(item) for item in value]
    return value


def _markup_unchanged(error: TelegramAPIError) -> bool:
    return isinstance(error, TelegramBadRequest) and "message is not modified" in error.message.lower()


def _message_to_edit_missing(error: TelegramAPIError) -> bool:
    return isinstance(error, (TelegramBadRequest, TelegramNotFound)) and (
        "message to edit not found" in error.message.lower() or "message not found" in error.message.lower()
    )


async def _answer_for_draft(
    message: Message,
    services: AppServices,
    draft_id: str,
    text: str,
    **kwargs: Any,
) -> Message:
    sent = await message.answer(text, **kwargs)
    await services.database.append_draft_message(draft_id, sent.message_id)
    return sent


async def _draft_progress(callback: CallbackQuery, services: AppServices, draft_id: str, text: str) -> Message | None:
    try:
        return await _answer_for_draft(
            callback.message, services, draft_id, text, reply_markup=with_cancel(action="work:cancel"),
        )
    except TelegramAPIError:
        with suppress(TelegramAPIError):
            await callback.answer("Не удалось начать работу. Нажми кнопку ещё раз.", show_alert=True)
        return None


async def _ask_for_full_edit(message: Message, services: AppServices, draft_id: str, text: str) -> None:
    sent = await _answer_for_draft(
        message, services, draft_id, text, reply_markup=with_cancel(action=f"cancel_edit:{draft_id}"),
    )
    await services.database.remember_draft_edit_prompt(draft_id, sent.message_id)


def _message_ids_to_delete(message_ids: list[int], *, keep_message_id: int) -> list[int]:
    return list(dict.fromkeys(message_id for message_id in message_ids if message_id != keep_message_id))


async def _delete_workflow_messages(
    bot: Bot, chat_id: int, ids: list[int], *, clear_controls: bool = False,
) -> tuple[list[int], bool, int | None]:
    offset = 0
    individual_until = 0
    undeletable = False
    while offset < len(ids):
        batch_size = 1 if offset < individual_until else 100
        batch = ids[offset:offset + batch_size]
        try:
            await bot.delete_messages(chat_id=chat_id, message_ids=batch)
        except TelegramBadRequest as error:
            if len(batch) > 1:
                individual_until = offset + len(batch)
                continue
            reason = error.message.lower()
            if "message can't be deleted" in reason:
                undeletable = True
                if clear_controls:
                    try:
                        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=batch[0], reply_markup=None)
                    except (TelegramBadRequest, TelegramNotFound, TelegramForbiddenError):
                        pass
                    except TelegramAPIError:
                        return ids[offset:], undeletable, None
            elif "message to delete not found" not in reason:
                return ids[offset:], undeletable, None
        except TelegramRetryAfter as error:
            return ids[offset:], undeletable, error.retry_after
        except TelegramAPIError:
            return ids[offset:], undeletable, None
        offset += len(batch)
    return [], undeletable, None


async def _finalize_draft(
    callback: CallbackQuery,
    bot: Bot,
    database: Database,
    draft_id: str,
    *,
    resume: bool = False,
) -> bool:
    if callback.message is None:
        await callback.answer("Черновик не найден", show_alert=True)
        return False
    if resume:
        draft = await database.get_draft(draft_id)
    else:
        draft = await database.claim_verified_preview(
            draft_id, callback.message.message_id, getattr(callback.message, "caption", None),
        )
    if draft is None:
        await callback.answer("Черновик не найден", show_alert=True)
        return False
    if draft.status == DraftStatus.VERIFIED:
        await callback.answer("Уже проверено.")
        return True
    selected_id = draft.verified_message_id
    if selected_id is None:
        await callback.answer("Сначала выбери чистовое превью.", show_alert=True)
        return False
    chat_id = callback.message.chat.id
    async def edit_controls(markup: InlineKeyboardMarkup | None) -> Message | bool | None:
        try:
            return await bot.edit_message_reply_markup(chat_id=chat_id, message_id=selected_id, reply_markup=markup)
        except TelegramAPIError as error:
            if not _markup_unchanged(error):
                raise
            return None

    async def save_caption(response: Message | bool | None) -> bool:
        if not isinstance(response, Message) or response.caption is None:
            return False
        await database.confirm_verification_caption(draft.id, selected_id, response.caption)
        return True

    try:
        response = await edit_controls(None)
        if selected_id in draft.unconfirmed_preview_edits and not await save_caption(response):
            # Telegram can say "not modified" after a lost response. A real
            # markup change on this same preview returns its current caption.
            reconciled = await save_caption(await edit_controls(verification_retry_keyboard(draft.id)))
            response = await edit_controls(None)
            if not reconciled and not await save_caption(response):
                await callback.answer("Telegram не вернул подпись. Используй /retry_verification.", show_alert=True)
                return False
    except TelegramAPIError as error:
        if _message_to_edit_missing(error):
            await database.release_verified_preview(draft.id, selected_id)
            await callback.answer(
                "Выбранное превью удалено. Выбери другое превью или пришли афишу заново.", show_alert=True,
            )
            return False
        logger.warning("Could not reconcile verified preview for draft %s: %s", draft.id, type(error).__name__)
        await callback.answer("Telegram не подтвердил проверку. Используй /retry_verification.", show_alert=True)
        return False
    await database.append_draft_message(draft.id, selected_id)
    progress = draft.verification_cleanup
    cleanup_ids = (progress.remaining_message_ids if progress is not None else
                   _message_ids_to_delete(draft.workflow_message_ids, keep_message_id=selected_id))
    remaining, undeletable, retry_after = await _delete_workflow_messages(bot, chat_id, cleanup_ids)
    undeletable = undeletable or bool(progress and progress.has_undeletable_messages)
    await database.save_verification_cleanup(draft.id, VerificationCleanup(
        remaining_message_ids=remaining, has_undeletable_messages=undeletable,
    ))
    if remaining:
        text = "Не всё удалилось. Используй /retry_verification."
        if retry_after:
            text = f"Telegram ограничил запросы. Используй /retry_verification через {retry_after} сек."
        await callback.answer(text, show_alert=True)
        return False
    await database.finish_draft_verification(draft.id)
    if undeletable:
        await callback.answer("Превью сохранено. Telegram не дал удалить часть старых сообщений.", show_alert=True)
    else:
        await callback.answer("Готово")
    return True


def _agent_request(
    services: AppServices,
    event: PendingEvent | EventDraft,
    *,
    previous: str | None = None,
    shorten: bool = False,
) -> AgentRequest:
    pending = event if isinstance(event, PendingEvent) else PendingEvent(
        telegram_user_id=event.telegram_user_id,
        city=event.city,
        telegram_message_id=event.telegram_message_id or 0,
        photo_file_id=event.image_file_id,
        local_image_path=event.local_image_path,
        artist=event.artist,
        date=event.date,
        previous_date=event.previous_date,
        time=event.time,
        venue_key=event.venue_key,
        venue_name=event.venue_name,
        venue_address=event.venue_address,
        event_url=event.event_url,
        source_url=event.source_url,
        source_provider=event.source_provider,
        source_description=event.source_description,
        source_fetched_at=event.source_fetched_at,
        source_fields=event.source_fields,
        age_restriction=event.age_restriction,
        source_enriched=bool(event.source_fields),
        source_confirmed=True,
    )
    return AgentRequest(
        event=pending,
        image_path=Path(pending.local_image_path),
        style_examples=_style_examples(services.settings.root_dir / "examples"),
        previous_description=previous,
        shorten=shorten,
        # A draft can only be generated after the deterministic parser has all
        # required event facts. There is no reason to spend time on web search.
        allow_external_research=not pending.is_ready(),
    )


def _style_examples(directory: Path) -> str:
    excerpts: list[str] = []
    # Examples set tone only. A small representative excerpt keeps the prompt
    # and model context focused on the current event.
    remaining = 2_400
    for path in sorted(directory.glob("*.txt")):
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if not text:
            continue
        excerpt = text[:remaining]
        excerpts.append(f"[{path.name}]\n{excerpt}")
        remaining -= len(excerpt)
        if remaining <= 0:
            break
    return "\n\n".join(excerpts)
