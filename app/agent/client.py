from __future__ import annotations

from abc import ABC, abstractmethod

from app.agent.schemas import AgentRequest, AgentResult


class AgentUnavailableError(RuntimeError):
    def __init__(self, message: str, *, reason: str = "unavailable") -> None:
        super().__init__(message)
        self.reason = reason


class AgentResponseError(RuntimeError):
    pass


def agent_error_message(error: AgentUnavailableError | AgentResponseError) -> str:
    """Only fixed, safe messages reach Telegram; never raw subprocess output."""
    if isinstance(error, AgentResponseError):
        return "❌ Агент дважды вернул ответ неверного формата. Попробуй повторить запрос."
    messages = {
        "api_auth": "❌ API DeepSeek не авторизован. Проверь DEEPSEEK_API_KEY в .env.",
        "api_quota": "❌ API DeepSeek ограничил запросы. Проверь баланс и лимиты.",
        "api_model": "❌ Модель DeepSeek недоступна. Проверь DEEPSEEK_MODEL в .env.",
        "api_timeout": "❌ DeepSeek не успел ответить. Повтори запрос.",
        "api_network": "❌ Не удалось соединиться с API DeepSeek. Проверь подключение.",
        "api_request": "❌ API DeepSeek отклонил запрос. Код ошибки записан в журнале.",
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
