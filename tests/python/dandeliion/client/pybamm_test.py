# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import numpy as np
import pytest

pybamm = pytest.importorskip("pybamm")

from dandeliion.client import _convert_experiment, solve  # noqa: E402


def test_convert_pybamm_experiment():
    """Convert ordinary PyBaMM steps and sampling period for API submission."""
    experiment = pybamm.Experiment(
        ["Discharge at 1C for 1 hour", "Rest for 10 seconds"],
        period="5 seconds",
    )
    converted, time_series = _convert_experiment(experiment)
    assert converted["Instructions"] == [
        "Discharge at 1C for 1 hour",
        "Rest for 10 seconds",
    ]
    assert converted["Period"] == "5 seconds"
    assert time_series is None


@pytest.mark.parametrize("kind, field", [("current", "Current [A]"), ("power", "Power [W]")])
def test_convert_pybamm_drive_cycle(kind, field):
    """Convert PyBaMM current and power drive cycles to time-series fields."""
    drive_cycle = np.column_stack([np.array([0.0, 1.0, 2.0]), np.array([1.0, 0.5, 0.0])])
    step = getattr(pybamm.step, kind)(drive_cycle)
    converted, time_series = _convert_experiment(pybamm.Experiment([step]))
    assert converted["Instructions"] == ["Time series"]
    np.testing.assert_allclose(time_series["Time [s]"], drive_cycle[:, 0])
    np.testing.assert_allclose(time_series[field], drive_cycle[:, 1])


def test_integer_pybamm_drive_cycle_is_serializable():
    """Submit a PyBaMM drive cycle built from integer arrays as plain JSON numbers."""
    # Whole-number CSV data loads as an integer array, which the client used to reject.
    drive_cycle = np.column_stack([np.array([0, 1, 2]), np.array([1, 1, 0])])
    assert drive_cycle.dtype.kind == "i"
    simulator = mock.MagicMock()

    solve(
        simulator,
        Path(__file__).parent / "data" / "input_bpx.json",
        experiment=pybamm.Experiment([pybamm.step.current(drive_cycle)]),
        is_blocking=False,
    )

    parameters = simulator.submit.call_args.kwargs["parameters"]
    # This is the serialisation Simulator.submit() applies to the request body.
    json.dumps(parameters, allow_nan=False)
    series = parameters["Parameterisation"]["User-defined"]["DandeLiion: Time series input"]
    assert series == {"Time [s]": [0, 1, 2], "Current [A]": [1, 1, 0]}
