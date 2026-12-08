"""Validate the independent principal and agent CLIs over real loopback HTTP.

Run from Project with .venv/Scripts/python.exe scripts/verify_cli.py.
The server uses a new runtime directory and an ephemeral port on every run.
Only public policy IDs, HTTP results, and ledger totals enter the JSON report.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

import httpx


ROOT = Path(__file__).resolve().parents[1]


def available_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def cli(script: str, *args: str) -> tuple[int, dict]:
    result = subprocess.run(
        [sys.executable, str(ROOT / script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
    )
    try:
        body = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"{script} did not return JSON (exit {result.returncode}): {result.stderr[:500]}"
        ) from error
    return result.returncode, body


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "cli_validation.json",
                        help="Write this run's report here; use a new path to preserve historical evidence")
    args = parser.parse_args()
    started = time.monotonic()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    data_dir = ROOT / ".runtime" / f"cli-validation-{stamp}-{uuid.uuid4().hex[:8]}"
    data_dir.mkdir(parents=True)
    server_dir = data_dir / "server"
    principal_dir = data_dir / "principal"
    agent_dir = data_dir / "agent"
    initialized = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "init_identities.py"), "--root", str(data_dir)],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    json.loads(initialized.stdout)
    port = available_port()
    base_url = f"http://127.0.0.1:{port}"
    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "author": "MU JIAN", "last_modified_by": "MU JIAN",
        "validation": "independent principal and agent CLIs over real HTTP",
        "mode": "local-simulation",
        "demo_controls": False,
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url,
        "runtime_directory": str(data_dir.relative_to(ROOT)),
        "checks": [],
        "passed": False,
        "role_directories": {"server": str(server_dir.relative_to(ROOT)),
                             "principal": str(principal_dir.relative_to(ROOT)),
                             "agent": str(agent_dir.relative_to(ROOT))},
        "isolation_limit": "Separate directories do not isolate processes running as the same OS user",
    }
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    with (data_dir / "server.log").open("w", encoding="utf-8") as server_log:
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "run.py"), "--port", str(port),
             "--data-dir", str(server_dir), "--no-demo"],
            cwd=ROOT,
            stdout=server_log,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        try:
            with httpx.Client(base_url=base_url, timeout=3, trust_env=False) as client:
                deadline = time.monotonic() + 20
                while True:
                    if process.poll() is not None:
                        raise AssertionError(f"Server exited before readiness: {process.returncode}")
                    try:
                        response = client.get("/health")
                        if response.status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Local server did not become ready within 20 seconds")
                    time.sleep(0.1)
                report["checks"].append({"name": "server_health", "status": response.status_code,
                                         "passed": response.json()["status"] == "ok"})
                assert set(path.name for path in principal_dir.iterdir()) == {"principal.pem", "agent.pub"}
                assert set(path.name for path in agent_dir.iterdir()) == {"agent.pem"}
                assert not list(server_dir.glob("*.pem"))
                assert b"PRIVATE KEY" not in (server_dir / "principal.pub").read_bytes()
                report["checks"].append({"name": "separate_role_credentials", "passed": True,
                                         "server_private_key_files": [],
                                         "principal_reads_agent_public_key_only": True})

                response = client.post("/api/demo/authorize", headers={"X-Demo-Request": "1"}, json={
                    "spending_cap": 60, "per_payment_cap": 30, "valid_for_seconds": 3600,
                })
                assert response.status_code == 404, response.text
                report["checks"].append({"name": "unsigned_demo_controls_disabled",
                                         "status": response.status_code, "passed": True})

                status, authorized = cli("principal.py", "--base-url", base_url,
                                         "--data-dir", str(principal_dir), "authorize")
                assert status == 0, authorized
                policy_id = authorized["policy_id"]
                assert authorized["remaining"] == 60, authorized
                report["policy_id"] = policy_id
                report["checks"].append({"name": "principal_authorizes_signed_policy",
                                         "exit_code": status, "spending_cap": 60,
                                         "per_payment_cap": 30, "passed": True})

                agent_args = [policy_id, "--base-url", base_url,
                              "--agent-key", str(agent_dir / "agent.pem")]
                first_delivery = None
                for index in range(1, 4):
                    exit_code, attempt = cli("agent.py", *agent_args)
                    expected_status = 200 if index < 3 else 403
                    expected_code = "PAID" if index < 3 else "BUDGET_EXCEEDED"
                    assert attempt["challenge_status"] == 402, attempt
                    assert attempt["status"] == expected_status, attempt
                    assert attempt["code"] == expected_code, attempt
                    assert exit_code == (0 if index < 3 else 1), attempt
                    if index == 1:
                        first_delivery = attempt["response"]
                    report["checks"].append({"name": f"agent_payment_{index}",
                                             "challenge_status": attempt["challenge_status"],
                                             "status": attempt["status"], "code": attempt["code"],
                                             "exit_code": exit_code, "passed": True})

                exit_code, revoked = cli("principal.py", "--base-url", base_url,
                                         "--data-dir", str(principal_dir), "revoke", policy_id)
                assert exit_code == 0 and revoked["revoked"] is True, revoked
                report["checks"].append({"name": "principal_revokes_signed_policy",
                                         "exit_code": exit_code, "revoked": True, "passed": True})

                exit_code, attempt = cli("agent.py", *agent_args)
                assert (exit_code, attempt["status"], attempt["code"]) == (1, 403, "REVOKED"), attempt
                report["checks"].append({"name": "agent_payment_after_revocation",
                                         "challenge_status": attempt["challenge_status"],
                                         "status": attempt["status"], "code": attempt["code"],
                                         "exit_code": exit_code, "passed": True})

                # Treat the first successful HTTP response as lost and recover
                # its original receipt/result even after authority is revoked.
                request_id = first_delivery["receipt"]["request_id"]
                exit_code, recovered = cli("agent.py", *agent_args, "--recover", request_id)
                restored = recovered["response"]
                assert exit_code == 0 and recovered["status"] == 200, recovered
                assert restored["receipt"] == first_delivery["receipt"]
                assert restored["data"] == first_delivery["data"]
                assert restored["new_payment"] is False and restored["replayed"] is True
                report["checks"].append({"name": "lost_response_recovered_without_payment",
                                         "status": recovered["status"], "new_payment": False,
                                         "request_id": request_id, "passed": True})

                state = client.get("/api/state").json()
                policy = next(p for p in state["policies"] if p["policy_id"] == policy_id)
                assert (policy["spent"], policy["remaining"], policy["revoked"]) == (50, 10, True), policy
                assert state["totals"] == {"accepted": 2, "denied": 2, "spent": 50}, state["totals"]
                report["final_ledger"] = {"spent": policy["spent"], "remaining": policy["remaining"],
                                          "revoked": policy["revoked"], "totals": state["totals"]}
                report["passed"] = all(check["passed"] for check in report["checks"])
        except Exception as error:
            report["failure"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            report["server_stopped"] = process.poll() is not None
            report["duration_seconds"] = round(time.monotonic() - started, 3)
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "checks": len(report["checks"]),
                      "report": str(output), "server_stopped": report["server_stopped"]}, indent=2))


if __name__ == "__main__":
    main()

