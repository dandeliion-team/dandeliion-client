# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import json
import warnings
from datetime import datetime, timezone
from unittest import mock

import numpy as np
import pytest
from dandeliion.client import DandeliionAPIException, DandeliionPartialResultWarning
from dandeliion.client.solution import InterpolatedArray, Solution

RUN_ID = "7ad965d1-7c66-47eb-b095-25a2c4c52f0f"


def run(status="succeeded", fields=None):
    """Return representative validated run metadata for solution tests."""
    return {
        "id": RUN_ID,
        "status": status,
        "backend": "lambda",
        "error_code": "",
        "error_message": "",
        "portal_validation": {
            "valid": True,
            "status": "valid",
            "expires_at": "2027-01-01T00:00:00Z",
            "uses_remaining": 2,
            "error": None,
        },
        "artifacts": {
            "available": status == "succeeded",
            "result_size": 1,
            "solution_fields": fields or ["Time [s]", "Voltage [V]"],
            "expires_at": None,
            "purged_at": None,
        },
        "urls": {
            "self": "self",
            "result": "result",
            "log": "log",
            "cancel": "cancel",
        },
    }


def simulator_with_fields():
    """Return a mock transport that serves a time axis and voltage field."""
    simulator = mock.MagicMock()
    simulator._fetch_fields.return_value = {
        "Time [s]": np.array([0.0, 1.0, 2.0]),
        "Voltage [V]": np.array([4.2, 4.1, 4.0]),
    }
    return simulator


def test_mapping_fetches_only_missing_fields_and_caches():
    """Fetch a field with its time axis once, then serve it from the cache."""
    simulator = simulator_with_fields()
    solution = Solution(simulator, run(), time_column="Time [s]")

    # The first lookup fetches both the interpolation axis and requested field.
    first = solution["Voltage [V]"]
    # The second lookup must reuse the cached arrays without another API call.
    second = solution["Voltage [V]"]

    assert isinstance(first, InterpolatedArray)
    assert first(t=0.5) == pytest.approx(4.15)
    np.testing.assert_allclose(second, first)
    simulator._fetch_fields.assert_called_once_with(
        solution,
        ["Time [s]", "Voltage [V]"],
    )
    assert list(solution) == ["Time [s]", "Voltage [V]"]
    assert len(solution) == 2


def test_returned_arrays_do_not_mutate_cached_values():
    """Protect the internal field cache from mutations to returned arrays."""
    simulator = simulator_with_fields()
    solution = Solution(simulator, run(), time_column="Time [s]")
    values = solution["Voltage [V]"]
    values[0] = 0
    assert solution["Voltage [V]"][0] == pytest.approx(4.2)


def test_interpolated_array_preserves_metadata_on_views():
    """Slice interpolation times alongside values when NumPy creates a view."""
    values = InterpolatedArray([0, 1, 2], [4.2, 4.1, 4.0])
    sliced = values[1:]
    assert sliced.t is not None
    np.testing.assert_array_equal(sliced.t, [1, 2])
    assert sliced(t=1.5) == pytest.approx(4.05)


def test_multidimensional_fields_return_plain_arrays():
    """Avoid attaching one-dimensional interpolation to matrix-valued fields."""
    simulator = mock.MagicMock()
    simulator._fetch_fields.return_value = {
        "Time [s]": np.array([0.0, 1.0]),
        "Field": np.array([[1.0, 2.0], [3.0, 4.0]]),
    }
    solution = Solution(
        simulator,
        run(fields=["Time [s]", "Field"]),
        time_column="Time [s]",
    )
    assert not isinstance(solution["Field"], InterpolatedArray)


def test_unknown_and_not_ready_fields_raise_clear_errors():
    """Distinguish unknown result names from fields on unfinished runs."""
    simulator = simulator_with_fields()
    solution = Solution(simulator, run(), time_column="Time [s]")

    # A succeeded solution reports an unknown advertised field as a KeyError.
    with pytest.raises(KeyError):
        _ = solution["Unknown"]

    # A non-terminal solution reports that results are not ready yet.
    queued = run("queued")
    simulator._get_status.return_value = "queued"
    with pytest.raises(DandeliionAPIException, match="Solution not ready"):
        _ = Solution(simulator, queued)["Voltage [V]"]


def test_status_log_join_cancel_and_dump_delegate():
    """Delegate lifecycle and persistence operations to the bound transport."""
    simulator = mock.MagicMock()
    simulator._get_status.return_value = "running"
    simulator._get_log.return_value = "log"
    simulator._cancel.return_value = "cancel_requested"
    solution = Solution(simulator, run("running"))

    assert solution.status == "running"
    assert solution.log == "log"
    solution.join(timeout=12)
    assert solution.cancel() == "cancel_requested"
    solution.dump("solution.json")

    simulator._get_status.assert_called_once_with(solution)
    simulator._get_log.assert_called_once_with(solution)
    simulator._join.assert_called_once_with(solution, 12)
    simulator._cancel.assert_called_once_with(solution)
    simulator._dump.assert_called_once_with(solution, "solution.json")


def test_token_validation_and_identifiers():
    """Expose run, idempotency, and validated Token Portal metadata."""
    solution = Solution(
        simulator_with_fields(),
        run(),
        idempotency_key="request-0001",
    )
    assert solution.run_id == RUN_ID
    assert solution.idempotency_key == "request-0001"
    assert solution.token_validation.status == "valid"
    assert solution.token_validation.uses_remaining == 2


def test_plain_array_mode_and_interpolation_validation():
    """Support plain arrays while rejecting incompatible interpolation data."""
    simulator = simulator_with_fields()
    solution = Solution(simulator, run(), time_column=None)
    values = solution["Voltage [V]"]
    assert isinstance(values, np.ndarray)
    assert not isinstance(values, InterpolatedArray)

    # Construction requires aligned one-dimensional time and value arrays.
    with pytest.raises(ValueError, match="one-dimensional"):
        InterpolatedArray([0, 1], [[1, 2], [3, 4]])
    with pytest.raises(ValueError, match="same length"):
        InterpolatedArray([0], [1, 2])
    with pytest.raises(ValueError, match="one-dimensional"):
        InterpolatedArray([0, 1], [1, 2]).reshape((1, 2))(t=0.5)


def test_missing_time_field_and_invalid_field_metadata():
    """Reject missing interpolation axes and malformed advertised field lists."""
    simulator = mock.MagicMock()
    simulator._fetch_fields.return_value = {"Voltage [V]": np.array([4.2])}
    solution = Solution(
        simulator,
        run(fields=["Voltage [V]"]),
        time_column="Time [s]",
    )
    with pytest.raises(DandeliionAPIException, match="required time"):
        _ = solution["Voltage [V]"]

    # Artifact metadata must expose an ordered list of result field names.
    invalid = run()
    invalid["artifacts"]["solution_fields"] = "invalid"
    with pytest.raises(DandeliionAPIException, match="invalid solution fields"):
        len(Solution(simulator, invalid))


def test_invalid_or_absent_token_metadata():
    """Return no validation for absent metadata and reject malformed metadata."""
    no_token = run()
    no_token["portal_validation"] = {}
    assert Solution(simulator_with_fields(), no_token).token_validation is None

    bad_token = run()
    bad_token["portal_validation"] = {"valid": True}
    with pytest.raises(DandeliionAPIException, match="invalid token"):
        _ = Solution(simulator_with_fields(), bad_token).token_validation


def test_local_result_errors_and_cached_load(tmp_path):
    """Report local bundle failures while allowing already cached fields."""
    simulator = simulator_with_fields()

    # A bundle marked complete must exist and contain valid JSON result data.
    missing_path = tmp_path / "missing.json"
    solution = Solution(
        simulator,
        run(),
        bundle_path=missing_path,
        local_result=True,
        time_column="Time [s]",
    )
    with pytest.raises(DandeliionAPIException, match="invalid solution data"):
        _ = solution["Voltage [V]"]

    # A present bundle must contain every field advertised by run metadata. The
    # file names its run, as every real bundle does, so that the read gets that far.
    omitted = tmp_path / "omitted.json"
    omitted.write_text(json.dumps({"run": {"id": RUN_ID}, "result": {"Solution": {"Time [s]": [0]}}}))
    solution = Solution(
        simulator,
        run(),
        bundle_path=omitted,
        local_result=True,
        time_column="Time [s]",
    )
    with pytest.raises(DandeliionAPIException, match="omits"):
        _ = solution["Voltage [V]"]

    # Loading a field that is already cached performs no local or remote read.
    solution._fields["Time [s]"] = np.array([0.0])
    solution._load_fields(["Time [s]"])


def local_bundle(run_id, voltage):
    """Return the parts of a bundle that a lazy field read looks at."""
    return {"run": {"id": run_id}, "result": {"Solution": {"Time [s]": [0], "Voltage [V]": [voltage]}}}


@pytest.mark.parametrize(
    "replacement",
    [
        # Another run saved under the same file name: the realistic case.
        local_bundle("11111111-2222-4333-8444-555555555555", 3.0),
        # Files that name no usable run at all.
        {"result": {"Solution": {"Time [s]": [0], "Voltage [V]": [3.0]}}},
        local_bundle("not-a-uuid", 3.0),
        local_bundle(7, 3.0),
        [1, 2, 3],
    ],
)
def test_local_fields_are_not_read_from_a_replaced_bundle(tmp_path, replacement):
    """Refuse to return another file's data under the restored run's ID."""
    path = tmp_path / "latest.json"
    path.write_text(json.dumps(local_bundle(RUN_ID, 4.2)))
    solution = Solution(
        simulator_with_fields(),
        run(),
        idempotency_key="restore-key-001",
        bundle_path=path,
        local_result=True,
        time_column="Time [s]",
    )
    assert solution["Time [s]"].tolist() == [0]

    # The path is reused after the solution was restored from it.
    path.write_text(json.dumps(replacement))

    for _attempt in range(2):
        with pytest.raises(DandeliionAPIException, match="no longer holds this run") as raised:
            _ = solution["Voltage [V]"]
        # The error names the run, so the caller can restore or attach to it again.
        assert raised.value.run_id == RUN_ID
        assert raised.value.idempotency_key == "restore-key-001"
    # A field that was read before the replacement is still served from memory.
    assert solution["Time [s]"].tolist() == [0]
    solution._sim._fetch_fields.assert_not_called()


@pytest.mark.parametrize(
    "bundle",
    [
        # The same run saved again over the same path.
        {**local_bundle(RUN_ID, 4.1), "log": "a longer log"},
        # The same ID written in another valid form.
        local_bundle(RUN_ID.upper(), 4.1),
        # Members in a different order from the one dump() writes.
        dict(reversed(list(local_bundle(RUN_ID, 4.1).items()))),
    ],
)
def test_local_fields_are_read_from_any_bundle_of_the_same_run(tmp_path, bundle):
    """Keep reading the restored run's own bundle however it is written."""
    path = tmp_path / "latest.json"
    path.write_text(json.dumps(local_bundle(RUN_ID, 4.2)))
    solution = Solution(simulator_with_fields(), run(), bundle_path=path, local_result=True, time_column="Time [s]")

    path.write_text(json.dumps(bundle))

    assert solution["Voltage [V]"].tolist() == [4.1]


def test_completion_status_reflects_run_state():
    """Report completion only for succeeded runs and refresh unfinished ones."""
    simulator = simulator_with_fields()
    partial = run()
    partial["artifacts"]["completion_status"] = "partial"
    assert Solution(simulator, partial).completion_status == "partial"

    # Metadata from an older API or bundle has no status: report it as unknown.
    assert Solution(simulator, run()).completion_status is None

    # A failed run has no published result, whatever its metadata claims.
    failed = run("failed")
    failed["artifacts"]["completion_status"] = "partial"
    assert Solution(simulator, failed).completion_status is None
    simulator._get_status.assert_not_called()

    # An unfinished run is refreshed first, exactly as `status` does.
    simulator._get_status.return_value = "running"
    running = Solution(simulator, run("running"))
    assert running.completion_status is None
    simulator._get_status.assert_called_once_with(running)


def test_partial_result_warns_once_on_field_access():
    """Warn the first time a partial result is read and stay quiet afterwards."""
    partial = run()
    partial["artifacts"]["completion_status"] = "partial"
    solution = Solution(simulator_with_fields(), partial, time_column="Time [s]")

    with pytest.warns(DandeliionPartialResultWarning, match=RUN_ID) as caught:
        _ = solution["Voltage [V]"]
    assert len(caught) == 1
    # The warning must point at the caller's line, not at client internals.
    assert caught[0].filename == __file__

    # Later reads of the same solution, by any route, do not repeat it.
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _ = solution["Voltage [V]"]
        assert list(solution) == ["Time [s]", "Voltage [V]"]
        assert len(solution) == 2


def test_partial_result_warning_as_error_blocks_repeated_reads():
    """Keep rejecting partial data while the caller treats its warning as an error."""
    partial = run()
    partial["artifacts"]["completion_status"] = "partial"
    simulator = simulator_with_fields()
    solution = Solution(simulator, partial, time_column="Time [s]")

    with warnings.catch_warnings():
        warnings.simplefilter("error", DandeliionPartialResultWarning)
        for _attempt in range(2):
            with pytest.raises(DandeliionPartialResultWarning, match=RUN_ID):
                _ = solution["Voltage [V]"]
    simulator._fetch_fields.assert_not_called()

    # With the strict filter removed, normal reads should still warn exactly once.
    with pytest.warns(DandeliionPartialResultWarning, match=RUN_ID) as caught:
        _ = solution["Voltage [V]"]
        _ = solution["Time [s]"]
    assert len(caught) == 1


@pytest.mark.parametrize("completion_status", ["complete", None])
def test_complete_and_legacy_results_do_not_warn(completion_status):
    """Leave complete results and results of unknown status free of the warning."""
    metadata = run()
    metadata["artifacts"]["completion_status"] = completion_status
    solution = Solution(simulator_with_fields(), metadata, time_column="Time [s]")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _ = solution["Voltage [V]"]
        assert len(solution) == 2


def test_result_expiry_is_parsed_from_metadata():
    """Expose artifact expiry as a timezone-aware datetime without a request."""
    simulator = mock.MagicMock()
    with_expiry = run()
    with_expiry["artifacts"]["expires_at"] = "2026-12-21T10:00:00.123456Z"
    assert Solution(simulator, with_expiry).result_expires_at == datetime(
        2026, 12, 21, 10, 0, 0, 123456, tzinfo=timezone.utc
    )
    assert Solution(simulator, run()).result_expires_at is None
    # The expiry is read from cached metadata only.
    assert not simulator.method_calls

    # A malformed or timezone-naive expiry is reported rather than guessed at.
    for invalid in ("not-a-date", 5, "2026-12-21T10:00:00"):
        metadata = run()
        metadata["artifacts"]["expires_at"] = invalid
        with pytest.raises(DandeliionAPIException, match="artifact expiry"):
            _ = Solution(simulator, metadata).result_expires_at


def test_solution_errors_name_the_run():
    """Carry the run ID and idempotency key on errors raised by the solution itself."""
    simulator = simulator_with_fields()
    simulator._get_status.return_value = "queued"
    solution = Solution(simulator, run("queued"), idempotency_key="request-0001")
    # This error never reaches the transport, which is what labels transport errors.
    with pytest.raises(DandeliionAPIException) as raised:
        _ = solution["Voltage [V]"]
    assert raised.value.run_id == RUN_ID
    assert raised.value.idempotency_key == "request-0001"


def test_repr_shows_cached_state_without_requests():
    """Describe a solution from cached metadata, even for an unfinished run."""
    simulator = mock.MagicMock()
    assert repr(Solution(simulator, run("running"))) == f"Solution(run_id='{RUN_ID}', status='running')"
    # A repr must never trigger a status refresh or a result download.
    assert not simulator.method_calls


def test_membership_checks_the_catalog_without_fetching():
    """Answer `in` from run metadata instead of downloading the field."""
    simulator = simulator_with_fields()
    solution = Solution(simulator, run(), time_column="Time [s]")
    assert "Voltage [V]" in solution
    assert "Unknown" not in solution
    # Mapping's default would have fetched "Voltage [V]" and the time axis here.
    simulator._fetch_fields.assert_not_called()

    # A run without a result still raises, as len() and iteration do.
    simulator._get_status.return_value = "queued"
    with pytest.raises(DandeliionAPIException, match="Solution not ready"):
        _ = "Voltage [V]" in Solution(simulator, run("queued"))


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed_out"])
def test_finished_runs_without_a_result_say_so(status):
    """Name the final state of a finished run instead of calling it not ready."""
    with pytest.raises(DandeliionAPIException, match=f"ended as '{status}'") as raised:
        _ = Solution(simulator_with_fields(), run(status))["Voltage [V]"]
    assert raised.value.code == "result_not_available"

    # The run's own error message still takes precedence when the API supplies one.
    with_error = run(status)
    with_error["error_code"] = "solver_failed"
    with_error["error_message"] = "The solver failed."
    with pytest.raises(DandeliionAPIException, match="The solver failed") as raised:
        _ = Solution(simulator_with_fields(), with_error)["Voltage [V]"]
    assert raised.value.code == "solver_failed"
