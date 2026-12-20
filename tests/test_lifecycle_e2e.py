"""Single-mode lifecycle through the real CLI (P-20260612-03).

Starts ``python -m src --automatic-switch`` with two small real HTTP servers
as models, serves alpha, swaps to beta, then stops the switcher with SIGTERM.
tests/test_automatic_switch_default.py covers the same chain in-process with
event-log checks only; this test adds the real CLI listener and PID checks:
each old model process is gone after a swap and nothing runs after shutdown.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import sys

import pytest
import yaml

from tests.process_helpers import _pid_exists
from tests.test_cli_sighup_e2e import (
    REPO_ROOT,
    _free_port,
    _get_json,
    _kill_model_servers,
    _model_ids,
    _wait_for,
)
from tests.test_variants_e2e import SERVER


def test_cli_serves_swaps_and_stops_model_processes(tmp_path):
    events = tmp_path / "events"
    pids = tmp_path / "pids"
    server_py = tmp_path / "server.py"
    server_py.write_text(SERVER)
    # The script records its pid, then exec keeps that pid for the server.
    script = tmp_path / "run-model.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"echo $$ >> {shlex.quote(str(pids))}\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(server_py))} "
        f"--port 8000 --events {shlex.quote(str(events))} \"$@\"\n"
    )
    script.chmod(0o755)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(
        {name: f"{script} --name {name}" for name in ("alpha", "beta")},
        sort_keys=False,
    ))

    def pid_lines() -> list[int]:
        return [int(line) for line in pids.read_text().split()]

    def chat(base: str, model: str) -> dict:
        return _get_json(
            f"{base}/v1/chat/completions",
            data={"model": model, "messages": []},
        )

    log_path = tmp_path / "switcher.log"
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    proc = None
    try:
        # Retry when the picked free port was taken before the bind.
        for attempt in range(3):
            port = _free_port()
            base = f"http://127.0.0.1:{port}"
            with log_path.open("w") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", "src", "--config",
                     str(config_path), "--port", str(port),
                     "--automatic-switch", "--idle-timeout", "0"],
                    cwd=REPO_ROOT, env=env, stdout=log,
                    stderr=subprocess.STDOUT, start_new_session=True,
                )
            try:
                _wait_for(
                    lambda: _model_ids(base) == ["alpha", "beta"]
                    or proc.poll() is not None,
                    "switcher start",
                )
            except AssertionError:
                pytest.fail(f"switcher log:\n{log_path.read_text()}")
            if proc.poll() is None:
                break
            if "in use" not in log_path.read_text() or attempt == 2:
                pytest.fail(f"switcher exited:\n{log_path.read_text()}")
        # No model starts before the first request.
        assert not pids.exists()

        assert chat(base, "alpha")["served_by"] == "alpha"
        [pid_a] = pid_lines()
        assert _pid_exists(pid_a)

        # A request for beta stops alpha's process and starts beta.
        assert chat(base, "beta")["served_by"] == "beta"
        pid_a_again, pid_b = pid_lines()
        assert pid_a_again == pid_a
        _wait_for(lambda: not _pid_exists(pid_a), "alpha process gone", 10)
        assert _pid_exists(pid_b)
        assert events.read_text().split("\n")[:3] == [
            "launch alpha", "stop alpha", "launch beta",
        ]

        # SIGTERM stops the switcher and its running model.
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=20) == 0
        _wait_for(lambda: not _pid_exists(pid_b), "beta process gone", 10)
        assert not any(_pid_exists(pid) for pid in pid_lines())
        assert events.read_text().splitlines() == [
            "launch alpha", "stop alpha", "launch beta", "stop beta",
        ]
    finally:
        # On a failure, stop the switcher gracefully first, then by force.
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=10)
        # Model servers run in their own process group; kill any left over.
        _kill_model_servers(pids, server_py)
