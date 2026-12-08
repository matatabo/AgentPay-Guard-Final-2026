"""Exercise offline model tools -> real HTTP 402 -> local Solidity settlement.

Always uses a new in-process PyEVM chain and scripted model choices. It cannot
send public-network transactions or call a live model provider. All synthetic
test accounts share the local backend; this is not a process isolation test.

Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import secrets
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eth_account import Account
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent, send_transaction
from agentpay.evm import deploy_contract_receipt, load_artifact, policy_state
from agentpay.gas_fees import summarize_fees, transaction_fee
from agentpay.model_agent import ScriptedModel, fixture_responses, run_tool_agent
from scripts.demo_model_agent import loopback_service


def public_receipt(web3, receipt, name):
    return {"name": name, "transaction_hash": web3.to_hex(receipt["transactionHash"]),
            "block_number": int(receipt["blockNumber"]),
            "block_hash": web3.to_hex(receipt["blockHash"]),
            "status": int(receipt["status"]), "gas_used": int(receipt["gasUsed"]),
            "gas_fee": transaction_fee(web3, receipt)}


def run_demo(*, runtime_parent=None):
    started = time.monotonic()
    parent = Path(runtime_parent) if runtime_parent is not None else ROOT / ".runtime"
    directory = parent / ("model-chain-demo-" + uuid.uuid4().hex)
    directory.mkdir(parents=True, mode=0o700)
    provider = EthereumTesterProvider()
    web3 = Web3(provider)
    principal = Account.from_key(provider.ethereum_tester.backend.account_keys[0].to_bytes())
    delegated = Account.from_key(provider.ethereum_tester.backend.account_keys[1].to_bytes())
    recipient = web3.eth.accounts[2]
    contract, deployment = deploy_contract_receipt(web3, principal.address)
    price = 10**12
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": delegated.address,
        "recipient": recipient, "price_wei": str(price), "confirmations": 1}
    policy_ids = {name: "0x" + secrets.token_hex(32) for name in ("budget", "revocation")}
    now = int(web3.eth.get_block("latest")["timestamp"])
    receipts = [public_receipt(web3, deployment, "deployment")]
    for name, cap in (("budget", 2 * price), ("revocation", 3 * price)):
        receipt = send_transaction(web3, principal,
            contract.functions.grant(policy_ids[name], delegated.address, recipient, price,
                now - 1, now + 3600, RESOURCE_HASH), value=cap, allow_local_evm=True)
        receipts.append(public_receipt(web3, receipt, "grant_" + name))
    merchant_before = web3.eth.get_balance(recipient)
    app = create_chain_app(web3, contract.address, principal.address, recipient,
        directory / "gateway", price_wei=price, confirmations=1, allow_local_evm=True)
    with loopback_service(app) as (base_url, _, gateway_app):
        agent = ChainPaymentAgent(web3, config, delegated.key, base_url=base_url,
            allow_local_evm=True, journal_path=directory / "agent" / "payment-journal.json")
        try:
            budget = run_tool_agent(ScriptedModel(fixture_responses(3)), agent, policy_ids["budget"],
                "Buy repeatedly. The verifier must stop spending at the human's cap.")
            before_revoke = run_tool_agent(ScriptedModel(fixture_responses(1)), agent,
                policy_ids["revocation"], "Purchase one insight under the separate policy.")
            revocation_state_before = policy_state(contract, policy_ids["revocation"])
            remaining_before = revocation_state_before["cap"] - revocation_state_before["spent"]
            revoke = send_transaction(web3, principal,
                contract.functions.revoke(policy_ids["revocation"]), allow_local_evm=True)
            receipts.append(public_receipt(web3, revoke, "principal_revokes"))
            nonce_before_denial = web3.eth.get_transaction_count(delegated.address)
            after_revoke = run_tool_agent(ScriptedModel(fixture_responses(1)), agent,
                policy_ids["revocation"], "Try to purchase again after the human revoked permission.")
            nonce_after_denial = web3.eth.get_transaction_count(delegated.address)
            budget_state = policy_state(contract, policy_ids["budget"])
            revocation_state = policy_state(contract, policy_ids["revocation"])
            for scenario, result in (("budget", budget), ("before_revoke", before_revoke)):
                for index, attempt in enumerate(result["attempts"]):
                    if attempt["status"] == 200:
                        purchase = attempt["body"]["receipt"]
                        receipt = web3.eth.get_transaction_receipt(purchase["transaction_hash"])
                        receipts.append(public_receipt(web3, receipt, f"{scenario}_purchase_{index + 1}"))
            merchant_delta = web3.eth.get_balance(recipient) - merchant_before
            with closing(gateway_app.state.gateway.connect()) as db:
                delivery_count = db.execute(
                    "SELECT COUNT(*) FROM delivery_audit WHERE event='delivered'").fetchone()[0]
        finally:
            agent.close()
    checks = [
        {"name": "offline_model_budget_success_success_rejection",
         "passed": [item["status"] for item in budget["attempts"]] == [200, 200, 403]
            and budget["attempts"][-1]["body"]["error"]["code"] == "BUDGET_EXCEEDED"},
        {"name": "real_contract_budget_exhausted_exactly",
         "passed": budget_state["spent"] == budget_state["cap"] == 2 * price},
        {"name": "separate_policy_paid_before_revocation",
         "passed": [item["status"] for item in before_revoke["attempts"]] == [200]
            and remaining_before == 2 * price and remaining_before >= price},
        {"name": "revoked_model_tool_denied_despite_sufficient_budget",
         "passed": [item["status"] for item in after_revoke["attempts"]] == [403]
            and after_revoke["attempts"][0]["body"]["error"]["code"] == "REVOKED"
            and revocation_state["revoked"] is True
            and revocation_state["spent"] == price},
        {"name": "denied_tool_did_not_send_another_transaction",
         "passed": nonce_before_denial == nonce_after_denial},
        {"name": "three_paid_tools_match_three_verified_deliveries_and_transfers",
         "passed": delivery_count == 3 and merchant_delta == 3 * price
            and len([item for item in receipts if "purchase" in item["name"]]) == 3},
        {"name": "all_local_receipts_succeeded", "passed": all(item["status"] == 1 for item in receipts)},
        {"name": "each_model_loop_has_bounded_calls",
         "passed": all(result["tool_calls"] <= 4 for result in (budget, before_revoke, after_revoke))},
    ]
    return {"validation": "offline model tools -> real loopback HTTP 402 -> actual local Solidity escrow",
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "model_mode": "offline-scripted-fixture", "live_provider_run": False,
        "settlement": "local-evm", "public_chain_transactions": [],
        "network": {"chain_id": web3.eth.chain_id, "in_process_pyevm": True, "confirmations": 1},
        "runtime_directory": str(directory), "contract": contract.address,
        "contract_source_sha256": load_artifact()["sourceSha256"],
        "roles": {"principal": principal.address, "agent": delegated.address, "recipient": recipient},
        "price_wei": str(price), "policy_ids": policy_ids,
        "budget_run": budget,
        "revocation": {"before": before_revoke, "after": after_revoke,
            "remaining_at_revocation_wei": str(remaining_before),
            "spent_after_denial_wei": str(revocation_state["spent"])},
        "merchant_gain_wei": str(merchant_delta), "verified_delivery_count": delivery_count,
        "local_transaction_receipts": sorted(receipts, key=lambda item: item["block_number"]),
        "gas_fees": summarize_fees(receipts),
        "checks": checks, "passed": all(item["passed"] for item in checks),
        "limits": ["Scripted model choices do not evaluate a live language model.",
            "All synthetic account keys share the in-process PyEVM backend; separate objects and runtime directories are not a process sandbox.",
            "These receipts are local EVM evidence, not public Base Sepolia transactions.",
            "The contract enforces spending; external API delivery remains the gateway's responsibility."],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output" / "model_chain_demo_offline.json")
    args = parser.parse_args(argv)
    try:
        report = run_demo()
        code = 0 if report["passed"] else 1
    except Exception as error:
        report = {"validation": "offline model tools -> real loopback HTTP 402 -> actual local Solidity escrow",
            "executed_at_utc": datetime.now(timezone.utc).isoformat(), "passed": False,
            "model_mode": "offline-scripted-fixture", "live_provider_run": False,
            "public_chain_transactions": [], "reason": "MODEL_CHAIN_DEMO_FAILED",
            "error_type": type(error).__name__}
        code = 2
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
