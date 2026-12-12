import logging
import urllib.error
from unittest.mock import MagicMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardMarkup, MessageEntity

from app.services.entities import utf16_length
from app.services.event_enrichment import EventEnrichmentService
from app.services.event_parser import EventParser
from app.services.source_events import SourceEvent, SourceEventClient, SourceFetchError
from test_draft_handlers import chat


ROOT = "https://example.qtickets.events/"
URL = ROOT + "123456-band-solnyy-kontsert?aff=exact!&x=3"
WRAPPED = ROOT + " 123456-band- solnyy-kontsert?aff=exact!&x=3"


@pytest.mark.asyncio
@pytest.mark.parametrize("in_caption", [True, False])
async def test_confirm_wrapped_link_before_lookup_and_keep_whole_url(chat, venue_service, in_caption):
    chat.services.parser = EventParser(venue_service)
    chat.services.sources.fetch.return_value = [SourceEvent(provider="qtickets", source_url=URL)]
    facts = "Группа\n21 ноября 20:30\nКроп\n"
    await chat.database.set_editor(42, "Ростов-на-Дону")
    if in_caption:
        await chat.send_poster(caption=facts + WRAPPED, caption_entities=[
            {"type": "url", "offset": utf16_length(facts), "length": utf16_length(ROOT)},
        ])
    else:
        await chat.send_poster(caption=facts)
        await chat.send(2001, text=WRAPPED)
    prompt_id, prompt = chat.outgoing[-1]
    chat.services.sources.fetch.assert_not_awaited()
    assert URL in prompt.text
    action = prompt.reply_markup.inline_keyboard[0][0].callback_data
    await chat.click(prompt_id, action)
    chat.services.sources.fetch.assert_awaited_once_with(URL)
    card_id, card = chat.outgoing[-1]
    assert "Артист: Группа\n" in card.text and "Дата: 21 ноября\n" in card.text
    await chat.click(prompt_id, action)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    await chat.click(card_id, "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [URL, URL]
    assert "solnyy" not in chat.agent.generate_event_post.call_args.args[0].event.source_caption


@pytest.mark.asyncio
async def test_corrected_link_replaces_suggestion_without_reusing_slug_as_artist(chat, venue_service):
    chat.services.parser = EventParser(venue_service)
    await chat.send_poster(caption=WRAPPED)
    suggestion, prompt = chat.outgoing[-1]
    assert URL in prompt.text
    other = ROOT + "987-other-event"
    await chat.send(2002, text=other)
    await chat.click(suggestion, "source:accept_url")
    chat.services.sources.fetch.assert_awaited_once_with(other)
    assert "Кто выступает" in chat.outgoing[-1][1].text


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [URL, ROOT + "12345-band-abc", ROOT + "54321"])
async def test_valid_qtickets_link_and_neighboring_facts_are_not_changed(venue_service, original):
    parsed = await EventParser(venue_service).parse(f"{original}\n21 ноября\nКроп")
    assert parsed.event_url == original and parsed.date == "21 ноября" and parsed.venue.key == "krop"
    assert not parsed.suggested_url


@pytest.mark.asyncio
async def test_link_inside_clickable_text_does_not_need_joining(venue_service):
    hidden = MessageEntity(type="text_link", offset=0, length=utf16_length(WRAPPED), url=URL)
    parsed = await EventParser(venue_service).parse(WRAPPED, entities=[hidden])
    assert parsed.event_url == URL and parsed.artist is None and not parsed.suggested_url


@pytest.mark.asyncio
async def test_hidden_link_over_truncated_domain_retains_exact_target(venue_service):
    explicit = URL + "&more=1"
    hidden = MessageEntity(type="text_link", offset=0, length=utf16_length(ROOT), url=explicit)
    parsed = await EventParser(venue_service).parse(WRAPPED, entities=[hidden])
    assert parsed.event_url == explicit and not parsed.artist and not parsed.suggested_url


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["Билеты ", "Билеты: ", "🎟 Билеты ", ""])
async def test_split_slug_with_label_and_profile_does_not_link_the_profile(venue_service, prefix):
    text = prefix + WRAPPED.replace("/ 123", "/123") + "\nhttps://example.com/artist"
    parsed = await EventParser(venue_service).parse(text)
    assert parsed.event_url is None and parsed.suggested_url == URL
    assert parsed.artist is None and parsed.unknown_venue_name is None


@pytest.mark.asyncio
async def test_two_different_ticket_candidates_require_one_intact_link(venue_service):
    parsed = await EventParser(venue_service).parse(WRAPPED + "\nhttps://qtickets.ru/event/another")
    assert parsed.event_url is None and not parsed.suggested_url and not parsed.artist


@pytest.mark.asyncio
@pytest.mark.parametrize("linked_part", [ROOT.rstrip("/"), ROOT, ROOT + "123456-band-"])
async def test_visible_catalog_link_can_extend_past_the_telegram_url_entity(venue_service, linked_part):
    lead = "Группа\n🎸 "
    entity = MessageEntity(type="url", offset=utf16_length(lead), length=utf16_length(linked_part))
    parsed = await EventParser(venue_service).parse(lead + URL, entities=[entity])
    assert (parsed.event_url, parsed.artist, parsed.unknown_venue_name) == (URL, "Группа", None)
    assert not parsed.suggested_url


@pytest.mark.asyncio
async def test_partial_visible_label_does_not_override_an_explicit_link(venue_service):
    target = ROOT + "123456-other"
    entity = MessageEntity(type="text_link", offset=0, length=utf16_length(ROOT), url=target)
    parsed = await EventParser(venue_service).parse(URL, entities=[entity])
    assert parsed.event_url == target and not parsed.artist and not parsed.suggested_url


@pytest.mark.asyncio
async def test_ticket_call_to_action_with_only_the_last_word_linked(venue_service):
    text = "🎟 Билеты здесь"
    entity = MessageEntity(type="text_link", offset=utf16_length("🎟 Билеты "), length=5, url=URL)
    parsed = await EventParser(venue_service).parse(text, entities=[entity])
    assert parsed.event_url == URL and parsed.artist is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["click", "resend", "replace", "manual"])
async def test_clean_link_after_timeout_keeps_the_poster(chat, venue_service, monkeypatch, caplog, action):
    await chat.database.set_editor(42, "Ростов-на-Дону")
    chat.services.parser = EventParser(venue_service)
    chat.services.sources = SourceEventClient()
    chat.services.venues = venue_service
    chat.services.enrichment = EventEnrichmentService(venue_service)
    opener = MagicMock()
    monkeypatch.setattr("app.services.source_events.urllib.request.build_opener", lambda *_: opener)
    expected = ROOT + "987-other-event" if action == "replace" else URL
    response = MagicMock()
    response.__enter__.return_value = response
    response.geturl.return_value = expected
    response.headers.get_content_type.return_value = "text/html"
    response.headers.get_content_charset.return_value = "utf-8"
    response.length = 0
    response.read.return_value = (
        '<script type="application/ld+json">{"@type":"MusicEvent","name":"Группа",'
        '"startDate":"2026-12-12T17:00:00+03:00","location":{"name":"Кроп Арена",'
        '"address":{"addressLocality":"Ростов-на-Дону"}}}</script>'
    ).encode()
    opener.open.side_effect = [TimeoutError(URL), TimeoutError(URL), response]
    with caplog.at_level(logging.INFO, logger="app.bot.handlers"):
        await chat.send_poster(caption=URL, caption_entities=[{"type": "url", "offset": 0, "length": utf16_length(URL)}])
    mid, question = chat.outgoing[-1]
    assert "Qtickets" in question.text and "вовремя" in question.text
    assert "reason=timeout" in caplog.text and URL not in caplog.text + question.text
    retry = question.reply_markup.inline_keyboard[0][0]
    assert "Повторить" in retry.text
    if action == "manual":
        await chat.send(2001, text="Группа")
        await chat.send(2002, text="12 декабря 17:00")
        await chat.send(2003, text="Кроп")
    elif action == "click":
        await chat.click(mid, retry.callback_data)
    else:
        await chat.send(2001, text=expected)
    card_id, card = chat.outgoing[-1]
    assert "Артист: Группа" in card.text and "12 декабря" in card.text and "17:00" in card.text
    await chat.click(mid, retry.callback_data)
    assert isinstance(chat.requests[-1], AnswerCallbackQuery) and chat.requests[-1].show_alert
    assert [call.args[0].full_url for call in opener.open.call_args_list] == (
        [URL, URL] if action == "manual" else [URL, URL, expected]
    )
    await chat.click(card_id, "source:confirm")
    preview = chat.outgoing[-1][1]
    assert isinstance(preview, SendPhoto)
    assert [entity.url for entity in preview.caption_entities if entity.type == "text_link"] == [expected, expected]
    chat.services.images.save_photo.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,notice", [
    (urllib.error.HTTPError(URL, 403, "private diagnostic", {}, None), "403"),
    (ConnectionRefusedError("private diagnostic"), "соединение"),
    (None, "распознать"),
])
async def test_qtickets_failure_reason_is_distinct_from_empty_html(chat, venue_service, monkeypatch, failure, notice):
    chat.services.parser = EventParser(venue_service)
    chat.services.sources = SourceEventClient()
    opener = MagicMock()
    monkeypatch.setattr("app.services.source_events.urllib.request.build_opener", lambda *_: opener)
    opener.open.side_effect = failure
    response = opener.open.return_value.__enter__.return_value
    response.geturl.return_value = URL
    response.headers.get_content_type.return_value = "text/html"
    response.headers.get_content_charset.return_value = "utf-8"
    response.length = 0
    response.read.return_value = b"<html></html>"
    await chat.send_poster(caption=URL)
    question = chat.outgoing[-1][1]
    assert notice in question.text and "private diagnostic" not in question.text and URL not in question.text
    assert opener.open.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked,notice", [
    ({"venue_city": "Москва"}, "указан город"),
    ({"event_status": "eventcancelled"}, "отменённым"),
])
async def test_failed_warning_after_retry_does_not_enable_manual_bypass(chat, venue_service, blocked, notice):
    chat.services.parser = EventParser(venue_service)
    chat.services.sources.fetch.side_effect = [
        SourceFetchError("timeout"), [SourceEvent(provider="qtickets", source_url=URL, **blocked)],
    ]
    await chat.send_poster(caption=URL)
    mid, question = chat.outgoing[-1]

    async def fail_card(method):
        if isinstance(method, SendMessage) and isinstance(method.reply_markup, InlineKeyboardMarkup):
            raise TelegramNetworkError(method, "warning not delivered")

    chat.before_request.side_effect = fail_card
    await chat.click(mid, question.reply_markup.inline_keyboard[0][0].callback_data)
    chat.before_request.side_effect = None
    assert "/retry_request" in chat.outgoing[-1][1].text
    await chat.send(2001, text="Группа")
    assert "/retry_request" in chat.outgoing[-1][1].text
    await chat.send(2002, text="/retry_request")
    assert notice in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
