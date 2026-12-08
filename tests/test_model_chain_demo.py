"""Offline model choices execute actual Solidity through a real HTTP gateway."""
import json

from agentpay.model_agent import ResponsesModel
from scripts.demo_model_chain import run_demo


def test_model_tools_local_evm_budget_and_revocation_without_provider_call(tmp_path, monkeypatch):
    def forbidden_provider(*args, **kwargs):
        raise AssertionError("The offline local EVM demo must never construct a live provider")
    monkeypatch.setattr(ResponsesModel, "__init__", forbidden_provider)
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-unused-credential")
    report = run_demo(runtime_parent=tmp_path)
    assert report["passed"] is True
    assert [item["status"] for item in report["budget_run"]["attempts"]] == [200, 200, 403]
    assert report["revocation"]["after"]["attempts"][0]["body"]["error"]["code"] == "REVOKED"
    assert int(report["revocation"]["remaining_at_revocation_wei"]) >= int(report["price_wei"])
    assert report["verified_delivery_count"] == 3
    assert int(report["merchant_gain_wei"]) == 3 * int(report["price_wei"])
    purchases = [item for item in report["local_transaction_receipts"] if "purchase" in item["name"]]
    assert len(purchases) == 3 and all(item["status"] == 1 for item in purchases)
    assert all(attempt["body"]["receipt"]["settlement"] == "local-evm"
               for attempt in report["budget_run"]["attempts"] if attempt["status"] == 200)
    assert report["live_provider_run"] is False and report["public_chain_transactions"] == []
    assert any("share the in-process PyEVM backend" in item for item in report["limits"])
    rendered = json.dumps(report)
    assert "raw_transaction" not in rendered and "PRIVATE KEY" not in rendered
    assert "sentinel-unused-credential" not in rendered
