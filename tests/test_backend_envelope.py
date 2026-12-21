"""A backend's beheaxi error envelope, carried as structure (spec 2026-12-09)."""

import json

import pytest

from beherouter.backends.envelope import error_from_envelope, parse_envelope
from beherouter.errors import Unavailable, UsageError
from beherouter.outcomes import EXECUTE, META_KEY, Outcome, classify, error_result

BUSY = {
    "error": {
        "type": "busy",
        "title": "the server is busy",
        "detail": "1 runs are in flight; max_concurrent_runs is 1",
        "code": 6,
        "context": {"limit": "max_concurrent_runs", "in_flight": 1, "retry_after_s": 42},
    }
}


def test_parses_an_envelope():
    assert parse_envelope(json.dumps(BUSY)) == BUSY["error"]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "boom",
        "[1]",
        '{"error": "x"}',
        '{"other": {}}',
        '{"error": {"type": 1, "code": 6}}',
        '{"error": {"type": "busy", "code": "6"}}',
        '{"error": {"type": "busy", "code": true}}',
    ],
)
def test_anything_else_is_not_an_envelope(text):
    assert parse_envelope(text) is None


def test_busy_keeps_type_context_and_is_tagged():
    exc = error_from_envelope(Unavailable, "'sid': verb 'run' exited 6", BUSY["error"])
    assert isinstance(exc, Unavailable)
    assert str(exc) == (
        "'sid': verb 'run' exited 6: the server is busy "
        "(1 runs are in flight; max_concurrent_runs is 1)"
    )
    assert exc.envelope()["error"]["type"] == "busy"
    assert classify(exc, EXECUTE) == Outcome("refused", "backend_busy")
    payload = error_result(exc, classify(exc, EXECUTE)).meta[META_KEY]
    assert payload == {
        "type": "busy",
        "code": 6,
        "reason": "backend_busy",
        "context": {"limit": "max_concurrent_runs", "in_flight": 1, "retry_after_s": 42},
    }


def test_memory_busy_carries_reserved_bytes():
    env = {"type": "busy", "title": "the server is busy", "code": 6,
           "context": {"limit": "max_mem_total", "reserved_bytes": 1024}}
    exc = error_from_envelope(Unavailable, "p", env)
    assert exc.context == {
        "limit": "max_mem_total", "reserved_bytes": 1024, "reason": "backend_busy",
    }


def test_a_plain_envelope_keeps_its_class_type():
    env = {"type": "usage", "title": "invalid arguments", "code": 2}
    exc = error_from_envelope(UsageError, "p", env)
    assert str(exc) == "p: invalid arguments"
    assert exc.envelope()["error"]["type"] == "usage"
    assert exc.context == {"reason": "backend_rejected"}
    assert classify(exc, EXECUTE) == Outcome("tool_error", "backend_rejected")


def test_backend_cannot_spoof_reason_or_status():
    env = {"type": "unavailable", "title": "t", "code": 6,
           "context": {"reason": "caller_blocked", "status": 401, "secret": "x",
                       "retry_after_s": 3}}
    exc = error_from_envelope(Unavailable, "p", env)
    assert exc.context == {"retry_after_s": 3, "reason": "backend_unavailable"}
    assert classify(exc, EXECUTE) == Outcome("unavailable", "backend_unavailable")


def test_a_non_dict_context_is_ignored():
    env = {"type": "unavailable", "title": "t", "code": 6, "context": ["x"]}
    assert error_from_envelope(Unavailable, "p", env).context == {
        "reason": "backend_unavailable"
    }


def test_a_missing_title_falls_back_to_the_type():
    exc = error_from_envelope(Unavailable, "p", {"type": "busy", "code": 6})
    assert str(exc) == "p: busy"


@pytest.mark.parametrize(
    ("code", "kind", "reason"),
    [
        (1, "tool_error", "backend_rejected"),
        (2, "tool_error", "backend_rejected"),
        (5, "tool_error", "backend_rejected"),
        (6, "unavailable", "backend_unavailable"),
    ],
)
def test_an_envelope_error_is_never_classified_as_a_gateway_bug(code, kind, reason):
    """A backend's own internal (1) or conflict (5) is the backend's, not ours:
    untagged, `_untagged` would file both as `internal` (review finding)."""
    from beherouter.backends.cli import _RESERVED

    env = {"type": "x", "title": "t", "code": code}
    exc = error_from_envelope(_RESERVED[code], "p", env)
    assert classify(exc, EXECUTE) == Outcome(kind, reason)


def test_deeply_nested_text_is_not_an_envelope():
    assert parse_envelope("[" * 200_000) is None


def test_only_backend_capacity_keys_are_copied():
    """Gateway-gate keys (`confirmation`, `scope`, roles, ...) mean something
    about the gateway's own refusals; a backend must not be able to send them."""
    env = {"type": "unavailable", "title": "t", "code": 6,
           "context": {"confirmation": "declined", "scope": "all", "suggestions": ["x"],
                       "required_roles": ["r"], "limit_s": 1, "limit": "max_mem_total",
                       "retry_after_s": 3, "in_flight": 2, "reserved_bytes": 9}}
    exc = error_from_envelope(Unavailable, "p", env)
    assert {k: v for k, v in exc.context.items() if k != "reason"} == {
        "limit": "max_mem_total", "retry_after_s": 3, "in_flight": 2, "reserved_bytes": 9,
    }
