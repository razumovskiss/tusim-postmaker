import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from app.agent.aikeys_client import AiKeysClient
from app.agent.prompts import description_repeats_schedule
from app.agent.schemas import AgentRequest
from app.models import PendingEvent


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    "   ", "слово " * 29, "слово " * 61, "Начало в 19.00. ", "Начало в 19 : 00. ",
    "Начало в семь вечера. ", "Начало двадцать первого ноября. ",
    "Начало третьего мая. ", "Начало по промокоду «ПРИМЕР». ",
])
@pytest.mark.parametrize("model", ["gpt-6-luna", "deepseek-v4.1-flash-1017"])
async def test_aikeys_retries_invalid_description(monkeypatch, tmp_path, valid_description, invalid, model):
    path = tmp_path / "poster.jpg"
    path.write_bytes(b"image")
    event = PendingEvent(
        telegram_user_id=1, telegram_message_id=2, photo_file_id="file", local_image_path=str(path),
        date="21 ноября", previous_date="3 мая", time="19:00",
    )
    client = AiKeysClient(SimpleNamespace(
        aikeys_api_key=SecretStr("test"), aikeys_model=model, aikeys_timeout_seconds=5,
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
    monkeypatch.setattr("app.agent.aikeys_client.aiohttp.ClientSession", lambda **kwargs: session)

    result = await client.generate_event_post(AgentRequest(event=event, image_path=path))

    assert result.description == valid_description
    assert session.post.call_count == 2
    payload = session.post.call_args.kwargs["json"]
    assert payload["model"] == model
    assert payload["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    if model == "gpt-6-luna":
        assert payload["max_completion_tokens"] == 1024
        assert "thinking" not in payload and "max_tokens" not in payload
    else:
        assert payload["max_tokens"] == 1024
        assert payload["thinking"] == {"type": "disabled"}


@pytest.mark.parametrize(("text", "date", "time", "expected"), [
    ("Концерт первого декабря в семь вечера", "1 декабря", "19:00", True),
    ("Концерт двадцать четвёртого декабря", "24.12", None, True),
    ("Первое декабря", "01/12", None, True),
    ("Сбор в девятнадцать тридцать", None, "19:30", True),
    ("Сбор в полвосьмого вечера", None, "19:30", True),
    ("Финал без четверти восемь", None, "19:45", True),
    ("Сбор в семь тридцать вечера", None, "07:30", False),
    ("Сбор в семь часов утра", None, "19:00", False),
    ("Сбор в семь вечера", None, "07:00", False),
    ("Программа длится семь минут", None, "07:00", False),
    ("Музыканты разделили программу в три акта", None, "03:00", False),
    ("Два часа живой музыки", None, "02:00", False),
    ("Программу уложили в два часа живой музыки", None, "02:00", False),
    ("В три часа начнётся концерт", None, "03:00", True),
    ("Зрители соберутся к восьми вечера", None, "20:00", True),
    ("В час ночи прозвучат новые песни", None, "01:00", True),
    ("Зрители встретятся в семь часов тридцать минут вечера", None, "19:30", True),
    ("Собираемся в пять часов вечера на концерт", None, "17:00", True),
    ("Зрители встретятся в семь часов тридцать минут утра", None, "19:30", False),
    ("В семь часов двадцать одну минуту вечера начнётся концерт", None, "19:21", True),
    ("В программе семь часов тридцать минут живой музыки", None, "19:30", False),
    ("В полдвенадцатого ночи начнётся выступление", None, "23:30", True),
    ("Музыканты начнут в полпятого утра", None, "04:30", True),
    ("В пол-двенадцатого ночи начнётся выступление", None, "23:30", True),
    ("Музыканты начнут в полпятого вечера", None, "04:30", False),
    ("Концерт начнётся в 19:00", None, "19:00 мск", True),
    ("Начинаем в семь вечера", None, "19:00 мск", True),
    ("Концерт начнётся в 20:00", None, "19:00 мск", False),
])
def test_schedule_repetition_in_russian_words(text, date, time, expected):
    assert description_repeats_schedule(text, date, time) is expected
