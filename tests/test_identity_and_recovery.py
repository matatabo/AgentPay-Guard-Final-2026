"""Strict role configuration and recovery of committed payments. Author: MU JIAN."""
import base64
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from agentpay.api import create_app
from agentpay.client import PaymentAgent
from agentpay.crypto import generate_key, load_private_key, load_public_key, public_key_b64, sign_payload
from agentpay.engine import PaymentEngine
from scripts.init_identities import initialize_identities


class Clock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now


@pytest.fixture
def strict_env(tmp_path):
    initialize_identities(tmp_path)
    clock = Clock()
    app = create_app(tmp_path / "server", clock=clock)
    principal = load_private_key(tmp_path / "principal" / "principal.pem")
    agent = load_private_key(tmp_path / "agent" / "agent.pem")
    with TestClient(app, base_url="http://localhost") as client:
        yield app, client, clock, principal, agent, tmp_path


def authorize(client, clock, principal, agent):
    policy = {"policy_id": str(uuid4()), "principal_id": "principal-demo", "agent_id": "agent-demo",
              "agent_public_key": public_key_b64(agent), "recipient": "merchant-demo",
              "resource": "/paid/insight", "currency": "SIM", "spending_cap": 60,
              "per_payment_cap": 30, "valid_from": clock.now, "expires_at": clock.now + 3600}
    response = client.post("/api/delegations", json=sign_payload(principal, policy, "delegation:v1"))
    assert response.status_code == 201, response.text
    return policy


def payment_proof(client, clock, agent, policy):
    quote = client.get("/paid/insight").json()["payment_required"]
    payload = {"policy_id": policy["policy_id"], "agent_id": policy["agent_id"],
               "request_id": str(uuid4()), "challenge_id": quote["challenge_id"],
               "recipient": quote["recipient"], "resource": quote["resource"],
               "currency": quote["currency"], "amount": quote["amount"], "issued_at": clock.now}
    return sign_payload(agent, payload, "payment:v1")


def send(client, proof):
    encoded = base64.b64encode(json.dumps(proof).encode()).decode()
    return client.get("/paid/insight", headers={"X-Agent-Payment": encoded})


def query(client, clock, agent, policy, request_id):
    payload = {"policy_id": policy["policy_id"], "agent_id": policy["agent_id"],
               "request_id": request_id, "issued_at": clock.now}
    return client.post("/api/receipts/query", json=sign_payload(agent, payload, "receipt-query:v1"))


def test_initializer_never_overwrites_and_exposes_only_role_credentials(tmp_path):
    initialize_identities(tmp_path)
    original = (tmp_path / "principal" / "principal.pem").read_bytes()
    with pytest.raises(FileExistsError):
        initialize_identities(tmp_path)
    assert (tmp_path / "principal" / "principal.pem").read_bytes() == original
    assert {path.name for path in (tmp_path / "principal").iterdir()} == {"principal.pem", "agent.pub"}
    assert {path.name for path in (tmp_path / "agent").iterdir()} == {"agent.pem"}
    assert {path.name for path in (tmp_path / "server").iterdir()} == {"principal.pub"}
    assert public_key_b64(load_public_key(tmp_path / "principal" / "agent.pub")) == public_key_b64(load_private_key(tmp_path / "agent" / "agent.pem"))


def test_strict_server_never_invokes_private_key_loading(tmp_path, monkeypatch):
    initialize_identities(tmp_path)
    def forbidden(*args, **kwargs):
        raise AssertionError("Strict server attempted to load or generate a private key")
    monkeypatch.setattr(PaymentEngine, "_load_key", forbidden)
    app = create_app(tmp_path / "server")
    assert not hasattr(app.state.engine, "principal_key")
    assert not hasattr(app.state.engine, "agent_key")
    assert not list((tmp_path / "server").glob("*.pem"))
    with TestClient(app, base_url="http://localhost") as client:
        assert client.post("/api/demo/authorize", headers={"X-Demo-Request": "1"}, json={}).status_code == 404


def test_strict_server_missing_public_key_fails_without_creating_identity(tmp_path):
    with pytest.raises(FileNotFoundError, match="Principal public key is missing"):
        create_app(tmp_path)
    assert not list(tmp_path.rglob("*.pem"))
    assert not (tmp_path / "ledger.sqlite3").exists()


def test_strict_server_rejects_old_shared_private_key_directory(tmp_path):
    (tmp_path / "principal.pem").write_text("old demo private key", encoding="utf-8")
    with pytest.raises(ValueError, match="contains demo private keys"):
        create_app(tmp_path)


def test_recovery_preserves_original_result_without_new_spend_and_survives_restart(strict_env):
    app, client, clock, principal, agent, root = strict_env
    policy = authorize(client, clock, principal, agent)
    proof = payment_proof(client, clock, agent, policy)
    original = send(client, proof).json()
    request_id = proof["payload"]["request_id"]
    assert send(client, proof).status_code == 409  # Recovery never turns a replay into a new payment.
    assert query(client, clock, generate_key(), policy, request_id).status_code == 403
    assert query(client, clock, agent, policy, "unknown-request").status_code == 404
    clock.now += 4000  # Querying a settled record is permitted after authorization expiry.
    restarted = create_app(root / "server", clock=clock)
    with TestClient(restarted, base_url="http://localhost") as fresh:
        for _ in range(2):
            recovered = query(fresh, clock, agent, policy, request_id)
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["receipt"] == original["receipt"]
            assert recovered.json()["data"] == original["data"]
            assert recovered.json()["new_payment"] is False
            assert recovered.json()["replayed"] is True
        state = fresh.get("/api/state").json()
        assert state["policies"][0]["spent"] == 25
        assert state["totals"]["spent"] == 25
        assert state["totals"]["accepted"] == 1


def test_recovery_requires_query_domain_and_current_agent_signature(strict_env):
    _, client, clock, principal, agent, _ = strict_env
    policy = authorize(client, clock, principal, agent)
    proof = payment_proof(client, clock, agent, policy)
    assert send(client, proof).status_code == 200
    payload = {"policy_id": policy["policy_id"], "agent_id": policy["agent_id"],
               "request_id": proof["payload"]["request_id"], "issued_at": clock.now}
    wrong_domain = client.post("/api/receipts/query", json=sign_payload(agent, payload, "payment:v1"))
    assert wrong_domain.status_code == 403
    payload["issued_at"] -= 61
    stale = client.post("/api/receipts/query", json=sign_payload(agent, payload, "receipt-query:v1"))
    assert stale.status_code == 403
    assert stale.json()["error"]["code"] == "STALE_RECEIPT_QUERY"


def test_lost_http_response_is_recovered_after_agent_restart(strict_env, monkeypatch):
    _, client, clock, principal, key, root = strict_env
    policy = authorize(client, clock, principal, key)
    monkeypatch.setattr("agentpay.client.time.time", clock)
    completed = []
    def transport(request):
        response = client.request(request.method, str(request.url), headers=dict(request.headers), content=request.content)
        if request.method == "GET" and "x-agent-payment" in request.headers:
            assert response.status_code == 200
            completed.append(response.json())
            raise httpx.ReadError("Simulated response loss after settlement", request=request)
        return httpx.Response(response.status_code, json=response.json(), request=request)
    payer = PaymentAgent("http://localhost", root / "agent" / "agent.pem")
    payer.client.close()
    payer.client = httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(transport))
    with pytest.raises(httpx.ReadError):
        payer.pay(policy["policy_id"])
    payer.close()
    restarted_agent = PaymentAgent("http://localhost", root / "agent" / "agent.pem")
    restarted_agent.client.close()
    restarted_agent.client = httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(transport))
    try:
        recovered = restarted_agent.recover(policy["policy_id"])
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["receipt"] == completed[0]["receipt"]
        assert recovered.json()["data"] == completed[0]["data"]
        assert client.get("/api/state").json()["totals"]["spent"] == 25
        assert len(completed) == 1
    finally:
        restarted_agent.close()


@pytest.mark.parametrize("envelope", [{}, {"payload": [], "signature": "x"},
                                      {"payload": {}, "signature": 42},
                                      {"payload": {}, "signature": "x", "extra": 1}])
def test_malformed_envelope_classification_matches_payment_and_query(strict_env, envelope):
    _, client, _, _, _, _ = strict_env
    assert send(client, envelope).json()["error"]["code"] == "MALFORMED_PROOF"
    for endpoint in ("/api/delegations", "/api/delegations/example/revoke", "/api/receipts/query"):
        response = client.post(endpoint, json=envelope)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "MALFORMED_PROOF"
