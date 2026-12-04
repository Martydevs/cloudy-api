"""Engine-neutral pieces of services.downloader (the engine has its own tests)."""

import logging
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import video_info

from cloudy_api.schemas import Format, VideoInfo
from cloudy_api.services import downloader as dl
from cloudy_api.services.downloader import (
    Cancelled,
    DownloaderError,
    DownloadResult,
    FallbackDownloader,
    ProbeCache,
    mp3_ffmpeg_args,
    not_downloadable_reason,
    watch_url,
)

VIDEO_ID = "dQw4w9WgXcQ"


def test_watch_url() -> None:
    assert watch_url(VIDEO_ID) == f"https://www.youtube.com/watch?v={VIDEO_ID}"


def test_downloader_error_defaults_to_client_error() -> None:
    error = DownloaderError("private", "Private video")
    assert (error.code, error.message, error.client_error) == ("private", "Private video", True)
    assert str(error) == "Private video"
    assert DownloaderError("x", "y", client_error=False).client_error is False


# --------------------------------------------------------------- probe cache
def test_probe_cache_hits_until_ttl() -> None:
    clock = [0.0]
    cache = ProbeCache(lambda: clock[0])
    info = video_info(VIDEO_ID)
    assert cache.get(VIDEO_ID) is None

    cache.put(info)
    clock[0] = dl.PROBE_CACHE_TTL_SECONDS - 1
    assert cache.get(VIDEO_ID) is info

    clock[0] = dl.PROBE_CACHE_TTL_SECONDS + 1
    assert cache.get(VIDEO_ID) is None


def test_probe_cache_evicts_every_expired_entry() -> None:
    clock = [0.0]
    cache = ProbeCache(lambda: clock[0], ttl=10)
    cache.put(video_info("aaaaaaaaaaa"))
    clock[0] = 5
    cache.put(video_info("bbbbbbbbbbb"))
    clock[0] = 12
    # Looking up anything sweeps the stale "a" entry; "b" is still fresh.
    assert cache.get("ccccccccccc") is None
    assert set(cache._entries) == {"bbbbbbbbbbb"}
    assert cache.get("bbbbbbbbbbb") is not None


# --------------------------------------------------------- downloadable rules
@pytest.mark.parametrize(
    ("live", "duration", "reason"),
    [
        (False, 1800, None),
        (False, 1801, "too_long"),
        (False, None, "unknown_duration"),
        (True, 60, "live"),
        (True, None, "live"),
    ],
)
def test_not_downloadable_reason(live: bool, duration: int | None, reason: str | None) -> None:
    assert not_downloadable_reason(live=live, duration=duration, max_duration=1800) == reason


# ------------------------------------------------------------ error messages
def test_clean_message_strips_prefixes() -> None:
    assert dl._clean_message("ERROR: [youtube] x: Private video. Sign in") == "Private video. Sign in"
    assert dl._clean_message("ERROR: plain failure") == "plain failure"
    assert dl._clean_message("[weird no colon") == "[weird no colon"


def test_clean_message_is_trimmed() -> None:
    assert len(dl._clean_message("x" * 1000)) == 300


# -------------------------------------------------------------------- ffmpeg
def test_mp3_ffmpeg_args() -> None:
    src, out = Path("in.part.mp4"), Path("out.mp3")
    assert mp3_ffmpeg_args(src, out) == [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
        "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(out),
    ]


# ------------------------------------------------------------------ fallback
class Engine:
    """A scripted engine: reports ``progress``, then raises ``error`` or
    writes the output file."""

    def __init__(
        self,
        name: str,
        *,
        error: BaseException | None = None,
        progress: tuple[float, ...] = (),
        leave_partial: bool = False,
    ) -> None:
        self.name = name
        self.error = error
        self.progress = progress
        self.leave_partial = leave_partial
        self.downloads = 0
        self.probes = 0
        self.saw_partial: bool | None = None

    def probe(self, video_id: str) -> VideoInfo:
        self.probes += 1
        if self.error is not None:
            raise self.error
        return video_info(video_id, title=self.name)

    def download(
        self,
        video_id: str,
        fmt: Format,
        dest: Path,
        on_progress: Callable[[float], None],
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> DownloadResult:
        self.downloads += 1
        path = dest / f"{video_id}.{fmt.ext}"
        self.saw_partial = path.exists()
        for value in self.progress:
            on_progress(value)
        if self.error is not None:
            if self.leave_partial:
                path.write_bytes(b"partial")
            raise self.error
        path.write_bytes(self.name.encode())
        return DownloadResult(path=path, title=self.name, actual_height=fmt.max_height)


def our_side(code: str, message: str = "boom") -> DownloaderError:
    return DownloaderError(code, message, client_error=False)


def download(
    engine: FallbackDownloader, tmp_path: Path, fmt: Format = Format.MP4_720
) -> tuple[DownloadResult, list[float]]:
    progress: list[float] = []
    return engine.download(VIDEO_ID, fmt, tmp_path, progress.append), progress


def test_fallback_is_not_used_when_the_primary_works(tmp_path: Path) -> None:
    primary, fallback = Engine("primary", progress=(0.5, 1.0)), Engine("fallback")
    result, progress = download(FallbackDownloader(primary, fallback), tmp_path)
    assert result.title == "primary"
    assert progress == [0.5, 1.0]
    assert (fallback.downloads, fallback.probes) == (0, 0)


@pytest.mark.parametrize("code", ["bot_check", "download_failed"])
def test_falls_back_on_our_side_failures(
    tmp_path: Path, code: str, caplog: pytest.LogCaptureFixture
) -> None:
    primary = Engine("primary", error=our_side(code), leave_partial=True)
    fallback = Engine("fallback", progress=(0.3, 1.0))
    with caplog.at_level(logging.WARNING, logger=dl.__name__):
        result, progress = download(FallbackDownloader(primary, fallback), tmp_path)

    assert result.title == "fallback"
    assert result.path.read_bytes() == b"fallback"
    assert fallback.saw_partial is False  # the primary's partial output was deleted
    assert progress == [0.3, 1.0]
    assert f"download.fallback video_id={VIDEO_ID} code={code}" in caplog.messages


@pytest.mark.parametrize(
    "error",
    [
        DownloaderError("private", "Private video"),
        DownloaderError("format_unavailable", "No stream up to 720p is available"),
        # A client error keeps its meaning even under a fallback code.
        DownloaderError("download_failed", "odd", client_error=True),
        our_side("ffmpeg_missing", "ffmpeg not found"),
        Cancelled(),
    ],
)
def test_no_fallback_for_other_failures(tmp_path: Path, error: BaseException) -> None:
    primary, fallback = Engine("primary", error=error), Engine("fallback")
    engine = FallbackDownloader(primary, fallback)
    with pytest.raises(type(error)) as excinfo:
        download(engine, tmp_path)
    assert excinfo.value is error
    with pytest.raises(type(error)):
        engine.probe(VIDEO_ID)
    assert (fallback.downloads, fallback.probes) == (0, 0)


def test_both_fail_on_our_side_reports_the_primary_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    primary_error = our_side("bot_check", "Sign in to confirm you're not a bot")
    engine = FallbackDownloader(
        Engine("primary", error=primary_error),
        Engine("fallback", error=our_side("download_failed", "fallback quota exceeded")),
    )
    with caplog.at_level(logging.WARNING, logger=dl.__name__), pytest.raises(DownloaderError) as excinfo:
        download(engine, tmp_path)
    assert excinfo.value is primary_error
    assert (
        f"download.fallback_failed video_id={VIDEO_ID} code=download_failed "
        "message=fallback quota exceeded"
    ) in caplog.messages

    with pytest.raises(DownloaderError) as excinfo:
        engine.probe(VIDEO_ID)
    assert excinfo.value is primary_error


def test_fallback_client_error_wins(tmp_path: Path) -> None:
    fallback_error = DownloaderError("unavailable", "File not found")
    engine = FallbackDownloader(
        Engine("primary", error=our_side("bot_check")), Engine("fallback", error=fallback_error)
    )
    with pytest.raises(DownloaderError) as excinfo:
        download(engine, tmp_path)
    assert excinfo.value is fallback_error
    with pytest.raises(DownloaderError) as excinfo:
        engine.probe(VIDEO_ID)
    assert excinfo.value is fallback_error


def test_fallback_cancelled_propagates(tmp_path: Path) -> None:
    engine = FallbackDownloader(
        Engine("primary", error=our_side("bot_check")), Engine("fallback", error=Cancelled())
    )
    with pytest.raises(Cancelled):
        download(engine, tmp_path)


def test_progress_never_goes_backwards_across_engines(tmp_path: Path) -> None:
    primary = Engine("primary", error=our_side("download_failed"), progress=(0.2, 0.6, 0.6))
    fallback = Engine("fallback", progress=(0.1, 0.5, 0.7, 0.65, 1.0))
    _, progress = download(FallbackDownloader(primary, fallback), tmp_path)
    assert progress == [0.2, 0.6, 0.7, 1.0]


def test_probe_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    primary, fallback = Engine("primary", error=our_side("bot_check")), Engine("fallback")
    engine = FallbackDownloader(primary, fallback)
    with caplog.at_level(logging.WARNING, logger=dl.__name__):
        assert engine.probe(VIDEO_ID).title == "fallback"
    assert f"probe.fallback video_id={VIDEO_ID} code=bot_check" in caplog.messages

    primary.error = None
    assert engine.probe(VIDEO_ID).title == "primary"
    assert fallback.probes == 1
