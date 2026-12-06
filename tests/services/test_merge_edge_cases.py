"""Edge cases of duplicate groups: orders already packed together, mixed shipping methods,
and packages that cannot be merged."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import (
    Action,
    Category,
    DuplicateKind,
    FulfillmentState,
    ReviewDecision,
    ReviewStatus,
    ShippingProfile,
)
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.models import DuplicateReview
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.container import Services

from ..support import DANA, YOSSI, act, build, make_settings, pack_everything, settle, steps

# In the demo store: a self-pickup order, two home deliveries of one customer placed half an
# hour apart (a group the import makes) and another home delivery.
SELF_PICKUP_ORDER = "20005"
TWINS = ("20006", "20007")
HOME_ORDER = "20003"


def group(services: Services, orders: list[str], kind: str, suspects: list[str]) -> int:
    """A group as the import would make it, for orders the demo does not group by itself."""
    with services.context.db.session(write=True) as session:
        review = DuplicateReview(
            signature=",".join(sorted(orders)),
            kind=kind,
            status=ReviewStatus.PENDING,
            blocking=True,
            order_ids=orders,
            suspects=suspects,
            reasons=[],
            created_at=services.context.now(),
        )
        session.add(review)
        session.flush()
        return review.id


def package_of(services: Services, order_id: str) -> tuple[int, FulfillmentState]:
    item = next(
        order
        for review in services.duplicates.reviews(pending_only=False)
        for order in review.orders
        if order.id == order_id
    )
    assert item.fulfillment_id is not None and item.state is not None
    return item.fulfillment_id, item.state


def test_one_order_of_a_package_cannot_be_marked_a_duplicate_alone(services: Services) -> None:
    services.sync.run()
    twins = services.duplicates.reviews()[0]
    assert sorted(order.id for order in twins.orders) == list(TWINS)
    services.duplicates.decide(DANA, twins.id, ReviewDecision.CONSOLIDATE)
    # A third order of the same customer arrives: the import groups all three.
    review = group(services, [*TWINS, HOME_ORDER], DuplicateKind.ACCIDENTAL_DUPLICATE, [HOME_ORDER])
    with pytest.raises(ServiceError) as refused:
        services.duplicates.decide(
            DANA, review, ReviewDecision.MARK_DUPLICATE, duplicates=[TWINS[1]]
        )
    assert refused.value.code == "duplicate_shares_package"
    # Nothing was cancelled: the package still holds both orders, the group still waits.
    package, state = package_of(services, TWINS[0])
    assert state is not FulfillmentState.CANCELLED
    assert [order.id for order in services.work.show(DANA, package).orders] == list(TWINS)
    assert review in {pending.id for pending in services.duplicates.reviews()}
    # Marking the whole package is a person's clear choice, and the third order goes on.
    decided = services.duplicates.decide(
        DANA, review, ReviewDecision.MARK_DUPLICATE, duplicates=list(TWINS)
    )
    states = {order.id: order.state for order in decided.orders}
    assert states[TWINS[0]] is states[TWINS[1]] is FulfillmentState.CANCELLED
    assert states[HOME_ORDER] is FulfillmentState.READY


def test_a_self_pickup_order_merged_with_a_delivery_leaves_by_courier(
    services: Services, clock: ManualClock
) -> None:
    services.sync.run()
    # The self-pickup order is the older one: it used to lead the box, which then left with
    # no courier, and the order Konimbo would send to Cargo was the self-pickup one.
    review = group(
        services,
        [SELF_PICKUP_ORDER, TWINS[0]],
        DuplicateKind.CONSOLIDATION_CANDIDATE,
        [],
    )
    decided = services.duplicates.decide(DANA, review, ReviewDecision.CONSOLIDATE)
    packages = {order.fulfillment_id for order in decided.orders}
    assert len(packages) == 1 and None not in packages
    merged = services.work.show(DANA, packages.pop() or 0)
    assert {order.id for order in merged.orders} == {SELF_PICKUP_ORDER, TWINS[0]}
    assert merged.category is Category.REGULAR
    assert merged.shipping_profile is ShippingProfile.EXPRESS
    # Packed, the delivery is sent to Cargo and the box gets its shipment and label.
    view = services.work.open(DANA, merged.id).fulfillment
    assert view is not None
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    settle(services, clock)
    packed = services.work.show(DANA, view.id)
    assert steps(packed)["shipment"] == "done" and packed.shipment is not None
    transmit = services.context.config().transmit_status
    sent = [
        order_id
        for order_id in (SELF_PICKUP_ORDER, TWINS[0])
        if any(
            status.title == transmit for status in demo_store(services).get_order(order_id).statuses
        )
    ]
    assert sent == [TWINS[0]]


def test_a_package_another_packer_holds_is_not_merged(services: Services) -> None:
    services.sync.run()
    held = services.work.open(YOSSI, package_of_queue(services, HOME_ORDER)).fulfillment
    assert held is not None
    review = group(services, [HOME_ORDER, TWINS[0]], DuplicateKind.CONSOLIDATION_CANDIDATE, [])
    with pytest.raises(ServiceError) as blocked:
        services.duplicates.decide(DANA, review, ReviewDecision.CONSOLIDATE)
    assert blocked.value.code == "consolidation_blocked"
    # Nothing moved: both packages are as they were and the group still waits.
    assert [order.id for order in services.work.show(DANA, held.id).orders] == [HOME_ORDER]
    assert services.work.show(DANA, held.id).state is FulfillmentState.PACKING
    assert review in {pending.id for pending in services.duplicates.reviews()}


def test_an_order_whose_payment_failed_is_not_merged(tmp_path: Path, clock: ManualClock) -> None:
    services = build(make_settings(tmp_path, konimbo_failed_payment_statuses="נכשל"), clock)
    try:
        services.sync.run()
        demo_store(services).edit(HOME_ORDER, payment_status="נכשל")
        services.sync.run()
        assert services.work.show(DANA, package_of_queue(services, HOME_ORDER)).review_reason
        review = group(services, [HOME_ORDER, TWINS[0]], DuplicateKind.CONSOLIDATION_CANDIDATE, [])
        # A payment question is not settled by putting the orders in one box.
        with pytest.raises(ServiceError) as blocked:
            services.duplicates.decide(DANA, review, ReviewDecision.CONSOLIDATE)
        assert blocked.value.code == "consolidation_blocked"
    finally:
        services.context.db.dispose()


def demo_store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def package_of_queue(services: Services, order_id: str) -> int:
    return next(item.id for item in services.work.queue(DANA).items if order_id in item.order_ids)


# The office's rule (training video, stage 1): another open order of the same customer goes
# in the same box, so it waits for a person before either is packed.


def reviews_of(services: Services, signature: str) -> list[DuplicateReview]:
    with services.context.db.session() as session:
        found = list(
            session.scalars(select(DuplicateReview).where(DuplicateReview.signature == signature))
        )
        for review in found:
            session.expunge(review)
        return found


def queued(services: Services) -> set[str]:
    return {order for item in services.work.queue(DANA).items for order in item.order_ids}


def test_a_customers_open_orders_weeks_apart_wait_for_consolidation(
    services: Services, clock: ManualClock
) -> None:
    store = demo_store(services)
    # The customer of 20002 ordered again (written another way), weeks before, to another
    # address; that order still waits for stock.
    store.edit(
        HOME_ORDER,
        phone="0527654321",
        email="other@example.com",
        created_at=(clock() - timedelta(days=40)).isoformat(timespec="seconds"),
        status_option_title="ממתין למלאי",
    )
    services.sync.run()
    [review] = reviews_of(services, f"20002,{HOME_ORDER}")
    assert review.kind == DuplicateKind.CONSOLIDATION_CANDIDATE and review.blocking
    assert "ללקוח יש עוד הזמנה פתוחה" in review.reasons
    # The new order waits for the decision; the old one still waits for its stock.
    assert "20002" not in queued(services)
    waiting = next(item for item in services.work.queue(DANA).items if HOME_ORDER in item.order_ids)
    assert waiting.category is Category.AWAITING_INVENTORY


def test_a_pending_group_of_a_customers_orders_is_held_now(
    services: Services, clock: ManualClock
) -> None:
    store = demo_store(services)
    store.edit(
        HOME_ORDER,
        phone="052-7654321",
        email=None,
        created_at=(clock() - timedelta(days=9)).isoformat(timespec="seconds"),
    )
    # Made by an earlier version, which let such orders be packed apart.
    signature = f"20002,{HOME_ORDER}"
    with services.context.db.session(write=True) as session:
        session.add(
            DuplicateReview(
                signature=signature,
                kind=DuplicateKind.INTENTIONAL_MULTIPLE,
                status=ReviewStatus.PENDING,
                blocking=False,
                order_ids=["20002", HOME_ORDER],
                suspects=[],
                reasons=["הזמנות שונות בימים שונים"],
                created_at=clock(),
            )
        )
    services.sync.run()
    [review] = reviews_of(services, signature)
    assert review.kind == DuplicateKind.CONSOLIDATION_CANDIDATE and review.blocking
    assert not {"20002", HOME_ORDER} & queued(services)
