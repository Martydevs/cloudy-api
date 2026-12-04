"""RapidApiDownloader against an httpx.MockTransport: no network, no ffmpeg,
no real sleeping. Payloads are copied from the live responses (string
``quality``, list-wrapped ``/links``), with made-up opaque tokens."""

import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from cloudy_api.config import Settings
from cloudy_api.schemas import Format
from cloudy_api.services import rapidapi_downloader as rd
from cloudy_api.services.downloader import Cancelled, DownloaderError
from cloudy_api.services.rapidapi_downloader import (
    RapidApiDownloader,
    Source,
    parse_duration,
    parse_links,
    pick_source,
)

VIDEO_ID = "dQw4w9WgXcQ"
API_HOST = "youtube86.p.rapidapi.com"
KEY = "rapid-secret-key"
TASK_ID = "f0d1d5e9304be13890ab8a72f06d4b37"
TITLE = "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)"
MEDIA_URL = "https://api.fileproxy.pro/download-file/b3BhcXVl"
DIRECT_URL = "https://rr1---sn-abc.googlevideo.com/videoplayback?expire=1&ip=79.103.206.51"
MEDIA = b"m" * 200_000  # a few 64 KiB chunks


def convert_url(quality: str) -> str:
    # Already URL-encoded, as the API returns it; it must be sent unchanged.
    return f"/convert?i=WlplTnp{quality}%2Bab%3D%3D"


def entry(quality: str, url: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "url": url or convert_url(quality),
        "name": "MP4",
        "subName": quality,
        "type": "mp4",
        "extension": "mp4",
        "quality": quality,
        **extra,
    }


DIRECT_360 = entry(
    "360", DIRECT_URL, qualityNumber=360, audio=False, itag="18",
    videoCodec="avc1", audioCodec="mp4a", isBundle=True,
)


def links_payload(*entries: dict[str, Any], duration: str | None = "3:33") -> list[dict[str, Any]]:
    urls = list(entries) or [entry("1080"), entry("720"), entry("480"), DIRECT_360]
    meta: dict[str, Any] = {
        "title": TITLE,
        "sourceUrl": f"https://www.youtube.com/watch?v={VIDEO_ID}",
        "tags": "...",
    }
    if duration is not None:
        meta["duration"] = duration
    return [
        {
            "resourceId": VIDEO_ID,
            "urls": urls,
            "meta": meta,
            "pictureUrl": f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
            "videoQuality": [360],
            "service": "youtube.com",
        }
    ]


SHORT_LINKS = links_payload(entry("480"), DIRECT_360, duration="0:01")


def processing(download: int, convert: int) -> dict[str, Any]:
    return {
        "status": "processing", "progress": 0,
        "downloadProgress": download, "convertProgress": convert,
    }


FINISHED = {
    "id": VIDEO_ID, "title": "Task title", "status": "finished", "progress": 0, "step": 1,
    "stepLabel": "Fetching", "downloadProgress": 100, "convertProgress": 100,
    "downloadUrl": MEDIA_URL,
}


def media_response(body: bytes = MEDIA, *, length: int | None = None, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        headers={
            "content-type": "application/octet-stream",
            "content-length": str(len(body) if length is None else length),
        },
        content=body,
    )


class FakeApi:
    """The RapidAPI host plus the media hosts behind one MockTransport.

    ``statuses`` and ``media`` are consumed one per request; the last entry
    repeats. Any entry may be an exception to raise instead.
    """

    def __init__(self) -> None:
        self.links: Any = links_payload()
        self.links_status = 200
        self.convert: Any = httpx.Response(200, json={"taskId": TASK_ID})
        self.statuses: list[Any] = [FINISHED]
        self.media: list[Any] = [media_response()]
        self.requests: list[httpx.Request] = []
        self.on_request: Callable[[httpx.Request], None] | None = None

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def count(self, prefix: str) -> int:
        return sum(1 for r in self.requests if r.url.path.startswith(prefix))

    @property
    def media_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host != API_HOST]

    @staticmethod
    def _take(queue: list[Any]) -> Any:
        return queue.pop(0) if len(queue) > 1 else queue[0]

    @staticmethod
    def _reply(value: Any, *, streamed: bool = False) -> httpx.Response:
        if isinstance(value, BaseException):
            raise value
        if isinstance(value, httpx.Response):
            try:  # a fresh copy, so one entry can answer several requests
                body = value.content
            except httpx.ResponseNotRead:  # already a streamed body: single use
                return value
            return httpx.Response(
                value.status_code,
                headers=value.headers,
                # Media is read with iter_raw, which needs an unread stream
                # (as on the network), not a preloaded body.
                content=iter([body]) if streamed else body,
            )
        return httpx.Response(200, json=value)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            self.on_request(request)
        if request.url.host != API_HOST:
            return self._reply(self._take(self.media), streamed=True)
        path = request.url.path
        if path == "/api/youtube/links":
            if isinstance(self.links, (BaseException, httpx.Response)):
                return self._reply(self.links)
            return httpx.Response(self.links_status, json=self.links)
        if path == "/convert":
            return self._reply(self.convert)
        if path.startswith("/status/"):
            return self._reply(self._take(self.statuses))
        return httpx.Response(404, json={"message": f"Endpoint '{path}' does not exist"})


class Clock:
    def __init__(self) -> None:
        self.time = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.time

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.time += seconds


class FfmpegRecorder:
    """Stands in for run_ffmpeg: records the args and writes the output file."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.error: BaseException | None = None

    def __call__(self, args: Sequence[str]) -> None:
        self.calls.append(list(args))
        assert Path(args[args.index("-i") + 1]).is_file()
        if self.error is not None:
            Path(args[-1]).write_bytes(b"partial")
            raise self.error
        Path(args[-1]).write_bytes(b"mp3-data")


@pytest.fixture
def api() -> FakeApi:
    return FakeApi()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ffmpeg() -> FfmpegRecorder:
    return FfmpegRecorder()


@pytest.fixture
def rapid_settings(make_settings: Callable[..., Settings]) -> Settings:
    return make_settings(rapidapi_key=KEY)


@pytest.fixture
def make_engine(
    rapid_settings: Settings, api: FakeApi, clock: Clock, ffmpeg: FfmpegRecorder
) -> Callable[..., RapidApiDownloader]:
    def factory(**overrides: Any) -> RapidApiDownloader:
        kwargs: dict[str, Any] = {
            "transport": api.transport,
            "ffmpeg_runner": ffmpeg,
            "which": lambda cmd: f"/usr/bin/{cmd}",
            "sleep": clock.sleep,
            "now": clock.now,
        }
        settings = overrides.pop("settings", rapid_settings)
        kwargs.update(overrides)
        return RapidApiDownloader(settings, **kwargs)

    return factory


@pytest.fixture
def engine(make_engine: Callable[..., RapidApiDownloader]) -> RapidApiDownloader:
    return make_engine()


@pytest.fixture
def dest(tmp_path: Path) -> Path:
    return tmp_path / "job"


def run(
    engine: RapidApiDownloader,
    dest: Path,
    fmt: Format = Format.MP4_720,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> tuple[Any, list[float]]:
    progress: list[float] = []
    result = engine.download(VIDEO_ID, fmt, dest, progress.append, is_cancelled)
    return result, progress


def fail(
    engine: RapidApiDownloader,
    dest: Path,
    fmt: Format = Format.MP4_720,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> DownloaderError:
    with pytest.raises(DownloaderError) as excinfo:
        engine.download(VIDEO_ID, fmt, dest, lambda _: None, is_cancelled)
    assert_no_files(dest)
    return excinfo.value


def assert_no_files(dest: Path) -> None:
    assert not dest.exists() or list(dest.iterdir()) == []


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("3:33", 213),
        ("1:02:03", 3723),
        ("0:01", 1),
        ("45", 45),
        (" 2:00 ", 120),
        ("", None),
        ("1:2:3:4", None),
        ("abc", None),
        ("1:-2", None),
        ("١:٢٣", None),
        (213, None),
        (None, None),
    ],
)
def test_parse_duration(value: object, seconds: int | None) -> None:
    assert parse_duration(value) == seconds


def test_parse_links_list_response() -> None:
    links = parse_links(links_payload())
    assert links.title == TITLE
    assert links.duration == 213
    assert links.thumbnail == f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"
    assert links.sources == [
        Source(convert_url("1080"), 1080, True),
        Source(convert_url("720"), 720, True),
        Source(convert_url("480"), 480, True),
        Source(DIRECT_URL, 360, False),
    ]


def test_parse_links_dict_response_without_meta() -> None:
    links = parse_links({"urls": [entry("720")], "pictureUrl": 5})
    assert (links.title, links.duration, links.thumbnail) == (None, None, None)
    assert [s.quality for s in links.sources] == [720]


def test_parse_links_blank_title_is_none() -> None:
    payload = links_payload()
    payload[0]["meta"]["title"] = "  "
    assert parse_links(payload).title is None


def test_parse_links_quality_fallbacks() -> None:
    links = parse_links(
        {
            "urls": [
                {**entry("1080"), "quality": 1080},  # int quality
                {**entry("720"), "quality": "HD", "qualityNumber": 720},
                {**entry("480"), "quality": None, "subName": "480"},
                {**entry("240"), "quality": True, "subName": "240"},  # bool is not a number
            ]
        }
    )
    assert [s.quality for s in links.sources] == [1080, 720, 480, 240]


def test_parse_links_skips_unusable_entries() -> None:
    links = parse_links(
        {
            "urls": [
                "not-an-object",
                {**entry("720"), "quality": "HD", "subName": "best"},  # no number
                {**entry("720"), "quality": "0", "subName": "0"},  # not a height
                {**entry("720"), "type": "webm", "extension": "webm"},  # not MP4
                entry("720", "http://rr1.googlevideo.com/videoplayback"),  # not https
                entry("720", "/other?i=abc"),  # not a convert path
                entry("720", "//evil.example/convert?i=abc"),
                {**entry("720"), "url": None},
                {**entry("480"), "type": "video", "extension": "mp4"},  # kept
            ]
        }
    )
    assert links.sources == [Source(convert_url("480"), 480, True)]


@pytest.mark.parametrize("payload", [[], {}, "text", None, {"urls": "nope"}, [["nested"]]])
def test_parse_links_rejects_unexpected_shapes(payload: object) -> None:
    with pytest.raises(DownloaderError) as excinfo:
        parse_links(payload)
    assert (excinfo.value.code, excinfo.value.client_error) == ("download_failed", False)


# ---------------------------------------------------------- source selection
FULL = parse_links(links_payload()).sources
SHORT = parse_links(SHORT_LINKS).sources


@pytest.mark.parametrize(
    ("sources", "fmt", "quality", "is_convert"),
    [
        (FULL, Format.MP4_1080, 1080, True),
        (FULL, Format.MP4_720, 720, True),
        (SHORT, Format.MP4_1080, 480, True),
        (SHORT, Format.MP4_720, 480, True),
        (FULL, Format.MP3, 480, True),  # the lowest converted file
        (SHORT[1:], Format.MP3, 360, False),  # only the direct link is left
        (SHORT[1:], Format.MP4_720, 360, False),
    ],
)
def test_pick_source(sources: list[Source], fmt: Format, quality: int, is_convert: bool) -> None:
    source = pick_source(sources, fmt)
    assert (source.quality, source.is_convert) == (quality, is_convert)


def test_pick_source_prefers_the_converted_file_at_equal_quality() -> None:
    sources = [Source(DIRECT_URL, 720, False), Source(convert_url("720"), 720, True)]
    assert pick_source(sources, Format.MP4_720).is_convert is True


def test_pick_source_nothing_fits() -> None:
    with pytest.raises(DownloaderError) as excinfo:
        pick_source([Source(convert_url("1440"), 1440, True)], Format.MP4_1080)
    error = excinfo.value
    assert (error.code, error.client_error) == ("format_unavailable", True)
    assert error.message == "No stream up to 1080p is available"


def test_pick_source_no_sources_for_mp3() -> None:
    with pytest.raises(DownloaderError) as excinfo:
        pick_source([], Format.MP3)
    assert excinfo.value.code == "format_unavailable"


# ----------------------------------------------------------------- download
def test_mp4_download(engine: RapidApiDownloader, api: FakeApi, dest: Path, ffmpeg: FfmpegRecorder) -> None:
    result, progress = run(engine, dest, Format.MP4_720)

    assert result.path == dest / f"{VIDEO_ID}.mp4"
    assert result.path.read_bytes() == MEDIA
    assert result.title == TITLE
    assert result.actual_height == 720
    assert [p.name for p in dest.iterdir()] == [f"{VIDEO_ID}.mp4"]  # part file is gone
    assert ffmpeg.calls == []

    links, convert, status, media = api.requests
    assert (links.method, links.url.path) == ("POST", "/api/youtube/links")
    assert json.loads(links.content) == {"url": f"https://www.youtube.com/watch?v={VIDEO_ID}"}
    assert links.headers["content-type"] == "application/json"
    # The convert path goes out exactly as /links gave it.
    assert convert.method == "GET"
    assert convert.url.raw_path.decode() == convert_url("720")
    assert status.url.path == f"/status/{TASK_ID}"
    assert str(media.url) == MEDIA_URL
    for request in (links, convert, status):
        assert request.url.host == API_HOST
        assert request.headers["x-rapidapi-key"] == KEY
        assert request.headers["x-rapidapi-host"] == API_HOST


def test_media_host_never_gets_the_api_key(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    run(engine, dest)
    (media,) = api.media_requests
    assert "x-rapidapi-key" not in media.headers
    assert "x-rapidapi-host" not in media.headers
    assert media.headers["accept-encoding"] == "identity"


def test_mp4_1080_download(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    result, _ = run(engine, dest, Format.MP4_1080)
    assert result.actual_height == 1080
    assert api.requests[1].url.raw_path.decode() == convert_url("1080")


def test_short_downloads_480_for_both_mp4_formats(
    engine: RapidApiDownloader, api: FakeApi, dest: Path
) -> None:
    api.links = SHORT_LINKS
    for fmt in (Format.MP4_720, Format.MP4_1080):
        result, _ = run(engine, dest, fmt)
        assert result.actual_height == 480


def test_nothing_fits_is_format_unavailable(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.links = links_payload(entry("1440"), entry("2160"))
    error = fail(engine, dest, Format.MP4_1080)
    assert (error.code, error.client_error) == ("format_unavailable", True)
    assert api.count("/convert") == 0


def test_mp3_download_converts_the_lowest_converted_file(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, ffmpeg: FfmpegRecorder
) -> None:
    result, progress = run(engine, dest, Format.MP3)

    assert result.path == dest / f"{VIDEO_ID}.mp3"
    assert result.path.read_bytes() == b"mp3-data"
    assert result.actual_height is None
    assert result.title == TITLE
    assert api.requests[1].url.raw_path.decode() == convert_url("480")
    (args,) = ffmpeg.calls
    assert args == [
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(dest / f"{VIDEO_ID}.part.mp4"),
        "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(dest / f"{VIDEO_ID}.mp3"),
    ]
    assert [p.name for p in dest.iterdir()] == [f"{VIDEO_ID}.mp3"]
    assert progress[-1] == 1.0


def test_mp3_falls_back_to_the_direct_link(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, ffmpeg: FfmpegRecorder
) -> None:
    api.links = links_payload(DIRECT_360)
    result, progress = run(engine, dest, Format.MP3)

    assert result.path.name == f"{VIDEO_ID}.mp3"
    assert len(ffmpeg.calls) == 1
    # No conversion task: one links call, then the googlevideo download.
    assert [r.url.host for r in api.requests] == [API_HOST, "rr1---sn-abc.googlevideo.com"]
    assert progress[0] > 0.5  # nothing reported for the skipped conversion phase


def test_ffmpeg_failure_removes_output(
    engine: RapidApiDownloader, dest: Path, ffmpeg: FfmpegRecorder
) -> None:
    ffmpeg.error = DownloaderError("download_failed", "ffmpeg failed: boom", client_error=False)
    error = fail(engine, dest, Format.MP3)
    assert error.message == "ffmpeg failed: boom"


def test_ffmpeg_missing_only_matters_for_mp3(
    make_engine: Callable[..., RapidApiDownloader], api: FakeApi, dest: Path
) -> None:
    engine = make_engine(which=lambda _: None)
    error = fail(engine, dest, Format.MP3)
    assert (error.code, error.client_error) == ("ffmpeg_missing", False)
    assert api.requests == []  # no quota spent

    result, _ = run(engine, dest, Format.MP4_720)  # MP4 is served as converted
    assert result.path.is_file()


def test_title_falls_back_to_task_title_then_id(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.links = links_payload()
    del api.links[0]["meta"]["title"]
    result, _ = run(engine, dest)
    assert result.title == "Task title"

    api.statuses = [{**FINISHED, "title": ""}]
    result, _ = run(engine, dest)
    assert result.title == VIDEO_ID


def test_unexpected_error_is_download_failed(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api.media = [RuntimeError("boom https://secret.example/token")]
    with caplog.at_level(logging.WARNING, logger=rd.__name__):
        error = fail(engine, dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert error.message == "Fallback download failed: RuntimeError"
    assert "secret.example" not in caplog.text


# ------------------------------------------------------------------ polling
def test_polling_until_finished(
    engine: RapidApiDownloader, api: FakeApi, clock: Clock, dest: Path, rapid_settings: Settings
) -> None:
    api.statuses = [processing(0, 0), processing(50, 0), processing(100, 99), FINISHED]
    _, progress = run(engine, dest)

    assert api.count("/status/") == 4
    assert clock.sleeps == [rapid_settings.rapidapi_poll_seconds] * 4
    # (downloadProgress + convertProgress) / 200 * 0.5; a zero is not reported.
    assert progress[:3] == pytest.approx([0.125, 0.4975, 0.5])
    assert all(0.5 < p <= 0.95 for p in progress[3:-1])
    assert progress[-1] == 1.0
    assert progress == sorted(set(progress))  # strictly increasing


def test_progress_ignores_odd_values(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.statuses = [
        {"status": "processing", "downloadProgress": "50", "convertProgress": True},
        {"status": "processing", "downloadProgress": 500, "convertProgress": -3},
        {"status": "processing", "downloadProgress": 40, "convertProgress": 0},  # lower: skipped
        FINISHED,
    ]
    _, progress = run(engine, dest)
    assert progress[:2] == pytest.approx([0.25, 0.5])
    assert progress == sorted(set(progress))


def test_polling_deadline(
    make_engine: Callable[..., RapidApiDownloader],
    make_settings: Callable[..., Settings],
    api: FakeApi,
    dest: Path,
) -> None:
    settings = make_settings(
        rapidapi_key=KEY, rapidapi_poll_seconds=10, rapidapi_convert_timeout_seconds=25
    )
    api.statuses = [processing(10, 0)]
    error = fail(make_engine(settings=settings), dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert "timed out" in error.message
    assert api.count("/status/") == 3  # polls at 10, 20 and 30 s; the deadline was 25 s
    assert api.media_requests == []


@pytest.mark.parametrize(
    ("status", "text"),
    [
        ({"status": "failed"}, "conversion failed: failed"),
        ({"status": "error", "downloadUrl": MEDIA_URL}, "conversion failed: error"),
        ({}, "conversion failed: None"),
        ({**FINISHED, "downloadUrl": None}, "without a file"),
        ({**FINISHED, "downloadUrl": ""}, "without a file"),
        (["finished"], "Unexpected response"),
    ],
)
def test_polling_failures(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, status: Any, text: str
) -> None:
    api.statuses = [status]
    error = fail(engine, dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert text in error.message
    assert api.count("/status/") == 1
    assert api.media_requests == []


@pytest.mark.parametrize(
    "body",
    [
        {"taskId": "../../admin"},
        {"taskId": "a" * 129},
        {"taskId": ""},
        {"taskId": 12345},
        {},
        ["task"],
    ],
)
def test_bad_task_id(engine: RapidApiDownloader, api: FakeApi, dest: Path, body: Any) -> None:
    api.convert = httpx.Response(200, json=body)
    error = fail(engine, dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert api.count("/status/") == 0


# ----------------------------------------------------------- media download
@pytest.mark.parametrize(
    "url",
    [
        "http://api.fileproxy.pro/download-file/x",  # not https
        "https://cdn.example.com/file.mp4",  # foreign host
        "https://evilfileproxy.pro/file.mp4",  # look-alike suffix
        "https://fileproxy.pro.evil.example/file.mp4",
        "https://api.fileproxy.pro@evil.example/file.mp4",  # userinfo trick
        "https://[::1/file.mp4",  # doesn't parse
        "/download-file/x",  # relative
    ],
)
def test_untrusted_media_host_is_rejected(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    api.statuses = [{**FINISHED, "downloadUrl": url}]
    with caplog.at_level(logging.WARNING, logger=rd.__name__):
        error = fail(engine, dest)
    assert (error.code, error.message, error.client_error) == (
        "download_failed", "untrusted media host", False,
    )
    assert api.media_requests == []
    assert "/file.mp4" not in caplog.text  # the host only, never the URL


@pytest.mark.parametrize(
    "url",
    [
        "https://fileproxy.pro/f",
        "https://API.FileProxy.pro/f",
        "https://a.b.fileproxy.pro./f",
        DIRECT_URL,
    ],
)
def test_trusted_media_hosts(engine: RapidApiDownloader, api: FakeApi, dest: Path, url: str) -> None:
    api.statuses = [{**FINISHED, "downloadUrl": url}]
    result, _ = run(engine, dest)
    assert result.path.read_bytes() == MEDIA


def test_media_hosts_come_from_settings(
    make_engine: Callable[..., RapidApiDownloader],
    make_settings: Callable[..., Settings],
    api: FakeApi,
    dest: Path,
) -> None:
    settings = make_settings(rapidapi_key=KEY, rapidapi_media_hosts="cdn.example.com")
    engine = make_engine(settings=settings)
    assert fail(engine, dest).message == "untrusted media host"

    api.statuses = [{**FINISHED, "downloadUrl": "https://eu.cdn.example.com/f"}]
    result, _ = run(engine, dest)
    assert result.path.is_file()


def test_truncated_body_is_retried_from_the_start(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The first attempt stops early (seen live: 22 MB of 84 MB).
    api.media = [media_response(b"x" * 70_000, length=len(MEDIA)), media_response()]
    with caplog.at_level(logging.WARNING, logger=rd.__name__):
        result, progress = run(engine, dest)

    assert result.path.read_bytes() == MEDIA  # nothing left over from attempt 1
    assert len(api.media_requests) == 2
    assert all("range" not in r.headers for r in api.media_requests)
    assert progress == sorted(set(progress))
    assert "rapidapi.media_attempt_failed" in caplog.text
    assert f"got 70000 of {len(MEDIA)} bytes" in caplog.text
    assert "download-file" not in caplog.text
    assert api.count("/convert") == 1  # the conversion is not repeated


def test_media_fails_after_three_attempts(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.media = [
        media_response(b"x" * 10, length=99),
        httpx.ReadError("connection reset"),
        httpx.ReadTimeout("slow"),
        media_response(),  # never reached
    ]
    error = fail(engine, dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert "3 attempts" in error.message
    assert len(api.media_requests) == 3


@pytest.mark.parametrize("status", [403, 404, 500, 206, 302])
def test_media_non_200_status_fails(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, status: int
) -> None:
    api.media = [media_response(b"denied", status=status)]
    error = fail(engine, dest)
    assert error.code == "download_failed"
    assert len(api.media_requests) == 3


def test_media_empty_body_fails(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.media = [httpx.Response(200, content=b"")]
    assert fail(engine, dest).code == "download_failed"


def test_media_without_content_length(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    def chunks() -> Any:
        yield MEDIA[:100_000]
        yield MEDIA[100_000:]

    api.media = [httpx.Response(200, content=chunks())]
    result, progress = run(engine, dest)
    assert result.path.read_bytes() == MEDIA
    assert progress == [0.5, 1.0]  # the conversion, then done: no byte fraction


def test_media_redirect_is_followed_when_the_target_is_trusted(
    engine: RapidApiDownloader, api: FakeApi, dest: Path
) -> None:
    api.media = [
        httpx.Response(302, headers={"location": "https://eu.fileproxy.pro/file"}),
        httpx.Response(307, headers={"location": "/moved"}),
        media_response(),
    ]
    result, _ = run(engine, dest)
    assert result.path.read_bytes() == MEDIA
    assert [str(r.url) for r in api.media_requests] == [
        MEDIA_URL, "https://eu.fileproxy.pro/file", "https://eu.fileproxy.pro/moved",
    ]


def test_media_redirect_to_an_untrusted_host_is_refused(
    engine: RapidApiDownloader, api: FakeApi, dest: Path
) -> None:
    api.media = [httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})]
    error = fail(engine, dest)
    assert error.message == "untrusted media host"
    assert len(api.media_requests) == 1


def test_media_redirect_loop_fails(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.media = [httpx.Response(302, headers={"location": MEDIA_URL})]
    error = fail(engine, dest)
    assert "3 attempts" in error.message
    assert len(api.media_requests) == 3 * (rd.MEDIA_MAX_REDIRECTS + 1)


# ------------------------------------------------------------------- errors
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(403, json={"message": "You are not subscribed to this API."}), "rejected the key"),
        (httpx.Response(401, json={"message": "Invalid API key"}), "rejected the key"),
        (httpx.Response(429, json={"message": "Too many requests"}), "fallback quota exceeded"),
        (httpx.Response(500, text="oops"), "returned 500"),
        (httpx.Response(404, json={"message": "Endpoint '/links' does not exist"}), "returned 404"),
        (httpx.Response(404, text="not json"), "returned 404"),
        (httpx.Response(204), "returned 204"),
        (httpx.Response(200, text="<html>"), "invalid JSON"),
        (httpx.Response(200, json={"unexpected": True}), "Unexpected response"),
        (httpx.ReadTimeout("slow"), "timed out"),
        (httpx.ConnectError("no route"), "request failed: ConnectError"),
    ],
)
def test_links_errors_are_our_side(
    engine: RapidApiDownloader,
    api: FakeApi,
    dest: Path,
    response: Any,
    message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api.links = response
    with caplog.at_level(logging.DEBUG, logger=rd.__name__):
        error = fail(engine, dest)
    assert (error.code, error.client_error) == ("download_failed", False)
    assert message in error.message
    assert KEY not in caplog.text and KEY not in error.message
    assert len(api.requests) == 1  # API calls are not retried (each costs quota)


def test_auth_failure_is_logged(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api.links = httpx.Response(403, json={"message": "You are not subscribed to this API."})
    with caplog.at_level(logging.WARNING, logger=rd.__name__):
        fail(engine, dest)
    assert "rapidapi.auth status=403" in caplog.text


NOT_FOUND = {
    "response": 5, "response_type": "file not found", "error_type": "not_found",
    "content_type": "video", "success": False, "message": "File not found. It may be removed.",
}


def test_not_found_is_unavailable(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.links = httpx.Response(404, json=NOT_FOUND)
    error = fail(engine, dest)
    assert (error.code, error.client_error) == ("unavailable", True)
    assert error.message == "File not found. It may be removed."


def test_not_found_without_message(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.links = httpx.Response(404, json={"error_type": "not_found"})
    assert fail(engine, dest).message == "Video not found"


@pytest.mark.parametrize("step", ["convert", "status"])
def test_convert_and_status_errors_use_the_same_mapping(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, step: str
) -> None:
    if step == "convert":
        api.convert = httpx.Response(429, json={"message": "Too many requests"})
    else:
        api.statuses = [httpx.Response(429, json={"message": "Too many requests"})]
    error = fail(engine, dest)
    assert (error.code, error.message) == ("download_failed", "fallback quota exceeded")


def test_convert_url_is_never_logged(
    engine: RapidApiDownloader, api: FakeApi, dest: Path, caplog: pytest.LogCaptureFixture
) -> None:
    api.convert = httpx.Response(500, text="oops")
    with caplog.at_level(logging.DEBUG, logger=rd.__name__):
        error = fail(engine, dest)
    assert "WlplTnp" not in caplog.text and "WlplTnp" not in error.message


# ------------------------------------------------------------- cancellation
def test_cancelled_before_any_request(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    with pytest.raises(Cancelled):
        run(engine, dest, is_cancelled=lambda: True)
    assert api.requests == []
    assert_no_files(dest)


def test_cancelled_while_polling(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    api.statuses = [processing(10, 0)]
    with pytest.raises(Cancelled):
        run(engine, dest, is_cancelled=lambda: api.count("/status/") >= 2)
    assert api.count("/status/") == 2
    assert api.media_requests == []
    assert_no_files(dest)


def test_cancelled_during_the_poll_sleep_spends_no_request(
    make_engine: Callable[..., RapidApiDownloader], api: FakeApi, clock: Clock, dest: Path
) -> None:
    cancelled = False

    def sleep(seconds: float) -> None:
        nonlocal cancelled
        cancelled = True

    with pytest.raises(Cancelled):
        run(make_engine(sleep=sleep), dest, is_cancelled=lambda: cancelled)
    assert api.count("/status/") == 0


def test_cancelled_while_downloading(engine: RapidApiDownloader, api: FakeApi, dest: Path) -> None:
    progress: list[float] = []

    def is_cancelled() -> bool:
        return any(p > 0.6 for p in progress)  # some of the file has arrived

    with pytest.raises(Cancelled):
        engine.download(VIDEO_ID, Format.MP4_720, dest, progress.append, is_cancelled)
    assert len(api.media_requests) == 1  # a cancel is not retried
    assert_no_files(dest)


# -------------------------------------------------------------------- probe
def test_probe(engine: RapidApiDownloader, api: FakeApi) -> None:
    info = engine.probe(VIDEO_ID)
    assert info.model_dump() == {
        "video_id": VIDEO_ID,
        "title": TITLE,
        "duration": 213,
        "thumbnail": f"https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg",
        "channel": None,
        "available_heights": [360, 480, 720, 1080],
        "downloadable": True,
        "reason": None,
    }
    assert [r.url.path for r in api.requests] == ["/api/youtube/links"]


def test_probe_is_cached(engine: RapidApiDownloader, api: FakeApi) -> None:
    assert engine.probe(VIDEO_ID) is engine.probe(VIDEO_ID)
    assert len(api.requests) == 1


def test_probe_unknown_duration(engine: RapidApiDownloader, api: FakeApi) -> None:
    api.links = links_payload(duration=None)
    del api.links[0]["meta"]["title"]
    info = engine.probe(VIDEO_ID)
    assert (info.title, info.duration) == (VIDEO_ID, None)
    assert (info.downloadable, info.reason) == (False, "unknown_duration")


def test_probe_too_long(engine: RapidApiDownloader, api: FakeApi) -> None:
    api.links = links_payload(duration="1:00:00")
    info = engine.probe(VIDEO_ID)
    assert (info.duration, info.downloadable, info.reason) == (3600, False, "too_long")


def test_probe_errors_are_not_cached(engine: RapidApiDownloader, api: FakeApi) -> None:
    api.links = httpx.Response(404, json=NOT_FOUND)
    with pytest.raises(DownloaderError) as excinfo:
        engine.probe(VIDEO_ID)
    assert excinfo.value.code == "unavailable"

    api.links = links_payload()
    assert engine.probe(VIDEO_ID).downloadable is True


def test_engine_without_a_key_sends_an_empty_one(
    make_engine: Callable[..., RapidApiDownloader], settings: Settings, api: FakeApi
) -> None:
    make_engine(settings=settings).probe(VIDEO_ID)
    assert api.requests[0].headers["x-rapidapi-key"] == ""
