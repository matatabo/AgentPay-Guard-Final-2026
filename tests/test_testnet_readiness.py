"""Readiness checks must neither sign nor mutate private runtime state."""
import json
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest

from scripts import check_testnet_readiness as readiness


@pytest.fixture
def configured(tmp_path):
    directory = tmp_path / ".runtime" / "chain"
    directory.mkdir(parents=True)
    config = {"chain_id": 84532, "confirmations": 2, "contract": None,
        "principal": "0x" + "11" * 20, "agent": "0x" + "22" * 20,
        "recipient": "0x" + "33" * 20, "price_wei": "1000000000000",
        "rpc_url": "https://example.invalid/rpc?token=PRIVATE_API_TOKEN",
        "unexpected_secret": "MUST_NOT_BE_EXPORTED"}
    public = directory / "public.json"
    public.write_text(json.dumps(config), encoding="utf-8")
    for role in ("principal", "agent"):
        (directory / role).mkdir()
        (directory / role / (role + ".key")).write_bytes(b"PRIVATE_KEY_MUST_NOT_BE_READ")
    (directory / "deployment-journal.json").write_text("PRIVATE_SIGNED_TRANSACTION")
    return public


class FakeRpc:
    def __init__(self, *, chain=84532, principal_balance=10**18, agent_balance=10**18, runtime="0x"):
        self.chain, self.principal_balance, self.agent_balance, self.runtime = chain, principal_balance, agent_balance, runtime
        self.calls = []

    def call(self, method, params):
        assert method in readiness.READ_METHODS
        self.calls.append((method, params))
        if method == "eth_chainId":
            return hex(self.chain)
        if method == "eth_gasPrice":
            return hex(6_000_000)
        if method == "eth_getBalance":
            return hex(self.principal_balance if params[0] == "0x" + "11" * 20 else self.agent_balance)
        if method == "eth_getCode":
            return self.runtime
        raise AssertionError(method)


def run(public, rpc, **kwargs):
    return readiness.inspect(public, rpc_factory=lambda *args, **kw: rpc, **kwargs)


def test_missing_config_does_not_create_runtime_or_contact_rpc(tmp_path):
    absent = tmp_path / ".runtime/chain/public.json"
    report = readiness.inspect(absent, rpc_factory=lambda *a, **kw: pytest.fail("network used"))
    assert report["blockers"] == ["MISSING_PUBLIC_CONFIG"]
    assert not absent.parent.exists()


def test_keys_and_journal_are_not_opened_and_runtime_is_unchanged(configured, monkeypatch):
    original_read = Path.read_text
    original_bytes = Path.read_bytes
    before = {p: original_bytes(p) for p in configured.parent.rglob("*") if p.is_file()}
    def guard(path, *args, **kwargs):
        assert path == configured, "Only public.json should be opened in this check"
        return original_read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", guard)
    monkeypatch.setattr(Path, "read_bytes", lambda *a, **kw: pytest.fail("private bytes opened"))
    report = run(configured, FakeRpc())
    assert report["status"] == "ready_for_deployment_preflight"
    assert {p: original_bytes(p) for p in configured.parent.rglob("*") if p.is_file()} == before
    assert report["keys_read"] is False and report["transactions_sent"] is False
    assert "MUST_NOT_BE_EXPORTED" not in json.dumps(report)
    assert "PRIVATE_API_TOKEN" not in json.dumps(report)


def test_offline_check_never_constructs_rpc(configured):
    report = readiness.inspect(configured, offline=True,
        rpc_factory=lambda *a, **kw: pytest.fail("network used"))
    assert report["status"] == "offline_configuration_checked"
    assert report["rpc_checked"] is False
    assert "balance_wei" not in report["identities"]["principal"]


def test_wrong_public_chain_never_constructs_rpc(configured):
    config = json.loads(configured.read_text())
    config["chain_id"] = 1
    configured.write_text(json.dumps(config))
    report = readiness.inspect(configured, rpc_factory=lambda *a, **kw: pytest.fail("network used"))
    assert report["blockers"] == ["WRONG_CONFIG_CHAIN"]


def test_wrong_rpc_chain_stops_before_balances_or_code(configured):
    rpc = FakeRpc(chain=1)
    report = run(configured, rpc)
    assert report["blockers"] == ["WRONG_RPC_CHAIN"]
    assert rpc.calls == [("eth_chainId", [])]


def test_agent_gas_funding_is_independent_from_funded_principal(configured):
    report = run(configured, FakeRpc(agent_balance=0))
    assert report["status"] == "blocked"
    assert report["blockers"] == ["INSUFFICIENT_AGENT_TEST_ETH"]
    assert report["identities"]["agent"]["balance_wei"] == "0"


def test_remote_public_config_is_not_proof_of_local_signing_keys(configured):
    (configured.parent / "agent/agent.key").unlink()
    report = run(configured, FakeRpc())
    assert report["status"] == "blocked"
    assert "MISSING_AGENT_KEY_FILE" in report["blockers"]


def test_rpc_errors_do_not_export_url_or_response_secrets(configured):
    class BadRpc:
        def call(self, *args):
            raise RuntimeError("PRIVATE_API_TOKEN and PRIVATE_SIGNED_TRANSACTION")
    report = run(configured, BadRpc())
    assert report["blockers"] == ["RPC_OR_ARTIFACT_CHECK_FAILED"]
    assert report["error_type"] == "RuntimeError"
    assert "PRIVATE_" not in json.dumps(report)


def test_rpc_identifies_readiness_client_to_endpoints_that_reject_python_default_ua(monkeypatch):
    def endpoint(request, *, timeout):
        if request.get_header("User-agent") != readiness.USER_AGENT:
            raise HTTPError(request.full_url, 403, "Unidentified client", {}, None)
        assert request.get_header("Content-type") == "application/json"
        assert json.loads(request.data) == {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []}
        return BytesIO(b'{"jsonrpc":"2.0","id":1,"result":"0x14a34"}')
    monkeypatch.setattr(readiness, "urlopen", endpoint)
    assert readiness.ReadOnlyRpc("https://example.invalid").call("eth_chainId", []) == "0x14a34"


def test_http_failure_exports_status_without_url_headers_or_body(configured):
    class ForbiddenRpc:
        def call(self, *args):
            raise HTTPError("https://rpc.invalid/PRIVATE_API_TOKEN", 403,
                "PRIVATE_SIGNED_TRANSACTION", {"secret": "PRIVATE_KEY"}, BytesIO(b"PRIVATE_BODY"))
    report = run(configured, ForbiddenRpc())
    assert report["status"] == "blocked"
    assert report["http_status"] == 403
    assert report["error_type"] == "HTTPError"
    assert "PRIVATE_" not in json.dumps(report)


def test_matching_runtime_is_readiness_and_never_public_transaction_evidence(configured):
    config = json.loads(configured.read_text())
    config["contract"] = "0x" + "44" * 20
    configured.write_text(json.dumps(config))
    artifact = json.loads((readiness.ROOT / "contracts/artifacts/DelegatedPayments.json").read_text())
    rpc = FakeRpc(runtime=artifact["deployedBytecode"])
    report = run(configured, rpc)
    assert report["status"] == "ready_for_demo_review"
    assert report["runtime_code_matches"] is True
    assert report["evidence_kind"] == "testnet_readiness_only"
    assert "transactions" not in report and "passed" not in report
    assert {method for method, _ in rpc.calls} <= readiness.READ_METHODS


def test_wrong_runtime_blocks_demo_readiness(configured):
    config = json.loads(configured.read_text())
    config["contract"] = "0x" + "44" * 20
    configured.write_text(json.dumps(config))
    report = run(configured, FakeRpc(runtime="0x"))
    assert report["blockers"] == ["CONTRACT_RUNTIME_MISMATCH"]
    assert report["status"] == "blocked"


@pytest.mark.parametrize("method", ["eth_sendTransaction", "eth_sendRawTransaction", "eth_sign", "personal_sign"])
def test_rpc_cannot_make_sign_or_send_requests(method, monkeypatch):
    monkeypatch.setattr(readiness, "urlopen", lambda *a, **kw: pytest.fail("network used"))
    with pytest.raises(ValueError, match="read-only allowlist"):
        readiness.ReadOnlyRpc("https://example.invalid").call(method, [])


def test_output_cannot_overwrite_runtime_or_configuration(configured):
    original = configured.read_bytes()
    with pytest.raises(SystemExit) as stopped:
        readiness.main(["--config", str(configured), "--output", str(configured)])
    assert stopped.value.code == 2
    assert configured.read_bytes() == original


def test_private_key_is_rejected_as_config_without_opening_it(configured, monkeypatch):
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("private file opened"))
    report = readiness.inspect(configured.parent / "principal/principal.key")
    assert report["blockers"] == ["PUBLIC_CONFIG_FILENAME_REQUIRED"]
