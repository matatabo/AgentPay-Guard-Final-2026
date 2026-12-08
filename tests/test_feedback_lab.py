"""Real local-EVM replay outcomes and the dedicated browser API boundary."""
import json

from fastapi.testclient import TestClient
import pytest

from agentpay.feedback_lab import create_feedback_app, run_scenario


@pytest.mark.parametrize("scenario,refund,gain,payment_status", [
    ("payment_first", False, 10**12, 1),
    ("payment_first", True, 10**12, 1),
    ("revocation_first", True, 0, 0),
])
def test_replay_executes_real_bytecode_and_preserves_the_original_purchase(
        tmp_path, scenario, refund, gain, payment_status):
    result = run_scenario(scenario, refund, runtime_parent=tmp_path)
    assert result["passed"] and all(item["passed"] for item in result["checks"])
    assert result["mode"] == "local-evm" and result["live_provider_run"] is False
    assert result["public_chain_transactions"] == []
    outcome = result["outcome"]
    assert int(outcome["merchant_gain_wei"]) == gain
    assert outcome["payment_status"] == payment_status
    assert outcome["spend_broadcasts"] == outcome["agent_nonce_delta"] == 1
    assert outcome["repeat_recovery_nonce_delta"] == 0
    assert outcome["new_purchase_status"] == 403
    assert [item["step"] for item in result["timeline"]] == list(range(1, len(result["timeline"]) + 1))
    events = {item["name"]: item for item in result["transactions"]}
    if scenario == "payment_first":
        assert events["payment"]["block_number"] < events["revoke"]["block_number"]
        assert outcome["first_attempt_status"] == 503
        assert outcome["first_delivery_status"] == outcome["recovery_status"] == 200
        assert outcome["first_delivery_was_recovery"] is False
        assert int(outcome["refunded_wei"]) == (2 * 10**12 if refund else 0)
    else:
        assert events["revoke"]["block_number"] < events["reverted_payment"]["block_number"]
        assert outcome["recovery_status"] == 409 and outcome["first_delivery_status"] is None
        assert outcome["refunded_wei"] == "0" and outcome["refund_unused_applied"] is False
    rendered = json.dumps(result)
    assert "raw_transaction" not in rendered and "private_key" not in rendered
    assert (tmp_path / result["run_id"] / "agent/payment-journal.json").exists()


def test_feedback_api_runs_a_real_isolated_replay(tmp_path):
    with TestClient(create_feedback_app(runtime_parent=tmp_path), base_url="http://127.0.0.1") as client:
        health = client.get("/health")
        assert health.json()["synthetic_funds"] is True
        assert not tmp_path.exists() or not any(tmp_path.iterdir())
        response = client.post("/api/feedback/run", json={"scenario": "payment_first", "refund_unused": True})
    assert response.status_code == 200 and response.json()["passed"]
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("body", [
    {"scenario": "unknown"}, {"scenario": "payment_first", "rpc_url": "https://example.invalid"},
    {"scenario": "payment_first", "refund_unused": "false"},
    {"scenario": "payment_first", "refund_unused": None},
])
def test_feedback_api_rejects_inputs_outside_the_fixed_local_scenarios(tmp_path, body):
    with TestClient(create_feedback_app(runtime_parent=tmp_path), base_url="http://127.0.0.1") as client:
        assert client.post("/api/feedback/run", json=body).status_code == 422
    assert not any(tmp_path.iterdir())


@pytest.mark.parametrize("headers,expected", [
    ({"Host": "evil.example"}, 403),
    ({"Host": "127.0.0.1.evil.example"}, 403),
    ({"Origin": "https://evil.example"}, 403),
    ({"Origin": "http://localhost"}, 403),
    ({"Host": "["}, 400),
])
def test_feedback_api_enforces_loopback_host_and_same_origin(tmp_path, headers, expected):
    with TestClient(create_feedback_app(runtime_parent=tmp_path), base_url="http://127.0.0.1") as client:
        response = client.post("/api/feedback/run", headers=headers, json={"scenario": "payment_first"})
    assert response.status_code == expected
    assert not any(tmp_path.iterdir())


def test_invalid_direct_scenario_does_not_create_runtime(tmp_path):
    with pytest.raises(ValueError, match="Unknown"):
        run_scenario("public_mainnet", runtime_parent=tmp_path)
    assert not any(tmp_path.iterdir())
