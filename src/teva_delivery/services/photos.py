"""Package photos: the upload from the packing screen, the image, and the customer's email.

The screen uploads what its camera took as a draft; the packer confirms one (``photo_step``).
The image goes to storage before its row is written, so a row always has its image. The
customer email is an outbox job (``JobKind.CUSTOMER_EMAIL``) written when the order is marked
packed: it reads the order's address when it runs, is marked as sent before it is handed to
the mail provider, and is never sent again by itself once it may have left.
"""

import logging
from datetime import timedelta

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.enums import FulfillmentState, JobState, PhotoState
from ..domain.errors import ProviderError, ServiceError
from ..domain.identity import Principal
from ..domain.media import (
    MAX_PHOTO_BYTES,
    PHOTO_CID,
    EmailProduct,
    is_jpeg,
    mask_email,
    media_id,
    new_id,
    package_email,
    photo_key,
    valid_email,
)
from ..domain.ports import MailAttachment, MailMessage, ObjectStore
from ..persistence.models import Job, Line, Order, PackagePhoto
from .context import Context
from .jobs import backoff, finish, retry_later
from .packing import Packing
from .photo_step import check_takeable, photo_view
from .presenter import Presenter
from .records import audit, changed, get_fulfillment
from .views import FulfillmentView, PhotoView

logger = logging.getLogger("teva_delivery.photos")

# An order reopened after its photo was confirmed: the email waits this long to be packed again.
WAIT_FOR_PACKED = timedelta(days=7)


class PhotoTaken(BaseModel):
    photo: PhotoView
    fulfillment: FulfillmentView


def read_all(storage: ObjectStore, key: str) -> bytes:
    stored = storage.get(key)
    try:
        return b"".join(stored.chunks)
    finally:
        if stored.close is not None:
            stored.close()


class Photos:
    def __init__(self, context: Context, packing: Packing, presenter: Presenter) -> None:
        self.context = context
        self.packing = packing
        self.presenter = presenter

    @property
    def storage(self) -> ObjectStore:
        media = self.context.providers.media
        if media is None:
            raise ServiceError("storage_not_configured")
        return media

    def upload(self, actor: Principal, fulfillment_id: int, data: bytes) -> PhotoTaken:
        """A photo the packer took: a draft until it is confirmed. The previous draft goes."""
        if len(data) > MAX_PHOTO_BYTES:
            raise ServiceError("photo_too_large")
        if not is_jpeg(data):
            raise ServiceError("photo_invalid")
        context = self.context
        with context.db.session() as session:
            fulfillment = get_fulfillment(session, fulfillment_id)
            self.packing.check_holder(fulfillment, actor)
            check_takeable(session, context, fulfillment)
        now = context.now()
        photo_id = new_id()
        key = photo_key(context.store_kind, photo_id, now)
        try:
            self.storage.put(key, data, content_type="image/jpeg")
        except ProviderError as error:
            raise ServiceError("storage_unavailable") from error
        try:
            with context.db.session(write=True) as session:
                fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
                self.packing.check_holder(fulfillment, actor)
                check_takeable(session, context, fulfillment)
                for draft in session.scalars(
                    select(PackagePhoto).where(
                        PackagePhoto.fulfillment_id == fulfillment.id,
                        PackagePhoto.state == PhotoState.DRAFT,
                    )
                ):
                    # Taken again: the media worker deletes the old image.
                    draft.state = PhotoState.DISCARDED
                    draft.updated_at = now
                photo = PackagePhoto(
                    id=photo_id,
                    fulfillment_id=fulfillment.id,
                    actor=actor.id,
                    state=PhotoState.DRAFT,
                    object_key=key,
                    bytes=len(data),
                    taken_at=now,
                    created_at=now,
                    updated_at=now,
                )
                session.add(photo)
                session.flush()
                changed(session, context.events, fulfillment, now)
                return PhotoTaken(
                    photo=photo_view(photo),
                    fulfillment=self.presenter.fulfillment(session, fulfillment, actor),
                )
        except ServiceError:
            # Refused after the upload (the order moved meanwhile): its image goes too.
            try:
                self.storage.delete([key])
            except ProviderError:
                logger.warning("The image of a refused photo stayed in storage")
            raise

    def image(self, actor: Principal, raw_id: str) -> bytes:
        """The photo's JPEG: for admins, and for the packer who took it or holds the package."""
        photo_id = media_id(raw_id)
        if photo_id is None:
            raise ServiceError("photo_not_found")
        context = self.context
        with context.db.session() as session:
            photo = session.get(PackagePhoto, photo_id)
            if photo is None or photo.object_key is None or photo.deleted_at is not None:
                raise ServiceError("photo_not_found")
            if not actor.admin and photo.actor != actor.id:
                fulfillment = get_fulfillment(session, photo.fulfillment_id)
                if fulfillment.assigned_to != actor.id:
                    raise ServiceError("photo_not_found")
            key = photo.object_key
        try:
            return read_all(self.storage, key)
        except ProviderError as error:
            if error.code == "storage_not_found":
                raise ServiceError("photo_not_found") from None
            raise ServiceError("storage_unavailable") from error


class CustomerEmails:
    """Runs the customer email jobs (the worker calls ``run``)."""

    def __init__(self, context: Context) -> None:
        self.context = context

    def run(self, job_id: int) -> None:
        context = self.context
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING:
                return
            now = context.now()
            if job.payload.get("sent"):
                # A send started before and its answer never came: it may have arrived.
                job.last_error = "mail_uncertain"
                finish(job, JobState.UNCERTAIN, now)
                self._audit(session, job, "customer_email.uncertain")
                return
            if job.dry_run:
                # Safe mode, the mock store, or normal mode with its writes only recorded.
                finish(job, JobState.SUCCEEDED, now, {"dry_run": True})
                self._audit(session, job, "customer_email.recorded")
                return
            if context.providers.mailer is None:
                job.last_error = "mail_not_configured"
                finish(job, JobState.FAILED, now)
                return
            order = session.get(Order, job.order_id) if job.order_id else None
            photo = session.get(PackagePhoto, str(job.payload.get("photo_id", "")))
            if order is None or not valid_email(order.email):
                job.last_error = "customer_no_email"
                finish(job, JobState.CANCELLED, now)
                return
            if (
                photo is None
                or photo.state != PhotoState.CONFIRMED
                or photo.object_key is None
                or photo.deleted_at is not None
            ):
                job.last_error = "photo_not_found"
                finish(job, JobState.CANCELLED, now)
                return
            if order.fulfillment_id is not None:
                fulfillment = get_fulfillment(session, order.fulfillment_id)
                if fulfillment.state not in (FulfillmentState.PACKED, FulfillmentState.COMPLETED):
                    if now - job.created_at > WAIT_FOR_PACKED:
                        job.last_error = "order_not_finished"
                        finish(job, JobState.CANCELLED, now)
                        return
                    # Reopened since: the email waits until it is packed again.
                    retry_later(job, "order_not_finished", now, timedelta(minutes=10))
                    job.attempts = max(job.attempts - 1, 0)
                    return
            address = (order.email or "").strip()
            products = [
                EmailProduct(title=line.title, quantity=line.confirmed)
                for line in session.scalars(
                    select(Line)
                    .where(Line.order_id == order.id, Line.removed.is_(False), Line.confirmed > 0)
                    .order_by(Line.position)
                )
            ]
            customer_name = order.customer_name
            order_id = order.id
            key = photo.object_key
            config = context.config()
            subject, body = config.photo_email_subject, config.photo_email_body
            sender_domain = context.settings.mail_from.rpartition("@")[2] or "teva.local"
        storage = context.providers.media
        try:
            if storage is None:
                raise ProviderError("storage_unavailable", retryable=True, sent=False)
            image = read_all(storage, key)
        except ProviderError as error:
            self._not_sent(job_id, error.code, retryable=error.code != "storage_not_found")
            return
        email = package_email(
            subject, body, customer_name=customer_name, order_id=order_id, products=products
        )
        message = MailMessage(
            to=address,
            subject=email.subject,
            text=email.text,
            html=email.html,
            attachments=(MailAttachment("package.jpg", "image/jpeg", image, PHOTO_CID),),
            message_id=f"<teva-photo.{job_id}@{sender_domain}>",
        )
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING or job.payload.get("sent"):
                return
            # Marked before it leaves: a lost answer is never followed by a second email.
            job.payload = {**job.payload, "sent": True}
            job.updated_at = context.now()
        mailer = context.providers.mailer
        try:
            if mailer is None:
                raise ProviderError("mail_not_configured", retryable=False, sent=False)
            receipt = mailer.send(message)
        except ProviderError as error:
            if error.sent:
                self._uncertain(job_id, error.code)
            else:
                self._not_sent(job_id, error.code, retryable=error.retryable)
            return
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                return
            finish(
                job,
                JobState.SUCCEEDED,
                context.now(),
                {
                    "provider": receipt.provider,
                    "message_id": receipt.message_id,
                    "to": mask_email(address),
                },
            )
            job.last_error = None
            self._audit(session, job, "customer_email.sent")
        logger.info(
            "Customer email sent",
            extra={"event": {"job": job_id, "order": order_id, "provider": receipt.provider}},
        )

    def _not_sent(self, job_id: int, code: str, *, retryable: bool) -> None:
        with self.context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                return
            now = self.context.now()
            job.payload = {**job.payload, "sent": False}
            if retryable and job.attempts < job.max_attempts:
                retry_later(job, code, now, backoff(job.attempts, base=60, cap=3600))
            else:
                job.last_error = code
                finish(job, JobState.FAILED, now)
        logger.warning("Customer email not sent", extra={"event": {"job": job_id, "code": code}})

    def _uncertain(self, job_id: int, code: str) -> None:
        with self.context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                return
            job.last_error = "mail_uncertain" if code == "mail_uncertain" else code
            finish(job, JobState.UNCERTAIN, self.context.now())
            self._audit(session, job, "customer_email.uncertain")
        logger.warning(
            "A customer email may have been sent", extra={"event": {"job": job_id, "code": code}}
        )

    def _audit(self, session: Session, job: Job, action: str) -> None:
        audit(
            session,
            action,
            actor="system",
            now=self.context.now(),
            fulfillment_id=job.fulfillment_id,
            order_id=job.order_id,
            job=job.id,
        )
