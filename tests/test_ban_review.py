import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import AnswerCallbackQuery, BanChatMember, EditMessageText, SendMessage, UnbanChatMember
from aiogram.types import ChatMemberMember, Message, Update

from app import main
from app.bot.ban_review import build_ban_review_router
from app.bot.moderation import build_moderation_router
from app.db.ban_journal import BanJournal


pytestmark = pytest.mark.asyncio
CHAT, OWNER, MOD, TARGET, BOT = -1001, 21, 22, 23, 24
BODY = "Never store this synthetic text"
FORWARD = {"type": "hidden_user", "sender_user_name": "Guest", "date": 1700000000}


def user(uid):
    return {"id": uid, "is_bot": uid == BOT, "first_name": "Иван\n/command\u202eID: 999"}


def message(uid, mid, **fields):
    return {
        "message_id": mid, "date": 1700000000,
        "chat": {"id": uid, "type": "private"}, "from": user(uid), **fields,
    }


def membership(uid=TARGET, status="kicked", until=0):
    return SimpleNamespace(status=status, until_date=until, user=SimpleNamespace(id=uid))


class Fixture:
    def __init__(self, database):
        self.journal = BanJournal(database, CHAT)
        self.bot = Bot(f"{BOT}:test")
        self.bot.session.make_request = self.request
        self.bot.get_chat_member = AsyncMock(return_value=membership())
        self.bot.ban_chat_member = AsyncMock(return_value=True)
        self.bot.delete_message = AsyncMock(return_value=True)
        self.bot.unban_chat_member = AsyncMock(return_value=True)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(build_ban_review_router(self.journal, OWNER))
        self.dispatcher.include_router(build_moderation_router(CHAT, OWNER, AsyncMock(return_value=True), self.journal))
        self.messages = {}
        self.calls = []

    async def request(self, bot, method, **kwargs):
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            mid = getattr(method, "message_id", len(self.calls) + 10)
            self.messages[method.chat_id] = (mid, method)
            return Message.model_validate(message(method.chat_id, mid), context={"bot": bot})
        assert isinstance(method, AnswerCallbackQuery)
        return True

    async def feed(self, **payload):
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 1, **payload}))

    async def command(self, text="/bans", uid=OWNER, **fields):
        await self.feed(message=message(uid, 1, text=text, **fields))

    def button(self, label, uid=OWNER):
        mid, method = self.messages[uid]
        buttons = [button for row in method.reply_markup.inline_keyboard for button in row]
        return mid, next(b.callback_data for b in buttons if b.text == label)

    async def click(self, button, uid=OWNER, **fields):
        mid, token = self.button(button, uid) if isinstance(button, str) else button
        await self.feed(callback_query={
            "id": "test", "from": user(uid), "chat_instance": "test", "data": token,
            "message": {**message(uid, mid), "from": user(BOT), **fields},
        })

    async def spam(self, uid=TARGET, mid=40):
        self.bot.get_chat_member.return_value = membership(uid, "member")
        await self.feed(message=message(uid, mid, text=BODY, chat={"id": CHAT, "type": "supergroup"}))

    async def ask(self, uid=OWNER):
        await self.command(uid=uid)
        await self.click("Разбанить", uid)
        return self.button("Подтвердить разбан", uid)

    async def change(self, actor=OWNER, chat=CHAT, date=1700000001):
        await self.feed(chat_member={
            "date": date, "from": user(actor), "chat": {"id": chat, "type": "supergroup"},
            "old_chat_member": {"status": "member", "user": user(TARGET)},
            "new_chat_member": {"status": "kicked", "user": user(TARGET), "until_date": 0},
        })


@pytest.fixture
def review(database):
    return Fixture(database)


async def test_duplicates_scope_restart_old_buttons_and_no_body(review, database):
    await asyncio.gather(review.spam(), review.spam())
    assert review.bot.ban_chat_member.await_count == 1
    await review.command(f"/mod_add {MOD}")
    confirm = await review.ask(MOD)
    card = review.messages[MOD][1].text
    assert f"ID: {TARGET}" in card and "МСК" in card and "Иван" in card
    assert all(value not in card for value in ("999", "/command", "\u202e", BODY))
    assert BODY not in "".join([sql async for sql in database.connection.iterdump()])
    await database.close()
    await database.connect()
    await database.initialize()
    new = Fixture(database)
    await new.click(confirm, MOD)
    new.bot.unban_chat_member.assert_not_awaited()
    assert await new.journal.moderators(BOT) == [MOD]
    assert await new.journal.counts(BOT) == {"open": 1}
    for journal, bot in [(BanJournal(database, CHAT - 1), BOT), (new.journal, BOT + 1)]:
        assert not await journal.moderators(bot)
        assert not await journal.pending(bot)
        assert not await journal.counts(bot)
        assert await journal.begin(bot, TARGET, 40, "Иван", 1700000000)
        await journal.invalidate(bot, TARGET)
        assert await new.journal.counts(BOT) == {"open": 1}


@pytest.mark.parametrize("lookup", [
    None, SimpleNamespace(status="member"), membership(MOD, "member"),
    membership(status="restricted"), SimpleNamespace(status="restricted", user=SimpleNamespace(id=TARGET), is_member=0),
    ChatMemberMember.model_validate({"status": "member", "user": user(TARGET)}),
])
async def test_ban_requires_verified_status_of_the_actual_sender(review, lookup):
    review.bot.get_chat_member.side_effect = [lookup]
    await review.spam()
    assert review.bot.ban_chat_member.await_count == int(isinstance(lookup, ChatMemberMember))


@pytest.mark.parametrize("status", ["left", "restricted"])
async def test_guest_spam_is_banned_and_reviewable(review, status):
    review.bot.get_chat_member.side_effect = [
        SimpleNamespace(status=status, user=SimpleNamespace(id=TARGET), is_member=False)
    ]
    await review.spam()
    review.bot.ban_chat_member.assert_awaited_once_with(chat_id=CHAT, user_id=TARGET, revoke_messages=True)
    assert await review.journal.counts(BOT) == {"open": 1}


@pytest.mark.parametrize("stage", ["lookup", "intent", "promoted"])
async def test_manual_action_before_ban_prevents_using_stale_membership(review, monkeypatch, stage):
    async def lookup(**kwargs):
        if stage == "lookup":
            await review.change()
        if stage == "promoted":
            await review.feed(chat_member={
                "date": 1700000001, "from": user(OWNER), "chat": {"id": CHAT, "type": "supergroup"},
                "old_chat_member": {"status": "member", "user": user(TARGET)},
                "new_chat_member": {"status": "creator", "user": user(TARGET), "is_anonymous": False},
            })
        return membership(status="member")

    original = review.journal.begin

    async def begin(*args):
        result = await original(*args)
        if stage == "intent":
            await review.change()
        return result

    monkeypatch.setattr(review.journal, "begin", begin)
    review.bot.get_chat_member.side_effect = lookup
    await review.spam()
    review.bot.ban_chat_member.assert_not_awaited()
    assert not await review.journal.pending(BOT)


async def test_repeated_ban_cannot_be_undone_with_previous_confirmation(review):
    await review.spam()
    old = await review.ask()
    await review.spam(mid=41)
    review.bot.get_chat_member.return_value = membership()
    await review.click(old)
    review.bot.unban_chat_member.assert_not_awaited()
    assert await review.journal.counts(BOT) == {"external": 1, "open": 1}
    await review.click(await review.ask())
    review.bot.unban_chat_member.assert_awaited_once_with(chat_id=CHAT, user_id=TARGET, only_if_banned=True)


async def test_navigation_cancel_token_replay_identity_and_forgery(review):
    await review.spam()
    await review.spam(uid=TARGET + 2, mid=41)
    await review.command()
    await review.click("Далее →")
    assert f"ID: {TARGET}\n" in review.messages[OWNER][1].text
    await review.click("← Назад")
    await review.click("Разбанить")
    old = review.button("Подтвердить разбан")
    await review.click("Отмена")
    await review.click("Разбанить")
    mid, token = review.button("Подтвердить разбан")
    await review.click(old)
    await review.click((mid, token + "x"))
    await review.click((mid + 1, token))
    await review.click((mid, token), MOD)
    await review.click((mid, token), forward_origin=FORWARD)
    await review.click((mid, token), chat={"id": MOD, "type": "private"})
    review.bot.unban_chat_member.assert_not_awaited()
    review.bot.get_chat_member.return_value = membership(TARGET + 2)
    await asyncio.gather(review.click((mid, token)), review.click((mid, token)))
    assert review.bot.unban_chat_member.await_count == 1
    assert await review.journal.counts(BOT) == {"open": 1, "revoked": 1}


@pytest.mark.parametrize("target", ["-1", "1_2", "１２", "0", "7 8", str(OWNER), str(BOT), str(2**52)])
async def test_bad_ids_never_granted(review, target):
    await review.command(f"/mod_add {target}")
    assert not await review.journal.moderators(BOT)


async def test_unauthorized_mentions_and_indirect_commands_do_not_even_fetch_bot_identity(review):
    await review.command("/bans@bot", MOD)
    await review.command("/mod_add@bot 27", MOD)
    await review.command("/mod_add 27", forward_origin=FORWARD)
    await review.command("/mod_add 27", via_bot=user(BOT))
    await review.command("/mod_add 27", business_connection_id="foreign")
    await review.command("/mod_add 27", chat={"id": MOD, "type": "private"})
    await review.command(None, caption="/mod_add 27")
    assert not review.calls
    assert not await review.journal.moderators(BOT)


@pytest.mark.parametrize("answer", [None, False, "true", "timeout", "rejection"])
async def test_failed_or_unknown_ban_never_becomes_actionable(review, answer):
    call = review.bot.ban_chat_member
    if answer in ("timeout", "rejection"):
        error = TelegramNetworkError if answer == "timeout" else TelegramForbiddenError
        call.side_effect = error(BanChatMember(chat_id=CHAT, user_id=TARGET), BODY)
    else:
        call.return_value = answer
    await review.spam()
    await review.spam()
    assert call.await_count == 1
    assert not await review.journal.pending(BOT)
    assert await review.journal.counts(BOT) == {("failed" if answer in (False, "rejection") else "banning"): 1}
    await review.command("/banstats")
    assert "Всего автобанов: 0" in review.messages[OWNER][1].text


@pytest.mark.parametrize("known_failure", [True, False])
async def test_newer_edit_retries_only_after_confirmed_rejection(review, known_failure):
    method = BanChatMember(chat_id=CHAT, user_id=TARGET)
    error = TelegramRetryAfter(method, "rate", retry_after=1) if known_failure else TelegramNetworkError(method, "lost")
    review.bot.ban_chat_member.side_effect = [error, True]
    await review.spam()
    await review.spam()
    assert review.bot.ban_chat_member.await_count == 1
    edit = message(TARGET, 40, chat={"id": CHAT, "type": "supergroup"}, text=BODY, edit_date=1700000010)
    await review.feed(edited_message=edit)
    await review.feed(edited_message=edit)
    assert review.bot.ban_chat_member.await_count == 1 + known_failure
    assert await review.journal.counts(BOT) == {("open" if known_failure else "banning"): 1}


@pytest.mark.parametrize("status", [
    "administrator", "creator", "restricted", "left", "member", "temporary",
    "wrong", "empty", "no_status", "no_until", "unknown",
])
async def test_changed_or_unknown_membership_is_never_unbanned(review, status):
    await review.spam()
    confirm = await review.ask()
    current = {
        "temporary": membership(until=1800000000), "wrong": membership(MOD), "empty": None,
        "no_status": SimpleNamespace(user=SimpleNamespace(id=TARGET)), "no_until": membership(until=None),
    }
    review.bot.get_chat_member.return_value = current.get(status, membership(status=status))
    await review.click(confirm)
    review.bot.unban_chat_member.assert_not_awaited()
    if status in {"wrong", "empty", "no_status", "no_until", "unknown"}:
        assert await review.journal.counts(BOT) == {"open": 1}


async def test_unrelated_join_does_not_close_later_ban(review):
    await review.spam()
    await review.change(date=1699999999)
    await review.feed(chat_member={
        "date": 1700000000, "from": user(TARGET), "chat": {"id": CHAT, "type": "supergroup"},
        "old_chat_member": {"status": "left", "user": user(TARGET)},
        "new_chat_member": {"status": "member", "user": user(TARGET)},
    })
    assert await review.journal.counts(BOT) == {"open": 1}


@pytest.mark.parametrize("during_lookup", [True, False])
@pytest.mark.parametrize("failures", [1, 2])
async def test_manual_ban_with_transient_write_failure_blocks_confirmation(
    review, monkeypatch, during_lookup, failures, caplog,
):
    await review.spam()
    confirm = await review.ask()
    original = review.journal.invalidate
    attempts = 0

    async def transient(*args):
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise aiosqlite.OperationalError(BODY)
        await original(*args)

    async def lookup(**kwargs):
        if during_lookup:
            await review.change()
        return membership()

    monkeypatch.setattr(review.journal, "invalidate", transient)
    review.bot.get_chat_member.side_effect = lookup
    if not during_lookup:
        await review.change()
    await review.click(confirm)
    review.bot.unban_chat_member.assert_not_awaited()
    assert BODY not in caplog.text
    assert attempts == failures + 1 and not review.journal.change_pending(BOT, TARGET)
    assert await review.journal.counts(BOT) == {"external": 1}


@pytest.mark.parametrize("assets_available", [True, False])
@pytest.mark.parametrize("failures", [1, 2, 4])
async def test_pending_manual_change_is_retried_before_shutdown(
    review, database, monkeypatch, caplog, assets_available, failures,
):
    await review.spam()

    @asynccontextmanager
    async def runtime():
        if not assets_available:
            raise OSError("assets missing")
        yield SimpleNamespace(port=1, password="synthetic", alive=lambda: True)

    original = BanJournal.invalidate
    attempts = 0

    async def transient(self, *args):
        nonlocal attempts
        attempts += 1
        if attempts <= failures:
            raise aiosqlite.OperationalError(BODY)
        await original(self, *args)

    review.dispatcher = Dispatcher()
    monkeypatch.setattr(main, "antispam_runtime", runtime)
    monkeypatch.setattr(BanJournal, "invalidate", transient)
    settings = SimpleNamespace(antispam_chat_id=CHAT, allowed_telegram_user_id=OWNER)
    async with AsyncExitStack() as stack:
        await main._include_moderation(review.dispatcher, settings, stack, database, BOT)
        await review.change()
        assert attempts == 2
    assert attempts == min(failures + 1, 4)
    assert BODY not in caplog.text
    await database.close()
    if failures < 4:
        await database.connect()
        await database.initialize()
        assert await review.journal.counts(BOT) == {"external": 1}


async def test_unknown_user_and_broken_auth_storage_cause_no_telegram_requests(review, monkeypatch):
    await review.click((55, "ban:forged"), MOD)
    monkeypatch.setattr(review.journal, "grant", AsyncMock(side_effect=aiosqlite.OperationalError(BODY)))
    await review.command("/bans", MOD)
    await review.click((55, "ban:forged"), MOD)
    assert not review.calls


@pytest.mark.parametrize("effect", ["manual", "regrant", "competing"])
async def test_intervention_during_lookup_cannot_authorize_stale_unban(review, effect):
    await review.spam()
    await review.command(f"/mod_add {MOD}")
    first = await review.ask(MOD)
    second = await review.ask()
    await review.change(actor=BOT)
    await review.change(chat=CHAT - 1)
    assert await review.journal.counts(BOT) == {"open": 1}

    async def lookup(**kwargs):
        if effect == "manual":
            await review.change()
        elif effect == "regrant":
            await review.command(f"/mod_remove {MOD}")
            await review.command(f"/mod_add {MOD}")
        return membership()

    review.bot.get_chat_member.side_effect = lookup
    if effect == "competing":
        await asyncio.gather(review.click(first, MOD), review.click(second))
        assert review.bot.unban_chat_member.await_count == 1
        assert await review.journal.counts(BOT) == {"revoked": 1}
    else:
        await review.click(first, MOD)
        review.bot.unban_chat_member.assert_not_awaited()
        assert await review.journal.counts(BOT) == {("external" if effect == "manual" else "open"): 1}


@pytest.mark.parametrize("failure", ["network", "declined", "forbidden", "malformed", "db"])
async def test_failed_unban_no_automatic_retry_after_restart(review, database, failure, monkeypatch):
    await review.spam()
    confirm = await review.ask()
    review.bot.get_chat_member.return_value = membership()
    call = review.bot.unban_chat_member
    if failure in ("network", "forbidden"):
        error = TelegramNetworkError if failure == "network" else TelegramForbiddenError
        call.side_effect = error(UnbanChatMember(chat_id=CHAT, user_id=TARGET), BODY)
    elif failure == "db":
        monkeypatch.setattr(review.journal, "finish", AsyncMock(side_effect=aiosqlite.OperationalError(BODY)))
    else:
        call.return_value = False if failure == "declined" else None
    await review.click(confirm)
    await review.click(confirm)
    assert call.await_count == 1
    await database.close()
    await database.connect()
    await database.initialize()
    retryable = failure in ("declined", "forbidden")
    assert await review.journal.counts(BOT) == {("open" if retryable else "unbanning"): 1}
    assert bool(await review.journal.pending(BOT)) == retryable


async def test_database_failure_before_intent_prevents_telegram_mutation(review, monkeypatch):
    with monkeypatch.context() as context:
        context.setattr(review.journal, "begin", AsyncMock(side_effect=aiosqlite.OperationalError(BODY)))
        await review.spam()
        review.bot.ban_chat_member.assert_not_awaited()
    await review.spam()
    confirm = await review.ask()
    review.bot.get_chat_member.return_value = membership()
    monkeypatch.setattr(review.journal, "decide", AsyncMock(side_effect=aiosqlite.OperationalError(BODY)))
    await review.click(confirm)
    review.bot.unban_chat_member.assert_not_awaited()
