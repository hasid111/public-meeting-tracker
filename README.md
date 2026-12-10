# Lakewood, OH Regular City Council Meeting & Agenda Tracker (Local MVP)

[![Offline Tests](https://github.com/hasid111/public-meeting-tracker/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/hasid111/public-meeting-tracker/actions/workflows/ci.yml)

A lightweight, pure Python standard-library local tracker that monitors official **Lakewood, Ohio regular City Council meetings** and detects newly posted or revised agenda PDFs—including **same-URL PDF replacements**—with durable SQLite provenance and version history.

![Animated terminal demo of lakewood_tracker detecting a baseline, a same-URL PDF agenda revision with text diff and binary-only change, a newly posted agenda, and a quiet unchanged run](docs/agenda-revision-demo.gif)

*Demo caption: The CLI output shown above is generated from synthetic offline fixtures (`fixtures/offline_demo/`), not live City of Lakewood records.*

## Quickstart

No third-party or global dependencies are required (Python 3.10+ standard library only; optional `pdftotext` is used automatically if installed on `PATH`).

### 1. Run the Offline Unit Test Suite
```bash
python3 -m unittest discover -s tests -v
```

### 2. Run the Reproducible Offline Demo (Zero Network)
Uses clearly labeled synthetic HTML fixtures and tiny real synthetic PDFs under `fixtures/offline_demo/` to demonstrate **Baseline → Same-URL PDF Revision (text + binary-only) & Newly Posted Agenda → Unchanged (Quiet)**. Uses a temporary SQLite database by default and refuses to run if given an existing `--db` file so it cannot overwrite or contaminate a live database:
```bash
python3 -m lakewood_tracker demo
```

### 3. Run a Live Sync Against Official Lakewood Pages
Use the wrapper script `scripts/sync-lakewood.sh` (which runs `python3 -m lakewood_tracker sync --db data/lakewood_meetings.db "$@"` from the repository root):
```bash
# Baseline run (creates persistent SQLite DB at data/lakewood_meetings.db)
./scripts/sync-lakewood.sh

# Subsequent run (prints only new meetings, newly posted agendas, or revised agendas; quiet when unchanged)
./scripts/sync-lakewood.sh

# Inspect tracked meetings and agenda version history
python3 -m lakewood_tracker status --db data/lakewood_meetings.db
```

## Provenance & Verified Live Source Behavior

Verified politely against official City of Lakewood pages on **2026-12-10**:
- **Verified Live Baseline (2026-12-10):** Across the exact 3-month window (Nov 2026, Dec 2026, Jan 2027), the live baseline tracked **6 regular City Council meetings**—**3 with posted agendas** (`agenda_posted`) and **3 not yet posted** (`no_agenda`)—and an immediate **second live run was quiet** (0 changes, no output emitted).
- **Calendar:** `https://lakewoodoh.gov/calendar/` (WordPress *My Calendar* plugin)
  - Supports explicit month navigation via `https://lakewoodoh.gov/calendar/?month=<1-12>&time=month&yr=<YYYY>` (verified for Nov 2026, Dec 2026, and Jan 2027 across the year boundary).
  - Embeds `application/ld+json` (`@type: Event`) and `<article class="... calendar-event ...">` links.
  - Recurring occurrences share a slug and distinguish instances via `?mc_id=<digits>` (e.g., `/events/city-council-meeting-11/?mc_id=2210` vs `?mc_id=2211`), which this tracker preserves in canonical URLs.
- **Regular Meeting Filtering:** Tracks only regular City Council meetings matching `/events/city-council-meeting(?:-\d+)?/` (excluding `youth-council-meeting-*`, `committee-of-the-whole-meeting-*`, `finance-committee-meeting-*`, boards/commissions, special meetings, and canceled meetings).
- **Verified Event & Agenda Pages:**
  - `https://lakewoodoh.gov/events/city-council-meeting-9/` (Dec 7, 2026) links `https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf` inside `<div class="event-main">`.
  - `https://lakewoodoh.gov/events/city-council-meeting-10/` (Dec 21, 2026) has no agenda posted yet and is tracked distinctly as `no_agenda`.
- **Robots Policy:** `https://lakewoodoh.gov/robots.txt` currently sets `User-agent: *` with empty `Disallow:`. The tracker checks `robots.txt` at runtime before fetching and fails closed if disallowed or unreachable.

## Design Highlights

- **Strict URL, Final-URL & Transport Safety (`lakewood_tracker/net.py`, `lakewood_tracker/tracker.py`):**
  - Permits only `https://` on `lakewoodoh.gov` and `www.lakewoodoh.gov` (no embedded credentials or non-standard ports) on the initial URL, every HTTP redirect hop (up to 5 redirects, stripping conditional headers on cross-URL redirects, rejecting unsolicited `304 Not Modified` per request hop, and checking `robots.txt` per hop), and every response's **final URL**.
  - Validates resolved `final_url` targets against expected resources: calendar responses must stay on `/calendar/` with the exact requested `month`/`yr` query parameters (and `time=month` if present), event responses must canonicalize to the requested event URL, and PDF responses must stay on an official Lakewood HTTPS host and contain a `%PDF-` header (rejecting non-200 responses, unsolicited `304 Not Modified`, and HTML/`text/*` impostors).
  - Enforces bounded reads (**2 MiB** HTML, **96 MiB** PDF, **128 KiB** `robots.txt`) with `Content-Length` pre-checks and exact body-length verification (catching truncated responses), per-request timeouts, polite delays between requests, and fail-closed runtime `robots.txt` compliance (rejecting HTTP 200 HTML soft errors via `Content-Type` and markup checks while allowing valid empty plain-text policies).
- **Event Fetching, Conditional PDF Validators & Refresh Cadence (`lakewood_tracker/tracker.py`):**
  - **Event HTML pages** are always fetched unconditionally without `If-None-Match` or `If-Modified-Since` validators (and reject unexpected `304 Not Modified`), because event pages are small and checked once daily so newly added agenda links cannot be missed due to stale HTML validators.
  - **Agenda PDFs** never send `If-Modified-Since` and only send `If-None-Match` when the stored `ETag` is an RFC 9110 **strong** entity-tag (quoted, non-empty, not a weak `W/` tag) and only within the periodic full-body refresh cadence (default **7 days** since `last_verified_at`). Weak or missing ETags, or an elapsed 7-day interval, trigger an unconditional full GET to re-verify the PDF bytes and SHA-256 (refreshing `last_verified_at` and validators in place without false churn if the bytes are unchanged).
- **Same-URL PDF Replacement & Bounded Optional Extraction (`lakewood_tracker/pdf_diff.py`):**
  - Always validates (`%PDF-`) and hashes fetched PDF response bodies (`SHA-256`) up to the **96 MiB** fetch cap so large scanned agenda packets and in-place replacements at the same URL are reliably detected and recorded as a new `agenda_versions` row.
  - Keeps optional text extraction strictly bounded well below the 96 MiB fetch cap: `pdftotext` (when installed on `PATH`: up to **16 MiB** input, first **100 pages**, **256 KiB** extracted text, **10 s** timeout), falling back to a bounded pure-stdlib PDF text-stream extractor (up to **8 MiB** input, **4 MiB** total `FlateDecode` decompression budget, **256 streams**, **256 KiB** extracted text). Unified diffs are capped at 80 lines.
  - Never fabricates placeholder text: if a PDF exceeds extraction limits or is scanned/binary-only (no extractable text), it is still hashed and revisions are reported honestly as `Binary-only PDF revision` with old/new SHA-256 prefixes and byte lengths (and byte changes whose extracted text is unchanged are reported honestly as `Binary PDF revision detected (extracted text unchanged; ...)`).
- **Exact 3-Month Window, Stale-Sync Guard & Durable SQLite History (`lakewood_tracker/parser.py`, `lakewood_tracker/storage.py`):**
  - Queries the exact rolling 3-month window (`prev`, `current`, `next` in `America/New_York` Cleveland local time), confirms the rendered calendar month/year matches the requested query, and excludes adjacent-month spillover cells (`nextmonth`) and out-of-month JSON-LD events.
  - Tables: `runs`, `meetings`, `agenda_versions`, `change_events` (WAL mode, foreign keys enforced, `busy_timeout = 5000`).
  - All network fetches and HTML/PDF parses (including structural/truncation checks) complete before `BEGIN IMMEDIATE ... COMMIT`; any fetch or parse error aborts cleanly with zero partial writes.
  - **Guards against stale sync:** Records the latest `run_id` before fetching and verifies inside `BEGIN IMMEDIATE` that no concurrent sync committed in the meantime; if one did, the transaction rolls back and aborts with `StaleSyncError` (exit code 2).
  - Meetings that roll out of the 3-month window transition to `visibility_status = 'unknown_not_in_window'` rather than being deleted.
  - **Safe offline demo:** `demo` runs against a temporary DB by default and refuses (`FileExistsError`, exit code 2 via `O_CREAT | O_EXCL`) to write into an existing `--db` path.

## Limitations

- **Exact Rolling 3-Month Window:** Only previous, current, and next Cleveland local months are queried per sync (spillover cells from adjacent months are excluded); older historical meetings outside that window are not backfilled.
- **Markup Dependency:** Relies on Lakewood's current WordPress *My Calendar* markup (`mc-main`, JSON-LD `Event`, `mc-event-container`, `event-main`, `event-sidebar`). Major site redesigns or truncated HTML trigger `ParseError` safely without corrupting stored state.
- **Optional PDF Text Extraction Caveats:** Text extraction is skipped for PDFs above the extraction input caps (16 MiB `pdftotext` / 8 MiB stdlib), capped at 100 pages / 256 KiB text (and 4 MiB decompression / 256 streams in stdlib), and unavailable for scanned image-only PDFs without OCR or complex PDF encodings when `pdftotext` is absent. In all such cases, PDFs up to 96 MiB are still SHA-256 hashed and revisions are reported honestly as binary-only byte changes.
- **Primary Agenda Link:** Tracks the primary official Lakewood PDF linked in `event-main` per meeting.

## Runnable Sample Output (Synthetic Offline Demo: `python3 -m lakewood_tracker demo`)

> **Note:** The output below is from the **synthetic** offline demo (`fixtures/offline_demo/`, zero network), not a live run against `lakewoodoh.gov`.

```text
======================================================================
SYNTHETIC OFFLINE DEMO (Lakewood, OH Regular City Council Tracker)
Uses clearly labeled local synthetic HTML fixtures & tiny real PDFs.
Zero network requests are made during this demo.
======================================================================

--- Stage 1: Baseline ---
Baseline recorded at 2026-12-10T19:00:00Z (run #1, 3 regular City Council meetings tracked).
  - 2026-11-16 | City Council Meeting | agenda_posted (https://lakewoodoh.gov/wp-content/uploads/2026/11/SCAN-11-16-26.pdf, sha256=be66acae5c9d) | https://lakewoodoh.gov/events/city-council-meeting-20/
  - 2026-12-07 | City Council Meeting | agenda_posted (https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf, sha256=a66a1f03216e) | https://lakewoodoh.gov/events/city-council-meeting-9/
  - 2026-12-21 | City Council Meeting | no_agenda | https://lakewoodoh.gov/events/city-council-meeting-10/

--- Stage 2: Same-URL PDF Revision, Newly Posted Agenda & New Meeting ---
Lakewood City Council updates at 2026-12-11T19:00:00Z (run #2, 4 change(s)):
[AGENDA_POSTED] 2026-12-21 - City Council Meeting: Agenda newly posted: https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-21-26.pdf
  Event:  https://lakewoodoh.gov/events/city-council-meeting-10/
  Agenda: https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-21-26.pdf (sha256=0dd948d0e217)
[NEW_MEETING] 2027-01-04 - City Council Meeting: New regular meeting (2027-01-04) (no agenda yet)
  Event:  https://lakewoodoh.gov/events/city-council-meeting-11/?mc_id=2210
[AGENDA_REVISED] 2026-11-16 - City Council Meeting: Same-URL agenda PDF replaced (v2)
  Event:  https://lakewoodoh.gov/events/city-council-meeting-20/
  Agenda: https://lakewoodoh.gov/wp-content/uploads/2026/11/SCAN-11-16-26.pdf (sha256=36fc23bafad7)
  Diff:
    Binary-only PDF revision (no extractable text diff available; old=be66acae5c9d 603 bytes -> new=36fc23bafad7 617 bytes).
[AGENDA_REVISED] 2026-12-07 - City Council Meeting: Same-URL agenda PDF replaced (v2)
  Event:  https://lakewoodoh.gov/events/city-council-meeting-9/
  Agenda: https://lakewoodoh.gov/wp-content/uploads/2026/12/DOC-12-07-26.pdf (sha256=b26e41e78748)
  Diff:
    --- agenda@a66a1f03216e
    +++ agenda@b26e41e78748
    @@ -1,4 +1,5 @@
    -SYNTHETIC FIXTURE - Lakewood City Council Regular Meeting Agenda
    +SYNTHETIC FIXTURE - Lakewood City Council Regular Meeting Agenda (REVISED)
     Date: December 7, 2026 - 7:30 PM - City Hall Auditorium
     Item 1: Approval of Minutes of November 16, 2026
    -Item 2: Ordinance 41-26 - Annual Appropriations Budget
    +Item 2: Ordinance 41-26 - Annual Appropriations Budget (Amended)
    +Item 3: Resolution 44-26 - Lakewood Park Lighting Upgrade

--- Stage 3: Unchanged (Quiet) ---
(quiet: no output emitted)
```

## Optional Local Cron Setup (Not Installed Automatically)

Because unchanged runs emit **no output**, `sync` works cleanly with local `cron` using a persistent SQLite database. First, replace `/path/to/public-meeting-tracker` with your actual repository path and ensure the `data/` directory exists (the shell opens `data/cron.log` for redirection before Python runs):

```bash
mkdir -p /path/to/public-meeting-tracker/data
```

Example: check once daily at 8:15 AM Cleveland time using `scripts/sync-lakewood.sh` (which changes to the repository root and runs `python3 -m lakewood_tracker sync --db data/lakewood_meetings.db "$@"`):

```cron
CRON_TZ=America/New_York
15 8 * * * /path/to/public-meeting-tracker/scripts/sync-lakewood.sh --delay 1.5 >> /path/to/public-meeting-tracker/data/cron.log 2>&1
```

To inspect the persistent database at any time:
```bash
python3 -m lakewood_tracker status --db data/lakewood_meetings.db
```

## License

The tracker is released under the [MIT License](LICENSE). This license does not apply to City of Lakewood agendas or other third-party materials the tracker retrieves or links to.
