import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.image_service import ImageService


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, OSError, asyncio.CancelledError])
async def test_photo_download_publishes_complete_file_and_cleans_up_partial_data(tmp_path, failure):
    async def download(file, *, destination):
        assert not list(tmp_path.glob("*.jpg"))
        destination.write_bytes(b"partial" if failure else b"complete")
        if failure:
            raise failure()

    bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(file_path="photos/test.jpg")),
        download=AsyncMock(side_effect=download),
    )
    service = ImageService(tmp_path)
    if failure:
        with pytest.raises(failure):
            await service.save_photo(bot, "photo")
        assert list(tmp_path.iterdir()) == []
    else:
        photo = await service.save_photo(bot, "photo")
        assert photo.suffix == ".jpg" and photo.read_bytes() == b"complete"
        assert list(tmp_path.iterdir()) == [photo]
