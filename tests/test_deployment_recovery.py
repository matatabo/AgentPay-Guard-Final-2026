"""Real Py-EVM deployment fault injection; not public-chain evidence. Author: MU JIAN."""
import json
from types import SimpleNamespace

from eth_account import Account
import pytest
from web3 import Web3, EthereumTesterProvider

from scripts import deploy_testnet as deploy


@pytest.fixture
def deployment(tmp_path, monkeypatch):
    w3 = Web3(EthereumTesterProvider())
    account = Account.from_key(w3.provider.ethereum_tester.backend.account_keys[0].to_bytes())
    # The in-process test node accepts signed test transactions. Only its reported
    # chain ID is adapted to exercise the CLI allowlist; all bytecode runs in Py-EVM.
    class TestEth:
        chain_id = 84532
        def __getattr__(self, name):
            return getattr(w3.eth, name)
    facade = SimpleNamespace(eth=TestEth())
    root = tmp_path / ".runtime" / "chain"
    root.mkdir(parents=True)
    config = root / "public.json"
    config.write_text(json.dumps({"chain_id": 84532, "principal": account.address,
        "agent": w3.eth.accounts[1], "recipient": w3.eth.accounts[2], "confirmations": 1}))
    key = root / "principal.key"
    key.write_text(account.key.to_0x_hex())
    journal = root / "deployment.json"
    output = tmp_path / "public-report.json"
    monkeypatch.delenv("BASE_SEPOLIA_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(deploy, "base_sepolia_web3", lambda *args: facade)
    monkeypatch.setattr("sys.argv", ["deploy_testnet.py", "--config", str(config),
        "--key-file", str(key), "--journal", str(journal), "--output", str(output),
        "--receipt-timeout", "0", "--broadcast"])
    return SimpleNamespace(w3=w3, facade=facade, account=account, config=config,
                           journal=journal, output=output)


def assert_public(p):
    text = p.output.read_text()
    assert "raw_transaction" not in text and p.account.key.hex() not in text
    if p.journal.exists():
        private = json.loads(p.journal.read_text())
        assert private["raw_transaction"] not in text


def test_deployment_and_repeated_invocation_use_one_nonce(deployment):
    p = deployment
    assert deploy.main() == 0
    first = json.loads(p.output.read_text())
    assert first["status"] == "deployed"
    assert deploy.main() == 0
    again = json.loads(p.output.read_text())
    assert again["contract"] == first["contract"]
    assert again["transactions"] == first["transactions"]
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    assert_public(p)


def test_crash_after_signing_before_broadcast_recovers_same_candidate(deployment, monkeypatch):
    p = deployment
    original = deploy.resume_or_broadcast
    monkeypatch.setattr(deploy, "resume_or_broadcast", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("exit")))
    assert deploy.main() == 1
    candidate = json.loads(p.journal.read_text())["tx_hash"]
    assert p.w3.eth.get_transaction_count(p.account.address) == 0
    assert json.loads(p.output.read_text())["transactions"][0]["tx_hash"] == candidate
    monkeypatch.setattr(deploy, "resume_or_broadcast", original)
    assert deploy.main() == 0
    assert json.loads(p.output.read_text())["transactions"][0]["tx_hash"] == candidate
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    assert_public(p)


def test_accepted_broadcast_and_lost_rpc_resumes_without_second_deployment(deployment, monkeypatch):
    p = deployment
    send = p.w3.eth.send_raw_transaction
    find = deploy.find_receipt
    outage = {"active": False}
    def uncertain(raw):
        send(raw)
        outage["active"] = True
        raise TimeoutError("Response lost after inclusion")
    def find_with_outage(*args):
        if outage["active"]:
            raise ConnectionError("RPC unavailable")
        return find(*args)
    monkeypatch.setattr(p.facade.eth, "send_raw_transaction", uncertain)
    monkeypatch.setattr(deploy, "find_receipt", find_with_outage)
    assert deploy.main() == 1
    candidate = json.loads(p.journal.read_text())["tx_hash"]
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    outage["active"] = False
    monkeypatch.setattr(p.facade.eth, "send_raw_transaction", send)
    assert deploy.main() == 0
    assert json.loads(p.output.read_text())["transactions"][0]["tx_hash"] == candidate
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    assert_public(p)


def test_crash_before_public_config_write_recovers_included_contract(deployment, monkeypatch):
    p = deployment
    write = deploy.atomic_json
    def fail_config(path, value, **kwargs):
        if path == p.config:
            raise OSError("Process exited before configuration update")
        return write(path, value, **kwargs)
    monkeypatch.setattr(deploy, "atomic_json", fail_config)
    assert deploy.main() == 1
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    assert "contract" not in json.loads(p.config.read_text())
    monkeypatch.setattr(deploy, "atomic_json", write)
    assert deploy.main() == 0
    assert json.loads(p.config.read_text())["contract"]
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
    assert_public(p)


@pytest.mark.parametrize("confirmations", [True, 1.5, 0])
def test_bad_configuration_cannot_sign_or_spend(deployment, confirmations):
    p = deployment
    config = json.loads(p.config.read_text())
    config["confirmations"] = confirmations
    p.config.write_text(json.dumps(config))
    assert deploy.main() == 2
    assert json.loads(p.output.read_text())["reason"] == "INVALID_CONFIRMATIONS"
    assert not p.journal.exists()
    assert p.w3.eth.get_transaction_count(p.account.address) == 0


def test_tampered_journal_is_preserved_without_new_nonce(deployment):
    p = deployment
    assert deploy.main() == 0
    journal = json.loads(p.journal.read_text())
    journal["nonce"] += 1
    p.journal.write_text(json.dumps(journal))
    assert deploy.main() == 2
    assert json.loads(p.output.read_text())["reason"] == "JOURNAL_IDENTITY_MISMATCH"
    assert p.w3.eth.get_transaction_count(p.account.address) == 1
