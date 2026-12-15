// MyBots 介面改版階段 1 新頁驅動（2026-10-20）：第 2 行起到「---- 介面改版階段 1」之前照抄 wo3_dom_driver.js 第 1～342 行。
// WO3 page driver (2026-10-19): lines 1-339 copied verbatim from wu8b_dom_driver.js (DOM shim, location, timers, helpers),
// then the WO3 three-tab scenarios. This is NOT a browser.
// WU8b page driver: same DOM shim as wu7_dom_driver.js (copied head), plus SVG elements, layout stubs, window.location with
// hashchange, and the run board scenarios. This is NOT a browser. usage: node wu8b_dom_driver.js <base_url> <index.html> <tree_root> <scenario> [initial_hash]
'use strict';
// WU5 page driver. This is NOT a browser: it is a small DOM shim (no layout, no HTML parser for
// API text, no CSS) that executes the REAL inline script of web/index.html against a REAL
// dev_server over loopback. Anything that would parse markup (innerHTML and friends) is recorded
// as a violation, and nothing in the shim ever evaluates text as code.
// usage: node wu5_dom_driver.js <base_url> <index.html> <talk_dir> <scenario>
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const [BASE, INDEX, TALK, SCENARIO] = process.argv.slice(2);
const violations = [];
const alerts = [];
const created = [];
const fetchLog = [];
let fetchMode = 'real';
let inflight = 0;

class TextNode {
  constructor(t) { this.nodeType = 3; this.data = String(t); this.parentNode = null; }
  get textContent() { return this.data; }
}

class ClassList {
  constructor(el) { this.el = el; }
  _a() { return this.el.className.split(/\s+/).filter(Boolean); }
  add(c) { const a = this._a(); if (a.indexOf(c) < 0) a.push(c); this.el.className = a.join(' '); }
  remove(c) { this.el.className = this._a().filter(function (x) { return x !== c; }).join(' '); }
  contains(c) { return this._a().indexOf(c) >= 0; }
  toggle(c, force) {
    const on = force === undefined ? !this.contains(c) : !!force;
    if (on) this.add(c); else this.remove(c);
    return on;
  }
}

class Element {
  constructor(tag) {
    this.nodeType = 1; this.tagName = String(tag).toUpperCase(); this.className = ''; this.id = '';
    this.childNodes = []; this.parentNode = null; this.dataset = {}; this.attrs = {};
    this.style = {}; this.listeners = {}; this.hidden = false; this.disabled = false; this.value = '';
    this.classList = new ClassList(this); this._st = 0; this.sim = null;
  }
  get firstChild() { return this.childNodes[0] || null; }
  get scrollHeight() { return this.sim ? this.sim.sh : 0; }
  get clientHeight() { return this.sim ? this.sim.ch : 0; }
  get scrollTop() { return this._st; }
  set scrollTop(v) {
    const max = this.sim ? Math.max(0, this.sim.sh - this.sim.ch) : v;
    this._st = Math.max(0, Math.min(Number(v) || 0, max));
  }
  appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.childNodes.push(c); return c; }
  removeChild(c) {
    const i = this.childNodes.indexOf(c);
    if (i < 0) throw new Error('removeChild: not a child');
    this.childNodes.splice(i, 1); c.parentNode = null;
    if (!this.childNodes.length) this._st = 0; // an emptied scroller loses its position, like a browser
    return c;
  }
  get textContent() { return this.childNodes.map(function (n) { return n.textContent; }).join(''); }
  set textContent(v) {
    while (this.childNodes.length) this.removeChild(this.childNodes[0]);
    if (String(v) !== '') this.appendChild(new TextNode(v));
  }
  set innerHTML(v) { violations.push('innerHTML'); }
  set outerHTML(v) { violations.push('outerHTML'); }
  insertAdjacentHTML() { violations.push('insertAdjacentHTML'); }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === 'id') this.id = String(v);
    else if (k === 'class') this.className = String(v);
    else if (k.indexOf('data-') === 0) this.dataset[k.slice(5)] = String(v);
    else if (k === 'hidden') this.hidden = true;
  }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  addEventListener(t, f) { (this.listeners[t] = this.listeners[t] || []).push(f); }
  dispatch(t, ev) { (this.listeners[t] || []).slice().forEach(function (f) { f(ev || { target: null, key: '' }); }); }
  click() { this.dispatch('click', { target: this }); }
  focus() {}
  getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  showModal() {}
  close() { this.dispatch('close'); }
}

const doc = {
  visibilityState: 'visible', activeElement: null, listeners: {},
  createElement: function (t) {
    const tag = String(t).toLowerCase();
    created.push(tag);
    if (tag === 'script' || tag === 'img' || tag === 'iframe') violations.push('createElement:' + tag);
    return new Element(tag);
  },
  createElementNS: function (ns, t) {
    const tag = String(t).toLowerCase();
    created.push(tag);
    if (ns !== 'http://www.w3.org/2000/svg' || tag === 'script' || tag === 'foreignobject') violations.push('createElementNS:' + ns + ':' + tag);
    return new Element(tag);
  },
  createTextNode: function (t) { return new TextNode(t); },
  getElementById: function (id) { return walk(doc.body).filter(function (n) { return n.id === id; })[0] || null; },
  querySelectorAll: function (sel) {
    const parts = sel.trim().split(/\s+/);
    return walk(doc.body).filter(function (n) {
      if (!matches(n, parts[parts.length - 1])) return false;
      let a = n.parentNode, i = parts.length - 2;
      while (i >= 0 && a) { if (matches(a, parts[i])) i--; a = a.parentNode; }
      return i < 0;
    });
  },
  contains: function (n) { return walk(doc.body).indexOf(n) >= 0; },
  addEventListener: function (t, f) { (doc.listeners[t] = doc.listeners[t] || []).push(f); },
  dispatch: function (t) { (doc.listeners[t] || []).slice().forEach(function (f) { f({}); }); }
};

function walk(n) {
  let out = [n];
  (n.childNodes || []).forEach(function (c) { if (c.nodeType === 1) out = out.concat(walk(c)); });
  return out;
}

function matches(n, s) {
  if (s[0] === '.') return n.classList.contains(s.slice(1));
  if (s[0] === '#') return n.id === s.slice(1);
  return n.tagName === s.toUpperCase();
}

// ---- build the static body from the page markup (our own file, not API text) ----
const html = fs.readFileSync(INDEX, 'utf8');
const bodyHtml = html.slice(html.indexOf('<body>') + 6, html.indexOf('<script>'));
doc.body = new Element('body');
(function parseStatic() {
  const re = /<!--[\s\S]*?-->|<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)((?:\s+[a-zA-Z-]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;
  const VOID = { input: 1, br: 1, img: 1, hr: 1, meta: 1 };
  const stack = [doc.body];
  let m;
  while ((m = re.exec(bodyHtml))) {
    const top = stack[stack.length - 1];
    if (m[1]) { if (stack.length > 1) stack.pop(); continue; }
    if (m[2]) {
      const e = new Element(m[2].toLowerCase());
      const ar = /([a-zA-Z-]+)(?:="([^"]*)")?/g;
      let a;
      while ((a = ar.exec(m[3] || ''))) e.setAttribute(a[1], a[2] === undefined ? '' : a[2]);
      top.appendChild(e);
      if (!VOID[e.tagName.toLowerCase()] && !m[4]) stack.push(e);
    } else if (m[5] !== undefined) {
      if (m[5].trim()) top.appendChild(new TextNode(m[5].replace(/&amp;/g, '&')));
    }
  }
})();



// ---- WU8b additions: location and hashchange, SVG elements, timers kept in a map, run board scenarios ----
// usage: node wu8b_dom_driver.js <base_url> <index.html> <tree_root> <scenario> [initial_hash]
const INITIAL_HASH = process.argv[6] || '';
const realSetTimeout = setTimeout;
let timerSeq = 0;
const intervals = new Map();
const timeouts = new Map();
function setInterval_(fn, ms) { if (typeof fn !== 'function') violations.push('string-timer'); const id = ++timerSeq; intervals.set(id, { fn: fn, ms: ms }); return id; }
function clearInterval_(id) { intervals.delete(id); }
function setTimeout_(fn, ms) {
  if (typeof fn !== 'function') violations.push('string-timer');
  const id = ++timerSeq;
  if (ms <= 2000) { realSetTimeout(fn, 0); return id; }
  timeouts.set(id, { fn: fn, ms: ms });
  return id;
}
function clearTimeout_(id) { timeouts.delete(id); }

const winListeners = {};
const hashLog = [];
let hashValue = INITIAL_HASH;
const location_ = {
  get hash() { return hashValue; },
  set hash(v) {
    let h = String(v);
    if (h !== '' && h[0] !== '#') h = '#' + h;
    if (h === hashValue) return;
    hashValue = h; hashLog.push(h);
    setImmediate(function () { (winListeners.hashchange || []).slice().forEach(function (f) { f({}); }); });
  }
};

const holds = [];
const fetchOverride = { runsDelay: false, settingsRO: SCENARIO === 'settingsro' };  // settingsro：設定後端讀不到的回應形狀

function fetch_(url, opts) {
  const u = String(url);
  if (fetchOverride.sayFail && fetchOverride.sayFail.length && u === '/bots/api/chief-say') {  // 模擬 8791 的錯誤回應；不轉給 dev_server
    const f = fetchOverride.sayFail.shift();  // [狀態碼, 回應本文（字串）]
    fetchLog.push({ url: u, verb: 'chief-say', body: opts && opts.body ? JSON.parse(opts.body) : null });
    return Promise.resolve(new Response(f[1], { status: f[0], headers: { 'Content-Type': 'application/json' } }));
  }
  if (fetchOverride.setFail && fetchOverride.setFail.length && u === '/bots/api/settings-set') {  // 2-F：模擬結果不明
    const f = fetchOverride.setFail.shift();
    fetchLog.push({ url: u, verb: 'settings-set', body: opts && opts.body ? JSON.parse(opts.body) : null, faked: true });
    return Promise.resolve(new Response(f[1], { status: f[0], headers: { 'Content-Type': 'application/json' } }));
  }
  const rec = { url: u, verb: u.indexOf('/bots/api/') === 0 ? u.slice('/bots/api/'.length) : u, body: opts && opts.body ? JSON.parse(opts.body) : null };
  fetchLog.push(rec);
  // 2-F 第 3 輪：讀設定失敗一次（500）
  if (rec.verb === 'settings' && fetchOverride.settingsFail > 0) {
    fetchOverride.settingsFail--;
    return Promise.resolve(new Response(JSON.stringify({ ok: false, code: 'INTERNAL', message: 'read failed' }), { status: 500, headers: { 'Content-Type': 'application/json' } }));
  }
  // 2-F 第 2 輪：真的轉給後端（會生效）但回 504 給頁面＝「其實存到了、頁面不知道」
  if (rec.verb === 'settings-set' && fetchOverride.setApplyThenFail > 0) {
    fetchOverride.setApplyThenFail--;
    inflight++;
    return fetch(BASE + u, opts).then(function (res) { return res.arrayBuffer(); }).then(function () {
      return new Response(JSON.stringify({ ok: false, code: 'TIMEOUT', message: '逾時；可能已提交' }), { status: 504, headers: { 'Content-Type': 'application/json' } });
    }).finally(function () { inflight--; });
  }
  // 假造「後端執行到一半」：在資料樹的請求帳寫一筆 pending，回 504（不轉給後端）
  if (rec.verb === 'settings-set' && fetchOverride.setFailPending > 0) {
    fetchOverride.setFailPending--;
    const rid = rec.body.retry_request;
    const p = path.join(TALK, 'requests', require('crypto').createHash('sha256').update(rid, 'utf8').digest('hex').slice(0, 32) + '.json');
    fs.mkdirSync(path.dirname(p), { recursive: true });
    fs.writeFileSync(p, JSON.stringify({ retry_request: rid, verb: 'json:settings-set', digest: 'x', state: 'pending', started_at: 'now', finished_at: null }));
    fetchOverride.pendingLedger = p;
    return Promise.resolve(new Response(JSON.stringify({ ok: false, code: 'TIMEOUT', message: '逾時' }), { status: 504, headers: { 'Content-Type': 'application/json' } }));
  }
  // 扣住下一個指定動詞的回應（請求照常送到後端、拿到結果），等測試呼叫 release 才交給頁面；不算 inflight
  if (fetchOverride.holdNext && fetchOverride.holdNext.verb === rec.verb) {
    const h = fetchOverride.holdNext; fetchOverride.holdNext = null;
    return fetch(BASE + u, opts).then(function (res) {
      return res.arrayBuffer().then(function (buf) {
        h.arrived = true;
        return new Promise(function (resolve) {
          h.release = function () { resolve(new Response(buf, { status: res.status, headers: { 'Content-Type': 'application/json' } })); };
        });
      });
    });
  }
  inflight++;
  if (fetchOverride.settingsRO && rec.verb === 'settings') {
    return fetch(BASE + u, opts).then(function (res) { return res.json(); }).then(function (d) {
      Object.assign(d, { writable: false, sections: null, etags: null, backend_error: '注入：設定後端讀不到' });
      return new Response(JSON.stringify(d), { status: 200, headers: { 'Content-Type': 'application/json' } });
    }).finally(function () { inflight--; });
  }
  return fetch(BASE + u, opts).then(function (res) {
    return res.clone().arrayBuffer().then(function () { return res; });
  }).finally(function () { inflight--; });
}

const sandbox = {
  document: doc, fetch: fetch_, console: console, alert: function (m) { alerts.push(String(m)); },
  setInterval: setInterval_, clearInterval: clearInterval_, setTimeout: setTimeout_, clearTimeout: clearTimeout_,
  crypto: globalThis.crypto, btoa: globalThis.btoa, location: location_,
  addEventListener: function (t, f) { (winListeners[t] = winListeners[t] || []).push(f); },
  requestAnimationFrame: function (fn) { setImmediate(fn); }
};
sandbox.window = sandbox;
vm.createContext(sandbox);

async function settle() {
  let idle = 0;
  while (idle < 4) {
    await new Promise(function (r) { setImmediate(r); });
    if (inflight === 0) idle++; else idle = 0;
  }
}
const sleepReal = function (ms) { return new Promise(function (r) { realSetTimeout(r, ms); }); };
async function until(fn, what) {
  for (let i = 0; i < 1000; i++) {
    if (fn()) return true;
    await sleepReal(15);
  }
  throw new Error('timeout waiting for ' + what);
}

const nodeCrypto = require('crypto');
const $ = function (id) { return doc.getElementById(id); };
const text = function (n) { return n ? n.textContent : null; };
const reqs = function (verb) { return fetchLog.filter(function (r) { return r.verb === verb; }); };
const sha256 = function (buf) { return nodeCrypto.createHash('sha256').update(buf).digest('hex'); };
function mkBuf(n, seed) { const b = Buffer.alloc(n); for (let i = 0; i < n; i++) b[i] = (i * 31 + 7 + (seed || 0)) & 255; return b; }
function mkFile(name, buf) { return new File([buf], name); }
function findButton(label, scope) {
  return walk(scope || doc.body).filter(function (n) { return n.tagName === 'BUTTON' && text(n) === label; })[0] || null;
}
function buttonsIn(scope) { return walk(scope).filter(function (n) { return n.tagName === 'BUTTON'; }).map(text); }
function byClass(scope, cls) { return walk(scope || doc.body).filter(function (n) { return n.classList.contains(cls); }); }
function attachRoot() { return walk($('dlgBox')).filter(function (n) { return n.classList.contains('attach'); })[0]; }
function attachInput() { return walk(attachRoot()).filter(function (n) { return n.tagName === 'INPUT' && n.type === 'file'; })[0]; }
function addFiles(files) { const inp = attachInput(); inp.files = files; inp.dispatch('change'); }
function allDone(n) {
  const rows = walk(attachRoot()).filter(function (x) { return x.classList.contains('arow') && x.dataset.name !== undefined; });
  return rows.length === n && rows.every(function (r) { return /完成/.test(text(r)); });
}

async function boot() {
  vm.runInContext(html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('</script>')), sandbox);
  await settle();
}

function dialogOpen() { return !!$('dlgBox') && $('dlgBox').childNodes.length > 0; }
async function clickAndWaitDialog(btnNode, label) {
  btnNode.click();
  await until(function () { return findButton(label, $('dlgBox')); }, 'dialog button ' + label);
}
// click the dialog OK button, wait for the promise chain
async function dialogOk(label) {
  findButton(label, $('dlgBox')).click();
  await settle();
}
function dialogCancel() { findButton('取消', $('dlgBox')).click(); }

function rowsView() {
  return byClass($('runsBody'), 'runrow').map(function (r) {
    return { run: r.dataset.run, status: r.dataset.status, text: text(r),
      kind: text(byClass(r, 'rr-kind')[0]), req: text(byClass(r, 'rr-req')[0]), prog: text(byClass(r, 'rr-prog')[0]),
      st: text(byClass(r, 'rr-st')[0]) };
  });
}

function nodesView() {
  return byClass($('runsBody'), 'node').map(function (n) {
    const btns = walk(n).filter(function (x) { return x.tagName === 'BUTTON'; });
    // buttons that belong to this card only (not to nested child cards)
    const own = btns.filter(function (b) {
      let p = b.parentNode;
      while (p && p !== n) { if (p.classList && (p.classList.contains('node') || p.classList.contains('childbox'))) return false; p = p.parentNode; }
      return true;
    }).map(text);
    const holdBadge = walk(n).filter(function (x) {
      if (!x.classList.contains('hold')) return false;
      let p = x.parentNode;
      while (p && p !== n) { if (p.classList && (p.classList.contains('node') || p.classList.contains('childbox'))) return false; p = p.parentNode; }
      return true;
    }).length > 0;
    return { run: n.dataset.run, step: n.dataset.step, status: n.dataset.status, buttons: own, hold: holdBadge,
      nk: text(byClass(n, 'nk')[0]), cls: n.className };
  });
}
function nodeOf(runId, stepId) {
  return byClass($('runsBody'), 'node').filter(function (n) { return n.dataset.run === runId && n.dataset.step === stepId; })[0];
}
function ownButton(node, label) {
  return walk(node).filter(function (b) {
    if (b.tagName !== 'BUTTON' || text(b) !== label) return false;
    let p = b.parentNode;
    while (p && p !== node) { if (p.classList && (p.classList.contains('node') || p.classList.contains('childbox'))) return false; p = p.parentNode; }
    return true;
  })[0] || null;
}
function sectionOf(runId) { return byClass($('runsBody'), 'runsec').filter(function (n) { return n.dataset.run === runId; })[0]; }
function sectionButtons(runId) {
  const sec = sectionOf(runId);
  const ctl = byClass(sec, 'runctl').filter(function (c) {
    let p = c.parentNode;
    while (p && p !== sec) { if (p.classList && p.classList.contains('runsec')) return false; p = p.parentNode; }
    return true;
  })[0];
  return ctl ? buttonsIn(ctl) : [];
}
function sectionBtn(runId, label) {
  const sec = sectionOf(runId);
  const ctl = byClass(sec, 'runctl').filter(function (c) {
    let p = c.parentNode;
    while (p && p !== sec) { if (p.classList && p.classList.contains('runsec')) return false; p = p.parentNode; }
    return true;
  })[0];
  return ctl ? findButton(label, ctl) : null;
}
function pathCount() { return walk($('runsBody')).filter(function (n) { return n.tagName === 'PATH'; }).length; }
function pathPairs() {
  return walk($('runsBody')).filter(function (n) { return n.tagName === 'PATH'; })
    .map(function (n) { return n.attrs['data-from'] + '>' + n.attrs['data-to']; }).sort();
}
function trees() { return byClass($('runsBody'), 'tree'); }
function treePaths(t) { return walk(t._svg).filter(function (n) { return n.tagName === 'PATH'; }).map(function (n) { return n.attrs['data-from'] + '>' + n.attrs['data-to']; }).sort(); }

async function openBoard() {
  $('navRuns').click();
  await until(function () { return byClass($('runsBody'), 'runrow').length > 0 || /沒有|還沒有/.test(text($('runsBody')) || ''); }, 'run list');
  await settle();
}
async function openRunRow(runId) {
  byClass($('runsBody'), 'runrow').filter(function (r) { return r.dataset.run === runId; })[0].click();
  await until(function () { return sectionOf(runId); }, 'run detail ' + runId);
  await settle();
}



// ---- 介面改版階段 1（2026-10-20）新頁情境：上面是從 wo3_dom_driver.js 第 1～342 行照抄的 DOM 替身與工具（不是瀏覽器） ----
// usage: node p1_dom_driver.js <base_url> <index.html> <tree_root> <scenario> [initial_hash]
const intervalMs = function () { return Array.from(intervals.values()).map(function (i) { return i.ms; }).sort(); };
function tick(ms) { Array.from(intervals.values()).filter(function (i) { return i.ms === ms; }).forEach(function (i) { i.fn(); }); }
function groupsView() {
  return byClass($('groups'), 'g').map(function (g) { return { team: g.dataset.team, pressed: g.getAttribute('aria-pressed'), text: text(g) }; });
}
function quotaView() {
  const kids = $('quota').childNodes.filter(function (n) { return n.nodeType === 1; });
  const rows = [];
  for (let i = 0; i + 2 < kids.length + 1; i += 3) {
    if (!kids[i + 2]) break;
    rows.push({ engine: kids[i].dataset.engine, name: text(kids[i]), mid: text(kids[i + 1]), right: text(kids[i + 2]), cls: kids[i + 2].className });
  }
  return rows;
}
function panesView() {
  return byClass($('panes'), 'pane').map(function (p) {
    return { cell: p.dataset.cell || (p.id === 'ceoPane' ? 'ceo' : ''), focus: p.classList.contains('focus'), max: p.classList.contains('max'),
      team: p.dataset.team, text: text(p) };
  });
}
function tasksView() {
  return byClass($('tasks'), 't').map(function (t) { return { run: t.dataset.run, sel: t.classList.contains('sel'), text: text(t), open: byClass(t, 'texp').length > 0 }; });
}
function chatView() { return byClass($('chatLog'), 'm').map(function (m) { return { cls: m.className, text: text(m) }; }); }
function framesView() {
  return byClass($('frames'), 'fr').map(function (b) {
    let n = b.parentNode, nested = false;
    while (n) { if (n.classList && n.classList.contains('frkids')) { nested = true; break; } n = n.parentNode; }
    return { frame: b.dataset.frame, text: text(b), pressed: b.getAttribute('aria-pressed'), nested: nested };
  });
}
function leftButtons() { return buttonsIn(doc.body.childNodes.filter(function (n) { return n.classList && n.classList.contains('app'); })[0]); }

async function main() {
  await boot();
  const out = {};
  if (SCENARIO === 'agentdashboard') {
    await until(function () { return byClass($('panes'), 'pane').length > 1; }, 'agents');
    await settle();
    $('openAgentBoard').click();
    out.open = !$('agentBoard').hidden;
    out.buckets = byClass($('agentColumns'), 'agent-column').map(function (n) { return n.dataset.bucket; });
    out.cards = byClass($('agentColumns'), 'agent-card').map(function (n) { return n.dataset.agent; });
    const solo = byClass($('agentColumns'), 'agent-card').filter(function (n) { return n.dataset.agent === 'job_recent_unrelated'; })[0];
    solo.click();
    out.revealed = panesView().filter(function (p) { return p.cell === 'job_recent_unrelated'; })[0];
    out.closedAfterReveal = $('agentBoard').hidden;
    $('openAgentBoard').click();
    $('agentSearch').value = 'job_recent_unrelated'; sandbox.renderAgentBoard();
    out.search = byClass($('agentColumns'), 'agent-card').map(function (n) { return n.dataset.agent; });
    $('agentSearch').value = '<script>never-match'; sandbox.renderAgentBoard();
    out.emptySearch = text($('agentColumns'));
    $('agentSearch').value = '';
    vm.runInContext("st.agents.mybots = [{id:'idle_probe',kind:'launched',bot:'writer',state:'unknown',updated_at:new Date().toISOString(),last_line:'<img onerror=alert(1)>'},{id:'failure_probe',kind:'launched',bot:'writer',state:'done',attention:'failure',updated_at:new Date().toISOString()}]; st.agents.stale_sec = 900;", sandbox);
    sandbox.renderAgentBoard();
    out.idleHidden = !byClass($('agentColumns'), 'agent-card').some(function (n) { return n.dataset.agent === 'idle_probe'; });
    $('agentShowIdle').checked = true; sandbox.renderAgentBoard();
    out.idleText = text(byClass($('agentColumns'), 'agent-column').filter(function (n) { return n.dataset.bucket === 'idle'; })[0]);
    out.failInAttention = byClass(byClass($('agentColumns'), 'agent-column').filter(function (n) { return n.dataset.bucket === 'attention'; })[0], 'agent-card').some(function (n) { return n.dataset.agent === 'failure_probe'; });
    out.stale = text($('agentBoardNote')); out.staleBadge = text($('agentCounts'));
    vm.runInContext("st.agents.mybots.push({id:'old_failure',kind:'launched',bot:'writer',state:'done',attention:'failure',updated_at:'2020-01-01T00:00:00Z'});", sandbox); sandbox.renderAgentBoard();
    out.oldFailure = byClass($('agentColumns'), 'agent-card').some(function (n) { return n.dataset.agent === 'old_failure'; });
    vm.runInContext("st.agentError = 'TEST_UNAVAILABLE';", sandbox); sandbox.renderAgentBoard();
    out.failedRefresh = text($('agentBoardNote'));
    $('closeAgentBoard').click(); out.closed = $('agentBoard').hidden;
    out.writes = fetchLog.filter(function (r) { return ['assign','run-start','agent-launch','chief-say','settings-set','run-control'].includes(r.verb); }).length;
  } else if (SCENARIO === 'layout') {
    await until(function () { return byClass($('groups'), 'g').length > 0 && byClass($('tasks'), 't').length > 0 && byClass($('panes'), 'pane').length > 1; }, 'layout');
    await settle();
    await until(function () { return byClass($('frames'), 'fr').length > 0; }, 'frames');
    out.groups = groupsView(); out.quota = quotaView(); out.quotaNote = text($('quotaNote')); out.frames = framesView();
    out.tasks = tasksView(); out.panes = panesView();
    out.badges = [$('bApprove').hidden, text($('bApprove')), $('bAttn').hidden, text($('bAttn'))];
    out.ops = [$('opsAlert').hidden, text($('opsAlert'))];
    out.intervals = intervalMs();
    out.buttons = leftButtons();
    out.verbsAtBoot = fetchLog.map(function (r) { return r.verb; });
    // 點群主卡：相關的格排到 CEO 格後面並框起來；再點一次取消
    byClass($('groups'), 'g')[0].click(); await settle();
    out.afterGroup = panesView().slice(0, 4); out.groupsAfter = groupsView();
    byClass($('groups'), 'g')[0].click(); await settle();
    out.afterGroupOff = panesView().filter(function (p) { return p.focus; }).length;
    // 點任務：展開精簡串（讀 thread），相關格排前
    const before = reqs('thread').length;
    byClass($('tasks'), 'th')[0].click();
    await until(function () { const t = byClass($('tasks'), 'texp')[0]; return t && !/讀取中/.test(text(t)); }, 'task detail');
    await settle();
    out.threadReqs = reqs('thread').slice(before).map(function (r) { return r.body; });
    out.detail = text(byClass($('tasks'), 'texp')[0]);
    out.tasksAfter = tasksView();
    out.panesAfterTask = panesView().slice(0, 3);
    out.badgesAfter = [text($('bApprove')), text($('bAttn'))];
    // 最大化與看輸出
    const firstAgent = byClass($('panes'), 'pane').filter(function (p) { return p.dataset.cell; })[0];
    findButton('⤢', firstAgent).click(); await settle();
    out.maxed = panesView().filter(function (p) { return p.max; }).map(function (p) { return p.cell; });
    // 輪詢：15 秒一輪讀 quota＋monitor；agents 是真狀態檔才 12 秒
    const q0 = reqs('quota').length, m0 = reqs('monitor').length, a0 = reqs('agents').length;
    tick(15000); await settle(); tick(12000); await settle();
    out.tickFetched = [reqs('quota').length - q0, reqs('monitor').length - m0, reqs('agents').length - a0];
    doc.visibilityState = 'hidden'; doc.dispatch('visibilitychange');
    out.intervalsHidden = intervalMs();
    doc.visibilityState = 'visible'; doc.dispatch('visibilitychange'); await settle();
    out.intervalsBack = intervalMs();
    out.writes = fetchLog.filter(function (r) { return ['assign', 'run-control', 'run-start', 'agent-launch', 'reply', 'gate-resolve'].indexOf(r.verb) >= 0; }).length;
  } else if (SCENARIO === 'chat') {
    // 後端 D：chief-log 讀會話（測試樹預放各種 kind）、chief-say 送話（開發樹不起 worker，輪次停在思考中）
    await until(function () { return reqs('chief-log').length > 0 && byClass($('chatLog'), 'm').length > 0; }, 'chat log');
    await settle();
    out.firstLog = reqs('chief-log')[0].body;
    out.msgs = byClass($('chatLog'), 'm').map(function (n) { return { kind: n.dataset.kind, role: n.dataset.role, cls: n.className, text: text(n) }; });
    out.acts = byClass($('chatLog'), 'act').map(function (n) { return { cls: n.className, text: text(n) }; });
    out.chatButtons = buttonsIn($('chatLog'));
    out.ceoBadge = [$('ceoBadge').hidden, text($('ceoBadge'))];
    out.wbadge = [$('bApprove').hidden, text($('bApprove'))];
    out.intervals = intervalMs();
    $('chatSend').click(); await settle();
    out.emptySay = reqs('chief-say').length;
    $('chatIn').value = 'a\tb'; $('chatSend').click(); await settle();
    out.badCharSay = reqs('chief-say').length;
    $('chatIn').value = '幫我寫三則貼文'; $('chatSend').click();
    await until(function () { return reqs('chief-say').length === 1 && /思考中/.test(text($('chatLog'))); }, 'thinking');
    await settle();
    out.says = reqs('chief-say').map(function (r) { return r.body; });
    out.afterSay = chatView().slice(-2);
    out.thinking = /主 CEO 思考中/.test(text($('chatLog')));
    out.input = $('chatIn').value; out.dot = $('ceoDot').className;
    const n0 = reqs('chief-log').length;
    tick(3000); await settle();
    out.pollSince = reqs('chief-log').slice(n0).map(function (r) { return r.body; });
    // 結果不明：第一次 504，再按一次送出要用同一個 retry_request；內容改了就換新編號
    fetchOverride.sayFail = [[504, JSON.stringify({ ok: false, code: 'TIMEOUT', message: '逾時；可能已提交' })]];
    $('chatIn').value = '再寫一則'; $('chatSend').click();
    await until(function () { return /不確定主 CEO 有沒有收到/.test(text($('chatLog'))); }, 'unsure note');
    await settle();
    out.unsureNote = text($('chatLog'));
    out.inputKept = $('chatIn').value;
    $('chatSend').click();
    await until(function () { return reqs('chief-say').length === 3 && !/送出中/.test(text($('chatLog'))); }, 'resend');
    await settle();
    $('chatIn').value = '換一句'; $('chatSend').click();
    await until(function () { return reqs('chief-say').length === 4; }, 'new say');
    await settle();
    out.retryIds = reqs('chief-say').slice(1).map(function (r) { return r.body.retry_request; });
    // 502 壞輸出、500 看不懂的回應：也是結果不明 → 保留編號；結果不明期間改了內容 → 換新編號；4xx 拒絕 → 說沒有送出、換新編號
    const k0 = reqs('chief-say').length;
    fetchOverride.sayFail = [[502, JSON.stringify({ ok: false, code: 'BRIDGE_BAD_OUTPUT', message: 'forge.py 沒有回傳單一 JSON' })],
      [500, 'not json'], [422, JSON.stringify({ ok: false, code: 'OPERATION_UNKNOWN', message: '上次結果不明' })],
      [400, JSON.stringify({ ok: false, code: 'BAD_ARG', message: 'text 太長' })]];
    $('chatIn').value = '第五句'; $('chatSend').click();
    await until(function () { return reqs('chief-say').length === k0 + 1 && !/送出中/.test(text($('chatLog'))); }, '502'); await settle();
    out.note502 = text(byClass($('chatLog'), 'bad').pop());
    $('chatSend').click();
    await until(function () { return reqs('chief-say').length === k0 + 2 && !/送出中/.test(text($('chatLog'))); }, '500'); await settle();
    out.note500 = text(byClass($('chatLog'), 'bad').pop());
    $('chatSend').click();
    await until(function () { return reqs('chief-say').length === k0 + 3 && !/送出中/.test(text($('chatLog'))); }, '422'); await settle();
    out.note422 = text(byClass($('chatLog'), 'bad').pop());
    $('chatIn').value = '第五句改過'; $('chatSend').click();
    await until(function () { return reqs('chief-say').length === k0 + 4 && !/送出中/.test(text($('chatLog'))); }, '400'); await settle();
    out.note400 = text(byClass($('chatLog'), 'bad').pop());
    out.input400 = $('chatIn').value;
    $('chatSend').click();
    await until(function () { return reqs('chief-say').length === k0 + 5 && !/送出中/.test(text($('chatLog'))); }, 'after 400'); await settle();
    out.failIds = reqs('chief-say').slice(k0).map(function (r) { return r.body.retry_request; });
    doc.visibilityState = 'hidden'; doc.dispatch('visibilitychange');
    out.intervalsHidden = intervalMs();
  } else if (SCENARIO === 'eng') {
    await until(function () { return byClass($('tasks'), 't').length > 0; }, 'boot');
    await settle();
    out.engHiddenAtBoot = $('eng').hidden;
    $('openEng').click();
    await until(function () { return !/讀取中/.test(text($('engBody')) || '讀取中') && walk($('engBody')).filter(function (n) { return n.tagName === 'TABLE'; }).length > 0; }, 'eng body');
    await until(function () { return reqs('pair').length > 0 && !/讀取中/.test(text($('engBody'))); }, 'pair transcript');
    await settle();
    out.engText = text($('engBody'));
    out.qcRows = walk($('engBody')).filter(function (n) { return n.tagName === 'TR'; }).length - 1;
    out.evCount = byClass($('engBody'), 'ev').length;
    out.pairReqs = reqs('pair').map(function (r) { return r.body; });
    out.runChips = buttonsIn($('engRuns'));
    findButton('歷史會話（全部格子）', $('engRuns')).click(); await settle();
    out.cellsText = text($('engBody'));
    $('engClose').click(); await settle();
    out.engHiddenAfter = $('eng').hidden;
  } else if (SCENARIO === 'settings' || SCENARIO === 'settingsro') {
    await until(function () { return byClass($('groups'), 'g').length > 0; }, 'boot');
    await settle();
    out.engEntryHidden = $('openEng').hidden;  // 2-F：eng.show_entry=false 時開機就藏
    $('openSet').click();
    await until(function () { return reqs('settings').length > 0 && !/讀取中/.test(text($('setBody'))); }, 'settings');
    await settle();
    out.nav = buttonsIn($('setNav')); out.s2 = text($('setBody'));
    out.controls = walk($('set')).filter(function (n) { return ['INPUT', 'SELECT', 'TEXTAREA'].indexOf(n.tagName) >= 0; }).length;
    findButton('③ 技能', $('setNav')).click(); await settle();
    out.s3 = text($('setBody'));
    out.skills = byClass($('setBody'), 'sk').filter(function (r) { return r.dataset.skill; }).map(function (r) { return { name: r.dataset.skill, text: text(r) }; });
    const pages = {};
    ['① 專案與落點', '④ 群與群主', '⑤ 派工規則', '⑥ 機器與遠端', '⑦ 通知', '⑧ 外觀', '⑨ 工程區'].forEach(function (l) {
      findButton(l, $('setNav')).click(); pages[l] = text($('setBody'));
    });
    out.pages = pages;
    out.settingsReqs = reqs('settings').length;
    $('setClose').click(); $('openSet').click(); await settle();
    out.settingsReqsAfterReopen = reqs('settings').length;
  } else if (SCENARIO === 'frames') {
    await until(function () { return byClass($('frames'), 'fr').length > 1; }, 'frames');
    await settle();
    const row = byClass($('frames'), 'fr').filter(function (b) { return b.dataset.frame.indexOf('local_bbbb') === 0; })[0];
    row.click();
    await until(function () { const p = byClass($('panes'), 'frame')[0]; return p && !/讀取中/.test(text(p)); }, 'frame pane');
    await settle();
    out.paneOrder = byClass($('panes'), 'pane').map(function (p) { return p.id === 'ceoPane' ? 'ceo' : (p.dataset.frame ? 'frame:' + p.dataset.frame : p.dataset.cell); });
    out.frameText = text(byClass($('panes'), 'frame')[0]);
    out.links = walk(doc.body).filter(function (n) { return n.tagName === 'A'; }).map(function (n) { return n.attrs.href; });
    out.frameReqs = reqs('frame-dispatch').map(function (r) { return r.body; });
    out.pressed = framesView().filter(function (f) { return f.frame.indexOf('local_bbbb') === 0; })[0].pressed;
    findButton('✕', byClass($('panes'), 'frame')[0]).click(); await settle();
    out.closed = byClass($('panes'), 'frame').length === 0;
    out.pressedAfter = framesView().filter(function (f) { return f.frame.indexOf('local_bbbb') === 0; })[0].pressed;
    out.frameCount = framesView().length;
    const last = framesView().filter(function (f) { return f.frame.indexOf('local_deep') === 0; }).pop();
    out.deepest = last ? byClass(byClass($('frames'), 'fr').filter(function (b) { return b.dataset.frame === last.frame; })[0], 'ft').map(text)[0] : null;
  } else if (SCENARIO === 'agentretry') {
    await until(function () { return /格子讀不到/.test(text($('panes')) || ''); }, 'first load error');
    await settle();
    out.errorText = text($('panes')); out.intervalsAfterError = intervalMs();
    fs.writeFileSync(path.join(TALK, 'monitor', 'half.json'), fs.readFileSync(path.join(TALK, 'monitor', 'agents.json')));
    const a0 = reqs('agents').length;
    tick(12000);
    await until(function () { return byClass($('panes'), 'pane').length > 1; }, 'cells after retry');
    await settle();
    out.agentsFetched = reqs('agents').length - a0;
    out.cellsAfter = byClass($('panes'), 'pane').map(function (p) { return p.dataset.cell || ''; }).join(',');
  } else if (SCENARIO === 'cview') {
    // 階段 2-C：主頁任務展開送 view:"boss"、工程區送 view:"eng"，兩邊分開存；卡片徽章＝monitor 的 needs_boss
    await until(function () { return byClass($('tasks'), 't').length > 0; }, 'boot');
    await settle();
    const card = byClass($('tasks'), 't')[0], bd = byClass(card, 'badge')[0];
    out.badge = bd ? [text(bd), bd.getAttribute('title')] : null;
    out.topBadge = [$('bApprove').hidden, text($('bApprove'))];
    const t0 = reqs('thread').length;
    byClass($('tasks'), 'th')[0].click();
    await until(function () { const t = byClass($('tasks'), 'texp')[0]; return t && !/讀取中/.test(text(t)); }, 'task detail');
    await settle();
    out.bossReqs = reqs('thread').slice(t0).map(function (r) { return r.body; });
    out.detail = text(byClass($('tasks'), 'texp')[0]);
    const e0 = reqs('thread').length;
    $('openEng').click();
    await until(function () { return reqs('thread').slice(e0).some(function (r) { return r.body.view === 'eng'; }) && !/讀取中/.test(text($('engBody'))); }, 'eng thread');
    await until(function () { return reqs('pair').length > 0 && !/讀取中/.test(text($('engBody'))); }, 'pair transcript');
    await settle();
    out.engReqs = reqs('thread').slice(e0).map(function (r) { return r.body; });
    out.engText = text($('engBody'));
    out.detailAfterEng = text(byClass($('tasks'), 'texp')[0]);
    out.writes = fetchLog.filter(function (r) { return ['assign', 'run-control', 'run-start', 'agent-launch', 'reply', 'gate-resolve', 'chief-say'].indexOf(r.verb) >= 0; }).length;
  } else if (SCENARIO === 'fset') {
    // 2-F：⚙ 設定頁可改；每段「儲存」送 settings-set（expected_hash＝etag、by:boss、retry_request），成功／409 都重讀
    const byLabel = function (l) { return walk($('setBody')).filter(function (n) { return n.attrs && n.attrs['aria-label'] === l; })[0]; };
    const saveBtn = function (sec) { return walk($('setBody')).filter(function (n) { return n.tagName === 'BUTTON' && n.dataset.save === sec; })[0]; };
    const page = function (label) { findButton(label, $('setNav')).click(); };
    const sets = function () { return reqs('settings-set').map(function (r) { return r.body; }); };
    const press = async function (sec) {
      const n0 = reqs('settings-set').length + fetchLog.filter(function (r) { return r.faked; }).length;
      saveBtn(sec).click();
      await until(function () { return !/儲存中/.test(text($('setBody'))); }, 'save ' + sec);
      await settle();
      return n0;
    };
    const noteOf = function (sec) { const b = saveBtn(sec); return b ? text(b.parentNode) : null; };
    await until(function () { return byClass($('groups'), 'g').length > 0; }, 'boot');
    await settle();
    out.engEntryAtBoot = $('openEng').hidden;
    $('openSet').click();
    await until(function () { return reqs('settings').length >= 2 && !/讀取中/.test(text($('setBody'))); }, 'settings');
    await settle();
    out.mode = text($('setMode'));
    // ② 主 CEO 換 Fable：出現會花點數警示；儲存
    const chiefSel = byLabel('主 CEO 模型');
    out.chiefOptions = chiefSel.childNodes.map(function (o) { return o.value; });
    chiefSel.value = 'claude-fable-5-1'; chiefSel.dispatch('change');
    out.fableWarn = /會花點數；只開放主 CEO 席/.test(text($('setBody')));
    await press('chief');
    out.chiefBody = sets().slice(-1)[0];
    out.chiefNote = noteOf('chief');
    out.chiefAfter = byLabel('主 CEO 模型').value;
    // ② bot：改主剪輯師的引擎與模型，只送這一個
    const eng = byLabel('剪輯師 引擎'), mdl = byLabel('剪輯師 模型');
    eng.value = 'codex'; eng.dispatch('change'); mdl.value = 'gpt-6-astra'; mdl.dispatch('input');
    await press('bots');
    out.botsBody = sets().slice(-1)[0]; out.botsNote = noteOf('bots');
    // ② PCS 預設模型
    const pcs = byLabel('PCS 預設模型');
    out.pcsOptions = pcs ? pcs.childNodes.map(function (o) { return o.value; }) : null;
    if (pcs) { pcs.value = 'pcs-b'; pcs.dispatch('change'); await press('pcs_local'); out.pcsBody = sets().slice(-1)[0]; out.pcsNote = noteOf('pcs_local'); }
    // ⑤ 派工規則：先在後端檔動手腳讓 etag 過期 → 409：重讀、草稿留著；再按一次（新編號）就存到
    page('⑤ 派工規則');
    const mt = byLabel('最多派出工單數');
    out.maxTasksShown = mt.value;
    mt.value = '8'; mt.dispatch('input');
    const sp = path.join(TALK, 'settings.json');
    const cur = JSON.parse(fs.readFileSync(sp, 'utf8'));
    cur.rules = { max_tasks: 12 }; fs.writeFileSync(sp, JSON.stringify(cur));
    const g0 = reqs('settings').length;
    await press('rules');
    out.conflictNote = noteOf('rules');
    out.rereadAfter409 = reqs('settings').length - g0;
    out.draftAfter409 = byLabel('最多派出工單數').value;
    await press('rules');
    out.rulesBodies = sets().filter(function (b) { return b.section === 'rules'; });
    out.rulesNote = noteOf('rules');
    // 結果不明（504）：同一筆 body、同一個編號再送
    fetchOverride.setFail = [[504, JSON.stringify({ ok: false, code: 'TIMEOUT', message: '逾時；可能已提交' })]];
    const sw = byLabel('換家門檻百分比'); sw.value = '85'; sw.dispatch('input');
    await press('quota');
    out.unsureNote = noteOf('quota');
    out.quotaDraftAfterUnsure = byLabel('換家門檻百分比').value;
    await press('quota');
    out.quotaBodies = fetchLog.filter(function (r) { return r.verb === 'settings-set' && r.body && r.body.section === 'quota'; }).map(function (r) { return r.body; });
    out.quotaNote = noteOf('quota');
    // 拒絕（BAD_ARG）：說沒有存
    const mt2 = byLabel('最多派出工單數'); mt2.value = '99'; mt2.dispatch('input');
    await press('rules');
    out.badNote = noteOf('rules');
    // ④ 群：圖示／顏色／稱呼
    page('④ 群與群主');
    out.teamPlaceholder = byLabel('影音隊 圖示').attrs.placeholder;
    byLabel('影音隊 圖示').value = '🎬'; byLabel('影音隊 圖示').dispatch('input');
    byLabel('影音隊 顏色').value = '#336699'; byLabel('影音隊 顏色').dispatch('input');
    byLabel('影音隊 群主稱呼').value = '影音總監'; byLabel('影音隊 群主稱呼').dispatch('input');
    await press('teams');
    out.teamsBody = sets().slice(-1)[0]; out.teamsNote = noteOf('teams');
    out.teamIconAfter = byLabel('影音隊 圖示').value;
    // ③ 技能：勾 good-skill 給影音隊
    page('③ 技能');
    const cb = walk($('setBody')).filter(function (n) { return n.dataset && n.dataset.skill === 'good-skill' && n.tagName === 'INPUT' && n.parentNode.parentNode.parentNode.dataset.team === 'video'; })[0];
    out.skillBox = !!cb;
    const unknown = walk($('setBody')).filter(function (n) { return n.dataset && n.dataset.unknown === '1'; });
    out.unknownSkills = unknown.map(function (n) { return [n.dataset.skill, n.checked, text(n.parentNode)]; });
    if (cb) {
      cb.checked = true; cb.dispatch('change');
      await press('skills'); out.skillsRejectNote = noteOf('skills');  // 不在清單的還勾著：後端拒絕
      const cb2 = walk($('setBody')).filter(function (n) { return n.dataset && n.dataset.skill === 'good-skill' && n.tagName === 'INPUT' && n.parentNode.parentNode.parentNode.dataset.team === 'video'; })[0];
      out.goodStillChecked = cb2.checked;
      walk($('setBody')).filter(function (n) { return n.dataset && n.dataset.unknown === '1'; }).forEach(function (n) { n.checked = false; n.dispatch('change'); });
      await press('skills'); out.skillsBody = sets().slice(-1)[0]; out.skillsNote = noteOf('skills'); }
    // ⑥ 機器：唯讀，沒有儲存鈕
    page('⑥ 機器與遠端');
    out.machineButtons = buttonsIn($('setBody'));
    // ⑨ 工程區入口關掉：左欄入口隱藏
    page('⑨ 工程區');
    const ee = byLabel('左欄顯示工程區入口'); ee.checked = false; ee.dispatch('change');
    await press('eng');
    out.engBody = sets().slice(-1)[0];
    out.engEntryAfter = $('openEng').hidden;
    out.writes = fetchLog.filter(function (r) { return ['assign', 'run-control', 'run-start', 'agent-launch', 'reply', 'gate-resolve', 'chief-say'].indexOf(r.verb) >= 0; }).length;
    out.allSetBodies = sets();
  } else if (SCENARIO === 'fset2') {
    // 2-F Codex 第 1 輪的缺口：整數檢查、409 逐欄比對、儲存中又改、其實存到了、執行到一半鎖住、WRITE_FAILED、只送改的欄、讀取競態
    const byLabel = function (l) { return walk($('setBody')).filter(function (n) { return n.attrs && n.attrs['aria-label'] === l; })[0]; };
    const saveBtn = function (sec) { return walk($('setBody')).filter(function (n) { return n.tagName === 'BUTTON' && n.dataset.save === sec; })[0]; };
    const page = function (label) { findButton(label, $('setNav')).click(); };
    const sets = function () { return fetchLog.filter(function (r) { return r.verb === 'settings-set'; }).map(function (r) { return r.body; }); };
    const busy = function () { return /儲存中|查這一筆/.test(text($('setBody'))); };
    const press = async function (sec) { saveBtn(sec).click(); await until(function () { return !busy(); }, 'save ' + sec); await settle(); };
    const noteOf = function (sec) { const b = saveBtn(sec); return b ? text(b.parentNode) : null; };
    const setIn = function (label, v) { const n = byLabel(label); n.value = v; n.dispatch(n.tagName === 'SELECT' ? 'change' : 'input'); };
    const sp = path.join(TALK, 'settings.json');
    const writeSettings = function (fn) { let cur = {}; try { cur = JSON.parse(fs.readFileSync(sp, 'utf8')); } catch (e) { cur = { v: 1 }; } fn(cur); fs.writeFileSync(sp, JSON.stringify(cur)); };
    await until(function () { return byClass($('groups'), 'g').length > 0; }, 'boot');
    await settle();
    $('openSet').click();
    await until(function () { return reqs('settings').length >= 2 && !/讀取中/.test(text($('setBody'))); }, 'settings');
    await settle();
    // 整數檢查：8.5、空白 → 不送
    page('⑤ 派工規則');
    const n0 = sets().length;
    setIn('最多派出工單數', '8.5'); await press('rules'); out.halfNote = noteOf('rules');
    setIn('最多派出工單數', ''); await press('rules'); out.emptyNote = noteOf('rules');
    out.sentForBadInts = sets().length - n0;
    // 409：逐欄「目前 → 你改的」
    setIn('最多派出工單數', '8');
    writeSettings(function (c) { c.rules = { max_tasks: 12 }; });
    await press('rules');
    out.conflictNote = noteOf('rules');
    out.inputAfter409 = byLabel('最多派出工單數').value;
    // 儲存中又改：送 8 的回應扣住，期間改成 7；放行後 8 存到、7 還在框裡，再按就送 7
    fetchOverride.holdNext = { verb: 'settings-set' };
    const hold = fetchOverride.holdNext;
    saveBtn('rules').click();
    await until(function () { return hold.arrived === true; }, 'held set');
    out.disabledWhileSaving = saveBtn('rules').disabled;
    setIn('最多派出工單數', '7');
    hold.release();
    await until(function () { return !busy(); }, 'release'); await settle();
    out.afterHoldNote = noteOf('rules');
    out.afterHoldInput = byLabel('最多派出工單數').value;
    out.fileAfterHold = JSON.parse(fs.readFileSync(sp, 'utf8')).rules.max_tasks;
    await press('rules');
    out.secondBody = sets().slice(-1)[0];
    out.fileAfterSecond = JSON.parse(fs.readFileSync(sp, 'utf8')).rules.max_tasks;
    // 其實存到了（後端生效、頁面收到 504）：查帳＝completed → 已存，不重送
    const s0 = sets().length;
    fetchOverride.setApplyThenFail = 1;
    setIn('換家門檻百分比', '85'); await press('quota');
    out.appliedNote = noteOf('quota');
    out.appliedSends = sets().length - s0;
    out.appliedFile = JSON.parse(fs.readFileSync(sp, 'utf8')).quota.switch_at_percent;
    out.appliedLookups = reqs('settings').filter(function (r) { return r.body && r.body.retry_request; }).map(function (r) { return r.body; });
    // 執行到一半（帳是 pending）：鎖住、欄位停用、按鈕變「再查一次」、再按只查不送；帳變 completed 後解鎖
    fetchOverride.setFailPending = 1;
    setIn('額度資料有效小時', '8');
    const p0 = sets().length;
    await press('quota');
    out.pendingNote = noteOf('quota');
    out.pendingButton = text(saveBtn('quota'));
    out.pendingDisabled = byLabel('額度資料有效小時').disabled && byLabel('換家門檻百分比').disabled;
    await press('quota');
    out.pendingResends = sets().length - p0;
    const pendBody = sets().slice(-1)[0];
    fs.writeFileSync(fetchOverride.pendingLedger, JSON.stringify({ retry_request: pendBody.retry_request, verb: 'json:settings-set', digest: 'x', state: 'completed', started_at: 'now', finished_at: 'now', result: { ok: true, section: 'quota', changed: ['max_age_hours'], backup_dir: 'B_DIR' } }));
    writeSettings(function (c) { c.quota = Object.assign({}, c.quota || {}, { max_age_hours: 8 }); });
    await press('quota');
    out.resolvedNote = noteOf('quota');
    out.resolvedButton = text(saveBtn('quota'));
    out.resolvedEnabled = !byLabel('額度資料有效小時').disabled;
    // WRITE_FAILED：照實說，不說已還原；附備份路徑
    fetchOverride.setFail = [[422, JSON.stringify({ ok: false, code: 'WRITE_FAILED', message: '設定寫入失敗；還原失敗：profile.json', backup_dir: 'X_BACKUP', etag: 'e' })]];
    setIn('換家門檻百分比', '80'); await press('quota');
    out.writeFailedNote = noteOf('quota');
    // 只改 bot 的模型：只送 model
    page('② 模型與引擎');
    setIn('剪輯師 模型', 'opus'); await press('bots');
    out.botsBody = sets().slice(-1)[0];
    // 讀取競態：第一次讀的回應扣住（舊值），期間改檔、再讀一次（新值）；放行舊回應後畫面仍是新值
    page('⑤ 派工規則');
    fetchOverride.holdNext = { verb: 'settings' };
    const h2 = fetchOverride.holdNext;
    $('setClose').click(); $('openSet').click();
    await until(function () { return h2.arrived === true; }, 'held settings');
    writeSettings(function (c) { c.rules = { max_tasks: 5 }; });
    $('setClose').click(); $('openSet').click();
    await until(function () { return byLabel('最多派出工單數') && byLabel('最多派出工單數').value === '5'; }, 'fresh read');
    h2.release();
    await settle();
    out.raceValue = byLabel('最多派出工單數').value;
    out.violations2 = violations.length;
    // 第 3 輪：已知「執行到一半」時查帳失敗不降級；重開設定再按也只查不送
    fetchOverride.setFailPending = 1;
    setIn('額度資料有效小時', '9');
    const q0 = sets().length;
    await press('quota');
    out.knownPending = text(saveBtn('quota'));
    fetchOverride.settingsFail = 1;
    await press('quota');
    out.lookupFailNote = noteOf('quota');
    out.lookupFailButton = text(saveBtn('quota'));
    out.lookupFailBanner = /重讀失敗/.test(text($('setBody')));
    $('setClose').click(); $('openSet').click();
    await until(function () { return !/讀取中/.test(text($('setBody'))) && saveBtn('quota'); }, 'reopen'); await settle();
    await press('quota');
    out.pendingSendsAfterReopen = sets().length - q0;
    out.afterReopenButton = text(saveBtn('quota'));
    // 409 之後重讀失敗：說重讀失敗，不說「已經一樣」
    setIn('最多派出工單數', '6');
    writeSettings(function (c) { c.rules = { max_tasks: 11 }; });
    fetchOverride.settingsFail = 1;
    await press('rules');
    out.conflictReadFailNote = noteOf('rules');
    out.conflictReadFailBanner = /重讀失敗/.test(text($('setBody')));
  } else if (SCENARIO === 'logi') {
    // 2-G 後勤：左欄紅字／過時灰字、任務展開最後一行、點紅字進工程區明細；寫一份新快照後下一輪恢復
    await until(function () { return byClass($('groups'), 'g').length > 0 && byClass($('tasks'), 't').length > 0; }, 'boot');
    await settle();
    out.logiHidden = $('logi').hidden; out.logiText = text($('logi')); out.logiButtons = buttonsIn($('logi'));
    const alertBtn = walk($('logi')).filter(function (n) { return n.tagName === 'BUTTON'; })[0];
    byClass($('tasks'), 'th')[0].click();
    await until(function () { const t = byClass($('tasks'), 'texp')[0]; return t && !/讀取中/.test(text(t)); }, 'detail');
    await settle();
    const lastP = function () { const d = byClass($('tasks'), 'texp')[0]; const ps = d.childNodes.filter(function (n) { return n.tagName === 'P'; }); return ps[ps.length - 1]; };
    out.lastLine = text(lastP()); out.lastCls = lastP().className;
    out.detailLogiCount = (text(byClass($('tasks'), 'texp')[0]).match(/後勤：/g) || []).length;
    const w0 = fetchLog.length;
    if (alertBtn) {
      alertBtn.click(); await settle();
      out.engOpen = !$('eng').hidden;
      out.engText = text($('engBody'));
      out.engRows = walk($('engBody')).filter(function (n) { return n.tagName === 'TR' && n.dataset.check; }).map(function (n) { return [n.dataset.check, n.className, text(n), n.childNodes.filter(function (c) { return c.tagName === 'TD'; }).map(text)]; });
      out.engButtons = buttonsIn($('engBody'));
      out.chipPressed = walk($('engRuns')).filter(function (n) { return n.tagName === 'BUTTON' && n.getAttribute('aria-pressed') === 'true'; }).map(text);
      $('engClose').click();
    }
    out.fetchesFromClick = fetchLog.slice(w0).map(function (r) { return r.verb; });
    const hp = path.join(TALK, 'reports', 'monitor', 'health.json');
    fs.mkdirSync(path.dirname(hp), { recursive: true });
    fs.writeFileSync(hp, JSON.stringify({ schema: 'mybots.health/1', generated_at: new Date().toISOString(), generator: 't', by: 'ops', overall: 'ok', summary: '後勤：恢復 4/4 ✓', checks: [], anomalies: [] }));
    tick(15000);
    await until(function () { return /恢復/.test(text(lastP())); }, 'recovered'); await settle();
    out.afterHidden = $('logi').hidden; out.afterText = text($('logi')); out.afterLast = text(lastP()); out.afterCls = lastP().className;
    out.writes = fetchLog.filter(function (r) { return ['assign', 'run-control', 'run-start', 'agent-launch', 'reply', 'gate-resolve', 'chief-say', 'settings-set'].indexOf(r.verb) >= 0; }).length;
  } else if (SCENARIO === 'cancel') {
    await until(function () { return byClass($('tasks'), 't').length > 0; }, 'tasks');
    await settle();
    out.cancel = await (await fetch(BASE + '/bots/api/run-control', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Agent-Loop-Token': 'test-token-abc'},
      body: JSON.stringify({run_id: 'run_20261019_100000_aaaaaa', action: 'cancel', reason: 'Operator 取消 <b>保留文字</b>'})
    })).json();
    await sandbox.loadMon();
    await sandbox.loadThread('run_20261019_100000_aaaaaa', true);
    const card = byClass($('tasks'), 't').filter(function (n) { return n.dataset.run === 'run_20261019_100000_aaaaaa'; })[0];
    byClass(card, 'th')[0].click(); await settle();
    out.card = text(card); out.tasks = tasksView(); out.mon = await sandbox.api('monitor', {});
    out.thread = await sandbox.api('thread', {run_id: 'run_20261019_100000_aaaaaa', view: 'boss'});
  } else if (SCENARIO === 'unwired') {
    await until(function () { return /還沒接上/.test(text($('quota')) || '') && /還沒接上/.test(text($('tasks')) || ''); }, 'unwired');
    await settle();
    out.quota = text($('quota')); out.tasks = text($('tasks')); out.panes = text($('panes'));
    out.groups = groupsView().length;
    $('openSet').click();
    await until(function () { return /還沒接上/.test(text($('setBody')) || ''); }, 'settings unwired');
    await settle();
    out.set = text($('setBody'));
  } else {
    throw new Error('unknown scenario ' + SCENARIO);
  }
  process.stdout.write(JSON.stringify(Object.assign({ created: Array.from(new Set(created)).sort() }, out, { violations: violations, alerts: alerts })));
}

main().catch(function (e) { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
