"""Real strict HTTP smoke coverage for the self-contained model demo."""
import json

import pytest

from scripts.demo_model_agent import main, run_demo


def test_offline_demo_uses_real_strict_http_and_cannot_expand_budget(tmp_path, monkeypatch):
    # An existing provider credential must not turn offline mode into a live run.
    monkeypatch.setenv("OPENAI_API_KEY", "sentinel-must-never-appear-in-evidence")
    report = run_demo(runtime_parent=tmp_path)
    assert report["passed"] is True
    assert report["model_mode"] == "offline-scripted-fixture"
    assert report["live_provider_run"] is False
    assert [attempt["status"] for attempt in report["run"]["attempts"]] == [200, 200, 403]
    assert report["final_ledger"] == {"spent": 50, "remaining": 10}
    assert report["public_chain_transactions"] == []
    rendered = json.dumps(report)
    assert "PRIVATE KEY" not in rendered
    assert "sentinel-must-never-appear-in-evidence" not in rendered


def test_missing_live_credential_does_not_create_payment_identities(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="MISSING_MODEL_API_KEY"):
        run_demo(live=True, runtime_parent=tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_missing_live_credential_writes_explicit_failure_evidence(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    output = tmp_path / "live.json"
    assert main(["--live", "--output", str(output)]) == 2
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["passed"] is False
    assert report["reason"] == "MISSING_MODEL_API_KEY"
    assert report["live_provider_run_completed"] is False
    assert report["public_chain_transactions"] == []
    assert json.loads(capsys.readouterr().out) == report
