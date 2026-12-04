"""Engine-neutral download contract: errors, results, the engine protocol and
shared helpers.

Engines (:class:`~.pytubefix_downloader.PytubefixDownloader`, and
:class:`~.rapidapi_downloader.RapidApiDownloader` behind
:class:`FallbackDownloader`) are blocking; callers run them through
``asyncio.to_thread``.
"""

import logging
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..schemas import Format, VideoInfo

YOUTUBE_WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
PROBE_CACHE_TTL_SECONDS = 600
MP3_BITRATE = "192k"
# Our-side failures of the primary engine that the fallback engine may fix.
FALLBACK_CODES = frozenset({"bot_check", "download_failed"})

log = logging.getLogger(__name__)

ProgressCallback = Callable[[float], None]
FfmpegRunner = Callable[[Sequence[str]], None]


class DownloaderError(Exception):
    """A download engine failure mapped to a stable API error code."""

    def __init__(self, code: str, message: str, *, client_error: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        # True: the video itself is the problem (422). False: our side (502).
        self.client_error = client_error


class Cancelled(Exception):
    """Raised when a job is cancelled while its download is running."""


@dataclass(slots=True)
class DownloadResult:
    path: Path
    title: str
    actual_height: int | None


class VideoDownloader(Protocol):
    """What routes and the job runner need from a download engine."""

    def probe(self, video_id: str) -> VideoInfo: ...

    def download(
        self,
        video_id: str,
        fmt: Format,
        dest: Path,
        on_progress: ProgressCallback,
        is_cancelled: Callable[[], bool] = ...,
    ) -> DownloadResult: ...


class ProbeCache:
    """Thread-safe ``video_id -> VideoInfo`` cache with a fixed TTL."""

    def __init__(self, now: Callable[[], float], ttl: float = PROBE_CACHE_TTL_SECONDS) -> None:
        self._now = now
        self._ttl = ttl
        self._entries: dict[str, tuple[float, VideoInfo]] = {}
        self._lock = threading.Lock()

    def get(self, video_id: str) -> VideoInfo | None:
        with self._lock:
            now = self._now()
            for key, (stamp, _) in list(self._entries.items()):
                if now - stamp > self._ttl:
                    del self._entries[key]
            entry = self._entries.get(video_id)
        return entry[1] if entry else None

    def put(self, info: VideoInfo) -> None:
        with self._lock:
            self._entries[info.video_id] = (self._now(), info)


def not_downloadable_reason(
    *, live: bool, duration: int | None, max_duration: int
) -> str | None:
    if live:
        return "live"
    if duration is None:
        return "unknown_duration"
    if duration > max_duration:
        return "too_long"
    return None


def _clean_message(message: str) -> str:
    # Drop "ERROR: " and "[extractor] <id>: " prefixes; keep the reason.
    message = message.removeprefix("ERROR: ").strip()
    if message.startswith("[") and ": " in message:
        message = message.split(": ", 1)[1]
    return message[:300]


def watch_url(video_id: str) -> str:
    return YOUTUBE_WATCH_URL.format(video_id=video_id)


# -------------------------------------------------------------------- ffmpeg
def run_ffmpeg(args: Sequence[str]) -> None:
    try:
        subprocess.run(args, check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr.decode(errors="replace").strip().splitlines()
        reason = stderr[-1] if stderr else f"exit code {exc.returncode}"
        raise DownloaderError(
            "download_failed", f"ffmpeg failed: {reason}"[:300], client_error=False
        ) from exc


def mp3_ffmpeg_args(src: Path, out: Path) -> list[str]:
    return [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
        "-vn", "-c:a", "libmp3lame", "-b:a", MP3_BITRATE, str(out),
    ]


# ------------------------------------------------------------------ fallback
def _should_fall_back(error: DownloaderError) -> bool:
    return not error.client_error and error.code in FALLBACK_CODES


class FallbackDownloader:
    """Runs ``primary``; when it fails on our side (``bot_check`` or
    ``download_failed``) runs ``fallback``.

    Client errors (the video is the problem), ``Cancelled`` and
    ``ffmpeg_missing`` never reach the fallback. When both engines fail, a
    client error from the fallback wins (it says something about the video);
    otherwise the primary's error is reported.
    """

    def __init__(self, primary: VideoDownloader, fallback: VideoDownloader) -> None:
        self.primary = primary
        self.fallback = fallback

    def probe(self, video_id: str) -> VideoInfo:
        try:
            return self.primary.probe(video_id)
        except DownloaderError as primary_error:
            if not _should_fall_back(primary_error):
                raise
            log.warning("probe.fallback video_id=%s code=%s", video_id, primary_error.code)
            try:
                return self.fallback.probe(video_id)
            except DownloaderError as exc:
                raise self._both_failed("probe", video_id, primary_error, exc) from exc

    def download(
        self,
        video_id: str,
        fmt: Format,
        dest: Path,
        on_progress: ProgressCallback,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> DownloadResult:
        best = 0.0

        def clamped(value: float) -> None:
            # Shared by both engines, so the job's progress never goes backwards.
            nonlocal best
            if value > best:
                best = value
                on_progress(value)

        try:
            return self.primary.download(video_id, fmt, dest, clamped, is_cancelled)
        except DownloaderError as primary_error:
            if not _should_fall_back(primary_error):
                raise
            log.warning("download.fallback video_id=%s code=%s", video_id, primary_error.code)
            (dest / f"{video_id}.{fmt.ext}").unlink(missing_ok=True)
            try:
                return self.fallback.download(video_id, fmt, dest, clamped, is_cancelled)
            except DownloaderError as exc:
                raise self._both_failed("download", video_id, primary_error, exc) from exc

    @staticmethod
    def _both_failed(
        action: str, video_id: str, primary_error: DownloaderError, error: DownloaderError
    ) -> DownloaderError:
        if error.client_error:
            return error
        log.warning(
            "%s.fallback_failed video_id=%s code=%s message=%s",
            action, video_id, error.code, error.message,
        )
        return primary_error
