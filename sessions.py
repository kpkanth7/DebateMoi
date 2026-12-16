"""One checkpointed graph step per HTTP request. No paid work runs on a status read."""

import hashlib
import hmac
import json
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone

from langsmith import tracing_context

import debate
import graph
import providers
import spending
import storage
import telemetry
from rate_limiter import Admission, RateLimiter
from results import reading

DB = "database.db"
ACTIVE = ("ready", "working", "stopping")
STEPS = ["plan", "pro_agent", "con_agent", "judge"]


class SessionError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


UNAVAILABLE = "Debate unavailable. Check the recovery code."


def digest(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise SessionError(404, UNAVAILABLE)
    return hashlib.sha256(token.encode()).digest()


@contextmanager
def opened():
    engine, db = graph.create_graph(DB)
    with closing(db), tracing_context(enabled=False, parent=False):
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS web_runs (
            thread_id TEXT PRIMARY KEY, owner BLOB NOT NULL, initial TEXT NOT NULL,
            status TEXT NOT NULL, revision INTEGER NOT NULL, started REAL NOT NULL,
            updated REAL NOT NULL, detail TEXT NOT NULL DEFAULT ''
        )""")
        yield engine, db


class SQLiteRuns:
    def __init__(self, db):
        self.db = db

    def read_run(self, key):
        saved = self.db.execute("""SELECT a.thread_id AS tid, w.* FROM debate_access a
            LEFT JOIN web_runs w ON w.thread_id=a.thread_id WHERE a.code_hash=?""",
                                (bytes.fromhex(key),)).fetchone()
        if saved is None:
            return None
        row = dict(saved)
        row["owner"] = row["owner"].hex() if row["owner"] else ""
        row["initial"] = json.loads(row["initial"] or "{}")
        return row

    def admit(self, key, row, visitor):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.read_run(key) is not None:
                return Admission.DUPLICATE
            self.db.execute("INSERT INTO debate_access VALUES (?, ?)", (bytes.fromhex(key), row["tid"]))
            self.db.execute(
                "INSERT INTO web_runs VALUES (?, ?, ?, 'ready', 0, ?, ?, '')",
                (row["tid"], bytes.fromhex(row["owner"]), json.dumps(row["initial"]),
                 row["started"], row["updated"]),
            )
            admission = RateLimiter().reserve_start(visitor, row["tid"])
            if admission is not Admission.ALLOWED:
                self.db.rollback()
            return admission

    def mutate_run(self, key, change):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.read_run(key)
            updates = change(row)
            if updates is None:
                return None
            row.update(updates)
            self.db.execute("""UPDATE web_runs SET status=:status, detail=:detail,
                revision=:revision, updated=:updated WHERE thread_id=:tid""", row)
            return row


@contextmanager
def stored():
    backend = storage.cosmos()
    if backend is None:
        with opened() as (engine, db):
            yield engine, SQLiteRuns(db)
    else:
        with tracing_context(enabled=False, parent=False):
            yield backend.engine, backend


def remaining(visitor):
    backend = storage.cosmos()
    return (backend if backend is not None else RateLimiter()).get_remaining(visitor)


def authorized(row, owner=None):
    if row is None or (owner is not None and not hmac.compare_digest(row["owner"], owner)):
        raise SessionError(404, UNAVAILABLE)
    expires_at = row.get("expires_at")
    if expires_at is not None and time.time() >= expires_at:
        raise SessionError(404, UNAVAILABLE)
    return row


def start(topic, code, owner, visitor, previous=None, *, lineup=None):
    topic = topic.strip()
    if not 1 <= len(topic) <= 200 or any(
        (ord(c) < 32 and c not in "\n\t\r") or 0xD800 <= ord(c) <= 0xDFFF for c in topic
    ):
        raise SessionError(400, "Enter a motion of 1 to 200 characters.")
    if lineup is not None and not debate.valid_lineup(lineup):
        raise SessionError(400, "Choose one to three different debaters per side. Both sides must have the same size.")
    if code == owner:
        raise SessionError(400, "Separate credentials are required.")
    key, control = digest(code).hex(), digest(owner).hex()

    def check_duplicate(row):
        prior = authorized(row, control)
        if prior["initial"]["topic"] != topic or prior["initial"].get("lineup") != lineup:
            raise SessionError(409, "Start a new debate for a different motion or lineup.")

    with stored() as (_, store):
        current = store.read_run(key)
        if current is not None:
            return check_duplicate(current)
        last = ()
        if previous:
            try:
                prior = authorized(store.read_run(digest(previous).hex()))
                if prior["initial"]:
                    last = prior["initial"]["styles"].values()
            except SessionError:
                pass
        state = graph.get_initial_state(topic, previous_styles=last, lineup=lineup, mini_record=True)
        providers.preflight(state["speaker_model"], debate.needs_plan(topic), speeches=state["max_rounds"] * 2)
        now = time.time()
        row = dict(tid=str(uuid.uuid4()), owner=control, initial=state, status="ready",
                   revision=0, started=now, updated=now, detail="")
        admission = store.admit(key, row, visitor)
        if admission is Admission.DUPLICATE:
            return check_duplicate(store.read_run(key))
        if admission is Admission.LIMIT_REACHED:
            # Another request with the same code may have taken the final slot.
            current = store.read_run(key)
            if current is not None:
                return check_duplicate(current)
            raise SessionError(429, "Daily limit reached. Try a sample or return after midnight UTC.")
        if admission is not Admission.ALLOWED:
            raise SessionError(503, "Could not reserve a debate. Please try again.")


def config(row):
    return {"configurable": {"thread_id": row["tid"]}}


def snapshot(engine, row):
    saved = engine.get_state(config(row))
    state = dict(saved.values) if saved.values else dict(row["initial"])
    if not state.get("topic"):
        raise SessionError(404, "Debate unavailable.")
    return state, saved.next


def read(code, *, export=False):
    with stored() as (engine, store):
        row = authorized(store.read_run(digest(code).hex()))
        state, pending = snapshot(engine, row)
        status = row["status"] or ("complete" if state.get("judge_scores") else "interrupted")
        detail = row["detail"] or ""
        if status in ("working", "stopping") and time.time() - row["updated"] > 300:
            status, detail = "interrupted", "The last request timed out. It will not be repeated automatically."
        if status == "complete" and row["updated"]:
            state["completed_at"] = datetime.fromtimestamp(row["updated"], timezone.utc).isoformat()
        if export:
            if status != "complete":
                raise SessionError(409, "Only completed transcripts can be exported.")
            return state
        stage = pending[0] if pending else ("plan" if status in ACTIVE else "")
        if stage == "increment_round":
            rnd = state["current_round"] + 1
            stage = "judge" if rnd > state["max_rounds"] else debate.round_leader(state, rnd) + "_agent"
        current_turn = None
        if state.get("schedule") and status in ACTIVE and stage in ("pro_agent", "con_agent"):
            rnd = state["current_round"] + int(pending[:1] == ("increment_round",))
            side = stage.split("_")[0]
            current_turn = dict(side=side, round=rnd, **debate.speaker_details(state, side, rnd))
        result = dict(**reading(state), status=status, detail=detail, revision=row["revision"],
                      started=row["started"], stage=stage, current_turn=current_turn)
        if row.get("expires_at") is not None:
            result["expires_at"] = datetime.fromtimestamp(row["expires_at"], timezone.utc).isoformat()
        return result


def cancel(code, owner):
    key, control = digest(code).hex(), digest(owner).hex()

    def stop(row):
        row = authorized(row, control)
        if row["status"] not in ACTIVE:
            return None
        return {"status": "cancelled" if row["status"] == "ready" else "stopping"}

    with stored() as (_, store):
        row = store.mutate_run(key, stop)
        if row is not None and row["status"] == "cancelled":
            spending.release(row["initial"]["run_id"])


def advance(code, owner, revision):
    key, control = digest(code).hex(), digest(owner).hex()

    def claim(row):
        row = authorized(row, control)
        if row["status"] != "ready" or row["revision"] != revision:
            return None
        return {"status": "working", "updated": time.time()}

    with stored() as (engine, store):
        row = store.mutate_run(key, claim)
        if row is None:
            return
        initial = row["initial"]
        run_id = initial["run_id"]
        status, detail = "interrupted", ""

        def stopping():
            return authorized(store.read_run(key), control)["status"] == "stopping"

        token = providers.cancel_check.set(stopping)
        expiration = storage.checkpoint_expiration.set(row.get("expires_at"))
        try:
            engine.invoke(initial if revision == 0 else None, config(row), interrupt_after=STEPS, durability="sync")
            state, pending = snapshot(engine, row)
            status = "ready" if pending and not state.get("judge_scores") else "complete"
        except (providers.InvalidTurn, spending.BudgetBlocked, storage.StorageUnavailable) as exc:
            detail = str(exc)
        except Exception:
            detail = "The debate was interrupted. Completed arguments are saved."
        finally:
            storage.checkpoint_expiration.reset(expiration)
            providers.cancel_check.reset(token)

        def finish(current):
            current = authorized(current, control)
            if current["revision"] != revision or current["status"] not in ("working", "stopping"):
                return None
            cancelled = current["status"] == "stopping" and status != "complete"
            return dict(status="cancelled" if cancelled else status, detail="" if cancelled else detail,
                        revision=revision + 1, updated=time.time())

        row = store.mutate_run(key, finish)
        if row is not None and row["status"] not in ACTIVE:
            spending.release(run_id)
            telemetry.finish_metrics(run_id, datetime.fromtimestamp(row["started"], timezone.utc),
                                     "finished" if row["status"] == "complete" else "interrupted")
