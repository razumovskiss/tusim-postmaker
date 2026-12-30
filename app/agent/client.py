from __future__ import annotations

from abc import ABC, abstractmethod

from app.agent.schemas import DESCRIPTION_WORD_RANGE, AgentRequest, AgentResult


class AgentUnavailableError(RuntimeError):
    def __init__(self, message: str, *, reason: str = "unavailable") -> None:
        super().__init__(message)
        self.reason = reason


class AgentResponseError(RuntimeError):
    def __init__(self, message: str, *, reason: str = "format") -> None:
        super().__init__(message)
        self.reason = reason


def agent_error_message(error: AgentUnavailableError | AgentResponseError) -> str:
    """Only fixed, safe messages reach Telegram; never raw subprocess output."""
    if isinstance(error, AgentResponseError):
        return {
            "word_count": f"❌ Не удалось получить описание нужной длины ({DESCRIPTION_WORD_RANGE} слов).",
            "schedule": "❌ Модель повторила в описании дату или время события.",
            "description": "❌ Описание не прошло проверку текста.",
        }.get(error.reason, "❌ Не удалось разобрать ответ модели. Попробуй повторить запрос.")
    messages = {
        "api_auth": "❌ API Keys For You не авторизован. Проверь AIKEYS_API_KEY в .env.",
        "api_payment": "❌ API Keys For You требует оплаты. Проверь баланс и доступ к модели.",
        "api_quota": "❌ API Keys For You ограничил запросы. Проверь лимиты.",
        "api_model": "❌ Модель недоступна в API Keys For You. Проверь AIKEYS_MODEL в .env.",
        "api_timeout": "❌ API Keys For You не успел ответить. Повтори запрос.",
        "api_network": "❌ Не удалось соединиться с API Keys For You. Проверь подключение.",
        "api_request": "❌ API Keys For You отклонил запрос. Код ошибки записан в журнале.",
        "schema": "❌ Codex отклонил формат запроса. Это ошибка интеграции в приложении; повторный вход не поможет.",
        "auth": "❌ Codex требует входа. Открой терминал и выполни codex login через ChatGPT.",
        "timeout": "❌ Codex не успел ответить за отведённое время. Повтори запрос или увеличь CODEX_TIMEOUT_SECONDS.",
        "network": "❌ Не удалось соединиться с Codex. Проверь подключение к интернету и повтори запрос.",
        "quota": "❌ Достигнут лимит запросов Codex. Проверь доступные лимиты аккаунта.",
        "model": "❌ Указанная модель недоступна. Проверь CODEX_MODEL в .env.",
        "executable": "❌ Не удалось запустить Codex. Проверь его установку и доступность в PATH.",
        "image": "❌ Локальная афиша недоступна. Отправь изображение ещё раз.",
    }
    return messages.get(error.reason, "❌ Codex завершился с ошибкой. Причина записана в журнале приложения.")


class AgentClient(ABC):
    @abstractmethod
    async def generate_event_post(self, request: AgentRequest) -> AgentResult:
        """Return structured enrichment; never a ready Telegram post."""

    @abstractmethod
    async def regenerate_description(self, request: AgentRequest) -> AgentResult:
        """Return only another structured description for the same event."""
