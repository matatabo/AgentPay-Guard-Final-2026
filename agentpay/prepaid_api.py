"""Fixed prepaid API-call packs over the existing payment contract.

Paid pack rights survive revocation; revocation still blocks new payments.
Usage is authenticated and atomically metered by the merchant's SQLite ledger.
Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

import base64
from contextlib import closing
import json
import re
import time

from eth_account import Account
from eth_account.messages import encode_defunct
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictStr
from web3 import Web3

from .chain_api import ChainGateway, RESOURCE, RESOURCE_HASH, hex32
from .evm import verify_payment_receipt

PACK_VERSION = "agentpay-call-pack-v1"


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def pack_challenge(quote):
    """Commit fixed package terms and payment scope into the on-chain challenge."""
    terms = quote["prepaid_terms"]
    if not isinstance(terms, dict) or set(terms) != {
            "version", "units", "unit_price_wei", "total_price_wei", "salt"}:
        raise ValueError("Invalid prepaid terms")
    if terms["version"] != PACK_VERSION or type(terms["units"]) is not int or not 1 <= terms["units"] <= 1000:
        raise ValueError("Invalid prepaid units/version")
    for name in ("unit_price_wei", "total_price_wei"):
        if not isinstance(terms[name], str) or not re.fullmatch(r"[1-9][0-9]*", terms[name]):
            raise ValueError("Pack prices must be positive decimal wei strings")
    if int(terms["unit_price_wei"]) * terms["units"] != int(terms["total_price_wei"]) or quote["amount"] != terms["total_price_wei"]:
        raise ValueError("Pack total does not match its units and unit price")
    if type(quote["chain_id"]) is not int or type(quote["expires_at"]) is not int:
        raise ValueError("Pack chain and expiry must be integers")
    payload = {"domain": PACK_VERSION, "chain_id": quote["chain_id"],
        "contract": quote["contract"].lower(), "principal": quote["principal"].lower(),
        "agent": quote["agent"].lower(), "recipient": quote["recipient"].lower(),
        "policy_id": hex32(quote["policy_id"]), "resource": quote["resource"],
        "resource_hash": hex32(quote["resource_hash"]), "amount": quote["amount"],
        "currency": quote["currency"], "expires_at": quote["expires_at"],
        "prepaid_terms": {**terms, "salt": hex32(terms["salt"])}}
    return Web3.to_hex(Web3.keccak(text=_canonical(payload)))


def usage_message(*, chain_id, contract, policy_id, transaction_hash, agent,
                  request_id, operation="use"):
    """EIP-191 authentication; status signatures cannot authorize consumption."""
    if operation not in {"use", "status"}:
        raise ValueError("Unknown prepaid operation")
    payload = {"domain": "agentpay-prepaid-usage:v1", "operation": operation,
        "chain_id": int(chain_id), "contract": contract.lower(),
        "policy_id": hex32(policy_id), "transaction_hash": hex32(transaction_hash),
        "agent": agent.lower(), "request_id": hex32(request_id),
        "resource_hash": hex32(RESOURCE_HASH)}
    return encode_defunct(text=_canonical(payload))


class PrepaidGateway(ChainGateway):
    def __init__(self, web3, contract_address, principal, recipient, data_dir, *,
                 unit_price_wei, pack_units=10, confirmations=2, allow_local_evm=False):
        if type(unit_price_wei) is not int or unit_price_wei <= 0 or type(pack_units) is not int or not 1 <= pack_units <= 1000:
            raise ValueError("Positive integer unit price and 1..1000 units required")
        self.unit_price = unit_price_wei
        self.pack_units = pack_units
        super().__init__(web3, contract_address, principal, recipient, data_dir,
            price_wei=unit_price_wei * pack_units, confirmations=confirmations,
            allow_local_evm=allow_local_evm)
        identity = _canonical({"version": PACK_VERSION, "chain_id": self.chain_id,
            "contract": self.contract.address.lower(), "principal": self.principal.lower(),
            "recipient": self.recipient.lower(), "resource_hash": hex32(RESOURCE_HASH),
            "unit_price_wei": str(unit_price_wei), "units": pack_units})
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS prepaid_config (
                    id INTEGER PRIMARY KEY CHECK(id=1), config_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pack_quotes (
                    challenge_id TEXT PRIMARY KEY, quote_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS packs (
                    transaction_hash TEXT PRIMARY KEY, challenge_id TEXT NOT NULL UNIQUE,
                    policy_id TEXT NOT NULL, agent TEXT NOT NULL,
                    units INTEGER NOT NULL, unit_price_wei TEXT NOT NULL,
                    total_price_wei TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pack_usage (
                    transaction_hash TEXT NOT NULL, request_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL, response_json TEXT NOT NULL,
                    PRIMARY KEY(transaction_hash,request_id));
            """)
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT config_json FROM prepaid_config WHERE id=1").fetchone()
            if previous is not None and previous["config_json"] != identity:
                db.rollback()
                raise ValueError("Prepaid ledger identity or immutable pricing changed")
            db.execute("INSERT OR IGNORE INTO prepaid_config(id,config_json) VALUES(1,?)", (identity,))
            db.commit()

    def quote(self, policy_id):
        status, body = super().quote(policy_id)
        if status != 402:
            return status, body
        quote = body["payment_required"]
        old_challenge = quote["challenge_id"]
        quote["prepaid_terms"] = {"version": PACK_VERSION, "units": self.pack_units,
            "unit_price_wei": str(self.unit_price), "total_price_wei": str(self.price),
            "salt": old_challenge}
        quote["challenge_id"] = pack_challenge(quote)
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("UPDATE quotes SET challenge_id=? WHERE challenge_id=?",
                           (quote["challenge_id"], old_challenge))
                db.execute("INSERT INTO pack_quotes(challenge_id,quote_json) VALUES(?,?)",
                           (quote["challenge_id"], _canonical(quote)))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return status, body

    @staticmethod
    def _pack(db, row):
        used = db.execute("SELECT COUNT(*) FROM pack_usage WHERE transaction_hash=?",
                          (row["transaction_hash"],)).fetchone()[0]
        return {"purchase_transaction_hash": row["transaction_hash"],
            "policy_id": row["policy_id"], "agent": row["agent"],
            "units": row["units"], "used": used, "remaining": row["units"] - used,
            "unit_price_wei": row["unit_price_wei"], "total_price_wei": row["total_price_wei"]}

    def deliver(self, policy_id, proof):
        challenge = hex32(proof["challenge_id"])
        with closing(self.connect()) as db:
            saved = db.execute("SELECT quote_json FROM pack_quotes WHERE challenge_id=?", (challenge,)).fetchone()
        if saved is None:
            raise ValueError("This payment was not quoted as a prepaid pack")
        quote = json.loads(saved["quote_json"])
        if pack_challenge(quote) != challenge or hex32(quote["policy_id"]) != hex32(policy_id):
            raise ValueError("Prepaid quote commitment mismatch")
        status, body = super().deliver(policy_id, proof)
        if status != 200:
            return status, body
        tx_hash = hex32(proof["transaction_hash"])
        terms = quote["prepaid_terms"]
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("INSERT OR IGNORE INTO packs(transaction_hash,challenge_id,policy_id,agent,units,unit_price_wei,total_price_wei) VALUES(?,?,?,?,?,?,?)",
                    (tx_hash, challenge, hex32(policy_id), quote["agent"], terms["units"],
                     terms["unit_price_wei"], terms["total_price_wei"]))
                row = db.execute("SELECT * FROM packs WHERE transaction_hash=?", (tx_hash,)).fetchone()
                if row is None or row["challenge_id"] != challenge:
                    raise ValueError("Prepaid transaction already belongs to another pack")
                public = self._pack(db, row)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return status, {"ok": True, "recovered": body["recovered"], "receipt": body["receipt"], "pack": public}

    def authenticated_pack(self, transaction_hash, request_id, signature, operation):
        """Check authentication before returning data or attempting consumption."""
        transaction_hash, request_id = hex32(transaction_hash), hex32(request_id)
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM packs WHERE transaction_hash=?", (transaction_hash,)).fetchone()
        if row is None:
            return None, (404, {"error": {"code": "PACK_NOT_FOUND", "message": "No delivered prepaid pack has this transaction"}})
        try:
            if not isinstance(signature, str) or not re.fullmatch(r"0x[0-9a-fA-F]{130}", signature):
                raise ValueError
            message = usage_message(chain_id=self.chain_id, contract=self.contract.address,
                policy_id=row["policy_id"], transaction_hash=transaction_hash, agent=row["agent"],
                request_id=request_id, operation=operation)
            if Account.recover_message(message, signature=signature).lower() != row["agent"].lower():
                raise ValueError
        except Exception:
            return None, (401, {"error": {"code": "AUTH_FAILED", "message": "Pack usage must be signed by its delegated Agent"}})
        # A paid entitlement survives revocation/expiry, but does not survive
        # disappearance of its canonical payment following a chain reorg.
        self.require_network()
        expected = {"policy_id": row["policy_id"], "challenge_id": row["challenge_id"],
            "principal": self.principal, "agent": row["agent"], "recipient": self.recipient,
            "amount": int(row["total_price_wei"]), "resource_hash": RESOURCE_HASH}
        verify_payment_receipt(self.web3, self.contract, transaction_hash,
                               expected=expected, confirmations=self.confirmations)
        return row, None

    def status(self, transaction_hash, request_id, signature):
        row, denial = self.authenticated_pack(transaction_hash, request_id, signature, "status")
        if denial:
            return denial
        with closing(self.connect()) as db:
            return 200, {"ok": True, "pack": self._pack(db, row)}

    def use(self, transaction_hash, request_id, signature):
        row, denial = self.authenticated_pack(transaction_hash, request_id, signature, "use")
        if denial:
            return denial
        request_id = hex32(request_id)
        with closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                previous = db.execute("SELECT response_json FROM pack_usage WHERE transaction_hash=? AND request_id=?",
                                      (row["transaction_hash"], request_id)).fetchone()
                if previous:
                    db.rollback()
                    return 200, json.loads(previous["response_json"])
                public = self._pack(db, row)
                if public["remaining"] <= 0:
                    db.rollback()
                    return 403, {"error": {"code": "PACK_EXHAUSTED", "message": "No prepaid calls remain; a new pack requires a new authorized payment"}}
                public["used"] += 1
                public["remaining"] -= 1
                body = {"ok": True, "pack": public, "request_id": request_id,
                    "data": {"service": "Synthetic market insight API", "symbol": "DEMO", "signal": "HOLD",
                             "call_index": public["used"],
                             "summary": "Synthetic prepaid demonstration data; no external market feed."}}
                db.execute("INSERT INTO pack_usage(transaction_hash,request_id,created_at,response_json) VALUES(?,?,?,?)",
                           (row["transaction_hash"], request_id, int(time.time()), _canonical(body)))
                db.commit()
                return 200, body
            except BaseException:
                db.rollback()
                raise


class UsageCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    transaction_hash: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{64}$")
    request_id: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{64}$")
    signature: StrictStr = Field(pattern=r"^0x[0-9a-fA-F]{130}$")


def create_prepaid_app(web3, contract_address, principal, recipient, data_dir, *,
                       unit_price_wei, pack_units=10, confirmations=2, allow_local_evm=False):
    gateway = PrepaidGateway(web3, contract_address, principal, recipient, data_dir,
        unit_price_wei=unit_price_wei, pack_units=pack_units, confirmations=confirmations,
        allow_local_evm=allow_local_evm)
    app = FastAPI(title="AgentPay prepaid call packs", docs_url=None, redoc_url=None)
    app.state.gateway = gateway

    @app.middleware("http")
    async def limits(request: Request, call_next):
        if request.method == "POST":
            body = bytearray()
            async for chunk in request.stream():
                body.extend(chunk)
                if len(body) > 4096:
                    return JSONResponse({"error": {"code": "BODY_TOO_LARGE", "message": "Pack request exceeds 4 KiB"}}, status_code=413)
            request._body = bytes(body)
        response = await call_next(request)
        response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "mode": "base-sepolia" if gateway.chain_id == 84532 else "local-evm",
                "service": "prepaid-pack-gateway", "units": gateway.pack_units}

    @app.get(RESOURCE)
    def purchase(policy_id: str, request: Request):
        try:
            encoded = request.headers.get("X-Agent-Payment")
            if encoded is None:
                status, body = gateway.quote(policy_id)
            else:
                if len(encoded) > 16384:
                    raise ValueError("Oversized payment proof")
                proof = json.loads(base64.b64decode(encoded, validate=True))
                if not isinstance(proof, dict):
                    raise ValueError("Invalid payment proof")
                status, body = gateway.deliver(policy_id, proof)
        except (ValueError, TypeError, KeyError, RecursionError):
            status, body = 403, {"error": {"code": "INVALID_PACK_PAYMENT", "message": "The recorded pack payment could not be verified"}}
        except Exception:
            status, body = 503, {"error": {"code": "CHAIN_VERIFICATION_UNAVAILABLE", "message": "Retry the same pack purchase after the chain is available"}}
        return JSONResponse(body, status_code=status)

    def run_usage(command, operation):
        try:
            status, body = getattr(gateway, operation)(command.transaction_hash, command.request_id, command.signature)
        except Exception:
            status, body = 503, {"error": {"code": "PACK_VERIFICATION_UNAVAILABLE", "message": "The original purchase cannot currently be verified; retry the same request ID"}}
        return JSONResponse(body, status_code=status)

    @app.post("/api/packs/use")
    def use(command: UsageCommand):
        return run_usage(command, "use")

    @app.post("/api/packs/status")
    def status(command: UsageCommand):
        return run_usage(command, "status")

    return app
