"""End-to-end sync orchestration and report formatting for Lakewood City Council tracker."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Protocol
import urllib.parse

from lakewood_tracker.net import (
    FetchError,
    FetchResponse,
    MAX_HTML_BYTES,
    MAX_PDF_BYTES,
    validate_lakewood_url,
)
from lakewood_tracker.parser import (
    CalendarEventRef,
    build_calendar_month_url,
    canonicalize_event_url,
    parse_calendar_page,
    parse_calendar_query_month,
    parse_event_page,
    target_calendar_months,
)
from lakewood_tracker.pdf_diff import (
    diff_agenda_versions,
    extract_pdf_text,
    sha256_bytes,
)
from lakewood_tracker.storage import (
    AgendaSnapshot,
    MeetingSnapshot,
    SyncCommitResult,
    TrackerStorage,
)


class FetcherProtocol(Protocol):
    def fetch(
        self,
        url: str,
        *,
        max_bytes: int = MAX_HTML_BYTES,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = "*/*",
    ) -> FetchResponse: ...


DEFAULT_PDF_REFRESH_INTERVAL = timedelta(days=7)
_STRONG_ETAG_RE = re.compile(r'^"[^"\r\n]+"$')


def is_strong_etag(etag: str | None) -> bool:
    """Return True only for RFC 9110 strong entity-tags (quoted, non-empty, not W/ weak)."""
    if not etag:
        return False
    return bool(_STRONG_ETAG_RE.match(etag.strip()))


def _parse_utc_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _needs_pdf_refresh(
    latest_agenda: AgendaSnapshot | None,
    now: datetime,
    refresh_interval: timedelta | None,
) -> bool:
    if latest_agenda is None or refresh_interval is None:
        return False
    verified_dt = _parse_utc_iso(latest_agenda.last_verified_at)
    if verified_dt is None:
        return True
    return (now.astimezone(timezone.utc) - verified_dt) >= refresh_interval


def _validate_html_response(expected_url: str, resp: FetchResponse, *, resource_kind: str) -> str:
    """Validate HTTP 200 status, HTML Content-Type (if present), and official Lakewood final_url."""
    if resp.not_modified or resp.status == 304:
        raise FetchError(f"Unsolicited HTTP 304 Not Modified for {resource_kind} {expected_url}")
    if resp.status != 200:
        raise FetchError(f"Unexpected HTTP {resp.status} for {resource_kind} {expected_url}")
    raw_ct = resp.header("Content-Type")
    if raw_ct:
        media_type = raw_ct.split(";", 1)[0].strip().lower()
        if media_type not in ("text/html", "application/xhtml+xml"):
            raise FetchError(
                f"Non-HTML Content-Type {media_type!r} received for {resource_kind} {expected_url}"
            )
    return validate_lakewood_url(resp.final_url)


def _validate_calendar_response(
    expected_url: str,
    expected_year: int,
    expected_month: int,
    resp: FetchResponse,
) -> str:
    """Validate calendar HTTP 200 and confirm effective resource matches /calendar/ and month query."""
    final_url = _validate_html_response(expected_url, resp, resource_kind="calendar page")
    parsed = urllib.parse.urlsplit(final_url)
    path = parsed.path or "/"
    if not path.endswith("/"):
        path += "/"
    if path.lower() != "/calendar/":
        raise FetchError(
            f"Calendar request {expected_url} resolved to unexpected resource {final_url}"
        )
    params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=False))
    resolved_ym = parse_calendar_query_month(final_url)
    if resolved_ym != (expected_year, expected_month):
        raise FetchError(
            f"Calendar request {expected_url} resolved to mismatched month query {final_url}"
        )
    time_param = params.get("time")
    if time_param is not None and time_param.lower() != "month":
        raise FetchError(
            f"Calendar request {expected_url} resolved to non-month view {final_url}"
        )
    return final_url


def _validate_event_response(canonical_url: str, resp: FetchResponse) -> str:
    """Validate event HTTP 200 status and confirm effective resource matches canonical event URL."""
    final_url = _validate_html_response(canonical_url, resp, resource_kind="event page")
    if canonicalize_event_url(final_url) != canonical_url:
        raise FetchError(
            f"Event request {canonical_url} resolved to unexpected resource {final_url}"
        )
    return final_url


def _validate_pdf_response(agenda_url: str, pdf_resp: FetchResponse) -> None:
    """Reject unsolicited 304s, non-200 statuses, HTML impostors, and non-PDF bodies before hashing."""
    validate_lakewood_url(pdf_resp.final_url)
    if pdf_resp.not_modified or pdf_resp.status == 304:
        raise FetchError(f"Unsolicited HTTP 304 Not Modified for agenda PDF {agenda_url}")
    if pdf_resp.status != 200:
        raise FetchError(f"Unexpected HTTP {pdf_resp.status} for agenda PDF {agenda_url}")
    content_type = (pdf_resp.header("Content-Type") or "").split(";", 1)[0].strip().lower()
    if content_type in ("text/html", "application/xhtml+xml") or content_type.startswith("text/"):
        raise FetchError(
            f"Non-PDF Content-Type {content_type!r} received for agenda PDF {agenda_url}"
        )
    if not pdf_resp.body or not pdf_resp.body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"%PDF-"):
        raise FetchError(
            f"Response body for {agenda_url} is not a valid PDF (missing %PDF- header)"
        )


class MeetingTracker:
    """Fetches Lakewood calendar/event/agenda resources and commits changes atomically."""

    def __init__(
        self,
        *,
        storage: TrackerStorage,
        fetcher: FetcherProtocol,
        pdf_refresh_interval: timedelta | None = DEFAULT_PDF_REFRESH_INTERVAL,
    ) -> None:
        self.storage = storage
        self.fetcher = fetcher
        self.pdf_refresh_interval = pdf_refresh_interval

    def sync(self, *, now: datetime | None = None) -> SyncCommitResult:
        if now is None:
            now = datetime.now(timezone.utc)
        elif now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        observed_at = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        months = target_calendar_months(now)
        baseline_run_id = self.storage.get_latest_run_id()

        # Phase 1: Fetch and parse all 3 calendar months (prev, current, next)
        refs_by_url: dict[str, CalendarEventRef] = {}
        for year, month in months:
            cal_url = build_calendar_month_url(year, month)
            resp = self.fetcher.fetch(
                cal_url,
                max_bytes=MAX_HTML_BYTES,
                accept="text/html,application/xhtml+xml",
            )
            final_cal_url = _validate_calendar_response(cal_url, year, month, resp)
            html = resp.body.decode("utf-8", errors="replace")
            for ref in parse_calendar_page(html, final_cal_url):
                existing_ref = refs_by_url.get(ref.canonical_url)
                if existing_ref is None or (existing_ref.start_date is None and ref.start_date):
                    refs_by_url[ref.canonical_url] = ref

        # Phase 2: Fetch each regular City Council event page & its agenda PDF (if posted)
        snapshots: list[MeetingSnapshot] = []
        for canonical_url in sorted(refs_by_url.keys()):
            ref = refs_by_url[canonical_url]
            latest_agenda = self.storage.get_latest_agenda_snapshot(canonical_url)

            ev_resp = self.fetcher.fetch(
                canonical_url,
                max_bytes=MAX_HTML_BYTES,
                etag=None,
                last_modified=None,
                accept="text/html,application/xhtml+xml",
            )
            _validate_event_response(canonical_url, ev_resp)

            ev_html = ev_resp.body.decode("utf-8", errors="replace")
            parsed_ev = parse_event_page(ev_html, canonical_url)
            title = parsed_ev.title or ref.title
            meeting_date = parsed_ev.meeting_date or ref.start_date
            meeting_time = parsed_ev.meeting_time
            location = parsed_ev.location or ref.location
            agenda_url = parsed_ev.agenda_urls[0] if parsed_ev.agenda_urls else None
            ev_etag = ev_resp.header("ETag")
            ev_last_mod = ev_resp.header("Last-Modified")

            agenda_snap: AgendaSnapshot | None = None
            if agenda_url:
                same_url = (
                    latest_agenda is not None and latest_agenda.agenda_url == agenda_url
                )
                needs_refresh = same_url and _needs_pdf_refresh(
                    latest_agenda, now, self.pdf_refresh_interval
                )
                use_strong_etag = (
                    same_url
                    and not needs_refresh
                    and latest_agenda is not None
                    and is_strong_etag(latest_agenda.etag)
                )
                pdf_resp = self.fetcher.fetch(
                    agenda_url,
                    max_bytes=MAX_PDF_BYTES,
                    etag=latest_agenda.etag if use_strong_etag and latest_agenda else None,
                    last_modified=None,
                    accept="application/pdf,*/*",
                )
                if pdf_resp.not_modified and use_strong_etag and latest_agenda is not None:
                    validate_lakewood_url(pdf_resp.final_url)
                    if pdf_resp.status != 304:
                        raise FetchError(
                            f"Inconsistent HTTP {pdf_resp.status} not_modified response for agenda PDF {agenda_url}"
                        )
                    agenda_snap = latest_agenda
                else:
                    _validate_pdf_response(agenda_url, pdf_resp)
                    digest = sha256_bytes(pdf_resp.body)
                    if (
                        latest_agenda is not None
                        and latest_agenda.content_sha256 == digest
                        and latest_agenda.agenda_url == agenda_url
                    ):
                        # Same bytes even if server returned 200 without 304: avoid false change
                        agenda_snap = AgendaSnapshot(
                            agenda_url=agenda_url,
                            content_sha256=digest,
                            content_length=len(pdf_resp.body),
                            etag=pdf_resp.header("ETag") or latest_agenda.etag,
                            last_modified=pdf_resp.header("Last-Modified") or latest_agenda.last_modified,
                            extracted_text=latest_agenda.extracted_text,
                            extraction_method=latest_agenda.extraction_method,
                            last_verified_at=observed_at,
                        )
                    else:
                        extracted_text, method = extract_pdf_text(pdf_resp.body)
                        agenda_snap = AgendaSnapshot(
                            agenda_url=agenda_url,
                            content_sha256=digest,
                            content_length=len(pdf_resp.body),
                            etag=pdf_resp.header("ETag"),
                            last_modified=pdf_resp.header("Last-Modified"),
                            extracted_text=extracted_text,
                            extraction_method=method,
                            last_verified_at=observed_at,
                        )

            snapshots.append(
                MeetingSnapshot(
                    canonical_url=canonical_url,
                    title=title,
                    meeting_date=meeting_date,
                    meeting_time=meeting_time,
                    location=location,
                    source_calendar_url=ref.source_calendar_url,
                    agenda=agenda_snap,
                    event_etag=ev_etag,
                    event_last_modified=ev_last_mod,
                )
            )

        # Phase 3: Commit atomically only after all fetches and parses succeeded
        return self.storage.commit_sync(
            observed_at=observed_at,
            target_months=months,
            meetings=snapshots,
            diff_fn=diff_agenda_versions,
            expected_latest_run_id=baseline_run_id,
        )


def format_sync_report(
    result: SyncCommitResult,
    *,
    storage: TrackerStorage | None = None,
    verbose: bool = False,
) -> str:
    """Format human-readable sync output; quiet ('') when unchanged post-baseline unless verbose."""
    lines: list[str] = []
    if result.is_baseline:
        lines.append(
            f"Baseline recorded at {result.observed_at} "
            f"(run #{result.run_id}, {result.meetings_in_window} regular City Council meetings tracked)."
        )
        if storage is not None:
            for m in storage.list_meetings():
                status = (
                    f"agenda_posted ({m['current_agenda_url']}, sha256={m['current_agenda_sha256'][:12]})"
                    if m["agenda_status"] == "agenda_posted" and m["current_agenda_sha256"]
                    else "no_agenda"
                )
                lines.append(
                    f"  - {m['meeting_date'] or 'TBD'} | {m['title']} | {status} | {m['canonical_url']}"
                )
        return "\n".join(lines)

    if not result.changes:
        if verbose:
            return (
                f"No changes at {result.observed_at} "
                f"(run #{result.run_id}, {result.meetings_in_window} regular meetings checked)."
            )
        return ""

    lines.append(
        f"Lakewood City Council updates at {result.observed_at} "
        f"(run #{result.run_id}, {len(result.changes)} change(s)):"
    )
    for ch in result.changes:
        tag = ch.change_type.upper()
        lines.append(
            f"[{tag}] {ch.meeting_date or 'TBD'} - {ch.title}: {ch.summary}"
        )
        lines.append(f"  Event:  {ch.meeting_url}")
        if ch.agenda_url:
            sha_note = f" (sha256={ch.new_sha256[:12]})" if ch.new_sha256 else ""
            lines.append(f"  Agenda: {ch.agenda_url}{sha_note}")
        if ch.diff_text:
            lines.append("  Diff:")
            for dline in ch.diff_text.splitlines():
                lines.append(f"    {dline}")
    return "\n".join(lines)


def format_sync_json(result: SyncCommitResult) -> str:
    payload = {
        "run_id": result.run_id,
        "is_baseline": result.is_baseline,
        "observed_at": result.observed_at,
        "meetings_in_window": result.meetings_in_window,
        "changes": [
            {
                "change_type": c.change_type,
                "meeting_url": c.meeting_url,
                "meeting_date": c.meeting_date,
                "title": c.title,
                "summary": c.summary,
                "agenda_url": c.agenda_url,
                "old_sha256": c.old_sha256,
                "new_sha256": c.new_sha256,
                "diff_text": c.diff_text,
            }
            for c in result.changes
        ],
    }
    return json.dumps(payload, indent=2)
