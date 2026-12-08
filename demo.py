"""Run the proposal scenarios over real local HTTP. Author: MU JIAN."""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from agentpay.client import PaymentAgent

ROOT = Path(__file__).resolve().parent
DEMO_HEADERS = {"X-Demo-Request": "1"}


def run_demo(base_url: str, data_dir: Path) -> dict:
    with httpx.Client(base_url=base_url, timeout=10, trust_env=False) as owner:
        response = owner.post(
            "/api/demo/authorize",
            headers=DEMO_HEADERS,
            json={"spending_cap": 60, "per_payment_cap": 30, "valid_for_seconds": 3600},
        )
        response.raise_for_status()
        policy_id = response.json()["policy_id"]
        agent = PaymentAgent(base_url, data_dir / "agent.pem")
        try:
            first = agent.pay(policy_id)
            replay = agent.submit(first.envelope)
            second = agent.pay(policy_id)
            overflow = agent.pay(policy_id)
            # Revocation has its own budget, so denial cannot be confused with exhaustion.
            revocation_policy_response = owner.post(
                "/api/demo/authorize", headers=DEMO_HEADERS,
                json={"spending_cap": 100, "per_payment_cap": 30, "valid_for_seconds": 3600},
            )
            revocation_policy_response.raise_for_status()
            revocation_policy_id = revocation_policy_response.json()["policy_id"]
            before_revocation = agent.pay(revocation_policy_id)
            revoke = owner.post(
                "/api/demo/revoke", headers=DEMO_HEADERS, json={"policy_id": revocation_policy_id}
            )
            revoke.raise_for_status()
            revoked = agent.pay(revocation_policy_id)
        finally:
            agent.close()
        state = owner.get("/api/state").json()
        policy = next(p for p in state["policies"] if p["policy_id"] == policy_id)
        revocation_policy = next(p for p in state["policies"] if p["policy_id"] == revocation_policy_id)
        checks = [
            {"name": "HTTP 402 challenge then successful payment", "status": first.status,
             "code": first.code, "passed": first.challenge_status == 402 and first.status == 200},
            {"name": "Successful proof cannot be replayed", "status": replay.status_code,
             "code": replay.json().get("error", {}).get("code"),
             "passed": replay.status_code == 409 and replay.json()["error"]["code"] == "REPLAY"},
            {"name": "Second payment within total cap", "status": second.status,
             "code": second.code, "passed": second.status == 200},
            {"name": "Third payment exceeds 60-unit cap", "status": overflow.status,
             "code": overflow.code, "passed": overflow.status == 403 and overflow.code == "BUDGET_EXCEEDED"},
            {"name": "Payment after committed revocation", "status": revoked.status,
             "code": revoked.code, "passed": revoked.status == 403 and revoked.code == "REVOKED"},
            {"name": "Revocation denies a payment despite sufficient remaining budget",
             "remaining": revocation_policy["remaining"], "spent": revocation_policy["spent"],
             "passed": before_revocation.status == 200 and revocation_policy["remaining"] == 75
                       and revocation_policy["spent"] == 25 and revocation_policy["revoked"] is True},
            {"name": "Rejected attempts did not spend funds", "spent": policy["spent"],
             "remaining": policy["remaining"],
             "passed": policy["spent"] == 50 and policy["remaining"] == 10},
        ]
        for name in ["expired", "replay"]:
            result = owner.post("/api/demo/scenario", headers=DEMO_HEADERS, json={"name": name})
            result.raise_for_status()
            data = result.json()
            checks.append({"name": f"Independent {name} scenario", "passed": data["passed"],
                           "steps": data["steps"]})
        final_state = owner.get("/api/state").json()
        return {
            "author": "MU JIAN", "last_modified_by": "MU JIAN",
            "project": "Capped and Revocable Delegated Payments for AI Agents",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "transport": "real HTTP over loopback",
            "mode": "local-simulation",
            "agent": "deterministic HTTP 402 client; no LLM",
            "policy_id": policy_id,
            "policy": policy,
            "revocation_policy": revocation_policy,
            "checks": checks,
            "passed": all(check["passed"] for check in checks),
            "audit": final_state["audit"],
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="Use a running server instead of starting an isolated one")
    parser.add_argument("--data-dir", type=Path, help="Runtime directory containing agent.pem")
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "demo_results.json")
    args = parser.parse_args()
    process = None
    server_log = None
    try:
        if args.base_url:
            base_url = args.base_url
            data_dir = (args.data_dir or ROOT / ".runtime" / "demo").resolve()
        else:
            data_dir = ROOT / ".runtime" / ("demo-" + uuid.uuid4().hex[:12])
            data_dir.mkdir(parents=True, exist_ok=True)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base_url = f"http://127.0.0.1:{port}"
            server_log = (data_dir / "server.log").open("w", encoding="utf-8")
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "run.py"), "--demo", "--port", str(port), "--data-dir", str(data_dir)],
                cwd=ROOT, stdout=server_log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            with httpx.Client(timeout=0.5, trust_env=False) as probe:
                for _ in range(100):
                    if process.poll() is not None:
                        raise RuntimeError(f"Server exited; inspect {data_dir / 'server.log'}")
                    try:
                        if probe.get(base_url + "/health").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1)
                else:
                    raise RuntimeError("Local server did not become ready")
        result = run_demo(base_url, data_dir)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        for check in result["checks"]:
            print(f"{'PASS' if check['passed'] else 'FAIL'}  {check['name']}")
        print(f"Evidence: {args.output.resolve()}")
        if not result["passed"]:
            raise SystemExit(1)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if server_log is not None:
            server_log.close()


if __name__ == "__main__":
    main()

