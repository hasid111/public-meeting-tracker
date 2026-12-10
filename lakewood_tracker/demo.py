"""Reproducible offline demo using clearly labeled synthetic fixtures and real synthetic PDFs."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import tempfile

from lakewood_tracker.net import FetchError, FetchResponse
from lakewood_tracker.storage import TrackerStorage
from lakewood_tracker.tracker import MeetingTracker, format_sync_report

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES_DIR = os.path.join(PROJECT_ROOT, "fixtures", "offline_demo")


class _OfflineFixtureFetcher:
    """Serves local synthetic HTML and PDF fixtures with HTTP 200/304 semantics (no network)."""

    def __init__(self, url_to_spec: dict[str, tuple[str, str]]) -> None:
        # Maps official URL -> (relative_fixture_path, etag)
        self.url_to_spec = url_to_spec

    def fetch(
        self,
        url: str,
        *,
        max_bytes: int = 0,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = "*/*",
    ) -> FetchResponse:
        if url not in self.url_to_spec:
            raise FetchError(f"Offline fixture not mapped for {url}")
        rel_path, current_etag = self.url_to_spec[url]
        headers = {"ETag": current_etag}
        if etag and etag == current_etag:
            return FetchResponse(
                url=url,
                final_url=url,
                status=304,
                body=b"",
                headers=headers,
                not_modified=True,
            )
        full_path = os.path.join(FIXTURES_DIR, rel_path)
        with open(full_path, "rb") as f:
            body = f.read()
        return FetchResponse(
            url=url,
            final_url=url,
            status=200,
            body=body,
            headers=headers,
            not_modified=False,
        )


def run_offline_demo(*, db_path: str | None = None) -> str:
    """Run a 3-stage reproducible offline demonstration (Baseline -> Revision -> No Change)."""
    temp_ctx = None
    if db_path is None:
        temp_ctx = tempfile.TemporaryDirectory()
        effective_db = os.path.join(temp_ctx.name, "offline_demo.db")
    elif db_path == ":memory:":
        effective_db = db_path
    else:
        effective_db = db_path
        parent = os.path.dirname(os.path.abspath(effective_db))
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            fd = os.open(effective_db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise FileExistsError(
                f"Refusing to run offline demo on existing database path: {effective_db}"
            ) from exc
        os.close(fd)

    nov_cal = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
    dec_cal = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
    jan_cal = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"

    ev_nov16 = "https://lakewoodoh.gov/events/city-council-meeting-20/"
    ev_dec07 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
    ev_dec21 = "https://lakewoodoh.gov/events/city-council-meeting-10/"
    ev_jan04 = "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210"

    pdf_nov16 = "https://lakewoodoh.gov/wp-content/uploads/2026/11/SCAN-11-16-26.pdf"
    pdf_dec07 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"
    pdf_dec21 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-21-26.pdf"

    stage1_map = {
        nov_cal: ("calendar_nov_2026.html", '"cal-nov-1"'),
        dec_cal: ("calendar_dec_2026.html", '"cal-dec-1"'),
        jan_cal: ("calendar_jan_2027_stage1.html", '"cal-jan-1"'),
        ev_nov16: ("event_nov16.html", '"ev-nov16-1"'),
        ev_dec07: ("event_dec07.html", '"ev-dec07-1"'),
        ev_dec21: ("event_dec21_no_agenda.html", '"ev-dec21-1"'),
        pdf_nov16: ("pdfs/agenda_nov16_scan_v1.pdf", '"pdf-nov16-1"'),
        pdf_dec07: ("pdfs/agenda_dec07_v1.pdf", '"pdf-dec07-1"'),
    }

    stage2_map = {
        nov_cal: ("calendar_nov_2026.html", '"cal-nov-1"'),
        dec_cal: ("calendar_dec_2026.html", '"cal-dec-1"'),
        jan_cal: ("calendar_jan_2027_stage2.html", '"cal-jan-2"'),
        ev_nov16: ("event_nov16.html", '"ev-nov16-1"'),  # 304 on event page, PDF still checked!
        ev_dec07: ("event_dec07.html", '"ev-dec07-1"'),  # 304 on event page, same-URL PDF replaced!
        ev_dec21: ("event_dec21_with_agenda.html", '"ev-dec21-2"'),  # Agenda newly posted!
        ev_jan04: ("event_jan04_no_agenda.html", '"ev-jan04-1"'),    # New regular meeting!
        pdf_nov16: ("pdfs/agenda_nov16_scan_v2.pdf", '"pdf-nov16-2"'),  # Binary-only replacement
        pdf_dec07: ("pdfs/agenda_dec07_v2.pdf", '"pdf-dec07-2"'),       # Text PDF replacement (same URL)
        pdf_dec21: ("pdfs/agenda_dec21_v1.pdf", '"pdf-dec21-1"'),       # Newly posted PDF
    }

    sections: list[str] = [
        "======================================================================",
        "SYNTHETIC OFFLINE DEMO (Lakewood, OH Regular City Council Tracker)",
        "Uses clearly labeled local synthetic HTML fixtures & tiny real PDFs.",
        "Zero network requests are made during this demo.",
        "======================================================================",
    ]

    storage = TrackerStorage(effective_db)
    try:
        # Stage 1: Baseline
        t1 = MeetingTracker(storage=storage, fetcher=_OfflineFixtureFetcher(stage1_map))
        res1 = t1.sync(now=datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc))
        sections.append("\n--- Stage 1: Baseline ---")
        sections.append(format_sync_report(res1, storage=storage))

        # Stage 2: Same-URL PDF revision (text + binary-only), newly posted agenda, new meeting
        t2 = MeetingTracker(storage=storage, fetcher=_OfflineFixtureFetcher(stage2_map))
        res2 = t2.sync(now=datetime(2026, 12, 11, 19, 0, tzinfo=timezone.utc))
        sections.append("\n--- Stage 2: Same-URL PDF Revision, Newly Posted Agenda & New Meeting ---")
        sections.append(format_sync_report(res2, storage=storage))

        # Stage 3: Unchanged (Quiet)
        t3 = MeetingTracker(storage=storage, fetcher=_OfflineFixtureFetcher(stage2_map))
        res3 = t3.sync(now=datetime(2026, 12, 12, 19, 0, tzinfo=timezone.utc))
        sections.append("\n--- Stage 3: Unchanged (Quiet) ---")
        report3 = format_sync_report(res3, storage=storage)
        sections.append(report3 if report3 else "(quiet: no output emitted)")
    finally:
        storage.close()
        if temp_ctx is not None:
            temp_ctx.cleanup()

    return "\n".join(sections)
