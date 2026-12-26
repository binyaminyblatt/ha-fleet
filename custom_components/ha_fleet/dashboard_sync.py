"""One-way Lovelace dashboard synchronization from Master to Slave."""
from __future__ import annotations

import copy
import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .allowlist import normalize_allowlist
from .const import CONF_MASTER_CONTROL, CONF_SYNC_DASHBOARDS
from .fleet_hub import async_call_local_ws
from .helper_sync import extract_helper_refs
from .snapshots import async_load_snapshot, async_save_snapshot

_LOGGER = logging.getLogger(__name__)


class DashboardSyncManager:
    """Pulls allowlisted Lovelace dashboards from Master and writes them to Slave."""

    def __init__(self, hass: HomeAssistant, entry: Any, remote: Any) -> None:
        """Initialize the dashboard sync manager."""
        self._hass = hass
        self._entry = entry
        self._remote = remote
        self.last_referenced_helpers: set[str] = set()

    @property
    def allowlist(self) -> list[str]:
        """Return the explicit dashboard url_path allowlist."""
        return normalize_allowlist(self._entry.options.get(CONF_SYNC_DASHBOARDS, []))

    async def _call_local_ws(self, msg: dict[str, Any]) -> Any:
        """Invoke a local websocket_api handler directly with admin context."""
        return await async_call_local_ws(self._hass, msg)

    async def _sanitize_dashboard_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Strip unknown Master user UUIDs from view['visible'] so Slave users can see views."""
        views = config.get("views")
        if not isinstance(views, list):
            return config
        try:
            local_user_ids = {u.id for u in await self._hass.auth.async_get_users()}
        except Exception:  # pylint: disable=broad-except
            local_user_ids = set()

        cleaned = copy.deepcopy(config)
        for view in cleaned.get("views", []):
            if not isinstance(view, dict) or "visible" not in view:
                continue
            vis = view.get("visible")
            if isinstance(vis, list):
                kept = [
                    item for item in vis
                    if (isinstance(item, dict) and item.get("user") in local_user_ids)
                    or (isinstance(item, str) and item in local_user_ids)
                ]
                if kept:
                    view["visible"] = kept
                else:
                    view.pop("visible", None)
        return cleaned

    async def async_sync(self, dry_run: bool = False) -> dict[str, Any]:
        """Sync all allowlisted dashboards one-way from Master to Slave."""
        url_paths = self.allowlist
        if not url_paths:
            return {"synced": [], "failed": [], "snapshots": [], "dry_run": dry_run}

        lovelace_data = self._hass.data.get("lovelace")
        if lovelace_data is None:
            _LOGGER.warning("%s: lovelace component not loaded on local instance", self._remote.log_name)
            return {"synced": [], "failed": list(url_paths), "snapshots": [], "dry_run": dry_run}

        # Read dashboard metadata from Master
        meta_by_path: dict[str, dict[str, Any]] = {}
        list_reply = await self._remote.call("lovelace/dashboards/list")
        if list_reply.get("success", True):
            for item in list_reply.get("result") or []:
                if path := item.get("url_path"):
                    meta_by_path[path] = item

        synced: list[str] = []
        failed: list[str] = []
        snapshots: list[str] = []
        would_create: list[str] = []
        would_update: list[str] = []
        self.last_referenced_helpers = set()

        for url_path in url_paths:
            try:
                cfg_reply = await self._remote.call("lovelace/config", url_path=url_path, force=True)
                if not cfg_reply.get("success", True):
                    _LOGGER.warning(
                        "%s: failed to fetch dashboard %s from remote: %s",
                        self._remote.log_name, url_path, (cfg_reply.get("error") or {}).get("message"),
                    )
                    failed.append(url_path)
                    continue
                config = cfg_reply.get("result")
                if not isinstance(config, dict):
                    failed.append(url_path)
                    continue

                self.last_referenced_helpers.update(extract_helper_refs(config))
                exists = url_path in lovelace_data.dashboards
                if dry_run:
                    (would_update if exists else would_create).append(url_path)
                    synced.append(url_path)
                    continue

                meta = meta_by_path.get(url_path, {})
                if not exists:
                    create_msg = {
                        "type": "lovelace/dashboards/create",
                        "url_path": url_path,
                        "title": meta.get("title") or url_path.replace("-", " ").title(),
                        "require_admin": bool(meta.get("require_admin", False)),
                        "show_in_sidebar": bool(meta.get("show_in_sidebar", True)),
                    }
                    if meta.get("icon"):
                        create_msg["icon"] = meta["icon"]
                    await self._call_local_ws(create_msg)

                dashboard = lovelace_data.dashboards.get(url_path)
                if dashboard is None:
                    failed.append(url_path)
                    continue
                if exists and hasattr(dashboard, "async_load"):
                    try:
                        prev_cfg = await dashboard.async_load(False)
                        if isinstance(prev_cfg, dict):
                            snapshots.append(
                                await async_save_snapshot(self._hass, self._entry.entry_id, "dashboard", url_path, prev_cfg)
                            )
                    except Exception:  # pylint: disable=broad-except
                        pass
                await dashboard.async_save(await self._sanitize_dashboard_config(config))
                synced.append(url_path)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("%s: failed to sync dashboard %s: %s", self._remote.log_name, url_path, err)
                failed.append(url_path)

        res: dict[str, Any] = {"synced": synced, "failed": failed, "snapshots": snapshots, "dry_run": dry_run}
        if dry_run:
            res["would_create"] = would_create
            res["would_update"] = would_update
        return res

    async def async_rollback(self, url_path: str, snapshot_path: str | None = None) -> dict[str, Any]:
        """Restore a dashboard from its saved pre-overwrite snapshot."""
        snap = await async_load_snapshot(self._hass, self._entry.entry_id, "dashboard", url_path, snapshot_path)
        if snap is None or not isinstance(snap.get("data"), dict):
            raise RuntimeError(f"No snapshot found for dashboard {url_path}")
        lovelace_data = self._hass.data.get("lovelace")
        dashboard = lovelace_data.dashboards.get(url_path) if lovelace_data else None
        if dashboard is None:
            raise RuntimeError(f"Dashboard {url_path} is not loaded")
        await dashboard.async_save(snap["data"])
        return {"rolled_back": url_path, "timestamp": snap.get("timestamp")}

    async def async_push(self, dry_run: bool = False) -> dict[str, Any]:
        """Push allowlisted dashboards from this (Master) instance to Slave (Master-only)."""
        if not self._entry.options.get(CONF_MASTER_CONTROL, False):
            raise RuntimeError("Pushing dashboards is only allowed on Master-controlled entries")
        url_paths = self.allowlist
        if not url_paths:
            return {"synced": [], "failed": [], "snapshots": [], "dry_run": dry_run}

        lovelace_data = self._hass.data.get("lovelace")
        if lovelace_data is None:
            return {"synced": [], "failed": list(url_paths), "snapshots": [], "dry_run": dry_run}

        remote_list = await self._remote.call("lovelace/dashboards/list")
        remote_paths = {
            item.get("url_path") for item in (remote_list.get("result") or []) if item.get("url_path")
        } if remote_list.get("success", True) else set()

        synced: list[str] = []
        failed: list[str] = []
        snapshots: list[str] = []
        would_create: list[str] = []
        would_update: list[str] = []
        self.last_referenced_helpers = set()
        for url_path in url_paths:
            dashboard = lovelace_data.dashboards.get(url_path)
            if dashboard is None:
                failed.append(url_path)
                continue
            try:
                config = await dashboard.async_load(False)
                self.last_referenced_helpers.update(extract_helper_refs(config))
                exists = url_path in remote_paths
                if dry_run:
                    (would_update if exists else would_create).append(url_path)
                    synced.append(url_path)
                    continue
                if exists:
                    prev_reply = await self._remote.call("lovelace/config", url_path=url_path, force=True)
                    if prev_reply.get("success", True) and isinstance(prev_reply.get("result"), dict):
                        snapshots.append(
                            await async_save_snapshot(
                                self._hass, self._entry.entry_id, "dashboard", url_path, prev_reply["result"]
                            )
                        )
                else:
                    dash_cfg = getattr(dashboard, "config", None) or {}
                    await self._remote.call(
                        "lovelace/dashboards/create",
                        url_path=url_path,
                        title=dash_cfg.get("title") or url_path.replace("-", " ").title(),
                        require_admin=bool(dash_cfg.get("require_admin", False)),
                        show_in_sidebar=bool(dash_cfg.get("show_in_sidebar", True)),
                        **({"icon": dash_cfg["icon"]} if dash_cfg.get("icon") else {}),
                    )
                save_reply = await self._remote.call(
                    "lovelace/config/save", url_path=url_path, config=config
                )
                if save_reply.get("success", True):
                    synced.append(url_path)
                else:
                    failed.append(url_path)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("%s: failed to push dashboard %s: %s", self._remote.log_name, url_path, err)
                failed.append(url_path)
        res: dict[str, Any] = {"synced": synced, "failed": failed, "snapshots": snapshots, "dry_run": dry_run}
        if dry_run:
            res["would_create"] = would_create
            res["would_update"] = would_update
        return res
