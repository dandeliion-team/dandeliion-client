"""Public DandeLiion client API."""

# SPDX-License-Identifier: BSD-3-Clause

# built-in modules
import importlib.metadata
from collections.abc import Sequence
from pathlib import Path

from .exceptions import (
    DandeliionAPIException,
    DandeliionInterfaceException,
    DandeliionPartialResultWarning,
    DandeliionTimeoutError,
    DandeliionTokenValidationError,
)

# custom modules
from .simulator import Simulator
from .solution import Solution
from .token import TokenStatus, TokenValidation

# third-party modules
try:
    from pybamm import Experiment, Interpolant
    from pybamm.experiment.step import Current, Power

    __has_pybamm__ = True
except ModuleNotFoundError:
    from .experiment import Experiment

    __has_pybamm__ = False
import numpy as np
from bpx import BPX, parse_bpx_file, parse_bpx_obj

# DandeliionPartialResultWarning is exported so callers can filter or escalate it by class.
__all__ = [
    "DandeliionAPIException",
    "DandeliionInterfaceException",
    "DandeliionPartialResultWarning",
    "DandeliionTimeoutError",
    "DandeliionTokenValidationError",
    # Documented as dandeliion.client.Experiment, so it belongs to the public names.
    "Experiment",
    "Simulator",
    "Solution",
    "TokenStatus",
    "TokenValidation",
    "solve",
]

__version__ = importlib.metadata.version("dandeliion-client")


def _json_numbers(values) -> list:
    """Return one time-series column as a list of native Python numbers."""
    # ndarray.tolist() converts NumPy scalars to Python ones. The previous list()
    # kept them, and the json module cannot serialise NumPy integers, so an integer
    # drive cycle was rejected as "not strict JSON".
    if isinstance(values, np.ndarray):
        return values.tolist()
    # Other sequences are copied element by element, so an already valid submission
    # keeps its exact JSON text and therefore its idempotency hash.
    return [value.item() if isinstance(value, np.generic) else value for value in values]


def _convert_experiment(experiment: Experiment, time_series: dict | None = None) -> tuple[dict, dict | None]:
    """Convert a PyBaMM-compatible experiment to the API input structure."""
    operating_conditions, period, temperature, termination = experiment.args
    steps = []

    for cond in operating_conditions:
        if isinstance(cond, tuple):
            steps_ = list(cond)
        else:
            steps_ = [cond]

        for step in steps_:
            if isinstance(step, str):
                steps.append(step)
            elif __has_pybamm__ and isinstance(step, (Current, Power)):
                if isinstance(step.value, Interpolant):
                    if step.input_duration is not None:
                        raise ValueError("'duration' argument not supported for drive cycles yet.")
                    time_series_ = {
                        "Time [s]": (step.value.x[0] if isinstance(step.value.x, Sequence) else step.value.x)
                    }
                    if isinstance(step, Current):
                        time_series_["Current [A]"] = step.value.y
                    else:
                        time_series_["Power [W]"] = step.value.y

                    # check if time series already exists and only accept it if identical
                    if time_series is not None:
                        try:
                            np.testing.assert_equal(time_series_, time_series)
                        except AssertionError as e:
                            raise NotImplementedError(
                                "Currently only identical drive cycle time series are supported. "
                                "Found multiple non-identical ones!"
                            ) from e
                    else:
                        time_series = time_series_
                    steps.append("Time series")
                else:
                    raise TypeError(f"{type(step)} only supported as drive cycle at the moment.")
            else:
                # Report the offending step, not the tuple or list that contains it.
                raise TypeError(f"Unsupported type found in Experiment: {type(step)}")

    return {
        "Instructions": steps,
        "Period": period,
        "Temperature": temperature,
        "Termination": termination,
    }, time_series


def solve(
    simulator: Simulator,
    params: str | Path | dict | BPX,
    experiment: Experiment = None,
    extra_params: dict | None = None,
    is_blocking: bool = True,
    *,
    idempotency_key: str | None = None,
) -> Solution:
    """Validate input and submit a DandeLiion simulation.

    Args:
        simulator: Configured simulator used to submit and monitor the run.
        params: Path to a BPX parameter file, a BPX-compatible dictionary, or
            an already validated :class:`bpx.BPX` object.
        experiment: Optional PyBaMM-compatible experiment defining the run's
            operating steps.
        extra_params: Optional DandeLiion-specific parameters such as mesh,
            discretisation, resources, and initial conditions. Supplied values
            override matching user-defined values in the BPX input.
        is_blocking: Whether to wait for a terminal run state before returning.
            Defaults to ``True``.
        idempotency_key: Optional stable key for safely replaying this logical
            submission. A UUID is generated when omitted.

    Returns:
        The solution associated with the accepted simulation run.

    Raises:
        ValueError: If ``params`` is not a supported BPX input.
        TypeError: If the experiment contains an unsupported step type.
        DandeliionInterfaceException: If submission input is invalid.
        DandeliionAPIException: If the API rejects or cannot accept the run.

    """
    # load & validate BPX
    if isinstance(params, dict):
        params = parse_bpx_obj(params)
    elif isinstance(params, str) or isinstance(params, Path):
        params = parse_bpx_file(params)
    elif not isinstance(params, BPX):
        raise ValueError("`params` has to be either `dict`, `str`, `Path` or `BPX`")

    # turn back into dict
    params = params.model_dump(by_alias=True, exclude_unset=True)

    if "User-defined" not in params["Parameterisation"] or params["Parameterisation"]["User-defined"] is None:
        params["Parameterisation"]["User-defined"] = {}

    # add/overwrite extra parameters
    if extra_params:
        for param, value in extra_params.items():
            params["Parameterisation"]["User-defined"][f"DandeLiion: {param}"] = value

    # add experiment
    if experiment:
        experiment_, time_series = _convert_experiment(
            experiment=experiment,
            time_series=params["Parameterisation"]["User-defined"].get("DandeLiion: Time series input", None),
        )
        params["Parameterisation"]["User-defined"]["DandeLiion: Experiment"] = experiment_
        if time_series is not None:
            # convert time_series values to lists of native numbers in preparation for serialising them
            for key in time_series:
                time_series[key] = _json_numbers(time_series[key])
            params["Parameterisation"]["User-defined"]["DandeLiion: Time series input"] = time_series

    return simulator.submit(
        parameters=params,
        is_blocking=is_blocking,
        idempotency_key=idempotency_key,
    )
