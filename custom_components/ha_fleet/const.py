"""Constants used by integration.

Modified for ha_fleet (https://github.com/binyaminyblatt/ha-fleet), derived from
custom-components/remote_homeassistant under Apache-2.0.
"""

CONF_OPTIONS = "options"
CONF_REMOTE_INFO = "remote_info"
CONF_LOAD_COMPONENTS = "load_components"
CONF_SERVICE_PREFIX = "service_prefix"
CONF_SERVICES = "services"
CONF_PROXY_UNPREFIXED = "proxy_unprefixed"

CONF_FILTER = "filter"
CONF_SECURE = "secure"
CONF_API_PASSWORD = "api_password"
CONF_SUBSCRIBE_EVENTS = "subscribe_events"
CONF_ENTITY_PREFIX = "entity_prefix"
CONF_ENTITY_FRIENDLY_NAME_PREFIX = "entity_friendly_name_prefix"
CONF_MAX_MSG_SIZE = "max_message_size"
CONF_CAMERA_INTERVAL = "camera_interval"  # seconds between two images asked of the remote

CONF_INCLUDE_DOMAINS = "include_domains"
CONF_INCLUDE_ENTITIES = "include_entities"
CONF_EXCLUDE_DOMAINS = "exclude_domains"
CONF_EXCLUDE_ENTITIES = "exclude_entities"
CONF_INCLUDE_LABELS = "include_labels"
CONF_EXCLUDE_LABELS = "exclude_labels"
CONF_INCLUDE_AREAS = "include_areas"
CONF_EXCLUDE_AREAS = "exclude_areas"

CONF_MAIN = "main"  # translation keys of the first screen (selector.instance_type)
CONF_REMOTE = "remote"
CONF_ROLE_MASTER = "master"
CONF_ROLE_SLAVE = "slave"

ATTR_REMOTE_ORIGIN = "remote_origin"
CONF_EXCLUDE_REMOTE_ENTITIES = "exclude_remote_entities"
CONF_SYNC_ASSETS = "sync_assets"
CONF_SYNC_JS_PATHS = "sync_js_paths"
CONF_WS_ALLOWLIST = "ws_allowlist"
CONF_HTTP_ALLOWLIST = "http_allowlist"
CONF_SYNC_DASHBOARDS = "sync_dashboards"
CONF_SYNC_PIPELINES = "sync_pipelines"
CONF_SYNC_HELPERS = "sync_helpers"
CONF_PIPELINE_ENGINE_MAP = "pipeline_engine_map"
CONF_SYNC_INTERVAL = "sync_interval"
CONF_MASTER_CONTROL = "master_control"
CONF_MASTER_EXPORT_ENTITIES = "master_export_entities"

SERVICE_SYNC_ASSETS = "sync_assets"
SERVICE_SYNC_DASHBOARDS = "sync_dashboards"
SERVICE_SYNC_PIPELINES = "sync_pipelines"
SERVICE_SYNC_HELPERS = "sync_helpers"
SERVICE_SYNC_ALL = "sync_all"
SERVICE_ROLLBACK_SYNC = "rollback_sync"
SERVICE_REMOTE_CONFIG_FLOW = "remote_config_flow"
SERVICE_REMOTE_HACS_ADD_REPO = "remote_hacs_add_repo"
SERVICE_REMOTE_HACS_INSTALL = "remote_hacs_install"
SERVICE_REMOTE_RESTART = "remote_restart"
SERVICE_PROVISION_SITE = "provision_site"

DOMAIN = "ha_fleet"

REMOTE_ID = "remote"

# replaces 'from homeassistant.core import SERVICE_CALL_LIMIT'
SERVICE_CALL_LIMIT = 10

# All the states (or actions) of a large remote over a slow upload (4G, ADSL): far more than a command.
# Only a remote that never answers ends here; a dead link is caught by the heartbeat.
LIST_TIMEOUT = 300

DEFAULT_MAX_MSG_SIZE = 16*1024*1024
