"""Konimbo stops answering partway through an import.

An import that did not read every listing cannot tell an order that left the stages from one
it did not get to: nothing leaves the queue because of it, what it did read is kept, and the
screen says the queue may be partial. The next whole import settles the rest.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import FulfillmentState
from teva_delivery.services.container import Services
from teva_delivery.services.sync import VERIFY_PENDING

from ..fakes import InterruptedStore
from ..support import DANA, build, make_settings

NEW = "הזמנה חדשה"
CANCELLED = "בוטל"
# Three orders of the new-orders listing of the demo store, oldest first, none in a group.
FIRST, SECOND, THIRD = "20002", "20003", "20004"


@pytest.fixture
def interrupted(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    services = build(make_settings(tmp_path), clock)
    services.context.providers.store = InterruptedStore(clock, services.context.config)
    yield services
    services.context.db.dispose()


def konimbo(services: Services) -> InterruptedStore:
    store = services.context.providers.store
    assert isinstance(store, InterruptedStore)
    return store


def state_of(services: Services, order_id: str) -> FulfillmentState:
    item = next(item for item in services.work.queue(DANA).items if order_id in item.order_ids)
    return item.state


def in_queue(services: Services, order_id: str) -> bool:
    return any(order_id in item.order_ids for item in services.work.queue(DANA).items)


@pytest.mark.parametrize("code", ["konimbo_unavailable", "konimbo_rate_limited"])
def test_a_listing_cut_short_takes_nothing_off_the_queue(
    interrupted: Services, clock: ManualClock, code: str
) -> None:
    assert interrupted.sync.run().outcome == "succeeded"
    store = konimbo(interrupted)
    # The office cancels one order and changes another; then Konimbo stops answering after
    # the first order of the new-orders listing.
    store.append_status(SECOND, title=CANCELLED, comment="", username="משרד")
    store.edit(FIRST, name="שם חדש")
    store.cut = (NEW, 1, code)
    clock.advance(600)
    run = interrupted.sync.run()
    assert (run.outcome, run.error) == ("partial", code)
    assert run.counts["left"] == 0
    # What was read is kept; what was not is left as it was, the cancelled order included.
    assert in_queue(interrupted, SECOND) and state_of(interrupted, SECOND) is FulfillmentState.READY
    first = next(item for item in interrupted.work.queue(DANA).items if FIRST in item.order_ids)
    assert interrupted.work.show(DANA, first.id).orders[0].customer_name == "שם חדש"
    state = interrupted.work.queue(DANA).import_state
    assert state is not None and not state.complete
    # Konimbo answers again: the next import is whole, and the cancelled order leaves.
    store.cut = None
    clock.advance(600)
    again = interrupted.sync.run()
    assert (again.outcome, again.counts["left"]) == ("succeeded", 1)
    assert not in_queue(interrupted, SECOND)
    state = interrupted.work.queue(DANA).import_state
    assert state is not None and state.complete


def test_an_order_konimbo_cannot_be_asked_about_waits_for_the_next_import(
    interrupted: Services, clock: ManualClock
) -> None:
    interrupted.sync.run()
    store = konimbo(interrupted)
    # Two orders are on no page of the listing: one shifted off it, one Konimbo no longer has.
    # Konimbo does not answer about the first, so neither is read this time.
    store.hidden = {SECOND, THIRD}
    store.forget(THIRD)
    store.unreadable = {SECOND}
    clock.advance(600)
    run = interrupted.sync.run()
    assert (run.outcome, run.error) == ("partial", "orders_pending_verification")
    assert run.counts[VERIFY_PENDING] == 2 and run.counts["left"] == 0
    assert in_queue(interrupted, SECOND) and in_queue(interrupted, THIRD)
    # Konimbo answers again: the order still in its stage stays, the one it lost leaves.
    store.unreadable = set()
    clock.advance(600)
    again = interrupted.sync.run()
    assert (again.outcome, again.counts["left"], again.counts[VERIFY_PENDING]) == (
        "succeeded",
        1,
        0,
    )
    assert state_of(interrupted, SECOND) is FulfillmentState.READY
    assert not in_queue(interrupted, THIRD)


def test_an_order_with_characters_no_database_stores_does_not_hold_up_the_import(
    interrupted: Services, clock: ManualClock
) -> None:
    store = konimbo(interrupted)
    store.edit(FIRST, name="יוסי\x00 לוי", note="בבקשה \ud83d לעטוף")
    run = interrupted.sync.run()
    assert (run.outcome, run.counts["failed"]) == ("succeeded", 0)
    item = next(item for item in interrupted.work.queue(DANA).items if FIRST in item.order_ids)
    view = interrupted.work.show(DANA, item.id)
    assert view.orders[0].customer_name == "יוסי לוי"
    # An order the office cancels meanwhile still leaves: the imports go on finishing.
    store.append_status(SECOND, title=CANCELLED, comment="", username="משרד")
    clock.advance(600)
    assert interrupted.sync.run().counts["left"] == 1
