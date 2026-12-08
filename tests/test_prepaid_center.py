"""Optional pack-center integration with unchanged spend contract. Author: MU JIAN."""
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.chain_api import RESOURCE_HASH
from agentpay.evm import deploy_contract, policy_state
from agentpay.prepaid_api import create_prepaid_app
from agentpay.prepaid_client import PrepaidPaymentAgent
from agentpay.prepaid_center import create_prepaid_center_app


@pytest.fixture
def env(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    owner, address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, owner)
    unit, units = 10**15, 10
    price = unit * units
    policy = web3.to_hex(web3.keccak(text="prepaid-center"))
    now = int(web3.eth.get_block("latest")["timestamp"])
    contract.functions.grant(policy, address, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": owner, "value": 2 * price})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": owner, "agent": address, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    gateway = create_prepaid_app(web3, contract.address, owner, recipient, tmp_path / "gateway",
        unit_price_wei=unit, pack_units=units, confirmations=1, allow_local_evm=True)
    with TestClient(gateway) as transport:
        agent = PrepaidPaymentAgent(web3, config,
            web3.provider.ethereum_tester.backend.account_keys[1].to_bytes(), client=transport,
            unit_price_wei=unit, pack_units=units, allow_local_evm=True,
            journal_path=tmp_path / "agent/payment-journal.json",
            usage_journal_path=tmp_path / "agent/usage-journal.json")
        app = create_prepaid_center_app(agent, policy)
        with TestClient(app, base_url="http://127.0.0.1:8028") as center:
            headers = {"X-Center-Token": center.get("/api/center").json()["csrf_token"]}
            yield SimpleNamespace(web3=web3, owner=owner, address=address, recipient=recipient,
                contract=contract, policy=policy, unit=unit, price=price,
                agent=agent, center=center, headers=headers, transport=transport)


def buy(p):
    preview = p.center.post("/api/preview", json={}, headers=p.headers).json()
    assert preview["allowed"], preview
    assert preview["pack_units"] == 10
    assert preview["unit_price_wei"] == str(p.unit)
    result = p.center.post("/api/pay", json={"preview_id": preview["preview_id"]}, headers=p.headers).json()
    assert result["status"] == 200, result
    return result


def use(p, tx, identifier):
    return p.center.post("/api/pack/use", json={"transaction_hash": tx,
        "request_id": "0x" + f"{identifier:064x}"}, headers=p.headers)


def test_purchase_units_and_bill_separate_from_usage(env):
    p = env
    assert p.center.get("/").url.path == "/prepaid"
    config = p.center.get("/api/pack/config").json()
    assert config["units"] == 10 and config["package_price_wei"] == str(p.price)
    first = buy(p)
    assert "data" not in first["body"] and first["body"]["pack"]["remaining"] == 10
    tx = first["transaction_hash"]
    before = p.web3.eth.get_transaction_count(p.address)
    before_balance = p.web3.eth.get_balance(p.address)
    result = use(p, tx, 1).json()
    assert result["status"] == 200 and result["body"]["pack"]["remaining"] == 9
    assert use(p, tx, 1).json() == result
    state = p.center.get("/api/packs").json()
    assert len(state["packs"]) == 1 and state["calls_used"] == 1
    assert len(state["usage_history"]) == 1
    assert state["amortized_gas_per_used_call_wei"] == first["gas_fee"]["total_fee_wei"]
    assert len(state["history"]["rows"]) == 1
    assert state["history"]["purchase_total_wei"] == str(p.price)
    assert p.web3.eth.get_transaction_count(p.address) == before
    assert p.web3.eth.get_balance(p.address) == before_balance
    assert "signature" not in json.dumps(state) and "raw_transaction" not in json.dumps(state)
    assert p.center.get("/api/history.csv").status_code == 200


def test_ten_calls_exhaust_once_and_amortize_actual_usage(env):
    p = env
    first = buy(p)
    tx = first["transaction_hash"]
    before = p.web3.eth.get_transaction_count(p.address)
    for index in range(10):
        result = use(p, tx, index + 1).json()
        assert result["status"] == 200 and result["body"]["pack"]["used"] == index + 1
    exhausted = use(p, tx, 11).json()
    assert exhausted["status"] == 403 and exhausted["body"]["error"]["code"] == "PACK_EXHAUSTED"
    state = p.center.get("/api/packs").json()
    assert state["calls_used"] == 10 and state["packs"][0]["remaining"] == 0
    assert state["amortized_gas_per_used_call_wei"] == str(int(first["gas_fee"]["total_fee_wei"]) // 10)
    assert p.web3.eth.get_transaction_count(p.address) == before == 1


def test_paid_rights_survive_revocation_but_new_purchase_blocked(env):
    p = env
    first = buy(p)
    p.contract.functions.revoke(p.policy).transact({"from": p.owner})
    assert use(p, first["transaction_hash"], 1).json()["status"] == 200
    preview = p.center.post("/api/preview", json={}, headers=p.headers).json()
    assert not preview["allowed"] and preview["reasons"][0]["code"] == "REVOKED"
    assert policy_state(p.contract, p.policy)["spent"] == p.price


def test_lost_consumption_response_resumes_same_request(env):
    p = env
    first = buy(p)
    tx = first["transaction_hash"]
    class LoseOnce:
        failed = False
        def get(self, *args, **kwargs):
            return p.transport.get(*args, **kwargs)
        def post(self, path, **kwargs):
            result = p.transport.post(path, **kwargs)
            if path == "/api/packs/use" and not self.failed:
                self.failed = True
                raise httpx.ReadError("Controlled lost response after the unit was consumed")
            return result
        def close(self):
            pass
    p.agent.client = LoseOnce()
    interrupted = use(p, tx, 1).json()
    assert interrupted["status"] == 503 and interrupted["recoverable"] is True
    state = p.center.get("/api/packs").json()
    assert state["calls_used"] == 1 and state["usage_history"][0]["state"] == "pending"
    recovered = use(p, tx, 2).json()  # Agent must reuse unresolved ID 1.
    assert recovered["status"] == 200 and recovered["request_id"] == interrupted["request_id"]
    state = p.center.get("/api/packs").json()
    assert state["calls_used"] == 1 and len(state["usage_history"]) == 1
    assert p.web3.eth.get_transaction_count(p.address) == 1


def test_unknown_or_cross_site_pack_use_rejected(env):
    p = env
    command = {"transaction_hash": "0x" + "11" * 32, "request_id": "0x" + "22" * 32}
    assert p.center.post("/api/pack/use", json=command).status_code == 403
    assert p.center.post("/api/pack/use", json=command,
        headers={**p.headers, "Origin": "https://evil.example"}).status_code == 403
    assert p.center.post("/api/pack/use", json=command, headers=p.headers).status_code == 404
    assert p.center.post("/api/pack/use", json={**command, "units": 999}, headers=p.headers).status_code == 422
    assert not p.agent.journal_path.exists()


def test_accepted_payment_with_lost_broadcast_response_keeps_recovery_visible(env, monkeypatch):
    p = env
    original = p.web3.eth.send_raw_transaction
    def uncertain(raw):
        original(raw)
        raise TimeoutError("Node accepted the payment but its response was lost")
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", uncertain)
    offered = p.center.post("/api/preview", json={}, headers=p.headers).json()
    first = p.center.post("/api/pay", json={"preview_id": offered["preview_id"]}, headers=p.headers).json()
    assert first["status"] == 503
    state = p.center.get("/api/packs")
    assert state.status_code == 200
    assert state.json()["pending_purchases"][0]["transaction_hash"] == first["transaction_hash"]
    assert state.json()["unavailable_packs"] == [first["transaction_hash"]]
    assert state.json()["calls_used"] is None
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", original)
    restored = p.center.post("/api/recover", json={"transaction_hash": first["transaction_hash"]}, headers=p.headers).json()
    assert restored["status"] == 200 and restored["transaction_hash"] == first["transaction_hash"]
    assert p.center.get("/api/packs").json()["packs"][0]["remaining"] == 10
    assert p.web3.eth.get_transaction_count(p.address) == 1
