"""Per-request log context and the filter that attaches it to records."""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from opentelemetry import trace

__all__ = [
    "ContextFilter",
    "bind_log_context",
    "current_log_context",
    "log_context",
    "mark_logged",
    "skip_logged_exceptions",
    "trace_fields",
]

_log_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "fastapi_toolsets_log_context", default=None
)
# The fields the request was opened with, before the app binds its own.
_request_context: ContextVar[dict[str, Any] | None] = ContextVar(
    "fastapi_toolsets_request_context", default=None
)


class _ScopeFields(dict[str, Any]):
    """The fields of a ``log_context`` block, which binds may update in place."""


# Set on an exception already logged with its request context.
_LOGGED = "_fastapi_toolsets_logged"


def current_log_context() -> dict[str, Any]:
    """Return a copy of the fields bound to the current context."""
    return dict(_log_context.get() or {})


def bind_log_context(**values: Any) -> None:
    """Add fields to every record logged in the current scope.

    Inside a request handled by
    [`RequestLoggingMiddleware`][fastapi_toolsets.logger.RequestLoggingMiddleware],
    the fields stay bound until the request ends.

    Concurrent tasks of a request share these fields: run each in
    [`log_context`][fastapi_toolsets.logger.log_context] to keep its own.

    Args:
        **values: Fields to bind. A ``None`` value is not emitted.
    """
    current = _log_context.get()
    if isinstance(current, _ScopeFields):
        # Updated in place so a bind from a sync dependency, which FastAPI
        # runs on a copied context in the threadpool, or from an app that a
        # middleware runs in its own task, reaches the request.
        current.update(values)
    else:
        # Outside a scope the dict may be shared with other contexts, such as
        # every request when bound at import time: copy it instead.
        _log_context.set({**(current or {}), **values})


@contextmanager
def log_context(**values: Any) -> Generator[None, None, None]:
    """Bind fields for the duration of the block, then restore the previous set.

    Args:
        **values: Fields to bind. A ``None`` value is not emitted.
    """
    token = _log_context.set(_ScopeFields({**(_log_context.get() or {}), **values}))
    try:
        yield
    finally:
        _log_context.reset(token)


@contextmanager
def request_log_context(**values: Any) -> Generator[None, None, None]:
    """Bind fields like ``log_context`` and mark them as the request's own.

    Args:
        **values: Fields to bind.
    """
    with log_context(**values):
        token = _request_context.set(current_log_context())
        try:
            yield
        finally:
            _request_context.reset(token)


def trace_fields() -> dict[str, str]:
    """Return ``trace_id`` and ``span_id`` of the active OpenTelemetry span, if any."""
    span_context = trace.get_current_span().get_span_context()
    if not span_context.is_valid:
        return {}
    return {
        "trace_id": trace.format_trace_id(span_context.trace_id),
        "span_id": trace.format_span_id(span_context.span_id),
    }


def mark_logged(exc: BaseException) -> None:
    """Mark *exc* as logged, so later records of it are dropped."""
    setattr(exc, _LOGGED, True)


def skip_logged_exceptions(record: logging.LogRecord) -> bool:
    """Drop a record whose exception was already logged with its context."""
    exc = record.exc_info[1] if record.exc_info else None
    return not getattr(exc, _LOGGED, False)


class ContextFilter(logging.Filter):
    """Attach the fields bound with the context helpers to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        for key, value in (_log_context.get() or {}).items():
            # Fields passed through ``extra`` win over the bound context.
            if value is not None and key not in record.__dict__:
                setattr(record, key, value)
        return True
