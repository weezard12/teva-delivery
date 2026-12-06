"""The review of packing clips and package photos ("תיעוד אריזה", admins only).

A customer says something is missing: the admin finds the package by its order number, the
customer's name, the day or the packer, and sees its clips next to what the order held and
when each product was marked, its photo and whether the email went out. Safe mode and normal
mode read the same Konimbo, so a search covers both (each mode keeps its own database); the mock
store's practice packages are searched only when asked for.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, selectinload

from ..core.config import StoreKind
from ..domain.enums import (
    ClipState,
    EventKind,
    FulfillmentState,
    JobKind,
    JobState,
    NoteKind,
    NoteSource,
    PhotoState,
)
from ..domain.errors import message_for
from ..persistence.models import (
    Fulfillment,
    Job,
    Line,
    Order,
    PackagePhoto,
    PackingEvent,
    Product,
    Recording,
    RecordingOrder,
)
from .context import Context
from .media_worker import used
from .photo_step import photo_view
from .presenter import product_image_url
from .recordings import clip_view
from .records import get_fulfillment
from .views import NoteView, PhotoView

PAGE = 50
KEPT_PHOTOS = (PhotoState.CONFIRMED, PhotoState.SKIPPED)
# What the review's timeline shows of a package's event log.
TIMELINE = (
    EventKind.CLAIMED,
    EventKind.RELEASED,
    EventKind.LINE_CONFIRMED,
    EventKind.LINE_UNCONFIRMED,
    EventKind.NOTE_CONFIRMED,
    EventKind.NOTE_UNCONFIRMED,
    EventKind.MISSING_REPORTED,
    EventKind.MISSING_CLEARED,
    EventKind.PAUSED,
    EventKind.SKIPPED,
    EventKind.COMPLETED,
    EventKind.REOPENED,
    EventKind.PHOTO_CONFIRMED,
    EventKind.PHOTO_SKIPPED,
)


class MediaPackage(BaseModel):
    store: StoreKind
    fulfillment_id: int
    order_ids: list[str]
    customer_name: str | None
    state: FulfillmentState
    packed_at: datetime | None
    packed_by: str | None
    # The latest clip or photo of the package.
    last_at: datetime
    clips: int
    clip_seconds: int
    # Clips whose video is not complete (the screen went quiet, or pieces were lost).
    partial_clips: int
    photo: PhotoState | None
    email: JobState | None


class MediaSearch(BaseModel):
    entries: list[MediaPackage]
    stores: list[StoreKind]
    # More packages match than are listed: narrow the search.
    more: bool


class MediaLine(BaseModel):
    id: int
    order_id: str
    title: str
    sku: str | None
    image_url: str | None
    required: int
    confirmed: int
    missing: int
    missing_reason: str | None
    removed: bool


class MediaEvent(BaseModel):
    id: int
    at: datetime
    actor: str
    kind: str
    source: str
    line_id: int | None
    note_id: int | None
    quantity: int | None
    reason: str | None
    reverted: bool
    product: str | None


class MediaEmail(BaseModel):
    order_id: str | None
    state: JobState
    dry_run: bool
    # The address, masked ("c•••@example.com"), once it was sent.
    to: str | None
    error: str | None
    error_message: str | None
    created_at: datetime
    finished_at: datetime | None


class MediaOrder(BaseModel):
    id: str
    customer_name: str | None
    has_email: bool


class ClipSummary(BaseModel):
    id: str
    state: ClipState
    actor: str
    station: str | None
    mime: str
    started_at: datetime
    ended_at: datetime | None
    end_reason: str | None
    duration_ms: int | None
    bytes: int
    seekable: bool
    has_poster: bool
    error_code: str | None
    order_ids: list[str]


class MediaPackageDetail(BaseModel):
    store: StoreKind
    fulfillment_id: int
    state: FulfillmentState
    orders: list[MediaOrder]
    packed_at: datetime | None
    packed_by: str | None
    lines: list[MediaLine]
    notes: list[NoteView]
    events: list[MediaEvent]
    clips: list[ClipSummary]
    photos: list[PhotoView]
    emails: list[MediaEmail]


class StoreUsage(BaseModel):
    store: StoreKind
    bytes: int
    clips: int
    photos: int
    oldest_clip_at: datetime | None


class MediaUsage(BaseModel):
    stores: list[StoreUsage]
    total_bytes: int
    cap_gb: int
    recording_days: int
    photo_days: int


@dataclass(slots=True)
class _Stats:
    last: datetime
    clips: int
    seconds: int
    partial: int


def search_contexts(
    active: Context, others: Sequence[Context], store: StoreKind | None
) -> list[Context]:
    """Where a search looks: the mode asked for, else safe and normal mode (and the active
    store, whichever it is)."""
    every = [active, *[context for context in others if context is not active]]
    if store is not None:
        return [context for context in every if context.store_kind == store]
    if active.store_kind == "mock":
        return [active]
    return [context for context in every if context.store_kind != "mock"]


def search(
    contexts: Sequence[Context],
    *,
    order_id: str | None = None,
    customer: str | None = None,
    packer: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> MediaSearch:
    entries: list[MediaPackage] = []
    more = False
    for context in contexts:
        found, truncated = _search_one(
            context, order_id=order_id, customer=customer, packer=packer, since=since, until=until
        )
        entries += found
        more = more or truncated
    entries.sort(key=lambda entry: entry.last_at, reverse=True)
    if len(entries) > PAGE:
        entries = entries[:PAGE]
        more = True
    return MediaSearch(
        entries=entries, stores=[context.store_kind for context in contexts], more=more
    )


def _search_one(
    context: Context,
    *,
    order_id: str | None,
    customer: str | None,
    packer: str | None,
    since: datetime | None,
    until: datetime | None,
) -> tuple[list[MediaPackage], bool]:
    with context.db.session() as session:
        packages: set[int] | None = None
        if order_id is not None:
            by_order = set(
                session.scalars(
                    select(Recording.fulfillment_id).where(
                        Recording.id.in_(
                            select(RecordingOrder.recording_id).where(
                                RecordingOrder.order_id == order_id
                            )
                        )
                    )
                )
            )
            by_order |= {
                value
                for value in session.scalars(
                    select(Order.fulfillment_id).where(Order.id == order_id)
                )
                if value is not None
            }
            by_order |= set(
                session.scalars(
                    select(Fulfillment.id).where(Fulfillment.primary_order_id == order_id)
                )
            )
            packages = by_order
        if customer:
            pattern = f"%{customer.strip().lower()}%"
            by_name = {
                value
                for value in session.scalars(
                    select(Order.fulfillment_id).where(
                        func.lower(Order.customer_name).like(pattern)
                    )
                )
                if value is not None
            }
            packages = by_name if packages is None else packages & by_name
        if packages is not None and not packages:
            return [], False

        clips = select(
            Recording.fulfillment_id,
            func.max(Recording.started_at),
            func.count(Recording.id),
            func.coalesce(func.sum(Recording.duration_ms), 0),
            func.sum(case((Recording.state == ClipState.PARTIAL, 1), else_=0)),
        ).where(Recording.state.not_in([ClipState.DELETED, ClipState.EMPTY]))
        photos = select(PackagePhoto.fulfillment_id, func.max(PackagePhoto.taken_at)).where(
            PackagePhoto.state.in_(list(KEPT_PHOTOS))
        )
        if packages is not None:
            clips = clips.where(Recording.fulfillment_id.in_(packages))
            photos = photos.where(PackagePhoto.fulfillment_id.in_(packages))
        if packer:
            clips = clips.where(Recording.actor == packer)
            photos = photos.where(PackagePhoto.actor == packer)
        if since is not None:
            clips = clips.where(Recording.started_at >= since)
            photos = photos.where(PackagePhoto.taken_at >= since)
        if until is not None:
            clips = clips.where(Recording.started_at < until)
            photos = photos.where(PackagePhoto.taken_at < until)
        stats: dict[int, _Stats] = {}
        clip_rows = session.execute(
            clips.group_by(Recording.fulfillment_id)
            .order_by(func.max(Recording.started_at).desc())
            .limit(PAGE + 1)
        ).all()
        for fulfillment_id, last, count, duration, partial in clip_rows:
            stats[fulfillment_id] = _Stats(
                last, int(count), int(duration or 0) // 1000, int(partial or 0)
            )
        photo_rows = session.execute(
            photos.group_by(PackagePhoto.fulfillment_id)
            .order_by(func.max(PackagePhoto.taken_at).desc())
            .limit(PAGE + 1)
        ).all()
        for fulfillment_id, last in photo_rows:
            known = stats.get(fulfillment_id)
            if known is None:
                stats[fulfillment_id] = _Stats(last, 0, 0, 0)
            elif last > known.last:
                known.last = last
        truncated = len(clip_rows) > PAGE or len(photo_rows) > PAGE
        if not stats:
            return [], False
        rows = session.scalars(
            select(Fulfillment)
            .options(selectinload(Fulfillment.orders))
            .where(Fulfillment.id.in_(list(stats)))
        ).all()
        decided = _photo_states(session, [row.id for row in rows])
        emails = _email_states(session, [row.id for row in rows])
        found = []
        for row in rows:
            found_stats = stats[row.id]
            orders = sorted(row.orders, key=lambda order: order.id != row.primary_order_id)
            found.append(
                MediaPackage(
                    store=context.store_kind,
                    fulfillment_id=row.id,
                    order_ids=sorted({row.primary_order_id, *(order.id for order in row.orders)}),
                    customer_name=orders[0].customer_name if orders else None,
                    state=FulfillmentState(row.state),
                    packed_at=row.packed_at,
                    packed_by=row.packed_by,
                    last_at=found_stats.last,
                    clips=found_stats.clips,
                    clip_seconds=found_stats.seconds,
                    partial_clips=found_stats.partial,
                    photo=decided.get(row.id),
                    email=emails.get(row.id),
                )
            )
        return found, truncated


def _photo_states(session: Session, packages: list[int]) -> dict[int, PhotoState]:
    states: dict[int, PhotoState] = {}
    for fulfillment_id, state in session.execute(
        select(PackagePhoto.fulfillment_id, PackagePhoto.state)
        .where(
            PackagePhoto.fulfillment_id.in_(packages),
            PackagePhoto.state.in_(list(KEPT_PHOTOS)),
        )
        .order_by(PackagePhoto.created_at)
    ):
        # The newest decision wins; a confirmed photo beats a skip.
        if states.get(fulfillment_id) != PhotoState.CONFIRMED or state == PhotoState.CONFIRMED:
            states[fulfillment_id] = PhotoState(state)
    return states


def _email_states(session: Session, packages: list[int]) -> dict[int, JobState]:
    states: dict[int, JobState] = {}
    for fulfillment_id, state in session.execute(
        select(Job.fulfillment_id, Job.state)
        .where(Job.fulfillment_id.in_(packages), Job.kind == JobKind.CUSTOMER_EMAIL)
        .order_by(Job.id)
    ):
        if fulfillment_id is not None:
            states[fulfillment_id] = JobState(state)
    return states


def detail(context: Context, fulfillment_id: int) -> MediaPackageDetail:
    with context.db.session() as session:
        package = get_fulfillment(session, fulfillment_id)
        lines = list(
            session.scalars(
                select(Line).where(Line.fulfillment_id == package.id).order_by(Line.position)
            )
        )
        images: dict[str, str | None] = {}
        item_ids = {line.item_id for line in lines if line.item_id}
        if item_ids and context.settings.product_images:
            images = {
                row.item_id: product_image_url(context, row)
                for row in session.scalars(select(Product).where(Product.item_id.in_(item_ids)))
            }
        titles = {line.id: line.title for line in lines}
        events = session.scalars(
            select(PackingEvent)
            .where(
                PackingEvent.fulfillment_id == package.id,
                PackingEvent.kind.in_(list(TIMELINE)),
            )
            .order_by(PackingEvent.at, PackingEvent.id)
            .limit(2000)
        )
        clips = list(
            session.scalars(
                select(Recording)
                .where(
                    Recording.fulfillment_id == package.id,
                    Recording.state.not_in([ClipState.EMPTY]),
                )
                .order_by(Recording.started_at)
            )
        )
        clip_orders: dict[str, list[str]] = {}
        for recording_id, order in session.execute(
            select(RecordingOrder.recording_id, RecordingOrder.order_id).where(
                RecordingOrder.recording_id.in_([clip.id for clip in clips])
            )
        ):
            clip_orders.setdefault(recording_id, []).append(order)
        photos = session.scalars(
            select(PackagePhoto)
            .where(
                PackagePhoto.fulfillment_id == package.id,
                PackagePhoto.state.in_(list(KEPT_PHOTOS)),
            )
            .order_by(PackagePhoto.taken_at.desc())
        )
        jobs = session.scalars(
            select(Job)
            .where(Job.fulfillment_id == package.id, Job.kind == JobKind.CUSTOMER_EMAIL)
            .order_by(Job.id)
        )
        orders = sorted(package.orders, key=lambda order: order.id != package.primary_order_id)
        return MediaPackageDetail(
            store=context.store_kind,
            fulfillment_id=package.id,
            state=FulfillmentState(package.state),
            orders=[
                MediaOrder(
                    id=order.id, customer_name=order.customer_name, has_email=bool(order.email)
                )
                for order in orders
            ],
            packed_at=package.packed_at,
            packed_by=package.packed_by,
            lines=[
                MediaLine(
                    id=line.id,
                    order_id=line.order_id,
                    title=line.title,
                    sku=line.sku,
                    image_url=images.get(line.item_id) if line.item_id else None,
                    required=line.required,
                    confirmed=line.confirmed,
                    missing=line.missing,
                    missing_reason=line.missing_reason,
                    removed=line.removed,
                )
                for line in lines
            ],
            notes=[
                NoteView(
                    id=note.id,
                    order_id=note.order_id,
                    source=NoteSource(note.source),
                    kind=NoteKind(note.kind),
                    text=note.text,
                    requires_confirmation=note.kind == NoteKind.PACKING,
                    confirmed=note.confirmed_at is not None,
                    confirmed_at=note.confirmed_at,
                )
                for note in package.notes
                if note.text
            ],
            events=[
                MediaEvent(
                    id=event.id,
                    at=event.at,
                    actor=event.actor,
                    kind=event.kind,
                    source=event.source,
                    line_id=event.line_id,
                    note_id=event.note_id,
                    quantity=event.quantity,
                    reason=event.reason,
                    reverted=event.reverted,
                    product=titles.get(event.line_id) if event.line_id else None,
                )
                for event in events
            ],
            clips=[
                ClipSummary(
                    **clip_view(
                        context.store_kind, clip, sorted(clip_orders.get(clip.id, []))
                    ).model_dump(include=set(ClipSummary.model_fields))
                )
                for clip in clips
            ],
            photos=[photo_view(photo) for photo in photos],
            emails=[
                MediaEmail(
                    order_id=job.order_id,
                    state=JobState(job.state),
                    dry_run=job.dry_run,
                    to=(job.result or {}).get("to"),
                    error=job.last_error,
                    error_message=message_for(job.last_error) if job.last_error else None,
                    created_at=job.created_at,
                    finished_at=job.finished_at,
                )
                for job in jobs
            ],
        )


def usage(contexts: Sequence[Context], primary: Context) -> MediaUsage:
    stores: list[StoreUsage] = []
    for context in contexts:
        if context.providers.media is None:
            continue
        with context.db.session() as session:
            clips = session.scalar(
                select(func.count(Recording.id)).where(Recording.state != ClipState.DELETED)
            )
            photos = session.scalar(
                select(func.count(PackagePhoto.id)).where(
                    PackagePhoto.deleted_at.is_(None), PackagePhoto.object_key.is_not(None)
                )
            )
            oldest = session.scalar(
                select(func.min(Recording.started_at)).where(Recording.state != ClipState.DELETED)
            )
        stores.append(
            StoreUsage(
                store=context.store_kind,
                bytes=used(context),
                clips=int(clips or 0),
                photos=int(photos or 0),
                oldest_clip_at=oldest,
            )
        )
    config = primary.config()
    return MediaUsage(
        stores=stores,
        total_bytes=sum(entry.bytes for entry in stores),
        cap_gb=config.media_cap_gb,
        recording_days=config.recording_days,
        photo_days=config.photo_days,
    )
