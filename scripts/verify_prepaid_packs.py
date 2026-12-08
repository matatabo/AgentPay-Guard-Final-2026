"""Compare ten single payments with one ten-call pack on local EVMs.

Synthetic prices and local gas conditions only; not a mainnet cost forecast.
Author: MU JIAN. Last modified by: MU JIAN.
"""
from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal
import argparse
import json
from pathlib import Path
import sys
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web3 import Web3, EthereumTesterProvider
from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract
from agentpay.gas_fees import summarize_fees
from agentpay.prepaid_center import create_prepaid_center_app
from agentpay.prepaid_demo import local_prepaid_agent
from scripts.demo_model_agent import loopback_service


def single_payment_baseline(directory):
    web3 = Web3(EthereumTesterProvider())
    owner, address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, owner)
    unit, count = 10**15, 10
    policy = web3.to_hex(web3.keccak(text="single-comparison-" + uuid.uuid4().hex))
    now = int(web3.eth.get_block("latest")["timestamp"])
    # Same purchase capacity and single-transaction permission as the pack
    # experiment; only charging granularity differs. Setup fees are excluded.
    contract.functions.grant(policy, address, recipient, count * unit, now - 1,
        now + 86400, RESOURCE_HASH).transact({"from": owner, "value": 2 * count * unit})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": owner, "agent": address, "recipient": recipient,
        "price_wei": str(unit), "confirmations": 1}
    gateway = create_chain_app(web3, contract.address, owner, recipient,
        directory / "gateway", price_wei=unit, confirmations=1, allow_local_evm=True)
    transactions = []
    before = web3.eth.get_balance(address)
    with loopback_service(gateway) as (url, client, _):
        agent = ChainPaymentAgent(web3, config,
            web3.provider.ethereum_tester.backend.account_keys[1].to_bytes(),
            client=client, base_url=url, allow_local_evm=True,
            journal_path=directory / "agent/payment-journal.json")
        for _ in range(count):
            result = agent.pay(policy)
            if result["status"] != 200:
                raise RuntimeError("Single-payment comparison did not complete")
            transactions.append({key: result[key] for key in ("status", "transaction_hash", "gas_fee")})
    summary = summarize_fees(transactions)
    return {"successful_calls": count, "payment_transactions": len(transactions),
        "unit_price_wei": str(unit), "total_price_wei": str(unit * count),
        "gas_fees": summary, "gas_balance_delta_wei": str(before - web3.eth.get_balance(address)),
        "gas_price_wei": str(web3.eth.gas_price), "transactions": transactions}


def verify(runtime_parent=None):
    directory = Path(runtime_parent or ROOT / ".runtime/prepaid-validation") / uuid.uuid4().hex
    directory.mkdir(parents=True)
    checks = []
    def check(name, value):
        checks.append({"name": name, "passed": bool(value)})
    baseline = single_payment_baseline(directory / "single")
    with local_prepaid_agent(directory / "pack", drop_first_delivery=True,
                              drop_first_use_response=True) as (agent, policy):
        web3, address = agent.web3, agent.account.address
        before_nonce = web3.eth.get_transaction_count(address)
        before_balance = web3.eth.get_balance(address)
        before_recipient = web3.eth.get_balance(agent.config["recipient"])
        with loopback_service(create_prepaid_center_app(agent, policy)) as (_, client, _):
            headers = {"X-Center-Token": client.get("/api/center").json()["csrf_token"]}
            preview = client.post("/api/preview", json={}, headers=headers).json()
            check("preview_unsigned_and_fixed_ten_units", preview["allowed"]
                and preview["pack_units"] == 10 and web3.eth.get_transaction_count(address) == before_nonce
                and web3.eth.get_balance(address) == before_balance)
            command = {"preview_id": preview["preview_id"]}
            first = client.post("/api/pay", json=command, headers=headers).json()
            duplicate = client.post("/api/pay", json=command, headers=headers).json()
            check("duplicate_confirmation_does_not_buy_twice", first == duplicate
                and first["status"] == 503 and web3.eth.get_transaction_count(address) == before_nonce + 1)
            tx = first["transaction_hash"]
            restored = client.post("/api/recover", json={"transaction_hash": tx}, headers=headers).json()
            check("pack_delivery_recovery_preserves_transaction_and_fee", restored["status"] == 200
                and restored["transaction_hash"] == tx and restored["gas_fee"] == first["gas_fee"])
            check("purchase_grants_ten_rights_without_extra_data", "data" not in restored["body"]
                and restored["body"]["pack"]["used"] == 0 and restored["body"]["pack"]["remaining"] == 10)
            def use(identifier):
                response = client.post("/api/pack/use", json={"transaction_hash": tx,
                    "request_id": "0x" + f"{identifier:064x}"}, headers=headers)
                response.raise_for_status()
                return response.json()
            interrupted = use(1)
            recovered = use(2)
            check("lost_use_response_recovers_original_id_without_extra_unit", interrupted["status"] == 503
                and interrupted["recoverable"] and recovered["status"] == 200
                and recovered["request_id"] == interrupted["request_id"]
                and recovered["body"]["pack"]["used"] == 1)
            check("repeated_call_id_returns_original_result", use(1) == recovered)
            for identifier in range(2, 11):
                result = use(identifier)
                check("explicit_call_" + str(identifier) + "_succeeds", result["status"] == 200)
            exhausted = use(11)
            check("eleventh_unique_call_rejected", exhausted["status"] == 403
                and exhausted["body"]["error"]["code"] == "PACK_EXHAUSTED")
            snapshot = client.get("/api/packs").json()
            check("ten_calls_do_not_add_chain_transactions", snapshot["calls_used"] == 10
                and snapshot["packs"][0]["remaining"] == 0
                and web3.eth.get_transaction_count(address) == before_nonce + 1)
            history = snapshot["history"]
            actual_fee = before_balance - web3.eth.get_balance(address)
            check("bill_matches_wallet_and_merchant_deltas", len(history["rows"]) == 1
                and history["gas_fees"]["total_fee_wei"] == str(actual_fee)
                and history["purchase_total_wei"] == str(agent.pack_price_wei)
                and web3.eth.get_balance(agent.config["recipient"]) - before_recipient == agent.pack_price_wei)
            check("comparison_has_equal_service_quantity_and_price", baseline["successful_calls"] == snapshot["calls_used"]
                and baseline["total_price_wei"] == history["purchase_total_wei"]
                and baseline["gas_price_wei"] == str(web3.eth.gas_price))
            check("pack_lowers_measured_local_purchase_gas", actual_fee < int(baseline["gas_fees"]["total_fee_wei"]))
            csv = client.get("/api/history.csv")
            check("csv_contains_one_purchase", csv.status_code == 200
                and csv.text.count(tx) == 1)
            baseline_fee = int(baseline["gas_fees"]["total_fee_wei"])
            return {"author": "MU JIAN", "last_modified_by": "MU JIAN",
                "executed_at_utc": datetime.now(timezone.utc).isoformat(),
                "passed": all(item["passed"] for item in checks), "checks": checks,
                "mode": "local-evm", "transport": "real loopback HTTP",
                "public_transactions_sent": 0, "live_model_calls": 0,
                "single_payment_baseline": baseline,
                "prepaid": {"successful_calls": snapshot["calls_used"], "payment_transactions": 1,
                    "total_price_wei": history["purchase_total_wei"], "gas_fee_wei": str(actual_fee),
                    "amortized_gas_per_used_call_wei": snapshot["amortized_gas_per_used_call_wei"],
                    "history": history, "usage_history": snapshot["usage_history"]},
                "gas_savings_wei": str(baseline_fee - actual_fee),
                "gas_savings_percent": str((Decimal(baseline_fee - actual_fee) * 100 / Decimal(baseline_fee)).quantize(Decimal("0.01"))),
                "limits": ["Local Py-EVM synthetic gas and API prices; not a mainnet savings forecast.",
                    "Comparison includes purchase execution fees, excludes shared Principal setup and revoke/refund costs.",
                    "Unused package rights are prepaid merchant obligations; no merchant refund mechanism.",
                    "Merchant controls off-chain metering and delivery; signed requests and idempotency do not remove that trust.",
                    "Revocation blocks new payments; existing paid rights remain usable."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output/prepaid_packs_20261208/http-comparison.json")
    args = parser.parse_args(argv)
    report = verify()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "checks": len(report["checks"]),
        "payment_transactions_single_vs_pack": [10, 1], "local_gas_savings_percent": report["gas_savings_percent"],
        "public_transactions_sent": 0, "output": str(args.output)}))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
