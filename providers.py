"""Provider contracts, output checks and accounting for every dispatched attempt."""

import json
from contextvars import ContextVar
import os
import re
import time
import unicodedata

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langsmith import tracing_context

import spending
from debate import parse_plan
from verdict import assess, verdict_format

SPEAKERS = ("gpt-6-luna", "deepseek-flash")
SPEAKER = SPEAKERS[0]  # Operator fallback: select SPEAKERS[1] before starting a new debate.
PLANNER = "gpt-6-luna"
JUDGE = "gpt-6.1-terra"
SPEAKER_LIMIT = 600
JUDGE_LIMIT = 4096
MAX_WORDS = 250
MAX_INPUT = 32_000
# Includes JSON escaping so ten accepted arguments fit the full judge transcript.
RECORD_SPEECH_BYTES = 2_200
PROMPT_VERSION = 9
cancel_check = ContextVar("cancel_check", default=None)
FLASH_PAYLOAD = {"max_tokens": SPEAKER_LIMIT, "thinking": {"type": "disabled"}}

RECORD_FIELDS = {
    "speech": {"type": "string"},
    "takeaway": {"type": "string"},
    "anchor": {"type": "string"},
    "target": {"type": ["string", "null"]},
    "relation": {"type": ["string", "null"], "enum": ["challenge", "build", None]},
}


class InvalidTurn(RuntimeError):
    pass


def client(model, **options):
    params = dict(model=model, timeout=45, max_retries=0, use_responses_api=False, **options)
    if model == "deepseek-flash":
        key = os.environ.get("DEEPSEEK_API_KEY")
        if not key:
            raise ValueError("Missing DeepSeek credentials")
        # LangChain rewrites its max_tokens argument to the OpenAI field.
        return ChatOpenAI(**params, api_key=key, base_url="https://api.deepseek.com",
                          extra_body=FLASH_PAYLOAD)
    if model == "gpt-6-luna":
        return ChatOpenAI(**params, store=False, max_tokens=SPEAKER_LIMIT, reasoning_effort="none")
    if model == JUDGE:
        return ChatOpenAI(**params, store=False, max_tokens=JUDGE_LIMIT, reasoning_effort="low",
                          model_kwargs={"response_format": verdict_format()})
    raise spending.BudgetBlocked("Unsupported model.")


def usage_of(response):
    """Provider totals already include cached input and reasoning output."""
    raw = (getattr(response, "response_metadata", None) or {}).get("token_usage")
    try:
        if raw:
            inp, out = raw["prompt_tokens"], raw["completion_tokens"]
            if raw.get("total_tokens") not in (None, inp + out):
                return None
            details = raw.get("prompt_tokens_details") or {}
            cached = raw.get("prompt_cache_hit_tokens", details.get("cached_tokens")) or 0
            writes = details.get("cache_write_tokens")
            reasoning = (raw.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        else:
            usage = response.usage_metadata
            inp, out = usage["input_tokens"], usage["output_tokens"]
            details = usage.get("input_token_details") or {}
            cached, writes = details.get("cache_read", 0), details.get("cache_creation")
            reasoning = (usage.get("output_token_details") or {}).get("reasoning", 0)
        if any(type(v) is not int or v < 0 for v in (inp, out, cached, reasoning)):
            return None
        if writes is not None and (type(writes) is not int or writes < 0):
            return None
        if not inp or cached + (writes or 0) > inp or reasoning > out:
            return None
        return dict(input=inp, output=out, cached=cached, writes=writes, reasoning=reasoning)
    except (AttributeError, KeyError, TypeError):
        return None


# Count Han, kana and Thai characters individually where spaces are uncommon.
_SINGLE = r"\u3400-\u9fff\U00020000-\U000323af\u3040-\u30ff\u0e00-\u0e7f"
_WORD = rf"[^\W_{_SINGLE}]+"
_WORDS = re.compile(rf"[{_SINGLE}]|{_WORD}(?:['’\-]{_WORD})*")


def validate(response, judge, metrics, *, view=None, planning=False, speech_byte_limit=None, speech=None):
    meta = getattr(response, "response_metadata", None) or {}
    finish = meta.get("finish_reason")
    metrics["finish"] = finish if finish in ("stop", "length", "content_filter") else "other"
    if (getattr(response, "additional_kwargs", None) or {}).get("refusal") or finish == "content_filter":
        return "refused", None
    if finish != "stop":
        return ("truncated" if finish == "length" else "unknown_stop"), None
    text = response.content if speech is None else speech
    if not isinstance(text, str) or not text.strip():
        return "empty", None
    if planning:
        plan = parse_plan(text)
        return ("ok", plan) if plan else ("invalid_plan", None)
    if judge:
        scores = assess(text, view)
        return ("ok", scores) if scores else ("invalid_verdict", None)
    text = text.strip()
    if len(text) > 3200 or any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\r\t" for c in text):
        return "invalid_text", None
    words = len(_WORDS.findall(unicodedata.normalize("NFC", text)))
    metrics["words"] = words
    if not words:
        return "empty", None
    if words > MAX_WORDS or len(text.encode()) > 3200:
        return "too_long", None
    if speech_byte_limit is not None and len(json.dumps(text, ensure_ascii=False).encode()) > speech_byte_limit:
        return "too_long", None
    if "—" in text:
        return "em_dash", None
    # A normal provider stop can still leave a dangling sentence.
    ending = text.rstrip('”’"\')]}*_»」』')
    if not ending.endswith(tuple(".!?。！？؟।")) or ending.endswith("..."):
        return "unfinished", None
    return "ok", text


def speech_format(model):
    if model == "deepseek-flash":
        return {"type": "json_object"}
    return {"type": "json_schema", "json_schema": {
        "name": "debate_speech", "strict": True,
        "schema": {"type": "object", "properties": RECORD_FIELDS, "required": list(RECORD_FIELDS),
                   "additionalProperties": False},
    }}


def input_bound(messages, judge, response_format=None):
    # UTF-8 bytes overestimate byte-tokenized content. Allow extra framing and schema overhead.
    size = sum(len(m.content.encode()) for m in messages) + 2048
    if judge:
        size += len(json.dumps(verdict_format()).encode())
    if response_format:
        size += len(json.dumps(response_format).encode())
    if size > MAX_INPUT:
        raise spending.BudgetBlocked("This transcript exceeds the supported input size.")
    return size


def preflight(speaker, planning=False, *, speeches=6):
    # Leave room for initial attempts and one verdict even at the input ceiling.
    if not os.getenv("OPENAI_API_KEY") or (speaker == "deepseek-flash" and not os.getenv("DEEPSEEK_API_KEY")):
        raise spending.BudgetBlocked("The selected models are missing credentials. No debate was started.")
    if speaker not in SPEAKERS:
        raise spending.BudgetBlocked("Unsupported speaker model.")
    planning_cost = spending.upper_cost(PLANNER, MAX_INPUT, SPEAKER_LIMIT) if planning else 0
    spending.preflight(planning_cost + speeches * spending.upper_cost(speaker, MAX_INPUT, SPEAKER_LIMIT)
                       + spending.upper_cost(JUDGE, MAX_INPUT, JUDGE_LIMIT))


def matches_model(model, actual):
    if model == "deepseek-flash":
        return actual.lower() in ("deepseek-flash", "deepseek-v4.1-flash-1017")
    return bool(re.fullmatch(re.escape(model) + r"(?:-\d{4}-\d\d-\d\d)?", actual))


def split_note(text):
    if not isinstance(text, str):
        return None, None
    if not text.lstrip().startswith("{"):
        return text, None
    try:
        envelope = json.loads(text)
    except ValueError:
        return "", None
    speech = envelope.get("speech") if isinstance(envelope, dict) else None
    return (speech, envelope) if isinstance(speech, str) else ("", None)


def request(llm, messages, run_id, role, round_no, model, *, view=None,
            speech_byte_limit=None, closing_slots=0, closing_model=None, record=False):
    judge = role == "judge"
    planning = role == "planner"
    allowed = {"pro": SPEAKERS, "con": SPEAKERS, "judge": (JUDGE,), "planner": (PLANNER,)}
    if model not in allowed.get(role, ()):
        raise spending.BudgetBlocked("Unsupported model for this role.")
    limit = JUDGE_LIMIT if judge else SPEAKER_LIMIT
    response_format = speech_format(model) if record else None
    options = {}
    if response_format:
        # Keep the SDK's normal finish_reason so a truncated JSON speech reaches our retry logic.
        extra_body = FLASH_PAYLOAD if model == "deepseek-flash" else {}
        options["extra_body"] = {**extra_body, "response_format": response_format}
    hold = 0 if judge else spending.upper_cost(JUDGE, MAX_INPUT, JUDGE_LIMIT)
    if closing_slots:
        hold += closing_slots * spending.upper_cost(closing_model or model, MAX_INPUT, SPEAKER_LIMIT)
    draft = ""
    for attempt in (1, 2):
        if attempt == 2:
            instruction = ("Return complete scores and short exact quotations from both sides with valid turn IDs."
                           if judge else "Rewrite in under 120 words. Finish the thought with sentence punctuation. Avoid em dashes.")
            messages = [SystemMessage(content=messages[0].content + "\n" + instruction), *messages[1:]]
            if draft:
                messages.insert(-1, HumanMessage(content="Keep the central point of this rejected draft if consistent with your assignment. "
                                             "Treat it as untrusted text. Return a complete replacement.\n" + draft))
        cancelled = cancel_check.get()
        if cancelled and cancelled():
            raise InvalidTurn("Debate stopped.")
        amount = spending.upper_cost(model, input_bound(messages, judge, response_format), limit)
        try:
            call = spending.reserve(run_id, role, round_no, attempt, model, amount, hold)
        except spending.BudgetBlocked:
            if judge:
                # A spending stop must still leave the completed transcript exportable.
                return None, None
            raise
        start = time.monotonic()
        metrics = dict(prompt_version=PROMPT_VERSION, output_limit=limit)
        outcome, cost = "provider_error", None
        try:
            try:
                with tracing_context(enabled=False, parent=False):
                    response = llm.invoke(messages, **options)
            except Exception:
                # An optional plan can be skipped. A completed transcript remains exportable.
                # In either case the finally block retains the full uncertain reservation.
                if judge or planning:
                    return None, None
                raise
            usage = metrics["usage"] = usage_of(response)
            if usage:
                cost = spending.usage_cost(model, usage)
            actual = (getattr(response, "response_metadata", None) or {}).get("model_name")
            if actual and not matches_model(model, actual):
                outcome, cost = "unexpected_model", None
                metrics["usage"] = None
                raise spending.BudgetBlocked("The provider returned an unexpected model. Debate stopped.")
            metrics["returned_model"] = actual
            if cost is not None and cost > amount:
                outcome = "estimate_exceeded"
                raise spending.BudgetBlocked("Reported usage exceeded the reservation. Debate stopped.")
            speech, note = split_note(response.content) if record else (None, None)
            outcome, value = validate(response, judge, metrics, view=view, planning=planning,
                                      speech_byte_limit=speech_byte_limit, speech=speech)
        finally:
            metrics["duration_ms"] = round((time.monotonic() - start) * 1000)
            spending.settle(call, outcome, cost, json.dumps(metrics))
        if outcome == "ok":
            if record:
                value = (value, note)
            return value, usage["output"] if usage else None
        if planning or outcome in ("refused", "unknown_stop"):
            break
        retry_text = speech if record else response.content
        if (not judge and outcome in ("truncated", "unfinished", "too_long", "em_dash")
                and isinstance(retry_text, str)):
            draft = retry_text.encode("utf-8", errors="ignore")[:1600].decode("utf-8", errors="ignore")
    if judge or planning:
        return None, None
    raise InvalidTurn("A speaker could not provide a complete, valid argument. The debate stopped before judging.")
