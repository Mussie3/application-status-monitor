# application-status-monitor

A small, production-style monitoring agent that watches a logged-in web page
for state changes and pushes notifications to WhatsApp via Twilio.

It is built to handle the awkward middle ground that simple `curl` polling
cannot: JavaScript-rendered content, authenticated sessions, MFA, and pages
that lazy-load their data after the initial response. It runs continuously
as a macOS `launchd` service.

## How it works

1. `login.py` opens a real Chromium window with a persistent profile so you
   can log in interactively, including MFA, and saves the session cookies.
2. `monitor.py` runs in a loop. On each tick it reuses the persistent profile,
   navigates to `TARGET_URL`, waits for the page to settle, and parses the
   rendered body text with a configurable regex that yields `(id, status)`
   pairs.
3. The current set of pairs is diffed against the previously stored state.
   New items, status changes, and removals are turned into a WhatsApp message
   and sent through the Twilio REST API. State is persisted to `state.json`
   so the monitor can be killed and restarted without losing context.
4. An hourly heartbeat is sent so the channel does not go quiet on days when
   nothing changes — useful for catching silent breakage.
5. If `AUTH_MARKER` disappears from the page (session expired), the monitor
   sends a one-shot "session expired" message and pauses alerting until the
   next successful login.

## Use cases

The defaults assume something that looks like an application or order tracker
("ID: X ... Status: Y"), but anything that fits the regex shape works:

- order / shipment tracking pages behind a login
- internal ticket-tracking dashboards
- application status portals
- any authenticated dashboard where you would otherwise refresh the tab

## Configuration

Copy `.env.example` to `.env` and fill in:

| Variable | Purpose |
|---|---|
| `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN` | Twilio API credentials |
| `TWILIO_WHATSAPP_FROM` | sender (the Twilio sandbox number works) |
| `TWILIO_WHATSAPP_TO` | your own WhatsApp number, with country code |
| `TARGET_URL` | the page to monitor |
| `AUTH_MARKER` | text that only appears when logged in |
| `ITEM_REGEX` | regex with two capture groups: `(id, status)` |
| `LABEL` | friendly label used in WhatsApp messages |

Optional timing knobs (`CHECK_INTERVAL_MIN`, `HEARTBEAT_INTERVAL_MIN`, ...)
are listed in `.env.example`.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium

cp .env.example .env
# edit .env

python login.py     # log in once, MFA included
python monitor.py   # run in the foreground to verify it works
```

## Running it as a background service (macOS)

`com.example.application-status-monitor.plist` is a template `launchd` agent:

1. Replace every `/ABSOLUTE/PATH/TO/application-status-monitor` placeholder
   with the real path on your machine.
2. Copy the file to `~/Library/LaunchAgents/` (and rename to match a label
   you own, e.g. `com.yourname.application-status-monitor.plist`).
3. Load it: `launchctl load ~/Library/LaunchAgents/<file>.plist`.

`KeepAlive` is set, so launchd will restart the process if it crashes. Logs
are written to `stdout.log` / `stderr.log` next to the script.

## Security notes

- Credentials live only in `.env` and `cookies.json`, both git-ignored.
- The persistent browser profile (`chrome-profile/`) is also git-ignored.
- Twilio messages are truncated to 1500 chars to stay inside WhatsApp limits.
- The User-Agent is a desktop Chrome string. If the target site blocks
  obvious automation, this plus the `webdriver` init script is usually
  enough to get through; aggressive anti-bot measures will not be defeated.

## Stack

Python, Playwright (Chromium, persistent context), Twilio REST API, macOS
`launchd`. Single-file monitor, no framework, no daemon process beyond what
the OS already gives you.
