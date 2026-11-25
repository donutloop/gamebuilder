/* The cockpit's front end — one file, no library, no build step, no network.

Why it is written this way (and not with a framework): this document is served by a stdlib HTTP
server on a headless Spark, over SSH, sometimes with no internet at all. The tests say so out loud
(`tests/test_ui_web.py`): no external script tag, no CDN, no remote font and no absolute
URL of any kind but the loopback address and the SVG namespace. A framework would buy componentisation and reactivity, so
those two things are implemented here in ~35 lines instead — signals, subscribers, keyed list
updates — while everything a framework would have brought (a compiler, a bundler, a package tree, a
generated document nobody read) is exactly what this panel is not allowed to have.

The component contract, so the rules survive whoever edits this file next:

* **components read state, they never fetch it.** One `pollState()` and one `pollLive()` own the two
  signals; a component that started its own request would be a second source of truth for a number
  the panel already promises came from the lane that measured it.
* **no command vocabulary lives here.** Keys, steps, commands and labels all arrive from the server's
  tables (`/api/state`), because the CLI parser owns that vocabulary and a page that kept its own copy
  would drift from it — which is how a button once shipped a flag argparse had never heard of.
* **informative, never interruptive.** Nothing here opens a dialog, steals focus, scrolls the page or
  animates without a *fact* saying a role session is open (`live.animate`, which the panel computes
  from the run's own beat). Follow mode pauses when you scroll away and waits for you to ask.
* **the only thing a click may send is a key or a step number** — `POST /api/action`. Copying a
  command puts it on the clipboard; there is no path from this file to a command line.
*/

/* ── the reactive core: signals, subscribers, batched repaint ─────────────────────────────── */
function signal(initial) {
  let value = initial; const subs = new Set();
  return {
    get: () => value,
    set(next) {
      if (next === value) return;                      // same bytes: no repaint, no flicker
      value = next;
      for (const fn of [...subs]) { try { fn(value) } catch (e) { console.debug("panel", e) } }
    },
    watch(fn) { subs.add(fn); try { fn(value) } catch (e) { console.debug("panel", e) }
                return () => subs.delete(fn) }
  };
}
const STATE = signal({}), LIVE = signal(null), BUSY = signal(false), TICK = signal(0);
let PLAIN = {}, ACT = [], STEP = 0, FETCHED = Date.now();

/* ── transport ─────────────────────────────────────────────────────────────────────────────── */
const TOK = new URLSearchParams(location.search).get("token") || "";
const HDR = { "Content-Type": "application/json", "X-GB-Token": TOK };
const el = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c]));
const num = n => Number(n || 0).toLocaleString("en-US");
const busy = () => BUSY.get();

/* one state, two vocabularies: the same rows, relabelled for whoever is looking */
function plain(t) { let o = String(t ?? ""); for (const k in PLAIN)
  o = o.split(new RegExp(k, "gi")).join(PLAIN[k]); return o }
async function get(p) { const r = await fetch(p, { headers: HDR }); const j = await r.json();
  if (!r.ok) throw new Error(plain(j.refused || ("http " + r.status))); return j }
async function post(b) { const r = await fetch("/api/action", { method: "POST", headers: HDR,
  body: JSON.stringify(b) }); const j = await r.json();
  if (!r.ok) throw new Error(plain(j.refused || ("http " + r.status))); return j }
function toast(m, bad) { const t = el("toast"); t.textContent = m; t.className = "toast show" + (bad ? " bad" : "");
  clearTimeout(toast._); toast._ = setTimeout(() => t.className = "toast", 6000) }
function say(txt, meta) { el("status").innerHTML = esc(txt) + (meta ? `<em>${esc(meta)}</em>` : "") }
function toggleDev() { const on = document.body.classList.toggle("dev");
  el("devbtn").setAttribute("aria-pressed", on ? "true" : "false");
  localStorage.setItem("gb-dev", on ? "1" : "0") }
/* a duration a person can read at a glance: 8.4s, then 2m 13s, then 1h 04m */
function dur(s) { s = Math.max(0, Number(s) || 0);
  return s < 60 ? (s < 10 ? s.toFixed(1) : Math.round(s)) + "s"
       : s < 3600 ? Math.floor(s / 60) + "m " + String(Math.round(s % 60)).padStart(2, "0") + "s"
       : Math.floor(s / 3600) + "h " + String(Math.floor(s % 3600 / 60)).padStart(2, "0") + "m" }

/* ── the guided flow: the first unfinished step is the only thing the hero asks ────────────── */
function currentStep() { const j = (STATE.get() || {}).journey || [];
  const open = i => j.findIndex(s => (i === "false" ? s.done === false : s.done === null) && !s.optional);
  const a = open("false"); if (a >= 0) return a; const b = open("null");
  return b >= 0 ? b : Math.max(0, j.length - 1) }
function showStep(i) {
  const S = STATE.get(); STEP = i; const st = (S.journey || [])[i] || {};
  el("ask").textContent = st.ask || "";
  el("answer").style.display = st.needs_text ? "" : "none";
  if (st.needs_text) el("answer").placeholder=st.hint||"type it…";
  el("go").textContent = busy() ? "Building…" : (st.button || "Nothing left to press");
  el("go").disabled = busy() || !st.has_button;
  el("why").textContent = st.has_button ? (st.why || "") : (st.manual || st.why || "");
  el("steps").innerHTML = (S.journey || []).map((x, k) => `<button class="stp" data-d="${
    x.done === true ? 1 : (x.done === null ? "unk" : (k === STEP ? "now" : "0"))}" onclick="showStep(${k})">
    <span class="m">${x.done === true ? "✓" : x.done === null ? "?" : (k === STEP ? "▸" : k + 1)}</span>${esc(x.ask)}</button>`).join("") }
function drawHero() {
  const S = STATE.get(), v = LIVE.get() || {};
  showStep(currentStep());
  el("title").textContent = (S.studio && S.studio.title) || String(S.workspace || "").split("/").pop() || "your game";
  const m = S.momentum || {};
  // the agent is the actor. While the journal says a role session is open, the panel does not offer a
  // second build: one session at a time is the product invariant, and a button that queued a second
  // run against the same project would contend with the one that is already going. The
  // operator's move while the loop drives is the steer box in the band, not the big button.
  if (v.phase === "running") {
    el("go").disabled = true; el("go").textContent = "Building…";
    el("why").textContent = "the team is already building this — say something below if it is off "
      + "course; it lands at the next seam instead of cutting the step in flight";
    el("eyebrow").textContent = "the team is driving" + (((v.mission || {}).objective) ? " · " + (v.mission).objective : "");
    return
  }
  el("eyebrow").textContent = m.available ? `making a game · ${m.shipped || 0} things shipped` : "making a game" }
async function press() {
  const v = LIVE.get() || {};
  if (v.phase === "running") {                         // the navigator does not start a second run
    toast("the team is already building — tell it something instead", true); return }
  const st = ((STATE.get() || {}).journey || [])[STEP] || {}; if (!st.has_button || busy()) return;
  BUSY.set(true); showStep(STEP);
  say(st.button + " …", "a real build takes a few minutes on this box — you can come back");
  try { const r = await post({ step: STEP, text: st.needs_text ? el("answer").value : "" });
    say(r.exit === 0 ? "done — the panels below changed" : ("that did not work: " + r.status),
        "exit " + r.exit + " · " + r.secs + "s");
    toast(r.exit === 0 ? plain(r.status) : r.status, r.exit !== 0) }
  catch (e) { say(plain(e.message)); toast(plain(e.message), true) }
  finally { BUSY.set(false); pollState() } }

/* ── the four things a person reads, in their words ────────────────────────────────────────── */
function card(title, body, foot) { return `<section class="card"><h3>${esc(title)}</h3>${
  body || '<span class="chip unk">nobody has looked at this yet</span>'}${foot || ""}</section>` }
function row(k, v) { return `<div class="row"><dt>${esc(plain(k))}</dt><dd>${esc(v)}</dd></div>` }
function rowsOf(name) { const S = STATE.get(); const s = (S.sections || {})[name]; if (!s || !s.ok) return "";
  return Object.entries(s.rows || {}).slice(0, 6).map(([k, v]) => row(k, v)).join("") }
function ladder() { const a = (STATE.get() || {}).ascent || {}, r = a.rungs || []; if (!r.length) return "";
  const unk = r.filter(x => x.state === "unknown").length;
  return `<div class="pips">${r.map(x => `<i class="${x.state}" title="${esc(plain(x.title))}"></i>`).join("")}</div>
   <div class="meter"><i style="width:${Math.round((a.score || 0) * 100)}%"></i></div>
   <div style="font:11px/1.7 var(--mono);color:var(--ink3);margin-top:6px">${
    Math.round((a.score || 0) * 100)} of 100 · ${esc(plain(a.next || "nothing left to climb"))}
    · ${unk} not measured</div>` }
function drawCards() {
  const S = STATE.get(), H = S.human || {}, b = S.bill || {}, m = S.momentum || {};
  el("cards").innerHTML = [
   card(H.objective || "What it can do", rowsOf("objective") || ladder()),
   card(H.gaps || "What still needs doing", rowsOf("gaps")),
   card(H.evidence || "What we actually know", rowsOf("evidence")),
   card(H.team || "What it cost", b.available
     ? row("shipped", num(m.shipped || 0) + " things") + row("last build", num(m.tokens_recent || 0) + " tokens")
       + row("in a row", num(m.streak || 0) + " features")
     : `<span class="chip unk">${esc(plain(b.why || "nothing has run yet"))}</span>`)
  ].join("") }
function drawShots() {
  const S = STATE.get(), f = (S.showcase || {}).frames || [];
  el("shots").innerHTML = f.length ? f.map(x => `<button class="shot" onclick="openArt('${esc(x.path)}')">
    <img src="/api/artefact/img?path=${encodeURIComponent(x.path)}&token=${encodeURIComponent(TOK)}"
     alt="a screen from your game" loading="lazy">
    <div class="c"><span>${(x.bytes / 1024).toFixed(0)} KiB</span>
     <span class="chip ${x.looked ? "seen" : "unk"}">${x.looked ? "looked at" + (x.verdict ? " · " + esc(x.verdict) : "")
      : "nobody has looked yet"}</span></div></button>`).join("")
   : `<span class="chip unk">no screens yet — they appear here while the team builds</span>` }

/* ── the developer fold: everything technical, from the very same numbers ──────────────────── */
function drawDev() {
  const S = STATE.get(), sec = S.sections || {}, seat = S.seat || {}, b = S.bill || {};
  el("box").innerHTML = `<div class="rows">
   ${row("who is using the GPU", seat.holder ? `<span class="chip bad">${esc(seat.holder)}</span> ${
     Math.round(seat.held_s || 0)}s` : `<span class="chip ok">free</span>`)}
   ${row("model slots", (seat.slots || 0) + " of 4 busy")}${seat.note ? row("the box", seat.note) : ""}
   ${(sec.host && sec.host.ok) ? Object.entries(sec.host.rows || {}).slice(0, 4).map(([k, v]) => row(k, v)).join("") : ""}
   </div>`;
  // `live` is the band above the fold, and the band already cites the file it reads; drawing it
  // twice would be two rows for one fact
  el("panels").innerHTML = Object.keys(sec)
   .filter(k => !["objective", "gaps", "evidence", "team", "host", "live"].includes(k))
   .map(name => { const s = sec[name];
    const body = s.ok ? Object.entries(s.rows || {}).slice(0, 9).map(([k, v]) => row(k, v)).join("")
     : `<span class="chip unk">${esc(s.missing || "nothing here yet")}</span>`;
    const src = String(s.source || ""), link = /\.(json|jsonl|log|png|jpg|md)$/.test(src)
     ? ` · <a onclick="openArt('${esc(src)}')">open</a>` : "";
    return `<section class="card"><h3>${esc(name)}${s.ok ? "" : " · absent"}</h3>
     <div class="rows">${body}</div><div class="src">from ${esc(src || "?")}${link}</div></section>` }).join("") ||
   `<span class="chip unk">nothing to show yet</span>`;
  if (b.available) { const max = Math.max(1, ...(b.features || []).map(f => f.tokens || 0));
   el("bill").innerHTML = `<table><thead><tr><th>feature</th><th>state</th><th class="r">tokens</th>
    <th class="r">reads</th><th class="r">wall</th><th class="r">skipped</th></tr></thead><tbody>`
    + (b.features || []).map(f => `<tr><td>${esc(((f.sha || "") + " " + (f.feature || "")).trim()).slice(0, 30)}</td>
     <td><span class="chip ${f.status === "done" ? "ok" : f.status ? "bad" : "unk"}">${esc(f.status || "?")}</span></td>
     <td class="r">${num(f.tokens)}<div style="height:3px;border-radius:2px;margin-top:3px;width:${
      Math.round(100 * (f.tokens || 0) / max)}%;background:linear-gradient(90deg,var(--violet),var(--cool))"></div></td>
     <td class="r">${num(f.reads)}</td><td class="r">${(f.secs || 0).toFixed(1)}s</td>
     <td class="r">${(f.skipped || []).join(", ") || "—"}</td></tr>`).join("") + "</tbody></table>";
  } else el("bill").innerHTML = `<span class="chip unk">${esc(plain(b.why || "nothing has run yet"))}</span>`;
  const L = S.last_action || {};
  el("lastmeta").textContent = Object.keys(L).length
   ? `${L.key} · ${(L.argv || []).join(" ")} → exit ${L.exit} · ${L.secs}s` : "";
  el("out").textContent = (L.tail || L.status || "").trim() || "nothing yet.";
  el("keys").innerHTML = (S.actions || []).map(a => `<kbd onclick="runKey('${a.key}')" title="${
    esc((a.argv || []).join(" "))}">${a.key}<i>${esc(a.label)}</i></kbd>`).join("")
   + `<kbd onclick="openMenu()">⌘K<i>everything else</i></kbd>` }

/* ── the live band ─────────────────────────────────────────────────────────────────────────── */
/* `code` spans in a sentence become clickable when the run named a file that actually exists:
   the row says `script/player.gd` and clicking it opens that file in the drawer. */
function say2(text) {
  return esc(text).replace(/`([^`\n]{1,120})`/g, (m, f) => {
    const live = LIVE.get() || {}, known = (live.files || []).includes(f);
    return `<span class="f"${known ? ` onclick="openArt('${esc(f)}')"` : ""}>${f}</span>` }) }

class GBBand extends HTMLElement {
  connectedCallback() { this._off = [LIVE.watch(v => this.draw(v)), BUSY.watch(() => this.draw(LIVE.get()))] }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  draw(live) {
    const v = live || {}, card = this, m = v.mission || {}, p = v.progress || {};
    card.dataset.phase = v.phase || "idle";
    const word = { running: "working", idle: "idle", quiet: "went quiet", finished: "the run ended",
      between: "between two steps", foreign: "another project", unknown: "unreadable",
      offline: "lost the box" }[v.phase] || v.phase;
    const phase = card.querySelector("#lvphase"); if (phase) phase.textContent = word;
    // an idle panel is inert: the lamp only breathes when the run's own beat says a role is open
    card.querySelector("#lvlamp").className = "lamp" + (v.animate ? " on"
      : (v.phase === "quiet" || v.phase === "unknown") ? " stale"
      : (v.phase === "offline" ? " off" : ""));
    const who = card.querySelector("#lvwho");
    if (who) who.textContent = v.available
      ? (m.driver || "the team") + (v.role ? " · " + (v.role_say || v.role) : "")
      : "nobody is running this yet";
    card.querySelector("#lvnow").innerHTML = say2(v.headline || "Nothing is running");
    card.querySelector("#lvsub").textContent = v.subline || v.why || "";
    const stops = card.querySelector("#lvstops");
    if (stops) stops.innerHTML = v.available ? [ 
      p.asked ? `${p.shipped} of ${p.asked} features shipped` : "",
      m.last_decision ? `last call: ${esc(m.last_decision)}` : "",
      (v.waiting && !v.waiting.stale) ? `the model is retrying: ${esc(v.waiting.reason)}` : ""
    ].filter(Boolean).map(x => `<span>${esc(x).replace(/&quot;/g, '"')}</span>`).join("·") : "";
    const run = card.querySelector("#lvrun");
    if (run) { run.setAttribute("data-base", String(m.running_for || 0));
               run.setAttribute("data-run", v.animate ? "1" : "0"); run.draw() }
    card.querySelector("#lvroster").innerHTML = (v.team || []).map(t =>
      `<span data-s="${t.state}">${{ now: "▸", done: "✓", skipped: "–" }[t.state] || "○"} ${esc(t.say)}</span>`).join("");
    const need = card.querySelector("#lvneed"), n = v.needs_you;
    if (need) {
      need.hidden = !n || !n.what;
      if (n && n.what) need.innerHTML = `<span class="chip bad">it needs you</span>
        <b>${esc(n.role_say || "the loop")} stopped on “${esc(n.what)}”</b>
        <span class="w">${esc(n.since || "")} · RISK-tier work is never automatic — type it yourself:</span>
        <code>${esc(n.command || "")}</code>
        <button class="tb sm" data-cmd="${esc(n.command || "")}" onclick="copyCmd(this)">copy</button>`;
    }
    card.querySelector("#lvcite").innerHTML = (v.sources || []).length
      ? "from " + (v.sources || []).map(esc).join(" · ") + (v.torn_lines ? ` · ${v.torn_lines} torn line(s) skipped` : "") : "";
    const nav = card.querySelector("#lvnavstate");
    if (nav && !nav.dataset.keep) nav.textContent = v.available && (v.counters || {}).queued
      ? `${v.counters.queued} note(s) queued — taken at the next seam` : "";
  }
}
customElements.define("gb-band", GBBand)

class GBShots extends HTMLElement {
  /* the loop's own pictures, newest first — the answer to "what does it look like now?".
     Each one says which feature it was taken for and whether anybody has actually looked at these
     bytes; a picture nobody has reviewed is labelled as unreviewed rather than shown as a success,
     because a file existing is not the same fact as somebody seeing it. */
  connectedCallback() { this._off = [LIVE.watch(v => this.draw(v))] }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  draw(live) {
    const box = this, rows = (live && live.shots) || [], why = (live && live.shot_reason) || ""
    box.hidden = !rows.length && !why
    if (!rows.length) { box.innerHTML = `<span class="chip unk">${esc(plain(why))}</span>`; return }
    box.innerHTML = rows.map(s => `<button class="shot" onclick="openArt('${esc(s.file)}')"
       title="${esc(s.caption)}">
      <img src="/api/artefact/img?path=${encodeURIComponent(s.file)}&token=${encodeURIComponent(TOK)}"
       alt="the game while it was being built" loading="lazy">
      <span class="c"><span>${esc(s.at_h || "")}</span>
       <span class="chip ${s.looked ? "seen" : "unk"}">${s.looked
         ? "looked at" + (s.verdict ? " · " + esc(s.verdict) : "") : "not looked at yet"}</span></span>
      <span class="cap">${esc(s.caption)}</span></button>`).join("")
     + (why ? `<span class="why">${esc(plain(why))}</span>` : "")
  }
}
customElements.define("gb-shots", GBShots)

async function navSay() {
  /* the navigator's one control: guidance, posted to the loop's inbox and taken at a seam it already
     has. It is data, never permission — it cannot widen what a session may do, and it does not stop
     the step in flight, which is the difference between steering and interrupting. */
  const box = el("lvnav"), text = (box.value || "").trim();
  const state = el("lvnavstate");
  if (!text) { if (state) state.textContent = "say something first"; return }
  if (busy()) return;
  BUSY.set(true);
  try { const r = await post({ key: "2", note: text });
    if (state) { state.textContent = r.exit === 0 ? "heard — it lands at the next seam"
                          : (r.status || "the loop did not take it"); state.dataset.keep = "1" }
    box.value = ""; toast(r.exit === 0 ? "the team will hear it at the next seam" : (r.status || "not posted"), r.exit !== 0) }
  catch (e) { toast(plain(e.message), true) }
  finally { BUSY.set(false); pollState(); pollLive() } }

class GBClock extends HTMLElement {
  /* one elapsed clock, ticked locally so it reads live between polls. `base` is the number of
     seconds at the moment the panel fetched it; the skew between this box and the browser clock is
     therefore never in the reading. */
  connectedCallback() { this._off = TICK.watch(() => this.draw()) }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  draw() {
    const base = parseFloat(this.getAttribute("data-base") || "0") || 0;
    const on = this.getAttribute("data-run") === "1";
    this.textContent = dur(base + (on ? (Date.now() - FETCHED) / 1000 : 0));
  }
}
customElements.define("gb-clock", GBClock)

class GBTail extends HTMLElement {
  /* the log: newest first, in the loop's own words. It never scrolls the page, never takes focus
     and stops following the moment you scroll into the history — a tail that yanks your reading
     position back to the top every second is not informative, it is a notification. */
  connectedCallback() {
    this._follow = true; this._seen = [];
    this._list = this.querySelector("#lvtail");
    this._pill = this.querySelector("#lvnew");
    this._list.addEventListener("scroll", () => {
      if (this._list.scrollTop > 8 && this._follow) { this._follow = false; this.pill() }
      else if (this._list.scrollTop <= 8 && !this._follow) { this._follow = true; this.pill() } });
    this._off = [LIVE.watch(v => this.draw(v))] }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  key(r) { return [r.ts, r.tool, r.say, r.dur_s, r.n].join("|") }
  draw(live) {
    const rows = (live && live.tail) || [];
    if (!this._follow) { this._pending = rows.filter(r => !this._seen.includes(this.key(r))).length; this.pill(); return }
    this._seen = rows.map(r => this.key(r));
    this._list.innerHTML = rows.slice(0, 40).map(r => `<li data-m="${r.mark}">
      <span class="t">${esc(r.at)}</span>
      <span class="r">${esc(r.role_say || "")}</span>
      <span class="s">${say2(r.say)}${r.n > 1 ? ` <span class="n">×${r.n}</span>` : ""}
        ${r.technical && r.code ? ` <em>${esc(r.code)}</em>` : ""}</span>
      <span class="d">${r.dur_s ? dur(r.dur_s) : ""}</span></li>`).join("")
      || `<li class="empty">${esc(plain((live && live.why) || "nothing has happened yet"))}</li>`;
    if (this._pill) { this._pending = 0; this.pill() } }
  pill() { const p = this._pill; if (!p) return;
    if (this._follow || !this._pending) { p.hidden = true; return }
    p.hidden = false;
    p.textContent = `${this._pending} new line(s) — click to follow again`;
    p.onclick = () => { this._follow = true; this.draw(LIVE.get()); this._list.scrollTop = 0 } }
}
customElements.define("gb-tail", GBTail)

class GBLog extends HTMLElement {
  /* the run's own words, newest at the bottom, exactly as the terminal prints them. It follows the
     bottom while you are watching live and stops the moment you scroll up to read history — being
     told what the team is doing should not move your place in what it already did. */
  connectedCallback() {
    this._follow = true; this._seen = []; this._pending = 0
    this._box = this.querySelector("#lvlog")
    this._pill = this.querySelector("#lvlognew")
    if (this._box) this._box.addEventListener("scroll", () => {
      const bottom = this._box.scrollTop + this._box.clientHeight >= this._box.scrollHeight - 12
      if (bottom && !this._follow) { this._follow = true; this.pill(); this.draw(LIVE.get()) }
      else if (!bottom && this._follow) { this._follow = false; this.pill() } })
    this._off = [LIVE.watch(v => this.draw(v))] }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  key(r) { return [r.at, r.role, r.text].join("|") }
  draw(live) {
    const rows = ((live || {}).stream || []).slice().reverse()      // oldest first: it reads downward
    this.hidden = !rows.length
    if (!rows.length) return
    if (!this._follow) {
      this._pending = rows.filter(r => !this._seen.includes(this.key(r))).length; this.pill(); return }
    this._seen = rows.map(r => this.key(r))
    this._box.innerHTML = rows.map(r => `<div class="ln"${r.tone ? ` data-tone="${r.tone}"` : ""}>
      <span class="t">${esc(r.at)}</span>
      ${r.role_say ? `<span class="r">${esc(r.role_say)}</span>` : ""}
      <span class="x">${esc(r.text)}</span></div>`).join("")
    this._box.scrollTop = this._box.scrollHeight
    if (this._pill) { this._pending = 0; this.pill() } }
  pill() { const p = this._pill; if (!p) return
    if (this._follow || !this._pending) { p.hidden = true; return }
    p.hidden = false
    p.textContent = `${this._pending} new line(s) — click to follow again`
    p.onclick = () => { this._follow = true; this.draw(LIVE.get()) } }
}
customElements.define("gb-log", GBLog)

class GBCheck extends HTMLElement {
  /* "can I try it yet?" — reached only when the engine's own captured pass says so, and the answer
     is a line to type, never a button: an engine pass is a typed decision on this box. */
  connectedCallback() { this._off = [LIVE.watch(v => this.draw(v))] }
  disconnectedCallback() { (this._off || []).forEach(f => f()) }
  draw(live) {
    const t = (live || {}).testable || {}, box = this;
    if (!t.level) { box.hidden = true; return }
    box.hidden = false;
    const head = t.reached
      ? `<span class="chip ok">you can test this</span><b>${esc(t.level)}</b>`
        + (t.tests ? `<span class="chip seen">${esc(t.tests)}</span>` : "")
        + (t.at_h ? `<span class="w">${esc(t.at_h)}${t.sha ? " · " + esc(t.sha) : ""}</span>` : "")
      : `<span class="chip unk">${esc(t.level)}</span><b>${esc(plain(t.why || "not testable yet"))}</b>`;
    box.innerHTML = `<div class="h">${head}</div>`
      + (t.commands || []).map(k => `<div class="cmd"><code>${esc(k.argv)}</code>
        <span class="w">${esc(k.what)}</span>
        <button class="tb sm" data-cmd="${esc(k.argv)}" onclick="copyCmd(this)">copy</button></div>`).join("");
  }
}
customElements.define("gb-check", GBCheck)

function copyCmd(btn) {
  const text = btn.getAttribute("data-cmd") || "";
  const done = () => { btn.textContent = "copied"; setTimeout(() => btn.textContent = "copy", 1600) };
  if (navigator.clipboard && navigator.clipboard.writeText)
    navigator.clipboard.writeText(text).then(done, () => { copyFallback(text); done() });
  else { copyFallback(text); done() } }
function copyFallback(text) {
  const ta = document.createElement("textarea"); ta.value = text; ta.style.position = "fixed";
  ta.style.opacity = "0"; document.body.appendChild(ta); ta.select();
  try { document.execCommand("copy") } catch (e) { } finally { ta.remove() } }

/* ── the two polls ─────────────────────────────────────────────────────────────────────────── */
async function pollState() {
  if (busy()) return;
  try {
    const S = await get("/api/state");
    PLAIN = S.plain || {}; STATE.set(S);
    el("ws").textContent = S.workspace || "";
    el("clock").textContent = "live · " + new Date().toLocaleTimeString();
    el("dot").className = "dot " + (busy() ? "hot" : ((S.seat && S.seat.holder) || "") ? "on" : "");
    drawHero(); drawCards(); drawShots(); drawDev();
  } catch (e) { el("clock").textContent = "offline"; el("dot").className = "dot"; toast(plain(e.message), true) } }

async function pollLive() {
  if (busy()) return;                                   // a pressed button outranks the tail
  try { const j = await get("/api/live"); FETCHED = Date.now(); LIVE.set(j.live || {}); }
  catch (e) { LIVE.set({ phase: "offline", animate: false, headline: "the panel lost the box",
    subline: plain(e.message), tail: [], team: [], testable: {}, sources: [] }) } }

async function runKey(key) {
  if (busy()) return; BUSY.set(true); say("running…", "key " + key);
  try { const r = await post({ key, note: el("answer").value });
    say(plain(r.status), "exit " + r.exit + " · " + r.secs + "s"); toast(r.status, r.exit > 1) }
  catch (e) { toast(plain(e.message), true) } finally { BUSY.set(false); pollState() } }

/* ⌘K: everything the harness offers, without needing the words for it */
function openMenu() { el("menu").classList.add("open"); menu(el("menuq").value); setTimeout(() => el("menuq").focus(), 30) }
function closeMenu() { el("menu").classList.remove("open") }
function menu(q) {
  const S = STATE.get(), n = (q || "").toLowerCase(); ACT.length = 0; const items = [];
  (S.journey || []).forEach((st, i) => items.push({ t: (st.button ? "▶ " : "· ") + st.ask,
    d: st.why || st.manual || "", on: () => { closeMenu(); showStep(i); if (st.has_button) press() } }));
  (S.actions || []).forEach(a => items.push({ t: a.label, d: (a.argv || []).join(" "),
    on: () => { closeMenu(), runKey(a.key) } }));
  (S.artefacts || []).slice(0, 40).forEach(x => items.push({ t: x.path, d: "the file the loop saved",
    on: () => { closeMenu(); openArt(x.path) } }));
  ACT.push(...items.map(i => i.on));
  el("menu-list").innerHTML = items.map((i, k) => ({ i, k })).filter(({ i }) =>
    !n || i.t.toLowerCase().includes(n) || i.d.toLowerCase().includes(n))
    .map(({ i, k }) => `<button class="stp" style="justify-content:flex-start;text-align:left" onclick="ACT[${k}]()">
    <span class="m">▸</span><span>${esc(i.t)}<i style="display:block;font:10px/1.4 var(--mono);
    color:var(--ink3);font-style:normal">${esc(i.d)}</i></span></button>`).join("")
    || `<span class="chip unk">nothing matches that</span>` }

async function openArt(p) { try { const a = await get("/api/artefact?path=" + encodeURIComponent(p));
  el("dpath").textContent = a.path; el("dtext").textContent = a.text; el("drawer").classList.add("open") }
  catch (e) { toast(plain(e.message), true) } }
function closeWelcome() { el("welcome").classList.remove("open"); localStorage.setItem("gb-hello", "1") }

addEventListener("keydown", e => {
  if (el("welcome").classList.contains("open")) { closeWelcome(); return }
  const typing = /^(INPUT|TEXTAREA)$/.test((document.activeElement || {}).tagName || "");
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openMenu(); return }
  if (e.key === "Escape") { closeMenu(); document.querySelectorAll(".overlay.open").forEach(o => o.classList.remove("open")); return }
  if (e.key === "Enter" && typing) { e.preventDefault(); press(); return }
  if (typing) return;
  if (e.key === "d") { toggleDev(); return }
  if (e.key === "?") { el("welcome").classList.add("open"); return }
  const a = ((STATE.get() || {}).actions || []).find(x => x.key === e.key);
  if (a) { e.preventDefault(); runKey(a.key) } });
el("menuq").addEventListener("input", e => menu(e.target.value));
["menu", "drawer"].forEach(id => el(id).onclick = e => { if (e.target.id === id) { closeMenu();
  if (id === "drawer") e.target.classList.remove("open") } });
el("welcome").onclick = e => { if (e.target.id === "welcome") closeWelcome() };
if (localStorage.getItem("gb-dev") === "1") { document.body.classList.add("dev");
  el("devbtn").setAttribute("aria-pressed", "true") }
if (localStorage.getItem("gb-hello") !== "1") el("welcome").classList.add("open");

pollState(); setInterval(pollState, 2000);
pollLive(); setInterval(pollLive, 1200);
LIVE.watch(() => { try { drawHero() } catch (e) { console.debug("hero", e) } });
setInterval(() => TICK.set(Date.now()), 250);           // the clocks tick locally; the box is not asked
