"""Joining a clip's pieces into one file a player can seek in, with ffmpeg and no re-encoding.

The browser's recorder writes a stream with no index and no length: played as it is, it shows
no duration and seeking barely works. ffmpeg copies the same frames into a file that has both
(about a second of work for ten minutes of video), and takes a poster frame for the list.
Without ffmpeg, or when it fails, the joined pieces are kept as they are: still playable.
"""

import logging
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ..domain.media import base_type, extension

logger = logging.getLogger("teva_delivery.video")

TIMEOUT_SECONDS = 600


@dataclass(frozen=True, slots=True)
class JoinedClip:
    path: Path
    size: int
    # Rewritten by ffmpeg, so a player can seek in it.
    seekable: bool
    duration_ms: int | None
    poster: Path | None


class VideoTools:
    def __init__(self, ffmpeg: str | None = None, ffprobe: str | None = None) -> None:
        self.ffmpeg = ffmpeg if ffmpeg is not None else shutil.which("ffmpeg")
        self.ffprobe = ffprobe if ffprobe is not None else shutil.which("ffprobe")

    @property
    def available(self) -> bool:
        return self.ffmpeg is not None

    def _run(self, arguments: list[str]) -> bool:
        try:
            # The arguments are the service's own: fixed options and paths it made.
            done = subprocess.run(  # noqa: S603
                arguments,
                capture_output=True,
                timeout=TIMEOUT_SECONDS,
                check=False,
                stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as error:
            logger.warning("ffmpeg could not run", extra={"event": {"error": type(error).__name__}})
            return False
        return done.returncode == 0

    def join(self, pieces: Sequence[Path], mime: str, workdir: Path) -> JoinedClip:
        """One file from the pieces, in order. ``pieces`` may have gaps: what is there is kept."""
        suffix = extension(mime)
        raw = workdir / f"raw.{suffix}"
        with raw.open("wb") as target:
            for piece in pieces:
                with piece.open("rb") as source:
                    shutil.copyfileobj(source, target, 1024 * 1024)
        result = raw
        seekable = False
        if self.ffmpeg is not None and raw.stat().st_size > 0:
            joined = workdir / f"clip.{suffix}"
            arguments = [
                self.ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-fflags",
                "+genpts+discardcorrupt",
                "-i",
                str(raw),
                "-map",
                "0",
                "-c",
                "copy",
            ]
            if base_type(mime) == "video/mp4":
                arguments += ["-movflags", "+faststart"]
            arguments.append(str(joined))
            if self._run(arguments) and joined.is_file() and joined.stat().st_size > 0:
                result = joined
                seekable = True
            else:
                logger.warning("A clip was kept as recorded: ffmpeg could not rewrite it")
        return JoinedClip(
            path=result,
            size=result.stat().st_size,
            seekable=seekable,
            duration_ms=self.duration_ms(result) if seekable else None,
            poster=self.poster(result, workdir) if seekable else None,
        )

    def duration_ms(self, path: Path) -> int | None:
        if self.ffprobe is None:
            return None
        try:
            done = subprocess.run(  # noqa: S603 - fixed options and the service's own path
                [
                    self.ffprobe,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(path),
                ],
                capture_output=True,
                timeout=60,
                check=False,
                stdin=subprocess.DEVNULL,
                text=True,
            )
        except OSError, subprocess.SubprocessError:
            return None
        try:
            seconds = float(done.stdout.strip())
        except ValueError:
            return None
        return round(seconds * 1000) if seconds > 0 else None

    def poster(self, path: Path, workdir: Path) -> Path | None:
        if self.ffmpeg is None:
            return None
        poster = workdir / "poster.jpg"
        for offset in ("1", "0"):
            arguments = [
                self.ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                offset,
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                "scale=480:-2",
                str(poster),
            ]
            if self._run(arguments) and poster.is_file() and poster.stat().st_size > 0:
                return poster
        return None
