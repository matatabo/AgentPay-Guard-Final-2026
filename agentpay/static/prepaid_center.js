/* Prepaid call packs. Author: MU JIAN. Last modified by: MU JIAN. */
"use strict";
(() => {
  const el = (id) => document.getElementById(id);
  const paymentStates = {prepared: "付款已准备", broadcast: "等待付款回执", settled: "已付款待领取次数包", delivered: "次数包已交付", reverted: "付款链上失败", unknown: "状态未知"};
  let configuration = null;
  let packConfiguration = null;
  let snapshot = {packs: [], usage_history: [], pending_purchases: []};
  let currentPreview = null;
  let busy = false;
  let ready = false;
  const interruptedCalls = new Map();

  function text(id, value) { el(id).textContent = value; }
  function node(tag, value, className) { const item = document.createElement(tag); if (value !== undefined) item.textContent = value; if (className) item.className = className; return item; }
  function quantity(value) { return (typeof value === "string" && /^\d+$/.test(value)) || (typeof value === "number" && Number.isSafeInteger(value) && value >= 0); }
  function units(value, places = 18) {
    if (!quantity(value)) return "未知";
    const amount = BigInt(value), scale = 10n ** BigInt(places);
    const fraction = (amount % scale).toString().padStart(places, "0").replace(/0+$/, "");
    return (amount / scale).toString() + (fraction ? "." + fraction : "");
  }
  function eth(value) { return quantity(value) ? units(value) + " test ETH" : "未知"; }
  function count(value) { return quantity(value) ? BigInt(value).toString() : "未知"; }
  function short(value) { return typeof value === "string" && value.length > 22 ? value.slice(0, 12) + "…" + value.slice(-8) : (value || "未知"); }
  function date(value) {
    if (value === undefined || value === null || value === "") return "未知";
    const d = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(d.getTime()) ? "未知" : d.toISOString().replace("T", " ").replace(/\.\d{3}Z$/, " UTC");
  }
  function badge(item, value, kind = "neutral") { item.className = "badge " + kind; item.textContent = value; }
  function message(value, kind = "") { el("app-message").className = "message" + (kind ? " " + kind : ""); text("app-message", value); }
  function failure(body, fallback) { return body && body.error && typeof body.error.message === "string" ? body.error.message : fallback; }
  async function request(path, options = {}) {
    const response = await fetch(path, {credentials: "same-origin", cache: "no-store", ...options});
    let body;
    try { body = await response.json(); } catch (_) { throw new Error("服务未返回有效结果。请刷新状态，勿重新发起不确定的操作。"); }
    if (!response.ok) throw new Error(failure(body, "请求未完成（HTTP " + response.status + "），请检查原记录。"));
    return body;
  }
  function post(path, body) { return request(path, {method: "POST", headers: {"Content-Type": "application/json", "X-Center-Token": configuration.csrf_token}, body: JSON.stringify(body)}); }
  function validPreview() { return currentPreview && currentPreview.allowed === true && (currentPreview.fee || {}).complete === true && typeof currentPreview.preview_id === "string" && Date.parse(currentPreview.expires_at) > Date.now(); }
  function buttons() {
    const available = ready && configuration && !busy && configuration.busy !== true;
    el("create-preview").disabled = !available;
    el("confirm-payment").disabled = !available || !validPreview();
    el("refresh-center").disabled = busy;
    document.querySelectorAll("[data-action]").forEach((button) => { button.disabled = !available || button.dataset.unavailable === "true"; });
    el("main-content").setAttribute("aria-busy", String(busy));
  }
  function invalidatePreview(reason) { currentPreview = null; badge(el("preview-badge"), "需重新预览"); text("preview-expiry", reason); buttons(); }
  function expiry() {
    if (currentPreview && Date.parse(currentPreview.expires_at) <= Date.now()) {
      badge(el("preview-badge"), "已过期"); text("preview-expiry", "预览已过期，请重新获取费用预览。");
    }
    buttons();
  }
  function renderPreview(result) {
    currentPreview = result;
    const fee = result.fee || {};
    text("estimated-fee", eth(fee.total_fee_wei));
    text("execution-fee", eth(fee.execution_fee_wei)); text("l1-fee", eth(fee.l1_data_fee_wei)); text("operator-fee", eth(fee.operator_fee_wei));
    text("gas-price", quantity(fee.gas_price_wei) ? units(fee.gas_price_wei, 9) + " gwei" : "未知");
    text("wallet-balance", eth(fee.wallet_balance_wei)); text("remaining-budget", eth(result.policy_remaining_wei));
    text("preview-expiry", "有效至 " + date(result.expires_at) + " · 签名前仍会重新检查");
    badge(el("preview-badge"), result.allowed ? "预检通过" : "预检拒绝", result.allowed ? "" : "error");
    el("preview-reasons").replaceChildren();
    (result.reasons || []).forEach((reason) => el("preview-reasons").append(node("li", typeof reason === "string" ? reason : (reason.message || reason.code))));
    if (fee.complete === false) el("preview-reasons").append(node("li", "部分费用未知，不能确认付款。"));
    if (result.allowed) el("preview-reasons").append(node("li", "确认后才会签名并付款；本次购买的是一整个次数包。", "ok"));
    buttons();
  }
  function hash(hash) { const value = node("span", short(hash), "mono"); value.title = hash || "未知"; return value; }
  function packHash(pack) { return pack.purchase_transaction_hash || pack.transaction_hash; }
  function usageHash(entry) { return entry.transaction_hash || entry.purchase_transaction_hash || entry.pack_transaction_hash; }
  function pendingEntry(tx) { return (snapshot.usage_history || []).find((item) => usageHash(item) === tx && ["prepared", "pending", "submitted", "uncertain"].includes(item.state)); }
  function callPending(tx) { return pendingEntry(tx) || interruptedCalls.get(tx); }
  function renderPacks() {
    const packs = Array.isArray(snapshot.packs) ? snapshot.packs : [];
    const unavailable = Array.isArray(snapshot.unavailable_packs) ? snapshot.unavailable_packs : [];
    el("pack-status-note").hidden = unavailable.length === 0;
    text("pack-status-note", unavailable.length ? "有 " + unavailable.length + " 笔购包权益暂未确认。请检查原付款或稍后刷新；无法确认的次数不计入使用和摊销汇总。" : "");
    text("pack-count", packs.length + " 个次数包"); el("packs-empty").hidden = packs.length > 0;
    el("pack-list").replaceChildren();
    packs.forEach((pack) => {
      const tx = packHash(pack), pending = callPending(tx);
      const item = node("article", undefined, "card recovery-row pack-row");
      const content = node("div"); const heading = node("div", undefined, "row-heading");
      heading.append(node("h3", count(pack.units) + " 次调用包"), hash(tx));
      const balance = node("div", undefined, "pack-balance");
      [["已使用", pack.used, ""], ["剩余", pack.remaining, "available"], ["总次数", pack.units, ""]].forEach(([label, value, style]) => { const term = node("span", label, style); term.append(node("strong", count(value))); balance.append(term); });
      content.append(heading, balance, node("p", "调用不会产生新的链上付款；每次使用扣 1 次。", "row-note"));
      if (pending) content.append(node("p", "上一次调用结果尚未确认。恢复会复用原请求 ID，不重复扣次。", "row-note"));
      const button = node("button", pending ? "恢复未完成调用" : quantity(pack.remaining) && BigInt(pack.remaining) === 0n ? "次数已用完" : "使用 1 次 API", "button primary call-button");
      button.type = "button"; button.dataset.action = "use";
      button.dataset.unavailable = String(!pending && (!quantity(pack.remaining) || BigInt(pack.remaining) === 0n));
      button.addEventListener("click", () => consume(tx));
      item.append(content, button); el("pack-list").append(item);
    });
    el("pending-purchases").replaceChildren();
    (snapshot.pending_purchases || []).forEach((row) => {
      const item = node("article", undefined, "card recovery-row"), content = node("div");
      content.append(node("h3", paymentStates[row.state] || "付款状态待确认"), hash(row.transaction_hash));
      content.append(node("p", row.state === "reverted" ? "原付款执行失败，可能已消耗 Gas。不会自动创建替代付款。" : "继续原付款或领取已买权益，不创建第二笔付款。", "row-note"));
      item.append(content);
      if (["prepared", "broadcast", "settled", "unknown"].includes(row.state)) {
        const button = node("button", "恢复原付款", "button secondary"); button.type = "button"; button.dataset.action = "recover"; button.addEventListener("click", () => recoverPurchase(row.transaction_hash)); item.append(button);
      }
      el("pending-purchases").append(item);
    });
    renderUsage(); buttons();
  }
  function renderUsage() {
    const entries = Array.isArray(snapshot.usage_history) ? snapshot.usage_history : [];
    text("usage-count", entries.length + " 条记录"); el("usage-empty").hidden = entries.length > 0;
    el("usage-rows").replaceChildren();
    entries.forEach((entry) => {
      const row = node("tr"), txCell = node("td"), idCell = node("td");
      txCell.append(hash(usageHash(entry))); idCell.append(hash(entry.request_id));
      const completed = entry.state === "completed" || entry.state === "delivered" || entry.state === "complete";
      const status = completed ? (entry.status === 200 || entry.status === undefined ? "已完成调用" : "请求已结束 · HTTP " + entry.status) : ["failed", "rejected"].includes(entry.state) ? "请求被拒绝" : "结果待确认，可恢复";
      row.append(node("td", date(entry.created_at)), txCell, idCell, node("td", status, "usage-state")); el("usage-rows").append(row);
    });
  }
  function renderBills() {
    const history = snapshot.history || (configuration && configuration.history) || {rows: []};
    const rows = Array.isArray(history.rows) ? history.rows : [], fees = history.gas_fees || {};
    text("purchase-total", eth(history.purchase_total_wei)); text("gas-total", eth(fees.total_fee_wei));
    text("gas-total-note", fees.complete === false ? "费用不完整，未知部分不会当作零" : "按交易哈希去重，包含失败交易费用");
    text("calls-used", count(snapshot.calls_used));
    if (fees.complete === true && quantity(fees.total_fee_wei) && quantity(snapshot.calls_used) && BigInt(snapshot.calls_used) > 0n) {
      const total = BigInt(fees.total_fee_wei), calls = BigInt(snapshot.calls_used), average = total / calls;
      text("amortized-fee", (total % calls ? "约 " : "") + eth(average.toString()));
      text("amortized-note", "实际总 Gas ÷ " + calls + " 次成功使用" + (total % calls ? "，向下取整至 wei。" : "。") + "这是费用摊销，不是每次调用的新交易费。");
    } else {
      text("amortized-fee", quantity(snapshot.calls_used) && BigInt(snapshot.calls_used) === 0n ? "尚未使用" : "未知");
      text("amortized-note", "购包实际总 Gas ÷ 已成功使用次数；未使用或费用不完整时不计算。");
    }
    el("bills-empty").hidden = rows.length > 0; el("bill-rows").replaceChildren();
    rows.forEach((entry) => {
      const row = node("tr"), tx = node("td"); tx.append(hash(entry.transaction_hash));
      row.append(node("td", date(entry.created_at)), tx, node("td", paymentStates[entry.state] || "状态未知"), node("td", entry.state === "reverted" ? "未成交" : units(entry.payment_amount_wei)), node("td", units((entry.gas_fee || {}).total_fee_wei))); el("bill-rows").append(row);
    });
  }
  async function load() {
    ready = false;
    buttons();
    const info = await request("/api/center");
    configuration = info;
    if (!packConfiguration) packConfiguration = await request("/api/pack/config");
    const data = await request("/api/packs"); snapshot = data;
    text("agent-address", info.agent || "未知"); text("contract-address", info.contract || "未知"); text("policy-id", info.policy_id || "未知"); text("chain-id", count(info.chain_id));
    text("pack-units", count(packConfiguration.units)); text("unit-price", eth(packConfiguration.unit_price_wei)); text("pack-price", eth(packConfiguration.package_price_wei));
    text("confirm-payment", "确认购买 " + count(packConfiguration.units) + " 次包");
    text("network-note", info.mode === "local-evm" ? "本地 EVM · 合成测试资金与数据 · 费用不代表公网价格。每次重启演示会使用新的本地链。" : "Base Sepolia 测试网 · 所有金额为 test ETH。已付款权益由商家网关持久化计次。");
    ready = true;
    renderPacks(); renderBills(); buttons();
  }
  function result(response, fallback) {
    const successful = response.status === 200;
    const label = successful ? fallback : failure(response.body, response.recoverable ? "结果尚未确认。请恢复同一次操作，勿另建新购买或调用。" : "本次请求未完成，请检查状态。");
    el("last-result").hidden = false; text("result-text", label);
    const tx = response.transaction_hash || (response.body && response.body.pack && packHash(response.body.pack));
    text("result-hash", tx ? "所属原付款：" + tx : "没有创建新的付款交易。");
    const data = response.body && response.body.data;
    el("result-data-wrap").hidden = data === undefined; text("result-data", data === undefined ? "" : JSON.stringify(data, null, 2).slice(0, 30000));
    message(label, successful ? "success" : "error");
  }
  async function action(label, operation) {
    if (busy || !configuration) return;
    busy = true; buttons(); message(label, "busy");
    try { await operation(); }
    catch (error) { message(error instanceof Error ? error.message : "操作未完成，请检查原记录。", "error"); }
    finally { busy = false; buttons(); }
  }
  function newRequestId() { const bytes = new Uint8Array(32); crypto.getRandomValues(bytes); return "0x" + Array.from(bytes, (v) => v.toString(16).padStart(2, "0")).join(""); }
  async function consume(tx) {
    if (typeof tx !== "string" || !/^0x[0-9a-fA-F]{64}$/.test(tx)) return;
    await action("正在使用已买次数；不发送新的链上付款……", async () => {
      const old = pendingEntry(tx) || interruptedCalls.get(tx);
      const requestId = old && old.request_id ? old.request_id : newRequestId();
      interruptedCalls.set(tx, {transaction_hash: tx, request_id: requestId});
      invalidatePreview("调用后如需购包，请重新获取预览。");
      let response;
      try { response = await post("/api/pack/use", {transaction_hash: tx, request_id: requestId}); }
      catch (error) { try { await load(); } catch (_) { /* Preserve the uncertain call and its ID. */ } throw error; }
      if (!response.recoverable) interruptedCalls.delete(tx);
      else interruptedCalls.set(tx, {transaction_hash: tx, request_id: response.request_id || requestId});
      result(response, "本次数据已返回，扣除 1 次使用权益。重复恢复同一请求不会再次扣次。");
      await load();
    });
  }
  async function recoverPurchase(tx) {
    await action("正在恢复原付款和原次数包，不创建替代付款……", async () => {
      invalidatePreview("恢复后如需购买新的次数包，请重新预览。");
      const response = await post("/api/recover", {transaction_hash: tx}); result(response, "原次数包已领取，未增加第二笔购买。"); await load();
    });
  }
  function activate(name, focus = false) { ["buy", "use", "bills"].forEach((item) => { const selected = item === name; el("tab-" + item).setAttribute("aria-selected", String(selected)); el("tab-" + item).tabIndex = selected ? 0 : -1; el("panel-" + item).hidden = !selected; }); if (focus) el("tab-" + name).focus(); }
  const tabs = ["buy", "use", "bills"];
  tabs.forEach((name, index) => {
    el("tab-" + name).addEventListener("click", () => activate(name));
    el("tab-" + name).addEventListener("keydown", (event) => { let next; if (event.key === "ArrowRight") next = (index + 1) % 3; if (event.key === "ArrowLeft") next = (index + 2) % 3; if (event.key === "Home") next = 0; if (event.key === "End") next = 2; if (next !== undefined) { event.preventDefault(); activate(tabs[next], true); } });
  });
  el("create-preview").addEventListener("click", () => action("正在预览整个次数包的付款费用……", async () => { currentPreview = null; const preview = await post("/api/preview", {}); renderPreview(preview); message(preview.allowed ? "预览已就绪。确认前请核对套餐总价与 Gas。" : "当前授权或费用检查未通过，请查看拒绝原因。", preview.allowed ? "success" : "error"); }));
  el("confirm-payment").addEventListener("click", () => {
    if (!validPreview()) { expiry(); return; }
    const previewId = currentPreview.preview_id;
    invalidatePreview("这份预览已提交；再次购包前需要重新预览。");
    return action("正在提交购包付款，请等待结果……", async () => {
      let response;
      try { response = await post("/api/pay", {preview_id: previewId}); }
      catch (error) { try { await load(); } catch (_) { /* No automatic second payment. */ } throw error; }
      result(response, "次数包购买完成。还未使用任何一次新增权益。可进入“使用与恢复”领取数据。"); await load();
    });
  });
  el("refresh-center").addEventListener("click", () => action("正在查询付款与计次状态……", async () => { await load(); message("状态已更新，没有新付款或新调用。", "success"); }));
  window.setInterval(expiry, 1000); buttons();
  load().then(() => message("已连接次数包中心。先预览并购买，再使用已买次数。", "success")).catch((error) => { message(error instanceof Error ? error.message : "无法连接服务。", "error"); buttons(); });
})();
