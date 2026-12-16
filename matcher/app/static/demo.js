// Demo page for the Payment Clearing matcher. No framework, no storage: everything shown
// comes from the server. Text is always set with textContent (never parsed as HTML).
"use strict";

const $ = (sel) => document.querySelector(sel);
const STEPS = ["bank", "matcher", "oracle", "gl", "salesforce"];
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function el(tag, props, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") n.className = v;
    else if (k === "on") for (const [ev, fn] of Object.entries(v)) n.addEventListener(ev, fn);
    else if (v !== null && v !== undefined) n.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

async function getJSON(url, opts) {
  const r = await fetch(url, Object.assign({ cache: "no-store" }, opts));
  let body = null;
  try { body = await r.json(); } catch (e) { body = { error: `HTTP ${r.status}` }; }
  return { status: r.status, ok: r.ok, body };
}

// ------------------------------------------------------------------ flow diagram
function setFlow(step, state, note) {
  const box = $(`#flow-${step}`);
  box.className = `box ${state || ""}`;
  box.querySelector("small").textContent = note || "";
}
function resetFlow() { STEPS.forEach((s) => setFlow(s, "", "")); }

// ------------------------------------------------------------------ REMITTED list
async function loadRemitted() {
  const totals = $("#totals");
  const tbody = $("#remitted tbody");
  totals.textContent = "Loading from Oracle…";
  const { ok, body } = await getJSON("/demo/api/remitted");
  tbody.replaceChildren();
  if (!ok) { totals.replaceChildren(el("span", { class: "bad" }, body.error)); return; }
  totals.replaceChildren(
    el("span", { class: "stat" }, el("b", {}, body.count.toLocaleString()), " REMITTED in the org"),
    el("span", { class: "stat" }, "total ", el("b", {}, body.total_text)),
    el("span", { class: "stat" }, el("b", {}, body.configured.toLocaleString()),
       " on accounts in BANK_ACCOUNTS: ", el("b", {}, body.configured_total_text)),
    body.shown < body.count ? el("span", { class: "stat muted" }, `showing the oldest ${body.shown}`) : null,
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
      el("td", { class: "num" + (r.days_waiting > 3 ? " late" : "") }, r.days_waiting));
    tr.addEventListener("click", () => { if (usable) prefill(r); loadOracle(r.cash_receipt_id); });
    tbody.append(tr);
  }
}

// ------------------------------------------------------------------ the form
const form = $("#send");
function filterAccounts() {
  const bank = form.bank.value;
  const opts = [...form.use_id.options].filter((o) => o.value);
  let visible = [];
  for (const o of opts) {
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
  form.scenario.value = "clean";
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
  const req = {
    bank: form.bank.value, use_id: form.use_id.value || null, amount: form.amount.value,
    cheque_no: form.cheque_no.value, value_date: form.value_date.value, scenario: form.scenario.value,
  };
  const signed = await getJSON("/demo/api/sign", {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(req),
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
  sent.replaceChildren(
    el("p", {}, el("b", {}, `${s.scenario_label}: `),
       `${s.txn_type} ${s.amount} to ${s.bank} ${s.account}, cheque ${s.cheque_no || "-"}, value date ${s.value_date}`,
       s.note ? el("span", { class: "muted" }, ` (${s.note})`) : null),
    el("p", { class: "muted" }, `POST ${p.url}  txn ${p.txn_id}`),
    el("details", {}, el("summary", {}, "Request body"), el("pre", {}, p.body)),
  );
  setFlow("bank", "done", `${s.bank} signed`);
  await sleep(300);
  setFlow("matcher", "active", "POST " + p.url);

  let status = 0;
  try {
    const r = await fetch(p.url, { method: "POST", headers: p.headers, body: p.body, cache: "no-store" });
    status = r.status;
  } catch (e) {
    setFlow("matcher", "fail", "unreachable");
    return;
  }
  const res = await getJSON(`/demo/api/result/${encodeURIComponent(p.txn_id)}`);
  if (!res.ok) { setFlow("matcher", "fail", `HTTP ${status}`); return; }
  const d = res.body;
  for (const step of STEPS.slice(1)) {
    const f = d.flow[step];
    setFlow(step, f.state, f.note);
    await sleep(350);
  }
  renderDecision(d);
  if (d.cash_receipt_id) loadOracle(d.cash_receipt_id);
  loadLog();
  if (d.decision === "cleared") loadRemitted();
}

// ------------------------------------------------------------------ decision panel
const MARK = { pass: "✔ pass", fail: "✘ fail", skip: "– skipped", not_reached: "· not reached" };

function renderDecision(d) {
  const box = $("#decision");
  const read = d.receipts_read || [];
  const cand = new Set(d.candidate_ids || []);
  box.replaceChildren(
    el("div", { class: `verdict v-${d.decision || "none"}` },
      el("b", {}, d.decision || `HTTP ${d.http_status}`),
      d.mode ? el("span", { class: "muted" }, ` ${d.mode} mode`) : null,
      el("div", {}, d.reason || "")),
    el("table", { class: "checks" }, el("tbody", {}, (d.checks || []).map((c) =>
      el("tr", { class: c.state }, el("td", {}, c.check), el("td", {}, MARK[c.state] || c.state),
         el("td", {}, c.detail))))),
    el("p", {}, "Status: ", el("b", {}, d.status_before || "-"), " → ", el("b", {}, d.status_after || "-"),
       d.cash_receipt_id ? ` (receipt ${d.cash_receipt_id})` : ""),
    el("h3", {}, `Receipts read from Oracle: ${read.length}`),
    read.length ? el("table", {}, el("thead", {}, el("tr", {},
        ["Receipt id", "Number", "Amount", "Status", "Cheque", "Deposit", "Candidate"].map((h) => el("th", {}, h)))),
      el("tbody", {}, read.map((r) => el("tr", { class: cand.has(r.cash_receipt_id) ? "cand" : "" },
        el("td", {}, r.cash_receipt_id), el("td", {}, r.receipt_number || "-"), el("td", { class: "num" }, r.amount),
        el("td", {}, r.status), el("td", {}, r.cheque_no || "-"), el("td", {}, r.deposit_date),
        el("td", {}, cand.has(r.cash_receipt_id) ? "yes" : ""))))) : null,
    d.trace && d.trace.length ? el("details", {}, el("summary", {}, "Matching trace"),
      el("ol", {}, d.trace.map((t) => el("li", {}, `${t.step}: [${t.remaining.join(", ")}]`)))) : null,
  );
}

// ------------------------------------------------------------------ Oracle detail
function oracleSide(title, o) {
  const side = el("div", { class: "side" }, el("h3", {}, title));
  if (!o.found) { side.append(el("p", { class: "bad" }, o.error)); return side; }
  const r = o.receipt;
  side.append(el("p", {}, `${r.receipt_number} · ${r.amount} · `, el("b", {}, r.status),
    ` · deposit ${r.deposit_date} · ${r.bank ? r.bank + " " + r.account : "use id " + r.use_id}`
    + (r.cheque_no ? ` · cheque ${r.cheque_no}` : "")));
  side.append(el("h4", {}, "AR_CASH_RECEIPT_HISTORY_ALL"));
  if (o.history_error) side.append(el("p", { class: "bad" }, o.history_error));
  else side.append(el("table", {}, el("thead", {}, el("tr", {},
      ["History id", "Status", "Current", "Trx date", "GL date", "Amount"].map((h) => el("th", {}, h)))),
    el("tbody", {}, o.history.map((h) => el("tr", { class: h.current_record_flag === "Y" ? "cand" : "" },
      el("td", {}, h.cash_receipt_history_id), el("td", {}, h.status), el("td", {}, h.current_record_flag || "-"),
      el("td", {}, h.trx_date || "-"), el("td", {}, h.gl_date || "-"), el("td", { class: "num" }, h.amount))))));
  side.append(el("h4", {}, "AR_DISTRIBUTIONS_ALL (source_table CRH)"));
  if (o.distributions_error) side.append(el("p", { class: "bad" }, o.distributions_error));
  else if (!o.distributions.length) side.append(el("p", { class: "muted" }, "No lines."));
  else side.append(el("table", {}, el("thead", {}, el("tr", {},
      ["History id", "Source type", "Dr", "Cr", "CCID"].map((h) => el("th", {}, h)))),
    el("tbody", {}, o.distributions.map((x) => el("tr", {},
      el("td", {}, x.cash_receipt_history_id), el("td", {}, x.source_type),
      el("td", { class: "num" }, x.amount_dr || ""), el("td", { class: "num" }, x.amount_cr || ""),
      el("td", {}, x.code_combination_id))))));
  return side;
}

async function loadOracle(rid) {
  const box = $("#oracle");
  box.replaceChildren(el("p", { class: "muted" }, `Reading receipt ${rid} from Oracle…`));
  const { ok, body } = await getJSON(`/demo/api/oracle/${encodeURIComponent(rid)}`);
  if (!ok) { box.replaceChildren(el("p", { class: "bad" }, body.error)); return; }
  box.replaceChildren(oracleSide(`Receipt ${rid}`, body.receipt),
                      oracleSide(`Reference ${body.reference.cash_receipt_id}`, body.reference));
}

// ------------------------------------------------------------------ session log
async function loadLog() {
  const { ok, body } = await getJSON("/demo/api/log");
  const tbody = $("#log tbody");
  tbody.replaceChildren();
  if (!ok) return;
  for (const e of body.entries) {
    tbody.append(el("tr", {}, el("td", {}, e.time), el("td", {}, e.txn_id), el("td", {}, e.scenario_label),
      el("td", {}, e.bank), el("td", {}, e.account), el("td", { class: "num" }, e.amount),
      el("td", {}, e.cheque_no || "-"), el("td", {}, e.http_status === null ? "…" : e.http_status),
      el("td", {}, e.decision || "-"), el("td", {}, e.cash_receipt_id || "-"),
      el("td", {}, e.status_before ? `${e.status_before} → ${e.status_after}` : "-")));
  }
}

$("#refresh").addEventListener("click", loadRemitted);
if (!form.value_date.value) form.value_date.value = new Date().toISOString().slice(0, 10);
filterAccounts();
loadRemitted();
loadLog();
