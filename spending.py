"""Atomic model spending reservations shared by workers on the quota database."""

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone

import rate_limiter
import storage


# Integer billionths of a dollar preserve fractional microdollar token prices.
USD = 1_000_000_000
PRICE_DATE = "2026-12-08"
DAY_LIMIT = USD // 4
WEEK_LIMIT = USD // 2
MONTH_LIMIT = USD
MAX_ACTIVE_RUNS = 2

# Standard short-context USD per billion tokens, equivalent to nanodollars per token.
# Order: ordinary input, cache read, default cache write, output (includes reasoning).
# https://developers.openai.com/api/docs/models/gpt-6-luna
# https://developers.openai.com/api/docs/models/gpt-6.1-terra
# https://api-docs.deepseek.com/quick_start/pricing/ (conservative peak rate)
RATES = {
    "gpt-6-luna": (100, 10, 125, 500),
    "gpt-6.1-terra": (1000, 50, 1250, 5000),
    "deepseek-flash": (300, 6, 300, 1200),
}


class BudgetBlocked(RuntimeError):
    """Safe to display. Never include prompts, credentials or provider errors."""


def upper_cost(model: str, input_bound: int, output_limit: int) -> int:
    if model not in RATES:
        raise BudgetBlocked("This model has no spending policy.")
    ordinary, _, write, output = RATES[model]
    return input_bound * max(ordinary, write) + output_limit * output


def usage_cost(model: str, usage: dict) -> int:
    ordinary, cached, write, output = RATES[model]
    reads = usage["cached"]
    remaining = usage["input"] - reads
    # When cache writes aren't reported, conservatively price all misses as writes.
    writes = usage["writes"] if usage["writes"] is not None else remaining
    return (remaining - writes) * ordinary + reads * cached + writes * write + usage["output"] * output


def _now():
    return datetime.now(timezone.utc)


def _connect():
    return sqlite3.connect(rate_limiter._DB_PATH, timeout=3)


def _schema(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS model_calls (
            id TEXT PRIMARY KEY, run_id TEXT NOT NULL, started TEXT NOT NULL,
            role TEXT NOT NULL, round_no INTEGER NOT NULL, attempt INTEGER NOT NULL,
            model TEXT NOT NULL, price_date TEXT NOT NULL, reserved INTEGER NOT NULL,
            charged INTEGER NOT NULL, outcome TEXT NOT NULL, metrics TEXT,
            UNIQUE (run_id, role, round_no, attempt)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS calls_started ON model_calls(started)")
    db.execute("""
        CREATE TABLE IF NOT EXISTS active_debates (
            run_id TEXT PRIMARY KEY, expires TEXT NOT NULL, judge_hold INTEGER NOT NULL
        )
    """)


def windows(now):
    today = now.date()
    return (
        ("daily", today, DAY_LIMIT),
        ("weekly", today - timedelta(days=today.weekday()), WEEK_LIMIT),
        ("monthly", today.replace(day=1), MONTH_LIMIT),
    )


def _check(db, now, run_id, amount, judge_hold):
    db.execute("DELETE FROM active_debates WHERE expires <= ?", (now.isoformat(),))
    active, held = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(judge_hold), 0) FROM active_debates WHERE run_id != ?",
        (run_id,),
    ).fetchone()
    if active >= MAX_ACTIVE_RUNS:
        raise BudgetBlocked("All debate slots are busy. Please try again later.")
    for label, start, limit in windows(now):
        spent = db.execute(
            "SELECT COALESCE(SUM(charged), 0) FROM model_calls WHERE started >= ?",
            (start.isoformat(),),
        ).fetchone()[0]
        if spent + held + judge_hold + amount > limit:
            raise BudgetBlocked(f"The remaining {label} allowance cannot cover this request.")


def preflight(amount):
    """Avoid consuming a visitor start on an already closed budget. Reserve rechecks atomically."""
    backend = storage.cosmos()
    if backend is not None:
        return backend.preflight(_now(), amount)
    with closing(_connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        _check(db, _now(), "", amount, 0)


def reserve(run_id, role, round_no, attempt, model, amount, judge_hold=0):
    """Charge the maximum before dispatch. An uncertain call keeps that charge."""
    if model not in RATES or amount <= 0 or judge_hold < 0:
        raise BudgetBlocked("No valid price is available for this request.")
    backend = storage.cosmos()
    if backend is not None:
        return backend.reserve(_now, run_id, role, round_no, attempt, model, amount, judge_hold)
    call_id = str(uuid.uuid4())
    with closing(_connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _schema(db)
        now = _now()
        _check(db, now, run_id, amount, judge_hold)
        # Expiring this concurrency lease never refunds a pending provider call.
        db.execute(
            "INSERT OR REPLACE INTO active_debates VALUES (?, ?, ?)",
            (run_id, (now + timedelta(minutes=5)).isoformat(), judge_hold),
        )
        inserted = db.execute("""
            INSERT INTO model_calls
                (id, run_id, started, role, round_no, attempt, model, price_date, reserved, charged, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            ON CONFLICT(run_id, role, round_no, attempt) DO NOTHING
        """, (call_id, run_id, now.isoformat(), role, round_no, attempt, model, PRICE_DATE, amount, amount))
        if inserted.rowcount != 1:
            raise BudgetBlocked("This model request was already submitted.")
    return call_id


def settle(call_id, outcome, cost, metrics):
    """Unknown usage keeps the original reservation, including after timeouts."""
    backend = storage.cosmos()
    if backend is not None:
        return backend.settle(call_id, outcome, cost, json.loads(metrics))
    with closing(_connect()) as db, db:
        updated = db.execute("""
            UPDATE model_calls SET outcome=?, charged=COALESCE(?, reserved), metrics=?
            WHERE id=? AND outcome='pending'
        """, (outcome, cost, metrics, call_id))
        if updated.rowcount != 1:
            raise BudgetBlocked("Could not reconcile this request. Further calls stopped.")


def release(run_id):
    backend = storage.cosmos()
    if backend is not None:
        return backend.release(run_id)
    with closing(_connect()) as db, db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='active_debates'").fetchone():
            db.execute("DELETE FROM active_debates WHERE run_id=?", (run_id,))


def attempts(run_id):
    backend = storage.cosmos()
    if backend is not None:
        return backend.attempts(run_id)
    with closing(_connect()) as db:
        rows = db.execute("""
            SELECT role, round_no, attempt, model, outcome, charged, metrics
            FROM model_calls WHERE run_id=? ORDER BY rowid
        """, (run_id,)).fetchall()
    return [
        dict(role=role, round_no=rnd, attempt=n, model=model, outcome=status,
             charged=charge, **json.loads(metrics or "{}"))
        for role, rnd, n, model, status, charge, metrics in rows
    ]


def summary(run_id):
    calls = attempts(run_id)
    counts = {key: sum((c.get("usage") or {}).get(key) or 0 for c in calls)
              for key in ("input", "output", "cached", "reasoning")}
    return dict(**counts, requests=len(calls), charged=sum(c["charged"] for c in calls),
                uncertain=sum(c.get("usage") is None for c in calls))
