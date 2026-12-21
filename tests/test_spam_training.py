"""Manual samples use a real Dispatcher and disposable SQLite. Never contact Telegram."""
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from aiogram import Bot, Dispatcher, Router

from app import main
from app.bot import spam_training
from app.db import spam_samples
from app.db.database import Database
from app.db.spam_samples import RETENTION, SampleStore, normalize
from app.services import spam_learning
from app.services.spam_learning import LearningFilter
from test_moderation_startup import EDITOR, GROUP, INSTALLED, MOD, NORMAL, OUTSIDER, OWNER, SPAM, TelegramDouble


pytestmark = pytest.mark.asyncio
EXAMPLE = "Получай бонусные монеты каждый вечер за просмотр коротких роликов. Инструкция у @testbonus."
VARIANT = EXAMPLE.replace("вечер", "день").replace("@testbonus", "@otheruser")
FORWARDED = {"type": "hidden_user", "sender_user_name": "Guest", "date": 1700000000}


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=1700000000)
    clock.time = lambda: clock.now
    for module in (spam_samples, spam_learning):
        monkeypatch.setattr(module, "time", clock)
    return clock


class FakeFilter:
    def __init__(self):
        self.samples = []
        self.closed = False
        self.matches = True

    def alive(self):
        return not self.closed

    async def learn(self, label, text):
        self.samples.append((label, text))

    async def __call__(self, text):
        return self.matches


@pytest.fixture
def models(monkeypatch):
    models = []

    @asynccontextmanager
    async def factory():
        checker = FakeFilter()
        models.append(checker)
        try:
            yield checker
        finally:
            checker.closed = True

    monkeypatch.setattr(main, "_classifier", factory)
    return models


@asynccontextmanager
async def startup(tmp_path, group=GROUP, *, token="123:test", luna_key=None):
    wire = TelegramDouble()
    wire.bot = Bot(token)
    wire.bot.session.make_request = wire.request
    wire.dispatcher = Dispatcher()
    db = Database(tmp_path / "training.db")
    async with AsyncExitStack() as stack:
        stack.push_async_callback(wire.bot.session.close)
        await db.connect()
        stack.push_async_callback(db.close)
        await db.initialize()
        settings = SimpleNamespace(antispam_chat_id=group, allowed_telegram_user_id=OWNER,
                                   antispam_luna_enabled=luna_key is not None, aikeys_api_key=luna_key)
        await main._include_moderation(wire.dispatcher, settings, stack, db, wire.bot.id)
        wire.store = SampleStore(db, wire.bot.id, group)
        wire.editor_texts = []
        editor = Router()

        @editor.message()
        async def receive(message):
            wire.editor_texts.append(message.text)

        wire.dispatcher.include_router(editor)
        yield wire


async def submit(wire, command, text):
    await wire.send(OWNER, f"/{command} {text}")
    button = "Удалить пример" if command == "forget" else "Подтвердить"
    await wire.click(OWNER, wire.button(OWNER, button))


async def test_real_private_flow_confirmation_relabel_duplicate_and_forget(tmp_path, models, clock, caplog):
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, "/spam")
        await wire.send(OWNER, EXAMPLE.replace("монеты ", "монеты \n"))
        assert "Спам" in wire.cards[OWNER].text and "15 дней" in wire.cards[OWNER].text
        assert not await wire.store.active()
        token = wire.button(OWNER, "Подтвердить")
        await wire.click(OWNER, token)
        assert "Фильтр обучен." in wire.cards[OWNER].text
        assert models[0].closed and models[1].samples == [("spam", normalize(EXAMPLE))]
        first, = await wire.store.active()
        assert first.expires_at == clock.now + 15 * 86400
        await wire.click(OWNER, token)
        assert len(models) == 2
        clock.now += 60
        await submit(wire, "spam", EXAMPLE.upper())
        assert (first,) == await wire.store.active() and len(models) == 2
        assert "Срок хранения не изменился" in wire.cards[OWNER].text
        await submit(wire, "ham", EXAMPLE)
        second, = await wire.store.active()
        assert second.label == "ham" and second.expires_at == clock.now + RETENTION
        assert models[1].closed and models[-1].samples == [("ham", normalize(EXAMPLE))]
        await wire.send(OUTSIDER, EXAMPLE.upper(), group=GROUP)
        assert not wire.banned
        await submit(wire, "forget", EXAMPLE)
        assert not await wire.store.active() and not models[-1].samples
        await submit(wire, "forget", EXAMPLE)
        assert "нет" in wire.cards[OWNER].text and not wire.editor_texts
        assert all("testbonus" not in str(request) for request in wire.requests)
    assert all(m.closed for m in models) and "testbonus" not in caplog.text


async def test_private_actor_only_cancel_and_stale_controls(tmp_path, models):
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, f"/mod_add {MOD}")
        limit = len(wire.requests)
        for uid in (EDITOR, OUTSIDER, MOD):
            for cmd in ("spam", "ham", "forget"):
                await wire.send(uid, f"/{cmd} {EXAMPLE}")
        for extra in (
            {"forward_origin": FORWARDED}, {"via_bot": {"id": 810, "first_name": "Bot", "is_bot": True}},
            {"sender_chat": {"id": -200, "type": "channel"}}, {"business_connection_id": "external"},
            {"chat": {"id": MOD, "type": "private"}},
        ):
            await wire.send(OWNER, "/spam " + EXAMPLE, **extra)
        await wire.send(OWNER, "/spam " + EXAMPLE, group=GROUP)
        assert len(wire.requests) == limit
        assert not wire.editor_texts
        await wire.send(OWNER, "/spam " + EXAMPLE)
        card = wire.cards[OWNER]
        token = wire.button(OWNER, "Подтвердить")
        wire.cards[MOD] = card
        await wire.click(MOD, token)
        wire.cards[OWNER] = card.model_copy(update={"message_id": card.message_id + 1})
        await wire.click(OWNER, token)
        wire.cards[OWNER] = card
        await wire.send(OWNER, "/ham " + NORMAL)
        await wire.click(OWNER, token)
        await wire.click(OWNER, wire.button(OWNER, "Отмена"))
        await wire.send(OWNER, "/spam")
        await wire.click(OWNER, wire.button(OWNER, "Отмена"))
        await wire.send(OWNER, "/spam")
        await wire.send(OWNER, EXAMPLE, forward_origin=FORWARDED)
        await wire.send(OWNER, "/cancel")
        await wire.send(OWNER, "Текст для афиши")
        assert wire.editor_texts == ["Текст для афиши"]
        await wire.send(OWNER, "/spam коротко")
        assert "25" in wire.cards[OWNER].text
        assert len(models) == 1 and not await wire.store.active()


async def test_han_private_short_sample_explains_delete_only_without_learning(tmp_path, models):
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, "/spam ：\n中文测试 @example")
        assert "без бана" in wire.cards[OWNER].text and "25" not in wire.cards[OWNER].text
        await wire.send(OWNER, "/ham")
        await wire.send(OWNER, "中文测试 " + EXAMPLE)
        assert "без бана" in wire.cards[OWNER].text and not wire.cards[OWNER].reply_markup
        assert not wire.deleted and not await wire.store.active() and len(models) == 1
        await submit(wire, "forget", "中文测试 " + EXAMPLE)
        assert "нет" in wire.cards[OWNER].text


async def test_expired_confirmation_and_restart_invalidate_old_cards(tmp_path, models, monkeypatch):
    async with startup(tmp_path) as wire:
        monkeypatch.setattr(spam_training, "TIMEOUT", 0.01)
        await wire.send(OWNER, "/spam " + EXAMPLE)
        token = wire.button(OWNER, "Подтвердить")
        await asyncio.sleep(0.03)
        await wire.click(OWNER, token)
        assert not await wire.store.active()
        await wire.send(OWNER, "/spam " + EXAMPLE)
        card = wire.cards[OWNER]
        token = wire.button(OWNER, "Подтвердить")
    async with startup(tmp_path) as wire:
        wire.cards[OWNER] = card
        await wire.click(OWNER, token)
        assert not await wire.store.active()


async def test_isolation_ttl_and_purge_even_when_disabled(tmp_path, models, clock):
    async with startup(tmp_path) as wire:
        await submit(wire, "spam", EXAMPLE)
    for group, token in ((GROUP - 1, "123:test"), (GROUP, "456:test")):
        async with startup(tmp_path, group, token=token) as wire:
            assert not models[-1].samples and not await wire.store.active()
    clock.now += RETENTION - 1
    async with startup(tmp_path) as wire:
        assert models[-1].samples == [("spam", normalize(EXAMPLE))]
    clock.now += 1
    async with startup(tmp_path, None) as wire:
        await wire.send(OWNER, "/ham " + EXAMPLE)
        assert "недоступно" in wire.cards[OWNER].text
        db = wire.store.database.connection
        assert not await db.execute_fetchall("SELECT * FROM spam_samples")
    async with startup(tmp_path) as wire:
        assert not models[-1].samples


async def test_expire_running_filter_and_maintain_other_labels(database, models, clock):
    store = SampleStore(database, 123, GROUP)
    training = LearningFilter(store, main._classifier)
    async with AsyncExitStack() as stack:
        await training.start(stack)
        await training.change("spam", EXAMPLE)
        clock.now += 10
        await training.change("ham", NORMAL)
        assert await training(VARIANT)
        assert not await training("Осторожно, мошенники! " + EXAMPLE)
        clock.now += RETENTION - 10
        assert not await training(VARIANT)
        await training.expire()
        assert models[-2].closed and models[-1].samples == [("ham", normalize(NORMAL))]
        assert not await training(NORMAL)
        clock.now += 10
        await training.expire()
        assert not models[-1].samples and not await store.active()


async def test_failed_or_uncertain_reload_never_reuses_old_weights(database, models, monkeypatch, caplog):
    store = SampleStore(database, 123, GROUP)
    training = LearningFilter(store, main._classifier)
    async with AsyncExitStack() as stack:
        await training.start(stack)
        assert await training(EXAMPLE)
        with monkeypatch.context() as patch:
            patch.setattr(FakeFilter, "learn", AsyncMock(side_effect=RuntimeError(EXAMPLE)))
            assert await training.change("ham", EXAMPLE) == (True, False)
            assert all(m.closed for m in models) and not await training(EXAMPLE)
        await training.expire()
        assert models[-1].samples == [("ham", normalize(EXAMPLE))]
        assert not await training(EXAMPLE) and await training(VARIANT)
        assert "testbonus" not in caplog.text


async def test_sqlite_error_does_not_confirm_or_train(tmp_path, models, monkeypatch, caplog):
    async with startup(tmp_path) as wire:
        monkeypatch.setattr(SampleStore, "change", AsyncMock(side_effect=aiosqlite.OperationalError(EXAMPLE)))
        await submit(wire, "spam", EXAMPLE)
        assert "Не удалось" in wire.cards[OWNER].text
        assert len(models) == 1 and not await wire.store.active()
        assert "testbonus" not in caplog.text


async def test_saved_sample_without_active_filter_does_not_claim_training(tmp_path, models, monkeypatch):
    async with startup(tmp_path) as wire:
        monkeypatch.setattr(FakeFilter, "learn", AsyncMock(side_effect=RuntimeError("test")))
        await submit(wire, "spam", EXAMPLE)
        assert len(await wire.store.active()) == 1
        assert "Фильтр обучен" not in wire.cards[OWNER].text
        assert "Повторю загрузку автоматически" in wire.cards[OWNER].text


@pytest.mark.skipif(not INSTALLED, reason="Pinned TG-Spam assets required")
async def test_real_tg_spam_new_variant_and_ham_survive_process_restarts(tmp_path, caplog):
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((EXAMPLE, VARIANT, NORMAL), 71):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned
        await submit(wire, "spam", EXAMPLE)
        await wire.send(81, VARIANT, group=GROUP)
        assert wire.banned == {81}
        await submit(wire, "ham", SPAM)
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((EXAMPLE, VARIANT, NORMAL, SPAM, "Мне прислали сообщение: " + EXAMPLE), 71):
            await wire.send(uid, text, group=GROUP)
        assert wire.banned == {71, 72}
        await submit(wire, "ham", EXAMPLE)
        await wire.send(80, EXAMPLE, group=GROUP)
        assert wire.banned == {71, 72}
        assert all("testbonus" not in str(request) for request in wire.requests)
    assert "testbonus" not in caplog.text


async def test_live_cleanup_runs_without_new_messages(tmp_path, models, monkeypatch):
    monkeypatch.setattr(spam_samples, "RETENTION", 2)
    async with startup(tmp_path) as wire:
        await submit(wire, "spam", EXAMPLE)
        trained = models[-1]
        assert trained.samples
        async with asyncio.timeout(4):
            while not trained.closed:
                await asyncio.sleep(0.05)
        assert not await wire.store.database.connection.execute_fetchall("SELECT * FROM spam_samples")
        assert b"testbonus" not in (tmp_path / "training.db").read_bytes()


async def test_dead_filter_invalidates_verdict_and_recovers_without_traffic(database, models, monkeypatch):
    monkeypatch.setattr(spam_learning, "HEALTH_INTERVAL", 0.02, raising=False)
    store = SampleStore(database, 123, GROUP)
    training = LearningFilter(store, main._classifier)
    async with AsyncExitStack() as stack:
        await training.start(stack)
        await training.change("spam", EXAMPLE)
        await training.change("ham", NORMAL)
        old = training.revision()
        models[-1].closed = True
        assert training.revision() is None
        assert not await training(EXAMPLE)
        async with asyncio.timeout(2):
            while training.revision() is None:
                await asyncio.sleep(0.01)
        assert training.revision() is not old
        assert sorted(models[-1].samples) == [("ham", normalize(NORMAL)), ("spam", normalize(EXAMPLE))]
        assert await training(VARIANT) and not await training(NORMAL)
    assert all(model.closed for model in models)


@pytest.mark.skipif(not INSTALLED, reason="Pinned TG-Spam assets required")
async def test_real_child_exit_recovers_samples_and_releases_old_directory(database, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(spam_learning, "HEALTH_INTERVAL", 0.1)
    store = SampleStore(database, 123, GROUP)
    await store.change("spam", EXAMPLE)
    await store.change("ham", SPAM)
    endpoints = []
    original = main.antispam_runtime

    @asynccontextmanager
    async def record_child():
        async with original() as child:
            endpoints.append(child)
            yield child

    monkeypatch.setattr(main, "antispam_runtime", record_child)
    training = LearningFilter(store, main._classifier)
    async with AsyncExitStack() as stack:
        assert await training.start(stack)
        assert await training(VARIANT) and not await training(SPAM)
        old = training.revision()
        child, = endpoints
        child.process.kill()
        await asyncio.to_thread(child.process.wait, timeout=5)
        assert training.revision() is not old
        async with asyncio.timeout(30):
            while training.revision() is None:
                await asyncio.sleep(0.05)
        assert len(endpoints) == 2 and endpoints[1].alive()
        assert not Path(child.process.args[0]).parent.exists()
        assert await training(VARIANT) and not await training(SPAM)
    assert not any(e.alive() for e in endpoints)


async def test_exit_during_member_lookup_prevents_stale_ban(tmp_path, models):
    from aiogram.methods import GetChatMember

    async with startup(tmp_path) as wire:
        async def stop_during_lookup(bot, method, **kwargs):
            if isinstance(method, GetChatMember):
                models[-1].closed = True
            return await wire.request(bot, method, **kwargs)

        wire.bot.session.make_request = stop_during_lookup
        await wire.send(OUTSIDER, SPAM, group=GROUP)
        assert models[-1].closed and not wire.banned


async def test_failed_first_start_retries_and_routes_without_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(spam_learning, "RETRY_INTERVAL", 0.06, raising=False)
    attempts = []
    ready = asyncio.Event()

    @asynccontextmanager
    async def factory():
        attempts.append(asyncio.get_running_loop().time())
        if len(attempts) < 3:
            raise RuntimeError("unavailable")
        ready.set()
        yield FakeFilter()

    monkeypatch.setattr(main, "_classifier", factory)
    async with startup(tmp_path) as wire:
        await wire.send(OUTSIDER, SPAM, group=GROUP)
        assert not wire.banned
        await asyncio.wait_for(ready.wait(), 2)
        assert len(attempts) == 3 and attempts[-1] - attempts[0] >= 0.10
        await wire.send(OUTSIDER, SPAM, group=GROUP)
        assert wire.banned == {OUTSIDER}
        await submit(wire, "ham", NORMAL)
        assert len(await wire.store.active()) == 1


async def test_ham_during_membership_lookup_cancels_stale_ban(tmp_path, models):
    from aiogram.methods import GetChatMember

    async with startup(tmp_path) as wire:
        await submit(wire, "spam", EXAMPLE)

        async def change_during_lookup(bot, method, **kwargs):
            if isinstance(method, GetChatMember):
                await submit(wire, "ham", EXAMPLE)
            return await wire.request(bot, method, **kwargs)

        wire.bot.session.make_request = change_during_lookup
        await wire.send(OUTSIDER, EXAMPLE, group=GROUP)
        assert not wire.banned


async def test_parallel_confirmations_apply_exactly_once(tmp_path, models):
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, "/spam " + EXAMPLE)
        token = wire.button(OWNER, "Подтвердить")
        await asyncio.gather(wire.click(OWNER, token), wire.click(OWNER, token))
        assert len(models) == 2 and len(await wire.store.active()) == 1


async def test_poster_action_cancels_waiting_for_plain_text(tmp_path, models):
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, "/ham")
        await wire.click(OWNER, "source:edit:promo")
        await wire.send(OWNER, "Промокод")
        assert wire.editor_texts == ["Промокод"] and not await wire.store.active()
