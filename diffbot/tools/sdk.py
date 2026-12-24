"""Builds the Diffbot SDK client and adapts it to this plugin's policy.

The plugin runs on the ``diffbot`` Python SDK (sync ``Diffbot`` client), pinned to
``diffbot==3.4.1``. Every call goes through the guarded transport built here, and SDK
errors are mapped to token-free plugin messages.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import re
import urllib.request
from urllib.parse import parse_qsl, urlparse
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, cast

import httpx
from diffbot import (
    APIError,
    AuthError,
    Diffbot,
    DiffbotError as SdkError,
    ExtractionError,
    JobError,
    NotFoundError,
    RateLimitError,
    RetryPolicy,
    ValidationError,
)
from diffbot.types import CrawlJob, ExtractResponse

from tools.client import (
    DiffbotError,
    check_public_host,
    has_unsafe_characters,
    normalize_token,
    redact,
    validate_public_http_url,
)

DEFAULT_TIMEOUT = 30.0
MIN_TIMEOUT = 5.0
MAX_TIMEOUT = 300.0  # dify_plugin's request ceiling is 300 s (MAX_REQUEST_TIMEOUT in main.py)
MAX_ATTEMPTS = 3
RETRY_BUDGET = 270.0  # attempts x per-attempt timeout stays under this
# The SDK waits this long past an Extract call's own server-side timeout.
EXTRACT_TIMEOUT_MARGIN = 10.0

INVALID_TOKEN = "Invalid or unauthorized Diffbot token."

_TOKEN_QUERY = re.compile(r"([?&]token=)[^&\s\"']+")


def _redact_query(text: str) -> str:
    return _TOKEN_QUERY.sub(r"\1REDACTED", text)


def _scrub_log_value(value: Any) -> Any:
    """``value`` with token query values redacted; unchanged values keep their type."""
    if isinstance(value, Mapping):
        return {key: _scrub_log_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(_scrub_log_value(item) for item in value)
    if isinstance(value, (str, httpx.URL)):
        text = str(value)
        clean = _redact_query(text)
        return value if clean == text else clean
    return value


class TokenRedactingFilter(logging.Filter):
    """Redact ``token=`` query values: httpx logs full request URLs at INFO."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never break logging
            message = None
        record.msg = _scrub_log_value(record.msg)
        record.args = _scrub_log_value(record.args)
        if message is not None:
            clean = _redact_query(message)
            try:
                same = record.getMessage() == clean
            except Exception:  # noqa: BLE001
                same = False
            if not same:  # e.g. "token=%s", with the value in args
                record.msg, record.args = clean, None
        return True


def install_httpx_token_filter() -> None:
    """Attach the redacting filter to the ``httpx`` logger once."""
    logger = logging.getLogger("httpx")
    if not any(isinstance(item, TokenRedactingFilter) for item in logger.filters):
        logger.addFilter(TokenRedactingFilter())


install_httpx_token_filter()


class GuardedTransport(httpx.BaseTransport):
    """Wraps another transport and refuses private/loopback/metadata hosts and
    non-http(s) schemes before any socket is opened.

    With no ``inner`` transport it honors ``HTTP(S)_PROXY`` / ``ALL_PROXY`` /
    ``NO_PROXY`` like the old ``requests`` client did: httpx ignores the environment
    once an explicit transport is passed, which would break proxied Dify deployments.
    """

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._proxied: dict[str, httpx.BaseTransport] = {}
        if inner is None:
            proxies = urllib.request.getproxies()
            for scheme in ("http", "https"):
                proxy = proxies.get(scheme) or proxies.get("all")
                if proxy:
                    self._proxied[scheme] = httpx.HTTPTransport(proxy=proxy)
        self._inner = inner or httpx.HTTPTransport()

    def _transport_for(self, url: httpx.URL) -> httpx.BaseTransport:
        proxied = self._proxied.get(url.scheme)
        if proxied is None or urllib.request.proxy_bypass(url.host):
            return self._inner
        return proxied

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme not in ("http", "https"):
            raise DiffbotError("Request scheme is not allowed.")
        check_public_host(request.url.host or "")
        return self._transport_for(request.url).handle_request(request)

    def close(self) -> None:
        self._inner.close()
        for transport in self._proxied.values():
            transport.close()


def parse_timeout(value: Any) -> float:
    if value is None or (isinstance(value, str) and not value.strip()):
        return DEFAULT_TIMEOUT
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        raise DiffbotError("Request timeout must be a number of seconds.") from None
    if not MIN_TIMEOUT <= seconds <= MAX_TIMEOUT:
        raise DiffbotError(f"Request timeout must be between {MIN_TIMEOUT:g} and {MAX_TIMEOUT:g} seconds.")
    return seconds


BASE_FIELDS = {
    "api_base": "api_base",
    "kg_base": "kg_base",
    "llm_base": "llm_base",
    "nlp_base": "nlp_base",
}
ALLOWED_BASE_DOMAIN = "diffbot.com"


def validate_base_url(value: str, label: str) -> str:
    """Check an endpoint-override base: https, a Diffbot host, nothing else.

    The token travels to these hosts, so only ``diffbot.com`` and its subdomains pass.
    The trailing slash is stripped because the SDK appends paths directly.
    """
    value = value.strip()
    if len(value) > 2048:
        raise DiffbotError(f"{label} is too long.")
    if has_unsafe_characters(value):
        raise DiffbotError(f"{label} must not contain spaces or control characters.")
    try:
        parsed = urlparse(value)
        username, password, hostname = parsed.username, parsed.password, parsed.hostname
    except ValueError:
        raise DiffbotError(f"{label} is not a valid URL.") from None
    if parsed.scheme != "https":
        raise DiffbotError(f"{label} must start with https://.")
    if username or password:
        raise DiffbotError(f"{label} must not include a username or password.")
    if parsed.query or parsed.fragment or parsed.params:
        raise DiffbotError(f"{label} must not include a query string or fragment.")
    try:
        port = parsed.port
    except ValueError:
        raise DiffbotError(f"{label} has an invalid port.") from None
    if port not in (None, 443):
        raise DiffbotError(f"{label} must use the default https port.")
    host = (hostname or "").rstrip(".").lower()
    check_public_host(host)
    if not _is_diffbot_host(host):
        raise DiffbotError(f"{label} must be a diffbot.com host.")
    return value.rstrip("/")


def _is_diffbot_host(host: str) -> bool:
    if not re.fullmatch(r"[a-z0-9.\-]+", host):
        return False
    return host == ALLOWED_BASE_DOMAIN or host.endswith("." + ALLOWED_BASE_DOMAIN)


def validate_api_url(value: str) -> str:
    """Check a crawl ``apiUrl``: an https Diffbot ``/v3/`` API, with no token in its query."""
    value = validate_public_http_url(value)
    parsed = urlparse(value)
    if parsed.scheme != "https":
        raise DiffbotError("api_url must start with https://.")
    try:
        port = parsed.port
    except ValueError:
        raise DiffbotError("api_url has an invalid port.") from None
    if port not in (None, 443):
        raise DiffbotError("api_url must use the default https port.")
    if "\\" in value or not _is_diffbot_host((parsed.hostname or "").rstrip(".").lower()):
        raise DiffbotError("api_url must be a diffbot.com host.")
    if not parsed.path.startswith("/v3/"):
        raise DiffbotError("api_url must be a Diffbot /v3/ API.")
    if parsed.fragment:
        raise DiffbotError("api_url must not include a fragment.")
    if any(key.strip().lower() == "token" for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise DiffbotError("api_url must not include a token parameter.")
    return value


def attempts_for(timeout: float) -> int:
    """Attempts (at least one) whose combined timeouts stay under ``RETRY_BUDGET``."""
    return max(1, min(MAX_ATTEMPTS, math.ceil(RETRY_BUDGET / timeout) - 1))


def make_client(
    credentials: Mapping[str, Any] | None,
    *,
    transport: httpx.BaseTransport | None = None,
    retry: bool = True,
    attempt_timeout: float | None = None,
) -> Diffbot:
    """Validate the credential form and return an SDK client behind the host guard.

    ``retry=False`` is for calls that change state. ``attempt_timeout`` is a longer
    per-call timeout the SDK will apply, so that retries are limited accordingly.
    """
    credentials = credentials or {}
    raw = credentials.get("diffbot_token", "")
    token = normalize_token(raw if isinstance(raw, str) else "")
    timeout = parse_timeout(credentials.get("request_timeout"))
    bases: dict[str, str] = {}
    for field in BASE_FIELDS:
        value = credentials.get(field)
        if isinstance(value, str) and value.strip():
            bases[field] = validate_base_url(value, field)
    policy: RetryPolicy | bool = False
    if retry:
        policy = RetryPolicy(max_attempts=attempts_for(max(timeout, attempt_timeout or 0)))
    return Diffbot(token, timeout=timeout, retry=policy, transport=GuardedTransport(transport), **bases)


def api_error_message(exc: BaseException, token: str) -> str:
    """Safe, user-facing text for an SDK/HTTP failure. Never includes the token."""
    if isinstance(exc, DiffbotError):
        return redact(str(exc), token)
    if isinstance(exc, AuthError):
        return INVALID_TOKEN
    if isinstance(exc, RateLimitError):
        wait = f" Retry after {redact(str(exc.retry_after), token)} seconds." if exc.retry_after else " Retry later."
        return f"Diffbot rate limit exceeded.{wait}"
    if isinstance(exc, ExtractionError):
        if exc.error_code in (401, 403):
            return INVALID_TOKEN
        return f"Diffbot could not extract the page ({exc.error_code}): {redact(exc.error, token)[:300]}"
    if isinstance(exc, JobError):
        # JobError carries plain text, so APIError.message is empty; show the body.
        return f"Diffbot crawl job error: {redact(exc.body or 'job failed', token)[:300]}"
    if isinstance(exc, NotFoundError):
        return "Diffbot did not find that resource."
    if isinstance(exc, APIError):
        detail = redact(exc.message or "request failed", token)[:300]
        return f"Diffbot API error {exc.status_code}: {detail}"
    if isinstance(exc, httpx.TimeoutException):
        return "The Diffbot request timed out."
    if isinstance(exc, (httpx.HTTPError, SdkError)):
        return "The Diffbot request failed before a response was received."
    return "The Diffbot request failed."


@contextmanager
def mapped_errors(client: Diffbot) -> Iterator[None]:
    """Translate SDK/httpx errors to plugin-safe ``DiffbotError`` messages."""
    try:
        yield
    except DiffbotError:
        raise
    except ValidationError as exc:
        raise DiffbotError(redact(str(exc), client.token)) from None
    except json.JSONDecodeError:
        raise DiffbotError("Diffbot returned a non-JSON response.") from None
    except httpx.InvalidURL:
        raise DiffbotError("The request is too long or has an invalid URL.") from None
    except (SdkError, httpx.HTTPError) as exc:
        raise DiffbotError(api_error_message(exc, client.token)) from None
    except (AttributeError, IndexError, KeyError, TypeError):
        # The SDK assumes a response shape; anything else surfaces as one of these.
        raise DiffbotError("Diffbot returned an unexpected response.") from None


# ---------------------------------------------------------------- credential check


def verify_token(client: Diffbot) -> bool:
    """True if the token is accepted. Never returns the account payload (it holds the token).

    Only an auth failure means False; other errors propagate.
    """
    return client.verify_token()


# ---------------------------------------------------------------- extract

def extract(client: Diffbot, url: str, api: str, fmt: str, options: Mapping[str, Any]) -> ExtractResponse:
    """Extract ``url``. ``options`` use the SDK's keyword names (unset keys omitted)."""
    options = {key: value for key, value in options.items() if value is not None}
    return cast(ExtractResponse, client.extract(url, api, fmt, **options))


# ---------------------------------------------------------------- crawl


def crawl_start(client: Diffbot, seeds: str, **kwargs: Any) -> str:
    """Create a crawl job (never watches) and return its name."""
    for event in client.crawl(seeds, watch=False, **kwargs):
        name = (event.details or {}).get("job_name")
        if name:
            return str(name)
    raise DiffbotError("Diffbot did not report a crawl job name.")


def crawl_get_job(client: Diffbot, job_name: str) -> CrawlJob:
    job = client.crawl_get_job(job_name)
    if not job:
        raise DiffbotError("Diffbot did not find that crawl job.")
    return cast(CrawlJob, job)


def _crawler_request(client: Diffbot, what: str, *, retryable: bool = True, **params: Any) -> dict[str, Any]:
    """Call the crawler and reject its HTTP 200 + ``errorCode`` bodies, which the
    SDK's list and delete calls treat as success."""
    response = client.request(
        "GET", client.crawler_url, params={"token": client.token, **params}, retryable=retryable
    )
    data = as_dict(response.json(), what)
    code = data.get("errorCode")
    if code:
        if code in (401, 403):
            raise DiffbotError(INVALID_TOKEN)
        detail = redact(str(data.get("error") or "unknown error"), client.token)[:300]
        raise DiffbotError(f"Diffbot {what} failed ({redact(str(code), client.token)[:20]}): {detail}")
    return data


def crawl_list(client: Diffbot) -> list[dict[str, Any]]:
    jobs = _crawler_request(client, "crawl list").get("jobs", [])
    if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
        raise DiffbotError("Diffbot crawl list returned an unexpected response.")
    return jobs


def crawl_delete(client: Diffbot, job_name: str) -> None:
    # A GET that changes state: never retried.
    _crawler_request(client, "crawl delete", retryable=False, name=job_name, delete=1)


def crawl_download(
    client: Diffbot, job_name: str, *, format: str = "json", type: str | None = None, num: int | None = None
) -> Any:
    """Fetch crawl output as parsed rows/objects. CSV (and the ``urls`` report, which is
    always CSV) is parsed to rows; for JSON the SDK raises ``JobError`` on an error body."""
    data = client.crawl_download(job_name, format=format, type=type, num=num)  # type: ignore[call-overload]
    if not isinstance(data, str):
        return data
    if data.lstrip().startswith("{"):
        # e.g. an unknown job is HTTP 200 + errorCode even when CSV was asked for
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("errorCode"):
            raise JobError(job_name, f"Crawl data download failed: {parsed.get('error') or 'unexpected response'}")
    return list(csv.DictReader(io.StringIO(data))) if data.strip() else []


def as_dict(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DiffbotError(f"Diffbot {what} returned an unexpected response.")
    return value


__all__ = [
    "GuardedTransport",
    "make_client",
    "mapped_errors",
    "verify_token",
    "extract",
    "crawl_start",
    "crawl_list",
    "crawl_delete",
    "crawl_get_job",
    "crawl_download",
]
