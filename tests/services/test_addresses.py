"""The shipping address check on imported orders, a person's decision, and what it holds."""

from pathlib import Path

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.address_check import FINDINGS
from teva_delivery.domain.enums import (
    Action,
    AddressDecision,
    AddressLevel,
    FulfillmentState,
    JobState,
    PrintMode,
)
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.models import AuditEvent, Job, Order
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.confirmation import StoreWriteUnconfirmed, request_scope
from teva_delivery.services.container import Services
from teva_delivery.services.views import QueueItem

from ..live import LiveStores
from ..places import FixedPlaces, street_index
from ..support import ADMIN, DANA, YOSSI, act, build, make_settings, pack_everything, settle

# The demo order without a house number ("העצמאות, חיפה"), a good one and a pickup point one.
NO_NUMBER, GOOD, PICKUP_POINT = "20003", "20001", "20004"


@pytest.fixture
def ready(services: Services) -> Services:
    services.sync.run()
    return services


def store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def package_of(services: Services, order_id: str) -> int:
    with services.context.db.session() as session:
        order = session.get(Order, order_id)
        assert order is not None and order.fulfillment_id is not None
        return order.fulfillment_id


def order_row(services: Services, order_id: str) -> Order:
    with services.context.db.session() as session:
        order = session.get(Order, order_id)
        assert order is not None
        session.expunge(order)
        return order


def item_of(services: Services, order_id: str) -> QueueItem:
    queue = services.work.queue(ADMIN)
    return next(item for item in queue.items if order_id in item.order_ids)


def test_the_import_checks_every_home_delivery(ready: Services) -> None:
    flagged = order_row(ready, NO_NUMBER)
    assert flagged.address_level == AddressLevel.PROBLEM
    assert flagged.address_check is not None
    assert flagged.address_check["codes"] == ["house_number_missing"]
    assert flagged.address_check["city"] == "חיפה"
    assert order_row(ready, GOOD).address_level == AddressLevel.OK
    # A pickup point order has no home address to check.
    assert order_row(ready, PICKUP_POINT).address_level == AddressLevel.SKIPPED

    queue = ready.work.queue(ADMIN)
    assert queue.address_attention == 1
    item = item_of(ready, NO_NUMBER)
    [address] = item.addresses
    assert (address.order_id, address.text, address.level) == (
        NO_NUMBER,
        "העצמאות, חיפה",
        AddressLevel.PROBLEM,
    )
    assert [finding.code for finding in address.findings] == ["house_number_missing"]
    assert address.attention and address.decision is None
    # A good address is not shown in the queue, and its text stays out of the answer.
    assert item_of(ready, GOOD).addresses == []
    shown = ready.work.show(ADMIN, package_of(ready, GOOD)).addresses
    assert [(view.level, view.text) for view in shown] == [(AddressLevel.OK, None)]

    only = ready.work.queue(ADMIN, address_attention=True)
    assert [item.order_ids for item in only.items] == [[NO_NUMBER]]


def test_the_address_is_checked_again_when_it_changes(ready: Services) -> None:
    before = order_row(ready, NO_NUMBER).address_check
    ready.sync.run()
    assert order_row(ready, NO_NUMBER).address_check == before

    store(ready).edit(NO_NUMBER, address="העצמאות 5, חיפה")
    ready.sync.run()
    assert order_row(ready, NO_NUMBER).address_level == AddressLevel.OK
    assert ready.work.queue(ADMIN).address_attention == 0


def test_an_approval_holds_for_that_address_only(ready: Services) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    ready.addresses.decide(ADMIN, fulfillment, NO_NUMBER, "approved", "  הלקוח אישר בטלפון ")
    [view] = ready.work.show(ADMIN, fulfillment).addresses
    assert view.decision is AddressDecision.APPROVED
    assert (view.decided_by, view.note) == ("manager", "הלקוח אישר בטלפון")
    assert view.decided_at is not None and not view.attention
    assert ready.work.queue(ADMIN).address_attention == 0
    with ready.context.db.session() as session:
        audit = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "order.address_decided")
        ).one()
        # Who decided what, never the address or the note.
        assert audit.details == {"order": NO_NUMBER, "decision": "approved", "level": "problem"}

    # The customer's address changes: the approval was for the old one.
    store(ready).edit(NO_NUMBER, address="העצמאות, null")
    ready.sync.run()
    [view] = ready.work.show(ADMIN, fulfillment).addresses
    assert view.decision is None and view.approval_outdated and view.attention
    assert [finding.code for finding in view.findings] == [
        "address_placeholder",
        "house_number_missing",
    ]
    assert ready.work.queue(ADMIN).address_attention == 1


def test_a_package_waiting_for_the_customer_is_held(ready: Services) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer", "לברר מספר בית")
    [view] = ready.work.show(DANA, fulfillment).addresses
    assert view.decision is AddressDecision.CONTACT_CUSTOMER and view.attention
    assert ready.work.queue(DANA).address_attention == 1

    # Not opened for packing, and the next order skips it.
    with pytest.raises(ServiceError) as error:
        ready.work.open(DANA, fulfillment)
    assert error.value.code == "address_contact_customer"
    opened: list[int] = []
    for _ in range(6):
        current = ready.work.next(YOSSI).fulfillment
        if current is None:
            break
        opened.append(current.id)
        act(ready, YOSSI, current.id, Action.PAUSE_ORDER)
    assert opened and fulfillment not in opened

    # The customer answered: a changed address still waits until someone marks it.
    store(ready).edit(NO_NUMBER, address="העצמאות 5, חיפה")
    ready.sync.run()
    [view] = ready.work.show(DANA, fulfillment).addresses
    assert view.decision is AddressDecision.CONTACT_CUSTOMER and view.changed_since_decision
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "clear")
    [view] = ready.work.show(DANA, fulfillment).addresses
    assert view.decision is None and view.level is AddressLevel.OK and not view.attention
    assert ready.work.open(DANA, fulfillment).fulfillment is not None


def test_a_package_being_packed_is_not_completed_while_it_waits(ready: Services) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    view = ready.work.open(DANA, fulfillment).fulfillment
    assert view is not None
    pack_everything(ready, DANA, view)
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    with pytest.raises(ServiceError) as error:
        act(ready, DANA, fulfillment, Action.COMPLETE_ORDER)
    assert error.value.code == "address_contact_customer"
    # The packer keeps it and can pause it.
    assert act(ready, DANA, fulfillment, Action.PAUSE_ORDER).ok

    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "approved")
    ready.work.open(DANA, fulfillment)
    done = act(ready, DANA, fulfillment, Action.COMPLETE_ORDER)
    assert done.ok and done.fulfillment is not None
    assert done.fulfillment.state is FulfillmentState.PACKED


def test_no_label_is_printed_while_the_package_waits(ready: Services, clock: ManualClock) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    view = ready.work.open(DANA, fulfillment).fulfillment
    assert view is not None
    pack_everything(ready, DANA, view)
    act(ready, DANA, fulfillment, Action.COMPLETE_ORDER)
    settle(ready, clock)
    packed = ready.work.show(DANA, fulfillment)
    assert packed.shipment is not None and packed.shipment.external_id

    ready.addresses.decide(ADMIN, fulfillment, NO_NUMBER, "contact_customer")
    with pytest.raises(ServiceError) as error:
        act(ready, DANA, fulfillment, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    assert error.value.code == "address_contact_customer"
    ready.addresses.decide(ADMIN, fulfillment, NO_NUMBER, "approved")
    assert act(
        ready, DANA, fulfillment, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL
    ).ok


def test_a_decision_names_an_order_of_an_open_package(ready: Services, clock: ManualClock) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    with pytest.raises(ServiceError) as error:
        ready.addresses.decide(ADMIN, fulfillment, GOOD, "approved")
    assert error.value.code == "address_order_not_found"

    good = package_of(ready, GOOD)
    view = ready.work.open(DANA, good).fulfillment
    assert view is not None
    pack_everything(ready, DANA, view)
    act(ready, DANA, good, Action.COMPLETE_ORDER)
    settle(ready, clock)
    act(ready, DANA, good, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(ready, clock)
    assert ready.work.show(DANA, good).state is FulfillmentState.COMPLETED
    with pytest.raises(ServiceError) as error:
        ready.addresses.decide(ADMIN, good, GOOD, "contact_customer")
    assert error.value.code == "invalid_state"


def test_a_new_edition_of_the_lists_checks_open_orders_again(ready: Services) -> None:
    addresses = ready.addresses
    # The import checked everything already.
    assert addresses.recheck() == 0

    # The streets are read: "הרצל" is a Tel Aviv street, and the check now says so.
    places = FixedPlaces(street_index("edition-1"))
    ready.context.places = places
    # Every open order is checked again; none of the demo addresses looks different.
    assert addresses.refresh_lists() == 0
    assert places.refreshed == 1
    good = order_row(ready, GOOD).address_check
    assert good is not None and good["street_checked"] and good["lists"] == "edition-1"
    assert addresses.recheck() == 0

    # A street the new edition dropped is a notice now.
    ready.context.places = FixedPlaces(street_index("edition-2"))
    store(ready).edit(GOOD, address="רחוב שלא קיים 12, תל אביב")
    ready.sync.run()
    assert order_row(ready, GOOD).address_level == AddressLevel.NOTICE
    assert [view.order_id for view in item_of(ready, GOOD).addresses] == [GOOD]
    assert addresses.recheck(force=True) == 0


# Handing the order to customer service, as the office does (training video, stage 1).

CUSTOMER_SERVICE = "בטיפול - שירות לקוחות"


def customer_service_jobs(services: Services, order_id: str) -> list[Job]:
    with services.context.db.session() as session:
        return list(
            session.scalars(
                select(Job)
                .where(
                    Job.order_id == order_id,
                    Job.payload["purpose"].as_string() == "customer_service",
                )
                .order_by(Job.id)
            )
        )


def test_contact_customer_hands_the_order_to_customer_service(
    ready: Services, clock: ManualClock
) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    stage = store(ready).get_order(NO_NUMBER).status_title
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer", "לברר מספר בית")
    [view] = ready.work.show(DANA, fulfillment).addresses
    assert view.handed_to == CUSTOMER_SERVICE and view.returned_from is None
    [job] = customer_service_jobs(ready, NO_NUMBER)
    assert job.payload["title"] == CUSTOMER_SERVICE
    comment = job.payload["comment"]
    # What the office writes by hand: why the order is there, and what is wrong.
    assert "צריך ליצור קשר עם הלקוח לגבי כתובת המשלוח" in comment
    assert "הערת המחסן: לברר מספר בית" in comment
    assert FINDINGS["house_number_missing"][1] in comment
    # Deciding again writes nothing more.
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer", "עדיין")
    assert len(customer_service_jobs(ready, NO_NUMBER)) == 1

    settle(ready, clock)
    assert store(ready).get_order(NO_NUMBER).status_title == CUSTOMER_SERVICE
    ready.sync.run()
    assert ready.work.show(DANA, fulfillment).state is FulfillmentState.CANCELLED

    # Customer service fixed the address with the customer and moved the order back.
    store(ready).edit(NO_NUMBER, address="העצמאות 5, חיפה", status_option_title=stage)
    ready.sync.run()
    back = ready.work.show(DANA, fulfillment)
    assert back.state is FulfillmentState.READY
    [view] = back.addresses
    assert view.decision is None and view.level is AddressLevel.OK and not view.attention
    assert (view.handed_to, view.returned_from) == (None, CUSTOMER_SERVICE)
    assert ready.work.open(DANA, fulfillment).fulfillment is not None
    with ready.context.db.session() as session:
        audit_row = session.scalars(
            select(AuditEvent).where(AuditEvent.action == "order.address_returned")
        ).one()
        assert audit_row.details == {"order": NO_NUMBER}


def test_an_order_back_with_the_same_problem_is_flagged_again(
    ready: Services, clock: ManualClock
) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    stage = store(ready).get_order(NO_NUMBER).status_title
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    settle(ready, clock)
    ready.sync.run()
    store(ready).edit(NO_NUMBER, status_option_title=stage)
    ready.sync.run()
    [view] = ready.work.show(DANA, fulfillment).addresses
    # The mark is off (customer service is done with it), but the problem shows again.
    assert view.decision is None and view.level is AddressLevel.PROBLEM and view.attention


def test_taking_the_mark_off_before_it_was_sent_cancels_the_handover(
    ready: Services, clock: ManualClock
) -> None:
    fulfillment = package_of(ready, NO_NUMBER)
    stage = store(ready).get_order(NO_NUMBER).status_title
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    ready.addresses.decide(DANA, fulfillment, NO_NUMBER, "approved", "הלקוח אישר")
    [job] = customer_service_jobs(ready, NO_NUMBER)
    assert job.state == JobState.CANCELLED
    settle(ready, clock)
    assert store(ready).get_order(NO_NUMBER).status_title == stage
    [view] = ready.work.show(DANA, fulfillment).addresses
    assert view.handed_to is None and view.decision is AddressDecision.APPROVED


def test_without_a_customer_service_status_the_mark_only_holds(
    tmp_path: Path, clock: ManualClock
) -> None:
    services = build(make_settings(tmp_path, konimbo_status_customer_service=""), clock)
    try:
        services.sync.run()
        fulfillment = package_of(services, NO_NUMBER)
        services.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
        assert customer_service_jobs(services, NO_NUMBER) == []
        [view] = services.work.show(DANA, fulfillment).addresses
        assert view.decision is AddressDecision.CONTACT_CUSTOMER and view.handed_to is None
    finally:
        services.context.db.dispose()


def test_a_pickup_point_order_without_a_point_is_shown(ready: Services) -> None:
    store(ready).edit(PICKUP_POINT, address="הרצל 12, תל אביב")
    ready.sync.run()
    row = order_row(ready, PICKUP_POINT)
    assert row.address_level == AddressLevel.NOTICE
    assert row.address_check is not None
    assert row.address_check["codes"] == ["pickup_point_missing"]


def test_in_normal_mode_the_handover_is_confirmed_first(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    konimbo = store(normal)
    fulfillment = package_of(normal, NO_NUMBER)
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as asked:
        normal.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    [effect] = asked.value.effects
    assert effect.order_id == NO_NUMBER and CUSTOMER_SERVICE in effect.text
    # Nothing was kept: the mark waits for the person's yes.
    [view] = normal.work.show(DANA, fulfillment).addresses
    assert view.decision is None
    with request_scope(confirmed=True):
        normal.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    settle(normal, clock)
    assert konimbo.get_order(NO_NUMBER).status_title == CUSTOMER_SERVICE


def test_a_trial_hands_over_only_its_own_orders(live: LiveStores) -> None:
    normal = live()
    normal.context.trial = lambda: frozenset({GOOD})
    fulfillment = package_of(normal, NO_NUMBER)
    # Another order: the mark holds it here, and the office hands it over itself.
    normal.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    assert customer_service_jobs(normal, NO_NUMBER) == []
    [view] = normal.work.show(DANA, fulfillment).addresses
    assert view.decision is AddressDecision.CONTACT_CUSTOMER and view.handed_to is None


def test_safe_mode_keeps_the_handover_as_a_test(live: LiveStores, clock: ManualClock) -> None:
    safe = live("safe")
    fulfillment = package_of(safe, NO_NUMBER)
    safe.addresses.decide(DANA, fulfillment, NO_NUMBER, "contact_customer")
    [job] = customer_service_jobs(safe, NO_NUMBER)
    assert job.dry_run
    settle(safe, clock)
    safe.sync.run()
    # Konimbo never heard of it, so the mark stays until a person takes it off.
    [view] = safe.work.show(DANA, fulfillment).addresses
    assert view.decision is AddressDecision.CONTACT_CUSTOMER
