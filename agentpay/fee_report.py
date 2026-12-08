"""Readable public gas-fee audit export. Author and last modified by: MU JIAN."""
from __future__ import annotations

from html import escape
from pathlib import Path


def _text(value):
    return escape("Unavailable" if value is None else str(value), quote=True)


def _eth(value):
    if value is None:
        return "Unavailable"
    amount = int(value)
    return f"{amount // 10**18}.{amount % 10**18:018d}"


def _short(value):
    text = "Unavailable" if value is None else str(value)
    label = text if len(text) <= 24 else text[:12] + "…" + text[-8:]
    return '<span title="' + _text(text) + '">' + _text(label) + '</span>'


def write_fee_report(report: dict, destination: Path) -> None:
    """Render actual receipt fees; incomplete fees remain explicitly unavailable."""
    rows = []
    for transaction in report.get("transactions", []):
        fee = transaction.get("gas_fee") or {}
        tx_hash = str(transaction.get("transaction_hash", ""))
        # Only validated hashes become links; arbitrary report strings stay text.
        link = _short(tx_hash)
        if (report.get("chain_id") == 84532 and len(tx_hash) == 66
                and tx_hash.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in tx_hash[2:])):
            link = f'<a href="https://sepolia.basescan.org/tx/{tx_hash}" rel="noreferrer">{_short(tx_hash)}</a>'
        complete = fee.get("complete") is True
        total = _text(fee.get("total_fee_eth")) if complete else "Incomplete"
        if not complete:
            total += "<br><small>Known: " + _text(fee.get("known_fee_eth")) + "</small>"
        missing = ", ".join(fee.get("missing_components") or [])
        status = "Confirmed" if transaction.get("status") == 1 else "Reverted" if transaction.get("status") == 0 else "Unknown"
        total += "<br><small>Missing: " + _text(missing) + "</small>" if missing else ""
        values = [_text(transaction.get("name", transaction.get("action", "Transaction"))),
            status, _short(fee.get("payer_address")), total,
            _text(transaction.get("gas_used", fee.get("gas_used"))),
            _text(_eth(fee.get("execution_fee_wei"))),
            _text(_eth(fee.get("l1_data_fee_wei"))),
            _text(_eth(fee.get("operator_fee_wei"))),
            _text(fee.get("effective_gas_price_wei")), _text(transaction.get("block_number")), link]
        rows.append("<tr>" + "".join("<td>" + value + "</td>" for value in values) + "</tr>")
    summary = report.get("gas_fees") or {}
    complete = summary.get("complete") is True
    total = summary.get("total_fee_eth") if complete else summary.get("known_fee_eth")
    heading = "Total transaction fees" if complete else "Known fee subtotal - incomplete"
    payers = []
    for payer in summary.get("by_payer", []):
        amount = payer.get("total_fee_eth") if payer.get("complete") is True else payer.get("known_fee_eth")
        payers.append("<li>" + _text(payer.get("payer_address")) + ": " + _text(amount)
            + " test ETH" + (" (incomplete)" if payer.get("complete") is not True else "") + "</li>")
    headers = ["Action", "Result", "Fee payer", "Total fee (test ETH)", "Gas used",
        "Execution fee (test ETH)", "L1 data fee (test ETH)", "Operator fee (test ETH)",
        "Effective price (wei/gas)", "Block", "Transaction"]
    html = f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="author" content="MU JIAN"><meta name="last-modified-by" content="MU JIAN">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>AgentPay Guard - transaction gas fees</title>
<style>body{{margin:0;background:#f3f7f8;color:#18343e;font:15px/1.6 system-ui,sans-serif}}
main{{max-width:1400px;margin:auto;padding:32px 20px}}h1{{line-height:1.2}}.card{{padding:20px;background:white;border:1px solid #d7e3e7;border-radius:14px;margin:20px 0}}
.amount{{font-size:25px;font-weight:700;overflow-wrap:anywhere}}.scroll{{overflow:auto}}table{{border-collapse:collapse;width:max-content;min-width:100%}}
th,td{{padding:10px;text-align:left;vertical-align:top;border-bottom:1px solid #dbe4e8;white-space:nowrap}}th{{background:#e8f4f4}}a{{color:#007e87}}small{{color:#526875}}li{{overflow-wrap:anywhere}}footer{{color:#526875}}@media print{{main{{padding:0}}table{{font-size:8px;min-width:0}}th,td{{padding:4px}}.scroll{{overflow:visible}}}}</style></head>
<body><main><h1>Per-transaction gas fees</h1>
<p>Base Sepolia historical receipts · test ETH · read-only verification</p>
<p>Observed: {_text(report.get('executed_at_utc'))}. These are historical transaction charges, not current gas-price estimates.</p>
<section class="card"><strong>{heading}</strong><div class="amount">{_text(total)} test ETH</div>
<p>{_text(summary.get('transaction_count'))} unique transactions, including {_text(summary.get('reverted_transaction_count'))} reverted transactions.</p>
<ul>{''.join(payers)}</ul></section>
<p>Each row is one transaction. Scroll the table horizontally for fee components; hover over an address or hash to see its full value.</p>
<section class="card scroll"><table><thead><tr>{''.join('<th>'+header+'</th>' for header in headers)}</tr></thead>
<tbody>{''.join(rows)}</tbody></table></section>
<section class="card"><h2>How to read this report</h2><ul>
<li>Gas used is an amount of computation. The execution fee is gas used multiplied by the receipt's effective gas price.</li>
<li>Base's L1 data fee and any operator fee are separate components. Missing information is unavailable, not zero.</li>
<li>Fees are paid by the transaction sender and are separate from the API purchase amount and delegated spending cap.</li>
<li>A reverted on-chain transaction can still incur fees. A request rejected before a transaction is sent creates no transaction fee.</li>
<li>Repeated recovery of the same transaction is counted once. This report does not send transactions or read signing keys.</li>
</ul></section><footer>Author and last modified by MU JIAN.</footer></main></body></html>'''
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(html, encoding="utf-8")
