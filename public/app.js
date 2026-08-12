const $ = (selector) => document.querySelector(selector);
const dialog = $("#access-dialog");
let accessSecret = sessionStorage.getItem("cs_status_secret") || "";

const escapeHtml = (value) => String(value ?? "—").replace(/[&<>'"]/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;"
}[char]));
const number = (value, digits = 2) => value == null ? "—" : Number(value).toLocaleString("zh-CN", { maximumFractionDigits: digits });
const money = (value) => value == null ? "—" : `${Number(value) >= 0 ? "+" : ""}${number(value)} U`;
const dateTime = (value) => value ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(value)) : "—";
const badge = (text, type = "") => `<span class="badge ${escapeHtml(type.toLowerCase())}">${escapeHtml(text)}</span>`;
const emptyRow = (columns, message) => `<tr><td class="empty" colspan="${columns}">${escapeHtml(message)}</td></tr>`;

function render(data) {
  const summary = data.summary || {};
  $("#metric-signals").textContent = number(summary.signals, 0);
  $("#metric-open").textContent = number(summary.open_trades, 0);
  $("#metric-pnl").textContent = money(summary.net_pnl);
  $("#metric-pnl").className = Number(summary.net_pnl) >= 0 ? "positive" : "negative";
  $("#metric-closed").textContent = `已结算 ${number(summary.closed_trades, 0)} 笔`;
  $("#metric-win-rate").textContent = `${number(summary.win_rate)}%`;
  $("#last-sync").textContent = dateTime(data.generated_at);

  $("#count-signals").textContent = data.signals.length;
  $("#count-emails").textContent = data.emails.length;
  $("#count-trades").textContent = data.trades.length;
  $("#count-reviews").textContent = data.reviews.length;

  $("#signals-body").innerHTML = data.signals.length ? data.signals.map((row) => `<tr>
    <td class="main-cell"><strong>${escapeHtml(row.symbol)}</strong><small>${dateTime(row.observed_time)} · ${escapeHtml(row.strategy_version)}</small></td>
    <td>${badge(row.direction, row.direction)}</td><td class="mono">${number(row.score, 1)} · ${escapeHtml(row.tier)}</td>
    <td class="mono">${number(row.reference_entry, 8)}</td><td class="mono"><span class="negative">${number(row.stop_price, 8)}</span><br><span class="positive">${number(row.take_profit_price, 8)}</span></td>
    <td class="mono">${money(-Number(row.planned_loss || 0))}</td><td>${badge(row.lifecycle_status, row.lifecycle_status === "open" ? "open" : row.lifecycle_status === "closed" ? "closed" : "pending")}</td>
  </tr>`).join("") : emptyRow(7, "尚无信号记录，等待下一次 Shadow 扫描");

  $("#emails-body").innerHTML = data.emails.length ? data.emails.map((row) => `<tr>
    <td class="mono">${dateTime(row.created_at)}</td><td class="main-cell"><strong>${escapeHtml(row.subject)}</strong><small>${escapeHtml(row.signal_key)}</small></td>
    <td class="mono">${escapeHtml(row.strategy_version)}</td><td>${badge(row.shadow ? "SHADOW" : "FORMAL", row.shadow ? "pending" : "sent")}</td>
    <td class="mono">${number(row.attempt_count, 0)}</td><td>${badge(row.status, row.status)}</td>
  </tr>`).join("") : emptyRow(6, "尚无邮件记录；正式邮件发送当前保持关闭");

  $("#trades-body").innerHTML = data.trades.length ? data.trades.map((row) => {
    const costs = Number(row.fees || 0) + Number(row.slippage_cost || 0) - Number(row.funding_pnl || 0);
    const pnlClass = Number(row.net_pnl || 0) >= 0 ? "positive" : "negative";
    return `<tr><td class="main-cell"><strong>${escapeHtml(row.symbol)}</strong><small>${dateTime(row.entry_time)} · ${escapeHtml(row.strategy_version)}</small></td>
      <td>${badge(row.direction, row.direction)}</td><td class="mono">${number(row.entry_price, 8)} → ${number(row.exit_price, 8)}</td>
      <td class="mono">${escapeHtml(row.outcome)}</td><td class="mono ${pnlClass}">${money(row.net_pnl)}</td><td class="mono">${row.r_multiple == null ? "—" : `${number(row.r_multiple)} R`}</td>
      <td class="mono">${money(-costs)}</td><td>${badge(row.status, row.status)}</td></tr>`;
  }).join("") : emptyRow(8, "尚无模拟持仓或结算记录");

  $("#reviews-grid").innerHTML = data.reviews.length ? data.reviews.map((row) => {
    const metrics = row.metrics || {};
    const decision = row.decision === "continue_shadow" ? "继续 SHADOW" : "暂停新信号";
    return `<article class="review-card"><header><div><p class="eyebrow">${escapeHtml(row.period_key)}</p><h3>${escapeHtml(row.strategy_version)}</h3></div>${badge(decision, row.decision === "continue_shadow" ? "closed" : "failed")}</header>
      <dl><div><dt>样本交易</dt><dd>${number(row.trade_count, 0)}</dd></div><div><dt>净利润</dt><dd class="${Number(metrics.net_pnl || 0) >= 0 ? "positive" : "negative"}">${money(metrics.net_pnl)}</dd></div><div><dt>Profit Factor</dt><dd>${number(metrics.profit_factor)}</dd></div><div><dt>胜率</dt><dd>${metrics.win_rate == null ? "—" : `${number(Number(metrics.win_rate) * (Number(metrics.win_rate) <= 1 ? 100 : 1))}%`}</dd></div></dl></article>`;
  }).join("") : `<p class="empty">达到复盘样本窗口后，这里会出现自动复盘结论。</p>`;
}

async function loadDashboard(secret = accessSecret) {
  $("#system-status").textContent = "正在同步";
  try {
    const response = await fetch("/api?view=dashboard", { headers: { Authorization: `Bearer ${secret}` }, cache: "no-store" });
    if (response.status === 401) throw new Error("访问密钥不正确");
    if (!response.ok) throw new Error("数据服务暂时不可用");
    const data = await response.json();
    accessSecret = secret;
    sessionStorage.setItem("cs_status_secret", secret);
    render(data);
    $("#system-status").textContent = "系统在线";
    $(".live-dot").classList.add("online");
    dialog.close();
  } catch (error) {
    $("#system-status").textContent = "连接失败";
    $(".live-dot").classList.remove("online");
    $("#form-error").textContent = error.message;
    if (!dialog.open) dialog.showModal();
  }
}

document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
  document.querySelectorAll(".tab, .data-panel").forEach((node) => node.classList.remove("active"));
  tab.classList.add("active");
  $(`#panel-${tab.dataset.panel}`).classList.add("active");
}));
$("#refresh-button").addEventListener("click", () => loadDashboard());
$("#access-form").addEventListener("submit", (event) => { event.preventDefault(); loadDashboard($("#access-secret").value.trim()); });
dialog.addEventListener("cancel", (event) => event.preventDefault());
if (accessSecret) loadDashboard(); else dialog.showModal();
