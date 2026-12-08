"""Private checkpoints for restartable testnet demonstration steps. Author: MU JIAN.
Last modified by: MU JIAN.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile

from eth_account import Account
from hexbytes import HexBytes
from web3 import Web3
from web3.exceptions import TransactionNotFound

from .chain_client import approved_chain_id
from .evm import _signed_transaction_chain_id
from .gas_fees import transaction_fee


class FlowPending(RuntimeError):
    """An uncertain step must be recovered, not replaced with a new purchase."""


class FlowJournal:
    def __init__(self, directory, web3, contract, principal, agent, config, *, local=False):
        self.directory = Path(directory).resolve()
        self.path = self.directory / "run-state.json"
        self.web3, self.contract = web3, contract
        self.principal, self.agent = principal, agent
        self.local = local
        if not local and ".runtime" not in self.directory.parts:
            raise ValueError("Public testnet run state must remain inside .runtime")
        self.chain_id = approved_chain_id(web3, local)
        identity = {"chain_id": self.chain_id, "contract": contract.address.lower(),
                    "principal": principal.address.lower(), "agent": agent.address.lower(),
                    "recipient": config["recipient"].lower(), "price_wei": str(config["price_wei"]),
                    "confirmations": config["confirmations"]}
        self.identity = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        self.config = config

    @contextmanager
    def locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            self.directory.chmod(0o700)
        fd = os.open(self.directory / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "r+b") as stream:
            if os.name == "nt":
                import msvcrt
                if stream.seek(0, 2) == 0:
                    stream.write(b"0"); stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                if self.path.exists():
                    self.state = json.loads(self.path.read_text())
                    if self.state.get("version") != 1 or self.state.get("identity") != self.identity:
                        raise ValueError("Run checkpoint belongs to another network, contract or role configuration")
                else:
                    now = int(self.web3.eth.get_block("latest")["timestamp"])
                    self.state = {"version": 1, "author": "MU JIAN", "identity": self.identity,
                        "valid_from": now - 1, "expires_at": now + 3600,
                        "policies": {"budget": "0x" + secrets.token_hex(32), "revocation": "0x" + secrets.token_hex(32)},
                        "merchant_balance_before": str(self.web3.eth.get_balance(self.config["recipient"])),
                        "actions": {}, "purchases": {}, "events": [], "values": {}}
                    self.save()
                yield self
            finally:
                if os.name == "nt":
                    stream.seek(0); msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    def save(self):
        fd, temporary = tempfile.mkstemp(prefix=".checkpoint-", dir=self.directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.state, stream, separators=(",", ":"))
                stream.flush(); os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            if os.name != "nt":
                fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def execute(self, name, account, function, *, value=0, expected_status=1, collect_fees=True):
        data = function._encode_transaction_data()
        intent = {"signer": account.address.lower(), "data": data, "value": str(value), "expected_status": expected_status}
        actions = self.state["actions"]
        if name not in actions:
            if approved_chain_id(self.web3, self.local) != self.chain_id:
                raise ValueError("Network changed before preparing a demonstration transaction")
            transaction = {"from": account.address, "chainId": self.chain_id,
                "nonce": self.web3.eth.get_transaction_count(account.address, "pending"),
                "gasPrice": self.web3.eth.gas_price, "value": value}
            if expected_status == 0:
                transaction["gas"] = 250000
            transaction = function.build_transaction(transaction)
            if approved_chain_id(self.web3, self.local) != self.chain_id:
                raise ValueError("Network changed before signing")
            signed = account.sign_transaction(transaction)
            actions[name] = {"intent": intent, "nonce": transaction["nonce"], "status": "signed",
                "raw_transaction": Web3.to_hex(signed.raw_transaction),
                "transaction_hash": Web3.to_hex(Web3.keccak(signed.raw_transaction))}
            self.state["events"].append(["action", name])
            self.save()  # Must finish before the first network send.
        entry = actions[name]
        if entry["intent"] != intent:
            raise ValueError("A saved transaction does not match the requested demo step")
        raw = HexBytes(entry["raw_transaction"])
        if (Web3.to_hex(Web3.keccak(raw)) != entry["transaction_hash"]
                or Account.recover_transaction(raw).lower() != account.address.lower()
                or _signed_transaction_chain_id(raw) != self.chain_id):
            raise ValueError("Invalid saved transaction; no replacement was created")
        if approved_chain_id(self.web3, self.local) != self.chain_id:
            raise ValueError("Network changed before transaction recovery")
        try:
            receipt = self.web3.eth.get_transaction_receipt(entry["transaction_hash"])
        except TransactionNotFound:
            receipt = None
        if receipt is None:
            try:
                pending = self.web3.eth.get_transaction(entry["transaction_hash"])
            except TransactionNotFound:
                pending = None
            if pending is None:
                if self.web3.eth.get_transaction_count(account.address, "latest") > entry["nonce"]:
                    raise FlowPending("Recorded nonce was consumed but the receipt is unavailable; no replacement was signed")
                try:
                    returned = self.web3.eth.send_raw_transaction(raw)
                    if Web3.to_hex(returned) != entry["transaction_hash"]:
                        raise ValueError("Unexpected broadcast hash")
                except Exception:
                    raise FlowPending("Broadcast result is uncertain; rerun to recover the exact saved transaction") from None
            entry["status"] = "pending"; self.save()
            try:
                receipt = self.web3.eth.wait_for_transaction_receipt(entry["transaction_hash"], timeout=120)
            except Exception:
                raise FlowPending("Receipt is not available; rerun the same demonstration checkpoint") from None
        if bytes(self.web3.eth.get_block(receipt["blockNumber"])["hash"]) != bytes(receipt["blockHash"]):
            raise FlowPending("Receipt is not in the current canonical block")
        public_receipt = {"transaction_hash": Web3.to_hex(receipt["transactionHash"]),
            "block_number": int(receipt["blockNumber"]), "block_hash": Web3.to_hex(receipt["blockHash"]),
            "status": int(receipt["status"]), "gas_used": int(receipt["gasUsed"])}
        if collect_fees:
            public_receipt["gas_fee"] = transaction_fee(self.web3, receipt)
        elif entry.get("receipt", {}).get("gas_fee"):
            public_receipt["gas_fee"] = entry["receipt"]["gas_fee"]
        entry.update(status="included", receipt=public_receipt)
        self.save()
        if receipt["status"] != expected_status:
            raise RuntimeError("The recorded transaction has an unexpected execution status; it was not replaced")
        return receipt

    def purchase(self, name, client, policy_id):
        purchases = self.state["purchases"]
        if name not in purchases:
            journal = client._load_journal()
            purchases[name] = {"policy_id": policy_id, "before_entries": len(journal["entries"]), "status": "started"}
            self.state["events"].append(["purchase", name]); self.save()
        entry = purchases[name]
        if entry["policy_id"] != policy_id:
            raise ValueError("Purchase checkpoint does not match this policy")
        if entry["status"] == "done":
            result = entry["result"]
            if not (result.get("gas_fee") or {}).get("complete"):
                try:
                    receipt = self.web3.eth.get_transaction_receipt(result["transaction_hash"])
                    result["gas_fee"] = transaction_fee(self.web3, receipt)
                    self.save()
                except Exception:
                    pass
            return entry["result"]
        records = client._load_journal()["entries"]
        if len(records) > entry["before_entries"]:
            if records[-1]["policy_id"] != policy_id:
                raise ValueError("Unexpected purchase journal activity")
            result = client.resume(policy_id)  # Also handles delivery completed just before a crash.
        else:
            result = client.pay(policy_id)
        entry["result"] = result
        self.save()
        if result["status"] != 200:
            raise FlowPending("A purchase is incomplete; recover the existing run instead of buying again")
        entry["status"] = "done"; self.save()
        return result

    def public_transactions(self):
        public = []
        for kind, name in self.state["events"]:
            if kind == "action":
                entry = self.state["actions"][name]
                item = {"name": name, "transaction_hash": entry["transaction_hash"], "checkpoint_status": entry["status"]}
                item.update(entry.get("receipt", {}))
                public.append(item)
            else:
                entry = self.state["purchases"][name]
                tx_hash = entry.get("result", {}).get("transaction_hash")
                result = entry.get("result", {})
                if not tx_hash:
                    path = self.directory / "agent" / "payments.json"
                    if path.exists():
                        records = json.loads(path.read_text()).get("entries", [])
                        if len(records) > entry["before_entries"]:
                            tx_hash = records[entry["before_entries"]].get("transaction_hash")
                if tx_hash:
                    # Settlement can succeed even while HTTP delivery returns
                    # 425/503. Keep its known fee in an incomplete-run export.
                    item = {"name": name, "transaction_hash": tx_hash,
                            "checkpoint_status": entry["status"], "gas_fee": result.get("gas_fee")}
                    receipt = result.get("body", {}).get("receipt", {})
                    if receipt:
                        item.update(status=1, block_number=receipt["block_number"], block_hash=receipt["block_hash"],
                                    gas_fee=result.get("gas_fee") or receipt.get("gas_fee"))
                    public.append(item)
        # Supplement saved historical runs with read-only observations. Keep
        # these lookups outside measured execute() calls in the benchmark.
        for item in public:
            if item.get("status") is not None and not item.get("gas_fee"):
                try:
                    observed = self.web3.eth.get_transaction_receipt(item["transaction_hash"])
                    if (int(observed["blockNumber"]) == item.get("block_number")
                            and Web3.to_hex(observed["blockHash"]).lower() == item.get("block_hash", "").lower()):
                        item["gas_fee"] = transaction_fee(self.web3, observed)
                except Exception:
                    pass
        return public
