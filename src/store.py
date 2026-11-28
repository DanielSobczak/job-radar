"""SQLite storage layer for Job Radar.

Handles dedup, persistence, scoring results, and status tracking.
Database path is passed in to support multi-profile operation.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Callable, Generator, Iterable, Literal

from src.duplicates import DUPLICATE_REASON, location_label
from src.prefilter import IGNORED_COMPANY_REASON, is_ignored_company
from src.models import CandidateJob, RawJob, ScoredJob, ScoringProvenance
from src.salary import parse_salary_string
from src.score_normalization import normalize_persisted_priority

logger = logging.getLogger(__name__)
UpsertProgressCallback = Callable[[str, int, int], None]
UPSERT_WRITE_CHUNK_SIZE = 5000
APPLICATION_EVENT_ORDER_SQL = "occurred_at ASC, sort_order ASC, id ASC"
APPLICATION_SCHEDULED_EVENT_ORDER_SQL = "CASE WHEN scheduled_for IS NULL OR scheduled_for = '' THEN 1 ELSE 0 END ASC, scheduled_for ASC, id ASC"
APPLICATION_EVENT_LABELS = {
    "applied": "Applied",
    "screening": "Screening",
    "interviewing": "Interviewing",
    "offer": "Offer",
    "accepted": "Accepted",
    "rejected_by_company": "Rejected",
    "rejected_by_user": "Withdrawn",
    "ghosted": "Ghosted",
}
APPLICATION_STALLED_THRESHOLD_DAYS = {
    "applied": 30,
    "screening": 21,
    "interviewing": 14,
}
SALARY_BUCKET_ORDER = [
    "Undisclosed",
    "< 60k",
    *[
        f"{min_salary}k-{min_salary + 10}k"
        for min_salary in range(60, 200, 10)
    ],
    "200k+",
]
JOB_IS_FRESH_SQL = """CASE
    WHEN jobs.source = 'pipeline'
     AND (SELECT value FROM metadata WHERE key = 'previous_collection_run_at') IS NOT NULL
     AND julianday(jobs.first_seen_at) > julianday(
         (SELECT value FROM metadata WHERE key = 'previous_collection_run_at')
     )
    THEN 1
    ELSE 0
END AS is_fresh"""


def _representative_annual_salary(
    salary_text: str | None,
    salary_min: int | None,
    salary_max: int | None,
) -> int | None:
    """Return an annualized representative salary for bucketing market data."""
    parsed_min, parsed_max, _ = parse_salary_string(salary_text)

    normalized_min = parsed_min if parsed_min is not None else salary_min
    normalized_max = parsed_max if parsed_max is not None else salary_max

    if normalized_min is None and normalized_max is None:
        return None
    if normalized_min is None:
        return int(normalized_max)
    if normalized_max is None or normalized_max < normalized_min:
        return int(normalized_min)

    return int(round((normalized_min + normalized_max) / 2))


def _salary_bucket_sort_key(currency: str | None, salary_range: str) -> tuple[int, str, int]:
    if salary_range == "Undisclosed":
        return (0, "", 0)

    try:
        bucket_index = SALARY_BUCKET_ORDER.index(salary_range)
    except ValueError:
        bucket_index = len(SALARY_BUCKET_ORDER)

    return (1, currency or "Unknown", bucket_index)


def _default_stage_label(canonical_phase: str) -> str:
    """Return the default display label for a canonical tracker phase."""
    return APPLICATION_EVENT_LABELS.get(
        canonical_phase,
        canonical_phase.replace("_", " ").title(),
    )


def _is_stage_event(event: sqlite3.Row | dict) -> bool:
    return str(event["event_type"]) == "stage"


def _is_completed_event(event: sqlite3.Row | dict) -> bool:
    return str(event["lifecycle_state"]) != "scheduled"


def _is_completed_stage_event(event: sqlite3.Row | dict) -> bool:
    return _is_completed_event(event) and _is_stage_event(event)


def _default_scheduled_phase(current_status: str | None) -> str:
    """Return the default canonical phase for the next scheduled stage."""
    suggested_next_stage = {
        "applied": "screening",
        "screening": "interviewing",
        "interviewing": "interviewing",
        "offer": "accepted",
        "accepted": "accepted",
        "rejected_by_company": "applied",
        "rejected_by_user": "applied",
        "ghosted": "screening",
    }
    return suggested_next_stage.get(current_status, "screening")


def _is_stalled_application(
    status: str | None,
    latest_activity_at: datetime | None,
    has_upcoming_stage: bool,
    today: datetime | None = None,
) -> bool:
    """Return whether an application should show the stalled badge."""
    if has_upcoming_stage or latest_activity_at is None:
        return False

    threshold_days = APPLICATION_STALLED_THRESHOLD_DAYS.get(status or "")
    if threshold_days is None:
        return False

    current_day = (today or datetime.utcnow()).date()
    anchor_day = latest_activity_at.date()
    return (current_day - anchor_day).days >= threshold_days

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ats_platform TEXT NOT NULL,
    company_slug TEXT NOT NULL,
    job_id TEXT NOT NULL,
    company_name TEXT,
    company_metadata TEXT,
    title TEXT NOT NULL,
    location TEXT,
    location_metadata TEXT,
    url TEXT NOT NULL,
    description TEXT,
    posted_at TEXT,
    first_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at TEXT,

    -- Scoring results (filled after LLM scoring)
    fit_score INTEGER,
    score_reasoning TEXT,
    score_breakdown TEXT,
    scored_at TEXT,

    -- Status tracking
    status TEXT DEFAULT 'new',
    application_status TEXT,
    applied_at TEXT,
    notes TEXT,
    next_step TEXT,
    next_step_date TEXT,
    source TEXT DEFAULT 'pipeline',
    collection_provider TEXT,
    dismissal_reason TEXT,
    match_tier TEXT,
    salary TEXT,
    salary_min INTEGER,
    salary_max INTEGER,
    salary_currency TEXT,
    is_sparse INTEGER DEFAULT 0,

    UNIQUE(ats_platform, company_slug, job_id)
);

CREATE INDEX IF NOT EXISTS idx_first_seen ON jobs(first_seen_at);
CREATE INDEX IF NOT EXISTS idx_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_score ON jobs(fit_score);
CREATE INDEX IF NOT EXISTS idx_last_seen ON jobs(last_seen_at);
CREATE TABLE IF NOT EXISTS job_scoring_attempts (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    attempted_at TEXT NOT NULL,
    model TEXT NOT NULL,
    rubric_version TEXT NOT NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_scoring_attempts_job ON job_scoring_attempts(job_id, id);
CREATE INDEX IF NOT EXISTS idx_scoring_failures_when ON job_scoring_attempts(attempted_at) WHERE error IS NOT NULL;
CREATE TABLE IF NOT EXISTS application_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    event_type TEXT NOT NULL DEFAULT 'stage',
    lifecycle_state TEXT NOT NULL DEFAULT 'completed',
    canonical_phase TEXT NOT NULL,
    stage_label TEXT NOT NULL,
    note TEXT,
    occurred_at TEXT NOT NULL DEFAULT (datetime('now')),
    scheduled_for TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT 'system',
    FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_app_events_job ON application_events(job_id);
CREATE TABLE IF NOT EXISTS metadata (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


class Store:
    """SQLite-backed job storage with context-managed connections."""

    _initialized_paths: set[str] = set()
    _init_lock = threading.Lock()
    _busy_timeout_ms = 30_000

    def __init__(self, db_path: str) -> None:
        self.db_path = os.path.abspath(db_path)
        # Ensure the parent directory exists
        os.makedirs(os.path.dirname(self.db_path) or ".", exist_ok=True)
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        """Initialize schema and WAL mode once per database path in this process."""
        if self.db_path in self._initialized_paths and os.path.exists(self.db_path):
            return

        with self._init_lock:
            if self.db_path in self._initialized_paths and os.path.exists(self.db_path):
                return
            self._init_db()
            self._initialized_paths.add(self.db_path)

    def _init_db(self) -> None:
        """Create tables and indexes if they don't exist."""
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")

            existing_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }

            for col, col_type in [
                ("dismissal_reason", "TEXT"),
                ("match_tier", "TEXT"),
                ("salary", "TEXT"),
                ("salary_min", "INTEGER"),
                ("salary_max", "INTEGER"),
                ("salary_currency", "TEXT"),
                ("is_sparse", "INTEGER DEFAULT 0"),
                ("location_metadata", "TEXT"),
                ("company_metadata", "TEXT"),
                ("application_status", "TEXT"),
                ("applied_at", "TEXT"),
                ("notes", "TEXT"),
                ("next_step", "TEXT"),
                ("next_step_date", "TEXT"),
                ("source", "TEXT DEFAULT 'pipeline'"),
                ("collection_provider", "TEXT"),
                ("duplicate_of", "INTEGER"),
            ]:
                if col in existing_columns:
                    continue
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {col_type}")
                logger.debug("Migrated DB: Added '%s' column", col)

            event_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(application_events)").fetchall()
            }
            for col, col_type in [
                ("event_type", "TEXT DEFAULT 'stage'"),
                ("lifecycle_state", "TEXT DEFAULT 'completed'"),
                ("canonical_phase", "TEXT"),
                ("stage_label", "TEXT"),
                ("occurred_at", "TEXT"),
                ("scheduled_for", "TEXT"),
                ("sort_order", "INTEGER"),
                ("created_by", "TEXT DEFAULT 'system'"),
            ]:
                if col in event_columns:
                    continue
                conn.execute(f"ALTER TABLE application_events ADD COLUMN {col} {col_type}")
                logger.debug("Migrated DB: Added application_events.%s column", col)

            # Migrate legacy status='applied' rows to the tracker-specific application_status field.
            conn.execute(
                """UPDATE jobs
                   SET application_status = 'applied'
                   WHERE status = 'applied' AND application_status IS NULL"""
            )
            conn.execute(
                """UPDATE jobs
                   SET applied_at = COALESCE(last_seen_at, first_seen_at)
                   WHERE status = 'applied' AND applied_at IS NULL"""
            )
            conn.execute("UPDATE jobs SET source = 'pipeline' WHERE source IS NULL")
            conn.execute("UPDATE jobs SET url = '' WHERE source = 'manual' AND url LIKE 'manual://%'")
            if "status" in event_columns or "created_at" in event_columns:
                insert_columns = ["job_id"]
                insert_select = ["jobs.id"]
                if "status" in event_columns:
                    insert_columns.append("status")
                    insert_select.append("'applied'")
                if "created_at" in event_columns:
                    insert_columns.append("created_at")
                    insert_select.append("COALESCE(jobs.applied_at, jobs.first_seen_at)")
                insert_columns.extend([
                    "event_type",
                    "canonical_phase",
                    "stage_label",
                    "note",
                    "occurred_at",
                    "sort_order",
                    "created_by",
                ])
                insert_select.extend([
                    "'stage'",
                    "'applied'",
                    "'Applied'",
                    "'Migrated from existing application status'",
                    "COALESCE(jobs.applied_at, jobs.first_seen_at)",
                    "0",
                    "'migration'",
                ])
                conn.execute(
                    f"""INSERT INTO application_events ({", ".join(insert_columns)})
                        SELECT {", ".join(insert_select)}
                        FROM jobs
                        WHERE jobs.application_status = 'applied'
                          AND NOT EXISTS (
                              SELECT 1 FROM application_events ev WHERE ev.job_id = jobs.id
                          )"""
                )
            else:
                conn.execute(
                    """INSERT INTO application_events (
                           job_id, event_type, canonical_phase, stage_label, note, occurred_at, sort_order, created_by
                       )
                       SELECT jobs.id,
                              'stage',
                              'applied',
                              'Applied',
                              'Migrated from existing application status',
                              COALESCE(jobs.applied_at, jobs.first_seen_at),
                              0,
                              'migration'
                       FROM jobs
                       WHERE jobs.application_status = 'applied'
                         AND NOT EXISTS (
                             SELECT 1 FROM application_events ev WHERE ev.job_id = jobs.id
                         )"""
                )
            if "status" in event_columns:
                conn.execute(
                    """UPDATE application_events
                       SET canonical_phase = COALESCE(canonical_phase, status)
                       WHERE canonical_phase IS NULL"""
                )
                conn.execute(
                    """UPDATE application_events
                       SET status = COALESCE(status, canonical_phase)
                       WHERE status IS NULL"""
                )
            conn.execute(
                f"""UPDATE application_events
                    SET stage_label = CASE COALESCE(canonical_phase, '')
                        WHEN 'applied' THEN 'Applied'
                        WHEN 'screening' THEN 'Screening'
                        WHEN 'interviewing' THEN 'Interviewing'
                        WHEN 'offer' THEN 'Offer'
                        WHEN 'accepted' THEN 'Accepted'
                        WHEN 'rejected_by_company' THEN 'Rejected'
                        WHEN 'rejected_by_user' THEN 'Withdrawn'
                        WHEN 'ghosted' THEN 'Ghosted'
                        ELSE COALESCE(stage_label, canonical_phase)
                    END
                    WHERE stage_label IS NULL"""
            )
            if "created_at" in event_columns:
                conn.execute(
                    """UPDATE application_events
                       SET occurred_at = COALESCE(occurred_at, created_at)
                       WHERE occurred_at IS NULL"""
                )
                conn.execute(
                    """UPDATE application_events
                       SET created_at = COALESCE(created_at, occurred_at)
                       WHERE created_at IS NULL"""
                )
            conn.execute(
                """UPDATE application_events
                   SET event_type = COALESCE(event_type, 'stage')
                   WHERE event_type IS NULL"""
            )
            conn.execute(
                """UPDATE application_events
                   SET lifecycle_state = COALESCE(lifecycle_state, 'completed')
                   WHERE lifecycle_state IS NULL"""
            )
            conn.execute(
                """UPDATE application_events
                   SET created_by = CASE
                       WHEN created_by IS NOT NULL THEN created_by
                       WHEN note = 'Migrated from existing application status' THEN 'migration'
                       ELSE 'system'
                   END
                   WHERE created_by IS NULL"""
            )
            conn.execute(
                """UPDATE application_events AS ev
                   SET sort_order = (
                       SELECT COUNT(*)
                       FROM application_events AS prev
                       WHERE prev.job_id = ev.job_id
                         AND prev.occurred_at = ev.occurred_at
                         AND prev.id < ev.id
                   )
                   WHERE sort_order IS NULL"""
            )
            conn.execute(
                """UPDATE application_events
                   SET occurred_at = (
                       SELECT jobs.applied_at
                       FROM jobs
                       WHERE jobs.id = application_events.job_id
                   )
                   WHERE canonical_phase = 'applied'
                     AND EXISTS (
                         SELECT 1
                         FROM jobs
                         WHERE jobs.id = application_events.job_id
                           AND jobs.applied_at IS NOT NULL
                     )
                     AND id = (
                         SELECT ev.id
                         FROM application_events ev
                         WHERE ev.job_id = application_events.job_id
                           AND ev.canonical_phase = 'applied'
                         ORDER BY ev.occurred_at ASC, ev.sort_order ASC, ev.id ASC
                         LIMIT 1
                     )"""
            )
            conn.execute(
                """DELETE FROM application_events
                   WHERE id IN (
                       SELECT ev.id
                       FROM application_events ev
                       JOIN (
                           SELECT
                               job_id,
                               canonical_phase,
                               stage_label,
                               COALESCE(note, '') AS note_key,
                               occurred_at,
                               MIN(id) AS keep_id,
                               COUNT(*) AS cnt
                           FROM application_events
                           GROUP BY job_id, canonical_phase, stage_label, COALESCE(note, ''), occurred_at
                           HAVING COUNT(*) > 1
                       ) dup
                         ON dup.job_id = ev.job_id
                        AND dup.canonical_phase = ev.canonical_phase
                        AND dup.stage_label = ev.stage_label
                        AND dup.note_key = COALESCE(ev.note, '')
                        AND dup.occurred_at = ev.occurred_at
                       WHERE ev.id != dup.keep_id
                   )"""
            )
            conn.execute(
                """UPDATE jobs
                   SET status = CASE
                       WHEN scored_at IS NOT NULL THEN 'scored'
                       ELSE 'new'
                   END
                   WHERE status = 'applied'"""
            )
            conn.execute("UPDATE jobs SET status = 'archived' WHERE status = 'closed'")
            conn.execute(
                """UPDATE jobs
                   SET applied_at = NULL,
                       notes = NULL,
                       next_step = NULL,
                       next_step_date = NULL
                   WHERE application_status IS NULL
                     AND EXISTS (
                         SELECT 1 FROM application_events ev WHERE ev.job_id = jobs.id
                     )"""
            )
            conn.execute(
                """DELETE FROM application_events
                   WHERE job_id IN (
                       SELECT id FROM jobs WHERE application_status IS NULL
                   )"""
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_application_status ON jobs(application_status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_duplicate_of ON jobs(duplicate_of)")
            # Small partial indexes serve the saved Duplicate Posting group load.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_scored_at ON jobs(scored_at) WHERE scored_at IS NOT NULL"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_non_pipeline_source ON jobs(source) WHERE source != 'pipeline'"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_app_events_job_time ON application_events(job_id, occurred_at, sort_order, id)"
            )

            staged_next_steps = conn.execute(
                """SELECT id, application_status, next_step, next_step_date
                   FROM jobs
                   WHERE application_status IS NOT NULL
                     AND (next_step IS NOT NULL OR next_step_date IS NOT NULL)"""
            ).fetchall()
            for row in staged_next_steps:
                existing_scheduled = conn.execute(
                    """SELECT 1
                       FROM application_events
                       WHERE job_id = ? AND lifecycle_state = 'scheduled'
                       LIMIT 1""",
                    (int(row["id"]),),
                ).fetchone()
                if existing_scheduled is not None:
                    continue

                canonical_phase = _default_scheduled_phase(str(row["application_status"]))
                stage_label = str(row["next_step"] or _default_stage_label(canonical_phase))
                scheduled_for = str(row["next_step_date"]) if row["next_step_date"] else None
                self._insert_application_event(
                    conn,
                    db_id=int(row["id"]),
                    canonical_phase=canonical_phase,
                    stage_label=stage_label,
                    note=None,
                    occurred_at=scheduled_for or "",
                    scheduled_for=scheduled_for,
                    lifecycle_state="scheduled",
                    created_by="migration",
                )

            job_ids = [
                int(row["id"])
                for row in conn.execute("SELECT id FROM jobs").fetchall()
            ]
            for job_id in job_ids:
                self._sync_job_tracker_fields_from_timeline(conn, job_id)

            logger.debug("Database initialized at %s", self.db_path)

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection, None, None]:
        """Context-managed database connection."""
        conn = sqlite3.connect(self.db_path, timeout=self._busy_timeout_ms / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _application_event_columns(conn: sqlite3.Connection) -> set[str]:
        """Return current application_events columns for legacy-compatible writes."""
        return {
            str(row[1])
            for row in conn.execute("PRAGMA table_info(application_events)").fetchall()
        }

    @staticmethod
    def _application_event_to_api_dict(row: sqlite3.Row | dict) -> dict:
        """Map the canonical event schema to the public API response shape."""
        lifecycle_state = str(row["lifecycle_state"])
        occurred_at = row["occurred_at"]
        scheduled_for = row["scheduled_for"]
        normalized_occurred_at = None if lifecycle_state == "scheduled" else (str(occurred_at) if occurred_at else None)
        normalized_scheduled_for = str(scheduled_for) if scheduled_for else None
        created_at = normalized_occurred_at or normalized_scheduled_for or str(occurred_at or "")
        return {
            "id": int(row["id"]),
            "job_id": int(row["job_id"]),
            "event_type": str(row["event_type"]),
            "lifecycle_state": lifecycle_state,
            "canonical_phase": str(row["canonical_phase"]),
            "stage_label": str(row["stage_label"]),
            "occurred_at": normalized_occurred_at,
            "scheduled_for": normalized_scheduled_for,
            "status": str(row["canonical_phase"]) if str(row["event_type"]) == "stage" else str(row["event_type"]),
            "note": row["note"],
            "created_at": created_at,
        }

    @staticmethod
    def _derive_application_projection(events: list[sqlite3.Row | dict]) -> tuple[str | None, str | None]:
        """Compute current tracker status and applied date from canonical timeline events."""
        completed_events = [
            event
            for event in events
            if _is_completed_stage_event(event)
        ]
        if not completed_events:
            return None, None

        current_status = str(completed_events[-1]["canonical_phase"])
        first_applied = next(
            (event for event in completed_events if event["canonical_phase"] == "applied"),
            None,
        )
        applied_at = str(first_applied["occurred_at"]) if first_applied is not None else None
        return current_status, applied_at

    def _get_application_events(
        self,
        conn: sqlite3.Connection,
        db_id: int,
    ) -> list[sqlite3.Row]:
        """Return canonical application events ordered for projection and timeline use."""
        return conn.execute(
            f"""SELECT
                    id,
                    job_id,
                    event_type,
                    lifecycle_state,
                    canonical_phase,
                    stage_label,
                    note,
                    occurred_at,
                    scheduled_for,
                    sort_order,
                    created_by
                FROM application_events
                WHERE job_id = ?
                ORDER BY CASE WHEN lifecycle_state = 'scheduled' THEN 1 ELSE 0 END ASC,
                         CASE
                             WHEN lifecycle_state = 'scheduled'
                                 THEN COALESCE(scheduled_for, '9999-12-31T23:59:59')
                             ELSE occurred_at
                         END ASC,
                         sort_order ASC,
                         id ASC""",
            (db_id,),
        ).fetchall()

    def _next_sort_order(
        self,
        conn: sqlite3.Connection,
        db_id: int,
        occurred_at: str,
    ) -> int:
        """Return the next deterministic sort_order for a timestamp bucket."""
        row = conn.execute(
            """SELECT COALESCE(MAX(sort_order), -1) AS max_sort_order
               FROM application_events
               WHERE job_id = ? AND occurred_at = ?""",
            (db_id, occurred_at),
        ).fetchone()
        max_sort_order = int(row["max_sort_order"]) if row is not None else -1
        return max_sort_order + 1

    def _insert_application_event(
        self,
        conn: sqlite3.Connection,
        *,
        db_id: int,
        canonical_phase: str,
        stage_label: str,
        note: str | None,
        occurred_at: str,
        scheduled_for: str | None = None,
        lifecycle_state: str = "completed",
        created_by: str,
        event_type: str = "stage",
    ) -> int:
        """Insert a canonical timeline event and return its row id."""
        sort_order = self._next_sort_order(conn, db_id, occurred_at)
        event_columns = self._application_event_columns(conn)
        insert_columns = ["job_id"]
        insert_values: list[object] = [db_id]
        if "status" in event_columns:
            insert_columns.append("status")
            insert_values.append(canonical_phase)
        if "created_at" in event_columns:
            insert_columns.append("created_at")
            insert_values.append(scheduled_for or occurred_at)
        insert_columns.extend([
            "event_type",
            "lifecycle_state",
            "canonical_phase",
            "stage_label",
            "note",
            "occurred_at",
            "scheduled_for",
            "sort_order",
            "created_by",
        ])
        insert_values.extend([
            event_type,
            lifecycle_state,
            canonical_phase,
            stage_label,
            note,
            occurred_at,
            scheduled_for,
            sort_order,
            created_by,
        ])
        placeholders = ", ".join("?" for _ in insert_columns)
        cursor = conn.execute(
            f"""INSERT INTO application_events ({", ".join(insert_columns)})
                VALUES ({placeholders})""",
            insert_values,
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _get_next_scheduled_event(events: list[sqlite3.Row | dict]) -> sqlite3.Row | dict | None:
        """Return the earliest scheduled stage for projection/UI purposes."""
        scheduled_events = [
            event
            for event in events
            if str(event["lifecycle_state"]) == "scheduled" and _is_stage_event(event)
        ]
        if not scheduled_events:
            return None

        def _scheduled_sort_key(event: sqlite3.Row | dict) -> tuple[int, str, int]:
            scheduled_for = str(event["scheduled_for"]) if event["scheduled_for"] else ""
            return (
                1 if not scheduled_for else 0,
                scheduled_for or "9999-12-31T23:59:59",
                int(event["id"]),
            )

        return sorted(scheduled_events, key=_scheduled_sort_key)[0]

    def _complete_matching_scheduled_event(
        self,
        conn: sqlite3.Connection,
        *,
        db_id: int,
        canonical_phase: str,
        stage_label: str | None,
        note: str | None,
        occurred_at: str,
    ) -> int | None:
        """Convert the matching scheduled stage into a completed event when possible."""
        scheduled_event = conn.execute(
            f"""SELECT id, sort_order, stage_label, note
                FROM application_events
                WHERE job_id = ?
                  AND lifecycle_state = 'scheduled'
                  AND event_type = 'stage'
                  AND canonical_phase = ?
                ORDER BY {APPLICATION_SCHEDULED_EVENT_ORDER_SQL}
                LIMIT 1""",
            (db_id, canonical_phase),
        ).fetchone()
        if scheduled_event is None:
            return None

        sort_order = self._next_sort_order(conn, db_id, occurred_at)
        next_stage_label = stage_label or str(scheduled_event["stage_label"])
        next_note = note if note is not None else scheduled_event["note"]
        event_columns = self._application_event_columns(conn)
        update_sql = [
            "lifecycle_state = 'completed'",
            "stage_label = ?",
            "note = ?",
            "occurred_at = ?",
            "scheduled_for = NULL",
            "sort_order = ?",
        ]
        update_values: list[object] = [next_stage_label, next_note, occurred_at, sort_order]
        if "created_at" in event_columns:
            update_sql.append("created_at = ?")
            update_values.append(occurred_at)
        conn.execute(
            f"""UPDATE application_events
                SET {", ".join(update_sql)}
                WHERE id = ? AND job_id = ?""",
            [*update_values, int(scheduled_event["id"]), db_id],
        )
        return int(scheduled_event["id"])

    def _ensure_response_received_event(
        self,
        conn: sqlite3.Connection,
        *,
        db_id: int,
        occurred_at: str,
        created_by: str,
    ) -> int:
        """Create an explicit completed response milestone if one does not already exist."""
        existing = conn.execute(
            f"""SELECT id
                FROM application_events
                WHERE job_id = ?
                  AND lifecycle_state = 'completed'
                  AND event_type = 'response_received'
                ORDER BY {APPLICATION_EVENT_ORDER_SQL}
                LIMIT 1""",
            (db_id,),
        ).fetchone()
        if existing is not None:
            return int(existing["id"])

        return self._insert_application_event(
            conn,
            db_id=db_id,
            canonical_phase="applied",
            stage_label="Response received",
            note=None,
            occurred_at=occurred_at,
            lifecycle_state="completed",
            created_by=created_by,
            event_type="response_received",
        )

    # ── Upsert ──────────────────────────────────────────────────────

    @staticmethod
    def _job_insert_row(job: RawJob, now: str, collection_provider: str | None) -> tuple:
        company_metadata = Store._serialize_metadata(job.company_metadata) if job.company_metadata else None
        location_metadata = Store._serialize_metadata(job.location_metadata) if job.location_metadata else None
        return (
            job.ats_platform,
            job.company_slug,
            job.job_id,
            job.company_name,
            company_metadata,
            job.title,
            job.location,
            location_metadata,
            job.url,
            job.description,
            job.posted_at,
            now,
            now,
            job.status,
            job.dismissal_reason,
            job.match_tier,
            job.salary,
            job.salary_min,
            job.salary_max,
            job.salary_currency,
            collection_provider,
        )

    def upsert_jobs(
        self,
        jobs: list[RawJob],
        progress_callback: UpsertProgressCallback | None = None,
    ) -> int:
        """Insert jobs, ignore duplicates, and return the count of newly inserted rows."""
        if not jobs:
            return 0
            
        now = datetime.utcnow().isoformat()
        # An active job may first appear through multiple providers in the same batch.
        collectors = {
            (job.ats_platform, job.company_slug, job.job_id): job.collection_provider
            for job in jobs if job.collection_provider and job.status != "dismissed"
        }
        if collectors:
            for job in jobs:
                key = (job.ats_platform, job.company_slug, job.job_id)
                if job.collection_provider and key in collectors and collectors[key] != job.collection_provider:
                    collectors[key] = "multiple"

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            db_has_rows = conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() is not None
            new_jobs_count = 0
            to_backfill_descriptions = [
                (job.description, job.ats_platform, job.company_slug, job.job_id)
                for job in jobs
                if job.description and len(job.description) > 500
            ]

            if db_has_rows:
                total_jobs = len(jobs)
                for start in range(0, total_jobs, UPSERT_WRITE_CHUNK_SIZE):
                    batch = jobs[start:start + UPSERT_WRITE_CHUNK_SIZE]
                    conn.executemany(
                        """UPDATE jobs
                           SET last_seen_at = ?,
                               collection_provider = CASE
                                   WHEN source != 'pipeline' OR status = 'dismissed' OR ? IS NULL THEN collection_provider
                                   WHEN collection_provider IS NULL THEN ?
                                   WHEN collection_provider != ? THEN 'multiple'
                                   ELSE collection_provider
                               END,
                               status = CASE
                                   WHEN status = 'archived' AND application_status IS NULL THEN
                                       CASE WHEN scored_at IS NOT NULL THEN 'scored' ELSE 'new' END
                                   ELSE status
                               END
                           WHERE ats_platform = ? AND company_slug = ? AND job_id = ?""",
                        [
                            (now, job.collection_provider, job.collection_provider, job.collection_provider,
                             job.ats_platform, job.company_slug, job.job_id)
                            for job in batch
                        ],
                    )
                    if progress_callback:
                        progress_callback("Refreshing existing jobs", min(start + len(batch), total_jobs), total_jobs)

            total_jobs = len(jobs)
            for start in range(0, total_jobs, UPSERT_WRITE_CHUNK_SIZE):
                batch = jobs[start:start + UPSERT_WRITE_CHUNK_SIZE]
                before_changes = conn.total_changes
                conn.executemany(
                    "INSERT OR IGNORE INTO jobs (ats_platform, company_slug, job_id, company_name, company_metadata, title, location, location_metadata, url, description, posted_at, first_seen_at, last_seen_at, status, dismissal_reason, match_tier, salary, salary_min, salary_max, salary_currency, collection_provider) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        self._job_insert_row(job, now, collectors.get((job.ats_platform, job.company_slug, job.job_id)))
                        for job in batch
                    ],
                )
                new_jobs_count += conn.total_changes - before_changes
                if progress_callback:
                    progress_callback("Inserting new jobs", min(start + len(batch), total_jobs), total_jobs)

            if db_has_rows and to_backfill_descriptions:
                total_backfills = len(to_backfill_descriptions)
                for start in range(0, total_backfills, UPSERT_WRITE_CHUNK_SIZE):
                    batch = to_backfill_descriptions[start:start + UPSERT_WRITE_CHUNK_SIZE]
                    conn.executemany(
                        "UPDATE jobs SET description = ? WHERE ats_platform = ? AND company_slug = ? AND job_id = ? AND (description IS NULL OR length(description) < 500)",
                        batch,
                    )
                    if progress_callback:
                        progress_callback("Backfilling descriptions", min(start + len(batch), total_backfills), total_backfills)

        logger.info("Upserted %d jobs, %d new", len(jobs), new_jobs_count)
        return new_jobs_count

    # ── Scoring ─────────────────────────────────────────────────────

    def update_score(
        self,
        db_id: int,
        fit_score: int,
        reasoning: str,
        breakdown: dict[str, int],
        key_matches: list[str] | None = None,
        red_flags: list[str] | None = None,
        fit_category: str = "",
        apply_priority: str = "skip",
        skip_reason: str = "none",
        missing_skills: list[str] | None = None,
        normalization_audit: dict[str, object] | None = None,
        provenance: ScoringProvenance | None = None,
        salary: str | None = None,
        salary_min: int | None = None,
        salary_max: int | None = None,
        salary_currency: str | None = None,
        is_sparse: bool = False,
        scoring_model: str | None = None,
        rubric_version: str | None = None,
    ) -> None:
        """Store LLM scoring results for a job."""
        now = datetime.utcnow().isoformat()
        is_sparse_int = 1 if is_sparse else 0
        payload: dict[str, object] = {
            "dimensions": breakdown,
            "key_matches": key_matches or [],
            "red_flags": red_flags or [],
            "fit_category": fit_category or "",
            "apply_priority": apply_priority,
            "skip_reason": skip_reason or "none",
            "missing_skills": missing_skills or [],
            "normalization_audit": normalization_audit or {},
        }
        if provenance:
            payload["llm_provider"] = provenance.llm_provider
            payload["llm_model"] = provenance.model
        breakdown_json = json.dumps(payload)

        with self._connect() as conn:
            updated = conn.execute(
                """UPDATE jobs
                   SET fit_score = ?, score_reasoning = ?, score_breakdown = ?,
                       scored_at = ?,
                       status = CASE WHEN status = 'new' THEN 'scored' ELSE status END,
                       salary = ?,
                       salary_min = ?,
                       salary_max = ?,
                       salary_currency = ?,
                       is_sparse = ?
                   WHERE id = ?""",
                (fit_score, reasoning, breakdown_json, now, salary, salary_min, salary_max, salary_currency, is_sparse_int, db_id),
            )
            if updated.rowcount and scoring_model is not None and rubric_version is not None:
                conn.execute(
                    "INSERT INTO job_scoring_attempts (job_id, attempted_at, model, rubric_version) VALUES (?, ?, ?, ?)",
                    (db_id, now, scoring_model, rubric_version),
                )
        logger.debug("Scored job %d: %d%%", db_id, fit_score)

    def record_scoring_failure(self, db_id: int, model: str, rubric_version: str, error: str) -> None:
        """Record a failed scoring attempt without changing the job or any previous score."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO job_scoring_attempts (job_id, attempted_at, model, rubric_version, error)
                   SELECT id, ?, ?, ?, ? FROM jobs WHERE id = ?""",
                (datetime.utcnow().isoformat(), model, rubric_version, error, db_id),
            )

    @staticmethod
    def _parse_score_breakdown_payload(
        breakdown_raw: str | None,
    ) -> tuple[dict[str, int], str, str, dict[str, object]]:
        """Extract dimensions and metadata from stored score_breakdown JSON."""
        breakdown: dict[str, int] = {}
        apply_priority = "skip"
        skip_reason = "none"
        payload: dict[str, object] = {}

        if not breakdown_raw:
            return breakdown, apply_priority, skip_reason, payload

        try:
            data = json.loads(breakdown_raw)
            if isinstance(data, dict):
                payload = data
                raw_breakdown = data.get("dimensions", {})
                if isinstance(raw_breakdown, dict):
                    breakdown = raw_breakdown
                apply_priority = str(data.get("apply_priority", "skip") or "skip")
                skip_reason = str(data.get("skip_reason", "none") or "none")
        except (json.JSONDecodeError, Exception):
            pass

        return breakdown, apply_priority, skip_reason, payload

    # ── Queries ─────────────────────────────────────────────────────

    def get_unscored(self) -> list[CandidateJob]:
        """Get all jobs that haven't been scored yet (status='new')."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'new' ORDER BY first_seen_at DESC"
            ).fetchall()
        return [self._row_to_candidate(r) for r in rows]

    def get_all_new_jobs(self) -> list[CandidateJob]:
        """Get all jobs with status 'new' for pre-filtering."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE status = 'new' ORDER BY first_seen_at DESC"
            ).fetchall()
        return [self._row_to_candidate(r) for r in rows]

    def get_recent_scored(
        self, days: int = 7, min_score: int = 50
    ) -> list[ScoredJob]:
        """Get scored jobs from last N days with score >= min_score."""
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()

        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM jobs
                   WHERE scored_at IS NOT NULL
                     AND scored_at >= ?
                     AND fit_score >= ?
                   ORDER BY fit_score DESC""",
                (cutoff, min_score),
            ).fetchall()
        return [self._row_to_scored(r) for r in rows]

    def get_job_by_id(self, db_id: int) -> ScoredJob | None:
        """Get a single job by its database row id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE id = ?", (db_id,)
            ).fetchone()
        if row is None:
            return None
        return self._row_to_scored(row)

    # ── Status Management ───────────────────────────────────────────

    def update_status(self, db_id: int, status: str, reason: str | None = None) -> bool:
        """Update job status and optional dismissal reason. Returns True if found."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET status = ?, dismissal_reason = ? WHERE id = ?", 
                (status, reason, db_id)
            )
        if cursor.rowcount > 0:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.debug("Job %d status → %s", db_id, status)
            return True
        logger.warning("Job %d not found", db_id)
        return False

    def update_application_status(
        self,
        db_id: int,
        application_status: str,
        note: str | None = None,
        occurred_at_override: str | None = None,
    ) -> bool:
        """Update tracker status and append a timeline event."""
        now = datetime.utcnow().isoformat()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT application_status, applied_at FROM jobs WHERE id = ?",
                (db_id,),
            ).fetchone()
            if row is None:
                logger.warning("Job %d not found for application status update", db_id)
                return False

            current_status = row["application_status"]
            if current_status == application_status:
                return True

            occurred_at = (
                str(row["applied_at"])
                if current_status is None and application_status == "applied" and row["applied_at"]
                else occurred_at_override or now
            )
            completed_event_id = self._complete_matching_scheduled_event(
                conn,
                db_id=db_id,
                canonical_phase=application_status,
                stage_label=None,
                note=note,
                occurred_at=occurred_at,
            )
            if completed_event_id is None:
                self._insert_application_event(
                    conn,
                    db_id=db_id,
                    canonical_phase=application_status,
                    stage_label=_default_stage_label(application_status),
                    note=note,
                    occurred_at=occurred_at,
                    created_by="user",
                )
            self._sync_job_tracker_fields_from_timeline(conn, db_id)

        self.set_metadata("last_job_status_change_at", now)
        logger.debug("Job %d application_status → %s", db_id, application_status)
        return True

    def update_applied_at(self, db_id: int, applied_at: str | None) -> bool:
        """Update the applied date without mutating tracker history."""
        if applied_at is None:
            logger.warning("Applied date cannot be cleared for job %d", db_id)
            return False

        with self._connect() as conn:
            applied_event = conn.execute(
                f"""SELECT id, occurred_at, sort_order
                    FROM application_events
                    WHERE job_id = ? AND lifecycle_state = 'completed' AND canonical_phase = 'applied'
                    ORDER BY {APPLICATION_EVENT_ORDER_SQL}
                    LIMIT 1""",
                (db_id,),
            ).fetchone()
            if applied_event is None:
                logger.warning("No applied event found for job %d", db_id)
                return False

            sort_order = (
                int(applied_event["sort_order"])
                if applied_event["occurred_at"] == applied_at and "sort_order" in applied_event.keys()
                else self._next_sort_order(conn, db_id, applied_at)
            )
            event_columns = self._application_event_columns(conn)
            update_sql = ["occurred_at = ?", "sort_order = ?"]
            update_values: list[object] = [applied_at, sort_order]
            if "created_at" in event_columns:
                update_sql.append("created_at = ?")
                update_values.append(applied_at)
            cursor = conn.execute(
                f"""UPDATE application_events
                    SET {", ".join(update_sql)}
                    WHERE id = ? AND job_id = ?""",
                [*update_values, int(applied_event["id"]), db_id],
            )
            if cursor.rowcount > 0:
                self._sync_job_tracker_fields_from_timeline(conn, db_id)
        if cursor.rowcount > 0:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.debug("Job %d applied_at updated", db_id)
            return True
        logger.warning("Job %d not found for applied_at update", db_id)
        return False

    def get_first_response_event(self, db_id: int) -> dict | None:
        """Return the first non-applied tracker event for a job."""
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE job_id = ? AND lifecycle_state = 'completed' AND event_type = 'response_received'
                   ORDER BY {APPLICATION_EVENT_ORDER_SQL}
                   LIMIT 1""",
                (db_id,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                f"""SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE job_id = ? AND lifecycle_state = 'completed' AND event_type = 'stage' AND canonical_phase != 'applied'
                   ORDER BY {APPLICATION_EVENT_ORDER_SQL}
                   LIMIT 1""",
                (db_id,),
            ).fetchone()
        return self._application_event_to_api_dict(row) if row is not None else None

    def upsert_response_milestone(self, db_id: int, response_date: str) -> dict | None:
        """Create or update the explicit completed response milestone for a tracked job."""
        with self._connect() as conn:
            job = conn.execute(
                "SELECT id FROM jobs WHERE id = ?",
                (db_id,),
            ).fetchone()
            if job is None:
                return None

            response_event = conn.execute(
                f"""SELECT id, occurred_at, sort_order
                    FROM application_events
                    WHERE job_id = ?
                      AND lifecycle_state = 'completed'
                      AND event_type = 'response_received'
                    ORDER BY {APPLICATION_EVENT_ORDER_SQL}
                    LIMIT 1""",
                (db_id,),
            ).fetchone()

            if response_event is None:
                event_id = self._ensure_response_received_event(
                    conn,
                    db_id=db_id,
                    occurred_at=response_date,
                    created_by="user",
                )
            else:
                sort_order = (
                    int(response_event["sort_order"])
                    if response_event["occurred_at"] == response_date and "sort_order" in response_event.keys()
                    else self._next_sort_order(conn, db_id, response_date)
                )
                event_columns = self._application_event_columns(conn)
                update_sql = ["occurred_at = ?", "sort_order = ?"]
                update_values: list[object] = [response_date, sort_order]
                if "created_at" in event_columns:
                    update_sql.append("created_at = ?")
                    update_values.append(response_date)
                conn.execute(
                    f"""UPDATE application_events
                        SET {', '.join(update_sql)}
                        WHERE id = ? AND job_id = ?""",
                    [*update_values, int(response_event["id"]), db_id],
                )
                event_id = int(response_event["id"])

            self._sync_job_tracker_fields_from_timeline(conn, db_id)
            row = conn.execute(
                """SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE id = ? AND job_id = ?""",
                (event_id, db_id),
            ).fetchone()
        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        return self._application_event_to_api_dict(row) if row is not None else None

    def update_first_response_date(self, db_id: int, response_date: str) -> dict | None:
        """Backward-compatible alias for response milestone creation/update."""
        return self.upsert_response_milestone(db_id, response_date)

    def get_application_event(self, db_id: int, event_id: int) -> dict | None:
        """Return a specific tracker timeline event for a job."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE job_id = ? AND id = ?""",
                (db_id, event_id),
            ).fetchone()
        return self._application_event_to_api_dict(row) if row is not None else None

    def _sync_job_tracker_fields_from_timeline(self, conn: sqlite3.Connection, db_id: int) -> None:
        rows = self._get_application_events(conn, db_id)

        if not rows:
            conn.execute(
                """UPDATE jobs
                   SET application_status = NULL,
                       applied_at = NULL,
                       next_step = NULL,
                       next_step_date = NULL
                   WHERE id = ?""",
                (db_id,),
            )
            return

        current_status, applied_at = self._derive_application_projection(rows)
        next_scheduled_event = self._get_next_scheduled_event(rows)
        next_step = str(next_scheduled_event["stage_label"]) if next_scheduled_event is not None else None
        next_step_date = (
            str(next_scheduled_event["scheduled_for"])
            if next_scheduled_event is not None and next_scheduled_event["scheduled_for"]
            else None
        )

        conn.execute(
            """UPDATE jobs
               SET application_status = ?, applied_at = ?, next_step = ?, next_step_date = ?
               WHERE id = ?""",
            (current_status, applied_at, next_step, next_step_date, db_id),
        )

    def update_application_event(
        self,
        db_id: int,
        event_id: int,
        created_at: str,
        note: str | None,
        canonical_phase: str | None = None,
        stage_label: str | None = None,
    ) -> dict | None:
        """Update a specific tracker event and sync derived job fields."""
        with self._connect() as conn:
            existing = conn.execute(
                """SELECT id, event_type, lifecycle_state, canonical_phase, stage_label, occurred_at, scheduled_for, sort_order
                   FROM application_events
                   WHERE job_id = ? AND id = ?""",
                (db_id, event_id),
            ).fetchone()
            if existing is None:
                return None

            next_phase = canonical_phase or str(existing["canonical_phase"])
            existing_label = str(existing["stage_label"])
            next_label = stage_label
            if next_label is None:
                next_label = (
                    _default_stage_label(next_phase)
                    if canonical_phase and existing_label == _default_stage_label(str(existing["canonical_phase"]))
                    else existing_label
                )
            is_scheduled = str(existing["lifecycle_state"]) == "scheduled"
            stored_time = created_at if not is_scheduled else ""
            scheduled_for = created_at if is_scheduled and created_at else None
            legacy_created_at = scheduled_for or stored_time
            sort_order = (
                int(existing["sort_order"])
                if (
                    (not is_scheduled and existing["occurred_at"] == created_at)
                    or (is_scheduled and (str(existing["scheduled_for"] or "") == str(created_at or "")))
                ) and "sort_order" in existing.keys()
                else self._next_sort_order(conn, db_id, stored_time)
            )
            event_columns = self._application_event_columns(conn)
            update_sql = [
                "canonical_phase = ?",
                "stage_label = ?",
                "occurred_at = ?",
                "scheduled_for = ?",
                "note = ?",
                "sort_order = ?",
            ]
            update_values: list[object] = [next_phase, next_label, stored_time, scheduled_for, note, sort_order]
            if "status" in event_columns:
                update_sql.append("status = ?")
                update_values.append(next_phase)
            if "created_at" in event_columns:
                update_sql.append("created_at = ?")
                update_values.append(legacy_created_at)
            cursor = conn.execute(
                f"""UPDATE application_events
                    SET {", ".join(update_sql)}
                    WHERE job_id = ? AND id = ?""",
                [*update_values, db_id, event_id],
            )
            if cursor.rowcount <= 0:
                return None

            self._sync_job_tracker_fields_from_timeline(conn, db_id)
            row = conn.execute(
                """SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE id = ? AND job_id = ?""",
                (event_id, db_id),
            ).fetchone()

        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        return self._application_event_to_api_dict(row) if row is not None else None

    def update_application_event_date(self, db_id: int, event_id: int, created_at: str) -> dict | None:
        """Backward-compatible wrapper for date-only timeline edits."""
        existing = self.get_application_event(db_id, event_id)
        if existing is None:
            return None
        return self.update_application_event(db_id, event_id, created_at, existing.get("note"))

    def add_application_event(
        self,
        db_id: int,
        *,
        canonical_phase: str,
        stage_label: str,
        note: str | None,
        occurred_at: str,
        created_by: str = "user",
    ) -> dict | None:
        """Create a new timeline event and sync derived job fields."""
        with self._connect() as conn:
            job = conn.execute("SELECT id FROM jobs WHERE id = ?", (db_id,)).fetchone()
            if job is None:
                return None

            event_id = self._complete_matching_scheduled_event(
                conn,
                db_id=db_id,
                canonical_phase=canonical_phase,
                stage_label=stage_label,
                note=note,
                occurred_at=occurred_at,
            )
            if event_id is None:
                event_id = self._insert_application_event(
                    conn,
                    db_id=db_id,
                    canonical_phase=canonical_phase,
                    stage_label=stage_label,
                    note=note,
                    occurred_at=occurred_at,
                    created_by=created_by,
                )
            self._sync_job_tracker_fields_from_timeline(conn, db_id)
            row = conn.execute(
                """SELECT id, job_id, event_type, lifecycle_state, canonical_phase, stage_label, note, occurred_at, scheduled_for
                   FROM application_events
                   WHERE id = ? AND job_id = ?""",
                (event_id, db_id),
            ).fetchone()

        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        return self._application_event_to_api_dict(row) if row is not None else None

    def delete_application_event(self, db_id: int, event_id: int) -> bool:
        """Delete a tracker event and sync derived job fields."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM application_events WHERE job_id = ? AND id = ?",
                (db_id, event_id),
            )
            if cursor.rowcount <= 0:
                return False

            self._sync_job_tracker_fields_from_timeline(conn, db_id)

        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        return True

    def remove_from_tracker(self, db_id: int) -> bool:
        """Delete all tracker history and clear tracker-specific fields."""
        with self._connect() as conn:
            job_exists = conn.execute(
                "SELECT 1 FROM jobs WHERE id = ?",
                (db_id,),
            ).fetchone()
            if job_exists is None:
                logger.warning("Job %d not found for tracker removal", db_id)
                return False

            conn.execute("DELETE FROM application_events WHERE job_id = ?", (db_id,))
            cursor = conn.execute(
                """UPDATE jobs
                   SET application_status = NULL,
                       applied_at = NULL,
                       notes = NULL,
                       next_step = NULL,
                       next_step_date = NULL
                   WHERE id = ?""",
                (db_id,),
            )
        if cursor.rowcount > 0:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.debug("Job %d removed from tracker", db_id)
            return True
        logger.warning("Job %d not found for tracker removal", db_id)
        return False

    def update_notes(self, db_id: int, notes: str) -> bool:
        """Update free-form tracker notes."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET notes = ? WHERE id = ?",
                (notes, db_id),
            )
        if cursor.rowcount > 0:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.debug("Job %d notes updated", db_id)
            return True
        logger.warning("Job %d not found for notes update", db_id)
        return False

    def update_next_stage(
        self,
        db_id: int,
        stage_label: str | None,
        scheduled_for: str | None,
        canonical_phase: str | None = None,
        note: str | None = None,
        mark_responded: bool = False,
        response_date: str | None = None,
    ) -> bool:
        """Upsert the next scheduled stage and sync derived tracker fields."""
        with self._connect() as conn:
            job = conn.execute(
                "SELECT id, application_status FROM jobs WHERE id = ?",
                (db_id,),
            ).fetchone()
            if job is None:
                logger.warning("Job %d not found for next-stage update", db_id)
                return False

            scheduled_events = conn.execute(
                f"""SELECT id
                    FROM application_events
                    WHERE job_id = ? AND lifecycle_state = 'scheduled' AND event_type = 'stage'
                    ORDER BY {APPLICATION_SCHEDULED_EVENT_ORDER_SQL}""",
                (db_id,),
            ).fetchall()

            normalized_label = stage_label.strip() if stage_label else None
            normalized_date = scheduled_for or None

            if not normalized_label and not normalized_date:
                if scheduled_events:
                    conn.execute(
                        "DELETE FROM application_events WHERE job_id = ? AND lifecycle_state = 'scheduled' AND event_type = 'stage'",
                        (db_id,),
                    )
                self._sync_job_tracker_fields_from_timeline(conn, db_id)
            else:
                phase = canonical_phase or _default_scheduled_phase(str(job["application_status"]))
                label = normalized_label or _default_stage_label(phase)
                stored_time = normalized_date or ""
                if scheduled_events:
                    primary_event_id = int(scheduled_events[0]["id"])
                    event_columns = self._application_event_columns(conn)
                    update_sql = [
                        "canonical_phase = ?",
                        "stage_label = ?",
                        "note = ?",
                        "lifecycle_state = 'scheduled'",
                        "occurred_at = ?",
                        "scheduled_for = ?",
                    ]
                    update_values: list[object] = [phase, label, note, stored_time, normalized_date]
                    if "status" in event_columns:
                        update_sql.append("status = ?")
                        update_values.append(phase)
                    if "created_at" in event_columns:
                        update_sql.append("created_at = ?")
                        update_values.append(normalized_date or stored_time)
                    conn.execute(
                        f"""UPDATE application_events
                            SET {", ".join(update_sql)}
                            WHERE id = ? AND job_id = ?""",
                        [*update_values, primary_event_id, db_id],
                    )
                    if len(scheduled_events) > 1:
                        conn.execute(
                            "DELETE FROM application_events WHERE job_id = ? AND lifecycle_state = 'scheduled' AND event_type = 'stage' AND id != ?",
                            (db_id, primary_event_id),
                        )
                else:
                    self._insert_application_event(
                        conn,
                        db_id=db_id,
                        canonical_phase=phase,
                        stage_label=label,
                        note=note,
                        occurred_at=stored_time,
                        scheduled_for=normalized_date,
                        lifecycle_state="scheduled",
                        created_by="user",
                    )
                if mark_responded and response_date:
                    self._ensure_response_received_event(
                        conn,
                        db_id=db_id,
                        occurred_at=response_date,
                        created_by="user",
                    )
                self._sync_job_tracker_fields_from_timeline(conn, db_id)
        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        logger.debug("Job %d next-stage updated", db_id)
        return True

    def update_job_description(self, db_id: int, description: str) -> bool:
        """Update job description. Returns True if found."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE jobs SET description = ? WHERE id = ?", (description, db_id)
            )
        if cursor.rowcount > 0:
            logger.debug("Job %d description updated", db_id)
            return True
        logger.warning("Job %d not found for description update", db_id)
        return False

    def refresh_job_from_resolved_fetch(self, db_id: int, job: RawJob) -> dict | None:
        """Refresh an existing job row from a newly fetched ATS payload."""
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM jobs WHERE id = ?", (db_id,)).fetchone()
            if existing is None:
                return None

            company_metadata = (
                Store._serialize_metadata(job.company_metadata)
                if job.company_metadata
                else existing["company_metadata"]
            )
            location_metadata = (
                Store._serialize_metadata(job.location_metadata)
                if job.location_metadata
                else existing["location_metadata"]
            )

            conn.execute(
                """UPDATE jobs
                   SET company_name = ?,
                       company_metadata = ?,
                       title = ?,
                       location = ?,
                       location_metadata = ?,
                       url = ?,
                       description = ?,
                       posted_at = ?,
                       salary = ?,
                       salary_min = ?,
                       salary_max = ?,
                       salary_currency = ?
                   WHERE id = ?""",
                (
                    job.company_name or existing["company_name"],
                    company_metadata,
                    job.title or existing["title"],
                    job.location or existing["location"],
                    location_metadata,
                    job.url or existing["url"],
                    job.description or existing["description"],
                    job.posted_at or existing["posted_at"],
                    job.salary if job.salary is not None else existing["salary"],
                    job.salary_min if job.salary_min is not None else existing["salary_min"],
                    job.salary_max if job.salary_max is not None else existing["salary_max"],
                    job.salary_currency if job.salary_currency is not None else existing["salary_currency"],
                    db_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (db_id,)).fetchone()

        if row is None:
            return None
        self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
        logger.debug("Job %d refreshed from imported ATS payload", db_id)
        return dict(row)

    def refresh_job_from_imported_fetch(self, db_id: int, job: RawJob) -> dict | None:
        """Backward-compatible wrapper for imported-row refreshes."""
        return self.refresh_job_from_resolved_fetch(db_id, job)

    def bulk_update_status(self, db_ids: list[int], status: str, reason: str | None = None) -> int:
        """Update multiple job statuses and optional reason in a single transaction."""
        if not db_ids:
            return 0
        with self._connect() as conn:
            # Chunking to avoid SQLite parameter limit (999)
            total_updated = 0
            for i in range(0, len(db_ids), 900):
                chunk = db_ids[i:i+900]
                placeholders = ",".join("?" * len(chunk))
                cursor = conn.execute(
                    f"UPDATE jobs SET status = ?, dismissal_reason = ? WHERE id IN ({placeholders})",
                    [status, reason] + chunk
                )
                total_updated += cursor.rowcount
        if total_updated:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.info("Bulk updated %d jobs status → %s", total_updated, status)
        return total_updated

    def bulk_update_status_with_reasons(self, updates: list[tuple[int, str]]) -> int:
        """Update multiple jobs each with their own dismissal reason."""
        if not updates:
            return 0
        with self._connect() as conn:
            cursor = conn.executemany(
                "UPDATE jobs SET status = 'dismissed', dismissal_reason = ? WHERE id = ?",
                [(reason, db_id) for db_id, reason in updates]
            )
            count = cursor.rowcount
        if count:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.info("Bulk updated %d dismissal reasons", count)
        return count

    # A tracked posting (application status or timeline events) or a manual import.
    _PROTECTED_SQL = (
        "(application_status IS NOT NULL OR COALESCE(source, 'pipeline') != 'pipeline' "
        "OR EXISTS (SELECT 1 FROM application_events ev WHERE ev.job_id = jobs.id))"
    )

    def get_duplicate_member_info(self, db_ids: list[int]) -> dict[int, dict]:
        """Fit score and protection (tracked or manual) for postings taking part in grouping."""
        info: dict[int, dict] = {}
        with self._connect() as conn:
            for start in range(0, len(db_ids), 900):
                chunk = db_ids[start:start + 900]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""SELECT id, fit_score, {self._PROTECTED_SQL} AS protected
                        FROM jobs WHERE id IN ({placeholders})""",
                    chunk,
                ).fetchall()
                for row in rows:
                    info[row["id"]] = {
                        "fit_score": row["fit_score"],
                        "protected": bool(row["protected"]),
                    }
        return info

    def get_protected_ids(self, db_ids: Iterable[int]) -> set[int]:
        """Ids among ``db_ids`` that are tracked postings or manual imports."""
        ids = list(db_ids)
        protected: set[int] = set()
        with self._connect() as conn:
            for start in range(0, len(ids), 900):
                chunk = ids[start:start + 900]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT id FROM jobs WHERE id IN ({placeholders}) AND {self._PROTECTED_SQL}",
                    chunk,
                ).fetchall()
                protected.update(row["id"] for row in rows)
        return protected

    def get_saved_group_members(self, companies: Iterable[tuple[str, str]]) -> list[dict]:
        """Saved postings that can take part in Duplicate Posting grouping.

        These are postings scored before (in any status) plus tracked postings and manual
        imports. Existing Duplicate Postings and postings dismissed by pre-filter without ever
        being scored are left out. Only the given companies are loaded, plus any company with
        two or more such postings, so a Run with nothing new can still collapse saved copies.
        """
        # Candidate ids come from indexed lookups (scored, tracked, manual, with events);
        # the unary + keeps SQLite from walking the duplicate_of index, which matches nearly
        # every row. Company selection happens in Python on the few thousand eligible rows.
        wanted = set(companies)
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT id, ats_platform, company_slug, title, location, description,
                           first_seen_at, fit_score, status,
                           {self._PROTECTED_SQL} AS protected
                    FROM jobs
                    WHERE id IN (
                              SELECT id FROM jobs WHERE scored_at IS NOT NULL
                              UNION SELECT id FROM jobs WHERE application_status IS NOT NULL
                              UNION SELECT id FROM jobs WHERE source != 'pipeline'
                              UNION SELECT job_id FROM application_events
                          )
                      AND +duplicate_of IS NULL
                      AND COALESCE(dismissal_reason, '') NOT IN (?, ?)""",
                (DUPLICATE_REASON, IGNORED_COMPANY_REASON),
            ).fetchall()
        eligible = [dict(row) for row in rows]
        per_company: dict[tuple[str, str], int] = {}
        for row in eligible:
            key = (row["ats_platform"], row["company_slug"])
            per_company[key] = per_company.get(key, 0) + 1
        wanted.update(key for key, count in per_company.items() if count > 1)
        return [row for row in eligible if (row["ats_platform"], row["company_slug"]) in wanted]

    def mark_duplicate_postings(self, primary_id: int, duplicate_ids: list[int]) -> int:
        """Dismiss untracked pipeline postings as Duplicate Postings of a Primary, in one transaction."""
        if not duplicate_ids:
            return 0
        total = 0
        with self._connect() as conn:
            for start in range(0, len(duplicate_ids), 900):
                chunk = duplicate_ids[start:start + 900]
                placeholders = ",".join("?" for _ in chunk)
                cursor = conn.execute(
                    f"""UPDATE jobs
                        SET status = 'dismissed',
                            dismissal_reason = ?,
                            duplicate_of = ?
                        WHERE id IN ({placeholders})
                          AND id != ?
                          AND status IN ('new', 'scored')
                          AND NOT {self._PROTECTED_SQL}""",
                    [DUPLICATE_REASON, primary_id, *chunk, primary_id],
                )
                total += cursor.rowcount
        if total:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.info("Marked %d Duplicate Postings of job %d", total, primary_id)
        return total

    def archive_stale_jobs(
        self,
        stale_days: int = 14,
        *,
        collection_provider: str | None = None,
        legacy_stale_days: int | None = None,
    ) -> int:
        """Archive stale pipeline jobs, with a separate age limit for jobs missing a collector."""
        now = datetime.utcnow()
        cutoff = (now - timedelta(days=stale_days)).isoformat()
        legacy_cutoff = (now - timedelta(days=legacy_stale_days)).isoformat() if legacy_stale_days is not None else None

        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE jobs
                   SET status = 'archived'
                   WHERE status IN ('new', 'scored')
                     AND application_status IS NULL
                     AND source = 'pipeline'
                     AND (
                         (last_seen_at < ? AND (? IS NULL OR collection_provider = ?))
                         OR (collection_provider IS NULL AND last_seen_at < ?)
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM application_events ev WHERE ev.job_id = jobs.id
                     )""",
                (cutoff, collection_provider, collection_provider, legacy_cutoff),
            )
        count = cursor.rowcount
        if count:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.info("Archived %d stale jobs", count)
        return count

    def get_archived(self, days: int = 30) -> list[ScoredJob]:
        """Get recently archived jobs."""
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()

        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM jobs
                   WHERE status = 'archived'
                     AND last_seen_at >= ?
                   ORDER BY last_seen_at DESC""",
                (cutoff,),
            ).fetchall()
        return [self._row_to_scored(r) for r in rows]

    # ── Stats ───────────────────────────────────────────────────────

    def get_stats(self) -> dict:
        """Get database statistics for the dashboard."""
        today = datetime.utcnow().date().isoformat()
        week_ago = (datetime.utcnow() - timedelta(days=7)).isoformat()
        last_run = self.get_metadata("last_pipeline_run_at")

        with self._connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            new_today = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE first_seen_at >= ? AND status NOT IN ('dismissed', 'archived')", (today,)
            ).fetchone()[0]
            total_new_today = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE first_seen_at >= ?", (today,)
            ).fetchone()[0]
            new_this_week = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE first_seen_at >= ? AND status NOT IN ('dismissed', 'archived')", (week_ago,)
            ).fetchone()[0]
            high_priority_today_rows = conn.execute(
                "SELECT fit_score, score_breakdown FROM jobs WHERE first_seen_at >= ? AND score_breakdown IS NOT NULL AND status != 'archived' AND duplicate_of IS NULL",
                (today,),
            ).fetchall()
            scored = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE scored_at IS NOT NULL"
            ).fetchone()[0]
            applied = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE application_status IS NOT NULL"
            ).fetchone()[0]
            dismissed = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'dismissed'"
            ).fetchone()[0]
            pending = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'new'"
            ).fetchone()[0]
            archived = conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE status = 'archived'"
            ).fetchone()[0]

            # Score distribution
            distribution: dict[str, int] = {}
            for label, low, high in [
                ("90-100", 90, 100),
                ("80-89", 80, 89),
                ("70-79", 70, 79),
                ("60-69", 60, 69),
                ("50-59", 50, 59),
                ("below-50", 0, 49),
            ]:
                count = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE fit_score BETWEEN ? AND ? AND duplicate_of IS NULL",
                    (low, high),
                ).fetchone()[0]
                distribution[label] = count

            # Apply priority counts using normalized persisted score data
            priority_counts = {"high": 0, "medium": 0, "low": 0, "skip": 0}
            rows = conn.execute(
                "SELECT fit_score, score_breakdown FROM jobs WHERE score_breakdown IS NOT NULL AND duplicate_of IS NULL"
            ).fetchall()
            for row in rows:
                breakdown, apply_priority, skip_reason, _ = self._parse_score_breakdown_payload(row["score_breakdown"])
                priority, _ = normalize_persisted_priority(
                    row["fit_score"],
                    breakdown,
                    apply_priority,
                    skip_reason,
                )
                if priority in priority_counts:
                    priority_counts[priority] += 1

            high_priority_today = 0
            for row in high_priority_today_rows:
                breakdown, apply_priority, skip_reason, _ = self._parse_score_breakdown_payload(row["score_breakdown"])
                priority, _ = normalize_persisted_priority(
                    row["fit_score"],
                    breakdown,
                    apply_priority,
                    skip_reason,
                )
                if priority == "high":
                    high_priority_today += 1

        return {
            "total_jobs": total,
            "new_today": new_today,
            "total_new_today": total_new_today,
            "high_priority_today": high_priority_today,
            "new_this_week": new_this_week,
            "last_pipeline_run_at": last_run,
            "scored": scored,
            "pending": pending,
            "applied": applied,
            "dismissed": dismissed,
            "archived": archived,
            "score_distribution": distribution,
            "apply_priority_counts": priority_counts,
        }

    def apply_ignored_companies(self, ignored: frozenset[str]) -> dict[str, int]:
        """Dismiss untracked pipeline postings of Ignored Companies and restore the rest.

        `ignored` holds casefolded company names or slugs. Postings that are new or scored
        are dismissed with reason "Ignored Company". Postings dismissed with that reason whose
        company is no longer listed go back to scored if they were scored, otherwise to new.
        Tracked postings and manual imports are never touched.
        """
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT id, company_name, company_slug, status, dismissal_reason,
                           scored_at IS NOT NULL AS was_scored
                    FROM jobs
                    WHERE NOT {self._PROTECTED_SQL}
                      AND (status IN ('new', 'scored') OR dismissal_reason = ?)""",
                (IGNORED_COMPANY_REASON,),
            ).fetchall()
            to_dismiss, to_scored, to_new = [], [], []
            for row in rows:
                listed = is_ignored_company(row["company_name"], row["company_slug"], ignored)
                if listed and row["status"] in ("new", "scored"):
                    to_dismiss.append(row["id"])
                elif not listed and row["status"] == "dismissed" and row["dismissal_reason"] == IGNORED_COMPANY_REASON:
                    (to_scored if row["was_scored"] else to_new).append(row["id"])
            for ids, sql, set_params in (
                (to_dismiss, "SET status = 'dismissed', dismissal_reason = ?", [IGNORED_COMPANY_REASON]),
                (to_scored, "SET status = 'scored', dismissal_reason = NULL", []),
                (to_new, "SET status = 'new', dismissal_reason = NULL", []),
            ):
                for start in range(0, len(ids), 900):
                    chunk = ids[start:start + 900]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(f"UPDATE jobs {sql} WHERE id IN ({placeholders})", [*set_params, *chunk])
        changed = len(to_dismiss) + len(to_scored) + len(to_new)
        if changed:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.info(
                "Ignored Companies: dismissed %d, restored %d", len(to_dismiss), len(to_scored) + len(to_new)
            )
        return {"dismissed": len(to_dismiss), "restored": len(to_scored) + len(to_new)}

    def get_dismissal_stats(self) -> dict:
        """Get breakdown of dismissal reasons for the audit report."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT dismissal_reason, COUNT(*) as count FROM jobs WHERE status = 'dismissed' GROUP BY dismissal_reason ORDER BY count DESC"
            ).fetchall()
            
            reasons = {row[0] or "Unknown": row[1] for row in rows}
            total = sum(reasons.values())
            
        return {"reasons": reasons, "total": total}

    def get_jobs_filtered(
        self,
        status: list[str] | None = None,
        tracked_mode: Literal["all", "only", "exclude"] = "all",
        min_score: int | None = None,
        max_score: int | None = None,
        priority: str | None = None,
        company: str | None = None,
        search: str | None = None,
        sort: str = "score",
        order: str = "desc",
        page: int = 1,
        per_page: int = 50,
        days: int | None = None,
        is_sparse: bool | None = None,
        today_only: bool | None = None,
    ) -> tuple[list[dict], int]:
        """Filtered, paginated job list for the web API.
        
        Returns (rows_as_dicts, total_count). Excludes description for performance.
        """
        columns = (
            "id, ats_platform, company_slug, company_name, job_id, title, "
            "location, company_metadata, url, posted_at, first_seen_at, last_seen_at, "
            "fit_score, score_reasoning, score_breakdown, scored_at, status, application_status, "
            "applied_at, notes, source, dismissal_reason, match_tier, "
            "(SELECT ev.stage_label FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at DESC, ev.sort_order DESC, ev.id DESC "
            " LIMIT 1) AS latest_stage_label, "
            "(SELECT ev.occurred_at FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at DESC, ev.sort_order DESC, ev.id DESC "
            " LIMIT 1) AS latest_activity_at, "
            "(SELECT ev.stage_label FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_label, "
            "(SELECT ev.scheduled_for FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_date, "
            "(SELECT ev.canonical_phase FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_canonical_phase, "
            "(SELECT ev.note FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_note, "
            "salary, salary_min, salary_max, salary_currency, is_sparse, "
            "duplicate_of, "
            "(SELECT COUNT(*) FROM jobs dup WHERE dup.duplicate_of = jobs.id) AS duplicate_count, "
            f"{JOB_IS_FRESH_SQL}"
        )
        
        where_clauses: list[str] = []
        params: list = []
        
        if status:
            placeholders = ",".join("?" * len(status))
            where_clauses.append(f"status IN ({placeholders})")
            params.extend(status)

        if tracked_mode == "only":
            where_clauses.append("application_status IS NOT NULL")
        elif tracked_mode == "exclude":
            where_clauses.append("application_status IS NULL")
        
        if min_score is not None:
            where_clauses.append("fit_score >= ?")
            params.append(min_score)
        
        if max_score is not None:
            where_clauses.append("fit_score <= ?")
            params.append(max_score)
        
        if company:
            where_clauses.append("LOWER(company_name) LIKE ?")
            params.append(f"%{company.lower()}%")
        
        if search:
            where_clauses.append("(LOWER(title) LIKE ? OR LOWER(company_name) LIKE ? OR LOWER(description) LIKE ?)")
            params.extend([f"%{search.lower()}%", f"%{search.lower()}%", f"%{search.lower()}%"])
        
        if days:
            where_clauses.append("first_seen_at >= datetime('now', ?)")
            params.append(f"-{days} days")
        
        if is_sparse is not None:
            where_clauses.append("is_sparse = ?")
            params.append(1 if is_sparse else 0)
        
        if today_only is True:
            # Calendar today: first_seen_at matches the current UTC date
            where_clauses.append("date(first_seen_at) = date('now')")
        
        where_sql = " AND ".join(where_clauses) if where_clauses else "1=1"
        
        # Sort validation
        sort_map = {
            "score": "fit_score",
            "date": "first_seen_at",
            "company": "company_name",
            "salary": "salary_min"
        }
        sort_col = sort_map.get(sort, "fit_score")
        order_sql = "ASC" if order.lower() == "asc" else "DESC"
        
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {columns} FROM jobs WHERE {where_sql} "
                f"ORDER BY {sort_col} {order_sql} NULLS LAST",
                params,
            ).fetchall()

            result = [dict(row) for row in rows]

        if priority:
            filtered: list[dict] = []
            for row in result:
                breakdown, apply_priority, skip_reason, _ = self._parse_score_breakdown_payload(row.get("score_breakdown"))
                normalized_priority, _ = normalize_persisted_priority(
                    row.get("fit_score", 0),
                    breakdown,
                    apply_priority,
                    skip_reason,
                )
                if normalized_priority == priority:
                    filtered.append(row)
            result = filtered

        total = len(result)
        offset = (page - 1) * per_page
        return result[offset:offset + per_page], total

    def get_applications_filtered(
        self,
        application_statuses: list[str] | None = None,
        search: str | None = None,
        sort: str = "next_stage_date",
        order: str = "asc",
        page: int = 1,
        per_page: int = 50,
    ) -> tuple[list[dict], int]:
        """Filtered, paginated tracker list."""
        columns = (
            "id, ats_platform, company_slug, company_name, job_id, title, "
            "location, company_metadata, url, posted_at, first_seen_at, last_seen_at, "
            "fit_score, score_reasoning, score_breakdown, scored_at, status, application_status, "
            "applied_at, notes, source, dismissal_reason, match_tier, "
            "(SELECT ev.stage_label FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at DESC, ev.sort_order DESC, ev.id DESC "
            " LIMIT 1) AS latest_stage_label, "
            "(SELECT ev.stage_label FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_label, "
            "(SELECT ev.scheduled_for FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_date, "
            "(SELECT ev.canonical_phase FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_canonical_phase, "
            "(SELECT ev.note FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.event_type = 'stage' "
            "   AND ev.lifecycle_state = 'scheduled' "
            " ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC "
            " LIMIT 1) AS next_stage_note, "
            "(SELECT ev.occurred_at FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at DESC, ev.sort_order DESC, ev.id DESC "
            " LIMIT 1) AS latest_activity_at, "
            "(SELECT ev.occurred_at FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.canonical_phase = 'screening' "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at ASC "
            " LIMIT 1) AS first_screen_at, "
            "(SELECT ev.occurred_at FROM application_events ev "
            " WHERE ev.job_id = jobs.id "
            "   AND ev.canonical_phase = 'interviewing' "
            "   AND ev.lifecycle_state = 'completed' "
            " ORDER BY ev.occurred_at ASC "
            " LIMIT 1) AS first_interview_at, "
            "salary, salary_min, salary_max, salary_currency, is_sparse, "
            f"{JOB_IS_FRESH_SQL}"
        )

        where_clauses = ["application_status IS NOT NULL"]
        params: list[object] = []

        if application_statuses:
            placeholders = ",".join("?" * len(application_statuses))
            where_clauses.append(f"application_status IN ({placeholders})")
            params.extend(application_statuses)

        if search:
            where_clauses.append(
                "(LOWER(title) LIKE ? OR LOWER(company_name) LIKE ? OR LOWER(COALESCE(notes, '')) LIKE ?)"
            )
            search_value = f"%{search.lower()}%"
            params.extend([search_value, search_value, search_value])

        sort_map = {
            "applied_date": "applied_at",
            "company": "company_name",
            "status": """CASE application_status
                    WHEN 'accepted' THEN 60
                    WHEN 'offer' THEN 50
                    WHEN 'interviewing' THEN 40
                    WHEN 'screening' THEN 30
                    WHEN 'applied' THEN 20
                    WHEN 'rejected_by_user' THEN 10
                    WHEN 'rejected_by_company' THEN 5
                    WHEN 'ghosted' THEN 0
                    ELSE -1
                END""",
            "next_stage_date": "next_stage_date",
            "next_step_date": "next_stage_date",
        }
        sort_col = sort_map.get(sort, "next_stage_date")
        order_sql = "DESC" if order.lower() == "desc" else "ASC"
        
        # When sorting by status (stage), we want a hardcoded secondary sort by date
        secondary_sort = "applied_at DESC NULLS LAST" if sort == "status" else f"{sort_col} {order_sql} NULLS LAST" # default fallback
        
        where_sql = " AND ".join(where_clauses)

        with self._connect() as conn:
            # For status sort, we ignore the 'order' param for the weighted column and always use DESC (highest weight first)
            # but we allow 'order' to influence other columns if needed.
            final_sort_col = sort_col
            final_order = order_sql
            if sort == "status":
                final_order = "DESC"
                secondary_sort = "applied_at DESC NULLS LAST"

            rows = conn.execute(
                f"""SELECT {columns}
                    FROM jobs
                    WHERE {where_sql}
                    ORDER BY {final_sort_col} {final_order} NULLS LAST, {secondary_sort}""",
                params,
            ).fetchall()
            result = [dict(row) for row in rows]

        total = len(result)
        offset = (page - 1) * per_page
        return result[offset:offset + per_page], total

    def get_application_timeline(self, db_id: int) -> list[dict]:
        """Return tracker timeline events for a job."""
        with self._connect() as conn:
            rows = self._get_application_events(conn, db_id)
        return [self._application_event_to_api_dict(row) for row in rows]

    def get_application_stats(self) -> dict:
        """Aggregate tracker stats for the applications page."""
        with self._connect() as conn:
            app_rows = conn.execute(
                """SELECT id, company_name, fit_score, source, application_status, applied_at
                   FROM jobs
                   WHERE application_status IS NOT NULL"""
            ).fetchall()
            event_rows = conn.execute(
                f"""SELECT
                        job_id,
                        event_type,
                        lifecycle_state,
                        canonical_phase,
                        stage_label,
                        occurred_at,
                        scheduled_for
                   FROM application_events
                   ORDER BY {APPLICATION_EVENT_ORDER_SQL}"""
            ).fetchall()

        status_counts = {
            "applied": 0,
            "screening": 0,
            "interviewing": 0,
            "offer": 0,
            "accepted": 0,
            "rejected_by_company": 0,
            "rejected_by_user": 0,
            "ghosted": 0,
        }
        source_breakdown = {"pipeline": 0, "manual": 0}
        top_companies: dict[str, dict[str, object]] = {}
        active_count = 0
        offers_count = 0

        events_by_job: dict[int, list[sqlite3.Row]] = {}
        for event in event_rows:
            events_by_job.setdefault(event["job_id"], []).append(event)

        response_deltas: list[float] = []
        screen_deltas: list[float] = []
        interview_wait_deltas: list[float] = []
        process_durations: list[float] = []
        responded_jobs = 0
        screened_jobs = 0
        interviewed_jobs = 0
        offers_count = 0
        pending_replies_count = 0
        now = datetime.utcnow()
        weekly_velocity: dict[str, int] = {}
        outcome_breakdown = {
            "offer": 0,
            "accepted": 0,
            "rejected_by_company": 0,
            "rejected_by_user": 0,
            "ghosted": 0,
        }
        funnel = {
            "applied": 0,
            "screening": 0,
            "interviewing": 0,
            "offer": 0,
            "accepted": 0,
        }
        terminal_phases = {"rejected_by_company", "rejected_by_user", "ghosted", "accepted"}

        for row in app_rows:
            app_status = row["application_status"]
            if app_status in status_counts:
                status_counts[app_status] += 1
            if app_status in {"applied", "screening", "interviewing"}:
                active_count += 1
            if app_status in {"offer", "accepted"}:
                offers_count += 1
            if app_status == "applied":
                pending_replies_count += 1
            if app_status in outcome_breakdown:
                outcome_breakdown[app_status] += 1

            source = row["source"] or "pipeline"
            source_breakdown[source] = source_breakdown.get(source, 0) + 1

            company_name = row["company_name"] or "Unknown"
            company_stats = top_companies.setdefault(
                company_name,
                {"company_name": company_name, "applications": 0, "furthest_stage": "applied", "avg_score_sum": 0, "avg_score_count": 0},
            )
            company_stats["applications"] = int(company_stats["applications"]) + 1
            if row["fit_score"] is not None:
                company_stats["avg_score_sum"] = int(company_stats["avg_score_sum"]) + int(row["fit_score"])
                company_stats["avg_score_count"] = int(company_stats["avg_score_count"]) + 1

            stage_order = {
                "applied": 1,
                "screening": 2,
                "interviewing": 3,
                "offer": 4,
                "accepted": 5,
                "rejected_by_company": 3,
                "rejected_by_user": 3,
                "ghosted": 2,
            }
            current_best = str(company_stats["furthest_stage"])
            if stage_order.get(app_status, 0) > stage_order.get(current_best, 0):
                company_stats["furthest_stage"] = app_status

            events = events_by_job.get(row["id"], [])
            first_applied_time: datetime | None = None
            explicit_response_time: datetime | None = None
            first_response_time: datetime | None = None
            first_screen_time: datetime | None = None
            first_interview_time: datetime | None = None
            latest_completed_time: datetime | None = None
            final_outcome_time: datetime | None = None
            seen_statuses: set[str] = set()

            for event in events:
                if str(event["lifecycle_state"]) == "scheduled":
                    continue

                event_type = str(event["event_type"])
                canonical_phase = str(event["canonical_phase"])
                try:
                    event_time = datetime.fromisoformat(str(event["occurred_at"]))
                except ValueError:
                    continue

                if latest_completed_time is None or event_time > latest_completed_time:
                    latest_completed_time = event_time

                if event_type == "response_received":
                    if explicit_response_time is None:
                        explicit_response_time = event_time
                    continue

                seen_statuses.add(canonical_phase)

                if canonical_phase == "applied" and first_applied_time is None:
                    first_applied_time = event_time
                elif canonical_phase != "applied" and first_response_time is None:
                    first_response_time = event_time

                if canonical_phase == "screening" and first_screen_time is None:
                    first_screen_time = event_time
                if canonical_phase == "interviewing" and first_interview_time is None:
                    first_interview_time = event_time
                if canonical_phase in terminal_phases and final_outcome_time is None:
                    final_outcome_time = event_time

            if first_applied_time is None and row["applied_at"]:
                try:
                    first_applied_time = datetime.fromisoformat(str(row["applied_at"]))
                except ValueError:
                    first_applied_time = None

            if first_applied_time is not None:
                week_bucket = f"{first_applied_time.isocalendar().year}-W{first_applied_time.isocalendar().week:02d}"
                weekly_velocity[week_bucket] = weekly_velocity.get(week_bucket, 0) + 1

            # Legacy response rate (any response)
            response_anchor = explicit_response_time or first_response_time
            if first_applied_time is not None and response_anchor is not None:
                responded_jobs += 1
                response_deltas.append((response_anchor - first_applied_time).total_seconds() / 86400)

            # Screen rate: reached screening or beyond (positive progress)
            reached_screen = bool(
                seen_statuses & {"screening", "interviewing", "offer", "accepted"}
            )
            if reached_screen:
                screened_jobs += 1
                positive_anchor = explicit_response_time or first_screen_time or first_response_time
                if first_applied_time is not None and positive_anchor is not None:
                    screen_deltas.append((positive_anchor - first_applied_time).total_seconds() / 86400)

            # Interview conversion
            reached_interview = bool(
                seen_statuses & {"interviewing", "offer", "accepted"}
            )
            if reached_interview:
                interviewed_jobs += 1

            # Funnel reflects historical progression through completed stages,
            # not the application's current terminal status.
            funnel["applied"] += 1
            if reached_screen:
                funnel["screening"] += 1
            if reached_interview:
                funnel["interviewing"] += 1
            if seen_statuses & {"offer", "accepted"}:
                funnel["offer"] += 1
            if "accepted" in seen_statuses:
                funnel["accepted"] += 1

            # Decision duration (applied → definitive outcome EXCEPT ghosting)
            if first_applied_time is not None and final_outcome_time is not None and app_status != "ghosted":
                process_durations.append((final_outcome_time - first_applied_time).total_seconds() / 86400)

            if first_screen_time is not None and first_interview_time is not None:
                interview_wait_deltas.append((first_interview_time - first_screen_time).total_seconds() / 86400)

        total = len(app_rows)
        response_rate = round((responded_jobs / total) * 100, 1) if total else 0.0
        avg_time = round(sum(response_deltas) / len(response_deltas), 1) if response_deltas else None
        screen_rate = round((screened_jobs / total) * 100, 1) if total else 0.0
        avg_days_to_screen = round(sum(screen_deltas) / len(screen_deltas), 1) if screen_deltas else None
        avg_days_from_screen_to_interview = round(sum(interview_wait_deltas) / len(interview_wait_deltas), 1) if interview_wait_deltas else None
        interview_conversion = round((interviewed_jobs / screened_jobs) * 100, 1) if screened_jobs else 0.0
        offer_conversion = round((offers_count / interviewed_jobs) * 100, 1) if interviewed_jobs else 0.0
        avg_process_days = round(sum(process_durations) / len(process_durations), 1) if process_durations else None

        # Calculate avg_days_to_reject specifically (only for top-of-funnel rejections)
        reject_durations = []
        for row in app_rows:
            row_id = row["id"]
            row_events = events_by_job.get(row_id, [])
            if not row_events:
                continue

            phases = {e["canonical_phase"] for e in row_events if e["lifecycle_state"] == "completed"}
            # Only count if it was rejected but NEVER reached screening or beyond
            if "rejected_by_company" in phases and not (phases & {"screening", "interviewing", "offer", "accepted"}):
                first_applied = next((datetime.fromisoformat(params["occurred_at"]) for params in row_events if params["canonical_phase"] == "applied" and params["lifecycle_state"] == "completed"), None)
                final_reject = next((datetime.fromisoformat(params["occurred_at"]) for params in reversed(row_events) if params["canonical_phase"] == "rejected_by_company" and params["lifecycle_state"] == "completed"), None)
                if first_applied and final_reject:
                    reject_durations.append((final_reject - first_applied).total_seconds() / 86400)

        avg_days_to_reject = round(sum(reject_durations) / len(reject_durations), 1) if reject_durations else None

        # Calculate stalled applications in a second pass using the FINAL calculated benchmarks
        needs_attention_count = 0
        for row in app_rows:
            app_status = row["application_status"]
            row_events = events_by_job.get(row["id"], [])
            has_scheduled = any(str(e["lifecycle_state"]) == "scheduled" for e in row_events)
            completed_events = [e for e in row_events if e["lifecycle_state"] == "completed"]
            completed_events.sort(key=lambda x: str(x["occurred_at"]))

            latest_activity_at = None
            if completed_events:
                try:
                    latest_activity_at = datetime.fromisoformat(str(completed_events[-1]["occurred_at"]))
                except ValueError:
                    latest_activity_at = None

            if latest_activity_at is None and row["applied_at"]:
                try:
                    latest_activity_at = datetime.fromisoformat(str(row["applied_at"]))
                except ValueError:
                    latest_activity_at = None

            if _is_stalled_application(
                app_status,
                latest_activity_at,
                has_scheduled,
                today=now,
            ):
                needs_attention_count += 1

        top_company_rows: list[dict[str, object]] = []
        for data in top_companies.values():
            avg_score = None
            if int(data["avg_score_count"]) > 0:
                avg_score = round(int(data["avg_score_sum"]) / int(data["avg_score_count"]), 1)
            top_company_rows.append(
                {
                    "company_name": data["company_name"],
                    "applications": data["applications"],
                    "furthest_stage": data["furthest_stage"],
                    "avg_score": avg_score,
                }
            )
        top_company_rows.sort(key=lambda item: (-int(item["applications"]), str(item["company_name"])))

        return {
            "total": total,
            "active_count": active_count,
            "offers_count": offers_count,
            "pending_replies_count": pending_replies_count,
            "response_rate": response_rate,
            "avg_time_to_response_days": avg_time,
            "screen_rate": screen_rate,
            "avg_days_to_screen": avg_days_to_screen,
            "avg_days_from_screen_to_interview": avg_days_from_screen_to_interview,
            "avg_days_to_reject": avg_days_to_reject,
            "needs_attention_count": needs_attention_count,
            "interview_conversion": interview_conversion,
            "offer_conversion": offer_conversion,
            "avg_process_days": avg_process_days,
            "status_counts": status_counts,
            "weekly_velocity": [
                {"week": week, "applications": weekly_velocity[week]}
                for week in sorted(weekly_velocity.keys())
            ],
            "funnel": funnel,
            "outcome_breakdown": outcome_breakdown,
            "source_breakdown": source_breakdown,
            "top_companies": top_company_rows[:10],
        }

    def get_job_by_identity(
        self,
        ats_platform: str,
        company_slug: str,
        external_job_id: str,
    ) -> dict | None:
        """Look up an existing job by its source identity."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM jobs
                   WHERE ats_platform = ? AND company_slug = ? AND job_id = ?""",
                (ats_platform, company_slug, external_job_id),
            ).fetchone()
        return dict(row) if row is not None else None

    def is_known_job(self, ats_platform: str, job_id: str, company_slug: str | None = None) -> bool:
        """Whether a pipeline run seeing this posting again would only refresh it.

        Archived jobs without an application don't count: upsert_jobs revives them when seen again.
        With no company_slug, the posting matches under any company.
        """
        where = "ats_platform = ? AND job_id = ?"
        params: tuple[str, ...] = (ats_platform, job_id)
        if company_slug is not None:
            where += " AND company_slug = ?"
            params += (company_slug,)
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT 1 FROM jobs
                    WHERE {where}
                      AND NOT (status = 'archived' AND application_status IS NULL)
                    LIMIT 1""",
                params,
            ).fetchone()
        return row is not None

    def import_job(
        self,
        *,
        ats_platform: str,
        company_slug: str,
        external_job_id: str | None,
        company_name: str,
        title: str,
        location: str | None,
        url: str,
        description: str | None,
        applied_at: str | None = None,
        notes: str | None = None,
        company_metadata: dict[str, object] | None = None,
        location_metadata: dict[str, object] | None = None,
        salary: str | None = None,
        salary_min: int | None = None,
        salary_max: int | None = None,
        salary_currency: str | None = None,
        source: str = "manual",
        initial_event_note: str | None = None,
        track_as_application: bool = True,
    ) -> tuple[dict, bool]:
        """Create a manual job import or return an existing duplicate."""
        normalized_job_id = external_job_id or uuid.uuid4().hex
        now = datetime.utcnow().isoformat()
        normalized_applied_at = (applied_at or now) if track_as_application else None
        serialized_company_metadata = (
            Store._serialize_metadata(company_metadata) if company_metadata else None
        )
        serialized_location_metadata = (
            Store._serialize_metadata(location_metadata) if location_metadata else None
        )
        with self._connect() as conn:
            existing = conn.execute(
                """SELECT * FROM jobs
                   WHERE ats_platform = ? AND company_slug = ? AND job_id = ?""",
                (ats_platform, company_slug, normalized_job_id),
            ).fetchone()
            if existing is not None:
                return dict(existing), True

            cursor = conn.execute(
                """INSERT INTO jobs (
                       ats_platform, company_slug, job_id, company_name, company_metadata,
                       title, location, location_metadata, url, description, posted_at,
                       first_seen_at, last_seen_at, status, application_status, applied_at,
                       notes, source, salary, salary_min, salary_max, salary_currency
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ats_platform,
                    company_slug,
                    normalized_job_id,
                    company_name,
                    serialized_company_metadata,
                    title,
                    location,
                    serialized_location_metadata,
                    url,
                    description,
                    None,
                    now,
                    now,
                    "new",
                    None,
                    None,
                    notes,
                    source,
                    salary,
                    salary_min,
                    salary_max,
                    salary_currency,
                ),
            )
            new_id = int(cursor.lastrowid)
            if track_as_application:
                self._insert_application_event(
                    conn,
                    db_id=new_id,
                    canonical_phase="applied",
                    stage_label="Applied",
                    note=initial_event_note,
                    occurred_at=normalized_applied_at,
                    created_by="import",
                )
                self._sync_job_tracker_fields_from_timeline(conn, new_id)
            created = conn.execute("SELECT * FROM jobs WHERE id = ?", (new_id,)).fetchone()

        self.set_metadata("last_job_status_change_at", now)
        return dict(created), False

    def get_job_detail(self, db_id: int) -> dict | None:
        """Get a single job by ID, including description."""
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT jobs.*,
                          (SELECT ev.stage_label FROM application_events ev
                           WHERE ev.job_id = jobs.id
                             AND ev.event_type = 'stage'
                             AND ev.lifecycle_state = 'scheduled'
                           ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC
                           LIMIT 1) AS next_stage_label,
                          (SELECT ev.scheduled_for FROM application_events ev
                           WHERE ev.job_id = jobs.id
                             AND ev.event_type = 'stage'
                             AND ev.lifecycle_state = 'scheduled'
                           ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC
                           LIMIT 1) AS next_stage_date,
                          (SELECT ev.canonical_phase FROM application_events ev
                           WHERE ev.job_id = jobs.id
                             AND ev.event_type = 'stage'
                             AND ev.lifecycle_state = 'scheduled'
                           ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC
                           LIMIT 1) AS next_stage_canonical_phase,
                          (SELECT ev.note FROM application_events ev
                           WHERE ev.job_id = jobs.id
                             AND ev.event_type = 'stage'
                             AND ev.lifecycle_state = 'scheduled'
                           ORDER BY ev.scheduled_for ASC, ev.sort_order ASC, ev.id ASC
                           LIMIT 1) AS next_stage_note,
                          (SELECT COUNT(*) FROM jobs dup WHERE dup.duplicate_of = jobs.id)
                              AS duplicate_count,
                          {JOB_IS_FRESH_SQL}
                   FROM jobs
                   WHERE id = ?""",
                (db_id,),
            ).fetchone()
            if row is None:
                return None
            detail = dict(row)
            copies = conn.execute(
                "SELECT id, title, location, url FROM jobs WHERE duplicate_of = ?",
                (db_id,),
            ).fetchall()
        detail["duplicates"] = sorted(
            (
                {
                    "id": copy["id"],
                    "title": copy["title"],
                    "location": location_label(copy["title"], copy["location"]),
                    "url": copy["url"],
                }
                for copy in copies
            ),
            key=lambda entry: (entry["location"].casefold(), entry["id"]),
        )
        return detail

    def delete_job(self, db_id: int) -> bool:
        """Hard-delete a job row and any dependent tracker events."""
        with self._connect() as conn:
            conn.execute("UPDATE jobs SET duplicate_of = NULL WHERE duplicate_of = ?", (db_id,))
            cursor = conn.execute("DELETE FROM jobs WHERE id = ?", (db_id,))
        if cursor.rowcount > 0:
            self.set_metadata("last_job_status_change_at", datetime.utcnow().isoformat())
            logger.debug("Job %d deleted", db_id)
            return True
        logger.warning("Job %d not found for deletion", db_id)
        return False

    def get_trends(self, days: int = 30) -> dict:
        """Get trend data for charts: daily counts, skills, company stats, score trends."""
        with self._connect() as conn:
            # Daily discovery + funnel entry + scored count
            daily_rows = conn.execute("""
                WITH new_counts AS (
                    SELECT
                        date(first_seen_at) as day,
                        COUNT(*) as new_jobs
                    FROM jobs
                    WHERE date(first_seen_at) >= date('now', ?)
                    GROUP BY date(first_seen_at)
                ),
                funnel_counts AS (
                    SELECT
                        date(first_seen_at) as day,
                        COUNT(*) as in_funnel
                    FROM jobs
                    WHERE date(first_seen_at) >= date('now', ?)
                      AND (
                          match_tier IS NOT NULL
                          OR scored_at IS NOT NULL
                          OR status = 'scored'
                          OR application_status IS NOT NULL
                      )
                    GROUP BY date(first_seen_at)
                ),
                scored_counts AS (
                    SELECT
                        date(scored_at) as day,
                        COUNT(*) as scored
                    FROM jobs
                    WHERE scored_at IS NOT NULL
                      AND duplicate_of IS NULL
                      AND date(scored_at) >= date('now', ?)
                    GROUP BY date(scored_at)
                ),
                all_days AS (
                    SELECT day FROM new_counts
                    UNION
                    SELECT day FROM funnel_counts
                    UNION
                    SELECT day FROM scored_counts
                )
                SELECT
                    all_days.day as day,
                    COALESCE(new_counts.new_jobs, 0) as new_jobs,
                    COALESCE(funnel_counts.in_funnel, 0) as in_funnel,
                    COALESCE(scored_counts.scored, 0) as scored
                FROM all_days
                LEFT JOIN new_counts ON new_counts.day = all_days.day
                LEFT JOIN funnel_counts ON funnel_counts.day = all_days.day
                LEFT JOIN scored_counts ON scored_counts.day = all_days.day
                ORDER BY all_days.day ASC
            """, (f"-{days} days", f"-{days} days", f"-{days} days")).fetchall()

            # Skill frequency from key_matches in score_breakdown
            breakdown_rows = conn.execute(
                "SELECT score_breakdown FROM jobs WHERE score_breakdown IS NOT NULL AND fit_score IS NOT NULL AND duplicate_of IS NULL"
            ).fetchall()

            funnel_rows = conn.execute("""
                SELECT
                    status,
                    application_status,
                    fit_score,
                    score_breakdown,
                    match_tier,
                    duplicate_of
                FROM jobs
                WHERE date(first_seen_at) >= date('now', ?)
            """, (f"-{days} days",)).fetchall()

            # Company stats
            company_rows = conn.execute("""
                SELECT
                    company_name,
                    COUNT(*) as job_count,
                    AVG(CASE WHEN fit_score IS NOT NULL THEN fit_score END) as avg_score,
                    MAX(date(COALESCE(last_seen_at, first_seen_at))) as last_seen
                FROM jobs
                WHERE (status IN ('new', 'scored') OR application_status IS NOT NULL)
                  AND date(COALESCE(last_seen_at, first_seen_at)) >= date('now', ?)
                GROUP BY company_name
                ORDER BY job_count DESC
                LIMIT 30
            """, (f"-{days} days",)).fetchall()

            # Score trend over time
            score_trend_rows = conn.execute("""
                SELECT date(scored_at) as day, AVG(fit_score) as avg_score
                FROM jobs
                WHERE scored_at IS NOT NULL AND fit_score IS NOT NULL
                  AND duplicate_of IS NULL
                  AND date(scored_at) >= date('now', ?)
                GROUP BY date(scored_at)
                ORDER BY day ASC
            """, (f"-{days} days",)).fetchall()

        # Process skills
        from collections import Counter
        skill_counter = Counter()
        for row in breakdown_rows:
            try:
                data = json.loads(row[0])
                for skill in data.get("key_matches", []):
                    skill_counter[skill.strip()] += 1
            except (json.JSONDecodeError, Exception):
                pass

        funnel_counts = {
            "collected": len(funnel_rows),
            "passed_prefilter": 0,
            "high_priority": 0,
            "applied": 0,
        }
        for row in funnel_rows:
            if row["match_tier"]:
                funnel_counts["passed_prefilter"] += 1
            if row["application_status"] is not None:
                funnel_counts["applied"] += 1
            if row["score_breakdown"] and row["duplicate_of"] is None:
                breakdown, apply_priority, skip_reason, _ = self._parse_score_breakdown_payload(row["score_breakdown"])
                normalized_priority, _ = normalize_persisted_priority(
                    row["fit_score"],
                    breakdown,
                    apply_priority,
                    skip_reason,
                )
                if normalized_priority == "high":
                    funnel_counts["high_priority"] += 1

        return {
            "daily_counts": [
                {
                    "date": r["day"],
                    "new_jobs": r["new_jobs"],
                    "in_funnel": r["in_funnel"],
                    "scored": r["scored"],
                }
                for r in daily_rows
            ],
            "pipeline_funnel": funnel_counts,
            "top_skills": [
                {"skill": s, "count": c} for s, c in skill_counter.most_common(20)
            ],
            "company_stats": [
                {
                    "company_name": r["company_name"] or "Unknown",
                    "job_count": r["job_count"],
                    "avg_score": round(r["avg_score"], 1) if r["avg_score"] else None,
                    "last_seen": r["last_seen"],
                }
                for r in company_rows
            ],
            "score_trend": [
                {"date": r["day"], "avg_score": round(r["avg_score"], 1)}
                for r in score_trend_rows
            ],
        }

    def get_market_intelligence(self, days: int = 30) -> dict:
        """Aggregate skip reasons, country distribution, and missing skills from scored jobs."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT score_breakdown, location, salary, salary_min, salary_max, salary_currency FROM jobs
                   WHERE scored_at IS NOT NULL
                     AND duplicate_of IS NULL
                     AND date(scored_at) >= date('now', ?)""",
                (f"-{days} days",)
            ).fetchall()

        from collections import Counter
        skip_counter: Counter = Counter()
        missing_counter: Counter = Counter()
        country_counter: Counter = Counter()
        priority_counter: Counter = Counter()
        salary_counter: Counter = Counter()
        total = 0

        for row in rows:
            total += 1
            country = Store._parse_country(row["location"] or "")
            if country:
                country_counter[country] += 1

            representative_salary = _representative_annual_salary(
                row["salary"],
                row["salary_min"],
                row["salary_max"],
            )
            _, _, parsed_currency = parse_salary_string(row["salary"])
            normalized_currency = row["salary_currency"] or parsed_currency or "Unknown"
            if representative_salary is None or representative_salary <= 0:
                bucket = "Undisclosed"
                bucket_currency = None
            elif representative_salary < 60000:
                bucket = "< 60k"
                bucket_currency = normalized_currency
            elif representative_salary >= 200000:
                bucket = "200k+"
                bucket_currency = normalized_currency
            else:
                # 10k buckets from 60k to 200k
                base = (representative_salary // 10000) * 10
                bucket = f"{base}k-{base+10}k"
                bucket_currency = normalized_currency
            
            salary_counter[(bucket_currency, bucket)] += 1

            bd = row["score_breakdown"]
            if not bd:
                skip_counter["none"] += 1
                continue
            try:
                breakdown, apply_priority, skip_reason, data = self._parse_score_breakdown_payload(bd)
                normalized_priority, normalized_skip_reason = normalize_persisted_priority(
                    row["fit_score"] if "fit_score" in row.keys() else 0,
                    breakdown,
                    apply_priority,
                    skip_reason,
                )
                skip_counter[normalized_skip_reason] += 1
                priority_counter[normalized_priority] += 1
                for skill in data.get("missing_skills", []):
                    if skill and isinstance(skill, str):
                        missing_counter[skill.strip()] += 1
            except (json.JSONDecodeError, Exception):
                skip_counter["none"] += 1

        return {
            "skip_reason_distribution": dict(skip_counter),
            "country_distribution": [
                {"country": c, "count": n}
                for c, n in country_counter.most_common(10)
            ],
            "missing_skills": [
                {"skill": s, "count": n}
                for s, n in missing_counter.most_common(10)
            ],
            "total_scored": total,
            "apply_priority_counts": dict(priority_counter),
            "salary_distribution": [
                {"currency": currency, "range": salary_range, "count": count}
                for (currency, salary_range), count in sorted(
                    salary_counter.items(),
                    key=lambda item: _salary_bucket_sort_key(item[0][0], item[0][1]),
                )
            ],
        }

    # ── Rescore support ─────────────────────────────────────────────

    # Postings a bulk rescore must never select, in any scope.
    _RESCORE_EXCLUSIONS_SQL = (
        "duplicate_of IS NULL",
        f"COALESCE(dismissal_reason, '') != '{IGNORED_COMPANY_REASON}'",
    )

    def get_jobs_for_rescore(
        self,
        scope: Literal["all", "failed_recent", "unscored_new", "recent_scored"] = "all",
        days: int = 7,
    ) -> list[CandidateJob]:
        """Get jobs eligible for bulk rescore.

        `all` preserves the legacy behavior. Narrower scopes are intended for
        safer UI actions that avoid spending credits on a large historical set.
        """
        cutoff = (datetime.utcnow() - timedelta(days=days)).isoformat()
        where_sql = "scored_at IS NOT NULL OR status = 'new'"
        params: list[object] = []

        if scope == "failed_recent":
            where_sql = """
                id IN (
                    SELECT attempt.job_id FROM job_scoring_attempts AS attempt
                    WHERE attempt.error IS NOT NULL AND attempt.attempted_at >= ?
                      AND attempt.id = (SELECT MAX(id) FROM job_scoring_attempts WHERE job_id = attempt.job_id)
                ) OR (
                    fit_score = 0
                    AND first_seen_at >= ?
                    AND (score_reasoning LIKE 'API_ERROR:%'
                         OR score_reasoning LIKE 'ERROR:%'
                         OR score_reasoning LIKE 'PARSE_ERROR%'
                         OR score_reasoning LIKE 'Temporary scoring failure:%')
                    AND NOT EXISTS (SELECT 1 FROM job_scoring_attempts WHERE job_id = jobs.id)
                )
            """
            params.extend([cutoff, cutoff])
        elif scope == "unscored_new":
            where_sql = "status = 'new' AND scored_at IS NULL"
        elif scope == "recent_scored":
            where_sql = "scored_at IS NOT NULL AND scored_at >= ?"
            params.append(cutoff)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM jobs
                WHERE ({where_sql})
                  AND {" AND ".join(self._RESCORE_EXCLUSIONS_SQL)}
                ORDER BY
                    CASE WHEN scored_at IS NULL THEN first_seen_at ELSE scored_at END DESC
                """,
                params,
            ).fetchall()
        return [self._row_to_candidate(r) for r in rows]

    def get_rescore_preview(
        self,
        scope: Literal["all", "failed_recent", "unscored_new", "recent_scored"] = "all",
        days: int = 7,
    ) -> dict[str, object]:
        """Return a count and a few examples for a scoped rescore action."""
        candidates = self.get_jobs_for_rescore(scope=scope, days=days)
        return {
            "scope": scope,
            "days": days,
            "count": len(candidates),
            "sample_jobs": [
                {
                    "id": job.db_id,
                    "title": job.title,
                    "company_name": job.company_name,
                }
                for job in candidates[:5]
            ],
        }

    # ── Metadata (KV Store) ──────────────────────────────────────────

    def get_metadata(self, key: str, default: str | None = None) -> str | None:
        """Get a value from the metadata table."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
        return row[0] if row else default

    def set_metadata(self, key: str, value: str) -> None:
        """Set a value in the metadata table (upsert)."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                (key, value),
            )
        logger.debug("Set metadata %s = %s", key, value)

    # ── Row Converters ──────────────────────────────────────────────

    @staticmethod
    def _serialize_metadata(metadata: dict[str, object] | None) -> str:
        return json.dumps(metadata or {})

    @staticmethod
    def _parse_metadata(raw: str | None) -> dict[str, object]:
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _parse_country(location: str) -> str | None:
        """Extract country name from a raw location string."""
        if not location or not location.strip():
            return None
        loc = location.strip()
        # "Remote" alone
        if loc.lower() in ("remote", "remote only", "fully remote", "worldwide"):
            return "Remote"
        parts = [p.strip() for p in loc.split(",")]
        last = parts[-1].strip()
        # US state abbreviations → United States
        US_STATES = {
            "AL","AK","AZ","AR","CA","CO","CT","DE","FL","GA","HI","ID","IL","IN",
            "IA","KS","KY","LA","ME","MD","MA","MI","MN","MS","MO","MT","NE","NV",
            "NH","NJ","NM","NY","NC","ND","OH","OK","OR","PA","RI","SC","SD","TN",
            "TX","UT","VT","VA","WA","WV","WI","WY","DC",
        }
        if last.upper() in US_STATES:
            return "United States"
        # Abbreviation map
        ABBREV = {
            "UK": "United Kingdom",
            "UAE": "United Arab Emirates",
            "US": "United States",
            "USA": "United States",
        }
        return ABBREV.get(last.upper(), last) if last else None

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> CandidateJob:
        return CandidateJob(
            db_id=row["id"],
            ats_platform=row["ats_platform"],
            company_slug=row["company_slug"],
            company_name=row["company_name"] or "",
            job_id=row["job_id"],
            title=row["title"],
            location=row["location"] or "",
            company_metadata=Store._parse_metadata(row["company_metadata"]) if "company_metadata" in row.keys() else {},
            location_metadata=Store._parse_metadata(row["location_metadata"]) if "location_metadata" in row.keys() else {},
            url=row["url"],
            description=row["description"] or "",
            posted_at=row["posted_at"],
            first_seen_at=row["first_seen_at"],
            salary=row["salary"],
            salary_min=row["salary_min"],
            salary_max=row["salary_max"],
            salary_currency=row["salary_currency"],
        )

    @staticmethod
    def _row_to_scored(row: sqlite3.Row) -> ScoredJob:
        breakdown_raw = row["score_breakdown"]
        breakdown: dict[str, int] = {}
        key_matches: list[str] = []
        red_flags: list[str] = []
        fit_category = ""
        apply_priority = "skip"
        skip_reason = "none"
        missing_skills: list[str] = []
        normalization_audit: dict[str, object] = {}
        provenance: ScoringProvenance | None = None
        is_sparse = bool(row["is_sparse"]) if "is_sparse" in row.keys() else False

        if breakdown_raw:
            try:
                data = json.loads(breakdown_raw)
                breakdown = data.get("dimensions", {})
                key_matches = data.get("key_matches", [])
                red_flags = data.get("red_flags", [])
                fit_category = data.get("fit_category", "")
                apply_priority = data.get("apply_priority", "skip")
                skip_reason = data.get("skip_reason", "none")
                missing_skills = data.get("missing_skills", [])
                raw_audit = data.get("normalization_audit", {})
                if isinstance(raw_audit, dict):
                    normalization_audit = raw_audit
                provenance = ScoringProvenance.from_breakdown(data)
            except json.JSONDecodeError:
                pass

        apply_priority, skip_reason = normalize_persisted_priority(
            row["fit_score"] or 0,
            breakdown,
            apply_priority,
            skip_reason,
        )

        return ScoredJob(
            db_id=row["id"],
            ats_platform=row["ats_platform"],
            company_slug=row["company_slug"],
            company_name=row["company_name"] or "",
            job_id=row["job_id"],
            title=row["title"],
            location=row["location"] or "",
            company_metadata=Store._parse_metadata(row["company_metadata"]) if "company_metadata" in row.keys() else {},
            location_metadata=Store._parse_metadata(row["location_metadata"]) if "location_metadata" in row.keys() else {},
            url=row["url"],
            description=row["description"] or "",
            posted_at=row["posted_at"],
            first_seen_at=row["first_seen_at"],
            salary=row["salary"],
            salary_min=row["salary_min"],
            salary_max=row["salary_max"],
            salary_currency=row["salary_currency"],
            fit_score=row["fit_score"] or 0,
            reasoning=row["score_reasoning"] or "",
            breakdown=breakdown,
            key_matches=key_matches,
            red_flags=red_flags,
            fit_category=fit_category,
            apply_priority=apply_priority,
            skip_reason=skip_reason,
            missing_skills=missing_skills,
            normalization_audit=normalization_audit,
            provenance=provenance,
            scored_at=row["scored_at"],
            status=row["status"] or "new",
            is_sparse=is_sparse,
        )
