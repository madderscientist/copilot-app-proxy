#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_EXECUTABLE:-}"
INDEX_URL="${PYTHON_INDEX_URL:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --python)
      PYTHON_BIN="$2"
      shift 2
      ;;
    --index-url)
      INDEX_URL="$2"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--python /path/to/python3.12] [--index-url https://...]" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$PYTHON_BIN" ]]; then
  for candidate in python3.14 python3.13 python3.12 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        PYTHON_BIN="$(command -v "$candidate")"
        break
      fi
    fi
  done
fi

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.12 or later is required. Install it (e.g. 'brew install python@3.12') or pass --python." >&2
  exit 1
fi

ARGS=(-m copilot_app_proxy.cli install)
if [[ -n "$INDEX_URL" ]]; then
  ARGS+=(--index-url "$INDEX_URL")
fi

cd "$SCRIPT_DIR"
exec "$PYTHON_BIN" "${ARGS[@]}"
