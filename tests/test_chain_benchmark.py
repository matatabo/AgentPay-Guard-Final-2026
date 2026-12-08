"""On-chain measurement semantics against real local bytecode. Author: MU JIAN."""
from eth_account import Account
from web3 import Web3, EthereumTesterProvider
import pytest

from agentpay.evm import deploy_contract
from scripts.benchmark_chain_revocation import run_samples, summarize
from agentpay.flow_journal import FlowJournal, FlowPending


def test_measurements_and_restart_do_not_repeat_grants_or_spend(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    keys = web3.provider.ethereum_tester.backend.account_keys
    principal, agent = (Account.from_key(keys[i].to_bytes()) for i in (0, 1))
    contract = deploy_contract(web3, principal.address)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": agent.address, "recipient": web3.eth.accounts[2],
        "price_wei": "1000000000000", "confirmations": 2}
    report = {"samples": []}
    run_samples(web3, contract, principal, agent, config, tmp_path, 2, local=True, report=report)
    assert report["passed"] and len(report["samples"]) == 2
    for sample in report["samples"]:
        assert sample["denial_stage"] == "quote" and sample["challenge_status"] == 403
        assert sample["old_challenge_check"] == "eth_call; no failed transaction broadcast"
        assert sample["old_challenge_valid_before"] and sample["old_challenge_call_rejected_after"]
        assert sample["confirmations_observed"] >= 2
        assert sample["remaining_before_revocation_wei"] == sample["price_wei"]
    before = (web3.eth.block_number, web3.eth.get_balance(config["recipient"]),
              web3.eth.get_transaction_count(principal.address), web3.eth.get_transaction_count(agent.address))
    resumed = {"samples": []}
    run_samples(web3, contract, principal, agent, config, tmp_path, 2, local=True, report=resumed)
    after = (web3.eth.block_number, web3.eth.get_balance(config["recipient"]),
             web3.eth.get_transaction_count(principal.address), web3.eth.get_transaction_count(agent.address))
    assert after == before and resumed["reused_sample_count"] == 2
    for saved, recovered in zip(report["samples"], resumed["samples"]):
        assert recovered["measured_at_utc"] == saved["measured_at_utc"]
        assert recovered["policy_id"] == saved["policy_id"]
        assert recovered["reused_saved_measurement"] is True


def test_incomplete_recovered_intervals_are_excluded_from_distribution():
    samples = [{"revoke_to_inclusion_ms": None, "additional_confirmation_wait_ms": None,
                "confirmed_to_rejected_quote_ms": 1.0},
               {"revoke_to_inclusion_ms": 8.0, "additional_confirmation_wait_ms": 2.0,
                "confirmed_to_rejected_quote_ms": 3.0}]
    result = summarize(samples)
    assert result["revoke_to_inclusion_ms"]["count"] == 1
    assert result["revoke_to_inclusion_ms"]["median_ms"] == 8.0
    assert result["confirmed_to_rejected_quote_ms"]["count"] == 2


def test_interrupted_sample_exports_known_hashes_and_resumes_without_new_spend(tmp_path, monkeypatch):
    web3 = Web3(EthereumTesterProvider())
    keys = web3.provider.ethereum_tester.backend.account_keys
    principal, agent = (Account.from_key(keys[i].to_bytes()) for i in (0, 1))
    contract = deploy_contract(web3, principal.address)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal.address, "agent": agent.address, "recipient": web3.eth.accounts[2],
        "price_wei": "1000000000000", "confirmations": 2}
    execute = FlowJournal.execute
    def interrupted(self, name, *args, **kwargs):
        receipt = execute(self, name, *args, **kwargs)
        if name == "benchmark-revoke":
            raise FlowPending("Response lost after revocation committed")
        return receipt
    monkeypatch.setattr(FlowJournal, "execute", interrupted)
    report = {"samples": []}
    with pytest.raises(FlowPending):
        run_samples(web3, contract, principal, agent, config, tmp_path, 1, local=True, report=report)
    assert len(report["incomplete_sample"]["transactions"]) == 3
    assert "raw_transaction" not in str(report)
    nonces = (web3.eth.get_transaction_count(principal.address), web3.eth.get_transaction_count(agent.address))
    monkeypatch.setattr(FlowJournal, "execute", execute)
    resumed = {"samples": []}
    run_samples(web3, contract, principal, agent, config, tmp_path, 1, local=True, report=resumed)
    assert resumed["passed"] and resumed["samples"][0]["revoke_to_inclusion_ms"] is None
    assert "revoke_to_inclusion_ms" not in resumed["summary"]
    assert (web3.eth.get_transaction_count(principal.address), web3.eth.get_transaction_count(agent.address)) == nonces
