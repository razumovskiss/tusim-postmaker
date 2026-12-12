import pytest
from aiogram.methods import EditMessageCaption, SendPhoto

from app.agent.prompts import description_repeats_schedule
from app.models import EventDraft
from app.services.entities import utf16_length
from app.services.event_parser import parse_reschedule
from app.services.post_builder import CaptionTooLongError, PostBuilder
from app.services.source_events import SourcePageError
from app.services.template_service import TemplateCaptureError, TemplateService
from test_draft_handlers import chat
from test_post_builder import _draft, _template, _entity_text


def _check_entities(text, entities, url, old, new):
    values = [(entity.type, _entity_text(text, entity)) for entity in entities]
    assert [value for style, value in values if style == "strikethrough"] == [old]
    assert ("bold", new) in values
    assert not any(style == "bold" and old in value for style, value in values)
    assert ("bold", "ПЕРЕНОС МЕРОПРИЯТИЯ") in values
    assert [(entity.url, _entity_text(text, entity)) for entity in entities if entity.type == "text_link"] == [
        (url, text.splitlines()[0]), (url, "здесь"),
    ]
    assert ("custom_emoji", "🙂") in values


def test_transfer_and_promo_survive_manual_changes_without_moving_footer_or_links():
    template = _template()
    draft = EventDraft.model_validate({
        **_draft("Описание.").model_dump(), "artist": "🎸 Артист", "previous_date": "3 мая", "promo_code": "ТУСИМ",
    })
    builder = PostBuilder()
    built = builder.build(draft, template)
    assert "\nПЕРЕНОС МЕРОПРИЯТИЯ\n\n Дата: 3 мая 21 ноября\n" in built.text
    assert "Билеты здесь\nИспользуй промокод «ТУСИМ»\n\n" + template.footer.text in built.text
    _check_entities(built.text, built.entities, draft.event_url, "3 мая", "21 ноября")
    manual = builder.parse_manual_caption(
        built.text.replace("21 ноября", "23 ноября").replace("3 мая", "02.04").replace("ТУСИМ»", "Club-24»"),
        draft, template,
    )
    assert manual and manual.event.date == "23 ноября" and manual.event.previous_date == "02.04"
    assert manual.event.promo_code == "Club-24"
    changed = builder.replace_manual_description(manual, "🎸 Новый текст!", template)
    _check_entities(changed.text, changed.entities, draft.event_url, "02.04", "23 ноября")
    assert changed.text.endswith("Используй промокод «Club-24»\n\n" + template.footer.text)
    assert PostBuilder(utf16_length(built.text)).build(draft, template) == built
    with pytest.raises(CaptionTooLongError):
        PostBuilder(utf16_length(built.text) - 1).build(draft, template)


def test_template_cannot_make_event_promo_permanent():
    with pytest.raises(TemplateCaptureError, match="промокод"):
        TemplateService.parse("Заголовок\n\nБилеты здесь\nИспользуй промокод «SALE»\n\n🙂 Подвал", [])


@pytest.mark.parametrize("old,new", [
    ("5 мая", "2027-01-02"), ("5 мая 2026", "2027-01-02"), ("2026-05-05", "2 января 2027"),
    ("5мая", "2января"), ("05.05", "02.01.27"),
])
def test_accepted_date_pairs_round_trip_and_are_excluded_from_description(old, new):
    move = parse_reschedule(f"с {old} на {new}", "21 ноября")
    assert move and (move.previous_date, move.date) == (old, new)
    builder, template = PostBuilder(), _template()
    draft = _draft("Описание.").model_copy(update={"previous_date": old, "date": new})
    post = builder.build(draft, template)
    manual = builder.parse_manual_caption(post.text, draft, template)
    assert manual and manual.event.previous_date == old and manual.event.date == new
    _check_entities(post.text, builder.reapply_known_entities(post.text, draft, template), draft.event_url, old, new)
    assert description_repeats_schedule("Концерт 5 мая", new, "20:00", old)
    assert description_repeats_schedule("Концерт 2 января", new, "20:00", old)
    assert not description_repeats_schedule("Концерт 3 января", new, "20:00", old)


@pytest.mark.parametrize("bad", [
    "05.05.026", "с 2 января на 08.06.026", "с 1 мая на 2 мая или 5 мая", "на 5 мая 25:00",
    "с 5 мая 18:00 на 8 июня 20:00", "на 2027-02-29", "с 21.11 на 21 ноября",
])
def test_reject_invalid_or_ambiguous_reschedule(bad):
    assert parse_reschedule(bad, "21 ноября") is None


def _actions(chat):
    return {b.callback_data for row in chat.outgoing[-1][1].reply_markup.inline_keyboard for b in row}


async def _click(chat, action):
    assert action in _actions(chat)
    await chat.click(chat.outgoing[-1][0], action)


@pytest.mark.asyncio
@pytest.mark.parametrize("offline", [False, True])
async def test_optional_details_in_card_survive_restart_and_regeneration(chat, database, offline):
    if offline:
        chat.services.sources.fetch.side_effect = SourcePageError("offline")
    chat.services.templates.load.return_value = _template()
    url = "https://qtickets.ru/event/example?aff=exact!&x=1"
    chat.services.parser.parse.return_value.event_url = url
    await chat.send_poster()
    await _click(chat, "source:edit:reschedule")
    await chat.send(2001, text="3 мая")
    assert "3 мая → 21 ноября" in chat.outgoing[-1][1].text
    await _click(chat, "source:edit:promo")
    await _click(chat, "source:promo:default")
    assert "Промокод: TUSIM" in chat.outgoing[-1][1].text
    await _click(chat, "source:confirm")
    preview_id, preview = chat.outgoing[-1]
    assert isinstance(preview, SendPhoto)
    _check_entities(preview.caption, preview.caption_entities, url, "3 мая", "21 ноября")
    assert "Используй промокод «TUSIM»" in preview.caption
    draft_id = chat.preview_keyboard(preview_id).inline_keyboard[0][0].callback_data.split(":")[1]
    await database.close()
    await database.connect()
    await database.initialize()
    saved = await database.get_draft(draft_id)
    assert (saved.previous_date, saved.date, saved.promo_code) == ("3 мая", "21 ноября", "TUSIM")
    await chat.click(preview_id, f"regen:{draft_id}")
    changed, = [method for method in chat.requests if isinstance(method, EditMessageCaption)]
    _check_entities(changed.caption, changed.caption_entities, url, "3 мая", "21 ноября")
    assert changed.caption.count("Используй промокод «TUSIM»") == 1
    assert chat.agent.regenerate_description.call_args.args[0].event.previous_date == "3 мая"


@pytest.mark.asyncio
async def test_reject_ambiguous_transfer_and_remove_both_options(chat):
    await chat.send_poster()
    await _click(chat, "source:edit:reschedule")
    for i, bad in enumerate(("31 февраля", "21.11", "1 мая или 5 мая", "19:00", "с 23 мая на 31 июня")):
        await chat.send(2001 + i, text=bad)
        assert "source:confirm" not in _actions(chat)
    await chat.send(2010, text="с 21 ноября на 5 декабря 20:30")
    card = chat.outgoing[-1][1].text
    assert "21 ноября → 5 декабря" in card and "Время: 20:30" in card
    await _click(chat, "source:edit:promo")
    await chat.send(2011, text="два кода\nSALE")
    assert "source:confirm" not in _actions(chat)
    await chat.send(2012, text="Party-25")
    assert "Промокод: Party-25" in chat.outgoing[-1][1].text
    await _click(chat, "source:edit:promo")
    await _click(chat, "source:promo:clear")
    await _click(chat, "source:edit:reschedule")
    await _click(chat, "source:reschedule:clear")
    await _click(chat, "source:confirm")
    preview = chat.outgoing[-1][1]
    assert "Дата: 5 декабря\n Время: 20:30" in preview.caption
    assert "ПЕРЕНОС" not in preview.caption and "промокод" not in preview.caption
    assert all(e.type != "strikethrough" for e in preview.caption_entities)


@pytest.mark.asyncio
async def test_moving_to_new_day_needs_new_source_time_and_rejects_reverting_to_old_date(chat):
    chat.services.enrichment.apply.side_effect = lambda event, source: event.model_copy(update={
        "source_enriched": True, "source_fields": ["date", "time"], "time": "20:00",
    })
    await chat.send_poster()
    await _click(chat, "source:edit:reschedule")
    await chat.send(2001, text="на 23 ноября")
    assert "Пришли точное время" in chat.outgoing[-1][1].text
    await chat.send(2002, text="19:30")
    assert "21 ноября → 23 ноября" in chat.outgoing[-1][1].text
    await _click(chat, "source:edit:date")
    await chat.send(2003, text="21 ноября")
    assert "совпада" in chat.outgoing[-1][1].text
    await chat.send(2004, text="24 ноября")
    assert "21 ноября → 24 ноября" in chat.outgoing[-1][1].text
    chat.agent.generate_event_post.assert_not_awaited()
