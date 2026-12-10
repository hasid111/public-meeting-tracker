from datetime import datetime, timezone
import os
import unittest

from lakewood_tracker.parser import (
    ParseError,
    build_calendar_month_url,
    canonicalize_event_url,
    is_regular_city_council_meeting,
    parse_calendar_page,
    parse_event_page,
    target_calendar_months,
)


SAMPLE_CALENDAR_HTML = """<!DOCTYPE html>
<html>
<head><title>Calendar - City of Lakewood, Ohio</title></head>
<body>
<div class="mc-main calendar month mc-fb7959c27689f9c2d461afd71aff8266">
<script type="application/ld+json">
[
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "City Council Meeting",
    "url": "https://lakewoodoh.gov/events/city-council-meeting-9/",
    "startDate": "2026-12-07T19:30:00-05:00",
    "location": {"@type": "Place", "name": "City Hall Auditorium"}
  },
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "City Council Meeting",
    "url": "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
    "startDate": "2026-12-28T19:30:00-05:00",
    "location": {"@type": "Place", "name": "City Hall Auditorium"}
  },
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "Committee of the Whole Meeting",
    "url": "https://lakewoodoh.gov/events/committee-of-the-whole-meeting-6/",
    "startDate": "2026-11-30T18:00:00-05:00"
  },
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "Youth Council Meeting",
    "url": "https://lakewoodoh.gov/events/youth-council-meeting-5/",
    "startDate": "2026-12-10T17:00:00-05:00"
  },
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "Finance Committee Meeting",
    "url": "https://lakewoodoh.gov/events/finance-committee-meeting-8/",
    "startDate": "2026-12-07T18:00:00-05:00"
  },
  {
    "@context": "https://schema.org",
    "@type": "Event",
    "name": "Special City Council Meeting",
    "url": "https://lakewoodoh.gov/events/city-council-meeting-99/",
    "startDate": "2026-12-15T18:00:00-05:00"
  }
]
</script>
<article class="calendar-event">
  <h3 class="event-title summary">
    <a href="https://lakewoodoh.gov/events/city-council-meeting-10/">
      <div class="event-title-container">City Council Meeting <br> 7:30 PM</div>
    </a>
  </h3>
</article>
</div>
</body>
</html>
"""

SAMPLE_EVENT_WITH_AGENDA = """<!DOCTYPE html>
<html>
<body>
<h1 class="elementor-heading-title"> City Council Meeting</h1>
<article class="mc-event">
  <div class="mc-event-container">
    <div class="event-layout">
      <div class="event-main">
        <h2>Agenda</h2>
        <p><a href="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf">December 7, 2026 - Lakewood City Council Agenda</a></p>
        <p><a href="https://evil.example.com/fake.pdf">External PDF</a></p>
        <p>City Council meets on the first and third Mondays each month at 7:30 PM.</p>
      </div>
      <aside class="event-sidebar">
        <h2>Event Details</h2>
        <h3>Date</h3>
        <p>December 7, 2026</p>
        <h3>Time</h3>
        <p>7:30 PM</p>
        <h3>Location</h3>
        <p>City Hall Auditorium<br>12650 Detroit Ave.<br>Lakewood, OH 44107</p>
      </aside>
    </div>
  </div>
</article>
</body>
</html>
"""

SAMPLE_EVENT_NO_AGENDA = """<!DOCTYPE html>
<html>
<body>
<h1 class="elementor-heading-title"> City Council Meeting</h1>
<article class="mc-event">
  <div class="mc-event-container">
    <div class="event-layout">
      <div class="event-main">
        <p>City Council meets on the first and third Mondays each month at 7:30 PM.</p>
      </div>
      <aside class="event-sidebar">
        <h2>Event Details</h2>
        <h3>Date</h3>
        <p>December 21, 2026</p>
        <h3>Time</h3>
        <p>7:30 PM</p>
        <h3>Location</h3>
        <p>City Hall Auditorium<br>12650 Detroit Ave.<br>Lakewood, OH 44107</p>
      </aside>
    </div>
  </div>
</article>
</body>
</html>
"""


class TestCalendarMonthsAndFiltering(unittest.TestCase):
    def test_target_calendar_months_cleveland_time_and_year_boundary(self):
        # Dec 10, 2026 UTC -> Cleveland Dec 2026 -> (Nov 2026, Dec 2026, Jan 2027)
        now = datetime(2026, 12, 10, 19, 12, tzinfo=timezone.utc)
        self.assertEqual(
            target_calendar_months(now),
            [(2026, 11), (2026, 12), (2027, 1)],
        )

    def test_target_calendar_months_respects_est_midnight_rollover(self):
        # 2026-12-01 02:00 UTC is still 2026-11-30 21:00 EST in Cleveland!
        now = datetime(2026, 12, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(
            target_calendar_months(now),
            [(2026, 10), (2026, 11), (2026, 12)],
        )

    def test_build_calendar_month_url(self):
        self.assertEqual(
            build_calendar_month_url(2026, 11),
            "https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026",
        )

    def test_canonicalize_event_url_preserves_mc_id(self):
        self.assertEqual(
            canonicalize_event_url("https://www.lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210&utm=1#top"),
            "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
        )
        self.assertEqual(
            canonicalize_event_url("https://lakewoodoh.gov/events/city-council-meeting-9"),
            "https://lakewoodoh.gov/events/city-council-meeting-9/",
        )

    def test_regular_city_council_filter(self):
        self.assertTrue(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/city-council-meeting-9/",
                "City Council Meeting",
            )
        )
        self.assertTrue(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
                "City Council Meeting",
            )
        )
        self.assertFalse(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/youth-council-meeting-5/",
                "Youth Council Meeting",
            )
        )
        self.assertFalse(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/finance-committee-meeting-8/",
                "Finance Committee Meeting",
            )
        )
        self.assertFalse(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/city-council-meeting-canceled/",
                "City Council Meeting - Canceled",
            )
        )
        self.assertFalse(
            is_regular_city_council_meeting(
                "https://lakewoodoh.gov/events/city-council-meeting-99/",
                "Special City Council Meeting",
            )
        )


class TestCalendarAndEventParsers(unittest.TestCase):
    def test_parse_calendar_page_extracts_only_regular_council_meetings(self):
        refs = parse_calendar_page(
            SAMPLE_CALENDAR_HTML, "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        )
        urls = [r.canonical_url for r in refs]
        self.assertEqual(
            urls,
            [
                "https://lakewoodoh.gov/events/city-council-meeting-9/",
                "https://lakewoodoh.gov/events/city-council-meeting-10/",
                "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
            ],
        )

    def test_parse_calendar_page_rejects_empty_or_corrupt_html(self):
        with self.assertRaises(ParseError):
            parse_calendar_page("", "https://lakewoodoh.gov/calendar/")
        with self.assertRaises(ParseError):
            parse_calendar_page("<html><body>502 Bad Gateway</body></html>", "https://lakewoodoh.gov/calendar/")

    def test_parse_event_page_with_agenda(self):
        event = parse_event_page(
            SAMPLE_EVENT_WITH_AGENDA,
            "https://lakewoodoh.gov/events/city-council-meeting-9/",
        )
        self.assertEqual(event.title, "City Council Meeting")
        self.assertEqual(event.meeting_date, "2026-12-07")
        self.assertEqual(event.meeting_time, "7:30 PM")
        self.assertIn("City Hall Auditorium", event.location)
        self.assertTrue(event.has_agenda)
        self.assertEqual(
            event.agenda_urls,
            ["https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf"],
        )

    def test_parse_event_page_without_agenda(self):
        event = parse_event_page(
            SAMPLE_EVENT_NO_AGENDA,
            "https://lakewoodoh.gov/events/city-council-meeting-10/",
        )
        self.assertEqual(event.title, "City Council Meeting")
        self.assertEqual(event.meeting_date, "2026-12-21")
        self.assertEqual(event.meeting_time, "7:30 PM")
        self.assertFalse(event.has_agenda)
        self.assertEqual(event.agenda_urls, [])

    def test_parse_event_page_rejects_corrupt_html(self):
        with self.assertRaises(ParseError):
            parse_event_page("<html><body>Error</body></html>", "https://lakewoodoh.gov/events/city-council-meeting-9/")

    def test_parse_calendar_page_normalizes_iso_start_date(self):
        refs = parse_calendar_page(
            SAMPLE_CALENDAR_HTML, "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        )
        by_url = {r.canonical_url: r for r in refs}
        self.assertEqual(
            by_url["https://lakewoodoh.gov/events/city-council-meeting-9/"].start_date,
            "2026-12-07",
        )

    def test_parse_calendar_page_explicitly_empty_vs_partial_html(self):
        url = "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        explicitly_empty_jsonld = (
            "<!DOCTYPE html><html><body>"
            '<div class="mc-main calendar month">'
            '<script type="application/ld+json">[]</script>'
            "</div></body></html>"
        )
        self.assertEqual(parse_calendar_page(explicitly_empty_jsonld, url), [])

        explicitly_empty_table = (
            "<!DOCTYPE html><html><body>"
            '<div class="mc-main calendar month">'
            '<table class="my-calendar-table"><tbody><tr>'
            '<td><span class="mc-date no-events">1</span></td>'
            "</tr></tbody></table>"
            "</div></body></html>"
        )
        self.assertEqual(parse_calendar_page(explicitly_empty_table, url), [])

        # Partial / truncated HTML bodies must fail closed with ParseError
        partial_cases = [
            # Truncated before closing mc-main / body / html
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><script type="application/ld+json">[]</script>',
            # Truncated inside JSON-LD script
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><script type="application/ld+json">[{"@type":"Event"',
            # Malformed JSON-LD inside mc-main
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><script type="application/ld+json">{bad json</script></div></body></html>',
            # Empty mc-main shell without table, content, or JSON-LD
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"></div></body></html>',
            # Closed grid class with no day cell, no event data, and no explicit empty marker
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><table class="my-calendar-table"></table></div></body></html>',
            # Closed grid table with only header/empty row and no day cell
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><table class="my-calendar-table"><thead><tr><th>Sun</th></tr></thead><tbody><tr></tr></tbody></table></div></body></html>',
            # Closed mc-content wrapper with no day cell, no event data, and no explicit empty marker
            '<!DOCTYPE html><html><body><div class="mc-main calendar month"><div class="mc-content"></div></div></body></html>',
        ]
        for body in partial_cases:
            with self.subTest(body=body[:80]):
                with self.assertRaises(ParseError):
                    parse_calendar_page(body, url)

        # Explicit recognized empty marker remains valid
        explicitly_empty_marker = (
            "<!DOCTYPE html><html><body>"
            '<div class="mc-main calendar month">'
            '<p class="mc-no-events">No events found.</p>'
            "</div></body></html>"
        )
        self.assertEqual(parse_calendar_page(explicitly_empty_marker, url), [])

    def test_parse_calendar_page_filters_spillover_day_outside_queried_month(self):
        jan_html = """<!DOCTYPE html>
<html><body>
<div class="mc-main calendar month">
<script type="application/ld+json">
[
  {
    "@type": "Event",
    "name": "City Council Meeting",
    "url": "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
    "startDate": "2027-01-04T19:30:00-05:00"
  },
  {
    "@type": "Event",
    "name": "City Council Meeting",
    "url": "https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2212",
    "startDate": "2027-02-01T19:30:00-05:00"
  }
]
</script>
<table class="my-calendar-table"><tbody><tr>
  <td class="mc-events monday nextmonth has-events">
    <article class="calendar-event">
      <a href="https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2212">City Council Meeting 7:30 PM</a>
    </article>
  </td>
  <td class="mc-events monday nextmonth has-events">
    <article class="calendar-event">
      <a href="https://lakewoodoh.gov/events/city-council-meeting-99/">City Council Meeting 7:30 PM</a>
    </article>
  </td>
</tr></tbody></table>
</div>
</body></html>"""
        refs = parse_calendar_page(
            jan_html, "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
        )
        self.assertEqual(
            [r.canonical_url for r in refs],
            ["https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210"],
        )

    def test_parse_calendar_page_rejects_month_switcher_mismatch(self):
        mismatched = """<!DOCTYPE html><html><body>
<div class="mc-main calendar month">
  <form class="mc-date-switcher">
    <select name="month"><option value="12" selected="selected">December</option></select>
    <select name="yr"><option value="2026" selected="selected">2026</option></select>
  </form>
  <script type="application/ld+json">[]</script>
</div></body></html>"""
        with self.assertRaises(ParseError):
            parse_calendar_page(
                mismatched, "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
            )

    def test_parse_calendar_page_with_local_live_fixture_structure(self):
        tmpdir = os.environ.get("TMPDIR", "")
        fixture_path = os.path.join(tmpdir, "lakewood-calendar.html") if tmpdir else ""
        if not fixture_path or not os.path.isfile(fixture_path):
            self.skipTest("Local raw live calendar fixture not present in $TMPDIR")
        with open(fixture_path, "r", encoding="utf-8", errors="replace") as f:
            html = f.read()
        refs = parse_calendar_page(
            html, "https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026"
        )
        self.assertEqual(
            [r.canonical_url for r in refs],
            [
                "https://lakewoodoh.gov/events/city-council-meeting-9/",
                "https://lakewoodoh.gov/events/city-council-meeting-10/",
            ],
        )
        self.assertEqual([r.start_date for r in refs], ["2026-12-07", "2026-12-21"])
        # Wrong month query against Dec 2026 real HTML must fail closed
        with self.assertRaises(ParseError):
            parse_calendar_page(
                html, "https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027"
            )

    def test_parse_event_page_rejects_partial_or_malformed_markup(self):
        url = "https://lakewoodoh.gov/events/city-council-meeting-9/"
        bad_cases = [
            # Missing event-main (only mc-event-container)
            '<html><body><div class="mc-event-container"></div></body></html>',
            # Sidebar only, missing event-main
            '<html><body><aside class="event-sidebar"><h3>Date</h3><p>December 7, 2026</p></aside></body></html>',
            # Truncated inside event-main (no closing tags)
            '<html><body><div class="mc-event-container"><div class="event-main"><p>Partial',
            # Empty event-main
            '<html><body><div class="mc-event-container"><div class="event-main">   </div></div></body></html>',
            # Missing closing body/html (partial response)
            '<html><body><div class="mc-event-container"><div class="event-main"><p>Details</p></div></div>',
        ]
        for body in bad_cases:
            with self.subTest(body=body[:60]):
                with self.assertRaises(ParseError):
                    parse_event_page(body, url)


if __name__ == "__main__":
    unittest.main()
