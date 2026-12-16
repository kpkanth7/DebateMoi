"""Debate nodes. Only validated turns enter the checkpoint and the judge's transcript."""

import json
from typing import NotRequired, TypedDict

from langchain_core.messages import HumanMessage, SystemMessage

import debate
import providers
import spending
from verdict import JUDGE_PROMPT, UNAVAILABLE


class DebateState(TypedDict):
    run_id: str
    speaker_model: str
    judge_model: str
    topic: str
    styles: dict
    lineup: NotRequired[dict]
    schedule: NotRequired[dict]
    lead_order: NotRequired[list]
    mini_record: NotRequired[bool]
    judge_first: str
    questions: list[str]
    positions: dict[str, str]
    current_round: int
    max_rounds: int
    arguments_for: list[dict]
    arguments_against: list[dict]
    verdict: str
    winner: str
    reasoning: str
    judge_scores: str
    total_tokens: int
    usage: dict
    # Keep legacy checkpoints readable.
    budget_exceeded: bool
    messages: list


def _get_debater_llm(model):
    return providers.client(model)


def _get_judge_llm():
    return providers.client(providers.JUDGE)


def plan_node(state: DebateState) -> dict:
    if not debate.needs_plan(state["topic"]):
        return {"questions": []}
    messages = [SystemMessage(content=debate.PLAN_PROMPT), HumanMessage(content=state["topic"])]
    plan, _ = providers.request(providers.client(providers.PLANNER), messages,
                               state["run_id"], "planner", 0, providers.PLANNER,
                               closing_slots=2 if state.get("schedule") else 0,
                               closing_model=state["speaker_model"])
    return {**(plan or {"questions": [], "positions": {}}), **accounting(state["run_id"])}


def accounting(run_id):
    usage = spending.summary(run_id)
    return dict(usage=usage, total_tokens=usage["input"] + usage["output"])


def speak(state, role):
    field = debate.FIELDS[role]
    model = state["speaker_model"]
    rnd = state["current_round"]
    custom = bool(state.get("schedule"))
    use_record = debate.uses_record(state)
    closing_slots = 0
    if custom:
        closing_slots = 2 if rnd < state["max_rounds"] else int(role == debate.round_leader(state))
    history = json.dumps(debate.speaker_context(state, role), ensure_ascii=False) if use_record else debate.shared_context(state)
    messages = [
        SystemMessage(content=debate.speaker_prompt(state, role)),
        HumanMessage(content=history),
        HumanMessage(content=debate.assignment(state, role)),
    ]
    try:
        content, tokens = providers.request(
            _get_debater_llm(model), messages, state["run_id"], role, rnd, model,
            speech_byte_limit=providers.RECORD_SPEECH_BYTES if use_record else None,
            closing_slots=closing_slots, record=use_record,
        )
        if use_record:
            content, note = content
        turn = dict(round=rnd, content=content, tokens=tokens, model=model,
                    **debate.speaker_details(state, role, rnd))
        if use_record:
            turn.update(debate.record_turn(state, role, content, note))
        elif rnd > 1:
            turn["reply_to"] = f"{debate.other_side(role).title()}, round {rnd-1}"
        return {field: state[field] + [turn], **accounting(state["run_id"])}
    except Exception:
        spending.release(state["run_id"])
        raise


def pro_agent_node(state: DebateState) -> dict:
    return speak(state, "pro")


def con_agent_node(state: DebateState) -> dict:
    return speak(state, "con")


def increment_round_node(state: DebateState) -> dict:
    return {"current_round": state["current_round"] + 1}


def judge_agent_node(state: DebateState) -> dict:
    view = debate.judge_view(state)
    messages = [SystemMessage(content=JUDGE_PROMPT), HumanMessage(content=json.dumps(view, ensure_ascii=False))]
    try:
        scores, _ = providers.request(
            _get_judge_llm(), messages, state["run_id"], "judge", state["max_rounds"],
            providers.JUDGE, view=view,
        )
        encoded = json.dumps(scores or {}, ensure_ascii=False)
        return {
            "verdict": encoded, "judge_scores": encoded,
            "winner": scores["winner"] if scores else "",
            "reasoning": scores["reasoning"] if scores else UNAVAILABLE,
            **accounting(state["run_id"]),
        }
    finally:
        spending.release(state["run_id"])


def should_continue(state: DebateState) -> str:
    return "judge" if state["current_round"] > state["max_rounds"] else debate.round_leader(state) + "_agent"


def after_pro(state: DebateState) -> str:
    return "con_agent" if debate.round_leader(state) == "pro" else "increment_round"


def after_con(state: DebateState) -> str:
    return "pro_agent" if debate.round_leader(state) == "con" else "increment_round"
