// Lane health: what each session's context costs, its helpers, and what its money shipped. One question per tab:
// Context (every step re-reads the whole context, so a session at 160k pays about twice per step what one at 80k
// does), Helpers, Cost per shipped item, Workstreams. Data from /api/health and /api/workstreams (office/health.py);
// the meter on session rows comes with the snapshot (x.context) and the thresholds with snap.office.context_k.
import { esc, fmtTok, relTime, toast } from "./util.js";
import { icon } from "./icons.js";
import { money } from "./tokens.js";

export const DEFAULT_K = [120, 160];
export const HEALTH_TABS = [["context", "Context"], ["helpers", "Helpers"], ["cost", "Cost per shipped"], ["streams", "Workstreams"]];
const RANGES = [["today", "Today"], ["2", "Since yesterday"], ["7", "7 days"]];
const RANGE_WORD = { today: "today", 2: "since yesterday", 7: "in the last 7 days" };
const LEVEL = { ok: ["check", "Fine"], amber: ["alert", "High"], red: ["alert", "Very high"] };

// The level of a context, in tokens, against [amber, red] in thousands.
export function ctxLevel(now, k) {
  const [a, r] = k || DEFAULT_K;
  if (!now) return null;
  return now >= r * 1000 ? "red" : now >= a * 1000 ? "amber" : "ok";
}
// Tokens the context grows by per step, from a straight-line fit through its last values (null: too few to say).
export function ctxSlope(trend) {
  const y = (trend || []).filter(v => typeof v === "number");
  if (y.length < 3) return null;
  const n = y.length, mx = (n - 1) / 2, my = y.reduce((a, b) => a + b, 0) / n;
  let num = 0, den = 0;
  y.forEach((v, i) => { num += (i - mx) * (v - my); den += (i - mx) ** 2; });
  return Math.round(num / den);
}
// The meter's full scale: a quarter past red, so amber and red sit at fixed places whatever the model's window.
export const meterSpan = (now, k) => Math.max(((k || DEFAULT_K)[1] * 1000) * 1.25, now || 0);
export const kTok = (n) => (n == null ? "–" : n >= 1e6 ? (n / 1e6).toFixed(1) + "M" : Math.round(n / 1000) + "k");
const perStep = (s) => (s == null ? "" : Math.abs(s) < 500 ? "steady" : `${s > 0 ? "+" : "−"}${kTok(Math.abs(s))} a step`);
// "1 helper", "3 helpers"
const n = (v, one, many) => `${v} ${v === 1 ? one : many || one + "s"}`;

// The small meter on a session's row: its context in thousands, a bar to the window, and a word for the level.
export function ctxChip(x, k, opts = {}) {
  const c = x && x.context;
  if (!c || !c.now) return "";
  const lvl = ctxLevel(c.now, k), win = Math.max(c.window || 200000, c.now), pc = Math.min(100, c.now / meterSpan(c.now, k) * 100);
  const sl = ctxSlope(c.trend), [ic, word] = LEVEL[lvl];
  const title = `Context ${kTok(c.now)} (${Math.round(c.now / win * 100)}% of its ${kTok(win)} window): every step re-reads it. ${word}: amber from ${(k || DEFAULT_K)[0]}k, red from ${(k || DEFAULT_K)[1]}k.`
    + `${c.steps ? ` ${c.steps} steps so far.` : ""}${sl != null ? ` ${perStep(sl)[0].toUpperCase() + perStep(sl).slice(1)} lately.` : ""}`;
  return `<span class="ctxm lv-${lvl}${opts.compact ? " compact" : ""}" title="${esc(title)}">${lvl !== "ok" ? icon(ic, 12) : ""}<b>${kTok(c.now)}</b><span class="ctxm-bar"><i style="width:${pc.toFixed(1)}%"></i></span></span>`;
}

// A 12-point line of the context's last values, with the amber and red lines behind it when they are in range.
export function sparkline(values, k, w = 96, h = 26) {
  const y = (values || []).filter(v => typeof v === "number");
  if (y.length < 2) return `<span class="hl-spark empty" style="width:${w}px"></span>`;
  const [a, r] = (k || DEFAULT_K).map(v => v * 1000);
  const lo = Math.min(...y) * 0.95, hi = Math.max(Math.max(...y) * 1.05, lo + 1);
  const Y = (v) => (h - 3 - (v - lo) / (hi - lo) * (h - 6)).toFixed(1), X = (i) => (2 + i / (y.length - 1) * (w - 4)).toFixed(1);
  const rule = (v, cls) => (v > lo && v < hi ? `<line class="${cls}" x1="0" x2="${w}" y1="${Y(v)}" y2="${Y(v)}"/>` : "");
  return `<svg class="hl-spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="Context over its last ${y.length} steps, ${kTok(y[0])} to ${kTok(y[y.length - 1])}">
    <title>Last ${y.length} steps: ${y.map(kTok).join(", ")}</title>${rule(a, "amb")}${rule(r, "red")}
    <polyline points="${y.map((v, i) => `${X(i)},${Y(v)}`).join(" ")}"/><circle cx="${X(y.length - 1)}" cy="${Y(y[y.length - 1])}" r="2.5"/></svg>`;
}

const tile = (v, label, extra = "") => `<div class="tile ${extra}"><div class="v">${v}</div><div class="tk">${extra ? icon("alert", 12) : ""}${label}</div></div>`;
const bar = (f, cls = "") => `<span class="hl-bar ${cls}"><i style="width:${(Math.max(0, Math.min(1, f || 0)) * 100).toFixed(1)}%"></i></span>`;

// "Save and restart" on one session: a lane writes its STATE, ends its turn and starts again fresh; a terminal session
// is asked to write its notes and end its turn. The button carries [seat, id, is a lane, name].
export function restartButton(seat, id, lane, name) {
  return `<button class="btn sm ghost" data-hl-restart="${esc(JSON.stringify([seat, id, !!lane, name || "this session"]))}" title="Ask it to write its STATE file and end its turn${lane ? "; its lane starts again fresh from STATE" : ""}">${icon("refresh", 14)}${lane ? "Save and restart" : "Ask to save notes"}</button>`;
}
export function bindRestart(root, app, done) {
  root.querySelectorAll("[data-hl-restart]").forEach(b => b.addEventListener("click", async () => {
    const [seat, id, lane, name] = JSON.parse(b.dataset.hlRestart);
    const what = lane ? "Its lane then starts again fresh from STATE." : "A terminal session then waits for you to start it again.";
    if (!confirm(`Ask ${name} to write its STATE file now and end its turn? ${what} Nothing is stopped by force.`)) return;
    b.disabled = true;
    try {
      const r = await app.post("/api/health/restart", { seat, id });
      toast(r.restart ? `Asked ${name} to save its notes. Its lane starts fresh when it ends its turn.` : `Asked ${name} to save its notes and end its turn.`, "good");
      if (done) done();
    } catch (e) { toast(e.message, "bad"); b.disabled = false; }
  }));
}

let pendingTab = null;
export function renderHealth(el, app) {
  const p = app.prefs(), tabs = app.healthTabs ? app.healthTabs() : HEALTH_TABS;
  const tab = tabs.some(([t]) => t === p.hlTab) ? p.hlTab : "context", rng = RANGES.some(([r]) => r === p.hlRange) ? p.hlRange : "2";
  const wsDays = p.hlWsRange === "30" ? "30" : "7";
  const snap = app.snap(), k = (snap.office && snap.office.context_k) || DEFAULT_K;
  const d = tab === "streams" ? app.workstreamsCache(wsDays) : app.healthCache(rng);
  const ranges = tab === "streams" ? [["7", "7 days"], ["30", "30 days"]] : RANGES, on = tab === "streams" ? wsDays : rng;
  const head = `<div class="tp-head"><div class="grow"><h3>Lane health</h3><p>What each session's context costs, and what its money shipped, at API list prices.</p></div>
    ${tabs.length < 2 ? "" : `<div class="seg-ctl" role="tablist" aria-label="Lane health">`}${tabs.length < 2 ? "" : tabs.map(([t, l]) => `<button role="tab" aria-selected="${t === tab}" data-hl-tab="${t}" class="${t === tab ? "on" : ""}">${l}</button>`).join("") + "</div>"}
    <div class="seg-ctl sm" role="group" aria-label="Range">${ranges.map(([r, l]) => `<button data-hl-range="${r}" class="${r === on ? "on" : ""}">${l}</button>`).join("")}</div></div>`;
  let body;
  if (!d) body = `<div class="skeleton" style="width:40%"></div><div class="skeleton"></div><div class="skeleton" style="width:70%"></div>`;
  else if (tab === "context") body = contextTab(d, k, app);
  else if (tab === "helpers") body = helpersTab(d, rng);
  else if (tab === "cost") body = costTab(d, rng, app);
  else body = streamsTab(d);
  el.innerHTML = `<div class="view-card hl">${head}${d && d.scanning ? `<p class="hint">Reading the transcripts for the first time: the numbers grow until it is done.</p>` : ""}${body}</div>`;
  el.querySelectorAll("[data-hl-tab]").forEach(b => b.addEventListener("click", () => { pendingTab = b.dataset.hlTab; app.setPref("hlTab", b.dataset.hlTab); app.setView("health"); }));
  el.querySelectorAll("[data-hl-range]").forEach(b => b.addEventListener("click", () => { app.setPref(tab === "streams" ? "hlWsRange" : "hlRange", b.dataset.hlRange); app.setView("health"); }));
  el.querySelectorAll("[data-hl-open]").forEach(b => b.addEventListener("click", () => { const [s, id] = b.dataset.hlOpen.split("|"); app.go({ kind: "session", seat: s, id }); }));
  bindRestart(el, app, () => app.healthCache(rng, true));
  if (pendingTab) { const t = el.querySelector(`[data-hl-tab="${pendingTab}"]`); if (t) t.focus({ preventScroll: true }); pendingTab = null; }
}

function who(r, app) {
  const hidden = app.privacy() && !r.lane;
  const name = hidden ? "A terminal session" : r.name || r.project || r.id.slice(0, 8);
  const sub = [r.seat_label, r.workstream && r.workstream !== "Other" ? r.workstream : hidden ? null : r.project].filter(Boolean).join(" · ");
  const nm = r.live ? `<button class="linkish" data-hl-open="${esc(r.seat)}|${esc(r.id)}" title="Open its chat">${esc(name)}</button>` : `<span>${esc(name)}</span>`;
  return `<span class="hl-who">${nm}<small>${esc(sub)}</small></span>`;
}

function contextTab(d, k, app) {
  const live = (d.sessions || []).filter(r => r.live && (r.state === "working" || r.state === "waiting"));
  const withCtx = live.filter(r => r.context).sort((a, b) => b.context.now - a.context.now);
  const above = (t) => withCtx.filter(r => r.context.now >= t * 1000).length;
  const span = meterSpan(Math.max(0, ...withCtx.map(r => r.context.now)), k);   // one scale for every row: they compare
  const mid = withCtx.length ? withCtx.map(r => r.context.now).sort((a, b) => a - b)[Math.floor(withCtx.length / 2)] : null;
  const tiles = `<div class="tiles hl-tiles">${tile(live.length, "working now")}${tile(above(k[0]), `above ${k[0]}k`, above(k[0]) ? "warn" : "")}${tile(above(k[1]), `above ${k[1]}k`, above(k[1]) ? "bad" : "")}${tile(kTok(mid), "typical context")}</div>`;
  const rows = withCtx.map(r => {
    const c = r.context, sl = ctxSlope(c.trend), [ic, word] = LEVEL[c.level];
    const can = r.restart && c.level !== "ok";
    const act = r.asked_at ? `<span class="hint" title="Asked to save its notes">${icon("check", 13)}Asked ${esc(relTime(r.asked_at))}</span>`
      : can ? restartButton(r.seat, r.id, r.restart.lane, r.name) : "";
    return `<div class="hl-row">${who(r, app)}
      <span class="hl-meter lv-${c.level}" title="${esc(`${kTok(c.now)} of a ${kTok(c.window || 200000)} window. Amber from ${k[0]}k, red from ${k[1]}k.`)}"><span class="hl-track" style="--a:${(k[0] * 1000 / span * 100).toFixed(1)}%;--r:${(k[1] * 1000 / span * 100).toFixed(1)}%"><i style="width:${(c.now / span * 100).toFixed(1)}%"></i></span>
        <span class="hl-val"><b>${kTok(c.now)}</b>${c.level !== "ok" ? `<em>${icon(ic, 12)}${word}</em>` : ""}</span></span>
      ${sparkline(c.trend, k)}
      <span class="hl-num"><b>${perStep(sl) || "–"}</b><small>${n(c.steps || 0, "step")}</small></span>
      <span class="hl-num"><b>${money(r.usd)}</b><small>${esc(RANGE_WORD[d.range] || "")}</small></span>
      <span class="hl-act">${act}</span></div>`;
  }).join("");
  const none = `<div class="muted hl-empty">${icon("coffee", 18)}Nobody is working right now.</div>`;
  const auto = d.settings && d.settings.auto_restart;
  return `${tiles}<div class="hl-list">${rows || none}</div>
    <p class="hint hl-note">Every step re-reads the whole context from the cache, so a step at 160k costs about twice one at 80k. "Save and restart" asks a session to write its STATE file and end its turn; an office lane then starts again fresh from STATE. Nothing is stopped by force.
    Automatic restart is <b>${auto ? "on" : "off"}</b>${auto ? ": each office lane past red is asked once" : ""} (Settings).</p>`;
}

function helpersTab(d, rng) {
  const rows = (d.sessions || []).filter(r => r.helpers && r.helpers.count).sort((a, b) => b.helpers.count - a.helpers.count);
  const max = (d.settings && d.settings.max_helpers) || 10;
  const total = rows.reduce((a, r) => a + r.helpers.count, 0), many = rows.filter(r => r.helpers.flags.includes("many")).length;
  const big = rows.reduce((a, r) => a + r.helpers.big_reads, 0);
  const tok = rows.reduce((a, r) => a + r.tokens, 0), helperTok = rows.reduce((a, r) => a + r.tokens * (r.helper_share || 0), 0);
  const tiles = `<div class="tiles hl-tiles">${tile(total, "helpers started")}${tile(tok ? Math.round(helperTok / tok * 100) + "%" : "–", "of these sessions' tokens")}${tile(many, `sessions with more than ${max}`, many ? "warn" : "")}${tile(big, "Opus or Fable helpers that only read", big ? "warn" : "")}</div>`;
  const body = rows.map(r => {
    const h = r.helpers, models = Object.entries(h.models).sort((a, b) => b[1] - a[1]).map(([m, c]) => `${c} ${m === "?" ? "unknown" : m}`).join(" · ");
    const flags = (h.flags.includes("many") ? `<span class="pill warn">${icon("alert", 12)}More than ${max}</span>` : "")
      + (h.big_reads ? `<span class="pill warn" title="Helpers on Opus or Fable that only read (an explorer, or no edits at all): a Sonnet helper reads for a fraction of the price">${icon("alert", 12)}${h.big_reads} on Opus/Fable, only reading</span>` : "");
    return `<tr><td>${esc(r.name || r.project || r.id.slice(0, 8))}<small class="muted"> ${esc(r.workstream || "")}</small></td><td class="num"><b>${h.count}</b></td><td>${esc(models)}</td>
      <td class="num">${r.helper_share != null ? `${bar(r.helper_share)} ${Math.round(r.helper_share * 100)}%` : "–"}</td><td>${flags}</td></tr>`;
  }).join("");
  return `${tiles}${rows.length ? `<div class="table-scroll"><table class="league hl-table"><thead><tr><th>Session</th><th class="num">Helpers</th><th>Models</th><th class="num">Share of its tokens</th><th></th></tr></thead><tbody>${body}</tbody></table></div>`
    : `<div class="muted hl-empty">No helpers ${esc(RANGE_WORD[rng])}.</div>`}
    <p class="hint hl-note">A helper (subagent) starts with an empty context and reads what it needs; many of them, or readers on the biggest model, add up fast. Counted from the helpers' own files; the share is of the session's whole life.</p>`;
}

function shippedWords(s) {
  const parts = [s.commits && n(s.commits, "commit"), s.prs_merged && n(s.prs_merged, "PR merged", "PRs merged"), s.reports && n(s.reports, "report")].filter(Boolean);
  return parts.join(" · ") || "nothing";
}

function costTab(d, rng, app) {
  const t = d.totals || {}, burned = d.burned || [];
  const burnUsd = burned.reduce((a, r) => a + r.usd, 0);
  const tiles = `<div class="tiles hl-tiles">${tile(money(t.usd || 0), `list price ${esc(RANGE_WORD[rng])}`)}${tile(t.items || 0, "shipped items")}${tile(t.usd_per_item != null ? money(t.usd_per_item) : "–", "per shipped item")}${tile(burned.length ? money(burnUsd) : "$0", n(burned.length, "session") + " shipped nothing", burned.length ? "bad" : "")}</div>`;
  const top = (d.sessions || []).filter(r => r.usd > 0).sort((a, b) => b.usd - a.usd).slice(0, 15);
  const maxUsd = Math.max(1, ...top.map(r => r.usd));
  const row = (r) => `<tr><td>${who(r, app)}</td><td class="num">${bar(r.usd / maxUsd)} <b>${money(r.usd)}</b></td><td>${esc(shippedWords(r.shipped))}</td>
    <td class="num">${r.usd_per_item != null ? `<b>${money(r.usd_per_item)}</b>` : `<span class="muted">–</span>`}</td></tr>`;
  const burnBlock = burned.length ? `<h4 class="hl-h">${icon("alert", 15)}Burned a lot, shipped nothing</h4>
    <p class="hint">At least ${money((d.settings && d.settings.burn_usd) || 50)} ${esc(RANGE_WORD[rng])}, with no commit, merged PR or report. Some work ships nothing on purpose (research, reviews): worth a look, not a verdict.</p>
    <div class="table-scroll"><table class="league hl-table"><thead><tr><th>Session</th><th class="num">List price</th><th>Helpers</th></tr></thead><tbody>${burned.map(r => `<tr><td>${who(r, app)}</td><td class="num"><b>${money(r.usd)}</b></td><td>${r.helpers ? n(r.helpers.count, "helper") : "–"}</td></tr>`).join("")}</tbody></table></div>` : "";
  return `${tiles}<h4 class="hl-h">Most expensive ${esc(RANGE_WORD[rng])}</h4>
    ${top.length ? `<div class="table-scroll"><table class="league hl-table"><thead><tr><th>Session</th><th class="num">List price</th><th>Shipped</th><th class="num">Per item</th></tr></thead><tbody>${top.map(row).join("")}</tbody></table></div>` : `<div class="muted hl-empty">No spend ${esc(RANGE_WORD[rng])}.</div>`}
    ${burnBlock}<p class="hint hl-note">A shipped item is a commit, a merged pull request or a report marked done. List price is what the same tokens would cost on the API; the plans pay far less.</p>`;
}

function streamsTab(d) {
  if (!d.configured) {
    return `<div class="hl-empty-card">${icon("layers", 22)}<h4>No workstreams yet</h4><p class="hint">Group sessions by their project folder's name in <code>${esc(d.file || "workstreams.json")}</code>. Rules are globs, tried in order (the most specific first); everything else is "Other". A weekly target in dollars is optional.</p>
      <pre class="hl-pre">{"workstreams": [
  {"name": "Fix lanes", "match": ["wt-fix-*"], "weekly_usd": 500},
  {"name": "Everything in app", "match": ["wt-app-*", "app"]}
]}</pre></div>`;
  }
  const rows = d.rows || [], max = Math.max(1, ...rows.map(r => r.usd));
  const delta = (r) => {
    if (!r.last_week_usd) return r.week_usd ? `<span class="muted">new</span>` : `<span class="muted">–</span>`;
    const pc = Math.round((r.week_usd - r.last_week_usd) / r.last_week_usd * 100);
    return `<span class="hl-delta ${pc > 0 ? "up" : "down"}" title="${money(r.week_usd)} this week (from Monday) against ${money(r.last_week_usd)} on the same days last week">${pc > 0 ? "▲" : "▼"} ${Math.abs(pc)}%</span>`;
  };
  const target = (r) => (r.weekly_usd ? `<span class="hl-target" title="${money(r.week_usd)} of ${money(r.weekly_usd)} this week">${bar(r.progress, r.progress >= 1 ? "over" : r.progress >= 0.8 ? "near" : "")}<small>${Math.round(r.progress * 100)}% of ${money(r.weekly_usd)}</small></span>` : `<span class="muted">–</span>`);
  const targets = rows.some(r => r.weekly_usd);
  return `<div class="table-scroll"><table class="league hl-table"><thead><tr><th>Workstream</th><th class="num">List price</th><th class="num">Share</th><th class="num">Tokens</th><th class="num">Per shipped item</th><th class="num">This week vs last</th>${targets ? "<th>Weekly target</th>" : ""}</tr></thead>
    <tbody>${rows.map(r => `<tr><td><b>${esc(r.name)}</b><small class="muted"> ${n(r.sessions, "session")}</small></td><td class="num">${bar(r.usd / max)} <b>${money(r.usd)}</b></td><td class="num">${Math.round(r.share * 100)}%</td>
      <td class="num">${fmtTok(r.tokens)}</td><td class="num">${r.usd_per_item != null ? money(r.usd_per_item) : `<span class="muted" title="Nothing shipped">–</span>`}</td><td class="num">${money(r.week_usd)} ${delta(r)}</td>${targets ? `<td>${target(r)}</td>` : ""}</tr>`).join("")}</tbody></table></div>
    <p class="hint hl-note">Rules come from <code>${esc(d.file)}</code>, tried in order${targets ? "" : `; add <code>"weekly_usd"</code> to a rule for a weekly target`}. This week runs from Monday (${esc(d.week_from || "")}) and is set against the same days last week.</p>`;
}
