"""Whether a shipping address looks deliverable, before packing and before a Cargo shipment.

Konimbo keeps the customer's address as one line (its documentation shows "שם הרחוב 3, שם
העיר"). The check reads the city, the street and the house number out of it with Israel's
official lists of localities and streets (``domain/places.py``) and says what a person should
look at:

* a problem, likely undeliverable: no address, a placeholder ("null", "אין"), a post office
  box, no city or a city that is not on the lists, no street or no house number where the
  locality has streets;
* a notice, worth a look: a street the lists do not know in that city, an address written in
  English (its street cannot be checked), no phone number or one that is not Israeli.

A kibbutz, moshav or village (a locality of a regional council) needs no street or house
number. Pickup point and self-pickup orders have no home address and are not checked. Nothing
here holds an order: a person decides what to do (``services/addresses.py``).
"""

import re
import unicodedata
from dataclasses import dataclass

from .enums import AddressLevel
from .places import CityMatch, Locality, PlaceIndex, fold

# Each finding: how serious it is and what the screen says.
FINDINGS: dict[str, tuple[AddressLevel, str]] = {
    "address_missing": (AddressLevel.PROBLEM, "אין כתובת למשלוח."),
    "address_placeholder": (
        AddressLevel.PROBLEM,
        "במקום כתובת כתוב משהו שאינו כתובת (למשל null או אין).",
    ),
    "address_po_box": (AddressLevel.PROBLEM, "הכתובת היא תא דואר, ושליח לא מגיע לתא דואר."),
    "address_po_box_extra": (
        AddressLevel.NOTICE,
        "בכתובת יש גם תא דואר. השליח מגיע לרחוב ולמספר הבית, ותא הדואר לא נחוץ לו.",
    ),
    "city_missing": (AddressLevel.PROBLEM, "לא כתובה עיר."),
    "city_unknown": (AddressLevel.PROBLEM, "העיר לא נמצאה ברשימת היישובים הרשמית."),
    "street_missing": (AddressLevel.PROBLEM, "לא כתוב רחוב."),
    "house_number_missing": (AddressLevel.PROBLEM, "לא כתוב מספר בית."),
    "street_unknown": (
        AddressLevel.NOTICE,
        "הרחוב לא נמצא ברשימת הרחובות הרשמית של העיר. כדאי לבדוק את האיות.",
    ),
    "address_in_english": (
        AddressLevel.NOTICE,
        "הכתובת כתובה באנגלית, ולכן הרחוב לא נבדק מול רשימת הרחובות.",
    ),
    "phone_missing": (AddressLevel.NOTICE, "אין מספר טלפון, והשליח צריך טלפון כדי לתאם."),
    "phone_invalid": (AddressLevel.NOTICE, "מספר הטלפון לא נראה כמו מספר ישראלי תקין."),
    "pickup_point_missing": (
        AddressLevel.NOTICE,
        "ההזמנה לנקודת איסוף, אבל בכתובת אין נקודת איסוף (שם ומספר הנקודה). ייתכן שהלקוח"
        " כתב כתובת בית.",
    ),
}

_SPACES = re.compile(r"\s+")
# A post office box: "ת.ד. 123", 'ת"ד', "תא דואר", "תיבת דואר", "P.O. Box" (on folded text).
_PO_BOX = re.compile(r" (?:תד|תא דואר|תיבת דואר|po box|pobox|p o box) ")
# The same box with its number, as written, taken out before the street is read: a courier
# goes to the street, and the box's number is not a house number.
_PO_BOX_WRITTEN = re.compile(
    r"(?<![א-תA-Za-z])(?:ת\s*[\"'׳״.]?\s*ד(?![א-ת])\.?|תא\s+דואר|תיבת\s+דואר"
    r"|p\s*\.?\s*o\s*\.?\s*box)\s*[:\-.]?\s*\d*",
    re.IGNORECASE,
)
# A pickup point's address names the point and ends with its number at Cargo ("Di you coffe,
# מבצע נחשון 1, מבשרת ציון 10751", as the office's orders show): four to six digits.
_PICKUP_POINT_NUMBER = re.compile(r"(?<!\d)\d{4,6}(?!\d)")
# Floor, apartment, entrance and building, which say nothing about the street.
_LABELLED = re.compile(
    r"(?:קומה|קומת|דירה|דירת|כניסה|כניסת|בניין|בנין|אגף|מיקוד)\s*[:\-]?\s*"
    r"(?:\d+[א-ת]?|[א-ת](?![א-ת]))"
    r"|(?<![א-ת])[דק]['׳]\s*\d+"
)
# A zip code: seven digits (five in older addresses).
_ZIP = re.compile(r"(?<!\d)(?:\d{7}|\d{5})(?!\d)")
# "…, ישראל" (a locality may end in ישראל: "ניר ישראל") or "… Israel".
_COUNTRY = re.compile(r"\s*,\s*ישראל[\s,.]*$|[\s,]+israel[\s,.]*$", re.IGNORECASE)
# "הרצל3" and "3הרצל": a number stuck to a word.
_GLUED_AFTER = re.compile(r"([א-תA-Za-z]{2,})(\d)")
_GLUED_BEFORE = re.compile(r"(\d)([א-ת]{2,})")
_HOUSE_NUMBER = re.compile(r"\d{1,4}[א-תA-Za-z]?(?:[/\\-]\d{1,4}[א-ת]?)?")
_HEBREW = re.compile(r"[א-ת]")
_LATIN = re.compile(r"[A-Za-z]")
# Words that are not an address when they are all there is (compared folded).
_PLACEHOLDER_WORDS = frozenset(
    fold(word)
    for word in {
        "null",
        "none",
        "nil",
        "undefined",
        "nan",
        "na",
        "n",
        "a",
        "test",
        "testing",
        "asdf",
        "qwerty",
        "dummy",
        "sample",
        "address",
        "street",
        "city",
        "abc",
        "x",
        "xx",
        "xxx",
        "טסט",
        "בדיקה",
        "אין",
        "כתובת",
        "לא",
        "ידוע",
        "ידועה",
        "ללא",
        "רלונטי",
        "רחוב",
        "עיר",
        "שם",
        "הרחוב",
        "העיר",
        "מספר",
    }
)
# Words around a locality's name that are not part of it.
_LOCALITY_WORDS = frozenset(
    fold(word) for word in ("קיבוץ", "קבוץ", "מושב", "יישוב", "ישוב", "עיר")
)
# What may follow a city's name in its segment: those words and the country.
_AFTER_CITY = _LOCALITY_WORDS | {fold("ישראל"), "israel"}
_PHONE_PARTS = re.compile(r"[/,;|]| או ")
_ISRAELI_PHONE = re.compile(r"05\d{8}|07\d{8}|0[23489]\d{7}")


@dataclass(frozen=True, slots=True)
class AddressReading:
    """The parts of one address line."""

    city: Locality | None
    # What was taken for the city when it is on none of the lists.
    city_text: str | None
    # The city was taken for a misspelling of a name on the lists.
    city_approximate: bool
    street: str | None  # as typed, without the house number
    number: str | None
    po_box: bool
    english: bool


@dataclass(frozen=True, slots=True)
class AddressCheck:
    level: AddressLevel
    codes: tuple[str, ...]
    city: str | None = None  # the official name
    city_code: int | None = None
    street: str | None = None  # the official name when the lists know it, else as typed
    number: str | None = None
    # Whether the street was compared with the official street lists.
    street_checked: bool = False


def _clean(text: str) -> str:
    return _SPACES.sub(" ", unicodedata.normalize("NFKC", text)).strip()


def is_placeholder(text: str | None) -> bool:
    """Nothing but placeholder words, marks and numbers: "null", "אין", "-", "1234"."""
    if text is None:
        return True
    words = fold(re.sub(r"\d+", " ", text)).split()
    if not words:
        return True
    return all(word in _PLACEHOLDER_WORDS or len(set(word)) == 1 for word in words)


def phone_problem(phone: str | None) -> str | None:
    """``phone_missing``, ``phone_invalid`` or ``None`` when one of the numbers is Israeli."""
    if phone is None or not phone.strip():
        return "phone_missing"
    for part in _PHONE_PARTS.split(phone):
        digits = re.sub(r"\D", "", part)
        if digits.startswith("00972"):
            digits = "0" + digits[5:]
        elif digits.startswith("972"):
            digits = "0" + digits[3:]
        if _ISRAELI_PHONE.fullmatch(digits):
            return None
    return "phone_invalid"


def _bare(segment: str) -> str:
    """A segment without the words around a locality's name ("קיבוץ", "מושב", "ישראל")."""
    words = [word for word in segment.split() if fold(word) not in _AFTER_CITY]
    return " ".join(words)


def _find_city(segments: list[str], places: PlaceIndex) -> tuple[int, CityMatch] | None:
    """The segment (between commas) the city is in, and where. The last segment is the most
    likely place ("הרצל 3, תל אביב"), then the first ("תל אביב, הרצל 3"). A segment that is a
    city's name and nothing else wins; a segment without a house number holds a city only at
    its end ("הרצל תל אביב"), so a neighborhood ("נווה שאנן") is not taken for the locality
    its first word names; a segment with a house number may hold it anywhere."""
    order = [len(segments) - 1, *range(len(segments) - 1)]
    if len(segments) > 1:
        order = [len(segments) - 1, 0, *range(1, len(segments) - 1)]
    for index in order:
        segment = segments[index]
        # "מקווה ישראל" is a locality: its own name first, then without the words around it.
        locality = places.locality_for(fold(segment)) or places.locality_for(fold(_bare(segment)))
        if locality is not None:
            return index, CityMatch(locality, 0, len(segment))
    for wants_digits in (False, True):
        for index in order:
            segment = segments[index]
            if any(ch.isdigit() for ch in segment) != wants_digits:
                continue
            match = places.find_city(segment)
            if match is None:
                continue
            if not wants_digits and _bare(segment[match.end :]).strip(" .-"):
                continue
            return index, match
    return None


def _city_guess_place(segments: list[str]) -> tuple[int, int, int] | None:
    """Where an unknown city would be: the last segment when it has no house number, or the
    words after the house number of a single segment ("הרצל 3 תלאביב")."""
    if len(segments) > 1 and not any(ch.isdigit() for ch in segments[-1]):
        return len(segments) - 1, 0, len(segments[-1])
    last = segments[-1]
    numbers = [match for match in _HOUSE_NUMBER.finditer(last) if _is_number_token(last, match)]
    if numbers:
        after = numbers[-1].end()
        rest = last[after:]
        # A single letter after the number belongs to it ("3 א").
        rest_start = after + (len(rest) - len(rest.lstrip()))
        suffix = re.match(r"[א-ת](?![א-ת])\s*", last[rest_start:])
        if suffix:
            rest_start += suffix.end()
        if any(ch.isalpha() for ch in last[rest_start:]):
            return len(segments) - 1, rest_start, len(last)
    return None


def _is_number_token(text: str, match: re.Match[str]) -> bool:
    before = text[match.start() - 1] if match.start() > 0 else " "
    after = text[match.end()] if match.end() < len(text) else " "
    return not before.isalnum() and not after.isalnum()


def read_address(text: str, places: PlaceIndex) -> AddressReading:
    """Split an address line into its city, street and house number."""
    line = _clean(text)
    po_box = bool(_PO_BOX.search(f" {fold(line)} "))
    if po_box:
        line = _PO_BOX_WRITTEN.sub(" ", line)
    line = _COUNTRY.sub("", line)
    line = _LABELLED.sub(" ", line)
    line = _ZIP.sub(" ", line)
    line = _GLUED_BEFORE.sub(r"\1 \2", _GLUED_AFTER.sub(r"\1 \2", line))
    segments = [part.strip(" .-") for part in line.split(",")]
    segments = [part for part in segments if any(ch.isalnum() for ch in part)]
    city: Locality | None = None
    city_text: str | None = None
    approximate = False
    if segments:
        found = _find_city(segments, places)
        if found is not None:
            index, match = found
            city = match.locality
            segment = segments[index]
            segments[index] = f"{segment[: match.start]} {segment[match.end :]}"
        else:
            place = _city_guess_place(segments)
            if place is not None:
                index, start, end = place
                guess = segments[index][start:end].strip(" .-")
                city = places.guess_city(guess)
                approximate = city is not None
                city_text = None if city is not None else guess
                segments[index] = segments[index][:start]
    rest = " ".join(segments)
    tokens = [token.strip(".,-") for token in rest.split()]
    tokens = [token for token in tokens if token]
    number: str | None = None
    words = tokens
    for position, token in enumerate(tokens):
        if _HOUSE_NUMBER.fullmatch(token):
            number = token
            before, after = tokens[:position], tokens[position + 1 :]
            if after and re.fullmatch(r"[א-ת]", after[0]):
                number += after[0]
                after = after[1:]
            words = before if any(any(ch.isalpha() for ch in word) for word in before) else after
            break
    words = [
        word
        for word in words
        if any(ch.isalpha() for ch in word) and fold(word) not in _LOCALITY_WORDS
    ]
    street = " ".join(words) or None
    english = street is not None and not _HEBREW.search(street) and bool(_LATIN.search(street))
    return AddressReading(
        city=city,
        city_text=city_text,
        city_approximate=approximate,
        street=street,
        number=number,
        po_box=po_box,
        english=english,
    )


def check_address(
    text: str | None,
    phone: str | None,
    places: PlaceIndex,
    *,
    home_delivery: bool = True,
    pickup_point: bool = False,
) -> AddressCheck:
    """What a person should look at in an order's address before it is packed and shipped.

    A pickup point order is only checked for naming a point: the office hands one whose
    address is a home address to customer service (the training video, stage 1)."""
    if not home_delivery:
        if pickup_point and not _PICKUP_POINT_NUMBER.search(text or ""):
            return _result(["pickup_point_missing"])
        return AddressCheck(level=AddressLevel.SKIPPED, codes=())
    codes: list[str] = []
    phone_code = phone_problem(phone)
    if text is None or not text.strip():
        return _result(["address_missing", *([phone_code] if phone_code else [])])
    if is_placeholder(text):
        return _result(["address_placeholder", *([phone_code] if phone_code else [])])
    reading = read_address(text, places)
    locality = reading.city
    if locality is None:
        if reading.city_text and is_placeholder(reading.city_text):
            codes.append("address_placeholder")
        else:
            codes.append("city_unknown" if reading.city_text else "city_missing")
    # A kibbutz, moshav or village, or a locality the lists name no streets in: the
    # locality's name (and the family's) is the address.
    small = locality is not None and (
        locality.regional or (places.has_street_lists and not places.has_streets(locality.code))
    )
    street = reading.street
    # A box next to a street and a house number (or in a locality whose name is the address)
    # is only more than the courier needs: the office deletes it and sends the order. A box
    # alone is no address for a courier.
    box_only = reading.po_box and not (
        locality is not None and (small or (street is not None and reading.number is not None))
    )
    if reading.po_box:
        codes.insert(0, "address_po_box" if box_only else "address_po_box_extra")
    official: str | None = None
    checked = False
    if street is not None and is_placeholder(street):
        if "address_placeholder" not in codes:
            codes.append("address_placeholder")
    elif street is None:
        if not small and not box_only:
            codes.append("street_missing")
    else:
        if reading.number is None and not small and not box_only:
            codes.append("house_number_missing")
        # A small locality's street lists are seldom whole, and its courier knows it.
        if locality is not None and not box_only and not small:
            if reading.english:
                codes.append("address_in_english")
            elif places.has_street_lists:
                streets = [
                    candidate
                    for candidate in [locality, *places.candidates(fold(locality.name))]
                    if places.has_streets(candidate.code)
                ]
                if streets:
                    checked = True
                    for candidate in streets:
                        match = places.find_street(candidate.code, street)
                        if match is not None:
                            official = match.name
                            break
                    else:
                        codes.append("street_unknown")
    if phone_code:
        codes.append(phone_code)
    return _result(
        codes,
        city=locality.name if locality else None,
        city_code=locality.code if locality else None,
        street=official or street,
        number=reading.number,
        street_checked=checked,
    )


def _result(
    codes: list[str],
    *,
    city: str | None = None,
    city_code: int | None = None,
    street: str | None = None,
    number: str | None = None,
    street_checked: bool = False,
) -> AddressCheck:
    unique = tuple(dict.fromkeys(codes))
    levels = {FINDINGS[code][0] for code in unique}
    level = (
        AddressLevel.PROBLEM
        if AddressLevel.PROBLEM in levels
        else AddressLevel.NOTICE
        if AddressLevel.NOTICE in levels
        else AddressLevel.OK
    )
    return AddressCheck(
        level=level,
        codes=unique,
        city=city,
        city_code=city_code,
        street=street,
        number=number,
        street_checked=street_checked,
    )
