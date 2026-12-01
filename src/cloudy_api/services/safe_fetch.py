"""Fetch one HTML page from a host the caller already allow-listed, safely.

The SSRF defence is enforced at connection time, not by a DNS pre-check: the
host is resolved here, every address it resolves to must be public, and the
request is then sent to that exact address (TLS SNI and certificate
verification still use the hostname). A second, different DNS answer can't be
used because the client never resolves the name itself.

Redirects are not followed here; the caller validates each hop and calls again.
The body is streamed and cut off at ``max_bytes``.
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

Resolver = Callable[[str], Awaitable[list[str]]]
IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
# Globally routable ranges that can still lead to an internal IPv4 address.
_TUNNELED = tuple(
    ipaddress.ip_network(net)
    for net in (
        "64:ff9b::/96",  # NAT64
        "64:ff9b:1::/48",  # local-use NAT64
        "2002::/16",  # 6to4
        "2001::/32",  # Teredo
    )
)


class FetchError(Exception):
    """The page could not be fetched. ``code`` is the API error code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class FetchedPage:
    status: int
    headers: httpx.Headers
    # Only read for a 200; empty otherwise.
    body: bytes = b""
    # Charset declared in Content-Type, if any.
    encoding: str | None = None


async def resolve_host(host: str) -> list[str]:
    """Every address ``host`` resolves to, through the system resolver."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def is_public_address(address: IpAddress) -> bool:
    """True only for addresses on the public internet (no private, loopback,
    link-local, reserved, multicast or IPv4-in-IPv6 tunnel ranges).
    """
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if not address.is_global or address.is_multicast:
        return False
    return not any(address in network for network in _TUNNELED)


async def resolve_public_address(host: str, resolver: Resolver) -> IpAddress:
    """The address to connect to. Fails closed: if *any* address of ``host`` is
    not public, the host is refused. IPv4 is preferred when both exist.
    """
    try:
        raw = await resolver(host)
    except OSError as exc:
        raise FetchError("upstream_unavailable") from exc
    if not raw:
        raise FetchError("upstream_unavailable")
    try:
        addresses = [ipaddress.ip_address(item) for item in raw]
    except ValueError as exc:
        raise FetchError("disallowed_destination") from exc
    if not all(is_public_address(address) for address in addresses):
        raise FetchError("disallowed_destination")
    return min(addresses, key=lambda address: address.version)


async def _read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    declared = response.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > max_bytes:
        raise FetchError("upstream_invalid_response")
    body = bytearray()
    # Decoded (decompressed) bytes, so a small compressed body can't expand
    # past the cap unnoticed.
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) > max_bytes:
            raise FetchError("upstream_invalid_response")
    return bytes(body)


async def fetch_html(
    client: httpx.AsyncClient,
    host: str,
    path: str,
    *,
    resolver: Resolver,
    max_bytes: int,
) -> FetchedPage:
    """GET ``https://<host><path>`` pinned to a verified public address.

    ``client`` must not follow redirects or read proxy settings from the
    environment (see ``new_client``). Raises ``FetchError``.
    """
    address = await resolve_public_address(host, resolver)
    literal = f"[{address}]" if address.version == 6 else str(address)
    try:
        async with client.stream(
            "GET",
            f"https://{literal}{path}",
            headers={"Host": host},
            # TLS is negotiated and the certificate verified for the hostname,
            # not for the address we connect to.
            extensions={"sni_hostname": host},
        ) as response:
            if response.status_code != httpx.codes.OK:
                return FetchedPage(response.status_code, response.headers)
            media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if media_type not in _HTML_TYPES:
                raise FetchError("upstream_invalid_response")
            body = await _read_capped(response, max_bytes)
            return FetchedPage(
                response.status_code, response.headers, body, response.charset_encoding
            )
    except httpx.TimeoutException as exc:
        raise FetchError("upstream_timeout") from exc
    except httpx.DecodingError as exc:
        raise FetchError("upstream_invalid_response") from exc
    except httpx.HTTPError as exc:
        raise FetchError("upstream_unavailable") from exc


def new_client(
    *, user_agent: str, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """A client suited to ``fetch_html``: TLS verification on, no redirects, and
    ``trust_env=False`` so a proxy from the environment can't reroute the
    request away from the address that was checked.
    """
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(10.0, connect=5.0),
        headers={
            "User-Agent": user_agent,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "es,en;q=0.5",
        },
    )
