"""Contract adapter for Base Sepolia and isolated EVM tests. Author: MU JIAN."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hexbytes import HexBytes
import rlp
from requests.exceptions import HTTPError
from web3 import Web3
from web3 import HTTPProvider
from web3.exceptions import TransactionNotFound
from web3.logs import DISCARD

BASE_SEPOLIA_CHAIN_ID = 84532
BASE_SEPOLIA_RPC = "https://sepolia.base.org"
BASE_SEPOLIA_SUBMIT_RPC = "https://sepolia-sequencer.base.org"
CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
POLICY_FIELDS = ("principal", "agent", "recipient", "cap", "spent", "refunded",
                 "per_payment_cap", "valid_from", "expires_at", "resource_hash", "revoked")


def _signed_transaction_chain_id(value: Any) -> int:
    """Read the chain binding from EIP-155 legacy or type 1/2 envelopes.

    The RPC node still validates the signature and transaction. Unsupported
    transaction types and legacy signatures without replay protection fail closed.
    """
    try:
        raw = bytes(HexBytes(value))
        if not raw or len(raw) > 131072:
            raise ValueError
        if raw[0] in (1, 2):
            fields = rlp.decode(raw[1:])
            if not isinstance(fields, list) or len(fields) != (11 if raw[0] == 1 else 12):
                raise ValueError
            return int.from_bytes(fields[0], "big")
        if raw[0] >= 0xC0:
            fields = rlp.decode(raw)
            if not isinstance(fields, list) or len(fields) != 9:
                raise ValueError
            v = int.from_bytes(fields[6], "big")
            if v < 35:
                raise ValueError
            return (v - 35) // 2
        raise ValueError
    except (ValueError, TypeError, IndexError, RecursionError, OverflowError, rlp.DecodingError):
        raise ValueError("UNSUPPORTED_OR_UNPROTECTED_TRANSACTION") from None


class BaseSepoliaProvider(HTTPProvider):
    """Read through Base's RPC; route raw sends only to its submission RPC.

    Both read and submission chain IDs are checked before each send. The official
    submission endpoint may expose only eth_sendRawTransaction. Only an explicit
    JSON-RPC -32601 (method unavailable) response permits that case, and then both
    the read chain and signed transaction must still bind to chain 84532. A
    mismatching ID, malformed response, transport error or unsupported envelope
    blocks sending. This does not change EthereumTesterProvider behavior.
    """

    def __init__(self, rpc_url: str = BASE_SEPOLIA_RPC,
                 submit_rpc: str = BASE_SEPOLIA_SUBMIT_RPC, **kwargs):
        kwargs.setdefault("request_kwargs", {"timeout": 15})
        kwargs.setdefault("exception_retry_configuration", None)
        super().__init__(rpc_url, **kwargs)
        self.submission_provider = HTTPProvider(submit_rpc, **kwargs)

    @staticmethod
    def _chain_id(response: dict) -> int:
        value = response.get("result")
        if not isinstance(value, str) or not value.startswith("0x"):
            raise ValueError("INVALID_CHAIN_ID_RESPONSE")
        try:
            return int(value, 16)
        except ValueError:
            raise ValueError("INVALID_CHAIN_ID_RESPONSE") from None

    @staticmethod
    def _rpc_call(request, endpoint, method, params, *, allow_method_unavailable=False):
        try:
            return request(method, params)
        except Exception as error:
            if (allow_method_unavailable and isinstance(error, HTTPError)
                    and error.response is not None and error.response.status_code in {400, 403, 405}):
                try:
                    response = error.response.json()
                except (ValueError, TypeError):
                    response = None
                if (isinstance(response, dict) and isinstance(response.get("error"), dict)
                        and response["error"].get("code") == -32601):
                    return response
            host = urlsplit(str(endpoint)).hostname
            raise ValueError(f"RPC_REQUEST_UNAVAILABLE: {host}") from None

    def make_request(self, method, params):
        if method == "eth_sendTransaction":
            raise ValueError("LOCAL_SIGNING_REQUIRED: use eth_sendRawTransaction")
        if method != "eth_sendRawTransaction":
            return self._rpc_call(super().make_request, self.endpoint_uri, method, params)
        if not isinstance(params, (list, tuple)) or len(params) != 1:
            raise ValueError("INVALID_RAW_TRANSACTION_PARAMS")
        if _signed_transaction_chain_id(params[0]) != BASE_SEPOLIA_CHAIN_ID:
            raise ValueError("WRONG_SIGNED_TRANSACTION_CHAIN: expected 84532")
        read_response = self._rpc_call(super().make_request, self.endpoint_uri, "eth_chainId", [])
        if self._chain_id(read_response) != BASE_SEPOLIA_CHAIN_ID:
            raise ValueError("WRONG_READ_RPC_CHAIN: expected 84532")
        submission_response = self._rpc_call(self.submission_provider.make_request,
            self.submission_provider.endpoint_uri, "eth_chainId", [], allow_method_unavailable=True)
        error = submission_response.get("error")
        if error is not None:
            if not isinstance(error, dict) or error.get("code") != -32601:
                raise ValueError("SUBMISSION_RPC_CHAIN_CHECK_FAILED")
        elif self._chain_id(submission_response) != BASE_SEPOLIA_CHAIN_ID:
            raise ValueError("WRONG_SUBMISSION_RPC_CHAIN: expected 84532")
        return self._rpc_call(self.submission_provider.make_request,
            self.submission_provider.endpoint_uri, method, params)

    def make_batch_request(self, batch_requests):
        # Inherited batching would otherwise bypass make_request's send guard.
        if any(method in {"eth_sendRawTransaction", "eth_sendTransaction"}
               for method, _ in batch_requests):
            raise ValueError("SEND_TRANSACTIONS_INDIVIDUALLY")
        return super().make_batch_request(batch_requests)


def base_sepolia_web3(rpc_url: str = BASE_SEPOLIA_RPC,
                      submit_rpc: str = BASE_SEPOLIA_SUBMIT_RPC) -> Web3:
    w3 = Web3(BaseSepoliaProvider(rpc_url, submit_rpc))
    if w3.eth.chain_id != BASE_SEPOLIA_CHAIN_ID:
        raise ValueError("WRONG_READ_RPC_CHAIN: expected 84532")
    return w3


def load_artifact(name: str = "DelegatedPayments") -> dict[str, Any]:
    if name not in {"DelegatedPayments", "RejectingRecipient", "ReentrantRecipient"}:
        raise ValueError("Unknown contract artifact")
    artifact = json.loads((CONTRACTS / "artifacts" / f"{name}.json").read_text())
    source = (CONTRACTS / artifact["source"]).read_bytes()
    if hashlib.sha256(source).hexdigest() != artifact["sourceSha256"]:
        raise ValueError("Contract source changed; recompile the checked-in artifact")
    return artifact


def contract_at(w3: Web3, address: str, *, verify_code: bool = True):
    address = Web3.to_checksum_address(address)
    artifact = load_artifact()
    if verify_code and bytes(w3.eth.get_code(address)) != bytes(HexBytes(artifact["deployedBytecode"])):
        raise ValueError("Contract runtime bytecode does not match DelegatedPayments")
    return w3.eth.contract(address=address, abi=artifact["abi"])


def deploy_contract_receipt(w3: Web3, sender: str):
    artifact = load_artifact()
    factory = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
    receipt = w3.eth.wait_for_transaction_receipt(factory.constructor().transact({"from": sender}))
    if receipt["status"] != 1 or not receipt["contractAddress"]:
        raise ValueError("Contract deployment failed")
    return contract_at(w3, receipt["contractAddress"]), receipt


def deploy_contract(w3: Web3, sender: str):
    return deploy_contract_receipt(w3, sender)[0]


def policy_state(contract, policy_id) -> dict[str, Any]:
    values = contract.functions.policies(policy_id).call()
    return dict(zip(POLICY_FIELDS, values, strict=True))


def _bytes32(value: Any) -> bytes:
    raw = bytes(HexBytes(value))
    if len(raw) != 32:
        raise ValueError("Expected a bytes32 value")
    return raw


def verify_payment_receipt(w3: Web3, contract, tx_hash, expected: dict[str, Any],
                           confirmations: int = 1) -> dict[str, Any]:
    """Verify a historical settled payment, even if its policy was revoked later.

    ``expected`` contains policy_id, challenge_id, agent, principal, recipient,
    amount and resource_hash. The gateway must separately pin the provider chain
    and persist challenge/transaction redemption. A block inclusion is not L1
    finality; the chosen confirmation count is reported explicitly.
    """
    if type(confirmations) is not int or confirmations < 1:
        raise ValueError("confirmations must be a positive integer")
    contract_at(w3, contract.address)
    try:
        receipt = w3.eth.get_transaction_receipt(tx_hash)
    except TransactionNotFound as error:
        raise ValueError("PAYMENT_NOT_FOUND") from error
    if int(receipt["status"]) != 1:
        raise ValueError("PAYMENT_REVERTED")
    transaction = w3.eth.get_transaction(tx_hash)
    if transaction["to"] is None or transaction["to"].lower() != contract.address.lower():
        raise ValueError("WRONG_CONTRACT")
    if transaction["from"].lower() != expected["agent"].lower():
        raise ValueError("WRONG_AGENT")
    block = w3.eth.get_block(receipt["blockNumber"])
    if bytes(block["hash"]) != bytes(receipt["blockHash"]):
        raise ValueError("NON_CANONICAL_RECEIPT")
    count = int(w3.eth.block_number) - int(receipt["blockNumber"]) + 1
    if count < confirmations:
        raise ValueError(f"PAYMENT_NOT_CONFIRMED: confirmations {count}/{confirmations}")
    events = contract.events.Payment().process_receipt(receipt, errors=DISCARD)
    if len(events) != 1:
        raise ValueError("EXPECTED_ONE_PAYMENT_EVENT")
    event = events[0]
    if event["address"].lower() != contract.address.lower():
        raise ValueError("WRONG_EVENT_CONTRACT")
    args = event["args"]
    for external, internal in (("policy_id", "policyId"), ("challenge_id", "challengeId"),
                               ("resource_hash", "resourceHash")):
        if _bytes32(args[internal]) != _bytes32(expected[external]):
            raise ValueError(f"PAYMENT_{external.upper()}_MISMATCH")
    for field in ("agent", "principal", "recipient"):
        if args[field].lower() != expected[field].lower():
            raise ValueError(f"PAYMENT_{field.upper()}_MISMATCH")
    if type(expected["amount"]) is not int or int(args["amount"]) != expected["amount"]:
        raise ValueError("PAYMENT_AMOUNT_MISMATCH")
    return {"tx_hash": HexBytes(receipt["transactionHash"]).to_0x_hex(),
            "block_number": int(receipt["blockNumber"]),
            "block_hash": HexBytes(receipt["blockHash"]).to_0x_hex(),
            "confirmations": count,
            "policy_id": HexBytes(args["policyId"]).to_0x_hex(),
            "challenge_id": HexBytes(args["challengeId"]).to_0x_hex(),
            "agent": args["agent"], "principal": args["principal"],
            "recipient": args["recipient"], "amount": int(args["amount"]),
            "resource_hash": HexBytes(args["resourceHash"]).to_0x_hex()}
