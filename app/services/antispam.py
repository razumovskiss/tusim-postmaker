from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import Callable

import aiohttp

from app.services.spam_signals import corroborates_spam


logger = logging.getLogger(__name__)
MAX_REPLY_BYTES = 64 * 1024
MAX_CONCURRENT_CHECKS = 8
CLASSIFIER_SCORE = re.compile(r"probability of spam: ((?:[0-9]|[1-9][0-9]|100)\.[0-9]{2})%")
SIMILARITY_SCORE = re.compile(r"(0\.[0-9]{2})/0\.50")


def strong_score(classifier: dict, similarity: dict) -> bool:
    """Read the pinned Go release's rounded scores only for sub-threshold matches."""
    if similarity.get("spam") is not False:
        return False
    probability = classifier.get("details")
    distance = similarity.get("details")
    if not isinstance(probability, str) or not isinstance(distance, str):
        return False
    score = CLASSIFIER_SCORE.fullmatch(probability)
    agreement = SIMILARITY_SCORE.fullmatch(distance)
    return bool(score and agreement and 99.90 <= float(score[1]) <= 100
                and 0.15 <= float(agreement[1]) <= 0.50)


def auth_headers(password: str) -> dict[str, str]:
    credentials = base64.b64encode(f"tg-spam:{password}".encode("ascii")).decode("ascii")
    return {"Authorization": f"Basic {credentials}"}


def is_actionable(result: object, text: str = "") -> bool:
    """Only act on corroborated content checks from the pinned TG-Spam API."""
    if not isinstance(result, dict) or result.get("spam") is not True:
        return False
    checks = result.get("checks")
    if not isinstance(checks, list):
        return False
    by_name = {}
    for check in checks:
        if (not isinstance(check, dict) or not isinstance(check.get("name"), str)
                or not isinstance(check.get("spam"), bool)):
            return False
        if check["name"] in by_name:
            return False
        by_name[check["name"]] = check
    classifier = by_name.get("classifier", {})
    similarity = by_name.get("similarity", {})
    return classifier.get("spam") is True and corroborates_spam(
        text, similar=similarity.get("spam") is True, score_match=strong_score(classifier, similarity),
    )


class SpamChecker:
    def __init__(self, session: aiohttp.ClientSession, port: int, password: str, alive: Callable[[], bool]):
        self.session = session
        self.url = f"http://127.0.0.1:{port}"
        self.headers = auth_headers(password)
        self.alive = alive
        self.capacity = asyncio.Semaphore(MAX_CONCURRENT_CHECKS)
        self.reported_exit = False

    def _available(self) -> bool:
        if self.session.closed:
            return False
        if self.alive():
            return True
        if not self.reported_exit:
            logger.error("Local TG-Spam process stopped. Group moderation paused until automatic restart.")
            self.reported_exit = True
        return False

    async def __call__(self, text: str) -> bool:
        # Drop overflow immediately instead of queuing unbounded chat messages.
        if self.capacity.locked() or not self._available():
            return False
        async with self.capacity:
            return await self._check(text)

    async def learn(self, label: str, text: str) -> None:
        """Train a fresh process. Never retry a lost receipt in place."""
        if label not in ("spam", "ham") or not self._available():
            raise RuntimeError("Training unavailable")
        data = await self._post("/update/" + label, {"msg": text})
        if not (isinstance(data, dict) and data.get("updated") is True
                and data.get("msg") == text and self._available()):
            raise RuntimeError("Training unconfirmed")

    async def _check(self, text: str) -> bool:
        verdict = await self._post("/check", {"msg": text, "check_only": True})
        return self._available() and is_actionable(verdict, text)

    async def _post(self, path: str, payload: dict) -> object:
        try:
            async with self.session.post(
                self.url + path, headers=self.headers, json=payload,
                allow_redirects=False, timeout=aiohttp.ClientTimeout(total=3),
            ) as response:
                if response.status != 200 or response.content_type != "application/json":
                    return None
                body = bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(body) + len(chunk) > MAX_REPLY_BYTES:
                        return None
                    body.extend(chunk)
            return json.loads(body)
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            return None
