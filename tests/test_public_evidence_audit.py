"""The independent auditor must reject signing/sending before any RPC transport."""
import pytest
from web3 import HTTPProvider

from scripts.verify_public_evidence import ReadOnlyProvider


@pytest.mark.parametrize("method", ["eth_sendRawTransaction", "eth_sendTransaction",
    "eth_signTransaction", "eth_sign", "personal_sign"])
def test_transaction_and_signing_rpc_methods_never_reach_transport(monkeypatch, method):
    monkeypatch.setattr(HTTPProvider, "make_request",
        lambda *args: pytest.fail("Disallowed audit RPC reached transport"))
    provider = ReadOnlyProvider("https://example.invalid")
    with pytest.raises(ValueError, match="prohibits non-read RPC"):
        provider.make_request(method, ["private-signed-payload"])


def test_mixed_batch_is_rejected_before_any_read_or_send_is_transmitted(monkeypatch):
    monkeypatch.setattr(HTTPProvider, "make_batch_request",
        lambda *args: pytest.fail("Mixed audit batch reached transport"))
    provider = ReadOnlyProvider("https://example.invalid")
    with pytest.raises(ValueError, match="prohibits non-read RPC"):
        provider.make_batch_request([("eth_blockNumber", []), ("eth_sendRawTransaction", ["payload"])])


def test_allowed_public_balance_read_is_forwarded_without_changing_arguments(monkeypatch):
    calls = []
    def transport(self, method, params):
        calls.append((method, params))
        return {"jsonrpc": "2.0", "id": 1, "result": "0x1"}
    monkeypatch.setattr(HTTPProvider, "make_request", transport)
    provider = ReadOnlyProvider("https://example.invalid")
    params = ["0x" + "11" * 20, "0x123"]
    assert provider.make_request("eth_getBalance", params)["result"] == "0x1"
    assert calls == [("eth_getBalance", params)]
