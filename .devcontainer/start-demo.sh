#!/usr/bin/env bash
# Start the operator console of the demonstration lab and print its sign-in link.
#
# In GitHub Codespaces the console is opened under the forwarded address
# https://${CODESPACE_NAME}-8765.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}; labmux is told so with
# --public-url, which adds exactly that address to the console's allowed host names and origins (no
# proxy header is trusted). Outside Codespaces the console listens on http://127.0.0.1:8765 only.
#
# Started again while the console runs (each time you attach), it prints the link of the running
# console ('labmux console --print' reads demo/.labmux/console.json) instead of starting a second one.
#
# Assumed about Codespaces, not tried here (no Codespace was available; tests/test_web_public_url.py
# runs the console behind a local reverse proxy instead): the two variables above are set, port 8765
# is forwarded under that name, and a process started in the background from postAttachCommand keeps
# running after the command returns (setsid + nohup are used for that).
set -euo pipefail
cd "$(dirname "$0")/.."

CONFIG=demo/lab.yaml
PORT=8765
LOG=demo/console.log

if [ ! -f "$CONFIG" ]; then
  mkdir -p demo
  cp examples/demo/lab.yaml "$CONFIG"
fi

PUBLIC_URL=""
if [ -n "${CODESPACE_NAME:-}" ] && [ -n "${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN:-}" ]; then
  PUBLIC_URL="https://${CODESPACE_NAME}-${PORT}.${GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN}"
fi

show_link() {
  echo
  echo "labmux operator console - open this link to sign in (it carries your sign-in code; keep it to yourself):"
  echo
  echo "  $1"
  echo
  echo "Everything on this bench is simulated. Log: $LOG. Stop it with: pkill -INT -f 'labmux serve -c $CONFIG'"
  if [ -z "${ANTHROPIC_API_KEY:-}" ]; then
    echo "Note: ANTHROPIC_API_KEY is not set, so the console's chat is unavailable (set it as a Codespaces secret)."
  fi
}

if link=$(labmux console --print -c "$CONFIG" 2>/dev/null); then
  show_link "$link"
  exit 0
fi

args=(serve -c "$CONFIG" --port "$PORT")
if [ -n "$PUBLIC_URL" ]; then
  args+=(--public-url "$PUBLIC_URL")
fi
setsid nohup labmux "${args[@]}" >"$LOG" 2>&1 </dev/null &
pid=$!

for _ in $(seq 1 120); do
  if link=$(labmux console --print -c "$CONFIG" 2>/dev/null); then
    show_link "$link"
    exit 0
  fi
  if ! kill -0 "$pid" 2>/dev/null; then
    echo "The console did not start. The end of $LOG:" >&2
    tail -n 20 "$LOG" >&2
    exit 1
  fi
  sleep 0.5
done
echo "The console did not answer within 60 seconds; see $LOG." >&2
exit 1
