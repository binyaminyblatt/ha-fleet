"""Allowlist matching and normalization helpers (default-deny)."""
from __future__ import annotations

from collections.abc import Iterable
import fnmatch


def normalize_allowlist(values: str | Iterable[str] | None) -> list[str]:
    """Normalize a string or iterable of allowlist patterns into a deduplicated list."""
    if values is None:
        return []
    if isinstance(values, str):
        raw_items = values.split(",")
    else:
        raw_items = values
    seen: set[str] = set()
    result: list[str] = []
    for item in raw_items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


def matches_allowlist(value: str, patterns: Iterable[str]) -> bool:
    """Return True only if value matches at least one allowlist pattern (default deny)."""
    if not value:
        return False
    for pattern in patterns:
        if not pattern:
            continue
        if pattern == value or fnmatch.fnmatchcase(value, pattern):
            return True
    return False


def has_wildcard(pattern: str) -> bool:
    """Return True if pattern contains shell-style wildcard characters."""
    return any(ch in pattern for ch in "*?[")
