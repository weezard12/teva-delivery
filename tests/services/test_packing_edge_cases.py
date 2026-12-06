"""Edge cases of packing: the end of the queue, undo after other steps, what "next" can still
give, and an order the office changes in Konimbo while it waits half packed."""

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, Category, EventKind, FulfillmentState
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.models import Order, PackingEvent
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.confirmation import StoreWriteUnconfirmed, request_scope
from teva_delivery.services.container import Services
from teva_delivery.services.views import FulfillmentView

from ..live import LiveStores
from ..support import DANA, YOSSI, act, pack_everything, settle

# The demo's consolidation order: three products and one packing note.
FIRST_ORDER = "20008"


@pytest.fixture
def ready(services: Services) -> Services:
    services.sync.run()
    return services


def demo_store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def consolidation_order(services: Services) -> FulfillmentView:
    """Open the consolidation order, then go back to working through every stage."""
    services.work.choose(DANA, category=Category.CONSOLIDATION, batch=None)
    view = services.work.next(DANA).fulfillment
    services.work.choose(DANA, category=None, batch=None)
    assert view is not None and view.orders[0].id == FIRST_ORDER
    return view


def alone(services: Services) -> FulfillmentView:
    """Open the consolidation order as a batch of one: "next" has nothing after it."""
    view = consolidation_order(services)
    services.work.choose(DANA, category=None, batch=[view.id])
    return view


def no_next(services: Services) -> None:
    with pytest.raises(ServiceError) as error:
        services.work.next(DANA)
    assert error.value.code == "no_next_order"


# The end of the queue.


def test_missing_stock_on_the_last_order_still_goes_to_wait_on_next(
    ready: Services, clock: ManualClock
) -> None:
    view = alone(ready)
    reported = act(ready, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=view.lines[0].id)
    assert "תעבור לממתין למלאי" in reported.speech
    no_next(ready)
    # As the packer was told: the order waits for stock and Konimbo hears what is missing,
    # although no order came after it.
    shown = ready.work.show(DANA, view.id)
    assert shown.state is FulfillmentState.AWAITING_INVENTORY and shown.holder is None
    assert ready.work.current(DANA).fulfillment is None
    settle(ready, clock)
    order = demo_store(ready).get_order(FIRST_ORDER)
    assert order.status_title == ready.context.config().status_awaiting_inventory
    assert view.lines[0].title in (order.statuses[-1].comment or "")


def test_a_packed_last_order_stays_on_the_screen_for_its_label(ready: Services) -> None:
    view = alone(ready)
    pack_everything(ready, DANA, view)
    act(ready, DANA, view.id, Action.COMPLETE_ORDER)
    no_next(ready)
    current = ready.work.current(DANA).fulfillment
    assert current is not None and current.id == view.id
    assert current.state is FulfillmentState.PACKED


def test_the_last_orders_missing_report_is_confirmed_first_in_normal_mode(
    live: LiveStores,
) -> None:
    normal = live()
    view = normal.work.next(DANA).fulfillment
    assert view is not None
    normal.work.choose(DANA, category=None, batch=[view.id])
    act(normal, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=view.lines[0].id)
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as asked:
        normal.work.next(DANA)
    assert [effect.order_id for effect in asked.value.effects] == [view.orders[0].id]
    # Nothing was kept: the order is still open with the packer.
    assert normal.work.show(DANA, view.id).state is FulfillmentState.PACKING
    with request_scope(confirmed=True), pytest.raises(ServiceError) as confirmed:
        normal.work.next(DANA)
    assert confirmed.value.code == "no_next_order"
    assert normal.work.show(DANA, view.id).state is FulfillmentState.AWAITING_INVENTORY


# Undo after other steps.


def events(services: Services, fulfillment_id: int) -> list[PackingEvent]:
    with services.context.db.session() as session:
        return list(
            session.scalars(
                select(PackingEvent)
                .where(PackingEvent.fulfillment_id == fulfillment_id)
                .order_by(PackingEvent.id)
            )
        )


def confirmed(services: Services, view: FulfillmentView) -> dict[int, int]:
    shown = services.work.show(DANA, view.id)
    return {line.id: line.confirmed for line in shown.lines}


def test_undo_passes_over_a_note_already_unconfirmed(ready: Services) -> None:
    view = ready.work.next(DANA).fulfillment
    assert view is not None
    line, note = view.lines[0], view.notes[0]
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=line.id)
    act(ready, DANA, view.id, Action.CONFIRM_ORDER_NOTE, note_id=note.id)
    act(ready, DANA, view.id, Action.UNCONFIRM_ORDER_NOTE, note_id=note.id)
    undone = act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    # The note was already taken back by its own button: undo takes back the product.
    assert line.title in undone.speech
    assert confirmed(ready, view)[line.id] == 0
    log = events(ready, view.id)
    note_confirmed = next(event for event in log if event.kind == EventKind.NOTE_CONFIRMED)
    note_unconfirmed = next(event for event in log if event.kind == EventKind.NOTE_UNCONFIRMED)
    assert note_confirmed.reverted and note_unconfirmed.reverts_id == note_confirmed.id
    with pytest.raises(ServiceError) as nothing:
        act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    assert nothing.value.code == "nothing_to_undo"


def test_undo_passes_over_a_missing_report_already_taken_back(ready: Services) -> None:
    view = ready.work.next(DANA).fulfillment
    assert view is not None
    first, second = view.lines[0], view.lines[1]
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=first.id)
    act(ready, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=second.id)
    act(ready, DANA, view.id, Action.UNDO_MISSING_INVENTORY, line_id=second.id)
    undone = act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    assert first.title in undone.speech
    assert confirmed(ready, view)[first.id] == 0


def test_undo_passes_over_a_product_removed_in_konimbo(ready: Services) -> None:
    view = consolidation_order(ready)
    first, removed = view.lines[0], view.lines[1]
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=first.id)
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=removed.id)
    store = demo_store(ready)
    order = store.get_order(FIRST_ORDER)
    store.edit(
        FIRST_ORDER,
        items=[
            {"id": int(line.item_id or 0), "title": line.title, "code": line.sku, "quantity": 1}
            for line in order.lines
            if line.title != removed.title
        ],
    )
    ready.sync.run()
    # Undoing the removed product is impossible (it is out of the order); undo takes back
    # the one before it instead of refusing everything.
    with pytest.raises(ServiceError) as gone:
        act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION, line_id=removed.id)
    assert gone.value.code == "line_removed"
    undone = act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    assert first.title in undone.speech
    assert confirmed(ready, view)[first.id] == 0


def test_undo_after_stock_came_back_takes_back_the_last_real_step(ready: Services) -> None:
    view = alone(ready)
    first, second = view.lines[0], view.lines[1]
    act(ready, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=first.id)
    no_next(ready)
    ready.work.resolve_inventory(DANA, view.id)
    reopened = ready.work.open(DANA, view.id).fulfillment
    assert reopened is not None and reopened.lines[0].missing == 0
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=second.id)
    undone = act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    assert second.title in undone.speech
    # The missing report was settled by the stock: there is nothing more to take back.
    with pytest.raises(ServiceError) as nothing:
        act(ready, DANA, view.id, Action.UNDO_PRODUCT_CONFIRMATION)
    assert nothing.value.code == "nothing_to_undo"


# What "next" can still give.


def test_the_count_of_waiting_orders_is_what_next_can_give(ready: Services) -> None:
    started = ready.work.next(YOSSI).fulfillment
    assert started is not None
    act(ready, YOSSI, started.id, Action.CONFIRM_PRODUCT, line_id=started.lines[0].id)
    ready.work.release(YOSSI, started.id)
    assert ready.work.show(DANA, started.id).state is FulfillmentState.PAUSED
    # A paused order is resumed from the queue, never handed out by "next": it is not counted
    # as waiting for "next".
    left = ready.work.current(DANA).position.remaining_in_queue
    taken = []
    for _ in range(left):
        view = ready.work.next(DANA).fulfillment
        assert view is not None
        taken.append(view.id)
        pack_everything(ready, DANA, view)
        act(ready, DANA, view.id, Action.COMPLETE_ORDER)
    no_next(ready)
    assert started.id not in taken
    assert len(taken) == left
    assert ready.work.current(DANA).position.remaining_in_queue == 0
    # In a batch, "next" takes paused orders too, and the count says so.
    ready.work.choose(DANA, category=None, batch=[started.id])
    assert ready.work.current(DANA).position.remaining_in_queue == 1


def test_during_a_trial_only_its_packages_are_counted_as_waiting(live: LiveStores) -> None:
    normal = live()
    before = normal.work.current(DANA).position.remaining_in_queue
    assert before > 1
    order = next(item.order_ids[0] for item in normal.work.queue(DANA).items)
    chosen = frozenset({order})
    normal.context.trial = lambda: chosen
    assert normal.work.current(DANA).position.remaining_in_queue == 1


def test_a_package_waiting_for_the_customer_is_not_counted_as_waiting(ready: Services) -> None:
    before = ready.work.current(DANA).position.remaining_in_queue
    # The demo order without a house number: the office will call the customer first.
    with ready.context.db.session() as session:
        order = session.get(Order, "20003")
        assert order is not None and order.fulfillment_id is not None
        held = order.fulfillment_id
    ready.addresses.decide(DANA, held, "20003", "contact_customer")
    assert ready.work.current(DANA).position.remaining_in_queue == before - 1


# The office changes an order that waits half packed.


def lower_quantity(services: Services, order_id: str, title: str) -> None:
    store = demo_store(services)
    order = store.get_order(order_id)
    store.edit(
        order_id,
        items=[
            {
                "id": int(line.item_id or 0),
                "title": line.title,
                "code": line.sku,
                "quantity": 1 if line.title == title else line.quantity,
            }
            for line in order.lines
        ],
    )


def test_a_paused_order_changed_in_konimbo_warns_whoever_resumes_it(ready: Services) -> None:
    view = consolidation_order(ready)
    line = next(line for line in view.lines if line.required > 1)
    act(ready, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=line.id, everything=True)
    ready.work.release(DANA, view.id)
    # The customer asked for fewer: the box holds more than the order now needs.
    lower_quantity(ready, FIRST_ORDER, line.title)
    ready.sync.run()
    resumed = ready.work.open(YOSSI, view.id).fulfillment
    assert resumed is not None and resumed.upstream_warning == "store_order_changed"
    changed = next(entry for entry in resumed.lines if entry.id == line.id)
    assert (changed.required, changed.confirmed) == (1, 1)


def test_an_untouched_order_changed_in_konimbo_needs_no_warning(ready: Services) -> None:
    queued = next(item for item in ready.work.queue(DANA).items if item.order_ids == [FIRST_ORDER])
    view = ready.work.show(DANA, queued.id)
    lower_quantity(ready, FIRST_ORDER, next(line.title for line in view.lines if line.required > 1))
    ready.sync.run()
    assert ready.work.show(DANA, queued.id).upstream_warning is None
