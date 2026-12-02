// 风机振动记录复核 —— 前端逻辑
const $ = (id) => document.getElementById(id);

function showMsg(el, text, kind) {
  el.textContent = text;
  el.className = `msg show ${kind}`;
}
function hideMsg(el) {
  el.className = "msg";
}

async function loadSegments() {
  const resp = await fetch("/api/segments");
  const data = await resp.json();
  $("data-version").textContent = data.version;
  const body = $("seg-body");
  body.innerHTML = "";
  for (const s of data.segments) {
    const tr = document.createElement("tr");
    const status = s.pruning_disabled
      ? `<span class="pill off" title="${s.pruning_reason || ""}">剪枝已停用（不相交也读取）</span>`
      : `<span class="pill on">照常剪枝</span>`;
    tr.innerHTML = `<td>${s.name}</td><td class="mono">${s.filename}</td>` +
      `<td>${s.min_value}</td><td>${s.max_value}</td><td>${s.record_count}</td><td>${status}</td>`;
    body.appendChild(tr);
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
  const data = await resp.json();
  if (!resp.ok) {
    showMsg($("query-msg"), data.error || "查询失败", "err");
    $("query-result").style.display = "none";
    return;
  }
  $("query-result").style.display = "block";
  $("r-version").textContent = data.version;
  $("r-count").textContent = data.hits.length;
  $("r-hits").innerHTML = data.hits
    .map((h) => `<tr><td>${h.record_id}</td><td>${h.shift}</td><td>${h.vibration}</td><td>${h.note}</td>`)
    .join("") || `<tr><td colspan="4" class="muted">无命中</td></tr>`;

  $("r-skipped").innerHTML = data.skipped_segments.length
    ? data.skipped_segments
        .map((s) => `<span class="pill skipped">${s.name} 范围 ${s.min_value}~${s.max_value} 与区间不相交，未打开</span>`)
        .join(" ")
    : `<span class="muted">无剪枝，全部段都参与了过滤</span>`;

  $("r-forced").innerHTML = data.forced_segments.length
    ? data.forced_segments
        .map((s) => `<span class="pill forced">${s.name} 范围 ${s.min_value}~${s.max_value} 与区间不相交，但剪枝已停用，仍打开 ${s.filename} 读取</span>`)
        .join(" ")
    : `<span class="muted">无强制打开的段</span>`;

  const considered = data.considered_segments.map((s) => s.name);
  const forcedNames = new Set(data.forced_segments.map((s) => s.name));
  $("r-files").innerHTML = data.opened_files
    .map((p, i) => {
      const name = considered[i] || "";
      const tag = forcedNames.has(name)
        ? `<span class="pill forced">${name} · 停用剪枝强制打开</span>`
        : `<span class="pill open">${name}</span>`;
      return `<li class="mono">${p} ${tag}</li>`;
    })
    .join("");
}

async function verifyShift() {
  hideMsg($("verify-msg"));
  const shift = $("v-shift").value.trim();
  if (!shift) {
    showMsg($("verify-msg"), "请输入要核查的班次或段文件名", "err");
    return;
  }
  let resp;
  try {
    resp = await fetch("/api/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ shift }),
    });
  } catch (e) {
    showMsg($("verify-msg"), `核查请求失败: ${e}；查询策略未改动。`, "err");
    return;
  }
  const data = await resp.json();
  if (!resp.ok) {
    $("verify-result").style.display = "none";
    showMsg($("verify-msg"), `${data.error || "核查失败"}（查询策略照旧，未停用任何剪枝）`, "err");
    return;
  }
  $("verify-result").style.display = "block";
  $("v-version").textContent = data.version;
  $("v-current").textContent = data.current_version;
  $("v-name").textContent = `${data.shift}（${data.filename}）`;
  $("v-range").textContent = `[${data.declared_min}, ${data.declared_max}]`;

  const vRows = data.violations
    .map((v) => `<tr><td>v${data.version}</td><td>${v.record_id}</td><td>第 ${v.row_number} 行</td>` +
      `<td><b>${v.vibration}</b></td><td class="mono">[${v.declared_range[0]}, ${v.declared_range[1]}]</td></tr>`)
    .join("");
  $("v-violations").innerHTML = vRows ||
    `<tr><td colspan="5" class="muted">未发现范围外读数，段范围可信，剪枝保持照常</td></tr>`;

  if (!data.violations.length) {
    showMsg($("verify-msg"), `核查完成：v${data.version} ${data.shift} 全部 ${data.record_count} 条读数都在声明范围内，未改动查询策略。`, "ok");
    $("v-action").textContent = "";
  } else if (data.still_current) {
    showMsg(
      $("verify-msg"),
      `发现 ${data.violations.length} 条范围外读数，且核查版 v${data.version} 仍为当前版：已停用 ${data.shift} 的剪枝并持久化，重启后依旧生效，直到更正发布新版本。`,
      "err"
    );
    $("v-action").innerHTML = `<span class="pill off">已停用该班次剪枝</span> 此后查询即使与段范围不相交也会读取 ${data.filename}，其他班次照常剪枝。`;
  } else {
    showMsg(
      $("verify-msg"),
      `发现 ${data.violations.length} 条范围外读数，但核查期间已发布 v${data.current_version}（核查的是 v${data.version}）：未改动查询策略，新版 manifest 已重算、剪枝照旧。`,
      "warn"
    );
    $("v-action").innerHTML = `<span class="pill skipped">核查版已过期，未停用剪枝</span> 证据仍按 v${data.version} 返回如上。`;
  }
  await loadSegments();
}

async function lookupRecord() {
  hideMsg($("correct-msg"));
  const id = $("c-id").value.trim();
  if (!id) {
    showMsg($("correct-msg"), "请输入记录号", "err");
    return;
  }
  const resp = await fetch(`/api/records/${encodeURIComponent(id)}`);
  const data = await resp.json();
  if (!resp.ok) {
    $("correct-preview").classList.remove("show");
    showMsg($("correct-msg"), data.error || "读取失败", "err");
    return;
  }
  $("correct-preview").classList.add("show");
  $("p-version").textContent = data.version;
  $("p-id").textContent = data.record.record_id;
  $("p-shift").textContent = data.record.shift;
  $("p-old").textContent = data.record.vibration;
  $("c-value").value = data.record.vibration;
  showMsg($("correct-msg"), "已读取当前值。可暂停，先去左侧试查，再回来提交或模拟失败。", "warn");
}

async function submitCorrect() {
  const id = $("c-id").value.trim();
  const value = $("c-value").value;
  const simulateFailure = $("c-fail").checked;
  const resp = await fetch("/api/correct", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ record_id: id, new_value: value, simulate_failure: simulateFailure }),
  });
  const data = await resp.json();
  if (!resp.ok) {
    showMsg($("correct-msg"), `更正未生效：${data.error}`, "err");
  } else {
    showMsg(
      $("correct-msg"),
      `更正成功并已发布 v${data.version}：${data.record_id} ${data.old_value} → ${data.new_value}（${data.segment}）`,
      "ok"
    );
    $("correct-preview").classList.remove("show");
  }
  await loadSegments();
}

$("btn-query").addEventListener("click", doQuery);
$("btn-lookup").addEventListener("click", lookupRecord);
$("btn-submit").addEventListener("click", submitCorrect);
$("btn-verify").addEventListener("click", verifyShift);
$("btn-cancel").addEventListener("click", () => {
  $("correct-preview").classList.remove("show");
  showMsg($("correct-msg"), "已暂停提交，可先试查。重新点击“读取当前值”可再次进入。", "warn");
});

loadSegments();
