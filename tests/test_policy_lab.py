"""Real policy-control outcomes and the new fixed-scenario API boundary."""
import json

from fastapi.testclient import TestClient
import pytest

from agentpay.feedback_lab import create_feedback_app
from agentpay.policy_lab import run_policy_scenario


@pytest.mark.parametrize("scenario,purchases,remaining,code,guard", [
    ("budget_limit", 2, 5 * 10**11, "BUDGET_EXCEEDED", "BUDGET_EXCEEDED"),
    ("per_payment_limit", 0, 3 * 10**12, "BUDGET_EXCEEDED", "PER_PAYMENT_LIMIT"),
    ("expired_policy", 0, 3 * 10**12, "EXPIRED_OR_NOT_STARTED", "EXPIRED"),
])
def test_policy_case_executes_real_guard_and_blocks_without_signing(
        tmp_path, scenario, purchases, remaining, code, guard):
    result = run_policy_scenario(scenario, runtime_parent=tmp_path)
    assert result["passed"] and all(c["passed"] for c in result["checks"])
    assert result["mode"] == "local-evm" and result["public_chain_transactions"] == []
    assert result["live_provider_run"] is False and result["policy"]["revoked"] is False
    outcome = result["outcome"]
    assert outcome["purchases_succeeded"] == purchases
    assert outcome["denial_code"] == code and outcome["new_purchase_status"] == 403
    assert int(outcome["remaining_wei"]) == remaining
    assert int(outcome["merchant_gain_wei"]) == int(outcome["spent_wei"]) == purchases * 10**12
    assert outcome["spend_broadcasts"] == outcome["agent_nonce_delta"] == purchases
    assert outcome["denied_nonce_delta"] == outcome["denied_spend_broadcasts"] == 0
    assert result["contract_probe"] == {"method": "eth_call", "expected_revert_reason": guard,
                                       "guard_confirmed": True, "transaction_created": False}
    assert len(result["transactions"]) == purchases + 2
    assert all(t["status"] == 1 for t in result["transactions"])
    assert result["attempts"][-1]["transaction_hash"] is None
    if purchases:
        accepted = [a["transaction_hash"] for a in result["attempts"] if a["status"] == 200]
        assert len(set(accepted)) == purchases
    if scenario == "expired_policy":
        assert result["policy"]["observed_timestamp"] >= result["policy"]["expires_at"]
    assert "private_key" not in json.dumps(result) and "raw_transaction" not in json.dumps(result)


def test_policy_api_executes_a_real_case_with_existing_origin_boundary(tmp_path):
    with TestClient(create_feedback_app(runtime_parent=tmp_path), base_url="http://127.0.0.1") as client:
        response = client.post("/api/policy/run", json={"scenario": "per_payment_limit"})
        assert response.status_code == 200 and response.json()["passed"]
        assert response.json()["outcome"]["purchases_succeeded"] == 0
        assert response.headers["cache-control"] == "no-store"
        denied = client.post("/api/policy/run", headers={"Origin": "https://example.invalid"},
                             json={"scenario": "budget_limit"})
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "ORIGIN_REJECTED"
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize("body", [
    {"scenario": "payment_first"},
    {"scenario": "budget_limit", "cap_wei": "999999"},
    {"scenario": "expired_policy", "rpc_url": "https://example.invalid"},
])
def test_policy_api_rejects_unapproved_scenarios_or_overrides_without_runtime(tmp_path, body):
    with TestClient(create_feedback_app(runtime_parent=tmp_path), base_url="http://127.0.0.1") as client:
        assert client.post("/api/policy/run", json=body).status_code == 422
    assert not any(tmp_path.iterdir())


def test_unknown_direct_policy_case_has_no_runtime_side_effect(tmp_path):
    with pytest.raises(ValueError, match="Unknown policy scenario"):
        run_policy_scenario("custom", runtime_parent=tmp_path)
    assert not any(tmp_path.iterdir())
