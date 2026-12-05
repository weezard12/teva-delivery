"""The official lists of localities and streets: data.gov.il's API, the kept copy, the edition."""

import csv
import io
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.providers import places
from teva_delivery.providers.places import (
    CACHE_FILE,
    LOCALITIES,
    STREETS,
    GovIlClient,
    OfficialPlaces,
    bundled_index,
    localities_from,
    main,
    streets_from,
    write_snapshot,
)

from ..places import HAIFA, TEL_AVIV, street_rows
from ..support import START

LOCALITY_FIELDS = ("סמל_ישוב", "שם_ישוב", "שם_ישוב_לועזי", "סמל_מועצה_איזורית")
STREET_FIELDS = ("city_code", "street_code", "street_name", "street_name_status")


def locality_rows() -> list[dict[str, Any]]:
    return [
        {"סמל_ישוב": "5000", "שם_ישוב": "תל אביב - יפו", "שם_ישוב_לועזי": "TEL AVIV - YAFO"},
        {"סמל_ישוב": "4000", "שם_ישוב": "חיפה", "שם_ישוב_לועזי": "HAIFA", "סמל_מועצה_איזורית": ""},
        {"סמל_ישוב": "72", "שם_ישוב": "גן שמואל", "שם_ישוב_לועזי": "", "סמל_מועצה_איזורית": "34"},
        {"סמל_ישוב": "80", "שם_ישוב": "נהלל", "שם_ישוב_לועזי": "NAHALAL", "סמל_מועצה_איזורית": "0"},
        {"סמל_ישוב": "", "שם_ישוב": "בלי סמל"},
    ]


def test_localities_take_other_spellings_of_their_names_only() -> None:
    synonyms = [
        {"city_code": 5000, "street_name": "תל-אביב", "street_name_status": "synonym of 9000"},
        {"city_code": 5000, "street_name": "תל אביב", "street_name_status": "synonym of 9000"},
        # An institution named after the locality is not one of its names.
        {"city_code": 4000, "street_name": "נמל", "street_name_status": "synonym of 9000"},
        {"city_code": 72, "street_name": "קבוץ גן שמואל", "street_name_status": "synonym of 9000"},
        {"city_code": 80, "street_name": "נהלל", "street_name_status": "synonym of 9000"},
        {"city_code": 99, "street_name": "אין כזה", "street_name_status": "synonym of 9000"},
        {"city_code": 4000, "street_name": "חיפה", "street_name_status": "official"},
    ]
    found = {item.code: item for item in localities_from(locality_rows(), synonyms)}
    assert set(found) == {5000, 4000, 72, 80}
    assert found[5000].aliases == ("תל-אביב", "תל אביב")
    assert found[4000].aliases == () and not found[4000].regional
    assert found[72].aliases == ("קבוץ גן שמואל",) and found[72].regional
    assert found[80].aliases == () and not found[80].regional
    assert found[5000].english == "TEL AVIV - YAFO"


def test_streets_point_their_other_names_at_the_official_one() -> None:
    rows = [
        *street_rows(),
        # A synonym of a street that is not on the list, and a row without a locality.
        {
            "city_code": 5000,
            "street_code": 1,
            "street_name": "x",
            "street_name_status": "synonym of 7",
        },
        {"city_code": "", "street_code": 2, "street_name": "y", "street_name_status": "official"},
    ]
    found = streets_from(rows)
    assert (TEL_AVIV, "רוטשילד", "שדרות רוטשילד") in found
    assert (TEL_AVIV, "שדרות רוטשילד", "שדרות רוטשילד") in found
    assert (HAIFA, "הנשיא", "שד הנשיא") in found
    assert not any(name in ("x", "y") for _, name, _ in found)


def test_the_shipped_localities_cover_the_country() -> None:
    index = bundled_index()
    assert len(index.localities) > 1000
    assert index.localities[TEL_AVIV].name == "תל אביב - יפו"
    assert not index.has_street_lists


# data.gov.il, faked.


class GovIl:
    """data.gov.il's two CKAN actions over given lists, counting the calls."""

    def __init__(self) -> None:
        self.lists: dict[str, list[dict[str, Any]]] = {
            LOCALITIES: locality_rows()[:4],
            STREETS: street_rows(),
        }
        self.modified = {LOCALITIES: "2026-11-01T00:00:00", STREETS: "2026-11-02T00:00:00"}
        self.searches = 0
        self.page = 1000
        self.fail = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(503, text="secret provider body")
        params = {key: values[0] for key, values in parse_qs(request.url.query.decode()).items()}
        action = request.url.path.rsplit("/", 1)[-1]
        if action == "resource_show":
            return httpx.Response(
                200,
                json={"success": True, "result": {"last_modified": self.modified[params["id"]]}},
            )
        assert action == "datastore_search"
        self.searches += 1
        rows = self.lists[params["resource_id"]]
        fields = params["fields"].split(",")
        offset = int(params["offset"])
        assert params["records_format"] == "csv" and params["sort"] == "_id"
        page = rows[offset : offset + min(int(params["limit"]), self.page)]
        out = io.StringIO()
        csv.writer(out).writerows([[row.get(field, "") for field in fields] for row in page])
        return httpx.Response(
            200,
            json={"success": True, "result": {"records": out.getvalue(), "total": len(rows)}},
        )

    def client(self) -> GovIlClient:
        return GovIlClient("https://data.gov.il/api/3/action", transport=httpx.MockTransport(self))


@pytest.fixture
def gov(monkeypatch: pytest.MonkeyPatch) -> GovIl:
    # The fake lists are short; the real ones must be long.
    monkeypatch.setattr(places, "MIN_LOCALITIES", 1)
    monkeypatch.setattr(places, "MIN_STREETS", 1)
    return GovIl()


def test_the_client_reads_a_list_a_page_at_a_time(gov: GovIl) -> None:
    gov.page = 5
    client = gov.client()
    rows = list(client.rows(STREETS, STREET_FIELDS))
    assert len(rows) == len(street_rows())
    assert gov.searches == -(-len(rows) // 5)
    assert rows[0] == {
        "city_code": "5000",
        "street_code": "404",
        "street_name": "דיזנגוף",
        "street_name_status": "official",
    }
    assert client.modified(LOCALITIES) == "2026-11-01T00:00:00"
    client.close()


@pytest.mark.parametrize(
    "answer",
    [
        {"success": False, "error": {"message": "nope"}},
        {"success": True, "result": []},
        {"success": True, "result": {"records": [["1", "2"]]}},
    ],
)
def test_an_answer_not_as_documented_is_refused(answer: dict[str, Any]) -> None:
    client = GovIlClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=answer)))
    with pytest.raises(ValueError, match="as documented"):
        list(client.rows(STREETS, STREET_FIELDS))


def test_a_list_longer_than_expected_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(places, "MAX_PAGES", 2)
    answer = {"success": True, "result": {"records": "1,2\n", "total": 100}}
    client = GovIlClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=answer)))
    with pytest.raises(ValueError, match="longer than expected"):
        list(client.rows(STREETS, STREET_FIELDS))


def test_without_a_client_or_a_copy_the_shipped_localities_serve() -> None:
    found = OfficialPlaces()
    found.refresh()
    found.refresh(wait=True)
    assert found.index() is bundled_index()
    assert "data.gov.il" in found.source
    found.close()


def test_the_lists_are_read_kept_and_loaded_again(gov: GovIl, tmp_path: Path) -> None:
    clock = ManualClock(START)
    first = OfficialPlaces(tmp_path, gov.client(), clock=clock)
    first.refresh(wait=True)
    index = first.index()
    assert index.has_street_lists and index.version == "2026-11-01T00:00:00|2026-11-02T00:00:00"
    assert index.find_street(HAIFA, "הנשיא") is not None
    assert (tmp_path / CACHE_FILE).exists()
    # Not due again within the week.
    searches = gov.searches
    first.refresh(wait=True)
    assert gov.searches == searches
    first.close()

    # After a restart the kept copy serves at once, without data.gov.il.
    second = OfficialPlaces(tmp_path, None, clock=clock)
    second.refresh(wait=True)
    assert second.index().version == index.version
    assert second.index().find_street(TEL_AVIV, "רוטשילד") is not None


def test_an_unchanged_edition_is_not_downloaded_again(gov: GovIl, tmp_path: Path) -> None:
    clock = ManualClock(START)
    found = OfficialPlaces(tmp_path, gov.client(), clock=clock)
    found.refresh(wait=True)
    searches, index = gov.searches, found.index()
    clock.advance(8 * 24 * 3600)
    found.refresh(wait=True)
    assert gov.searches == searches and found.index() is index

    # A new edition is read, and the copy kept with it.
    gov.modified[STREETS] = "2026-12-01T00:00:00"
    gov.lists[STREETS] = [
        *street_rows(),
        {
            "city_code": 4000,
            "street_code": 1,
            "street_name": "חדש",
            "street_name_status": "official",
        },
    ]
    clock.advance(8 * 24 * 3600)
    found.refresh(wait=True)
    assert gov.searches > searches
    assert found.index().version == "2026-11-01T00:00:00|2026-12-01T00:00:00"
    assert found.index().find_street(HAIFA, "חדש") is not None
    again = OfficialPlaces(tmp_path, None, clock=clock)
    again.refresh(wait=True)
    assert again.index().version == found.index().version


def test_a_failed_read_keeps_the_lists_in_use(
    gov: GovIl, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gov.fail = True
    found = OfficialPlaces(tmp_path, gov.client(), clock=ManualClock(START))
    with caplog.at_level(logging.WARNING, logger="teva_delivery.places"):
        found.refresh(wait=True)
    assert found.index() is bundled_index()
    assert [record.getMessage() for record in caplog.records] == [
        "The official address lists could not be read"
    ]
    assert "secret provider body" not in caplog.text
    assert not (tmp_path / CACHE_FILE).exists()


def test_a_list_cut_short_is_not_used(
    gov: GovIl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(places, "MIN_STREETS", 1000)
    found = OfficialPlaces(tmp_path, gov.client(), clock=ManualClock(START))
    found.refresh(wait=True)
    assert found.index() is bundled_index()


def test_the_reading_runs_on_a_thread_of_its_own(gov: GovIl, tmp_path: Path) -> None:
    found = OfficialPlaces(tmp_path, gov.client(), clock=ManualClock(START))
    found.refresh()
    # The test waits for the reading it started.
    thread = found._thread
    assert thread is not None
    thread.join(timeout=30)
    assert found.index().has_street_lists


def test_the_shipped_localities_are_written_from_data_gov_il(gov: GovIl, tmp_path: Path) -> None:
    target = tmp_path / "localities.json"
    factory: Callable[[], GovIlClient] = gov.client
    assert write_snapshot(target, factory) == 4
    lines = target.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "[" and lines[-1] == "]"
    assert lines[1].startswith('[72, "גן שמואל", "", 1, [')


def test_the_snapshot_command_needs_a_path(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "usage" in capsys.readouterr().err
