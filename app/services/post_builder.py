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


class CaptionTooLongError(ValueError):
    pass


@dataclass(frozen=True)
class BuiltPost:
    text: str
    entities: list[MessageEntity]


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
        city = draft.city.casefold()
        if city == DEFAULT_CITY.casefold():
            suffix = template.header.suffix
        elif city == "иркутск":
            suffix = " В ИРКУТСКЕ!"
        else:
            # Editor assignments can contain arbitrary place names.
            suffix = f" — {draft.city.upper()}!"
        composer.append_fragment(template.header.prefix)
        header_text = f"{artist}{suffix}"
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

    @staticmethod
    def _append_info(composer: _Composer, prefix: RichFragment, value: str) -> None:
        composer.append_fragment(prefix)
        start = composer.append(value)
        if value:
            composer.entities.append(StoredEntity(type="bold", offset=start, length=utf16_length(value)))
        composer.append("\n")

    def reapply_known_entities(self, text: str, draft: EventDraft, template: TemplateData) -> list[MessageEntity]:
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
        ticket_index = text.casefold().rfind(template.tickets.link_text.casefold())
        if ticket_index >= 0:
            entities.append(
                StoredEntity(
                    type="text_link",
                    offset=utf16_length(text[:ticket_index]),
                    length=utf16_length(text[ticket_index : ticket_index + len(template.tickets.link_text)]),
                    url=draft.event_url,
                )
            )
        if template.footer.text and text.endswith(template.footer.text):
            footer_prefix = text[: len(text) - len(template.footer.text)]
            entities.extend(rebase_entities(template.footer.entities, footer_prefix))
        return telegram_entities(sorted(entities, key=lambda entity: (entity.offset, entity.length)))
