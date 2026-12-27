"""
Connect two Home Assistant instances via the Websocket API.

Modified by Binyamin Blatt for ha_fleet (https://github.com/binyaminyblatt/ha-fleet),
derived from custom-components/remote_homeassistant under Apache-2.0.
"""
from __future__ import annotations
import asyncio
import logging

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import (CONF_ABOVE, CONF_ACCESS_TOKEN, CONF_BELOW,
                                 CONF_DOMAINS, CONF_ENTITIES, CONF_ENTITY_ID,
                                 CONF_EXCLUDE, CONF_HOST, CONF_INCLUDE,
                                 CONF_PORT, CONF_UNIT_OF_MEASUREMENT,
                                 CONF_VERIFY_SSL, SERVICE_RELOAD)
from homeassistant.core import HomeAssistant, SupportsResponse, callback, valid_domain
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.reload import async_integration_yaml_config
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType
from homeassistant.setup import async_setup_component

from custom_components.ha_fleet.views import DiscoveryInfoView

from .allowlist import normalize_allowlist
from .asset_sync import async_sync_assets_for_entry
from .const import (CONF_CAMERA_INTERVAL, CONF_EXCLUDE_REMOTE_ENTITIES, CONF_HTTP_ALLOWLIST,
                    CONF_LOAD_COMPONENTS, CONF_MASTER_CONTROL, CONF_OPTIONS,
                    CONF_PIPELINE_ENGINE_MAP, CONF_SERVICE_PREFIX, CONF_SERVICES,
                    CONF_SYNC_ASSETS, CONF_SYNC_DASHBOARDS, CONF_SYNC_HELPERS, CONF_SYNC_INTERVAL,
                    CONF_SYNC_JS_PATHS, CONF_SYNC_PIPELINES, CONF_WS_ALLOWLIST, DOMAIN, REMOTE_ID,
                    DEFAULT_MAX_MSG_SIZE,
                    SERVICE_PROVISION_SITE, SERVICE_REMOTE_CONFIG_FLOW, SERVICE_REMOTE_HACS_ADD_REPO,
                    SERVICE_REMOTE_HACS_INSTALL, SERVICE_REMOTE_RESTART,
                    SERVICE_ROLLBACK_SYNC, SERVICE_SYNC_ALL, SERVICE_SYNC_ASSETS,
                    SERVICE_SYNC_DASHBOARDS, SERVICE_SYNC_HELPERS, SERVICE_SYNC_PIPELINES)
from .entity_filter import is_pattern
from .connection import (  # noqa: F401  re-exported: sensor, diagnostics, config flow, tests
    DATA_CUSTOMIZE, STATE_AUTH_INVALID, STATE_AUTH_REQUIRED, STATE_CONNECTED, STATE_CONNECTING,
    STATE_DISCONNECTED, STATE_INIT, STATE_RECONNECTING, RemoteConnection, describe_error)
from .fleet_hub import ws_get_master_policy, ws_get_user_map, ws_register_slave, ws_slave_reply
from .llm_api import async_ensure_llm_api
from .pipeline_sync import parse_engine_map
from .proxy_forwarder import ws_list_commands
from .remote_provisioning import (
    async_provision_site,
    async_remote_config_flow,
    async_remote_hacs_add_repo,
    async_remote_hacs_install,
    async_remote_restart,
)
from .rest_api import async_get_discovery_info

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "camera"]

CONF_INSTANCES = "instances"
CONF_SECURE = "secure"
CONF_SUBSCRIBE_EVENTS = "subscribe_events"
CONF_ENTITY_PREFIX = "entity_prefix"
CONF_ENTITY_FRIENDLY_NAME_PREFIX = "entity_friendly_name_prefix"
CONF_FILTER = "filter"
CONF_MAX_MSG_SIZE = "max_message_size"
CONF_LABELS = "labels"
CONF_AREAS = "areas"


DEFAULT_ENTITY_PREFIX = ""
DEFAULT_ENTITY_FRIENDLY_NAME_PREFIX = ""

def entity_ids_or_patterns(value):
    """Entity IDs as Home Assistant validates them, or shell patterns such as sensor.*_battery."""
    if value is None:
        raise vol.Invalid("Entity IDs can not be None")
    if isinstance(value, str):
        value = [item.strip() for item in value.split(",")]
    return [
        item.lower() if isinstance(item, str) and is_pattern(item) else cv.entity_id(item)
        for item in cv.ensure_list(value)
    ]


FILTER_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_ENTITIES, default=[]): entity_ids_or_patterns,
        vol.Optional(CONF_DOMAINS, default=[]): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(CONF_LABELS, default=[]): vol.All(cv.ensure_list, [cv.string]),  # label IDs of the remote
        vol.Optional(CONF_AREAS, default=[]): vol.All(cv.ensure_list, [cv.string]),  # area IDs of the remote
    }
)

INSTANCES_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): cv.string,
        vol.Optional(CONF_PORT, default=8123): cv.port,
        vol.Optional(CONF_SECURE, default=False): cv.boolean,
        vol.Optional(CONF_VERIFY_SSL, default=True): cv.boolean,
        vol.Required(CONF_ACCESS_TOKEN): cv.string,
        vol.Optional(CONF_MAX_MSG_SIZE, default=DEFAULT_MAX_MSG_SIZE): vol.Coerce(int),
        vol.Optional(CONF_EXCLUDE, default={}): FILTER_SCHEMA,
        vol.Optional(CONF_INCLUDE, default={}): FILTER_SCHEMA,
        vol.Optional(CONF_FILTER, default=[]): vol.All(
            cv.ensure_list,
            [
                vol.Schema(
                    {
                        vol.Optional(CONF_ENTITY_ID): cv.string,
                        vol.Optional(CONF_UNIT_OF_MEASUREMENT): cv.string,
                        vol.Optional(CONF_ABOVE): vol.Coerce(float),
                        vol.Optional(CONF_BELOW): vol.Coerce(float),
                    }
                )
            ],
        ),
        vol.Optional(CONF_SUBSCRIBE_EVENTS): cv.ensure_list,
        vol.Optional(CONF_ENTITY_PREFIX,
            default=DEFAULT_ENTITY_PREFIX): cv.string,
        vol.Optional(CONF_ENTITY_FRIENDLY_NAME_PREFIX,
            default=DEFAULT_ENTITY_FRIENDLY_NAME_PREFIX): cv.string,
        vol.Optional(CONF_LOAD_COMPONENTS): cv.ensure_list,
        vol.Required(CONF_SERVICE_PREFIX, default="remote_"): cv.string,
        vol.Optional(CONF_SERVICES): cv.ensure_list,
        vol.Optional(CONF_CAMERA_INTERVAL): vol.All(vol.Coerce(float), vol.Range(min=0, max=3600)),  # as in the options form
        vol.Optional(CONF_EXCLUDE_REMOTE_ENTITIES, default=True): cv.boolean,
        vol.Optional(CONF_SYNC_ASSETS, default=False): cv.boolean,
        vol.Optional(CONF_SYNC_JS_PATHS, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_WS_ALLOWLIST, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_HTTP_ALLOWLIST, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_SYNC_DASHBOARDS, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_SYNC_PIPELINES, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_SYNC_HELPERS, default=[]): vol.All(normalize_allowlist, [cv.string]),
        vol.Optional(CONF_PIPELINE_ENGINE_MAP, default={}): vol.All(parse_engine_map, {cv.string: cv.string}),
        vol.Optional(CONF_SYNC_INTERVAL, default=0): vol.All(vol.Coerce(int), vol.Range(min=0, max=1440)),
        vol.Optional(CONF_MASTER_CONTROL, default=False): cv.boolean,
    }
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_INSTANCES): vol.All(
                    cv.ensure_list, [INSTANCES_SCHEMA]
                ),
            }
        ),
    },
    extra=vol.ALLOW_EXTRA,
)


def async_yaml_to_config_entry(instance_conf):
    """Convert YAML config into data and options used by a config entry."""
    conf = instance_conf.copy()
    options = {}

    for side in (CONF_INCLUDE, CONF_EXCLUDE):
        for key, value in conf.pop(side, {}).items():  # include: {entities: ...} -> include_entities
            options[f"{side}_{key}"] = value

    for option in [
        CONF_FILTER,
        CONF_SUBSCRIBE_EVENTS,
        CONF_ENTITY_PREFIX,
        CONF_ENTITY_FRIENDLY_NAME_PREFIX,
        CONF_LOAD_COMPONENTS,
        CONF_SERVICE_PREFIX,
        CONF_SERVICES,
        CONF_CAMERA_INTERVAL,
        CONF_EXCLUDE_REMOTE_ENTITIES,
        CONF_SYNC_ASSETS,
        CONF_SYNC_JS_PATHS,
        CONF_WS_ALLOWLIST,
        CONF_HTTP_ALLOWLIST,
        CONF_SYNC_DASHBOARDS,
        CONF_SYNC_PIPELINES,
        CONF_SYNC_HELPERS,
        CONF_PIPELINE_ENGINE_MAP,
        CONF_SYNC_INTERVAL,
        CONF_MASTER_CONTROL,
    ]:
        if option in conf:
            options[option] = conf.pop(option)

    return conf, options


async def _async_update_config_entry_if_from_yaml(hass, entries_by_id, conf, position):
    """Update a config entry with the latest yaml."""
    try:
        info = await async_get_discovery_info(
            hass,
            conf[CONF_HOST],
            conf[CONF_PORT],
            conf[CONF_SECURE],
            conf[CONF_ACCESS_TOKEN],
            conf[CONF_VERIFY_SSL],
        )
    except Exception as err:  # pylint: disable=broad-except
        _LOGGER.error("YAML reload of remote instance #%s failed: %s", position, describe_error(err, conf[CONF_HOST]))
    else:
        entry = entries_by_id.get(info["uuid"])
        if entry:
            data, options = async_yaml_to_config_entry(conf)
            hass.config_entries.async_update_entry(entry, data=data, options=options)


async def setup_remote_instance(hass: HomeAssistant.core.HomeAssistant):
    hass.http.register_view(DiscoveryInfoView())
    websocket_api.async_register_command(hass, ws_list_commands)
    websocket_api.async_register_command(hass, ws_register_slave)
    websocket_api.async_register_command(hass, ws_slave_reply)
    websocket_api.async_register_command(hass, ws_get_master_policy)
    websocket_api.async_register_command(hass, ws_get_user_map)


async def async_setup(hass: HomeAssistant.core.HomeAssistant, config: ConfigType):
    """Set up the ha_fleet component."""

    async def _handle_reload(service):
        """Handle reload service call."""
        config = await async_integration_yaml_config(hass, DOMAIN)

        if not config or DOMAIN not in config:
            return

        current_entries = hass.config_entries.async_entries(DOMAIN)
        entries_by_id = {entry.unique_id: entry for entry in current_entries}

        instances = config[DOMAIN][CONF_INSTANCES]
        update_tasks = [
            _async_update_config_entry_if_from_yaml(hass, entries_by_id, instance, position)
            for position, instance in enumerate(instances, 1)
        ]

        await asyncio.gather(*update_tasks)

    def _iter_targets(entry_id: str | None):
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.unique_id == REMOTE_ID:
                continue
            if entry_id and entry.entry_id != entry_id:
                continue
            remote = getattr(entry, "runtime_data", None)
            if remote is not None:
                yield entry, remote

    def _one_target(entry_id: str | None):
        targets = list(_iter_targets(entry_id))
        if not targets:
            raise HomeAssistantError("No matching connected ha_fleet entry found")
        if len(targets) > 1 and not entry_id:
            raise HomeAssistantError("Multiple ha_fleet entries exist; specify entry_id")
        return targets[0]

    async def _handle_sync_assets(service):
        """Handle sync_assets service call."""
        results = {}
        for entry, remote in _iter_targets(service.data.get("entry_id")):
            results[entry.entry_id] = await async_sync_assets_for_entry(hass, entry, remote, force=True)
            remote.record_sync_result("ok")
        return results

    async def _handle_sync_dashboards(service):
        """Handle sync_dashboards service call."""
        dry_run = bool(service.data.get("dry_run", False))
        results = {}
        for entry, remote in _iter_targets(service.data.get("entry_id")):
            if entry.options.get(CONF_MASTER_CONTROL, False):
                results[entry.entry_id] = await remote.dashboard_sync.async_push(dry_run=dry_run)
            else:
                results[entry.entry_id] = await remote.dashboard_sync.async_sync(dry_run=dry_run)
            if not dry_run:
                remote.record_sync_result("ok")
        return results

    async def _handle_sync_pipelines(service):
        """Handle sync_pipelines service call."""
        dry_run = bool(service.data.get("dry_run", False))
        results = {}
        for entry, remote in _iter_targets(service.data.get("entry_id")):
            if entry.options.get(CONF_MASTER_CONTROL, False):
                results[entry.entry_id] = await remote.pipeline_sync.async_push(dry_run=dry_run)
            else:
                results[entry.entry_id] = await remote.pipeline_sync.async_sync(dry_run=dry_run)
            if not dry_run:
                remote.record_sync_result("ok")
        return results

    async def _handle_sync_helpers(service):
        """Handle sync_helpers service call."""
        results = {}
        for entry, remote in _iter_targets(service.data.get("entry_id")):
            if entry.options.get(CONF_MASTER_CONTROL, False):
                results[entry.entry_id] = await remote.helper_sync.async_push()
            else:
                results[entry.entry_id] = await remote.helper_sync.async_sync()
            remote.record_sync_result("ok")
        return results

    async def _handle_sync_all(service):
        """Handle sync_all service call (assets + dashboards + pipelines + helpers)."""
        dry_run = bool(service.data.get("dry_run", False))
        results = {}
        for entry, remote in _iter_targets(service.data.get("entry_id")):
            is_master = bool(entry.options.get(CONF_MASTER_CONTROL, False))
            dash = await (
                remote.dashboard_sync.async_push(dry_run=dry_run)
                if is_master
                else remote.dashboard_sync.async_sync(dry_run=dry_run)
            )
            pipe = await (
                remote.pipeline_sync.async_push(dry_run=dry_run)
                if is_master
                else remote.pipeline_sync.async_sync(dry_run=dry_run)
            )
            if dry_run:
                results[entry.entry_id] = {"dry_run": True, "dashboards": dash, "pipelines": pipe}
                continue
            assets = await async_sync_assets_for_entry(hass, entry, remote, force=True)
            extra = remote.dashboard_sync.last_referenced_helpers
            helpers = await (
                remote.helper_sync.async_push(extra) if is_master else remote.helper_sync.async_sync(extra)
            )
            remote.record_sync_result("ok")
            results[entry.entry_id] = {
                "assets": assets,
                "dashboards": dash,
                "pipelines": pipe,
                "helpers": helpers,
            }
        return results

    async def _handle_rollback_sync(service):
        """Handle rollback_sync service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        kind = service.data["kind"]
        target = service.data["target"]
        snap_path = service.data.get("snapshot_path")
        if kind == "dashboard":
            return await remote.dashboard_sync.async_rollback(target, snap_path)
        return await remote.pipeline_sync.async_rollback(target, snap_path)

    async def _handle_provision_site(service):
        """Handle Master-only provision_site service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        return await async_provision_site(
            entry,
            remote,
            hacs_repos=service.data.get("hacs_repos"),
            config_flows=service.data.get("config_flows"),
            restart=bool(service.data.get("restart", False)),
            sync_helpers=bool(service.data.get("sync_helpers", True)),
            sync_all=bool(service.data.get("sync_all", True)),
        )

    async def _handle_remote_config_flow(service):
        """Handle Master-only remote_config_flow service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        return await async_remote_config_flow(
            entry,
            remote,
            action=service.data["action"],
            handler=service.data.get("handler"),
            flow_id=service.data.get("flow_id"),
            entry_id=service.data.get("target_entry_id"),
            user_input=service.data.get("user_input"),
        )

    async def _handle_remote_hacs_add_repo(service):
        """Handle Master-only remote_hacs_add_repo service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        return await async_remote_hacs_add_repo(
            entry,
            remote,
            repository=service.data["repository"],
            category=service.data.get("category", "integration"),
        )

    async def _handle_remote_hacs_install(service):
        """Handle Master-only remote_hacs_install service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        return await async_remote_hacs_install(
            entry,
            remote,
            repository=service.data["repository"],
            version=service.data.get("version"),
        )

    async def _handle_remote_restart(service):
        """Handle Master-only remote_restart service call."""
        entry, remote = _one_target(service.data.get("entry_id"))
        return await async_remote_restart(entry, remote)

    hass.async_create_task(setup_remote_instance(hass))

    async_register_admin_service(hass,
        DOMAIN,
        SERVICE_RELOAD,
        _handle_reload,
    )
    for svc_name, handler, svc_schema in (
        (SERVICE_SYNC_ASSETS, _handle_sync_assets, vol.Schema({vol.Optional("entry_id"): cv.string})),
        (SERVICE_SYNC_HELPERS, _handle_sync_helpers, vol.Schema({vol.Optional("entry_id"): cv.string})),
        (
            SERVICE_SYNC_DASHBOARDS,
            _handle_sync_dashboards,
            vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("dry_run", default=False): cv.boolean}),
        ),
        (
            SERVICE_SYNC_PIPELINES,
            _handle_sync_pipelines,
            vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("dry_run", default=False): cv.boolean}),
        ),
        (
            SERVICE_SYNC_ALL,
            _handle_sync_all,
            vol.Schema({vol.Optional("entry_id"): cv.string, vol.Optional("dry_run", default=False): cv.boolean}),
        ),
        (
            SERVICE_ROLLBACK_SYNC,
            _handle_rollback_sync,
            vol.Schema({
                vol.Optional("entry_id"): cv.string,
                vol.Required("kind"): vol.In(["dashboard", "pipeline"]),
                vol.Required("target"): cv.string,
                vol.Optional("snapshot_path"): cv.string,
            }),
        ),
        (
            SERVICE_PROVISION_SITE,
            _handle_provision_site,
            vol.Schema({
                vol.Optional("entry_id"): cv.string,
                vol.Optional("hacs_repos"): list,
                vol.Optional("config_flows"): list,
                vol.Optional("restart", default=False): cv.boolean,
                vol.Optional("sync_helpers", default=True): cv.boolean,
                vol.Optional("sync_all", default=True): cv.boolean,
            }),
        ),
    ):
        hass.services.async_register(
            DOMAIN,
            svc_name,
            handler,
            schema=svc_schema,
            supports_response=SupportsResponse.OPTIONAL,
        )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_CONFIG_FLOW,
        _handle_remote_config_flow,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("action"): vol.In(["start", "configure", "abort", "options_start", "options_configure"]),
            vol.Optional("handler"): cv.string,
            vol.Optional("flow_id"): cv.string,
            vol.Optional("target_entry_id"): cv.string,
            vol.Optional("user_input"): dict,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_HACS_ADD_REPO,
        _handle_remote_hacs_add_repo,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("repository"): cv.string,
            vol.Optional("category", default="integration"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_HACS_INSTALL,
        _handle_remote_hacs_install,
        schema=vol.Schema({
            vol.Optional("entry_id"): cv.string,
            vol.Required("repository"): cv.string,
            vol.Optional("version"): cv.string,
        }),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOTE_RESTART,
        _handle_remote_restart,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
        supports_response=SupportsResponse.OPTIONAL,
    )

    instances = config.get(DOMAIN, {}).get(CONF_INSTANCES, [])
    for position, instance in enumerate(instances, 1):  # logs name an instance by its position, not its address
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT, "yaml_position": position}, data=instance
            )
        )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up Home Assistant Fleet from a config entry."""
    _async_import_options_from_yaml(hass, entry)
    if entry.unique_id == REMOTE_ID:
        hass.async_create_task(setup_remote_instance(hass))
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])
        async_ensure_llm_api(hass)
        return True
    else:
        remote = RemoteConnection(hass, entry)
        entry.runtime_data = remote
        entry.async_on_unload(entry.add_update_listener(_update_listener))
        remote.proxy_forwarder.setup_http()

        for domain in entry.options.get(CONF_LOAD_COMPONENTS, []):
            if not valid_domain(domain):  # free text in the options form
                _LOGGER.warning("%s: ignoring the component %r, expected a domain", remote.log_name, domain)
                continue
            hass.async_create_task(async_setup_component(hass, domain, {}))

        # Awaited here: since 2026.12, Home Assistant raises when a forward started
        # during setup ends after it, and the link would then never connect.
        await hass.config_entries.async_forward_entry_setups(entry, ["sensor", "binary_sensor"])
        reason = ""
        try:
            await hass.config_entries.async_forward_entry_setups(entry, ["camera"])
        except ImportError as err:
            reason = f": {err}"  # Home Assistant's camera needs numpy and turbojpeg, which a core-only install can lack
        if remote.add_cameras is None:  # also when the component set-up fails: Home Assistant only logs it
            _LOGGER.warning("%s: remote cameras stay plain states, the camera component cannot load%s",
                            remote.log_name, reason)
        remote.async_start()
        async_ensure_llm_api(hass)

        return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    if entry.unique_id == REMOTE_ID:
        return await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    remote = entry.runtime_data
    remote._is_stopping = True  # no state reaches platforms being unloaded
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        remote._is_stopping = False  # still loaded: its link keeps working
        return False
    await remote.async_stop()
    return True


@callback
def _async_import_options_from_yaml(hass: HomeAssistant, entry: ConfigEntry):
    """Import options from YAML into options section of config entry."""
    if CONF_OPTIONS in entry.data:
        data = entry.data.copy()
        options = data.pop(CONF_OPTIONS)
        hass.config_entries.async_update_entry(entry, data=data, options=options)


async def _update_listener(hass, config_entry):
    """Update listener."""
    await hass.config_entries.async_reload(config_entry.entry_id)

