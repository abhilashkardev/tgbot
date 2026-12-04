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

IS_TERMUX=0
if [ -n "${TERMUX_VERSION:-}" ] || [[ "${PREFIX:-}" == *"com.termux"* ]]; then
  IS_TERMUX=1
fi

NON_INTERACTIVE=0
ACCEPT_TERMS=0
for arg in "$@"; do
  case "$arg" in
    -y|--non-interactive) NON_INTERACTIVE=1 ;;
    --accept-terms) ACCEPT_TERMS=1 ;;
  esac
done

terms_already_accepted() {
  [ -f "$PROJECT_DIR/config.json" ] && grep -Eq '"terms_accepted"[[:space:]]*:[[:space:]]*true' "$PROJECT_DIR/config.json"
}

check_terms_early() {
  if terms_already_accepted; then
    ACCEPT_TERMS=1
    return 0
  fi
  if [ "$ACCEPT_TERMS" -eq 1 ]; then
    return 0
  fi
  if [ "$NON_INTERACTIVE" -eq 1 ]; then
    echo "Terms & Conditions not accepted. Run setup interactively to accept." >&2
    exit 1
  fi
  cat <<'EOF'
==================== TERMS & CONDITIONS ====================
1. No Telegram Affiliation:
   This bot is an independent tool and is NOT affiliated with,
   endorsed by, sponsored by, or connected to Telegram LLC /
   Telegram FZ-LLC in any way.
2. User Responsibility:
   Use this software only on your own account and ensure you
   comply with Telegram's Terms of Service and applicable laws.
3. Local Data & Privacy:
   Archived data, media, and credentials are stored locally on
   your device. You are responsible for keeping them secure.
4. No Warranty:
   Provided "as is" without warranty of any kind. The author
   is not liable for account limits, bans, or data loss.
============================================================
EOF
  local ans=""
  read -r -p "Do you accept these Terms & Conditions? (yes/no): " ans || {
    echo ""
    echo "Terms & Conditions declined. Exiting."
    exit 1
  }
  ans="$(printf '%s' "$ans" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
  case "$ans" in
    y|yes)
      ACCEPT_TERMS=1
      return 0
      ;;
    *)
      echo "Terms & Conditions declined. Exiting."
      exit 1
      ;;
  esac
}

check_terms_early

run_with_bar() {
  local log_file
  log_file="$(mktemp 2>/dev/null || echo "/tmp/tbot_setup_$$.log")"
  local bar_width=20
  local pos=0
  local dir=1
  local start_ts
  start_ts="$(date +%s)"

  "$@" >"$log_file" 2>&1 &
  local pid=$!

  while kill -0 "$pid" 2>/dev/null; do
    local now elapsed bar i
    now="$(date +%s)"
    elapsed=$((now - start_ts))
    bar=""
    for ((i = 0; i < bar_width; i++)); do
      if [ "$i" -ge "$pos" ] && [ "$i" -lt $((pos + 4)) ]; then
        bar+="#"
      else
        bar+="-"
      fi
    done
    printf "\rInstalling [%s] (%ds)" "$bar" "$elapsed"
    pos=$((pos + dir))
    if [ "$pos" -ge $((bar_width - 4)) ]; then
      dir=-1
    elif [ "$pos" -le 0 ]; then
      dir=1
    fi
    sleep 0.12
  done

  local rc=0
  wait "$pid" || rc=$?
  local total_elapsed=$(($(date +%s) - start_ts))
  if [ "$rc" -eq 0 ]; then
    printf "\rInstalling [####################] done (%ds)\n" "$total_elapsed"
  else
    printf "\rInstalling [failed] (%ds)\n" "$total_elapsed"
    tail -n 25 "$log_file" >&2 || true
  fi
  rm -f "$log_file"
  return "$rc"
}

run_priv() {
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    return 1
  fi
}

python_ok() {
  local bin="$1"
  [ -n "$bin" ] || return 1
  "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

venv_ok() {
  local bin="$1"
  "$bin" -m venv --help >/dev/null 2>&1 && "$bin" -c 'import ensurepip' >/dev/null 2>&1
}

install_python_fresh() {
  if [ "$IS_TERMUX" -eq 1 ] && command -v pkg >/dev/null 2>&1; then
    run_with_bar pkg update -y || true
    run_with_bar pkg install -y python openssl
    run_with_bar pkg install -y termux-api iproute2 cloudflared || true
    return 0
  fi

  if [ "$(uname -s)" = "Darwin" ]; then
    if command -v brew >/dev/null 2>&1; then
      run_with_bar brew install python@3.12
      return 0
    fi
    echo "[setup] Python 3.10+ not found and Homebrew is not installed." >&2
    echo "[setup] Install Homebrew (https://brew.sh) or Python from https://www.python.org/downloads/macos/ and re-run ./setup.sh." >&2
    return 1
  fi

  if command -v apt-get >/dev/null 2>&1; then
    if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then
      sudo -v || true
    fi
    run_with_bar run_priv apt-get update -qq
    run_with_bar run_priv apt-get install -y -qq python3 python3-venv python3-pip
    return 0
  elif command -v dnf >/dev/null 2>&1; then
    run_with_bar run_priv dnf install -y -q python3 python3-pip
    return 0
  elif command -v yum >/dev/null 2>&1; then
    run_with_bar run_priv yum install -y -q python3 python3-pip
    return 0
  elif command -v pacman >/dev/null 2>&1; then
    run_with_bar run_priv pacman -Sy --noconfirm --needed python python-pip
    return 0
  elif command -v zypper >/dev/null 2>&1; then
    run_with_bar run_priv zypper --non-interactive install python3 python3-pip
    return 0
  elif command -v apk >/dev/null 2>&1; then
    run_with_bar run_priv apk add --no-cache python3 py3-pip
    return 0
  fi

  return 1
}

find_python() {
  local cand
  for cand in python3 python3.13 python3.12 python3.11 python3.10 python; do
    if command -v "$cand" >/dev/null 2>&1 && python_ok "$(command -v "$cand")"; then
      command -v "$cand"
      return 0
    fi
  done
  return 1
}

PYTHON_BIN="$(find_python || true)"
if [ -z "$PYTHON_BIN" ] || ! venv_ok "$PYTHON_BIN"; then
  install_python_fresh || {
    echo "[setup] Error: Python 3.10+ with venv support is required. Install Python 3.10+ and re-run ./setup.sh." >&2
    exit 1
  }
  PYTHON_BIN="$(find_python || true)"
fi

if [ -z "$PYTHON_BIN" ]; then
  echo "[setup] Error: Python 3.10+ not found after installation attempt." >&2
  exit 1
fi

if [ ! -x "$PROJECT_DIR/venv/bin/python" ]; then
  run_with_bar "$PYTHON_BIN" -m venv "$PROJECT_DIR/venv"
fi

VENV_PY="$PROJECT_DIR/venv/bin/python"
if ! "$VENV_PY" -m pip --version >/dev/null 2>&1; then
  run_with_bar "$VENV_PY" -m ensurepip --upgrade || true
fi

if ! "$VENV_PY" -c "import telethon" >/dev/null 2>&1; then
  run_with_bar bash -c '"$1" -m pip install -q --upgrade pip && "$1" -m pip install -q "telethon>=1.34.0" && ("$1" -m pip install -q cryptg || true)' _ "$VENV_PY"
fi

chmod +x "$PROJECT_DIR/setup.sh" "$PROJECT_DIR/run.sh" "$PROJECT_DIR/start.sh"
mkdir -p "$PROJECT_DIR/media"
chmod 700 "$PROJECT_DIR/media" 2>/dev/null || true

if [ "$IS_TERMUX" -eq 1 ]; then
  if command -v pkg >/dev/null 2>&1; then
    TERMUX_EXTRA_PKGS=()
    command -v termux-battery-status >/dev/null 2>&1 || TERMUX_EXTRA_PKGS+=(termux-api)
    command -v ip >/dev/null 2>&1 || [ -x /system/bin/ip ] || TERMUX_EXTRA_PKGS+=(iproute2)
    command -v cloudflared >/dev/null 2>&1 || TERMUX_EXTRA_PKGS+=(cloudflared)
    if [ "${#TERMUX_EXTRA_PKGS[@]}" -gt 0 ]; then
      run_with_bar pkg install -y "${TERMUX_EXTRA_PKGS[@]}" || true
    fi
  fi
  if command -v termux-battery-status >/dev/null 2>&1; then
    if ! "$VENV_PY" -c 'import subprocess; r=subprocess.run(["termux-battery-status"], capture_output=True, timeout=2); raise SystemExit(0 if (r.returncode==0 and r.stdout.strip()) else 1)' >/dev/null 2>&1; then
      if [ "$NON_INTERACTIVE" -eq 0 ]; then
        echo "[setup] Note: Install the Termux:API Android app (from F-Droid/GitHub) for live battery & 5G/Wi-Fi details."
      fi
    fi
  fi
  if [ ! -r "$HOME/storage/shared" ] && [ ! -r "/sdcard" ]; then
    if command -v termux-setup-storage >/dev/null 2>&1; then
      if [ "$NON_INTERACTIVE" -eq 0 ]; then
        echo "[setup] Requesting Android storage permission for Termux..."
        termux-setup-storage || true
      else
        echo "[setup] Note: Run 'termux-setup-storage' in Termux to grant Android shared storage access."
      fi
    fi
  fi
fi

if [ "$ACCEPT_TERMS" -eq 1 ]; then
  exec "$VENV_PY" "$PROJECT_DIR/setup.py" --accept-terms "$@"
fi
exec "$VENV_PY" "$PROJECT_DIR/setup.py" "$@"
