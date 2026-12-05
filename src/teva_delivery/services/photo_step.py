"""The package photo at the end of packing: what the packing screen shows, and the actions on it.

The screen takes the photo (the service never touches a camera) and uploads it as a draft
(``photos.py``). The packer confirms it, takes another, or says why there is none. A confirmed
photo is kept with the package; when the order is marked packed it is emailed to the customer,
one email per order, ever (``queue_emails``). With "photo required" on, finishing waits for a
confirmed photo or a reason for none; reopening the package sets the photos it had aside
(``on_reopen``), so the next finish needs a new one.

Everything here runs inside the packing action's own transaction (``packing.py``).
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.enums import JobKind, PhotoState
from ..domain.errors import ServiceError
from ..domain.media import valid_email
from ..persistence.models import Fulfillment, Order, PackagePhoto
from .context import Context
from .records import enqueue
from .views import PhotoStep, PhotoView

PURPOSE_PHOTO_EMAIL = "photo_email"
EMAIL_ATTEMPTS = 6
REASON_MAX = 300


def photo_view(photo: PackagePhoto) -> PhotoView:
    return PhotoView(
        id=photo.id,
        state=PhotoState(photo.state),
        actor=photo.actor,
        taken_at=photo.taken_at,
        confirmed_at=photo.confirmed_at,
        reason=photo.reason,
        has_image=photo.object_key is not None and photo.deleted_at is None,
    )


def photos_on(context: Context) -> bool:
    return context.config().package_photo and context.providers.media is not None


def emails_on(context: Context) -> bool:
    config = context.config()
    return photos_on(context) and config.photo_email


def current_photos(session: Session, fulfillment: Fulfillment) -> list[PackagePhoto]:
    """This round's photos (since the package was last reopened), newest first."""
    return list(
        session.scalars(
            select(PackagePhoto)
            .where(
                PackagePhoto.fulfillment_id == fulfillment.id,
                PackagePhoto.superseded_at.is_(None),
            )
            .order_by(PackagePhoto.created_at.desc())
        )
    )


def on_reopen(session: Session, fulfillment: Fulfillment, now: datetime) -> None:
    """The box is open again: what it was photographed as no longer counts, and a draft
    taken before is not the one to confirm."""
    for photo in current_photos(session, fulfillment):
        photo.superseded_at = now
        if photo.state == PhotoState.DRAFT:
            photo.state = PhotoState.DISCARDED
        photo.updated_at = now


def _first(photos: list[PackagePhoto], state: PhotoState) -> PackagePhoto | None:
    return next((photo for photo in photos if photo.state == state), None)


def decided(session: Session, fulfillment: Fulfillment) -> PackagePhoto | None:
    """The confirmed photo of this round, else the reason for none."""
    photos = current_photos(session, fulfillment)
    return _first(photos, PhotoState.CONFIRMED) or _first(photos, PhotoState.SKIPPED)


def step(session: Session, context: Context, fulfillment: Fulfillment) -> PhotoStep | None:
    if not context.config().package_photo:
        return None
    config = context.config()
    photos = current_photos(session, fulfillment)
    confirmed = _first(photos, PhotoState.CONFIRMED)
    skipped = _first(photos, PhotoState.SKIPPED) if confirmed is None else None
    draft = _first(photos, PhotoState.DRAFT) if confirmed is None else None
    enabled = photos_on(context)
    return PhotoStep(
        enabled=enabled,
        required=enabled and config.package_photo_required,
        done=confirmed is not None or skipped is not None,
        draft=photo_view(draft) if draft is not None else None,
        confirmed=photo_view(confirmed) if confirmed is not None else None,
        skipped=photo_view(skipped) if skipped is not None else None,
        emails=enabled and config.photo_email,
    )


def require_photo(session: Session, context: Context, fulfillment: Fulfillment) -> None:
    """Finishing waits for the photo when the photo and "photo required" are both on."""
    config = context.config()
    if not (photos_on(context) and config.package_photo_required):
        return
    if decided(session, fulfillment) is None:
        raise ServiceError("photo_required")


def check_takeable(session: Session, context: Context, fulfillment: Fulfillment) -> None:
    if not context.config().package_photo:
        raise ServiceError("photos_off")
    if context.providers.media is None:
        raise ServiceError("storage_not_configured")
    if _first(current_photos(session, fulfillment), PhotoState.CONFIRMED) is not None:
        # The confirmed one may already be on its way to the customer.
        raise ServiceError("photo_decided")


def confirm(
    session: Session,
    context: Context,
    fulfillment: Fulfillment,
    photo_id: str | None,
    now: datetime,
) -> PackagePhoto:
    """The draft becomes the package's photo. Without an ID: the newest draft."""
    if not context.config().package_photo:
        raise ServiceError("photos_off")
    photos = current_photos(session, fulfillment)
    if _first(photos, PhotoState.CONFIRMED) is not None:
        raise ServiceError("photo_decided")
    drafts = [photo for photo in photos if photo.state == PhotoState.DRAFT]
    if photo_id is not None:
        chosen = next((photo for photo in drafts if photo.id == photo_id), None)
    else:
        chosen = drafts[0] if drafts else None
    if chosen is None or chosen.object_key is None or chosen.deleted_at is not None:
        raise ServiceError("photo_missing")
    chosen.state = PhotoState.CONFIRMED
    chosen.confirmed_at = now
    chosen.updated_at = now
    for other in drafts:
        if other is not chosen:
            other.state = PhotoState.DISCARDED
            other.updated_at = now
    return chosen


def skip(
    session: Session,
    context: Context,
    fulfillment: Fulfillment,
    actor: str,
    reason: str | None,
    photo_id: str,
    now: datetime,
) -> PackagePhoto:
    text = " ".join((reason or "").split())[:REASON_MAX]
    if not text:
        raise ServiceError("photo_reason_required")
    if not context.config().package_photo:
        raise ServiceError("photos_off")
    photos = current_photos(session, fulfillment)
    if _first(photos, PhotoState.CONFIRMED) is not None:
        raise ServiceError("photo_decided")
    for draft in photos:
        if draft.state == PhotoState.DRAFT:
            draft.state = PhotoState.DISCARDED
            draft.updated_at = now
    skipped = PackagePhoto(
        id=photo_id,
        fulfillment_id=fulfillment.id,
        actor=actor,
        state=PhotoState.SKIPPED,
        reason=text,
        bytes=0,
        taken_at=now,
        created_at=now,
        updated_at=now,
    )
    session.add(skipped)
    session.flush()
    return skipped


def queue_emails(session: Session, context: Context, fulfillment: Fulfillment) -> int:
    """At packing's end: the confirmed photo goes to each order's customer, once per order.

    The address is read when the email is sent, from the order as it is then. Safe mode and the
    mock store record each email without sending it, and so does normal mode while its Konimbo
    writes are only recorded. During a trial only the trial's orders get one."""
    if not emails_on(context):
        return 0
    photo = decided(session, fulfillment)
    if photo is None or photo.state != PhotoState.CONFIRMED:
        return 0
    dry_run = context.store_kind in ("safe", "mock") or context.store_dry_run
    now = context.now()
    queued = 0
    orders = session.scalars(
        select(Order).where(Order.fulfillment_id == fulfillment.id).order_by(Order.id)
    )
    for order in orders:
        if not context.in_trial([order.id]):
            continue
        if not valid_email(order.email or ""):
            # Nothing to send; the package's page says the order has no address.
            continue
        enqueue(
            session,
            JobKind.CUSTOMER_EMAIL,
            f"email:photo:{order.id}",
            {"purpose": PURPOSE_PHOTO_EMAIL, "photo_id": photo.id},
            now=now,
            max_attempts=EMAIL_ATTEMPTS,
            fulfillment_id=fulfillment.id,
            order_id=order.id,
            dry_run=dry_run,
        )
        queued += 1
    return queued
