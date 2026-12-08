/* Agent purchase center. Author: MU JIAN. Last modified by: MU JIAN. */
"use strict";

(() => {
  const byId = (id) => document.getElementById(id);
  const stateLabels = {prepared: "已准备", broadcast: "已广播", settled: "已付款待交付", delivered: "已交付", reverted: "链上失败", unknown: "状态未知"};
  const stateNotes = {
    prepared: "签名已保存在本机日志。恢复会继续处理同一笔交易。",
    broadcast: "等待原交易回执；不要重新发起购买。",
    settled: "付款已成功。恢复将继续领取这次购买的数据。",
    delivered: "购买已完成，无需再次付款。",
    reverted: "这笔交易在链上失败，可能已消耗 Gas；系统不会自动创建替代付款。",
    unknown: "状态尚未确认。先刷新查询，再按需恢复原购买。"
  };
  let configuration = null;
  let currentPreview = null;
  let busy = false;
  let latestHistory = {rows: []};
  let filterRequest = 0;

  function setText(id, value) { byId(id).textContent = value; }
  function isQuantity(value) { return (typeof value === "string" && /^\d+$/.test(value)) || (typeof value === "number" && Number.isSafeInteger(value) && value >= 0); }
  function decimalUnits(value, places = 18) {
    if (!isQuantity(value)) return "未知";
    const amount = BigInt(value);
    const scale = 10n ** BigInt(places);
    const whole = (amount / scale).toString();
    const fraction = (amount % scale).toString().padStart(places, "0").replace(/0+$/, "");
    return fraction ? whole + "." + fraction : whole;
  }
  function eth(value) { const amount = decimalUnits(value); return amount === "未知" ? amount : amount + " test ETH"; }
  function gwei(value) { const amount = decimalUnits(value, 9); return amount === "未知" ? amount : amount + " gwei"; }
  function quantity(value) { return isQuantity(value) ? BigInt(value).toString() : "未知"; }
  function shortHash(value) { return typeof value === "string" && value.length > 23 ? value.slice(0, 12) + "…" + value.slice(-8) : (value || "未知"); }
  function dateTime(value) {
    if (value === null || value === undefined || value === "") return "未知";
    const date = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(date.getTime()) ? "未知" : date.toISOString().replace("T", " ").replace(/\.\d{3}Z$/, " UTC");
  }
  function message(text, kind = "") {
    const target = byId("app-message");
    target.className = "message" + (kind ? " " + kind : "");
    target.textContent = text;
  }
  function badge(element, label, kind = "neutral") {
    element.className = "badge" + (kind ? " " + kind : "");
    element.textContent = label;
  }
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function errorMessage(body, fallback) {
    const error = body && typeof body === "object" ? body.error : null;
    if (error && typeof error.message === "string") return error.message;
    if (typeof error === "string") return error;
    if (body && typeof body.detail === "string") return body.detail;
    return fallback;
  }
  async function request(path, options = {}) {
    const response = await fetch(path, {credentials: "same-origin", cache: "no-store", ...options});
    let body;
    try { body = await response.json(); }
    catch (_) { throw new Error("服务没有返回有效结果。请刷新状态，勿重复付款。"); }
    if (!response.ok) throw new Error(errorMessage(body, "请求未完成（HTTP " + response.status + "）。请刷新状态后检查。"));
    return body;
  }
  function post(path, body) {
    return request(path, {method: "POST", headers: {"Content-Type": "application/json", "X-Center-Token": configuration.csrf_token}, body: JSON.stringify(body)});
  }
  function previewCurrent() {
    return currentPreview && currentPreview.allowed === true && (currentPreview.fee || {}).complete === true && typeof currentPreview.preview_id === "string" && Number.isFinite(Date.parse(currentPreview.expires_at)) && Date.parse(currentPreview.expires_at) > Date.now();
  }
  function updateButtons() {
    const available = !!configuration && !busy && configuration.busy !== true;
    byId("create-preview").disabled = !available;
    byId("confirm-payment").disabled = !available || !previewCurrent();
    byId("refresh-center").disabled = busy;
    byId("apply-filters").disabled = busy || !configuration;
    byId("clear-filters").disabled = busy || !configuration;
    byId("history-state").disabled = busy || !configuration;
    byId("history-search").disabled = busy || !configuration;
    document.querySelectorAll("[data-recover]").forEach((button) => { button.disabled = !available; });
    byId("main-content").setAttribute("aria-busy", String(busy));
  }
  function updateExpiry() {
    if (currentPreview) {
      const validUntil = Date.parse(currentPreview.expires_at);
      if (!Number.isFinite(validUntil) || validUntil <= Date.now()) {
        setText("preview-expiry", "预览已过期。请重新获取费用预览。");
        badge(byId("preview-badge"), "已过期", "neutral");
      } else {
        setText("preview-expiry", "有效至 " + dateTime(currentPreview.expires_at) + " · 签名前仍会重新检查");
      }
    }
    updateButtons();
  }
  function addReason(text, kind) { byId("preview-reasons").append(node("li", text, kind)); }
  function renderPreview(preview) {
    currentPreview = preview;
    const fee = preview.fee || {};
    setText("fee-total", eth(fee.total_fee_wei));
    setText("execution-fee", eth(fee.execution_fee_wei));
    setText("l1-fee", eth(fee.l1_data_fee_wei));
    setText("operator-fee", eth(fee.operator_fee_wei));
    setText("gas-limit", quantity(fee.gas_limit));
    setText("gas-price", gwei(fee.gas_price_wei));
    setText("wallet-balance", eth(fee.wallet_balance_wei));
    setText("remaining-budget", eth(preview.policy_remaining_wei));
    if (preview.payment_amount_wei !== undefined) setText("purchase-price", eth(preview.payment_amount_wei));
    byId("preview-reasons").replaceChildren();
    (Array.isArray(preview.reasons) ? preview.reasons : []).forEach((reason) => {
      addReason(typeof reason === "string" ? reason : (reason.message || reason.code || "付款检查未通过"));
    });
    if (fee.complete === false) addReason("费用信息不完整，确认付款已停用。请稍后重新预览。", "info");
    (Array.isArray(fee.warnings) ? fee.warnings : []).forEach((warning) => { addReason(String(warning), "info"); });
    if (preview.allowed === true) {
      badge(byId("preview-badge"), "预检通过", "");
      addReason("当前预检通过。确认后才会签名并发送付款。", "ok");
    } else badge(byId("preview-badge"), "暂不能付款", "error");
    updateExpiry();
  }
  function hashElement(hash, className = "tx-link") {
    if (configuration && configuration.mode === "base-sepolia" && /^0x[0-9a-fA-F]{64}$/.test(hash || "")) {
      const link = node("a", shortHash(hash), className);
      link.href = "https://sepolia.basescan.org/tx/" + hash;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.title = hash;
      return link;
    }
    const span = node("span", shortHash(hash), "mono");
    if (typeof hash === "string") span.title = hash;
    return span;
  }
  function renderRecovery(history) {
    const rows = Array.isArray(history.rows) ? history.rows : [];
    setText("status-count", rows.length + " 笔记录");
    byId("recovery-empty").hidden = rows.length > 0;
    const list = byId("recovery-list");
    list.replaceChildren();
    rows.forEach((row) => {
      const canRecover = ["prepared", "broadcast", "settled", "unknown"].includes(row.state);
      const samePolicy = typeof row.policy_id === "string" && typeof configuration.policy_id === "string" && row.policy_id.toLowerCase() === configuration.policy_id.toLowerCase();
      const item = node("article", undefined, "card recovery-row");
      const content = node("div");
      const heading = node("div", undefined, "row-heading");
      heading.append(node("h3", "原购买 " + shortHash(row.transaction_hash)));
      const tag = node("span");
      badge(tag, stateLabels[row.state] || "状态未知", row.state === "delivered" ? "" : row.state === "reverted" ? "error" : "neutral");
      heading.append(tag);
      const hash = node("p", undefined, "mono");
      hash.append(hashElement(row.transaction_hash));
      const meta = node("p", dateTime(row.created_at) + " · API 价款 " + eth(row.payment_amount_wei) + " · Gas " + eth((row.gas_fee || {}).total_fee_wei), "row-meta");
      const note = node("p", stateNotes[row.state] || stateNotes.unknown, "row-note");
      if (["unavailable", "unknown"].includes(row.chain_status)) note.textContent += " 链上状态暂无法确认，当前显示本机日志记录。";
      if (canRecover && !samePolicy) note.textContent += " 使用该授权启动购买中心后可恢复。";
      content.append(heading, hash, meta, note);
      item.append(content);
      if (canRecover && samePolicy) {
        const button = node("button", "恢复原购买", "button secondary");
        button.type = "button";
        button.dataset.recover = row.transaction_hash || "";
        button.addEventListener("click", () => recoverPurchase(row.transaction_hash));
        item.append(button);
      }
      list.append(item);
    });
    updateButtons();
  }
  function renderHistory(history) {
    const rows = Array.isArray(history.rows) ? history.rows : [];
    const fees = history.gas_fees || {};
    setText("history-purchase-total", eth(history.purchase_total_wei));
    setText("history-fee-total", eth(fees.total_fee_wei));
    setText("history-fee-note", fees.complete === false ? "费用不完整 · 已知部分 " + eth(fees.known_fee_wei) : "包含链上失败交易的费用");
    setText("history-count", String(rows.length));
    byId("history-empty").hidden = rows.length > 0;
    const table = byId("history-rows");
    table.replaceChildren();
    rows.forEach((row) => {
      const tr = node("tr");
      tr.append(node("td", dateTime(row.created_at)));
      const tx = node("td", undefined, "tx-cell");
      tx.append(hashElement(row.transaction_hash), node("small", "授权 " + shortHash(row.policy_id)));
      tx.title = "交易 " + (row.transaction_hash || "未知") + "\n授权 " + (row.policy_id || "未知");
      tr.append(tx);
      const state = node("td");
      const stateBadge = node("span");
      badge(stateBadge, stateLabels[row.state] || "状态未知", row.state === "delivered" ? "" : row.state === "reverted" ? "error" : "neutral");
      state.append(stateBadge);
      tr.append(state, node("td", row.state === "reverted" ? "未成交" : decimalUnits(row.payment_amount_wei)));
      const fee = row.gas_fee || {};
      const feeCell = node("td", decimalUnits(fee.total_fee_wei));
      if (fee.complete === false || !isQuantity(fee.total_fee_wei)) feeCell.append(node("small", "部分费用未知", "fee-partial"));
      const breakdown = "执行 " + eth(fee.execution_fee_wei) + " · L1 " + eth(fee.l1_data_fee_wei) + " · Operator " + eth(fee.operator_fee_wei);
      feeCell.title = breakdown;
      const payer = node("td", shortHash(row.payer_address), "mono");
      payer.title = row.payer_address || "未知";
      tr.append(feeCell, payer);
      table.append(tr);
    });
  }
  function filterQuery() {
    const params = new URLSearchParams();
    if (byId("history-state").value) params.set("state", byId("history-state").value);
    if (byId("history-search").value.trim()) params.set("search", byId("history-search").value.trim());
    return params.toString() ? "?" + params.toString() : "";
  }
  async function loadHistory() {
    const sequence = ++filterRequest;
    const query = filterQuery();
    const history = query ? await request("/api/history" + query) : latestHistory;
    if (sequence !== filterRequest) return;
    renderHistory(history);
    byId("download-csv").href = "/api/history.csv" + query;
  }
  async function loadCenter() {
    const data = await request("/api/center");
    configuration = data;
    latestHistory = data.history || {rows: []};
    const local = data.mode === "local-evm";
    badge(byId("network-badge"), local ? "本地 EVM · 测试资金" : "Base Sepolia · 测试网", "neutral");
    setText("network-note", local ? "本地演示使用真实 Solidity 合约和模拟测试资金；这里的费用不代表公网价格。" : "此客户端使用本机 Agent 密钥连接 Base Sepolia；所有金额为 test ETH。");
    setText("agent-address", data.agent || "未知");
    setText("contract-address", data.contract || "未知");
    setText("policy-id", data.policy_id || "未知");
    setText("chain-id", String(data.chain_id || "未知"));
    setText("purchase-price", eth(data.price_wei));
    const limits = data.limits || {};
    setText("max-fee-limit", limits.max_fee_wei === null || limits.max_fee_wei === undefined ? "未设置" : eth(limits.max_fee_wei));
    setText("max-price-limit", limits.max_gas_price_wei === null || limits.max_gas_price_wei === undefined ? "未设置" : gwei(limits.max_gas_price_wei));
    setText("reserve-limit", eth(limits.min_balance_wei));
    renderRecovery(latestHistory);
    await loadHistory();
    updateButtons();
  }
  function showResult(result) {
    const status = result.status;
    const success = status === 200;
    const text = success ? "数据已交付，购买完成。" : errorMessage(result.body, result.recoverable ? "操作尚未完成。请查看原交易状态，按需恢复购买。" : "本次请求未完成，请检查拒绝原因。");
    byId("last-result").hidden = false;
    setText("result-text", text);
    const hash = byId("result-hash");
    hash.replaceChildren();
    if (result.transaction_hash) { hash.append(node("span", "原交易："), hashElement(result.transaction_hash)); }
    else hash.textContent = "未创建新的付款交易。";
    setText("result-fee", result.transaction_hash ? "实际链上费用：" + eth((result.gas_fee || {}).total_fee_wei) : "没有新的付款交易回执。" );
    const data = result.body && result.body.data;
    byId("result-data-container").hidden = data === undefined;
    byId("result-data").textContent = data === undefined ? "" : JSON.stringify(data, null, 2).slice(0, 30000);
    message(text, success ? "success" : "error");
  }
  async function operation(label, action) {
    if (busy || !configuration) return;
    busy = true;
    updateButtons();
    message(label, "busy");
    try { await action(); }
    catch (error) { message(error instanceof Error ? error.message : "操作未完成。请刷新状态检查原交易。", "error"); }
    finally { busy = false; updateButtons(); }
  }
  async function recoverPurchase(hash) {
    if (typeof hash !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(hash)) return;
    await operation("正在恢复原购买；不会创建替代付款……", async () => {
      currentPreview = null;
      badge(byId("preview-badge"), "需重新预览", "neutral");
      setText("preview-expiry", "恢复完成后，如需再次购买，请重新获取费用预览。");
      const result = await post("/api/recover", {transaction_hash: hash});
      showResult(result);
      await loadCenter();
    });
  }
  function activateTab(id, focus = false) {
    ["preview", "recovery", "history"].forEach((name) => {
      const selected = name === id;
      byId("tab-" + name).setAttribute("aria-selected", String(selected));
      byId("tab-" + name).tabIndex = selected ? 0 : -1;
      byId("panel-" + name).hidden = !selected;
    });
    if (focus) byId("tab-" + id).focus();
  }
  const tabs = ["preview", "recovery", "history"];
  tabs.forEach((name, index) => {
    const tab = byId("tab-" + name);
    tab.addEventListener("click", () => activateTab(name));
    tab.addEventListener("keydown", (event) => {
      let next;
      if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
      if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = tabs.length - 1;
      if (next !== undefined) { event.preventDefault(); activateTab(tabs[next], true); }
    });
  });
  byId("create-preview").addEventListener("click", () => operation("正在查询费用预览；不会签名或发送付款……", async () => {
    currentPreview = null;
    updateButtons();
    const preview = await post("/api/preview", {});
    renderPreview(preview);
    message(preview.allowed ? "费用预览已就绪。请核对后确认购买。" : "当前请求未通过预检，请查看下方原因。", preview.allowed ? "success" : "error");
  }));
  byId("confirm-payment").addEventListener("click", () => {
    if (!previewCurrent()) { updateExpiry(); return; }
    const previewId = currentPreview.preview_id;
    currentPreview = null;
    badge(byId("preview-badge"), "预览已使用", "neutral");
    setText("preview-expiry", "本次确认已提交。再次购买前需重新预览。");
    return operation("正在检查并提交付款。请等待结果，勿重复点击……", async () => {
      let result;
      try { result = await post("/api/pay", {preview_id: previewId}); }
      catch (error) {
        try { await loadCenter(); } catch (_) { /* Keep the original uncertainty message. */ }
        throw error;
      }
      showResult(result);
      await loadCenter();
    });
  });
  byId("refresh-center").addEventListener("click", () => operation("正在只读查询原交易状态……", async () => {
    await loadCenter();
    message("状态已刷新；没有签名或广播付款。", "success");
  }));
  byId("history-filters").addEventListener("submit", (event) => {
    event.preventDefault();
    operation("正在筛选账单……", async () => { await loadHistory(); message("账单已按筛选条件更新。", "success"); });
  });
  byId("clear-filters").addEventListener("click", () => operation("正在读取全部账单……", async () => {
    byId("history-state").value = "";
    byId("history-search").value = "";
    await loadHistory();
    message("已显示全部购买记录。", "success");
  }));
  window.setInterval(updateExpiry, 1000);
  updateButtons();
  loadCenter().then(() => message("已连接购买中心。先获取费用预览，再确认付款。", "success")).catch((error) => {
    message((error instanceof Error ? error.message : "连接失败。") + " 请检查本机服务后刷新页面。", "error");
    updateButtons();
  });
})();
