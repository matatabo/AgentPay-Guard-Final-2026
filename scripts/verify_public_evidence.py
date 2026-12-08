"""Independently audit saved Base Sepolia evidence using read-only RPC methods.

This verifier never reads runtime identities/journals and cannot submit RPC
transactions. It decodes the checked-in ABI directly instead of reusing the
gateway's production receipt verifier.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import statistics
import sys

from web3 import HTTPProvider, Web3
from web3.logs import DISCARD

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentpay.gas_fees import transaction_fee, summarize_fees
READ_METHODS = frozenset({"eth_chainId", "eth_blockNumber", "eth_getTransactionReceipt",
    "eth_getTransactionByHash", "eth_getBlockByNumber", "eth_getBlockByHash",
    "eth_getCode", "eth_getBalance", "eth_call"})
RESOURCE_HASH = Web3.to_hex(Web3.keccak(text="/paid/insight"))


class ReadOnlyProvider(HTTPProvider):
    def make_request(self, method, params):
        if method not in READ_METHODS:
            raise ValueError("Independent audit prohibits non-read RPC methods")
        return super().make_request(method, params)

    def make_batch_request(self, batch_requests):
        if any(method not in READ_METHODS for method, _ in batch_requests):
            raise ValueError("Independent audit prohibits non-read RPC methods")
        return super().make_batch_request(batch_requests)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def lower(value):
    return value.lower()


def hex_value(value):
    return Web3.to_hex(value).lower()


class Audit:
    def __init__(self, web3, deployment, demo, *, confirmations, price,
                 expected_principal, expected_agent, expected_recipient):
        self.web3 = web3
        self.minimum_confirmations = confirmations
        self.price = price
        self.deployment = deployment
        self.demo = demo
        require(web3.eth.chain_id == 84532, "RPC is not Base Sepolia")
        require(demo.get("mode") == "base-sepolia" and demo.get("chain_id") == 84532,
            "Demo evidence is not public Base Sepolia")
        require(deployment.get("status") == "deployed", "Deployment report is not successful")
        require(demo.get("passed") is True and len(demo.get("checks", [])) == 5
            and all(check.get("passed") is True for check in demo["checks"]), "Main demo is not 5/5")
        require(lower(deployment["contract"]) == lower(demo["contract"]), "Contract reports disagree")
        self.address = Web3.to_checksum_address(demo["contract"])
        self.principal = Web3.to_checksum_address(expected_principal)
        self.agent = Web3.to_checksum_address(expected_agent)
        self.recipient = Web3.to_checksum_address(expected_recipient)
        require(lower(deployment["principal"]) == lower(self.principal), "Deployment Principal differs from intended public role")
        self.head = int(web3.eth.block_number)
        self.artifact = json.loads((ROOT / "contracts/artifacts/DelegatedPayments.json").read_text(encoding="utf-8"))
        source = (ROOT / "contracts" / self.artifact["source"]).read_bytes()
        require(hashlib.sha256(source).hexdigest() == self.artifact["sourceSha256"], "Artifact source fingerprint mismatch")
        runtime = hex_value(web3.eth.get_code(self.address))
        require(runtime == self.artifact["deployedBytecode"].lower(), "Public runtime does not match artifact")
        self.contract = web3.eth.contract(address=self.address, abi=self.artifact["abi"])
        self.blocks = {}
        self.transactions = {}

    def block(self, number):
        if number not in self.blocks:
            self.blocks[number] = self.web3.eth.get_block(number)
        return self.blocks[number]

    def transaction(self, tx_hash, *, status, saved=None, deployment=False):
        tx_hash = tx_hash.lower()
        require(tx_hash not in self.transactions, "Transaction hash reused across reported actions")
        receipt = self.web3.eth.get_transaction_receipt(tx_hash)
        transaction = self.web3.eth.get_transaction(tx_hash)
        block_number = int(receipt["blockNumber"])
        require(hex_value(receipt["transactionHash"]) == tx_hash, "Receipt transaction hash mismatch")
        require(int(receipt["status"]) == status, "Unexpected public receipt status")
        require(hex_value(receipt["blockHash"]) == hex_value(self.block(block_number)["hash"]), "Non-canonical receipt")
        count = self.head - block_number + 1
        require(count >= self.minimum_confirmations, "Insufficient L2 confirmations")
        require(transaction.get("chainId", 84532) == 84532, "Transaction signed for another chain")
        if saved is not None:
            require(block_number == int(saved["block_number"])
                and hex_value(receipt["blockHash"]) == saved["block_hash"].lower(), "Saved block evidence mismatch")
            require(int(saved["status"]) == status, "Saved receipt status mismatch")
            require(int(receipt["gasUsed"]) == int(saved["gas_used"]), "Saved gas evidence mismatch")
        if not deployment:
            require(transaction["to"] and lower(transaction["to"]) == lower(self.address), "Wrong transaction target")
        action = "deploy" if deployment else self.contract.decode_function_input(transaction["input"])[0].fn_name
        self.transactions[tx_hash] = {"name": saved.get("name", action) if saved else action,
            "transaction_hash": tx_hash, "status": status,
            "block_number": block_number, "block_hash": hex_value(receipt["blockHash"]),
            "transaction_index": int(receipt["transactionIndex"]),
            "confirmations_observed": count, "gas_used": int(receipt["gasUsed"]),
            "gas_fee": transaction_fee(self.web3, receipt)}
        return transaction, receipt

    def one_event(self, event_name, receipt):
        events = getattr(self.contract.events, event_name)().process_receipt(receipt, errors=DISCARD)
        require(len(events) == 1 and lower(events[0]["address"]) == lower(self.address), "Expected exactly one authentic " + event_name + " event")
        return events[0]["args"]

    def grant(self, tx_hash, policy, cap, *, saved=None):
        transaction, receipt = self.transaction(tx_hash, status=1, saved=saved)
        function, args = self.contract.decode_function_input(transaction["input"])
        require(function.fn_name == "grant" and hex_value(args["policyId"]) == policy.lower(), "Grant calldata mismatch")
        require(lower(transaction["from"]) == lower(self.principal) and int(transaction["value"]) == cap, "Grant owner or escrow amount mismatch")
        require(hex_value(args["resourceHash"]) == RESOURCE_HASH and int(args["perPaymentCap"]) == self.price, "Grant price or scope mismatch")
        event = self.one_event("Granted", receipt)
        require(hex_value(event["policyId"]) == policy.lower() and lower(event["principal"]) == lower(self.principal)
            and int(event["cap"]) == cap and int(event["perPaymentCap"]) == self.price
            and hex_value(event["resourceHash"]) == RESOURCE_HASH, "Grant event mismatch")
        for field in ("agent", "recipient", "validFrom", "expiresAt"):
            require(event[field] == args[field], "Grant event differs from calldata")
        require(lower(event["agent"]) == lower(self.agent) and lower(event["recipient"]) == lower(self.recipient), "Grant differs from intended Agent or recipient")
        return receipt

    def spend(self, tx_hash, policy, *, status=1, saved=None, revert_reason=None):
        transaction, receipt = self.transaction(tx_hash, status=status, saved=saved)
        function, args = self.contract.decode_function_input(transaction["input"])
        require(function.fn_name == "spend" and hex_value(args["policyId"]) == policy.lower()
            and int(args["amount"]) == self.price and lower(transaction["from"]) == lower(self.agent), "Spend calldata or Agent mismatch")
        if status == 1:
            event = self.one_event("Payment", receipt)
            require(hex_value(event["policyId"]) == policy.lower()
                and hex_value(event["challengeId"]) == hex_value(args["challengeId"])
                and int(event["amount"]) == self.price and hex_value(event["resourceHash"]) == RESOURCE_HASH
                and lower(event["principal"]) == lower(self.principal)
                and lower(event["agent"]) == lower(self.agent)
                and lower(event["recipient"]) == lower(self.recipient), "Payment event mismatch")
        else:
            require(len(receipt["logs"]) == 0, "Reverted transaction unexpectedly contains committed events")
            if revert_reason is not None:
                try:
                    self.contract.functions.spend(args["policyId"], args["amount"], args["challengeId"]).call(
                        {"from": self.agent}, block_identifier=int(receipt["blockNumber"]))
                except Exception as error:
                    require(revert_reason in str(error), "Historical eth_call did not reproduce the expected revert reason")
                else:
                    raise ValueError("Historical eth_call unexpectedly allowed rejected spend")
                self.transactions[tx_hash.lower()]["historical_call_revert_reason"] = revert_reason
        return receipt

    def revoke(self, tx_hash, policy, *, saved=None):
        transaction, receipt = self.transaction(tx_hash, status=1, saved=saved)
        function, args = self.contract.decode_function_input(transaction["input"])
        require(function.fn_name == "revoke" and hex_value(args["policyId"]) == policy.lower()
            and lower(transaction["from"]) == lower(self.principal), "Revocation calldata or Principal mismatch")
        event = self.one_event("Revoked", receipt)
        require(hex_value(event["policyId"]) == policy.lower() and lower(event["principal"]) == lower(self.principal), "Revocation event mismatch")
        return receipt

    def policy(self, policy, block, *, cap, spent, revoked):
        state = self.contract.functions.policies(policy).call(block_identifier=block)
        require(lower(state[0]) == lower(self.principal) and lower(state[1]) == lower(self.agent)
            and lower(state[2]) == lower(self.recipient), "Historical policy roles mismatch")
        require((int(state[3]), int(state[4]), int(state[5]), bool(state[10])) == (cap, spent, 0, revoked), "Historical policy cap/spent/refund/revocation mismatch")

    def main_flow(self):
        report = self.demo
        deployment_hash = self.deployment["transactions"][0]["tx_hash"]
        transaction, receipt = self.transaction(deployment_hash, status=1, deployment=True)
        require(transaction["to"] is None and lower(transaction["from"]) == lower(self.principal)
            and int(transaction["value"]) == 0 and hex_value(transaction["input"]) == self.artifact["bytecode"].lower()
            and lower(receipt["contractAddress"]) == lower(self.address), "Public deployment transaction mismatch")
        require(int(receipt["blockNumber"]) == self.deployment["block_number"]
            and hex_value(receipt["blockHash"]) == self.deployment["block_hash"].lower(), "Deployment block report mismatch")
        expected_names = ["grant-budget-policy", "first-paid-call", "second-paid-call",
            "over-budget-payment-reverted", "grant-revocation-policy", "payment-before-revocation",
            "principal-revocation", "old-challenge-after-revocation-reverted"]
        require([row["name"] for row in report["transactions"]] == expected_names, "Main-flow action list mismatch")
        rows = report["transactions"]
        budget, revocation = report["budget_policy_id"], report["revocation_policy_id"]
        first = self.grant(rows[0]["transaction_hash"], budget, 2 * self.price, saved=rows[0])
        for row in rows[1:4]:
            self.spend(row["transaction_hash"], budget, status=0 if row is rows[3] else 1, saved=row,
                revert_reason="BUDGET_EXCEEDED" if row is rows[3] else None)
        self.grant(rows[4]["transaction_hash"], revocation, 3 * self.price, saved=rows[4])
        self.spend(rows[5]["transaction_hash"], revocation, saved=rows[5])
        self.revoke(rows[6]["transaction_hash"], revocation, saved=rows[6])
        final = self.spend(rows[7]["transaction_hash"], revocation, status=0, saved=rows[7], revert_reason="REVOKED")
        positions = [(self.transactions[row["transaction_hash"].lower()]["block_number"],
            self.transactions[row["transaction_hash"].lower()]["transaction_index"]) for row in rows]
        require(positions == sorted(positions) and len(set(positions)) == 8, "Main-flow transaction order mismatch")
        cutoff = int(final["blockNumber"])
        self.policy(budget, cutoff, cap=2 * self.price, spent=2 * self.price, revoked=False)
        self.policy(revocation, cutoff, cap=3 * self.price, spent=self.price, revoked=True)
        before = self.web3.eth.get_balance(self.recipient, block_identifier=int(first["blockNumber"]) - 1)
        after = self.web3.eth.get_balance(self.recipient, block_identifier=cutoff)
        observation = report["merchant_balance_observation"]
        require(int(observation["block_number"]) == cutoff and observation["block_hash"].lower() == hex_value(final["blockHash"])
            and lower(observation["recipient"]) == lower(self.recipient)
            and int(observation["balance_before_wei"]) == before and int(observation["balance_at_block_wei"]) == after
            and int(observation["delta_wei"]) == after - before == 3 * self.price, "Historical merchant balance delta mismatch")
        return {"passed": True, "successful_payments": 3, "actual_reverts": 2,
            "scenario_transactions": 8, "merchant_delta_wei": str(after - before),
            "historical_cutoff_block": cutoff, "runtime_matches_checked_in_artifact": True}

    def benchmark(self, report):
        require(report.get("mode") == "base-sepolia" and report.get("chain_id") == 84532
            and lower(report["contract"]) == lower(self.address) and report.get("passed") is True,
            "Benchmark is not successful public evidence")
        samples = report["samples"]
        require(len(samples) == report["requested_samples"] and len(samples) >= 5, "Expected at least five complete benchmark samples")
        require(len({row["policy_id"] for row in samples}) == len(samples), "Duplicate benchmark policy")
        for sample in samples:
            policy = sample["policy_id"]
            require(sample.get("passed") is True and len(sample["transactions"]) == 3, "Invalid benchmark sample")
            self.grant(sample["transactions"][0], policy, 2 * self.price)
            self.spend(sample["transactions"][1], policy)
            revoked = self.revoke(sample["transactions"][2], policy)
            self.policy(policy, int(revoked["blockNumber"]), cap=2 * self.price, spent=self.price, revoked=True)
            require(int(sample["remaining_before_revocation_wei"]) == self.price
                and int(sample["spent_after_rejection_wei"]) == self.price
                and sample["rejection_code"] == "REVOKED" and sample["denial_stage"] == "quote"
                and int(sample["confirmations_observed"]) >= self.minimum_confirmations,
                "Benchmark revocation fields mismatch")
        for metric, saved in report["summary"].items():
            values = sorted(row[metric] for row in samples if row[metric] is not None)
            expected = {"count": len(values), "median_ms": statistics.median(values),
                "p95_ms": values[math.ceil(0.95 * len(values)) - 1], "max_ms": max(values)}
            require(saved == expected, "Benchmark summary statistics mismatch")
        return {"passed": True, "samples": len(samples), "public_transactions": 3 * len(samples),
            "summary_recomputed_from_raw_samples": True,
            "timing_limit": "Client-side measurements cannot be independently recovered from block timestamps; only saved-sample statistics are recomputed."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", type=Path, required=True)
    parser.add_argument("--demo", type=Path, required=True)
    parser.add_argument("--benchmark", type=Path)
    parser.add_argument("--principal", required=True, help="Intended public Principal address")
    parser.add_argument("--agent", required=True, help="Intended public Agent address")
    parser.add_argument("--recipient", required=True, help="Intended public merchant address")
    parser.add_argument("--rpc", default="https://sepolia.base.org")
    parser.add_argument("--confirmations", type=int, default=2)
    parser.add_argument("--price-wei", type=int, default=10**12)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--html-output", type=Path, help="Optional readable per-transaction fee report")
    args = parser.parse_args()
    report = {"author": "MU JIAN", "last_modified_by": "MU JIAN",
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "mode": "base-sepolia-independent-read-only-audit", "passed": False,
        "rpc_methods_allowed": sorted(READ_METHODS),
        "limits": ["L2 confirmations do not establish Ethereum L1 finality.",
            "Public receipts prove settlement; saved HTTP outcomes are not independently observed by RPC.",
            "No runtime key, signed raw transaction or private journal is read by this verifier."]}
    try:
        provider = ReadOnlyProvider(args.rpc, request_kwargs={"timeout": 30,
            "headers": {"User-Agent": "AgentPayGuard-IndependentEvidenceAudit/1.0"}})
        audit = Audit(Web3(provider), json.loads(args.deployment.read_text(encoding="utf-8")),
            json.loads(args.demo.read_text(encoding="utf-8")), confirmations=args.confirmations, price=args.price_wei,
            expected_principal=args.principal, expected_agent=args.agent, expected_recipient=args.recipient)
        report.update(chain_id=84532, contract=audit.address, block_head_observed=audit.head,
            pinned_public_roles={"principal": audit.principal, "agent": audit.agent, "recipient": audit.recipient},
            main_flow=audit.main_flow())
        if args.benchmark:
            report["benchmark"] = audit.benchmark(json.loads(args.benchmark.read_text(encoding="utf-8")))
        report.update(passed=True, transactions=list(audit.transactions.values()),
            gas_fees=summarize_fees(list(audit.transactions.values())),
            minimum_l2_confirmations_observed=min(row["confirmations_observed"] for row in audit.transactions.values()))
    except Exception as error:
        report.update(error_type=type(error).__name__, error=str(error)[:500])
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.html_output:
        from agentpay.fee_report import write_fee_report
        write_fee_report(report, args.html_output)
    print(json.dumps({key: value for key, value in report.items() if key != "transactions"}, indent=2))
    raise SystemExit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
