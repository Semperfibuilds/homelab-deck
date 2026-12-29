#!/usr/bin/env bash
# End-to-end installer test for Linux and macOS GitHub runners.
# Usage: tests/unix-installer-test.sh <source-dir> <git|zip>
set -u
SRC="$(cd "$1" && pwd)"
KIND="$2"
OS="$(uname -s)"
FAILS=0

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAILS=$((FAILS + 1)); }
section() { echo; echo "===== $* ====="; }

if [ "$OS" = "Darwin" ]; then
  INSTALL_DIR="$HOME/Library/Application Support/HomelabDeck"
  SHELL_BIN=/bin/bash
else
  INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/homelab-deck"
  SHELL_BIN=bash
fi
STATE_FILE="$INSTALL_DIR/install-state.json"

state_port() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["port"])' "$STATE_FILE"; }

check_endpoints() {
  local port="$1" p code
  for p in / /api/state /manifest.webmanifest /network-map /sw.js; do
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "http://127.0.0.1:${port}${p}")"
    if [ "$code" = "200" ]; then pass "GET $p -> $code"; else fail "GET $p -> $code"; fi
  done
  if curl -s --max-time 10 "http://127.0.0.1:${port}/api/state" | python3 -c 'import json,sys; s=json.load(sys.stdin); sys.exit(0 if s["server"].get("demo") else 1)'; then
    pass "state reports demo mode"
  else
    fail "state does not report demo mode"
  fi
  if curl -s --max-time 10 "http://127.0.0.1:${port}/manifest.webmanifest" | python3 -c 'import json,sys; m=json.load(sys.stdin); sys.exit(0 if m["name"]=="Homelab Deck" and m["display"]=="standalone" else 1)'; then
    pass "manifest is the Homelab Deck standalone manifest"
  else
    fail "manifest content unexpected"
  fi
}

deck_processes() {
  if [ "$OS" = "Darwin" ]; then
    ps -axo pid=,command= | grep -F "$INSTALL_DIR" | grep -v grep || true
    for pid in $(pgrep -f 'server\.py' || true); do
      if lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | grep -qF "$INSTALL_DIR"; then echo "$pid server.py (cwd in install dir)"; fi
    done
  else
    for pid in $(pgrep -f 'server\.py|run\.sh' || true); do
      if tr '\0' '\n' < "/proc/$pid/environ" 2>/dev/null | grep -qF "DATA_DIR=$INSTALL_DIR/data" || tr '\0' ' ' < "/proc/$pid/cmdline" 2>/dev/null | grep -qF "$INSTALL_DIR"; then
        echo "$pid $(tr '\0' ' ' < "/proc/$pid/cmdline")"
      fi
    done
  fi
}

check_autostart() {
  if [ "$OS" = "Darwin" ]; then
    local plist="$HOME/Library/LaunchAgents/com.homelabdeck.app.plist"
    if [ -f "$plist" ]; then pass "LaunchAgent plist exists"; else fail "LaunchAgent plist missing"; fi
    if plutil -lint "$plist" >/dev/null 2>&1; then pass "LaunchAgent plist is valid"; else fail "LaunchAgent plist invalid"; fi
    if launchctl print "gui/$(id -u)/com.homelabdeck.app" >/dev/null 2>&1 || launchctl list | grep -q com.homelabdeck.app; then
      pass "LaunchAgent is loaded"
    else
      fail "LaunchAgent is not loaded"
    fi
    if [ -f "$HOME/Desktop/Homelab Deck.command" ] && [ -x "$HOME/Desktop/Homelab Deck.command" ]; then pass "desktop shortcut exists"; else fail "desktop shortcut missing"; fi
  else
    if systemctl --user show-environment >/dev/null 2>&1; then
      if systemctl --user is-enabled homelab-deck.service >/dev/null 2>&1; then pass "systemd user service enabled"; else fail "systemd user service not enabled"; fi
      if systemctl --user is-active homelab-deck.service >/dev/null 2>&1; then pass "systemd user service active"; else fail "systemd user service not active"; fi
    elif command -v crontab >/dev/null 2>&1; then
      if crontab -l 2>/dev/null | grep -qF "$INSTALL_DIR/run.sh"; then pass "cron @reboot entry present"; else fail "cron @reboot entry missing"; fi
    else
      fail "no autostart mechanism available (systemd user or cron)"
    fi
    if [ -f "$HOME/.local/share/applications/homelab-deck.desktop" ]; then pass "application launcher exists"; else fail "application launcher missing"; fi
  fi
}

check_autostart_removed() {
  if [ "$OS" = "Darwin" ]; then
    if [ -f "$HOME/Library/LaunchAgents/com.homelabdeck.app.plist" ]; then fail "LaunchAgent plist still present after uninstall"; else pass "LaunchAgent plist removed"; fi
    if [ -f "$HOME/Desktop/Homelab Deck.command" ]; then fail "shortcut still present after uninstall"; else pass "shortcut removed"; fi
  else
    if [ -f "$HOME/.config/systemd/user/homelab-deck.service" ]; then fail "systemd unit still present after uninstall"; else pass "systemd unit removed"; fi
    if command -v crontab >/dev/null 2>&1 && crontab -l 2>/dev/null | grep -qF "$INSTALL_DIR/run.sh"; then fail "cron entry still present"; fi
    if [ -f "$HOME/.local/share/applications/homelab-deck.desktop" ]; then fail "launcher still present after uninstall"; else pass "launcher removed"; fi
  fi
}

section "Environment ($OS, source: $KIND)"
echo "shell: $SHELL_BIN $("$SHELL_BIN" --version 2>&1 | head -n 1)"
python3 --version
if command -v tailscale >/dev/null 2>&1 || [ -d /Applications/Tailscale.app ]; then echo "NOTE: tailscale present on runner"; else echo "NOTE: tailscale not installed on runner"; fi
if [ "$KIND" = "zip" ]; then [ -d "$SRC/.git" ] && fail "zip source unexpectedly contains .git" || pass "zip source has no .git"; fi
uname -a

section "Quick start (demo mode, README command)"
cd "$SRC"
chmod +x install.sh
if [ "$OS" = "Darwin" ]; then
  /bin/bash ./install.sh --demo --no-serve 2>&1 | tee /tmp/install-demo.log
else
  ./install.sh --demo --no-serve 2>&1 | tee /tmp/install-demo.log
fi
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && pass "installer exit code 0" || fail "installer exit code $rc"
PORT="$(state_port)"
echo "port: $PORT"
check_endpoints "$PORT"
check_autostart
echo "--- processes ---"; deck_processes

section "Quick start without --no-serve and without Tailscale"
# Hide any Tailscale the runner image ships so the installer sees a machine without it.
NOTS_PREFIX=""
SAVED_PATH="$PATH"
if command -v tailscale >/dev/null 2>&1 || [ -x /usr/bin/tailscale ] || [ -x /usr/local/bin/tailscale ] || [ -x /opt/homebrew/bin/tailscale ] || [ -d /Applications/Tailscale.app ]; then
  echo "NOTE: tailscale is installed; hiding it for this step"
  if [ "$OS" = "Darwin" ]; then
    sudo mkdir -p /tmp/hd-hidden-ts
    for c in /usr/local/bin/tailscale /opt/homebrew/bin/tailscale "/Applications/Tailscale.app"; do
      if [ -e "$c" ]; then sudo mv "$c" "/tmp/hd-hidden-ts/$(basename "$c")" && echo "hid $c"; fi
    done
    # also drop PATH entries that contain a tailscale binary
    CLEAN_PATH=""
    OLDIFS=$IFS; IFS=:
    for d in $PATH; do [ -x "$d/tailscale" ] || CLEAN_PATH="${CLEAN_PATH:+$CLEAN_PATH:}$d"; done
    IFS=$OLDIFS
    export PATH="$CLEAN_PATH"
  else
    if unshare --user --map-root-user --mount true 2>/dev/null; then
      NOTS_PREFIX="unshare --user --map-root-user --mount"
    else
      fail "cannot hide tailscale (user namespaces unavailable)"
    fi
  fi
fi
if [ -n "$NOTS_PREFIX" ]; then
  $NOTS_PREFIX bash -c '
    # Drop PATH directories that contain tailscale (bash treats a non-executable file as found).
    CLEAN_PATH=""
    OLDIFS=$IFS; IFS=:
    for d in $PATH; do [ -e "$d/tailscale" ] || CLEAN_PATH="${CLEAN_PATH:+$CLEAN_PATH:}$d"; done
    IFS=$OLDIFS
    export PATH="$CLEAN_PATH"
    hash -r
    for c in /usr/bin/tailscale /usr/local/bin/tailscale /opt/homebrew/bin/tailscale; do
      [ -e "$c" ] && mount --bind /dev/null "$c"
    done
    command -v tailscale >/dev/null 2>&1 && { echo "tailscale still visible"; exit 97; }
    exec ./install.sh --demo
  ' 2>&1 | tee /tmp/install-nots.log
else
  "$SHELL_BIN" ./install.sh --demo 2>&1 | tee /tmp/install-nots.log
fi
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && pass "installer without Tailscale exit code 0" || fail "installer without Tailscale exit code $rc"
grep -q "Tailscale not found" /tmp/install-nots.log && pass "warns that Tailscale is not installed" || fail "no 'Tailscale not found' warning"
grep -q "Open:      http://127.0.0.1:" /tmp/install-nots.log && pass "prints local URL when Tailscale is missing" || fail "did not print local URL"
check_endpoints "$(state_port)"
if [ "$OS" = "Darwin" ] && [ -d /tmp/hd-hidden-ts ]; then
  for c in /usr/local/bin/tailscale /opt/homebrew/bin/tailscale "/Applications/Tailscale.app"; do
    b="$(basename "$c")"
    [ -e "/tmp/hd-hidden-ts/$b" ] && sudo mv "/tmp/hd-hidden-ts/$b" "$c"
  done
  export PATH="$SAVED_PATH"
fi

section "Update"
"$SHELL_BIN" ./install.sh --update --no-serve 2>&1 | tee /tmp/update.log
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && pass "update exit code 0" || fail "update exit code $rc"
check_endpoints "$(state_port)"
check_autostart

section "Uninstall"
"$SHELL_BIN" ./install.sh --uninstall --purge 2>&1 | tee /tmp/uninstall.log
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && pass "uninstall exit code 0" || fail "uninstall exit code $rc"
sleep 12
left="$(deck_processes)"
if [ -z "$left" ]; then pass "no Homelab Deck process after uninstall"; else fail "process still running after uninstall:"; echo "$left"; fi
PORT_LEFT="$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:${PORT}/api/health" || true)"
[ "$PORT_LEFT" = "200" ] && fail "dashboard still answers after uninstall" || pass "dashboard no longer answers after uninstall"
check_autostart_removed
if [ -d "$INSTALL_DIR" ]; then fail "install dir still present after --purge"; else pass "install dir removed by --purge"; fi

section "Tailscale Serve with a fake tailscale (443 used by another Funnel)"
FAKE="${RUNNER_TEMP:-/tmp}/fakebin"
mkdir -p "$FAKE"
export FAKE_SERVE_STATE="$FAKE/serve.json"
cat > "$FAKE/tailscale" <<'FAKEEOF'
#!/usr/bin/env bash
S="$FAKE_SERVE_STATE"
case "$1 $2" in
  "status --json") echo '{"Self":{"DNSName":"ci-host.example.ts.net.","HostName":"ci-host"},"Peer":{}}' ;;
  "serve status") cat "$S" ;;
  "serve --bg")
    port="${3#--https=}"; target="$4"
    python3 - "$port" "$target" "$S" <<'PY'
import json, sys
port, target, s = sys.argv[1:4]
cfg = json.load(open(s))
cfg.setdefault("Web", {})["ci-host.example.ts.net:" + port] = {"Handlers": {"/": {"Proxy": target}}}
cfg.setdefault("TCP", {})[port] = {"HTTPS": True}
json.dump(cfg, open(s, "w"))
PY
    echo "Serve started" ;;
  *)
    if [ "$1" = "serve" ] && [ "$3" = "off" ]; then
      port="${2#--https=}"
      python3 - "$port" "$S" <<'PY'
import json, sys
port, s = sys.argv[1:3]
cfg = json.load(open(s))
cfg.get("Web", {}).pop("ci-host.example.ts.net:" + port, None)
cfg.get("TCP", {}).pop(port, None)
json.dump(cfg, open(s, "w"))
PY
    fi ;;
esac
exit 0
FAKEEOF
chmod +x "$FAKE/tailscale"
echo '{"TCP":{"443":{"HTTPS":true}},"Web":{"ci-host.example.ts.net:443":{"Handlers":{"/":{"Proxy":"http://127.0.0.1:31415"}}}},"AllowFunnel":{"ci-host.example.ts.net:443":true}}' > "$FAKE_SERVE_STATE"
cd "$SRC"
PATH="$FAKE:$PATH" "$SHELL_BIN" ./install.sh --demo 2>&1 | tee /tmp/install-serve.log
rc=${PIPESTATUS[0]}
[ "$rc" = 0 ] && pass "install with fake tailscale exit code 0" || fail "install with fake tailscale exit code $rc"
cat "$FAKE_SERVE_STATE"; echo
if python3 - "$FAKE_SERVE_STATE" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
w = cfg.get("Web", {})
a = w.get("ci-host.example.ts.net:443", {}).get("Handlers", {}).get("/", {}).get("Proxy")
b = w.get("ci-host.example.ts.net:8443", {}).get("Handlers", {}).get("/", {}).get("Proxy", "")
sys.exit(0 if a == "http://127.0.0.1:31415" and b.startswith("http://127.0.0.1:") and cfg.get("AllowFunnel", {}).get("ci-host.example.ts.net:443") else 1)
PY
then pass "443 Funnel route untouched and dashboard served on 8443"; else fail "Serve config wrong (expected 443 untouched, 8443 -> dashboard)"; fi
grep -q "Open:      https://ci-host.example.ts.net:8443/" /tmp/install-serve.log && pass "prints https URL on port 8443" || fail "did not print https://ci-host.example.ts.net:8443/"
check_endpoints "$(state_port)"
PATH="$FAKE:$PATH" "$SHELL_BIN" ./install.sh --uninstall --purge 2>&1 | tee /tmp/uninstall-serve.log
if python3 - "$FAKE_SERVE_STATE" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
w = cfg.get("Web", {})
a = w.get("ci-host.example.ts.net:443", {}).get("Handlers", {}).get("/", {}).get("Proxy")
sys.exit(0 if a == "http://127.0.0.1:31415" and "ci-host.example.ts.net:8443" not in w else 1)
PY
then pass "uninstall removed only its own 8443 route"; else fail "uninstall Serve cleanup wrong"; fi
sleep 12
left="$(deck_processes)"
if [ -z "$left" ]; then pass "no process after final uninstall"; else fail "process left after final uninstall"; echo "$left"; fi

echo
if [ "$FAILS" = 0 ]; then echo "ALL CHECKS PASSED ($OS, $KIND)"; exit 0; fi
echo "$FAILS CHECK(S) FAILED ($OS, $KIND)"
exit 1
