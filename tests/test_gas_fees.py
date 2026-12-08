"""Exact fee evidence, partial RPC data and recovery deduplication. Author: MU JIAN."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from web3 import EthereumTesterProvider, Web3

from agentpay.gas_fees import summarize_fees, transaction_fee


ALICE = Web3.to_checksum_address("0x" + "11" * 20)
BOB = Web3.to_checksum_address("0x" + "22" * 20)
HASH = "0x" + "ab" * 32
OTHER_HASH = "0x" + "cd" * 32


class FakeEth:
    def __init__(self, chain_id=84532, transaction=None, operator=7):
        self.network = chain_id
        self.transaction = transaction
        self.operator = operator
        self.transaction_lookups = []
        self.oracle_calls = []

    @property
    def chain_id(self):
        if isinstance(self.network, Exception):
            raise self.network
        return self.network

    @property
    def gas_price(self):
        raise AssertionError("Historical fee evidence must never read current gasPrice")

    def get_transaction(self, tx_hash):
        self.transaction_lookups.append(tx_hash)
        if self.transaction is None or isinstance(self.transaction, Exception):
            raise RuntimeError("Transaction lookup unavailable")
        return self.transaction

    def contract(self, *, address, abi):
        assert address.lower() == "0x420000000000000000000000000000000000000f"
        assert abi[0]["name"] == "getOperatorFee"

        def get_operator_fee(gas_used):
            def call(*, block_identifier):
                assert block_identifier != "latest"
                self.oracle_calls.append((gas_used, block_identifier))
                if isinstance(self.operator, Exception):
                    raise self.operator
                return self.operator
            return SimpleNamespace(call=call)
        return SimpleNamespace(functions=SimpleNamespace(getOperatorFee=get_operator_fee))


def remote(**kwargs):
    return SimpleNamespace(provider=object(), eth=FakeEth(**kwargs))


def receipt(**kwargs):
    return {"transactionHash": HASH, "from": ALICE, "gasUsed": 21000,
            "effectiveGasPrice": 3, "blockNumber": 77, "status": 1,
            "l1Fee": 5, "operatorFee": 2, **kwargs}


def test_actual_local_transfer_fee_matches_sender_balance_change_exactly():
    web3 = Web3(EthereumTesterProvider())
    sender, recipient = web3.eth.accounts[:2]
    before = web3.eth.get_balance(sender)
    tx_hash = web3.eth.send_transaction({"from": sender, "to": recipient, "value": 17})
    mined = web3.eth.wait_for_transaction_receipt(tx_hash)
    fee = transaction_fee(web3, mined)
    expected = int(mined["gasUsed"]) * int(mined["effectiveGasPrice"])
    assert fee["network"] == "local-evm" and fee["complete"]
    assert fee["payer_address"] == sender
    assert fee["l1_data_fee_wei"] == fee["operator_fee_wei"] == "0"
    assert fee["total_fee_wei"] == str(expected)
    assert before - web3.eth.get_balance(sender) - 17 == expected
    assert fee["total_fee_eth"] == f"{expected // 10**18}.{expected % 10**18:018d}"


def test_real_reverted_local_transaction_still_pays_gas_and_counts_once():
    web3 = Web3(EthereumTesterProvider())
    sender = web3.eth.accounts[0]
    before = web3.eth.get_balance(sender)
    # Creation bytecode immediately REVERTs; explicit gas bypasses estimation.
    tx_hash = web3.eth.send_transaction({"from": sender, "data": "0x60006000fd", "gas": 100000})
    mined = web3.eth.wait_for_transaction_receipt(tx_hash)
    assert mined["status"] == 0
    fee = transaction_fee(web3, mined)
    assert int(fee["total_fee_wei"]) == before - web3.eth.get_balance(sender) > 0
    row = {"transaction_hash": tx_hash, "status": mined["status"], "gas_fee": fee}
    summary = summarize_fees([row, deepcopy(row)])
    assert summary["transaction_count"] == summary["reverted_transaction_count"] == 1
    assert summary["total_fee_wei"] == fee["total_fee_wei"]


@pytest.mark.parametrize("gas,price,l1,operator", [
    ("0x5208", "0X03", "0x5", "0x2"),
    ("21000", "3", "5", "2"),
    (21000, 3, 5, 2),
    (0, 0, 0, 0),
    (2**70, 2**100, 2**160, 2**180),
])
def test_quantity_encodings_zero_and_large_integer_amounts_are_exact(gas, price, l1, operator):
    convert = lambda value: int(value, 16) if isinstance(value, str) and value.lower().startswith("0x") else int(value)
    result = transaction_fee(remote(), receipt(gasUsed=gas, effectiveGasPrice=price, l1Fee=l1, operatorFee=operator))
    expected = convert(gas) * convert(price) + convert(l1) + convert(operator)
    assert result["total_fee_wei"] == result["known_fee_wei"] == str(expected)
    assert result["total_fee_eth"] == f"{expected // 10**18}.{expected % 10**18:018d}"
    assert result["gas_used"] == convert(gas)
    assert result["effective_gas_price_wei"] == str(convert(price))
    assert result["currency"] == "test ETH" and result["complete"]


@pytest.mark.parametrize("invalid", [True, False, -1, 1.25, "-1", "1.25", "1e3", "0x", "", None])
def test_invalid_or_missing_execution_quantity_never_becomes_a_complete_zero(invalid):
    result = transaction_fee(remote(), receipt(gasUsed=invalid))
    assert result["gas_used"] is None
    assert result["execution_fee_wei"] is result["total_fee_wei"] is None
    assert result["known_fee_wei"] == "7" and not result["complete"]
    assert "execution_fee_wei" in result["missing_components"]


@pytest.mark.parametrize("tx_type", [0, 1, "0x0", "0x1"])
def test_missing_effective_price_uses_only_confirmed_original_legacy_or_type1(tx_type):
    web3 = remote(transaction={"hash": HASH, "type": tx_type, "from": BOB, "gasPrice": "0x4"})
    result = transaction_fee(web3, receipt(effectiveGasPrice=None, **{"from": None}))
    assert result["effective_gas_price_wei"] == "4" and result["payer_address"] == BOB
    assert result["execution_fee_wei"] == "84000"
    assert result["complete"] and len(web3.eth.transaction_lookups) == 1
    assert "legacy" in result["fee_sources"]["effective_gas_price_wei"]


@pytest.mark.parametrize("transaction", [
    {"type": 2, "gasPrice": 999, "maxFeePerGas": 1000},
    {"gasPrice": 999},  # Absence of a type is not proof of legacy encoding.
    {"type": 0, "gasPrice": 999, "maxFeePerGas": 1000},
    {"type": 3, "gasPrice": 999},
    RuntimeError("RPC offline"),
])
def test_dynamic_fee_caps_ambiguous_types_and_lookup_failures_are_not_actual_price(transaction):
    result = transaction_fee(remote(transaction=transaction), receipt(effectiveGasPrice=None))
    assert result["effective_gas_price_wei"] is result["execution_fee_wei"] is None
    assert result["total_fee_wei"] is None and not result["complete"]


def test_receipt_price_is_authoritative_and_does_not_fetch_transaction():
    web3 = remote(transaction={"type": 2, "gasPrice": 999, "maxFeePerGas": 1000})
    result = transaction_fee(web3, receipt(type=2))
    assert result["execution_fee_wei"] == "63000"
    assert web3.eth.transaction_lookups == []


def test_mismatching_original_transaction_hash_cannot_supply_payer_or_price():
    result = transaction_fee(remote(transaction={"hash": OTHER_HASH, "from": BOB, "type": 0, "gasPrice": 4}),
                             receipt(effectiveGasPrice=None, **{"from": None}))
    assert result["payer_address"] is result["effective_gas_price_wei"] is None
    assert result["total_fee_wei"] is None


def test_conflicting_receipt_and_original_type_forbids_legacy_fallback():
    result = transaction_fee(remote(transaction={"type": 0, "gasPrice": 4}),
                             receipt(type=2, effectiveGasPrice=None))
    assert result["effective_gas_price_wei"] is None


def test_base_direct_l1_and_operator_fee_are_added_without_oracle():
    web3 = remote()
    result = transaction_fee(web3, receipt())
    assert result["total_fee_wei"] == "63007"
    assert result["execution_fee_wei"] == "63000"
    assert result["l1_data_fee_wei"] == "5" and result["operator_fee_wei"] == "2"
    assert not web3.eth.oracle_calls


def test_explicit_zero_operator_parameters_need_no_historical_oracle():
    web3 = remote(operator=RuntimeError("offline"))
    mined = receipt(operatorFeeScalar="0x0", operatorFeeConstant="0")
    del mined["operatorFee"]
    result = transaction_fee(web3, mined)
    assert result["operator_fee_wei"] == "0" and result["total_fee_wei"] == "63005"
    assert not web3.eth.oracle_calls


def test_full_op_receipt_omitting_both_zero_parameters_records_its_inference_source():
    web3 = remote(operator=RuntimeError("offline"))
    mined = receipt()
    del mined["operatorFee"]
    result = transaction_fee(web3, mined)
    assert result["complete"] and result["operator_fee_wei"] == "0"
    assert result["fee_sources"]["operator_fee_wei"] == "op_receipt_omits_zero_operator_parameters"
    assert not web3.eth.oracle_calls


@pytest.mark.parametrize("scalar,constant", [(2, 0), (0, 5), (2, 5)])
def test_nonzero_operator_parameters_use_historical_oracle_not_a_fork_formula(scalar, constant):
    web3 = remote(operator=123456789)
    mined = receipt(operatorFeeScalar=scalar, operatorFeeConstant=constant)
    del mined["operatorFee"]
    result = transaction_fee(web3, mined)
    assert result["operator_fee_wei"] == "123456789"
    assert result["total_fee_wei"] == str(63000 + 5 + 123456789)
    assert web3.eth.oracle_calls == [(21000, 77)]


def test_missing_l1_fee_does_not_assume_operator_zero_and_stays_partial():
    web3 = remote(operator="0x9")
    mined = receipt()
    del mined["operatorFee"], mined["l1Fee"]
    result = transaction_fee(web3, mined)
    assert result["operator_fee_wei"] == "9" and result["known_fee_wei"] == "63009"
    assert result["total_fee_wei"] is None and result["missing_components"] == ["l1_data_fee_wei"]
    assert web3.eth.oracle_calls == [(21000, 77)]


def test_partial_operator_fields_and_oracle_failure_remain_unknown():
    web3 = remote(operator=RuntimeError("archive state unavailable"))
    mined = receipt(operatorFeeScalar=0)
    del mined["operatorFee"]
    result = transaction_fee(web3, mined)
    assert result["operator_fee_wei"] is result["total_fee_wei"] is None
    assert result["known_fee_wei"] == "63005"
    assert result["missing_components"] == ["operator_fee_wei"]


def test_historical_hash_is_used_if_block_number_missing_and_latest_is_never_used():
    web3 = remote(operator=13)
    mined = receipt(operatorFeeScalar=1, operatorFeeConstant=0, blockHash=OTHER_HASH)
    del mined["operatorFee"], mined["blockNumber"]
    assert transaction_fee(web3, mined)["operator_fee_wei"] == "13"
    assert web3.eth.oracle_calls == [(21000, OTHER_HASH)]
    del mined["blockHash"]
    assert transaction_fee(web3, mined)["operator_fee_wei"] is None
    assert len(web3.eth.oracle_calls) == 1


@pytest.mark.parametrize("network", [1, 8453, RuntimeError("network lookup unavailable")])
def test_unknown_network_retains_only_execution_fee_without_inventing_other_components(network):
    result = transaction_fee(remote(chain_id=network), receipt())
    assert result["network"] == "unknown" and not result["complete"]
    assert result["known_fee_wei"] == "63000" and result["total_fee_wei"] is None
    assert result["l1_data_fee_wei"] is result["operator_fee_wei"] is None


@pytest.mark.parametrize("malformed", [None, {}, [], "not a receipt"])
def test_unavailable_receipt_data_never_breaks_delivery_or_fabricates_zero(malformed):
    result = transaction_fee(remote(), malformed)
    assert not result["complete"] and result["total_fee_wei"] is None
    assert result["known_fee_wei"] is None and result["payer_address"] is None


def row(tx_hash=HASH, payer=ALICE, status=1, **fee_changes):
    fee = transaction_fee(remote(), receipt(**{"from": payer}))
    fee.update(fee_changes)
    return {"transaction_hash": tx_hash, "status": status, "gas_fee": fee}


def test_summary_counts_recovery_duplicates_once_and_separates_payers():
    first = row(status="0x0")
    duplicate = deepcopy(first)
    duplicate["transaction_hash"] = HASH.upper()
    second = row(OTHER_HASH, BOB)
    result = summarize_fees([first, duplicate, second])
    assert result["complete"] and result["total_fee_wei"] == str(63007 * 2)
    assert result["transaction_count"] == 2 and result["reverted_transaction_count"] == 1
    by_payer = {entry["payer_address"]: entry for entry in result["by_payer"]}
    assert set(by_payer) == {ALICE, BOB}
    assert by_payer[ALICE]["reverted_transaction_count"] == 1
    for entry in by_payer.values():
        assert entry["transaction_count"] == 1 and entry["total_fee_wei"] == "63007"
        assert entry["known_fee_eth"] == entry["total_fee_eth"] == "0.000000000000063007"


def test_summary_any_partial_transaction_keeps_total_unknown_and_retains_known_parts():
    first = row()
    partial = row(OTHER_HASH, BOB, complete=False, total_fee_wei=None,
                  known_fee_wei="63000", missing_components=["operator_fee_wei"])
    result = summarize_fees([first, partial])
    assert not result["complete"] and result["total_fee_wei"] is result["total_fee_eth"] is None
    assert result["known_fee_wei"] == "126007"
    assert result["by_payer"][0]["complete"] and not result["by_payer"][1]["complete"]


def test_summary_upgrades_partial_duplicate_when_complete_evidence_arrives():
    partial = row(complete=False, total_fee_wei=None, known_fee_wei="63000")
    result = summarize_fees([partial, row(), partial])
    assert result["complete"] and result["transaction_count"] == 1
    assert result["total_fee_wei"] == "63007"


def test_conflicting_duplicate_totals_are_unknown_instead_of_chosen_or_double_billed():
    conflict = row(total_fee_wei="63008", known_fee_wei="63008")
    result = summarize_fees([row(), conflict, row()])
    assert result["transaction_count"] == 1 and not result["complete"]
    assert result["total_fee_wei"] is result["known_fee_wei"] is None


def test_missing_fee_or_identity_stays_incomplete_rather_than_a_zero_charge():
    assert summarize_fees([{"transaction_hash": HASH}])["known_fee_wei"] is None
    missing_hash = row()
    del missing_hash["transaction_hash"]
    result = summarize_fees([missing_hash])
    assert result["transaction_count"] == 1 and not result["complete"]
    assert result["total_fee_wei"] is result["known_fee_wei"] is None


def test_empty_transaction_list_has_zero_complete_totals():
    result = summarize_fees([])
    assert result["complete"] and result["total_fee_wei"] == result["known_fee_wei"] == "0"
    assert result["total_fee_eth"] == "0.000000000000000000"
    assert result["transaction_count"] == 0 and result["by_payer"] == []
