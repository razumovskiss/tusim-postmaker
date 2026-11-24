from __future__ import annotations

import uuid
from pathlib import Path

from aiogram import Bot


class ImageService:
    def __init__(self, images_dir: Path) -> None:
        self._images_dir = images_dir

    async def save_photo(self, bot: Bot, file_id: str) -> Path:
        self._images_dir.mkdir(parents=True, exist_ok=True)
        remote_file = await bot.get_file(file_id)
        extension = Path(remote_file.file_path or "poster.jpg").suffix.lower()
        if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
            extension = ".jpg"
        target = self._images_dir / f"{uuid.uuid4()}{extension}"
        temporary = target.with_suffix(f"{extension}.part")
        try:
            await bot.download(remote_file, destination=temporary)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return target

    def delete_photo(self, photo_path: str) -> None:
        target = Path(photo_path)
        if target.parent.resolve() != self._images_dir.resolve():
            raise ValueError("Poster is outside the configured image directory")
        target.unlink(missing_ok=True)
