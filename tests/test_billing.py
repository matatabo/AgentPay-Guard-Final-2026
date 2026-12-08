"""Read-only journal billing, deduplication, privacy and CSV. Author: MU JIAN."""
from copy import deepcopy
import csv
import io
import json
from types import SimpleNamespace

import pytest
from web3 import EthereumTesterProvider, Web3
from web3.exceptions import TransactionNotFound

from agentpay.billing import build_history, export_csv, filter_history
from agentpay.chain_api import RESOURCE_HASH
from agentpay.evm import deploy_contract
from agentpay.gas_fees import transaction_fee


@pytest.fixture
def purchase():
    web3 = Web3(EthereumTesterProvider())
    principal, agent, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    policy = web3.to_hex(web3.keccak(text="billing-history"))
    now = web3.eth.get_block("latest")["timestamp"]
    price = 1000000000000000001
    web3.eth.wait_for_transaction_receipt(contract.functions.grant(
        policy, agent, recipient, price, now - 1, now + 3600,
        RESOURCE_HASH).transact({"from": principal, "value": price * 3}))
    tx_hash = web3.to_hex(contract.functions.spend(
        policy, price, web3.keccak(text="first")).transact({"from": agent}))
    receipt = web3.eth.get_transaction_receipt(tx_hash)
    journal = {"chain_id": web3.eth.chain_id, "agent": agent, "contract": contract.address,
               "entries": [{"policy_id": policy, "transaction_hash": tx_hash,
                            "state": "delivered", "created_at": 1796640000,
                            "raw_transaction": "PRIVATE RAW BYTES",
                            "proof": {"signature": "PRIVATE SIGNATURE"},
                            "gas_fee": transaction_fee(web3, receipt)}]}
    return SimpleNamespace(web3=web3, principal=principal, agent=agent, recipient=recipient,
                           contract=contract, policy=policy, price=price,
                           tx_hash=tx_hash, receipt=receipt, journal=journal)


def test_history_decodes_old_journal_amount_from_canonical_spend_without_writes(purchase, monkeypatch):
    p = purchase
    before = deepcopy(p.journal)
    nonce, balance = p.web3.eth.get_transaction_count(p.agent), p.web3.eth.get_balance(p.agent)
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", lambda *args: pytest.fail("History broadcast"))
    history = build_history(p.web3, p.journal)
    row = history["rows"][0]
    assert row["payment_amount_wei"] == str(p.price)
    assert row["amount_source"] == "transaction.input"
    assert row["state"] == "delivered" and row["receipt_status"] == 1
    assert row["chain_status"] == "confirmed"
    assert row["created_at"] == "2026-12-07T10:40:00+00:00"
    assert history["purchase_total_wei"] == str(p.price)
    assert int(history["gas_fees"]["total_fee_wei"]) == p.receipt["gasUsed"] * p.receipt["effectiveGasPrice"]
    assert p.journal == before
    assert p.web3.eth.get_transaction_count(p.agent) == nonce
    assert p.web3.eth.get_balance(p.agent) == balance


def test_recovery_duplicate_is_one_purchase_and_one_fee(purchase):
    p = purchase
    duplicate = deepcopy(p.journal["entries"][0])
    duplicate["transaction_hash"] = "0X" + p.tx_hash[2:].upper()
    duplicate["state"] = "settled"
    p.journal["entries"].append(duplicate)
    history = build_history(p.web3, p.journal)
    assert len(history["rows"]) == history["gas_fees"]["transaction_count"] == 1
    assert history["purchase_total_wei"] == str(p.price)
    assert history["rows"][0]["state"] == "delivered"


def test_failed_transaction_charges_gas_but_no_purchase(purchase):
    p = purchase
    tx_hash = p.web3.to_hex(p.contract.functions.spend(
        p.policy, p.price * 2, p.web3.keccak(text="revert")).transact({"from": p.agent, "gas": 200000}))
    receipt = p.web3.eth.get_transaction_receipt(tx_hash)
    assert receipt["status"] == 0
    p.journal["entries"] = [{"policy_id": p.policy, "transaction_hash": tx_hash,
                              "state": "broadcast", "created_at": 1796640001}]
    history = build_history(p.web3, p.journal)
    assert history["rows"][0]["state"] == "reverted"
    assert history["purchase_total_wei"] == "0"
    assert history["confirmed_purchase_count"] == 0
    assert history["gas_fees"]["reverted_transaction_count"] == 1
    assert int(history["gas_fees"]["total_fee_wei"]) > 0


def test_unavailable_rpc_preserves_journal_state_and_marks_uncertainty(purchase):
    p = purchase
    def unavailable(*args):
        raise OSError("private endpoint credential must not leak")
    rpc = SimpleNamespace(eth=SimpleNamespace(get_transaction_receipt=unavailable,
                                              get_transaction=unavailable))
    history = build_history(rpc, p.journal)
    row = history["rows"][0]
    assert row["state"] == "delivered" and row["chain_status"] == "unavailable"
    assert row["receipt_status"] is None
    assert history["unverified_transaction_count"] == 1
    assert "private endpoint" not in json.dumps(history)
    # Neither a delivered checkpoint nor known gas metadata invents a verified amount.
    assert row["payment_amount_wei"] is None


def test_recorded_confirmation_and_amount_work_offline(purchase):
    p = purchase
    p.journal["entries"][0].update(amount_wei=str(p.price), receipt_status=1, block_number=3)
    rpc = SimpleNamespace()  # Any chain read would fail this test.
    history = build_history(rpc, p.journal, refresh_receipts=False)
    assert history["purchase_total_wei"] == str(p.price)
    assert history["rows"][0]["chain_status"] == "confirmed"


@pytest.mark.parametrize("checkpoint", ["settled", "delivered", "reverted"])
def test_disappeared_receipt_does_not_keep_cached_charge(purchase, checkpoint):
    p = purchase
    p.journal["entries"][0].update(amount_wei=str(p.price), receipt_status=1, state=checkpoint)
    def missing(*args):
        raise TransactionNotFound("not found")
    rpc = SimpleNamespace(eth=SimpleNamespace(get_transaction_receipt=missing, get_transaction=missing))
    history = build_history(rpc, p.journal)
    assert history["rows"][0]["receipt_status"] is None
    assert history["rows"][0]["gas_fee"] is None
    assert history["rows"][0]["state"] == "unknown"
    assert history["purchase_total_wei"] == "0"
    assert history["gas_fees"]["total_fee_wei"] is None


@pytest.mark.parametrize("checkpoint", ["prepared", "broadcast"])
def test_absent_receipt_keeps_unconfirmed_checkpoint(purchase, checkpoint):
    p = purchase
    p.journal["entries"][0].update(state=checkpoint)
    def missing(*args):
        raise TransactionNotFound("not found")
    rpc = SimpleNamespace(eth=SimpleNamespace(get_transaction_receipt=missing, get_transaction=missing))
    row = build_history(rpc, p.journal)["rows"][0]
    assert row["state"] == checkpoint and row["chain_status"] == "unknown"


@pytest.mark.parametrize("foreign_field", ["receipt", "transaction", "both"])
def test_foreign_sender_is_not_attributed_to_agent(purchase, foreign_field):
    p = purchase
    receipt = dict(p.receipt)
    transaction = dict(p.web3.eth.get_transaction(p.tx_hash))
    if foreign_field in {"receipt", "both"}:
        receipt["from"] = p.principal
    if foreign_field in {"transaction", "both"}:
        transaction["from"] = p.principal
    p.journal["entries"][0].update(amount_wei=str(p.price), receipt_status=1)
    # Preserve real contract decoding so this also exercises the old-journal
    # path in which the transaction calldata otherwise matches this policy.
    class ReadOnlyEth:
        chain_id = p.web3.eth.chain_id
        get_transaction_receipt = staticmethod(lambda *args: receipt)
        get_transaction = staticmethod(lambda *args: transaction)
        contract = p.web3.eth.contract
    rpc = SimpleNamespace(eth=ReadOnlyEth(), provider=p.web3.provider)
    history = build_history(rpc, p.journal)
    row = history["rows"][0]
    assert row["state"] == row["chain_status"] == "unknown"
    assert row["receipt_status"] is row["payment_amount_wei"] is row["gas_fee"] is None
    assert history["confirmed_purchase_count"] == 0
    assert history["purchase_total_wei"] == "0"
    assert history["gas_fees"]["total_fee_wei"] is None


def test_partial_fees_and_missing_amount_do_not_become_zero(purchase):
    p = purchase
    entry = p.journal["entries"][0]
    entry.update(receipt_status=1)
    entry["gas_fee"].update(l1_data_fee_wei=None, total_fee_wei=None, complete=False)
    history = build_history(None, p.journal, refresh_receipts=False)
    assert history["purchase_total_wei"] is None
    assert history["known_purchase_total_wei"] == "0"
    assert not history["purchase_total_complete"]
    assert history["gas_fees"]["total_fee_wei"] is None
    assert int(history["gas_fees"]["known_fee_wei"]) > 0


def test_unknown_pending_transaction_has_no_fake_fee(purchase):
    p = purchase
    p.journal["entries"] = [{"policy_id": p.policy, "transaction_hash": "0x" + "ff" * 32,
                              "state": "prepared", "amount_wei": str(p.price)}]
    history = build_history(p.web3, p.journal)
    row = history["rows"][0]
    assert row["chain_status"] == "unknown" and row["gas_fee"] is None
    assert history["gas_fees"]["total_fee_wei"] is None
    assert history["purchase_total_wei"] == "0"


def test_nested_private_journal_fields_never_export(purchase):
    p = purchase
    entry = p.journal["entries"][0]
    entry["gas_fee"]["raw_transaction"] = "PRIVATE NESTED RAW"
    entry["gas_fee"]["fee_sources"]["signature"] = "PRIVATE NESTED SIGNATURE"
    entry["gas_fee"]["arbitrary"] = {"proof": "PRIVATE PROOF"}
    history = build_history(p.web3, p.journal, refresh_receipts=False)
    exported = json.dumps(history) + export_csv(history)
    assert "PRIVATE" not in exported and "raw_transaction" not in exported and "signature" not in exported


def test_filters_recompute_purchase_and_fee_totals(purchase):
    p = purchase
    history = build_history(p.web3, p.journal)
    assert filter_history(history, state="delivered")["transaction_count"] == 1
    assert filter_history(history, policy_id=p.policy.upper())["transaction_count"] == 1
    assert filter_history(history, search=p.tx_hash[5:17].upper())["transaction_count"] == 1
    empty = filter_history(history, state="reverted")
    assert empty["purchase_total_wei"] == empty["gas_fees"]["total_fee_wei"] == "0"
    with pytest.raises(ValueError, match="state"):
        filter_history(history, state="invalid")


def test_csv_preserves_all_wei_digits_and_unknowns(purchase):
    p = purchase
    history = build_history(p.web3, p.journal)
    rows = list(csv.DictReader(io.StringIO(export_csv(history))))
    assert rows[0]["payment_amount_wei"] == "1000000000000000001"
    assert rows[0]["payment_amount_eth"] == "1.000000000000000001"
    assert rows[0]["created_at_utc"].endswith("+00:00")
    assert "raw_transaction" not in rows[0]
    history["rows"][0]["gas_fee"] = None
    assert list(csv.DictReader(io.StringIO(export_csv(history))))[0]["gas_fee_wei"] == ""


@pytest.mark.parametrize("payload", ["=1+1", "+SUM(1,2)", "-2+3", "@evil", "  =HYPERLINK()",
                                      "\tformula", "\n=1", "\r=2", "\ufeff@evil"])
def test_csv_neutralizes_formula_cells(payload):
    history = {"rows": [{"created_at": payload, "policy_id": payload, "gas_fee": None}]}
    row = next(csv.DictReader(io.StringIO(export_csv(history))))
    assert row["created_at_utc"] == "'" + payload
    assert row["policy_id"] == "'" + payload


def test_conflicting_duplicate_unverified_metadata_is_not_billed(purchase):
    p = purchase
    first = p.journal["entries"][0]
    first.update(amount_wei="1", receipt_status=1)
    duplicate = deepcopy(first)
    duplicate["amount_wei"] = "2"
    duplicate["gas_fee"]["execution_fee_wei"] = "1"
    p.journal["entries"].append(duplicate)
    history = build_history(None, p.journal, refresh_receipts=False)
    assert history["purchase_total_wei"] is None
    assert history["gas_fees"]["total_fee_wei"] is None
    assert history["rows"][0]["gas_fee"] is None


def test_invalid_transaction_hash_is_excluded(purchase):
    p = purchase
    p.journal["entries"].append({"transaction_hash": "not-a-hash", "raw_transaction": "PRIVATE"})
    assert build_history(p.web3, p.journal)["transaction_count"] == 1
