import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from app.agent.aikeys_client import AiKeysClient
from app.agent.client import AgentResponseError, agent_error_message
from app.agent.prompts import description_repeats_schedule
from app.agent.schemas import AgentRequest
from app.models import PendingEvent


@pytest.fixture
def api_call(monkeypatch, tmp_path):
    path = tmp_path / "poster.jpg"
    path.write_bytes(b"image")
    event = PendingEvent(
        telegram_user_id=1, telegram_message_id=2, photo_file_id="file", local_image_path=str(path),
        date="26 сентября", time="21:00",
    )
    client = AiKeysClient(SimpleNamespace(
        aikeys_api_key=SecretStr("test"), aikeys_model="gpt-6-luna", aikeys_timeout_seconds=5,
    ))
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr("app.agent.aikeys_client.aiohttp.ClientSession", lambda **kwargs: session)
    return client, AgentRequest(event=event, image_path=path), session


def _reply(description):
    response = MagicMock()
    response.__aenter__.return_value = response
    response.status = 200
    content = json.dumps({
        "artist": None, "description": description, "age_restriction": None,
        "extra_info": None, "warnings": [],
    }, ensure_ascii=False)
    response.json = AsyncMock(return_value={"choices": [{"message": {"content": content}}]})
    return response


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "shorten", "target"), [
    (19, False, "30–35"), (18, True, "23–25"), (51, False, "30–35"),
])
async def test_word_count_feedback_repairs_sparse_event(api_call, caplog, count, shorten, target):
    client, request, session = api_call
    request.shorten = shorten
    valid = "музыка " * (24 if shorten else 32)
    prompts = []

    def model(*args, json, **kwargs):
        prompt = json["messages"][1]["content"][0]["text"]
        prompts.append(prompt)
        if f"показал {count}" in prompt and target in prompt:
            return _reply(valid)
        return _reply("секретный-текст " * count)

    session.post.side_effect = model
    generate = client.regenerate_description if shorten else client.generate_event_post
    assert (await generate(request)).description == valid.strip()
    assert len(prompts) == 2 and target in prompts[0] and prompts[0] != prompts[1]
    assert ("20–25" if shorten else "20–50") in prompts[0]
    assert "секретный" not in prompts[1] + caplog.text
    assert f"words={count}" in caplog.text


@pytest.mark.asyncio
async def test_two_short_replies_stay_rejected_without_leaking_copy(api_call, caplog):
    client, request, session = api_call
    session.post.side_effect = [_reply("скрыто " * n) for n in (18, 19)]
    with pytest.raises(AgentResponseError) as error:
        await client.generate_event_post(request)
    message = agent_error_message(error.value)
    assert session.post.call_count == 2
    assert "20–50" in message and "формата" not in message
    assert "скрыто" not in message + caplog.text + str(error.value)
    assert "words=18" in caplog.text and "words=19" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [20, 22, 29, 50])
async def test_valid_word_boundaries_do_not_retry(api_call, count):
    client, request, session = api_call
    session.post.return_value = _reply("музыка " * count)
    await client.generate_event_post(request)
    assert session.post.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("problem", "hint"), [
    ("format", "всеми пятью полями"),
    ("schedule", "Убери из описания дату и время"),
    ("description", "без ссылок и промокодов"),
])
async def test_retry_uses_only_safe_validation_feedback(api_call, caplog, valid_description, problem, hint):
    client, request, session = api_call
    prefix = "Начало в 21:00" if problem == "schedule" else "https://private.example/"
    bad = _reply(f"{prefix} скрыто {valid_description}")
    if problem == "format":
        bad.json.return_value = {"choices": [{"message": {"content": "скрыто"}}]}
    session.post.side_effect = [bad, _reply(valid_description)]
    assert (await client.generate_event_post(request)).description == valid_description
    prompt = session.post.call_args.kwargs["json"]["messages"][1]["content"][0]["text"]
    assert hint in prompt and f"reason={problem}" in caplog.text
    assert "скрыто" not in prompt + caplog.text
    assert "private.example" not in prompt + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [
    "   ", "слово " * 19, "слово " * 51, "Начало в 19.00. ", "Начало в 19 : 00. ",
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
    session.post.side_effect = [_reply(invalid), _reply(f" \n{valid_description}\t ")]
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
