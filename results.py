"""Public reading model shared by saved debates, the interactive reader and print."""

import hashlib
import json
import re
from pathlib import Path

from debate import round_leader
from verdict import parse_verdict, score_labels

WEB = Path(__file__).with_name("web")
STAGES = ("Opening", "Rebuttal", "Closing")


def reference(state):
    if state.get("sample"):
        return "Sample"
    key = state.get("run_id")
    return hashlib.sha256(("public:" + key).encode()).hexdigest()[:10].upper() if key else ""


def reading(state):
    """Only these fields may leave the server. Never serialize a checkpoint directly."""
    turns = []
    for side, field in (("pro", "arguments_for"), ("con", "arguments_against")):
        for t in state.get(field, []):
            n = t["round"]
            turn = dict(id=f"{side}-{n}", side=side, round=n, text=t["content"],
                        reply=f"{'con' if side == 'pro' else 'pro'}-{n-1}"
                        if n > 1 and t.get("reply_to") else None)
            if t.get("speaker"):
                turn.update(speaker=t["speaker"], phase=t["phase"])
            if state.get("lead_order") or state.get("mini_record"):
                turn["sequence"] = 2 * (n-1) + 1 + int(side != round_leader(state, n))
            if t.get("target"):
                turn.update(reply=t["target"], relation=t["relation"])
            turns.append(turn)
    scores = parse_verdict(state.get("judge_scores"))
    if scores:
        scores["labels"] = score_labels(scores)
        scores["sources"] = []
        for moment in scores["key_moments"]:
            match = re.fullmatch(r"(Pro|Con), round (\d+) · “(.+)”", moment, re.S)
            link = None
            if match:
                target = f"{match[1].lower()}-{match[2]}"
                if any(t["id"] == target and match[3] in t["text"] for t in turns):
                    link = target
            scores["sources"].append(dict(text=moment, target=link, quote=match[3] if link else None))
    usage = state.get("usage") or {}
    return dict(topic=state.get("topic", "Saved debate"), questions=state.get("questions", []), turns=turns,
                scores=scores, reference=reference(state), completed=state.get("completed_at"),
                speaker=state.get("speaker_model"), judge=state.get("judge_model"),
                usage={k: usage[k] for k in ("requests", "input", "output", "charged", "uncertain") if k in usage})


def sample_state(sample_id):
    sample = json.loads((WEB / "samples.json").read_text())[sample_id]
    state = dict(topic=sample["topic"], sample=True, judge_scores=json.dumps(sample["scores"]))
    for side, field in (("pro", "arguments_for"), ("con", "arguments_against")):
        state[field] = [dict(round=t["round"], content=t["text"],
                             reply_to=f"{'Con' if side == 'pro' else 'Pro'}, round {t['round']-1}"
                             if t["reply"] else None)
                        for t in sample["turns"] if t["side"] == side]
    return state
