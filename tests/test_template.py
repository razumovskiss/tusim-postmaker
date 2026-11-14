from datetime import datetime, timezone
from pathlib import Path

import pytest
from aiogram.types import MessageEntity

from app.models import StoredEntity
from app.services.entities import utf16_length
from app.services.template_service import TemplateService


@pytest.mark.asyncio
async def test_template_capture_keeps_footer_and_custom_emoji(database, tmp_path: Path):
    text = (
        "SALUKI В РОСТОВЕ-НА-ДОНУ!\n\n"
        "📅 21 ноября\n🕖 19:00\n📍 Кроп Арена\n🏠 ул. 14-я Линия, 84\n\n"
        "Билеты здесь\n\n🙂 ТУСИМ"
    )
    footer_start = text.index("🙂")
    custom = MessageEntity(
        type="custom_emoji",
        offset=utf16_length(text[:footer_start]),
        length=utf16_length("🙂"),
        custom_emoji_id="custom-1",
    )
    service = TemplateService(database, tmp_path / "template.json")

    template = await service.capture(text, [custom])

    assert template.footer.text == "🙂 ТУСИМ"
    assert template.footer.entities == [
        StoredEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="custom-1")
    ]
    assert template.tickets.link_text == "здесь"
    assert (tmp_path / "template.json").exists()
