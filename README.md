# agent-desktop experiment: Teams and WeChat on macOS

Notes from trying [vercel-labs/agent-desktop](https://github.com/vercel-labs/agent-desktop) to drive two native chat
apps, Microsoft Teams and WeChat, on a Mac. Everything below was observed on this setup:

| | |
|---|---|
| OS | macOS 26 (Darwin 25.5), Apple Silicon |
| agent-desktop | 1.4.0, installed with npm (JSON envelope version 2.7) |
| Microsoft Teams | "new Teams" 26304.x, UI in an Edge WebView2 (157.x) |
| WeChat | 4.2.x for Mac (Qt-based) |

## Result in one table

| | Read UI | Navigate (open a chat) | Enter text | Press Send |
|---|---|---|---|---|
| **WeChat**, login screen | ✅ | n/a | n/a | ❌ background; ✅ `--headed mouse-click --xy` |
| **WeChat**, logged in | ✅ 60+ refs | ✅ background | ✅ background `set-value` | ✅ `--headed focus-window` + `--headed mouse-click --xy` |
| **Teams**, normal launch | ❌ window frame only | ❌ | ❌ | ❌ |
| **Teams**, launched with a11y flag | ✅ ~200 refs | ✅ background | ✅ `--headed type` only | ✅ background `click` |

A test message was sent end to end in both apps (to self-chats only).

## What agent-desktop is

- A CLI (and C library) that reads a desktop app's **OS accessibility tree** and prints it as JSON, with a ref for
  every actionable element. There is no model inside; your agent runs the observe, act, verify loop.
- No screenshots or pixel matching are needed: actions target refs like `@s8f3k2p9:e8`.
- Refs belong to the snapshot that produced them. A bare `@e8` is rejected; after the UI changes you get
  `STALE_REF` and must snapshot again.
- **Headless by default**: ref actions use accessibility actions (e.g. `AXPress`) without moving the pointer or
  stealing focus. `--headed` allows physical mouse and keyboard input, which moves the pointer and brings the app to
  the front.
- Every command prints one JSON envelope: `ok`, `data` or `error`, and `error.disposition.retry`
  (`safe` or `unsafe`). Only retry when it says `safe`.
- `agent-desktop mcp` serves every command as an MCP tool over stdio.
- The binary carries its own agent guides: `agent-desktop skills get desktop` and `agent-desktop skills get platform`.

## Setup

```bash
npm install -g agent-desktop     # npm may warn the postinstall script was skipped; the CLI still works
agent-desktop version
agent-desktop status             # permissions + supported surfaces
```

macOS needs **Accessibility** (to read and act) and **Screen Recording** (for `screenshot`) granted to the app that
launches the CLI, i.e. your terminal. In this setup both were already granted to the terminal, so no extra step was
needed. `agent-desktop permissions --guide` walks through the grant otherwise.

## Commands that were useful

```bash
agent-desktop list-apps
agent-desktop list-windows --app WeChat
agent-desktop snapshot --app "Microsoft Teams" --skeleton -i --compact   # cheap overview
agent-desktop snapshot --app WeChat -i --compact --include-bounds        # refs + screen positions
agent-desktop snapshot --window-id w-1546 -i --compact                   # one window when several match
agent-desktop snapshot --app "Microsoft Teams" -i --compact --max-depth 50 --timeout-ms 20000
agent-desktop find --app "Microsoft Teams" --role textfield --name "輸入訊息"   # includes current value
agent-desktop find --app "Microsoft Teams" --text "some message text"   # verify a message landed
agent-desktop click '@<snapshot>:e43'
echo -n "text" | agent-desktop set-value '@<snapshot>:e5' --stdin
echo -n "text" | agent-desktop --headed type '@<snapshot>:e1' --stdin
agent-desktop clear '@<snapshot>:e5'
agent-desktop --headed focus-window --window-id w-1546
agent-desktop --headed mouse-click --xy 1119,848
agent-desktop wait --window "Tim Wu" --app "Microsoft Teams" --timeout 10000
agent-desktop screenshot --window-id w-1546 shot.png
```

Gotchas with the CLI itself:

- `--max-depth` is capped at **50**.
- `get <ref>` takes no property argument (`get <ref> value` is rejected); `find` returns the value instead.
- When an app has more than one window or process with the same name, commands fail with `AMBIGUOUS_TARGET` and
  list candidates. Use `--window-id` from `list-windows`.
- `find --name` matches substrings. In Teams, `--name 傳送` matched both the Send button and a pinned-message banner
  whose text contained 傳送. Check `path` (the real one sits in toolbar `新訊息動作`) before clicking.
- `mouse-click --xy` is in absolute screen points. It hits **whatever window is on top** at that point, so bring the
  target window forward with `--headed focus-window` first.

## Microsoft Teams

### Problem: the chat UI is invisible

With a normal launch, a snapshot of Teams returns only the window frame (Close, Minimize, Full Screen) and an empty
`… - 網頁內容` group. Teams renders everything inside an **Edge WebView2** in a separate process
(`Microsoft Teams WebView`), and Chromium only builds its accessibility tree when it believes an assistive
technology is present. agent-desktop's verbose log showed `activation: attempted: false` for it.

Setting `AXManualAccessibility` / `AXEnhancedUserInterface` on the Teams and WebView processes (the trick that works
for Electron apps, see `scripts/ax-manual-accessibility.swift`) is **rejected** by this WebView2: error `-25205`
(attribute unsupported).

### Fix: force renderer accessibility at launch

Quit Teams completely, then:

```bash
open -a "Microsoft Teams" --env WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--force-renderer-accessibility
```

or run `scripts/launch-teams-a11y.sh`. After that the snapshot shows a `webarea` with about **200 refs**: app bar
(活動, 聊天, 行事曆 …), search, chat filters, every chat as a `treeitem` with presence status, teams and channels,
the message list and the compose box.

The flag only lives as long as that Teams process. A normal relaunch (login item, Dock) turns it off again.

Alternative not tried: `agent-desktop launch --cdp` starts a Chromium-based app with a DevTools port so a CDP client
can drive the web content. The port has no authentication, so any local process can control the app while it's open.

### What works once the flag is on

- **Navigate, background:** `click` on a chat `treeitem` (e.g. `聊天 Tim Wu (您)`) opens it. Delivery is
  `semantic_api`, verified by the window title changing.
- **Enter text, background: ❌.** The compose box (`textfield` named `輸入訊息`) is a rich-text editor. `type` and
  `set-value` both report "Post-action state does not match the requested change" and the value stays as the
  placeholder.
- **Enter text, headed: ✅.** `--headed focus-window` then `--headed type <ref> --stdin` sends real keystrokes; `find`
  shows the value afterwards.
- **Send, background: ✅.** `click` on the 傳送 button in toolbar `新訊息動作` (`delivered_verified`). The compose box
  returns to its placeholder and the message appears in `訊息清單` as
  `Tim Wu 已傳送 <text> 今天 …`.

## WeChat 4.x (Qt)

### Login screen

A snapshot shows 進入 WeChat, 切換賬號, 僅傳輸檔案, 網路Proxy設定 and the current user name. Buttons only expose
`SetFocus`, not a press, so:

- Background `click` fails with `POLICY_DENIED` (no semantic path, physical input not allowed).
- `--headed click <ref>` also fails, with `ACTION_FAILED … receives_events (occluded by group)`. The "occluder" is
  WeChat's own full-window container: Qt reports it on hit-test instead of the button. A false positive.
- **Works:** take a snapshot with `--include-bounds`, compute the button centre, and
  `--headed mouse-click --xy x,y`.

### Logged in

Much richer: about 60 refs on the main window.

- Sidebar tabs (WeChat, 通訊錄, 收藏, 發現 …), search box (`SetValue`), the conversation list (`list` 對話), the open chat's
  message list (`list` 訊息) with each message's text, and the input box with id `chat_input_field`.
- Conversation rows support `Click` in the background. Pressing one **opens the chat in its own window** (like a
  double-click), so `--app WeChat` becomes ambiguous afterwards; use `--window-id`.
- **Enter text, background: ✅.** `set-value` on the input returns `delivered_verified`; `clear` empties it.
- **Send:** the 傳送 button only has `SetFocus`, so use `--headed focus-window --window-id <chat window>` then
  `--headed mouse-click --xy` on its centre from `--include-bounds`. Without bringing the window forward first, the
  click lands on whatever window covers that point and nothing is sent.
- Message bubbles carry the id `chat_bubble_item_view`, handy for verifying a sent message.

## Architecture in brief

agent-desktop has **no model inside** and makes no LLM calls. It is a deterministic Rust tool:

```
 caller (LLM agent, script, …)   ← decides what to do
   │ CLI: one JSON envelope per command │ MCP: `agent-desktop mcp` │ C library (crates/ffi)
   ▼
 src/            CLI, dispatch, JSON output
 crates/core     snapshot/tree walk, refs + RefMap storage (~/.agent-desktop), strict ref
                 re-identification, actionability checks, semantic vs physical delivery, wait, trace
   │ PlatformAdapter trait
   ▼
 crates/macos (AX API) │ crates/windows (UI Automation) │ crates/linux (AT-SPI)
```

An LLM is the usual caller because choosing what to click from a JSON tree takes judgment. But the observe, act,
verify loop lives entirely in the caller, so a plain program can drive it when the steps are known in advance.
That is the basis for the RPA design below.

## Design: RPA with an LLM-written "guide"

Goal: control a **fixed app** (e.g. a stock trading app) for **fixed functions** (e.g. `buy <symbol> <qty> <price>`)
without an LLM at runtime. An LLM explores the app once and writes a *guide*; a small runner replays the guide
deterministically.

```
 ONE-TIME (LLM + agent-desktop)                 RUNTIME (no LLM)
 ───────────────────────────────                ─────────────────────────────────────
 LLM explores the app:                          main system ── "buy 2330 x1000 @ limit 1050"
  snapshot / find / try steps                             │  HTTP / queue / CLI
  on a paper or simulated account                         ▼
        │                                       Runner (Python/Node, ~200 lines)
        ▼                                        loads guide → for each step:
 guide.yaml  ◄── human reviews & approves         find element → act → verify
 (element lookups + steps + checks)                       │ shells out to agent-desktop
                                                          ▼
                                                trading app
```

### Rule: store how to find elements, never refs

Refs (`@snap:e5`) belong to one snapshot and go stale. The guide stores **lookups** that
`agent-desktop find` can run fresh every time, most stable first:

1. `--native-id`: an ID the developer assigned (e.g. WeChat's `chat_input_field`). Survives language changes and redesigns best.
2. `--role` + `--name … --exact` (e.g. `button` named `買進`).
3. `--root <container>` when names repeat (cf. the two 傳送 matches in Teams).
4. Coordinates only as a last resort, and relative to the window, not the screen.

### Example guide

```yaml
app: "SomeTrader"
requires: { launch_flags: null, headed: false }    # learned during exploration
elements:
  symbol_box:   { role: textfield, native_id: "order_symbol" }
  qty_box:      { role: textfield, name: "數量", exact: true }
  price_box:    { role: textfield, name: "價格", exact: true }
  buy_button:   { role: button, name: "買進", exact: true }
  confirm_dlg:  { surface: sheet, role: button, name: "確認送出", exact: true }
  order_ok:     { text: "委託成功" }
actions:
  buy:
    params: [symbol, qty, price]
    steps:
      - precheck: { exists: buy_button }              # logged in, on the order screen
      - set_value: { target: symbol_box, value: "{symbol}" }
      - verify:    { target: symbol_box, value_equals: "{symbol}" }
      - set_value: { target: qty_box,    value: "{qty}" }
      - set_value: { target: price_box,  value: "{price}" }
      - click:     { target: buy_button }
      - wait:      { appears: confirm_dlg, timeout_ms: 5000 }
      - verify_dialog_shows: ["{symbol}", "{qty}", "{price}"]   # check before committing
      - click:     { target: confirm_dlg }
      - wait:      { appears: order_ok, timeout_ms: 10000 }
    on_unexpected: abort_and_alert                    # never improvise
```

At runtime the runner fills in the parameters. For each step it runs `agent-desktop find … --first` to get a fresh
ref, acts on it, and checks the result. `agent-desktop batch` alone is not enough: it runs a fixed list of commands,
and one command can't pass the ref it found to the next. The runner is also where the safety rules live.

### Risks and rules

- **Probe the app first.** Everything depends on how much of the app is visible to accessibility tools. Run
  `snapshot -i` on the order screen. Qt/native apps are usually fine (WeChat showed about 60 elements). WebView apps may
  need a launch flag (Teams). Custom-drawn apps (canvas, some Java or game-style engines) may show almost nothing,
  which leaves fragile coordinate clicking and possibly screen-text reading.
- **Never retry an order on its own.** `delivered_unverified` with `retry: unsafe` means the order may or may not have
  been placed. Check the order list or history before trying again, or you risk a double buy.
- **Check the confirmation screen** (symbol, quantity, price) before the final click. Add hard limits such as maximum
  quantity, maximum amount and an allowed symbol list, plus a dry-run mode that stops just before the commit.
- **When something unexpected happens, stop.** A pop-up, login expiry, market-closed notice or changed screen aborts and
  alerts. Optionally call the LLM then to diagnose the problem and propose a guide update for a person to approve.
  Never let it improvise live orders.
- **App updates break guides.** Rerun the exploration after updates, keep guides in version control, and run a daily
  dry run against a known screen to catch breakage early.
- **Login and 2FA** are handled by a person. The runner only checks that the app is logged in.
- **Background mode or `--headed`.** If the app's buttons don't accept a background press (like WeChat's), the runner
  needs `--headed`, so the app takes the foreground. Run it on a dedicated machine or session, e.g. an
  `agent-desktop sandbox` macOS VM, not on a work desktop.
- **Keep an audit trail.** Run with `--trace` and keep a screenshot of the confirmation screen for every order.
- **Prefer an official broker API** if one exists; driving the app's screens makes sense when the app is the only way in.

### Prototype runner

A working prototype of this design is in the repo, tested end to end against a mock trading app:

| Path | What |
|---|---|
| `runner/rpa_runner.py` | The runner. Python, run with `uv run` (PyYAML comes from the script's inline metadata). |
| `guides/mocktrader.yaml` | Guide for the mock app: `buy` and `read_orders` actions. |
| `mock-app/MockTrader.swift`, `mock-app/build.sh` | Fake native AppKit order-entry app: symbol, quantity, price, 買進, a 確認送出/取消 confirmation sheet, result label, order history, and a 模擬休市 checkbox to simulate a closed market. No network, no real orders. |

```bash
./mock-app/build.sh && open mock-app/build/MockTrader.app

uv run runner/rpa_runner.py guides/mocktrader.yaml buy symbol=2330 qty=1000 price=1050 --dry-run
uv run runner/rpa_runner.py guides/mocktrader.yaml buy symbol=2330 qty=1000 price=1050
uv run runner/rpa_runner.py guides/mocktrader.yaml read_orders

# or run the Guide Server for the main control system (see below)
uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 127.0.0.1:8765
```

Output is one JSON result: `ok`, `committed`, per-step timings and details, `error`
(`reason`, `detail`, `after_commit`) and `audit` (screenshot paths under `runs/`). The exit code is 0 or 1.

#### Guide Server

`--serve` starts the **Guide Server**: a small token-protected HTTP API that runs guide actions on behalf of your
main control system. It runs one job at a time, because there is one desktop.

| Endpoint | Does |
|---|---|
| `GET /actions` | Lists the guide's actions, their parameter rules and `requires_idempotency_key` |
| `POST /run` | Body `{"action": "buy", "params": {...}, "dry_run": false}`, plus an `Idempotency-Key` header (see below). Returns the run result: **200** ok, **422** run failed or was rejected, **409** busy or key in progress / outcome unknown, **400** key missing or malformed, **401** bad or missing token |
| `GET /runs/<key>` | Status of an idempotency key (`in_progress`, `completed`, `interrupted`) and its stored result |

Every request needs `Authorization: Bearer <token>`:

- The token comes from `$GUIDE_SERVER_TOKEN`, or else from `--token-file`
  (default `~/.config/guide-server/token`). If the file doesn't exist, the server creates it with a random token
  and owner-only permissions (`0600`).
- The server refuses to start if the token file is readable by other users or the token is shorter than 16
  characters. Tokens are compared in constant time and never logged.
- It binds to loopback only. A non-loopback address such as `0.0.0.0` is refused unless you pass `--allow-remote`,
  because plain HTTP would expose the token. Use that only behind a TLS proxy or an SSH tunnel.

```bash
uv run runner/rpa_runner.py guides/mocktrader.yaml --serve 127.0.0.1:8765
TOKEN=$(cat ~/.config/guide-server/token)
curl -s -H "Authorization: Bearer $TOKEN" 127.0.0.1:8765/actions
curl -s -H "Authorization: Bearer $TOKEN" -X POST 127.0.0.1:8765/run \
  -d '{"action":"buy","params":{"symbol":"2454","qty":"50","price":"1200"}}'
```

#### Idempotency keys

A trading request must never run twice just because the caller retried after a timeout or a dropped connection.
`POST /run` therefore takes an `Idempotency-Key` header: a value the caller picks per logical order, such as its own
order id or a UUID. It must be 1–255 printable ASCII characters with no spaces.

- **Required** for any action that has a `commit: true` step, unless `dry_run` is set (400 otherwise).
  `GET /actions` shows which actions need one. Read-only actions like `read_orders` don't.
- **First use:** the server records the key as `in_progress` together with a fingerprint (SHA-256) of the action,
  params and `dry_run`, then runs.
- **Same key, same request, finished:** the stored response is replayed with the same status and body and an
  `Idempotent-Replayed: true` header. The app is not touched.
- **Same key, different request:** 422 `idempotency_key_reused`.
- **Same key while it is still running:** 409 `in_progress`. Poll `GET /runs/<key>`.
- **Failed before the commit step:** the key is released and the body says so. Retrying with the same key is safe
  and runs again, e.g. after the market reopens.
- **Failed at or after the commit step:** stored like a success and replayed, because the outcome may be
  irreversible.
- **Server stopped mid-run:** the key stays `in_progress` under a dead server instance. After a restart it reports
  409 `outcome_unknown` (and `interrupted` from `GET /runs/<key>`) and is **never re-run automatically**. A person
  checks the app (e.g. `read_orders`), then clears it:
  `uv run runner/rpa_runner.py guides/mocktrader.yaml --forget-key <key>`.

Keys live in SQLite at `--idem-db` (default `~/.local/state/guide-server/idempotency.sqlite3`, created `0600`), so they
survive restarts. Completed keys are purged after `--idem-ttl-days` (default 30).

```bash
curl -s -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: order-20261210-0001" \
  -X POST 127.0.0.1:8765/run -d '{"action":"buy","params":{"symbol":"2454","qty":"50","price":"1200"}}'
curl -s -H "Authorization: Bearer $TOKEN" 127.0.0.1:8765/runs/order-20261210-0001
```

**Guide step types:** `precheck` (`exists` / `absent`), `set_value`, `verify` (`value_equals` / `value_contains`),
`click`, `wait` (`appears` / `gone`, with `timeout_ms` and `fail_if`), `verify_dialog_shows`, `read`. Mark the
irreversible step with `commit: true`. `on_abort` lists `click_if_present` cleanup steps.
**Element lookup keys:** `role`, `name`, `native_id`, `text`, `value`, `surface`, `exact`, `states`, `within`
(another element to search inside), `pick: first|last` (only when duplicates are expected; otherwise more than one
match aborts).

**What the runner enforces:**
- Parameter rules (`pattern`, `type`, `min`, `max`, `allowed`) and product limits (e.g. `qty × price ≤ 2,000,000`),
  checked before the app is touched.
- Every element is looked up fresh; zero or several matches abort instead of guessing.
- Every field is read back after it's set; the confirmation dialog's text is checked before the commit.
- `--dry-run` runs everything up to the `commit` step, takes a screenshot, then runs `on_abort`, which cancels the
  dialog.
- The commit step is never retried. Success has to be proven by the next `wait` (e.g. 委託成功 appears).
- An unexpected state, such as a `fail_if` element appearing, aborts the run. `on_abort` then cleans up, unless the
  commit step was attempted. `after_commit: true` means the commit click was at least attempted, even if it errored,
  so a person must check.
- `requires.headed: true` in a guide switches to physical input (`--headed`, and `type` instead of `set-value`).

**Test results** (macOS, agent-desktop 1.4.0, MockTrader, all headless):

| Test | Result |
|---|---|
| Bad params: qty over max, notional over limit, bad symbol, missing param, unknown action | Rejected before touching the app |
| `--dry-run` buy | All fields set and checked, dialog checked, commit skipped, 取消 clicked → app shows 已取消 |
| Real buy | 確認送出 `delivered_verified`, 委託成功 #1 seen, history `#1 買進 2330 x1000 @ 1050`. About 7 s end to end. |
| Market closed (模擬休市 on) | Aborted with `unexpected_state` (`closed_alert` appeared), cleanup clicked 好, nothing ordered |
| Guide Server | `GET /actions`, `POST /run` → order #2, over-limit request → 422 |
| Idempotency, with MockTrader | Key K1 → order placed; retry K1 → replayed (`Idempotent-Replayed: true`), order count unchanged; K1 with other params → 422 `idempotency_key_reused`; K2 while market closed → 422 and key released, retry K2 after reopening → order placed; second K3 while K3 running → 409 `in_progress`, K3 ran once |
| Idempotency, no GUI | No key on `buy` → 400; malformed key → 400; `read_orders` without key accepted; key left `in_progress` by a dead server → 409 `outcome_unknown`, `GET /runs` says `interrupted`; `--forget-key` clears it; DB and WAL files `0600` |
| Idempotency, failure paths (MockTrader) | Dry-run `buy` without a key → 200, commit skipped, 取消 clicked; server **SIGKILLed** while K5 sat at the confirm sheet → client connection dropped, sheet left open, no order; after restart K5 → 409 `outcome_unknown`, `GET /runs/K5` → `interrupted`; operator cancels the sheet, `--forget-key K5`, retry K5 → order placed once; commit click made to report an error *after* clicking (K6) → 422 with `after_commit: true`, no cleanup, one order, retry K6 replayed, no second order; commit click made to error *before* clicking (K7) → same 422, cleanup skipped so the sheet stays open for a person to check, no order, retry replayed |
| Guide Server auth | No header, wrong token, or `Basic` scheme → 401 with `WWW-Authenticate`; correct token → 200; `$GUIDE_SERVER_TOKEN` honoured; token file created `0600`; world-readable file, short token and `0.0.0.0` bind refused at startup; token absent from logs |

**Known limits of the prototype:** the Guide Server speaks plain HTTP (no TLS) and has a single shared token (no
per-client tokens or rotation); one app window assumed (no `--window-id`
selection yet); `wait` polls `find` every 300 ms; idempotency covers the Guide Server only (the one-shot CLI has no
key); the commit-click errors were injected with a test wrapper (MockTrader never fails a click by itself); after an error at the commit step the app may be left with a dialog open, by design, until a person checks it.

**Gotcha found while testing:** agent-desktop sees no app windows while the **screen is locked**
(`list-windows` shows `accessible: false` for every window, even Finder's). An unattended runner needs an unlocked
session, e.g. a dedicated machine or an `agent-desktop sandbox` VM. The same symptom (`WINDOW_NOT_FOUND`, windows listed with `visible: false`) appears when the app's window is on **another Space**; activating the app (`open -a MockTrader`) brings it back.

## Privacy

Snapshots contain everything the app shows: chat names, message text, presence, and in this test the full text of a
pinned message holding internal credentials. Treat snapshot, `find`, screenshot and trace output as sensitive. Keep it
out of logs, issues and uploads. The upstream README warns about this too.

## Files

- `runner/`, `guides/`, `mock-app/`: the RPA prototype, see [Prototype runner](#prototype-runner).

- `scripts/launch-teams-a11y.sh` starts Teams with WebView2 renderer accessibility forced on.
- `scripts/ax-manual-accessibility.swift` sets `AXManualAccessibility` / `AXEnhancedUserInterface` on given PIDs.
  Useful for Electron apps; it does **not** work for Teams' WebView2. Build with
  `swiftc -O scripts/ax-manual-accessibility.swift -o axon` and run `./axon <pid> …`.
