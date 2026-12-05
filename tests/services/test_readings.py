"""Safe mode and normal mode read one Konimbo with one request budget.

A mode that takes over the screens must show the whole queue at once, not the part of it a
budget the other mode has been spending still allowed; and no import starts that the budget
cannot finish.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import StoreKind
from teva_delivery.domain.mock_orders import MockOrderOptions
from teva_delivery.mock_konimbo.app import create_app
from teva_delivery.mock_konimbo.store import MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.providers.demo import HOME
from teva_delivery.providers.konimbo import KonimboClient, RequestBudget
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.readings import FRESH_FOR, SharedReadings
from teva_delivery.services.sync import IMPORT_RESERVE

from ..support import ADMIN, DANA, MOCK_TOKEN, app_transport, live_settings

NEW = "הזמנה חדשה"
PAID = "שולם"
BUDGET = 70
# Three pages of twenty.
ORDERS = 45
# The listings of the stages: awaiting stock, consolidation, urgent, and the new orders' pages.
WHOLE_IMPORT = 6


class Modes:
    """Safe mode and normal mode over one (mock) Konimbo, as ``create_app`` wires them: a
    database each, one request budget and one set of readings."""

    def __init__(self, tmp_path: Path, clock: ManualClock) -> None:
        self.tmp_path = tmp_path
        self.clock = clock
        self.store = MockStore(tmp_path / "konimbo.json", clock=clock)
        self.store.reset_with(
            MockOrderOptions.model_validate(
                {
                    "demo_orders": False,
                    "regular": 0,
                    "self_pickup": 0,
                    "urgent": 0,
                    "pickup_points": 0,
                    "consolidation": 0,
                    "awaiting_inventory": 0,
                }
            )
        )
        self.requests: list[str] = []
        served = app_transport(create_app(self.store, MOCK_TOKEN, limit=10_000))

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(f"{request.method} {request.url.path}")
            return served.handle_request(request)

        self.transport = httpx.MockTransport(handler)
        # The budget's own time, in seconds, so a test can let its ten minutes pass.
        self.seconds = 0.0
        self.budget = RequestBudget(BUDGET, lambda: self.seconds)
        self.readings = SharedReadings()
        self.databases: list[Database] = []
        self.safe = self.mode("safe")
        self.normal = self.mode("konimbo")

    def mode(self, store: StoreKind, readings: SharedReadings | None = None) -> Services:
        settings = live_settings(self.tmp_path, konimbo_request_budget=BUDGET)
        db = Database(self.tmp_path / f"{store}-{len(self.databases)}.sqlite3")
        db.migrate()
        self.databases.append(db)
        client = KonimboClient(
            MOCK_TOKEN,
            budget=self.budget,
            transport=self.transport,
            base_url=settings.konimbo_mock_base_url,
            read_only=store == "safe",
        )
        context = Context(
            settings=settings,
            db=db,
            providers=Providers(store=client),
            clock=self.clock,
            store=store,
        )
        context.readings = readings or self.readings
        return build_services(context)

    def place(self, count: int = ORDERS) -> list[str]:
        placed = []
        for number in range(count):
            customer = (
                f"לקוח {number}",
                f"055-{number:07d}",
                f"c{number}@example.com",
                f"הגפן {number}, חיפה",
            )
            placed += self.store.add(
                1,
                status=NEW,
                shipping=HOME,
                payment=PAID,
                age=timedelta(minutes=5),
                seed=number + 1,
                customer=customer,
            )
        return placed

    def spend(self, leave: int) -> None:
        """Spend the budget as the imports of the last minutes did, down to ``leave``."""
        while self.budget.left > leave:
            self.budget.take()

    def listings(self) -> int:
        return self.requests.count("GET /v1/orders")

    def close(self) -> None:
        for db in self.databases:
            db.dispose()


@pytest.fixture
def modes(tmp_path: Path, clock: ManualClock) -> Iterator[Modes]:
    built = Modes(tmp_path, clock)
    yield built
    built.close()


def waiting(services: Services) -> int:
    return services.work.queue(DANA).total


def test_a_mode_that_takes_over_shows_every_order_without_reading_them_again(
    modes: Modes, clock: ManualClock
) -> None:
    modes.place()
    first = modes.safe.sync.scheduled()
    assert first is not None and first.outcome == "succeeded"
    assert (first.counts["seen"], first.counts["requests"]) == (ORDERS, WHOLE_IMPORT)
    # Safe mode's imports of the last minutes left less than a whole import in the budget.
    modes.spend(IMPORT_RESERVE + 3)
    read = modes.listings()
    clock.advance(60)
    # An admin switches to normal mode: its first import is the listing safe mode just read.
    taken = modes.normal.sync.scheduled()
    assert taken is not None and (taken.outcome, taken.error) == ("succeeded", None)
    assert (taken.counts["seen"], taken.counts["created"]) == (ORDERS, ORDERS)
    assert taken.counts["requests"] == 0 and modes.listings() == read
    assert waiting(modes.normal) == waiting(modes.safe) == ORDERS
    state = modes.normal.work.queue(DANA).import_state
    assert state is not None and state.complete


def test_a_reading_is_taken_over_once_and_then_read_again(modes: Modes, clock: ManualClock) -> None:
    modes.place()
    assert modes.safe.sync.scheduled() is not None
    clock.advance(60)
    assert modes.normal.sync.scheduled() is not None
    read = modes.listings()
    # Two more orders arrive. Normal mode's next import reads Konimbo itself.
    modes.place(2)
    clock.advance(120)
    again = modes.normal.sync.scheduled()
    assert again is not None and again.counts["requests"] == WHOLE_IMPORT
    assert modes.listings() == read + WHOLE_IMPORT
    assert waiting(modes.normal) == ORDERS + 2
    # And safe mode, switched back to, takes that newer reading over.
    clock.advance(30)
    back = modes.safe.sync.scheduled()
    assert back is not None and back.counts["requests"] == 0
    assert waiting(modes.safe) == ORDERS + 2


def test_a_mode_never_takes_its_own_reading_or_an_old_one(modes: Modes, clock: ManualClock) -> None:
    modes.place(3)
    assert modes.safe.sync.scheduled() is not None
    read = modes.listings()
    # The same mode reads again at its next round.
    clock.advance(120)
    own = modes.safe.sync.scheduled()
    assert own is not None and own.counts["requests"] > 0
    assert modes.listings() > read
    # A reading from longer ago than a few minutes is not what the screens should show now.
    clock.advance(FRESH_FOR.total_seconds() + 1)
    read = modes.listings()
    late = modes.normal.sync.scheduled()
    assert late is not None and late.counts["requests"] > 0
    assert modes.listings() > read


def test_an_admins_import_now_always_reads_the_store(modes: Modes, clock: ManualClock) -> None:
    modes.place(3)
    assert modes.safe.sync.scheduled() is not None
    read = modes.listings()
    clock.advance(30)
    run = modes.normal.overview.run_sync()
    assert run.outcome == "succeeded" and run.counts["requests"] > 0
    assert modes.listings() > read


def test_modes_with_other_settings_do_not_share_a_reading(modes: Modes, clock: ManualClock) -> None:
    modes.place(3)
    # A mode whose stages are other statuses asks the store for other listings.
    other = modes.mode("konimbo", modes.readings)
    other.overview.update_settings(ADMIN, {"status_urgent": "דחוף מאוד"})
    assert modes.safe.sync.scheduled() is not None
    read = modes.listings()
    clock.advance(30)
    run = other.sync.scheduled()
    assert run is not None and run.counts["requests"] > 0
    assert modes.listings() > read


def test_a_mode_with_nothing_to_take_over_waits_for_a_whole_import(
    modes: Modes, clock: ManualClock
) -> None:
    modes.place()
    assert modes.safe.sync.scheduled() is not None
    # Too long ago to take over, and the budget has no room for a whole import.
    clock.advance(FRESH_FOR.total_seconds() + 1)
    modes.spend(IMPORT_RESERVE + WHOLE_IMPORT - 1)
    read = modes.listings()
    assert modes.normal.sync.scheduled() is None
    assert modes.listings() == read
    # The screen says the orders are still being read, instead of showing an empty queue as
    # if it were the truth.
    state = modes.normal.work.queue(DANA).import_state
    assert state is not None and (state.complete, state.code) == (False, "import_pending")
    # Ten minutes later the budget is free again, and the import reads everything.
    modes.seconds += 600
    run = modes.normal.sync.scheduled()
    assert run is not None and (run.outcome, run.counts["seen"]) == ("succeeded", ORDERS)
    state = modes.normal.work.queue(DANA).import_state
    assert state is not None and state.complete


def test_an_import_cut_short_is_not_started_again_until_a_whole_one_fits(
    modes: Modes, clock: ManualClock
) -> None:
    modes.place()
    # Nothing is known yet about what an import costs, and the budget is nearly spent.
    modes.spend(IMPORT_RESERVE + 4)
    cut = modes.normal.sync.scheduled()
    assert cut is not None and (cut.outcome, cut.error) == ("partial", "konimbo_rate_limited")
    assert cut.counts["requests"] == 4 and 0 < waiting(modes.normal) < ORDERS
    # The queue shows part of the orders, and the screen says so.
    state = modes.normal.work.queue(DANA).import_state
    assert state is not None
    assert (state.complete, state.code) == (False, "konimbo_rate_limited")
    assert state.message is not None and "מקונימבו" in state.message
    # A little of the budget came back: as much as the cut import spent is not enough.
    modes.seconds += 600
    modes.spend(IMPORT_RESERVE + 4)
    read = modes.listings()
    clock.advance(120)
    assert modes.normal.sync.scheduled() is None
    assert modes.listings() == read
    # With room for more than it spent, it runs, and this time reads everything.
    modes.seconds += 600
    clock.advance(120)
    whole = modes.normal.sync.scheduled()
    assert whole is not None and whole.outcome == "succeeded"
    assert waiting(modes.normal) == ORDERS


def test_an_import_longer_than_the_budget_still_runs_when_the_budget_is_free(
    modes: Modes, clock: ManualClock
) -> None:
    modes.place()
    # A store so large that a whole import would take more requests than there ever are.
    modes.normal.sync.last_requests = BUDGET
    modes.spend(1)
    assert modes.normal.sync.scheduled() is None
    # It does not wait for what can never be: with the whole budget free, it reads.
    modes.seconds += 600
    clock.advance(120)
    run = modes.normal.sync.scheduled()
    assert run is not None and run.counts["seen"] == ORDERS
