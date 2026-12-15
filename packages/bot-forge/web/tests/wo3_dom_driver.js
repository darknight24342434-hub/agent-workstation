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
const fetchOverride = { runsDelay: false };

function fetch_(url, opts) {
  const u = String(url);
  const rec = { url: u, verb: u.indexOf('/bots/api/') === 0 ? u.slice('/bots/api/'.length) : u, body: opts && opts.body ? JSON.parse(opts.body) : null };
  fetchLog.push(rec);
  inflight++;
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


// ---- WO3（2026-10-19）三分頁情境：上面是從 wu8b_dom_driver.js 複製的 DOM 替身與工具（不是瀏覽器） ----
// usage: node wo3_dom_driver.js <base_url> <index.html> <tree_root> <scenario> [initial_hash]
const intervalMs = function () { return Array.from(intervals.values()).map(function (i) { return i.ms; }).sort(); };
const evTypes = function () { return byClass($('evList'), 'ev').map(function (n) { return n.dataset.type; }); };
function cellsView() {
  return byClass($('dockCells'), 'cell').map(function (c) {
    return { cell: c.dataset.cell, state: c.dataset.state, attention: c.dataset.attention, text: text(c) };
  });
}
function qcardsView() {
  return byClass($('monBody'), 'qcard').map(function (c) { return { engine: c.dataset.engine, level: c.dataset.level, text: text(c) }; });
}
async function waitText(id, re, what) {
  await until(function () { return $(id) && re.test(text($(id)) || ''); }, what);
  await settle();
}

async function main() {
  await boot();
  const out = {};
  if (SCENARIO === 'tabs') {
    out.navLabels = [text($('navBench')), text($('navRuns')), text($('navMon'))];
    out.mobileTabs = walk($('tabs')).filter(function (n) { return n.tagName === 'BUTTON'; }).map(function (b) { return b.dataset.tab; });
    await until(function () { return byClass($('dockCells'), 'cell').length > 0; }, 'dock cells');
    out.benchTab = $('main').dataset.tab; out.dockHiddenBench = $('agentDock').hidden;
    out.cells = cellsView(); out.dockToggle = text($('dockToggle')); out.dockSrc = text($('dockSrc'));
    out.intervalsBench = intervalMs();
    await openBoard();
    out.boardTab = $('main').dataset.tab; out.dockHiddenBoard = $('agentDock').hidden; out.boardHash = location_.hash;
    out.intervalsBoard = intervalMs();
    $('navMon').click();
    await until(function () { return byClass($('monBody'), 'qcard').length > 0 && byClass($('monBody'), 'montree').length > 0; }, 'monitor');
    await settle();
    out.monTab = $('main').dataset.tab; out.monHash = location_.hash; out.dockHiddenMon = $('agentDock').hidden;
    out.pressed = [$('navBench'), $('navRuns'), $('navMon')].map(function (b) { return b.getAttribute('aria-pressed'); });
    out.qcards = qcardsView(); out.quotaText = text($('quotaPanel'));
    out.warnText = text($('warnPanel')); out.runningText = text($('runningPanel'));
    out.monTrees = byClass($('monBody'), 'montree').map(function (t) { return { run: t.dataset.run, text: text(t) }; });
    out.monButtons = buttonsIn($('monBody'));
    out.intervalsMon = intervalMs();
    const monFetch = reqs('monitor').length, quotaFetch = reqs('quota').length;
    Array.from(intervals.values()).filter(function (i) { return i.ms === 15000; })[0].fn(); await settle();
    out.monTickFetched = [reqs('monitor').length - monFetch, reqs('quota').length - quotaFetch];
    doc.visibilityState = 'hidden'; doc.dispatch('visibilitychange');
    out.intervalsMonHidden = intervalMs();
    doc.visibilityState = 'visible'; doc.dispatch('visibilitychange'); await settle();
    $('navBench').click(); await settle();
    out.backTab = $('main').dataset.tab; out.backHash = location_.hash; out.dockHiddenBack = $('agentDock').hidden;
    out.intervalsBack = intervalMs();
    $('dockToggle').click(); await settle();
    out.cellsHiddenAfterToggle = $('dockCells').hidden; out.intervalsDockClosed = intervalMs();
  } else if (SCENARIO === 'thread') {
    await until(function () { return $('evList') && byClass($('evList'), 'ev').length > 0; }, 'events');
    await until(function () { return $('outPanel'); }, 'outputs');
    await settle();
    out.tab = $('main').dataset.tab;
    out.types = evTypes();
    out.firstEv = text(byClass($('evList'), 'ev')[0]);
    out.outText = text($('outPanel'));
    out.delivRows = byClass($('outPanel'), 'deliv').map(text);
    out.qcRows = walk($('qcTable')).filter(function (n) { return n.tagName === 'TR'; }).length - 1;
    out.pending = walk($('runsBody')).filter(function (n) { return n.tagName === 'BUTTON' && n.dataset.pending === '1'; })
      .map(function (b) { return { label: text(b), disabled: b.disabled, title: b.title }; });
    out.treeStillThere = byClass($('runsBody'), 'node').length;
    out.controls = buttonsIn(byClass($('runsBody'), 'runctl')[0] || doc.body).filter(function (l) { return l === '暫停' || l === '加派'; });
    out.sourceHint = text($('eventsPanel')).indexOf('run.json') >= 0;
    // 篩選：關掉品管互驗
    const qcBox = walk($('eventsPanel')).filter(function (n) { return n.tagName === 'INPUT' && n.dataset.group === 'qc'; })[0];
    qcBox.checked = false; qcBox.dispatch('change'); await settle();
    out.typesNoQc = evTypes();
    // 只看影音隊
    const sel = $('evRun');
    out.runOptions = walk(sel).filter(function (n) { return n.tagName === 'OPTION'; }).map(text);
    sel.value = walk(sel).filter(function (n) { return n.tagName === 'OPTION'; })[2].value; sel.dispatch('change'); await settle();
    out.childOnly = byClass($('evList'), 'ev').map(function (n) { return n.className; });
    sel.value = 'all'; sel.dispatch('change'); await settle();
    // 展開互驗串
    findButton('展開', $('pairsPanel')).click();
    await until(function () { return byClass($('pairsPanel'), 'msg').length === 2; }, 'pair messages');
    await settle();
    out.pairText = text($('pairsPanel'));
    // 開資料夾 → 進子資料夾 → 預覽檔案
    findButton('開資料夾', $('outPanel')).click();
    await until(function () { return $('peekBox') && /facts\.md/.test(text($('peekBox')) || ''); }, 'peek dir');
    out.peekDir = text($('peekBox'));
    findButton('進入', $('peekBox')).click();
    await until(function () { return /介紹包\.md/.test(text($('peekBox')) || ''); }, 'peek sub dir');
    findButton('預覽', $('peekBox')).click();
    await until(function () { return byClass($('peekBox'), 'peektext').length === 1; }, 'peek file');
    out.peekFile = text(byClass($('peekBox'), 'peektext')[0]);
    out.peekReqs = reqs('peek').map(function (r) { return r.body.path; });
    findButton('關閉', $('dlgBox')).click();
    out.threadReqs = reqs('thread').map(function (r) { return r.body; });
  } else if (SCENARIO === 'task') {
    await until(function () { return $('evList') && byClass($('evList'), 'ev').length > 0; }, 'task events');
    await settle();
    out.head = text($('runsHead'));
    out.types = evTypes();
    out.detail = text($('taskDetail'));
    out.threadReqs = reqs('thread').map(function (r) { return r.body; });
  } else if (SCENARIO === 'solo') {
    await openBoard();
    await until(function () { return byClass($('soloTasks'), 'taskrow').length > 0; }, 'solo rows');
    out.soloRows = byClass($('soloTasks'), 'taskrow').map(function (r) { return r.dataset.task; });
    byClass($('soloTasks'), 'taskrow')[0].click();
    await until(function () { return $('taskDetail') && $('evList'); }, 'task detail');
    await settle();
    out.hash = location_.hash;
  } else if (SCENARIO === 'launch') {
    await until(function () { return byClass($('dockCells'), 'cell').length > 0; }, 'dock cells');
    const before = byClass($('dockCells'), 'cell').length;
    await clickAndWaitDialog($('btnLaunch'), '開格');
    out.engineOptions = walk($('launchEngine')).filter(function (n) { return n.tagName === 'OPTION'; }).map(function (o) { return o.value; });
    out.botOptions = walk($('launchBot')).filter(function (n) { return n.tagName === 'OPTION'; }).map(function (o) { return o.value; });
    out.startChecked = $('launchStart').checked;
    $('launchEngine').value = 'claude'; $('launchBot').value = 'scout';
    findButton('開格', $('dlgBox')).click();
    await settle();
    out.emptyPromptError = text(byClass($('dlgBox'), 'form-err')[0]); out.sentWithoutPrompt = reqs('agent-launch').length;
    $('launchPrompt').value = '整理上傳區的檔名';
    const agentsBefore = reqs('agents').length;
    findButton('開格', $('dlgBox')).click();
    await until(function () { return reqs('agent-launch').length === 1; }, 'launch sent');
    // 成功：對話框關掉、提示「已登記／已開格並啟動」並重讀格子；失敗：原因留在對話框
    await until(function () { return /已登記|已開格/.test(text($('toast')) || '') && reqs('agents').length > agentsBefore; }, 'launch result');
    await settle();
    out.launchBody = reqs('agent-launch')[0].body;
    out.dialogText = text($('dlgBox'));
    out.toast = text($('toast'));
    out.cellsBefore = before; out.cellsAfter = byClass($('dockCells'), 'cell').length;
    out.firstCell = text(byClass($('dockCells'), 'cell')[0]);
  } else if (SCENARIO === 'approve') {
    await until(function () { return $('qcTable') && findButton('人工判通過', $('qcTable')); }, 'approve button');
    await settle();
    out.approveButtons = walk($('qcTable')).filter(function (n) { return n.tagName === 'BUTTON' && text(n) === '人工判通過'; }).length;
    await clickAndWaitDialog(findButton('人工判通過', $('qcTable')), '確定判通過');
    findButton('確定判通過', $('dlgBox')).click();
    await settle();
    out.emptyError = text(byClass($('dlgBox'), 'form-err')[0]); out.callsBeforeReason = reqs('run-control').length;
    $('approveReason').value = 'Operator看過腳本，可用';
    const threadBefore = reqs('thread').length;
    findButton('確定判通過', $('dlgBox')).click();
    await until(function () { return reqs('run-control').length === 1; }, 'approve sent');
    await until(function () { return reqs('thread').length > threadBefore || /：/.test(text(byClass($('dlgBox'), 'form-err')[0]) || ''); }, 'approve result');
    await settle();
    out.body = reqs('run-control')[0].body;
    out.after = text(byClass($('dlgBox'), 'form-err')[0]) || text($('toast'));
    await until(function () { return /人工判通過：/.test(text($('qcTable')) || '') || /：/.test(text(byClass($('dlgBox'), 'form-err')[0]) || ''); }, 'manual pass shown');
    await settle();
    out.qcAfter = text($('qcTable'));
  } else if (SCENARIO === 'gates') {
    await until(function () { return $('evList') && findButton('回答 ask', $('evList')); }, 'ask button');
    await settle();
    out.source = text($('eventsPanel'));
    out.summary3 = byClass($('evList'), 'ev').filter(function (n) { return n.dataset.type === 'worker_done'; }).map(text).join('|');
    await clickAndWaitDialog(findButton('回答 ask', $('evList')), '送出回答');
    out.askOptions = walk($('askPick')).filter(function (n) { return n.tagName === 'OPTION'; }).map(text);
    $('askPick').value = '60'; $('askPick').dispatch('change');
    out.askFilled = $('askAnswer').value;
    findButton('送出回答', $('dlgBox')).click();
    await until(function () { return reqs('reply').length === 1; }, 'reply sent');
    await settle();
    out.replyBody = reqs('reply')[0].body;
    out.replyDialog = text($('dlgBox')); out.replyToast = text($('toast'));
    findButton('取消', $('dlgBox')) && findButton('取消', $('dlgBox')).click();
    await settle();
    await clickAndWaitDialog(findButton('放行閘', $('evList')), '確定放行');
    findButton('確定放行', $('dlgBox')).click();
    await until(function () { return reqs('gate-resolve').length === 1; }, 'gate sent');
    await settle();
    out.gateBody = reqs('gate-resolve')[0].body;
    out.gateDialog = text($('dlgBox'));
    out.rejectButton = !!findButton('駁回', $('evList'));
  } else if (SCENARIO === 'taskpoll') {
    // 工作台選一個有進行中任務的 bot → 10 秒任務輪詢；切到監控要停、回來要恢復
    await until(function () { return byClass($('botList'), 'botcard').length > 0; }, 'bot cards');
    const card = byClass($('botList'), 'botcard').filter(function (c) { return /寫手/.test(text(c)); })[0];
    card.click();
    await until(function () { return Array.from(intervals.values()).some(function (i) { return i.ms === 10000; }); }, 'task polling');
    await settle();
    out.before = intervalMs();
    $('navMon').click();
    await until(function () { return $('main').dataset.tab === 'mon'; }, 'mon tab');
    await settle();
    out.onMon = intervalMs();
    const tick = reqs('tasks').length;
    out.monTasksFetched = 0;
    $('navBench').click(); await settle();
    out.back = intervalMs(); out.backTab = $('main').dataset.tab;
    out.tasksFetchedWhileAway = reqs('tasks').length - tick;
  } else if (SCENARIO === 'agentretry') {
    // 第一次讀狀態檔就失敗（寫到一半）：要排定時重試；檔案好了之後下一輪就出現格子
    await until(function () { return /讀不到格子狀態/.test(text($('dockSrc')) || ''); }, 'first load error');
    await settle();
    out.errorText = text($('dockSrc')); out.intervalsAfterError = intervalMs();
    fs.writeFileSync(path.join(TALK, 'monitor', 'half.json'), fs.readFileSync(path.join(TALK, 'monitor', 'agents.json')));
    Array.from(intervals.values()).filter(function (i) { return i.ms === 12000; })[0].fn();
    await until(function () { return byClass($('dockCells'), 'cell').length > 0; }, 'cells after retry');
    await settle();
    out.cellsAfter = byClass($('dockCells'), 'cell').length; out.srcAfter = text($('dockSrc'));
    out.intervalsAfterOk = intervalMs();
  } else if (SCENARIO === 'unwired') {
    await settle();
    await until(function () { return /還沒接上/.test(text($('dockSrc')) || ''); }, 'dock unwired');
    out.dockSrc = text($('dockSrc'));
    out.intervalsBench = intervalMs();
    await until(function () { return $('threadPanel') && /簡版/.test(text($('threadPanel')) || ''); }, 'simple thread');
    await settle();
    out.simple = text($('threadPanel'));
    out.simpleTypes = evTypes();
    out.treeStillThere = byClass($('runsBody'), 'node').length;
    $('navMon').click();
    await until(function () { return /還沒接上/.test(text($('monBody')) || ''); }, 'mon unwired');
    await settle();
    out.mon = text($('monBody'));
  } else {
    throw new Error('unknown scenario ' + SCENARIO);
  }
  process.stdout.write(JSON.stringify(Object.assign({ created: Array.from(new Set(created)).sort() }, out, { violations: violations, alerts: alerts })));
}

main().catch(function (e) { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
