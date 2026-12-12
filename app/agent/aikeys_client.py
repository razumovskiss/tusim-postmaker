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
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": DESCRIPTION_STYLE},
                {"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
                ]},
            ],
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
            for _ in range(2):
                try:
                    async with session.post(ENDPOINT, json=payload, allow_redirects=False) as response:
                        if response.status != 200:
                            reason = {
                                401: "api_auth", 403: "api_auth", 402: "api_payment",
                                429: "api_quota", 404: "api_model",
                            }.get(response.status, "api_request")
                            logger.warning("API Keys For You returned HTTP %s", response.status)
                            raise AgentUnavailableError(f"API Keys For You HTTP {response.status}", reason=reason)
                        data = await response.json(content_type=None)
                    result = AgentResult.model_validate_json(data["choices"][0]["message"]["content"])
                except (ValidationError, ValueError, TypeError, KeyError, IndexError):
                    continue
                except asyncio.TimeoutError:
                    raise AgentUnavailableError("API Keys For You request timed out", reason="api_timeout") from None
                except aiohttp.ClientError:
                    raise AgentUnavailableError("API Keys For You connection failed", reason="api_network") from None
                if not description_repeats_schedule(
                    result.description, request.event.date, request.event.time, request.event.previous_date,
                ):
                    return result
        raise AgentResponseError("API Keys For You returned invalid structured data twice")
