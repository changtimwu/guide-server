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

## Privacy

Snapshots contain everything the app shows: chat names, message text, presence, and in this test the full text of a
pinned message holding internal credentials. Treat snapshot, `find`, screenshot and trace output as sensitive. Keep it
out of logs, issues and uploads. The upstream README warns about this too.

## Files

- `scripts/launch-teams-a11y.sh` starts Teams with WebView2 renderer accessibility forced on.
- `scripts/ax-manual-accessibility.swift` sets `AXManualAccessibility` / `AXEnhancedUserInterface` on given PIDs.
  Useful for Electron apps; it does **not** work for Teams' WebView2. Build with
  `swiftc -O scripts/ax-manual-accessibility.swift -o axon` and run `./axon <pid> …`.
