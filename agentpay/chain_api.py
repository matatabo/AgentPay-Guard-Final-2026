"""A keyless HTTP 402 gateway for DelegatedPayments test-ETH receipts.

Author: MU JIAN. Public-chain delivery waits for configurable L2 confirmations;
these confirmations do not establish Ethereum L1 finality.

Last modified by: MU JIAN.
"""
from __future__ import annotations

import base64
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time
import secrets

from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from web3 import Web3, EthereumTesterProvider

from .evm import contract_at, policy_state, verify_payment_receipt
from .gas_fees import transaction_fee

RESOURCE = "/paid/insight"
RESOURCE_HASH = Web3.to_hex(Web3.keccak(text=RESOURCE))
BASE_SEPOLIA_CHAIN_ID = 84532


def hex32(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"0x[0-9a-fA-F]{64}", value):
        raise ValueError("Expected a 0x-prefixed bytes32 value")
    return value.lower()


def receipt_message(*, chain_id, contract, policy_id, challenge_id, transaction_hash,
                    principal, agent, recipient, amount, resource_hash):
    """EIP-191 delivery authentication, bound to the exact chain and purchase."""
    payload = {"domain": "agentpay-chain-delivery:v1", "chain_id": int(chain_id),
               "contract": contract.lower(), "policy_id": hex32(policy_id),
               "challenge_id": hex32(challenge_id), "transaction_hash": hex32(transaction_hash),
               "principal": principal.lower(), "agent": agent.lower(),
               "recipient": recipient.lower(), "amount": str(amount),
               "resource_hash": hex32(resource_hash)}
    return encode_defunct(text=json.dumps(payload, sort_keys=True, separators=(",", ":")))


class ChainGateway:
    def __init__(self, web3, contract_address, principal, recipient, data_dir, *,
                 price_wei=10**12, confirmations=2, allow_local_evm=False):
        self.web3 = web3
        self.chain_id = web3.eth.chain_id
        local = allow_local_evm and isinstance(web3.provider, EthereumTesterProvider)
        if self.chain_id != BASE_SEPOLIA_CHAIN_ID and not local:
            raise ValueError("Only Base Sepolia (84532) or an explicit in-process test EVM is supported")
        if (type(price_wei) is not int or price_wei <= 0
                or type(confirmations) is not int or confirmations < 1):
            raise ValueError("Positive integer price and confirmation count required")
        self.contract = contract_at(web3, Web3.to_checksum_address(contract_address))
        self.principal = Web3.to_checksum_address(principal)
        self.recipient = Web3.to_checksum_address(recipient)
        self.price = price_wei
        self.confirmations = confirmations
        directory = Path(data_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.db_path = directory / "chain-delivery.sqlite3"
        with closing(self.connect()) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS quotes (
                    challenge_id TEXT PRIMARY KEY, policy_id TEXT NOT NULL,
                    agent TEXT NOT NULL, issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL, transaction_hash TEXT UNIQUE,
                    response_json TEXT
                );
                CREATE TABLE IF NOT EXISTS delivery_audit (
                    id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL,
                    policy_id TEXT, challenge_id TEXT, transaction_hash TEXT,
                    event TEXT NOT NULL
                );
            """)

    def connect(self):
        db = sqlite3.connect(self.db_path, isolation_level=None, timeout=15)
        db.row_factory = sqlite3.Row
        return db

    def require_network(self):
        if self.web3.eth.chain_id != self.chain_id:
            raise ValueError("RPC network changed; receipt verification is disabled")

    def audit_denial(self, policy_id, code):
        with closing(self.connect()) as db:
            db.execute("INSERT INTO delivery_audit(timestamp,policy_id,event) VALUES(?,?,?)",
                       (int(time.time()), str(policy_id)[:66], "denied:" + code))

    def policy(self, policy_id):
        policy = policy_state(self.contract, hex32(policy_id))
        if policy["principal"].lower() != self.principal.lower():
            raise ValueError("Policy principal does not match this API")
        if policy["recipient"].lower() != self.recipient.lower():
            raise ValueError("Policy recipient does not match this API")
        resource_hash = Web3.to_hex(policy["resource_hash"]) if not isinstance(policy["resource_hash"], str) else policy["resource_hash"]
        if hex32(resource_hash) != hex32(RESOURCE_HASH):
            raise ValueError("Policy resource does not match this API")
        return policy

    def quote(self, policy_id):
        self.require_network()
        policy_id = hex32(policy_id)
        policy = self.policy(policy_id)
        now = int(self.web3.eth.get_block("latest")["timestamp"])
        if policy["revoked"]:
            return 403, {"error": {"code": "REVOKED", "message": "On-chain delegation is revoked"}}
        if now < policy["valid_from"] or now >= policy["expires_at"]:
            return 403, {"error": {"code": "EXPIRED_OR_NOT_STARTED", "message": "Delegation is outside its validity period"}}
        if self.price > policy["per_payment_cap"] or self.price > policy["cap"] - policy["spent"] - policy["refunded"]:
            return 403, {"error": {"code": "BUDGET_EXCEEDED", "message": "No sufficient on-chain allowance"}}
        challenge = "0x" + secrets.token_hex(32)
        # This is a client signing deadline, not a contract settlement deadline.
        # The fixed-price contract has no quote-expiry argument: an exact payment
        # mined later must remain redeemable rather than stranding paid funds.
        with closing(self.connect()) as db:
            db.execute("INSERT INTO quotes(challenge_id,policy_id,agent,issued_at,expires_at) VALUES(?,?,?,?,?)",
                       (challenge, policy_id, policy["agent"], now, now + 300))
        return 402, {"payment_required": {"protocol": "agentpay-evm-v1", "chain_id": self.chain_id,
                    "contract": self.contract.address, "policy_id": policy_id, "challenge_id": challenge,
                    "principal": self.principal, "agent": policy["agent"], "recipient": self.recipient,
                    "amount": str(self.price), "currency": "test-ETH-wei", "resource": RESOURCE,
                    "resource_hash": "0x" + hex32(RESOURCE_HASH)[2:], "expires_at": now + 300,
                    "expiry_semantics": "client-signing-deadline",
                    "confirmations": self.confirmations}}

    def deliver(self, policy_id, proof):
        self.require_network()
        policy_id = hex32(policy_id)
        if set(proof) != {"policy_id", "challenge_id", "transaction_hash", "signature"}:
            raise ValueError("Invalid chain payment envelope")
        if hex32(proof["policy_id"]) != policy_id:
            raise ValueError("Policy does not match the requested resource")
        challenge_id = hex32(proof["challenge_id"])
        tx_hash = hex32(proof["transaction_hash"])
        with closing(self.connect()) as db:
            quote = db.execute("SELECT * FROM quotes WHERE challenge_id=? AND policy_id=?", (challenge_id, policy_id)).fetchone()
        if not quote:
            raise ValueError("Unknown challenge; request a quote from this gateway first")
        fields = dict(chain_id=self.chain_id, contract=self.contract.address, policy_id=policy_id,
                      challenge_id=challenge_id, transaction_hash=tx_hash, principal=self.principal,
                      agent=quote["agent"], recipient=self.recipient, amount=self.price,
                      resource_hash=RESOURCE_HASH)
        signer = Account.recover_message(receipt_message(**fields), signature=proof["signature"])
        if signer.lower() != quote["agent"].lower():
            raise ValueError("Delivery must be signed by the delegated agent")
        receipt = self.web3.eth.get_transaction_receipt(tx_hash)
        if self.web3.eth.block_number - receipt["blockNumber"] + 1 < self.confirmations:
            return 425, {"error": {"code": "PAYMENT_UNCONFIRMED", "message": "Wait for the required L2 confirmations, then retry the same proof"}}
        expected = {k: fields[k] for k in ("policy_id", "challenge_id", "principal", "agent", "recipient", "amount", "resource_hash")}
        verified = verify_payment_receipt(self.web3, self.contract, tx_hash, expected=expected,
                                          confirmations=self.confirmations)
        block = self.web3.eth.get_block(verified["block_number"])
        settled_at = int(block["timestamp"])
        if settled_at < quote["issued_at"]:
            raise ValueError("Payment was mined before this quote was issued")
        # A verified event proves the contract's policy validity and revocation
        # checks succeeded at settlement. Quote TTL cannot undo that transfer.
        settled_late = settled_at >= quote["expires_at"]
        # Fee RPC observations are supplementary and happen before taking the
        # SQLite write lock. A recovered result may enrich missing fee metadata
        # without changing its original purchase, data, or payment transaction.
        cached = json.loads(quote["response_json"]) if quote["response_json"] else {}
        fee_info = cached.get("receipt", {}).get("gas_fee")
        if not (fee_info or {}).get("complete"):
            fee_info = transaction_fee(self.web3, receipt)
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT * FROM quotes WHERE challenge_id=?", (challenge_id,)).fetchone()
                if row["transaction_hash"]:
                    if row["transaction_hash"] != tx_hash:
                        raise ValueError("Challenge already delivered for another payment")
                    body = json.loads(row["response_json"])
                    recorded_fee = body.get("receipt", {}).get("gas_fee")
                    if recorded_fee is None or (not recorded_fee.get("complete") and fee_info.get("complete")):
                        body["receipt"]["gas_fee"] = fee_info
                        db.execute("UPDATE quotes SET response_json=? WHERE challenge_id=?",
                                   (json.dumps(body), challenge_id))
                    body["recovered"] = True
                    event = "recovered"
                else:
                    body = {"ok": True, "recovered": False, "receipt": {
                        "settlement": "base-sepolia" if self.chain_id == 84532 else "local-evm",
                        "chain_id": self.chain_id, "contract": self.contract.address,
                        "policy_id": policy_id, "challenge_id": challenge_id, "transaction_hash": tx_hash,
                        "block_number": verified["block_number"], "block_hash": verified["block_hash"],
                        "amount": str(self.price), "currency": "test-ETH-wei",
                        "gas_fee": fee_info,
                        "quote_issued_at": quote["issued_at"],
                        "quote_expires_at": quote["expires_at"],
                        "settled_at": settled_at,
                        "settled_after_quote_expiry": settled_late,
                        "confirmations_at_first_delivery": verified["confirmations"]},
                        "data": {"service": "Synthetic market insight API", "symbol": "DEMO", "signal": "HOLD",
                                 "summary": "Synthetic demonstration data; no external market feed."}}
                    db.execute("UPDATE quotes SET transaction_hash=?,response_json=? WHERE challenge_id=?",
                               (tx_hash, json.dumps(body), challenge_id))
                    event = "delivered_after_quote_expiry" if settled_late else "delivered"
                db.execute("INSERT INTO delivery_audit(timestamp,policy_id,challenge_id,transaction_hash,event) VALUES(?,?,?,?,?)",
                           (int(time.time()), policy_id, challenge_id, tx_hash, event))
                db.commit()
                return 200, body
            except BaseException:
                db.rollback()
                raise


def create_chain_app(web3, contract_address, principal, recipient, data_dir, **options):
    gateway = ChainGateway(web3, contract_address, principal, recipient, data_dir, **options)
    app = FastAPI(title="AgentPay Guard - test EVM payment gateway", version="0.2.0")
    app.state.gateway = gateway

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "base-sepolia" if gateway.chain_id == 84532 else "local-evm",
                "chain_id": gateway.chain_id, "contract": gateway.contract.address}

    @app.get(RESOURCE)
    def paid_insight(policy_id: str, request: Request):
        try:
            value = request.headers.get("X-Agent-Payment")
            if value is None:
                status, body = gateway.quote(policy_id)
            else:
                if len(value) > 16384:
                    raise ValueError("Oversized proof")
                proof = json.loads(base64.b64decode(value, validate=True))
                if not isinstance(proof, dict):
                    raise ValueError("Expected a payment envelope")
                status, body = gateway.deliver(policy_id, proof)
        except (ValueError, TypeError, KeyError, RecursionError) as error:
            waiting = str(error).startswith(("PAYMENT_NOT_FOUND", "PAYMENT_NOT_CONFIRMED"))
            status, body = (425 if waiting else 403), {"error": {
                "code": "PAYMENT_UNCONFIRMED" if waiting else "INVALID_CHAIN_PAYMENT", "message": str(error)}}
        except Exception:
            # RPC outage or unavailable receipt: fail closed, let the agent retry.
            status, body = 503, {"error": {"code": "CHAIN_VERIFICATION_UNAVAILABLE", "message": "Receipt verification is unavailable; retry the same payment proof"}}
        if status >= 400 and status != 402:
            gateway.audit_denial(policy_id, body["error"]["code"])
        response = JSONResponse(body, status_code=status)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    return app
