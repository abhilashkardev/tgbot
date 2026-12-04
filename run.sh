#!/usr/bin/env bash
set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [ -L "$SOURCE" ]; do
  DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
  SOURCE="$(readlink "$SOURCE")"
  case "$SOURCE" in
    /*) ;;
    *) SOURCE="$DIR/$SOURCE" ;;
  esac
done
PROJECT_DIR="$(cd -P "$(dirname "$SOURCE")" && pwd)"
cd "$PROJECT_DIR"

if [ ! -x "$PROJECT_DIR/venv/bin/python" ] || [ ! -f "$PROJECT_DIR/config.json" ]; then
  echo "[tbot] Setup incomplete. Running setup.sh first..."
  "$PROJECT_DIR/setup.sh"
fi

exec "$PROJECT_DIR/venv/bin/python" "$PROJECT_DIR/archiver.py" "$@"
