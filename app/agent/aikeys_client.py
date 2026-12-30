from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes

import aiohttp
from pydantic import ValidationError

from app.agent.client import AgentClient, AgentResponseError, AgentUnavailableError
from app.agent.prompts import DESCRIPTION_STYLE, build_user_prompt, description_repeats_schedule
from app.agent.schemas import AgentRequest, AgentResult
from app.config import Settings


ENDPOINT = "https://api.aikeysforyou.com/v1/chat/completions"
logger = logging.getLogger(__name__)


def _validation_failure(error: ValidationError) -> tuple[str, int | None]:
    # Never forward the rejected copy, arbitrary field names or provider errors.
    for issue in error.errors(include_input=False, include_url=False):
        if issue["loc"] == ("description",):
            if issue["type"] == "description_word_count":
                return "word_count", issue["ctx"]["count"]
            if issue["type"] in {"value_error", "string_too_long", "string_too_short"}:
                return "description", None
    return "format", None


def _retry_hint(reason: str, words: int | None) -> str:
    if reason == "word_count":
        return f"Счётчик слов в поле description показал {words}. Перепиши текст и пересчитай слова."
    if reason == "schedule":
        return "Убери из описания дату и время, включая прежнюю дату и запись словами."
    if reason == "description":
        return "Перепиши описание по-русски, без ссылок и промокодов."
    return "Верни только JSON со всеми пятью полями схемы, без Markdown и пояснений."


class AiKeysClient(AgentClient):
    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.aikeys_api_key
        self.model = settings.aikeys_model
        self.timeout = aiohttp.ClientTimeout(total=settings.aikeys_timeout_seconds)

    async def generate_event_post(self, request: AgentRequest) -> AgentResult:
        return await self._generate(request, regenerate=False)

    async def regenerate_description(self, request: AgentRequest) -> AgentResult:
        return await self._generate(request, regenerate=True)

    async def _generate(self, request: AgentRequest, *, regenerate: bool) -> AgentResult:
        if not self.api_key or not self.api_key.get_secret_value():
            raise AgentUnavailableError("API Keys For You key is missing", reason="api_auth")
        try:
            image = await asyncio.to_thread(request.image_path.read_bytes)
        except OSError:
            raise AgentUnavailableError("Poster is unavailable", reason="image") from None
        mime = mimetypes.guess_type(request.image_path.name)[0] or "image/jpeg"
        encoded = base64.b64encode(image).decode("ascii")
        prompt = build_user_prompt(
            request.model_copy(update={"allow_external_research": False}), regenerate=regenerate
        )
        prompt += "\nJSON Schema: " + json.dumps(AgentResult.model_json_schema(), ensure_ascii=False)
        poster = {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}
        payload = {
            "model": self.model,
            "response_format": {"type": "json_object"},
        }
        if self.model.startswith("gpt-"):
            payload["max_completion_tokens"] = 1024
        else:
            payload["max_tokens"] = 1024
            if self.model.startswith("deepseek-"):
                payload["thinking"] = {"type": "disabled"}
        headers = {"Authorization": f"Bearer {self.api_key.get_secret_value()}"}
        async with aiohttp.ClientSession(timeout=self.timeout, headers=headers) as session:
            for attempt in (1, 2):
                messages = [
                    {"role": "system", "content": DESCRIPTION_STYLE},
                    {"role": "user", "content": [{"type": "text", "text": prompt}, poster]},
                ]
                words = None
                try:
                    async with session.post(
                        ENDPOINT, json={**payload, "messages": messages}, allow_redirects=False,
                    ) as response:
                        if response.status != 200:
                            reason = {
                                401: "api_auth", 403: "api_auth", 402: "api_payment",
                                429: "api_quota", 404: "api_model",
                            }.get(response.status, "api_request")
                            logger.warning("API Keys For You returned HTTP %s", response.status)
                            raise AgentUnavailableError(f"API Keys For You HTTP {response.status}", reason=reason)
                        data = await response.json(content_type=None)
                    result = AgentResult.model_validate_json(data["choices"][0]["message"]["content"])
                except ValidationError as error:
                    reason, words = _validation_failure(error)
                except (ValueError, TypeError, KeyError, IndexError):
                    reason = "format"
                except asyncio.TimeoutError:
                    raise AgentUnavailableError("API Keys For You request timed out", reason="api_timeout") from None
                except aiohttp.ClientError:
                    raise AgentUnavailableError("API Keys For You connection failed", reason="api_network") from None
                else:
                    if not description_repeats_schedule(
                        result.description, request.event.date, request.event.time, request.event.previous_date,
                    ):
                        return result
                    reason = "schedule"
                logger.warning("Rejected event copy: attempt=%s reason=%s words=%s", attempt, reason, words)
                if attempt == 1:
                    prompt += "\nПредыдущий ответ отклонён. " + _retry_hint(reason, words)
        raise AgentResponseError("Event copy failed validation twice", reason=reason)
