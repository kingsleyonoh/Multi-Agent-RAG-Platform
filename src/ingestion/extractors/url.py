"""URL extractor with SSRF protection, DNS pinning, redirect guards, and size limits.

Fetches a public HTTP(S) URL via ``httpx`` and extracts visible text using
BeautifulSoup offloaded to a worker thread.  Script and style tags are
removed before extraction.

Security & reliability guarantees:
- Only ``http`` and ``https`` URLs without embedded credentials are allowed.
- Fail-closed DNS resolution: resolution errors or empty answers are rejected.
- All non-global IPs (private, loopback, link-local, multicast, reserved,
  unspecified, RFC 6598 CGNAT ``100.64.0.0/10`` including Alibaba metadata
  ``100.100.100.200``, IPv4-mapped IPv6, 6to4, Teredo, and NAT64 prefixes
  ``64:ff9b::/96`` and ``64:ff9b:1::/48``) are blocked.
- DNS-rebinding TOCTOU is eliminated by validating every resolved IP and
  pinning the ``httpx`` connection directly to a validated IP while preserving
  the ``Host`` header and TLS SNI (``extensions["sni_hostname"]``).
- Redirects are followed manually with a strict hop cap, re-validating and
  re-pinning every redirect hop before requesting it.
- Response bodies are streamed with a hard byte limit to prevent memory DoS.
- HTML parsing runs in ``asyncio.to_thread`` so the event loop is not blocked.

Usage::

    from src.ingestion.extractors.url import extract

    text = await extract("https://example.com/page")
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
from bs4 import BeautifulSoup

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address

DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB
DEFAULT_MAX_REDIRECTS = 5
_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


def _is_blocked_ip(ip: IPAddress) -> bool:
    """Return True if *ip* is non-global or embeds a non-public IP address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_blocked_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and _is_blocked_ip(ip.sixtofour):
            return True
        if ip.teredo is not None:
            server_ip, client_ip = ip.teredo
            if _is_blocked_ip(server_ip) or _is_blocked_ip(client_ip):
                return True
        if ip in _NAT64_LOCAL_NETWORK:
            return True
        if ip in _NAT64_WELL_KNOWN_NETWORK:
            embedded_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if _is_blocked_ip(embedded_v4):
                return True
            return True
    else:
        if ip in _CGNAT_NETWORK:
            return True

    return (
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def _resolve_host_ips(hostname: str) -> list[IPAddress]:
    """Resolve *hostname* to IP addresses (fail-closed on DNS failure/empty).

    Raises:
        ValueError: If DNS resolution fails or returns no usable IP addresses.
    """
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise ValueError(f"DNS resolution failed for host: {hostname}") from exc

    ips: list[IPAddress] = []
    seen: set[IPAddress] = set()
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if ip_obj not in seen:
            seen.add(ip_obj)
            ips.append(ip_obj)

    if not ips:
        raise ValueError(f"DNS resolution returned no IP addresses for host: {hostname}")
    return ips


def _select_pinned_ip(ips: list[IPAddress]) -> IPAddress:
    """Choose a validated IP to pin the connection to (preferring IPv4)."""
    for ip in ips:
        if isinstance(ip, ipaddress.IPv4Address):
            return ip
    return ips[0]


def _build_pinned_request(
    url: str,
    pinned_ip: IPAddress,
) -> tuple[str, dict[str, str], dict[str, bytes]]:
    """Build a pinned-IP URL, ``Host`` header, and TLS SNI extension."""
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    original_host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port
    default_port = 443 if scheme == "https" else 80

    try:
        orig_ip = ipaddress.ip_address(original_host.strip("[]"))
    except ValueError:
        orig_ip = None

    host_display = (
        f"[{orig_ip}]"
        if isinstance(orig_ip, ipaddress.IPv6Address)
        else original_host
    )
    host_header = (
        f"{host_display}:{port}"
        if port is not None and port != default_port
        else host_display
    )

    ip_host = (
        f"[{pinned_ip}]"
        if isinstance(pinned_ip, ipaddress.IPv6Address)
        else str(pinned_ip)
    )
    pinned_netloc = f"{ip_host}:{port}" if port is not None else ip_host

    pinned_url = urlunparse((
        scheme,
        pinned_netloc,
        parsed.path or "/",
        parsed.params,
        parsed.query,
        "",
    ))

    headers = {"Host": host_header}
    extensions: dict[str, bytes] = {}
    if scheme == "https" and orig_ip is None:
        extensions["sni_hostname"] = original_host.encode("idna")

    return pinned_url, headers, extensions


async def _validate_and_resolve_url(url: str) -> tuple[str, list[IPAddress]]:
    """Validate *url* against SSRF policy and return ``(cleaned_url, validated_ips)``."""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL must not be empty")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme or 'none'}")

    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid URL port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError(f"Invalid URL port: {port}")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise ValueError("URL must include a valid hostname")

    if hostname in _BLOCKED_HOSTNAMES or hostname.endswith(_BLOCKED_SUFFIXES):
        raise ValueError(f"Blocked internal hostname: {hostname}")

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip):
            raise ValueError(f"Blocked non-public IP address: {hostname}")
        return cleaned, [literal_ip]

    # Reject single-label internal service hostnames (e.g. postgres, redis, neo4j)
    if "." not in hostname:
        raise ValueError(f"Blocked internal hostname: {hostname}")

    # Fail-closed DNS resolution: reject resolution errors, empty results, or any blocked IP
    try:
        raw_ips = await _resolve_host_ips(hostname)
    except (socket.gaierror, OSError) as exc:
        raise ValueError(f"DNS resolution failed for host: {hostname}") from exc

    if not raw_ips:
        raise ValueError(f"DNS resolution returned no IP addresses for host: {hostname}")

    validated_ips: list[IPAddress] = []
    for raw_ip in raw_ips:
        try:
            ip_obj = (
                raw_ip
                if isinstance(raw_ip, (ipaddress.IPv4Address, ipaddress.IPv6Address))
                else ipaddress.ip_address(str(raw_ip))
            )
        except ValueError as exc:
            raise ValueError(f"Invalid resolved IP address for host {hostname}: {raw_ip}") from exc

        if _is_blocked_ip(ip_obj):
            raise ValueError(f"URL resolves to blocked non-public IP: {ip_obj}")
        validated_ips.append(ip_obj)

    return cleaned, validated_ips


async def validate_public_url(url: str) -> str:
    """Validate that *url* is a safe public HTTP(S) URL (SSRF guard).

    Raises:
        ValueError: If the scheme, hostname, credentials, DNS resolution,
            or resolved IP violates the public-URL SSRF policy.
    """
    cleaned, _ = await _validate_and_resolve_url(url)
    return cleaned


def _parse_html(html: str) -> str:
    """Strip non-visible tags and extract plain text from HTML."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True).strip()


async def extract(
    url: str,
    *,
    max_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
) -> str:
    """Fetch *url* safely via pinned validated IP and return visible text content.

    Raises:
        ValueError: On unsafe URL, DNS failure, too many redirects, oversized
            payload, non-200 status, or empty body after parsing.
    """
    current_url, validated_ips = await _validate_and_resolve_url(url)

    for _hop in range(max_redirects + 1):
        pinned_ip = _select_pinned_ip(validated_ips)
        pinned_url, headers, extensions = _build_pinned_request(current_url, pinned_ip)

        async with httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT,
            follow_redirects=False,
        ) as client:
            async with client.stream(
                "GET",
                pinned_url,
                headers=headers,
                extensions=extensions,
            ) as resp:
                if resp.status_code in _REDIRECT_STATUS_CODES:
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError("Redirect response missing Location header")
                    if _hop >= max_redirects:
                        raise ValueError(f"Too many redirects (max {max_redirects})")
                    next_url = urljoin(current_url, location)
                    current_url, validated_ips = await _validate_and_resolve_url(next_url)
                    continue

                if resp.status_code != 200:
                    raise ValueError(
                        f"Failed to fetch URL (status {resp.status_code})"
                    )

                content_length = resp.headers.get("content-length")
                if content_length is not None:
                    try:
                        if int(content_length) > max_bytes:
                            raise ValueError(
                                f"DOCUMENT_TOO_LARGE: URL response exceeds {max_bytes} bytes"
                            )
                    except ValueError as exc:
                        if "DOCUMENT_TOO_LARGE" in str(exc):
                            raise

                chunks: list[bytes] = []
                total_read = 0
                async for chunk in resp.aiter_bytes():
                    total_read += len(chunk)
                    if total_read > max_bytes:
                        raise ValueError(
                            f"DOCUMENT_TOO_LARGE: URL response exceeds {max_bytes} bytes"
                        )
                    chunks.append(chunk)

                encoding = resp.encoding or "utf-8"
                html_text = b"".join(chunks).decode(encoding, errors="replace")
                break
    else:
        raise ValueError(f"Too many redirects (max {max_redirects})")

    text = await asyncio.to_thread(_parse_html, html_text)
    if not text:
        raise ValueError("EMPTY_DOCUMENT")
    return text
