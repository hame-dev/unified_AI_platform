"""
Interactive session capture utility.

Opens a visible browser (your real Chrome) for each AI platform.
Log in manually, then press Enter to save the session cookies for
headless automation.

Uses a persistent Chrome profile + stealth flags so Cloudflare
challenges don't loop forever.

Usage:
    python capture_sessions.py              # All three
    python capture_sessions.py chatgpt      # Just one
"""

import sys
from pathlib import Path

import yaml
from playwright.sync_api import sync_playwright

PROJECT_DIR = Path(__file__).parent.resolve()
_cfg = yaml.safe_load(PROJECT_DIR.joinpath("config.yaml").read_text())

BROWSER_CFG = _cfg.get("browser", {})
STEALTH_ARGS = BROWSER_CFG.get("stealth_args", [])
VIEWPORT = BROWSER_CFG.get("viewport", {"width": 1280, "height": 900})
PROFILES_DIR = PROJECT_DIR / "chrome_profiles"


def capture_session(model_key: str):
    model = _cfg["models"][model_key]
    display = model["display_name"]
    state_file = PROJECT_DIR / model["state_file"]
    state_file.parent.mkdir(parents=True, exist_ok=True)

    profile_dir = PROFILES_DIR / model_key
    profile_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'─' * 60}")
    print(f"  Capturing session for: {display}")
    print(f"  URL: {model['new_chat_url']}")
    print(f"  Output: {state_file}")
    print(f"{'─' * 60}")

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel="chrome",
            headless=False,
            viewport=VIEWPORT,
            args=STEALTH_ARGS,
            ignore_default_args=["--enable-automation"],
        )

        page = context.pages[0] if context.pages else context.new_page()
        page.goto(model["new_chat_url"], wait_until="domcontentloaded")

        print(f"\n  → A browser window has opened to {display}.")
        print(f"  → Please log in and ensure the chat interface is fully loaded.")
        print(f"  → Make sure you can see the message input box.")
        print(f"  → If a Cloudflare check appears, complete it — it should only ask once.")
        input(f"  → Press ENTER here once you are logged in … ")

        context.storage_state(path=str(state_file))
        context.close()

        print(f"  ✓ Session saved to {state_file}")


def main():
    targets = sys.argv[1:] if len(sys.argv) > 1 else list(_cfg["models"].keys())

    invalid = [t for t in targets if t not in _cfg["models"]]
    if invalid:
        print(f"Unknown model(s): {', '.join(invalid)}")
        print(f"Available: {', '.join(_cfg['models'].keys())}")
        sys.exit(1)

    for key in targets:
        capture_session(key)

    print(f"\n{'─' * 60}")
    print(f"  All sessions captured!")
    print(f"  Next: streamlit run app.py")
    print(f"{'─' * 60}\n")


if __name__ == "__main__":
    main()
