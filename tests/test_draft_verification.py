from __future__ import annotations

from types import SimpleNamespace

import pytest
import aiosqlite
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import DeleteMessages, EditMessageReplyMarkup

from app.bot.handlers import _finalize_draft, _message_ids_to_delete
from app.bot.keyboards import draft_keyboard
from app.db.database import Database
from app.models import DraftStatus, PendingEvent


def ready_event(*, workflow_message_ids: list[int] | None = None) -> PendingEvent:
    return PendingEvent(
        telegram_user_id=42,
        telegram_message_id=10,
        photo_file_id="poster-file",
        local_image_path="poster.jpg",
        artist="Артист",
        date="1 октября",
        venue_name="Клуб",
        venue_address="Улица, 1",
        event_url="https://example.com/event",
        workflow_message_ids=workflow_message_ids or [],
    )


def test_draft_keyboard_starts_with_verified_action() -> None:
    keyboard = draft_keyboard("draft-1")

    button = keyboard.inline_keyboard[0][0]
    assert button.text == "✅ Проверено"
    assert button.callback_data == "verify:draft-1"


def test_cleanup_ids_are_deduplicated_and_keep_the_final_post() -> None:
    assert _message_ids_to_delete([1, 2, 2, 3, 4, 3], keep_message_id=3) == [1, 2, 4]


@pytest.mark.asyncio
async def test_database_persists_and_deduplicates_workflow_messages(database) -> None:
    draft = await database.create_draft(
        ready_event(workflow_message_ids=[10, 20]),
        description="Описание!",
        age_restriction=None,
        extra_info=None,
        warnings=[],
    )

    await database.append_draft_message(draft.id, 20)
    await database.append_draft_message(draft.id, 30)

    stored = await database.get_draft(draft.id)
    assert stored is not None
    assert stored.workflow_message_ids == [10, 20, 30]

    fallback = await database.create_draft(
        ready_event(),
        description="Ещё описание!",
        age_restriction=None,
        extra_info=None,
        warnings=[],
    )
    stored_fallback = await database.get_draft(fallback.id)
    assert stored_fallback is not None
    assert stored_fallback.workflow_message_ids == [10]


@pytest.mark.asyncio
async def test_initialize_backfills_original_poster_for_existing_database(tmp_path) -> None:
    path = tmp_path / "old.db"
    connection = await aiosqlite.connect(path)
    await connection.execute("CREATE TABLE drafts (id TEXT PRIMARY KEY, telegram_message_id INTEGER)")
    await connection.execute("INSERT INTO drafts (id, telegram_message_id) VALUES ('old', 77)")
    await connection.commit()
    await connection.close()

    database = Database(path)
    await database.connect()
    await database.initialize()
    row = await (
        await database.connection.execute(
            "SELECT workflow_message_ids_json FROM drafts WHERE id='old'"
        )
    ).fetchone()
    await database.close()

    assert row[0] == "[77]"


class FakeMessage:
    def __init__(self, message_id: int, chat_id: int) -> None:
        self.message_id = message_id
        self.chat = SimpleNamespace(id=chat_id)


class FakeCallback:
    def __init__(self, message: FakeMessage) -> None:
        self.message = message
        self.answers: list[tuple[str, bool]] = []

    async def answer(self, text: str, *, show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


class FakeBot:
    def __init__(self) -> None:
        self.deletions: list[tuple[int, list[int]]] = []
        self.edits: list[tuple[int, int, object]] = []

    async def delete_messages(self, *, chat_id: int, message_ids: list[int]) -> bool:
        self.deletions.append((chat_id, message_ids))
        return True

    async def edit_message_reply_markup(self, *, chat_id: int, message_id: int, reply_markup=None) -> bool:
        self.edits.append((chat_id, message_id, reply_markup))
        return True


class FailingBot(FakeBot):
    async def delete_messages(self, *, chat_id: int, message_ids: list[int]) -> bool:
        raise TelegramNetworkError(
            method=DeleteMessages(chat_id=chat_id, message_ids=message_ids),
            message="offline",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("transient", [False, True])
async def test_verification_skips_expired_message_and_retries_only_remaining_work(database, transient):
    draft = await database.create_draft(
        ready_event(workflow_message_ids=[10, 11, 12, 99, 100]),
        description="Описание!", age_restriction=None, extra_info=None, warnings=[],
    )
    failed_once = False

    class ExpiredPosterBot(FakeBot):
        async def delete_messages(self, *, chat_id, message_ids):
            nonlocal failed_once
            await super().delete_messages(chat_id=chat_id, message_ids=message_ids)
            method = DeleteMessages(chat_id=chat_id, message_ids=message_ids)
            if 10 in message_ids:
                raise TelegramBadRequest(method, "message can't be deleted")
            if transient and message_ids == [12] and not failed_once:
                failed_once = True
                raise TelegramNetworkError(method, "offline")
            return True

    bot = ExpiredPosterBot()
    primary = FakeCallback(FakeMessage(message_id=99, chat_id=42))
    await _finalize_draft(primary, bot, database, draft.id)
    assert bot.deletions == [(42, [10, 11, 12, 100]), (42, [10]), (42, [11]), (42, [12])] + (
        [] if transient else [(42, [100])]
    )
    stored = await database.get_draft(draft.id)
    assert stored.verified_message_id == 99
    assert stored.verification_cleanup.has_undeletable_messages
    if transient:
        assert stored.status != DraftStatus.VERIFIED and bot.edits == [(42, 99, None)]
        assert stored.verification_cleanup.remaining_message_ids == [12, 100]
        assert primary.answers == [("Не всё удалилось. Используй /retry_verification.", True)]
        bot.deletions.clear()
        retry = FakeCallback(FakeMessage(message_id=100, chat_id=42))
        await _finalize_draft(retry, bot, database, draft.id)
        assert bot.deletions == [(42, [12, 100])]
    else:
        retry = primary
    assert bot.edits == [(42, 99, None)] * (2 if transient else 1)
    assert retry.answers == [("Превью сохранено. Telegram не дал удалить часть старых сообщений.", True)]
    stored = await database.get_draft(draft.id)
    assert stored.status == DraftStatus.VERIFIED
    assert stored.verified_message_id == 99
    assert stored.verification_cleanup.remaining_message_ids == []


@pytest.mark.asyncio
async def test_retry_skips_already_deleted_batches(database):
    message_ids = list(range(100, 205))
    draft = await database.create_draft(
        ready_event(workflow_message_ids=[*message_ids, 99]),
        description="Описание!", age_restriction=None, extra_info=None, warnings=[],
    )

    class FailingSecondBatch(FakeBot):
        async def delete_messages(self, *, chat_id, message_ids):
            await super().delete_messages(chat_id=chat_id, message_ids=message_ids)
            if len(self.deletions) == 2:
                raise TelegramNetworkError(DeleteMessages(chat_id=chat_id, message_ids=message_ids), "offline")
            return True

    bot = FailingSecondBatch()
    callback = FakeCallback(FakeMessage(message_id=99, chat_id=42))
    await _finalize_draft(callback, bot, database, draft.id)
    await _finalize_draft(callback, bot, database, draft.id)
    assert bot.deletions == [(42, message_ids[:100]), (42, message_ids[100:]), (42, message_ids[100:])]
    assert bot.edits == [(42, 99, None), (42, 99, None)]


@pytest.mark.asyncio
async def test_finalize_keeps_clicked_preview_and_removes_the_workflow(database) -> None:
    draft = await database.create_draft(
        ready_event(workflow_message_ids=[10, 11, 90]),
        description="Описание!",
        age_restriction=None,
        extra_info=None,
        warnings=[],
    )
    callback = FakeCallback(FakeMessage(message_id=99, chat_id=42))
    bot = FakeBot()

    await _finalize_draft(callback, bot, database, draft.id)  # type: ignore[arg-type]

    assert bot.deletions == [(42, [10, 11, 90])]
    assert bot.edits == [(42, 99, None)]
    assert callback.answers == [("Готово", False)]
    stored = await database.get_draft(draft.id)
    assert stored is not None
    assert stored.status is DraftStatus.VERIFIED
    assert stored.verified_message_id == 99
    assert stored.workflow_message_ids == [10, 11, 90, 99]


@pytest.mark.asyncio
async def test_finalize_retries_with_the_original_preview_even_after_restart(database) -> None:
    draft = await database.create_draft(
        ready_event(workflow_message_ids=[10, 11, 99, 100]),
        description="Описание!",
        age_restriction=None,
        extra_info=None,
        warnings=[],
    )
    await database.update_draft_status(draft.id, DraftStatus.READY)
    callback = FakeCallback(FakeMessage(message_id=99, chat_id=42))

    failing_bot = FailingBot()
    await _finalize_draft(callback, failing_bot, database, draft.id)  # type: ignore[arg-type]

    assert failing_bot.edits == [(42, 99, None)]
    assert callback.answers == [("Не всё удалилось. Используй /retry_verification.", True)]
    stored = await database.get_draft(draft.id)
    assert stored is not None
    assert stored.status is DraftStatus.READY
    assert stored.verified_message_id == 99

    await database.close()
    await database.connect()
    await database.initialize()

    class MarkupAlreadyRemoved(FakeBot):
        async def edit_message_reply_markup(self, *, chat_id, message_id, reply_markup=None):
            await super().edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)
            raise TelegramBadRequest(
                EditMessageReplyMarkup(chat_id=chat_id, message_id=message_id), "message is not modified",
            )

    stale_callback = FakeCallback(FakeMessage(message_id=100, chat_id=42))
    bot = MarkupAlreadyRemoved()
    await _finalize_draft(stale_callback, bot, database, draft.id)  # type: ignore[arg-type]
    assert bot.deletions == [(42, [10, 11, 100])]
    assert bot.edits == [(42, 99, None)]
    assert (await database.get_draft(draft.id)).verified_message_id == 99
    assert (await database.get_draft(draft.id)).status is DraftStatus.VERIFIED
