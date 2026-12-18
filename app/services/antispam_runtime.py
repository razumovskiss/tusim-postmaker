"""Run the pinned classifier on a private loopback port."""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from app.services.antispam import auth_headers
from app.services.antispam_assets import LINUX, prepare_run
from app.services.windows_job import kill_on_parent_exit


@dataclass(frozen=True)
class CheckerEndpoint:
    port: int
    password: str = field(repr=False)
    process: subprocess.Popen = field(repr=False)

    def alive(self) -> bool:
        return self.process.poll() is None


def linux_owns_listener(port: int, pid: int, proc: Path = Path("/proc")) -> bool:
    # /proc/PID/net/tcp contains the entire network namespace, not just this process.
    # Match the listening socket inode to an actual descriptor of our child.
    process = proc / str(pid)
    address = f"0100007F:{port:04X}"
    try:
        listeners = set()
        for line in (process / "net/tcp").read_text(encoding="ascii").splitlines():
            fields = line.split()
            if len(fields) >= 10 and fields[1] == address and fields[3] == "0A":
                listeners.add(f"socket:[{fields[9]}]")
        if not listeners:
            return False
        for fd in (process / "fd").iterdir():
            try:
                if os.readlink(fd) in listeners:
                    return True
            except FileNotFoundError:
                continue
    except OSError:
        return False
    return False


def owns_listener(port: int, pid: int) -> bool:
    # The Go server can stay alive after a failed bind. Verify socket
    # owner before sending the generated credential or any chat text.
    if LINUX:
        return linux_owns_listener(port, pid)
    netstat = Path(os.environ["SystemRoot"]) / "System32" / "netstat.exe"
    output = subprocess.check_output(
        [netstat, "-ano", "-p", "tcp"], timeout=3, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    local = f"127.0.0.1:{port}".encode("ascii")
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 5 and fields[1:3] == [local, b"0.0.0.0:0"] and fields[-1] == str(pid).encode():
            return True
    return False


async def wait_until_ready(endpoint: CheckerEndpoint) -> None:
    async with asyncio.timeout(20):
        while endpoint.alive():
            if await asyncio.to_thread(owns_listener, endpoint.port, endpoint.process.pid):
                break
            await asyncio.sleep(0.15)
        else:
            raise RuntimeError("TG-Spam exited during startup")
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=3)) as session:
            async with session.post(
                f"http://127.0.0.1:{endpoint.port}/check",
                headers=auth_headers(endpoint.password),
                json={"msg": "Проверка готовности локального фильтра перед началом проверки сообщений.", "check_only": True},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise RuntimeError("TG-Spam authentication failed")
                result = await response.json()
                if not any(check["name"] == "classifier" for check in result["checks"]):
                    raise RuntimeError("TG-Spam did not load the classifier")


@asynccontextmanager
async def antispam_runtime():
    async with _run_directory() as temporary:
        directory = Path(temporary)
        try:
            executable = await asyncio.to_thread(prepare_run, directory)
        except (OSError, ValueError) as exc:
            raise RuntimeError("Run python -m app.services.antispam_assets to install verified files") from exc
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        password = secrets.token_urlsafe(32)
        env = {"SERVER_AUTH": password}
        if LINUX:
            env.update(HOME=temporary, TMPDIR=temporary)
        else:
            env.update(SystemRoot=os.environ["SystemRoot"], TEMP=temporary, TMP=temporary)
        args = [
            str(executable), "--server.enabled", f"--server.listen=127.0.0.1:{port}",
            # Keep private owner samples out of the disposable directory, even on a crash.
            "--db=sqlite://file:tusim?mode=memory&cache=shared",
            "--files.samples=.", "--files.dynamic=.", "--max-backups=0", "--cas.api=", "--paranoid",
            "--min-probability=95", "--similarity-threshold=0.50", "--min-msg-len=25",
        ]
        process = subprocess.Popen(
            args,
            env=env, cwd=directory, creationflags=0 if LINUX else subprocess.CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        endpoint = CheckerEndpoint(port, password, process)
        try:
            # Linux runs under systemd with KillMode=control-group.
            with nullcontext() if LINUX else kill_on_parent_exit(process):
                try:
                    await wait_until_ready(endpoint)
                except (aiohttp.ClientError, TimeoutError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as exc:
                    raise RuntimeError("TG-Spam readiness check failed") from exc
                yield endpoint
        finally:
            if endpoint.alive():
                process.kill()
            await asyncio.to_thread(process.wait)


@asynccontextmanager
async def _run_directory():
    staging = tempfile.TemporaryDirectory(prefix="tusim-antispam-")
    try:
        yield staging.name
    finally:
        # Windows can briefly retain a mapped SQLite file after process exit.
        for attempt in range(8):
            try:
                staging.cleanup()
                break
            except PermissionError:
                if attempt == 7:
                    raise
                await asyncio.sleep(0.1 * (attempt + 1))
