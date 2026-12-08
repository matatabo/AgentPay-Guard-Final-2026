"""Execute fixed spending-policy cases on disposable local Solidity deployments.

The gateway and Agent are the existing implementation. Denied quotes produce no
signed transaction. A separate eth_call checks the contract's matching guard;
that read-only probe is never described as a mined transaction.

Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import uuid

from eth_account import Account
from eth_tester.exceptions import TransactionFailed
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent, send_transaction
from agentpay.evm import deploy_contract_receipt, load_artifact, policy_state
from agentpay.gas_fees import summarize_fees, transaction_fee
from scripts.demo_model_agent import loopback_service

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = {"budget_limit", "expired_policy", "per_payment_limit"}


def _receipt(web3, value, name):
    return {"name": name, "transaction_hash": web3.to_hex(value["transactionHash"]),
            "status": int(value["status"]), "block_number": int(value["blockNumber"]),
            "gas_used": int(value["gasUsed"]), "gas_fee": transaction_fee(web3, value)}


def run_policy_scenario(scenario: str, *, runtime_parent=None) -> dict:
    """Run a fixed local policy case and return only public execution facts."""
    if not isinstance(scenario, str) or scenario not in SCENARIOS:
        raise ValueError("Unknown policy scenario")
    run_id = uuid.uuid4().hex
    parent = Path(runtime_parent) if runtime_parent is not None else ROOT / ".runtime/policy-lab"
    directory = parent / run_id
    directory.mkdir(parents=True, exist_ok=False)
    web3 = Web3(EthereumTesterProvider())
    tester = web3.provider.ethereum_tester
    keys = tester.backend.account_keys
    principal = Account.from_key(keys[0].to_bytes())
    agent_key = keys[1].to_bytes()
    agent_address, recipient = web3.eth.accounts[1:3]
    contract, deployment = deploy_contract_receipt(web3, principal.address)
    price = 10**12
    cap = 5 * price // 2 if scenario == "budget_limit" else 3 * price
    per_payment = price // 2 if scenario == "per_payment_limit" else price
    now = int(web3.eth.get_block("latest")["timestamp"])
    expires_at = now + (30 if scenario == "expired_policy" else 3600)
    policy_id = web3.to_hex(web3.keccak(text="policy-lab-" + run_id))
    granted = send_transaction(web3, principal,
        contract.functions.grant(policy_id, agent_address, recipient, per_payment,
                                 now - 1, expires_at, RESOURCE_HASH),
        value=cap, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
              "principal": principal.address, "agent": agent_address, "recipient": recipient,
              "price_wei": str(price), "confirmations": 1}
    journal = directory / "agent/payment-journal.json"
    transactions = [_receipt(web3, deployment, "deploy"), _receipt(web3, granted, "grant")]
    timeline, checks, attempts, broadcasts = [], [], [], []
    original_send = web3.eth.send_raw_transaction

    def tracked_send(raw):
        if Account.recover_transaction(raw).lower() == agent_address.lower():
            broadcasts.append(web3.to_hex(web3.keccak(raw)))
        return original_send(raw)

    web3.eth.send_raw_transaction = tracked_send
    merchant_before = web3.eth.get_balance(recipient)
    nonce_before = web3.eth.get_transaction_count(agent_address)

    def step(label, status, detail, receipt=None):
        value = {"step": len(timeline) + 1, "label": label, "status": status, "detail": detail}
        if receipt is not None:
            value.update(transaction_hash=web3.to_hex(receipt["transactionHash"]),
                         block_number=int(receipt["blockNumber"]))
        timeline.append(value)

    def check(name, value):
        checks.append({"name": name, "passed": bool(value)})

    step("Owner grants a spending policy", "confirmed",
         f"Escrow {cap} wei; API price {price} wei; per-payment limit {per_payment} wei.", granted)
    initial = policy_state(contract, policy_id)
    check("policy_granted_with_expected_limits", initial["cap"] == cap
          and initial["per_payment_cap"] == per_payment and initial["spent"] == 0)
    check("policy_is_not_revoked", initial["revoked"] is False)
    if scenario == "expired_policy":
        before = int(web3.eth.get_block("latest")["timestamp"])
        check("policy_was_valid_before_clock_advance", initial["valid_from"] <= before < expires_at)
        tester.time_travel(expires_at + 1)
        tester.mine_block()
        observed = int(web3.eth.get_block("latest")["timestamp"])
        step("Local chain time passes expiry", "injected",
             f"Controlled local clock advance: block timestamp {observed}, expiry {expires_at}.")
        check("local_block_time_is_after_expiry", observed >= expires_at)

    app = create_chain_app(web3, contract.address, principal.address, recipient,
                           directory / "gateway", price_wei=price, confirmations=1,
                           allow_local_evm=True)
    with loopback_service(app) as (base_url, _, _):
        agent = ChainPaymentAgent(web3, config, agent_key, base_url=base_url,
            allow_local_evm=True, journal_path=journal)
        try:
            if scenario == "budget_limit":
                for index in range(2):
                    result = agent.pay(policy_id)
                    state = policy_state(contract, policy_id)
                    attempts.append({"attempt": len(attempts) + 1, "status": result["status"],
                        "transaction_hash": result["transaction_hash"], "denial_code": None,
                        "recovered": result["body"].get("recovered"),
                        "spent_after_wei": str(state["spent"]),
                        "remaining_after_wei": str(state["cap"] - state["spent"] - state["refunded"])})
                    check(f"purchase_{index + 1}_delivered", result["status"] == 200
                          and result["body"].get("recovered") is False)
                    if result["transaction_hash"] is None:
                        raise RuntimeError("Expected successful local purchase")
                    receipt = web3.eth.get_transaction_receipt(result["transaction_hash"])
                    transactions.append(_receipt(web3, receipt, f"payment_{index + 1}"))
                    step(f"Purchase {index + 1} is delivered", "delivered",
                         f"Merchant receives {price} wei; remaining escrow is {cap - state['spent']} wei.", receipt)
                check("two_distinct_paid_purchases", attempts[0]["transaction_hash"] != attempts[1]["transaction_hash"])

            before_denial = policy_state(contract, policy_id)
            denied_nonce_before = web3.eth.get_transaction_count(agent_address)
            denied_broadcasts_before = len(broadcasts)
            denied_merchant_before = web3.eth.get_balance(recipient)
            denied = agent.pay(policy_id)
            code = denied["body"].get("error", {}).get("code")
            expected_code = "EXPIRED_OR_NOT_STARTED" if scenario == "expired_policy" else "BUDGET_EXCEEDED"
            attempts.append({"attempt": len(attempts) + 1, "status": denied["status"],
                "transaction_hash": denied["transaction_hash"], "denial_code": code,
                "spent_after_wei": str(before_denial["spent"]),
                "remaining_after_wei": str(cap - before_denial["spent"])})
            step("Next purchase is blocked before signing", "blocked",
                 f"The real gateway returns HTTP {denied['status']} {code}; no payment is created.")
            check("gateway_denies_the_disallowed_purchase", denied["status"] == 403
                  and code == expected_code and denied["transaction_hash"] is None)
            repeated = agent.pay(policy_id)
            step("Repeated request remains blocked", "blocked",
                 f"The next fresh request also returns HTTP {repeated['status']}; the Agent sends no transaction.")
            check("repeated_request_remains_denied", repeated["status"] == 403
                  and repeated["body"].get("error", {}).get("code") == expected_code
                  and repeated["transaction_hash"] is None)
            denied_nonce_delta = web3.eth.get_transaction_count(agent_address) - denied_nonce_before
            denied_broadcasts = len(broadcasts) - denied_broadcasts_before
            check("denied_requests_create_no_spend_broadcast", denied_broadcasts == 0)
            check("denied_requests_leave_agent_nonce_unchanged", denied_nonce_delta == 0)
            check("denied_requests_leave_merchant_balance_unchanged",
                  web3.eth.get_balance(recipient) == denied_merchant_before)
            check("denied_requests_leave_policy_state_unchanged", policy_state(contract, policy_id) == before_denial)
        finally:
            agent.close()

    # This read-only probe confirms that the Solidity guard agrees with the
    # gateway denial. It neither signs nor mines an additional transaction.
    expected_revert = {"budget_limit": "BUDGET_EXCEEDED", "expired_policy": "EXPIRED",
                       "per_payment_limit": "PER_PAYMENT_LIMIT"}[scenario]
    probe_rejected = False
    try:
        contract.functions.spend(policy_id, price, web3.keccak(text="probe-" + run_id)).call(
            {"from": agent_address})
    except TransactionFailed as error:
        probe_rejected = expected_revert in str(error)
    check("read_only_contract_probe_confirms_matching_guard", probe_rejected)
    step("Contract guard is checked without a transaction", "confirmed" if probe_rejected else "recorded",
         f"Read-only eth_call expected {expected_revert}; no signed or mined transaction was produced.")
    final = policy_state(contract, policy_id)
    remaining = final["cap"] - final["spent"] - final["refunded"]
    merchant_gain = web3.eth.get_balance(recipient) - merchant_before
    expected_purchases = 2 if scenario == "budget_limit" else 0
    delivered_attempts = [attempt for attempt in attempts if attempt["status"] == 200]
    expected_spent = expected_purchases * price
    entries = json.loads(journal.read_text(encoding="utf-8"))["entries"] if journal.exists() else []
    check("merchant_gain_matches_successful_purchases", merchant_gain == expected_spent)
    check("policy_spent_matches_successful_purchases", final["spent"] == expected_spent)
    check("remaining_escrow_is_accounted_for", remaining == cap - expected_spent
          and final["refunded"] == 0 and final["revoked"] is False)
    check("spend_broadcast_count_matches_successful_purchases", len(broadcasts) == expected_purchases)
    check("agent_nonce_matches_successful_purchases", web3.eth.get_transaction_count(agent_address) - nonce_before == expected_purchases)
    check("journal_contains_only_delivered_purchases", len(entries) == expected_purchases
          and all(entry["state"] == "delivered" for entry in entries))
    if scenario == "budget_limit":
        check("residual_budget_is_positive_but_below_price", 0 < remaining < price)
    elif scenario == "per_payment_limit":
        check("total_budget_is_sufficient_but_single_payment_limit_is_not", remaining >= price > per_payment)
    else:
        check("budget_and_single_payment_limit_are_sufficient", remaining >= price and per_payment >= price)
    return {"run_id": run_id, "scenario": scenario, "mode": "local-evm",
        "injected_fault": "controlled_local_chain_time_advance" if scenario == "expired_policy" else None,
        "passed": all(item["passed"] for item in checks), "checks": checks, "timeline": timeline,
        "chain": {"chain_id": web3.eth.chain_id, "contract": contract.address,
            "contract_source_sha256": load_artifact()["sourceSha256"], "price_wei": str(price),
            "cap_wei": str(cap), "per_payment_cap_wei": str(per_payment)},
        "policy": {"cap_wei": str(cap), "spent_wei": str(final["spent"]), "remaining_wei": str(remaining),
            "per_payment_cap_wei": str(per_payment), "valid_from": final["valid_from"],
            "expires_at": final["expires_at"], "observed_timestamp": int(web3.eth.get_block("latest")["timestamp"]),
            "revoked": final["revoked"]},
        "outcome": {"merchant_gain_wei": str(merchant_gain), "spent_wei": str(final["spent"]),
            "refunded_wei": str(final["refunded"]), "remaining_wei": str(remaining), "cap_wei": str(cap),
            "per_payment_cap_wei": str(per_payment), "purchases_succeeded": len(delivered_attempts),
            "denial_code": code, "spend_broadcasts": len(broadcasts),
            "agent_nonce_delta": web3.eth.get_transaction_count(agent_address) - nonce_before,
            "denied_nonce_delta": denied_nonce_delta, "denied_spend_broadcasts": denied_broadcasts,
            "repeat_recovery_nonce_delta": None, "first_attempt_status": attempts[0]["status"],
            "first_delivery_status": delivered_attempts[0]["status"] if delivered_attempts else None,
            "first_delivery_was_recovery": delivered_attempts[0]["recovered"] if delivered_attempts else None,
            "recovery_status": None, "new_purchase_status": denied["status"],
            "payment_status": next((t["status"] for t in reversed(transactions)
                                    if t["name"].startswith("payment_")), None),
            "refund_unused_applied": False},
        "attempts": attempts,
        "contract_probe": {"method": "eth_call", "expected_revert_reason": expected_revert,
                           "guard_confirmed": probe_rejected, "transaction_created": False},
        "transactions": transactions, "gas_fees": summarize_fees(transactions),
        "public_chain_transactions": [], "live_provider_run": False,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "limits": ["Fresh local EVM and real loopback HTTP; not a new public-chain experiment.",
            "Expiry uses a controlled local-chain clock advance; no wall-clock latency is measured.",
            "Denied quotes create no transaction; the Solidity guard probe is read-only eth_call.",
            "The synthetic roles share one demo coordinator process; no live model provider is called."]}
