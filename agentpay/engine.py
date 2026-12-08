"""Policy verification and simulated settlement in one SQLite transaction.

This is deliberately a local, centralized enforcement point. The ledger is not
a blockchain and a committed revocation does not undo an earlier payment.
"""

from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Callable
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import ValidationError

from .crypto import generate_key, load_public_key, public_key_b64, sign_payload, verify_envelope
from .models import Delegation, Payment, ReceiptQuery, Revocation

PRICE = 25
CURRENCY = "SIM"
RECIPIENT = "merchant-demo"
RESOURCE = "/paid/insight"
PRINCIPAL_ID = "principal-demo"
AGENT_ID = "agent-demo"


class PaymentEngine:
    def __init__(self, data_dir: str | Path, clock: Callable[[], float] = time.time,
                 *, enable_demo: bool = False, principal_public_key_path: str | Path | None = None):
        self.data_dir = Path(data_dir).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.data_dir.chmod(0o700)
        self.clock = clock
        self.demo_enabled = enable_demo
        if enable_demo:
            self.principal_key = self._load_key("principal.pem")
            self.agent_key = self._load_key("agent.pem")
            self.trusted_principal_public_key = public_key_b64(self.principal_key)
        else:
            if any((self.data_dir / name).exists() for name in ("principal.pem", "agent.pem")):
                raise ValueError("Strict server directory contains demo private keys; use the separate server directory")
            public_path = Path(principal_public_key_path) if principal_public_key_path else self.data_dir / "principal.pub"
            try:
                self.trusted_principal_public_key = public_key_b64(load_public_key(public_path))
            except FileNotFoundError as error:
                raise FileNotFoundError("Principal public key is missing. Run python scripts/init_identities.py first, or use --demo explicitly.") from error
        self.db_path = self.data_dir / "ledger.sqlite3"
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS policies (
                    policy_id TEXT PRIMARY KEY, payload TEXT NOT NULL,
                    envelope TEXT NOT NULL, spent INTEGER NOT NULL DEFAULT 0,
                    revoked INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS challenges (
                    challenge_id TEXT PRIMARY KEY, expires_at INTEGER NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS receipts (
                    request_id TEXT PRIMARY KEY, challenge_id TEXT NOT NULL UNIQUE,
                    policy_id TEXT NOT NULL, amount INTEGER NOT NULL,
                    settled_at INTEGER NOT NULL, response_json TEXT,
                    FOREIGN KEY(policy_id) REFERENCES policies(policy_id)
                );
                CREATE TABLE IF NOT EXISTS revocation_nonces (
                    request_id TEXT PRIMARY KEY, policy_id TEXT NOT NULL,
                    used_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER NOT NULL, policy_id TEXT,
                    event TEXT NOT NULL, decision TEXT NOT NULL, reason TEXT NOT NULL,
                    amount INTEGER, request_id TEXT
                );
                CREATE INDEX IF NOT EXISTS audit_policy ON audit(policy_id);
            """)
            # Old demonstration ledgers remain readable. Their receipts have no
            # saved delivery result and cannot claim response recovery.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(receipts)")}
            if "response_json" not in columns:
                db.execute("ALTER TABLE receipts ADD COLUMN response_json TEXT")

    def _load_key(self, name: str) -> Ed25519PrivateKey:
        path = self.data_dir / name
        if not path.exists():
            key = generate_key()
            raw = key.private_bytes(serialization.Encoding.PEM,
                                    serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
            # Exclusive creation avoids replacing an existing identity on restart.
            try:
                with path.open("xb") as stream:
                    stream.write(raw)
                if os.name != "nt":
                    path.chmod(0o600)
            except FileExistsError:
                pass
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise ValueError(f"{name} must contain an Ed25519 private key")
        return key

    def _connect(self):
        db = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @contextmanager
    def _transaction(self):
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def now(self) -> int:
        return int(self.clock())

    @staticmethod
    def _claimed_payload(envelope):
        if isinstance(envelope, dict) and isinstance(envelope.get("payload"), dict):
            return envelope["payload"]
        return {}

    def _audit(self, db, event, decision, reason, payload):
        def identifier(name):
            value = payload.get(name)
            return value[:128] if isinstance(value, str) else None
        amount = payload.get("amount")
        if type(amount) is not int or not 0 < amount <= 1_000_000_000_000:
            amount = None
        db.execute("""INSERT INTO audit
            (timestamp,policy_id,event,decision,reason,amount,request_id)
            VALUES (?,?,?,?,?,?,?)""", (
            self.now(), identifier("policy_id"), event, decision, reason,
            amount, identifier("request_id"),
        ))

    def _deny(self, db, status, code, message, event, payload):
        self._audit(db, event, "denied", code, payload)
        return status, {"error": {"code": code, "message": message}}

    def reject(self, status, code, message, event="payment", payload=None):
        with self._transaction() as db:
            return self._deny(db, status, code, message, event, payload or {})

    def register(self, envelope):
        payload = self._claimed_payload(envelope)
        with self._transaction() as db:
            if not verify_envelope(self.trusted_principal_public_key, envelope, "delegation:v1"):
                return self._deny(db, 403, "INVALID_SIGNATURE", "Delegation must be signed by the trusted principal.", "delegation", payload)
            try:
                policy = Delegation.model_validate(payload)
                Ed25519PublicKey.from_public_bytes(base64.b64decode(policy.agent_public_key, validate=True))
            except (ValidationError, ValueError, TypeError):
                return self._deny(db, 422, "INVALID_POLICY", "Policy fields or agent public key are invalid.", "delegation", payload)
            if policy.principal_id != PRINCIPAL_ID:
                return self._deny(db, 403, "PRINCIPAL_MISMATCH", "Unknown principal identity.", "delegation", payload)
            if db.execute("SELECT 1 FROM policies WHERE policy_id=?", (policy.policy_id,)).fetchone():
                return self._deny(db, 409, "POLICY_EXISTS", "Policy identifiers are immutable and cannot be reused.", "delegation", payload)
            db.execute("INSERT INTO policies(policy_id,payload,envelope,created_at) VALUES(?,?,?,?)", (
                policy.policy_id, json.dumps(payload), json.dumps(envelope), self.now(),
            ))
            self._audit(db, "delegation", "accepted", "AUTHORIZED", payload)
            return 201, {"policy_id": policy.policy_id, "policy": policy.model_dump(), "spent": 0, "remaining": policy.spending_cap, "revoked": False}

    def new_challenge(self):
        challenge = {"challenge_id": str(uuid4()), "amount": PRICE, "currency": CURRENCY,
                     "recipient": RECIPIENT, "resource": RESOURCE, "expires_at": self.now() + 120}
        with self._transaction() as db:
            db.execute("INSERT INTO challenges(challenge_id,expires_at) VALUES(?,?)",
                       (challenge["challenge_id"], challenge["expires_at"]))
        return challenge

    def pay(self, envelope):
        payload = self._claimed_payload(envelope)
        with self._transaction() as db:
            try:
                payment = Payment.model_validate(payload)
            except ValidationError:
                return self._deny(db, 422, "INVALID_PAYMENT", "Payment fields must match the strict payment schema.", "payment", payload)
            row = db.execute("SELECT * FROM policies WHERE policy_id=?", (payment.policy_id,)).fetchone()
            if not row:
                return self._deny(db, 404, "UNKNOWN_POLICY", "No such delegation policy.", "payment", payload)
            policy = Delegation.model_validate_json(row["payload"])
            if not verify_envelope(policy.agent_public_key, envelope, "payment:v1"):
                return self._deny(db, 403, "INVALID_SIGNATURE", "Payment must be signed by the delegated agent key.", "payment", payload)
            if payment.agent_id != policy.agent_id:
                return self._deny(db, 403, "AGENT_MISMATCH", "Agent identity does not match the delegation.", "payment", payload)
            if db.execute("SELECT 1 FROM receipts WHERE request_id=? OR challenge_id=?", (payment.request_id, payment.challenge_id)).fetchone():
                return self._deny(db, 409, "REPLAY", "This request or payment challenge was already settled.", "payment", payload)
            if row["revoked"]:
                return self._deny(db, 403, "REVOKED", "The principal has revoked this policy.", "payment", payload)
            now = self.now()
            if now < policy.valid_from:
                return self._deny(db, 403, "NOT_YET_VALID", "The authorization has not started yet.", "payment", payload)
            if now >= policy.expires_at:
                return self._deny(db, 403, "EXPIRED", "The authorization has expired.", "payment", payload)
            if abs(now - payment.issued_at) > 60:
                return self._deny(db, 403, "STALE_PAYMENT", "Payment proof is outside the 60-second clock window.", "payment", payload)
            if payment.recipient != policy.recipient or payment.resource != policy.resource:
                return self._deny(db, 403, "SCOPE_MISMATCH", "Recipient or resource is outside this policy.", "payment", payload)
            if payment.recipient != RECIPIENT or payment.resource != RESOURCE or payment.currency != CURRENCY:
                return self._deny(db, 403, "SCOPE_MISMATCH", "The payment does not address this paid API.", "payment", payload)
            if payment.amount != PRICE:
                return self._deny(db, 403, "PRICE_MISMATCH", "The signed amount must equal the server's 25 SIM price.", "payment", payload)
            challenge = db.execute("SELECT * FROM challenges WHERE challenge_id=?", (payment.challenge_id,)).fetchone()
            if not challenge:
                return self._deny(db, 403, "INVALID_CHALLENGE", "Unknown server-issued payment challenge.", "payment", payload)
            if challenge["consumed"]:
                return self._deny(db, 409, "REPLAY", "The payment challenge has already been consumed.", "payment", payload)
            if now >= challenge["expires_at"]:
                return self._deny(db, 403, "CHALLENGE_EXPIRED", "The payment challenge expired; request a new one.", "payment", payload)
            if payment.amount > policy.per_payment_cap:
                return self._deny(db, 403, "PER_PAYMENT_LIMIT", "The payment exceeds the policy's single-payment limit.", "payment", payload)
            if row["spent"] + payment.amount > policy.spending_cap:
                return self._deny(db, 403, "BUDGET_EXCEEDED", "This payment would exceed the total delegated budget.", "payment", payload)
            # All checks and ledger writes hold the same database write lock.
            db.execute("UPDATE policies SET spent=spent+? WHERE policy_id=?", (payment.amount, payment.policy_id))
            db.execute("UPDATE challenges SET consumed=1 WHERE challenge_id=?", (payment.challenge_id,))
            spent = row["spent"] + payment.amount
            response = {"ok": True, "receipt": {"request_id": payment.request_id,
                "policy_id": payment.policy_id, "amount": payment.amount, "currency": CURRENCY,
                "settled_at": now, "spent": spent, "remaining": policy.spending_cap - spent,
                "settlement": "local-simulation"}, "data": {
                "service": "Synthetic market insight API", "symbol": "DEMO",
                "signal": "HOLD", "summary": "Synthetic demonstration data; no external market feed.",
            }}
            db.execute("INSERT INTO receipts(request_id,challenge_id,policy_id,amount,settled_at,response_json) VALUES(?,?,?,?,?,?)",
                       (payment.request_id, payment.challenge_id, payment.policy_id, payment.amount, now,
                        json.dumps(response, separators=(",", ":"))))
            self._audit(db, "payment", "accepted", "PAID", payload)
            return 200, response

    def recover_receipt(self, envelope):
        """Recover an already settled delivery; this never authorizes new spend.

        A fresh agent signature is required, but revocation and policy expiry do
        not erase the agent's ability to retrieve an earlier settled result.
        The receipt and result are the values saved in the settlement transaction.
        """
        payload = self._claimed_payload(envelope)
        with self._transaction() as db:
            try:
                query = ReceiptQuery.model_validate(payload)
            except ValidationError:
                return self._deny(db, 422, "INVALID_RECEIPT_QUERY", "Receipt query fields are invalid.", "receipt_query", payload)
            row = db.execute("SELECT payload FROM policies WHERE policy_id=?", (query.policy_id,)).fetchone()
            if not row:
                return self._deny(db, 404, "UNKNOWN_POLICY", "No such delegation policy.", "receipt_query", payload)
            policy = Delegation.model_validate_json(row["payload"])
            if not verify_envelope(policy.agent_public_key, envelope, "receipt-query:v1"):
                return self._deny(db, 403, "INVALID_SIGNATURE", "Receipt queries require the delegated agent signature.", "receipt_query", payload)
            if query.agent_id != policy.agent_id:
                return self._deny(db, 403, "AGENT_MISMATCH", "Agent does not match the delegation.", "receipt_query", payload)
            if abs(self.now() - query.issued_at) > 60:
                return self._deny(db, 403, "STALE_RECEIPT_QUERY", "Receipt query is outside the 60-second clock window.", "receipt_query", payload)
            receipt = db.execute("SELECT response_json FROM receipts WHERE request_id=? AND policy_id=?",
                                 (query.request_id, query.policy_id)).fetchone()
            if not receipt:
                return self._deny(db, 404, "RECEIPT_NOT_FOUND", "No settled payment matches this policy and request.", "receipt_query", payload)
            if receipt["response_json"] is None:
                return self._deny(db, 409, "RECOVERY_UNAVAILABLE", "This legacy receipt has no persisted delivery result.", "receipt_query", payload)
            response = json.loads(receipt["response_json"])
            response.update(recovered=True, replayed=True, new_payment=False)
            self._audit(db, "receipt_query", "accepted", "RECEIPT_RECOVERED", payload)
            return 200, response

    def revoke(self, policy_id, envelope):
        payload = self._claimed_payload(envelope)
        with self._transaction() as db:
            if not verify_envelope(self.trusted_principal_public_key, envelope, "revoke:v1"):
                return self._deny(db, 403, "INVALID_SIGNATURE", "Revocation must be signed by the trusted principal.", "revocation", payload)
            try:
                command = Revocation.model_validate(payload)
            except ValidationError:
                return self._deny(db, 422, "INVALID_REVOCATION", "Revocation fields are invalid.", "revocation", payload)
            if command.principal_id != PRINCIPAL_ID or command.policy_id != policy_id:
                return self._deny(db, 403, "PRINCIPAL_MISMATCH", "Revocation identity or policy does not match.", "revocation", payload)
            if abs(self.now() - command.issued_at) > 60:
                return self._deny(db, 403, "STALE_REVOCATION", "Revocation is outside the 60-second clock window.", "revocation", payload)
            row = db.execute("SELECT * FROM policies WHERE policy_id=?", (policy_id,)).fetchone()
            if not row:
                return self._deny(db, 404, "UNKNOWN_POLICY", "No such delegation policy.", "revocation", payload)
            if db.execute("SELECT 1 FROM revocation_nonces WHERE request_id=?", (command.request_id,)).fetchone():
                return self._deny(db, 409, "REPLAY", "This revocation command was already processed.", "revocation", payload)
            db.execute("INSERT INTO revocation_nonces VALUES(?,?,?)", (command.request_id, policy_id, self.now()))
            db.execute("UPDATE policies SET revoked=1 WHERE policy_id=?", (policy_id,))
            self._audit(db, "revocation", "accepted", "REVOKED", payload)
            return 200, {"policy_id": policy_id, "revoked": True,
                         "newly_revoked": not bool(row["revoked"]), "effective_at": self.now()}

    def state(self):
        db = self._connect()
        try:
            db.execute("BEGIN")
            policies = []
            for row in db.execute("SELECT * FROM policies ORDER BY rowid DESC"):
                policy = json.loads(row["payload"])
                policy.update(spent=row["spent"], remaining=policy["spending_cap"] - row["spent"], revoked=bool(row["revoked"]))
                policies.append(policy)
            audit = [dict(row) for row in db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 100")]
            stats = db.execute("""SELECT
                COALESCE(SUM(CASE WHEN decision='accepted' THEN 1 ELSE 0 END),0) AS accepted,
                COALESCE(SUM(CASE WHEN decision='denied' THEN 1 ELSE 0 END),0) AS denied,
                COALESCE(SUM(CASE WHEN decision='accepted' THEN amount ELSE 0 END),0) AS spent
                FROM audit WHERE event='payment'"""
            ).fetchone()
            return {"mode": "local-simulation", "price": PRICE, "currency": CURRENCY,
                    "policies": policies, "audit": audit, "totals": dict(stats)}
        finally:
            db.close()

    def demo_authorize(self, spending_cap=60, per_payment_cap=30, valid_for_seconds=3600,
                       *, expired=False):
        now = self.now()
        payload = {"policy_id": str(uuid4()), "principal_id": PRINCIPAL_ID,
            "agent_id": AGENT_ID, "agent_public_key": public_key_b64(self.agent_key),
            "recipient": RECIPIENT, "resource": RESOURCE, "currency": CURRENCY,
            "spending_cap": spending_cap, "per_payment_cap": per_payment_cap,
            "valid_from": now - 120 if expired else now,
            "expires_at": now - 60 if expired else now + valid_for_seconds}
        return self.register(sign_payload(self.principal_key, payload, "delegation:v1"))

    def make_payment_envelope(self, policy_id, *, challenge=None, overrides=None):
        challenge = challenge or self.new_challenge()
        payload = {"policy_id": policy_id, "agent_id": AGENT_ID,
                   "request_id": str(uuid4()), "challenge_id": challenge["challenge_id"],
                   "recipient": challenge["recipient"], "resource": challenge["resource"],
                   "amount": challenge["amount"], "currency": challenge["currency"],
                   "issued_at": self.now()}
        if overrides:
            payload.update(overrides)
        return sign_payload(self.agent_key, payload, "payment:v1")

    def demo_pay(self, policy_id):
        return self.pay(self.make_payment_envelope(policy_id))

    def demo_revoke(self, policy_id):
        payload = {"policy_id": policy_id, "principal_id": PRINCIPAL_ID,
                   "request_id": str(uuid4()), "issued_at": self.now()}
        return self.revoke(policy_id, sign_payload(self.principal_key, payload, "revoke:v1"))

    def demo_scenario(self, name):
        status, created = self.demo_authorize(expired=(name == "expired"))
        if status != 201:
            return status, created
        policy_id = created["policy_id"]
        steps = []

        def step(label, result):
            status, body = result
            code = body.get("error", {}).get("code", "PAID" if "receipt" in body else "REVOKED")
            steps.append({"label": label, "status": status, "code": code, "response": body})
            return status, code

        if name == "happy":
            actual = step("Authorized API payment", self.demo_pay(policy_id))
            expected = {"status": 200, "code": "PAID"}
            expected_steps = [(200, "PAID")]
        elif name == "over_limit":
            step("First payment: spent 25 of 60 SIM", self.demo_pay(policy_id))
            step("Second payment: spent 50 of 60 SIM", self.demo_pay(policy_id))
            actual = step("Third payment would spend 75 of 60 SIM", self.demo_pay(policy_id))
            expected = {"status": 403, "code": "BUDGET_EXCEEDED"}
            expected_steps = [(200, "PAID"), (200, "PAID"), (403, "BUDGET_EXCEEDED")]
        elif name == "revoked":
            step("Principal revokes policy", self.demo_revoke(policy_id))
            actual = step("Fresh payment after revocation", self.demo_pay(policy_id))
            expected = {"status": 403, "code": "REVOKED"}
            expected_steps = [(200, "REVOKED"), (403, "REVOKED")]
        elif name == "expired":
            actual = step("Payment with expired policy", self.demo_pay(policy_id))
            expected = {"status": 403, "code": "EXPIRED"}
            expected_steps = [(403, "EXPIRED")]
        elif name == "replay":
            proof = self.make_payment_envelope(policy_id)
            step("First submission", self.pay(proof))
            actual = step("Submit the identical signed proof again", self.pay(proof))
            expected = {"status": 409, "code": "REPLAY"}
            expected_steps = [(200, "PAID"), (409, "REPLAY")]
        else:
            raise ValueError("Unknown scenario")
        return 200, {"name": name, "policy_id": policy_id, "expected": expected,
                     "passed": [(s["status"], s["code"]) for s in steps] == expected_steps,
                     "steps": steps}

