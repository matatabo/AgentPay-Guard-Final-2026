"""Read public Base Sepolia configuration and funding without signing or sending.

This deliberately has no web3/eth-account dependency. It never opens role keys
or recovery journals, creates identities, estimates transactions, or broadcasts.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
CHAIN_ID = 84532
READ_METHODS = frozenset({"eth_chainId", "eth_getBalance", "eth_gasPrice", "eth_getCode"})
USER_AGENT = "AgentPayGuard-Readiness/1.0"
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}\Z")


class ReadOnlyRpc:
    def __init__(self, url: str, timeout: float = 10):
        parsed = urlsplit(url)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("Invalid RPC URL")
        self.url, self.timeout = url, timeout

    def call(self, method: str, params: list):
        if method not in READ_METHODS:
            raise ValueError("RPC method is outside the read-only allowlist")
        request = Request(self.url, data=json.dumps({"jsonrpc": "2.0", "id": 1,
            "method": method, "params": params}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        with urlopen(request, timeout=self.timeout) as response:
            result = json.load(response)
        if not isinstance(result, dict) or result.get("error") is not None or "result" not in result:
            raise ValueError("RPC response failed")
        return result["result"]


def quantity(value):
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", value):
        raise ValueError("Invalid RPC quantity")
    return int(value, 16)


def inspect(config_path: Path, *, offline=False, rpc_factory=ReadOnlyRpc, timeout=10) -> dict:
    """Return a public report. Reads public.json/artifacts only; stats key paths."""
    config_path = Path(config_path)
    report = {"schema_version": 1, "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "evidence_kind": "testnet_readiness_only", "network": "Base Sepolia", "chain_id": CHAIN_ID,
        "read_only": True, "keys_read": False, "transactions_sent": False,
        "status": "blocked", "blockers": [], "next_steps": [],
        "limitations": ["Key-file presence does not prove that keys match public addresses.",
            "Readiness is not deployment, payment, revocation, or public-testnet success evidence.",
            "Funding allowances are preliminary; gas changes and L1 data fees may require more test ETH."]}

    def block(code, step):
        report["blockers"].append(code)
        if step not in report["next_steps"]:
            report["next_steps"].append(step)

    if config_path.name != "public.json":
        block("PUBLIC_CONFIG_FILENAME_REQUIRED", "Select the public.json configuration; role keys and journals are not valid inputs.")
        return report
    if not config_path.is_file():
        block("MISSING_PUBLIC_CONFIG", "Run python scripts/init_chain_identities.py on the computer that will execute the demo.")
        return report
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError
    except (ValueError, OSError):
        block("INVALID_PUBLIC_CONFIG", "Repair the public JSON configuration; no private files were read.")
        return report
    if type(config.get("chain_id")) is not int or config["chain_id"] != CHAIN_ID:
        block("WRONG_CONFIG_CHAIN", "Use Base Sepolia chain ID 84532; no RPC requests were made.")
        return report
    if type(config.get("confirmations")) is not int or config["confirmations"] < 1:
        block("INVALID_CONFIRMATIONS", "Set a positive integer confirmation count in public.json.")
    identities = {}
    for role, field in (("principal", "principal"), ("agent", "agent"), ("merchant", "recipient")):
        address = config.get(field)
        if not isinstance(address, str) or not ADDRESS.fullmatch(address) or int(address, 16) == 0:
            block("INVALID_" + field.upper() + "_ADDRESS", "Initialize valid public role addresses on the executing computer.")
            continue
        identities[role] = {"address": address}
        if role in {"principal", "agent"}:
            key_present = (config_path.parent / role / (role + ".key")).is_file()
            identities[role]["key_file_present"] = key_present
            if not key_present:
                block("MISSING_" + role.upper() + "_KEY_FILE",
                    "Use this computer's own initialized identities; cloning a repository does not transfer another member's keys.")
    report["identities"] = identities
    if len({v["address"].lower() for v in identities.values()}) != len(identities):
        block("ROLE_ADDRESSES_NOT_DISTINCT", "Use distinct Principal, Agent and merchant addresses.")
    contract = config.get("contract")
    if contract is not None and (not isinstance(contract, str) or not ADDRESS.fullmatch(contract) or int(contract, 16) == 0):
        block("INVALID_CONTRACT_ADDRESS", "Use null for an undeployed contract or a valid deployed address.")
    try:
        raw_price = config["price_wei"]
        if not (type(raw_price) is int or isinstance(raw_price, str) and re.fullmatch(r"[0-9]+", raw_price)):
            raise ValueError
        price = int(raw_price)
        if price <= 0:
            raise ValueError
    except (KeyError, ValueError, TypeError):
        block("INVALID_PRICE", "Set price_wei to a positive integer amount.")
        price = 0
    report["configured_confirmations"] = config.get("confirmations") if type(config.get("confirmations")) is int else None
    report["contract"] = contract if isinstance(contract, str) and ADDRESS.fullmatch(contract) else None
    # Invalid public fields must never be echoed or used in network requests.
    if any(b.startswith("INVALID_") or b == "ROLE_ADDRESSES_NOT_DISTINCT" for b in report["blockers"]):
        return report
    if offline:
        report["rpc_checked"] = False
        report["status"] = "blocked" if report["blockers"] else "offline_configuration_checked"
        report["next_steps"].append("Run python scripts/check_testnet_readiness.py without --offline to check chain, balances and configured runtime code.")
        return report
    try:
        rpc_url = config.get("rpc_url", "https://sepolia.base.org")
        if not isinstance(rpc_url, str):
            raise ValueError
        rpc = rpc_factory(rpc_url, timeout=timeout)
        observed = quantity(rpc.call("eth_chainId", []))
        report.update(rpc_checked=True, observed_chain_id=observed)
        if observed != CHAIN_ID:
            block("WRONG_RPC_CHAIN", "Select a Base Sepolia RPC. No balances or contract were queried.")
            return report
        gas_price = quantity(rpc.call("eth_gasPrice", []))
        if gas_price <= 0:
            raise ValueError
        report["gas_price_wei"] = str(gas_price)
        # Same deployment gas allowance/reserve as deploy_testnet.py, plus this
        # demo's two escrows (4 * API price). Agent gas is a separate allowance.
        principal_allowance = 2_000_000 * gas_price + 6_000_000_000_000 + 4 * price
        agent_allowance = 1_000_000 * gas_price
        for role, allowance in (("principal", principal_allowance), ("agent", agent_allowance)):
            identity = identities[role]
            balance = quantity(rpc.call("eth_getBalance", [identity["address"], "latest"]))
            identity.update(balance_wei=str(balance), preliminary_allowance_wei=str(allowance))
            if balance < allowance:
                block("INSUFFICIENT_" + role.upper() + "_TEST_ETH",
                    "Fund the displayed " + role.capitalize() + " address with free Base Sepolia test ETH; never fund another computer's old role address by assumption.")
        if contract:
            artifact = json.loads((ROOT / "contracts/artifacts/DelegatedPayments.json").read_text(encoding="utf-8"))
            source = (ROOT / "contracts" / artifact["source"]).read_bytes()
            if hashlib.sha256(source).hexdigest() != artifact["sourceSha256"]:
                block("STALE_CONTRACT_ARTIFACT", "Recompile the contract artifact before reviewing the deployment.")
                return report
            runtime = rpc.call("eth_getCode", [contract, "latest"])
            if not isinstance(runtime, str) or runtime.lower() != artifact["deployedBytecode"].lower():
                block("CONTRACT_RUNTIME_MISMATCH", "Review the configured contract and compiled runtime before running a payment demo.")
                return report
            report["runtime_code_matches"] = True
        if not report["blockers"]:
            report["status"] = "ready_for_demo_review" if contract else "ready_for_deployment_preflight"
            report["next_steps"].append("Read docs/RUN_RECOVERY.md; deployment/demo commands separately verify key ownership and transaction evidence.")
            report["next_steps"].append("Run python scripts/deploy_testnet.py (no --broadcast) to perform the signer-aware deployment preflight.")
    except Exception as error:
        # Never include RPC URLs, response bodies, exception text or arbitrary
        # public-config fields; a provider URL may carry an API credential.
        report["error_type"] = type(error).__name__
        if isinstance(error, HTTPError):
            report["http_status"] = error.code
        block("RPC_OR_ARTIFACT_CHECK_FAILED", "Retry this read-only check after checking RPC connectivity and public contract artifacts.")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--offline", action="store_true", help="Check public configuration and key-file presence without network requests")
    parser.add_argument("--timeout", type=float, default=10)
    parser.add_argument("--output", type=Path, help="Optionally save a public JSON report outside .runtime")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("timeout must be positive")
    if args.output and (".runtime" in args.output.resolve().parts or args.output.resolve() == args.config.resolve()):
        parser.error("output must be outside .runtime and must not overwrite the input configuration")
    report = inspect(args.config, offline=args.offline, timeout=args.timeout)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 2 if report["status"] == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
