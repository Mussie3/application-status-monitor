#!/usr/bin/env python3
"""Monitor a logged-in web page for state changes and alert via Twilio WhatsApp.

Reuses a persistent Chromium profile seeded by login.py so the monitor can
operate against pages that require authentication. On each check the page
body is scanned with a configurable regex that yields (id, status) pairs.
A WhatsApp message is sent on any new id, any status change, and any
removal. An hourly heartbeat keeps the channel alive.
"""

import json
import os
import random
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import sync_playwright


def _int_env(key: str, default: int) -> int:
    raw = os.environ.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
LOG_FILE = HERE / "monitor.log"
ENV_FILE = HERE / ".env"
PROFILE_DIR = HERE / "chrome-profile"
COOKIES_FILE = HERE / "cookies.json"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36"
)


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

TWILIO_ACCOUNT_SID = os.environ["TWILIO_ACCOUNT_SID"]
TWILIO_AUTH_TOKEN = os.environ["TWILIO_AUTH_TOKEN"]
FROM_NUMBER = os.environ.get("TWILIO_WHATSAPP_FROM", "whatsapp:+14155238886")
TO_NUMBER = os.environ["TWILIO_WHATSAPP_TO"]

TARGET_URL = os.environ["TARGET_URL"]
AUTH_MARKER = os.environ.get("AUTH_MARKER", "Status:")
ITEM_REGEX = os.environ.get(
    "ITEM_REGEX",
    r"ID:\s*(\S+)[\s\S]*?Status:\s*([^\n\r]+)",
)
LABEL = os.environ.get("LABEL", "monitor")

CHECK_INTERVAL_BASE_SECONDS = _int_env("CHECK_INTERVAL_MIN", 10) * 60
CHECK_INTERVAL_JITTER_SECONDS = _int_env("CHECK_INTERVAL_JITTER_MIN", 2) * 60
HEARTBEAT_INTERVAL_SECONDS = _int_env("HEARTBEAT_INTERVAL_MIN", 60) * 60
PAGE_SETTLE_MS = _int_env("PAGE_SETTLE_MS", 8000)
NAV_TIMEOUT_MS = _int_env("NAV_TIMEOUT_MS", 60000)


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)
    try:
        with LOG_FILE.open("a") as f:
            f.write(line + "\n")
    except Exception:
        pass


def send_whatsapp(body: str) -> bool:
    try:
        resp = requests.post(
            f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json",
            auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
            data={"From": FROM_NUMBER, "To": TO_NUMBER, "Body": body[:1500]},
            timeout=30,
        )
        if resp.status_code >= 400:
            log(f"twilio send failed {resp.status_code}: {resp.text[:300]}")
            return False
        return True
    except Exception as e:
        log(f"twilio send exception: {e}")
        return False


COMPILED_ITEM_REGEX = re.compile(ITEM_REGEX)


def parse_items(page_text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for match in COMPILED_ITEM_REGEX.finditer(page_text):
        out[match.group(1)] = match.group(2).strip()
    return out


def clean_stale_locks() -> None:
    for name in ("SingletonCookie", "SingletonLock", "SingletonSocket"):
        try:
            (PROFILE_DIR / name).unlink()
        except FileNotFoundError:
            pass
        except Exception as e:
            log(f"lockfile cleanup {name}: {e}")


def open_browser(playwright):
    clean_stale_locks()
    ctx = playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=False,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-position=-10000,-10000",
            "--window-size=1280,900",
        ],
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 900},
        extra_http_headers={"Cache-Control": "no-cache"},
    )
    if COOKIES_FILE.exists():
        try:
            cookies = json.loads(COOKIES_FILE.read_text())
            ctx.add_cookies(cookies)
            log(f"loaded {len(cookies)} cookies from {COOKIES_FILE.name}")
        except Exception as e:
            log(f"cookie load failed: {e}")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    return ctx, page


def fetch_items(page) -> tuple[dict[str, str] | None, str]:
    if page.url.startswith(TARGET_URL):
        page.reload(wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
        log("page reloaded")
    else:
        page.goto(TARGET_URL, wait_until="networkidle", timeout=NAV_TIMEOUT_MS)
        log("page navigated")
    page.wait_for_timeout(PAGE_SETTLE_MS)
    text = page.inner_text("body")
    if AUTH_MARKER not in text:
        try:
            (HERE / "last_unauth_page.txt").write_text(text[:5000])
        except Exception:
            pass
        return None, text
    return parse_items(text), text


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            log("state file unreadable, starting fresh")
    return {"items": {}, "last_heartbeat": 0.0, "auth_alerted": False}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def diff_items(prev: dict[str, str], current: dict[str, str]) -> list[str]:
    changes: list[str] = []
    for iid, status in current.items():
        if iid not in prev:
            changes.append(f"NEW {iid}: {status}")
        elif prev[iid] != status:
            changes.append(f"CHANGE {iid}\n  was: {prev[iid]}\n  now: {status}")
    for iid, status in prev.items():
        if iid not in current:
            changes.append(f"REMOVED {iid} (was: {status})")
    return changes


def main() -> int:
    state = load_state()
    log(f"{LABEL} started; watching {TARGET_URL}")
    send_whatsapp(f"{LABEL} started {datetime.now():%Y-%m-%d %H:%M}")

    with sync_playwright() as p:
        ctx, page = open_browser(p)
        log("browser opened (persistent profile, off-screen)")
        try:
            while True:
                try:
                    items, _ = fetch_items(page)
                    if items is None:
                        log(f"auth required — '{AUTH_MARKER}' not found on page")
                        if not state.get("auth_alerted"):
                            send_whatsapp(
                                f"{LABEL}: session expired. "
                                "Re-run login.py to refresh the persistent profile."
                            )
                            state["auth_alerted"] = True
                    else:
                        if state.get("auth_alerted"):
                            send_whatsapp(f"{LABEL}: session restored.")
                        state["auth_alerted"] = False
                        prev = state.get("items", {})
                        changes = diff_items(prev, items) if prev else []
                        if changes:
                            lines = [
                                f"{LABEL} CHANGE {datetime.now():%Y-%m-%d %H:%M}",
                                "",
                            ]
                            lines.extend(changes)
                            lines.append("")
                            lines.append("Current:")
                            for iid, status in items.items():
                                lines.append(f"- {iid}: {status}")
                            log(f"{len(changes)} change(s) detected, sending alert")
                            if send_whatsapp("\n".join(lines)):
                                state["items"] = items
                        else:
                            log(f"no change ({len(items)} item(s))")
                            state["items"] = items
                except Exception as e:
                    log(f"check failed: {e}")
                    log(traceback.format_exc().strip())

                now = time.time()
                if state.get("items") and now - state.get("last_heartbeat", 0) >= HEARTBEAT_INTERVAL_SECONDS:
                    hb_lines = [
                        f"{LABEL} heartbeat {datetime.now():%Y-%m-%d %H:%M}",
                        "",
                    ]
                    for iid, status in state["items"].items():
                        hb_lines.append(f"- {iid}: {status}")
                    if send_whatsapp("\n".join(hb_lines)):
                        state["last_heartbeat"] = now
                        log("heartbeat sent")
                    else:
                        log("heartbeat send failed")

                save_state(state)
                sleep_for = CHECK_INTERVAL_BASE_SECONDS + random.uniform(
                    -CHECK_INTERVAL_JITTER_SECONDS, CHECK_INTERVAL_JITTER_SECONDS
                )
                log(f"sleeping {sleep_for/60:.1f} min until next check")
                time.sleep(sleep_for)
        finally:
            try:
                ctx.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main() or 0)
