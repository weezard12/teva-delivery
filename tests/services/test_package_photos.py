"""The package photo at the end of packing, and the email that takes it to the customer."""

from pathlib import Path

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, EventKind, JobKind, JobState, PhotoState
from teva_delivery.domain.errors import ProviderError, ServiceError
from teva_delivery.domain.hebrew.commands import OrderContext, parse
from teva_delivery.domain.hebrew.hands_free import parse_hands_free
from teva_delivery.domain.hebrew.matcher import Target
from teva_delivery.persistence.models import Job, Order, PackagePhoto, PackingEvent
from teva_delivery.providers.mail import DemoMailer
from teva_delivery.providers.object_store import LocalObjectStore
from teva_delivery.services.container import Services
from teva_delivery.services.views import FulfillmentView

from ..live import LiveStores, opened
from ..support import DANA, YOSSI, act, pack_everything, settle
from .test_recordings import media_worker

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"


def turn_on(services: Services, **changes: object) -> None:
    values = {"package_photo": True, "package_photo_required": True, "photo_email": True}
    values.update(changes)  # type: ignore[arg-type]
    services.context.runtime.update(values, actor="test", now=services.context.now())


@pytest.fixture
def photographing(services: Services) -> Services:
    services.sync.run()
    turn_on(services)
    return services


def packed_view(services: Services) -> FulfillmentView:
    view = services.work.next(DANA).fulfillment
    assert view is not None
    pack_everything(services, DANA, view)
    return view


def mailer(services: Services) -> DemoMailer:
    found = services.context.providers.mailer
    assert isinstance(found, DemoMailer)
    return found


def email_jobs(services: Services) -> list[Job]:
    with services.context.db.session() as session:
        rows = session.scalars(select(Job).where(Job.kind == JobKind.CUSTOMER_EMAIL))
        return list(rows)


def test_everything_is_off_until_an_admin_turns_it_on(services: Services) -> None:
    services.sync.run()
    config = services.context.config()
    assert not (config.recording or config.package_photo or config.photo_email)
    assert not config.package_photo_required
    view = packed_view(services)
    assert view.photo is None
    with pytest.raises(ServiceError) as error:
        act(services, DANA, view.id, Action.TAKE_PACKAGE_PHOTO)
    assert error.value.code == "photos_off"
    assert act(services, DANA, view.id, Action.COMPLETE_ORDER).ok
    assert email_jobs(services) == []


def test_with_the_photo_required_finishing_waits_for_it(
    photographing: Services, clock: ManualClock
) -> None:
    view = packed_view(photographing)
    assert view.photo is not None and view.photo.required and not view.photo.done
    with pytest.raises(ServiceError) as error:
        act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    assert error.value.code == "photo_required"

    taking = act(photographing, DANA, view.id, Action.TAKE_PACKAGE_PHOTO)
    assert taking.data == {"camera": "photo"}
    taken = photographing.photos.upload(DANA, view.id, JPEG)
    assert taken.fulfillment.photo is not None
    assert taken.fulfillment.photo.draft is not None
    assert photographing.photos.image(DANA, taken.photo.id) == JPEG

    kept = act(photographing, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    assert kept.fulfillment is not None and kept.fulfillment.photo is not None
    assert kept.fulfillment.photo.done and kept.fulfillment.photo.confirmed is not None
    # Nothing is sent before the order is marked packed.
    assert email_jobs(photographing) == []

    done = act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    assert done.ok and "במייל" in done.speech
    settle(photographing, clock)
    sent = mailer(photographing).sent
    assert len(sent) == 1
    with photographing.context.db.session() as session:
        order = session.get(Order, view.orders[0].id)
        assert order is not None and sent[0].to == order.email
    assert sent[0].attachments[0].data == JPEG
    assert view.orders[0].id in sent[0].subject or view.orders[0].id in sent[0].text
    [job] = email_jobs(photographing)
    assert job.state == JobState.SUCCEEDED and not job.dry_run
    assert job.result is not None and "•" in job.result["to"]


def test_another_photo_replaces_the_draft(photographing: Services) -> None:
    view = packed_view(photographing)
    first = photographing.photos.upload(DANA, view.id, JPEG)
    second = photographing.photos.upload(DANA, view.id, JPEG + b"2")
    with photographing.context.db.session() as session:
        states = {photo.id: photo.state for photo in session.scalars(select(PackagePhoto))}
    assert states == {first.photo.id: PhotoState.DISCARDED, second.photo.id: PhotoState.DRAFT}
    # The media worker deletes the image of the one taken again.
    assert media_worker(photographing).run_once().photos_deleted == 1
    with pytest.raises(ServiceError):
        photographing.photos.image(DANA, first.photo.id)
    act(photographing, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO, photo_id=second.photo.id)
    with pytest.raises(ServiceError) as error:
        photographing.photos.upload(DANA, view.id, JPEG)
    assert error.value.code == "photo_decided"


def test_no_photo_with_a_reason(photographing: Services, clock: ManualClock) -> None:
    view = packed_view(photographing)
    with pytest.raises(ServiceError) as error:
        act(photographing, DANA, view.id, Action.SKIP_PACKAGE_PHOTO, reason=" ")
    assert error.value.code == "photo_reason_required"
    skipped = act(photographing, DANA, view.id, Action.SKIP_PACKAGE_PHOTO, reason="המצלמה לא עובדת")
    assert skipped.fulfillment is not None and skipped.fulfillment.photo is not None
    assert skipped.fulfillment.photo.done and skipped.fulfillment.photo.skipped is not None
    assert act(photographing, DANA, view.id, Action.COMPLETE_ORDER).ok
    settle(photographing, clock)
    assert email_jobs(photographing) == [] and mailer(photographing).sent == []
    with photographing.context.db.session() as session:
        kinds = set(session.scalars(select(PackingEvent.kind)))
    assert EventKind.PHOTO_SKIPPED in kinds


def test_a_photo_that_is_not_a_jpeg_or_too_big_is_refused(photographing: Services) -> None:
    view = packed_view(photographing)
    with pytest.raises(ServiceError) as error:
        photographing.photos.upload(DANA, view.id, b"<html>")
    assert error.value.code == "photo_invalid"
    with pytest.raises(ServiceError) as error:
        photographing.photos.upload(DANA, view.id, JPEG + b"x" * (7 * 1024 * 1024))
    assert error.value.code == "photo_too_large"
    with pytest.raises(ServiceError) as error:
        photographing.photos.upload(YOSSI, view.id, JPEG)
    assert error.value.code in ("not_claimed", "fulfillment_locked")


def test_without_photo_required_an_order_finishes_without_one(photographing: Services) -> None:
    turn_on(photographing, package_photo_required=False)
    view = packed_view(photographing)
    assert view.photo is not None and not view.photo.required
    assert act(photographing, DANA, view.id, Action.COMPLETE_ORDER).ok
    assert email_jobs(photographing) == []


def test_photo_email_off_keeps_the_photo_and_sends_nothing(
    photographing: Services, clock: ManualClock
) -> None:
    turn_on(photographing, photo_email=False)
    view = packed_view(photographing)
    photographing.photos.upload(DANA, view.id, JPEG)
    act(photographing, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    settle(photographing, clock)
    assert email_jobs(photographing) == []


def test_the_email_setting_needs_the_photo(services: Services) -> None:
    with pytest.raises(ServiceError) as error:
        services.context.runtime.update(
            {"photo_email": True}, actor="test", now=services.context.now()
        )
    assert error.value.code == "settings_invalid" and "צילום החבילה" in error.value.message


def complete_with_photo(services: Services) -> FulfillmentView:
    view = packed_view(services)
    services.photos.upload(DANA, view.id, JPEG)
    act(services, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    return view


def test_a_send_whose_answer_was_lost_is_never_repeated(
    photographing: Services, clock: ManualClock
) -> None:
    mailer(photographing).fail_with = ProviderError("mail_uncertain", retryable=False, sent=True)
    complete_with_photo(photographing)
    settle(photographing, clock)
    [job] = email_jobs(photographing)
    assert (job.state, job.last_error, job.attempts) == (JobState.UNCERTAIN, "mail_uncertain", 1)
    mailer(photographing).fail_with = None
    settle(photographing, clock, rounds=20, step=600)
    assert mailer(photographing).sent == []


def test_a_mail_server_that_is_down_is_tried_again(
    photographing: Services, clock: ManualClock
) -> None:
    mailer(photographing).fail_with = ProviderError("mail_unavailable", retryable=True, sent=False)
    complete_with_photo(photographing)
    settle(photographing, clock, rounds=1)
    [job] = email_jobs(photographing)
    assert job.state == JobState.PENDING and job.last_error == "mail_unavailable"
    mailer(photographing).fail_with = None
    settle(photographing, clock, rounds=6, step=600)
    assert len(mailer(photographing).sent) == 1
    [job] = email_jobs(photographing)
    assert job.state == JobState.SUCCEEDED


def test_an_order_without_an_email_gets_none(photographing: Services, clock: ManualClock) -> None:
    view = packed_view(photographing)
    with photographing.context.db.session(write=True) as session:
        for order in session.scalars(select(Order).where(Order.fulfillment_id == view.id)):
            order.email = "not an address"
    photographing.photos.upload(DANA, view.id, JPEG)
    act(photographing, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    settle(photographing, clock)
    assert email_jobs(photographing) == [] and mailer(photographing).sent == []


def test_a_reopened_package_needs_a_new_photo_and_mails_once(
    photographing: Services, clock: ManualClock
) -> None:
    view = complete_with_photo(photographing)
    act(photographing, DANA, view.id, Action.REOPEN_ORDER)
    reopened = photographing.work.show(DANA, view.id)
    assert reopened.photo is not None and not reopened.photo.done
    with pytest.raises(ServiceError) as error:
        act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    assert error.value.code == "photo_required"
    photographing.photos.upload(DANA, view.id, JPEG)
    act(photographing, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(photographing, DANA, view.id, Action.COMPLETE_ORDER)
    settle(photographing, clock)
    # One email per order, ever.
    assert len(email_jobs(photographing)) == len(view.orders)
    assert len(mailer(photographing).sent) == len(view.orders)


def test_an_email_waits_while_the_order_is_reopened(
    photographing: Services, clock: ManualClock
) -> None:
    view = complete_with_photo(photographing)
    act(photographing, DANA, view.id, Action.REOPEN_ORDER)
    settle(photographing, clock, rounds=2)
    assert mailer(photographing).sent == []
    [job] = email_jobs(photographing)
    assert job.state == JobState.PENDING and job.last_error == "order_not_finished"


def test_safe_mode_and_the_mock_store_never_send(live: LiveStores, tmp_path: Path) -> None:
    for store in ("safe", "mock"):
        services = live(store)
        services.context.providers.media = LocalObjectStore(tmp_path / f"media-{store}")
        services.context.providers.mailer = DemoMailer()
        turn_on(services)
        view = opened(services)
        pack_everything(services, DANA, view)
        services.photos.upload(DANA, view.id, JPEG)
        act(services, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
        act(services, DANA, view.id, Action.COMPLETE_ORDER)
        settle(services, live.clock)
        jobs = email_jobs(services)
        assert jobs and all(job.dry_run and job.state == JobState.SUCCEEDED for job in jobs)
        assert mailer(services).sent == []


def test_normal_mode_sends(live: LiveStores, tmp_path: Path) -> None:
    services = live()
    services.context.providers.media = LocalObjectStore(tmp_path / "media")
    services.context.providers.mailer = DemoMailer()
    turn_on(services)
    view = opened(services)
    pack_everything(services, DANA, view)
    services.photos.upload(DANA, view.id, JPEG)
    act(services, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    settle(services, live.clock)
    assert len(mailer(services).sent) == len(view.orders)


def test_normal_mode_whose_writes_are_off_records_the_email(
    live: LiveStores, tmp_path: Path
) -> None:
    services = live(writes=False)
    services.context.providers.media = LocalObjectStore(tmp_path / "media")
    services.context.providers.mailer = DemoMailer()
    turn_on(services)
    view = opened(services)
    pack_everything(services, DANA, view)
    services.photos.upload(DANA, view.id, JPEG)
    act(services, DANA, view.id, Action.CONFIRM_PACKAGE_PHOTO)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    settle(services, live.clock)
    assert mailer(services).sent == []
    assert all(job.dry_run for job in email_jobs(services))


LINES = (
    Target.build(1, "line", "סבון זית טבעי", ["סבון זית טבעי"]),
    Target.build(2, "line", "מסגרת לתמונה", ["מסגרת לתמונה"]),
)
ORDER = OrderContext(LINES, (), open_lines=frozenset({1, 2}))


@pytest.mark.parametrize(
    ("transcript", "action"),
    [
        ("צלם", Action.TAKE_PACKAGE_PHOTO),
        ("תצלם את החבילה", Action.TAKE_PACKAGE_PHOTO),
        ("צלם שוב", Action.TAKE_PACKAGE_PHOTO),
        ("אשר תמונה", Action.CONFIRM_PACKAGE_PHOTO),
        ("תאשר את התמונה", Action.CONFIRM_PACKAGE_PHOTO),
        ("שמור את התמונה", Action.CONFIRM_PACKAGE_PHOTO),
    ],
)
def test_the_photo_by_voice(transcript: str, action: Action) -> None:
    for result in (parse(transcript, ORDER), parse_hands_free(transcript, ORDER)):
        assert [command.action for command in result.commands] == [action], transcript


def test_a_product_named_like_a_photo_stays_a_product() -> None:
    result = parse("שמתי מסגרת לתמונה", ORDER)
    assert [(command.action, command.target_id) for command in result.commands] == [
        (Action.CONFIRM_PRODUCT, 2)
    ]
    assert parse("מה עם התמונה?", ORDER).commands == () or all(
        command.action is not Action.CONFIRM_PACKAGE_PHOTO
        for command in parse("מה עם התמונה?", ORDER).commands
    )
