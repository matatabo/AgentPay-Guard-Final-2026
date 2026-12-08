"""Pay the fixed API on Base Sepolia using only the agent key. Author: MU JIAN."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import base_sepolia_web3

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy_id")
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--agent-key", type=Path, default=ROOT / ".runtime/chain/agent/agent.key")
    parser.add_argument("--journal", type=Path, default=ROOT / ".runtime/chain/agent/payment_journal.json",
                        help="Private recovery state inside the ignored .runtime directory")
    parser.add_argument("--recover-last", action="store_true", help="Recover the recorded purchase using the same signed transaction")
    parser.add_argument("--base-url", default="http://127.0.0.1:8018")
    args = parser.parse_args()
    if not args.journal.resolve().is_relative_to(ROOT / ".runtime"):
        parser.error("Recovery journals contain raw signed transactions and must stay inside the ignored .runtime directory")
    agent = None
    try:
        config = json.loads(args.config.read_text(encoding="utf-8"))
        web3 = base_sepolia_web3(config["rpc_url"], config.get("submit_rpc", "https://sepolia-sequencer.base.org"))
        agent = ChainPaymentAgent(web3, config, args.agent_key.read_text().strip(),
                                  base_url=args.base_url, journal_path=args.journal)
        result = agent.resume(args.policy_id) if args.recover_last else agent.pay(args.policy_id)
        print(json.dumps(result, indent=2))
        if result["status"] != 200:
            raise SystemExit(1)
    except Exception as error:
        # Do not print RPC exception payloads, key material, raw transactions or
        # the private journal. The journal remains available for a safe retry.
        print(json.dumps({"status": "failed", "error_type": type(error).__name__,
                          "message": "Payment could not complete. Use --recover-last to check any recorded purchase; no replacement payment is created."}, indent=2))
        raise SystemExit(2) from None
    finally:
        if agent is not None:
            agent.close()


if __name__ == "__main__":
    main()
