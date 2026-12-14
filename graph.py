"""Three sequential Pro and Con rounds followed by a judge, checkpointed in SQLite."""

import uuid
import hashlib
import re
import secrets
import sqlite3
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.sqlite import SqliteSaver

import debate
import providers
from agents import (
    DebateState,
    plan_node,
    pro_agent_node,
    con_agent_node,
    increment_round_node,
    judge_agent_node,
    should_continue,
)


def issue_recovery_code(conn: sqlite3.Connection, thread_id: str) -> str:
    """The caller commits the mapping. Only the creating session gets the code."""
    code = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO debate_access (code_hash, thread_id) VALUES (?, ?)",
        (hashlib.sha256(code.encode()).digest(), thread_id),
    )
    return code


def read_saved_debate(graph, conn: sqlite3.Connection, code: str) -> dict | None:
    """Resolve only a recovery code. A thread ID alone never grants access."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", code):
        return None
    row = conn.execute(
        "SELECT thread_id FROM debate_access WHERE code_hash = ?",
        (hashlib.sha256(code.encode()).digest(),),
    ).fetchone()
    if row is None:
        return None
    saved = graph.get_state({"configurable": {"thread_id": row[0]}})
    if not saved.values.get("arguments_for"):
        return None
    return dict(saved.values)


def compile_graph(checkpointer):
    builder = StateGraph(DebateState)

    # Add nodes
    builder.add_node("plan", plan_node)
    builder.add_node("pro_agent", pro_agent_node)
    builder.add_node("con_agent", con_agent_node)
    builder.add_node("increment_round", increment_round_node)
    builder.add_node("judge", judge_agent_node)

    # Add edges: linear flow through the debate round
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "pro_agent")
    builder.add_edge("pro_agent", "con_agent")
    builder.add_edge("con_agent", "increment_round")

    # Conditional routing: continue debating or go to judge
    builder.add_conditional_edges(
        "increment_round",
        should_continue,
        {
            "continue": "pro_agent",
            "judge": "judge",
        },
    )

    builder.add_edge("judge", END)

    return builder.compile(checkpointer=checkpointer)


def create_graph(db_path: str = "database.db"):
    """Return the compiled graph and its SQLite connection. The caller closes it."""
    conn = sqlite3.connect(db_path, check_same_thread=False)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS debate_access (
                code_hash BLOB PRIMARY KEY NOT NULL,
                thread_id TEXT UNIQUE NOT NULL
            )
        """)
        graph = compile_graph(SqliteSaver(conn))
    except Exception:
        conn.close()
        raise

    return graph, conn


def get_initial_state(topic: str, max_rounds: int = 3, *, speaker_model=providers.SPEAKER,
                      previous_styles=()) -> dict:
    """Freeze private roles and presentation order for the lifetime of this debate."""
    return {
        "run_id": str(uuid.uuid4()),
        "speaker_model": speaker_model,
        "judge_model": providers.JUDGE,
        "topic": topic,
        "styles": debate.draw(previous_styles),
        "judge_first": secrets.choice(("pro", "con")),
        "questions": [],
        "current_round": 1,
        "max_rounds": max_rounds,
        "arguments_for": [],
        "arguments_against": [],
        "verdict": "",
        "winner": "",
        "reasoning": "",
        "judge_scores": "",
        "total_tokens": 0,
        "budget_exceeded": False,
        "messages": [],
    }
