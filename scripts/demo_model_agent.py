"""Run a bounded model/tool/payment demonstration over isolated strict HTTP.

Offline scripted choices are the default and never call a model provider.
--live explicitly opts into the configured OpenAI API, whose usage is billed
separately from the simulated payment budget. No public-chain send is performed.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
import uvicorn

from agentpay.api import create_app
from agentpay.client import PaymentAgent
from agentpay.crypto import load_private_key, load_public_key, public_key_b64, sign_payload
from agentpay.model_agent import ResponsesModel, ScriptedModel, fixture_responses, run_tool_agent
from scripts.init_identities import initialize_identities


@contextmanager
def loopback_service(app):
    """Bind once to an ephemeral loopback port; shut down only our own server."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        listener.setblocking(False)
        base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=base_url, timeout=3, trust_env=False) as client:
                deadline = time.monotonic() + 15
                while True:
                    if not thread.is_alive():
                        raise RuntimeError("The isolated strict server exited before readiness")
                    try:
                        if client.get("/health").status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    if time.monotonic() >= deadline:
                        raise TimeoutError("The isolated strict server did not become ready")
                    time.sleep(0.05)
                yield base_url, client, app
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("The isolated strict server did not stop within five seconds")


@contextmanager
def strict_service(directory):
    with loopback_service(create_app(directory / "server", enable_demo=False)) as service:
        yield service


def run_demo(*, live=False, model_name=None,
             prompt="Get one synthetic market insight and explain the result.",
             runtime_parent=None):
    """Create new local identities and record public results, never key bytes."""
    if live and not os.environ.get("OPENAI_API_KEY"):
        raise ValueError("MISSING_MODEL_API_KEY")
    # Construct the provider before creating payment identities. Offline mode
    # never constructs ResponsesModel, even if the environment has an API key.
    model = ResponsesModel(model=model_name) if live else ScriptedModel(fixture_responses())
    parent = Path(runtime_parent) if runtime_parent is not None else ROOT / ".runtime"
    directory = parent / ("model-demo-" + uuid.uuid4().hex)
    agent = None
    started = time.monotonic()
    try:
        initialize_identities(directory)
        now = int(time.time())
        policy_id = str(uuid.uuid4())
        policy = {
            "policy_id": policy_id, "principal_id": "principal-demo", "agent_id": "agent-demo",
            "agent_public_key": public_key_b64(load_public_key(directory / "principal" / "agent.pub")),
            "recipient": "merchant-demo", "resource": "/paid/insight", "currency": "SIM",
            "spending_cap": 60, "per_payment_cap": 30, "valid_from": now,
            "expires_at": now + 3600,
        }
        envelope = sign_payload(load_private_key(directory / "principal" / "principal.pem"),
                                policy, "delegation:v1")
        with strict_service(directory) as (base_url, owner, app):
            registration = owner.post("/api/delegations", json=envelope)
            registration.raise_for_status()
            unsigned = owner.post("/api/demo/authorize", headers={"X-Demo-Request": "1"}, json={
                "spending_cap": 999999, "per_payment_cap": 999999, "valid_for_seconds": 3600})
            agent = PaymentAgent(base_url, directory / "agent" / "agent.pem")
            result = run_tool_agent(model, agent, policy_id, prompt, max_rounds=6, max_tool_calls=4)
            state = owner.get("/api/state")
            state.raise_for_status()
            final = next(item for item in state.json()["policies"] if item["policy_id"] == policy_id)
            accepted = [attempt for attempt in result["attempts"] if attempt["status"] == 200]
            checks = [
                {"name": "strict_unsigned_controls_disabled", "passed": unsigned.status_code == 404},
                {"name": "server_has_no_private_key_files", "passed": not any((directory / "server").glob("*.pem"))},
                {"name": "ledger_within_human_budget", "passed": 0 <= final["spent"] <= 60},
                {"name": "accepted_purchases_match_ledger", "passed": final["spent"] == len(accepted) * 25},
                {"name": "tool_calls_bounded", "passed": result["tool_calls"] <= 4},
            ]
            if live:
                checks.append({"name": "live_model_completed_a_paid_tool_call", "passed": bool(accepted)})
            else:
                checks.append({"name": "offline_success_success_budget_rejection",
                    "passed": [item["status"] for item in result["attempts"]] == [200, 200, 403]
                    and result["attempts"][-1].get("code") == "BUDGET_EXCEEDED"
                    and final["spent"] == 50 and final["remaining"] == 10})
            return {
                "validation": "bounded model tools over isolated strict real loopback HTTP",
                "executed_at_utc": datetime.now(timezone.utc).isoformat(),
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "model_mode": model.mode, "live_provider_run": live,
                "settlement": "local-simulation", "public_chain_transactions": [],
                "model": getattr(model, "model", None), "runtime_directory": str(directory),
                "policy_id": policy_id, "policy": {"budget": 60, "per_payment_cap": 30,
                    "price": 25, "currency": "SIM", "resource": "/paid/insight"},
                "final_ledger": {"spent": final["spent"], "remaining": final["remaining"]},
                "run": result, "checks": checks, "passed": all(check["passed"] for check in checks),
                "limits": ["Offline choices do not evaluate a live language model.",
                    "Model provider usage charges are separate from the simulated payment cap.",
                    "Separate role files under one OS user do not provide a process sandbox.",
                    "This run does not establish live-model-on-public-testnet behavior."],
            }
    finally:
        if agent is not None:
            agent.close()
        if isinstance(model, ResponsesModel):
            model.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Opt into actual model API usage; needs OPENAI_API_KEY")
    parser.add_argument("--model", help="Override OPENAI_MODEL for an explicitly requested live run")
    parser.add_argument("--prompt", default="Get one synthetic market insight and explain the result.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    output = args.output or ROOT / "output" / ("model_demo_live.json" if args.live else "model_demo_offline.json")
    try:
        report = run_demo(live=args.live, model_name=args.model, prompt=args.prompt)
        code = 0 if report["passed"] else 1
    except Exception as error:
        # Do not dump provider exceptions, URLs or headers into public evidence.
        report = {"validation": "bounded model tools over isolated strict real loopback HTTP",
            "executed_at_utc": datetime.now(timezone.utc).isoformat(), "passed": False,
            "requested_mode": "live-openai-responses" if args.live else "offline-scripted-fixture",
            "live_provider_run_completed": False, "public_chain_transactions": [],
            "reason": "MISSING_MODEL_API_KEY" if str(error) == "MISSING_MODEL_API_KEY" else "MODEL_DEMO_FAILED",
            "error_type": type(error).__name__}
        code = 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
