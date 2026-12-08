"""Principal signing CLI: reads its own private key and the Agent public key.

Separate role directories are a deployment boundary, not OS sandboxing. Use
separate users or containers/mounts to isolate a malicious Agent process.
"""
from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from agentpay.crypto import load_private_key, load_public_key, public_key_b64, sign_payload

ROOT = Path(__file__).resolve().parent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8017")
    parser.add_argument("--data-dir", type=Path, default=ROOT / ".runtime" / "principal", help="Principal-only identity directory")
    parser.add_argument("--agent-public-key", type=Path, help="Agent public PEM; default: DATA_DIR/agent.pub")
    commands = parser.add_subparsers(dest="command", required=True)
    issue = commands.add_parser("authorize")
    issue.add_argument("--cap", type=int, default=60)
    issue.add_argument("--per-payment", type=int, default=30)
    issue.add_argument("--valid-for", type=int, default=3600)
    revoke = commands.add_parser("revoke")
    revoke.add_argument("policy_id")
    args = parser.parse_args()
    if urlsplit(args.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("This demo CLI only addresses a local prototype")
    try:
        key = load_private_key(args.data_dir / "principal.pem")
    except (FileNotFoundError, ValueError) as error:
        parser.error(f"Principal key unavailable: {error}. Run scripts/init_identities.py first")
    now = int(time.time())
    if args.command == "authorize":
        if not (0 < args.per_payment <= args.cap <= 1_000_000_000_000 and 0 < args.valid_for <= 604800):
            parser.error("Require 0 < per-payment <= cap <= 1e12 and validity 1..604800 seconds")
        try:
            agent_key = load_public_key(args.agent_public_key or args.data_dir / "agent.pub")
        except (FileNotFoundError, ValueError) as error:
            parser.error(f"Agent public key unavailable: {error}")
        payload = {
            "policy_id": str(uuid.uuid4()), "principal_id": "principal-demo", "agent_id": "agent-demo",
            "agent_public_key": public_key_b64(agent_key), "recipient": "merchant-demo",
            "resource": "/paid/insight", "currency": "SIM", "spending_cap": args.cap,
            "per_payment_cap": args.per_payment, "valid_from": now, "expires_at": now + args.valid_for,
        }
        path, domain = "/api/delegations", "delegation:v1"
    else:
        payload = {"policy_id": args.policy_id, "principal_id": "principal-demo",
                   "request_id": str(uuid.uuid4()), "issued_at": now}
        path, domain = f"/api/delegations/{args.policy_id}/revoke", "revoke:v1"
    with httpx.Client(base_url=args.base_url, timeout=10, trust_env=False) as client:
        response = client.post(path, json=sign_payload(key, payload, domain))
        print(json.dumps(response.json(), ensure_ascii=False, indent=2))
        if not response.is_success:
            raise SystemExit(1)


if __name__ == "__main__":
    main()

