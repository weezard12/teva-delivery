"""Israel's localities and streets, as the official lists name them, and how to find them in
what a customer typed.

The lists are the Central Bureau of Statistics' lists that data.gov.il publishes (localities,
and streets with their other spellings). This module only matches text against them; reading
them is ``providers/places.py``. Matching ignores what customers write differently: spacing,
hyphens, quotes and abbreviation marks, final letters, and doubled vav and yod ("נוה" and
"נווה", "קרית" and "קריית").
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

_FINALS = str.maketrans("ךםןףץ", "כמנפצ")
# Marks dropped without a space: quotes, geresh and gershayim, dots ("ת.ד.", 'ת"א', "רח'").
_DROPPED = re.compile(r"[\"'`´‘’“”׳״.]")
# Marks that separate words: hyphens and maqaf, slashes, brackets, commas.
_SEPARATORS = re.compile(r"[-‐‑‒–—―־/\\()\[\]{},;:|+_]")
_SPACES = re.compile(r"\s+")
_PARENTHESES = re.compile(r"\([^)]*\)")
# Words that only say what kind of street it is, dropped to compare the name itself.
STREET_KINDS = frozenset(
    {"רחוב", "רח", "שדרות", "שדרת", "שד", "סמטת", "סמטה", "סמ", "כיכר", "ככר", "דרך", "שכונת"}
)
# Abbreviations and English spellings people use for the biggest cities, beside the lists' own
# names (the list's English names are a transliteration few customers use).
COMMON_NAMES: Mapping[str, int] = {
    'ת"א': 5000,
    "תל אביב": 5000,
    "tel aviv": 5000,
    "tel aviv jaffa": 5000,
    "tel-aviv": 5000,
    "jaffa": 5000,
    "י-ם": 3000,
    "jerusalem": 3000,
    "haifa": 4000,
    'פ"ת': 7900,
    "petah tikva": 7900,
    "petach tikva": 7900,
    "petah tiqva": 7900,
    'ב"ש': 9000,
    "beer sheva": 9000,
    "beersheba": 9000,
    "beer-sheva": 9000,
    'ראשל"צ': 8300,
    "rishon lezion": 8300,
    "rishon le zion": 8300,
    'ר"ג': 8600,
    'ק"ש': 2800,
    'ק"ג': 2630,
    "kiryat gat": 2630,
    "kiryat shmona": 2800,
    "bnei brak": 6100,
    "herzliya": 6400,
    "kfar saba": 6900,
    "raanana": 8700,
    "hod hasharon": 9700,
    "givatayim": 6300,
    "nes ziona": 7200,
    "rehovot": 8400,
    "eilat": 2600,
    "kiryat ono": 2620,
    "kiryat ata": 6800,
    "kiryat bialik": 9500,
    "kiryat motzkin": 8200,
    "kiryat yam": 9600,
    "modiin": 1200,
    "beit shemesh": 2610,
}


def fold(text: str) -> str:
    """The form names are compared in: no marks, no final letters, single vav and yod, lower
    case, one space between words."""
    text = unicodedata.normalize("NFKC", text)
    # Niqqud and cantillation marks.
    text = "".join(ch for ch in text if not ("֑" <= ch <= "ׇ" and ch != "־"))
    text = _DROPPED.sub("", text)
    text = _SEPARATORS.sub(" ", text)
    text = text.translate(_FINALS).lower()
    text = re.sub("ו+", "ו", text)
    text = re.sub("י+", "י", text)
    return _SPACES.sub(" ", text).strip()


def core(folded: str) -> str:
    """A folded street name without the words that say what kind of street it is."""
    words = folded.split()
    while len(words) > 1 and words[0] in STREET_KINDS:
        words = words[1:]
    return " ".join(words)


def distance(first: str, second: str, limit: int) -> int:
    """Levenshtein distance, or ``limit + 1`` once it is known to be more than ``limit``."""
    if abs(len(first) - len(second)) > limit:
        return limit + 1
    previous = list(range(len(second) + 1))
    for row, left in enumerate(first, start=1):
        current = [row]
        best = row
        for column, right in enumerate(second, start=1):
            value = min(
                previous[column] + 1,
                current[column - 1] + 1,
                previous[column - 1] + (left != right),
            )
            current.append(value)
            best = min(best, value)
        if best > limit:
            return limit + 1
        previous = current
    return previous[-1]


def allowed_typos(name: str) -> int:
    """How many letters a name may be off by and still be taken for it."""
    letters = len(name.replace(" ", ""))
    if letters >= 9:
        return 2
    if letters >= 5:
        return 1
    return 0


@dataclass(frozen=True, slots=True)
class Locality:
    code: int
    name: str
    english: str = ""
    # In a regional council: a kibbutz, moshav or village, where a delivery often needs no
    # street or house number.
    regional: bool = False
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CityMatch:
    locality: Locality
    # Where the name was found in the text it was looked for in (start, end).
    start: int
    end: int
    # Taken for a misspelling of the name.
    approximate: bool = False


@dataclass(frozen=True, slots=True)
class StreetMatch:
    name: str  # the official name
    approximate: bool = False


@dataclass(slots=True)
class _Streets:
    # Folded name (and its core) to the official name.
    names: dict[str, str] = field(default_factory=dict)
    # Whether the locality has named streets at all (the lists give a locality without them
    # one entry, its own name).
    named: bool = False


class PlaceIndex:
    """The localities, and the streets of each when they are loaded. Immutable once built."""

    def __init__(
        self,
        localities: Iterable[Locality],
        streets: Iterable[tuple[int, str, str]] = (),
        *,
        version: str | None = None,
    ) -> None:
        """``streets`` holds (locality code, a name, the official name it stands for); the
        official names themselves are among them. ``version`` names the street lists' edition,
        ``None`` when no streets are loaded."""
        self.localities: dict[int, Locality] = {}
        self._names: dict[str, set[int]] = {}
        for locality in localities:
            self.localities[locality.code] = locality
        self._index_names()
        self._streets: dict[int, _Streets] = {}
        own_names: dict[int, set[str]] = {}
        for code, name, official in streets:
            entry = self._streets.get(code)
            if entry is None:
                entry = self._streets[code] = _Streets()
                known = self.localities.get(code)
                own_names[code] = self._locality_names(known) if known else set()
            folded = fold(name)
            if not folded:
                continue
            entry.names.setdefault(folded, official)
            entry.names.setdefault(core(folded), official)
            # A street of its own: an official name that is not the locality's.
            if not entry.named and name == official and folded not in own_names[code]:
                entry.named = True
        self.version = version if self._streets else None
        self._by_length: dict[int, list[str]] = {}
        for name in self._names:
            self._by_length.setdefault(len(name), []).append(name)

    # Localities.

    @staticmethod
    def _locality_names(locality: Locality) -> set[str]:
        names = {fold(locality.name), fold(_PARENTHESES.sub(" ", locality.name))}
        names.update(fold(alias) for alias in locality.aliases)
        if locality.english:
            names.add(fold(locality.english))
        return {name for name in names if name}

    def _index_names(self) -> None:
        parts: dict[str, set[int]] = {}
        for locality in self.localities.values():
            for name in self._locality_names(locality):
                self._names.setdefault(name, set()).add(locality.code)
            # "תל אביב - יפו" is "תל אביב" or "יפו" to most people; "מודיעין-מכבים-רעות" is
            # "מודיעין". A part becomes a name only where no locality is called that.
            for source in (locality.name, locality.english):
                pieces = re.split(r"\s*[-־–]\s*", _PARENTHESES.sub(" ", source).strip())
                if len(pieces) < 2:
                    continue
                for piece in pieces:
                    folded = fold(piece)
                    if len(folded.replace(" ", "")) >= 3:
                        parts.setdefault(folded, set()).add(locality.code)
        for name, codes in parts.items():
            if name not in self._names:
                self._names[name] = codes
        for name, code in COMMON_NAMES.items():
            if code in self.localities:
                self._names.setdefault(fold(name), set()).add(code)

    def locality_for(self, folded: str) -> Locality | None:
        codes = self._names.get(folded)
        if not codes:
            return None
        # Two localities of one name (a kibbutz split in two): the one with named streets, so
        # its streets can be checked, or the first.
        ordered = sorted(codes, key=lambda code: (not self.has_streets(code), code))
        return self.localities[ordered[0]]

    def candidates(self, folded: str) -> list[Locality]:
        """Every locality the name may stand for."""
        return [self.localities[code] for code in sorted(self._names.get(folded, ()))]

    def find_city(self, text: str) -> CityMatch | None:
        """The locality named somewhere in ``text``: the longest name that ends nearest the
        end. Positions refer to ``text``."""
        words = [(match.start(), match.end()) for match in re.finditer(r"\S+", text)]
        for last in range(len(words) - 1, -1, -1):
            for size in range(min(5, last + 1), 0, -1):
                start = words[last - size + 1][0]
                end = words[last][1]
                locality = self.locality_for(fold(text[start:end]))
                if locality is not None:
                    return CityMatch(locality, start, end)
        return None

    def guess_city(self, text: str) -> Locality | None:
        """A locality whose name ``text`` (a whole city part, no house number) is a misspelling
        of, when only one is that close."""
        folded = fold(text)
        if not folded or any(ch.isdigit() for ch in folded):
            return None
        limit = allowed_typos(folded)
        if limit == 0:
            return None
        best: tuple[int, set[int]] | None = None
        for length in range(len(folded) - limit, len(folded) + limit + 1):
            for name in self._by_length.get(length, ()):
                found = distance(folded, name, limit)
                if found > limit:
                    continue
                codes = self._names[name]
                if best is None or found < best[0]:
                    best = (found, set(codes))
                elif found == best[0]:
                    best[1].update(codes)
        if best is None or len(best[1]) != 1:
            return None
        return self.localities[next(iter(best[1]))]

    # Streets.

    @property
    def has_street_lists(self) -> bool:
        return bool(self._streets)

    def has_streets(self, code: int) -> bool:
        """Whether the lists name streets in this locality (not just the locality itself)."""
        entry = self._streets.get(code)
        return entry is not None and entry.named

    def find_street(self, code: int, text: str) -> StreetMatch | None:
        """The street of this locality that ``text`` (the street's name as typed, no number)
        names: the same name, a known other spelling, a name inside it or around it, or one
        letter or two off."""
        entry = self._streets.get(code)
        if entry is None:
            return None
        folded = fold(text)
        if not folded:
            return None
        for key in (folded, core(folded)):
            official = entry.names.get(key)
            if official is not None:
                return StreetMatch(official)
        wanted = core(folded)
        typed = f" {wanted} "
        long_enough = len(wanted.replace(" ", "")) >= 4
        for name, official in entry.names.items():
            # Whole words only: "בגין" for "דרך מנחם בגין", "הרצל פינת ויצמן" for "הרצל".
            if long_enough and typed in f" {name} ":
                return StreetMatch(official, approximate=True)
            if len(name.replace(" ", "")) >= 4 and f" {name} " in typed:
                return StreetMatch(official, approximate=True)
        limit = allowed_typos(wanted)
        if limit:
            for name, official in entry.names.items():
                if distance(wanted, name, limit) <= limit:
                    return StreetMatch(official, approximate=True)
        return None
