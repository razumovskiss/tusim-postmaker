from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

from aiogram.types import MessageEntity

from app.agent.schemas import PROMO_LABEL_RE
from app.db.database import Database
from app.models import (
    EventInfoTemplate,
    HeaderTemplate,
    RichFragment,
    TemplateData,
    TicketsTemplate,
)
from app.services.entities import fragment_from_range, stored_entities
from app.services.event_parser import DATE_RE, TIME_RE
from app.services.post_builder import PostBuilder


class TemplateCaptureError(ValueError):
    pass


class TemplateService:
    def __init__(self, database: Database, template_path: Path) -> None:
        self._database = database
        self._template_path = template_path

    async def load(self) -> TemplateData | None:
        template = await self._database.get_template()
        if template is not None:
            return template
        if self._template_path.exists():
            template = TemplateData.model_validate_json(self._template_path.read_text(encoding="utf-8"))
            await self._database.save_template(template)
            return template
        return None

    async def is_configured(self) -> bool:
        return await self.load() is not None

    async def capture(self, text: str, entities: list[MessageEntity] | None, *, caption_limit: int = 1024) -> TemplateData:
        template = self.parse(text, entities)
        if PostBuilder.minimum_caption_length(template) > caption_limit:
            raise TemplateCaptureError(
                f"Обязательные части шаблона и короткое описание не помещаются в лимит подписи ({caption_limit}).",
            )
        await self.save(template)
        return template

    @staticmethod
    def parse(text: str, entities: list[MessageEntity] | None) -> TemplateData:
        if not text.strip():
            raise TemplateCaptureError("В пересланном посте нет текста или подписи.")
        source_entities = stored_entities(entities)
        line_spans = _line_spans(text)
        nonempty = [line for line in line_spans if line[2].strip()]
        if len(nonempty) < 2:
            raise TemplateCaptureError("В шаблоне должно быть хотя бы заголовок и строка с билетами.")

        header_start, header_end, header_text = nonempty[0]
        tickets = [
            line for line in nonempty[1:]
            if re.fullmatch(
                r"[^\w]*билеты\s*(?:[:—–-]\s*|\s+)(?:(?:можно\s+)?купить\s+)?здесь[^\w]*",
                line[2], re.IGNORECASE,
            )
        ]
        if len(tickets) != 1:
            raise TemplateCaptureError("В шаблоне нужна одна отдельная строка «Билеты здесь».")
        ticket_start, ticket_end, ticket_text = tickets[0]
        link_match = re.search(r"здесь", ticket_text, re.IGNORECASE)
        if link_match is None:  # Kept for type narrowing; the condition above guarantees it.
            raise TemplateCaptureError("Не нашёл слово «здесь» в строке билетов.")

        footer_start = ticket_end
        while footer_start < len(text) and text[footer_start] in "\r\n":
            footer_start += 1
        if PROMO_LABEL_RE.search(text[footer_start:]):
            raise TemplateCaptureError(
                "Пришли обычный пост без промокода, чтобы скидка не попала в общий нижний блок.",
            )
        try:
            footer = fragment_from_range(text, source_entities, footer_start, len(text), preserve_boundary=True)
        except ValueError:
            raise TemplateCaptureError("Граница нижнего блока пересекает неделимую Telegram-сущность.") from None

        city_match = re.search(r"\s+В\s+РОСТОВЕ-НА-ДОНУ!?\s*$", header_text, re.IGNORECASE)
        suffix = header_text[city_match.start() :].rstrip() if city_match else " В РОСТОВЕ-НА-ДОНУ!"
        header_entities = fragment_from_range(text, source_entities, header_start, header_end).entities

        info_lines = [line for line in nonempty[1:] if line[0] < ticket_start]
        date_line = next((line for line in info_lines if DATE_RE.search(line[2])), None)
        time_line = next((line for line in info_lines if TIME_RE.search(line[2])), None)
        used_lines = {date_line, time_line}
        residual = [line for line in info_lines if line not in used_lines]
        venue_line = residual[0] if residual else None
        address_line = residual[1] if len(residual) > 1 else None

        event_info = EventInfoTemplate(
            date_prefix=_prefix_before_match(text, source_entities, date_line, DATE_RE) or RichFragment(text="📅 "),
            time_prefix=_prefix_before_match(text, source_entities, time_line, TIME_RE) or RichFragment(text="🕖 "),
            venue_prefix=_leading_marker(text, source_entities, venue_line) or RichFragment(text="📍 "),
            address_prefix=_leading_marker(text, source_entities, address_line) or RichFragment(text="🏠 "),
        )
        before_link = fragment_from_range(
            text,
            source_entities,
            ticket_start,
            ticket_start + link_match.start(),
        )
        return TemplateData(
            captured_at=datetime.now(timezone.utc),
            header=HeaderTemplate(
                suffix=suffix,
                uppercase_artist=header_text == header_text.upper(),
                style_entities=header_entities,
            ),
            event_info=event_info,
            tickets=TicketsTemplate(
                before_link=before_link,
                link_text=link_match.group(0),
                after_link=ticket_text[link_match.end() :],
            ),
            footer=footer,
            source_text=text,
        )

    async def save(self, template: TemplateData) -> None:
        self._template_path.parent.mkdir(parents=True, exist_ok=True)
        self._template_path.write_text(template.model_dump_json(indent=2), encoding="utf-8")
        await self._database.save_template(template)


def _line_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    cursor = 0
    for raw_line in text.splitlines(keepends=True):
        content = raw_line.rstrip("\r\n")
        spans.append((cursor, cursor + len(content), content))
        cursor += len(raw_line)
    if not spans and text:
        spans.append((0, len(text), text))
    return spans


def _prefix_before_match(
    text: str,
    entities: list,
    line: tuple[int, int, str] | None,
    pattern: re.Pattern[str],
) -> RichFragment | None:
    if line is None:
        return None
    start, _, line_text = line
    match = pattern.search(line_text)
    return fragment_from_range(text, entities, start, start + match.start()) if match else None


def _leading_marker(text: str, entities: list, line: tuple[int, int, str] | None) -> RichFragment | None:
    if line is None:
        return None
    start, _, line_text = line
    match = re.match(r"^[^\wА-Яа-яЁё]*", line_text)
    return fragment_from_range(text, entities, start, start + match.end()) if match and match.end() else None
