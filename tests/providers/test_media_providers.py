"""The media storage (a folder, or S3 through boto3) and the mail providers."""

import logging
import os
import smtplib
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from typing import Any, ClassVar

import pytest
from botocore.stub import Stubber

from teva_delivery.domain.errors import ProviderError
from teva_delivery.domain.media import (
    DEFAULT_BODY,
    DEFAULT_SUBJECT,
    PHOTO_CID,
    EmailProduct,
    mask_email,
    package_email,
    valid_email,
    video_type,
)
from teva_delivery.domain.ports import MailAttachment, MailMessage
from teva_delivery.providers.mail import SmtpMailer, build_message
from teva_delivery.providers.object_store import LocalObjectStore, S3ObjectStore

CUSTOMER = "customer.name@example.com"


def test_a_folder_keeps_objects_and_reads_ranges(tmp_path: Path) -> None:
    store = LocalObjectStore(tmp_path / "media")
    store.put("demo/recordings/2026/12/05/a.webm", b"0123456789", content_type="video/webm")
    whole = store.get("demo/recordings/2026/12/05/a.webm")
    assert (b"".join(whole.chunks), whole.length, whole.total) == (b"0123456789", 10, 10)
    part = store.get("demo/recordings/2026/12/05/a.webm", start=2, end=4)
    assert (b"".join(part.chunks), part.length, part.total) == (b"234", 3, 10)
    tail = store.get("demo/recordings/2026/12/05/a.webm", start=7)
    assert b"".join(tail.chunks) == b"789"
    with pytest.raises(ProviderError) as error:
        store.get("demo/recordings/2026/12/05/a.webm", start=10)
    assert error.value.code == "storage_range"
    target = tmp_path / "copy"
    store.download("demo/recordings/2026/12/05/a.webm", str(target))
    assert target.read_bytes() == b"0123456789"
    store.delete(["demo/recordings/2026/12/05/a.webm", "demo/never/was"])
    with pytest.raises(ProviderError) as error:
        store.get("demo/recordings/2026/12/05/a.webm")
    assert error.value.code == "storage_not_found"


@pytest.mark.parametrize("key", ["../outside", "demo/../../x", "/etc/passwd", "a//b", ""])
def test_a_folder_refuses_keys_that_leave_it(tmp_path: Path, key: str) -> None:
    store = LocalObjectStore(tmp_path / "media")
    with pytest.raises(ProviderError) as error:
        store.put(key, b"x", content_type="application/octet-stream")
    assert error.value.code == "storage_key_invalid"


def s3() -> S3ObjectStore:
    return S3ObjectStore(
        "http://storage.test:3900",
        "teva-packing",
        region="garage",
        access_key="GKtest",
        secret_key="not-a-real-secret",
    )


def test_s3_answers_become_provider_codes(caplog: pytest.LogCaptureFixture) -> None:
    store = s3()
    with Stubber(store._client) as stub:
        stub.add_client_error("get_object", "NoSuchKey", http_status_code=404)
        stub.add_client_error("get_object", "InvalidRange", http_status_code=416)
        stub.add_client_error(
            "put_object", "AccessDenied", "denied for teva-packing/secret/key", 403
        )
        with pytest.raises(ProviderError) as error:
            store.get("demo/a")
        assert error.value.code == "storage_not_found"
        with pytest.raises(ProviderError) as error:
            store.get("demo/a", start=99)
        assert error.value.code == "storage_range"
        with caplog.at_level(logging.WARNING), pytest.raises(ProviderError) as error:
            store.put("demo/a", b"x", content_type="image/jpeg")
        assert (error.value.code, error.value.sent) == ("storage_unavailable", True)
    # The server's text (which can name keys and the endpoint) is never logged.
    [record] = [entry for entry in caplog.records if entry.name == "teva_delivery.storage"]
    assert record.__dict__["event"]["s3_code"] == "AccessDenied"
    assert "denied for" not in str(record.__dict__)


def test_s3_delete_reports_keys_it_kept() -> None:
    store = s3()
    with Stubber(store._client) as stub:
        stub.add_response(
            "delete_objects",
            {"Errors": [{"Key": "demo/a", "Code": "AccessDenied", "Message": "no"}]},
        )
        stub.add_response("delete_objects", {"Errors": [{"Key": "demo/b", "Code": "NoSuchKey"}]})
        with pytest.raises(ProviderError) as error:
            store.delete(["demo/a"])
        assert error.value.code == "storage_unavailable"
        store.delete(["demo/b"])


@pytest.mark.s3
def test_a_real_s3_server(tmp_path: Path) -> None:
    """CI runs Garage next to the tests (TEVA_TEST_S3_*); the same calls as production."""
    url = os.environ.get("TEVA_TEST_S3_URL")
    if not url:
        pytest.skip("TEVA_TEST_S3_URL is not set")
    store = S3ObjectStore(
        url,
        os.environ["TEVA_TEST_S3_BUCKET"],
        region=os.environ.get("TEVA_TEST_S3_REGION", "garage"),
        access_key=os.environ["TEVA_TEST_S3_ACCESS_KEY"],
        secret_key=os.environ["TEVA_TEST_S3_SECRET_KEY"],
    )
    try:
        store.check()
        key = "test/recordings/clip.webm"
        store.put(key, b"0123456789", content_type="video/webm")
        assert b"".join(store.get(key).chunks) == b"0123456789"
        part = store.get(key, start=3, end=5)
        assert (b"".join(part.chunks), part.length, part.total) == (b"345", 3, 10)
        source = tmp_path / "joined.webm"
        source.write_bytes(b"x" * (9 * 1024 * 1024))
        store.put_file("test/recordings/big.webm", str(source), content_type="video/webm")
        copy = tmp_path / "copy.webm"
        store.download("test/recordings/big.webm", str(copy))
        assert copy.stat().st_size == 9 * 1024 * 1024
        store.delete([key, "test/recordings/big.webm", "test/never/was"])
        with pytest.raises(ProviderError) as error:
            store.get(key)
        assert error.value.code == "storage_not_found"
    finally:
        store.close()


def test_recorder_types() -> None:
    assert video_type('video/webm; codecs="vp8, opus"') == "video/webm;codecs=vp8,opus"
    assert video_type("video/mp4;codecs=avc1.42E01E") == "video/mp4;codecs=avc1.42e01e"
    assert video_type("video/x-matroska") == "video/x-matroska"
    assert video_type("text/html") is None
    assert video_type("video/webm;codecs=<script>") is None


def test_the_customer_email_is_filled_and_escaped() -> None:
    email = package_email(
        DEFAULT_SUBJECT,
        DEFAULT_BODY,
        customer_name="דנה <b>כהן</b>",
        order_id="40312",
        products=[EmailProduct("סבון & זית", 2)],
    )
    assert "40312" in email.text and "דנה" in email.text
    assert "<b>" not in email.html and "&amp;" in email.html
    assert f"cid:{PHOTO_CID}" in email.html and 'dir="rtl"' in email.html
    assert "סבון & זית × 2" in email.text


def test_addresses() -> None:
    assert valid_email(CUSTOMER) and not valid_email("no at sign") and not valid_email(None)
    assert mask_email(CUSTOMER) == "c•••@example.com"


def message() -> MailMessage:
    return MailMessage(
        to=CUSTOMER,
        subject="ההזמנה שלך בדרך",
        text="שלום",
        html=f'<p>שלום</p><img src="cid:{PHOTO_CID}">',
        attachments=(MailAttachment("package.jpg", "image/jpeg", b"\xff\xd8\xffjpeg", PHOTO_CID),),
        message_id="<teva-photo.1@levinteva.co.il>",
    )


def test_the_message_carries_the_photo_inside_the_html() -> None:
    built = build_message(message(), sender="shop@levinteva.co.il", sender_name="לוין טבע")
    parsed = message_from_bytes(built.as_bytes())
    types = [part.get_content_type() for part in parsed.walk()]
    assert types == [
        "multipart/alternative",
        "text/plain",
        "multipart/related",
        "text/html",
        "image/jpeg",
    ]
    assert parsed["Message-ID"] == "<teva-photo.1@levinteva.co.il>"
    image = next(part for part in parsed.walk() if part.get_content_type() == "image/jpeg")
    assert image["Content-ID"] == f"<{PHOTO_CID}>"


class FakeSmtp:
    """smtplib.SMTP as the tests script it."""

    instances: ClassVar[list[FakeSmtp]] = []
    connect_error: Exception | None = None
    login_error: Exception | None = None
    send_error: Exception | None = None
    quit_error: Exception | None = None

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        if FakeSmtp.connect_error is not None:
            raise FakeSmtp.connect_error
        self.sent: list[EmailMessage] = []
        self.logged_in: tuple[str, str] | None = None
        FakeSmtp.instances.append(self)

    def starttls(self, **kwargs: Any) -> None:
        pass

    def login(self, user: str, password: str) -> None:
        if FakeSmtp.login_error is not None:
            raise FakeSmtp.login_error
        self.logged_in = (user, password)

    def send_message(self, email: EmailMessage, **kwargs: Any) -> dict[str, Any]:
        if FakeSmtp.send_error is not None:
            raise FakeSmtp.send_error
        self.sent.append(email)
        return {}

    def quit(self) -> None:
        if FakeSmtp.quit_error is not None:
            raise FakeSmtp.quit_error

    def close(self) -> None:
        pass


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> SmtpMailer:
    FakeSmtp.instances = []
    FakeSmtp.connect_error = FakeSmtp.login_error = FakeSmtp.send_error = None
    FakeSmtp.quit_error = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    return SmtpMailer(
        "smtp.example.com",
        587,
        security="starttls",
        username="shop@levinteva.co.il",
        password="app-password",
        sender="shop@levinteva.co.il",
        sender_name="לוין טבע",
    )


def test_smtp_sends(smtp: SmtpMailer) -> None:
    receipt = smtp.send(message())
    assert receipt.provider == "smtp"
    [server] = FakeSmtp.instances
    assert server.logged_in == ("shop@levinteva.co.il", "app-password")
    assert server.sent[0]["To"] == CUSTOMER


def test_a_goodbye_that_fails_after_the_send_is_still_a_send(smtp: SmtpMailer) -> None:
    FakeSmtp.quit_error = smtplib.SMTPResponseException(421, b"bye")
    assert smtp.send(message()).provider == "smtp"


@pytest.mark.parametrize(
    ("stage", "error", "code", "sent", "retryable"),
    [
        ("connect", OSError("refused"), "mail_unavailable", False, True),
        ("login", smtplib.SMTPAuthenticationError(535, b"bad"), "mail_auth_failed", False, False),
        ("login", smtplib.SMTPServerDisconnected("gone"), "mail_unavailable", False, True),
        (
            "send",
            smtplib.SMTPRecipientsRefused({CUSTOMER: (550, b"no")}),
            "mail_refused",
            False,
            False,
        ),
        ("send", smtplib.SMTPDataError(451, b"later"), "mail_refused", False, True),
        ("send", smtplib.SMTPDataError(554, b"spam"), "mail_refused", False, False),
        ("send", smtplib.SMTPServerDisconnected("cut"), "mail_uncertain", True, False),
        ("send", TimeoutError(), "mail_uncertain", True, False),
    ],
)
def test_smtp_failures(
    smtp: SmtpMailer,
    caplog: pytest.LogCaptureFixture,
    stage: str,
    error: Exception,
    code: str,
    sent: bool,
    retryable: bool,
) -> None:
    setattr(FakeSmtp, f"{stage}_error", error)
    with caplog.at_level(logging.WARNING), pytest.raises(ProviderError) as raised:
        smtp.send(message())
    assert (raised.value.code, raised.value.sent, raised.value.retryable) == (code, sent, retryable)
    # Neither the address nor the server's words reach the log.
    logged = " ".join(str(entry.__dict__) for entry in caplog.records)
    assert CUSTOMER not in logged and "spam" not in logged


def test_the_storage_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from teva_delivery.core.config import Settings
    from teva_delivery.media_check import check_storage

    settings = Settings(_env_file=None, mode="demo", data_dir=tmp_path)  # type: ignore[call-arg]
    assert check_storage(settings) == 0
    assert "Storage works" in capsys.readouterr().out
    live = Settings(_env_file=None, mode="demo", data_dir=tmp_path, storage_url=None)  # type: ignore[call-arg]
    assert check_storage(live.model_copy(update={"mode": "live"})) == 1


def test_the_mail_check(smtp: SmtpMailer, capsys: pytest.CaptureFixture[str]) -> None:
    from teva_delivery.media_check import main

    given = "\n".join(
        [
            "TEVA_MAIL_PROVIDER=smtp",
            "TEVA_MAIL_SMTP_HOST=smtp.example.com",
            "TEVA_MAIL_FROM=shop@levinteva.co.il",
            "TEVA_MAIL_SMTP_USERNAME=shop@levinteva.co.il",
            "TEVA_MAIL_SMTP_PASSWORD=app-password",
        ]
    )
    assert main(["mail", CUSTOMER], stdin=given) == 0
    assert FakeSmtp.instances[0].sent[0]["To"] == CUSTOMER
    assert "app-password" not in capsys.readouterr().out
    assert main(["mail", "nobody"], stdin=given) == 2
    assert main(["mail", CUSTOMER], stdin="TEVA_MAIL_PROVIDER=smtp") == 2
    FakeSmtp.login_error = smtplib.SMTPAuthenticationError(535, b"bad")
    assert main(["mail", CUSTOMER], stdin=given) == 1
    assert "mail_auth_failed" in capsys.readouterr().err
