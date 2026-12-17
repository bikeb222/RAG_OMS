const resultText = {
  zh: {details: "查看计算口径和来源", metric: "指标", definition: "定义", params: "绑定参数",
    scope: "业务参数", unit: "单位", source: "数据来源", completeness: "截断状态", complete: "完整结果",
    partial: "已截断，仅显示部分记录", basis: "依据", id: "请求编号", resolved: "本次问题", time: "查询时间",
    numbers: "订单号", ranking: "当前订单金额排名（按币种）", prev: "上一页", next: "下一页",
    truncated: n => "当前显示前 " + n + " 条。还有其他符合条件的记录，可用日期或编号缩小范围。"},
  en: {details: "Calculation and sources", metric: "Measure", definition: "Definition", params: "Bound values",
    scope: "Query scope", unit: "Units", source: "Data source", completeness: "Coverage", complete: "Complete result",
    partial: "Partial result", basis: "Sources", id: "Request ID", resolved: "Resolved question", time: "Queried at",
    numbers: "Order numbers", ranking: "Current orders by amount and currency", prev: "Previous", next: "Next",
    truncated: n => "Showing the first " + n + " matching records. Narrow the date or identifier range to see other records."}
};

const labels = {
  order_no: ["订单号", "Order number"], order_day: ["订单日期", "Order date"], customer: ["客户编号", "Customer ID"],
  invoice_no: ["发票号", "Invoice number"],
  customer_name: ["客户名称", "Customer name"], sum_on_hand: ["合计在库数量", "Total on hand"],
  status: ["订单状态", "Order status"], max_order_amount: ["订单金额", "Order amount"], currency: ["币种", "Currency"],
  sales_amount: ["销售额", "Sales"], sum_order_amount: ["订单总额", "Order total"], sum_invoice_amount: ["开票金额", "Invoiced total"],
  product: ["货号", "Product"], item: ["货号", "Item"], unit: ["单位", "Unit"], sum_invoiced_qty: ["开票数量", "Invoiced quantity"],
  barcode: ["主 UPC", "Primary UPC"],
  previous_cases: ["上一期开票箱数", "Previous invoiced cases"], recent_cases: ["本期开票箱数", "Recent invoiced cases"],
  unknown_pack_lines: ["缺箱规行数", "Lines without pack size"], first_invoice_day: ["首次开票日", "First invoice date"],
  description: ["商品描述", "Description"], sum_invoiced_cases: ["开票箱数", "Invoiced cases"],
  sum_ordered_cases: ["下单箱数", "Ordered cases"], sum_line_amount: ["订单行金额", "Order line amount"],
  sum_unknown_pack_lines: ["缺箱规行数", "Lines without pack size"], sum_cover_days: ["可卖天数", "Days of cover"],
  sum_available_cases: ["可用箱数", "Available cases"], sum_on_order_cases: ["在途箱数", "Inbound cases"],
  sum_sold_90d_cases: ["近 90 天开票箱数", "Cases sold in 90 days"], sum_sold_180d_cases: ["近 180 天开票箱数", "Cases sold in 180 days"],
  sum_sold_365d_cases: ["近 365 天开票箱数", "Cases sold in 365 days"], deletion_candidate: ["可删除候选", "Deletion candidate"],
  blocking_reason: ["未列入候选的原因", "Blocking reason"], last_invoice_day: ["最近开票日", "Last invoice date"],
  last_receipt_day: ["最近到货日", "Last receipt date"], last_order_day: ["最近下单日", "Last order date"],
  available_qty: ["可用量", "Available quantity"], warehouse: ["仓号", "Warehouse"], payment_amount: ["付款金额", "Payment amount"],
  deposit_amount: ["存款金额", "Deposit amount"], payment_count: ["付款笔数", "Payments"], deposit_count: ["存款单数", "Deposits"],
  row_count: ["记录数", "Records"], table: ["数据表", "Table"], tables: ["表数", "Tables"], column: ["字段", "Column"], columns: ["字段数", "Columns"], type: ["类型", "Type"],
  purpose: ["业务用途", "Business use"], projects: ["引用项目", "Projects"]
};

// Use the original question so history, pagination and follow-ups use the same rule.
export function offersDownload(turn) {
  if (!turn.data?.export_id) return false;
  const question = (turn.question || "").normalize("NFKC");
  const action = /下载|下載|导出|匯出|導出|保存|另存|生成.*(?:excel|xlsx|pdf|电子表格)|\b(?:download|export|save|(?:generate|create)\b.*\b(?:excel|xlsx|pdf|spreadsheet))\b/i;
  const excluded = /(?:无需|无须|不必|不要|不用|不需要|禁止)\s*(?:下载|导出|保存|另存)|\b(?:do not|don't|don’t|no need to|without)\s+(?:download(?:ing)?|export(?:ing)?|sav(?:e|ing))\b/i;
  const businessTerms = /(?:下载|导出|保存)(?:次数|数量|量|价|时间|日期|记录数)|\b(?:export|download)\s+(?:price|volume|count)s?\b/gi;
  return !excluded.test(question) && action.test(question.replace(businessTerms, ""));
}

export function element(tag, value) {
  const node = document.createElement(tag);
  if (value != null) node.textContent = typeof value === "object" ? JSON.stringify(value) : String(value);
  return node;
}

const decimals = new Intl.NumberFormat("en-US", {
  useGrouping: false, minimumFractionDigits: 2, maximumFractionDigits: 2, signDisplay: "negative"
});
const integers = new Intl.NumberFormat("en-US", {useGrouping: false, maximumFractionDigits: 0, signDisplay: "negative"});
const moneyField = /(?:^|[._ ])(?:amt|amount|balance|bal|price|cost|invs_ttl)$|金额$|余额$|单价$|销售额$/i;
const quantityField = /(?:^|_)(?:qty|cases|cover_days|on_hand|ordered|available|on_order|received_on_po|pieces_per_case|boxes_per_case)$/i;
const numericType = /^(?:bigint|int|integer|smallint|tinyint|decimal|numeric|money|smallmoney|float|real|double)$/;

export function resultFormatter(data) {
  const outputs = new Map(data.query_plan?.outputs?.map(o => [o.label, o]));
  return (key, value) => {
    if (value == null) return "—";
    const output = outputs.get(key);
    const kind = data.column_types?.[key];
    const count = key.startsWith("count_") || output?.aggregate?.startsWith("count");
    const money = !count && (kind === "money" || kind === "smallmoney" || moneyField.test(output?.field) || moneyField.test(key));
    // SQL decimals arrive as exact strings. Only parse strings from numeric columns.
    if (typeof value === "string") {
      if (kind ? !numericType.test(kind) : !(money || quantityField.test(key))) return value;
      if (!/^[+-]?\d+(?:\.\d+)?$/.test(value)) return value;
    } else if (typeof value !== "number" || !Number.isFinite(value)) return value;
    const whole = typeof value === "number" ? Number.isInteger(value) : !/\.\d*[1-9]/.test(value);
    return (money || !whole ? decimals : integers).format(value);
  };
}

function renderTable(result, rows, fieldName, formatValue, ui, startAt) {
  const keys = Object.keys(rows[0]);
  const wrap = element("div");
  wrap.className = "scroll";
  const table = element("table");
  const head = table.createTHead().insertRow();
  for (const key of keys) head.append(element("th", fieldName(key)));
  const body = table.createTBody();
  wrap.append(table);
  result.append(wrap);
  const pages = Math.ceil(rows.length / 50);
  const prev = element("button", ui.prev), next = element("button", ui.next), counter = element("span");
  let page = Math.min(pages - 1, Math.floor(startAt / 50));
  function show() {
    body.replaceChildren();
    for (const row of rows.slice(page * 50, (page + 1) * 50)) {
      const tr = body.insertRow();
      for (const key of keys) tr.append(element("td", formatValue(key, row[key])));
    }
    counter.textContent = (page + 1) + " / " + pages;
    prev.disabled = page === 0;
    next.disabled = page + 1 === pages;
  }
  if (pages > 1) {
    const nav = element("div");
    nav.className = "pagination";
    prev.addEventListener("click", () => { page--; show(); });
    next.addEventListener("click", () => { page++; show(); });
    nav.append(prev, counter, next);
    result.append(nav);
  }
  show();
}

export function renderResult(result, turn, lang, startAt, loading, onMore, onDownload, preparing, pageNote) {
  const {data, requestId} = turn;
  if (!data.intent) return;
  const ui = resultText[lang];
  const fieldName = key => labels[key]?.[lang === "zh" ? 0 : 1] || key.replaceAll("_", " ");
  if (data.rows?.length) {
    const formatValue = resultFormatter(data);
    const numbersOnly = data.rows.every(row => Object.keys(row).length === 1 && "order_no" in row);
    if (numbersOnly) result.append(element("h3", ui.numbers + " (" + data.rows.length + ")"));
    if (data.intent === "analysis.current_orders" && data.query_plan?.sort?.[0]?.by === "max_order_amount") {
      result.append(element("h3", ui.ranking));
    }
    if (data.intent.startsWith("database.") || (!numbersOnly && data.rows.length > 6)) {
      renderTable(result, data.rows, fieldName, formatValue, ui, startAt);
    } else {
      const list = element("ul");
      list.className = numbersOnly ? "answers numbers" : "answers";
      for (const row of data.rows) {
        const item = element("li");
        if (numbersOnly) item.textContent = row.order_no;
        else for (const [key, value] of Object.entries(row)) {
          item.append(element("span", fieldName(key) + " "), element("strong", formatValue(key, value)), "　");
        }
        list.append(item);
      }
      result.append(list);
    }
    if (data.next_cursor) {
      const more = element("button", lang === "zh" ? "继续读取" : "Load more records");
      more.className = "load-more";
      more.disabled = loading;
      more.addEventListener("click", () => onMore(turn));
      result.append(more);
    } else if (data.truncated && !pageNote) result.append(element("p", ui.truncated(data.rows.length)));
    if (offersDownload(turn)) {
      const actions = element("div");
      actions.className = "export-actions";
      for (const [format, label] of [["xlsx", lang === "zh" ? "下载 Excel" : "Download Excel"],
                                     ["pdf", lang === "zh" ? "下载 PDF" : "Download PDF"]]) {
        const button = element("button", preparing === format ? (lang === "zh" ? "正在生成…" : "Preparing…") : label);
        button.type = "button";
        button.className = "load-more";
        button.disabled = loading;
        button.addEventListener("click", () => onDownload(turn, format));
        actions.append(button);
      }
      result.append(actions);
    }
  }
  if (pageNote) {
    const note = element("p", pageNote);
    note.className = "page-note";
    result.append(note);
  }
  const verification = data.verification;
  const checkLabels = {passed: ["已自动核对", "Checked automatically"], warned: ["核对提示", "Check notes"],
    doubtful: ["复核存疑", "Review flagged"], unreviewed: ["未完成复核", "Not reviewed"]};
  if (verification && checkLabels[verification.status]) {
    const label = element("span", checkLabels[verification.status][lang === "zh" ? 0 : 1]);
    label.className = "verification " + verification.status;
    result.append(label);
    if (verification.status === "warned") {
      const notes = element("ul");
      notes.className = "check-notes";
      for (const issue of verification.issues) notes.append(element("li", issue));
      result.append(notes);
    }
  }
  if (data.answered_at) {
    const timestamp = new Intl.DateTimeFormat(lang === "en" ? "en-US" : "zh-CN", {
      timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", timeZoneName: "short"
    }).format(new Date(data.answered_at));
    const meta = element("p", ui.time + " · " + timestamp);
    meta.className = "meta";
    result.append(meta);
  }
  const explanation = element("details"), details = element("dl");
  explanation.append(element("summary", ui.details));
  const scope = {};
  for (const key of ["bank", "order_dates", "check_dates", "deposit_dates", "deposit_source", "batch_number",
                     "po_number", "language_id", "candidate_pos", "candidate_category_ids", "query_plan"]) {
    if (key in data) scope[key] = data[key];
  }
  const fields = [[ui.resolved, data.effective_question], [ui.metric, data.intent], [ui.definition, data.definition],
    [ui.params, data.parameters], [ui.scope, Object.keys(scope).length ? scope : null], [ui.unit, data.unit],
    [ui.source, data.data_source], [ui.completeness, data.truncated == null ? null : data.truncated ? ui.partial : ui.complete],
    [ui.id, requestId]];
  for (const [label, value] of fields) if (value != null) details.append(element("dt", label), element("dd", value));
  explanation.append(details, element("h3", ui.basis));
  const list = element("ul");
  for (const source of data.sources || []) list.append(element("li", source));
  explanation.append(list);
  result.append(explanation);
}
