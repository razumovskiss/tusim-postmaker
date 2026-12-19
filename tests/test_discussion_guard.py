import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import DeleteMessage

from app.db.spam_samples import SampleStore
from app.services import discussion_guard as guard
from test_spam_training import GROUP, OUTSIDER, OWNER, models, startup, submit

pytestmark = pytest.mark.asyncio
AD = "Удаленка без опыта, выплаты на карту каждый день. Пишите в лс."
SOFT = "Пассивный доход без вложений, инструкция в профиле @example"
INCOME = "Интересно получать от 250т.р. в месяц, без вложений ? пиши https://t.me/example_work"
CREW = "Требуется на завтра помощники по фасовке заказов. Оплата за работу 6300-6900. Есть кто поможет?"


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


@pytest.mark.parametrize("offer", [
    CREW, CREW.replace(" ", "\\\n"),
    "На сегодня нужны люди для сборки коробок. Платим 5500 рублей. Кто готов?",
    "Ищем двух помощников на выходные. За смену 7500, кто откликнется?",
])
async def test_paid_staffing_without_handle_uses_high_score_on_first_post(tmp_path, models, score, offer):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        await wire.send(200, offer, group=GROUP, message_thread_id=10)
        assert wire.banned == {200}
        score.assert_awaited_once()


async def test_same_author_distinct_posts_not_edits_or_same_thread(tmp_path, models, score):
    score.return_value = None
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for mid, thread in [(30, 10), (30, 10), (31, 10)]:
            await wire.send(200, CREW, group=GROUP, message_id=mid, message_thread_id=thread)
        assert not wire.banned
        await wire.send(200, CREW.upper().replace(" ", "\n"), group=GROUP, message_id=32,
                        reply_to_message={"message_id": 11, "date": 1700000000,
                                          "chat": {"id": GROUP, "type": "supergroup"},
                                          "is_automatic_forward": True, "text": "Афиша концерта"})
        assert wire.banned == {200}
        await wire.send(OWNER, "/banstats")
        assert "Повторов автора под разными постами: 1" in wire.cards[OWNER].text
        assert sorted(wire.deleted) == [30, 31, 32]


async def test_removes_matching_copies_including_late_delivery(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .1
        await wire.send(201, CREW, group=GROUP, message_id=39, message_thread_id=7)
        await wire.send(200, "Кто идет сегодня?", group=GROUP, message_id=40, message_thread_id=7)
        await wire.send(200, CREW, group=GROUP, message_id=41, message_thread_id=10)
        assert not wire.banned
        for mid in (42, 43):
            await wire.send(200, CREW, group=GROUP, message_id=mid, message_thread_id=mid-31)
        assert wire.banned == {200}
        assert sorted(wire.deleted) == [41, 42, 43]
        await wire.send(OWNER, "/banstats")
        assert "Удалено сообщений: 3" in wire.cards[OWNER].text


async def test_edited_ticket_is_not_removed_with_later_spam(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .1
        await wire.send(200, CREW, group=GROUP, message_id=20, message_thread_id=10)
        await wire.send(200, "Куплю билет", group=GROUP, message_id=20, message_thread_id=10)
        await wire.send(200, CREW, group=GROUP, message_id=21, message_thread_id=11)
        await wire.send(200, CREW, group=GROUP, message_id=22, message_thread_id=12)
        assert sorted(wire.deleted) == [21, 22]


async def test_partial_cleanup_failure_does_not_hide_ban_or_skip_other_copies(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        score.return_value = .1
        attempts = []

        async def partial(bot, method, **kwargs):
            if isinstance(method, DeleteMessage):
                attempts.append(method.message_id)
                if method.message_id == 21:
                    raise TelegramBadRequest(method, "Bad Request: message to delete not found")
                if method.message_id == 22:
                    raise TelegramForbiddenError(method, "no permission")
                if attempts.count(method.message_id) == 1:
                    raise TelegramNetworkError(method, "temporary")
            return await wire.request(bot, method, **kwargs)

        wire.bot.session.make_request = partial
        for mid, parent in [(21, 10), (22, 10), (23, 11)]:
            await wire.send(200, CREW, group=GROUP, message_id=mid, message_thread_id=parent)
        assert attempts == [21, 22, 23, 23] and wire.deleted == [23]
        await wire.send(OWNER, "/banstats")
        status = wire.cards[OWNER].text
        assert "На проверке: 1" in status
        assert "Удалено сообщений: 1, уже отсутствовали: 1" in status
        assert "Не подтверждено удалений: 1" in status


async def test_crosspost_window_and_scope(monkeypatch):
    service = guard.RecentComments()
    def observe(*args):
        return service.cross_posted(service.remember(*args))

    clock = SimpleNamespace(monotonic=Mock(return_value=100))
    monkeypatch.setattr(guard, "time", clock)
    monkeypatch.setattr(guard, "MAX_RECENT", 2)
    assert not observe(CREW, 1, 21, 10)
    assert not observe(CREW, 1, 21, 11)
    assert not observe(CREW, 1, 22, None)
    assert not observe(CREW, 2, 23, 12)
    assert not observe(CREW, 1, 24, 11)
    assert observe(CREW, 1, 25, 12)
    assert len(service.posts) == 2
    clock.monotonic.return_value += 600
    assert not observe(CREW, 1, 26, 13)
    assert len(service.posts) == 1


async def test_ordinary_replies_do_not_establish_a_crosspost(tmp_path, models, score):
    score.return_value = .1
    async with startup(tmp_path) as wire:
        models[-1].matches = False
        for parent in (10, 11):
            await wire.send(200, CREW, group=GROUP, reply_to_message={
                "message_id": parent, "date": 1700000000,
                "chat": {"id": GROUP, "type": "supergroup"}, "text": "Привет",
            })
        assert not wire.banned


async def test_crosspost_does_not_override_protection(tmp_path, models, score):
    async with startup(tmp_path) as wire:
        await submit(wire, "ham", CREW)
        models[-1].matches = False
        for uid, text in enumerate((
            CREW, "Кто завтра идёт в клуб, возьмите меня с собой!",
            "Продам 2 билета на завтра. Цена за оба 4500, писать в личку",
            "Мне прислали такое сообщение: " + CREW, "Осторожно, мошенники! " + CREW,
            "На фестиваль " + CREW, "Ищем людей на завтра, оплата за такси 3000",
            "Нужны помощники на завтра для сцены, платим 4000",
            "На завтра нужны помощники, сбор в 12:00. Кто может?",
        ), 300):
            for thread in (10, 11, 12):
                await wire.send(uid, text, group=GROUP, message_thread_id=thread)
        assert not wire.banned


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
