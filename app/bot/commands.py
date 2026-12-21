"""Telegram suggestions are private UI. Command handlers still authorize every action."""
from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import BotCommand, BotCommandScopeChat, Message

from app.bot.access import command_name, direct_command
from app.db.ban_journal import BanJournal
from app.db.database import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Hint:
    name: str
    description: str
    example: str = ""
    result: str = ""


SPAM = "Платим за отзывы каждый день, за подробностями пиши в личку"
HELP = Hint("help", "Команды и примеры ответов", result="Справка и команды для твоей роли.")
POSTS = (
    Hint("start", "Показать город и начать работу с афишей", result="Твой город: Ростов-на-Дону."),
    Hint("venues", "Площадки и адреса в твоём городе", result="Название площадки — адрес"),
    Hint("template", "Проверить, настроен ли шаблон", result="✅ Шаблон настроен"),
)
RETRY = (
    Hint("retry_request", "Вернуть неотправленную карточку заявки", result="Нет карточки для повторной отправки."),
    Hint("retry_preview", "Найти черновики для повтора генерации или отправки", result="Нет черновиков, ожидающих повтора."),
    Hint("retry_verification", "Продолжить прерванную проверку", result="Нет незавершённых проверок."),
    Hint("retry_delete", "Завершить удаление черновика", result="Нет незавершённых удалений."),
)
TRAINING = (
    Hint("spam", "Научить фильтр распознавать похожий спам. Пример на 15 дней", SPAM,
         "Фильтр обучен. Пример «Спам» сохранён на 15 дней."),
    Hint("ham", "Обучить фильтр на обычном сообщении. Пример на 15 дней",
         "Во сколько сегодня откроют двери перед концертом?", "Фильтр обучен. Пример «Обычное сообщение» сохранён на 15 дней."),
    Hint("forget", "Удалить пример из обучения по его тексту", SPAM, "Пример удалён."),
    Hint("cancel", "Отменить ввод или подтверждение примера", result="Обучение отменено."),
)
REVIEW = (
    Hint("bans", "Открыть очередь автобанов для разбора", result="Нет автобанов на проверке."),
    Hint("banstats", "Автобаны, разбаны и состояние фильтра", result="Всего автобанов: 3\nНа проверке: 1\nОставлены: 1\nРазбанены: 1\nФильтр сейчас: готов"),
)
EDITORS = (
    Hint("editors", "Список редакторов и их городов", result="123456789 — Ростов-на-Дону"),
    Hint("editor_add", "Назначить редактора по ID и городу", "123456789 Ростов-на-Дону", "Редактор 123456789: Ростов-на-Дону."),
    Hint("editor_remove", "Снять доступ редактора по ID", "123456789", "Доступ редактора 123456789 отозван."),
    Hint("setup_template", "Настроить шаблон по пересланному посту", result="Перешли мне пост из канала, который будем использовать как шаблон."),
)
MODS = (
    Hint("mods", "Список модераторов", result="Назначенных модераторов нет."),
    Hint("mod_add", "Назначить модератора по ID", "123456789", "Модератор 123456789 добавлен."),
    Hint("mod_remove", "Снять доступ модератора по ID", "123456789", "Модератор 123456789 удалён."),
)


def catalog(*, owner: bool, editor: bool, moderator: bool, group: bool) -> dict[str, tuple[Hint, ...]]:
    if not (owner or editor or (group and moderator)):
        return {}
    sections = {"Справка": (HELP,)}
    if owner or editor:
        sections["Афиши"] = POSTS
    if owner and group:
        sections["Обучение"] = TRAINING
    if group and (owner or moderator):
        sections["Модерация"] = REVIEW
    if owner:
        sections["Редакторы и шаблон"] = EDITORS
        if group:
            sections["Доступ к модерации"] = MODS
    if owner or editor:
        sections["Восстановление"] = RETRY
    return sections


def example_text(hint: Hint) -> str:
    sample = f"/{hint.name} {hint.example}".rstrip()
    lines = [hint.description, "", "Пример ввода", sample]
    if hint in TRAINING[:3]:
        lines += ["", "Скопируй текст целиком (от 25 символов). Подтверди действие кнопкой. Баны не изменятся."]
    if hint in TRAINING[:2]:
        lines += ["Сообщения с 4 и более иероглифами удаляются в группе без бана и без обучения."]
    if hint.result:
        lines += ["", "Пример ответа", hint.result]
    return "\n".join(lines)


def help_text(sections: dict[str, tuple[Hint, ...]], query: str = "") -> str:
    commands = {h.name: h for hints in sections.values() for h in hints}
    if query:
        hint = commands.get(query.lower().lstrip("/"))
        if hint is None:
            return "Команда недоступна. Список команд — /help."
        return example_text(hint)
    sample = "spam" if "spam" in commands else ("venues" if "venues" in commands else "bans")
    lines = [f"Введи / и первые буквы команды. Пример с ответом — /help {sample}."]
    for title, hints in sections.items():
        lines += ["", title]
        lines.extend(f"/{h.name} — {h.description}" for h in hints)
        if hints is POSTS:
            lines += ["Пришли фото со ссылкой на QTickets, Яндекс Афишу, Афишу.ру или Ticketscloud. "
                      "В Ростове можно писать «кск» для КСК «Экспресс» и «кроп» для Кроп Арены. "
                      "«Прошлый этап» вернёт к предыдущему вопросу без ответа на текущий. "
                      "На карточке можно добавить перенос и промокод. Если время неизвестно, поставлю 19:00. "
                      "«Новый текст» меняет описание, «Редактировать» — всю подпись. "
                      "«Проверено» оставит чистовой пост и уберёт переписку по нему."]
        elif hints is TRAINING:
            lines += [f"Пример ввода\n/spam {SPAM}", f"После подтверждения\n{TRAINING[0].result}"]
    return "\n".join(lines)


class CommandMenus:
    def __init__(self, bot: Bot, database: Database, owner: int, group: int | None):
        self.bot = bot
        self.database = database
        self.owner = owner
        self.journal = BanJournal(database, group) if group is not None else None
        self.prefix = f"command-menu:{bot.id}:"
        self.lock = asyncio.Lock()
        self.task: asyncio.Task | None = None

    async def sections(self, uid: int) -> dict[str, tuple[Hint, ...]]:
        return catalog(
            owner=uid == self.owner,
            editor=await self.database.editor_city(uid) is not None,
            moderator=self.journal is not None and await self.journal.grant(self.bot.id, uid) is not None,
            group=self.journal is not None,
        )

    async def sync(self, uid: int) -> None:
        # Serialize mutations and read current permissions inside the lock. A stale
        # menu is never used for authorization, even while Telegram is unavailable.
        if not 0 < uid < 2**52 or uid == self.bot.id:
            return
        async with self.lock:
            try:
                scope = BotCommandScopeChat(chat_id=uid)
                sections = await self.sections(uid)
                db = self.database.connection
                key = self.prefix + str(uid)
                if sections:
                    # Remember the scope before the API call in case its reply is lost.
                    await db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES (?, '1')", (key,))
                    await db.commit()
                    commands = [BotCommand(command=h.name, description=h.description)
                                for hints in sections.values() for h in hints]
                    await self.bot.set_my_commands(commands, scope=scope, request_timeout=4)
                else:
                    if not await db.execute_fetchall("SELECT 1 FROM settings WHERE key=?", (key,)):
                        return
                    if await self.bot.delete_my_commands(scope=scope, request_timeout=4):
                        await db.execute("DELETE FROM settings WHERE key=?", (key,))
                        await db.commit()
            except (TelegramAPIError, OSError, aiosqlite.Error):
                logger.warning("Private command menu unavailable. Retry on start or help.")

    async def reconcile(self) -> None:
        try:
            ids = {uid for uid, _ in await self.database.list_editors()}
            if self.journal:
                ids.update(await self.journal.moderators(self.bot.id))
            rows = await self.database.connection.execute_fetchall(
                "SELECT key FROM settings WHERE key LIKE ?", (self.prefix + "%",),
            )
            ids.update(int(row[0][len(self.prefix):]) for row in rows if row[0][len(self.prefix):].isdigit())
            await self.sync(self.owner)
            for uid in sorted(ids - {self.owner}):
                await self.sync(uid)
        except aiosqlite.Error:
            logger.warning("Could not load private command menus.")

    def router(self) -> Router:
        router = Router(name="private_commands")

        @router.startup()
        async def start_menus() -> None:
            self.task = asyncio.create_task(self.reconcile())

        @router.shutdown()
        async def stop_menus() -> None:
            if self.task:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task

        @router.message(F.chat.type == "private", F.text, direct_command, Command("start", "help"))
        async def show(message: Message) -> None:
            uid = message.from_user.id
            sections = await self.sections(uid)
            if not sections:
                return
            await self.sync(uid)
            if command_name(message) == "/start" and POSTS in sections.values():
                raise SkipHandler
            args = message.text.split(maxsplit=1)
            query = args[1].strip() if len(args) == 2 and command_name(message) == "/help" else ""
            await message.answer(help_text(sections, query))

        return router
