"""One-way Assist voice pipeline synchronization (Master -> Slave)."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant

from .allowlist import normalize_allowlist
from .const import CONF_MASTER_CONTROL, CONF_PIPELINE_ENGINE_MAP, CONF_SYNC_PIPELINES
from .snapshots import async_load_snapshot, async_save_snapshot

_LOGGER = logging.getLogger(__name__)

PIPELINE_FIELDS = (
    "language",
    "conversation_engine",
    "conversation_language",
    "stt_engine",
    "stt_language",
    "tts_engine",
    "tts_language",
    "tts_voice",
    "wake_word_entity",
    "prefer_local_intents",
)

_ENGINE_FIELDS = ("conversation_engine", "stt_engine", "tts_engine")


def parse_engine_map(raw: Any) -> dict[str, str]:
    """Normalize pipeline_engine_map from dict or list of 'src=dst' strings."""
    if isinstance(raw, dict):
        return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip() and str(v).strip()}
    if isinstance(raw, (list, tuple)):
        result: dict[str, str] = {}
        for item in raw:
            if isinstance(item, str) and "=" in item:
                src, dst = item.split("=", 1)
                if src.strip() and dst.strip():
                    result[src.strip()] = dst.strip()
        return result
    return {}


class PipelineSyncManager:
    """Syncs allowlisted Assist pipelines one-way from Master to Slave."""

    def __init__(self, hass: HomeAssistant, entry: Any, remote: Any) -> None:
        """Initialize the pipeline sync manager."""
        self._hass = hass
        self._entry = entry
        self._remote = remote

    @property
    def allowlist(self) -> list[str]:
        """Return the explicit pipeline name allowlist."""
        return normalize_allowlist(self._entry.options.get(CONF_SYNC_PIPELINES, []))

    @property
    def engine_map(self) -> dict[str, str]:
        """Return optional Master -> Slave engine ID mapping."""
        return parse_engine_map(self._entry.options.get(CONF_PIPELINE_ENGINE_MAP))

    def _build_payload(self, source: dict[str, Any]) -> dict[str, Any]:
        """Extract syncable pipeline fields and apply optional engine_map."""
        mapping = self.engine_map
        payload: dict[str, Any] = {"name": source["name"]}
        for field in PIPELINE_FIELDS:
            if field not in source:
                continue
            val = source[field]
            if field in _ENGINE_FIELDS and isinstance(val, str) and val in mapping:
                val = mapping[val]
            payload[field] = val
        return payload

    async def _call_local_ws(self, msg: dict[str, Any]) -> Any:
        """Invoke a local websocket_api handler directly with admin context."""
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

    async def async_sync(self, dry_run: bool = False) -> dict[str, Any]:
        """Pull allowlisted Assist pipelines from Master to this (Slave) instance."""
        names = self.allowlist
        if not names:
            return {"synced": [], "failed": [], "snapshots": [], "dry_run": dry_run}

        reply = await self._remote.call("assist_pipeline/pipeline/list")
        if not reply.get("success", True):
            _LOGGER.warning("%s: could not list remote pipelines", self._remote.log_name)
            return {"synced": [], "failed": list(names), "snapshots": [], "dry_run": dry_run}

        remote_by_name = {
            p["name"]: p for p in ((reply.get("result") or {}).get("pipelines") or []) if "name" in p
        }
        local_list = await self._call_local_ws({"type": "assist_pipeline/pipeline/list"})
        local_by_name = {
            p["name"]: p for p in ((local_list or {}).get("pipelines") or []) if "name" in p
        }

        synced: list[str] = []
        failed: list[str] = []
        snapshots: list[str] = []
        would_create: list[str] = []
        would_update: list[str] = []
        for name in names:
            source = remote_by_name.get(name)
            if source is None:
                failed.append(name)
                continue
            existing = local_by_name.get(name)
            if dry_run:
                (would_update if existing else would_create).append(name)
                synced.append(name)
                continue
            try:
                payload = self._build_payload(source)
                if existing:
                    snapshots.append(
                        await async_save_snapshot(self._hass, self._entry.entry_id, "pipeline", name, existing)
                    )
                    await self._call_local_ws(
                        {"type": "assist_pipeline/pipeline/update", "pipeline_id": existing["id"], **payload}
                    )
                else:
                    await self._call_local_ws({"type": "assist_pipeline/pipeline/create", **payload})
                synced.append(name)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.warning("%s: failed to sync pipeline %s: %s", self._remote.log_name, name, err)
                failed.append(name)
        res: dict[str, Any] = {"synced": synced, "failed": failed, "snapshots": snapshots, "dry_run": dry_run}
        if dry_run:
            res["would_create"] = would_create
            res["would_update"] = would_update
        return res

    async def async_rollback(self, name: str, snapshot_path: str | None = None) -> dict[str, Any]:
        """Restore an Assist pipeline from its saved pre-overwrite snapshot."""
        snap = await async_load_snapshot(self._hass, self._entry.entry_id, "pipeline", name, snapshot_path)
        if snap is None or not isinstance(snap.get("data"), dict):
            raise RuntimeError(f"No snapshot found for pipeline {name}")
        prev = snap["data"]
        payload = {"name": prev["name"], **{k: prev[k] for k in PIPELINE_FIELDS if k in prev}}
        local_list = await self._call_local_ws({"type": "assist_pipeline/pipeline/list"})
        local_by_name = {p["name"]: p for p in ((local_list or {}).get("pipelines") or []) if "name" in p}
        if existing := local_by_name.get(name):
            await self._call_local_ws({"type": "assist_pipeline/pipeline/update", "pipeline_id": existing["id"], **payload})
        else:
            await self._call_local_ws({"type": "assist_pipeline/pipeline/create", **payload})
        return {"rolled_back": name, "timestamp": snap.get("timestamp")}

    async def async_push(self, dry_run: bool = False) -> dict[str, Any]:
        """Push allowlisted Assist pipelines from this (Master) instance to Slave (Master-only)."""
        if not self._entry.options.get(CONF_MASTER_CONTROL, False):
            raise RuntimeError("Pushing pipelines is only allowed on Master-controlled entries")
        names = self.allowlist
        if not names:
            return {"synced": [], "failed": [], "snapshots": [], "dry_run": dry_run}

        local_list = await self._call_local_ws({"type": "assist_pipeline/pipeline/list"})
        local_by_name = {
            p["name"]: p for p in ((local_list or {}).get("pipelines") or []) if "name" in p
        }
        remote_reply = await self._remote.call("assist_pipeline/pipeline/list")
        if not remote_reply.get("success", True):
            return {"synced": [], "failed": list(names), "snapshots": [], "dry_run": dry_run}
        remote_by_name = {
            p["name"]: p for p in ((remote_reply.get("result") or {}).get("pipelines") or []) if "name" in p
        }

        synced: list[str] = []
        failed: list[str] = []
        snapshots: list[str] = []
        would_create: list[str] = []
        would_update: list[str] = []
        for name in names:
            source = local_by_name.get(name)
            if source is None:
                failed.append(name)
                continue
            existing = remote_by_name.get(name)
            if dry_run:
                (would_update if existing else would_create).append(name)
                synced.append(name)
                continue
            payload = self._build_payload(source)
            if existing:
                snapshots.append(
                    await async_save_snapshot(self._hass, self._entry.entry_id, "pipeline", name, existing)
                )
                res = await self._remote.call(
                    "assist_pipeline/pipeline/update", pipeline_id=existing["id"], **payload
                )
            else:
                res = await self._remote.call("assist_pipeline/pipeline/create", **payload)
            if res.get("success", True):
                synced.append(name)
            else:
                failed.append(name)
        res_out: dict[str, Any] = {"synced": synced, "failed": failed, "snapshots": snapshots, "dry_run": dry_run}
        if dry_run:
            res_out["would_create"] = would_create
            res_out["would_update"] = would_update
        return res_out
