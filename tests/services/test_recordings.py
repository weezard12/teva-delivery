"""Packing clips: pieces arrive, a clip ends, the media worker joins it and deletes old ones."""

import itertools
import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import ClipEnd, ClipState
from teva_delivery.domain.errors import ServiceError
from teva_delivery.domain.media import new_id, piece_key
from teva_delivery.persistence.models import AuditEvent, Recording, RecordingPiece
from teva_delivery.providers.object_store import LocalObjectStore
from teva_delivery.providers.video import VideoTools
from teva_delivery.services.container import Services
from teva_delivery.services.media_worker import GIGABYTE, MediaWorker
from teva_delivery.services.recordings import ClipFinish, ClipStart, ClipView
from teva_delivery.services.views import FulfillmentView

from ..support import ADMIN, DANA, YOSSI


def no_ffmpeg() -> VideoTools:
    tools = VideoTools()
    tools.ffmpeg = None
    tools.ffprobe = None
    return tools


def media_worker(services: Services, video: VideoTools | None = None, cap: int = 0) -> MediaWorker:
    return MediaWorker(lambda: [services.context], video or no_ffmpeg(), cap_gb=lambda: cap)


@pytest.fixture
def filming(services: Services) -> Services:
    services.sync.run()
    services.context.runtime.update({"recording": True}, actor="test", now=services.context.now())
    return services


def opened(services: Services) -> FulfillmentView:
    view = services.work.next(DANA).fulfillment
    assert view is not None
    return view


def start(services: Services, view: FulfillmentView, clip_id: str | None = None) -> str:
    clip_id = clip_id or new_id()
    now = services.context.now()
    services.recordings.start(
        DANA,
        clip_id,
        ClipStart(
            fulfillment_id=view.id,
            mime="video/webm;codecs=vp8",
            station="שולחן 1",
            started_at=now,
            sent_at=now,
        ),
    )
    return clip_id


def finish(
    services: Services, clip_id: str, pieces: int, reason: ClipEnd = ClipEnd.ORDER_CHANGED
) -> ClipView:
    now = services.context.now()
    return services.recordings.finish(
        DANA, clip_id, ClipFinish(pieces=pieces, ended_at=now, sent_at=now, reason=reason)
    )


def clip_row(services: Services, clip_id: str) -> Recording:
    with services.context.db.session() as session:
        clip = session.get(Recording, clip_id)
        assert clip is not None
        session.expunge(clip)
        return clip


def storage(services: Services) -> LocalObjectStore:
    found = services.context.providers.media
    assert isinstance(found, LocalObjectStore)
    return found


def test_the_package_view_says_when_to_film(filming: Services) -> None:
    view = opened(filming)
    assert view.recording is True
    filming.context.runtime.update({"recording": False}, actor="t", now=filming.context.now())
    assert filming.work.show(DANA, view.id).recording is False


def test_a_clip_is_joined_once_every_piece_arrived(filming: Services) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    for seq, data in enumerate([b"first-", b"second-", b"third"]):
        received = filming.recordings.piece(DANA, clip_id, seq, data)
        assert received.stored and received.state is ClipState.RECORDING
    ended = finish(filming, clip_id, 3)
    assert ended.state is ClipState.UPLOADED
    assert ended.order_ids == [order.id for order in view.orders]

    done = media_worker(filming).run_once()
    assert done.joined == 1
    clip = clip_row(filming, clip_id)
    assert clip.state == ClipState.READY
    assert clip.object_key is not None and clip.bytes == len(b"first-second-third")
    # Without ffmpeg the pieces are kept as they came: still playable, not seekable.
    assert clip.seekable is False
    video, mime, ranges = filming.recordings.video(clip_id)
    assert b"".join(video.chunks) == b"first-second-third" and ranges and mime == "video/webm"
    part, _, _ = filming.recordings.video(clip_id, 6, 11)
    assert (b"".join(part.chunks), part.total) == (b"second", 18)

    # The pieces go once the clip is joined.
    media_worker(filming).run_once()
    with filming.context.db.session() as session:
        assert session.scalars(select(RecordingPiece)).all() == []
    assert not (storage(filming).root / "demo" / "pieces" / clip_id).exists() or not any(
        (storage(filming).root / "demo" / "pieces" / clip_id).iterdir()
    )


def test_a_piece_sent_twice_is_kept_once(filming: Services) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    assert filming.recordings.piece(DANA, clip_id, 0, b"abc").stored
    again = filming.recordings.piece(DANA, clip_id, 0, b"abc")
    assert (again.stored, again.pieces) == (False, 1)
    with pytest.raises(ServiceError) as error:
        filming.recordings.piece(DANA, clip_id, 0, b"other")
    assert error.value.code == "recording_piece_conflict"


def test_starting_the_same_clip_again_says_what_arrived(filming: Services) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    filming.recordings.piece(DANA, clip_id, 0, b"a")
    filming.recordings.piece(DANA, clip_id, 2, b"c")
    now = filming.context.now()
    again = filming.recordings.start(
        DANA,
        clip_id,
        ClipStart(fulfillment_id=view.id, mime="video/webm", started_at=now, sent_at=now),
    )
    assert again.received == [0, 2] and again.store == "demo"


def test_pieces_in_any_order_and_a_late_one(filming: Services) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    filming.recordings.piece(DANA, clip_id, 2, b"c")
    filming.recordings.piece(DANA, clip_id, 0, b"a")
    assert finish(filming, clip_id, 3).state is ClipState.RECORDING
    assert filming.recordings.piece(DANA, clip_id, 1, b"b").state is ClipState.UPLOADED
    with pytest.raises(ServiceError) as error:
        filming.recordings.piece(DANA, clip_id, 3, b"d")
    assert error.value.code == "recording_piece_invalid"
    media_worker(filming).run_once()
    video, _, _ = filming.recordings.video(clip_id)
    assert b"".join(video.chunks) == b"abc"


def test_a_quiet_clip_is_joined_from_what_came_and_again_when_the_rest_comes(
    filming: Services, clock: ManualClock
) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    filming.recordings.piece(DANA, clip_id, 0, b"a")
    filming.recordings.piece(DANA, clip_id, 2, b"c")
    # While it arrives, the pieces play one after another.
    video, _, ranges = filming.recordings.video(clip_id)
    assert (b"".join(video.chunks), ranges) == (b"ac", False)
    clock.advance(31 * 60)
    assert media_worker(filming).run_once().joined == 1
    clip = clip_row(filming, clip_id)
    assert clip.state == ClipState.PARTIAL and clip.end_reason == ClipEnd.TIMEOUT
    # The screen comes back with the rest.
    filming.recordings.piece(DANA, clip_id, 1, b"b")
    assert finish(filming, clip_id, 3).state is ClipState.UPLOADED
    media_worker(filming).run_once()
    clip = clip_row(filming, clip_id)
    assert clip.state == ClipState.READY and clip.error_code is None
    video, _, _ = filming.recordings.video(clip_id)
    assert b"".join(video.chunks) == b"abc"


def test_a_clip_with_nothing_in_it_is_empty(filming: Services, clock: ManualClock) -> None:
    view = opened(filming)
    assert finish(filming, start(filming, view), 0).state is ClipState.EMPTY
    quiet = start(filming, view)
    clock.advance(31 * 60)
    assert media_worker(filming).run_once().closed == 1
    assert clip_row(filming, quiet).state == ClipState.EMPTY


def test_only_the_packer_of_the_package_films_it(filming: Services) -> None:
    view = opened(filming)
    now = filming.context.now()
    body = ClipStart(fulfillment_id=view.id, mime="video/webm", started_at=now, sent_at=now)
    with pytest.raises(ServiceError) as error:
        filming.recordings.start(YOSSI, new_id(), body)
    assert error.value.code == "recording_not_yours"
    clip_id = start(filming, view)
    with pytest.raises(ServiceError) as error:
        filming.recordings.piece(YOSSI, clip_id, 0, b"x")
    assert error.value.code == "recording_not_yours"
    # An admin may (a manager packing in a pinch).
    now = filming.context.now()
    filming.recordings.start(
        ADMIN,
        new_id(),
        ClipStart(fulfillment_id=view.id, mime="video/webm", started_at=now, sent_at=now),
    )


def test_no_clip_starts_while_recording_is_off_or_has_no_storage(services: Services) -> None:
    services.sync.run()
    view = opened(services)
    now = services.context.now()
    body = ClipStart(fulfillment_id=view.id, mime="video/webm", started_at=now, sent_at=now)
    with pytest.raises(ServiceError) as error:
        services.recordings.start(DANA, new_id(), body)
    assert error.value.code == "recording_off"
    services.context.runtime.update({"recording": True}, actor="t", now=now)
    services.context.providers.media = None
    with pytest.raises(ServiceError) as error:
        services.recordings.start(DANA, new_id(), body)
    assert error.value.code == "storage_not_configured"


def test_a_video_type_the_service_does_not_keep_is_refused(filming: Services) -> None:
    view = opened(filming)
    now = filming.context.now()
    with pytest.raises(ServiceError) as error:
        filming.recordings.start(
            DANA,
            new_id(),
            ClipStart(fulfillment_id=view.id, mime="text/html", started_at=now, sent_at=now),
        )
    assert error.value.code == "recording_type_invalid"
    with pytest.raises(ServiceError) as error:
        filming.recordings.piece(DANA, "not-a-uuid", 0, b"x")
    assert error.value.code == "recording_not_found"


def test_the_screens_clock_is_moved_to_the_services(filming: Services) -> None:
    view = opened(filming)
    now = filming.context.now()
    clip_id = new_id()
    # The screen's clock is an hour fast.
    filming.recordings.start(
        DANA,
        clip_id,
        ClipStart(
            fulfillment_id=view.id,
            mime="video/webm",
            started_at=now + timedelta(minutes=59),
            sent_at=now + timedelta(hours=1),
        ),
    )
    assert clip_row(filming, clip_id).started_at == now - timedelta(minutes=1)


def test_old_clips_are_deleted_with_their_files(filming: Services, clock: ManualClock) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    filming.recordings.piece(DANA, clip_id, 0, b"a")
    finish(filming, clip_id, 1)
    media_worker(filming).run_once()
    key = clip_row(filming, clip_id).object_key
    assert key is not None and (storage(filming).root / key).is_file()
    filming.context.runtime.update({"recording_days": 2}, actor="t", now=filming.context.now())
    clock.advance(3 * 24 * 3600)
    assert media_worker(filming).run_once().clips_deleted == 1
    clip = clip_row(filming, clip_id)
    assert clip.state == ClipState.DELETED and clip.object_key is None
    assert not (storage(filming).root / key).exists()
    with pytest.raises(ServiceError) as error:
        filming.recordings.video(clip_id)
    assert error.value.code == "recording_not_found"
    with filming.context.db.session() as session:
        actions = set(session.scalars(select(AuditEvent.action)))
    assert {"recording.started", "recording.joined", "recording.deleted"} <= actions


def test_over_the_space_limit_the_oldest_clips_go(filming: Services, clock: ManualClock) -> None:
    view = opened(filming)
    clips = []
    for _ in range(3):
        clip_id = start(filming, view)
        filming.recordings.piece(DANA, clip_id, 0, b"x")
        finish(filming, clip_id, 1)
        clips.append(clip_id)
        clock.advance(60)
    media_worker(filming).run_once()
    with filming.context.db.session(write=True) as session:
        for clip_id in clips:
            row = session.get(Recording, clip_id)
            assert row is not None
            row.bytes = GIGABYTE // 2
    # 1.5 GB of clips over a 1 GB limit: the oldest one goes.
    assert media_worker(filming, cap=1).run_once().clips_deleted == 1
    states = [clip_row(filming, clip_id).state for clip_id in clips]
    assert states == [ClipState.DELETED, ClipState.READY, ClipState.READY]


def test_a_piece_is_never_left_without_its_row(filming: Services, tmp_path: Path) -> None:
    view = opened(filming)
    clip_id = start(filming, view)
    filming.recordings.piece(DANA, clip_id, 0, b"a")
    path = storage(filming).root / piece_key("demo", clip_id, 0)
    assert path.read_bytes() == b"a"


def webm(tmp_path: Path, seconds: int = 3) -> bytes:
    target = tmp_path / "source.webm"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=size=160x120:rate=10:duration={seconds}",
            "-c:v",
            "libvpx",
            "-b:v",
            "200k",
            "-f",
            "webm",
            str(target),
        ],
        check=True,
        timeout=60,
    )
    return target.read_bytes()


# CI installs ffmpeg and sets TEVA_TEST_FFMPEG=required, so there this test never skips.
@pytest.mark.skipif(
    shutil.which("ffmpeg") is None and os.environ.get("TEVA_TEST_FFMPEG") != "required",
    reason="needs ffmpeg",
)
def test_ffmpeg_makes_a_clip_a_player_can_seek_in(filming: Services, tmp_path: Path) -> None:
    data = webm(tmp_path)
    # Cut anywhere, as a recorder's pieces are: together they are the stream.
    cuts = [0, len(data) // 3, 2 * len(data) // 3, len(data)]
    view = opened(filming)
    clip_id = start(filming, view)
    for seq, (first, last) in enumerate(itertools.pairwise(cuts)):
        filming.recordings.piece(DANA, clip_id, seq, data[first:last])
    finish(filming, clip_id, 3)
    media_worker(filming, VideoTools()).run_once()
    clip = clip_row(filming, clip_id)
    assert clip.state == ClipState.READY and clip.seekable
    assert clip.duration_ms is not None and 2500 <= clip.duration_ms <= 3500
    assert clip.poster_key is not None
    poster = filming.recordings.poster(clip_id)
    assert poster[:3] == b"\xff\xd8\xff"
