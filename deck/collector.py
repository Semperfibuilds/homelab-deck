#!/usr/bin/env python3
"""
Homelab Deck Collector
Polls Tailscale (every 10s), local host stats, an optional Beszel Hub, optional LAN devices
(ping-only), and optional Ollama metadata (read-only). Writes atomic JSON files to DATA_DIR.

Site-specific settings come from environment variables or a JSON config file
(see config.example.json). Nothing about any particular network is hard-coded.
"""

import http.client
import json
import os
import platform as py_platform
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

IS_WINDOWS = os.name == "nt"
APP_DIR = Path(__file__).resolve().parent.parent
def _default_data_dir() -> str:
    if os.environ.get("DATA_DIR"):
        return os.environ["DATA_DIR"]
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return str(Path(base) / "HomelabDeck" / "data")
    if Path("/.dockerenv").exists():
        return "/data"
    return str(Path.home() / ".local" / "share" / "homelab-deck" / "data")


def _config_candidates() -> list[Path]:
    out = []
    if os.environ.get("HOMELAB_DECK_CONFIG"):
        out.append(Path(os.environ["HOMELAB_DECK_CONFIG"]))
    out.append(APP_DIR / "config.json")
    if IS_WINDOWS:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        out.append(Path(base) / "HomelabDeck" / "config.json")
    else:
        out.append(Path.home() / ".config" / "homelab-deck" / "config.json")
    return out


def load_config() -> tuple[dict, str]:
    for cand in _config_candidates():
        try:
            if cand.is_file():
                with open(cand, "r", encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data, str(cand)
        except Exception as e:
            print(f"[config] could not read {cand}: {e}", flush=True)
    return {}, ""


CONFIG, CONFIG_PATH = load_config()


def cfg(env_name: str, key: str, default):
    """Environment variable wins, then config file, then default."""
    if env_name and os.environ.get(env_name) not in (None, ""):
        return os.environ[env_name]
    val = CONFIG.get(key)
    return default if val in (None, "") else val


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


DATA_DIR = Path(_default_data_dir())
TAILSCALE_SOCK = os.environ.get("TAILSCALE_SOCK", "/run/tailscale/tailscaled.sock")
HOST_PROC = Path(os.environ.get("HOST_PROC", "/host/proc"))
HOST_ROOT = os.environ.get("HOST_ROOT", "/host/root")
BESZEL_URL = str(cfg("BESZEL_URL", "beszel_url", "")).rstrip("/")
if BESZEL_URL.lower() in ("off", "disabled", "none"):
    BESZEL_URL = ""
BESZEL_EMAIL = str(cfg("BESZEL_EMAIL", "beszel_email", ""))
BESZEL_PASSWORD = str(cfg("BESZEL_PASSWORD", "beszel_password", ""))
# Ollama is optional. "auto" probes this computer and online Tailscale peers on port 11434.
OLLAMA_SETTING = str(cfg("OLLAMA_URL", "ollama_url", "auto")).strip()
if OLLAMA_SETTING.lower() in ("off", "disabled", "none", "false"):
    OLLAMA_SETTING = "off"
OLLAMA_URL = "" if OLLAMA_SETTING.lower() == "auto" else OLLAMA_SETTING.rstrip("/")
OLLAMA_HOST_LABEL = str(cfg("OLLAMA_HOST_LABEL", "ollama_label", ""))
DEMO_MODE = _truthy(os.environ.get("HOMELAB_DECK_DEMO", CONFIG.get("demo", False)))
OWNER_TAILSCALE_LOGIN = str(cfg("OWNER_TAILSCALE_LOGIN", "owner_tailscale_login", "")).strip().lower()
ENABLE_HOST_POWER_CONTROLS = _truthy(cfg("ENABLE_HOST_POWER_CONTROLS", "enable_host_power_controls", False))
BOT_MAP_FILE = str(cfg("BOT_MAP_FILE", "bot_map_file", "")).strip()
BOT_OPEN_URL_TEMPLATE = str(cfg("BOT_OPEN_URL_TEMPLATE", "bot_open_url_template", "")).strip()
BOT_DASHBOARD_URL = str(cfg("BOT_DASHBOARD_URL", "bot_dashboard_url", "")).strip()
DEVICE_LABELS = {str(k).lower(): str(v) for k, v in (CONFIG.get("device_labels") or {}).items()}
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "10"))
HISTORY_MAX_POINTS = int(os.environ.get("HISTORY_MAX_POINTS", "540"))  # 90 min @ 10s

def _lan_devices() -> list[dict]:
    """Optional LAN-only devices (router, gateway, NAS...) from config lan_devices."""
    out = []
    for i, item in enumerate(CONFIG.get("lan_devices") or []):
        if not isinstance(item, dict) or not item.get("ip"):
            continue
        name = str(item.get("name") or item["ip"])
        kind = str(item.get("kind") or "router")
        slug = "lan-" + "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
        out.append({
            "id": slug or f"lan-{i}",
            "name": name,
            "subtitle": str(item.get("subtitle") or f"LAN device · {item['ip']}"),
            "ip": str(item["ip"]),
            "group": "network",
            "platform": "network",
            "kind": kind if kind in ("router", "gateway") else "router",
            "stats_source": "ping",
        })
    return out


LAN_DEVICES = _lan_devices()


_NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}


def _detect_tailscale_socket() -> str:
    """Use a non-default tailscaled socket only when the default one is absent."""
    if IS_WINDOWS or os.path.exists("/var/run/tailscale/tailscaled.sock") or py_platform.system() == "Darwin":
        return ""
    for cand in (
        Path.home() / ".local" / "share" / "tailscale" / "tailscaled.sock",
        Path("/var/run/tailscaled.socket"),
        Path("/tmp/tailscaled.sock"),
    ):
        if cand.exists():
            return str(cand)
    return ""


def tailscale_cmd(*args: str) -> list[str]:
    cmd = [tailscale_bin()]
    sock = os.environ.get("TAILSCALE_SOCKET") or _detect_tailscale_socket()
    if sock:
        cmd += ["--socket", sock]
    return cmd + list(args)


def tailscale_bin() -> str:
    """Locate the Tailscale CLI (Windows installs it outside PATH for some shells)."""
    env_bin = os.environ.get("TAILSCALE_BIN")
    if env_bin and os.path.exists(env_bin):
        return env_bin
    found = shutil.which("tailscale")
    if found:
        return found
    for cand in (
        r"C:\Program Files\Tailscale\tailscale.exe",
        r"C:\Program Files (x86)\Tailscale\tailscale.exe",
        "/usr/bin/tailscale",
        "/usr/local/bin/tailscale",
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    ):
        if os.path.exists(cand):
            return cand
    return "tailscale"


def device_label(slug: str, default: str) -> str:
    return DEVICE_LABELS.get(slug.lower(), default)


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, unix_socket_path: str, timeout: float = 5.0):
        super().__init__("local-tailscaled.sock", timeout=timeout)
        self.unix_socket_path = unix_socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.unix_socket_path)
        self.sock = sock


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def atomic_write_json(path: Path, payload: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))
    os.replace(tmp, path)


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def fetch_tailscale_status() -> dict:
    if os.path.exists(TAILSCALE_SOCK):
        try:
            conn = UnixHTTPConnection(TAILSCALE_SOCK, timeout=5.0)
            conn.request("GET", "/localapi/v0/status", headers={"Host": "local-tailscaled.sock"})
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            if resp.status == 200:
                return json.loads(raw.decode("utf-8"))
        except Exception as e:
            print(f"[collector] tailscaled socket error: {e}", flush=True)
    # Fallback to CLI
    try:
        out = subprocess.check_output(tailscale_cmd("status", "--json"), timeout=8, stderr=subprocess.DEVNULL, **_NO_WINDOW)
        return json.loads(out.decode("utf-8"))
    except Exception as e:
        print(f"[collector] tailscale cli error: {e}", flush=True)
        return {}


def ping_host(ip: str) -> tuple[bool, float | None]:
    """ICMP ping via the OS ping tool (Linux/macOS and Windows syntax)."""
    if not ip:
        return False, None
    try:
        if IS_WINDOWS:
            cmd = ["ping", "-n", "1", "-w", "1000", ip]
        elif py_platform.system() == "Darwin":
            cmd = ["ping", "-c", "1", "-W", "1000", ip]
        else:
            cmd = ["ping", "-c", "1", "-W", "1", ip]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=4, errors="replace", **_NO_WINDOW)
        out = proc.stdout or ""
        if IS_WINDOWS:
            # Windows ping exits 0 even for "Destination host unreachable"; require a TTL reply.
            if "TTL=" not in out.upper():
                return False, None
            m = re.search(r"time[=<]\s*(\d+(?:\.\d+)?)\s*ms", out, re.IGNORECASE)
            if m:
                return True, round(float(m.group(1)), 1)
            if re.search(r"time<\s*1\s*ms", out, re.IGNORECASE):
                return True, 0.5
            return True, None
        if proc.returncode == 0:
            for token in out.split():
                if token.startswith("time="):
                    try:
                        return True, round(float(token.split("=", 1)[1]), 1)
                    except ValueError:
                        return True, None
            return True, None
        return False, None
    except Exception:
        return False, None


def tailscale_ping(target: str) -> tuple[bool, float | None]:
    """Latency to a Tailscale peer via 'tailscale ping' (works through DERP relays too)."""
    if not target:
        return False, None
    try:
        proc = subprocess.run(
            tailscale_cmd("ping", "--c", "1", "--timeout", "3s", target),
            capture_output=True, text=True, timeout=6, errors="replace", **_NO_WINDOW,
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        m = re.search(r"pong from .*? in ([\d.]+)\s*(ms|s)", out)
        if m:
            val = float(m.group(1))
            if m.group(2) == "s":
                val *= 1000.0
            return True, round(val, 1)
        return False, None
    except Exception:
        return False, None


class PsutilHostStats:
    """Cross-platform local CPU, RAM, Disk, Uptime via psutil (used on Windows, or anywhere psutil works)."""

    def __init__(self):
        import psutil  # noqa: F401  (raises if missing -> caller falls back)
        self.psutil = psutil
        psutil.cpu_percent(interval=None)  # prime the counter

    def sample(self) -> dict:
        ps = self.psutil
        stats: dict = {}
        try:
            stats["cpu"] = round(float(ps.cpu_percent(interval=None)), 1)
        except Exception:
            pass
        try:
            vm = ps.virtual_memory()
            stats["ram_total_gb"] = round(vm.total / (1024 ** 3), 1)
            stats["ram_used_gb"] = round((vm.total - vm.available) / (1024 ** 3), 1)
            stats["ram_pct"] = round(float(vm.percent), 1)
        except Exception:
            pass
        try:
            stats["uptime_sec"] = int(time.time() - ps.boot_time())
        except Exception:
            pass
        try:
            la = os.getloadavg()
            stats["load_avg"] = f"{la[0]:.2f} {la[1]:.2f} {la[2]:.2f}"
        except Exception:
            pass
        try:
            root = os.environ.get("LOCAL_DISK") or (os.environ.get("SystemDrive", "C:") + "\\" if IS_WINDOWS else "/")
            du = ps.disk_usage(root)
            stats["disk_total_gb"] = round(du.total / (1024 ** 3), 1)
            stats["disk_free_gb"] = round(du.free / (1024 ** 3), 1)
            stats["disk_used_gb"] = round(du.used / (1024 ** 3), 1)
            stats["disk_pct"] = round(float(du.percent), 1)
        except Exception:
            pass
        return stats


def make_local_stats():
    if IS_WINDOWS or not Path("/proc/stat").exists():
        try:
            return PsutilHostStats()
        except Exception as e:
            print(f"[collector] psutil unavailable ({e}); local stats limited", flush=True)
    return LocalHostStats()


class LocalHostStats:
    """Reads Linux host CPU, RAM, Disk, Uptime, Load directly from /proc (mounted at /host/proc)."""

    def __init__(self):
        self._prev_total = 0
        self._prev_idle = 0

    def sample(self) -> dict:
        proc = HOST_PROC if HOST_PROC.exists() else Path("/proc")
        root = HOST_ROOT if os.path.exists(HOST_ROOT) else "/"
        stats: dict = {}

        # CPU %
        try:
            with open(proc / "stat", "r", encoding="utf-8") as f:
                line = f.readline().strip()
            parts = [int(x) for x in line.split()[1:9]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            if self._prev_total > 0 and total > self._prev_total:
                dt = total - self._prev_total
                di = idle - self._prev_idle
                stats["cpu"] = round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
            else:
                stats["cpu"] = 0.0
            self._prev_total = total
            self._prev_idle = idle
        except Exception:
            pass

        # Memory
        try:
            mem = {}
            with open(proc / "meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        mem[k.strip()] = int(v.strip().split()[0])  # kB
            total_kb = mem.get("MemTotal", 0)
            avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
            used_kb = max(0, total_kb - avail_kb)
            if total_kb > 0:
                stats["ram_total_gb"] = round(total_kb / 1048576.0, 1)
                stats["ram_used_gb"] = round(used_kb / 1048576.0, 1)
                stats["ram_pct"] = round((used_kb / total_kb) * 100.0, 1)
        except Exception:
            pass

        # Uptime
        try:
            with open(proc / "uptime", "r", encoding="utf-8") as f:
                stats["uptime_sec"] = int(float(f.read().split()[0]))
        except Exception:
            pass

        # Load average
        try:
            with open(proc / "loadavg", "r", encoding="utf-8") as f:
                parts = f.read().split()
                stats["load_avg"] = f"{parts[0]} {parts[1]} {parts[2]}"
        except Exception:
            pass

        # Disk
        try:
            st = os.statvfs(root)
            total_b = st.f_blocks * st.f_frsize
            free_b = st.f_bavail * st.f_frsize
            used_b = total_b - (st.f_bfree * st.f_frsize)
            if total_b > 0:
                stats["disk_total_gb"] = round(total_b / (1024 ** 3), 1)
                stats["disk_free_gb"] = round(free_b / (1024 ** 3), 1)
                stats["disk_used_gb"] = round(used_b / (1024 ** 3), 1)
                stats["disk_pct"] = round((used_b / total_b) * 100.0, 1)
        except Exception:
            pass

        return stats


class BeszelClient:
    """Optional Beszel Hub (PocketBase) client to pull live metrics from Linux/Windows/macOS agents."""

    def __init__(self):
        self.token: str | None = None
        self.token_at: float = 0.0
        self.last_error: str | None = None
        self.connected: bool = False

    def _request(self, path: str, method: str = "GET", body: dict | None = None, auth: bool = True) -> dict | None:
        url = f"{BESZEL_URL}{path}"
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self.token:
            headers["Authorization"] = self.token
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                self.token = None
            self.last_error = f"HTTP {e.code}"
            return None
        except Exception as e:
            self.last_error = str(e)
            return None

    def _ensure_auth(self) -> bool:
        if self.token and (time.time() - self.token_at) < 3600:
            return True
        if not BESZEL_EMAIL or not BESZEL_PASSWORD:
            return False
        for endpoint in (
            "/api/collections/_superusers/auth-with-password",
            "/api/collections/users/auth-with-password",
        ):
            res = self._request(
                endpoint,
                method="POST",
                body={"identity": BESZEL_EMAIL, "password": BESZEL_PASSWORD},
                auth=False,
            )
            if res and res.get("token"):
                self.token = res["token"]
                self.token_at = time.time()
                return True
        return False

    def fetch_systems(self) -> dict[str, dict]:
        """Returns mapping of lowercase hostname/host -> normalized stats dict."""
        if not BESZEL_URL:
            return {}
        if not self._ensure_auth():
            self.connected = False
            return {}
        res = self._request("/api/collections/systems/records?perPage=100")
        if not res or "items" not in res:
            self.connected = False
            return {}
        self.connected = True
        self.last_error = None
        out: dict[str, dict] = {}
        for item in res.get("items", []):
            name = (item.get("name") or "").strip().lower()
            host = (item.get("host") or "").strip().lower()
            info = item.get("info") or {}
            status = item.get("status") or ""
            stats = {
                "beszel_id": item.get("id"),
                "beszel_status": status,
                "cpu": _num(info.get("cpu")),
                "ram_pct": _num(info.get("mp")),
                "disk_pct": _num(info.get("dp")),
                "uptime_sec": _int(info.get("u")),
                "cpu_model": info.get("m") or "",
                "cores": info.get("c"),
                "threads": info.get("t"),
                "kernel": info.get("k") or "",
                "agent_version": info.get("v") or "",
            }
            # Pull latest 1m system_stats record for exact GB values if available
            sys_id = item.get("id")
            if sys_id and status == "up":
                sres = self._request(
                    f"/api/collections/system_stats/records?filter=(system='{sys_id}')&sort=-created&perPage=1"
                )
                if sres and sres.get("items"):
                    st = sres["items"][0].get("stats") or {}
                    if _num(st.get("cpu")) is not None:
                        stats["cpu"] = round(float(st["cpu"]), 1)
                    if _num(st.get("mp")) is not None:
                        stats["ram_pct"] = round(float(st["mp"]), 1)
                    if _num(st.get("m")) is not None:
                        stats["ram_total_gb"] = round(float(st["m"]), 1)
                    if _num(st.get("mu")) is not None:
                        stats["ram_used_gb"] = round(float(st["mu"]), 1)
                    if _num(st.get("d")) is not None:
                        stats["disk_total_gb"] = round(float(st["d"]), 1)
                    if _num(st.get("du")) is not None:
                        stats["disk_used_gb"] = round(float(st["du"]), 1)
                        if stats.get("disk_total_gb"):
                            stats["disk_free_gb"] = round(max(0.0, stats["disk_total_gb"] - stats["disk_used_gb"]), 1)
                    if _num(st.get("dp")) is not None:
                        stats["disk_pct"] = round(float(st["dp"]), 1)
            if name:
                out[name] = stats
            if host:
                out[host] = stats
        return out


def _num(v):
    try:
        return round(float(v), 1) if v is not None else None
    except Exception:
        return None


def _int(v):
    try:
        return int(float(v)) if v is not None else None
    except Exception:
        return None


_OLLAMA_FOUND = {"url": "", "label": "", "checked": 0.0}


def _ollama_ok(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def resolve_ollama() -> tuple[str, str]:
    """Return (url, label) of the Ollama server to show, or ('', '') if none.

    Configured ollama_url / OLLAMA_URL wins. With the default "auto", check this
    computer on port 11434, then each online Tailscale peer on port 11434.
    """
    global OLLAMA_URL
    if OLLAMA_SETTING == "off":
        return "", ""
    if OLLAMA_SETTING.lower() != "auto":
        url = OLLAMA_SETTING.rstrip("/")
        label = OLLAMA_HOST_LABEL or (url.split("//", 1)[-1].split(":")[0].split(".")[0])
        OLLAMA_URL = url
        return url, label
    now = time.time()
    if _OLLAMA_FOUND["url"] and (now - _OLLAMA_FOUND["checked"]) < 60:
        return _OLLAMA_FOUND["url"], _OLLAMA_FOUND["label"]
    if _OLLAMA_FOUND["url"] and _ollama_ok(_OLLAMA_FOUND["url"]):
        _OLLAMA_FOUND["checked"] = now
        return _OLLAMA_FOUND["url"], _OLLAMA_FOUND["label"]
    candidates = [("http://127.0.0.1:11434", socket.gethostname() or "this computer")]
    ts = fetch_tailscale_status()
    for p in (ts.get("Peer") or {}).values():
        if not p.get("Online"):
            continue
        dns = (p.get("DNSName") or "").rstrip(".")
        host = p.get("HostName") or dns
        if host.lower() == "funnel-ingress-node":
            continue
        target = dns or next((ip for ip in (p.get("TailscaleIPs") or []) if "." in ip), "")
        if target:
            candidates.append((f"http://{target}:11434", host))
    for url, label in candidates:
        if _ollama_ok(url):
            _OLLAMA_FOUND.update({"url": url, "label": OLLAMA_HOST_LABEL or label, "checked": now})
            OLLAMA_URL = url
            return url, _OLLAMA_FOUND["label"]
    _OLLAMA_FOUND.update({"url": "", "label": "", "checked": now})
    OLLAMA_URL = ""
    return "", ""


def fetch_ollama_metadata() -> dict:
    """Read-only metadata poll (/api/tags and /api/ps). Never loads a model."""
    url, label = resolve_ollama()
    result = {
        "host": label,
        "url": url,
        "configured": OLLAMA_SETTING != "off",
        "found": bool(url),
        "online": False,
        "models": [],
        "loaded_models": [],
        "checked_at": now_iso(),
    }
    if not url:
        return result
    try:
        with urllib.request.urlopen(f"{url}/api/tags", timeout=3.5) as resp:
            tags = json.loads(resp.read().decode("utf-8"))
        result["online"] = True
        for m in tags.get("models", []):
            details = m.get("details") or {}
            size_gb = round((m.get("size") or 0) / (1024 ** 3), 2)
            result["models"].append({
                "name": m.get("name"),
                "size_gb": size_gb,
                "parameter_size": details.get("parameter_size") or "",
                "quantization": details.get("quantization_level") or "",
                "family": details.get("family") or "",
            })
    except Exception:
        return result

    try:
        with urllib.request.urlopen(f"{url}/api/ps", timeout=3.5) as resp:
            ps = json.loads(resp.read().decode("utf-8"))
        for m in ps.get("models", []):
            result["loaded_models"].append({
                "name": m.get("name"),
                "size_vram_gb": round((m.get("size_vram") or 0) / (1024 ** 3), 2),
                "expires_at": m.get("expires_at") or "",
            })
    except Exception:
        pass
    return result


def local_lan_ip() -> str:
    """Best-effort LAN IPv4 of this host (no packets sent)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 80))  # UDP connect sends no packets
            ip = s.getsockname()[0]
        finally:
            s.close()
        return "" if ip.startswith("100.") else ip
    except Exception:
        return ""


def classify_platform(os_name: str) -> tuple[str, str, str]:
    """Returns (platform_label, group, device_kind)."""
    o = (os_name or "").lower()
    if "win" in o:
        return "windows", "computers", "desktop"
    if "mac" in o or "darwin" in o:
        return "macos", "computers", "mac"
    if "ios" in o or "iphone" in o or "ipad" in o:
        return "ios", "mobile", "phone"
    if "android" in o:
        return "android", "mobile", "phone"
    return "linux", "computers", "server"


def short_dns(dns_name: str, fallback: str) -> str:
    if dns_name:
        return dns_name.rstrip(".").split(".")[0]
    return fallback


class Collector:
    def __init__(self):
        self.local_stats = make_local_stats()
        self.beszel = BeszelClient()
        self.prev_tx_rx: dict[str, tuple[int, int, float]] = {}
        self.prev_online: dict[str, bool] = {}
        self.prev_conn_type: dict[str, str] = {}
        self.ping_cache: dict[str, tuple[bool, float | None, float]] = {}
        self.history: dict = load_json(DATA_DIR / "history.json", {"devices": {}, "peers": {}})
        self.activity: list = load_json(DATA_DIR / "activity.json", [])
        self.ollama_cache: dict = {}
        self.ollama_at: float = 0.0
        self.owner_login: str = OWNER_TAILSCALE_LOGIN
        self.prefs: dict = load_json(DATA_DIR / "device_prefs.json", {})
        self.lock = threading.Lock()

    def record_activity(self, kind: str, title: str, detail: str, device: str = "", actor: str = "") -> None:
        entry = {
            "ts": now_iso(),
            "kind": kind,
            "title": title,
            "detail": detail,
            "device": device,
            "actor": actor,
        }
        with self.lock:
            self.activity.insert(0, entry)
            self.activity = self.activity[:150]
            atomic_write_json(DATA_DIR / "activity.json", self.activity)

    def update_pref(self, device_id: str, changes: dict) -> dict:
        with self.lock:
            cur = dict(self.prefs.get(device_id) or {})
            if "favorite" in changes:
                cur["favorite"] = bool(changes["favorite"])
            if "hidden" in changes:
                cur["hidden"] = bool(changes["hidden"])
            if "custom_name" in changes:
                name = str(changes.get("custom_name") or "").strip()[:80]
                if name:
                    cur["custom_name"] = name
                else:
                    cur.pop("custom_name", None)
            self.prefs[device_id] = cur
            atomic_write_json(DATA_DIR / "device_prefs.json", self.prefs)
            return dict(cur)

    def ping_device_now(self, device_id: str) -> dict:
        state = load_json(DATA_DIR / "state.json", {})
        dev = next((d for d in (state.get("devices") or []) if d.get("id") == device_id), None)
        if not dev:
            return {"ok": False, "error": "Device not found"}
        if DEMO_MODE:
            ms = dev.get("latency_ms") or 12.4
            return {"ok": True, "online": bool(dev.get("online", True)), "latency_ms": ms, "device_id": device_id}
        ip = dev.get("ip") or dev.get("lan_ip") or ""
        if not ip:
            return {"ok": False, "error": "Device has no reachable IP"}
        use_ts = str(dev.get("connection") or "") in ("Direct", "Relay")
        ok, ms = tailscale_ping(ip) if use_ts else (False, None)
        if not ok:
            ok, ms = ping_host(ip)
        self.ping_cache[ip] = (ok, ms, time.time())
        return {"ok": True, "online": ok, "latency_ms": ms, "device_id": device_id}

    def _decorate_devices(self, devices: list[dict], ollama_host: str, self_id: str) -> None:
        ol_key = str(ollama_host or "").strip().lower()
        for d in devices:
            did = str(d.get("id") or "")
            is_self = (did == self_id) or (d.get("connection") in ("This Server", "This host"))
            d["is_self"] = is_self
            p = self.prefs.get(did) or {}
            d["favorite"] = bool(p.get("favorite", False))
            d["hidden"] = bool(p.get("hidden", False))
            if p.get("custom_name"):
                d["custom_name"] = str(p["custom_name"])
            controls = ["ping", "copy_ip", "favorite", "rename", "hide"]
            if d.get("dns"):
                controls.append("copy_dns")
            if is_self and ENABLE_HOST_POWER_CONTROLS:
                controls.extend(["lock", "sleep", "restart"])
            if ol_key and (did.lower() == ol_key or str(d.get("name") or "").lower() == ol_key):
                controls.extend(["ollama_speedtest", "ollama_unload"])
            d["controls"] = controls

    def _cached_ping(self, ip: str, ttl: float = 30.0, use_tailscale: bool = False) -> tuple[bool, float | None]:
        now = time.time()
        cached = self.ping_cache.get(ip)
        if cached and (now - cached[2]) < ttl:
            return cached[0], cached[1]
        ok, ms = (False, None)
        if use_tailscale:
            ok, ms = tailscale_ping(ip)
        if not ok:
            ok, ms = ping_host(ip)
        self.ping_cache[ip] = (ok, ms, now)
        return ok, ms

    def collect_once(self) -> dict:
        if DEMO_MODE:
            return self.collect_demo()
        ts_now = time.time()
        iso_now = now_iso()
        ts_raw = fetch_tailscale_status()
        local = self.local_stats.sample()
        beszel_map = self.beszel.fetch_systems()

        if (ts_now - self.ollama_at) >= 15.0 or not self.ollama_cache:
            self.ollama_cache = fetch_ollama_metadata()
            self.ollama_at = ts_now

        devices: list[dict] = []
        peers_traffic: list[dict] = []

        self_node = ts_raw.get("Self") or {}
        if not OWNER_TAILSCALE_LOGIN:
            uid = self_node.get("UserID")
            users = ts_raw.get("User") or {}
            uinfo = users.get(str(uid)) if uid is not None else None
            if isinstance(uinfo, dict) and uinfo.get("LoginName"):
                self.owner_login = str(uinfo["LoginName"]).strip().lower()
        fallback_host = socket.gethostname() or "localhost"
        self_dns = (self_node.get("DNSName") or "").rstrip(".")
        self_host = self_node.get("HostName") or fallback_host
        self_ips = self_node.get("TailscaleIPs") or []
        self_ip4 = next((ip for ip in self_ips if "." in ip), self_ips[0] if self_ips else "")
        self_id = short_dns(self_dns, self_host).lower().replace(" ", "-")
        self_os = self_node.get("OS") or py_platform.system().lower()
        self_platform, _self_group, self_kind = classify_platform(self_os)
        if "laptop" in self_id:
            self_kind = "laptop"

        # 1. Self device (the computer running Homelab Deck)
        self_beszel = beszel_map.get(self_host.lower()) or beszel_map.get(self_ip4) or {}
        self_metrics = {**self_beszel, **local}
        devices.append({
            "id": self_id,
            "name": self_host,
            "dns": self_dns,
            "subtitle": device_label(self_id, f"{self_platform.capitalize()} · Dashboard Host"),
            "ip": self_ip4,
            "lan_ip": local_lan_ip(),
            "group": "computers",
            "platform": self_platform,
            "os": self_os,
            "kind": self_kind,
            "online": True,
            "connection": "This Server",
            "relay": "",
            "latency_ms": 0.1,
            "stats_source": "local+beszel" if self_beszel else "local",
            "metrics": self_metrics,
        })
        self._append_device_history(self_id, iso_now, self_metrics.get("cpu"), self_metrics.get("ram_pct"))

        # 2. Tailscale Peers (Windows, Linux, macOS, iOS, Android — auto-discovered!)
        peer_dict = ts_raw.get("Peer") or {}
        for _key, p in peer_dict.items():
            host = p.get("HostName") or "unknown"
            dns = (p.get("DNSName") or "").rstrip(".")
            slug = short_dns(dns, host).lower().replace(" ", "-")
            ips = p.get("TailscaleIPs") or []
            ip4 = next((ip for ip in ips if "." in ip), ips[0] if ips else "")
            os_name = p.get("OS") or "linux"
            # Tailscale Funnel ingress relays show up as peers named funnel-ingress-node; they are not devices.
            if host.lower() == "funnel-ingress-node" or short_dns(dns, host).lower() == "funnel-ingress-node":
                continue
            platform, group, kind = classify_platform(os_name)
            if "laptop" in slug or "macbook" in slug:
                kind = "laptop"
            elif "tab" in slug or "ipad" in slug:
                kind = "tablet"

            online = bool(p.get("Online", False))
            cur_addr = p.get("CurAddr") or ""
            relay = p.get("Relay") or ""
            if not online:
                conn = "Offline"
            elif cur_addr:
                conn = "Direct"
            else:
                conn = "Relay"

            tx_b = int(p.get("TxBytes") or 0)
            rx_b = int(p.get("RxBytes") or 0)
            tx_rate = 0.0
            rx_rate = 0.0
            prev = self.prev_tx_rx.get(slug)
            if prev:
                dt = max(1.0, ts_now - prev[2])
                tx_rate = max(0.0, (tx_b - prev[0]) / dt)
                rx_rate = max(0.0, (rx_b - prev[1]) / dt)
            self.prev_tx_rx[slug] = (tx_b, rx_b, ts_now)

            # Latency check for online peers (cached 30s): tailscale ping first, ICMP fallback
            latency_ms = None
            if online and ip4:
                _ok, latency_ms = self._cached_ping(ip4, ttl=30.0, use_tailscale=True)

            # Beszel enrichment for any computer with a Beszel agent
            b_stats = beszel_map.get(host.lower()) or beszel_map.get(slug) or beszel_map.get(ip4) or {}
            has_beszel = bool(b_stats and b_stats.get("beszel_status") == "up")
            metrics = b_stats if has_beszel else {}

            # Detect state transitions for Activity tab
            if slug in self.prev_online and self.prev_online[slug] != online:
                self.record_activity(
                    "status",
                    f"{host} went {'online' if online else 'offline'}",
                    f"{platform.upper()} · {ip4} ({conn})",
                    device=host,
                )
            elif online and slug in self.prev_conn_type and self.prev_conn_type[slug] != conn and self.prev_conn_type[slug] != "Offline":
                self.record_activity(
                    "tailscale",
                    f"{host} switched to {conn}",
                    f"Previous: {self.prev_conn_type[slug]} · Relay: {relay or 'none'}",
                    device=host,
                )
            self.prev_online[slug] = online
            self.prev_conn_type[slug] = conn

            subtitle = device_label(slug, f"{platform.capitalize()} · {dns or ip4}")
            devices.append({
                "id": slug,
                "name": host,
                "dns": dns,
                "subtitle": subtitle,
                "ip": ip4,
                "group": group,
                "platform": platform,
                "os": os_name,
                "kind": kind,
                "online": online,
                "connection": conn,
                "relay": relay,
                "latency_ms": latency_ms,
                "stats_source": "beszel" if has_beszel else "tailscale",
                "metrics": metrics,
                "tx_bytes": tx_b,
                "rx_bytes": rx_b,
            })

            if has_beszel:
                self._append_device_history(slug, iso_now, metrics.get("cpu"), metrics.get("ram_pct"))

            peers_traffic.append({
                "id": slug,
                "name": host,
                "ip": ip4,
                "platform": platform,
                "online": online,
                "connection": conn,
                "relay": relay,
                "tx_bytes": tx_b,
                "rx_bytes": rx_b,
                "tx_rate_bps": round(tx_rate, 1),
                "rx_rate_bps": round(rx_rate, 1),
            })
            self._append_peer_history(slug, iso_now, round(tx_rate, 1), round(rx_rate, 1))

        # 3. LAN Network devices (ping-only)
        for lan in LAN_DEVICES:
            ok, ms = self._cached_ping(lan["ip"], ttl=20.0)
            lid = lan["id"]
            if lid in self.prev_online and self.prev_online[lid] != ok:
                self.record_activity(
                    "network",
                    f"{lan['name']} {'reachable' if ok else 'unreachable'}",
                    f"LAN ping {lan['ip']}" + (f" ({ms} ms)" if ms is not None else ""),
                    device=lan["name"],
                )
            self.prev_online[lid] = ok
            devices.append({
                **lan,
                "dns": "",
                "os": "firmware",
                "online": ok,
                "connection": "LAN" if ok else "Offline",
                "relay": "",
                "latency_ms": ms,
                "metrics": {},
            })

        # Sort devices nicely: Self first, then Windows/macOS/Linux online, then offline
        def dev_sort_key(d):
            if d["id"] == self_id:
                return (0, d["name"].lower())
            if d["group"] == "computers":
                prio = 2
                return (prio if d["online"] else 4, d["name"].lower())
            if d["group"] == "mobile":
                return (3 if d["online"] else 5, d["name"].lower())
            return (6 if d["online"] else 7, d["name"].lower())

        devices.sort(key=dev_sort_key)
        peers_traffic.sort(key=lambda p: (0 if p["online"] else 1, -(p["tx_bytes"] + p["rx_bytes"]), p["name"].lower()))

        self._decorate_devices(devices, (self.ollama_cache or {}).get("host", ""), self_id)
        state = {
            "generated_at": iso_now,
            "server": {
                "id": self_id,
                "name": self_host,
                "dns": self_dns,
                "ip": self_ip4,
                "tailnet": (ts_raw.get("MagicDNSSuffix") or ""),
                "demo": DEMO_MODE,
                "beszel_connected": self.beszel.connected,
                "beszel_url": BESZEL_URL,
                "beszel_error": self.beszel.last_error,
            },
            "summary": {
                "total": len(devices),
                "online": sum(1 for d in devices if d["online"]),
                "tailscale_total": len(peers_traffic) + 1,
                "tailscale_online": sum(1 for p in peers_traffic if p["online"]) + 1,
                "beszel_agents": sum(1 for d in devices if "beszel" in d.get("stats_source", "")),
            },
            "devices": devices,
            "tailscale_peers": peers_traffic,
            "ollama": self.ollama_cache,
        }

        topology = build_onefile_topology(state)

        with self.lock:
            atomic_write_json(DATA_DIR / "state.json", state)
            atomic_write_json(DATA_DIR / "history.json", self.history)
            atomic_write_json(DATA_DIR / "topology.json", topology)

        return state

    # ---------------------------------------------------------------- demo --
    def collect_demo(self) -> dict:
        """Obviously fake sample data so people can try the dashboard without Tailscale."""
        import math
        import random
        ts_now = time.time()
        iso_now = now_iso()
        tick = int(ts_now // 10)

        def wave(seed: int, base: float, amp: float) -> float:
            return round(max(0.0, min(100.0, base + amp * math.sin(tick / 6.0 + seed) + random.uniform(-2, 2))), 1)

        demo_devices = [
            # id, name, platform, group, kind, online, conn, relay, cpu base, ram base
            ("demo-server", "demo-server", "linux", "computers", "server", True, "This Server", "", 18, 46),
            ("demo-desktop", "demo-desktop", "windows", "computers", "desktop", True, "Direct", "", 32, 58),
            ("demo-laptop", "demo-laptop", "macos", "computers", "laptop", True, "Direct", "", 12, 41),
            ("demo-mini", "demo-mini-pc", "linux", "computers", "server", False, "Offline", "", None, None),
            ("demo-phone", "demo-phone", "android", "mobile", "phone", True, "Relay", "demo",
             None, None),
            ("demo-tablet", "demo-tablet", "ios", "mobile", "tablet", True, "Direct", "", None, None),
            ("demo-iphone", "demo-iphone", "ios", "mobile", "phone", False, "Offline", "", None, None),
        ]
        devices = []
        peers = []
        for i, (did, name, plat, group, kind, online, conn, relay, cpu_b, ram_b) in enumerate(demo_devices):
            metrics = {}
            source = "tailscale"
            if cpu_b is not None and online:
                cpu = wave(i, cpu_b, 10)
                ram = wave(i + 3, ram_b, 4)
                metrics = {
                    "cpu": cpu, "ram_pct": ram,
                    "ram_total_gb": [16.0, 32.0, 16.0][i % 3],
                    "ram_used_gb": round([16.0, 32.0, 16.0][i % 3] * ram / 100, 1),
                    "disk_total_gb": 512.0, "disk_free_gb": 300.0 - i * 20, "disk_used_gb": 212.0 + i * 20,
                    "disk_pct": round((212.0 + i * 20) / 512.0 * 100, 1),
                    "uptime_sec": 86400 * (i + 1) + 3600 * 3 + tick * 10,
                }
                source = "local" if conn == "This Server" else "demo"
                self._append_device_history(did, iso_now, cpu, ram)
            ip = f"100.64.0.{10 + i}"
            devices.append({
                "id": did, "name": name, "dns": f"{did}.demo.example", "subtitle": f"DEMO · {plat.capitalize()} sample device",
                "ip": ip, "group": group, "platform": plat, "os": plat, "kind": kind, "online": online,
                "connection": conn, "relay": relay, "latency_ms": (round(1 + i * 3.7, 1) if online else None),
                "stats_source": source, "metrics": metrics,
            })
            if conn != "This Server":
                tx = round(max(0.0, 40000 * (1 + math.sin(tick / 5.0 + i))) if online else 0.0, 1)
                rx = round(max(0.0, 90000 * (1 + math.cos(tick / 7.0 + i))) if online else 0.0, 1)
                peers.append({
                    "id": did, "name": name, "ip": ip, "platform": plat, "online": online, "connection": conn,
                    "relay": relay, "tx_bytes": int(tx * 600), "rx_bytes": int(rx * 600),
                    "tx_rate_bps": tx, "rx_rate_bps": rx,
                })
                self._append_peer_history(did, iso_now, tx, rx)
        for j, (lid, lname, lip, kind) in enumerate([
            ("lan-demo-router", "demo-router", "192.0.2.1", "router"),
            ("lan-demo-gateway", "demo-gateway", "198.51.100.1", "gateway"),
        ]):
            devices.append({
                "id": lid, "name": lname, "subtitle": f"DEMO · LAN device · {lip}", "ip": lip,
                "group": "network", "platform": "network", "kind": kind, "stats_source": "ping",
                "dns": "", "os": "firmware", "online": True, "connection": "LAN", "relay": "",
                "latency_ms": 1.0 + j, "metrics": {},
            })
        self._decorate_devices(devices, "demo-laptop", "demo-server")
        state = {
            "generated_at": iso_now,
            "server": {
                "id": "demo-server", "name": "demo-server", "dns": "demo-server.demo.example",
                "ip": "100.64.0.10", "tailnet": "demo.example", "demo": True,
                "beszel_connected": False, "beszel_url": "", "beszel_error": None,
            },
            "summary": {
                "total": len(devices),
                "online": sum(1 for d in devices if d["online"]),
                "tailscale_total": len(peers) + 1,
                "tailscale_online": sum(1 for p in peers if p["online"]) + 1,
                "beszel_agents": 0,
            },
            "devices": devices,
            "tailscale_peers": peers,
            "ollama": {
                "host": "demo-laptop", "url": "", "configured": True, "found": True, "online": True,
                "models": [
                    {"name": "demo-model:8b", "size_gb": 4.9, "parameter_size": "8B", "quantization": "Q4_K_M", "family": "demo"},
                    {"name": "demo-coder:14b", "size_gb": 9.0, "parameter_size": "14B", "quantization": "Q4_K_M", "family": "demo"},
                ],
                "loaded_models": [], "checked_at": iso_now,
            },
        }
        if not self.activity:
            self.activity = [
                {"ts": iso_now, "kind": "status", "title": "demo-phone went online", "detail": "DEMO · ANDROID · 100.64.0.14 (Relay)", "device": "demo-phone"},
                {"ts": iso_now, "kind": "tailscale", "title": "demo-laptop switched to Direct", "detail": "DEMO · Previous: Relay", "device": "demo-laptop"},
            ]
        topology = build_onefile_topology(state)
        with self.lock:
            atomic_write_json(DATA_DIR / "state.json", state)
            atomic_write_json(DATA_DIR / "history.json", self.history)
            atomic_write_json(DATA_DIR / "topology.json", topology)
            atomic_write_json(DATA_DIR / "activity.json", self.activity)
        return state

    def _append_device_history(self, dev_id: str, ts: str, cpu, ram) -> None:
        if cpu is None and ram is None:
            return
        bucket = self.history.setdefault("devices", {}).setdefault(dev_id, [])
        bucket.append({"t": ts, "cpu": cpu, "ram": ram})
        if len(bucket) > HISTORY_MAX_POINTS:
            del bucket[:-HISTORY_MAX_POINTS]

    def _append_peer_history(self, peer_id: str, ts: str, tx_r: float, rx_r: float) -> None:
        bucket = self.history.setdefault("peers", {}).setdefault(peer_id, [])
        bucket.append({"t": ts, "tx": tx_r, "rx": rx_r})
        if len(bucket) > HISTORY_MAX_POINTS:
            del bucket[:-HISTORY_MAX_POINTS]


def build_onefile_topology(state: dict) -> dict:
    """Generates a The-One-File (Networkening) topology-state JSON from live state.

    Layout is computed automatically:
      top row    : optional LAN devices (routers, gateways) from config
      center     : the computer running Homelab Deck (hub)
      below      : every other Tailscale device, in rows
    """
    nodes: dict = {}
    positions: dict = {}
    sizes: dict = {}
    styles: dict = {}
    edges: list = []
    now_s = state.get("generated_at", now_iso())
    server = state.get("server") or {}
    hub_id = server.get("id") or "hub"
    devices = state.get("devices", [])
    lan = [d for d in devices if d.get("group") == "network"]
    others = [d for d in devices if d.get("group") != "network" and d["id"] != hub_id]

    cx = 1650
    lan_y = 360
    hub_y = 1000 if lan else 420
    row_y0 = hub_y + 700
    per_row = 5
    spacing = 560

    lan_ids = [d["id"] for d in lan]
    for i, d in enumerate(lan):
        positions[d["id"]] = {"x": cx + int((i - (len(lan) - 1) / 2) * 900), "y": lan_y}
    positions[hub_id] = {"x": cx, "y": hub_y}
    for i, d in enumerate(others):
        row, col = divmod(i, per_row)
        in_row = min(per_row, len(others) - row * per_row)
        positions[d["id"]] = {"x": cx + int((col - (in_row - 1) / 2) * spacing), "y": row_y0 + row * 520}

    shape_map = {
        "gateway": "firewall",
        "router": "router",
        "server": "server",
        "desktop": "server",
        "laptop": "server",
        "mac": "server",
        "phone": "circle",
        "tablet": "circle",
    }

    for d in devices:
        nid = d["id"]
        metrics = d.get("metrics") or {}
        notes = [
            f"Platform: {d.get('platform', 'unknown').upper()}",
            f"Connection: {d.get('connection', '')}" + (f" ({d['relay']})" if d.get("relay") else ""),
            f"Stats source: {d.get('stats_source', 'tailscale')}",
        ]
        if d.get("dns"):
            notes.append(f"MagicDNS: {d['dns']}")
        if metrics.get("cpu") is not None:
            notes.append(f"CPU: {metrics['cpu']}% | RAM: {metrics.get('ram_pct', '?')}%")
        if d.get("latency_ms") is not None:
            notes.append(f"Latency: {d['latency_ms']} ms")
        nodes[nid] = {
            "name": d["name"],
            "ip": d.get("ip") or "",
            "role": d.get("subtitle") or d.get("platform", ""),
            "shape": shape_map.get(d.get("kind", "circle"), "circle"),
            "tags": [d.get("platform", "device"), d.get("group", "computers")],
            "layer": "layer1" if d.get("group") == "network" else "layer2",
            "notes": notes,
            "ping": {
                "enabled": True,
                "protocol": "http",
                "port": "",
                "status": "online" if d.get("online") else "offline",
                "responseTime": d.get("latency_ms"),
                "lastCheck": now_s,
            },
        }
        sizes[nid] = 110 if nid == hub_id else 90
        accent = "#5eead4" if d.get("online") else "#64748b"
        styles[nid] = {"all": {"circleColor": "#281d3f", "borderColor": accent}}

    # LAN chain (left to right), last LAN device -> hub
    for a_id, b_id in zip(lan_ids, lan_ids[1:]):
        edges.append({
            "id": f"edge-lan-{a_id}-{b_id}", "from": a_id, "to": b_id, "label": "LAN",
            "color": "#f4a261", "width": 3, "routing": "straight", "type": "main", "lineStyle": "solid",
        })
    if lan_ids and hub_id in nodes:
        edges.append({
            "id": "edge-lan-hub", "from": lan_ids[-1], "to": hub_id, "label": "LAN",
            "color": "#5eead4", "width": 3, "routing": "straight", "type": "main", "lineStyle": "solid",
        })
    for d in others:
        conn = d.get("connection", "Offline")
        color = "#5eead4" if conn == "Direct" else ("#c084fc" if conn == "Relay" else "#475569")
        edges.append({
            "id": f"edge-ts-{d['id']}", "from": hub_id, "to": d["id"],
            "label": conn if not d.get("relay") else f"Relay ({d['relay']})",
            "color": color, "width": 2, "routing": "curved", "type": "main",
            "lineStyle": "solid" if d.get("online") else "dashed",
        })

    tailnet = server.get("tailnet") or ""
    demo_tag = " · DEMO DATA" if server.get("demo") else ""
    rects = []
    texts = []
    if lan:
        xs = [positions[i]["x"] for i in lan_ids]
        rects.append({
            "id": "zone-lan", "x": min(xs) - 420, "y": lan_y - 200,
            "width": (max(xs) - min(xs)) + 840, "height": 420,
            "color": "#f4a261", "style": "filled", "lineStyle": "dashed",
            "borderColor": "#f4a261", "borderWidth": 2, "notes": ["Home LAN"],
        })
        texts.append({
            "id": "txt-lan", "content": "HOME LAN" + demo_tag, "x": min(xs) - 380, "y": lan_y - 150,
            "fontSize": 28, "color": "#f4a261", "fontWeight": "bold",
        })
    ts_ids = [hub_id] + [d["id"] for d in others]
    ts_ids = [i for i in ts_ids if i in positions]
    xs = [positions[i]["x"] for i in ts_ids] or [cx]
    ys = [positions[i]["y"] for i in ts_ids] or [hub_y]
    zone_top = hub_y - 320
    rects.append({
        "id": "zone-tailnet", "x": min(xs) - 420, "y": zone_top,
        "width": max(1600, (max(xs) - min(xs)) + 840), "height": (max(ys) - zone_top) + 360,
        "color": "#c084fc", "style": "filled", "lineStyle": "solid",
        "borderColor": "#c084fc", "borderWidth": 2,
        "notes": [f"Tailscale mesh{" · " + tailnet if tailnet else ""} (Windows, Linux, Apple, Android)"],
    })
    texts.append({
        "id": "txt-ts", "content": ("TAILSCALE MESH" + (f" · {tailnet}" if tailnet else "")) + demo_tag,
        "x": min(xs) - 380, "y": zone_top + 50,
        "fontSize": 28, "color": "#d8b4fe", "fontWeight": "bold",
    })

    return {
        "nodeData": nodes,
        "edgeData": {"list": edges},
        "rectData": {"list": rects},
        "textData": {"list": texts},
        "edgeLegend": {
            "#5eead4": "Direct / LAN",
            "#c084fc": "Tailscale Relay (DERP)",
            "#f4a261": "LAN link",
            "#475569": "Offline",
        },
        "zoneLegend": {},
        "zonePresets": {},
        "nodePositions": positions,
        "nodeSizes": sizes,
        "nodeStyles": styles,
        "iconCache": {},
        "page": {
            "title": "Homelab Deck · Network Map",
            "background": "",
            "topbarBg": "rgba(24, 17, 41, 0.92)",
            "topbarBorder": "#3b2c59",
            "panel": "#1a132c",
            "panelAlt": "#23193b",
            "accent": "#c084fc",
            "sidebarBg": "#1a132c",
            "btnBg": "#281d42",
            "btnText": "#f1e8ff",
            "tagFill": "#2e214d",
            "tagText": "#f1e8ff",
            "tagBorder": "#594385",
            "inputBg": "#181129",
            "inputText": "#f1e8ff",
            "inputBorder": "#3b2c59",
            "inputFont": "Inter, system-ui, sans-serif",
            "inputFontSize": 14,
            "toolbarBg": "#1d1431",
            "toolbarBorder": "#3b2c59",
            "toolbarText": "#cbbbe8",
            "toolbarBtnBg": "#281d42",
            "toolbarBtnText": "#f1e8ff",
            "minimapDots": "#c084fc",
            "canvasHintEnabled": False,
            "canvasHintText": "",
            "canvasHintBg": "#1d1431",
            "canvasHintColor": "#cbbbe8",
            "danger": "#fb7185",
            "textMain": "#f8f4ff",
            "textSoft": "#cbbbe8",
            "topbarHeight": 64,
            "sidebarWidth": 360,
            "mobileFooterHeight": 20,
            "sidebarCollapsed": True,
            "nodeFill": "#281d3f",
            "nodeStroke": "#7c5ba8",
            "nodeTitle": "#f8f4ff",
            "nodeSub": "#cbbbe8",
            "nodeTitleSize": 26,
            "nodeSubSize": 18,
            "nodeFont": "Inter, system-ui, sans-serif",
            "defaultEdge": "#7c5ba8",
            "selectionHandle": "#f4a261",
            "selectionHandleSize": 8,
            "groupIndicator": "#5eead4",
            "canvasGradientTop": "#2c1e4a",
            "canvasGradientBottom": "#120c21",
            "canvasBorder": "#4c3673",
            "canvasGrid": "#3c2a5e",
            "canvasGridSize": 50,
            "mappingMode": "network",
        },
        "canvas": {"zoom": 0.88, "panX": 40, "panY": 20},
    }


def run_loop(collector: Collector) -> None:
    print(f"[collector] starting loop every {POLL_INTERVAL}s -> {DATA_DIR}", flush=True)
    while True:
        try:
            collector.collect_once()
        except Exception as e:
            print(f"[collector] error: {e}", flush=True)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    c = Collector()
    run_loop(c)
