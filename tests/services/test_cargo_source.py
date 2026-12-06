"""The ``cargo`` shipment source: this service creates the shipment through Cargo's API."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState, PrintMode
from teva_delivery.domain.errors import ProviderError, ServiceError
from teva_delivery.domain.ports import ShipmentRequest, StoreOrder
from teva_delivery.persistence.models import Fulfillment, Order
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.container import Services
from teva_delivery.services.views import FulfillmentView

from ..fakes import FlakyCarrier
from ..live import LiveStores
from ..support import ADMIN, DANA, act, build, make_settings, pack_everything, settle, steps


@pytest.fixture
def cargo(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    settings = make_settings(
        tmp_path,
        cargo_customer_code_express=1234,
        cargo_from_street="התעשייה",
        cargo_from_street_number="1",
        cargo_from_city="כרכור",
        cargo_from_phone="046000000",
    )
    services = build(settings, clock)
    services.context.providers.carrier = FlakyCarrier()
    services.overview.update_settings(ADMIN, {"shipment_source": "cargo"})
    services.sync.run()
    yield services
    services.context.db.dispose()


def store(services: Services) -> DemoStore:
    found = services.context.providers.store
    assert isinstance(found, DemoStore)
    return found


def carrier(services: Services) -> FlakyCarrier:
    found = services.context.providers.carrier
    assert isinstance(found, FlakyCarrier)
    return found


def packed(services: Services, category: str | None = None) -> FulfillmentView:
    if category:
        services.work.choose(DANA, category=category, batch=None)  # type: ignore[arg-type]
    view = services.work.next(DANA).fulfillment
    assert view is not None
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    return view


def test_the_service_creates_the_shipment_once(cargo: Services, clock: ManualClock) -> None:
    view = packed(cargo, "urgent")
    settle(cargo, clock)
    shipped = cargo.work.show(DANA, view.id)
    assert shipped.shipment is not None and shipped.shipment.state == "created"
    act(cargo, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(cargo, clock)
    assert cargo.work.show(DANA, view.id).state is FulfillmentState.COMPLETED
    assert carrier(cargo).created == 1
    with pytest.raises(ServiceError):
        cargo.shipments.create(DANA, view.id)


def test_a_lost_answer_is_never_sent_again_by_itself(cargo: Services, clock: ManualClock) -> None:
    carrier(cargo).fail_with = ProviderError("cargo_unavailable", retryable=True, sent=True)
    view = packed(cargo, "urgent")
    settle(cargo, clock)
    uncertain = cargo.work.show(DANA, view.id)
    assert uncertain.shipment is not None and uncertain.shipment.state == "uncertain"
    assert steps(uncertain)["shipment"] == "uncertain"
    assert carrier(cargo).created == 0
    with pytest.raises(ServiceError) as error:
        cargo.shipments.create(DANA, view.id)
    assert error.value.code == "shipment_uncertain"

    # A person checked Cargo's site: it was not created. Now it may be sent again.
    cargo.shipments.resolve_not_created(ADMIN, view.id)
    settle(cargo, clock)
    assert carrier(cargo).created == 1
    assert cargo.work.show(DANA, view.id).shipment.state == "created"  # type: ignore[union-attr]


def test_a_refused_shipment_can_be_sent_again(cargo: Services, clock: ManualClock) -> None:
    carrier(cargo).fail_with = ProviderError("cargo_rejected", sent=False)
    view = packed(cargo, "urgent")
    settle(cargo, clock)
    failed = cargo.work.show(DANA, view.id)
    assert failed.shipment is not None and failed.shipment.error_code == "cargo_rejected"
    cargo.shipments.create(DANA, view.id)
    settle(cargo, clock)
    assert cargo.work.show(DANA, view.id).shipment.state == "created"  # type: ignore[union-attr]


def test_a_pickup_point_order_is_sent_by_the_office(cargo: Services, clock: ManualClock) -> None:
    # Konimbo does not say which point the customer chose, so Cargo is not asked: the office
    # sends the order from Konimbo, and its number is read back from the order.
    view = packed(cargo, "pickup_points")
    settle(cargo, clock)
    waiting = cargo.work.show(DANA, view.id)
    assert waiting.shipment is None
    assert steps(waiting)["shipment"] == "running"
    with pytest.raises(ServiceError) as error:
        cargo.shipments.create(DANA, view.id)
    assert error.value.code == "pickup_point_unknown"

    number = store(cargo).transmit(view.orders[0].id)
    settle(cargo, clock, rounds=12, step=300)
    shipped = cargo.work.show(DANA, view.id)
    assert shipped.shipment is not None and shipped.shipment.external_id == number
    assert carrier(cargo).created == 0


def test_a_pickup_point_number_can_be_typed_in(cargo: Services, clock: ManualClock) -> None:
    view = packed(cargo, "pickup_points")
    assert steps(cargo.work.show(DANA, view.id))["shipment"] in ("pending", "running")
    cargo.shipments.link(DANA, view.id, "52999999")
    assert cargo.work.show(DANA, view.id).shipment.external_id == "52999999"  # type: ignore[union-attr]


def test_an_order_sent_from_konimbo_is_linked_not_sent_again(
    cargo: Services, clock: ManualClock
) -> None:
    # Out of habit, someone pressed שידור in Konimbo before the service ordered the shipment.
    view = packed(cargo, "urgent")
    number = store(cargo).transmit(view.orders[0].id)
    settle(cargo, clock)
    shipped = cargo.work.show(DANA, view.id)
    assert shipped.shipment is not None
    assert (shipped.shipment.external_id, shipped.shipment.state) == (number, "linked")
    assert carrier(cargo).created == 0


def test_a_number_cargo_does_not_confirm_does_not_stop_the_shipment(
    cargo: Services, clock: ManualClock
) -> None:
    view = packed(cargo, "urgent")
    # The demo Cargo answers that numbers ending in 0000 were cancelled.
    store(cargo).transmit(view.orders[0].id, 52990000)
    settle(cargo, clock)
    shipped = cargo.work.show(DANA, view.id)
    assert shipped.shipment is not None and shipped.shipment.state == "created"
    assert carrier(cargo).created == 1


def test_konimbo_is_read_again_when_it_did_not_answer(
    cargo: Services, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    konimbo = store(cargo)
    read = konimbo.get_order
    calls: list[str] = []

    def unavailable_once(order_id: str) -> StoreOrder:
        calls.append(order_id)
        if len(calls) == 1:
            raise ProviderError("konimbo_unavailable", retryable=True, sent=False)
        return read(order_id)

    monkeypatch.setattr(konimbo, "get_order", unavailable_once)
    view = packed(cargo, "urgent")
    settle(cargo, clock, rounds=4, step=60)
    shipped = cargo.work.show(DANA, view.id)
    assert shipped.shipment is not None and shipped.shipment.state == "created"
    assert len(calls) >= 2 and carrier(cargo).created == 1


def test_self_pickup_needs_no_shipment(cargo: Services, clock: ManualClock) -> None:
    cargo.work.choose(DANA, category=None, batch=None)
    queue = cargo.work.queue(DANA)
    pickup = next(item for item in queue.items if "20005" in item.order_ids)
    opened = cargo.work.open(DANA, pickup.id).fulfillment
    assert opened is not None
    pack_everything(cargo, DANA, opened)
    act(cargo, DANA, opened.id, Action.COMPLETE_ORDER)
    settle(cargo, clock)
    assert cargo.work.show(DANA, opened.id).state is FulfillmentState.COMPLETED
    with pytest.raises(ServiceError) as error:
        cargo.shipments.create(DANA, opened.id)
    assert error.value.code in ("shipment_not_required", "invalid_state")


def test_batch_creation_and_status_sync(cargo: Services, clock: ManualClock) -> None:
    queue = cargo.work.queue(DANA)
    ids = [item.id for item in queue.items]
    result = cargo.shipments.create_batch(DANA, ids)
    assert result["queued"] and result["skipped"]
    settle(cargo, clock)
    assert cargo.shipments.sync_statuses() == 0
    clock.advance(21 * 60)
    assert cargo.shipments.sync_statuses() >= 1


def test_a_cancelled_shipment_cannot_be_linked(cargo: Services) -> None:
    view = cargo.work.next(DANA).fulfillment
    assert view is not None
    with pytest.raises(ServiceError) as error:
        cargo.shipments.link(DANA, view.id, "52990000")
    assert error.value.code == "shipment_cancelled"


def test_konimbo_source_refuses_service_made_shipments(services: Services) -> None:
    services.sync.run()
    view = services.work.next(DANA).fulfillment
    assert view is not None
    with pytest.raises(ServiceError) as error:
        services.shipments.create(DANA, view.id)
    assert error.value.code == "shipments_by_konimbo"


# What the website sends, as the office writes it before שידור (training video, stage 1).


def request_for(services: Services, order_id: str) -> ShipmentRequest:
    with services.context.db.session() as session:
        order = session.get(Order, order_id)
        assert order is not None and order.fulfillment_id is not None
        fulfillment = session.get(Fulfillment, order.fulfillment_id)
        assert fulfillment is not None
        return services.shipments.build_request(session, fulfillment)


def test_cargo_gets_the_street_number_and_city_alone(cargo: Services) -> None:
    store(cargo).edit("20001", address='הרצל 12 כניסה ב, ת"ד 45, תל אביב 6100000, ישראל')
    cargo.sync.run()
    request = request_for(cargo, "20001")
    # The box, the zip code and the country are left out; the city is its official name.
    assert (request.recipient.street, request.recipient.city) == ("הרצל 12", "תל אביב - יפו")
    # The entrance and the customer's note for the courier go in the notes.
    assert request.notes.startswith("כניסה ב | ")
    assert "להשאיר ליד הדלת" in request.notes and "הזמנה 20001" in request.notes


def test_an_address_the_check_cannot_read_whole_is_sent_as_written(cargo: Services) -> None:
    # No house number: the check flags it, and Cargo gets what Konimbo has.
    request = request_for(cargo, "20003")
    assert (request.recipient.street, request.recipient.city) == ("העצמאות", "חיפה")


# Who sends each order to Cargo: the office in Konimbo, or the website.

READY_TO_SEND: dict[str, Any] = {
    "cargo_token": "cargo-token",
    "cargo_writes": True,
    "cargo_customer_code_express": 1234,
    "cargo_from_street": "התעשייה",
    "cargo_from_street_number": "1",
    "cargo_from_city": "כרכור",
    "cargo_from_phone": "046000000",
}


def test_the_website_cannot_send_until_the_server_has_a_customer_code(live: LiveStores) -> None:
    normal = live()
    sending = normal.overview.settings().cargo_send
    assert not sending.ready
    assert sending.missing == [
        "TEVA_CARGO_TOKEN",
        "TEVA_CARGO_WRITES",
        "TEVA_CARGO_CUSTOMER_CODE_EXPRESS",
        "TEVA_CARGO_FROM_*",
    ]
    with pytest.raises(ServiceError) as refused:
        normal.overview.update_settings(ADMIN, {"shipment_source": "cargo"})
    assert refused.value.code == "cargo_send_not_ready"
    assert normal.context.config().shipment_source == "konimbo"
    # Other settings still save, and Konimbo can always be chosen.
    normal.overview.update_settings(ADMIN, {"shipment_source": "konimbo", "auto_print": True})
    assert normal.context.config().auto_print


def test_with_everything_set_an_admin_switches_between_the_two(live: LiveStores) -> None:
    normal = live(**READY_TO_SEND)
    assert normal.overview.settings().cargo_send.ready
    normal.overview.update_settings(ADMIN, {"shipment_source": "cargo"})
    assert normal.context.config().shipment_source == "cargo"
    normal.overview.update_settings(ADMIN, {"shipment_source": "konimbo"})
    assert normal.context.config().shipment_source == "konimbo"


def test_the_demo_can_always_send_to_its_own_cargo(services: Services) -> None:
    assert services.overview.settings().cargo_send.ready
