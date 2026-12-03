// 风机振动记录复核 —— 前端逻辑
const $ = (id) => document.getElementById(id);

function showMsg(el, text, kind) {
  el.textContent = text;
  el.className = `msg show ${kind}`;
}
function hideMsg(el) {
  el.className = "msg";
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[ch]));
}

// 安全解析 JSON：后端已保证响应是严格 JSON；这里再兜底，避免任何意外的
// NaN/Infinity 裸 token 让 response.json() 抛错后整页无反馈。
async function readJson(resp) {
  const text = await resp.text();
  try {
    return JSON.parse(text);
  } catch (e) {
    throw new Error(`服务器响应不是合法 JSON（HTTP ${resp.status}）：${text.slice(0, 120)}`);
  }
}

async function loadSegments() {
  try {
    const resp = await fetch("/api/segments");
    const data = await readJson(resp);
    if (!resp.ok) throw new Error(data.error || `段信息加载失败（HTTP ${resp.status}）`);
    $("data-version").textContent = data.version;
    const body = $("seg-body");
    body.innerHTML = "";
    for (const s of data.segments) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${escapeHtml(s.name)}</td><td class="mono">${escapeHtml(s.filename)}</td>` +
        `<td>${s.min_value === null || s.min_value === undefined ? "—" : s.min_value}</td>` +
        `<td>${s.max_value === null || s.max_value === undefined ? "—" : s.max_value}</td>` +
        `<td>${s.record_count}</td>`;
      body.appendChild(tr);
    }
  } catch (e) {
    $("data-version").textContent = "?";
    const body = $("seg-body");
    body.innerHTML = `<tr><td colspan="5" class="muted">段范围加载失败：${escapeHtml(e.message)}</td></tr>`;
  }
}

// 打开数据卷后的历史恢复报告：成功恢复显示绿色明细；历史不足时红色提示记录号，
// 记录号可点击直接填入更正表单（当前版保持不变，需人工提交有效读数）。
async function loadRecovery() {
  const banner = $("recovery-banner");
  let data;
  try {
    const resp = await fetch("/api/recovery");
    data = await readJson(resp);
  } catch (e) {
    banner.hidden = true;
    banner.className = "recovery-banner";
    return;
  }

  if (data.status === "clean") {
    banner.hidden = true;
    banner.className = "recovery-banner";
    banner.innerHTML = "";
    return;
  }

  banner.hidden = false;
  if (data.status === "recovered") {
    banner.className = "recovery-banner ok";
    const detail = (data.recovered || [])
      .map((r) => `${escapeHtml(r.record_id)}：异常值 ${escapeHtml(r.raw_value)} → ${r.value} mm/s（取自已发布 v${r.source_version} 的最近有限读数）`)
      .join("；");
    banner.innerHTML =
      `✅ 打开数据卷时已从已发布历史自动恢复 <b>${(data.recovered || []).length}</b> 条异常读数，` +
      `恢复读数与重算的段范围已一并发布为 <b>v${data.published_version}</b>（重启后仍然生效）。${detail ? `明细：${detail}` : ""}`;
  } else if (data.status === "unresolved") {
    banner.className = "recovery-banner err";
    const links = (data.unresolved || [])
      .map((r) => `<a class="rec-link" data-id="${escapeHtml(r.record_id)}" title="点击填入更正表单">${escapeHtml(r.record_id)}</a>`)
      .join("、");
    banner.innerHTML =
      `⚠ 以下记录存在 NaN/无穷等非有限读数，但在已发布历史中找不到任何有限读数，` +
      `<b>当前版本保持不变</b>：<b>${links || "（无记录号）"}</b>。` +
      `请点击记录号填入下方②更正表单，提交一个有限读数完成人工修复。`;
    banner.querySelectorAll(".rec-link").forEach((a) => {
      a.addEventListener("click", (ev) => {
        ev.preventDefault();
        $("c-id").value = a.dataset.id;
        lookupRecord();
        const idInput = $("c-id");
        if (typeof idInput.scrollIntoView === "function") {
          idInput.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    });
  } else {
    // recoverable：扫描到异常且都有历史来源（通常出现在人工更正后尚未重启时）
    banner.className = "recovery-banner warn";
    const ids = (data.items || []).map((r) => escapeHtml(r.record_id || "(段范围)")).join("、");
    banner.innerHTML =
      `🟡 检测到异常记录 ${ids} 均能在已发布历史中找到最近有限读数；` +
      `重启服务后将自动发布恢复版，也可直接在下方按记录号人工更正。`;
  }
}

async function doQuery() {
  hideMsg($("query-msg"));
  const low = $("q-low").value;
  const high = $("q-high").value;
  let resp;
  try {
    resp = await fetch(`/api/query?low=${encodeURIComponent(low)}&high=${encodeURIComponent(high)}`);
  } catch (e) {
    showMsg($("query-msg"), `查询请求失败: ${e}`, "err");
    return;
  }
  let data;
  try {
    data = await readJson(resp);
  } catch (e) {
    showMsg($("query-msg"), e.message, "err");
    $("query-result").style.display = "none";
    return;
  }
  if (!resp.ok) {
    showMsg($("query-msg"), data.error || "查询失败", "err");
    $("query-result").style.display = "none";
    return;
  }
  $("query-result").style.display = "block";
  $("r-version").textContent = data.version;
  $("r-count").textContent = data.hits.length;
  $("r-hits").innerHTML = data.hits
    .map((h) => `<tr><td>${escapeHtml(h.record_id)}</td><td>${escapeHtml(h.shift)}</td>` +
      `<td>${h.vibration === null || h.vibration === undefined ? "异常" : h.vibration}</td>` +
      `<td>${escapeHtml(h.note)}</td></tr>`)
    .join("") || `<tr><td colspan="4" class="muted">无命中</td></tr>`;

  const skipNames = new Set(data.skipped_segments.map((s) => s.name));
  $("r-skipped").innerHTML = data.skipped_segments.length
    ? data.skipped_segments
        .map((s) => `<span class="pill skipped">${escapeHtml(s.name)} 范围 ${s.min_value ?? "—"}~${s.max_value ?? "—"} 与区间不相交，未打开</span>`)
        .join(" ")
    : `<span class="muted">无剪枝，全部段都参与了过滤</span>`;

  const considered = data.considered_segments.map((s) => s.name);
  $("r-files").innerHTML = data.opened_files
    .map((p, i) => `<li class="mono">${escapeHtml(p)} <span class="pill open">${escapeHtml(considered[i] || "")}</span></li>`)
    .join("");
}

async function lookupRecord() {
  hideMsg($("correct-msg"));
  const id = $("c-id").value.trim();
  if (!id) {
    showMsg($("correct-msg"), "请输入记录号", "err");
    return;
  }
  let resp;
  try {
    resp = await fetch(`/api/records/${encodeURIComponent(id)}`);
  } catch (e) {
    showMsg($("correct-msg"), `读取请求失败: ${e}`, "err");
    return;
  }
  let data;
  try {
    data = await readJson(resp);
  } catch (e) {
    showMsg($("correct-msg"), e.message, "err");
    return;
  }
  if (!resp.ok) {
    $("correct-preview").classList.remove("show");
    showMsg($("correct-msg"), data.error || "读取失败", "err");
    return;
  }
  $("correct-preview").classList.add("show");
  $("p-version").textContent = data.version;
  $("p-id").textContent = data.record.record_id;
  $("p-shift").textContent = data.record.shift;
  const finite = data.record.finite !== false && data.record.vibration !== null && data.record.vibration !== undefined;
  if (finite) {
    $("p-old").textContent = data.record.vibration;
    $("c-value").value = data.record.vibration;
  } else {
    $("p-old").textContent = `非有限异常值（CSV 原始 token：${data.record.raw_vibration ?? "?"}）`;
    $("c-value").value = "";
  }
  showMsg($("correct-msg"), "已读取当前值。可暂停，先去左侧试查，再回来提交或模拟失败。", "warn");
}

async function submitCorrect() {
  const id = $("c-id").value.trim();
  const value = $("c-value").value;
  const simulateFailure = $("c-fail").checked;
  if (value === "" || value === null || value === undefined) {
    showMsg($("correct-msg"), "请填写有效的有限读数（不能是 NaN 或无穷大）", "err");
    return;
  }
  let resp;
  try {
    resp = await fetch("/api/correct", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ record_id: id, new_value: value, simulate_failure: simulateFailure }),
    });
  } catch (e) {
    showMsg($("correct-msg"), `更正请求失败: ${e}`, "err");
    return;
  }
  let data;
  try {
    data = await readJson(resp);
  } catch (e) {
    showMsg($("correct-msg"), e.message, "err");
    return;
  }
  if (!resp.ok) {
    showMsg($("correct-msg"), `更正未生效：${data.error}`, "err");
  } else {
    const oldText = data.old_value === null || data.old_value === undefined
      ? `异常值(${data.old_raw_value ?? "?"})`
      : data.old_value;
    showMsg(
      $("correct-msg"),
      `更正成功并已发布 v${data.version}：${data.record_id} ${oldText} → ${data.new_value}（${data.segment}）`,
      "ok"
    );
    $("correct-preview").classList.remove("show");
  }
  await loadSegments();
  await loadRecovery();
}

$("btn-query").addEventListener("click", doQuery);
$("btn-lookup").addEventListener("click", lookupRecord);
$("btn-submit").addEventListener("click", submitCorrect);
$("btn-cancel").addEventListener("click", () => {
  $("correct-preview").classList.remove("show");
  showMsg($("correct-msg"), "已暂停提交，可先试查。重新点击“读取当前值”可再次进入。", "warn");
});

loadSegments();
loadRecovery();
