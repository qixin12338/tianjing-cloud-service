const clean = (x) => String(x ?? "").trim();
const ratio = (v, n) => (n ? v / n : null);
const percent = (a) => (a == null ? "—" : (100 * a).toFixed(2) + "%");
const complement = (a) => (a == null ? null : 1 - a);

// Each pair is [reference, prediction], independent of the source column order.
export function evaluate(classes, pairs) {
  const normClasses = classes.map(clean);
  const ids = new Map(normClasses.map((c, i) => [c, i]));
  if (normClasses.length !== ids.size || normClasses.some((c) => !c))
    throw Error("类别编码不能为空或重复");
  const actual = normClasses.map(() => 0),
    predicted = [...actual];
  const matrix = normClasses.map(() => new Map());
  let hits = 0;
  for (const [a, p] of pairs) {
    const i = ids.get(clean(a)),
      j = ids.get(clean(p));
    if (i === undefined || j === undefined) throw Error("存在未登记的类别");
    actual[i]++;
    predicted[j]++;
    if (i === j) hits++;
    matrix[i].set(j, (matrix[i].get(j) || 0) + 1);
  }
  const cell = (i, j) => matrix[i].get(j) || 0;
  const n = pairs.length;
  const sum = actual.reduce((s, v, i) => s + v * predicted[i], 0);
  const producer = actual.map((v, i) => ratio(cell(i, i), v));
  const user = predicted.map((v, i) => ratio(cell(i, i), v));
  const f1 = producer.map((pa, i) => {
    const ua = user[i];
    if (pa == null || ua == null || pa + ua === 0) return null;
    return (2 * pa * ua) / (pa + ua);
  });
  const validF1 = f1.filter((v) => v != null);
  const macroF1 = validF1.length
    ? validF1.reduce((s, v) => s + v, 0) / validF1.length
    : null;
  return {
    classes: normClasses,
    n,
    hits,
    cell,
    actual,
    predicted,
    producer,
    user,
    omission: producer.map(complement),
    commission: user.map(complement),
    f1,
    macroF1,
    oa: ratio(hits, n),
    chance: ratio(sum, n * n),
    kappa: ratio(n * hits - sum, n * n - sum),
  };
}

// Parallel single-pass remapping of predicted codes to avoid chained overwrites.
export function remapPredictions(pairs, mappingObj) {
  const lookup = new Map();
  if (mappingObj instanceof Map) {
    for (const [k, v] of mappingObj) {
      const fk = clean(k);
      if (fk !== "" && v != null && clean(v) !== "") lookup.set(fk, clean(v));
    }
  } else if (mappingObj && typeof mappingObj === "object") {
    for (const k of Object.keys(mappingObj)) {
      const fk = clean(k);
      const v = mappingObj[k];
      if (fk !== "" && v != null && clean(v) !== "") lookup.set(fk, clean(v));
    }
  }
  return pairs.map(([actual, pred]) => {
    const a = clean(actual);
    const p = clean(pred);
    return [a, lookup.has(p) ? lookup.get(p) : p];
  });
}

function normalizeLabelsAndPairs(rawLabels, rawPairs) {
  const map = new Map();
  for (const [k, v] of rawLabels || []) {
    const key = clean(k);
    if (!key || map.has(key)) throw Error("类别编码不能为空或重复");
    map.set(key, clean(v) || key);
  }
  const normalizedPairs = (rawPairs || []).map(([a, p]) => [clean(a), clean(p)]);
  evaluate([...map.keys()], normalizedPairs);
  return { labels: [...map], pairs: normalizedPairs };
}

function csvCell(v) {
  const s = String(v ?? "");
  return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}

export function exportEvaluationCsv(labelsEntries, pairs) {
  const rawEntries = labelsEntries instanceof Map ? [...labelsEntries] : [...(labelsEntries || [])];
  const entries = rawEntries.map(([k, n]) => [clean(k), clean(n) || clean(k)]);
  const normPairs = (pairs || []).map(([a, p]) => [clean(a), clean(p)]);
  const labelMap = new Map(entries);
  const classes = entries.map(([k]) => k);
  const names = entries.map(([, n]) => n);
  const stats = evaluate(classes, normPairs);
  const rows = [];
  rows.push(["实际 ↓ 预测 →", ...names, "合计", "制图精度", "漏分误差", "F1 分数"]);
  for (let i = 0; i < classes.length; i++) {
    rows.push([
      names[i],
      ...classes.map((_, j) => stats.cell(i, j)),
      stats.actual[i],
      percent(stats.producer[i]),
      percent(stats.omission[i]),
      percent(stats.f1[i]),
    ]);
  }
  rows.push(["合计", ...stats.predicted, stats.n, "", "", ""]);
  rows.push(["用户精度", ...stats.user.map(percent), "", "", "", ""]);
  rows.push(["错分误差", ...stats.commission.map(percent), "", "", "", ""]);
  rows.push(["F1 分数", ...stats.f1.map(percent), "", "", "", percent(stats.macroF1)]);
  rows.push([]);
  rows.push(["指标", "数值"]);
  rows.push(["验证点", stats.n]);
  rows.push(["正确分类", stats.hits]);
  rows.push(["总体精度 OA", percent(stats.oa)]);
  rows.push(["随机一致率", percent(stats.chance)]);
  rows.push(["Kappa", stats.kappa == null ? "—" : stats.kappa.toFixed(4)]);
  rows.push(["宏平均 F1", percent(stats.macroF1)]);
  rows.push([]);
  rows.push(["序号", "实际类型编码", "实际类型名称", "预测类型编码", "预测类型名称", "是否一致"]);
  for (let i = 0; i < normPairs.length; i++) {
    const [a, p] = normPairs[i];
    rows.push([
      i + 1,
      a,
      labelMap.get(a) ?? a,
      p,
      labelMap.get(p) ?? p,
      a === p ? "是" : "否",
    ]);
  }
  return "\uFEFF" + rows.map((r) => r.map(csvCell).join(",")).join("\r\n");
}

export function csvRows(text) {
  const out = [];
  let row = [],
    field = "",
    quoted = false;
  const delimiter = text.split(/\r?\n/)[0].includes("\t") ? "\t" : ",";
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '"') {
      if (quoted && text[i + 1] === '"') {
        field += '"';
        i++;
      } else quoted = !quoted;
    } else if (!quoted && ch === delimiter) {
      row.push(field);
      field = "";
    } else if (!quoted && (ch === "\n" || ch === "\r")) {
      if (ch === "\r" && text[i + 1] === "\n") i++;
      out.push([...row, field]);
      row = [];
      field = "";
    } else field += ch;
  }
  if (quoted) throw Error("CSV 引号未闭合");
  if (row.length || field) out.push([...row, field]);
  return out;
}

// Infer code labels only if the saved template and the recomputed matrix agree
// in every cell after an unambiguous permutation, including non-diagonal errors.
function templateOrder(rows, codes, pairs) {
  const h = rows.findIndex((row) => row.some((x) => clean(x) === "合计"));
  if (h < 0) return;
  const end = rows[h].findIndex((x) => clean(x) === "合计");
  const start = rows[h + 1]?.findIndex((x) => clean(x) === "实际") + 2;
  if (!(start >= 2 && end > start)) return;
  const names = rows[h].slice(start, end).map(clean);
  if (
    names.length !== codes.length ||
    names.includes("") ||
    new Set(names).size !== names.length
  )
    return;
  const values = names.map((name, i) => {
    const row = rows[h + 1 + i] || [];
    return clean(row[start - 1]) === name ? row.slice(start, end) : [];
  });
  if (
    values.some(
      (row) =>
        row.length !== names.length ||
        row.some((x) => !clean(x) || !Number.isInteger(+x) || +x < 0),
    )
  )
    return;
  const stats = evaluate(codes, pairs);
  const signature = values.map((row, i) =>
    [
      +row[i],
      row.reduce((s, v) => s + Number(v), 0),
      values.reduce((s, r) => s + Number(r[i]), 0),
    ].join("|"),
  );
  const order = signature.map((sig, i) => {
    const eligible = codes
      .map((code, j) =>
        [stats.cell(j, j), stats.actual[j], stats.predicted[j]].join("|") ===
        sig
          ? j
          : -1,
      )
      .filter((j) => j !== -1);
    if (eligible.length === 1) return eligible[0];
    return eligible.find((j) => codes[j] === names[i]);
  });
  if (order.includes(undefined) || new Set(order).size !== codes.length) return;
  if (
    values.some((row, i) =>
      row.some((v, j) => +v !== stats.cell(order[i], order[j])),
    )
  )
    return;
  return order.map((j, i) => [codes[j], names[i]]);
}

export function parseSamples(sheets) {
  const found = [];
  for (const sheet of sheets) {
    for (const [index, row] of sheet.rows.slice(0, 30).entries()) {
      const headers = row.map((x) => clean(x).toLowerCase().replace(/\s/g, ""));
      const a = headers.findIndex((x) =>
        [
          "实际类型",
          "实际类别",
          "实际",
          "真实类别",
          "真值",
          "参考类别",
          "actual",
          "reference",
          "truth",
        ].includes(x),
      );
      const p = headers.findIndex((x) =>
        [
          "分类类型",
          "预测类别",
          "预测类型",
          "分类类别",
          "预测",
          "分类",
          "prediction",
          "predicted",
          "classified",
        ].includes(x),
      );
      if (a >= 0 && p >= 0) {
        found.push({ sheet, index, a, p });
        break;
      }
    }
  }
  const options = found.some((x) => x.sheet.name === "统计")
    ? found.filter((x) => x.sheet.name === "统计")
    : found;
  if (!options.length)
    throw Error("没有找到样本明细。请提供“实际类型”和“分类类型”两列。");
  if (options.length > 1)
    throw Error("找到多张样本明细，请将目标工作表命名为“统计”");
  const { sheet, index, a, p } = options[0];
  const pairs = [],
    codes = new Set();
  let skipped = 0;
  for (let i = index + 1; i < sheet.rows.length; i++) {
    const row = sheet.rows[i],
      actual = clean(row[a]),
      predicted = clean(row[p]);
    if (!actual && !predicted) {
      skipped++;
      continue;
    }
    if (!actual || !predicted)
      throw Error(
        sheet.name + " 第 " + (i + 1) + " 行缺少实际或预测类别，请补齐后再导入",
      );
    codes.add(actual);
    codes.add(predicted);
    pairs.push([actual, predicted]);
  }
  if (!pairs.length) throw Error("未读取到完整样本");
  const summary = sheets.find((x) => x.name === "精度评价");
  const order = summary && templateOrder(summary.rows, [...codes], pairs);
  return {
    pairs,
    labels:
      order ||
      [...codes]
        .sort((a, b) => a.localeCompare(b, "zh", { numeric: true }))
        .map((x) => [x, x]),
    note:
      sheet.name +
      " · 已导入 " +
      pairs.length +
      " 个样本" +
      (skipped ? "，跳过 " + skipped + " 行空白类别" : "") +
      (order
        ? "，汇总矩阵逐格核对一致。"
        : summary
          ? "。原汇总缺失、不一致或类别对应不唯一，已按明细重算，请核对编码名称。"
          : "。按样本明细重算。"),
  };
}

export function mountAccuracy(host, classes = []) {
  const labels = new Map(
    classes
      .map(clean)
      .filter(Boolean)
      .map((x) => [x, x]),
  );
  let pairs = [],
    page = 0,
    rowPage = 0,
    colPage = 0,
    stats,
    rasterAuxId = "",
    refAuxId = "",
    rasterFilesLabel = "未选择",
    refFilesLabel = "未选择";
  const root = document.createElement("div");
  root.className = "tj-eval";
  host.replaceChildren(root);
  root.innerHTML = `
  <style>
    .tj-eval{background:#f5f8fb;color:#20354a;padding:14px;box-sizing:border-box;overflow:auto;height:100%;font:13px/1.55 "Microsoft YaHei UI",sans-serif;min-width:0}
    .tj-eval section{display:block;background:white;border:1px solid #d6e0e8;margin:0 0 12px;padding:12px;overflow:auto;position:static}
    .tj-eval .ev-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin:4px 0 8px}
    .tj-eval .ev-main{display:grid;grid-template-columns:minmax(260px,32%) minmax(0,1fr);gap:12px}
    .tj-eval input,.tj-eval button,.tj-eval select,.tj-eval textarea{box-sizing:border-box;font:inherit;color:#20354a;border:1px solid #b5c6d5;background:#fff;padding:3px 8px;max-width:100%;border-radius:2px}
    .tj-eval input,.tj-eval button,.tj-eval select{height:30px}
    .tj-eval textarea{width:100%;min-height:54px;resize:vertical}
    .tj-eval input{min-width:60px;width:100px;flex:1}
    .tj-eval button{cursor:pointer;white-space:nowrap}
    .tj-eval button:hover:not(:disabled){background:#d9edff;color:#004a80}
    .tj-eval button:disabled{opacity:.45;cursor:default}
    .tj-eval .ev-blue{background:#006da8;border-color:#006da8;color:#fff}
    .tj-eval .ev-muted{color:#536c81;font-size:12px}
    .tj-eval table{border-collapse:collapse;width:100%;font:inherit;white-space:nowrap}
    .tj-eval td,.tj-eval th{border:1px solid #dce4ea;text-align:center;padding:6px 8px}
    .tj-eval th{background:#eff4f9;font-weight:500}
    .tj-eval .ev-diag{background:#dcf3eb;color:#12674c;font-weight:600}
    .tj-eval .ev-score{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
    .tj-eval .ev-score div{flex:1;background:#fff;border-left:3px solid #1781c3;padding:6px 12px;white-space:nowrap}
    .tj-eval .ev-score strong{display:block;font-size:20px;color:#00588b}
    .tj-eval .ev-list{max-height:260px;overflow:auto}
    .tj-eval details.ev-fold{margin:6px 0 0;border:1px solid #dce4ea;border-radius:3px;padding:6px 10px;background:#fafcfe}
    .tj-eval details.ev-fold>summary{cursor:pointer;font-weight:600;color:#17476d;user-select:none}
    .tj-eval .ev-mini{padding:2px 6px;height:26px;font-size:12px}
    @container accuracy (max-width:700px){.tj-eval .ev-main{display:block}}
    .tj-eval{container:accuracy / inline-size}
  </style>
  <section>
    <div class="ev-bar"><b style="font-size:16px;margin-right:auto">分类精度评价</b>
    <input type="file" accept=".csv,.xlsx" hidden><button data-e="load" class="ev-blue">导入样本表</button><button data-e="clear">清空评价</button></div>
    <div class="ev-muted">选择 Excel 统计页或 CSV，表头包含“实际类型”和“分类类型”。每行代表一个验证点。可手工添加类别和样本。离开导入窗口前请保存本机评价。</div>
    <details class="ev-fold" data-e="sampleFold">
      <summary>从分类栅格 + 验证点/ROI 自动抽样</summary>
      <div class="ev-bar">
        <button type="button" data-e="pickRaster">选择分类栅格</button>
        <span class="ev-muted" data-e="rasterStatus">未选择</span>
      </div>
      <div class="ev-bar">
        <button type="button" data-e="pickRef">选择验证真值文件</button>
        <span class="ev-muted" data-e="refStatus">未选择</span>
      </div>
      <div class="ev-bar">
        <input type="text" data-e="sampleField" aria-label="真值字段名" placeholder="真值字段名（可选）">
        <button type="button" data-e="runSample" class="ev-blue">执行空间抽样</button>
      </div>
      <div class="ev-muted">支持分类栅格（.tif 或 ENVI .dat + .hdr）与验证真值（.shp+.dbf+.shx+.prj、.geojson、带坐标 .csv、ENVI ROI .xml）。</div>
    </details>
    <details class="ev-fold" data-e="remapFold">
      <summary>预测编码语义重映射</summary>
      <div class="ev-muted">一次性并行替换样本中的预测列编码，避免链式覆盖（如 1→2 与 2→1 互换）。</div>
      <div data-e="remapList" class="ev-list"></div>
      <div class="ev-bar">
        <button type="button" data-e="applyRemap" class="ev-blue">应用预测编码映射</button>
        <button type="button" data-e="resetRemap">重置映射</button>
      </div>
    </details>
    <div data-e="message" role="status"></div>
  </section>
  <div class="ev-score" data-e="score"></div>
  <div class="ev-main">
    <section><b>评价类别</b><div class="ev-bar"><input aria-label="新增类别" placeholder="类别名称" data-e="name"><button data-e="add">添加类别</button></div>
      <div class="ev-bar"><textarea data-e="batchNames" aria-label="批量添加类别" placeholder="批量添加：逗号或换行分隔多个类别"></textarea><button type="button" data-e="batchAdd">批量添加</button></div>
      <div data-e="labels" class="ev-list"></div>
      <p class="ev-muted">按编码核对名称。支持上下调整矩阵顺序；删除含样本类别时可确认连同关联样本一并删除。</p>
    </section>
    <section><b>混淆矩阵 · 行为实际，列为预测</b><div class="ev-bar" data-e="matrixPages"></div>
      <div data-e="matrix" style="overflow:auto"></div>
      <p class="ev-muted">对角线为正确分类样本数。总体精度 = 正确数 ÷ 样本数。Kappa = (总体精度 − 随机一致率) ÷ (1 − 随机一致率)。F1 = 2×制图精度×用户精度 ÷ (制图精度+用户精度)。分母为零显示 —。</p>
    </section>
  </div>
  <section><b>验证样本</b><div class="ev-bar" data-e="entry"></div>
  <div data-e="samples" style="overflow:auto"></div><div data-e="pages" class="ev-bar"></div></section>`;
  const el = (key) => root.querySelector('[data-e="' + key + '"]');
  const make = (tag, text) => {
    const x = document.createElement(tag);
    if (text != null) x.textContent = text;
    return x;
  };
  const btn = (label, fn, disabled = false, cls = "") => {
    const b = make("button", label);
    b.type = "button";
    if (cls) b.className = cls;
    b.onclick = fn;
    b.disabled = disabled;
    return b;
  };
  const message = (text = "", bad = false) => {
    el("message").style.color = bad ? "#ad3316" : "#006595";
    el("message").textContent = text;
  };
  const choice = (key, label, fn) => {
    const select = make("select");
    select.setAttribute("aria-label", label);
    for (const [code, name] of labels)
      select.add(new Option(name, code, false, key === code));
    if (fn) select.onchange = () => fn(select.value);
    return select;
  };
  const pager = (host, label, start, size, count, set) => {
    if (count <= size) return;
    host.append(
      btn("上一" + label, () => set(start - size), !start),
      make(
        "span",
        start + 1 + "–" + Math.min(start + size, count) + " / " + count,
      ),
      btn("下一" + label, () => set(start + size), start + size >= count),
    );
  };
  const newUuid = () =>
    typeof crypto !== "undefined" && crypto.randomUUID
      ? crypto.randomUUID()
      : "aux-" + Date.now() + "-" + Math.random().toString(16).slice(2);

  // Off-DOM file picker to keep `.tj-eval input[type=file]` strictly unique for sample sheet import.
  const pickAndUploadAux = (statusEl, labelPrefix, onDone) => {
    const inp = document.createElement("input");
    inp.type = "file";
    inp.multiple = true;
    inp.onchange = async () => {
      const files = Array.from(inp.files || []);
      if (!files.length) return;
      const groupUuid = newUuid();
      try {
        statusEl.textContent = labelPrefix + "上传中…";
        let lastId = "";
        for (const f of files) {
          const res = await fetch("/studio/aux", {
            method: "POST",
            headers: {
              "X-Studio": "1",
              "X-Aux-Name": encodeURIComponent(f.name),
              "X-Aux-Group": groupUuid,
            },
            body: f,
          });
          const body = await res.json();
          if (!res.ok) throw Error(body.error || "辅助文件上传失败");
          lastId = body.id || body.auxId || groupUuid;
        }
        const names = files.map((f) => f.name).join("、");
        statusEl.textContent = `已上传 ${files.length} 个文件：${names}`;
        onDone(lastId, names);
        message(`${labelPrefix}上传完成（${files.length} 个文件）`);
      } catch (e) {
        statusEl.textContent = "上传失败";
        message(e.message, true);
      }
    };
    inp.click();
  };

  function matrix() {
    const keys = stats.classes;
    el("score").replaceChildren(
      ...[
        ["验证点", stats.n],
        ["正确分类", stats.hits],
        ["总体精度 OA", percent(stats.oa)],
        ["随机一致率", percent(stats.chance)],
        ["Kappa", stats.kappa?.toFixed(4) ?? "—"],
        ["宏平均 F1", percent(stats.macroF1)],
      ].map(([title, v]) => {
        const box = make("div", title);
        box.append(make("strong", v));
        return box;
      }),
    );
    const nav = el("matrixPages");
    nav.replaceChildren();
    if (!keys.length) {
      el("matrix").textContent = "请导入验证点或添加类别。";
      return;
    }
    pager(nav, "组行", rowPage, 12, keys.length, (n) => {
      rowPage = n;
      matrix();
    });
    pager(nav, "组列", colPage, 12, keys.length, (n) => {
      colPage = n;
      matrix();
    });
    const table = make("table"),
      cols = keys.slice(colPage, colPage + 12).map((x, j) => colPage + j);
    const tr = (cells, head = false, diag = -1) => {
      const row = table.insertRow();
      cells.forEach((x, i) => {
        const cell = make(!i || head ? "th" : "td", x);
        if (i === diag) cell.className = "ev-diag";
        row.append(cell);
      });
    };
    tr(
      [
        "实际 ↓ 预测 →",
        ...cols.map((j) => labels.get(keys[j])),
        "合计",
        "制图精度",
        "漏分误差",
        "F1 分数",
      ],
      true,
    );
    for (let i = rowPage; i < Math.min(keys.length, rowPage + 12); i++) {
      tr(
        [
          labels.get(keys[i]),
          ...cols.map((j) => stats.cell(i, j)),
          stats.actual[i],
          percent(stats.producer[i]),
          percent(stats.omission[i]),
          percent(stats.f1[i]),
        ],
        false,
        cols.includes(i) ? 1 + cols.indexOf(i) : -1,
      );
    }
    tr(["合计", ...cols.map((j) => stats.predicted[j]), stats.n, "", "", ""], true);
    tr(["用户精度", ...cols.map((j) => percent(stats.user[j])), "", "", "", ""]);
    tr([
      "错分误差",
      ...cols.map((j) => percent(stats.commission[j])),
      "",
      "",
      "",
      "",
    ]);
    el("matrix").replaceChildren(table);
  }
  function recalc() {
    stats = evaluate([...labels.keys()], pairs);
    matrix();
  }
  function renderRemap() {
    const hostList = el("remapList");
    hostList.replaceChildren();
    if (!labels.size) {
      hostList.textContent = "暂无类别可映射。";
      return;
    }
    for (const [key, name] of labels) {
      const row = make("div");
      row.className = "ev-bar";
      const sel = choice(key, "映射 " + key);
      sel.dataset.fromCode = key;
      row.append(make("span", `${key}（${name}） → `), sel);
      hostList.append(row);
    }
  }
  function moveClass(key, delta) {
    const entries = [...labels];
    const idx = entries.findIndex(([k]) => k === key);
    const target = idx + delta;
    if (idx < 0 || target < 0 || target >= entries.length) return;
    [entries[idx], entries[target]] = [entries[target], entries[idx]];
    labels.clear();
    entries.forEach(([k, v]) => labels.set(k, v));
    message();
    render();
  }
  function samples() {
    const table = make("table");
    const head = table.insertRow();
    for (const title of ["序号", "实际类型", "分类类型（预测）", "操作"])
      head.append(make("th", title));
    const nav = el("pages");
    nav.replaceChildren();
    page = Math.min(
      page,
      Math.max(0, Math.floor((pairs.length - 1) / 12) * 12),
    );
    pager(nav, "页", page, 12, pairs.length, (n) => {
      page = n;
      samples();
    });
    for (let i = page; i < Math.min(page + 12, pairs.length); i++) {
      const row = table.insertRow();
      row.insertCell().textContent = i + 1;
      pairs[i].forEach((value, j) =>
        row.insertCell().append(
          choice(value, (j ? "预测" : "实际") + (i + 1), (x) => {
            pairs[i][j] = x;
            message();
            recalc();
          }),
        ),
      );
      row.insertCell().append(
        btn("删除", () => {
          pairs.splice(i, 1);
          message();
          samples();
          recalc();
        }),
      );
    }
    el("samples").replaceChildren(table);
  }
  function render() {
    rowPage = colPage = 0;
    recalc();
    const list = el("labels");
    list.replaceChildren();
    const entries = [...labels];
    entries.forEach(([key, name], idx) => {
      const row = make("div");
      row.className = "ev-bar";
      const input = make("input");
      input.value = name;
      input.setAttribute("aria-label", "类别 " + key);
      input.onchange = () => {
        const next = clean(input.value);
        if (next === name) return;
        if (!next || [...labels.values()].includes(next)) {
          input.value = name;
          message("类别名称不能为空或重复", true);
          return;
        }
        labels.set(key, next);
        message();
        render();
      };
      const upBtn = btn("↑", () => moveClass(key, -1), idx === 0, "ev-mini");
      upBtn.setAttribute("aria-label", "上移类别 " + key);
      const downBtn = btn(
        "↓",
        () => moveClass(key, 1),
        idx === entries.length - 1,
        "ev-mini",
      );
      downBtn.setAttribute("aria-label", "下移类别 " + key);
      row.append(
        make("span", key),
        input,
        upBtn,
        downBtn,
        btn("移除", () => {
          const used = pairs.filter((pair) => pair.includes(key)).length;
          if (used > 0) {
            if (
              !confirm(
                `仍有 ${used} 个样本使用类别“${name}”。确定连同关联样本一起移除吗？`,
              )
            ) {
              message("已保留类别及关联样本");
              return;
            }
            pairs = pairs.filter((pair) => !pair.includes(key));
          }
          labels.delete(key);
          message(used > 0 ? `已移除类别及 ${used} 个关联样本` : "");
          render();
        }),
      );
      list.append(row);
    });
    renderRemap();
    const actual = choice(null, "实际类型"),
      predicted = choice(null, "分类类型");
    el("entry").replaceChildren(
      "实际",
      actual,
      "预测",
      predicted,
      btn(
        "添加样本",
        () => {
          pairs.push([actual.value, predicted.value]);
          page = Math.floor((pairs.length - 1) / 12) * 12;
          message();
          samples();
          recalc();
        },
        !labels.size,
      ),
    );
    samples();
  }
  function addClass(name, silent = false) {
    name = clean(name);
    if (!name || [...labels.values()].includes(name)) {
      if (!silent) message("类别名称不能为空或重复", true);
      return false;
    }
    let key = name,
      i = 1;
    while (labels.has(key)) key = name + "-" + i++;
    labels.set(key, name);
    if (!silent) {
      message();
      render();
    }
    return true;
  }
  function addBatch(raw) {
    const tokens = String(raw ?? "")
      .split(/[,，;\n\r]+/)
      .map(clean)
      .filter(Boolean);
    if (!tokens.length) {
      message("类别名称不能为空或重复", true);
      return 0;
    }
    let added = 0;
    for (const token of tokens) {
      if (addClass(token, true)) added++;
    }
    if (added > 0) {
      render();
      message(`已批量添加 ${added} 个类别`);
    } else {
      message("类别名称不能为空或重复", true);
    }
    return added;
  }
  el("add").onclick = () => {
    const raw = el("name").value;
    if (/[,，;\n\r]/.test(raw)) {
      if (addBatch(raw) > 0) el("name").value = "";
    } else if (addClass(raw)) {
      el("name").value = "";
    }
  };
  el("batchAdd").onclick = () => {
    if (addBatch(el("batchNames").value) > 0) el("batchNames").value = "";
  };
  el("name").onkeydown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      el("add").click();
    }
  };
  el("clear").onclick = () => {
    if (
      (labels.size || pairs.length) &&
      !confirm("清空本次精度评价的类别和样本？原始文件保留。")
    )
      return;
    pairs = [];
    labels.clear();
    message();
    render();
  };
  el("pickRaster").onclick = () =>
    pickAndUploadAux(el("rasterStatus"), "分类栅格", (id, names) => {
      rasterAuxId = id;
      rasterFilesLabel = names;
    });
  el("pickRef").onclick = () =>
    pickAndUploadAux(el("refStatus"), "验证真值文件", (id, names) => {
      refAuxId = id;
      refFilesLabel = names;
    });
  el("runSample").onclick = async () => {
    if (!rasterAuxId || !refAuxId) {
      message("请先选择并上传分类栅格与验证真值文件", true);
      return;
    }
    const field = clean(el("sampleField").value);
    try {
      el("runSample").disabled = true;
      const res = await fetch("/studio/sample_accuracy", {
        method: "POST",
        headers: { "X-Studio": "1", "Content-Type": "application/json" },
        body: JSON.stringify({ rasterAuxId, refAuxId, field }),
      });
      const data = await res.json();
      if (!res.ok) throw Error(data.error || "空间抽样失败");
      const normalized = normalizeLabelsAndPairs(data.labels || [], data.pairs || []);
      const nextLabels = normalized.labels;
      const nextPairs = normalized.pairs;
      if (
        (pairs.length || labels.size) &&
        !confirm("使用空间抽样结果替换当前精度评价？原始影像及分类不变。")
      )
        return;
      labels.clear();
      nextLabels.forEach(([k, n]) => labels.set(k, n));
      pairs = nextPairs;
      page = rowPage = colPage = 0;
      render();
      message(
        data.note ||
          `已完成空间抽样（${pairs.length} 点，栅格：${rasterFilesLabel}，真值：${refFilesLabel}）`,
      );
    } catch (e) {
      message(e.message, true);
    } finally {
      el("runSample").disabled = false;
    }
  };
  el("applyRemap").onclick = () => {
    if (!pairs.length) {
      message("当前无样本可重映射", true);
      return;
    }
    const mapping = {};
    let changed = 0;
    for (const sel of el("remapList").querySelectorAll("select")) {
      const fromCode = sel.dataset.fromCode;
      const toCode = sel.value;
      if (fromCode && toCode && fromCode !== toCode) {
        mapping[fromCode] = toCode;
        changed++;
      }
    }
    if (!changed) {
      message("未修改任何预测编码映射");
      return;
    }
    pairs = remapPredictions(pairs, mapping);
    page = rowPage = colPage = 0;
    render();
    message(`已应用预测编码映射（${changed} 条规则）并重算`);
  };
  el("resetRemap").onclick = () => {
    renderRemap();
    message("已重置映射选择");
  };
  const archive = async (data) => {
    const res = await fetch("/studio/evaluation", {
      method: "POST",
      headers: { "X-Studio": "1" },
      body: JSON.stringify(data),
    });
    const body = await res.json();
    if (!res.ok) throw Error(body.error || "无法访问本机记录");
    return body;
  };
  const history = make("select");
  history.setAttribute("aria-label", "历史精度评价");
  history.add(new Option("本机评价记录", ""));
  const listSaved = async () => {
    const { keys } = await archive({ action: "list" });
    const selected = history.value;
    history.replaceChildren(
      new Option("选择本机记录", ""),
      ...keys.map((k) => new Option(k, k)),
    );
    if (keys.includes(selected)) history.value = selected;
  };
  el("load").parentElement.append(
    btn("导出 CSV 报表", () => {
      try {
        const csv = exportEvaluationCsv([...labels], pairs);
        const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "accuracy-report.csv";
        document.body.append(a);
        a.click();
        a.remove();
        URL.revokeObjectURL(url);
        message("已导出 CSV 报表");
      } catch (e) {
        message(e.message, true);
      }
    }),
    btn("复制矩阵文本", async () => {
      try {
        const csv = exportEvaluationCsv([...labels], pairs).replace(/^\uFEFF/, "");
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(csv);
        } else {
          const ta = document.createElement("textarea");
          ta.value = csv;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.append(ta);
          ta.select();
          document.execCommand("copy");
          ta.remove();
        }
        message("已复制矩阵文本");
      } catch (e) {
        message(e.message, true);
      }
    }),
    btn("保存本机评价", async () => {
      try {
        const { key } = await archive({
          action: "save",
          labels: [...labels],
          pairs,
        });
        message("已保存本机副本 " + key);
        await listSaved();
        history.value = key;
      } catch (e) {
        message(e.message, true);
      }
    }),
    btn("读取记录列表", () =>
      listSaved().catch((e) => message(e.message, true)),
    ),
    history,
    btn("载入", async () => {
      if (!history.value) return message("请先读取列表并选择记录", true);
      if (
        (labels.size || pairs.length) &&
        !confirm("用所选记录替换当前工作台的评价？未保存的编辑将丢失。")
      )
        return;
      try {
        const data = await archive({ action: "open", key: history.value });
        const normalized = normalizeLabelsAndPairs(data.labels || [], data.pairs || []);
        labels.clear();
        normalized.labels.forEach(([key, name]) => labels.set(key, name));
        pairs = normalized.pairs;
        page = rowPage = colPage = 0;
        render();
        message("已按保存的样本重算");
      } catch (e) {
        message(e.message, true);
      }
    }),
  );
  const picker = root.querySelector("[type=file]");
  el("load").onclick = () => picker.click();
  picker.onchange = async () => {
    const file = picker.files[0];
    picker.value = "";
    if (!file) return;
    try {
      el("load").disabled = true;
      if (file.size > 16 * 1024 * 1024)
        throw Error("样本文件超过 16 MB，请拆分后导入");
      let sheets;
      if (/\.xlsx$/i.test(file.name)) {
        const response = await fetch("/studio/sheets", {
          method: "POST",
          headers: { "X-Studio": "1" },
          body: file,
        });
        const data = await response.json();
        if (!response.ok || !data.sheets)
          throw Error(data.error || "无法读取工作簿");
        sheets = data.sheets;
      } else if (/\.csv$/i.test(file.name)) {
        const bytes = await file.arrayBuffer();
        let text;
        try {
          text = new TextDecoder("utf-8", { fatal: true }).decode(bytes);
        } catch {
          text = new TextDecoder("gb18030").decode(bytes);
        }
        sheets = [{ name: file.name, rows: csvRows(text) }];
      } else throw Error("请选择 CSV 或 XLSX 文件");
      const result = parseSamples(sheets);
      if (
        (pairs.length || labels.size) &&
        !confirm("使用表中的类别和样本替换当前精度评价？原始影像及分类不变。")
      )
        return;
      const normalized = normalizeLabelsAndPairs(result.labels, result.pairs);
      pairs = normalized.pairs;
      page = 0;
      labels.clear();
      normalized.labels.forEach(([key, name]) => labels.set(key, name));
      render();
      message(result.note);
    } catch (e) {
      message(e.message, true);
    } finally {
      el("load").disabled = false;
    }
  };
  render();
  return { addClass, getResult: () => ({ ...stats, labels: new Map(labels) }) };
}
