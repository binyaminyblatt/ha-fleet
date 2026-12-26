"""Allowlisted WebSocket and HTTP proxy forwarding from Slave to Master (default deny)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from aiohttp import ClientError, web
from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .allowlist import has_wildcard, matches_allowlist, normalize_allowlist
from .const import CONF_HTTP_ALLOWLIST, CONF_WS_ALLOWLIST, DEFAULT_MAX_MSG_SIZE, DOMAIN

_LOGGER = logging.getLogger(__name__)

WS_LIST_COMMANDS = f"{DOMAIN}/list_ws_commands"


@websocket_api.websocket_command({vol.Required("type"): WS_LIST_COMMANDS})
@websocket_api.require_admin
@websocket_api.async_response
async def ws_list_commands(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return registered WebSocket command names so an authorized peer can discover allowlisted commands."""
    handlers = hass.data.get("websocket_api") or {}
    connection.send_result(msg["id"], sorted(handlers.keys()))


class RemoteHttpProxyView(HomeAssistantView):
    """Forwards allowlisted HTTP routes on Slave to Master's authenticated REST/HTTP endpoint."""

    requires_auth = False

    def __init__(self, url: str, name: str, entry_id: str) -> None:
        """Initialize the proxy view for a specific URL pattern."""
        self.url = url
        self.name = name
        self._entry_id = entry_id

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        hass: HomeAssistant = request.app["hass"]
        entry = hass.config_entries.async_get_entry(self._entry_id)
        remote = getattr(entry, "runtime_data", None) if entry else None
        if remote is None or entry is None:
            return web.Response(status=503, text="Remote bridge unavailable")

        allowlist = normalize_allowlist(entry.options.get(CONF_HTTP_ALLOWLIST, []))
        if not matches_allowlist(request.path, allowlist):
            return web.Response(status=403, text="Forbidden by ha_fleet HTTP allowlist")

        is_authed = request.get("hass_user") is not None
        if not is_authed and request.method not in ("GET", "HEAD"):
            return web.Response(status=401, text="Unauthorized")

        target_url = remote._full_picture_url(request.path_qs)
        session = async_get_clientsession(hass, remote._verify_ssl)
        headers: dict[str, str] = {}
        if is_authed:
            headers["Authorization"] = f"Bearer {remote._access_token}"
        if content_type := request.headers.get("Content-Type"):
            headers["Content-Type"] = content_type

        body = await request.read() if request.can_read_body else None
        limit = remote._max_msg_size or DEFAULT_MAX_MSG_SIZE
        try:
            async with asyncio.timeout(30):
                async with session.request(request.method, target_url, headers=headers, data=body) as resp:
                    if not is_authed and resp.status in (401, 403):
                        return web.Response(status=401, text="Unauthorized")
                    payload = bytearray()
                    async for chunk in resp.content.iter_chunked(65536):
                        payload += chunk
                        if len(payload) > limit:
                            return web.Response(status=502, text="Upstream response exceeded max_message_size")
                    return web.Response(
                        status=resp.status,
                        body=bytes(payload),
                        content_type=resp.content_type,
                    )
        except (ClientError, TimeoutError) as err:
            _LOGGER.debug("%s: HTTP proxy error for %s: %s", remote.log_name, request.path, err)
            return web.Response(status=502, text="Bad Gateway")

    async def get(self, request: web.Request, **_kwargs: Any) -> web.StreamResponse:
        return await self._handle(request)

    async def post(self, request: web.Request, **_kwargs: Any) -> web.StreamResponse:
        return await self._handle(request)

    async def put(self, request: web.Request, **_kwargs: Any) -> web.StreamResponse:
        return await self._handle(request)

    async def delete(self, request: web.Request, **_kwargs: Any) -> web.StreamResponse:
        return await self._handle(request)

    async def patch(self, request: web.Request, **_kwargs: Any) -> web.StreamResponse:
        return await self._handle(request)


def _pattern_to_aiohttp_url(pattern: str) -> str | None:
    """Convert an HTTP allowlist pattern like /api/markdown_library/* into an aiohttp route."""
    cleaned = pattern.strip()
    if not cleaned.startswith("/"):
        return None
    if cleaned.endswith("/*"):
        prefix = cleaned[:-2]
        return f"{prefix}/{{path:.*}}"
    if cleaned.endswith("*"):
        prefix = cleaned[:-1]
        return f"{prefix}{{path:.*}}"
    return cleaned


class ProxyForwarder:
    """Manages allowlisted WebSocket and HTTP proxy routes for a RemoteConnection."""

    def __init__(self, hass: HomeAssistant, entry: Any, remote: Any) -> None:
        """Initialize the proxy forwarder."""
        self._hass = hass
        self._entry = entry
        self._remote = remote

    @property
    def ws_allowlist(self) -> list[str]:
        return normalize_allowlist(self._entry.options.get(CONF_WS_ALLOWLIST, []))

    @property
    def http_allowlist(self) -> list[str]:
        return normalize_allowlist(self._entry.options.get(CONF_HTTP_ALLOWLIST, []))

    def setup_http(self) -> None:
        """Register allowlisted HTTP proxy routes on Slave."""
        allowlist = self.http_allowlist
        if not allowlist:
            return
        domain_data = self._hass.data.setdefault(DOMAIN, {})
        registered_routes: set[str] = domain_data.setdefault("http_proxy_routes", set())

        for pattern in allowlist:
            route = _pattern_to_aiohttp_url(pattern)
            if route is None:
                _LOGGER.warning("%s: ignoring invalid HTTP allowlist pattern %r", self._remote.log_name, pattern)
                continue
            if route in registered_routes:
                continue
            safe_name = f"api:{DOMAIN}:proxy:{len(registered_routes)}"
            self._hass.http.register_view(RemoteHttpProxyView(route, safe_name, self._entry.entry_id))
            registered_routes.add(route)

    async def setup_ws(self) -> None:
        """Discover and register allowlisted WebSocket commands on Slave."""
        allowlist = self.ws_allowlist
        if not allowlist:
            return

        commands: set[str] = {item for item in allowlist if not has_wildcard(item)}
        if any(has_wildcard(item) for item in allowlist):
            try:
                reply = await self._remote.call(WS_LIST_COMMANDS)
                if reply.get("success", True):
                    for cmd in reply.get("result") or []:
                        if matches_allowlist(cmd, allowlist):
                            commands.add(cmd)
            except Exception as err:  # pylint: disable=broad-except
                _LOGGER.debug("%s: could not query remote WS commands: %s", self._remote.log_name, err)

        existing = self._hass.data.get("websocket_api") or {}
        domain_data = self._hass.data.setdefault(DOMAIN, {})
        proxied: dict[str, str] = domain_data.setdefault("ws_proxy_commands", {})

        for cmd in sorted(commands):
            if cmd in existing and cmd not in proxied:
                continue  # Never overwrite native HA or locally-installed integration commands
            proxied[cmd] = self._entry.entry_id
            self._register_ws_proxy(cmd)

    def _register_ws_proxy(self, command_type: str) -> None:
        entry_id = self._entry.entry_id

        @websocket_api.websocket_command(
            vol.All(vol.Schema({vol.Required("type"): command_type}, extra=vol.ALLOW_EXTRA))
        )
        @websocket_api.async_response
        async def _ws_proxy_handler(
            hass: HomeAssistant,
            connection: websocket_api.ActiveConnection,
            msg: dict[str, Any],
        ) -> None:
            entry = hass.config_entries.async_get_entry(entry_id)
            remote = getattr(entry, "runtime_data", None) if entry else None
            if remote is None or entry is None:
                connection.send_error(msg["id"], "unavailable", "Remote bridge is not connected")
                return
            allowlist = normalize_allowlist(entry.options.get(CONF_WS_ALLOWLIST, []))
            if not matches_allowlist(msg["type"], allowlist):
                connection.send_error(msg["id"], "forbidden", "Command not allowlisted")
                return
            payload = {k: v for k, v in msg.items() if k not in ("id", "type")}
            try:
                reply = await remote.call(msg["type"], **payload)
            except Exception as err:  # pylint: disable=broad-except
                connection.send_error(msg["id"], "remote_error", str(err))
                return
            if reply.get("success", True):
                connection.send_result(msg["id"], reply.get("result"))
            else:
                err = reply.get("error") or {}
                connection.send_error(msg["id"], err.get("code", "remote_error"), err.get("message", "Remote error"))

        websocket_api.async_register_command(self._hass, _ws_proxy_handler)
