#!/usr/bin/env bash
set -euo pipefail
export PATH="/run/current-system/sw/bin:$HOME/.nix-profile/bin:/etc/profiles/per-user/${USER:-$(id -un)}/bin:${PATH:-/usr/bin:/bin}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Fast path (<10 ms) for global hotkeys:
#   ./shutter.sh --command next|pause|resume|reload [--monitor KEY]
ACTION=""
MONITOR="all"
FAST_PATH=1
if [ "$#" -gt 0 ]; then
  i=1
  while [ "$i" -le "$#" ]; do
    arg="${!i}"
    case "$arg" in
      --command)
        i=$((i + 1))
        if [ "$i" -gt "$#" ]; then FAST_PATH=0; break; fi
        ACTION="${!i}"
        ;;
      --command=*)
        ACTION="${arg#*=}"
        ;;
      --monitor)
        i=$((i + 1))
        if [ "$i" -gt "$#" ]; then FAST_PATH=0; break; fi
        MONITOR="${!i}"
        ;;
      --monitor=*)
        MONITOR="${arg#*=}"
        ;;
      *)
        FAST_PATH=0
        break
        ;;
    esac
    i=$((i + 1))
  done
else
  FAST_PATH=0
fi

if [ "$FAST_PATH" -eq 1 ] && [ -n "$ACTION" ]; then
  if [[ ! "$MONITOR" =~ ^[A-Za-z0-9_.:-]+$ ]]; then
    echo "Invalid --monitor value: $MONITOR" >&2
    exit 2
  fi
  case "$ACTION" in
    next|pause|resume|reload)
      CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/shutter"
      mkdir -p -m 700 "$CFG_DIR"
      # Persist global pause/resume into config.json (aligned with shutter.main)
      if [ "$MONITOR" = "all" ] && { [ "$ACTION" = "pause" ] || [ "$ACTION" = "resume" ]; }; then
        PY_BIN="$(command -v python3 || true)"
        if [ -z "$PY_BIN" ] && [ -x "$ROOT/.venv/bin/python" ]; then
          PY_BIN="$ROOT/.venv/bin/python"
        fi
        if [ -n "$PY_BIN" ]; then
          "$PY_BIN" - "$CFG_DIR/config.json" "$ACTION" <<'PYEOF'
import json, os, sys, tempfile
cfg_path, action = sys.argv[1], sys.argv[2]
data = {}
if os.path.isfile(cfg_path):
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, dict):
            sys.exit(0)
        data = loaded
    except (OSError, json.JSONDecodeError):
        sys.exit(0)
data.setdefault("version", 1)
data["paused"] = action == "pause"
fd, tmp = tempfile.mkstemp(prefix=".config.json.", dir=os.path.dirname(cfg_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, cfg_path)
except Exception:
    if os.path.exists(tmp):
        os.unlink(tmp)
    raise
PYEOF
        fi
      fi
      # Route directly to native shutterd when its socket is active; keep Plasma fallback intact.
      SHUTTER_SOCK="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/shutter.sock"
      if [ -S "$SHUTTER_SOCK" ]; then
        if command -v shutterd >/dev/null 2>&1; then
          if [ "$ACTION" = "reload" ]; then
            shutterd --socket "$SHUTTER_SOCK" reload && exit 0
          else
            shutterd --socket "$SHUTTER_SOCK" "$ACTION" --monitor "$MONITOR" && exit 0
          fi
        elif command -v python3 >/dev/null 2>&1; then
          if python3 - "$SHUTTER_SOCK" "$ACTION" "$MONITOR" <<'PYEOF'
import socket, sys
sock_path, action, mon = sys.argv[1], sys.argv[2], sys.argv[3]
wire = "reload\n" if action == "reload" else f"{action} {mon}\n"
try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        s.connect(sock_path)
        s.sendall(wire.encode("utf-8"))
        reply = s.makefile("rb").readline(4096).decode("utf-8", "replace").strip()
except OSError:
    sys.exit(1)
sys.exit(0 if (reply == "OK" or reply.startswith("OK ")) else 1)
PYEOF
          then
            exit 0
          fi
        fi
      fi
      NOW_NS="$(date +%s%N)"
      # Microseconds stay below JS Number.MAX_SAFE_INTEGER (2^53 - 1)
      NOW_US="$((NOW_NS / 1000))"
      TMP_CMD="$(mktemp "$CFG_DIR/.command.json.XXXXXX")"
      trap 'rm -f "${TMP_CMD:-}"' EXIT
      printf '{\n  "id": %s,\n  "action": "%s",\n  "monitor": "%s"\n}\n' "$NOW_US" "$ACTION" "$MONITOR" > "$TMP_CMD"
      mv -f "$TMP_CMD" "$CFG_DIR/command.json"
      TMP_CMD=""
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

if [ -x "$ROOT/.venv/bin/shutter" ]; then
  exec nix develop "$ROOT" --command uv run --frozen --offline --project "$ROOT" shutter "$@"
else
  exec nix develop "$ROOT" --command uv run --project "$ROOT" shutter "$@"
fi
