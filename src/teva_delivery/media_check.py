"""``python -m teva_delivery.media_check``: check the media storage, ffmpeg and the mail server.

Checks for the person setting up packing clips and photos (``deploy/setup-recordings.sh`` and
``deploy/setup-mail.sh`` run them in the service's container), with the service's own settings:

- ``storage``: writes a small object to the bucket, reads it back by range, deletes it, and
  says whether ffmpeg is there to join clips. Exit 0 when all of it worked.
- ``mail ADDRESS``: sends a short test email to ADDRESS through the configured provider.

Settings to try before they are stored can come on standard input as ``TEVA_STORAGE_*=value``
or ``TEVA_MAIL_*=value`` lines (so a key or a password never appears in a process list); they
override the service's own.

Nothing is printed that holds a key, a password or the server's own words.
Exit status: 0 worked; 1 did not work; 2 wrong use.
"""

import argparse
import sys
from collections.abc import Sequence
from typing import Any

from pydantic import ValidationError

from .core.config import Settings
from .domain.errors import ProviderError
from .domain.media import new_id, valid_email
from .domain.ports import MailMessage
from .providers.factory import build_mailer, build_media
from .providers.video import VideoTools

EXPLANATIONS = {
    "storage_unavailable": "The storage server did not answer, or refused the keys or the bucket.",
    "storage_not_found": "The test object was not there when read back.",
    "storage_range": "The storage server does not serve ranges of an object.",
    "mail_unavailable": "The mail server could not be reached.",
    "mail_auth_failed": "The mail server refused the user name or password.",
    "mail_refused": "The mail server refused the sender or the address.",
    "mail_uncertain": "The connection broke while sending: the message may or may not arrive.",
}


def say(text: str, *, error: bool = False) -> None:
    (sys.stderr if error else sys.stdout).write(text + "\n")


def failed(what: str, error: ProviderError) -> int:
    say(f"{what}: {error.code}. {EXPLANATIONS.get(error.code, '')}".rstrip(), error=True)
    return 1


def check_storage(settings: Settings, video: VideoTools | None = None) -> int:
    store = build_media(settings)
    if store is None:
        say("No media storage is configured (TEVA_STORAGE_URL).", error=True)
        return 1
    key = f"checks/{new_id()}"
    try:
        store.check()
        store.put(key, b"teva-delivery media check", content_type="text/plain")
        part = store.get(key, start=5, end=12)
        if b"".join(part.chunks) != b"delivery":
            say("The storage gave back other bytes than were written.", error=True)
            return 1
        store.delete([key])
    except ProviderError as error:
        return failed("Storage", error)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    where = (
        f"bucket {settings.storage_bucket}"
        if settings.storage_url is not None
        else f"the demo folder {settings.media_directory}"
    )
    say(f"Storage works: wrote, read and deleted a test object in {where}.")
    tools = video or VideoTools()
    if tools.available:
        say("ffmpeg is installed: clips are joined into files a player can seek in.")
    else:
        say("ffmpeg is missing: clips are kept as recorded (they play, seeking is poor).")
    return 0


def check_mail(settings: Settings, address: str) -> int:
    if not valid_email(address):
        say("That is not an email address.", error=True)
        return 2
    mailer = build_mailer(settings)
    if mailer is None or settings.mail_provider == "none":
        say("No mail provider is configured (TEVA_MAIL_PROVIDER).", error=True)
        return 1
    message = MailMessage(
        to=address,
        subject="בדיקה ממערכת המחסן של לוין טבע",
        text="זו הודעת בדיקה. אם היא הגיעה, שליחת התמונות ללקוחות מוכנה.",
        html='<div dir="rtl"><p>זו הודעת בדיקה. שליחת התמונות ללקוחות מוכנה.</p></div>',
    )
    try:
        mailer.send(message)
    except ProviderError as error:
        return failed("Mail", error)
    say("The test email was handed to the mail server. Check that it arrived (and not as spam).")
    return 0


def overrides(text: str, prefix: str) -> dict[str, Any]:
    """``TEVA_<prefix>*=value`` lines to try before they are stored."""
    values: dict[str, Any] = {}
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        name = name.strip()
        if sep and name.startswith(f"TEVA_{prefix}"):
            values[name.removeprefix("TEVA_").lower()] = value.strip()
    return values


def main(argv: Sequence[str] | None = None, stdin: str | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teva_delivery.media_check",
        description="Check the media storage and ffmpeg, or the mail server.",
    )
    sub = parser.add_subparsers(dest="what", required=True)
    sub.add_parser("storage", help="write, read and delete a test object; look for ffmpeg")
    mail = sub.add_parser("mail", help="send a test email")
    mail.add_argument("address")
    args = parser.parse_args(argv)
    given = stdin if stdin is not None else ("" if sys.stdin.isatty() else sys.stdin.read())
    try:
        if args.what == "storage":
            return check_storage(Settings(**overrides(given, "STORAGE_")))
        return check_mail(Settings(**overrides(given, "MAIL_")), args.address.strip())
    except ValidationError as error:
        # Field names, or the rule a combination broke (our own words); never the values.
        problems = sorted(
            {str(item["loc"][0]) if item["loc"] else item["msg"] for item in error.errors()}
        )
        say(f"The settings are not valid: {'; '.join(problems)}.", error=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
