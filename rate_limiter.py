"""Three debate starts per visitor per UTC day, shared by workers on one SQLite file."""

import hashlib
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path

_DB_PATH = Path("debate_quota.db")
_LEGACY_DB_PATH = Path("/tmp/debatemoi_rl.db")
logger = logging.getLogger(__name__)


class Admission(Enum):
    ALLOWED = auto()
    DUPLICATE = auto()
    LIMIT_REACHED = auto()
    UNAVAILABLE = auto()


class RateLimiter:
    MAX_DEBATES_PER_DAY = 3

    def __init__(self):
        with closing(sqlite3.connect(_DB_PATH)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            first_run = not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='limits'"
            ).fetchone()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS limits (
                    identifier TEXT NOT NULL,
                    date TEXT NOT NULL,
                    count INTEGER NOT NULL,
                    PRIMARY KEY (identifier, date)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS starts (
                    request_hash TEXT PRIMARY KEY NOT NULL,
                    date TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS limits_date ON limits(date)")
            conn.execute("CREATE INDEX IF NOT EXISTS starts_date ON starts(date)")
            # Import once, under the same lock as schema creation. Leave the old file intact.
            if first_run and _LEGACY_DB_PATH.is_file():
                uri = _LEGACY_DB_PATH.as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as old:
                    counts = old.execute(
                        "SELECT identifier, date, count FROM limits WHERE date = ?", (self._today(),)
                    )
                    conn.executemany("INSERT INTO limits (identifier, date, count) VALUES (?, ?, ?)", counts)

    @staticmethod
    def _today() -> str:
        return datetime.now(timezone.utc).date().isoformat()

    def get_remaining(self, identifier: str) -> int:
        with closing(sqlite3.connect(_DB_PATH)) as conn:
            row = conn.execute(
                "SELECT count FROM limits WHERE identifier=? AND date=?",
                (identifier, self._today()),
            ).fetchone()
        return max(0, self.MAX_DEBATES_PER_DAY - (row[0] if row else 0))

    def reserve_start(self, identifier: str, request_id: str) -> Admission:
        """Only ALLOWED authorizes model calls. Commit the claim and count together."""
        if not identifier or not request_id.strip():
            raise ValueError("A visitor and debate ID are required")
        # One start per graph thread, even if the browser or visitor identity changes.
        key = hashlib.sha256(request_id.encode()).hexdigest()
        try:
            with closing(sqlite3.connect(_DB_PATH)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                today = self._today()
                conn.execute("DELETE FROM limits WHERE date < date(?, '-7 days')", (today,))
                conn.execute("DELETE FROM starts WHERE date < date(?, '-7 days')", (today,))
                if conn.execute("SELECT 1 FROM starts WHERE request_hash=?", (key,)).fetchone():
                    return Admission.DUPLICATE

                updated = conn.execute("""
                    INSERT INTO limits (identifier, date, count) VALUES (?, ?, 1)
                    ON CONFLICT(identifier, date) DO UPDATE SET count = count + 1
                    WHERE count < ?
                """, (identifier, today, self.MAX_DEBATES_PER_DAY))
                if updated.rowcount != 1:
                    return Admission.LIMIT_REACHED

                conn.execute("INSERT INTO starts (request_hash, date) VALUES (?, ?)", (key, today))
            return Admission.ALLOWED
        except sqlite3.Error:
            logger.exception("Could not reserve debate quota")
            return Admission.UNAVAILABLE
