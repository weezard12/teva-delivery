"""Clips and photos over HTTP: the packing screen's uploads and the admins' review."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from teva_delivery.app import create_app, services_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.media import new_id
from teva_delivery.services.container import Services
from teva_delivery.services.media_worker import MediaWorker

from ..services.test_recordings import no_ffmpeg
from ..support import ADMIN_TOKEN, auth_service, headers, make_settings

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"\xff\xd9"


@pytest.fixture
def client(tmp_path: Path, clock: ManualClock) -> Iterator[TestClient]:
    settings = make_settings(
        tmp_path, auth_disabled=False, auth_url="http://auth.internal", auth_service_key="k" * 40
    )
    app = create_app(
        settings, clock=clock, auth_transport=httpx.MockTransport(auth_service), start_worker=False
    )
    with TestClient(app) as test_client:
        services_of(app).sync.run()
        yield test_client


def services(client: TestClient) -> Services:
    return services_of(client.app)  # type: ignore[arg-type]


def settings(client: TestClient, **changes: Any) -> None:
    response = client.patch(
        "/api/v1/settings", json={"changes": changes}, headers=headers(ADMIN_TOKEN)
    )
    assert response.status_code == 200, response.json()


def test_info_says_what_the_screens_may_film(client: TestClient) -> None:
    media = client.get("/api/v1/info", headers=headers()).json()["media"]
    assert media["storage"] and not media["recording"] and not media["photo"]
    assert media["piece_seconds"] == 5
    settings(client, recording=True, package_photo=True, photo_email=True)
    media = client.get("/api/v1/info", headers=headers()).json()["media"]
    assert media["recording"] and media["photo"] and media["photo_email"]
    assert not media["photo_required"] and media["mail_sends"]


def test_a_clip_over_http(client: TestClient, clock: ManualClock) -> None:
    settings(client, recording=True)
    work = client.post("/api/v1/work/next", headers=headers()).json()["fulfillment"]
    assert work["recording"] is True
    clip_id = new_id()
    now = clock().isoformat()
    started = client.put(
        f"/api/v1/media/recordings/{clip_id}",
        json={
            "fulfillment_id": work["id"],
            "mime": "video/webm;codecs=vp8",
            "started_at": now,
            "sent_at": now,
        },
        headers=headers(),
    )
    assert started.status_code == 200 and started.json()["store"] == "demo"
    for seq, data in enumerate([b"0123", b"4567", b"89"]):
        piece = client.put(
            f"/api/v1/media/recordings/{clip_id}/pieces/{seq}?store=demo",
            files={"piece": ("piece", data, "application/octet-stream")},
            headers=headers(),
        )
        assert piece.status_code == 200 and piece.json()["stored"]
    ended = client.post(
        f"/api/v1/media/recordings/{clip_id}/finish",
        json={"pieces": 3, "ended_at": now, "sent_at": now, "reason": "order_changed"},
        headers=headers(),
    )
    assert ended.json()["state"] == "uploaded"

    # Packers do not watch clips; admins do.
    video_path = f"/api/v1/media/recordings/{clip_id}/video"
    assert client.get(video_path, headers=headers()).status_code == 403
    MediaWorker(lambda: [services(client).context], no_ffmpeg(), cap_gb=lambda: 0).run_once()
    whole = client.get(video_path, headers=headers(ADMIN_TOKEN))
    assert whole.status_code == 200 and whole.content == b"0123456789"
    assert whole.headers["accept-ranges"] == "bytes"
    assert whole.headers["content-type"] == "video/webm"
    part = client.get(video_path, headers={**headers(ADMIN_TOKEN), "Range": "bytes=4-7"})
    assert part.status_code == 206 and part.content == b"4567"
    assert part.headers["content-range"] == "bytes 4-7/10"
    tail = client.get(video_path, headers={**headers(ADMIN_TOKEN), "Range": "bytes=8-"})
    assert tail.content == b"89" and tail.headers["content-range"] == "bytes 8-9/10"
    beyond = client.get(video_path, headers={**headers(ADMIN_TOKEN), "Range": "bytes=50-"})
    assert beyond.status_code == 416

    # The review finds the package by its order number, with the clip and the products.
    order_id = work["orders"][0]["id"]
    found = client.get(
        f"/api/v1/media/packages?order_id={order_id}", headers=headers(ADMIN_TOKEN)
    ).json()
    [entry] = found["entries"]
    assert entry["fulfillment_id"] == work["id"] and entry["clips"] == 1
    detail = client.get(
        f"/api/v1/media/packages/{work['id']}?store=demo", headers=headers(ADMIN_TOKEN)
    ).json()
    assert [clip["id"] for clip in detail["clips"]] == [clip_id]
    assert {line["title"] for line in detail["lines"]} == {line["title"] for line in work["lines"]}
    assert any(event["kind"] == "claimed" for event in detail["events"])
    assert client.get("/api/v1/media/packages", headers=headers()).status_code == 403
    usage = client.get("/api/v1/media/usage", headers=headers(ADMIN_TOKEN)).json()
    assert usage["stores"][0]["clips"] == 1 and usage["total_bytes"] >= 10


def test_a_piece_too_large_is_refused(client: TestClient) -> None:
    response = client.put(
        f"/api/v1/media/recordings/{new_id()}/pieces/0",
        files={"piece": ("piece", b"x" * (8 * 1024 * 1024 + 1), "application/octet-stream")},
        headers=headers(),
    )
    assert response.status_code == 413
    assert response.json()["code"] == "recording_piece_too_large"


def test_a_photo_over_http(client: TestClient) -> None:
    settings(client, package_photo=True)
    work = client.post("/api/v1/work/next", headers=headers()).json()["fulfillment"]
    assert work["photo"]["enabled"] and not work["photo"]["required"]
    taken = client.post(
        f"/api/v1/media/fulfillments/{work['id']}/photo",
        files={"image": ("photo.jpg", JPEG, "image/jpeg")},
        headers=headers(),
    )
    assert taken.status_code == 200, taken.json()
    photo = taken.json()["photo"]
    assert photo["state"] == "draft"
    image = client.get(f"/api/v1/media/photos/{photo['id']}", headers=headers())
    assert image.status_code == 200 and image.content == JPEG
    confirmed = client.post(
        f"/api/v1/fulfillments/{work['id']}/actions",
        json={"action": "confirm_package_photo", "photo_id": photo["id"]},
        headers=headers(),
    ).json()
    assert confirmed["fulfillment"]["photo"]["confirmed"]["id"] == photo["id"]
    wrong = client.post(
        f"/api/v1/media/fulfillments/{work['id']}/photo",
        files={"image": ("photo.jpg", b"GIF89a", "image/gif")},
        headers=headers(),
    )
    assert wrong.json()["code"] in ("photo_invalid", "photo_decided")
