# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import io
import json
import logging
import uuid
from copy import deepcopy
from urllib.parse import urlencode

import numpy as np
import pytest
import requests
from dandeliion.client import (
    DandeliionAPIException,
    DandeliionInterfaceException,
    DandeliionPartialResultWarning,
    DandeliionTimeoutError,
    DandeliionTokenValidationError,
    Simulator,
)
from dandeliion.client.simulator import _bundle_has_result, _validate_run
from dandeliion.client.solution import Solution

API_ROOT = "https://api.example"
RUNS_URL = f"{API_ROOT}/api/v2/runs"
RUN_ID = "7ad965d1-7c66-47eb-b095-25a2c4c52f0f"
TOKEN = "a" * 64


class FakeResponse:
    """Provide the subset of a requests response needed by transport tests."""

    def __init__(
        self,
        *,
        status_code=200,
        json_data=None,
        body=None,
        headers=None,
        reason="",
        url=None,
        chunks=None,
    ):
        self.status_code = status_code
        self._json_data = json_data
        if body is None and json_data is not None:
            body = json.dumps(json_data, separators=(",", ":")).encode()
        self.body = body or b""
        self.headers = dict(headers or {})
        self.reason = reason
        self.url = url
        self.raw = io.BytesIO(self.body)
        self.raw.decode_content = False
        self._chunks = chunks
        self.closed = False

    def json(self):
        if self._json_data is not None:
            return self._json_data
        return json.loads(self.body)

    def iter_content(self, chunk_size):
        chunks = self._chunks
        if chunks is None:
            chunks = [self.body[index : index + chunk_size] for index in range(0, len(self.body), chunk_size)]
        for chunk in chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


class FakeSession:
    """Record requests and return a deterministic sequence of HTTP events."""

    def __init__(self, *events):
        self.events = list(events)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.events:
            raise AssertionError("Unexpected HTTP request")
        event = self.events.pop(0)
        if isinstance(event, Exception):
            raise event
        if event.url is None:
            event.url = url
            if kwargs.get("params"):
                event.url = f"{url}?{urlencode(kwargs['params'])}"
        return event


def token_validation(valid=True, status="valid"):
    """Return internally consistent Token Portal validation metadata."""
    return {
        "valid": valid,
        "status": status,
        "expires_at": "2027-01-01T00:00:00Z" if status != "invalid" else None,
        "uses_remaining": 8 if valid else 0,
        "error": None if valid else status,
    }


def run_payload(
    status="queued",
    *,
    fields=None,
    available=None,
    result_size=None,
    urls=None,
):
    """Build a complete flat API v2 run payload for the requested state."""
    if fields is None:
        fields = [] if status != "succeeded" else ["Time [s]", "Voltage [V]"]
    if available is None:
        available = status == "succeeded"
    base = f"{RUNS_URL}/{RUN_ID}"
    return {
        "id": RUN_ID,
        "status": status,
        "backend": "lambda",
        "created_at": "2026-07-25T10:00:00Z",
        "updated_at": "2026-07-25T10:00:01Z",
        "provider_started_at": None,
        "provider_finished_at": None,
        "terminal_at": None
        if status not in {"succeeded", "failed", "cancelled", "timed_out"}
        else "2026-07-25T10:01:00Z",
        "cancel_requested_at": None,
        "provider_may_continue": False,
        "error_code": "",
        "error_message": "",
        "portal_validation": token_validation(),
        "artifacts": {
            "available": available,
            "result_size": result_size,
            "solution_fields": fields,
            "expires_at": None,
            "purged_at": None,
        },
        "urls": urls
        or {
            "self": base,
            "result": f"{base}/result",
            "log": f"{base}/log",
            "cancel": f"{base}/cancel",
        },
    }


@pytest.mark.parametrize(
    ("provided", "expected"),
    [
        (API_ROOT, RUNS_URL),
        (f"{API_ROOT}/", RUNS_URL),
        (f"{API_ROOT}/api/v2", RUNS_URL),
        (RUNS_URL, RUNS_URL),
    ],
)
def test_normalises_supported_api_urls(provided, expected):
    """Normalize every supported API URL form and redact the bearer token."""
    simulator = Simulator(provided, TOKEN)
    assert simulator.api_url == expected
    assert TOKEN not in repr(simulator)
    assert "<redacted>" in repr(simulator)


@pytest.mark.parametrize(
    "url",
    [
        f"{API_ROOT}/v1",
        "http://api.example",
        "https://user:pass@api.example",
        "https://api.example/api/v2/runs?x=1",
        "https://api.example:invalid",
        "not-a-url",
    ],
)
def test_rejects_unsafe_or_v1_api_urls(url):
    """Reject legacy, insecure, credential-bearing, and malformed API URLs."""
    with pytest.raises(DandeliionInterfaceException):
        Simulator(url, TOKEN)


def test_accepts_local_http_and_validates_configuration():
    """Allow local HTTP while rejecting invalid transport configuration."""
    assert Simulator("http://127.0.0.1:8000", TOKEN).api_url.endswith("/api/v2/runs")
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, None)
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, max_attempts=0)
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, request_timeout=(0, 1))
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, request_timeout=(True, 1))
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, poll_interval=float("nan"))


def test_submit_uses_flat_v2_contract_and_supplied_idempotency_key():
    """Send the exact v2 submission route, headers, body, and caller key."""
    response = FakeResponse(
        status_code=202,
        json_data=run_payload(),
        headers={"Location": f"{RUNS_URL}/{RUN_ID}"},
    )
    session = FakeSession(response)
    simulator = Simulator(API_ROOT, TOKEN, _session=session)
    parameters = {"Header": {"Description": "test"}}

    solution = simulator.submit(
        parameters,
        is_blocking=False,
        idempotency_key="simulation-0001",
    )

    assert solution.run_id == RUN_ID
    assert solution.idempotency_key == "simulation-0001"
    method, url, kwargs = session.calls[0]
    assert (method, url) == ("POST", RUNS_URL)
    assert kwargs["headers"]["Authorization"] == f"Token {TOKEN}"
    assert kwargs["headers"]["Idempotency-Key"] == "simulation-0001"
    assert kwargs["allow_redirects"] is False
    assert json.loads(kwargs["data"]) == parameters


def test_submit_generates_uuid_and_rejects_bad_input():
    """Generate a submission key and reject unsafe bodies or caller keys."""
    session = FakeSession(FakeResponse(status_code=202, json_data=run_payload()))
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit(
        {"Header": {}},
        is_blocking=False,
    )
    assert len(solution.idempotency_key) == 36

    # Strict serialization rejects non-finite JSON values before any request.
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, _session=FakeSession()).submit(
            {"value": float("nan")},
            is_blocking=False,
        )

    # Caller-supplied keys must satisfy the API's length and syntax contract.
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, _session=FakeSession()).submit(
            {},
            is_blocking=False,
            idempotency_key="short",
        )
    with pytest.raises(DandeliionInterfaceException):
        Simulator(API_ROOT, TOKEN, _session=FakeSession()).submit(
            {},
            is_blocking=False,
            idempotency_key="",
        )


def test_submission_retries_transport_failure_with_identical_body_and_key(monkeypatch):
    """Reuse identical serialized bytes and key after a transport failure."""
    session = FakeSession(
        requests.ConnectionError("lost"),
        FakeResponse(status_code=202, json_data=run_payload()),
    )
    sleeps = []
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", sleeps.append)
    simulator = Simulator(API_ROOT, TOKEN, _session=session)

    simulator.submit({}, is_blocking=False, idempotency_key="retry-key-0001")

    assert len(session.calls) == 2
    assert session.calls[0][2]["data"] == session.calls[1][2]["data"]
    assert session.calls[0][2]["headers"]["Idempotency-Key"] == "retry-key-0001"
    assert session.calls[1][2]["headers"]["Idempotency-Key"] == "retry-key-0001"
    assert sleeps == [0.5]


def test_retry_after_and_submission_in_progress_are_retried(monkeypatch):
    """Retry a transient idempotent reservation still in progress."""
    in_progress = FakeResponse(
        status_code=409,
        json_data={
            "error": {
                "code": "submission_in_progress",
                "message": "retry",
                "request_id": "r1",
            }
        },
    )
    accepted = FakeResponse(status_code=202, json_data=run_payload())
    session = FakeSession(in_progress, accepted)
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", lambda _delay: None)
    Simulator(API_ROOT, TOKEN, _session=session).submit(
        {},
        is_blocking=False,
        idempotency_key="retry-key-0002",
    )
    assert len(session.calls) == 2


def test_authorization_unknown_is_not_retried():
    """Surface authorization reconciliation identifiers without retrying."""
    response = FakeResponse(
        status_code=503,
        json_data={
            "error": {
                "code": "authorization_unknown",
                "message": "contact support",
                "request_id": "request-2",
                "authorization_request_id": "portal-1",
            }
        },
    )
    session = FakeSession(response)
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, _session=session).submit(
            {},
            is_blocking=False,
            idempotency_key="unknown-key-01",
        )
    assert len(session.calls) == 1
    assert raised.value.code == "authorization_unknown"
    assert raised.value.request_id == "request-2"
    assert raised.value.authorization_request_id == "portal-1"
    assert raised.value.idempotency_key == "unknown-key-01"


def test_structured_token_rejection():
    """Expose rejected Token Portal metadata on the typed public exception."""
    response = FakeResponse(
        status_code=403,
        json_data={
            "error": {
                "code": "token_usage_exhausted",
                "message": "usage exhausted",
                "request_id": "request-3",
            },
            "token": token_validation(False, "usage_exhausted"),
        },
    )
    with pytest.raises(DandeliionTokenValidationError) as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(response)).submit(
            {},
            is_blocking=False,
            idempotency_key="token-key-0001",
        )
    assert raised.value.validation.status == "usage_exhausted"
    assert raised.value.validation.uses_remaining == 0


def test_cross_origin_and_malformed_run_responses_are_rejected():
    """Reject untrusted result links and malformed flat run metadata."""
    payload = run_payload()
    payload["urls"]["result"] = "https://attacker.example/result"
    with pytest.raises(DandeliionAPIException, match="cross-origin"):
        Simulator(
            API_ROOT,
            TOKEN,
            _session=FakeSession(FakeResponse(status_code=202, json_data=payload)),
        ).submit({}, is_blocking=False)

    # Even same-origin responses must satisfy the complete run schema.
    malformed = run_payload()
    malformed["artifacts"]["available"] = 0
    with pytest.raises(DandeliionAPIException, match="availability"):
        Simulator(
            API_ROOT,
            TOKEN,
            _session=FakeSession(FakeResponse(status_code=202, json_data=malformed)),
        ).submit({}, is_blocking=False)


def test_status_polling_and_join_backoff(monkeypatch):
    """Back off unchanged status polls and reset after each state transition."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(status_code=200, json_data=run_payload("queued")),
        FakeResponse(status_code=200, json_data=run_payload("running")),
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, _session=session)
    solution = simulator.submit({}, is_blocking=False)
    sleeps = []
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", sleeps.append)

    solution.join()

    assert solution.status == "succeeded"
    assert sleeps == [1.0, 1.5, 1.0]
    # A wait without a limit leaves the configured socket timeouts untouched.
    assert all(call[2]["timeout"] == (3.05, 30.0) for call in session.calls)


@pytest.mark.parametrize(("answer", "finished"), [("succeeded", True), ("running", False)])
def test_join_still_polls_when_the_timeout_is_shorter_than_the_poll_interval(poll_clock, answer, finished):
    """Look at the run once before a short timeout expires, as client 2.0 did."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(json_data=run_payload(answer)),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    if finished:
        solution.join(timeout=0.25)
    else:
        with pytest.raises(DandeliionTimeoutError) as raised:
            solution.join(timeout=0.25)
        assert raised.value.code == "join_timeout"
    # Without this poll, a caller looping over join(timeout=...) with a timeout no
    # longer than poll_interval would never see the run finish.
    assert len(session.calls) == 2
    assert poll_clock.sleeps == [0.25]
    assert solution._run["status"] == answer
    # The poll that is due at the deadline is short: its read timeout is cut to the
    # connect timeout instead of the usual 30 seconds.
    assert session.calls[1][2]["timeout"] == (3.05, 3.05)


def test_join_with_no_time_allowed_does_not_poll(poll_clock):
    """Raise at once, without a request or a sleep, when the timeout is zero."""
    session = FakeSession(FakeResponse(status_code=202, json_data=run_payload("queued")))
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionTimeoutError):
        solution.join(timeout=0)
    assert len(session.calls) == 1
    assert poll_clock.sleeps == []


def test_incremental_logs_are_appended_without_duplicates():
    """Follow log offsets across pages without appending content twice."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("running")),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 3, "eof": False, "text": "abc"},
        ),
        FakeResponse(
            status_code=200,
            json_data={"offset": 3, "next_offset": 5, "eof": True, "text": "de"},
        ),
        FakeResponse(
            status_code=200,
            json_data={"offset": 5, "next_offset": 5, "eof": True, "text": ""},
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    assert solution.log == "abcde"
    assert solution.log == "abcde"
    assert session.calls[1][2]["params"] == [("offset", 0), ("limit", 65536)]
    assert session.calls[3][2]["params"] == [("offset", 5), ("limit", 65536)]


def test_selected_results_use_repeated_fields_and_streamed_json():
    """Stream ordered repeated-field results, interpolate, and cache them."""
    selected = b'{"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(
            status_code=200,
            body=selected,
            headers={"Content-Type": "application/json"},
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    voltage = solution["Voltage [V]"]

    np.testing.assert_allclose(voltage, [4.2, 4.1])
    assert voltage(t=0.5) == pytest.approx(4.15)
    assert session.calls[1][2]["params"] == [
        ("field", "Time [s]"),
        ("field", "Voltage [V]"),
    ]
    assert solution["Voltage [V]"] is not voltage
    assert len(session.calls) == 2


def test_cancellation_updates_run():
    """Post to the cancel route and cache the returned terminal run state."""
    cancelled = run_payload("cancelled")
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("running")),
        FakeResponse(status_code=202, json_data=cancelled),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    assert solution.cancel() == "cancelled"
    assert solution.status == "cancelled"
    assert session.calls[1][0:2] == ("POST", f"{RUNS_URL}/{RUN_ID}/cancel")


def test_cancellation_rejects_invalid_state_and_propagates_terminal_error():
    """Reject malformed cancellation success and preserve terminal API errors."""
    # A nominally successful response must contain a cancellation state.
    invalid_session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("running")),
        FakeResponse(status_code=202, json_data=run_payload("running")),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=invalid_session).submit(
        {},
        is_blocking=False,
    )
    with pytest.raises(DandeliionAPIException, match="invalid cancellation state"):
        solution.cancel()

    # A completed run preserves the API's structured run_not_cancellable error.
    error_session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(
            status_code=409,
            json_data={
                "error": {
                    "code": "run_not_cancellable",
                    "message": "The run has already finished.",
                    "request_id": "request-cancel-1",
                }
            },
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=error_session).submit(
        {},
        is_blocking=False,
    )
    with pytest.raises(DandeliionAPIException) as raised:
        solution.cancel()
    assert raised.value.code == "run_not_cancellable"
    assert raised.value.request_id == "request-cancel-1"


def test_dump_streams_atomic_v2_bundle_and_restores_offline(tmp_path):
    """Stream a sanitized v2 bundle that restores complete results offline."""
    result = b'{"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'
    run = run_payload("succeeded", result_size=len(result))
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 4, "eof": True, "text": "done"},
        ),
        FakeResponse(
            status_code=200,
            body=result,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(result)),
            },
            chunks=[result[:10], result[10:]],
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit(
        {},
        is_blocking=False,
        idempotency_key="bundle-key-0001",
    )
    target = tmp_path / "solution.json"

    solution.dump(target)

    payload = json.loads(target.read_text())
    assert payload["format"] == "dandeliion-client-solution"
    assert payload["format_version"] == 2
    assert "urls" not in payload["run"]
    assert payload["client"]["idempotency_key"] == "bundle-key-0001"
    assert payload["log"] == "done"
    assert payload["result"]["Solution"]["Voltage [V]"] == [4.2, 4.1]
    restored = Simulator.restore(target)
    assert restored.status == "succeeded"
    assert restored.log == "done"
    np.testing.assert_allclose(restored["Voltage [V]"], [4.2, 4.1])
    assert TOKEN not in target.read_text()


def test_dump_falls_back_to_selected_stream_when_full_route_returns_404(tmp_path):
    """Reconstruct a full bundle from selected fields when direct download is absent."""
    selected = b'{"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'
    run = run_payload("succeeded", result_size=len(selected) + 100)
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(status_code=404, json_data={"error": "not_found"}),
        FakeResponse(
            status_code=200,
            body=selected,
            headers={"Content-Type": "application/json"},
            chunks=[selected[:11], selected[11:]],
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    target = tmp_path / "solution.json"

    solution.dump(target)

    assert session.calls[2][2]["params"] is None
    assert session.calls[3][2]["params"] == [
        ("field", "Time [s]"),
        ("field", "Voltage [V]"),
    ]
    assert session.calls[3][2]["headers"]["Accept-Encoding"] == "identity"
    restored = Simulator.restore(target)
    np.testing.assert_allclose(restored["Voltage [V]"], [4.2, 4.1])


def test_dump_reports_when_full_route_fallback_exceeds_field_limit(tmp_path):
    """Report when the fallback cannot request all fields in one selection."""
    fields = [f"Field {index}" for index in range(101)]
    session = FakeSession(
        FakeResponse(
            status_code=202,
            json_data=run_payload("succeeded", fields=fields),
        ),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(status_code=404, json_data={"error": "not_found"}),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    with pytest.raises(DandeliionAPIException) as raised:
        solution.dump(tmp_path / "solution.json")
    assert raised.value.code == "full_result_unavailable"
    assert raised.value.status_code == 404


def test_incomplete_bundle_requires_explicit_pair_to_reconnect(tmp_path):
    """Persist unreachable runs offline and require explicit reconnection credentials."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        requests.ConnectionError("offline"),
        requests.ConnectionError("offline"),
        requests.ConnectionError("offline"),
    )
    simulator = Simulator(API_ROOT, TOKEN, _session=session)
    solution = simulator.submit({}, is_blocking=False)
    target = tmp_path / "queued.json"
    solution.dump(target)
    assert json.loads(target.read_text())["result"] is None

    # Metadata-only restores remain offline until both URL and key are supplied.
    restored = Simulator.restore(target)
    with pytest.raises(DandeliionAPIException, match="offline"):
        _ = restored.status
    with pytest.raises(DandeliionInterfaceException):
        Simulator.restore(target, api_key=TOKEN)


def test_failed_download_preserves_existing_target(tmp_path):
    """Leave an existing target intact after a streamed length mismatch."""
    result = b'{"Solution":{"Time [s]":[0]}}'
    target = tmp_path / "solution.json"
    target.write_text("existing")
    session = FakeSession(
        FakeResponse(
            status_code=202,
            json_data=run_payload("succeeded", result_size=len(result)),
        ),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(
            status_code=200,
            body=result,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(result) + 1),
            },
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="Content-Length"):
        solution.dump(target)
    assert target.read_text() == "existing"
    assert not list(tmp_path.glob(".solution.json.*.tmp"))


def test_restore_rejects_v1_and_corrupt_bundles(tmp_path):
    """Reject legacy restore objects and syntactically invalid JSON bundles."""
    # Client 2.0 intentionally has no migration path for v1 restore files.
    v1 = tmp_path / "v1.json"
    v1.write_text(json.dumps({"Run": {"id": "old"}}))
    with pytest.raises(DandeliionInterfaceException, match="Unsupported v1"):
        Simulator.restore(v1)

    # Corrupt JSON is reported as a bundle error rather than leaking parser errors.
    broken = tmp_path / "broken.json"
    broken.write_text("{")
    with pytest.raises(DandeliionAPIException, match="valid JSON"):
        Simulator.restore(broken)


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("id",), "not-a-uuid", "UUID"),
        (("status",), "success", "status"),
        (("backend",), "local", "backend"),
        (("provider_may_continue",), 0, "provider_may_continue"),
        (("created_at",), None, "created_at"),
        (("provider_started_at",), 1, "provider_started_at"),
        (("portal_validation", "valid"), "yes", "token validation"),
        (("artifacts", "result_size"), -1, "result_size"),
        (("artifacts", "solution_fields"), "not-a-list", "solution field"),
        (("artifacts", "solution_fields"), ["A", "A"], "duplicate"),
        (("artifacts", "expires_at"), 1, "artifact expiry"),
    ],
)
def test_run_schema_validation_edges(path, value, message):
    """Reject invalid values in every security-relevant run metadata field."""
    payload = run_payload()
    target = payload
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(DandeliionAPIException, match=message):
        _validate_run(payload, collection_url=RUNS_URL)


def test_run_schema_rejects_nonobjects_and_wrong_ids():
    """Require object metadata, the requested run ID, and URL context online."""
    with pytest.raises(DandeliionAPIException, match="expected an object"):
        _validate_run([], collection_url=RUNS_URL)
    with pytest.raises(DandeliionAPIException, match="was requested"):
        _validate_run(
            run_payload(),
            collection_url=RUNS_URL,
            expected_id="496a9ac5-a684-4eab-84b2-53626fd57655",
        )
    with pytest.raises(DandeliionAPIException, match="without an API URL"):
        _validate_run(run_payload(), collection_url=None)


@pytest.mark.parametrize(
    ("name", "url", "message"),
    [
        ("self", f"{RUNS_URL}/{RUN_ID}?query=1", "unsafe"),
        ("log", f"{RUNS_URL}/{RUN_ID}/wrong", "unexpected"),
    ],
)
def test_run_url_validation_edges(name, url, message):
    """Reject query-bearing or path-confused resource links from the API."""
    payload = run_payload()
    payload["urls"][name] = url
    with pytest.raises(DandeliionAPIException, match=message):
        _validate_run(payload, collection_url=RUNS_URL)


def test_default_https_port_is_same_origin():
    """Treat an explicit default HTTPS port as the trusted API origin."""
    payload = run_payload()
    payload["urls"] = {name: url.replace(API_ROOT, f"{API_ROOT}:443") for name, url in payload["urls"].items()}
    run = _validate_run(payload, collection_url=RUNS_URL)
    assert run["urls"]["self"] == f"{RUNS_URL}/{RUN_ID}"


def test_http_redirect_cross_origin_and_permanent_errors():
    """Refuse redirects and foreign origins while preserving permanent errors."""
    # Redirects are never followed, even if a server supplies a Location.
    redirect = FakeResponse(status_code=302, headers={"Location": "https://attacker.example"})
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, max_attempts=1, _session=FakeSession(redirect))._request(
            "GET", RUNS_URL, expected_status={200}
        )
    assert raised.value.code == "redirect_refused"
    assert redirect.closed

    # The effective response URL must remain on the configured API origin.
    foreign = FakeResponse(status_code=200, url="https://attacker.example/api/v2/runs")
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(foreign))._request("GET", RUNS_URL, expected_status={200})
    assert raised.value.code == "cross_origin_response"

    # Non-retryable responses retain fallback messages and request identifiers.
    error = FakeResponse(
        status_code=418,
        json_data={"error": "short and stout"},
        reason="Teapot",
        headers={"X-Request-ID": "header-request"},
    )
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(error))._request("GET", RUNS_URL, expected_status={200})
    assert raised.value.status_code == 418
    assert "short and stout" in str(raised.value)
    assert raised.value.message == str(raised.value)
    assert raised.value.request_id == "header-request"


def test_retry_after_is_capped_and_invalid_value_falls_back(monkeypatch):
    """Cap numeric Retry-After delays and ignore invalid server values."""
    sleeps = []
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", sleeps.append)
    session = FakeSession(
        FakeResponse(
            status_code=429,
            json_data={"error": {"code": "limited", "message": "wait"}},
            headers={"Retry-After": "120"},
        ),
        FakeResponse(
            status_code=503,
            json_data={"error": {"code": "unavailable", "message": "wait"}},
            headers={"Retry-After": "tomorrow"},
        ),
        FakeResponse(status_code=200, json_data={}),
    )
    response = Simulator(API_ROOT, TOKEN, _session=session)._request("GET", RUNS_URL, expected_status={200})
    assert response.status_code == 200
    assert sleeps == [60.0, 1.0]
    assert Simulator._retry_after(FakeResponse(headers={"Retry-After": "nan"})) is None


def test_transport_exhaustion_invalid_token_and_offline_submit(monkeypatch):
    """Report exhausted transport retries and reject unusable submitters."""
    # Exhausting all configured transport attempts produces one structured error.
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", lambda _delay: None)
    simulator = Simulator(
        API_ROOT,
        TOKEN,
        max_attempts=2,
        _session=FakeSession(
            requests.Timeout("one"),
            requests.Timeout("two"),
        ),
    )
    with pytest.raises(DandeliionAPIException) as raised:
        simulator._request("GET", RUNS_URL, expected_status={200})
    assert raised.value.code == "transport_error"

    # Submission separately requires a valid token, online transport, and mapping body.
    with pytest.raises(DandeliionInterfaceException, match="64 lowercase"):
        Simulator(API_ROOT, "bad", _session=FakeSession()).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="offline"):
        Simulator(None, None).submit({}, is_blocking=False)
    with pytest.raises(DandeliionInterfaceException, match="dictionary"):
        Simulator(API_ROOT, TOKEN, _session=FakeSession()).submit([], is_blocking=False)


def test_submit_rejects_bad_location_and_can_block(monkeypatch):
    """Validate submission Location headers and honor blocking submission mode."""
    # Accepted submissions cannot redirect run ownership to an untrusted origin.
    bad_location = FakeResponse(
        status_code=202,
        json_data=run_payload(),
        headers={"Location": "https://attacker.example/run"},
    )
    with pytest.raises(DandeliionAPIException, match="Location"):
        Simulator(API_ROOT, TOKEN, _session=FakeSession(bad_location)).submit({}, is_blocking=False)

    # Blocking submission joins the accepted solution without an overall timeout.
    joined = []
    monkeypatch.setattr(
        "dandeliion.client.solution.Solution.join",
        lambda self, timeout=None: joined.append((self.run_id, timeout)),
    )
    Simulator(
        API_ROOT,
        TOKEN,
        _session=FakeSession(FakeResponse(status_code=202, json_data=run_payload())),
    ).submit({})
    assert joined == [(RUN_ID, None)]


def test_refresh_join_and_result_state_edges():
    """Handle offline joins, terminal joins, failures, and expired artifacts."""
    # Non-terminal offline bundles can neither refresh nor wait for completion.
    queued = run_payload("queued")
    offline_solution = Solution(Simulator(None, None), _validate_run(queued, collection_url=None, require_urls=False))
    with pytest.raises(DandeliionAPIException, match="offline"):
        _ = offline_solution.status
    with pytest.raises(DandeliionAPIException, match="Cannot join"):
        offline_solution.join()
    with pytest.raises(DandeliionInterfaceException, match="non-negative"):
        Simulator(API_ROOT, TOKEN)._join(offline_solution, timeout=-1)

    # Joining an already-terminal success is an immediate no-op.
    succeeded = run_payload("succeeded")
    succeeded_solution = Solution(
        Simulator(None, None),
        _validate_run(succeeded, collection_url=None, require_urls=False),
    )
    succeeded_solution.join()

    # Failed runs expose their solver error when results are requested.
    failed = run_payload("failed")
    failed["error_code"] = "solver_failed"
    failed["error_message"] = "solver failed"
    failed_solution = Solution(
        Simulator(None, None),
        _validate_run(failed, collection_url=None, require_urls=False),
    )
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator._ensure_succeeded(failed_solution)
    assert raised.value.code == "solver_failed"

    # Successful metadata is insufficient once retained artifacts are unavailable.
    unavailable = run_payload("succeeded", available=False)
    unavailable_solution = Solution(
        Simulator(None, None),
        _validate_run(unavailable, collection_url=None, require_urls=False),
    )
    with pytest.raises(DandeliionAPIException, match="no longer"):
        Simulator._ensure_succeeded(unavailable_solution)


def test_selected_result_validation_edges():
    """Reject unexpected, omitted, unavailable, and non-array selected fields."""
    # A selected response may not return fields the client did not request.
    unexpected = b'{"Solution":{"Other":[1]}}'
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(status_code=200, body=unexpected),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="unexpected"):
        solution._sim._fetch_fields(solution, ["Voltage [V]"])

    # Every requested field must be present in the streamed response.
    missing = b'{"Solution":{"Time [s]":[0]}}'
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(status_code=200, body=missing),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="omitted"):
        solution._sim._fetch_fields(solution, ["Time [s]", "Voltage [V]"])

    # Empty selections are local no-ops; non-empty offline selections fail clearly.
    assert solution._sim._fetch_fields(solution, []) == {}
    with pytest.raises(DandeliionAPIException, match="not connected"):
        Simulator(None, None)._fetch_fields(solution, ["Time [s]"])

    # Result fields must be numeric JSON arrays rather than scalar values.
    scalar = b'{"Solution":{"Voltage [V]":4.2}}'
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(status_code=200, body=scalar),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="JSON array"):
        solution._sim._fetch_fields(solution, ["Voltage [V]"])


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"offset": True, "next_offset": 0, "eof": True, "text": ""},
        {"offset": 0, "next_offset": -1, "eof": True, "text": ""},
        {"offset": 0, "next_offset": 0, "eof": "yes", "text": ""},
        {"offset": 0, "next_offset": 0, "eof": True, "text": 1},
        {"offset": 0, "next_offset": 0, "eof": False, "text": "duplicate"},
    ],
)
def test_log_validation_edges(payload):
    """Reject malformed incremental log pages and non-progressing content."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("running")),
        FakeResponse(status_code=200, json_data=payload),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException):
        _ = solution.log


def test_log_offset_cancel_and_dump_configuration_edges(tmp_path):
    """Reject mismatched log offsets, offline cancellation, and bad dump paths."""
    # Log pages must begin at the exact byte offset requested by the client.
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("running")),
        FakeResponse(
            status_code=200,
            json_data={"offset": 1, "next_offset": 1, "eof": True, "text": ""},
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException, match="unexpected log offset"):
        _ = solution.log

    # Cancellation is impossible without an explicitly connected API transport.
    with pytest.raises(DandeliionAPIException, match="Cannot cancel"):
        Solution(
            Simulator(None, None), _validate_run(run_payload("running"), collection_url=None, require_urls=False)
        ).cancel()

    # Atomic dumps require an existing destination directory.
    with pytest.raises(DandeliionInterfaceException, match="directory"):
        solution.dump(tmp_path / "missing" / "solution.json")


def test_dump_rejects_bad_result_headers_and_sizes(tmp_path):
    """Reject unsafe result responses without replacing existing bundle files."""
    result = b'{"Solution":{"Time [s]":[0]}}'

    # Validate response metadata before accepting any streamed result bytes.
    cases = [
        FakeResponse(status_code=200, body=result, headers={"Content-Type": "text/plain"}),
        FakeResponse(status_code=200, body=b"", headers={"Content-Type": "application/json"}),
        FakeResponse(
            status_code=200,
            body=result,
            headers={"Content-Type": "application/json", "Content-Length": "bad"},
        ),
    ]
    messages = ["content type", "empty result", "Content-Length"]
    for index, (response, message) in enumerate(zip(cases, messages, strict=True)):
        run = run_payload("succeeded", result_size=None)
        session = FakeSession(
            FakeResponse(status_code=202, json_data=run),
            FakeResponse(
                status_code=200,
                json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
            ),
            response,
        )
        solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
        target = tmp_path / f"result-{index}.json"
        target.write_bytes(b"existing")
        with pytest.raises(DandeliionAPIException, match=message):
            solution.dump(target)
        assert target.read_bytes() == b"existing"

    # Validate the complete streamed JSON shape and advertised field order.
    invalid_results = [
        (b'{"Solution":{"Time [s]":0,"Voltage [V]":[4.2]}}', "not a JSON array"),
        (b'{"Solution":{"Time [s]":[0]}}', "do not match"),
        (b'{"Solution":', "invalid full-result JSON"),
    ]
    for index, (body, message) in enumerate(invalid_results):
        session = FakeSession(
            FakeResponse(
                status_code=202,
                json_data=run_payload("succeeded", result_size=len(body)),
            ),
            FakeResponse(
                status_code=200,
                json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
            ),
            FakeResponse(
                status_code=200,
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                },
            ),
        )
        target = tmp_path / f"invalid-result-{index}.json"
        target.write_bytes(b"existing")
        solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
        with pytest.raises(DandeliionAPIException, match=message):
            solution.dump(target)
        assert target.read_bytes() == b"existing"


def test_offline_bundle_copy_and_bundle_result_validation(tmp_path):
    """Copy completed offline bundles and validate their top-level result value."""
    # A completed restore can be copied byte-for-byte or dumped onto itself.
    result = b'{"Solution":{"Time [s]":[0],"Voltage [V]":[4.2]}}'
    run = run_payload("succeeded", result_size=len(result))
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(
            status_code=200,
            body=result,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(result)),
            },
        ),
    )
    source = tmp_path / "source.json"
    Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False).dump(source)
    restored = Simulator.restore(source)
    copy = tmp_path / "copy.json"
    restored.dump(copy)
    assert copy.read_bytes() == source.read_bytes()
    restored.dump(source)

    # Bundle inspection distinguishes invalid scalar results from missing results.
    scalar = tmp_path / "scalar.json"
    scalar.write_text('{"result":1}')
    with pytest.raises(DandeliionAPIException, match="invalid result"):
        _bundle_has_result(scalar)
    missing = tmp_path / "missing-result.json"
    missing.write_text('{"format":"x"}')
    with pytest.raises(DandeliionAPIException, match="does not contain"):
        _bundle_has_result(missing)


def test_restore_bundle_metadata_validation(tmp_path):
    """Reject malformed client metadata, inconsistent results, and absent files."""
    base = {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": {key: value for key, value in run_payload("queued").items() if key != "urls"},
        "client": {"idempotency_key": "restore-key-001", "log_offset": 0},
        "log": "",
        "result": None,
    }

    # Validate each persisted client-owned metadata field independently.
    cases = [
        ("log", 1, "invalid log"),
        ("client", {"idempotency_key": "short", "log_offset": 0}, "idempotency"),
        ("client", {"idempotency_key": "restore-key-001", "log_offset": True}, "log offset"),
    ]
    for index, (key, value, message) in enumerate(cases):
        payload = deepcopy(base)
        payload[key] = value
        path = tmp_path / f"invalid-{index}.json"
        path.write_text(json.dumps(payload))
        with pytest.raises(DandeliionAPIException, match=message):
            Simulator.restore(path)

    # A local result is valid only for a run persisted in the succeeded state.
    wrong_state = deepcopy(base)
    wrong_state["result"] = {"Solution": {}}
    path = tmp_path / "wrong-state.json"
    path.write_text(json.dumps(wrong_state))
    with pytest.raises(DandeliionAPIException, match="did not succeed"):
        Simulator.restore(path)

    # Missing paths fail as interface errors before bundle parsing begins.
    with pytest.raises(DandeliionInterfaceException, match="does not exist"):
        Simulator.restore(tmp_path / "absent.json")


@pytest.mark.parametrize("value", ["complete", "partial", None, "status-from-a-later-api"])
def test_completion_status_metadata_is_kept(value):
    """Carry the API's completion status into validated run metadata."""
    payload = run_payload("succeeded")
    payload["artifacts"]["completion_status"] = value
    # An unrecognised string is kept as-is: only the type is part of the contract.
    assert _validate_run(payload, collection_url=RUNS_URL)["artifacts"]["completion_status"] == value


def test_completion_status_metadata_edges():
    """Default a missing completion status and reject a non-string one."""
    # Older API deployments and client 2.0.0 bundles do not send the field at all.
    assert _validate_run(run_payload("succeeded"), collection_url=RUNS_URL)["artifacts"]["completion_status"] is None

    for invalid in (1, "", True, ["partial"]):
        payload = run_payload("succeeded")
        payload["artifacts"]["completion_status"] = invalid
        with pytest.raises(DandeliionAPIException, match="completion status"):
            _validate_run(payload, collection_url=RUNS_URL)


def test_partial_completion_status_survives_dump_and_restore(tmp_path):
    """Persist a partial completion status and warn when its fields are read offline."""
    # A real full result carries the model Header alongside Solution.
    result = b'{"Header":{"Completion status":"partial"},"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'
    run = run_payload("succeeded", result_size=len(result))
    run["artifacts"]["completion_status"] = "partial"
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(
            status_code=200,
            body=result,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(result)),
            },
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    assert solution.completion_status == "partial"
    target = tmp_path / "partial.json"

    solution.dump(target)

    # The status travels in the existing run metadata, so the bundle stays version 2.
    payload = json.loads(target.read_text())
    assert payload["format_version"] == 2
    assert payload["run"]["artifacts"]["completion_status"] == "partial"
    restored = Simulator.restore(target)
    assert restored.completion_status == "partial"
    with pytest.warns(DandeliionPartialResultWarning, match="partial result"):
        np.testing.assert_allclose(restored["Voltage [V]"], [4.2, 4.1])


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"Header": {"Completion status": "partial"}, "Solution": {"Time [s]": [0]}}, "partial"),
        ({"Header": {"Completion status": "complete"}, "Solution": {"Time [s]": [0]}}, "complete"),
        ({"Header": {"Completion status": "unexpected"}, "Solution": {"Time [s]": [0]}}, None),
        ({"Header": {"Completion status": 1}, "Solution": {"Time [s]": [0]}}, None),
        ({"Header": {"Title": "legacy model output"}, "Solution": {"Time [s]": [0]}}, None),
        ({"Solution": {"Time [s]": [0]}}, None),
        ({"Solution": {"Time [s]": [0]}, "Header": {"Completion status": "partial"}}, None),
    ],
)
def test_restore_recovers_completion_status_from_saved_header(tmp_path, result, expected):
    """Recover completion status from the result Header of a client 2.0.0 bundle."""
    # Client 2.0.0 wrote no completion status into the bundle's run metadata.
    bundle = {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": {key: value for key, value in run_payload("succeeded").items() if key != "urls"},
        "client": {"idempotency_key": None, "log_offset": 0},
        "log": "",
        "result": result,
    }
    path = tmp_path / "client-2.0.0-bundle.json"
    path.write_text(json.dumps(bundle))

    # Only a recognised value in a Header that precedes Solution is trusted; the
    # scan stops at Solution so a large result is never read just for this.
    assert Simulator.restore(path).completion_status == expected


def test_restore_prefers_completion_status_from_run_metadata(tmp_path):
    """Keep the status recorded in run metadata over the saved result Header."""
    run = {key: value for key, value in run_payload("succeeded").items() if key != "urls"}
    run["artifacts"]["completion_status"] = "complete"
    bundle = {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": run,
        "client": {"idempotency_key": None, "log_offset": 0},
        "log": "",
        "result": {"Header": {"Completion status": "partial"}, "Solution": {"Time [s]": [0]}},
    }
    path = tmp_path / "bundle.json"
    path.write_text(json.dumps(bundle))
    assert Simulator.restore(path).completion_status == "complete"


def unavailable():
    """Return a retryable API error response for outage scenarios."""
    return FakeResponse(
        status_code=503,
        json_data={"error": {"code": "service_unavailable", "message": "try later", "request_id": "request-503"}},
    )


@pytest.fixture
def poll_clock(monkeypatch):
    """Advance a monotonic clock by the actual delays requested by the client."""

    class Clock:
        now = 0.0
        tick = 0.0

        def __init__(self):
            self.sleeps = []

        def monotonic(self):
            self.now += self.tick
            return self.now

        def sleep(self, delay):
            self.sleeps.append(delay)
            self.now += delay

    clock = Clock()
    monkeypatch.setattr("dandeliion.client.simulator.time", clock)
    return clock


def test_join_keeps_polling_through_a_short_outage(poll_clock, caplog):
    """Ride out failed status polls and finish the wait once the API returns."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        # First poll: every attempt fails at the transport level.
        requests.ConnectionError("down"),
        requests.ConnectionError("down"),
        requests.ConnectionError("down"),
        # Second poll: every attempt gets a retryable HTTP status.
        unavailable(),
        unavailable(),
        unavailable(),
        # Third poll: the API is back and the run has finished.
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    with caplog.at_level(logging.WARNING, logger="dandeliion.client.simulator"):
        solution.join()

    assert solution.status == "succeeded"
    # 1.0 is the first poll delay, 0.5 and 1.0 are the per-request retry backoffs,
    # and each failed poll backs the wait off to max_poll_interval (10.0).
    assert poll_clock.sleeps == [1.0, 0.5, 1.0, 10.0, 0.5, 1.0, 10.0]
    # One warning per outage, naming the run but never the token.
    outage_warnings = [record.getMessage() for record in caplog.records if "is failing" in record.getMessage()]
    assert len(outage_warnings) == 1
    assert RUN_ID in outage_warnings[0]
    assert TOKEN not in caplog.text


def test_join_gives_up_once_the_outage_outlasts_the_tolerance(poll_clock):
    """Raise the last poll error, naming the run, when the API stays unreachable."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        *[requests.ConnectionError("down")] * 7,
    )
    request_times = []
    send = session.request

    def timed_request(method, url, **kwargs):
        request_times.append(poll_clock.now)
        return send(method, url, **kwargs)

    session.request = timed_request
    simulator = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=14, _session=session)
    solution = simulator.submit({}, is_blocking=False, idempotency_key="outage-key-0001")

    with pytest.raises(DandeliionAPIException) as raised:
        solution.join()

    assert raised.value.code == "transport_error"
    # The error carries what is needed to reattach to the still-running simulation.
    assert raised.value.run_id == RUN_ID
    assert raised.value.idempotency_key == "outage-key-0001"
    assert poll_clock.now == 15  # First failure at 1 second, followed by 14 seconds of outage.
    # The submission, two polls of three attempts each, and one last look exactly at
    # the deadline: the wait never sleeps up to its limit and gives up unchecked.
    assert request_times == [0.0, 1.0, 1.5, 2.5, 12.5, 13.0, 14.0, 15.0]


def test_outage_tolerance_restarts_after_a_successful_poll(poll_clock):
    """Measure each outage separately instead of adding unrelated failures together."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        *[requests.ConnectionError("down")] * 3,
        FakeResponse(status_code=200, json_data=run_payload("running")),
        *[requests.ConnectionError("down")] * 3,
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
    )
    # Both outages last 11.5 seconds. Only the successful poll between them resets the budget.
    simulator = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=12, _session=session)
    solution = simulator.submit({}, is_blocking=False)

    solution.join()

    assert solution.status == "succeeded"
    assert poll_clock.now == 25


@pytest.mark.parametrize(("status", "code"), [(404, "not_found"), (503, "authorization_unknown")])
def test_join_raises_permanent_poll_errors_immediately(poll_clock, status, code):
    """Do not wait out an error that retrying cannot fix."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(
            status_code=status,
            json_data={"error": {"code": code, "message": "Cannot retry.", "request_id": "request-1"}},
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    with pytest.raises(DandeliionAPIException) as raised:
        solution.join()

    assert raised.value.status_code == status
    assert raised.value.code == code
    assert raised.value.run_id == RUN_ID
    assert len(session.calls) == 2
    assert poll_clock.sleeps == [1]


def test_join_timeout_still_applies_during_an_outage(poll_clock):
    """Let the caller's own wait limit end a join even while polls are failing."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        # The three attempts of the first poll, then the poll that falls due at the timeout.
        *[requests.ConnectionError("down")] * 4,
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    with pytest.raises(DandeliionTimeoutError) as raised:
        solution.join(timeout=5)

    assert raised.value.code == "join_timeout"
    assert raised.value.run_id == RUN_ID
    assert poll_clock.now == 5
    # That last poll is a single attempt: nothing is retried once the timeout has passed.
    assert len(session.calls) == 5


def test_join_looks_once_more_when_the_tolerance_runs_out(poll_clock):
    """Notice a recovery at the outage deadline instead of sleeping up to it and giving up."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload()),
        unavailable(),
        FakeResponse(json_data=run_payload("succeeded")),
    )
    # The tolerance (1 second) is shorter than the delay after a failed poll (10 seconds).
    simulator = Simulator(API_ROOT, TOKEN, max_attempts=1, poll_outage_tolerance=1, _session=session)
    solution = simulator.submit({}, idempotency_key="short-outage-key")

    assert solution.status == "succeeded"
    assert poll_clock.sleeps == [1, 1]
    assert len(session.calls) == 3


def test_join_raises_the_last_failure_when_the_tolerance_runs_out(poll_clock):
    """Give up at the outage deadline with the error of the poll made at that moment."""
    last = FakeResponse(
        status_code=503,
        json_data={"error": {"code": "service_unavailable", "message": "still down", "request_id": "request-last"}},
    )
    session = FakeSession(FakeResponse(status_code=202, json_data=run_payload()), unavailable(), last)
    simulator = Simulator(API_ROOT, TOKEN, max_attempts=1, poll_outage_tolerance=1, _session=session)
    with pytest.raises(DandeliionAPIException) as raised:
        simulator.submit({}, idempotency_key="short-outage-key")

    assert poll_clock.sleeps == [1, 1]
    assert poll_clock.now == 2
    assert len(session.calls) == 3
    assert raised.value.status_code == 503
    # The newest failure is reported, not the one that started the outage.
    assert raised.value.request_id == "request-last"
    assert raised.value.run_id == RUN_ID
    assert raised.value.idempotency_key == "short-outage-key"


def test_join_survives_an_outage_shorter_than_a_small_tolerance(poll_clock):
    """Make a tolerance below max_poll_interval worth more than a delay before the error."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        *[requests.ConnectionError("down")] * 3,
        FakeResponse(json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=5, _session=session)
    solution = simulator.submit({}, is_blocking=False)

    solution.join()

    assert solution.status == "succeeded"
    # The first failure is at 1 second, so the tolerance ends at 6 seconds. The
    # 10-second delay after the failed poll is cut to that moment, and the poll that
    # is then due finds the API back.
    assert poll_clock.sleeps == [1.0, 0.5, 1.0, 3.5]
    assert poll_clock.now == 6


def test_join_makes_the_retry_that_is_due_at_the_timeout(poll_clock):
    """Run a retry whose backoff was cut short by the timeout instead of dropping it."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        requests.ConnectionError("down"),
        FakeResponse(json_data=run_payload("succeeded")),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    # The first attempt fails at 1 second. Its 0.5-second backoff is cut to the 0.25
    # seconds that are left, and the retry then succeeds.
    solution.join(timeout=1.25)

    assert solution.status == "succeeded"
    assert poll_clock.sleeps == [1.0, 0.25]


@pytest.mark.parametrize(("retry_after", "polled_again"), [("60", False), ("2", True)])
def test_join_never_polls_earlier_than_the_server_asked(poll_clock, retry_after, polled_again):
    """Skip the last look only when it would ignore the server's Retry-After."""
    busy = unavailable()
    busy.headers["Retry-After"] = retry_after
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload()),
        busy,
        FakeResponse(json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, max_attempts=1, poll_outage_tolerance=5, _session=session)
    solution = simulator.submit({}, is_blocking=False)
    if polled_again:
        # The server's 2 seconds have long passed when the tolerance runs out.
        solution.join()
        assert solution.status == "succeeded"
    else:
        with pytest.raises(DandeliionAPIException) as raised:
            solution.join()
        assert raised.value.status_code == 503
        assert raised.value.retry_after == 60
    # Either way the wait sleeps to the end of the 5-second tolerance, not beyond it.
    assert poll_clock.sleeps == [1, 5]
    assert len(session.calls) == (3 if polled_again else 2)


@pytest.mark.parametrize("max_attempts", [1, 3], ids=["next-poll", "within-poll"])
@pytest.mark.parametrize("retry_after", [5, 6])
def test_join_compares_retry_after_and_tolerance_from_the_same_failure(poll_clock, max_attempts, retry_after):
    """Allow a retry exactly at the outage deadline despite time spent handling the failure."""
    # Advance between clock reads so the remaining budget has shrunk by the time
    # the client starts sleeping. Retry-After runs from the failure, too.
    poll_clock.tick = 0.001
    busy = unavailable()
    busy.headers["Retry-After"] = str(retry_after)
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload()),
        busy,
        FakeResponse(json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, max_attempts=max_attempts, poll_outage_tolerance=5, _session=session)
    solution = simulator.submit({}, is_blocking=False)

    if retry_after == 5:
        solution.join()
        assert solution.status == "succeeded"
        assert len(session.calls) == 3
    else:
        with pytest.raises(DandeliionAPIException) as raised:
            solution.join()
        assert raised.value.status_code == 503
        assert len(session.calls) == 2
    # The initial poll takes one second. Both paths then wait the full five
    # seconds from the failure, allowing for a few clock ticks of overhead.
    assert 6 <= poll_clock.now < 6.01


def test_join_respects_retry_after_on_last_attempt(poll_clock):
    """Carry the server's minimum delay from one exhausted poll to the next."""
    busy = unavailable()
    busy.headers["Retry-After"] = "60"
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload()),
        busy,
        FakeResponse(json_data=run_payload("succeeded")),
    )
    solution = Simulator(API_ROOT, TOKEN, max_attempts=1, _session=session).submit({})
    assert solution.status == "succeeded"
    assert poll_clock.sleeps == [1, 60]


@pytest.mark.parametrize(
    ("timeout", "expected_time", "code"),
    [(3, 3, "join_timeout"), (5, 5, "join_timeout"), (6, 5, "service_unavailable")],
)
def test_join_bounds_retries_within_a_poll(poll_clock, timeout, expected_time, code):
    """Stop an inner Retry-After delay at whichever deadline comes first."""
    busy = unavailable()
    busy.headers["Retry-After"] = "60"
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload()),
        busy,
        FakeResponse(json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=4, _session=session)
    solution = simulator.submit({}, is_blocking=False)
    with pytest.raises(DandeliionAPIException) as raised:
        solution.join(timeout=timeout)
    assert raised.value.code == code
    assert busy.closed
    assert poll_clock.now == expected_time
    assert len(session.calls) == 2
    # The read timeout is cut to the time the wait has left, but never below the
    # connect timeout, so the poll can still complete.
    assert session.calls[1][2]["timeout"] == (3.05, max(timeout - 1, 3.05))


@pytest.mark.parametrize(("status", "answer"), [(200, "succeeded"), (200, "running"), (404, None)])
def test_join_uses_an_answer_that_arrives_after_the_timeout(poll_clock, status, answer):
    """Keep a slow answer: the caller needs the newest state or the permanent error."""

    class SlowSession(FakeSession):
        def request(self, method, url, **kwargs):
            if method == "GET":
                poll_clock.now += 3
            return super().request(method, url, **kwargs)

    late = FakeResponse(status_code=status, json_data=run_payload(answer) if answer else {})
    session = SlowSession(FakeResponse(status_code=202, json_data=run_payload()), late)
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)
    if answer == "succeeded":
        # The run has finished, so reporting a timeout instead would be wrong.
        solution.join(timeout=2)
    elif answer == "running":
        with pytest.raises(DandeliionTimeoutError):
            solution.join(timeout=2)
    else:
        # A permanent error is not hidden behind a timeout that invites a retry.
        with pytest.raises(DandeliionAPIException) as raised:
            solution.join(timeout=2)
        assert not isinstance(raised.value, DandeliionTimeoutError)
        assert raised.value.status_code == 404
    assert late.closed
    assert solution._run["status"] == (answer or "queued")
    assert len(session.calls) == 2


def test_blocking_submit_error_names_the_accepted_run():
    """Keep the handle to an accepted run when a blocking submission cannot be polled."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(
            status_code=404,
            json_data={"error": {"code": "not_found", "message": "Run not found.", "request_id": "request-404"}},
        ),
    )
    simulator = Simulator(API_ROOT, TOKEN, poll_interval=0.001, max_poll_interval=0.001, _session=session)

    # Without the run ID on the error, the only handle to the accepted (and charged)
    # run would be lost here, because submit() never returns the solution.
    with pytest.raises(DandeliionAPIException) as raised:
        simulator.submit({})

    assert raised.value.run_id == RUN_ID
    assert len(raised.value.idempotency_key) == 36


def test_poll_outage_tolerance_is_validated_and_can_be_disabled(monkeypatch):
    """Validate the outage tolerance and keep zero as the fail-fast setting."""
    assert Simulator(API_ROOT, TOKEN).poll_outage_tolerance == 300.0
    for invalid in (-1, float("inf"), float("nan"), True, "5", None):
        with pytest.raises(DandeliionInterfaceException, match="poll_outage_tolerance"):
            Simulator(API_ROOT, TOKEN, poll_outage_tolerance=invalid)

    # Zero restores the client 2.0 behaviour: the first failed poll ends the wait.
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        *[requests.ConnectionError("down")] * 3,
    )
    solution = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=0, _session=session).submit({}, is_blocking=False)
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", lambda _delay: None)
    with pytest.raises(DandeliionAPIException) as raised:
        solution.join()
    assert raised.value.code == "transport_error"
    assert len(session.calls) == 4


def test_api_errors_for_a_run_carry_its_identifiers():
    """Attach the run ID and idempotency key to errors from every run operation."""
    gone = {"error": {"code": "gone", "message": "Run artifacts have expired.", "request_id": "request-410"}}
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded")),
        FakeResponse(status_code=410, json_data=gone),
        FakeResponse(status_code=410, json_data=gone),
        FakeResponse(
            status_code=409,
            json_data={"error": {"code": "run_not_cancellable", "message": "finished", "request_id": "request-409"}},
        ),
    )
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit(
        {},
        is_blocking=False,
        idempotency_key="context-key-01",
    )

    # Log read, selected-result read and cancellation, in that order.
    for operation in (lambda: solution.log, lambda: solution["Voltage [V]"], solution.cancel):
        with pytest.raises(DandeliionAPIException) as raised:
            operation()
        assert raised.value.run_id == RUN_ID
        assert raised.value.idempotency_key == "context-key-01"
        # The API's own request ID is kept alongside the added context.
        assert raised.value.request_id in {"request-410", "request-409"}


def test_accepted_submission_errors_keep_the_idempotency_key():
    """Keep the key and run ID when an accepted submission's response is unusable."""
    # A valid run UUID inside otherwise unusable metadata: both identifiers survive,
    # including a key the client generated itself.
    payload = run_payload()
    payload["backend"] = "batch"
    with pytest.raises(DandeliionAPIException, match="unsupported backend") as raised:
        Simulator(
            API_ROOT,
            TOKEN,
            _session=FakeSession(FakeResponse(status_code=202, json_data=payload)),
        ).submit({}, is_blocking=False)
    assert len(raised.value.idempotency_key) == 36
    assert raised.value.run_id == RUN_ID

    # No usable run ID in the body: the key alone still lets the caller replay.
    for body in (b"not json", b"[]", b'{"id": 5}', b'{"id": "not-a-uuid"}'):
        with pytest.raises(DandeliionAPIException) as raised:
            Simulator(
                API_ROOT,
                TOKEN,
                _session=FakeSession(FakeResponse(status_code=202, body=body)),
            ).submit({}, is_blocking=False, idempotency_key="accepted-key-01")
        assert raised.value.idempotency_key == "accepted-key-01"
        assert raised.value.run_id is None


SECOND_RUN_ID = "496a9ac5-a684-4eab-84b2-53626fd57655"


def other_run_payload(run_id, status="succeeded"):
    """Build a complete run payload, links included, for a different run ID."""
    return json.loads(json.dumps(run_payload(status)).replace(RUN_ID, run_id))


def list_page(runs, next_link=None):
    """Return a run-list response in the API's cursor-pagination shape."""
    return FakeResponse(status_code=200, json_data={"next": next_link, "previous": None, "results": runs})


def test_list_runs_follows_cursor_pagination():
    """Page through the token's runs using only the cursor from each next link."""
    third_run_id = "0b3f6f0e-6f0b-4d5e-9d57-3f1c2a9f4a10"
    session = FakeSession(
        # The API sends an absolute, URL-encoded next link...
        list_page([run_payload("succeeded")], next_link=f"{RUNS_URL}?cursor=cD0yMDI2%3D"),
        # ...and a relative one is resolved against the configured origin.
        list_page([other_run_payload(SECOND_RUN_ID, "queued")], next_link="/api/v2/runs?cursor=page-3"),
        list_page([other_run_payload(third_run_id, "failed")]),
    )
    simulator = Simulator(API_ROOT, TOKEN, _session=session)

    iterator = simulator.list_runs()
    # Pages are fetched lazily, as the iterator is consumed.
    assert not session.calls
    runs = list(iterator)

    assert [run.run_id for run in runs] == [RUN_ID, SECOND_RUN_ID, third_run_id]
    # The API does not return idempotency keys, so listed runs have none.
    assert [run.idempotency_key for run in runs] == [None, None, None]
    # Every page comes from the trusted collection URL; only the decoded cursor is reused.
    assert [call[0:2] for call in session.calls] == [("GET", RUNS_URL)] * 3
    assert session.calls[0][2]["params"] is None
    assert session.calls[1][2]["params"] == [("cursor", "cD0yMDI2=")]
    assert session.calls[2][2]["params"] == [("cursor", "page-3")]
    assert session.calls[1][2]["headers"]["Authorization"] == f"Token {TOKEN}"
    # Listed runs are ordinary solutions; describing one needs no further request.
    assert repr(runs[0]) == f"Solution(run_id='{RUN_ID}', status='succeeded')"
    assert len(session.calls) == 3


def test_list_runs_limit_and_empty_list():
    """Stop at the requested number of runs and handle a token without runs."""
    session = FakeSession(
        list_page(
            [run_payload("succeeded"), other_run_payload(SECOND_RUN_ID)],
            next_link=f"{RUNS_URL}?cursor=next-page",
        )
    )
    runs = list(Simulator(API_ROOT, TOKEN, _session=session).list_runs(limit=1))
    assert [run.run_id for run in runs] == [RUN_ID]
    # The limit was reached on the first page, so the next page is never requested.
    assert len(session.calls) == 1

    assert list(Simulator(API_ROOT, TOKEN, _session=FakeSession(list_page([]))).list_runs()) == []


@pytest.mark.parametrize(
    ("next_link", "message"),
    [
        ("https://attacker.example/api/v2/runs?cursor=abc", "cross-origin"),
        (f"{API_ROOT}/api/v2/other?cursor=abc", "unexpected pagination"),
        ("https://user:pass@api.example/api/v2/runs?cursor=abc", "unsafe"),
        (RUNS_URL, "exactly one cursor"),
        (f"{RUNS_URL}?cursor=a&cursor=b", "exactly one cursor"),
        (f"{RUNS_URL}?cursor=", "exactly one cursor"),
        (5, "next"),
    ],
)
def test_list_runs_rejects_untrusted_pagination_links(next_link, message):
    """Refuse a next link that leaves the configured origin, path or cursor contract."""
    session = FakeSession(list_page([run_payload("succeeded")], next_link=next_link))
    iterator = Simulator(API_ROOT, TOKEN, _session=session).list_runs()
    # The first page is valid; the problem only appears when the next one is needed.
    assert next(iterator).run_id == RUN_ID
    with pytest.raises(DandeliionAPIException, match=message):
        next(iterator)
    # The token was never sent to the rejected link.
    assert len(session.calls) == 1


def test_list_runs_rejects_repeating_cursors_and_malformed_pages():
    """Stop on a pagination loop and on list responses that are not a run list."""
    looping = FakeSession(
        list_page([run_payload("succeeded")], next_link=f"{RUNS_URL}?cursor=same"),
        list_page([other_run_payload(SECOND_RUN_ID)], next_link=f"{RUNS_URL}?cursor=same"),
    )
    with pytest.raises(DandeliionAPIException, match="repeating"):
        list(Simulator(API_ROOT, TOKEN, _session=looping).list_runs())
    assert len(looping.calls) == 2

    # Each malformed page shape is reported as an API error, not a raw parser error.
    invalid_run = run_payload("succeeded")
    invalid_run["status"] = "success"
    cases = [
        (FakeResponse(status_code=200, body=b"not json"), "invalid run list JSON"),
        (FakeResponse(status_code=200, json_data=["not", "an", "object"]), "run list"),
        (FakeResponse(status_code=200, json_data={"next": None, "results": "none"}), "invalid run list"),
        (list_page([invalid_run]), "unsupported run status"),
    ]
    for response, message in cases:
        with pytest.raises(DandeliionAPIException, match=message):
            list(Simulator(API_ROOT, TOKEN, _session=FakeSession(response)).list_runs())


def test_list_runs_validates_arguments_before_iterating():
    """Reject a bad limit or an offline simulator at the call, not on first use."""
    simulator = Simulator(API_ROOT, TOKEN, _session=FakeSession())
    for invalid in (0, -1, True, 1.5, "10"):
        with pytest.raises(DandeliionInterfaceException, match="limit"):
            simulator.list_runs(limit=invalid)
    with pytest.raises(DandeliionAPIException, match="offline"):
        Simulator(None, None).list_runs()


def test_attach_returns_a_live_solution_for_an_existing_run():
    """Attach to a run by ID and use the result like a submitted solution."""
    session = FakeSession(
        FakeResponse(status_code=200, json_data=run_payload("running")),
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, _session=session)

    # The ID is canonicalised locally, so letter case does not matter.
    solution = simulator.attach(RUN_ID.upper())

    assert solution.run_id == RUN_ID
    assert solution.idempotency_key is None
    assert session.calls[0][0:2] == ("GET", f"{RUNS_URL}/{RUN_ID}")
    # The attached solution is live: reading its status refreshes the unfinished run.
    assert solution.status == "succeeded"
    assert session.calls[1][0:2] == ("GET", f"{RUNS_URL}/{RUN_ID}")
    # A uuid.UUID object is accepted as well as a string.
    assert simulator.attach(uuid.UUID(RUN_ID)).run_id == RUN_ID


def test_attach_rejects_bad_ids_and_reports_the_run_on_errors():
    """Validate the run ID locally and name the run when the API cannot return it."""
    session = FakeSession()
    simulator = Simulator(API_ROOT, TOKEN, _session=session)
    for invalid in ("not-a-uuid", "", None, 5):
        with pytest.raises(DandeliionInterfaceException, match="run UUID"):
            simulator.attach(invalid)
    # Nothing was sent for an ID that is not a UUID.
    assert not session.calls
    with pytest.raises(DandeliionAPIException, match="offline"):
        Simulator(None, None).attach(RUN_ID)

    # Unknown runs and runs owned by another token both come back as 404.
    not_found = FakeResponse(
        status_code=404,
        json_data={"error": {"code": "not_found", "message": "Run not found.", "request_id": "request-404"}},
    )
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(not_found)).attach(RUN_ID)
    assert raised.value.status_code == 404
    assert raised.value.run_id == RUN_ID

    # A response describing a different run is never accepted in its place.
    wrong_run = FakeResponse(status_code=200, json_data=other_run_payload(SECOND_RUN_ID))
    with pytest.raises(DandeliionAPIException, match="was requested") as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(wrong_run)).attach(RUN_ID)
    assert raised.value.run_id == RUN_ID

    with pytest.raises(DandeliionAPIException, match="invalid run JSON") as raised:
        Simulator(
            API_ROOT,
            TOKEN,
            _session=FakeSession(FakeResponse(status_code=200, body=b"not json")),
        ).attach(RUN_ID)
    assert raised.value.run_id == RUN_ID


def test_lost_blocking_submission_can_be_reattached(monkeypatch):
    """Recover an accepted run from the error raised by a failed blocking submission."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        # The wait fails for longer than this simulator tolerates...
        *[requests.ConnectionError("down")] * 3,
        # ...but the run is still there when the caller reattaches and waits again.
        FakeResponse(status_code=200, json_data=run_payload("running")),
        FakeResponse(status_code=200, json_data=run_payload("succeeded")),
    )
    simulator = Simulator(API_ROOT, TOKEN, poll_outage_tolerance=0, _session=session)
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", lambda _delay: None)

    with pytest.raises(DandeliionAPIException) as raised:
        simulator.submit({})

    solution = simulator.attach(raised.value.run_id)
    solution.join()
    assert solution.status == "succeeded"
    # One submission only: recovering the run did not resubmit or consume another use.
    assert [call[0] for call in session.calls].count("POST") == 1


def test_restored_complete_bundle_is_copied_even_when_online(tmp_path):
    """Re-save a restored complete bundle locally instead of downloading it again."""
    result = b'{"Solution":{"Time [s]":[0],"Voltage [V]":[4.2]}}'
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("succeeded", result_size=len(result))),
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(
            status_code=200,
            body=result,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(result)),
            },
        ),
    )
    source = tmp_path / "source.json"
    Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False).dump(source)

    # Restoring with credentials makes the solution online, which used to force a
    # fresh download. An empty fake session fails on any request at all.
    restored = Simulator.restore(source, api_key=TOKEN, api_url=API_ROOT)
    offline_probe = FakeSession()
    restored._sim._session = offline_probe
    copy = tmp_path / "copy.json"

    restored.dump(copy)

    assert copy.read_bytes() == source.read_bytes()
    assert not offline_probe.calls


def error_detail_repr(*details):
    """Build the message API 2.0.x sends for validation failures: a repr of DRF details."""
    return "[" + ", ".join(f"ErrorDetail(string={text!r}, code={code!r})" for text, code in details) + "]"


@pytest.mark.parametrize(
    ("error", "code", "text"),
    [
        # The shape API 2.0.x really sends for a rejected submission body.
        (
            {
                "code": ["invalid_parameters"],
                "message": error_detail_repr(
                    ("Parameterisation.User-defined must be a JSON object.", "invalid_parameters")
                ),
            },
            "invalid_parameters",
            "Parameterisation.User-defined must be a JSON object.",
        ),
        # Python switches the repr to double quotes when the text has an apostrophe...
        (
            {"code": ["invalid"], "message": error_detail_repr(("The token's value is wrong.", "invalid"))},
            "invalid",
            "The token's value is wrong.",
        ),
        # ...and escapes when it has both kinds of quote, or a backslash.
        (
            {"code": ["invalid"], "message": error_detail_repr(('It\'s a "quoted" \\ value.', "invalid"))},
            "invalid",
            'It\'s a "quoted" \\ value.',
        ),
        # Several details are joined in order; the first code is kept.
        (
            {"code": ["first", "second"], "message": error_detail_repr(("One.", "first"), ("Two.", "second"))},
            "first",
            "One.; Two.",
        ),
        # A well-formed envelope passes through untouched.
        (
            {"code": "idempotency_conflict", "message": "Key already used."},
            "idempotency_conflict",
            "Key already used.",
        ),
        # Unusable code values still fall back to the generic code.
        ({"code": [], "message": "plain"}, "request_failed", "plain"),
        ({"code": [5], "message": "plain"}, "request_failed", "plain"),
        ({"code": [""], "message": "plain"}, "request_failed", "plain"),
    ],
)
def test_validation_error_envelopes_are_made_readable(error, code, text):
    """Recover the code and text from the API's list-and-repr validation error body."""
    response = FakeResponse(status_code=400, json_data={"error": {**error, "request_id": "request-400"}})
    with pytest.raises(DandeliionAPIException) as raised:
        Simulator(API_ROOT, TOKEN, _session=FakeSession(response))._request("GET", RUNS_URL, expected_status={200})
    assert raised.value.code == code
    assert str(raised.value) == f"DandeLiion API request failed (400, {code}): {text}"
    assert raised.value.request_id == "request-400"


def test_restore_names_unsupported_bundle_versions(tmp_path):
    """Tell a client bundle of another version apart from a legacy v1 restore file."""
    newer = tmp_path / "version-3.json"
    newer.write_text(json.dumps({"format": "dandeliion-client-solution", "format_version": 3}))
    with pytest.raises(DandeliionInterfaceException, match="bundle version 3"):
        Simulator.restore(newer)

    # A file without the client bundle marker is still reported as a v1 restore file.
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({"format_version": 2, "Run": {"id": "old"}}))
    with pytest.raises(DandeliionInterfaceException, match="Unsupported v1"):
        Simulator.restore(legacy)


INVALID_FIELD_ARRAYS = {
    "null": [None],
    "boolean": [1, True],
    "string": [["4.2"]],
    "object": [{"value": 4.2}],
    "oversized_integer": [10**315],
    "ragged_rows": [[1], [2, 3]],
    "ragged_planes": [[[1], [2]], [[3]]],
    "unequal_depth": [[1], [[2]]],
    "mixed_scalar_first": [1, [2]],
    "mixed_array_first": [[1], 2],
    "uneven_empty": [[], [1]],
}


@pytest.mark.parametrize(
    "damage",
    [
        "different_run",
        "wrong_version",
        "wrong_catalog",
        "changed_completion",
        "invalid_log",
        "missing_solution",
        "wrong_fields",
        "scalar",
        "truncated",
        *INVALID_FIELD_ARRAYS,
    ],
)
def test_restored_bundle_copy_rejects_changed_source(tmp_path, damage):
    """Keep a good destination intact if an offline backing file was replaced or damaged."""
    source = tmp_path / "latest.json"
    target = tmp_path / "backup.json"
    bundle = {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": {key: value for key, value in run_payload("succeeded").items() if key != "urls"},
        "client": {"idempotency_key": "restore-key-001", "log_offset": 0},
        "log": "",
        "result": {"Solution": {"Time [s]": [0], "Voltage [V]": [4.2]}},
    }
    original = json.dumps(bundle).encode()
    source.write_bytes(original)
    target.write_bytes(original)
    # Restored without credentials there is no other copy of the result, so a
    # changed backing file can only be reported.
    restored = Simulator.restore(source)
    session = FakeSession()
    restored._sim._session = session

    if damage == "different_run":
        bundle["run"]["id"] = str(uuid.uuid4())
    elif damage == "wrong_version":
        bundle["format_version"] = 3
    elif damage == "wrong_catalog":
        bundle["run"]["artifacts"]["solution_fields"] = ["Time [s]"]
    elif damage == "changed_completion":
        bundle["run"]["artifacts"]["completion_status"] = "partial"
    elif damage == "invalid_log":
        bundle["log"] = None
    elif damage == "missing_solution":
        bundle["result"] = {}
    elif damage == "wrong_fields":
        del bundle["result"]["Solution"]["Voltage [V]"]
    elif damage == "scalar":
        bundle["result"]["Solution"]["Time [s]"] = 0
    elif damage in INVALID_FIELD_ARRAYS:
        bundle["result"]["Solution"]["Voltage [V]"] = INVALID_FIELD_ARRAYS[damage]
    changed = json.dumps(bundle).encode()
    if damage == "truncated":
        changed = changed[:-1]
    source.write_bytes(changed)

    # Validate even a dump onto the backing path itself, without rewriting it.
    for destination in (target, source):
        with pytest.raises(DandeliionAPIException) as raised:
            restored.dump(destination)
        assert raised.value.run_id == RUN_ID
        assert raised.value.idempotency_key == "restore-key-001"
        assert target.read_bytes() == original
        assert source.read_bytes() == changed
        assert set(tmp_path.iterdir()) == {source, target}
    assert not session.calls


@pytest.mark.parametrize("online", [False, True])
def test_restored_solution_does_not_read_another_runs_bundle(tmp_path, online):
    """Raise instead of returning another run's data when the bundle path is reused."""
    path = tmp_path / "latest.json"
    bundle = {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": {key: value for key, value in run_payload("succeeded").items() if key != "urls"},
        "client": {"idempotency_key": "restore-key-001", "log_offset": 0},
        "log": "",
        "result": {"Solution": {"Time [s]": [0], "Voltage [V]": [4.2]}},
    }
    path.write_text(json.dumps(bundle))
    credentials = {"api_url": API_ROOT, "api_key": TOKEN} if online else {}
    restored = Simulator.restore(path, **credentials)
    session = FakeSession()
    restored._sim._session = session
    # Fields are read on demand: this one is parsed from the file now and cached.
    assert restored["Time [s]"].tolist() == [0]

    # The next run is saved under the same file name while the solution is in use.
    other = deepcopy(bundle)
    other["run"]["id"] = str(uuid.uuid4())
    other["result"]["Solution"]["Voltage [V]"] = [3.0]
    path.write_text(json.dumps(other))

    with pytest.raises(DandeliionAPIException, match="no longer holds this run") as raised:
        _ = restored["Voltage [V]"]
    assert raised.value.run_id == RUN_ID
    assert raised.value.idempotency_key == "restore-key-001"
    # The data already in memory is untouched, and nothing is fetched to replace the file.
    assert restored["Time [s]"].tolist() == [0]
    assert not session.calls

    # Restoring again gives a solution for the run that the file holds now.
    replaced = Simulator.restore(path)
    assert replaced.run_id == other["run"]["id"]
    assert replaced["Voltage [V]"].tolist() == [3.0]


RESTORED_RESULT = {"Solution": {"Time [s]": [0], "Voltage [V]": [4.2]}}


def restored_bundle():
    """Return a complete bundle for RUN_ID as restore() expects it."""
    return {
        "format": "dandeliion-client-solution",
        "format_version": 2,
        "run": {key: value for key, value in run_payload("succeeded").items() if key != "urls"},
        "client": {"idempotency_key": "restore-key-001", "log_offset": 0},
        "log": "",
        "result": deepcopy(RESTORED_RESULT),
    }


def result_download(*, result=None):
    """Return the API responses for one log refresh and one full-result download."""
    return (
        FakeResponse(
            status_code=200,
            json_data={"offset": 0, "next_offset": 0, "eof": True, "text": ""},
        ),
        FakeResponse(
            status_code=200,
            json_data=RESTORED_RESULT if result is None else result,
            headers={"Content-Type": "application/json"},
        ),
    )


@pytest.mark.parametrize("damage", INVALID_FIELD_ARRAYS)
def test_dump_rejects_invalid_downloaded_arrays(tmp_path, damage):
    """Leave the old bundle intact if a fresh download contains an unusable field."""
    target = tmp_path / "backup.json"
    original = json.dumps(restored_bundle()).encode()
    target.write_bytes(original)
    result = deepcopy(RESTORED_RESULT)
    result["Solution"]["Voltage [V]"] = INVALID_FIELD_ARRAYS[damage]
    accepted = FakeResponse(status_code=202, json_data=run_payload("succeeded"))
    session = FakeSession(accepted, *result_download(result=result))
    solution = Simulator(API_ROOT, TOKEN, _session=session).submit({}, is_blocking=False)

    with pytest.raises(DandeliionAPIException) as raised:
        solution.dump(target)
    assert raised.value.run_id == RUN_ID
    assert not session.events
    assert target.read_bytes() == original
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("shape", [(0,), (2, 0), (3,), (2, 3), (2, 3, 4), (2, 1, 3, 4)])
def test_dump_preserves_rectangular_result_arrays(tmp_path, shape):
    """Accept empty arrays and numeric fields with multiple dimensions."""
    values = np.arange(np.prod(shape)).reshape(shape) / 10
    bundle = restored_bundle()
    bundle["result"]["Solution"]["Voltage [V]"] = values.tolist()
    source = tmp_path / "source.json"
    source.write_text(json.dumps(bundle))
    target = tmp_path / "backup.json"

    Simulator.restore(source).dump(target)

    assert target.read_bytes() == source.read_bytes()
    np.testing.assert_array_equal(Simulator.restore(target)["Voltage [V]"], values)


def spoil(source, damage):
    """Make a restored solution's backing file unusable and return its new bytes."""
    if damage == "deleted":
        source.unlink()
        return None
    other = restored_bundle()
    if damage == "different_run":
        other["run"]["id"] = str(uuid.uuid4())
        other["result"]["Solution"]["Voltage [V]"] = [3.0]
    elif damage in INVALID_FIELD_ARRAYS:
        other["result"]["Solution"]["Voltage [V]"] = INVALID_FIELD_ARRAYS[damage]
    changed = json.dumps(other).encode()
    if damage == "truncated":
        changed = changed[:-1]
    source.write_bytes(changed)
    return changed


@pytest.mark.parametrize("damage", ["deleted", "different_run", "truncated", "null", "ragged_rows"])
@pytest.mark.parametrize("onto_source", [False, True])
def test_online_restored_dump_downloads_again_when_the_bundle_is_unusable(tmp_path, caplog, damage, onto_source):
    """Save an online restored solution from the API once its local bundle is lost."""
    source = tmp_path / "latest.json"
    target = tmp_path / "backup.json"
    source.write_text(json.dumps(restored_bundle()))
    restored = Simulator.restore(source, api_url=API_ROOT, api_key=TOKEN)
    changed = spoil(source, damage)
    session = FakeSession(*result_download())
    restored._sim._session = session
    destination = source if onto_source else target

    # Client 2.0 saved this solution from the API. A lost local copy must not
    # turn that into a failure while the API can still serve the result.
    with caplog.at_level(logging.WARNING, logger="dandeliion.client.simulator"):
        restored.dump(destination)

    base = f"{RUNS_URL}/{RUN_ID}"
    assert [(method, url) for method, url, _ in session.calls] == [("GET", f"{base}/log"), ("GET", f"{base}/result")]
    # The new bundle holds this run's data, not what the backing file held.
    saved = Simulator.restore(destination)
    assert saved.run_id == RUN_ID
    assert saved["Voltage [V]"].tolist() == [4.2]
    if not onto_source and changed is not None:
        assert source.read_bytes() == changed
    assert not list(tmp_path.glob(".*.tmp"))
    # The fallback is announced, naming the run but neither the token nor a path.
    fallback_warnings = [record.getMessage() for record in caplog.records if "downloading" in record.getMessage()]
    assert len(fallback_warnings) == 1
    assert RUN_ID in fallback_warnings[0]
    assert TOKEN not in caplog.text
    assert str(tmp_path) not in caplog.text


def test_online_restored_dump_keeps_the_destination_when_the_download_fails(tmp_path):
    """Leave the destination alone when neither the local bundle nor the API gives the result."""
    source = tmp_path / "latest.json"
    target = tmp_path / "backup.json"
    original = json.dumps(restored_bundle()).encode()
    source.write_bytes(original)
    target.write_bytes(original)
    restored = Simulator.restore(source, api_url=API_ROOT, api_key=TOKEN)
    changed = spoil(source, "different_run")
    log_page, _ = result_download()
    session = FakeSession(
        log_page,
        # The API no longer serves the result either (a permanent refusal).
        FakeResponse(
            status_code=403,
            json_data={"error": {"code": "permission_denied", "message": "Not allowed."}},
        ),
    )
    restored._sim._session = session

    with pytest.raises(DandeliionAPIException) as raised:
        restored.dump(target)

    # The API's answer is the error, labelled with the run it concerns.
    assert raised.value.status_code == 403
    assert raised.value.run_id == RUN_ID
    assert target.read_bytes() == original
    assert source.read_bytes() == changed
    assert set(tmp_path.iterdir()) == {source, target}


@pytest.mark.parametrize("onto_source", [False, True])
def test_offline_restored_dump_reports_a_missing_bundle(tmp_path, onto_source):
    """Report a deleted backing file as a client error that names the run."""
    source = tmp_path / "latest.json"
    target = tmp_path / "backup.json"
    source.write_text(json.dumps(restored_bundle()))
    restored = Simulator.restore(source)
    source.unlink()

    # Without credentials the result cannot be fetched again, so this stays an
    # error, raised as the client's own exception type like other bundle faults.
    with pytest.raises(DandeliionAPIException) as raised:
        restored.dump(source if onto_source else target)

    assert raised.value.run_id == RUN_ID
    assert raised.value.idempotency_key == "restore-key-001"
    if not onto_source:
        assert "can no longer be read" in str(raised.value)
        assert isinstance(raised.value.__cause__, FileNotFoundError)
    assert not list(tmp_path.iterdir())


def test_restored_dump_does_not_download_when_the_destination_cannot_be_written(tmp_path, monkeypatch):
    """Do not mistake a failed save for a lost bundle and start a download."""
    source = tmp_path / "latest.json"
    original = json.dumps(restored_bundle()).encode()
    source.write_bytes(original)
    restored = Simulator.restore(source, api_url=API_ROOT, api_key=TOKEN)
    session = FakeSession()
    restored._sim._session = session

    def refuse(*args, **kwargs):
        raise PermissionError("read-only destination")

    monkeypatch.setattr("dandeliion.client.simulator.tempfile.NamedTemporaryFile", refuse)

    # The backing file is fine, so the API would give nothing the copy lacks.
    with pytest.raises(PermissionError):
        restored.dump(tmp_path / "backup.json")

    assert not session.calls
    assert source.read_bytes() == original
