"""Create fresh test-only EVM identities without displaying private keys. Author: MU JIAN."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from eth_account import Account


def initialize(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    config = {"chain_id": 84532, "rpc_url": "https://sepolia.base.org",
              "submit_rpc": "https://sepolia-sequencer.base.org", "contract": None,
              "price_wei": "1000000000000", "confirmations": 2}
    public_file = root / "public.json"
    if public_file.exists():
        config.update(json.loads(public_file.read_text(encoding="utf-8")))
    for role in ("principal", "agent", "merchant"):
        directory = root / role
        directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            directory.chmod(0o700)
        key_file = directory / (role + ".key")
        if not key_file.exists():
            key = Account.create().key
            descriptor = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                stream.write("0x" + key.hex().removeprefix("0x") + "\n")
        account = Account.from_key(key_file.read_text().strip())
        field = "recipient" if role == "merchant" else role
        if config.get(field) and config[field].lower() != account.address.lower():
            raise ValueError("Existing public configuration and role key disagree; identity was not overwritten")
        config[field] = account.address
    public_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(".runtime/chain"))
    args = parser.parse_args()
    config = initialize(args.root)
    print(json.dumps({"chain_id": 84532, "principal": config["principal"], "agent": config["agent"],
                     "recipient": config["recipient"], "config": str(args.root / "public.json"),
                     "next": "Fund principal and agent with free Base Sepolia test ETH; then run scripts/deploy_testnet.py"}, indent=2))


if __name__ == "__main__":
    main()
