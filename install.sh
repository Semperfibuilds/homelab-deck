#!/usr/bin/env bash
# Homelab Deck installer for Linux and macOS.
#
#   ./install.sh                 install (or re-install) and start
#   ./install.sh --demo          install in demo mode (fake sample data, no Tailscale needed)
#   ./install.sh --update        update the code from git (or from this folder) and restart
#   ./install.sh --uninstall     stop and remove autostart, shortcut and the Serve route it created
#   ./install.sh --uninstall --purge   also delete config and collected data
#   ./install.sh --no-serve      install without publishing over Tailscale HTTPS
#   ./install.sh --port N        use local port N (default: first free port from 8787)
#
# Everything is installed for the current user. Tailscale Serve is only used for your tailnet
# (never Funnel), and an existing Serve/Funnel configuration is never overwritten.
set -euo pipefail

APP_NAME="Homelab Deck"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OS="$(uname -s)"
MODE="install"
DEMO=0
PURGE=0
NO_SERVE=0
WANT_PORT=""

while [ $# -gt 0 ]; do
  case "$1" in
    --demo) DEMO=1 ;;
    --update) MODE="update" ;;
    --uninstall) MODE="uninstall" ;;
    --purge) PURGE=1 ;;
    --no-serve) NO_SERVE=1 ;;
    --port) WANT_PORT="${2:-}"; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$OS" = "Darwin" ]; then
  INSTALL_DIR="$HOME/Library/Application Support/HomelabDeck"
  CONFIG_DIR="$INSTALL_DIR"
else
  INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/homelab-deck"
  CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/homelab-deck"
fi
DATA_DIR="$INSTALL_DIR/data"
CONFIG_FILE="$CONFIG_DIR/config.json"
STATE_FILE="$INSTALL_DIR/install-state.json"
LOG_FILE="$INSTALL_DIR/homelab-deck.log"
LABEL="homelab-deck"

info() { printf '\033[1;35m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mWARN\033[0m %s\n' "$*"; }
die() { printf '\033[1;31mERROR\033[0m %s\n' "$*" >&2; exit 1; }

find_python() {
  for c in python3 python; do
    if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      command -v "$c"; return 0
    fi
  done
  return 1
}

find_tailscale() {
  if command -v tailscale >/dev/null 2>&1; then command -v tailscale; return 0; fi
  for c in /usr/bin/tailscale /usr/local/bin/tailscale /opt/homebrew/bin/tailscale \
           "/Applications/Tailscale.app/Contents/MacOS/Tailscale"; do
    [ -x "$c" ] && { echo "$c"; return 0; }
  done
  return 1
}

port_free() {
  "$PY" - "$1" <<'PY'
import socket, sys
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind(("127.0.0.1", int(sys.argv[1]))); sys.exit(0)
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
}

json_get() { # json_get FILE KEY
  "$PY" - "$1" "$2" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
    v = d.get(sys.argv[2], "")
    print("" if v is None else v)
except Exception:
    print("")
PY
}

json_set() { # json_set FILE KEY VALUE
  "$PY" - "$1" "$2" "$3" <<'PY'
import json, sys
path, key, val = sys.argv[1:4]
try:
    d = json.load(open(path))
except Exception:
    d = {}
try:
    val = json.loads(val)
except Exception:
    pass
d[key] = val
json.dump(d, open(path, "w"), indent=2)
PY
}

# ---------- service helpers ----------
has_systemd_user() {
  [ "$OS" = "Linux" ] && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1
}

write_runner() {
  cat > "$INSTALL_DIR/run.sh" <<RUN
#!/usr/bin/env bash
# Starts Homelab Deck (used by the autostart entry). Restarts it if it exits.
cd "$INSTALL_DIR/deck"
export DATA_DIR="$DATA_DIR"
export HOMELAB_DECK_CONFIG="$CONFIG_FILE"
export BIND_HOST=127.0.0.1
export BIND_PORT="$PORT"
export PYTHONUNBUFFERED=1
while true; do
  "$PY" server.py >> "$LOG_FILE" 2>&1
  echo "\$(date '+%F %T') server exited; restarting in 10s" >> "$LOG_FILE"
  sleep 10
done
RUN
  chmod +x "$INSTALL_DIR/run.sh"
}

stop_service() {
  if has_systemd_user; then
    systemctl --user stop "$LABEL.service" >/dev/null 2>&1 || true
  elif [ "$OS" = "Darwin" ]; then
    launchctl bootout "gui/$(id -u)/com.homelabdeck.app" >/dev/null 2>&1 || true
  fi
  if [ -f "$INSTALL_DIR/homelab-deck.pid" ]; then
    pid="$(cat "$INSTALL_DIR/homelab-deck.pid" 2>/dev/null || true)"
    [ -n "$pid" ] && kill "$pid" >/dev/null 2>&1 || true
    rm -f "$INSTALL_DIR/homelab-deck.pid"
  fi
  pkill -f "$INSTALL_DIR/run.sh" >/dev/null 2>&1 || true
  # server.py is started with a relative path; identify it by the DATA_DIR in its environment
  for pid in $(pgrep -f 'server\.py' 2>/dev/null); do
    if tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | grep -qxF "DATA_DIR=$DATA_DIR"; then
      kill "$pid" >/dev/null 2>&1 || true
    fi
  done
  sleep 1
}

start_service() {
  AUTOSTART="none"
  if has_systemd_user; then
    mkdir -p "$HOME/.config/systemd/user"
    cat > "$HOME/.config/systemd/user/$LABEL.service" <<UNIT
[Unit]
Description=Homelab Deck dashboard
After=network-online.target

[Service]
ExecStart=/usr/bin/env bash "$INSTALL_DIR/run.sh"
Restart=always
RestartSec=10

[Install]
WantedBy=default.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable "$LABEL.service" >/dev/null 2>&1 || true
    systemctl --user restart "$LABEL.service"
    AUTOSTART="systemd user service ($LABEL.service)"
    if command -v loginctl >/dev/null 2>&1 && [ "$(loginctl show-user "$(id -un)" -p Linger --value 2>/dev/null)" != "yes" ]; then
      warn "To keep it running when you are logged out (servers): sudo loginctl enable-linger $(id -un)"
    fi
  elif [ "$OS" = "Darwin" ]; then
    PLIST="$HOME/Library/LaunchAgents/com.homelabdeck.app.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.homelabdeck.app</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$INSTALL_DIR/run.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOG_FILE</string>
  <key>StandardErrorPath</key><string>$LOG_FILE</string>
</dict>
</plist>
PL
    launchctl bootout "gui/$(id -u)/com.homelabdeck.app" >/dev/null 2>&1 || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST" >/dev/null 2>&1 || launchctl load "$PLIST" >/dev/null 2>&1 || true
    AUTOSTART="LaunchAgent (com.homelabdeck.app)"
  elif command -v crontab >/dev/null 2>&1; then
    ( crontab -l 2>/dev/null | grep -vF "$INSTALL_DIR/run.sh" ; echo "@reboot /usr/bin/env bash \"$INSTALL_DIR/run.sh\" >/dev/null 2>&1" ) | crontab -
    nohup bash "$INSTALL_DIR/run.sh" >/dev/null 2>&1 &
    echo $! > "$INSTALL_DIR/homelab-deck.pid"
    AUTOSTART="cron @reboot"
  else
    nohup bash "$INSTALL_DIR/run.sh" >/dev/null 2>&1 &
    echo $! > "$INSTALL_DIR/homelab-deck.pid"
    AUTOSTART="none (started in background; no systemd or cron found)"
  fi
}

wait_health() {
  for _ in $(seq 1 30); do
    if "$PY" - "$1" <<'PY' 2>/dev/null
import sys, urllib.request
sys.exit(0 if urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/health", timeout=3).status == 200 else 1)
PY
    then return 0; fi
    sleep 1
  done
  return 1
}

# ---------- tailscale serve ----------
# Prints: https_port  (empty if none could be set). Never touches Funnel.
setup_serve() {
  local port="$1" ts="$2"
  local status_json
  status_json="$("$ts" serve status --json 2>/dev/null || echo '{}')"
  local choice
  choice="$(SERVE_JSON="$status_json" "$PY" - "$port" "$STATE_FILE" <<'PY'
import json, os, sys
port, state_file = sys.argv[1], sys.argv[2]
raw = os.environ.get("SERVE_JSON", "").strip()
try:
    cfg = json.loads(raw or "{}")
except Exception:
    # Unreadable status: treat every port as busy so nothing gets overwritten.
    print("busy"); sys.exit(0)
try:
    prev = json.load(open(state_file)).get("https_port")
except Exception:
    prev = None
web = cfg.get("Web") or {}
funnel = cfg.get("AllowFunnel") or {}
tcp = cfg.get("TCP") or {}
target = f"http://127.0.0.1:{port}"

def entry(hp):
    for hostport, v in web.items():
        if hostport.rsplit(":", 1)[-1] == str(hp):
            return hostport, v
    return None, None

for hp in (443, 8443, 10000):
    hostport, v = entry(hp)
    handlers = (v or {}).get("Handlers") or {}
    if not handlers and str(hp) not in tcp:
        print(f"use {hp}"); sys.exit(0)
    root = handlers.get("/") or {}
    if root.get("Proxy") == target and set(handlers) == {"/"} and not funnel.get(hostport):
        print(f"keep {hp}"); sys.exit(0)
print("busy")
PY
)"
  case "$choice" in
    "keep "*) echo "${choice#keep }" ;;
    "use "*)
      hp="${choice#use }"
      if out="$("$ts" serve --bg --https="$hp" "http://127.0.0.1:$port" 2>&1)"; then
        if printf '%s' "$out" | grep -qi "funnel"; then :; fi
        echo "$hp"
      else
        warn "tailscale serve failed:"
        printf '%s\n' "$out" | sed 's/^/    /'
        if printf '%s' "$out" | grep -qiE "access denied|operator|permission"; then
          warn "Fix: sudo tailscale set --operator=\$USER   (Linux), then run ./install.sh again."
        fi
        if printf '%s' "$out" | grep -qiE "cert|https"; then
          warn "Fix: enable HTTPS certificates in the Tailscale admin console (DNS > HTTPS Certificates)."
        fi
        echo ""
      fi ;;
    *)
      warn "Tailscale Serve ports 443, 8443 and 10000 are already used by other services; leaving them untouched."
      warn "The dashboard is still available locally at http://127.0.0.1:$port"
      echo "" ;;
  esac
}

magic_dns() {
  "$1" status --json 2>/dev/null | "$PY" -c 'import json,sys
try:
  d=json.load(sys.stdin); print((d.get("Self") or {}).get("DNSName","").rstrip("."))
except Exception:
  print("")'
}

make_shortcut() {
  local url="$1"
  if [ "$OS" = "Darwin" ]; then
    mkdir -p "$HOME/Desktop"
    cat > "$HOME/Desktop/Homelab Deck.command" <<SC
#!/bin/bash
open -na "Google Chrome" --args --app="$url" 2>/dev/null || open "$url"
SC
    chmod +x "$HOME/Desktop/Homelab Deck.command"
    SHORTCUT="$HOME/Desktop/Homelab Deck.command"
  else
    desk="$(command -v xdg-user-dir >/dev/null 2>&1 && xdg-user-dir DESKTOP || echo "$HOME/Desktop")"
    apps="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
    mkdir -p "$apps"
    icon="$INSTALL_DIR/deck/static/icons/icon-512.png"
    browser=""
    for b in google-chrome chromium chromium-browser microsoft-edge brave-browser; do
      command -v "$b" >/dev/null 2>&1 && { browser="$b"; break; }
    done
    if [ -n "$browser" ]; then exec_line="$browser --app=$url"; else exec_line="xdg-open $url"; fi
    content="[Desktop Entry]\nType=Application\nName=Homelab Deck\nComment=Homelab status dashboard\nExec=$exec_line\nIcon=$icon\nTerminal=false\nCategories=Network;Monitor;\n"
    printf '%b' "$content" > "$apps/homelab-deck.desktop"
    chmod +x "$apps/homelab-deck.desktop"
    SHORTCUT="$apps/homelab-deck.desktop"
    if [ -d "$desk" ]; then
      cp "$apps/homelab-deck.desktop" "$desk/homelab-deck.desktop"
      chmod +x "$desk/homelab-deck.desktop"
      command -v gio >/dev/null 2>&1 && gio set "$desk/homelab-deck.desktop" metadata::trusted true >/dev/null 2>&1 || true
      SHORTCUT="$desk/homelab-deck.desktop"
    fi
  fi
}

copy_code() {
  mkdir -p "$INSTALL_DIR" "$DATA_DIR" "$CONFIG_DIR"
  rm -rf "$INSTALL_DIR/deck.new"
  mkdir -p "$INSTALL_DIR/deck.new"
  cp -R "$SRC_DIR/deck/." "$INSTALL_DIR/deck.new/"
  cp "$SRC_DIR/theonefile-networkening.html" "$INSTALL_DIR/theonefile-networkening.html"
  [ -f "$SRC_DIR/requirements.txt" ] && cp "$SRC_DIR/requirements.txt" "$INSTALL_DIR/requirements.txt"
  rm -rf "$INSTALL_DIR/deck"
  mv "$INSTALL_DIR/deck.new" "$INSTALL_DIR/deck"
  find "$INSTALL_DIR/deck" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
  rm -rf "$INSTALL_DIR/windows-src"
  cp "$SRC_DIR/install.sh" "$INSTALL_DIR/install.sh" 2>/dev/null || true
}

# ---------- uninstall ----------
if [ "$MODE" = "uninstall" ]; then
  PY="$(find_python || true)"
  [ -n "$PY" ] || PY=python3
  info "Stopping $APP_NAME"
  stop_service
  if has_systemd_user; then
    systemctl --user disable "$LABEL.service" >/dev/null 2>&1 || true
    rm -f "$HOME/.config/systemd/user/$LABEL.service"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
  [ "$OS" = "Darwin" ] && rm -f "$HOME/Library/LaunchAgents/com.homelabdeck.app.plist"
  if command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -qF "$INSTALL_DIR/run.sh"; then
    crontab -l 2>/dev/null | grep -vF "$INSTALL_DIR/run.sh" | crontab - || true
  fi
  hp="$(json_get "$STATE_FILE" https_port)"
  TS="$(find_tailscale || true)"
  if [ -n "$hp" ] && [ -n "$TS" ]; then
    info "Removing the Tailscale Serve route on HTTPS port $hp (only if it still points to Homelab Deck)"
    port="$(json_get "$STATE_FILE" port)"
    ours="$("$TS" serve status --json 2>/dev/null | "$PY" -c 'import json,sys
try:
  d=json.load(sys.stdin)
except Exception:
  d={}
hp, port = sys.argv[1], sys.argv[2]
for hostport, v in (d.get("Web") or {}).items():
  if hostport.rsplit(":",1)[-1] == hp:
    h=(v.get("Handlers") or {}).get("/") or {}
    print("yes" if h.get("Proxy") == f"http://127.0.0.1:{port}" else "no"); break
else:
  print("no")' "$hp" "$port")"
    if [ "$ours" = "yes" ]; then
      "$TS" serve --https="$hp" off >/dev/null 2>&1 || warn "Could not remove Serve route; run: tailscale serve --https=$hp off"
    fi
  fi
  rm -f "${XDG_DATA_HOME:-$HOME/.local/share}/applications/homelab-deck.desktop" "$HOME/Desktop/homelab-deck.desktop" "$HOME/Desktop/Homelab Deck.command"
  if [ "$PURGE" = 1 ]; then
    rm -rf "$INSTALL_DIR"
    [ "$CONFIG_DIR" != "$INSTALL_DIR" ] && rm -rf "$CONFIG_DIR"
    info "Removed program, config and data."
  else
    rm -rf "$INSTALL_DIR/deck" "$INSTALL_DIR/run.sh"
    info "Removed program and autostart. Config and data kept in $CONFIG_DIR and $DATA_DIR (use --purge to delete)."
  fi
  exit 0
fi

# ---------- install / update ----------
PY="$(find_python)" || die "Python 3.9+ is required. Install it first (Linux: sudo apt install python3 python3-venv; macOS: brew install python)."
info "Using $PY ($($PY --version 2>&1))"

if [ "$MODE" = "update" ] && [ -d "$SRC_DIR/.git" ] && command -v git >/dev/null 2>&1; then
  info "Updating source from git"
  git -C "$SRC_DIR" pull --ff-only || warn "git pull failed; continuing with the files in $SRC_DIR"
fi
[ -f "$SRC_DIR/deck/server.py" ] || die "Run this script from the Homelab Deck folder (deck/server.py not found)."

info "Copying files to $INSTALL_DIR"
stop_service
copy_code

if [ ! -x "$INSTALL_DIR/venv/bin/python" ]; then
  "$PY" -m venv "$INSTALL_DIR/venv" >/dev/null 2>&1 || true
fi
if [ -x "$INSTALL_DIR/venv/bin/python" ]; then
  "$INSTALL_DIR/venv/bin/python" -m pip install --quiet --disable-pip-version-check -r "$INSTALL_DIR/requirements.txt" >/dev/null 2>&1 \
    || warn "Could not install psutil into the venv; local stats may be limited."
  PY="$INSTALL_DIR/venv/bin/python"
else
  "$PY" -m pip install --user --quiet --disable-pip-version-check psutil >/dev/null 2>&1 \
    || "$PY" -m pip install --user --quiet --disable-pip-version-check --break-system-packages psutil >/dev/null 2>&1 \
    || warn "psutil not installed; local stats may be limited."
fi
"$PY" -c 'import psutil' 2>/dev/null && info "psutil OK" || warn "psutil missing"

# config
if [ ! -f "$CONFIG_FILE" ]; then
  if [ -f "$SRC_DIR/config.example.json" ]; then cp "$SRC_DIR/config.example.json" "$CONFIG_FILE"; else echo '{}' > "$CONFIG_FILE"; fi
  info "Created config $CONFIG_FILE"
fi
if [ "$DEMO" = 1 ]; then json_set "$CONFIG_FILE" demo true; info "Demo mode enabled (fake sample data)"; fi

# port
PORT="$(json_get "$STATE_FILE" port)"
[ -n "$WANT_PORT" ] && PORT="$WANT_PORT"
if [ -z "$PORT" ] || ! port_free "$PORT"; then
  # if our own previous instance held it, it was stopped above
  [ -n "$WANT_PORT" ] && warn "Port $WANT_PORT is busy; picking another free port."
  PORT=""
  for p in $(seq 8787 8837); do if port_free "$p"; then PORT="$p"; break; fi; done
  [ -n "$PORT" ] || die "No free local port found between 8787 and 8837."
fi
json_set "$CONFIG_FILE" port "$PORT"
info "Local port: $PORT (bound to 127.0.0.1 only)"

write_runner
start_service
info "Autostart: $AUTOSTART"
if wait_health "$PORT"; then info "Dashboard is running locally: http://127.0.0.1:$PORT"; else
  warn "Dashboard did not answer yet. Log: $LOG_FILE"; tail -n 20 "$LOG_FILE" 2>/dev/null || true
fi

URL="http://127.0.0.1:$PORT"
HTTPS_PORT=""
TS="$(find_tailscale || true)"
if [ "$NO_SERVE" = 1 ]; then
  info "Skipping Tailscale Serve (--no-serve)"
elif [ -z "$TS" ]; then
  warn "Tailscale not found. Install it from https://tailscale.com/download to reach the dashboard from phones."
else
  info "Publishing to your tailnet with Tailscale Serve (tailnet only, never Funnel)"
  HTTPS_PORT="$(setup_serve "$PORT" "$TS" | tail -n 1)"
  DNS="$(magic_dns "$TS")"
  if [ -n "$HTTPS_PORT" ] && [ -n "$DNS" ]; then
    if [ "$HTTPS_PORT" = 443 ]; then URL="https://$DNS/"; else URL="https://$DNS:$HTTPS_PORT/"; fi
  fi
fi

"$PY" - "$STATE_FILE" "$PORT" "$HTTPS_PORT" "$URL" <<'PY'
import json, sys
json.dump({"port": int(sys.argv[2]), "https_port": int(sys.argv[3]) if sys.argv[3] else None, "url": sys.argv[4]}, open(sys.argv[1], "w"), indent=2)
PY

SHORTCUT=""
make_shortcut "$URL"

echo
echo "============================================================"
echo " $APP_NAME is ready"
echo " Open:      $URL"
echo " Local:     http://127.0.0.1:$PORT"
[ -n "$SHORTCUT" ] && echo " Shortcut:  $SHORTCUT"
echo " Config:    $CONFIG_FILE"
echo " Logs:      $LOG_FILE"
echo " Update:    ./install.sh --update"
echo " Remove:    ./install.sh --uninstall"
echo "============================================================"
