"""Israel's official lists of localities and streets, read from data.gov.il, for the address check.

The Central Bureau of Statistics publishes both lists on data.gov.il, the government's open
data portal (CKAN): the localities (resource ``5c78e9fa-…``: code, Hebrew and English name,
regional council) and the streets with their other spellings (resource ``bf185c7f-…``:
locality, street code, name, and whether the name is the official one or a "synonym of" one).
They are read through CKAN's documented actions, ``resource_show`` (when a resource last
changed) and ``datastore_search`` (its rows, a page at a time), with nothing about any order:
the check itself runs here, so no customer's address leaves the service.

The service ships with the localities (``lists/localities.json``), so the city is checked from
the first minute and without the network. The streets come with the first read and are kept
in ``<data_dir>/places/``; they are read again when data.gov.il says a list changed, looked at
every few days (``TEVA_ADDRESS_LISTS_DAYS``). A read that fails keeps the lists in use.
"""

import csv
import gzip
import io
import json
import logging
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from ..core.clock import Clock, utc_now
from ..domain.places import Locality, PlaceIndex, allowed_typos, distance, fold

logger = logging.getLogger("teva_delivery.places")

GOV_API = "https://data.gov.il/api/3/action"
LOCALITIES = "5c78e9fa-c2e2-4771-93ff-7f400a12f7ba"
STREETS = "bf185c7f-1a4e-4662-88c5-fa118a244bda"
# CKAN's largest page.
PAGE = 32000
MAX_PAGES = 20
TIMEOUT = httpx.Timeout(60.0, connect=10.0)
CACHE_FILE = "official-lists.json.gz"
# The street code the lists give a locality's own name (a locality without named streets).
LOCALITY_ITSELF = 9000
# Fewer rows than this means a list was cut short: it would make good addresses look wrong.
MIN_LOCALITIES = 1000
MIN_STREETS = 50_000
# Shown on the screen as where the street lists come from.
SOURCE = "רשימות היישובים והרחובות של הלשכה המרכזית לסטטיסטיקה (data.gov.il)"


@lru_cache(maxsize=1)
def bundled_localities() -> tuple[Locality, ...]:
    """The localities shipped with the service: [code, name, English, regional, aliases]."""
    data = resources.files("teva_delivery.providers").joinpath("lists/localities.json")
    rows = json.loads(data.read_text(encoding="utf-8"))
    return tuple(
        Locality(
            code=int(row[0]),
            name=str(row[1]),
            english=str(row[2]),
            regional=bool(row[3]),
            aliases=tuple(str(alias) for alias in row[4]),
        )
        for row in rows
    )


@lru_cache(maxsize=1)
def bundled_index() -> PlaceIndex:
    return PlaceIndex(bundled_localities())


def _number(value: object) -> int | None:
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def localities_from(
    rows: list[dict[str, Any]], street_rows: list[dict[str, Any]] | None = None
) -> list[Locality]:
    """Localities from the localities list's rows, with the other spellings of their names
    the street list gives (its "synonym of 9000" entries) when those are spellings of the name
    and not, as some are, an institution in the locality."""
    aliases: dict[int, list[str]] = {}
    names: dict[int, str] = {}
    for row in rows:
        code = _number(row.get("סמל_ישוב"))
        if code is not None:
            names[code] = str(row.get("שם_ישוב") or "").strip()
    for row in street_rows or ():
        code = _number(row.get("city_code"))
        name = str(row.get("street_name") or "").strip()
        status = str(row.get("street_name_status") or "")
        if code is None or code not in names or status != f"synonym of {LOCALITY_ITSELF}":
            continue
        official, other = fold(names[code]), fold(name)
        if not other or other == official:
            continue
        limit = max(1, allowed_typos(official))
        contained = len(other.replace(" ", "")) >= 3 and (
            f" {other} " in f" {official} " or f" {official} " in f" {other} "
        )
        if contained or distance(other, official, limit) <= limit:
            aliases.setdefault(code, []).append(name)
    found: list[Locality] = []
    for row in rows:
        code = _number(row.get("סמל_ישוב"))
        if code is None or not names.get(code):
            continue
        found.append(
            Locality(
                code=code,
                name=names[code],
                english=str(row.get("שם_ישוב_לועזי") or "").strip(),
                regional=(_number(row.get("סמל_מועצה_איזורית")) or 0) != 0,
                aliases=tuple(dict.fromkeys(aliases.get(code, ()))),
            )
        )
    return found


def streets_from(rows: list[dict[str, Any]]) -> list[tuple[int, str, str]]:
    """(locality, name, official name) for every name on the street list, official or not."""
    official: dict[tuple[int, int], str] = {}
    for row in rows:
        code, street = _number(row.get("city_code")), _number(row.get("street_code"))
        name = str(row.get("street_name") or "").strip()
        if code is not None and street is not None and row.get("street_name_status") == "official":
            official[code, street] = name
    found: list[tuple[int, str, str]] = []
    for row in rows:
        code = _number(row.get("city_code"))
        name = str(row.get("street_name") or "").strip()
        status = str(row.get("street_name_status") or "")
        if code is None or not name:
            continue
        if status == "official":
            found.append((code, name, name))
        elif status.startswith("synonym of "):
            target = official.get((code, _number(status.removeprefix("synonym of ")) or -1))
            if target is not None:
                found.append((code, name, target))
    return found


class GovIlClient:
    """data.gov.il's CKAN API: when a resource changed, and its rows."""

    def __init__(
        self,
        base_url: str = GOV_API,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = httpx.Client(
            base_url=base_url.rstrip("/") + "/",
            timeout=TIMEOUT,
            transport=transport,
            headers={"User-Agent": "teva-delivery address check"},
        )

    def close(self) -> None:
        self._client.close()

    def _call(self, action: str, params: dict[str, str | int]) -> dict[str, Any]:
        response = self._client.get(action, params=params)
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("success") is not True:
            raise ValueError("data.gov.il did not answer as documented")
        result = body.get("result")
        if not isinstance(result, dict):
            raise ValueError("data.gov.il did not answer as documented")
        return result

    def modified(self, resource: str) -> str:
        """When the resource last changed, as data.gov.il says."""
        result = self._call("resource_show", {"id": resource})
        return str(result.get("last_modified") or result.get("metadata_modified") or "")

    def rows(self, resource: str, fields: tuple[str, ...]) -> Iterator[dict[str, Any]]:
        """Every row of a resource, these fields only."""
        offset = 0
        for _ in range(MAX_PAGES):
            result = self._call(
                "datastore_search",
                {
                    "resource_id": resource,
                    "fields": ",".join(fields),
                    "records_format": "csv",
                    "sort": "_id",
                    "limit": PAGE,
                    "offset": offset,
                },
            )
            records = result.get("records")
            if not isinstance(records, str):
                raise ValueError("data.gov.il did not answer as documented")
            page = list(csv.reader(io.StringIO(records)))
            for values in page:
                yield dict(zip(fields, values, strict=False))
            offset += len(page)
            total = result.get("total")
            if not page or (isinstance(total, int) and offset >= total):
                return
        raise ValueError("data.gov.il's list is longer than expected")


class OfficialPlaces:
    """The lists the address check uses, one for the whole process (every mode reads the
    same country). ``index`` never waits and never fails: until the street lists are read it
    holds the localities shipped with the service."""

    def __init__(
        self,
        cache_dir: Path | None = None,
        client: GovIlClient | None = None,
        *,
        every: timedelta = timedelta(days=7),
        clock: Clock = utc_now,
    ) -> None:
        self._cache = cache_dir / CACHE_FILE if cache_dir is not None else None
        self._client = client
        self._every = every
        self._clock = clock
        self._index = bundled_index()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loaded_cache = False
        self._looked_at: datetime | None = None
        self._edition: str | None = None
        self._lists: tuple[list[Locality], list[tuple[int, str, str]]] = ([], [])

    @property
    def source(self) -> str:
        return SOURCE

    @property
    def online(self) -> bool:
        """Whether the lists are read from data.gov.il (live mode), not only shipped."""
        return self._client is not None

    def index(self) -> PlaceIndex:
        return self._index

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def refresh(self, *, wait: bool = False) -> None:
        """Load the kept lists, and read them again from data.gov.il when they are due. The
        reading runs on a thread of its own (it takes a few seconds), unless ``wait``."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            if self._cache is None and self._client is None:
                # Only the localities shipped with the service: nothing to read.
                self._loaded_cache = True
                return
            due = not self._loaded_cache or self._due()
            if not due:
                return
            if wait:
                self._thread = None
            else:
                self._thread = threading.Thread(
                    target=self._refresh, name="teva-delivery-places", daemon=True
                )
                self._thread.start()
                return
        self._refresh()

    def _due(self) -> bool:
        if self._client is None or self._every <= timedelta(0):
            return False
        return self._looked_at is None or self._clock() - self._looked_at >= self._every

    def _refresh(self) -> None:
        try:
            if not self._loaded_cache:
                self._loaded_cache = True
                self._load_cache()
            if self._due():
                self._read()
        except Exception as failure:
            # The lists in use stay; the next look is tried at the next interval.
            logger.warning(
                "The official address lists could not be read",
                exc_info=failure,
                extra={"event": {"error": type(failure).__name__}},
            )

    def _load_cache(self) -> None:
        if self._cache is None or not self._cache.exists():
            return
        with gzip.open(self._cache, "rt", encoding="utf-8") as file:
            data = json.load(file)
        self._edition = str(data["edition"])
        self._looked_at = datetime.fromisoformat(str(data["looked_at"]))
        self._use(
            [
                Locality(int(row[0]), str(row[1]), str(row[2]), bool(row[3]), tuple(row[4]))
                for row in data["localities"]
            ],
            [(int(row[0]), str(row[1]), str(row[2])) for row in data["streets"]],
            self._edition,
        )

    def _read(self) -> None:
        client = self._client
        if client is None:
            return
        now = self._clock()
        edition = f"{client.modified(LOCALITIES)}|{client.modified(STREETS)}"
        if edition == self._edition and self._index.has_street_lists:
            self._looked_at = now
            self._save()
            return
        locality_rows = list(
            client.rows(
                LOCALITIES,
                ("סמל_ישוב", "שם_ישוב", "שם_ישוב_לועזי", "סמל_מועצה_איזורית"),
            )
        )
        street_rows = list(
            client.rows(STREETS, ("city_code", "street_code", "street_name", "street_name_status"))
        )
        localities = localities_from(locality_rows, street_rows)
        streets = streets_from(street_rows)
        if len(localities) < MIN_LOCALITIES or len(streets) < MIN_STREETS:
            raise ValueError("data.gov.il's lists are shorter than expected")
        self._edition = edition
        self._looked_at = now
        self._use(localities, streets, edition)
        self._save()
        logger.info(
            "The official address lists were read",
            extra={"event": {"localities": len(localities), "streets": len(streets)}},
        )

    def _use(
        self, localities: list[Locality], streets: list[tuple[int, str, str]], edition: str
    ) -> None:
        self._index = PlaceIndex(localities, streets, version=edition)
        self._lists = (localities, streets)

    def _save(self) -> None:
        if self._cache is None or self._edition is None or self._looked_at is None:
            return
        localities, streets = self._lists
        if not streets:
            return
        self._cache.parent.mkdir(parents=True, exist_ok=True)
        part = self._cache.with_suffix(".part")
        with gzip.open(part, "wt", encoding="utf-8") as file:
            json.dump(
                {
                    "edition": self._edition,
                    "looked_at": self._looked_at.isoformat(),
                    "localities": [
                        [item.code, item.name, item.english, item.regional, list(item.aliases)]
                        for item in localities
                    ],
                    "streets": [list(row) for row in streets],
                },
                file,
                ensure_ascii=False,
            )
        part.replace(self._cache)


def write_snapshot(path: Path, client_factory: Callable[[], GovIlClient] = GovIlClient) -> int:
    """Write the localities shipped with the service (``lists/localities.json``) from
    data.gov.il. Run by hand when the list changes:
    ``python -m teva_delivery.providers.places src/teva_delivery/providers/lists/localities.json``.
    """
    client = client_factory()
    try:
        localities = localities_from(
            list(
                client.rows(
                    LOCALITIES,
                    ("סמל_ישוב", "שם_ישוב", "שם_ישוב_לועזי", "סמל_מועצה_איזורית"),
                )
            ),
            list(
                client.rows(
                    STREETS, ("city_code", "street_code", "street_name", "street_name_status")
                )
            ),
        )
    finally:
        client.close()
    rows = [
        [item.code, item.name, item.english, int(item.regional), list(item.aliases)]
        for item in sorted(localities, key=lambda item: item.code)
    ]
    path.write_text(
        "[\n" + ",\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n]\n",
        encoding="utf-8",
    )
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    import sys

    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("usage: python -m teva_delivery.providers.places <localities.json>\n")
        return 2
    count = write_snapshot(Path(args[0]))
    sys.stdout.write(f"{count} localities\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
