import json
import logging
import sys

from paperbull.platform.logging import JsonFormatter, configure_logging, job_var, request_id_var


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


def test_configure_logging_writes_json_to_stdout(capsys) -> None:  # type: ignore[no-untyped-def]
    root = logging.getLogger()
    old_handlers = root.handlers[:]
    old_level = root.level
    try:
        configure_logging("INFO")
        assert len(root.handlers) == 1
        handler = root.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        assert handler.stream is sys.stdout
        assert isinstance(handler.formatter, JsonFormatter)

        logger = logging.getLogger("paperbull.test.logging")
        logger.info("test message")

        captured = capsys.readouterr()
        assert "test message" in captured.out
        payload = json.loads(captured.out.strip())
        assert payload["message"] == "test message"
    finally:
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
