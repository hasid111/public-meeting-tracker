import io
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zlib

from lakewood_tracker import pdf_diff
from lakewood_tracker.pdf_diff import (
    _extract_pdf_text_pdftotext,
    build_minimal_pdf,
    diff_agenda_versions,
    extract_pdf_text,
    sha256_bytes,
)
from lakewood_tracker.storage import AgendaSnapshot


class TestPdfHashingAndDiff(unittest.TestCase):
    def test_synthetic_pdf_is_valid_and_hashes_differ_on_revision(self):
        pdf_v1 = build_minimal_pdf(["Lakewood City Council Agenda", "Item 1: Budget Ordinance"])
        pdf_v2 = build_minimal_pdf(
            ["Lakewood City Council Agenda", "Item 1: Budget Ordinance", "Item 2: Park Lighting"]
        )
        self.assertTrue(pdf_v1.startswith(b"%PDF-1.4\n"))
        self.assertIn(b"%%EOF", pdf_v1)
        self.assertNotEqual(sha256_bytes(pdf_v1), sha256_bytes(pdf_v2))

    def test_extract_text_and_unified_diff_on_text_pdf(self):
        pdf_v1 = build_minimal_pdf(["Lakewood City Council Agenda", "Item 1: Budget Ordinance"])
        pdf_v2 = build_minimal_pdf(
            ["Lakewood City Council Agenda", "Item 1: Budget Ordinance (Amended)", "Item 2: Park Lighting"]
        )
        text1, method1 = extract_pdf_text(pdf_v1)
        text2, method2 = extract_pdf_text(pdf_v2)

        self.assertIn(method1, ("pdftotext", "stdlib_pdf"))
        self.assertIn(method2, ("pdftotext", "stdlib_pdf"))
        self.assertIsNotNone(text1)
        self.assertIn("Item 1: Budget Ordinance", text1)
        self.assertIn("Item 2: Park Lighting", text2)

        snap1 = AgendaSnapshot(
            agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
            content_sha256=sha256_bytes(pdf_v1),
            content_length=len(pdf_v1),
            extracted_text=text1,
            extraction_method=method1,
        )
        snap2 = AgendaSnapshot(
            agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
            content_sha256=sha256_bytes(pdf_v2),
            content_length=len(pdf_v2),
            extracted_text=text2,
            extraction_method=method2,
        )
        diff = diff_agenda_versions(snap1, snap2)
        self.assertIn("-Item 1: Budget Ordinance", diff)
        self.assertIn("+Item 1: Budget Ordinance (Amended)", diff)
        self.assertIn("+Item 2: Park Lighting", diff)

    def test_binary_only_pdf_reports_honestly_without_placeholders(self):
        bin_v1 = build_minimal_pdf(None, binary_only=True, binary_tag="scan-v1")
        bin_v2 = build_minimal_pdf(None, binary_only=True, binary_tag="scan-v2-updated")
        text1, method1 = extract_pdf_text(bin_v1)
        text2, method2 = extract_pdf_text(bin_v2)

        self.assertIsNone(text1)
        self.assertEqual(method1, "none")
        self.assertIsNone(text2)
        self.assertEqual(method2, "none")

        snap1 = AgendaSnapshot(
            agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/SCAN.pdf",
            content_sha256=sha256_bytes(bin_v1),
            content_length=len(bin_v1),
            extracted_text=text1,
            extraction_method=method1,
        )
        snap2 = AgendaSnapshot(
            agenda_url="https://lakewoodoh.gov/wp-content/uploads/2026/12/SCAN.pdf",
            content_sha256=sha256_bytes(bin_v2),
            content_length=len(bin_v2),
            extracted_text=text2,
            extraction_method=method2,
        )
        diff = diff_agenda_versions(snap1, snap2)
        self.assertIn("Binary-only PDF revision", diff)
        self.assertIn(snap1.content_sha256[:12], diff)
        self.assertIn(snap2.content_sha256[:12], diff)

    def test_stdlib_text_extraction_skips_oversized_pdf_cleanly(self):
        big_pdf = b"%PDF-1.4\n" + (b"0" * 1024)
        text, method = extract_pdf_text(big_pdf, prefer_pdftotext=False, max_stdlib_bytes=512)
        self.assertIsNone(text)
        self.assertEqual(method, "none")

    def test_stdlib_text_extraction_bounds_total_decompression_and_text(self):
        # Craft a compressed stream that would expand well beyond max_decompressed_bytes
        huge_stream_plain = b"BT (" + (b"A" * 20000) + b") Tj ET\n"
        compressed = zlib.compress(huge_stream_plain)
        pdf = (
            b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n"
            + compressed
            + b"\nendstream\nendobj\n%%EOF\n"
        )
        text, method = extract_pdf_text(
            pdf,
            prefer_pdftotext=False,
            max_decompressed_bytes=256,
            max_text_chars=128,
        )
        # Decompression stops at budget; output is either None or bounded <= 128 chars
        if text is not None:
            self.assertLessEqual(len(text), 128)
            self.assertEqual(method, "stdlib_pdf")
        else:
            self.assertEqual(method, "none")

    def test_stdlib_text_extraction_bounds_text_chars_on_many_lines(self):
        pdf = build_minimal_pdf([f"Item {i}: Ordinance {i:03d}-26 Budget Amendment" for i in range(50)])
        text, method = extract_pdf_text(pdf, prefer_pdftotext=False, max_text_chars=120)
        self.assertEqual(method, "stdlib_pdf")
        self.assertIsNotNone(text)
        self.assertLessEqual(len(text), 120)

    def test_pdftotext_skips_oversized_input_and_bounds_pages_and_output(self):
        big_pdf = b"%PDF-1.4\n" + (b"0" * 1024)
        with mock.patch("shutil.which", return_value="/usr/bin/pdftotext"), mock.patch(
            "subprocess.Popen"
        ) as popen_mock:
            text, method = extract_pdf_text(
                big_pdf,
                prefer_pdftotext=True,
                max_pdftotext_bytes=512,
                max_stdlib_bytes=512,
            )
            popen_mock.assert_not_called()
        self.assertIsNone(text)
        self.assertEqual(method, "none")

        small_pdf = build_minimal_pdf(["Agenda Line 1"])
        fake_proc = mock.Mock()
        fake_proc.stdin = io.BytesIO()
        fake_proc.stdout = io.BytesIO(b"Agenda " * 200)
        fake_proc.returncode = 0
        fake_proc.poll.return_value = 0
        fake_proc.wait.return_value = 0
        with mock.patch("shutil.which", return_value="/usr/bin/pdftotext"), mock.patch(
            "subprocess.Popen", return_value=fake_proc
        ) as popen_mock:
            text, method = extract_pdf_text(
                small_pdf,
                prefer_pdftotext=True,
                max_text_chars=100,
            )
            cmd = popen_mock.call_args[0][0]
            kwargs = popen_mock.call_args[1]
            self.assertIn("-f", cmd)
            self.assertIn("-l", cmd)
            self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
        self.assertEqual(method, "pdftotext")
        self.assertIsNotNone(text)
        self.assertLessEqual(len(text), 100)

    def _write_fake_pdftotext(self, tmpdir: str, body: str) -> str:
        script_path = os.path.join(tmpdir, "fake_pdftotext.py")
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(f"#!{sys.executable}\n{body}\n")
        os.chmod(script_path, os.stat(script_path).st_mode | stat.S_IXUSR)
        return script_path

    def test_pdftotext_kills_subprocess_on_output_cap(self):
        small_pdf = build_minimal_pdf(["Agenda Line 1"])
        with tempfile.TemporaryDirectory() as tmpdir:
            script = self._write_fake_pdftotext(
                tmpdir,
                (
                    "import sys\n"
                    "chunk = b'Agenda Item 1234567890\\n' * 256\n"
                    "while True:\n"
                    "    sys.stdout.buffer.write(chunk)\n"
                    "    sys.stdout.buffer.flush()\n"
                ),
            )
            start = time.monotonic()
            with mock.patch("shutil.which", return_value=script):
                text = _extract_pdf_text_pdftotext(
                    small_pdf,
                    max_text_chars=100,
                    timeout_seconds=5.0,
                )
            elapsed = time.monotonic() - start
        self.assertIsNotNone(text)
        self.assertLessEqual(len(text), 100)
        self.assertLess(elapsed, 2.0)

    def test_pdftotext_respects_timeout_and_kills_hung_subprocess(self):
        small_pdf = build_minimal_pdf(["Agenda Line 1"])
        with tempfile.TemporaryDirectory() as tmpdir:
            script = self._write_fake_pdftotext(
                tmpdir,
                (
                    "import time\n"
                    "time.sleep(30)\n"
                ),
            )
            start = time.monotonic()
            with mock.patch("shutil.which", return_value=script):
                text = _extract_pdf_text_pdftotext(
                    small_pdf,
                    max_text_chars=100,
                    timeout_seconds=0.25,
                )
            elapsed = time.monotonic() - start
        self.assertIsNone(text)
        self.assertLess(elapsed, 2.0)

    def test_pdftotext_does_not_collect_unbounded_stderr(self):
        small_pdf = build_minimal_pdf(["Agenda Line 1"])
        with tempfile.TemporaryDirectory() as tmpdir:
            script = self._write_fake_pdftotext(
                tmpdir,
                (
                    "import sys\n"
                    "sys.stdin.buffer.read()\n"
                    "sys.stderr.buffer.write(b'WARN ' * 200000)\n"
                    "sys.stderr.buffer.flush()\n"
                    "sys.stdout.buffer.write(b'Agenda Item Clean\\n')\n"
                    "sys.stdout.buffer.flush()\n"
                ),
            )
            with mock.patch("shutil.which", return_value=script):
                text = _extract_pdf_text_pdftotext(
                    small_pdf,
                    max_text_chars=100,
                    timeout_seconds=5.0,
                )
        self.assertEqual(text, "Agenda Item Clean")

    def test_pdftotext_ensures_cleanup_on_read_error(self):
        small_pdf = build_minimal_pdf(["Agenda Line 1"])
        fake_stdout = mock.Mock()
        fake_stdout.fileno.side_effect = io.UnsupportedOperation("no fd")
        fake_stdout.read.side_effect = OSError("broken pipe")
        fake_stdin = mock.Mock()
        fake_proc = mock.Mock()
        fake_proc.stdin = fake_stdin
        fake_proc.stdout = fake_stdout
        fake_proc.poll.return_value = None
        fake_proc.wait.return_value = -9

        with mock.patch("shutil.which", return_value="/usr/bin/pdftotext"), mock.patch(
            "subprocess.Popen", return_value=fake_proc
        ):
            text = _extract_pdf_text_pdftotext(small_pdf, max_text_chars=100)

        self.assertIsNone(text)
        fake_proc.kill.assert_called()
        fake_proc.wait.assert_called()
        fake_stdout.close.assert_called()
        fake_stdin.close.assert_called()


if __name__ == "__main__":
    unittest.main()
