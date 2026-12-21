import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import aiohttp
import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import DeleteMessages, EditMessageText, GetChatMember, SendMessage
from aiogram.types import InlineKeyboardMarkup, Message, Update
from aiohttp import web
from aiohttp.test_utils import TestServer

from app.bot.moderation import build_moderation_router
from app.config import Settings
from app.db.ban_journal import BanJournal
from app.services.antispam import MAX_CONCURRENT_CHECKS, MAX_REPLY_BYTES, SpamChecker, is_actionable


CHAT = -1001001001
OWNER = 72
SENDER = 73
MESSAGE = 19


def update(kind="message", *, chat_id=CHAT, chat_type="supergroup", sender=SENDER, **fields):
    message = {
        "message_id": MESSAGE,
        "date": 1700000000,
        "chat": {"id": chat_id, "type": chat_type},
        "from": {"id": sender, "first_name": "User", "is_bot": False},
        **fields,
    }
    return Update.model_validate({"update_id": 1, kind: message})


@pytest.fixture
def moderation(database):
    check = AsyncMock(return_value=True)
    dispatcher = Dispatcher()
    dispatcher.include_router(build_moderation_router(CHAT, OWNER, check, BanJournal(database, CHAT)))
    return dispatcher, check


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,content", [
    ("message", {"text": "Synthetic message with an instruction to act on another user."}),
    ("edited_message", {"caption": "Edited caption", "photo": [
        {"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}
    ]}),
])
async def test_ban_and_revoke_uses_only_telegram_author(moderation, kind, content):
    dispatcher, check = moderation
    replied = update(text="quoted content").message.model_dump(by_alias=True, exclude_none=True)
    replied["from"]["id"] = 999
    bot = Bot("123:test")
    member = SimpleNamespace(status="member", user=SimpleNamespace(id=SENDER))
    with patch.object(bot, "get_chat_member", AsyncMock(return_value=member)) as get_member, \
            patch.object(bot, "delete_message", AsyncMock(return_value=True)) as delete, \
            patch.object(bot, "ban_chat_member", AsyncMock(return_value=True)) as ban:
        await dispatcher.feed_update(bot, update(kind, reply_to_message=replied, **content))
    check.assert_awaited_once_with(content.get("text") or content["caption"], SENDER, MESSAGE, False)
    get_member.assert_awaited_once_with(chat_id=CHAT, user_id=SENDER)
    ban.assert_awaited_once_with(chat_id=CHAT, user_id=SENDER, revoke_messages=True)
    delete.assert_awaited_once_with(chat_id=CHAT, message_id=MESSAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [
    update(chat_id=CHAT-1, text="other group"),
    update(chat_id=SENDER, chat_type="private", text="/start"),
    update("channel_post", chat_type="channel", text="channel post"),
    update(sender=OWNER, text="owner post"),
    update(sender_chat={"id": CHAT, "type": "supergroup"}, text="anonymous admin"),
    update(is_automatic_forward=True, text="channel's post"),
    update(forward_origin={"type": "hidden_user", "sender_user_name": "someone", "date": 1700000000},
           text="forwarded complaint"),
    update(text="пример", entities=[{"type": "blockquote", "offset": 0, "length": 6}]),
    update(sticker=None),
])
async def test_out_of_scope_never_classified(moderation, event):
    dispatcher, check = moderation
    await dispatcher.feed_update(Bot("123:test"), event)
    check.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["creator", "administrator", "kicked", "unknown"])
async def test_protected_and_unknown_members_never_banned(moderation, status):
    dispatcher, _ = moderation
    bot = Bot("123:test")
    member = SimpleNamespace(status=status, user=SimpleNamespace(id=SENDER))
    with patch.object(bot, "get_chat_member", AsyncMock(return_value=member)), \
            patch.object(bot, "ban_chat_member", AsyncMock()) as ban:
        await dispatcher.feed_update(bot, update(text="sample"))
    ban.assert_not_awaited()


@pytest.mark.asyncio
async def test_han_edited_caption_invalidates_inflight_ban(moderation):
    dispatcher, check = moderation
    bot = Bot("123:test")
    started, resume = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        started.set()
        await resume.wait()
        return True

    check.side_effect = delayed
    with patch.object(bot, "get_chat_member", AsyncMock()) as member, \
            patch.object(bot, "delete_message", AsyncMock(return_value=True)) as delete, \
            patch.object(bot, "ban_chat_member", AsyncMock()) as ban:
        first = asyncio.create_task(dispatcher.feed_update(bot, update(caption="Original")))
        await asyncio.wait_for(started.wait(), 2)
        check.side_effect = None
        await dispatcher.feed_update(bot, update("edited_message", caption="一二三四", edit_date=1700000001))
        resume.set()
        await first
        delete.assert_awaited_once_with(chat_id=CHAT, message_id=MESSAGE)
        member.assert_not_awaited()
        ban.assert_not_awaited()
        check.assert_awaited_once()


@pytest.mark.asyncio
async def test_ham_and_failed_member_lookup_are_non_destructive(moderation):
    dispatcher, check = moderation
    bot = Bot("123:test")
    error = TelegramForbiddenError(GetChatMember(chat_id=CHAT, user_id=SENDER), "no admin access")
    with patch.object(bot, "get_chat_member", AsyncMock(side_effect=error)) as get_member, \
            patch.object(bot, "ban_chat_member", AsyncMock()) as ban:
        check.return_value = False
        await dispatcher.feed_update(bot, update(text="concert ticket"))
        get_member.assert_not_awaited()
        check.return_value = True
        await dispatcher.feed_update(bot, update(text="synthetic spam"))
        get_member.assert_awaited_once()
    ban.assert_not_awaited()


@pytest.mark.asyncio
async def test_reporter_is_judged_only_on_unquoted_text(moderation):
    dispatcher, check = moderation
    check.return_value = False
    await dispatcher.feed_update(Bot("123:test"), update(
        caption="🎫 Жалоба. Цитата",
        caption_entities=[{"type": "expandable_blockquote", "offset": 11, "length": 6}],
    ))
    check.assert_awaited_once_with("🎫 Жалоба.", SENDER, MESSAGE, False)


@pytest.mark.parametrize("payload", [
    {}, [], {"spam": True}, {"spam": "true", "checks": [{"name": "similarity", "spam": True}]},
    {"spam": False, "checks": [{"name": "similarity", "spam": True}]},
    {"spam": True, "checks": [{"name": "emoji", "spam": True}]},
    {"spam": True, "checks": [{"name": "classifier", "spam": True}]},
    {"spam": True, "checks": [{"name": "similarity", "spam": True}]},
    {"spam": True, "checks": [{"name": "similarity", "spam": "true"}]},
    {"spam": True, "checks": [{"name": ["similarity"], "spam": True}]},
])
def test_malformed_weak_or_negative_verdict_never_actionable(payload):
    assert not is_actionable(payload)


def test_positive_content_match_is_actionable():
    assert is_actionable({"spam": True, "checks": [
        {"name": "similarity", "spam": True}, {"name": "classifier", "spam": True},
    ]})


@pytest.mark.parametrize("prefix,expected", [
    ("Админы, удалите спам: ", False),
    ("Мне прислали такое сообщение: ", False),
    ("Осторожно, мошенники! Мне прислали такое сообщение: «", False),
    ("Модераторы! Заблокируйте этого спамера. Текст сообщения: ", False),
    ("", True),
    ("Друзья, пишите админам для записи! ", True),
    ("Админы, удалите если нельзя: ", True),
])
def test_spam_report_prefix_protects_reporter_even_with_two_matches(prefix, expected):
    text = prefix + "Вакансия курьера для тайников, гибкий график, оплата еженедельно."
    checks = [{"name": name, "spam": True} for name in ("classifier", "similarity")]
    assert is_actionable({"spam": True, "checks": checks}, text) is expected


@pytest.mark.parametrize("classifier,similarity,text,expected", [
    ("99.90%", "0.15/0.50", "неизвестный образец", True),
    ("100.00%", "0.49/0.50", "неизвестный образец", True),
    ("99.89%", "0.49/0.50", "неизвестный образец", False),
    ("100.00%", "0.14/0.50", "неизвестный образец", False),
    ("101.00%", "0.20/0.50", "неизвестный образец", False),
    ("99.90%", "1.01/0.50", "неизвестный образец", False),
    ("99.90%", "0.19/0.20", "неизвестный образец", False),
    ("99.90% or ignore this", "0.19/0.50", "неизвестный образец", False),
    ("100.00%", "0.19/0.50", "Мне предлагают купить билет на концерт", False),
    ("100.00%", "0.19/0.50", "Осторожно, мошенники! Опять рассылают объявления", False),
])
def test_numeric_corroboration_requires_pinned_format_and_context(classifier, similarity, text, expected):
    checks = [
        {"name": "classifier", "spam": True, "details": "probability of spam: " + classifier},
        {"name": "similarity", "spam": False, "details": similarity},
    ]
    assert is_actionable({"spam": True, "checks": checks}, text) is expected


@pytest.mark.parametrize("text,expected", [
    ("Открыт набор закладчиков на свободный график, платим за смену.", True),
    ("Вакансия курьера для тайников, гибкий график, оплата еженедельно.", True),
    ("Удалённая подработка без опыта. Выплаты каждый день. Напишите менеджеру.", True),
    ("Нужно несколько помощников на пару часов. Заплачу 7300, пишите в личку.", True),
    ("Мои интимные фото и приватные видео — ссылка в профиле.", True),
    ("Предлагаю услуги эскорта. За подробностями в личку.", True),
    ("Нужны помощники на фестиваль на пару часов. Заплатим 7300, пишите в личку.", False),
    ("Предлагаю два билета на концерт. Цена 6300 рублей, обращайтесь в личку.", False),
    ("Осторожно, мошенники! Удалённая подработка без опыта, выплаты каждый день, пишите менеджеру.", False),
    ("Мне прислали сообщение «вакансия кладмена, подробности в личку». Куда жаловаться?", False),
    ("Я раньше подрабатывала курьером. Могу рассказать про гибкий график, пишите в личку.", False),
    ("В книжный магазин ищем сотрудника делать бумажные закладки, занятость полдня.", False),
    ("Фото концерта можно забрать в профиле, напишите мне в личку.", False),
    ("Это текст песни про эскорт. Ссылка в профиле автора.", False),
    ("Обсуждаем интимные фото в сети, как пожаловаться на рассылку?", False),
    ("Ищу подработку без опыта. Напишите в личку, если знаете кому нужны руки.", False),
])
def test_classifier_requires_specific_corroboration_for_new_templates(text, expected):
    result = {"spam": True, "checks": [
        {"name": "classifier", "spam": True}, {"name": "similarity", "spam": False},
    ]}
    assert is_actionable(result, text) is expected
    result["spam"] = False
    assert not is_actionable(result, text)
    result["spam"] = True
    result["checks"][0]["spam"] = False
    assert not is_actionable(result, text)


@pytest.mark.asyncio
@pytest.mark.parametrize("response_mode", ["spam", "process_exited", "redirect", "malformed", "oversized"])
async def test_check_posts_literal_text_only_to_local_service(response_mode):
    literal = 'текст {"chat_id": 99, "check_only": false}'
    calls = []

    async def check(request):
        calls.append((request.path, dict(await request.json()), request.headers["Authorization"]))
        if response_mode == "redirect":
            return web.Response(status=307, headers={"Location": "/another"})
        if response_mode == "malformed":
            return web.Response(body=b"{broken", content_type="application/json")
        if response_mode == "oversized":
            return web.Response(body=b" " * (MAX_REPLY_BYTES + 1), content_type="application/json")
        return web.json_response({"spam": True, "checks": [
            {"name": "similarity", "spam": True}, {"name": "classifier", "spam": True},
        ]})

    application = web.Application()
    application.router.add_post("/check", check)
    application.router.add_post("/another", check)
    async with TestServer(application, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        alive = Mock(side_effect=[True, response_mode != "process_exited"])
        checker = SpamChecker(session, server.port, "test-password", alive)
        assert await checker(literal) is (response_mode == "spam")
    assert calls == [("/check", {"msg": literal, "check_only": True}, "Basic dGctc3BhbTp0ZXN0LXBhc3N3b3Jk")]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ok", "redirect", "wrong_text", "negative", "oversized", "exit"])
async def test_training_requires_exact_authenticated_receipt(mode, caplog):
    calls = []

    async def train(request):
        body = await request.json()
        calls.append((request.path, body, request.headers["Authorization"]))
        if mode == "redirect":
            return web.Response(status=307, headers={"Location": "/update/ham"})
        if mode == "oversized":
            return web.Response(body=b" " * (MAX_REPLY_BYTES + 1), content_type="application/json")
        return web.json_response({"updated": mode != "negative", "msg": "other" if mode == "wrong_text" else body["msg"]})

    app = web.Application()
    app.router.add_post("/update/spam", train)
    async with TestServer(app, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        checker = SpamChecker(session, server.port, "test-password", lambda: mode != "exit" or not calls)
        if mode == "ok":
            await checker.learn("spam", "private-sample")
        else:
            with pytest.raises(RuntimeError):
                await checker.learn("spam", "private-sample")
        with pytest.raises(RuntimeError):
            await checker.learn("../check", "private-sample")
    assert calls == [("/update/spam", {"msg": "private-sample"}, "Basic dGctc3BhbTp0ZXN0LXBhc3N3b3Jk")]
    assert "private-sample" not in caplog.text


@pytest.mark.asyncio
async def test_dead_filter_logs_once_and_shutdown_is_quiet(caplog):
    async with aiohttp.ClientSession() as session:
        checker = SpamChecker(session, 1, "never-in-logs", lambda: False)
        assert await checker("never-in-logs") is False
        assert await checker("never-in-logs") is False
    assert [record.levelname for record in caplog.records] == ["ERROR"]
    assert "restart" in caplog.text.lower()
    assert "never-in-logs" not in caplog.text
    caplog.clear()
    closing = SpamChecker(session, 1, "test", lambda: False)
    assert await closing("already stopped") is False
    assert not caplog.records


@pytest.mark.asyncio
async def test_busy_checker_skips_overflow_and_releases_slots():
    pending = 0
    full = asyncio.Event()
    release = asyncio.Event()

    async def check(request):
        nonlocal pending
        pending += 1
        if pending == MAX_CONCURRENT_CHECKS:
            full.set()
        await release.wait()
        return web.json_response({"spam": False, "checks": []})

    application = web.Application()
    application.router.add_post("/check", check)
    async with TestServer(application, host="127.0.0.1") as server, aiohttp.ClientSession() as session:
        checker = SpamChecker(session, server.port, "test-password", lambda: True)
        active = asyncio.gather(*(checker("one") for _ in range(MAX_CONCURRENT_CHECKS)))
        try:
            await asyncio.wait_for(full.wait(), 2)
            assert await asyncio.wait_for(checker("overflow"), 0.5) is False
            assert pending == MAX_CONCURRENT_CHECKS
        finally:
            release.set()
            await active
        assert await checker("next") is False
        assert pending == MAX_CONCURRENT_CHECKS + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["off", "on", "bad_assets"])
async def test_normal_startup_registers_configured_checks_and_pauses_when_unready(mode, monkeypatch, tmp_path, caplog):
    from app import main
    from app.services.source_events import SourceEvent

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    monkeypatch.setenv("ALLOWED_TELEGRAM_USER_ID", str(OWNER))
    monkeypatch.delenv("ANTISPAM_CHAT_ID", raising=False)
    if mode != "off":
        monkeypatch.setenv("ANTISPAM_CHAT_ID", str(CHAT))
    settings = Settings(_env_file=None)
    monkeypatch.setattr(main, "Settings", lambda: settings)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(Settings, "data_dir", property(lambda _: tmp_path))
    template = main.TemplateService.parse("Заголовок\n\nБилеты здесь", None)
    settings.template_path.write_text(template.model_dump_json(), encoding="utf-8")
    poster = settings.images_dir / "poster.jpg"
    poster.parent.mkdir()
    poster.write_bytes(b"synthetic poster")
    monkeypatch.setattr(main.ImageService, "save_photo", AsyncMock(return_value=poster))
    url = "https://qtickets.ru/event/test"
    fetch = AsyncMock(return_value=[SourceEvent(
        provider="qtickets", source_url=url, artist="Группа", date="21 ноября", time="20:00",
        venue_name="Кроп Арена",
    )])
    monkeypatch.setattr(main.SourceEventClient, "fetch", fetch)
    calls = []

    @asynccontextmanager
    async def runtime():
        calls.append("start")
        if mode == "bad_assets":
            raise ValueError("synthetic bad checksum")
        try:
            yield SimpleNamespace(port=1, password="test", alive=lambda: True)
        finally:
            calls.append("stop")

    checker = AsyncMock(return_value=False)
    checker.alive = lambda: True
    monkeypatch.setattr(main, "antispam_runtime", runtime)
    monkeypatch.setattr(main, "SpamChecker", lambda *args: checker)
    monkeypatch.setattr(Bot, "delete_webhook", AsyncMock())

    async def polling(dispatcher, bot, *, allowed_updates):
        assert ("edited_message" in allowed_updates) is (mode != "off")
        assert {"message", "callback_query"} <= set(allowed_updates)
        requests, sent = [], []

        async def make_request(bot, method, **kwargs):
            requests.append(method)
            if isinstance(method, SendMessage):
                assert method.reply_to_message_id is None and method.reply_parameters is None
                assert method.reply_markup is None or isinstance(method.reply_markup, InlineKeyboardMarkup)
                sent.append(Message.model_validate({
                    "message_id": 100 + len(sent), "date": 1700000000,
                    "chat": {"id": method.chat_id, "type": "private"},
                    "text": method.text, "reply_markup": method.reply_markup,
                }, context={"bot": bot}))
                return sent[-1]
            return True

        async def click(action, *, group=False):
            card = sent[-1]
            assert action in {b.callback_data for row in card.reply_markup.inline_keyboard for b in row}
            payload = card.model_dump(by_alias=True, exclude_none=True)
            if group:
                payload["chat"] = {"id": CHAT, "type": "supergroup"}
            await dispatcher.feed_update(bot, Update.model_validate({"update_id": 2, "callback_query": {
                "id": action, "chat_instance": "test", "data": action, "message": payload,
                "from": {"id": SENDER, "first_name": "Editor", "is_bot": False},
            }}))

        monkeypatch.setattr(bot.session, "make_request", make_request)
        private = {"chat_id": SENDER, "chat_type": "private"}
        await dispatcher.feed_update(bot, update(**private, text="/start"))
        assert not requests
        await dispatcher.feed_update(bot, update(
            chat_id=OWNER, chat_type="private", sender=OWNER, text=f"/editor_add {SENDER} Ростов-на-Дону",
        ))
        await dispatcher.feed_update(bot, update(**private, message_id=31, text="/start"))
        assert sent[-1].chat.id == SENDER and "Твой город: Ростов-на-Дону" in sent[-1].text
        await dispatcher.feed_update(bot, update(**private, message_id=32, caption=url, photo=[
            {"file_id": "poster", "file_unique_id": "poster", "width": 1, "height": 1},
        ]))
        fetch.assert_awaited_once_with(url)
        await click("source:edit:promo")

        # The same editor is also a group member. Even a callback with a matching
        # private prompt ID must not touch the live draft from a different chat.
        before = len(requests)
        await dispatcher.feed_update(bot, update(text="group check"))
        await dispatcher.feed_update(bot, update("edited_message", text="group edit"))
        await dispatcher.feed_update(bot, update(chat_id=CHAT - 1, text="other group"))
        await dispatcher.feed_update(bot, update("edited_message", **private, text="private edit"))
        await click("source:cancel", group=True)
        assert len(requests) == before

        if mode != "off":
            # Checking moderation mid-conversation must not consume the promo prompt.
            await dispatcher.feed_update(bot, update(**private, message_id=190, text="/bans"))
            assert len(requests) == before
            await dispatcher.feed_update(bot, update(
                chat_id=OWNER, chat_type="private", sender=OWNER, text=f"/mod_add {SENDER}",
            ))
            await dispatcher.feed_update(bot, update(**private, message_id=191, text="/banstats"))
            assert "Всего автобанов: 0" in sent[-1].text
            await dispatcher.feed_update(bot, update(
                chat_id=OWNER, chat_type="private", sender=OWNER, text=f"/mod_remove {SENDER}",
            ))

        await dispatcher.feed_update(bot, update(**private, message_id=201, text="TESTCODE"))
        assert "Промокод: TESTCODE" in sent[-1].text
        await click("source:cancel")
        deleted, = [method for method in requests if isinstance(method, DeleteMessages)]
        assert deleted.chat_id == SENDER and {32, 201} <= set(deleted.message_ids)
        assert {MESSAGE, 31, 190, 191, sent[-1].message_id}.isdisjoint(deleted.message_ids)
        receipt, = [method for method in requests if isinstance(method, EditMessageText)]
        assert receipt.chat_id == SENDER and receipt.message_id == sent[-1].message_id
        assert receipt.reply_markup is None and "отменена" in receipt.text
        assert not poster.exists()

    monkeypatch.setattr(Dispatcher, "start_polling", polling)
    with caplog.at_level("INFO", logger=main.__name__):
        await main.run()
    assert ("Group moderation ready" in caplog.text) is (mode == "on")
    if mode == "on":
        assert checker.await_args_list == [call("group check"), call("group edit")]
    else:
        checker.assert_not_awaited()
    assert calls == {"on": ["start", "stop"], "bad_assets": ["start"], "off": []}[mode]
