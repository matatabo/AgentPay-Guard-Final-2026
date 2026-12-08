"""Unsigned fee estimates and optional client spending guards. Author: MU JIAN.

An estimate is a point-in-time client check, not a guaranteed final network fee
or an on-chain spending permission. Base's L1 and operator inputs can change
before inclusion. Actual fees must still be read from the receipt.

Base GasPriceOracle methods:
https://docs.base.org/specifications/transactions/network-fees
Last modified by: MU JIAN.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from hexbytes import HexBytes
import rlp
from web3 import EthereumTesterProvider, Web3

from .gas_fees import _address, _eth, _quantity


_ORACLE = "0x420000000000000000000000000000000000000F"
_ABI = [
    {"type": "function", "name": "getL1FeeUpperBound", "stateMutability": "view",
     "inputs": [{"name": "txSize", "type": "uint256"}],
     "outputs": [{"name": "", "type": "uint256"}]},
    {"type": "function", "name": "getOperatorFee", "stateMutability": "view",
     "inputs": [{"name": "gasUsed", "type": "uint256"}],
     "outputs": [{"name": "", "type": "uint256"}]},
]
_COMPONENTS = ("execution_fee_wei", "l1_data_fee_wei", "operator_fee_wei")


def _legacy_size_bound(transaction, chain_id):
    """Length bound for the client's legacy EIP-155 signed envelope, no signing.

    Both signature scalars occupy at most 32 bytes. Use the larger parity's v
    and retain the exact other fields so the RLP list's length prefix is also
    covered. This is only a serialization-size bound, not a future fee bound.
    """
    if (_quantity(transaction.get("type", 0)) != 0
            or any(k in transaction for k in ("maxFeePerGas", "maxPriorityFeePerGas", "accessList"))):
        raise ValueError("Only the client's legacy gasPrice transaction is supported")
    fields = []
    for key in ("nonce", "gasPrice", "gas"):
        value = _quantity(transaction.get(key))
        if value is None or value >= 2**256:
            raise ValueError("Missing or invalid legacy transaction field")
        fields.append(value)
    recipient = transaction.get("to")
    if recipient in (None, "", b""):
        recipient = b""
    else:
        recipient = bytes(HexBytes(recipient))
        if len(recipient) != 20:
            raise ValueError("Invalid transaction recipient")
    value = _quantity(transaction.get("value", 0))
    if value is None or value >= 2**256 or chain_id >= 2**255 - 18:
        raise ValueError("Invalid transaction value or chain ID")
    data = bytes(HexBytes(transaction.get("data", b"")))
    return len(rlp.encode([*fields, recipient, value, data,
                           2 * chain_id + 36, b"\xff" * 32, b"\xff" * 32]))


def estimate_transaction_fee(web3, transaction) -> dict:
    """Preview an already-built unsigned legacy transaction without broadcasting.

    Execution uses the transaction gas limit, so the displayed execution budget
    can exceed actual gas used. Base uses the oracle's L1 size upper estimate and
    operator fee at that same gas limit. No private key or signature is needed.
    Unavailable components remain None and block guarded new payments.
    """
    chain_id = block = balance = None
    payer = _address(transaction.get("from"))
    gas = _quantity(transaction.get("gas"))
    price = _quantity(transaction.get("gasPrice"))
    warnings = ["Estimate only; actual receipt fees may differ. Client guards do not constrain a compromised signing key."]
    try:
        chain_id = _quantity(web3.eth.chain_id)
        block = _quantity(web3.eth.get_block("latest")["number"])
    except Exception:
        warnings.append("The estimate's chain or block could not be read.")
    try:
        if payer is not None and block is not None:
            balance = _quantity(web3.eth.get_balance(payer, block_identifier=block))
    except Exception:
        warnings.append("The Agent wallet balance could not be read.")
    execution = gas * price if gas is not None and price is not None else None
    l1 = operator = None
    sources = {"execution_fee_wei": "transaction.gas*transaction.gasPrice"}
    tx_chain = _quantity(transaction.get("chainId"))
    binding_valid = chain_id is not None and tx_chain == chain_id and block is not None
    legacy = (_quantity(transaction.get("type", 0)) == 0
              and not any(k in transaction for k in ("maxFeePerGas", "maxPriorityFeePerGas", "accessList")))
    if not legacy:
        execution = None
        warnings.append("This preview supports only the client's legacy gasPrice transactions.")
    if not binding_valid:
        warnings.append("The unsigned transaction is not bound to the observed chain and block.")
    elif isinstance(web3.provider, EthereumTesterProvider):
        l1 = operator = 0
        sources["l1_data_fee_wei"] = sources["operator_fee_wei"] = "local_evm_has_no_rollup_fees"
    elif chain_id == 84532:
        warnings.append("Base L1 data and operator inputs may change before inclusion; this is not a maximum final fee.")
        try:
            oracle = web3.eth.contract(address=_ORACLE, abi=_ABI)
            size = _legacy_size_bound(transaction, chain_id)
            l1 = _quantity(oracle.functions.getL1FeeUpperBound(size).call(block_identifier=block))
            sources["l1_data_fee_wei"] = "GasPriceOracle.getL1FeeUpperBound@preview_block"
        except Exception:
            pass
        try:
            if gas is not None:
                oracle = web3.eth.contract(address=_ORACLE, abi=_ABI)
                operator = _quantity(oracle.functions.getOperatorFee(gas).call(block_identifier=block))
                sources["operator_fee_wei"] = "GasPriceOracle.getOperatorFee(gas_limit)@preview_block"
        except Exception:
            pass
    else:
        warnings.append("This network's full fee model is unsupported.")
    amounts = dict(zip(_COMPONENTS, (execution, l1, operator)))
    missing = [key for key, value in amounts.items() if value is None]
    # Identity/block uncertainty invalidates an otherwise local zero-rollup sum.
    if not binding_valid:
        missing.append("chain_binding")
    total = sum(amounts.values()) if not missing else None
    return {
        "estimated_at_utc": datetime.now(timezone.utc).isoformat(),
        "block_number": block, "chain_id": chain_id, "payer_address": payer,
        "gas_limit": gas, "gas_price_wei": str(price) if price is not None else None,
        **{key: str(value) if value is not None else None for key, value in amounts.items()},
        "total_fee_wei": str(total) if total is not None else None,
        "total_fee_eth": _eth(total), "complete": not missing,
        "missing_components": missing,
        "wallet_balance_wei": str(balance) if balance is not None else None,
        "warnings": warnings, "fee_sources": sources, "currency": "test ETH",
        "network": ("local-evm" if isinstance(web3.provider, EthereumTesterProvider)
                    else "base-sepolia" if chain_id == 84532 else "unknown"),
    }


@dataclass(frozen=True)
class FeeLimits:
    """Optional integer-wei client settings; never mutate the delegated policy."""

    max_fee_wei: int | None = None
    max_gas_price_wei: int | None = None
    min_balance_wei: int = 0

    def __post_init__(self):
        for name in ("max_fee_wei", "max_gas_price_wei", "min_balance_wei"):
            value = getattr(self, name)
            if value is None and name != "min_balance_wei":
                continue
            if type(value) is not int or value < 0:
                raise ValueError(f"{name} must be a non-negative integer number of wei")

    def evaluate(self, preview, transaction_value=0) -> list[dict]:
        """Return every failed check; unknown fee or wallet data fails closed."""
        if type(transaction_value) is not int or transaction_value < 0:
            raise ValueError("transaction_value must be a non-negative integer")
        errors = []

        def error(code, message):
            errors.append({"code": code, "message": message})

        total = _quantity(preview.get("total_fee_wei"))
        price = _quantity(preview.get("gas_price_wei"))
        balance = _quantity(preview.get("wallet_balance_wei"))
        if preview.get("complete") is not True or total is None or price is None:
            error("FEE_ESTIMATE_INCOMPLETE", "A complete current fee estimate is required before signing.")
        if total is not None and self.max_fee_wei is not None and total > self.max_fee_wei:
            error("FEE_LIMIT_EXCEEDED", "The estimated network fee exceeds the configured client limit.")
        if price is not None and self.max_gas_price_wei is not None and price > self.max_gas_price_wei:
            error("GAS_PRICE_LIMIT_EXCEEDED", "The transaction gas price exceeds the configured client limit.")
        if balance is None or total is None or balance < total + transaction_value + self.min_balance_wei:
            error("INSUFFICIENT_GAS_BALANCE", "The Agent wallet cannot cover the estimated fee, transaction value, and required reserve, or its balance is unavailable.")
        return errors


class FeeGuardError(ValueError):
    def __init__(self, code, message, preview):
        super().__init__(message)
        self.code = code
        self.message = message
        self.preview = preview


def enforce_fee_limits(web3, transaction, limits: FeeLimits) -> dict:
    """Refresh the unsigned estimate immediately before the caller signs it."""
    if not isinstance(limits, FeeLimits):
        raise TypeError("limits must be FeeLimits")
    preview = estimate_transaction_fee(web3, transaction)
    value = _quantity(transaction.get("value", 0))
    if value is None:
        raise ValueError("Invalid transaction value")
    errors = limits.evaluate(preview, transaction_value=value)
    if errors:
        raise FeeGuardError(errors[0]["code"], errors[0]["message"], preview)
    return preview
