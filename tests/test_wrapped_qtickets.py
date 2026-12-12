import pytest
from aiogram.methods import AnswerCallbackQuery, SendPhoto
from aiogram.types import MessageEntity

from app.services.entities import utf16_length
from app.services.event_parser import EventParser
from app.services.source_events import SourceEvent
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
