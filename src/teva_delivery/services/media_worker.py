"""The media worker: joins clips, closes the ones whose screen went quiet, and deletes what is
past its time or over the space limit.

One thread for every mode, apart from the job workers: joining a long clip takes seconds, and a
Konimbo write or a label must never wait for it. Each step is safe to repeat: a round that
stopped half-way (the process restarted, the storage did not answer) is done again by the next.

- A clip the screen ended with every piece here (``uploaded``) is joined into one file and is
  ``ready``; its pieces are deleted after that.
- A clip whose screen sent nothing for ``STALE_MINUTES`` is joined from what arrived and is
  ``partial`` (``empty`` with nothing). Its pieces are kept: the rest may still come, and then
  it is joined again.
- Clips older than the retention setting are deleted (a week in the mock store), photos older
  than theirs too, photos taken again at once, and photos never confirmed after a day. Over
  ``media_cap_gb`` the oldest clips of every mode go first.
"""

import logging
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, func, or_, select

from ..core.logging import store as log_store
from ..domain.enums import ClipEnd, ClipState, PhotoState
from ..domain.errors import ProviderError
from ..domain.media import (
    MOCK_CLIP_DAYS,
    STALE_MINUTES,
    clip_key,
    piece_key,
    poster_key,
)
from ..domain.ports import ObjectStore
from ..persistence.models import PackagePhoto, Recording, RecordingPiece
from ..providers.video import VideoTools
from .context import Context
from .records import audit

logger = logging.getLogger("teva_delivery.media")

ROUND_SECONDS = 20.0
JOINS_PER_ROUND = 4
BATCH = 100
# A clip or a photo whose storage failed is tried again after this long, not every round.
RETRY_AFTER = timedelta(minutes=5)
# A photo taken and never confirmed or discarded: the packer left it.
DRAFT_HOURS = 24
GIGABYTE = 1024**3
# The space limit never takes a clip that is still arriving.
OPEN_STATES = (ClipState.RECORDING, ClipState.UPLOADED)


@dataclass(slots=True)
class Round:
    joined: int = 0
    closed: int = 0
    pieces_deleted: int = 0
    clips_deleted: int = 0
    photos_deleted: int = 0


@dataclass(frozen=True, slots=True)
class _Candidate:
    started_at: datetime
    context: Context
    clip_id: str
    bytes: int


class MediaWorker:
    def __init__(
        self,
        contexts: Callable[[], Sequence[Context]],
        video: VideoTools,
        *,
        cap_gb: Callable[[], int],
        workdir: Path | None = None,
        interval: float = ROUND_SECONDS,
    ) -> None:
        self.contexts = contexts
        self.video = video
        self.cap_gb = cap_gb
        self.workdir = workdir
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="teva-delivery-media", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 30) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            busy = False
            try:
                done = self.run_once()
                busy = done.joined >= JOINS_PER_ROUND
            except Exception:
                logger.exception("The media round failed")
            if not busy:
                self._stop.wait(self.interval)

    def run_once(self) -> Round:
        done = Round()
        for context in self.contexts():
            storage = context.providers.media
            if storage is None:
                continue
            log_store.set(context.store_kind)
            try:
                self._close_stale(context, done)
                self._join_due(context, storage, done)
                self._drop_pieces(context, storage, done)
                self._expire(context, storage, done)
            except ProviderError as error:
                # The storage did not answer: the next round does the rest.
                logger.warning(
                    "The media round stopped early", extra={"event": {"code": error.code}}
                )
        try:
            self._enforce_cap(done)
        except ProviderError as error:
            logger.warning("The media space limit waits", extra={"event": {"code": error.code}})
        if done.joined or done.closed or done.clips_deleted or done.photos_deleted:
            logger.info(
                "Media round",
                extra={
                    "event": {
                        "joined": done.joined,
                        "closed": done.closed,
                        "pieces_deleted": done.pieces_deleted,
                        "clips_deleted": done.clips_deleted,
                        "photos_deleted": done.photos_deleted,
                    }
                },
            )
        return done

    # Closing and joining.

    def _close_stale(self, context: Context, done: Round) -> None:
        """A clip with nothing new for a while ends with what arrived: nothing, or a part."""
        now = context.now()
        quiet = now - timedelta(minutes=STALE_MINUTES)
        with context.db.session(write=True) as session:
            stale = session.scalars(
                select(Recording)
                .where(
                    Recording.state == ClipState.RECORDING,
                    Recording.pieces == 0,
                    func.coalesce(Recording.last_piece_at, Recording.created_at) < quiet,
                )
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            ).all()
            for clip in stale:
                clip.state = ClipState.EMPTY
                clip.ended_at = clip.ended_at or clip.started_at
                clip.end_reason = clip.end_reason or ClipEnd.TIMEOUT
                clip.updated_at = now
                done.closed += 1

    def _join_due(self, context: Context, storage: ObjectStore, done: Round) -> None:
        now = context.now()
        quiet = now - timedelta(minutes=STALE_MINUTES)
        last = func.coalesce(Recording.last_piece_at, Recording.created_at)
        with context.db.session() as session:
            due = list(
                session.scalars(
                    select(Recording.id)
                    .where(
                        or_(
                            Recording.state == ClipState.UPLOADED,
                            (Recording.state == ClipState.RECORDING)
                            & (Recording.pieces > 0)
                            & (last < quiet),
                        ),
                        or_(
                            Recording.error_code.is_(None),
                            Recording.updated_at < now - RETRY_AFTER,
                        ),
                    )
                    .order_by(Recording.created_at)
                    .limit(JOINS_PER_ROUND - done.joined)
                )
            )
        for clip_id in due:
            if self._join(context, storage, clip_id):
                done.joined += 1

    def _join(self, context: Context, storage: ObjectStore, clip_id: str) -> bool:
        """Joins what is here now. ``False``: the clip was not joined this time."""
        store = context.store_kind
        with context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None or clip.state not in OPEN_STATES:
                return False
            whole = clip.state == ClipState.UPLOADED
            seqs = list(
                session.scalars(
                    select(RecordingPiece.seq)
                    .where(RecordingPiece.recording_id == clip_id)
                    .order_by(RecordingPiece.seq)
                )
            )
            mime = clip.mime
            started_at = clip.started_at
        if not seqs:
            return False
        video_key = clip_key(store, clip_id, started_at, mime)
        picture_key = poster_key(store, clip_id, started_at)
        try:
            with tempfile.TemporaryDirectory(prefix="teva-clip-", dir=self.workdir) as folder:
                workdir = Path(folder)
                paths: list[Path] = []
                missing = 0
                for seq in seqs:
                    path = workdir / f"{seq:06d}.part"
                    try:
                        storage.download(piece_key(store, clip_id, seq), str(path))
                    except ProviderError as error:
                        if error.code != "storage_not_found":
                            raise
                        missing += 1
                        continue
                    paths.append(path)
                if not paths:
                    return self._failed(context, clip_id, "pieces_missing")
                joined = self.video.join(paths, mime, workdir)
                storage.put_file(video_key, str(joined.path), content_type=mime.split(";")[0])
                has_poster = False
                if joined.poster is not None:
                    storage.put_file(picture_key, str(joined.poster), content_type="image/jpeg")
                    has_poster = True
        except ProviderError as error:
            return self._failed(context, clip_id, error.code)
        except OSError as error:
            # The join's own folder (disk full): only the error's type is logged.
            logger.warning(
                "A clip could not be joined",
                extra={"event": {"recording": clip_id, "error": type(error).__name__}},
            )
            return self._failed(context, clip_id, "join_failed")
        now = context.now()
        with context.db.session(write=True) as session:
            clip = session.get(Recording, clip_id, with_for_update=True)
            if clip is None or clip.state not in OPEN_STATES:
                # Deleted meanwhile: the files just written go too.
                self._delete_quietly(storage, [video_key, picture_key])
                return False
            if clip.pieces != len(seqs):
                # More arrived meanwhile: the clip is joined again with them.
                clip.updated_at = now
                return False
            final = whole and missing == 0
            clip.state = ClipState.READY if final else ClipState.PARTIAL
            clip.object_key = video_key
            clip.poster_key = picture_key if has_poster else None
            clip.bytes = joined.size
            clip.seekable = joined.seekable
            clip.duration_ms = joined.duration_ms
            clip.error_code = None if final else "pieces_missing"
            if clip.ended_at is None:
                clip.ended_at = clip.last_piece_at or now
                clip.end_reason = ClipEnd.TIMEOUT
            clip.updated_at = now
            audit(
                session,
                "recording.joined",
                actor="system",
                now=now,
                fulfillment_id=clip.fulfillment_id,
                recording=clip_id,
                state=clip.state,
                pieces=len(paths),
            )
        return True

    def _failed(self, context: Context, clip_id: str, code: str) -> bool:
        now = context.now()
        with context.db.session(write=True) as session:
            clip = session.get(Recording, clip_id, with_for_update=True)
            if clip is not None and clip.state in OPEN_STATES:
                clip.error_code = code
                clip.updated_at = now
        logger.warning(
            "A clip waits to be joined", extra={"event": {"recording": clip_id, "code": code}}
        )
        return False

    def _drop_pieces(self, context: Context, storage: ObjectStore, done: Round) -> None:
        """The pieces of a joined clip are not needed any more."""
        store = context.store_kind
        with context.db.session() as session:
            rows = session.execute(
                select(RecordingPiece.recording_id, RecordingPiece.seq)
                .join(Recording, Recording.id == RecordingPiece.recording_id)
                .where(Recording.state == ClipState.READY)
                .limit(1000)
            ).all()
        if not rows:
            return
        storage.delete([piece_key(store, clip_id, seq) for clip_id, seq in rows])
        clips = {clip_id for clip_id, _ in rows}
        with context.db.session(write=True) as session:
            for clip_id in clips:
                seqs = [seq for row_clip, seq in rows if row_clip == clip_id]
                session.execute(
                    delete(RecordingPiece).where(
                        RecordingPiece.recording_id == clip_id, RecordingPiece.seq.in_(seqs)
                    )
                )
        done.pieces_deleted += len(rows)

    # Deleting.

    def delete_clip(self, context: Context, storage: ObjectStore, clip_id: str, why: str) -> bool:
        """Deletes a clip's files and marks it deleted; its row stays, so the package's history
        still says it was filmed. ``False``: it was gone already."""
        store = context.store_kind
        with context.db.session() as session:
            clip = session.get(Recording, clip_id)
            if clip is None or clip.state == ClipState.DELETED:
                return False
            keys = [
                clip_key(store, clip_id, clip.started_at, clip.mime),
                poster_key(store, clip_id, clip.started_at),
            ]
            keys += [key for key in (clip.object_key, clip.poster_key) if key and key not in keys]
            keys += [
                piece_key(store, clip_id, seq)
                for seq in session.scalars(
                    select(RecordingPiece.seq).where(RecordingPiece.recording_id == clip_id)
                )
            ]
        storage.delete(keys)
        now = context.now()
        with context.db.session(write=True) as session:
            clip = session.get(Recording, clip_id, with_for_update=True)
            if clip is None or clip.state == ClipState.DELETED:
                return False
            session.execute(delete(RecordingPiece).where(RecordingPiece.recording_id == clip_id))
            clip.state = ClipState.DELETED
            clip.object_key = None
            clip.poster_key = None
            clip.bytes = 0
            clip.pieces = 0
            clip.deleted_at = now
            clip.updated_at = now
            audit(
                session,
                "recording.deleted",
                actor="system",
                now=now,
                fulfillment_id=clip.fulfillment_id,
                recording=clip_id,
                reason=why,
            )
        return True

    def _expire(self, context: Context, storage: ObjectStore, done: Round) -> None:
        config = context.config()
        now = context.now()
        days = config.recording_days
        if context.store_kind == "mock":
            days = min(days, MOCK_CLIP_DAYS)
        with context.db.session() as session:
            old_clips = list(
                session.scalars(
                    select(Recording.id)
                    .where(
                        Recording.state != ClipState.DELETED,
                        Recording.started_at < now - timedelta(days=days),
                    )
                    .order_by(Recording.started_at)
                    .limit(BATCH)
                )
            )
        for clip_id in old_clips:
            if self.delete_clip(context, storage, clip_id, "retention"):
                done.clips_deleted += 1
        photo_days = config.photo_days
        if context.store_kind == "mock":
            photo_days = min(photo_days, MOCK_CLIP_DAYS)
        with context.db.session() as session:
            photos = session.execute(
                select(PackagePhoto.id, PackagePhoto.object_key)
                .where(
                    PackagePhoto.deleted_at.is_(None),
                    PackagePhoto.object_key.is_not(None),
                    or_(
                        PackagePhoto.taken_at < now - timedelta(days=photo_days),
                        (PackagePhoto.state == PhotoState.DRAFT)
                        & (PackagePhoto.taken_at < now - timedelta(hours=DRAFT_HOURS)),
                        # Taken again: the old one is not kept.
                        PackagePhoto.state == PhotoState.DISCARDED,
                    ),
                )
                .order_by(PackagePhoto.taken_at)
                .limit(BATCH)
            ).all()
        if not photos:
            return
        storage.delete([key for _, key in photos if key])
        with context.db.session(write=True) as session:
            for photo_id, _ in photos:
                photo = session.get(PackagePhoto, photo_id, with_for_update=True)
                if photo is None or photo.deleted_at is not None:
                    continue
                if photo.state == PhotoState.DRAFT:
                    photo.state = PhotoState.DISCARDED
                photo.object_key = None
                photo.deleted_at = now
                photo.updated_at = now
                done.photos_deleted += 1

    def _enforce_cap(self, done: Round) -> None:
        cap = self.cap_gb() * GIGABYTE
        if cap <= 0:
            return
        contexts = [context for context in self.contexts() if context.providers.media is not None]
        total = sum(used(context) for context in contexts)
        if total <= cap:
            return
        candidates: list[_Candidate] = []
        for context in contexts:
            with context.db.session() as session:
                rows = session.execute(
                    select(Recording.started_at, Recording.id, Recording.bytes)
                    .where(Recording.state.not_in([ClipState.DELETED, *OPEN_STATES]))
                    .order_by(Recording.started_at)
                    .limit(BATCH)
                ).all()
            candidates += [_Candidate(row[0], context, row[1], row[2]) for row in rows]
        candidates.sort(key=lambda candidate: candidate.started_at)
        for candidate in candidates:
            if total <= cap:
                break
            storage = candidate.context.providers.media
            if storage is None:
                continue
            log_store.set(candidate.context.store_kind)
            if self.delete_clip(candidate.context, storage, candidate.clip_id, "space_limit"):
                total -= candidate.bytes
                done.clips_deleted += 1

    @staticmethod
    def _delete_quietly(storage: ObjectStore, keys: list[str]) -> None:
        try:
            storage.delete(keys)
        except ProviderError:
            logger.warning("Storage kept the files of a deleted clip")


def used(context: Context) -> int:
    """Bytes this mode's clips and photos take in storage (pieces of clips included)."""
    with context.db.session() as session:
        clips = session.scalar(
            select(func.coalesce(func.sum(Recording.bytes), 0)).where(
                Recording.state != ClipState.DELETED
            )
        )
        pieces = session.scalar(
            select(func.coalesce(func.sum(RecordingPiece.size), 0))
            .join(Recording, Recording.id == RecordingPiece.recording_id)
            .where(Recording.object_key.is_not(None))
        )
        photos = session.scalar(
            select(func.coalesce(func.sum(PackagePhoto.bytes), 0)).where(
                PackagePhoto.deleted_at.is_(None), PackagePhoto.object_key.is_not(None)
            )
        )
    return int(clips or 0) + int(pieces or 0) + int(photos or 0)
