"""Frontend JS asset synchronization and registration from Master to Slave."""
from __future__ import annotations

import logging
from pathlib import Path
import posixpath
from typing import Any
from urllib.parse import urlsplit

from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .allowlist import has_wildcard, matches_allowlist, normalize_allowlist
from .const import CONF_MASTER_CONTROL, CONF_SYNC_ASSETS, CONF_SYNC_JS_PATHS, DOMAIN

_LOGGER = logging.getLogger(__name__)

_ALLOWED_EXTENSIONS = (".js", ".mjs", ".css", ".map", ".json", ".woff2", ".png", ".svg")


def _sanitize_url_path(raw_url: str) -> tuple[str, str] | None:
    """Validate and split a remote URL path into (fetch_url, clean_path).

    Returns None for external URLs or unsafe traversal paths.
    """
    if not raw_url or not isinstance(raw_url, str):
        return None
    parsed = urlsplit(raw_url.strip())
    if parsed.scheme or parsed.netloc:
        return None
    if "\x00" in parsed.path or not parsed.path.startswith("/"):
        return None
    normalized = posixpath.normpath(parsed.path)
    if not normalized.startswith("/") or "/../" in f"{normalized}/" or normalized == "/..":
        return None
    if not normalized.lower().endswith(_ALLOWED_EXTENSIONS):
        return None
    fetch_url = normalized if not parsed.query else f"{normalized}?{parsed.query}"
    return fetch_url, normalized


class AssetSyncManager:
    """Fetches, caches, and registers frontend JS assets from the remote Master."""

    def __init__(self, hass: HomeAssistant, entry: Any, remote: Any) -> None:
        """Initialize the asset sync manager."""
        self._hass = hass
        self._entry = entry
        self._remote = remote

    @property
    def enabled(self) -> bool:
        """Return whether automatic asset sync is enabled."""
        return bool(self._entry.options.get(CONF_SYNC_ASSETS, False))

    def _cache_root(self) -> Path:
        return Path(self._hass.config.path(".storage", DOMAIN, "assets", self._entry.entry_id))

    def _write_file(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        tmp_path.write_bytes(data)
        tmp_path.replace(path)

    async def _register_static(self, clean_path: str, local_file: Path) -> None:
        """Register static HTTP serving for clean_path if not already registered."""
        domain_data = self._hass.data.setdefault(DOMAIN, {})
        registered: set[str] = domain_data.setdefault("static_paths", set())
        if clean_path in registered:
            return
        await self._hass.http.async_register_static_paths(
            [StaticPathConfig(clean_path, str(local_file), cache_headers=False)]
        )
        registered.add(clean_path)

    def _register_extra_js(self, clean_path: str) -> None:
        """Register clean_path with Home Assistant's add_extra_js_url once."""
        domain_data = self._hass.data.setdefault(DOMAIN, {})
        extra_urls: set[str] = domain_data.setdefault("extra_js_urls", set())
        if clean_path in extra_urls:
            return
        try:
            from homeassistant.components.frontend import add_extra_js_url
        except ImportError:
            _LOGGER.debug("%s: frontend component not available for add_extra_js_url", self._remote.log_name)
            return
        add_extra_js_url(self._hass, clean_path)
        extra_urls.add(clean_path)

    async def _ensure_lovelace_resource(self, url: str, res_type: str) -> bool:
        """Ensure a synced Lovelace resource exists in Slave's storage collection or via WS."""
        clean_target = urlsplit(url).path
        lovelace_data = self._hass.data.get("lovelace")
        resources = getattr(lovelace_data, "resources", None) if lovelace_data else None
        if resources is not None and hasattr(resources, "async_create_item") and hasattr(resources, "async_items"):
            for item in resources.async_items():
                if urlsplit(item.get("url", "")).path == clean_target:
                    return True
            await resources.async_create_item({"res_type": res_type or "module", "url": url})
            return True

        # Fallback: use lovelace/resources and lovelace/resources/create local WS commands
        try:
            from .fleet_hub import async_call_local_ws

            existing = await async_call_local_ws(self._hass, {"type": "lovelace/resources"}) or []
            for item in existing:
                if urlsplit(item.get("url", "")).path == clean_target:
                    return True
            await async_call_local_ws(
                self._hass,
                {"type": "lovelace/resources/create", "res_type": res_type or "module", "url": url},
            )
            return True
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.debug("%s: could not register lovelace resource %s via WS: %s", self._remote.log_name, url, err)
            return False

    async def async_sync(self, force: bool = False) -> dict[str, list[str]]:
        """Fetch and register Lovelace JS resources and allowlisted JS files from Master."""
        if not force and not self.enabled:
            return {"synced": [], "failed": []}

        patterns = normalize_allowlist(self._entry.options.get(CONF_SYNC_JS_PATHS, []))
        lovelace_items: list[tuple[str, str, str]] = []  # (fetch_url, clean_path, res_type)
        extra_items: list[tuple[str, str]] = []  # (fetch_url, clean_path)

        # 1. Fetch Master's registered Lovelace resources
        try:
            reply = await self._remote.call("lovelace/resources")
            if reply.get("success", True):
                for item in reply.get("result") or []:
                    res_type = item.get("type") or item.get("res_type") or "module"
                    sanitized = _sanitize_url_path(item.get("url", ""))
                    if sanitized is None:
                        continue
                    fetch_url, clean_path = sanitized
                    if not patterns or matches_allowlist(clean_path, patterns) or res_type in ("module", "js"):
                        lovelace_items.append((fetch_url, clean_path, res_type))
        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.warning("%s: could not list remote lovelace resources: %s", self._remote.log_name, err)

        # 2. Add explicit non-wildcard JS paths from CONF_SYNC_JS_PATHS
        seen_clean = {clean for _, clean, _ in lovelace_items}
        for pattern in patterns:
            if has_wildcard(pattern):
                continue
            sanitized = _sanitize_url_path(pattern)
            if sanitized is None:
                _LOGGER.warning("%s: ignoring invalid JS asset path %r", self._remote.log_name, pattern)
                continue
            fetch_url, clean_path = sanitized
            extra_items.append((fetch_url, clean_path))
            seen_clean.add(clean_path)

        synced: list[str] = []
        failed: list[str] = []

        async def _sync_one(fetch_url: str, clean_path: str) -> bool:
            body, _ = await self._remote.async_fetch(fetch_url)
            if body is None:
                failed.append(clean_path)
                return False
            rel_parts = [part for part in clean_path.lstrip("/").split("/") if part]
            cache_file = self._cache_root().joinpath(*rel_parts)
            await self._hass.async_add_executor_job(self._write_file, cache_file, body)

            # For /local/*, also mirror into /config/www if www exists (since http registers /local -> www)
            if clean_path.startswith("/local/") and len(rel_parts) >= 2:
                www_dir = Path(self._hass.config.path("www"))
                if www_dir.is_dir():
                    www_file = www_dir.joinpath(*rel_parts[1:])
                    await self._hass.async_add_executor_job(self._write_file, www_file, body)
            await self._register_static(clean_path, cache_file)
            synced.append(clean_path)
            return True

        for fetch_url, clean_path, res_type in lovelace_items:
            if await _sync_one(fetch_url, clean_path):
                if not await self._ensure_lovelace_resource(clean_path, res_type):
                    if clean_path.lower().endswith((".js", ".mjs")):
                        self._register_extra_js(clean_path)

        for fetch_url, clean_path in extra_items:
            if clean_path not in synced:
                ok = await _sync_one(fetch_url, clean_path)
            else:
                ok = True
            if ok and clean_path.lower().endswith((".js", ".mjs")):
                self._register_extra_js(clean_path)

        _LOGGER.debug("%s: asset sync finished (synced=%s, failed=%s)", self._remote.log_name, len(synced), len(failed))
        return {"synced": synced, "failed": failed}


async def async_sync_assets_for_entry(
    hass: HomeAssistant,
    entry: Any,
    remote: Any,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Run asset sync on Slave, or trigger Slave to pull assets when called on Master."""
    if entry.options.get(CONF_MASTER_CONTROL, False):
        from .fleet_hub import async_send_slave_command, get_fleet_slaves

        if entry.unique_id not in get_fleet_slaves(hass):
            return {"synced": [], "failed": [], "skipped": "slave_not_registered"}
        return await async_send_slave_command(hass, entry.unique_id, "sync_assets")
    return await remote.asset_sync.async_sync(force=force)
