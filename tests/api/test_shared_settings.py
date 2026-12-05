"""Safe mode and normal mode work by one set of warehouse settings; the mock store by its own.

They read the same Konimbo: what the office set up while trying things in safe mode is what
normal mode works by, so both show the same orders and no name is chosen twice.
"""

from typing import Any

from fastapi.testclient import TestClient

from teva_delivery.core.config import PACKING_STATUS
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import RuntimeSetting
from teva_delivery.services.shared_settings import BEFORE_KEY, SHARED_KEY, bring_together
from teva_delivery.services.warehouse_config import SETTINGS_KEY, RuntimeConfig, WarehouseConfig

from ..support import ADMIN_TOKEN, headers, live_settings
from .stores import KONIMBO_TOKEN, Setup, info, switch

ADMIN = headers(ADMIN_TOKEN)


def settings(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/settings", headers=ADMIN)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def change(client: TestClient, **changes: Any) -> dict[str, Any]:
    response = client.patch("/api/v1/settings", json={"changes": changes}, headers=ADMIN)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def defaults(setup: Setup) -> dict[str, Any]:
    settings = live_settings(setup.tmp_path, konimbo_token=KONIMBO_TOKEN)
    return WarehouseConfig.from_settings(settings).model_dump(mode="json")


def prepared(setup: Setup, name: str, value: dict[str, Any] | None, by: str) -> Database:
    """A mode's database as an earlier version of the service left it."""
    db = setup.database(name)
    db.migrate()
    if value is not None:
        with db.session(write=True) as session:
            session.add(
                RuntimeSetting(
                    key=SETTINGS_KEY, value=value, updated_at=setup.clock(), updated_by=by
                )
            )
    return db


def row(db: Database, key: str) -> dict[str, Any] | None:
    with db.session() as session:
        found = session.get(RuntimeSetting, key)
        return dict(found.value) if found is not None else None


def test_safe_and_normal_mode_work_by_the_same_settings(client: TestClient) -> None:
    assert info(client)["store"] == "safe"
    before = settings(client)
    assert before["shared"] is True
    saved = change(client, status_urgent="דחוף מאוד", match_regular="שליח עד הבית")
    assert saved["config"]["status_urgent"] == "דחוף מאוד"
    # Normal mode works by what was just set in safe mode.
    assert switch(client, "konimbo")[0] == 200
    normal = settings(client)
    assert normal["shared"] is True
    assert (normal["config"]["status_urgent"], normal["config"]["match_regular"]) == (
        "דחוף מאוד",
        "שליח עד הבית",
    )
    assert normal["updated_by"] == saved["updated_by"]
    # And the other way round.
    change(client, match_self_pickup="איסוף עצמי")
    assert switch(client, "safe")[0] == 200
    assert settings(client)["config"]["match_self_pickup"] == "איסוף עצמי"
    # The mock store's statuses are invented: its settings are its own.
    assert switch(client, "mock")[0] == 200
    mock = settings(client)
    assert mock["shared"] is False
    assert mock["config"]["status_urgent"] == before["config"]["status_urgent"]
    change(client, status_urgent="דחוף במדומה")
    assert switch(client, "safe")[0] == 200
    assert settings(client)["config"]["status_urgent"] == "דחוף מאוד"


def test_the_settings_safe_mode_worked_by_become_the_shared_ones(setup: Setup) -> None:
    base = defaults(setup)
    tried = {
        **base,
        "status_urgent": "דחוף מאוד",
        "match_regular": "שליח עד הבית",
        "status_preparing": "",
        "label_printer_id": "",
        "auto_print": False,
    }
    before = {
        **base,
        "status_urgent": "שם ישן",
        "shipment_source": "cargo",
        "label_printer_id": "zebra-1",
        "auto_print": True,
    }
    prepared(setup, "safe.sqlite3", tried, "dana")
    prepared(setup, "konimbo.sqlite3", before, "yossi")
    with TestClient(setup.app()) as client:
        for mode in ("safe", "konimbo"):
            assert switch(client, mode)[0] == 200
            shown = settings(client)
            config = shown["config"]
            # What the office set up in safe mode, the stages above all.
            assert (config["status_urgent"], config["match_regular"]) == (
                "דחוף מאוד",
                "שליח עד הבית",
            )
            assert config["shipment_source"] == "konimbo"
            # Safe mode has no printer: the one chosen in normal mode is kept.
            assert (config["label_printer_id"], config["auto_print"]) == ("zebra-1", True)
            # Saved while it was optional: an order being packed now gets the office's status.
            assert config["status_preparing"] == PACKING_STATUS
            assert shown["updated_by"] == "dana"
            # What normal mode worked by until now is listed, so the change is seen.
            assert {item["field"]: item["was"] for item in shown["replaced"]} == {
                "status_urgent": "שם ישן",
                "shipment_source": "cargo",
                "match_regular": base["match_regular"],
            }
        # The mock store's settings were never part of it.
        assert switch(client, "mock")[0] == 200
        assert settings(client)["replaced"] == []
        assert switch(client, "konimbo")[0] == 200
        # A value set back to what normal mode had is no difference any more.
        after = change(client, status_urgent="שם ישן", match_regular=base["match_regular"])
        assert [item["field"] for item in after["replaced"]] == ["shipment_source"]
        change(client, status_urgent="דחוף עכשיו")
        # After two weeks it is history: the row kept aside stays, the screen is quiet.
        setup.clock.advance(15 * 24 * 3600)
        assert settings(client)["replaced"] == []
    primary, safe = setup.databases[1], setup.databases[0]
    # Nothing is lost: normal mode's settings from before are kept aside, safe mode's stay.
    assert row(primary, BEFORE_KEY) == before
    assert row(safe, SETTINGS_KEY) == tried
    assert row(primary, SHARED_KEY) == {"from": "safe", "safe": True, "own": True}
    # It happens once: a later start keeps what was changed since.
    with TestClient(setup.app()) as client:
        assert settings(client)["config"]["status_urgent"] == "דחוף עכשיו"
        assert switch(client, "konimbo")[0] == 200
        assert settings(client)["config"]["status_urgent"] == "דחוף עכשיו"
    assert row(setup.databases[1], BEFORE_KEY) == before


def test_normal_modes_own_settings_give_way_to_the_defaults_safe_mode_ran_on(
    setup: Setup,
) -> None:
    base = defaults(setup)
    before = {**base, "status_urgent": "שם ישן", "label_printer_id": "zebra-1"}
    prepared(setup, "safe.sqlite3", None, "")
    primary = prepared(setup, "konimbo.sqlite3", before, "yossi")
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo")[0] == 200
        config = settings(client)["config"]
        # Safe mode showed the right orders with the defaults: normal mode now reads the same.
        assert config["status_urgent"] == base["status_urgent"]
        assert config["label_printer_id"] == "zebra-1"
    assert row(primary, BEFORE_KEY) == before
    assert row(primary, SETTINGS_KEY) == {
        "label_printer_id": "zebra-1",
        "auto_print": before["auto_print"],
        "require_label_print": before["require_label_print"],
    }


def test_with_nothing_saved_the_defaults_stay(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        assert settings(client)["updated_at"] is None
    primary = setup.databases[0]
    assert row(primary, SETTINGS_KEY) is None and row(primary, BEFORE_KEY) is None
    assert row(primary, SHARED_KEY) == {"from": "safe", "safe": False, "own": False}


def test_bringing_the_settings_together_is_done_once(setup: Setup) -> None:
    base = defaults(setup)
    safe = prepared(setup, "safe.sqlite3", {**base, "status_urgent": "דחוף מאוד"}, "dana")
    primary = prepared(setup, "konimbo.sqlite3", None, "")
    settings = live_settings(setup.tmp_path, konimbo_token=KONIMBO_TOKEN)
    runtime = RuntimeConfig(settings, primary)
    # Read once before: what was cached is forgotten when the row changes underneath.
    assert runtime.current().status_urgent == base["status_urgent"]
    assert bring_together(runtime, safe, setup.clock()) is True
    assert runtime.current().status_urgent == "דחוף מאוד"
    # Safe mode's own row changing later (an older version ran meanwhile) changes nothing.
    with safe.session(write=True) as session:
        found = session.get(RuntimeSetting, SETTINGS_KEY)
        assert found is not None
        found.value = {**base, "status_urgent": "אחר"}
    assert bring_together(runtime, safe, setup.clock()) is False
    assert runtime.current().status_urgent == "דחוף מאוד"


def test_the_screens_say_what_an_order_being_packed_will_be_given(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        shown = {choice["store"]: choice for choice in info(client)["stores"]}
        assert shown["konimbo"]["packing_status"] == shown["safe"]["packing_status"]
        assert shown["konimbo"]["packing_status"] == PACKING_STATUS
        # Nothing was read from the store yet, so no name can be compared with it.
        assert shown["konimbo"]["warnings"] == []
        assert settings(client)["warnings"] == []
        change(client, status_preparing="בהכנה במחסן")
        (warning,) = settings(client)["warnings"]
        assert (warning["code"], warning["field"], warning["value"]) == (
            "packing_status_differs",
            "status_preparing",
            PACKING_STATUS,
        )
        # Before an admin chooses normal mode, its row of the mode list warns too.
        shown = {choice["store"]: choice for choice in info(client)["stores"]}
        assert [w["code"] for w in shown["konimbo"]["warnings"]] == ["packing_status_differs"]
        assert shown["konimbo"]["packing_status"] == "בהכנה במחסן"
        # It can be another status, never none.
        refused = client.patch(
            "/api/v1/settings", json={"changes": {"status_preparing": ""}}, headers=ADMIN
        )
        assert (refused.status_code, refused.json()["code"]) == (422, "settings_invalid")
        assert PACKING_STATUS in refused.json()["detail"]


def test_a_packing_status_the_store_never_showed_is_pointed_out(
    client: TestClient, setup: Setup
) -> None:
    # The orders were imported (the fixture), and none of them ever had this status.
    (warning,) = settings(client)["warnings"]
    assert warning["code"] == "packing_status_unseen" and PACKING_STATUS in warning["text"]
    # The office moves an order to it by hand: the next import sees the name.
    setup.konimbo.append_statuses("30001", [{"status_option_title": PACKING_STATUS}])
    assert client.post("/api/v1/sync/run", headers=ADMIN).status_code == 200
    assert settings(client)["warnings"] == []
