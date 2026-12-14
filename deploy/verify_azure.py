"""Synthetic checks for the private Azure verification revision."""

import json
import os
from datetime import datetime, timedelta, timezone

from fastapi import Request
from langchain_core.messages import AIMessage

import agents
import api
import providers
import spending
import storage
from verdict import WEIGHTS

os.environ["OPENAI_API_KEY"] = "synthetic-verification"

app = api.app


def response(content):
    return AIMessage(content=content, response_metadata={"finish_reason": "stop"},
                     usage_metadata={"input_tokens": 240, "output_tokens": 40, "total_tokens": 280})


class Speaker:
    def invoke(self, messages):
        return response("A synthetic argument about access, cost, and reliability.")


class Judge:
    def invoke(self, messages):
        view = json.loads(messages[-1].content)
        result = dict(
            reasoning="The synthetic example compares the two sides.",
            deciding_factor="One side makes a more specific comparison.",
            citations=[{"turn": turn, "quote": view["turns"][turn]} for turn in ("A1", "B1")],
        )
        for label, side in view["positions"].items():
            result[label.lower() + "_scores"] = dict.fromkeys(WEIGHTS, 8 if side == "pro" else 7)
        return response(json.dumps(result))


class Planner:
    def invoke(self, messages):
        return response("PRO Support the motion.\nCON Oppose the motion.\nWho benefits?\nWhat are the costs?")


agents._get_debater_llm = lambda *args: Speaker()
agents._get_judge_llm = lambda: Judge()
providers.client = lambda *args: Planner()


def pass_or_raise(action, window):
    try:
        action()
    except spending.BudgetBlocked as exc:
        if window in str(exc):
            return
        raise
    raise RuntimeError(f"Expected the {window} limit to block this reservation.")


def verify_limits(offset, run):
    store = storage.cosmos()
    start = datetime(2000, 1, 3, tzinfo=timezone.utc) + timedelta(days=offset)

    def reserve(days, suffix, amount):
        stamp = start + timedelta(days=days)
        return store.reserve(lambda: stamp, f"{run}-{suffix}", "pro", 1, 1,
                             providers.SPEAKER, amount, 0)

    first = reserve(0, "first", spending.DAY_LIMIT)
    pass_or_raise(lambda: reserve(0, "daily", 1), "daily")
    reserve(1, "second", spending.DAY_LIMIT)
    pass_or_raise(lambda: reserve(2, "weekly", 1), "weekly")
    store.settle(first, "ok", spending.DAY_LIMIT - 1, {})
    reserve(2, "weekly", 1)
    reserve(7, "third", spending.DAY_LIMIT)
    reserve(8, "fourth", spending.DAY_LIMIT)
    pass_or_raise(lambda: reserve(14, "monthly", 1), "monthly")
    reserve(35, "next-month", spending.DAY_LIMIT)
    store.release(f"{run}-next-month")


async def budget_check(request: Request):
    if not os.environ["COSMOSDB_DATABASE"].endswith("-verification"):
        return api.error(403, "Verification requires an isolated database.")
    # Run once after the transcript and recovery checks. The historical dates
    # keep synthetic reservations separate from the present-day allowances.
    from starlette.concurrency import run_in_threadpool

    await run_in_threadpool(verify_limits, 0, "azure-verification")
    return {"daily": "passed", "weekly": "passed", "monthly": "passed"}


app.add_api_route("/_verify/budget", budget_check, methods=["POST"])
# Place the verification-only route ahead of the production static file mount.
app.router.routes.insert(0, app.router.routes.pop())
