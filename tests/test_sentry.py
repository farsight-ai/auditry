"""Lines logged through auditry reach Sentry as one event each, named by the
line's event name, under a stock ``sentry_sdk.init()``."""

import json
import logging
from typing import Any

import pytest
import sentry_sdk
from sentry_sdk.integrations import logging as sentry_logging
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from sentry_sdk.transport import Transport

from auditry import configure_logging, get_logger
from auditry.sentry import send_error_lines_to_sentry

pytestmark = pytest.mark.usefixtures("clean_logging")


@pytest.fixture
def sentry_events(request: pytest.FixtureRequest) -> Any:
    """Every event Sentry would send, from a client initialised the way a
    service does: default integrations, and a denylist that adds filename.
    Parametrized indirectly, the param is extra ``sentry_sdk.init`` options."""
    events: list[dict[str, Any]] = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            events.extend(item.payload.json for item in envelope.items if item.type == "event")

    sentry_sdk.init(
        dsn="https://key@o0.ingest.sentry.io/1",
        transport=CapturingTransport,
        event_scrubber=EventScrubber(denylist=[*DEFAULT_DENYLIST, "filename"], recursive=True),
        **getattr(request, "param", {}),
    )
    configure_logging(service="svc", environment="prod")
    send_error_lines_to_sentry()
    yield events
    sentry_sdk.get_client().close()
    sentry_sdk.Scope.get_global_scope().set_client(None)


def test_lines_with_one_event_name_make_one_issue(sentry_events):
    log = get_logger("app.uploads")
    log.error("upload failed", request_id="r-1", attempt=1)
    log.error("upload failed", request_id="r-2", attempt=2)

    assert len(sentry_events) == 2
    # Sentry groups an event with no exception on its message.
    assert [event["message"] for event in sentry_events] == ["upload failed", "upload failed"]
    assert all("exception" not in event and "logentry" not in event for event in sentry_events)
    assert [event["extra"]["request_id"] for event in sentry_events] == ["r-1", "r-2"]
    assert sentry_events[0]["logger"] == "app.uploads"


def test_denylisted_fields_stay_out_of_message_and_title(sentry_events):
    get_logger("app.uploads").error("upload failed", filename="deal-memo.pdf", api_key="k-1")

    (event,) = sentry_events
    # The title of an event with no exception is its message.
    assert event["message"] == "upload failed"
    assert event["extra"]["filename"] == "[Filtered]"
    assert event["extra"]["api_key"] == "[Filtered]"


def test_fields_are_redacted_as_the_line_is(sentry_events):
    # Sentry's scrubber matches keys only; the credential inside this value is
    # auditry's line redaction at work.
    get_logger("app.uploads").error("upload failed", note="retried with password=hunter2")

    (event,) = sentry_events
    assert event["extra"]["note"] == "retried with password=[REDACTED]"
    assert "hunter2" not in json.dumps(event)


@pytest.mark.parametrize(
    "sentry_events",
    [{"integrations": [LoggingIntegration(event_level=logging.WARNING)]}],
    indirect=True,
)
def test_lines_below_error_are_left_to_the_logging_integration(sentry_events):
    get_logger("app.disk").warning("disk low", free_gb=3)

    (event,) = sentry_events
    assert event["level"] == "warning"
    assert event["logentry"]["message"] == "disk low"


def test_lines_the_logger_does_not_emit_are_not_sent(sentry_events):
    quiet = logging.getLogger("app.quiet")
    quiet.setLevel(logging.CRITICAL)
    sentry_logging.ignore_logger("app.ignored.*")
    try:
        get_logger("app.quiet").error("upload failed")
        get_logger("app.ignored.worker").error("upload failed")
    finally:
        quiet.setLevel(logging.NOTSET)
        sentry_logging._IGNORED_LOGGERS.discard("app.ignored.*")

    assert sentry_events == []


def test_breadcrumbs_name_earlier_lines_without_their_fields(sentry_events):
    log = get_logger("app.uploads")
    log.info("upload started", filename="deal-memo.pdf", password="hunter2")
    log.error("upload failed")

    (event,) = sentry_events
    breadcrumbs = [crumb["message"] for crumb in event["breadcrumbs"]["values"]]
    assert "upload started" in breadcrumbs
    assert "deal-memo.pdf" not in json.dumps(event)
    assert "hunter2" not in json.dumps(event)


def test_line_with_an_exception_is_one_event_for_it(sentry_events):
    log = get_logger("app.convert")
    try:
        raise ValueError("bad page")
    except ValueError:
        log.exception("convert failed", file_id="f-1")

    (event,) = sentry_events
    (exception,) = event["exception"]["values"]
    assert exception["type"] == "ValueError"
    assert exception["stacktrace"]["frames"]
    assert event["message"] == "convert failed"
    assert event["extra"]["file_id"] == "f-1"


@pytest.mark.parametrize(
    ("method", "sentry_level"),
    [("warning", None), ("error", "error"), ("critical", "fatal")],
)
def test_only_lines_at_error_or_above_are_sent(sentry_events, method, sentry_level):
    getattr(get_logger("app"), method)("disk check")

    assert [event["level"] for event in sentry_events] == ([sentry_level] if sentry_level else [])


def test_stdlib_lines_are_left_to_the_logging_integration(sentry_events):
    logging.getLogger("vendor.sdk").error("retry %s failed", 3)

    (event,) = sentry_events
    assert event["logentry"]["message"] == "retry %s failed"
    assert event["logger"] == "vendor.sdk"
