import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import BanChatMember

from app import main
from app.db.ban_journal import BanJournal
from app.services.antispam import SpamChecker
from test_spam_training import FORWARDED, GROUP, OWNER, startup, submit


SALE = "Продам Ray-Ban второго поколения за 29к, не вскрытые, любые проверки."
JOB = "Большой заработок без вложений! 🔥\n2–3 часа в день и 18 000 рублей на руки.\nЗа трудоустройством: @example_job"
TICKET = "Продам два билета на концерт за 4к. Пишите в личку."
PITCHES = [
    "Реальный шанс начать зарабатывать от 18.000р в день уже сегодня, пиши @example_job",
    "Нужен человек на подработку, со свободным графиком, ежедневной оплатой в 6 тысяч. Писать в лс",
    "Лёгкие задания\nЗанятость 3–4 часа\nОплата 6к в день",
    "Открываю точку, нужны люди для подготовки к открытию. Возраст по барабану. "
    "Плачу от 8.5кКому интересно пишите в лс",
    "找活人做裙演, 按数量结算 当日洁 @example_work",
    "新料子到 专注小额BC白姿兑换堵姿 @example_offer",
    "Привет, нужно 3 человека на демонтаж дачи. Проезд обеспечим, 7000 за смену https://t.me/example_work",
]


@pytest.fixture
def classifier(monkeypatch):
    checker = SpamChecker(SimpleNamespace(closed=False), 1, "test", lambda: True)
    checker._post = AsyncMock()
    checker.learn = AsyncMock()

    @asynccontextmanager
    async def factory():
        yield checker

    monkeypatch.setattr(main, "_classifier", factory)
    return checker


def verdict(spam):
    return {"spam": spam, "checks": [
        {"name": name, "spam": spam} for name in ("classifier", "similarity")
    ]}


@pytest.mark.asyncio
async def test_offers_use_normal_moderation_and_ban_journal(tmp_path, classifier, caplog):
    classifier._post.return_value = verdict(False)
    caplog.set_level(logging.INFO, logger="app")
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((
            SALE, JOB, "Продам айфон 15 за 35 000 ₽", "Продаю наушники, пишите в лс",
            "Всем привет! Продаётся новый холодильник. Цена 10000 руб.",
            "Продам чехол для планшета за 700 рублей, самовывоз.",
        ), 110):
            await wire.send(uid, text, group=GROUP)
            assert uid in wire.banned
        journal = BanJournal(wire.store.database, GROUP)
        assert await journal.counts(wire.bot.id) == {"open": 6}
        assert "Ray-Ban" not in caplog.text and "example_job" not in caplog.text


@pytest.mark.asyncio
async def test_ticket_sales_veto_even_a_positive_statistical_match(tmp_path, classifier):
    classifier._post.return_value = verdict(True)
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((
            TICKET, "Продам 2 проходки на завтра за 3к", "Продаю входной в фан-зону, 2000₽",
            "Куплю 2 тикета за 6к", "Есть лишний билет, отдам по номиналу",
            "Продам 2 на концерт за 5000 рублей, пишите в лс",
            "Продаю два на завтра за 3к, телефон для связи в профиле",
            "Продажа билетов по номиналу, напишите в лс",
        ), 120):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned
        await wire.send(130, "Обычная проверка остальных решений фильтра.", group=GROUP)
        assert wire.banned == {130}


@pytest.mark.asyncio
async def test_no_sales_ban_for_ambiguous_offers_and_reports(tmp_path, classifier):
    classifier._post.return_value = verdict(False)
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((
            "Куплю телефон за 12к", "Я продал свои очки за 4000 рублей",
            "Продам два на завтра за 4к", "Продам телефон", "Продам душу за 3к",
            "Продам за 3000 рублей, телефон для связи в профиле",
            "Продам телефон за 15к или лучше оставить?", "Продам мерч группы, футболка за 2к",
            "Кто-то пишет: " + SALE, "Осторожно, мошенники! " + JOB,
            "Пишут про заработок без вложений, 3 часа в день, кто проверял?",
            "Нужны волонтёры на фестиваль, оплата 2000 рублей, за трудоустройством @example_job",
        ), 140):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned


@pytest.mark.asyncio
async def test_specific_solicitations_do_not_need_a_positive_classifier(tmp_path, classifier):
    classifier._post.return_value = verdict(False)
    async with startup(tmp_path) as wire:
        for uid, text in enumerate(PITCHES, 180):
            await wire.send(uid, text, group=GROUP)
            assert uid in wire.banned
            await wire.send(uid + 10, "Мне прислали такое сообщение: " + text, group=GROUP)
            assert uid + 10 not in wire.banned
        assert len(wire.banned) == len(PITCHES)


@pytest.mark.asyncio
async def test_preserve_normal_work_conversations_and_other_languages(tmp_path, classifier):
    classifier._post.return_value = verdict(False)
    async with startup(tmp_path) as wire:
        for uid, text in enumerate((
            "В школе дали лёгкие задания. Готовлюсь три часа в день.",
            "Лёгкие задания. Занятость 2–3 часа. Оплата по согласованию",
            "Нужно 4 человека на демонтаж сцены. 7000 за смену https://t.me/example_concert",
            "Работал на демонтаже со свободным графиком. Получал 8000 за смену.",
            "Нужны 3 человека на демонтаж, есть кто рядом?",
            "Нужны 3 человека на концерт. За билет 2000, писать в лс",
            "Ищу подработку со свободным графиком, ежедневная оплата 4 тысячи, пишите в лс",
            "Как начать зарабатывать 30.000 в день? Это ведь обман, @example_friend?",
            "今天有人一起去听音乐会吗？ @example_friend", "找群演，片酬当日结算，联系 @example_casting",
            "外币兑换在哪里？ @example_friend", "找活人做裙演，数量结算",
            "Перевод объявления: 新料子到 专注小额BC白姿兑换堵姿 @example_friend",
        ), 210):
            await wire.send(uid, text, group=GROUP)
        assert not wire.banned


@pytest.mark.asyncio
async def test_offer_exceptions_still_apply_to_new_rules(tmp_path, classifier):
    classifier._post.return_value = verdict(False)
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, SALE, group=GROUP)
        await wire.send(160, SALE, group=GROUP, forward_origin=FORWARDED)
        await wire.send(161, JOB, group=GROUP, sender_chat={"id": GROUP, "type": "supergroup"})
        await wire.send(162, SALE, group=GROUP, entities=[{"type": "blockquote", "offset": 0, "length": len(SALE)}])
        await submit(wire, "ham", SALE)
        await wire.send(163, SALE, group=GROUP)
        classifier.alive = lambda: False
        await wire.send(164, JOB, group=GROUP)
        assert not wire.banned


@pytest.mark.asyncio
async def test_live_counters_separate_ignored_paused_and_rejected(tmp_path, classifier):
    classifier._post.return_value = verdict(False)
    async with startup(tmp_path) as wire:
        async def reject(bot, method, **kwargs):
            if isinstance(method, BanChatMember):
                raise TelegramForbiddenError(method, "no permission")
            return await wire.request(bot, method, **kwargs)

        wire.bot.session.make_request = reject
        await wire.send(180, JOB, group=GROUP, forward_origin=FORWARDED)
        await wire.send(181, JOB, group=GROUP - 1)
        await wire.send(182, TICKET, group=GROUP)
        await wire.send(183, JOB, group=GROUP)
        classifier.alive = lambda: False
        await wire.send(184, SALE, group=GROUP)
        await wire.send(OWNER, "/banstats")
        report = wire.cards[OWNER].text
        for line in (
            "Всего автобанов: 0", "Фильтр сейчас: недоступен", "Сообщений и правок из группы: 4",
            "Передано на проверку: 2", "Пропущено при недоступном фильтре: 1", "Срабатываний: 1",
            "Запросов на бан: 1", "Отказов Telegram: 1",
        ):
            assert line in report
        assert JOB not in report and SALE not in report
    classifier.alive = lambda: True
    async with startup(tmp_path) as wire:
        await wire.send(OWNER, "/banstats")
        assert "Фильтр сейчас: готов" in wire.cards[OWNER].text
        assert "Сообщений и правок из группы: 0" in wire.cards[OWNER].text
