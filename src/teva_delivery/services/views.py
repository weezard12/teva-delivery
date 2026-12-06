"""Read models the API returns. They hold what the packing screen shows and nothing more:
the customer's name but never their phone, email or the Cargo label link. The shipping
address appears only with what its check found or a person decided (``AddressView``), so the
person deciding sees what they decide on."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..domain.enums import (
    AddressDecision,
    AddressLevel,
    Category,
    FulfillmentState,
    JobState,
    LineStatus,
    NoteKind,
    NoteSource,
    PhotoState,
    PrintMode,
    PrintState,
    ShipmentState,
    ShippingProfile,
)
from .warehouse_config import SettingsWarning


class AddressFinding(BaseModel):
    code: str
    level: AddressLevel
    message: str


class AddressView(BaseModel):
    """One order's shipping address check and what a person decided about it."""

    order_id: str
    # The address as the customer wrote it; only when something was found or decided.
    text: str | None
    # ``None``: not checked yet.
    level: AddressLevel | None
    findings: list[AddressFinding] = Field(default_factory=list)
    # What the check read: the city by its official name, the street (its official name when
    # the street lists know it) and the house number.
    city: str | None = None
    street: str | None = None
    number: str | None = None
    # Whether the street was compared with the official street lists.
    street_checked: bool = False
    decision: AddressDecision | None = None
    decided_by: str | None = None
    decided_at: datetime | None = None
    note: str | None = None
    # The address (or phone) changed in Konimbo after the decision.
    changed_since_decision: bool = False
    # It was marked right, then changed in Konimbo: the new address waits for a look.
    approval_outdated: bool = False
    # A person should look: a problem nobody decided on, or a customer to contact.
    attention: bool = False
    # "Contact the customer" handed the order to customer service in Konimbo: the status it was
    # moved to (in safe mode the write is kept as a test).
    handed_to: str | None = None
    # Customer service moved the order back from this status, which took the mark off.
    returned_from: str | None = None


class LineView(BaseModel):
    id: int
    order_id: str
    title: str
    sku: str | None
    image_url: str | None
    kind: str
    required: int
    confirmed: int
    remaining: int
    missing: int
    missing_reason: str | None
    status: LineStatus
    removed: bool
    aliases: list[str] = Field(default_factory=list)


class NoteView(BaseModel):
    id: int
    order_id: str | None
    source: NoteSource
    kind: NoteKind
    text: str
    requires_confirmation: bool
    confirmed: bool
    confirmed_at: datetime | None


class OrderSummary(BaseModel):
    id: str
    customer_name: str | None
    payment_status: str | None
    payment_ok: bool | None
    shipping_title: str | None
    status_title: str | None
    created_at: datetime


class StepView(BaseModel):
    """One completion step: the shipment, the label, the store status."""

    key: Literal["shipment", "label", "store_status"]
    state: Literal[
        "done", "pending", "running", "waiting", "failed", "uncertain", "blocked", "skipped"
    ]
    code: str | None = None
    message: str | None = None
    dry_run: bool = False


class ShipmentView(BaseModel):
    id: int
    state: ShipmentState
    external_id: str | None
    box: bool
    status_code: int | None
    status_text: str | None
    line_text: str | None
    error_code: str | None
    error_message: str | None
    label_ready: bool
    created_at: datetime


class PrintView(BaseModel):
    id: int
    mode: PrintMode
    state: PrintState
    printer_id: str
    printer_job_id: str | None
    warning: str | None
    error_code: str | None
    created_at: datetime


class JobView(BaseModel):
    id: int
    kind: str
    state: JobState
    order_id: str | None
    attempts: int
    last_error: str | None
    last_error_message: str | None
    dry_run: bool
    purpose: str | None
    created_at: datetime
    updated_at: datetime
    retryable: bool


class Progress(BaseModel):
    units_confirmed: int
    units_required: int
    lines_confirmed: int
    lines_total: int
    notes_open: int
    lines_missing: int
    complete: bool


class Holder(BaseModel):
    actor: str
    mine: bool
    lease_until: datetime | None


class ClarificationView(BaseModel):
    question: str
    candidates: list[int]


class PhotoView(BaseModel):
    """A package photo, or the packer's reason for none. The image is fetched by its ID."""

    id: str
    state: PhotoState
    actor: str
    taken_at: datetime
    confirmed_at: datetime | None
    reason: str | None
    # The image is kept (a skipped photo has none, and old ones are deleted by retention).
    has_image: bool


class PhotoStep(BaseModel):
    """The photo at the end of packing, as the packing screen shows it."""

    # The photo is on in the settings and the media storage is configured.
    enabled: bool
    # Finishing waits for a confirmed photo or a reason for none.
    required: bool
    # A photo was confirmed, or skipped with a reason, since the package was last reopened.
    done: bool
    draft: PhotoView | None
    confirmed: PhotoView | None
    skipped: PhotoView | None
    # When the order is marked packed, the confirmed photo is emailed to the customer.
    emails: bool


class FulfillmentView(BaseModel):
    id: int
    version: int
    state: FulfillmentState
    category: Category
    category_label: str
    urgent: bool
    shipping_profile: ShippingProfile
    review_reason: str | None
    skip_reason: str | None
    upstream_warning: str | None
    orders: list[OrderSummary]
    lines: list[LineView]
    notes: list[NoteView]
    progress: Progress
    holder: Holder | None
    editable: bool
    shipment: ShipmentView | None
    prints: list[PrintView]
    steps: list[StepView]
    jobs: list[JobView]
    clarification: ClarificationView | None
    queued_at: datetime
    packed_at: datetime | None
    completed_at: datetime | None
    # Whether the screen should print the label now (automatic printing is on and due).
    auto_print_due: bool
    # Each order's shipping address check (home deliveries; others are "skipped").
    addresses: list[AddressView] = Field(default_factory=list)
    # The package photo step; ``None`` while the photo is off.
    photo: PhotoStep | None = None
    # Whether the packing screen should film this package now (recording is on and the
    # storage is configured): the screen still asks for the camera itself.
    recording: bool = False


class QueueItem(BaseModel):
    id: int
    state: FulfillmentState
    category: Category
    urgent: bool
    order_ids: list[str]
    customer_name: str | None
    lines: int
    units: int
    progress: Progress
    holder: Holder | None
    queued_at: datetime
    review_reason: str | None
    skip_reason: str | None
    problem: str | None
    # Normal mode on trial: this package is not the trial's, so it cannot be opened now.
    locked: bool = False
    # The orders whose address check found something or that a person decided on.
    addresses: list[AddressView] = Field(default_factory=list)


class QueueCount(BaseModel):
    category: Category
    label: str
    ready: int
    in_progress: int


class KonimboStageCount(BaseModel):
    category: Category
    label: str
    orders: int


class KonimboQueueCounts(BaseModel):
    counted_at: datetime
    total: int
    stages: list[KonimboStageCount]


class ImportState(BaseModel):
    """Whether the queue holds everything the store's listings do.

    Not when the last import could not read all of them (the request budget ran out, the
    store did not answer), or when none has finished in this database yet: the queue then
    shows what was read so far, and the screen says so."""

    complete: bool
    # Why not: the last import's error code, or "import_pending" before the first one ends.
    code: str | None = None
    message: str | None = None
    # When the last import that read everything began.
    complete_at: datetime | None = None


class QueueView(BaseModel):
    counts: list[QueueCount]
    awaiting_inventory: int
    # Packages to check for another reason (payment); not those a duplicate group holds.
    review: int
    # Packages a duplicate group holds until a person decides: listed with their group
    # (GET /duplicates), never among the items.
    held_duplicates: int = 0
    total: int
    konimbo: KonimboQueueCounts | None = None
    # ``None``: this store is not imported from (no store is connected).
    import_state: ImportState | None = None
    # Packages whose address a person should look at (a problem nobody decided on, or a
    # customer to contact), in the whole queue.
    address_attention: int = 0
    items: list[QueueItem]


class Position(BaseModel):
    """Where the employee is: this order's place among the ones they can still reach."""

    index: int
    total: int
    remaining_in_queue: int
    can_go_back: bool
    batch: bool
    category: Category | None


class WorkView(BaseModel):
    fulfillment: FulfillmentView | None
    position: Position


class ActionResult(BaseModel):
    ok: bool
    action: str
    code: str | None = None
    message: str
    speech: str
    data: dict[str, Any] = Field(default_factory=dict)
    fulfillment: FulfillmentView | None = None
    # Navigation actions move the employee to another order.
    navigated_to: int | None = None


class VoiceResult(BaseModel):
    utterance_id: str
    transcript: str
    outcome: Literal[
        "executed", "ignored", "clarify", "failed", "duplicate", "low_confidence", "help", "confirm"
    ]
    speech: str
    interpreter: Literal["rules", "ai", "none"]
    results: list[ActionResult]
    fulfillment: FulfillmentView | None = None
    navigated_to: int | None = None


class DuplicateOrderView(BaseModel):
    id: str
    fulfillment_id: int | None
    state: FulfillmentState | None
    customer_name: str | None
    created_at: datetime
    payment_status: str | None
    total_price: str | None
    items: list[str]
    masked_phone: str | None
    masked_email: str | None
    suspect: bool
    # A trial of normal mode is on and this order is not part of it.
    locked: bool = False


class DuplicateReviewView(BaseModel):
    id: int
    kind: str
    status: str
    blocking: bool
    reasons: list[str]
    orders: list[DuplicateOrderView]
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None


class AliasView(BaseModel):
    id: int
    item_key: str
    alias: str
    created_at: datetime


class SyncRunView(BaseModel):
    kind: str
    started_at: datetime
    finished_at: datetime | None
    outcome: str
    error: str | None
    # The Hebrew text of ``error``, for the screen.
    error_message: str | None = None
    counts: dict[str, Any]


class SyncView(BaseModel):
    runs: list[SyncRunView]
    failed_jobs: list[JobView]
    uncertain_jobs: list[JobView]
    pending_jobs: int
    konimbo_requests_left: int | None


class StockVariantView(BaseModel):
    code: str
    title: str | None
    free: int | None
    needed: int
    sold_out: bool


class StockProductView(BaseModel):
    """One product on the stock screen: the store's stock, and what open orders still need."""

    item_id: str | None
    title: str
    code: str | None
    image_url: str | None
    # The store's stock (simple stock): what is left to sell, with every order already taken
    # off. None: the store keeps no number for it, or it was not read (``in_catalog`` False).
    quantity: int | None
    variants: list[StockVariantView]
    in_catalog: bool
    visible: bool | None
    # Units the open orders still need from the shelf (ordered, not yet in a box). Konimbo
    # took them off ``quantity`` when the orders were placed.
    needed: int
    orders: int
    awaiting_orders: int
    # Units packers reported missing.
    reported_missing: int
    # The stock is at zero or below: of the product, or of one of its variants.
    sold_out: bool


class StockReadView(BaseModel):
    """How far the reading of the store's catalog has come."""

    started_at: datetime | None
    completed_at: datetime | None
    in_progress: bool
    products_read: int
    total: int | None
    last_run: SyncRunView | None


class StockView(BaseModel):
    can_read: bool
    read: StockReadView
    products: list[StockProductView]
    products_sold_out: int
    awaiting_orders: int


class MediaInfo(BaseModel):
    """What the packing screen needs to film and photograph, and what the settings screen
    warns about. ``storage``: the media storage is configured; ``mail``: a mail provider is."""

    storage: bool
    recording: bool
    photo: bool
    photo_required: bool
    photo_email: bool
    mail: bool
    # The customer email is sent from this mode (normal mode writing, or the demo store).
    mail_sends: bool
    piece_seconds: int
    idle_minutes: int
    max_piece_bytes: int
    max_photo_bytes: int


class Readiness(BaseModel):
    ready: bool
    missing: list[str]
    writes: bool | None = None
    # Why a service is not in use, when nothing is missing: "mock_store" or "safe_store" (the
    # mock store and safe mode never reach Cargo or the label printer), or why a store did not
    # start: "database_unavailable".
    note: str | None = None


class MockResetView(BaseModel):
    """What a reset of the mock store made, and the import that followed it."""

    orders: int
    first: str | None
    last: str | None
    # Orders of the old set the mock mode's database forgot.
    forgotten: int
    # None when the screens serve another mode: the mock imports when it is chosen.
    sync: SyncRunView | None = None


class StoreChoice(BaseModel):
    """One of the modes an admin chooses between on the settings screen."""

    store: Literal["mock", "safe", "konimbo"]
    # Whether it can be chosen now; if not, the settings the server lacks for it.
    available: bool
    active: bool
    missing: list[str]
    # Why it is not running although configured: "database_unavailable".
    note: str | None = None
    # Normal mode: writes recorded earlier that still wait in its database. They are sent
    # when normal mode is chosen for every order (each checked against the order first).
    waiting_writes: int = 0
    # The status this mode gives an order when its packing starts ("" when it gives none or
    # is not running), and what an admin should know about it before choosing the mode.
    packing_status: str = ""
    warnings: list[SettingsWarning] = Field(default_factory=list)


class TrialOrder(BaseModel):
    """One order of a trial, and where it stands once it was imported."""

    id: str
    fulfillment_id: int | None = None
    state: FulfillmentState | None = None


class TrialView(BaseModel):
    """Normal mode on trial: the only orders that can be opened and written to."""

    orders: list[TrialOrder]
    # Every order found in this Konimbo status joins the trial. ``None``: only those named.
    status: str | None = None


class InfoView(BaseModel):
    mode: Literal["demo", "live"]
    version: str
    timezone: str
    # The store the screens serve now: the demo store, or one of the three modes of live mode:
    # the mock Konimbo store (invented orders), safe mode (the real Konimbo, read only) or
    # normal mode, "konimbo" (the real Konimbo with writes, each confirmed first).
    store: Literal["demo", "konimbo", "safe", "mock"] = "konimbo"
    # Konimbo (normal mode, or the demo store), safe mode and the mock store, when they run.
    konimbo: Readiness
    konimbo_safe: Readiness | None = None
    konimbo_mock: Readiness | None = None
    # An admin can switch the screens between the modes in ``stores``.
    store_switch: bool = False
    stores: list[StoreChoice] = Field(default_factory=list)
    # The store served now asks a person before each write (normal mode).
    confirm_store_writes: bool = False
    # Normal mode is on trial: only these orders can be worked on; the rest are locked.
    trial: TrialView | None = None
    cargo: Readiness
    printer: Readiness
    speech: Readiness
    ai: Readiness
    auto_print: bool
    require_label_print: bool
    label_printer_id: str | None
    categories: dict[str, str]
    statuses: dict[str, str]
    voice_examples: list[str]
    # The service reads what the open microphone hears (``hands_free`` on the voice requests). A
    # screen newer than the service must not offer it: the service would read it as asked for.
    voice_hands_free: bool = True
    # Packing clips and the package photo (docs/recordings.md).
    media: MediaInfo | None = None
