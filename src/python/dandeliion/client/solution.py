"""Dictionary-style access to a DandeLiion simulation solution."""

# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import uuid
import warnings
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import IO, Any, Protocol

import ijson
import numpy as np
import numpy.typing as npt

from .exceptions import DandeliionAPIException, DandeliionPartialResultWarning
from .token import TokenValidation

# Shared by every check that decides whether cached run metadata can still change.
_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "timed_out"})


def _bundle_run_id(handle: IO[bytes]) -> str | None:
    """Return the canonical run UUID stored in an open bundle, if it has a valid one."""
    try:
        value = next(ijson.items(handle, "run.id", use_float=True))
    except StopIteration:
        return None
    try:
        # Compared in the canonical form restore() keeps, so a bundle whose ID is
        # merely written differently (upper case, say) is still recognised.
        return str(uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        return None


class Simulator(Protocol):
    """Internal protocol implemented by the API transport."""

    def _get_status(self, solution: Solution) -> str:
        """Return the current status for a solution."""
        ...

    def _get_log(self, solution: Solution) -> str:
        """Return all currently available log text for a solution."""
        ...

    def _fetch_fields(self, solution: Solution, fields: list[str]) -> dict[str, np.ndarray]:
        """Fetch selected fields for a solution."""
        ...

    def _join(self, solution: Solution, timeout: float | None = None) -> None:
        """Wait for a solution to reach a terminal state."""
        ...

    def _cancel(self, solution: Solution) -> str:
        """Request cancellation for a solution."""
        ...

    def _dump(self, solution: Solution, filepath: str | Path) -> None:
        """Persist a solution as a restore bundle."""
        ...


class InterpolatedArray(np.ndarray):
    """An ndarray that supports linear interpolation when called."""

    t: np.ndarray | None

    def __new__(
        cls,
        t: npt.ArrayLike,
        y: npt.ArrayLike,
        **kwargs: Any,
    ) -> InterpolatedArray:
        """Create a one-dimensional array with matching interpolation times."""
        time_values = np.asarray(t)
        values = np.array(y, copy=True, **kwargs)
        if time_values.ndim != 1 or values.ndim != 1:
            raise ValueError("x and y must be one-dimensional array-like objects")
        if time_values.shape != values.shape:
            raise ValueError("x and y must have the same length")
        instance = values.view(cls)
        instance.t = np.array(time_values, copy=True)
        return instance

    def __array_finalize__(self, obj: np.ndarray | None) -> None:
        """Propagate interpolation metadata when NumPy creates a view."""
        self.t = getattr(obj, "t", None)

    def __getitem__(self, key: Any) -> Any:
        """Return an item while applying the same slice to time metadata."""
        result = super().__getitem__(key)
        if isinstance(result, InterpolatedArray) and self.t is not None and self.ndim == 1 and self.t.ndim == 1:
            sliced_time = self.t[key]
            result.t = np.array(sliced_time, copy=True) if np.ndim(sliced_time) == 1 else None
        return result

    def __call__(self, t: npt.ArrayLike) -> np.ndarray:
        """Interpolate the array at one or more times.

        Args:
            t: Scalar or array-like times at which to evaluate the field.

        Returns:
            Interpolated values with constant extrapolation outside the stored
            time range.

        Raises:
            ValueError: If interpolation metadata is absent or incompatible
                with the array.

        """
        if self.t is None:
            raise ValueError("Interpolation metadata is not available")
        if self.t.ndim != 1 or self.ndim != 1:
            raise ValueError("x and y must be one-dimensional array-like objects")
        if self.t.shape != self.shape:
            raise ValueError("x and y must have the same length")
        query = np.asarray(t, dtype=float)
        return np.interp(query, self.t, np.asarray(self))


class Solution(Mapping[str, np.ndarray]):
    """A mapping that lazily fetches and caches simulation result fields.

    Applications normally obtain a solution from :meth:`Simulator.submit`,
    :func:`dandeliion.client.solve`, or :meth:`Simulator.restore` rather than
    constructing it directly.
    """

    def __init__(
        self,
        sim: Simulator,
        run: dict[str, Any],
        *,
        idempotency_key: str | None = None,
        log: str = "",
        log_offset: int = 0,
        bundle_path: Path | None = None,
        local_result: bool = False,
        time_column: str | None = None,
    ):
        """Initialize a solution from validated run metadata.

        Args:
            sim: Transport used for status, logs, results, cancellation, and
                persistence.
            run: Validated API v2 run metadata.
            idempotency_key: Key associated with the original submission, when
                known.
            log: Log text already cached locally.
            log_offset: Byte offset immediately following the cached log.
            bundle_path: Local restore-bundle path, when restored from disk.
            local_result: Whether ``bundle_path`` contains a complete result.
            time_column: Field used to add callable interpolation to compatible
                one-dimensional result arrays.

        """
        self._sim = sim
        self._run = run
        self._idempotency_key = idempotency_key
        self._log = log
        self._log_offset = log_offset
        self._bundle_path = bundle_path
        self._local_result = local_result
        self._time_column = time_column
        self._fields: dict[str, np.ndarray] = {}
        # The partial-result warning is raised once per solution, not on every access.
        self._partial_warned = False

    @property
    def run_id(self) -> str:
        """Return the UUID of the API run."""
        return self._run["id"]

    @property
    def idempotency_key(self) -> str | None:
        """Return the key used for the original submission, when known."""
        return self._idempotency_key

    def _set_run(self, run: dict[str, Any]) -> None:
        """Replace cached run metadata with a newly validated snapshot."""
        self._run = run

    def _error(self, message: str, *, code: str | None = None) -> DandeliionAPIException:
        """Build an API error that names this run."""
        # Errors raised here do not pass through the transport, which labels its own.
        # Carrying the run ID on every error lets a caller reattach to the run.
        return DandeliionAPIException(
            message,
            code=code,
            run_id=self.run_id,
            idempotency_key=self._idempotency_key,
        )

    def _warn_if_partial(self) -> None:
        """Warn once that a succeeded run published only part of the simulation."""
        if self._partial_warned or self._run["artifacts"].get("completion_status") != "partial":
            return
        # The run is reported as "succeeded", so without this a result that stops
        # early is indistinguishable from a complete one. stacklevel=4 points the
        # warning at the caller's line (caller -> mapping method -> field check).
        warnings.warn(
            f"Run {self.run_id} succeeded with a partial result: the solver stopped before the "
            "experiment finished. Check solution.completion_status, the final 'Time [s]' value "
            "and solution.log before treating it as a complete simulation.",
            DandeliionPartialResultWarning,
            stacklevel=4,
        )
        # A warning promoted to an exception must still block the next read.
        self._partial_warned = True

    def _available_fields(self) -> list[str]:
        """Return result field names after confirming the run succeeded."""
        if self._run["status"] not in _TERMINAL_STATUSES:
            self._sim._get_status(self)
        status = self._run["status"]
        if status != "succeeded":
            # A finished run without a result will never become ready, so name its
            # final state instead of suggesting that the caller should wait.
            fallback = "Solution not ready."
            if status in _TERMINAL_STATUSES:
                fallback = f"Run ended as '{status}' and has no result."
            message = self._run.get("error_message") or fallback
            raise self._error(message, code=self._run.get("error_code") or "result_not_available")
        fields = self._run["artifacts"]["solution_fields"]
        if not isinstance(fields, list):
            raise self._error("Run metadata contains invalid solution fields.")
        # Every field, key and length access passes through here, so this is the one
        # place that guarantees the user is told before reading a partial result.
        self._warn_if_partial()
        return fields

    def _read_local_fields(self, fields: list[str]) -> dict[str, np.ndarray]:
        """Incrementally read selected numeric fields from a local bundle."""
        if self._bundle_path is None or not self._local_result:
            return {}
        found: dict[str, np.ndarray] = {}
        try:
            with self._bundle_path.open("rb") as handle:
                # The arrays are read from this file on demand, possibly long after
                # restore(). If the path has since been reused for another run's
                # bundle, reading on would return that run's data under this run's ID.
                # The check uses the handle the arrays are then read from, so both see
                # the same file even if the path is replaced in between.
                if _bundle_run_id(handle) != self.run_id:
                    raise self._error(
                        "The restore bundle file no longer holds this run. "
                        "It was replaced after the solution was restored."
                    )
                handle.seek(0)
                for key, value in ijson.kvitems(
                    handle,
                    "result.Solution",
                    use_float=True,
                ):
                    if key in fields and key not in found:
                        if not isinstance(value, list):
                            raise self._error(f"The restore bundle field '{key}' is not a JSON array.")
                        array = np.asarray(value)
                        if array.ndim < 1 or not np.issubdtype(array.dtype, np.number):
                            raise self._error(f"The restore bundle field '{key}' is not a numeric array.")
                        found[key] = array
                        if len(found) == len(fields):
                            break
        except (OSError, ijson.JSONError, UnicodeError, TypeError, ValueError) as exc:
            raise self._error("The restore bundle contains invalid solution data.") from exc
        if set(found) != set(fields):
            missing = ", ".join(field for field in fields if field not in found)
            raise self._error(f"The restore bundle omits solution fields: {missing}.")
        return found

    def _load_fields(self, fields: list[str]) -> None:
        """Populate the field cache from local or remote storage."""
        pending = [field for field in fields if field not in self._fields]
        if not pending:
            return
        if self._local_result:
            loaded = self._read_local_fields(pending)
        else:
            loaded = self._sim._fetch_fields(self, pending)
        self._fields.update(loaded)

    def __getitem__(self, key: str) -> np.ndarray:
        """Return one result field, fetching and caching it when necessary.

        Args:
            key: Exact field name advertised by the run's artifact metadata.

        Returns:
            A copy of the numeric result array. Compatible one-dimensional
            fields are returned as callable :class:`InterpolatedArray` values.

        Raises:
            KeyError: If the field is not present in the solution.
            DandeliionAPIException: If the result is unavailable or malformed.

        """
        available = self._available_fields()
        if key not in available:
            raise KeyError(f"Column for {key} does not exist in solution.")
        requested: list[str] = []
        if self._time_column is not None and self._time_column not in self._fields and self._time_column in available:
            requested.append(self._time_column)
        if key not in requested and key not in self._fields:
            requested.append(key)
        self._load_fields(requested)
        if self._time_column is not None:
            if self._time_column not in self._fields:
                raise self._error(f"Solution does not contain the required time field '{self._time_column}'.")
            time_values = self._fields[self._time_column]
            values = self._fields[key]
            if time_values.ndim == 1 and values.ndim == 1 and time_values.shape == values.shape:
                return InterpolatedArray(t=time_values, y=values)
            return np.array(values, copy=True)
        return np.array(self._fields[key], copy=True)

    def __contains__(self, key: object) -> bool:
        """Return whether a field is advertised, without fetching its data."""
        # Mapping's default implementation calls __getitem__, which downloaded the
        # field (and the time axis) just to answer a yes/no question.
        return key in self._available_fields()

    def __repr__(self) -> str:
        """Return the run ID and last-seen state without contacting the API."""
        # Solutions are now also produced in bulk by Simulator.list_runs(), where the
        # default object repr says nothing useful. The cached status is shown as-is:
        # a repr must not make a request or raise for an unfinished or offline run.
        return f"Solution(run_id={self.run_id!r}, status={self._run['status']!r})"

    def __len__(self) -> int:
        """Return the number of fields advertised by the succeeded run."""
        return len(self._available_fields())

    def __iter__(self):
        """Iterate over result field names in API metadata order."""
        yield from self._available_fields()

    @property
    def status(self) -> str:
        """Return the current API v2 run state.

        Non-terminal states are refreshed from the API. Terminal states are
        returned from the local validated metadata cache.
        """
        return self._sim._get_status(self)

    @property
    def log(self) -> str:
        """Return all available runtime log text.

        Online solutions fetch and append incremental log pages. Offline
        solutions return the text stored in their restore bundle.
        """
        return self._sim._get_log(self)

    @property
    def completion_status(self) -> str | None:
        """Return whether the published result covers the whole simulation.

        API v2 reports a solver that stopped early as ``succeeded`` when its
        saved samples are usable, so check this before treating a result as
        the complete experiment. Non-terminal runs are refreshed first.

        Returns:
            ``"complete"``, ``"partial"``, or ``None`` when the run has no
            published result or the status is unknown (for example an older
            bundle without completion metadata).

        """
        # Refresh like `status` does, so the answer is not a stale "no result yet".
        if self._run["status"] not in _TERMINAL_STATUSES:
            self._sim._get_status(self)
        if self._run["status"] != "succeeded":
            return None
        return self._run["artifacts"].get("completion_status")

    @property
    def result_expires_at(self) -> datetime | None:
        """Return when the API will stop serving this run's result and log.

        The value comes from the cached run metadata and needs no request.
        Save a bundle with :meth:`dump` before this time for long-term access.

        Returns:
            A timezone-aware expiry, or ``None`` while the run is unfinished
            or when no expiry is recorded.

        Raises:
            DandeliionAPIException: If the recorded expiry is malformed.

        """
        value = self._run["artifacts"].get("expires_at")
        if value is None:
            return None
        try:
            # Python 3.10's fromisoformat() does not accept the "Z" suffix the API uses.
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise self._error("Run metadata contains an invalid artifact expiry.") from exc
        if parsed.tzinfo is None:
            raise self._error("Run metadata contains a timezone-naive artifact expiry.")
        return parsed

    @property
    def token_validation(self) -> TokenValidation | None:
        """Return the point-in-time Token Portal validation metadata, if any."""
        payload = self._run.get("portal_validation")
        if not payload:
            return None
        try:
            return TokenValidation.from_dict(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise self._error("Run metadata contains invalid token validation data.") from exc

    def dump(self, filepath: str | Path) -> None:
        """Atomically write a versioned, restorable solution bundle.

        A solution restored from a bundle that already holds its complete
        result is saved by copying that bundle, without contacting the API.
        If that file has since been deleted, replaced or damaged, a solution
        restored with credentials downloads the result again, and an offline
        one raises an error.

        Args:
            filepath: Destination file. Its parent directory must already
                exist. A successful full result is streamed beside this path
                and replaces it only after complete validation.

        Raises:
            DandeliionInterfaceException: If the destination is invalid.
            DandeliionAPIException: If metadata or a required result cannot be
                retrieved or validated.

        """
        self._sim._dump(self, filepath)

    def join(self, timeout: float | None = None) -> None:
        """Wait until the run reaches any terminal state.

        Args:
            timeout: Optional overall wait limit in seconds. ``None`` waits
                indefinitely. The status poll that is due when the limit is
                reached still runs once, so a run that has just finished is
                not reported as a timeout.

        Raises:
            DandeliionInterfaceException: If ``timeout`` is invalid.
            DandeliionTimeoutError: If the overall timeout expires.
            DandeliionAPIException: If the run cannot be polled.

        """
        self._sim._join(self, timeout)

    def cancel(self) -> str:
        """Request idempotent cancellation.

        Returns:
            The updated ``cancel_requested`` or ``cancelled`` run state.

        Raises:
            DandeliionAPIException: If the solution is offline, cancellation
                fails, or the run is not cancellable.

        """
        return self._sim._cancel(self)
