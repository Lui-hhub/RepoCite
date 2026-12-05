from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from repocite.core.common import now

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS runs (
 run_id TEXT PRIMARY KEY, repo_id TEXT NOT NULL, repo_url TEXT NOT NULL,
 local_path TEXT NOT NULL, docs_url TEXT, allowed_files_json TEXT NOT NULL,
 base_commit TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS queries (
 query_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES runs(run_id), intent_id TEXT NOT NULL,
 intent_label TEXT NOT NULL, query_text TEXT NOT NULL, is_representative INTEGER NOT NULL DEFAULT 0,
 is_frozen INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, PRIMARY KEY(run_id, query_id)
);
CREATE TABLE IF NOT EXISTS eval_batches (
 batch_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id), phase TEXT NOT NULL,
 runner_name TEXT NOT NULL, runner_command_hash TEXT NOT NULL, total_planned INTEGER NOT NULL,
 total_completed INTEGER NOT NULL DEFAULT 0, total_failed INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, completed_at TEXT,
 config_json TEXT NOT NULL, prompt_hash TEXT NOT NULL, query_set_hash TEXT NOT NULL,
 selection_json TEXT NOT NULL, repeats INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS observations (
 call_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id),
 batch_id TEXT NOT NULL REFERENCES eval_batches(batch_id), phase TEXT NOT NULL,
 runner_name TEXT NOT NULL, query_id TEXT, query_text TEXT NOT NULL,
 repeat_index INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL,
 searched INTEGER, target_in_sources INTEGER, best_visible_rank INTEGER, matched_page_type TEXT,
 target_cited INTEGER, project_mentioned INTEGER, sources_returned_json TEXT,
 related_hits_json TEXT, raw_output_path TEXT, duration_ms INTEGER, executed_at TEXT NOT NULL,
 FOREIGN KEY(run_id, query_id) REFERENCES queries(run_id, query_id)
);
CREATE TABLE IF NOT EXISTS proposals (
 run_id TEXT NOT NULL REFERENCES runs(run_id), change_id TEXT NOT NULL, base_commit TEXT NOT NULL,
 published_commit TEXT, proposal_json_path TEXT NOT NULL, diff_path TEXT, metadata_updated INTEGER,
 source_updated TEXT, search_version_evidence TEXT, eval_batch_id TEXT, verdict TEXT,
 created_at TEXT NOT NULL, published_at TEXT, evaluated_at TEXT,
 PRIMARY KEY(run_id, change_id)
);
CREATE TABLE IF NOT EXISTS audit_events (
 event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL REFERENCES runs(run_id),
 stage TEXT NOT NULL, action TEXT NOT NULL, detail_json TEXT, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS obs_batch ON observations(batch_id);
CREATE INDEX IF NOT EXISTS batch_run ON eval_batches(run_id, phase, runner_name);
CREATE TRIGGER IF NOT EXISTS frozen_queries_update BEFORE UPDATE ON queries
 BEGIN SELECT RAISE(ABORT, 'Frozen queries are immutable'); END;
CREATE TRIGGER IF NOT EXISTS frozen_queries_delete BEFORE DELETE ON queries
 BEGIN SELECT RAISE(ABORT, 'Frozen queries are immutable'); END;
CREATE TRIGGER IF NOT EXISTS final_observation_update BEFORE UPDATE ON observations
 WHEN OLD.status = 'ok'
 BEGIN SELECT RAISE(ABORT, 'Completed observations are immutable'); END;
CREATE TRIGGER IF NOT EXISTS observation_plan_update
 BEFORE UPDATE OF call_id, run_id, batch_id, phase, runner_name, query_id, query_text, repeat_index
 ON observations
 BEGIN SELECT RAISE(ABORT, 'Observation plans are immutable'); END;
CREATE TRIGGER IF NOT EXISTS final_observation_delete BEFORE DELETE ON observations
 BEGIN SELECT RAISE(ABORT, 'Observations cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS audit_update BEFORE UPDATE ON audit_events
 BEGIN SELECT RAISE(ABORT, 'Audit events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_delete BEFORE DELETE ON audit_events
 BEGIN SELECT RAISE(ABORT, 'Audit events are append-only'); END;
PRAGMA user_version = 2;
"""


def _migrate_proposals_pk(conn: sqlite3.Connection) -> None:
    """Rebuild legacy proposals tables where change_id was globally unique instead of (run_id, change_id)."""
    cols = conn.execute("PRAGMA table_info(proposals)").fetchall()
    if not cols:
        return
    pk_map = {row[1]: row[5] for row in cols}
    if pk_map.get("run_id", 0) > 0:
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """
            CREATE TABLE proposals_v2 (
             run_id TEXT NOT NULL REFERENCES runs(run_id), change_id TEXT NOT NULL, base_commit TEXT NOT NULL,
             published_commit TEXT, proposal_json_path TEXT NOT NULL, diff_path TEXT, metadata_updated INTEGER,
             source_updated TEXT, search_version_evidence TEXT, eval_batch_id TEXT, verdict TEXT,
             created_at TEXT NOT NULL, published_at TEXT, evaluated_at TEXT,
             PRIMARY KEY(run_id, change_id)
            )
            """
        )
        conn.execute(
            """
            INSERT INTO proposals_v2 (
             run_id, change_id, base_commit, published_commit, proposal_json_path, diff_path,
             metadata_updated, source_updated, search_version_evidence, eval_batch_id, verdict,
             created_at, published_at, evaluated_at
            )
            SELECT run_id, change_id, base_commit, published_commit, proposal_json_path, diff_path,
             metadata_updated, source_updated, search_version_evidence, eval_batch_id, verdict,
             created_at, published_at, evaluated_at
            FROM proposals
            """
        )
        conn.execute("DROP TABLE proposals")
        conn.execute("ALTER TABLE proposals_v2 RENAME TO proposals")
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(path, timeout=30)
    try:
        db.row_factory = sqlite3.Row
        _migrate_proposals_pk(db)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA journal_mode = WAL")
        with db:
            yield db
    finally:
        db.close()


def initialize(path: Path) -> None:
    with connect(path) as db:
        db.executescript(SCHEMA)


def insert(db: sqlite3.Connection, table: str, values: dict[str, Any]) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    db.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))


def event(db: sqlite3.Connection, run_id: str, stage: str, action: str, detail: Any = None) -> None:
    insert(
        db,
        "audit_events",
        {
            "run_id": run_id,
            "stage": stage,
            "action": action,
            "detail_json": json.dumps(detail, ensure_ascii=False),
            "created_at": now(),
        },
    )


def state(db: sqlite3.Connection, run_id: str, status: str) -> None:
    db.execute("UPDATE runs SET status=?, updated_at=? WHERE run_id=?", (status, now(), run_id))
