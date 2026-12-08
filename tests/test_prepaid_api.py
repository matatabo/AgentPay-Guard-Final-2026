"""Prepaid entitlements, authentication and atomic metering. Author: MU JIAN."""
import base64
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from types import SimpleNamespace

from eth_account import Account
from fastapi.testclient import TestClient
import pytest
from web3 import Web3, EthereumTesterProvider
from web3.exceptions import TransactionNotFound

from agentpay.chain_api import RESOURCE, RESOURCE_HASH
from agentpay.chain_client import ChainPaymentAgent
from agentpay.evm import deploy_contract, policy_state
from agentpay.prepaid_api import create_prepaid_app, pack_challenge, usage_message


@pytest.fixture
def env(tmp_path):
    web3 = Web3(EthereumTesterProvider())
    principal, agent, recipient = web3.eth.accounts[:3]
    key = web3.provider.ethereum_tester.backend.account_keys[1].to_bytes()
    contract = deploy_contract(web3, principal)
    policy = web3.to_hex(web3.keccak(text="prepaid-api-tests"))
    now = int(web3.eth.get_block("latest")["timestamp"])
    units, unit_price = 10, 10**12
    total = units * unit_price
    contract.functions.grant(policy, agent, recipient, total, now - 1,
        now + 3600, RESOURCE_HASH).transact({"from": principal, "value": 3 * total})
    directory = tmp_path / "gateway"
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": principal, "agent": agent, "recipient": recipient,
        "price_wei": str(total), "confirmations": 1}
    def new_app(**overrides):
        options = {"unit_price_wei": unit_price, "pack_units": units,
                   "confirmations": 1, "allow_local_evm": True, **overrides}
        return create_prepaid_app(web3, contract.address, principal, recipient, directory, **options)
    app = new_app()
    with TestClient(app) as client:
        payer = ChainPaymentAgent(web3, config, key, client=client,
            allow_local_evm=True, journal_path=tmp_path / "agent/payment-journal.json")
        yield SimpleNamespace(web3=web3, principal=principal, address=agent,
            key=key, contract=contract, policy=policy, units=units, unit_price=unit_price,
            total=total, app=app, client=client, payer=payer, new_app=new_app)


def bought(p):
    result = p.payer.pay(p.policy)
    assert result["status"] == 200, result
    assert "data" not in result["body"]
    assert result["body"]["pack"]["remaining"] == p.units
    return result


def command(p, tx_hash, index=0, *, operation="use", key=None, **changed):
    fields = {"chain_id": p.web3.eth.chain_id, "contract": p.contract.address,
        "policy_id": p.policy, "transaction_hash": tx_hash, "agent": p.address,
        "request_id": "0x" + f"{index:064x}", "operation": operation, **changed}
    signed = Account.from_key(key or p.key).sign_message(usage_message(**fields))
    return {"transaction_hash": tx_hash, "request_id": fields["request_id"],
            "signature": p.web3.to_hex(signed.signature)}


def test_ten_offchain_calls_one_purchase_and_exact_replay(env):
    p = env
    before = p.web3.eth.get_transaction_count(p.address)
    result = bought(p)
    tx = result["transaction_hash"]
    for index in range(p.units):
        cmd = command(p, tx, index)
        response = p.client.post("/api/packs/use", json=cmd)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["pack"]["remaining"] == p.units - index - 1
        assert body["data"]["call_index"] == index + 1
        assert p.client.post("/api/packs/use", json=cmd).json() == body
    exhausted = p.client.post("/api/packs/use", json=command(p, tx, 999))
    assert exhausted.status_code == 403 and exhausted.json()["error"]["code"] == "PACK_EXHAUSTED"
    # Even after exhaustion an old request recovers its original result.
    old = p.client.post("/api/packs/use", json=command(p, tx, 0)).json()
    assert old["data"]["call_index"] == 1
    assert p.web3.eth.get_transaction_count(p.address) == before + 1
    assert policy_state(p.contract, p.policy)["spent"] == p.total
    status = p.client.post("/api/packs/status", json=command(p, tx, operation="status"))
    assert status.status_code == 200 and status.json()["pack"]["used"] == 10


def test_same_purchase_recovery_never_grants_more_calls(env):
    p = env
    purchase = bought(p)
    tx = purchase["transaction_hash"]
    p.client.post("/api/packs/use", json=command(p, tx)).raise_for_status()
    recovered = p.payer.resume(p.policy)
    assert recovered["transaction_hash"] == tx
    assert recovered["body"]["pack"]["used"] == 1
    assert recovered["body"]["pack"]["remaining"] == 9
    assert p.web3.eth.get_transaction_count(p.address) == 1


@pytest.mark.parametrize("mutation", ["wrong_key", "status_signature", "wrong_chain", "wrong_contract", "wrong_policy", "wrong_request_id", "wrong_transaction", "wrong_agent"])
def test_signature_scope_prevents_unauthorized_consumption(env, mutation):
    p = env
    tx = bought(p)["transaction_hash"]
    options = {}
    if mutation == "wrong_key":
        options["key"] = p.web3.provider.ethereum_tester.backend.account_keys[2].to_bytes()
    elif mutation == "status_signature":
        options["operation"] = "status"
    elif mutation == "wrong_chain":
        options["chain_id"] = 1
    elif mutation == "wrong_contract":
        options["contract"] = p.web3.eth.accounts[3]
    elif mutation == "wrong_policy":
        options["policy_id"] = "0x" + "ab" * 32
    elif mutation == "wrong_transaction":
        options["transaction_hash"] = "0x" + "cd" * 32
    elif mutation == "wrong_agent":
        options["agent"] = p.web3.eth.accounts[4]
    cmd = command(p, tx, **options)
    if mutation == "wrong_request_id":
        cmd["request_id"] = "0x" + "bb" * 32
    result = p.client.post("/api/packs/use", json=cmd)
    assert result.status_code == 401 and result.json()["error"]["code"] == "AUTH_FAILED"
    status = p.client.post("/api/packs/status", json=command(p, tx, operation="status")).json()
    assert status["pack"]["used"] == 0


def test_parallel_last_credit_is_consumed_once(env):
    p = env
    tx = bought(p)["transaction_hash"]
    for i in range(p.units - 1):
        p.client.post("/api/packs/use", json=command(p, tx, i)).raise_for_status()
    commands = [command(p, tx, 100), command(p, tx, 101)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda cmd: p.client.post("/api/packs/use", json=cmd), commands))
    assert sorted(r.status_code for r in responses) == [200, 403]
    status = p.client.post("/api/packs/status", json=command(p, tx, operation="status")).json()
    assert status["pack"]["used"] == p.units


def test_gateway_restart_preserves_counter_and_cached_result(env):
    p = env
    tx = bought(p)["transaction_hash"]
    request = command(p, tx, 8)
    original = p.client.post("/api/packs/use", json=request).json()
    with TestClient(p.new_app()) as replacement:
        again = replacement.post("/api/packs/use", json=request)
        assert again.status_code == 200 and again.json() == original
        fresh = replacement.post("/api/packs/status", json=command(p, tx, operation="status")).json()
        assert fresh["pack"]["used"] == 1


def test_parallel_replay_of_same_request_consumes_once(env):
    p = env
    tx = bought(p)["transaction_hash"]
    cmd = command(p, tx)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: p.client.post("/api/packs/use", json=cmd), range(2)))
    assert all(r.status_code == 200 for r in responses)
    assert responses[0].json() == responses[1].json()
    assert p.client.post("/api/packs/status", json=command(p, tx, operation="status")).json()["pack"]["used"] == 1


@pytest.mark.parametrize("end", ["revoked", "expired"])
def test_paid_rights_survive_revocation_or_expiry_but_new_purchase_denied(env, end):
    p = env
    tx = bought(p)["transaction_hash"]
    if end == "revoked":
        p.contract.functions.revoke(p.policy).transact({"from": p.principal})
        p.contract.functions.refund(p.policy).transact({"from": p.principal})
    else:
        tester = p.web3.provider.ethereum_tester
        tester.time_travel(int(p.web3.eth.get_block("latest")["timestamp"]) + 4000)
        tester.mine_block()
    assert p.client.get(RESOURCE, params={"policy_id": p.policy}).status_code == 403
    response = p.client.post("/api/packs/use", json=command(p, tx))
    assert response.status_code == 200 and response.json()["pack"]["remaining"] == 9
    assert p.payer.resume(p.policy)["status"] == 200


def test_quote_commits_terms_and_scope(env):
    p = env
    quote = p.client.get(RESOURCE, params={"policy_id": p.policy}).json()["payment_required"]
    assert pack_challenge(quote) == quote["challenge_id"]
    for field, value in [("recipient", p.web3.eth.accounts[4]), ("expires_at", quote["expires_at"] + 1)]:
        altered = deepcopy(quote)
        altered[field] = value
        assert pack_challenge(altered) != quote["challenge_id"]
    altered = deepcopy(quote)
    altered["prepaid_terms"]["units"] += 1
    with pytest.raises(ValueError):
        pack_challenge(altered)
    altered = deepcopy(quote)
    altered["prepaid_terms"]["salt"] = "0x" + "de" * 32
    assert pack_challenge(altered) != quote["challenge_id"]


def test_cannot_reinterpret_old_single_call_payment_as_pack(env):
    p = env
    # A signed delivery proof referring to no committed package quote cannot
    # mint credits, even before the expensive transaction verification step.
    proof = {"policy_id": p.policy, "challenge_id": "0x" + "33" * 32,
             "transaction_hash": "0x" + "44" * 32, "signature": "0x" + "55" * 65}
    header = base64.b64encode(json.dumps(proof).encode()).decode()
    response = p.client.get(RESOURCE, params={"policy_id": p.policy}, headers={"X-Agent-Payment": header})
    assert response.status_code == 403
    with closing_gateway(p) as db:
        assert db.execute("SELECT COUNT(*) FROM packs").fetchone()[0] == 0


def closing_gateway(p):
    from contextlib import closing
    return closing(p.app.state.gateway.connect())


def test_pack_price_cannot_bypass_single_payment_limit(env):
    p = env
    policy = p.web3.to_hex(p.web3.keccak(text="small-single-cap"))
    now = int(p.web3.eth.get_block("latest")["timestamp"])
    p.contract.functions.grant(policy, p.address, p.web3.eth.accounts[2], p.unit_price,
        now - 1, now + 1000, RESOURCE_HASH).transact({"from": p.principal, "value": p.total})
    response = p.client.get(RESOURCE, params={"policy_id": policy})
    assert response.status_code == 403 and response.json()["error"]["code"] == "BUDGET_EXCEEDED"


def test_tampered_stored_terms_cannot_mint_or_refill_pack(env):
    p = env
    result = bought(p)
    challenge = result["proof"]["challenge_id"]
    with closing_gateway(p) as db:
        original = json.loads(db.execute("SELECT quote_json FROM pack_quotes WHERE challenge_id=?", (challenge,)).fetchone()[0])
        original["prepaid_terms"]["units"] = 100
        db.execute("UPDATE pack_quotes SET quote_json=? WHERE challenge_id=?", (json.dumps(original), challenge))
    assert p.payer.resume(p.policy)["status"] == 403
    with closing_gateway(p) as db:
        assert db.execute("SELECT units FROM packs").fetchone()[0] == 10


def test_reorg_or_unavailable_purchase_fails_closed_without_consuming(env, monkeypatch):
    p = env
    tx = bought(p)["transaction_hash"]
    original = p.web3.eth.get_transaction_receipt
    def missing(*args, **kwargs):
        raise TransactionNotFound("controlled lost receipt")
    monkeypatch.setattr(p.web3.eth, "get_transaction_receipt", missing)
    response = p.client.post("/api/packs/use", json=command(p, tx))
    assert response.status_code == 503
    monkeypatch.setattr(p.web3.eth, "get_transaction_receipt", original)
    assert p.client.post("/api/packs/status", json=command(p, tx, operation="status")).json()["pack"]["used"] == 0


def test_restart_rejects_changed_price_configuration(env):
    with pytest.raises(ValueError, match="immutable pricing"):
        env.new_app(unit_price_wei=env.unit_price + 1)


@pytest.mark.parametrize("changed", ["units", "contract", "principal", "recipient"])
def test_restart_rejects_other_identity_changes(env, changed):
    p = env
    if changed == "units":
        with pytest.raises(ValueError, match="immutable pricing"):
            p.new_app(pack_units=2)
        return
    arguments = {"contract_address": p.contract.address, "principal": p.principal,
                 "recipient": p.web3.eth.accounts[2]}
    if changed == "contract":
        arguments["contract_address"] = deploy_contract(p.web3, p.principal).address
    else:
        arguments[changed] = p.web3.eth.accounts[4]
    with pytest.raises(ValueError, match="identity"):
        create_prepaid_app(p.web3, data_dir=p.app.state.gateway.db_path.parent,
            **arguments, unit_price_wei=p.unit_price, pack_units=p.units,
            confirmations=1, allow_local_evm=True)


def test_usage_schema_body_size_and_private_material_not_returned(env):
    p = env
    tx = bought(p)["transaction_hash"]
    cmd = command(p, tx)
    assert p.client.post("/api/packs/use", json={**cmd, "units": 999}).status_code == 422
    assert p.client.post("/api/packs/use", json={**cmd, "signature": "bad"}).status_code == 422
    assert p.client.post("/api/packs/use", content=b"x" * 4097).status_code == 413
    response = p.client.post("/api/packs/use", json=cmd)
    assert response.headers["cache-control"] == "no-store"
    assert p.key.hex() not in response.text and "signature" not in response.text
    assert "raw_transaction" not in response.text and "proof" not in response.text
