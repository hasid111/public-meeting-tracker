import os
import tempfile
import unittest

from lakewood_tracker.storage import (
    AgendaSnapshot,
    MeetingSnapshot,
    StaleSyncError,
    TrackerStorage,
)


class TestTrackerStorage(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "tracker.db")
        self.storage = TrackerStorage(self.db_path)

    def tearDown(self):
        self.storage.close()
        self.tmpdir.cleanup()

    def test_baseline_then_changes_then_unchanged_quiet(self):
        # Run 1: Baseline with 1 agenda meeting and 1 no-agenda meeting
        m1_v1 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-9/",
            title="City Council Meeting",
            meeting_date="2026-12-07",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=AgendaSnapshot(
                agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
                content_sha256="aaa111",
                content_length=1200,
                etag='"e1"',
                last_modified="Fri, 04 Dec 2026 19:00:00 GMT",
                extracted_text="Item 1: Budget",
                extraction_method="stdlib_pdf",
            ),
        )
        m2_no_agenda = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-10/",
            title="City Council Meeting",
            meeting_date="2026-12-21",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=None,
        )

        res1 = self.storage.commit_sync(
            observed_at="2026-12-10T19:00:00Z",
            target_months=[(2026, 11), (2026, 12), (2027, 1)],
            meetings=[m1_v1, m2_no_agenda],
        )
        self.assertTrue(res1.is_baseline)
        self.assertEqual(len(res1.changes), 0)
        meetings = {m["canonical_url"]: m for m in self.storage.list_meetings()}
        self.assertEqual(meetings[m1_v1.canonical_url]["agenda_status"], "agenda_posted")
        self.assertEqual(meetings[m2_no_agenda.canonical_url]["agenda_status"], "no_agenda")

        # Run 2: Same-URL PDF revised for m1, agenda newly posted for m2, new meeting m3
        m1_v2 = MeetingSnapshot(
            canonical_url=m1_v1.canonical_url,
            title=m1_v1.title,
            meeting_date=m1_v1.meeting_date,
            meeting_time=m1_v1.meeting_time,
            location=m1_v1.location,
            source_calendar_url=m1_v1.source_calendar_url,
            agenda=AgendaSnapshot(
                agenda_url=m1_v1.agenda.agenda_url,  # SAME URL!
                content_sha256="bbb222",
                content_length=1350,
                etag='"e2"',
                last_modified="Sat, 05 Dec 2026 10:00:00 GMT",
                extracted_text="Item 1: Budget\nItem 2: Parks",
                extraction_method="stdlib_pdf",
            ),
        )
        m2_with_agenda = MeetingSnapshot(
            canonical_url=m2_no_agenda.canonical_url,
            title=m2_no_agenda.title,
            meeting_date=m2_no_agenda.meeting_date,
            meeting_time=m2_no_agenda.meeting_time,
            location=m2_no_agenda.location,
            source_calendar_url=m2_no_agenda.source_calendar_url,
            agenda=AgendaSnapshot(
                agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-21-26.pdf",
                content_sha256="ccc333",
                content_length=900,
                etag='"e3"',
                last_modified=None,
                extracted_text="Item 1: Year-End Resolutions",
                extraction_method="stdlib_pdf",
            ),
        )
        m3_new = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210",
            title="City Council Meeting",
            meeting_date="2027-01-04",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=1&time=month&yr=2027",
            agenda=None,
        )

        res2 = self.storage.commit_sync(
            observed_at="2026-12-11T19:00:00Z",
            target_months=[(2026, 11), (2026, 12), (2027, 1)],
            meetings=[m1_v2, m2_with_agenda, m3_new],
            diff_fn=lambda old, new: f"DIFF:{old.extracted_text}->{new.extracted_text}",
        )
        self.assertFalse(res2.is_baseline)
        change_types = sorted(c.change_type for c in res2.changes)
        self.assertEqual(change_types, ["agenda_posted", "agenda_revised", "new_meeting"])
        revised = [c for c in res2.changes if c.change_type == "agenda_revised"][0]
        self.assertIn("DIFF:Item 1: Budget->Item 1: Budget\nItem 2: Parks", revised.diff_text)

        versions_m1 = self.storage.get_agenda_versions(m1_v1.canonical_url)
        self.assertEqual(len(versions_m1), 2)
        self.assertEqual([v["version_num"] for v in versions_m1], [1, 2])
        self.assertEqual([v["content_sha256"] for v in versions_m1], ["aaa111", "bbb222"])

        # Run 3: Unchanged -> quiet (0 changes, no new agenda versions)
        res3 = self.storage.commit_sync(
            observed_at="2026-12-12T19:00:00Z",
            target_months=[(2026, 11), (2026, 12), (2027, 1)],
            meetings=[m1_v2, m2_with_agenda, m3_new],
        )
        self.assertFalse(res3.is_baseline)
        self.assertEqual(len(res3.changes), 0)
        self.assertEqual(len(self.storage.get_agenda_versions(m1_v1.canonical_url)), 2)

    def test_disappearance_marked_unknown_not_deleted_and_reappearance_not_new(self):
        m1 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-18/",
            title="City Council Meeting",
            meeting_date="2026-11-02",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=11&time=month&yr=2026",
            agenda=None,
        )
        self.storage.commit_sync(
            observed_at="2026-12-10T19:00:00Z",
            target_months=[(2026, 11), (2026, 12), (2027, 1)],
            meetings=[m1],
        )

        # Next month rolls forward; m1 is no longer in calendar window
        res2 = self.storage.commit_sync(
            observed_at="2027-01-05T19:00:00Z",
            target_months=[(2026, 12), (2027, 1), (2027, 2)],
            meetings=[],
        )
        self.assertEqual(len(res2.changes), 0)
        rows = self.storage.list_meetings()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["visibility_status"], "unknown_not_in_window")

        # If m1 reappears later, it becomes active again without firing new_meeting
        res3 = self.storage.commit_sync(
            observed_at="2027-01-06T19:00:00Z",
            target_months=[(2026, 11), (2026, 12), (2027, 1)],
            meetings=[m1],
        )
        self.assertEqual(len(res3.changes), 0)
        rows = self.storage.list_meetings()
        self.assertEqual(rows[0]["visibility_status"], "active")

    def test_commit_is_atomic_on_error(self):
        m1 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-9/",
            title="City Council Meeting",
            meeting_date="2026-12-07",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=AgendaSnapshot(
                agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
                content_sha256="aaa111",
                content_length=1200,
            ),
        )
        self.storage.commit_sync(
            observed_at="2026-12-10T19:00:00Z",
            target_months=[(2026, 12)],
            meetings=[m1],
        )
        m1_v2 = MeetingSnapshot(
            canonical_url=m1.canonical_url,
            title=m1.title,
            meeting_date=m1.meeting_date,
            meeting_time=m1.meeting_time,
            location=m1.location,
            source_calendar_url=m1.source_calendar_url,
            agenda=AgendaSnapshot(
                agenda_url=m1.agenda.agenda_url,
                content_sha256="bbb222",
                content_length=1300,
            ),
        )

        def failing_diff(_old, _new):
            raise RuntimeError("Simulated mid-transaction failure")

        with self.assertRaises(RuntimeError):
            self.storage.commit_sync(
                observed_at="2026-12-11T19:00:00Z",
                target_months=[(2026, 12)],
                meetings=[m1_v2],
                diff_fn=failing_diff,
            )

        # Original version remains intact, no partial run or version 2 committed
        versions = self.storage.get_agenda_versions(m1.canonical_url)
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0]["content_sha256"], "aaa111")

    def test_commit_sync_rejects_stale_concurrent_run_id(self):
        m1 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-9/",
            title="City Council Meeting",
            meeting_date="2026-12-07",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=None,
        )
        m2 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-10/",
            title="City Council Meeting",
            meeting_date="2026-12-21",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=None,
        )

        # Baseline race: both start when latest_run_id is None
        self.assertIsNone(self.storage.get_latest_run_id())
        res1 = self.storage.commit_sync(
            observed_at="2026-12-10T19:00:00Z",
            target_months=[(2026, 12)],
            meetings=[m1],
            expected_latest_run_id=None,
        )
        self.assertEqual(res1.run_id, 1)
        self.assertTrue(res1.is_baseline)
        self.assertEqual(self.storage.get_latest_run_id(), 1)

        with self.assertRaises(StaleSyncError):
            self.storage.commit_sync(
                observed_at="2026-12-10T19:00:05Z",
                target_months=[(2026, 12)],
                meetings=[m2],
                expected_latest_run_id=None,
            )

        # Post-baseline race: writer 2 commits run #2, stale writer with expected=1 is rejected
        res2 = self.storage.commit_sync(
            observed_at="2026-12-10T19:01:00Z",
            target_months=[(2026, 12)],
            meetings=[m1, m2],
            expected_latest_run_id=1,
        )
        self.assertEqual(res2.run_id, 2)
        with self.assertRaises(StaleSyncError):
            self.storage.commit_sync(
                observed_at="2026-12-10T19:01:05Z",
                target_months=[(2026, 12)],
                meetings=[m1],
                expected_latest_run_id=1,
            )

        self.assertEqual(self.storage.get_latest_run_id(), 2)
        self.assertEqual(len(self.storage.list_meetings()), 2)

    def test_agenda_last_verified_at_updates_without_false_revision(self):
        m1_v1 = MeetingSnapshot(
            canonical_url="https://lakewoodoh.gov/events/city-council-meeting-9/",
            title="City Council Meeting",
            meeting_date="2026-12-07",
            meeting_time="7:30 PM",
            location="City Hall Auditorium",
            source_calendar_url="https://lakewoodoh.gov/calendar/?month=12&time=month&yr=2026",
            agenda=AgendaSnapshot(
                agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
                content_sha256="aaa111",
                content_length=1200,
                etag='"e1"',
                last_verified_at="2026-12-10T19:00:00Z",
            ),
        )
        self.storage.commit_sync(
            observed_at="2026-12-10T19:00:00Z",
            target_months=[(2026, 12)],
            meetings=[m1_v1],
        )
        m1_refreshed = MeetingSnapshot(
            canonical_url=m1_v1.canonical_url,
            title=m1_v1.title,
            meeting_date=m1_v1.meeting_date,
            meeting_time=m1_v1.meeting_time,
            location=m1_v1.location,
            source_calendar_url=m1_v1.source_calendar_url,
            agenda=AgendaSnapshot(
                agenda_url=m1_v1.agenda.agenda_url,
                content_sha256="aaa111",
                content_length=1200,
                etag='"e1"',
                last_verified_at="2026-12-18T19:00:00Z",
            ),
        )
        res2 = self.storage.commit_sync(
            observed_at="2026-12-18T19:00:00Z",
            target_months=[(2026, 12)],
            meetings=[m1_refreshed],
        )
        self.assertEqual(len(res2.changes), 0)
        self.assertEqual(len(self.storage.get_agenda_versions(m1_v1.canonical_url)), 1)
        latest = self.storage.get_latest_agenda_snapshot(m1_v1.canonical_url)
        self.assertIsNotNone(latest)
        self.assertEqual(latest.last_verified_at, "2026-12-18T19:00:00Z")


if __name__ == "__main__":
    unittest.main()
