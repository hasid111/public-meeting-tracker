"""Safe, bounded HTTPS fetcher with official Lakewood host policy and robots.txt checks."""

from __future__ import annotations

from dataclasses import dataclass
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Callable, Mapping

ALLOWED_HOSTS = frozenset({"lakewoodoh.gov", "www.lakewoodoh.gov"})
DEFAULT_USER_AGENT = "LakewoodMeetingTracker/0.1 (+local-mvp)"
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_DELAY_SECONDS = 1.0
MAX_HTML_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PDF_BYTES = 96 * 1024 * 1024  # 96 MiB
MAX_ROBOTS_BYTES = 128 * 1024     # 128 KiB
MAX_REDIRECTS = 5
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
CONDITIONAL_HEADERS = frozenset({"if-none-match", "if-modified-since"})
_ROBOTS_HTML_RE = re.compile(
    r"<(?:!doctype\s+html\b|/?(?:html|head|body|title|meta|script|style|div|h[1-6]|p|center|iframe)\b)",
    re.IGNORECASE,
)


class FetchError(Exception):
    """Base error for network and policy failures."""


class HttpStatusError(FetchError):
    """Raised when an HTTP request receives an unexpected error status code."""

    def __init__(self, status: int, url: str, reason: str = "") -> None:
        self.status = status
        self.url = url
        self.reason = reason
        detail = f": {reason}" if reason else ""
        super().__init__(f"HTTP {status} fetching {url}{detail}")


class UnsafeUrlError(FetchError):
    """Raised when a URL violates the HTTPS official Lakewood host policy."""


class BoundedReadError(FetchError):
    """Raised when a response body exceeds the configured byte limit."""


class RobotsDisallowedError(FetchError):
    """Raised when robots.txt disallows fetching the target URL."""


@dataclass(frozen=True)
class FetchResponse:
    url: str
    final_url: str
    status: int
    body: bytes
    headers: Mapping[str, str]
    not_modified: bool = False

    def header(self, name: str) -> str | None:
        target = name.lower()
        for key, value in self.headers.items():
            if key.lower() == target:
                return value
        return None


def validate_lakewood_url(url: str) -> str:
    """Validate and normalize a URL to HTTPS on an official Lakewood host."""
    if not isinstance(url, str) or not url.strip():
        raise UnsafeUrlError("URL must be a non-empty string")
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    if scheme != "https":
        raise UnsafeUrlError(f"Only HTTPS URLs are permitted: {url!r}")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeUrlError(f"Embedded credentials are not permitted: {url!r}")
    if parsed.port is not None and parsed.port != 443:
        raise UnsafeUrlError(f"Non-standard port is not permitted: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise UnsafeUrlError(f"Host {host!r} is not an official Lakewood host")
    normalized = urllib.parse.urlunsplit(
        (scheme, host, parsed.path or "/", parsed.query, "")
    )
    return normalized


def _get_header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable urllib automatic redirect following so redirect bodies are never drained."""

    def http_error_302(self, req, fp, code, msg, headers):
        return None

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


class HttpFetcher:
    """Polite, bounded HTTPS fetcher for official Lakewood OH pages and PDFs."""

    def __init__(
        self,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        delay_seconds: float = DEFAULT_DELAY_SECONDS,
        check_robots: bool = True,
        monotonic_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.user_agent = user_agent
        self.timeout_seconds = timeout_seconds
        self.delay_seconds = max(0.0, delay_seconds)
        self.check_robots = check_robots
        self._monotonic = monotonic_fn
        self._sleep = sleep_fn
        self._last_request_at: float | None = None
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser] = {}
        self._in_robots_fetch = False
        self._ssl_context = ssl.create_default_context()

    def _apply_polite_delay(self) -> None:
        if self.delay_seconds <= 0.0:
            return
        now = self._monotonic()
        if self._last_request_at is not None:
            elapsed = now - self._last_request_at
            remaining = self.delay_seconds - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at = self._monotonic()

    @staticmethod
    def _read_bounded(stream, max_bytes: int, chunk_size: int = 32768) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise BoundedReadError(
                    f"Response exceeded limit of {max_bytes} bytes"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _fetch_raw(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        max_bytes: int,
    ) -> tuple[int, bytes, dict[str, str], str]:
        initial_url = validate_lakewood_url(url)
        current_url = initial_url
        current_headers = dict(headers)
        opener = urllib.request.build_opener(
            _NoRedirectHandler(),
            urllib.request.HTTPSHandler(context=self._ssl_context),
        )

        for redirect_count in range(MAX_REDIRECTS + 1):
            hop_sent_validators = any(
                k.lower() in CONDITIONAL_HEADERS for k in current_headers
            )
            req = urllib.request.Request(
                current_url, headers=dict(current_headers), method="GET"
            )
            location: str | None = None
            status: int
            try:
                with opener.open(req, timeout=self.timeout_seconds) as resp:
                    status = getattr(resp, "status", 200)
                    resp_headers = dict(resp.headers.items()) if resp.headers else {}
                    raw_resp_url = resp.geturl() if hasattr(resp, "geturl") else current_url
                    if status in REDIRECT_STATUSES:
                        location = _get_header(resp_headers, "Location")
                    elif status == 304:
                        if not hop_sent_validators:
                            raise FetchError(
                                f"Unsolicited HTTP 304 Not Modified for {current_url}"
                            )
                        actual_url = validate_lakewood_url(raw_resp_url or current_url)
                        return 304, b"", resp_headers, actual_url
                    else:
                        final_url = validate_lakewood_url(raw_resp_url or current_url)
                        expected_length: int | None = None
                        content_length = _get_header(resp_headers, "Content-Length")
                        if content_length is not None:
                            try:
                                expected_length = int(content_length.strip())
                            except ValueError as exc:
                                raise FetchError(
                                    f"Invalid Content-Length {content_length!r} for {final_url}"
                                ) from exc
                            if expected_length < 0:
                                raise FetchError(
                                    f"Invalid Content-Length {content_length!r} for {final_url}"
                                )
                            if expected_length > max_bytes:
                                raise BoundedReadError(
                                    f"Content-Length {content_length} exceeds limit of {max_bytes} bytes"
                                )
                        body = self._read_bounded(resp, max_bytes=max_bytes)
                        if expected_length is not None and status != 204:
                            if len(body) != expected_length:
                                raise FetchError(
                                    f"Response body length mismatch for {final_url}: "
                                    f"expected {expected_length} bytes from Content-Length, got {len(body)}"
                                )
                        return status, body, resp_headers, final_url
            except urllib.error.HTTPError as exc:
                try:
                    status = exc.code
                    resp_headers = dict(exc.headers.items()) if exc.headers else {}
                    raw_resp_url = exc.geturl() if hasattr(exc, "geturl") else current_url
                    if status in REDIRECT_STATUSES:
                        location = _get_header(resp_headers, "Location")
                    elif status == 304:
                        if not hop_sent_validators:
                            raise FetchError(
                                f"Unsolicited HTTP 304 Not Modified for {current_url}"
                            )
                        actual_url = validate_lakewood_url(raw_resp_url or current_url)
                        return 304, b"", resp_headers, actual_url
                    else:
                        raise HttpStatusError(status, current_url, str(exc.reason)) from exc
                finally:
                    exc.close()
            except UnsafeUrlError:
                raise
            except BoundedReadError:
                raise
            except HttpStatusError:
                raise
            except FetchError:
                raise
            except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
                raise FetchError(f"Network error fetching {current_url}: {exc}") from exc

            if redirect_count >= MAX_REDIRECTS:
                raise FetchError(
                    f"Too many redirects (>{MAX_REDIRECTS}) fetching {initial_url}"
                )
            if not location:
                raise FetchError(
                    f"HTTP {status} redirect missing Location header for {current_url}"
                )
            resolved = urllib.parse.urljoin(current_url, location)
            next_url = validate_lakewood_url(resolved)
            if self.check_robots and not self._in_robots_fetch:
                self._ensure_robots_allowed(next_url)
            if next_url != current_url:
                current_headers = {
                    k: v
                    for k, v in current_headers.items()
                    if k.lower() not in CONDITIONAL_HEADERS
                }
            self._apply_polite_delay()
            current_url = next_url

        raise FetchError(f"Too many redirects (>{MAX_REDIRECTS}) fetching {initial_url}")

    @staticmethod
    def _validate_robots_200(
        robots_url: str, body: bytes, headers: Mapping[str, str]
    ) -> str:
        raw_ct = _get_header(headers, "Content-Type")
        if raw_ct:
            media_type = raw_ct.split(";", 1)[0].strip().lower()
            if media_type and media_type != "text/plain":
                raise FetchError(
                    f"Non-text/plain Content-Type {media_type!r} received for robots.txt at {robots_url}"
                )
        text = body.decode("utf-8", errors="replace")
        stripped = text.lstrip("\ufeff \t\r\n")
        if stripped and (stripped.startswith("<") or _ROBOTS_HTML_RE.search(stripped)):
            raise FetchError(
                f"HTML/markup soft error returned for robots.txt at {robots_url}"
            )
        return text

    def _ensure_robots_allowed(self, url: str) -> None:
        if not self.check_robots:
            return
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        parser = self._robots_cache.get(host)
        if parser is None:
            robots_url = f"https://{host}/robots.txt"
            self._apply_polite_delay()
            self._in_robots_fetch = True
            try:
                status, body, resp_headers, _ = self._fetch_raw(
                    robots_url,
                    headers={"User-Agent": self.user_agent, "Accept": "text/plain"},
                    max_bytes=MAX_ROBOTS_BYTES,
                )
            except HttpStatusError as exc:
                # RFC 9309: structured 404 means no restrictions; other statuses fail closed
                if exc.status == 404:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse([])
                else:
                    raise FetchError(
                        f"Unable to verify robots.txt at {robots_url}: {exc}"
                    ) from exc
            except FetchError as exc:
                raise FetchError(
                    f"Unable to verify robots.txt at {robots_url}: {exc}"
                ) from exc
            else:
                if status == 200:
                    text = self._validate_robots_200(robots_url, body, resp_headers)
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse(text.splitlines())
                elif status == 404:
                    parser = urllib.robotparser.RobotFileParser()
                    parser.parse([])
                else:
                    raise FetchError(
                        f"Unexpected HTTP {status} fetching robots.txt at {robots_url}"
                    )
            finally:
                self._in_robots_fetch = False
            self._robots_cache[host] = parser

        if not parser.can_fetch(self.user_agent, url):
            raise RobotsDisallowedError(
                f"robots.txt disallows {self.user_agent!r} from fetching {url}"
            )

    def fetch(
        self,
        url: str,
        *,
        max_bytes: int = MAX_HTML_BYTES,
        etag: str | None = None,
        last_modified: str | None = None,
        accept: str = "*/*",
    ) -> FetchResponse:
        safe_url = validate_lakewood_url(url)
        self._ensure_robots_allowed(safe_url)
        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": accept,
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        sent_validators = bool(etag or last_modified)
        self._apply_polite_delay()
        status, body, resp_headers, final_url = self._fetch_raw(
            safe_url, headers=headers, max_bytes=max_bytes
        )
        if status == 304 and not sent_validators:
            raise FetchError(f"Unsolicited HTTP 304 Not Modified for {safe_url}")
        return FetchResponse(
            url=safe_url,
            final_url=final_url,
            status=status,
            body=body,
            headers=resp_headers,
            not_modified=(status == 304),
        )
