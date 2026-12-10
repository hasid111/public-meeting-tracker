import os
import tempfile
import unittest

from lakewood_tracker.cli import main as cli_main
from lakewood_tracker.demo import FIXTURES_DIR, run_offline_demo
from lakewood_tracker.storage import TrackerStorage


class TestOfflineDemo(unittest.TestCase):
    def test_synthetic_fixture_files_exist_and_are_real_pdfs(self):
        pdf_dir = os.path.join(FIXTURES_DIR, "pdfs")
        expected = [
            "agenda_dec07_v1.pdf",
            "agenda_dec07_v2.pdf",
            "agenda_dec21_v1.pdf",
            "agenda_nov16_scan_v1.pdf",
            "agenda_nov16_scan_v2.pdf",
        ]
        for fname in expected:
            path = os.path.join(pdf_dir, fname)
            self.assertTrue(os.path.isfile(path), f"Missing synthetic PDF fixture: {path}")
            with open(path, "rb") as f:
                data = f.read()
            self.assertTrue(data.startswith(b"%PDF-1.4\n"), f"{fname} is not a real PDF")
            self.assertIn(b"%%EOF", data)

    def test_offline_demo_runs_baseline_revision_and_quiet_unchanged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "demo.db")
            output = run_offline_demo(db_path=db_path)

            self.assertIn("SYNTHETIC OFFLINE DEMO", output)
            self.assertIn("Stage 1: Baseline", output)
            self.assertIn("Baseline recorded", output)
            self.assertIn("no_agenda", output)

            self.assertIn("Stage 2: Same-URL PDF Revision", output)
            self.assertIn("[AGENDA_REVISED]", output)
            self.assertIn("[AGENDA_POSTED]", output)
            self.assertIn("[NEW_MEETING]", output)
            self.assertIn("+Item 3: Resolution 44-26 - Lakewood Park Lighting Upgrade", output)
            self.assertIn("Binary-only PDF revision", output)

            self.assertIn("Stage 3: Unchanged", output)
            self.assertIn("(quiet: no output emitted)", output)

            # Verify durable SQLite state
            storage = TrackerStorage(db_path)
            try:
                meetings = storage.list_meetings()
                self.assertEqual(len(meetings), 4)
                v_dec07 = storage.get_agenda_versions(
                    "https://lakewoodoh.gov/events/city-council-meeting-9/"
                )
                self.assertEqual(len(v_dec07), 2)
                self.assertEqual(v_dec07[0]["agenda_url"], v_dec07[1]["agenda_url"])
                self.assertNotEqual(v_dec07[0]["content_sha256"], v_dec07[1]["content_sha256"])
            finally:
                storage.close()

    def test_cli_demo_and_status_commands(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "cli_demo.db")
            rc1 = cli_main(["demo", "--db", db_path])
            self.assertEqual(rc1, 0)
            rc2 = cli_main(["status", "--db", db_path])
            self.assertEqual(rc2, 0)

    def test_offline_demo_refuses_existing_destination_db(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            existing_db = os.path.join(tmpdir, "production.db")
            sentinel = b"EXISTING-PRODUCTION-DATA"
            with open(existing_db, "wb") as f:
                f.write(sentinel)

            with self.assertRaises(FileExistsError):
                run_offline_demo(db_path=existing_db)

            with open(existing_db, "rb") as f:
                self.assertEqual(f.read(), sentinel)

            rc = cli_main(["demo", "--db", existing_db])
            self.assertEqual(rc, 2)
            with open(existing_db, "rb") as f:
                self.assertEqual(f.read(), sentinel)


if __name__ == "__main__":
    unittest.main()
