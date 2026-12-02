"""Structured JSON logging with recursive secret scrubbing and correlation context."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from types import TracebackType
from typing import Any
from uuid import UUID

REDACTED = "[REDACTED]"
# An order or fill ID in a log line or report: enough to tell two lines apart and match them
# to each other, not the identifier itself.
REFERENCE_LENGTH = 8
SECRET_FIELD_NAMES = frozenset(
    {
        "api_key",
        "apikey",
        "api_secret",
        "apisecret",
        "private_key",
        "privatekey",
        "secret",
        "password",
        "token",
        "access_token",
        "refresh_token",
        "jwt",
        "signature",
        "authorization",
        "authorization_header",
        "auth_header",
        "account_id",
        "portfolio_id",
        "client_order_id",
        "email",
        "ip_address",
    }
)
_SECRET_TEXT = re.compile(
    r"(?i)(bearer\s+|(?:api[_-]?key|secret|token|password|signature)\s*[=:]\s*)[^\s,;]+"
)
_URL = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://\S+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Keys, tokens, account and order identifiers: long unbroken runs mixing letters and
# digits. Hyphenated plain words stay readable.
_OPAQUE = re.compile(r"(?=[\w+/=-]*\d)(?=[\w+/=-]*[A-Za-z])[\w+/=-]{32,}", re.ASCII)
_correlation_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)


def set_correlation_id(value: UUID | str) -> contextvars.Token[str | None]:
    return _correlation_id.set(str(value))


def reset_correlation_id(token: contextvars.Token[str | None]) -> None:
    _correlation_id.reset(token)


def short_reference(identifier: object) -> str:
    """The first ``REFERENCE_LENGTH`` characters of an order ID."""

    return str(identifier)[:REFERENCE_LENGTH]


def fill_reference(identifier: object) -> str:
    """The last ``REFERENCE_LENGTH`` characters of a fill ID, or all of it when shorter.

    Fill IDs differ at the end, not the start: a venue's trade IDs count up from a long shared
    prefix (Gemini's ``tid``), and a simulated fill ends in its number.
    """

    return str(identifier)[-REFERENCE_LENGTH:]


def scrub_secrets(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            key: REDACTED if _normalise_key(key) in SECRET_FIELD_NAMES else scrub_secrets(item)
            for key, item in value.items()
        }
    if isinstance(value, tuple):
        # LogRecord.args must stay a tuple for %-style formatting of several values.
        return tuple(scrub_secrets(item) for item in value)
    if isinstance(value, (list, set)):
        return [scrub_secrets(item) for item in value]
    if isinstance(value, str):
        return _SECRET_TEXT.sub(lambda match: f"{match.group(1)}{REDACTED}", value)
    return value


def redact_free_text(text: str, *, secrets: Iterable[str] = ()) -> str:
    """Make operator-entered text safe to store and show.

    Collapses whitespace, then removes the given secrets, secret-bearing fields,
    URLs, email addresses, and long opaque strings such as keys and identifiers.
    """

    value = " ".join(text.split())
    for secret in secrets:
        if secret:
            value = value.replace(secret, REDACTED)
    value = scrub_secrets(value)
    for pattern in (_URL, _EMAIL, _OPAQUE):
        value = pattern.sub(REDACTED, value)
    return value


def _normalise_key(key: object) -> str:
    return str(key).replace("-", "_").lower()


class SecretScrubber(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = scrub_secrets(record.msg)
        if record.args:
            record.args = scrub_secrets(record.args)
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_secrets(record.getMessage()),
        }
        correlation_id = _correlation_id.get()
        if correlation_id:
            payload["correlation_id"] = correlation_id
        extra = getattr(record, "event", None)
        if extra is not None:
            payload["event"] = scrub_secrets(extra)
        exception = describe_logged_exception(record.exc_info)
        if exception is not None:
            payload["exception"] = exception
        return json.dumps(payload, default=str, sort_keys=True)


_MAX_EXCEPTION_CHAIN = 5
_PROJECT_ROOT = Path(__file__).resolve().parents[1]


def describe_logged_exception(exc_info: Any) -> dict[str, Any] | None:
    """What failed and where, without the exception's message, traceback text or values.

    Messages can echo stored data such as order identifiers, so only class names and the
    code location are kept: the exception's type, the types of the exceptions that led to
    it, and the innermost frame of this project's code that it passed through.
    """

    if not isinstance(exc_info, tuple) or len(exc_info) != 3:
        return None
    error = exc_info[1]
    if not isinstance(error, BaseException):
        return None
    chain: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(chain) < _MAX_EXCEPTION_CHAIN:
        seen.add(id(current))
        chain.append(_exception_name(current))
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    described: dict[str, Any] = {"type": chain[0]}
    if len(chain) > 1:
        described["causes"] = chain[1:]
    location = _raised_at(error.__traceback__)
    if location is not None:
        described["at"] = location
    return described


def _exception_name(error: BaseException) -> str:
    kind = type(error)
    if kind.__module__ == "builtins":
        return kind.__qualname__
    return f"{kind.__module__}.{kind.__qualname__}"


def _raised_at(trace: TracebackType | None) -> str | None:
    """``path:line function`` of the innermost project frame, else of the innermost frame."""

    innermost: str | None = None
    project: str | None = None
    while trace is not None:
        code = trace.tb_frame.f_code
        path = Path(code.co_filename)
        try:
            relative = path.resolve().relative_to(_PROJECT_ROOT)
        except (OSError, ValueError):
            relative = None
        if relative is not None and not {"site-packages", "dist-packages"} & set(relative.parts):
            project = f"{relative.as_posix()}:{trace.tb_lineno} {code.co_name}"
        innermost = f"{path.name}:{trace.tb_lineno} {code.co_name}"
        trace = trace.tb_next
    return project or innermost


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(SecretScrubber())
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())
