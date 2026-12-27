"""One-way Lovelace dashboard synchronization from Master to Slave."""
from __future__ import annotations

import copy
import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .allowlist import normalize_allowlist
from .const import CONF_MASTER_CONTROL, CONF_SYNC_DASHBOARDS
from .fleet_hub import WS_GET_USER_MAP, async_call_local_ws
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
        """Map Master user UUIDs in view['visible'] to Slave user IDs by name/username."""
        views = config.get("views")
        if not isinstance(views, list):
            return config

        has_visible = any(isinstance(v, dict) and isinstance(v.get("visible"), list) for v in views)
        if not has_visible:
            return config

        master_users: dict[str, dict[str, Any]] = {}
        try:
            reply = await self._remote.call(WS_GET_USER_MAP)
            if reply.get("success", True) and isinstance(reply.get("result"), dict):
                master_users = reply["result"]
        except Exception:  # pylint: disable=broad-except
            pass

        local_user_ids: set[str] = set()
        slave_by_key: dict[str, str] = {}
        slave_admin_ids: list[str] = []
        try:
            for user in await self._hass.auth.async_get_users():
                if user.system_generated:
                    continue
                local_user_ids.add(user.id)
                if user.name:
                    slave_by_key.setdefault(user.name.casefold(), user.id)
                for cred in getattr(user, "credentials", ()) or ():
                    if getattr(cred, "auth_provider_type", None) == "homeassistant":
                        uname = (cred.data or {}).get("username")
                        if uname:
                            slave_by_key.setdefault(uname.casefold(), user.id)
                if user.is_owner or user.is_admin:
                    slave_admin_ids.append(user.id)
        except Exception:  # pylint: disable=broad-except
            pass

        master_has_non_admin = any(
            not (u.get("is_admin") or u.get("is_owner")) for u in master_users.values()
        )

        cleaned = copy.deepcopy(config)
        for view in cleaned.get("views", []):
            if not isinstance(view, dict) or not isinstance(view.get("visible"), list):
                continue
            vis = view["visible"]
            remapped: list[Any] = []
            seen_ids: set[str] = set()
            all_master_uids_admin = bool(vis) and bool(master_users)

            for item in vis:
                uid = item.get("user") if isinstance(item, dict) else item
                if not isinstance(uid, str):
                    continue
                m_info = master_users.get(uid)
                if m_info is not None and not (m_info.get("is_admin") or m_info.get("is_owner")):
                    all_master_uids_admin = False

                target_uid: str | None = None
                if uid in local_user_ids:
                    target_uid = uid
                elif m_info is not None:
                    for key in (m_info.get("username") or "", m_info.get("name") or ""):
                        if key and (matched := slave_by_key.get(key.casefold())):
                            target_uid = matched
                            break

                if target_uid and target_uid not in seen_ids:
                    seen_ids.add(target_uid)
                    remapped.append({"user": target_uid} if isinstance(item, dict) else target_uid)

            if remapped:
                view["visible"] = remapped
            elif all_master_uids_admin and master_has_non_admin and slave_admin_ids:
                view["visible"] = [{"user": aid} for aid in slave_admin_ids]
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
