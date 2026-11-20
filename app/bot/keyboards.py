from aiogram.types import ForceReply, InlineKeyboardButton, InlineKeyboardMarkup

from app.services.source_events import SourceEvent


def poster_input() -> ForceReply:
    return ForceReply(input_field_placeholder="Сообщение - ссылка+фотка")


def draft_keyboard(draft_id: str, *, allow_regeneration: bool = True) -> InlineKeyboardMarkup:
    edit_row = [InlineKeyboardButton(text="📝 Редактировать", callback_data=f"edit:{draft_id}")]
    if allow_regeneration:
        edit_row.insert(0, InlineKeyboardButton(text="🔄 Новый текст", callback_data=f"regen:{draft_id}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Проверено", callback_data=f"verify:{draft_id}")],
            edit_row,
            [InlineKeyboardButton(text="🗑 Удалить черновик", callback_data=f"delete:{draft_id}")],
        ]
    )


def delivery_retry_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Повторить отправку", callback_data=f"deliver:{draft_id}")],
    ])


def verification_retry_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Завершить проверку", callback_data=f"verify_retry:{draft_id}")],
    ])


def venue_save_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Сохранить", callback_data="venue:save"),
                InlineKeyboardButton(text="❌ Только сейчас", callback_data="venue:once"),
            ]
        ]
    )


def source_choice_keyboard(events: list[SourceEvent], *, unavailable: bool = False) -> InlineKeyboardMarkup:
    rows = []
    for index, event in enumerate(events):
        label = " · ".join(value for value in (event.date, event.time, event.venue_name) if value)
        rows.append([InlineKeyboardButton(text=label[:60] or f"Вариант {index + 1}", callback_data=f"source:pick:{index}")])
    if unavailable:
        rows.append([InlineKeyboardButton(text="🔗 Уточнить ссылку", callback_data="source:change_url")])
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="source:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancellation_retry_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Повторить очистку", callback_data="source:cancel")],
    ])


def source_artist_keyboard() -> InlineKeyboardMarkup:
    keyboard = source_choice_keyboard([], unavailable=True)
    keyboard.inline_keyboard.insert(0, [
        InlineKeyboardButton(text="Это одно событие", callback_data="source:confirm_artist"),
    ])
    return keyboard


def source_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Всё верно", callback_data="source:confirm")],
            [
                InlineKeyboardButton(text="✏️ Артист", callback_data="source:edit:artist"),
                InlineKeyboardButton(text="📅 Дата/время", callback_data="source:edit:date"),
            ],
            [InlineKeyboardButton(text="📍 Место/адрес", callback_data="source:edit:venue")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="source:cancel")],
        ]
    )
