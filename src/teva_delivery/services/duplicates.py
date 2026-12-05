"""Duplicate order review. The service only suggests; an employee decides every group.

Orders are never merged or cancelled because their phone numbers match. A blocking group
(likely an accidental duplicate, or orders that could leave in one box) holds its orders out
of the queue until someone decides: send together, keep separate, or mark the extra copy as
a duplicate. The screens list a held order with its group, never in the packing queue.
Marking a duplicate only takes it out of the warehouse queue and leaves a note in Konimbo;
cancelling or refunding the order stays with the office.

A group whose question is gone is dismissed by the import (``dismiss_settled``): one of its
packages left the warehouse after the group was made (the office cancelled or moved it in
Konimbo, it was packed, merged or marked a duplicate in another group), or its orders are in
one package already. An order it held goes back to the queue, unless another group still
holds it.

Groups that look like orders placed apart on purpose (``intentional_multiple``) leave their
orders in the queue, unless an admin turned on ``hold_intentional_multiple``: then they hold
them too. A change of that setting applies to the undecided groups at once
(``apply_hold_setting``), and the import keeps them in line with it.

During a trial of normal mode, a group with an order outside the trial cannot be
consolidated or marked: that would change, or write about, an order the trial locks. Keeping
orders separate only lifts the hold, so a trial's order is never stuck behind another one.
"""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.enums import (
    BLOCKING_DUPLICATE_KINDS,
    QUEUE_CATEGORIES,
    Category,
    DuplicateKind,
    EventKind,
    FulfillmentState,
    JobKind,
    ReviewDecision,
    ReviewReason,
    ReviewStatus,
)
from ..domain.errors import ServiceError
from ..domain.identity import SYSTEM_ACTOR, Principal
from ..persistence.models import DuplicateReview, Fulfillment, Order, Transition
from . import trial
from .completion import PURPOSE_NOTE, store_job
from .context import Context
from .records import audit, changed, held_by_other, log_event, move
from .views import DuplicateOrderView, DuplicateReviewView
from .warehouse_config import WarehouseConfig

MERGEABLE = (
    FulfillmentState.READY,
    FulfillmentState.REVIEW,
    FulfillmentState.PAUSED,
    FulfillmentState.SKIPPED,
)
# The states in which a package has left the warehouse's open work.
LEFT = (FulfillmentState.PACKED, FulfillmentState.COMPLETED, FulfillmentState.CANCELLED)


def holds_orders(kind: str, config: WarehouseConfig) -> bool:
    """Whether a group of this kind keeps its orders out of the queue until a person decides."""
    return kind in BLOCKING_DUPLICATE_KINDS or (
        kind == DuplicateKind.INTENTIONAL_MULTIPLE and config.hold_intentional_multiple
    )


def hold(session: Session, context: Context, fulfillment: Fulfillment, now: datetime) -> None:
    """Take a package that waits in the queue out of it, for its group's decision."""
    if fulfillment.state != FulfillmentState.READY:
        return
    move(
        session,
        fulfillment,
        FulfillmentState.REVIEW,
        actor=SYSTEM_ACTOR,
        now=now,
        reason="duplicate",
    )
    fulfillment.review_reason = ReviewReason.DUPLICATE
    changed(session, context.events, fulfillment, now)


def apply_hold_setting(session: Session, context: Context) -> int:
    """Bring the undecided groups whose hold is the admin's choice in line with the settings:
    hold what waits in the queue when it was turned on, let go of what they held when it was
    turned off. Returns how many groups changed."""
    config = context.config()
    now = context.now()
    pending = session.scalars(
        select(DuplicateReview)
        .where(
            DuplicateReview.status == ReviewStatus.PENDING,
            DuplicateReview.kind == DuplicateKind.INTENTIONAL_MULTIPLE,
        )
        .order_by(DuplicateReview.id)
        .with_for_update()
    ).all()
    turned = [review for review in pending if review.blocking != holds_orders(review.kind, config)]
    for review in turned:
        review.blocking = not review.blocking
    session.flush()
    for review in turned:
        for fulfillment in _packages(session, review) or []:
            if review.blocking:
                hold(session, context, fulfillment, now)
            else:
                release(session, context, fulfillment, actor=SYSTEM_ACTOR, review=review)
    return len(turned)


def held(fulfillment: Fulfillment) -> bool:
    """Whether a duplicate group holds this package out of the queue."""
    return (
        fulfillment.state == FulfillmentState.REVIEW
        and fulfillment.review_reason == ReviewReason.DUPLICATE
    )


def mask_phone(value: str | None) -> str | None:
    digits = "".join(char for char in value or "" if char.isdigit())
    return f"•••{digits[-3:]}" if len(digits) >= 3 else None


def mask_email(value: str | None) -> str | None:
    if not value or "@" not in value:
        return None
    name, domain = value.split("@", 1)
    return f"{name[:1]}•••@{domain}"


class Duplicates:
    def __init__(self, context: Context) -> None:
        self.context = context

    def reviews(self, *, pending_only: bool = True) -> list[DuplicateReviewView]:
        with self.context.db.session() as session:
            query = select(DuplicateReview).order_by(DuplicateReview.created_at.desc()).limit(100)
            if pending_only:
                query = query.where(DuplicateReview.status == ReviewStatus.PENDING)
            return [self._view(session, review) for review in session.scalars(query)]

    def _view(self, session: Session, review: DuplicateReview) -> DuplicateReviewView:
        orders = []
        for order_id in review.order_ids:
            order = session.get(Order, order_id)
            if order is None:
                continue
            fulfillment = order.fulfillment
            items = [
                f"{line.title} ×{line.required}"
                for line in (fulfillment.lines if fulfillment else [])
                if line.order_id == order.id and not line.removed
            ]
            # During a trial of normal mode an order outside it is locked, as in the queue.
            locked = (
                not trial.covers(self.context, fulfillment)
                if fulfillment is not None
                else not self.context.in_trial([order.id])
            )
            orders.append(
                DuplicateOrderView(
                    id=order.id,
                    fulfillment_id=fulfillment.id if fulfillment else None,
                    state=FulfillmentState(fulfillment.state) if fulfillment else None,
                    customer_name=order.customer_name,
                    created_at=order.store_created_at,
                    payment_status=order.payment_status,
                    total_price=str(order.total_price) if order.total_price is not None else None,
                    items=items,
                    masked_phone=mask_phone(order.phone),
                    masked_email=mask_email(order.email),
                    suspect=order.id in review.suspects,
                    locked=locked,
                )
            )
        return DuplicateReviewView(
            id=review.id,
            kind=review.kind,
            status=review.status,
            blocking=review.blocking,
            reasons=list(review.reasons),
            orders=orders,
            created_at=review.created_at,
            decided_at=review.decided_at,
            decided_by=review.decided_by,
        )

    def decide(
        self,
        actor: Principal,
        review_id: int,
        decision: ReviewDecision,
        *,
        duplicates: list[str] | None = None,
        note: str | None = None,
    ) -> DuplicateReviewView:
        context = self.context
        with context.db.session(write=True) as session:
            review = session.get(DuplicateReview, review_id, with_for_update=True)
            if review is None:
                raise ServiceError("review_not_found")
            if review.status != ReviewStatus.PENDING:
                raise ServiceError("review_decided")
            fulfillments = self._fulfillments(session, review)
            now = context.now()
            match decision:
                case ReviewDecision.CONSOLIDATE:
                    for fulfillment in fulfillments:
                        trial.require(context, fulfillment)
                    self._consolidate(session, actor, review, fulfillments)
                    review.status = ReviewStatus.CONSOLIDATED
                case ReviewDecision.KEEP_SEPARATE:
                    for fulfillment in fulfillments:
                        release(session, context, fulfillment, actor=actor.id, review=review)
                    review.status = ReviewStatus.KEPT_SEPARATE
                case ReviewDecision.MARK_DUPLICATE:
                    chosen = set(duplicates or review.suspects)
                    if (
                        not chosen
                        or not chosen <= set(review.order_ids)
                        or chosen == set(review.order_ids)
                    ):
                        raise ServiceError("review_orders_changed")
                    for fulfillment in fulfillments:
                        if chosen & {order.id for order in fulfillment.orders}:
                            trial.require(context, fulfillment)
                    self._mark_duplicates(session, actor, review, fulfillments, chosen)
                    review.status = ReviewStatus.DUPLICATE_MARKED
            review.decided_at = now
            review.decided_by = actor.id
            review.decision_note = (note or "").strip()[:500] or None
            audit(
                session,
                "duplicates.decided",
                actor=actor.id,
                now=now,
                review=review.id,
                decision=str(decision),
                orders=len(review.order_ids),
            )
            session.flush()
            return self._view(session, review)

    def _fulfillments(self, session: Session, review: DuplicateReview) -> list[Fulfillment]:
        found: dict[int, Fulfillment] = {}
        for order_id in review.order_ids:
            order = session.get(Order, order_id)
            if order is None or order.fulfillment_id is None:
                raise ServiceError("review_orders_changed")
            fulfillment = session.get(Fulfillment, order.fulfillment_id, with_for_update=True)
            if fulfillment is not None:
                found[fulfillment.id] = fulfillment
        return list(found.values())

    def _consolidate(
        self,
        session: Session,
        actor: Principal,
        review: DuplicateReview,
        fulfillments: list[Fulfillment],
    ) -> None:
        now = self.context.now()
        if len(fulfillments) < 2:
            raise ServiceError("review_orders_changed")
        for fulfillment in fulfillments:
            if fulfillment.state not in MERGEABLE or held_by_other(fulfillment, actor.id, now):
                raise ServiceError("consolidation_blocked")
            if fulfillment.state == FulfillmentState.REVIEW and fulfillment.review_reason not in (
                ReviewReason.DUPLICATE,
                None,
            ):
                # A payment question is not settled by putting orders in one box.
                raise ServiceError("consolidation_blocked")
        # The package of the most urgent category leads (the oldest of them on a tie), and
        # with it its order and its way of leaving: a self-pickup order packed with a home
        # delivery leaves by courier, and the order Konimbo sends to Cargo is the delivery.
        # The box keeps the oldest order's time in the queue.
        order_rank = {category: index for index, category in enumerate(QUEUE_CATEGORIES)}
        fulfillments.sort(
            key=lambda item: (
                order_rank.get(Category(item.category), len(order_rank)),
                item.queued_at,
            )
        )
        primary = fulfillments[0]
        primary.queued_at = min(item.queued_at for item in fulfillments)
        for other in fulfillments[1:]:
            for order in list(other.orders):
                order.fulfillment_id = primary.id
            for line in list(other.lines):
                line.fulfillment_id = primary.id
            for note in list(other.notes):
                note.fulfillment_id = primary.id
            session.flush()
            session.expire(other)
            move(
                session, other, FulfillmentState.CANCELLED, actor=actor.id, now=now, reason="merged"
            )
            other.merged_into_id = primary.id
            log_event(session, other, EventKind.MERGED, actor=actor.id, now=now)
            changed(session, self.context.events, other, now)
        session.flush()
        session.expire(primary)
        if primary.state != FulfillmentState.READY:
            move(
                session,
                primary,
                FulfillmentState.READY,
                actor=actor.id,
                now=now,
                reason="consolidated",
            )
        primary.review_reason = None
        log_event(session, primary, EventKind.MERGED, actor=actor.id, now=now)
        changed(session, self.context.events, primary, now)

    def _mark_duplicates(
        self,
        session: Session,
        actor: Principal,
        review: DuplicateReview,
        fulfillments: list[Fulfillment],
        chosen: set[str],
    ) -> None:
        now = self.context.now()
        config = self.context.config()
        for fulfillment in fulfillments:
            order_ids = {order.id for order in fulfillment.orders}
            if order_ids & chosen and not order_ids <= chosen:
                # The package also holds an order nobody marked (it was consolidated with
                # it): cancelling the package would drop that order from the warehouse too.
                raise ServiceError("duplicate_shares_package")
        for fulfillment in fulfillments:
            order_ids = {order.id for order in fulfillment.orders}
            if not order_ids & chosen:
                release(session, self.context, fulfillment, actor=actor.id, review=review)
                continue
            if fulfillment.state not in MERGEABLE:
                raise ServiceError("consolidation_blocked")
            move(
                session,
                fulfillment,
                FulfillmentState.CANCELLED,
                actor=actor.id,
                now=now,
                reason="duplicate",
            )
            for order_id in sorted(order_ids & chosen):
                store_job(
                    session,
                    self.context,
                    fulfillment,
                    order_id,
                    purpose=PURPOSE_NOTE,
                    kind=JobKind.KONIMBO_NOTE,
                    title=config.note_title,
                    comment="המחסן סימן את ההזמנה ככפולה ולא יארוז אותה. ביטול וזיכוי במשרד.",
                    key=f"duplicate:{fulfillment.id}:{order_id}",
                    actor=actor.id,
                )
            changed(session, self.context.events, fulfillment, now)


def release(
    session: Session,
    context: Context,
    fulfillment: Fulfillment,
    *,
    actor: str,
    review: DuplicateReview,
) -> None:
    """A group let go of this package: back to the queue, unless another undecided group that
    holds its orders still waits for a person."""
    if not held(fulfillment):
        return
    orders = {order.id for order in fulfillment.orders}
    others = session.scalars(
        select(DuplicateReview).where(
            DuplicateReview.status == ReviewStatus.PENDING,
            DuplicateReview.blocking.is_(True),
            DuplicateReview.id != review.id,
        )
    )
    if any(orders & set(other.order_ids) for other in others):
        return
    now = context.now()
    move(
        session,
        fulfillment,
        FulfillmentState.READY,
        actor=actor,
        now=now,
        reason="duplicate_reviewed",
    )
    fulfillment.review_reason = None
    log_event(session, fulfillment, EventKind.REVIEW_RESOLVED, actor=actor, now=now)
    changed(session, context.events, fulfillment, now)


def dismiss_settled(session: Session, context: Context) -> int:
    """Dismiss the undecided groups that no longer ask anything, and let go of what they held.

    A group is settled when one of its packages left the warehouse after the group was made
    (packed, cancelled because the order left the stages in Konimbo, merged or marked a
    duplicate in another group), when its orders are in one package, or when one of them is
    gone. A package that had already left when the group was made (a similar order sent
    before) does not settle it: that is what the group is about."""
    now = context.now()
    pending = session.scalars(
        select(DuplicateReview)
        .where(DuplicateReview.status == ReviewStatus.PENDING)
        .order_by(DuplicateReview.id)
        .with_for_update()
    ).all()
    dismissed: list[tuple[DuplicateReview, list[Fulfillment]]] = []
    for review in pending:
        packages = _packages(session, review)
        if (
            packages is not None
            and len(packages) >= 2
            and not _left_since(session, packages, review.created_at)
        ):
            continue
        review.status = ReviewStatus.DISMISSED
        review.decided_at = now
        review.decided_by = SYSTEM_ACTOR
        audit(
            session,
            "duplicates.dismissed",
            actor=SYSTEM_ACTOR,
            now=now,
            review=review.id,
            orders=len(review.order_ids),
        )
        dismissed.append((review, packages or []))
    session.flush()
    for review, packages in dismissed:
        for fulfillment in packages:
            release(session, context, fulfillment, actor=SYSTEM_ACTOR, review=review)
    return len(dismissed)


def _packages(session: Session, review: DuplicateReview) -> list[Fulfillment] | None:
    """The packages of a group's orders, or ``None`` when one of its orders is gone."""
    found: dict[int, Fulfillment] = {}
    for order_id in review.order_ids:
        order = session.get(Order, order_id)
        if order is None or order.fulfillment_id is None:
            return None
        fulfillment = session.get(Fulfillment, order.fulfillment_id)
        if fulfillment is None:
            return None
        found[fulfillment.id] = fulfillment
    return list(found.values())


def _left_since(session: Session, packages: list[Fulfillment], since: datetime) -> bool:
    return (
        session.scalars(
            select(Transition.id)
            .where(
                Transition.fulfillment_id.in_([package.id for package in packages]),
                Transition.to_state.in_([str(state) for state in LEFT]),
                Transition.at > since,
            )
            .limit(1)
        ).first()
        is not None
    )
