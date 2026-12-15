// WU7 page driver: same DOM shim as wu5_dom_driver.js (copied head), plus uploads: File and Web Crypto from Node,
// held and failing upload requests, and the attachment scenarios. usage: node wu7_dom_driver.js <base_url> <index.html> <tree_root> <scenario>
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


// ---- WU7 additions: timers, held and failing uploads, scenarios ----
// Timers with a short delay (upload retry back-off) fire at once; long ones (10 s polling, toasts) stay fake.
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

const holds = [];
let holdUploads = false;
let failUploads = 0;

function fetch_(url, opts) {
  const u = String(url);
  const rec = { url: u, verb: u.indexOf('/bots/api/') === 0 ? u.slice('/bots/api/'.length) : u, body: opts && opts.body ? JSON.parse(opts.body) : null };
  fetchLog.push(rec);
  const real = function () {
    inflight++;
    return fetch(BASE + u, opts).then(function (res) {
      return res.clone().arrayBuffer().then(function () { return res; });
    }).finally(function () { inflight--; });
  };
  if (fetchMode === 'fail') return Promise.reject(new TypeError('fetch failed'));
  if (rec.verb === 'upload') {
    if (failUploads > 0) { failUploads--; return Promise.reject(new TypeError('fetch failed')); }
    if (holdUploads) return new Promise(function (resolve) { holds.push(resolve); }).then(real);
  }
  return real();
}

const sandbox = {
  document: doc, fetch: fetch_, console: console, alert: function (m) { alerts.push(String(m)); },
  setInterval: setInterval_, clearInterval: clearInterval_, setTimeout: setTimeout_, clearTimeout: clearTimeout_,
  crypto: globalThis.crypto, btoa: globalThis.btoa,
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
  for (let i = 0; i < 2000; i++) {
    if (fn()) return true;
    await sleepReal(15);
  }
  throw new Error('timeout waiting for ' + what);
}

const nodeCrypto = require('crypto');
const $ = function (id) { return doc.getElementById(id); };
const text = function (n) { return n ? n.textContent : null; };
const uploadReqs = function () { return fetchLog.filter(function (r) { return r.verb === 'upload'; }); };
const assignReqs = function () { return fetchLog.filter(function (r) { return r.verb === 'assign'; }); };
const runStartReqs = function () { return fetchLog.filter(function (r) { return r.verb === 'run-start'; }); };
const sha256 = function (buf) { return nodeCrypto.createHash('sha256').update(buf).digest('hex'); };

function mkBuf(n, seed) {
  const b = Buffer.alloc(n);
  for (let i = 0; i < n; i++) b[i] = (i * 31 + 7 + (seed || 0)) & 255;
  return b;
}
function mkFile(name, buf) { return new File([buf], name); }

function uploadSummary(list) {
  return list.map(function (r) {
    const b = r.body;
    return { offset: b.offset, size: b.size, sha256: b.sha256, id: b.upload_id || null, dataLen: b.data.length, name: b.name, bot: b.bot };
  });
}

function attachRoot(where) {
  if (where === 'dialog') return walk($('dlgBox')).filter(function (n) { return n.classList.contains('attach'); })[0];
  return $('attachHost');
}
function attachInput(where) {
  return walk(attachRoot(where)).filter(function (n) { return n.tagName === 'INPUT' && n.type === 'file'; })[0];
}
function addFiles(files, where) {
  const inp = attachInput(where);
  inp.files = files;
  inp.dispatch('change');
}
function attachView(where) {
  const root = attachRoot(where);
  return {
    rows: walk(root).filter(function (n) { return n.classList.contains('arow') && n.dataset.name !== undefined; })
      .map(function (r) { return { name: r.dataset.name, text: text(r) }; }),
    notes: walk(root).filter(function (n) { return n.classList.contains('note'); }).map(text),
    bars: walk(root).filter(function (n) { return n.classList.contains('fill'); }).map(function (n) { return n.style.width; }),
    text: text(root)
  };
}
function findButton(label, scope) {
  return walk(scope || doc.body).filter(function (n) { return n.tagName === 'BUTTON' && text(n) === label; })[0] || null;
}
const sendState = function () { const b = $('btnSend'); return { disabled: b.disabled, text: text(b) }; };
const allDone = function (where, n) {
  const rows = attachView(where).rows;
  return rows.length === n && rows.every(function (r) { return /完成|既有/.test(r.text); });
};

async function boot() {
  vm.runInContext(html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('</script>')), sandbox);
  await settle();
}

async function selectBot(id) {
  await until(function () { return doc.querySelectorAll('.botcard').some(function (c) { return c.dataset.bot === id; }); }, 'bot cards');
  doc.querySelectorAll('.botcard').filter(function (c) { return c.dataset.bot === id; })[0].click();
  await until(function () { return text($('cfgBody')).indexOf('上傳區') >= 0 && !$('composer').hidden; }, 'bot selected');
  await settle();
}

async function sendAndConfirm(taskText) {
  $('taskInput').value = taskText;
  $('taskInput').dispatch('input');
  $('btnSend').click();
  await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
  const dialogText = text($('dlgBox'));
  findButton('確認送出', $('dlgBox')).click();
  await until(function () { return assignReqs().length > 0; }, 'assign request');
  await settle();
  return dialogText;
}

async function main() {
  await boot();
  const out = {};
  if (SCENARIO === 'upload3mb') {
    await selectBot('scout');
    const buf = mkBuf(3 * 1024 * 1024);
    out.expectSha = sha256(buf);
    addFiles([mkFile('big.bin', buf)]);
    await until(function () { return allDone('composer', 1); }, 'upload done');
    out.upload = uploadSummary(uploadReqs());
    out.view = attachView();
    out.sendReady = sendState();
    await until(function () { return text($('cfgUploads')).indexOf('big.bin') >= 0; }, 'right column refreshed');
    out.cfgUploads = text($('cfgUploads'));
    out.confirmText = await sendAndConfirm('請讀附件');
    out.assign = assignReqs()[0].body;
  } else if (SCENARIO === 'blocked') {
    await selectBot('scout');
    const huge = { name: 'huge.bin', size: 205 * 1024 * 1024, slice: function () { throw new Error('must not read'); }, arrayBuffer: function () { throw new Error('must not read'); } };
    addFiles([mkFile('setup.exe', mkBuf(10)), mkFile('RUN.PS1', mkBuf(10)), mkFile('empty.txt', Buffer.alloc(0)), huge, mkFile('notes.txt', mkBuf(2000))]);
    await until(function () { return allDone('composer', 1); }, 'notes uploaded');
    out.view = attachView();
    out.uploadCount = uploadReqs().length;
    out.names = uploadReqs().map(function (r) { return r.body.name; });
  } else if (SCENARIO === 'max5') {
    await selectBot('scout');
    const names = ['n1.bin', 'n2.bin', 'n3.bin'];
    addFiles(names.map(function (n, i) { return mkFile(n, mkBuf(3000 + i, i)); }));
    await until(function () { return allDone('composer', 3); }, 'three uploads');
    findButton('從上傳區選', $('attachHost')).click();
    await until(function () { return walk($('attachHost')).some(function (n) { return n.classList.contains('pickrow'); }); }, 'picker rows');
    out.pickRows = walk($('attachHost')).filter(function (n) { return n.classList.contains('pickrow'); }).map(function (n) { return n.dataset.name; });
    ['u1.txt', 'u2.txt', 'u3.txt'].forEach(function (name) {
      const row = walk($('attachHost')).filter(function (n) { return n.classList.contains('pickrow') && n.dataset.name === name; })[0];
      const cb = walk(row).filter(function (n) { return n.tagName === 'INPUT'; })[0];
      cb.checked = true; cb.dispatch('change');
    });
    findButton('附加所選', $('attachHost')).click();
    await settle();
    out.afterPick = attachView();
    const before = uploadReqs().length;
    addFiles([mkFile('n4.bin', mkBuf(100))]);
    await settle();
    out.afterSixth = attachView();
    out.extraUploadReqs = uploadReqs().length - before;
    out.confirmText = await sendAndConfirm('五個附件');
    out.assign = assignReqs()[0].body;
  } else if (SCENARIO === 'busy') {
    await selectBot('scout');
    holdUploads = true;
    addFiles([mkFile('slow.bin', mkBuf(2500000))]);
    await until(function () { return uploadReqs().length >= 1; }, 'first segment requested');
    out.busySend = sendState();
    out.busyView = attachView();
    $('taskInput').value = 'too early';
    $('btnSend').click();
    await settle();
    out.msg = text($('assignMsg'));
    out.assignWhileBusy = assignReqs().length;
    out.confirmOpen = !!findButton('確認送出', $('dlgBox'));
    holdUploads = false;
    holds.splice(0).forEach(function (r) { r(); });
    await until(function () { return allDone('composer', 1); }, 'upload done after release');
    out.readySend = sendState();
    out.reqs = uploadSummary(uploadReqs());
  } else if (SCENARIO === 'retry') {
    await selectBot('scout');
    failUploads = 2;
    addFiles([mkFile('flaky.bin', mkBuf(2500000, 1))]);
    await until(function () { return allDone('composer', 1); }, 'flaky done');
    out.flakyReqs = uploadSummary(uploadReqs());
    const mark = uploadReqs().length;
    failUploads = 4;
    addFiles([mkFile('dead.bin', mkBuf(5000, 2))]);
    await until(function () { return attachView().rows.some(function (r) { return r.name === 'dead.bin' && /失敗/.test(r.text); }); }, 'dead fails');
    out.deadReqs = uploadReqs().length - mark;
    out.deadView = attachView();
    out.sendWhenFailed = sendState();
    failUploads = 0;
    const row = walk($('attachHost')).filter(function (n) { return n.dataset && n.dataset.name === 'dead.bin'; })[0];
    findButton('重試', row).click();
    await until(function () { return allDone('composer', 2); }, 'dead retried');
    out.finalView = attachView();
    out.sendAfterRetry = sendState();
  } else if (SCENARIO === 'remove') {
    await selectBot('scout');
    holdUploads = true;
    addFiles([mkFile('gone.bin', mkBuf(2500000))]);
    await until(function () { return uploadReqs().length >= 1; }, 'first segment requested');
    const row = walk($('attachHost')).filter(function (n) { return n.dataset && n.dataset.name === 'gone.bin'; })[0];
    findButton('移除', row).click();
    out.afterRemove = attachView();
    holdUploads = false;
    holds.splice(0).forEach(function (r) { r(); });
    await sleepReal(400);
    await settle();
    out.reqs = uploadReqs().length;
    out.view = attachView();
    out.sendState = sendState();
  } else if (SCENARIO === 'hostile') {
    await selectBot('scout');
    const rejected = ['<img src=x onerror=alert(1)>.txt', '<script>alert(2)</script>.txt'];
    const accepted = 'alert(1)&amp;[x]\'q\' 中文😀.txt';
    addFiles(rejected.map(function (n) { return mkFile(n, mkBuf(50)); }).concat([mkFile(accepted, mkBuf(60))]));
    await until(function () {
      const rows = attachView().rows;
      return rows.length === 3 && rows.every(function (r) { return /完成|失敗/.test(r.text); });
    }, 'hostile settled');
    out.view = attachView();
    out.acceptedName = accepted;
    await until(function () { return text($('cfgUploads')).indexOf(accepted) >= 0; }, 'right column refreshed');
    out.cfgUploads = text($('cfgUploads'));
    out.created = Array.from(new Set(created)).sort();
  } else if (SCENARIO === 'team') {
    await until(function () { return findButton('團隊任務'); }, 'team button');
    doc.querySelectorAll('.ghead button').filter(function (b) { return text(b) === '團隊任務' && !b.disabled; })[0].click();
    await until(function () { return $('rs_need') && attachInput('dialog'); }, 'team dialog');
    holdUploads = true;
    addFiles([mkFile('plan.txt', mkBuf(5000, 3))], 'dialog');
    await until(function () { return uploadReqs().length >= 1; }, 'team upload requested');
    out.okWhileBusy = findButton('下一步：確認', $('dlgBox')).disabled;
    holdUploads = false;
    holds.splice(0).forEach(function (r) { r(); });
    await until(function () { return allDone('dialog', 1); }, 'team upload done');
    out.okWhenDone = findButton('下一步：確認', $('dlgBox')).disabled;
    $('rs_need').value = '做一支短片';
    $('rs_need').dispatch('input');
    findButton('下一步：確認', $('dlgBox')).click();
    await until(function () { return findButton('確認送出', $('dlgBox')); }, 'confirm dialog');
    out.confirmText = text($('dlgBox'));
    findButton('確認送出', $('dlgBox')).click();
    await until(function () { return runStartReqs().length > 0; }, 'run-start request');
    await settle();
    out.runStart = runStartReqs()[0].body;
    out.assignCount = assignReqs().length;
    out.upload = uploadSummary(uploadReqs());
  } else {
    throw new Error('unknown scenario ' + SCENARIO);
  }
  out.violations = violations; out.alerts = alerts;
  process.stdout.write(JSON.stringify(Object.assign({ created: Array.from(new Set(created)).sort() }, out, { violations: violations, alerts: alerts })));
}

main().catch(function (e) { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
