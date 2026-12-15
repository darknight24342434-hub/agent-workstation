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

async function main() {
  const ids = JSON.parse(fs.readFileSync(path.join(TALK, 'ids.json'), 'utf8'));
  const A = ids.chiefRun, C = ids.childRun, D = ids.runningRun;
  await boot();
  const out = {};
  if (SCENARIO === 'list') {
    out.chiefCard = text($('chiefCard'));
    out.chiefDisabled = $('chiefCard').disabled;
    out.tabBefore = $('main').dataset.tab;
    await openBoard();
    out.tab = $('main').dataset.tab;
    out.hash = location_.hash;
    out.navPressed = $('navRuns').getAttribute('aria-pressed');
    out.rows = rowsView();
    out.legend = text($('runLegend'));
    out.filterOptions = walk($('runFilter')).filter(function (n) { return n.tagName === 'OPTION'; }).map(text);
    const sel = $('runFilter');
    out.filtered = {};
    ['paused', 'running', 'done', 'failed', 'all'].forEach(function (v) {
      sel.value = v; sel.dispatch('change');
      out.filtered[v] = rowsView().map(function (r) { return r.run; });
    });
    out.emptyFilterText = null;
    out.runsRequests = reqs('runs').length;
  } else if (SCENARIO === 'detail') {
    await openBoard();
    await openRunRow(A);
    out.hash = location_.hash;
    out.nodes = nodesView();
    out.paths = pathCount();
    out.pathPairs = pathPairs();
    out.treePaths = trees().map(treePaths);
    out.parentCtl = sectionButtons(A);
    out.childCtl = sectionButtons(C);
    out.sectionText = text(sectionOf(A));
    out.childSectionText = text(sectionOf(C));
    out.upstream = byClass($('runsBody'), 'nup').map(text);
    out.kindLabels = out.nodes.map(function (n) { return n.nk; });
    // detail panel of the failed step and of the pending added step
    const a2 = nodeOf(A, 'a2');
    ownButton(a2, '詳情').click();
    await until(function () { return reqs('task').length > 0; }, 'task request');
    await settle();
    out.detailText = text(byClass(nodeOf(A, 'a2'), 'ndetail')[0]);
    ownButton(nodeOf(A, 'a3'), '詳情').click();
    await settle();
    out.addedDetail = text(byClass(nodeOf(A, 'a3'), 'ndetail')[0]);
    out.taskReqs = reqs('task').map(function (r) { return r.body; });
    // child link goes to the child run
    ownButton(nodeOf(A, 'a1'), '見子 run').click();
    await until(function () { return location_.hash === '#run=' + C; }, 'hash to child');
    await until(function () { return sectionOf(C) && !sectionOf(A); }, 'child detail only');
    await settle();
    out.childHash = location_.hash;
    out.childTopButtons = sectionButtons(C);
    out.childNodes = nodesView().map(function (n) { return n.run + ':' + n.step; });
    // back to the list
    findButton('← 看板清單', $('runsHead')).click();
    await until(function () { return location_.hash === '#runs'; }, 'hash back');
    await settle();
    out.backHash = location_.hash;
    out.backRows = rowsView().length;
  } else if (SCENARIO === 'running') {
    await openBoard();
    await openRunRow(D);
    out.nodes = nodesView();
    out.ctl = sectionButtons(D);
    out.tabHash = location_.hash;
  } else if (SCENARIO === 'done') {
    await openBoard();
    await openRunRow(ids.doneRun);
    out.ctl = sectionButtons(ids.doneRun);
    out.nodeButtons = nodesView().map(function (n) { return n.buttons; });
    out.text = text(sectionOf(ids.doneRun));
  } else if (SCENARIO === 'controls') {
    await openBoard();
    await openRunRow(A);
    // cancel keeps everything untouched
    await clickAndWaitDialog(sectionBtn(A, '繼續'), '確認繼續');
    out.resumeDialog = text($('dlgBox'));
    dialogCancel(); await settle();
    out.callsAfterCancel = reqs('run-control').length;
    // confirm resume
    await clickAndWaitDialog(sectionBtn(A, '繼續'), '確認繼續');
    await dialogOk('確認繼續');
    await until(function () { return reqs('run-control').length === 1; }, 'resume sent');
    // retry the failed step
    await clickAndWaitDialog(ownButton(nodeOf(A, 'a2'), '重派'), '確認重派');
    out.retryDialog = text($('dlgBox'));
    await dialogOk('確認重派');
    // skip the pending added step
    await clickAndWaitDialog(ownButton(nodeOf(A, 'a3'), '略過'), '確認略過');
    await dialogOk('確認略過');
    // child run own controls: skip i2 and pause-less add carry the child run id
    await clickAndWaitDialog(ownButton(nodeOf(C, 'i2'), '略過'), '確認略過');
    await dialogOk('確認略過');
    await until(function () { return reqs('run-control').length === 4; }, 'four controls sent');
    out.controls = reqs('run-control').map(function (r) { return r.body; });
    out.toast = text($('toast'));
  } else if (SCENARIO === 'pause') {
    await openBoard();
    await openRunRow(D);
    await clickAndWaitDialog(sectionBtn(D, '暫停'), '確認暫停');
    out.dialog = text($('dlgBox'));
    await dialogOk('確認暫停');
    await until(function () { return reqs('run-control').length === 1; }, 'pause sent');
    out.controls = reqs('run-control').map(function (r) { return r.body; });
  } else if (SCENARIO === 'add') {
    await openBoard();
    await openRunRow(A);
    // chief run: teams and bots can be picked
    await clickAndWaitDialog(sectionBtn(A, '加派'), '確認加派');
    const sel = $('ra_to');
    out.chiefOptions = walk(sel).filter(function (n) { return n.tagName === 'OPTION'; }).map(function (o) { return o.value; });
    out.chiefGroups = walk(sel).filter(function (n) { return n.tagName === 'OPTGROUP'; }).map(function (g) { return g.label; });
    // empty brief is stopped inside the dialog
    await dialogOk('確認加派');
    out.emptyError = text(byClass($('dlgBox'), 'form-err')[0]);
    out.callsAfterEmpty = reqs('run-control').length;
    sel.value = 'bot:writer'; sel.dispatch('change');
    $('ra_brief').value = '補一份稿 <b>x</b>'; $('ra_brief').dispatch('input');
    await dialogOk('確認加派');
    await until(function () { return reqs('run-control').length === 1; }, 'add sent');
    // team (child) run: bots only, outsiders are marked
    await settle();
    await clickAndWaitDialog(sectionBtn(C, '加派'), '確認加派');
    const sel2 = $('ra_to');
    out.teamOptions = walk(sel2).filter(function (n) { return n.tagName === 'OPTION'; }).map(function (o) { return { v: o.value, t: text(o) }; });
    out.teamGroups = walk(sel2).filter(function (n) { return n.tagName === 'OPTGROUP'; }).map(function (g) { return g.label; });
    const outsider = out.teamOptions.filter(function (o) { return /越隊/.test(o.t); })[0];
    sel2.value = outsider.v; sel2.dispatch('change');
    out.crossNote = text(walk($('dlgBox')).filter(function (n) { return n.classList.contains('note') && /越隊：/.test(text(n)); })[0]);
    $('ra_brief').value = '跨隊幫忙'; $('ra_brief').dispatch('input');
    await dialogOk('確認加派');
    await until(function () { return reqs('run-control').length === 2; }, 'cross add sent');
    out.controls = reqs('run-control').map(function (r) { return r.body; });
    out.outsider = outsider.v;
  } else if (SCENARIO === 'chief') {
    out.cardText = text($('chiefCard'));
    await clickAndWaitDialog($('chiefCard'), '下一步：確認');
    out.formText = text($('dlgBox'));
    out.countBefore = text($('rs_count'));
    out.requireRows = byClass($('rs_require'), 'pickrow').map(function (r) { return r.dataset.value; });
    // empty need
    await dialogOk('下一步：確認');
    out.emptyError = text(byClass($('dlgBox'), 'form-err')[0]);
    // boundary: the counter text tells the preface estimate
    const m = /佔 (\d+) 字，另留/.exec(text($('rs_count')));
    out.pref = Number(m[1]);
    $('rs_need').value = 'x'.repeat(8000 - out.pref - 40 + 1); $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    out.overError = text(byClass($('dlgBox'), 'form-err')[0]);
    out.overCount = text($('rs_count'));
    $('rs_need').value = '壞\u0009字'; $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    out.ctrlError = text(byClass($('dlgBox'), 'form-err')[0]);
    out.callsBefore = reqs('run-start').length;
    // pick requirements and an attachment
    const pick = function (v) {
      const row = byClass($('rs_require'), 'pickrow').filter(function (r) { return r.dataset.value === v; })[0];
      const cb = walk(row).filter(function (n) { return n.tagName === 'INPUT'; })[0];
      cb.checked = true; cb.dispatch('change');
    };
    pick('team:video'); pick('bot:writer');
    out.countAfterPick = text($('rs_count'));
    addFiles([mkFile('brief.txt', mkBuf(3000, 5))]);
    await until(function () { return allDone(1); }, 'attachment uploaded');
    $('rs_need').value = '做一支 <b>短片</b>\n第二行'; $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
    out.confirmTitle = text(byClass($('dlgBox'), 'dlg-title')[0]);
    out.confirmText = text($('dlgBox'));
    out.callsAtConfirm = reqs('run-start').length;
    await dialogOk('確認送出');
    await until(function () { return reqs('run-start').length === 1; }, 'run-start sent');
    await until(function () { return location_.hash === '#run=run_fixture_1'; }, 'hash to new run');
    await settle();
    out.start = reqs('run-start')[0].body;
    out.hash = location_.hash;
    out.tab = $('main').dataset.tab;
    out.detailText = text($('runsBody'));
    out.uploadBot = reqs('upload')[0] && reqs('upload')[0].body.bot;
    out.assignCount = reqs('assign').length;
  } else if (SCENARIO === 'chiefmax') {
    await openBoard();
    $('navBench').click(); await settle();
    await clickAndWaitDialog($('chiefCard'), '下一步：確認');
    $('rs_need').value = '要多少張'; $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
    out.confirmText = text($('dlgBox'));
  } else if (SCENARIO === 'nochief') {
    out.cardText = text($('chiefCard'));
    out.disabled = $('chiefCard').disabled;
    out.banner = text($('banner'));
    out.bannerShown = $('banner').classList.contains('show');
    out.botCards = doc.querySelectorAll('.botcard').length;
  } else if (SCENARIO === 'team') {
    await until(function () { return findButton('團隊任務'); }, 'team button');
    const tb = doc.querySelectorAll('.ghead button').filter(function (b) { return text(b) === '團隊任務' && !b.disabled; })[0];
    tb.click();
    await until(function () { return $('rs_need'); }, 'team dialog');
    out.hasRequire = !!$('rs_require');
    out.title = text(byClass($('dlgBox'), 'dlg-title')[0]);
    await dialogOk('下一步：確認');
    out.emptyError = text(byClass($('dlgBox'), 'form-err')[0]);
    const m = /佔 (\d+) 字，另留/.exec(text($('rs_count')));
    out.pref = Number(m[1]);
    $('rs_need').value = 'y'.repeat(8000 - out.pref - 40 + 1); $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    out.overError = text(byClass($('dlgBox'), 'form-err')[0]);
    $('rs_need').value = 'y'.repeat(8000 - out.pref - 40); $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
    out.exactAccepted = true;
    out.confirmText = text($('dlgBox'));
    findButton('取消', $('dlgBox')).click();
    await settle();
    out.callsAfterCancel = reqs('run-start').length;
    // second time with a normal need
    tb.click();
    await until(function () { return $('rs_need'); }, 'team dialog again');
    $('rs_need').value = '做一支短片'; $('rs_need').dispatch('input');
    await dialogOk('下一步：確認');
    await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
    out.confirmText2 = text($('dlgBox'));
    await dialogOk('確認送出');
    await until(function () { return reqs('run-start').length === 1; }, 'run-start sent');
    await until(function () { return location_.hash === '#run=run_fixture_1'; }, 'hash to new run');
    out.start = reqs('run-start')[0].body;
    out.assignCount = reqs('assign').length;
  } else if (SCENARIO === 'deeplink') {
    for (let i = 0; i < 60 && !(sectionOf(A) || byClass($('runsBody'), 'runrow').length); i++) await sleepReal(15);
    await settle();
    out.tab = $('main').dataset.tab;
    out.hash = location_.hash;
    out.nodeCount = nodesView().length;
    out.hasDetail = !!sectionOf(A);
    out.rows = rowsView().length;
    out.runReqs = reqs('run').map(function (r) { return r.body; });
    out.runsReqs = reqs('runs').length;
  } else if (SCENARIO === 'polling') {
    await openBoard();
    out.intervalsOnBoard = Array.from(intervals.values()).map(function (i) { return i.ms; }).sort();
    const runsBefore = reqs('runs').length;
    const board = Array.from(intervals.values()).filter(function (i) { return i.ms === 15000; })[0];
    board.fn(); await settle();
    out.tickFetched = reqs('runs').length - runsBefore;
    // hidden: timer removed and a stray tick does nothing
    doc.visibilityState = 'hidden'; doc.dispatch('visibilitychange');
    out.intervalsHidden = Array.from(intervals.values()).map(function (i) { return i.ms; });
    const before = fetchLog.length;
    board.fn(); await settle();
    out.hiddenTickFetched = fetchLog.length - before;
    // visible again: timer back and a fetch happens right away
    doc.visibilityState = 'visible'; doc.dispatch('visibilitychange');
    await settle();
    out.intervalsVisible = Array.from(intervals.values()).map(function (i) { return i.ms; }).sort();
    out.visibleFetched = fetchLog.length - before;
    // leaving the board stops it
    $('navBench').click();
    await settle();
    out.intervalsAfterLeave = Array.from(intervals.values()).map(function (i) { return i.ms; });
    out.tabAfterLeave = $('main').dataset.tab;
    out.hashAfterLeave = location_.hash;
    // detail view polls the run, and a done run stops
    $('navRuns').click(); await settle();
    await openRunRow(A);
    const rb = reqs('run').length;
    Array.from(intervals.values()).filter(function (i) { return i.ms === 15000; })[0].fn(); await settle();
    out.detailTickFetched = reqs('run').length - rb;
    // mobile tab button also opens the board
    $('navBench').click(); await settle();
    doc.querySelectorAll('#tabs button').filter(function (b) { return b.dataset.tab === 'runs'; })[0].click();
    await settle();
    out.mobileTab = $('main').dataset.tab;
    out.mobileHash = location_.hash;
  } else if (SCENARIO === 'hostile') {
    await openBoard();
    out.rowTexts = rowsView().map(function (r) { return r.text; });
    await openRunRow(A);
    out.detail = text($('runsBody'));
    out.nodes = nodesView().length;
    ownButton(nodeOf(A, 'a2'), '詳情').click();
    await settle();
    out.created = Array.from(new Set(created)).sort();
  } else if (SCENARIO === 'servererror') {
    await openBoard();
    out.listText = text($('runsBody'));
    location_.hash = '#run=run_missing_000001';
    await until(function () { return /NOT_FOUND/.test(text($('runsBody')) || ''); }, 'not found text');
    out.detailError = text($('runsBody'));
    out.bannerShown = $('banner').classList.contains('show');
  } else {
    throw new Error('unknown scenario ' + SCENARIO);
  }
  out.violations = violations; out.alerts = alerts;
  out.hashLog = hashLog;
  process.stdout.write(JSON.stringify(Object.assign({ created: Array.from(new Set(created)).sort() }, out, { violations: violations, alerts: alerts })));
}

main().catch(function (e) { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
