# Optional Bot Map Schema

Homelab Deck's **Bot Map** tab is **hidden by default** on live installs (and shown automatically in `--demo` mode with fictional example agents).

Enable it in either of two ways:

1. **Local JSON file** — set `"bot_map_file": "examples/bot-map.example.json"` (or an absolute path) in `config.json`.
2. **Token-protected HTTP push** — create `<DATA_DIR>/bot-map-ingest.json`:
   ```json
   {
     "token_sha256": "<64-char lowercase hex SHA-256 of your bearer token>",
     "source_ip": "100.64.0.2"
   }
   ```
   Then `POST /api/bot-map/ingest` over Tailscale Serve with:
   - `Authorization: Bearer <token>`
   - `X-Deck-Bot-Map: 1`
   - `Content-Type: application/json`

## Configurable Agent Deep Links

To enable the **Open Agent** button in the Bot Inspector and Needs You cards, set `bot_open_url_template` in `config.json` using `{id}` as the placeholder for each bot's `agent_id`:

```json
{
  "bot_open_url_template": "https://agents.example.com/open/{id}",
  "bot_dashboard_url": "https://agents.example.com"
}
```

Custom app schemes (such as `mybot://agent?id={id}`) are also supported. Unsafe schemes (`javascript:`, `data:`, `vbscript:`, `file:`) are rejected.

## JSON Format

See [`examples/bot-map.example.json`](../examples/bot-map.example.json) for a complete, valid file.

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `mode` | string | No | `"file"` or `"synced"` |
| `generated_at` | ISO-8601 string with timezone | Yes | For `/api/bot-map/ingest`, must be within [-120s, +300s] of server UTC time and strictly newer than the previous push. |
| `divisions` | array (1–16) | Yes | Each has `id` (slug), `label`, `lead` (optional slug), and `bots` array. |
| `divisions[].bots[]` | object | Yes | `slug`, `name`, `status` (`working`, `communicating`, `waiting_on_owner`, `idle`, `paused`), `open_tasks`, `done_tasks`, `total_tasks`, `open_handoffs`, `needs_you`, plus optional `title`, `agent_id`, `purpose`, `completion_pct`, `direct_reports`, `tasks`, `alerts`, `links`, `prompt_text`, `details_redacted_reason`. |
| `needs_you` | array (0–40) | No | Items waiting on owner review (`id`, `bot_slug`, `bot_name`, `agent_id`, `division`, `title`, `summary`, `priority`, `source_path`). |
| `handoffs` | array (0–40) | No | Open inter-agent handoffs (`id`, `from_bot`, `to_bot`, `status: "open"`, `stale_open`, `subject`, `preview`, `timestamp_local`, `sha16`). |

## Privacy & Access Control

- `GET /api/bot-map` **fails closed**: when a viewer is not authenticated as the Tailscale owner, `agent_id`, `tasks`, `alerts`, `prompt_text`, `links`, `needs_you`, and `handoffs` are stripped server-side.
- `POST /api/bot-action` requires owner Tailscale authentication, `X-Deck-Action: 1` CSRF header, same-origin check, fixed action allowlist (`open_bot`, `copy_prompt`, `copy_link`), and a unique `action_id` nonce (replays within 10 minutes return `409 Conflict`).
