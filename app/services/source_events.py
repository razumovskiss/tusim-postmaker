from __future__ import annotations

import asyncio
import json
import re
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field


ALLOWED_SOURCE_HOSTS = frozenset({"qtickets.ru", "www.qtickets.ru", "afisha.yandex.ru"})
MAX_PAGE_BYTES = 2_000_000
MONTHS = (
    "", "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
MONTH_PATTERN = "|".join(MONTHS[1:])
RUSSIAN_DATE_RE = re.compile(
    rf"(?P<date>(?:0?[1-9]|[12]\d|3[01])\s+(?:{MONTH_PATTERN})(?:\s+\d{{4}})?)",
    re.IGNORECASE,
)
TIME_RE = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
AGE_RE = re.compile(r"(?<!\d)(0\+|6\+|12\+|16\+|18\+|21\+)(?!\d)")
NUMERIC_FULL_DATE_RE = re.compile(r"(?<!\d)(?P<day>0?[1-9]|[12]\d|3[01])[./-](?P<month>0?[1-9]|1[0-2])[./-](?P<year>\d{4})(?!\d)")
SINGLE_SHOWTIME_RE = re.compile(
    r'\\?"singleShowtime\\?"\s*:\s*\\?"(?P<value>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?)'
)


class SourcePageError(RuntimeError):
    pass


class UnsupportedSourceError(SourcePageError):
    pass


class SourceEvent(BaseModel):
    provider: str
    source_url: str
    title: str | None = None
    artist: str | None = None
    date: str | None = None
    time: str | None = None
    venue_name: str | None = None
    venue_address: str | None = None
    description: str | None = None
    age_restriction: str | None = None
    image_url: str | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def useful_fields(self) -> list[str]:
        names = ("artist", "date", "time", "venue_name", "venue_address", "description", "age_restriction")
        return [name for name in names if getattr(self, name)]


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.json_ld: list[str] = []
        self._in_json_ld = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.casefold(): value or "" for key, value in attrs}
        if tag.casefold() == "meta":
            key = (values.get("property") or values.get("name") or "").casefold()
            if key and values.get("content"):
                self.meta[key] = values["content"].strip()
        if tag.casefold() == "script" and values.get("type", "").casefold() == "application/ld+json":
            self._in_json_ld = True
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.casefold() == "script" and self._in_json_ld:
            self.json_ld.append("".join(self._buffer))
            self._in_json_ld = False
            self._buffer = []


def _validate_source_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    is_qtickets_event = host == "qtickets.events" or host.endswith(".qtickets.events")
    if parsed.scheme.casefold() != "https" or not (host in ALLOWED_SOURCE_HOSTS or is_qtickets_event):
        raise UnsupportedSourceError("Поддерживаются только HTTPS-ссылки QTickets и Яндекс Афиши.")
    if parsed.username or parsed.password or parsed.port not in (None, 443):
        raise UnsupportedSourceError("Недопустимый формат ссылки на событие.")
    return host


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _validate_source_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SourceEventClient:
    def __init__(self, timeout_seconds: float = 12.0) -> None:
        self._timeout_seconds = timeout_seconds

    async def fetch(self, url: str) -> list[SourceEvent]:
        _validate_source_url(url)
        html, final_url = await asyncio.to_thread(self._fetch_html, url)
        events = parse_event_page(final_url, html)
        useful = [event for event in events if event.useful_fields()]
        if not useful:
            raise SourcePageError("Страница не содержит распознаваемых данных события.")
        return useful

    def _fetch_html(self, url: str) -> tuple[str, str]:
        opener = urllib.request.build_opener(_SafeRedirectHandler())
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Encoding": "identity",
                "User-Agent": "TUSIM-Post-Generator/1.1 (+local editorial tool)",
            },
        )
        try:
            with opener.open(request, timeout=self._timeout_seconds) as response:
                final_url = response.geturl()
                _validate_source_url(final_url)
                content_type = response.headers.get_content_type()
                if content_type not in {"text/html", "application/xhtml+xml"}:
                    raise SourcePageError("Источник вернул не HTML-страницу.")
                raw = response.read(MAX_PAGE_BYTES + 1)
                if len(raw) > MAX_PAGE_BYTES:
                    raise SourcePageError("Страница события слишком большая.")
                charset = response.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace"), final_url
        except UnsupportedSourceError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise SourcePageError("Не удалось загрузить страницу события.") from error


def parse_event_page(url: str, html: str) -> list[SourceEvent]:
    host = _validate_source_url(url)
    parser = _PageParser()
    parser.feed(html)
    provider = "yandex_afisha" if host == "afisha.yandex.ru" else "qtickets"
    events = _events_from_json_ld(parser.json_ld, provider, url)
    if events:
        if provider == "yandex_afisha":
            schedule_date, schedule_time = _yandex_schedule(parser.meta, html)
            if schedule_date or schedule_time:
                events = [
                    event.model_copy(update={
                        "date": schedule_date or event.date,
                        "time": schedule_time,
                    })
                    for event in events
                ]
        return _deduplicate(events)
    if provider == "qtickets":
        event = _qtickets_from_meta(parser.meta, url)
        return [event] if event else []
    event = _generic_meta_event(parser.meta, provider, url)
    return [event] if event else []


def _events_from_json_ld(scripts: list[str], provider: str, url: str) -> list[SourceEvent]:
    result: list[SourceEvent] = []
    for raw in scripts:
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        for item in _json_ld_objects(payload):
            kinds = item.get("@type", [])
            if isinstance(kinds, str):
                kinds = [kinds]
            elif not isinstance(kinds, list):
                kinds = []
            if not any(str(kind).casefold().endswith("event") for kind in kinds):
                continue
            start_date, start_time = _format_start(item.get("startDate"))
            location = item.get("location") if isinstance(item.get("location"), dict) else {}
            address = location.get("address") if isinstance(location, dict) else None
            description = _plain_text(item.get("description"))
            result.append(SourceEvent(
                provider=provider,
                source_url=url,
                title=_string(item.get("name")),
                artist=_performer_name(item.get("performer")) or _string(item.get("name")),
                date=start_date,
                time=start_time,
                venue_name=_string(location.get("name")) if isinstance(location, dict) else None,
                venue_address=_address_text(address),
                description=description,
                age_restriction=_string(item.get("typicalAgeRange")) or _find_age(description),
                image_url=_image_url(item.get("image")),
            ))
    return result


def _json_ld_objects(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for value in payload for item in _json_ld_objects(value)]
    if not isinstance(payload, dict):
        return []
    graph = payload.get("@graph")
    if isinstance(graph, list):
        return [item for value in graph for item in _json_ld_objects(value)]
    return [payload]


def _qtickets_from_meta(meta: dict[str, str], url: str) -> SourceEvent | None:
    title = meta.get("og:title") or meta.get("twitter:title")
    if not title:
        return None
    description = _plain_text(meta.get("og:description") or meta.get("description"))
    match = RUSSIAN_DATE_RE.search(title)
    artist: str | None = None
    venue: str | None = None
    date: str | None = None
    if match:
        date = re.sub(r"\s+\d{4}\b", "", match.group("date")).strip()
        before = title[:match.start()].strip(" ,.-")
        after = title[match.end():].strip(" ,.-")
        before = re.sub(r"^Билеты\s+на\s+", "", before, flags=re.IGNORECASE)
        before = re.sub(
            r"^(?:концерт|вечеринку|спектакль|шоу|фестиваль|лекцию|встречу)\s+",
            "",
            before,
            flags=re.IGNORECASE,
        )
        artist = before or None
        venue = re.split(r"\s*\([^)]*\)\s*$", after, maxsplit=1)[0].strip(" ,.-") or None
    time_match = TIME_RE.search(title)
    image = meta.get("og:image")
    return SourceEvent(
        provider="qtickets",
        source_url=url,
        title=title,
        artist=artist,
        date=date,
        time=time_match.group(0) if time_match else None,
        venue_name=venue,
        description=description,
        age_restriction=_find_age(f"{title} {description or ''}"),
        image_url=image,
    )


def _generic_meta_event(meta: dict[str, str], provider: str, url: str) -> SourceEvent | None:
    title = meta.get("og:title") or meta.get("twitter:title")
    description = _plain_text(meta.get("og:description") or meta.get("description"))
    if not title and not description:
        return None
    date_match = RUSSIAN_DATE_RE.search(title or "")
    time_match = TIME_RE.search(title or "")
    return SourceEvent(
        provider=provider,
        source_url=url,
        title=title,
        artist=title,
        date=date_match.group("date") if date_match else None,
        time=time_match.group(0) if time_match else None,
        description=description,
        age_restriction=_find_age(f"{title or ''} {description or ''}"),
        image_url=meta.get("og:image"),
    )


def _format_start(value: Any) -> tuple[str | None, str | None]:
    raw = _string(value)
    if not raw:
        return None, None
    normalized = raw.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None, None
    if parsed.tzinfo is not None:
        # TUSIM is fixed to Rostov-on-Don (UTC+3). JSON-LD from Яндекс uses Z
        # timestamps, but its clock value is not the public showtime; the
        # Yandex-specific schedule parser replaces the time when available.
        parsed = parsed.astimezone(timezone(timedelta(hours=3)))
    date = f"{parsed.day} {MONTHS[parsed.month]}"
    time = parsed.strftime("%H:%M") if "T" in raw else None
    return date, time


def _yandex_schedule(meta: dict[str, str], html: str) -> tuple[str | None, str | None]:
    """Read the selected local session instead of Яндекс's broad JSON-LD range."""
    title = meta.get("og:title") or meta.get("twitter:title") or ""
    date_match = NUMERIC_FULL_DATE_RE.search(title)
    if not date_match:
        return None, None
    day = int(date_match.group("day"))
    month = int(date_match.group("month"))
    year = int(date_match.group("year"))
    iso_date = f"{year:04d}-{month:02d}-{day:02d}"
    showtimes = {
        match.group("value")
        for match in SINGLE_SHOWTIME_RE.finditer(html)
        if match.group("value").startswith(f"{iso_date}T")
    }
    time: str | None = None
    if len(showtimes) == 1:
        time = next(iter(showtimes)).split("T", 1)[1][:5]
    return f"{day} {MONTHS[month]}", time


def _performer_name(value: Any) -> str | None:
    values = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in values:
        name = _string(item.get("name")) if isinstance(item, dict) else _string(item)
        if name and name not in names:
            names.append(name)
    return ", ".join(names) or None


def _address_text(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if not isinstance(value, dict):
        return None
    street = _string(value.get("streetAddress"))
    if street:
        return street
    parts = [_string(value.get(key)) for key in ("addressLocality", "addressRegion", "addressCountry")]
    return ", ".join(part for part in parts if part) or None


def _image_url(value: Any) -> str | None:
    if isinstance(value, list):
        for item in value:
            image = _image_url(item)
            if image:
                return image
        return None
    if isinstance(value, dict):
        return _string(value.get("url") or value.get("contentUrl"))
    return _string(value)


def _plain_text(value: Any) -> str | None:
    text = _string(value)
    if not text:
        return None
    text = re.sub(r"<[^>]+>", " ", unescape(text))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:4_000] or None


def _find_age(value: str | None) -> str | None:
    match = AGE_RE.search(value or "")
    return match.group(1) if match else None


def _string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _deduplicate(events: list[SourceEvent]) -> list[SourceEvent]:
    result: list[SourceEvent] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()
    for event in events:
        key = (event.title, event.date, event.time)
        if key not in seen:
            seen.add(key)
            result.append(event)
    return result
