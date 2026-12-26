"""Support for proxy services."""
from __future__ import annotations
import logging
import voluptuous as vol
from homeassistant.core import SupportsResponse, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import SERVICE_DESCRIPTION_CACHE

from .const import (
    CONF_PROXY_UNPREFIXED,
    CONF_SERVICE_PREFIX,
    CONF_SERVICES,
    LIST_TIMEOUT,
    SERVICE_CALL_LIMIT,
)

_LOGGER = logging.getLogger(__name__)


class ProxyServices:
    """Manages remote proxy services."""

    def __init__(self, hass, entry, remote):
        """Initialize a new ProxyServices instance."""
        self.hass = hass
        self.entry = entry
        self.remote = remote
        self.remote_services = {}
        self.registered_services = []
        self._service_map: dict[tuple[str, str], str] = {}

    @property
    def services(self):
        """Return list of service names."""
        result = []
        for domain, services in self.remote_services.items():
            for service in services.keys():
                result.append(f"{domain}.{service}")
        return sorted(result)

    async def load(self):
        """Call to make initial registration of services."""
        message = await self.remote.call("get_services", timeout=LIST_TIMEOUT)
        if not message.get("success", True):
            # Only the proxy actions need the list: the states still come, a retry would refuse again.
            _LOGGER.warning("%s does not list its actions, proxy actions are not available: %s",
                            self.remote.log_name, self.remote._error_of(message))
            return
        self._async_got_services(message)

    async def unload(self):
        """Call to unregister all registered services."""
        description_cache = self.hass.data.get(SERVICE_DESCRIPTION_CACHE, {})

        for domain, service_name in self.registered_services:
            self.hass.services.async_remove(domain, service_name)

            # Remove from internal description cache
            service = f"{domain}.{service_name}"
            if service in description_cache:
                del description_cache[service]
        self._service_map.clear()

    def _async_got_services(self, message):
        """Called when list of remote services is available."""
        self.remote_services = message["result"]

        service_prefix = self.entry.options.get(CONF_SERVICE_PREFIX) or ""
        allow_unprefixed = bool(self.entry.options.get(CONF_PROXY_UNPREFIXED, False)) or not service_prefix

        # Created by Home Assistant once something asks for service descriptions (#190)
        description_cache = self.hass.data.setdefault(SERVICE_DESCRIPTION_CACHE, {})
        for service in self.entry.options.get(CONF_SERVICES, []):
            if not valid_entity_id(service):  # free text in the options form; same format as an entity ID
                _LOGGER.warning("%s: ignoring the service %r, expected domain.service", self.remote.log_name, service)
                continue
            domain, service_name = service.split(".")

            if allow_unprefixed and (
                not self.hass.services.has_service(domain, service_name)
                or (domain, service_name) in self.registered_services
            ):
                local_service_name = service_name
            elif service_prefix:
                local_service_name = service_prefix + service_name
            else:
                _LOGGER.warning(
                    "%s: skipping %s.%s because it already exists locally and no service_prefix is set",
                    self.remote.log_name, domain, service_name,
                )
                continue

            service_info = self.remote_services.get(domain, {}).get(service_name)
            resp_cfg = (service_info or {}).get("response")
            if isinstance(resp_cfg, dict):
                supports_response = (
                    SupportsResponse.ONLY if resp_cfg.get("optional") is False else SupportsResponse.OPTIONAL
                )
            else:
                supports_response = SupportsResponse.NONE

            self._service_map[(domain, local_service_name)] = service_name

            self.hass.services.async_register(
                domain,
                local_service_name,
                self._async_handle_service_call,
                vol.Schema({}, extra=vol.ALLOW_EXTRA),
                supports_response=supports_response,
            )

            # <HERE_BE_DRAGON>
            # Service metadata can only be provided via a services.yaml file for a
            # particular component, something not possible here. A cache is used
            # internally for loaded service descriptions and that's abused here. If
            # the internal representation of the cache change, this sill break.
            # </HERE_BE_DRAGONS>
            if service_info:
                description_cache[f"{domain}.{local_service_name}"] = service_info

            if (domain, local_service_name) not in self.registered_services:  # registered again at each reconnection
                self.registered_services.append((domain, local_service_name))

    async def _async_handle_service_call(self, event):
        """Handle service call to proxy service."""
        remote_service = self._service_map.get((event.domain, event.service))
        if remote_service is None:
            service_prefix = self.entry.options.get(CONF_SERVICE_PREFIX) or ""
            remote_service = event.service[len(service_prefix):] if service_prefix else event.service

        return_response = bool(getattr(event, "return_response", False))
        kwargs = {}
        if return_response:
            kwargs["return_response"] = True

        message = await self.remote.call(
            "call_service",
            timeout=SERVICE_CALL_LIMIT,
            domain=event.domain,
            service=remote_service,
            service_data=event.data.copy(),
            **kwargs,
        )
        if not message.get("success", True):
            raise HomeAssistantError((message.get("error") or {}).get("message") or "refused by the remote")
        if return_response:
            return (message.get("result") or {}).get("response")
        return None
