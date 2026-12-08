"""Behavior and adversarial tests for the local delegated-payment prototype.

The public HTTP interface is exercised with real Ed25519 signatures and a fresh
SQLite database per test. No network, paid model, or real funds are required.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import uuid

from fastapi.testclient import TestClient
import pytest

from agentpay.api import create_app
from agentpay.crypto import generate_key, public_key_b64, sign_payload


DEMO_HEADERS = {"X-Demo-Request": "1"}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path):
    clock = Clock()
    app = create_app(tmp_path, clock=clock, enable_demo=True)
    with TestClient(app, base_url="http://localhost") as client:
        yield app, client, clock, tmp_path


def policy_payload(app, clock, **changes):
    payload = {
        "policy_id": str(uuid.uuid4()),
        "principal_id": "principal-demo",
        "agent_id": "agent-demo",
        "agent_public_key": public_key_b64(app.state.engine.agent_key),
        "recipient": "merchant-demo",
        "resource": "/paid/insight",
        "currency": "SIM",
        "spending_cap": 60,
        "per_payment_cap": 30,
        "valid_from": clock.now - 1,
        "expires_at": clock.now + 3600,
    }
    payload.update(changes)
    return payload


def register(app, client, clock, **changes):
    payload = policy_payload(app, clock, **changes)
    envelope = sign_payload(app.state.engine.principal_key, payload, "delegation:v1")
    response = client.post("/api/delegations", json=envelope)
    assert response.status_code in (200, 201), response.text
    return payload, envelope


def make_proof(app, client, clock, policy, *, key=None, **changes):
    response = client.get("/paid/insight")
    assert response.status_code == 402, response.text
    challenge = response.json()["payment_required"]
    payload = {
        "policy_id": policy["policy_id"],
        "agent_id": policy["agent_id"],
        "request_id": str(uuid.uuid4()),
        "challenge_id": challenge["challenge_id"],
        "recipient": challenge["recipient"],
        "resource": challenge["resource"],
        "amount": challenge["amount"],
        "currency": challenge["currency"],
        "issued_at": clock.now,
    }
    payload.update(changes)
    envelope = sign_payload(key or app.state.engine.agent_key, payload, "payment:v1")
    return payload, envelope


def send_proof(client, envelope):
    value = base64.b64encode(json.dumps(envelope, separators=(",", ":")).encode()).decode()
    return client.get("/paid/insight", headers={"X-Agent-Payment": value})


def pay(app, client, clock, policy, **changes):
    _, envelope = make_proof(app, client, clock, policy, **changes)
    return send_proof(client, envelope)


def state_policy(client, policy_id):
    response = client.get("/api/state")
    assert response.status_code == 200
    return next(p for p in response.json()["policies"] if p["policy_id"] == policy_id)


def revoke(app, client, clock, policy, *, key=None, **changes):
    payload = {
        "policy_id": policy["policy_id"],
        "principal_id": policy["principal_id"],
        "request_id": str(uuid.uuid4()),
        "issued_at": clock.now,
    }
    payload.update(changes)
    envelope = sign_payload(key or app.state.engine.principal_key, payload, "revoke:v1")
    return client.post(f"/api/delegations/{policy['policy_id']}/revoke", json=envelope), envelope


def assert_rejected(response, code=None):
    assert 400 <= response.status_code < 500, response.text
    if code is not None:
        assert response.json()["error"]["code"] == code, response.text


def test_health_and_402_challenge(env):
    _, client, clock, _ = env
    assert client.get("/health").json() == {"status": "ok", "mode": "local-simulation"}
    response = client.get("/paid/insight")
    assert response.status_code == 402
    challenge = response.json()["payment_required"]
    assert challenge["amount"] == 25
    assert challenge["currency"] == "SIM"
    assert challenge["resource"] == "/paid/insight"
    assert clock.now < challenge["expires_at"] <= clock.now + 120
    assert client.get("/paid/insight").json()["payment_required"]["challenge_id"] != challenge["challenge_id"]


def test_success_is_charged_once_and_audited(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert pay(app, client, clock, policy).status_code == 200
    state = state_policy(client, policy["policy_id"])
    assert state["spent"] == 25
    assert state["remaining"] == 35
    audit = client.get("/api/state").json()["audit"]
    assert any(a["policy_id"] == policy["policy_id"] and a["event"] == "payment"
               and a["decision"] == "accepted" and a["amount"] == 25 for a in audit)


def test_total_cap_rejection_does_not_debit(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert [pay(app, client, clock, policy).status_code for _ in range(2)] == [200, 200]
    response = pay(app, client, clock, policy)
    assert response.status_code == 403
    assert_rejected(response, "BUDGET_EXCEEDED")
    state = state_policy(client, policy["policy_id"])
    assert (state["spent"], state["remaining"]) == (50, 10)
    audit = client.get("/api/state").json()["audit"]
    assert any(a["policy_id"] == policy["policy_id"] and a["reason"] == "BUDGET_EXCEEDED"
               and a["decision"] == "denied" for a in audit)


def test_exact_budget_boundary_is_allowed(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock, spending_cap=50)
    assert [pay(app, client, clock, policy).status_code for _ in range(2)] == [200, 200]
    assert state_policy(client, policy["policy_id"])["remaining"] == 0
    assert_rejected(pay(app, client, clock, policy), "BUDGET_EXCEEDED")


def test_per_payment_cap_is_separate_from_total_budget(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock, spending_cap=100, per_payment_cap=20)
    assert_rejected(pay(app, client, clock, policy))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


def test_revocation_blocks_an_already_issued_challenge(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert pay(app, client, clock, policy).status_code == 200
    _, proof = make_proof(app, client, clock, policy)
    response, _ = revoke(app, client, clock, policy)
    assert response.status_code == 200, response.text
    assert_rejected(send_proof(client, proof), "REVOKED")
    state = state_policy(client, policy["policy_id"])
    assert state["revoked"] is True
    assert state["spent"] == 25


def test_expiry_boundary_is_exclusive(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock, expires_at=clock.now + 10)
    clock.now += 10
    assert_rejected(pay(app, client, clock, policy), "EXPIRED")
    assert state_policy(client, policy["policy_id"])["spent"] == 0


def test_authorization_cannot_be_used_before_valid_from(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock, valid_from=clock.now + 10)
    assert_rejected(pay(app, client, clock, policy))
    clock.now += 10
    assert pay(app, client, clock, policy).status_code == 200


def test_replayed_proof_is_not_double_charged(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    _, proof = make_proof(app, client, clock, policy)
    assert send_proof(client, proof).status_code == 200
    replay = send_proof(client, proof)
    assert replay.status_code == 409
    assert_rejected(replay, "REPLAY")
    assert state_policy(client, policy["policy_id"])["spent"] == 25


def test_request_id_cannot_be_reused_with_fresh_challenge(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    payload, proof = make_proof(app, client, clock, policy)
    assert send_proof(client, proof).status_code == 200
    assert_rejected(pay(app, client, clock, policy, request_id=payload["request_id"]), "REPLAY")
    assert state_policy(client, policy["policy_id"])["spent"] == 25


def test_challenge_cannot_be_reused_with_fresh_request_id(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    payload, proof = make_proof(app, client, clock, policy)
    assert send_proof(client, proof).status_code == 200
    payload["request_id"] = str(uuid.uuid4())
    second = sign_payload(app.state.engine.agent_key, payload, "payment:v1")
    assert_rejected(send_proof(client, second))
    assert state_policy(client, policy["policy_id"])["spent"] == 25


def test_principal_signature_binds_policy_terms(env):
    app, client, clock, _ = env
    payload = policy_payload(app, clock)
    envelope = sign_payload(app.state.engine.principal_key, payload, "delegation:v1")
    tampered = copy.deepcopy(envelope)
    tampered["payload"]["spending_cap"] = 6000
    assert_rejected(client.post("/api/delegations", json=tampered))
    assert client.get("/api/state").json()["policies"] == []


def test_self_declared_untrusted_principal_cannot_issue_authority(env):
    app, client, clock, _ = env
    payload = policy_payload(app, clock)
    envelope = sign_payload(generate_key(), payload, "delegation:v1")
    assert_rejected(client.post("/api/delegations", json=envelope))
    assert client.get("/api/state").json()["policies"] == []


def test_different_agent_key_cannot_spend(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    _, proof = make_proof(app, client, clock, policy, key=generate_key())
    assert_rejected(send_proof(client, proof))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


def test_payment_signature_binds_amount(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    _, proof = make_proof(app, client, clock, policy)
    proof["payload"]["amount"] = 1
    assert_rejected(send_proof(client, proof))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


def test_signatures_are_bound_to_their_operation_domain(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    payload, _ = make_proof(app, client, clock, policy)
    wrong_domain = sign_payload(app.state.engine.agent_key, payload, "delegation:v1")
    assert_rejected(send_proof(client, wrong_domain))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


@pytest.mark.parametrize("field,value", [
    ("recipient", "attacker-merchant"),
    ("resource", "/paid/other"),
    ("currency", "USD"),
    ("agent_id", "different-agent"),
    ("amount", 1),
    ("amount", 26),
])
def test_even_signed_payments_must_match_authorized_scope_and_price(env, field, value):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert_rejected(pay(app, client, clock, policy, **{field: value}))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


@pytest.mark.parametrize("value", [-25, 0, 25.0, True, "25"])
def test_payment_amount_requires_positive_integer(env, value):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert_rejected(pay(app, client, clock, policy, amount=value))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


@pytest.mark.parametrize("offset", [-61, 61])
def test_stale_and_future_signed_payment_intents_rejected(env, offset):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    assert_rejected(pay(app, client, clock, policy, issued_at=clock.now + offset))


def test_expired_challenge_cannot_be_refreshed_by_resigning(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    payload, _ = make_proof(app, client, clock, policy)
    clock.now += 121
    payload["issued_at"] = clock.now
    proof = sign_payload(app.state.engine.agent_key, payload, "payment:v1")
    assert_rejected(send_proof(client, proof))
    assert state_policy(client, policy["policy_id"])["spent"] == 0


def test_malformed_payment_header_is_a_client_error(env):
    _, client, _, _ = env
    assert_rejected(client.get("/paid/insight", headers={"X-Agent-Payment": "not-valid-base64!"}))


def test_deeply_nested_payment_json_is_rejected_without_server_error(env):
    _, client, _, _ = env
    raw = '{"payload":' + '[' * 1100 + '0' + ']' * 1100 + ',"signature":"x"}'
    value = base64.b64encode(raw.encode()).decode()
    assert_rejected(client.get("/paid/insight", headers={"X-Agent-Payment": value}), "MALFORMED_PROOF")


def test_only_principal_can_revoke_and_revocation_nonce_cannot_replay(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    response, _ = revoke(app, client, clock, policy, key=app.state.engine.agent_key)
    assert_rejected(response)
    assert state_policy(client, policy["policy_id"])["revoked"] is False
    response, envelope = revoke(app, client, clock, policy)
    assert response.status_code == 200
    replay = client.post(f"/api/delegations/{policy['policy_id']}/revoke", json=envelope)
    assert_rejected(replay)


def test_old_policy_registration_cannot_reset_spending_or_revocation(env):
    app, client, clock, _ = env
    policy, envelope = register(app, client, clock)
    assert pay(app, client, clock, policy).status_code == 200
    assert revoke(app, client, clock, policy)[0].status_code == 200
    assert_rejected(client.post("/api/delegations", json=envelope))
    state = state_policy(client, policy["policy_id"])
    assert state["spent"] == 25
    assert state["revoked"] is True


def test_concurrent_payments_cannot_overspend_total_budget(env):
    app, client, clock, _ = env
    policy, _ = register(app, client, clock)
    proofs = [make_proof(app, client, clock, policy)[1] for _ in range(12)]
    with ThreadPoolExecutor(max_workers=12) as executor:
        responses = list(executor.map(lambda proof: send_proof(client, proof), proofs))
    assert sum(r.status_code == 200 for r in responses) == 2
    assert sum(r.status_code == 403 for r in responses) == 10
    assert all(r.status_code != 500 for r in responses)
    state = state_policy(client, policy["policy_id"])
    assert (state["spent"], state["remaining"]) == (50, 10)


def test_restart_preserves_keys_spend_and_revocation(env):
    app, client, clock, data_dir = env
    policy, envelope = register(app, client, clock)
    assert pay(app, client, clock, policy).status_code == 200
    assert revoke(app, client, clock, policy)[0].status_code == 200
    public_before = app.state.engine.trusted_principal_public_key
    second_app = create_app(data_dir, clock=clock, enable_demo=True)
    with TestClient(second_app, base_url="http://localhost") as restarted:
        assert second_app.state.engine.trusted_principal_public_key == public_before
        state = state_policy(restarted, policy["policy_id"])
        assert (state["spent"], state["remaining"], state["revoked"]) == (25, 35, True)
        assert_rejected(restarted.post("/api/delegations", json=envelope))
        assert_rejected(pay(second_app, restarted, clock, policy), "REVOKED")


def test_restart_does_not_forget_consumed_payment_nonce(env):
    app, client, clock, data_dir = env
    policy, _ = register(app, client, clock)
    _, proof = make_proof(app, client, clock, policy)
    assert send_proof(client, proof).status_code == 200
    second_app = create_app(data_dir, clock=clock, enable_demo=True)
    with TestClient(second_app, base_url="http://localhost") as restarted:
        assert_rejected(send_proof(restarted, proof), "REPLAY")
        assert state_policy(restarted, policy["policy_id"])["spent"] == 25


def test_demo_controls_require_explicit_local_request_header(env):
    _, client, _, _ = env
    response = client.post("/api/demo/authorize", json={
        "spending_cap": 60, "per_payment_cap": 30, "valid_for_seconds": 3600,
    })
    assert_rejected(response)
    assert client.get("/api/state").json()["policies"] == []


def test_demo_controls_reject_foreign_origin(env):
    _, client, _, _ = env
    headers = {**DEMO_HEADERS, "Origin": "https://untrusted.example"}
    response = client.post("/api/demo/authorize", headers=headers, json={
        "spending_cap": 60, "per_payment_cap": 30, "valid_for_seconds": 3600,
    })
    assert_rejected(response)
    assert client.get("/api/state").json()["policies"] == []


def test_foreign_host_header_is_rejected_against_dns_rebinding(env):
    _, client, _, _ = env
    response = client.get("/api/state", headers={"Host": "attacker.example"})
    assert response.status_code == 403
    assert_rejected(response, "LOCAL_ONLY")


@pytest.mark.parametrize("name", ["happy", "over_limit", "revoked", "expired", "replay"])
def test_presentable_demo_scenarios_are_backed_by_real_checks(env, name):
    _, client, _, _ = env
    response = client.post("/api/demo/scenario", headers=DEMO_HEADERS, json={"name": name})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["passed"] is True, result
    assert result["name"] == name
    assert result["steps"]


def test_demo_controls_can_be_disabled(tmp_path):
    from scripts.init_identities import initialize_identities
    initialize_identities(tmp_path)
    app = create_app(tmp_path / "server", clock=Clock())
    with TestClient(app, base_url="http://localhost") as client:
        assert_rejected(client.post("/api/demo/authorize", headers=DEMO_HEADERS, json={
            "spending_cap": 60, "per_payment_cap": 30, "valid_for_seconds": 3600,
        }))


