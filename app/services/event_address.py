from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


_CITY_PREFIX = re.compile(r"^(?:г(?:ор)?\s*\.\s*|г\s+|город\s+)", re.IGNORECASE)
_STREET_MARKER = re.compile(
    r"(?:^|\s)(?:(?:ул|пер|пр|просп|наб)\.|(?:ул|улица|пер|переулок|проспект|пр-т|проезд|бульвар"
    r"|площадь|наб|набережная|шоссе)(?=\s|$))", re.IGNORECASE,
)
_ADMIN_AREA = re.compile(
    r"\b(?:район\w*|р[-‐‑–]н|микрорайон\w*|мкр|квартал\w*|округ\w*|область|обл|край|республика"
    r"|жилмассив|жилой\s+массив|жилой\s+комплекс)\b", re.IGNORECASE,
)
_VENUE_COMPONENT = re.compile(r"\b(?:дк|клуб|театр|дворец|сцена|зал|этаж\w*|офис\w*|корпус\w*|подъезд\w*)\b", re.IGNORECASE)
_UNIT_MARKER = re.compile(
    r"\b(?:этаж|эт|вход|вх|офис|оф|подъезд|под|помещение|пом|зал|павильон|пав|корпус|корп|кв|строение|стр)"
    r"\b\.?\s*(?:№\s*)?(?=\d|$)", re.IGNORECASE,
)
_HOUSE_NUMBER = re.compile(r"(?:(?:д\.?|дом)\s*)?\d+[а-я]?(?:\s*[/\-]\s*\d+[а-я]?)?", re.IGNORECASE)
_HOUSE_AT_END = re.compile(rf"(?:^|\s){_HOUSE_NUMBER.pattern}$", re.IGNORECASE)
_COUNTRY_OR_POSTCODE = re.compile(r"(?:россия|рф|российская федерация|\d{6})", re.IGNORECASE)


def normalize_venue_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return re.sub(r"[^\wа-я]+", "-", normalized, flags=re.IGNORECASE).strip("-")


def city_key(value: str | None) -> str:
    return normalize_venue_key(city_display_name(value or ""))


def city_display_name(value: str) -> str:
    return _CITY_PREFIX.sub("", unicodedata.normalize("NFKC", value).strip()).strip()


@dataclass(frozen=True)
class AddressParts:
    cities: tuple[str, ...]
    possible_city: str | None
    street: str | None


def parse_address(address: str, *, locality: str | None = None, venue_name: str | None = None) -> AddressParts:
    def looks_like_city(part: str) -> bool:
        return bool(
            re.fullmatch(r"[А-ЯЁа-яё]+(?:[ -][А-ЯЁа-яё]+)*", part)
            and normalize_venue_key(part) != normalize_venue_key(venue_name or "")
            and not (_STREET_MARKER.search(part) or _ADMIN_AREA.search(part) or _VENUE_COMPONENT.search(part))
        )

    raw_parts = [part.strip() for part in address.split(",") if part.strip()]
    parts = [part for part in raw_parts if not _COUNTRY_OR_POSTCODE.fullmatch(part)
             and not (_ADMIN_AREA.search(part) and not (_STREET_MARKER.search(part) or part.casefold().startswith("ориентир:")))]
    has_geography = len(parts) < len(raw_parts)
    if parts and (marker := _STREET_MARKER.search(parts[0])) and marker.start():
        prefix, street = parts[0][:marker.start()].strip(), parts[0][marker.start():].strip()
        if looks_like_city(_CITY_PREFIX.sub("", prefix)):
            parts[:1] = [prefix, street]
    cities = {}
    if locality and city_key(locality) and not _ADMIN_AREA.search(locality):
        cities[city_key(locality)] = locality
    for part in parts:
        key = city_key(part)
        if key and _CITY_PREFIX.match(part):
            cities.setdefault(key, part)
    remaining = [part for part in parts if city_key(part) not in cities]

    candidates = {}
    marked_street = next((index for index, part in enumerate(remaining) if _STREET_MARKER.search(part)), None)
    has_marked_street = marked_street is not None
    if marked_street:
        for index in range(marked_street - 1, -1, -1):
            if looks_like_city(remaining[index]):
                found = remaining.pop(index)
                candidates.setdefault(city_key(found), found)
    if len(remaining) >= 2 and looks_like_city(remaining[0]) and (
        _STREET_MARKER.search(remaining[1])
        or (_HOUSE_AT_END.search(remaining[1]) and not _HOUSE_NUMBER.fullmatch(remaining[1]))
        or (len(remaining) >= 3 and looks_like_city(remaining[1]) and _HOUSE_NUMBER.fullmatch(remaining[2]))
    ):
        found = remaining.pop(0)
        candidates[city_key(found)] = found
    index = len(remaining) - 1
    while index > 0:
        if _UNIT_MARKER.match(remaining[index]):
            index -= 1
            continue
        previous = remaining[index - 1]
        if not (looks_like_city(remaining[index]) and (_HOUSE_AT_END.search(previous) or has_marked_street)):
            break
        found = remaining.pop(index)
        evidence = cities if has_marked_street and _HOUSE_NUMBER.fullmatch(previous) else candidates
        evidence[city_key(found)] = found
        index -= 1
    if len(remaining) == 1 and has_geography and looks_like_city(remaining[0]):
        found = remaining.pop()
        candidates[city_key(found)] = found
    if len(cities.keys() | candidates.keys()) > 1:
        cities.update(candidates)
        candidates.clear()

    street = None
    if any(
        re.search(r"[^\W\d_]", part) and not _HOUSE_NUMBER.fullmatch(part)
        and (not _ADMIN_AREA.search(part) or _STREET_MARKER.search(part) or part.casefold().startswith("ориентир:"))
        for part in remaining
    ):
        street = ", ".join(remaining)
    return AddressParts(tuple(cities.values()), next(iter(candidates.values()), None), street)


def is_complete_address(parts: AddressParts) -> bool:
    if not parts.street:
        return False
    if parts.street.casefold().startswith("ориентир:"):
        words = re.findall(r"[^\W\d_]+", parts.street.partition(":")[2].casefold())
        return len(words) >= 2 and "не знаю" not in " ".join(words)
    previous_street = False
    for part in parts.street.split(","):
        base = _UNIT_MARKER.split(part, maxsplit=1)[0].strip()
        number = _HOUSE_AT_END.search(base)
        name = base[:number.start()].strip() if number else base
        street_name = bool(re.search(r"[^\W\d_]", name)) and (
            bool(_STREET_MARKER.search(name)) or not (_VENUE_COMPONENT.search(name) or _ADMIN_AREA.search(name))
        )
        if number and (street_name or (not name and previous_street)):
            return True
        previous_street = street_name
    return False


def same_venue_address(first: str, second: str, city: str) -> bool:
    normalized = []
    for address in (first, second):
        parts = parse_address(address)
        localities = {city_key(value) for value in (*parts.cities, parts.possible_city) if value}
        if parts.street and (not localities or localities == {city_key(city)}):
            address = parts.street
        normalized.append(re.sub(r"^ул(?:ица)?-", "", normalize_venue_key(address)))
    return normalized[0] == normalized[1]
