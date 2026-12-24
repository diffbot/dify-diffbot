"""Plugin policy shared by every tool: token format, URL/host guard, safe errors.

HTTP itself is done by the Diffbot Python SDK (see ``tools/sdk.py``); this module
holds only the rules the plugin enforces on top of it.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from urllib.parse import urlparse

TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._~+\-]{16,256}$")
BLOCKED_HOST_SUFFIXES = (".local", ".localhost", ".internal")
BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata.google",
}
# Every label is a decimal, octal or hex number: an IPv4 address in some notation.
_NUMERIC_HOST = re.compile(r"^(?:0x[0-9a-f]*|[0-9]+)(?:\.(?:0x[0-9a-f]*|[0-9]+))*$")


class DiffbotError(Exception):
    """A safe, user-facing Diffbot failure. Messages never include the token."""


def redact(text: str, token: str | None) -> str:
    """Remove the token (and any ``token=`` query value) from text."""
    if token:
        text = text.replace(token, "[redacted]")
    return re.sub(r"(token=)[^&\s\"']+", r"\1[redacted]", text)


def normalize_token(raw: str) -> str:
    if not isinstance(raw, str):
        raise DiffbotError("Diffbot token is required.")
    cleaned = raw.strip()
    if not cleaned:
        raise DiffbotError("Diffbot token is required.")
    if not TOKEN_PATTERN.fullmatch(cleaned):
        raise DiffbotError(
            "Diffbot token format is invalid. Paste the token from app.diffbot.com without spaces."
        )
    return cleaned


def has_unsafe_characters(url: str) -> bool:
    """True for whitespace or control characters, which URL parsers silently drop or keep."""
    return any(char.isspace() or unicodedata.category(char) == "Cc" for char in url)


def validate_public_http_url(url: str) -> str:
    """Allow only http(s) URLs whose host is not an obvious local or metadata target.

    Diffbot fetches the page. This check stops the plugin from asking Diffbot to
    call loopback, link-local, or private literal addresses.
    """
    if not isinstance(url, str):
        raise DiffbotError("A page URL is required.")
    url = url.strip()
    if not url:
        raise DiffbotError("A page URL is required.")
    if len(url) > 2048:
        raise DiffbotError("URL is too long.")
    if has_unsafe_characters(url):
        raise DiffbotError("URL must not contain spaces or control characters.")
    try:
        parsed = urlparse(url)
        username, password, hostname = parsed.username, parsed.password, parsed.hostname
    except ValueError:
        raise DiffbotError("URL is not valid.") from None
    if parsed.scheme not in {"http", "https"}:
        raise DiffbotError("URL must start with http:// or https://.")
    if username or password:
        raise DiffbotError("URL must not include a username or password.")
    check_public_host(hostname or "")
    return url


def check_public_host(hostname: str) -> None:
    """Reject empty, local-named, metadata, and non-global literal hosts."""
    host = hostname.rstrip(".").lower()
    if not host:
        raise DiffbotError("URL must include a host.")
    if host in BLOCKED_HOSTS or host.endswith(BLOCKED_HOST_SUFFIXES):
        raise DiffbotError("URL host is not allowed.")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not _NUMERIC_HOST.fullmatch(host):
            return  # a name; the plugin does no DNS lookups
        try:
            # Shorthand, integer, octal and hex forms such as 127.1 or 2130706433.
            ip = ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            raise DiffbotError("URL host is not allowed.") from None
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise DiffbotError("URL host is not allowed.")


def normalize_page_url(url: str) -> str:
    """Prepend https:// to a bare domain (as the SDK does), then run the host guard."""
    if not isinstance(url, str):
        raise DiffbotError("A page URL is required.")
    url = url.strip()
    if url and "://" not in url:
        url = f"https://{url}"
    return validate_public_http_url(url)
