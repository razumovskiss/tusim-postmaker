from __future__ import annotations

from collections.abc import Iterable

from aiogram.types import MessageEntity

from app.models import RichFragment, StoredEntity


def utf16_length(text: str) -> int:
    """Count Telegram's offset units rather than Python code points."""
    return len(text.encode("utf-16-le")) // 2


def python_index_to_utf16_offset(text: str, index: int) -> int:
    if not 0 <= index <= len(text):
        raise ValueError("Index is outside the text")
    return utf16_length(text[:index])


def utf16_offset_to_python_index(text: str, offset: int) -> int:
    if offset < 0:
        raise ValueError("Offset must not be negative")
    current = 0
    for index, character in enumerate(text):
        if current == offset:
            return index
        current += utf16_length(character)
        if current > offset:
            raise ValueError("Offset splits a UTF-16 character")
    if current == offset:
        return len(text)
    raise ValueError("Offset is outside the text")


def stored_entities(entities: Iterable[MessageEntity] | None) -> list[StoredEntity]:
    return [StoredEntity.model_validate(entity.model_dump(mode="json", exclude_none=True)) for entity in entities or []]


def telegram_entities(entities: Iterable[StoredEntity]) -> list[MessageEntity]:
    return [MessageEntity(**entity.model_dump(exclude_none=True)) for entity in entities]


def fragment_from_range(
    text: str, entities: Iterable[StoredEntity], start: int, end: int, *, preserve_boundary: bool = False,
) -> RichFragment:
    """Copy entities fully contained in a Python-index text range."""
    start_offset = python_index_to_utf16_offset(text, start)
    end_offset = python_index_to_utf16_offset(text, end)
    copied: list[StoredEntity] = []
    for entity in entities:
        entity_end = entity.offset + entity.length
        if entity.offset >= start_offset and entity_end <= end_offset:
            copied.append(entity.model_copy(update={"offset": entity.offset - start_offset}))
        elif preserve_boundary and entity.offset < end_offset and entity_end > start_offset:
            if entity.type not in {"bold", "italic", "underline", "strikethrough", "spoiler"}:
                raise ValueError("Entity crosses a fragment boundary")
            overlap_start = max(start_offset, entity.offset)
            overlap_end = min(end_offset, entity_end)
            copied.append(entity.model_copy(update={
                "offset": overlap_start - start_offset, "length": overlap_end - overlap_start,
            }))
    return RichFragment(text=text[start:end], entities=copied)


def rebase_entities(entities: Iterable[StoredEntity], prefix: str) -> list[StoredEntity]:
    shift = utf16_length(prefix)
    return [entity.model_copy(update={"offset": entity.offset + shift}) for entity in entities]
