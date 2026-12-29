"""URL extractor with SSRF protection, redirect guards, and size limits.

Fetches a public HTTP(S) URL via ``httpx`` and extracts visible text using
BeautifulSoup offloaded to a worker thread.  Script and style tags are
removed before extraction.

Security & reliability guarantees:
- Only ``http`` and ``https`` URLs without embedded credentials are allowed.
- Private, loopback, link-local, multicast, reserved, and unspecified IPs
  (including IPv4-mapped IPv6 and cloud metadata endpoints) are blocked.
- Redirects are followed manually with a strict hop cap, re-validating every
  redirect target against the SSRF policy before requesting it.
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
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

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


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if *ip* is non-public (private, loopback, link-local, etc.)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


async def _resolve_host_ips(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve *hostname* to IP addresses using the event loop's async resolver."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []

    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        addr = info[4][0]
        try:
            ips.append(ipaddress.ip_address(addr.split("%", 1)[0]))
        except ValueError:
            continue
    return ips


async def validate_public_url(url: str) -> str:
    """Validate that *url* is a safe public HTTP(S) URL (SSRF guard).

    Raises:
        ValueError: If the scheme, hostname, credentials, or resolved IP
            violates the public-URL SSRF policy.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL must not be empty")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme or 'none'}")

    if parsed.username or parsed.password:
        raise ValueError("URLs with embedded credentials are not allowed")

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
        return cleaned

    # Reject single-label internal service hostnames (e.g. postgres, redis, neo4j)
    if "." not in hostname:
        raise ValueError(f"Blocked internal hostname: {hostname}")

    # DNS resolution check to prevent internal hostnames / DNS rebinding
    resolved_ips = await _resolve_host_ips(hostname)
    for ip in resolved_ips:
        if _is_blocked_ip(ip):
            raise ValueError(f"URL resolves to blocked non-public IP: {ip}")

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
    """Fetch *url* safely and return the visible text content.

    Raises:
        ValueError: On unsafe URL, too many redirects, oversized payload,
            non-200 status, or empty body after parsing.
    """
    current_url = await validate_public_url(url)

    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        follow_redirects=False,
    ) as client:
        for _hop in range(max_redirects + 1):
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in _REDIRECT_STATUS_CODES:
                    location = resp.headers.get("location")
                    if not location:
                        raise ValueError("Redirect response missing Location header")
                    if _hop >= max_redirects:
                        raise ValueError(f"Too many redirects (max {max_redirects})")
                    next_url = urljoin(current_url, location)
                    current_url = await validate_public_url(next_url)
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
