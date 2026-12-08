"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const names = {
    happy: "Authorized payment",
    over_limit: "Budget exhausted",
    revoked: "After revocation",
    expired: "Expired authority",
    replay: "Repeated proof",
  };
  const scenarioResults = new Map();
  let currentState = { policies: [], audit: [], totals: {} };
  let selectedPolicyId = "";
  let busy = false;
  let refreshInFlight = null;
  let demoControlsEnabled = false;

  function node(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined && text !== null) element.textContent = String(text);
    return element;
  }

  function formatNumber(value) {
    const number = Number(value);
    return Number.isFinite(number) ? number.toLocaleString("en-US") : "—";
  }

  function dateFrom(value) {
    if (typeof value === "number") return new Date(value * 1000);
    const numeric = Number(value);
    if (value !== null && value !== "" && Number.isFinite(numeric)) return new Date(numeric * 1000);
    return new Date(value);
  }

  function formatDate(value, timeOnly = false) {
    if (value === null || value === undefined || value === "") return "—";
    const date = dateFrom(value);
    if (Number.isNaN(date.getTime())) return String(value);
    const options = timeOnly
      ? { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }
      : { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false };
    return date.toLocaleString("en-GB", options);
  }

  function shortened(id) {
    if (!id) return "—";
    const value = String(id);
    return value.length > 19 ? `${value.slice(0, 10)}…${value.slice(-5)}` : value;
  }

  function selectedPolicy() {
    return currentState.policies.find((policy) => policy.policy_id === selectedPolicyId);
  }

  function updateControls() {
    document.querySelectorAll("button").forEach((button) => { button.disabled = busy; });
    $("policy-select").disabled = busy || currentState.policies.length === 0;
    ["spending-cap", "per-payment-cap", "valid-for", "authorize-button", "run-all-button"].forEach((id) => { $(id).disabled = busy || !demoControlsEnabled; });
    document.querySelectorAll("[data-scenario]").forEach((button) => { button.disabled = busy || !demoControlsEnabled; });
    $("pay-button").disabled = busy || !demoControlsEnabled || !selectedPolicy();
    $("revoke-button").disabled = busy || !demoControlsEnabled || !selectedPolicy() || Boolean(selectedPolicy().revoked);
    $("workspace").setAttribute("aria-busy", String(busy));
  }

  async function request(path, body) {
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    try {
      const options = { signal: controller.signal, cache: "no-store", headers: { Accept: "application/json" } };
      if (body !== undefined) {
        options.method = "POST";
        options.headers["Content-Type"] = "application/json";
        options.headers["X-Demo-Request"] = "1";
        options.body = JSON.stringify(body);
      }
      const response = await fetch(path, options);
      let data;
      try { data = await response.json(); }
      catch { data = { error: { code: "INVALID_RESPONSE", message: "The server returned an unreadable response." } }; }
      return { ok: response.ok, status: response.status, data };
    } catch (error) {
      const message = error.name === "AbortError"
        ? "The request timed out. Refresh the audit log before retrying; the server may have completed the action."
        : "Cannot reach the local server. Check that it is running, then refresh.";
      return { ok: false, status: 0, data: { error: { code: "CONNECTION_ERROR", message } } };
    } finally {
      window.clearTimeout(timeout);
    }
  }

  function feedback(result, successMessage, successCode = "COMPLETED") {
    const error = result.data && result.data.error;
    const panel = $("action-feedback");
    panel.hidden = false;
    panel.classList.toggle("is-error", !result.ok);
    $("feedback-label").textContent = `${result.status ? `HTTP ${result.status} · ` : ""}${error && error.code ? error.code : successCode}`;
    $("feedback-message").textContent = error && error.message ? error.message : (result.ok ? successMessage : "The action was rejected. Check the response below.");
    $("feedback-json").textContent = JSON.stringify(result.data, null, 2);
  }

  function renderPolicy() {
    const policy = selectedPolicy();
    $("policy-empty").hidden = Boolean(policy);
    $("policy-details").hidden = !policy;
    if (!policy) return;
    const now = Date.now() / 1000;
    const expired = Number(policy.expires_at) <= now;
    const notYetValid = Number(policy.valid_from) > now;
    const status = $("policy-status");
    status.textContent = policy.revoked ? "Revoked" : expired ? "Expired" : notYetValid ? "Not yet valid" : "Active";
    status.className = `badge ${policy.revoked ? "badge-danger" : expired || notYetValid ? "badge-muted" : "badge-mint"}`;
    $("remaining-value").textContent = formatNumber(policy.remaining);
    $("budget-total").textContent = `/ ${formatNumber(policy.spending_cap)}`;
    $("spent-caption").textContent = `${formatNumber(policy.spent)} SIM spent`;
    $("limit-caption").textContent = `${formatNumber(policy.per_payment_cap)} SIM / payment`;
    const ratio = Number(policy.spending_cap) > 0 ? Math.min(100, Math.max(0, Number(policy.spent) / Number(policy.spending_cap) * 100)) : 0;
    $("budget-fill").style.width = `${ratio}%`;
    $("budget-meter").setAttribute("aria-valuemax", String(policy.spending_cap));
    $("budget-meter").setAttribute("aria-valuenow", String(policy.spent));
    $("budget-meter").classList.toggle("is-exhausted", Number(policy.remaining) < Number(currentState.price || 25));
    $("identity-value").textContent = `${policy.principal_id || "principal-demo"} → ${policy.agent_id || "agent-demo"}`;
    $("recipient-value").textContent = policy.recipient || "—";
    $("expiry-value").textContent = `${formatDate(policy.expires_at)} (local time)`;
    $("resource-value").textContent = policy.resource || "—";
  }

  function renderAudit() {
    const body = $("audit-body");
    body.replaceChildren();
    if (!currentState.audit.length) {
      const row = node("tr");
      const cell = node("td", "table-empty", "No events yet. Create a policy to begin.");
      cell.colSpan = 6;
      row.append(cell);
      body.append(row);
      return;
    }
    currentState.audit.slice(0, 100).forEach((event) => {
      const row = node("tr");
      const time = node("td", "", formatDate(event.timestamp, true));
      time.title = formatDate(event.timestamp);
      const policy = node("td", "policy-id", shortened(event.policy_id));
      policy.title = event.policy_id || "";
      const decision = String(event.decision || "recorded");
      const denied = /deny|denied|reject|blocked/i.test(decision);
      const accepted = /allow|accept|approved|paid/i.test(decision);
      const decisionCell = node("td");
      decisionCell.append(node("span", `decision-tag ${denied ? "denied" : accepted ? "" : "info"}`, decision));
      row.append(time, policy, node("td", "", event.event || "—"), decisionCell, node("td", "", event.reason || "—"), node("td", "amount-cell", event.amount === null || event.amount === undefined ? "—" : `${formatNumber(event.amount)} SIM`));
      body.append(row);
    });
  }

  function renderState() {
    $("price-value").textContent = formatNumber(currentState.price || 25);
    $("spent-value").textContent = formatNumber(currentState.totals.spent || 0);
    $("accepted-value").textContent = formatNumber(currentState.totals.accepted || 0);
    $("denied-value").textContent = formatNumber(currentState.totals.denied || 0);
    $("policy-count").textContent = `${currentState.policies.length} ${currentState.policies.length === 1 ? "policy" : "policies"}`;
    if (!currentState.policies.some((policy) => policy.policy_id === selectedPolicyId)) {
      selectedPolicyId = currentState.policies.length ? currentState.policies[0].policy_id : "";
    }
    const select = $("policy-select");
    select.replaceChildren();
    if (!currentState.policies.length) {
      const option = node("option", "", "Create an authorization to begin");
      option.value = "";
      select.append(option);
    } else {
      currentState.policies.forEach((policy) => {
        const stateLabel = policy.revoked ? "revoked" : Number(policy.expires_at) <= Date.now() / 1000 ? "expired" : "active";
        const option = node("option", "", `${shortened(policy.policy_id)} · ${formatNumber(policy.remaining)} SIM · ${stateLabel}`);
        option.value = policy.policy_id;
        select.append(option);
      });
      select.value = selectedPolicyId;
    }
    renderPolicy();
    renderAudit();
    updateControls();
  }

  function refreshState() {
    if (refreshInFlight) return refreshInFlight;
    refreshInFlight = (async () => {
      try {
      const result = await request("/api/state");
      if (!result.ok) {
        $("connection-message").hidden = false;
        $("connection-message").textContent = result.data.error ? result.data.error.message : "State could not be loaded. Please refresh.";
        return;
      }
      currentState = {
        ...result.data,
        policies: Array.isArray(result.data.policies) ? result.data.policies : [],
        audit: Array.isArray(result.data.audit) ? result.data.audit : [],
        totals: result.data.totals || {},
      };
      $("connection-message").hidden = true;
      $("last-updated").textContent = `Updated ${new Date().toLocaleTimeString("en-GB", { hour12: false })}`;
      renderState();
      } finally { refreshInFlight = null; }
    })();
    return refreshInFlight;
  }

  async function runAction(operation) {
    if (busy) return;
    busy = true;
    updateControls();
    try {
      // A periodic refresh may already be reading the pre-action state. Finish
      // it before the mutation, so the final refresh always observes the write.
      if (refreshInFlight) await refreshInFlight;
      await operation();
    }
    catch (error) { feedback({ ok: false, status: 0, data: { error: { code: "CLIENT_ERROR", message: error.message || "The action could not be completed." } } }); }
    finally {
      await refreshState();
      busy = false;
      document.querySelectorAll(".scenario-button").forEach((button) => button.classList.remove("is-running"));
      updateControls();
    }
  }

  function renderScenarioResults() {
    $("scenario-empty").hidden = scenarioResults.size > 0;
    $("results-count").textContent = scenarioResults.size ? `${[...scenarioResults.values()].filter((result) => result.passed).length} / ${scenarioResults.size} passed` : "No runs yet";
    const container = $("scenario-results");
    container.replaceChildren();
    [...scenarioResults.entries()].reverse().forEach(([name, result]) => {
      const article = node("article", `scenario-result${result.passed ? "" : " is-failed"}`);
      const heading = node("div", "scenario-result-header");
      heading.append(node("strong", "", names[name] || name), node("span", `badge ${result.passed ? "badge-mint" : "badge-danger"}`, result.passed ? "Expected result" : "Check failed"));
      const list = node("ol", "result-steps");
      const steps = Array.isArray(result.steps) ? result.steps : [];
      steps.forEach((step, index) => {
        const item = node("li");
        const code = step.code || (step.error && step.error.code) || "";
        item.append(node("span", "", step.label || `Step ${index + 1}`), node("code", "", [step.status ? `HTTP ${step.status}` : "", code].filter(Boolean).join(" · ")));
        list.append(item);
      });
      if (!steps.length) {
        const item = node("li");
        item.append(node("span", "", result.error && result.error.message ? result.error.message : "No step details returned."));
        list.append(item);
      }
      article.append(heading, list);
      if (result.policy_id) article.append(node("p", "result-policy", `Policy ${shortened(result.policy_id)}`));
      container.append(article);
    });
  }

  async function runScenario(name) {
    const button = document.querySelector(`[data-scenario="${name}"]`);
    if (button) button.classList.add("is-running");
    const result = await request("/api/demo/scenario", { name });
    scenarioResults.delete(name);
    scenarioResults.set(name, result.ok ? result.data : { passed: false, error: result.data.error });
    if (result.data.policy_id) {
      selectedPolicyId = result.data.policy_id;
      $("action-feedback").hidden = true;
    }
    renderScenarioResults();
    if (button) button.classList.remove("is-running");
    return result;
  }

  $("policy-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (!event.currentTarget.reportValidity()) return;
    const spendingCap = Number($("spending-cap").value);
    const perPaymentCap = Number($("per-payment-cap").value);
    if (!Number.isSafeInteger(spendingCap) || !Number.isSafeInteger(perPaymentCap) || spendingCap < 1 || perPaymentCap < 1) {
      feedback({ ok: false, status: 0, data: { error: { code: "INVALID_AMOUNT", message: "Use positive whole numbers for both limits." } } });
      return;
    }
    runAction(async () => {
      const result = await request("/api/demo/authorize", { spending_cap: spendingCap, per_payment_cap: perPaymentCap, valid_for_seconds: Number($("valid-for").value) });
      if (result.ok && result.data.policy_id) selectedPolicyId = result.data.policy_id;
      feedback(result, "Signed authorization created. The agent may now request payments within these limits.", "AUTHORIZATION_CREATED");
    });
  });

  $("policy-select").addEventListener("change", () => {
    selectedPolicyId = $("policy-select").value;
    $("action-feedback").hidden = true;
    renderPolicy();
    updateControls();
  });

  $("pay-button").addEventListener("click", () => runAction(async () => {
    const result = await request("/api/demo/pay", { policy_id: selectedPolicyId });
    feedback(result, "Payment accepted. The server returned the paid API resource and recorded the simulated debit.", "PAYMENT_ACCEPTED");
  }));

  $("revoke-button").addEventListener("click", () => runAction(async () => {
    const result = await request("/api/demo/revoke", { policy_id: selectedPolicyId });
    feedback(result, "Authorization revoked. New payment attempts with this policy will be rejected after this committed change.", "AUTHORIZATION_REVOKED");
  }));

  document.querySelectorAll("[data-scenario]").forEach((button) => {
    button.addEventListener("click", () => runAction(async () => {
      const result = await runScenario(button.dataset.scenario);
      if (!result.ok) feedback(result);
    }));
  });

  $("run-all-button").addEventListener("click", () => runAction(async () => {
    for (const name of Object.keys(names)) await runScenario(name);
  }));
  $("refresh-button").addEventListener("click", () => runAction(async () => {}));
  updateControls();
  (async () => {
    const schema = await request("/openapi.json");
    demoControlsEnabled = Boolean(schema.ok && schema.data.paths && schema.data.paths["/api/demo/authorize"]);
    $("mode-message").textContent = demoControlsEnabled
      ? "Interactive demo · the server signs for the synthetic principal and agent."
      : "Read-only ledger · authorizations and payments are signed by the separate clients.";
    $("signing-note").textContent = demoControlsEnabled
      ? "Demo controls act for the principal. Synthetic private keys stay in the local demo process."
      : "The server holds only the principal public key. Use the signing clients to authorize, pay or revoke.";
    await refreshState();
    updateControls();
  })();
  window.setInterval(() => { if (!busy && !document.hidden) refreshState(); }, 8000);
})();

