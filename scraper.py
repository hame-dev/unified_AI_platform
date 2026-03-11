"""
Playwright browser automation for ChatGPT, Claude, and Gemini.

Operational features:
  G1: Screenshot on failure — saved to screenshots/ for debugging
  G2: Popup/modal dismissal — auto-clicks dismiss before each prompt
  G3: Anti-detection stealth — injects JS to mask navigator.webdriver
  G4: Enter key send — configurable per model (click / enter / ctrl+enter)
  G5: Session validation — check_sessions() tests cookies without querying
  G9: Debug mode — set_headless(False) to watch the browser live

Architecture:
  - Per-model single-thread executors (thread affinity)
  - Persistent browser pages for multi-turn conversation
  - Response counting for follow-up detection
  - Exponential-backoff retry with fresh page on failure
"""

import atexit
import logging
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import json

import yaml
from playwright.sync_api import sync_playwright, BrowserContext, Page

from db import log_health

# ── Setup ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("scraper")

PROJECT_DIR = Path(__file__).parent.resolve()
_cfg = yaml.safe_load(PROJECT_DIR.joinpath("config.yaml").read_text())
RETRY = _cfg["retry"]
BROWSER_CFG = _cfg["browser"]

SCREENSHOT_DIR = PROJECT_DIR / BROWSER_CFG.get("screenshot_dir", "screenshots")
SCREENSHOT_DIR.mkdir(exist_ok=True)

_thread_local = threading.local()
_headless_override = None  # G9: Set by set_headless() from UI

_model_executors: dict[str, ThreadPoolExecutor] = {
    key: ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"model-{key}")
    for key in _cfg["models"]
}


# ── G9: Debug mode toggle ────────────────────────────────────────────────────

def set_headless(headless: bool):
    """
    Called from Streamlit UI to toggle debug mode.
    B17 FIX: Tears down existing browsers so the new setting takes effect
    immediately on the next query, rather than being silently ignored.
    """
    global _headless_override
    if _headless_override == headless:
        return  # No change
    _headless_override = headless
    # Force all worker threads to close their browsers; they'll relaunch
    # with the new headless setting on the next query.
    for key in list(_model_executors.keys()):
        executor = _model_executors[key]
        try:
            executor.submit(_cleanup_thread).result(timeout=10)
        except Exception:
            pass


def _is_headless(model_key: str | None = None) -> bool:
    """Global override (sidebar) wins; then per-model headless if set; else browser default."""
    if _headless_override is not None:
        return _headless_override
    if model_key:
        m = _cfg["models"].get(model_key, {})
        if "headless" in m:
            return m["headless"]
    return BROWSER_CFG["headless"]


# ── G1: Screenshot helper ────────────────────────────────────────────────────

def _save_screenshot(page: Page | None, model_key: str, label: str):
    """Save a screenshot for post-mortem debugging. Silent on failure."""
    if page is None:
        return
    try:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = SCREENSHOT_DIR / f"{model_key}_{label}_{ts}.png"
        page.screenshot(path=str(path), full_page=False)
        logger.info(f"Screenshot saved: {path}")
    except Exception as exc:
        logger.debug(f"Screenshot failed: {exc}")


# ── Browser lifecycle ────────────────────────────────────────────────────────


def _ensure_context(model_key: str) -> BrowserContext:
    """
    Launch a persistent Chrome context for the given model, mirroring
    capture_sessions.py so Cloudflare cookies and anti-bot state persist.
    """
    if getattr(_thread_local, "context", None) is not None:
        if BROWSER_CFG.get("persistent_contexts", True):
            return _thread_local.context
        else:
            try:
                _thread_local.context.close()
            except Exception:
                pass
            _thread_local.context = None

    model = _cfg["models"][model_key]
    state_file = PROJECT_DIR / model["state_file"]
    if not state_file.exists():
        raise FileNotFoundError(
            f"Session file missing: {state_file}. "
            f"Run: python capture_sessions.py {model_key}"
        )

    user_data_dir = PROJECT_DIR / "chrome_profiles" / model_key
    user_data_dir.mkdir(parents=True, exist_ok=True)

    pw = sync_playwright().start()
    stealth_args = BROWSER_CFG.get("stealth_args", [])
    headless = _is_headless(model_key)
    if model_key == "chatgpt" and getattr(_thread_local, "chatgpt_force_headed", False):
        headless = False
    ctx = pw.chromium.launch_persistent_context(
        user_data_dir=str(user_data_dir),
        channel="chrome",
        headless=headless,
        viewport={
            "width": BROWSER_CFG["viewport"]["width"],
            "height": BROWSER_CFG["viewport"]["height"],
        },
        args=stealth_args,
        ignore_default_args=["--enable-automation"],
    )

    _load_session_cookies(ctx, state_file)

    ctx.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        delete window.__playwright;
        delete window.__pw_manual;
    """)

    _thread_local.pw = pw
    _thread_local.context = ctx
    _thread_local.active_page = None
    _thread_local.active_conv_id = None
    logger.info(
        f"Thread {threading.current_thread().name}: launched Chrome persistent "
        f"context for {model['display_name']} (headless={headless})"
    )
    return ctx


def _load_session_cookies(ctx: BrowserContext, state_file: Path):
    """Load cookies and localStorage from a Playwright storage_state JSON."""
    data = json.loads(state_file.read_text())
    if data.get("cookies"):
        ctx.add_cookies(data["cookies"])
    for origin_entry in data.get("origins", []):
        origin = origin_entry.get("origin", "")
        ls_items = origin_entry.get("localStorage", [])
        if origin and ls_items:
            try:
                page = ctx.new_page()
                page.goto(origin, wait_until="domcontentloaded", timeout=10000)
                for item in ls_items:
                    page.evaluate(
                        "(pair) => localStorage.setItem(pair.name, pair.value)",
                        {"name": item["name"], "value": item["value"]},
                    )
                page.close()
            except Exception as exc:
                logger.debug(f"Failed to restore localStorage for {origin}: {exc}")
                try:
                    page.close()
                except Exception:
                    pass


def _is_page_alive(page: Page | None) -> bool:
    if page is None:
        return False
    try:
        page.evaluate("1")
        return True
    except Exception:
        return False


def _close_active_page():
    if hasattr(_thread_local, "active_page") and _thread_local.active_page is not None:
        try:
            _thread_local.active_page.close()
        except Exception:
            pass
        _thread_local.active_page = None
        _thread_local.active_conv_id = None


# ── G2: Popup/modal dismissal ────────────────────────────────────────────────

def _dismiss_popups(page: Page, model_cfg: dict):
    """
    Try to click each dismiss selector. Silently ignore if not found.
    Called before every prompt to clear overlays that block the input.
    """
    dismiss_sels = model_cfg.get("selectors", {}).get("dismiss_selectors", [])
    for sel in dismiss_sels:
        try:
            btn = page.query_selector(sel)
            if btn and btn.is_visible():
                btn.click()
                logger.info(f"Dismissed popup: {sel}")
                time.sleep(0.5)  # Let animation finish
        except Exception:
            pass  # Element not found or not clickable — fine


# ── Page management ──────────────────────────────────────────────────────────

# ChatGPT: multiple composer selectors (ProseMirror div has id prompt-textarea)
CHATGPT_COMPOSER_SELECTORS = [
    "#prompt-textarea",
    "div.ProseMirror[contenteditable='true']#prompt-textarea",
    "[data-composer-surface] div.ProseMirror",
    "form[data-type='unified-composer'] [contenteditable='true']",
]
# Markers that indicate we are NOT on the chat UI
CHATGPT_INTERSTITIAL_MARKERS = [
    "verify you are human",
    "cloudflare",
    "challenge-running",
    "Just a moment",
    "Checking your browser",
]


def _detect_chatgpt_interstitial(page: Page) -> dict:
    """Return diagnostic dict: has_composer, has_login, has_challenge, url, title."""
    try:
        info = page.evaluate("""() => {
            const body = document.body ? document.body.innerText.toLowerCase() : '';
            const html = document.documentElement ? document.documentElement.outerHTML.toLowerCase() : '';
            const hasComposer = !!document.querySelector('#prompt-textarea') ||
                !!document.querySelector('div.ProseMirror[contenteditable="true"]') ||
                !!document.querySelector('[data-composer-surface]');
            const hasLogin = body.includes('log in') || body.includes('sign in') || html.includes('login');
            const title = (document.title || '').toLowerCase();
            const hasChallenge = body.includes('verify you are human') || body.includes('just a moment') ||
                body.includes('checking your browser') || body.includes('cloudflare') ||
                title.includes('just a moment') || title.includes('checking your browser') ||
                title.includes('cloudflare') || !!document.querySelector('#challenge-running');
            return {
                hasComposer,
                hasLogin,
                hasChallenge,
                url: window.location.href,
                title: document.title
            };
        }""")
        return info
    except Exception:
        return {"hasComposer": False, "hasLogin": False, "hasChallenge": False, "url": "", "title": ""}


def _wait_for_chatgpt_composer(page: Page, model: dict, timeout_ms: int, headless_mode: bool) -> None:
    """
    Wait for ChatGPT composer to be visible. Tries multiple selectors.
    On timeout: logs diagnostics, saves screenshot, then raises.
    """
    display = model["display_name"]
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    challenge_since = None
    last_interstitial_log = 0.0
    last_diag = None

    while time.monotonic() < deadline:
        for sel in CHATGPT_COMPOSER_SELECTORS:
            try:
                el = page.query_selector(sel)
                if el and el.is_visible():
                    logger.info(f"[{display}] Composer ready (selector: {sel})")
                    return
            except Exception:
                pass

        last_diag = _detect_chatgpt_interstitial(page)
        has_interstitial = last_diag.get("hasChallenge") or (
            last_diag.get("hasLogin") and not last_diag.get("hasComposer")
        )
        now = time.monotonic()
        if has_interstitial and (now - last_interstitial_log) >= 5.0:
            logger.warning(
                f"[{display}] Interstitial detected: challenge={last_diag.get('hasChallenge')}, "
                f"login={last_diag.get('hasLogin')}, url={last_diag.get('url', '')[:80]}"
            )
            last_interstitial_log = now

        # Headless + challenge is unlikely to resolve automatically; fail fast
        if last_diag.get("hasChallenge"):
            if challenge_since is None:
                challenge_since = now
            challenge_elapsed = now - challenge_since
            if headless_mode and challenge_elapsed >= 4.0:
                raise TimeoutError("Headless challenge detected on ChatGPT; retry in headed mode.")
            if (not headless_mode) and challenge_elapsed >= 20.0:
                raise TimeoutError(
                    "ChatGPT challenge still active in headed mode. "
                    "Complete verification manually or refresh ChatGPT session."
                )
        else:
            challenge_since = None
        time.sleep(0.5)

    # Timeout: save screenshot and log full diagnostics
    _save_screenshot(page, "chatgpt", "readiness_timeout")
    logger.warning(
        f"[{display}] Readiness timeout. url={last_diag.get('url', '')}, title={last_diag.get('title', '')}, "
        f"hasComposer={last_diag.get('hasComposer')}, hasLogin={last_diag.get('hasLogin')}, "
        f"hasChallenge={last_diag.get('hasChallenge')}"
    )
    raise TimeoutError(
        f"ChatGPT composer did not become visible within {timeout_ms}ms. "
        f"Check screenshots/chatgpt_readiness_timeout_*.png. "
        f"URL: {last_diag.get('url', '')}"
    )


def _open_fresh_page(model_key: str, conv_id: int) -> Page:
    ctx = _ensure_context(model_key)
    model = _cfg["models"][model_key]
    timeouts = model["timeouts"]
    nav_ms = timeouts["navigation_ms"]

    page = ctx.new_page()
    page.goto(model["new_chat_url"], timeout=nav_ms, wait_until="domcontentloaded")

    if model_key == "chatgpt":
        try:
            _wait_for_chatgpt_composer(
                page, model, nav_ms, headless_mode=_is_headless(model_key)
            )
        except TimeoutError:
            diag = _detect_chatgpt_interstitial(page)
            title_l = (diag.get("title", "") or "").lower()
            should_retry_headed = _is_headless(model_key) and (
                diag.get("hasChallenge")
                or "just a moment" in title_l
                or "checking your browser" in title_l
                or "cloudflare" in title_l
            )
            if not should_retry_headed:
                raise

            logger.warning(
                "[ChatGPT] Headless challenge detected; retrying this worker in headed mode."
            )
            setattr(_thread_local, "chatgpt_force_headed", True)
            _cleanup_thread()
            ctx = _ensure_context(model_key)
            page = ctx.new_page()
            page.goto(model["new_chat_url"], timeout=nav_ms, wait_until="domcontentloaded")
            _wait_for_chatgpt_composer(page, model, nav_ms, headless_mode=False)
    else:
        page.wait_for_selector(model["selectors"]["input"], timeout=nav_ms)

    # G2: Dismiss any initial popups/modals
    _dismiss_popups(page, model)

    _thread_local.active_page = page
    _thread_local.active_conv_id = conv_id
    logger.info(f"[{model['display_name']}] Fresh page opened for conv {conv_id}")
    return page


def _cleanup_thread():
    _close_active_page()
    if hasattr(_thread_local, "context") and _thread_local.context:
        try:
            _thread_local.context.close()
        except Exception:
            pass
        _thread_local.context = None
    if hasattr(_thread_local, "pw") and _thread_local.pw:
        try:
            _thread_local.pw.stop()
        except Exception:
            pass
        _thread_local.pw = None


def _shutdown_all():
    logger.info("Shutting down all model workers …")
    futures = []
    for executor in _model_executors.values():
        futures.append(executor.submit(_cleanup_thread))
    for f in futures:
        try:
            f.result(timeout=10)
        except Exception:
            pass
    for executor in _model_executors.values():
        executor.shutdown(wait=False)
    logger.info("All model workers shut down.")


atexit.register(_shutdown_all)


# ── Streaming detection ──────────────────────────────────────────────────────

def _wait_for_new_response(page: Page, model_cfg: dict, pre_count: int) -> str:
    sel = model_cfg["selectors"]
    timeouts = model_cfg["timeouts"]
    response_sel = sel["response_container"]
    streaming_sel = sel.get("streaming_indicator")
    poll_s = timeouts["streaming_poll_interval_s"]
    stable_s = timeouts["streaming_stable_threshold_s"]
    max_wait_s = timeouts.get("max_wait_s", 120.0)
    display = model_cfg.get("display_name", "unknown")

    started_at = time.monotonic()
    last_text = ""
    stable_since = time.monotonic()
    logged_waiting = False

    while True:
        elapsed = time.monotonic() - started_at
        if elapsed > max_wait_s:
            logger.warning(f"[{display}] Hit max timeout ({max_wait_s}s), returning partial text.")
            break

        elements = page.query_selector_all(response_sel)

        if len(elements) <= pre_count:
            if not logged_waiting and elapsed > 10:
                logger.warning(
                    f"[{display}] No response elements found after 10s "
                    f"(selector: {response_sel!r}, found: {len(elements)}, need: >{pre_count}). "
                    f"Page title: {page.title()}"
                )
                logged_waiting = True

            if elapsed > 15:
                try:
                    fallback_text = page.evaluate("""(preCount) => {
                        const candidates = [
                            ...document.querySelectorAll('message-content'),
                            ...document.querySelectorAll('model-response'),
                            ...document.querySelectorAll('.model-response-text'),
                            ...document.querySelectorAll('[data-message-author-role="assistant"]'),
                        ];
                        if (candidates.length <= preCount) return '';
                        return candidates[candidates.length - 1].innerText || '';
                    }""", pre_count)
                    if fallback_text and fallback_text.strip():
                        logger.info(f"[{display}] JS fallback found response text ({len(fallback_text)} chars)")
                        return fallback_text.strip()
                except Exception:
                    pass

            time.sleep(poll_s)
            continue

        current_text = elements[-1].inner_text()
        if current_text != last_text:
            last_text = current_text
            stable_since = time.monotonic()
        elif (time.monotonic() - stable_since) >= stable_s:
            if streaming_sel:
                if page.query_selector(streaming_sel) is None:
                    break
            else:
                break

        time.sleep(poll_s)

    return last_text.strip()


# ── G4: Send prompt with method selection ─────────────────────────────────────

def _send_prompt(page: Page, model_cfg: dict, prompt: str):
    sel = model_cfg["selectors"]
    timeouts = model_cfg["timeouts"]
    send_method = model_cfg.get("send_method", "click")
    display = model_cfg.get("display_name", "")

    _dismiss_popups(page, model_cfg)

    page.wait_for_selector(sel["input"], timeout=timeouts["navigation_ms"])
    input_el = page.query_selector(sel["input"])
    tag = input_el.evaluate("el => el.tagName.toLowerCase()")

    if tag in ("textarea", "input"):
        page.fill(sel["input"], prompt)
    else:
        # Contenteditable: ChatGPT needs execCommand; others keep keyboard typing.
        input_el.click()
        time.sleep(0.2)
        input_el.evaluate("el => { el.focus(); }")
        if display == "ChatGPT":
            page.keyboard.press("Meta+A")
            page.keyboard.press("Backspace")
            page.evaluate("(text) => document.execCommand('insertText', false, text)", prompt)
            time.sleep(0.3)
            got = input_el.inner_text().strip()
            if not got and prompt.strip():
                logger.warning(f"[{display}] Composer empty after execCommand; retrying")
                page.keyboard.press("Meta+A")
                page.keyboard.press("Backspace")
                page.evaluate("(text) => document.execCommand('insertText', false, text)", prompt)
                time.sleep(0.3)
        else:
            lines = prompt.split("\n")
            for i, line in enumerate(lines):
                if line:
                    page.keyboard.type(line, delay=10)
                if i < len(lines) - 1:
                    page.keyboard.press("Shift+Enter")
            time.sleep(0.3)

    if send_method == "enter":
        page.keyboard.press("Enter")
    elif send_method == "ctrl+enter":
        page.keyboard.press("Control+Enter")
    else:
        # Wait for send button to become enabled (up to 3s) so click registers
        send_btn = None
        try:
            send_btn = page.wait_for_selector(sel["send_button"], timeout=5000)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                disabled = send_btn.get_attribute("aria-disabled") == "true" or send_btn.get_attribute("disabled") is not None
                if not disabled:
                    break
                time.sleep(0.2)
                send_btn = page.query_selector(sel["send_button"])
                if not send_btn:
                    break
            if send_btn and send_btn.get_attribute("aria-disabled") != "true" and send_btn.get_attribute("disabled") is None:
                send_btn.click()
            else:
                logger.warning("Send button still disabled, falling back to Ctrl+Enter")
                page.keyboard.press("Control+Enter")
        except Exception:
            logger.warning("Send button not found, falling back to Ctrl+Enter")
            page.keyboard.press("Control+Enter")


# ── Core query logic ─────────────────────────────────────────────────────────

def _query_model(model_key: str, prompt: str, conv_id: int) -> str:
    model = _cfg["models"][model_key]
    sel = model["selectors"]
    display = model["display_name"]

    current_conv = getattr(_thread_local, "active_conv_id", None)
    current_page = getattr(_thread_local, "active_page", None)
    reuse = (
        current_conv == conv_id
        and current_page is not None
        and _is_page_alive(current_page)
    )

    if reuse:
        page = current_page
        pre_count = len(page.query_selector_all(sel["response_container"]))
        logger.info(f"[{display}] Reusing page (conv {conv_id}, {pre_count} prior responses)")
    else:
        _close_active_page()
        page = _open_fresh_page(model_key, conv_id)
        pre_count = 0

    try:
        _send_prompt(page, model, prompt)
        response = _wait_for_new_response(page, model, pre_count)

        if not response:
            _save_screenshot(page, model_key, "empty_response")
            if model_key == "chatgpt":
                diag = _detect_chatgpt_interstitial(page)
                logger.warning(
                    f"[{display}] Empty response diagnostics: url={diag.get('url', '')}, "
                    f"hasComposer={diag.get('hasComposer')}, hasLogin={diag.get('hasLogin')}, "
                    f"hasChallenge={diag.get('hasChallenge')}"
                )
            raise RuntimeError(
                f"Empty response from {display}. "
                f"Check config.yaml selectors. Screenshot saved to screenshots/."
            )

        return response

    except RuntimeError:
        # Already screenshotted in the empty-response block above — just re-raise
        raise
    except Exception:
        # G1: Screenshot on unexpected failures (selector timeout, navigation, etc.)
        _save_screenshot(page, model_key, "error")
        if model_key == "chatgpt":
            diag = _detect_chatgpt_interstitial(page)
            logger.warning(
                f"[{display}] ChatGPT failure diagnostics: url={diag.get('url', '')}, "
                f"title={diag.get('title', '')}, hasComposer={diag.get('hasComposer')}, "
                f"hasLogin={diag.get('hasLogin')}, hasChallenge={diag.get('hasChallenge')}"
            )
        raise


# ── Retry wrapper ────────────────────────────────────────────────────────────

def query_with_retry(model_key: str, prompt: str, conv_id: int) -> dict:
    display = _cfg["models"][model_key]["display_name"]
    delay = RETRY["base_delay_s"]

    for attempt in range(1, RETRY["max_attempts"] + 1):
        t0 = time.monotonic()
        try:
            logger.info(f"[{display}] Attempt {attempt}/{RETRY['max_attempts']}")
            content = _query_model(model_key, prompt, conv_id)
            latency = int((time.monotonic() - t0) * 1000)

            log_health(display, success=True, latency_ms=latency)
            return {
                "platform": display,
                "content": content,
                "latency_ms": latency,
                "success": True,
            }

        except Exception as exc:
            latency = int((time.monotonic() - t0) * 1000)
            logger.warning(f"[{display}] Attempt {attempt} failed: {exc}")
            log_health(display, success=False, latency_ms=latency, error_msg=str(exc))
            _cleanup_thread()

            if attempt < RETRY["max_attempts"]:
                logger.info(f"[{display}] Retrying in {delay:.0f}s …")
                time.sleep(delay)
                delay *= RETRY["backoff_multiplier"]

    return {
        "platform": display,
        "content": (
            f"⚠️ {display} failed after {RETRY['max_attempts']} attempts. "
            f"Check screenshots/ folder for debug images, then verify "
            f"session cookies and selectors in config.yaml."
        ),
        "latency_ms": 0,
        "success": False,
    }


# ── G5: Session validation ───────────────────────────────────────────────────

def _validate_session(model_key: str) -> dict:
    """
    Open the model's URL and check if the input selector appears.
    B18 FIX: Uses a throwaway context (not the shared one) so validation
    doesn't create phantom conversations or interfere with active pages.
    """
    model = _cfg["models"][model_key]
    display = model["display_name"]

    try:
        state_file = PROJECT_DIR / model["state_file"]
        if not state_file.exists():
            return {"platform": display, "valid": False, "error": f"Session file missing: {state_file}"}

        user_data_dir = PROJECT_DIR / "chrome_profiles" / f"{model_key}_validate"
        user_data_dir.mkdir(parents=True, exist_ok=True)

        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(user_data_dir),
                channel="chrome",
                headless=_is_headless(model_key),
                viewport={"width": BROWSER_CFG["viewport"]["width"], "height": BROWSER_CFG["viewport"]["height"]},
                args=BROWSER_CFG.get("stealth_args", []),
                ignore_default_args=["--enable-automation"],
            )
            _load_session_cookies(ctx, state_file)
            page = ctx.new_page()
            try:
                page.goto(model["new_chat_url"], timeout=model["timeouts"]["navigation_ms"], wait_until="domcontentloaded")
                page.wait_for_selector(model["selectors"]["input"], timeout=15000)
                return {"platform": display, "valid": True, "error": ""}
            except Exception as exc:
                _save_screenshot(page, model_key, "session_check")
                return {"platform": display, "valid": False, "error": str(exc)}
            finally:
                page.close()
                ctx.close()
    except Exception as exc:
        return {"platform": display, "valid": False, "error": str(exc)}


def check_sessions(models: list[str] | None = None) -> dict[str, dict]:
    """Validate session cookies for all or specific models. Returns {display_name: result}."""
    if models is None:
        models = list(_cfg["models"].keys())

    results = {}
    futures = {}
    for key in models:
        executor = _model_executors[key]
        futures[executor.submit(_validate_session, key)] = key

    for future in as_completed(futures):
        result = future.result()
        results[result["platform"]] = result

    return results


# ── Public interface ─────────────────────────────────────────────────────────

def query_single(model_key: str, prompt: str, conv_id: int) -> dict:
    executor = _model_executors[model_key]
    future = executor.submit(query_with_retry, model_key, prompt, conv_id)
    return future.result()


def query_all(prompt: str, conv_id: int, models: list[str] | None = None) -> dict[str, dict]:
    if models is None:
        models = list(_cfg["models"].keys())

    futures = {}
    for key in models:
        executor = _model_executors[key]
        futures[executor.submit(query_with_retry, key, prompt, conv_id)] = key

    results = {}
    for future in as_completed(futures):
        result = future.result()
        results[result["platform"]] = result

    return results


def reset_conversation(model_key: str | None = None):
    keys = [model_key] if model_key else list(_cfg["models"].keys())
    for key in keys:
        executor = _model_executors[key]
        try:
            executor.submit(_close_active_page).result(timeout=10)
        except TimeoutError:
            logger.warning(f"reset_conversation timed out for {key} (worker busy)")
        except Exception as exc:
            logger.warning(f"reset_conversation error for {key}: {exc}")
