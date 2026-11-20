import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from app.agent.deepseek_client import DeepSeekClient
from app.agent.schemas import AgentRequest
from app.models import PendingEvent


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    "   ", "слово " * 29, "слово " * 61, "Начало в 19.00. ", "Начало в 19 : 00. ",
])
async def test_deepseek_retries_invalid_description(monkeypatch, tmp_path, valid_description, invalid):
    path = tmp_path / "poster.jpg"
    path.write_bytes(b"image")
    event = PendingEvent(
        telegram_user_id=1, telegram_message_id=2, photo_file_id="file", local_image_path=str(path),
        date="21 ноября", time="19:00",
    )
    client = DeepSeekClient(SimpleNamespace(
        deepseek_api_key=SecretStr("test"), deepseek_model="test", deepseek_timeout_seconds=5,
    ))
    if invalid.startswith("Начало"):
        invalid += valid_description
    session = MagicMock()
    session.__aenter__.return_value = session
    responses = []
    for description in (invalid, f" \n{valid_description}\t "):
        response = MagicMock()
        response.__aenter__.return_value = response
        response.status = 200
        response.json = AsyncMock(return_value={
            "choices": [{"message": {"content": json.dumps({
                "artist": None, "description": description, "age_restriction": None,
                "extra_info": None, "warnings": [],
            })}}],
        })
        responses.append(response)
    session.post.side_effect = responses
    monkeypatch.setattr("app.agent.deepseek_client.aiohttp.ClientSession", lambda **kwargs: session)

    result = await client.generate_event_post(AgentRequest(event=event, image_path=path))

    assert result.description == valid_description
    assert session.post.call_count == 2
