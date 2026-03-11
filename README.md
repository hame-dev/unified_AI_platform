# Unified AI Interface

Send one prompt to ChatGPT, Claude, and Gemini simultaneously. See all three
responses side by side. Multi-turn conversations work — follow-ups like
"explain that more simply" carry context because browser tabs stay open.

## Notice

- This project was created for testing and experimentation purposes.
- Licensed under the MIT License (free to use, modify, and distribute).

## Screenshots

### Main Interface

![Unified AI Interface - Screenshot 1](images/image1.png)

### Conversation View

![Unified AI Interface - Screenshot 2](images/image2.png)

## Quick Start

```bash
pip install streamlit playwright pyyaml
playwright install chromium

# Step 1: Log in to each platform (opens visible browser windows)
python capture_sessions.py

# Step 2: Launch the interface
streamlit run app.py
```

## Features

### Core
- **Three-column chat** — ChatGPT, Claude, Gemini side by side
- **Multi-turn conversations** — browser tabs persist between messages
- **Concurrent queries** — all models respond at the same time
- **SQLite history** — conversations are saved and searchable
- **JSON/CSV export** — download any conversation

### Operational (what makes it actually work)
- **Session validation** — sidebar button tests if your cookies are still valid
- **Startup preflight** — warns if session files are missing before you try to send
- **Screenshot on failure** — saved to `screenshots/` so you can see what the browser saw
- **Popup dismissal** — auto-clicks away upgrade nags, cookie banners, and modals
- **Stealth mode** — masks `navigator.webdriver` so platforms don't detect automation
- **Per-model send method** — click button, Enter, or Ctrl+Enter per platform
- **Enter key fallback** — if the send button selector breaks, falls back to Enter
- **Per-model retry** — if Claude fails but ChatGPT works, retry just Claude
- **Debug mode** — sidebar toggle to make the browser visible and watch it work
- **Health dashboard** — success rates and average latency per model
- **.gitignore** — session tokens are excluded from version control

## File Structure

```
unified-ai/
├── config.yaml            # Selectors, timeouts, send methods, stealth args
├── db.py                  # SQLite: conversations, messages, health, export
├── scraper.py             # Playwright: persistent pages, retry, screenshots
├── app.py                 # Streamlit: 3-column UI, retry buttons, debug toggle
├── capture_sessions.py    # Interactive login helper
├── requirements.txt
├── .gitignore             # Protects session tokens
├── sessions/              # Saved cookies (auto-created, gitignored)
│   ├── chatgpt_state.json
│   ├── claude_state.json
│   └── gemini_state.json
└── screenshots/           # Failure debug images (auto-created, gitignored)
```

## When Things Break

Selectors WILL break when platforms update their UI. When a model stops working:

1. Check `screenshots/` — the failure screenshot shows what the browser saw
2. Open the platform manually in Chrome
3. Right-click the chat input → Inspect → find a stable CSS selector
4. Update `config.yaml` — no Python changes needed
5. Run the "Check sessions" button in the sidebar to verify cookies still work

## Architecture

```
User types prompt
    │
    ├── app.py saves to SQLite (user message × 3 platforms)
    │
    └── scraper.query_all(prompt, conv_id)
         │
         ├── chatgpt executor (dedicated thread)
         │   └── reuse page if same conv_id, else fresh page
         │       └── dismiss popups → type prompt → click/Enter → poll response
         │
         ├── claude executor (dedicated thread)
         │   └── same logic, platform-specific selectors
         │
         └── gemini executor (dedicated thread)
             └── same logic, platform-specific selectors

    All 3 run concurrently → results collected → saved to SQLite → displayed
```

Each model gets its own thread and its own persistent browser tab. Follow-up
messages reuse the tab, so the model sees the full conversation. New
conversations close old tabs and open fresh ones.
