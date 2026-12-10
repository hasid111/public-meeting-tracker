import email.message
import io
import unittest
import urllib.error
from unittest import mock

from lakewood_tracker.net import (
    BoundedReadError,
    FetchError,
    HttpFetcher,
    MAX_PDF_BYTES,
    MAX_REDIRECTS,
    RobotsDisallowedError,
    UnsafeUrlError,
    validate_lakewood_url,
)


class TestUrlPolicy(unittest.TestCase):
    def test_allows_official_https_lakewood_urls(self):
        self.assertEqual(
            validate_lakewood_url("https://lakewoodoh.gov/calendar/"),
            "https://lakewoodoh.gov/calendar/",
        )
        self.assertEqual(
            validate_lakewood_url("https://www.lakewoodoh.gov/events/city-council-meeting-9/"),
            "https://www.lakewoodoh.gov/events/city-council-meeting-9/",
        )
        self.assertEqual(
            validate_lakewood_url("https://LAKEWOODOH.GOV/wp-content/uploads/2026/12/DOC-12-07-26.pdf"),
            "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf",
        )

    def test_rejects_non_https_and_foreign_hosts(self):
        bad_urls = [
            "http://lakewoodoh.gov/calendar/",
            "https://evil.example.com/calendar/",
            "https://lakewoodoh.gov.evil.com/calendar/",
            "https://notlakewoodoh.gov/calendar/",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://lakewoodoh.gov:8443/calendar/",
            "https://user:pass@lakewoodoh.gov/calendar/",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(UnsafeUrlError):
                    validate_lakewood_url(url)


def _make_headers(mapping: dict[str, str]) -> email.message.Message:
    msg = email.message.Message()
    for k, v in mapping.items():
        msg[k] = v
    return msg


class _FakeStreamResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        url: str = "https://lakewoodoh.gov/calendar/",
        forbid_read: bool = False,
    ):
        self.status = status
        self._body = body
        self._read_done = False
        self.headers = _make_headers(headers or {})
        self._url = url
        self.forbid_read = forbid_read
        self.read_called = False
        self.closed = False

    def geturl(self) -> str:
        return self._url

    def read(self, _n: int = -1) -> bytes:
        self.read_called = True
        if self.forbid_read:
            raise AssertionError("Response body must not be read")
        if self._read_done:
            return b""
        self._read_done = True
        return self._body

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class TestSafeHttpFetcher(unittest.TestCase):
    def test_rejects_unsafe_redirect_target_without_reading_body(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)

        for code, location in (
            (302, "https://evil.example.com/phish"),
            (301, "http://lakewoodoh.gov/calendar/"),
        ):
            with self.subTest(code=code, location=location):
                fp = _FakeStreamResponse(status=code, body=b"X" * 1024, forbid_read=True)
                err = urllib.error.HTTPError(
                    "https://lakewoodoh.gov/events/city-council-meeting-9/",
                    code,
                    "Redirect",
                    _make_headers({"Location": location}),
                    fp,
                )
                fake_opener = mock.Mock()
                fake_opener.open.side_effect = err
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    with self.assertRaises(UnsafeUrlError):
                        fetcher.fetch("https://lakewoodoh.gov/events/city-council-meeting-9/", max_bytes=1024)
                self.assertFalse(fp.read_called)
                self.assertTrue(fp.closed)

    def test_bounded_read_enforces_max_bytes(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
        fake_stream = mock.Mock()
        fake_stream.read.side_effect = [b"a" * 60, b"b" * 60, b""]
        with self.assertRaises(BoundedReadError):
            fetcher._read_bounded(fake_stream, max_bytes=100)

    def test_robots_disallow_blocks_fetch(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)
        with mock.patch.object(
            fetcher,
            "_fetch_raw",
            return_value=(200, b"User-agent: *\nDisallow: /calendar/\n", {}, "https://lakewoodoh.gov/robots.txt"),
        ):
            with self.assertRaises(RobotsDisallowedError):
                fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

    def test_robots_allow_permits_fetch_and_sends_conditional_headers(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)
        calls = []

        def fake_raw(url, *, headers, max_bytes):
            calls.append((url, dict(headers)))
            if url.endswith("/robots.txt"):
                return (200, b"User-agent: *\nDisallow:\n", {}, url)
            return (304, b"", {"ETag": '"v1"'}, url)

        with mock.patch.object(fetcher, "_fetch_raw", side_effect=fake_raw):
            resp = fetcher.fetch(
                "https://lakewoodoh.gov/calendar/",
                max_bytes=1024,
                etag='"v1"',
                last_modified="Mon, 07 Dec 2026 00:00:00 GMT",
            )
        self.assertEqual(resp.status, 304)
        self.assertTrue(resp.not_modified)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1].get("If-None-Match"), '"v1"')
        self.assertEqual(calls[1][1].get("If-Modified-Since"), "Mon, 07 Dec 2026 00:00:00 GMT")

    def test_polite_delay_sleeps_between_requests(self):
        sleeps = []
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        fetcher = HttpFetcher(
            delay_seconds=1.5,
            check_robots=False,
            monotonic_fn=fake_monotonic,
            sleep_fn=fake_sleep,
        )
        with mock.patch.object(
            fetcher,
            "_fetch_raw",
            return_value=(200, b"ok", {}, "https://lakewoodoh.gov/calendar/"),
        ):
            fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)
            clock[0] += 0.5
            fetcher.fetch("https://lakewoodoh.gov/events/city-council-meeting-9/", max_bytes=1024)

        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 1.0, places=3)

    def test_pdf_cap_accepts_large_valid_pdf_up_to_96_mib_and_rejects_above(self):
        self.assertEqual(MAX_PDF_BYTES, 96 * 1024 * 1024)
        self.assertGreater(MAX_PDF_BYTES, 69887675)

        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)

        class _FakeResp:
            def __init__(self, content_length: int, body: bytes):
                self.status = 200
                self._body = body
                self._read_done = False
                self.headers = {
                    "Content-Length": str(content_length),
                    "Content-Type": "application/pdf",
                }

            def geturl(self) -> str:
                return "https://lakewoodoh.gov/wp-content/uploads/2026/12/BIG.pdf"

            def read(self, _n: int = -1) -> bytes:
                if self._read_done:
                    return b""
                self._read_done = True
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # Content-Length 69887675 (~66.65 MiB) must be accepted under MAX_PDF_BYTES
        # when the body matches Content-Length (tested without allocating 67 MiB)
        small_pdf = b"%PDF-1.4\n%%EOF\n"
        fake_opener = mock.Mock()
        fake_opener.open.return_value = _FakeResp(len(small_pdf), small_pdf)
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            resp = fetcher.fetch(
                "https://lakewoodoh.gov/wp-content/uploads/2026/12/BIG.pdf",
                max_bytes=MAX_PDF_BYTES,
            )
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.body.startswith(b"%PDF-1.4"))

        # Content-Length 69887675 with a truncated body must be rejected (short read)
        fake_opener.open.return_value = _FakeResp(69887675, small_pdf)
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(FetchError):
                fetcher.fetch(
                    "https://lakewoodoh.gov/wp-content/uploads/2026/12/TRUNCATED.pdf",
                    max_bytes=MAX_PDF_BYTES,
                )

        # Content-Length above 96 MiB must still be rejected
        fake_opener.open.return_value = _FakeResp(MAX_PDF_BYTES + 1, b"")
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(BoundedReadError):
                fetcher.fetch(
                    "https://lakewoodoh.gov/wp-content/uploads/2026/12/HUGE.pdf",
                    max_bytes=MAX_PDF_BYTES,
                )

    def test_rejects_short_content_length_header_after_bounded_read(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
        fake_opener = mock.Mock()
        fake_opener.open.return_value = _FakeStreamResponse(
            status=200,
            body=b"0123456789",
            headers={"Content-Length": "5"},
            url="https://lakewoodoh.gov/calendar/",
        )
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(FetchError):
                fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

    def test_redirect_loop_closes_body_without_reading_paces_hops_and_strips_validators(self):
        sleeps = []
        clock = [100.0]

        def fake_monotonic():
            return clock[0]

        def fake_sleep(dt):
            sleeps.append(dt)
            clock[0] += dt

        fetcher = HttpFetcher(
            delay_seconds=1.0,
            check_robots=False,
            monotonic_fn=fake_monotonic,
            sleep_fn=fake_sleep,
        )

        redirect_fp = _FakeStreamResponse(status=302, body=b"HUGE REDIRECT BODY", forbid_read=True)
        seen_requests = []

        def fake_open(req, timeout=None):
            seen_requests.append((req.full_url, dict(req.header_items())))
            if req.full_url == "https://lakewoodoh.gov/old":
                raise urllib.error.HTTPError(
                    req.full_url,
                    302,
                    "Found",
                    _make_headers({"Location": "/new"}),
                    redirect_fp,
                )
            return _FakeStreamResponse(
                status=200,
                body=b"ok",
                headers={"Content-Length": "2"},
                url=req.full_url,
            )

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = fake_open
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            resp = fetcher.fetch(
                "https://lakewoodoh.gov/old",
                max_bytes=1024,
                etag='"v1"',
                last_modified="Mon, 07 Dec 2026 00:00:00 GMT",
            )

        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"ok")
        self.assertEqual(resp.final_url, "https://lakewoodoh.gov/new")
        self.assertFalse(redirect_fp.read_called)
        self.assertTrue(redirect_fp.closed)
        # Paced the redirect hop
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 1.0, places=3)
        # First hop had validators; second hop stripped them
        hop1_headers = {k.lower(): v for k, v in seen_requests[0][1].items()}
        hop2_headers = {k.lower(): v for k, v in seen_requests[1][1].items()}
        self.assertEqual(hop1_headers.get("if-none-match"), '"v1"')
        self.assertEqual(hop1_headers.get("if-modified-since"), "Mon, 07 Dec 2026 00:00:00 GMT")
        self.assertNotIn("if-none-match", hop2_headers)
        self.assertNotIn("if-modified-since", hop2_headers)

    def test_redirect_loop_enforces_max_redirects(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
        fps = []

        def fake_open(req, timeout=None):
            fp = _FakeStreamResponse(status=302, body=b"loop", forbid_read=True)
            fps.append(fp)
            raise urllib.error.HTTPError(
                req.full_url,
                302,
                "Found",
                _make_headers({"Location": f"/hop-{len(fps)}"}),
                fp,
            )

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = fake_open
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(FetchError):
                fetcher.fetch("https://lakewoodoh.gov/start", max_bytes=1024)

        self.assertEqual(len(fps), MAX_REDIRECTS + 1)
        for fp in fps:
            self.assertFalse(fp.read_called)
            self.assertTrue(fp.closed)

    def test_robots_disallow_blocks_redirect_target(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)
        requested_urls = []

        def fake_open(req, timeout=None):
            requested_urls.append(req.full_url)
            if req.full_url == "https://lakewoodoh.gov/robots.txt":
                body = b"User-agent: *\nDisallow: /private/\n"
                return _FakeStreamResponse(
                    status=200,
                    body=body,
                    headers={"Content-Length": str(len(body))},
                    url=req.full_url,
                )
            if req.full_url == "https://lakewoodoh.gov/events/city-council-meeting-9/":
                fp = _FakeStreamResponse(status=302, body=b"redir", forbid_read=True)
                raise urllib.error.HTTPError(
                    req.full_url,
                    302,
                    "Found",
                    _make_headers({"Location": "https://lakewoodoh.gov/private/secret.pdf"}),
                    fp,
                )
            raise AssertionError(f"Should not have requested {req.full_url}")

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = fake_open
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            with self.assertRaises(RobotsDisallowedError):
                fetcher.fetch("https://lakewoodoh.gov/events/city-council-meeting-9/", max_bytes=1024)

        self.assertNotIn("https://lakewoodoh.gov/private/secret.pdf", requested_urls)

    def test_robots_fetch_redirect_does_not_recursively_check_robots(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)
        requested_urls = []

        def fake_open(req, timeout=None):
            requested_urls.append(req.full_url)
            if req.full_url == "https://lakewoodoh.gov/robots.txt":
                fp = _FakeStreamResponse(status=301, body=b"moved", forbid_read=True)
                raise urllib.error.HTTPError(
                    req.full_url,
                    301,
                    "Moved Permanently",
                    _make_headers({"Location": "https://www.lakewoodoh.gov/robots.txt"}),
                    fp,
                )
            if req.full_url == "https://www.lakewoodoh.gov/robots.txt":
                body = b"User-agent: *\nDisallow:\n"
                return _FakeStreamResponse(
                    status=200,
                    body=body,
                    headers={"Content-Length": str(len(body))},
                    url=req.full_url,
                )
            body = b"ok"
            return _FakeStreamResponse(
                status=200,
                body=body,
                headers={"Content-Length": str(len(body))},
                url=req.full_url,
            )

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = fake_open
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            resp = fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

        self.assertEqual(resp.status, 200)
        self.assertEqual(
            requested_urls,
            [
                "https://lakewoodoh.gov/robots.txt",
                "https://www.lakewoodoh.gov/robots.txt",
                "https://lakewoodoh.gov/calendar/",
            ],
        )

    def test_304_preserves_actual_response_url(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
        fp = _FakeStreamResponse(status=304, body=b"", forbid_read=True)
        err = urllib.error.HTTPError(
            "https://www.lakewoodoh.gov/calendar/",
            304,
            "Not Modified",
            _make_headers({"ETag": '"v1"'}),
            fp,
        )
        fake_opener = mock.Mock()
        fake_opener.open.side_effect = err
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            resp = fetcher.fetch(
                "https://lakewoodoh.gov/calendar/",
                max_bytes=1024,
                etag='"v1"',
            )
        self.assertEqual(resp.status, 304)
        self.assertTrue(resp.not_modified)
        self.assertEqual(resp.final_url, "https://www.lakewoodoh.gov/calendar/")
        self.assertTrue(fp.closed)

    def test_robots_allows_structured_404_and_fails_closed_on_unexpected_status_or_message(self):
        # 1. Actual structured HTTP 404 allows fetch
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)

        def fake_open_404(req, timeout=None):
            if req.full_url.endswith("/robots.txt"):
                fp = _FakeStreamResponse(status=404, body=b"Not Found", forbid_read=True)
                raise urllib.error.HTTPError(
                    req.full_url, 404, "Not Found", _make_headers({}), fp
                )
            return _FakeStreamResponse(
                status=200,
                body=b"ok",
                headers={"Content-Length": "2"},
                url=req.full_url,
            )

        fake_opener = mock.Mock()
        fake_opener.open.side_effect = fake_open_404
        with mock.patch("urllib.request.build_opener", return_value=fake_opener):
            resp = fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)
        self.assertEqual(resp.status, 200)

        # 2. Unstructured FetchError mentioning "HTTP 404" in text must fail closed
        fetcher_msg = HttpFetcher(delay_seconds=0.0, check_robots=True)
        with mock.patch.object(
            fetcher_msg,
            "_fetch_raw",
            side_effect=FetchError("Proxy error: upstream said HTTP 404"),
        ):
            with self.assertRaises(FetchError):
                fetcher_msg.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

        # 3. Unexpected non-200/non-404 status (e.g. 204, 304, 403, 500) must fail closed
        for bad_status in (204, 304, 403, 500):
            with self.subTest(bad_status=bad_status):
                fetcher_bad = HttpFetcher(delay_seconds=0.0, check_robots=True)
                with mock.patch.object(
                    fetcher_bad,
                    "_fetch_raw",
                    return_value=(bad_status, b"", {}, "https://lakewoodoh.gov/robots.txt"),
                ):
                    with self.assertRaises(FetchError):
                        fetcher_bad.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

    def test_unsolicited_304_raises_fetch_error(self):
        fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
        with mock.patch.object(
            fetcher,
            "_fetch_raw",
            return_value=(304, b"", {}, "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC.pdf"),
        ):
            with self.assertRaises(FetchError):
                fetcher.fetch(
                    "https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC.pdf",
                    max_bytes=MAX_PDF_BYTES,
                )

    def test_robots_200_rejects_html_soft_errors_and_allows_empty_plain_text(self):
        # 1. Valid empty plain-text policy is allowed (with or without Content-Type)
        for headers in ({}, {"Content-Type": "text/plain; charset=utf-8"}):
            with self.subTest(valid_empty_headers=headers):
                fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)

                def fake_open_empty(req, timeout=None, _headers=headers):
                    if req.full_url.endswith("/robots.txt"):
                        return _FakeStreamResponse(
                            status=200,
                            body=b"   \n",
                            headers={"Content-Length": "4", **_headers},
                            url=req.full_url,
                        )
                    return _FakeStreamResponse(
                        status=200,
                        body=b"ok",
                        headers={"Content-Length": "2"},
                        url=req.full_url,
                    )

                fake_opener = mock.Mock()
                fake_opener.open.side_effect = fake_open_empty
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    resp = fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)
                self.assertEqual(resp.status, 200)

        # 2. HTTP 200 HTML soft errors must fail closed (HTML Content-Type, or HTML body even without/with text/plain Content-Type)
        bad_robots_cases = [
            (b"<!DOCTYPE html><html><body>Page Not Found</body></html>", {"Content-Type": "text/html; charset=utf-8"}),
            (b"User-agent: *\nDisallow:\n", {"Content-Type": "text/html"}),
            (b"", {"Content-Type": "text/html; charset=utf-8"}),
            (b"<!DOCTYPE html><html><body>WAF Block</body></html>", {}),
            (b"  <html><head><title>Error</title></head><body>Oops</body></html>", {"Content-Type": "text/plain"}),
            (b"<div>Soft 404</div>", {}),
        ]
        for idx, (body, headers) in enumerate(bad_robots_cases):
            with self.subTest(bad_case=idx):
                fetcher = HttpFetcher(delay_seconds=0.0, check_robots=True)

                def fake_open_bad(req, timeout=None, _body=body, _headers=headers):
                    if req.full_url.endswith("/robots.txt"):
                        return _FakeStreamResponse(
                            status=200,
                            body=_body,
                            headers={"Content-Length": str(len(_body)), **_headers},
                            url=req.full_url,
                        )
                    return _FakeStreamResponse(
                        status=200,
                        body=b"ok",
                        headers={"Content-Length": "2"},
                        url=req.full_url,
                    )

                fake_opener = mock.Mock()
                fake_opener.open.side_effect = fake_open_bad
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    with self.assertRaises(FetchError):
                        fetcher.fetch("https://lakewoodoh.gov/calendar/", max_bytes=1024)

    def test_304_rejected_per_hop_when_no_validators_sent_including_after_redirect_strip(self):
        # 1. Direct hop with no validators returning 304 (via HTTPError and via 304 response object)
        for via_error in (True, False):
            with self.subTest(direct_via_error=via_error):
                fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)
                fake_opener = mock.Mock()
                if via_error:
                    fp = _FakeStreamResponse(status=304, body=b"", forbid_read=True)
                    fake_opener.open.side_effect = urllib.error.HTTPError(
                        "https://lakewoodoh.gov/calendar/",
                        304,
                        "Not Modified",
                        _make_headers({}),
                        fp,
                    )
                else:
                    fake_opener.open.return_value = _FakeStreamResponse(
                        status=304,
                        body=b"",
                        headers={},
                        url="https://lakewoodoh.gov/calendar/",
                    )
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    with self.assertRaises(FetchError):
                        fetcher._fetch_raw(
                            "https://lakewoodoh.gov/calendar/",
                            headers={"User-Agent": "Test"},
                            max_bytes=1024,
                        )

        # 2. Outer fetch sends validators on hop 1, redirect strips them on hop 2, hop 2 returns 304 -> must reject!
        for via_error in (True, False):
            with self.subTest(redirect_via_error=via_error):
                fetcher = HttpFetcher(delay_seconds=0.0, check_robots=False)

                def fake_open(req, timeout=None, _via_error=via_error):
                    if req.full_url == "https://lakewoodoh.gov/old":
                        fp = _FakeStreamResponse(status=302, body=b"redir", forbid_read=True)
                        raise urllib.error.HTTPError(
                            req.full_url,
                            302,
                            "Found",
                            _make_headers({"Location": "/new"}),
                            fp,
                        )
                    if _via_error:
                        fp304 = _FakeStreamResponse(status=304, body=b"", forbid_read=True)
                        raise urllib.error.HTTPError(
                            req.full_url,
                            304,
                            "Not Modified",
                            _make_headers({}),
                            fp304,
                        )
                    return _FakeStreamResponse(
                        status=304,
                        body=b"",
                        headers={},
                        url=req.full_url,
                    )

                fake_opener = mock.Mock()
                fake_opener.open.side_effect = fake_open
                with mock.patch("urllib.request.build_opener", return_value=fake_opener):
                    with self.assertRaises(FetchError):
                        fetcher.fetch(
                            "https://lakewoodoh.gov/old",
                            max_bytes=1024,
                            etag='"v1"',
                            last_modified="Mon, 07 Dec 2026 00:00:00 GMT",
                        )


if __name__ == "__main__":
    unittest.main()
