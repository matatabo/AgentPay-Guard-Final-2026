"""Fixed-price call packs and durable, idempotent off-chain usage.

Purchases use the existing capped spend transaction. Consuming a paid right
signs only a domain-bound authentication message and never sends a transaction.
Author: MU JIAN. Last modified by: MU JIAN.
"""
from __future__ import annotations

from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

import httpx
from web3 import Web3

from .chain_api import hex32
from .chain_client import ChainPaymentAgent
from .prepaid_api import pack_challenge, usage_message


class PrepaidPaymentAgent(ChainPaymentAgent):
    def __init__(self, web3, config, private_key, *, unit_price_wei,
                 pack_units=10, usage_journal_path=None, **kwargs):
        if type(unit_price_wei) is not int or unit_price_wei <= 0:
            raise ValueError("Unit price must be a positive integer in wei")
        if type(pack_units) is not int or not 1 <= pack_units <= 1000:
            raise ValueError("Pack units must be an integer between 1 and 1000")
        if str(config.get("price_wei")) != str(unit_price_wei * pack_units):
            raise ValueError("Configured payment price must equal the fixed pack price")
        self.unit_price_wei = unit_price_wei
        self.pack_units = pack_units
        self.pack_price_wei = unit_price_wei * pack_units
        super().__init__(web3, config, private_key, **kwargs)
        self.usage_journal_path = Path(usage_journal_path).resolve() if usage_journal_path is not None else None
        if self.usage_journal_path is not None and self.usage_journal_path == self.journal_path:
            raise ValueError("Usage and payment journals must use separate files")
        self._memory_usage = self._new_usage()

    def _validated_quote(self, policy_id, quote):
        quote = super()._validated_quote(policy_id, quote)
        terms = quote.get("prepaid_terms")
        if (not isinstance(terms, dict)
                or set(terms) != {"version", "units", "unit_price_wei", "total_price_wei", "salt"}
                or terms["version"] != "agentpay-call-pack-v1"
                or type(terms["units"]) is not int or terms["units"] != self.pack_units
                or terms["unit_price_wei"] != str(self.unit_price_wei)
                or terms["total_price_wei"] != str(self.pack_price_wei)):
            raise ValueError("Untrusted call-pack terms or price")
        hex32(terms["salt"])
        if hex32(pack_challenge(quote)) != hex32(quote["challenge_id"]):
            raise ValueError("Call-pack challenge does not bind the quoted terms")
        return quote

    def preview(self, policy_id, *, fee_limits=None):
        result = super().preview(policy_id, fee_limits=fee_limits)
        result.update(purchase_kind="call-pack", pack_units=self.pack_units,
                      unit_price_wei=str(self.unit_price_wei))
        return result

    def _safe_pack(self, value, transaction_hash, policy_id):
        if (not isinstance(value, dict)
                or hex32(value.get("purchase_transaction_hash")) != transaction_hash
                or hex32(value.get("policy_id")) != policy_id
                or str(value.get("agent", "")).lower() != self.account.address.lower()
                or type(value.get("units")) is not int or value["units"] != self.pack_units
                or value.get("unit_price_wei") != str(self.unit_price_wei)
                or value.get("total_price_wei") != str(self.pack_price_wei)
                or type(value.get("used")) is not int or type(value.get("remaining")) is not int
                or value["used"] < 0 or value["remaining"] < 0
                or value["used"] + value["remaining"] != self.pack_units):
            raise ValueError("Untrusted call-pack response")
        return {"purchase_transaction_hash": transaction_hash, "policy_id": policy_id,
                "agent": self.account.address, "units": self.pack_units,
                "used": value["used"], "remaining": value["remaining"],
                "unit_price_wei": str(self.unit_price_wei), "total_price_wei": str(self.pack_price_wei)}

    def submit(self, proof):
        response = super().submit(proof)
        if response.status_code == 200:
            body = response.json()
            self._safe_pack(body.get("pack"), hex32(proof["transaction_hash"]), hex32(proof["policy_id"]))
            if "data" in body:
                raise ValueError("A pack purchase must grant rights, not consume an extra call")
        return response

    def _known_purchase(self, transaction_hash):
        transaction_hash = hex32(transaction_hash)
        with self._journal_lock():
            journal = self._load_journal()
            entry = next((row for row in journal["entries"]
                          if hex32(row["transaction_hash"]) == transaction_hash), None)
            if (entry is None or entry.get("state") not in {"settled", "delivered"}
                    or entry.get("receipt_status") == 0
                    or entry.get("amount_wei") != str(self.pack_price_wei)):
                raise ValueError("Only a recorded successful call-pack purchase may be used")
            return hex32(entry["policy_id"])

    def _authenticate(self, transaction_hash, policy_id, request_id, operation):
        self._check_chain()
        message = usage_message(chain_id=self.chain_id, contract=self.contract.address,
            policy_id=policy_id, transaction_hash=transaction_hash, agent=self.account.address,
            request_id=request_id, operation=operation)
        return {"transaction_hash": transaction_hash, "request_id": request_id,
                "signature": Web3.to_hex(self.account.sign_message(message).signature)}

    def _safe_response(self, status, body, transaction_hash, policy_id, request_id=None):
        if not isinstance(body, dict):
            raise ValueError("Invalid usage response")
        if status == 200:
            safe = {"ok": True, "pack": self._safe_pack(body.get("pack"), transaction_hash, policy_id)}
            if request_id is not None:
                if hex32(body.get("request_id")) != request_id:
                    raise ValueError("Usage response belongs to another request")
                data = body.get("data")
                fields = ("service", "symbol", "signal", "summary")
                if not isinstance(data, dict) or any(type(data.get(key)) is not str for key in fields):
                    raise ValueError("Invalid paid API data")
                safe["request_id"] = request_id
                safe["data"] = {key: data[key][:20000] for key in fields}
            return safe
        error = body.get("error")
        return {"error": {"code": str(error.get("code", "USAGE_FAILED"))[:100]
                          if isinstance(error, dict) else "USAGE_FAILED",
                          "message": str(error.get("message", "Call-pack request did not complete"))[:1000]
                          if isinstance(error, dict) else "Call-pack request did not complete"}}

    def pack_status(self, transaction_hash):
        transaction_hash = hex32(transaction_hash)
        policy_id = self._known_purchase(transaction_hash)
        command = self._authenticate(transaction_hash, policy_id, "0x" + secrets.token_hex(32), "status")
        try:
            response = self.client.post("/api/packs/status", json=command)
            body = self._safe_response(response.status_code, response.json(), transaction_hash, policy_id)
            return {"status": response.status_code, "body": body}
        except (httpx.TransportError, ValueError):
            return {"status": 503, "body": {"error": {"code": "PACK_STATUS_UNAVAILABLE",
                "message": "Could not read the recorded call pack; no usage was consumed"}}}

    def _new_usage(self):
        return {"version": 1, "chain_id": self.chain_id, "contract": self.contract.address.lower(),
                "agent": self.account.address.lower(), "units": self.pack_units,
                "unit_price_wei": str(self.unit_price_wei), "entries": []}

    @contextmanager
    def _usage_lock(self):
        with self._lock:
            if self.usage_journal_path is None:
                yield
                return
            self.usage_journal_path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(self.usage_journal_path.with_suffix(self.usage_journal_path.suffix + ".lock"),
                                 os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "r+b") as stream:
                if os.name == "nt":
                    import msvcrt
                    if stream.seek(0, 2) == 0:
                        stream.write(b"0")
                        stream.flush()
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if os.name == "nt":
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def _load_usage(self):
        if self.usage_journal_path is None:
            return self._memory_usage
        if not self.usage_journal_path.exists():
            return self._new_usage()
        journal = json.loads(self.usage_journal_path.read_text(encoding="utf-8"))
        expected = self._new_usage()
        if (not isinstance(journal, dict) or not isinstance(journal.get("entries"), list)
                or any(journal.get(key) != expected[key] for key in expected if key != "entries")):
            raise ValueError("Usage journal identity, network or pack terms changed")
        for row in journal["entries"]:
            if (not isinstance(row, dict) or row.get("state") not in {"pending", "completed"}
                    or type(row.get("created_at")) is not int):
                raise ValueError("Invalid recorded usage entry")
            for field in ("transaction_hash", "policy_id", "request_id"):
                hex32(row.get(field))
        return journal

    def _save_usage(self, journal):
        if self.usage_journal_path is None:
            self._memory_usage = journal
            return
        descriptor, temporary = tempfile.mkstemp(prefix=".pack-use-", suffix=".tmp",
                                                  dir=self.usage_journal_path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(journal, stream, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.usage_journal_path)
            if os.name != "nt":
                descriptor = os.open(self.usage_journal_path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @staticmethod
    def _usage_result(entry):
        result = entry.get("last_result") or {"status": 503, "body": {"error": {
            "code": "USAGE_UNCERTAIN", "message": "Recover the original request before consuming again"}}}
        return {"status": result["status"], "body": copy.deepcopy(result["body"]),
                "request_id": entry["request_id"], "recoverable": entry["state"] == "pending"}

    def consume(self, transaction_hash, request_id=None):
        """Resume unresolved usage first; a lost response must not lose a unit."""
        transaction_hash = hex32(transaction_hash)
        supplied_id = hex32(request_id) if request_id is not None else None
        with self._usage_lock():
            policy_id = self._known_purchase(transaction_hash)
            journal = self._load_usage()
            entry = next((row for row in journal["entries"]
                          if row["transaction_hash"] == transaction_hash and row["state"] == "pending"), None)
            if entry is None and supplied_id is not None:
                entry = next((row for row in journal["entries"]
                              if row["transaction_hash"] == transaction_hash and row["request_id"] == supplied_id), None)
            if entry is not None and entry["state"] == "completed":
                # Revalidate the public projection of cached responses before
                # returning a private runtime entry, including after restart.
                saved = entry["last_result"]
                body = self._safe_response(saved["status"], saved["body"], transaction_hash,
                                            policy_id, entry["request_id"])
                return {"status": saved["status"], "body": body,
                        "request_id": entry["request_id"], "recoverable": False}
            if entry is None:
                entry = {"transaction_hash": transaction_hash, "policy_id": policy_id,
                         "request_id": supplied_id or "0x" + secrets.token_hex(32),
                         "created_at": int(time.time()), "state": "pending"}
                journal["entries"].append(entry)
                self._save_usage(journal)
            command = self._authenticate(transaction_hash, policy_id, entry["request_id"], "use")
            try:
                response = self.client.post("/api/packs/use", json=command)
                status = response.status_code
                body = self._safe_response(status, response.json(), transaction_hash, policy_id, entry["request_id"])
                entry["last_result"] = {"status": status, "body": body}
                if status == 200 or 400 <= status < 500:
                    entry["state"] = "completed"
                    entry["completed_at"] = int(time.time())
            except (httpx.TransportError, ValueError):
                entry["last_result"] = {"status": 503, "body": {"error": {
                    "code": "USAGE_UNCERTAIN", "message": "The response was unavailable; resume this same recorded request"}}}
            self._save_usage(journal)
            return self._usage_result(entry)

    def usage_history(self):
        """Public projections only; this operation never sends an HTTP request."""
        with self._usage_lock():
            journal = self._load_usage()
            rows = []
            for row in journal["entries"]:
                public = {key: row[key] for key in
                          ("transaction_hash", "policy_id", "request_id", "state", "created_at")}
                result = row.get("last_result")
                public["status"] = result.get("status") if isinstance(result, dict) else None
                if isinstance(result, dict):
                    try:
                        public["last_result"] = {"status": result["status"],
                            "body": self._safe_response(result["status"], result["body"], row["transaction_hash"],
                                                       row["policy_id"], row["request_id"])}
                    except (ValueError, KeyError, TypeError):
                        public["last_result"] = {"status": 503, "body": {"error": {
                            "code": "USAGE_UNCERTAIN", "message": "Recorded response could not be verified"}}}
                rows.append(public)
            return rows
