import {newId, openHistory} from "/history.js";
import {element, offersDownload, renderResult} from "/results.js";

const form = document.querySelector("#ask");
const input = form.elements.question;
const submit = document.querySelector("#submit");
const newChat = document.querySelector("#new-chat");
const menu = document.querySelector("#menu");
const modelSelect = document.querySelector("#model-profile");
const scrollArea = document.querySelector("#stream");
const messages = document.querySelector("#messages");
const nav = document.querySelector("#threads");
const chat = document.querySelector("#chat");

const text = {
  zh: {remove: title => "移除会话“" + title + "”", confirmRemove: "此会话的所有消息都将从此浏览器中删除。", workspace: "业务工作台", home: "业务问数", newChat: "新查询", history: "会话记录", noHistory: "暂无会话",
    welcome: "想查询什么？", placeholder: "输入问题…", follow: "继续提问…", prompt: "查询问题", send: "发送",
    navigation: "会话列表", close: "关闭会话列表", transcript: "当前会话", you: "你", busy: "正在查询…",
    unanswered: "尚未收到这次查询的回答。", invalid: "查询请求无效。", failed: "连接失败，请重试。", requestId: "请求编号",
    storage: "浏览器暂时无法保存或读取部分会话记录。", expired: "本次查询的翻页已过期，可以重新提问。",
    loaded: n => "已读取 " + n + " 条记录。"},
  en: {remove: title => "Remove conversation “" + title + "”", confirmRemove: "All messages in this conversation will be deleted from this browser.", workspace: "Workspace", home: "Ask OMS", newChat: "New query", history: "Conversations", noHistory: "No conversations yet",
    welcome: "What would you like to query?", placeholder: "Ask a question…", follow: "Ask a follow-up…", prompt: "Your question",
    send: "Send", navigation: "Conversations", close: "Close conversations", transcript: "Current conversation",
    you: "You", busy: "Querying…", unanswered: "No response has been received for this question.", invalid: "Invalid query.",
    failed: "Connection failed. Please try again.", requestId: "Request ID",
    storage: "Some conversation history could not be saved or read in this browser.", expired: "This result has expired. Run the question again to load more rows.",
    loaded: n => "Loaded " + n + " records."}
};

function setting(storage, key, value) {
  try {
    if (value === undefined) return window[storage].getItem(key);
    window[storage].setItem(key, value);
  } catch { /* Preferences are optional. */ }
  return null;
}

let language = setting("localStorage", "oms-language") === "zh" ? "zh" : "en";
const savedModel = setting("localStorage", "oms-model-profile");
if ([...modelSelect.options].some(option => option.value === savedModel && !option.disabled)) {
  modelSelect.value = savedModel;
}
modelSelect.addEventListener("change", () => setting("localStorage", "oms-model-profile", modelSelect.value));
let historyStore;
let activeId = null;
let turns = [];
let opening = true;
let selection = 0;
const threads = new Map();
const drafts = new Map();
const pending = new Map();
const loadingPages = new Set();
const preparingExports = new Map();
const orderTurns = (a, b) => a.createdAt - b.createdAt || a.id.localeCompare(b.id);

function storageError() {
  const notice = document.querySelector("#storage-notice");
  notice.textContent = text[language].storage;
  notice.hidden = false;
}

function rememberSelection() {
  setting("sessionStorage", "oms-active-chat", activeId || "new");
  setting("localStorage", "oms-last-chat", activeId || "new");
}

function rememberThread(thread) {
  const previous = threads.get(thread.id);
  if (!previous || previous.updatedAt <= thread.updatedAt) threads.set(thread.id, thread);
}

function renderSidebar() {
  const list = [...threads.values()].sort((a, b) => b.updatedAt - a.updatedAt || a.id.localeCompare(b.id));
  const locale = language === "zh" ? "zh-CN" : "en-US";
  const tz = {timeZone: "America/New_York"};
  const day = new Intl.DateTimeFormat("en-CA", {...tz, dateStyle: "short"});
  const today = day.format(Date.now());
  const time = new Intl.DateTimeFormat(locale, {...tz, hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
  const date = new Intl.DateTimeFormat(locale, {...tz, month: "numeric", day: "numeric"});
  const fragment = document.createDocumentFragment();
  for (const thread of list) {
    const button = element("button");
    button.className = "thread";
    button.type = "button";
    button.dataset.thread = thread.id;
    button.title = thread.title;
    if (activeId === thread.id) button.setAttribute("aria-current", "page");
    const name = element("span", thread.title);
    name.className = "thread-name";
    const formatter = day.format(thread.updatedAt) === today ? time : date;
    const stamp = element("time", formatter.format(thread.updatedAt));
    stamp.dateTime = new Date(thread.updatedAt).toISOString();
    button.append(name, stamp);
    const remove = element("button", "×");
    remove.className = "remove-thread";
    remove.type = "button";
    remove.dataset.remove = thread.id;
    remove.title = text[language].remove(thread.title);
    remove.setAttribute("aria-label", remove.title);
    const row = element("div");
    row.className = "thread-row";
    row.append(button, remove);
    fragment.append(row);
  }
  nav.replaceChildren(fragment);
  document.querySelector("#no-history").hidden = list.length > 0 || !historyStore;
  document.querySelector("#title").textContent = threads.get(activeId)?.title || text[language].home;
}

function updateComposer() {
  submit.disabled = !historyStore || opening || pending.has(activeId) || !input.value.trim();
  input.placeholder = activeId ? text[language].follow : text[language].placeholder;
}

function setLanguage(lang) {
  language = lang;
  const ui = text[lang];
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  document.title = "OMS · " + ui.home;
  for (const [id, value] of Object.entries({workspace: ui.workspace, "new-label": ui.newChat, "history-title": ui.history,
    "no-history": ui.noHistory, welcome: ui.welcome, prompt: ui.prompt, language: lang === "zh" ? "English" : "中文"})) {
    document.getElementById(id).textContent = value;
  }
  submit.setAttribute("aria-label", ui.send);
  submit.title = ui.send;
  modelSelect.title = lang === "zh" ? "切换模型" : "Switch model";
  modelSelect.setAttribute("aria-label", modelSelect.title);
  menu.setAttribute("aria-label", ui.navigation);
  document.querySelector("#sidebar").setAttribute("aria-label", ui.navigation);
  document.querySelector("#scrim").setAttribute("aria-label", ui.close);
  scrollArea.setAttribute("aria-label", ui.transcript);
  if (!document.querySelector("#storage-notice").hidden) storageError();
  renderSidebar();
  messages.replaceChildren(...turns.map(turn => turnArticle(turn)));
  updateComposer();
}

const narrow = window.matchMedia("(max-width: 720px)");
function showSidebar(open) {
  const visible = open && narrow.matches;
  document.body.classList.toggle("sidebar-open", visible);
  document.querySelector("#scrim").hidden = !visible;
  document.querySelector("main").inert = visible;
  menu.setAttribute("aria-expanded", String(visible));
  if (visible) newChat.focus();
}
menu.addEventListener("click", () => showSidebar(true));
document.querySelector("#scrim").addEventListener("click", () => { showSidebar(false); menu.focus(); });
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && document.body.classList.contains("sidebar-open")) {
    showSidebar(false);
    menu.focus();
  }
});
narrow.addEventListener("change", () => showSidebar(false));
document.querySelector("#language").addEventListener("click", () => {
  setLanguage(language === "zh" ? "en" : "zh");
  setting("localStorage", "oms-language", language);
});

function turnArticle(turn, startAt = 0) {
  const lang = language;
  const ui = text[lang];
  const article = element("article");
  article.id = "turn-" + turn.id;
  article.className = "turn";
  const user = element("div");
  user.className = "user-message";
  const speaker = element("span", ui.you);
  speaker.className = "sr-only";
  const bubble = element("p", turn.question);
  bubble.className = "bubble";
  user.append(speaker, bubble);
  const assistant = element("div");
  assistant.className = "assistant-message";
  const author = element("p", "OMS");
  author.className = "author";
  assistant.append(author);
  if (turn.data) {
    const answer = element("p", turn.errorKey ? ui[turn.errorKey] : turn.data.message);
    answer.className = turn.data.status === "error" ? "answer-text answer-error" : "answer-text";
    assistant.append(answer);
    if (!turn.data.intent && turn.data.effective_question) {
      const interpreted = element("p", (lang === "zh" ? "本次问题 · " : "Resolved question · ") + turn.data.effective_question);
      interpreted.className = "meta";
      assistant.append(interpreted);
    }
    if (turn.data.intent) {
      const preparing = preparingExports.get(turn.id);
      const pageNote = turn.pageNoteKey === "loaded" ? ui.loaded(turn.data.rows.length)
        : ui[turn.pageNoteKey] || turn.pageNote;
      renderResult(assistant, turn, lang, startAt, loadingPages.has(turn.id) || Boolean(preparing),
                   loadMore, downloadExport, preparing, pageNote);
    } else if (turn.requestId) {
      const id = element("p", ui.requestId + " · " + turn.requestId);
      id.className = "meta";
      assistant.append(id);
    }
  } else {
    const status = element("p", pending.get(turn.threadId) === turn.id ? ui.busy : ui.unanswered);
    status.className = "pending";
    assistant.append(status);
  }
  article.append(user, assistant);
  return article;
}

function upsertTurn(turn, {scroll = false, force = false, startAt = 0} = {}) {
  if (activeId !== turn.threadId) return;
  const index = turns.findIndex(item => item.id === turn.id);
  if (index >= 0 && (turns[index].revision > turn.revision || (!force && turns[index].revision === turn.revision))) return;
  const atBottom = scrollArea.scrollHeight - scrollArea.scrollTop - scrollArea.clientHeight < 72;
  chat.classList.remove("is-empty");
  const article = turnArticle(turn, startAt);
  if (index >= 0) {
    turns[index] = turn;
    document.getElementById(article.id).replaceWith(article);
  } else {
    const after = turns.findIndex(item => orderTurns(item, turn) > 0);
    messages.insertBefore(article, after < 0 ? null : messages.children[after]);
    turns.splice(after < 0 ? turns.length : after, 0, turn);
  }
  if (scroll || (atBottom && turns.at(-1)?.id === turn.id)) scrollArea.scrollTop = scrollArea.scrollHeight;
}

async function selectThread(id, focus = false, preserveInput = false) {
  const ticket = ++selection;
  if (!preserveInput) {
    drafts.set(activeId, input.value);
    input.value = id ? drafts.get(id) || "" : "";
  }
  activeId = id;
  turns = [];
  opening = Boolean(id);
  messages.replaceChildren();
  chat.classList.toggle("is-empty", !id);
  showSidebar(false);
  rememberSelection();
  renderSidebar();
  updateComposer();
  if (id) {
    const stored = await historyStore.listTurns(id);
    if (ticket !== selection) return;
    // A request can finish while the stored transcript is being read.
    const merged = new Map(stored.map(turn => [turn.id, turn]));
    for (const turn of turns) {
      if ((merged.get(turn.id)?.revision ?? -1) <= turn.revision) merged.set(turn.id, turn);
    }
    turns = [...merged.values()].sort(orderTurns);
    messages.replaceChildren(...turns.map(turn => turnArticle(turn)));
    scrollArea.scrollTop = scrollArea.scrollHeight;
    opening = false;
    updateComposer();
  }
  if (focus) (id && narrow.matches ? menu : input).focus({preventScroll: true});
}

newChat.addEventListener("click", () => { if (historyStore) selectThread(null, true); });
function forgetThread(id) {
  threads.delete(id);
  pending.delete(id);
  if (id === activeId) selectThread(null, true);
  else renderSidebar();
  drafts.delete(id);
}

nav.addEventListener("click", async event => {
  const remove = event.target.closest("button[data-remove]");
  if (remove) {
    const id = remove.dataset.remove;
    if (window.confirm(remove.title + "?\n" + text[language].confirmRemove) && await historyStore.remove(id)) {
      forgetThread(id);
    }
    return;
  }
  const thread = event.target.closest("button[data-thread]");
  if (thread) selectThread(thread.dataset.thread, true);
});
input.addEventListener("input", updateComposer);
input.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
    event.preventDefault();
    if (!submit.disabled) form.requestSubmit(submit);
  }
});

// Resolve business identifiers from their source columns, including translated output labels.
function identifierColumns(data) {
  const columns = {};
  if (data.intent === "database.query") {
    const physical = {PROD_CD: "product", ORD_NUM: "order_no", ORDER_NO: "order_no",
      INVS_NUM: "invoice_no", CUS_ID: "customer", WHS_NUM: "warehouse", PUR_NUM: "purchase_no", BATCH_NUM: "batch_no"};
    const stages = new Map();
    function outputs(plan) {
      const result = [];
      for (const o of plan?.outputs || []) {
        if (o.aggregate !== "none" || o.math !== "none") continue;
        const field = /^dbo\.[^.]+\.(\w+)$/i.exec(o.field)?.[1]?.toUpperCase();
        const key = physical[field] || stages.get(o.field);
        if (key) result.push([key, o.label]);
      }
      return result;
    }
    for (const [i, stage] of (data.query_plan?.stages || []).entries()) {
      for (const [key, label] of outputs(stage)) stages.set("step" + (i + 1) + "." + label, key);
    }
    for (const [key, label] of outputs(data.query_plan)) {
      columns[key] = Object.hasOwn(columns, key) ? null : label;
    }
  } else {
    const aliases = {item: "product", po_number: "purchase_no", batch_number: "batch_no"};
    for (const field of ["product", "order_no", "invoice_no", "customer", "warehouse", "purchase_no", "batch_no", ...Object.keys(aliases)]) {
      if (!Object.hasOwn(data.rows[0], field)) continue;
      const key = aliases[field] || field;
      columns[key] = Object.hasOwn(columns, key) ? null : field;
    }
  }
  return columns;
}

function identifier(value) {
  if (typeof value !== "string" && !Number.isSafeInteger(value)) return;
  const code = String(value).trim();
  if (code && code.length <= 150 && !/[\x00-\x1f\x7f]/.test(code)) return code;
}

function resultProducts(data) {
  if (data?.status !== "answered" || !data.rows?.length) return;
  const column = identifierColumns(data).product;
  if (!column) return;
  return new Set(data.rows.map(row => identifier(row[column])));
}

function uniqueResultProduct(data, values = resultProducts(data)) {
  if (data?.truncated === false && values?.size === 1) return values.values().next().value;
  if (!values && data?.status === "answered" && data.intent === "analysis.invoiced_sales") {
    // A customer-only projection can still be scoped to exactly one SKU.
    const codes = new Set(data.query_plan?.filters?.filter(f => f.field === "product" && f.op === "eq")
      .map(f => identifier(f.value)));
    if (codes.size === 1) return codes.values().next().value;
  }
}

function resultIds(data, position) {
  const row = data?.rows?.[position - 1];
  const ids = {};
  if (data?.status !== "answered" || !row) return ids;
  for (const [key, column] of Object.entries(identifierColumns(data))) {
    const value = column && identifier(row[column]);
    if (value) ids[key] = value;
  }
  return ids;
}

function answerSummary(data) {
  const parts = [data.message || ""];
  if (data.status === "answered" && data.rows?.length) {
    const examples = data.rows.slice(0, 5).map((row, i) => {
      const facts = resultIds(data, i + 1);
      if (data.intent === "analysis.invoiced_sales") {
        for (const field of ["unit", "sum_invoiced_qty"]) {
          if (row[field] != null) facts[field] = row[field];
        }
      }
      return Object.entries(facts).map(([k, v]) => k + "=" + v).join(", ");
    }).filter(Boolean);
    if (examples.length) parts.push("Returned row examples: " + examples.join(" / "));
  }
  return parts.filter(Boolean).join("\n").slice(0, 500);
}

function ordinalNumber(value) {
  if (!value) return;
  if (/^\d/.test(value)) return parseInt(value, 10);
  const en = {first: 1, second: 2, third: 3};
  if (en[value.toLowerCase()]) return en[value.toLowerCase()];
  if (!/^(?:[一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])$/.test(value)) return;
  const digit = s => "零一二三四五六七八九".indexOf(s);
  const [tens, ones] = value.split("十");
  return ones === undefined ? digit(tens) : (tens ? digit(tens) : 1) * 10 + (ones ? digit(ones) : 0);
}

function referencedPosition(question, data) {
  const text = question.trim();
  if (/^(?:(?:那|请问|只看|看一下|看)?最后一(?:行|张|款|笔|个)(?!问题|提问)|(?:(?:what about|show me|for|and)\s+)?(?:the\s+)?last\s+(?:one|row|order|item|invoice)\b)/i.test(text)) {
    return data?.truncated === false && data.rows?.length ? data.rows.length : "last";
  }
  const en = /^(?:(?:what about|show me|for|and)\s+)?(?:the\s+)?(first|second|third|\d{1,6}(?:st|nd|rd|th))\s+(?:one|row|order|item|invoice)\b/i.exec(text);
  const zh = /^(?:那|请问|只看|看一下|看)?第\s*([1-9]\d{0,5}|[一二三四五六七八九十]+)\s*(?:张|个|行|条|款|笔|单)(?!问题|提问)/.exec(text);
  return ordinalNumber(en?.[1] || zh?.[1]);
}

function invoicedSalesFilters(data) {
  const plan = data.query_plan;
  if (data.intent !== "analysis.invoiced_sales" || data.truncated !== false || !data.rows?.length
      || !Array.isArray(plan?.filters) || !Array.isArray(plan.groups)) return;
  const filters = [...plan.filters];
  for (const field of plan.groups) {
    if (field === "product") continue; // Sent separately as previous_product.
    const values = new Set(data.rows.map(row => row[field]));
    if (values.size > 1) {
      if (field === "customer" && values.size <= 100 && [...values].every(v => typeof v === "string" && v.length > 0 && v.length <= 150)) {
        const buyers = [...values];
        if (!filters.some(f => f.field === field && f.op === "in" && JSON.stringify(f.value) === JSON.stringify(buyers))) {
          filters.push({field, op: "in", value: buyers});
        }
        continue;
      }
      // A capped ranking may select only part of the original population.
      if (data.rows.length >= plan.limit) return;
      continue;
    }
    const [value] = values;
    if (value === undefined) return;
    const op = value === null ? "is_null" : "eq";
    const text = String(value ?? "");
    if (!filters.some(f => f.field === field && f.op === op && f.value === text)) {
      filters.push({field, op, value: text});
    }
  }
  if (filters.length <= 32) return filters;
}

function questionContext(question) {
  const references = turns.flatMap((turn, index) => {
    if (!["answered", "clarify", "unsupported"].includes(turn.data?.status)) return [];
    return [{number: index + 1, question: turn.data.effective_question || turn.question, data: turn.data}];
  });
  const previous = references.pop();
  if (!previous) return {};
  const mentioned = /第\s*([一二三四五六七八九十\d]+)\s*(?:个问题|问|题|条提问)|\b(first|second|third|\d+(?:st|nd|rd|th)) (?:question|query|answer)\b/i.exec(question);
  const number = ordinalNumber(mentioned?.[1] || mentioned?.[2]);
  let earlier = references;
  if (references.length > 6) {
    const anchors = references.filter(t => t === references[0] || t.number === number);
    const recent = references.filter(t => !anchors.includes(t)).slice(anchors.length - 6);
    earlier = [...anchors, ...recent].sort((a, b) => a.number - b.number);
  }
  const context = {previous_question: previous.question};
  const summary = answerSummary(previous.data);
  if (summary) context.previous_answer = summary;
  const latest = turns.at(-1)?.data;
  const source = latest?.status === "clarify" ? turns.at(-2)?.data : latest;
  if (source?.intent === "analysis.invoiced_sales" && Array.isArray(source.query_plan?.groups)) {
    context.previous_sales_groups = source.query_plan.groups;
  }
  const products = resultProducts(source);
  const product = uniqueResultProduct(source, products);
  if (product) {
    context.previous_product = product;
    const filters = invoicedSalesFilters(source);
    if (filters) context.previous_sales_filters = filters;
  } else if (products && [...products].filter(Boolean).length > 1) {
    context.product_issue = "multiple";
    if (source.truncated === false && products.size <= 100 && [...products].every(Boolean)) {
      context.previous_products = [...products];
    }
  } else if (source?.intent === "catalog.barcode" && source.rows?.length === 0) {
    context.product_issue = "unmatched_barcode";
  }
  const rowSource = number ? turns[number - 1]?.data : latest;
  const rowText = number ? question.slice(mentioned.index + mentioned[0].length).replace(/^[的\s,，:：]+/, "") : question;
  const position = (number || rowSource?.status === "answered") && referencedPosition(rowText, rowSource);
  if (position) {
    const ids = position === "last" ? {} : resultIds(rowSource, position);
    context.previous_row = {position, ids};
    const subject = rowSource?.query_plan?.groups?.find(field => Object.hasOwn(ids, field));
    if (subject) context.previous_row.subject = subject;
    if (number) context.previous_row.question_number = number;
  } else if (latest?.truncated === false && latest.rows?.length === 1) {
    const ids = resultIds(latest, 1);
    if (Object.keys(ids).some(key => key !== "product")) context.previous_ids = ids;
  }
  if (earlier.length) context.earlier_questions = earlier.map(({number, question, data}) => {
    const ids = data.truncated === false && data.rows?.length === 1 ? resultIds(data, 1) : {};
    const product = uniqueResultProduct(data);
    if (product) ids.product = product;
    const turn = {number, question};
    const summary = answerSummary(data);
    if (summary) turn.answer = summary;
    if (Object.keys(ids).length) turn.ids = ids;
    return turn;
  });
  if (previous.data.status === "clarify" && previous.data.message) context.clarification = previous.data.message.slice(0, 2000);
  return context;
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  const question = input.value.trim();
  if (!question || submit.disabled) return;
  const payload = {question, ...questionContext(question)};
  if (modelSelect.value) payload.model_profile = modelSelect.value;
  const now = Date.now();
  if (!activeId) activeId = newId();
  const previousThread = threads.get(activeId);
  const thread = {...previousThread, id: activeId, title: previousThread?.title || question.replace(/\s+/g, " "), updatedAt: now};
  const turn = {id: newId(), threadId: thread.id, createdAt: now, question, revision: 0, data: null};
  pending.set(thread.id, turn.id);
  rememberThread(thread);
  rememberSelection();
  drafts.delete(thread.id);
  input.value = "";
  renderSidebar();
  upsertTurn(turn, {scroll: true});
  updateComposer();
  input.focus({preventScroll: true});
  let data, requestId, errorKey;
  await historyStore.save(turn, thread, !previousThread);
  try {
    const response = await fetch("/api/ask", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload)});
    requestId = response.headers.get("X-Request-ID");
    const body = await response.json();
    data = response.ok ? body : {status: "error", message: body.detail};
    if (!response.ok && typeof body.detail !== "string") errorKey = "invalid";
  } catch {
    data = {status: "error"};
    errorKey = "failed";
  }
  if (!threads.has(thread.id)) return;
  const finished = {...turn, revision: 1, data, requestId, errorKey};
  rememberThread(thread);
  const saved = await historyStore.save(finished, thread);
  pending.delete(thread.id);
  upsertTurn(saved);
  updateComposer();
  if (saved.data.download && offersDownload(saved)) await downloadExport(saved, saved.data.download);
});

async function downloadExport(turn, format) {
  if (!turn.data.export_id || preparingExports.has(turn.id) || loadingPages.has(turn.id)) return;
  preparingExports.set(turn.id, format);
  upsertTurn(turn, {force: true});
  let pageNote = null, pageNoteKey = null;
  try {
    const response = await fetch("/api/export/" + encodeURIComponent(turn.data.export_id) + "?format=" + format);
    if (!response.ok) {
      const body = await response.json();
      if (typeof body.detail === "string") pageNote = body.detail;
      else pageNoteKey = "failed";
    } else {
      const header = response.headers.get("Content-Disposition") || "";
      const encoded = /filename\*=UTF-8''([^;]+)/i.exec(header)?.[1];
      const link = element("a");
      link.download = encoded ? decodeURIComponent(encoded) : "OMS-export." + format;
      const url = URL.createObjectURL(await response.blob());
      link.href = url;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
  } catch {
    pageNoteKey = "failed";
  } finally {
    preparingExports.delete(turn.id);
  }
  const saved = await historyStore.save({...turn, revision: turn.revision + 1, pageNote, pageNoteKey});
  upsertTurn(saved, {force: true});
}

async function loadMore(turn) {
  if (loadingPages.has(turn.id) || !turn.data.next_cursor) return;
  const data = turn.data;
  loadingPages.add(turn.id);
  upsertTurn(turn, {force: true});
  let updated = {...turn, revision: turn.revision + 1, pageNote: null, pageNoteKey: null};
  let startAt = 0;
  try {
    const response = await fetch("/api/more", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({cursor: data.next_cursor})});
    const part = await response.json();
    if (response.ok) {
      const rows = data.rows.concat(part.rows);
      startAt = data.rows.length;
      updated = {...updated, data: {...data, ...part, rows}, pageNoteKey: "loaded"};
    } else if (response.status === 410) {
      updated = {...updated, data: {...data, next_cursor: null}, pageNoteKey: "expired"};
    } else {
      if (typeof part.detail === "string") updated.pageNote = part.detail;
      else updated.pageNoteKey = "failed";
    }
  } catch {
    updated.pageNoteKey = "failed";
  }
  const saved = await historyStore.save(updated);
  loadingPages.delete(turn.id);
  upsertTurn(saved, {startAt, force: true});
}

window.addEventListener("storage", async event => {
  if (event.key !== "oms-chat-change" || !event.newValue || !historyStore) return;
  const [id, action] = event.newValue.split("/");
  if (action === "remove") {
    historyStore.forget(id);
    forgetThread(id);
    return;
  }
  for (const thread of await historyStore.listThreads()) rememberThread(thread);
  renderSidebar();
  if (id === activeId) {
    for (const turn of await historyStore.listTurns(id)) upsertTurn(turn);
  }
});

async function initialize() {
  setLanguage(language);
  historyStore = await openHistory(storageError);
  for (const thread of await historyStore.listThreads()) rememberThread(thread);
  const choice = setting("sessionStorage", "oms-active-chat") ?? setting("localStorage", "oms-last-chat");
  const latest = [...threads.values()].sort((a, b) => b.updatedAt - a.updatedAt)[0];
  const initialId = choice === "new" ? null : threads.has(choice) ? choice : latest?.id || null;
  const restored = selectThread(initialId, false, true);
  newChat.disabled = false;
  await restored;
}
initialize();
