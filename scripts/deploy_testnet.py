"""Recoverable Base Sepolia deployment, with a private pre-broadcast journal.

Author: MU JIAN. Run scripts/init_chain_identities.py first. Public reports never
contain private keys or signed raw transactions. --broadcast may resume the same
signed deployment, but never chooses a new nonce while a journal exists.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eth_account import Account
from hexbytes import HexBytes
import rlp
from web3 import Web3
from web3.exceptions import TransactionNotFound

from agentpay.evm import (BASE_SEPOLIA_CHAIN_ID, BASE_SEPOLIA_RPC,
                          BASE_SEPOLIA_SUBMIT_RPC, _signed_transaction_chain_id,
                          base_sepolia_web3, contract_at, load_artifact)


class DeploymentProblem(Exception):
    def __init__(self, reason, message, *, status="blocked", code=2):
        self.reason, self.message, self.status, self.code = reason, message, status, code
        super().__init__(reason)


def now_utc():
    return datetime.now(timezone.utc).isoformat()


def atomic_json(path: Path, value: dict, *, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    if private and os.name != "nt":
        path.parent.chmod(0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".deployment-", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, 0o600 if private else 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name != "nt":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def private_journal_path(path: Path) -> Path:
    resolved = path.resolve()
    if ".runtime" not in resolved.parent.parts:
        raise DeploymentProblem("UNSAFE_JOURNAL_LOCATION",
            "The signed deployment journal must be inside an ignored .runtime directory.")
    return resolved


@contextmanager
def deployment_lock(journal_path: Path):
    """OS locks are released on process exit; stale lock files do not block recovery."""
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        journal_path.parent.chmod(0o700)
    lock_path = journal_path.with_suffix(journal_path.suffix + ".lock")
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    stream = os.fdopen(descriptor, "r+b")
    try:
        if os.name == "nt":
            import msvcrt
            if not stream.read(1):
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise DeploymentProblem("DEPLOYMENT_IN_PROGRESS",
                    "Another process holds this deployment journal; no transaction was signed.") from None
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DeploymentProblem("DEPLOYMENT_IN_PROGRESS",
                    "Another process holds this deployment journal; no transaction was signed.") from None
        yield
    finally:
        stream.close()


def config_identity(config: dict, config_path: Path, principal: str, artifact: dict) -> str:
    identity = {"config_path": str(config_path.resolve()), "chain_id": BASE_SEPOLIA_CHAIN_ID,
                "principal": principal.lower(), "agent": str(config.get("agent", "")).lower(),
                "recipient": str(config.get("recipient", "")).lower(),
                "creation_bytecode_sha256": hashlib.sha256(HexBytes(artifact["bytecode"])).hexdigest(),
                "source_sha256": artifact["sourceSha256"]}
    return hashlib.sha256(json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def predicted_contract(principal: str, nonce: int) -> str:
    encoded = rlp.encode([bytes(HexBytes(principal)), nonce])
    return Web3.to_checksum_address(Web3.keccak(encoded)[-20:])


def deployment_payload(raw: bytes):
    if raw[0] in (1, 2):
        fields = rlp.decode(raw[1:])
        if raw[0] == 1:
            nonce, target, value, data = fields[1], fields[4], fields[5], fields[6]
        else:
            nonce, target, value, data = fields[1], fields[5], fields[6], fields[7]
    else:
        fields = rlp.decode(raw)
        nonce, target, value, data = fields[0], fields[3], fields[4], fields[5]
    return int.from_bytes(nonce, "big"), target, int.from_bytes(value, "big"), data


def load_journal(path: Path, identity: str, principal: str, artifact: dict):
    if not path.exists():
        return None
    try:
        journal = json.loads(path.read_text())
        raw = bytes(HexBytes(journal["raw_transaction"]))
        nonce, target, value, data = deployment_payload(raw)
        if (journal.get("version") != 1 or journal.get("identity") != identity
                or journal.get("chain_id") != BASE_SEPOLIA_CHAIN_ID
                or journal.get("principal", "").lower() != principal.lower()
                or _signed_transaction_chain_id(raw) != BASE_SEPOLIA_CHAIN_ID
                or Account.recover_transaction(raw).lower() != principal.lower()
                or type(journal.get("nonce")) is not int or journal["nonce"] != nonce
                or target != b"" or value != 0 or data != bytes(HexBytes(artifact["bytecode"]))
                or journal["tx_hash"].lower() != Web3.keccak(raw).to_0x_hex().lower()
                or journal["expected_contract"].lower() != predicted_contract(principal, nonce).lower()):
            raise ValueError("Journal identity mismatch")
    except Exception:
        raise DeploymentProblem("JOURNAL_IDENTITY_MISMATCH",
            "The private journal is invalid or belongs to another signer/configuration/artifact. It was preserved; no new deployment was signed.") from None
    if os.name != "nt":
        path.chmod(0o600)
    return journal


def save_journal(path: Path, journal: dict, status: str):
    journal.update(status=status, updated_at_utc=now_utc())
    atomic_json(path, journal, private=True)


def find_receipt(w3, tx_hash):
    try:
        return w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound:
        return None


def known_transaction(w3, tx_hash):
    try:
        return w3.eth.get_transaction(tx_hash)
    except TransactionNotFound:
        return None


def await_receipt(w3, tx_hash, timeout):
    receipt = find_receipt(w3, tx_hash)
    if receipt is not None:
        return receipt
    if timeout <= 0:
        return None
    try:
        return w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout, poll_latency=0.5)
    except Exception:
        # A timeout/transport failure is not evidence of failure or absence.
        return find_receipt(w3, tx_hash)


def verify_deployment(w3, receipt, journal, principal, artifact, confirmations, timeout):
    if HexBytes(receipt["transactionHash"]).to_0x_hex().lower() != journal["tx_hash"].lower():
        raise DeploymentProblem("RECEIPT_HASH_MISMATCH", "Deployment receipt hash does not match the private journal.", status="failed", code=1)
    if int(receipt["status"]) != 1 or not receipt.get("contractAddress"):
        raise DeploymentProblem("DEPLOYMENT_REVERTED", "The journaled deployment was included but failed. The journal is retained; no replacement deployment was signed.", status="failed", code=1)
    if receipt["contractAddress"].lower() != journal["expected_contract"].lower():
        raise DeploymentProblem("CONTRACT_ADDRESS_MISMATCH", "The deployed address does not match the journaled signer and nonce.", status="failed", code=1)
    transaction = w3.eth.get_transaction(journal["tx_hash"])
    if (transaction["from"].lower() != principal.lower() or transaction.get("to") not in {None, ""}
            or int(transaction["nonce"]) != journal["nonce"]
            or int(transaction["value"]) != 0
            or bytes(HexBytes(transaction["input"])) != bytes(HexBytes(artifact["bytecode"]))):
        raise DeploymentProblem("DEPLOYMENT_TRANSACTION_MISMATCH", "The included transaction does not match this deployment.", status="failed", code=1)
    deadline = time.monotonic() + timeout
    while int(w3.eth.block_number) - int(receipt["blockNumber"]) + 1 < confirmations:
        if time.monotonic() >= deadline:
            raise DeploymentProblem("DEPLOYMENT_CONFIRMATIONS_PENDING",
                "The deployment is included but has not reached the configured confirmation count.", status="pending")
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))
    block = w3.eth.get_block(receipt["blockNumber"])
    if bytes(block["hash"]) != bytes(receipt["blockHash"]):
        raise DeploymentProblem("NON_CANONICAL_DEPLOYMENT",
            "The deployment receipt is no longer in the canonical block; its journal is preserved.", status="pending")
    return contract_at(w3, receipt["contractAddress"])


def resume_or_broadcast(w3, journal, journal_path, *, broadcast, timeout, report):
    tx_hash = journal["tx_hash"]
    report["transactions"] = [{"action": "deploy", "tx_hash": tx_hash}]
    report["resumed"] = True
    receipt = find_receipt(w3, tx_hash)
    if receipt is not None:
        return receipt
    transaction = known_transaction(w3, tx_hash)
    if transaction is None and w3.eth.get_transaction_count(journal["principal"], "latest") > journal["nonce"]:
        save_journal(journal_path, journal, "nonce_conflict")
        raise DeploymentProblem("DEPLOYMENT_NONCE_CONFLICT",
            "The journaled nonce is consumed, but its receipt is unavailable. No new nonce or deployment was created.", status="blocked")
    if not broadcast:
        raise DeploymentProblem("RESUME_BROADCAST_REQUIRED",
            "A signed deployment already exists. Re-run with --broadcast to query/wait or rebroadcast exactly that transaction.", status="pending")
    if transaction is None:
        save_journal(journal_path, journal, "broadcasting")
        report["broadcast_attempted"] = True
        try:
            returned_hash = w3.eth.send_raw_transaction(HexBytes(journal["raw_transaction"]))
        except Exception as error:
            report["broadcast_error_type"] = type(error).__name__
            # A node may accept the transaction and lose the response.
            receipt = find_receipt(w3, tx_hash)
            if receipt is not None:
                report["broadcast"] = True
                return receipt
            save_journal(journal_path, journal, "broadcast_unknown")
            raise DeploymentProblem("BROADCAST_UNCERTAIN",
                "The broadcast result is unknown. Its hash and signed transaction were saved before sending; resume the same journal rather than creating another deployment.", status="pending") from None
        if HexBytes(returned_hash).to_0x_hex().lower() != tx_hash.lower():
            save_journal(journal_path, journal, "hash_mismatch")
            raise DeploymentProblem("BROADCAST_HASH_MISMATCH", "The submission RPC returned an unexpected transaction hash.", status="failed", code=1)
        report["broadcast"] = True
        save_journal(journal_path, journal, "pending")
    receipt = await_receipt(w3, tx_hash, timeout)
    if receipt is None:
        raise DeploymentProblem("DEPLOYMENT_PENDING",
            "The deployment is not confirmed yet. Its private journal is preserved; rerun to resume the same transaction.", status="pending")
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / ".runtime/chain/public.json")
    parser.add_argument("--key-file", type=Path, default=ROOT / ".runtime/chain/principal/principal.key")
    parser.add_argument("--rpc", help="Override the configured Base Sepolia read RPC")
    parser.add_argument("--submit-rpc", default=BASE_SEPOLIA_SUBMIT_RPC)
    parser.add_argument("--output", type=Path, default=ROOT / "output/base_sepolia_deployment.json")
    parser.add_argument("--journal", type=Path, default=ROOT / ".runtime/chain/deployment-journal.json")
    parser.add_argument("--receipt-timeout", type=float, default=120,
                        help="Seconds to wait for inclusion/confirmations; zero only queries current state")
    parser.add_argument("--reserve-wei", type=int, default=6_000_000_000_000)
    parser.add_argument("--broadcast", action="store_true", help="Resume/send the journaled Base Sepolia deployment")
    args = parser.parse_args()
    if args.reserve_wei < 0 or args.receipt_timeout < 0:
        parser.error("Reserve and timeout cannot be negative")
    report = {"author": "MU JIAN", "last_modified_by": "MU JIAN", "network": "Base Sepolia",
              "chain_id": BASE_SEPOLIA_CHAIN_ID, "executed_at_utc": now_utc(),
              "status": "blocked", "broadcast": False, "broadcast_attempted": False, "transactions": []}

    def finish(reason, message, code=2):
        report.update(reason=reason, message=message)
        atomic_json(args.output, report)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return code

    try:
        config = json.loads(args.config.read_text()) if args.config.exists() else {}
        if config.get("chain_id", BASE_SEPOLIA_CHAIN_ID) != BASE_SEPOLIA_CHAIN_ID:
            return finish("WRONG_CONFIG_CHAIN", "Only Base Sepolia chain ID 84532 is supported.")
        raw_key = os.environ.get("BASE_SEPOLIA_PRIVATE_KEY")
        if not raw_key and args.key_file.is_file():
            raw_key = args.key_file.read_text().strip()
        if not raw_key:
            return finish("MISSING_SIGNER", "Run scripts/init_chain_identities.py, then fund the reported Principal and Agent addresses with free Base Sepolia test ETH.")
        try:
            account = Account.from_key(raw_key)
        except (ValueError, TypeError):
            return finish("INVALID_SIGNER", "The configured key format is invalid; no key material is included in this report.")
        report["principal"] = account.address
        if config.get("principal") and config["principal"].lower() != account.address.lower():
            return finish("SIGNER_MISMATCH", "The signer does not match public.json principal.")
        rpc_url = args.rpc or config.get("rpc_url") or BASE_SEPOLIA_RPC
        report["rpc_host"] = urlsplit(rpc_url).hostname
        journal_path = private_journal_path(args.journal)
        w3 = base_sepolia_web3(rpc_url, args.submit_rpc)
        if w3.eth.chain_id != BASE_SEPOLIA_CHAIN_ID:
            return finish("WRONG_RPC_CHAIN", "RPC chain ID is not Base Sepolia; nothing was signed or sent.")
        report["observed_chain_id"] = BASE_SEPOLIA_CHAIN_ID
        with deployment_lock(journal_path):
            # Another process may have completed while this one was starting.
            config = json.loads(args.config.read_text()) if args.config.exists() else {}
            if (config.get("chain_id", BASE_SEPOLIA_CHAIN_ID) != BASE_SEPOLIA_CHAIN_ID
                    or config.get("principal", account.address).lower() != account.address.lower()):
                raise DeploymentProblem("CONFIG_CHANGED", "The configuration identity changed during startup.")
            artifact = load_artifact()
            confirmations = config.get("confirmations", 1)
            if type(confirmations) is not int or confirmations < 1:
                raise DeploymentProblem("INVALID_CONFIRMATIONS", "Configured confirmations must be a positive integer.")
            identity = config_identity(config, args.config, account.address, artifact)
            journal = load_journal(journal_path, identity, account.address, artifact)
            if config.get("contract"):
                contract = contract_at(w3, config["contract"])
                if journal is not None and contract.address.lower() != journal["expected_contract"].lower():
                    raise DeploymentProblem("CONFIGURED_CONTRACT_CONFLICT",
                        "The configured contract differs from the journaled deployment; neither was replaced.")
                if journal is None:
                    report.update(status="already_deployed", contract=contract.address)
                    return finish("EXISTING_DEPLOYMENT",
                        "Configured runtime bytecode matches. No deployment transaction was sent; original transaction evidence was not inferred.", 0)
            if journal is None:
                balance, gas_price = w3.eth.get_balance(account.address), w3.eth.gas_price
                report.update(principal_balance_wei=str(balance), gas_price_wei=str(gas_price))
                required = 2_000_000 * gas_price + args.reserve_wei
                report["conservative_required_balance_wei"] = str(required)
                if balance < required:
                    return finish("INSUFFICIENT_TEST_ETH", "Fund the Principal with free Base Sepolia test ETH, and fund the Agent separately for spend gas. No transaction was signed or sent.")
                if not args.broadcast:
                    report["status"] = "prepared"
                    return finish("BROADCAST_NOT_REQUESTED", "Preflight passed. Run with --broadcast to deploy using Base Sepolia test ETH.", 0)
                factory = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
                gas_estimate = factory.constructor().estimate_gas({"from": account.address})
                nonce = w3.eth.get_transaction_count(account.address, "pending")
                transaction = factory.constructor().build_transaction({
                    "from": account.address, "chainId": BASE_SEPOLIA_CHAIN_ID, "nonce": nonce,
                    "gas": (gas_estimate * 12 + 9) // 10, "gasPrice": gas_price})
                if w3.eth.chain_id != BASE_SEPOLIA_CHAIN_ID:
                    raise DeploymentProblem("CHAIN_CHANGED", "The RPC chain changed before signing.")
                signed = account.sign_transaction(transaction)
                journal = {"version": 1, "author": "MU JIAN", "last_modified_by": "MU JIAN",
                           "identity": identity, "chain_id": BASE_SEPOLIA_CHAIN_ID,
                           "principal": account.address, "nonce": nonce,
                           "tx_hash": Web3.keccak(signed.raw_transaction).to_0x_hex(),
                           "raw_transaction": HexBytes(signed.raw_transaction).to_0x_hex(),
                           "expected_contract": predicted_contract(account.address, nonce),
                           "source_sha256": artifact["sourceSha256"], "signed_at_utc": now_utc()}
                # Commit the complete signed candidate before any network send.
                save_journal(journal_path, journal, "signed")
                report["resumed"] = False
            was_resumed = report.get("resumed", True)
            report["transactions"] = [{"action": "deploy", "tx_hash": journal["tx_hash"]}]
            receipt = resume_or_broadcast(w3, journal, journal_path, broadcast=args.broadcast,
                                         timeout=args.receipt_timeout, report=report)
            report["resumed"] = was_resumed
            contract = verify_deployment(w3, receipt, journal, account.address, artifact,
                                         confirmations, args.receipt_timeout)
            config.update(contract=contract.address, chain_id=BASE_SEPOLIA_CHAIN_ID)
            # Receipt, canonical membership and runtime must pass before config changes.
            atomic_json(args.config, config)
            journal.update(contract=contract.address, block_number=int(receipt["blockNumber"]),
                           block_hash=HexBytes(receipt["blockHash"]).to_0x_hex())
            save_journal(journal_path, journal, "deployed")
            report.update(status="deployed", contract=contract.address, resumed=was_resumed,
                          block_number=int(receipt["blockNumber"]),
                          block_hash=HexBytes(receipt["blockHash"]).to_0x_hex(),
                          gas_used=int(receipt["gasUsed"]), confirmations=confirmations,
                          compiler=artifact["compiler"], source_sha256=artifact["sourceSha256"],
                          explorer_url="https://sepolia.basescan.org/address/" + contract.address)
            from agentpay.gas_fees import transaction_fee, summarize_fees
            report["gas_fee"] = transaction_fee(w3, receipt)
            report["transactions"] = [{"action": "deploy", "name": "deploy",
                "tx_hash": journal["tx_hash"], "transaction_hash": journal["tx_hash"],
                "status": int(receipt["status"]), "block_number": int(receipt["blockNumber"]),
                "gas_used": int(receipt["gasUsed"]), "gas_fee": report["gas_fee"]}]
            report["gas_fees"] = summarize_fees(report["transactions"])
            return finish("DEPLOYED", "Actual Base Sepolia deployment verified. Payment/revocation scenarios must still be run separately.", 0)
    except DeploymentProblem as error:
        report["status"] = error.status
        return finish(error.reason, error.message, error.code)
    except Exception as error:
        # Do not export exception text, RPC URLs, signed raw transactions or keys.
        report["error_type"] = type(error).__name__
        if report.get("transactions"):
            report["status"] = "pending"
        return finish("RPC_OR_DEPLOYMENT_ERROR",
            "Deployment could not finish. Any existing private journal is preserved; resume it instead of signing another deployment.", 1)


if __name__ == "__main__":
    raise SystemExit(main())
