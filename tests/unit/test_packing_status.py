"""The status of an order that is being packed ("הודפס למחסן"): the default, settings saved
before it was required, and what the settings screen warns about."""

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import PACKING_STATUS
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import RuntimeSetting
from teva_delivery.services.warehouse_config import (
    SETTINGS_KEY,
    RuntimeConfig,
    WarehouseConfig,
    packing_warnings,
    upgraded,
)

from ..support import make_settings

OTHER = "בהכנה במחסן"


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "settings.sqlite3")
    database.migrate()
    yield database
    database.dispose()


def runtime(tmp_path: Path, db: Database, **overrides: Any) -> RuntimeConfig:
    return RuntimeConfig(make_settings(tmp_path, **overrides), db)


def save(db: Database, value: dict[str, Any], now: datetime) -> None:
    with db.session(write=True) as session:
        session.add(
            RuntimeSetting(key=SETTINGS_KEY, value=value, updated_at=now, updated_by="dana")
        )


def saved(db: Database) -> dict[str, Any]:
    with db.session() as session:
        row = session.get(RuntimeSetting, SETTINGS_KEY)
        assert row is not None
        return dict(row.value)


def codes(config: WarehouseConfig, known: frozenset[str] | None = None) -> list[str]:
    return [warning.code for warning in packing_warnings(config, PACKING_STATUS, known)]


def test_an_order_being_packed_is_printed_for_the_warehouse_by_default(
    tmp_path: Path, db: Database
) -> None:
    config = runtime(tmp_path, db).current()
    assert config.status_preparing == PACKING_STATUS == "הודפס למחסן"
    # An order someone moved there by hand stays the warehouse's.
    assert PACKING_STATUS in config.own_statuses
    assert config.holds(PACKING_STATUS, "שליח עד הבית", "שולם")
    assert codes(config) == []


def test_a_default_that_is_a_stage_here_does_not_stop_the_service(tmp_path: Path) -> None:
    settings = make_settings(tmp_path, konimbo_status_urgent=PACKING_STATUS)
    config = WarehouseConfig.from_settings(settings)
    # The stage keeps its name; the service starts without a packing status and says so.
    assert (config.status_urgent, config.status_preparing) == (PACKING_STATUS, "")
    assert codes(config) == ["packing_status_missing"]
    # A name the deployment chose itself is a mistake it must hear about.
    chosen = make_settings(
        tmp_path, konimbo_status_urgent=PACKING_STATUS, konimbo_status_preparing=PACKING_STATUS
    )
    with pytest.raises(ValueError, match="סטטוס ההכנה"):
        WarehouseConfig.from_settings(chosen)


def test_settings_saved_without_a_packing_status_take_it(
    tmp_path: Path, db: Database, clock: ManualClock
) -> None:
    current = runtime(tmp_path, db)
    old = current.defaults.model_dump(mode="json")
    old.update(status_preparing="", status_urgent="דחוף מאוד", auto_print=True)
    save(db, old, clock())
    config = current.current()
    # Everything the admin chose is still there, with the packing status added.
    assert (config.status_preparing, config.status_urgent, config.auto_print) == (
        PACKING_STATUS,
        "דחוף מאוד",
        True,
    )
    # The next save stores it.
    current.update({"auto_print": False}, actor="dana", now=clock())
    assert saved(db)["status_preparing"] == PACKING_STATUS


def test_settings_that_use_the_name_for_something_else_stay_as_saved(
    tmp_path: Path, db: Database, clock: ManualClock
) -> None:
    current = runtime(tmp_path, db)
    old = current.defaults.model_dump(mode="json")
    old.update(status_preparing="", status_urgent=PACKING_STATUS, label_printer_id="zebra")
    save(db, old, clock())
    config = current.current()
    # Not dropped for the defaults: the admin's stages and printer are kept, and the screen
    # warns that nothing is written when packing starts.
    assert (config.status_urgent, config.label_printer_id) == (PACKING_STATUS, "zebra")
    assert config.status_preparing == ""
    assert codes(config) == ["packing_status_missing"]


def test_a_packing_status_an_admin_chose_stays_and_is_warned_about(
    tmp_path: Path, db: Database, clock: ManualClock
) -> None:
    current = runtime(tmp_path, db)
    old = current.defaults.model_dump(mode="json")
    old["status_preparing"] = OTHER
    save(db, old, clock())
    config = current.current()
    assert config.status_preparing == OTHER
    (warning,) = packing_warnings(config, current.packing_status)
    assert (warning.code, warning.field, warning.value) == (
        "packing_status_differs",
        "status_preparing",
        PACKING_STATUS,
    )
    assert OTHER in warning.text and PACKING_STATUS in warning.text


def test_the_packing_status_cannot_be_cleared(
    tmp_path: Path, db: Database, clock: ManualClock
) -> None:
    current = runtime(tmp_path, db)
    for empty in ("", "   "):
        with pytest.raises(ServiceError) as refused:
            current.update({"status_preparing": empty}, actor="dana", now=clock())
        assert refused.value.code == "settings_invalid"
        assert PACKING_STATUS in refused.value.message
    assert current.current().status_preparing == PACKING_STATUS
    # Another name is the admin's to choose, and a stray space is not part of it.
    changed = current.update({"status_preparing": f" {OTHER} "}, actor="dana", now=clock())
    assert changed.status_preparing == OTHER
    assert saved(db)["status_preparing"] == OTHER


def test_a_deployment_without_a_packing_status_can_still_save_other_settings(
    tmp_path: Path, db: Database, clock: ManualClock
) -> None:
    current = runtime(tmp_path, db, konimbo_status_preparing="")
    assert current.current().status_preparing == ""
    # What the office expects is still the office's status, and the screen says so.
    assert current.packing_status == PACKING_STATUS
    assert codes(current.current()) == ["packing_status_missing"]
    changed = current.update({"auto_print": True}, actor="dana", now=clock())
    assert (changed.auto_print, changed.status_preparing) == (True, "")


def test_what_the_settings_screen_warns_about(tmp_path: Path, db: Database) -> None:
    config = runtime(tmp_path, db).current()
    # Sent to Cargo when packing starts: that order gets the status that sends it.
    sending = config.model_copy(update={"status_transmit": "נשלח ל-Cargo", "transmit_on": "claim"})
    assert sending.transmits_at_claim
    assert codes(sending) == ["packing_status_transmit"]
    # The same status does both: nothing to warn about.
    same = config.model_copy(update={"status_transmit": PACKING_STATUS, "transmit_on": "claim"})
    assert codes(same) == []
    # At the end of packing, or when the service creates the shipment itself, it is not.
    later = sending.model_copy(update={"transmit_on": "complete"})
    own = sending.model_copy(update={"shipment_source": "cargo"})
    assert codes(later) == codes(own) == []
    # A name the store's orders never showed may be spelled differently from Konimbo's.
    assert codes(config, frozenset({"הזמנה חדשה", "ממתין לאיסוף"})) == ["packing_status_unseen"]
    assert codes(config, frozenset({"הזמנה חדשה", PACKING_STATUS})) == []
    # Nothing read from the store yet: nothing to compare with.
    assert codes(config, None) == []


def test_a_few_saved_values_are_not_taken_for_settings_from_before_the_stages(
    tmp_path: Path, db: Database
) -> None:
    defaults = runtime(tmp_path, db, konimbo_status_pickup_points="נקודות חלוקה").defaults
    kept = {"label_printer_id": "zebra", "auto_print": True}
    assert upgraded(kept, defaults) == kept
