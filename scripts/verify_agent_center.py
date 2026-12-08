"""Reproduce purchase-center checks over local HTTP only. Author: MU JIAN."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentpay.agent_center import create_center_app
from agentpay.center_demo import local_center_agent
from agentpay.evm import policy_state
from scripts.demo_model_agent import loopback_service


def verify(runtime_parent=None):
    checks = []
    def check(name, passed):
        checks.append({"name": name, "passed": bool(passed)})
    with local_center_agent(runtime_parent or ROOT / ".runtime/center-validation",
                            drop_first_delivery=True) as (agent, policy_id):
        web3 = agent.web3
        address = agent.account.address
        before_nonce = web3.eth.get_transaction_count(address)
        before_balance = web3.eth.get_balance(address)
        before_merchant = web3.eth.get_balance(agent.config["recipient"])
        with loopback_service(create_center_app(agent, policy_id)) as (_, client, _):
            state = client.get("/api/center").json()
            headers = {"X-Center-Token": state["csrf_token"]}
            offered = client.post("/api/preview", json={}, headers=headers).json()
            check("preview_does_not_consume_nonce_or_balance",
                offered.get("allowed") and web3.eth.get_transaction_count(address) == before_nonce
                and web3.eth.get_balance(address) == before_balance and not agent.journal_path.exists())
            command = {"preview_id": offered["preview_id"]}
            first = client.post("/api/pay", json=command, headers=headers).json()
            duplicate = client.post("/api/pay", json=command, headers=headers).json()
            check("lost_delivery_and_duplicate_confirmation_pay_once",
                first["status"] == 503 and first == duplicate
                and web3.eth.get_transaction_count(address) == before_nonce + 1)
            unfinished = client.post("/api/preview", json={}, headers=headers).json()
            check("unfinished_purchase_blocks_new_preview", not unfinished["allowed"]
                  and unfinished["reasons"][0]["code"] == "RECOVERY_REQUIRED")
            read_nonce = web3.eth.get_transaction_count(address)
            client.get("/api/center").raise_for_status()
            client.get("/api/history").raise_for_status()
            client.get("/api/history.csv").raise_for_status()
            check("status_history_and_export_are_read_only",
                  web3.eth.get_transaction_count(address) == read_nonce)
            recovery = {"transaction_hash": first["transaction_hash"]}
            restored = client.post("/api/recover", json=recovery, headers=headers).json()
            again = client.post("/api/recover", json=recovery, headers=headers).json()
            check("recovery_reuses_same_hash_without_new_nonce",
                restored["status"] == again["status"] == 200
                and restored["transaction_hash"] == again["transaction_hash"] == first["transaction_hash"]
                and web3.eth.get_transaction_count(address) == read_nonce)
            check("recovery_retains_original_fee_and_result",
                  restored["gas_fee"] == first["gas_fee"] == again["gas_fee"]
                  and restored["body"]["data"] == again["body"]["data"])
            for _ in range(2):
                next_offer = client.post("/api/preview", json={}, headers=headers).json()
                bought = client.post("/api/pay", json={"preview_id": next_offer["preview_id"]}, headers=headers).json()
                check("subsequent_explicit_purchase_delivered", bought["status"] == 200)
            denied = client.post("/api/preview", json={}, headers=headers).json()
            check("exhausted_budget_rejected_without_new_payment", not denied["allowed"]
                and web3.eth.get_transaction_count(address) == before_nonce + 3)
            history = client.get("/api/history").json()
            selected = client.get("/api/history", params={"search": first["transaction_hash"]}).json()
            csv_response = client.get("/api/history.csv", params={"search": first["transaction_hash"]})
            csv_response.raise_for_status()
            records = list(csv.DictReader(io.StringIO(csv_response.text.lstrip("\ufeff"))))
            check("filtered_csv_matches_one_original_purchase", len(selected["rows"]) == len(records) == 1
                  and records[0]["transaction_hash"] == first["transaction_hash"]
                  and records[0]["gas_fee_wei"] == first["gas_fee"]["total_fee_wei"])
            price = int(agent.config["price_wei"])
            gas_delta = before_balance - web3.eth.get_balance(address)
            merchant_delta = web3.eth.get_balance(agent.config["recipient"]) - before_merchant
            check("purchase_and_gas_totals_match_actual_balance_changes",
                len(history["rows"]) == 3 and history["purchase_total_wei"] == str(3 * price)
                and history["gas_fees"]["total_fee_wei"] == str(gas_delta)
                and merchant_delta == 3 * price
                and policy_state(agent.contract, policy_id)["spent"] == 3 * price)
            return {"author": "MU JIAN", "last_modified_by": "MU JIAN",
                "executed_at_utc": datetime.now(timezone.utc).isoformat(),
                "mode": "local-evm", "transport": "real loopback HTTP", "public_transactions_sent": 0,
                "live_model_calls": 0, "passed": all(row["passed"] for row in checks), "checks": checks,
                "first_preview": {key: offered[key] for key in
                    ("fee", "payment_amount_wei", "policy_remaining_wei", "allowed")},
                "first_transaction_hash": first["transaction_hash"],
                "agent_nonce_delta": web3.eth.get_transaction_count(address) - before_nonce,
                "agent_gas_balance_delta_wei": str(gas_delta), "merchant_payment_delta_wei": str(merchant_delta),
                "history": history, "filtered_csv": csv_response.text,
                "limits": ["Disposable local chain and synthetic gas prices, not Base fee measurements.",
                    "Recovery may resend only the same signed transaction; it never creates replacement spend.",
                    "The public report excludes raw transactions, signatures, private keys and UI tokens."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "output/agent_center_20261208/http-validation.json")
    args = parser.parse_args(argv)
    report = verify()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"passed": report["passed"], "checks": len(report["checks"]),
                      "public_transactions_sent": 0, "output": str(args.output)}))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
