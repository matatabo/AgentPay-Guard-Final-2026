"""Bound pack purchases and crash-safe off-chain usage. Author: MU JIAN."""
from concurrent.futures import ThreadPoolExecutor
import copy
import json
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx
import pytest
from web3 import Web3, EthereumTesterProvider

from agentpay.chain_api import RESOURCE, RESOURCE_HASH
from agentpay.evm import deploy_contract, policy_state
from agentpay.prepaid_api import create_prepaid_app
from agentpay.prepaid_client import PrepaidPaymentAgent


@pytest.fixture
def pack_env(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    owner, address, recipient = web3.eth.accounts[:3]
    contract = deploy_contract(web3, owner)
    policy = web3.to_hex(web3.keccak(text="prepaid-client-test"))
    unit = 10**12
    now = int(web3.eth.get_block("latest")["timestamp"])
    contract.functions.grant(policy, address, recipient, 10 * unit, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": owner, "value": 30 * unit})
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": owner, "agent": address, "recipient": recipient,
        "price_wei": str(10 * unit), "confirmations": 1}
    app = create_prepaid_app(web3, contract.address, owner, recipient,
        tmp_path / "gateway", unit_price_wei=unit, pack_units=10,
        confirmations=1, allow_local_evm=True)
    key = web3.provider.ethereum_tester.backend.account_keys[1].to_bytes()
    with TestClient(app) as transport:
        p = SimpleNamespace(web3=web3, contract=contract, config=config, policy=policy,
            unit=unit, key=key, address=address, owner=owner, recipient=recipient,
            app=app, transport=transport, journal=tmp_path / "agent/payment-journal.json",
            usage=tmp_path / "agent/pack-usage.json")
        p.agent = new_agent(p)
        yield p


def new_agent(p, client=None):
    return PrepaidPaymentAgent(p.web3, p.config, p.key, client=client or p.transport,
        unit_price_wei=p.unit, pack_units=10, allow_local_evm=True,
        journal_path=p.journal, usage_journal_path=p.usage)


def buy(p):
    result = p.agent.pay(p.policy)
    assert result["status"] == 200, result
    return result["transaction_hash"]


def test_preview_binds_terms_without_spend_signature(pack_env, monkeypatch):
    p = pack_env
    def forbidden(*args, **kwargs):
        raise AssertionError("preview signed or sent")
    monkeypatch.setattr(p.agent.account, "sign_transaction", forbidden)
    monkeypatch.setattr(p.web3.eth, "send_raw_transaction", forbidden)
    preview = p.agent.preview(p.policy)
    assert preview["allowed"] and preview["purchase_kind"] == "call-pack"
    assert preview["pack_units"] == 10 and preview["unit_price_wei"] == str(p.unit)
    assert preview["quote"]["prepaid_terms"]["total_price_wei"] == str(10 * p.unit)
    assert not p.journal.exists() and not p.usage.exists()


@pytest.mark.parametrize("mutation", ["units", "unit_price", "salt", "missing", "extra", "boolean"])
def test_tampered_terms_cannot_be_signed(pack_env, mutation, monkeypatch):
    p = pack_env
    quote = copy.deepcopy(p.transport.get(RESOURCE, params={"policy_id": p.policy}).json()["payment_required"])
    if mutation == "units":
        quote["prepaid_terms"]["units"] = 9
    elif mutation == "unit_price":
        quote["prepaid_terms"]["unit_price_wei"] = str(p.unit + 1)
    elif mutation == "salt":
        quote["prepaid_terms"]["salt"] = "0x" + "11" * 32
    elif mutation == "missing":
        quote.pop("prepaid_terms")
    elif mutation == "extra":
        quote["prepaid_terms"]["allow_extra"] = True
    else:
        quote["prepaid_terms"]["units"] = True
    def forbidden(*args, **kwargs):
        raise AssertionError("malicious quote was signed")
    monkeypatch.setattr(p.agent.account, "sign_transaction", forbidden)
    with pytest.raises(ValueError):
        p.agent.pay(p.policy, quote=quote)
    assert not p.journal.exists()


def test_one_purchase_allows_ten_calls_without_more_chain_transactions(pack_env):
    p = pack_env
    tx_hash = buy(p)
    before = p.web3.eth.get_transaction_count(p.address)
    balance = p.web3.eth.get_balance(p.address)
    assert p.agent.pack_status(tx_hash)["body"]["pack"]["remaining"] == 10
    assert not p.usage.exists()
    for index in range(10):
        result = p.agent.consume(tx_hash)
        assert result["status"] == 200 and not result["recoverable"]
        assert result["body"]["pack"]["remaining"] == 9 - index
    result = p.agent.consume(tx_hash)
    assert result["status"] == 403 and result["body"]["error"]["code"] == "PACK_EXHAUSTED"
    assert not result["recoverable"]
    assert p.web3.eth.get_transaction_count(p.address) == before == 1
    assert p.web3.eth.get_balance(p.address) == balance
    assert policy_state(p.contract, p.policy)["spent"] == 10 * p.unit
    assert len(json.loads(p.journal.read_text())["entries"]) == 1


def test_same_request_reuses_cached_result_after_restart(pack_env):
    p = pack_env
    tx_hash = buy(p)
    request_id = "0x" + "ab" * 32
    first = p.agent.consume(tx_hash, request_id)
    second = new_agent(p).consume(tx_hash, request_id)
    assert first == second
    assert second["body"]["pack"]["remaining"] == 9
    assert len(new_agent(p).usage_history()) == 1
    assert p.agent.pack_status(tx_hash)["body"]["pack"]["used"] == 1


@pytest.mark.parametrize("after_committed", [False, True])
def test_lost_response_recovers_original_usage_after_restart(pack_env, after_committed):
    p = pack_env
    tx_hash = buy(p)
    class LostResponse:
        def post(self, *args, **kwargs):
            if after_committed:
                p.transport.post(*args, **kwargs)
            raise httpx.ReadError("Controlled response loss")
        def close(self):
            pass
    p.agent.client = LostResponse()
    first = p.agent.consume(tx_hash)
    assert first["status"] == 503 and first["recoverable"]
    replacement = new_agent(p)
    recovered = replacement.consume(tx_hash, "0x" + "ef" * 32)
    assert recovered["status"] == 200 and not recovered["recoverable"]
    assert recovered["request_id"] == first["request_id"]
    assert recovered["body"]["pack"]["remaining"] == 9
    assert len(replacement.usage_history()) == 1
    assert p.web3.eth.get_transaction_count(p.address) == 1


def test_5xx_retains_pending_request_and_history_is_public(pack_env):
    p = pack_env
    tx_hash = buy(p)
    class Failing:
        def post(self, *args, **kwargs):
            return httpx.Response(503, json={"error": {"code": "OUTAGE", "message": "Try same request"},
                                           "signature": "do-not-export"})
        def close(self):
            pass
    p.agent.client = Failing()
    failed = p.agent.consume(tx_hash)
    assert failed["status"] == 503 and failed["recoverable"]
    history = p.agent.usage_history()
    assert history[0]["status"] == 503 and history[0]["state"] == "pending"
    assert "do-not-export" not in json.dumps(history)
    result = new_agent(p).consume(tx_hash)
    assert result["status"] == 200 and result["request_id"] == failed["request_id"]


def test_invalid_response_after_committed_usage_retains_request(pack_env):
    p = pack_env
    tx_hash = buy(p)
    class CorruptResponse:
        def post(self, *args, **kwargs):
            body = p.transport.post(*args, **kwargs).json()
            body["request_id"] = "0x" + "ff" * 32
            return httpx.Response(200, json=body)
        def close(self):
            pass
    p.agent.client = CorruptResponse()
    uncertain = p.agent.consume(tx_hash)
    assert uncertain["status"] == 503 and uncertain["recoverable"]
    recovered = new_agent(p).consume(tx_hash)
    assert recovered["status"] == 200 and recovered["request_id"] == uncertain["request_id"]
    assert recovered["body"]["pack"]["used"] == 1


def test_unknown_or_unsettled_purchase_cannot_authorize_usage(pack_env, monkeypatch):
    p = pack_env
    def forbidden(*args, **kwargs):
        raise AssertionError("Unowned purchase was authenticated")
    monkeypatch.setattr(p.agent.account, "sign_message", forbidden)
    with pytest.raises(ValueError):
        p.agent.pack_status("0x" + "12" * 32)
    with pytest.raises(ValueError):
        p.agent.consume("0x" + "12" * 32)
    assert not p.usage.exists()


def test_usage_journal_network_and_terms_are_bound(pack_env):
    p = pack_env
    tx_hash = buy(p)
    p.agent.consume(tx_hash)
    data = json.loads(p.usage.read_text())
    data["chain_id"] = 1
    p.usage.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="identity"):
        new_agent(p).consume(tx_hash)


def test_usage_export_excludes_private_fields_even_in_cached_response(pack_env):
    p = pack_env
    tx_hash = buy(p)
    result = p.agent.consume(tx_hash)
    data = json.loads(p.usage.read_text())
    entry = data["entries"][0]
    entry["raw_transaction"] = "raw-secret"
    entry["last_result"]["body"]["signature"] = "sig-secret"
    entry["last_result"]["body"]["data"]["private_key"] = "key-secret"
    p.usage.write_text(json.dumps(data))
    history = new_agent(p).usage_history()
    cached = new_agent(p).consume(tx_hash, result["request_id"])
    public = json.dumps([history, cached])
    assert all(secret not in public for secret in ("raw-secret", "sig-secret", "key-secret", p.key.hex()))


def test_concurrent_same_request_across_agent_instances_consumes_once(pack_env):
    p = pack_env
    tx_hash = buy(p)
    request_id = "0x" + "34" * 32
    other = new_agent(p)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda agent: agent.consume(tx_hash, request_id), [p.agent, other]))
    assert results[0] == results[1]
    assert p.agent.pack_status(tx_hash)["body"]["pack"]["used"] == 1
    assert len(p.agent.usage_history()) == 1


def test_paid_rights_survive_revocation_without_new_spend(pack_env):
    p = pack_env
    tx_hash = buy(p)
    p.contract.functions.revoke(p.policy).transact({"from": p.owner})
    assert p.agent.pay(p.policy)["status"] == 403
    assert p.agent.consume(tx_hash)["status"] == 200
    assert p.agent.pack_status(tx_hash)["body"]["pack"]["remaining"] == 9
    assert p.web3.eth.get_transaction_count(p.address) == 1


def test_constructor_rejects_wrong_price_and_shared_journal(pack_env):
    p = pack_env
    with pytest.raises(ValueError, match="fixed pack price"):
        PrepaidPaymentAgent(p.web3, {**p.config, "price_wei": str(p.unit)}, p.key,
            unit_price_wei=p.unit, allow_local_evm=True, client=p.transport)
    with pytest.raises(ValueError, match="separate files"):
        PrepaidPaymentAgent(p.web3, p.config, p.key, unit_price_wei=p.unit,
            allow_local_evm=True, client=p.transport, journal_path=p.journal,
            usage_journal_path=p.journal)
