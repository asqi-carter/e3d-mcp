#!/usr/bin/env bash
# Run the live validation on the Emulate3D host for one commit.
#   bash ci/win-validate.sh <sha>
# Copies validate-win.ps1 and mcpcall.py (unique names) into $E3D_CI_DIR on $E3D_HOST, runs the
# driver over ssh, maps the last "RESULT_JSON:" line to the exit status and removes the copies.
# Exit: 0 all gates ok, 1 a gate failed, 2 no RESULT_JSON line (driver died / ssh failed), 64 usage.
# The ssh command line is parsed by cmd.exe on the Emulate3D host, so -File/-Sha/-McpCall values are NOT single-quoted
# (cmd.exe passes the quotes through literally); the values contain no spaces.
# E3D_MCP_TIMEOUT_S (a positive number of seconds), when set, is forwarded to the driver on the host, which passes it to
# mcpcall.py as --timeout (default 1800 s).
# Host values: E3D_HOST (ssh target) and E3D_CI_DIR (remote work dir) come from the environment. When either is
# unset, KEY=VALUE lines (not sourced; blanks and # comments ignored) are read from $E3D_CI_CONFIG if set, else from
# ci/local.env next to this script (untracked; see ci/local.env.example). Environment values win over the file.
# If either is still empty the script exits 2 before any ssh call. There is no tracked default.
# Test overrides: SSH_BIN, SCP_BIN.
set -u

SHA="${1:-}"
if ! [[ "$SHA" =~ ^[0-9a-fA-F]{7,40}$ ]]; then
  echo "usage: $0 <sha>" >&2
  exit 64
fi

TIMEOUT_PREFIX=""
if [ -n "${E3D_MCP_TIMEOUT_S:-}" ]; then
  if ! [[ "$E3D_MCP_TIMEOUT_S" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
    echo "win-validate: E3D_MCP_TIMEOUT_S must be a positive number of seconds" >&2
    exit 64
  fi
  # cmd.exe syntax; no space before && so the value carries no trailing blank
  TIMEOUT_PREFIX="set E3D_MCP_TIMEOUT_S=$E3D_MCP_TIMEOUT_S&& "
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

HOST="${E3D_HOST:-}"
RDIR="${E3D_CI_DIR:-}"
if [ -z "$HOST" ] || [ -z "$RDIR" ]; then
  CONFIG="${E3D_CI_CONFIG:-$HERE/local.env}"
  if [ -f "$CONFIG" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      line="${line%$'\r'}"
      line="${line#"${line%%[![:space:]]*}"}"
      case "$line" in ''|'#'*) continue ;; esac
      key="${line%%=*}"
      [ "$key" = "$line" ] && continue
      key="${key%"${key##*[![:space:]]}"}"
      val="${line#*=}"
      val="${val#"${val%%[![:space:]]*}"}"
      val="${val%"${val##*[![:space:]]}"}"
      case "$key" in
        E3D_HOST) [ -z "$HOST" ] && HOST="$val" ;;
        E3D_CI_DIR) [ -z "$RDIR" ] && RDIR="$val" ;;
      esac
    done <"$CONFIG"
  fi
fi
if [ -z "$HOST" ] || [ -z "$RDIR" ]; then
  echo "win-validate: set E3D_HOST and E3D_CI_DIR (env or ci/local.env, see ci/local.env.example)" >&2
  exit 2
fi

SSH="${SSH_BIN:-ssh}"
SCP="${SCP_BIN:-scp}"
TAG="$(date +%s)-$$"
R_PS1="$RDIR/validate-win-$TAG.ps1"
R_PY="$RDIR/mcpcall-$TAG.py"
OUT="$(mktemp)"

cleanup() {
  "$SSH" -o BatchMode=yes "$HOST" \
    "powershell -NoProfile -Command \"Remove-Item -Force -ErrorAction SilentlyContinue '$R_PS1','$R_PY'\"" \
    >/dev/null 2>&1 || true
  rm -f "$OUT"
}
trap cleanup EXIT

"$SSH" -o BatchMode=yes "$HOST" \
  "powershell -NoProfile -Command \"New-Item -ItemType Directory -Force '$RDIR' | Out-Null\"" || true
"$SCP" -q -o BatchMode=yes "$HERE/validate-win.ps1" "$HOST:$R_PS1" || true
"$SCP" -q -o BatchMode=yes "$HERE/mcpcall.py" "$HOST:$R_PY" || true

"$SSH" -o BatchMode=yes "$HOST" \
  "${TIMEOUT_PREFIX}powershell -NoProfile -ExecutionPolicy Bypass -File $R_PS1 -Sha $SHA -McpCall $R_PY" \
  2>&1 | tee "$OUT"

LINE="$(tr -d '\r' <"$OUT" | grep '^RESULT_JSON:' | tail -n 1 || true)"
if [ -z "$LINE" ]; then
  echo "win-validate: no RESULT_JSON line from the driver" >&2
  exit 2
fi

JSON="${LINE#RESULT_JSON:}"
OK="$(printf '%s' "$JSON" | python3 -c 'import json,sys; d=json.loads(sys.stdin.read()); print("true" if d.get("ok") is True else "false")' 2>/dev/null || true)"
case "$OK" in
  true)  echo "win-validate: PASS"; exit 0 ;;
  false) echo "win-validate: FAIL"; exit 1 ;;
  *)     echo "win-validate: unparseable RESULT_JSON" >&2; exit 2 ;;
esac
