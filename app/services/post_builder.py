from __future__ import annotations

from dataclasses import dataclass
import re

from aiogram.types import MessageEntity

from app.models import DEFAULT_CITY, EventDraft, RichFragment, StoredEntity, TemplateData
from app.services.entities import rebase_entities, telegram_entities, utf16_length


INFO_LABELS = ("Дата", "Время", "Место", "Адрес площадки")


def _info_prefix(label: str) -> RichFragment:
    # The information block is intentionally plain: captured decorative
    # markers (including Telegram custom emoji) do not belong in these lines.
    return RichFragment(text=f" {label}: ")


def _description_with_exclamation(description: str) -> str:
    text = description.strip()
    text = re.sub(r"[.!?…]+$", "", text).rstrip() + "!"
    return "\n".join(f" {line}" if line else line for line in text.splitlines())


def _header_suffix(draft: EventDraft, template: TemplateData) -> str:
    city = draft.city.casefold()
    if city == DEFAULT_CITY.casefold():
        return template.header.suffix
    if city == "иркутск":
        return " В ИРКУТСКЕ!"
    # Editor assignments can contain arbitrary place names.
    return f" — {draft.city.upper()}!"


class CaptionTooLongError(ValueError):
    pass


@dataclass(frozen=True)
class BuiltPost:
    text: str
    entities: list[MessageEntity]


@dataclass(frozen=True)
class ManualCaption:
    event: EventDraft
    before_description: str
    after_description: str


class _Composer:
    def __init__(self) -> None:
        self.text = ""
        self.entities: list[StoredEntity] = []

    def append(self, value: str, entities: list[StoredEntity] | None = None) -> int:
        start = utf16_length(self.text)
        self.entities.extend(rebase_entities(entities or [], self.text))
        self.text += value
        return start

    def append_fragment(self, fragment: RichFragment) -> int:
        return self.append(fragment.text, fragment.entities)


class PostBuilder:
    def __init__(self, caption_limit: int = 1024) -> None:
        self._caption_limit = caption_limit

    def build(self, draft: EventDraft, template: TemplateData) -> BuiltPost:
        composer = _Composer()
        artist = draft.artist.upper() if template.header.uppercase_artist else draft.artist
        composer.append_fragment(template.header.prefix)
        header_text = f"{artist}{_header_suffix(draft, template)}"
        header_start = composer.append(header_text)
        composer.entities.append(
            StoredEntity(type="text_link", offset=header_start, length=utf16_length(header_text), url=draft.event_url)
        )
        source_header = template.source_text.splitlines()[0] if template.source_text.splitlines() else ""
        source_header_length = utf16_length(source_header)
        for entity in template.header.style_entities:
            # Only whole-header formatting can be safely transferred to a title
            # with a different artist or city. The dynamic link is applied above.
            if entity.type != "text_link" and entity.offset == 0 and entity.length == source_header_length:
                composer.entities.append(
                    entity.model_copy(update={"offset": header_start, "length": utf16_length(header_text)})
                )

        composer.append("\n\n")
        values = (draft.date, draft.time, draft.venue_name, draft.venue_address)
        for label, value in zip(INFO_LABELS, values):
            self._append_info(composer, _info_prefix(label), value)
        composer.append("\n")
        composer.append(_description_with_exclamation(draft.description))
        composer.append("\n\n")
        composer.append_fragment(template.tickets.before_link)
        ticket_start = composer.append(template.tickets.link_text)
        composer.entities.append(
            StoredEntity(type="text_link", offset=ticket_start, length=utf16_length(template.tickets.link_text), url=draft.event_url)
        )
        composer.append(template.tickets.after_link)
        if template.footer.text:
            composer.append("\n\n")
            composer.append_fragment(template.footer)

        if utf16_length(composer.text) > self._caption_limit:
            raise CaptionTooLongError(f"Caption exceeds Telegram's {self._caption_limit}-unit limit")
        entities = sorted(composer.entities, key=lambda entity: (entity.offset, entity.length))
        return BuiltPost(text=composer.text, entities=telegram_entities(entities))

    def parse_manual_caption(self, text: str, draft: EventDraft, template: TemplateData) -> ManualCaption | None:
        # Require the template's section boundaries before replacing any copy.
        tickets = template.tickets
        tail = f"\n\n{tickets.before_link.text}{tickets.link_text}{tickets.after_link}"
        if template.footer.text:
            tail += "\n\n" + template.footer.text
        tail = tail.rstrip()
        if not text.endswith(tail):
            return None
        header, separator, body = text[:-len(tail)].partition("\n\n")
        info, info_separator, description = body.partition("\n\n")
        prefix = template.header.prefix.text
        suffix = _header_suffix(draft, template)
        if not separator or not info_separator or "\n" in header:
            return None
        if not header.startswith(prefix) or not header.endswith(suffix):
            return None
        artist = header.removeprefix(prefix).removesuffix(suffix).strip()
        description_lines = description.splitlines()
        if not artist or not description_lines or any(not line.strip() for line in description_lines):
            return None

        lines = info.splitlines()
        if len(lines) != len(INFO_LABELS):
            return None
        values = []
        for label, line in zip(INFO_LABELS, lines):
            field, colon, value = line.partition(":")
            if field.strip() != label or not colon or not value.strip():
                return None
            values.append(value.strip())
        date, time, venue_name, venue_address = values
        event = draft.model_copy(update={
            "artist": artist, "date": date, "time": time, "venue_name": venue_name,
            "venue_address": venue_address, "description": description.strip(),
        })
        return ManualCaption(event, header + separator + info + info_separator, tail)

    def replace_manual_description(self, caption: ManualCaption, description: str, template: TemplateData) -> BuiltPost:
        lead = caption.before_description + _description_with_exclamation(description)
        text = lead + caption.after_description
        if utf16_length(text) > self._caption_limit:
            raise CaptionTooLongError(f"Caption exceeds Telegram's {self._caption_limit}-unit limit")
        ticket_index = len(lead + "\n\n" + template.tickets.before_link.text)
        entities = self.reapply_known_entities(text, caption.event, template, ticket_index=ticket_index)
        return BuiltPost(text, entities)

    @staticmethod
    def _append_info(composer: _Composer, prefix: RichFragment, value: str) -> None:
        composer.append_fragment(prefix)
        start = composer.append(value)
        if value:
            composer.entities.append(StoredEntity(type="bold", offset=start, length=utf16_length(value)))
        composer.append("\n")

    def reapply_known_entities(
        self, text: str, draft: EventDraft, template: TemplateData, *, ticket_index: int | None = None,
    ) -> list[MessageEntity]:
        """Best-effort formatting after a user replaces the entire caption manually."""
        entities: list[StoredEntity] = []
        header_end = text.find("\n")
        if header_end < 0:
            header_end = len(text)
        if header_end:
            entities.append(StoredEntity(type="text_link", offset=0, length=utf16_length(text[:header_end]), url=draft.event_url))
        # Restore value formatting in the information block after manual edits.
        # Stop before the description/footer so their contents stay untouched.
        cursor = header_end + 1
        info_started = False
        for line in text[cursor:].splitlines(keepends=True):
            content = line.rstrip("\r\n")
            if not content.strip() and not info_started:
                cursor += len(line)
                continue
            match = re.match(r"^\W*(Дата|Время|Место|Адрес площадки):\s*(\S.*)$", content)
            if not match:
                break
            info_started = True
            value_start = cursor + match.start(2)
            value = match.group(2).rstrip()
            entities.append(StoredEntity(type="bold", offset=utf16_length(text[:value_start]), length=utf16_length(value)))
            cursor += len(line)
        footer_start = len(text)
        if template.footer.text and text.endswith(template.footer.text):
            footer_start -= len(template.footer.text)
            entities.extend(rebase_entities(template.footer.entities, text[:footer_start]))
        tickets = template.tickets
        if ticket_index is None:
            before = re.escape(tickets.before_link.text)
            link = re.escape(tickets.link_text)
            after = re.escape(tickets.after_link.rstrip())
            pattern = re.compile(
                rf"^{before}(?P<link>{link}){after}[^\S\r\n]*\r?$",
                re.MULTILINE | re.IGNORECASE,
            )
            ticket_lines = list(pattern.finditer(text, header_end + 1, footer_start))
            if not ticket_lines:
                # Manual edits can change the decoration of the ticket line.
                pattern = re.compile(
                    rf"^[^\w\r\n]*билет\w*\b[^\w\r\n]*(?P<link>{link})[^\w\r\n]*\r?$",
                    re.MULTILINE | re.IGNORECASE,
                )
                ticket_lines = list(pattern.finditer(text, header_end + 1, footer_start))
            if len(ticket_lines) == 1:
                ticket_index = ticket_lines[0].start("link")
        if ticket_index is not None and header_end < ticket_index < footer_start:
            line_start = text.rfind("\n", 0, ticket_index) + 1
            if text[line_start:ticket_index] == tickets.before_link.text:
                entities.extend(rebase_entities(tickets.before_link.entities, text[:line_start]))
            entities.append(
                StoredEntity(
                    type="text_link",
                    offset=utf16_length(text[:ticket_index]),
                    length=utf16_length(text[ticket_index : ticket_index + len(template.tickets.link_text)]),
                    url=draft.event_url,
                )
            )
        return telegram_entities(sorted(entities, key=lambda entity: (entity.offset, entity.length)))
