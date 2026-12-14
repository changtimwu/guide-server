# Guide Server: deterministic RPA for desktop and web apps

The **Guide Server** lets a control system run fixed actions in a native desktop app or a web app, such as
`buy 2330 x1000 @ 1050` in a trading app, **without an LLM at runtime**.

- An LLM explores the app **once** and writes a **guide**: a YAML file that says how to find each control and which
  steps make up each action. It uses [vercel-labs/agent-desktop](https://github.com/vercel-labs/agent-desktop) for
  desktop apps and [vercel-labs/agent-browser](https://github.com/vercel-labs/agent-browser) for web apps.
- A person reviews and approves the guide.
- The Guide Server then replays it deterministically for every request. Each step finds the element fresh, acts on
  it, and checks the result.

**One server, two kinds of app:**

| App | Driver | How it is reached |
|---|---|---|
| 🖥️ **Native desktop app** (AppKit, Qt, Electron, WebView …) | `desktop` | The OS accessibility tree, through agent-desktop |
| 🌐 **Web app** | `browser` | Chrome, through agent-browser. Runs use a separate headless browser the server starts, logged in with **the login from the Chrome already open on your desktop** (`--import-login-from-chrome`, see [Using your existing Chrome](#using-your-existing-chrome)) or from a one-time manual login |

```
 ONE-TIME (LLM + agent-desktop/-browser)        RUNTIME (no LLM)
 ───────────────────────────────                ─────────────────────────────────────────────
 LLM explores the app:                          control system
  snapshot / find / trial runs                     │  POST /run  {"action":"buy", "params":{…}}
  on a paper or simulated account                  │  Authorization: Bearer …   Idempotency-Key: …
        │                                          ▼
        ▼                                       Guide Server  (runner/rpa_runner.py --serve)
 guides/<app>.yaml  ◄── human reviews            checks params and limits → for each step:
 (element lookups + steps + checks)              find element → act → verify
                                                   │  driver: agent-desktop  or  agent-browser
                                                   ▼
                                                desktop app (accessibility tree)  or  web page (Chrome)
```

The prototype is tested end to end against two mock trading apps in this repo: **MockTrader** (AppKit) and
**MockWebTrader** (one HTML page). Neither has a network backend or places real orders.

## Quick start

### Desktop app (MockTrader)

Needs: macOS, `agent-desktop` (`npm install -g agent-desktop`), [uv](https://docs.astral.sh/uv/) and Swift. The
terminal needs **Accessibility** permission, plus **Screen Recording** for audit screenshots.

```bash
./mock-app/build.sh && open mock-app/build/MockTrader.app

uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 127.0.0.1:8765
# Guide Server: serving MockTrader guide on http://127.0.0.1:8765  (POST /run, GET /actions)
# auth: Bearer token from ~/.config/guide-server/token
# idempotency store: ~/.local/state/guide-server/idempotency.sqlite3

TOKEN=$(cat ~/.config/guide-server/token)
curl -s -H "Authorization: Bearer $TOKEN" 127.0.0.1:8765/actions

# dry run: everything up to the final confirm click, then cancel (no key needed)
curl -s -H "Authorization: Bearer $TOKEN" -X POST 127.0.0.1:8765/run \
  -d '{"action":"buy","params":{"symbol":"2454","qty":"50","price":"1200"},"dry_run":true}'

# real order: an Idempotency-Key is required
curl -s -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: order-20261210-0001" -X POST 127.0.0.1:8765/run \
  -d '{"action":"buy","params":{"symbol":"2454","qty":"50","price":"1200"}}'
curl -s -H "Authorization: Bearer $TOKEN" 127.0.0.1:8765/runs/order-20261210-0001
```

To serve HTTPS instead, for example to another machine on the LAN, see [TLS](#tls).

The same runner also works as a one-shot CLI, which is handy while writing a guide. That mode has no idempotency
keys.

```bash
uv run runner/rpa_runner.py guides/mocktrader.yaml buy symbol=2330 qty=1000 price=1050 --dry-run
uv run runner/rpa_runner.py guides/mocktrader.yaml read_orders
```

### Web app (MockWebTrader)

Needs [uv](https://docs.astral.sh/uv/) and agent-browser. It runs headless, so it needs no Accessibility
permission and no unlocked screen.

```bash
npm install -g agent-browser          # or: brew install agent-browser
agent-browser install                 # downloads Chrome for Testing (first time only)

python3 -m http.server 8799 --bind 127.0.0.1 -d mock-web     # the mock page, in its own terminal

# log in once, in a browser window: type any 帳號, click 登入, then press Enter in the terminal
uv run runner/rpa_runner.py guides/mockwebtrader.yaml --login-browser
# … or, if you're already logged in to the site in your own Chrome (remote debugging on), copy that login:
# uv run runner/rpa_runner.py guides/mockwebtrader.yaml --import-login-from-chrome

uv run runner/rpa_runner.py guides/mockwebtrader.yaml --serve 127.0.0.1:8766

TOKEN=$(cat ~/.config/guide-server/token)
curl -s -H "Authorization: Bearer $TOKEN" -X POST 127.0.0.1:8766/run \
  -d '{"action":"buy","params":{"symbol":"2330","qty":"10","price":"100","order_type":"限價"},"dry_run":true}'
```

The API, token, idempotency keys and TLS are the same for both. See [Browser driver](#browser-driver) for how the
login is saved and replayed, and [Runbook: web logins](#runbook-web-logins) for day-to-day operation.

## API

| Endpoint | Does |
|---|---|
| `GET /actions` | Lists the app, the `driver`, the start page's `origin` (browser guides), and the guide's actions with their parameter rules and `requires_idempotency_key` |
| `POST /run` | Body `{"action": "buy", "params": {...}, "dry_run": false}`. Runs the action and returns the run result |
| `GET /runs/<key>` | Status of an idempotency key (`in_progress`, `completed` or `interrupted`) and its stored result. 404 if unknown |

Status codes from `POST /run`:

| Code | Meaning |
|---|---|
| 200 | Run succeeded |
| 422 | Run failed, or a parameter or limit was rejected (`error.reason` says which). Also `idempotency_key_reused` |
| 409 | Busy with another run; key `in_progress`; or `outcome_unknown` (see below) |
| 400 | Idempotency key missing or malformed |
| 401 | Missing or wrong bearer token (sent with `WWW-Authenticate: Bearer realm="guide-server"`) |

The run result is JSON with these fields:

- `ok`, `action`, `params`, `dry_run`, `started`.
- `steps`: per-step timing and details. A `read` step gives the value it read, e.g. `result_label='委託成功 #6'`.
- `committed` and `commit_attempted`.
- `error`: `reason`, `detail` and `after_commit`. `reason: auth_expired` means the app showed its login screen
  before anything was committed: log in again (below) and retry with the same key.
- `audit`: screenshot paths under `runs/`.

`after_commit: true` means the irreversible click was at least attempted, so **a person must check the app**. The
server runs one job at a time: there is one desktop, and one browser session per guide.

### Authentication

Every request needs `Authorization: Bearer <token>`.

- The token comes from `$GUIDE_SERVER_TOKEN`, or else from `--token-file` (default
  `~/.config/guide-server/token`).
- If the token file doesn't exist, the server creates it with a random token and owner-only permissions (`0600`).
- The server refuses to start if the token file is readable by other users or the token is shorter than 16
  characters.
- Tokens are compared in constant time and never logged.
- **"Readable by other users" on Windows.** Mode bits mean nothing there, so the server reads the file's access
  list instead. Only you, SYSTEM and Administrators may read the token file, the TLS key or a saved login. A file
  under your own profile (`C:\Users\<you>`) inherits exactly that and passes, and so does a folder the server
  creates itself (SYSTEM, Administrators and OWNER RIGHTS, owned by you). Anything else, such as Users or
  Everyone, is refused, with an `icacls` command to fix it.
- Without TLS it binds to loopback only. A non-loopback address such as `0.0.0.0` is refused, because plain HTTP
  would expose the token. You can override this with `--allow-remote`, but only behind a TLS proxy or an SSH tunnel.

### TLS

Pass a certificate and key to serve HTTPS. With TLS on, a non-loopback address is allowed.

```bash
# private CA + server cert (localhost, 127.0.0.1, ::1 + any extra names) + client cert; keys 0600
# (also runs in Windows Git Bash)
scripts/make-dev-certs.sh ~/.config/guide-server/tls DNS:trader-mac.local IP:192.168.1.20

TLS=~/.config/guide-server/tls
uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 0.0.0.0:8765 \
  --tls-cert $TLS/server.crt --tls-key $TLS/server.key
curl -s --cacert $TLS/ca.crt -H "Authorization: Bearer $TOKEN" https://trader-mac.local:8765/actions
```

- **TLS 1.2 or newer only.** Older clients fail the handshake.
- **Key permissions.** The server refuses to start if the key file is readable by other users, or if the
  certificate and key don't match.
- **Mutual TLS (optional).** `--tls-client-ca ca.crt` makes every client present a certificate signed by that CA,
  e.g. `curl --cert client.crt --key client.key`. The bearer token is still required on top.
- **Handshakes don't block the server.** They run in each connection's thread with a 30-second socket timeout, so
  a slow or silent client can't hold up other requests.
- **Bad connections are logged in one line.** Failed handshakes, such as an untrusted certificate or plain HTTP
  sent to the TLS port, are logged as `connection rejected: …`.
- **curl on Windows.** Git for Windows' curl (Schannel) insists on a revocation check, which the dev CA can't
  answer (exit 60, "the revocation status is unknown"). Add `--ssl-no-revoke`. `--cacert` still decides trust.
- **Your own CA.** `scripts/make-dev-certs.sh` makes a private CA for tests or a small LAN. Give clients `ca.crt`
  to trust. For anything wider, use certificates from your organisation's CA.

### Idempotency keys

A trading request must never run twice just because the caller retried after a timeout or a dropped connection.
So `POST /run` takes an `Idempotency-Key` header. Use one value per logical order, such as the caller's own order id
or a UUID. A key is 1–255 printable ASCII characters with no spaces.

| Situation | Response |
|---|---|
| Action has a `commit: true` step, not a dry run, no key | 400 `idempotency_key_required`. Read-only actions and dry runs don't need a key |
| First use | Recorded as `in_progress`, with a SHA-256 fingerprint of action, params and `dry_run`; then runs |
| Same key, same request, finished | Stored status and body replayed with `Idempotent-Replayed: true`. The app is not touched |
| Same key, different request | 422 `idempotency_key_reused` |
| Same key while still running | 409 `in_progress`. Poll `GET /runs/<key>` |
| Failed **before** the commit step | Key released (the body says so). Retrying with the same key is safe, e.g. after the market reopens |
| Failed **at or after** the commit step | Stored and replayed like a success. The outcome may be irreversible, so it is never re-run |
| Server stopped mid-run | After restart: 409 `outcome_unknown` (`interrupted` in `GET /runs/<key>`). **Never re-run automatically** |

Keys are stored in SQLite at `--idem-db` (default `~/.local/state/guide-server/idempotency.sqlite3`, created
`0600`), so they survive restarts. Completed keys are purged after `--idem-ttl-days` (default 30).

**Runbook for `outcome_unknown` or `after_commit: true`:**

1. Look at the app: is a dialog still open, and was the order placed? Use `read_orders` or check the history.
2. Close any leftover dialog.
3. Clear the key so the order can be resubmitted, or leave it so the key keeps blocking:

   ```bash
   uv run runner/rpa_runner.py guides/mocktrader.yaml --forget-key order-20261210-0001
   ```

### Server options

| Flag | Default | |
|---|---|---|
| `--serve HOST:PORT` | | Start the Guide Server |
| `--token-file PATH` | `~/.config/guide-server/token` | Overridden by `$GUIDE_SERVER_TOKEN` |
| `--tls-cert PATH` / `--tls-key PATH` | | Serve HTTPS (PEM; the key must be `0600`) |
| `--tls-client-ca PATH` | | Require client certificates signed by this CA (mTLS) |
| `--allow-remote` | off | Allow binding a non-loopback address over plain HTTP (behind a TLS proxy only) |
| `--idem-db PATH` | `~/.local/state/guide-server/idempotency.sqlite3` | Idempotency store |
| `--idem-ttl-days N` | 30 | Purge completed keys after N days |
| `--forget-key KEY` | | Delete one key record and exit |
| `--login-browser` | | Browser guides: open a browser window, wait while a person logs in, save the login, and exit |
| `--import-login-from-chrome` | | Browser guides: copy the site's login from your running Chrome (remote debugging on), save it, and exit |
| `--chrome-cdp PORT\|URL` | auto-detect | With `--import-login-from-chrome`: the Chrome DevTools endpoint to attach to |
| `--audit-dir DIR` / `--no-audit` | `runs/` | Screenshots of the confirmation and abort screens |
| `--trace PATH` | | agent-desktop trace (JSONL) |

## Drivers

The runner core handles parameters, limits, steps, commit and abort rules, and idempotency. It never calls a UI
tool directly: it goes through a **driver**, chosen by the guide's `driver:` key.

| Driver | Status | Drives |
|---|---|---|
| `desktop` (default) | ✅ | Native apps through agent-desktop (OS accessibility tree) |
| `browser` | ✅ prototype ([#1](https://github.com/changtimwu/guide-server/issues/1)) | Web apps through agent-browser (Chrome) |

A driver implements a small interface (`runner/drivers/base.py`):

| Method | Does |
|---|---|
| `find(locator, within)` | Return every match right now |
| `click(match)` | Click it, and report whether the effect was verified |
| `set_value(match, value)` | Replace the element's value |
| `dialog_text(surfaces)` | Text of the open dialog, for `verify_dialog_shows` |
| `screenshot(path)` | Save an audit screenshot |
| `value_of(match)` | Current value or text, for `verify` and `read` |
| `answer_dialog(accept)` | Accept or dismiss a native JS dialog (browser only) |
| `current_url()` | The page URL, for web drivers |
| `close()` | Release the browser session when the server stops |

It declares which locator keys it understands. Every element in a guide is checked against that list when the
guide loads, so a guide using a key the driver doesn't support fails at startup, not in the middle of an order.

### Browser driver

A browser guide sets `driver: browser` and a `browser:` block. See `guides/mockwebtrader.yaml`, which drives the
mock web page in `mock-web/`:

```yaml
app: MockWebTrader
driver: browser
browser:
  start_url: "http://127.0.0.1:8799/"     # opened when the session has no page yet
  allowed_domains: ["127.0.0.1"]          # agent-browser --allowed-domains
  session: mockwebtrader                  # agent-browser --session (isolated cookies, storage and tabs)
  headed: false
  # state: ~/.config/guide-server/browser-state/mockwebtrader.json   # the saved login (this is the default)
logged_out_when: login_form               # an abort while this shows is reported as auth_expired
elements:
  symbol_box:     { testid: order-symbol }
  buy_button:     { role: button, name: "買進", exact: true }
  confirm_button: { surface: dialog, role: button, name: "確認送出", exact: true }
  closed_alert:   { surface: dialog, text: "目前休市" }
  any_js_dialog:  { surface: js_dialog }
```

```bash
python3 -m http.server 8799 --bind 127.0.0.1 -d mock-web       # the mock page
uv run runner/rpa_runner.py guides/mockwebtrader.yaml buy symbol=2330 qty=10 price=100 --dry-run
```

**Locator keys:**

- `role`, `name` (or `label`), `exact`
- `testid` (`data-testid`), `css`, `placeholder`
- `text`, `value`, `within`, `pick`
- `surface`:
  - `page` (default)
  - `dialog`: the open modal `<dialog>`
  - `js_dialog`: a native `alert()` / `confirm()` / `prompt()`

**How it finds elements.** agent-browser itself will silently pick one of several matches: `click <css>` takes
the first, and `find role … --name` matches substrings. So the driver never lets it choose:

- **Role / name lookups:** take a fresh `snapshot -i`, scoped with `-s` when a surface or `within` applies, and
  read the refs printed in **that** snapshot. The JSON `refs` map accumulates across snapshots, so it can't be
  used to list current elements.
- **CSS / test id lookups:** `get count` first. Several matches count as ambiguous and are never acted on. A
  single match that is hidden counts as absent, because `get count` also counts hidden elements.
- **Text-only locators** (`text`, `js_dialog`) are presence checks for `precheck`, `wait` and `fail_if`. Clicking
  one is a guide error.
- **Re-rendered pages.** Every step finds its element fresh, but a page can still replace it between the lookup
  and the action.
  - For a ref from the latest snapshot, agent-browser acts on the one element with the same role and name.
  - For an older ref, or when that fallback finds nothing, agent-browser does nothing and says so ("Unknown ref"
    or "Could not locate element"). The driver then looks the element up once more with the guide's locator and
    acts if exactly one matches.
  - Otherwise the run aborts with `dispatched: false`. On a commit step this tells the runner nothing was sent, so
    the run doesn't count as `after_commit`, cleanup runs, and the key is released.

**Native JS dialogs.** The driver runs with `--no-auto-dialog`. A native dialog blocks every read on the page, so
an unexpected `alert()` makes the run abort with `unexpected_state` instead of being clicked away.
When a native `confirm()` is part of the flow, the guide answers it with the `dialog: accept` step, which can be
the commit step (see `buy_native_confirm` in `guides/mockwebtrader.yaml`). The cleanup step
`dismiss_dialog_if_present` closes any native dialog left open after an abort.

**Login is a person's job.** Log in once, in a real browser window (or copy the login from your own Chrome, see
[Using your existing Chrome](#using-your-existing-chrome)):

```bash
uv run runner/rpa_runner.py guides/mockwebtrader.yaml --login-browser
# Log in to MockWebTrader in the browser window (http://127.0.0.1:8799/).
# Press Enter when you are logged in (q to cancel):
# saved to ~/.config/guide-server/browser-state/mockwebtrader.json (0600): 2 cookies, 1 origins;
# runs will replay 2 cookies and 1 origins within allowed_domains
```

- The window uses its own session (`<session>-login`) with **no** domain limit, so single sign-on and 2FA pages on
  other domains work. The helper won't save while `logged_out_when` is still on the page.
- The login is saved with `state save` to `browser.state` (file `0600`, folder `0700`, replaced atomically).
- agent-browser refuses `state load` / `--state` in a browser started with `--allowed-domains`, because loading
  replays every saved origin. So the driver replays the file itself, and **only for hosts inside
  `allowed_domains`**:
  - each cookie is set with its own HttpOnly, Secure, SameSite and expiry flags (agent-browser's file import drops
    HttpOnly, so it isn't used);
  - localStorage is set for each allowed origin.
- The browser starts on the first run, not when the server starts. The login is replayed into a new browser,
  and again whenever the file changes, so re-logging in while the server runs needs no restart.
- Runs never write the login back, so a run can't overwrite a good login. A login file readable by other users is
  refused (`auth_state_error`).
- If the guide's `logged_out_when` element is on screen when a run aborts before its commit step, the reason is
  `auth_expired` (422, key released).
- The server closes its browser when it stops (SIGTERM or Ctrl-C), after waiting for a run in progress to finish.
  The one-shot CLI closes it after its run.

A browser run needs no unlocked screen and no visible window, and an order on the mock page takes about 0.5 s,
compared with about 7 s through the desktop driver.

### Using your existing Chrome

Your everyday Chrome already holds your logins. The Guide Server can copy the guide site's login from it, so you
don't log in a second time:

```bash
# once: chrome://inspect/#remote-debugging → turn on remote debugging (click Allow if Chrome asks)
uv run runner/rpa_runner.py guides/mockwebtrader.yaml --import-login-from-chrome
# imported from Chrome to ~/.config/guide-server/browser-state/mockwebtrader.json (0600): 0 cookies, 1 origins;
# runs will replay 0 cookies and 1 origins within allowed_domains      (the mock page keeps its login in localStorage)
```

- It attaches to your Chrome with agent-browser (`--auto-connect`; `--chrome-cdp PORT|URL` names the DevTools
  endpoint instead), opens `start_url` in a **new tab**, and reads only what that page gets: its cookies, HttpOnly
  ones included, and its origin's localStorage. **Other sites, your other tabs and sessionStorage are never read.**
- It refuses to save while `logged_out_when` shows ("Chrome is not logged in to …"): log in there first.
- The file is written like `--login-browser` writes it (`0600`, folder `0700`, replaced atomically), and runs
  replay it the same way, in the server's own isolated browser. A running server picks it up on its next run.
- Afterwards the tab is closed and agent-browser detaches. Chrome keeps running, with your tabs as they were.
- While remote debugging is on, any program running as you can control that Chrome. Turn it off when you don't need
  it.

**Running inside your Chrome** instead, rather than copying the login, is possible with agent-browser but not
built in. It makes sense only for logins that can't be copied, such as ones kept in sessionStorage or tied to the
device. Tested with Chrome 158 and agent-browser 0.45:

- `--allowed-domains` is refused with `--auto-connect` ("WebRTC containment cannot be installed before existing
  page scripts run"), so a run inside your Chrome couldn't be limited to the guide's hosts by agent-browser.
- The browser would be shared: your clicks, other tabs and extensions can get in a run's way, and a native dialog
  in the run's tab blocks it until answered.

### Runbook: web logins

**First login.** Either:

- **Already logged in to the site in your Chrome?** Run `rpa_runner.py <guide> --import-login-from-chrome` (see
  [Using your existing Chrome](#using-your-existing-chrome)).
- **Otherwise**, on a machine with a display, run `rpa_runner.py <guide> --login-browser`, log in (including any
  2FA) and press Enter.

Both print where they saved the login and how many cookies and origins will be replayed.

- `warning: nothing in this login is within allowed_domains` means the site keeps its login on a host the guide
  doesn't allow. Find that host and add it to `allowed_domains`.
- The helper refuses to save while `logged_out_when` is still on screen. Fix the element if it also matches the
  logged-in page.

**Check it.** Dry-run an action. `"ok": true` with the confirmation screen in `runs/` means the login works.

**When the login expires**, runs fail with 422 `auth_expired` and the idempotency key is released. Nothing was
committed. Run `--login-browser` or `--import-login-from-chrome` again; the running server picks up the new file
on its next run, with no restart. Then retry with the **same** key.

**A server with no display.** Log in on another machine with the same guide and copy the file over, keeping it
private:

```bash
ssh server 'mkdir -p -m 700 ~/.config/guide-server/browser-state'
scp ~/.config/guide-server/browser-state/mockwebtrader.json server:.config/guide-server/browser-state/
ssh server 'chmod 600 ~/.config/guide-server/browser-state/mockwebtrader.json'
```

Some sites tie a login to the IP address or device, so that copy may be refused. Then log in on the server itself,
through a remote desktop session.

**Revoke it.** Log out in the app or the site's session list, if it has one, which ends the session on the server
side. Then delete the file and stop the Guide Server, which closes its browser. Deleting the file alone isn't
enough while the server runs, because its browser still holds the cookies.

**Treat the file as a password.** It is `0600` in a `0700` folder, outside the repo. Don't commit it, attach it
to issues or put it in backups that others can read. A login file readable by other users is refused with
`auth_state_error`.

## Writing a guide

A guide stores **how to find elements, never refs**. agent-desktop refs (`@snap:e5`) belong to one snapshot and go
stale, so the runner runs `agent-desktop find` with the guide's lookup before every step. Prefer lookups in this
order, most stable first:

1. `native_id`: an id the developer assigned, e.g. `order_symbol`. It survives language changes and redesigns.
2. `role` + `name` with `exact: true`, e.g. a `button` named `確認送出`.
3. `within: <other element>` when names repeat.
4. Coordinates only as a last resort, relative to the window.

Excerpt from `guides/mocktrader.yaml`:

```yaml
app: MockTrader
requires:
  headed: false            # every control accepted background (semantic) actions during exploration
elements:
  logged_in:      { native_id: login_status }
  symbol_box:     { role: textfield, native_id: order_symbol }
  buy_button:     { role: button, native_id: buy_button }
  confirm_button: { surface: sheet, role: button, name: "確認送出", exact: true }
  cancel_button:  { surface: sheet, role: button, name: "取消", exact: true }
  closed_alert:   { surface: sheet, text: "目前休市" }        # must never be silently ignored
  order_ok:       { native_id: order_result, text: "委託成功" }
actions:
  buy:
    params:
      - { name: symbol, pattern: "[0-9A-Z]{1,6}" }
      - { name: qty,    type: int,    min: 1, max: 5000 }
      - { name: price,  type: number, min: 0.01, max: 10000 }
    limits:
      - { name: notional, max_product: ["{qty}", "{price}"], max: 2000000 }
    steps:
      - precheck:  { exists: [logged_in, buy_button], absent: [confirm_button, closed_alert] }
      - set_value: { target: symbol_box, value: "{symbol}" }
      - verify:    { target: symbol_box, value_equals: "{symbol}" }
      # … quantity and price the same way …
      - click:     { target: buy_button }
      - wait:      { appears: confirm_button, timeout_ms: 5000, fail_if: [closed_alert] }
      - verify_dialog_shows: ["{symbol}", "數量 {qty}", "價格 {price}"]
      - click:     { target: confirm_button }
        commit: true                       # the irreversible step; dry runs stop here
      - wait:      { appears: order_ok, timeout_ms: 10000 }
      - read:      { target: result_label }
    on_abort:                              # leave the app neutral; never place anything
      - click_if_present: cancel_button
      - click_if_present: closed_ok
```

**Step types:**

| Step | Drivers | What it does |
|---|---|---|
| `precheck` | all | `exists` / `absent` |
| `set_value` | all | Sets a field. Uses `type` instead when the guide is headed, unless `requires.text_input: semantic` |
| `verify` | all | `value_equals` / `value_contains` / `value_matches` (a regex, searched) on an element |
| `verify: {url_matches}` | browser | The page URL matches a regex, e.g. still on the expected site before the commit |
| `click` | all | Clicks an element |
| `wait` | all | `appears` / `gone`, with `timeout_ms` and `fail_if`; polls `find` every 300 ms |
| `verify_dialog_shows` | all | Checks that the open dialog contains the given texts (sheet/alert, modal `<dialog>`, or native JS dialog) |
| `read` | all | Returns an element's value |
| `navigate` | browser | `start`, a URL, or a path relative to `start_url`. It is refused (`navigation_blocked`) if the URL is outside `allowed_domains` |
| `select` | all | `{target, value, by: label\|value}` picks an option of a list or dropdown by its text |
| `select` (item) | desktop | `{target: <item>, open?: <dropdown>}` selects an element found by its own lookup, e.g. a list item whose id is a chart number, through the list it is `within` or the dropdown to `open` first. The selection is read back |
| `check` | desktop | `{target, checked: yes\|no}` ticks or unticks a checkbox (twice is harmless) and reads it back |
| `press` | browser | `{key, target?}` presses a key such as `Enter` or `Control+a`, focusing `target` first |
| `dialog` | browser | `accept` or `dismiss` answers a native JS `alert()` / `confirm()` |

**Commit and cleanup:**

- Add `commit: true` to the **one** irreversible step. It can go on `click`, `dialog` or `press`.
- `on_abort` holds cleanup steps: `click_if_present: <element>`, and in browser guides
  `dismiss_dialog_if_present: true`.

**Guide versions.** Desktop guides need no `version`. Browser guides use `version: 2` with `driver: browser`.

### Guide reference

Top-level keys:

| Key | Drivers | Meaning |
|---|---|---|
| `version` | all | `2` for guides that use browser steps; omit for desktop guides |
| `app` | all | App name. The desktop driver finds the app by it; elsewhere it is a label |
| `driver` | all | `desktop` (default) or `browser` |
| `requires` | desktop | `headed: true` switches to physical input. `text_input: typed` (default) or `semantic`: how a headed guide enters text |
| `window` | desktop | Which of the app's windows to drive, chosen at the start of each run: `{native_id, title, contains}`, any of them. Zero or several matching windows abort the run. Lookups with a `surface` stay app-wide |
| `browser` | browser | Session settings, below |
| `logged_out_when` | all | An element that shows only when logged out. An abort before the commit step while it shows becomes `auth_expired` |
| `elements` | all | Named lookups, used by name in steps |
| `actions` | all | `<name>: {params, limits, steps, on_abort}` |

`browser:` keys:

| Key | Default | Meaning |
|---|---|---|
| `start_url` | required | Opened when the session has no page yet, and by `navigate: start`. Must be inside `allowed_domains` |
| `allowed_domains` | no limit | Hosts the browser may load (agent-browser `--allowed-domains`); `*.example.com` covers subdomains. Also limits which parts of the saved login are replayed. Always set it for real apps |
| `session` | app name | agent-browser `--session`: its own cookies, storage and tabs |
| `headed` | `false` | Show the browser window during runs |
| `state` | `~/.config/guide-server/browser-state/<session>.json` | The saved login file |

Parameters (`params:` entries): `name`, and any of `pattern` (full-match regex), `type: int|number`, `min`, `max`,
`allowed` (a list). Every parameter is required. Limits: `{name, max_product: ["{a}", "{b}"], max}`.

**Placeholders** `{name}` are filled in from the action's parameters, in steps and in element lookups, e.g.
`patient_item: { native_id: "{chart_no}", within: patient_list }`. A name starts with a letter, so regex counts
such as `{4}` in `NR[0-9]{4}` are left alone.

Lookup keys per driver:

| Key | desktop | browser | Meaning |
|---|---|---|---|
| `role`, `name`, `exact` | ✅ | ✅ | Accessibility role and name. Without `exact`, `name` matches a substring |
| `native_id` | ✅ | | An id the developer assigned (AX identifier) |
| `testid`, `css`, `placeholder` | | ✅ | `data-testid`, a CSS selector, a placeholder text |
| `label` | | ✅ | Same as `name` |
| `text`, `value` | ✅ | ✅ | Filter on the element's text or value. In the browser, an element with only `text` is a presence check |
| `states` | ✅ | | e.g. `[enabled]` |
| `window_id` | ✅ | | One window of the app, by its `list-windows` id (prefer the top-level `window:`) |
| `surface` | `window` (default), `sheet`, `alert`, `menu`, `popover`, … | `page` (default), `dialog`, `js_dialog` | Where to look |
| `within` | ✅ | ✅ (the outer element must use `css`, `testid` or `placeholder`) | Only inside another named element |
| `pick` | ✅ | ✅ | `first` or `last`, when duplicates are expected |

**Checked when the guide loads** (`runner/guide_schema.py`). Before the server starts, the checker reports every
problem at once:
- unknown keys or steps;
- a step or locator key the driver can't do;
- an element that doesn't exist;
- a `{placeholder}` that isn't one of the action's parameters, in a step or in an element the action uses;
- more than one `commit: true` per action;
- a bad regex or key name;
- a `start_url` or `navigate` URL outside `allowed_domains`;
- a `logged_out_when` that isn't an element, or an empty `browser.state`.

```
guides/bad.yaml: 3 problem(s):
  - element 'symbol_box': ['css'] not supported by the 'desktop' driver (allowed: [...])
  - action 'buy' step 2 (set_value): placeholder {sym} is not a parameter of 'buy'
  - action 'buy' step 8 (clik): unknown step (known: ['click', 'dialog', 'navigate', ...])
```

Use `pick` only when duplicates are expected; otherwise more than one match aborts the run.

`requires.headed: true` switches the runner to physical input. Some apps need it because their buttons don't accept
a background press (see WeChat below). The app then takes the foreground, so run it on a dedicated machine.
A headed guide types text as real keystrokes. Where that fails, as in a WPF text box ("lost focus before
physical input delivery"), `requires.text_input: semantic` sets the value through accessibility instead.

**Windows (UI Automation).** Measured with agent-desktop 1.4.0 on a WPF app ([#2](https://github.com/changtimwu/guide-server/issues/2)):
- Run the Guide Server from a terminal on the signed-in desktop. A process in session 0 (a service, SSH, some
  remote shells) sees no windows at all.
- A list or grid without its own Select action has its item clicked instead (a grid row: one of its cells).
- A drop-down opens only headed. Its choice is read back from the chosen item's `selected` state.
- A MessageBox is a modal child window of its owner, found in the owner's window scope by its standard ids
  (text `65535`, Yes `6`, No `7`). There is no `alert` surface. In headed mode the driver focuses a button in a
  child window, then clicks it in the background: a physical click there is swallowed.
- A label's text is its name. A grid reads as JSON rows: `[{"_row": id, <column header>: value, …}]`.
- `states: [enabled]` is checked as "not disabled": agent-desktop has no `enabled` state to filter on.
- On Windows the driver runs the agent-desktop exe from the npm package (subprocess can't start npm's `.cmd`
  shim) and reads its output as UTF-8.

**How to produce a guide:** have an LLM agent run `snapshot -i` and `find` on the target screens (using a paper or
simulated account) and try each step: agent-desktop for a desktop app, agent-browser for a web app. It writes the
YAML, a person reviews it, and you dry-run it. For web apps, ask it to prefer `data-testid` or role + name with
`exact: true`, to look for look-alike buttons (like 買進說明 next to 買進), and to note what the page shows when
logged out, for `logged_out_when`. After app updates, redo the exploration. Keep guides in version control, and run a daily dry run to catch breakage
early.

## What the runner enforces

- **Parameter rules** (`pattern`, `type`, `min`, `max`, `allowed`) and **product limits**, such as
  `qty × price ≤ 2,000,000`. They are checked before the app is touched.
- **Fresh lookups.** Every element is looked up again before each step. Zero or several matches abort instead of
  guessing.
- **Read-back checks.** Every field is read back after it is set. The confirmation dialog's text is checked before
  the commit.
- **Commit handling.** The commit step is never retried, and success must be proven by the next `wait`. Dry runs
  stop before it, take a screenshot and run `on_abort`.
- **Stop on the unexpected.** An unexpected state, such as a `fail_if` element appearing, aborts the run.
  - `on_abort` then cleans up, but only if the commit step was **not** attempted.
  - After an attempted commit, the app is left exactly as it is for a person to inspect.
  - The runner never improvises.
- **Audit trail.** Screenshots of the confirmation screen and of every abort are kept, plus an optional
  agent-desktop trace.

## Test results

**Runner core, no GUI:** `uv run --with pyyaml --with pytest pytest tests/` runs the runner against an in-memory
fake trading app driver, `tests/test_runner_core.py` (14 tests):
- real buy and dry run;
- parameter and limit guards;
- market-closed abort with cleanup;
- commit-click errors, before and after the click, and one the driver knows was never sent;
- guide load errors: unknown driver, unsupported locator key, bad `within`.

**Guide checker, no GUI:** `tests/test_guide_schema.py` (53 tests). The shipped guides and the nursing draft
are valid, every kind of problem is caught, and all problems are reported together.

**Desktop steps, no GUI:** `tests/test_desktop_steps.py` (40 tests), for
[#2](https://github.com/changtimwu/guide-server/issues/2):
- The draft `guides/drafts/nursingmock.yaml` runs against `FakeNursing`, an in-memory model of the WPF
  nursing-record mock (its AutomationIds, and its UI Automation tree as agent-desktop showed it on Windows in W2):
  - add a record with every field, also for the patient already selected (New clears the editor first);
  - a dry run saves nothing; bad parameters touch nothing;
  - a dropdown that shows something else, or a checkbox that didn't change, stops the run before Save;
  - a failed save counts as after the commit; an unknown patient is `element_missing`;
  - delete; a dry run answers No; a record of another patient has no row; a confirmation naming another record is
    answered No;
  - read a patient's records.
- The desktop driver's exact agent-desktop commands: the window is chosen once per run by id, title or a
  contained element; lookups with a surface stay app-wide; no or several matching windows abort with
  `dispatched: false`; `select`, `collapse`, `expand`, `check` / `uncheck` and `is --property`.
- What W2 found on Windows: a list or grid without Select has its item clicked (a grid row through a cell); a
  drop-down is never clicked instead; `enabled` is checked as not `disabled`; a label reads as its name and a grid
  as JSON rows; headed, a button in a child window is focused, then clicked in the background; `text_input`.

**Browser driver:** `tests/test_browser_driver.py` (39 tests) runs `mock-web/` in real headless Chrome through
agent-browser. It is skipped if agent-browser is not installed.
- Lookups: test id, role/name, substring match → ambiguous while `exact` → one, hidden element → absent, several
  CSS matches → not actionable.
- Reading back flag-shaped input such as `--json`.
- The modal dialog scope, a native `confirm()` as a surface that blocks every other lookup, and text-only
  locators as presence checks.
- The guide end to end: dry run, real buy, market closed (cleanup clicks 好), expired session, and a slow page
  is waited for.
- An unexpected `alert()` aborts; cleanup dismisses it, then cancels the modal the page opens next.
- Version 2 steps:
  - `select` reaches the order (市價 shows in the history), and an order type outside `allowed` is rejected;
  - the native `confirm()` flow: dry run dismisses it, real run accepts it as the commit;
  - that flow times out cleanly when the page shows its own modal instead;
  - `navigate` outside `allowed_domains` → `navigation_blocked`, while relative paths work;
  - `url_matches` mismatch → `verify_failed`;
  - `press Enter` submits a form.
- Saved login (each test in a new browser):
  - replayed for allowed hosts only; HttpOnly, SameSite and expiry kept; no cookie values in the result;
  - no saved login → `auth_expired`, nothing committed;
  - a login saved while the browser runs is picked up by the next run;
  - a login file readable by others → `auth_state_error`;
  - a closed browser gets the login again on the next run;
  - `--login-browser` (driven headless in the test) won't save until the login form is gone, saves `0600` in a
    `0700` folder, closes its window, and a run then works; `q` or end of input saves nothing.
- `--import-login-from-chrome`, against a separate Chrome for Testing with remote debugging that stands in for
  yours:
  - while that Chrome is logged out → nothing saved; its tab is closed and Chrome keeps running;
  - once logged in → only the site's cookie (HttpOnly and SameSite kept) and localStorage are saved, `0600`;
    another site's cookie in the same Chrome is never read; its other tabs are untouched; a dry run then works;
  - no Chrome listening → `chrome_attach_failed`, with a hint to turn on remote debugging.
- Re-rendering and decoys (with the mock's 每次輸入後重建表單 switch, which swaps in a new copy of the order form
  100 ms after typing stops):
  - an old ref is looked up again and acted on (`re-found after a re-render`);
  - a ref from the latest snapshot is redirected by agent-browser to the element with the same role and name;
  - a ref whose element is gone → `element_missing` with `dispatched: false`;
  - a whole buy on the re-rendering form succeeds;
  - the 買進 button without `exact` → `element_ambiguous` (it also matches 買進說明), and nothing is clicked.

**Guide Server end to end, web:** `tests/test_guide_server_web.py` (13 tests). It starts real server processes
with the browser guide and real headless Chrome; `tests/fault_serve.py` injects errors at the commit step. It is
the MockTrader table below, automated for the web app:

| Test | Result |
|---|---|
| Auth | No or wrong token → 401. `/actions` shows `driver: browser` and the `origin` |
| Guards | No key or a malformed key → 400. Over-limit, malformed or disallowed params → 422 before the page is touched; key released |
| Dry run | 200, commit skipped, 取消 clicked; no order |
| Idempotent replay | K1 → one order; retried K1 replayed with no new order; K1 with other params → 422 `idempotency_key_reused`; `GET /runs/K1` → `completed` |
| Concurrency (slow page) | The same key while it runs → 409 `in_progress`; another key → 409 busy, and released; one order in total |
| Market closed | 422 `unexpected_state`, key released; the retry after reopening places the order |
| Logged out | 422 `auth_expired`, key released; after a new login is saved, the retry places the order with no restart |
| Commit step errors after the click¹ | 422 `after_commit: true`, no cleanup, one order; the retry is replayed |
| Commit step errors before the click¹ | Same 422; dialog left open for a person; no order; the retry is replayed |
| Server killed (SIGKILL) at the commit step | Dialog stays open, no order. After a restart: 409 `outcome_unknown` and `interrupted`; `--forget-key` and a retry place exactly one order |
| HTTPS | Plain HTTP to the TLS port fails; HTTPS order placed |
| mTLS | No client certificate → refused; with one → order placed |
| Shutdown | SIGTERM closes the server's browser session; the token isn't in the log |

All 159 tests pass on macOS, in about 75 s per run. On Windows, the macOS-only tests are skipped.

**MockTrader:** run on macOS 26 with agent-desktop 1.4.0. All runs were headless. The whole table below was
rerun after the driver refactor, with the same results.

| Test | Result |
|---|---|
| Bad params: qty over max, notional over limit, bad symbol, missing param, unknown action | Rejected before touching the app |
| Dry-run `buy` (CLI and HTTP, no key) | Fields set and checked, dialog checked, commit skipped, 取消 clicked → app shows 已取消 |
| Real buy | 確認送出 `delivered_verified`, 委託成功 seen, order in history. About 7 s end to end |
| Market closed (模擬休市 on) | `unexpected_state` abort (`closed_alert` appeared); cleanup clicked 好; nothing ordered |
| Server basics | `GET /actions`; `POST /run` → order placed; over-limit request → 422 |
| Auth | No header, wrong token or `Basic` scheme → 401; correct token → 200. `$GUIDE_SERVER_TOKEN` honoured. Token file created `0600`. World-readable file, short token and `0.0.0.0` bind refused at startup. Token absent from logs |
| Idempotent replay | K1 → order placed; retried K1 replayed (`Idempotent-Replayed: true`), order count unchanged; K1 with other params → 422 `idempotency_key_reused` |
| Concurrent same key | Second K3 while K3 was running → 409 `in_progress`; K3 ran once |
| Failure before commit | K2 while the market was closed → 422 and key released; retried K2 after reopening → order placed |
| Key validation | No key on `buy` → 400; malformed key → 400; `read_orders` without a key accepted; unknown key → 404 |
| Server killed mid-run | SIGKILL while K5 waited at the confirmation dialog. The client's connection dropped; the dialog stayed open; no order was placed. After restart, K5 → 409 `outcome_unknown` and `GET /runs/K5` → `interrupted`. After the operator cancelled the dialog and ran `--forget-key K5`, retrying K5 placed exactly one order |
| Commit click errors after clicking (K6)¹ | 422 with `after_commit: true`, no cleanup, one order placed; retried K6 replayed with no second order |
| Commit click errors before clicking (K7)¹ | Same 422; cleanup skipped so the dialog stays open for a person; no order placed; retry replayed |
| Storage | Idempotency DB and its WAL files are `0600` |
| TLS | HTTPS with a trusted CA → 200 (by IP and as `localhost`); wrong token over HTTPS → 401; untrusted CA → client verify error; plain HTTP to the TLS port → reset; TLS 1.1 client → refused; a silent client holding a connection doesn't delay other requests; `0.0.0.0` bind allowed with TLS, still refused without; world-readable key, cert without key, and mismatched cert/key → refused at startup; no TLS flags → plain HTTP as before; token absent from logs |
| mTLS | `--tls-client-ca`: no client certificate → `certificate required` alert; with client certificate → 200 |
| Orders over HTTPS | Dry-run `buy` (no key) → 200, commit skipped, 取消 clicked; real `buy` with key H1 → 委託成功, one order added; retried H1 → replayed, no new order; `GET /runs/H1` → `completed`; real `buy` over mTLS with a client certificate (key H2) → 委託成功, one order added |

¹ These errors were injected with a test wrapper (`tests/fault_serve.py` for the web tests), because neither mock
app fails a click by itself.

## Known limits

- A single shared token: no per-client tokens or rotation. TLS certificates are reloaded only on restart.
- Desktop guides find the app's window by app name, by the guide's `window` (id, title or a contained element),
  or by a fixed `window_id` per element.
- Saved web logins:
  - the file is plain JSON protected only by `0600` (agent-browser's `AGENT_BROWSER_ENCRYPTION_KEY` encryption
    isn't supported by the replay);
  - while replaying, cookie values are passed to agent-browser as command-line arguments, which on macOS only the
    same user and root can read;
  - sessionStorage is not replayed;
  - a site that keeps its login only in a server-side session tied to something else (e.g. the IP) may still
    need a fresh login.
- Idempotency covers the Guide Server only, not the one-shot CLI.
- After an error at the commit step, the app may be left with a dialog open. This is by design, until a person
  checks it.
- **The app must be visible to agent-desktop.**
  - While the **screen is locked**, every window reports `accessible: false`, even Finder's.
  - If the app's window is on **another Space**, the window shows `visible: false` and the run fails with
    `WINDOW_NOT_FOUND`. Activating the app (`open -a MockTrader`) fixes it.
  - Run unattended on a dedicated, unlocked machine or an `agent-desktop sandbox` VM.

## Before pointing it at a real trading app

- **Probe the app first.** Everything depends on how much of the app is visible to accessibility tools. Run
  `snapshot -i` on its order screen.
  - Qt and native apps are usually fine.
  - WebView apps may need a launch flag (see Teams below).
  - Custom-drawn apps (canvas, some Java or game engines) may expose almost nothing.
  - For a web app, run `agent-browser snapshot -i` on the order page. Controls drawn on a `<canvas>` are invisible
    to it, and look-alike buttons need `exact: true` or a test id.
- **For a web app, list every host it uses** (login, API, CDN) and put only those in `allowed_domains`. Check the
  site's terms on automation, and expect bot checks or CAPTCHAs to stop a run: the runner aborts and never solves
  them.
- **Prefer an official broker API** if one exists. Driving the app's screens makes sense when the app is the only
  way in.
- **Login and 2FA** stay with a person (`--login-browser` or `--import-login-from-chrome` for web apps). The guide
  only checks that the app is logged in, and `logged_out_when` turns a login screen into `auth_expired`.
- **When something unexpected happens, stop and alert.** An LLM may then diagnose the problem and propose a guide
  update for a person to approve. It must never place live orders itself.

## Background: agent-desktop

[agent-desktop](https://github.com/vercel-labs/agent-desktop) is a Rust CLI and C library. It reads a desktop app's
**OS accessibility tree** and prints it as JSON, with a ref for every actionable element. It contains no model and
makes no LLM calls; the caller runs the observe, act, verify loop. That is why a plain program like this runner can
drive it.

```
 caller (LLM agent, script, Guide Server …)
   │ CLI: one JSON envelope per command │ MCP: `agent-desktop mcp` │ C library (crates/ffi)
   ▼
 crates/core     snapshot/tree walk, refs, strict ref re-identification, actionability checks,
                 semantic vs physical delivery, wait, trace
   │ PlatformAdapter trait
   ▼
 crates/macos (AX API) │ crates/windows (UI Automation) │ crates/linux (AT-SPI)
```

- Refs are tied to a snapshot. A stale ref fails closed with `STALE_REF`, and several candidates give
  `AMBIGUOUS_TARGET`.
- **Headless by default.** Actions use accessibility calls such as `AXPress`, without moving the pointer or
  stealing focus. `--headed` allows physical mouse and keyboard input.
- Every response carries `error.disposition.retry` (`safe` or `unsafe`). Retry only when it says `safe`.
- **CLI gotchas:**
  - `--max-depth` is capped at 50.
  - `get <ref>` takes no property argument; `find` returns the value instead.
  - `find --name` matches substrings.
  - `mouse-click --xy` uses absolute screen points and hits whatever window is on top.

```bash
npm install -g agent-desktop && agent-desktop status      # permissions + supported surfaces
agent-desktop snapshot --app MockTrader -i --compact --include-bounds
agent-desktop find --app MockTrader --native-id order_symbol
```

## Background: agent-browser

[agent-browser](https://github.com/vercel-labs/agent-browser) (0.45 in these tests) is the same idea for web
pages: a CLI that drives Chrome over the DevTools protocol and prints the page's accessibility tree with a ref for
every interactive element. It also contains no model. A daemon keeps one browser per `--session`, so each CLI call
is quick.

What matters for a deterministic runner, and why the browser driver does more than call it:

- **It picks silently.** `click <css>` takes the first match and `find role … --name` matches substrings. The
  driver counts matches itself first (see [Browser driver](#browser-driver)).
- **Stale refs.** A ref from the latest snapshot is redirected to the element with the same role and name; an
  older ref fails with `Unknown ref`, and nothing is clicked.
- **Native dialogs block every read** until answered. With `--no-auto-dialog` they stay open, so the runner sees
  them instead of having them dismissed for it.
- `--allowed-domains` blocks other hosts, but can't be combined with `state load`, `--state` or `--profile`. That
  is why the driver replays saved logins itself.
- Changing a launch flag (`--headed`, `--allowed-domains`) on a running session restarts its browser.

```bash
npm install -g agent-browser && agent-browser install       # CLI + Chrome for Testing
agent-browser --session demo open http://127.0.0.1:8799/
agent-browser --session demo snapshot -i
agent-browser --session demo close
```

## Appendix: Teams and WeChat findings

The project started by checking whether agent-desktop can drive two real chat apps on this Mac. A test message was
sent end to end in each, to self-chats only.

| | Read UI | Open a chat | Enter text | Press Send |
|---|---|---|---|---|
| **Teams**, normal launch | ❌ window frame only | ❌ | ❌ | ❌ |
| **Teams**, a11y flag | ✅ ~200 refs | ✅ background | ✅ `--headed type` only | ✅ background `click` |
| **WeChat 4.x** (Qt) | ✅ 60+ refs | ✅ background | ✅ background `set-value` | ✅ `--headed focus-window` + `--headed mouse-click --xy` |

**Teams** (UI in an Edge WebView2) shows no accessibility tree unless it is launched with renderer accessibility
forced on:

```bash
open -a "Microsoft Teams" --env WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--force-renderer-accessibility
# or scripts/launch-teams-a11y.sh
```

- Setting `AXManualAccessibility` (the Electron trick, in `scripts/ax-manual-accessibility.swift`) is rejected with
  -25205.
- The compose box ignores background `type` and `set-value`; it needs `--headed type`.
- `find --name 傳送` also matches a pinned-message banner. The real Send button is in toolbar `新訊息動作`.

**WeChat**:

- Buttons only expose `SetFocus`. A `--headed` ref click fails a false "occluded by group" check.
- What works: `--headed focus-window`, then `--headed mouse-click --xy` at the button centre taken from
  `--include-bounds`.
- Clicking a conversation row opens it in its own window, so use `--window-id` afterwards.

## Privacy

Snapshots contain everything an app shows: chat names, message text, and in the Teams test a pinned message holding
internal credentials. Treat snapshot, `find`, screenshot and trace output as sensitive. Keep it out of logs, issues
and uploads.

## Files

| Path | What |
|---|---|
| `runner/rpa_runner.py` | The runner core and Guide Server. Python, run with `uv run`; PyYAML comes from the inline script metadata |
| `runner/drivers/` | `base.py`: driver interface, `Abort`, `Match`; `desktop.py`: the agent-desktop driver; `browser.py`: the agent-browser driver and saved-login replay |
| `guides/mockwebtrader.yaml`, `mock-web/index.html` | Browser guide and the mock web trading page it drives: login, order form with an order-type dropdown, a modal confirm, a decoy 買進說明 button, and test switches (kept across reloads) for market closed, native `confirm()`, slow response, surprise `alert()`, a form that re-renders itself, and session expiry |
| `tests/test_browser_driver.py` | Browser driver and guide tests in headless Chrome |
| `tests/test_guide_server_web.py`, `tests/fault_serve.py` | Guide Server end-to-end tests with the browser guide, and the launcher that injects commit-step faults |
| `runner/guide_schema.py`, `tests/test_guide_schema.py` | The load-time guide check, and its tests |
| `tests/test_runner_core.py` | Runner core tests with a fake driver (no GUI) |
| `guides/drafts/nursingmock.yaml`, `tests/test_desktop_steps.py` | Draft guide for the Windows WPF nursing-record mock ([#2](https://github.com/changtimwu/guide-server/issues/2)), and the tests that run it against an in-memory model of that app |
| `guides/mocktrader.yaml` | Guide for MockTrader: `buy` and `read_orders` |
| `mock-app/MockTrader.swift`, `mock-app/build.sh` | Mock AppKit order-entry app: symbol/qty/price, 買進, a 確認送出/取消 confirmation sheet, result label, history, and a 模擬休市 checkbox |
| `scripts/make-dev-certs.sh` | Makes a private CA, a Guide Server certificate and a client certificate for TLS / mTLS |
| `scripts/launch-teams-a11y.sh` | Starts Teams with WebView2 renderer accessibility |
| `scripts/ax-manual-accessibility.swift` | Sets `AXManualAccessibility` on given PIDs. Works for Electron apps, not Teams' WebView2 |
