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
    tr.innerHTML = `<td>${s.name}</td><td class="mono">${s.filename}</td>` +
      `<td>${s.min_value}</td><td>${s.max_value}</td><td>${s.record_count}</td>`;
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

  const skipNames = new Set(data.skipped_segments.map((s) => s.name));
  $("r-skipped").innerHTML = data.skipped_segments.length
    ? data.skipped_segments
        .map((s) => `<span class="pill skipped">${s.name} 范围 ${s.min_value}~${s.max_value} 与区间不相交，未打开</span>`)
        .join(" ")
    : `<span class="muted">无剪枝，全部段都参与了过滤</span>`;

  const considered = data.considered_segments.map((s) => s.name);
  $("r-files").innerHTML = data.opened_files
    .map((p, i) => `<li class="mono">${p} <span class="pill open">${considered[i] || ""}</span></li>`)
    .join("");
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
$("btn-cancel").addEventListener("click", () => {
  $("correct-preview").classList.remove("show");
  showMsg($("correct-msg"), "已暂停提交，可先试查。重新点击“读取当前值”可再次进入。", "warn");
});

loadSegments();
