#!/usr/bin/env bash
set -euo pipefail
export PATH="/run/current-system/sw/bin:$HOME/.nix-profile/bin:/etc/profiles/per-user/$USER/bin:${PATH:-/usr/bin:/bin}"

# Ultra-fast path (<10ms) for global hotkeys: `./shutter.sh --command next|pause|resume|reload [--monitor KEY]`
if [ "${1:-}" = "--command" ] && [ -n "${2:-}" ]; then
  ACTION="$2"
  MONITOR="all"
  if [ "${3:-}" = "--monitor" ] && [ -n "${4:-}" ]; then
    MONITOR="$4"
  fi
  if [[ ! "$MONITOR" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
    echo "Invalid --monitor value: $MONITOR" >&2
    exit 2
  fi
  case "$ACTION" in
    next|pause|resume|reload)
      CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/shutter"
      mkdir -p "$CFG_DIR"
      NOW_NS="$(date +%s%N)"
      # Microseconds stay below JS Number.MAX_SAFE_INTEGER (2^53 - 1)
      NOW_US="$((NOW_NS / 1000))"
      TMP_CMD="$CFG_DIR/.command.json.$$"
      printf '{\n  "id": %s,\n  "action": "%s",\n  "monitor": "%s"\n}\n' "$NOW_US" "$ACTION" "$MONITOR" > "$TMP_CMD"
      mv -f "$TMP_CMD" "$CFG_DIR/command.json"
      TICK="$CFG_DIR/seq-${NOW_NS}.tick"
      : > "$TICK"
      for old in "$CFG_DIR"/seq-*.tick; do
        [ -e "$old" ] || continue
        [ "$old" = "$TICK" ] || rm -f "$old"
      done
      exit 0
      ;;
  esac
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ -x "$ROOT/.venv/bin/shutter" ]; then
  exec nix develop "$ROOT" --command uv run --frozen --offline --project "$ROOT" shutter "$@"
else
  exec nix develop "$ROOT" --command uv run --project "$ROOT" shutter "$@"
fi
