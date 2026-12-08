"""Execute the actual Solidity bytecode in Py-EVM. Author: MU JIAN."""
from __future__ import annotations

import copy

import pytest
from eth_tester.exceptions import TransactionFailed
from web3 import Web3

from agentpay.evm import (contract_at, deploy_contract, load_artifact, policy_state,
                          verify_payment_receipt)


@pytest.fixture
def chain():
    w3 = Web3(Web3.EthereumTesterProvider())
    principal, agent, recipient, outsider = w3.eth.accounts[:4]
    contract = deploy_contract(w3, principal)
    return w3, contract, principal, agent, recipient, outsider


def grant(chain, *, policy="policy-1", cap=1000, per_payment=400, recipient=None,
          agent=None, valid_from=None, expires_at=None):
    w3, contract, principal, default_agent, default_recipient, _ = chain
    now = w3.eth.get_block("latest")["timestamp"]
    policy_id = w3.keccak(text=policy)
    resource_hash = w3.keccak(text="/paid/insight")
    transaction = contract.functions.grant(policy_id, agent or default_agent,
        recipient or default_recipient, per_payment, valid_from or now - 1,
        expires_at or now + 3600, resource_hash).transact({"from": principal, "value": cap})
    assert w3.eth.wait_for_transaction_receipt(transaction)["status"] == 1
    return policy_id, resource_hash


def spend(chain, policy_id, challenge="challenge-1", amount=300, sender=None):
    w3, contract, _, agent, _, _ = chain
    transaction = contract.functions.spend(policy_id, amount, w3.keccak(text=challenge)).transact(
        {"from": sender or agent})
    return w3.eth.wait_for_transaction_receipt(transaction)


def test_real_eth_transfer_and_full_receipt_binding(chain):
    w3, contract, principal, agent, recipient, _ = chain
    policy, resource_hash = grant(chain)
    before = w3.eth.get_balance(recipient)
    receipt = spend(chain, policy)
    assert w3.eth.get_balance(recipient) - before == 300
    state = policy_state(contract, policy)
    assert (state["cap"], state["spent"], state["refunded"], state["revoked"]) == (1000, 300, 0, False)
    expected = {"policy_id": policy, "challenge_id": w3.keccak(text="challenge-1"),
                "agent": agent, "principal": principal, "recipient": recipient,
                "amount": 300, "resource_hash": resource_hash}
    verified = verify_payment_receipt(w3, contract, receipt["transactionHash"], expected)
    assert verified["amount"] == 300 and verified["confirmations"] >= 1
    assert verified["tx_hash"] == receipt["transactionHash"].to_0x_hex()
    contract.functions.revoke(policy).transact({"from": principal})
    assert verify_payment_receipt(w3, contract, receipt["transactionHash"], expected)["amount"] == 300


@pytest.mark.parametrize("field", ["policy_id", "challenge_id", "agent", "principal",
                                  "recipient", "amount", "resource_hash"])
def test_receipt_rejects_each_wrong_field(chain, field):
    w3, contract, principal, agent, recipient, outsider = chain
    policy, resource_hash = grant(chain)
    receipt = spend(chain, policy)
    expected = {"policy_id": policy, "challenge_id": w3.keccak(text="challenge-1"),
                "agent": agent, "principal": principal, "recipient": recipient,
                "amount": 300, "resource_hash": resource_hash}
    changed = copy.copy(expected)
    changed[field] = (301 if field == "amount" else outsider if field in {"agent", "principal", "recipient"}
                      else w3.keccak(text="wrong"))
    with pytest.raises(ValueError):
        verify_payment_receipt(w3, contract, receipt["transactionHash"], changed)


def test_cap_and_rejected_transfer_leave_ledger_unchanged(chain):
    w3, contract, _, _, recipient, _ = chain
    policy, _ = grant(chain, cap=600)
    before = w3.eth.get_balance(recipient)
    spend(chain, policy)
    spend(chain, policy, "second")
    with pytest.raises(TransactionFailed, match="BUDGET_EXCEEDED"):
        spend(chain, policy, "third")
    assert w3.eth.get_balance(recipient) - before == 600
    assert policy_state(contract, policy)["spent"] == 600
    assert not contract.functions.challengeUsed(policy, w3.keccak(text="third")).call()


def test_single_limit_agent_identity_and_replay(chain):
    w3, contract, _, _, _, outsider = chain
    policy, _ = grant(chain)
    with pytest.raises(TransactionFailed, match="PER_PAYMENT_LIMIT"):
        spend(chain, policy, amount=401)
    with pytest.raises(TransactionFailed, match="UNAUTHORIZED_AGENT"):
        spend(chain, policy, sender=outsider)
    spend(chain, policy)
    with pytest.raises(TransactionFailed, match="REPLAY"):
        spend(chain, policy)
    assert policy_state(contract, policy)["spent"] == 300


def test_revoke_with_spendable_balance_and_refund(chain):
    w3, contract, principal, _, _, outsider = chain
    policy, _ = grant(chain)
    spend(chain, policy)
    assert policy_state(contract, policy)["cap"] - policy_state(contract, policy)["spent"] >= 300
    with pytest.raises(TransactionFailed, match="UNAUTHORIZED_PRINCIPAL"):
        contract.functions.revoke(policy).transact({"from": outsider})
    with pytest.raises(TransactionFailed, match="POLICY_ACTIVE"):
        contract.functions.refund(policy).transact({"from": principal})
    contract.functions.revoke(policy).transact({"from": principal})
    with pytest.raises(TransactionFailed, match="REVOKED"):
        spend(chain, policy, "after-revoke")
    with pytest.raises(TransactionFailed, match="UNAUTHORIZED_PRINCIPAL"):
        contract.functions.refund(policy).transact({"from": outsider})
    contract.functions.refund(policy).transact({"from": principal})
    state = policy_state(contract, policy)
    assert (state["spent"], state["refunded"], state["revoked"]) == (300, 700, True)
    assert w3.eth.get_balance(contract.address) == 0
    with pytest.raises(TransactionFailed, match="NOTHING_TO_REFUND"):
        contract.functions.refund(policy).transact({"from": principal})


def test_expiry_boundary_and_future_authorization(chain):
    w3, contract, principal, _, _, _ = chain
    now = w3.eth.get_block("latest")["timestamp"]
    policy, _ = grant(chain, valid_from=now + 20, expires_at=now + 40)
    with pytest.raises(TransactionFailed, match="NOT_YET_VALID"):
        spend(chain, policy)
    w3.provider.ethereum_tester.time_travel(now + 20)
    spend(chain, policy)
    w3.provider.ethereum_tester.time_travel(now + 40)
    with pytest.raises(TransactionFailed, match="EXPIRED"):
        spend(chain, policy, "expired")
    contract.functions.refund(policy).transact({"from": principal})
    assert policy_state(contract, policy)["refunded"] == 700


def test_duplicate_policy_cannot_reset_cap_or_revocation(chain):
    _, _, _, _, _, _ = chain
    grant(chain)
    with pytest.raises(TransactionFailed, match="POLICY_EXISTS"):
        grant(chain)


def deploy_fixture(chain, name):
    w3, _, principal, _, _, _ = chain
    artifact = load_artifact(name)
    factory = w3.eth.contract(abi=artifact["abi"], bytecode=artifact["bytecode"])
    receipt = w3.eth.wait_for_transaction_receipt(factory.constructor().transact({"from": principal}))
    return w3.eth.contract(address=receipt["contractAddress"], abi=artifact["abi"])


def test_failed_recipient_transfer_is_atomic(chain):
    w3, contract, _, _, _, _ = chain
    recipient = deploy_fixture(chain, "RejectingRecipient")
    policy, _ = grant(chain, recipient=recipient.address)
    with pytest.raises(TransactionFailed, match="TRANSFER_FAILED"):
        spend(chain, policy)
    assert policy_state(contract, policy)["spent"] == 0
    assert not contract.functions.challengeUsed(policy, w3.keccak(text="challenge-1")).call()
    assert w3.eth.get_balance(contract.address) == 1000


def test_recipient_cannot_reenter_spend(chain):
    w3, contract, _, _, _, outsider = chain
    attacker = deploy_fixture(chain, "ReentrantRecipient")
    policy, _ = grant(chain, recipient=attacker.address, agent=attacker.address)
    transaction = attacker.functions.trigger(contract.address, policy, 300,
        w3.keccak(text="outer")).transact({"from": outsider})
    assert w3.eth.wait_for_transaction_receipt(transaction)["status"] == 1
    assert attacker.functions.reentryBlocked().call()
    assert policy_state(contract, policy)["spent"] == 300
    assert w3.eth.get_balance(attacker.address) == 300


def test_wrong_runtime_and_insufficient_confirmations_are_rejected(chain):
    w3, contract, principal, agent, recipient, outsider = chain
    with pytest.raises(ValueError, match="runtime bytecode"):
        contract_at(w3, outsider)
    policy, resource_hash = grant(chain)
    receipt = spend(chain, policy)
    expected = {"policy_id": policy, "challenge_id": w3.keccak(text="challenge-1"),
                "agent": agent, "principal": principal, "recipient": recipient,
                "amount": 300, "resource_hash": resource_hash}
    with pytest.raises(ValueError, match="NOT_CONFIRMED"):
        verify_payment_receipt(w3, contract, receipt["transactionHash"], expected, confirmations=2)
    w3.provider.ethereum_tester.mine_blocks(1)
    assert verify_payment_receipt(w3, contract, receipt["transactionHash"], expected, confirmations=2)["confirmations"] == 2


def test_reverted_transaction_is_not_accepted_as_payment(chain):
    w3, contract, principal, agent, recipient, _ = chain
    policy, resource_hash = grant(chain)
    transaction = contract.functions.spend(policy, 401, w3.keccak(text="reverted")).transact(
        {"from": agent, "gas": 300_000})
    receipt = w3.eth.wait_for_transaction_receipt(transaction)
    assert receipt["status"] == 0
    expected = {"policy_id": policy, "challenge_id": w3.keccak(text="reverted"),
                "agent": agent, "principal": principal, "recipient": recipient,
                "amount": 401, "resource_hash": resource_hash}
    with pytest.raises(ValueError, match="PAYMENT_REVERTED"):
        verify_payment_receipt(w3, contract, transaction, expected)
    assert policy_state(contract, policy)["spent"] == 0


def test_unrelated_transfer_and_unknown_hash_are_not_payment(chain):
    w3, contract, principal, agent, recipient, _ = chain
    policy, resource_hash = grant(chain)
    expected = {"policy_id": policy, "challenge_id": w3.keccak(text="unrelated"),
                "agent": agent, "principal": principal, "recipient": recipient,
                "amount": 300, "resource_hash": resource_hash}
    transaction = w3.eth.send_transaction({"from": agent, "to": recipient, "value": 300})
    with pytest.raises(ValueError, match="WRONG_CONTRACT"):
        verify_payment_receipt(w3, contract, transaction, expected)
    with pytest.raises(ValueError, match="PAYMENT_NOT_FOUND"):
        verify_payment_receipt(w3, contract, w3.keccak(text="not-a-transaction"), expected)


def test_deployment_tool_reports_missing_signer_without_creating_one(tmp_path, monkeypatch):
    import json
    import sys
    from scripts.deploy_testnet import main

    report = tmp_path / "report.json"
    missing_key = tmp_path / "missing.key"
    monkeypatch.delenv("BASE_SEPOLIA_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["deploy_testnet.py", "--config", str(tmp_path / "public.json"),
        "--key-file", str(missing_key), "--output", str(report), "--broadcast"])
    assert main() == 2
    evidence = json.loads(report.read_text())
    assert evidence["reason"] == "MISSING_SIGNER"
    assert evidence["broadcast"] is False and evidence["transactions"] == []
    assert not missing_key.exists()


def test_deployment_tool_rejects_mainnet_configuration(tmp_path, monkeypatch):
    import json
    import sys
    from scripts.deploy_testnet import main

    config = tmp_path / "public.json"
    config.write_text(json.dumps({"chain_id": 8453}))
    report = tmp_path / "report.json"
    monkeypatch.setattr(sys, "argv", ["deploy_testnet.py", "--config", str(config),
        "--output", str(report), "--broadcast"])
    assert main() == 2
    evidence = json.loads(report.read_text())
    assert evidence["reason"] == "WRONG_CONFIG_CHAIN"
    assert evidence["broadcast"] is False and evidence["transactions"] == []


def signed_transfer(chain_id=84532, *, typed=False):
    from eth_account import Account

    transaction = {"chainId": chain_id, "nonce": 0, "gas": 21000,
                   "to": "0x1111111111111111111111111111111111111111", "value": 0}
    transaction.update({"maxFeePerGas": 2_000_000_000, "maxPriorityFeePerGas": 1_000_000_000}
                       if typed else {"gasPrice": 1_000_000_000})
    return Account.create().sign_transaction(transaction).raw_transaction.to_0x_hex()


def mock_routed_rpc(monkeypatch, *, read_chain=84532, submit_chain=84532,
                    submission_error=None, transport_error=False, method_http_error=False):
    from web3 import HTTPProvider

    calls = []

    def request(provider, method, params):
        is_submit = "submit.example" in str(provider.endpoint_uri)
        calls.append(("submit" if is_submit else "read", method, params))
        if is_submit and transport_error:
            raise OSError("transport failure at https://secret:password@submit.example/?api_key=secret")
        if method == "eth_chainId":
            if is_submit and method_http_error:
                import json
                from requests import Response
                from requests.exceptions import HTTPError

                response = Response()
                response.status_code = 403
                response._content = json.dumps({"jsonrpc": "2.0", "id": 1,
                    "error": {"code": -32601, "message": "rpc method is not allowed"}}).encode()
                raise HTTPError("403 at https://secret:password@submit.example/?api_key=secret",
                                response=response)
            if is_submit and submission_error is not None:
                return {"jsonrpc": "2.0", "id": 1, "error": submission_error}
            return {"jsonrpc": "2.0", "id": 1, "result": hex(submit_chain if is_submit else read_chain)}
        return {"jsonrpc": "2.0", "id": 1,
                "result": "0x" + "11" * 32 if method == "eth_sendRawTransaction" else "0x10"}

    monkeypatch.setattr(HTTPProvider, "make_request", request)
    return calls


@pytest.mark.parametrize("typed", [False, True])
def test_base_provider_routes_only_raw_sends_to_submission_rpc(monkeypatch, typed):
    from agentpay.evm import BaseSepoliaProvider, base_sepolia_web3

    calls = mock_routed_rpc(monkeypatch)
    provider = BaseSepoliaProvider("https://read.example/rpc", "https://submit.example/rpc")
    assert provider.make_request("eth_blockNumber", [])["result"] == "0x10"
    assert provider.make_request("eth_sendRawTransaction", [signed_transfer(typed=typed)])["result"].startswith("0x")
    assert ("read", "eth_blockNumber", []) in calls
    assert any(endpoint == "submit" and method == "eth_sendRawTransaction" for endpoint, method, _ in calls)
    assert not any(endpoint == "read" and method == "eth_sendRawTransaction" for endpoint, method, _ in calls)
    assert any(endpoint == "submit" and method == "eth_chainId" for endpoint, method, _ in calls)
    assert isinstance(base_sepolia_web3("https://read.example/rpc", "https://submit.example/rpc").provider,
                      BaseSepoliaProvider)


@pytest.mark.parametrize("case", ["read_chain", "submit_chain", "signed_chain", "unknown_method_error"])
def test_base_provider_fails_closed_on_chain_or_submission_errors(monkeypatch, case):
    from agentpay.evm import BaseSepoliaProvider

    options = {"read_chain": 8453} if case == "read_chain" else {"submit_chain": 8453} if case == "submit_chain" else (
        {"submission_error": {"code": -32000, "message": "server failure"}} if case == "unknown_method_error" else {})
    calls = mock_routed_rpc(monkeypatch, **options)
    provider = BaseSepoliaProvider("https://read.example/rpc", "https://submit.example/rpc")
    raw = signed_transfer(8453 if case == "signed_chain" else 84532)
    with pytest.raises(ValueError):
        provider.make_request("eth_sendRawTransaction", [raw])
    assert not any(method == "eth_sendRawTransaction" for _, method, _ in calls)


def test_base_provider_permits_send_only_endpoint_with_signed_chain_binding(monkeypatch):
    from agentpay.evm import BaseSepoliaProvider

    calls = mock_routed_rpc(monkeypatch, submission_error={"code": -32601, "message": "method unavailable"})
    provider = BaseSepoliaProvider("https://read.example/rpc", "https://submit.example/rpc")
    provider.make_request("eth_sendRawTransaction", [signed_transfer()])
    assert any(endpoint == "submit" and method == "eth_sendRawTransaction" for endpoint, method, _ in calls)
    with pytest.raises(ValueError, match="WRONG_SIGNED_TRANSACTION_CHAIN"):
        provider.make_request("eth_sendRawTransaction", [signed_transfer(8453)])


def test_base_provider_handles_official_http_403_method_unavailable(monkeypatch):
    from agentpay.evm import BaseSepoliaProvider

    calls = mock_routed_rpc(monkeypatch, method_http_error=True)
    provider = BaseSepoliaProvider("https://read.example/rpc", "https://submit.example/rpc")
    provider.make_request("eth_sendRawTransaction", [signed_transfer(typed=True)])
    assert any(endpoint == "submit" and method == "eth_sendRawTransaction" for endpoint, method, _ in calls)
    assert not any(endpoint == "read" and method == "eth_sendRawTransaction" for endpoint, method, _ in calls)


def test_base_provider_rejects_batch_send_and_sanitizes_rpc_credentials(monkeypatch):
    from agentpay.evm import BaseSepoliaProvider

    calls = mock_routed_rpc(monkeypatch, transport_error=True)
    provider = BaseSepoliaProvider("https://read.example/rpc", "https://secret:password@submit.example/rpc?api_key=secret")
    with pytest.raises(ValueError) as caught:
        provider.make_request("eth_sendRawTransaction", [signed_transfer()])
    assert str(caught.value) == "RPC_REQUEST_UNAVAILABLE: submit.example"
    with pytest.raises(ValueError, match="INDIVIDUALLY"):
        provider.make_batch_request([("eth_sendRawTransaction", [signed_transfer()])])
    with pytest.raises(ValueError, match="LOCAL_SIGNING_REQUIRED"):
        provider.make_request("eth_sendTransaction", [{}])
    assert not any(method == "eth_sendRawTransaction" for _, method, _ in calls)
