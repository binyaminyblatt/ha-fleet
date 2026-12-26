"""One-way helper definition synchronization (input_boolean, input_number, input_text, input_select)."""
from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant

from .allowlist import matches_allowlist, normalize_allowlist
from .const import CONF_MASTER_CONTROL, CONF_SYNC_HELPERS

_LOGGER = logging.getLogger(__name__)

HELPER_DOMAINS = ("input_boolean", "input_number", "input_text", "input_select")
_HELPER_REF_RE = re.compile(r"\b(?:input_boolean|input_number|input_text|input_select)\.[a-z0-9_]+\b")

_HELPER_FIELDS: dict[str, tuple[str, ...]] = {
    "input_boolean": ("name", "icon"),
    "input_number": ("name", "icon", "min", "max", "step", "mode", "unit_of_measurement"),
    "input_text": ("name", "icon", "min", "max", "pattern", "mode"),
    "input_select": ("name", "icon", "options"),
}


def extract_helper_refs(obj: Any) -> set[str]:
    """Recursively extract helper entity_ids referenced in a dashboard config."""
    refs: set[str] = set()
    if isinstance(obj, str):
        refs.update(_HELPER_REF_RE.findall(obj))
    elif isinstance(obj, dict):
        for val in obj.values():
            refs.update(extract_helper_refs(val))
    elif isinstance(obj, list):
        for item in obj:
            refs.update(extract_helper_refs(item))
    return refs


class HelperSyncManager:
    """Syncs allowlisted or dashboard-referenced input_* helpers Master -> Slave."""

    def __init__(self, hass: HomeAssistant, entry: Any, remote: Any) -> None:
        """Initialize the helper sync manager."""
        self._hass = hass
        self._entry = entry
        self._remote = remote

    @property
    def allowlist(self) -> list[str]:
        """Return configured helper entity_id patterns."""
        return normalize_allowlist(self._entry.options.get(CONF_SYNC_HELPERS, []))

    async def _call_local_ws(self, msg: dict[str, Any]) -> Any:
        handlers = self._hass.data.get("websocket_api") or {}
        entry = handlers.get(msg["type"])
        if entry is None:
            raise RuntimeError(f"Local websocket command {msg['type']} is not registered")
        conn = type(
            "_LocalWsConn",
            (),
            {
                "hass": self._hass,
                "user": type("_Admin", (), {"is_admin": True, "id": "ha_fleet_sync"})(),
                "result": None,
                "error": None,
                "send_result": lambda self, _id, res=None: setattr(self, "result", res),
                "send_error": lambda self, _id, code, message: setattr(self, "error", (code, message)),
            },
        )()
        await entry[0](self._hass, conn, {"id": 1, **msg})
        if conn.error is not None:
            raise RuntimeError(f"{conn.error[0]}: {conn.error[1]}")
        return conn.result

    def _payload(self, domain: str, item: dict[str, Any]) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        for key in _HELPER_FIELDS[domain]:
            if key in item and item[key] is not None:
                payload[key] = item[key]
        payload.setdefault("name", item.get("id", ""))
        return payload

    def _wanted(self, entity_id: str, extra_entities: set[str]) -> bool:
        return entity_id in extra_entities or matches_allowlist(entity_id, self.allowlist)

    async def async_sync(self, extra_entities: set[str] | None = None) -> dict[str, list[str]]:
        """Pull allowlisted / referenced helpers from Master to this (Slave) instance."""
        extra = set(extra_entities or ())
        if not self.allowlist and not extra:
            return {"synced": [], "failed": []}

        synced: list[str] = []
        failed: list[str] = []

        for domain in HELPER_DOMAINS:
            remote_reply = await self._remote.call(f"{domain}/list")
            if not remote_reply.get("success", True):
                continue
            remote_items = remote_reply.get("result") or []
            matching = [
                item for item in remote_items
                if self._wanted(f"{domain}.{item.get('id', '')}", extra)
            ]
            if not matching:
                continue

            try:
                local_items = await self._call_local_ws({"type": f"{domain}/list"}) or []
            except Exception:  # pylint: disable=broad-except
                local_items = []
            local_by_id = {item.get("id"): item for item in local_items}

            for item in matching:
                obj_id = item["id"]
                entity_id = f"{domain}.{obj_id}"
                payload = self._payload(domain, item)
                try:
                    if obj_id in local_by_id:
                        await self._call_local_ws(
                            {"type": f"{domain}/update", f"{domain}_id": obj_id, **payload}
                        )
                    else:
                        await self._call_local_ws({"type": f"{domain}/create", **payload})
                    synced.append(entity_id)
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.warning("%s: failed to sync helper %s: %s", self._remote.log_name, entity_id, err)
                    failed.append(entity_id)

        return {"synced": synced, "failed": failed}

    async def async_push(self, extra_entities: set[str] | None = None) -> dict[str, list[str]]:
        """Push allowlisted / referenced helpers from Master to Slave (Master-only)."""
        if not self._entry.options.get(CONF_MASTER_CONTROL, False):
            raise RuntimeError("Pushing helpers is only allowed on Master-controlled entries")
        extra = set(extra_entities or ())
        if not self.allowlist and not extra:
            return {"synced": [], "failed": []}

        synced: list[str] = []
        failed: list[str] = []

        for domain in HELPER_DOMAINS:
            try:
                local_items = await self._call_local_ws({"type": f"{domain}/list"}) or []
            except Exception:  # pylint: disable=broad-except
                continue
            matching = [
                item for item in local_items
                if self._wanted(f"{domain}.{item.get('id', '')}", extra)
            ]
            if not matching:
                continue

            remote_reply = await self._remote.call(f"{domain}/list")
            remote_by_id = {
                item.get("id"): item for item in (remote_reply.get("result") or [])
            } if remote_reply.get("success", True) else {}

            for item in matching:
                obj_id = item["id"]
                entity_id = f"{domain}.{obj_id}"
                payload = self._payload(domain, item)
                if obj_id in remote_by_id:
                    res = await self._remote.call(f"{domain}/update", **{f"{domain}_id": obj_id, **payload})
                else:
                    res = await self._remote.call(f"{domain}/create", **payload)
                if res.get("success", True):
                    synced.append(entity_id)
                else:
                    failed.append(entity_id)

        return {"synced": synced, "failed": failed}
