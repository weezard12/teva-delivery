"""Edge cases only PostgreSQL shows: row locks between packers, texts it refuses, and the
database's own time zone.

Run with a throwaway database, as ``test_postgres.py``: ``TEVA_TEST_POSTGRES_URL=... pytest -m
postgres``. Each test drops and recreates the ``public`` schema.
"""

import os
import threading
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import SQLAlchemyError

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Fulfillment
from teva_delivery.providers.demo import DemoStore
from teva_delivery.providers.factory import build_providers
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.work import ABANDONED_AFTER

from ..support import DANA, YOSSI, act, make_settings

URL_TEXT = os.environ.get("TEVA_TEST_POSTGRES_URL", "")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL_TEXT, reason="TEVA_TEST_POSTGRES_URL is not set"),
]


def start(tmp_path: Path, clock: ManualClock, url: URL) -> Services:
    db = Database(url)
    with db.engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    db.migrate()
    settings = make_settings(tmp_path)
    context = Context(settings=settings, db=db, providers=Providers(), clock=clock)
    context.providers = build_providers(settings, clock, context.config)
    return build_services(context)


@pytest.fixture
def postgres(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    services = start(tmp_path, clock, make_url(URL_TEXT))
    services.sync.run()
    yield services
    services.context.db.dispose()


def run_together(
    services: Services, held: list[int], calls: list[Callable[[], object]]
) -> list[object]:
    """Run the calls at the same moment: each one first waits for packages held here, then
    all are let go at once. Returns each call's answer or error, in order."""
    answers: list[object] = [None] * len(calls)

    def run(index: int) -> None:
        try:
            answers[index] = calls[index]()
        except (ServiceError, SQLAlchemyError) as error:
            answers[index] = error

    threads = [threading.Thread(target=run, args=(index,)) for index in range(len(calls))]
    with services.context.db.session(write=True) as session:
        for package in held:
            session.get(Fulfillment, package, with_for_update=True)
        for thread in threads:
            thread.start()
        waiting = text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        deadline = time.monotonic() + 10
        with services.context.db.engine.connect().execution_options(
            isolation_level="AUTOCOMMIT"
        ) as watcher:
            while watcher.execute(waiting).scalar() != len(calls):
                assert time.monotonic() < deadline, "the calls never queued for the packages"
                time.sleep(0.05)
    for thread in threads:
        thread.join(30)
    return answers


def code(answer: object) -> str:
    assert isinstance(answer, ServiceError), answer
    return answer.code


def test_two_packers_opening_one_order_at_the_same_moment(postgres: Services) -> None:
    package = next(item.id for item in postgres.work.queue(DANA).items)
    answers = run_together(
        postgres,
        [package],
        [lambda: postgres.work.open(DANA, package), lambda: postgres.work.open(YOSSI, package)],
    )
    opened = [answer for answer in answers if not isinstance(answer, Exception)]
    refused = [code(answer) for answer in answers if isinstance(answer, Exception)]
    assert (len(opened), refused) == (1, ["fulfillment_locked"])
    holder = postgres.work.show(DANA, package).holder
    assert holder is not None and holder.actor in (DANA.id, YOSSI.id)


def test_two_packers_taking_each_others_orders_at_the_same_moment(postgres: Services) -> None:
    """Each holds one order and opens the other's: before the lock order, PostgreSQL found a
    deadlock and one of them got a server error."""
    mine = postgres.work.next(DANA).fulfillment
    theirs = postgres.work.next(YOSSI).fulfillment
    assert mine is not None and theirs is not None
    answers = run_together(
        postgres,
        [mine.id, theirs.id],
        [
            lambda: postgres.work.open(DANA, theirs.id),
            lambda: postgres.work.open(YOSSI, mine.id),
        ],
    )
    assert [code(answer) for answer in answers] == ["fulfillment_locked"] * 2
    # Neither lost the order it held.
    assert postgres.work.current(DANA).fulfillment is not None
    assert postgres.work.current(DANA).fulfillment.id == mine.id  # type: ignore[union-attr]
    assert postgres.work.show(DANA, theirs.id).holder.actor == YOSSI.id  # type: ignore[union-attr]


def test_next_and_an_order_left_open_at_the_same_moment(postgres: Services) -> None:
    """A packer moves on while another request holds the order being left: "next" waits
    for it (it locks it first), then takes a different order than the other packer."""
    mine = postgres.work.next(DANA).fulfillment
    assert mine is not None
    act(postgres, DANA, mine.id, Action.REPORT_MISSING_INVENTORY, line_id=mine.lines[0].id)
    answers = run_together(
        postgres,
        [mine.id],
        [lambda: postgres.work.next(DANA), lambda: postgres.work.open(YOSSI, mine.id)],
    )
    assert not isinstance(answers[0], Exception), answers
    shown = postgres.work.show(DANA, mine.id)
    # Whichever came first, the order is never packed by two: it either waits for stock
    # (left by "next") or Yossi was refused while Dana held it.
    if isinstance(answers[1], Exception):
        assert code(answers[1]) == "fulfillment_locked"
        assert shown.state is FulfillmentState.AWAITING_INVENTORY
    else:
        assert shown.holder is not None and shown.holder.actor == YOSSI.id


def test_missing_stock_on_the_last_order_is_kept_on_postgresql(postgres: Services) -> None:
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    postgres.work.choose(DANA, category=None, batch=[view.id])
    act(postgres, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=view.lines[0].id)
    with pytest.raises(ServiceError) as error:
        postgres.work.next(DANA)
    assert error.value.code == "no_next_order"
    assert postgres.work.show(DANA, view.id).state is FulfillmentState.AWAITING_INVENTORY
    assert postgres.work.current(DANA).fulfillment is None


def test_texts_postgresql_refuses_are_cleaned_before_they_are_saved(
    tmp_path: Path, clock: ManualClock
) -> None:
    services = start(tmp_path, clock, make_url(URL_TEXT))
    try:
        store = services.context.providers.store
        assert isinstance(store, DemoStore)
        store.edit("20002", name="יוסי\x00 לוי", note="לעטוף \ud83d בבקשה\x00")
        run = services.sync.run()
        assert (run.outcome, run.error, run.counts["failed"]) == ("succeeded", None, 0)
        item = next(item for item in services.work.queue(DANA).items if "20002" in item.order_ids)
        view = services.work.show(DANA, item.id)
        assert view.orders[0].customer_name == "יוסי לוי"
        assert any(note.text == "לעטוף � בבקשה" for note in view.notes)
    finally:
        services.context.db.dispose()


def test_times_are_kept_whatever_the_databases_time_zone(
    tmp_path: Path, clock: ManualClock
) -> None:
    """A server set to Israel's time zone (as a DBA might) changes nothing: leases, the
    abandoned-order check and what the screens are told stay in UTC."""
    url = make_url(URL_TEXT).update_query_dict({"options": "-c timezone=Asia/Jerusalem"})
    services = start(tmp_path, clock, url)
    try:
        with services.context.db.engine.connect() as connection:
            assert connection.execute(text("SHOW timezone")).scalar() == "Asia/Jerusalem"
        run = services.sync.run()
        assert run.started_at == clock()
        view = services.work.next(DANA).fulfillment
        assert view is not None and view.holder is not None
        lease = timedelta(seconds=services.context.settings.lease_seconds)
        assert view.holder.lease_until == clock() + lease
        assert services.work.queue(DANA).import_state.complete_at == clock()  # type: ignore[union-attr]
        # Not abandoned a second before the cut-off, paused just after it.
        clock.advance((lease + ABANDONED_AFTER).total_seconds() - 1)
        assert services.work.pause_abandoned() == 0
        clock.advance(2)
        assert services.work.pause_abandoned() == 1
        assert services.work.show(DANA, view.id).state is FulfillmentState.READY
    finally:
        services.context.db.dispose()
