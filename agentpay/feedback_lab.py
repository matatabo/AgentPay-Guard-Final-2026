"""Isolated local-EVM replay of the professor's revocation feedback.

This demo coordinator owns disposable local test roles. It neither loads the
strict service's identities nor changes its signing boundary. Exported reports
enumerate public facts; signed raw transactions remain in ignored runtime files.

Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import threading
from typing import Literal
from urllib.parse import urlsplit
import uuid

from eth_account import Account
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, ConfigDict, StrictBool
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent, send_transaction
from agentpay.evm import deploy_contract_receipt, load_artifact, policy_state
from agentpay.gas_fees import summarize_fees, transaction_fee
from scripts.demo_model_agent import loopback_service
from agentpay.policy_lab import run_policy_scenario

ROOT = Path(__file__).resolve().parents[1]
STATIC = Path(__file__).resolve().parent / "static"


def _public_receipt(web3, receipt, name):
    return {"name": name, "transaction_hash": web3.to_hex(receipt["transactionHash"]),
            "status": int(receipt["status"]), "block_number": int(receipt["blockNumber"]),
            "gas_used": int(receipt["gasUsed"]), "gas_fee": transaction_fee(web3, receipt)}


def run_scenario(scenario: str, refund_unused: bool = True, runtime_parent=None) -> dict:
    """Execute one controlled ordering with real bytecode and loopback HTTP.

    Delivery failure is injected before the gateway receives the first proof.
    The other case pauses after signing, before broadcast; it does not claim to
    measure natural mempool ordering or cancellation of a pending transaction.
    """
    if scenario not in {"payment_first", "revocation_first"}:
        raise ValueError("Unknown feedback scenario")
    if type(refund_unused) is not bool:
        raise ValueError("refund_unused must be a boolean")
    run_id = uuid.uuid4().hex
    parent = Path(runtime_parent) if runtime_parent is not None else ROOT / ".runtime/feedback-lab"
    directory = parent / run_id
    directory.mkdir(parents=True, exist_ok=False)
    web3 = Web3(EthereumTesterProvider())
    backend = web3.provider.ethereum_tester.backend
    principal = Account.from_key(backend.account_keys[0].to_bytes())
    agent_key = backend.account_keys[1].to_bytes()
    agent_address, recipient = web3.eth.accounts[1:3]
    contract, deployment = deploy_contract_receipt(web3, principal.address)
    price, cap = 10**12, 3 * 10**12
    policy_id = web3.to_hex(web3.keccak(text="feedback-" + run_id))
    now = int(web3.eth.get_block("latest")["timestamp"])
    granted = send_transaction(web3, principal,
        contract.functions.grant(policy_id, agent_address, recipient, price,
            now - 1, now + 3600, RESOURCE_HASH), value=cap, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": agent_address, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    journal = directory / "agent/payment-journal.json"
    gateway_directory = directory / "gateway"
    timeline, checks = [], []
    transactions = [_public_receipt(web3, deployment, "deploy"),
                    _public_receipt(web3, granted, "grant")]
    spend_broadcasts = []
    original_send = web3.eth.send_raw_transaction

    def tracked_send(raw):
        if Account.recover_transaction(raw).lower() == agent_address.lower():
            spend_broadcasts.append(web3.to_hex(web3.keccak(raw)))
        return original_send(raw)

    web3.eth.send_raw_transaction = tracked_send
    merchant_before = web3.eth.get_balance(recipient)
    nonce_before = web3.eth.get_transaction_count(agent_address)

    def step(label, status, detail, receipt=None, tx_hash=None):
        item = {"step": len(timeline) + 1, "label": label, "status": status, "detail": detail}
        if receipt is not None:
            item.update(transaction_hash=web3.to_hex(receipt["transactionHash"]),
                        block_number=int(receipt["blockNumber"]))
        elif tx_hash:
            item["transaction_hash"] = tx_hash
        timeline.append(item)

    def check(name, passed):
        checks.append({"name": name, "passed": bool(passed)})

    def payer(base_url, *, client=None, new_purchase=False):
        return ChainPaymentAgent(web3, config, agent_key, base_url=base_url, client=client,
            allow_local_evm=True, journal_path=(directory / "new-attempt/payment-journal.json"
                                              if new_purchase else journal))

    def new_gateway():
        return create_chain_app(web3, contract.address, principal.address, recipient,
            gateway_directory, price_wei=price, confirmations=1, allow_local_evm=True)

    step("Owner grants a bounded policy", "confirmed",
         "Three purchase units escrowed; only the delegated Agent and fixed API are allowed.", granted)
    effective_refund = refund_unused and scenario == "payment_first"
    first_delivery_status = None
    first_delivery_is_recovery = None
    first_attempt_status = None
    original_data = None

    with loopback_service(new_gateway()) as (base_url, transport, app):
        if scenario == "payment_first":
            class DeliveryUnavailable:
                def get(self, *args, **kwargs):
                    if kwargs.get("headers", {}).get("X-Agent-Payment"):
                        raise httpx.ReadError("Injected outage before first API delivery")
                    return transport.get(*args, **kwargs)

                def close(self):
                    pass  # The enclosing loopback_service owns its HTTP client.

            agent = payer(base_url, client=DeliveryUnavailable())
            try:
                first = agent.pay(policy_id)
            finally:
                agent.close()
            first_attempt_status = first["status"]
            payment_hash = first["transaction_hash"]
            payment_receipt = web3.eth.get_transaction_receipt(payment_hash)
            transactions.append(_public_receipt(web3, payment_receipt, "payment"))
            step("Payment settles first", "confirmed",
                 "The merchant receives one purchase price before revocation.", payment_receipt)
            step("First delivery is interrupted", "injected",
                 "An injected HTTP outage returns 503 before the gateway accepts the payment proof.",
                 tx_hash=payment_hash)
            with closing(app.state.gateway.connect()) as db:
                row = db.execute("SELECT response_json FROM quotes WHERE challenge_id=?",
                                 (first["proof"]["challenge_id"],)).fetchone()
                no_first_delivery = row is not None and row["response_json"] is None
                delivery_events = db.execute("SELECT COUNT(*) FROM delivery_audit").fetchone()[0]
            check("payment_settled_before_delivery_failure", payment_receipt["status"] == 1
                  and first["status"] == 503
                  and first["body"]["error"]["code"] == "DELIVERY_UNAVAILABLE")
            check("first_result_not_delivered_before_revocation", no_first_delivery and delivery_events == 0)
        else:
            class PreparedPause(RuntimeError):
                pass

            agent = payer(base_url)

            def pause_after_journal(*args):
                raise PreparedPause("Controlled pause after signing, before broadcast")

            agent._resume_entry = pause_after_journal
            try:
                try:
                    agent.pay(policy_id)
                except PreparedPause:
                    pass
                else:
                    raise RuntimeError("The prepared-payment pause was not reached")
            finally:
                agent.close()
            saved = json.loads(journal.read_text(encoding="utf-8"))["entries"]
            payment_hash = saved[0]["transaction_hash"]
            step("Agent prepares the payment", "injected",
                 "A controlled pause saves the signed transaction before it is broadcast.",
                 tx_hash=payment_hash)
            check("prepared_without_broadcast", len(saved) == 1 and saved[0]["state"] == "prepared"
                  and not spend_broadcasts and web3.eth.get_transaction_count(agent_address) == nonce_before)

        revoked = send_transaction(web3, principal, contract.functions.revoke(policy_id),
                                   allow_local_evm=True)
        transactions.append(_public_receipt(web3, revoked, "revoke"))
        step("Owner revokes permission", "confirmed",
             "The contract records revocation; already settled transfers are retained.", revoked)
        if effective_refund:
            refunded = send_transaction(web3, principal, contract.functions.refund(policy_id),
                                        allow_local_evm=True)
            transactions.append(_public_receipt(web3, refunded, "refund_unused_escrow"))
            step("Owner withdraws unused escrow", "confirmed",
                 "Only the two unspent purchase units return to the Owner; the merchant keeps its payment.", refunded)
        state_after_revoke = policy_state(contract, policy_id)
        if scenario == "revocation_first":
            check("revocation_does_not_exhaust_budget", state_after_revoke["revoked"]
                  and state_after_revoke["cap"] - state_after_revoke["spent"] - state_after_revoke["refunded"] >= price)

    # Restart the gateway over the same quote database and a new HTTP port; the
    # Agent is also reconstructed over its original private transaction journal.
    with loopback_service(new_gateway()) as (base_url, _, app):
        replacement = payer(base_url)
        try:
            restored = replacement.pay(policy_id) if scenario == "payment_first" else replacement.resume(policy_id)
            payment_receipt = web3.eth.get_transaction_receipt(payment_hash)
            if scenario == "payment_first":
                first_delivery_status = restored["status"]
                first_delivery_is_recovery = restored["body"].get("recovered")
                original_data = restored["body"].get("data")
                step("Original purchase is delivered", "delivered",
                     "After gateway and Agent restart, the original payment releases its first API result.",
                     payment_receipt)
                check("payment_executes_before_revocation", payment_receipt["blockNumber"] < revoked["blockNumber"])
                check("first_delivery_after_revocation", restored["status"] == 200
                      and first_delivery_is_recovery is False and original_data is not None)
            else:
                transactions.append(_public_receipt(web3, payment_receipt, "reverted_payment"))
                step("Recorded payment is rejected", "blocked",
                     "The original signed transaction executes after revocation and actually reverts.", payment_receipt)
                check("revocation_executes_before_payment", revoked["blockNumber"] < payment_receipt["blockNumber"])
                check("original_prepared_payment_reverts", restored["status"] == 409
                      and restored["body"]["error"]["code"] == "PAYMENT_REVERTED"
                      and payment_receipt["status"] == 0)

            nonce_after_execution = web3.eth.get_transaction_count(agent_address)
            repeated = replacement.resume(policy_id)
            recovery_status = repeated["status"]
            repeat_nonce_delta = web3.eth.get_transaction_count(agent_address) - nonce_after_execution
            if scenario == "payment_first":
                step("Repeat recovery returns the same result", "recovered",
                     "The receipt and API data match the first delivery; no second payment is broadcast.",
                     tx_hash=payment_hash)
                check("repeat_recovery_preserves_receipt_and_data", repeated["status"] == 200
                      and repeated["body"].get("recovered") is True
                      and repeated["body"]["receipt"] == restored["body"]["receipt"]
                      and repeated["body"]["data"] == original_data)
            else:
                step("Repeat recovery retains the rejection", "blocked",
                     "Recovery returns the same failed transaction without creating a replacement payment.",
                     tx_hash=payment_hash)
                check("repeat_recovery_does_not_replace_failed_payment", repeated["status"] == 409
                      and repeated["body"]["error"]["code"] == "PAYMENT_REVERTED")
            check("same_transaction_on_restart_and_repeat", restored["transaction_hash"] == payment_hash
                  and repeated["transaction_hash"] == payment_hash)
            check("repeat_recovery_keeps_nonce", repeat_nonce_delta == 0)
        finally:
            replacement.close()

        # A separate fresh request tests the policy, not automatic resumption of
        # the deliberately retained failed journal in the revoke-first case.
        fresh_attempt = payer(base_url, new_purchase=True)
        try:
            denied = fresh_attempt.pay(policy_id)
        finally:
            fresh_attempt.close()
        denial_code = denied["body"].get("error", {}).get("code", "")
        step("A fresh purchase request", "blocked" if denied["status"] == 403 else "recorded",
             f"The API returns HTTP {denied['status']} {denial_code}. "
             + ("No spend transaction was created." if denied["transaction_hash"] is None
                else "Inspect the transaction and failed checks below."))
        check("new_purchase_rejected_after_revocation", denied["status"] == 403
              and denied["body"]["error"]["code"] == "REVOKED"
              and denied["transaction_hash"] is None)

    final = policy_state(contract, policy_id)
    merchant_gain = web3.eth.get_balance(recipient) - merchant_before
    expected_gain = price if scenario == "payment_first" else 0
    expected_refund = 2 * price if effective_refund else 0
    final_entries = json.loads(journal.read_text(encoding="utf-8"))["entries"]
    check("merchant_keeps_only_valid_payment", merchant_gain == expected_gain)
    check("spent_and_refunded_match_execution_order", final["spent"] == expected_gain
          and final["refunded"] == expected_refund and final["revoked"])
    check("no_duplicate_spend", len(spend_broadcasts) == 1
          and spend_broadcasts[0].lower() == payment_hash.lower())
    check("only_original_agent_transaction_consumes_nonce",
          web3.eth.get_transaction_count(agent_address) - nonce_before == 1)
    check("one_original_purchase_journal_entry", len(final_entries) == 1
          and final_entries[0]["state"] == ("delivered" if scenario == "payment_first" else "reverted"))

    return {"run_id": run_id, "scenario": scenario, "mode": "local-evm",
        "injected_fault": ("delivery_unavailable_before_first_delivery" if scenario == "payment_first"
                           else "pause_after_signing_before_broadcast"),
        "passed": all(item["passed"] for item in checks), "checks": checks, "timeline": timeline,
        "chain": {"chain_id": web3.eth.chain_id, "contract": contract.address,
                  "contract_source_sha256": load_artifact()["sourceSha256"],
                  "price_wei": str(price), "cap_wei": str(cap)},
        "outcome": {"merchant_gain_wei": str(merchant_gain), "spent_wei": str(final["spent"]),
                    "refunded_wei": str(final["refunded"]), "spend_broadcasts": len(spend_broadcasts),
                    "agent_nonce_delta": web3.eth.get_transaction_count(agent_address) - nonce_before,
                    "repeat_recovery_nonce_delta": repeat_nonce_delta,
                    "first_attempt_status": first_attempt_status,
                    "first_delivery_status": first_delivery_status, "first_delivery_was_recovery": first_delivery_is_recovery,
                    "recovery_status": recovery_status, "new_purchase_status": denied["status"],
                    "payment_status": int(payment_receipt["status"]), "refund_unused_applied": effective_refund},
        "transactions": transactions, "gas_fees": summarize_fees(transactions),
        "public_chain_transactions": [], "live_provider_run": False,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "limits": ["Controlled fault injection on a fresh local EVM; not a public-chain latency measurement.",
                   "The synthetic demo roles share a coordinator process; the strict service is unchanged.",
                   "A reverted transaction consumes nonce and gas; repeat recovery creates no duplicate purchase."]}


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["payment_first", "revocation_first"]
    refund_unused: StrictBool = True


class PolicyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["budget_limit", "expired_policy", "per_payment_limit"]


def create_feedback_app(*, runtime_parent=None) -> FastAPI:
    """Create a loopback-only synthetic lab, without loading existing identities."""
    app = FastAPI(title="AgentPay Guard - feedback replay lab", version="0.1.0")
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    running = threading.Lock()

    def public_json(body, status=200):
        return JSONResponse(body, status_code=status, headers={"Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY"})

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host_header = request.headers.get("host", "")
        try:
            parsed = urlsplit("//" + host_header)
            port = parsed.port
            if (parsed.username is not None or parsed.password is not None
                    or parsed.path or parsed.query or parsed.fragment):
                raise ValueError("Malformed Host")
            host = parsed.hostname
        except ValueError:
            return public_json({"error": {"code": "INVALID_HOST", "message": "Malformed Host header"}}, 400)
        if host not in {"localhost", "127.0.0.1", "::1"}:
            return public_json({"error": {"code": "LOCAL_ONLY", "message": "This lab is loopback-only"}}, 403)
        origin = request.headers.get("origin")
        if origin:
            try:
                value = urlsplit(origin)
                same = (value.scheme == request.url.scheme and value.netloc.lower() == host_header.lower()
                        and not value.path and not value.query and not value.fragment)
            except ValueError:
                same = False
            if not same:
                return public_json({"error": {"code": "ORIGIN_REJECTED", "message": "Cross-origin runs are disabled"}}, 403)
        if request.method == "POST":
            try:
                length = int(request.headers.get("content-length", "0"))
            except ValueError:
                return public_json({"error": {"code": "INVALID_LENGTH", "message": "Invalid Content-Length"}}, 400)
            if not 0 <= length <= 65536:
                return public_json({"error": {"code": "BODY_TOO_LARGE", "message": "Request body must be at most 64 KiB"}}, 413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/")
    def home():
        return FileResponse(STATIC / "feedback_lab.html")

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "local-evm", "demo": "feedback-replay",
                "synthetic_funds": True, "live_provider_run": False}

    @app.post("/api/feedback/run")
    def replay(command: FeedbackRequest):
        if not running.acquire(blocking=False):
            return public_json({"error": {"code": "LAB_BUSY", "message": "Wait for the current replay to finish"}}, 409)
        try:
            return public_json(run_scenario(command.scenario, command.refund_unused,
                                            runtime_parent=runtime_parent))
        except Exception:
            return public_json({"error": {"code": "REPLAY_FAILED",
                "message": "The replay did not complete. No public transaction or provider call was made."}}, 500)
        finally:
            running.release()

    @app.post("/api/policy/run")
    def policy_replay(command: PolicyRequest):
        if not running.acquire(blocking=False):
            return public_json({"error": {"code": "LAB_BUSY", "message": "Wait for the current replay to finish"}}, 409)
        try:
            return public_json(run_policy_scenario(command.scenario, runtime_parent=runtime_parent))
        except Exception:
            return public_json({"error": {"code": "REPLAY_FAILED",
                "message": "The local policy run did not complete. No public transaction or provider call was made."}}, 500)
        finally:
            running.release()

    return app
