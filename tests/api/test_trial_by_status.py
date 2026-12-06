"""Normal mode on trial for every order that is in the status of an order being packed.

An admin moves an order to "הודפס למחסן" in Konimbo's admin, as the office does by hand; the
import finds it there, it joins the trial, and the rest of its packing is done here. Every
other order stays locked.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from teva_delivery.app import stores_of
from teva_delivery.core.config import PACKING_STATUS
from teva_delivery.persistence.models import AuditEvent, Job, RuntimeSetting
from teva_delivery.providers.demo import HOME
from teva_delivery.services.stores import ACTIVE_KEY

from ..support import ADMIN_TOKEN, headers
from .stores import Setup, action, info, not_reads, run_workers, switch

# The real store's orders: a self pickup order and a home delivery, both in the queue, and
# three that look like one customer's duplicates and wait with their group.
PICKUP = "30003"
HOME_DELIVERY = "30005"
QUEUED = [PICKUP, HOME_DELIVERY]
PACKER = {**headers(), "X-Teva-Store": "konimbo"}
CONFIRMED = {**PACKER, "X-Teva-Confirm-Store": "yes"}
ADMIN = {**headers(ADMIN_TOKEN), "X-Teva-Store": "konimbo", "X-Teva-Confirm-Store": "yes"}


@pytest.fixture
def store(setup: Setup) -> Setup:
    setup.konimbo.add(2, status="הזמנה חדשה", shipping=HOME, seed=11)
    return setup


def queue(client: TestClient) -> dict[str, dict[str, Any]]:
    """The queue's packages by their order number."""
    response = client.get("/api/v1/queue", headers=PACKER)
    assert response.status_code == 200
    return {item["order_ids"][0]: item for item in response.json()["items"]}


def unlocked(client: TestClient) -> list[str]:
    return sorted(order for order, item in queue(client).items() if not item["locked"])


def on_trial(client: TestClient) -> list[str]:
    return [order["id"] for order in info(client)["trial"]["orders"]]


def moved_by_the_office(setup: Setup, order_id: str, status: str = PACKING_STATUS) -> None:
    """Someone changes the order's status in Konimbo's admin."""
    assert setup.konimbo.append_statuses(
        order_id, [{"status_option_title": status, "username": "office"}]
    )


def status_in_konimbo(setup: Setup, order_id: str) -> str:
    order = setup.konimbo.order(order_id)
    assert order is not None
    return str(order["status_option_title"])


def recorded(setup: Setup) -> dict[str, Any]:
    with setup.database("konimbo.sqlite3").session() as session:
        row = session.get(RuntimeSetting, ACTIVE_KEY)
        assert row is not None
        return dict(row.value)


def test_an_order_moved_to_the_packing_status_in_konimbo_joins_the_trial(store: Setup) -> None:
    setup = store
    app = setup.app()
    with TestClient(app) as client:
        stores = stores_of(app)
        status, shown = switch(client, "konimbo", status=PACKING_STATUS)
        assert (status, shown["store"]) == (200, "konimbo")
        # No order is named: the trial is of whatever is in the status, and nothing is yet.
        assert shown["trial"] == {"orders": [], "status": PACKING_STATUS}
        stores.primary.sync.run()
        assert sorted(queue(client)) == QUEUED
        assert client.get("/api/v1/queue", headers=PACKER).json()["held_duplicates"] == 3
        assert unlocked(client) == []
        nothing = client.post("/api/v1/work/next", headers=CONFIRMED)
        assert (nothing.status_code, nothing.json()["code"]) == (404, "no_next_order")

        # The admin moves one order to the status in Konimbo; the next import finds it there.
        moved_by_the_office(setup, PICKUP)
        stores.primary.sync.run()
        assert unlocked(client) == [PICKUP]
        listed = queue(client)
        assert info(client)["trial"] == {
            "orders": [{"id": PICKUP, "fulfillment_id": listed[PICKUP]["id"], "state": "ready"}],
            "status": PACKING_STATUS,
        }
        # Every other order is as locked as in a trial of one order.
        refused = client.post(
            f"/api/v1/fulfillments/{listed[HOME_DELIVERY]['id']}/open", headers=ADMIN
        )
        assert (refused.status_code, refused.json()["code"]) == (409, "trial_other_order")

        # It is in the packing status already: opening it writes nothing, so asks nothing.
        opened = client.post("/api/v1/work/next", headers=PACKER)
        assert opened.status_code == 200, opened.text
        fulfillment = opened.json()["fulfillment"]
        assert [order["id"] for order in fulfillment["orders"]] == [PICKUP]
        for line in fulfillment["lines"]:
            action(
                client,
                CONFIRMED,
                fulfillment["id"],
                action="confirm_product",
                line_id=line["id"],
                everything=True,
            )
        for note in fulfillment["notes"]:
            if note["requires_confirmation"]:
                action(
                    client,
                    CONFIRMED,
                    fulfillment["id"],
                    action="confirm_order_note",
                    note_id=note["id"],
                )
        action(client, CONFIRMED, fulfillment["id"], action="complete_order")
        run_workers(app, setup, minutes=60)
        # The rest of the work was done here: the one status that was left to write.
        assert not_reads(setup) == [f"PUT /v1/orders/{PICKUP}"]
        # A self-pickup order: it waits for the customer, apart from the boxes for Cargo.
        assert status_in_konimbo(setup, PICKUP) == "ממתין לאיסוף עצמי"
        with stores.primary.context.db.session() as session:
            assert {job.order_id for job in session.scalars(select(Job))} == {PICKUP}
        # It left the status, and stays in the trial: what was done to it can still be seen.
        assert info(client)["trial"]["orders"] == [
            {"id": PICKUP, "fulfillment_id": fulfillment["id"], "state": "completed"}
        ]

        # Another order moved later joins as well; the rest stay locked and untouched.
        moved_by_the_office(setup, HOME_DELIVERY)
        run_workers(app, setup, minutes=10)
        assert on_trial(client) == [PICKUP, HOME_DELIVERY]
        assert unlocked(client) == [HOME_DELIVERY]
        for other in ("30001", "30002", "30004"):
            assert status_in_konimbo(setup, other) == "הזמנה חדשה"
        assert not_reads(setup) == [f"PUT /v1/orders/{PICKUP}"]
        with stores.primary.context.db.session() as session:
            joined = session.scalars(
                select(AuditEvent).where(AuditEvent.action == "store.trial_joined")
            ).all()
            assert [event.details["trial_orders"] for event in joined] == [
                [PICKUP],
                [PICKUP, HOME_DELIVERY],
            ]
            assert {event.details["trial_status"] for event in joined} == {PACKING_STATUS}
    assert recorded(setup) == {
        "store": "trial",
        "safe": True,
        "orders": [PICKUP, HOME_DELIVERY],
        "status": PACKING_STATUS,
    }
    # A restart keeps the trial, its orders and its status.
    app = setup.app()
    with TestClient(app) as client:
        stores = stores_of(app)
        assert on_trial(client) == [PICKUP, HOME_DELIVERY]
        assert info(client)["trial"]["status"] == PACKING_STATUS
        assert stores.trial_status() == PACKING_STATUS
        moved_by_the_office(setup, "30004")
        stores.primary.sync.run()
        assert on_trial(client) == [PICKUP, "30004", HOME_DELIVERY]


def test_orders_that_are_in_the_status_already_join_when_the_trial_starts(store: Setup) -> None:
    setup = store
    app = setup.app()
    with TestClient(app) as client:
        stores = stores_of(app)
        # Normal mode has the order from an earlier import, and saw the office move it.
        assert switch(client, "konimbo")[0] == 200
        stores.primary.sync.run()
        moved_by_the_office(setup, HOME_DELIVERY)
        stores.primary.sync.run()
        assert switch(client, "safe")[0] == 200
        status, shown = switch(client, "konimbo", status=PACKING_STATUS)
        assert status == 200
        assert [order["id"] for order in shown["trial"]["orders"]] == [HOME_DELIVERY]
        assert unlocked(client) == [HOME_DELIVERY]


def test_a_trial_can_name_orders_and_take_the_status_too(store: Setup) -> None:
    setup = store
    app = setup.app()
    with TestClient(app) as client:
        stores = stores_of(app)
        status, shown = switch(client, "konimbo", trial=[PICKUP], status=f" {PACKING_STATUS} ")
        assert status == 200
        assert shown["trial"] == {
            "orders": [{"id": PICKUP, "fulfillment_id": None, "state": None}],
            "status": PACKING_STATUS,
        }
        stores.primary.sync.run()
        moved_by_the_office(setup, HOME_DELIVERY)
        stores.primary.sync.run()
        assert on_trial(client) == [PICKUP, HOME_DELIVERY]
        # The named order is not in the status yet: opening it writes it, after a confirmation.
        opening = f"/api/v1/fulfillments/{queue(client)[PICKUP]['id']}/open"
        asked = client.post(opening, headers=PACKER)
        assert (asked.status_code, asked.json()["code"]) == (409, "store_write_unconfirmed")
        assert client.post(opening, headers=CONFIRMED).status_code == 200
        stores.primary.worker.drain()
        assert not_reads(setup) == [f"PUT /v1/orders/{PICKUP}"]
        assert status_in_konimbo(setup, PICKUP) == PACKING_STATUS


def test_only_the_status_of_an_order_being_packed_can_be_a_trials(client: TestClient) -> None:
    # Any other status would open orders nobody moved by hand: the new orders, for example.
    for wanted in ("הזמנה חדשה", "ממתין לאיסוף", "אחר"):
        status, refused = switch(client, "konimbo", status=wanted)
        assert (status, refused["code"]) == (422, "trial_status_invalid"), wanted
    assert switch(client, "konimbo", status="")[0] == 422
    status, refused = switch(client, "safe", status=PACKING_STATUS)
    assert (status, refused["code"]) == (422, "trial_needs_normal_mode")
    status, refused = switch(client, "konimbo", trial=["abc"], status=PACKING_STATUS)
    assert (status, refused["code"]) == (422, "trial_orders_invalid")
    # Nothing changed: the screens still serve safe mode.
    shown = info(client)
    assert (shown["store"], shown["trial"]) == ("safe", None)
    # The settings name the status, and the trial follows them.
    changed = client.patch(
        "/api/v1/settings",
        json={"changes": {"status_preparing": "בהכנה במחסן"}},
        headers=headers(ADMIN_TOKEN),
    )
    assert changed.status_code == 200
    status, refused = switch(client, "konimbo", status=PACKING_STATUS)
    assert (status, refused["code"]) == (422, "trial_status_invalid")
    status, shown = switch(client, "konimbo", status="בהכנה במחסן")
    assert (status, shown["trial"]) == (200, {"orders": [], "status": "בהכנה במחסן"})


def test_orders_join_only_while_the_trial_lasts(store: Setup) -> None:
    setup = store
    app = setup.app()
    with TestClient(app) as client:
        stores = stores_of(app)
        assert switch(client, "konimbo", status=PACKING_STATUS)[0] == 200
        stores.primary.sync.run()
        # Only order numbers join, whatever asked.
        stores.admit(["abc", PICKUP, PICKUP])
        assert on_trial(client) == [PICKUP]
        # A trial of named orders takes no others.
        assert switch(client, "konimbo", trial=[HOME_DELIVERY])[0] == 200
        assert stores.trial_status() is None
        moved_by_the_office(setup, "30004")
        stores.primary.sync.run()
        stores.admit(["30004"])
        assert on_trial(client) == [HOME_DELIVERY]
        # Normal mode for every order, or another mode, ends the trial and its status.
        assert switch(client, "konimbo", status=PACKING_STATUS)[0] == 200
        assert on_trial(client) == ["30004"]
        status, shown = switch(client, "konimbo")
        assert (status, shown["trial"]) == (200, None)
        assert stores.trial_status() is None and stores.trial_orders() is None
        stores.admit([PICKUP])
        assert stores.trial_orders() is None
        assert not any(item["locked"] for item in queue(client).values())
        assert switch(client, "konimbo", status=PACKING_STATUS)[0] == 200
        assert switch(client, "safe")[1]["trial"] is None
        assert stores.trial_status() is None
    assert recorded(setup) == {"store": "safe", "safe": True}


@pytest.mark.parametrize("damaged", [5, "", "   ", ["הודפס למחסן"]])
def test_a_trial_whose_status_cannot_be_read_back_is_never_normal_mode_for_all(
    setup: Setup, damaged: object
) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo", trial=[PICKUP], status=PACKING_STATUS)[0] == 200
    primary = setup.database("konimbo.sqlite3")
    with primary.session(write=True) as session:
        row = session.get(RuntimeSetting, ACTIVE_KEY)
        assert row is not None
        row.value = {**row.value, "status": damaged}
    with TestClient(setup.app()) as client:
        shown = info(client)
        assert (shown["store"], shown["trial"]) == ("safe", None)
    assert recorded(setup) == {"store": "safe", "safe": True}


def test_a_trial_of_a_status_alone_is_not_one_an_older_service_would_open(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo", status=PACKING_STATUS)[0] == 200
    # A service from before trials by status reads a trial that names no order, which it
    # refuses, and falls back to the safest mode. It never reads it as normal mode for all.
    assert recorded(setup) == {
        "store": "trial",
        "safe": True,
        "orders": [],
        "status": PACKING_STATUS,
    }
