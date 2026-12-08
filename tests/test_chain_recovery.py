"""Recovery after chain/HTTP uncertainty without duplicate spend. Author: MU JIAN."""
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent, send_transaction
from agentpay.evm import deploy_contract, policy_state


@pytest.fixture
def recovery_env(tmp_path):
    provider = EthereumTesterProvider()
    web3 = Web3(provider)
    principal, agent_address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    price = 10**12
    policy_id = Web3.to_hex(web3.keccak(text="recoverable-policy"))
    now = web3.eth.get_block("latest")["timestamp"]
    contract.functions.grant(policy_id, agent_address, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": price * 3})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
              "principal": principal, "agent": agent_address, "recipient": recipient,
              "price_wei": str(price), "confirmations": 1}
    app = create_chain_app(web3, contract.address, principal, recipient, tmp_path / "gateway",
                           price_wei=price, confirmations=1, allow_local_evm=True)
    key = provider.ethereum_tester.backend.account_keys[1].to_bytes()
    with TestClient(app) as client:
        yield SimpleNamespace(web3=web3, contract=contract, config=config, recipient=recipient,
            key=key, client=client, policy=policy_id, journal=tmp_path / "agent" / "journal.json", price=price)


def payer(p, client=None):
    return ChainPaymentAgent(p.web3, p.config, p.key, client=client or p.client,
                             allow_local_evm=True, journal_path=p.journal)


def assert_private_state_stays_private(p, result):
    journal = json.loads(p.journal.read_text())
    raw = journal["entries"][0]["raw_transaction"]
    rendered = json.dumps(result)
    assert "raw_transaction" not in rendered
    assert raw not in rendered
    assert p.key.hex() not in rendered


def test_lost_delivery_response_resumes_after_agent_restart_without_new_payment(recovery_env):
    p = recovery_env
    class DropResponse:
        def get(self, *args, **kwargs):
            response = p.client.get(*args, **kwargs)
            if kwargs.get("headers", {}).get("X-Agent-Payment") and response.status_code == 200:
                raise httpx.ReadError("Lost response after gateway committed delivery")
            return response
        def close(self):
            pass
    agent = payer(p, DropResponse())
    result = agent.pay(p.policy)
    assert result["status"] == 503 and result["recoverable"] is True
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    assert_private_state_stays_private(p, result)
    replacement = payer(p)
    recovered = replacement.pay(p.policy)  # Pending request is resumed automatically.
    assert recovered["status"] == 200 and recovered["body"]["recovered"] is True
    assert recovered["transaction_hash"] == result["transaction_hash"]
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    again = replacement.resume(p.policy)
    assert again["body"]["receipt"] == recovered["body"]["receipt"]
    assert len(json.loads(p.journal.read_text())["entries"]) == 1
    assert_private_state_stays_private(p, recovered)


@pytest.mark.parametrize("accepted", [False, True])
def test_uncertain_broadcast_retries_exact_raw_transaction_after_restart(recovery_env, monkeypatch, accepted):
    p = recovery_env
    original_send = p.web3.eth.send_raw_transaction
    sent = []
    def uncertain(raw):
        sent.append(bytes(raw))
        if accepted:
            original_send(raw)
        raise TimeoutError("Simulated sequencer response loss")
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", uncertain)
    first = payer(p).pay(p.policy)
    assert first["status"] == 503 and first["body"]["error"]["code"] == "BROADCAST_UNCERTAIN"
    def real_send(raw):
        sent.append(bytes(raw))
        return original_send(raw)
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", real_send)
    recovered = payer(p).resume(p.policy)
    assert recovered["status"] == 200
    assert recovered["transaction_hash"] == first["transaction_hash"]
    assert all(raw == sent[0] for raw in sent)
    assert len(sent) == (1 if accepted else 2)
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    assert_private_state_stays_private(p, recovered)


def test_crash_after_journal_before_broadcast_is_recoverable(recovery_env, monkeypatch):
    p = recovery_env
    agent = payer(p)
    def crash(*args):
        raise RuntimeError("Simulated process exit before broadcast")
    monkeypatch.setattr(agent, "_resume_entry", crash)
    with pytest.raises(RuntimeError, match="process exit"):
        agent.pay(p.policy)
    recorded = json.loads(p.journal.read_text())["entries"][0]
    assert recorded["state"] == "prepared"
    assert policy_state(p.contract, p.policy)["spent"] == 0
    recovered = payer(p).resume(p.policy)
    assert recovered["status"] == 200
    assert recovered["transaction_hash"] == recorded["transaction_hash"]
    assert policy_state(p.contract, p.policy)["spent"] == p.price


def test_quote_transport_failure_cannot_create_spend_or_transaction(recovery_env):
    p = recovery_env
    class Unavailable:
        def get(self, *args, **kwargs):
            raise httpx.ConnectError("Quote unavailable")
    with pytest.raises(httpx.ConnectError):
        payer(p, Unavailable()).pay(p.policy)
    assert not p.journal.exists()
    assert policy_state(p.contract, p.policy)["spent"] == 0


def test_chain_change_before_signing_never_signs_mainnet_transaction():
    signed = []
    class Eth:
        gas_price = 1
        def __init__(self):
            self.ids = iter([84532, 1])
        @property
        def chain_id(self):
            return next(self.ids)
        def get_transaction_count(self, *args):
            return 0
    class Function:
        def build_transaction(self, transaction):
            assert transaction["chainId"] == 84532
            return transaction
    account = SimpleNamespace(address="0x0000000000000000000000000000000000000001",
                              sign_transaction=lambda transaction: signed.append(transaction))
    with pytest.raises(ValueError):
        send_transaction(SimpleNamespace(eth=Eth(), provider=object()), account, Function())
    assert signed == []
