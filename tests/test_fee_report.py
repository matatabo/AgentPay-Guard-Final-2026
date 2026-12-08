"""Human-readable fee exports retain unknown fees and escape public fields."""
from agentpay.fee_report import write_fee_report


def test_readable_report_distinguishes_reverts_missing_fees_and_escapes_text(tmp_path):
    fee = {"payer_address": "<script>alert(1)</script>", "complete": False,
        "total_fee_eth": None, "known_fee_eth": "0.000000000000000042",
        "execution_fee_wei": "42", "l1_data_fee_wei": None, "operator_fee_wei": "0",
        "missing_components": ["l1_data_fee"], "effective_gas_price_wei": "2"}
    report = {"chain_id": 84532, "transactions": [{"name": "<img src=x>", "status": 0,
        "transaction_hash": "0x" + "12" * 32, "gas_used": 21, "gas_fee": fee}],
        "gas_fees": {"complete": False, "known_fee_eth": fee["known_fee_eth"],
            "transaction_count": 1, "reverted_transaction_count": 1, "by_payer": [fee]}}
    path = tmp_path / "fees.html"
    write_fee_report(report, path)
    html = path.read_text()
    assert "Reverted" in html and "Known fee subtotal - incomplete" in html
    assert "Missing: l1_data_fee" in html and "0.000000000000000042" in html
    assert "&lt;script&gt;" in html and "<script>" not in html and "<img src=x>" not in html
    assert "https://sepolia.basescan.org/tx/0x" in html
    assert 'name="author" content="MU JIAN"' in html


def test_historical_receipt_without_fee_information_is_unavailable_not_free(tmp_path):
    path = tmp_path / "historical.html"
    write_fee_report({"transactions": [{"gas_used": 21000, "status": 1}]}, path)
    html = path.read_text()
    assert "Incomplete" in html and "Unavailable" in html
    assert "0.000000000000000000" not in html
