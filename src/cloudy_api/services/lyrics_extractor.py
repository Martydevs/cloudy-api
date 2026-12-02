"""Fetch a Letras song page and return its lyrics as structured text.

Orchestration only: ``letras`` knows the provider (links and markup),
``safe_fetch`` knows how to reach it safely. Error messages are fixed strings,
so nothing from the upstream page or our infrastructure reaches the caller.
"""

import asyncio
import logging
import time

import httpx

from ..config import Settings
from ..schemas import ExtractedLyrics
from .letras import (
    PROVIDER,
    LetrasPageError,
    LetrasUrlError,
    NotASongUrl,
    SongUrl,
    lyrics_text,
    parse_song_page,
    parse_song_url,
)
from .safe_fetch import (
    FetchedPage,
    FetchError,
    Resolver,
    fetch_html,
    new_client,
    resolve_host,
)

log = logging.getLogger(__name__)

# Says who is asking; no browser impersonation.
USER_AGENT = "cloudy-api/0.2 (lyrics)"
# letras.com → www.letras.com → trailing slash, with one to spare.
MAX_REDIRECTS = 3
MAX_RETRY_AFTER_SECONDS = 3600

_REDIRECTS = frozenset({301, 302, 303, 307, 308})

# code → (HTTP status, message). The only messages this feature ever returns.
ERRORS: dict[str, tuple[int, str]] = {
    "invalid_url": (422, "The URL is not a Letras song link"),
    "unsupported_provider": (422, "Only letras.com song links are supported"),
    "disallowed_destination": (403, "The URL is not an allowed destination"),
    "song_not_found": (404, "The song was not found on Letras"),
    "lyrics_not_found": (422, "No lyrics were found on the page"),
    "lyrics_too_long": (422, "The lyrics are too long; is this a song?"),
    "upstream_access_denied": (502, "Letras refused the request"),
    "upstream_rate_limited": (503, "Letras is rate limiting requests; retry later"),
    "upstream_timeout": (504, "Timed out fetching the lyrics page"),
    "upstream_invalid_response": (502, "Letras returned an unusable response"),
    "upstream_unavailable": (502, "Letras could not be reached"),
    "extraction_failed": (500, "Unexpected error while extracting the lyrics"),
}


class ExtractionError(Exception):
    """A failed extraction, ready to become an API error response."""

    def __init__(self, code: str, *, retry_after: int | None = None) -> None:
        self.code = code
        self.status, self.message = ERRORS[code]
        self.retry_after = retry_after
        super().__init__(self.message)

    @property
    def headers(self) -> dict[str, str] | None:
        return {"Retry-After": str(self.retry_after)} if self.retry_after else None


def _retry_after(page: FetchedPage) -> int | None:
    """Upstream ``Retry-After`` in whole seconds, capped; the date form is dropped."""
    value = page.headers.get("retry-after", "").strip()
    if not value.isdigit() or int(value) == 0:
        return None
    return min(int(value), MAX_RETRY_AFTER_SECONDS)


def _cause(exc: BaseException) -> str | None:
    """Class name of the lowest error behind ``exc`` (e.g. ``ConnectError``), for
    the log only: the name, never the message, which can carry addresses.
    """
    root = exc
    while root.__cause__ is not None:
        root = root.__cause__
    return type(root).__name__ if root is not exc else None


def _check_status(page: FetchedPage) -> None:
    status = page.status
    if status == 200:
        return
    if status in (404, 410):
        raise ExtractionError("song_not_found")
    if status in (401, 403, 451):
        # A restriction or challenge: reported, never worked around or retried.
        raise ExtractionError("upstream_access_denied")
    if status == 429:
        raise ExtractionError("upstream_rate_limited", retry_after=_retry_after(page))
    if status >= 500:
        raise ExtractionError("upstream_unavailable")
    raise ExtractionError("upstream_invalid_response")


def _redirect_target(song: SongUrl, current: SongUrl, location: str | None) -> SongUrl:
    """The next hop, only if it is still the requested song.

    Letras answers a missing song by redirecting to a *different* song (or to a
    listing) with a 200 at the end; that is "not found", and the other page is
    never fetched.
    """
    if not location:
        raise ExtractionError("upstream_invalid_response")
    try:
        target = parse_song_url(str(httpx.URL(current.url).join(location)))
    except NotASongUrl as exc:
        raise ExtractionError("song_not_found") from exc
    except (httpx.InvalidURL, LetrasUrlError) as exc:
        # Not a URL, or another site, scheme or port: not followed.
        raise ExtractionError("upstream_invalid_response") from exc
    if target.canonical != song.canonical:
        raise ExtractionError("song_not_found")
    return target


class LyricsExtractor:
    """Extracts lyrics from Letras song links. One instance per app."""

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver = resolve_host,
    ) -> None:
        self._timeout = settings.lyrics_fetch_timeout_seconds
        self._max_bytes = settings.lyrics_fetch_max_bytes
        # `transport` and `resolver` are constructor-only seams for tests; no
        # setting or request field can replace them.
        self._transport = transport
        self._resolver = resolver
        # Few simultaneous fetches: gentle on the provider and on the small
        # instance that also runs the YouTube downloads.
        self._semaphore = asyncio.Semaphore(settings.lyrics_extract_concurrency)

    async def extract(self, url: str) -> ExtractedLyrics:
        """Lyrics of the song at ``url``. Raises ``ExtractionError``."""
        started = time.perf_counter()
        code = "ok"
        cause: str | None = None
        try:
            return await self._extract(url)
        except ExtractionError as exc:
            code = exc.code
            # Why Letras couldn't be reached (DNS, refused or reset connection,
            # TLS…) is the one thing the code alone doesn't tell an operator.
            if code.startswith("upstream_"):
                cause = _cause(exc)
            raise
        except Exception as exc:
            code = "extraction_failed"
            log.exception("lyrics.extract_failed provider=%s", PROVIDER)
            raise ExtractionError(code) from exc
        finally:
            # No URL and no lyrics in the log: provider, outcome, the failing
            # error's class name and time only.
            log.info(
                "lyrics.extract provider=%s code=%s%s duration_ms=%d",
                PROVIDER, code, f" cause={cause}" if cause else "",
                (time.perf_counter() - started) * 1000,
            )

    async def _extract(self, url: str) -> ExtractedLyrics:
        try:
            song = parse_song_url(url)
        except LetrasUrlError as exc:
            raise ExtractionError(exc.code) from exc

        try:
            # One deadline for the whole retrieval: waiting for a slot, DNS,
            # every redirect hop and the body.
            async with asyncio.timeout(self._timeout), self._semaphore:
                source, page = await self._fetch(song)
        except TimeoutError as exc:
            raise ExtractionError("upstream_timeout") from exc
        except FetchError as exc:
            raise ExtractionError(exc.code) from exc

        try:
            # Parsing a large page is CPU work; keep it off the event loop.
            parsed = await asyncio.to_thread(parse_song_page, page.body, page.encoding)
        except LetrasPageError as exc:
            raise ExtractionError(exc.code) from exc

        return ExtractedLyrics(
            provider=PROVIDER,
            source_url=source.url,
            title=parsed.title,
            artist=parsed.artist,
            lyrics=lyrics_text(parsed.stanzas),
            stanzas=parsed.stanzas,
        )

    async def _fetch(self, song: SongUrl) -> tuple[SongUrl, FetchedPage]:
        """The song page and the address it was finally served from."""
        current = song
        async with new_client(user_agent=USER_AGENT, transport=self._transport) as client:
            for _ in range(MAX_REDIRECTS + 1):
                page = await fetch_html(
                    client,
                    current.host,
                    current.path,
                    resolver=self._resolver,
                    max_bytes=self._max_bytes,
                )
                if page.status not in _REDIRECTS:
                    _check_status(page)
                    return current, page
                current = _redirect_target(song, current, page.headers.get("location"))
        raise ExtractionError("upstream_invalid_response")
