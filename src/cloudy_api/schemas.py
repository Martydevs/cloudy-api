from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

VIDEO_ID_PATTERN = r"^[A-Za-z0-9_-]{11}$"
HEX_COLOR_PATTERN = r"^#?[0-9A-Fa-f]{6}$"
MAX_LYRICS_HTML_CHARS = 500_000
# Hard ceiling on items per lyrics batch; MAX_LYRICS_BATCH can only go lower.
MAX_LYRICS_BATCH_ITEMS = 20
MAX_LYRICS_URL_CHARS = 2048

VideoId = Annotated[str, StringConstraints(pattern=VIDEO_ID_PATTERN)]


class Format(StrEnum):
    MP4_720 = "mp4_720"
    MP4_1080 = "mp4_1080"
    MP3 = "mp3"

    @property
    def ext(self) -> str:
        return "mp3" if self is Format.MP3 else "mp4"

    @property
    def max_height(self) -> int | None:
        return {Format.MP4_720: 720, Format.MP4_1080: 1080}.get(self)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    ZIPPING = "zipping"
    DONE = "done"
    FAILED = "failed"
    EXPIRED = "expired"


class ItemStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


def _dedupe(ids: list[str]) -> list[str]:
    return list(dict.fromkeys(ids))


class JobCreate(BaseModel):
    # The upper bound comes from MAX_BATCH and is enforced in the route.
    video_ids: Annotated[
        list[VideoId], Field(min_length=1), AfterValidator(_dedupe)
    ]
    format: Format


class ErrorInfo(BaseModel):
    code: str = Field(description="Stable, machine-readable error code.")
    message: str = Field(description="Human-readable explanation (English).")


class ErrorResponse(BaseModel):
    """Body of every API error except request validation (which uses FastAPI's list)."""

    detail: ErrorInfo


class RejectedVideo(BaseModel):
    video_id: str
    code: str = Field(
        description="`too_long`, `live`, `unknown_duration`, `not_downloadable`, `private`, "
        "`unavailable`, `age_restricted`, `members_only`, `geo_restricted`, …"
    )
    message: str


class VideosRejectedInfo(ErrorInfo):
    videos: list[RejectedVideo] = []


class VideosRejectedResponse(BaseModel):
    """`422` from job creation: `code` is `videos_rejected` (with `videos`) or `batch_too_large`."""

    detail: VideosRejectedInfo


class VideoInfo(BaseModel):
    video_id: str
    title: str
    duration: int | None
    thumbnail: str | None
    channel: str | None
    available_heights: list[int]
    downloadable: bool
    reason: str | None = None


class ItemOut(BaseModel):
    video_id: str
    title: str | None
    status: ItemStatus
    progress: float
    error: ErrorInfo | None
    actual_height: int | None


class JobCreated(BaseModel):
    job_id: str
    status: JobStatus


class JobOut(BaseModel):
    job_id: str
    status: JobStatus
    format: Format
    progress: float
    items: list[ItemOut]
    download_url: str | None = None
    filename: str | None = None
    size_bytes: int | None = None
    expires_at: float | None = None


class LyricsRequest(BaseModel):
    # Lyrics HTML the frontend scraped from Letras: the lyrics container is
    # enough, but a whole page works too.
    html: Annotated[str, Field(min_length=1, max_length=MAX_LYRICS_HTML_CHARS)]
    # Overrides the song title found in the HTML (used for the file name).
    title: Annotated[str, Field(max_length=200)] | None = None
    # Text color as RRGGBB hex, with or without "#".
    font_color: Annotated[str, StringConstraints(pattern=HEX_COLOR_PATTERN)] = "000000"


class LyricsBatchRequest(BaseModel):
    # MAX_LYRICS_BATCH (enforced in the route) is the configured limit. The schema
    # cap stops a huge list from being validated item by item before that check.
    items: Annotated[list[LyricsRequest], Field(min_length=1, max_length=MAX_LYRICS_BATCH_ITEMS)]


class LyricsBatchItemOut(BaseModel):
    # Position of the item in the request's `items`.
    index: int
    status: Literal["done", "failed"]
    # The ZIP entry name; null when the item failed.
    filename: str | None = None
    title: str | None = None
    arranged_by: Literal["llm", "fallback"] | None = None
    slide_count: int | None = None
    error: ErrorInfo | None = None


class LyricsBatchManifest(BaseModel):
    items: list[LyricsBatchItemOut]


class LyricsExtractRequest(BaseModel):
    # Only presence and length are checked here; whether it is a Letras song link
    # is checked in the route, so every rejected link gets the API's own error
    # envelope with a stable code instead of FastAPI's validation list.
    url: Annotated[
        str,
        Field(
            min_length=1,
            max_length=MAX_LYRICS_URL_CHARS,
            description="A Letras song link: `https://www.letras.com/<artist>/<song>/`.",
            examples=["https://www.letras.com/example-artist/example-song/"],
        ),
    ]


class ExtractedLyrics(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "provider": "letras",
                    "source_url": "https://www.letras.com/example-artist/example-song/",
                    "title": "Example song",
                    "artist": "Example artist",
                    "lyrics": "First line\nSecond line\n\nThird line\nFourth line",
                    "stanzas": [["First line", "Second line"], ["Third line", "Fourth line"]],
                }
            ]
        }
    )

    provider: Literal["letras"]
    source_url: str = Field(
        description="The address the page was finally served from, after redirects. "
        "It is always the requested song: a redirect to another song is `song_not_found`."
    )
    title: str | None = Field(description="Null when the page doesn't state it.")
    artist: str | None = Field(description="Null when the page doesn't state it.")
    lyrics: str = Field(
        description="Plain text: lines joined by `\\n`, stanzas separated by a blank line."
    )
    stanzas: list[list[str]] = Field(
        description="The same lyrics as stanzas of lines, in page order. Never empty."
    )
