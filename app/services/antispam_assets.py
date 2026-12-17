"""Install the pinned TG-Spam release and its text samples on Windows x64."""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import urllib.request
import zipfile
from pathlib import Path

from app.config import ROOT_DIR


VERSION = "1.29.1"
REVISION = "e398bf29efdaa21d76cbbd39a2f880a61137595d"
ARCHIVE = f"tg-spam_v{VERSION}_win_x86_64.zip"
RELEASE = f"https://github.com/umputun/tg-spam/releases/download/v{VERSION}"
SOURCE = f"https://raw.githubusercontent.com/umputun/tg-spam/{REVISION}/data"
ASSET_DIR = ROOT_DIR / "data" / "runtime" / f"tg-spam-{VERSION}"
HASHES = {
    ARCHIVE: "460c53b4f788ce6a8c6f7fe6e77bd12c98b0d09878d6730b5c395e79856a1b70",
    "spam-samples.txt": "022f16c0b3494819361cf7dae0859ab315e8ecc5ec001dbb48a3805d07b28b43",
    "ham-samples.txt": "46db6def4768798be37d2e2008ae1d224b0833a9c42b6d8b235607aae5230eef",
    "exclude-tokens.txt": "87e6ee3feb8ffeb6dddb06643dbebb57a6cd63cc064b8c6898b8b2ace5af3d89",
    "stop-words.txt": "fc4c0e333be58594efd7ab6db974581328044e6dd256536c6c9c3bbe8e3f99ce",
}


def verified(name: str, data: bytes) -> bytes:
    if hashlib.sha256(data).hexdigest() != HASHES[name]:
        raise ValueError(f"Invalid TG-Spam checksum for {name}")
    return data


def install() -> None:
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    for name in HASHES:
        target = ASSET_DIR / name
        if target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest() == HASHES[name]:
            continue
        url = f"{RELEASE if name == ARCHIVE else SOURCE}/{name}"
        limit = 40_000_000 if name == ARCHIVE else 250_000
        with urllib.request.urlopen(url, timeout=60) as response:
            data = verified(name, response.read(limit + 1))
        with tempfile.TemporaryDirectory(dir=ASSET_DIR) as staging:
            temporary = Path(staging) / name
            temporary.write_bytes(data)
            os.replace(temporary, target)


def prepare_run(directory: Path) -> Path:
    # Read and verify the same bytes we extract. Upstream renames seed files
    # after importing them, so each launch gets its own disposable SQLite DB.
    for name in HASHES:
        data = verified(name, (ASSET_DIR / name).read_bytes())
        if name == ARCHIVE:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                executable = directory / "tg-spam.exe"
                executable.write_bytes(archive.read("tg-spam.exe"))
        else:
            if name in {"spam-samples.txt", "ham-samples.txt"}:
                label = name.split("-")[0]
                local = ROOT_DIR / "config" / "antispam" / f"{label}.txt"
                data = data.rstrip() + b"\n" + local.read_bytes()
            (directory / name).write_bytes(data)
    return directory / "tg-spam.exe"


if __name__ == "__main__":
    install()
    print(f"Verified TG-Spam {VERSION} and its sample files.")
