"""HTTP purchase tests against actual deployed EVM bytecode. Author: MU JIAN."""
import copy
from pathlib import Path
from types import SimpleNamespace

from eth_account import Account
from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.chain_api import ChainGateway, RESOURCE, RESOURCE_HASH, create_chain_app, receipt_message
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract, policy_state


@pytest.fixture
def purchase(tmp_path):
    provider = EthereumTesterProvider()
    web3 = Web3(provider)
    principal, agent_address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    price = 10**12
    policy_id = Web3.to_hex(web3.keccak(text="http-policy"))
    now = web3.eth.get_block("latest")["timestamp"]
    contract.functions.grant(policy_id, agent_address, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": price * 3})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
              "principal": principal, "agent": agent_address, "recipient": recipient,
              "price_wei": str(price), "confirmations": 1}
    app = create_chain_app(web3, contract.address, principal, recipient, tmp_path,
                           price_wei=price, confirmations=1, allow_local_evm=True)
    client = TestClient(app)
    key = provider.ethereum_tester.backend.account_keys[1].to_bytes()
    agent = ChainPaymentAgent(web3, config, key, client=client, allow_local_evm=True)
    yield SimpleNamespace(web3=web3, contract=contract, config=config, principal=principal,
        recipient=recipient, agent=agent, key=key, app=app, client=client, policy=policy_id, directory=tmp_path)
    agent.close()


def test_402_real_transfer_and_recovery_without_extra_charge(purchase):
    p = purchase
    before = p.web3.eth.get_balance(p.recipient)
    result = p.agent.pay(p.policy)
    assert (result["challenge_status"], result["status"]) == (402, 200)
    assert result["body"]["receipt"]["settlement"] == "local-evm"
    assert p.web3.eth.get_balance(p.recipient) - before == 10**12
    recovered = p.agent.submit(result["proof"])
    assert recovered.status_code == 200 and recovered.json()["recovered"] is True
    assert recovered.json()["receipt"] == result["body"]["receipt"]
    assert recovered.json()["data"] == result["body"]["data"]
    assert policy_state(p.contract, p.policy)["spent"] == 10**12


def test_revoked_policy_has_money_but_cannot_buy_again(purchase):
    p = purchase
    paid = p.agent.pay(p.policy)
    assert paid["status"] == 200
    p.contract.functions.revoke(p.policy).transact({"from": p.principal})
    denied = p.agent.pay(p.policy)
    assert denied["status"] == 403 and denied["body"]["error"]["code"] == "REVOKED"
    assert denied["transaction_hash"] is None
    state = policy_state(p.contract, p.policy)
    assert state["cap"] - state["spent"] == 2 * 10**12
    # Revocation stops new purchases, while already purchased data remains recoverable.
    assert p.agent.submit(paid["proof"]).json()["recovered"] is True


def test_gateway_restart_preserves_purchase_recovery(purchase):
    p = purchase
    result = p.agent.pay(p.policy)
    app = create_chain_app(p.web3, p.contract.address, p.principal, p.recipient,
        p.directory, price_wei=10**12, confirmations=1, allow_local_evm=True)
    replacement = ChainPaymentAgent(p.web3, p.config, p.key,
                                    client=TestClient(app), allow_local_evm=True)
    try:
        assert replacement.submit(result["proof"]).json()["recovered"] is True
    finally:
        replacement.close()
    assert policy_state(p.contract, p.policy)["spent"] == 10**12


def test_budget_exhausted_rejects_before_another_chain_spend(purchase):
    p = purchase
    for _ in range(3):
        assert p.agent.pay(p.policy)["status"] == 200
    result = p.agent.pay(p.policy)
    assert result["status"] == 403 and result["transaction_hash"] is None
    assert result["body"]["error"]["code"] == "BUDGET_EXCEEDED"
    assert policy_state(p.contract, p.policy)["spent"] == 3 * 10**12


@pytest.mark.parametrize("field", ["signature", "challenge_id", "transaction_hash", "policy_id"])
def test_stolen_public_transaction_or_tampered_proof_cannot_redeem(purchase, field):
    p = purchase
    result = p.agent.pay(p.policy)
    proof = copy.copy(result["proof"])
    if field == "signature":
        quote = p.client.get(RESOURCE, params={"policy_id": p.policy}).json()["payment_required"]
        message = receipt_message(chain_id=p.web3.eth.chain_id, contract=p.contract.address,
            policy_id=p.policy, challenge_id=proof["challenge_id"], transaction_hash=proof["transaction_hash"],
            principal=p.principal, agent=p.config["agent"], recipient=p.recipient,
            amount=10**12, resource_hash=RESOURCE_HASH)
        proof[field] = Web3.to_hex(Account.create().sign_message(message).signature)
    else:
        proof[field] = Web3.to_hex(p.web3.keccak(text="wrong"))
    assert p.agent.submit(proof).status_code == 403
    assert policy_state(p.contract, p.policy)["spent"] == 10**12


def test_requires_configured_confirmations_before_delivery(purchase):
    p = purchase
    quote = p.client.get(RESOURCE, params={"policy_id": p.policy}).json()["payment_required"]
    tx = p.contract.functions.spend(p.policy, 10**12, quote["challenge_id"]).transact({"from": p.config["agent"]})
    receipt = p.web3.eth.wait_for_transaction_receipt(tx)
    message = receipt_message(chain_id=p.web3.eth.chain_id, contract=p.contract.address,
        policy_id=p.policy, challenge_id=quote["challenge_id"], transaction_hash=Web3.to_hex(tx),
        principal=p.principal, agent=p.config["agent"], recipient=p.recipient,
        amount=10**12, resource_hash=RESOURCE_HASH)
    proof = {"policy_id": p.policy, "challenge_id": quote["challenge_id"],
        "transaction_hash": Web3.to_hex(tx), "signature": Web3.to_hex(Account.from_key(p.key).sign_message(message).signature)}
    p.app.state.gateway.confirmations = 2
    assert p.agent.submit(proof).status_code == 425
    p.web3.provider.ethereum_tester.mine_blocks(1)
    assert p.agent.submit(proof).status_code == 200


def test_wrong_price_quote_is_rejected_without_any_spend(purchase):
    p = purchase
    real_quote = p.client.get(RESOURCE, params={"policy_id": p.policy}).json()
    real_quote["payment_required"]["amount"] = str(2 * 10**12)
    class ChangedQuote:
        def get(self, *args, **kwargs):
            return httpx.Response(402, json=real_quote)
    agent = ChainPaymentAgent(p.web3, p.config, p.key, client=ChangedQuote(), allow_local_evm=True)
    with pytest.raises(ValueError, match="Untrusted quote"):
        agent.pay(p.policy)
    assert policy_state(p.contract, p.policy)["spent"] == 0


def test_gateway_rejects_wrong_contract_and_mainnet_configuration(purchase):
    p = purchase
    with pytest.raises(ValueError, match="runtime bytecode"):
        create_chain_app(p.web3, p.recipient, p.principal, p.recipient,
            p.directory / "wrong", price_wei=10**12, allow_local_evm=True)
    with pytest.raises(ValueError, match="Only Base Sepolia"):
        create_chain_app(p.web3, p.contract.address, p.principal, p.recipient,
            p.directory / "unapproved", price_wei=10**12)
    mainnet = SimpleNamespace(eth=SimpleNamespace(chain_id=8453), provider=object())
    with pytest.raises(ValueError, match="Only Base Sepolia"):
        ChainGateway(mainnet, p.contract.address, p.principal, p.recipient, p.directory / "mainnet")


@pytest.mark.parametrize("confirmations", [True, 1.5, 0])
def test_invalid_confirmation_configuration_fails_before_any_payment(purchase, confirmations):
    p = purchase
    with pytest.raises(ValueError, match="confirmation"):
        create_chain_app(p.web3, p.contract.address, p.principal, p.recipient,
            p.directory / "invalid-config", price_wei=10**12, confirmations=confirmations, allow_local_evm=True)
    assert policy_state(p.contract, p.policy)["spent"] == 0
