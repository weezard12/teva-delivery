"""Packing clips and package photos: the packing screen's uploads and the admins' review.

The screen registers a clip, sends its pieces and says when it ended; it names the mode the
clip was started in (``store``), so a switch of the screens meanwhile does not lose them. The
review lists and plays clips of every mode. Videos are served by range, so a player can seek.
"""

import re
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, File, Header, Query, Response, UploadFile
from fastapi.responses import StreamingResponse

from ...core.config import StoreKind
from ...domain.errors import ServiceError
from ...domain.media import MAX_PHOTO_BYTES, MAX_PIECE_BYTES, MAX_PIECES
from ...domain.ports import StoredObject
from ...services import media_review
from ...services.container import Services
from ...services.photos import PhotoTaken
from ...services.recordings import ClipFinish, ClipStart, ClipStarted, ClipView, PieceReceived
from ...services.stores import Stores
from ..dependencies import Actor, Admin, ServicesDep, StoresDep

router = APIRouter(prefix="/media")
type StoreQuery = Annotated[StoreKind | None, Query()]
type Text = Annotated[str | None, Query(min_length=1, max_length=120)]
_RANGE = re.compile(r"bytes=(\d{1,15})-(\d{0,15})")
PRIVATE = {"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff"}


def stack(stores: Stores, store: StoreKind | None) -> Services:
    """The mode a request names (a clip started before the screens switched), else the one
    the screens serve now."""
    active = stores.active()
    if store is None or store == active.context.store_kind:
        return active
    found = stores.stack_for(store)
    if found is None:
        raise ServiceError("store_unavailable")
    return found


def read_upload(upload: UploadFile, limit: int, code: str) -> bytes:
    data = upload.file.read(limit + 1)
    if len(data) > limit:
        raise ServiceError(code)
    return data


# The packing screen.


@router.put("/recordings/{clip_id}")
def start_clip(services: ServicesDep, actor: Actor, clip_id: str, body: ClipStart) -> ClipStarted:
    """Registers a clip in the store the screens serve (the same ID again answers what is here
    already). A screen that still shows the other store is refused (``store_switched``)."""
    return services.recordings.start(actor, clip_id, body)


@router.put("/recordings/{clip_id}/pieces/{seq}")
def put_piece(
    stores: StoresDep,
    actor: Actor,
    clip_id: str,
    seq: int,
    piece: Annotated[UploadFile, File()],
    store: StoreQuery = None,
) -> PieceReceived:
    if not 0 <= seq < MAX_PIECES:
        raise ServiceError("recording_piece_invalid")
    data = read_upload(piece, MAX_PIECE_BYTES, "recording_piece_too_large")
    return stack(stores, store).recordings.piece(actor, clip_id, seq, data)


@router.post("/recordings/{clip_id}/finish")
def finish_clip(
    stores: StoresDep, actor: Actor, clip_id: str, body: ClipFinish, store: StoreQuery = None
) -> ClipView:
    return stack(stores, store).recordings.finish(actor, clip_id, body)


@router.post("/fulfillments/{fulfillment_id}/photo")
def take_photo(
    services: ServicesDep,
    actor: Actor,
    fulfillment_id: int,
    image: Annotated[UploadFile, File()],
) -> PhotoTaken:
    """The photo the packer just took: a draft until it is confirmed."""
    data = read_upload(image, MAX_PHOTO_BYTES, "photo_too_large")
    return services.photos.upload(actor, fulfillment_id, data)


@router.get("/photos/{photo_id}")
def photo_image(
    stores: StoresDep, actor: Actor, photo_id: str, store: StoreQuery = None
) -> Response:
    if store is not None and not actor.admin and store != stores.active().context.store_kind:
        raise ServiceError("admin_required")
    data = stack(stores, store).photos.image(actor, photo_id)
    return Response(data, media_type="image/jpeg", headers=PRIVATE)


# The review (admins).


@router.get("/packages")
def search_packages(
    stores: StoresDep,
    actor: Admin,
    store: StoreQuery = None,
    order_id: Annotated[str | None, Query(min_length=1, max_length=40)] = None,
    customer: Text = None,
    packer: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> media_review.MediaSearch:
    contexts = media_review.search_contexts(
        stores.active().context, [entry.context for entry in stores.all()], store
    )
    return media_review.search(
        contexts,
        order_id=order_id.strip() if order_id else None,
        customer=customer,
        packer=packer,
        since=since,
        until=until,
    )


@router.get("/packages/{fulfillment_id}")
def package_media(
    stores: StoresDep, actor: Admin, fulfillment_id: int, store: StoreQuery = None
) -> media_review.MediaPackageDetail:
    return media_review.detail(stack(stores, store).context, fulfillment_id)


@router.get("/usage")
def media_usage(stores: StoresDep, actor: Admin) -> media_review.MediaUsage:
    return media_review.usage([entry.context for entry in stores.all()], stores.primary.context)


@router.get("/recordings/{clip_id}")
def clip(stores: StoresDep, actor: Admin, clip_id: str, store: StoreQuery = None) -> ClipView:
    return stack(stores, store).recordings.clip(clip_id)


@router.get("/recordings/{clip_id}/poster")
def clip_poster(
    stores: StoresDep, actor: Admin, clip_id: str, store: StoreQuery = None
) -> Response:
    data = stack(stores, store).recordings.poster(clip_id)
    return Response(data, media_type="image/jpeg", headers=PRIVATE)


def _streamed(stored: StoredObject) -> Iterator[bytes]:
    try:
        yield from stored.chunks
    finally:
        if stored.close is not None:
            stored.close()


@router.get("/recordings/{clip_id}/video")
def clip_video(
    stores: StoresDep,
    actor: Admin,
    clip_id: str,
    store: StoreQuery = None,
    range_header: Annotated[str | None, Header(alias="range")] = None,
) -> Response:
    start: int | None = None
    end: int | None = None
    match = _RANGE.fullmatch((range_header or "").strip())
    if match is not None:
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else None
        if end is not None and end < start:
            start = end = None
    recordings = stack(stores, store).recordings
    stored, mime, ranges = recordings.video(clip_id, start, end)
    headers = dict(PRIVATE)
    if not ranges:
        # Still arriving: the pieces one after another, whole.
        headers["Content-Length"] = str(stored.length)
        return StreamingResponse(_streamed(stored), media_type=mime, headers=headers)
    headers["Accept-Ranges"] = "bytes"
    headers["Content-Length"] = str(stored.length)
    if start is None:
        return StreamingResponse(_streamed(stored), media_type=mime, headers=headers)
    first = start
    last = first + stored.length - 1
    headers["Content-Range"] = f"bytes {first}-{last}/{stored.total}"
    return StreamingResponse(_streamed(stored), status_code=206, media_type=mime, headers=headers)
