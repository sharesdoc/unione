"""Access-key synchronisation and rotation against the LiteLLM gateway.

Only one access key exists at any time. Its plain value lives in
``secrets.json`` (``access.value``); LiteLLM only stores a digest and a unique
alias ``unione-access-<UTC timestamp>``. ``/key/regenerate`` is an enterprise
feature and is never used. Rotation is "create under a new alias -> write
secrets.json -> delete the old key -> clear ``previous``".

The snippets module owns value generation, format messaging and masked display; it calls
:func:`rotate` here. Locking: callers other than ``sync.reconcile`` hold
``run/sync.lock`` through :func:`rotate`.
"""

from __future__ import annotations

from .i18n import t

import os
from datetime import datetime, timedelta, timezone

from . import models, secrets, store
from .litellm_client import ApiError, GatewayUnavailable, LiteLLMClient, LiteLLMError

ALIAS_PREFIX = "unione-access-"
ROTATE_LOCK_TIMEOUT = 30.0
_ALIAS_RETRIES = 3


def new_alias(now: datetime | None = None, millis: bool = True) -> str:
    """Build ``unione-access-<UTC YYYYMMDDhhmmssmmm>`` (still starts with ``ALIAS_PREFIX``).

    别名默认带毫秒，同一秒内连续两次轮换不再撞名；
    前缀不变，孤儿密钥清理（``delete_orphans`` 按前缀识别）不受影响。

    Args:
        now: Time to use (UTC); defaults to the current time.
        millis: Append three millisecond digits (default). ``False`` gives the old second-level form.
    """
    moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    stamp = moment.strftime("%Y%m%d%H%M%S")
    if millis:
        stamp += f"{moment.microsecond // 1000:03d}"
    return ALIAS_PREFIX + stamp


def sync_key(client: LiteLLMClient, access: dict) -> dict:
    """Make the gateway hold exactly the stored access key (idempotent).

    Rules : a missing key is re-created from ``secrets.json`` (empty
    gateway database); a changed model whitelist is repaired by ``/key/update``;
    a non-empty ``previous`` is deleted again (crash recovery).

    Args:
        client: A connected management client.
        access: ``secrets.json`` ``access`` object (``value``, ``key_alias`` ...).

    Returns:
        ``{"actions": [...], "previous_cleared": bool}``; ``actions`` entries are
        ``"key_created"``, ``"key_models_updated"``, ``"previous_deleted"`` or
        ``"orphans_deleted"`` (alias starts with ``unione-access-`` but is not the current one).
        Empty ``access`` (not initialised yet) returns no actions.

    Raises:
        LiteLLMError: Any management call failed (the caller records it).
    """
    result: dict = {"actions": [], "previous_cleared": False}
    value = access.get("value") if isinstance(access, dict) else None
    if not value:
        return result
    wanted = list(models.SERVICE_NAMES)
    # Probe with the key itself: /key/info is served from LiteLLM's cache and still
    # answers for a key that was deleted behind our back (measured on 1.113.0).
    visible = client.visible_models(value)
    if visible is None:
        client.key_generate(value, wanted, access["key_alias"])
        result["actions"].append("key_created")
    elif sorted(visible) != sorted(wanted):
        client.key_update(value, wanted)
        result["actions"].append("key_models_updated")
    previous = access.get("previous")
    if previous and previous != value:
        try:
            client.key_delete([previous])
        except ApiError as exc:
            if exc.status not in (400, 404):  # already gone is fine
                raise
        result["actions"].append("previous_deleted")
        result["previous_cleared"] = True
    elif previous:
        result["previous_cleared"] = True
    if delete_orphans(client, access["key_alias"]):
        result["actions"].append("orphans_deleted")
    return result


def delete_orphans(client: LiteLLMClient, current_alias: str) -> list[str]:
    """Delete gateway keys whose alias starts with ``unione-access-`` but is not the current one.

    : a crash between ``key_generate`` and ``secrets.json`` leaves a valid key
    nobody holds; the next reconcile reclaims it. Runs under ``sync.lock`` (callers are
    ``sync.reconcile`` and nothing else), so a rotation in flight cannot be mistaken
    for an orphan. Only the managed prefix is touched; foreign keys are never deleted.
    Listing/deleting is best effort: an ``ApiError`` (e.g. a gateway without the list
    endpoint) is ignored and retried next round; availability/auth errors propagate.
    Traceability: .

    Returns:
        The aliases that were deleted.
    """
    try:
        orphans = sorted({a for a in client.key_aliases() if a.startswith(ALIAS_PREFIX) and a != current_alias})
        if orphans:
            client.key_delete_aliases(orphans)
    except ApiError:
        return []
    return orphans


def clear_previous(home: str | os.PathLike[str] | None = None) -> dict:
    """Clear ``access.previous`` after the old key was deleted from the gateway.

    Returns:
        The saved config document (its ``revision`` has advanced by one).
    """
    return secrets.set("access.previous", None, home=home)


def rotate(new_value: str, home: str | os.PathLike[str] | None = None,
           client: LiteLLMClient | None = None, now: datetime | None = None) -> dict:
    """Replace the access key: new alias -> switch -> delete the old one.

    Holds ``run/sync.lock`` (waits up to 30 s for a running reconcile) and
    refuses to change anything while the gateway is not ready.

    Args:
        new_value: New key, ``sk-`` prefix and at least 16 characters.
        home: UniOne data root.
        client: Optional client (tests); default is built from ``gateway/.env``.
        now: Optional clock (tests).

    Returns:
        ``{"key_alias": str, "updated_at": str, "previous_deleted": bool,
        "unchanged": bool}``. ``unchanged`` is true when ``new_value`` equals the
        stored one (idempotent: only the whitelist is refreshed, alias kept).

    Raises:
        models.ValidationError: The value format is invalid.
        GatewayUnavailable: The gateway is not ready; nothing was modified.
        LiteLLMError: A gateway call failed. If the new key was already created
            but ``secrets.json`` could not be written, it is deleted again.
        store.ConflictError: Another reconcile held the lock for over 30 s.
    """
    if not isinstance(new_value, str) or not new_value.startswith("sk-") or len(new_value) < 16:
        raise models.ValidationError(t("访问密钥必须以 sk- 开头且长度不少于 16 位"))
    root = store.home_path(home)
    store._ensure_layout(root)
    with store._file_lock(root / "run" / "sync.lock", ROTATE_LOCK_TIMEOUT):
        client = client or LiteLLMClient.from_home(root)
        if not client.readiness():
            raise GatewayUnavailable(t("网关未就绪，未做任何修改"))
        config_doc, secret_doc = store._read_pair(root)
        revision_before = config_doc["revision"]
        access = secret_doc.get("access") or {}
        old_value = access.get("value")
        wanted = list(models.SERVICE_NAMES)
        if old_value == new_value:
            if client.visible_models(new_value) is None:
                client.key_generate(new_value, wanted, access["key_alias"])
            else:
                client.key_update(new_value, wanted)
            return {"key_alias": access["key_alias"], "updated_at": access.get("updated_at"),
                    "previous_deleted": False, "unchanged": True}
        stale = access.get("previous")
        if stale and stale != old_value:
            try:
                client.key_delete([stale])  # leftover of an earlier half-finished rotation
            except LiteLLMError:
                pass
        moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
        alias = _create_with_fresh_alias(client, new_value, wanted, now or datetime.now(timezone.utc))
        old_time = access.get("updated_at")
        if old_time:
            floor = datetime.fromisoformat(old_time.replace("Z", "+00:00")) + timedelta(seconds=1)
            moment = max(moment, floor)
        stamp = moment.isoformat().replace("+00:00", "Z")
        try:
            saved = secrets.set("access", {"value": new_value, "previous": old_value, "key_alias": alias,
                                           "updated_at": stamp}, home=root)
        except Exception:
            try:
                client.key_delete([new_value])
            except LiteLLMError:
                pass
            raise
        deleted = False
        if old_value:
            try:
                client.key_delete([old_value])
                deleted = True
            except ApiError as exc:
                deleted = exc.status in (400, 404)
            except LiteLLMError:
                deleted = False
        else:
            deleted = True
        if deleted:
            saved = clear_previous(root)
        if saved["revision"] == revision_before + (2 if deleted else 1):  # only our own writes happened
            from . import sync  # local import: sync imports this module
            sync.note_own_revision(root, revision_before, saved["revision"])
        return {"key_alias": alias, "updated_at": stamp, "previous_deleted": deleted, "unchanged": False}


def _create_with_fresh_alias(client: LiteLLMClient, value: str, wanted: list[str], now: datetime) -> str:
    """Create the key under a millisecond alias, advancing 1 ms and retrying on an alias conflict.

    第一次就用毫秒别名，不再依赖网关拒绝后才重试。

    Raises:
        LiteLLMError: Creation failed for a reason other than an alias conflict,
            or all alias attempts conflicted.
    """
    last: LiteLLMError | None = None
    for attempt in range(_ALIAS_RETRIES):
        alias = new_alias(now + timedelta(milliseconds=attempt))
        try:
            client.key_generate(value, wanted, alias)
            return alias
        except ApiError as exc:
            if exc.status != 400 or "alias" not in str(exc).lower():
                raise
            last = exc
    assert last is not None
    raise last
