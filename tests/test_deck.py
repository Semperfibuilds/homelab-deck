#!/usr/bin/env python3
"""Unit & integration tests for Homelab Deck v4 (controls, security, Bot Map, themes)."""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DECK_DIR = ROOT / "deck"
TMP_DATA = tempfile.mkdtemp(prefix="homelab-deck-test-")
os.environ["DATA_DIR"] = TMP_DATA
os.environ["HOMELAB_DECK_DEMO"] = "0"
os.environ["OWNER_TAILSCALE_LOGIN"] = "owner@example.test"
os.environ["DECK_DRY_RUN"] = "1"
sys.path.insert(0, str(DECK_DIR))

import bot_map_ingest
import collector
import server


class HomelabDeckV4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Seed a deterministic state.json with a self host and an Ollama host
        now = collector.now_iso()
        devices = [
            {
                "id": "test-host", "name": "test-host", "dns": "test-host.example.test",
                "subtitle": "Dashboard Host", "ip": "100.64.0.10", "lan_ip": "192.168.1.10",
                "group": "computers", "platform": "linux", "os": "linux", "kind": "desktop",
                "online": True, "connection": "This Server", "relay": "", "latency_ms": 0.1,
                "stats_source": "local", "metrics": {"cpu": 12.0, "ram_pct": 40.0, "disk_pct": 55.0},
            },
            {
                "id": "ollama-box", "name": "ollama-box", "dns": "ollama-box.example.test",
                "subtitle": "Ollama Host", "ip": "100.64.0.11", "lan_ip": "",
                "group": "computers", "platform": "linux", "os": "linux", "kind": "laptop",
                "online": True, "connection": "Direct", "relay": "", "latency_ms": 2.3,
                "stats_source": "none", "metrics": {},
            },
        ]
        server.COLLECTOR._decorate_devices(devices, "ollama-box", "test-host")
        collector.atomic_write_json(Path(TMP_DATA) / "state.json", {
            "generated_at": now,
            "server": {"id": "test-host", "name": "test-host", "demo": False},
            "summary": {"total": 2, "online": 2, "tailscale_total": 2, "tailscale_online": 2, "beszel_agents": 0},
            "devices": devices,
            "tailscale_peers": [],
            "ollama": {"host": "ollama-box", "online": True, "models": [{"name": "demo:8b"}], "loaded_models": [{"name": "demo:8b"}]},
        })
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DeckHandler)
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _req(self, method, path, body=None, headers=None):
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            h["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _json(self, method, path, body=None, headers=None):
        code, raw = self._req(method, path, body, headers)
        return code, json.loads(raw.decode("utf-8"))

    def _owner_headers(self):
        return {
            "Tailscale-User-Login": "owner@example.test",
            "X-Deck-Action": "1",
            "Origin": self.base,
        }

    def test_01_auth_and_device_controls_security(self):
        code, auth_ro = self._json("GET", "/api/auth")
        self.assertEqual(code, 200)
        self.assertFalse(auth_ro["is_owner"])

        code, auth_ow = self._json("GET", "/api/auth", headers={"Tailscale-User-Login": "owner@example.test"})
        self.assertEqual(code, 200)
        self.assertTrue(auth_ow["is_owner"])

        # Missing CSRF -> 403
        code, _ = self._json("POST", "/api/device-prefs", {"device_id": "test-host", "favorite": True},
                             headers={"Tailscale-User-Login": "owner@example.test"})
        self.assertEqual(code, 403)

        # Cross-origin -> 403
        code, _ = self._json("POST", "/api/device-prefs", {"device_id": "test-host", "favorite": True},
                             headers={**self._owner_headers(), "Origin": "https://evil.example"})
        self.assertEqual(code, 403)

        # Funnel -> 403
        code, _ = self._json("POST", "/api/device-prefs", {"device_id": "test-host", "favorite": True},
                             headers={**self._owner_headers(), "Tailscale-Funnel-Request": "?1"})
        self.assertEqual(code, 403)

        # Host power control OFF by default -> 403 even with owner + confirmation
        code, res = self._json("POST", "/api/device-action", {
            "device_id": "test-host", "action": "lock", "confirmed": True, "confirm_action": "lock", "dry_run": True
        }, headers=self._owner_headers())
        self.assertEqual(code, 403)
        self.assertIn("disabled", res["error"].lower())

        # Opt-in enabled + confirmed + dry_run -> 200
        orig_opt = server.ENABLE_HOST_POWER_CONTROLS
        try:
            server.ENABLE_HOST_POWER_CONTROLS = True
            code, res = self._json("POST", "/api/device-action", {
                "device_id": "test-host", "action": "lock", "confirmed": True, "confirm_action": "lock", "dry_run": True
            }, headers=self._owner_headers())
            self.assertEqual(code, 200)
            self.assertTrue(res["ok"] and res["dry_run"])

            # Missing confirmation -> 400
            code, _ = self._json("POST", "/api/device-action", {
                "device_id": "test-host", "action": "lock", "dry_run": True
            }, headers=self._owner_headers())
            self.assertEqual(code, 400)
        finally:
            server.ENABLE_HOST_POWER_CONTROLS = orig_opt

        # Ollama unload dry-run -> 200
        code, res = self._json("POST", "/api/device-action", {
            "device_id": "ollama-box", "action": "ollama_unload", "model": "demo:8b",
            "confirmed": True, "confirm_action": "ollama_unload", "dry_run": True
        }, headers=self._owner_headers())
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])

    def test_02_optional_bot_map_ingest_and_actions(self):
        # Disabled when unconfigured
        code, bm = self._json("GET", "/api/bot-map")
        self.assertEqual(code, 200)
        self.assertFalse(bm.get("enabled"))

        # Configure ingest token
        token = "test-sender-token-1234567890"
        collector.atomic_write_json(Path(TMP_DATA) / "bot-map-ingest.json", {
            "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            "source_ip": "100.64.0.99",
        })
        example = json.loads((ROOT / "examples" / "bot-map.example.json").read_text(encoding="utf-8"))
        example["generated_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        # Bad token -> 403
        code, _ = self._json("POST", "/api/bot-map/ingest", example, headers={
            "Authorization": "Bearer wrong", "X-Deck-Bot-Map": "1", "X-Forwarded-For": "100.64.0.99"
        })
        self.assertEqual(code, 403)

        # Valid ingest -> 200
        code, res = self._json("POST", "/api/bot-map/ingest", example, headers={
            "Authorization": f"Bearer {token}", "X-Deck-Bot-Map": "1", "X-Forwarded-For": "100.64.0.99"
        })
        self.assertEqual(code, 200)
        self.assertEqual(res["bots"], 2)

        # Older timestamp replay -> 409
        older = dict(example)
        older["generated_at"] = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")
        code, _ = self._json("POST", "/api/bot-map/ingest", older, headers={
            "Authorization": f"Bearer {token}", "X-Deck-Bot-Map": "1", "X-Forwarded-For": "100.64.0.99"
        })
        self.assertEqual(code, 409)

        # Read-only GET /api/bot-map strips details
        code, ro = self._json("GET", "/api/bot-map")
        self.assertEqual(code, 200)
        self.assertTrue(ro["enabled"])
        self.assertFalse(ro["owner_controls_available"])
        self.assertEqual(ro["handoffs"], [])
        self.assertEqual(ro["divisions"][0]["bots"][0]["agent_id"], "")

        # Owner GET /api/bot-map includes full details
        code, ow = self._json("GET", "/api/bot-map", headers={"Tailscale-User-Login": "owner@example.test"})
        self.assertEqual(code, 200)
        self.assertTrue(ow["owner_controls_available"])
        self.assertEqual(ow["divisions"][0]["bots"][0]["agent_id"], "example-ops-01")

        # POST /api/bot-action with configurable open URL template + replay protection
        orig_tpl = server.BOT_OPEN_URL_TEMPLATE
        try:
            server.BOT_OPEN_URL_TEMPLATE = "https://agents.example.test/open/{id}"
            payload = {
                "action": "open_bot", "bot_slug": "ops-coordinator", "target_kind": "bot",
                "target_label": "CI test", "action_id": "ci-nonce-0001", "dry_run": True
            }
            code, res = self._json("POST", "/api/bot-action", payload, headers=self._owner_headers())
            self.assertEqual(code, 200)
            self.assertEqual(res["open_url"], "https://agents.example.test/open/example-ops-01")

            # Replay same action_id -> 409
            code, _ = self._json("POST", "/api/bot-action", payload, headers=self._owner_headers())
            self.assertEqual(code, 409)

            # Unsafe scheme rejected by build_open_url
            self.assertEqual(bot_map_ingest.build_open_url("javascript:alert({id})", "abc"), "")
        finally:
            server.BOT_OPEN_URL_TEMPLATE = orig_tpl

    def test_03_themes_css_and_network_map(self):
        html = (DECK_DIR / "static" / "index.html").read_text(encoding="utf-8")
        css = (DECK_DIR / "static" / "styles.css").read_text(encoding="utf-8")
        for tid in ("sunset", "frost", "synthwave", "terminal", "ocean", "forest", "high-contrast"):
            self.assertIn(f'value="{tid}"', html)
            if tid != "sunset":
                self.assertIn(f'[data-theme="{tid}"]', css)

        # Network Map theme injection
        code, nm_raw = self._req("GET", "/network-map?theme=frost")
        self.assertEqual(code, 200)
        self.assertIn(b'"frost"', nm_raw)

        # CSS class coverage check (0 missing)
        proc = subprocess.run([sys.executable, str(ROOT / "tests" / "check_css.py")], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, f"check_css failed: {proc.stdout}\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
