"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  let busy = false;
  let currentReport = null;
  const policyScenarios = new Set(["budget_limit", "per_payment_limit", "expired_policy"]);
  const scenarioButtons = {
    payment_first: "run-payment-first",
    revocation_first: "run-revocation-first",
    budget_limit: "run-budget-limit",
    per_payment_limit: "run-per-payment-limit",
    expired_policy: "run-expired-policy",
  };
  const scenarioNames = {
    payment_first: "Payment settled before revocation",
    revocation_first: "Revocation executed before payment",
    budget_limit: "Cumulative budget enforced",
    per_payment_limit: "Per-payment cap enforced",
    expired_policy: "Expired policy rejected",
  };
  const timelineNames = {
    payment_first: "Recovery · settlement first",
    revocation_first: "Recovery · revocation first",
    budget_limit: "Policy · cumulative budget",
    per_payment_limit: "Policy · per-payment cap",
    expired_policy: "Policy · expiry",
  };

  function element(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function number(value) {
    if (value === undefined || value === null) return "—";
    try { return BigInt(value).toLocaleString("en-US"); }
    catch { return String(value); }
  }

  function shortened(value, first = 10, last = 8) {
    const text = String(value || "");
    return text.length > first + last + 3 ? `${text.slice(0, first)}…${text.slice(-last)}` : text;
  }

  // Fee values stay integer strings throughout. Author: MU JIAN.
  function weiAmount(value) {
    if (typeof value !== "string" || !/^\d+$/.test(value)) return null;
    try { return BigInt(value); }
    catch { return null; }
  }

  function ether(value) {
    const wei = weiAmount(value);
    if (wei === null) return null;
    const base = 10n ** 18n;
    return `${wei / base}.${String(wei % base).padStart(18, "0")}`.replace(/0+$/, "").replace(/\.$/, "");
  }

  function feeAmount(fee) {
    const total = fee?.complete === true ? ether(fee.total_fee_wei) : null;
    if (total !== null) return { text: `${total} test ETH`, complete: true };
    const known = ether(fee?.known_fee_wei);
    return { text: known === null ? "Unknown" : `${known} test ETH known`, complete: false };
  }

  function transactionRows(report) {
    const seen = new Set();
    return (Array.isArray(report.transactions) ? report.transactions : []).filter((transaction) => {
      const hash = typeof transaction.transaction_hash === "string" ? transaction.transaction_hash.toLowerCase() : "";
      if (!hash) return true;
      if (seen.has(hash)) return false;
      seen.add(hash);
      return true;
    });
  }

  function renderFees(report) {
    const summary = report.gas_fees;
    const amount = feeAmount(summary);
    $("gas-fees-total").textContent = amount.complete ? amount.text : "Total unavailable";
    $("gas-fees-status").textContent = amount.complete
      ? "Complete fee data · exact amounts"
      : summary ? `${amount.text} · incomplete fee data` : "Fees were not recorded in this report";
    $("gas-fees-status").classList.toggle("incomplete", !amount.complete);
    $("gas-fees-total").title = weiAmount(summary?.total_fee_wei) !== null ? `${summary.total_fee_wei} wei` : "A complete fee total is unavailable";
    $("gas-fees-count").textContent = summary
      ? `${number(summary.transaction_count)} distinct transactions · ${number(summary.reverted_transaction_count)} reverted`
      : `${transactionRows(report).length} receipts · fee amounts unavailable`;
    const payers = $("gas-fees-payers");
    payers.replaceChildren();
    const entries = Array.isArray(summary?.by_payer) ? summary.by_payer : [];
    entries.forEach((payer) => {
      const item = element("li");
      const address = element("span", "payer-address", shortened(payer.payer_address, 10, 8) || "Unknown payer");
      address.title = payer.payer_address || "Fee payer not recorded";
      const value = feeAmount(payer);
      item.append(address, element("strong", "", value.text));
      if (!value.complete) item.append(element("small", "fee-incomplete", "Incomplete"));
      payers.append(item);
    });
    if (!entries.length) payers.append(element("li", "fee-empty", "Payer totals are not recorded in this report."));
    $("gas-fees-card").hidden = false;
  }

  function feeCell(fee) {
    const cell = element("td", "transaction-fee");
    const amount = feeAmount(fee);
    cell.append(element("strong", "fee-amount", amount.text));
    if (!amount.complete) cell.append(element("span", "fee-incomplete", fee ? "Incomplete fee data" : "Not recorded"));
    if (!fee) return cell;
    const details = element("details", "fee-breakdown");
    details.append(element("summary", "", "Fee breakdown"));
    const list = element("dl");
    const parts = [
      ["Execution", "execution_fee_wei"],
      ["L1 data", "l1_data_fee_wei"],
      ["Operator", "operator_fee_wei"],
    ];
    parts.forEach(([label, field]) => {
      const value = ether(fee[field]);
      const term = element("dt", "", label);
      const definition = element("dd", "", value === null ? "Unknown" : `${value} test ETH`);
      if (value !== null) definition.title = `${fee[field]} wei`;
      list.append(term, definition);
    });
    list.append(element("dt", "", "Effective gas price"),
      element("dd", "", weiAmount(fee.effective_gas_price_wei) === null ? "Unknown" : `${number(fee.effective_gas_price_wei)} wei / gas`));
    details.append(list);
    if (Array.isArray(fee.missing_components) && fee.missing_components.length) {
      details.append(element("p", "fee-incomplete", `Missing: ${fee.missing_components.map((value) => String(value).replaceAll("_", " ")).join(", ")}`));
    }
    cell.append(details);
    return cell;
  }

  function setStatus(state, message) {
    $("run-status").className = `run-status ${state}`;
    $("run-status-text").textContent = message;
    $("run-status").querySelector(".run-status-icon").textContent = state === "success" ? "✓" : state === "error" ? "!" : "◇";
  }

  function updateControls() {
    Object.values(scenarioButtons).forEach((id) => { $(id).disabled = busy; });
    $("show-policy").disabled = busy;
    $("show-recovery").disabled = busy;
    $("refund-unused").disabled = busy;
    $("download-evidence").disabled = busy || !currentReport;
    $("results-area").setAttribute("aria-busy", String(busy));
  }

  function statusText(value) {
    if (value === undefined || value === null || value === "") return "Recorded";
    if (typeof value === "number") {
      if (value === 0) return "Reverted";
      if (value === 1) return "Confirmed";
      return `HTTP ${value}`;
    }
    return String(value).replaceAll("_", " ");
  }

  function statusClass(value) {
    const text = String(value).toLowerCase();
    if (value === 0 || /revert|denied|reject|blocked|403|409/.test(text)) return " blocked";
    if (value === 1 || value === 200 || /success|confirm|paid|deliver|recover|accepted|200/.test(text)) return " success";
    return "";
  }

  function renderTimeline(report) {
    const timeline = $("timeline");
    timeline.replaceChildren();
    const steps = Array.isArray(report.timeline) ? report.timeline : [];
    $("timeline-empty").hidden = steps.length > 0;
    $("timeline-mode").textContent = timelineNames[report.scenario] || "Recorded scenario";
    $("injected-fault").hidden = !report.injected_fault;
    $("injected-fault").textContent = report.injected_fault
      ? `Controlled fault: ${String(report.injected_fault).replaceAll("_", " ")}` : "";
    steps.forEach((step, index) => {
      const item = element("li", "timeline-step");
      const content = element("div", "step-content");
      content.append(element("strong", "", step.label || `Step ${index + 1}`));
      if (step.detail) content.append(element("p", "step-detail", step.detail));
      const meta = [];
      if (step.block_number !== undefined && step.block_number !== null) meta.push(`Block ${step.block_number}`);
      if (step.transaction_hash) meta.push(shortened(step.transaction_hash));
      if (meta.length) {
        const line = element("span", "step-meta", meta.join(" · "));
        if (step.transaction_hash) line.title = step.transaction_hash;
        content.append(line);
      }
      item.append(element("span", "step-index", step.step || index + 1), content,
        element("span", `step-status${statusClass(step.status)}`, statusText(step.status)));
      timeline.append(item);
    });
  }

  function renderChecks(report) {
    const list = $("checks");
    list.replaceChildren();
    const checks = Array.isArray(report.checks) ? report.checks : [];
    const passed = checks.filter((check) => check.passed === true).length;
    $("checks-summary").textContent = `${passed} / ${checks.length} checks passed · inspect the assertions`;
    checks.forEach((check) => {
      const row = element("li", `check-item${check.passed ? "" : " failed"}`);
      row.append(element("span", "check-icon", check.passed ? "✓" : "×"),
        element("span", "", String(check.name || "Unnamed check").replaceAll("_", " ")));
      list.append(row);
    });
    return { passed, total: checks.length };
  }

  function renderTransactions(report) {
    const body = $("transactions");
    body.replaceChildren();
    const transactions = transactionRows(report);
    transactions.forEach((transaction) => {
      const row = element("tr");
      const status = element("td");
      const succeeded = transaction.status === 1 || transaction.status === "1";
      const reverted = transaction.status === 0 || transaction.status === "0";
      status.append(element("span", `receipt-status${reverted ? " reverted" : ""}`,
        succeeded ? "Confirmed" : reverted ? "Reverted" : statusText(transaction.status)));
      const hash = element("td", "tx-hash", shortened(transaction.transaction_hash, 14, 12));
      hash.title = transaction.transaction_hash || "";
      const payer = element("td", "tx-payer", shortened(transaction.gas_fee?.payer_address, 10, 8) || "Unknown");
      payer.title = transaction.gas_fee?.payer_address || "Fee payer not recorded";
      row.append(element("td", "", transaction.name || "Transaction"), status,
        payer, element("td", "", number(transaction.block_number)), element("td", "", number(transaction.gas_used)),
        feeCell(transaction.gas_fee), hash);
      body.append(row);
    });
    const chain = report.chain || {};
    $("chain-summary").textContent = `${transactions.length} receipts · local chain ${chain.chain_id ?? "—"} · contract ${shortened(chain.contract)}`;
    $("chain-summary").title = chain.contract || "";
  }

  function render(report) {
    const outcome = report.outcome || {};
    const isPolicy = policyScenarios.has(report.scenario);
    const gain = number(outcome.merchant_gain_wei);
    $("merchant-gain").textContent = gain;
    $("merchant-gain").classList.toggle("long-value", gain.length > 12);
    $("spend-broadcasts").textContent = number(outcome.spend_broadcasts);
    $("spent-amount").textContent = number(outcome.spent_wei);
    $("refunded-amount").textContent = number(outcome.refunded_wei);
    $("nonce-delta").textContent = number(outcome.agent_nonce_delta);
    const paymentFirst = report.scenario === "payment_first";
    const deliverySucceeded = outcome.first_delivery_status === 200 || outcome.first_delivery_status === "200";
    const paymentReverted = outcome.payment_status === 0 || outcome.payment_status === "0";
    if (isPolicy) {
      const denied = outcome.new_purchase_status === 403 || outcome.new_purchase_status === "403";
      $("purchase-outcome").textContent = denied ? "Blocked" : statusText(outcome.new_purchase_status);
      $("outcome-label").textContent = report.scenario === "budget_limit" ? "Next purchase" : "Purchase request";
      $("outcome-note").textContent = `HTTP ${outcome.new_purchase_status ?? "—"} · ${number(outcome.purchases_succeeded)} completed purchases`;
      $("remaining-amount").textContent = number(outcome.remaining_wei ?? report.policy?.remaining_wei);
      $("per-payment-cap").textContent = number(outcome.per_payment_cap_wei ?? report.policy?.per_payment_cap_wei ?? report.chain?.per_payment_cap_wei);
      $("purchases-succeeded").textContent = number(outcome.purchases_succeeded);
      $("denial-code").textContent = outcome.denial_code || "—";
    } else {
      $("purchase-outcome").textContent = paymentFirst
        ? deliverySucceeded ? "Delivered" : statusText(outcome.first_delivery_status)
        : paymentReverted ? "Reverted" : statusText(outcome.payment_status);
      $("outcome-label").textContent = paymentFirst ? "Paid purchase" : "Recorded payment";
      $("outcome-note").textContent = paymentFirst
        ? `First delivery ${outcome.first_delivery_status ?? "—"} · repeat recovery ${outcome.recovery_status ?? "—"}`
        : `Receipt status ${outcome.payment_status ?? "—"} · merchant not paid`;
    }
    $("policy-facts").hidden = !isPolicy;
    $("purchase-outcome").closest(".metric").classList.toggle("is-reverted", !paymentFirst);
    Object.entries(scenarioButtons).forEach(([scenario, id]) => {
      $(id).classList.toggle("selected", scenario === report.scenario);
    });
    $("run-facts").hidden = false;
    renderTimeline(report);
    const checks = renderChecks(report);
    renderFees(report);
    renderTransactions(report);
    $("evidence-section").hidden = false;
    if (report.passed === true) {
      setStatus("success", `${scenarioNames[report.scenario] || "Scenario complete"} · ${checks.passed}/${checks.total} checks passed`);
    } else {
      setStatus("error", `Experiment completed with a failed check (${checks.passed}/${checks.total}). Inspect the evidence below.`);
      $("checks-details").open = true;
    }
  }

  async function run(scenario) {
    if (busy) return;
    busy = true;
    currentReport = null;
    ["merchant-gain", "spend-broadcasts", "purchase-outcome", "spent-amount", "refunded-amount", "nonce-delta", "remaining-amount", "per-payment-cap", "purchases-succeeded", "denial-code"].forEach((id) => { $(id).textContent = "—"; });
    $("merchant-gain").classList.remove("long-value");
    $("outcome-label").textContent = "Purchase outcome";
    $("outcome-note").textContent = "Waiting for execution";
    $("purchase-outcome").closest(".metric").classList.remove("is-reverted");
    $("timeline").replaceChildren();
    $("timeline-mode").textContent = "Running experiment";
    $("timeline-empty").hidden = false;
    $("injected-fault").hidden = true;
    $("run-facts").hidden = true;
    $("policy-facts").hidden = true;
    $("gas-fees-card").hidden = true;
    $("evidence-section").hidden = true;
    updateControls();
    setStatus("running", "Creating an isolated local contract and executing the selected payment scenario…");
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 90000);
    try {
      const isPolicy = policyScenarios.has(scenario);
      const command = isPolicy ? { scenario } : { scenario, refund_unused: scenario === "payment_first" && $("refund-unused").checked };
      const response = await fetch(isPolicy ? "/api/policy/run" : "/api/feedback/run", {
        method: "POST", signal: controller.signal, cache: "no-store",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify(command),
      });
      let report;
      try { report = await response.json(); }
      catch { throw new Error("The local service returned an unreadable response."); }
      if (!response.ok) {
        const detail = report.error?.message || (typeof report.detail === "string" ? report.detail : null);
        throw new Error(detail || `The local experiment could not complete (HTTP ${response.status}).`);
      }
      if (!report || report.mode !== "local-evm" || !Array.isArray(report.timeline) || !Array.isArray(report.checks)) {
        throw new Error("The response does not contain a valid local-EVM experiment report.");
      }
      currentReport = report;
      render(report);
    } catch (error) {
      const message = error.name === "AbortError"
        ? "The experiment took too long. Check the local server terminal before starting another run."
        : error.message || "Cannot reach the local replay service. Check that it is running.";
      setStatus("error", message);
    } finally {
      window.clearTimeout(timeout);
      busy = false;
      updateControls();
    }
  }

  Object.entries(scenarioButtons).forEach(([scenario, id]) => {
    $(id).addEventListener("click", () => run(scenario));
  });
  function showCategory(policy) {
    if (busy) return;
    $("policy-controls").hidden = !policy;
    $("recovery-controls").hidden = policy;
    $("show-policy").setAttribute("aria-pressed", String(policy));
    $("show-recovery").setAttribute("aria-pressed", String(!policy));
  }
  $("show-policy").addEventListener("click", () => showCategory(true));
  $("show-recovery").addEventListener("click", () => showCategory(false));
  $("download-evidence").addEventListener("click", () => {
    if (!currentReport || busy) return;
    const blob = new Blob([JSON.stringify(currentReport, null, 2) + "\n"], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    const safeId = String(currentReport.run_id || Date.now()).replaceAll(/[^A-Za-z0-9_-]/g, "");
    link.href = url;
    link.download = `agentpay-${currentReport.scenario}-${safeId}.json`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  });
  updateControls();
})();
