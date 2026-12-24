# SPDX-License-Identifier: BSD-3-Clause

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest
from dandeliion.client import Simulator

# The transport fakes are shared with the simulator tests rather than duplicated here.
from simulator_test import API_ROOT, RUN_ID, RUNS_URL, TOKEN, FakeResponse, FakeSession, run_payload

REPO_ROOT = Path(__file__).resolve().parents[4]
SMOKE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "production_smoke.yml"
SMOKE_SCRIPT = REPO_ROOT / "scripts" / "production_smoke.py"
SMOKE_BPX = REPO_ROOT / "examples" / "BPX" / "AE_gen1_BPX.json"
SELECTED_RESULT = b'{"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'
FULL_RESULT = b'{"Header":{"Completion status":"complete"},"Solution":{"Time [s]":[0,1],"Voltage [V]":[4.2,4.1]}}'


@pytest.mark.parametrize(
    ("field", "filename"),
    [("Current [A]", "examples/drive_cycles/US06.csv"), ("Power [W]", "power.csv")],
)
def test_readme_drive_cycle_signs(tmp_path, monkeypatch, field, filename):
    """Run the README examples with positive discharge and negative charge in the CSV."""
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    examples = re.findall(r"```python\n(.*?)```", readme, re.DOTALL)
    loader = next(block for block in examples if "def load_drive_cycle(" in block)
    example = next(block for block in examples if "Time series input" in block and field in block)

    # Supply only the file for this quantity, so the power example cannot reuse the current profile.
    monkeypatch.chdir(tmp_path)
    csv = tmp_path / filename
    csv.parent.mkdir(parents=True, exist_ok=True)
    csv.write_text("0,10\n1,-4\n2,0\n")
    extra_params = {}
    exec(loader + "\n" + example, {"extra_params": extra_params})
    assert extra_params["Time series input"] == {"Time [s]": [0, 1, 2], field: [-10, 4, 0]}


def load_smoke_script():
    """Import the smoke script as a module without running it."""
    spec = importlib.util.spec_from_file_location("production_smoke", SMOKE_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def finished_run(completion_status="complete"):
    """Return the succeeded run payload the smoke script waits for."""
    payload = run_payload("succeeded", result_size=len(FULL_RESULT))
    payload["artifacts"]["completion_status"] = completion_status
    return payload


def run_smoke_script(monkeypatch, tmp_path, session, *, extra_arguments=("--confirm-consume-use",)):
    """Run the smoke script's main() with its requests routed to a fake session."""
    module = load_smoke_script()

    class SmokeSimulator(Simulator):
        """Give the script's online simulator the fake session."""

        def __init__(self, api_url, api_key, **kwargs):
            # Simulator.restore() builds an offline instance with both values None;
            # only the online instance may reach the fake transport.
            super().__init__(api_url, api_key, _session=session if api_url else None, **kwargs)

    monkeypatch.setattr(module, "Simulator", SmokeSimulator)
    # The script polls with the default one-second delay; the test must not wait.
    monkeypatch.setattr("dandeliion.client.simulator.time.sleep", lambda _delay: None)
    output = tmp_path / "solution-v2.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["production_smoke.py", str(SMOKE_BPX), "--api-url", API_ROOT, "--output", str(output), *extra_arguments],
    )
    return module.main(), output


def test_smoke_workflow_references_existing_files():
    """Keep the smoke workflow's script and input paths in step with the repository."""
    # Comment lines are not executed, so only the remaining lines can name real inputs.
    executed = "\n".join(line for line in SMOKE_WORKFLOW.read_text().splitlines() if not line.lstrip().startswith("#"))
    referenced = re.findall(r"\b(?:examples|scripts)/[\w./-]+", executed)
    # The workflow must name both the script it runs and the BPX file it submits.
    assert any(path.startswith("scripts/") for path in referenced)
    assert any(path.startswith("examples/") for path in referenced)
    # This is the check that would have caught the file moving to examples/BPX/.
    for path in referenced:
        assert (REPO_ROOT / path).is_file(), f"{path} named in the smoke workflow does not exist"


def test_smoke_script_passes_against_the_v2_contract(monkeypatch, tmp_path, capsys):
    """Run the whole smoke script against a fake transport, consuming no token use."""
    session = FakeSession(
        # Submission and its idempotent replay.
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(status_code=202, json_data=run_payload("queued"), headers={"Idempotent-Replayed": "true"}),
        # One status poll, then the read-only reattach and run list.
        FakeResponse(status_code=200, json_data=finished_run()),
        FakeResponse(status_code=200, json_data=finished_run()),
        FakeResponse(status_code=200, json_data={"next": None, "previous": None, "results": [finished_run()]}),
        # Selected field, log, then the log refresh and full result inside dump().
        FakeResponse(status_code=200, body=SELECTED_RESULT),
        FakeResponse(status_code=200, json_data={"offset": 0, "next_offset": 4, "eof": True, "text": "done"}),
        FakeResponse(status_code=200, json_data={"offset": 4, "next_offset": 4, "eof": True, "text": ""}),
        FakeResponse(
            status_code=200,
            body=FULL_RESULT,
            headers={"Content-Type": "application/json", "Content-Length": str(len(FULL_RESULT))},
        ),
    )
    monkeypatch.setenv("DANDELIION_API_TOKEN", TOKEN)

    exit_code, output = run_smoke_script(monkeypatch, tmp_path, session)

    assert exit_code == 0
    assert RUN_ID in capsys.readouterr().out
    assert output.is_file()
    # Every scripted response was needed, in order: the script and the client agree.
    assert not session.events
    # Exactly one logical submission: the second POST replays the first with the same key.
    posts = [call for call in session.calls if call[0] == "POST"]
    assert [call[1] for call in posts] == [RUNS_URL, RUNS_URL]
    assert posts[0][2]["headers"]["Idempotency-Key"] == posts[1][2]["headers"]["Idempotency-Key"]
    assert posts[0][2]["data"] == posts[1][2]["data"]


def test_smoke_script_fails_on_a_partial_result(monkeypatch, tmp_path):
    """Fail the smoke test when the run succeeds with only part of its result."""
    session = FakeSession(
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(status_code=202, json_data=run_payload("queued")),
        FakeResponse(status_code=200, json_data=finished_run("partial")),
        # The failure message includes the log, so the script reads it once.
        FakeResponse(status_code=200, json_data={"offset": 0, "next_offset": 4, "eof": True, "text": "stop"}),
    )
    monkeypatch.setenv("DANDELIION_API_TOKEN", TOKEN)

    with pytest.raises(RuntimeError, match="partial result"):
        run_smoke_script(monkeypatch, tmp_path, session)


def test_smoke_script_refuses_to_run_without_confirmation_or_token(monkeypatch, tmp_path):
    """Send nothing unless both the confirmation flag and the token are supplied."""
    session = FakeSession()

    # The explicit acknowledgement is required even when a token is available.
    monkeypatch.setenv("DANDELIION_API_TOKEN", TOKEN)
    with pytest.raises(SystemExit):
        run_smoke_script(monkeypatch, tmp_path, session, extra_arguments=())

    # And the acknowledgement alone is not enough without a token.
    monkeypatch.delenv("DANDELIION_API_TOKEN")
    with pytest.raises(SystemExit):
        run_smoke_script(monkeypatch, tmp_path, session)

    assert not session.calls
