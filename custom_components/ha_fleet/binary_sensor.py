"""Binary sensor platform: WebSocket connection watchdog for remote instances."""
from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo

from .const import DOMAIN
from .connection import STATE_CONNECTED

PARALLEL_UPDATES = 0


async def async_setup_entry(hass, config_entry, async_add_entities):
    """Set up the connection watchdog binary sensor for a remote bridge entry."""
    async_add_entities([ConnectionWatchdogBinarySensor(config_entry)])


class ConnectionWatchdogBinarySensor(BinarySensorEntity):
    """Binary sensor indicating whether the WebSocket link to the remote instance is connected."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection_watchdog"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_should_poll = False

    def __init__(self, config_entry) -> None:
        """Initialize the connection watchdog binary sensor."""
        self._entry = config_entry
        self._attr_is_on = config_entry.runtime_data.state == STATE_CONNECTED
        self._attr_unique_id = f"{config_entry.unique_id}_connectivity"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"remote_{config_entry.unique_id}")})

    async def async_added_to_hass(self) -> None:
        """Subscribe to connection state updates."""
        await super().async_added_to_hass()

        def _update_handler(state: str) -> None:
            self._attr_is_on = state == STATE_CONNECTED
            self.schedule_update_ha_state()

        signal = f"ha_fleet_{self._entry.unique_id}"
        self.async_on_remove(async_dispatcher_connect(self.hass, signal, _update_handler))
