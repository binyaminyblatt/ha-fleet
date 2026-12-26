"""Master-only Home Assistant LLM / MCP API for managing off-site Slave instances."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .asset_sync import async_sync_assets_for_entry
from .const import CONF_MASTER_CONTROL, DOMAIN, REMOTE_ID
from .fleet_hub import async_send_slave_command, get_fleet_slaves
from .remote_provisioning import (
    async_provision_site,
    async_remote_config_flow,
    async_remote_hacs_add_repo,
    async_remote_hacs_install,
    async_remote_restart,
)

_LOGGER = logging.getLogger(__name__)

LLM_API_ID = f"{DOMAIN}_sites"


def _master_entries(hass: HomeAssistant) -> list[Any]:
    """Return all loaded config entries where Master-only control is enabled."""
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.unique_id != REMOTE_ID
        and entry.options.get(CONF_MASTER_CONTROL, False)
        and getattr(entry, "runtime_data", None) is not None
    ]


def _resolve_site(hass: HomeAssistant, site: str) -> tuple[Any, Any]:
    """Resolve a Master-controlled entry by entry_id, title, or host."""
    needle = (site or "").strip().lower()
    for entry in _master_entries(hass):
        if (
            entry.entry_id.lower() == needle
            or entry.title.lower() == needle
            or str(entry.data.get("host", "")).lower() == needle
        ):
            return entry, entry.runtime_data
    raise HomeAssistantError(f"No Master-controlled remote site matching {site!r}")


def async_ensure_llm_api(hass: HomeAssistant) -> None:
    """Register the Master-only LLM API when Master hub or Master-controlled entries exist."""
    has_master_hub = any(
        e.unique_id == REMOTE_ID and e.options.get(CONF_MASTER_CONTROL, False)
        for e in hass.config_entries.async_entries(DOMAIN)
    )
    if not _master_entries(hass) and not has_master_hub and not get_fleet_slaves(hass):
        return
    try:
        from homeassistant.helpers import llm
    except ImportError:
        _LOGGER.debug("homeassistant.helpers.llm unavailable; skipping LLM API registration")
        return

    if any(api.id == LLM_API_ID for api in llm.async_get_apis(hass)):
        return

    class _ListSitesTool(llm.Tool):
        name = "list_sites"
        description = "List all Master-controlled remote Home Assistant sites with connection state, version, and local time."
        parameters = vol.Schema({})

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            sites = []
            seen_uuids: set[str] = set()
            for entry in _master_entries(hass):
                remote = entry.runtime_data
                prefix = entry.options.get("entity_prefix", "")
                time_entity = hass.states.get(f"sensor.{prefix}ha_fleet_local_time")
                info = remote.remote_info or {}
                seen_uuids.add(entry.unique_id)
                sites.append({
                    "entry_id": entry.entry_id,
                    "title": entry.title,
                    "host": entry.data.get("host"),
                    "state": remote.state,
                    "ha_version": info.get("ha_version"),
                    "uuid": entry.unique_id,
                    "local_time": time_entity.state if time_entity else None,
                    "time_zone": time_entity.attributes.get("time_zone") if time_entity else None,
                })
            for uuid, info in get_fleet_slaves(hass).items():
                if uuid not in seen_uuids:
                    sites.append({
                        "entry_id": uuid,
                        "title": info.get("name"),
                        "host": None,
                        "state": "connected" if info.get("connected") else "disconnected",
                        "ha_version": info.get("ha_version"),
                        "uuid": uuid,
                        "local_time": None,
                        "time_zone": info.get("time_zone"),
                    })
            return {"sites": sites}

    class _SyncSiteTool(llm.Tool):
        name = "sync_site"
        description = "Sync assets, dashboards, Assist voice pipelines, or all of them for a remote site."
        parameters = vol.Schema({
            vol.Required("site"): str,
            vol.Optional("target", default="all"): vol.In(["all", "assets", "dashboards", "pipelines"]),
        })

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            site_arg = tool_input.tool_args["site"]
            target = tool_input.tool_args.get("target", "all")
            try:
                entry, remote = _resolve_site(hass, site_arg)
            except HomeAssistantError:
                needle = site_arg.strip().lower()
                for uuid, info in get_fleet_slaves(hass).items():
                    if uuid.lower() == needle or str(info.get("name", "")).lower() == needle:
                        action = f"sync_{target}" if target != "all" else "sync_all"
                        return await async_send_slave_command(hass, uuid, action)
                raise
            out: dict[str, Any] = {}
            if target in ("all", "assets"):
                out["assets"] = await async_sync_assets_for_entry(hass, entry, remote, force=True)
            if target in ("all", "dashboards"):
                out["dashboards"] = await remote.dashboard_sync.async_push()
            if target in ("all", "pipelines"):
                out["pipelines"] = await remote.pipeline_sync.async_push()
            if target in ("all", "helpers"):
                out["helpers"] = await remote.helper_sync.async_push(remote.dashboard_sync.last_referenced_helpers)
            remote.record_sync_result("ok")
            return out

    class _ProvisionHacsTool(llm.Tool):
        name = "provision_hacs"
        description = "Add a custom HACS repository or install/update a HACS package on a remote Slave site."
        parameters = vol.Schema({
            vol.Required("site"): str,
            vol.Required("action"): vol.In(["add_repo", "install"]),
            vol.Required("repository"): str,
            vol.Optional("category", default="integration"): str,
            vol.Optional("version"): str,
        })

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            entry, remote = _resolve_site(hass, tool_input.tool_args["site"])
            action = tool_input.tool_args["action"]
            repo = tool_input.tool_args["repository"]
            if action == "add_repo":
                return await async_remote_hacs_add_repo(
                    entry, remote, repo, tool_input.tool_args.get("category", "integration")
                )
            return await async_remote_hacs_install(
                entry, remote, repo, tool_input.tool_args.get("version")
            )

    class _ConfigureIntegrationTool(llm.Tool):
        name = "configure_integration"
        description = "Start, step through, or abort a Config Flow or Options Flow on a remote Slave site."
        parameters = vol.Schema({
            vol.Required("site"): str,
            vol.Required("action"): vol.In(["start", "configure", "abort", "options_start", "options_configure"]),
            vol.Optional("handler"): str,
            vol.Optional("flow_id"): str,
            vol.Optional("entry_id"): str,
            vol.Optional("user_input"): dict,
        })

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            entry, remote = _resolve_site(hass, tool_input.tool_args["site"])
            args = tool_input.tool_args
            return await async_remote_config_flow(
                entry,
                remote,
                action=args["action"],
                handler=args.get("handler"),
                flow_id=args.get("flow_id"),
                entry_id=args.get("entry_id"),
                user_input=args.get("user_input"),
            )

    class _RestartSiteTool(llm.Tool):
        name = "restart_site"
        description = "Restart Home Assistant on a remote Slave site."
        parameters = vol.Schema({vol.Required("site"): str})

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            entry, remote = _resolve_site(hass, tool_input.tool_args["site"])
            return await async_remote_restart(entry, remote)

    class _ProvisionSiteTool(llm.Tool):
        name = "provision_site"
        description = "Chain HACS repo add/install, optional restart, config flows, helper sync, and sync_all on a Slave site."
        parameters = vol.Schema({
            vol.Required("site"): str,
            vol.Optional("hacs_repos"): list,
            vol.Optional("config_flows"): list,
            vol.Optional("restart", default=False): bool,
            vol.Optional("sync_helpers", default=True): bool,
            vol.Optional("sync_all", default=True): bool,
        })

        async def async_call(self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext) -> dict[str, Any]:
            entry, remote = _resolve_site(hass, tool_input.tool_args["site"])
            args = tool_input.tool_args
            return await async_provision_site(
                entry,
                remote,
                hacs_repos=args.get("hacs_repos"),
                config_flows=args.get("config_flows"),
                restart=bool(args.get("restart", False)),
                sync_helpers=bool(args.get("sync_helpers", True)),
                sync_all=bool(args.get("sync_all", True)),
            )

    class RemoteBridgeLLMAPI(llm.API):
        """LLM API for Master-only management of remote Slave sites."""

        async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
            tools: list[llm.Tool] = []
            if _master_entries(self.hass):
                tools = [
                    _ListSitesTool(),
                    _SyncSiteTool(),
                    _ProvisionHacsTool(),
                    _ConfigureIntegrationTool(),
                    _RestartSiteTool(),
                    _ProvisionSiteTool(),
                ]
            return llm.APIInstance(
                api=self,
                api_prompt="Manage off-site Slave Home Assistant instances (status, sync, HACS, config flows, restart).",
                llm_context=llm_context,
                tools=tools,
            )

    try:
        llm.async_register_api(hass, RemoteBridgeLLMAPI(hass=hass, id=LLM_API_ID, name="Home Assistant Fleet Sites"))
    except HomeAssistantError:
        pass
