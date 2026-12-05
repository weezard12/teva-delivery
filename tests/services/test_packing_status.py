"""An order that is being packed is in the packing status ("הודפס למחסן") in Konimbo: every
order of the package, each time its packing starts, and never written twice."""

from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import PACKING_STATUS, StoreKind
from teva_delivery.domain.enums import Action, FulfillmentState, JobState, ReviewDecision
from teva_delivery.persistence.models import Fulfillment, Job
from teva_delivery.services.container import Services

from ..live import PICKUP, TRANSMIT, LiveStores, jobs, konimbo, opened
from ..support import ADMIN, DANA, act, pack_everything, settle


def normal_mode(
    live: LiveStores,
    store: StoreKind = "konimbo",
    *,
    labels: bool = False,
    transmit_on: str | None = None,
) -> Services:
    """Normal mode with the packing status the service comes with."""
    overrides = {"konimbo_status_preparing": PACKING_STATUS}
    if transmit_on is not None:
        overrides["transmit_on"] = transmit_on
    return live(store, writes=True, labels=labels, **overrides)


def preparing(services: Services) -> list[Job]:
    return [job for job in jobs(services) if job.payload.get("purpose") == "preparing"]


def status(services: Services, order_id: str) -> str | None:
    return konimbo(services).get_order(order_id).status_title


def reopened(services: Services, package: int) -> None:
    """The packer goes back to the list and opens the order again."""
    services.work.release(DANA, package, overview=True)
    services.work.open(DANA, package)


def package_of_two(services: Services) -> tuple[int, list[str]]:
    review = services.duplicates.reviews()[0]
    services.duplicates.decide(ADMIN, review.id, ReviewDecision.CONSOLIDATE)
    with services.context.db.session() as session:
        package = next(row for row in session.scalars(select(Fulfillment)) if len(row.orders) > 1)
        return package.id, sorted(order.id for order in package.orders)


def test_packing_an_order_moves_it_to_the_packing_status(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    assert status(normal, order_id) == PACKING_STATUS == "הודפס למחסן"
    assert konimbo(normal).writes == [(order_id, PACKING_STATUS)]
    # It stays the warehouse's through the next imports, and ends waiting for pickup.
    normal.sync.run()
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED
    assert status(normal, order_id) == PICKUP


def test_every_order_of_a_package_gets_the_packing_status(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    package, orders = package_of_two(normal)
    assert len(orders) == 2
    normal.work.open(DANA, package)
    settle(normal, clock)
    assert [status(normal, order) for order in orders] == [PACKING_STATUS, PACKING_STATUS]
    assert sorted(konimbo(normal).writes) == [(order, PACKING_STATUS) for order in orders]
    # One write each, however often the package is opened.
    reopened(normal, package)
    settle(normal, clock)
    assert len(preparing(normal)) == 2 and len(konimbo(normal).writes) == 2


def test_opening_an_order_again_never_writes_the_status_twice(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    view = opened(normal)
    # Before the worker sent it: the write is on its way.
    reopened(normal, view.id)
    assert len(preparing(normal)) == 1
    settle(normal, clock)
    # After it landed: the order is in the status.
    reopened(normal, view.id)
    settle(normal, clock)
    assert len(preparing(normal)) == 1
    assert konimbo(normal).writes == [(view.orders[0].id, PACKING_STATUS)]


def test_an_order_already_in_the_packing_status_is_not_written_to(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    order_id = normal.work.queue(DANA).items[0].order_ids[0]
    # The office moved it to the warehouse by hand, as it always did.
    konimbo(normal).edit(order_id, status_option_title=PACKING_STATUS)
    normal.sync.run()
    queued = normal.work.queue(DANA).items[0]
    assert (queued.order_ids, queued.state) == ([order_id], FulfillmentState.READY)
    view = opened(normal)
    assert view.orders[0].id == order_id
    settle(normal, clock)
    assert preparing(normal) == [] and konimbo(normal).writes == []
    assert status(normal, order_id) == PACKING_STATUS


def test_an_order_that_came_back_from_missing_stock_is_marked_again(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    view = opened(normal)
    order_id = view.orders[0].id
    before = status(normal, order_id)
    settle(normal, clock)
    act(
        normal,
        DANA,
        view.id,
        Action.REPORT_MISSING_INVENTORY,
        line_id=view.lines[0].id,
        reason="נגמר",
    )
    normal.work.release(DANA, view.id, overview=True)
    settle(normal, clock)
    assert status(normal, order_id) == normal.context.config().status_awaiting_inventory
    # The stock arrived: the order goes back to its stage, and to the queue.
    normal.work.resolve_inventory(DANA, view.id)
    settle(normal, clock)
    assert status(normal, order_id) == before
    # Packed again, it is an order being packed again.
    normal.work.open(DANA, view.id)
    settle(normal, clock)
    assert status(normal, order_id) == PACKING_STATUS
    first, second = preparing(normal)
    assert (first.idempotency_key, second.idempotency_key) == (
        f"preparing:{view.id}",
        f"preparing:{view.id}:{order_id}:2",
    )
    assert konimbo(normal).writes.count((order_id, PACKING_STATUS)) == 2


def test_a_status_the_store_does_not_know_is_reported_once(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    konimbo(normal).ignored_titles.add(PACKING_STATUS)
    view = opened(normal)
    settle(normal, clock)
    (failed,) = preparing(normal)
    assert (failed.state, failed.last_error) == (JobState.FAILED, "konimbo_status_unknown")
    # Opening the order again does not add another line to its history: a person looks at
    # the failed write on the office screen.
    reopened(normal, view.id)
    settle(normal, clock)
    assert len(preparing(normal)) == 1
    assert konimbo(normal).writes == [(view.orders[0].id, PACKING_STATUS)]


def test_safe_mode_keeps_one_packing_status_write_per_order(
    live: LiveStores, clock: ManualClock
) -> None:
    safe = normal_mode(live, "safe")
    view = opened(safe)
    settle(safe, clock)
    # Konimbo still shows the stage: the write was kept, not sent.
    safe.sync.run()
    reopened(safe, view.id)
    settle(safe, clock)
    (kept,) = preparing(safe)
    assert (kept.state, kept.dry_run) == (JobState.SUCCEEDED, True)
    assert konimbo(safe).writes == []


def test_an_order_sent_to_cargo_when_packing_starts_is_not_moved_back(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live, labels=True, transmit_on="claim")
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    # The status that sends it to Cargo also says the warehouse has it.
    assert status(normal, order_id) == TRANSMIT
    reopened(normal, view.id)
    settle(normal, clock)
    assert preparing(normal) == []
    assert status(normal, order_id) == TRANSMIT
    assert konimbo(normal).writes == [(order_id, TRANSMIT)]


def test_an_order_that_left_the_warehouse_is_not_given_the_packing_status(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    # The office cancelled it while it was open here, and the import saw that.
    konimbo(normal).edit(order_id, status_option_title="מבוטל")
    normal.sync.run()
    reopened(normal, view.id)
    settle(normal, clock)
    assert len(preparing(normal)) == 1
    assert status(normal, order_id) == "מבוטל"


def test_an_order_the_office_sent_to_cargo_by_hand_is_not_moved_back(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live, labels=True)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    assert status(normal, order_id) == PACKING_STATUS
    # The office moved it on in Konimbo while it was open here, and the import saw that.
    konimbo(normal).edit(order_id, status_option_title=TRANSMIT)
    normal.sync.run()
    reopened(normal, view.id)
    settle(normal, clock)
    assert len(preparing(normal)) == 1
    assert status(normal, order_id) == TRANSMIT
    assert konimbo(normal).writes == [(order_id, PACKING_STATUS)]


def test_a_packing_status_still_on_its_way_never_replaces_a_later_one(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = normal_mode(live, labels=True)
    view = opened(normal)
    order_id = view.orders[0].id
    # Before the worker wrote it, the office sent the order to Cargo in Konimbo.
    konimbo(normal).edit(order_id, status_option_title=TRANSMIT)
    settle(normal, clock)
    (stopped,) = preparing(normal)
    assert (stopped.state, stopped.last_error) == (JobState.FAILED, "job_superseded")
    assert status(normal, order_id) == TRANSMIT
    assert konimbo(normal).writes == []
    # The package itself is not held up by it.
    assert normal.work.show(DANA, view.id).state is FulfillmentState.PACKING
