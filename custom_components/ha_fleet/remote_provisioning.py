"""Master-only remote provisioning and HACS management for off-site Slave instances."""
from __future__ import annotations

from typing import Any

from homeassistant.exceptions import HomeAssistantError

from .asset_sync import async_sync_assets_for_entry
from .const import CONF_MASTER_CONTROL


def ensure_master_control(entry: Any) -> None:
    """Enforce that remote provisioning/restart commands are strictly Master -> Slave."""
    if not entry.options.get(CONF_MASTER_CONTROL, False):
        raise HomeAssistantError(
            "Remote provisioning and restart require 'Master control enabled' on this bridge entry"
        )


async def async_remote_config_flow(
    entry: Any,
    remote: Any,
    action: str,
    handler: str | None = None,
    flow_id: str | None = None,
    entry_id: str | None = None,
    user_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start, step through, or abort a Config Flow or Options Flow on Slave."""
    ensure_master_control(entry)
    if action == "start":
        if not handler:
            raise HomeAssistantError("handler is required for action='start'")
        res = await remote._api("post", "/api/config/config_entries/flow", {"handler": handler})
    elif action == "configure":
        if not flow_id:
            raise HomeAssistantError("flow_id is required for action='configure'")
        res = await remote._api("post", f"/api/config/config_entries/flow/{flow_id}", user_input or {})
    elif action == "abort":
        if not flow_id:
            raise HomeAssistantError("flow_id is required for action='abort'")
        res = await remote._api("delete", f"/api/config/config_entries/flow/{flow_id}")
    elif action == "options_start":
        if not entry_id:
            raise HomeAssistantError("entry_id is required for action='options_start'")
        res = await remote._api("post", "/api/config/config_entries/options/flow", {"entry_id": entry_id})
    elif action == "options_configure":
        if not flow_id:
            raise HomeAssistantError("flow_id is required for action='options_configure'")
        res = await remote._api("post", f"/api/config/config_entries/options/flow/{flow_id}", user_input or {})
    else:
        raise HomeAssistantError(f"Unsupported config flow action: {action}")

    if res is None:
        raise HomeAssistantError(f"Remote config flow call failed on {remote.log_name}")
    return res


async def async_remote_hacs_add_repo(
    entry: Any,
    remote: Any,
    repository: str,
    category: str = "integration",
) -> dict[str, Any]:
    """Add a custom HACS repository on Slave."""
    ensure_master_control(entry)
    reply = await remote.call("hacs/repositories/add", repository=repository, category=category)
    if not reply.get("success", True):
        msg = (reply.get("error") or {}).get("message") or "hacs/repositories/add failed"
        raise HomeAssistantError(msg)
    return {"repository": repository, "category": category, "result": reply.get("result")}


async def async_remote_hacs_install(
    entry: Any,
    remote: Any,
    repository: str,
    version: str | None = None,
) -> dict[str, Any]:
    """Install or update a HACS repository on Slave (by numeric ID or owner/repo)."""
    ensure_master_control(entry)
    repo_id = repository
    if not str(repository).isdigit():
        list_reply = await remote.call("hacs/repositories/list")
        if list_reply.get("success", True):
            target = repository.lower().removeprefix("https://github.com/").strip("/")
            for item in list_reply.get("result") or []:
                full_name = str(item.get("full_name", "")).lower()
                if full_name == target or str(item.get("id")) == repository:
                    repo_id = str(item["id"])
                    break
    kwargs: dict[str, Any] = {"repository": repo_id}
    if version:
        kwargs["version"] = version
    reply = await remote.call("hacs/repository/download", **kwargs)
    if not reply.get("success", True):
        msg = (reply.get("error") or {}).get("message") or "hacs/repository/download failed"
        raise HomeAssistantError(msg)
    return {"repository": repo_id, "version": version, "result": reply.get("result")}


async def async_remote_restart(entry: Any, remote: Any) -> dict[str, Any]:
    """Restart a Slave Home Assistant instance (Master-only)."""
    ensure_master_control(entry)
    reply = await remote.call("call_service", domain="homeassistant", service="restart")
    if not reply.get("success", True):
        msg = (reply.get("error") or {}).get("message") or "remote restart failed"
        raise HomeAssistantError(msg)
    return {"restarted": True, "site": entry.title}


async def async_provision_site(
    entry: Any,
    remote: Any,
    *,
    hacs_repos: list[dict[str, Any]] | None = None,
    config_flows: list[dict[str, Any]] | None = None,
    restart: bool = False,
    sync_helpers: bool = True,
    sync_all: bool = True,
) -> dict[str, Any]:
    """Chain HACS add/install -> optional restart -> config flows -> sync_helpers -> sync_all."""
    ensure_master_control(entry)
    report: dict[str, Any] = {"site": entry.title, "hacs": [], "config_flows": [], "restarted": False}

    for repo_spec in hacs_repos or []:
        repo = repo_spec["repository"]
        cat = repo_spec.get("category", "integration")
        added = await async_remote_hacs_add_repo(entry, remote, repo, cat)
        installed = None
        if repo_spec.get("install", True):
            installed = await async_remote_hacs_install(entry, remote, repo, repo_spec.get("version"))
        report["hacs"].append({"added": added, "installed": installed})

    if restart:
        await async_remote_restart(entry, remote)
        report["restarted"] = True

    for flow_spec in config_flows or []:
        res = await async_remote_config_flow(
            entry,
            remote,
            action="start",
            handler=flow_spec["handler"],
        )
        for step_input in flow_spec.get("steps") or []:
            if res.get("type") != "form" or not res.get("flow_id"):
                break
            res = await async_remote_config_flow(
                entry,
                remote,
                action="configure",
                flow_id=res["flow_id"],
                user_input=step_input,
            )
        report["config_flows"].append(res)

    if sync_all:
        dash_res = await remote.dashboard_sync.async_push()
        pipe_res = await remote.pipeline_sync.async_push()
        asset_res = await async_sync_assets_for_entry(remote._hass, entry, remote, force=True)
        extra_helpers = remote.dashboard_sync.last_referenced_helpers
        helper_res = (
            await remote.helper_sync.async_push(extra_helpers)
            if (sync_helpers or extra_helpers)
            else {"synced": [], "failed": []}
        )
        report["sync"] = {
            "assets": asset_res,
            "dashboards": dash_res,
            "pipelines": pipe_res,
            "helpers": helper_res,
        }
        remote.record_sync_result("ok")
    elif sync_helpers:
        report["helpers"] = await remote.helper_sync.async_push()
        remote.record_sync_result("ok")

    return report
