"""Packing clips and package photos: limits, storage keys and the customer email, without I/O.

A clip is one visit of the packing screen to one order. The screen cuts its video into short
pieces, keeps each piece until the service has it, and says when the clip ended; the service
joins the pieces into one file. Storage keys name the mode, the date and the clip's own ID,
never a customer.
"""

import html
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

# How long each piece is: what the screen loses at most if the device dies before uploading.
PIECE_SECONDS = 5
MAX_PIECE_BYTES = 8 * 1024 * 1024
# About 27 hours of 5-second pieces: far more than one visit to an order.
MAX_PIECES = 20_000
MAX_PHOTO_BYTES = 6 * 1024 * 1024
# A clip ends after this long without a packing action; the next action starts a new one.
IDLE_MINUTES = 15
# A clip whose screen sent nothing for this long is closed with what arrived.
STALE_MINUTES = 30
# The mock store's clips are practice: kept a week, whatever the retention setting says.
MOCK_CLIP_DAYS = 7
STATION_MAX = 60

_VIDEO = re.compile(r"(video/(?:webm|mp4|x-matroska))(\s*;\s*codecs=\"?[A-Za-z0-9.,\- ]{1,80}\"?)?")
_EXTENSIONS = {"video/webm": "webm", "video/mp4": "mp4", "video/x-matroska": "mkv"}
_EMAIL = re.compile(r"[^@\s<>\"',;]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")


def video_type(mime: str) -> str | None:
    """The recorder's type as it is kept (``video/webm;codecs=vp8``), or ``None`` when it is
    not a video the service keeps."""
    match = _VIDEO.fullmatch(mime.strip().lower())
    if match is None:
        return None
    codecs = (match.group(2) or "").replace(" ", "").replace('"', "")
    return match.group(1) + codecs


def base_type(mime: str) -> str:
    return mime.split(";", 1)[0].strip().lower()


def extension(mime: str) -> str:
    return _EXTENSIONS.get(base_type(mime), "webm")


def media_id(value: str) -> str | None:
    """A clip's or a photo's ID as the screen made it (a UUID), in one spelling."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def new_id() -> str:
    return str(uuid.uuid4())


def clip_key(store: str, clip_id: str, started_at: datetime, mime: str) -> str:
    return f"{store}/recordings/{started_at:%Y/%m/%d}/{clip_id}.{extension(mime)}"


def poster_key(store: str, clip_id: str, started_at: datetime) -> str:
    return f"{store}/recordings/{started_at:%Y/%m/%d}/{clip_id}.jpg"


def piece_key(store: str, clip_id: str, seq: int) -> str:
    return f"{store}/pieces/{clip_id}/{seq:06d}"


def photo_key(store: str, photo_id: str, taken_at: datetime) -> str:
    return f"{store}/photos/{taken_at:%Y/%m}/{photo_id}.jpg"


def is_jpeg(data: bytes) -> bool:
    return data[:3] == b"\xff\xd8\xff"


def valid_email(address: str | None) -> bool:
    return bool(address) and _EMAIL.fullmatch((address or "").strip()) is not None


def mask_email(address: str | None) -> str | None:
    """``c•••@gmail.com``: enough for a person to recognise the address, not to use it."""
    if not valid_email(address):
        return None
    local, _, domain = (address or "").strip().rpartition("@")
    return f"{local[:1]}•••@{domain.lower()}"


# The customer email. An admin edits the subject and the text on the settings screen.
NAME_FIELD = "{שם}"
ORDER_FIELD = "{מספר הזמנה}"
DEFAULT_SUBJECT = "ההזמנה שלך מלוין טבע בדרך אליך"
DEFAULT_BODY = (
    "שלום {שם},\n"
    "הזמנה {מספר הזמנה} נארזה ויוצאת אליך. כך נראתה החבילה לפני שסגרנו אותה.\n"
    "תודה שקנית אצלנו,\n"
    "לוין טבע"
)
PHOTO_CID = "package-photo"


@dataclass(frozen=True, slots=True)
class EmailProduct:
    title: str
    quantity: int


@dataclass(frozen=True, slots=True)
class PackageEmail:
    subject: str
    text: str
    html: str


def first_name(customer_name: str | None) -> str:
    words = (customer_name or "").split()
    return words[0] if words else ""


def fill(template: str, *, name: str, order_id: str) -> str:
    """The template with the customer's first name and the order number in place. Without a
    name, "שלום {שם}," reads "שלום,"."""
    text = template.replace(NAME_FIELD, name).replace(ORDER_FIELD, order_id)
    text = re.sub(r"[ \t]+([,.!?])", r"\1", text)
    return re.sub(r"[ \t]{2,}", " ", text)


def package_email(
    subject: str,
    body: str,
    *,
    customer_name: str | None,
    order_id: str,
    products: Sequence[EmailProduct],
) -> PackageEmail:
    """The subject, the plain text and the HTML (right to left, the photo inside it)."""
    name = first_name(customer_name)
    filled_subject = " ".join(fill(subject, name=name, order_id=order_id).split())
    text = fill(body, name=name, order_id=order_id).strip()
    listed = [f"{product.title} × {product.quantity}" for product in products]
    plain = text + ("\n\nמה ארזנו:\n" + "\n".join(f"- {line}" for line in listed) if listed else "")
    paragraphs = "".join(
        f'<p style="margin:0 0 12px">{html.escape(line)}</p>'
        for line in text.splitlines()
        if line.strip()
    )
    cell = "padding:4px 8px;border-bottom:1px solid #e5e5e5"
    rows = "".join(
        f'<tr><td style="{cell}">{html.escape(product.title)}</td>'
        f'<td style="{cell};text-align:center">{product.quantity}</td></tr>'
        for product in products
    )
    table = (
        '<table style="border-collapse:collapse;margin:16px 0;font-size:14px">'
        '<tr><th style="padding:4px 8px;text-align:right">מוצר</th>'
        '<th style="padding:4px 8px">כמות</th></tr>'
        f"{rows}</table>"
        if rows
        else ""
    )
    page = (
        '<!doctype html><html lang="he" dir="rtl"><body style="margin:0;padding:16px;'
        'font-family:Arial,Helvetica,sans-serif;color:#222;background:#fff">'
        f'<div dir="rtl" style="max-width:600px;margin:0 auto;text-align:right">{paragraphs}'
        f'<img src="cid:{PHOTO_CID}" alt="החבילה שלך לפני הסגירה" '
        'style="display:block;max-width:100%;height:auto;border-radius:8px;margin:16px 0">'
        f"{table}</div></body></html>"
    )
    return PackageEmail(subject=filled_subject, text=plain, html=page)
