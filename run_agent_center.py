"""Start the Agent's loopback purchase center. Author: MU JIAN. Last modified by: MU JIAN."""
from contextlib import ExitStack
import argparse
import json
from pathlib import Path
import socket
import sys

import uvicorn

from agentpay.agent_center import create_center_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.center_demo import local_center_agent
from agentpay.evm import base_sepolia_web3
from agentpay.fee_preview import FeeLimits

ROOT = Path(__file__).resolve().parent


def unsigned(value):
    if not value.isascii() or not value.isdecimal():
        raise argparse.ArgumentTypeError("Use a nonnegative integer in wei")
    return int(value)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-demo", action="store_true", help="New disposable local chain; no public sends")
    parser.add_argument("--demo-drop-first-delivery", action="store_true",
                        help="Local demo only: interrupt delivery once to exercise recovery")
    parser.add_argument("--policy-id", help="Existing Base Sepolia delegation")
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--agent-key", type=Path, default=ROOT / ".runtime/chain/agent/agent.key")
    parser.add_argument("--journal", type=Path, default=ROOT / ".runtime/chain/agent/payment_journal.json")
    parser.add_argument("--base-url", default="http://127.0.0.1:8018", help="Fixed configured merchant API")
    parser.add_argument("--port", type=int, default=8026)
    parser.add_argument("--max-fee-wei", type=unsigned, default=10**15)
    parser.add_argument("--max-gas-price-wei", type=unsigned, default=20 * 10**9)
    parser.add_argument("--min-balance-wei", type=unsigned, default=10**13)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if not args.local_demo and not args.policy_id:
        parser.error("Use --local-demo or supply an existing --policy-id")
    if args.local_demo and args.policy_id:
        parser.error("Local demos create their own policy; omit --policy-id")
    if args.demo_drop_first_delivery and not args.local_demo:
        parser.error("Fault injection requires --local-demo")
    if not args.journal.resolve().is_relative_to(ROOT / ".runtime"):
        parser.error("Private journals must stay under the ignored .runtime directory")
    limits = FeeLimits(args.max_fee_wei, args.max_gas_price_wei, args.min_balance_wei)
    with ExitStack() as resources:
        listener = resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", args.port))
        except OSError:
            print(f"Cannot bind 127.0.0.1:{args.port}. Choose another --port.", file=sys.stderr)
            return 1
        # Reserve the requested port before creating any demo setup transactions.
        listener.listen(128)
        listener.setblocking(False)
        try:
            if args.local_demo:
                agent, policy_id = resources.enter_context(local_center_agent(
                    ROOT / ".runtime/agent-center", drop_first_delivery=args.demo_drop_first_delivery))
            else:
                config = json.loads(args.config.read_text(encoding="utf-8"))
                web3 = base_sepolia_web3(config["rpc_url"],
                    config.get("submit_rpc", "https://sepolia-sequencer.base.org"))
                agent = ChainPaymentAgent(web3, config, args.agent_key.read_text().strip(),
                    base_url=args.base_url, journal_path=args.journal)
                resources.callback(agent.close)
                policy_id = args.policy_id
            app = create_center_app(agent, policy_id, limits=limits)
        except Exception as exc:
            print(f"Center setup failed ({type(exc).__name__}); no key or RPC payload is printed.", file=sys.stderr)
            return 2
        print(f"AgentPay purchase center: http://127.0.0.1:{args.port}", flush=True)
        print("Local disposable test ETH; restarting creates a fresh chain." if args.local_demo else
              "Base Sepolia Agent signer: confirm actions in the page; keep the gateway running.", flush=True)
        uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=args.port,
            proxy_headers=False, log_level="warning", access_log=False)).run(sockets=[listener])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
