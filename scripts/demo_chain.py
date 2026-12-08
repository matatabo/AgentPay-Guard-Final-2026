"""Run 402 purchases against real EVM bytecode, locally or on Base Sepolia.

Author: MU JIAN. Defaults to an isolated local EVM. Public testnet execution
requires the explicit --testnet --broadcast flags and free test ETH.
Last modified by: MU JIAN.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import socket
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
from scripts.deploy_testnet import atomic_json


def public_receipt(web3, receipt, name):
    return {"name": name, "transaction_hash": Web3.to_hex(receipt["transactionHash"]),
            "block_number": int(receipt["blockNumber"]), "block_hash": Web3.to_hex(receipt["blockHash"]),
            "status": int(receipt["status"]), "gas_used": int(receipt["gasUsed"]), "gas_fee": transaction_fee(web3, receipt)}


def merchant_balance_observation(web3, recipient, journal, final_receipt):
    """Persist this run's historical balance check, without reading latest funds.

    The final recorded transaction fixes the cutoff even when the process exits
    before saving the observation and unrelated receipts arrive before recovery.
    """
    block_number = int(final_receipt["blockNumber"])
    block_hash = Web3.to_hex(final_receipt["blockHash"])

    def canonical_block():
        block = web3.eth.get_block(block_number)
        if Web3.to_hex(block["hash"]).lower() != block_hash.lower():
            raise FlowPending("Merchant balance cutoff is not in the canonical block; saved evidence was preserved")
        return block

    canonical_block()
    before = int(journal.state["merchant_balance_before"])
    values = journal.state["values"]
    saved = values.get("merchant_balance_observation")
    if saved is not None:
        if (not isinstance(saved, dict)
                or saved.get("recipient", "").lower() != recipient.lower()
                or saved.get("block_number") != block_number
                or saved.get("block_hash", "").lower() != block_hash.lower()
                or saved.get("balance_before_wei") != str(before)
                or saved.get("delta_wei") != str(int(saved["balance_at_block_wei"]) - before)):
            raise ValueError("Saved merchant balance observation does not match this run's cutoff or baseline")
        return {**saved, "reused_saved_observation": True}

    try:
        after = web3.eth.get_balance(recipient, block_identifier=block_number)
    except Exception:
        raise FlowPending("Historical merchant balance is unavailable; recovery did not substitute the latest balance") from None
    canonical_block()  # Reject a reorg between selecting the cutoff and reading it.
    observation = {
        "recipient": recipient,
        "block_number": block_number,
        "block_hash": block_hash,
        "balance_before_wei": str(before),
        "balance_at_block_wei": str(after),
        "delta_wei": str(after - before),
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "baseline_source": "merchant_balance_before saved when this run's checkpoint was created",
        "scope": "Historical balance at this run's final transaction block; not the current or latest balance",
    }
    values["merchant_balance_observation"] = observation
    journal.save()
    return {**observation, "reused_saved_observation": False}


def run_flow(web3, contract, principal, agent_account, config, data_dir, *, local, progress=None):
    journal = FlowJournal(data_dir, web3, contract, principal, agent_account, config, local=local)
    with journal.locked():
        try:
            return _run_flow(web3, contract, principal, agent_account, config, data_dir, local=local, journal=journal)
        finally:
            if progress is not None:
                rows = journal.public_transactions()
                progress.update(transactions=rows, gas_fees=summarize_fees(rows),
                    budget_policy_id=journal.state["policies"]["budget"],
                    revocation_policy_id=journal.state["policies"]["revocation"],
                    runtime_directory=str(journal.directory), recovery_checkpoint=True)


def _run_flow(web3, contract, principal, agent_account, config, data_dir, *, local, journal):
    transactions = []
    checks = []
    app = create_chain_app(web3, contract.address, principal.address, config["recipient"],
        data_dir / "gateway", price_wei=int(config["price_wei"]),
        confirmations=config["confirmations"], allow_local_evm=local)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.listen(128)
    listener.setblocking(False)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    payment_agent = None
    try:
        with httpx.Client(timeout=1, trust_env=False) as probe:
            for _ in range(100):
                try:
                    if probe.get(base_url + "/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
            else:
                raise RuntimeError("Gateway did not start")
        payment_agent = ChainPaymentAgent(web3, config, agent_account.key,
            base_url=base_url, allow_local_evm=local, journal_path=data_dir / "agent" / "payments.json")
        price = int(config["price_wei"])

        def grant(cap, name):
            policy_id = journal.state["policies"]["budget" if name == "grant-budget-policy" else "revocation"]
            receipt = journal.execute(name, principal, contract.functions.grant(policy_id,
                agent_account.address, config["recipient"], price, journal.state["valid_from"], journal.state["expires_at"],
                RESOURCE_HASH), value=cap)
            transactions.append(public_receipt(web3, receipt, name))
            return policy_id

        budget_policy = grant(2 * price, "grant-budget-policy")
        first = journal.purchase("first-paid-call", payment_agent, budget_policy)
        second = journal.purchase("second-paid-call", payment_agent, budget_policy)
        checks.append({"name": "402 to real on-chain payment to API delivery",
                       "passed": first["challenge_status"] == 402 and first["status"] == 200 and second["status"] == 200})
        for name, result in (("first-paid-call", first), ("second-paid-call", second)):
            transactions.append(public_receipt(web3, web3.eth.get_transaction_receipt(result["transaction_hash"]), name))
        recovered = payment_agent.submit(first["proof"])
        checks.append({"name": "Same purchased result recovered without another spend",
                       "passed": recovered.status_code == 200 and recovered.json()["recovered"] is True
                                 and recovered.json()["data"] == first["body"]["data"]})
        values = journal.state["values"]
        if "overflow_challenge" not in values:
            values["overflow_challenge"] = "0x" + secrets.token_hex(32); journal.save()
        overflow = journal.execute("over-budget-payment-reverted", agent_account,
            contract.functions.spend(budget_policy, price, values["overflow_challenge"]), expected_status=0)
        transactions.append(public_receipt(web3, overflow, "over-budget-payment-reverted"))
        checks.append({"name": "On-chain over-budget transaction reverted without transferring funds",
                       "passed": policy_state(contract, budget_policy)["spent"] == 2 * price})

        revocation_policy = grant(3 * price, "grant-revocation-policy")
        before_revoke = journal.purchase("payment-before-revocation", payment_agent, revocation_policy)
        transactions.append(public_receipt(web3, web3.eth.get_transaction_receipt(before_revoke["transaction_hash"]), "payment-before-revocation"))
        if "revocation_quote" not in values:
            state_before = policy_state(contract, revocation_policy)
            values["remaining_before_revocation"] = str(state_before["cap"] - state_before["spent"])
            values["revocation_quote"] = payment_agent.client.get(RESOURCE, params={"policy_id": revocation_policy}).json()["payment_required"]
            journal.save()
        remaining_before = int(values["remaining_before_revocation"])
        quote = values["revocation_quote"]
        fresh_revocation_measurement = "principal-revocation" not in journal.state["actions"]
        started = time.perf_counter()
        revoked = journal.execute("principal-revocation", principal, contract.functions.revoke(revocation_policy),
                                  collect_fees=False)
        revocation_wait_ms = (time.perf_counter() - started) * 1000 if fresh_revocation_measurement else None
        transactions.append(public_receipt(web3, revoked, "principal-revocation"))
        attempted = journal.execute("old-challenge-after-revocation-reverted", agent_account,
            contract.functions.spend(revocation_policy, price, quote["challenge_id"]), expected_status=0)
        transactions.append(public_receipt(web3, attempted, "old-challenge-after-revocation-reverted"))
        denied = payment_agent.pay(revocation_policy)
        after_state = policy_state(contract, revocation_policy)
        checks.append({"name": "Revocation blocks an old challenge despite sufficient remaining escrow",
            "remaining_before_wei": str(remaining_before), "price_wei": str(price),
            "passed": before_revoke["status"] == 200 and remaining_before >= price
                and after_state["spent"] == price and after_state["revoked"]
                and denied["status"] == 403 and denied["body"]["error"]["code"] == "REVOKED"})
        observation = merchant_balance_observation(web3, config["recipient"], journal, attempted)
        merchant_delta = int(observation["delta_wei"])
        checks.append({"name": "Only the three accepted calls transferred merchant funds",
                       "merchant_delta_wei": str(merchant_delta),
                       "measurement_block_number": observation["block_number"],
                       "measurement_block_hash": observation["block_hash"],
                       "measurement_scope": observation["scope"],
                       "passed": merchant_delta == 3 * price})
        return {"checks": checks, "transactions": transactions, "gas_fees": summarize_fees(transactions), "passed": all(c["passed"] for c in checks),
                "budget_policy_id": budget_policy, "revocation_policy_id": revocation_policy,
                "merchant_balance_observation": observation,
                "revocation_wait_for_inclusion_ms": round(revocation_wait_ms, 3) if revocation_wait_ms is not None else None,
                "fresh_revocation_measurement": fresh_revocation_measurement,
                "timing_note": "Illustrative fresh step wait; a resumed transaction has null timing rather than a receipt-lookup measurement",
                "transport": "real HTTP over IPv4 loopback", "gateway_component_has_signing_key": False,
                "demo_orchestrator_holds_role_keys": True, "roles_share_process": True,
                "recovery_checkpoint": True,
                "gas_note": "Agent transaction gas is separate from the Principal's escrow payment cap"}
    finally:
        if payment_agent:
            payment_agent.close()
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--testnet", action="store_true")
    parser.add_argument("--broadcast", action="store_true")
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--run-dir", type=Path, help="Resume a particular ignored testnet run directory")
    parser.add_argument("--new-run", action="store_true", help="Explicitly create another funded testnet experiment")
    args = parser.parse_args()
    output = args.output or ROOT / "output" / ("base_sepolia_demo.json" if args.testnet else "local_evm_demo.json")
    report = {"author": "MU JIAN", "last_modified_by": "MU JIAN",
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "base-sepolia" if args.testnet else "local-evm", "passed": False, "status": "blocked"}
    try:
        if args.testnet:
            config = json.loads(args.config.read_text())
            if config.get("chain_id") != 84532 or not config.get("contract"):
                raise ValueError("Deploy the Base Sepolia contract first; see output/base_sepolia_deployment.json")
            if not args.broadcast:
                raise ValueError("Testnet execution requires --testnet --broadcast")
            web3 = base_sepolia_web3(config["rpc_url"], config.get("submit_rpc", "https://sepolia-sequencer.base.org"))
            if web3.eth.chain_id != 84532:
                raise ValueError("RPC is not Base Sepolia")
            contract = contract_at(web3, config["contract"])
            key_root = args.config.parent
            principal = Account.from_key((key_root / "principal/principal.key").read_text().strip())
            agent_account = Account.from_key((key_root / "agent/agent.key").read_text().strip())
            if principal.address.lower() != config["principal"].lower() or agent_account.address.lower() != config["agent"].lower():
                raise ValueError("Role keys do not match the public configuration")
            pointer = key_root / "demo-active.json"
            if args.run_dir:
                data_dir = args.run_dir
            elif args.new_run or not pointer.exists():
                data_dir = key_root / ("demo-" + secrets.token_hex(4))
                atomic_json(pointer, {"directory": str(data_dir.resolve())}, private=True)
            else:
                data_dir = Path(json.loads(pointer.read_text())["directory"])
            report.update(chain_id=84532, contract=contract.address)
            report.update(run_flow(web3, contract, principal, agent_account, config, data_dir, local=False, progress=report))
        else:
            provider = EthereumTesterProvider()
            web3 = Web3(provider)
            principal = Account.from_key(provider.ethereum_tester.backend.account_keys[0].to_bytes())
            agent_account = Account.from_key(provider.ethereum_tester.backend.account_keys[1].to_bytes())
            contract, receipt = deploy_contract_receipt(web3, principal.address)
            config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
                "principal": principal.address, "agent": agent_account.address,
                "recipient": web3.eth.accounts[2], "price_wei": "1000000000000", "confirmations": 1}
            report.update(chain_id=web3.eth.chain_id, contract=contract.address,
                          deployment=public_receipt(web3, receipt, "local-evm-deployment"),
                          evidence_limit="Isolated Py-EVM execution; these hashes are not public Base Sepolia transactions")
            with tempfile.TemporaryDirectory(prefix="agentpay-evm-") as directory:
                report.update(run_flow(web3, contract, principal, agent_account, config, Path(directory), local=True, progress=report))
        report["status"] = "passed" if report["passed"] else "failed"
    except Exception as error:
        report["failure_type"] = type(error).__name__
        report["status"] = "pending" if report.get("transactions") else "blocked"
        report["message"] = str(error)[:300] if isinstance(error, (ValueError, FlowPending)) else "Execution failed; rerun the same saved checkpoint to recover without replacement transactions"
        raise
    finally:
        # Include the separate local deployment and any known partial-run fees.
        fee_rows = report.get("transactions", []) + ([report["deployment"]] if report.get("deployment") else [])
        report["gas_fees"] = summarize_fees(fee_rows)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"status": report["status"], "passed": report["passed"], "mode": report["mode"],
                          "checks": len(report.get("checks", [])), "report": str(output)}, indent=2))


if __name__ == "__main__":
    main()
