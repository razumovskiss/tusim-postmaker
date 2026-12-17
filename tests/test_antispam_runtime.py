import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path

import aiohttp
import pytest

from app.services import antispam_assets as assets
from app.services.antispam import SpamChecker
from app.services.antispam_runtime import antispam_runtime
from app.services.windows_job import kill_on_parent_exit


def test_installer_rejects_damaged_download_before_replacing_file(tmp_path, monkeypatch):
    name = "spam-samples.txt"
    monkeypatch.setattr(assets, "ASSET_DIR", tmp_path)
    monkeypatch.setattr(assets, "HASHES", {name: hashlib.sha256(b"approved").hexdigest()})
    monkeypatch.setattr(assets.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"damaged"))
    target = tmp_path / name
    target.write_bytes(b"previous")
    with pytest.raises(ValueError, match="checksum"):
        assets.install()
    assert target.read_bytes() == b"previous"
    monkeypatch.setattr(assets.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(b"approved"))
    assets.install()
    assert target.read_bytes() == b"approved"


def test_damaged_archive_does_not_produce_an_executable(tmp_path, monkeypatch):
    monkeypatch.setattr(assets, "ASSET_DIR", tmp_path)
    (tmp_path / assets.ARCHIVE).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        assets.prepare_run(tmp_path)
    assert not (tmp_path / "tg-spam.exe").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job object")
def test_closing_job_terminates_the_owned_child():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        with kill_on_parent_exit(child):
            assert child.poll() is None
        child.wait(timeout=5)
    finally:
        child.kill()
        child.wait()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "nt" or not (assets.ASSET_DIR / assets.ARCHIVE).is_file(),
                    reason="run the pinned Windows asset installer for the offline integration test")
async def test_installed_classifier_and_process_cleanup(monkeypatch):
    # These ambient TG-Spam options would change behaviour if passed to the child.
    monkeypatch.setenv("LUA_PLUGINS_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_TOKEN", "synthetic")
    monkeypatch.setenv("TELEGRAM_GROUP", "synthetic")
    monkeypatch.setenv("SERVER_AUTH", "synthetic")
    async with antispam_runtime() as endpoint, aiohttp.ClientSession(trust_env=False) as session:
        checker = SpamChecker(session, endpoint.port, endpoint.password, endpoint.alive)
        assert await checker("Набираем людей на работу. График свободный, зарплата от 7000 в день. Подробности в лс.")
        assert not await checker("Отдам два билета на концерт за 4500 рублей, передам у входа.")
        run_dir = Path(endpoint.process.args[0]).parent
    assert not endpoint.alive()
    assert not run_dir.exists()
