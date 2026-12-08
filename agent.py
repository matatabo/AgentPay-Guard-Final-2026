"""Request a paid API resource using only the delegated agent credential."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agentpay.client import PaymentAgent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy_id")
    parser.add_argument("--base-url", default="http://127.0.0.1:8017")
    parser.add_argument("--agent-key", type=Path, default=Path(__file__).parent / ".runtime" / "agent" / "agent.pem")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument("--recover", metavar="REQUEST_ID", help="Recover an already settled result; never create a new payment")
    recovery.add_argument("--recover-last", action="store_true", help="Recover the last recorded request for this policy from the Agent journal")
    args = parser.parse_args()
    if urlsplit(args.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("This demo CLI only addresses a local prototype")
    agent = PaymentAgent(args.base_url, args.agent_key)
    try:
        if args.recover or args.recover_last:
            response = agent.recover(args.policy_id, args.recover)
            print(json.dumps({"status": response.status_code, "response": response.json()}, ensure_ascii=False, indent=2))
            if not response.is_success:
                raise SystemExit(1)
            return
        attempt = agent.pay(args.policy_id)
        print(json.dumps({"challenge_status": attempt.challenge_status, "status": attempt.status,
                          "code": attempt.code, "response": attempt.body}, ensure_ascii=False, indent=2))
        if attempt.status != 200:
            raise SystemExit(1)
    except httpx.TransportError as error:
        print(json.dumps({"error": "TRANSPORT_ERROR", "message": str(error),
                          "request_id": agent.last_request_id,
                          "recovery": "Use --recover-last to query the recorded request; this does not create a payment"},
                         ensure_ascii=False, indent=2))
        raise SystemExit(2) from None
    except (OSError, ValueError) as error:
        parser.error(str(error))
    finally:
        agent.close()


if __name__ == "__main__":
    main()

