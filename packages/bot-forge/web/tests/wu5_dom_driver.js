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

// ---- fake timers ----
let timerSeq = 0;
const intervals = new Map();
const timeouts = new Map();
function setInterval_(fn, ms) { if (typeof fn !== 'function') violations.push('string-timer'); const id = ++timerSeq; intervals.set(id, { fn: fn, ms: ms }); return id; }
function clearInterval_(id) { intervals.delete(id); }
function setTimeout_(fn, ms) { if (typeof fn !== 'function') violations.push('string-timer'); const id = ++timerSeq; timeouts.set(id, { fn: fn, ms: ms }); return id; }
function clearTimeout_(id) { timeouts.delete(id); }

function fetch_(url, opts) {
  const u = String(url);
  const rec = { url: u, verb: u.indexOf('/bots/api/') === 0 ? u.slice('/bots/api/'.length) : u, body: opts && opts.body ? JSON.parse(opts.body) : null };
  fetchLog.push(rec);
  if (fetchMode === 'fail') return Promise.reject(new TypeError('fetch failed'));
  inflight++;
  // hand the response over only after its body has fully arrived, so settle() cannot see a gap
  return fetch(BASE + u, opts).then(function (res) {
    return res.clone().arrayBuffer().then(function () { return res; });
  }).finally(function () { inflight--; });
}

const sandbox = {
  document: doc, fetch: fetch_, console: console, alert: function (m) { alerts.push(String(m)); },
  setInterval: setInterval_, clearInterval: clearInterval_, setTimeout: setTimeout_, clearTimeout: clearTimeout_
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

async function tick() {
  const fns = Array.from(intervals.values()).filter(function (t) { return t.ms === 10000; }).map(function (t) { return t.fn; });
  for (const f of fns) await f();
  await settle();
}

const $ = function (id) { return doc.getElementById(id); };
const text = function (n) { return n ? n.textContent : null; };
const pairVerbCount = function () { return fetchLog.filter(function (r) { return r.verb === 'pair'; }).length; };
const timerCount = function () { return Array.from(intervals.values()).filter(function (t) { return t.ms === 10000; }).length; };

function msgs() {
  return doc.querySelectorAll('.msg').map(function (m) {
    const pre = walk(m).filter(function (n) { return n.classList.contains('pre'); })[0];
    const btns = walk(m).filter(function (n) { return n.tagName === 'BUTTON'; });
    return {
      who: text(walk(m).filter(function (n) { return n.classList.contains('who'); })[0]),
      cls: m.className, body: text(pre), clamped: !!pre && pre.classList.contains('clamp'),
      buttons: btns.map(function (b) { return text(b); })
    };
  });
}

function cards() {
  return doc.querySelectorAll('.paircard').map(function (c) {
    return { name: c.dataset.pair, lines: c.childNodes.map(function (n) { return text(n); }) };
  });
}

function baseReport(extra) {
  return Object.assign({ violations: violations, alerts: alerts, created: Array.from(new Set(created)).sort() }, extra);
}

async function boot() {
  vm.runInContext(html.slice(html.indexOf('<script>') + 8, html.lastIndexOf('</script>')), sandbox);
  await settle();
  $('thread').sim = { sh: 1000, ch: 300 };
}

async function main() {
  await boot();
  const out = {};
  const openFirst = async function () { doc.querySelectorAll('.paircard')[0].click(); await settle(); };
  const writeMsg = function (name, n, who, body, obs) {
    fs.writeFileSync(path.join(TALK, name, String(n).padStart(3, '0') + '_' + who + '.md'),
      '---\nfrom: ' + who + '\n' + (obs ? 'observer: true\n' : '') + '---\n\n' + body + '\n');
  };
  if (SCENARIO === 'list') {
    out.cards = cards(); out.listText = text($('pairList'));
  } else if (SCENARIO === 'empty') {
    out.listText = text($('pairList')); out.cards = cards();
  } else if (SCENARIO === 'open') {
    await openFirst();
    out.msgs = msgs(); out.head = text($('centerHead')); out.timers = timerCount();
  } else if (SCENARIO === 'poll') {
    const name = cards()[0].name;
    await openFirst();
    out.before = msgs(); out.timers = timerCount(); out.pairFetchesBefore = pairVerbCount();
    const long = doc.querySelectorAll('.msg').filter(function (m) { return walk(m).some(function (n) { return n.tagName === 'BUTTON'; }); })[0];
    walk(long).filter(function (n) { return n.tagName === 'BUTTON'; })[0].click();
    await settle();
    out.afterExpand = msgs();
    const th = $('thread'); th.scrollTop = 120; // user scrolled up, not at bottom
    writeMsg(name, 9, 'writer', 'a new message from the poll', false);
    await tick();
    out.afterTick = msgs(); out.scrollTop = th.scrollTop; out.pairFetchesAfter = pairVerbCount();
    out.timersAfterTick = timerCount();
    th.scrollTop = 700; // at the bottom: follow new content
    writeMsg(name, 10, 'writer', 'second poll message', false);
    await tick();
    out.scrollTopAtBottom = th.scrollTop; out.afterBottom = msgs().length;
    fs.writeFileSync(path.join(TALK, name, '_CLOSED'), 'closed');
    await tick();
    out.timersAfterClose = timerCount(); out.cardsAfterClose = cards(); out.headAfterClose = text($('centerHead'));
    const f = pairVerbCount(); await tick(); out.pairFetchesAfterCloseTick = pairVerbCount() - f;
  } else if (SCENARIO === 'visibility') {
    await openFirst();
    out.timersOpen = timerCount(); const f0 = pairVerbCount();
    doc.visibilityState = 'hidden'; doc.dispatch('visibilitychange');
    out.timersHidden = timerCount(); await tick(); out.fetchesWhileHidden = pairVerbCount() - f0;
    doc.visibilityState = 'visible'; doc.dispatch('visibilitychange'); await settle();
    out.timersVisible = timerCount(); out.fetchOnVisible = pairVerbCount() - f0;
  } else if (SCENARIO === 'leave') {
    await openFirst();
    out.timersOpen = timerCount();
    const tab = function (t) { doc.querySelectorAll('#tabs button').filter(function (b) { return b.dataset.tab === t; })[0].click(); };
    tab('cfg'); out.timersCfg = timerCount();
    tab('tasks'); await settle(); out.timersBack = timerCount();
    doc.querySelectorAll('.botcard')[0].click(); await settle();
    out.timersBot = timerCount(); out.mode = text($('centerHead'));
  } else if (SCENARIO === 'closed') {
    await openFirst();
    out.timers = timerCount(); out.head = text($('centerHead')); out.card = cards()[0];
  } else if (SCENARIO === 'error') {
    const name = cards()[0].name;
    const dir = path.join(TALK, name), hold = dir + '.held';
    fs.renameSync(dir, hold);
    await openFirst();
    out.threadText = text($('thread')); out.hasRetry = walk($('thread')).some(function (n) { return n.tagName === 'BUTTON' && text(n) === '重試'; });
    fs.renameSync(hold, dir);
    walk($('thread')).filter(function (n) { return n.tagName === 'BUTTON'; })[0].click();
    await settle();
    out.recovered = msgs().length; out.recoveredText = text($('thread')); out.timersRecovered = timerCount();
    // a failing poll keeps the old messages and shows the error on top
    fetchMode = 'fail';
    await tick();
    out.pollFailText = text($('thread')); out.pollFailMsgs = msgs().length;
    out.pollFailHasRetry = walk($('thread')).some(function (n) { return n.tagName === 'BUTTON' && text(n) === '重試'; });
    fetchMode = 'real';
    walk($('thread')).filter(function (n) { return n.tagName === 'BUTTON' && text(n) === '重試'; })[0].click();
    await settle();
    out.afterRetry = text($('thread')).indexOf('NETWORK');
  } else if (SCENARIO === 'network_first') {
    fetchMode = 'fail';
    doc.querySelectorAll('.paircard')[0].click(); await settle();
    out.threadText = text($('thread'));
    out.hasRetry = walk($('thread')).some(function (n) { return n.tagName === 'BUTTON' && text(n) === '重試'; });
  } else {
    throw new Error('unknown scenario ' + SCENARIO);
  }
  process.stdout.write(JSON.stringify(baseReport(out)));
}

main().catch(function (e) { process.stderr.write(String(e && e.stack || e)); process.exit(1); });
