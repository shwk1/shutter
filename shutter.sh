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
  case "$ACTION" in
    next|pause|resume|reload)
      CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/shutter"
      mkdir -p "$CFG_DIR"
      NOW_NS="$(date +%s%N)"
      TMP_CMD="$CFG_DIR/.command.json.$$"
      printf '{\n  "id": %s,\n  "action": "%s",\n  "monitor": "%s"\n}\n' "$NOW_NS" "$ACTION" "$MONITOR" > "$TMP_CMD"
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
