"""Command-line interface for Lakewood City Council Meeting & Agenda Tracker."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import sys

from lakewood_tracker.net import DEFAULT_DELAY_SECONDS, DEFAULT_TIMEOUT_SECONDS, FetchError, HttpFetcher
from lakewood_tracker.parser import ParseError
from lakewood_tracker.storage import StaleSyncError, TrackerStorage
from lakewood_tracker.tracker import MeetingTracker, format_sync_json, format_sync_report


def _parse_iso_now(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def cmd_sync(args: argparse.Namespace) -> int:
    storage = TrackerStorage(args.db)
    try:
        fetcher = HttpFetcher(
            timeout_seconds=args.timeout,
            delay_seconds=args.delay,
            check_robots=True,
        )
        tracker = MeetingTracker(storage=storage, fetcher=fetcher)
        result = tracker.sync(now=_parse_iso_now(args.now))
        if args.json:
            print(format_sync_json(result))
        else:
            report = format_sync_report(result, storage=storage, verbose=args.verbose)
            if report:
                print(report)
        return 0
    except (FetchError, ParseError, StaleSyncError) as exc:
        print(f"ERROR: Sync aborted without modifying database: {exc}", file=sys.stderr)
        return 2
    finally:
        storage.close()


def cmd_status(args: argparse.Namespace) -> int:
    storage = TrackerStorage(args.db)
    try:
        meetings = storage.list_meetings()
        if args.json:
            out = []
            for m in meetings:
                item = dict(m)
                item["agenda_versions"] = storage.get_agenda_versions(m["canonical_url"])
                out.append(item)
            print(json.dumps(out, indent=2))
            return 0

        if not meetings:
            print("No meetings recorded yet. Run `sync` or `demo` first.")
            return 0

        for m in meetings:
            versions = storage.get_agenda_versions(m["canonical_url"])
            agenda_info = (
                f"{m['agenda_status']} (v{len(versions)}, sha256={m['current_agenda_sha256'][:12]})"
                if m["agenda_status"] == "agenda_posted" and m["current_agenda_sha256"]
                else m["agenda_status"]
            )
            print(
                f"{m['meeting_date'] or 'TBD'} | {m['visibility_status']} | "
                f"{agenda_info} | {m['canonical_url']}"
            )
            if m["current_agenda_url"]:
                print(f"    Agenda URL: {m['current_agenda_url']}")
        return 0
    finally:
        storage.close()


def cmd_demo(args: argparse.Namespace) -> int:
    from lakewood_tracker.demo import run_offline_demo

    try:
        output = run_offline_demo(db_path=args.db)
    except FileExistsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(output)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lakewood-tracker",
        description="Track Lakewood, OH regular City Council meetings and agenda PDF revisions.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync", help="Fetch Lakewood calendar/events/agendas and update SQLite.")
    p_sync.add_argument("--db", default="data/lakewood_meetings.db", help="Path to SQLite database.")
    p_sync.add_argument("--delay", type=float, default=DEFAULT_DELAY_SECONDS, help="Polite delay between requests (seconds).")
    p_sync.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="HTTP timeout per request (seconds).")
    p_sync.add_argument("--verbose", action="store_true", help="Print status even when unchanged.")
    p_sync.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_sync.add_argument("--now", default=None, help="Override UTC timestamp (ISO-8601) for testing.")
    p_sync.set_defaults(func=cmd_sync)

    p_status = sub.add_parser("status", help="Inspect tracked meetings and agenda history in SQLite.")
    p_status.add_argument("--db", default="data/lakewood_meetings.db", help="Path to SQLite database.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_status)

    p_demo = sub.add_parser("demo", help="Run reproducible offline demo with synthetic PDFs and fixtures.")
    p_demo.add_argument("--db", default=None, help="Optional SQLite DB path (uses temp DB if omitted).")
    p_demo.set_defaults(func=cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)
