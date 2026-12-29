"""Optional, token-protected ingestion and validation of generic Bot Map snapshots.

Homelab Deck hides the Bot Map tab unless one of these is configured:
  1. Demo mode (demo: true) — serves a built-in fictional example fleet.
  2. config.json "bot_map_file" — reads a local JSON file matching docs/bot-map-schema.md.
  3. Token-protected push to POST /api/bot-map/ingest — configured via DATA_DIR/bot-map-ingest.json
     containing {"token_sha256": "<64 hex>", "source_ip": "<allowed IP>"}.

This module can write only DATA_DIR/bot-map-synced.json and grants no device-control permissions.
"""
import hashlib
import hmac
import ipaddress
import json
import re
import threading
from datetime import datetime, timezone
from urllib.parse import quote

from collector import DATA_DIR, atomic_write_json, load_json

MAX_BYTES = 512 * 1024
LOCK = threading.Lock()
STATUSES = {"working", "active", "running", "online", "communicating", "waiting_on_owner", "idle", "paused", "error", "blocked"}
TASK_STATUSES = {"open", "done", "in_progress", "blocked", "paused"}
PRIORITIES = {"high", "medium", "low"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{2,80}$")
FORBIDDEN_SCHEMES = ("javascript:", "data:", "vbscript:", "file:")


def parse_time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Invalid timestamp")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return dt


def build_open_url(template: str, agent_id: str) -> str:
    """Safely expand a configured bot_open_url_template with {id}. Returns '' if invalid."""
    tpl = str(template or "").strip()
    aid = str(agent_id or "").strip()
    if not tpl or not aid or "{id}" not in tpl:
        return ""
    if not AGENT_ID_RE.fullmatch(aid):
        return ""
    lower = tpl.lower()
    if any(lower.startswith(bad) for bad in FORBIDDEN_SCHEMES) or any(ord(c) < 32 for c in tpl):
        return ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://", lower):
        return ""
    return tpl.replace("{id}", quote(aid, safe="._:-"))


def authorize(handler):
    """Return (authorized, response code). Disabled unless explicitly configured."""
    cfg = load_json(DATA_DIR / "bot-map-ingest.json", {})
    if not isinstance(cfg, dict):
        return False, 404
    expected = cfg.get("token_sha256")
    allowed_ip = cfg.get("source_ip")
    if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected) or not allowed_ip:
        return False, 404
    try:
        local = ipaddress.ip_address(handler.client_address[0]).is_loopback
        allowed = str(ipaddress.ip_address(allowed_ip))
    except ValueError:
        return False, 403
    h = handler.headers
    if (not local or h.get("Tailscale-Funnel-Request")
            or h.get("Origin") or h.get("Referer")
            or h.get("X-Deck-Bot-Map") != "1"):
        return False, 403
    forwarded = h.get_all("X-Forwarded-For") or []
    if len(forwarded) != 1 or forwarded[0].strip() != allowed:
        return False, 403
    auth = h.get_all("Authorization") or []
    if len(auth) != 1 or not auth[0].startswith("Bearer "):
        return False, 403
    token = auth[0][7:]
    if not token or len(token) > 256:
        return False, 403
    actual = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return (True, 200) if hmac.compare_digest(actual, expected) else (False, 403)


def require_keys(obj, keys):
    if not isinstance(obj, dict) or not set(obj).issubset(set(keys)):
        raise ValueError("Unexpected snapshot fields")


def count(value, max_val=1_000_000):
    if type(value) is not int or not 0 <= value <= max_val:
        raise ValueError("Invalid count")
    return value


def label(value, limit=100, allow_empty=False, allow_newlines=False):
    if not isinstance(value, str) or len(value) > limit or (not value and not allow_empty):
        raise ValueError("Invalid label")
    for c in value:
        code = ord(c)
        if code < 32 and not (allow_newlines and c in ("\n", "\t")):
            raise ValueError("Invalid control character in label")
    if any(c in value for c in ("<", ">")):
        raise ValueError("Invalid label characters")
    return value


def clean_slug(value, allow_empty=False):
    s = label(value, 80, allow_empty)
    if s and not SLUG_RE.fullmatch(s):
        raise ValueError("Invalid slug")
    return s


def clean_agent_id(value):
    if value in (None, ""):
        return ""
    if not isinstance(value, str) or not AGENT_ID_RE.fullmatch(value):
        raise ValueError("Invalid agent_id")
    return value


def clean_links(raw_links):
    if raw_links is None:
        return []
    if not isinstance(raw_links, list) or len(raw_links) > 12:
        raise ValueError("Invalid links")
    out = []
    for item in raw_links:
        require_keys(item, {"label", "url"})
        lbl = label(item.get("label"), 80)
        url = item.get("url")
        if not isinstance(url, str) or len(url) > 300 or any(ord(c) < 32 for c in url):
            raise ValueError("Invalid link URL")
        if any(url.lower().startswith(bad) for bad in FORBIDDEN_SCHEMES):
            raise ValueError("Unsupported link scheme")
        if not url.startswith(("https://", "http://", "vault:", "docs:")):
            raise ValueError("Unsupported link scheme")
        out.append({"label": lbl, "url": url})
    return out


def clean_tasks(raw_tasks):
    if raw_tasks is None:
        return []
    if not isinstance(raw_tasks, list) or len(raw_tasks) > 30:
        raise ValueError("Invalid tasks")
    out = []
    for t in raw_tasks:
        require_keys(t, {"id", "title", "status", "source", "completion_pct"})
        status = t.get("status", "open")
        if status not in TASK_STATUSES:
            raise ValueError("Invalid task status")
        out.append({
            "id": label(t.get("id", ""), 64, True),
            "title": label(t.get("title"), 220),
            "status": status,
            "source": label(t.get("source", ""), 64, True),
            "completion_pct": count(t.get("completion_pct", 0), 100),
        })
    return out


def clean_alerts(raw_alerts):
    if raw_alerts is None:
        return []
    if not isinstance(raw_alerts, list) or len(raw_alerts) > 15:
        raise ValueError("Invalid alerts")
    out = []
    for a in raw_alerts:
        require_keys(a, {"id", "title", "summary", "priority", "source_path"})
        prio = a.get("priority", "medium")
        if prio not in PRIORITIES:
            raise ValueError("Invalid alert priority")
        out.append({
            "id": label(a.get("id", ""), 64, True),
            "title": label(a.get("title"), 180),
            "summary": label(a.get("summary", ""), 340, True),
            "priority": prio,
            "source_path": label(a.get("source_path", ""), 200, True),
        })
    return out


def validate(data, check_window=True, dashboard_url=""):
    require_keys(data, {
        "mode", "generated_at", "generated_at_local", "dashboard_url",
        "note", "summary", "divisions", "needs_you", "handoffs"
    })
    generated = parse_time(data.get("generated_at"))
    if check_window:
        now = datetime.now(timezone.utc)
        age = (now - generated).total_seconds()
        if age < -120 or age > 300:
            raise ValueError("Snapshot timestamp is outside the accepted window")

    divisions = data.get("divisions")
    if not isinstance(divisions, list) or len(divisions) > 16:
        raise ValueError("Invalid divisions")
    clean_divisions, seen_bots, seen_divs = [], set(), set()
    totals = {"open_tasks": 0, "done_tasks": 0, "open_handoffs": 0, "needs_you": 0}
    status_counts = {}

    allowed_bot_keys = {
        "slug", "name", "title", "status", "reports_to", "direct_reports",
        "agent_id", "last_active_local", "completion_pct", "completion_basis",
        "purpose", "open_tasks", "done_tasks", "total_tasks", "open_handoffs",
        "needs_you", "activity_label", "tasks", "alerts", "links",
        "prompt_text", "details_redacted_reason"
    }

    for div in divisions:
        require_keys(div, {"id", "label", "lead", "bots"})
        did = clean_slug(div.get("id"))
        if did in seen_divs:
            raise ValueError("Duplicate division")
        seen_divs.add(did)
        bots = div.get("bots")
        if not isinstance(bots, list):
            raise ValueError("Invalid bots")
        clean_bots = []
        for b in bots:
            require_keys(b, allowed_bot_keys)
            slug = clean_slug(b.get("slug"))
            if slug in seen_bots:
                raise ValueError("Duplicate bot")
            seen_bots.add(slug)
            if len(seen_bots) > 200:
                raise ValueError("Too many bots")
            status = b.get("status", "idle")
            if status not in STATUSES:
                raise ValueError("Unknown bot status")
            needs = b.get("needs_you", False)
            if type(needs) is not bool:
                raise ValueError("Invalid attention flag")
            reports = clean_slug(b.get("reports_to", ""), True)
            raw_dr = b.get("direct_reports", [])
            if not isinstance(raw_dr, list) or len(raw_dr) > 40:
                raise ValueError("Invalid direct_reports")
            direct_reports = [clean_slug(r) for r in raw_dr]
            open_t = count(b.get("open_tasks", 0))
            done_t = count(b.get("done_tasks", 0))
            tot_t = count(b.get("total_tasks", open_t + done_t))
            comp_pct = count(b.get("completion_pct", round(done_t / tot_t * 100) if tot_t else 0), 100)
            open_h = count(b.get("open_handoffs", 0))
            aid = clean_agent_id(b.get("agent_id") or "")

            bot = {
                "slug": slug,
                "name": label(b.get("name")),
                "title": label(b.get("title", ""), 140, True),
                "status": status,
                "reports_to": reports,
                "direct_reports": direct_reports,
                "agent_id": aid,
                "last_active_local": label(b.get("last_active_local", ""), 40, True),
                "completion_pct": comp_pct,
                "completion_basis": label(b.get("completion_basis", ""), 140, True),
                "purpose": label(b.get("purpose", ""), 300, True),
                "open_tasks": open_t,
                "done_tasks": done_t,
                "total_tasks": tot_t,
                "open_handoffs": open_h,
                "needs_you": needs,
                "activity_label": label(b.get("activity_label", ""), 80, True),
                "tasks": clean_tasks(b.get("tasks")),
                "alerts": clean_alerts(b.get("alerts")),
                "links": clean_links(b.get("links")),
                "prompt_text": label(b.get("prompt_text", ""), 2600, True, allow_newlines=True),
                "details_redacted_reason": label(b.get("details_redacted_reason", ""), 160, True),
            }
            clean_bots.append(bot)
            status_counts[status] = status_counts.get(status, 0) + 1
            for k in ("open_tasks", "done_tasks", "open_handoffs"):
                totals[k] += bot[k]
            totals["needs_you"] += int(needs)
        clean_divisions.append({
            "id": did,
            "label": label(div.get("label") or did.replace("-", " ").title(), 80),
            "lead": clean_slug(div.get("lead", ""), True),
            "bots": clean_bots,
        })

    if not seen_bots:
        raise ValueError("Empty snapshot")

    raw_needs = data.get("needs_you", [])
    if not isinstance(raw_needs, list) or len(raw_needs) > 40:
        raise ValueError("Invalid needs_you")
    clean_needs = []
    for item in raw_needs:
        require_keys(item, {"id", "bot_slug", "bot_name", "agent_id", "division", "title", "summary", "priority", "source_path"})
        prio = item.get("priority", "medium")
        if prio not in PRIORITIES:
            raise ValueError("Invalid needs_you priority")
        clean_needs.append({
            "id": label(item.get("id", ""), 64, True),
            "bot_slug": clean_slug(item.get("bot_slug")),
            "bot_name": label(item.get("bot_name"), 100),
            "agent_id": clean_agent_id(item.get("agent_id") or ""),
            "division": label(item.get("division", ""), 40, True),
            "title": label(item.get("title"), 200),
            "summary": label(item.get("summary", ""), 360, True),
            "priority": prio,
            "source_path": label(item.get("source_path", ""), 200, True),
        })

    raw_handoffs = data.get("handoffs", [])
    if not isinstance(raw_handoffs, list) or len(raw_handoffs) > 40:
        raise ValueError("Invalid handoffs")
    clean_handoffs = []
    for h in raw_handoffs:
        require_keys(h, {"id", "from_bot", "to_bot", "status", "stale_open", "subject", "preview", "timestamp_local", "sha16"})
        if h.get("status") != "open" or type(h.get("stale_open")) is not bool:
            raise ValueError("Invalid handoff")
        clean_handoffs.append({
            "id": label(h.get("id", ""), 64, True),
            "from_bot": clean_slug(h.get("from_bot"), True),
            "to_bot": clean_slug(h.get("to_bot"), True),
            "status": "open",
            "stale_open": h.get("stale_open"),
            "subject": label(h.get("subject", ""), 140, True),
            "preview": label(h.get("preview", ""), 240, True),
            "timestamp_local": label(h.get("timestamp_local", ""), 40, True),
            "sha16": label(h.get("sha16", ""), 32, True),
        })

    tracked = totals["open_tasks"] + totals["done_tasks"]
    return {
        "enabled": True,
        "mode": "synced" if check_window else "file",
        "generated_at": generated.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "generated_at_local": label(data.get("generated_at_local", ""), 40, True),
        "dashboard_url": dashboard_url,
        "note": label(data.get("note", ""), 240, True),
        "summary": {
            "total_bots": len(seen_bots),
            "open_tasks": totals["open_tasks"],
            "done_tasks": totals["done_tasks"],
            "open_handoffs": totals["open_handoffs"],
            "needs_you": len(clean_needs) or totals["needs_you"],
            "completion_pct": round(totals["done_tasks"] / tracked * 100) if tracked else 0,
            "status_counts": status_counts,
        },
        "divisions": clean_divisions,
        "needs_you": clean_needs,
        "handoffs": clean_handoffs,
    }


def strip_for_readonly(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot
    out = dict(snapshot)
    out["needs_you"] = []
    out["handoffs"] = []
    out["owner_controls_available"] = False
    clean_divs = []
    for div in (snapshot.get("divisions") or []):
        d_copy = dict(div)
        bots_copy = []
        for b in (div.get("bots") or []):
            bots_copy.append({
                "slug": b.get("slug", ""),
                "name": b.get("name", ""),
                "title": b.get("title", ""),
                "status": b.get("status", "idle"),
                "reports_to": b.get("reports_to", ""),
                "direct_reports": [],
                "agent_id": "",
                "last_active_local": b.get("last_active_local", ""),
                "completion_pct": b.get("completion_pct", 0),
                "completion_basis": "",
                "purpose": "",
                "open_tasks": b.get("open_tasks", 0),
                "done_tasks": b.get("done_tasks", 0),
                "total_tasks": b.get("total_tasks", 0),
                "open_handoffs": b.get("open_handoffs", 0),
                "needs_you": bool(b.get("needs_you")),
                "activity_label": b.get("activity_label", ""),
                "tasks": [],
                "alerts": [],
                "links": [],
                "prompt_text": "",
                "details_redacted_reason": "Sign in as owner via Tailscale to inspect bot controls.",
            })
        d_copy["bots"] = bots_copy
        clean_divs.append(d_copy)
    out["divisions"] = clean_divs
    return out


def build_demo_bot_map() -> dict:
    iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return {
        "enabled": True,
        "mode": "demo",
        "owner_controls_available": True,
        "generated_at": iso,
        "generated_at_local": "",
        "dashboard_url": "",
        "note": "Demo Bot Map with fictional agents. Configure bot_map_file or /api/bot-map/ingest to connect your own.",
        "summary": {
            "total_bots": 6, "open_tasks": 7, "done_tasks": 24, "open_handoffs": 2, "needs_you": 2, "completion_pct": 77,
            "status_counts": {"working": 2, "communicating": 1, "waiting_on_owner": 2, "idle": 1},
        },
        "divisions": [
            {
                "id": "operations", "label": "Operations", "lead": "ops-coordinator",
                "bots": [
                    {
                        "slug": "ops-coordinator", "name": "Ops Coordinator", "title": "Fleet & Routine Lead",
                        "status": "working", "reports_to": "", "direct_reports": ["build-runner", "docs-keeper"],
                        "agent_id": "demo-agent-ops-01", "last_active_local": "Just now",
                        "completion_pct": 80, "completion_basis": "8 of 10 checklist items done",
                        "purpose": "Coordinates scheduled backups, health checks, and fleet rollups across the homelab.",
                        "open_tasks": 2, "done_tasks": 8, "total_tasks": 10, "open_handoffs": 1, "needs_you": False, "activity_label": "Active",
                        "tasks": [
                            {"id": "t1", "title": "Verify weekly encrypted backup restore drill", "status": "open", "source": "docs:ops/checklist.md", "completion_pct": 50},
                            {"id": "t2", "title": "Rotate local reverse-proxy TLS certificates", "status": "open", "source": "docs:ops/checklist.md", "completion_pct": 0},
                        ],
                        "alerts": [], "links": [{"label": "Runbook", "url": "docs:ops/README.md"}],
                        "prompt_text": "You coordinate homelab maintenance routines and summarize open tasks cleanly.",
                        "details_redacted_reason": "",
                    },
                    {
                        "slug": "build-runner", "name": "Build Runner", "title": "CI & Container Automation",
                        "status": "communicating", "reports_to": "ops-coordinator", "direct_reports": [],
                        "agent_id": "demo-agent-build-02", "last_active_local": "4m ago",
                        "completion_pct": 75, "completion_basis": "6 of 8 checklist items done",
                        "purpose": "Builds container images, runs smoke tests, and reports regressions.",
                        "open_tasks": 2, "done_tasks": 6, "total_tasks": 8, "open_handoffs": 1, "needs_you": False, "activity_label": "1 open handoff",
                        "tasks": [{"id": "t3", "title": "Pin base image digests in compose stack", "status": "open", "source": "docs:ci/tasks.md", "completion_pct": 40}],
                        "alerts": [], "links": [], "prompt_text": "You run automated build checks and flag failing dependencies.", "details_redacted_reason": "",
                    },
                    {
                        "slug": "docs-keeper", "name": "Docs Keeper", "title": "Runbook & Notes Maintainer",
                        "status": "idle", "reports_to": "ops-coordinator", "direct_reports": [],
                        "agent_id": "demo-agent-docs-03", "last_active_local": "2h ago",
                        "completion_pct": 100, "completion_basis": "4 of 4 checklist items done",
                        "purpose": "Keeps homelab runbooks and inventory notes tidy and up to date.",
                        "open_tasks": 0, "done_tasks": 4, "total_tasks": 4, "open_handoffs": 0, "needs_you": False, "activity_label": "Idle",
                        "tasks": [], "alerts": [], "links": [{"label": "Docs folder", "url": "docs:homelab/"}],
                        "prompt_text": "You keep architecture notes concise and accurate.", "details_redacted_reason": "",
                    },
                ],
            },
            {
                "id": "security", "label": "Security & Monitoring", "lead": "security-watcher",
                "bots": [
                    {
                        "slug": "security-watcher", "name": "Security Watcher", "title": "Patch & Exposure Auditor",
                        "status": "waiting_on_owner", "reports_to": "ops-coordinator", "direct_reports": [],
                        "agent_id": "demo-agent-sec-04", "last_active_local": "12m ago",
                        "completion_pct": 67, "completion_basis": "4 of 6 checklist items done",
                        "purpose": "Tracks OS security updates and verifies exposed services stay tailnet-only.",
                        "open_tasks": 2, "done_tasks": 4, "total_tasks": 6, "open_handoffs": 0, "needs_you": True, "activity_label": "Waiting on owner decision",
                        "tasks": [],
                        "alerts": [{"id": "a1", "title": "Approve weekend kernel reboot window for demo-nas", "summary": "Security patches are staged and ready; confirm a 10-minute maintenance window.", "priority": "high", "source_path": "docs:security/patches.md"}],
                        "links": [], "prompt_text": "", "details_redacted_reason": "Detailed security findings stay in local runbooks.",
                    }
                ],
            },
            {
                "id": "home", "label": "Home & Media", "lead": "home-assistant-agent",
                "bots": [
                    {
                        "slug": "home-assistant-agent", "name": "Home Automator", "title": "Sensors & Energy Tracker",
                        "status": "working", "reports_to": "", "direct_reports": ["media-curator"],
                        "agent_id": "demo-agent-home-05", "last_active_local": "1m ago",
                        "completion_pct": 67, "completion_basis": "2 of 3 checklist items done",
                        "purpose": "Monitors UPS battery state, power draw, and climate sensors.",
                        "open_tasks": 1, "done_tasks": 2, "total_tasks": 3, "open_handoffs": 0, "needs_you": False, "activity_label": "Active",
                        "tasks": [{"id": "t4", "title": "Calibrate UPS runtime alert threshold", "status": "open", "source": "docs:home/ups.md", "completion_pct": 25}],
                        "alerts": [], "links": [], "prompt_text": "You monitor home energy and UPS status and summarize anomalies.", "details_redacted_reason": "",
                    },
                    {
                        "slug": "media-curator", "name": "Media Curator", "title": "Storage & Transcode Helper",
                        "status": "waiting_on_owner", "reports_to": "home-assistant-agent", "direct_reports": [],
                        "agent_id": "demo-agent-media-06", "last_active_local": "35m ago",
                        "completion_pct": 0, "completion_basis": "No tracked tasks yet",
                        "purpose": "Watches NAS disk headroom and suggests archive cleanup.",
                        "open_tasks": 0, "done_tasks": 0, "total_tasks": 0, "open_handoffs": 0, "needs_you": True, "activity_label": "Waiting on owner decision",
                        "tasks": [],
                        "alerts": [{"id": "a2", "title": "Archive 42 GB of old camera clips on demo-nas", "summary": "Media volume is at 82% capacity; confirm moving clips older than 90 days to cold storage.", "priority": "medium", "source_path": "docs:home/storage.md"}],
                        "links": [], "prompt_text": "You track media library storage and suggest safe archival actions.", "details_redacted_reason": "",
                    },
                ],
            },
        ],
        "needs_you": [
            {"id": "a1", "bot_slug": "security-watcher", "bot_name": "Security Watcher", "agent_id": "demo-agent-sec-04", "division": "security", "title": "Approve weekend kernel reboot window for demo-nas", "summary": "Security patches are staged and ready; confirm a 10-minute maintenance window.", "priority": "high", "source_path": "docs:security/patches.md"},
            {"id": "a2", "bot_slug": "media-curator", "bot_name": "Media Curator", "agent_id": "demo-agent-media-06", "division": "home", "title": "Archive 42 GB of old camera clips on demo-nas", "summary": "Media volume is at 82% capacity; confirm moving clips older than 90 days to cold storage.", "priority": "medium", "source_path": "docs:home/storage.md"},
        ],
        "handoffs": [
            {"id": "h1", "from_bot": "build-runner", "to_bot": "ops-coordinator", "status": "open", "stale_open": False, "subject": "container-image-digest-update", "preview": "New image digests passed smoke tests and are ready for the Sunday maintenance window.", "timestamp_local": "10m ago", "sha16": "a1b2c3d4e5f60718"},
            {"id": "h2", "from_bot": "security-watcher", "to_bot": "ops-coordinator", "status": "open", "stale_open": True, "subject": "monthly-exposure-audit", "preview": "Details stay in local runbooks.", "timestamp_local": "2d ago", "sha16": "1928374655aabbcc"},
        ],
    }


def handle(handler, dashboard_url=""):
    handler.close_connection = True
    ok, code = authorize(handler)
    if not ok:
        return handler._send_json(code, {"ok": False, "error": "Bot Map update not allowed"})
    try:
        length = int(handler.headers.get("Content-Length") or "0")
    except ValueError:
        return handler._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
    if length <= 0 or length > MAX_BYTES:
        return handler._send_json(413 if length > MAX_BYTES else 400, {"ok": False, "error": "Invalid snapshot size"})
    try:
        raw = handler.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        cleaned = validate(data, check_window=True, dashboard_url=dashboard_url)
    except Exception:
        return handler._send_json(400, {"ok": False, "error": "Invalid Bot Map snapshot"})
    target = DATA_DIR / "bot-map-synced.json"
    with LOCK:
        existing = load_json(target, {})
        if isinstance(existing, dict) and existing.get("generated_at"):
            try:
                if parse_time(cleaned["generated_at"]) <= parse_time(existing["generated_at"]):
                    return handler._send_json(409, {"ok": False, "error": "Older or duplicate Bot Map snapshot"})
            except ValueError:
                pass
        atomic_write_json(target, cleaned)
    return handler._send_json(200, {"ok": True, "bots": cleaned["summary"]["total_bots"]})
