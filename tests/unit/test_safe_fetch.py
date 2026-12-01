import gzip
import ipaddress
from collections.abc import Callable

import httpx
import pytest

from cloudy_api.services.safe_fetch import (
    FetchError,
    fetch_html,
    is_public_address,
    new_client,
    resolve_host,
    resolve_public_address,
)

pytestmark = pytest.mark.anyio

HOST = "www.letras.com"
PUBLIC_V4 = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"
HTML = {"content-type": "text/html; charset=utf-8"}

Handler = Callable[[httpx.Request], httpx.Response]


def resolver_for(*addresses: str) -> Callable[[str], object]:
    async def resolve(host: str) -> list[str]:
        return list(addresses)

    return resolve


async def get(handler: Handler, *addresses: str, max_bytes: int = 1024, path: str = "/a/b/"):
    async with new_client(user_agent="test", transport=httpx.MockTransport(handler)) as client:
        return await fetch_html(
            client,
            HOST,
            path,
            resolver=resolver_for(*(addresses or (PUBLIC_V4,))),  # type: ignore[arg-type]
            max_bytes=max_bytes,
        )


# ---------------------------------------------------------------- addresses


@pytest.mark.parametrize("address", [PUBLIC_V4, "8.8.8.8", PUBLIC_V6, "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_public_address(ipaddress.ip_address(address))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",  # loopback
        "10.0.0.1",  # private
        "172.16.5.4",
        "192.168.1.1",
        "169.254.169.254",  # link-local (cloud metadata)
        "100.64.0.1",  # carrier-grade NAT (Railway private networking range)
        "0.0.0.0",
        "224.0.0.1",  # multicast
        "240.0.0.1",  # reserved
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",  # link-local
        "fc00::1",  # unique local
        "fd12:3456:789a::1",
        "ff02::1",  # multicast
        "ff0e::1",  # global-scope multicast
        "::ffff:127.0.0.1",  # IPv4-mapped loopback
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "2001:db8::1",  # documentation
    ],
)
def test_internal_addresses_are_refused(address: str) -> None:
    assert not is_public_address(ipaddress.ip_address(address))


async def test_resolves_to_a_public_address_preferring_ipv4() -> None:
    address = await resolve_public_address(HOST, resolver_for(PUBLIC_V6, PUBLIC_V4))  # type: ignore[arg-type]
    assert str(address) == PUBLIC_V4


@pytest.mark.parametrize(
    "addresses",
    [
        ("127.0.0.1",),
        ("10.1.2.3",),
        ("::1",),
        # One internal address among public ones refuses the whole host.
        (PUBLIC_V4, "192.168.0.10"),
        (PUBLIC_V6, "::ffff:127.0.0.1"),
        ("fe80::1%eth0",),
        ("not-an-address",),
    ],
)
async def test_a_host_with_any_internal_address_is_disallowed(addresses: tuple[str, ...]) -> None:
    with pytest.raises(FetchError) as excinfo:
        await resolve_public_address(HOST, resolver_for(*addresses))  # type: ignore[arg-type]
    assert excinfo.value.code == "disallowed_destination"


async def test_dns_failure_or_no_answer_is_unavailable() -> None:
    async def failing(host: str) -> list[str]:
        raise OSError("getaddrinfo failed")

    for resolver in (failing, resolver_for()):
        with pytest.raises(FetchError) as excinfo:
            await resolve_public_address(HOST, resolver)  # type: ignore[arg-type]
        assert excinfo.value.code == "upstream_unavailable"


async def test_system_resolver_returns_addresses() -> None:
    # Offline-safe: localhost resolves without a network, and is refused.
    addresses = await resolve_host("localhost")
    assert addresses
    assert all(ipaddress.ip_address(a).is_loopback for a in addresses)
    with pytest.raises(FetchError) as excinfo:
        await resolve_public_address("localhost", resolve_host)
    assert excinfo.value.code == "disallowed_destination"


# ---------------------------------------------------------------- fetching


async def test_connects_to_the_checked_address_and_keeps_the_hostname_for_tls() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers=HTML, content="<p>hola</p>")

    page = await get(handler)

    (request,) = seen
    assert request.method == "GET"
    assert str(request.url) == f"https://{PUBLIC_V4}/a/b/"  # the address, never the name
    assert request.headers["host"] == HOST
    assert request.extensions["sni_hostname"] == HOST
    assert request.headers["user-agent"] == "test"
    assert page.status == 200
    assert page.body == b"<p>hola</p>"
    assert page.encoding == "utf-8"


async def test_ipv6_addresses_are_bracketed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, headers={"content-type": "application/xhtml+xml"}, content="x")

    page = await get(handler, PUBLIC_V6)

    assert seen[0].url.host == PUBLIC_V6
    assert str(seen[0].url) == f"https://[{PUBLIC_V6}]/a/b/"
    assert page.encoding is None


async def test_nothing_is_sent_when_the_host_resolves_inward() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("request was sent")

    with pytest.raises(FetchError) as excinfo:
        await get(handler, "169.254.169.254")
    assert excinfo.value.code == "disallowed_destination"


async def test_the_address_is_checked_again_on_every_call() -> None:
    # DNS rebinding: a name that answers publicly first and internally later
    # is refused on the later call; no earlier answer is reused.
    answers = iter([[PUBLIC_V4], ["127.0.0.1"]])

    async def rebinding(host: str) -> list[str]:
        return next(answers)

    transport = httpx.MockTransport(lambda request: httpx.Response(200, headers=HTML))
    async with new_client(user_agent="test", transport=transport) as client:
        first = await fetch_html(client, HOST, "/a/b", resolver=rebinding, max_bytes=10)
        assert first.status == 200
        with pytest.raises(FetchError) as excinfo:
            await fetch_html(client, HOST, "/a/b", resolver=rebinding, max_bytes=10)
    assert excinfo.value.code == "disallowed_destination"


async def test_client_ignores_environment_proxies_and_does_not_follow_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.internal:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.internal:3128")
    async with new_client(user_agent="test") as client:
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert client._mounts == {}  # no proxy transport was mounted


async def test_redirects_and_errors_are_returned_without_a_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.test/"}, content="secret")

    page = await get(handler)

    assert page.status == 302
    assert page.headers["location"] == "https://evil.test/"
    assert page.body == b""


@pytest.mark.parametrize(
    "content_type",
    ["application/json", "text/plain", "image/png", "application/octet-stream", ""],
)
async def test_non_html_is_an_invalid_response(content_type: str) -> None:
    headers = {"content-type": content_type} if content_type else {}

    with pytest.raises(FetchError) as excinfo:
        await get(lambda request: httpx.Response(200, headers=headers, content=b"{}"))
    assert excinfo.value.code == "upstream_invalid_response"


async def test_body_at_the_limit_is_read_and_one_byte_more_is_refused() -> None:
    def page(size: int) -> Handler:
        return lambda request: httpx.Response(200, headers=HTML, content=b"x" * size)

    assert len((await get(page(64), max_bytes=64)).body) == 64
    with pytest.raises(FetchError) as excinfo:
        await get(page(65), max_bytes=64)
    assert excinfo.value.code == "upstream_invalid_response"


async def test_oversized_stream_without_content_length_is_cut_off() -> None:
    sent = 0

    async def chunks():
        nonlocal sent
        for _ in range(1000):
            sent += 1
            yield b"x" * 100

    with pytest.raises(FetchError) as excinfo:
        await get(lambda request: httpx.Response(200, headers=HTML, content=chunks()), max_bytes=250)
    assert excinfo.value.code == "upstream_invalid_response"
    assert sent < 10  # stopped reading, didn't drain the stream


async def test_compressed_body_is_capped_by_its_decoded_size() -> None:
    body = gzip.compress(b"a" * 100_000)
    assert len(body) < 1024
    headers = {**HTML, "content-encoding": "gzip"}

    with pytest.raises(FetchError) as excinfo:
        await get(lambda request: httpx.Response(200, headers=headers, content=body), max_bytes=1024)
    assert excinfo.value.code == "upstream_invalid_response"


async def test_corrupt_compressed_body_is_an_invalid_response() -> None:
    headers = {**HTML, "content-encoding": "gzip"}

    with pytest.raises(FetchError) as excinfo:
        await get(lambda request: httpx.Response(200, headers=headers, content=b"not gzip"))
    assert excinfo.value.code == "upstream_invalid_response"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (httpx.ConnectTimeout("slow"), "upstream_timeout"),
        (httpx.ReadTimeout("slow"), "upstream_timeout"),
        (httpx.ConnectError("refused"), "upstream_unavailable"),
        (httpx.RemoteProtocolError("garbage"), "upstream_unavailable"),
    ],
)
async def test_transport_errors_are_translated(error: Exception, code: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(FetchError) as excinfo:
        await get(handler)
    assert excinfo.value.code == code
