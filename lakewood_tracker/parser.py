"""Parsers for Lakewood, OH My Calendar pages and City Council event pages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
import re
import urllib.parse
from zoneinfo import ZoneInfo

from lakewood_tracker.net import UnsafeUrlError, validate_lakewood_url

CLEVELAND_TZ = ZoneInfo("America/New_York")
CALENDAR_BASE_URL = "https://lakewoodoh.gov/calendar/"
REGULAR_COUNCIL_PATH_RE = re.compile(r"^/events/city-council-meeting(?:-\d+)?/$", re.IGNORECASE)
EXCLUDED_TITLE_RE = re.compile(
    r"\b(?:special|canceled|cancelled|committee|youth|board|commission|work\s+session|hearing|workshop)\b",
    re.IGNORECASE,
)


class ParseError(Exception):
    """Raised when fetched HTML does not look like a valid Lakewood calendar or event page."""


@dataclass(frozen=True)
class CalendarEventRef:
    canonical_url: str
    title: str
    start_date: str | None = None
    location: str | None = None
    source_calendar_url: str = ""


@dataclass(frozen=True)
class ParsedEventPage:
    canonical_url: str
    title: str
    meeting_date: str | None
    meeting_time: str | None
    location: str | None
    agenda_urls: list[str]

    @property
    def has_agenda(self) -> bool:
        return len(self.agenda_urls) > 0


def target_calendar_months(now: datetime | None = None) -> list[tuple[int, int]]:
    """Return [(prev_y, prev_m), (curr_y, curr_m), (next_y, next_m)] in Cleveland local time."""
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_now = now.astimezone(CLEVELAND_TZ)
    y, m = local_now.year, local_now.month
    prev_y, prev_m = (y - 1, 12) if m == 1 else (y, m - 1)
    next_y, next_m = (y + 1, 1) if m == 12 else (y, m + 1)
    return [(prev_y, prev_m), (y, m), (next_y, next_m)]


def build_calendar_month_url(year: int, month: int) -> str:
    """Build explicit month URL for Lakewood's My Calendar plugin."""
    if not (1 <= month <= 12):
        raise ValueError(f"Invalid month: {month}")
    return f"{CALENDAR_BASE_URL}?month={month}&time=month&yr={year}"


def parse_calendar_query_month(url: str) -> tuple[int, int] | None:
    """Extract (year, month) from a My Calendar month URL query, if present and valid."""
    parsed = urllib.parse.urlsplit(url)
    params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=False))
    raw_month = params.get("month")
    raw_year = params.get("yr")
    if not raw_month or not raw_year:
        return None
    try:
        month = int(raw_month)
        year = int(raw_year)
    except ValueError:
        return None
    if not (1 <= month <= 12) or not (1900 <= year <= 2200):
        return None
    return (year, month)


def canonicalize_event_url(url: str) -> str:
    """Normalize an official Lakewood event URL, preserving mc_id for recurring occurrences."""
    safe = validate_lakewood_url(url)
    parsed = urllib.parse.urlsplit(safe)
    host = "lakewoodoh.gov"
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    mc_ids = [v for k, v in query_pairs if k == "mc_id" and v.isdigit()]
    query = f"mc_id={mc_ids[0]}" if mc_ids else ""
    return urllib.parse.urlunsplit(("https", host, path, query, ""))


def is_regular_city_council_meeting(url: str, title: str | None = None) -> bool:
    """Return True only for regular Lakewood City Council meetings."""
    try:
        canonical = canonicalize_event_url(url)
    except UnsafeUrlError:
        return False
    parsed = urllib.parse.urlsplit(canonical)
    if not REGULAR_COUNCIL_PATH_RE.match(parsed.path):
        return False
    if title:
        clean_title = " ".join(title.split())
        if EXCLUDED_TITLE_RE.search(clean_title):
            return False
        if "city council" not in clean_title.lower():
            return False
    return True


def _normalize_date_string(raw: str | None) -> str | None:
    if not raw:
        return None
    text = " ".join(raw.split()).strip()
    # ISO 8601 prefix e.g. 2026-12-07T19:30:00-05:00 or 2026-12-07
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})(?:$|T|\s)", text)
    if iso_match:
        return iso_match.group(1)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def _date_year_month(date_str: str | None) -> tuple[int, int] | None:
    if not date_str:
        return None
    m = re.match(r"^(\d{4})-(\d{2})-\d{2}$", date_str)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)))


class _CalendarHtmlExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.mc_opened = False
        self.mc_closed = False
        self.has_day_cell = False
        self.has_event_markup = False
        self.has_empty_marker = False
        self.has_html_open = False
        self.has_html_close = False
        self.has_body_open = False
        self.has_body_close = False
        self.selected_month: int | None = None
        self.selected_year: int | None = None
        self.json_ld_blocks: list[tuple[str, bool]] = []  # (raw_text, in_mc_main)
        self.links: list[tuple[str, str, bool]] = []  # (href, text, is_spillover)

        self._mc_tag: str | None = None
        self._mc_depth = 0
        self._table_depth = 0
        self._td_depth = 0
        self._nextmonth_tag: str | None = None
        self._nextmonth_depth = 0
        self._in_json_ld = False
        self._json_ld_in_mc = False
        self._json_buf: list[str] = []
        self._current_href: str | None = None
        self._current_link_spillover = False
        self._link_text_buf: list[str] = []
        self._in_select: str | None = None

    @property
    def unclosed_json_ld(self) -> bool:
        return self._in_json_ld

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        cls_tokens = set((attr_map.get("class") or "").lower().split())

        if t == "html":
            self.has_html_open = True
        elif t == "body":
            self.has_body_open = True

        if self._mc_depth > 0:
            if t == self._mc_tag:
                self._mc_depth += 1
        elif "mc-main" in cls_tokens:
            self.mc_opened = True
            self._mc_tag = t
            self._mc_depth = 1

        if self._mc_depth > 0:
            if t == "table" and (self._table_depth > 0 or "my-calendar-table" in cls_tokens):
                self._table_depth += 1
            if self._table_depth > 0 and t == "td":
                self._td_depth += 1
                if cls_tokens & {"day-with-date", "mc-events", "no-events", "has-events"}:
                    self.has_day_cell = True
            if self._td_depth > 0 and "mc-date" in cls_tokens:
                self.has_day_cell = True
            if "calendar-event" in cls_tokens:
                self.has_event_markup = True
            if "mc-no-events" in cls_tokens:
                self.has_empty_marker = True
            if self._nextmonth_depth > 0:
                if t == self._nextmonth_tag:
                    self._nextmonth_depth += 1
            elif "nextmonth" in cls_tokens:
                self._nextmonth_tag = t
                self._nextmonth_depth = 1

            if t == "select":
                name = (attr_map.get("name") or "").lower()
                self._in_select = name if name in ("month", "yr") else None
            elif t == "option" and self._in_select in ("month", "yr"):
                if "selected" in attr_map:
                    raw_val = (attr_map.get("value") or "").strip()
                    if raw_val.isdigit():
                        if self._in_select == "month":
                            self.selected_month = int(raw_val)
                        else:
                            self.selected_year = int(raw_val)

        if t == "script" and (attr_map.get("type") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_in_mc = self._mc_depth > 0
            self._json_buf = []
        elif t == "a" and self._mc_depth > 0:
            href = attr_map.get("href")
            if href:
                self._current_href = href
                self._current_link_spillover = self._nextmonth_depth > 0
                self._link_text_buf = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "html":
            self.has_html_close = True
        elif t == "body":
            self.has_body_close = True
        elif t == "select":
            self._in_select = None

        if t == "script" and self._in_json_ld:
            self.json_ld_blocks.append(("".join(self._json_buf), self._json_ld_in_mc))
            self._in_json_ld = False
            self._json_ld_in_mc = False
            self._json_buf = []
        elif t == "a" and self._current_href is not None:
            text = " ".join("".join(self._link_text_buf).split())
            self.links.append((self._current_href, text, self._current_link_spillover))
            self._current_href = None
            self._current_link_spillover = False
            self._link_text_buf = []

        if self._td_depth > 0 and t == "td":
            self._td_depth -= 1
        if self._table_depth > 0 and t == "table":
            self._table_depth -= 1

        if self._nextmonth_depth > 0 and t == self._nextmonth_tag:
            self._nextmonth_depth -= 1
            if self._nextmonth_depth == 0:
                self._nextmonth_tag = None

        if self._mc_depth > 0 and t == self._mc_tag:
            self._mc_depth -= 1
            if self._mc_depth == 0:
                self.mc_closed = True
                self._mc_tag = None

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_buf.append(data)
        if self._current_href is not None:
            self._link_text_buf.append(data)


def parse_calendar_page(html: str, source_url: str) -> list[CalendarEventRef]:
    """Parse a Lakewood calendar month page and return regular City Council meeting refs."""
    if not html or not html.strip():
        raise ParseError(f"Empty calendar HTML from {source_url}")

    extractor = _CalendarHtmlExtractor()
    extractor.feed(html)
    extractor.close()

    if extractor.unclosed_json_ld:
        raise ParseError(f"Truncated JSON-LD block in calendar HTML from {source_url}")
    if (extractor.has_html_open and not extractor.has_html_close) or (
        extractor.has_body_open and not extractor.has_body_close
    ):
        raise ParseError(f"Partial/truncated HTML document for calendar page {source_url}")
    if not extractor.mc_opened:
        raise ParseError(
            f"HTML from {source_url} lacks Lakewood My Calendar markup (possible error or layout change)"
        )
    if not extractor.mc_closed:
        raise ParseError(f"Truncated My Calendar container in HTML from {source_url}")

    expected_ym = parse_calendar_query_month(source_url)
    if expected_ym is not None:
        exp_year, exp_month = expected_ym
        if extractor.selected_month is not None and extractor.selected_month != exp_month:
            raise ParseError(
                f"Calendar page {source_url} rendered month={extractor.selected_month}, "
                f"expected month={exp_month}"
            )
        if extractor.selected_year is not None and extractor.selected_year != exp_year:
            raise ParseError(
                f"Calendar page {source_url} rendered year={extractor.selected_year}, "
                f"expected year={exp_year}"
            )

    has_valid_mc_jsonld = False
    by_url: dict[str, CalendarEventRef] = {}
    excluded_urls: set[str] = set()

    for block, in_mc_main in extractor.json_ld_blocks:
        try:
            payload = json.loads(block)
        except json.JSONDecodeError as exc:
            if in_mc_main:
                raise ParseError(
                    f"Malformed JSON-LD in calendar HTML from {source_url}: {exc}"
                ) from exc
            continue
        if in_mc_main and isinstance(payload, list):
            has_valid_mc_jsonld = True
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if not isinstance(item, dict) or item.get("@type") != "Event":
                continue
            if in_mc_main:
                has_valid_mc_jsonld = True
            raw_url = item.get("url")
            title = str(item.get("name") or "").strip()
            if not isinstance(raw_url, str):
                continue
            try:
                canonical = canonicalize_event_url(urllib.parse.urljoin(source_url, raw_url))
            except UnsafeUrlError:
                continue
            start_date = _normalize_date_string(
                str(item.get("startDate")) if item.get("startDate") else None
            )
            # Exclude spillover-day events from adjacent months when a specific month was queried
            if expected_ym is not None:
                event_ym = _date_year_month(start_date)
                if event_ym is not None and event_ym != expected_ym:
                    excluded_urls.add(canonical)
                    continue
            if not is_regular_city_council_meeting(canonical, title):
                excluded_urls.add(canonical)
                continue
            loc = item.get("location")
            loc_name = loc.get("name") if isinstance(loc, dict) else None
            by_url[canonical] = CalendarEventRef(
                canonical_url=canonical,
                title=title or "City Council Meeting",
                start_date=start_date,
                location=str(loc_name).strip() if loc_name else None,
                source_calendar_url=source_url,
            )

    if not (
        has_valid_mc_jsonld
        or extractor.has_day_cell
        or extractor.has_event_markup
        or extractor.has_empty_marker
    ):
        raise ParseError(
            f"Calendar container from {source_url} lacks day cells, event data, "
            f"recognized empty marker, and JSON-LD events"
        )

    for raw_href, link_text, is_spillover in extractor.links:
        if expected_ym is not None and is_spillover:
            continue
        resolved = urllib.parse.urljoin(source_url, raw_href)
        try:
            canonical = canonicalize_event_url(resolved)
        except UnsafeUrlError:
            continue
        if canonical in excluded_urls or canonical in by_url:
            continue
        # Strip trailing time like "7:30 PM" from calendar cell link text
        clean_title = re.sub(r"\s+\d{1,2}:\d{2}\s*[AP]M\b.*$", "", link_text, flags=re.I).strip()
        if not is_regular_city_council_meeting(canonical, clean_title or None):
            continue
        by_url[canonical] = CalendarEventRef(
            canonical_url=canonical,
            title=clean_title or "City Council Meeting",
            start_date=None,
            location=None,
            source_calendar_url=source_url,
        )

    def _sort_key(ref: CalendarEventRef) -> tuple[int, str]:
        m = re.search(r"city-council-meeting-(\d+)/", ref.canonical_url)
        num = int(m.group(1)) if m else 0
        return (num, ref.canonical_url)

    return sorted(by_url.values(), key=_sort_key)


class _EventPageExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.has_html_open = False
        self.has_html_close = False
        self.has_body_open = False
        self.has_body_close = False
        self.container_opened = False
        self.container_closed = False
        self.main_opened = False
        self.main_closed = False
        self.sidebar_opened = False
        self.sidebar_closed = False

        self.h1_texts: list[str] = []
        self.main_links: list[tuple[str, str]] = []
        self.main_text_parts: list[str] = []
        self.sidebar_fields: dict[str, str] = {}

        self._in_h1 = False
        self._h1_buf: list[str] = []

        self._container_tag: str | None = None
        self._container_depth = 0
        self._main_tag: str | None = None
        self._main_depth = 0
        self._sidebar_tag: str | None = None
        self._sidebar_depth = 0

        self._current_href: str | None = None
        self._link_buf: list[str] = []

        self._in_sidebar_h3 = False
        self._sidebar_h3_buf: list[str] = []
        self._current_sidebar_key: str | None = None
        self._in_sidebar_p = False
        self._sidebar_p_buf: list[str] = []

    @property
    def unclosed_link(self) -> bool:
        return self._current_href is not None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        cls_tokens = set((attr_map.get("class") or "").lower().split())

        if t == "html":
            self.has_html_open = True
        elif t == "body":
            self.has_body_open = True
        elif t == "h1":
            self._in_h1 = True
            self._h1_buf = []

        if self._container_depth > 0:
            if t == self._container_tag:
                self._container_depth += 1
        elif "mc-event-container" in cls_tokens:
            self.container_opened = True
            self._container_tag = t
            self._container_depth = 1

        if self._main_depth > 0:
            if t == self._main_tag:
                self._main_depth += 1
        elif "event-main" in cls_tokens:
            self.main_opened = True
            self._main_tag = t
            self._main_depth = 1

        if self._sidebar_depth > 0:
            if t == self._sidebar_tag:
                self._sidebar_depth += 1
        elif "event-sidebar" in cls_tokens:
            self.sidebar_opened = True
            self._sidebar_tag = t
            self._sidebar_depth = 1

        if self._main_depth > 0 and t == "a":
            href = attr_map.get("href")
            if href:
                self._current_href = href
                self._link_buf = []

        if self._sidebar_depth > 0:
            if t == "h3":
                self._in_sidebar_h3 = True
                self._sidebar_h3_buf = []
            elif t == "p" and self._current_sidebar_key:
                self._in_sidebar_p = True
                self._sidebar_p_buf = []
            elif t == "br" and self._in_sidebar_p:
                self._sidebar_p_buf.append(", ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "html":
            self.has_html_close = True
        elif t == "body":
            self.has_body_close = True

        if t == "h1" and self._in_h1:
            text = " ".join("".join(self._h1_buf).split())
            if text:
                self.h1_texts.append(text)
            self._in_h1 = False
            self._h1_buf = []

        if t == "a" and self._current_href is not None:
            text = " ".join("".join(self._link_buf).split())
            self.main_links.append((self._current_href, text))
            self._current_href = None
            self._link_buf = []

        if self._sidebar_depth > 0:
            if t == "h3" and self._in_sidebar_h3:
                self._current_sidebar_key = " ".join("".join(self._sidebar_h3_buf).split()).lower()
                self._in_sidebar_h3 = False
                self._sidebar_h3_buf = []
            elif t == "p" and self._in_sidebar_p:
                if self._current_sidebar_key:
                    val = " ".join("".join(self._sidebar_p_buf).split())
                    val = re.sub(r"\s*,\s*", ", ", val).strip(" ,")
                    if val and self._current_sidebar_key not in self.sidebar_fields:
                        self.sidebar_fields[self._current_sidebar_key] = val
                self._in_sidebar_p = False
                self._sidebar_p_buf = []

        if self._main_depth > 0 and t == self._main_tag:
            self._main_depth -= 1
            if self._main_depth == 0:
                self.main_closed = True
                self._main_tag = None

        if self._sidebar_depth > 0 and t == self._sidebar_tag:
            self._sidebar_depth -= 1
            if self._sidebar_depth == 0:
                self.sidebar_closed = True
                self._sidebar_tag = None

        if self._container_depth > 0 and t == self._container_tag:
            self._container_depth -= 1
            if self._container_depth == 0:
                self.container_closed = True
                self._container_tag = None

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self._h1_buf.append(data)
        if self._main_depth > 0:
            stripped = data.strip()
            if stripped:
                self.main_text_parts.append(stripped)
        if self._current_href is not None:
            self._link_buf.append(data)
        if self._in_sidebar_h3:
            self._sidebar_h3_buf.append(data)
        if self._in_sidebar_p:
            self._sidebar_p_buf.append(data)


def parse_event_page(html: str, event_url: str) -> ParsedEventPage:
    """Parse a Lakewood single City Council event page."""
    if not html or not html.strip():
        raise ParseError(f"Empty event HTML from {event_url}")

    canonical = canonicalize_event_url(event_url)
    extractor = _EventPageExtractor()
    extractor.feed(html)
    extractor.close()

    if (extractor.has_html_open and not extractor.has_html_close) or (
        extractor.has_body_open and not extractor.has_body_close
    ):
        raise ParseError(f"Partial/truncated HTML document for event page {event_url}")
    if extractor.unclosed_link:
        raise ParseError(f"Truncated link markup in event page {event_url}")
    if not extractor.container_opened or not extractor.container_closed:
        raise ParseError(
            f"HTML from {event_url} lacks complete Lakewood event container markup"
        )
    if not extractor.main_opened or not extractor.main_closed:
        raise ParseError(
            f"HTML from {event_url} lacks complete event-main markup"
        )
    if extractor.sidebar_opened and not extractor.sidebar_closed:
        raise ParseError(f"Truncated event-sidebar markup in event page {event_url}")
    if not extractor.main_text_parts and not extractor.main_links:
        raise ParseError(
            f"HTML from {event_url} has empty event-main content (refusing to treat as no-agenda)"
        )

    title = extractor.h1_texts[0] if extractor.h1_texts else "City Council Meeting"
    meeting_date = _normalize_date_string(extractor.sidebar_fields.get("date"))
    meeting_time = extractor.sidebar_fields.get("time")
    location = extractor.sidebar_fields.get("location")

    agenda_urls: list[str] = []
    seen_pdfs: set[str] = set()
    for raw_href, _ in extractor.main_links:
        resolved = urllib.parse.urljoin(canonical, raw_href)
        parsed = urllib.parse.urlsplit(resolved)
        if not parsed.path.lower().endswith(".pdf"):
            continue
        try:
            safe_pdf = validate_lakewood_url(resolved)
        except UnsafeUrlError:
            continue
        if safe_pdf not in seen_pdfs:
            seen_pdfs.add(safe_pdf)
            agenda_urls.append(safe_pdf)

    return ParsedEventPage(
        canonical_url=canonical,
        title=title,
        meeting_date=meeting_date,
        meeting_time=meeting_time,
        location=location,
        agenda_urls=agenda_urls,
    )
