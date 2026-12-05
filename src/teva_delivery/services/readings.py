"""What safe mode and normal mode share about reading Konimbo.

The two read the same store with one token (one request budget) and the same settings, each
into a database of its own, and only the one on the screens imports. When an admin switches
between them, the mode that takes over would have to read every listing again, from a budget
the other one has just been spending: its first import was cut short, and the queue showed
part of the orders until the budget freed up.

So the modes of one token share one of these. A mode that takes over uses the listings the
other one read a moment ago instead of asking Konimbo again, and each knows what a whole
import costs, so neither starts one the budget cannot finish.
"""

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta

from ..domain.ports import StoreOrder

# How old a reading another mode may still take over: a little more than the time between
# two imports, so the queue it shows is as fresh as the one the screens showed until now.
FRESH_FOR = timedelta(minutes=5)

# What was asked of the store: each stage listing (status, payment status), and how many days
# back. Two modes with the same settings ask for the same.
type Asked = tuple[tuple[tuple[str, str | None], ...], int]


@dataclass(frozen=True, slots=True)
class Reading:
    """Every order of the stage listings, as one mode read them in one complete import."""

    by: str
    at: datetime
    asked: Asked
    orders: tuple[StoreOrder, ...]


class SharedReadings:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: Reading | None = None
        self._cost = 0

    @property
    def cost(self) -> int:
        """Requests the last complete import of either mode spent."""
        with self._lock:
            return self._cost

    def keep(self, reading: Reading, requests: int) -> None:
        with self._lock:
            self._last = reading
            self._cost = requests

    def of_another(self, mode: str, asked: Asked, now: datetime) -> Reading | None:
        """What another mode read of the same listings a moment ago, if anything."""
        with self._lock:
            last = self._last
        if last is None or last.by == mode or last.asked != asked:
            return None
        return last if now - last.at <= FRESH_FOR else None
