from datetime import datetime, timezone
from pathlib import Path

import pytest
from aiogram.types import MessageEntity

from app.models import StoredEntity
from app.services.entities import utf16_length
from app.services.template_service import TemplateCaptureError, TemplateService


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


@pytest.mark.asyncio
async def test_template_capture_rejects_an_impossible_caption_without_replacing_saved_template(database, tmp_path):
    path = tmp_path / "template.json"
    service = TemplateService(database, path)
    prefix = "КОНЦЕРТ!\n\nБилеты здесь\n\n"
    template = await service.capture(prefix + "🎸 Нижний блок", [])
    # The input fits the Telegram caption limit by itself; the footer leaves no room for required facts and copy.
    with pytest.raises(TemplateCaptureError, match="1024"):
        await service.capture(prefix + "🎸" * 490, [])
    assert await database.get_template() == template
    assert type(template).model_validate_json(path.read_text(encoding="utf-8")) == template
