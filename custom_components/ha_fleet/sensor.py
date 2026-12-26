"""Sensor platform: connection status, data received, last sync, and local time.

Modified for ha_fleet (https://github.com/binyaminyblatt/ha-fleet), derived from
custom-components/remote_homeassistant under Apache-2.0.
"""
from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import CONF_HOST, CONF_PORT, CONF_VERIFY_SSL, EntityCategory, UnitOfInformation
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import (STATE_AUTH_INVALID, STATE_AUTH_REQUIRED, STATE_CONNECTED,
               STATE_CONNECTING, STATE_DISCONNECTED, STATE_INIT,
               STATE_RECONNECTING)
from .const import (DOMAIN, CONF_ENTITY_PREFIX,
                    CONF_ENTITY_FRIENDLY_NAME_PREFIX,
                    CONF_SECURE, CONF_MAX_MSG_SIZE,
                    DEFAULT_MAX_MSG_SIZE, REMOTE_ID)

PARALLEL_UPDATES = 0  # nothing to fetch: the polled sensor reads a counter
# Data received is read once a minute: a state per message would fill the recorder.
SCAN_INTERVAL = timedelta(minutes=1)


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up sensor based ok config entry."""
    entities = []
    if config_entry.unique_id != REMOTE_ID:
        entities.extend([
            ConnectionStatusSensor(config_entry),
            DataReceivedSensor(config_entry),
            LastSyncSensor(config_entry),
        ])
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get("local_time_sensor_added"):
        domain_data["local_time_sensor_added"] = True
        entities.append(LocalTimeSensor(hass))
    if entities:
        async_add_entities(entities)


class LastSyncSensor(SensorEntity):
    """Timestamp and status of the last bridge sync (assets, dashboards, pipelines, helpers)."""

    _attr_has_entity_name = True
    _attr_translation_key = "last_sync"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, config_entry):
        """Initialize the last sync sensor."""
        self._entry = config_entry
        self._remote = config_entry.runtime_data
        self._attr_unique_id = f"{config_entry.unique_id}_last_sync"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"remote_{config_entry.unique_id}")})

    @property
    def native_value(self):
        return self._remote.last_sync_time

    @property
    def extra_state_attributes(self):
        return {
            "status": self._remote.last_sync_status,
            "last_error": self._remote.last_sync_error,
        }

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        signal = f"ha_fleet_{self._entry.unique_id}_sync"
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal, self.schedule_update_ha_state)
        )


class LocalTimeSensor(SensorEntity):
    """Exposes the instance's local time and timezone for cross-timezone Master automations."""

    _attr_should_poll = False
    _attr_icon = "mdi:clock-outline"
    _attr_name = "Home Assistant Fleet Local Time"
    _attr_unique_id = f"{DOMAIN}_local_time"

    def __init__(self, hass):
        """Initialize the local time sensor."""
        self.hass = hass
        self.entity_id = "sensor.ha_fleet_local_time"
        self._update_time()

    def _update_time(self):
        now = dt_util.now()
        offset = now.utcoffset()
        if offset is not None:
            total_minutes = int(offset.total_seconds() // 60)
            sign = "+" if total_minutes >= 0 else "-"
            hours, mins = divmod(abs(total_minutes), 60)
            utc_offset = f"{sign}{hours:02d}:{mins:02d}"
        else:
            utc_offset = "+00:00"
        self._attr_native_value = now.strftime("%H:%M")
        self._attr_extra_state_attributes = {
            "time_zone": str(self.hass.config.time_zone),
            "utc_offset": utc_offset,
            "iso_timestamp": now.isoformat(),
        }

    async def async_added_to_hass(self):
        """Update local time every minute."""
        await super().async_added_to_hass()
        self._update_time()

        def _tick(_now):
            self._update_time()
            self.schedule_update_ha_state()

        self.async_on_remove(async_track_time_interval(self.hass, _tick, timedelta(minutes=1)))


class DataReceivedSensor(SensorEntity):
    """Bytes received from the remote since the link started: its messages and the camera images."""

    _attr_has_entity_name = True
    _attr_translation_key = "data_received"
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_state_class = SensorStateClass.TOTAL_INCREASING  # back to 0 at each restart or reload
    _attr_native_unit_of_measurement = UnitOfInformation.BYTES
    _attr_suggested_unit_of_measurement = UnitOfInformation.MEGABYTES
    _attr_suggested_display_precision = 1
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, config_entry):
        self._remote = config_entry.runtime_data
        self._attr_unique_id = f"{config_entry.unique_id}_data_received"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"remote_{config_entry.unique_id}")})

    @property
    def native_value(self):
        return self._remote.bytes_received.total()


class ConnectionStatusSensor(SensorEntity):
    """Representation of a ha_fleet sensor."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        STATE_INIT,
        STATE_CONNECTING,
        STATE_CONNECTED,
        STATE_RECONNECTING,
        STATE_DISCONNECTED,
        STATE_AUTH_INVALID,
        STATE_AUTH_REQUIRED,
    ]
    _attr_should_poll = False

    def __init__(self, config_entry):
        """Initialize the ha_fleet sensor."""
        self._entry = config_entry
        self._attr_native_value = config_entry.runtime_data.state

        proto = 'https' if config_entry.data.get(CONF_SECURE) else 'http'
        host = config_entry.data[CONF_HOST]
        port = config_entry.data[CONF_PORT]
        self._attr_unique_id = config_entry.unique_id
        self._attr_device_info = DeviceInfo(
            # The remote's name, not its address: the name ends up in the entity ID.
            name=config_entry.title,
            configuration_url=f"{proto}://{host}:{port}",
            identifiers={(DOMAIN, f"remote_{self._attr_unique_id}")},
        )

    @property
    def extra_state_attributes(self):
        """Return device state attributes."""
        return {
            "host": self._entry.data[CONF_HOST],
            "port": self._entry.data[CONF_PORT],
            "secure": self._entry.data.get(CONF_SECURE, False),
            "verify_ssl": self._entry.data.get(CONF_VERIFY_SSL, True),
            "max_msg_size": self._entry.data.get(CONF_MAX_MSG_SIZE, DEFAULT_MAX_MSG_SIZE),
            "entity_prefix": self._entry.options.get(CONF_ENTITY_PREFIX, ""),
            "entity_friendly_name_prefix": self._entry.options.get(CONF_ENTITY_FRIENDLY_NAME_PREFIX, ""),
            "uuid": self.unique_id,
        }

    async def async_added_to_hass(self):
        """Subscribe to events."""
        await super().async_added_to_hass()

        def _update_handler(state):
            """Update entity state when status was updated."""
            self._attr_native_value = state
            self.schedule_update_ha_state()

        signal = f"ha_fleet_{self._entry.unique_id}"
        self.async_on_remove(
            async_dispatcher_connect(self.hass, signal, _update_handler)
        )
