"""Purchase-center integration and signing boundaries. Author: MU JIAN."""
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.agent_center import create_center_app
from agentpay.chain_api import RESOURCE_HASH, create_chain_app
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract, policy_state
from agentpay.fee_preview import FeeLimits


@pytest.fixture
def center_env(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    principal, address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, principal)
    policy = web3.to_hex(web3.keccak(text="purchase-center-tests"))
    price = 10**15
    now = int(web3.eth.get_block("latest")["timestamp"])
    contract.functions.grant(policy, address, recipient, price, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": 3 * price})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal, "agent": address, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    gateway = create_chain_app(web3, contract.address, principal, recipient,
        tmp_path / "gateway", price_wei=price, confirmations=1, allow_local_evm=True)
    key = web3.provider.ethereum_tester.backend.account_keys[1].to_bytes()
    with TestClient(gateway) as transport:
        agent = ChainPaymentAgent(web3, config, key, client=transport,
            allow_local_evm=True, journal_path=tmp_path / "agent/payment-journal.json")
        app = create_center_app(agent, policy)
        with TestClient(app, base_url="http://127.0.0.1:8026") as client:
            token = client.get("/api/center").json()["csrf_token"]
            yield SimpleNamespace(web3=web3, contract=contract, policy=policy, price=price,
                principal=principal, address=address, recipient=recipient, key=key,
                agent=agent, app=app, client=client, transport=transport,
                headers={"X-Center-Token": token})


def preview(p):
    response = p.client.post("/api/preview", headers=p.headers, json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["allowed"] is True, body
    return body


def pay(p, offered=None):
    offered = offered or preview(p)
    return p.client.post("/api/pay", headers=p.headers, json={"preview_id": offered["preview_id"]})


def nonce(p):
    return p.web3.eth.get_transaction_count(p.address)


def test_preview_is_unsigned_and_guarded_purchase_idempotent(center_env, monkeypatch):
    p = center_env
    before_nonce, before_balance, before_block = nonce(p), p.web3.eth.get_balance(p.address), p.web3.eth.block_number
    with monkeypatch.context() as guard:
        def unsigned_only(*args, **kwargs):
            raise AssertionError("Preview must not sign or broadcast")
        guard.setattr(p.agent.account, "sign_transaction", unsigned_only)
        guard.setattr(p.web3.eth, "send_raw_transaction", unsigned_only)
        offer = preview(p)
    assert offer["fee"]["complete"] is True
    assert offer["payment_amount_wei"] == str(p.price)
    assert "quote" not in offer and "journal_revision" not in offer
    assert (nonce(p), p.web3.eth.get_balance(p.address), p.web3.eth.block_number) == (before_nonce, before_balance, before_block)
    assert not p.agent.journal_path.exists()
    first = pay(p, offer).json()
    second = pay(p, offer).json()
    assert first == second and first["status"] == 200
    assert nonce(p) == before_nonce + 1
    assert policy_state(p.contract, p.policy)["spent"] == p.price
    history = p.client.get("/api/history").json()
    assert len(history["rows"]) == 1
    assert history["rows"][0]["state"] == "delivered"
    assert history["purchase_total_wei"] == str(p.price)
    assert history["gas_fees"]["total_fee_wei"] == first["gas_fee"]["total_fee_wei"]
    assert p.client.get("/api/history?state=reverted").json()["rows"] == []
    csv = p.client.get("/api/history.csv")
    assert csv.status_code == 200 and csv.text.startswith("\ufeff")
    assert first["transaction_hash"] in csv.text
    rendered = json.dumps([offer, first, history]) + csv.text
    journal = json.loads(p.agent.journal_path.read_text())
    assert journal["entries"][0]["raw_transaction"] not in rendered
    assert "signature" not in rendered and "proof" not in rendered
    assert p.key.hex() not in rendered


def test_parallel_previews_cannot_create_second_purchase(center_env):
    p = center_env
    first, stale = preview(p), preview(p)
    assert pay(p, first).json()["status"] == 200
    before = nonce(p)
    rejected = pay(p, stale)
    assert rejected.status_code == 503
    assert rejected.json()["error"]["code"] == "PAYMENT_NOT_COMPLETED"
    assert nonce(p) == before
    assert len(json.loads(p.agent.journal_path.read_text())["entries"]) == 1


def test_fresh_fee_check_blocks_before_signature(center_env, monkeypatch):
    import agentpay.fee_preview as module
    p = center_env
    offer = preview(p)
    original = module.estimate_transaction_fee
    def expensive(web3, transaction):
        result = original(web3, transaction)
        result["total_fee_wei"] = str(10**20)
        return result
    monkeypatch.setattr(module, "estimate_transaction_fee", expensive)
    def no_signature(*args, **kwargs):
        raise AssertionError("An excessive fee must be rejected before signing")
    monkeypatch.setattr(p.agent.account, "sign_transaction", no_signature)
    before = nonce(p)
    result = pay(p, offer)
    assert result.status_code == 409 and result.json()["error"]["code"] == "FEE_LIMIT_EXCEEDED"
    assert nonce(p) == before and not p.agent.journal_path.exists()


def test_prepared_payment_reverts_after_revocation_and_is_not_replaced(center_env, monkeypatch):
    p = center_env
    offered = preview(p)
    original = p.agent._resume_entry
    def paused(*args, **kwargs):
        raise RuntimeError("Controlled stop after private journal checkpoint")
    monkeypatch.setattr(p.agent, "_resume_entry", paused)
    assert pay(p, offered).status_code == 503
    entry = json.loads(p.agent.journal_path.read_text())["entries"][0]
    assert entry["state"] == "prepared"
    # Merely opening the state center must not submit the prepared transaction.
    before = nonce(p)
    assert p.client.get("/api/history").json()["rows"][0]["state"] == "prepared"
    assert nonce(p) == before
    p.contract.functions.revoke(p.policy).transact({"from": p.principal})
    monkeypatch.setattr(p.agent, "_resume_entry", original)
    result = p.client.post("/api/recover", json={"transaction_hash": entry["transaction_hash"]}, headers=p.headers).json()
    assert result["status"] == 409
    assert result["transaction_hash"] == entry["transaction_hash"]
    assert int(result["gas_fee"]["total_fee_wei"]) > 0
    history = p.client.get("/api/history").json()
    assert history["rows"][0]["state"] == "reverted"
    assert history["purchase_total_wei"] == "0"
    assert history["gas_fees"]["reverted_transaction_count"] == 1
    after = nonce(p)
    assert after == before + 1
    assert p.client.post("/api/recover", json={"transaction_hash": entry["transaction_hash"]}, headers=p.headers).status_code == 409
    assert nonce(p) == after


def test_configured_fee_limit_denies_preview(center_env):
    p = center_env
    app = create_center_app(p.agent, p.policy, limits=FeeLimits(max_fee_wei=0))
    with TestClient(app, base_url="http://127.0.0.1") as client:
        headers = {"X-Center-Token": client.get("/api/center").json()["csrf_token"]}
        result = client.post("/api/preview", json={}, headers=headers).json()
        assert not result["allowed"] and "preview_id" not in result
        assert any(row["code"] == "FEE_LIMIT_EXCEEDED" for row in result["reasons"])
    assert not p.agent.journal_path.exists()


def test_expired_confirmation_and_quote_cannot_pay(center_env, monkeypatch):
    import agentpay.agent_center as module
    p = center_env
    offered = preview(p)
    original_time = module.time
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: original_time.monotonic() + 100))
    result = pay(p, offered)
    assert result.status_code == 410 and result.json()["error"]["code"] == "PREVIEW_EXPIRED"
    assert not p.agent.journal_path.exists()
    monkeypatch.setattr(module, "time", original_time)
    offered = preview(p)
    tester = p.web3.provider.ethereum_tester
    tester.time_travel(int(p.web3.eth.get_block("latest")["timestamp"]) + 1000)
    tester.mine_block()
    before = nonce(p)
    assert pay(p, offered).status_code == 503
    assert nonce(p) == before and not p.agent.journal_path.exists()


def test_paid_delivery_failure_survives_agent_and_center_restart(center_env):
    p = center_env
    class DropDelivery:
        def get(self, *args, **kwargs):
            if kwargs.get("headers", {}).get("X-Agent-Payment"):
                raise httpx.ReadError("controlled outage")
            return p.transport.get(*args, **kwargs)
        def close(self):
            pass
    p.agent.client = DropDelivery()
    first = pay(p).json()
    assert first["status"] == 503 and first["recoverable"] is True
    before = nonce(p)
    history = p.client.get("/api/history").json()
    assert history["rows"][0]["state"] == "settled"
    assert p.client.post("/api/preview", json={}, headers=p.headers).json()["allowed"] is False
    replacement = ChainPaymentAgent(p.web3, p.agent.config, p.key, client=p.transport,
        allow_local_evm=True, journal_path=p.agent.journal_path)
    app = create_center_app(replacement, p.policy)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        headers = {"X-Center-Token": client.get("/api/center").json()["csrf_token"]}
        recovered = client.post("/api/recover", json={"transaction_hash": first["transaction_hash"]}, headers=headers).json()
        assert recovered["status"] == 200 and recovered["transaction_hash"] == first["transaction_hash"]
        assert client.post("/api/pay", json={"preview_id": "unknown-old-preview-000"}, headers=headers).status_code == 410
        assert len(client.get("/api/history").json()["rows"]) == 1
    assert nonce(p) == before and policy_state(p.contract, p.policy)["spent"] == p.price


def test_status_reads_never_broadcast_and_unknown_recovery_rejected(center_env, monkeypatch):
    p = center_env
    def forbidden(*args, **kwargs):
        raise AssertionError("status GET tried to broadcast")
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", forbidden)
    assert p.client.get("/api/center").status_code == 200
    assert p.client.get("/api/history").status_code == 200
    assert p.client.get("/api/history.csv").status_code == 200
    assert p.client.post("/api/recover", json={"transaction_hash": "0x" + "11" * 32}, headers=p.headers).status_code == 404
    assert not p.agent.journal_path.exists()


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example"}, {"Host": "127.0.0.1@evil.example"},
    {"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
])
def test_loopback_origin_boundary(center_env, headers):
    assert center_env.client.get("/api/center", headers=headers).status_code == 403


def test_csrf_json_and_strict_command_boundary(center_env):
    p = center_env
    assert p.client.post("/api/preview", json={}).status_code == 403
    assert p.client.post("/api/preview", json={}, headers={"X-Center-Token": "bad"}).status_code == 403
    assert p.client.post("/api/preview", content="{}", headers=p.headers).status_code == 415
    assert p.client.post("/api/preview", json={"private_key": "no"}, headers=p.headers).status_code == 422
    assert p.client.post("/api/preview", content="x" * 4097,
        headers={**p.headers, "Content-Type": "application/json"}).status_code == 413
    assert not p.agent.journal_path.exists()


def test_security_headers_and_asset_allowlist(center_env):
    p = center_env
    response = p.client.get("/health")
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert p.client.get("/static/agent_center.json").status_code == 404
    assert p.client.get("/openapi.json").status_code == 404


def test_busy_action_does_not_queue_second_payment(center_env, monkeypatch):
    import threading
    p = center_env
    offered = preview(p)
    entered, release = threading.Event(), threading.Event()
    original = p.agent.pay
    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)
    monkeypatch.setattr(p.agent, "pay", delayed)
    results = []
    thread = threading.Thread(target=lambda: results.append(pay(p, offered)))
    thread.start()
    try:
        assert entered.wait(5)
        assert p.client.get("/api/center").json()["busy"] is True
        assert pay(p, offered).status_code == 409
    finally:
        release.set()
        thread.join(5)
    assert results[0].json()["status"] == 200 and nonce(p) == 1
