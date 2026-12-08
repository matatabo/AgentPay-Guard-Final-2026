"""Disposable local purchase center using real Solidity and HTTP. Author: MU JIAN."""
from contextlib import contextmanager
from pathlib import Path
import uuid

from eth_account import Account
import httpx
from web3 import Web3, EthereumTesterProvider

from .chain_api import RESOURCE_HASH, create_chain_app
from .chain_client import ChainPaymentAgent, send_transaction
from .evm import deploy_contract_receipt
from scripts.demo_model_agent import loopback_service


@contextmanager
def local_center_agent(runtime_parent, *, drop_first_delivery=False):
    """New chain per session. Never load existing public-testnet identities."""
    directory = Path(runtime_parent) / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=False)
    web3 = Web3(EthereumTesterProvider())
    backend = web3.provider.ethereum_tester.backend
    owner = Account.from_key(backend.account_keys[0].to_bytes())
    address, recipient = web3.eth.accounts[1:3]
    contract, _ = deploy_contract_receipt(web3, owner.address)
    price = 10**15
    policy_id = web3.to_hex(web3.keccak(text="center-" + directory.name))
    now = int(web3.eth.get_block("latest")["timestamp"])
    send_transaction(web3, owner, contract.functions.grant(policy_id, address, recipient,
        price, now - 1, now + 86400, RESOURCE_HASH), value=3 * price, allow_local_evm=True)
    config = {"chain_id": web3.eth.chain_id, "contract": contract.address,
        "principal": owner.address, "agent": address, "recipient": recipient,
        "price_wei": str(price), "confirmations": 1}
    gateway = create_chain_app(web3, contract.address, owner.address, recipient,
        directory / "gateway", price_wei=price, confirmations=1, allow_local_evm=True)
    with loopback_service(gateway) as (base_url, transport, _):
        class DemoTransport:
            failed = False

            def get(self, *args, **kwargs):
                if (drop_first_delivery and not self.failed
                        and kwargs.get("headers", {}).get("X-Agent-Payment")):
                    self.failed = True
                    raise httpx.ReadError("Controlled loss before first delivery")
                return transport.get(*args, **kwargs)

            def close(self):
                pass  # The enclosing service owns its transport.

        agent = ChainPaymentAgent(web3, config, backend.account_keys[1].to_bytes(),
            client=DemoTransport(), base_url=base_url, allow_local_evm=True,
            journal_path=directory / "agent/payment-journal.json")
        try:
            yield agent, policy_id
        finally:
            agent.close()
