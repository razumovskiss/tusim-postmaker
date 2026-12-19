import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.db.spam_samples import SampleStore
from app.services import discussion_guard as guard
from test_spam_training import GROUP, OUTSIDER, OWNER, models, startup, submit

pytestmark = pytest.mark.asyncio
AD = "Удаленка без опыта, выплаты на карту каждый день. Пишите в лс."
SOFT = "Пассивный доход без вложений, инструкция в профиле @example"
INCOME = "Интересно получать от 250т.р. в месяц, без вложений ? пиши https://t.me/example_work"


@pytest.fixture
def score(monkeypatch):
    mock = AsyncMock(return_value=0.999)
    monkeypatch.setattr(guard, "local_score", mock)
    return mock


async def test_first_five_survive_restart_and_edits(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for n in [1, 1, 2, 3, 4]:
            await wire.send(OUTSIDER, "Увидимся", group=GROUP, message_id=n)
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .992
        await wire.send(OUTSIDER, SOFT, group=GROUP, message_id=5)
        assert wire.banned == {OUTSIDER}
        await wire.send(OWNER, "/banstats")
        stats = wire.cards[OWNER].text
        assert "RuBERT проверил: 1, сработал: 1" in stats and SOFT not in stats


async def test_repeat_cross_author_escalates_only_current_writer(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .992
        for uid in (200, 201):
            for _ in range(5):
                await wire.send(uid, "Всем привет", group=GROUP)
        await wire.send(200, SOFT, group=GROUP)
        await wire.send(200, SOFT, group=GROUP)
        assert not wire.banned
        await wire.send(201, SOFT.upper().replace(" ", "\n"), group=GROUP)
        assert wire.banned == {201}
        await wire.send(OWNER, "/banstats")
        assert "Повторов у разных авторов: 1" in wire.cards[OWNER].text


async def test_tracking_bounded_scoped_and_expires(database, monkeypatch):
    service = guard.DiscussionGuard(SampleStore(database, 1, GROUP))
    results = await asyncio.gather(*(service.early(1, n) for n in range(12)))
    assert results.count(True) == 5
    assert await service.early(1, results.index(True))
    assert await guard.DiscussionGuard(SampleStore(database, 2, GROUP)).early(1, 30)
    assert await guard.DiscussionGuard(SampleStore(database, 1, GROUP - 1)).early(1, 30)
    clock = SimpleNamespace(monotonic=Mock(side_effect=[0, 1, 601, 602, 603, 604]))
    monkeypatch.setattr(guard, "time", clock)
    monkeypatch.setattr(guard, "MAX_RECENT", 2)
    assert not service.repeated(AD, 1)
    assert service.repeated(AD, 2)
    assert not service.repeated(AD, 1)
    assert not service.repeated(AD + "1", 1)
    assert not service.repeated(AD + "2", 1)
    assert not service.repeated(AD, 2)
    assert len(service.recent) == 2


async def test_no_ban_by_score_or_duplicate_alone(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        await submit(wire, "ham", AD)
        models[-1].matches = False
        for uid in (200, 201):
            for text in [AD, "Продам билеты за 5000 рублей. Пишите в лс.", "На концерт " + AD,
                         "Это спам " + AD, "Жалоба " + AD, "Кто проверял? " + SOFT,
                         "Увидимся на площади, за подробностями пишите @example"]:
                await wire.send(uid, text, group=GROUP)
        score.assert_not_awaited()
        assert not wire.banned


@pytest.mark.parametrize("offer", [
    INCOME, INCOME.replace("https:", "https\\:"), INCOME.replace("?", ""),
    INCOME.replace("?", "❓\n"), INCOME.replace(" ", "\\\n"),
    "Хочешь зарабатывать от 7к в день? Пиши в лс",
    "Хочешь зарабатывать от 5000 рублей в день? Пиши @example_work",
    "Интересен доход от 15 000 ₽ в неделю без опыта? Напишите @example_work",
    "Кто хочет получать от 300к в месяц? Пишите в личку",
    "Нужна подработка? Напиши @example_work",
    "Нужен кладмен? За подробностями пиши в лс",
    "Ищешь работу? Набираем наркокурьеров, пиши @example_work",
    "Хочешь забрать бонус за регистрацию? Переходи https://t.me/example_work",
])
async def test_promotional_question_reaches_model_for_any_author(tmp_path, models, score, offer):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for _ in range(5):
            await wire.send(201, "Всем привет", group=GROUP)
        for uid in (201, 200):
            await wire.send(uid, offer, group=GROUP)
        assert wire.banned == {200, 201}
        assert score.await_count == 2


async def test_questions_about_ads_and_reports_are_protected(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for uid, text in enumerate((
            "Вам тоже предлагают получать от 300к в месяц? Пиши @example_work",
            "Кто проверял это объявление? " + INCOME,
            "Мне прислали такое сообщение: " + INCOME,
            "Это развод? " + INCOME, "Админы, удалите спам " + INCOME,
            "Хочешь билет за 3000 рублей? Пиши @example_work",
            "Как устроиться на работу с доходом от 50 тысяч в месяц?",
            "Кто-нибудь знает, сколько платят за смену? Пишите мне",
            "Слышали про наркокурьеров? Это мошенники, не пишите @example_work",
            "А реально получать от 300к в месяц без вложений? Кто проверял @example_work?",
        ), 300):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned


async def test_high_model_score_is_not_enough_for_shift_or_taxi(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for uid, text in enumerate((
            "Нужно 3 человека на завтра, оплата такси 1500, писать в личные",
            "Нужны два человека на подработку завтра, пишите в лс",
            "Подработка завтра в 12, оплата 5500 по факту",
            "Подработка на завтра, оплата в 11:00, пишите в лс",
        ), 400):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned


async def test_income_still_needs_high_score_and_respects_ham(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .97
        await wire.send(200, INCOME, group=GROUP)
        score.assert_awaited_once_with(INCOME)
        await submit(wire, "ham", INCOME)
        score.return_value = .999
        await wire.send(201, INCOME, group=GROUP)
        score.assert_awaited_once()
        assert not wire.banned


@pytest.mark.parametrize("value,ban", [(None, False), (.989, False), (.99, True)])
async def test_score_requires_threshold_and_local_rule_survives_failure(tmp_path, models, score, value, ban):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = value
        await wire.send(200, AD.replace(" ", "\\\n"), group=GROUP)
        score.assert_awaited_once_with(AD)
        assert (200 in wire.banned) == ban
        await wire.send(201, "Нужны люди на подработку завтра, оплата 5800 за смену, пишите в лс", group=GROUP)
        assert 201 in wire.banned


@pytest.mark.parametrize("value", [b"NaN\n", b"true\n", b"-1\n", b"2\n", b"x\n", b"0.999", b"0.999\n"])
async def test_local_socket_checks_response(monkeypatch, value):
    reader, writer = asyncio.StreamReader(), Mock(drain=AsyncMock())
    reader.feed_data(value)
    reader.feed_eof()
    monkeypatch.setattr(guard, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(return_value=(reader, writer)), raising=False)
    assert await guard.local_score(AD) == (.999 if value == b"0.999\n" else None)
    writer.close.assert_called_once()
