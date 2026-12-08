"""An agent with only an EVM Agent key and a fixed API. Author: MU JIAN.

A signed spend and its delivery proof are journaled before broadcast. Recovery
uses that exact transaction; it never replaces a failed request with new spend.
Raw transactions are private runtime state and are excluded from returned data.

Last modified by: MU JIAN.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import threading
import time

from eth_account import Account
from hexbytes import HexBytes
import httpx
from web3 import Web3, EthereumTesterProvider
from web3.exceptions import TransactionNotFound

from .chain_api import RESOURCE, RESOURCE_HASH, hex32, receipt_message
from .evm import contract_at
from .gas_fees import transaction_fee
from .fee_preview import FeeLimits, enforce_fee_limits, estimate_transaction_fee


def approved_chain_id(web3, allow_local_evm=False):
    chain_id = web3.eth.chain_id
    local = allow_local_evm and isinstance(web3.provider, EthereumTesterProvider)
    if type(chain_id) is not int or (chain_id != 84532 and not local):
        raise ValueError("Signing is restricted to Base Sepolia or the in-process test EVM")
    return chain_id


def prepare_transaction(web3, account, function, *, value=0, allow_local_evm=False,
                        expected_chain_id=None, quote_expires_at=None, fee_limits=None):
    chain_id = approved_chain_id(web3, allow_local_evm)
    if expected_chain_id is not None and chain_id != expected_chain_id:
        raise ValueError("RPC chain changed before transaction preparation")
    transaction = function.build_transaction({"from": account.address,
        "nonce": web3.eth.get_transaction_count(account.address, "pending"),
        "chainId": chain_id, "gasPrice": web3.eth.gas_price, "value": value})
    if fee_limits is not None:
        # Recompute from this exact unsigned transaction. Displayed previews are
        # advisory; this guard runs again before producing any spend signature.
        enforce_fee_limits(web3, transaction, fee_limits)
    # Pin the approved value in the transaction, then check again immediately
    # before signing. A changing RPC must never cause a mainnet signature.
    if approved_chain_id(web3, allow_local_evm) != chain_id:
        raise ValueError("RPC chain changed before signing; nothing was signed")
    # Transaction building can wait on RPC. Recheck the quote immediately before
    # signing; already journaled purchases still recover their exact transaction.
    if quote_expires_at is not None:
        if type(quote_expires_at) is not int:
            raise ValueError("Quote expiry must be an integer chain timestamp")
        if int(web3.eth.get_block("latest")["timestamp"]) >= quote_expires_at:
            raise ValueError("Quote already expired; nothing was signed")
    signed = account.sign_transaction(transaction)
    raw = bytes(signed.raw_transaction)
    return raw, Web3.to_hex(Web3.keccak(raw))


def send_transaction(web3, account, function, *, value=0, allow_local_evm=False):
    """Compatibility helper for explicit Principal grant/revoke transactions."""
    raw, expected_hash = prepare_transaction(web3, account, function, value=value,
                                             allow_local_evm=allow_local_evm)
    tx_hash = web3.eth.send_raw_transaction(raw)
    if Web3.to_hex(tx_hash).lower() != expected_hash.lower():
        raise ValueError("RPC returned a different transaction hash")
    receipt = web3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
    if receipt["status"] != 1:
        raise RuntimeError("EVM transaction reverted; no successful payment was recorded")
    return receipt


class ChainPaymentAgent:
    def __init__(self, web3, config, private_key, *, base_url="http://127.0.0.1:8018",
                 client=None, allow_local_evm=False, journal_path=None):
        self.web3 = web3
        self.config = dict(config)
        self.account = Account.from_key(private_key)
        self.allow_local = allow_local_evm
        self.chain_id = approved_chain_id(web3, allow_local_evm)
        if config.get("chain_id", self.chain_id) != self.chain_id:
            raise ValueError("Configured chain ID does not match the approved RPC chain")
        if self.account.address.lower() != config["agent"].lower():
            raise ValueError("Agent key does not match the configured delegated agent")
        self.contract = contract_at(web3, config["contract"])
        self.client = client or httpx.Client(base_url=base_url, timeout=15, trust_env=False)
        self.journal_path = Path(journal_path).resolve() if journal_path is not None else None
        self._lock = threading.RLock()
        self._memory_journal = self._new_journal()

    def _new_journal(self):
        return {"version": 1, "chain_id": self.chain_id, "contract": self.contract.address.lower(),
                "agent": self.account.address.lower(), "entries": []}

    @contextmanager
    def _journal_lock(self):
        with self._lock:
            if self.journal_path is None:
                yield
                return
            self.journal_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.journal_path.with_suffix(self.journal_path.suffix + ".lock")
            descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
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

    def _load_journal(self):
        if self.journal_path is None:
            return self._memory_journal
        if not self.journal_path.exists():
            return self._new_journal()
        journal = json.loads(self.journal_path.read_text(encoding="utf-8"))
        expected = self._new_journal()
        if (not isinstance(journal, dict) or not isinstance(journal.get("entries"), list)
                or any(journal.get(field) != expected[field]
                       for field in ("version", "chain_id", "contract", "agent"))):
            raise ValueError("Journal identity/network does not match the configured Agent")
        return journal

    def _save_journal(self, journal):
        if self.journal_path is None:
            self._memory_journal = journal
            return
        descriptor, temporary = tempfile.mkstemp(prefix=".payment-", suffix=".tmp", dir=self.journal_path.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(journal, stream, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.journal_path)
            if os.name != "nt":
                directory_fd = os.open(self.journal_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def close(self):
        self.client.close()

    def submit(self, proof):
        value = base64.b64encode(json.dumps(proof, sort_keys=True, separators=(",", ":")).encode()).decode()
        return self.client.get(RESOURCE, params={"policy_id": proof["policy_id"]}, headers={"X-Agent-Payment": value})

    def _check_chain(self):
        if approved_chain_id(self.web3, self.allow_local) != self.chain_id:
            raise ValueError("RPC chain changed; no transaction was signed or broadcast")

    @staticmethod
    def _result(entry, status, body):
        # Deliberately enumerate public fields; raw_transaction stays in runtime.
        return {"challenge_status": 402, "status": status, "body": body,
                "transaction_hash": entry["transaction_hash"], "proof": entry["proof"],
                "recoverable": entry["state"] != "delivered", "gas_fee": entry.get("gas_fee")}

    def _unavailable(self, entry, code, message):
        return self._result(entry, 503, {"error": {"code": code, "message": message}})

    def _resume_entry(self, journal, entry):
        self._check_chain()
        raw = HexBytes(entry["raw_transaction"])
        tx_hash = hex32(entry["transaction_hash"])
        if Web3.to_hex(Web3.keccak(raw)).lower() != tx_hash or Account.recover_transaction(raw).lower() != self.account.address.lower():
            raise ValueError("Journal transaction hash/signer is invalid; nothing was broadcast")
        proof = entry["proof"]
        if hex32(proof["transaction_hash"]) != tx_hash or hex32(proof["policy_id"]) != entry["policy_id"]:
            raise ValueError("Journal proof does not match its transaction/policy")
        if entry["state"] == "reverted":
            # Old journals may predate fee reporting. Inspect the original receipt
            # only; fee enrichment must never broadcast or replace failed spend.
            if not (entry.get("gas_fee") or {}).get("complete"):
                try:
                    old_receipt = self.web3.eth.get_transaction_receipt(tx_hash)
                    entry["gas_fee"] = transaction_fee(self.web3, old_receipt)
                    self._save_journal(journal)
                except Exception:
                    pass
            return self._result(entry, 409, {"error": {"code": "PAYMENT_REVERTED", "message": "The recorded transaction reverted; recovery will not create replacement spend"}})
        try:
            receipt = self.web3.eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            receipt = None
        except Exception:
            return self._unavailable(entry, "CHAIN_UNAVAILABLE", "Could not determine recorded transaction status; retry recovery")
        if receipt is None:
            try:
                transaction = self.web3.eth.get_transaction(tx_hash)
            except TransactionNotFound:
                transaction = None
            except Exception:
                return self._unavailable(entry, "CHAIN_UNAVAILABLE", "Could not determine whether the recorded transaction is pending")
            if transaction is None:
                try:
                    self._check_chain()
                    broadcast_hash = self.web3.eth.send_raw_transaction(raw)
                    if Web3.to_hex(broadcast_hash).lower() != tx_hash:
                        raise ValueError("Unexpected transaction hash")
                except Exception:
                    # A timeout can occur after the sequencer accepted the tx.
                    # Keep the exact raw transaction for a later status check.
                    return self._unavailable(entry, "BROADCAST_UNCERTAIN", "Broadcast was not confirmed; recover this same recorded transaction")
            entry["state"] = "broadcast"
            self._save_journal(journal)
            try:
                receipt = self.web3.eth.wait_for_transaction_receipt(tx_hash, timeout=120)
            except Exception:
                return self._unavailable(entry, "PAYMENT_PENDING", "Receipt is unavailable; recover this same transaction without a new payment")
        entry["gas_fee"] = transaction_fee(self.web3, receipt)
        entry["receipt_status"] = int(receipt["status"])
        entry["block_number"] = int(receipt["blockNumber"])
        if receipt["status"] != 1:
            entry["state"] = "reverted"
            self._save_journal(journal)
            return self._result(entry, 409, {"error": {"code": "PAYMENT_REVERTED", "message": "The recorded transaction reverted; it will not be replaced automatically"}})
        if entry["state"] != "delivered":
            entry["state"] = "settled"
            entry.setdefault("settled_at", int(time.time()))
            self._save_journal(journal)
        deadline = time.monotonic() + 30
        while True:
            try:
                delivery = self.submit(proof)
            except httpx.TransportError:
                return self._unavailable(entry, "DELIVERY_UNAVAILABLE", "HTTP response was lost or unavailable; recover the recorded purchase")
            if delivery.status_code not in {425, 503} or time.monotonic() >= deadline:
                break
            time.sleep(1)
        body = delivery.json()
        entry["last_status"] = delivery.status_code
        if delivery.status_code == 200:
            entry["state"] = "delivered"
            entry.setdefault("delivered_at", int(time.time()))
        self._save_journal(journal)
        return self._result(entry, delivery.status_code, body)

    def resume(self, policy_id):
        policy_id = hex32(policy_id)
        with self._journal_lock():
            journal = self._load_journal()
            entry = next((item for item in reversed(journal["entries"]) if item["policy_id"] == policy_id), None)
            if entry is None:
                raise ValueError("No recorded purchase for this policy; recovery did not create a payment")
            return self._resume_entry(journal, entry)

    def resume_transaction(self, transaction_hash):
        """Explicit recovery selects one recorded purchase, never a new quote."""
        transaction_hash = hex32(transaction_hash)
        with self._journal_lock():
            journal = self._load_journal()
            entry = next((item for item in journal["entries"]
                          if item["transaction_hash"].lower() == transaction_hash), None)
            if entry is None:
                raise ValueError("No recorded purchase has this transaction hash")
            return self._resume_entry(journal, entry)

    @staticmethod
    def _revision(journal):
        return Web3.to_hex(Web3.keccak(text=json.dumps(journal, sort_keys=True, separators=(",", ":"))))

    def _validated_quote(self, policy_id, quote):
        valid = (quote["protocol"] == "agentpay-evm-v1" and quote["chain_id"] == self.chain_id
                 and quote["contract"].lower() == self.contract.address.lower()
                 and quote["principal"].lower() == self.config["principal"].lower()
                 and quote["recipient"].lower() == self.config["recipient"].lower()
                 and quote["agent"].lower() == self.account.address.lower()
                 and quote["resource"] == RESOURCE and quote["resource_hash"].lower() == RESOURCE_HASH.lower()
                 and quote["currency"] == "test-ETH-wei" and quote["amount"] == str(self.config["price_wei"])
                 and hex32(quote["policy_id"]) == policy_id)
        if not valid:
            raise ValueError("Untrusted quote: network, contract, agent, scope or fixed price changed")
        if int(self.web3.eth.get_block("latest")["timestamp"]) >= quote["expires_at"]:
            raise ValueError("Quote already expired")
        return quote

    def preview(self, policy_id, *, fee_limits=None):
        """Read a fixed-service quote and estimate costs without signing/sending."""
        policy_id = hex32(policy_id)
        with self._journal_lock():
            journal = self._load_journal()
            if any(item["policy_id"] == policy_id and item["state"] != "delivered"
                   for item in journal["entries"]):
                return {"status": 409, "allowed": False, "reasons": [{"code": "RECOVERY_REQUIRED",
                    "message": "Inspect the recorded purchase before creating new spend"}]}
            self._check_chain()
            response = self.client.get(RESOURCE, params={"policy_id": policy_id})
            if response.status_code != 402:
                error = response.json().get("error", {})
                return {"status": response.status_code, "allowed": False,
                        "reasons": [{"code": error.get("code", "QUOTE_UNAVAILABLE"),
                                     "message": error.get("message", "The API did not offer a payment quote")}]}
            quote = self._validated_quote(policy_id, response.json()["payment_required"])
            transaction = self.contract.functions.spend(policy_id, int(quote["amount"]),
                hex32(quote["challenge_id"])).build_transaction({"from": self.account.address,
                "nonce": self.web3.eth.get_transaction_count(self.account.address, "pending"),
                "chainId": self.chain_id, "gasPrice": self.web3.eth.gas_price, "value": 0})
            fee = estimate_transaction_fee(self.web3, transaction)
            self._check_chain()
            self._validated_quote(policy_id, quote)
            reasons = (fee_limits or FeeLimits()).evaluate(fee, transaction_value=0)
            return {"status": 402, "allowed": not reasons, "reasons": reasons, "fee": fee,
                    "quote": quote, "journal_revision": self._revision(journal)}

    def pay(self, policy_id, *, quote=None, fee_limits=None, expected_revision=None):
        policy_id = hex32(policy_id)
        with self._journal_lock():
            journal = self._load_journal()
            if expected_revision is not None and self._revision(journal) != expected_revision:
                raise ValueError("Purchase history changed; request a new fee preview")
            pending = next((item for item in reversed(journal["entries"])
                            if item["policy_id"] == policy_id and item["state"] != "delivered"), None)
            if pending is not None:
                return self._resume_entry(journal, pending)
            self._check_chain()
            if quote is None:
                response = self.client.get(RESOURCE, params={"policy_id": policy_id})
                if response.status_code != 402:
                    return {"challenge_status": response.status_code, "status": response.status_code,
                            "body": response.json(), "transaction_hash": None, "proof": None,
                            "recoverable": False, "gas_fee": None}
                quote = response.json()["payment_required"]
            quote = self._validated_quote(policy_id, quote)
            challenge_id = hex32(quote["challenge_id"])
            raw, tx_hash = prepare_transaction(self.web3, self.account,
                self.contract.functions.spend(policy_id, int(quote["amount"]), challenge_id),
                allow_local_evm=self.allow_local, expected_chain_id=self.chain_id,
                quote_expires_at=quote["expires_at"], fee_limits=fee_limits)
            message = receipt_message(chain_id=self.chain_id, contract=self.contract.address,
                policy_id=policy_id, challenge_id=challenge_id, transaction_hash=tx_hash,
                principal=quote["principal"], agent=quote["agent"], recipient=quote["recipient"],
                amount=quote["amount"], resource_hash=quote["resource_hash"])
            proof = {"policy_id": policy_id, "challenge_id": challenge_id, "transaction_hash": tx_hash,
                     "signature": Web3.to_hex(self.account.sign_message(message).signature)}
            entry = {"policy_id": policy_id, "transaction_hash": tx_hash, "proof": proof,
                     "raw_transaction": Web3.to_hex(raw), "state": "prepared", "created_at": int(time.time()),
                     "amount_wei": str(quote["amount"])}
            journal["entries"].append(entry)
            self._save_journal(journal)
            return self._resume_entry(journal, entry)
