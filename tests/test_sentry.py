"""What Sentry's logging integration sends for a line logged through auditry,
under a stock ``sentry_sdk.init()``: one event per error line, named by the
line's event name, carrying its redacted fields and its exception."""

import json
from typing import Any

import pytest
import sentry_sdk
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
from sentry_sdk.transport import Transport

from auditry import configure_logging, get_logger

pytestmark = pytest.mark.usefixtures("clean_logging")


@pytest.fixture
def sentry_events() -> Any:
    """Every event Sentry would send, from a client initialised the way a
    service does: default integrations, and a denylist that adds filename."""
    events: list[dict[str, Any]] = []

    class CapturingTransport(Transport):
        def capture_envelope(self, envelope: Any) -> None:
            events.extend(item.payload.json for item in envelope.items if item.type == "event")

    sentry_sdk.init(
        dsn="https://key@o0.ingest.sentry.io/1",
        transport=CapturingTransport,
        event_scrubber=EventScrubber(denylist=[*DEFAULT_DENYLIST, "filename"], recursive=True),
    )
    configure_logging(service="svc", environment="prod")
    yield events
    sentry_sdk.get_client().close()
    sentry_sdk.Scope.get_global_scope().set_client(None)


def test_lines_with_one_event_name_make_one_issue(sentry_events):
    log = get_logger("app.uploads")
    log.error("upload failed", request_id="r-1", attempt=1)
    log.error("upload failed", request_id="r-2", attempt=2)

    assert len(sentry_events) == 2
    # Sentry groups an event with no exception on its log message.
    assert [event["logentry"]["message"] for event in sentry_events] == [
        "upload failed",
        "upload failed",
    ]
    assert all("exception" not in event for event in sentry_events)
    assert [event["extra"]["fields"]["request_id"] for event in sentry_events] == ["r-1", "r-2"]
    assert sentry_events[0]["logger"] == "app.uploads"


def test_denylisted_fields_stay_out_of_message_and_title(sentry_events):
    get_logger("app.uploads").error("upload failed", filename="deal-memo.pdf", api_key="k-1")

    (event,) = sentry_events
    # The title of an event with no exception is its log message.
    assert event["logentry"]["message"] == "upload failed"
    assert "deal-memo.pdf" not in json.dumps(event)
    assert event["extra"]["fields"]["filename"] == "[Filtered]"
    assert event["extra"]["fields"]["api_key"] == "[Filtered]"


def test_fields_are_redacted_as_the_line_is(sentry_events):
    # Sentry's scrubber matches keys only; the credential inside this value is
    # auditry's line redaction at work.
    get_logger("app.uploads").error("upload failed", note="retried with password=hunter2")

    (event,) = sentry_events
    assert event["extra"]["fields"]["note"] == "retried with password=[REDACTED]"
    assert "hunter2" not in json.dumps(event)


def test_breadcrumbs_name_earlier_lines_without_their_fields(sentry_events):
    log = get_logger("app.uploads")
    log.info("upload started", filename="deal-memo.pdf", password="hunter2")
    log.error("upload failed")

    (event,) = sentry_events
    breadcrumbs = [crumb["message"] for crumb in event["breadcrumbs"]["values"]]
    assert "upload started" in breadcrumbs
    assert "deal-memo.pdf" not in json.dumps(event)
    assert "hunter2" not in json.dumps(event)


@pytest.mark.parametrize("call", ["exception", "error_with_exc_info"])
def test_line_with_an_exception_is_one_event_for_it(sentry_events, call):
    log = get_logger("app.convert")
    try:
        raise ValueError("bad page")
    except ValueError as exc:
        if call == "exception":
            log.exception("convert failed", file_id="f-1")
        else:
            log.error(
                "convert failed", file_id="f-1", exc_info=(ValueError, exc, exc.__traceback__)
            )

    (event,) = sentry_events
    (exception,) = event["exception"]["values"]
    assert exception["type"] == "ValueError"
    assert exception["stacktrace"]["frames"]
    assert event["logentry"]["message"] == "convert failed"
    assert event["extra"]["fields"]["file_id"] == "f-1"
