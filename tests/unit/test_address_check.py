"""The shipping address check: what it reads out of one address line, and what it flags."""

import pytest

from teva_delivery.domain.address_check import (
    FINDINGS,
    check_address,
    is_placeholder,
    phone_problem,
    read_address,
)
from teva_delivery.domain.enums import AddressLevel
from teva_delivery.domain.places import PlaceIndex, allowed_typos, core, distance, fold
from teva_delivery.providers.places import bundled_index

from ..places import HAIFA, PETAH_TIKVA, RAMAT_GAN, TEL_AVIV, street_index

PHONE = "050-1234567"


@pytest.fixture(scope="module")
def localities() -> PlaceIndex:
    """The localities shipped with the service, no streets: as before the lists are read."""
    return bundled_index()


@pytest.fixture(scope="module")
def streets() -> PlaceIndex:
    return street_index()


# Folding and matching names.


def test_folding_ignores_how_a_name_is_spelled() -> None:
    assert fold("ז׳בוטינסקי") == fold("ז'בוטינסקי") == fold("זבוטינסקי")
    assert fold("פתח תקווה") == fold("פתח-תקוה")
    assert fold("קריית אונו") == fold("קרית אונו")
    assert fold("תל אביב - יפו") == "תל אביב יפו"
    assert core(fold("שדרות רוטשילד")) == core(fold("רוטשילד")) == "רוטשילד"


def test_distance_stops_at_its_limit() -> None:
    assert distance("הרצל", "הרצל", 1) == 0
    assert distance("הרצל", "הרצי", 1) == 1
    assert distance("הרצל", "ויצמן", 1) == 2
    assert [allowed_typos(name) for name in ("הרצל", "רוטשילד", "ז'בוטינסקי")] == [0, 1, 2]


def test_a_city_is_found_by_any_of_its_names(localities: PlaceIndex) -> None:
    for text, code in [
        ("תל אביב", TEL_AVIV),
        ("תל-אביב", TEL_AVIV),
        ('ת"א', TEL_AVIV),
        ("Tel Aviv", TEL_AVIV),
        ('פ"ת', PETAH_TIKVA),
        ("רמת-גן", RAMAT_GAN),
    ]:
        match = localities.find_city(text)
        assert match is not None and match.locality.code == code, text
    # A misspelling close to one name only.
    guess = localities.guess_city("תלאביב")
    assert guess is not None and guess.code == TEL_AVIV
    assert localities.guess_city("עירשלאקיימת") is None


def test_the_index_knows_whether_streets_are_loaded(
    localities: PlaceIndex, streets: PlaceIndex
) -> None:
    assert not localities.has_street_lists and localities.version is None
    assert streets.has_street_lists and streets.version == "edition-1"
    assert streets.has_streets(HAIFA)
    # Nahalal's only entry is the moshav itself.
    assert not streets.has_streets(80)
    found = streets.find_street(TEL_AVIV, "שד' רוטשילד")
    assert found is not None and found.name == "שדרות רוטשילד" and not found.approximate
    misspelled = streets.find_street(RAMAT_GAN, "זבוטינסקי")
    assert misspelled is not None and misspelled.name == "ז'בוטינסקי"
    assert streets.find_street(HAIFA, "רחוב שלא קיים") is None


# Reading an address line.


@pytest.mark.parametrize(
    ("text", "city", "street", "number"),
    [
        ("הרצל 12, תל אביב", TEL_AVIV, "הרצל", "12"),
        ("תל אביב, דיזנגוף 50 דירה 4 קומה 2", TEL_AVIV, "דיזנגוף", "50"),
        ("הרצל 3 תל אביב ישראל", TEL_AVIV, "הרצל", "3"),
        ("הרצל3 ראשון לציון", 8300, "הרצל", "3"),
        ("הרצל 3 א, חיפה", HAIFA, "הרצל", "3א"),
        ("אחד העם 5, כפר סבא 4422222", 6900, "אחד העם", "5"),
        ('רוטשילד 5 פ"ת', PETAH_TIKVA, "רוטשילד", "5"),
    ],
)
def test_an_address_line_is_read_into_its_parts(
    localities: PlaceIndex, text: str, city: int, street: str, number: str
) -> None:
    reading = read_address(text, localities)
    assert reading.city is not None and reading.city.code == city
    assert (reading.street, reading.number) == (street, number)


def test_a_neighborhood_is_not_taken_for_a_city(localities: PlaceIndex) -> None:
    # "נווה" alone would be a locality's first word; the neighborhood is not the city.
    reading = read_address("הנשיא 5, נווה שאנן, חיפה", localities)
    assert reading.city is not None and reading.city.code == HAIFA


def test_a_misspelled_city_is_read_as_the_closest_name(localities: PlaceIndex) -> None:
    reading = read_address("הרצל 3 תלאביב", localities)
    assert reading.city is not None and reading.city.code == TEL_AVIV


# What the check flags.


@pytest.mark.parametrize(
    "text", ["null", "NULL", "null null, null", "אין", "-", "1234", "asdf", "שם הרחוב 3, שם העיר"]
)
def test_a_placeholder_is_not_an_address(localities: PlaceIndex, text: str) -> None:
    assert is_placeholder(text)
    result = check_address(text, PHONE, localities)
    assert (result.level, result.codes) == (AddressLevel.PROBLEM, ("address_placeholder",))


@pytest.mark.parametrize(
    ("text", "codes"),
    [
        (None, ("address_missing",)),
        ("   ", ("address_missing",)),
        ("ת.ד. 123, חיפה", ("address_po_box",)),
        ("תא דואר 55 חיפה", ("address_po_box",)),
        ("הרצל, חיפה", ("house_number_missing",)),
        ("הרצל 3", ("city_missing",)),
        ("הרצל 3, עירשלאקיימת", ("city_unknown",)),
        ("הרצל 3, null", ("address_placeholder",)),
        ("null 3, חיפה", ("address_placeholder",)),
        ("5, חיפה", ("street_missing",)),
    ],
)
def test_an_undeliverable_address_is_a_problem(
    localities: PlaceIndex, text: str | None, codes: tuple[str, ...]
) -> None:
    result = check_address(text, PHONE, localities)
    assert result.level is AddressLevel.PROBLEM
    assert result.codes == codes


@pytest.mark.parametrize(
    "text",
    [
        "הרצל 12, תל אביב",
        "ז׳בוטינסקי 40, רמת גן",
        "הרצל 3, קרית אונו",
        "קיבוץ גן שמואל",
        # A family's name and the moshav: a moshav needs no street.
        "משפחת כהן, נהלל",
    ],
)
def test_a_good_address_has_nothing_to_look_at(localities: PlaceIndex, text: str) -> None:
    result = check_address(text, PHONE, localities)
    assert (result.level, result.codes) == (AddressLevel.OK, ())
    assert result.city is not None and result.city_code is not None


def test_streets_are_checked_once_the_lists_are_read(streets: PlaceIndex) -> None:
    known = check_address("שד' רוטשילד 12 תל אביב", PHONE, streets)
    assert known.level is AddressLevel.OK and known.street_checked
    assert (known.city, known.street, known.number) == ("תל אביב - יפו", "שדרות רוטשילד", "12")
    assert check_address("מנחם בגין 132, תל אביב", PHONE, streets).street == "דרך בגין"
    assert check_address("רוטשילד 5, פתח תקוה", PHONE, streets).street == "רוטשילד"

    unknown = check_address("רחוב לא קיים 5, חיפה", PHONE, streets)
    assert (unknown.level, unknown.codes) == (AddressLevel.NOTICE, ("street_unknown",))
    assert unknown.street_checked and unknown.street == "רחוב לא קיים"
    # A street name and the house number both missing or wrong add up.
    assert check_address("הרצל, חיפה", PHONE, streets).codes == (
        "house_number_missing",
        "street_unknown",
    )
    # Before the street lists are read, an unknown street is not flagged.
    assert check_address("רחוב לא קיים 5, חיפה", PHONE, bundled_index()).codes == ()


def test_small_localities_need_no_street(streets: PlaceIndex) -> None:
    for text in ("משפחת כהן, נהלל", "נהלל", "קיבוץ גן שמואל"):
        result = check_address(text, PHONE, streets)
        assert (result.level, result.codes, result.street_checked) == (AddressLevel.OK, (), False)


def test_an_english_address_is_a_notice(streets: PlaceIndex) -> None:
    result = check_address("Herzl 3, Tel Aviv", PHONE, streets)
    assert (result.level, result.codes) == (AddressLevel.NOTICE, ("address_in_english",))
    assert result.city_code == TEL_AVIV and not result.street_checked


@pytest.mark.parametrize(
    ("phone", "code"),
    [
        ("050-1234567", None),
        ("+972 50 123 4567", None),
        ("00972-50-1234567", None),
        ("04-8123456", None),
        ("077-1234567", None),
        ("12345 / 050-1234567", None),
        (None, "phone_missing"),
        ("  ", "phone_missing"),
        ("12345", "phone_invalid"),
        ("+1 212 555 0100", "phone_invalid"),
    ],
)
def test_the_phone_must_be_israeli(phone: str | None, code: str | None) -> None:
    assert phone_problem(phone) == code


def test_a_phone_finding_comes_with_the_address_findings(localities: PlaceIndex) -> None:
    result = check_address("הרצל 12, תל אביב", "12345", localities)
    assert (result.level, result.codes) == (AddressLevel.NOTICE, ("phone_invalid",))
    result = check_address("null", None, localities)
    assert result.codes == ("address_placeholder", "phone_missing")
    assert result.level is AddressLevel.PROBLEM


def test_pickup_orders_are_not_checked(localities: PlaceIndex) -> None:
    result = check_address("null", None, localities, home_delivery=False)
    assert (result.level, result.codes) == (AddressLevel.SKIPPED, ())


@pytest.mark.parametrize(
    "text", ['הרצל 3, ת"ד 45, חיפה', "ת.ד. 45 הרצל 3 חיפה", "הרצל 3 חיפה, תא דואר 7"]
)
def test_a_po_box_next_to_a_street_is_only_extra(localities: PlaceIndex, text: str) -> None:
    # The office deletes the box and sends the order to the street (training video, stage 1).
    result = check_address(text, PHONE, localities)
    assert (result.level, result.codes) == (AddressLevel.NOTICE, ("address_po_box_extra",))
    assert (result.street, result.number, result.city_code) == ("הרצל", "3", HAIFA)


def test_a_po_box_in_a_small_locality_is_only_extra(localities: PlaceIndex) -> None:
    result = check_address("ת.ד. 12, נהלל", PHONE, localities)
    assert (result.level, result.codes) == (AddressLevel.NOTICE, ("address_po_box_extra",))


@pytest.mark.parametrize(
    "text",
    [
        "Di you coffe, מבצע נחשון 1, מבשרת ציון 10751",
        "קיוסק הנביאים, הנביאים 3, ירושלים 10612",
        "סופר הדקל BOX 10548",
    ],
)
def test_a_pickup_point_order_names_its_point(localities: PlaceIndex, text: str) -> None:
    result = check_address(text, None, localities, home_delivery=False, pickup_point=True)
    assert (result.level, result.codes) == (AddressLevel.SKIPPED, ())


@pytest.mark.parametrize("text", ["הרצל 12, תל אביב", None, "null"])
def test_a_pickup_point_order_without_a_point_is_a_notice(
    localities: PlaceIndex, text: str | None
) -> None:
    # The customer chose a pickup point and wrote a home address: the office sends such an
    # order to customer service, and the packer is told before it is packed.
    result = check_address(text, PHONE, localities, home_delivery=False, pickup_point=True)
    assert (result.level, result.codes) == (AddressLevel.NOTICE, ("pickup_point_missing",))


def test_every_finding_has_a_hebrew_message() -> None:
    for level, message in FINDINGS.values():
        assert level in (AddressLevel.PROBLEM, AddressLevel.NOTICE)
        assert any("֐" <= ch <= "׿" for ch in message)
