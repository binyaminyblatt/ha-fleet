[![License][license-shield]](LICENSE.md)
[![hacs][hacsbadge]][hacs]
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=binyaminyblatt&repository=ha-fleet&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ha_fleet)

<img align="left" width="80" height="80" src="custom_components/ha_fleet/brand/icon.png" alt="Home Assistant Fleet icon">

# Home Assistant Fleet (`ha_fleet`)

_Independent Home Assistant fleet management integration for loop-free Master <-> Slave bridging, asset/dashboard/pipeline/helper synchronization, default-deny WS/HTTP proxying, and Master-only remote site provisioning._

Originally derived from [`custom-components/remote_homeassistant`](https://github.com/custom-components/remote_homeassistant) (Apache-2.0), **Home Assistant Fleet** is developed independently for zero-YAML multi-site fleet management.

---

## Key Capabilities

### 1. Loop-Free Bidirectional Entity & Service Sync
- Relays entity states, attributes, cameras, repairs, and subscribed events over WebSocket with full `include` / `exclude` filtering by domain, entity, shell pattern (`sensor.*_battery`), label, or area.
- Tags relayed entities with `remote_origin` (`exclude_remote_entities: true` by default) so bidirectional Master <-> Slave links never re-export remote-originated entities or create `_2` feedback loops.
- Forwards entity actions and allowlisted proxy services (`service_prefix` + `services`) back to the owning instance.

### 2. Automatic Frontend JS Asset Sync (Slave)
- Enable `sync_assets` (and optional `sync_js_paths` such as `/local/bubby-lockdown.js`, `/markdown_library/markdown-library-card.js`, `/audiobookshelf_ui/audiobookshelf-player-card.js`) to automatically fetch Master's Lovelace JS resources and allowlisted integration JS files.
- Caches assets locally under `.storage/ha_fleet/assets/<entry_id>/` (mirroring `/local/*` into `www/` when present), serves them at their exact static paths, registers Lovelace resources, and calls `add_extra_js_url`.

### 3. Default-Deny WebSocket & HTTP Proxy Forwarding (Slave -> Master)
- Configure `ws_allowlist` (e.g., `markdown_library/*`, `audiobookshelf_ui/*`) and `http_allowlist` (e.g., `/api/markdown_library/*`, `/api/audiobookshelf_ui/*`) on Slave.
- Slave registers only the allowlisted WS commands and authenticated HTTP proxy routes locally and forwards them over its existing authenticated link to Master.
- **Default Deny:** Any WS command, HTTP route, entity, or service not explicitly allowlisted is rejected, keeping Master's integrations and API keys off Slave.

### 4. One-Way Dashboard, Voice Pipeline & Helper Sync (Master -> Slave)
- **Dashboards (`sync_dashboards`):** Syncs allowlisted dashboard `url_path`s (e.g. `grandparents-kitchen`), creating missing dashboards on Slave and preserving `title`, `icon`, `require_admin`, `show_in_sidebar`, and views/cards.
- **Assist Voice Pipelines (`sync_pipelines`, `pipeline_engine_map`):** Syncs allowlisted pipelines via `assist_pipeline/pipeline/list`, `create`, and `update` (`language`, `conversation_engine`, `conversation_language`, `stt_engine`, `stt_language`, `tts_engine`, `tts_language`, `tts_voice`, `wake_word_entity`, `prefer_local_intents`) with optional `master=slave` engine ID remapping.
- **Helpers (`sync_helpers`):** Syncs allowlisted `input_boolean`, `input_number`, `input_text`, and `input_select` definitions—and automatically creates missing helpers referenced by synced dashboards.
- **Dry Run & Rollback Snapshots:** Pass `dry_run: true` to `ha_fleet.sync_dashboards`, `ha_fleet.sync_pipelines`, or `ha_fleet.sync_all` to preview changes without writing. Real syncs save pre-overwrite snapshots in `.storage/ha_fleet/snapshots/<entry_id>/` for one-click restore via `ha_fleet.rollback_sync`.

### 5. Fleet Monitoring & Reconnect Auto-Sync
- `sensor.ha_fleet_local_time`: Updates every minute on each instance with local `HH:MM` state and `time_zone`, `utc_offset`, and `iso_timestamp` attributes for cross-timezone Master automations.
- `binary_sensor.<site>_connection_watchdog`: `connectivity` binary sensor reflecting the WebSocket link state.
- `sensor.<site>_last_sync`: Diagnostic timestamp sensor with `status` (`idle`, `ok`, `error`) and `last_error` attributes.
- Automatically runs `sync_all` when a Slave reconnects after being offline (and optionally on a `sync_interval` in minutes).

### 6. Master-Only Remote Provisioning & LLM / MCP Tools
When **`master_control`** is enabled on a **Master -> Slave** link (never on Slave -> Master links):
- **`ha_fleet.remote_config_flow`:** Start, step through, or abort Config Flows and Options Flows on Slave.
- **`ha_fleet.remote_hacs_add_repo` & `ha_fleet.remote_hacs_install`:** Add custom HACS repositories and install/update packages on Slave.
- **`ha_fleet.remote_restart`:** Restart a Slave instance remotely.
- **`ha_fleet.provision_site`:** Chain HACS add/install -> optional restart -> Config Flows -> `sync_helpers` -> `sync_all` in a single call.
- **LLM / MCP API (`ha_fleet_sites`):** Exposes `list_sites`, `sync_site`, `provision_hacs`, `configure_integration`, `restart_site`, and `provision_site` tools to Home Assistant's LLM/Assist layer on Master only.

---

## Installation

Install **Home Assistant Fleet** on both Master and Slave instances:

1. **Via HACS (Recommended):** Click the **Open repository in HACS** badge above (or add `https://github.com/binyaminyblatt/ha-fleet` as a custom Integration repository in HACS), install, and restart Home Assistant.
2. **Manual:** Copy `custom_components/ha_fleet` into your Home Assistant `config/custom_components/` directory and restart.

## Configuration (100% UI)

1. On each instance, go to **Settings → Devices & services → Add integration → Home Assistant Fleet** and choose **Setup as remote node** (so the peer can discover it).
2. Create a long-lived access token on the peer (**User Profile → Security**).
3. Add a connection via **Add integration → Home Assistant Fleet → Add a remote node** (`host`, `port`, `secure`, `verify_ssl`, `access_token`).
4. Open **Configure** on the entry to adjust all 5 UI steps:
   - **Step 1/5:** Prefixes, proxy services, camera interval
   - **Step 2/5:** Only / Never entity, domain, label, and area filters
   - **Step 3/5:** Threshold filters
   - **Step 4/5:** Subscribed events
   - **Step 5/5 (Bridge Sync & Proxy):** `exclude_remote_entities`, `sync_assets`, `sync_js_paths`, `ws_allowlist`, `http_allowlist`, `sync_dashboards`, `sync_pipelines`, `sync_helpers`, `pipeline_engine_map`, `sync_interval`, and `master_control`

---

## Services

| Service | Description |
|---|---|
| `ha_fleet.reload` | Reload YAML configuration entries |
| `ha_fleet.sync_assets` | Fetch and register Lovelace & allowlisted JS assets |
| `ha_fleet.sync_dashboards` | Sync allowlisted dashboards (supports `dry_run: true`) |
| `ha_fleet.sync_pipelines` | Sync allowlisted Assist voice pipelines (supports `dry_run: true`) |
| `ha_fleet.sync_helpers` | Sync allowlisted `input_*` helpers |
| `ha_fleet.sync_all` | Run asset, dashboard, pipeline, and helper sync together |
| `ha_fleet.rollback_sync` | Restore a dashboard or pipeline from its `.storage` snapshot |
| `ha_fleet.remote_config_flow` | *(Master-only)* Start/step/abort Config & Options Flows on Slave |
| `ha_fleet.remote_hacs_add_repo` | *(Master-only)* Add a custom HACS repository on Slave |
| `ha_fleet.remote_hacs_install` | *(Master-only)* Install/update a HACS repository on Slave |
| `ha_fleet.remote_restart` | *(Master-only)* Restart a Slave instance |
| `ha_fleet.provision_site` | *(Master-only)* End-to-end site provisioning pipeline |

---

## Compatibility, Attribution & License

- **Home Assistant:** `2024.12.0` or later.
- **License:** Apache-2.0 ([LICENSE.md](LICENSE.md)).
- **Attribution:** Derived from [`custom-components/remote_homeassistant`](https://github.com/custom-components/remote_homeassistant) under the Apache License 2.0. All original copyright and license notices are retained; modified files carry modification notices per Apache-2.0 Section 4(b).

[hacs]: https://github.com/hacs/integration
[hacsbadge]: https://img.shields.io/badge/HACS-Custom-orange.svg?style=for-the-badge
[license-shield]: https://img.shields.io/github/license/binyaminyblatt/ha-fleet.svg?style=for-the-badge
