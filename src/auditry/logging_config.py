"""
Structured logging configuration using structlog.

This module provides JSON-formatted logging with production-safe defaults:

- Every line carries a consistent root schema: ``timestamp``, ``level``,
  ``service``, ``version``, ``environment``, ``correlation_id``,
  ``message`` (plus event-specific fields).
- Single-line JSON, safe for line-oriented aggregators (CloudWatch et al).
- auditry's own records (the middleware's request/response lines and any
  logger from :func:`get_logger`) do NOT serialize stack traces or exception
  messages onto the standard stream — they frequently interpolate
  user-supplied content. Those errors carry ``error_type`` (the exception
  class name) + the correlation ID. Full tracebacks can be routed to a gated
  destination via :func:`set_trace_handler` (e.g. an encrypted,
  access-controlled log group), or enabled inline for local development
  with ``AUDITRY_FULL_TRACEBACKS=true``.
- Foreign stdlib records (``logging.getLogger(...)`` in application or vendor
  code) share the root schema, add ``logger`` (the stdlib logger's name),
  and keep their tracebacks: auditry's error
  discipline is scoped to auditry's records, not to every ``except`` block
  in the process.
- Every line, auditry's and foreign, is redacted just before it is rendered:
  fields whose name matches a redaction pattern, and credentials written into
  the message, other string fields, and exception text.
- auditry's own records read as their event name to anything but auditry's
  formatter (Sentry's logging integration, ``caplog``), so the fields stay out
  of the text those write. :mod:`auditry.sentry` sends error lines to Sentry
  with their fields.
- The correlation ID is attached to every log line automatically (from the
  ASGI middleware context or a worker binding — see ``auditry.propagation``).
  Inside an active OpenTelemetry span, so are ``trace_id`` and ``span_id``.
- Instrumentation never fails the unit of work it measures. In production a
  bad metric dimension or a broken trace handler degrades to "drop and
  warn". In a *known* non-production environment the same failures raise
  (**strict mode**, see :func:`is_strict`), so they are caught in tests,
  local runs, dev, and sandbox — long before production.
"""

import logging
import os
import sys
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from types import TracebackType
from typing import Any

import structlog
from asgi_correlation_id import correlation_id

from .correlation import CORRELATION_ID_FIELD
from .redaction import REDACTED_VALUE, SensitiveDataRedactor
from .tracing import TRACE_LOG_FIELDS, current_trace_fields, drop_or_raise

# ---------------------------------------------------------------------------
# Service context — service/version/environment stamped on every log line, so
# lines stay self-describing when several services share a log destination.
# ---------------------------------------------------------------------------

_service_context: dict[str, str] = {}

_config_service: str | None = None

# Resolved once by configure_logging(), not per record.
_full_tracebacks: bool = False
_FULL_TRACEBACKS_ENV = "AUDITRY_FULL_TRACEBACKS"

# uvicorn gives these loggers plain-text handlers of their own and stops them propagating, so
# their lines would skip the JSON formatter on root. The access logger is not among them: the
# FastAPI middleware owns request lines (see suppress_server_access_log).
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error")
_SERVER_ACCESS_LOGGER = "uvicorn.access"

# ---------------------------------------------------------------------------
# Strict mode — the loud version of instrumentation, for non-production only.
# ---------------------------------------------------------------------------
# Production rule: instrumentation never fails the unit of work it measures.
# A bad metric dimension, a broken trace handler — in production these
# degrade to "drop and warn". In non-production the same failures raise, so
# they are caught in tests, local runs, dev, and sandbox, long before
# production. configure_logging() resolves the policy once, from (highest
# wins): an explicit strict= argument, the AUDITRY_STRICT env var, or the
# environment name.
#
# Only a KNOWN non-production name turns strict on. Anything unrecognized —
# including no environment at all — is treated as production. Deriving the
# other way round ("strict unless it says prod") would turn strict on in a
# dedicated customer account whose stage name carries no hint.
NON_PRODUCTION_ENVIRONMENTS = frozenset(
    {
        "local",
        "dev",
        "development",
        "sandbox",
        "plat-sandbox",
        "test",
        "testing",
        "ci",
        "qa",
        "staging",
        "stage",
    }
)
NON_PRODUCTION_PREFIXES = ("local-", "dev-")
_STRICT_ENV = "AUDITRY_STRICT"
_strict: bool = False


def is_non_production_environment(environment: str | None) -> bool:
    """True only for a *known* non-production environment name; unknown or
    unset is treated as production."""
    if not environment:
        return False
    name = environment.strip().lower()
    return name in NON_PRODUCTION_ENVIRONMENTS or name.startswith(NON_PRODUCTION_PREFIXES)


def is_strict() -> bool:
    """Whether instrumentation failures raise (strict, non-production) or
    degrade to drop-and-warn (production). Resolved by :func:`configure_logging`;
    False until it runs."""
    return _strict


def _set_strict(value: bool) -> None:
    """Set the policy directly (tests)."""
    global _strict
    _strict = value


def _resolve_strict(explicit: bool | None, environment: str | None) -> bool:
    if explicit is not None:
        return explicit
    flag = os.environ.get(_STRICT_ENV, "").strip().lower()
    if flag:
        return flag in ("1", "true", "yes")
    return is_non_production_environment(environment)


ExcInfo = tuple[type[BaseException], BaseException, TracebackType | None]
TraceHandler = Callable[[str, ExcInfo, dict[str, Any]], None]

_trace_handler: TraceHandler | None = None


def set_trace_handler(handler: TraceHandler | None) -> None:
    """Receive ``(error_type, exc_info, event_dict)`` for every exception auditry
    keeps off the standard stream. The handler must route to a gated
    destination and never write back to stdout. ``None`` removes it.

    ``event_dict`` is redacted as the line is; ``exc_info`` is the live
    exception, and the text rendered from it is not.
    """
    global _trace_handler
    _trace_handler = handler


def get_trace_handler() -> TraceHandler | None:
    """Return the currently registered trace handler, if any."""
    return _trace_handler


# Receives ``(logger_name, fields, exc_info)`` for every line auditry logs at error or
# above: the fields redacted as the line is, and the live exception or None. Set by
# auditry.sentry.send_error_lines_to_sentry().
ErrorLineSender = Callable[[str, dict[str, Any], ExcInfo | None], None]

_error_line_sender: ErrorLineSender | None = None


def _set_error_line_sender(sender: ErrorLineSender | None) -> None:
    global _error_line_sender
    _error_line_sender = sender


def _set_config_service(service_name: str | None) -> None:
    global _config_service
    _config_service = service_name


# ---------------------------------------------------------------------------
# Line redaction: the default patterns plus those from configure_logging() and
# from ObservabilityConfig (via create_middleware()). The two are kept apart so
# they can be set in either order, as with the service name.
# ---------------------------------------------------------------------------

_logging_redaction_patterns: tuple[str, ...] = ()
_config_redaction_patterns: tuple[str, ...] = ()
_logging_redaction_allowlist: tuple[str, ...] = ()
_config_redaction_allowlist: tuple[str, ...] = ()
_line_redactor = SensitiveDataRedactor()

# The root schema and the fields auditry writes itself. Their values are
# scanned like any other, but no pattern replaces them whole, so an additional
# pattern such as "message" cannot blank every line.
_SCHEMA_FIELDS = frozenset(
    {
        "timestamp",
        "level",
        "service",
        "version",
        "environment",
        "message",
        "logger",
        "error_type",
        "exception",
        CORRELATION_ID_FIELD,
        *TRACE_LOG_FIELDS,
    }
)

# The CloudWatch EMF envelope of a metric record, which MetricsLogger builds
# from validated names. It is written as is: an additional pattern such as
# "name" would otherwise replace its "Name" and "Namespace" keys.
_EMF_ENVELOPE = "_aws"


def _set_logging_redaction(patterns: Iterable[str] | None, allowlist: Iterable[str] | None) -> None:
    global _logging_redaction_patterns, _logging_redaction_allowlist
    _logging_redaction_patterns = tuple(patterns or ())
    _logging_redaction_allowlist = tuple(allowlist or ())
    _rebuild_line_redactor()


def _set_config_redaction(patterns: Iterable[str] | None, allowlist: Iterable[str] | None) -> None:
    global _config_redaction_patterns, _config_redaction_allowlist
    _config_redaction_patterns = tuple(patterns or ())
    _config_redaction_allowlist = tuple(allowlist or ())
    _rebuild_line_redactor()


def _rebuild_line_redactor() -> None:
    global _line_redactor
    _line_redactor = SensitiveDataRedactor(
        [*_logging_redaction_patterns, *_config_redaction_patterns],
        [*_logging_redaction_allowlist, *_config_redaction_allowlist],
    )


def _emf_metric_names(envelope: Any) -> frozenset[str]:
    """The metric names an EMF envelope declares. Each is a key of the record
    whose value CloudWatch reads as a number, so a pattern never replaces it:
    a metric such as ``TokensUsed`` keeps its value."""
    if not isinstance(envelope, Mapping):
        return frozenset()
    directives = envelope.get("CloudWatchMetrics")
    if not isinstance(directives, list):
        return frozenset()
    return frozenset(
        metric["Name"]
        for directive in directives
        if isinstance(directive, Mapping) and isinstance(directive.get("Metrics"), list)
        for metric in directive["Metrics"]
        if isinstance(metric, Mapping) and isinstance(metric.get("Name"), str)
    )


def _redact_event(event_dict: Mapping[str, Any]) -> dict[str, Any]:
    """A redacted copy of a line's fields: a field whose name matches a
    pattern, and is not on the allow-list, becomes ``[REDACTED]``, at any
    depth, and every string passes through ``SensitiveDataRedactor.redact_text``."""
    redactor = _line_redactor
    metric_names = _emf_metric_names(event_dict.get(_EMF_ENVELOPE))
    redacted: dict[str, Any] = {}
    for name, value in event_dict.items():
        if name == _EMF_ENVELOPE:
            redacted[name] = value
        elif (
            name in _SCHEMA_FIELDS or name in metric_names or not redactor.should_redact(str(name))
        ):
            redacted[name] = redactor.redact_all(value)
        else:
            redacted[name] = REDACTED_VALUE
    return redacted


# ---------------------------------------------------------------------------
# structlog processors
# ---------------------------------------------------------------------------


def _redact_line(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Redaction of every line, auditry's and foreign, after the exception
    processors so it sees the exception text too."""
    return _redact_event(event_dict)


def _add_service_context(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Stamp service/version/environment onto every line.

    ``service`` is ObservabilityConfig.service_name when create_middleware()
    has run, else configure_logging(service=) / SERVICE_NAME — so one process
    never emits two different values. _config_service lives outside
    _service_context so configure_logging() (which clears the context) and
    create_middleware() can run in either order.
    """
    service = _config_service or _service_context.get("service")
    if service:
        event_dict.setdefault("service", service)
    for key in ("version", "environment"):
        value = _service_context.get(key)
        if value:
            event_dict.setdefault(key, value)
    return event_dict


def _add_correlation_id(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Every log line carries the correlation ID when one is bound.

    ``correlation_id`` is an *optional* field of the root schema: it is
    present whenever a context is bound (ASGI middleware, or
    ``auditry.propagation`` in workers) and absent otherwise — e.g. a log
    line emitted at import time or from a startup hook. Consumers must not
    assume the field exists on every line. A per-line random fallback would
    be worse than absence: each line would carry a *different* ID, which
    falsely implies correlation where there is none.
    """
    if CORRELATION_ID_FIELD not in event_dict:
        cid = correlation_id.get()
        if cid:
            event_dict[CORRELATION_ID_FIELD] = cid
    return event_dict


def _add_trace_context(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """``trace_id`` / ``span_id`` on every line written inside a valid span
    context. Optional fields, like ``correlation_id``: absent outside a span
    and when OpenTelemetry is not installed. Explicit fields win."""
    try:
        fields = current_trace_fields()
    except Exception as exc:
        drop_or_raise("trace_log_fields", exc)
        return event_dict
    for key, value in fields.items():
        event_dict.setdefault(key, value)
    return event_dict


def _live_exc_info(exc_info: Any) -> ExcInfo | None:
    """The exception a line's ``exc_info`` names: ``True`` is the one being handled, and
    an ``(type, value, traceback)`` tuple is taken as is. Anything else names none."""
    if exc_info is True:
        exc_info = sys.exc_info()
    if isinstance(exc_info, tuple) and exc_info[0] is not None:
        return exc_info
    return None


def _send_error_line(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """Hand a line at error or above to the error line sender, if one is set."""
    sender = _error_line_sender
    level = logging.getLevelNamesMapping().get(str(event_dict.get("level", "")).upper(), 0)
    if sender is None or level < logging.ERROR:
        return event_dict
    fields = {name: value for name, value in event_dict.items() if name != "exc_info"}
    sender(logger.name, _redact_event(fields), _live_exc_info(event_dict.get("exc_info")))
    return event_dict


def _error_type_only(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """
    Replacement for structlog's format_exc_info, for auditry's own records.

    Extracts the exception class name as ``error_type`` and drops the
    traceback from the standard stream (tracebacks and exception messages
    can carry sensitive user content). The live exc_info is handed to the
    registered trace handler (see :func:`set_trace_handler`) or, for local
    development only, the traceback is inlined when
    ``AUDITRY_FULL_TRACEBACKS=true``.
    """
    exc_info = _live_exc_info(event_dict.pop("exc_info", None))
    if exc_info is None:
        return event_dict

    error_type = exc_info[0].__name__
    event_dict.setdefault("error_type", error_type)

    handler = _trace_handler
    if handler is not None:
        try:
            handler(error_type, exc_info, _redact_event(event_dict))
        except Exception:
            if _strict:
                # Non-production: a broken trace handler is a bug to fix now.
                raise
            # Production: a failing trace handler must never break
            # application logging.
            event_dict["trace_handler_error"] = True
    if _full_tracebacks:
        import traceback as _tb

        # Dev-only escape hatch. The traceback is passed through unmodified —
        # the JSON renderer escapes its newlines, so the stream line stays
        # single-line while the decoded value stays a real, tool-parseable
        # traceback.
        event_dict["exception"] = "".join(_tb.format_exception(*exc_info))
    return event_dict


def _rename_event_to_message(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """The schema field is ``message``, not structlog's ``event``."""
    if "event" in event_dict and "message" not in event_dict:
        event_dict["message"] = event_dict.pop("event")
    return event_dict


class _LineEventDict(dict[str, Any]):
    """A line's event dict as the stdlib record carries it, in ``msg``. Its ``str()``
    is the line's event name, which is what every reader of the record other than
    auditry's formatter gets: Sentry's logging integration (events, breadcrumbs),
    pytest's caplog, any other handler. The fields, unredacted at this point, stay
    out of that text."""

    def __str__(self) -> str:
        return str(self.get("message", ""))


def _wrap_for_formatter(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> tuple[tuple[MutableMapping[str, Any]], dict[str, dict[str, Any]]]:
    """structlog's ``wrap_for_formatter``, with the event dict as a ``_LineEventDict``."""
    return structlog.stdlib.ProcessorFormatter.wrap_for_formatter(
        logger, method_name, _LineEventDict(event_dict)
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def configure_logging(
    level: str = "INFO",
    service: str | None = None,
    version: str | None = None,
    environment: str | None = None,
    strict: bool | None = None,
    additional_redaction_patterns: list[str] | None = None,
    redaction_allowlist: list[str] | None = None,
) -> None:
    """
    Configure application-wide structured logging using structlog.

    Sets up single-line JSON logging on stdout carrying the standard root
    schema and the correlation ID on every line. Should be called once at
    application startup — including worker processes (see
    ``auditry.propagation`` for binding correlation IDs outside ASGI).

    Every line is redacted with the default patterns, ``additional_redaction_patterns``
    and ``ObservabilityConfig.additional_redaction_patterns`` (once
    ``create_middleware()`` has run), except names on the allow-list: the
    defaults, ``redaction_allowlist`` and ``ObservabilityConfig.redaction_allowlist``.

    Also resolves **strict mode** — whether instrumentation failures raise
    (non-production) or degrade to drop-and-warn (production). Resolution,
    highest wins: ``strict=`` here, the ``AUDITRY_STRICT`` env var (``1``/``0``),
    then the environment: strict only for a *known* non-production name
    (``local``, ``dev``, ``sandbox``, ``test``, ``staging``, …); production,
    anything unrecognized, and no environment at all are production-safe.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
            DEBUG should be off in production.
        service: Service name; falls back to the SERVICE_NAME env var.
        version: Service version; falls back to SERVICE_VERSION.
        environment: Deployment environment; falls back to ENVIRONMENT.
        strict: Force strict mode on or off. Leave unset to derive it from
            the environment (see above).
        additional_redaction_patterns: Field name patterns redacted on every
            line, beyond the defaults. One naming a default allow-listed name
            takes it off the allow-list.
        redaction_allowlist: Field names never replaced whole on any line,
            beyond the default allow-list. They win over every pattern.
    """
    global _full_tracebacks, _strict

    _service_context.clear()
    resolved = {
        "service": service or os.environ.get("SERVICE_NAME"),
        "version": version or os.environ.get("SERVICE_VERSION"),
        "environment": environment or os.environ.get("ENVIRONMENT"),
    }
    _service_context.update({k: v for k, v in resolved.items() if v})
    _full_tracebacks = os.environ.get(_FULL_TRACEBACKS_ENV, "").lower() in ("1", "true", "yes")
    _strict = _resolve_strict(strict, resolved["environment"])
    _set_logging_redaction(additional_redaction_patterns, redaction_allowlist)

    # The schema processors are shared by structlog-originated events and
    # foreign stdlib records (uvicorn, boto3, any library calling
    # logging.getLogger(...)), so every line on stdout carries the same JSON
    # root schema. Rendering happens exactly once, in the formatter.
    schema_processors = [
        # Add log level to event dict
        structlog.stdlib.add_log_level,
        # Add timestamp in ISO format (UTC)
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        # Merge structlog contextvars (correlation_id, user_id, ...)
        structlog.contextvars.merge_contextvars,
        # service / version / environment on every line
        _add_service_context,
        # correlation ID on every line (when a context is bound)
        _add_correlation_id,
        # trace_id / span_id (inside an active span)
        _add_trace_context,
        # "message" is the schema key — renamed BEFORE the exception
        # processors so the trace handler's event_dict snapshot matches the
        # documented schema
        _rename_event_to_message,
    ]

    structlog.configure(
        processors=[
            *schema_processors,
            # auditry's own records at error or above: to the error line sender
            # (Sentry), while exc_info is still on the line
            _send_error_line,
            # auditry's own records: error_type only; full traces go to the
            # gated handler
            _error_type_only,
            # Hand the event dict to the stdlib formatter below for rendering
            _wrap_for_formatter,
        ],
        # Use standard library logging
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Foreign stdlib records get the same root schema but KEEP their
    # tracebacks (structlog's stock format_exc_info renders them into the
    # ``exception`` field, JSON-escaped, still one line). The error
    # discipline above is scoped to auditry's own records: stripping the
    # stack trace from every logger.exception() call in application and
    # vendor code is not auditry's call to make.
    # They also carry ``logger``, the stdlib logger's name, so a line from
    # application or vendor code says which module wrote it.
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            *schema_processors,
            structlog.stdlib.add_logger_name,
            structlog.processors.format_exc_info,
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            # Both kinds of record, after their exception processors
            _redact_line,
            # Render as single-line JSON
            structlog.processors.JSONRenderer(),
        ],
    )

    # Configure standard library logging (stdout; container agents route it)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    root_logger = logging.getLogger()
    for existing in root_logger.handlers[:]:
        root_logger.removeHandler(existing)
    root_logger.addHandler(handler)
    root_logger.setLevel(getattr(logging, level.upper()))
    _route_server_loggers_to_root()


def _route_server_loggers_to_root() -> None:
    """Drops uvicorn's own handlers so its lines reach root and the JSON formatter.

    The uvicorn CLI configures its loggers before it imports the app, so a configure_logging()
    call at import runs after it. A server started in code after configure_logging() would
    re-install them; start it with ``log_config=None``.
    """
    for name in _SERVER_LOGGERS:
        server_logger = logging.getLogger(name)
        _drop_own_handlers(server_logger)
        server_logger.propagate = True


def _drop_own_handlers(server_logger: logging.Logger) -> None:
    # Rebound, not cleared in place: gunicorn's UvicornWorker gives uvicorn's loggers gunicorn's
    # own handler lists, which clearing would empty for gunicorn too.
    server_logger.handlers = []


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """
    Get a structlog logger instance.

    This logger automatically includes the root schema fields and the
    correlation ID, and outputs single-line structured JSON.

    Args:
        name: Logger name (typically __name__ of the module)

    Returns:
        Configured structlog logger
    """
    return structlog.get_logger(name)
