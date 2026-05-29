#!/usr/bin/env python3
"""One-shot helper: open a Chromium window so you can log into the target
site interactively (including any MFA), then save the session cookies and
persistent profile for the monitor to reuse. Run this once, and again
whenever the monitor reports that the session has expired.
"""

import json
import os
import time as _time
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
PROFILE_DIR = HERE / "chrome-profile"
COOKIES_FILE = HERE / "cookies.json"
ENV_FILE = HERE / ".env"
COOKIE_LIFETIME_SECONDS = 30 * 24 * 60 * 60


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_env_file(ENV_FILE)
URL = os.environ["TARGET_URL"]
AUTH_MARKER = os.environ.get("AUTH_MARKER", "Status:")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


def main() -> None:
    PROFILE_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--window-size=1280,900",
            ],
            user_agent=USER_AGENT,
            viewport={"width": 1280, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        page.goto(URL)
        print("\nChromium is open. Log into the target site (including any MFA).", flush=True)
        print(f"Auth detected once the page text contains: {AUTH_MARKER!r}\n", flush=True)

        deadline = _time.time() + 15 * 60
        detected = False
        while _time.time() < deadline:
            try:
                body_text = page.inner_text("body", timeout=2000)
                if AUTH_MARKER in body_text:
                    detected = True
                    break
            except Exception:
                pass
            _time.sleep(3)

        if detected:
            print("Login detected — dumping cookies with long expiry.", flush=True)
            raw_cookies = ctx.cookies()
            future_expiry = _time.time() + COOKIE_LIFETIME_SECONDS
            for c in raw_cookies:
                if "expires" not in c or c.get("expires", -1) <= 0:
                    c["expires"] = future_expiry
            COOKIES_FILE.write_text(json.dumps(raw_cookies, indent=2))
            print(f"Saved {len(raw_cookies)} cookies to {COOKIES_FILE}", flush=True)
        else:
            print("Timed out waiting for login (15 min).", flush=True)

        ctx.close()
        print(f"Session directory: {PROFILE_DIR}", flush=True)


if __name__ == "__main__":
    main()
