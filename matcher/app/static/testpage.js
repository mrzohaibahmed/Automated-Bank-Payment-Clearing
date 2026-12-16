// Test page for the MySQL test environment. No framework, no storage: everything shown comes
// from the server. Text is always set with textContent (never parsed as HTML).
// All URLs start with BASE (e.g. /collections), so the page works under any prefix.
"use strict";

const $ = (sel) => document.querySelector(sel);
const BASE = document.body.dataset.base || "";
const STEPS = ["bank", "matcher", "database", "result"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function el(tag, props, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") n.className = v;
    else if (v !== null && v !== undefined) n.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

async function getJSON(path, opts) {
  const r = await fetch(BASE + path, Object.assign({ cache: "no-store" }, opts));
  let body = null;
  try { body = await r.json(); } catch (e) { body = { error: `HTTP ${r.status}` }; }
  return { status: r.status, ok: r.ok, body };
}
const postJSON = (path, data) => getJSON(path, {
  method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data || {}),
});

// ------------------------------------------------------------------ flow diagram
function setFlow(step, state, note) {
  const box = $(`#flow-${step}`);
  box.className = `box ${state || ""}`;
  box.querySelector("small").textContent = note || "";
}
function resetFlow() { STEPS.forEach((s) => setFlow(s, "", "")); }

// ------------------------------------------------------------------ receipts
async function loadReceipts() {
  const totals = $("#totals");
  const tbody = $("#receipts tbody");
  totals.textContent = "Loading…";
  const { ok, body } = await getJSON("/test/api/receipts");
  tbody.replaceChildren();
  if (!ok) { totals.replaceChildren(el("span", { class: "bad" }, body.error)); return; }
  totals.replaceChildren(
    el("span", { class: "stat" }, el("b", {}, body.remitted), " REMITTED"),
    el("span", { class: "stat" }, el("b", {}, body.cleared), " CLEARED"),
    body.receipts.length ? null : el("span", { class: "stat muted" }, "No test receipts: click Reset test data"),
  );
  for (const r of body.receipts) {
    if (r.problem) {
      tbody.append(el("tr", { class: "problem" }, el("td", {}, r.cash_receipt_id),
        el("td", {}, r.receipt_number || "-"), el("td", { colspan: 6 }, r.problem)));
      continue;
    }
    const usable = !!r.bank;
    const tr = el("tr", { class: usable ? "pick" : "muted", title: usable ? "Click to prefill" :
                          `use id ${r.use_id} is not in BANK_ACCOUNTS` },
      el("td", {}, r.cash_receipt_id), el("td", {}, r.receipt_number || "-"),
      el("td", {}, r.customer || "-"), el("td", { class: "num" }, r.amount_text),
      el("td", {}, usable ? `${r.bank} ${r.account}` : `use id ${r.use_id} (not configured)`),
      el("td", {}, r.cheque_no || (r.payment_mode === "CASH" ? "cash" : "-")),
      el("td", {}, r.deposit_date),
      el("td", {}, el("span", { class: `badge s-${r.status}` }, r.status)));
    tr.addEventListener("click", () => { if (usable) prefill(r); loadDetail(r.cash_receipt_id); });
    tbody.append(tr);
  }
}

$("#reset").addEventListener("click", async (ev) => {
  if (!confirm("Delete all test receipts and add fresh ones dated today? (The webhook log is kept.)")) return;
  ev.target.disabled = true;
  try {
    const { ok, body } = await postJSON("/test/api/reset");
    if (!ok) { $("#totals").replaceChildren(el("span", { class: "bad" }, body.error)); return; }
    form.value_date.value = body.date;
    $("#detail").replaceChildren(el("p", { class: "hint" }, `${body.added} test receipts added, dated ${body.date}.`));
    await loadReceipts();
  } finally { ev.target.disabled = false; }
});

// ------------------------------------------------------------------ the form
const form = $("#send");
function filterAccounts() {
  const bank = form.bank.value;
  const visible = [];
  for (const o of [...form.use_id.options].filter((x) => x.value)) {
    o.hidden = !!bank && o.dataset.bank !== bank;
    if (!o.hidden) visible.push(o);
  }
  if (form.use_id.selectedOptions[0] && form.use_id.selectedOptions[0].hidden) form.use_id.value = "";
  if (visible.length === 1 && bank) form.use_id.value = visible[0].value;
}
form.bank.addEventListener("change", filterAccounts);

function prefill(r) {
  form.bank.value = r.bank;
  filterAccounts();
  form.use_id.value = String(r.use_id);
  form.amount.value = r.amount;
  form.cheque_no.value = r.cheque_no || "";
  form.value_date.value = r.deposit_date;
  form.scenario.value = r.status === "CLEARED" ? "duplicate" : "clean";
  form.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const btn = form.querySelector("button");
  btn.disabled = true;
  try { await send(); } finally { btn.disabled = false; }
});

async function send() {
  resetFlow();
  const sent = $("#sent");
  setFlow("bank", "active", "signing…");
  const signed = await postJSON("/test/api/sign", {
    bank: form.bank.value, use_id: form.use_id.value || null, amount: form.amount.value,
    cheque_no: form.cheque_no.value, value_date: form.value_date.value, scenario: form.scenario.value,
  });
  if (!signed.ok) {
    setFlow("bank", "fail", "not sent");
    sent.replaceChildren(el("p", { class: "bad" }, signed.body.error));
    return;
  }
  const p = signed.body;
  if (p.form) {                                      // e.g. "duplicate" picked another receipt
    form.bank.value = p.form.bank; filterAccounts();
    form.use_id.value = p.form.use_id === null ? "" : String(p.form.use_id);
    form.amount.value = p.form.amount; form.cheque_no.value = p.form.cheque_no;
    form.value_date.value = p.form.value_date;
  }
  const s = p.sent;
  const url = `${BASE}/${p.path}`;
  sent.replaceChildren(
    el("p", {}, el("b", {}, `${s.scenario_label}: `),
       `${s.txn_type} ${s.amount} to ${s.bank} ${s.account}, cheque ${s.cheque_no || "-"}, value date ${s.value_date}`,
       s.note ? el("span", { class: "muted" }, ` (${s.note})`) : null),
    el("p", { class: "muted" }, `POST ${url}  txn ${p.txn_id}`),
    el("details", {}, el("summary", {}, "Request body and headers"),
       el("pre", {}, p.body), el("pre", {}, JSON.stringify(p.headers, null, 2))),
  );
  setFlow("bank", "done", `${s.bank} signed`);
  await sleep(300);
  setFlow("matcher", "active", "POST " + url);

  let status = 0;
  try {
    const r = await fetch(url, { method: "POST", headers: p.headers, body: p.body, cache: "no-store" });
    status = r.status;
  } catch (e) {
    setFlow("matcher", "fail", "unreachable");
    return;
  }
  let res = null;
  for (let i = 0; i < 5; i++) {                      // the answer is in webhook_log by now; retry briefly
    res = await getJSON(`/test/api/result/${p.ref}`);
    if (res.ok) break;
    await sleep(400);
  }
  if (!res.ok) { setFlow("matcher", "fail", `HTTP ${status}: ${res.body.error}`); return; }
  const d = res.body;
  for (const step of STEPS.slice(1)) {
    const f = d.flow[step];
    setFlow(step, f.state, f.note);
    await sleep(350);
  }
  renderDecision(d);
  if (d.cash_receipt_id) loadDetail(d.cash_receipt_id);
  loadLog();
  loadReceipts();
}

// ------------------------------------------------------------------ decision panel
const MARK = { pass: "✔ pass", fail: "✘ fail", skip: "– skipped", not_reached: "· not reached" };

function renderDecision(d) {
  const read = d.receipts_read || [];
  const cand = new Set(d.candidate_ids || []);
  $("#decision").replaceChildren(
    el("div", { class: `verdict v-${d.decision || "none"}` },
      el("b", {}, d.decision || `HTTP ${d.http_status}`),
      el("span", { class: "muted" }, ` HTTP ${d.http_status}${d.mode ? ", " + d.mode + " mode" : ""}`),
      el("div", {}, d.reason || "")),
    el("table", { class: "checks" }, el("tbody", {}, (d.checks || []).map((c) =>
      el("tr", { class: c.state }, el("td", {}, c.check), el("td", {}, MARK[c.state] || c.state),
         el("td", {}, c.detail))))),
    el("p", {}, "Status: ", el("b", {}, d.status_before || "-"), " → ", el("b", {}, d.status_after || "-"),
       d.cash_receipt_id ? ` (receipt ${d.cash_receipt_id})` : ""),
    el("h3", {}, `Receipts read: ${read.length}`),
    read.length ? el("table", {}, el("thead", {}, el("tr", {},
        ["Receipt id", "Number", "Amount", "Status", "Cheque", "Deposit", "Candidate"].map((h) => el("th", {}, h)))),
      el("tbody", {}, read.map((r) => el("tr", { class: cand.has(r.cash_receipt_id) ? "cand" : "" },
        el("td", {}, r.cash_receipt_id), el("td", {}, r.receipt_number || "-"), el("td", { class: "num" }, r.amount),
        el("td", {}, r.status), el("td", {}, r.cheque_no || "-"), el("td", {}, r.deposit_date),
        el("td", {}, cand.has(r.cash_receipt_id) ? "yes" : ""))))) : null,
    d.trace && d.trace.length ? el("details", {}, el("summary", {}, "Matching trace"),
      el("ol", {}, d.trace.map((t) => el("li", {}, `${t.step}: [${t.remaining.join(", ")}]`)))) : null,
    el("details", {}, el("summary", {}, "Answer the bank got"), el("pre", {}, JSON.stringify(d.answer, null, 2))),
  );
}

// ------------------------------------------------------------------ receipt history
async function loadDetail(rid) {
  const box = $("#detail");
  box.replaceChildren(el("p", { class: "muted" }, `Reading receipt ${rid}…`));
  const { ok, body } = await getJSON(`/test/api/receipt/${encodeURIComponent(rid)}`);
  if (!ok) { box.replaceChildren(el("p", { class: "bad" }, body.error)); return; }
  if (!body.found) { box.replaceChildren(el("p", { class: "bad" }, body.error)); return; }
  const r = body.receipt;
  box.replaceChildren(
    el("p", {}, el("b", {}, `Receipt ${rid}`), ` ${r.receipt_number} · ${r.amount} · `,
       el("span", { class: `badge s-${r.status}` }, r.status),
       ` · deposit ${r.deposit_date} · use id ${r.use_id}`
       + (r.cheque_no ? ` · cheque ${r.cheque_no}` + (r.drawee_bank ? ` (${r.drawee_bank})` : "") : " · cash")
       + (r.comments ? ` · ${r.comments}` : "")),
    el("table", {}, el("thead", {}, el("tr", {},
        ["History id", "Status", "Current", "Trx date", "GL date", "Amount", "First posted", "Previous row",
         "GL account", "By", "Created"].map((h) => el("th", {}, h)))),
      el("tbody", {}, body.history.map((h) => el("tr", { class: h.current_record_flag === "Y" ? "cand" : "" },
        el("td", {}, h.cash_receipt_history_id), el("td", {}, h.status), el("td", {}, h.current_record_flag || "(null)"),
        el("td", {}, h.trx_date), el("td", {}, h.gl_date), el("td", { class: "num" }, h.amount),
        el("td", {}, h.first_posted_record_flag), el("td", {}, h.prv_stat_cash_receipt_hist_id || "-"),
        el("td", {}, h.account_code_combination_id), el("td", {}, h.by), el("td", {}, h.creation_date))))),
    (body.distributions || []).length ? el("table", {}, el("thead", {}, el("tr", {},
        ["Line id", "History id", "Type", "Dr", "Cr", "GL account"].map((h) => el("th", {}, h)))),
      el("tbody", {}, body.distributions.map((d) => el("tr", {},
        el("td", {}, d.line_id), el("td", {}, d.cash_receipt_history_id), el("td", {}, d.source_type),
        el("td", { class: "num" }, d.amount_dr || ""), el("td", { class: "num" }, d.amount_cr || ""),
        el("td", {}, d.code_combination_id))))) : null,
  );
}

// ------------------------------------------------------------------ webhook log
async function loadLog() {
  const { ok, body } = await getJSON("/test/api/log");
  const tbody = $("#log tbody");
  tbody.replaceChildren();
  if (!ok) { tbody.append(el("tr", {}, el("td", { colspan: 7, class: "bad" }, body.error))); return; }
  for (const e of body.entries) {
    tbody.append(el("tr", { class: e.cash_receipt_id ? "pick" : "" },
      el("td", {}, e.received_at), el("td", {}, e.bank), el("td", {}, e.txn_id || "-"),
      el("td", {}, e.http_status), el("td", {}, e.decision || "-"), el("td", {}, e.cash_receipt_id || "-"),
      el("td", { class: "reason" }, e.reason || "")));
    if (e.cash_receipt_id) tbody.lastChild.addEventListener("click", () => loadDetail(e.cash_receipt_id));
  }
}

$("#refresh").addEventListener("click", loadReceipts);
$("#reloadlog").addEventListener("click", loadLog);
if (!form.value_date.value) form.value_date.value = new Date().toISOString().slice(0, 10);
filterAccounts();
loadReceipts();
loadLog();
