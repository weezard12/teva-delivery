"""A few real rows of data.gov.il's street list, in the shape its API answers, for the address
check's tests: enough streets of a few cities to check a street against."""

from typing import Any

from teva_delivery.domain.places import PlaceIndex
from teva_delivery.providers.places import bundled_localities, streets_from

TEL_AVIV, HAIFA, RAMAT_GAN, PETAH_TIKVA = 5000, 4000, 8600, 7900

# (city code, street code, name, status), as the "streets with their other names" list has them.
STREET_ROWS: tuple[tuple[int, int, str, str], ...] = (
    (TEL_AVIV, 404, "דיזנגוף", "official"),
    (TEL_AVIV, 1103, "שדרות רוטשילד", "official"),
    (TEL_AVIV, 10604, "רוטשילד", "synonym of 1103"),
    (TEL_AVIV, 10608, "שד' רוטשילד", "synonym of 1103"),
    (TEL_AVIV, 1555, "דרך בגין", "official"),
    (TEL_AVIV, 11025, "דרך מנחם בגין", "synonym of 1555"),
    (TEL_AVIV, 2215, "הרצל", "official"),
    (TEL_AVIV, 9000, "תל אביב - יפו", "official"),
    (HAIFA, 348, "דרך העצמאות", "official"),
    (HAIFA, 10071, "העצמאות", "synonym of 348"),
    (HAIFA, 635, "שד הנשיא", "official"),
    (HAIFA, 10743, "הנשיא", "synonym of 635"),
    (HAIFA, 9000, "חיפה", "official"),
    (RAMAT_GAN, 104, "ז'בוטינסקי", "official"),
    (RAMAT_GAN, 9000, "רמת גן", "official"),
    (PETAH_TIKVA, 129, "רוטשילד", "official"),
    (PETAH_TIKVA, 9000, "פתח תקווה", "official"),
    (PETAH_TIKVA, 11918, "פתח תקוה", "synonym of 9000"),
    # A locality whose only entry is itself: it names no streets.
    (80, 9000, "נהלל", "official"),
)


def street_rows() -> list[dict[str, Any]]:
    return [
        {
            "city_code": city,
            "street_code": street,
            "street_name": name,
            "street_name_status": status,
        }
        for city, street, name, status in STREET_ROWS
    ]


def street_index(version: str = "edition-1") -> PlaceIndex:
    """The official localities, with the streets above."""
    return PlaceIndex(bundled_localities(), streets_from(street_rows()), version=version)


class FixedPlaces:
    """``context.places`` with a given index: no reading, no thread."""

    def __init__(self, index: PlaceIndex) -> None:
        self.current = index
        self.refreshed = 0

    @property
    def source(self) -> str:
        return "test lists"

    def index(self) -> PlaceIndex:
        return self.current

    def refresh(self, *, wait: bool = False) -> None:
        self.refreshed += 1
