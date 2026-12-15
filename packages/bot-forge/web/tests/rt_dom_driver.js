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
  if (u === '/bots/api/chief-log') {
    fetchLog.push({url:u,verb:'chief-log',body:JSON.parse(opts.body)});
    return Promise.resolve(new Response(JSON.stringify(rtLog), {status:200,headers:{'Content-Type':'application/json'}}));
  }
  if (u === '/bots/api/chief-say' && !(fetchOverride.sayFail && fetchOverride.sayFail.length)) {
    fetchLog.push({url:u,verb:'chief-say',body:JSON.parse(opts.body)});
    return Promise.resolve(new Response(JSON.stringify({ok:true, mode:'fast_gate'}), {status:200,headers:{'Content-Type':'application/json'}}));
  }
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

const rtStore = SCENARIO === 'rt_saved' ? {'mybots.mode':'roundtable','mybots.lineup':'省錢'} : {};
const sandbox = {
  localStorage: {getItem: function(k){return rtStore[k] || null;}, setItem: function(k,v){rtStore[k]=v;}},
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


const RID = 'run_20261015_080000_aaaaaa';
const rtLog = {
  ok:true,last_seq:3, turn:{status:'idle'}, chief:{},
  lineups:[{name:'深度'},{name:'省錢'}],
  pending:{gates:[{run_id:RID,gate_id:'g_ceo',options:['gpt-6.1-sol','claude-opus-5-5']}],confirms:[],questions:[]},
  messages:[
    {seq:1,msg_id:'rt1',role:'chief',kind:'roundtable',run_id:RID,text:'圓桌建議先寫文案',
     data:{path:path.join(TALK,'runs','roundtable.json'),fusion_record_path:'javascript:<img src=x onerror=alert(1)>'}},
    {seq:2,msg_id:'rt2',role:'chief',kind:'ceo_choice',run_id:RID,text:'請選 CEO',
     data:{options:['gpt-6.1-sol','claude-opus-5-5'],paid_models:[]}},
    {seq:3,msg_id:'rt3',role:'chief',kind:'confirm_request',run_id:RID,text:'確認每隊模型',
     data:{team_models:{'team:video':{engine:'codex',model:'gpt-6.1-sol',why:'導演需要精確執行'}}}}
  ]
};
if (SCENARIO === 'rt_multi') {
  const secondRun = 'run_20261015_080000_bbbbbb';
  rtLog.pending.gates.push({run_id:secondRun,gate_id:'g_ceo',options:['gpt-6.1-sol','claude-opus-5-5']});
  rtLog.messages.push({seq:4,msg_id:'rt4',role:'chief',kind:'ceo_choice',run_id:secondRun,text:'另一個任務',data:{options:['gpt-6.1-sol','claude-opus-5-5'],paid_models:[]}});
  rtLog.last_seq = 4;
}
if (SCENARIO === 'rt_quota') {
  rtLog.messages[2].data.quota_notice = '部分引擎用量已達換家門檻，實際執行模型可能調整。';
  rtLog.messages[2].data.quota_warnings = {'team:video':{text:'本週用量已達 96%，可能改由 GPT 執行'}};
  rtLog.messages.push({seq:4,msg_id:'switched',role:'chief',kind:'execution_changed',run_id:RID,
    text:'導演隊這步改由 GPT 執行（原因：Claude 額度）',data:{actual_executor:'codex',actual_model:'gpt-6.1-sol'}});
  rtLog.last_seq = 4;
}
async function main() {
  await boot(); await settle();
  const out = {initialMode:$('chatMode').value,initialLineup:$('chatLineup').value};
  $('chatMode').value='roundtable'; $('chatMode').dispatch('change');
  out.lineupVisible = !$('lineupWrap').hidden;
  out.names = $('chatLineup').childNodes.map(text);
  out.cards = chatView(); out.ceoButtons = buttonsIn(byClass($('chatLog'),'rt-ceo-options')[0]);
  out.table = text(byClass($('chatLog'),'rt-team-models')[0]);
  out.details = byClass($('chatLog'),'card').map(text);
  if (SCENARIO === 'rt_quota') {
    out.quotaNotice = text(byClass($('chatLog'),'rt-quota-notice')[0]);
    out.switchMessages = chatView().filter(function(m){return /導演隊這步改由 GPT/.test(m.text);});
    const task = byClass($('tasks'),'t').filter(function(n){return n.dataset.run === 'run_20261019_100000_aaaaaa';})[0];
    walk(task).filter(function(n){return n.tagName === 'BUTTON';})[0].click();
    await until(function(){return /實際執行模型/.test(text(byClass($('tasks'),'texp')[0]) || '');}, 'actual task model');
    out.taskDetail = text(byClass($('tasks'),'texp')[0]);
  }
  fetchOverride.sayFail = [[504, JSON.stringify({ok:false,code:'TIMEOUT',message:'timeout'})]];
  findButton('gpt-6.1-sol', $('chatLog')).click(); await settle();
  out.retryInput = $('chatIn').value;
  out.unsure = text($('chatLog'));
  // Changing controls while the result is unknown must preserve the original payload and retry id.
  $('chatMode').value='direct'; $('chatMode').dispatch('change');
  $('chatLineup').value='省錢'; $('chatLineup').dispatch('change');
  findButton('gpt-6.1-sol', $('chatLog')).click(); await settle();
  if (SCENARIO === 'rt_multi') {
    fetchOverride.sayFail = [[504, JSON.stringify({ok:false,code:'TIMEOUT',message:'timeout'})]];
    findButton('gpt-6.1-sol', $('chatLog')).click(); await settle();
    const secondCard = walk($('chatLog')).filter(function(n){return n.dataset && n.dataset.kind === 'ceo_choice';})[1];
    findButton('gpt-6.1-sol', secondCard).click(); await settle();
  }
  out.says = reqs('chief-say').map(function(r){return r.body;});
  out.saved = rtStore;
  out.footer = walk(doc.body).filter(function(n){return n.tagName==='FOOTER';}).map(function(n){return n.className;});
  out.links = walk($('chatLog')).filter(function(n){return n.tagName==='A';}).map(function(n){return n.getAttribute('href');});
  process.stdout.write(JSON.stringify(Object.assign({created:Array.from(new Set(created)).sort()},out,{violations:violations,alerts:alerts})));
}
main().catch(function(e){process.stderr.write(String(e.stack || e));process.exit(1);});
