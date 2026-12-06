"""Packing clips: the packing screen films each visit to an order, a few seconds at a time.

The screen names a clip (a UUID) when an order opens, cuts its video into pieces, keeps each
piece until the service has it, and says when the clip ended and how many pieces it sent. A
piece sent twice is stored once. A clip that ended with every piece here is joined into one
file by the media worker (``media_worker.py``); one whose screen went quiet is joined from
what arrived, and joined again if the rest comes later. Nothing here ever blocks packing.

The screen's clock may differ from the service's: every time it reports comes with the time
it was sent, and is moved by the gap between the two clocks.
"""

import hashlib
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..core.config import StoreKind
from ..domain.enums import ClipEnd, ClipState, EventKind
from ..domain.errors import ProviderError, ServiceError
from ..domain.identity import Principal
from ..domain.media import (
    MAX_PIECE_BYTES,
    MAX_PIECES,
    PIECE_SECONDS,
    STATION_MAX,
    base_type,
    media_id,
    piece_key,
    video_type,
)
from ..domain.ports import ObjectStore, StoredObject
from ..persistence.models import (
    Fulfillment,
    PackingEvent,
    Recording,
    RecordingOrder,
    RecordingPiece,
    WorkSession,
)
from .context import Context
from .records import audit, get_fulfillment

logger = logging.getLogger("teva_delivery.recordings")

# A screen's clock this far off is not trusted at all: the service's own time is used.
MAX_CLOCK_GAP = timedelta(hours=12)
# A clip may be registered this long after it started (the network was down meanwhile).
LATE_START = timedelta(hours=24)
# Who may film a package: the packer whose screen has it, or who worked on it lately.
RECENT_WORK = timedelta(hours=24)
OPEN_STATES = (ClipState.RECORDING, ClipState.UPLOADED)


class ClipStart(BaseModel):
    fulfillment_id: int = Field(ge=1)
    mime: str = Field(min_length=1, max_length=120)
    station: str | None = Field(default=None, max_length=STATION_MAX)
    # On the screen's clock: when the clip started, and when this request was sent.
    started_at: datetime
    sent_at: datetime


class ClipFinish(BaseModel):
    pieces: int = Field(ge=0, le=MAX_PIECES)
    ended_at: datetime
    sent_at: datetime
    reason: ClipEnd


class ClipStarted(BaseModel):
    id: str
    # The mode the clip belongs to: its pieces go there even if the screens switch meanwhile.
    store: StoreKind
    state: ClipState
    piece_seconds: int = PIECE_SECONDS
    max_piece_bytes: int = MAX_PIECE_BYTES
    # Pieces the service already has (a screen that resumes after a crash skips them).
    received: list[int]


class PieceReceived(BaseModel):
    seq: int
    # False: this piece was here already (sent twice), and nothing changed.
    stored: bool
    pieces: int
    state: ClipState


class ClipView(BaseModel):
    id: str
    store: StoreKind
    fulfillment_id: int
    order_ids: list[str]
    actor: str
    station: str | None
    state: ClipState
    mime: str
    started_at: datetime
    ended_at: datetime | None
    end_reason: ClipEnd | None
    duration_ms: int | None
    pieces: int
    expected_pieces: int | None
    bytes: int
    seekable: bool
    has_poster: bool
    error_code: str | None


def clip_view(store: StoreKind, clip: Recording, order_ids: list[str]) -> ClipView:
    return ClipView(
        id=clip.id,
        store=store,
        fulfillment_id=clip.fulfillment_id,
        order_ids=order_ids,
        actor=clip.actor,
        station=clip.station,
        state=ClipState(clip.state),
        mime=clip.mime,
        started_at=clip.started_at,
        ended_at=clip.ended_at,
        end_reason=ClipEnd(clip.end_reason) if clip.end_reason else None,
        duration_ms=clip.duration_ms,
        pieces=clip.pieces,
        expected_pieces=clip.expected_pieces,
        bytes=clip.bytes,
        seekable=clip.seekable,
        has_poster=clip.poster_key is not None,
        error_code=clip.error_code,
    )


def clip_id_of(value: str) -> str:
    clip_id = media_id(value)
    if clip_id is None:
        raise ServiceError("recording_not_found")
    return clip_id


def complete(session: Session, clip: Recording) -> bool:
    """The screen said how many pieces it sent, and every one of them is here."""
    if clip.expected_pieces is None:
        return False
    present = session.scalar(
        select(func.count())
        .select_from(RecordingPiece)
        .where(RecordingPiece.recording_id == clip.id, RecordingPiece.seq < clip.expected_pieces)
    )
    return int(present or 0) >= clip.expected_pieces


class Recordings:
    def __init__(self, context: Context) -> None:
        self.context = context

    @property
    def storage(self) -> ObjectStore:
        media = self.context.providers.media
        if media is None:
            raise ServiceError("storage_not_configured")
        return media

    def unavailable(self) -> str | None:
        """Why the screens cannot start a clip now, or ``None``."""
        if self.context.providers.media is None:
            return "storage_not_configured"
        if not self.context.config().recording:
            return "recording_off"
        return None

    def _on_service_clock(self, value: datetime, sent_at: datetime) -> datetime:
        now = self.context.now()
        gap = now - sent_at
        if abs(gap) > MAX_CLOCK_GAP:
            return now
        return min(value + gap, now)

    # The screen's side.

    def start(self, actor: Principal, raw_id: str, body: ClipStart) -> ClipStarted:
        clip_id = clip_id_of(raw_id)
        context = self.context
        mime = video_type(body.mime)
        if mime is None:
            raise ServiceError("recording_type_invalid")
        now = context.now()
        started_at = self._on_service_clock(body.started_at, body.sent_at)
        if started_at < now - LATE_START:
            raise ServiceError("recording_too_old")
        with context.db.session(write=True) as session:
            existing = session.get(Recording, clip_id, with_for_update=True)
            if existing is not None:
                if existing.actor != actor.id or existing.fulfillment_id != body.fulfillment_id:
                    raise ServiceError("recording_conflict")
                return self._started(session, existing)
            # A new clip needs the switch on; pieces of a clip already started still come in.
            reason = self.unavailable()
            if reason is not None:
                raise ServiceError(reason)
            fulfillment = get_fulfillment(session, body.fulfillment_id)
            if not self._may_film(session, actor, fulfillment, now):
                raise ServiceError("recording_not_yours")
            clip = Recording(
                id=clip_id,
                fulfillment_id=fulfillment.id,
                actor=actor.id,
                station=(body.station or "").strip() or None,
                mime=mime,
                state=ClipState.RECORDING,
                started_at=started_at,
                pieces=0,
                bytes=0,
                seekable=False,
                created_at=now,
                updated_at=now,
            )
            session.add(clip)
            orders = {fulfillment.primary_order_id, *(order.id for order in fulfillment.orders)}
            for order_id in sorted(orders):
                session.add(RecordingOrder(recording_id=clip_id, order_id=order_id))
            session.flush()
            audit(
                session,
                "recording.started",
                actor=actor.id,
                now=now,
                fulfillment_id=fulfillment.id,
                recording=clip_id,
            )
            return self._started(session, clip)

    def _may_film(
        self, session: Session, actor: Principal, fulfillment: Fulfillment, now: datetime
    ) -> bool:
        if actor.admin or fulfillment.assigned_to == actor.id:
            return True
        place = session.get(WorkSession, actor.id)
        if place is not None and place.current_id == fulfillment.id:
            return True
        worked = session.scalar(
            select(PackingEvent.id)
            .where(
                PackingEvent.fulfillment_id == fulfillment.id,
                PackingEvent.actor == actor.id,
                PackingEvent.kind == EventKind.CLAIMED,
                PackingEvent.at >= now - RECENT_WORK,
            )
            .limit(1)
        )
        return worked is not None

    def _started(self, session: Session, clip: Recording) -> ClipStarted:
        received = session.scalars(
            select(RecordingPiece.seq)
            .where(RecordingPiece.recording_id == clip.id)
            .order_by(RecordingPiece.seq)
        )
        return ClipStarted(
            id=clip.id,
            store=self.context.store_kind,
            state=ClipState(clip.state),
            received=list(received),
        )

    def _own(self, session: Session, actor: Principal, clip_id: str) -> Recording:
        clip = session.get(Recording, clip_id, with_for_update=True)
        if clip is None:
            raise ServiceError("recording_not_found")
        if clip.actor != actor.id and not actor.admin:
            raise ServiceError("recording_not_yours")
        return clip

    def piece(self, actor: Principal, raw_id: str, seq: int, data: bytes) -> PieceReceived:
        clip_id = clip_id_of(raw_id)
        if not 0 <= seq < MAX_PIECES:
            raise ServiceError("recording_piece_invalid")
        if not data:
            raise ServiceError("recording_piece_invalid")
        if len(data) > MAX_PIECE_BYTES:
            raise ServiceError("recording_piece_too_large")
        digest = hashlib.sha256(data).hexdigest()
        context = self.context
        with context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None:
                raise ServiceError("recording_not_found")
            if clip.actor != actor.id and not actor.admin:
                raise ServiceError("recording_not_yours")
            known = session.get(RecordingPiece, (clip_id, seq))
            if known is not None:
                if known.sha256 != digest:
                    raise ServiceError("recording_piece_conflict")
                return PieceReceived(
                    seq=seq, stored=False, pieces=clip.pieces, state=ClipState(clip.state)
                )
            self._may_take(clip, seq)
            store = context.store_kind
        # The bytes go to storage before the row is written: a row always has its piece.
        try:
            self.storage.put(
                piece_key(store, clip_id, seq), data, content_type="application/octet-stream"
            )
        except ProviderError as error:
            raise ServiceError("storage_unavailable") from error
        with context.db.session(write=True) as session:
            clip = self._own(session, actor, clip_id)
            known = session.get(RecordingPiece, (clip_id, seq))
            if known is not None:
                # The same piece arrived twice at once; the other request stored it.
                if known.sha256 != digest:
                    raise ServiceError("recording_piece_conflict")
                return PieceReceived(
                    seq=seq, stored=False, pieces=clip.pieces, state=ClipState(clip.state)
                )
            self._may_take(clip, seq)
            now = context.now()
            session.add(
                RecordingPiece(
                    recording_id=clip_id, seq=seq, size=len(data), sha256=digest, received_at=now
                )
            )
            clip.pieces += 1
            if clip.object_key is None:
                clip.bytes += len(data)
            clip.last_piece_at = now
            clip.updated_at = now
            session.flush()
            if clip.state in (ClipState.PARTIAL, ClipState.EMPTY):
                # The rest of a clip that was joined from what had come: it is joined again.
                clip.state = ClipState.RECORDING
                clip.error_code = None
            if clip.state == ClipState.RECORDING and complete(session, clip):
                clip.state = ClipState.UPLOADED
            return PieceReceived(
                seq=seq, stored=True, pieces=clip.pieces, state=ClipState(clip.state)
            )

    @staticmethod
    def _may_take(clip: Recording, seq: int) -> None:
        if clip.state in (ClipState.DELETED, ClipState.READY):
            raise ServiceError("recording_closed")
        if clip.expected_pieces is not None and seq >= clip.expected_pieces:
            raise ServiceError("recording_piece_invalid")

    def finish(self, actor: Principal, raw_id: str, body: ClipFinish) -> ClipView:
        clip_id = clip_id_of(raw_id)
        context = self.context
        with context.db.session(write=True) as session:
            clip = self._own(session, actor, clip_id)
            if clip.state == ClipState.DELETED:
                raise ServiceError("recording_closed")
            highest = session.scalar(
                select(func.max(RecordingPiece.seq)).where(RecordingPiece.recording_id == clip_id)
            )
            if highest is not None and body.pieces <= highest:
                # The screen cannot have sent fewer pieces than are here.
                raise ServiceError("recording_piece_invalid")
            now = context.now()
            if clip.expected_pieces is None:
                clip.expected_pieces = body.pieces
                clip.ended_at = max(
                    clip.started_at, self._on_service_clock(body.ended_at, body.sent_at)
                )
                clip.end_reason = body.reason
                clip.updated_at = now
                audit(
                    session,
                    "recording.ended",
                    actor=actor.id,
                    now=now,
                    fulfillment_id=clip.fulfillment_id,
                    recording=clip_id,
                    pieces=body.pieces,
                    reason=body.reason,
                )
            elif clip.expected_pieces != body.pieces:
                raise ServiceError("recording_conflict")
            if clip.state in OPEN_STATES or clip.state in (ClipState.PARTIAL, ClipState.EMPTY):
                if clip.expected_pieces == 0 and clip.pieces == 0:
                    clip.state = ClipState.EMPTY
                elif complete(session, clip):
                    clip.state = ClipState.UPLOADED
            return clip_view(context.store_kind, clip, self._orders(session, clip_id))

    # The review screen's side.

    @staticmethod
    def _orders(session: Session, clip_id: str) -> list[str]:
        return list(
            session.scalars(
                select(RecordingOrder.order_id)
                .where(RecordingOrder.recording_id == clip_id)
                .order_by(RecordingOrder.order_id)
            )
        )

    def clip(self, raw_id: str) -> ClipView:
        clip_id = clip_id_of(raw_id)
        with self.context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None:
                raise ServiceError("recording_not_found")
            return clip_view(self.context.store_kind, clip, self._orders(session, clip_id))

    def video(
        self, raw_id: str, start: int | None = None, end: int | None = None
    ) -> tuple[StoredObject, str, bool]:
        """The clip's video (a range of it when asked), its type, and whether ranges work.

        A joined clip is read from storage, by range. One still arriving is its pieces one
        after another, whole: a player can watch what came so far."""
        clip_id = clip_id_of(raw_id)
        with self.context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None or clip.state == ClipState.DELETED:
                raise ServiceError("recording_not_found")
            mime = base_type(clip.mime)
            if clip.object_key is not None and clip.state in (ClipState.READY, ClipState.PARTIAL):
                key = clip.object_key
            else:
                key = None
                seqs = list(
                    session.scalars(
                        select(RecordingPiece.seq)
                        .where(RecordingPiece.recording_id == clip_id)
                        .order_by(RecordingPiece.seq)
                    )
                )
                sizes = int(
                    session.scalar(
                        select(func.coalesce(func.sum(RecordingPiece.size), 0)).where(
                            RecordingPiece.recording_id == clip_id
                        )
                    )
                    or 0
                )
        if key is not None:
            try:
                return self.storage.get(key, start=start, end=end), mime, True
            except ProviderError as error:
                if error.code == "storage_range":
                    raise ServiceError("recording_range_invalid") from None
                if error.code == "storage_not_found":
                    raise ServiceError("recording_not_found") from None
                raise ServiceError("storage_unavailable") from error
        if not seqs:
            raise ServiceError("recording_no_video")
        return self._pieces(clip_id, seqs, sizes), mime, False

    def _pieces(self, clip_id: str, seqs: list[int], size: int) -> StoredObject:
        storage = self.storage
        store = self.context.store_kind

        def chunks() -> Iterator[bytes]:
            for seq in seqs:
                try:
                    piece = storage.get(piece_key(store, clip_id, seq))
                except ProviderError:
                    # A piece that cannot be read is skipped: the rest still plays.
                    continue
                try:
                    yield from piece.chunks
                finally:
                    if piece.close is not None:
                        piece.close()

        return StoredObject(chunks(), size, size, "application/octet-stream")

    def poster(self, raw_id: str) -> bytes:
        clip_id = clip_id_of(raw_id)
        with self.context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None or clip.poster_key is None or clip.state == ClipState.DELETED:
                raise ServiceError("recording_not_found")
            key = clip.poster_key
        try:
            picture = self.storage.get(key)
        except ProviderError as error:
            raise ServiceError("storage_unavailable") from error
        try:
            return b"".join(picture.chunks)
        finally:
            if picture.close is not None:
                picture.close()
