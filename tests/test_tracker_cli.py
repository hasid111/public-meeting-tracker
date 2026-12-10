from datetime import datetime, timedelta, timezone
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from lakewood_tracker.cli import main as cli_main
from lakewood_tracker.net import FetchError, FetchResponse, MAX_PDF_BYTES
from lakewood_tracker.parser import ParseError
from lakewood_tracker.pdf_diff import build_minimal_pdf, sha256_bytes
from lakewood_tracker.storage import MeetingSnapshot, StaleSyncError, TrackerStorage
from lakewood_tracker.tracker import MeetingTracker, format_sync_report


class FakeFetcher:
    """Deterministic in-memory fetcher simulating HTTP 200/304 and failures."""

    def __init__(self, responses: dict[str, tuple[bytes, dict[str, str]]]):
        self.responses = responses
        self.calls: list[tuple[str, str | None, str | None]] = []
        self.max_bytes_by_url: dict[str, int] = {}

    def fetch(
        self,
        url: str,
        *,
        max_bytes: int = 0,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = "*/*",
    ) -> FetchResponse:
        self.calls.append((url, etag, last_modified))
        self.max_bytes_by_url[url] = max_bytes
        if url not in self.responses:
            raise FetchError(f"Simulated 404 for {url}")
        entry = self.responses[url]
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, FetchResponse):
            return entry
        body, headers = entry
        if etag and headers.get("ETag") == etag:
            return FetchResponse(
                url=url,
                final_url=url,
                status=304,
                body=b"",
                headers=headers,
                not_modified=True,
            )
        return FetchResponse(
            url=url,
            final_url=url,
            status=200,
            body=body,
            headers=headers,
            not_modified=False,
        )


def _cal_html(events: list[tuple[str, str, str]]) -> bytes:
    items = [
        {
            "@context": "https://schema.org",
            "@type": "Event",
            "name": title,
            "url": url,
            "startDate": start,
        }
        for title, url, start in events
    ]
    html = (
        '<html><body><div class="mc-main calendar">'
        f'<script type="application/ld+json">{json.dumps(items)}</script>'
        "</div></body></html>"
    )
    return html.encode("utf-8")


def _event_html(title: str, date_str: str, pdf_url: str | None = None) -> bytes:
    agenda_block = (
        f'<h2>Agenda</h2><p><a href="{pdf_url}">Agenda PDF</a></p>'
        if pdf_url
        else ""
    )
    html = f"""<html><body>
    <h1>{title}</h1>
    <div class="mc-event-container">
      <div class="event-main">{agenda_block}<p>Regular meeting details.</p></div>
      <aside class="event-sidebar">
        <h3>Date</h3><p>{date_str}</p>
        <h3>Time</h3><p>7:30 PM</p>
        <h3>Location</h3><p>City Hall Auditorium</p>
      </aside>
    </div></body></html>"""
    return html.encode("utf-8")


class TestMeetingTracker(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "tracker.db")
        self.now = datetime(2026, 12, 10, 19, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_baseline_same_url_revision_and_quiet_unchanged(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        ev10 = "https://lakewoodoh.gov/events/city-council-meeting-10/"
        pdf9 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"

        pdf_v1 = build_minimal_pdf(["City Council Agenda", "Item 1: Ordinance 10-26"])
        pdf_v2 = build_minimal_pdf(
            ["City Council Agenda", "Item 1: Ordinance 10-26", "Item 2: Resolution 22-26"]
        )

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (
                    _cal_html(
                        [
                            ("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00"),
                            ("City Council Meeting", ev10, "2026-12-21T19:30:00-05:00"),
                            (
                                "Finance Committee Meeting",
                                "https://lakewoodoh.gov/events/finance-committee-meeting-8/",
                                "2026-12-07T18:00:00-05:00",
                            ),
                        ]
                    ),
                    {},
                ),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf9), {"ETag": '"ev9-1"'}),
                ev10: (_event_html("City Council Meeting", "December 21, 2026", None), {"ETag": '"ev10-1"'}),
                pdf9: (pdf_v1, {"ETag": '"pdf9-1"'}),
            }
        )

        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            res1 = tracker.sync(now=self.now)
            self.assertTrue(res1.is_baseline)
            self.assertEqual(res1.meetings_in_window, 2)
            report1 = format_sync_report(res1)
            self.assertIn("Baseline recorded", report1)

            # Same-URL PDF replacement detected on subsequent run
            fetcher.responses[pdf9] = (pdf_v2, {"ETag": '"pdf9-2"'})
            res2 = tracker.sync(now=self.now)
            self.assertFalse(res2.is_baseline)
            self.assertEqual(len(res2.changes), 1)
            self.assertEqual(res2.changes[0].change_type, "agenda_revised")
            self.assertIn("+Item 2: Resolution 22-26", res2.changes[0].diff_text)
            report2 = format_sync_report(res2)
            self.assertIn("AGENDA_REVISED", report2)

            # Unchanged run -> quiet output!
            res3 = tracker.sync(now=self.now)
            self.assertEqual(len(res3.changes), 0)
            self.assertEqual(format_sync_report(res3), "")
        finally:
            storage.close()

    def test_fetch_failure_is_atomic_and_preserves_prior_state(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", None), {}),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            tracker.sync(now=self.now)

            # Corrupt/failing next month fetch -> must fail before committing anything
            fetcher.responses[jan_url] = FetchError("HTTP 503 Service Unavailable")
            with self.assertRaises(FetchError):
                tracker.sync(now=self.now)

            # Prior state completely intact, still only 1 run recorded
            rows = storage.list_meetings()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["visibility_status"], "active")
            run_count = storage.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
            self.assertEqual(run_count, 1)
        finally:
            storage.close()

    def test_large_valid_pdf_is_hashed_with_96_mib_cap_and_skips_heavy_extraction(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        pdf9 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/BIG-SCAN.pdf"

        # Valid PDF larger than extraction input caps (9 MiB > 8 MiB stdlib cap), well within 96 MiB fetch cap
        big_valid_pdf = b"%PDF-1.4\n%" + (b"0" * (9 * 1024 * 1024)) + b"\n%%EOF\n"

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf9), {}),
                pdf9: (big_valid_pdf, {"Content-Type": "application/pdf"}),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            res = tracker.sync(now=self.now)
            self.assertTrue(res.is_baseline)
            self.assertEqual(fetcher.max_bytes_by_url[pdf9], MAX_PDF_BYTES)
            self.assertEqual(MAX_PDF_BYTES, 96 * 1024 * 1024)
            snap = storage.get_latest_agenda_snapshot(ev9)
            self.assertIsNotNone(snap)
            self.assertEqual(snap.content_sha256, sha256_bytes(big_valid_pdf))
            self.assertEqual(snap.content_length, len(big_valid_pdf))
            self.assertIsNone(snap.extracted_text)
            self.assertEqual(snap.extraction_method, "none")
        finally:
            storage.close()

    def test_html_impostor_at_pdf_url_is_rejected_before_hashing(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        pdf9 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"

        html_impostor = b"<!DOCTYPE html><html><body><h1>Page Not Found</h1></body></html>"
        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf9), {}),
                pdf9: (html_impostor, {"Content-Type": "text/html; charset=utf-8"}),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            with mock.patch("lakewood_tracker.tracker.sha256_bytes", wraps=sha256_bytes) as spy_hash:
                with self.assertRaises(FetchError):
                    tracker.sync(now=self.now)
                spy_hash.assert_not_called()
            self.assertEqual(storage.list_meetings(), [])
        finally:
            storage.close()

    def test_unsolicited_304_for_pdf_is_rejected_before_hashing(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        pdf9 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"

        unsolicited_304 = FetchResponse(
            url=pdf9,
            final_url=pdf9,
            status=304,
            body=b"",
            headers={},
            not_modified=True,
        )
        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf9), {}),
                pdf9: unsolicited_304,
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            with mock.patch("lakewood_tracker.tracker.sha256_bytes", wraps=sha256_bytes) as spy_hash:
                with self.assertRaises(FetchError):
                    tracker.sync(now=self.now)
                spy_hash.assert_not_called()
            self.assertEqual(storage.list_meetings(), [])
        finally:
            storage.close()

    def test_calendar_and_event_validate_http_status_and_effective_resource(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"

        base_responses = {
            nov_url: (_cal_html([]), {}),
            dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
            jan_url: (_cal_html([]), {}),
            ev9: (_event_html("City Council Meeting", "December 7, 2026", None), {}),
        }

        # 1. Verified canonical host alias www.lakewoodoh.gov is allowed for calendar & event
        alias_responses = dict(base_responses)
        alias_responses[dec_url] = FetchResponse(
            url=dec_url,
            final_url="https://www.lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            status=200,
            body=base_responses[dec_url][0],
            headers={"Content-Type": "text/html; charset=utf-8"},
            not_modified=False,
        )
        alias_responses[ev9] = FetchResponse(
            url=ev9,
            final_url="https://www.lakewoodoh.gov/events/city-council-meeting-9/",
            status=200,
            body=base_responses[ev9][0],
            headers={"Content-Type": "text/html; charset=utf-8"},
            not_modified=False,
        )
        storage = TrackerStorage(self.db_path)
        try:
            res = MeetingTracker(storage=storage, fetcher=FakeFetcher(alias_responses)).sync(now=self.now)
            self.assertEqual(res.meetings_in_window, 1)
        finally:
            storage.close()

        # 2. Invalid statuses and wrong effective resources must raise FetchError
        invalid_overrides = [
            # Non-200 status on calendar
            (dec_url, FetchResponse(url=dec_url, final_url=dec_url, status=204, body=b"", headers={})),
            # Calendar redirected to homepage
            (dec_url, FetchResponse(url=dec_url, final_url="https://lakewoodoh.gov/", status=200, body=base_responses[dec_url][0], headers={})),
            # Calendar redirected to wrong month query
            (jan_url, FetchResponse(url=jan_url, final_url=dec_url, status=200, body=_cal_html([]), headers={})),
            # Non-200 status on event page
            (ev9, FetchResponse(url=ev9, final_url=ev9, status=204, body=b"", headers={})),
            # Event redirected to wrong event/path
            (ev9, FetchResponse(url=ev9, final_url="https://lakewoodoh.gov/events/", status=200, body=base_responses[ev9][0], headers={})),
        ]
        for idx, (override_url, bad_resp) in enumerate(invalid_overrides):
            with self.subTest(case=idx):
                db_i = os.path.join(self.tmpdir.name, f"bad_{idx}.db")
                resp_map = dict(base_responses)
                resp_map[override_url] = bad_resp
                st = TrackerStorage(db_i)
                try:
                    with self.assertRaises(FetchError):
                        MeetingTracker(storage=st, fetcher=FakeFetcher(resp_map)).sync(now=self.now)
                    self.assertEqual(st.list_meetings(), [])
                finally:
                    st.close()

    def test_malformed_event_page_does_not_silently_clear_existing_agenda(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        pdf9 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"
        pdf_v1 = build_minimal_pdf(["City Council Agenda", "Item 1: Ordinance 10-26"])

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf9), {"ETag": '"ev9-1"'}),
                pdf9: (pdf_v1, {"ETag": '"pdf9-1"'}),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            tracker.sync(now=self.now)

            # Event page returns malformed/truncated body (missing event-main) with new ETag
            fetcher.responses[ev9] = (
                b'<html><body><div class="mc-event-container"></div></body></html>',
                {"ETag": '"ev9-broken"'},
            )
            with self.assertRaises(ParseError):
                tracker.sync(now=self.now)

            meeting = storage.get_meeting(ev9)
            self.assertIsNotNone(meeting)
            self.assertEqual(meeting["agenda_status"], "agenda_posted")
            self.assertEqual(meeting["current_agenda_url"], pdf9)
        finally:
            storage.close()

    def test_pdf_conditional_trusts_only_strong_etag_and_refreshes_periodically(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        ev10 = "https://lakewoodoh.gov/events/city-council-meeting-10/"
        pdf_strong = "https://lakewoodoh.gov/wp-content/uploads/2026/12/STRONG.pdf"
        pdf_weak = "https://lakewoodoh.gov/wp-content/uploads/2026/12/WEAK.pdf"

        pdf_v1 = build_minimal_pdf(["Agenda v1"])
        pdf_weak_v1 = build_minimal_pdf(["Weak Agenda v1"])
        pdf_weak_v2 = build_minimal_pdf(["Weak Agenda v2"])

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (
                    _cal_html(
                        [
                            ("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00"),
                            ("City Council Meeting", ev10, "2026-12-21T19:30:00-05:00"),
                        ]
                    ),
                    {},
                ),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", pdf_strong), {"ETag": '"ev9-1"'}),
                ev10: (_event_html("City Council Meeting", "December 21, 2026", pdf_weak), {"ETag": '"ev10-1"'}),
                pdf_strong: (
                    pdf_v1,
                    {"ETag": '"strong-1"', "Last-Modified": "Fri, 04 Dec 2026 19:00:00 GMT"},
                ),
                pdf_weak: (
                    pdf_weak_v1,
                    {"ETag": 'W/"weak-1"', "Last-Modified": "Fri, 04 Dec 2026 19:00:00 GMT"},
                ),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(
                storage=storage,
                fetcher=fetcher,
                pdf_refresh_interval=timedelta(days=7),
            )
            tracker.sync(now=self.now)

            # Day 1: strong ETag PDF sends ONLY strong ETag (no Last-Modified);
            # weak ETag PDF fetches unconditionally and catches same-ETag replacement!
            fetcher.calls.clear()
            fetcher.responses[pdf_weak] = (
                pdf_weak_v2,
                {"ETag": 'W/"weak-1"', "Last-Modified": "Fri, 04 Dec 2026 19:00:00 GMT"},
            )
            res2 = tracker.sync(now=self.now + timedelta(days=1))
            pdf_strong_calls = [c for c in fetcher.calls if c[0] == pdf_strong]
            pdf_weak_calls = [c for c in fetcher.calls if c[0] == pdf_weak]
            self.assertEqual(pdf_strong_calls, [(pdf_strong, '"strong-1"', None)])
            self.assertEqual(pdf_weak_calls, [(pdf_weak, None, None)])
            self.assertEqual(len(res2.changes), 1)
            self.assertEqual(res2.changes[0].meeting_url, ev10)
            self.assertEqual(res2.changes[0].change_type, "agenda_revised")

            # Day 8 (>= 7 days): periodic unconditional refresh for strong-ETag PDF
            fetcher.calls.clear()
            res3 = tracker.sync(now=self.now + timedelta(days=8))
            pdf_strong_calls = [c for c in fetcher.calls if c[0] == pdf_strong]
            self.assertEqual(pdf_strong_calls, [(pdf_strong, None, None)])
            self.assertEqual(len(res3.changes), 0)

            # Day 9 (1 day after refresh): back to strong-ETag conditional 304 to save bandwidth
            fetcher.calls.clear()
            res4 = tracker.sync(now=self.now + timedelta(days=9))
            pdf_strong_calls = [c for c in fetcher.calls if c[0] == pdf_strong]
            self.assertEqual(pdf_strong_calls, [(pdf_strong, '"strong-1"', None)])
            self.assertEqual(len(res4.changes), 0)
        finally:
            storage.close()

    def test_tracker_rejects_stale_concurrent_commit_during_fetch(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev9 = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        ev10 = "https://lakewoodoh.gov/events/city-council-meeting-10/"

        base_fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (_cal_html([("City Council Meeting", ev9, "2026-12-07T19:30:00-05:00")]), {}),
                jan_url: (_cal_html([]), {}),
                ev9: (_event_html("City Council Meeting", "December 7, 2026", None), {}),
            }
        )

        class ConcurrentInjectingFetcher:
            def __init__(self, inner, db_path):
                self.inner = inner
                self.db_path = db_path
                self.injected = False

            def fetch(self, url, **kwargs):
                resp = self.inner.fetch(url, **kwargs)
                if not self.injected and url == ev9:
                    self.injected = True
                    other = TrackerStorage(self.db_path)
                    try:
                        other.commit_sync(
                            observed_at="2026-12-10T19:00:01Z",
                            target_months=[(2026, 12)],
                            meetings=[
                                MeetingSnapshot(
                                    canonical_url=ev10,
                                    title="City Council Meeting",
                                    meeting_date="2026-12-21",
                                    meeting_time="7:30 PM",
                                    location="City Hall Auditorium",
                                    source_calendar_url=dec_url,
                                    agenda=None,
                                )
                            ],
                        )
                    finally:
                        other.close()
                return resp

        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(
                storage=storage,
                fetcher=ConcurrentInjectingFetcher(base_fetcher, self.db_path),
            )
            with self.assertRaises(StaleSyncError):
                tracker.sync(now=self.now)
            # Concurrent commit remains intact; stale sync wrote nothing
            urls = [m["canonical_url"] for m in storage.list_meetings()]
            self.assertEqual(urls, [ev10])
            self.assertEqual(storage.get_latest_run_id(), 1)
        finally:
            storage.close()

    def test_event_html_always_fetches_without_validators_and_rejects_unexpected_304(self):
        nov_url = "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026"
        dec_url = "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        jan_url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        ev10 = "https://lakewoodoh.gov/events/city-council-meeting-10/"
        pdf10 = "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-21-26.pdf"
        pdf10_bytes = build_minimal_pdf(["December 21, 2026 Agenda"])

        fetcher = FakeFetcher(
            {
                nov_url: (_cal_html([]), {}),
                dec_url: (
                    _cal_html([("City Council Meeting", ev10, "2026-12-21T19:30:00-05:00")]),
                    {},
                ),
                jan_url: (_cal_html([]), {}),
                ev10: (
                    _event_html("City Council Meeting", "December 21, 2026", None),
                    {"ETag": '"ev10-stale"', "Last-Modified": "Thu, 10 Dec 2026 12:00:00 GMT"},
                ),
            }
        )
        storage = TrackerStorage(self.db_path)
        try:
            tracker = MeetingTracker(storage=storage, fetcher=fetcher)
            tracker.sync(now=self.now)

            # Agenda link added even though server keeps the exact same ETag/Last-Modified
            fetcher.calls.clear()
            fetcher.responses[ev10] = (
                _event_html("City Council Meeting", "December 21, 2026", pdf10),
                {"ETag": '"ev10-stale"', "Last-Modified": "Thu, 10 Dec 2026 12:00:00 GMT"},
            )
            fetcher.responses[pdf10] = (pdf10_bytes, {"ETag": '"pdf10-1"'})

            res2 = tracker.sync(now=self.now + timedelta(days=1))
            ev_calls = [c for c in fetcher.calls if c[0] == ev10]
            self.assertEqual(ev_calls, [(ev10, None, None)])
            self.assertEqual(len(res2.changes), 1)
            self.assertEqual(res2.changes[0].change_type, "agenda_posted")
            self.assertEqual(res2.changes[0].agenda_url, pdf10)

            # Unexpected 304 on event HTML must fail with FetchError even when meeting is already stored
            fetcher.responses[ev10] = FetchResponse(
                url=ev10,
                final_url=ev10,
                status=304,
                body=b"",
                headers={"ETag": '"ev10-stale"'},
                not_modified=True,
            )
            with self.assertRaises(FetchError):
                tracker.sync(now=self.now + timedelta(days=2))
        finally:
            storage.close()


if __name__ == "__main__":
    unittest.main()
