"""Revocation preserves paid purchases and follows actual EVM execution order.

These regressions use a new local EVM and HTTP gateway for each case. No public
transactions or existing runtime identities are used. A delayed first delivery
is distinct from recovering a response already committed by the gateway.
"""
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE, RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract, policy_state


@pytest.fixture
def settlement(tmp_path):
    provider = EthereumTesterProvider()
    web3 = Web3(provider)
    principal, agent, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    price = 10**12
    policy = Web3.to_hex(web3.keccak(text="revocation-settlement-policy"))
    now = web3.eth.get_block("latest")["timestamp"]
    grant = contract.functions.grant(policy, agent, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": 3 * price})
    assert web3.eth.wait_for_transaction_receipt(grant)["status"] == 1
    directory = tmp_path / "gateway"
    app = create_chain_app(web3, contract.address, principal, recipient, directory,
        price_wei=price, confirmations=1, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal, "agent": agent, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    key = provider.ethereum_tester.backend.account_keys[1].to_bytes()
    with TestClient(app) as client:
        yield SimpleNamespace(web3=web3, contract=contract, principal=principal,
            agent=agent, recipient=recipient, price=price, policy=policy,
            config=config, key=key, directory=directory, app=app, client=client,
            journal=tmp_path / "agent" / "journal.json")


def payer(p, client=None):
    return ChainPaymentAgent(p.web3, p.config, p.key,
        client=client or p.client, allow_local_evm=True, journal_path=p.journal)


def entries(p):
    return json.loads(p.journal.read_text(encoding="utf-8"))["entries"]


@pytest.mark.parametrize("refund_remaining", [False, True], ids=["escrow-retained", "unused-escrow-refunded"])
def test_first_delivery_after_revocation_preserves_settled_purchase_across_restart(
        settlement, monkeypatch, refund_remaining):
    p = settlement
    broadcasts = []
    send = p.web3.eth.send_raw_transaction

    def recorded_send(raw):
        broadcasts.append(bytes(raw))
        return send(raw)

    class DeliveryUnavailable:
        def get(self, *args, **kwargs):
            if kwargs.get("headers", {}).get("X-Agent-Payment"):
                # Fail before the first delivery reaches the gateway. The chain
                # payment has already settled, but no API result is persisted.
                raise httpx.ReadError("Delivery unavailable until after revocation")
            return p.client.get(*args, **kwargs)

    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", recorded_send)
    merchant_before = p.web3.eth.get_balance(p.recipient)
    first = payer(p, DeliveryUnavailable()).pay(p.policy)
    assert first["status"] == 503 and first["recoverable"] is True
    assert first["body"]["error"]["code"] == "DELIVERY_UNAVAILABLE"
    assert entries(p)[0]["state"] == "settled"
    payment = p.web3.eth.get_transaction_receipt(first["transaction_hash"])
    assert payment["status"] == 1
    nonce = p.web3.eth.get_transaction_count(p.agent)
    assert p.web3.eth.get_balance(p.recipient) - merchant_before == p.price
    with p.app.state.gateway.connect() as db:
        quote = db.execute("SELECT response_json FROM quotes WHERE challenge_id=?",
            (first["proof"]["challenge_id"],)).fetchone()
        assert quote["response_json"] is None
        assert db.execute("SELECT COUNT(*) FROM delivery_audit").fetchone()[0] == 0

    revoked = p.contract.functions.revoke(p.policy).transact({"from": p.principal})
    revoke_receipt = p.web3.eth.wait_for_transaction_receipt(revoked)
    assert revoke_receipt["status"] == 1
    assert payment["blockNumber"] < revoke_receipt["blockNumber"]
    if refund_remaining:
        refund = p.contract.functions.refund(p.policy).transact({"from": p.principal})
        assert p.web3.eth.wait_for_transaction_receipt(refund)["status"] == 1
    after_revoke = policy_state(p.contract, p.policy)
    assert after_revoke["revoked"] is True
    assert after_revoke["spent"] == p.price
    assert after_revoke["refunded"] == (2 * p.price if refund_remaining else 0)
    # Refunding unused escrow never takes back the price already paid to the merchant.
    assert p.web3.eth.get_balance(p.recipient) - merchant_before == p.price

    restarted = create_chain_app(p.web3, p.contract.address, p.principal, p.recipient,
        p.directory, price_wei=p.price, confirmations=1, allow_local_evm=True)
    with TestClient(restarted) as fresh:
        replacement = payer(p, fresh)
        # pay() must resume the journaled purchase before requesting a new quote.
        recovered = replacement.pay(p.policy)
        assert recovered["status"] == 200
        assert recovered["transaction_hash"] == first["transaction_hash"]
        assert recovered["body"]["recovered"] is False  # This is the FIRST API delivery.
        original = recovered["body"]
        assert original["receipt"]["transaction_hash"] == first["transaction_hash"]
        assert original["receipt"]["block_number"] == payment["blockNumber"]
        assert "data" in original

        repeated = replacement.resume(p.policy)
        assert repeated["status"] == 200 and repeated["body"]["recovered"] is True
        assert repeated["body"]["receipt"] == original["receipt"]
        assert repeated["body"]["data"] == original["data"]
        new_purchase = replacement.pay(p.policy)
        assert new_purchase["status"] == 403
        assert new_purchase["body"]["error"]["code"] == "REVOKED"
        assert new_purchase["transaction_hash"] is None
    assert len(broadcasts) == 1
    assert len(entries(p)) == 1 and entries(p)[0]["state"] == "delivered"
    assert p.web3.eth.get_transaction_count(p.agent) == nonce
    assert p.web3.eth.get_balance(p.recipient) - merchant_before == p.price
    assert policy_state(p.contract, p.policy) == after_revoke
    with restarted.state.gateway.connect() as db:
        assert [row[0] for row in db.execute("SELECT event FROM delivery_audit ORDER BY id")] == [
            "delivered", "recovered", "denied:REVOKED"]


def test_prepared_payment_executed_after_revocation_reverts_without_replacement(settlement, monkeypatch):
    p = settlement
    agent = payer(p)

    def crash_before_broadcast(*args):
        raise RuntimeError("Stopped after signing and journaling, before broadcast")

    monkeypatch.setattr(agent, "_resume_entry", crash_before_broadcast)
    merchant_before = p.web3.eth.get_balance(p.recipient)
    nonce_before = p.web3.eth.get_transaction_count(p.agent)
    with pytest.raises(RuntimeError, match="before broadcast"):
        agent.pay(p.policy)
    prepared = entries(p)[0]
    assert prepared["state"] == "prepared"
    assert p.web3.eth.get_transaction_count(p.agent) == nonce_before
    assert policy_state(p.contract, p.policy)["spent"] == 0
    revoked = p.contract.functions.revoke(p.policy).transact({"from": p.principal})
    revoke_receipt = p.web3.eth.wait_for_transaction_receipt(revoked)
    assert revoke_receipt["status"] == 1

    broadcasts = []
    send = p.web3.eth.send_raw_transaction

    def recorded_send(raw):
        broadcasts.append(bytes(raw))
        return send(raw)

    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", recorded_send)
    replacement = payer(p)
    rejected = replacement.resume(p.policy)
    assert rejected["status"] == 409
    assert rejected["body"]["error"]["code"] == "PAYMENT_REVERTED"
    assert rejected["transaction_hash"] == prepared["transaction_hash"]
    receipt = p.web3.eth.get_transaction_receipt(prepared["transaction_hash"])
    assert receipt["status"] == 0
    assert revoke_receipt["blockNumber"] < receipt["blockNumber"]
    nonce_after = p.web3.eth.get_transaction_count(p.agent)
    assert nonce_after == nonce_before + 1  # The reverted transaction still consumes its nonce.
    for _ in range(2):
        again = replacement.resume(p.policy)
        assert again["status"] == 409
        assert again["body"]["error"]["code"] == "PAYMENT_REVERTED"
        assert again["transaction_hash"] == prepared["transaction_hash"]
    assert len(broadcasts) == 1
    assert len(entries(p)) == 1 and entries(p)[0]["state"] == "reverted"
    assert p.web3.eth.get_transaction_count(p.agent) == nonce_after
    assert p.web3.eth.get_balance(p.recipient) == merchant_before
    current = policy_state(p.contract, p.policy)
    assert current["revoked"] is True and current["spent"] == 0
    assert not p.contract.functions.challengeUsed(p.policy, prepared["proof"]["challenge_id"]).call()
    assert p.client.get(RESOURCE, params={"policy_id": p.policy}).json()["error"]["code"] == "REVOKED"
