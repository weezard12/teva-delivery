"""Safe mode and normal mode work by one set of warehouse settings.

They read the same Konimbo, so what an admin sets up while trying things in safe mode (the
stages, the status names, the shipping texts) is what normal mode must work by. With settings
of their own, normal mode could show other orders than safe mode did, and every name had to be
chosen twice. Both now use one ``RuntimeConfig``, whose row is in the primary database. The
mock store keeps settings of its own: its statuses are invented.

``bring_together`` runs when the service starts and does its work once, the first time a
version that shares the settings starts next to safe mode. The shared settings begin as safe
mode's, the ones the office has been working with, and keep what only normal mode can have
chosen: the label printer and whether labels print by themselves (safe mode has no printer).
What normal mode had before is kept aside in ``warehouse_before_shared``, and safe mode's own
row stays where it was, so nothing is lost. For a while the settings screen lists what normal
mode had set differently (``replaced``), so a change in how it works never goes unseen.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ValidationError

from ..domain.identity import SYSTEM_ACTOR
from ..persistence.database import Database
from ..persistence.models import RuntimeSetting
from .warehouse_config import SETTINGS_KEY, RuntimeConfig, WarehouseConfig, upgraded

logger = logging.getLogger("teva_delivery.settings")

# Written once the settings were brought together, so it never runs twice.
SHARED_KEY = "warehouse_shared"
# Normal mode's settings from before, as they were saved.
BEFORE_KEY = "warehouse_before_shared"
# What safe mode never uses: only normal mode's settings say what the office chose.
PRINTER_FIELD = "label_printer_id"
PRINTING_FIELDS = ("auto_print", "require_label_print")
# How long the settings screen says what normal mode had set differently before.
SHOWN_FOR = timedelta(days=14)


class ReplacedSetting(BaseModel):
    """A setting normal mode had another value for before the settings were shared."""

    field: str
    was: Any


def bring_together(runtime: RuntimeConfig, safe: Database, now: datetime) -> bool:
    """Make safe mode's settings the shared ones, once. Returns whether it did so now."""
    primary = runtime.db
    with primary.session() as session:
        if session.get(RuntimeSetting, SHARED_KEY) is not None:
            return False
    with safe.session() as session:
        row = session.get(RuntimeSetting, SETTINGS_KEY)
        tried = (dict(row.value), row.updated_at, row.updated_by) if row is not None else None
    with primary.session(write=True) as session:
        if session.get(RuntimeSetting, SHARED_KEY, with_for_update=True) is not None:
            return False
        own = session.get(RuntimeSetting, SETTINGS_KEY, with_for_update=True)
        before = dict(own.value) if own is not None else None
        shared = _shared(runtime, tried[0] if tried is not None else None, before)
        if own is not None:
            session.add(
                RuntimeSetting(
                    key=BEFORE_KEY,
                    value=before,
                    updated_at=own.updated_at,
                    updated_by=own.updated_by,
                )
            )
        updated_at, updated_by = (tried[1], tried[2]) if tried is not None else (now, SYSTEM_ACTOR)
        if shared is None:
            if own is not None:
                session.delete(own)
        elif own is None:
            session.add(
                RuntimeSetting(
                    key=SETTINGS_KEY, value=shared, updated_at=updated_at, updated_by=updated_by
                )
            )
        else:
            own.value = shared
            own.updated_at = updated_at
            own.updated_by = updated_by
        session.add(
            RuntimeSetting(
                key=SHARED_KEY,
                value={"from": "safe", "safe": tried is not None, "own": before is not None},
                updated_at=now,
                updated_by=SYSTEM_ACTOR,
            )
        )
    runtime.forget()
    logger.info(
        "Safe mode and normal mode now share one set of warehouse settings",
        extra={"event": {"safe_saved": tried is not None, "normal_saved": before is not None}},
    )
    return True


def replaced(runtime: RuntimeConfig, now: datetime) -> list[ReplacedSetting]:
    """What normal mode worked by before the settings were shared, where it is not what the
    shared settings say now. Shown for two weeks, then it is history."""
    with runtime.db.session() as session:
        marker = session.get(RuntimeSetting, SHARED_KEY)
        row = session.get(RuntimeSetting, BEFORE_KEY)
        if marker is None or row is None:
            return []
        since = marker.updated_at
        before = dict(row.value)
    if now - (since if since.tzinfo else since.replace(tzinfo=UTC)) > SHOWN_FOR:
        return []
    had = _config(runtime, before)
    if had is None:
        return []
    current = runtime.current().model_dump(mode="json")
    return [
        ReplacedSetting(field=name, was=value)
        for name, value in had.model_dump(mode="json").items()
        if current.get(name) != value
    ]


def _shared(
    runtime: RuntimeConfig, tried: dict[str, Any] | None, before: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Safe mode's saved settings (``None``: it runs on the defaults) with normal mode's
    printer choices. ``None``: nothing needs saving, the defaults are the shared settings."""
    kept: dict[str, Any] = {}
    if before is not None:
        kept = {field: before[field] for field in PRINTING_FIELDS if field in before}
        if before.get(PRINTER_FIELD):
            kept[PRINTER_FIELD] = before[PRINTER_FIELD]
    base = tried or {}
    shared = {**base, **kept}
    if kept and _config(runtime, shared) is None:
        shared = base
    return shared or None


def _config(runtime: RuntimeConfig, stored: dict[str, Any]) -> WarehouseConfig | None:
    try:
        return WarehouseConfig.model_validate(
            {**runtime.defaults.model_dump(), **upgraded(stored, runtime.defaults)}
        )
    except ValidationError:
        return None
