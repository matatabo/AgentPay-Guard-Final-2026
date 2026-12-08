"""Restart the real-HTTP/EVM demo without new spend. Author: MU JIAN.

Last modified by: MU JIAN.
"""
import json
from types import SimpleNamespace

from eth_account import Account
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.evm import deploy_contract_receipt, policy_state
from agentpay.flow_journal import FlowJournal, FlowPending
from scripts.demo_chain import merchant_balance_observation, run_flow


@pytest.fixture
def demo(tmp_path):
    w3 = Web3(EthereumTesterProvider())
    keys = w3.provider.ethereum_tester.backend.account_keys
    principal, agent = (Account.from_key(keys[i].to_bytes()) for i in (0, 1))
    contract, _ = deploy_contract_receipt(w3, principal.address)
    config = {"chain_id": w3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": agent.address, "recipient": w3.eth.accounts[2],
        "price_wei": "1000000000000", "confirmations": 1}
    return SimpleNamespace(w3=w3, principal=principal, agent=agent, contract=contract,
                           config=config, directory=tmp_path / "demo")


def execute(p, progress=None):
    return run_flow(p.w3, p.contract, p.principal, p.agent, p.config, p.directory,
                    local=True, progress=progress)


def assert_single_flow(p, result):
    assert result["passed"] and len(result["transactions"]) == 8
    assert p.w3.eth.get_transaction_count(p.principal.address) == 4  # deployment, two grants, revoke
    assert p.w3.eth.get_transaction_count(p.agent.address) == 5  # three paid calls, two intentional reverts
    assert result["roles_share_process"] is True
    assert result["demo_orchestrator_holds_role_keys"] is True
    assert result["gateway_component_has_signing_key"] is False


def test_repeated_completed_demo_creates_no_additional_transactions(demo):
    first = execute(demo)
    block_number = demo.w3.eth.block_number
    second = execute(demo)
    assert_single_flow(demo, second)
    assert demo.w3.eth.block_number == block_number
    assert second["budget_policy_id"] == first["budget_policy_id"]
    assert second["revocation_policy_id"] == first["revocation_policy_id"]


def test_crash_after_grant_keeps_policy_and_transaction_evidence(demo, monkeypatch):
    p = demo
    original = FlowJournal.purchase
    monkeypatch.setattr(FlowJournal, "purchase", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("exit")))
    progress = {}
    with pytest.raises(RuntimeError, match="exit"):
        execute(p, progress)
    assert len(progress["transactions"]) == 1
    original_policy = progress["budget_policy_id"]
    original_hash = progress["transactions"][0]["transaction_hash"]
    assert policy_state(p.contract, original_policy)["cap"] == 2 * 10**12
    monkeypatch.setattr(FlowJournal, "purchase", original)
    result = execute(p)
    assert_single_flow(p, result)
    assert result["budget_policy_id"] == original_policy
    assert result["transactions"][0]["transaction_hash"] == original_hash


def test_crash_after_paid_delivery_recovers_it_instead_of_buying_again(demo, monkeypatch):
    p = demo
    save = FlowJournal.save
    failed = {"once": False}
    def crash_before_stage_commit(self):
        entry = self.state["purchases"].get("first-paid-call", {})
        if entry.get("status") == "done" and not failed["once"]:
            failed["once"] = True
            raise RuntimeError("Exit after delivery, before completed-step checkpoint")
        return save(self)
    monkeypatch.setattr(FlowJournal, "save", crash_before_stage_commit)
    with pytest.raises(RuntimeError, match="Exit after delivery"):
        execute(p)
    monkeypatch.setattr(FlowJournal, "save", save)
    result = execute(p)
    assert_single_flow(p, result)
    assert [c for c in result["checks"] if "Only the three" in c["name"]][0]["merchant_delta_wei"] == "3000000000000"


def test_grant_broadcast_response_loss_recovers_same_transaction(demo, monkeypatch):
    p = demo
    send = p.w3.eth.send_raw_transaction
    def lost(raw):
        send(raw)
        raise TimeoutError("Sequencer accepted the grant but its response was lost")
    monkeypatch.setattr(p.w3.eth, "send_raw_transaction", lost)
    progress = {}
    with pytest.raises(FlowPending):
        execute(p, progress)
    assert len(progress["transactions"]) == 1
    assert progress["transactions"][0]["checkpoint_status"] == "signed"
    saved_hash = progress["transactions"][0]["transaction_hash"]
    monkeypatch.setattr(p.w3.eth, "send_raw_transaction", send)
    result = execute(p)
    assert_single_flow(p, result)
    assert result["transactions"][0]["transaction_hash"] == saved_hash


def unrelated_merchant_receipt(p, amount=12345):
    recipient = p.config["recipient"]
    transaction = p.w3.eth.send_transaction({"from": p.w3.eth.accounts[3], "to": recipient, "value": amount})
    assert p.w3.eth.wait_for_transaction_receipt(transaction)["status"] == 1
    return p.w3.eth.get_balance(recipient)


def test_completed_demo_recovers_historical_observation_after_unrelated_receipt(demo):
    p = demo
    first = execute(p)
    first_observation = first["merchant_balance_observation"]
    assert first_observation["reused_saved_observation"] is False
    assert first_observation["block_number"] == first["transactions"][-1]["block_number"]
    assert first_observation["delta_wei"] == "3000000000000"
    current_balance = unrelated_merchant_receipt(p)
    current_block = p.w3.eth.block_number

    recovered = execute(p)
    assert_single_flow(p, recovered)
    assert len(recovered["checks"]) == 5 and all(check["passed"] for check in recovered["checks"])
    assert p.w3.eth.block_number == current_block
    assert p.w3.eth.get_balance(p.config["recipient"]) == current_balance
    observation = recovered["merchant_balance_observation"]
    assert observation["reused_saved_observation"] is True
    assert observation["block_number"] < current_block
    assert observation["block_hash"] == first_observation["block_hash"]
    assert observation["observed_at_utc"] == first_observation["observed_at_utc"]
    assert int(observation["balance_at_block_wei"]) == current_balance - 12345
    assert "not the current or latest balance" in observation["scope"]
    assert recovered["transactions"] == first["transactions"]


def test_crash_before_balance_snapshot_save_recovers_fixed_block_after_later_receipt(demo, monkeypatch):
    p = demo
    save = FlowJournal.save

    def crash_before_balance_snapshot(self):
        if "merchant_balance_observation" in self.state["values"]:
            raise RuntimeError("Exit before merchant balance observation reached disk")
        return save(self)

    monkeypatch.setattr(FlowJournal, "save", crash_before_balance_snapshot)
    progress = {}
    with pytest.raises(RuntimeError, match="observation reached disk"):
        execute(p, progress)
    saved = json.loads((p.directory / "run-state.json").read_text())
    assert "merchant_balance_observation" not in saved["values"]
    assert len(progress["transactions"]) == 8
    cutoff = progress["transactions"][-1]
    current_balance = unrelated_merchant_receipt(p)
    current_block = p.w3.eth.block_number
    monkeypatch.setattr(FlowJournal, "save", save)

    recovered = execute(p)
    assert_single_flow(p, recovered)
    assert len(recovered["checks"]) == 5 and all(check["passed"] for check in recovered["checks"])
    assert p.w3.eth.block_number == current_block
    assert p.w3.eth.get_balance(p.config["recipient"]) == current_balance
    observation = recovered["merchant_balance_observation"]
    assert observation["reused_saved_observation"] is False
    assert observation["block_number"] == cutoff["block_number"] < current_block
    assert observation["block_hash"] == cutoff["block_hash"]
    assert observation["delta_wei"] == "3000000000000"
    assert int(observation["balance_at_block_wei"]) == current_balance - 12345
    assert [item["transaction_hash"] for item in recovered["transactions"]] == [
        item["transaction_hash"] for item in progress["transactions"]]


def test_saved_balance_observation_rejects_noncanonical_cutoff(demo, monkeypatch):
    p = demo
    completed = execute(p)
    cutoff = completed["merchant_balance_observation"]["block_number"]
    final = p.w3.eth.get_transaction_receipt(completed["transactions"][-1]["transaction_hash"])
    get_block = p.w3.eth.get_block

    def different_hash(identifier, *args, **kwargs):
        block = get_block(identifier, *args, **kwargs)
        return {**block, "hash": b"\xff" * 32} if identifier == cutoff else block

    journal = FlowJournal(p.directory, p.w3, p.contract, p.principal, p.agent, p.config, local=True)
    block_before = p.w3.eth.block_number
    with journal.locked():
        monkeypatch.setattr(p.w3.eth, "get_block", different_hash)
        with pytest.raises(FlowPending, match="not in the canonical block"):
            merchant_balance_observation(p.w3, p.config["recipient"], journal, final)
    assert p.w3.eth.block_number == block_before
    assert_single_flow(p, completed)


def test_unrelated_receipt_before_run_cutoff_still_fails_real_balance_check(demo, monkeypatch):
    p = demo
    purchase = FlowJournal.purchase

    def purchase_and_extra_receipt(self, name, *args, **kwargs):
        result = purchase(self, name, *args, **kwargs)
        if name == "payment-before-revocation":
            unrelated_merchant_receipt(p)
        return result

    monkeypatch.setattr(FlowJournal, "purchase", purchase_and_extra_receipt)
    result = execute(p)
    assert result["passed"] is False
    assert all(check["passed"] for check in result["checks"][:-1])
    assert result["checks"][-1]["passed"] is False
    assert result["merchant_balance_observation"]["delta_wei"] == str(3 * 10**12 + 12345)
    assert p.w3.eth.get_transaction_count(p.principal.address) == 4
    assert p.w3.eth.get_transaction_count(p.agent.address) == 5
