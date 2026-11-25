from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


_CITY_PREFIX = re.compile(r"^(?:г(?:ор)?\s*\.\s*|г\s+|город\s+)", re.IGNORECASE)
_STREET_TYPE_ALIASES = {
    "ул": "", "улица": "",
    "пр": "проспект", "пр-т": "проспект", "просп": "проспект", "проспект": "проспект",
    "пр-д": "проезд", "проезд": "проезд", "пер": "переулок", "переулок": "переулок",
    "наб": "набережная", "набережная": "набережная", "б-р": "бульвар", "бул": "бульвар", "бульвар": "бульвар",
    "пл": "площадь", "площадь": "площадь", "ш": "шоссе", "шоссе": "шоссе",
}
_STREET_TYPES = "|".join(re.escape(alias) for alias in sorted(_STREET_TYPE_ALIASES, key=len, reverse=True))
_STREET_MARKER = re.compile(
    rf"(?:^|\s)(?:{_STREET_TYPES})(?:\.|(?=\s|$))", re.IGNORECASE,
)
_STREET_TYPE_PREFIX = re.compile(rf"^(?P<kind>{_STREET_TYPES})-")
_STREET_TYPE_SUFFIX = re.compile(rf"-(?P<kind>{_STREET_TYPES})$")
_ADMIN_AREA = re.compile(
    r"\b(?:район\w*|р[-‐‑–]н|микрорайон\w*|мкр|квартал\w*|округ\w*|область|обл|край|республика"
    r"|жилмассив|жилой\s+массив|жилой\s+комплекс)\b", re.IGNORECASE,
)
_REGION_SUFFIX = re.compile(r"\b(?:область|обл\.?|край|округ|район)(?=\s|$)", re.IGNORECASE)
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
            re.fullmatch(r"[А-ЯЁа-яё]+(?:[ \-‐‑–][А-ЯЁа-яё]+)*", part)
            and normalize_venue_key(part) != normalize_venue_key(venue_name or "")
            and not (_STREET_MARKER.search(part) or _ADMIN_AREA.search(part) or _VENUE_COMPONENT.search(part))
        )

    raw_parts = [part.strip() for part in re.split(r"[,;\n]", address) if part.strip()]
    parts = []
    has_geography = False
    for part in raw_parts:
        street_marker = _STREET_MARKER.search(part)
        landmark = part.casefold().startswith("ориентир:")
        region = _REGION_SUFFIX.search(part)
        if not landmark and region and region.start() and (not street_marker or region.start() < street_marker.start()):
            part = part[region.end():].strip()
            has_geography = True
            street_marker = _STREET_MARKER.search(part)
        if not part or _COUNTRY_OR_POSTCODE.fullmatch(part) or (_ADMIN_AREA.search(part) and not (street_marker or landmark)):
            has_geography = True
            continue
        parts.append(part)
    if parts and (marker := _STREET_MARKER.search(parts[0])) and marker.start():
        prefix, street = parts[0][:marker.start()].strip(), parts[0][marker.start():].strip()
        street_name = parts[0][marker.end():].strip()
        if street_name and not _HOUSE_NUMBER.fullmatch(street_name) and looks_like_city(_CITY_PREFIX.sub("", prefix)):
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


def is_local_address(address: str, city: str, *, venue_name: str | None = None) -> bool:
    parts = parse_address(address, locality=city, venue_name=venue_name)
    return is_complete_address(parts) and all(
        city_key(value) == city_key(city) for value in (*parts.cities, parts.possible_city) if value
    )


def looks_like_address_line(text: str) -> bool:
    return bool(
        _STREET_MARKER.search(text) or _CITY_PREFIX.match(text) or text.casefold().startswith("ориентир:")
        or is_complete_address(parse_address(text))
    )


def same_venue_address(first: str, second: str, city: str) -> bool:
    normalized = []
    for address in (first, second):
        parts = parse_address(address)
        localities = {city_key(value) for value in (*parts.cities, parts.possible_city) if value}
        if parts.street and (not localities or localities == {city_key(city)}):
            address = parts.street
        normalized.append(street_address_key(address))
    return normalized[0] == normalized[1]


def street_address_key(street: str) -> str:
    first, _, rest = street.partition(",")
    first = first.strip()
    key = normalize_venue_key(first)
    if prefix := _STREET_TYPE_PREFIX.match(key):
        parts = (_STREET_TYPE_ALIASES[prefix["kind"]], key[prefix.end():], normalize_venue_key(rest))
    else:
        house = _HOUSE_AT_END.search(first)
        name = normalize_venue_key(first[:house.start()] if house else first)
        if suffix := _STREET_TYPE_SUFFIX.search(name):
            parts = (_STREET_TYPE_ALIASES[suffix["kind"]], name[:suffix.start()],
                     normalize_venue_key(house[0]) if house else "", normalize_venue_key(rest))
        else:
            parts = (key, normalize_venue_key(rest))
    return "-".join(part for part in parts if part)
