"""The app never exports automatic graph or model traces containing user text."""

import logging
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from uuid import uuid4

from langsmith import Client, tracing_context

import spending


@lru_cache(maxsize=1)
def _client(key):
    return Client(api_key=key, auto_batch_tracing=False, timeout_ms=2000,
                  omit_traced_runtime_info=True)


def _public_attempt(call):
    # Explicit projection also excludes future fields added to the local ledger.
    fields = ("role", "round_no", "attempt", "model", "returned_model", "outcome", "finish",
              "prompt_version", "output_limit", "words", "duration_ms", "charged")
    result = {key: call[key] for key in fields if key in call}
    usage = call.get("usage")
    if usage:
        result["usage"] = {key: usage.get(key) for key in ("input", "output", "cached", "writes", "reasoning")}
    result["reserved_only"] = not usage
    return result


def export_metrics(run_id, started, outcome):
    key = os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY")
    if os.getenv("DEBATE_TRACE_METRICS", "").lower() != "true" or not key:
        return
    # Only the typed accounting fields cross this boundary. Never pass graph state,
    # recovery identifiers, provider messages or exception strings to the exporter.
    calls = [_public_attempt(c) for c in spending.attempts(run_id)]
    if outcome == "finished" and calls and (calls[-1]["role"] != "judge" or calls[-1]["outcome"] != "ok"):
        outcome = "verdict_unavailable"
    _client(key).create_run(
        id=uuid4(), name="debate", run_type="chain", inputs={},
        project_name=os.getenv("LANGSMITH_PROJECT") or os.getenv("LANGCHAIN_PROJECT") or "debates",
        start_time=started, end_time=datetime.now(timezone.utc),
        outputs=dict(outcome=outcome, price_date=spending.PRICE_DATE, cost_unit="nanodollars", attempts=calls),
    )


def finish_metrics(run_id, started, outcome):
    try:
        export_metrics(run_id, started, outcome)
    except Exception:
        logging.warning("Metrics export failed.")


@contextmanager
def debate_session(run_id):
    started = datetime.now(timezone.utc)
    outcome = "interrupted"
    with tracing_context(enabled=False, parent=False):
        try:
            yield
            outcome = "finished"
        except spending.BudgetBlocked:
            outcome = "blocked"
            raise
        finally:
            try:
                spending.release(run_id)
                export_metrics(run_id, started, outcome)
            except Exception:
                logging.warning("Debate cleanup or metrics export failed.")
