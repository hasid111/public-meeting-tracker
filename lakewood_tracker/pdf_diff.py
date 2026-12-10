"""PDF byte hashing, optional pdftotext/stdlib text extraction, and honest revision diffing."""

from __future__ import annotations

import difflib
import hashlib
import io
import os
import re
import selectors
import shutil
import subprocess
import threading
import time
import zlib

from lakewood_tracker.storage import AgendaSnapshot

MAX_DIFF_LINES = 80
PDFTOTEXT_TIMEOUT_SECONDS = 10
MAX_STDLIB_PDF_BYTES = 8 * 1024 * 1024  # 8 MiB input cap for stdlib text extraction
MAX_STDLIB_DECOMPRESSED_BYTES = 4 * 1024 * 1024  # 4 MiB total zlib decompression budget
MAX_STDLIB_STREAMS = 256
MAX_PDFTOTEXT_INPUT_BYTES = 16 * 1024 * 1024  # 16 MiB input cap for pdftotext
MAX_PDFTOTEXT_PAGES = 100
MAX_EXTRACTED_TEXT_CHARS = 256 * 1024  # 256 KiB extracted text cap


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hex SHA-256 digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def _pdf_escape_literal(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def build_minimal_pdf(
    lines: list[str] | None,
    *,
    binary_only: bool = False,
    binary_tag: str = "opaque-raster",
) -> bytes:
    """Build a tiny, spec-compliant PDF 1.4 document for offline fixtures and tests."""
    if binary_only or not lines:
        # Valid PDF page with a vector rectangle and opaque comment bytes, zero text operators
        stream_data = (
            f"% {binary_tag}\n"
            "0.2 0.2 0.2 rg 72 700 468 24 re f\n"
        ).encode("ascii")
    else:
        ops = ["BT", "/F1 12 Tf", "72 740 Td", "16 TL"]
        for i, line in enumerate(lines):
            esc = _pdf_escape_literal(line)
            if i == 0:
                ops.append(f"({esc}) Tj")
            else:
                ops.append(f"T* ({esc}) Tj")
        ops.append("ET")
        stream_data = ("\n".join(ops) + "\n").encode("latin-1", errors="replace")

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"endstream\nendobj\n"
        ),
    ]

    header = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n"
    buf = bytearray(header)
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(buf))
        buf.extend(obj)

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(buf)


def _unescape_pdf_string(raw: bytes) -> str:
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == 92 and i + 1 < n:  # backslash
            nxt = raw[i + 1]
            mapping = {
                ord("n"): 10,
                ord("r"): 13,
                ord("t"): 9,
                ord("b"): 8,
                ord("f"): 12,
                ord("("): ord("("),
                ord(")"): ord(")"),
                ord("\\"): ord("\\"),
            }
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            # Octal escape up to 3 digits
            if 48 <= nxt <= 55:
                oct_digits = bytes([nxt])
                j = i + 2
                while j < n and len(oct_digits) < 3 and 48 <= raw[j] <= 55:
                    oct_digits += bytes([raw[j]])
                    j += 1
                out.append(int(oct_digits, 8) & 0xFF)
                i = j
                continue
            i += 2
            continue
        out.append(ch)
        i += 1
    return out.decode("latin-1", errors="replace")


def _extract_literal_strings(block: bytes) -> list[str]:
    """Extract PDF literal strings (...) from a BT..ET content stream block."""
    results: list[str] = []
    i = 0
    n = len(block)
    while i < n:
        if block[i] == ord("("):
            depth = 1
            i += 1
            start = i
            while i < n and depth > 0:
                if block[i] == ord("\\") and i + 1 < n:
                    i += 2
                    continue
                if block[i] == ord("("):
                    depth += 1
                elif block[i] == ord(")"):
                    depth -= 1
                    if depth == 0:
                        break
                i += 1
            raw_str = block[start:i]
            # Check if followed closely by Tj, TJ, ', or "
            tail = block[i + 1 : i + 16]
            if re.search(rb"^\s*(?:Tj|'|\"|\]\s*TJ|\-?\d)", tail):
                results.append(_unescape_pdf_string(raw_str))
        i += 1
    return results


def _extract_pdf_text_stdlib(
    pdf_bytes: bytes,
    *,
    max_input_bytes: int = MAX_STDLIB_PDF_BYTES,
    max_decompressed_bytes: int = MAX_STDLIB_DECOMPRESSED_BYTES,
    max_streams: int = MAX_STDLIB_STREAMS,
    max_text_chars: int = MAX_EXTRACTED_TEXT_CHARS,
) -> str | None:
    """Best-effort bounded pure-stdlib PDF text extractor for uncompressed & FlateDecode streams."""
    if not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) > max_input_bytes:
        return None
    if max_text_chars <= 0:
        return None
    lines: list[str] = []
    total_decompressed = 0
    total_chars = 0
    streams_seen = 0
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", pdf_bytes, re.S):
        streams_seen += 1
        if streams_seen > max_streams or total_chars >= max_text_chars:
            break
        raw_stream = match.group(1)
        candidates: list[bytes] = []
        # Try bounded FlateDecode decompression if budget remains
        if total_decompressed < max_decompressed_bytes:
            remaining_decomp = max_decompressed_bytes - total_decompressed
            try:
                decomp = zlib.decompressobj()
                decompressed = decomp.decompress(raw_stream, remaining_decomp)
                if decompressed:
                    total_decompressed += len(decompressed)
                    candidates.append(decompressed)
            except zlib.error:
                pass
        candidates.append(raw_stream)

        for content in candidates:
            if b"BT" not in content or b"ET" not in content:
                continue
            stream_found = False
            for bt_match in re.finditer(rb"\bBT\b(.*?)\bET\b", content, re.S):
                block = bt_match.group(1)
                extracted = _extract_literal_strings(block)
                for chunk in extracted:
                    cleaned = " ".join(chunk.split()).strip()
                    if not cleaned:
                        continue
                    stream_found = True
                    sep = 1 if lines else 0
                    remaining_chars = max_text_chars - total_chars - sep
                    if remaining_chars <= 0:
                        total_chars = max_text_chars
                        break
                    if len(cleaned) > remaining_chars:
                        cleaned = cleaned[:remaining_chars]
                    lines.append(cleaned)
                    total_chars += sep + len(cleaned)
                    if total_chars >= max_text_chars:
                        break
                if total_chars >= max_text_chars:
                    break
            if stream_found:
                break

    if not lines:
        return None
    joined = "\n".join(lines).strip()
    if len(joined) > max_text_chars:
        joined = joined[:max_text_chars].strip()
    if not re.search(r"[A-Za-z0-9]{2,}", joined):
        return None
    return joined


def _extract_pdf_text_pdftotext(
    pdf_bytes: bytes,
    *,
    max_input_bytes: int = MAX_PDFTOTEXT_INPUT_BYTES,
    max_pages: int = MAX_PDFTOTEXT_PAGES,
    max_text_chars: int = MAX_EXTRACTED_TEXT_CHARS,
    timeout_seconds: float = PDFTOTEXT_TIMEOUT_SECONDS,
) -> str | None:
    if not pdf_bytes.startswith(b"%PDF-") or len(pdf_bytes) > max_input_bytes:
        return None
    if max_text_chars <= 0 or timeout_seconds <= 0:
        return None
    exe = shutil.which("pdftotext")
    if not exe:
        return None

    max_output_bytes = max_text_chars * 4
    try:
        proc = subprocess.Popen(
            [exe, "-f", "1", "-l", str(max_pages), "-enc", "UTF-8", "-", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    stop_writer = threading.Event()
    writer_thread: threading.Thread | None = None

    def _feed_stdin() -> None:
        stdin = proc.stdin
        if stdin is None:
            return
        try:
            view = memoryview(pdf_bytes)
            chunk_size = 65536
            for offset in range(0, len(view), chunk_size):
                if stop_writer.is_set():
                    break
                stdin.write(view[offset : offset + chunk_size])
            stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                stdin.close()
            except (OSError, ValueError):
                pass

    try:
        if proc.stdin is not None:
            writer_thread = threading.Thread(target=_feed_stdin, daemon=True)
            writer_thread.start()

        deadline = time.monotonic() + timeout_seconds
        chunks: list[bytes] = []
        total_read = 0
        capped = False
        timed_out = False
        read_limit = max_output_bytes + 1

        stdout = proc.stdout
        fd: int | None = None
        if stdout is not None:
            try:
                fd = stdout.fileno()
            except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
                fd = None

        if fd is not None:
            with selectors.DefaultSelector() as sel:
                sel.register(fd, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        timed_out = True
                        break
                    events = sel.select(timeout=remaining)
                    if not events:
                        timed_out = True
                        break
                    to_read = min(8192, read_limit - total_read)
                    if to_read <= 0:
                        capped = True
                        break
                    data = os.read(fd, to_read)
                    if not data:
                        break
                    chunks.append(data)
                    total_read += len(data)
                    if total_read > max_output_bytes:
                        capped = True
                        break
        elif stdout is not None:
            while True:
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                to_read = min(8192, read_limit - total_read)
                if to_read <= 0:
                    capped = True
                    break
                data = stdout.read(to_read)
                if not data:
                    break
                chunks.append(data)
                total_read += len(data)
                if total_read > max_output_bytes:
                    capped = True
                    break

        if timed_out:
            proc.kill()
            return None
        if capped:
            proc.kill()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                return None
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
                return None
            if proc.returncode != 0:
                return None

        raw_out = b"".join(chunks)[:max_output_bytes]
        text = raw_out.decode("utf-8", errors="replace").strip()
        if len(text) > max_text_chars:
            text = text[:max_text_chars].strip()
        if not text or not re.search(r"[A-Za-z0-9]{2,}", text):
            return None
        return text
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        stop_writer.set()
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        if writer_thread is not None:
            writer_thread.join(timeout=1.0)
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass


def extract_pdf_text(
    pdf_bytes: bytes,
    *,
    prefer_pdftotext: bool = True,
    max_stdlib_bytes: int = MAX_STDLIB_PDF_BYTES,
    max_pdftotext_bytes: int = MAX_PDFTOTEXT_INPUT_BYTES,
    max_decompressed_bytes: int = MAX_STDLIB_DECOMPRESSED_BYTES,
    max_text_chars: int = MAX_EXTRACTED_TEXT_CHARS,
    max_pdftotext_pages: int = MAX_PDFTOTEXT_PAGES,
) -> tuple[str | None, str]:
    """Extract text from PDF bytes using optional pdftotext or bounded stdlib fallback.

    Returns (text_or_none, method) where method is 'pdftotext', 'stdlib_pdf', or 'none'.
    Oversized PDFs skip extraction cleanly (returning (None, 'none')) so callers can still
    SHA-256 hash and track revisions without heavy CPU/memory work.
    Never fabricates placeholder text.
    """
    if prefer_pdftotext:
        text = _extract_pdf_text_pdftotext(
            pdf_bytes,
            max_input_bytes=max_pdftotext_bytes,
            max_pages=max_pdftotext_pages,
            max_text_chars=max_text_chars,
        )
        if text is not None:
            return text, "pdftotext"
    text = _extract_pdf_text_stdlib(
        pdf_bytes,
        max_input_bytes=max_stdlib_bytes,
        max_decompressed_bytes=max_decompressed_bytes,
        max_text_chars=max_text_chars,
    )
    if text is not None:
        return text, "stdlib_pdf"
    return None, "none"


def diff_agenda_versions(old: AgendaSnapshot, new: AgendaSnapshot) -> str:
    """Compute a unified text diff when both versions have text, else report binary revision honestly."""
    old_hash = old.content_sha256[:12]
    new_hash = new.content_sha256[:12]
    if old.extracted_text and new.extracted_text:
        old_lines = old.extracted_text.splitlines()
        new_lines = new.extracted_text.splitlines()
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"agenda@{old_hash}",
                tofile=f"agenda@{new_hash}",
                lineterm="",
                n=2,
            )
        )
        if diff_lines:
            if len(diff_lines) > MAX_DIFF_LINES:
                truncated = len(diff_lines) - MAX_DIFF_LINES
                diff_lines = diff_lines[:MAX_DIFF_LINES] + [
                    f"... ({truncated} more diff lines truncated)"
                ]
            return "\n".join(diff_lines)
        return (
            f"Binary PDF revision detected (extracted text unchanged; "
            f"old={old_hash} {old.content_length} bytes -> "
            f"new={new_hash} {new.content_length} bytes)."
        )

    return (
        f"Binary-only PDF revision (no extractable text diff available; "
        f"old={old_hash} {old.content_length} bytes -> "
        f"new={new_hash} {new.content_length} bytes)."
    )
