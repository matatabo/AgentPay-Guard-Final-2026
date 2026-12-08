"""Isolated local call-pack experiment; no public wallets. Author: MU JIAN."""
from contextlib import contextmanager
from pathlib import Path
import uuid

from eth_account import Account
import httpx
from web3 import Web3, EthereumTesterProvider

from .chain_api import RESOURCE_HASH
from .chain_client import send_transaction
from .evm import deploy_contract_receipt
from .prepaid_api import create_prepaid_app
from .prepaid_client import PrepaidPaymentAgent
from scripts.demo_model_agent import loopback_service


@contextmanager
def local_prepaid_agent(runtime_parent, *, drop_first_delivery=False, drop_first_use_response=False):
    directory = Path(runtime_parent) / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    web3 = Web3(EthereumTesterProvider())
    keys = web3.provider.ethereum_tester.backend.account_keys
    owner = Account.from_key(keys[0].to_bytes())
    address, recipient = web3.eth.accounts[1:3]
    contract, _ = deploy_contract_receipt(web3, owner.address)
    price, units = 10**15, 10
    total = price * units
    policy_id = web3.to_hex(web3.keccak(text="prepaid-" + directory.name))
    now = int(web3.eth.get_block("latest")["timestamp"])
    send_transaction(web3, owner, contract.functions.grant(policy_id, address, recipient,
        total, now - 1, now + 86400, RESOURCE_HASH), value=total * 2, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": owner.address, "agent": address, "recipient": recipient,
        "price_wei": str(total), "confirmations": 1}
    gateway = create_prepaid_app(web3, contract.address, owner.address, recipient,
        directory / "gateway", unit_price_wei=price, pack_units=units,
        confirmations=1, allow_local_evm=True)
    with loopback_service(gateway) as (base_url, transport, _):
        class DemoTransport:
            delivery_failed = False
            use_failed = False

            def get(self, *args, **kwargs):
                if (drop_first_delivery and not self.delivery_failed
                        and kwargs.get("headers", {}).get("X-Agent-Payment")):
                    self.delivery_failed = True
                    raise httpx.ReadError("Controlled package delivery interruption")
                return transport.get(*args, **kwargs)

            def post(self, path, **kwargs):
                result = transport.post(path, **kwargs)
                if (drop_first_use_response and not self.use_failed
                        and path == "/api/packs/use" and result.status_code == 200):
                    self.use_failed = True
                    raise httpx.ReadError("Controlled response loss after one unit committed")
                return result

            def close(self):
                pass

        agent = PrepaidPaymentAgent(web3, config, keys[1].to_bytes(), base_url=base_url,
            client=DemoTransport(), allow_local_evm=True,
            journal_path=directory / "agent/payment-journal.json",
            usage_journal_path=directory / "agent/usage-journal.json",
            unit_price_wei=price, pack_units=units)
        try:
            yield agent, policy_id
        finally:
            agent.close()
