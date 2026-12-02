"""Sentry for the lines logged through auditry; see the README's "Sentry" section."""

import logging
from fnmatch import fnmatch
from typing import Any

import sentry_sdk
from sentry_sdk.integrations import logging as sentry_logging
from sentry_sdk.scope import add_global_event_processor, global_event_processors
from sentry_sdk.types import Event, Hint

from .logging_config import ExcInfo, _LineEventDict, _set_error_line_sender


def send_error_lines_to_sentry() -> None:
    """Send each line logged through auditry at error or above to Sentry as one event,
    named by the line's event name and carrying its redacted fields and exception. The
    README's "Sentry" section says which lines are sent and what each event holds.

    Applies to lines logged after the call, for the life of the process.
    """
    _set_error_line_sender(_capture_error_line)
    if _drop_integration_event not in global_event_processors:
        add_global_event_processor(_drop_integration_event)


def _capture_error_line(logger_name: str, fields: dict[str, Any], exc_info: ExcInfo | None) -> None:
    # The patterns ignore_logger() adds, matched as the integration matches them.
    if any(fnmatch(logger_name, pattern) for pattern in sentry_logging._IGNORED_LOGGERS):
        return
    event_name = str(fields.get("message", ""))

    def name_event(event: Event, hint: Hint) -> Event:
        event["logger"] = logger_name
        event["message"] = event_name
        return event

    with sentry_sdk.new_scope() as scope:
        # Sentry's name for CRITICAL, as its logging integration maps it.
        scope.set_level("fatal" if fields.get("level") == "critical" else "error")
        for name, value in fields.items():
            scope.set_extra(name, value)
        scope.add_event_processor(name_event)
        if exc_info is None:
            scope.capture_message(event_name)
        else:
            scope.capture_exception(exc_info)


def _drop_integration_event(event: Event, hint: Hint) -> Event | None:
    """Drop the event Sentry's logging integration builds from a line logged through
    auditry at error or above, which _capture_error_line sends instead."""
    record = hint.get("log_record")
    if (
        record is not None
        and isinstance(record.msg, _LineEventDict)
        and record.levelno >= logging.ERROR
    ):
        return None
    return event
