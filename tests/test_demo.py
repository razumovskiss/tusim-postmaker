import socket

import pytest

from demo import URL, build_demo


@pytest.mark.asyncio
@pytest.mark.parametrize("editor_time, expected", [(None, "19:30"), ("20:15", "20:15")])
async def test_offline_demo_preserves_editor_facts_links_and_emoji(monkeypatch, tmp_path, editor_time, expected):
    def offline(*args, **kwargs):
        pytest.fail("The demo must never connect to the network")

    # On Windows the event loop creates a socket pair during pytest teardown.
    with monkeypatch.context() as scoped:
        scoped.setattr(socket.socket, "connect", offline)
        scoped.chdir(tmp_path)
        card, post = await build_demo(editor_time)
    assert "Travis Scott" in card
    assert f"Время: {expected}" in card
    assert f"Время: {expected}" in post.text
    for text in (card, post.text):
        assert "Дата: 11 ноября" in text
        assert "Ростов Арена" in text
        assert "ул. Левобережная, 2Б" in text
    assert "Адрес площадки: ул. Левобережная, 2Б" in post.text
    links = [e for e in post.entities if e.type == "text_link"]
    assert [e.url for e in links] == [URL, URL]
    assert [e.extract_from(post.text) for e in links] == ["TRAVIS SCOTT В РОСТОВЕ-НА-ДОНУ!", "здесь"]
    emoji, = [e for e in post.entities if e.type == "custom_emoji"]
    assert emoji.extract_from(post.text) == "🎸"
    assert emoji.length == 2 and emoji.custom_emoji_id == "42"
    assert not list(tmp_path.iterdir())
