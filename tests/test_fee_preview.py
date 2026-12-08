"""Unsigned previews and pre-signing guards. Author: MU JIAN."""
from copy import deepcopy
from types import SimpleNamespace

from eth_account import Account
import pytest
from web3 import EthereumTesterProvider, Web3

from agentpay.fee_preview import (
    FeeGuardError, FeeLimits, _legacy_size_bound, enforce_fee_limits,
    estimate_transaction_fee,
)


ADDRESS = Web3.to_checksum_address("0x" + "11" * 20)
RECIPIENT = Web3.to_checksum_address("0x" + "22" * 20)


def unsigned(**changes):
    return {"from": ADDRESS, "to": RECIPIENT, "gas": 21000,
            "gasPrice": 3, "nonce": 0, "chainId": 84532,
            "value": 0, "data": "0x", **changes}


class EthStub:
    chain_id = 84532

    def __init__(self, l1=17, operator=4, balance=10**18):
        self.l1, self.operator, self.balance = l1, operator, balance
        self.calls = []

    def get_block(self, name):
        assert name == "latest"
        return {"number": 42}

    def get_balance(self, payer, *, block_identifier):
        assert payer == ADDRESS and block_identifier == 42
        if isinstance(self.balance, Exception):
            raise self.balance
        return self.balance

    def contract(self, *, address, abi):
        assert address.lower() == "0x420000000000000000000000000000000000000f"
        assert {f["name"] for f in abi} == {"getL1FeeUpperBound", "getOperatorFee"}

        def method(name, value, result):
            def call(*, block_identifier):
                self.calls.append((name, value, block_identifier))
                if isinstance(result, Exception):
                    raise result
                return result
            return SimpleNamespace(call=call)

        return SimpleNamespace(functions=SimpleNamespace(
            getL1FeeUpperBound=lambda value: method("l1", value, self.l1),
            getOperatorFee=lambda value: method("operator", value, self.operator),
        ))


def remote(**kwargs):
    return SimpleNamespace(provider=object(), eth=EthStub(**kwargs))


def test_local_unsigned_estimate_is_read_only_and_exact():
    web3 = Web3(EthereumTesterProvider())
    sender, recipient = web3.eth.accounts[:2]
    tx = unsigned(**{"from": sender, "to": recipient,
                     "gasPrice": web3.eth.gas_price, "chainId": web3.eth.chain_id})
    nonce, balance, block = (web3.eth.get_transaction_count(sender),
                             web3.eth.get_balance(sender), web3.eth.block_number)
    result = estimate_transaction_fee(web3, tx)
    expected = tx["gas"] * tx["gasPrice"]
    assert result["complete"] and result["network"] == "local-evm"
    assert result["total_fee_wei"] == result["execution_fee_wei"] == str(expected)
    assert result["total_fee_eth"] == f"{expected // 10**18}.{expected % 10**18:018d}"
    assert result["l1_data_fee_wei"] == result["operator_fee_wei"] == "0"
    assert result["wallet_balance_wei"] == str(balance)
    assert (web3.eth.get_transaction_count(sender), web3.eth.get_balance(sender),
            web3.eth.block_number) == (nonce, balance, block)


def test_base_upper_estimate_and_operator_share_preview_block():
    web3 = remote()
    result = estimate_transaction_fee(web3, unsigned())
    assert result["complete"] and result["network"] == "base-sepolia"
    assert result["total_fee_wei"] == str(63000 + 17 + 4)
    assert result["execution_fee_wei"] == "63000"
    assert result["l1_data_fee_wei"] == "17" and result["operator_fee_wei"] == "4"
    assert web3.eth.calls == [("l1", _legacy_size_bound(unsigned(), 84532), 42),
                               ("operator", 21000, 42)]
    assert any("not a maximum final fee" in text for text in result["warnings"])


@pytest.mark.parametrize("data", ["0x", "0x00", "0x" + "ff" * 128, "0x" + "ab" * 1024])
def test_serialization_size_bound_covers_actual_signed_legacy_envelope(data):
    account = Account.from_key(bytes.fromhex("01" * 32))
    tx = unsigned(data=data, nonce=127, value=10**24)
    tx.pop("from")
    actual = account.sign_transaction(tx).raw_transaction
    assert len(actual) <= _legacy_size_bound(tx, 84532)


@pytest.mark.parametrize("l1,operator,missing", [
    (RuntimeError("unavailable"), 4, ["l1_data_fee_wei"]),
    (17, RuntimeError("unavailable"), ["operator_fee_wei"]),
    (None, True, ["l1_data_fee_wei", "operator_fee_wei"]),
])
def test_unavailable_or_malformed_oracle_components_are_unknown(l1, operator, missing):
    result = estimate_transaction_fee(remote(l1=l1, operator=operator), unsigned())
    assert not result["complete"] and result["total_fee_wei"] is None
    assert result["missing_components"] == missing
    assert FeeLimits().evaluate(result)[0]["code"] == "FEE_ESTIMATE_INCOMPLETE"


def test_zero_oracle_components_remain_valid_exact_zero():
    result = estimate_transaction_fee(remote(l1=0, operator=0), unsigned())
    assert result["complete"] and result["total_fee_wei"] == "63000"


def test_dynamic_transaction_and_unknown_network_do_not_claim_complete_fee():
    tx = unsigned(type=2, maxFeePerGas=9, maxPriorityFeePerGas=1)
    assert not estimate_transaction_fee(remote(), tx)["complete"]
    web3 = remote()
    web3.eth.chain_id = 1
    result = estimate_transaction_fee(web3, unsigned(chainId=1))
    assert result["execution_fee_wei"] == "63000"
    assert result["l1_data_fee_wei"] is result["operator_fee_wei"] is result["total_fee_wei"] is None


def test_chain_binding_mismatch_blocks_guard_even_if_execution_is_known():
    result = estimate_transaction_fee(remote(), unsigned(chainId=1))
    assert not result["complete"] and "chain_binding" in result["missing_components"]
    assert FeeLimits().evaluate(result)[0]["code"] == "FEE_ESTIMATE_INCOMPLETE"


@pytest.mark.parametrize("invalid", [True, -1, "5", 1.5, None])
def test_limits_reject_invalid_configured_reserve(invalid):
    with pytest.raises(ValueError):
        FeeLimits(min_balance_wei=invalid)


@pytest.mark.parametrize("field", ["max_fee_wei", "max_gas_price_wei"])
@pytest.mark.parametrize("invalid", [True, -1, "5", 1.5])
def test_limits_reject_non_integer_optional_maxima(field, invalid):
    with pytest.raises(ValueError):
        FeeLimits(**{field: invalid})


def test_guard_boundaries_and_wallet_reserve_include_value():
    preview = estimate_transaction_fee(remote(balance=63021 + 19 + 7), unsigned())
    limits = FeeLimits(max_fee_wei=63021, max_gas_price_wei=3, min_balance_wei=7)
    assert limits.evaluate(preview, transaction_value=19) == []
    preview["wallet_balance_wei"] = str(63021 + 19 + 7 - 1)
    assert limits.evaluate(preview, transaction_value=19)[0]["code"] == "INSUFFICIENT_GAS_BALANCE"
    preview["wallet_balance_wei"] = str(10**18)
    codes = {v["code"] for v in FeeLimits(max_fee_wei=0, max_gas_price_wei=0).evaluate(preview)}
    assert codes == {"FEE_LIMIT_EXCEEDED", "GAS_PRICE_LIMIT_EXCEEDED"}


def test_unavailable_wallet_balance_blocks_guard_without_fabricating_zero():
    preview = estimate_transaction_fee(remote(balance=RuntimeError("offline")), unsigned())
    assert preview["complete"] and preview["wallet_balance_wei"] is None
    assert FeeLimits().evaluate(preview)[0]["code"] == "INSUFFICIENT_GAS_BALANCE"


def test_huge_integer_values_remain_exact_and_json_safe():
    web3 = remote(l1=2**180, operator=2**170, balance=2**240)
    preview = estimate_transaction_fee(web3, unsigned(gas=2**70, gasPrice=2**100))
    assert preview["total_fee_wei"] == str(2**170 + 2**180 + 2**170)
    assert FeeLimits(max_fee_wei=int(preview["total_fee_wei"])).evaluate(preview) == []


def test_enforcement_refreshes_the_estimate_and_attaches_public_diagnostic():
    web3 = remote()
    first = enforce_fee_limits(web3, unsigned(), FeeLimits(max_fee_wei=63021))
    assert first["total_fee_wei"] == "63021"
    web3.eth.l1 = 18
    with pytest.raises(FeeGuardError) as raised:
        enforce_fee_limits(web3, unsigned(), FeeLimits(max_fee_wei=63021))
    assert raised.value.code == "FEE_LIMIT_EXCEEDED"
    assert raised.value.preview["total_fee_wei"] == "63022"
    assert str(raised.value) == raised.value.message


def test_input_is_not_mutated():
    tx = unsigned()
    before = deepcopy(tx)
    estimate_transaction_fee(remote(), tx)
    assert tx == before
