# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import dandeliion.client as client
import numpy as np
import pytest
from bpx import parse_bpx_file
from dandeliion.client import _convert_experiment, solve
from dandeliion.client.experiment import Experiment


@pytest.fixture
def input_bpx():
    """Return the sample BPX path and a mutable parsed payload."""
    filename = Path(__file__).parent / "data" / "input_bpx.json"
    payload = json.loads(filename.read_text())
    payload["Parameterisation"]["User-defined"] = {}
    return filename, payload


def test_solve_accepts_path_dict_and_bpx(input_bpx):
    """Submit equivalent file, mapping, and parsed BPX inputs unchanged."""
    for parameters in (input_bpx[0], input_bpx[1], parse_bpx_file(input_bpx[0])):
        simulator = mock.MagicMock()
        returned = solve(simulator, parameters, is_blocking=False)
        assert returned is simulator.submit.return_value
        submitted = simulator.submit.call_args.kwargs
        assert submitted["parameters"]["Parameterisation"]["User-defined"] == {}
        assert submitted["is_blocking"] is False
        assert submitted["idempotency_key"] is None


def test_solve_adds_experiment_extra_parameters_and_idempotency(input_bpx):
    """Merge experiment options and forward the caller's idempotency key."""
    simulator = mock.MagicMock()
    experiment = Experiment(
        ["Discharge at 1C for 1 hour"],
        period="10 seconds",
    )

    solve(
        simulator,
        input_bpx[0],
        experiment=experiment,
        extra_params={"Initial SOC": 0.5},
        idempotency_key="solve-key-0001",
    )

    submitted = simulator.submit.call_args.kwargs
    user_defined = submitted["parameters"]["Parameterisation"]["User-defined"]
    assert user_defined["DandeLiion: Initial SOC"] == 0.5
    assert user_defined["DandeLiion: Experiment"]["Instructions"] == ["Discharge at 1C for 1 hour"]
    assert submitted["idempotency_key"] == "solve-key-0001"


def test_convert_local_experiment():
    """Flatten fallback experiment cycles into the API experiment structure."""
    experiment = Experiment(
        [("Discharge at 1C for 1 hour", "Rest for 10 seconds")],
        period="5 seconds",
        temperature="25oC",
        termination="2.5 V",
    )
    converted, time_series = _convert_experiment(experiment)
    assert converted == {
        "Instructions": ["Discharge at 1C for 1 hour", "Rest for 10 seconds"],
        "Period": "5 seconds",
        "Temperature": "25oC",
        "Termination": "2.5 V",
    }
    assert time_series is None


def test_solve_rejects_invalid_inputs(tmp_path):
    """Reject unsupported parameter objects and invalid BPX files."""
    simulator = mock.MagicMock()
    with pytest.raises(ValueError):
        solve(simulator, [])
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{}")
    with pytest.raises(ValueError):
        solve(simulator, invalid)


def test_numpy_drive_cycle_values_are_serialized(input_bpx, monkeypatch):
    """Convert NumPy drive-cycle arrays to JSON-compatible lists."""
    simulator = mock.MagicMock()
    experiment = mock.Mock()
    monkeypatch.setattr(
        "dandeliion.client._convert_experiment",
        lambda experiment, time_series=None: (
            {"Instructions": ["Time series"]},
            {
                "Time [s]": np.array([0.0, 1.0]),
                "Current [A]": np.array([1.0, 1.0]),
            },
        ),
    )
    solve(simulator, input_bpx[0], experiment=experiment)
    series = simulator.submit.call_args.kwargs["parameters"]["Parameterisation"]["User-defined"][
        "DandeLiion: Time series input"
    ]
    assert series == {"Time [s]": [0.0, 1.0], "Current [A]": [1.0, 1.0]}


def test_integer_drive_cycle_values_become_native_numbers(input_bpx, monkeypatch):
    """Serialize NumPy integer drive-cycle data instead of rejecting it."""
    simulator = mock.MagicMock()
    monkeypatch.setattr(
        "dandeliion.client._convert_experiment",
        lambda experiment, time_series=None: (
            {"Instructions": ["Time series"]},
            {
                # An integer array, and a list that still holds NumPy scalars.
                "Time [s]": np.array([0, 1, 2]),
                "Current [A]": [np.int64(1), np.float64(0.5), 0],
            },
        ),
    )
    solve(simulator, input_bpx[0], experiment=mock.Mock())
    series = simulator.submit.call_args.kwargs["parameters"]["Parameterisation"]["User-defined"][
        "DandeLiion: Time series input"
    ]
    # Simulator.submit() serialises with the json module, which rejects NumPy integers.
    assert json.loads(json.dumps(series, allow_nan=False)) == {"Time [s]": [0, 1, 2], "Current [A]": [1, 0.5, 0]}
    assert [type(value) for value in series["Time [s]"]] == [int, int, int]


def test_plain_time_series_lists_are_submitted_unchanged(input_bpx):
    """Leave an already serialisable time series exactly as the caller wrote it."""
    simulator = mock.MagicMock()
    series = {"Time [s]": [0, 0.5, 1], "Current [A]": [-1, -1.5, 0]}
    solve(
        simulator,
        input_bpx[0],
        experiment=Experiment(["Time series"]),
        extra_params={"Time series input": series},
    )
    submitted = simulator.submit.call_args.kwargs["parameters"]["Parameterisation"]["User-defined"][
        "DandeLiion: Time series input"
    ]
    # Identical JSON text means an identical idempotency hash across client versions:
    # an integer must not turn into a float (0 -> 0.0) on the way through.
    assert json.dumps(submitted) == json.dumps(series)


def test_unsupported_experiment_step_is_named():
    """Name the offending step's type when an experiment step is unsupported."""
    with pytest.raises(TypeError, match="int"):
        _convert_experiment(Experiment([("Rest for 1 second", 5)]))


def test_public_names_are_exported():
    """Export the documented experiment class and the partial-result warning."""
    assert {"Experiment", "DandeliionPartialResultWarning"} <= set(client.__all__)
    # Every advertised name must actually resolve on the package.
    assert all(hasattr(client, name) for name in client.__all__)
