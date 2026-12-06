"""A packed order with no courier (self pickup) waits for the customer under a status of its own,
apart from the boxes waiting for Cargo (the office's admin lists both)."""

from pathlib import Path

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState
from teva_delivery.domain.errors import ServiceError
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.completion import OWN_MARKER
from teva_delivery.services.container import Services

from ..support import ADMIN, DANA, act, build, make_settings, pack_everything, settle

SELF_PICKUP_ORDER = "20005"


def store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def ours(services: Services, order_id: str) -> list[str]:
    history = store(services).get_order(order_id)
    return [
        status.title
        for status in history.statuses
        if status.comment and OWN_MARKER in status.comment
    ]


def pack_self_pickup(services: Services, clock: ManualClock) -> int:
    services.sync.run()
    queue = services.work.queue(DANA)
    item = next(item for item in queue.items if SELF_PICKUP_ORDER in item.order_ids)
    view = services.work.open(DANA, item.id).fulfillment
    assert view is not None
    pack_everything(services, DANA, view)
    assert act(services, DANA, view.id, Action.COMPLETE_ORDER).ok
    settle(services, clock)
    return view.id


def test_a_packed_self_pickup_order_waits_under_its_own_status(
    services: Services, clock: ManualClock
) -> None:
    config = services.context.config()
    assert config.status_awaiting_self_pickup == "ממתין לאיסוף עצמי"
    fulfillment_id = pack_self_pickup(services, clock)
    shown = services.work.show(DANA, fulfillment_id)
    assert shown.state is FulfillmentState.COMPLETED
    assert ours(services, SELF_PICKUP_ORDER)[-1] == "ממתין לאיסוף עצמי"
    assert store(services).get_order(SELF_PICKUP_ORDER).status_title == "ממתין לאיסוף עצמי"
    step = next(step for step in shown.steps if step.key == "store_status")
    assert step.message == "עודכן בקונימבו לממתין לאיסוף עצמי"
    assert services.overview.info().statuses["awaiting_self_pickup"] == "ממתין לאיסוף עצמי"


def test_a_courier_order_still_waits_for_cargo(services: Services, clock: ManualClock) -> None:
    services.sync.run()
    view = services.work.next(DANA).fulfillment
    assert view is not None and view.shipping_profile != "none"
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    settle(services, clock)
    assert "ממתין לאיסוף עצמי" not in ours(services, view.orders[0].id)


def test_empty_means_the_awaiting_pickup_status(services: Services, clock: ManualClock) -> None:
    saved = services.overview.update_settings(ADMIN, {"status_awaiting_self_pickup": "  "})
    assert saved.config.status_awaiting_self_pickup == ""
    pack_self_pickup(services, clock)
    assert ours(services, SELF_PICKUP_ORDER)[-1] == "ממתין לאיסוף"
    assert services.overview.info().statuses["awaiting_self_pickup"] == "ממתין לאיסוף"


def test_the_server_default_can_be_empty(tmp_path: Path, clock: ManualClock) -> None:
    built = build(make_settings(tmp_path, konimbo_status_awaiting_self_pickup=""), clock)
    try:
        assert built.context.config().pickup_status(courier=False) == "ממתין לאיסוף"
    finally:
        built.context.db.dispose()


@pytest.mark.parametrize("taken", ["הזמנה חדשה", "הודפס למחסן", "הערת מחסן"])
def test_it_cannot_be_a_stage_packing_or_note_status(services: Services, taken: str) -> None:
    with pytest.raises(ServiceError) as error:
        services.overview.update_settings(ADMIN, {"status_awaiting_self_pickup": taken})
    assert "איסוף עצמי" in error.value.message


def test_customer_service_cannot_share_it(services: Services) -> None:
    with pytest.raises(ServiceError):
        services.overview.update_settings(ADMIN, {"status_customer_service": "ממתין לאיסוף עצמי"})
