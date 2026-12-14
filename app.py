"""
DebateMoi — Streamlit UI
=========================
Cinematic dark-mode debate interface with streaming, session recovery,
rate limiting, and dramatic verdict reveal.
"""

import html as html_lib
import logging
import re
import sqlite3
import uuid
from contextlib import closing

import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

load_dotenv()

import debate
import providers
import spending
import storage
from telemetry import debate_session
from graph import create_graph, get_initial_state, issue_recovery_code, read_saved_debate
from rate_limiter import Admission, RateLimiter
from pdf_export import generate_debate_pdf
from verdict import score_labels, UNAVAILABLE, parse_verdict

# ---------------------------------------------------------------------------
# Page Configuration
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="DebateMoi — AI Debate Arena",
    page_icon="🎭",
    layout="wide",
    initial_sidebar_state="expanded",
)
if storage.mode() != "sqlite":
    st.error("Use the FastAPI interface with Cosmos storage.")
    st.stop()
# ---------------------------------------------------------------------------
# Theme State
# ---------------------------------------------------------------------------
if "theme" not in st.session_state:
    st.session_state.theme = "Dark"

# ---------------------------------------------------------------------------
# Custom CSS — Dynamic Theme
# ---------------------------------------------------------------------------
_t = st.session_state.theme
if _t == "Light":
    _bg1, _bg2, _bgc = "#f4f4f8", "#ffffff", "rgba(255,255,255,0.9)"
    _txt1, _txt2, _txtm = "#1a1a2e", "#3a3a5a", "#7a7a9a"
    _border = "rgba(0,0,0,0.08)"
    _sidebar_bg = "linear-gradient(180deg, #eeeef4 0%, #f8f8fc 100%)"
    _card_shadow_pro = "rgba(0, 212, 255, 0.12)"
    _card_shadow_con = "rgba(255, 0, 110, 0.12)"
    _dot_color = "rgba(0,0,0,0.04)"
else:
    _bg1, _bg2, _bgc = "#0a0a0f", "#0f0f18", "rgba(15, 15, 24, 0.85)"
    _txt1, _txt2, _txtm = "#e8e8f0", "#8888a0", "#555570"
    _border = "rgba(255, 255, 255, 0.06)"
    _sidebar_bg = "linear-gradient(180deg, #08080d 0%, #0d0d16 100%)"
    _card_shadow_pro = "rgba(0, 212, 255, 0.08)"
    _card_shadow_con = "rgba(255, 0, 110, 0.08)"
    _dot_color = "rgba(255,255,255,0.03)"
st.markdown(f"""
<style>
    @import url('https://fonts.googleapis.com/css2?family=Orbitron:wght@400;600;700;800;900&family=Inter:wght@300;400;500;600;700;800;900&family=JetBrains+Mono:wght@300;400;500;600;700&display=swap');

    :root {{
        --bg-primary: {_bg1};
        --bg-secondary: {_bg2};
        --bg-card: {_bgc};
        --pro-color: #00d4ff;
        --pro-glow: rgba(0, 212, 255, 0.3);
        --con-color: #ff006e;
        --con-glow: rgba(255, 0, 110, 0.3);
        --judge-color: #ffd700;
        --judge-glow: rgba(255, 215, 0, 0.3);
        --text-primary: {_txt1};
        --text-secondary: {_txt2};
        --text-muted: {_txtm};
        --border-subtle: {_border};
    }}

    .stApp, [data-testid="stAppViewContainer"] {{
        background: var(--bg-primary) !important;
        color: var(--text-primary) !important;
        font-family: 'Inter', sans-serif !important;
    }}

    .stApp::before {{
        content: '';
        position: fixed;
        top: 0; left: 0; right: 0; bottom: 0;
        background-image:
            radial-gradient({_dot_color} 1px, transparent 1px),
            linear-gradient(rgba(0,212,255,0.015) 1px, transparent 1px),
            linear-gradient(90deg, rgba(0,212,255,0.015) 1px, transparent 1px);
        background-size: 30px 30px, 60px 60px, 60px 60px;
        pointer-events: none;
        z-index: 0;
    }}

    .stApp::after {{
        content: '';
        position: fixed;
        top: 0; left: 0; right: 0; bottom: 0;
        background: repeating-linear-gradient(
            0deg,
            transparent,
            transparent 2px,
            rgba(0,0,0,0.03) 2px,
            rgba(0,0,0,0.03) 4px
        );
        pointer-events: none;
        z-index: 0;
    }}

    [data-testid="stSidebar"] {{
        background: {_sidebar_bg} !important;
        border-right: 1px solid var(--border-subtle) !important;
    }}

    [data-testid="stSidebar"] * {{
        color: var(--text-primary) !important;
    }}

    [data-testid="stHeader"] {{
        background: var(--bg-primary) !important;
    }}

    header[data-testid="stHeader"] {{
        background: var(--bg-primary) !important;
    }}

    h1, h2, h3 {{
        font-family: 'Orbitron', sans-serif !important;
        font-weight: 700 !important;
        letter-spacing: 1px !important;
    }}

    [data-testid="InputInstructions"] {{
        display: none !important;
    }}

    .stTextInput input, .stTextArea textarea {{
        background: var(--bg-secondary) !important;
        border: 1px solid var(--border-subtle) !important;
        color: var(--text-primary) !important;
        font-family: 'JetBrains Mono', monospace !important;
        border-radius: 8px !important;
        transition: border-color 0.3s ease, box-shadow 0.3s ease !important;
    }}

    .stTextInput input:focus, .stTextArea textarea:focus {{
        border-color: var(--pro-color) !important;
        box-shadow: 0 0 15px var(--pro-glow) !important;
    }}

    [data-testid="stSidebar"] .stButton > button {{
        background: linear-gradient(135deg, #00d4ff 0%, #a855f7 50%, #ff006e 100%) !important;
        color: #fff !important;
        font-family: 'Inter', sans-serif !important;
        font-weight: 700 !important;
        font-size: 1rem !important;
        letter-spacing: 0.5px !important;
        border: none !important;
        border-radius: 10px !important;
        padding: 0.7rem 2rem !important;
        width: 100% !important;
        cursor: pointer !important;
        transition: all 0.3s ease !important;
        box-shadow: 0 4px 20px rgba(0, 212, 255, 0.25) !important;
    }}

    [data-testid="stSidebar"] .stButton > button:hover {{
        transform: translateY(-2px) !important;
        box-shadow: 0 8px 30px rgba(0, 212, 255, 0.4), 0 0 40px rgba(168, 85, 247, 0.2) !important;
    }}

    [data-testid="stSidebar"] .stButton > button:active {{
        transform: scale(0.97) !important;
    }}

    .debate-card {{
        background: var(--bg-card);
        backdrop-filter: blur(12px);
        border-radius: 12px;
        padding: 1.5rem;
        margin-bottom: 1rem;
        border: 1px solid var(--border-subtle);
        font-family: 'JetBrains Mono', monospace;
        line-height: 1.7;
        position: relative;
        overflow: hidden;
    }}

    .debate-card::before {{
        content: '';
        position: absolute;
        top: 0; left: -100%;
        width: 60%;
        height: 1px;
        background: linear-gradient(90deg, transparent, rgba(255,255,255,0.15), transparent);
        animation: shimmer 3s ease-in-out infinite;
    }}

    .debate-card.pro {{
        border-left: 3px solid var(--pro-color);
        box-shadow: 0 4px 20px {_card_shadow_pro};
        animation: slideInLeft 0.5s ease-out;
    }}

    .debate-card.con {{
        border-left: 3px solid var(--con-color);
        box-shadow: 0 4px 20px {_card_shadow_con};
        animation: slideInRight 0.5s ease-out;
    }}

    .debate-card.judge {{
        border: 1px solid rgba(255, 215, 0, 0.4);
        border-top: 3px solid var(--judge-color);
        box-shadow: 0 4px 40px var(--judge-glow), inset 0 0 60px rgba(255,215,0,0.02);
        background: rgba(40, 35, 10, 0.5);
        animation: judgeReveal 0.8s ease-out;
    }}

    .card-header {{
        display: flex;
        align-items: center;
        gap: 0.5rem;
        margin-bottom: 0.8rem;
        font-family: 'Inter', sans-serif;
    }}

    .card-header .agent-name {{
        font-weight: 700;
        font-size: 0.95rem;
        text-transform: uppercase;
        letter-spacing: 1px;
    }}

    .card-header .agent-name.pro {{ color: var(--pro-color); }}
    .card-header .agent-name.con {{ color: var(--con-color); }}
    .card-header .agent-name.judge {{ color: var(--judge-color); }}

    .round-badge {{
        display: inline-block;
        background: rgba(255,255,255,0.06);
        padding: 0.15rem 0.6rem;
        border-radius: 20px;
        font-size: 0.7rem;
        color: var(--text-muted);
        font-weight: 600;
        letter-spacing: 0.5px;
        text-transform: uppercase;
    }}

    .card-content {{
        color: var(--text-secondary);
        font-size: 0.88rem;
        white-space: pre-wrap;
    }}

    .verdict-winner {{
        text-align: center;
        font-family: 'Orbitron', sans-serif;
        font-weight: 900;
        font-size: 1.8rem;
        margin: 1rem 0;
        letter-spacing: 2px;
        animation: glowPulse 2s ease-in-out infinite, judgeReveal 0.8s ease-out;
    }}

    .verdict-winner.pro {{
        color: var(--pro-color);
        text-shadow: 0 0 20px var(--pro-glow), 0 0 60px rgba(0,212,255,0.2);
    }}
    .verdict-winner.con {{
        color: var(--con-color);
        text-shadow: 0 0 20px var(--con-glow), 0 0 60px rgba(255,0,110,0.2);
    }}

    .score-bar {{
        flex: 1;
        height: 8px;
        background: rgba(255,255,255,0.05);
        border-radius: 4px;
        overflow: hidden;
    }}

    .score-fill {{
        height: 100%;
        border-radius: 4px;
        animation: fillBar 1.2s ease-out forwards;
    }}

    .score-fill.pro {{
        background: linear-gradient(90deg, #003d4d, var(--pro-color));
        box-shadow: 0 0 8px rgba(0, 212, 255, 0.5);
    }}
    .score-fill.con {{
        background: linear-gradient(90deg, #4d0020, var(--con-color));
        box-shadow: 0 0 8px rgba(255, 0, 110, 0.5);
    }}

    .score-value {{
        width: 30px;
        text-align: right;
        font-weight: 600;
    }}

    .score-value.pro {{ color: var(--pro-color); }}
    .score-value.con {{ color: var(--con-color); }}

    .main-title {{
        text-align: center;
        font-family: 'Orbitron', sans-serif;
        font-weight: 900;
        font-size: 2.8rem;
        background: linear-gradient(135deg, #00d4ff 0%, #a855f7 50%, #ff006e 100%);
        -webkit-background-clip: text;
        -webkit-text-fill-color: transparent;
        background-clip: text;
        background-size: 200% 200%;
        margin-bottom: 0.2rem;
        animation: fadeSlideIn 0.8s ease-out, gradientShift 4s ease infinite;
        letter-spacing: 3px;
        text-shadow: none;
        filter: drop-shadow(0 0 20px rgba(0, 212, 255, 0.3));
    }}

    .main-subtitle {{
        text-align: center;
        font-family: 'JetBrains Mono', monospace;
        font-size: 0.78rem;
        color: var(--text-muted);
        letter-spacing: 4px;
        text-transform: uppercase;
        margin-bottom: 2rem;
        opacity: 0;
        animation: fadeSlideIn 0.8s ease-out 0.3s forwards;
    }}

    .rate-limit-banner {{
        background: linear-gradient(135deg, rgba(255,0,110,0.15), rgba(255,0,110,0.05));
        border: 1px solid rgba(255,0,110,0.3);
        border-radius: 12px;
        padding: 2rem;
        text-align: center;
        margin: 2rem 0;
    }}

    .rate-limit-banner h3 {{ color: var(--con-color); }}
    .rate-limit-banner p {{ color: var(--text-secondary); }}

    @keyframes fadeSlideIn {{
        from {{ opacity: 0; transform: translateY(15px); }}
        to {{ opacity: 1; transform: translateY(0); }}
    }}

    @keyframes slideInLeft {{
        from {{ opacity: 0; transform: translateX(-20px); }}
        to {{ opacity: 1; transform: translateX(0); }}
    }}

    @keyframes slideInRight {{
        from {{ opacity: 0; transform: translateX(20px); }}
        to {{ opacity: 1; transform: translateX(0); }}
    }}

    @keyframes judgeReveal {{
        from {{ opacity: 0; transform: translateY(20px) scale(0.97); }}
        to {{ opacity: 1; transform: translateY(0) scale(1); }}
    }}

    @keyframes shimmer {{
        0% {{ left: -100%; }}
        100% {{ left: 200%; }}
    }}

    @keyframes gradientShift {{
        0%, 100% {{ background-position: 0% 50%; }}
        50% {{ background-position: 100% 50%; }}
    }}

    @keyframes glowPulse {{
        0%, 100% {{ opacity: 1; filter: brightness(1); }}
        50% {{ opacity: 0.9; filter: brightness(1.15); }}
    }}

    @keyframes fillBar {{
        from {{ width: 0%; }}
    }}

    .stMarkdown, .stMarkdown p {{ color: var(--text-primary) !important; }}
    [data-testid="stExpander"] {{
        background: var(--bg-card) !important;
        border: 1px solid var(--border-subtle) !important;
        border-radius: 10px !important;
    }}
    .stDownloadButton > button {{
        background: linear-gradient(135deg, #ffd700, #ff8c00) !important;
        color: #000 !important;
        font-weight: 700 !important;
        font-family: 'Orbitron', sans-serif !important;
        font-size: 0.75rem !important;
        letter-spacing: 1px !important;
        border: none !important;
        border-radius: 8px !important;
        transition: all 0.3s ease !important;
    }}

    .stDownloadButton > button:hover {{
        transform: translateY(-2px) !important;
        box-shadow: 0 6px 20px rgba(255, 215, 0, 0.35) !important;
    }}

    div[data-testid="stStatusWidget"] {{ visibility: hidden; }}

    .debate-col-header {{
        text-align: center;
        font-family: 'Orbitron', sans-serif;
        font-size: 0.65rem;
        font-weight: 700;
        letter-spacing: 3px;
        text-transform: uppercase;
        padding: 0.4rem 0;
        margin-bottom: 0.5rem;
        border-radius: 6px;
    }}
    .debate-col-header.pro {{
        color: var(--pro-color);
        border: 1px solid rgba(0,212,255,0.2);
        background: rgba(0,212,255,0.04);
    }}
    .debate-col-header.con {{
        color: var(--con-color);
        border: 1px solid rgba(255,0,110,0.2);
        background: rgba(255,0,110,0.04);
    }}

    .stAlert {{
        background: rgba(0,212,255,0.06) !important;
        border: 1px solid rgba(0,212,255,0.2) !important;
        border-radius: 10px !important;
        font-family: 'JetBrains Mono', monospace !important;
    }}
</style>
""", unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Session State Initialization
# ---------------------------------------------------------------------------
def new_debate():
    """Start a fresh draft without deleting the previous checkpoint."""
    st.session_state.update(
        thread_id=str(uuid.uuid4()),
        recovery_code=None,
        recovery_input="",
        recovery_error=None,
        topic_input="",
        debate_running=False,
        debate_complete=False,
        debate_state=None,
        debate_events=[],
        recovered=False,
        pdf_bytes=None,
        celebrate=False,
    )


def restore_debate():
    code = st.session_state.recovery_input.strip()
    new_debate()
    try:
        graph, conn = create_graph()
        with closing(conn):
            state = read_saved_debate(graph, conn, code)
    except Exception:
        logging.exception("Could not read debate checkpoint")
        st.session_state.recovery_error = "Saved debates are temporarily unavailable."
        return

    if state and state.get("run_id"):
        try:
            usage = spending.summary(state["run_id"])
            if usage["requests"]:
                state["usage"] = usage
        except sqlite3.Error:
            pass  # Saved transcripts remain readable during a quota store outage.

    if state is None:
        st.session_state.recovery_error = "Could not open a debate with that recovery code."
        return

    # Recovered transcripts are read-only. Never use the saved thread for a new run.
    st.session_state.recovered = True
    st.session_state.topic_input = state["topic"]
    st.session_state.debate_state = state
    st.session_state.debate_complete = bool(state.get("judge_scores"))
    st.session_state.debate_events = [
        {"type": side, "round": number, "content": turn["content"], "reply_to": turn.get("reply_to")}
        for side, field in (("pro", "arguments_for"), ("con", "arguments_against"))
        for number, turn in enumerate(state.get(field, []), 1)
    ]


if "thread_id" not in st.session_state:
    new_debate()


@st.cache_resource
def _get_rate_limiter() -> "RateLimiter":
    """Singleton RateLimiter — lives for the lifetime of the Streamlit process."""
    return RateLimiter()


def get_user_identifier() -> str:
    """
    Return a stable per-user identifier for rate limiting.
    Priority: CF-Connecting-IP → X-Real-Ip → X-Forwarded-For (first IP) → Streamlit session ID.
    Accepts IPv4 and IPv6 — no format filtering so Cloudflare IPv6 addresses work.
    """
    try:
        headers = st.context.headers
        for header in ["CF-Connecting-IP", "X-Real-Ip", "X-Forwarded-For"]:
            raw = headers.get(header, "").strip()
            if raw:
                candidate = raw.split(",")[0].strip()
                if candidate:
                    return candidate
    except Exception:
        pass
    # Fallback: Streamlit session ID (unique per browser tab, not per user)
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        ctx = get_script_run_ctx()
        if ctx and ctx.session_id:
            return f"sid_{ctx.session_id}"
    except Exception:
        pass
    return "unknown"


# ---------------------------------------------------------------------------
# Helper: Render Debate Card (inline HTML)
# ---------------------------------------------------------------------------
def _md_to_html(text: str) -> str:
    """HTML-escape then convert markdown to HTML. Escaping first prevents XSS."""
    text = html_lib.escape(text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
    text = text.replace('\n\n', '<br><br>').replace('\n', '<br>')
    return text

def render_card_html(agent_type: str, round_num: int, content: str) -> str:
    """Return styled debate argument card HTML."""
    icon = "⚔️" if agent_type == "pro" else "🛡️" if agent_type == "con" else "⚖️"
    label = "PRO AGENT" if agent_type == "pro" else "CON AGENT" if agent_type == "con" else "JUDGE"
    formatted = _md_to_html(content)
    return f"""
    <div class="debate-card {agent_type}">
        <div class="card-header">
            <span style="font-size: 1.2rem;">{icon}</span>
            <span class="agent-name {agent_type}">{label}</span>
            <span class="round-badge">Round {round_num}</span>
        </div>
        <div class="card-content">{formatted}</div>
    </div>
    """

def render_card(agent_type: str, round_num: int, content: str):
    """Render a styled debate argument card."""
    st.markdown(render_card_html(agent_type, round_num, content), unsafe_allow_html=True)


def render_score_bar(label: str, pro_val: int, con_val: int):
    """Render a comparison score bar for a category."""
    html = f"""
    <div style="display: flex; gap: 10px; align-items: center; margin: 6px 0; font-family: 'JetBrains Mono', monospace; font-size: 0.82rem;">
        <div style="width: 160px; color: #555570;">{label}</div>
        <div class="score-value pro">{pro_val}</div>
        <div class="score-bar"><div class="score-fill pro" style="width: {pro_val * 10}%;"></div></div>
        <div style="width: 20px;"></div>
        <div class="score-bar"><div class="score-fill con" style="width: {con_val * 10}%;"></div></div>
        <div class="score-value con">{con_val}</div>
    </div>
    """
    st.markdown(html, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Helper: Show Verdict
# ---------------------------------------------------------------------------
def _escape_text(value: str) -> str:
    # Keep user text inside its HTML block, even across blank Markdown lines.
    return "<br>".join(html_lib.escape(value).splitlines())


def show_verdict(state):
    """Display the dramatic verdict section."""
    scores = parse_verdict(state.get("judge_scores"))
    if scores is None:
        st.warning(UNAVAILABLE)
        return

    winner = scores["winner"]
    reasoning = _escape_text(scores["reasoning"])

    st.markdown("---")
    st.markdown('<div id="verdict-section"></div>', unsafe_allow_html=True)

    winner_class = {"Pro": "pro", "Con": "con", "Draw": ""}[winner]
    headline = "DRAW" if winner == "Draw" else f"{winner.upper()} AGENT WINS"

    verdict_html = f"""
    <div class="debate-card judge">
        <div style="text-align: center; margin-bottom: 0.5rem;">
            <span style="font-size: 2rem;">⚖️</span>
        </div>
        <div class="verdict-winner {winner_class}">
            {headline}
        </div>
    </div>
    """
    st.markdown(verdict_html, unsafe_allow_html=True)

    if scores["rubric"] == 2:
        st.caption("Weighted totals are out of 100. Equal totals yield a draw. Quotes match the transcript. External claims are unverified.")
    elif scores["pro_total"] == scores["con_total"]:
        st.caption("Scores tied. The judge used the originality tiebreaker.")

    st.markdown("""
    <div style="display: flex; gap: 10px; align-items: center; margin: 12px 0 4px 0; font-family: 'JetBrains Mono', monospace; font-size: 0.75rem;">
        <div style="width: 160px;"></div>
        <div style="width: 30px; text-align: right; color: #00d4ff; font-weight: 700;">PRO</div>
        <div style="flex: 1;"></div>
        <div style="width: 20px;"></div>
        <div style="flex: 1;"></div>
        <div style="width: 30px; text-align: left; color: #ff006e; font-weight: 700;">CON</div>
    </div>
    """, unsafe_allow_html=True)

    for key, label in score_labels(scores).items():
        render_score_bar(label, scores["pro_scores"][key], scores["con_scores"][key])

    st.markdown(f"""
    <div style="display: flex; justify-content: center; gap: 3rem; margin: 1.5rem 0; font-family: 'Inter', sans-serif;">
        <div style="text-align: center;">
            <div style="font-size: 2rem; font-weight: 800; color: #00d4ff;">{scores['pro_total']}</div>
            <div style="font-size: 0.7rem; color: #555570; text-transform: uppercase; letter-spacing: 1px;">Pro Total</div>
        </div>
        <div style="text-align: center;">
            <div style="font-size: 2rem; font-weight: 800; color: #ff006e;">{scores['con_total']}</div>
            <div style="font-size: 0.7rem; color: #555570; text-transform: uppercase; letter-spacing: 1px;">Con Total</div>
        </div>
    </div>
    """, unsafe_allow_html=True)

    deciding = _escape_text(scores["deciding_factor"])
    st.markdown(f"""
    <div style="text-align: center; padding: 1rem; background: rgba(255, 215, 0, 0.05); border: 1px solid rgba(255, 215, 0, 0.2); border-radius: 10px; margin: 1rem 0;">
        <div style="font-size: 0.7rem; color: #ffd700; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 0.3rem;">Deciding Factor</div>
        <div style="font-size: 0.9rem; color: #8888a0; font-style: italic;">{deciding}</div>
    </div>
    """, unsafe_allow_html=True)

    st.markdown('<div style="font-family: \'Inter\', sans-serif; font-weight: 800; font-size: 1.1rem; color: var(--text-primary); margin: 2rem 0 1rem 0;">📝 Full Judge\'s Reasoning</div>', unsafe_allow_html=True)
    st.markdown(f'<div style="background: var(--bg-card); border: 1px solid var(--border-subtle); border-radius: 10px; padding: 1.5rem; color: var(--text-secondary); font-family: \'JetBrains Mono\', monospace; font-size: 0.9rem; line-height: 1.7; box-shadow: 0 4px 20px rgba(0,0,0,0.05); margin-bottom: 2rem;">{reasoning}</div>', unsafe_allow_html=True)

    st.markdown('<div style="font-family: \'Inter\', sans-serif; font-weight: 800; font-size: 1.1rem; color: var(--text-primary); margin: 1rem 0;">🔑 Key Moments</div>', unsafe_allow_html=True)
    moments_html = ""
    for i, moment in enumerate(scores["key_moments"], 1):
        moments_html += f'<div style="margin-bottom: 0.8rem; display: flex; gap: 0.8rem;"><strong style="color: var(--judge-color);">{i}.</strong> <span>{_escape_text(moment)}</span></div>'
    st.markdown(f'<div style="background: var(--bg-card); border: 1px solid var(--border-subtle); border-radius: 10px; padding: 1.5rem; color: var(--text-secondary); font-size: 0.9rem; line-height: 1.6; box-shadow: 0 4px 20px rgba(0,0,0,0.05);">{moments_html}</div>', unsafe_allow_html=True)

    # Auto-scroll to verdict
    components.html(
        """
        <script>
            var element = window.parent.document.getElementById("verdict-section");
            if (element) {
                element.scrollIntoView({behavior: "smooth", block: "start"});
            }
        </script>
        """,
        height=0
    )

# ---------------------------------------------------------------------------
# Main Title & Top Bar
# ---------------------------------------------------------------------------
col_empty, col_title, col_download = st.columns([1, 2, 1])

with col_title:
    st.markdown('<div class="main-title" style="text-align: center;">DebateMoi</div>', unsafe_allow_html=True)
    st.markdown('<div class="main-subtitle" style="text-align: center;">AI-Powered Debate Arena</div>', unsafe_allow_html=True)

# ---------------------------------------------------------------------------
# Sidebar
# ---------------------------------------------------------------------------
with st.sidebar:
    # Theme selector
    theme_choice = st.radio(
        "Theme",
        ["Dark", "Light"],
        index=0 if st.session_state.theme == "Dark" else 1,
        horizontal=True,
        key="theme_radio",
    )
    if theme_choice != st.session_state.theme:
        st.session_state.theme = theme_choice
        st.rerun()

    st.markdown("### ⚙️ Debate Configuration")
    st.markdown("---")

    st.button(
        "New Debate",
        key="new_debate",
        on_click=new_debate,
        disabled=st.session_state.debate_running,
    )

    with st.form("restore"):
        st.text_input("Recovery code", type="password", key="recovery_input", max_chars=64)
        st.form_submit_button(
            "Open saved debate",
            on_click=restore_debate,
            disabled=st.session_state.debate_running,
        )
        st.caption("Only private recovery codes work here. Older short session IDs are retired.")
    if st.session_state.recovery_error:
        st.warning(st.session_state.recovery_error)

    code_slot = st.empty()
    read_only = st.session_state.recovered or st.session_state.recovery_code is not None
    topic = st.text_area(
        "Debate Topic",
        key="topic_input",
        height=160,
        placeholder="e.g., Should artificial intelligence research be paused globally?",
        disabled=st.session_state.debate_running or read_only,
    )
    if read_only:
        st.caption("Select New Debate to start another topic.")

    if read_only:
        saved = st.session_state.debate_state or {}
        if saved.get("speaker_model"):
            st.caption(f"Speakers · {saved['speaker_model']}  /  Judge · {saved['judge_model']}")
    else:
        st.caption(f"Both speakers use {providers.SPEAKER}. Each gets a different random debating style.")
        st.caption(f"Three rounds, six arguments, up to {providers.MAX_WORDS} words each. "
                   f"{providers.JUDGE} reads the full debate without the private style instructions.")
        if debate.needs_plan(topic):
            st.caption("This motion can use one extra Luna request for shared framing questions.")

    # Character counter
    if topic:
        remaining = 200 - len(topic)
        color = "#00d4ff" if remaining > 50 else "#ffd700" if remaining > 20 else "#ff006e"
        st.markdown(f'<p style="text-align:right;font-size:0.72rem;color:{color};font-family:JetBrains Mono,monospace;">{len(topic)}/200</p>', unsafe_allow_html=True)

    st.markdown("---")

    # Rate limiter — silent, no counter shown
    user_identifier = get_user_identifier()
    try:
        rate_limiter = _get_rate_limiter()
        remaining_debates = rate_limiter.get_remaining(user_identifier)
    except sqlite3.Error:
        logging.exception("Could not read debate quota")
        remaining_debates = None
        st.warning("New debates are temporarily unavailable. You can still open saved debates.")

    can_start = bool(remaining_debates) and not st.session_state.debate_running and not read_only
    start_clicked = st.button(
        "Start Debate",
        key="start_debate",
        use_container_width=True,
        disabled=not can_start,
    )

    st.markdown("---")

    if st.session_state.debate_state:
        usage = st.session_state.debate_state.get("usage")
        if usage:
            st.markdown("**Model usage**")
            st.caption(f"{usage['requests']} requests · {usage['input']:,} input · {usage['output']:,} output tokens")
            st.caption(f"Includes {usage['cached']:,} reported cached input and {usage['reasoning']:,} reasoning tokens.")
            st.caption(f"Estimated against allowance · ${usage['charged'] / spending.USD:.5f}")
            if usage["uncertain"]:
                st.caption(f"Usage incomplete for {usage['uncertain']} request(s). Their full reservations are included.")
        else:
            st.caption("Detailed usage is unavailable for this saved debate.")


def show_recovery_code(code):
    with code_slot.container():
        st.warning("Save your code before switching debates or refreshing. Anyone with it can read this debate.")
        with st.expander("Show recovery code"):
            st.code(code, language=None)


if st.session_state.recovery_code:
    show_recovery_code(st.session_state.recovery_code)


# ---------------------------------------------------------------------------
# Rate Limit Block
# ---------------------------------------------------------------------------
if remaining_debates == 0 and not st.session_state.debate_running and not st.session_state.debate_complete:
    st.markdown("""
    <div class="rate-limit-banner">
        <h3>⏳ Daily Limit Reached</h3>
        <p>You've used all 3 debates for today. Come back tomorrow for fresh rounds!</p>
        <p style="font-size: 0.8rem; color: #555570; margin-top: 1rem;">Limits reset at midnight UTC</p>
    </div>
    """, unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Helper: Render side-by-side rounds
# ---------------------------------------------------------------------------
def show_questions(questions):
    if questions:
        st.markdown("**Questions shared with both speakers**")
        for question in questions:
            st.text(question)


def render_rounds_side_by_side(events, *, headers=True):
    """Display debate events in side-by-side Pro (left) vs Con (right) layout."""
    rounds = {}
    for e in events:
        r = e["round"]
        if r not in rounds:
            rounds[r] = {}
        rounds[r][e["type"]] = e

    if headers:
        c1, c2 = st.columns(2)
        with c1:
            st.markdown('<div class="debate-col-header pro">⚔️ &nbsp; Pro &nbsp; ⚔️</div>', unsafe_allow_html=True)
        with c2:
            st.markdown('<div class="debate-col-header con">🛡️ &nbsp; Con &nbsp; 🛡️</div>', unsafe_allow_html=True)

    for r in sorted(rounds.keys()):
        st.markdown(f"""
        <div style="display:flex;align-items:center;gap:1rem;margin:2rem 0 1rem;opacity:0;animation:fadeSlideIn 0.5s ease-out forwards;">
            <div style="flex:1;height:1px;background:linear-gradient(90deg,transparent,rgba(0,212,255,0.3));"></div>
            <div style="font-family:'Orbitron',sans-serif;font-weight:700;font-size:0.7rem;letter-spacing:3px;color:#555570;text-transform:uppercase;padding:0.3rem 1rem;border:1px solid rgba(255,255,255,0.06);border-radius:20px;background:rgba(255,255,255,0.02);">Round {r}</div>
            <div style="flex:1;height:1px;background:linear-gradient(90deg,rgba(255,0,110,0.3),transparent);"></div>
        </div>
        """, unsafe_allow_html=True)
        col_pro, col_con = st.columns(2)
        with col_pro:
            if "pro" in rounds[r]:
                turn = rounds[r]["pro"]
                if turn.get("reply_to"):
                    st.caption("Response to " + turn["reply_to"])
                st.markdown(render_card_html("pro", r, turn["content"]), unsafe_allow_html=True)
        with col_con:
            if "con" in rounds[r]:
                turn = rounds[r]["con"]
                if turn.get("reply_to"):
                    st.caption("Response to " + turn["reply_to"])
                st.markdown(render_card_html("con", r, turn["content"]), unsafe_allow_html=True)


# ---------------------------------------------------------------------------
# Display Previous Debate (from session state)
# ---------------------------------------------------------------------------
if st.session_state.debate_events and not st.session_state.debate_running:
    if st.session_state.recovered:
        st.info("Saved debate opened in read-only mode.")
        if not st.session_state.debate_complete:
            st.warning("This debate stopped early. Only completed arguments were saved. No winner was selected.")

    show_questions((st.session_state.debate_state or {}).get("questions"))
    render_rounds_side_by_side(st.session_state.debate_events)

    if st.session_state.debate_complete and st.session_state.debate_state:
        show_verdict(st.session_state.debate_state)
        if st.session_state.celebrate:
            st.session_state.celebrate = False
            st.balloons()


# ---------------------------------------------------------------------------
# Run Debate
# ---------------------------------------------------------------------------

if start_clicked and can_start:
    # Validation
    if not topic or not topic.strip():
        st.error("Please enter a debate topic.")
        st.stop()

    if len(topic.strip()) > 200:
        st.error("Topic must be 200 characters or fewer.")
        st.stop()

    conn = None
    status_placeholder = st.empty()
    try:
        graph, conn = create_graph()
        initial_state = get_initial_state(topic.strip(), previous_styles=st.session_state.get("last_styles", ()))
        providers.preflight(initial_state["speaker_model"], debate.needs_plan(topic))
        thread_id = st.session_state.thread_id
        config = {"configurable": {"thread_id": thread_id}}

        # Prepare access before reserving quota. A denied start rolls back the
        # mapping. Both writes must commit before the first provider call.
        with conn:
            code = issue_recovery_code(conn, thread_id)
            admission = rate_limiter.reserve_start(user_identifier, thread_id)
            if admission is not Admission.ALLOWED:
                if admission is Admission.DUPLICATE:
                    st.info("This debate was already started. Select New Debate to start another.")
                elif admission is Admission.LIMIT_REACHED:
                    st.warning("Daily debate limit reached. Limits reset at midnight UTC.")
                else:
                    st.error("Could not verify your allowance. No debate was started. Please try again.")
                st.stop()

        st.session_state.last_styles = tuple(initial_state["styles"].values())
        st.session_state.recovery_code = code
        show_recovery_code(code)
        st.session_state.debate_running = True
        st.session_state.debate_events = []
        st.session_state.debate_state = None
        st.session_state.pdf_bytes = None

        status_placeholder.info("🎭 Debate in progress...")
        speakers = {"pro_agent": ("pro", "arguments_for"), "con_agent": ("con", "arguments_against")}
        with debate_session(initial_state["run_id"]):
            for event in graph.stream(initial_state, config=config, stream_mode="updates"):
                for node, output in event.items():
                    if node == "plan":
                        show_questions(output.get("questions"))
                    if node not in speakers:
                        continue
                    side, field = speakers[node]
                    turn = output[field][-1]
                    st.session_state.debate_events.append({
                        "type": side, "round": turn["round"], "content": turn["content"], "reply_to": turn.get("reply_to")
                    })
                    if side == "pro":
                        round_slot = st.empty()
                    count = 1 if side == "pro" else 2
                    pair = st.session_state.debate_events[-count:]
                    with round_slot.container():
                        render_rounds_side_by_side(pair, headers=turn["round"] == 1)
                    if side == "con" and turn["round"] == initial_state["max_rounds"]:
                        status_placeholder.info("⚖️ The judge is deliberating...")

            # Get final state from the graph
            final_state = graph.get_state(config)
            if final_state and final_state.values:
                st.session_state.debate_state = dict(final_state.values)

        # Mark complete
        st.session_state.debate_complete = True

        st.session_state.celebrate = st.session_state.debate_state.get("winner") in ("Pro", "Con")
        st.rerun()  # Lock the finished draft and render its transcript and export together.

    except (spending.BudgetBlocked, providers.InvalidTurn) as exc:
        st.warning(str(exc))
    except Exception as exc:
        logging.error("Debate failed (%s)", type(exc).__name__)
        st.error("The debate could not finish. Select New Debate to start another.")
    finally:
        st.session_state.debate_running = False
        if conn is not None:
            conn.close()
        status_placeholder.empty()


# Resolve the selected session and any new result before offering its download.
if st.session_state.debate_complete and st.session_state.debate_state:
    with col_download:
        if not st.session_state.pdf_bytes:
            try:
                st.session_state.pdf_bytes = generate_debate_pdf(st.session_state.debate_state)
            except Exception:
                logging.exception("Could not generate debate PDF")
                st.warning("PDF generation failed. The transcript is still available.")
        if st.session_state.pdf_bytes:
            st.markdown('<div style="margin-top: 1.5rem;"></div>', unsafe_allow_html=True)
            st.download_button(
                "📄 Download PDF",
                data=st.session_state.pdf_bytes,
                file_name="debatemoi_transcript.pdf",
                mime="application/pdf",
                use_container_width=True,
            )
