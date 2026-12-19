from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import AsyncExitStack, asynccontextmanager

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.token import TokenValidationError
from pydantic import ValidationError

from app.agent.provider import create_agent
from app.agent.spam_review import LunaClient
from app.bot.ban_review import build_ban_review_router
from app.bot.commands import CommandMenus
from app.bot.handlers import build_router
from app.bot.moderation import ModerationCounters, build_moderation_router
from app.bot.spam_training import build_training_router
from app.bot.polling import PollingRetryAfterMiddleware
from app.config import Settings
from app.container import AppServices
from app.db.ban_journal import BanJournal
from app.db.database import Database
from app.db.spam_samples import SampleStore
from app.services.antispam import SpamChecker
from app.services.antispam_runtime import antispam_runtime
from app.services.event_parser import EventParser
from app.services.event_enrichment import EventEnrichmentService
from app.services.generation_queue import GenerationQueue
from app.services.image_service import ImageService
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEventClient
from app.services.spam_learning import LearningFilter
from app.services.spam_review import SpamReview
from app.services.template_service import TemplateService
from app.services.venue_service import VenueService


logger = logging.getLogger(__name__)


def configure_logging(settings: Settings) -> None:
    log_dir = settings.root_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_dir / "app.log", encoding="utf-8"), logging.StreamHandler()],
    )


@asynccontextmanager
async def _classifier():
    async with antispam_runtime() as endpoint, aiohttp.ClientSession(
        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
    ) as session:
        yield SpamChecker(session, endpoint.port, endpoint.password, endpoint.alive)


async def _include_moderation(
    dispatcher: Dispatcher, settings: Settings, stack: AsyncExitStack, database: Database, bot_id: int,
    menus: CommandMenus | None = None,
) -> None:
    store = SampleStore(database, bot_id, settings.antispam_chat_id)
    learning = LearningFilter(store, _classifier)
    ready = await learning.start(stack)
    dispatcher.include_router(build_training_router(
        settings.allowed_telegram_user_id, learning if settings.antispam_chat_id is not None else None,
    ))
    if settings.antispam_chat_id is None:
        return
    journal = BanJournal(database, settings.antispam_chat_id)
    stack.push_async_callback(journal.retry_changes, bot_id)
    counters = ModerationCounters(learning.revision, guard=learning.guard.stats)
    if getattr(settings, "antispam_luna_enabled", False):
        if settings.aikeys_api_key and settings.aikeys_api_key.get_secret_value():
            session = await stack.enter_async_context(aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
                skip_auto_headers={"Accept-Encoding"},
            ))
            client = LunaClient(session, settings.aikeys_api_key)
            learning.guard.review = SpamReview(store, client.classify)
            counters.review = learning.guard.review
            logger.info("Luna spam review enabled")
        else:
            logger.warning("Luna spam review disabled: no API key")
    dispatcher.include_router(build_ban_review_router(
        journal, settings.allowed_telegram_user_id, menus, counters=counters,
    ))
    # Keep receiving edits after a failed first start. The checker refuses
    # sanctions until a fresh process has loaded every active sample.
    dispatcher.include_router(build_moderation_router(
        settings.antispam_chat_id, settings.allowed_telegram_user_id, learning, journal,
        revision=learning.revision, counters=counters,
    ))
    if ready:
        logger.info("Group moderation ready")


async def run() -> None:
    try:
        settings = Settings()
    except ValidationError:
        print("Check TELEGRAM_BOT_TOKEN, ALLOWED_TELEGRAM_USER_ID, optional ANTISPAM_CHAT_ID and model settings in .env.")
        raise SystemExit(2)
    configure_logging(settings)
    database = Database(settings.database_path)
    try:
        bot = Bot(token=settings.telegram_bot_token.get_secret_value(), default=DefaultBotProperties())
    except TokenValidationError:
        print("Check the format of TELEGRAM_BOT_TOKEN in .env.")
        raise SystemExit(2) from None
    try:
        bot.session.middleware(PollingRetryAfterMiddleware())
        await database.connect()
        await database.initialize()
        await database.clear_request_prompts()
        venues = VenueService(database, settings.venues_seed_path)
        await venues.initialize()
        services = AppServices(
            settings=settings,
            database=database,
            venues=venues,
            parser=EventParser(venues, settings.default_time),
            sources=SourceEventClient(),
            enrichment=EventEnrichmentService(venues),
            templates=TemplateService(database, settings.template_path),
            builder=PostBuilder(settings.caption_limit),
            images=ImageService(settings.images_dir),
            queue=GenerationQueue(),
            agent=create_agent(settings),
        )
        dispatcher = Dispatcher(storage=MemoryStorage())
        async with AsyncExitStack() as stack:
            # The editor middleware stops processing non-private messages.
            menus = CommandMenus(bot, database, settings.allowed_telegram_user_id, settings.antispam_chat_id)
            await _include_moderation(dispatcher, settings, stack, database, bot.id, menus)
            dispatcher.include_router(menus.router())
            dispatcher.include_router(build_router(services, menus))
            logger.info("TUSIM bot startup")
            await bot.delete_webhook(drop_pending_updates=False)
            await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        logger.info("TUSIM bot shutdown")
        try:
            await database.close()
        finally:
            await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit(0)
