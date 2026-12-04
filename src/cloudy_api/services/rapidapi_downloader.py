"""RapidAPI ``youtube86`` download engine: the fallback behind pytubefix.

Runs only inside :class:`~.downloader.FallbackDownloader`, when pytubefix fails
on our side. The API gives no separate audio or video streams:

1. ``POST /api/youtube/links`` lists MP4 sources. 480p and above are
   ``/convert?i=...`` tasks; the only direct link is the 360p combined stream.
2. ``GET /convert?i=...`` starts a task; ``GET /status/{taskId}`` is polled
   until it is ``finished`` and carries a ``downloadUrl``.
3. The file (H.264 + AAC MP4, ready to serve) comes from a third-party host
   (``api.fileproxy.pro``), which must match ``RAPIDAPI_MEDIA_HOSTS``.

Every API call counts against the RapidAPI quota, each status poll included.
MP3 is made with ffmpeg from the smallest MP4. The key and the convert and
download URLs (long, opaque, may hold tokens) are never logged.

Implements :class:`~.downloader.VideoDownloader` (blocking).
"""

import logging
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..config import Settings
from ..schemas import Format, VideoInfo
from .downloader import (
    Cancelled,
    DownloaderError,
    DownloadResult,
    FfmpegRunner,
    ProbeCache,
    ProgressCallback,
    _clean_message,
    mp3_ffmpeg_args,
    not_downloadable_reason,
    run_ffmpeg,
    watch_url,
)

log = logging.getLogger(__name__)

LINKS_PATH = "/api/youtube/links"
CONVERT_PREFIX = "/convert?"
MEDIA_READ_TIMEOUT_SECONDS = 60
MEDIA_ATTEMPTS = 3
MEDIA_MAX_REDIRECTS = 3
CHUNK_BYTES = 64 * 1024
# Progress: 0–0.5 waiting for the conversion, 0.5–0.95 file download, then ffmpeg.
CONVERT_SHARE = 0.5
MEDIA_SHARE = 0.45
_TASK_ID = re.compile(r"^[0-9a-zA-Z_-]{1,128}$")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


@dataclass(slots=True)
class Source:
    url: str
    quality: int
    is_convert: bool


@dataclass(slots=True)
class Links:
    title: str | None
    duration: int | None
    thumbnail: str | None
    sources: list[Source]


def _failed(message: str) -> DownloaderError:
    return DownloaderError("download_failed", message, client_error=False)


class _AttemptFailed(Exception):
    """One media download attempt failed; the next one starts over."""


# ------------------------------------------------------------------ parsing
def parse_duration(value: object) -> int | None:
    """``"h:mm:ss"``, ``"m:ss"`` or ``"ss"`` → seconds."""
    if not isinstance(value, str):
        return None
    parts = value.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.isascii() and p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def _quality(entry: dict[str, Any]) -> int | None:
    for key in ("quality", "qualityNumber", "subName"):
        value = entry.get(key)
        if isinstance(value, bool):
            continue
        try:
            quality = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if quality > 0:
            return quality
    return None


def _source(entry: object) -> Source | None:
    if not isinstance(entry, dict):
        return None
    url = entry.get("url")
    quality = _quality(entry)
    if not isinstance(url, str) or quality is None:
        return None
    if "mp4" not in (entry.get("extension"), entry.get("type")):
        return None
    if url.startswith(CONVERT_PREFIX):
        return Source(url=url, quality=quality, is_convert=True)
    if url.startswith("https://"):
        return Source(url=url, quality=quality, is_convert=False)
    return None


def parse_links(payload: object) -> Links:
    """The ``/links`` response: a list holding one object, or the object itself."""
    if isinstance(payload, list) and payload:
        payload = payload[0]
    if not isinstance(payload, dict) or not isinstance(payload.get("urls"), list):
        raise _failed("Unexpected response from the fallback API")
    meta = payload.get("meta")
    if not isinstance(meta, dict):
        meta = {}
    title = meta.get("title")
    thumbnail = payload.get("pictureUrl")
    sources = [s for s in map(_source, payload["urls"]) if s is not None]
    return Links(
        title=title.strip() or None if isinstance(title, str) else None,
        duration=parse_duration(meta.get("duration")),
        thumbnail=thumbnail if isinstance(thumbnail, str) and thumbnail else None,
        sources=sources,
    )


def pick_source(sources: list[Source], fmt: Format) -> Source:
    if fmt is Format.MP3:
        # Only the audio is kept, so take the smallest file. Converted files
        # first: the direct link is pinned to the provider's IP.
        candidates = [s for s in sources if s.is_convert] or sources
        if not candidates:
            raise DownloaderError("format_unavailable", "No audio stream is available")
        return min(candidates, key=lambda s: s.quality)
    max_height = fmt.max_height
    assert max_height is not None
    candidates = [s for s in sources if s.quality <= max_height]
    if not candidates:
        raise DownloaderError(
            "format_unavailable", f"No stream up to {max_height}p is available"
        )
    return max(candidates, key=lambda s: (s.quality, s.is_convert))


def _percent(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return min(max(float(value), 0.0), 100.0)


class _Progress:
    """Reports a value only when it is higher than the last one."""

    def __init__(self, on_progress: ProgressCallback) -> None:
        self._on_progress = on_progress
        self._best = 0.0

    def report(self, value: float) -> None:
        if value > self._best:
            self._best = value
            self._on_progress(value)


class RapidApiDownloader:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        ffmpeg_runner: FfmpegRunner = run_ffmpeg,
        which: Callable[[str], str | None] = shutil.which,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._run_ffmpeg = ffmpeg_runner
        self._which = which
        self._sleep = sleep
        self._now = now
        self._probe_cache = ProbeCache(now)
        host = settings.rapidapi_youtube_host
        key = settings.rapidapi_key.get_secret_value() if settings.rapidapi_key else ""
        # trust_env=False: no proxy or netrc from the environment.
        self._api = httpx.Client(
            base_url=f"https://{host}",
            headers={"x-rapidapi-key": key, "x-rapidapi-host": host},
            timeout=settings.rapidapi_timeout_seconds,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )
        # A separate client for the media host: it must never see the API key.
        # Redirects are followed by hand so every hop is checked.
        self._media = httpx.Client(
            headers={"accept-encoding": "identity"},
            timeout=httpx.Timeout(
                settings.rapidapi_timeout_seconds, read=MEDIA_READ_TIMEOUT_SECONDS
            ),
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    # ---------------------------------------------------------------- API
    def _call(self, method: str, url: str, **kwargs: Any) -> Any:
        """One API call (links, convert, status) → its parsed JSON body."""
        try:
            response = self._api.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            raise _failed("The fallback API timed out") from exc
        except httpx.HTTPError as exc:
            raise _failed(f"The fallback API request failed: {type(exc).__name__}") from exc

        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if status == 404 and isinstance(body, dict) and body.get("error_type") == "not_found":
            message = body.get("message")
            raise DownloaderError(
                "unavailable",
                _clean_message(message) if isinstance(message, str) and message else "Video not found",
            )
        if status in (401, 403):
            log.warning("rapidapi.auth status=%s", status)
            raise _failed("The fallback API rejected the key")
        if status == 429:
            log.warning("rapidapi.quota_exceeded")
            raise _failed("fallback quota exceeded")
        if status != 200:
            raise _failed(f"The fallback API returned {status}")
        if body is None:
            raise _failed("The fallback API returned invalid JSON")
        return body

    def _links(self, video_id: str) -> Links:
        return parse_links(self._call("POST", LINKS_PATH, json={"url": watch_url(video_id)}))

    # ----------------------------------------------------------------- probe
    def probe(self, video_id: str) -> VideoInfo:
        cached = self._probe_cache.get(video_id)
        if cached is not None:
            return cached
        links = self._links(video_id)
        reason = not_downloadable_reason(
            live=False,
            duration=links.duration,
            max_duration=self._settings.max_duration_seconds,
        )
        info = VideoInfo(
            video_id=video_id,
            title=links.title or video_id,
            duration=links.duration,
            thumbnail=links.thumbnail,
            channel=None,
            available_heights=sorted({s.quality for s in links.sources}),
            downloadable=reason is None,
            reason=reason,
        )
        self._probe_cache.put(info)
        return info

    # -------------------------------------------------------------- download
    def download(
        self,
        video_id: str,
        fmt: Format,
        dest: Path,
        on_progress: ProgressCallback,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> DownloadResult:
        # Only MP3 needs ffmpeg here: the converted MP4 is served as it comes.
        if fmt is Format.MP3 and self._which("ffmpeg") is None:
            raise DownloaderError("ffmpeg_missing", "ffmpeg not found", client_error=False)
        dest.mkdir(parents=True, exist_ok=True)
        output = dest / f"{video_id}.{fmt.ext}"
        part = dest / f"{video_id}.part.mp4"
        progress = _Progress(on_progress)
        try:
            if is_cancelled():
                raise Cancelled()
            links = self._links(video_id)
            source = pick_source(links.sources, fmt)
            title = links.title
            if source.is_convert:
                media_url, task_title = self._convert(source, progress, is_cancelled)
                title = title or task_title
            else:
                media_url = source.url
            self._fetch_media(media_url, part, video_id, progress, is_cancelled)
            if fmt is Format.MP3:
                self._run_ffmpeg(mp3_ffmpeg_args(part, output))
            else:
                part.replace(output)
        except (Cancelled, DownloaderError):
            output.unlink(missing_ok=True)
            raise
        except Exception as exc:
            output.unlink(missing_ok=True)
            log.warning(
                "rapidapi.unexpected_error video_id=%s type=%s", video_id, type(exc).__name__
            )
            raise _failed(f"Fallback download failed: {type(exc).__name__}") from exc
        finally:
            part.unlink(missing_ok=True)

        on_progress(1.0)
        return DownloadResult(
            path=output,
            title=title or video_id,
            actual_height=None if fmt is Format.MP3 else source.quality,
        )

    def _convert(
        self, source: Source, progress: _Progress, is_cancelled: Callable[[], bool]
    ) -> tuple[str, str | None]:
        """Start the conversion task and poll it → (download URL, title)."""
        # The path is sent exactly as the API gave it (already URL-encoded).
        started = self._call("GET", source.url)
        task_id = started.get("taskId") if isinstance(started, dict) else None
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise _failed("The fallback API returned no conversion task")

        deadline = self._now() + self._settings.rapidapi_convert_timeout_seconds
        while True:
            if is_cancelled():
                raise Cancelled()
            if self._now() >= deadline:
                raise _failed("The fallback conversion timed out")
            self._sleep(self._settings.rapidapi_poll_seconds)
            if is_cancelled():  # don't spend a request on a cancelled job
                raise Cancelled()
            task = self._call("GET", f"/status/{task_id}")
            if not isinstance(task, dict):
                raise _failed("Unexpected response from the fallback API")
            # The API's own "progress" stays 0; these two carry the real values.
            done = _percent(task.get("downloadProgress")) + _percent(task.get("convertProgress"))
            progress.report(done / 200 * CONVERT_SHARE)
            status = task.get("status")
            if status == "processing":
                continue
            url = task.get("downloadUrl")
            if status == "finished" and isinstance(url, str) and url:
                title = task.get("title")
                return url, title if isinstance(title, str) and title else None
            if status == "finished":
                raise _failed("The fallback conversion finished without a file")
            raise _failed(f"The fallback conversion failed: {_clean_message(str(status))}")

    # ----------------------------------------------------------------- media
    def _trusted_media_url(self, url: str) -> httpx.URL:
        try:
            parsed = httpx.URL(url)
        except (httpx.InvalidURL, TypeError) as exc:
            raise _failed("untrusted media host") from exc
        host = parsed.host.lower().rstrip(".")
        trusted = parsed.scheme == "https" and any(
            host == suffix or host.endswith("." + suffix)
            for suffix in self._settings.rapidapi_media_hosts
        )
        if not trusted:
            log.warning("rapidapi.untrusted_media_host scheme=%s host=%s", parsed.scheme, host[:100])
            raise _failed("untrusted media host")
        return parsed

    def _fetch_media(
        self,
        url: str,
        part: Path,
        video_id: str,
        progress: _Progress,
        is_cancelled: Callable[[], bool],
    ) -> None:
        self._trusted_media_url(url)  # fail before the first attempt
        # The media host ignores Range, so every attempt starts from byte 0.
        for attempt in range(1, MEDIA_ATTEMPTS + 1):
            try:
                self._fetch_media_once(url, part, progress, is_cancelled)
                return
            except (_AttemptFailed, httpx.HTTPError) as exc:
                reason = str(exc) if isinstance(exc, _AttemptFailed) else type(exc).__name__
                log.warning(
                    "rapidapi.media_attempt_failed video_id=%s attempt=%s reason=%s",
                    video_id, attempt, reason,
                )
        raise _failed(f"Fallback media download failed after {MEDIA_ATTEMPTS} attempts")

    def _fetch_media_once(
        self, url: str, part: Path, progress: _Progress, is_cancelled: Callable[[], bool]
    ) -> None:
        for _ in range(MEDIA_MAX_REDIRECTS + 1):
            target = self._trusted_media_url(url)
            with self._media.stream("GET", target) as response:
                if response.status_code in _REDIRECTS and "location" in response.headers:
                    url = str(target.join(response.headers["location"]))
                    continue
                if response.status_code != 200:
                    raise _AttemptFailed(f"status {response.status_code}")
                self._save(response, part, progress, is_cancelled)
                return
        raise _AttemptFailed("too many redirects")

    @staticmethod
    def _save(
        response: httpx.Response,
        part: Path,
        progress: _Progress,
        is_cancelled: Callable[[], bool],
    ) -> None:
        length = response.headers.get("content-length", "")
        total = int(length) if length.isascii() and length.isdigit() else None
        received = 0
        with part.open("wb") as file:  # truncates what a failed attempt left
            for chunk in response.iter_raw(CHUNK_BYTES):
                if is_cancelled():
                    raise Cancelled()
                file.write(chunk)
                received += len(chunk)
                if total:
                    progress.report(CONVERT_SHARE + min(received / total, 1.0) * MEDIA_SHARE)
        if total is not None and received != total:
            raise _AttemptFailed(f"got {received} of {total} bytes")
        if received == 0:
            raise _AttemptFailed("empty file")
