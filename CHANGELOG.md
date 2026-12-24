
# Changelog

All notable changes to this project will be documented in this file.

## [2.1.0]

### Added

- `Solution.completion_status` and `DandeliionPartialResultWarning`: a run that
  succeeded with only part of its result is now identified, and reading such a
  result warns once
- `Solution.result_expires_at`, the time until which the API serves a result
- `Simulator.list_runs()` and `Simulator.attach()` to find existing runs and
  reattach to one without a saved bundle
- `poll_outage_tolerance` simulator setting and `run_id` on
  `DandeliionAPIException`

### Changed

- `join()` and blocking `solve()`/`submit()` keep polling through API outages
  for up to `poll_outage_tolerance` seconds (300 by default) instead of failing
  on the first unreachable poll; set it to `0` for the previous behaviour
- `join(timeout=...)` also limits retries and read timeouts. A final poll can
  run when the wait or outage limit is reached, including when the server's
  `Retry-After` delay ends exactly at that limit
- `key in solution` checks the result field catalog without downloading data
- `dump()` copies a valid local bundle without a second download. If the file
  was deleted, replaced or damaged, a solution restored with credentials
  downloads the result again. Offline it raises `DandeliionAPIException`
  (a deleted file used to raise `FileNotFoundError`)
- API validation errors are reported with their real code and message
- Clearer errors for unsupported bundle versions and for finished runs that
  have no result

### Fixed

- Drive cycles built from integer NumPy arrays are no longer rejected as
  invalid JSON
- Errors raised after an accepted submission keep its idempotency key
- `dump()` checks copied and downloaded result fields for nonnumeric values
  and ragged arrays before replacing an existing backup
- A restored solution no longer returns another run's data when its bundle
  file is replaced after `restore()`; reading a field then raises an error
- The production smoke workflow points at the moved example BPX file
- The README power drive-cycle example uses watts and applies the negative
  discharge sign once, fixing both the sign reversal and the `TypeError`
- `Experiment` is listed among the package's public names

## [2.0.0]

### Added

- DandeLiion API v2 submission, status polling, incremental logs, selected
  result streaming, cancellation, and structured error support
- Automatic and caller-supplied idempotency keys with safe bounded retries
- Atomic, versioned, lazy-loading solution restore bundles
- Python 3.10–3.13, packaging, typing, audit, and build validation

### Changed

- Successful runs now use the API v2 `succeeded` state
- Full result downloads stream directly to disk instead of materialising the
  solution in memory
- Runtime dependencies now include NumPy and ijson; optional PyBaMM support
  targets the 26.7 release line
- Project source licensing is consistently BSD-3-Clause

### Fixed

- `Solution.dump()` falls back to the selected-result stream when a deployment
  returns 404 from its direct full-result route

### Removed

- API v1, Socket.IO/WebSocket status handling, and v1 restore-file support
- Python 3.9 support

## [1.3]

### Added

- `TokenValidation` metadata on successful simulation submissions
- `DandeliionTokenValidationError` with structured rejected-token details

### Fixed

- Constrained BPX to the supported 0.5 release line

### Changed

-

### Removed

-


## [1.2.0]

### Added

- example of how to use the extra_resource parameter
- sim status updated regularly pulled by client until first ws update detected
- detailed documentation to README

### Changed

- websocket client will retry to connect on error
- various dependency updates


## [1.1.0]

### Added

- openssf scorecard workflow
- static code testing
- support for drive cycles

### Changed

- pybamm now optional dependency


## [1.0.2]

### Added

- security policy (SECURITY.md)

### Fixed

- permission for docs github action
- time column fetching (correct log output)

### Changed

- LICENSE file


## [1.0.1]

### Fixed

- time column getting fetched when needed
- proper error message when incomplete solution restored without connection details
- dead-lock fixed when joining on incomplete simulation without correct connection details

### Changed

- API url now stored in internal data as well and used for reconnecting restored simulations


## [1.0.0]

### Added

- Added `solution.dump()` function to fetch all solution data and dump it into json file and `Simulator.restore()` function to restore solution (and reconnect with simulation)
- `join()` function for solutions to wait for solutions to be ready (in non-blocking mode)
- Changelog checker added to github workflow

### Fixed

- custom error messages from server now passed on correctly (and shown as part of messages of thrown Exceptions)

### Changed

- final logs not stored client-side once fetched once to avoid unnecessary fetching
- Changed pinned version of Pybamm in pyproject.toml from 25.1.1 to 25.4.2


## [1.0.0rc2]

### Added

- Added `solution.log` property.
- Added unit tests for `simulator.get_log` function and `solution.log` property
- Added __version__ definition 

### Fixed

- Fixed bug where `solution.status` was stuck on `queued` instead of `failed` when the solver failed.

### Changed

- Status update now returns status + most recent line from logs.
- Jupyter notebooks show output from `solution.log`.


## [1.0.0rc1]

First beta version.
