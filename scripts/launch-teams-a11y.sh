#!/usr/bin/env bash
# Launch Microsoft Teams (new Teams, macOS) with Chromium renderer accessibility forced on,
# so agent-desktop can see the chat UI inside its Edge WebView2.
# Teams must be fully quit first; the flag only lasts for this Teams process.
set -euo pipefail

if pgrep -x MSTeams >/dev/null; then
  echo "Microsoft Teams is running. Quit it first (Cmd+Q), then rerun this script." >&2
  exit 1
fi

open -a "Microsoft Teams" --env WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS=--force-renderer-accessibility
for _ in $(seq 1 30); do
  if pgrep -lf "Teams WebView --embedded" | grep -q -- --force-renderer-accessibility; then
    echo "Teams WebView is running with --force-renderer-accessibility."
    exit 0
  fi
  sleep 2
done
echo "Warning: no Teams WebView process with the flag after 60s." >&2
exit 1
