"""Per-poster question history. Only delivered questions can become a back target."""

from typing import Any

from aiogram.types import InlineKeyboardMarkup

from app.bot.keyboards import poster_confirmation_keyboard, question_keyboard
from app.bot.states import EventStates
from app.models import PendingEvent


URL_REQUEST_TEXT = "🔗 Пришли одну ссылку на билеты отдельным сообщением."

# Keep the opening steps and bound repeated rounds of manual corrections.
MAX_STEPS = 32

# These are inputs to the question, unlike live workflow IDs, retry receipts
# and evidence that a session was cancelled or belongs to the wrong city.
QUESTION_FIELDS = (
    "accepted_source", "confirmed_artist_pair", "source_retry", "suggested_url",
    "source_candidates", "source_unavailable", "source_city_event", "source_artist_event",
    "expected_source",
)


def _step(
    state: str, pending: PendingEvent, text: str, keyboard: InlineKeyboardMarkup, data: dict[str, Any],
) -> dict[str, Any]:
    return {
        "state": state, "text": text, "keyboard": keyboard.model_dump(mode="json"),
        "pending": pending.model_dump(mode="json", exclude={"workflow_message_ids"}),
        "context": {key: data.get(key) for key in QUESTION_FIELDS},
    }


def opening_steps(pending: PendingEvent, *, has_link: bool) -> list[dict[str, Any]]:
    # A link in the caption skips the URL prompt. Allow changing that link
    # without keeping any facts that were fetched from the original page.
    poster = pending.model_copy(update={"event_url": None, "source_url": None})
    steps = [_step(
        EventStates.waiting_poster_confirmation.state, poster,
        "Афиша загружена. Продолжи с ней или отмени заявку и пришли другую афишу.",
        poster_confirmation_keyboard(), {},
    )]
    if has_link:
        steps.append(_step(EventStates.waiting_url.state, poster, URL_REQUEST_TEXT, question_keyboard(), {}))
    return steps


def record_step(
    data: dict[str, Any], state: str, pending: PendingEvent, text: str, keyboard: InlineKeyboardMarkup,
) -> list[dict[str, Any]]:
    steps = list(data.get("poster_steps", []))
    # A fresh lookup replaces the fallback offered after a failed lookup.
    # Going back from a cancelled session must never revive manual entry.
    if steps and steps[-1]["context"]["source_retry"] and "artist" not in pending.user_fields:
        steps.pop()
    # A chooser and a wrong-city notice share a state but are different
    # questions. Repeated validation errors on the same question replace it.
    if steps and steps[-1]["state"] == state and all(
        steps[-1]["context"][key] == data.get(key)
        for key in ("suggested_url", "expected_source", "source_candidates")
    ):
        steps.pop()
    if len(steps) >= MAX_STEPS:
        del steps[2]
    steps.append(_step(state, pending, text, keyboard, data))
    return steps
