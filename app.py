"""
Unified AI Interface – Streamlit frontend.

Operational features:
  G5: Session validation check on startup
  G6: Per-model retry buttons when individual models fail
  G7: Startup preflight checks (session files exist, etc.)
  G9: Debug mode toggle in sidebar (visible browser)
"""

import streamlit as st
import yaml
from pathlib import Path

from db import (
    init_db,
    create_conversation,
    conversation_exists,
    list_conversations,
    rename_conversation,
    delete_conversation,
    save_message,
    get_messages,
    search_messages,
    get_health_summary,
    export_conversation_json,
    export_conversation_csv,
)
from scraper import (
    query_all,
    query_single,
    reset_conversation,
    check_sessions,
    set_headless,
)

# ── Page config ──────────────────────────────────────────────────────────────

st.set_page_config(
    page_title="Unified AI Interface",
    page_icon="⚡",
    layout="wide",
    initial_sidebar_state="expanded",
)

PROJECT_DIR = Path(__file__).parent.resolve()
_cfg = yaml.safe_load(PROJECT_DIR.joinpath("config.yaml").read_text())
MODEL_KEYS = list(_cfg["models"].keys())
MODEL_NAMES = {k: _cfg["models"][k]["display_name"] for k in MODEL_KEYS}

# ── Custom CSS ───────────────────────────────────────────────────────────────

st.markdown("""
<style>
    .block-container { padding-top: 1.5rem; }
    .latency-badge {
        display: inline-block; background: #1a1a2e; color: #888;
        font-size: 0.72rem; padding: 2px 8px; border-radius: 10px; margin-top: 4px;
    }
    .health-dot {
        display: inline-block; width: 8px; height: 8px;
        border-radius: 50%; margin-right: 6px;
    }
    .health-good { background: #22c55e; }
    .health-warn { background: #f59e0b; }
    .health-bad  { background: #ef4444; }
    .error-response { color: #f87171; font-style: italic; }
    .session-ok   { color: #22c55e; }
    .session-fail { color: #ef4444; }
</style>
""", unsafe_allow_html=True)


# ── Initialise state ─────────────────────────────────────────────────────────

init_db()

if "active_conv" not in st.session_state:
    st.session_state.active_conv = None
if "active_models" not in st.session_state:
    st.session_state.active_models = list(MODEL_KEYS)
if "debug_mode" not in st.session_state:
    st.session_state.debug_mode = False
if "session_status" not in st.session_state:
    st.session_state.session_status = None
# G6: Track which models failed on the last query so we can offer retry
if "last_failures" not in st.session_state:
    st.session_state.last_failures = {}

if st.session_state.active_conv is not None:
    if not conversation_exists(st.session_state.active_conv):
        st.session_state.active_conv = None


# ── G7: Startup preflight ────────────────────────────────────────────────────

def _run_preflight() -> list[str]:
    """Check that session files exist for all models. Returns list of warnings."""
    warnings = []
    sessions_dir = PROJECT_DIR / "sessions"
    if not sessions_dir.exists():
        warnings.append(
            f"Sessions directory missing. Run: `python capture_sessions.py`"
        )
        return warnings

    for key in MODEL_KEYS:
        state_file = PROJECT_DIR / _cfg["models"][key]["state_file"]
        if not state_file.exists():
            warnings.append(
                f"**{MODEL_NAMES[key]}** session missing: `{state_file.name}`. "
                f"Run: `python capture_sessions.py {key}`"
            )
    return warnings


# ── Helpers ──────────────────────────────────────────────────────────────────

def _health_dot(rate: float) -> str:
    if rate >= 90:
        return "health-good"
    elif rate >= 60:
        return "health-warn"
    return "health-bad"


def _on_title_change():
    conv_id = st.session_state.active_conv
    new_title = st.session_state.get("title_input", "")
    if conv_id and new_title:
        rename_conversation(conv_id, new_title)


# ── Sidebar ──────────────────────────────────────────────────────────────────

with st.sidebar:
    st.markdown("## Conversations")

    if st.button("＋ New conversation", use_container_width=True):
        cid = create_conversation("New chat")
        st.session_state.active_conv = cid
        st.session_state.last_failures = {}
        reset_conversation()
        st.rerun()

    convs = list_conversations(limit=50)
    for c in convs:
        is_active = c["id"] == st.session_state.active_conv
        label = f"{'●' if is_active else '○'} {c['title']}"
        col_sel, col_del = st.columns([5, 1])
        with col_sel:
            if st.button(label, key=f"conv_{c['id']}", use_container_width=True):
                if not is_active:
                    st.session_state.active_conv = c["id"]
                    st.session_state.last_failures = {}
                    st.rerun()
        with col_del:
            if st.button("🗑", key=f"del_{c['id']}"):
                delete_conversation(c["id"])
                if st.session_state.active_conv == c["id"]:
                    st.session_state.active_conv = None
                    reset_conversation()
                st.rerun()

    st.divider()

    # ── Model toggles ──
    st.markdown("## Active models")
    active = []
    for key in MODEL_KEYS:
        if st.checkbox(MODEL_NAMES[key], value=(key in st.session_state.active_models), key=f"chk_{key}"):
            active.append(key)
    st.session_state.active_models = active

    st.divider()

    # ── G9: Debug mode ──
    st.markdown("## Debug")
    debug = st.toggle("Visible browser (debug)", value=st.session_state.debug_mode)
    if debug != st.session_state.debug_mode:
        st.session_state.debug_mode = debug
        set_headless(not debug)
        st.caption("Browsers restarted. Takes effect on next query.")

    st.divider()

    # ── G5: Session validation ──
    st.markdown("## Session status")
    if st.button("Check sessions", use_container_width=True):
        with st.spinner("Validating cookies …"):
            st.session_state.session_status = check_sessions()

    if st.session_state.session_status:
        for key in MODEL_KEYS:
            name = MODEL_NAMES[key]
            info = st.session_state.session_status.get(name, {})
            if info.get("valid"):
                st.markdown(f'<span class="session-ok">✓</span> {name}: valid', unsafe_allow_html=True)
            else:
                err = info.get("error", "unknown")
                st.markdown(f'<span class="session-fail">✗</span> {name}: expired', unsafe_allow_html=True)
                st.caption(f"Run: `python capture_sessions.py {key}`")

    st.divider()

    # ── Health dashboard ──
    st.markdown("## Model health")
    health = get_health_summary()
    for key in MODEL_KEYS:
        name = MODEL_NAMES[key]
        info = health.get(name, {"success_rate": 0, "avg_latency_ms": 0, "total": 0})
        if info["total"] == 0:
            st.caption(f"{name}: no data yet")
        else:
            dot = _health_dot(info["success_rate"])
            st.markdown(
                f'<span class="health-dot {dot}"></span>'
                f'**{name}** — {info["success_rate"]}% success, avg {info["avg_latency_ms"]}ms',
                unsafe_allow_html=True,
            )

    st.divider()

    # ── Search ──
    st.markdown("## Search history")
    search_q = st.text_input("Search messages", placeholder="keyword …", label_visibility="collapsed")
    if search_q:
        results = search_messages(search_q, limit=10)
        if results:
            for r in results:
                st.caption(f"[{r['platform']}] {r['content'][:80]}…")
        else:
            st.caption("No matches.")

    st.divider()

    # ── Export ──
    if st.session_state.active_conv:
        st.markdown("## Export")
        col_j, col_c = st.columns(2)
        with col_j:
            st.download_button("JSON", data=export_conversation_json(st.session_state.active_conv),
                               file_name="conversation.json", mime="application/json")
        with col_c:
            st.download_button("CSV", data=export_conversation_csv(st.session_state.active_conv),
                               file_name="conversation.csv", mime="text/csv")


# ── Main area ────────────────────────────────────────────────────────────────

st.title("⚡ Unified AI Interface")

# G7: Show preflight warnings
preflight_warnings = _run_preflight()
if preflight_warnings:
    for w in preflight_warnings:
        st.warning(w)

if not st.session_state.active_conv:
    st.info("Start a new conversation from the sidebar or select an existing one.")
    st.stop()

conv_id = st.session_state.active_conv

# ── Rename inline ──
convs_map = {c["id"]: c for c in convs}
current_title = convs_map.get(conv_id, {}).get("title", "Chat")
st.text_input("Conversation title", value=current_title, label_visibility="collapsed",
              key="title_input", on_change=_on_title_change)

# ── Column layout ────────────────────────────────────────────────────────────

active_model_keys = st.session_state.active_models

if not active_model_keys:
    st.warning("Enable at least one model in the sidebar to start chatting.")
    st.stop()

columns = st.columns(len(active_model_keys), gap="large")
col_map = dict(zip(active_model_keys, columns))

# Display headers + history
for key, col in col_map.items():
    name = MODEL_NAMES[key]
    with col:
        st.subheader(name)
        history = get_messages(conv_id, platform=name)
        for msg in history:
            with st.chat_message(msg["role"] if msg["role"] != "error" else "assistant"):
                if msg["role"] == "error":
                    st.markdown(f'<span class="error-response">{msg["content"]}</span>', unsafe_allow_html=True)
                else:
                    st.markdown(msg["content"])  # Render markdown in AI responses
                if msg.get("latency_ms") and msg["role"] == "assistant":
                    st.markdown(f'<span class="latency-badge">{msg["latency_ms"]}ms</span>', unsafe_allow_html=True)

        # G6: Per-model retry button for failed models
        if key in st.session_state.last_failures:
            failure = st.session_state.last_failures[key]
            if st.button(f"🔄 Retry {name}", key=f"retry_{key}"):
                with st.spinner(f"Retrying {name} …"):
                    result = query_single(key, failure["prompt"], conv_id)
                content = result.get("content", "⚠️ No response.")
                latency = result.get("latency_ms", 0)
                success = result.get("success", False)
                role = "assistant" if success else "error"
                save_message(conv_id, name, role, content, latency_ms=latency)
                if success:
                    del st.session_state.last_failures[key]
                st.rerun()

# ── Chat input ───────────────────────────────────────────────────────────────

prompt = st.chat_input("Send a message …")

if prompt:
    # Clear previous failure state
    st.session_state.last_failures = {}

    # Save + display user message
    for key in active_model_keys:
        name = MODEL_NAMES[key]
        save_message(conv_id, name, "user", prompt)
        with col_map[key]:
            with st.chat_message("user"):
                st.write(prompt)

    # Auto-title
    if current_title in ("Untitled", "New chat"):
        short = prompt[:60] + ("…" if len(prompt) > 60 else "")
        rename_conversation(conv_id, short)

    # Query all active models concurrently
    with st.spinner("Models are generating responses …"):
        results = query_all(prompt, conv_id=conv_id, models=active_model_keys)

    # Save + display responses
    for key in active_model_keys:
        name = MODEL_NAMES[key]
        result = results.get(name, {})
        content = result.get("content", "⚠️ No response received.")
        latency = result.get("latency_ms", 0)
        success = result.get("success", False)
        role = "assistant" if success else "error"

        save_message(conv_id, name, role, content, latency_ms=latency)

        # G6: Track failures for retry
        if not success:
            st.session_state.last_failures[key] = {"prompt": prompt}

        with col_map[key]:
            with st.chat_message("assistant"):
                if not success:
                    st.markdown(f'<span class="error-response">{content}</span>', unsafe_allow_html=True)
                else:
                    st.markdown(content)  # Render markdown
                if latency:
                    st.markdown(f'<span class="latency-badge">{latency}ms</span>', unsafe_allow_html=True)
