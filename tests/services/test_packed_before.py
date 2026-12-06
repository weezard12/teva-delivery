"""An order that comes back into a packing list after Konimbo had it waiting for pickup.

The office closes shipped orders with a bulk update whose first choice is "new order" (the
warehouse's training video, stage 3); a slip there returns every shipped order of the list to
the packing lists. The import shows such an order with a warning instead of a plain new order,
so nobody packs and ships it twice. It is not held: the office may send an order again on
purpose.
"""

from typing import Any

from sqlalchemy import select

from teva_delivery.domain.enums import FulfillmentState
from teva_delivery.persistence.models import AuditEvent
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.container import Services
from teva_delivery.services.sync import PACKED_BEFORE

from ..support import DANA

COURIER_ORDER = "20002"
SELF_PICKUP_ORDER = "20005"
NEW_ORDER = "הזמנה חדשה"


def store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def entry(services: Services, title: str, order_id: str = COURIER_ORDER) -> dict[str, Any]:
    return {
        "status_option_title": title,
        "username": "משרד",
        "comment": "",
        "created_at": store(services).get_order(order_id).created_at.isoformat(),
    }


def history(services: Services, order_id: str, *titles: str) -> list[dict[str, Any]]:
    return [entry(services, title, order_id) for title in titles]


def warning_of(services: Services, order_id: str) -> str | None:
    item = next(item for item in services.work.queue(DANA).items if order_id in item.order_ids)
    return services.work.show(DANA, item.id).upstream_warning


def test_an_order_shipped_once_and_returned_by_a_bulk_slip_is_flagged(
    services: Services,
) -> None:
    # Packed by hand in Konimbo, waited for the courier, closed, then returned to "new order".
    titles = ("הודפס למחסן", "ממתין לאיסוף", "סגורה", NEW_ORDER)
    store(services).edit(COURIER_ORDER, statuses=history(services, COURIER_ORDER, *titles))
    run = services.sync.run()
    assert run.outcome == "succeeded"
    assert warning_of(services, COURIER_ORDER) == PACKED_BEFORE
    item = next(item for item in services.work.queue(DANA).items if COURIER_ORDER in item.order_ids)
    # The queue row says so too, and the order is still workable: nothing is held.
    assert item.problem == PACKED_BEFORE
    assert item.state is FulfillmentState.READY
    with services.context.db.session() as session:
        actions = session.scalars(
            select(AuditEvent.action).where(AuditEvent.action == "order.packed_before")
        ).all()
    assert actions == ["order.packed_before"]


def test_a_self_pickup_order_that_waited_for_the_customer_counts_too(
    services: Services,
) -> None:
    titles = ("ממתין לאיסוף עצמי", NEW_ORDER)
    store(services).edit(SELF_PICKUP_ORDER, statuses=history(services, SELF_PICKUP_ORDER, *titles))
    services.sync.run()
    assert warning_of(services, SELF_PICKUP_ORDER) == PACKED_BEFORE


def test_an_order_back_from_awaiting_stock_is_not_flagged(services: Services) -> None:
    # Printed, set aside for a missing product, back in a list: never packed and sent.
    titles = ("הודפס למחסן", "ממתין למלאי", NEW_ORDER)
    store(services).edit(COURIER_ORDER, statuses=history(services, COURIER_ORDER, *titles))
    services.sync.run()
    assert warning_of(services, COURIER_ORDER) is None


def test_orders_with_no_history_are_imported_as_before(services: Services) -> None:
    services.sync.run()
    assert all(item.problem != PACKED_BEFORE for item in services.work.queue(DANA).items)


def test_an_order_that_left_and_came_back_after_shipping_is_flagged(
    services: Services,
) -> None:
    services.sync.run()
    assert warning_of(services, COURIER_ORDER) is None
    # The office packed it by hand and closed it: it leaves the warehouse's lists.
    shipped = ("הודפס למחסן", "ממתין לאיסוף", "סגורה")
    store(services).edit(
        COURIER_ORDER,
        status_option_title="סגורה",
        statuses=history(services, COURIER_ORDER, *shipped),
    )
    services.sync.run()
    items = services.work.queue(DANA).items
    assert all(COURIER_ORDER not in item.order_ids for item in items)
    # A bulk update to "new order" brings it back: back in the queue, with the warning.
    store(services).edit(
        COURIER_ORDER,
        status_option_title=NEW_ORDER,
        statuses=history(services, COURIER_ORDER, *shipped, NEW_ORDER),
    )
    services.sync.run()
    assert warning_of(services, COURIER_ORDER) == PACKED_BEFORE
