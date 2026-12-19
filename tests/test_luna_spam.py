import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from app.agent.spam_review import ENDPOINT, LunaClient, decision, redact
from app.services import discussion_guard, spam_review
from app.services.spam_review import SpamReview
from test_spam_training import GROUP, OWNER, models, startup, submit

KEY = SecretStr("fake-secret")
NOVEL = "Ищем желающих для запуска точки. Пишите @example_team"


def answer(verdict="ad", confidence=99, finish="stop"):
    content = json.dumps({"verdict": verdict, "confidence": confidence})
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


@pytest.mark.parametrize("data,expected", [
    (answer(), True), (answer("ad", 95), True), (answer("ad", 94), False),
    (answer("allow"), False), (answer("unsure"), False), (answer("allow", True), None),
    (answer("ad", 200), None), (answer("ad", "100"), None), (answer("ban"), None),
    (answer(finish="length"), None), ({"choices": []}, None), (None, None),
    ({"choices": [{"finish_reason": "stop", "message": {"content": "not json"}}]}, None),
])
def test_strict_verdict(data, expected):
    assert decision(data) is expected


def test_redaction():
    source = (r"пиши https\://t.me/hidden_person?tag=secret @other_person, "
              "example.com/private, me@example.net, +7 (999) 123-45-67, t.me/hidden, "
              "t.\u200bme/user, tg://user?id=123, 8 800 555 55 55")
    result = redact(source)
    for word in ("hidden", "example", "other", "secret", "private", "999", "123", "555", "user"):
        assert word not in result
    assert "250т.р." in redact("доход от 250т.р. в месяц")


@pytest.mark.asyncio
async def test_transport_no_redirects_no_raw_text_or_extra_metadata():
    async def content(_):
        yield json.dumps(answer()).encode()

    @asynccontextmanager
    async def response(*args, **kwargs):
        yield SimpleNamespace(status=200, content_type="application/json",
                              content=SimpleNamespace(iter_chunked=content))

    session = Mock(post=Mock(side_effect=response))
    client = LunaClient(session, KEY)
    assert await client.classify(NOVEL)
    args, kwargs = session.post.call_args
    assert args == (ENDPOINT,) and kwargs["allow_redirects"] is False
    data = kwargs["json"]
    assert data["model"] == "gpt-6-luna"
    assert data["messages"][1] == {"role": "user", "content": redact(NOVEL)}
    assert "example_team" not in str(data) and "fake-secret" not in str(data)
    session.post.side_effect = TimeoutError
    assert await client.classify(NOVEL) is None


@pytest.mark.asyncio
async def test_quota_persists_on_failure_and_resets_at_midnight_moscow(tmp_path, models, monkeypatch):
    now = Mock(return_value=21 * 3600 - 1)
    monkeypatch.setattr(spam_review, "time", SimpleNamespace(time=now))
    api = AsyncMock(return_value=None)
    async with startup(tmp_path) as wire:
        reviewer = SpamReview(wire.store, api)
        for _ in range(99):
            assert not await reviewer.check(NOVEL)
        assert reviewer.errors == 99
    async with startup(tmp_path) as wire:
        reviewer = SpamReview(wire.store, api)
        await asyncio.gather(reviewer.check(NOVEL), reviewer.check(NOVEL))
        assert api.await_count == 100 and reviewer.skipped == 1
        now.return_value += 1
        assert not await reviewer.check(NOVEL)
        assert api.await_count == 101


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [True, False, None])
async def test_real_router_calls_luna_only_for_unresolved_candidates(tmp_path, models, monkeypatch, verdict):
    api = AsyncMock(return_value=verdict)
    monkeypatch.setattr(LunaClient, "classify", api)
    local = AsyncMock(return_value=.91)
    monkeypatch.setattr(discussion_guard, "local_score", local)
    async with startup(tmp_path, luna_key=KEY) as wire:
        models[-1].matches = False
        for msg in ("Отдам билет за 2000, пишите @example", "Мне прислали такое сообщение: " + NOVEL,
                    "Хочу попасть на шоу. Кто готов уступить место за 3000? Пишите @example_trade"):
            await wire.send(200, msg, group=GROUP)
        await wire.send(OWNER, NOVEL)
        await wire.send(OWNER, NOVEL, group=GROUP)
        await wire.send(200, NOVEL, group=GROUP-1)
        api.assert_not_awaited()
        await wire.send(201, "Незнакомый фильтру текст", group=GROUP)
        assert 201 not in wire.banned
        api.assert_awaited_once()
        local.return_value = .1
        await wire.send(202, "До встречи!", group=GROUP)
        api.assert_awaited_once()
        await wire.send(203, NOVEL, group=GROUP)
        assert (203 in wire.banned) == (verdict is True)
        await submit(wire, "ham", NOVEL)
        models[-1].matches = False
        await wire.send(204, NOVEL, group=GROUP)
        assert api.await_count == 2 and 204 not in wire.banned
        await wire.send(OWNER, "/banstats")
        stats = wire.cards[OWNER].text
        assert "Luna запросов: 2" in stats and "example_team" not in stats
        assert "Лимит Luna: 100 запросов в сутки по Москве" in stats


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", ["ham", "edit"])
async def test_correction_while_waiting_for_external_verdict(tmp_path, models, monkeypatch, correction):
    waiting, resume = asyncio.Event(), asyncio.Event()

    async def review(self, text):
        waiting.set()
        await resume.wait()
        return True

    monkeypatch.setattr(LunaClient, "classify", review)
    monkeypatch.setattr(discussion_guard, "local_score", AsyncMock(return_value=.2))
    async with startup(tmp_path, luna_key=KEY) as wire:
        models[-1].matches = False
        task = asyncio.create_task(wire.send(200, NOVEL, group=GROUP))
        await asyncio.wait_for(waiting.wait(), 3)
        if correction == "ham":
            await submit(wire, "ham", NOVEL)
        else:
            await wire.feed(edited_message={
                "message_id": 1, "from": {"id": 200, "first_name": "A", "is_bot": False},
                "chat": {"id": GROUP, "type": "supergroup"}, "date": 1700000000,
                "edit_date": 1700000001, "text": "Продам билет",
            })
        resume.set()
        await task
        assert not wire.banned
