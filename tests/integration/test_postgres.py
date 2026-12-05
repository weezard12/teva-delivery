"""The same flows on PostgreSQL, where row locks keep two packers off one order.

Run with a throwaway database: ``TEVA_TEST_POSTGRES_URL=postgresql+psycopg://user@host/db
pytest -m postgres``. The test drops and recreates the ``public`` schema.
"""

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import make_url, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import PACKING_STATUS
from teva_delivery.domain.enums import Action, FulfillmentState, JobKind, JobState, PrintMode
from teva_delivery.domain.errors import ServiceError
from teva_delivery.domain.identity import Principal
from teva_delivery.domain.ports import StoreOrder
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Fulfillment, Job, Order, RuntimeSetting
from teva_delivery.providers.demo import DemoStore
from teva_delivery.providers.factory import build_providers
from teva_delivery.services import history
from teva_delivery.services.completion import marker_for
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.packing import ActionInput
from teva_delivery.services.records import enqueue
from teva_delivery.services.shared_settings import BEFORE_KEY, bring_together, replaced
from teva_delivery.services.sync import Sync
from teva_delivery.services.views import ActionResult
from teva_delivery.services.warehouse_config import SETTINGS_KEY

from ..support import ADMIN, DANA, act, make_settings, pack_everything, settle

URL = os.environ.get("TEVA_TEST_POSTGRES_URL", "")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="TEVA_TEST_POSTGRES_URL is not set"),
]


@pytest.fixture
def empty(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    """A new database, nothing imported yet."""
    db = Database(make_url(URL))
    with db.engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    db.migrate()
    db.migrate()  # A second start finds nothing to do.
    settings = make_settings(tmp_path)
    context = Context(settings=settings, db=db, providers=Providers(), clock=clock)
    context.providers = build_providers(settings, clock, context.config)
    yield build_services(context)
    db.dispose()


@pytest.fixture
def postgres(empty: Services) -> Services:
    empty.sync.run()
    return empty


def test_the_queue_reads_the_last_konimbo_counts_from_postgres(empty: Services) -> None:
    empty.context.store = "safe"
    assert empty.work.queue(DANA).konimbo is None
    run = empty.sync.run()
    counts = empty.work.queue(DANA).konimbo
    assert counts is not None and counts.total > 0 and counts.counted_at == run.started_at


def test_an_order_from_the_queue_to_pickup(postgres: Services, clock: ManualClock) -> None:
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    pack_everything(postgres, DANA, view)
    act(postgres, DANA, view.id, Action.COMPLETE_ORDER)
    settle(postgres, clock)
    act(postgres, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(postgres, clock)
    assert postgres.work.show(DANA, view.id).state is FulfillmentState.COMPLETED


def test_packers_asking_at_the_same_moment_get_different_orders(postgres: Services) -> None:
    packers = [Principal(f"packer-{index}") for index in range(6)]
    taken: dict[str, int | None] = {}
    start = threading.Barrier(len(packers))

    def take(packer: Principal) -> None:
        start.wait()
        view = postgres.work.next(packer).fulfillment
        taken[packer.id] = view.id if view else None

    threads = [threading.Thread(target=take, args=(packer,)) for packer in packers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    ids = [value for value in taken.values() if value is not None]
    assert len(ids) == len(set(ids)) == len(packers)


def test_real_orders_that_repeat_themselves_are_imported(empty: Services) -> None:
    """As a real order was: the same office comment on two statuses, the same upgrade twice,
    and texts longer than their columns, which PostgreSQL (unlike SQLite) refuses."""
    store = empty.context.providers.store
    assert isinstance(store, DemoStore)
    order = store.get_order("20001")
    comment = "<p>נא להוסיף סבון פנים נוסף&nbsp;</p>"
    statuses = [
        {"status_option_title": title, "username": "משרד", "comment": comment}
        for title in ("הערה", order.status_title, "הערה")
    ]
    upgrade = {"item_id": 1, "topic_title": "אריזה " * 50, "title": "מתנה " * 100}
    item = {"id": None, "code": "X" * 300, "title": "מוצר", "quantity": 1}
    store.edit(
        "20001",
        statuses=statuses,
        upgrades=[upgrade, upgrade],
        items=[item, item],
        phone=", ".join(["050-1234567"] * 6),
    )
    run = empty.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("succeeded", None, 0)


def test_an_order_that_fails_in_the_database_leaves_the_others_imported(
    empty: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    upsert = Sync._upsert

    def failing(self: Sync, session: Session, order: StoreOrder, config: Any) -> str:
        if order.id == "20001":
            # A statement PostgreSQL refuses aborts the transaction, up to the savepoint.
            session.execute(text("SELECT 1 / 0"))
        return upsert(self, session, order, config)

    monkeypatch.setattr(Sync, "_upsert", failing)
    run = empty.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("partial", "orders_not_imported", 1)
    assert run.counts["created"] > 0


def test_the_stock_screen_on_postgresql(postgres: Services, clock: ManualClock) -> None:
    first = postgres.stock.read()
    assert first is not None and first.outcome == "succeeded"
    clock.advance(600)
    again = postgres.stock.read()  # a second whole reading marks nothing as gone
    assert again is not None and again.outcome == "succeeded"
    view = postgres.stock.view()
    assert len(view.products) == 12 and all(entry.in_catalog for entry in view.products)
    assert (view.products_sold_out, view.awaiting_orders) == (2, 0)
    gift = next(entry for entry in view.products if entry.item_id == "1011")
    assert [variant.code for variant in gift.variants] == ["GIFT-S", "GIFT-L"]


def test_a_request_sent_twice_at_the_same_moment_is_applied_once(postgres: Services) -> None:
    """A double tap, or a resend while the first is still on its way: the second waits for the
    order, then answers as the first did. On PostgreSQL both pass the first look for the key."""
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    line = next(line for line in view.lines if line.remaining)
    request = ActionInput(
        action=Action.CONFIRM_PRODUCT, line_id=line.id, quantity=1, idempotency_key="k" * 32
    )
    answers: list[object] = []

    def send() -> None:
        try:
            answers.append(postgres.packing.execute(DANA, view.id, request))
        except (ServiceError, SQLAlchemyError) as error:
            answers.append(error)

    threads = [threading.Thread(target=send) for _ in range(2)]
    # Both requests find no record of the key, then wait for the order, which is held here.
    with postgres.context.db.session(write=True) as session:
        session.get(Fulfillment, view.id, with_for_update=True)
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        # PostgreSQL keeps the first activity snapshot for the life of a transaction.
        with postgres.context.db.engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as watcher:
            while watcher.execute(waiting).scalar() != 2:
                assert time.monotonic() < deadline, "the two requests never queued for the order"
                time.sleep(0.05)
    for thread in threads:
        thread.join(30)
    assert len(answers) == len(threads), answers
    assert all(isinstance(answer, ActionResult) and answer.ok for answer in answers), answers
    shown = postgres.work.show(DANA, view.id)
    confirmed = next(entry for entry in shown.lines if entry.id == line.id)
    assert confirmed.confirmed == 1


def test_the_history_of_writes_and_an_undo_on_postgresql(
    postgres: Services, clock: ManualClock
) -> None:
    """The JSON conditions of the write history, the undo checks and the stale-write guard."""
    store = postgres.context.providers.store
    assert isinstance(store, DemoStore)
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    order_id = view.orders[0].id
    transmit = postgres.context.config().status_transmit
    # The office already sent this order to Cargo: the service must not set the status again.
    store.edit(order_id, status_option_title=transmit)
    store.transmit(order_id)
    pack_everything(postgres, DANA, view)
    act(postgres, DANA, view.id, Action.COMPLETE_ORDER)
    settle(postgres, clock)
    with postgres.context.db.session() as session:
        jobs = {
            job.payload["purpose"]: job
            for job in session.scalars(select(Job).where(Job.order_id == order_id))
        }
    assert jobs["transmit"].result is not None and jobs["transmit"].result["unchanged"] is True
    listed = history.writes(postgres.context, before=None, order_id=order_id, fulfillment_id=None)
    assert "transmit" not in [entry.purpose for entry in listed.entries]
    with pytest.raises(ServiceError) as refused:
        postgres.jobs.undo(ADMIN, jobs["transmit"].id)
    assert refused.value.code == "store_undo_not_confirmed"
    with pytest.raises(ServiceError) as stale:
        postgres.jobs.retry(ADMIN, jobs["transmit"].id)
    assert stale.value.code == "job_not_retryable"


def test_a_trial_of_normal_mode_on_postgresql(postgres: Services, clock: ManualClock) -> None:
    """The trial's own queries: the queue's order and counts, the next order, the worker's
    claim past the jobs that wait, and the count of those."""
    context = postgres.context
    context.store = "konimbo"
    context.normal_mode = lambda: True
    before = postgres.work.queue(DANA)
    ready = [item for item in before.items if item.state is FulfillmentState.READY]
    first, chosen = ready[0], ready[-1]
    first_order, chosen_order = first.order_ids[0], chosen.order_ids[0]
    # More writes than one round of the worker takes were recorded for another order.
    with context.db.session(write=True) as session:
        for index in range(60):
            key = f"held:{index}"
            enqueue(
                session,
                JobKind.KONIMBO_STATUS,
                key,
                {
                    "order_id": first_order,
                    "title": context.config().status_awaiting_pickup,
                    "comment": marker_for(key),
                    "marker": marker_for(key),
                    "purpose": "awaiting_pickup",
                    "changes_state": True,
                },
                now=clock(),
                max_attempts=6,
                order_id=first_order,
            )

    context.trial = lambda: frozenset({chosen_order})
    during = postgres.work.queue(DANA)
    assert during.items[0].id == chosen.id
    assert [item.id for item in during.items if not item.locked] == [chosen.id]
    assert sum(count.ready for count in during.counts) == 1
    assert (during.total, len(during.items)) == (before.total, len(before.items))
    with pytest.raises(ServiceError) as locked:
        postgres.work.open(DANA, first.id)
    assert locked.value.code == "trial_other_order"

    view = postgres.work.next(DANA).fulfillment
    assert view is not None and view.id == chosen.id
    pack_everything(postgres, DANA, view)
    act(postgres, DANA, view.id, Action.COMPLETE_ORDER)
    settle(postgres, clock)
    with context.db.session() as session:
        jobs = session.scalars(select(Job)).all()
        held = [job for job in jobs if job.order_id == first_order]
        done = [job for job in jobs if job.order_id == chosen_order]
    assert len(held) == 60
    assert all((job.state, job.attempts) == (JobState.PENDING, 0) for job in held)
    assert done and all(job.state == JobState.SUCCEEDED for job in done)
    assert postgres.overview.waiting_writes() == 60
    shown = {
        order.id: (order.fulfillment_id, order.state)
        for order in postgres.overview.trial(frozenset({chosen_order, "999999"})).orders
    }
    assert shown == {
        chosen_order: (chosen.id, postgres.work.show(DANA, view.id).state),
        "999999": (None, None),
    }


def test_a_trial_by_status_on_postgresql(postgres: Services) -> None:
    """The orders the import knows in the trial's status join it; the rest stay locked."""
    context = postgres.context
    context.store = "konimbo"
    context.normal_mode = lambda: True
    joined: set[str] = set()
    context.trial = lambda: frozenset(joined)
    context.trial_status = lambda: PACKING_STATUS
    context.admit = joined.update
    postgres.sync.admit_to_trial()
    assert joined == set()
    assert not [item for item in postgres.work.queue(DANA).items if not item.locked]
    ready = [
        item for item in postgres.work.queue(DANA).items if item.state is FulfillmentState.READY
    ]
    moved, left = ready[0].order_ids[0], ready[1].order_ids[0]
    with context.db.session(write=True) as session:
        # As the import records an order the office moved to the status in Konimbo, and one
        # that left the warehouse's hands in that status.
        for order_id, in_scope in ((moved, True), (left, False)):
            order = session.get(Order, order_id)
            assert order is not None
            order.status_title = PACKING_STATUS
            order.in_scope = in_scope
    postgres.sync.admit_to_trial()
    assert joined == {moved}
    assert [item.order_ids for item in postgres.work.queue(DANA).items if not item.locked] == [
        [moved]
    ]
    view = postgres.work.next(DANA).fulfillment
    assert view is not None and [order.id for order in view.orders] == [moved]


def test_the_modes_settings_are_brought_together_on_postgresql(
    empty: Services, tmp_path: Path, clock: ManualClock
) -> None:
    """The carry-over's own writes: the shared row, the one kept aside and the marker."""
    runtime = empty.context.runtime
    base = runtime.defaults.model_dump(mode="json")
    runtime.update(
        {"status_urgent": "שם ישן", "label_printer_id": "zebra-1"}, actor="yossi", now=clock()
    )
    safe = Database(tmp_path / "safe.sqlite3")
    try:
        safe.migrate()
        with safe.session(write=True) as session:
            session.add(
                RuntimeSetting(
                    key=SETTINGS_KEY,
                    value={**base, "status_urgent": "דחוף מאוד"},
                    updated_at=clock(),
                    updated_by="dana",
                )
            )
        assert bring_together(runtime, safe, clock()) is True
        config = runtime.current()
        assert (config.status_urgent, config.label_printer_id) == ("דחוף מאוד", "zebra-1")
        assert runtime.updated() is not None and runtime.updated()[1] == "dana"  # type: ignore[index]
        assert [(item.field, item.was) for item in replaced(runtime, clock())] == [
            ("status_urgent", "שם ישן")
        ]
        with empty.context.db.session() as session:
            kept = session.get(RuntimeSetting, BEFORE_KEY)
            assert kept is not None and kept.value["status_urgent"] == "שם ישן"
            assert kept.updated_by == "yossi"
        # Once: a second start changes nothing, whatever safe mode's own row says by then.
        runtime.update({"status_urgent": "דחוף עכשיו"}, actor="dana", now=clock())
        assert bring_together(runtime, safe, clock()) is False
        assert runtime.current().status_urgent == "דחוף עכשיו"
    finally:
        safe.dispose()


def test_address_holds_and_the_attention_filter_on_postgres(postgres: Services) -> None:
    """The queue's address filter and the next order's skip of a package that waits for the
    customer are SQL: the same on PostgreSQL."""
    attention = postgres.work.queue(ADMIN, address_attention=True)
    assert attention.address_attention == 1
    [item] = attention.items
    postgres.addresses.decide(ADMIN, item.id, item.order_ids[0], "contact_customer")
    seen: list[int] = []
    while (view := postgres.work.next(DANA).fulfillment) is not None and view.id not in seen:
        seen.append(view.id)
        act(postgres, DANA, view.id, Action.PAUSE_ORDER)
    assert seen and item.id not in seen
    assert postgres.addresses.recheck(force=True) == 0
