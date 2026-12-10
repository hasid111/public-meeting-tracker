"""Durable SQLite storage for Lakewood City Council meetings and agenda version history."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import sqlite3
from typing import Callable


class StaleSyncError(Exception):
    """Raised when another sync committed while this sync was in progress."""


_UNSET = object()


@dataclass(frozen=True)
class AgendaSnapshot:
    agenda_url: str
    content_sha256: str
    content_length: int
    etag: str | None = None
    last_modified: str | None = None
    extracted_text: str | None = None
    extraction_method: str = "none"
    last_verified_at: str | None = None


@dataclass(frozen=True)
class MeetingSnapshot:
    canonical_url: str
    title: str
    meeting_date: str | None
    meeting_time: str | None
    location: str | None
    source_calendar_url: str
    agenda: AgendaSnapshot | None = None
    event_etag: str | None = None
    event_last_modified: str | None = None


@dataclass(frozen=True)
class ChangeRecord:
    meeting_url: str
    meeting_date: str | None
    title: str
    change_type: str  # new_meeting | agenda_posted | agenda_revised
    summary: str
    agenda_url: str | None = None
    old_sha256: str | None = None
    new_sha256: str | None = None
    diff_text: str | None = None


@dataclass(frozen=True)
class SyncCommitResult:
    run_id: int
    is_baseline: bool
    observed_at: str
    meetings_in_window: int
    changes: list[ChangeRecord]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    observed_at TEXT NOT NULL,
    is_baseline INTEGER NOT NULL,
    target_months_json TEXT NOT NULL,
    meetings_in_window INTEGER NOT NULL,
    changes_count INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meetings (
    canonical_url TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    meeting_date TEXT,
    meeting_time TEXT,
    location TEXT,
    source_calendar_url TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    visibility_status TEXT NOT NULL,
    agenda_status TEXT NOT NULL,
    current_agenda_url TEXT,
    current_agenda_sha256 TEXT,
    event_etag TEXT,
    event_last_modified TEXT
);

CREATE TABLE IF NOT EXISTS agenda_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meeting_url TEXT NOT NULL REFERENCES meetings(canonical_url),
    version_num INTEGER NOT NULL,
    agenda_url TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    content_length INTEGER NOT NULL,
    etag TEXT,
    last_modified TEXT,
    extracted_text TEXT,
    extraction_method TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    source_event_url TEXT NOT NULL,
    last_verified_at TEXT,
    UNIQUE(meeting_url, version_num)
);

CREATE TABLE IF NOT EXISTS change_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(run_id),
    meeting_url TEXT NOT NULL REFERENCES meetings(canonical_url),
    change_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    agenda_url TEXT,
    old_sha256 TEXT,
    new_sha256 TEXT,
    diff_text TEXT,
    created_at TEXT NOT NULL
);
"""


class TrackerStorage:
    """SQLite persistence layer with atomic sync commits and version history."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if db_path != ":memory:" and parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON;")
        self.conn.execute("PRAGMA busy_timeout = 5000;")
        if db_path != ":memory:":
            self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.executescript(SCHEMA_SQL)
        cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(agenda_versions)").fetchall()
        }
        if "last_verified_at" not in cols:
            self.conn.execute("ALTER TABLE agenda_versions ADD COLUMN last_verified_at TEXT;")

    def close(self) -> None:
        self.conn.close()

    def get_latest_run_id(self) -> int | None:
        row = self.conn.execute("SELECT MAX(run_id) AS max_id FROM runs").fetchone()
        if row is None or row["max_id"] is None:
            return None
        return int(row["max_id"])

    def has_baseline(self) -> bool:
        return self.get_latest_run_id() is not None

    def get_meeting(self, canonical_url: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM meetings WHERE canonical_url = ?", (canonical_url,)
        ).fetchone()
        return dict(row) if row else None

    def list_meetings(self) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT * FROM meetings
            ORDER BY COALESCE(meeting_date, '9999-99-99') ASC, canonical_url ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_agenda_versions(self, meeting_url: str) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT * FROM agenda_versions
            WHERE meeting_url = ?
            ORDER BY version_num ASC
            """,
            (meeting_url,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_latest_agenda_snapshot(self, meeting_url: str) -> AgendaSnapshot | None:
        row = self.conn.execute(
            """
            SELECT * FROM agenda_versions
            WHERE meeting_url = ?
            ORDER BY version_num DESC
            LIMIT 1
            """,
            (meeting_url,),
        ).fetchone()
        if not row:
            return None
        return AgendaSnapshot(
            agenda_url=row["agenda_url"],
            content_sha256=row["content_sha256"],
            content_length=row["content_length"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            extracted_text=row["extracted_text"],
            extraction_method=row["extraction_method"],
            last_verified_at=row["last_verified_at"] or row["observed_at"],
        )

    def commit_sync(
        self,
        *,
        observed_at: str,
        target_months: list[tuple[int, int]],
        meetings: list[MeetingSnapshot],
        diff_fn: Callable[[AgendaSnapshot, AgendaSnapshot], str | None] | None = None,
        expected_latest_run_id: int | None | object = _UNSET,
    ) -> SyncCommitResult:
        """Atomically persist a complete sync snapshot and compute changes."""
        changes: list[ChangeRecord] = []

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            current_latest_run_id = self.get_latest_run_id()
            if (
                expected_latest_run_id is not _UNSET
                and current_latest_run_id != expected_latest_run_id
            ):
                raise StaleSyncError(
                    f"Concurrent sync detected: expected latest run_id={expected_latest_run_id!r}, "
                    f"found {current_latest_run_id!r}"
                )
            is_baseline = current_latest_run_id is None
            cur = self.conn.execute(
                """
                INSERT INTO runs (observed_at, is_baseline, target_months_json, meetings_in_window, changes_count)
                VALUES (?, ?, ?, ?, 0)
                """,
                (
                    observed_at,
                    1 if is_baseline else 0,
                    json.dumps(target_months),
                    len(meetings),
                ),
            )
            run_id = int(cur.lastrowid)

            seen_urls: set[str] = set()
            for snap in meetings:
                seen_urls.add(snap.canonical_url)
                existing = self.get_meeting(snap.canonical_url)
                latest_agenda = self.get_latest_agenda_snapshot(snap.canonical_url)

                agenda_status = "agenda_posted" if snap.agenda is not None else "no_agenda"
                agenda_url = snap.agenda.agenda_url if snap.agenda else None
                agenda_sha = snap.agenda.content_sha256 if snap.agenda else None

                if existing is None:
                    self.conn.execute(
                        """
                        INSERT INTO meetings (
                            canonical_url, title, meeting_date, meeting_time, location,
                            source_calendar_url, first_seen_at, last_seen_at,
                            visibility_status, agenda_status,
                            current_agenda_url, current_agenda_sha256,
                            event_etag, event_last_modified
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)
                        """,
                        (
                            snap.canonical_url,
                            snap.title,
                            snap.meeting_date,
                            snap.meeting_time,
                            snap.location,
                            snap.source_calendar_url,
                            observed_at,
                            observed_at,
                            agenda_status,
                            agenda_url,
                            agenda_sha,
                            snap.event_etag,
                            snap.event_last_modified,
                        ),
                    )
                    if snap.agenda is not None:
                        self._insert_agenda_version(
                            snap.canonical_url, 1, snap.agenda, observed_at
                        )
                    if not is_baseline:
                        summary = (
                            f"New regular meeting ({snap.meeting_date or 'date TBD'})"
                            + (" with agenda posted" if snap.agenda else " (no agenda yet)")
                        )
                        changes.append(
                            ChangeRecord(
                                meeting_url=snap.canonical_url,
                                meeting_date=snap.meeting_date,
                                title=snap.title,
                                change_type="new_meeting",
                                summary=summary,
                                agenda_url=agenda_url,
                                new_sha256=agenda_sha,
                            )
                        )
                else:
                    # Preserve previously known agenda if current snapshot has one;
                    # if agenda disappeared from page, keep status honest as no_agenda without deleting history
                    self.conn.execute(
                        """
                        UPDATE meetings
                        SET title = ?,
                            meeting_date = COALESCE(?, meeting_date),
                            meeting_time = COALESCE(?, meeting_time),
                            location = COALESCE(?, location),
                            source_calendar_url = ?,
                            last_seen_at = ?,
                            visibility_status = 'active',
                            agenda_status = ?,
                            current_agenda_url = ?,
                            current_agenda_sha256 = ?,
                            event_etag = COALESCE(?, event_etag),
                            event_last_modified = COALESCE(?, event_last_modified)
                        WHERE canonical_url = ?
                        """,
                        (
                            snap.title,
                            snap.meeting_date,
                            snap.meeting_time,
                            snap.location,
                            snap.source_calendar_url,
                            observed_at,
                            agenda_status,
                            agenda_url,
                            agenda_sha,
                            snap.event_etag,
                            snap.event_last_modified,
                            snap.canonical_url,
                        ),
                    )
                    if snap.agenda is not None:
                        if latest_agenda is None:
                            self._insert_agenda_version(
                                snap.canonical_url, 1, snap.agenda, observed_at
                            )
                            if not is_baseline:
                                changes.append(
                                    ChangeRecord(
                                        meeting_url=snap.canonical_url,
                                        meeting_date=snap.meeting_date or existing["meeting_date"],
                                        title=snap.title,
                                        change_type="agenda_posted",
                                        summary=f"Agenda newly posted: {snap.agenda.agenda_url}",
                                        agenda_url=snap.agenda.agenda_url,
                                        new_sha256=snap.agenda.content_sha256,
                                    )
                                )
                        elif (
                            snap.agenda.content_sha256 != latest_agenda.content_sha256
                            or snap.agenda.agenda_url != latest_agenda.agenda_url
                        ):
                            next_ver = self._next_version_num(snap.canonical_url)
                            self._insert_agenda_version(
                                snap.canonical_url, next_ver, snap.agenda, observed_at
                            )
                            diff_text = diff_fn(latest_agenda, snap.agenda) if diff_fn else None
                            if not is_baseline:
                                same_url = snap.agenda.agenda_url == latest_agenda.agenda_url
                                reason = (
                                    "Same-URL agenda PDF replaced"
                                    if same_url
                                    else f"Agenda PDF updated to {snap.agenda.agenda_url}"
                                )
                                changes.append(
                                    ChangeRecord(
                                        meeting_url=snap.canonical_url,
                                        meeting_date=snap.meeting_date or existing["meeting_date"],
                                        title=snap.title,
                                        change_type="agenda_revised",
                                        summary=f"{reason} (v{next_ver})",
                                        agenda_url=snap.agenda.agenda_url,
                                        old_sha256=latest_agenda.content_sha256,
                                        new_sha256=snap.agenda.content_sha256,
                                        diff_text=diff_text,
                                    )
                                )
                        else:
                            # Same agenda URL & SHA-256: refresh verification timestamp/validators in place
                            self._refresh_latest_agenda_metadata(
                                snap.canonical_url, snap.agenda
                            )

            # Any previously active meeting not seen in this calendar window becomes unknown_not_in_window (never deleted)
            active_rows = self.conn.execute(
                "SELECT canonical_url FROM meetings WHERE visibility_status = 'active'"
            ).fetchall()
            for row in active_rows:
                if row["canonical_url"] not in seen_urls:
                    self.conn.execute(
                        "UPDATE meetings SET visibility_status = 'unknown_not_in_window' WHERE canonical_url = ?",
                        (row["canonical_url"],),
                    )

            for ch in changes:
                self.conn.execute(
                    """
                    INSERT INTO change_events (
                        run_id, meeting_url, change_type, summary,
                        agenda_url, old_sha256, new_sha256, diff_text, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        ch.meeting_url,
                        ch.change_type,
                        ch.summary,
                        ch.agenda_url,
                        ch.old_sha256,
                        ch.new_sha256,
                        ch.diff_text,
                        observed_at,
                    ),
                )

            self.conn.execute(
                "UPDATE runs SET changes_count = ? WHERE run_id = ?",
                (len(changes), run_id),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

        return SyncCommitResult(
            run_id=run_id,
            is_baseline=is_baseline,
            observed_at=observed_at,
            meetings_in_window=len(meetings),
            changes=changes,
        )

    def _next_version_num(self, meeting_url: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version_num), 0) + 1 AS n FROM agenda_versions WHERE meeting_url = ?",
            (meeting_url,),
        ).fetchone()
        return int(row["n"])

    def _refresh_latest_agenda_metadata(
        self,
        meeting_url: str,
        agenda: AgendaSnapshot,
    ) -> None:
        self.conn.execute(
            """
            UPDATE agenda_versions
            SET etag = COALESCE(?, etag),
                last_modified = COALESCE(?, last_modified),
                last_verified_at = COALESCE(?, last_verified_at)
            WHERE id = (
                SELECT id FROM agenda_versions
                WHERE meeting_url = ?
                ORDER BY version_num DESC
                LIMIT 1
            )
            """,
            (
                agenda.etag,
                agenda.last_modified,
                agenda.last_verified_at,
                meeting_url,
            ),
        )

    def _insert_agenda_version(
        self,
        meeting_url: str,
        version_num: int,
        agenda: AgendaSnapshot,
        observed_at: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO agenda_versions (
                meeting_url, version_num, agenda_url, content_sha256,
                content_length, etag, last_modified, extracted_text,
                extraction_method, observed_at, source_event_url, last_verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                meeting_url,
                version_num,
                agenda.agenda_url,
                agenda.content_sha256,
                agenda.content_length,
                agenda.etag,
                agenda.last_modified,
                agenda.extracted_text,
                agenda.extraction_method,
                observed_at,
                meeting_url,
                agenda.last_verified_at or observed_at,
            ),
        )
