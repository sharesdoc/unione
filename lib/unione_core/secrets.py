"""Accessors for secrets.json; mutations also advance config revision."""

from __future__ import annotations

import copy
from typing import Any

from . import models, store

def get(key: str | None = None, default: Any = None, home: str | None = None) -> Any:
    """Return a defensive copy of all secrets or one dotted-path value.

    No secret value is interpolated into exceptions or log messages.
    """
    _, value = store._read_pair(home)
    if key is None or key == "":
        return value
    current: Any = value
    for part in key.split("."):
        if not isinstance(current, dict) or part not in current:
            return copy.deepcopy(default)
        current = current[part]
    return copy.deepcopy(current)


def set(key: str, value: Any, home: str | None = None, expected_revision: int | None = None) -> dict:
    """Set one secret value and increment revision; access rotation is an object write."""
    if not isinstance(key, str) or not key or any(not part for part in key.split(".")):
        raise ValueError("secret key must be a non-empty dotted path")
    if key in {"access.value", "access.key_alias", "access.updated_at"}:
        raise models.ValidationError("access key value, alias, and timestamp must be updated as one complete object")
    parts = key.split(".")

    def mutate(config: dict, secret_doc: dict) -> None:
        cursor = secret_doc
        for part in parts[:-1]:
            existing = cursor.get(part)
            if existing is None:
                existing = {}
                cursor[part] = existing
            if not isinstance(existing, dict):
                raise models.ValidationError("secret path conflicts with existing value")
            cursor = existing
        cursor[parts[-1]] = copy.deepcopy(value)

    return store._update_pair(mutate, expected_revision=expected_revision, home=home)
