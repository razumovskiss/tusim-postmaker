from __future__ import annotations

import asyncio
import json
import re
import socket
import ssl
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException, IncompleteRead
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiohttp
from pydantic import BaseModel, Field

from app.services.event_address import city_key, is_complete_address, normalize_venue_key, parse_address, street_address_key


AFISHA_HOSTS = {"afisha.ru", "www.afisha.ru"}
QTICKETS_HOSTS = frozenset({"qtickets.ru", "www.qtickets.ru", "qtickets.events"})
ALLOWED_SOURCE_HOSTS = frozenset({*QTICKETS_HOSTS, "afisha.yandex.ru", "ticketscloud.com", *AFISHA_HOSTS})
MAX_PAGE_BYTES = 2_000_000
BLOCKED_SESSION_STATUSES = frozenset({"eventcancelled", "eventpostponed", "conflicting"})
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
COLON_CLOCK_TOKEN_RE = re.compile(r"(?<![\d.])\d{1,2}:\d+")
QTICKETS_DOORS = (
    r"(?:открытие\s+дверей|двери(?:\s+(?:открываются|откроются))?|"
    r"сбор(?:\s+гостей)?|вход(?:\s+(?:открывается|откроется))?)"
)
QTICKETS_LABELED_DOOR_CLOCK = (
    rf"\b{QTICKETS_DOORS}\s*[:—–-]?\s*(?:(?:в|с)\s+)?{COLON_CLOCK_TOKEN_RE.pattern}"
    rf"(?:[ \t]*(?:до\b|[-–—])[ \t]*{COLON_CLOCK_TOKEN_RE.pattern})?"
)
QTICKETS_DOORS_BEFORE_TIME = re.compile(
    rf"\(\s*{QTICKETS_LABELED_DOOR_CLOCK}\s*\)|{QTICKETS_LABELED_DOOR_CLOCK}", re.IGNORECASE,
)
QTICKETS_DOORS_AFTER_TIME = re.compile(
    rf"(?P<showtime>(?:\b(?:в|с)\s+)?(?P<clock>{TIME_RE.pattern}))(?:[ \t]*\([ \t]*{QTICKETS_DOORS}"
    rf"(?:\s+(?:(?:в|с)\s+)?(?P<entry>{TIME_RE.pattern}))?[ \t]*\)|"
    rf"(?:[ \t]*[—–,:-][ \t]*|[ \t]+){QTICKETS_DOORS}(?=[ \t]*(?:$|[,;)]|[—–-]\s)))",
    re.IGNORECASE,
)
QTICKETS_JOINT_DATES = re.compile(
    rf"(?<!\d)(?:(?:0?[1-9]|[12]\d|3[01])\s*(?:[,–—-]|\b(?:и|или)\b)\s*)+{RUSSIAN_DATE_RE.pattern}",
    re.IGNORECASE,
)
QTICKETS_TITLE_CLOCK = re.compile(
    rf"(?:\b(?:{QTICKETS_DOORS}|начало(?:\s+концерта)?|старт)\s*[:—–-]?\s*)?"
    rf"(?:\b(?:в|с)\s+)?{COLON_CLOCK_TOKEN_RE.pattern}", re.IGNORECASE,
)
QTICKETS_CITY_WORD = r"[А-ЯЁ][а-яёА-ЯЁ]+"
QTICKETS_CITY_SUFFIX = re.compile(
    rf"\s\((?P<city>{QTICKETS_CITY_WORD}(?:[ -](?:(?:на|у|под)-)?{QTICKETS_CITY_WORD})*)\)$"
)
QTICKETS_ANNOTATION = re.compile(
    rf"\b(?:{QTICKETS_DOORS}|начало|зал|сцена|балкон|партер|билеты|аншлаг|распродано|отмен\w*|перен[оеё]с\w*)\b",
    re.IGNORECASE,
)
AGE_RE = re.compile(r"(?<!\d)(0\+|6\+|12\+|16\+|18\+|21\+)(?!\d)")
NUMERIC_FULL_DATE_RE = re.compile(r"(?<!\d)(?P<day>0?[1-9]|[12]\d|3[01])[./-](?P<month>0?[1-9]|1[0-2])[./-](?P<year>\d{4})(?!\d)")
YANDEX_WORD_DATE_RE = re.compile(
    rf"(?<!\w)(?P<day>0?[1-9]|[12]\d|3[01])\s+(?P<month>{MONTH_PATTERN})(?:\s+(?P<year>\d{{4}}))?(?!\w)",
    re.IGNORECASE,
)
SINGLE_SHOWTIME_RE = re.compile(
    r'\\?"singleShowtime\\?"\s*:\s*\\?"(?P<value>\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}'
    r'(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)\\?"'
)


class SourcePageError(RuntimeError):
    pass


class SourceFetchError(SourcePageError):
    """A safe category for the editor, without exception text or the request URL."""

    def __init__(self, reason: str) -> None:
        super().__init__("Не удалось загрузить страницу события.")
        safe = re.fullmatch(r"timeout|dns|tls|connection|http_[1-5][0-9]{2}|incomplete|size|content_type|encoding", reason)
        self.reason = reason if safe else "network"


def _network_failure(error: Exception) -> tuple[str, bool]:
    """Return the diagnostic category and whether a fresh GET may help."""
    if isinstance(error, urllib.error.HTTPError):
        return f"http_{error.code}", False
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, TimeoutError):
        return "timeout", True
    if isinstance(cause, ConnectionError):
        return "connection", isinstance(cause, (ConnectionResetError, ConnectionAbortedError))
    if isinstance(cause, socket.gaierror):
        return "dns", False
    if isinstance(cause, ssl.SSLError):
        return "tls", False
    if isinstance(cause, IncompleteRead):
        return "incomplete", False
    if isinstance(cause, (LookupError, UnicodeError)):
        return "encoding", False
    return "network", False


class UnsupportedSourceError(SourcePageError):
    pass


class SourceSessionUnavailable(SourcePageError):
    def __init__(self, alternatives: list[SourceEvent]) -> None:
        super().__init__("Сеанс из ссылки не найден в расписании Афиши.ру.")
        self.alternatives = alternatives


class SourceEvent(BaseModel):
    provider: str
    source_url: str
    title: str | None = None
    artist: str | None = None
    date: str | None = None
    date_year: int | None = None
    time: str | None = None
    time_needs_confirmation: bool = False
    event_status: str | None = None
    session_key: tuple[str, ...] | None = None
    venue_city: str | None = None
    venue_city_candidate: str | None = None
    venue_city_conflicts: tuple[str, ...] = ()
    venue_name: str | None = None
    venue_address: str | None = None
    description: str | None = None
    age_restriction: str | None = None
    image_url: str | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    def useful_fields(self) -> list[str]:
        names = ("artist", "date", "time", "time_needs_confirmation", "venue_name", "venue_city", "venue_city_candidate",
                 "venue_city_conflicts", "event_status",
                 "venue_address", "description", "age_restriction")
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
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").casefold()
        port = parsed.port
    except ValueError:
        raise UnsupportedSourceError("Недопустимый формат ссылки на событие.") from None
    if parsed.scheme.casefold() != "https" or not (host in ALLOWED_SOURCE_HOSTS or host.endswith(".qtickets.events")):
        raise UnsupportedSourceError("Поддерживаются HTTPS-ссылки QTickets, Яндекс Афиши, Афиши.ру и Ticketscloud.")
    if parsed.username is not None or parsed.password is not None or port not in (None, 443):
        raise UnsupportedSourceError("Недопустимый формат ссылки на событие.")
    if host == "ticketscloud.com" and parsed.path.rstrip("/") != "/v1/widgets/common":
        raise UnsupportedSourceError("Нужна ссылка на виджет события Ticketscloud.")
    return host


def is_supported_source_url(url: str) -> bool:
    try:
        _validate_source_url(url)
    except UnsupportedSourceError:
        return False
    return True


def is_qtickets_url(url: str) -> bool:
    try:
        host = _validate_source_url(url)
    except UnsupportedSourceError:
        return False
    return host in QTICKETS_HOSTS or host.endswith(".qtickets.events")


def is_event_source_url(url: str) -> bool:
    try:
        host = _validate_source_url(url)
    except UnsupportedSourceError:
        return False
    path = [part for part in urlparse(url).path.split("/") if part]
    if host == "ticketscloud.com":
        params = parse_qs(urlparse(url).query)
        return bool((params.get("event") or params.get("e")) and params.get("token"))
    if host == "afisha.yandex.ru" or host in AFISHA_HOSTS:
        return len(path) >= 2 and (path[0] in {"event", "concert", "music", "performance", "show", "festival"}
                                  or len(path) >= 3 and path[1] in {"concert", "music", "performance", "show", "festival", "event"})
    if len(path) == 2 and path[0] == "event":
        return True
    return host.endswith("qtickets.events") and len(path) == 1 and bool(re.fullmatch(r"\d+(?:-[^/]+)?", path[0]))


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _validate_source_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class SourceEventClient:
    def __init__(self, timeout_seconds: float = 12.0) -> None:
        self._timeout_seconds = timeout_seconds

    async def fetch(self, url: str) -> list[SourceEvent]:
        host = _validate_source_url(url)
        if host == "ticketscloud.com":
            events = await self._fetch_widget(url)
        else:
            # urllib's socket timeout applies per operation. Also cap the
            # editor's overall wait for both QTickets requests together.
            timeout = self._timeout_seconds if is_qtickets_url(url) else None
            try:
                html, final_url = await asyncio.wait_for(asyncio.to_thread(self._fetch_html, url), timeout)
            except TimeoutError:
                raise SourceFetchError("timeout") from None
            events = parse_event_page(final_url, html, requested_url=url)
            for event in events:
                event.source_url = url
        useful = [event for event in events if event.useful_fields()]
        if not useful:
            raise SourcePageError("Страница не содержит распознаваемых данных события.")
        return useful

    def _fetch_html(self, url: str) -> tuple[str, str]:
        # A QTickets connection may time out during the handshake or while
        # reading the body. A retry must start from the original link and
        # discard the previous response, including any redirects.
        qtickets = is_qtickets_url(url)
        deadline = monotonic() + self._timeout_seconds
        timeout = self._timeout_seconds / 2 if qtickets else self._timeout_seconds
        for attempt in range(2):
            try:
                return self._fetch_html_once(url, timeout)
            except (OSError, HTTPException, LookupError, UnicodeError) as error:
                reason, transient = _network_failure(error)
                if attempt or not qtickets or not transient:
                    break
                timeout = deadline - monotonic()
                if timeout <= 0:
                    break
        raise SourceFetchError(reason)

    @staticmethod
    def _fetch_html_once(url: str, timeout: float) -> tuple[str, str]:
        opener = urllib.request.build_opener(_SafeRedirectHandler())
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "*/*" if urlparse(url).hostname in AFISHA_HOSTS else "text/html,application/xhtml+xml",
                "Accept-Encoding": "identity",
                "User-Agent": "TUSIM-Post-Generator/1.1 (+local editorial tool)",
            },
        )
        with opener.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            _validate_source_url(final_url)
            if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                raise SourceFetchError("content_type")
            raw = response.read(MAX_PAGE_BYTES + 1)
            if len(raw) > MAX_PAGE_BYTES:
                raise SourceFetchError("size")
            # A capped urllib read can return at EOF before consuming the declared body length.
            if response.length:
                raise SourceFetchError("incomplete")
            charset = response.headers.get_content_charset() or "utf-8"
            try:
                return raw.decode(charset, errors="replace"), final_url
            except (LookupError, ValueError):
                raise SourceFetchError("encoding") from None

    async def _fetch_widget(self, url: str) -> list[SourceEvent]:
        params = parse_qs(urlparse(url).query)
        ids = params.get("event", params.get("e", []))
        tokens = params.get("token", [])
        if len(ids) != 1 or len(tokens) != 1:
            raise SourcePageError("В ссылке Ticketscloud не указан виджет одного события.")
        event_id, token = ids[0], tokens[0]
        if not re.fullmatch(r"[a-fA-F0-9]{24}", event_id) or not re.fullmatch(r"[A-Za-z0-9._-]+", token):
            raise SourcePageError("Некорректная ссылка на виджет Ticketscloud.")
        timeout = aiohttp.ClientTimeout(total=self._timeout_seconds)
        try:
            async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
                async with session.post(
                    "https://ticketscloud.com/v1/services/widget", json={"event": event_id},
                    headers={"Authorization": "token " + token, "Accept-Encoding": "identity"},
                    allow_redirects=False,
                ) as response:
                    if response.status != 200 or response.content_type != "application/json":
                        raise SourcePageError("Виджет Ticketscloud недоступен.")
                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(body) + len(chunk) > MAX_PAGE_BYTES:
                            raise SourcePageError("Ответ виджета слишком большой.")
                        body.extend(chunk)
            payload = json.loads(body)
        except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
            raise SourcePageError("Не удалось прочитать данные Ticketscloud.") from None
        return _ticketscloud_event(payload, event_id, url)


def _ticketscloud_event(payload: Any, event_id: str, url: str) -> list[SourceEvent]:
    event = payload.get("event") if isinstance(payload, dict) else None
    if not isinstance(event, dict) or event.get("id") != event_id:
        return []
    title = event.get("title")
    if not isinstance(title, dict) or not isinstance(title.get("text"), str):
        return []
    venue = payload.get("venue")
    venue = venue if isinstance(venue, dict) else {}
    address = venue.get("address")
    if isinstance(address, str):
        address = _plain_text(address)
    venue_name = _plain_text(venue.get("name"))
    lifetime = event.get("lifetime")
    start = lifetime.get("start") if isinstance(lifetime, dict) else None
    date = time = year = None
    parsed_start = _parse_start(start)
    has_time = parsed_start is not None and parsed_start[1]
    unreadable_start = bool(_string(start)) and parsed_start is None
    if parsed_start and not has_time:
        day = parsed_start[0].date()
        date, year = f"{day.day} {MONTHS[day.month]}", day.year
    elif parsed_start and isinstance(payload.get("tz"), str):
        try:
            instant = parsed_start[0]
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
            local = instant.astimezone(ZoneInfo(payload["tz"]))
            date, time = f"{local.day} {MONTHS[local.month]}", local.strftime("%H:%M")
            year = local.year
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            pass
    name = _plain_text(title["text"])
    age = _string(event.get("age_rating"))
    return [SourceEvent(
        provider="ticketscloud", source_url=url, title=name, artist=name, date=date, date_year=year, time=time,
        time_needs_confirmation=(has_time or unreadable_start) and time is None,
        venue_name=venue_name,
        description=_plain_text(title.get("desc")), age_restriction=_find_age(f"{age}+") if age else None,
        **_address_fields(address, venue_name),
    )]


def parse_event_page(url: str, html: str, *, requested_url: str | None = None) -> list[SourceEvent]:
    host = _validate_source_url(url)
    original = urlparse(requested_url or url)
    selector = None
    if original.hostname in AFISHA_HOSTS:
        selector = parse_qs(original.query, keep_blank_values=True).get("priorityDates")
    if selector is not None and host not in AFISHA_HOSTS:
        raise SourceSessionUnavailable([])
    parser = _PageParser()
    parser.feed(html)
    if host in AFISHA_HOSTS:
        return _afisha_sessions(url, html, list(_json_ld_events(parser.json_ld)), selector=selector)
    if host == "ticketscloud.com":
        # Its HTML is a launcher; event facts are returned by the widget API.
        return []
    if host == "afisha.yandex.ru":
        return _yandex_events(parser, html, url)
    events = _qtickets_sessions(parser.json_ld, url)
    event = _qtickets_from_meta(parser.meta, url)
    if len(events) == 1 and event:
        events = [_merge_qtickets_metadata(events[0], event)]
    if events:
        return [_qtickets_display_name(item) for item in _deduplicate(events)]
    return [_qtickets_display_name(event, metadata_only=True)] if event else []


def _qtickets_display_name(event: SourceEvent, *, metadata_only: bool = False) -> SourceEvent:
    # Only shorten the title fallback after matching records and their statuses.
    # A separate performer, a tour title or a different city must stay intact.
    if not event.artist or "|" not in event.artist or (not metadata_only and event.artist != event.title):
        return event
    city_form = {"ростов-на-дону": "Ростове-на-Дону", "иркутск": "Иркутске"}.get(city_key(event.venue_city))
    artist, _, subtitle = event.artist.rpartition("|")
    if city_form and artist.strip() and re.fullmatch(
        rf"(?:большой\s+)?сольный\s+концерт\s+в\s+{re.escape(city_form)}!?", subtitle.strip(), re.IGNORECASE,
    ):
        return event.model_copy(update={"artist": artist.strip()})
    return event


def _merge_qtickets_metadata(structured: SourceEvent, metadata: SourceEvent) -> SourceEvent:
    date_conflict = bool(
        structured.date and metadata.date
        and not same_event_date(structured.date, metadata.date,
                                known_year=structured.date_year, other_year=metadata.date_year)
    )
    venue_conflict = bool(
        structured.venue_name and metadata.venue_name
        and normalize_venue_key(structured.venue_name) != normalize_venue_key(metadata.venue_name)
    )
    artist_conflict = bool(
        structured.artist and metadata.artist
        and normalize_venue_key(structured.artist) != normalize_venue_key(metadata.artist)
    )
    clock_conflict = structured.time and metadata.time and structured.time != metadata.time
    city_conflict = metadata.venue_city and not _compatible_session_places(structured, metadata)
    if date_conflict or clock_conflict or venue_conflict or city_conflict or artist_conflict:
        # These can be distinct sessions. Preserve the structured record and
        # request the clock if the only published time belongs to the other one.
        if not structured.time and (metadata.time or metadata.time_needs_confirmation):
            return structured.model_copy(update={"time_needs_confirmation": True})
        return structured

    fallback = {
        field: getattr(metadata, field)
        for field in ("title", "artist", "venue_name", "description", "age_restriction", "image_url")
        if getattr(structured, field) is None and getattr(metadata, field) is not None
    }
    if metadata.venue_city:
        fallback.update(venue_city=structured.venue_city or metadata.venue_city, venue_city_candidate=None)
    if not structured.date and metadata.date:
        fallback.update(date=metadata.date, date_year=metadata.date_year)
    if not structured.time and not structured.time_needs_confirmation:
        if metadata.time and metadata.date:
            fallback["time"] = metadata.time
        elif metadata.time or metadata.time_needs_confirmation:
            fallback["time_needs_confirmation"] = True
    return structured.model_copy(update=fallback)


@dataclass(frozen=True)
class _QticketsVersion:
    event: SourceEvent
    identity: str | None
    instant: datetime | None
    local_clock: datetime | None


def _qtickets_sessions(scripts: list[str], url: str) -> list[SourceEvent]:
    versions: list[_QticketsVersion] = []
    sessions: dict[int, list[int]] = {}
    named: list[tuple[int, tuple[object, ...]]] = []
    sparse: list[int] = []
    for item in _json_ld_events(scripts):
        event = _json_ld_event(item, "qtickets", url)
        if not event.useful_fields():
            continue
        raw_start = _parse_start(item.get("startDate"))
        start = (event.date_year, event.date, event.time) if event.time else raw_start
        artist = normalize_venue_key(event.artist or "")
        venue = normalize_venue_key(event.venue_name or "")
        identity = _string(item.get("@id"))
        location = item.get("location")
        zone = _event_timezone(location if isinstance(location, dict) else {}, item)
        version = _QticketsVersion(
            event, identity, raw_start[0] if raw_start and raw_start[1] else None,
            _local_slot(item.get("startDate"), utc_zone=zone, require_local_time=True) if identity else None,
        )
        index = len(versions)
        versions.append(version)
        if start and artist and venue:
            named.append((index, (start, artist, venue)))
        else:
            sparse.append(index)

    named_by_id: dict[str, list[tuple[int, _QticketsVersion]]] = {}
    named_by_slot: dict[tuple[object, ...], list[int]] = {}
    named_by_instant: dict[tuple[datetime, str, str, str], list[tuple[int, _QticketsVersion]]] = {}
    ambiguous: set[int] = set()
    # Match records with IDs first so one without an ID cannot join two explicit sessions.
    for index, slot in sorted(named, key=lambda entry: (
        not versions[entry[0]].identity, versions[entry[0]].event.time is None,
    )):
        version = versions[index]
        matching = {key for key, peer in named_by_id.get(version.identity or "", [])
                    if _compatible_qtickets_version(version, peer)}
        fallback = named_by_slot.setdefault(slot, [])
        strong_identity = _strong_session_identity(version.event, version.instant)
        if not matching and strong_identity:
            matching = {key for key, peer in named_by_instant.get(strong_identity, [])
                        if (not version.identity or not peer.identity)
                        and _compatible_session_places(version.event, peer.event)}
        if not matching:
            matching = {key for key in fallback if all(
                (not version.identity or not versions[other].identity or version.identity == versions[other].identity)
                and not _different_instants(version.instant, versions[other].instant) for other in sessions[key]
            )}
        key = next(iter(matching)) if len(matching) == 1 else index
        if len(matching) > 1:
            if version.event.event_status not in (None, "eventscheduled"):
                ambiguous.update(matching)
            elif not version.identity:
                continue
        sessions.setdefault(key, []).append(index)
        if key not in fallback:
            fallback.append(key)
        if version.identity and version.instant:
            named_by_id.setdefault(version.identity, []).append((key, version))
        if strong_identity:
            named_by_instant.setdefault(strong_identity, []).append((key, version))

    sparse_by_id: dict[str, list[int]] = {}
    # Establish named locations before matching sparse versions to them.
    for index in sorted(sparse, key=lambda index: -_qtickets_identity_fields(versions[index].event)):
        version = versions[index]
        key = index
        if version.identity and version.instant:
            named = named_by_id.get(version.identity, [])
            sparse_keys = sparse_by_id.setdefault(version.identity, [])
            matches = {peer_key for peer_key, peer in named if _compatible_qtickets_version(version, peer)}
            if not matches:
                matches = {peer_key for peer_key in sparse_keys if all(
                    _compatible_qtickets_version(version, versions[other]) for other in sessions[peer_key]
                )}
            if len(matches) == 1:
                key = matches.pop()
            else:
                if matches and version.event.event_status not in (None, "eventscheduled"):
                    ambiguous.update(matches)
                sparse_keys.append(key)
        sessions.setdefault(key, []).append(index)
    return [event.model_copy(update={"event_status": "conflicting"}) if key in ambiguous else event
            for key, group in sorted(sessions.items(), key=lambda entry: min(entry[1]))
            for event in _merge_session_addresses([versions[index].event for index in sorted(group)])]


def _compatible_qtickets_version(first: _QticketsVersion, second: _QticketsVersion) -> bool:
    if first.instant is None or second.instant is None:
        return False
    if first.instant.utcoffset() is not None and second.instant.utcoffset() is not None:
        same_slot = first.instant == second.instant
    else:
        same_slot = first.local_clock is not None and first.local_clock == second.local_clock
    if not same_slot:
        return False
    event, peer = first.event, second.event
    for field in ("artist", "venue_name"):
        left, right = getattr(event, field), getattr(peer, field)
        if left and right and normalize_venue_key(left) != normalize_venue_key(right):
            return False
    return _compatible_session_places(event, peer)


def _different_instants(first: datetime | None, second: datetime | None) -> bool:
    return bool(first and second and first.utcoffset() is not None and second.utcoffset() is not None and first != second)


def _strong_session_identity(event: SourceEvent, instant: datetime | None) -> tuple[datetime, str, str, str] | None:
    if instant is None or instant.utcoffset() is None or not (event.artist and event.venue_name):
        return None
    if street := _complete_street_key(event):
        return instant, normalize_venue_key(event.artist), normalize_venue_key(event.venue_name), street
    return None


def _complete_street_key(event: SourceEvent) -> str | None:
    parts = parse_address(event.venue_address or "", venue_name=event.venue_name)
    if not parts.street or parts.street.casefold().startswith("ориентир:") or not is_complete_address(parts):
        return None
    return street_address_key(parts.street)


def _qtickets_identity_fields(event: SourceEvent) -> int:
    return sum(map(bool, (event.artist, event.venue_name, *_session_location(event))))


def _session_status(events: list[SourceEvent]) -> str | None:
    statuses = {event.event_status for event in events if event.event_status}
    return "conflicting" if len(statuses) > 1 else next(iter(statuses), None)


def _session_location(event: SourceEvent) -> tuple[str, tuple[str, ...]]:
    cities = tuple(sorted({city_key(city) for city in (
        event.venue_city, event.venue_city_candidate, *event.venue_city_conflicts,
    ) if city}))
    address = parse_address(event.venue_address or "", venue_name=event.venue_name)
    return street_address_key(address.street or event.venue_address or ""), cities


def _compatible_session_places(first: SourceEvent, second: SourceEvent) -> bool:
    return all(not left or not right or left == right
               for left, right in zip(_session_location(first), _session_location(second)))


def _merge_session_addresses(variants: list[SourceEvent]) -> list[SourceEvent]:
    merged = []
    for events in _session_address_groups(variants):
        event = max(events, key=lambda version: (version.time is not None, version.venue_name is not None))
        artist = event.artist or next((version.artist for version in events if version.artist), None)
        venue_name = event.venue_name or next((version.venue_name for version in events if version.venue_name), None)
        dates = {(version.date, version.date_year) for version in events if version.date}
        times = {version.time for version in events if version.time}
        schedule = {}
        if len(dates) > 1:
            schedule.update(date=None, date_year=None)
        if len(dates) > 1 or len(times) > 1:
            schedule.update(time=None, time_needs_confirmation=True)
        merged.append(event.model_copy(update={
            **_session_address_facts(events), **schedule,
            "artist": artist, "venue_name": venue_name, "event_status": _session_status(events),
        }))
    return merged


def _session_address_groups(variants: list[SourceEvent]) -> list[list[SourceEvent]]:
    places: dict[tuple[str, tuple[str, ...]], list[SourceEvent]] = {}
    ambiguous = set()
    for event in variants:
        places.setdefault(_session_location(event), []).append(event)
    for location in sorted(places, key=lambda key: -sum(map(bool, key))):
        events = places[location]
        address, cities = location
        richer = [key for key in places if key != location
                  and (not address or address == key[0]) and (not cities or cities == key[1])]
        if len(richer) == 1:
            places[richer[0]].extend(places.pop(location))
        elif len(richer) > 1:
            status = _session_status(events)
            if status and status != "eventscheduled":
                ambiguous.update(richer)
            del places[location]
    for location in ambiguous & places.keys():
        events = places[location]
        events.append(events[0].model_copy(update={"event_status": "conflicting"}))
    return list(places.values())


def _json_ld_events(scripts: list[str]) -> Iterator[dict[str, Any]]:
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
            if any(str(kind).casefold().endswith("event") for kind in kinds):
                yield item


def _json_ld_event(item: dict[str, Any], provider: str, url: str) -> SourceEvent:
    location = item.get("location")
    location = location if isinstance(location, dict) else {}
    start_date = start_time = year = None
    needs_time = False
    if provider != "yandex_afisha":
        start = item.get("startDate")
        zone = _event_timezone(location, item)
        start_date, start_time, year = _format_start(start, utc_zone=zone, require_local_time=True)
        needs_time = _unresolved_clock(start, start_time)
    address = location.get("address")
    venue_name = _string(location.get("name"))
    description = _plain_text(item.get("description"))
    return SourceEvent(
        provider=provider,
        source_url=url,
        title=_string(item.get("name")),
        artist=_performer_name(item.get("performer")) or _string(item.get("name")),
        date=start_date,
        date_year=year,
        time=start_time,
        time_needs_confirmation=needs_time,
        event_status=_event_status(item.get("eventStatus")),
        venue_name=venue_name,
        description=description,
        age_restriction=_string(item.get("typicalAgeRange")) or _find_age(description),
        image_url=_image_url(item.get("image")),
        **_address_fields(address, venue_name),
    )


def _event_status(value: Any) -> str | None:
    values = value if isinstance(value, list) else [value]
    identifiers = (item.get("@id") if isinstance(item, dict) else item for item in values)
    statuses = {
        item.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].casefold()
        for item in identifiers if isinstance(item, str)
    }
    known = statuses & {"eventcancelled", "eventpostponed", "eventrescheduled", "eventscheduled"}
    return "conflicting" if len(known) > 1 else next(iter(known), None)


def _json_ld_objects(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for value in payload for item in _json_ld_objects(value)]
    if not isinstance(payload, dict):
        return []
    graph = payload.get("@graph")
    if isinstance(graph, list):
        return [item for value in graph for item in _json_ld_objects(value)]
    return [payload]


def _afisha_schedule(html: str) -> list[Any]:
    marker = re.search(r"""\(window\.__nrp\s*=\s*window\.__nrp\s*\|\|\s*\{\}\)\[['"]root['"]\]\s*=\s*""", html)
    if not marker:
        return []
    try:
        root, _ = json.JSONDecoder().raw_decode(html, marker.end())
    except (ValueError, RecursionError):
        return []
    model = root.get("model") if isinstance(root, dict) else None
    schedule = model.get("Schedule") if isinstance(model, dict) else None
    return schedule if isinstance(schedule, list) else []


def _afisha_sessions(
    url: str, html: str, items: list[dict[str, Any]], *, selector: list[str] | None,
) -> list[SourceEvent]:
    # priorityDates is a provider selection key. The real local date and
    # time, including the year for matching, come from the session itself.
    metadata = []
    for item in items:
        location = item.get("location")
        zone = _event_timezone(location if isinstance(location, dict) else {}, item)
        slot = _local_slot(item.get("startDate"), utc_zone=zone, require_local_time=True)
        metadata.append((_json_ld_event(item, "afisha", url), slot, _string(item.get("startDate"))))
    target = urlparse(url)
    sessions: list[SourceEvent] = []
    selected: list[SourceEvent] = []
    for row in _afisha_schedule(html):
        if not isinstance(row, dict) or not isinstance(row.get("Sessions"), list):
            continue
        name = _plain_text(row.get("Name"))
        place = row.get("Place")
        if not name or not isinstance(place, dict):
            continue
        namesakes = [(event, slot, _timed_start(raw_start)) for event, slot, raw_start in metadata
                     if normalize_venue_key(event.title or "") == normalize_venue_key(name)]
        venue = _plain_text(place.get("Name"))
        address = _plain_text(place.get("Address"))
        address_fields = _address_fields(address, venue)
        schedule_place = SourceEvent(provider="afisha", source_url=url, venue_name=venue, **address_fields)
        schedule_street = _complete_street_key(schedule_place)
        for session in row["Sessions"]:
            if not isinstance(session, dict):
                continue
            href = _string(session.get("Url") or row.get("Url"))
            if not href:
                continue
            try:
                link_url = urljoin(url, href)
                if _validate_source_url(link_url) not in AFISHA_HOSTS:
                    continue
                link = urlparse(link_url)
            except (UnsupportedSourceError, ValueError):
                continue
            if link.path.rstrip("/") != target.path.rstrip("/"):
                continue
            start = session.get("DateTime")
            zone = _event_timezone(session, place, row)
            date, time, year = _format_start(start, utc_zone=zone, require_local_time=True)
            needs_time = _unresolved_clock(start, time)
            if not date and not needs_time:
                continue
            slot = _local_slot(start, utc_zone=zone, require_local_time=True)
            instant = _timed_start(start)
            matches = []
            status_records = []
            for event, other_slot, other_instant in namesakes:
                if not _compatible_session_places(schedule_place, event) or _different_instants(instant, other_instant):
                    continue
                same_slot = slot is not None and slot == other_slot
                same_instant = instant is not None and instant.utcoffset() is not None and instant == other_instant
                if not venue or normalize_venue_key(venue) != normalize_venue_key(event.venue_name or ""):
                    if venue and not event.venue_name and same_instant and schedule_street and schedule_street == _complete_street_key(event):
                        status_records.append(event)
                    continue
                same_day = (slot is None or other_slot is None) and (
                    not date or not event.date or same_event_date(date, event.date, known_year=year, other_year=event.date_year)
                )
                if same_slot:
                    matches.append(event)
                if same_slot or same_instant or same_day:
                    status_records.append(event)
            details = matches[0] if len(matches) == 1 else None
            artist = name if not namesakes else None
            if details:
                artist = details.artist
            session_selector = parse_qs(link.query).get("priorityDates")
            cities = [*address_fields["venue_city_conflicts"], address_fields["venue_city"]]
            potential_cities = [address_fields["venue_city_candidate"]]
            for record in matches:
                cities.extend((*record.venue_city_conflicts, record.venue_city))
                potential_cities.append(record.venue_city_candidate)
            cities = list({city_key(value): value for value in cities if value}.values())
            candidates = {city_key(value): value for value in potential_cities if value}
            if len({city_key(value) for value in cities} | candidates.keys()) > 1:
                cities = list({**{city_key(value): value for value in cities}, **candidates}.values())
                candidates.clear()
            candidate = next(iter(candidates.values()), None)
            event = SourceEvent(
                provider="afisha", source_url=url, title=name, artist=artist,
                session_key=(target.path.rstrip("/"), *session_selector) if session_selector else None,
                venue_city=cities[0] if len(cities) == 1 else None,
                venue_city_candidate=None if len(cities) == 1 and city_key(cities[0]) == city_key(candidate) else candidate,
                venue_city_conflicts=tuple(cities) if len(cities) > 1 else (),
                date=date, date_year=year, time=time, time_needs_confirmation=needs_time, venue_name=venue,
                event_status=_session_status(status_records),
                venue_address=(details.venue_address if details and details.venue_address else address_fields["venue_address"]),
                description=details.description if details else None,
                age_restriction=details.age_restriction if details else None,
            )
            sessions.append(event)
            if selector and all(selector) and session_selector == selector:
                selected.append(event)
    if selector is not None and not selected:
        raise SourceSessionUnavailable(_deduplicate(sessions))
    if selected or sessions:
        return _deduplicate(selected or sessions)
    versions: dict[tuple, list[SourceEvent]] = {}
    for event, slot, raw_start in metadata:
        version = slot
        if event.time_needs_confirmation:
            version = _parse_start(raw_start) or raw_start
        versions.setdefault((event.title, event.venue_name, version, event.date, event.date_year), []).append(event)
    return [event for group in versions.values() for event in _merge_session_addresses(group)]


def matches_afisha_session(url: str, events: list[SourceEvent], expected: SourceEvent) -> bool:
    try:
        supplied = urlparse(url)
    except ValueError:
        return False
    selector = parse_qs(supplied.query).get("priorityDates")
    if not (
        supplied.hostname in AFISHA_HOSTS
        and selector
        and expected.session_key
        and tuple(selector) == expected.session_key[1:]
        and len(events) == 1
        and events[0].session_key == expected.session_key
    ):
        return False
    current = events[0]
    if expected.date_year and current.date_year != expected.date_year:
        return False
    if expected.date and (not current.date or not same_event_date(
        expected.date, current.date, known_year=expected.date_year, other_year=current.date_year,
    )):
        return False
    return all(
        not before or normalize_venue_key(before) == normalize_venue_key(after or "")
        for before, after in ((expected.time, current.time), (expected.venue_name, current.venue_name), (expected.title, current.title))
    ) and bool(not expected.venue_address or current.venue_address) and _compatible_session_places(expected, current)


def _local_slot(value: Any, *, utc_zone: str | None = None, require_local_time: bool = False) -> datetime | None:
    start = _local_start(value, utc_zone=utc_zone, require_local_time=require_local_time)
    if start is None or not start[1]:
        return None
    return start[0].replace(tzinfo=None)


def _qtickets_from_meta(meta: dict[str, str], url: str) -> SourceEvent | None:
    title = meta.get("og:title") or meta.get("twitter:title")
    if not title:
        return None
    description = _plain_text(meta.get("og:description") or meta.get("description"))
    heading = re.sub(r" [–—-] Qtickets Афиша$", "", title, flags=re.IGNORECASE)
    city = None
    if re.match(r"Билеты\s+на\s+", heading, re.IGNORECASE):
        suffix = QTICKETS_CITY_SUFFIX.search(heading)
        if suffix and not QTICKETS_ANNOTATION.search(suffix["city"]):
            city = suffix["city"]
            heading = heading[:suffix.start()]
    schedule = QTICKETS_DOORS_AFTER_TIME.sub(
        lambda match: match["showtime"] if match["entry"] and match["entry"].zfill(5) != match["clock"].zfill(5) else "",
        heading,
    )
    schedule = QTICKETS_DOORS_BEFORE_TIME.sub("", schedule)
    dates = list(RUSSIAN_DATE_RE.finditer(schedule))
    joint_dates = QTICKETS_JOINT_DATES.search(schedule)
    ambiguous_date = (
        bool(joint_dates)
        or any(not is_calendar_date(item["date"]) for item in dates)
        or any(not same_event_date(dates[0]["date"], item["date"]) for item in dates[1:])
    )
    match = joint_dates or (dates[0] if dates else None)
    before = after = ""
    date: str | None = None
    year: int | None = None
    if match:
        if year_match := re.search(r"\b\d{4}$", match.group("date")):
            year = int(year_match[0])
        if not ambiguous_date:
            date = re.sub(r"\s+\d{4}\b", "", match.group("date")).strip()
        else:
            year = None
        before = QTICKETS_TITLE_CLOCK.sub("", schedule[:match.start()]).strip(" ,.-—–:;")
        after = QTICKETS_TITLE_CLOCK.sub("", schedule[dates[-1].end():]).strip(" ,./-—–:;")
        after = re.sub(r"\s+(?:и|или)$", "", after, flags=re.IGNORECASE)
    elif city and heading.count(",") == 1 and not COLON_CLOCK_TOKEN_RE.search(heading):
        # QTickets also publishes "Билеты на концерт <name>, <venue> (<city>)"
        # without a date. Keep the missing schedule for the editor to supply.
        before, after = heading.split(",")
    before = re.sub(r"^Билеты\s+на\s+", "", before, flags=re.IGNORECASE)
    artist = re.sub(
        r"^(?:концерт|вечеринку|спектакль|шоу|фестиваль|лекцию|встречу)\s+",
        "",
        before,
        flags=re.IGNORECASE,
    ).strip() or None
    if not city:
        after = re.split(r"\s*\([^)]*\)\s*$", after, maxsplit=1)[0]
    venue = after.strip(" ,.-") or None
    clocks = [match[0] for match in COLON_CLOCK_TOKEN_RE.finditer(schedule)]
    showtimes = {clock.zfill(5) for clock in clocks if TIME_RE.fullmatch(clock)}
    invalid_time = any(not TIME_RE.fullmatch(clock) for clock in clocks)
    image = meta.get("og:image")
    return SourceEvent(
        provider="qtickets",
        source_url=url,
        title=title,
        artist=artist,
        date=date,
        date_year=year,
        time=next(iter(showtimes)) if not (ambiguous_date or invalid_time) and len(showtimes) == 1 else None,
        time_needs_confirmation=ambiguous_date or invalid_time or (bool(COLON_CLOCK_TOKEN_RE.search(title)) and len(showtimes) != 1),
        venue_name=venue,
        venue_city=city if venue else None,
        description=description,
        age_restriction=_find_age(f"{title} {description or ''}"),
        image_url=image,
    )


def _yandex_from_meta(meta: dict[str, str], url: str) -> SourceEvent | None:
    title = meta.get("og:title") or meta.get("twitter:title")
    description = _plain_text(meta.get("og:description") or meta.get("description"))
    if not title and not description:
        return None
    return SourceEvent(
        provider="yandex_afisha",
        source_url=url,
        title=title,
        artist=title,
        description=description,
        age_restriction=_find_age(f"{title or ''} {description or ''}"),
        image_url=meta.get("og:image"),
    )


def _parse_start(value: Any) -> tuple[datetime, bool] | None:
    raw = _string(value)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw), "t" in raw.casefold() or " " in raw
    except ValueError:
        return None


def _timed_start(value: Any) -> datetime | None:
    start = _parse_start(value)
    return start[0] if start and start[1] else None


def _calendar_parts(date: str) -> tuple[int, int, int | None] | None:
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", date)
    if iso:
        return int(iso[3]), int(iso[2]), int(iso[1])
    word_date = re.fullmatch(r"(\d{1,2})\s*([а-я]+)(?:\s+(\d{4}))?", date.casefold())
    if word_date and word_date[2] in MONTHS[1:]:
        return int(word_date[1]), MONTHS.index(word_date[2]), int(word_date[3]) if word_date[3] else None
    numeric = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2}(?:\d{2})?))?", date)
    if numeric:
        year = int(numeric[3]) if numeric[3] else None
        if numeric[3] and len(numeric[3]) == 2:
            year += 2000
        return int(numeric[1]), int(numeric[2]), year
    return None


def same_event_date(
    first: str, second: str, *, known_year: int | None = None, other_year: int | None = None,
) -> bool:
    left, right = _calendar_parts(first), _calendar_parts(second)
    if not left or not right:
        return first == second
    first_year, second_year = known_year or left[2], other_year or right[2]
    return left[:2] == right[:2] and (not first_year or not second_year or first_year == second_year)


def is_calendar_date(text: str) -> bool:
    parts = _calendar_parts(text)
    if parts is None:
        return False
    day, month, year = parts
    try:
        datetime(year if year is not None else 2000, month, day)
    except ValueError:
        return False
    return True


def _format_start(
    value: Any, *, utc_zone: str | None = None, require_local_time: bool = False,
) -> tuple[str | None, str | None, int | None]:
    start = _local_start(value, utc_zone=utc_zone, require_local_time=require_local_time)
    if start is None:
        return None, None, None
    parsed, has_time = start
    date = f"{parsed.day} {MONTHS[parsed.month]}"
    time = parsed.strftime("%H:%M") if has_time else None
    return date, time, parsed.year


def _event_timezone(*records: dict[str, Any]) -> str | None:
    return next((zone for record in records if (zone := _string(record.get("timeZone") or record.get("timezone")))), None)


def _unresolved_clock(value: Any, time: str | None) -> bool:
    return time is None and isinstance(value, str) and bool(re.search(r"[Tt ]\S", value.strip()))


def _local_start(value: Any, *, utc_zone: str | None, require_local_time: bool) -> tuple[datetime, bool] | None:
    start = _parse_start(value)
    if start is None:
        return None
    parsed, has_time = start
    offset = parsed.utcoffset()
    if require_local_time and offset is not None and utc_zone:
        try:
            parsed = parsed.astimezone(ZoneInfo(utc_zone))
        except (ZoneInfoNotFoundError, ValueError, OverflowError):
            return None
    elif require_local_time and offset == timedelta(0):
        return None
    return parsed, has_time


@dataclass(frozen=True)
class _YandexVersion:
    event: SourceEvent
    slot: datetime | None
    scoped_start: datetime | None
    identifier: str | None
    technical_start: datetime | None


def _yandex_events(parser: _PageParser, html: str, url: str) -> list[SourceEvent]:
    title = parser.meta.get("og:title") or parser.meta.get("twitter:title") or ""
    published_slots = {
        slot for match in SINGLE_SHOWTIME_RE.finditer(html)
        if (slot := _local_slot(match["value"], require_local_time=True)) is not None
    }
    records_with_showtime = [(item, *_yandex_linked_slot(item, set())) for item in _json_ld_events(parser.json_ld)]
    published_slots.update(slot for _, slot, scoped_start in records_with_showtime if scoped_start and slot)
    date, year, matching_slots, title_time = _yandex_schedule(title, published_slots)
    records = []
    scoped_versions: dict[str, list[_YandexVersion]] = {}
    versions_by_instant: dict[tuple[datetime, str, str, str], list[_YandexVersion]] = {}
    for item, slot, scoped_start in records_with_showtime:
        event = _json_ld_event(item, "yandex_afisha", url)
        if scoped_start is None:
            slot, _ = _yandex_linked_slot(item, matching_slots)
        identifier = _string(item.get("@id"))
        technical_start = _timed_start(item.get("startDate")) if identifier and scoped_start is None else None
        if technical_start and technical_start.utcoffset() is None:
            technical_start = None
        version = _YandexVersion(event, slot, scoped_start, identifier, technical_start)
        records.append(version)
        if identifier and scoped_start is not None:
            scoped_versions.setdefault(identifier, []).append(version)
        if strong_identity := _strong_session_identity(event, scoped_start):
            versions_by_instant.setdefault(strong_identity, []).append(version)
    unidentified_peer_ids = {
        id(version): {peer.identifier for peer in instant_versions
                      if peer.identifier and _compatible_session_places(version.event, peer.event)}
        for instant_versions in versions_by_instant.values() for version in instant_versions if not version.identifier
    }
    resolved_versions = []
    affected_versions: set[int] = set()
    for version in records:
        event, slot = version.event, version.slot
        identifier = version.identifier
        identity = _yandex_event_identity(event)
        if version.scoped_start is not None:
            peers = [peer for peer in scoped_versions.get(identifier or "", []) if _compatible_yandex_scope(version, peer)]
            if strong_identity := _strong_session_identity(event, version.scoped_start):
                peers.extend(peer for peer in versions_by_instant[strong_identity]
                             if _compatible_session_places(event, peer.event) and (not identifier or (
                                 not peer.identifier and len(unidentified_peer_ids[id(peer)]) <= 1
                             )))
            peer_ids = {peer.identifier for peer in peers if peer.identifier}
            if not identifier and len(peer_ids) > 1:
                if event.event_status in (None, "eventscheduled"):
                    continue
                event = event.model_copy(update={"event_status": "conflicting"})
                affected_versions.update(id(peer) for peer in peers)
            if not identifier and len(peer_ids) == 1:
                identifier = next(iter(peer_ids))
            matches = {_yandex_event_identity(peer.event) for peer in peers if peer.event.artist and peer.event.venue_name}
            if len(matches) == 1:
                identity = matches.pop()
            elif matches and event.event_status not in (None, "eventscheduled"):
                event = event.model_copy(update={"event_status": "conflicting"})
                affected_versions.update(id(peer) for peer in peers)
            local_slots = {peer.slot for peer in [version, *peers] if peer.slot is not None}
            if len(local_slots) > 1:
                local_slots &= matching_slots
                if title_time and len(local_slots) > 1:
                    local_slots = {local for local in local_slots if local.strftime("%H:%M") == title_time}
            slot = next(iter(local_slots)) if len(local_slots) == 1 else None
        elif identifier and version.technical_start is not None:
            comparable = [peer for peer in scoped_versions.get(identifier, [])
                          if peer.scoped_start is not None and peer.scoped_start.utcoffset() is not None
                          and _compatible_yandex_places(event, peer.event)]
            if comparable:
                # An absolute technical timestamp can verify where a status belongs
                # but cannot replace any of the linked session's display facts.
                slot = None
                matches = {_yandex_event_identity(peer.event) for peer in comparable
                           if peer.scoped_start == version.technical_start and peer.event.artist and peer.event.venue_name}
                if len(matches) == 1:
                    identity = matches.pop()
                elif matches and event.event_status not in (None, "eventscheduled"):
                    event = event.model_copy(update={"event_status": "conflicting"})
                    affected_versions.update(id(peer) for peer in comparable if peer.scoped_start == version.technical_start)
        resolved_versions.append((identity, version, event, slot, identifier))
    by_event: dict[tuple[str, str], list[_YandexVersion]] = {}
    for identity, version, event, slot, identifier in resolved_versions:
        if id(version) in affected_versions:
            event = event.model_copy(update={"event_status": "conflicting"})
        by_event.setdefault(identity, []).append(_YandexVersion(
            event, slot, version.scoped_start, identifier, version.technical_start,
        ))
    candidates = []
    for records in by_event.values():
        for versions, slot, scoped in _yandex_session_groups(records):
            event = versions[0]
            if scoped and slot is not None and slot not in matching_slots:
                event = event.model_copy(update={"session_key": (slot.isoformat(),)})
            candidates.append((event.model_copy(update={
                "artist": event.artist or next((version.artist for version in versions if version.artist), None),
                "venue_name": event.venue_name or next((version.venue_name for version in versions if version.venue_name), None),
                **_session_address_facts(versions), "event_status": _session_status(versions),
            }), (slot, scoped)))
    if any(slot in matching_slots for _, (slot, _) in candidates):
        candidates = [(event, (slot, scoped)) for event, (slot, scoped) in candidates
                      if not scoped or slot is None or slot in matching_slots]
    if not candidates:
        event = _yandex_from_meta(parser.meta, url)
        if event is None:
            return []
        candidates.append((event, (None, False)))

    claims = Counter(slot for _, (slot, _) in candidates if slot in matching_slots)
    resolved = []
    for event, (linked, scoped) in candidates:
        if scoped and linked is not None and linked not in matching_slots:
            resolved.append(event.model_copy(update={"date": None, "date_year": None, "time": None,
                                                     "time_needs_confirmation": True}))
            continue
        if len(candidates) == 1 and linked is None and not scoped:
            slots = matching_slots
        else:
            # A page-level showtime is insufficient to assign a specific venue.
            slots = {linked} if linked is not None and (scoped or claims[linked] == 1) else set()
        times = sorted({slot.strftime("%H:%M") for slot in slots})
        if len(candidates) == 1 and title_time:
            if scoped:
                times = [title_time] if title_time in times else []
            elif not published_slots or any(slot.strftime("%H:%M") == title_time for slot in matching_slots):
                times = [title_time]
            else:
                times = []
        needs_time = not times and (scoped or len(candidates) > 1 or bool(published_slots) or bool(TIME_RE.search(title)))
        resolved.extend(event.model_copy(update={
            "date": date, "date_year": year, "time": time, "time_needs_confirmation": needs_time,
        }) for time in (times or [None]))
    return _deduplicate(resolved)


def _yandex_event_identity(event: SourceEvent) -> tuple[str, str]:
    return normalize_venue_key(event.artist or ""), normalize_venue_key(event.venue_name or "")


def _compatible_yandex_scope(first: _YandexVersion, second: _YandexVersion) -> bool:
    left, right = first.scoped_start, second.scoped_start
    if left is None or right is None:
        return False
    if left.utcoffset() is not None and right.utcoffset() is not None:
        same_slot = left == right
    else:
        same_slot = first.slot is not None and first.slot == second.slot
    return same_slot and _compatible_yandex_places(first.event, second.event)


def _compatible_yandex_places(first: SourceEvent, second: SourceEvent) -> bool:
    return _compatible_session_places(first, second) and all(
        not left_name or not right_name or left_name == right_name for left_name, right_name in
        zip(_yandex_event_identity(first), _yandex_event_identity(second))
    )


def _yandex_session_groups(
    records: list[_YandexVersion],
) -> list[tuple[list[SourceEvent], datetime | None, bool]]:
    known_instants: dict[datetime | None, set[datetime]] = {}
    for version in records:
        if version.scoped_start is not None and version.scoped_start.utcoffset() is not None:
            known_instants.setdefault(version.slot, set()).add(version.scoped_start)
    by_start: dict[tuple[datetime | None, datetime | None], list[_YandexVersion]] = {}
    unlinked_versions = []
    for version in records:
        if version.slot is None or len(known_instants.get(version.slot, ())) > 1:
            if version.scoped_start is None:
                unlinked_versions.append(version)
            else:
                by_start.setdefault((version.slot, version.scoped_start), []).append(version)
        else:
            by_start.setdefault((version.slot, None), []).append(version)

    # Split known slots before comparing locations. A club name on the same
    # page does not establish that different showtimes share an address.
    groups = []
    group_members = []
    for (slot, start), slot_versions in by_start.items():
        explicit_ids = {version.identifier for version in slot_versions if version.identifier}
        if len(explicit_ids) > 1:
            partitions: dict[str | None, list[_YandexVersion]] = {}
            for version in slot_versions:
                if version.identifier or version.scoped_start is not None:
                    partitions.setdefault(version.identifier, []).append(version)
                else:
                    unlinked_versions.append(version)
        else:
            partitions = {None: slot_versions}
        for identifier, matched_versions in partitions.items():
            scoped_events = {id(version.event) for version in matched_versions if version.scoped_start is not None}
            for versions in _session_address_groups([version.event for version in matched_versions]):
                scoped = any(id(event) in scoped_events for event in versions)
                if scoped:
                    versions.sort(key=lambda event: id(event) not in scoped_events)
                group_members.append([version for version in matched_versions if any(
                    version.event is event for event in versions
                )])
                if start or identifier:
                    versions[0] = versions[0].model_copy(update={"session_key": (
                        *((start.isoformat(),) if start else ()), *((identifier,) if identifier else ()),
                    )})
                groups.append((versions, slot, scoped))
    unlinked: dict[tuple[str | None, datetime | None], list[SourceEvent]] = {}
    for version in unlinked_versions:
        unlinked.setdefault((version.identifier, version.technical_start), []).append(version.event)

    status_evidence: dict[int, list[list[SourceEvent]]] = {}
    for (identifier, technical_start), events in unlinked.items():
        for versions in _session_address_groups(events):
            matching = [index for index, ((linked, slot, _), members) in enumerate(zip(groups, group_members)) if (
                _yandex_status_matches(identifier, technical_start, members, has_slot=slot is not None) and all(
                    _compatible_session_places(known, event) for known in linked for event in versions
                )
            )]
            if len(matching) == 1:
                status_evidence.setdefault(matching[0], []).append(versions)
            elif not matching:
                groups.append((versions, None, False))
            elif _session_status(versions) not in (None, "eventscheduled"):
                for index in matching:
                    linked = groups[index][0]
                    linked[0] = linked[0].model_copy(update={"event_status": "conflicting"})

    for index, evidence in status_evidence.items():
        linked = groups[index][0]
        if len(evidence) == 1:
            # An unscoped row can flag a possible cancellation. Its venue facts
            # still lack evidence connecting them to the linked showtime.
            status = _session_status([*linked, *evidence[0]])
        else:
            status = _session_status(linked)
            if any(_session_status(versions) not in (None, "eventscheduled") for versions in evidence):
                status = "conflicting"
            groups.extend((versions, None, False) for versions in evidence)
        linked[0] = linked[0].model_copy(update={"event_status": status})
    return groups


def _yandex_status_matches(
    identifier: str | None, technical_start: datetime | None, members: list[_YandexVersion], *, has_slot: bool,
) -> bool:
    known_ids = {version.identifier for version in members if version.identifier}
    if identifier and known_ids and identifier not in known_ids:
        return False
    if identifier and technical_start:
        known_starts = {version.scoped_start for version in members if version.identifier == identifier
                        and version.scoped_start is not None and version.scoped_start.utcoffset() is not None}
        if known_starts:
            return technical_start in known_starts
    return has_slot


def _session_address_facts(events: list[SourceEvent]) -> dict[str, Any]:
    city_fields = ("venue_city", "venue_city_candidate", "venue_city_conflicts")
    locality = next((event for event in events if any(getattr(event, field) for field in city_fields)), events[0])
    return {"venue_address": next((event.venue_address for event in events if event.venue_address), None),
            **{field: getattr(locality, field) for field in city_fields}}


def _yandex_linked_slot(item: dict[str, Any], matching_slots: set[datetime]) -> tuple[datetime | None, datetime | None]:
    regularity = item.get("regularity")
    scoped = regularity.get("singleShowtime") if isinstance(regularity, dict) else None
    showtime = scoped or item.get("singleShowtime")
    if scoped_start := _timed_start(showtime):
        location = item.get("location")
        zone = _event_timezone(location if isinstance(location, dict) else {}, item)
        return _local_slot(showtime, utc_zone=zone, require_local_time=True), scoped_start
    # A structured start is only evidence when its local clock matches a
    # published showtime. Яндекс also uses UTC and technical date ranges.
    start = _parse_start(item.get("startDate"))
    if start is None:
        return None, None
    instant, has_time = start
    if not has_time or instant.utcoffset() == timedelta(0):
        return None, None
    slot = instant.replace(tzinfo=None)
    return (slot if slot in matching_slots else None), None


def _yandex_schedule(title: str, published_slots: set[datetime]) -> tuple[str | None, int | None, set[datetime], str | None]:
    dates: set[tuple[int, int]] = set()
    years: set[int] = set()
    date_ends: list[int] = []
    for pattern in (NUMERIC_FULL_DATE_RE, YANDEX_WORD_DATE_RE):
        for match in pattern.finditer(title):
            day = int(match["day"])
            month_text = match["month"]
            month = int(month_text) if month_text.isdecimal() else MONTHS.index(month_text.casefold())
            dates.add((month, day))
            date_ends.append(match.end())
            if match["year"]:
                years.add(int(match["year"]))
    if len(dates) != 1 or len(years) > 1:
        return None, None, set(), None
    month, day = dates.pop()
    year = next(iter(years), None)
    try:
        datetime(year if year is not None else 2000, month, day)
    except ValueError:
        return None, None, set(), None
    slots = {
        slot for slot in published_slots
        if (slot.month, slot.day) == (month, day) and (year is None or slot.year == year)
    }
    if len({slot.year for slot in slots}) > 1:
        return None, None, set(), None
    clock = None
    times = list(TIME_RE.finditer(title))
    if len(times) == 1:
        match = times[0]
        if any(end <= match.start() and re.fullmatch(
            r"[\s,–—-]*(?:в\s+)?", title[end:match.start()], re.IGNORECASE,
        ) for end in date_ends):
            hour, minute = match[0].split(":")
            clock = f"{int(hour):02d}:{minute}"
    return f"{day} {MONTHS[month]}", year or next((slot.year for slot in slots), None), slots, clock


def _performer_name(value: Any) -> str | None:
    values = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in values:
        name = _string(item.get("name")) if isinstance(item, dict) else _string(item)
        if name and name not in names:
            names.append(name)
    return ", ".join(names) or None


def _address_fields(value: Any, venue_name: str | None) -> dict[str, Any]:
    if isinstance(value, dict):
        raw = _string(value.get("streetAddress"))
        locality = _string(value.get("addressLocality"))
    else:
        raw = _string(value) if isinstance(value, str) else None
        locality = None
    address = parse_address(raw or "", locality=locality, venue_name=venue_name)
    city = address.cities[0] if len(address.cities) == 1 else None
    return {
        "venue_address": raw if address.street else None,
        "venue_city": city,
        "venue_city_candidate": address.possible_city,
        "venue_city_conflicts": address.cities if len(address.cities) > 1 else (),
    }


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
    if not isinstance(value, str):
        return None
    text = re.sub(r"<[^>]+>", " ", unescape(value))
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
    seen: set[tuple[object, ...]] = set()
    for event in events:
        key = (event.title, event.date, event.date_year, event.time, event.venue_name, event.venue_address,
               event.venue_city, event.venue_city_candidate, event.venue_city_conflicts,
               event.session_key, event.time_needs_confirmation, event.event_status)
        if key not in seen:
            seen.add(key)
            result.append(event)
    return result
