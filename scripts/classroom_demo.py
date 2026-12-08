"""Small classroom launcher around the existing strict service and Agent CLIs.

All choices are offline fixtures. Each scenario creates a fresh SIM policy.
Start is a foreground service: keep its terminal open, and stop with Ctrl+C.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import httpx
from scripts.init_identities import initialize_identities

RUNTIME = ROOT / ".runtime/classroom-demo"
OUTPUT = ROOT / "output/classroom_demo_20261121"


def call_json(*arguments):
    completed = subprocess.run([sys.executable, "-X", "utf8", *map(str, arguments)],
        cwd=ROOT, capture_output=True, encoding="utf-8")
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or completed.stdout.strip())
    return json.loads(completed.stdout)


def initialize():
    required = ["principal/principal.pem", "principal/agent.pub", "agent/agent.pem", "server/principal.pub"]
    if all((RUNTIME / item).is_file() for item in required):
        return
    initialize_identities(RUNTIME)


def state(base_url):
    with httpx.Client(base_url=base_url, timeout=5, trust_env=False) as client:
        response = client.get("/api/state")
        response.raise_for_status()
        result = response.json()
    if result.get("mode") != "local-simulation":
        raise RuntimeError("Unexpected service. Use the same port as the Start terminal.")
    return result


def authorize(base_url, cap):
    return call_json("principal.py", "--base-url", base_url, "--data-dir", RUNTIME / "principal",
                     "authorize", "--cap", cap, "--per-payment", 30)["policy_id"]


def model(base_url, policy_id):
    return call_json("model_agent.py", policy_id, "--base-url", base_url,
                     "--agent-key", RUNTIME / "agent/agent.pem")


def buy(base_url, policy_id):
    return call_json("agent.py", policy_id, "--base-url", base_url,
                     "--agent-key", RUNTIME / "agent/agent.pem")


def policy_state(base_url, policy_id):
    return next(item for item in state(base_url)["policies"] if item["policy_id"] == policy_id)


def write_report(name, report):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    path = OUTPUT / (name + "-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                     + "-" + uuid.uuid4().hex[:6] + ".json")
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print("Evidence:", path.relative_to(ROOT), flush=True)


def scenario(action, base_url):
    state(base_url)
    if action == "Budget":
        print("OWNER: grant 60 SIM total, 30 SIM per payment; API price is 25 SIM.", flush=True)
        policy_id = authorize(base_url, 60)
        print("AGENT: run the fixed offline tool choices automatically.", flush=True)
        result = model(base_url, policy_id)
        for index, attempt in enumerate(result["attempts"], 1):
            print(f"  Purchase {index}: HTTP {attempt['status']} {attempt.get('code', '')}", flush=True)
        final = policy_state(base_url, policy_id)
        passed = ([item["status"] for item in result["attempts"]] == [200, 200, 403]
                  and result["attempts"][-1].get("code") == "BUDGET_EXCEEDED"
                  and result["stopped"] == "payment_denied"
                  and final["spent"] == 50 and final["remaining"] == 10)
        report = {"scenario": "budget", "policy_id": policy_id, "model_run": result,
                  "final_ledger": final, "passed": passed}
    else:
        print("OWNER: grant a separate 100 SIM policy; API price is 25 SIM.", flush=True)
        policy_id = authorize(base_url, 100)
        purchase = buy(base_url, policy_id)
        before = policy_state(base_url, policy_id)
        print(f"AGENT: purchase HTTP {purchase['status']}; {before['remaining']} SIM remains.", flush=True)
        revocation = call_json("principal.py", "--base-url", base_url,
            "--data-dir", RUNTIME / "principal", "revoke", policy_id)
        print("OWNER: revocation accepted. AGENT: try another purchase.", flush=True)
        result = model(base_url, policy_id)
        for attempt in result["attempts"]:
            print(f"  Purchase after revocation: HTTP {attempt['status']} {attempt.get('code', '')}", flush=True)
        final = policy_state(base_url, policy_id)
        passed = (purchase["status"] == 200 and before["remaining"] == 75
                  and revocation["revoked"] is True
                  and [item["status"] for item in result["attempts"]] == [403]
                  and result["attempts"][0].get("code") == "REVOKED"
                  and result["stopped"] == "payment_denied"
                  and final["revoked"] is True and final["remaining"] == 75)
        report = {"scenario": "revocation", "policy_id": policy_id, "first_purchase": purchase,
                  "remaining_before_revocation": before["remaining"], "revocation": revocation,
                  "model_run_after_revocation": result, "final_ledger": final, "passed": passed}
    report.update(executed_at_utc=datetime.now(timezone.utc).isoformat(),
                  settlement="local-simulation", model_mode="offline-scripted-fixture",
                  live_provider_run=False, public_chain_transactions=[])
    write_report(action.lower(), report)
    print(f"LEDGER: spent={final['spent']} SIM, remaining={final['remaining']} SIM", flush=True)
    print("HOST: stopped=" + result["stopped"], flush=True)
    print("PASS" if passed else "FAIL", flush=True)
    print("Refresh the dashboard:", base_url, flush=True)
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["Start", "Budget", "Revoke", "Status", "Chain"])
    parser.add_argument("--port", type=int, default=8018)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Port must be 1..65535")
    base_url = f"http://127.0.0.1:{args.port}"
    if args.action == "Start":
        initialize()
        print("STRICT local service and read-only dashboard:", base_url, flush=True)
        print("Keep this terminal open. Run Budget or Revoke in a second terminal.", flush=True)
        print("Local SIM settlement; offline model choices. Stop with Ctrl+C.", flush=True)
        return subprocess.call([sys.executable, "-X", "utf8", str(ROOT / "run.py"),
            "--port", str(args.port), "--data-dir", str(RUNTIME / "server")], cwd=ROOT)
    if args.action == "Chain":
        print("Offline model -> real HTTP 402 -> local Solidity contract (Py-EVM).", flush=True)
        evidence = OUTPUT / ("local-chain-" + uuid.uuid4().hex[:8] + ".json")
        result = call_json("scripts/demo_model_chain.py", "--output", evidence)
        for check in result.get("checks", []):
            print(("PASS " if check["passed"] else "FAIL ") + check["name"], flush=True)
        print("Contract:", result.get("contract"), flush=True)
        print("Verified API deliveries:", result.get("verified_delivery_count"), flush=True)
        print("Evidence:", evidence.relative_to(ROOT), flush=True)
        print("Local EVM only; no public transactions or model-provider calls.", flush=True)
        return 0 if result["passed"] else 1
    if args.action == "Status":
        result = state(base_url)
        print(json.dumps({"price": result["price"], "currency": result["currency"],
            "policies": [{k: item[k] for k in ["policy_id", "spending_cap", "spent", "remaining", "revoked"]}
                         for item in result["policies"]]}, indent=2))
        return 0
    return scenario(args.action, base_url)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except httpx.TransportError:
        print("Service unavailable. First keep 'local-agent-demo.ps1 -Action Start' running on the same port.", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:
        raise SystemExit(0)
