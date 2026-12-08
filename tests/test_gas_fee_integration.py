"""Actual local-EVM fee reporting and recovery accounting. Author: MU JIAN."""
from types import SimpleNamespace

import httpx

from eth_account import Account
from fastapi.testclient import TestClient
import pytest
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract, policy_state
from agentpay.feedback_lab import run_scenario
from agentpay.flow_journal import FlowJournal, FlowPending
from agentpay.gas_fees import summarize_fees
from agentpay.policy_lab import run_policy_scenario


def _partial_fee(complete):
    return {**complete, "l1_data_fee_wei": None, "total_fee_wei": None,
            "total_fee_eth": None, "complete": False, "missing_components": ["l1_data_fee_wei"]}


def test_settled_purchase_with_unavailable_delivery_still_exports_its_fee(payment_setup, tmp_path, monkeypatch):
    p = payment_setup
    journal = FlowJournal(tmp_path / "incomplete-flow", p.web3, p.contract,
                          p.principal, p.account, p.config, local=True)

    def unavailable(proof):
        raise httpx.ReadError("Controlled first-delivery failure")

    monkeypatch.setattr(p.agent, "submit", unavailable)
    with journal.locked():
        with pytest.raises(FlowPending):
            journal.purchase("paid-but-not-delivered", p.agent, p.policy)
        rows = journal.public_transactions()
    assert len(rows) == 1 and rows[0]["gas_fee"]["complete"]
    receipt = p.web3.eth.get_transaction_receipt(rows[0]["transaction_hash"])
    assert receipt["status"] == 1
    assert int(summarize_fees(rows)["total_fee_wei"]) == receipt["gasUsed"] * receipt["effectiveGasPrice"]


def test_incomplete_reverted_fee_is_refreshed_read_only_on_later_recovery(payment_setup, monkeypatch):
    from agentpay import chain_client
    p = payment_setup
    resume = p.agent._resume_entry

    def pause(*args):
        raise RuntimeError("prepared-only")

    monkeypatch.setattr(p.agent, "_resume_entry", pause)
    with pytest.raises(RuntimeError, match="prepared-only"):
        p.agent.pay(p.policy)
    monkeypatch.setattr(p.agent, "_resume_entry", resume)
    p.web3.eth.wait_for_transaction_receipt(
        p.contract.functions.revoke(p.policy).transact({"from": p.principal.address}))
    calculate = chain_client.transaction_fee
    monkeypatch.setattr(chain_client, "transaction_fee", lambda w, r: _partial_fee(calculate(w, r)))
    first = p.agent.resume(p.policy)
    assert first["status"] == 409 and not first["gas_fee"]["complete"]
    balance, nonce = p.web3.eth.get_balance(p.account.address), p.web3.eth.get_transaction_count(p.account.address)
    monkeypatch.setattr(chain_client, "transaction_fee", calculate)
    recovered = p.agent.resume(p.policy)
    assert recovered["status"] == 409 and recovered["gas_fee"]["complete"]
    assert recovered["transaction_hash"] == first["transaction_hash"]
    assert p.web3.eth.get_balance(p.account.address) == balance
    assert p.web3.eth.get_transaction_count(p.account.address) == nonce


def test_api_refreshes_incomplete_fee_metadata_without_changing_purchased_data(payment_setup, monkeypatch):
    from agentpay import chain_api
    p = payment_setup
    calculate = chain_api.transaction_fee
    monkeypatch.setattr(chain_api, "transaction_fee", lambda w, r: _partial_fee(calculate(w, r)))
    first = p.agent.pay(p.policy)
    assert first["status"] == 200 and not first["body"]["receipt"]["gas_fee"]["complete"]
    balance, nonce = p.web3.eth.get_balance(p.account.address), p.web3.eth.get_transaction_count(p.account.address)
    monkeypatch.setattr(chain_api, "transaction_fee", calculate)
    recovered = p.agent.resume(p.policy)
    assert recovered["body"]["receipt"]["gas_fee"]["complete"]
    assert recovered["transaction_hash"] == first["transaction_hash"]
    assert recovered["body"]["data"] == first["body"]["data"]
    original_fields = {k: v for k, v in first["body"]["receipt"].items() if k != "gas_fee"}
    assert {k: v for k, v in recovered["body"]["receipt"].items() if k != "gas_fee"} == original_fields
    monkeypatch.setattr(chain_api, "transaction_fee", lambda *a: pytest.fail("Complete cached fee was unnecessarily queried"))
    assert p.agent.resume(p.policy)["body"]["receipt"] == recovered["body"]["receipt"]
    assert p.web3.eth.get_balance(p.account.address) == balance
    assert p.web3.eth.get_transaction_count(p.account.address) == nonce


def test_fee_lookup_time_is_excluded_from_main_flow_revocation_measurement(payment_setup, tmp_path, monkeypatch):
    from agentpay import flow_journal
    from scripts import demo_chain

    p = payment_setup
    clock = [0.0]
    original = flow_journal.transaction_fee

    def slow_fee_lookup(web3, receipt):
        clock[0] += 10.0
        return original(web3, receipt)

    monkeypatch.setattr(flow_journal, "transaction_fee", slow_fee_lookup)
    monkeypatch.setattr(demo_chain.time, "perf_counter", lambda: clock[0])
    result = demo_chain.run_flow(p.web3, p.contract, p.principal, p.account,
        p.config, tmp_path / "measurement", local=True)
    assert result["passed"]
    assert clock[0] > 0  # Other steps did exercise the slow fee lookup.
    assert result["revocation_wait_for_inclusion_ms"] == 0.0
    assert result["gas_fees"]["complete"]


@pytest.fixture
def payment_setup(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    keys = web3.provider.ethereum_tester.backend.account_keys
    principal, account = (Account.from_key(keys[i].to_bytes()) for i in (0, 1))
    recipient = web3.eth.accounts[2]
    contract = deploy_contract(web3, principal.address)
    price = 10**12
    policy = web3.to_hex(web3.keccak(text="gas-fee-integration"))
    now = web3.eth.get_block("latest")["timestamp"]
    grant = contract.functions.grant(policy, account.address, recipient, price,
        now - 1, now + 3600, RESOURCE_HASH).transact({"from": principal.address, "value": 3 * price})
    web3.eth.wait_for_transaction_receipt(grant)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": account.address, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    app = create_chain_app(web3, contract.address, principal.address, recipient,
        tmp_path / "gateway", price_wei=price, confirmations=1, allow_local_evm=True)
    with TestClient(app) as client:
        agent = ChainPaymentAgent(web3, config, account.key, client=client,
            allow_local_evm=True, journal_path=tmp_path / "agent/payments.json")
        yield SimpleNamespace(web3=web3, principal=principal, account=account,
            recipient=recipient, contract=contract, policy=policy, price=price,
            config=config, agent=agent, client=client)


def test_paid_result_fee_matches_sender_balance_and_recovery_counts_once(payment_setup):
    p = payment_setup
    before = p.web3.eth.get_balance(p.account.address)
    merchant = p.web3.eth.get_balance(p.recipient)
    paid = p.agent.pay(p.policy)
    assert paid["status"] == 200
    receipt = p.web3.eth.get_transaction_receipt(paid["transaction_hash"])
    fee = paid["gas_fee"]
    expected = receipt["gasUsed"] * receipt["effectiveGasPrice"]
    assert fee["complete"] and int(fee["total_fee_wei"]) == expected > 0
    assert fee["payer_address"] == p.account.address
    assert before - p.web3.eth.get_balance(p.account.address) == expected
    assert p.web3.eth.get_balance(p.recipient) - merchant == p.price
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    assert paid["body"]["receipt"]["gas_fee"] == fee
    nonce = p.web3.eth.get_transaction_count(p.account.address)
    balance = p.web3.eth.get_balance(p.account.address)
    recovered = p.agent.resume(p.policy)
    assert recovered["gas_fee"] == fee
    assert recovered["body"]["receipt"] == paid["body"]["receipt"]
    summary = summarize_fees([paid, recovered])
    assert summary["transaction_count"] == 1
    assert int(summary["total_fee_wei"]) == expected
    assert p.web3.eth.get_balance(p.account.address) == balance
    assert p.web3.eth.get_transaction_count(p.account.address) == nonce


def test_reverted_payment_reports_real_fee_and_recovery_does_not_charge_again(payment_setup, monkeypatch):
    p = payment_setup
    original = p.agent._resume_entry

    def stop_after_signing(*args):
        raise RuntimeError("prepared-only")

    monkeypatch.setattr(p.agent, "_resume_entry", stop_after_signing)
    with pytest.raises(RuntimeError, match="prepared-only"):
        p.agent.pay(p.policy)
    monkeypatch.setattr(p.agent, "_resume_entry", original)
    revoked = p.contract.functions.revoke(p.policy).transact({"from": p.principal.address})
    p.web3.eth.wait_for_transaction_receipt(revoked)
    before = p.web3.eth.get_balance(p.account.address)
    merchant = p.web3.eth.get_balance(p.recipient)
    rejected = p.agent.resume(p.policy)
    assert rejected["status"] == 409
    receipt = p.web3.eth.get_transaction_receipt(rejected["transaction_hash"])
    expected = receipt["gasUsed"] * receipt["effectiveGasPrice"]
    assert receipt["status"] == 0 and expected > 0
    assert rejected["gas_fee"]["complete"]
    assert int(rejected["gas_fee"]["total_fee_wei"]) == expected
    assert before - p.web3.eth.get_balance(p.account.address) == expected
    assert p.web3.eth.get_balance(p.recipient) == merchant
    assert policy_state(p.contract, p.policy)["spent"] == 0
    again = p.agent.resume(p.policy)
    summary = summarize_fees([{**rejected, "status": 0}, {**again, "status": 0}])
    assert again["gas_fee"] == rejected["gas_fee"]
    assert summary["transaction_count"] == summary["reverted_transaction_count"] == 1
    assert int(summary["total_fee_wei"]) == expected
    assert before - p.web3.eth.get_balance(p.account.address) == expected


def test_pre_payment_denial_has_no_new_fee(payment_setup):
    p = payment_setup
    revoked = p.contract.functions.revoke(p.policy).transact({"from": p.principal.address})
    p.web3.eth.wait_for_transaction_receipt(revoked)
    balance = p.web3.eth.get_balance(p.account.address)
    nonce = p.web3.eth.get_transaction_count(p.account.address)
    denied = p.agent.pay(p.policy)
    assert denied["status"] == 403 and denied["transaction_hash"] is None
    assert denied["gas_fee"] is None
    assert p.web3.eth.get_balance(p.account.address) == balance
    assert p.web3.eth.get_transaction_count(p.account.address) == nonce
    # No transaction is not represented as a zero-priced mined transaction.
    assert summarize_fees([])["total_fee_wei"] == "0"


@pytest.mark.parametrize("scenario", ["payment_first", "revocation_first", "budget_limit",
                                      "per_payment_limit", "expired_policy"])
def test_each_lab_receipt_has_fee_and_summary_includes_all_roles(tmp_path, scenario):
    report = (run_scenario(scenario, runtime_parent=tmp_path) if scenario.endswith("first")
              else run_policy_scenario(scenario, runtime_parent=tmp_path))
    assert report["passed"]
    rows = report["transactions"]
    fees = [row["gas_fee"] for row in rows]
    assert all(fee["complete"] and fee["network"] == "local-evm" for fee in fees)
    assert all(int(fee["execution_fee_wei"]) == row["gas_used"] * int(fee["effective_gas_price_wei"])
               for row, fee in zip(rows, fees))
    total = sum(int(fee["total_fee_wei"]) for fee in fees)
    summary = report["gas_fees"]
    assert summary["transaction_count"] == len(rows)
    assert summary["complete"] and int(summary["total_fee_wei"]) == total
    assert sum(int(payer["total_fee_wei"]) for payer in summary["by_payer"]) == total
    if scenario == "revocation_first":
        reverted = [row for row in rows if row["status"] == 0]
        assert len(reverted) == summary["reverted_transaction_count"] == 1
        assert int(reverted[0]["gas_fee"]["total_fee_wei"]) > 0
    if scenario in {"per_payment_limit", "expired_policy"}:
        assert {row["name"] for row in rows} == {"deploy", "grant"}
        assert report["outcome"]["denied_spend_broadcasts"] == 0


def test_old_flow_action_receipt_backfills_fee_without_a_new_transaction(payment_setup, tmp_path):
    p = payment_setup
    journal = FlowJournal(tmp_path / "flow", p.web3, p.contract, p.principal,
        p.account, p.config, local=True)
    with journal.locked():
        call = p.contract.functions.revoke(p.policy)
        receipt = journal.execute("revoke", p.principal, call)
        journal.state["actions"]["revoke"]["receipt"].pop("gas_fee")
        journal.save()
        nonce = p.web3.eth.get_transaction_count(p.principal.address)
        resumed = journal.execute("revoke", p.principal, call)
        assert resumed["transactionHash"] == receipt["transactionHash"]
        assert p.web3.eth.get_transaction_count(p.principal.address) == nonce
        assert journal.public_transactions()[0]["gas_fee"]["complete"]
