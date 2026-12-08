"""Repeat on-chain revocation measurements; local EVM by default. Author: MU JIAN.
Last modified by: MU JIAN.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import hashlib
import math
from pathlib import Path
import socket
import statistics
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eth_account import Account
import httpx
import uvicorn
from web3 import Web3, EthereumTesterProvider

from agentpay.chain_api import RESOURCE, RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import base_sepolia_web3, contract_at, deploy_contract_receipt, policy_state
from agentpay.flow_journal import FlowJournal, FlowPending
from agentpay.gas_fees import summarize_fees, transaction_fee


def sample_fee_report(web3, sample):
    """Enrich original sample receipts after timing, without creating transactions."""
    rows = []
    for name, tx_hash in zip(("grant", "payment", "revoke"), sample["transactions"]):
        item = {"name": name, "transaction_hash": tx_hash}
        try:
            receipt = web3.eth.get_transaction_receipt(tx_hash)
        except Exception:
            # A fee lookup cannot turn a completed latency observation into a
            # replacement run. Missing receipts yield an incomplete fee summary.
            item["gas_fee"] = None
        else:
            item.update(status=int(receipt["status"]), block_number=int(receipt["blockNumber"]),
                        gas_used=int(receipt["gasUsed"]), gas_fee=transaction_fee(web3, receipt))
        rows.append(item)
    return {"transaction_receipts": rows, "gas_fees": summarize_fees(rows)}


class LocalConfirmationClient:
    """Explicitly mine local confirmation blocks before HTTP receipt delivery."""
    def __init__(self, web3, address, confirmations):
        self.web3, self.confirmations = web3, confirmations
        self.client = httpx.Client(base_url=address, timeout=15, trust_env=False)

    def get(self, *args, **kwargs):
        if kwargs.get("headers", {}).get("X-Agent-Payment") and self.confirmations > 1:
            self.web3.provider.ethereum_tester.mine_blocks(self.confirmations - 1)
        return self.client.get(*args, **kwargs)

    def close(self):
        self.client.close()


@contextmanager
def gateway_server(web3, contract, config, directory, *, local):
    app = create_chain_app(web3, contract.address, config["principal"], config["recipient"],
        directory, price_wei=int(config["price_wei"]), confirmations=config["confirmations"], allow_local_evm=local)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0)); listener.listen(128); listener.setblocking(False)
    address = "http://127.0.0.1:" + str(listener.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    try:
        with httpx.Client(timeout=1, trust_env=False) as probe:
            for _ in range(100):
                try:
                    if probe.get(address + "/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("Gateway did not start")
        yield address
    finally:
        server.should_exit = True; thread.join(timeout=5); listener.close()


def measure_sample(web3, contract, principal, account, config, directory, address, *, local):
    journal = FlowJournal(directory, web3, contract, principal, account, config, local=local)
    with journal.locked():
        values = journal.state["values"]
        if "sample_result" in values:
            saved = values["sample_result"]
            if "gas_fees" not in saved or not saved["gas_fees"].get("complete"):
                saved.update(sample_fee_report(web3, saved))
                journal.save()
            return {**saved, "reused_saved_measurement": True}
        policy_id = journal.state["policies"]["revocation"]
        price = int(config["price_wei"])
        granted = journal.execute("benchmark-grant", principal, contract.functions.grant(policy_id,
            account.address, config["recipient"], price, journal.state["valid_from"],
            journal.state["expires_at"], RESOURCE_HASH), value=2 * price)
        agent = ChainPaymentAgent(web3, config, account.key, base_url=address,
            journal_path=Path(directory) / "agent/payments.json", allow_local_evm=local,
            client=LocalConfirmationClient(web3, address, config["confirmations"]) if local else None)
        try:
            purchased = journal.purchase("benchmark-purchase", agent, policy_id)
            if "old_quote" not in values:
                quote = agent.client.get(RESOURCE, params={"policy_id": policy_id}).json()["payment_required"]
                old_call = contract.functions.spend(policy_id, price, quote["challenge_id"])
                old_call.call({"from": account.address})  # Read-only eligibility check before revocation.
                state = policy_state(contract, policy_id)
                values.update(old_quote=quote, remaining_before=str(state["cap"] - state["spent"]), old_call_valid_before=True)
                journal.save()
            fresh_measurement = "benchmark-revoke" not in journal.state["actions"]
            started = time.perf_counter_ns()
            revoked = journal.execute("benchmark-revoke", principal, contract.functions.revoke(policy_id),
                                      collect_fees=False)
            if "revoke_to_inclusion_ms" not in values:
                values["revoke_to_inclusion_ms"] = (time.perf_counter_ns() - started) / 1e6 if fresh_measurement else None
                journal.save()
            if "additional_confirmation_wait_ms" not in values:
                resuming_wait = values.get("confirmation_wait_started", False)
                values["confirmation_wait_started"] = True; journal.save()
                started = time.perf_counter_ns()
                needed = max(0, int(config["confirmations"]) - (web3.eth.block_number - revoked["blockNumber"] + 1))
                if local and needed:
                    web3.provider.ethereum_tester.mine_blocks(needed)
                deadline = time.monotonic() + 90
                while web3.eth.block_number - revoked["blockNumber"] + 1 < config["confirmations"]:
                    if time.monotonic() >= deadline:
                        raise FlowPending("L2 confirmation wait is incomplete; resume the same benchmark")
                    time.sleep(0.5)
                values["additional_confirmation_wait_ms"] = None if resuming_wait else (time.perf_counter_ns() - started) / 1e6
                journal.save()
            old_quote = values["old_quote"]
            try:
                contract.functions.spend(policy_id, price, old_quote["challenge_id"]).call({"from": account.address})
            except Exception as error:
                if "REVOKED" not in str(error):
                    raise FlowPending("Old-challenge rejection could not be verified") from None
                old_rejected = True
            else:
                old_rejected = False
            started = time.perf_counter_ns()
            rejected = agent.pay(policy_id)
            reject_ms = (time.perf_counter_ns() - started) / 1e6
            state = policy_state(contract, policy_id)
            sample = {"policy_id": policy_id, "measured_at_utc": datetime.now(timezone.utc).isoformat(),
                "reused_saved_measurement": False, "remaining_before_revocation_wei": values["remaining_before"],
                "price_wei": str(price), "spent_after_rejection_wei": str(state["spent"]),
                "old_challenge_valid_before": values["old_call_valid_before"],
                "old_challenge_call_rejected_after": old_rejected, "old_challenge_check": "eth_call; no failed transaction broadcast",
                "rejection_status": rejected["status"], "challenge_status": rejected["challenge_status"],
                "denial_stage": "quote", "rejection_code": rejected["body"].get("error", {}).get("code"),
                "revoke_to_inclusion_ms": values["revoke_to_inclusion_ms"],
                "additional_confirmation_wait_ms": values["additional_confirmation_wait_ms"],
                "confirmed_to_rejected_quote_ms": reject_ms,
                "confirmations_observed": web3.eth.block_number - revoked["blockNumber"] + 1,
                "transactions": [Web3.to_hex(granted["transactionHash"]), purchased["transaction_hash"], Web3.to_hex(revoked["transactionHash"])],
                "passed": int(values["remaining_before"]) >= price and state["spent"] == price
                    and old_rejected and rejected["status"] == 403 and rejected["body"]["error"]["code"] == "REVOKED"}
            sample.update(sample_fee_report(web3, sample))
            values["sample_result"] = sample; journal.save()
            return sample
        finally:
            agent.close()


def summarize(samples):
    summary = {}
    for name in ("revoke_to_inclusion_ms", "additional_confirmation_wait_ms", "confirmed_to_rejected_quote_ms"):
        values = sorted(x[name] for x in samples if x[name] is not None)
        if values:
            summary[name] = {"count": len(values), "median_ms": statistics.median(values),
                "p95_ms": values[math.ceil(0.95 * len(values)) - 1], "max_ms": max(values)}
    return summary


def run_samples(web3, contract, principal, account, config, directory, count, *, local, report):
    directory = Path(directory)
    with gateway_server(web3, contract, config, directory / "gateway", local=local) as address:
        for index in range(count):
            sample_directory = directory / f"sample-{index:03d}"
            try:
                sample = measure_sample(web3, contract, principal, account, config,
                    sample_directory, address, local=local)
            except Exception:
                progress = {"index": index, "runtime_directory": str(sample_directory), "transactions": []}
                try:
                    journal = FlowJournal(sample_directory, web3, contract, principal, account, config, local=local)
                    with journal.locked():
                        progress.update(policy_id=journal.state["policies"]["revocation"],
                                        transactions=journal.public_transactions())
                except Exception:
                    progress["checkpoint_readable"] = False
                report["incomplete_sample"] = progress
                raise
            report["samples"].append(sample)
    fee_rows = [row for sample in report["samples"] for row in sample.get("transaction_receipts", [])]
    report.update(summary=summarize(report["samples"]), gas_fees=summarize_fees(fee_rows),
        passed=all(x["passed"] for x in report["samples"]),
        status="completed", chain_id=web3.eth.chain_id, contract=contract.address,
        reused_sample_count=sum(x["reused_saved_measurement"] for x in report["samples"]))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--testnet", action="store_true")
    parser.add_argument("--broadcast", action="store_true")
    parser.add_argument("--samples", type=int)
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--run-dir", type=Path, help="Ignored persistent directory; defaults to chain/benchmark-current")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    count = args.samples if args.samples is not None else (5 if args.testnet else 10)
    if not 1 <= count <= 30:
        parser.error("Use 1..30 measured samples")
    output = args.output or ROOT / "output" / ("base_sepolia_revocation_benchmark.json" if args.testnet else "local_chain_revocation_benchmark.json")
    report = {"author": "MU JIAN", "last_modified_by": "MU JIAN", "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "base-sepolia" if args.testnet else "local-evm", "status": "blocked", "passed": False,
        "requested_samples": count, "samples": [], "summary": {}, "transport": "real loopback HTTP",
        "gateway_component_has_signing_key": False, "demo_orchestrator_holds_role_keys": True, "roles_share_process": True,
        "limits": ["Inclusion metric includes preparation, signing, private checkpoint I/O, send and receipt wait.",
                   "Additional L2 confirmations are not Ethereum L1 finality.",
                   "Resumed incomplete timing intervals are excluded rather than reconstructed.",
                   "Local EVM confirmation blocks are explicitly mined in process and are not public-chain latency.",
                   "The post-revocation request is rejected at quote stage, before a new 402 or transaction."]}
    source_paths = ["agentpay/chain_api.py", "agentpay/chain_client.py", "agentpay/evm.py",
                    "agentpay/flow_journal.py", "contracts/DelegatedPayments.sol",
                    "scripts/benchmark_chain_revocation.py"]
    def fingerprints():
        return {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in source_paths}
    report["source_sha256"] = fingerprints()
    try:
        if args.testnet:
            config = json.loads(args.config.read_text())
            if config.get("chain_id") != 84532 or not config.get("contract"):
                raise ValueError("A verified Base Sepolia deployment is required first")
            if not args.broadcast:
                raise ValueError("Public-network measurements require --testnet --broadcast")
            web3 = base_sepolia_web3(config["rpc_url"], config.get("submit_rpc", "https://sepolia-sequencer.base.org"))
            root = args.config.parent
            principal = Account.from_key((root / "principal/principal.key").read_text().strip())
            account = Account.from_key((root / "agent/agent.key").read_text().strip())
            if principal.address.lower() != config["principal"].lower() or account.address.lower() != config["agent"].lower():
                raise ValueError("Role keys do not match the benchmark configuration")
            contract = contract_at(web3, config["contract"])
            run_samples(web3, contract, principal, account, config, args.run_dir or root / "benchmark-current", count, local=False, report=report)
        else:
            web3 = Web3(EthereumTesterProvider())
            keys = web3.provider.ethereum_tester.backend.account_keys
            principal, account = (Account.from_key(keys[i].to_bytes()) for i in (0, 1))
            contract, deployment = deploy_contract_receipt(web3, principal.address)
            report["deployment"] = {"name": "local-evm-deployment",
                "transaction_hash": Web3.to_hex(deployment["transactionHash"]),
                "status": int(deployment["status"]), "block_number": int(deployment["blockNumber"]),
                "gas_used": int(deployment["gasUsed"]), "gas_fee": transaction_fee(web3, deployment)}
            config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
                "principal": principal.address, "agent": account.address, "recipient": web3.eth.accounts[2],
                "price_wei": "1000000000000", "confirmations": 2}
            with tempfile.TemporaryDirectory(prefix="agentpay-chain-benchmark-") as directory:
                run_samples(web3, contract, principal, account, config, directory, count, local=True, report=report)
    except Exception as error:
        if report.get("incomplete_sample", {}).get("transactions"):
            report["status"] = "pending"
        report["error_type"] = type(error).__name__
        report["message"] = str(error) if isinstance(error, (ValueError, FlowPending)) else "Run incomplete; resume its existing checkpoint"
        report["summary"] = summarize(report["samples"])
    finally:
        fee_rows = [row for sample in report["samples"] for row in sample.get("transaction_receipts", [])]
        fee_rows += report.get("incomplete_sample", {}).get("transactions", [])
        if report.get("deployment"):
            fee_rows.append(report["deployment"])
        report["gas_fees"] = summarize_fees(fee_rows)
        report["source_sha256_after"] = fingerprints()
        report["source_stable_during_run"] = report["source_sha256_after"] == report["source_sha256"]
        if not report["source_stable_during_run"]:
            report.update(status="invalid_source_changed", passed=False)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps({"status": report["status"], "mode": report["mode"], "sample_count": len(report["samples"]),
                          "passed": report["passed"], "summary": report["summary"]}, indent=2))
    if not report["passed"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
