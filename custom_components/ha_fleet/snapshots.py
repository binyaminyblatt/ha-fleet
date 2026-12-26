"""Pre-overwrite rollback snapshot storage for dashboards and pipelines."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN


def _snapshot_dir(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", DOMAIN, "snapshots", entry_id))


def _safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in value)


async def async_save_snapshot(
    hass: HomeAssistant,
    entry_id: str,
    kind: str,
    target: str,
    data: Any,
) -> str:
    """Persist a pre-overwrite JSON snapshot and return its file path."""
    ts = dt_util.utcnow().strftime("%Y%m%dT%H%M%SZ")
    snap_dir = _snapshot_dir(hass, entry_id)
    snap_file = snap_dir / f"{_safe_name(kind)}__{_safe_name(target)}__{ts}.json"
    latest_file = snap_dir / f"{_safe_name(kind)}__{_safe_name(target)}__latest.json"
    payload = json.dumps(
        {"kind": kind, "target": target, "timestamp": ts, "data": data},
        ensure_ascii=False,
        indent=2,
    )

    def _write() -> None:
        snap_dir.mkdir(parents=True, exist_ok=True)
        snap_file.write_text(payload, encoding="utf-8")
        latest_file.write_text(payload, encoding="utf-8")

    await hass.async_add_executor_job(_write)
    return str(snap_file)


async def async_load_snapshot(
    hass: HomeAssistant,
    entry_id: str,
    kind: str,
    target: str,
    snapshot_path: str | None = None,
) -> dict[str, Any] | None:
    """Load a saved snapshot by explicit path or latest for (kind, target)."""
    if snapshot_path:
        path = Path(snapshot_path)
    else:
        path = _snapshot_dir(hass, entry_id) / f"{_safe_name(kind)}__{_safe_name(target)}__latest.json"

    def _read() -> dict[str, Any] | None:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    return await hass.async_add_executor_job(_read)
