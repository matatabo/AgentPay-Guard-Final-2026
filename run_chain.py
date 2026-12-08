"""Run the keyless Base Sepolia HTTP 402 gateway. Author: MU JIAN."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import uvicorn
from agentpay.chain_api import create_chain_app
from agentpay.evm import base_sepolia_web3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(".runtime/chain/public.json"))
    parser.add_argument("--data-dir", type=Path, default=Path(".runtime/chain/gateway"))
    parser.add_argument("--port", type=int, default=8018)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if config.get("chain_id") != 84532 or not config.get("contract"):
        parser.error("Configure a deployed Base Sepolia contract first: python scripts/deploy_testnet.py")
    web3 = base_sepolia_web3(config["rpc_url"], config.get("submit_rpc", "https://sepolia-sequencer.base.org"))
    app = create_chain_app(web3, config["contract"], config["principal"], config["recipient"],
                           args.data_dir, price_wei=int(config["price_wei"]), confirmations=config.get("confirmations", 2))
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
