"""POST /api/lyrics/extract through the real app: auth, middleware, validation,
the extractor and its HTTP client, against a controlled upstream.

The upstream is an ``httpx.MockTransport`` and DNS is a fake resolver, so the
suite is offline. Both are constructor arguments of ``LyricsExtractor``; nothing
in a request or in the settings can swap them.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator

import httpx
import pytest
from conftest import AUTH, FakeDownloader
from fastapi.testclient import TestClient

from cloudy_api.config import Settings
from cloudy_api.main import create_app
from cloudy_api.services import lyrics_extractor
from cloudy_api.services.lyrics_extractor import (
    ERRORS,
    MAX_REDIRECTS,
    USER_AGENT,
    ExtractionError,
    LyricsExtractor,
)

URL = "/api/lyrics/extract"
SONG = "https://www.letras.com/artista-inventado/cancion-de-prueba/"
PUBLIC_IP = "93.184.216.34"
HTML = {"content-type": "text/html; charset=utf-8"}
PAGE = """
<html><head><title>CANCIÓN DE PRUEBA - Artista Inventado - LETRAS.COM</title></head><body>
<h1>Canción de prueba</h1>
<a class="title-secondary" href="/artista-inventado/"><h2>Artista Inventado</h2></a>
<div class="lyric-original">
  <p>Primera línea<br>Segunda línea</p>
  <p>Coro<br>Coro</p>
</div>
<div class="lyric-translation"><p>First line</p></div>
</body></html>
"""

class Upstream:
    """A stand-in for Letras and for DNS: canned answers, and what was asked."""

    def __init__(self) -> None:
        self.routes: dict[str, httpx.Response | Exception] = {}
        self.requests: list[httpx.Request] = []
        self.addresses: dict[str, list[str]] = {}
        self.resolved: list[str] = []
        # Replaces the canned DNS answers when set.
        self.dns: Callable[[str], Awaitable[list[str]]] | None = None

    def page(self, where: str, response: httpx.Response | Exception) -> None:
        """Answer for ``/path`` on any host, or for ``host/path`` on that host only."""
        self.routes[where] = response

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        response = self.routes.get(request.headers["host"] + path) or self.routes.get(path)
        if response is None:
            return httpx.Response(404)
        if isinstance(response, Exception):
            raise response
        return response

    async def resolve(self, host: str) -> list[str]:
        self.resolved.append(host)
        if self.dns is not None:
            return await self.dns(host)
        return self.addresses.get(host, [PUBLIC_IP])

    @property
    def asked(self) -> list[str]:
        """``host + path`` of every request, as the server would see them."""
        return [request.headers["host"] + request.url.path for request in self.requests]


def html(body: str = PAGE, **headers: str) -> httpx.Response:
    return httpx.Response(200, headers={**HTML, **headers}, content=body.encode())


def redirect(location: str, status: int = 301) -> httpx.Response:
    return httpx.Response(status, headers={"location": location})


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


@pytest.fixture
def make_client(
    make_settings: Callable[..., Settings], fake_downloader: FakeDownloader, upstream: Upstream
) -> Iterator[Callable[..., TestClient]]:
    clients: list[TestClient] = []

    def factory(**overrides: object) -> TestClient:
        settings = make_settings(**overrides)
        extractor = LyricsExtractor(
            settings, transport=httpx.MockTransport(upstream.handle), resolver=upstream.resolve
        )
        app = create_app(settings, downloader=fake_downloader, extractor=extractor)  # type: ignore[arg-type]
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


def post(client: TestClient, url: str = SONG) -> httpx.Response:
    return client.post(URL, json={"url": url}, headers=AUTH)


def assert_error(response: httpx.Response, code: str) -> None:
    status, message = ERRORS[code]
    assert response.status_code == status
    assert response.json() == {"detail": {"code": code, "message": message}}


# ---------------------------------------------------------------- success


def test_returns_lyrics_as_text_and_stanzas(client: TestClient, upstream: Upstream) -> None:
    upstream.page("/artista-inventado/cancion-de-prueba/", html())

    r = post(client)

    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json"
    assert r.json() == {
        "provider": "letras",
        "source_url": SONG,
        "title": "Canción de prueba",
        "artist": "Artista Inventado",
        "lyrics": "Primera línea\nSegunda línea\n\nCoro\nCoro",
        "stanzas": [["Primera línea", "Segunda línea"], ["Coro", "Coro"]],
    }


def test_response_has_no_html_and_text_matches_stanzas(
    client: TestClient, upstream: Upstream
) -> None:
    upstream.page("/artista-inventado/cancion-de-prueba/", html())

    r = post(client)

    body = r.json()
    assert "<" not in r.text
    assert "First line" not in r.text  # the translation
    assert body["lyrics"] == "\n\n".join("\n".join(stanza) for stanza in body["stanzas"])
    assert all(line and line == line.strip() for stanza in body["stanzas"] for line in stanza)


def test_fetches_the_pinned_address_with_the_hostname_for_tls(
    client: TestClient, upstream: Upstream
) -> None:
    upstream.page("/artista-inventado/cancion-de-prueba/", html())

    post(client)

    (request,) = upstream.requests
    assert upstream.resolved == ["www.letras.com"]
    assert request.url.host == PUBLIC_IP
    assert request.headers["host"] == "www.letras.com"
    assert request.extensions["sni_hostname"] == "www.letras.com"
    assert request.headers["user-agent"] == USER_AGENT
    assert "x-api-key" not in request.headers  # our credentials never go upstream


def test_only_validated_parts_of_the_link_reach_upstream(
    client: TestClient, upstream: Upstream
) -> None:
    upstream.page("/artista/cancion", html())

    r = post(client, "  https://LETRAS.com:443//Artista/Cancion?next=//evil.test#x  ")

    assert r.status_code == 200
    assert r.json()["source_url"] == "https://letras.com/artista/cancion"
    (request,) = upstream.requests
    assert request.url.path == "/artista/cancion"
    assert request.url.query == b""


def test_metadata_is_null_when_the_page_does_not_state_it(
    client: TestClient, upstream: Upstream
) -> None:
    upstream.page("/a/b/", html('<div class="lyric-original"><p>La</p></div>'))

    r = post(client, "https://www.letras.com/a/b/")

    assert r.status_code == 200
    assert r.json()["title"] is None
    assert r.json()["artist"] is None


def test_page_charset_from_the_header_is_honoured(client: TestClient, upstream: Upstream) -> None:
    page = '<div class="lyric-original"><p>Corazón</p></div>'.encode("latin-1")
    upstream.page(
        "/a/b/",
        httpx.Response(200, headers={"content-type": "text/html; charset=ISO-8859-1"}, content=page),
    )

    assert post(client, "https://www.letras.com/a/b/").json()["stanzas"] == [["Corazón"]]


# ---------------------------------------------------------------- auth and input


def test_requires_the_api_key(client: TestClient, upstream: Upstream) -> None:
    for headers in ({}, {"X-API-Key": "wrong"}):
        r = client.post(URL, json={"url": SONG}, headers=headers)
        assert r.status_code == 401
        assert r.json()["detail"]["code"] == "unauthorized"
    assert upstream.requests == []


@pytest.mark.parametrize(
    "body",
    [{}, {"url": None}, {"url": 5}, {"url": ""}, {"url": "https://letras.com/a/" + "b" * 2048}, []],
)
def test_malformed_body_is_fastapis_422(client: TestClient, body: object) -> None:
    r = client.post(URL, json=body, headers=AUTH)

    assert r.status_code == 422
    assert isinstance(r.json()["detail"], list)


def test_oversized_body_is_refused_by_the_shared_middleware(
    make_client: Callable[..., TestClient], upstream: Upstream
) -> None:
    client = make_client(max_request_bytes=1024)

    r = client.post(URL, json={"url": SONG, "padding": "x" * 2048}, headers=AUTH)

    assert r.status_code == 413
    assert r.json()["detail"]["code"] == "request_too_large"
    assert upstream.requests == []


@pytest.mark.parametrize(
    ("url", "code"),
    [
        ("not a url", "invalid_url"),
        ("https://www.letras.com/artista/", "invalid_url"),
        ("https://example.com/artista/cancion", "unsupported_provider"),
        ("https://letras.com.evil.test/artista/cancion", "unsupported_provider"),
        ("https://169.254.169.254/latest/meta-data", "unsupported_provider"),
        ("http://www.letras.com/artista/cancion", "disallowed_destination"),
        ("https://www.letras.com:8443/artista/cancion", "disallowed_destination"),
        ("https://user:pass@www.letras.com/artista/cancion", "disallowed_destination"),
    ],
)
def test_rejected_links_never_touch_the_network(
    client: TestClient, upstream: Upstream, url: str, code: str
) -> None:
    assert_error(post(client, url), code)
    assert upstream.resolved == []
    assert upstream.requests == []


# ---------------------------------------------------------------- SSRF


@pytest.mark.parametrize(
    "addresses",
    [["127.0.0.1"], ["10.0.0.7"], ["169.254.169.254"], ["::1"], [PUBLIC_IP, "192.168.1.1"]],
)
def test_host_resolving_to_an_internal_address_is_refused(
    client: TestClient, upstream: Upstream, addresses: list[str]
) -> None:
    upstream.addresses["www.letras.com"] = addresses

    assert_error(post(client), "disallowed_destination")
    assert upstream.requests == []


def test_redirect_hop_resolving_inward_is_refused(client: TestClient, upstream: Upstream) -> None:
    # Same song, other allowed host: followed, but that host must pass the
    # address check too.
    upstream.page("/a/b", redirect("https://www.letras.com/a/b"))
    upstream.addresses["www.letras.com"] = ["10.0.0.7"]

    assert_error(post(client, "https://letras.com/a/b"), "disallowed_destination")
    assert upstream.resolved == ["letras.com", "www.letras.com"]
    assert upstream.asked == ["letras.com/a/b"]


@pytest.mark.parametrize(
    "location",
    [
        "https://evil.test/a/b",
        "http://www.letras.com/a/b",
        "https://www.letras.com:8443/a/b",
        "https://user@www.letras.com/a/b",
        "//evil.test/a/b",
        "https://127.0.0.1/a/b",
        "http://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://[",
        "",
    ],
)
def test_redirects_off_the_allowed_destination_are_not_followed(
    client: TestClient, upstream: Upstream, location: str
) -> None:
    upstream.page("/a/b", redirect(location))

    assert_error(post(client, "https://www.letras.com/a/b"), "upstream_invalid_response")
    assert upstream.asked == ["www.letras.com/a/b"]
    assert upstream.resolved == ["www.letras.com"]


def test_redirect_without_location_is_an_invalid_response(
    client: TestClient, upstream: Upstream
) -> None:
    upstream.page("/a/b", httpx.Response(302))

    assert_error(post(client, "https://www.letras.com/a/b"), "upstream_invalid_response")


# ---------------------------------------------------------------- redirects


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_follows_redirects_to_the_same_song(
    client: TestClient, upstream: Upstream, status: int
) -> None:
    upstream.page("letras.com/a/b", redirect("https://www.letras.com/a/b", status))
    upstream.page("www.letras.com/a/b", redirect("/A/B/", status))  # relative, other case
    upstream.page("www.letras.com/a/b/", html())

    r = post(client, "https://letras.com/a/b")

    assert r.status_code == 200
    assert r.json()["source_url"] == "https://www.letras.com/a/b/"
    assert upstream.asked == ["letras.com/a/b", "www.letras.com/a/b", "www.letras.com/a/b/"]
    assert upstream.resolved == ["letras.com", "www.letras.com", "www.letras.com"]


@pytest.mark.parametrize(
    "location",
    [
        "https://www.letras.com/a/otra-cancion/",  # how Letras answers a missing song
        "https://www.letras.com/otro-artista/b/",
        "/a/otra-cancion/",
        "https://www.letras.com/a/",  # the artist page
        "https://www.letras.com/",
        "/mais-acessadas/top/musicas/",
    ],
)
def test_redirect_to_another_page_is_song_not_found_and_is_not_fetched(
    client: TestClient, upstream: Upstream, location: str
) -> None:
    upstream.page("/a/b/", redirect(location))
    upstream.page("/a/otra-cancion/", html())

    assert_error(post(client, "https://www.letras.com/a/b/"), "song_not_found")
    assert upstream.asked == ["www.letras.com/a/b/"]


def test_redirect_loop_stops_at_the_limit(client: TestClient, upstream: Upstream) -> None:
    upstream.page("/a/b/", redirect("/a/b/"))

    assert_error(post(client, "https://www.letras.com/a/b/"), "upstream_invalid_response")
    assert len(upstream.requests) == MAX_REDIRECTS + 1


# ---------------------------------------------------------------- upstream failures


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (404, "song_not_found"),
        (410, "song_not_found"),
        (401, "upstream_access_denied"),
        (403, "upstream_access_denied"),
        (451, "upstream_access_denied"),
        (500, "upstream_unavailable"),
        (502, "upstream_unavailable"),
        (503, "upstream_unavailable"),
        (204, "upstream_invalid_response"),
        (206, "upstream_invalid_response"),
        (304, "upstream_invalid_response"),
        (400, "upstream_invalid_response"),
    ],
)
def test_upstream_status_maps_to_a_stable_code(
    client: TestClient, upstream: Upstream, status: int, code: str
) -> None:
    secret = "<html>internal upstream detail 10.0.0.1</html>"
    upstream.page("/a/b/", httpx.Response(status, headers=HTML, content=secret))

    r = post(client, "https://www.letras.com/a/b/")

    assert_error(r, code)
    assert "internal upstream detail" not in r.text
    assert len(upstream.requests) == 1  # no retry


@pytest.mark.parametrize(
    ("retry_after", "expected"),
    [
        ("30", "30"),
        ("999999", "3600"),  # capped
        ("0", None),
        ("-5", None),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("soon\r\nX-Injected: 1", None),
        (None, None),
    ],
)
def test_upstream_429_is_rate_limited_with_a_safe_retry_after(
    client: TestClient, upstream: Upstream, retry_after: str | None, expected: str | None
) -> None:
    headers = [(b"retry-after", retry_after.encode())] if retry_after is not None else []
    upstream.page("/a/b/", httpx.Response(429, headers=headers))

    r = post(client, "https://www.letras.com/a/b/")

    assert_error(r, "upstream_rate_limited")
    assert r.headers.get("retry-after") == expected
    assert "x-injected" not in r.headers
    assert len(upstream.requests) == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ConnectTimeout("timed out"), "upstream_timeout"),
        (httpx.ReadTimeout("timed out"), "upstream_timeout"),
        (httpx.ConnectError("[Errno 111] connection refused 10.0.0.1"), "upstream_unavailable"),
        (httpx.ReadError("reset"), "upstream_unavailable"),
    ],
)
def test_network_failures_map_to_a_stable_code(
    client: TestClient, upstream: Upstream, error: Exception, code: str
) -> None:
    upstream.page("/a/b/", error)

    r = post(client, "https://www.letras.com/a/b/")

    assert_error(r, code)
    assert "10.0.0.1" not in r.text


def test_logs_the_class_of_a_network_failure_but_not_its_message(
    client: TestClient, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    upstream.page("/a/b/", httpx.ConnectError("connection reset by 10.0.0.1"))
    upstream.page("/a/c/", httpx.Response(503, headers=HTML))

    with caplog.at_level(logging.INFO, logger="cloudy_api"):
        post(client, "https://www.letras.com/a/b/")
        post(client, "https://www.letras.com/a/c/")

    lines = [r.getMessage() for r in caplog.records if r.name.endswith("lyrics_extractor")]
    assert [line.split(" duration_ms=")[0] for line in lines] == [
        "lyrics.extract provider=letras code=upstream_unavailable cause=ConnectError",
        # An HTTP status is not an exception: nothing to name.
        "lyrics.extract provider=letras code=upstream_unavailable",
    ]
    assert "10.0.0.1" not in "\n".join(lines)


def test_dns_failure_is_unavailable(client: TestClient, upstream: Upstream) -> None:
    async def failing(host: str) -> list[str]:
        raise OSError("Name or service not known")

    upstream.dns = failing

    assert_error(post(client), "upstream_unavailable")


@pytest.mark.parametrize("content_type", ["application/json", "text/plain", "application/pdf"])
def test_non_html_page_is_an_invalid_response(
    client: TestClient, upstream: Upstream, content_type: str
) -> None:
    upstream.page(
        "/a/b/", httpx.Response(200, headers={"content-type": content_type}, content=PAGE)
    )

    assert_error(post(client, "https://www.letras.com/a/b/"), "upstream_invalid_response")


def test_page_over_the_byte_cap_is_an_invalid_response(
    make_client: Callable[..., TestClient], upstream: Upstream
) -> None:
    client = make_client(lyrics_fetch_max_bytes=2048)
    upstream.page("/a/b/", html(PAGE + "<!-- " + "x" * 4096 + " -->"))
    upstream.page("/a/c/", html())

    assert_error(post(client, "https://www.letras.com/a/b/"), "upstream_invalid_response")
    assert post(client, "https://www.letras.com/a/c/").status_code == 200


def test_whole_retrieval_has_one_deadline(
    make_client: Callable[..., TestClient], upstream: Upstream
) -> None:
    client = make_client(lyrics_fetch_timeout_seconds=0.05)

    async def slow(host: str) -> list[str]:
        await asyncio.sleep(5)
        return [PUBLIC_IP]  # pragma: no cover - cancelled by the deadline

    upstream.dns = slow

    assert_error(post(client), "upstream_timeout")
    assert upstream.requests == []


# ---------------------------------------------------------------- page content


@pytest.mark.parametrize(
    "page",
    [
        "<html><head><title>Just a moment...</title></head><body><h1>Verifying…</h1></body></html>",
        "<html><body><h1>Canción</h1><p>Uno<br>Dos</p></body></html>",  # no whole-page fallback
        '<html><body><div class="lyric-original"> </div></body></html>',
        "",
    ],
)
def test_page_without_the_lyrics_container_is_lyrics_not_found(
    client: TestClient, upstream: Upstream, page: str
) -> None:
    upstream.page("/a/b/", html(page))

    assert_error(post(client, "https://www.letras.com/a/b/"), "lyrics_not_found")


def test_too_many_lines_is_lyrics_too_long(client: TestClient, upstream: Upstream) -> None:
    upstream.page("/a/b/", html(f'<div class="lyric-original"><p>{"la<br>" * 301}</p></div>'))

    assert_error(post(client, "https://www.letras.com/a/b/"), "lyrics_too_long")


def test_unexpected_failure_is_a_500_with_the_envelope(
    client: TestClient, upstream: Upstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object) -> None:
        raise RuntimeError("parser exploded on <div>secret lyrics</div>")

    upstream.page("/a/b/", html())
    monkeypatch.setattr(lyrics_extractor, "parse_song_page", boom)

    r = post(client, "https://www.letras.com/a/b/")

    assert_error(r, "extraction_failed")
    assert "secret" not in r.text


# ---------------------------------------------------------------- logging and limits


def test_logs_outcome_without_the_url_or_the_lyrics(
    client: TestClient, upstream: Upstream, caplog: pytest.LogCaptureFixture
) -> None:
    upstream.page("/artista-inventado/cancion-de-prueba/", html())

    with caplog.at_level(logging.INFO, logger="cloudy_api"):
        post(client)
        post(client, "https://www.letras.com/a/missing/")
        post(client, "https://evil.test/a/b")

    lines = [r.getMessage() for r in caplog.records if r.name.endswith("lyrics_extractor")]
    assert [line.split(" duration_ms=")[0] for line in lines] == [
        "lyrics.extract provider=letras code=ok",
        "lyrics.extract provider=letras code=song_not_found",
        "lyrics.extract provider=letras code=unsupported_provider",
    ]
    logged = "\n".join(lines)
    for private in ("cancion-de-prueba", "evil.test", "Primera línea", PUBLIC_IP):
        assert private not in logged


@pytest.mark.anyio
async def test_fetches_are_limited_and_the_rest_wait(settings: Settings) -> None:
    active = peak = 0
    release = asyncio.Event()

    async def resolve(host: str) -> list[str]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await release.wait()
        active -= 1
        return [PUBLIC_IP]

    extractor = LyricsExtractor(
        settings.model_copy(update={"lyrics_extract_concurrency": 2}),
        transport=httpx.MockTransport(lambda request: html()),
        resolver=resolve,
    )

    tasks = [asyncio.create_task(extractor.extract(SONG)) for _ in range(5)]
    await asyncio.sleep(0.05)
    assert (active, peak) == (2, 2)
    release.set()
    results = await asyncio.gather(*tasks)

    assert peak == 2
    assert [result.stanzas[0][0] for result in results] == ["Primera línea"] * 5


@pytest.mark.anyio
async def test_waiting_for_a_slot_counts_against_the_deadline(settings: Settings) -> None:
    release = asyncio.Event()

    async def resolve(host: str) -> list[str]:
        await release.wait()
        return [PUBLIC_IP]

    extractor = LyricsExtractor(
        settings.model_copy(
            update={"lyrics_extract_concurrency": 1, "lyrics_fetch_timeout_seconds": 0.05}
        ),
        transport=httpx.MockTransport(lambda request: html()),
        resolver=resolve,
    )

    results = await asyncio.gather(
        extractor.extract(SONG), extractor.extract(SONG), return_exceptions=True
    )

    assert [type(r) for r in results] == [ExtractionError, ExtractionError]
    assert {r.code for r in results} == {"upstream_timeout"}  # type: ignore[union-attr]
    # The slot is free again afterwards.
    release.set()
    assert (await extractor.extract(SONG)).provider == "letras"


def test_error_table_statuses_match_the_contract() -> None:
    assert {code: status for code, (status, _) in ERRORS.items()} == {
        "invalid_url": 422,
        "unsupported_provider": 422,
        "disallowed_destination": 403,
        "song_not_found": 404,
        "lyrics_not_found": 422,
        "lyrics_too_long": 422,
        "upstream_access_denied": 502,
        "upstream_rate_limited": 503,
        "upstream_timeout": 504,
        "upstream_invalid_response": 502,
        "upstream_unavailable": 502,
        "extraction_failed": 500,
    }


# ---------------------------------------------------------------- OpenAPI


def test_openapi_documents_the_route(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    operation = schema["paths"][URL]["post"]

    assert operation["operationId"] == "extract_lyrics"
    assert operation["tags"] == ["lyrics"]
    assert set(operation["responses"]) == {
        "200", "401", "403", "404", "413", "422", "500", "502", "503", "504"
    }
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/ExtractedLyrics"
    }
    # Every code the route can return is named in its docs.
    documented = " ".join(r["description"] for r in operation["responses"].values())
    for code in ERRORS:
        assert f"`{code}`" in documented
    (example,) = schema["components"]["schemas"]["ExtractedLyrics"]["examples"]
    assert example["lyrics"] == "\n\n".join("\n".join(s) for s in example["stanzas"])
    assert "/api/lyrics/extract" in schema["info"]["description"]


def test_existing_presentation_routes_are_unchanged(client: TestClient) -> None:
    paths = client.get("/openapi.json").json()["paths"]
    assert {"/api/lyrics/pptx", "/api/lyrics/pptx/batch"} <= set(paths)

    r = client.post(
        "/api/lyrics/pptx",
        json={"html": '<div class="lyric-original"><p>Uno<br>Dos</p></div>'},
        headers=AUTH,
    )
    assert r.status_code == 200
