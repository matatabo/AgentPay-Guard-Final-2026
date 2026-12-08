"""Real-EVM regressions for quote TTL versus already settled purchases."""
import json
from types import SimpleNamespace

from eth_account import Account
from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import EthereumTesterProvider, Web3

from agentpay.chain_api import RESOURCE, RESOURCE_HASH, create_chain_app, receipt_message
from agentpay.chain_client import ChainPaymentAgent, prepare_transaction
from agentpay.evm import deploy_contract, policy_state


@pytest.fixture
def purchase(tmp_path):
    provider = EthereumTesterProvider()
    web3 = Web3(provider)
    principal, agent, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    price = 10**12
    policy = Web3.to_hex(web3.keccak(text="quote-settlement-policy"))
    now = web3.eth.get_block("latest")["timestamp"]
    contract.functions.grant(policy, agent, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": 3 * price})
    app = create_chain_app(web3, contract.address, principal, recipient, tmp_path / "gateway",
        price_wei=price, confirmations=1, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal, "agent": agent, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    key = provider.ethereum_tester.backend.account_keys[1].to_bytes()
    with TestClient(app) as client:
        yield SimpleNamespace(web3=web3, contract=contract, price=price, policy=policy,
            principal=principal, recipient=recipient, agent_address=agent, key=key,
            config=config, app=app, client=client, journal=tmp_path / "agent" / "journal.json")


def payer(p, client=None):
    return ChainPaymentAgent(p.web3, p.config, p.key, client=client or p.client,
        allow_local_evm=True, journal_path=p.journal)


def quote_for(p):
    response = p.client.get(RESOURCE, params={"policy_id": p.policy})
    assert response.status_code == 402
    return response.json()["payment_required"]


def proof_for(p, quote, tx_hash, *, key=None):
    transaction_hash = Web3.to_hex(tx_hash)
    message = receipt_message(chain_id=p.web3.eth.chain_id, contract=p.contract.address,
        policy_id=p.policy, challenge_id=quote["challenge_id"], transaction_hash=transaction_hash,
        principal=p.principal, agent=p.agent_address, recipient=p.recipient,
        amount=p.price, resource_hash=RESOURCE_HASH)
    return {"policy_id": p.policy, "challenge_id": quote["challenge_id"],
        "transaction_hash": transaction_hash,
        "signature": Web3.to_hex(Account.from_key(key or p.key).sign_message(message).signature)}


def test_late_settlement_and_lost_response_recover_same_purchase_after_restart(purchase, monkeypatch):
    p = purchase
    quotes, broadcasts = [], []
    real_send = p.web3.eth.send_raw_transaction

    class LostDelivery:
        def get(self, *args, **kwargs):
            response = p.client.get(*args, **kwargs)
            if response.status_code == 402:
                quotes.append(response.json()["payment_required"])
            elif response.status_code == 200:
                raise httpx.ReadError("Lost late-settled delivery response after commit")
            return response

    def delayed_send(raw):
        broadcasts.append(bytes(raw))
        p.web3.provider.ethereum_tester.time_travel(quotes[0]["expires_at"] + 1)
        return real_send(raw)

    before = p.web3.eth.get_balance(p.recipient)
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", delayed_send)
    first = payer(p, LostDelivery()).pay(p.policy)
    assert first["status"] == 503 and first["recoverable"] is True
    nonce = p.web3.eth.get_transaction_count(p.agent_address)
    replacement = payer(p)
    recovered = replacement.resume(p.policy)
    assert recovered["status"] == 200 and recovered["body"]["recovered"] is True
    assert recovered["transaction_hash"] == first["transaction_hash"]
    receipt = recovered["body"]["receipt"]
    assert receipt["settled_after_quote_expiry"] is True
    assert receipt["settled_at"] >= receipt["quote_expires_at"]
    assert receipt["quote_issued_at"] < receipt["quote_expires_at"]
    assert replacement.resume(p.policy)["body"]["receipt"] == receipt
    assert len(broadcasts) == 1
    assert p.web3.eth.get_transaction_count(p.agent_address) == nonce
    assert p.web3.eth.get_balance(p.recipient) - before == p.price
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    assert len(json.loads(p.journal.read_text())["entries"]) == 1
    with p.app.state.gateway.connect() as db:
        events = [row[0] for row in db.execute("SELECT event FROM delivery_audit ORDER BY id")]
    assert events == ["delivered_after_quote_expiry", "recovered", "recovered"]


def test_timely_payment_remains_redeemable_when_first_http_delivery_is_late(purchase):
    p = purchase
    quote = quote_for(p)
    transaction = p.contract.functions.spend(p.policy, p.price, quote["challenge_id"]).transact(
        {"from": p.agent_address})
    p.web3.provider.ethereum_tester.time_travel(quote["expires_at"] + 1)
    result = payer(p).submit(proof_for(p, quote, transaction))
    assert result.status_code == 200
    receipt = result.json()["receipt"]
    assert receipt["settled_after_quote_expiry"] is False
    assert receipt["quote_issued_at"] <= receipt["settled_at"] < receipt["quote_expires_at"]


def test_expired_unpaid_quote_is_rejected_before_creating_new_purchase(purchase):
    p = purchase
    quote = quote_for(p)
    p.web3.provider.ethereum_tester.time_travel(quote["expires_at"] + 1)
    nonce = p.web3.eth.get_transaction_count(p.agent_address)

    class StaleQuote:
        def get(self, *args, **kwargs):
            return httpx.Response(402, json={"payment_required": quote})

    with pytest.raises(ValueError, match="Quote already expired"):
        payer(p, StaleQuote()).pay(p.policy)
    assert not p.journal.exists()
    assert p.web3.eth.get_transaction_count(p.agent_address) == nonce
    assert policy_state(p.contract, p.policy)["spent"] == 0


def test_quote_expiring_during_rpc_build_is_rejected_before_signing(purchase):
    p = purchase
    quote = quote_for(p)
    function = p.contract.functions.spend(p.policy, p.price, quote["challenge_id"])
    signatures = []

    class SlowBuild:
        def build_transaction(self, transaction):
            built = function.build_transaction(transaction)
            p.web3.provider.ethereum_tester.time_travel(quote["expires_at"] + 1)
            return built

    account = SimpleNamespace(address=p.agent_address,
        sign_transaction=lambda transaction: signatures.append(transaction))
    with pytest.raises(ValueError, match="Quote already expired; nothing was signed"):
        prepare_transaction(p.web3, account, SlowBuild(), allow_local_evm=True,
            expected_chain_id=p.web3.eth.chain_id, quote_expires_at=quote["expires_at"])
    assert signatures == []
    assert policy_state(p.contract, p.policy)["spent"] == 0


@pytest.mark.parametrize("invalid", ["unpaid", "wrong-signature", "wrong-amount", "expired-policy"])
def test_expired_quote_still_requires_authentic_successful_exact_payment(purchase, invalid):
    p = purchase
    quote = quote_for(p)
    timestamp = (policy_state(p.contract, p.policy)["expires_at"] + 1
        if invalid == "expired-policy" else quote["expires_at"] + 1)
    p.web3.provider.ethereum_tester.time_travel(timestamp)
    before = p.web3.eth.get_balance(p.recipient)
    if invalid == "unpaid":
        transaction = p.web3.keccak(text="no-such-payment")
    else:
        amount = p.price - 1 if invalid == "wrong-amount" else p.price
        transaction = p.contract.functions.spend(p.policy, amount, quote["challenge_id"]).transact(
            {"from": p.agent_address, "gas": 500000})
        receipt = p.web3.eth.wait_for_transaction_receipt(transaction)
        assert receipt["status"] == (0 if invalid == "expired-policy" else 1)
    key = Account.create().key if invalid == "wrong-signature" else p.key
    response = payer(p).submit(proof_for(p, quote, transaction, key=key))
    assert response.status_code in {403, 425, 503}
    assert "data" not in response.json()
    with p.app.state.gateway.connect() as db:
        row = db.execute("SELECT response_json FROM quotes WHERE challenge_id=?",
            (quote["challenge_id"],)).fetchone()
    assert row["response_json"] is None
    if invalid in {"unpaid", "expired-policy"}:
        assert policy_state(p.contract, p.policy)["spent"] == 0
        assert p.web3.eth.get_balance(p.recipient) == before
