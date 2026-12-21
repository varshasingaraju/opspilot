"""OpsPilot's own records, in SQLite (data/opspilot.db):

* incidents: one row per investigation, with its status (investigating, awaiting_approval, ...).
* actions: the audit log. Every fix OpsPilot tried, who approved it, and what happened.
  The policy engine reads it too (for example, "was this service restarted in the last 10 minutes?").

The detailed state of each investigation lives separately, in LangGraph's save points
(data/checkpoints.db).
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from opspilot.config import DATA_DIR

DB_PATH = DATA_DIR / "opspilot.db"


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _db():
    DATA_DIR.mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute(
            "CREATE TABLE IF NOT EXISTS incidents (id TEXT PRIMARY KEY, status TEXT NOT NULL, alert TEXT NOT NULL,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '')"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY AUTOINCREMENT, time TEXT NOT NULL,"
            " incident_id TEXT NOT NULL, action TEXT NOT NULL, service TEXT NOT NULL, setting_key TEXT,"
            " approved_by TEXT NOT NULL, ok INTEGER NOT NULL, detail TEXT NOT NULL)"
        )
        yield db
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------- incidents


def create_incident(incident_id: str, alert: dict) -> None:
    with _db() as db:
        db.execute(
            "INSERT INTO incidents (id, status, alert, created_at, updated_at) VALUES (?, 'investigating', ?, ?, ?)",
            (incident_id, json.dumps(alert), now_utc(), now_utc()),
        )


def update_incident(incident_id: str, status: str, summary: str | None = None) -> None:
    with _db() as db:
        if summary is None:
            db.execute("UPDATE incidents SET status = ?, updated_at = ? WHERE id = ?", (status, now_utc(), incident_id))
        else:
            db.execute(
                "UPDATE incidents SET status = ?, summary = ?, updated_at = ? WHERE id = ?",
                (status, summary, now_utc(), incident_id),
            )


def get_incident(incident_id: str) -> dict | None:
    with _db() as db:
        row = db.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
    return _incident(row) if row else None


def list_incidents(limit: int = 50) -> list[dict]:
    with _db() as db:
        rows = db.execute("SELECT * FROM incidents ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [_incident(r) for r in rows]


def _incident(row) -> dict:
    return {**dict(row), "alert": json.loads(row["alert"])}


# ------------------------------------------------------------------ actions


def record_action(incident_id: str, action: str, service: str, setting_key: str | None, approved_by: str, ok: bool, detail: str) -> None:
    with _db() as db:
        db.execute(
            "INSERT INTO actions (time, incident_id, action, service, setting_key, approved_by, ok, detail)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (now_utc(), incident_id, action, service, setting_key, approved_by, int(ok), detail),
        )


def recent_actions(minutes: int = 60) -> list[dict]:
    since = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with _db() as db:
        rows = db.execute("SELECT * FROM actions WHERE time >= ? ORDER BY time DESC", (since,)).fetchall()
    return [{**dict(r), "ok": bool(r["ok"])} for r in rows]
