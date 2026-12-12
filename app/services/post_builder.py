from __future__ import annotations

from dataclasses import dataclass
import re

from aiogram.types import MessageEntity

from app.agent.schemas import MIN_DESCRIPTION_WORDS
from app.models import DEFAULT_CITY, EventDraft, RichFragment, StoredEntity, TemplateData
from app.services.entities import rebase_entities, telegram_entities, utf16_length
from app.services.event_address import city_display_name, city_key, normalize_venue_key, same_venue_address
from app.services.event_parser import NUMERIC_DATE, PROMO_CODE_RE, WORD_DATE
from app.services.source_events import is_calendar_date, same_event_date


INFO_LABELS = ("Дата", "Время", "Место", "Адрес площадки")
RESCHEDULE_TITLE = "ПЕРЕНОС МЕРОПРИЯТИЯ"
PROMO_PREFIX = "Используй промокод"
DATE_PAIR = re.compile(rf"({WORD_DATE}|{NUMERIC_DATE}) +({WORD_DATE}|{NUMERIC_DATE})", re.IGNORECASE)


def _rescheduled_dates(value: str) -> tuple[str, str] | None:
    pair = DATE_PAIR.fullmatch(value)
    if not pair:
        return None
    old, new = pair.groups()
    if not is_calendar_date(old) or not is_calendar_date(new) or same_event_date(old, new):
        return None
    return old, new


def _info_prefix(label: str) -> RichFragment:
    # The information block is intentionally plain: captured decorative
    # markers (including Telegram custom emoji) do not belong in these lines.
    return RichFragment(text=f" {label}: ")


def _description_with_exclamation(description: str) -> str:
    text = description.strip()
    text = re.sub(r"[.!?…]+$", "", text).rstrip() + "!"
    return "\n".join(f" {line.lstrip()}" if line.strip() else "" for line in text.splitlines())


def _header_suffix(draft: EventDraft, template: TemplateData) -> str:
    city = city_key(draft.city)
    if city == city_key(DEFAULT_CITY):
        return template.header.suffix
    if city == "иркутск":
        return " В ИРКУТСКЕ!"
    # Editor assignments can contain arbitrary place names.
    return f" — {city_display_name(draft.city).upper()}!"


class CaptionTooLongError(ValueError):
    pass


class TicketLineError(ValueError):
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

    def styled(self, text: str, style: str) -> None:
        if text:
            start = self.append(text)
            self.entities.append(StoredEntity(type=style, offset=start, length=utf16_length(text)))


class PostBuilder:
    def __init__(self, caption_limit: int = 1024) -> None:
        self._caption_limit = caption_limit

    @staticmethod
    def minimum_caption_length(template: TemplateData) -> int:
        header = template.header.prefix.text + "А" + template.header.suffix
        info = "\n".join(_info_prefix(label).text + value for label, value in zip(
            INFO_LABELS, ("1 мая", "0:00", "А", "А 1"),
        ))
        description = _description_with_exclamation(" ".join(["а"] * MIN_DESCRIPTION_WORDS))
        tickets = template.tickets.before_link.text + template.tickets.link_text + template.tickets.after_link
        blocks = [header, info, description, tickets]
        if template.footer.text:
            blocks.append(template.footer.text)
        return utf16_length("\n\n".join(blocks))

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

        if draft.previous_date:
            composer.append("\n")
            composer.styled(RESCHEDULE_TITLE, "bold")
        composer.append("\n\n")
        values = (draft.date, draft.time, draft.venue_name, draft.venue_address)
        for label, value in zip(INFO_LABELS, values):
            composer.append_fragment(_info_prefix(label))
            if label == "Дата" and draft.previous_date:
                composer.styled(draft.previous_date, "strikethrough")
                composer.append(" ")
            composer.styled(value, "bold")
            composer.append("\n")
        composer.append("\n")
        composer.append(_description_with_exclamation(draft.description))
        composer.append("\n\n")
        composer.append_fragment(template.tickets.before_link)
        ticket_start = composer.append(template.tickets.link_text)
        composer.entities.append(
            StoredEntity(type="text_link", offset=ticket_start, length=utf16_length(template.tickets.link_text), url=draft.event_url)
        )
        composer.append(template.tickets.after_link)
        if draft.promo_code:
            composer.append(f"\n{PROMO_PREFIX} «{draft.promo_code}»")
        if template.footer.text:
            composer.append("\n\n")
            composer.append_fragment(template.footer)

        if utf16_length(composer.text) > self._caption_limit:
            raise CaptionTooLongError(f"Caption exceeds Telegram's {self._caption_limit}-unit limit")
        entities = sorted(composer.entities, key=lambda entity: (entity.offset, entity.length))
        return BuiltPost(text=composer.text, entities=telegram_entities(entities))

    def parse_manual_caption(self, text: str, draft: EventDraft, template: TemplateData) -> ManualCaption | None:
        try:
            ticket_index, footer_start = self._manual_ticket_layout(text, template)
        except TicketLineError:
            return None
        ticket_line_start = text.rfind("\n", 0, ticket_index) + 1
        if text[ticket_line_start - 2:ticket_line_start] != "\n\n":
            return None
        before_tickets = ticket_line_start - 2
        header, separator, body = text[:before_tickets].partition("\n\n")
        info, info_separator, description = body.partition("\n\n")
        prefix = template.header.prefix.text
        suffix = _header_suffix(draft, template)
        title, _, notice = header.partition("\n")
        if not separator or not info_separator or notice not in ("", RESCHEDULE_TITLE):
            return None
        if not title.startswith(prefix) or not title.endswith(suffix):
            return None
        artist = title.removeprefix(prefix).removesuffix(suffix).strip()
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
        previous_date = None
        if notice:
            dates = _rescheduled_dates(date)
            if not dates:
                return None
            previous_date, date = dates
        promo = re.search(
            rf"\n{PROMO_PREFIX} «({PROMO_CODE_RE.pattern})»(?:\n|$)", text[ticket_index:footer_start],
        )
        facts = {
            "artist": artist, "date": date, "time": time, "venue_name": venue_name,
            "previous_date": previous_date, "promo_code": promo[1] if promo else None,
            "venue_address": venue_address, "description": description.strip(),
        }
        if (normalize_venue_key(artist) != normalize_venue_key(draft.artist)
                or not same_event_date(date, draft.date) or time != draft.time
                or normalize_venue_key(venue_name) != normalize_venue_key(draft.venue_name)
                or not same_venue_address(venue_address, draft.venue_address, draft.city)):
            facts.update(source_description=None, source_fetched_at=None, source_fields=[], age_restriction=None)
        event = draft.model_copy(update=facts)
        return ManualCaption(event, header + separator + info + info_separator, text[before_tickets:])

    def replace_manual_description(self, caption: ManualCaption, description: str, template: TemplateData) -> BuiltPost:
        lead = caption.before_description + _description_with_exclamation(description)
        text = lead + caption.after_description
        if utf16_length(text) > self._caption_limit:
            raise CaptionTooLongError(f"Caption exceeds Telegram's {self._caption_limit}-unit limit")
        entities = self.reapply_known_entities(text, caption.event, template)
        return BuiltPost(text, entities)

    @staticmethod
    def _manual_ticket_layout(text: str, template: TemplateData) -> tuple[int, int]:
        footer_start = len(text)
        footer = template.footer.text
        if footer:
            if not text.endswith(footer):
                raise TicketLineError("Верни нижний блок из шаблона и пришли пост целиком.")
            footer_start -= len(footer)
        tickets = template.tickets
        link = re.escape(tickets.link_text)
        literal = re.compile(
            re.escape(tickets.before_link.text) + link + re.escape(tickets.after_link.rstrip()) + r"[^\S\r\n]*",
            re.IGNORECASE,
        )
        link_word = re.compile(rf"(?<!\w){link}(?!\w)", re.IGNORECASE)
        title_end = text.find("\n")
        cursor = len(text) if title_end < 0 else title_end + 1
        candidates = []
        for raw_line in text[cursor:footer_start].splitlines(keepends=True):
            line = raw_line.rstrip("\r\n")
            if literal.fullmatch(line) or re.match(r"^[^\w]*билет\w*\b", line, re.IGNORECASE):
                candidates.extend(cursor + match.start() for match in link_word.finditer(line))
            cursor += len(raw_line)
        if len(candidates) != 1:
            raise TicketLineError("Оставь перед нижним блоком одну строку с билетами и одним словом «здесь».")
        return candidates[0], footer_start

    def reapply_known_entities(self, text: str, draft: EventDraft, template: TemplateData) -> list[MessageEntity]:
        """Restore entities for a manual caption with a unique ticket link."""
        ticket_index, footer_start = self._manual_ticket_layout(text, template)
        entities: list[StoredEntity] = []
        header_end = text.find("\n")
        if header_end < 0:
            header_end = len(text)
        if header_end:
            entities.append(StoredEntity(type="text_link", offset=0, length=utf16_length(text[:header_end]), url=draft.event_url))
        # Restore value formatting in the information block after manual edits.
        # Stop before the description/footer so their contents stay untouched.
        cursor = header_end + 1
        rescheduled = text.startswith(RESCHEDULE_TITLE + "\n", cursor)
        if rescheduled:
            entities.append(StoredEntity(
                type="bold", offset=utf16_length(text[:cursor]), length=utf16_length(RESCHEDULE_TITLE),
            ))
            cursor += len(RESCHEDULE_TITLE) + 1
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
            if rescheduled and match.group(1) == "Дата":
                dates = _rescheduled_dates(value)
                if not dates:
                    raise TicketLineError("Для переноса укажи разные старую и новую даты через пробел.")
                old, new = dates
                entities.append(StoredEntity(
                    type="strikethrough", offset=utf16_length(text[:value_start]), length=utf16_length(old),
                ))
                value_start += len(value) - len(new)
                value = new
            entities.append(StoredEntity(type="bold", offset=utf16_length(text[:value_start]), length=utf16_length(value)))
            cursor += len(line)
        if template.footer.text:
            entities.extend(rebase_entities(template.footer.entities, text[:footer_start]))
        tickets = template.tickets
        line_start = text.rfind("\n", 0, ticket_index) + 1
        if text[line_start:ticket_index] == tickets.before_link.text:
            entities.extend(rebase_entities(tickets.before_link.entities, text[:line_start]))
        entities.append(
            StoredEntity(
                type="text_link",
                offset=utf16_length(text[:ticket_index]),
                length=utf16_length(text[ticket_index:ticket_index + len(tickets.link_text)]),
                url=draft.event_url,
            )
        )
        return telegram_entities(sorted(entities, key=lambda entity: (entity.offset, entity.length)))
