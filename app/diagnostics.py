r"""Opt-in real Codex smoke test. No Telegram sends or persistent test drafts.

Run: .venv\Scripts\python.exe -m app.diagnostics --live
Uses the configured model/account and the exact production AgentClient.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import struct
import tempfile
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path

from app.agent.client import AgentResponseError, AgentUnavailableError
from app.agent.codex_client import CodexExecClient
from app.agent.schemas import AgentRequest, AgentResult
from app.config import Settings
from app.models import EventDraft, PendingEvent, TemplateData
from app.services.entities import utf16_length
from app.services.post_builder import CaptionTooLongError, PostBuilder


def _test_image() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\x00" + b"\xff\x00\x00" * 64) * 64)) + chunk(b"IEND", b""))


async def check() -> None:
    settings = Settings()
    print("Codex executable:", shutil.which("codex"), flush=True)
    print("Model:", settings.codex_model or "configured Codex default", flush=True)
    schema = AgentResult.model_json_schema()
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    print("Strict schema: OK", flush=True)
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="diagnostic-", dir=settings.runtime_dir) as folder:
        image = Path(folder) / "synthetic.png"
        image.write_bytes(_test_image())
        event = PendingEvent(
            telegram_user_id=1, telegram_message_id=1, photo_file_id="diagnostic-only",
            local_image_path=str(image), artist="Тестовое трио", date="21 ноября", time="19:00",
            venue_name="Кроп Арена", venue_address="ул. 14-я Линия, 84", event_url="https://example.com/test",
            source_caption=("Это непубликуемый тест интеграции. Ссылка example.com — заглушка, не открывай её. "
                "Вся информация уже дана: трио играет акустическую программу, гитару, бас и ударные. "
                "Будет камерный концерт с живыми инструментами и спокойной атмосферой. "
                "Не ищи ничего в интернете и не читай локальные файлы. "
                "В extra_info укажи цвет приложенного тестового изображения; это проверка image input."),
        )
        request = AgentRequest(event=event, image_path=image)
        client = CodexExecClient(project_dir=settings.root_dir, runtime_dir=Path(folder),
                                 model=settings.codex_model, timeout_seconds=settings.codex_timeout_seconds,
                                 reasoning_effort=settings.codex_reasoning_effort,
                                 verbosity=settings.codex_verbosity)
        result = await client.generate_event_post(request)
        assert result.extra_info and any(word in result.extra_info.casefold() for word in ("красн", "red")), "Image input was not confirmed"
        print("Live Codex: valid JSON; image recognized; description chars:", len(result.description), flush=True)
        template = (TemplateData.model_validate_json(settings.template_path.read_text(encoding="utf-8"))
                    if settings.template_path.exists() else TemplateData(captured_at=datetime.now(timezone.utc)))
        now = datetime.now(timezone.utc)
        draft = EventDraft(id="diagnostic-only", telegram_user_id=1, artist=event.artist,
            date=event.date, time=event.time, venue_name=event.venue_name, venue_address=event.venue_address,
            event_url=event.event_url, description=result.description, image_file_id="diagnostic-only",
            local_image_path=str(image), created_at=now, updated_at=now)
        builder = PostBuilder(settings.caption_limit)
        try:
            post = builder.build(draft, template)
        except CaptionTooLongError:
            request = request.model_copy(update={"shorten": True, "previous_description": result.description})
            shorter = await client.regenerate_description(request)
            post = builder.build(draft.model_copy(update={"description": shorter.description}), template)
        for entity in post.entities:
            assert 0 <= entity.offset < entity.offset + entity.length <= utf16_length(post.text)
        print("Caption/template: OK; UTF-16 units:", utf16_length(post.text), flush=True)
        print("LIVE_SMOKE_OK elapsed_seconds=", round(time.monotonic() - started, 1), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Make a real request using Codex account limits")
    parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(check())
    except (AgentUnavailableError, AgentResponseError) as error:
        print(json.dumps({"live_smoke": "failed", "category": getattr(error, "reason", "response")}), flush=True)
        raise SystemExit(1) from None
