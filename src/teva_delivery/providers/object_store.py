"""The media storage: packing clips and package photos.

Live mode keeps them in an S3 bucket (Garage next to the service, or any S3 server), demo mode
in a folder. The browser never reaches the storage: uploads and playback go through the
service, which checks the sign-in first. Keys and errors never hold a customer's details, and
the bucket's keys never reach a log.
"""

import logging
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import boto3
from boto3.exceptions import Boto3Error
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from ..domain.errors import ProviderError
from ..domain.ports import StoredObject

logger = logging.getLogger("teva_delivery.storage")

CHUNK = 256 * 1024
# What boto3 raises: the server's refusal, a connection that failed, a transfer that broke.
S3_ERRORS = (ClientError, BotoCoreError, Boto3Error, OSError)


def _clip(total: int, start: int | None, end: int | None) -> tuple[int, int]:
    first = 0 if start is None else start
    last = total - 1 if end is None else min(end, total - 1)
    if first < 0 or first > last:
        raise ProviderError("storage_range", retryable=False, sent=False)
    return first, last


class LocalObjectStore:
    """A folder: demo mode and the tests."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        parts = key.split("/")
        if not key or any(part in ("", ".", "..") for part in parts):
            raise ProviderError("storage_key_invalid", retryable=False, sent=False)
        return self.root.joinpath(*parts)

    def put(self, key: str, data: bytes, *, content_type: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(path.name + ".partial")
        partial.write_bytes(data)
        partial.replace(path)

    def put_file(self, key: str, path: str, *, content_type: str) -> None:
        target = self._path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        shutil.copyfile(path, partial)
        partial.replace(target)

    def get(self, key: str, *, start: int | None = None, end: int | None = None) -> StoredObject:
        path = self._path(key)
        if not path.is_file():
            raise ProviderError("storage_not_found", retryable=False, sent=False)
        total = path.stat().st_size
        if total == 0:
            return StoredObject(iter(()), 0, 0, "application/octet-stream")
        first, last = _clip(total, start, end)

        def chunks() -> Iterator[bytes]:
            with path.open("rb") as handle:
                handle.seek(first)
                left = last - first + 1
                while left > 0:
                    data = handle.read(min(CHUNK, left))
                    if not data:
                        return
                    left -= len(data)
                    yield data

        return StoredObject(chunks(), last - first + 1, total, "application/octet-stream")

    def download(self, key: str, path: str) -> None:
        source = self._path(key)
        if not source.is_file():
            raise ProviderError("storage_not_found", retryable=False, sent=False)
        shutil.copyfile(source, path)

    def delete(self, keys: Sequence[str]) -> None:
        for key in keys:
            self._path(key).unlink(missing_ok=True)

    def check(self) -> None:
        if not self.root.is_dir():
            raise ProviderError("storage_unavailable", retryable=True, sent=False)


class S3ObjectStore:
    """An S3 bucket through boto3, path-style, as Garage and other S3 servers expect."""

    def __init__(
        self, endpoint: str, bucket: str, *, region: str, access_key: str, secret_key: str
    ) -> None:
        self.bucket = bucket
        self._client: Any = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                # Not every S3 server takes the checksums newer boto3 versions add by default.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"max_attempts": 3, "mode": "standard"},
                connect_timeout=5,
                read_timeout=60,
            ),
        )

    def _failed(self, error: Exception, *, sent: bool) -> ProviderError:
        code = _error_code(error)
        if code in ("NoSuchKey", "404", "NotFound"):
            return ProviderError("storage_not_found", retryable=False, sent=False)
        # The error's text can name the endpoint and the key: only its type and S3 code.
        logger.warning(
            "The media storage refused a request",
            extra={"event": {"error": type(error).__name__, "s3_code": code}},
        )
        return ProviderError("storage_unavailable", retryable=True, sent=sent)

    def put(self, key: str, data: bytes, *, content_type: str) -> None:
        try:
            self._client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentType=content_type
            )
        except S3_ERRORS as error:
            raise self._failed(error, sent=True) from None

    def put_file(self, key: str, path: str, *, content_type: str) -> None:
        try:
            self._client.upload_file(
                path, self.bucket, key, ExtraArgs={"ContentType": content_type}
            )
        except S3_ERRORS as error:
            raise self._failed(error, sent=True) from None

    def get(self, key: str, *, start: int | None = None, end: int | None = None) -> StoredObject:
        arguments: dict[str, Any] = {"Bucket": self.bucket, "Key": key}
        if start is not None or end is not None:
            arguments["Range"] = f"bytes={start or 0}-{'' if end is None else end}"
        try:
            answer = self._client.get_object(**arguments)
        except S3_ERRORS as error:
            if _error_code(error) == "InvalidRange":
                raise ProviderError("storage_range", retryable=False, sent=False) from None
            raise self._failed(error, sent=False) from None
        length = int(answer.get("ContentLength") or 0)
        total = length
        content_range = str(answer.get("ContentRange") or "")
        if "/" in content_range:
            tail = content_range.rsplit("/", 1)[1]
            total = int(tail) if tail.isdigit() else length
        body = answer["Body"]
        return StoredObject(
            body.iter_chunks(CHUNK),
            length,
            total,
            str(answer.get("ContentType") or "application/octet-stream"),
            close=body.close,
        )

    def download(self, key: str, path: str) -> None:
        try:
            self._client.download_file(self.bucket, key, path)
        except S3_ERRORS as error:
            raise self._failed(error, sent=False) from None

    def delete(self, keys: Sequence[str]) -> None:
        for start in range(0, len(keys), 1000):
            batch = [{"Key": key} for key in keys[start : start + 1000]]
            try:
                answer = self._client.delete_objects(
                    Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True}
                )
            except S3_ERRORS as error:
                raise self._failed(error, sent=True) from None
            # A key that was not there is no error; any other refusal is.
            refused = [
                item
                for item in answer.get("Errors", [])
                if str(item.get("Code", "")) not in ("NoSuchKey", "")
            ]
            if refused:
                logger.warning(
                    "Storage kept objects it was asked to delete",
                    extra={"event": {"count": len(refused), "code": str(refused[0].get("Code"))}},
                )
                raise ProviderError("storage_unavailable", retryable=True, sent=True)

    def check(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except S3_ERRORS as error:
            raise self._failed(error, sent=False) from None

    def close(self) -> None:
        self._client.close()


def _error_code(error: Exception) -> str:
    response = getattr(error, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code", ""))
    return ""
