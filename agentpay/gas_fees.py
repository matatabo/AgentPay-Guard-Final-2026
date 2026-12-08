"""Best-effort, exact receipt fee accounting. Author: MU JIAN.

Fee collection is supplementary: an unavailable RPC must not break delivery or
recovery of an already paid purchase. Unknown components stay unknown.

Base charges execution + L1 data + any operator fee:
https://docs.base.org/specifications/transactions/network-fees
OP receipts omit operator parameters when both are zero:
https://specs.optimism.io/protocol/isthmus/exec-engine.html#receipts
Jovian changed the operator formula, so nonzero parameters are resolved through
the oracle at the receipt's block, never a hard-coded fork formula or latest:
https://specs.optimism.io/protocol/jovian/exec-engine.html#operator-fee
"""
from __future__ import annotations

import re
from collections.abc import Mapping

from web3 import EthereumTesterProvider, Web3


_WEI_PER_ETH = 10**18
_COMPONENTS = ("execution_fee_wei", "l1_data_fee_wei", "operator_fee_wei")
_ORACLE = "0x420000000000000000000000000000000000000F"
_ORACLE_ABI = [{"type": "function", "name": "getOperatorFee", "stateMutability": "view",
                "inputs": [{"name": "gasUsed", "type": "uint256"}],
                "outputs": [{"name": "", "type": "uint256"}]}]


def _field(value, key):
    try:
        return value.get(key)
    except Exception:
        return None


def _has(value, key):
    try:
        return key in value
    except Exception:
        return False


def _quantity(value):
    """Read RPC quantities without floating point, truncation, or bool-as-int."""
    if type(value) is int:
        return value if value >= 0 else None
    if isinstance(value, str):
        if re.fullmatch(r"[0-9]+", value):
            try:
                return int(value, 10)
            except ValueError:
                return None
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", value):
            try:
                return int(value, 16)
            except ValueError:
                return None
    return None


def _decimal(value):
    return str(value) if value is not None else None


def _eth(value):
    if value is None:
        return None
    return f"{value // _WEI_PER_ETH}.{value % _WEI_PER_ETH:018d}"


def _address(value):
    try:
        return Web3.to_checksum_address(value) if isinstance(value, str) and Web3.is_address(value) else None
    except Exception:
        return None


def _hash(value):
    if isinstance(value, bytes) and len(value) == 32:
        return "0x" + value.hex()
    if isinstance(value, str) and re.fullmatch(r"(?:0[xX])?[0-9a-fA-F]{64}", value):
        return "0x" + value.removeprefix("0x").removeprefix("0X").lower()
    return None


def _network(web3):
    try:
        if isinstance(web3.provider, EthereumTesterProvider):
            return "local-evm"
        if _quantity(web3.eth.chain_id) == 84532:
            return "base-sepolia"
    except Exception:
        pass
    return "unknown"


def _operator_fee(web3, receipt, gas_used, l1_fee):
    direct = _quantity(_field(receipt, "operatorFee"))
    if direct is not None:
        return direct, "receipt.operatorFee"
    scalar = _quantity(_field(receipt, "operatorFeeScalar"))
    constant = _quantity(_field(receipt, "operatorFeeConstant"))
    if scalar == constant == 0:
        return 0, "receipt.operatorFeeScalar=operatorFeeConstant=0"
    # OP's complete receipt representation includes these fields only when at
    # least one is nonzero. Do not apply this inference to truncated non-OP
    # receipts, malformed supplied fields, or receipts without the L1 fee.
    absent = all(not _has(receipt, k) for k in ("operatorFee", "operatorFeeScalar", "operatorFeeConstant"))
    if l1_fee is not None and absent:
        return 0, "op_receipt_omits_zero_operator_parameters"
    block = _quantity(_field(receipt, "blockNumber"))
    if block is None:
        block = _hash(_field(receipt, "blockHash"))
    if gas_used is not None and block is not None:
        try:
            oracle = web3.eth.contract(address=_ORACLE, abi=_ORACLE_ABI)
            value = _quantity(oracle.functions.getOperatorFee(gas_used).call(block_identifier=block))
            if value is not None:
                return value, "GasPriceOracle.getOperatorFee@receipt_block"
        except Exception:
            pass
    return None, "unavailable"


def transaction_fee(web3, receipt) -> dict:
    """Return exact known fee components; never infer actual fees from a cap.

    Only receipt.effectiveGasPrice is used for dynamic-fee transactions. A
    missing value can fall back to the original transaction's gasPrice only
    when the transaction is explicitly confirmed as legacy or access-list.
    """
    network = _network(web3)
    sources = {}
    tx_hash = _hash(_field(receipt, "transactionHash"))
    original = None
    looked_up = False

    def original_transaction():
        nonlocal original, looked_up
        if not looked_up:
            looked_up = True
            if tx_hash is not None:
                try:
                    candidate = web3.eth.get_transaction(tx_hash)
                    returned_hash = _field(candidate, "hash")
                    if returned_hash is None or _hash(returned_hash) == tx_hash:
                        original = candidate
                except Exception:
                    pass
        return original

    payer = _address(_field(receipt, "from"))
    if payer is not None:
        sources["payer_address"] = "receipt.from"
    else:
        payer = _address(_field(original_transaction(), "from"))
        sources["payer_address"] = "transaction.from" if payer is not None else "unavailable"

    gas_used = _quantity(_field(receipt, "gasUsed"))
    effective = _quantity(_field(receipt, "effectiveGasPrice"))
    if effective is not None:
        sources["effective_gas_price_wei"] = "receipt.effectiveGasPrice"
    else:
        transaction = original_transaction()
        tx_type = _quantity(_field(transaction, "type"))
        receipt_type = _quantity(_field(receipt, "type"))
        # Never treat a dynamic-fee transaction's gasPrice/maxFeePerGas (or
        # current network gas price) as the observed effective price.
        confirmed_type = tx_type if tx_type is not None else receipt_type
        dynamic_fields = any(_has(transaction, k) for k in ("maxFeePerGas", "maxPriorityFeePerGas"))
        types_agree = tx_type is None or receipt_type is None or tx_type == receipt_type
        if confirmed_type in (0, 1) and not dynamic_fields and types_agree:
            effective = _quantity(_field(transaction, "gasPrice"))
            if effective is not None:
                sources["effective_gas_price_wei"] = "confirmed_legacy_or_type1_transaction.gasPrice"
    execution = gas_used * effective if gas_used is not None and effective is not None else None
    sources["execution_fee_wei"] = ("receipt.gasUsed*effective_gas_price_wei"
                                    if execution is not None else "unavailable")
    if network == "local-evm":
        l1_fee = operator = 0
        sources["l1_data_fee_wei"] = sources["operator_fee_wei"] = "local_evm_has_no_rollup_fees"
    elif network == "base-sepolia":
        l1_fee = _quantity(_field(receipt, "l1Fee"))
        sources["l1_data_fee_wei"] = "receipt.l1Fee" if l1_fee is not None else "unavailable"
        operator, sources["operator_fee_wei"] = _operator_fee(web3, receipt, gas_used, l1_fee)
    else:
        # Other networks may have additional fee components. A partial execution
        # fee is still useful, but cannot be presented as a complete total.
        l1_fee = operator = None
        sources["l1_data_fee_wei"] = sources["operator_fee_wei"] = "unsupported_or_unavailable_network"
    amounts = dict(zip(_COMPONENTS, (execution, l1_fee, operator)))
    missing = [key for key, value in amounts.items() if value is None]
    known_values = [value for value in amounts.values() if value is not None]
    known = sum(known_values) if known_values else None
    total = known if not missing else None
    return {"payer_address": payer, "gas_used": gas_used,
            "effective_gas_price_wei": _decimal(effective),
            **{key: _decimal(value) for key, value in amounts.items()},
            "total_fee_wei": _decimal(total), "total_fee_eth": _eth(total),
            "known_fee_wei": _decimal(known), "known_fee_eth": _eth(known),
            "complete": not missing, "missing_components": missing,
            "currency": "test ETH", "network": network, "fee_sources": sources}


def _summary_entry(row, index):
    fee = _field(row, "gas_fee")
    if not isinstance(fee, Mapping):
        fee = {}
    identity = next((_hash(_field(row, key)) for key in ("transaction_hash", "tx_hash", "transactionHash", "hash")
                     if _hash(_field(row, key)) is not None), None)
    complete = _field(fee, "complete") is True
    total = _quantity(_field(fee, "total_fee_wei")) if complete else None
    known = _quantity(_field(fee, "known_fee_wei"))
    if complete and total is not None and known is None:
        known = total
    complete = complete and total is not None and known == total
    if identity is None:
        # Without a transaction identity we cannot prove uniqueness, so do not
        # turn an unidentifiable record into a billed amount.
        total = known = None
        complete = False
    return {"identity": identity or ("unknown", index), "payer": _address(_field(fee, "payer_address")),
            "complete": complete, "total": total if complete else None, "known": known,
            "status": _quantity(_field(row, "status")), "conflict": False}


def _merge_entry(first, other):
    """Count recovery duplicates once, upgrading partial data conservatively."""
    if first["conflict"]:
        return first
    totals = [entry["total"] for entry in (first, other) if entry["complete"]]
    known = [entry["known"] for entry in (first, other) if entry["known"] is not None]
    payer_conflict = first["payer"] is not None and other["payer"] is not None and first["payer"] != other["payer"]
    status_conflict = first["status"] is not None and other["status"] is not None and first["status"] != other["status"]
    if len(set(totals)) > 1 or (totals and known and max(known) > totals[0]) or payer_conflict or status_conflict:
        return {**first, "payer": None if payer_conflict else first["payer"],
                "total": None, "known": None, "complete": False, "conflict": True}
    return {**first, "payer": first["payer"] or other["payer"],
            "status": first["status"] if first["status"] is not None else other["status"],
            "total": totals[0] if totals else None, "known": max(known) if known else None,
            "complete": bool(totals)}


def _totals(entries):
    known_values = [entry["known"] for entry in entries if entry["known"] is not None]
    known = sum(known_values) if known_values or not entries else None
    complete = all(entry["complete"] for entry in entries)
    total = sum(entry["total"] for entry in entries) if complete else None
    return {"total_fee_wei": _decimal(total), "total_fee_eth": _eth(total),
            "known_fee_wei": _decimal(known), "known_fee_eth": _eth(known),
            "complete": complete, "transaction_count": len(entries),
            "reverted_transaction_count": sum(entry["status"] == 0 for entry in entries)}


def summarize_fees(transactions) -> dict:
    """Summarize gas_fee records, with each transaction hash counted once.

    Empty input represents no transactions and totals zero. Missing fee data or
    conflicting duplicate records make totals incomplete rather than inventing
    a zero fee. Known subtotals remain labelled as partial.
    """
    unique = {}
    for index, row in enumerate(transactions):
        entry = _summary_entry(row, index)
        key = entry["identity"]
        unique[key] = _merge_entry(unique[key], entry) if key in unique else entry
    entries = list(unique.values())
    payers = {}
    for entry in entries:
        payers.setdefault(entry["payer"], []).append(entry)
    return {**_totals(entries), "by_payer": [
        {"payer_address": payer, **_totals(items)} for payer, items in payers.items()],
        "currency": "test ETH"}
