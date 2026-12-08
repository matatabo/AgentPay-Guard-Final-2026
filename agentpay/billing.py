"""Read-only purchase history and exact CSV billing. Author: MU JIAN.

Only an explicit public projection leaves the private Agent journal. This module
never signs, broadcasts, updates a journal, or treats a recovery as a new charge.
Last modified by: MU JIAN.
"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
import csv
from datetime import datetime, timezone
import io

from web3.exceptions import TransactionNotFound

from .evm import load_artifact
from .gas_fees import (
    _address, _eth, _hash, _quantity, summarize_fees, transaction_fee,
)

_STATES = {"prepared", "broadcast", "settled", "delivered", "reverted", "unknown"}
_STATE_RANK = {"unknown": 0, "prepared": 1, "broadcast": 2, "settled": 3,
               "delivered": 4, "reverted": 5}
_COMPONENTS = ("execution_fee_wei", "l1_data_fee_wei", "operator_fee_wei")
_FEE_SOURCES = ("payer_address", "effective_gas_price_wei", *_COMPONENTS)


def _timestamp(value):
    seconds = _quantity(value)
    if seconds is None:
        return None
    try:
        return datetime.fromtimestamp(seconds, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _fee_projection(fee):
    """Copy known scalar fields; never export an arbitrary nested journal value."""
    if not isinstance(fee, Mapping):
        return None
    quantities = {key: _quantity(fee.get(key)) for key in _COMPONENTS}
    missing = [key for key, value in quantities.items() if value is None]
    # Recompute totals from components rather than propagating stale subtotals.
    known = [value for value in quantities.values() if value is not None]
    known_total = sum(known) if known else None
    total = known_total if not missing else None
    gas_used = _quantity(fee.get("gas_used"))
    effective = _quantity(fee.get("effective_gas_price_wei"))
    sources = fee.get("fee_sources")
    safe_sources = {key: str(sources[key])[:160] for key in _FEE_SOURCES
                    if isinstance(sources, Mapping) and type(sources.get(key)) is str}
    return {"payer_address": _address(fee.get("payer_address")),
            "gas_used": gas_used,
            "effective_gas_price_wei": str(effective) if effective is not None else None,
            **{key: str(value) if value is not None else None
               for key, value in quantities.items()},
            "total_fee_wei": str(total) if total is not None else None,
            "total_fee_eth": _eth(total),
            "known_fee_wei": str(known_total) if known_total is not None else None,
            "known_fee_eth": _eth(known_total),
            "complete": not missing, "missing_components": missing,
            "network": fee.get("network") if fee.get("network") in
                {"local-evm", "base-sepolia", "unknown"} else "unknown",
            "currency": "test ETH", "fee_sources": safe_sources}


def _journal_fee(entries):
    candidates = [_fee_projection(entry.get("gas_fee")) for entry in entries]
    candidates = [fee for fee in candidates if fee is not None]
    complete = [fee for fee in candidates if fee["complete"]]
    if complete:
        values = {(fee["total_fee_wei"], fee["payer_address"]) for fee in complete}
        if len(values) != 1:
            return None  # Conflicting private metadata is not a reliable bill.
        return complete[-1]
    return candidates[-1] if candidates else None


def _spend_amount(web3, transaction, contract_address, policy_id, expected_payer):
    if not isinstance(transaction, Mapping):
        return None
    if expected_payer is None or _address(transaction.get("from")) != expected_payer:
        return None
    if _address(transaction.get("to")) != _address(contract_address):
        return None
    try:
        contract = web3.eth.contract(address=_address(contract_address), abi=load_artifact()["abi"])
        function, arguments = contract.decode_function_input(transaction.get("input", transaction.get("data")))
        if function.fn_name != "spend" or _hash(arguments.get("policyId")) != policy_id:
            return None
        return _quantity(arguments.get("amount"))
    except Exception:
        return None


def _row(web3, journal, tx_hash, entries, refresh):
    policies = {_hash(entry.get("policy_id")) for entry in entries}
    policy_id = next(iter(policies)) if len(policies) == 1 else None
    states = [entry.get("state") for entry in entries if entry.get("state") in _STATES]
    state = max(states, key=_STATE_RANK.get) if states else "unknown"
    statuses = {_quantity(entry.get("receipt_status")) for entry in entries}
    statuses.discard(None)
    receipt_status = next(iter(statuses)) if len(statuses) == 1 and statuses <= {0, 1} else None
    blocks = [_quantity(entry.get("block_number")) for entry in entries]
    block = next((value for value in reversed(blocks) if value is not None), None)
    fee = _journal_fee(entries)
    amounts = {_quantity(entry.get("amount_wei")) for entry in entries}
    amounts.discard(None)
    amount = next(iter(amounts)) if len(amounts) == 1 else None
    amount_source = "journal.amount_wei" if amount is not None else "unavailable"
    expected_payer = _address(journal.get("agent"))
    payer = expected_payer
    chain_status = "confirmed" if receipt_status in (0, 1) else "unknown"
    receipt = transaction = None
    attribution_mismatch = False
    if refresh:
        try:
            receipt = web3.eth.get_transaction_receipt(tx_hash)
            if _hash(receipt.get("transactionHash")) != tx_hash:
                raise ValueError("Receipt identity mismatch")
            receipt_payer = _address(receipt.get("from"))
            if receipt_payer != expected_payer or expected_payer is None:
                attribution_mismatch = True
            candidate_status = _quantity(receipt.get("status"))
            if candidate_status not in (0, 1):
                raise ValueError("Receipt status unavailable")
            receipt_status = candidate_status
            block = _quantity(receipt.get("blockNumber"))
            chain_status = "confirmed"
            fee = _fee_projection(transaction_fee(web3, receipt))
            payer = _address(receipt.get("from")) or payer
        except TransactionNotFound:
            receipt_status = block = None
            chain_status = "unknown"
            fee = None  # A disappeared/reorged receipt is not a current charge.
            if state in {"settled", "delivered", "reverted"}:
                state = "unknown"
        except Exception:
            # Keep previously confirmed metadata, but show RPC uncertainty.
            chain_status = "unavailable"
        try:
            transaction = web3.eth.get_transaction(tx_hash)
            if _hash(transaction.get("hash")) != tx_hash:
                raise ValueError("Transaction identity mismatch")
            if _address(transaction.get("from")) != expected_payer or expected_payer is None:
                attribution_mismatch = True
            payer = _address(transaction.get("from")) or payer
            if chain_status == "unknown":
                chain_status = "pending"
            decoded = _spend_amount(web3, transaction, journal.get("contract"), policy_id, expected_payer)
            amount = decoded
            amount_source = "transaction.input" if decoded is not None else "unavailable"
        except TransactionNotFound:
            pass
        except Exception:
            if chain_status != "confirmed":
                chain_status = "unavailable"
    if attribution_mismatch:
        # A public hash can refer to another wallet's transaction. Neither a
        # matching spend method nor stale journal metadata attributes its cost
        # to this Agent when either canonical sender disagrees.
        receipt_status = block = None
        amount = fee = None
        amount_source = "unavailable"
        state = chain_status = "unknown"
    if receipt_status == 0:
        state = "reverted"
    elif receipt_status == 1:
        state = "delivered" if state == "delivered" else "settled"
    # A delivered journal checkpoint is useful during RPC outages; it is not
    # newly asserted chain confirmation when no receipt can be fetched.
    created = [_quantity(entry.get("created_at")) for entry in entries]
    created = [value for value in created if value is not None]
    return {"purchase_id": tx_hash, "policy_id": policy_id,
            "transaction_hash": tx_hash, "payer_address": payer,
            "payment_amount_wei": str(amount) if amount is not None else None,
            "payment_amount_eth": _eth(amount), "amount_source": amount_source,
            "state": state, "chain_status": chain_status,
            "created_at": _timestamp(min(created)) if created else None,
            "block_number": block, "receipt_status": receipt_status,
            "gas_fee": fee}


def _summary(rows, scope):
    successful = [row for row in rows if row["receipt_status"] == 1]
    known = [_quantity(row.get("payment_amount_wei")) for row in successful]
    complete = all(value is not None for value in known)
    known_total = sum(value for value in known if value is not None)
    total = known_total if complete else None
    return {"rows": rows,
            "gas_fees": summarize_fees([{**row, "status": row["receipt_status"]} for row in rows]),
            "purchase_total_wei": str(total) if total is not None else None,
            "purchase_total_eth": _eth(total),
            "known_purchase_total_wei": str(known_total),
            "known_purchase_total_eth": _eth(known_total),
            "purchase_total_complete": complete,
            "confirmed_purchase_count": len(successful),
            "unverified_transaction_count": sum(row["receipt_status"] is None for row in rows),
            "transaction_count": len(rows), "currency": "test ETH", "timezone": "UTC",
            "scope": scope}


def build_history(web3, journal, *, refresh_receipts=True):
    """Project one Agent's purchases; no Principal setup fees or wallet scan.

    Receipt refresh is read-only. An unavailable node leaves locally recorded
    state visible and explicitly marks ``chain_status=unavailable``. Unknown
    components never become zero. Purchase totals include confirmed successes;
    gas totals also include failed transactions and expose incompleteness.
    """
    if not isinstance(journal, Mapping) or not isinstance(journal.get("entries"), list):
        raise ValueError("Invalid purchase journal")
    unique = defaultdict(list)
    for entry in journal["entries"]:
        if not isinstance(entry, Mapping):
            continue
        identity = _hash(entry.get("transaction_hash"))
        if identity is not None:
            unique[identity].append(entry)
    rows = [_row(web3, journal, identity, entries, refresh_receipts)
            for identity, entries in unique.items()]
    rows.sort(key=lambda row: (row["created_at"] or "", row["transaction_hash"]), reverse=True)
    return _summary(rows, "This Agent journal only; confirmed API purchase amounts and transaction gas; excludes Principal deployment, grant, revoke and refund fees.")


def filter_history(history, *, state=None, policy_id=None, search=None):
    """Filter public rows and recompute the totals for the selected records."""
    if state and state not in _STATES:
        raise ValueError("Unknown purchase state")
    policy = str(policy_id).casefold() if policy_id else None
    query = str(search).strip().casefold() if search else None
    rows = [row for row in history["rows"]
            if (not state or row["state"] == state)
            and (not policy or (row.get("policy_id") or "").casefold() == policy)
            and (not query or any(query in str(row.get(field) or "").casefold()
                                 for field in ("policy_id", "transaction_hash", "payer_address", "state")))]
    return _summary(rows, history.get("scope", "Filtered Agent purchase journal"))


def _csv_cell(value):
    if value is None:
        return ""
    text = str(value)
    # Spreadsheet formulas can hide behind whitespace or a leading BOM.
    if text.lstrip(" \t\r\n\ufeff").startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text


def export_csv(history):
    """UTF-8 CSV text, exact decimal strings, public fields only.

    The route may add a UTF-8 BOM for Excel. Import Wei columns as Text to keep
    all digits: Excel's numeric cell format has a 15-digit precision limit.
    """
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\r\n")
    writer.writerow(["created_at_utc", "policy_id", "transaction_hash", "payer_address",
                     "state", "chain_status", "receipt_status", "block_number",
                     "payment_amount_eth", "payment_amount_wei", "gas_fee_eth", "gas_fee_wei",
                     "gas_fee_complete", "execution_fee_wei", "l1_data_fee_wei", "operator_fee_wei"])
    for row in history["rows"]:
        fee = row.get("gas_fee") or {}
        writer.writerow([_csv_cell(value) for value in (
            row.get("created_at"), row.get("policy_id"), row.get("transaction_hash"),
            row.get("payer_address"), row.get("state"), row.get("chain_status"),
            row.get("receipt_status"), row.get("block_number"), row.get("payment_amount_eth"),
            row.get("payment_amount_wei"), fee.get("total_fee_eth"), fee.get("total_fee_wei"),
            fee.get("complete") is True, *(fee.get(key) for key in _COMPONENTS))])
    return stream.getvalue()
