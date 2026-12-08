"""Measure signed revocation over real loopback HTTP, without blockchain claims.

Author: MU JIAN
Last modified by: MU JIAN

Each isolated authorization pays 25 of its 100 SIM budget before revocation.
The first post-confirmation attempt uses a proof signed before revocation;
a subsequent attempt exercises a fresh 402/sign/retry flow. Both must fail
with REVOKED while 75 SIM remains. All measurements use perf_counter_ns.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import platform
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid

import httpx
from cryptography.hazmat.primitives import serialization

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentpay.client import PaymentAgent
from agentpay.crypto import public_key_b64, sign_payload


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def summarize(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median_ms": round(statistics.median(ordered), 6),
        "p95_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 6),
        "max_ms": round(ordered[-1], 6),
    }


def run_sample(client: httpx.Client, agent: PaymentAgent, principal_key, number: int) -> dict:
    now = int(time.time())
    policy_id = str(uuid.uuid4())
    policy = {
        "policy_id": policy_id,
        "principal_id": "principal-demo",
        "agent_id": "agent-demo",
        "agent_public_key": public_key_b64(agent.key),
        "recipient": "merchant-demo",
        "resource": "/paid/insight",
        "currency": "SIM",
        "spending_cap": 100,
        "per_payment_cap": 30,
        "valid_from": now,
        "expires_at": now + 3600,
    }
    registered = client.post("/api/delegations", json=sign_payload(principal_key, policy, "delegation:v1"))
    require(registered.status_code == 201, f"Authorization failed: {registered.status_code}")
    paid = agent.pay(policy_id)
    require((paid.challenge_status, paid.status, paid.code) == (402, 200, "PAID"),
            "The authorization must permit a payment before revocation")

    state_response = client.get("/api/state")
    state_response.raise_for_status()
    before = next(p for p in state_response.json()["policies"] if p["policy_id"] == policy_id)
    price = paid.body["receipt"]["amount"]
    require((before["spent"], before["remaining"], before["revoked"]) == (25, 75, False),
            "Unexpected ledger before revocation")
    require(before["remaining"] >= price, "The pending payment must still be affordable")

    challenge_response = client.get("/paid/insight")
    require(challenge_response.status_code == 402, "Expected a pending 402 challenge")
    quote = challenge_response.json()["payment_required"]
    pending = sign_payload(agent.key, {
        "policy_id": policy_id,
        "agent_id": "agent-demo",
        "request_id": str(uuid.uuid4()),
        "challenge_id": quote["challenge_id"],
        "recipient": quote["recipient"],
        "resource": quote["resource"],
        "amount": quote["amount"],
        "currency": quote["currency"],
        "issued_at": int(time.time()),
    }, "payment:v1")
    revocation = sign_payload(principal_key, {
        "policy_id": policy_id,
        "principal_id": "principal-demo",
        "request_id": str(uuid.uuid4()),
        "issued_at": int(time.time()),
    }, "revoke:v1")

    revoke_start = time.perf_counter_ns()
    revoked = client.post(f"/api/delegations/{policy_id}/revoke", json=revocation)
    revoke_ack = time.perf_counter_ns()
    require(revoked.status_code == 200 and revoked.json().get("revoked") is True,
            "Revocation did not receive a successful committed response")

    denial_start = time.perf_counter_ns()
    denied = agent.submit(pending)
    denial_end = time.perf_counter_ns()
    require((denied.status_code, denied.json().get("error", {}).get("code")) == (403, "REVOKED"),
            "The first pre-signed payment after revocation confirmation was not rejected")

    fresh_start = time.perf_counter_ns()
    fresh = agent.pay(policy_id)
    fresh_end = time.perf_counter_ns()
    require((fresh.challenge_status, fresh.status, fresh.code) == (402, 403, "REVOKED"),
            "A fresh 402 flow after revocation was not rejected")
    state_response = client.get("/api/state")
    state_response.raise_for_status()
    after = next(p for p in state_response.json()["policies"] if p["policy_id"] == policy_id)
    require((after["spent"], after["remaining"], after["revoked"]) == (25, 75, True),
            "A rejected payment changed the ledger")

    return {
        "sample": number,
        "policy_id": policy_id,
        "budget_sim": 100,
        "price_sim": price,
        "spent_before_revocation_sim": before["spent"],
        "remaining_before_revocation_sim": before["remaining"],
        "pending_proof_signed_before_revocation": True,
        "revocation_status": revoked.status_code,
        "first_post_confirmation_status": denied.status_code,
        "first_post_confirmation_code": "REVOKED",
        "fresh_402_status": fresh.challenge_status,
        "fresh_payment_status": fresh.status,
        "fresh_payment_code": fresh.code,
        "spent_after_rejections_sim": after["spent"],
        "remaining_after_rejections_sim": after["remaining"],
        "revocation_http_round_trip_ms": (revoke_ack - revoke_start) / 1_000_000,
        "first_denial_http_round_trip_ms": (denial_end - denial_start) / 1_000_000,
        "confirmation_to_first_denial_ms": (denial_end - revoke_ack) / 1_000_000,
        "fresh_402_flow_to_denial_ms": (fresh_end - fresh_start) / 1_000_000,
        "passed": True,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "revocation_benchmark.json")
    args = parser.parse_args()
    if args.samples < 1 or args.warmup < 0:
        parser.error("Require samples >= 1 and warmup >= 0")

    started = time.perf_counter_ns()
    source_paths = ["agentpay/engine.py", "agentpay/api.py", "agentpay/client.py", "run.py",
                    "scripts/benchmark_revocation.py"]
    report = {
        "author": "MU JIAN",
        "last_modified_by": "MU JIAN",
        "experiment": "Committed revocation at a local trusted payment gateway",
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "local-simulation",
        "transport": "real HTTP over IPv4 loopback; one server worker; reused HTTP connections",
        "server_demo_mode": True,
        "request_interfaces": "principal-signed /api/delegations and /revoke; agent-signed /paid/insight",
        "timing_clock": "time.perf_counter_ns (monotonic)",
        "sample_count_requested": args.samples,
        "warmup_count_requested": args.warmup,
        "percentile_method": "nearest-rank: sorted_values[ceil(0.95 * N) - 1]",
        "environment": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "logical_cpu_count": os.cpu_count(),
            "sqlite": sqlite3.sqlite_version,
            "packages": {name: version(name) for name in ("fastapi", "uvicorn", "httpx", "cryptography")},
        },
        "source_sha256": {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in source_paths},
        "interpretation_limits": [
            "Local trusted-gateway HTTP latency; not blockchain revocation, propagation, or finality latency.",
            "A successful revoke HTTP response follows the SQLite transaction commit; commit time is not separately instrumented.",
            "Confirmation-to-first-denial includes response decoding and the next local HTTP request; it is not a polling-based propagation bound.",
            "Sequential policies in one temporary database; not a concurrency, distributed-load, or adversarial-network benchmark.",
            "Demo mode initializes synthetic keys on the same host; measured requests still use the signed interfaces.",
        ],
        "warmup_samples": [],
        "samples": [],
        "passed": False,
    }
    failure = None
    try:
        with tempfile.TemporaryDirectory(prefix="agentpay-revocation-") as runtime:
            data_dir = Path(runtime)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            base_url = f"http://127.0.0.1:{port}"
            with (data_dir / "server.log").open("w", encoding="utf-8") as log:
                process = subprocess.Popen(
                    [sys.executable, str(ROOT / "run.py"), "--demo", "--port", str(port),
                     "--data-dir", str(data_dir)],
                    cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                try:
                    with httpx.Client(base_url=base_url, timeout=10, trust_env=False) as client:
                        deadline = time.monotonic() + 15
                        while True:
                            if process.poll() is not None:
                                raise RuntimeError("Benchmark server exited before readiness; run.py must support --demo")
                            try:
                                response = client.get("/health")
                                if response.status_code == 200:
                                    break
                            except httpx.TransportError:
                                pass
                            if time.monotonic() >= deadline:
                                raise TimeoutError("Benchmark server did not become ready within 15 seconds")
                            time.sleep(0.05)
                        require(response.json().get("mode") == "local-simulation", "Unexpected server mode")
                        principal_key = serialization.load_pem_private_key(
                            (data_dir / "principal.pem").read_bytes(), password=None)
                        agent = PaymentAgent(base_url, data_dir / "agent.pem")
                        try:
                            for number in range(1, args.warmup + args.samples + 1):
                                sample = run_sample(client, agent, principal_key, number)
                                destination = "warmup_samples" if number <= args.warmup else "samples"
                                sample["sample"] = number if destination == "warmup_samples" else number - args.warmup
                                report[destination].append(sample)
                        finally:
                            agent.close()
                finally:
                    if process.poll() is None:
                        process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                    report["server_stopped"] = process.poll() is not None
        metrics = ("revocation_http_round_trip_ms", "first_denial_http_round_trip_ms",
                   "confirmation_to_first_denial_ms", "fresh_402_flow_to_denial_ms")
        report["summary"] = {
            name: summarize([sample[name] for sample in report["samples"]]) for name in metrics
        }
        report["source_sha256_after_run"] = {
            path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in source_paths
        }
        report["source_files_unchanged_during_run"] = report["source_sha256"] == report["source_sha256_after_run"]
        require(report["source_files_unchanged_during_run"], "Source files changed during the experiment; rerun on a stable source state")
        report["passed"] = (len(report["samples"]) == args.samples
                            and len(report["warmup_samples"]) == args.warmup
                            and all(s["passed"] for s in report["samples"] + report["warmup_samples"]))
    except Exception as error:
        report["failure"] = f"{type(error).__name__}: {error}"
        failure = error
    finally:
        report["sample_count_completed"] = len(report["samples"])
        report["warmup_count_completed"] = len(report["warmup_samples"])
        report["duration_seconds"] = round((time.perf_counter_ns() - started) / 1_000_000_000, 6)
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "samples": len(report["samples"]),
                      "warmup": len(report["warmup_samples"]), "summary": report.get("summary", {}),
                      "report": str(args.output.resolve())}, ensure_ascii=False, indent=2))
    if failure is not None:
        raise SystemExit(report["failure"])
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
