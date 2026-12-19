"""Exercise the actual startup router order, SQLite and an isolated Telegram transport."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.methods import (
    AnswerCallbackQuery, BanChatMember, DeleteMessage, DeleteWebhook, EditMessageReplyMarkup, EditMessageText,
    DeleteMyCommands, GetChatMember, SendMessage, SetMyCommands, UnbanChatMember,
)
from aiogram.types import ChatMemberBanned, ChatMemberMember, Message, Update

from app import main
from app.config import Settings
from app.services import antispam_assets as assets


OWNER, MOD, EDITOR, OUTSIDER = 51, 52, 53, 54
GROUP = -100900
SPAM = "Набираем людей на работу. График свободный, зарплата от 7000 в день. Подробности в лс."
NORMAL = "Отдам два билета на концерт за 4500 рублей, передам у входа."
INSTALLED = (assets.ASSET_DIR / assets.ARCHIVE).is_file()


def actor(uid):
    return {"id": uid, "first_name": f"User {uid}", "is_bot": False}


class TelegramDouble:
    """Only these Bot API operations may be attempted, even during startup."""

    def __init__(self):
        self.banned = set()
        self.deleted = []
        self.requests = []
        self.cards = {}
        self.sequence = 0
        self.menus = {}

    async def request(self, bot, method, **kwargs):
        self.requests.append(method)
        if isinstance(method, (SetMyCommands, DeleteMyCommands)):
            assert method.scope.type == "chat" and method.scope.chat_id > 0
            assert method.scope.chat_id in {OWNER, EDITOR, MOD}
            if isinstance(method, SetMyCommands):
                self.menus[method.scope.chat_id] = [c.command for c in method.commands]
            else:
                self.menus.pop(method.scope.chat_id, None)
            return True
        if isinstance(method, (DeleteWebhook, AnswerCallbackQuery)):
            return True
        if isinstance(method, DeleteMessage):
            assert method.chat_id == GROUP
            self.deleted.append(method.message_id)
            return True
        if isinstance(method, (GetChatMember, BanChatMember, UnbanChatMember)):
            assert method.chat_id == GROUP
            uid = method.user_id
            if isinstance(method, GetChatMember):
                if uid in self.banned:
                    return ChatMemberBanned(user=actor(uid), until_date=0)
                return ChatMemberMember(user=actor(uid))
            if isinstance(method, BanChatMember):
                assert method.revoke_messages is True and uid not in self.banned
                self.banned.add(uid)
            else:
                assert method.only_if_banned is True
                self.banned.remove(uid)
            return True
        assert isinstance(method, (SendMessage, EditMessageText, EditMessageReplyMarkup))
        assert method.chat_id in {OWNER, MOD, EDITOR}
        if isinstance(method, SendMessage):
            assert method.reply_to_message_id is None and method.reply_parameters is None
            if method.text.startswith("Автобан "):
                assert method.protect_content is True
        card = {
            "message_id": getattr(method, "message_id", None) or 1000 + len(self.requests),
            "from": {"id": bot.id, "first_name": "TUSIM", "is_bot": True},
            "chat": {"id": method.chat_id, "type": "private"}, "date": 1700000000,
            "text": getattr(method, "text", None), "reply_markup": method.reply_markup,
        }
        self.cards[method.chat_id] = Message.model_validate(card, context={"bot": bot})
        return self.cards[method.chat_id]

    async def feed(self, **fields):
        self.sequence += 1
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": self.sequence, **fields}))

    async def send(self, uid, text, *, group=None, **extra):
        await self.feed(message={
            "message_id": self.sequence + 1, "date": 1700000000, "from": actor(uid),
            "chat": {"id": group or uid, "type": "supergroup" if group else "private"},
            "text": text, **extra,
        })

    def button(self, uid, label):
        card = self.cards[uid]
        return next(b.callback_data for row in card.reply_markup.inline_keyboard for b in row if label in b.text)

    async def click(self, uid, data):
        await self.feed(callback_query={
            "id": str(self.sequence + 1), "from": actor(uid), "chat_instance": "private",
            "message": self.cards[uid].model_dump(by_alias=True, exclude_none=True), "data": data,
        })


@pytest.mark.asyncio
@pytest.mark.parametrize("real_filter", [
    False,
    pytest.param(True, marks=pytest.mark.skipif(not INSTALLED, reason="Pinned TG-Spam assets required")),
])
async def test_live_router_order_roles_and_review_across_restarts(tmp_path, monkeypatch, caplog, real_filter):
    wire = TelegramDouble()
    monkeypatch.setattr(AiohttpSession, "make_request", wire.request)
    monkeypatch.setattr(main, "configure_logging", lambda _: None)
    monkeypatch.setattr(Settings, "data_dir", property(lambda _: tmp_path))

    @asynccontextmanager
    async def fake_runtime():
        if mode == "ready":
            yield SimpleNamespace(port=1, password="synthetic", alive=lambda: True)
        else:
            raise OSError("assets missing")

    async def poll(dispatcher, bot, *, allowed_updates):
        wire.dispatcher, wire.bot = dispatcher, bot
        if mode == "ready":
            assert {"chat_member", "edited_message", "message", "callback_query"} <= set(allowed_updates)
            await wire.send(OWNER, f"/editor_add {EDITOR} Москва")
            await wire.send(OWNER, f"/mod_add {MOD}")
            assert "venues" in wire.menus[EDITOR] and "spam" not in wire.menus[EDITOR]
            assert "bans" in wire.menus[MOD] and "venues" not in wire.menus[MOD]
            await wire.send(OWNER, "/mods")
            assert str(MOD) in wire.cards[OWNER].text
            await wire.send(EDITOR, "/start")
            assert "Москва" in wire.cards[EDITOR].text
            await wire.send(EDITOR, "/help")
            assert "/spam" not in wire.cards[EDITOR].text
            await wire.send(OWNER, "/help")
            assert "/spam" in wire.cards[OWNER].text and "/ham" in wire.cards[OWNER].text
            limit = len(wire.requests)
            for uid in (EDITOR, OUTSIDER):
                for command in ("/bans", "/banstats", "/mods", f"/mod_add {uid}", "/spam", "/ham", "/forget"):
                    await wire.send(uid, command)
            for command in ("/editor_add 88 Город", "/editors", "/mod_add 88", "/setup_template",
                            "/spam", "/ham", "/forget"):
                await wire.send(MOD, command)
            await wire.send(OUTSIDER, "/start")
            await wire.send(OUTSIDER, "/help")
            await wire.send(OWNER, "/mods", group=GROUP)
            await wire.send(MOD, "/bans", group=GROUP - 1)
            await wire.send(OWNER, "/mod_add 88", forward_origin={
                "type": "hidden_user", "sender_user_name": "Guest", "date": 1700000000,
            })
            await wire.send(88, "/bans")
            await wire.send(88, "/start")
            await wire.send(EDITOR, NORMAL, group=GROUP)
            await wire.send(OUTSIDER, SPAM, group=GROUP - 1)
            assert len(wire.requests) == limit
            for uid in (91, 92):
                await wire.send(uid, SPAM, group=GROUP)
            assert wire.banned == {91, 92}
            await wire.send(MOD, "/bans")
            assert "1 из 2" in wire.cards[MOD].text
            await wire.click(MOD, wire.button(MOD, "Оставить бан"))
            assert wire.banned == {91, 92}
            await wire.send(MOD, "/bans")
            await wire.click(MOD, wire.button(MOD, "Разбанить"))
            wire.old_confirm = wire.button(MOD, "Подтвердить разбан")
        elif mode == "disabled":
            assert {"chat_member", "edited_message"}.isdisjoint(allowed_updates)
            limit = len(wire.requests)
            await wire.send(MOD, "/bans")
            await wire.send(91, SPAM, group=GROUP)
            assert len(wire.requests) == limit
            await wire.send(EDITOR, "/start")
            assert "Москва" in wire.cards[EDITOR].text
        elif mode == "other_group":
            limit = len(wire.requests)
            await wire.send(MOD, "/bans")
            assert len(wire.requests) == limit
            await wire.send(OWNER, "/bans")
            assert "Нет автобанов" in wire.cards[OWNER].text
        else:
            assert "edited_message" in allowed_updates
            await wire.click(MOD, wire.old_confirm)
            assert wire.banned == {91, 92}
            await wire.send(MOD, "/bans")
            card = wire.cards[MOD].text
            assert "1 из 1" in card and "МСК" in card and SPAM not in card
            target, = [uid for uid in wire.banned if f"ID: {uid}" in card]
            await wire.click(MOD, wire.button(MOD, "Разбанить"))
            confirm = wire.button(MOD, "Подтвердить разбан")
            await wire.send(OWNER, f"/mod_remove {MOD}")
            assert MOD not in wire.menus
            limit = len(wire.requests)
            await wire.click(MOD, confirm)
            await wire.send(MOD, "/banstats")
            assert len(wire.requests) == limit
            assert wire.banned == {91, 92}
            await wire.send(OWNER, "/bans")
            await wire.click(OWNER, wire.button(OWNER, "Разбанить"))
            await wire.click(OWNER, wire.button(OWNER, "Подтвердить разбан"))
            assert wire.banned == {91, 92} - {target}
            await wire.send(OWNER, "/banstats")
            stats = wire.cards[OWNER].text
            for label in ("Всего автобанов: 2", "Оставлены: 1", "Разбанены: 1", "На проверке: 0"):
                assert label in stats
            await wire.send(OWNER, "/bans")
            assert "Нет автобанов" in wire.cards[OWNER].text

    monkeypatch.setattr(Dispatcher, "start_polling", poll)
    for mode in ("ready", "other_group", "disabled", "bad_assets"):
        settings = Settings(
            _env_file=None, TELEGRAM_BOT_TOKEN="123:test", ALLOWED_TELEGRAM_USER_ID=OWNER,
            ANTISPAM_CHAT_ID={"other_group": GROUP - 1, "disabled": None}.get(mode, GROUP),
        )
        monkeypatch.setattr(main, "Settings", lambda: settings)
        if mode != "ready" or not real_filter:
            monkeypatch.setattr(main, "antispam_runtime", fake_runtime)
            monkeypatch.setattr(main, "SpamChecker", lambda *args: AsyncMock(
                side_effect=lambda text: text == SPAM, alive=lambda: True,
            ))
        await main.run()
    assert SPAM not in caplog.text
    assert SPAM.encode() not in settings.database_path.read_bytes()
    assert all(SPAM not in str(request) for request in wire.requests)
