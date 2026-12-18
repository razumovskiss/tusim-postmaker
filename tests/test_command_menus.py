import asyncio

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import SetMyCommands

from app.bot.commands import CommandMenus, catalog, help_text
from app.db.ban_journal import BanJournal
from test_moderation_startup import EDITOR, GROUP, MOD, OUTSIDER, OWNER, TelegramDouble


@pytest.mark.parametrize("role,group,expected", [
    ("owner", True, {"spam", "ham", "forget", "editor_add", "mod_add", "setup_template", "bans", "venues"}),
    ("editor", True, {"help", "start", "venues", "template", "retry_request"}),
    ("moderator", True, {"help", "bans", "banstats"}),
    ("moderator", False, set()),
    ("owner", False, {"start", "editor_remove", "editors", "template"}),
    ("outsider", True, set()),
])
def test_role_catalog_and_examples(role, group, expected):
    sections = catalog(owner=role == "owner", editor=role == "editor", moderator=role == "moderator", group=group)
    hints = [hint for section in sections.values() for hint in section]
    names = {hint.name for hint in hints}
    assert len(hints) == len(names) <= 100
    assert expected <= names
    if not expected:
        assert not hints
        return
    overview = help_text(sections)
    assert len(overview.encode("utf-16-le")) // 2 < 4096
    for hint in hints:
        assert 0 < len(hint.description) <= 256
        assert "/" + hint.name in overview
        assert hint.description in help_text(sections, "/" + hint.name)
    if role != "owner":
        assert not ({"spam", "ham", "forget", "cancel", "setup_template", "mod_add", "editors"} & names)
    if not group or role == "editor":
        assert not ({"spam", "bans", "banstats", "mod_add"} & names)
    if role == "moderator":
        assert names == expected


@pytest.mark.asyncio
async def test_personal_menu_restart_dual_roles_and_scope_cleanup(database):
    wire = TelegramDouble()
    async with Bot("123:test") as bot:
        bot.session.make_request = wire.request
        journal = BanJournal(database, GROUP)
        await database.set_editor(EDITOR, "Москва")
        for uid in (EDITOR, MOD):
            await journal.set_moderator(bot.id, uid, True)
        menus = CommandMenus(bot, database, OWNER, GROUP)
        dispatcher = Dispatcher()
        dispatcher.include_router(menus.router())
        await dispatcher.emit_startup(bot=bot)
        await asyncio.wait_for(menus.task, timeout=3)
        await dispatcher.emit_shutdown(bot=bot)
        assert set(wire.menus) == {OWNER, EDITOR, MOD}
        assert {"bans", "venues"} <= set(wire.menus[EDITOR])
        assert set(wire.menus[MOD]) == {"help", "bans", "banstats"}
        assert [x for x in wire.menus[OWNER] if x.startswith("sp")] == ["spam"]
        await CommandMenus(bot, database, OWNER, GROUP - 1).reconcile()
        assert MOD not in wire.menus and "bans" not in wire.menus[EDITOR]
        await database.set_editor(EDITOR, None)
        await CommandMenus(bot, database, OWNER, None).reconcile()
        assert set(wire.menus) == {OWNER} and "spam" not in wire.menus[OWNER]


@pytest.mark.asyncio
async def test_private_examples_ignore_unauthorized_queries_and_handle_telegram_errors(database):
    wire = TelegramDouble()
    wire.dispatcher = Dispatcher()
    async with Bot("123:test") as bot:
        wire.bot = bot
        await BanJournal(database, GROUP).set_moderator(bot.id, MOD, True)
        menus = CommandMenus(bot, database, OWNER, GROUP)
        wire.dispatcher.include_router(menus.router())

        async def broken_menu(bot, method, **kwargs):
            if isinstance(method, SetMyCommands):
                raise TimeoutError
            return await wire.request(bot, method, **kwargs)

        bot.session.make_request = broken_menu
        await wire.send(OWNER, "/help spam")
        assert "Пример ответа" in wire.cards[OWNER].text and "15 дней" in wire.cards[OWNER].text
        assert "похожий спам" in wire.cards[OWNER].text and "Фильтр обучен" in wire.cards[OWNER].text
        bot.session.make_request = wire.request
        await wire.send(MOD, "/start")
        assert "/bans" in wire.cards[MOD].text and "/spam" not in wire.cards[MOD].text
        await wire.send(MOD, "/help /spam")
        assert "недоступна" in wire.cards[MOD].text and "15 дней" not in wire.cards[MOD].text
        before = len(wire.requests)
        await wire.send(OWNER, "/help spam", group=GROUP)
        await wire.send(OUTSIDER, "/help")
        await wire.send(OWNER, "/help", via_bot={"id": 810, "first_name": "Bot", "is_bot": True})
        assert len(wire.requests) == before
