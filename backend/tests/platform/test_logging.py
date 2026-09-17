import json
import logging

from paperbull.platform.logging import JsonFormatter, job_var, request_id_var


def _record(msg: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("paperbull.test", logging.INFO, __file__, 1, msg, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_formats_json_with_extras() -> None:
    record = _record("hello %s", rows=3)
    record.args = ("world",)
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["logger"] == "paperbull.test"
    assert payload["rows"] == 3
    assert payload["ts"].endswith("+00:00")


def test_includes_context_vars() -> None:
    rid = request_id_var.set("req-1")
    job = job_var.set("eod_ingest")
    try:
        payload = json.loads(JsonFormatter().format(_record("x")))
    finally:
        request_id_var.reset(rid)
        job_var.reset(job)
    assert payload["request_id"] == "req-1"
    assert payload["job"] == "eod_ingest"


def test_exception_info_is_serialised() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = _record("failed")
        record.exc_info = sys.exc_info()
    payload = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in payload["exc_info"]
