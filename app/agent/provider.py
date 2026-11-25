from app.agent.client import AgentClient
from app.agent.codex_client import CodexExecClient
from app.agent.deepseek_client import DeepSeekClient
from app.config import Settings


def create_agent(settings: Settings) -> AgentClient:
    if settings.agent_provider == "codex":
        return CodexExecClient(
            project_dir=settings.root_dir,
            runtime_dir=settings.runtime_dir,
            model=settings.codex_model,
            timeout_seconds=settings.codex_timeout_seconds,
            reasoning_effort=settings.codex_reasoning_effort,
            verbosity=settings.codex_verbosity,
        )
    return DeepSeekClient(settings)
