from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import AsyncExitStack

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage
from pydantic import ValidationError

from app.agent.deepseek_client import DeepSeekClient
from app.bot.handlers import build_router
from app.bot.moderation import build_moderation_router
from app.bot.polling import PollingRetryAfterMiddleware
from app.config import Settings
from app.container import AppServices
from app.db.database import Database
from app.services.antispam import SpamChecker
from app.services.antispam_runtime import antispam_runtime
from app.services.event_parser import EventParser
from app.services.event_enrichment import EventEnrichmentService
from app.services.generation_queue import GenerationQueue
from app.services.image_service import ImageService
from app.services.post_builder import PostBuilder
from app.services.source_events import SourceEventClient
from app.services.template_service import TemplateService
from app.services.venue_service import VenueService


def configure_logging(settings: Settings) -> None:
    log_dir = settings.root_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_dir / "app.log", encoding="utf-8"), logging.StreamHandler()],
    )


async def run() -> None:
    try:
        settings = Settings()
    except ValidationError:
        print("Check TELEGRAM_BOT_TOKEN, ALLOWED_TELEGRAM_USER_ID and optional ANTISPAM_CHAT_ID in .env.")
        raise SystemExit(2)
    configure_logging(settings)
    logger = logging.getLogger(__name__)
    database = Database(settings.database_path)
    await database.connect()
    await database.initialize()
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
        agent=DeepSeekClient(settings),
    )
    bot = Bot(token=settings.telegram_bot_token.get_secret_value(), default=DefaultBotProperties())
    bot.session.middleware(PollingRetryAfterMiddleware())
    dispatcher = Dispatcher(storage=MemoryStorage())
    try:
        async with AsyncExitStack() as stack:
            if settings.antispam_chat_id is not None:
                try:
                    endpoint = await stack.enter_async_context(antispam_runtime())
                except (OSError, ValueError, RuntimeError):
                    logger.error("Group moderation unavailable. Check the local TG-Spam installation.")
                else:
                    session = await stack.enter_async_context(aiohttp.ClientSession(
                        trust_env=False, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False,
                    ))
                    checker = SpamChecker(session, endpoint.port, endpoint.password, endpoint.alive)
                    dispatcher.include_router(build_moderation_router(
                        settings.antispam_chat_id, settings.allowed_telegram_user_id, checker,
                    ))
                    logger.info("Group moderation ready")
            dispatcher.include_router(build_router(services))
            logger.info("TUSIM bot startup")
            await bot.delete_webhook(drop_pending_updates=False)
            await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        logger.info("TUSIM bot shutdown")
        await bot.session.close()
        await database.close()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit(0)
