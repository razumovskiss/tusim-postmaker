from collections import Counter

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.services.source_events import BLOCKED_SESSION_STATUSES, SourceEvent


def with_cancel(
    keyboard: InlineKeyboardMarkup | None = None, *, action: str = "source:cancel",
) -> InlineKeyboardMarkup:
    rows = keyboard.inline_keyboard if keyboard else []
    if keyboard and any(button.callback_data == action for row in rows for button in row):
        return keyboard
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows, [InlineKeyboardButton(text="❌ Отмена", callback_data=action)],
    ])


def question_keyboard(keyboard: InlineKeyboardMarkup | None = None) -> InlineKeyboardMarkup:
    rows = with_cancel(keyboard).inline_keyboard
    if any(button.callback_data == "source:back" for row in rows for button in row):
        return InlineKeyboardMarkup(inline_keyboard=rows)
    return InlineKeyboardMarkup(inline_keyboard=[
        *rows[:-1], [InlineKeyboardButton(text="⬅️ Прошлый этап", callback_data="source:back")], rows[-1],
    ])


def poster_confirmation_keyboard() -> InlineKeyboardMarkup:
    return with_cancel(InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Продолжить с этой афишей", callback_data="source:keep_poster")],
    ]))


def draft_keyboard(draft_id: str, *, allow_regeneration: bool = True) -> InlineKeyboardMarkup:
    edit_row = [InlineKeyboardButton(text="📝 Редактировать", callback_data=f"edit:{draft_id}")]
    if allow_regeneration:
        edit_row.insert(0, InlineKeyboardButton(text="🔄 Новый текст", callback_data=f"regen:{draft_id}"))
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Проверено", callback_data=f"verify:{draft_id}")],
            edit_row,
            [InlineKeyboardButton(text="❌ Отмена · удалить черновик", callback_data=f"delete:{draft_id}")],
        ]
    )


def delivery_retry_keyboard(
    draft_id: str, *, generation: bool = False, correction: bool = False, needs_photo: bool = False,
) -> InlineKeyboardMarkup:
    if needs_photo:
        action = InlineKeyboardButton(text="Заменить афишу", callback_data=f"poster:{draft_id}")
    elif correction:
        action = InlineKeyboardButton(text="Исправить подпись", callback_data=f"edit:{draft_id}")
    else:
        action = InlineKeyboardButton(
            text="Повторить генерацию" if generation else "Повторить отправку", callback_data=f"deliver:{draft_id}",
        )
    return InlineKeyboardMarkup(inline_keyboard=[
        [action], [InlineKeyboardButton(text="❌ Отмена · удалить черновик", callback_data=f"discard_pending:{draft_id}")],
    ])


def verification_retry_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Завершить проверку", callback_data=f"verify_retry:{draft_id}")],
    ])


def draft_delete_retry_keyboard(draft_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Завершить удаление", callback_data=f"delete:{draft_id}")],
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


def source_choice(events: list[SourceEvent], *, unavailable: bool = False) -> tuple[InlineKeyboardMarkup, str]:
    labels = [
        (("⚠️ " if event.event_status in BLOCKED_SESSION_STATUSES else "")
         + " · ".join(value for value in (event.date, event.time, event.venue_name) if value))[:60]
        for event in events
    ]
    counts = Counter(labels)
    rows, details = [], []
    for index, (event, label) in enumerate(zip(events, labels)):
        if counts[label] > 1:
            label = f"{index + 1}. {label[:53]}" if label else f"Вариант {index + 1}"
            parts = [event.artist or event.title, event.venue_address, str(event.date_year) if event.date_year else None]
            info = " · ".join(part for part in parts if part)
            details.append(f"{index + 1}. {info[:220] or 'Страница не указала дополнительных данных'}")
        rows.append([InlineKeyboardButton(text=label or f"Вариант {index + 1}", callback_data=f"source:pick:{index}")])
    if unavailable or any(event.event_status in BLOCKED_SESSION_STATUSES for event in events):
        rows.append([InlineKeyboardButton(text="🔗 Уточнить ссылку", callback_data="source:change_url")])
        rows.append([InlineKeyboardButton(text="❌ Отмена", callback_data="source:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows), "\n".join(details)


def source_choice_keyboard(events: list[SourceEvent], *, unavailable: bool = False) -> InlineKeyboardMarkup:
    return source_choice(events, unavailable=unavailable)[0]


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


DEFAULT_PROMO = "TUSIM"


def suggested_url_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Использовать эту ссылку", callback_data="source:accept_url")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="source:cancel")],
    ])


def source_retry_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Повторить загрузку", callback_data="source:retry_url")],
    ])


def event_option_keyboard(*, promo: bool, enabled: bool) -> InlineKeyboardMarkup:
    rows = []
    if promo:
        rows.append([InlineKeyboardButton(text=DEFAULT_PROMO, callback_data="source:promo:default")])
    if enabled:
        rows.append([InlineKeyboardButton(
            text="Убрать промокод" if promo else "Убрать перенос",
            callback_data="source:promo:clear" if promo else "source:reschedule:clear",
        )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def source_confirmation_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Всё верно", callback_data="source:confirm")],
            [
                InlineKeyboardButton(text="✏️ Артист", callback_data="source:edit:artist"),
                InlineKeyboardButton(text="📅 Дата/время", callback_data="source:edit:date"),
            ],
            [
                InlineKeyboardButton(text="📍 Место", callback_data="source:edit:venue"),
                InlineKeyboardButton(text="Адрес", callback_data="source:edit:address"),
            ],
            [
                InlineKeyboardButton(text="🗓 Перенос", callback_data="source:edit:reschedule"),
                InlineKeyboardButton(text="🏷 Промокод", callback_data="source:edit:promo"),
            ],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="source:cancel")],
        ]
    )
