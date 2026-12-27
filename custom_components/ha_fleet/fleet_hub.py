"""Automatic Slave registration and NAT-proof Master <-> Slave command channel."""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any
import uuid as uuid_lib

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HTTP_ALLOWLIST,
    CONF_MASTER_CONTROL,
    CONF_MASTER_EXPORT_ENTITIES,
    CONF_SERVICES,
    CONF_SYNC_DASHBOARDS,
    CONF_SYNC_HELPERS,
    CONF_SYNC_JS_PATHS,
    CONF_SYNC_PIPELINES,
    CONF_WS_ALLOWLIST,
    DOMAIN,
    REMOTE_ID,
)

_LOGGER = logging.getLogger(__name__)

WS_REGISTER_SLAVE = f"{DOMAIN}/register_slave"
WS_SLAVE_REPLY = f"{DOMAIN}/slave_reply"
WS_GET_MASTER_POLICY = f"{DOMAIN}/get_master_policy"
WS_GET_USER_MAP = f"{DOMAIN}/get_user_map"


def get_fleet_slaves(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Return all Slaves registered with this Master hub."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("fleet_slaves", {})


def get_fleet_pending(hass: HomeAssistant) -> dict[str, asyncio.Future]:
    """Return pending Master -> Slave command futures."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("fleet_pending", {})


class _LocalWsConnection:
    """WebSocket connection adapter that resolves an asyncio.Future on send_result/send_error."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.user = type("_AdminUser", (), {"is_admin": True, "id": f"{DOMAIN}_sync"})()
        self.future: asyncio.Future[Any] = hass.loop.create_future()

    def send_result(self, _msg_id: int, result: Any = None) -> None:
        if not self.future.done():
            self.future.set_result(result)

    def send_error(self, _msg_id: int, code: str, message: str) -> None:
        if not self.future.done():
            self.future.set_exception(RuntimeError(f"{code}: {message}"))


async def async_call_local_ws(hass: HomeAssistant, msg: dict[str, Any]) -> Any:
    """Invoke a local websocket_api handler (sync, async, or @async_response) and await its result."""
    handlers = hass.data.get("websocket_api") or {}
    entry = handlers.get(msg["type"])
    if entry is None:
        raise RuntimeError(f"Local websocket command {msg['type']} is not registered")
    conn = _LocalWsConnection(hass)
    res = entry[0](hass, conn, {"id": 1, **msg})
    if inspect.isawaitable(res):
        await res
    return await conn.future


@websocket_api.websocket_command({vol.Required("type"): WS_GET_MASTER_POLICY})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_get_master_policy(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return Master Hub's outbound policy (what Master allows/pushes to Slaves)."""
    policy: dict[str, list[str]] = {
        "export_entities": [],
        "services": [],
        "sync_js_paths": [],
        "ws_allowlist": [],
        "http_allowlist": [],
        "sync_dashboards": [],
        "sync_pipelines": [],
        "sync_helpers": [],
    }
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.unique_id == REMOTE_ID and entry.options.get(CONF_MASTER_CONTROL, False):
            opts = entry.options
            policy = {
                "export_entities": list(opts.get(CONF_MASTER_EXPORT_ENTITIES, [])),
                "services": list(opts.get(CONF_SERVICES, [])),
                "sync_js_paths": list(opts.get(CONF_SYNC_JS_PATHS, [])),
                "ws_allowlist": list(opts.get(CONF_WS_ALLOWLIST, [])),
                "http_allowlist": list(opts.get(CONF_HTTP_ALLOWLIST, [])),
                "sync_dashboards": list(opts.get(CONF_SYNC_DASHBOARDS, [])),
                "sync_pipelines": list(opts.get(CONF_SYNC_PIPELINES, [])),
                "sync_helpers": list(opts.get(CONF_SYNC_HELPERS, [])),
            }
            break
    connection.send_result(msg["id"], policy)


@websocket_api.websocket_command({vol.Required("type"): WS_GET_USER_MAP})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_get_user_map(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return non-system HA users on Master keyed by user_id for view['visible'] mapping."""
    users = await hass.auth.async_get_users()
    result: dict[str, dict[str, Any]] = {}
    for user in users:
        if user.system_generated:
            continue
        username = None
        for cred in getattr(user, "credentials", ()) or ():
            if getattr(cred, "auth_provider_type", None) == "homeassistant":
                username = (cred.data or {}).get("username")
                if username:
                    break
        result[user.id] = {
            "name": user.name or "",
            "username": username or "",
            "is_admin": bool(user.is_admin),
            "is_owner": bool(user.is_owner),
        }
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_REGISTER_SLAVE,
        vol.Required("uuid"): str,
        vol.Required("name"): str,
        vol.Optional("ha_version"): vol.Any(str, None),
        vol.Optional("time_zone"): vol.Any(str, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_register_slave(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Register a Slave instance that connected to this Master hub."""
    slaves = get_fleet_slaves(hass)
    slave_uuid = msg["uuid"]
    slaves[slave_uuid] = {
        "uuid": slave_uuid,
        "name": msg["name"],
        "ha_version": msg.get("ha_version"),
        "time_zone": msg.get("time_zone"),
        "connected": True,
        "last_seen": dt_util.utcnow().isoformat(),
    }
    from .llm_api import async_ensure_llm_api

    async_ensure_llm_api(hass)
    connection.send_result(msg["id"], {"registered": True, "uuid": slave_uuid})


@websocket_api.websocket_command(
    {
        vol.Required("type"): WS_SLAVE_REPLY,
        vol.Required("request_id"): str,
        vol.Required("success"): bool,
        vol.Optional("result"): vol.Any(dict, list, str, int, float, bool, None),
        vol.Optional("error"): vol.Any(str, None),
    }
)
@websocket_api.require_admin
@websocket_api.async_response
async def ws_slave_reply(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Receive a command response from a connected Slave."""
    pending = get_fleet_pending(hass)
    fut = pending.pop(msg["request_id"], None)
    if fut is not None and not fut.done():
        if msg["success"]:
            fut.set_result(msg.get("result"))
        else:
            fut.set_exception(HomeAssistantError(msg.get("error") or "Slave command failed"))
    connection.send_result(msg["id"], {"ok": True})


async def async_send_slave_command(
    hass: HomeAssistant,
    slave_uuid: str,
    action: str,
    params: dict[str, Any] | None = None,
    timeout: float = 30.0,
) -> Any:
    """Send a command from Master to a connected Slave over its reverse event channel."""
    slaves = get_fleet_slaves(hass)
    if slave_uuid not in slaves:
        raise HomeAssistantError(f"Slave {slave_uuid} is not registered with Master")
    req_id = uuid_lib.uuid4().hex
    pending = get_fleet_pending(hass)
    fut = hass.loop.create_future()
    pending[req_id] = fut
    hass.bus.async_fire(
        f"{DOMAIN}_command_{slave_uuid}",
        {"request_id": req_id, "action": action, "params": params or {}},
    )
    try:
        async with asyncio.timeout(timeout):
            return await fut
    finally:
        pending.pop(req_id, None)


async def async_handle_master_command(hass: HomeAssistant, remote: Any, event_data: dict[str, Any]) -> None:
    """Execute a command sent by Master on this Slave instance and reply over WS."""
    req_id = event_data.get("request_id")
    action = event_data.get("action")
    params = event_data.get("params") or {}
    if not req_id or not action:
        return

    try:
        if action == "sync_assets":
            result = await remote.asset_sync.async_sync(force=True)
        elif action == "sync_dashboards":
            result = await remote.dashboard_sync.async_sync(dry_run=bool(params.get("dry_run", False)))
        elif action == "sync_pipelines":
            result = await remote.pipeline_sync.async_sync(dry_run=bool(params.get("dry_run", False)))
        elif action == "sync_helpers":
            result = await remote.helper_sync.async_sync()
        elif action == "sync_all":
            dash = await remote.dashboard_sync.async_sync()
            pipe = await remote.pipeline_sync.async_sync()
            assets = await remote.asset_sync.async_sync(force=True)
            helpers = await remote.helper_sync.async_sync(remote.dashboard_sync.last_referenced_helpers)
            remote.record_sync_result("ok")
            result = {"assets": assets, "dashboards": dash, "pipelines": pipe, "helpers": helpers}
        elif action == "restart":
            await hass.services.async_call("homeassistant", "restart", blocking=False)
            result = {"restarted": True}
        elif action == "hacs_add_repo":
            handlers = hass.data.get("websocket_api") or {}
            if "hacs/repositories/add" not in handlers:
                raise HomeAssistantError("HACS is not installed on this Slave")
            result = await remote.dashboard_sync._call_local_ws({
                "type": "hacs/repositories/add",
                "repository": params["repository"],
                "category": params.get("category", "integration"),
            })
        elif action == "hacs_install":
            handlers = hass.data.get("websocket_api") or {}
            if "hacs/repository/download" not in handlers:
                raise HomeAssistantError("HACS is not installed on this Slave")
            ws_msg: dict[str, Any] = {"type": "hacs/repository/download", "repository": params["repository"]}
            if params.get("version"):
                ws_msg["version"] = params["version"]
            result = await remote.dashboard_sync._call_local_ws(ws_msg)
        else:
            raise HomeAssistantError(f"Unknown Master command: {action}")

        await remote.call(WS_SLAVE_REPLY, request_id=req_id, success=True, result=result)
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.warning("%s: failed to handle Master command %s: %s", remote.log_name, action, err)
        try:
            await remote.call(WS_SLAVE_REPLY, request_id=req_id, success=False, error=str(err))
        except Exception:  # pylint: disable=broad-except
            pass
