from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

from pydantic import ValidationError

from app.agent.client import AgentClient, AgentResponseError, AgentUnavailableError
from app.agent.prompts import build_prompt, description_repeats_schedule
from app.agent.schemas import AgentRequest, AgentResult


logger = logging.getLogger(__name__)


def _find_codex_executable() -> str:
    """Resolve Codex Desktop's versioned CLI even when Explorer has a stale PATH."""
    from_path = shutil.which("codex")
    if from_path:
        return from_path
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        bin_dir = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        candidates = [path for path in bin_dir.glob("*/codex.exe") if path.is_file()]
        direct = bin_dir / "codex.exe"
        if direct.is_file():
            candidates.append(direct)
        if candidates:
            return str(max(candidates, key=lambda path: path.stat().st_mtime))
    return "codex"


class CodexExecClient(AgentClient):
    """CLI fallback for local Codex authenticated through the user's ChatGPT login.

    The process is run without a shell, in read-only mode, with a strict output
    schema. Replacing it with an App Server client later requires changing only
    this class and its construction in `main.py`.
    """

    def __init__(
        self,
        *,
        project_dir: Path,
        runtime_dir: Path,
        model: str | None,
        timeout_seconds: int,
        reasoning_effort: str = "low",
        verbosity: str = "low",
    ) -> None:
        self._project_dir = project_dir
        self._runtime_dir = runtime_dir
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._reasoning_effort = reasoning_effort
        self._verbosity = verbosity
        self._executable = _find_codex_executable()

    async def generate_event_post(self, request: AgentRequest) -> AgentResult:
        return await self._request(request, regenerate=False)

    async def regenerate_description(self, request: AgentRequest) -> AgentResult:
        return await self._request(request, regenerate=True)

    async def _request(self, request: AgentRequest, *, regenerate: bool) -> AgentResult:
        working_request = request.model_copy(update={"allow_external_research": False})
        retry_as_regeneration = regenerate
        for attempt in range(2):
            try:
                result = await self._run_once(working_request, regenerate=retry_as_regeneration)
                if result.artist is not None and request.event.artist is not None:
                    # User input wins; the model may only normalize its casing.
                    result = result.model_copy(update={"artist": request.event.artist})
                if description_repeats_schedule(
                    result.description, request.event.date, request.event.time, request.event.previous_date,
                ):
                    logger.warning("Codex description repeated schedule facts (attempt %s)", attempt + 1)
                    working_request = working_request.model_copy(update={"previous_description": result.description})
                    retry_as_regeneration = True
                    continue
                return result
            except (AgentResponseError, ValidationError, json.JSONDecodeError):
                logger.warning("Codex returned an invalid structured result (attempt %s)", attempt + 1)
        # ValidationError contains the model's raw output; do not attach it to logs.
        raise AgentResponseError("Codex returned invalid structured data twice") from None

    async def _run_once(self, request: AgentRequest, *, regenerate: bool) -> AgentResult:
        if not request.image_path.is_file():
            raise AgentUnavailableError("Poster file is missing", reason="image")
        started = time.monotonic()
        self._runtime_dir.mkdir(parents=True, exist_ok=True)
        schema_path: Path | None = None
        output_path: Path | None = None
        try:
            schema_path = self._temporary_file("schema-", AgentResult.model_json_schema())
            output_path = self._temporary_file("result-", None)
            command = [
                self._executable,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "-C",
                str(self._project_dir),
                "--output-schema",
                str(schema_path),
                "--output-last-message",
                str(output_path),
                "-c",
                f'model_reasoning_effort="{self._reasoning_effort}"',
                "-c",
                f'model_verbosity="{self._verbosity}"',
            ]
            if self._model:
                command.extend(["--model", self._model])
            command.extend(["--image", str(request.image_path), "--", "-"])
            # --image is variadic. End options explicitly, then read UTF-8 stdin.
            try:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=self._project_dir,
                )
            except OSError:
                raise AgentUnavailableError("Codex could not be launched", reason="executable") from None
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(build_prompt(request, regenerate=regenerate).encode("utf-8")),
                    timeout=self._timeout_seconds,
                )
            except (TimeoutError, asyncio.CancelledError) as error:
                if process.returncode is None:
                    process.kill()
                await process.wait()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise AgentUnavailableError("Codex request timed out", reason="timeout") from None
            if process.returncode != 0:
                reason = _failure_reason(stderr.decode("utf-8", errors="replace") + stdout.decode("utf-8", errors="replace"))
                logger.warning("Codex failed: exit=%s category=%s elapsed=%.1fs", process.returncode, reason, time.monotonic() - started)
                raise AgentUnavailableError(f"Codex process failed ({reason})", reason=reason)
            # The file was precreated. Its existence does not imply a response.
            raw_result = output_path.read_text(encoding="utf-8-sig") if output_path.exists() else ""
            if not raw_result.strip():
                raw_result = stdout.decode("utf-8-sig", errors="replace")
            result = AgentResult.model_validate_json(_extract_json(raw_result))
            logger.info("Codex completed: structured_result=valid elapsed=%.1fs", time.monotonic() - started)
            return result
        finally:
            for path in (schema_path, output_path):
                if path:
                    path.unlink(missing_ok=True)

    def _temporary_file(self, prefix: str, contents: dict | None) -> Path:
        descriptor, raw_path = tempfile.mkstemp(prefix=prefix, suffix=".json", dir=self._runtime_dir)
        os.close(descriptor)
        path = Path(raw_path)
        if contents is not None:
            path.write_text(json.dumps(contents, ensure_ascii=False), encoding="utf-8")
        return path


def _extract_json(value: str) -> str:
    stripped = value.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        return stripped
    start, end = stripped.find("{"), stripped.rfind("}")
    if start >= 0 and end > start:
        return stripped[start : end + 1]
    raise AgentResponseError("The Codex response contained no JSON object")


def _failure_reason(output: str) -> str:
    text = output.casefold()
    # Classify without logging credentials, prompts or private model output.
    if any(marker in text for marker in ("invalid_json_schema", "invalid schema", "additionalproperties", "no prompt provided")):
        return "schema"
    if any(marker in text for marker in ("401", "unauthorized", "not logged in", "authentication", "refresh_token")):
        return "auth"
    if any(marker in text for marker in ("429", "usage limit", "quota", "rate limit")):
        return "quota"
    if "model" in text and any(marker in text for marker in ("not found", "not supported", "does not exist", "not available")):
        return "model"
    if any(marker in text for marker in ("connection", "timed out", "dns", "network", "stream disconnected")):
        return "network"
    return "unavailable"
