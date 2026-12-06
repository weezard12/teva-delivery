"""Warehouse settings that the office changes at run time: Konimbo status names and rules.

The environment gives the defaults; an admin changes them on the settings screen and they are
stored in the database, so a change takes effect without a deploy. Konimbo has no endpoint
that lists its order statuses, so the screen offers the status names seen in recent orders.

The packing stages are the office's lists in Konimbo's admin. Each is a status; the stages
that share a status (pickup points, home courier and self pickup are all "הזמנה חדשה") are told
apart by a piece of the shipping method's title, which is what the admin's search box finds,
and some take paid orders only. Konimbo's API filters by status and payment status but has no
search, so the shipping text is matched here.
"""

import re
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select

from ..core.config import (
    DEFAULT_SHIPPING_RULES,
    PACKING_STATUS,
    Settings,
    ShippingRule,
    split_list,
)
from ..domain.enums import Category, ShippingProfile
from ..domain.errors import ServiceError
from ..domain.hebrew.text import normalize
from ..domain.media import DEFAULT_BODY, DEFAULT_SUBJECT
from ..domain.ports import StoreOrder
from ..persistence.database import Database
from ..persistence.models import RuntimeSetting

SETTINGS_KEY = "warehouse"
# A number after one of these words, or the number Konimbo's Cargo integration writes in the
# history when an order is sent (שידור). The office's screen shows that line as "CARGO SHIPMENT
# ID :70264606" in a right-to-left table, which is what either "CARGO SHIPMENT ID :70264606" or
# "70264606: CARGO SHIPMENT ID" looks like there, so both are read (the training video, stage 1).
DEFAULT_SHIPMENT_PATTERN = (
    r"(?i)(?:(?:cargo|קארגו|קרגו|משלוח|shipment|tracking|מעקב)\D{0,30}?"
    r"|(?<!\d)(?=\d{6,12}\s*[:\-]?\s*cargo\s+shipment))(\d{6,12})"
)
# The default until 2026-12-06: settings saved with it take the new one.
OLD_SHIPMENT_PATTERN = r"(?i)(?:cargo|קארגו|קרגו|משלוח|shipment|tracking|מעקב)\D{0,30}?(\d{6,12})"


# Demo mode only, when unset: the status that sends an order to Cargo, and the label printer.
DEMO_TRANSMIT_STATUS = "הועבר ל-Cargo"
DEMO_PRINTER_ID = "demo-label"

# Settings saved before the stages were told apart by the shipping method. A value still at its
# old default moves to the new one; a value an admin chose stays.
STAGES_FIELD = "status_self_pickup"
OLD_DEFAULTS: dict[str, object] = {
    "status_urgent": "מיוחדים דחופים",
    "status_pickup_points": "נקודות איסוף",
    "paid_statuses": [],
}
# Only these stages are told apart from others of their status by a shipping text.
MATCH_FIELDS = {
    Category.PICKUP_POINTS: "match_pickup_points",
    Category.REGULAR: "match_regular",
    Category.SELF_PICKUP: "match_self_pickup",
}
ONE_PURPOSE = "כל סטטוס בקונימבו משמש למטרה אחת בלבד."
PACKING_FIELD = "status_preparing"
# What the settings screen calls the button that reads the store's status names.
LEARN_STATUSES = "למידת הסטטוסים מהחנות"


@dataclass(frozen=True, slots=True)
class Stage:
    """One of the office's lists in Konimbo's admin: the orders in these statuses whose
    shipping method's title holds ``match`` (any, when empty), paid ones only when
    ``paid_only``."""

    category: Category
    statuses: tuple[str, ...]
    match: str = ""
    paid_only: bool = False

    def takes(self, shipping_title: str | None) -> bool:
        return not self.match or normalize(self.match) in normalize(shipping_title or "")


@dataclass(frozen=True, slots=True)
class Listing:
    """One listing the import reads from Konimbo: the orders in a status, only those with a
    payment status when set. ``own`` marks the warehouse's own statuses (packing started, sent
    to Cargo), read only for the orders it is working on."""

    status: str
    payment_status: str | None = None
    own: bool = False


class WarehouseConfig(BaseModel):
    """Everything here is safe to show to any signed-in employee."""

    status_awaiting_inventory: str = Field(min_length=1, max_length=200)
    status_consolidation: str = Field(min_length=1, max_length=200)
    status_urgent: str = Field(min_length=1, max_length=200)
    status_pickup_points: str = Field(min_length=1, max_length=200)
    status_regular: list[str] = Field(min_length=1, max_length=10)
    status_self_pickup: str = Field(min_length=1, max_length=200)
    # A piece of the shipping method's title that marks the stage among the orders of its
    # status (Konimbo's admin search). Empty: every order of the status.
    match_pickup_points: str = Field(default="", max_length=200)
    match_regular: str = Field(default="", max_length=200)
    match_self_pickup: str = Field(default="", max_length=200)
    # The status of an order that is being packed: written to every order of a package when
    # its packing starts, and kept in the warehouse's hands when someone set it by hand. Empty
    # only in settings saved while it was optional, or when the environment says so.
    status_preparing: str = Field(default="", max_length=200)
    # The status whose change makes Konimbo's Cargo integration send the order to Cargo. It
    # may be the awaiting pickup status itself.
    status_transmit: str = Field(default="", max_length=200)
    # When to set it: when packing starts (the label is ready when packing ends), when packing
    # ends, or never (the office keeps doing it).
    transmit_on: Literal["claim", "complete", "off"] = "complete"
    status_awaiting_pickup: str = Field(min_length=1, max_length=200)
    # What a packed order with no courier (self pickup) gets instead: it waits for the
    # customer, not for Cargo. Empty: the awaiting pickup status, as for every order.
    status_awaiting_self_pickup: str = Field(default="", max_length=200)
    # Where a "contact the customer" mark hands the order to customer service in Konimbo, with
    # the address problem in the comment. Empty: the mark only holds the package here.
    status_customer_service: str = Field(default="", max_length=200)
    note_title: str = Field(min_length=1, max_length=200)
    paid_statuses: list[str] = Field(default_factory=list, max_length=20)
    # The stages that take paid orders only: an unpaid order of such a stage is not imported.
    paid_categories: list[Category] = Field(default_factory=list, max_length=len(Category))
    failed_payment_statuses: list[str] = Field(default_factory=list, max_length=20)
    # konimbo: Konimbo's integration creates the shipment; the service finds its number.
    # cargo: the service creates the shipment through Cargo's API itself.
    shipment_source: Literal["konimbo", "cargo"] = "konimbo"
    shipment_number_pattern: str = Field(default=DEFAULT_SHIPMENT_PATTERN, max_length=300)
    shipping_rules: list[ShippingRule] = Field(
        default_factory=lambda: list(DEFAULT_SHIPPING_RULES), max_length=30
    )
    auto_print: bool = False
    require_label_print: bool = True
    label_printer_id: str = Field(default="", max_length=128)
    # Groups that look like orders placed apart on purpose ("כנראה הזמנות נפרדות בכוונה") hold
    # their orders out of the queue until a person decides, as possible duplicates do.
    hold_intentional_multiple: bool = False
    # Packing clips and the package photo (docs/recordings.md). New features, each optional
    # and off until an admin turns it on (Refael, 2026-12-05); both need the media storage.
    recording: bool = False
    package_photo: bool = False
    # With the photo on: finishing an order waits for a confirmed photo, or "no photo" with
    # the packer's reason. Its own switch, off by default; it does nothing while the photo is
    # off.
    package_photo_required: bool = False
    # The confirmed photo is emailed to the customer. Only normal mode sends; safe mode and the
    # mock store keep each email as a test.
    photo_email: bool = False
    photo_email_subject: str = Field(default=DEFAULT_SUBJECT, min_length=1, max_length=200)
    photo_email_body: str = Field(default=DEFAULT_BODY, min_length=1, max_length=3000)
    # How long clips and photos are kept, in days.
    recording_days: int = Field(default=60, ge=1, le=730)
    photo_days: int = Field(default=365, ge=1, le=1825)
    # The most the clips and photos may take, in GB (0: no limit). Past it the oldest clips go.
    media_cap_gb: int = Field(default=0, ge=0, le=100_000)

    @field_validator(
        "status_regular",
        "paid_statuses",
        "paid_categories",
        "failed_payment_statuses",
        mode="before",
    )
    @classmethod
    def split(cls, value: object) -> object:
        return list(split_list(value)) if isinstance(value, str) else value

    @field_validator(
        "status_awaiting_inventory",
        "status_consolidation",
        "status_urgent",
        "status_pickup_points",
        "status_self_pickup",
        "match_pickup_points",
        "match_regular",
        "match_self_pickup",
        # Written to Konimbo as they are: a stray space would be a name the store lacks.
        "status_preparing",
        "status_transmit",
        "status_awaiting_self_pickup",
        "status_customer_service",
    )
    @classmethod
    def trimmed(cls, value: str) -> str:
        return value.strip()

    @field_validator("status_regular", "paid_categories")
    @classmethod
    def unique(cls, value: list[Any]) -> list[Any]:
        return list(dict.fromkeys(_trim(item) for item in value))

    @field_validator("shipment_number_pattern")
    @classmethod
    def pattern(cls, value: str) -> str:
        try:
            compiled = re.compile(value)
        except re.error:
            raise ValueError("תבנית מספר המשלוח אינה ביטוי תקין.") from None
        if compiled.groups < 1:
            raise ValueError("בתבנית מספר המשלוח צריך קבוצה אחת סביב המספר.")
        return value

    @model_validator(mode="after")
    def distinct(self) -> WarehouseConfig:
        categories = self.category_statuses
        if any(not name for name in categories):
            raise ValueError("לכל שלב צריך סטטוס בקונימבו.")
        self._stages_apart()
        names = [*categories, self.status_awaiting_pickup.strip()]
        if not names[-1] or names[-1] in categories:
            raise ValueError(ONE_PURPOSE)
        if self.note_title.strip() in {*names, self.status_preparing, self.status_transmit}:
            raise ValueError(
                "כותרת הערת המחסן לא יכולה להיות סטטוס של הזמנה, אחרת כל הערה תעביר את ההזמנה."
            )
        if self.transmits_at_pickup and self.transmit_on == "claim":
            raise ValueError(
                "כשהסטטוס 'ממתין לאיסוף' הוא גם זה ששולח ל-Cargo, הוא נכתב בסיום האריזה "
                "ולא בתחילתה."
            )
        if self.status_preparing and self.status_preparing in names:
            raise ValueError("סטטוס ההכנה לא יכול להיות סטטוס של שלב או של המתנה לאיסוף.")
        if self.status_transmit and self.status_transmit in categories:
            raise ValueError("הסטטוס ששולח ל-Cargo לא יכול להיות סטטוס של שלב.")
        if self.status_awaiting_self_pickup and self.status_awaiting_self_pickup in {
            *categories,
            self.status_preparing,
            self.status_transmit,
            self.note_title.strip(),
        }:
            raise ValueError(
                "סטטוס ההמתנה לאיסוף עצמי נכתב כשהאריזה הסתיימה: הוא לא יכול להיות סטטוס של שלב, "
                "של אריזה, של משלוח או של הערת מחסן."
            )
        if self.status_customer_service and self.status_customer_service in {
            *names,
            self.status_awaiting_self_pickup,
            self.status_preparing,
            self.status_transmit,
            self.note_title.strip(),
        }:
            raise ValueError(
                "סטטוס שירות הלקוחות צריך להוציא את ההזמנה מהמחסן: הוא לא יכול להיות סטטוס של "
                "שלב, של אריזה, של משלוח או של הערת מחסן."
            )
        if self.photo_email and not self.package_photo:
            raise ValueError("שליחת התמונה ללקוח צריכה את צילום החבילה.")
        return self

    def _stages_apart(self) -> None:
        """Stages that share a status are told apart by their shipping texts: each different,
        and only the last of them may take every order of the status (no text)."""
        sharing: dict[str, list[Stage]] = {}
        for stage in self.stages:
            for status in stage.statuses:
                sharing.setdefault(status, []).append(stage)
        for stages in sharing.values():
            if len(stages) < 2:
                continue
            if any(stage.category not in MATCH_FIELDS for stage in stages):
                raise ValueError(ONE_PURPOSE)
            texts = [normalize(stage.match) for stage in stages]
            if "" in texts[:-1] or len(set(texts)) != len(texts):
                raise ValueError(
                    "שלבים עם אותו סטטוס צריכים טקסט שונה משיטת המשלוח, ורק האחרון מביניהם "
                    "יכול להישאר בלי טקסט."
                )

    @classmethod
    def from_settings(cls, settings: Settings) -> WarehouseConfig:
        try:
            return cls._from(settings, settings.konimbo_status_preparing)
        except ValidationError:
            if "konimbo_status_preparing" in settings.model_fields_set:
                raise
            # The built-in packing status is a name this deployment uses for something else
            # (a stage, say): the service still starts, without one, and the screen warns.
            return cls._from(settings, "")

    @classmethod
    def _from(cls, settings: Settings, status_preparing: str) -> WarehouseConfig:
        demo = settings.mode == "demo"
        return cls(
            status_awaiting_inventory=settings.konimbo_status_awaiting_inventory,
            status_consolidation=settings.konimbo_status_consolidation,
            status_urgent=settings.konimbo_status_urgent,
            status_pickup_points=settings.konimbo_status_pickup_points,
            status_regular=list(split_list(settings.konimbo_status_regular)),
            status_self_pickup=settings.konimbo_status_self_pickup,
            match_pickup_points=settings.konimbo_match_pickup_points,
            match_regular=settings.konimbo_match_regular,
            match_self_pickup=settings.konimbo_match_self_pickup,
            status_preparing=status_preparing,
            status_transmit=settings.konimbo_status_transmit
            or (DEMO_TRANSMIT_STATUS if demo else ""),
            transmit_on=settings.transmit_on,
            status_awaiting_pickup=settings.konimbo_status_awaiting_pickup,
            status_awaiting_self_pickup=settings.konimbo_status_awaiting_self_pickup,
            status_customer_service=settings.konimbo_status_customer_service,
            note_title=settings.konimbo_note_title,
            paid_statuses=list(split_list(settings.konimbo_paid_statuses)),
            paid_categories=[
                Category(item) for item in split_list(settings.konimbo_paid_categories)
            ],
            failed_payment_statuses=list(split_list(settings.konimbo_failed_payment_statuses)),
            shipment_source=settings.shipment_source,
            shipment_number_pattern=settings.shipment_number_pattern,
            shipping_rules=list(settings.shipping_rules),
            auto_print=settings.auto_print,
            require_label_print=settings.require_label_print,
            label_printer_id=settings.label_printer_id or (DEMO_PRINTER_ID if demo else ""),
        )

    # Derived lookups.

    @property
    def stages(self) -> tuple[Stage, ...]:
        """The office's lists in Konimbo's admin, in the order the office works through them."""
        paid = set(self.paid_categories) if self.paid_statuses else set()

        def stage(category: Category, statuses: list[str], match: str = "") -> Stage:
            return Stage(category, tuple(statuses), match, category in paid)

        return (
            stage(Category.AWAITING_INVENTORY, [self.status_awaiting_inventory]),
            stage(Category.CONSOLIDATION, [self.status_consolidation]),
            stage(Category.URGENT, [self.status_urgent]),
            stage(Category.PICKUP_POINTS, [self.status_pickup_points], self.match_pickup_points),
            stage(Category.REGULAR, self.status_regular, self.match_regular),
            stage(Category.SELF_PICKUP, [self.status_self_pickup], self.match_self_pickup),
        )

    @property
    def category_statuses(self) -> tuple[str, ...]:
        """Every status a stage reads, once each, in the stages' order."""
        return tuple(dict.fromkeys(status for stage in self.stages for status in stage.statuses))

    def stage_of(
        self, status: str | None, shipping_title: str | None, payment_status: str | None
    ) -> Category | None:
        """The stage an order is in, as the office's lists would show it: the first stage of
        its status whose shipping text its shipping method holds and, for a stage of paid
        orders only, with a paid status. ``None``: in none of them."""
        for stage in self.stages:
            if status not in stage.statuses or not stage.takes(shipping_title):
                continue
            if stage.paid_only and (payment_status or "") not in self.paid_statuses:
                continue
            return stage.category
        return None

    def unmatched_shipping(self, status: str | None, shipping_title: str | None) -> bool:
        """In a stage's status, but no stage of that status takes its shipping method: an order
        none of the office's lists shows (a shipping method the texts do not name)."""
        stages = [stage for stage in self.stages if status in stage.statuses]
        return bool(stages) and not any(stage.takes(shipping_title) for stage in stages)

    @property
    def listings(self) -> tuple[Listing, ...]:
        """What the import reads: each stage status once (only its paid orders when every stage
        of the status takes paid orders only), then the warehouse's own statuses."""
        result: list[Listing] = []
        for status in self.category_statuses:
            stages = [stage for stage in self.stages if status in stage.statuses]
            if all(stage.paid_only for stage in stages):
                result.extend(Listing(status, paid) for paid in self.paid_statuses)
            else:
                result.append(Listing(status))
        read = set(self.category_statuses)
        for extra in (self.status_preparing, self.status_transmit):
            if extra and extra not in read and extra != self.status_awaiting_pickup:
                read.add(extra)
                result.append(Listing(extra, own=True))
        return tuple(result)

    def pickup_status(self, courier: bool) -> str:
        """The status a packed order gets: waiting for Cargo's courier, or, with no courier
        (self pickup), the status of its own when one is set."""
        if not courier and self.status_awaiting_self_pickup:
            return self.status_awaiting_self_pickup
        return self.status_awaiting_pickup

    @property
    def packed_statuses(self) -> frozenset[str]:
        """Statuses an order gets in Konimbo once its box is packed: waiting for the courier,
        or for the customer at self pickup. The office closes orders from these lists."""
        return frozenset(
            status
            for status in (self.status_awaiting_pickup, self.status_awaiting_self_pickup)
            if status
        )

    def packed_before(self, order: StoreOrder) -> bool:
        """Whether the order's Konimbo history says its box was packed once already. Such an
        order back in a packing list is most likely there by mistake: the office's bulk update
        offers "new order" first, and closing a list with it returns every shipped order to
        the lists (the warehouse's training video, stage 3)."""
        packed = self.packed_statuses
        return any(status.title.strip() in packed for status in order.statuses)

    @property
    def transmits_at_pickup(self) -> bool:
        """The awaiting pickup status is also the one that sends the order to Cargo."""
        return bool(self.status_transmit) and self.status_transmit == self.status_awaiting_pickup

    @property
    def transmit_status(self) -> str | None:
        """The status the service sets to send the order to Cargo, apart from the final one."""
        if not self.status_transmit or self.transmit_on == "off" or self.transmits_at_pickup:
            return None
        return self.status_transmit

    @property
    def transmits_at_claim(self) -> bool:
        """Packing start is also when the order is sent to Cargo, through its Konimbo status:
        the order that carries the shipment then gets that status, not the packing status."""
        return (
            self.shipment_source == "konimbo"
            and self.transmit_on == "claim"
            and self.transmit_status is not None
        )

    @property
    def own_statuses(self) -> frozenset[str]:
        """Statuses the service itself sets while the order is still the warehouse's."""
        return frozenset(
            status
            for status in (self.status_preparing, self.status_transmit)
            if status and status != self.status_awaiting_pickup
        )

    def holds(
        self, status: str | None, shipping_title: str | None, payment_status: str | None
    ) -> bool:
        """Whether an order in Konimbo is the warehouse's to work on: in one of the office's
        stages, or in a status the service itself set while packing it. One the office
        cancelled, or whose payment no longer qualifies for its stage, is not."""
        return (
            self.stage_of(status, shipping_title, payment_status) is not None
            or status in self.own_statuses
        )

    def shipment_numbers(self, text: str) -> list[str]:
        return [match.group(1) for match in re.finditer(self.shipment_number_pattern, text)]

    def shipping_profile(self, category: Category, shipping_title: str | None) -> ShippingProfile:
        title = normalize(shipping_title or "")
        for rule in self.shipping_rules:
            if rule.category is not None and rule.category is not category:
                continue
            if rule.match is not None and normalize(rule.match) not in title:
                continue
            return rule.profile
        return ShippingProfile.EXPRESS


class SettingsWarning(BaseModel):
    """Something in the settings an admin should look at; ``value`` is what ``field`` would
    be set to, when there is one answer."""

    code: str
    text: str
    field: str | None = None
    value: str | None = None


def packing_warnings(
    config: WarehouseConfig, expected: str, known: frozenset[str] | None = None
) -> list[SettingsWarning]:
    """Whether an order that is being packed gets the status the office expects it to have.

    ``known`` holds the status names seen on the store's orders (``None``: not checked, the
    store is not the real one or nothing was read yet); a name that is not among them may be
    spelled differently from Konimbo's, which would then only add a line to the history."""
    found: list[SettingsWarning] = []
    actual = config.status_preparing
    if not actual:
        found.append(
            SettingsWarning(
                code="packing_status_missing",
                text=(
                    "כשהאריזה מתחילה לא נכתב שום סטטוס לקונימבו. הזמנה שנארזת צריכה להיות "
                    f'בסטטוס "{expected}".'
                ),
                field=PACKING_FIELD,
                value=expected,
            )
        )
    elif actual != expected:
        found.append(
            SettingsWarning(
                code="packing_status_differs",
                text=(f'הזמנה שנארזת עוברת בקונימבו לסטטוס "{actual}", ולא לסטטוס "{expected}".'),
                field=PACKING_FIELD,
                value=expected,
            )
        )
    if config.transmits_at_claim and config.transmit_status != expected:
        found.append(
            SettingsWarning(
                code="packing_status_transmit",
                text=(
                    "כשהאריזה מתחילה, הזמנה שנשלחת ב-Cargo עוברת לסטטוס ששולח אותה ל-Cargo "
                    f'("{config.transmit_status}"), ולא לסטטוס "{expected}".'
                ),
            )
        )
    if actual and known is not None and actual not in known:
        found.append(
            SettingsWarning(
                code="packing_status_unseen",
                text=(
                    f'הסטטוס "{actual}" עוד לא נראה באף הזמנה מהחנות. בדקו שהוא כתוב בדיוק '
                    f'כמו בקונימבו, או לחצו על "{LEARN_STATUSES}".'
                ),
            )
        )
    return found


class RuntimeConfig:
    """Reads the warehouse settings once and again whenever an admin saves them.

    Safe mode and normal mode read the same Konimbo and share one of these (and so one stored
    row, in the primary database): what the office sets up while trying things in safe mode is
    what normal mode then works by."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self._lock = threading.Lock()
        self._cached: WarehouseConfig | None = None
        self.defaults = WarehouseConfig.from_settings(settings)

    @property
    def packing_status(self) -> str:
        """The status the office expects an order that is being packed to have."""
        return self.settings.konimbo_status_preparing.strip() or PACKING_STATUS

    def current(self) -> WarehouseConfig:
        with self._lock:
            if self._cached is not None:
                return self._cached
        with self.db.session() as session:
            row = session.get(RuntimeSetting, SETTINGS_KEY)
            stored = dict(row.value) if row is not None else {}
        config = self._read(upgraded(stored, self.defaults))
        with self._lock:
            self._cached = config
        return config

    def _read(self, stored: dict[str, Any]) -> WarehouseConfig:
        """The stored settings over the defaults. Settings saved while the packing status was
        optional hold an empty one, which now takes the default; when that default is a name
        these settings use for something else, they stay as they were saved (the settings
        screen warns) rather than be dropped."""
        base = self.defaults.model_dump()
        without = {key: value for key, value in stored.items() if key != PACKING_FIELD}
        attempts = [stored, {**stored, PACKING_FIELD: ""}]
        if not str(stored.get(PACKING_FIELD, "")).strip():
            attempts.insert(0, without)
        for attempt in attempts:
            try:
                return WarehouseConfig.model_validate({**base, **attempt})
            except ValidationError:
                continue
        # A stored value no longer validates (for example after an upgrade): use defaults.
        return self.defaults

    def forget(self) -> None:
        """The stored row changed underneath (the modes' settings were brought together)."""
        with self._lock:
            self._cached = None

    def update(self, changes: dict[str, Any], *, actor: str, now: datetime) -> WarehouseConfig:
        merged = {**self.current().model_dump(), **changes}
        try:
            config = WarehouseConfig.model_validate(merged)
        except ValidationError as error:
            first = error.errors()[0]
            raise ServiceError("settings_invalid", message=_message(first)) from None
        if PACKING_FIELD in changes and not config.status_preparing:
            # It can be another status, never none: an order being packed would stay where
            # it was, and the office could not tell that the warehouse has it.
            raise ServiceError(
                "settings_invalid",
                message=(
                    "ההגדרות לא נשמרו: צריך סטטוס להזמנה שנארזת "
                    f'(בדרך כלל "{self.packing_status}").'
                ),
            )
        stored = config.model_dump(mode="json")
        with self.db.session(write=True) as session:
            row = session.get(RuntimeSetting, SETTINGS_KEY, with_for_update=True)
            if row is None:
                session.add(
                    RuntimeSetting(key=SETTINGS_KEY, value=stored, updated_at=now, updated_by=actor)
                )
            else:
                row.value = stored
                row.updated_at = now
                row.updated_by = actor
        with self._lock:
            self._cached = config
        return config

    def updated(self) -> tuple[datetime, str] | None:
        with self.db.session() as session:
            row = session.scalars(
                select(RuntimeSetting).where(RuntimeSetting.key == SETTINGS_KEY)
            ).one_or_none()
            return (row.updated_at, row.updated_by) if row is not None else None


def upgraded(stored: dict[str, Any], defaults: WarehouseConfig) -> dict[str, Any]:
    """Settings saved before the stages were told apart by the shipping method, brought up to
    date: a value still at its old default takes the new one, and a stage whose status no other
    stage shares keeps taking every order of it (no shipping text), as it did."""
    if stored and stored.get("shipment_number_pattern") == OLD_SHIPMENT_PATTERN:
        # Saved with the old default, which missed a number written before "CARGO SHIPMENT".
        stored = {**stored, "shipment_number_pattern": defaults.shipment_number_pattern}
    if not stored or STAGES_FIELD in stored or "status_regular" not in stored:
        # Nothing saved, saved with the stages, or a few values only (never a whole set of
        # settings from before the stages, which always named the regular statuses).
        return stored
    result = dict(stored)
    for key, old in OLD_DEFAULTS.items():
        if result.get(key) == old:
            result[key] = getattr(defaults, key)
    merged = {**defaults.model_dump(), **result}
    statuses: dict[Category, list[str]] = {
        Category.AWAITING_INVENTORY: [merged["status_awaiting_inventory"]],
        Category.CONSOLIDATION: [merged["status_consolidation"]],
        Category.URGENT: [merged["status_urgent"]],
        Category.PICKUP_POINTS: [merged["status_pickup_points"]],
        Category.REGULAR: list(merged["status_regular"]),
        Category.SELF_PICKUP: [merged["status_self_pickup"]],
    }
    for category, field in MATCH_FIELDS.items():
        others = {
            status for other, names in statuses.items() if other is not category for status in names
        }
        if not others.intersection(statuses[category]):
            result[field] = ""
    return result


def _trim(item: Any) -> Any:
    # A stage (a string enum) stays itself.
    return item if isinstance(item, Category) or not isinstance(item, str) else item.strip()


def _message(error: Any) -> str:
    text = str(error.get("msg", ""))
    if text.startswith("Value error, "):
        text = text.removeprefix("Value error, ")
    return f"ההגדרות לא נשמרו: {text}"
