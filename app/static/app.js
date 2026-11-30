/* 规则行的动态增删、类型切换、预置载入与下载表单同步。 */

function rowHtml(prefix, idx) {
  const weightOptions = WEIGHT_CHOICES.map(
    (w) => `<option value="${w}">${WEIGHT_LABELS[w]}</option>`
  ).join("");
  return `
  <div class="rule-row" data-prefix="${prefix}">
    <div class="row-head">
      ${prefix === "new"
        ? `<input type="radio" name="target_id" value="__RID__" title="设为目标新规则">`
        : `<span class="rid" data-rid></span>`}
      <select name="${prefix}_${idx}_kind" class="kind-select" onchange="toggleKind(this)">
        <option value="interval">重量闭区间</option>
        <option value="diff">净重差值上限</option>
      </select>
      <button type="button" class="btn tiny danger" onclick="removeRow(this)">删除</button>
    </div>
    <div class="row-body interval-fields">
      <select name="${prefix}_${idx}_weight">${weightOptions}</select>
      <label>下限 <input type="number" name="${prefix}_${idx}_low" min="0" max="100000" step="1" placeholder="0"></label>
      <label>上限 <input type="number" name="${prefix}_${idx}_high" min="0" max="100000" step="1" placeholder="100000"></label>
    </div>
    <div class="row-body diff-fields" hidden>
      <label>|申报净重 − 实际净重| ≤
        <input type="number" name="${prefix}_${idx}_max_diff" min="0" max="100000" step="1" placeholder="200">
      </label>
    </div>
  </div>`;
}

function renumber(containerId, prefix) {
  const container = document.getElementById(containerId);
  [...container.children].forEach((row, idx) => {
    const rid = (prefix === "old" ? "O" : "N") + (idx + 1);
    const radio = row.querySelector('input[type="radio"]');
    if (radio) radio.value = rid;
    const ridSpan = row.querySelector("[data-rid]");
    if (ridSpan) ridSpan.textContent = rid;
    row.querySelectorAll("[name]").forEach((el) => {
      el.name = el.name.replace(/^(old|new)_\d+_/, `${prefix}_${idx}_`);
    });
  });
}

function addRow(prefix, rule) {
  const container = document.getElementById(prefix + "-rows");
  const idx = container.children.length;
  const wrap = document.createElement("div");
  wrap.innerHTML = rowHtml(prefix, idx).trim();
  const row = wrap.firstChild;
  container.appendChild(row);
  renumber(prefix + "-rows", prefix);
  if (rule) fillRow(row, prefix, rule);
  return row;
}

function fillRow(row, prefix, rule) {
  row.querySelector(".kind-select").value = rule.kind;
  toggleKind(row.querySelector(".kind-select"));
  if (rule.kind === "interval") {
    row.querySelector('[name$="_weight"]').value = rule.weight;
    row.querySelector('[name$="_low"]').value = rule.low;
    row.querySelector('[name$="_high"]').value = rule.high;
  } else {
    row.querySelector('[name$="_max_diff"]').value = rule.max_diff;
  }
}

function removeRow(btn) {
  const row = btn.closest(".rule-row");
  const prefix = row.dataset.prefix;
  row.remove();
  renumber(prefix + "-rows", prefix);
}

function toggleKind(select) {
  const row = select.closest(".rule-row");
  const isInterval = select.value === "interval";
  row.querySelector(".interval-fields").hidden = !isInterval;
  row.querySelector(".diff-fields").hidden = isInterval;
}

function loadPreset(preset) {
  document.getElementById("old-rows").innerHTML = "";
  document.getElementById("new-rows").innerHTML = "";
  preset.old.forEach((r) => addRow("old", r));
  preset.new.forEach((r) => addRow("new", r));
  if (preset.target) {
    const radios = document.querySelectorAll('#new-rows input[type="radio"]');
    const targetIdx = preset.target - 1;
    if (radios[targetIdx]) radios[targetIdx].checked = true;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  // 初始各放一条空行
  addRow("old");
  addRow("new");
  if (LOADED) {
    const preset = PRESET_DATA[new URLSearchParams(location.search).get("preset")];
    if (preset) loadPreset(preset);
  }

  // 下载表单：克隆规则表单的全部字段与目标选择，服务端会重新求解并复核闸门
  const downloadForm = document.getElementById("download-form");
  if (downloadForm) {
    downloadForm.addEventListener("submit", () => {
      const data = new FormData(document.getElementById("rule-form"));
      for (const [key, value] of data.entries()) {
        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = key;
        hidden.value = value;
        downloadForm.appendChild(hidden);
      }
    });
  }
});
