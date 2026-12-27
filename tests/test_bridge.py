"""Tests for the Home Assistant Fleet extensions."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import make_mocked_request
import pytest

from custom_components.ha_fleet.allowlist import (
    has_wildcard,
    matches_allowlist,
    normalize_allowlist,
)
from custom_components.ha_fleet.asset_sync import (
    AssetSyncManager,
    _sanitize_url_path,
)
from custom_components.ha_fleet.const import (
    ATTR_REMOTE_ORIGIN,
    CONF_EXCLUDE_REMOTE_ENTITIES,
    CONF_HTTP_ALLOWLIST,
    CONF_MASTER_CONTROL,
    CONF_PIPELINE_ENGINE_MAP,
    CONF_SYNC_ASSETS,
    CONF_SYNC_DASHBOARDS,
    CONF_SYNC_HELPERS,
    CONF_SYNC_JS_PATHS,
    CONF_SYNC_PIPELINES,
    CONF_WS_ALLOWLIST,
    DOMAIN,
    SERVICE_PROVISION_SITE,
    SERVICE_REMOTE_CONFIG_FLOW,
    SERVICE_REMOTE_HACS_ADD_REPO,
    SERVICE_REMOTE_HACS_INSTALL,
    SERVICE_REMOTE_RESTART,
    SERVICE_ROLLBACK_SYNC,
    SERVICE_SYNC_ALL,
    SERVICE_SYNC_ASSETS,
    SERVICE_SYNC_DASHBOARDS,
    SERVICE_SYNC_HELPERS,
    SERVICE_SYNC_PIPELINES,
)
from custom_components.ha_fleet.dashboard_sync import DashboardSyncManager
from custom_components.ha_fleet.helper_sync import HelperSyncManager, extract_helper_refs
from custom_components.ha_fleet.llm_api import _master_entries, _resolve_site
from custom_components.ha_fleet.pipeline_sync import PipelineSyncManager, parse_engine_map
from custom_components.ha_fleet.proxy_forwarder import (
    ProxyForwarder,
    RemoteHttpProxyView,
    WS_LIST_COMMANDS,
)
from custom_components.ha_fleet.remote_provisioning import (
    async_provision_site,
    async_remote_config_flow,
    async_remote_hacs_add_repo,
    async_remote_hacs_install,
    async_remote_restart,
)
from homeassistant.exceptions import HomeAssistantError

from .conftest import connection_state, setup_entry, state_of, wait_for


def test_allowlist_normalize_and_match():
    """Allowlist matching is default-deny and supports exact and glob patterns."""
    assert normalize_allowlist(None) == []
    assert normalize_allowlist(" a/* , b/c , a/* ") == ["a/*", "b/c"]
    assert has_wildcard("markdown_library/*") is True
    assert has_wildcard("markdown_library/search") is False

    patterns = ["markdown_library/*", "audiobookshelf_ui/status"]
    assert matches_allowlist("markdown_library/search", patterns) is True
    assert matches_allowlist("audiobookshelf_ui/status", patterns) is True
    assert matches_allowlist("audiobookshelf_ui/other", patterns) is False
    assert matches_allowlist("light/turn_on", patterns) is False
    assert matches_allowlist("anything", []) is False


def test_sanitize_url_path():
    """Asset URL sanitization blocks traversal, external schemes, and non-asset files."""
    assert _sanitize_url_path("/local/bubby-lockdown.js") == (
        "/local/bubby-lockdown.js",
        "/local/bubby-lockdown.js",
    )
    assert _sanitize_url_path("/hacsfiles/card/card.js?hacstag=123") == (
        "/hacsfiles/card/card.js?hacstag=123",
        "/hacsfiles/card/card.js",
    )
    assert _sanitize_url_path("https://evil.com/x.js") is None
    assert _sanitize_url_path("/local/../secrets.yaml") is None
    assert _sanitize_url_path("/local/secrets.yaml") is None
    assert _sanitize_url_path("relative/path.js") is None


async def test_loop_free_origin_tracking(hass, remote, config_entry):
    """Entities with local UUID origin or remote_origin are not re-imported."""
    remote.states["sensor.master_temp"] = {"state": "22", "attributes": {"unit_of_measurement": "C"}}
    remote.states["sensor.looped_back"] = {
        "state": "1",
        "attributes": {ATTR_REMOTE_ORIGIN: "other-instance-uuid"},
    }
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_EXCLUDE_REMOTE_ENTITIES: True},
    )
    await setup_entry(hass, config_entry)
    await wait_for(lambda: connection_state(hass) == "connected")

    # Master's own entity is relayed and tagged with remote's unique_id
    relayed = hass.states.get("sensor.garage_master_temp")
    assert relayed is not None
    assert relayed.state == "22"
    assert relayed.attributes.get(ATTR_REMOTE_ORIGIN) == config_entry.unique_id

    # Entity already carrying remote_origin is excluded to prevent feedback loops
    assert hass.states.get("sensor.garage_looped_back") is None


async def test_asset_sync_fetches_caches_and_registers(hass, tmp_path):
    """AssetSyncManager fetches Lovelace resources and explicit JS paths, caches, and registers them."""
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "www").mkdir()

    fake_resources = MagicMock()
    fake_resources.async_items = MagicMock(return_value=[])
    fake_resources.async_create_item = AsyncMock()
    hass.data["lovelace"] = SimpleNamespace(resources=fake_resources)

    entry = SimpleNamespace(
        entry_id="entry123",
        options={
            CONF_SYNC_ASSETS: True,
            CONF_SYNC_JS_PATHS: ["/local/bubby-lockdown.js", "/markdown_library/markdown-library-card.js"],
        },
    )

    async def fake_call(cmd, **_kwargs):
        if cmd == "lovelace/resources":
            return {
                "success": True,
                "result": [{"url": "/hacsfiles/kiosk-mode/kiosk-mode.js?hacstag=1", "type": "module"}],
            }
        return {"success": False}

    async def fake_fetch(url):
        return f"// content for {url}".encode(), "application/javascript"

    remote = SimpleNamespace(log_name="remote test", call=fake_call, async_fetch=fake_fetch)
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()

    with patch(
        "homeassistant.components.frontend.add_extra_js_url",
        create=True,
    ) as mock_extra_js:
        mgr = AssetSyncManager(hass, entry, remote)
        result = await mgr.async_sync()

    assert "/hacsfiles/kiosk-mode/kiosk-mode.js" in result["synced"]
    assert "/local/bubby-lockdown.js" in result["synced"]
    assert "/markdown_library/markdown-library-card.js" in result["synced"]
    assert result["failed"] == []

    assert (tmp_path / "www" / "bubby-lockdown.js").read_text() == "// content for /local/bubby-lockdown.js"
    fake_resources.async_create_item.assert_awaited_once_with(
        {"res_type": "module", "url": "/hacsfiles/kiosk-mode/kiosk-mode.js"}
    )
    assert mock_extra_js.call_count == 2


async def test_dashboard_sync_allowlist_and_create(hass):
    """DashboardSyncManager only syncs allowlisted url_paths and creates missing dashboards."""
    dashboards: dict[str, MagicMock] = {}
    hass.data["lovelace"] = SimpleNamespace(dashboards=dashboards)

    async def fake_create_handler(_hass, conn, msg):
        dash = MagicMock()
        dash.async_save = AsyncMock()
        dashboards[msg["url_path"]] = dash
        conn.send_result(msg["id"], {"id": msg["url_path"], **msg})

    hass.data["websocket_api"] = {"lovelace/dashboards/create": (fake_create_handler, None)}

    entry = SimpleNamespace(options={CONF_SYNC_DASHBOARDS: ["grandparents-kitchen"]})

    async def fake_call(cmd, **kwargs):
        if cmd == "lovelace/dashboards/list":
            return {
                "success": True,
                "result": [
                    {
                        "url_path": "grandparents-kitchen",
                        "title": "Kitchen",
                        "icon": "mdi:silverware",
                        "require_admin": False,
                        "show_in_sidebar": True,
                    },
                    {"url_path": "admin-only", "title": "Admin"},
                ],
            }
        if cmd == "lovelace/config":
            assert kwargs["url_path"] == "grandparents-kitchen"
            return {"success": True, "result": {"views": [{"title": "Zmanim", "cards": []}]}}
        return {"success": False}

    remote = SimpleNamespace(log_name="remote test", call=fake_call)
    mgr = DashboardSyncManager(hass, entry, remote)
    result = await mgr.async_sync()

    assert result["synced"] == ["grandparents-kitchen"]
    assert result["failed"] == []
    assert result["dry_run"] is False
    assert "admin-only" not in dashboards
    dashboards["grandparents-kitchen"].async_save.assert_awaited_once_with(
        {"views": [{"title": "Zmanim", "cards": []}]}
    )


async def test_proxy_forwarder_ws_and_http_default_deny(hass):
    """ProxyForwarder registers only allowlisted WS commands and HTTP view denies unlisted paths."""
    entry = SimpleNamespace(
        entry_id="entry_proxy",
        options={
            CONF_WS_ALLOWLIST: ["markdown_library/*", "audiobookshelf_ui/*"],
            CONF_HTTP_ALLOWLIST: ["/api/markdown_library/*"],
        },
    )

    async def fake_call(cmd, **_kwargs):
        if cmd == WS_LIST_COMMANDS:
            return {
                "success": True,
                "result": [
                    "markdown_library/search",
                    "audiobookshelf_ui/books",
                    "light/turn_on",
                    "config/auth/list",
                ],
            }
        return {"success": True, "result": {}}

    remote = SimpleNamespace(log_name="remote test", call=fake_call)
    hass.data.setdefault("websocket_api", {})
    forwarder = ProxyForwarder(hass, entry, remote)

    with patch("homeassistant.components.websocket_api.async_register_command") as mock_reg:
        await forwarder.setup_ws()

    registered_cmds = [call.args[1].__dict__ for call in mock_reg.call_args_list]
    assert len(registered_cmds) == 2

    # HTTP default deny check
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    entry.runtime_data = remote
    view = RemoteHttpProxyView("/api/markdown_library/{path:.*}", "api:ha_fleet:proxy:0", "entry_proxy")
    req = make_mocked_request("GET", "/api/states/light.kitchen", app={"hass": hass})
    resp = await view.get(req)
    assert resp.status == 403


async def test_sync_services_registered(hass, remote, config_entry):
    """Bridge sync and Master-only provisioning services are registered on DOMAIN."""
    config_entry.add_to_hass(hass)
    await setup_entry(hass, config_entry)
    await wait_for(lambda: connection_state(hass) == "connected")

    for svc in (
        SERVICE_SYNC_ASSETS,
        SERVICE_SYNC_DASHBOARDS,
        SERVICE_SYNC_PIPELINES,
        SERVICE_SYNC_HELPERS,
        SERVICE_SYNC_ALL,
        SERVICE_ROLLBACK_SYNC,
        SERVICE_REMOTE_CONFIG_FLOW,
        SERVICE_REMOTE_HACS_ADD_REPO,
        SERVICE_REMOTE_HACS_INSTALL,
        SERVICE_REMOTE_RESTART,
        SERVICE_PROVISION_SITE,
    ):
        assert hass.services.has_service(DOMAIN, svc)

    last_sync = hass.states.get("sensor.garage_last_sync")
    assert last_sync is not None
    assert last_sync.attributes.get("status") == "idle"

    # Local time sensor and connection watchdog binary sensor are created
    time_state = hass.states.get("sensor.ha_fleet_local_time")
    assert time_state is not None
    assert "time_zone" in time_state.attributes
    assert "utc_offset" in time_state.attributes
    assert "iso_timestamp" in time_state.attributes

    watchdog = hass.states.get("binary_sensor.garage_connection_watchdog")
    assert watchdog is not None
    assert watchdog.state == "on"


async def test_pipeline_sync_allowlist_and_engine_map(hass):
    """PipelineSyncManager syncs only allowlisted pipelines and maps engine IDs."""
    assert parse_engine_map(["tts.cloud=tts.piper", "bad_entry"]) == {"tts.cloud": "tts.piper"}

    calls: list[dict] = []

    async def fake_local_list(_hass, conn, msg):
        conn.send_result(msg["id"], {"pipelines": [{"id": "p1", "name": "Grandparents Assistant"}]})

    async def fake_local_update(_hass, conn, msg):
        calls.append(msg)
        conn.send_result(msg["id"], msg)

    hass.data["websocket_api"] = {
        "assist_pipeline/pipeline/list": (fake_local_list, None),
        "assist_pipeline/pipeline/update": (fake_local_update, None),
    }

    entry = SimpleNamespace(
        entry_id="pipe_entry",
        options={
            CONF_SYNC_PIPELINES: ["Grandparents Assistant"],
            CONF_PIPELINE_ENGINE_MAP: {"tts.cloud": "tts.piper"},
        },
    )

    async def fake_remote_call(cmd, **_kwargs):
        assert cmd == "assist_pipeline/pipeline/list"
        return {
            "success": True,
            "result": {
                "pipelines": [
                    {
                        "id": "r1",
                        "name": "Grandparents Assistant",
                        "language": "en",
                        "conversation_engine": "conversation.google",
                        "tts_engine": "tts.cloud",
                        "prefer_local_intents": False,
                    },
                    {"id": "r2", "name": "Home Private", "language": "en"},
                ]
            },
        }

    mgr = PipelineSyncManager(hass, entry, SimpleNamespace(log_name="remote test", call=fake_remote_call))
    result = await mgr.async_sync()

    assert result["synced"] == ["Grandparents Assistant"]
    assert result["failed"] == []
    assert len(result["snapshots"]) == 1
    assert len(calls) == 1
    assert calls[0]["pipeline_id"] == "p1"
    assert calls[0]["tts_engine"] == "tts.piper"
    assert calls[0]["prefer_local_intents"] is False


async def test_master_only_provisioning_security_and_calls(hass):
    """Remote provisioning & restart are blocked unless master_control=True."""
    slave_entry = SimpleNamespace(entry_id="slave1", title="Master", options={CONF_MASTER_CONTROL: False})
    remote = SimpleNamespace(log_name="remote test", _api=AsyncMock(return_value={"flow_id": "f1"}), call=AsyncMock(return_value={"success": True}))

    with pytest.raises(HomeAssistantError):
        await async_remote_config_flow(slave_entry, remote, action="start", handler="jewish_calendar")
    with pytest.raises(HomeAssistantError):
        await async_remote_hacs_add_repo(slave_entry, remote, repository="owner/repo")
    with pytest.raises(HomeAssistantError):
        await async_remote_hacs_install(slave_entry, remote, repository="123")
    with pytest.raises(HomeAssistantError):
        await async_remote_restart(slave_entry, remote)

    master_entry = SimpleNamespace(entry_id="master1", title="Grandparents", options={CONF_MASTER_CONTROL: True})
    flow_res = await async_remote_config_flow(master_entry, remote, action="start", handler="jewish_calendar")
    assert flow_res == {"flow_id": "f1"}
    remote._api.assert_awaited_once_with("post", "/api/config/config_entries/flow", {"handler": "jewish_calendar"})

    await async_remote_hacs_add_repo(master_entry, remote, repository="owner/repo", category="integration")
    await async_remote_hacs_install(master_entry, remote, repository="99", version="1.0.0")
    restart_res = await async_remote_restart(master_entry, remote)
    assert restart_res["restarted"] is True


async def test_llm_api_master_only_filtering(hass, remote, config_entry):
    """Master-only LLM API only exposes sites with master_control=True."""
    config_entry.add_to_hass(hass)
    await setup_entry(hass, config_entry)
    await wait_for(lambda: connection_state(hass) == "connected")

    # Default master_control is False -> not exposed to LLM management
    assert _master_entries(hass) == []
    with pytest.raises(HomeAssistantError):
        _resolve_site(hass, "Garage")

    # Enable master_control -> exposed
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_MASTER_CONTROL: True},
    )
    assert len(_master_entries(hass)) == 1
    entry, _ = _resolve_site(hass, "Garage")
    assert entry.entry_id == config_entry.entry_id


async def test_helper_sync_and_extract_refs(hass):
    """HelperSyncManager syncs allowlisted and dashboard-referenced helpers."""
    refs = extract_helper_refs({"views": [{"cards": [{"entity": "input_boolean.tablet_duck"}]}]})
    assert refs == {"input_boolean.tablet_duck"}

    created: list[dict] = []

    async def fake_local_list(_hass, conn, msg):
        conn.send_result(msg["id"], [])

    async def fake_local_create(_hass, conn, msg):
        created.append(msg)
        conn.send_result(msg["id"], msg)

    hass.data["websocket_api"] = {
        "input_boolean/list": (fake_local_list, None),
        "input_boolean/create": (fake_local_create, None),
    }

    async def fake_remote_call(cmd, **_kwargs):
        if cmd == "input_boolean/list":
            return {"success": True, "result": [{"id": "tablet_duck", "name": "Tablet Duck", "icon": "mdi:duck"}]}
        return {"success": True, "result": []}

    entry = SimpleNamespace(options={CONF_SYNC_HELPERS: []})
    mgr = HelperSyncManager(hass, entry, SimpleNamespace(log_name="remote test", call=fake_remote_call))
    result = await mgr.async_sync(extra_entities=refs)

    assert result == {"synced": ["input_boolean.tablet_duck"], "failed": []}
    assert created[0]["name"] == "Tablet Duck"


async def test_dashboard_dry_run_and_rollback_snapshot(hass, tmp_path):
    """dry_run previews without writing; real sync saves a rollback snapshot."""
    hass.config.config_dir = str(tmp_path)
    dash = MagicMock()
    dash.async_load = AsyncMock(return_value={"views": [{"title": "Old"}]})
    dash.async_save = AsyncMock()
    hass.data["lovelace"] = SimpleNamespace(dashboards={"grandparents-kitchen": dash})

    entry = SimpleNamespace(entry_id="snap_entry", options={CONF_SYNC_DASHBOARDS: ["grandparents-kitchen"]})

    async def fake_call(cmd, **_kwargs):
        if cmd == "lovelace/dashboards/list":
            return {"success": True, "result": [{"url_path": "grandparents-kitchen", "title": "Kitchen"}]}
        if cmd == "lovelace/config":
            return {"success": True, "result": {"views": [{"title": "New"}]}}
        return {"success": False}

    mgr = DashboardSyncManager(hass, entry, SimpleNamespace(log_name="remote test", call=fake_call))

    # Dry run does not write
    dry = await mgr.async_sync(dry_run=True)
    assert dry["dry_run"] is True
    assert dry["would_update"] == ["grandparents-kitchen"]
    dash.async_save.assert_not_awaited()

    # Real sync saves snapshot then overwrites; rollback restores old config
    res = await mgr.async_sync(dry_run=False)
    assert len(res["snapshots"]) == 1
    dash.async_save.assert_awaited_with({"views": [{"title": "New"}]})

    rb = await mgr.async_rollback("grandparents-kitchen")
    assert rb["rolled_back"] == "grandparents-kitchen"
    dash.async_save.assert_awaited_with({"views": [{"title": "Old"}]})


async def test_provision_site_chains_steps(hass):
    """provision_site chains HACS -> restart -> config flow -> sync."""
    entry = SimpleNamespace(entry_id="prov1", unique_id="prov_uuid", title="Grandparents", options={CONF_MASTER_CONTROL: True})
    remote = MagicMock()
    remote._hass = hass
    remote.log_name = "remote test"
    remote._api = AsyncMock(side_effect=[{"type": "form", "flow_id": "f1"}, {"type": "create_entry"}])
    remote.call = AsyncMock(return_value={"success": True, "result": {}})
    remote.dashboard_sync = MagicMock(async_push=AsyncMock(return_value={"synced": ["k"], "failed": []}), last_referenced_helpers=set())
    remote.pipeline_sync = MagicMock(async_push=AsyncMock(return_value={"synced": ["p"], "failed": []}))
    remote.asset_sync = MagicMock(async_sync=AsyncMock(return_value={"synced": ["a.js"], "failed": []}))
    remote.helper_sync = MagicMock(async_push=AsyncMock(return_value={"synced": [], "failed": []}))
    remote.record_sync_result = MagicMock()

    report = await async_provision_site(
        entry,
        remote,
        hacs_repos=[{"repository": "owner/repo", "category": "integration"}],
        config_flows=[{"handler": "jewish_calendar", "steps": [{"city": "Jerusalem"}]}],
        restart=True,
        sync_helpers=True,
        sync_all=True,
    )
    assert report["restarted"] is True
    assert len(report["hacs"]) == 1
    assert report["config_flows"][0]["type"] == "create_entry"
    assert report["sync"]["dashboards"] == {"synced": ["k"], "failed": []}
    remote.record_sync_result.assert_called_once_with("ok")


async def test_fleet_hub_register_slave_and_reverse_command(hass):
    """Master hub registers Slaves and dispatches reverse commands over event + WS reply."""
    from custom_components.ha_fleet.fleet_hub import (
        WS_REGISTER_SLAVE,
        WS_SLAVE_REPLY,
        async_send_slave_command,
        get_fleet_slaves,
        ws_register_slave,
        ws_slave_reply,
    )

    conn = MagicMock(user=MagicMock(is_admin=True))
    ws_register_slave(
        hass,
        conn,
        {"id": 1, "type": WS_REGISTER_SLAVE, "uuid": "slave-123", "name": "Grandparents", "time_zone": "Asia/Jerusalem"},
    )
    await hass.async_block_till_done()
    assert "slave-123" in get_fleet_slaves(hass)
    conn.send_result.assert_called_once_with(1, {"registered": True, "uuid": "slave-123"})

    def _reply_on_event(event):
        ws_slave_reply(
            hass,
            MagicMock(user=MagicMock(is_admin=True)),
            {
                "id": 2,
                "type": WS_SLAVE_REPLY,
                "request_id": event.data["request_id"],
                "success": True,
                "result": {"synced": ["grandparents-kitchen"]},
            },
        )

    hass.bus.async_listen_once("ha_fleet_command_slave-123", _reply_on_event)
    res = await async_send_slave_command(hass, "slave-123", "sync_dashboards", timeout=2.0)
    assert res == {"synced": ["grandparents-kitchen"]}


async def test_master_hub_policy_options_and_ws(hass):
    """Master Hub exposes master_policy options flow and serves it via ha_fleet/get_master_policy."""
    from homeassistant import config_entries, data_entry_flow
    from homeassistant.setup import async_setup_component
    from custom_components.ha_fleet.fleet_hub import WS_GET_MASTER_POLICY, ws_get_master_policy

    assert await async_setup_component(hass, "http", {})
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"type": "master"})
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    entry = result["result"]

    opt = await hass.config_entries.options.async_init(entry.entry_id)
    assert opt["step_id"] == "master_policy"
    opt = await hass.config_entries.options.async_configure(
        opt["flow_id"],
        {
            "master_export_entities": ["weather.*", "sensor.ims_feels_like"],
            "ws_allowlist": ["markdown_library/*"],
            "sync_dashboards": ["grandparents-kitchen"],
        },
    )
    assert opt["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY

    conn = MagicMock(user=MagicMock(is_admin=True))
    ws_get_master_policy(hass, conn, {"id": 5, "type": WS_GET_MASTER_POLICY})
    await hass.async_block_till_done()
    conn.send_result.assert_called_once()
    policy = conn.send_result.call_args.args[1]
    assert policy["export_entities"] == ["weather.*", "sensor.ims_feels_like"]
    assert policy["ws_allowlist"] == ["markdown_library/*"]
    assert policy["sync_dashboards"] == ["grandparents-kitchen"]


async def test_async_call_local_ws_handles_async_response_handlers(hass):
    """async_call_local_ws awaits Future resolved by @async_response handlers returning None."""
    from custom_components.ha_fleet.fleet_hub import async_call_local_ws

    def async_response_like_handler(_hass, conn, msg):
        async def _finish():
            conn.send_result(msg["id"], {"ok": True})

        hass.async_create_task(_finish())
        return None

    hass.data["websocket_api"] = {"test/async_cmd": (async_response_like_handler, None)}
    res = await async_call_local_ws(hass, {"type": "test/async_cmd"})
    assert res == {"ok": True}


async def test_master_sync_assets_routes_to_slave_via_fleet_hub(hass):
    """async_sync_assets_for_entry on master_control=True triggers sync_assets on Slave."""
    from custom_components.ha_fleet.asset_sync import async_sync_assets_for_entry
    from custom_components.ha_fleet.fleet_hub import get_fleet_slaves

    get_fleet_slaves(hass)["slave-uuid-1"] = {"uuid": "slave-uuid-1", "name": "Slave", "connected": True}
    master_entry = SimpleNamespace(unique_id="slave-uuid-1", options={CONF_MASTER_CONTROL: True})
    remote = MagicMock()

    with patch(
        "custom_components.ha_fleet.fleet_hub.async_send_slave_command",
        new=AsyncMock(return_value={"synced": ["/local/bubby-lockdown.js"], "failed": []}),
    ) as mock_send:
        res = await async_sync_assets_for_entry(hass, master_entry, remote, force=True)

    mock_send.assert_awaited_once_with(hass, "slave-uuid-1", "sync_assets")
    assert res == {"synced": ["/local/bubby-lockdown.js"], "failed": []}


async def test_repairs_skip_ha_fleet_domain_and_purge_looped_issues(hass, remote, config_entry):
    """_read_repairs ignores ha_fleet repairs and purges persisted looped issues for this entry."""
    from homeassistant.helpers import issue_registry as ir

    config_entry.add_to_hass(hass)
    await setup_entry(hass, config_entry)
    await wait_for(lambda: connection_state(hass) == "connected")

    conn = config_entry.runtime_data
    looped_id = f"{config_entry.entry_id}_{DOMAIN}_other_entry_ha_fleet_loop"
    ir.async_create_issue(
        hass,
        DOMAIN,
        looped_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="remote_issue",
        translation_placeholders={"remote": "Garage", "title": "Loop", "description": "Loop", "url": "http://x"},
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, looped_id) is not None

    conn.call = AsyncMock(
        side_effect=[
            {
                "success": True,
                "result": {
                    "issues": [
                        {"domain": DOMAIN, "issue_id": "nested_loop", "severity": "warning", "translation_key": "remote_issue"},
                        {"domain": "zwave_js", "issue_id": "dead_node", "severity": "warning", "translation_key": "dead"},
                    ]
                },
            },
            {"success": True, "result": {"resources": {}}},
        ]
    )
    await conn._read_repairs()

    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, looped_id) is None
    assert reg.async_get_issue(DOMAIN, f"{config_entry.entry_id}_{DOMAIN}_nested_loop") is None
    assert reg.async_get_issue(DOMAIN, f"{config_entry.entry_id}_zwave_js_dead_node") is not None


async def test_proxy_service_unprefixed_and_return_response(hass, remote, config_entry):
    """ProxyServices supports SupportsResponse/return_response and unprefixed services when not colliding locally."""
    remote.services = {
        "zmanim_forecast": {
            "get_zmanim": {
                "name": "Get zmanim",
                "response": {"optional": True},
            }
        }
    }
    config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            "service_prefix": "master_",
            "proxy_unprefixed": True,
            "services": ["zmanim_forecast.get_zmanim"],
        },
    )
    await setup_entry(hass, config_entry)
    await wait_for(lambda: connection_state(hass) == "connected")
    await wait_for(lambda: hass.services.has_service("zmanim_forecast", "get_zmanim"))

    conn = config_entry.runtime_data
    conn.call = AsyncMock(
        return_value={"success": True, "result": {"response": {"shkia": "17:45"}}}
    )
    resp = await hass.services.async_call(
        "zmanim_forecast",
        "get_zmanim",
        {"date": "2026-12-26"},
        blocking=True,
        return_response=True,
    )
    assert resp == {"shkia": "17:45"}
    conn.call.assert_awaited_once_with(
        "call_service",
        timeout=10,
        domain="zmanim_forecast",
        service="get_zmanim",
        service_data={"date": "2026-12-26"},
        return_response=True,
    )


async def test_http_proxy_unauthenticated_media_routes(hass):
    """Unauthenticated GET/HEAD succeeds only if Master allows it; POST without user returns 401."""
    entry = SimpleNamespace(
        entry_id="entry_media",
        options={CONF_HTTP_ALLOWLIST: ["/api/markdown_library/*"]},
    )
    remote = MagicMock()
    remote.log_name = "remote test"
    remote._verify_ssl = False
    remote._access_token = "master-secret"
    remote._max_msg_size = 1024 * 1024
    remote._full_picture_url = lambda p: f"http://master{p}"
    entry.runtime_data = remote

    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    view = RemoteHttpProxyView("/api/markdown_library/{path:.*}", "api:ha_fleet:proxy:0", "entry_media")

    # Unauthenticated POST -> 401
    post_req = make_mocked_request("POST", "/api/markdown_library/media/photo.jpg", app={"hass": hass})
    assert (await view.post(post_req)).status == 401

    # Unauthenticated GET when Master returns 200 -> 200 (no Bearer token sent)
    mock_resp_ok = MagicMock(status=200, content_type="image/jpeg")
    mock_resp_ok.content.iter_chunked = MagicMock(return_value=aiter([b"imgdata"]))
    cm_ok = MagicMock(__aenter__=AsyncMock(return_value=mock_resp_ok), __aexit__=AsyncMock(return_value=None))
    mock_session = MagicMock(request=MagicMock(return_value=cm_ok))
    with patch("custom_components.ha_fleet.proxy_forwarder.async_get_clientsession", return_value=mock_session):
        get_req = make_mocked_request("GET", "/api/markdown_library/media/photo.jpg", app={"hass": hass})
        resp = await view.get(get_req)
    assert resp.status == 200
    assert resp.body == b"imgdata"
    assert "Authorization" not in mock_session.request.call_args.kwargs["headers"]

    # Unauthenticated GET when Master returns 401 -> 401
    mock_resp_401 = MagicMock(status=401)
    cm_401 = MagicMock(__aenter__=AsyncMock(return_value=mock_resp_401), __aexit__=AsyncMock(return_value=None))
    mock_session_401 = MagicMock(request=MagicMock(return_value=cm_401))
    with patch("custom_components.ha_fleet.proxy_forwarder.async_get_clientsession", return_value=mock_session_401):
        resp_401 = await view.get(get_req)
    assert resp_401.status == 401


async def aiter(items):
    for item in items:
        yield item


async def test_dashboard_strips_unknown_visible_user_uuids(hass):
    """_sanitize_dashboard_config maps Master user UUIDs by name/username and falls back for admin-only views."""
    slave_admin = SimpleNamespace(
        id="slave-admin-id",
        name="Test Admin",
        system_generated=False,
        is_admin=True,
        is_owner=True,
        credentials=[],
    )
    slave_bubby = SimpleNamespace(
        id="slave-bubby-id",
        name="Bubby & Zady",
        system_generated=False,
        is_admin=False,
        is_owner=False,
        credentials=[],
    )
    hass.auth = MagicMock()
    hass.auth.async_get_users = AsyncMock(return_value=[slave_admin, slave_bubby])

    async def fake_remote_call(cmd, **_kwargs):
        if cmd == "ha_fleet/get_user_map":
            return {
                "success": True,
                "result": {
                    "master-admin-uuid": {"name": "Binyamin", "username": "binyamin", "is_admin": True, "is_owner": True},
                    "master-bubby-uuid": {"name": "Bubby & Zady", "username": "bubby", "is_admin": False, "is_owner": False},
                },
            }
        return {"success": False}

    entry = SimpleNamespace(entry_id="dash_vis", options={CONF_SYNC_DASHBOARDS: ["k"]})
    mgr = DashboardSyncManager(hass, entry, SimpleNamespace(call=fake_remote_call))
    cleaned = await mgr._sanitize_dashboard_config(
        {
            "views": [
                {"title": "Kitchen", "visible": [{"user": "master-bubby-uuid"}]},
                {"title": "Admin", "visible": [{"user": "master-admin-uuid"}]},
            ]
        }
    )
    assert cleaned["views"][0]["visible"] == [{"user": "slave-bubby-id"}]
    assert cleaned["views"][1]["visible"] == [{"user": "slave-admin-id"}]


async def test_pipeline_sync_handles_dataclass_objects(hass):
    """PipelineSyncManager handles Pipeline dataclass objects returned by local WS."""
    from dataclasses import dataclass

    @dataclass
    class FakePipeline:
        id: str
        name: str
        language: str = "en"

    calls: list[dict] = []

    def fake_local_list(_hass, conn, msg):
        conn.send_result(msg["id"], {"pipelines": [FakePipeline(id="p1", name="Grandparents Assistant")]})

    def fake_local_update(_hass, conn, msg):
        calls.append(msg)
        conn.send_result(msg["id"], msg)

    hass.data["websocket_api"] = {
        "assist_pipeline/pipeline/list": (fake_local_list, None),
        "assist_pipeline/pipeline/update": (fake_local_update, None),
    }
    entry = SimpleNamespace(entry_id="pipe_dc", options={CONF_SYNC_PIPELINES: ["Grandparents Assistant"]})

    async def fake_remote(_cmd, **_kwargs):
        return {
            "success": True,
            "result": {"pipelines": [{"id": "r1", "name": "Grandparents Assistant", "language": "en"}]},
        }

    mgr = PipelineSyncManager(hass, entry, SimpleNamespace(log_name="remote test", call=fake_remote))
    res = await mgr.async_sync()
    assert res["synced"] == ["Grandparents Assistant"]
    assert calls[0]["pipeline_id"] == "p1"
