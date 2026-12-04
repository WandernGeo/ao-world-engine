"""Shared network and input helpers for Arweave and AO calls.

Read-only requests (GET, GraphQL, AO dry-run) are retried. Calls that can
spend tokens or store a chat are not retried after a response arrives,
because a timeout can still mean the server accepted the request.
"""

from __future__ import annotations

import logging
import os
import re
import time

import requests

log = logging.getLogger("ao.world.net")

_session = requests.Session()

_TX_ID = re.compile(r"^[A-Za-z0-9_-]{43,64}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9_.:@+\-]{1,128}$")
_TAG_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.:-]{0,63}$")
_INTEGER = re.compile(r"[+-]?\d+")


class BadInput(ValueError):
    """Caller input that should be rejected before any network call."""


class ConfigError(RuntimeError):
    """Missing or unusable local configuration."""


def request_with_retries(
    method,
    url,
    *,
    timeout=10,
    retries=2,
    backoff=0.4,
    idempotent=True,
    retry_on_timeout=True,
    session=None,
    sleep=None,
    **kwargs,
):
    """Perform an HTTP request with a required timeout.

    ``idempotent=False`` retries connection failures only. HTTP 5xx is
    returned to the caller so a chat or an upload is not sent twice.
    """
    if timeout is None or timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")

    pause = sleep or time.sleep
    sess = session or _session
    retry_statuses = {429, 500, 502, 503, 504} if idempotent else {429}
    attempts = max(1, retries + 1)
    last_error = None

    for attempt in range(attempts):
        try:
            response = sess.request(method, url, timeout=timeout, **kwargs)
        except requests.Timeout as exc:
            last_error = exc
            if not retry_on_timeout or attempt >= attempts - 1:
                log.warning("%s %s timed out", method, url)
                raise
            delay = backoff * (2 ** attempt)
            log.warning("%s %s timed out; retrying in %.1fs", method, url, delay)
            pause(delay)
            continue
        except requests.ConnectionError as exc:
            last_error = exc
            if attempt >= attempts - 1:
                log.warning("%s %s connection failed: %s", method, url, exc)
                raise
            delay = backoff * (2 ** attempt)
            log.warning("%s %s connection failed; retrying in %.1fs", method, url, delay)
            pause(delay)
            continue

        if response.status_code in retry_statuses and attempt < attempts - 1:
            delay = backoff * (2 ** attempt)
            retry_after = str(response.headers.get("Retry-After", ""))
            if retry_after.isdigit():
                delay = min(float(retry_after), 8.0)
            log.warning(
                "%s %s returned HTTP %s; retrying in %.1fs",
                method,
                url,
                response.status_code,
                delay,
            )
            pause(delay)
            continue
        return response

    if last_error:
        raise last_error
    raise RuntimeError(f"{method} {url} failed without a response")


def retry_call(fn, *, retries=2, backoff=0.5, sleep=None, label="operation"):
    """Call ``fn`` again after an exception. Used for resending one signed tx."""
    pause = sleep or time.sleep
    attempts = max(1, retries + 1)
    last_error = None
    for attempt in range(attempts):
        try:
            return fn()
        except Exception as exc:
            last_error = exc
            if attempt >= attempts - 1:
                log.warning("%s failed: %s", label, exc)
                raise
            delay = backoff * (2 ** attempt)
            log.warning("%s failed (%s); retrying in %.1fs", label, exc, delay)
            pause(delay)
    raise last_error


def validate_arweave_tx_id(tx_id: str) -> str:
    if not isinstance(tx_id, str) or not _TX_ID.fullmatch(tx_id):
        raise BadInput("tx_id must be a 43-64 character Arweave transaction id")
    return tx_id


def validate_tag_value(value: str, field: str = "value") -> str:
    if not isinstance(value, str) or not _TAG_VALUE.fullmatch(value):
        raise BadInput(f"{field} contains unsupported characters")
    return value


def sanitize_storage_id(value, *, field: str = "id", default=None) -> str:
    """Ids that are written into filenames or outbound paths."""
    if value is None or value == "":
        if default is None:
            raise BadInput(f"{field} is required")
        value = default
    if (
        not isinstance(value, str)
        or ".." in value
        or "/" in value
        or "\\" in value
        or not _SAFE_ID.fullmatch(value)
    ):
        raise BadInput(
            f"{field} must be 1-128 characters from letters, numbers, and _ . : @ + -"
        )
    return value


def parse_bounded_int(
    value,
    *,
    default=None,
    minimum=0,
    maximum=10_000_000,
    field="value",
) -> int:
    if value is None or value == "":
        if default is None:
            raise BadInput(f"{field} is required")
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise BadInput(f"{field} must be an integer")
    if isinstance(value, float):
        if not value.is_integer():
            raise BadInput(f"{field} must be an integer")
        value = int(value)
    if isinstance(value, str):
        text = value.strip()
        if len(text) > 18 or not _INTEGER.fullmatch(text):
            raise BadInput(f"{field} must be an integer")
        value = int(text)
    if value < minimum or value > maximum:
        raise BadInput(f"{field} must be between {minimum} and {maximum}")
    return int(value)


def clamp_int(value, *, default, lo, hi, field) -> int:
    """Parse an integer, then clamp it. Non-integers are rejected."""
    parsed = parse_bounded_int(
        value,
        default=default,
        minimum=-(10**12),
        maximum=10**12,
        field=field,
    )
    if parsed < lo:
        return lo
    if parsed > hi:
        return hi
    return parsed


def require_json_object(data):
    if not isinstance(data, dict):
        raise BadInput("JSON object body is required")
    return data


def bounded_text(value, *, field, default="", max_length=500) -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        raise BadInput(f"{field} must be a string")
    if len(value) > max_length:
        raise BadInput(f"{field} must be at most {max_length} characters")
    return value


def resolve_wallet_path(default=None) -> str:
    configured = os.environ.get("WALLET_PATH", "").strip()
    path = configured or (default or "")
    if not path or path.startswith("$"):
        raise ConfigError(
            "WALLET_PATH is required. Set it to your Arweave JWK file. "
            "See .env.example. Do not commit the wallet."
        )
    if not os.path.isfile(path):
        raise ConfigError(
            f"Arweave wallet not found at {path}. "
            "Set WALLET_PATH to your JWK file. See .env.example."
        )
    return path


def require_env_url(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value or value.startswith("$") or "://" not in value:
        raise ConfigError(
            f"{name} is required and must be an http(s) URL. See .env.example."
        )
    return value.rstrip("/")
