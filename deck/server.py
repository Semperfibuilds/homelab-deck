#!/usr/bin/env python3
"""
Homelab Deck HTTP Server
- Serves the PWA static UI from deck/static/
- Serves /api/health, /api/auth, /api/state, /api/history, /api/activity, /api/topology, /api/bot-map
- Serves /network-map (The One File pre-loaded with live Tailscale topology & matching theme)
- Owner-only control endpoints (fail-closed Tailscale owner check + CSRF + allowlist + confirmation):
    POST /api/device-prefs   (favorite, rename, hide)
    POST /api/device-action  (ping, ollama_unload, optional opt-in cross-OS lock/sleep/restart)
    POST /api/speedtest      (Ollama benchmark on configured/auto-detected host)
    POST /api/bot-action     (optional Bot Map controls with replay protection & audit log)
    POST /api/bot-map/ingest (optional token-protected Bot Map push endpoint)
"""

import ipaddress
import json
import os
import platform as py_platform
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import bot_map_ingest
from collector import (
    APP_DIR,
    BOT_DASHBOARD_URL,
    BOT_MAP_FILE,
    BOT_OPEN_URL_TEMPLATE,
    DATA_DIR,
    DEMO_MODE,
    ENABLE_HOST_POWER_CONTROLS,
    IS_WINDOWS,
    OWNER_TAILSCALE_LOGIN,
    Collector,
    cfg,
    load_json,
    now_iso,
    resolve_ollama,
    run_loop,
)

DECK_VERSION = "4.0"
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
BIND_PORT = int(os.environ.get("PORT", cfg("PORT", "port", 8787)))
STATIC_DIR = Path(__file__).resolve().parent / "static"
ONEFILE_PATH = Path(os.environ.get("ONEFILE_PATH", str(APP_DIR / "theonefile-networkening.html")))
DECK_DRY_RUN = str(os.environ.get("DECK_DRY_RUN", "")).strip().lower() in ("1", "true", "yes")

ALLOWED_ACTIONS = {"ping", "ollama_unload", "lock", "sleep", "restart"}
ALLOWED_BOT_ACTIONS = {"open_bot", "copy_prompt", "copy_link"}
ALLOWED_BOT_TARGETS = {"bot", "need", "task", "prompt", "link"}
BOT_ACTION_NONCES: dict[str, float] = {}
BOT_ACTION_LOCK = threading.Lock()
BOT_ACTION_NONCE_TTL = 600

NETWORK_MAP_THEME_MAP = {
    "sunset": "velvetDusk",
    "frost": "frost",
    "synthwave": "synthwave",
    "terminal": "terminal",
    "ocean": "cobalt",
    "forest": "neonMint",
    "high-contrast": "graphite",
}

SPEEDTEST_LOCK = threading.Lock()
SPEEDTEST_PROMPT = "Write a clear, concise 2-paragraph summary of how Tailscale WireGuard mesh networking works."

COLLECTOR = Collector()


def _check_and_record_bot_nonce(action_id: str) -> bool:
    now = time.time()
    with BOT_ACTION_LOCK:
        expired = [k for k, ts in BOT_ACTION_NONCES.items() if now - ts > BOT_ACTION_NONCE_TTL]
        for k in expired:
            del BOT_ACTION_NONCES[k]
        if action_id in BOT_ACTION_NONCES:
            return False
        if len(BOT_ACTION_NONCES) > 2000:
            oldest = sorted(BOT_ACTION_NONCES.items(), key=lambda kv: kv[1])[:500]
            for k, _ in oldest:
                del BOT_ACTION_NONCES[k]
        BOT_ACTION_NONCES[action_id] = now
        return True


def _safe_dashboard_url() -> str:
    u = str(BOT_DASHBOARD_URL or "").strip()
    if u.startswith(("https://", "http://")) and len(u) <= 300 and not any(ord(c) < 32 for c in u):
        return u
    return ""


def get_bot_map_data() -> dict:
    """Return Bot Map data if enabled (demo mode, synced ingest, or configured JSON file)."""
    if DEMO_MODE:
        return bot_map_ingest.build_demo_bot_map()

    dash_url = _safe_dashboard_url()
    synced = load_json(DATA_DIR / "bot-map-synced.json", None)
    if isinstance(synced, dict) and synced.get("divisions"):
        out = dict(synced)
        out["enabled"] = True
        if dash_url:
            out["dashboard_url"] = dash_url
        return out

    if BOT_MAP_FILE:
        p = Path(BOT_MAP_FILE)
        if not p.is_absolute():
            p = APP_DIR / p
        raw = load_json(p, None)
        if isinstance(raw, dict) and raw.get("divisions"):
            try:
                return bot_map_ingest.validate(raw, check_window=False, dashboard_url=dash_url)
            except Exception as e:
                print(f"[bot-map] invalid bot_map_file {p}: {e}", flush=True)

    return {"enabled": False}


def _find_bot_in_snapshot(slug: str) -> dict | None:
    data = get_bot_map_data()
    for div in (data.get("divisions") or []):
        for b in (div.get("bots") or []):
            if str(b.get("slug") or "") == slug:
                return b
    return None


def _host_power_command(action: str) -> list[str] | None:
    """Return a cross-OS, non-root-where-possible command list for lock/sleep/restart."""
    sys_name = py_platform.system().lower()
    if IS_WINDOWS or "win" in sys_name:
        if action == "lock":
            return ["rundll32.exe", "user32.dll,LockWorkStation"]
        if action == "sleep":
            return ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
        if action == "restart":
            return ["shutdown", "/r", "/t", "15", "/c", "Restart requested from Homelab Deck"]
    elif "darwin" in sys_name or "mac" in sys_name:
        if action == "lock":
            return ["pmset", "displaysleepnow"]
        if action == "sleep":
            return ["pmset", "sleepnow"]
        if action == "restart":
            return ["osascript", "-e", 'tell application "System Events" to restart']
    else:
        if action == "lock":
            if shutil.which("loginctl"):
                return ["loginctl", "lock-session"]
            if shutil.which("xdg-screensaver"):
                return ["xdg-screensaver", "lock"]
            return None
        if action == "sleep":
            return ["systemctl", "suspend"] if shutil.which("systemctl") else None
        if action == "restart":
            return ["systemctl", "reboot"] if shutil.which("systemctl") else None
    return None


def run_host_power_action(action: str, device_name: str, actor: str = "", dry_run: bool = False) -> dict:
    if not ENABLE_HOST_POWER_CONTROLS:
        return {"ok": False, "error": "Host power controls are disabled (set enable_host_power_controls: true in config.json to opt in)"}
    cmd = _host_power_command(action)
    if not cmd:
        return {"ok": False, "error": f"{action} is not supported on this operating system"}
    if dry_run or DECK_DRY_RUN or DEMO_MODE:
        COLLECTOR.record_activity("control", f"[DRY RUN] {action} on {device_name}", f"Simulated {action} ({' '.join(cmd)})", device=device_name, actor=actor)
        return {"ok": True, "dry_run": True, "message": f"[Dry run] Would run {action} on {device_name}"}
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        COLLECTOR.record_activity("control", f"Requested {action} on {device_name}", f"Executed allowlisted {action} action", device=device_name, actor=actor)
        msg = "Restart scheduled" if action == "restart" else f"Sent {action} command to {device_name}"
        return {"ok": True, "message": msg}
    except Exception as e:
        return {"ok": False, "error": f"Failed to execute {action}: {e}"}


def unload_ollama_model(model: str, actor: str = "", dry_run: bool = False) -> dict:
    if DEMO_MODE or dry_run or DECK_DRY_RUN:
        COLLECTOR.record_activity("ollama", f"[DRY RUN] Unloaded {model}", "Simulated Ollama unload", device="ollama", actor=actor)
        return {"ok": True, "dry_run": True, "message": f"[Dry run] Would unload {model}"}
    url, label = resolve_ollama()
    if not url:
        return {"ok": False, "error": "No Ollama host configured or discovered"}
    try:
        payload = json.dumps({"model": model, "keep_alive": 0, "stream": False}).encode("utf-8")
        req = urllib.request.Request(f"{url}/api/generate", data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read()
        COLLECTOR.record_activity("ollama", f"Unloaded {model} from VRAM", f"Host: {label or url}", device=label or "ollama", actor=actor)
        return {"ok": True, "message": f"Unloaded {model}"}
    except Exception as e:
        return {"ok": False, "error": f"Failed to unload {model}: {e}"}


def run_ollama_speedtest(model: str, actor: str = "") -> dict:
    if DEMO_MODE:
        return {"ok": True, "model": model, "tokens_per_sec": 42.5, "eval_count": 120, "load_sec": 0.4, "wall_sec": 3.2, "demo": True}
    url, label = resolve_ollama()
    if not url:
        return {"ok": False, "error": "No Ollama host configured or discovered"}
    if not SPEEDTEST_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "A speed test is already running. Please wait for it to finish."}
    try:
        was_loaded = False
        try:
            with urllib.request.urlopen(f"{url}/api/ps", timeout=5) as resp:
                ps = json.loads(resp.read().decode("utf-8"))
            was_loaded = any((m.get("name") == model) for m in ps.get("models", []))
        except Exception:
            pass

        payload = json.dumps({
            "model": model,
            "prompt": SPEEDTEST_PROMPT,
            "stream": False,
            "options": {"num_predict": 160, "temperature": 0.2},
        }).encode("utf-8")

        t0 = time.time()
        req = urllib.request.Request(f"{url}/api/generate", data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=180) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        wall_sec = round(time.time() - t0, 2)
        eval_count = int(res.get("eval_count") or 0)
        eval_ns = int(res.get("eval_duration") or 0)
        load_ns = int(res.get("load_duration") or 0)
        decode_tps = round(eval_count / (eval_ns / 1e9), 1) if eval_ns > 0 else 0.0
        load_sec = round(load_ns / 1e9, 2)

        if not was_loaded:
            try:
                unload_payload = json.dumps({"model": model, "keep_alive": 0, "stream": False}).encode("utf-8")
                ureq = urllib.request.Request(f"{url}/api/generate", data=unload_payload, headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(ureq, timeout=15) as uresp:
                    uresp.read()
            except Exception:
                pass

        COLLECTOR.record_activity("speedtest", f"Ollama speed test: {model} -> {decode_tps} tok/s", f"{eval_count} tokens · load {load_sec}s", device=label or "ollama", actor=actor)
        return {"ok": True, "model": model, "tokens_per_sec": decode_tps, "eval_count": eval_count, "load_sec": load_sec, "wall_sec": wall_sec}
    except Exception as e:
        return {"ok": False, "error": f"Speed test failed: {e}"}
    finally:
        SPEEDTEST_LOCK.release()


def render_network_map(theme_id: str = "sunset") -> bytes:
    if not ONEFILE_PATH.is_file():
        return b"<!doctype html><html><body><h2>Network Map file not found</h2></body></html>"
    html = ONEFILE_PATH.read_text(encoding="utf-8", errors="replace")
    topology = load_json(DATA_DIR / "topology.json", {})
    topo_json = json.dumps(topology).replace("</", "<\\/")
    preset = NETWORK_MAP_THEME_MAP.get(str(theme_id or "").strip().lower(), "velvetDusk")
    inject = (
        f"<script>window.__HOMELAB_DECK_TOPOLOGY__={topo_json};</script>"
        f"<script>window.addEventListener('load',function(){{"
        f"try{{var s=document.getElementById('theme-preset');if(s){{s.value={json.dumps(preset)};s.dispatchEvent(new Event('change'));}}}}catch(e){{}}"
        f"}});</script>"
    )
    if "</body>" in html:
        html = html.replace("</body>", inject + "</body>", 1)
    else:
        html += inject
    return html.encode("utf-8")


MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".webp": "image/webp",
}


class DeckHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[http] {self.client_address[0]} {fmt % args}", flush=True)

    def _send(self, code: int, body: bytes, content_type: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, code: int, obj):
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

    def _auth_context(self) -> dict:
        if DEMO_MODE:
            return {
                "is_owner": True,
                "user_login": "demo-owner",
                "owner_login": "demo-owner",
                "via_tailscale": False,
                "demo": True,
                "dry_run": True,
                "host_power_controls_enabled": ENABLE_HOST_POWER_CONTROLS,
            }
        try:
            is_local = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            is_local = False
        is_funnel = bool(self.headers.get("Tailscale-Funnel-Request"))
        user_login = str(self.headers.get("Tailscale-User-Login") or "").strip().lower()
        owner_login = str(os.environ.get("OWNER_TAILSCALE_LOGIN") or OWNER_TAILSCALE_LOGIN or COLLECTOR.owner_login or "").strip().lower()
        via_ts = bool(is_local and not is_funnel and user_login)
        is_owner = bool(via_ts and owner_login and user_login == owner_login)
        return {
            "is_owner": is_owner,
            "user_login": user_login,
            "owner_login": owner_login,
            "via_tailscale": via_ts,
            "demo": False,
            "dry_run": DECK_DRY_RUN,
            "host_power_controls_enabled": ENABLE_HOST_POWER_CONTROLS,
        }

    def _check_csrf(self) -> tuple[bool, str]:
        if self.headers.get("X-Deck-Action") != "1":
            return False, "Missing X-Deck-Action header"
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        referer = (self.headers.get("Referer") or "").strip()
        if origin and urlparse(origin).netloc.lower() != host:
            return False, "Cross-origin request blocked"
        if not origin and referer and urlparse(referer).netloc.lower() != host:
            return False, "Cross-origin referer blocked"
        return True, ""

    def _read_json_body(self) -> tuple[dict | None, str]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 8192:
                self.close_connection = True
                return None, "Invalid JSON body size"
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(data, dict):
                return None, "JSON body must be an object"
            return data, ""
        except Exception:
            return None, "Invalid JSON body"

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/health":
            return self._send_json(200, {"ok": True, "version": DECK_VERSION, "demo": DEMO_MODE, "ts": now_iso()})
        if path == "/api/auth":
            return self._send_json(200, self._auth_context())
        if path == "/api/state":
            return self._send_json(200, load_json(DATA_DIR / "state.json", {}))
        if path == "/api/history":
            return self._send_json(200, load_json(DATA_DIR / "history.json", {"devices": {}, "peers": {}}))
        if path == "/api/activity":
            return self._send_json(200, load_json(DATA_DIR / "activity.json", []))
        if path == "/api/topology":
            return self._send_json(200, load_json(DATA_DIR / "topology.json", {}))
        if path == "/api/bot-map":
            auth = self._auth_context()
            bm = get_bot_map_data()
            if not bm.get("enabled"):
                return self._send_json(200, {"enabled": False})
            if not auth["is_owner"]:
                bm = bot_map_ingest.strip_for_readonly(bm)
            else:
                bm = dict(bm)
                bm["owner_controls_available"] = True
                bm["open_url_configured"] = bool(BOT_OPEN_URL_TEMPLATE or DEMO_MODE)
            return self._send_json(200, bm)
        if path == "/network-map":
            qs = parse_qs(parsed.query)
            req_theme = (qs.get("theme") or ["sunset"])[0]
            return self._send(200, render_network_map(req_theme), "text/html; charset=utf-8")

        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (STATIC_DIR / rel).resolve()
        if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
            return self._send_json(404, {"error": "Not found"})
        ctype = MIME_TYPES.get(target.suffix, "application/octet-stream")
        extra = {"Service-Worker-Allowed": "/"} if rel == "sw.js" else None
        self._send(200, target.read_bytes(), ctype, extra)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/bot-map/ingest":
            return bot_map_ingest.handle(self, dashboard_url=_safe_dashboard_url())

        if path not in ("/api/speedtest", "/api/device-action", "/api/device-prefs", "/api/bot-action"):
            return self._send_json(405, {"error": "Endpoint does not accept POST"})

        csrf_ok, csrf_err = self._check_csrf()
        if not csrf_ok:
            return self._send_json(403, {"ok": False, "error": csrf_err})

        body, err = self._read_json_body()
        if err or body is None:
            return self._send_json(400, {"ok": False, "error": err or "Invalid JSON"})

        auth = self._auth_context()

        if path == "/api/device-prefs":
            if not auth["is_owner"]:
                return self._send_json(403, {"ok": False, "error": "Owner Tailscale login required"})
            device_id = str(body.get("device_id") or "").strip()
            if not device_id:
                return self._send_json(400, {"ok": False, "error": "device_id is required"})
            prefs = COLLECTOR.update_pref(device_id, body)
            try:
                COLLECTOR.collect_once()
            except Exception:
                pass
            COLLECTOR.record_activity("prefs", f"Updated preferences for {device_id}", json.dumps(prefs), device=device_id, actor=auth["user_login"])
            return self._send_json(200, {"ok": True, "prefs": prefs})

        if path == "/api/device-action":
            device_id = str(body.get("device_id") or "").strip()
            action = str(body.get("action") or "").strip()
            if not device_id or action not in ALLOWED_ACTIONS:
                return self._send_json(400, {"ok": False, "error": "Unsupported action or missing device_id"})

            if action == "ping":
                res = COLLECTOR.ping_device_now(device_id)
                return self._send_json(200 if res.get("ok") else 404, res)

            if not auth["is_owner"]:
                return self._send_json(403, {"ok": False, "error": "Owner Tailscale login required"})
            if body.get("confirmed") is not True or body.get("confirm_action") != action:
                return self._send_json(400, {"ok": False, "error": "Explicit confirmation required"})

            state = load_json(DATA_DIR / "state.json", {})
            dev = next((d for d in (state.get("devices") or []) if d.get("id") == device_id), None)
            if not dev:
                return self._send_json(404, {"ok": False, "error": "Device not found"})

            dry = DECK_DRY_RUN or DEMO_MODE or bool(body.get("dry_run"))
            if action == "ollama_unload":
                model = str(body.get("model") or "").strip()
                if not model:
                    loaded = ((state.get("ollama") or {}).get("loaded_models") or [])
                    model = str((loaded[0].get("name") if isinstance(loaded[0], dict) else loaded[0]) if loaded else "").strip()
                if not model:
                    return self._send_json(400, {"ok": False, "error": "No model specified or loaded"})
                res = unload_ollama_model(model, actor=auth["user_login"], dry_run=dry)
                return self._send_json(200 if res.get("ok") else 502, res)

            if action in ("lock", "sleep", "restart"):
                if dev.get("is_self") is not True:
                    return self._send_json(400, {"ok": False, "error": f"{action} is only supported on the dashboard host"})
                res = run_host_power_action(action, dev.get("name") or device_id, actor=auth["user_login"], dry_run=dry)
                code = 200 if res.get("ok") else (403 if "disabled" in res.get("error", "") else 500)
                return self._send_json(code, res)

            return self._send_json(400, {"ok": False, "error": "Action not handled"})

        if path == "/api/bot-action":
            if not auth["is_owner"]:
                return self._send_json(403, {"ok": False, "error": "Owner Tailscale login required"})
            action = str(body.get("action") or "").strip()
            bot_slug = str(body.get("bot_slug") or "").strip().lower()
            target_kind = str(body.get("target_kind") or "bot").strip().lower()
            target_label = str(body.get("target_label") or "").strip()[:120]
            action_id = str(body.get("action_id") or "").strip()
            dry = DECK_DRY_RUN or DEMO_MODE or bool(body.get("dry_run"))

            if action not in ALLOWED_BOT_ACTIONS:
                return self._send_json(400, {"ok": False, "error": "Unsupported bot action"})
            if not bot_slug or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", bot_slug):
                return self._send_json(400, {"ok": False, "error": "Invalid bot_slug"})
            if target_kind not in ALLOWED_BOT_TARGETS:
                return self._send_json(400, {"ok": False, "error": "Invalid target_kind"})
            if any(ord(c) < 32 for c in target_label):
                return self._send_json(400, {"ok": False, "error": "Invalid target_label"})
            if not action_id or not re.fullmatch(r"[A-Za-z0-9._:-]{8,64}", action_id):
                return self._send_json(400, {"ok": False, "error": "Valid action_id required for replay protection"})
            if not _check_and_record_bot_nonce(action_id):
                return self._send_json(409, {"ok": False, "error": "Duplicate or replayed bot action blocked"})

            bot = _find_bot_in_snapshot(bot_slug)
            if not bot:
                return self._send_json(404, {"ok": False, "error": "Bot not found in current Bot Map"})

            open_url = ""
            if action == "open_bot":
                aid = str(bot.get("agent_id") or "").strip()
                tpl = BOT_OPEN_URL_TEMPLATE or ("https://example.com/agents/{id}" if DEMO_MODE else "")
                open_url = bot_map_ingest.build_open_url(tpl, aid)
                if not open_url:
                    return self._send_json(400, {"ok": False, "error": "bot_open_url_template or agent_id is not configured"})

            bot_name = str(bot.get("name") or bot_slug)
            verb_map = {"open_bot": "Opened agent", "copy_prompt": "Copied prompt for", "copy_link": "Copied link for"}
            summary = f"{verb_map[action]} {bot_name}" + (f" ({target_kind})" if target_kind != "bot" else "")
            if dry:
                summary = f"[DRY RUN] {summary}"
            detail = f"{target_kind}: {target_label}" if target_label else f"bot: {bot_slug}"
            COLLECTOR.record_activity("bot_control", summary, detail, device=bot_name, actor=auth["user_login"])
            return self._send_json(200, {
                "ok": True,
                "action": action,
                "bot_slug": bot_slug,
                "bot_name": bot_name,
                "open_url": open_url,
                "dry_run": dry,
            })

        if path == "/api/speedtest":
            if not auth["is_owner"]:
                return self._send_json(403, {"ok": False, "error": "Owner Tailscale login required"})
            if body.get("confirmed") is not True:
                return self._send_json(400, {"ok": False, "error": "Explicit confirmation required"})
            model = str(body.get("model") or "").strip()
            if not model:
                return self._send_json(400, {"ok": False, "error": "Model name is required"})
            res = run_ollama_speedtest(model, actor=auth["user_login"])
            code = 200 if res.get("ok") else (409 if "already running" in res.get("error", "") else 502)
            return self._send_json(code, res)


def main():
    try:
        COLLECTOR.collect_once()
    except Exception as e:
        print(f"[server] initial collect warning: {e}", flush=True)

    t = threading.Thread(target=run_loop, args=(COLLECTOR,), daemon=True)
    t.start()

    httpd = ThreadingHTTPServer((BIND_HOST, BIND_PORT), DeckHandler)
    print(f"[server] Homelab Deck v{DECK_VERSION} listening on http://{BIND_HOST}:{BIND_PORT} (demo={DEMO_MODE}, dry_run={DECK_DRY_RUN})", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
