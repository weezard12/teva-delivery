"""The shipping address check on the warehouse's orders, and what a person decides about it.

The import checks every order it brings or changes (``domain/address_check.py``) against the
official lists of localities and streets (``context.places``), and checks again when the
address, the phone, the shipping or the lists change. The result is kept on the order with
what it was made from, so nothing is checked twice.

A warning holds nothing: the queue and the packing screen show it, and a person decides.

* *The address is right* (``approved``): for that version of the address. When the customer's
  address changes in Konimbo, the approval no longer applies and the new one is checked.
* *Contact the customer* (``contact_customer``): the package waits for the customer. It is not
  opened for packing, completed, shipped or labelled until someone marks the address right or
  takes the mark off (``require_address_clear``). A package that is being packed keeps its
  packer, who pauses it. As the office does (the warehouse's training video, stage 1), the
  order is handed to customer service in Konimbo: a status write
  (``status_customer_service``, "בטיפול - שירות לקוחות") with what is wrong in its comment.
  The order then leaves the warehouse's stages; when customer service moves it back, the
  import brings it back to the queue, checks its address again and takes the mark off.

Approving or taking the mark off writes nothing to Konimbo or Cargo. The audit records who
decided what, never the address.
"""

import hashlib
import logging
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.orm import Session

from ..domain.address_check import FINDINGS, check_address
from ..domain.enums import (
    AddressDecision,
    AddressLevel,
    FulfillmentState,
    JobState,
    ShippingProfile,
)
from ..domain.errors import ServiceError
from ..domain.identity import Principal
from ..persistence.models import Fulfillment, Order
from .completion import PURPOSE_CUSTOMER_SERVICE, jobs_with, store_job
from .context import Context
from .records import audit, changed, get_fulfillment
from .views import AddressFinding, AddressView

logger = logging.getLogger("teva_delivery.addresses")

# Raised when the check's rules change, so every open order is checked again.
# 2: a post office box beside a street and a house number is a notice; a pickup point order
# is checked for naming a point.
CHECK_VERSION = 2
# Packages whose orders may still be packed or shipped: their addresses are kept checked.
CHECKED_STATES = (
    FulfillmentState.READY,
    FulfillmentState.REVIEW,
    FulfillmentState.PAUSED,
    FulfillmentState.SKIPPED,
    FulfillmentState.AWAITING_INVENTORY,
    FulfillmentState.PACKING,
    FulfillmentState.PACKED,
)
# Decisions are taken before the package leaves.
DECIDABLE_STATES = CHECKED_STATES
NOTE_LIMIT = 300

type DecisionInput = Literal["approved", "contact_customer", "clear"]

# Packages that wait for the customer: never opened for packing, completed, shipped or
# labelled meanwhile.
HELD_FOR_CUSTOMER: ColumnElement[bool] = Fulfillment.orders.any(
    Order.address_decision == AddressDecision.CONTACT_CUSTOMER
)
# Packages a person should look at: an address problem nobody decided on, or a customer to
# contact.
NEEDS_ATTENTION: ColumnElement[bool] = Fulfillment.orders.any(
    or_(
        and_(
            Order.address_level == AddressLevel.PROBLEM,
            Order.address_decision.is_(None),
        ),
        Order.address_decision == AddressDecision.CONTACT_CUSTOMER,
    )
)


def address_key(address: str | None, phone: str | None) -> str:
    """Which version of the address and phone a check or a decision was made for."""
    text = f"{(address or '').strip()}\x00{(phone or '').strip()}"
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def held_for_customer(fulfillment: Fulfillment) -> bool:
    return any(
        order.address_decision == AddressDecision.CONTACT_CUSTOMER for order in fulfillment.orders
    )


def require_address_clear(fulfillment: Fulfillment) -> None:
    """Refuse to pack, finish, ship or label a package that waits for the customer."""
    if held_for_customer(fulfillment):
        raise ServiceError("address_contact_customer")


def check_order(context: Context, order: Order, profile: str, now: datetime) -> bool:
    """Check the order's address unless it was checked as it is now. Returns whether what the
    screen shows changed."""
    index = context.places.index()
    key = address_key(order.address, order.phone)
    basis = f"{CHECK_VERSION}|{key}|{profile}|{index.version or '-'}"
    current = order.address_check or {}
    if current.get("basis") == basis:
        return False
    result = check_address(
        order.address,
        order.phone,
        index,
        home_delivery=profile == ShippingProfile.EXPRESS,
        pickup_point=profile == ShippingProfile.BOX,
    )
    before = (order.address_level, current.get("codes"), order.address_decision)
    order.address_level = result.level
    order.address_check = {
        "basis": basis,
        "key": key,
        "codes": list(result.codes),
        "city": result.city,
        "city_code": result.city_code,
        "street": result.street,
        "number": result.number,
        "street_checked": result.street_checked,
        "lists": index.version,
        "checked_at": now.isoformat(),
    }
    review = order.address_review or {}
    if order.address_decision == AddressDecision.APPROVED and review.get("key") != key:
        # The approval was for the address as it was; the new one is checked on its own.
        order.address_decision = None
        order.address_review = {**review, "decision": None, "approval_outdated": True}
    return before != (order.address_level, list(result.codes), order.address_decision)


def _profile(order: Order) -> str:
    fulfillment = order.fulfillment
    return fulfillment.shipping_profile if fulfillment is not None else ShippingProfile.EXPRESS


def address_view(order: Order) -> AddressView:
    check = order.address_check or {}
    review = order.address_review or {}
    codes = [code for code in check.get("codes") or [] if code in FINDINGS]
    level = AddressLevel(order.address_level) if order.address_level else None
    decision = AddressDecision(order.address_decision) if order.address_decision else None
    key = check.get("key")
    decided_at = review.get("at") if decision is not None else None
    # The address itself only where there is something to look at.
    shown = decision is not None or level in (AddressLevel.PROBLEM, AddressLevel.NOTICE)
    return AddressView(
        order_id=order.id,
        text=order.address if shown else None,
        level=level,
        findings=[
            AddressFinding(code=code, level=FINDINGS[code][0], message=FINDINGS[code][1])
            for code in codes
        ],
        city=check.get("city"),
        street=check.get("street"),
        number=check.get("number"),
        street_checked=bool(check.get("street_checked")),
        decision=decision,
        decided_by=review.get("by") if decision is not None else None,
        decided_at=datetime.fromisoformat(decided_at) if decided_at else None,
        note=review.get("note") if decision is not None else None,
        changed_since_decision=decision is not None and review.get("key") != key,
        handed_to=review.get("handed_to") if decision == AddressDecision.CONTACT_CUSTOMER else None,
        returned_from=review.get("returned_from") if decision is None else None,
        approval_outdated=bool(review.get("approval_outdated")) and decision is None,
        attention=decision == AddressDecision.CONTACT_CUSTOMER
        or (level == AddressLevel.PROBLEM and decision is None),
    )


def worth_showing(view: AddressView) -> bool:
    """Whether the queue shows this order's address: something was found, or decided."""
    return view.decision is not None or view.level in (AddressLevel.PROBLEM, AddressLevel.NOTICE)


class Addresses:
    def __init__(self, context: Context) -> None:
        self.context = context
        # The edition of the lists open orders were last checked against.
        self._checked_with: str | None = None

    # Keeping the checks current.

    def refresh_lists(self) -> int:
        """Read the lists again when due (in the background), and check open orders again
        once a new edition is in use. Returns how many orders were checked."""
        self.context.places.refresh()
        return self.recheck()

    def recheck(self, *, force: bool = False) -> int:
        context = self.context
        version = f"{CHECK_VERSION}|{context.places.index().version or '-'}"
        if not force and version == self._checked_with:
            return 0
        checked = 0
        with context.db.session(write=True) as session:
            orders = session.scalars(
                select(Order)
                .join(Fulfillment, Fulfillment.id == Order.fulfillment_id)
                .where(Fulfillment.state.in_(list(CHECKED_STATES)), Order.in_scope.is_(True))
            ).all()
            now = context.now()
            touched: dict[int, Fulfillment] = {}
            for order in orders:
                if check_order(context, order, _profile(order), now):
                    checked += 1
                    if order.fulfillment is not None:
                        touched[order.fulfillment.id] = order.fulfillment
            for fulfillment in touched.values():
                changed(session, context.events, fulfillment, now)
        self._checked_with = version
        if checked:
            logger.info("Addresses checked again", extra={"event": {"orders": checked}})
        return checked

    # A person's decision.

    def decide(
        self,
        actor: Principal,
        fulfillment_id: int,
        order_id: str,
        decision: DecisionInput,
        note: str | None = None,
    ) -> None:
        context = self.context
        text = (note or "").strip()[:NOTE_LIMIT] or None
        with context.db.session(write=True) as session:
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            order = next((item for item in fulfillment.orders if item.id == order_id), None)
            if order is None:
                raise ServiceError("address_order_not_found")
            if fulfillment.state not in DECIDABLE_STATES:
                raise ServiceError("invalid_state")
            now = context.now()
            # The check the person saw: the current one.
            check_order(context, order, fulfillment.shipping_profile, now)
            key = (order.address_check or {}).get("key")
            before = order.address_decision
            handed_to = (order.address_review or {}).get("handed_to")
            if decision == "clear":
                order.address_decision = None
                order.address_review = None
            else:
                order.address_decision = AddressDecision(decision)
                order.address_review = {
                    "decision": decision,
                    "by": actor.id,
                    "at": now.isoformat(),
                    "key": key,
                    "note": text,
                }
            if decision == "contact_customer":
                if before != AddressDecision.CONTACT_CUSTOMER:
                    handed_to = self._hand_to_customer_service(
                        session, fulfillment, order, text, actor=actor.id
                    )
                # Marked again (a new note): it was handed over once, and stays so.
                if handed_to is not None:
                    order.address_review = {**(order.address_review or {}), "handed_to": handed_to}
            else:
                self._cancel_handover(session, fulfillment, order)
            audit(
                session,
                "order.address_decided",
                actor=actor.id,
                now=now,
                fulfillment_id=fulfillment.id,
                order=order.id,
                decision=decision,
                level=order.address_level,
            )
            changed(session, context.events, fulfillment, now)

    # Handing the order to customer service.

    def _hand_to_customer_service(
        self,
        session: Session,
        fulfillment: Fulfillment,
        order: Order,
        note: str | None,
        *,
        actor: str,
    ) -> str | None:
        """Move the order to customer service in Konimbo, with what is wrong in the comment, as
        the office does by hand. Returns the status written, or ``None`` when nothing is:
        no status set, the order is no longer the warehouse's, or a trial of normal mode locks
        it (the office then hands it over itself)."""
        context = self.context
        title = context.config().status_customer_service
        if not title or not order.in_scope or not context.in_trial([order.id]):
            return None
        codes = (order.address_check or {}).get("codes") or []
        found = " ".join(FINDINGS[code][1] for code in codes if code in FINDINGS)
        parts = ["המחסן מעביר לשירות לקוחות: צריך ליצור קשר עם הלקוח לגבי כתובת המשלוח."]
        if note:
            parts.append(f"הערת המחסן: {note}")
        if found:
            parts.append(f"מה נמצא בכתובת: {found}")
        earlier = [
            job
            for job in jobs_with(session, fulfillment.id, PURPOSE_CUSTOMER_SERVICE)
            if job.order_id == order.id
        ]
        store_job(
            session,
            context,
            fulfillment,
            order.id,
            purpose=PURPOSE_CUSTOMER_SERVICE,
            title=title,
            comment=" ".join(parts),
            key=f"customer_service:{fulfillment.id}:{order.id}:{len(earlier) + 1}",
            actor=actor,
        )
        return title

    def _cancel_handover(self, session: Session, fulfillment: Fulfillment, order: Order) -> None:
        """The mark was taken off before its write left: the write is not sent."""
        now = self.context.now()
        for job in jobs_with(session, fulfillment.id, PURPOSE_CUSTOMER_SERVICE):
            if job.order_id == order.id and job.state == JobState.PENDING:
                job.state = JobState.CANCELLED
                job.updated_at = now
                job.finished_at = now
