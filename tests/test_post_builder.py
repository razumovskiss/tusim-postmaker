from datetime import datetime, timezone

from app.models import EventDraft, EventInfoTemplate, HeaderTemplate, RichFragment, StoredEntity, TemplateData
from app.services.entities import utf16_length
from app.services.post_builder import PostBuilder


def _template() -> TemplateData:
    return TemplateData(
        captured_at=datetime.now(timezone.utc),
        footer=RichFragment(
            text="🙂 ТУСИМ",
            entities=[StoredEntity(type="custom_emoji", offset=0, length=utf16_length("🙂"), custom_emoji_id="42")],
        ),
    )


def _draft(description: str) -> EventDraft:
    now = datetime.now(timezone.utc)
    return EventDraft(
        id="draft-1",
        telegram_user_id=1,
        artist="SALUKI",
        date="21 ноября",
        time="19:00",
        venue_name="Кроп Арена",
        venue_address="ул. 14-я Линия, 84",
        event_url="https://example.com/saluki",
        description=description,
        image_file_id="image-id",
        local_image_path="poster.jpg",
        created_at=now,
        updated_at=now,
    )


def test_user_url_is_linked_in_header_and_tickets():
    url = "https://ticketscloud.com/v1/widgets/common?event=example&token=test-widget&lang=ru"
    draft = _draft("Короткое описание концерта.").model_copy(update={"event_url": url})
    built = PostBuilder().build(draft, _template())
    links = [entity for entity in built.entities if entity.type == "text_link"]

    assert len(links) == 2
    assert {link.url for link in links} == {url}
    assert url not in built.text
    assert "Билеты здесь" in built.text


def test_description_always_ends_with_exclamation_mark():
    builder = PostBuilder()

    assert " Короткое описание концерта!\n\nБилеты" in builder.build(
        _draft("Короткое описание концерта."), _template()
    ).text
    assert " Другой вариант!\n\nБилеты" in builder.build(
        _draft("Другой вариант!?…"), _template()
    ).text


def test_description_change_does_not_change_footer():
    builder = PostBuilder()
    template = _template()
    first = builder.build(_draft("Первый вариант описания."), template)
    second = builder.build(_draft("Совсем другой вариант описания."), template)

    assert first.text.endswith(template.footer.text)
    assert second.text.endswith(template.footer.text)
    first_footer = [entity for entity in first.entities if entity.type == "custom_emoji"]
    second_footer = [entity for entity in second.entities if entity.type == "custom_emoji"]
    assert first_footer[0].custom_emoji_id == second_footer[0].custom_emoji_id == "42"


def test_whole_header_bold_style_adapts_to_artist_length():
    source_header = "X В РОСТОВЕ-НА-ДОНУ!"
    template = _template().model_copy(
        update={
            "source_text": source_header,
            "header": HeaderTemplate(
                style_entities=[StoredEntity(type="bold", offset=0, length=utf16_length(source_header))]
            ),
        }
    )

    built = PostBuilder().build(_draft("Описание."), template)
    bold = next(entity for entity in built.entities if entity.type == "bold")

    assert bold.length == utf16_length("SALUKI В РОСТОВЕ-НА-ДОНУ!")


def test_irkutsk_header_rebases_bold_and_ticket_link_in_utf16():
    source_header = "X В РОСТОВЕ-НА-ДОНУ!"
    template = _template().model_copy(update={
        "source_text": source_header,
        "header": HeaderTemplate(
            style_entities=[StoredEntity(type="bold", offset=0, length=utf16_length(source_header))],
        ),
    })
    draft = _draft("Описание.").model_copy(update={"artist": "🎸 Артист", "city": "Иркутск"})
    built = PostBuilder().build(draft, template)
    bold = next(entity for entity in built.entities if entity.type == "bold")
    header_link = next(entity for entity in built.entities if entity.type == "text_link")
    assert _entity_text(built.text, bold) == "🎸 АРТИСТ В ИРКУТСКЕ!"
    assert _entity_text(built.text, header_link) == "🎸 АРТИСТ В ИРКУТСКЕ!"
    assert header_link.url == draft.event_url


def _entity_text(text, entity):
    raw = text.encode("utf-16-le")
    return raw[entity.offset * 2 : (entity.offset + entity.length) * 2].decode("utf-16-le")


def test_regenerating_manual_caption_preserves_ticket_and_rich_footer():
    draft = _draft("Описание.")
    template = _template()
    template.footer.text = "🙂 ТУСИМ здесь"
    builder = PostBuilder()
    original = builder.build(draft, template).text.replace("21 ноября", "29 ноября")
    manual = builder.parse_manual_caption(original, draft, template)
    assert manual is not None
    built = builder.replace_manual_description(manual, "🎸 Новый вариант.", template)
    assert built.text == original.replace(" Описание!", " 🎸 Новый вариант!")
    links = [entity for entity in built.entities if entity.type == "text_link"]
    assert len(links) == 2
    assert links[1].offset == utf16_length(built.text[:built.text.index("Билеты ") + len("Билеты ")])
    assert links[1].url == draft.event_url
    emoji = next(entity for entity in built.entities if entity.type == "custom_emoji")
    assert emoji.custom_emoji_id == "42" and _entity_text(built.text, emoji) == "🙂"


def test_manual_edit_restores_ticket_link_before_footer_and_keeps_custom_emoji():
    draft = _draft("Описание.")
    template = _template()
    template.tickets.before_link = RichFragment(text="🎟 Билеты ", entities=[
        StoredEntity(type="custom_emoji", offset=0, length=utf16_length("🎟"), custom_emoji_id="43"),
    ])
    template.footer.text = "🙂 Канал здесь"
    channel_url = "https://t.me/example_channel"
    template.footer.entities.append(StoredEntity(
        type="text_link", offset=utf16_length("🙂 Канал "), length=utf16_length("здесь"), url=channel_url,
    ))
    builder = PostBuilder()
    text = builder.build(draft, template).text.replace(" Описание!", " 🎸 Описание после правки.")
    entities = builder.reapply_known_entities(text, draft, template)
    links = [entity for entity in entities if entity.type == "text_link"][1:]
    assert [(entity.url, entity.offset, entity.length) for entity in links] == [
        (draft.event_url, utf16_length(text[:text.index("Билеты здесь") + len("Билеты ")]), utf16_length("здесь")),
        (channel_url, utf16_length(text[:text.index("Канал здесь") + len("Канал ")]), utf16_length("здесь")),
    ]
    assert [_entity_text(text, entity) for entity in links] == ["здесь", "здесь"]
    assert [(entity.custom_emoji_id, _entity_text(text, entity)) for entity in entities if entity.type == "custom_emoji"] == [
        ("43", "🎟"), ("42", "🙂"),
    ]


def test_info_block_gets_plain_labels_and_bold_values_without_custom_emoji():
    custom = StoredEntity(type="custom_emoji", offset=0, length=2, custom_emoji_id="test-marker")
    template = _template().model_copy(update={"event_info": EventInfoTemplate(
        date_prefix=RichFragment(text="🤩 Дата: ", entities=[custom]),
        time_prefix=RichFragment(text="🤩 Время: ", entities=[custom]),
        venue_prefix=RichFragment(text="🤩 ", entities=[custom]),
        address_prefix=RichFragment(text="🤩 ", entities=[custom]),
    )})
    draft = _draft("Описание.").model_copy(update={
        "artist": "🎸 Артист", "time": "18:00", "venue_name": "клуб «Мёд»",
        "venue_address": "ул. Красноармейская, 157",
    })
    built = PostBuilder().build(draft, template)

    assert built.text.splitlines()[2:6] == [
        " Дата: 21 ноября", " Время: 18:00", " Место: клуб «Мёд»",
        " Адрес площадки: ул. Красноармейская, 157",
    ]
    assert [_entity_text(built.text, e) for e in built.entities if e.type == "bold"] == [
        "21 ноября", "18:00", "клуб «Мёд»", "ул. Красноармейская, 157",
    ]
    markers = [e for e in built.entities if e.custom_emoji_id == "test-marker"]
    assert not markers
    assert built.text.endswith(template.footer.text)


def test_each_description_line_has_one_leading_space():
    built = PostBuilder().build(_draft("Первая строка.\nВторая строка."), _template())

    assert "\n\n Первая строка.\n Вторая строка!\n\nБилеты" in built.text


def test_manual_caption_restores_bold_only_in_info_block():
    builder = PostBuilder()
    template = _template()
    draft = _draft("Описание.\nМесто: упоминание в описании")
    built = builder.build(draft, template)
    edited = built.text.replace("19:00", "18:00")
    entities = builder.reapply_known_entities(edited, draft, template)

    assert [_entity_text(edited, e) for e in entities if e.type == "bold"] == [
        "21 ноября", "18:00", "Кроп Арена", "ул. 14-я Линия, 84",
    ]
    footer = next(e for e in entities if e.custom_emoji_id == "42")
    assert _entity_text(edited, footer) == "🙂"
