"""Letras.com as a lyrics provider: which links are songs and how a song page reads.

Pure: no network. The markup below is what the Nuxt app's recorded fixtures
showed (``.lyric-original`` with one ``<p>`` per stanza and ``<br>`` between
lines); it has not been re-checked against the live site.

Unlike ``lyrics_parser`` (which serves the presentation routes and accepts
whatever the client sends), this parser reads a page we fetched ourselves, so
there is no whole-document fallback: without the lyrics container there are no
lyrics.
"""

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

from ..schemas import MAX_LYRICS_URL_CHARS
from .lyrics_parser import MAX_LINES, MAX_TITLE_CHARS, Stanza

PROVIDER = "letras"
# Exact matches only: `evil-letras.com` and `letras.com.evil.test` are other hosts.
LETRAS_HOSTS = frozenset({"letras.com", "www.letras.com"})
MAX_ARTIST_CHARS = 200

_SEGMENT_RE = re.compile(r"[a-z0-9-]+")
_LYRICS_SELECTOR = ".lyric-original"
_ARTIST_SELECTOR = ".title-secondary"
_NOISE_TAGS = ("script", "style", "noscript", "template", "iframe", "svg")
_SITE_SUFFIX_RE = re.compile(r"letras\.com", re.IGNORECASE)


class LetrasUrlError(Exception):
    """The link is not one we fetch. ``code`` is the API error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class NotASongUrl(LetrasUrlError):
    """A safe link to Letras, but to something other than a song page."""

    def __init__(self) -> None:
        super().__init__("invalid_url")


class LetrasPageError(Exception):
    """The page has no usable lyrics. ``code`` is the API error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class SongUrl:
    """A validated Letras song link, rebuilt from its checked parts."""

    host: str
    artist: str
    slug: str
    trailing_slash: bool = False

    @property
    def path(self) -> str:
        return f"/{self.artist}/{self.slug}{'/' if self.trailing_slash else ''}"

    @property
    def url(self) -> str:
        """The address to fetch. Never the caller's string: only validated parts."""
        return f"https://{self.host}{self.path}"

    @property
    def canonical(self) -> str:
        """Identity of the song, the same form the Nuxt app stores
        (``https://letras.com/<artist>/<song>``). Two links are the same song
        iff their canonical forms are equal.
        """
        return f"https://letras.com/{self.artist}/{self.slug}"


def parse_song_url(text: str) -> SongUrl:
    """Validate a Letras song link.

    Only ``https``, an exact Letras host, the default port, no credentials and
    exactly two ``[a-z0-9-]`` path segments (case-insensitive; lowercased).
    Query and fragment are dropped. Raises ``LetrasUrlError`` with
    ``invalid_url``, ``disallowed_destination`` or ``unsupported_provider``.
    """
    value = text.strip()
    if not value or len(value) > MAX_LYRICS_URL_CHARS:
        raise LetrasUrlError("invalid_url")
    # Whitespace and control characters never belong in a URL; urlsplit would
    # silently drop some of them.
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise LetrasUrlError("invalid_url")

    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError as exc:
        raise LetrasUrlError("invalid_url") from exc
    if not parts.scheme or not host:
        raise LetrasUrlError("invalid_url")
    if parts.scheme != "https":
        raise LetrasUrlError("disallowed_destination")
    # The real host decides first: `https://letras.com@evil.test/…` goes to evil.test.
    if host not in LETRAS_HOSTS:
        raise LetrasUrlError("unsupported_provider")
    try:
        port = parts.port
    except ValueError as exc:
        raise LetrasUrlError("disallowed_destination") from exc
    if port not in (None, 443) or parts.username is not None or parts.password is not None:
        raise LetrasUrlError("disallowed_destination")

    path = parts.path.lower()
    segments = [segment for segment in path.split("/") if segment]
    if len(segments) != 2 or not all(_SEGMENT_RE.fullmatch(s) for s in segments):
        raise NotASongUrl
    artist, slug = segments
    return SongUrl(host=host, artist=artist, slug=slug, trailing_slash=path.endswith("/"))


@dataclass(frozen=True, slots=True)
class LetrasSong:
    title: str | None
    artist: str | None
    stanzas: list[Stanza]


def normalize_line(text: str) -> str:
    """One lyric line: NFC, non-breaking spaces as spaces, runs of whitespace
    collapsed, trimmed. Letters, accents, case and punctuation are untouched.
    """
    return " ".join(unicodedata.normalize("NFC", text).split())


def lyrics_text(stanzas: list[Stanza]) -> str:
    """Plain text of the lyrics: lines joined by ``\\n``, stanzas by a blank line."""
    return "\n\n".join("\n".join(stanza) for stanza in stanzas)


def _text(node: Tag | None) -> str:
    return normalize_line(node.get_text(" ")) if node is not None else ""


def _cut(text: str, limit: int) -> str | None:
    return text[:limit].strip() or None


def _page_title_parts(soup: BeautifulSoup) -> list[str]:
    """``TITLE - Artist - LETRAS.COM`` → ``[title, artist]``; anything else → ``[]``.

    Only a ``<title>`` that ends with the site name is trusted, so a challenge
    or error page's title is never reported as a song title.
    """
    parts = [part for part in _text(soup.find("title")).split(" - ") if part.strip()]
    if len(parts) < 2 or not _SITE_SUFFIX_RE.search(parts[-1]):
        return []
    return parts[:-1]


def _stanzas(container: Tag) -> list[Stanza]:
    # Newlines in the markup are formatting, not line breaks: only <br> and
    # paragraph boundaries break lines.
    for node in container.find_all(string=True):
        # Exact type check: comments and the like are subclasses and must not
        # become visible text.
        if type(node) is NavigableString:
            node.replace_with(re.sub(r"\s+", " ", node))
        else:
            node.extract()
    for br in container.find_all("br"):
        br.replace_with("\n")
    # A paragraph is a stanza: a blank line on each side of it. Marking the
    # boundaries (rather than reading each <p> on its own) keeps every line
    # exactly once even when unclosed paragraphs end up nested.
    for paragraph in container.find_all("p"):
        paragraph.insert_before("\n\n")
        paragraph.insert_after("\n\n")

    stanzas: list[Stanza] = []
    current: Stanza = []
    for raw in container.get_text().split("\n"):
        line = normalize_line(raw)
        if line:
            current.append(line)
        elif current:  # a paragraph boundary or <br><br> closes the stanza
            stanzas.append(current)
            current = []
    if current:
        stanzas.append(current)
    return stanzas


def parse_song_page(html: str | bytes, encoding: str | None = None) -> LetrasSong:
    """Read the original lyrics, title and artist from a Letras song page.

    ``encoding`` is the charset the server declared, used when ``html`` is
    bytes. Raises ``LetrasPageError`` with ``lyrics_not_found`` (no container,
    or an empty one) or ``lyrics_too_long``.
    """
    if isinstance(html, bytes):
        soup = BeautifulSoup(html, "html.parser", from_encoding=encoding)
    else:
        soup = BeautifulSoup(html, "html.parser")
    for tag in soup(_NOISE_TAGS):
        tag.decompose()

    # The original lyrics only: a translation lives in its own container.
    container = soup.select_one(_LYRICS_SELECTOR)
    if container is None:
        raise LetrasPageError("lyrics_not_found")

    # Metadata first: reading the stanzas rewrites the container's text nodes.
    title_parts = _page_title_parts(soup)
    title = _text(soup.find("h1")) or (title_parts[0] if title_parts else "")
    artist = _text(soup.select_one(_ARTIST_SELECTOR)) or (
        title_parts[1] if len(title_parts) > 1 else ""
    )

    stanzas = _stanzas(container)
    if not stanzas:
        raise LetrasPageError("lyrics_not_found")
    if sum(len(stanza) for stanza in stanzas) > MAX_LINES:
        raise LetrasPageError("lyrics_too_long")
    return LetrasSong(
        title=_cut(title, MAX_TITLE_CHARS),
        artist=_cut(artist, MAX_ARTIST_CHARS),
        stanzas=stanzas,
    )
