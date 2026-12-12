"""Workbench editor lifecycle, refresh generation, lease release, and coupled merge contracts (React 18 VM)."""

import json
import os
from pathlib import Path
from typing import Any, Dict

from tests._support.node_runtime_support import run_node

ROOT = Path(__file__).resolve().parents[2]


def _run_node(script: str) -> Dict[str, Any]:
    wrapped = (
        "'use strict';\n"
        "(async () => {\n"
        + script
        + "\n})().catch(err => { console.error(err && err.stack || err); process.exit(1); });"
    )
    result = run_node(["-"], input=wrapped, cwd=ROOT, env=dict(os.environ))
    return json.loads(result.stdout.strip().splitlines()[-1])


_SANDBOX_PREAMBLE = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('./scripts/workbench/compile.cjs');

const root = process.cwd();
const appDir = path.join(root, 'frontend/workbench/app');
const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
const ref = n => n.toString(16).padStart(48, '0');
const tok = ch => String(ch).repeat(32);
const sameJson = (a, b, msg) => assert.equal(JSON.stringify(a), JSON.stringify(b), msg);
const { commandStub } = require('./tests/_support/command_stub.cjs');

function createMinimalDocument() {
  const docListeners = new Map();
  const listenersOf = t => { if (!docListeners.has(t)) docListeners.set(t, new Set()); return docListeners.get(t); };
  const doc = {
    nodeType: 9, nodeName: '#document',
    addEventListener: (t, fn) => listenersOf(t).add(fn),
    removeEventListener: (t, fn) => listenersOf(t).delete(fn),
  };
  class Node {
    constructor(nodeType, nodeName) {
      Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] });
    }
    get firstChild() { return this.childNodes[0] || null; }
    get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
    get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
    get isConnected() { return doc.contains(this); }
    appendChild(child) { return this.insertBefore(child, null); }
    insertBefore(child, before) {
      if (child.parentNode) child.parentNode.removeChild(child);
      this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
      child.parentNode = this;
      return child;
    }
    removeChild(child) {
      const idx = this.childNodes.indexOf(child);
      if (idx >= 0) this.childNodes.splice(idx, 1);
      child.parentNode = null;
      return child;
    }
    contains(node) { for (let at = node; at; at = at.parentNode) if (at === this) return true; return false; }
    get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
    set textContent(v) { for (const c of this.childNodes.slice()) this.removeChild(c); if (v !== '') this.appendChild(doc.createTextNode(v)); }
  }
  class Element extends Node {
    constructor(tag, ns = 'http://www.w3.org/1999/xhtml') {
      super(1, tag.toUpperCase());
      Object.assign(this, {
        tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } },
        namespaceURI: ns, _disabled: false, _value: '', _checked: false,
        elements: [], validity: { badInput: false },
      });
    }
    get id() { return this.attributes.id || ''; }
    set id(v) { this.setAttribute('id', v); }
    get disabled() { return this._disabled; }
    set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
    get value() { return this._value; }
    set value(v) { this._value = v == null ? '' : String(v); }
    get checked() { return this._checked; }
    set checked(v) { this._checked = Boolean(v); }
    get options() { return this.childNodes.filter(c => c.nodeName === 'OPTION'); }
    setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
    removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
    getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
    hasAttribute(n) { return n in this.attributes; }
    addEventListener(t, fn) { if (!this._l) this._l = new Map(); if (!this._l.has(t)) this._l.set(t, new Set()); this._l.get(t).add(fn); }
    removeEventListener(t, fn) { if (this._l && this._l.has(t)) this._l.get(t).delete(fn); }
    get className() { return '_svgClass' in this ? this._svgClass : (this.attributes.class || ''); }
    set className(v) { if (v && typeof v === 'object') this._svgClass = v; else if (v == null || v === '') this.removeAttribute('class'); else this.setAttribute('class', String(v)); }
    focus() { doc.activeElement = this; }
    scrollIntoView() {}
    click() {
      this._clicked = (this._clicked || 0) + 1;
      const propsKey = Object.keys(this).find(k => k.startsWith('__reactProps$'));
      if (propsKey && this[propsKey] && typeof this[propsKey].onClick === 'function') {
        this[propsKey].onClick({ currentTarget: this, target: this, preventDefault() {} });
      }
    }
    getBoundingClientRect() {
      return this._rect || { top: 0, left: 0, bottom: 100, right: 1200, width: 1200, height: 100 };
    }
    closest(sel) {
      const target = String(sel).trim();
      for (let cur = this; cur; cur = cur.parentElement) {
        if (target.startsWith('.')) {
          const tokens = (typeof cur.className === 'string' ? cur.className : (cur.getAttribute('class') || '')).split(/\s+/).filter(Boolean);
          if (tokens.includes(target.slice(1))) return cur;
        } else if (target.startsWith('[') && target.endsWith(']')) {
          if (cur.hasAttribute(target.slice(1, -1))) return cur;
        } else if (cur.tagName === target.toUpperCase()) {
          return cur;
        }
      }
      return null;
    }
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
    querySelectorAll(sel) {
      const matchSimple = (el, part) => {
        let rest = part.trim();
        if (!rest) return false;
        const tagMatch = /^[a-zA-Z0-9-]+/.exec(rest);
        if (tagMatch) {
          if (el.tagName !== tagMatch[0].toUpperCase()) return false;
          rest = rest.slice(tagMatch[0].length);
        }
        const clsTokens = (typeof el.className === 'string' ? el.className : (el.getAttribute('class') || '')).split(/\s+/).filter(Boolean);
        while (rest) {
          if (rest[0] === '.') {
            const m = /^\.([a-zA-Z0-9_-]+)/.exec(rest);
            if (!m || !clsTokens.includes(m[1])) return false;
            rest = rest.slice(m[0].length);
          } else if (rest[0] === '[') {
            const m = /^\[([a-zA-Z0-9_:-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/.exec(rest);
            if (!m) return false;
            if (!el.hasAttribute(m[1])) return false;
            const expected = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4];
            if (expected !== undefined && el.getAttribute(m[1]) !== expected) return false;
            rest = rest.slice(m[0].length);
          } else {
            return false;
          }
        }
        return true;
      };
      const matchChain = (el, chain) => {
        if (!matchSimple(el, chain[chain.length - 1])) return false;
        let cur = el.parentElement;
        for (let i = chain.length - 2; i >= 0; i--) {
          while (cur && !matchSimple(cur, chain[i])) cur = cur.parentElement;
          if (!cur) return false;
          cur = cur.parentElement;
        }
        return true;
      };
      const groups = String(sel).split(',').map(s => s.trim().split(/\s+/).filter(Boolean)).filter(g => g.length > 0);
      const out = [];
      for (const c of this.childNodes) {
        if (c.findAll) c.findAll(el => groups.some(g => matchChain(el, g)), out);
      }
      return out;
    }
    getClientRects() { return [{ width: 10, height: 10 }]; }
    find(pred) {
      if (pred(this)) return this;
      for (const c of this.childNodes) if (c.find) { const hit = c.find(pred); if (hit) return hit; }
      return null;
    }
    findAll(pred, out = []) {
      if (pred(this)) out.push(this);
      for (const c of this.childNodes) if (c.findAll) c.findAll(pred, out);
      return out;
    }
  }
  doc.documentElement = new Element('html');
  doc.body = new Element('body');
  doc.documentElement.appendChild(doc.body);
  doc.createElement = tag => new Element(tag);
  doc.createElementNS = (ns, tag) => new Element(tag, ns);
  doc.createTextNode = text => Object.assign(new Node(3, '#text'), { nodeValue: String(text) });
  doc.createComment = text => Object.assign(new Node(8, '#comment'), { nodeValue: String(text) });
  doc.contains = node => doc.documentElement.contains(node);
  doc.querySelector = sel => doc.documentElement.querySelector(sel);
  doc.querySelectorAll = sel => doc.documentElement.querySelectorAll(sel);
  doc.find = pred => doc.body.find(pred);
  doc.findAll = pred => doc.body.findAll(pred);
  return doc;
}

function createSandbox(stubs = {}) {
  const doc = createMinimalDocument();
  const ctx = vm.createContext({
    console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
    DOMException, AbortController, URL, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
    crypto: require('node:crypto').webcrypto,
    MessageChannel, performance, HTMLIFrameElement: class {},
    addEventListener() {}, removeEventListener() {},
    requestAnimationFrame: fn => setTimeout(fn, 0), cancelAnimationFrame: clearTimeout,
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    ResizeObserver: class ResizeObserver {
      constructor(cb) { this._cb = cb; this._targets = new Set(); ctx.__resizeObservers.push(this); }
      observe(el) { this._targets.add(el); }
      unobserve(el) { this._targets.delete(el); }
      disconnect() { this._targets.clear(); this._disconnected = true; }
      trigger() { if (!this._disconnected) this._cb([]); }
    },
    __resizeObservers: [],
    innerHeight: 900,
    document: doc, navigator: { userAgent: 'node-test' }, location: { origin: 'http://localhost', href: 'http://localhost/' },
    __wbStubs: stubs,
  });
  ctx.window = ctx; ctx.self = ctx; ctx.globalThis = ctx;
  for (const vendor of ['react-18.3.1.production.min.js', 'react-dom-18.3.1.production.min.js']) {
    vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor', vendor), 'utf8'), ctx, { filename: vendor });
  }
  const handlers = node => node[Object.keys(node).find(k => k.startsWith('__reactProps$'))];
  const click = el => {
    assert(el, 'expected element to click');
    ctx.ReactDOM.flushSync(() => handlers(el).onClick({ currentTarget: el, target: el, preventDefault() {} }));
  };
  const submitForm = form => {
    assert(form, 'expected form to submit');
    ctx.ReactDOM.flushSync(() => handlers(form).onSubmit({ currentTarget: form, target: form, preventDefault() {} }));
  };
  const change = (el, val, checked) => {
    assert(el, 'expected input/select to change');
    ctx.ReactDOM.flushSync(() => handlers(el).onChange({ target: { value: val, checked }, currentTarget: el }));
  };
  const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
  const mount = (el) => {
    const host = doc.body.appendChild(doc.createElement('div'));
    const root18 = ctx.ReactDOM.createRoot(host);
    const render = node => ctx.ReactDOM.flushSync(() => root18.render(node));
    render(el);
    return { host, render, unmount: () => ctx.ReactDOM.flushSync(() => root18.unmount()) };
  };
  const load = files => {
    const compiled = compile({ sources: files.map(readSrc), check_combined: false });
    for (const out of compiled.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
    return name => ctx.__wbRuntime.getModule(name);
  };
  // 读取到达由传输出口登记（shared/network/read-arrival.js）。在领域 API 层作答的桩交出模拟读取时用 arrive 登记，
  // 每份模拟读取是新对象；写入依据据此区分“拒绝之前读到的”和“拒绝之后读回的同串票”。
  const arrive = read => ctx.__wbRuntime.getModule('shared/network/read-arrival.js').recordArrival(read);
  return { ctx, document: doc, click, submitForm, change, handlers, turns, mount, load, arrive };
}

function controlsStub(R) {
  const Button = ({ children, onClick, disabled, busy, reason, className, type, form, ...rest }) => {
    const dataAttrs = Object.fromEntries(Object.entries(rest).filter(([k]) => k.startsWith('data-')));
    return R.createElement('button', {
      type: type || 'button', form, 'aria-label': rest['aria-label'], 'aria-pressed': rest['aria-pressed'],
      ...dataAttrs, 'data-reason': reason || '',
      disabled: Boolean(disabled || busy || reason), className, onClick,
    }, children);
  };
  const Modal = ({ title, children, footer, onClose, locked, suspended }) =>
    R.createElement('div', { 'data-modal': title, 'data-locked': String(Boolean(locked)), 'data-suspended': String(Boolean(suspended)) },
      R.createElement('button', { type: 'button', 'data-modal-close': title, disabled: Boolean(locked), onClick: () => !locked && onClose && onClose() }, '关闭弹窗'),
      children,
      R.createElement('div', { 'data-modal-footer': title }, footer));
  const ErrorBox = ({ error }) => error ? R.createElement('div', { role: 'alert', 'data-error': error.code || '' }, error.message) : null;
  const Issues = ({ issues }) => issues && issues.length ? R.createElement('div', { 'data-issues': 'true' }, issues.map((x, i) => R.createElement('span', { key: i }, x.message || String(x)))) : null;
  const Field = ({ label, children }) => R.createElement('label', null, label, children);
  const FieldCell = ({ children }) => children;
  const Pager = () => null;
  const Icon = () => null;
  const Search = () => null;
  const EmptyState = ({ title }) => R.createElement('div', { 'data-empty': title || '' }, title);
  const Status = () => null;
  const Choice = () => null;
  const Relation = () => null;
  const focusFirstInvalid = () => {};
  const stub = { Button, Modal, ErrorBox, Issues, Field, FieldCell, Pager, Icon, Search, EmptyState, Status, Choice, Relation, focusFirstInvalid };
  stub.default = stub;
  return stub;
}
"""


def test_review_editors_reload_generation_unconfirmed_and_coupled_merge():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. DashboardHandling: reload clears stale review, defers command.abandon() until network success,
        // and merges target_status + handling fields as one coupled group.
        {
          const itemRef = ref(10);
          const mkItem = (token, status, owner, remark) => ({
            item_ref: itemRef, subject: '超期风险', risk: {},
            handling: { status, owner, deadline: '2026-10-20', action: '加急', remark, completed_at: '', completion_evidence: '', evidence_reference_text: '' },
            allowed_transitions: ['new', 'following', 'awaiting_verification', 'closed'],
            transition_rules: status === 'closed'
              ? { reopen: { required_fields: ['reason'] }, transitions: {} }
              : {
                  reopen: null,
                  transitions: {
                    new: { backward: status !== 'new', required_fields: status !== 'new' ? ['remark'] : [] },
                    following: { backward: status === 'awaiting_verification', required_fields: status === 'awaiting_verification' ? ['owner', 'deadline', 'action', 'remark'] : ['owner', 'deadline', 'action'] },
                    awaiting_verification: { backward: false, required_fields: ['owner', 'deadline', 'action'] },
                    closed: { backward: false, required_fields: ['owner', 'deadline', 'action', 'completed_at', 'completion_evidence', 'evidence_reference_text'] },
                  },
                },
            write_context: { write_token: token, capabilities: { transition: true, reopen: true } },
          });
          let listShouldFail = false, detailItem = mkItem(tok('b'), 'following', '李四', '远端说明');
          let abandoned = 0, replayed = 0, unconfirmed = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'DashboardContract.js': {
              fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
              labels: { owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明' },
              statuses: { new: '待分析', following: '跟进中', awaiting_verification: '待验证', closed: '已关闭' },
              scope: q => q,
              check: (ok, msg) => { if (!ok) throw new Error(msg); },
              list: async () => {
                if (listShouldFail) throw new Error('值班台刷新失败');
                return { meta: { snapshot_ref: tok('s') }, data: { checked_item: { item_ref: itemRef, in_scope: true } } };
              },
              detail: async () => ({ data: { item: detailItem } }),
            },
            'DashboardPanels.jsx': { Risk: () => null, Status: () => null, Facts: () => null },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'dh-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'DashboardHandling.jsx']);
          const { DashboardHandling } = getMod('DashboardHandling.jsx');
          const WB = getMod('shared/session/write-basis.js');
          const ledger = WB.createBasisLedger(), frozenEntry = Object.freeze({ requestKey: 'dashboard-frozen' });
          const makeCmd = () => ({
            busy: false, saved: null, error: null, unconfirmed, ledger,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? frozenEntry : null), clearRejection() {},
            abandon() { abandoned++; unconfirmed = false; },
            runRefresh: fn => fn(),
            replay: async () => { replayed++; },
            submit: async () => {},
          });
          // 宿主按条目持有读取：弹窗重读成功向它发布，待核对由宿主现值与草稿依据派生。
          const initRead = { data: { item: mkItem(tok('a'), 'new', '张三', '初始说明') } };
          const Host = ({ command }) => R.createElement(DashboardHandling, {
            basis: WB.useWriteBasis(ledger, initRead), scope: { category: 'all' }, command, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          });
          const m = sb.mount(R.createElement(Host, { command: makeCmd() }));
          // First reload fails while unconfirmed -> must NOT call abandon()
          listShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
          await sb.turns();
          assert.equal(abandoned, 0, 'DashboardHandling must not abandon unconfirmed key when reload fails');
          assert.equal(unconfirmed, true);
          // Second reload succeeds -> abandons unconfirmed and populates review
          listShouldFail = false;
          m.render(R.createElement(Host, { command: makeCmd() }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
          await sb.turns();
          assert.equal(abandoned, 1, 'DashboardHandling abandons unconfirmed only after reload succeeds');
          m.render(R.createElement(Host, { command: makeCmd() }));
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新条目')), 'First successful reload shows review');
          // Third reload fails -> previous review MUST be cleared immediately
          listShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新条目')), 'Failed second reload clears stale review');
          // Coupled group merge: local edits owner, remote edits status+remark -> entire coupled group aligns to fresh and reports conflict
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '责任人'), '本地王五');
          listShouldFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新条目')));
          await sb.turns();
          assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '责任人').value, '李四',
            'DashboardHandling coupled group aligns local owner to remote fresh on concurrent status/field conflict');
          assert(sb.document.body.textContent.includes('处置状态及处置内容'), 'Conflict notice names coupled handling group');
          m.unmount();
        }

        // 1b. DashboardHandling：向前推进时原因说明选填、空着也能提交；目标状态排在当前状态之前（退回）时改成“退回原因（必填）”，空着不提交。
        {
          const itemRef = ref(11);
          const item = {
            item_ref: itemRef, subject: '超期风险', risk: {},
            handling: { status: 'following', owner: '张三', deadline: '2026-10-20', action: '加急', remark: '', completed_at: '', completion_evidence: '', evidence_reference_text: '' },
            allowed_transitions: ['new', 'following', 'awaiting_verification', 'closed'],
            transition_rules: {
              reopen: null,
              transitions: {
                new: { backward: true, required_fields: ['remark'] },
                following: { backward: false, required_fields: ['owner', 'deadline', 'action'] },
                awaiting_verification: { backward: false, required_fields: ['owner', 'deadline', 'action'] },
                closed: { backward: false, required_fields: ['owner', 'deadline', 'action', 'completed_at', 'completion_evidence', 'evidence_reference_text'] },
              },
            },
            write_context: { write_token: tok('c'), capabilities: { transition: true, reopen: true } },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'DashboardContract.js': {
              fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
              labels: { owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明' },
              statuses: { new: '待分析', following: '跟进中', awaiting_verification: '待验证', closed: '已关闭' },
              scope: q => q, check: (ok, msg) => { if (!ok) throw new Error(msg); },
              list: async () => ({}), detail: async () => ({}),
            },
            'DashboardPanels.jsx': { Risk: () => null, Status: () => null, Facts: () => null },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'dh-r', confirmLeave: async () => true },
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'DashboardHandling.jsx']);
          const { DashboardHandling } = getMod('DashboardHandling.jsx');
          const WB = getMod('shared/session/write-basis.js');
          const ledger = WB.createBasisLedger(), sent = [];
          const command = {
            busy: false, saved: null, error: null, unconfirmed: false, ledger, isUnconfirmed: () => false, frozen: () => null,
            clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: async () => {},
            submit: async (_item, action, input) => { sent.push([action, input]); },
          };
          const read = { data: { item } };
          const Host = () => R.createElement(DashboardHandling, {
            basis: WB.useWriteBasis(ledger, read), scope: { category: 'all' }, command, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          });
          const m = sb.mount(R.createElement(Host));
          const remark = () => sb.document.find(n => n.tagName === 'TEXTAREA' && ['原因说明（选填）', '退回原因（必填）'].includes(n.attributes['aria-label']));
          const submit = () => sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '提交处置'));
          const status = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '目标处置状态');
          assert.equal(remark().attributes['aria-label'], '原因说明（选填）', 'Staying or moving forward keeps the reason optional');
          sb.change(status, 'awaiting_verification');
          submit(); await sb.turns();
          assert.equal(sent.length, 1, 'Forward transition submits without a reason');
          assert.equal(sent[0][1].remark, null);
          sb.change(status, 'new');
          assert.equal(remark().attributes['aria-label'], '退回原因（必填）', 'Moving back asks for the reason');
          submit(); await sb.turns();
          assert.equal(sent.length, 1, 'Moving back without a reason is not submitted');
          assert(sb.document.body.textContent.includes('退回到更早的处置状态请填写退回原因。'));
          sb.change(remark(), '供应商要求复检');
          submit(); await sb.turns();
          assert.equal(sent.length, 2);
          sameJson([sent[1][1].target_status, sent[1][1].remark], ['new', '供应商要求复检']);
          m.unmount();
        }

        // 2. MachineDowntimePanel: real initial read T1 -> real form submit enters unconfirmed -> 500 reload keeps frozen intent -> successful reload + accept abandons it.
        {
          const mRef = ref(20);
          let reloadShouldFail = false, callNum = 0, mdKeySeq = 0;
          const submittedKeys = [];
          const makeDowntimes = token => ({
            data: {
              entity_ref: mRef, rows: [], reasons: { maintenance: '维保' },
              write_context: { write_token: token, capabilities: { 'machine.downtime_create': true }, blocked_reasons: [] },
            },
            meta: { source: 'production', snapshot_ref: token },
          });
          const mdApi = {
            downtimes: async () => {
              callNum++;
              if (callNum > 1 && reloadShouldFail) throw Object.assign(new Error('手动刷新停机失败'), { status: 500, code: 'internal_error' });
              return makeDowntimes(tok(String(callNum)));
            },
            command: async (_k, _a, _r, body) => {
              submittedKeys.push(body.request_key);
              throw Object.assign(new Error('保存停机超时'), { code: 'timeout', confirmedUncommitted: false });
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          let liveMdCmd = null;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++mdKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { blocked: () => '', stale: () => false, fieldErrors: () => [] },
            'resource-api.js': { forNamespace: () => mdApi },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'md-g', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
            'ResourceForms.jsx': { Feedback: ({ command }) => { liveMdCmd = command; return null; } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'shared/session/command-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx']);
          const { MachineDowntimePanel } = getMod('MachineDowntimePanel.jsx');
          const m = sb.mount(R.createElement(MachineDowntimePanel, {
            entity: { ref: mRef, business_code: 'M1' }, onClose() {}, onCommitted() {},
          }));
          await sb.turns(3);
          assert.equal(callNum, 1, 'Initial read completed with T1');
          const mdInputs = sb.document.findAll(n => n.tagName === 'INPUT');
          sb.change(mdInputs[0], '2026-10-12T08:00:00');
          sb.change(mdInputs[1], '2026-10-12T10:00:00');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          assert.equal(submittedKeys.length, 1);
          assert.equal(liveMdCmd.unconfirmed, true, 'Real form submit timeout enters unconfirmed state');
          const frozenBefore = liveMdCmd.frozen();
          assert(frozenBefore && frozenBefore.requestKey === submittedKeys[0]);
          // Reload fails 500 while unconfirmed -> preserves frozen intent
          reloadShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录'));
          await sb.turns(3);
          assert(sb.document.body.textContent.includes('手动刷新停机失败'));
          assert.equal(liveMdCmd.unconfirmed, true, 'MachineDowntimePanel preserves unconfirmed intent on 500 reload');
          assert.equal(liveMdCmd.frozen().requestKey, submittedKeys[0]);
          // Reload succeeds -> abandons unconfirmed, shows review; adopt review -> clears error and unlocks T2!
          reloadShouldFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录'));
          await sb.turns(3);
          assert.equal(liveMdCmd.unconfirmed, false, 'Successful reload abandons frozen unconfirmed intent');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新记录')));
          await sb.turns(2);
          assert(!sb.document.body.textContent.includes('手动刷新停机失败'), 'Adopted fresh downtimes clears prior reload error');
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存停机计划').disabled, false);
          m.unmount();
        }

        // 2b. MachineDowntimePanel：保存确收后按回执重读停机记录（写后读结算）。重读进行中锁住关闭；读回 503 时窗内给「刷新保存结果」，
        //     不交付回执、不清空这一笔填写；只重读成功后才清空填写、接纳读回的写票并把回执交给宿主一次（不另给“已刷新”提示），
        //     之后的保存带读回的写票。读回失败时手动关窗经 settlement.dismiss 补交这张回执一次。
        {
          const mRef = ref(21);
          let reads = [], dtKeySeq = 0, releaseRetry = null;
          const saved = [], committed = [], receipts = [tok('r'), tok('s')];
          const downtimes = token => ({
            data: { entity_ref: mRef, rows: [], reasons: { maintenance: '维保' },
              write_context: { write_token: token, capabilities: { 'machine.downtime_create': true }, blocked_reasons: [] } },
            meta: { source: 'production', snapshot_ref: token },
          });
          const dtApi = {
            downtimes: async () => { const next = reads.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; },
            command: async (_k, action, _r, body) => { saved.push({ action, write_token: body.write_token }); return { ok: true, result: 'committed', receipt_ref: receipts[saved.length - 1], data: {} }; },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++dtKeySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => dtApi },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'md-2b', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'shared/session/command-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx']);
          const { MachineDowntimePanel } = getMod('MachineDowntimePanel.jsx');
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const modal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '停机计划 · M2');
          const fillAndSave = async () => {
            const inputs = sb.document.findAll(n => n.tagName === 'INPUT');
            sb.change(inputs[0], '2026-10-12T08:00:00');
            sb.change(inputs[1], '2026-10-12T10:00:00');
            sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
            await sb.turns(4);
          };
          let closed = 0;
          reads = [downtimes(tok('1')), Object.assign(new Error('停机回读503'), { status: 503, code: 'service_unavailable' }),
            () => new Promise(resolve => { releaseRetry = () => resolve(downtimes(tok('3'))); }), downtimes(tok('4'))];
          const m = sb.mount(R.createElement(MachineDowntimePanel, { entity: { ref: mRef, business_code: 'M2' }, onClose() { closed++; }, onCommitted: receipt => committed.push(receipt.receipt_ref) }));
          await sb.turns(3);
          await fillAndSave();
          sameJson(saved, [{ action: 'downtime_create', write_token: tok('1') }], '2b: 保存带首读的写票');
          const text = () => sb.document.body.textContent;
          assert(text().includes('已保存成功，但停机记录还没刷新到最新。请点「刷新保存结果」核对。') && text().includes('停机回读503'), '2b: 写后读 503 时窗内说明已保存、记录还没刷新：' + text());
          assert.equal(committed.length, 0, '2b: 读回失败时不向宿主交付回执');
          assert.equal(btn('保存停机计划'), null, '2b: 读回之前不给新的保存');
          assert.equal(modal().attributes['data-locked'], 'false', '2b: 读回失败后关闭入口放开');
          sb.click(btn('刷新保存结果'));
          await sb.turns(2);
          assert(text().includes('正在刷新停机记录…'), '2b: 重读进行中给出进行提示');
          assert.equal(modal().attributes['data-locked'], 'true', '2b: 重读进行中弹窗锁住关闭');
          assert.equal(btn('关闭').disabled, true, '2b: 重读进行中关闭按钮禁用');
          sb.click(btn('关闭'));
          await sb.turns(2);
          assert.equal(closed, 0, '2b: 重读进行中关闭不生效');
          releaseRetry();
          await sb.turns(4);
          sameJson(committed, [tok('r')], '2b: 重读成功后把回执交给宿主一次');
          assert.equal(btn('刷新保存结果'), null, '2b: 读回后不再显示保存结果提示');
          assert(!text().includes('已刷新停机记录'), '2b: 读回后不另给“已刷新”提示');
          assert.equal(btn('保存停机计划').attributes['data-reason'], '', '2b: 读回后恢复保存');
          assert.equal(sb.document.findAll(n => n.tagName === 'INPUT')[0].value, '', '2b: 读回后清空这一笔填写');
          await fillAndSave();
          sameJson(saved.map(x => x.write_token), [tok('1'), tok('3')], '2b: 下一次保存带写后读读回的写票');
          await sb.turns(2);
          sameJson(committed, [tok('r'), tok('s')], '2b: 第二张回执读回后同样只交付一次');
          m.unmount();

          // 读回失败时手动关窗：经 dismiss 向宿主补交这张回执一次，然后关窗。
          const committed2 = [];
          let closed2 = 0;
          saved.length = 0;
          reads = [downtimes(tok('5')), Object.assign(new Error('停机回读503'), { status: 503, code: 'service_unavailable' })];
          const m2 = sb.mount(R.createElement(MachineDowntimePanel, { entity: { ref: mRef, business_code: 'M2' }, onClose() { closed2++; }, onCommitted: receipt => committed2.push(receipt.receipt_ref) }));
          await sb.turns(3);
          await fillAndSave();
          assert(btn('刷新保存结果'), '2b: 第二窗读回失败');
          assert.equal(committed2.length, 0);
          sb.click(btn('关闭'));
          await sb.turns(3);
          sameJson([committed2, closed2], [[tok('r')], 1], '2b: 读回失败时手动关窗补交回执一次并关窗');
          m2.unmount();
        }

        // 3. BatchOperationEditor: !freshOp and whole-batch 404 preserve unconfirmed request_key (zero abandon on failure/missing),
        // lock inputs/selects + non-unconfirmed submit via operationMissing, keep replay() active, and prompt confirmLeave on close while unconfirmed;
        // ['machine_ref', 'operator_ref'] merge as coupled group.
        {
          const bRef = ref(30), opRef = ref(31), m1 = ref(32), m2 = ref(33), o1 = ref(34), o2 = ref(35);
          const mkOp = (machine_ref, operator_ref, setup_hours = '1') => ({
            ref: opRef, sequence: 10, label: '车削', source: 'internal', external_group: null,
            machine_ref, operator_ref, setup_hours, unit_hours: '0.5',
          });
          const mkBatch = (op, token, source = 'production') => ({
            data: { ref: bRef, operations: op ? [op] : [], write_context: { write_token: token, capabilities: { 'batch.operation_update': true }, blocked_reasons: [] } },
            meta: { source },
          });
          let nextDetail = null, detailErr = null, abandoned = 0, unconfirmed = true, closedCount = 0;
          const replayedKeys = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              operationChoices: async () => ({
                data: {
                  machines: [
                    { ref: m1, business_code: 'M1', label: '车床1', eligible: true },
                    { ref: m2, business_code: 'M2', label: '车床2', eligible: true },
                  ],
                  operators: [
                    { ref: o1, business_code: 'O1', label: '工人1', eligible: true },
                    { ref: o2, business_code: 'O2', label: '工人2', eligible: true },
                  ],
                  suppliers: [],
                  authorizations: [
                    { machine_ref: m1, operator_ref: o1 },
                    { machine_ref: m1, operator_ref: o2 },
                    { machine_ref: m2, operator_ref: o1 },
                  ],
                },
              }),
              detail: async () => { if (detailErr) throw detailErr; return nextDetail; },
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { number: String },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'WorkbenchGuards.js', 'BatchContract.js', 'BatchOperationEditor.jsx']);
          const WorkbenchGuards = getMod('WorkbenchGuards.js').default;
          const { BatchOperationEditor } = getMod('BatchOperationEditor.jsx');
          const leavePrompts = [];
          const unsubscribe = WorkbenchGuards.subscribe(prompt => {
            if (prompt) {
              leavePrompts.push(prompt);
              WorkbenchGuards.resolvePrompt(prompt.id, true);
            }
          });
          const boFrozen = Object.freeze({ requestKey: 'bo-k' });
          const boCmd = commandStub({
            phase: 'idle', busy: false, stale: false, error: null, unconfirmed,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? boFrozen : null),
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(), reset() { return true; }, clearRejection() {},
            replay: async () => { if (unconfirmed) replayedKeys.push(boFrozen.requestKey); }, submit: async () => {},
          });
          const makeCmd = () => Object.assign(boCmd, { unconfirmed });
          const initOp = mkOp(m1, o1);
          const initSource = mkBatch(initOp, tok('a'));
          // 宿主按批次持有详情写入依据；用例从这里读兄弟窗下次打开会拿到的现值。
          // 整批详情读取失败由编辑器交给宿主（onReadFailure），批次是否退役由宿主经 subjectRetired 传回；真实宿主的判定见 test_fe_b_… ⑧。
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          let opBasis = null;
          const readFailures = [];
          const OpHost = ({ source, subjectRetired = false, ...props }) => {
            opBasis = useWriteBasis(boCmd.ledger, source);
            return R.createElement(BatchOperationEditor, { ...props, basis: opBasis, subjectRetired, onReadFailure: problem => { readFailures.push(problem); } });
          };
          const m = sb.mount(R.createElement(OpHost, {
            source: initSource, operationRef: opRef, command: makeCmd(), settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() { closedCount++; },
          }));
          await sb.turns();
          // Edit setup_hours so local draft differs from original while unconfirmed=true
          const inputs = sb.document.findAll(n => n.tagName === 'INPUT');
          sb.change(inputs[0], '2.5');
          // Reload fails while unconfirmed -> prompts once, does NOT abandon
          detailErr = new Error('网络超时');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'BatchOperationEditor defers abandon until reload succeeds with live operation');
          // Reload succeeds with !freshOp -> preserves unconfirmed key (0 abandon), sets operationMissing locking inputs/selects, keeps replay() active, and prompts on close!
          leavePrompts.length = 0;
          detailErr = null; nextDetail = mkBatch(null, tok('b'));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(leavePrompts.length, 1, 'MIN3: reload while unconfirmed triggers confirmLeave once');
          assert.equal(abandoned, 0, 'M1: !freshOp MUST NOT abandon unconfirmed request_key');
          assert.equal(unconfirmed, true);
          assert.equal(opBasis.current, nextDetail, 'A4: 原工序已被替换时新批次照常发布给宿主（兄弟窗下次打开拿到新票）');
          assert.equal(opBasis.loadFailed, false, 'A4: 读到新批次即清掉上次刷新失败');
          assert(sb.document.findAll(n => n.tagName === 'INPUT' || n.tagName === 'SELECT').every(n => n.disabled === true),
            'R5-MIN03: operationMissing disables all inputs and selects');
          const saveBtnUnconf = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存工序');
          assert.equal(saveBtnUnconf.disabled, false, 'M1: unconfirmed replay button stays enabled when !freshOp');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(replayedKeys, ['bo-k'], 'M1: submitting while unconfirmed replays original request_key');
          // Closing while unconfirmed prompts confirmLeave once and then abandons on close
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'));
          await sb.turns();
          assert.equal(leavePrompts.length, 2, 'M1: closing while unconfirmed prompts confirmLeave');
          assert.equal(abandoned, 1, 'M1: confirming close abandons unconfirmed');
          assert.equal(closedCount, 1, 'MIN3: closing missing-operation modal invokes onClose cleanly');
          // Render with unconfirmed=false -> save button is disabled with missing-operation reason, and closing triggers 0 prompts
          m.render(R.createElement(OpHost, {
            source: initSource, operationRef: opRef, command: makeCmd(),settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() { closedCount++; },
          }));
          const saveBtnMissing = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存工序');
          assert.equal(saveBtnMissing.disabled, true, 'Missing operation locks submit button when not unconfirmed');
          assert(saveBtnMissing.attributes['data-reason'].includes('已不存在或已被替换'));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'));
          await sb.turns();
          assert.equal(leavePrompts.length, 2, 'MIN3: closing non-unconfirmed missing-operation modal triggers 0 extra confirmLeave prompts');
          assert.equal(closedCount, 2);
          m.unmount();
          // Local edits operator to o2 (authorized on m1, NOT on m2); remote changes machine to m2 -> coupled group aligns both to fresh (m2, o1) and reports conflict
          const mCoupled = sb.mount(R.createElement(OpHost, {
            source: initSource, operationRef: opRef, command: makeCmd(),settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {},
          }));
          await sb.turns();
          const selects = sb.document.findAll(n => n.tagName === 'SELECT');
          sb.change(selects[1], o2);
          nextDetail = mkBatch(mkOp(m2, o1), tok('c'));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          const selectsAfter = sb.document.findAll(n => n.tagName === 'SELECT');
          assert.equal(sb.handlers(selectsAfter[0]).value, m2);
          assert.equal(sb.handlers(selectsAfter[1]).value, o1, 'Coupled [machine_ref, operator_ref] must not combine remote m2 with local unauthorized o2');
          assert(sb.document.body.textContent.includes('设备与人员'), 'Conflict notice names coupled 设备与人员');
          unsubscribe();
          mCoupled.unmount();

          // R6-MIN05 + M1: whole-batch 404 / entity_not_found during reload preserves unconfirmed key (0 abandon) and is handed to the host;
          // once the host retires the batch (subjectRetired), all 4 inputs/selects lock, replay() stays active, and close prompts confirmLeave.
          leavePrompts.length = 0;
          replayedKeys.length = 0;
          abandoned = 0; unconfirmed = true; closedCount = 0;
          const unsub404 = WorkbenchGuards.subscribe(prompt => {
            if (prompt) {
              leavePrompts.push(prompt);
              WorkbenchGuards.resolvePrompt(prompt.id, true);
            }
          });
          const m404 = sb.mount(R.createElement(OpHost, {
            source: initSource, operationRef: opRef, command: makeCmd(),settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() { closedCount++; },
          }));
          await sb.turns();
          const inputs404 = sb.document.findAll(n => n.tagName === 'INPUT');
          sb.change(inputs404[0], '3.5');
          detailErr = Object.assign(new Error('批次已删除'), { status: 404, code: 'entity_not_found' });
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(leavePrompts.length, 1, 'R6-MIN05: 404 reload while unconfirmed triggers confirmLeave once');
          assert.equal(abandoned, 0, 'M1: whole-batch 404 MUST NOT abandon unconfirmed request_key');
          assert.equal(readFailures.at(-1), detailErr, 'A4: 整批 404 交给宿主判定，编辑器不自行退役批次');
          m404.render(R.createElement(OpHost, {
            source: initSource, subjectRetired: true, operationRef: opRef, command: makeCmd(), settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() { closedCount++; },
          }));
          const controls404 = sb.document.findAll(n => n.tagName === 'INPUT' || n.tagName === 'SELECT');
          assert.equal(controls404.length, 4, 'R6-MIN05: internal BatchOperationEditor has 4 inputs/selects');
          assert(controls404.every(n => n.disabled === true), 'R6-MIN05: whole-batch 404 locks all 4 inputs/selects');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(replayedKeys, ['bo-k'], 'M1: whole-batch 404 still allows unconfirmed replay of original request_key');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'), 'A4: 宿主退役批次后弹窗按钮改为关闭');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'));
          await sb.turns();
          assert.equal(leavePrompts.length, 2, 'M1: closing after 404 while still unconfirmed prompts confirmLeave');
          assert.equal(abandoned, 1, 'M1: confirming close abandons unconfirmed');
          assert.equal(closedCount, 1, 'R6-MIN05: closing after whole-batch 404 invokes onClose cleanly');
          m404.render(R.createElement(OpHost, {
            source: initSource, subjectRetired: true, operationRef: opRef, command: makeCmd(),settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() { closedCount++; },
          }));
          const saveBtn404 = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存工序');
          assert.equal(saveBtn404.disabled, true, 'R6-MIN05: whole-batch 404 disables save button once unconfirmed is cleared');
          assert.equal(saveBtn404.attributes['data-reason'], '该批次已不存在，请关闭后返回批次列表。', 'A4: 宿主退役批次后按批次已不存在提示');
          unsub404();
          m404.unmount();
        }

        // 4. ProcessStageEditor + ProcessSourceEditor + ProcessHoursEditor + ProcessGroupEditor:
        // reload clears stale review/preview, defers abandon until success; ProcessGroupEditor new group member becoming internal records conflict and clears total_days.
        {
          const partRef = ref(40), op1 = ref(41), op2 = ref(42), supRef = ref(43);
          const mkPart = (snap, op2Source = 'external') => ({
            meta: { source: 'production', snapshot_ref: snap },
            data: {
              ref: partRef, business_code: 'P-1', label: '轴',
              write_context: { write_token: snap, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true, 'process.groups_confirm': true }, blocked_reasons: [] },
              workflow: { stage: 'hours', ready: false, route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
              operations: [
                { ref: op1, sequence: 10, label: '热处理', status: 'active', source: 'external', op_type_ref: ref(44), op_type_label: '热处理', supplier_ref: supRef, supplier_label: '外协A', external_group_ref: null, external_days: 3, external_days_source: 'operation', setup_hours: null, unit_hours: null, confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                { ref: op2, sequence: 20, label: '电镀', status: 'active', source: op2Source, op_type_ref: ref(45), op_type_label: '电镀', supplier_ref: op2Source === 'external' ? supRef : null, supplier_label: op2Source === 'external' ? '外协A' : null, external_group_ref: null, external_days: op2Source === 'external' ? 2 : null, external_days_source: 'operation', setup_hours: op2Source === 'internal' ? 1 : null, unit_hours: op2Source === 'internal' ? 0.5 : null, confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
              ],
              external_groups: [],
              supplier_candidates: { [ref(44)]: [supRef], [ref(45)]: [supRef] },
            },
          });
          let reloadResult = null, reloadErr = null, abandoned = 0, unconfirmed = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': {
              stagePreview: async () => ({ meta: { source: 'production' }, data: { write_context: { write_token: tok('x'), capabilities: { 'process.groups_confirm': true }, blocked_reasons: [] }, changes: [] } }),
            },
            'ProcessContract.js': {
              sourceLabel: s => s === 'external' ? '外协' : '自制',
              stageLabel: s => s,
              workflowStateLabel: (_k, s) => s,
              valueText: v => v == null ? '未填写' : String(v),
              groupIndex: rows => new Map(rows.map(r => [r.ref, r])),
              groupCycle: () => '',
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchFormat.js': { dateTime: String, instant: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: { merged: '整段合并' } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'pg-g', confirmLeave: async () => true },
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessSourceEditor.jsx': { ProcessSourcePicker: ({ onSelect }) => R.createElement('button', { onClick: () => onSelect({ ref: supRef, label: '外协A', fields: { default_days: 5 } }) }, '选中外协A') },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessGroupEditor.jsx']);
          const { ProcessGroupEditor } = getMod('ProcessGroupEditor.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const pgFrozen = Object.freeze({ requestKey: 'pg-k' });
          const pgCmd = commandStub({
            phase: 'idle', busy: false, stale: false, revoked: false, error: null, unconfirmed,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? pgFrozen : null),
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(), reset() { return true; }, clearRejection() {}, replay: async () => {}, submit: async () => {},
          });
          const makeCmd = () => Object.assign(pgCmd, { unconfirmed });
          const p1 = mkPart(tok('1'), 'external');
          // 宿主（ProcessDetail）持有零件详情读取：刷新成功向它发布，失败记在它身上。
          let pgBasis = null;
          function PgHost(props) {
            pgBasis = useWriteBasis(props.command.ledger, p1);
            return R.createElement(ProcessGroupEditor, { ...props, basis: pgBasis });
          }
          const reloadPart = async () => {
            if (reloadErr) { pgBasis.fail(); throw reloadErr; }
            return reloadResult ? { fresh: reloadResult, commit: () => { pgBasis.publish(reloadResult); return true; } } : null;
          };
          const pgProps = () => ({
            command: makeCmd(), guardOwner: 'pg-g', disabled: false, subjectRetired: false, onDirty() {},
            onReloadPart: reloadPart, reloadingPart: false, onClose() {},
          });
          const m = sb.mount(R.createElement(PgHost, pgProps()));
          // Create new group selecting op1 + op2 and total_days = 5
          // Temporarily unlock edit by setting unconfirmed=false first, then test reload unconfirmed later
          unconfirmed = false;
          m.render(R.createElement(PgHost, pgProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增外协段'));
          const cbs = sb.document.findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          sb.change(cbs[0], '', true);
          sb.change(cbs[1], '', true);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '选择整段供应商'));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '选中外协A'));
          const daysInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '整段外协周期');
          assert.equal(daysInput.value, '5');
          // Now simulate unconfirmed command and reload failure -> must NOT abandon
          unconfirmed = true;
          m.render(R.createElement(PgHost, pgProps()));
          reloadErr = new Error('刷新工艺失败');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'ProcessGroupEditor defers abandon when reload fails');
          // Reload succeeds with op2 turned internal -> abandons unconfirmed, accept records conflict and clears total_days to block direct submit
          reloadErr = null; reloadResult = mkPart(tok('2'), 'internal');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 1);
          m.render(R.createElement(PgHost, pgProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          assert(sb.document.body.textContent.includes('新增外协段成员工序与整段周期'), 'Conflict notice flags remote non-external change on new group');
          assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '整段外协周期').value, '',
            'New group total_days is cleared after member drops so user cannot submit stale cycle directly');
          m.unmount();
        }

        // 5. OperatorMachinePermissions: reload clears stale review + preview, and defers abandon until success.
        {
          const opRef = ref(50), mRef = ref(51);
          let detailFail = false, abandoned = 0, unconfirmed = true;
          const mkOpEntity = token => ({
            ref: opRef, business_code: 'O1', label: '操作员',
            write_context: { write_token: token, capabilities: { 'operator.update': true }, blocked_reasons: [] },
            relationships: { machine_permissions: [{ machine_ref: mRef, business_code: 'M1', label: '车床', skill_level: 'normal', is_primary: 'no' }] },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': { blocked: () => '', stale: () => false },
            'resource-api.js': {
              forNamespace: () => ({
                machinePermissionChoices: async () => ({ operator_ref: opRef, op_types: [], machines: [] }),
                detail: async () => { if (detailFail) throw new Error('人员刷新失败'); return { meta: { source: 'production' }, data: mkOpEntity(tok('b')) }; },
                machinePermissionsPreview: async () => ({ preview_ref: tok('p'), rows: [], write_context: { write_token: tok('w'), capabilities: { 'operator.machine_permissions': true } } }),
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'omp-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { skill_levels: { normal: '普通' }, primary_machine: { no: '否', yes: '是' }, refresh_latest: '刷新最新资料' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'OperatorMachinePermissions.jsx']);
          const { OperatorMachinePermissions } = getMod('OperatorMachinePermissions.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const ompFrozen = Object.freeze({ requestKey: 'omp-k' });
          const ompCmd = commandStub({
            phase: 'rejected', busy: false, stale: true, revoked: false, error: new Error('写票过期'), unconfirmed,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? ompFrozen : null),
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(), reset() { return true; }, clearRejection() {}, replay: async () => {}, submit: async () => {},
          });
          const makeCmd = () => Object.assign(ompCmd, { unconfirmed });
          // 宿主按人员详情读取持有写入依据，弹窗初读取它的现值、重读发布给它。
          const firstRead = { meta: { source: 'production' }, data: mkOpEntity(tok('a')) };
          function OmpHost() {
            const basis = useWriteBasis(ompCmd.ledger, firstRead);
            return R.createElement(OperatorMachinePermissions, { basis, command: makeCmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, Feedback: () => null });
          }
          const m = sb.mount(R.createElement(OmpHost));
          await sb.turns();
          detailFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'OperatorMachinePermissions defers abandon on reload error');
          detailFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 1, 'OperatorMachinePermissions abandons after reload succeeds');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新资料')), 'First reload shows review');
          detailFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新资料')), 'Second failed reload clears old review');
          m.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_direct_refresh_modals_lock_stale_write_token_on_failure():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. ResourceForms + ProcessOpTypeCreate: failed refresh marks the window's write basis failed (basis.fail()), locking new submit,
        // and defers command.abandon() until refresh succeeds.
        {
          let listCalls = 0, shouldFail = false;
          const createCtx = t => ({ write_token: t, capabilities: { 'op_type.create': true }, blocked_reasons: [] });
          let cmdState = { phase: 'idle', busy: false, unconfirmed: true, stale: false, revoked: false, error: null };
          const rfFrozen = Object.freeze({ requestKey: 'rf-k' });
          let abandoned = 0;
          const rfCmd = commandStub({
            isUnconfirmed: () => cmdState.unconfirmed,
            frozen: () => (cmdState.unconfirmed ? rfFrozen : null),
            abandon() { abandoned++; cmdState.unconfirmed = false; },
            runRefresh: fn => fn(),
            reset() { return true; }, clearRejection() {}, replay: async () => {}, submit: async () => {},
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': {
              blocked: () => '', fieldErrors: () => [],
              draft: () => ({ business_code: 'OT1', label: '车削', fields: { category: 'internal', default_merge_mode: '', remark: '' }, relationships: {} }),
              sameDraft: () => true, resourceName: () => '工种', codeLabel: () => '编号', nameLabel: () => '名称',
              statuses: {}, relations: { op_type: [] }, fieldLabels: () => ({}), fieldValue: (_k, _f, v) => String(v || ''),
              own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), input: (_k, d) => d,
            },
            'shared/session/command-session.js': {
              useCommand: () => Object.assign(rfCmd, cmdState),
            },
            'resource-api.js': {
              forNamespace: () => ({
                list: async () => {
                  listCalls++;
                  if (shouldFail) throw new Error('工种建档刷新失败');
                  return { meta: { source: 'production' }, data: { create_context: createCtx(tok(String(listCalls))), page: { total: 1 } } };
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchTerms.js': {
              op_type_categories: { internal: '自制', external: '外协' },
              merge_modes: { merged: '整段合并' },
              refresh_latest: '刷新最新资料',
              outcomes: { done: x => x },
            },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rf-g', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
            'ResourceDetailRelations.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'ResourceForms.jsx', 'ProcessOpTypeCreate.jsx']);
          const { ProcessOpTypeCreate } = getMod('ProcessOpTypeCreate.jsx');
          const m = sb.mount(R.createElement(ProcessOpTypeCreate, { onClose() {}, onCommitted() {} }));
          await sb.turns();
          // Trigger failed refresh while unconfirmed -> must NOT abandon
          shouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'ProcessOpTypeCreate/ResourceForms defers abandon on refresh failure');
          // Now simulate normal (non-unconfirmed) state with failed refresh -> submit button locked with the basis.loadFailed reason
          cmdState.unconfirmed = false;
          m.render(R.createElement(ProcessOpTypeCreate, { onClose() {}, onCommitted() {} }));
          const saveLocked = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存');
          assert.equal(saveLocked.disabled, true, 'Failed refresh locks old write_token submission');
          assert(saveLocked.attributes['data-reason'].includes('尚未刷新成功'));
          // Retry refresh succeeds -> unlocks submit
          shouldFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          const saveUnlocked = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存');
          assert.equal(saveUnlocked.disabled, false, 'Successful refresh publishes the new read, clears loadFailed and unlocks submit');
          m.unmount();
        }

        // 2. CalendarDayDialog: failed reload marks the host's month basis failed (locking save/clear) and defers abandon;
        // successful reload publishes the month to the host, abandons unconfirmed, and accept unlocks submit.
        {
          let failMonth = true, abandoned = 0, unconfirmed = true, replayed = 0;
          const day = {
            date: '2026-10-12', explicit: true,
            fields: { hours: 8, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note: '' },
            effective: { is_working: true, periods: [] },
            write_context: { write_token: tok('a'), capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': { blocked: () => '' },
            'CalendarContract.js': {
              path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }), sameDraft: () => true,
              reconcile: (_v, _o, fresh) => ({ draft: { type: 'work', eff: '100', note: '', periods: [] }, notice: '' }),
              storedRest: () => false, input: v => v,
            },
            'resource-api.js': {
              forNamespace: () => ({
                query: async () => {
                  if (failMonth) throw new Error('日历月读失败');
                  return { meta: { source: 'production' }, data: { days: [{ ...day, write_context: { ...day.write_context, write_token: tok('b') } }] } };
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalendarFields.jsx': { Fields: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cd-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', personal_calendar: '个人日历', outcomes: { stale: '已过期' } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'CalendarDayDialog.jsx']);
          const { CalendarDayDialog } = getMod('CalendarDayDialog.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cdFrozen = Object.freeze({ requestKey: 'cd-k' });
          const cdCmd = commandStub({
            phase: 'idle', busy: false, stale: false, error: null, unconfirmed,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? cdFrozen : null),
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(), reset() { return true; }, clearRejection() {}, replay: async () => { replayed++; }, submit: async () => {},
          });
          const makeCmd = () => Object.assign(cdCmd, { unconfirmed });
          // 整月写入依据归宿主持有：用真实持有者包一层，日窗重读的整月发布到这里，失败也记在这里。
          const hostMonth = { data: { days: [day] } };
          const CdHost = props => R.createElement(CalendarDayDialog, { ...props, basis: useWriteBasis(props.command.ledger, hostMonth) });
          const cdProps = () => ({ day, command: makeCmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          const m = sb.mount(R.createElement(CdHost, cdProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'CalendarDayDialog defers abandon on refresh error');
          // 重放未决命令是独立入口：整月读取失败锁的是新提交，未决时「保存配置」仍按原键重放。
          m.render(R.createElement(CdHost, cdProps()));
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存配置').disabled, false, 'CalendarDayDialog keeps replay reachable after failed refresh');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(replayed, 1, 'CalendarDayDialog replays the unconfirmed command despite the failed month basis');
          // Non-unconfirmed view shows submit & clear locked by the host's failed month basis
          unconfirmed = false;
          m.render(R.createElement(CdHost, cdProps()));
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存配置').disabled, true, 'CalendarDayDialog locks save after failed refresh');
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置').disabled, true, 'CalendarDayDialog locks clear after failed refresh');
          // Successful reload + accept unlocks
          unconfirmed = true; failMonth = false;
          m.render(R.createElement(CdHost, cdProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 1);
          m.render(R.createElement(CdHost, cdProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存配置').disabled, false);
          m.unmount();
        }

        // 3. ProcessCollectionActions (create mode): failed refresh marks the host's create basis failed and defers abandon.
        {
          let failList = true, abandoned = 0, unconfirmed = true;
          const pcaFrozen = Object.freeze({ requestKey: 'pca-k' });
          const pcaList = { meta: { source: 'production', snapshot_ref: tok('s') }, data: { create_context: { write_token: tok('a') } } };
          const pcaCmd = commandStub({
            phase: 'idle', busy: false, stale: false, revoked: false, error: null, unconfirmed,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? pcaFrozen : null),
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(), reset() { return true; }, clearRejection() {}, replay: async () => {}, submit: async () => {},
          });
          const makePcaCmd = () => Object.assign(pcaCmd, { unconfirmed });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ProcessContract.js': {},
            'ProcessActionContract.js': { createReason: () => '', createInput: d => d, blocked: () => '' },
            'ProcessAPI.js': {
              list: async () => {
                if (failList) throw new Error('零件列表刷新失败');
                return { meta: { source: 'production', snapshot_ref: tok('s') }, data: { create_context: { write_token: tok('b') } } };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'pca-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'ProcessActionPreview.jsx': () => null,
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'ProcessCollectionActions.jsx']);
          const { ProcessCollectionActions } = getMod('ProcessCollectionActions.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const req = { mode: 'create', scope: {}, page_size: 20, snapshot_ref: tok('a'), source: 'production' };
          // 宿主（ProcessWorkspace）持有新增依据：列表读取为源，新增窗刷新成功向它发布、失败记在它身上。
          function PcaHost(props) {
            return R.createElement(ProcessCollectionActions, { ...props, basis: useWriteBasis(props.command.ledger, pcaList) });
          }
          const pcaProps = () => ({ request: req, command: makePcaCmd(), onClose() {}, onCommitted() {}, onOpen() {} });
          const m = sb.mount(R.createElement(PcaHost, pcaProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 0, 'ProcessCollectionActions defers abandon on refresh failure');
          unconfirmed = false;
          m.render(R.createElement(PcaHost, pcaProps()));
          const saveBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存零件');
          assert.equal(saveBtn.disabled, true, 'ProcessCollectionActions locks submit after failed refresh');
          assert(saveBtn.attributes['data-reason'].includes('尚未刷新成功'));
          failList = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          m.render(R.createElement(PcaHost, pcaProps()));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          m.render(R.createElement(PcaHost, pcaProps()));
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存零件').disabled, false);
          m.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_process_route_entry_closable_after_done_when_readback_404():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const partRef = ref(70);
        const mkPart = () => ({
          meta: { source: 'production', snapshot_ref: tok('s') },
          warnings: [],
          data: {
            ref: partRef, business_code: 'P-404', label: '测试零件',
            fields: { route_raw: '10: 车削', route_parsed: 'no', remark: '' },
            operations: [],
            external_groups: [], issues: [], relationships: { batch_count: 0, operation_count: 0 },
            workflow: { stage: 'route', ready: false, route: { state: 'missing', confirmed_at: null }, source: { state: 'locked', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
          },
        });
        let detailCalls = 0, cmdPhase = 'idle', cmdResets = 0, closedDetail = 0;
        const doneIntent = { kind: 'process', action: 'route_confirm', ref: partRef };
        const doneResult = { result: 'committed', receipt_ref: tok('r'), data: { entity_ref: partRef, stage: 'route' } };
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const pdCmd = commandStub({
          busy: false, stale: false, revoked: false, unconfirmed: false, error: null,
          isUnconfirmed: () => false, frozen: () => null,
          reset() { cmdResets++; cmdPhase = 'idle'; return true; },
          abandon() { cmdPhase = 'idle'; return true; },
          runRefresh: fn => fn(),
          clearRejection() {}, submit: async () => {}, replay: async () => {},
        });
        const makeCmd = () => Object.assign(pdCmd, {
          phase: cmdPhase,
          intent: cmdPhase === 'done' ? doneIntent : null,
          result: cmdPhase === 'done' ? doneResult : null,
        });
        sb.ctx.__wbStubs = {
          'resource-contract.js': { blocked: () => '', stale: () => false },
          'ProcessContract.js': {
            workflowStateLabel: () => '待确认', groupIndex: () => new Map(),
            sourceLabel: String, groupCycle: () => '', stageLabel: String, valueText: String,
            previewBody: (m, t) => ({ mode: m, route_raw: t }),
          },
          'shared/session/command-session.js': { useCommand: () => makeCmd() },
          'ProcessAPI.js': {
            detail: async () => {
              detailCalls++;
              if (detailCalls === 1) return mkPart();
              throw Object.assign(new Error('零件已删除（404）'), { code: 'entity_not_found', status: 404 });
            },
            routePreview: async () => ({}),
          },
          'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } } }) }) },
          'ResourceControls.jsx': controlsStub(R),
          'ResourceTables.jsx': { Pager: () => null },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          'WorkbenchFormat.js': { dateTime: String, instant: String },
          'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: {} },
          'ProcessControls.jsx': () => null,
          'ResourceForms.jsx': { Feedback: () => null },
          'ProcessSourceEditor.jsx': () => null,
          'ProcessHoursEditor.jsx': () => null,
          'ProcessFileActions.jsx': () => null,
        };
        const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'WorkbenchGuards.js', 'ProcessRouteDraft.js', 'ProcessStageEditor.jsx', 'ProcessRouteEntry.jsx', 'ProcessDetail.jsx']);
        const WorkbenchGuards = getMod('WorkbenchGuards.js').default;
        const { ProcessDetail } = getMod('ProcessDetail.jsx');
        const leavePrompts = [];
        const unsubGuards = WorkbenchGuards.subscribe(p => { if (p) { leavePrompts.push(p); WorkbenchGuards.resolvePrompt(p.id, true); } });
        const m = sb.mount(R.createElement(ProcessDetail, { partRef, onClose: () => { closedDetail++; }, onCommitted() {} }));
        await sb.turns();
        // Open ProcessRouteEntry and make route draft genuinely dirty before receipt arrives
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '录入路线'));
        await sb.turns();
        const routeTextarea = sb.document.find(n => n.tagName === 'TEXTAREA');
        sb.change(routeTextarea, '10: 车削\n20: 铣削');
        await sb.turns();
        assert.equal(WorkbenchGuards.hasDirty(), true, 'm02: editing route draft marks ProcessDetail dirty before receipt');
        const detailModalBefore = sb.document.find(n => n.attributes['data-modal'] === 'P-404 · 测试零件');
        assert.equal(detailModalBefore.attributes['data-suspended'], 'true', 'Parent Frame is suspended while entry is open');
        // Route save completes (phase = done), parent readSaved gets 404; receiptMatches clears dirty.route immediately in beforeRead!
        cmdPhase = 'done';
        m.render(R.createElement(ProcessDetail, { partRef, onClose: () => { closedDetail++; }, onCommitted() {} }));
        await sb.turns();
        assert.equal(WorkbenchGuards.hasDirty(), false, 'm02: committed receipt clears stage dirty even when post-save readback fails with 404');
        const entryModal = sb.document.find(n => n.attributes['data-modal'] === '录入工艺路线 · P-404');
        assert.equal(entryModal.attributes['data-locked'], 'false', 'ProcessRouteEntry must not lock close on command.phase === done');
        assert(entryModal.textContent.includes('零件已删除（404）'), 'Readback 404 error is visible inside ProcessRouteEntry');
        const closeBtn = entryModal.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭');
        assert(closeBtn && !closeBtn.disabled, 'Close button in ProcessRouteEntry is enabled after done + 404 readback');
        const callsBeforeClose = detailCalls;
        sb.click(closeBtn);
        await sb.turns();
        assert(cmdResets >= 1, 'Closing ProcessRouteEntry in done state resets command');
        assert(detailCalls > callsBeforeClose, 'ProcessDetail triggers detail refresh on closing done entry');
        const detailModalAfter = sb.document.find(n => n.attributes['data-modal'] === 'P-404 · 测试零件');
        assert.equal(detailModalAfter.attributes['data-suspended'], 'false', 'Parent Frame unsuspended after closing entry');
        // User can now close ProcessDetail cleanly with 0 discard prompts!
        sb.click(detailModalAfter.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭详情'));
        await sb.turns();
        assert.equal(leavePrompts.length, 0, 'm02: closing ProcessDetail after committed receipt + 404 readback triggers 0 discard prompts');
        assert.equal(closedDetail, 1, 'User can close ProcessDetail after escaping ProcessRouteEntry');
        unsubGuards();
        m.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_batch_detail_decoupling_and_create_choices_reload():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. BatchForms BaseEditor (create): first choices load fails -> clicking 刷新最新资料 reloads choices + create ticket together.
        {
          let choiceCalls = 0, listCalls = 0;
          const partRef = ref(80);
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              choices: async () => {
                choiceCalls++;
                if (choiceCalls === 1) throw new Error('图号候选首次读取失败');
                return { data: { parts: [{ ref: partRef, business_code: 'PART-1', label: '齿轮' }] } };
              },
              list: async () => {
                listCalls++;
                return {
                  meta: { source: 'production', snapshot_ref: tok('s') },
                  data: {
                    entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
                    create_context: { write_token: tok('c'), capabilities: { 'batch.create': true }, blocked_reasons: [] },
                  },
                };
              },
            },
            'resource-contract.js': { fieldErrors: () => [] },
            'ResourceControls.jsx': controlsStub(R),
            'BatchControls.jsx': { BaseFields: ({ choices }) => R.createElement('div', { 'data-parts': String(choices ? choices.parts.length : 0) }), display: String, rawDateEntry: () => null, rawDateEntries: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-g', confirmLeave: async () => true },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {} },
            'WorkbenchFormat.js': { hours: String, number: String },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js', 'BatchForms.jsx']);
          const { BaseEditor } = getMod('BatchForms.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {} });
          const listSource = { meta: { source: 'production', snapshot_ref: tok('s') }, data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
            create_context: { write_token: tok('a'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } };
          function BaseCreateHost() {
            const basis = useWriteBasis(cmd.ledger, listSource);
            return R.createElement(BaseEditor, { creating: true, basis, onReadFailure: basis.fail, subjectRetired: false, command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m = sb.mount(R.createElement(BaseCreateHost));
          await sb.turns();
          assert.equal(choiceCalls, 1);
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增').disabled, true, 'Submit disabled while choices failed');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(choiceCalls, 2, 'Create-mode reload refreshes choices alongside create_context');
          assert.equal(listCalls, 1);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增').disabled, false, 'Submit unlocks in-place after choices recover');
          m.unmount();
        }

        // 2. OD4: BatchWorkspace + BatchDetail: direct detail view with timed-out background list still permits
        // BaseEditor and BatchOperationEditor to save without redundant constant source prop plumbing.
        {
          const bRef = ref(85), opRef = ref(86), mRef = ref(87);
          const op = { ref: opRef, business_code: 'OP-10', sequence: 10, label: '车削', source: 'internal', resources: {}, machine_ref: mRef, operator_ref: null, setup_hours: 1, unit_hours: 0.5, external_group: null, execution_state: 'pending', issues: [] };
          const batchEntity = {
            ref: bRef, business_code: 'B-85', label: '轴', plan_code: null, status: 'pending', display_ready_status: 'yes',
            fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
            relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: 0, outsourcing_reference_count: 0, execution_reference_count: 0 },
            plan_membership: { state: 'not_in_plan', version: null }, pinned: false, pin_action: { allowed: false, reason_code: 'not_in_plan', reason: '不在当前正式计划里，不能钉死。' }, split_lineage: { tier: 'main', parent: null, children: [] },
            materials: { count: 0, requirements: [] }, template: { operation_count: 1, diagnostics: [] }, operations: [op], issues: [],
            write_context: { write_token: tok('w'), capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true,
              'batch.withdraw': false, 'batch.split_confirm': true, 'batch.unsplit_confirm': false }, blocked_reasons: [
              { action: 'batch.withdraw', message: '这个批次不在当前正式计划里，不需要撤出。' }, { action: 'batch.unsplit_confirm', message: '这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。' }] },
          };
          const submits = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const bwCmd = commandStub({
            phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null,
            isUnconfirmed: () => false, frozen: () => null,
            reset: () => true, abandon() {}, clearRejection() {}, runRefresh: fn => fn(),
            submit: async (...args) => { submits.push(args); },
          });
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              list: async () => { throw new Error('旁路列表超时'); },
              listPage: async () => { throw new Error('旁路列表超时'); },
              detail: async () => ({ meta: { source: 'production', snapshot_ref: tok('d') }, data: batchEntity }),
              operationChoices: async () => ({
                data: { machines: [{ ref: mRef, business_code: 'M1', label: '车床1', eligible: true }], operators: [], suppliers: [], authorizations: [] },
              }),
            },
            'resource-contract.js': { fieldErrors: () => [] },
            'shared/session/command-session.js': {
              useCommand: () => bwCmd,
            },
            'ResourceControls.jsx': controlsStub(R),
            'BatchControls.jsx': {
              BaseFields: () => R.createElement('div', { 'data-base-fields': '1' }),
              display: String, rawDateEntry: () => null, rawDateEntries: () => null,
            },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bw-g', confirmLeave: async () => true },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { number: String, date: String, hours: String },
            'WorkbenchTerms.js': {
              refresh_latest: '刷新最新资料', accept_latest: '采用最新资料',
              operation_sources: { internal: '自制' }, execution_states: { pending: '待开工' },
              batch_priorities: { normal: '普通' }, ready_statuses: { yes: '已齐套' }, batch_statuses: { pending: '待排' },
            },
            'BatchTable.jsx': () => null,
            'BatchMaterialEditor.jsx': () => null,
            'BatchFiles.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'BatchContract.js', 'BatchForms.jsx', 'BatchOperationEditor.jsx', 'BatchDetail.jsx', 'BatchWorkspace.jsx']);
          const { BatchWorkspace } = getMod('BatchWorkspace.jsx');
          const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { entity_ref: bRef }, onNav: null }));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '编辑基础信息'));
          await sb.turns();
          const saveBaseBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存基础信息');
          assert.equal(saveBaseBtn.disabled, false, 'OD4: BaseEditor permits saving when background list timed out');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '补充资料'));
          await sb.turns();
          const saveOpBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存工序');
          assert.equal(saveOpBtn.disabled, false, 'OD4: BatchOperationEditor permits saving when background list timed out');
          sb.change(sb.document.findAll(n => n.tagName === 'INPUT')[0], '2');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(submits.length, 1);
          assert.equal(submits[0][1], 'operation_update');
          m.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_calendar_range_lease_release_and_ui_recovery_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. CalendarRangeDialog: preview() sends replace_preview_ref when replacing an active preview;
        // back() and uncommitted close() call /range/release, while unconfirmed/done close does NOT release.
        {
          const calls = [];
          let previewSeq = 0;
          const mkPreview = pRef => ({
            meta: { source: 'production' }, warnings: [],
            data: {
              preview_ref: pRef, expires_at: '2026-10-12T10:00:00',
              counts: { selected: 2, changed: 2, unchanged: 0 },
              request: { start_date: '2026-10-01', end_date: '2026-10-02', scope: 'all' },
              days: [{ date: '2026-10-01', changed: true, before: {}, after: {} }],
              write_context: { write_token: tok('w'), capabilities: { 'calendar.confirm': true }, blocked_reasons: [] },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'CalendarContract.js': {
              path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }),
              sameDraft: () => true, input: () => ({ day_type: 'workday' }),
            },
            'resource-api.js': {
              forNamespace: () => ({
                preview: async (p, body) => {
                  calls.push({ path: p, body });
                  if (p.endsWith('/range/release')) return { data: { released: true } };
                  return mkPreview(tok(String(++previewSeq)));
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cr-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'CalendarRangeDialog.jsx']);
          const { CalendarRangeDialog } = getMod('CalendarRangeDialog.jsx');
          const cr1Frozen = Object.freeze({ requestKey: 'cr-1' });
          let cmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, error: null, isUnconfirmed: () => Boolean(cmd.unconfirmed), frozen: () => (cmd.unconfirmed ? cr1Frozen : null), reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          let closed = 0;
          const m = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          // First preview (no replace_preview_ref)
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(calls.length, 1);
          assert.equal(calls[0].path, 'calendar/range/preview');
          assert.equal(calls[0].body.replace_preview_ref, undefined);
          // Re-preview while holding preview #1 by clicking the visible 重新预览 button -> attaches replace_preview_ref
          const rePreviewBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览');
          assert(rePreviewBtn && !rePreviewBtn.disabled, 'Visible 重新预览 button is reachable in preview state');
          sb.click(rePreviewBtn);
          await sb.turns();
          assert.equal(calls[1].path, 'calendar/range/preview');
          assert.equal(calls[1].body.replace_preview_ref, tok('1'), 'Clicking 重新预览 passes replace_preview_ref');
          // back() releases preview #2
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '返回修改范围'));
          await sb.turns();
          sameJson(calls.at(-1), { path: 'calendar/range/release', body: { input: { preview_ref: tok('2') } } });
          // Preview #3 then uncommitted close() releases preview #3
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sb.turns();
          assert.equal(closed, 1);
          sameJson(calls.at(-1), { path: 'calendar/range/release', body: { input: { preview_ref: tok('3') } } });
          // Preview #4 then external unmount (e.g. browser back) automatically releases preview #4
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          m.unmount();
          await sb.turns();
          sameJson(calls.at(-1), { path: 'calendar/range/release', body: { input: { preview_ref: tok('4') } } });

          // Preview #5 then unconfirmed external unmount MUST NOT release preview #5; and failed re-preview preserves unconfirmed
          let previewShouldFail = false, abandonedCount = 0;
          const origPreview = sb.ctx.__wbStubs['resource-api.js'].forNamespace().preview;
          sb.ctx.__wbStubs['resource-api.js'] = {
            forNamespace: () => ({
              preview: async (p, body) => {
                if (previewShouldFail && p.endsWith('/range/preview')) throw new Error('重预览网络中断');
                return origPreview(p, body);
              },
            }),
          };
          const cr2Frozen = Object.freeze({ requestKey: 'cr-2' });
          cmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, error: null, isUnconfirmed: () => Boolean(cmd.unconfirmed), frozen: () => (cmd.unconfirmed ? cr2Frozen : null), reset: () => true, abandon() { abandonedCount++; }, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m2 = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          cmd = { ...cmd, unconfirmed: true };
          m2.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          previewShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          assert.equal(abandonedCount, 0, 'Failed re-preview while unconfirmed must not abandon');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('确认全部')), 'Failed re-preview keeps confirm/replay action reachable');
          const callsBeforeUnconfirmedUnmount = calls.length;
          m2.unmount();
          await sb.turns();
          assert.equal(calls.length, callsBeforeUnconfirmedUnmount, 'Unconfirmed external unmount must not release preview lease');
        }

        // 2. TrialWorkspace: switching targets (loading/error) passes initialBase=null to TrialCatalog.Create instead of old target's base.
        {
          const d1 = ref(90), d2 = ref(91), plan1 = ref(92);
          let createProps = null, dirProps = null, resolveSecond = null, trialLedger = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'TrialAPI.js': {
              read: async url => {
                if (url.includes(d1)) {
                  return {
                    meta: { as_of: '2026-10-10T08:00:00' },
                    data: {
                      draft_ref: d1, status: 'editing', base: { plan_ref: plan1 }, base_identity: { kind: 'official', plan_ref: plan1, version: 1, display_name: '正式采用方案' }, baseline: { plan_ref: plan1, version: 1 },
                      baseline_freshness: { current: true, baseline: { plan_ref: plan1, version: 1 }, current_official: { plan_ref: plan1, version: 1 }, message: null },
                      time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-12T08:00:00' },
                      comparison: { delivery_summary: {} }, validation: { constraints_status: 'valid', issues: [] },
                      task_count: 1, unplanned_operations: [], write_context: { write_token: tok('t'), capabilities: { 'trial.save': true, 'trial.discard': true } },
                    },
                  };
                }
                return new Promise(r => { resolveSecond = r; });
              },
            },
            'TrialContract.js': { target() {}, check() {}, originTask: () => null },
            'TrialControls.jsx': Object.assign(Object.fromEntries(Object.entries(controlsStub(R)).filter(([k]) => k !== 'default')), { Download: () => null }),
            'TrialSession.js': {
              useCommands: () => ({ busy: false, unconfirmed: false, error: null, isUnconfirmed: () => false, clearRejection() {}, abandon() {}, ledger: trialLedger }),
            },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'tw-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { trial_draft_status: String, delivery_coverage: () => '', trial_constraint_status: String, trial_source_label: () => '正式采用方案 · v1' },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'DecisionHistoryAPI.js': { historyOrigin: () => null },
            'WorkbenchFormat.js': { dateTime: String, compactRange: () => '', rangeWithTitle: () => ({ text: '', title: '' }) },
            'TrialCatalog.jsx': {
              Directory: props => { dirProps = props; return R.createElement('div', null); },
              Create: props => { createProps = props; return R.createElement('div', { 'data-create': 'true' }); },
            },
            'TrialResults.jsx': { Summary: () => null, Results: () => null },
            'TrialGantt.jsx': () => null,
            'TrialDetails.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'TrialWorkspace.jsx']);
          const { TrialWorkspaceSession } = getMod('TrialWorkspace.jsx');
          trialLedger = getMod('shared/session/write-basis.js').createBasisLedger();
          const m = sb.mount(R.createElement(TrialWorkspaceSession, {
            initialTarget: { draft_ref: d1 }, onNavigate() {}, renderAdoption: () => null, onTargetChange() {},
          }));
          await sb.turns();
          // Open directory and switch to d2 (remains loading)
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('草稿 / 试调方案列表')));
          await sb.turns();
          sameJson(dirProps.filterBase, { plan_ref: plan1 });
          await dirProps.onOpen({ draft_ref: d2 });
          await sb.turns();
          // While d2 is loading, click 新增试调 -> Create MUST receive initialBase === null (never old plan1)
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增试调'));
          await sb.turns();
          assert.equal(createProps.initialBase, null, 'TrialWorkspace passes initialBase=null while target switch is loading');
          m.unmount();
        }

        // 3. OutsourcingControls: selected bar renders outside {data && ...} on page read failure, and reset() keeps selected items.
        {
          const op1 = ref(95), op2 = ref(96);
          const row1 = { operation_ref: op1, sequence: 10, label: '电镀', business_code: 'OP-10', piece: null, can_register: true, batch: { business_code: 'B1', label: '轴' }, supplier: { label: 'S1' }, issues: [] };
          const row2 = { operation_ref: op2, sequence: 20, label: '热处理', business_code: 'OP-20', piece: null, can_register: true, batch: { business_code: 'B1', label: '轴' }, supplier: { label: 'S1' }, issues: [] };
          let readShouldFail = false;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'OutsourcingContract.js': {
              fields: ['sent', 'planned', 'confirmedState', 'returned_quantity', 'last_arrival_at', 'returned'],
              labels: { sent: '发出', planned: '计划回厂', confirmedState: '状态', returned_quantity: '已回件数', last_arrival_at: '最近到货', returned: '全部回厂' },
              states: { in_transit: '外协中' },
              read: async () => {
                if (readShouldFail) throw new Error('翻页失败');
                return { meta: { snapshot_ref: tok('o') }, data: { items: [row1, row2], page: { number: 1, size: 10, total: 2, pages: 1 } } };
              },
              preview: async () => ({}),
              memberConflict: () => '', arriving: () => false, choosesState: () => false, corrected: () => false,
              input: () => ({}), whole: () => 0, addCalendarDays: () => '',
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-g', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          const cmd = { busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, saved: null, error: null, rejection: null, runRefresh: fn => fn(), clearRejection() {}, abandon() {} };
          const m = sb.mount(R.createElement(Editor, { item: null, command: cmd, memory: { open: () => '' }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onOpen() {} }));
          await sb.turns();
          // Select row1
          const radio1 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-10');
          sb.change(radio1, '', true);
          assert(sb.document.find(n => n.attributes['aria-label'] === '已选择成员').textContent.includes('OP-10'));
          // Click refresh while next read fails -> selected bar MUST remain visible and keep OP-10, and allow removing it
          readShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新可登记工序'));
          await sb.turns();
          const selectedBar = sb.document.find(n => n.attributes['aria-label'] === '已选择成员');
          assert(selectedBar && selectedBar.textContent.includes('OP-10'), 'Outsourcing selected bar survives refresh and page failure');
          sb.click(selectedBar.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '移除工序 OP-10'));
          assert(!sb.document.find(n => n.attributes['aria-label'] === '已选择成员'), 'User can remove selected operation even while list read failed');
          m.unmount();
        }

        // 4. OperatorCalendarPanel: mode === 'range' renders independently of monthly editorData so month failure never hides range maintenance.
        {
          const opRef = ref(99);
          let failMonth = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': { blocked: () => '', monthGrid: () => [] },
            'CalendarContract.js': { sameWorkdaySchedule: () => true },
            'OperatorCalendarContract.js': {
              draftOf: () => ({ explicit: false, type: 'work', periods: [], eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' }),
              tag: () => ({ tone: 'ok', text: '上班' }),
              rangeInput: form => form.range, results: { delete: '清除，恢复默认' }, dayText: () => '上班',
            },
            'resource-api.js': {
              forNamespace: () => ({
                query: async () => { if (failMonth) throw new Error('本月个人日历读取失败'); return {}; },
                preview: async (_path, body) => ({ data: { counts: { selected: 2, changed: 2 },
                  days: ['2026-10-01', '2026-10-02'].map(date => ({ date, result: 'delete', before: { date, explicit: true }, after: null })),
                  range: body.input, write_context: { write_token: tok('r'), capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] } } }),
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkPeriodFields.jsx': () => null,
            'WorkPeriods.js': { zeroHoursNote: { message: '零工时' } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'oc-g', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'OperatorCalendarPanel.jsx']);
          const { OperatorCalendarPanel } = getMod('OperatorCalendarPanel.jsx');
          const cmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m = sb.mount(R.createElement(OperatorCalendarPanel, {
            entity: { ref: opRef, business_code: 'O-99' }, command: cmd, onClose() {}, Feedback: () => null,
          }));
          await sb.turns();
          assert(sb.document.body.textContent.includes('本月个人日历读取失败'));
          // Switch to range maintenance even though editorData === null, then choose clearing.
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '按日期范围维护'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置，恢复默认'));
          await sb.turns();
          const previewBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检要清除的日期');
          assert(previewBtn && !previewBtn.disabled, 'RangeEditor renders and stays usable when monthly editorData failed');
          sb.click(previewBtn);
          await sb.turns();
          const confirmBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认清除 2 天');
          assert(confirmBtn && !confirmBtn.disabled, 'RangeEditor confirmation button is reachable independent of monthly read');
          m.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_v52_r2_command_session_and_lifecycle_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. MAJOR 1 + MINOR 1 + OD4: command-session refresh lock blocks concurrent replay() while refresh is in-flight,
        // and useIntentKey drops dead sig serialization while exporting shared isRevokingError.
        {
          let resolveRefresh = null, apiCalls = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
            'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {}, outcomes: { done: x => x } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js']);
          const { useCommand, isRevokingError } = getMod('shared/session/command-session.js');
          assert.equal(isRevokingError({ confirmedUncommitted: true, status: 409, code: 'stale_write', fields: [] }), true);
          assert.equal(isRevokingError({ confirmedUncommitted: true, status: 409, code: 'constraint_conflict', fields: [] }), false);
          let cmd = null;
          function Probe() {
            cmd = useCommand({
              command: async () => {
                apiCalls++;
                if (apiCalls === 1) throw Object.assign(new Error('timeout'), { code: 'timeout', confirmedUncommitted: false });
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
              },
            });
            return null;
          }
          const m = sb.mount(R.createElement(Probe));
          await cmd.submit('batch', 'update', ref(1), { write_token: tok('w') }, { qty: 1 });
          await sb.turns();
          assert.equal(cmd.unconfirmed, true);
          const refreshPromise = cmd.runRefresh(() => new Promise(r => { resolveRefresh = r; }));
          await sb.turns();
          assert.equal(cmd.refreshing, true, 'runRefresh marks command.refreshing while in flight');
          await cmd.replay();
          assert.equal(apiCalls, 1, 'replay() is blocked while refresh is in flight');
          resolveRefresh('done');
          await refreshPromise;
          await sb.turns();
          assert.equal(cmd.refreshing, false);
          await cmd.replay();
          await sb.turns();
          assert.equal(apiCalls, 2, 'replay() succeeds after refresh settles');
          assert.equal(cmd.phase, 'done');
          m.unmount();
        }

        // 2. OD10 + MAJOR 1: real useCommand / TrialSession.useCommands timeout -> real refresh/re-preview failure
        //    preserves unconfirmed & replays with identical request_key (no fabricated stale or stubbed runCommandRefresh).
        {
          // (a) OperatorMachinePermissions: real useCommand timeout -> real detail refresh failure -> same request_key replay
          let detailFail = true, cmdCalls = [];
          const opRef = ref(201), mRef = ref(202);
          const opEntity = {
            ref: opRef, business_code: 'O1', label: '工人',
            write_context: { write_token: tok('w'), capabilities: { 'operator.update': true }, blocked_reasons: [] },
            relationships: { machine_permissions: [{ machine_ref: mRef, business_code: 'M1', label: '车床', skill_level: 'normal', is_primary: 'no' }] },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const apiMock = {
            machinePermissionChoices: async () => ({ operator_ref: opRef, op_types: [], machines: [] }),
            detail: async () => {
              if (detailFail) throw Object.assign(new Error('详情刷新失败'), { code: 'timeout' });
              return { meta: { source: 'production' }, data: opEntity };
            },
            machinePermissionsPreview: async () => ({
              preview_ref: tok('p'), rows: [],
              write_context: { write_token: tok('w'), capabilities: { 'operator.machine_permissions': true }, blocked_reasons: [] },
            }),
            command: async (_k, _a, _r, body) => {
              cmdCalls.push(body.request_key);
              if (cmdCalls.length === 1) throw Object.assign(new Error('网络超时'), { code: 'timeout', confirmedUncommitted: false });
              return { result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          let ompKeySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++ompKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { blocked: () => '', stale: () => false, fieldErrors: () => [] },
            'resource-api.js': { forNamespace: () => apiMock },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'omp-r2', confirmLeave: async () => true },
            'WorkbenchTerms.js': { skill_levels: { normal: '普通' }, primary_machine: { no: '否' }, refresh_latest: '刷新最新资料' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'OperatorMachinePermissions.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { OperatorMachinePermissions } = getMod('OperatorMachinePermissions.jsx');
          let liveCmd = null;
          const firstRead = { meta: { source: 'production' }, data: opEntity };
          function OmpHost() {
            liveCmd = useCommand(apiMock);
            const basis = useWriteBasis(liveCmd.ledger, firstRead);
            return R.createElement(OperatorMachinePermissions, { basis, command: liveCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, Feedback: () => null });
          }
          const m = sb.mount(R.createElement(OmpHost));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预览变更'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认保存设备关联'));
          await sb.turns();
          assert.equal(liveCmd.unconfirmed, true, 'OD10: timeout enters real unconfirmed state');
          assert.equal(cmdCalls.length, 1);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(liveCmd.unconfirmed, true, 'OD10: failed detail refresh preserves unconfirmed state');
          const replayBtn = sb.document.find(n => n.tagName === 'BUTTON' && (n.textContent === '确认保存设备关联' || n.textContent === '重试核对上次结果'));
          assert(replayBtn && !replayBtn.disabled, 'OD10: replay action stays reachable after failed detail refresh');
          sb.click(replayBtn);
          await sb.turns();
          assert.equal(cmdCalls.length, 2);
          assert.equal(cmdCalls[1], cmdCalls[0], 'OD10: replay reuses identical frozen request_key after failed refresh');
          assert.equal(liveCmd.phase, 'done');
          m.unmount();

          // (b) TrialCatalog.Create: real useCommands timeout -> real 核对原来源 failure preserves unconfirmed & same request_key replay
          let previewShouldFail = false, trialCmdKeys = [];
          const sbT = createSandbox({});
          const Rt = sbT.ctx.React;
          const planRef = ref(205);
          let trialKeySeq = 0;
          sbT.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++trialKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'TrialAPI.js': {
              preview: async () => {
                if (previewShouldFail) throw Object.assign(new Error('核对原来源失败'), { code: 'timeout' });
                return {
                  data: {
                    base_identity: { kind: 'official', plan_ref: planRef, version: 1, display_name: '正式采用方案' },
                    task_count: 3, validation: { issues: [] },
                    write_context: { write_token: tok('t'), capabilities: { 'trial.create': true } },
                  },
                };
              },
              createInput: (base, scope) => ({ base, scope }),
              command: async (_cmd, _token, key) => {
                trialCmdKeys.push(key);
                if (trialCmdKeys.length === 1) throw Object.assign(new Error('新增超时'), { code: 'timeout', confirmedUncommitted: false });
                return { data: { draft_ref: ref(206), status: 'editing' } };
              },
            },
            'TrialControls.jsx': Object.assign(Object.fromEntries(Object.entries(controlsStub(Rt)).filter(([k]) => k !== 'default')), {
              Tabs: () => null, Pager: () => null,
            }),
            'WorkbenchTerms.js': { trial_draft_statuses: {}, trial_draft_status: String, current_official: '当前正式', historical_official: '历史正式', candidate_status: String, trial_source_label: () => '正式采用方案 · v1' },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'tc-r3', confirmLeave: async () => true },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'PlanAPI.js': { catalog: async () => ({ data: { plans: [], page: { has_more: false } } }) },
            'RunHistoryAPI.js': { scope: q => q, catalog: async () => ({ data: { runs: [], page: { number: 1, size: 10, total: 0 } } }) },
            'RunCandidateAPI.js': { catalog: async () => ({ data: { candidates: [], page: { number: 1, size: 10, total: 0 } } }) },
          };
          const getModT = sbT.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'TrialSession.js', 'TrialCatalog.jsx']);
          const TrialSession = getModT('TrialSession.js').default;
          const { Create: TrialCreate } = getModT('TrialCatalog.jsx');
          let liveTrialCmds = null, trialDone = 0;
          function TrialCreateHost() {
            liveTrialCmds = TrialSession.useCommands(() => { trialDone++; }, '');
            return Rt.createElement(TrialCreate, { initialBase: { plan_ref: planRef }, initialScope: {}, commands: liveTrialCmds, onClose() {}, fixedBase: false });
          }
          const mT = sbT.mount(Rt.createElement(TrialCreateHost));
          await sbT.turns();
          assert.equal(sbT.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), null, 'OD10: 新增草稿窗没有确认勾选');
          sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增草稿'));
          await sbT.turns();
          assert.equal(liveTrialCmds.unconfirmed, true, 'OD10: TrialCatalog.Create enters real unconfirmed on timeout');
          previewShouldFail = true;
          sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对原来源'));
          await sbT.turns();
          assert.equal(liveTrialCmds.unconfirmed, true, 'OD10: failed 核对原来源 preserves TrialSession unconfirmed');
          sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果'));
          await sbT.turns();
          assert.equal(trialCmdKeys.length, 2);
          assert.equal(trialCmdKeys[1], trialCmdKeys[0], 'OD10: TrialCatalog replay reuses frozen request_key after failed recheck');
          assert.equal(trialDone, 1);
          mT.unmount();

          // (c) CalendarDefaultsDialog: real useCommand save timeout (not fabricated stale=true) -> failed reload preserves form & unconfirmed -> successful reload abandons
          let defaultsCalls = 0, defaultsFail = false, cdCmdKeys = [];
          const sb2 = createSandbox({});
          const R2 = sb2.ctx.React;
          const calApiMock = {
            calendarDefaults: async () => {
              defaultsCalls++;
              if (defaultsFail) throw Object.assign(new Error('默认工作时间读取失败'), { code: 'timeout' });
              return { meta: { source: 'production' }, data: { periods: [{ start: '08:00', end: '12:00' }], write_context: { write_token: tok(String(defaultsCalls)), capabilities: { 'calendar.defaults': true }, blocked_reasons: [] } } };
            },
            command: async (_k, _a, _r, body) => {
              cdCmdKeys.push(body.request_key);
              throw Object.assign(new Error('保存默认工作时间超时'), { code: 'timeout', confirmedUncommitted: false });
            },
          };
          sb2.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '3'.repeat(48) },
            'resource-contract.js': { blocked: () => '', stale: () => false, fieldErrors: () => [] },
            'resource-api.js': { forNamespace: () => calApiMock },
            'ResourceControls.jsx': controlsStub(R2),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cd-r2', confirmLeave: async () => true },
            'WorkPeriodFields.jsx': ({ value }) => R2.createElement('div', { 'data-periods': String(value.length) }),
            'WorkPeriods.js': { validate: () => '', describe: () => '08:00-12:00' },
            'ResourceForms.jsx': { Feedback: ({ command }) => command.unconfirmed ? R2.createElement('button', { onClick: command.replay }, '重试核对上次结果') : null },
          };
          const getMod2 = sb2.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'CalendarDefaultsDialog.jsx']);
          const { useCommand: useCdCmd } = getMod2('shared/session/command-session.js');
          const { CalendarDefaultsDialog } = getMod2('CalendarDefaultsDialog.jsx');
          let liveCdCmd = null;
          function CdHost() {
            liveCdCmd = useCdCmd(calApiMock);
            return R2.createElement(CalendarDefaultsDialog, { command: liveCdCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m2 = sb2.mount(R2.createElement(CdHost));
          await sb2.turns();
          assert(sb2.document.find(n => n.attributes['data-periods'] === '1'));
          sb2.submitForm(sb2.document.find(n => n.tagName === 'FORM'));
          await sb2.turns();
          assert.equal(liveCdCmd.unconfirmed, true, 'OD10: real timeout enters unconfirmed without fabricated stale');
          assert.equal(liveCdCmd.stale, false);
          defaultsFail = true;
          sb2.click(sb2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新设置，重新填写'));
          await sb2.turns();
          assert.equal(liveCdCmd.unconfirmed, true, 'CalendarDefaultsDialog.reload must not abandon when reloadAndWait fails');
          assert(sb2.document.find(n => n.attributes['data-periods'] === '1'), 'Failed reload preserves form periods instead of unmounting');
          defaultsFail = false;
          sb2.click(sb2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新设置，重新填写'));
          await sb2.turns();
          assert.equal(liveCdCmd.unconfirmed, false, 'CalendarDefaultsDialog.reload abandons only after fresh defaults arrive');
          m2.unmount();

          // (d) OperatorCalendarPanel locks 刷新本月 during unconfirmed and keeps Feedback replay visible even if editorData is null
          const sb3 = createSandbox({});
          const R3 = sb3.ctx.React;
          sb3.ctx.__wbStubs = {
            'resource-contract.js': { blocked: () => '', monthGrid: () => [] },
            'CalendarContract.js': { sameWorkdaySchedule: () => true },
            'OperatorCalendarContract.js': { draftOf: () => ({ explicit: false, type: 'work', periods: [], eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' }), tag: () => ({ tone: 'ok', text: '上班' }) },
            'resource-api.js': { forNamespace: () => ({ query: async () => { throw new Error('本月读取失败'); } }) },
            'ResourceControls.jsx': controlsStub(R3),
            'WorkPeriodFields.jsx': () => null,
            'WorkPeriods.js': { zeroHoursNote: { message: '零工时' } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'oc-r2', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod3 = sb3.load(['shared/contract/kit.js', 'shared/session/query.js', 'OperatorCalendarPanel.jsx']);
          const { OperatorCalendarPanel } = getMod3('OperatorCalendarPanel.jsx');
          let ocReplayed = 0;
          const ocFrozen = Object.freeze({ requestKey: 'oc-k' });
          const m3 = sb3.mount(R3.createElement(OperatorCalendarPanel, {
            entity: { ref: ref(203), business_code: 'O-203' },
            command: commandStub({ phase: 'rejected', busy: false, stale: false, revoked: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => ocFrozen, runRefresh: fn => fn(), error: new Error('超时'), reset: () => false, abandon() {}, clearRejection() {}, replay: () => { ocReplayed++; }, submit: async () => {} }),
            onClose() {}, Feedback: ({ command }) => command.unconfirmed ? R3.createElement('button', { onClick: command.replay }, '重试核对上次结果') : null,
          }));
          await sb3.turns();
          const refreshMonthBtn = sb3.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新本月');
          assert.equal(refreshMonthBtn.disabled, true, 'MINOR 2a: 刷新本月 is locked while command.unconfirmed');
          const ocReplayBtn = sb3.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果');
          assert(ocReplayBtn, 'MINOR 2a: Feedback replay stays reachable when editorData is null');
          sb3.click(ocReplayBtn);
          assert.equal(ocReplayed, 1);
          m3.unmount();
        }

        // 3. MAJOR 2 + OD6: SystemMaintenanceWorkspace fileSession.outcome captures result settled while unmounted,
        // displays it on remount, and fires onChanged() once deduplicated by seq.
        {
          let resolveCreate = null, changedCount = 0, latestCmd = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const readyHost = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
          const opResult = {
            kind: 'file_operation', host: readyHost,
            operation: { job_ref: tok('j'), state: 'succeeded', terminal: true, code: 'ok', message: '备份已创建', updated_at: '2026-10-12T10:00:00', audit_persisted: true, filename: 'b1.db', history: [] },
          };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'e'.repeat(48) },
            'SystemMaintenanceAPI.js': {
              actions: { create: '新增备份', config: '保存维护配置' },
              hasChanged: () => true,
              host: async () => readyHost,
              read: async () => ({ meta: { as_of: '2026-10-12T10:00:00', snapshot_ref: tok('s') }, data: { rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 }, capabilities: { create: true, blocked_reason: '' }, create_context: { write_token: tok('w') } } }),
              command: () => new Promise(r => { resolveCreate = r; }),
            },
            'SystemRestoreStatus.js': { hostLabels: { ready: '就绪' }, labels: { succeeded: '已完成' } },
            'SystemRestorePanel.jsx': () => null,
            'SystemMaintenanceRecords.jsx': () => null,
            'SystemMaintenanceConfig.jsx': () => null,
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: controlsStub(R).ErrorBox, errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-r2', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceWorkspace.jsx']);
          const SMC = getMod('SystemMaintenanceControls.jsx');
          const origOutcome = SMC.default.Outcome;
          SMC.default.Outcome = props => { latestCmd = props.command; return origOutcome(props); };
          const { SystemMaintenanceWorkspace } = getMod('SystemMaintenanceWorkspace.jsx');
          const mkProps = rev => ({
            tab: 'overview', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
            revision: rev, onChanged() { changedCount++; }, onReadSuspendedChange() {}, recordContexts: {}, onRecordContext() {}, children: null,
          });
          const m1 = sb.mount(R.createElement(SystemMaintenanceWorkspace, mkProps(0)));
          await sb.turns();
          const execPromise = latestCmd.execute('create', tok('w'), {});
          await sb.turns();
          // Unmount BEFORE command settles (user switched away to another page)
          m1.unmount();
          resolveCreate(opResult);
          await execPromise;
          await sb.turns();
          assert.equal(changedCount, 0, 'Unmounted workspace does not invoke stale callback');
          // Remount -> reads module-level fileSession.outcome, shows terminal result, and fires onChanged() exactly once
          const m2 = sb.mount(R.createElement(SystemMaintenanceWorkspace, mkProps(0)));
          await sb.turns();
          assert.equal(changedCount, 1, 'MAJOR 2: remounted workspace consumes pending outcome and fires onChanged once');
          assert(sb.document.body.textContent.includes('备份已创建'), 'MAJOR 2: remounted workspace renders outcome result');
          m2.render(R.createElement(SystemMaintenanceWorkspace, mkProps(1)));
          await sb.turns();
          assert.equal(changedCount, 1, 'MAJOR 2: outcome seq deduplicates onChanged across re-renders');
          await latestCmd.acknowledgeOutcome();
          await sb.turns();
          assert(!sb.document.body.textContent.includes('备份已创建'), 'acknowledgeOutcome clears module-level outcome');
          m2.unmount();
        }

        // 4. MINOR 2b: FieldWorkspace + FieldDetail render only ONE 取消暂存编辑 button when displayTask exists and read is loading/error.
        {
          const taskRef = ref(210), opRef = ref(211), planRef = ref(212);
          let listCalls = 0, resolveSecondList = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'FieldAPI.js': {
              initial: () => ({ plan_ref: planRef, size: 20 }),
              list: () => {
                listCalls++;
                if (listCalls === 1) {
                  return Promise.resolve({
                    meta: { snapshot_ref: tok('s') },
                    data: {
                      plan: { plan_ref: planRef, display_name: '计划', is_current_official: true, version: 1 },
                      scope: { plan_ref: planRef },
                      tasks: [{ task_ref: taskRef, operation_ref: opRef }],
                      page: { number: 1, size: 20, total: 1, pages: 1 },
                      summary: {}, closed_out_batches: [],
                    },
                  });
                }
                return new Promise(r => { resolveSecondList = r; });
              },
              detail: async () => new Promise(() => {}),
            },
            'shared/session/command-session.js': { useCommand: () => commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true }) },
            'FieldControls.jsx': Object.assign(Object.fromEntries(Object.entries(controlsStub(R)).filter(([k]) => k !== 'default')), { Feedback: () => null, State: () => null }),
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fw-r2', confirmLeave: async () => true },
            'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史', plan_version: v => 'v' + v, execution_states: {}, report_actions: {} },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'FieldDraftModel.js': { continuation: () => '' },
            'FieldFilters.jsx': () => null,
            'FieldTable.jsx': ({ onOpen }) => R.createElement('button', { onClick: () => onOpen(taskRef) }, '打开任务'),
            'FieldDetail.jsx': ({ editor, onCloseEditor }) => R.createElement('div', null,
              R.createElement('button', { onClick: () => editor ? onCloseEditor() : null }, editor ? '取消暂存编辑' : '无编辑'),
              R.createElement('button', { 'data-start-edit': 'true' }, '开编')),
            'FieldFiles.jsx': () => null,
          };
          let capturedOnEdit = null;
          sb.ctx.__wbStubs['FieldDetail.jsx'] = ({ editor, onEdit, onCloseEditor }) => {
            capturedOnEdit = onEdit;
            return R.createElement('div', null, editor ? R.createElement('button', { onClick: onCloseEditor }, '取消暂存编辑') : null);
          };
          const getMod = sb.load(['shared/session/query.js', 'FieldWorkspace.jsx']);
          const { FieldWorkspace } = getMod('FieldWorkspace.jsx');
          const m = sb.mount(R.createElement(FieldWorkspace, { initialContext: { plan_ref: planRef }, onNavigate() {} }));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开任务'));
          await sb.turns();
          sb.ctx.ReactDOM.flushSync(() => capturedOnEdit({ taskRef, action: 'create' }));
          await sb.turns();
          // Trigger refresh -> read.loading=true while displayTask still kept
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
          await sb.turns();
          const cancelBtns = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑');
          assert.equal(cancelBtns.length, 1, 'MINOR 2b: exactly one 取消暂存编辑 button rendered when displayTask is mounted during loading');
          m.unmount();
        }

        // 5. MINOR 3 + OD3: BatchMaterialEditor accept() resets page > 1 / snapshot_ref to page 1 without stale snapshot_ref.
        {
          const bRef = ref(220), mRef = ref(221);
          const choiceScopes = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              materialChoices: async scope => {
                choiceScopes.push({ ...scope });
                return {
                  meta: { snapshot_ref: tok('m') },
                  data: { entities: [{ ref: mRef, business_code: 'M1', label: '钢板', fields: { unit: 'kg' } }], page: { number: scope.page, pages: 2, total: 25, size: 20 } },
                };
              },
              detail: async () => ({
                meta: { source: 'production' },
                data: { ref: bRef, business_code: 'B1', fields: { quantity: 10 }, operations: [], materials: { requirements: [] }, write_context: { write_token: tok('b'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] } },
              }),
              materialDetail: async () => ({ data: { status: 'active', fields: { unit: 'kg' } } }),
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Pager: ({ onPage }) => R.createElement('button', { onClick: () => onPage(2) }, '下一页物料'),
            }),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bm-r2', confirmLeave: async () => true },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js', 'BatchMaterialEditor.jsx']);
          const { BatchMaterialEditor } = getMod('BatchMaterialEditor.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
          const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m = sb.mount(R.createElement(MatHost, {
            source: { meta: { source: 'production' }, data: { ref: bRef, business_code: 'B1', fields: { quantity: 10 }, operations: [], materials: { requirements: [] }, write_context: { write_token: tok('a'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] } } },
            command: cmd, onCommitted() {}, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          await sb.turns();
          // Navigate to page 2 carrying snapshot_ref
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下一页物料'));
          await sb.turns();
          assert.equal(choiceScopes.at(-1).page, 2);
          assert.equal(choiceScopes.at(-1).snapshot_ref, tok('m'));
          // Reload and accept -> MUST reset to page 1 without stale snapshot_ref
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
          await sb.turns();
          assert.equal(choiceScopes.at(-1).page, 1, 'MINOR 3: accept resets paged material choices to page 1');
          assert.equal(choiceScopes.at(-1).snapshot_ref, undefined, 'MINOR 3: accept drops stale snapshot_ref');
          m.unmount();
        }

        // 6. MINOR 4 + OD18: OutsourcingControls reconciles selected operations by permanent operation_ref on refresh.
        {
          const op1 = ref(230), op2 = ref(231), b1 = ref(232), s1 = ref(233), s2 = ref(234);
          let refreshed = false, previewCalls = 0;
          const mkRow = (opRef, code, supplierRef, canRegister = true, outsourcingRef = null) => ({
            operation_ref: opRef, batch_ref: b1, supplier_ref: supplierRef, sequence: code === 'OP-10' ? 10 : 20,
            label: code, business_code: code, piece: null, can_register: canRegister, outsourcing_ref: outsourcingRef,
            batch: { business_code: 'B1', label: '轴' }, supplier: { label: supplierRef === s1 ? 'S1' : 'S2' }, issues: [],
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'OutsourcingContract.js': {
              labels: { sent: '发出', planned: '计划回厂', confirmedState: '状态', returned_quantity: '已回件数', last_arrival_at: '最近到货', returned: '全部回厂' },
              states: { in_transit: '外协中' },
              stamp: v => v,
              target: v => v,
              check: (ok, msg) => { if (!ok) throw new Error(msg); },
              read: async () => ({
                meta: { snapshot_ref: tok(refreshed ? '2' : '1') },
                data: {
                  items: refreshed
                    ? [mkRow(op1, 'OP-10', s1, true), mkRow(op2, 'OP-20', s2, true)]
                    : [mkRow(op1, 'OP-10', s1, true), mkRow(op2, 'OP-20', s1, true)],
                  page: { number: 1, size: 10, total: 2, pages: 1 },
                },
              }),
              preview: async () => { previewCalls++; return { meta: { as_of: '2026-10-12' }, data: {} }; },
            },
            'shared/network/transport.js': { requestKey: p => p + '-' + 'f'.repeat(48) },
            'WorkbenchTerms.js': { outcomes: { done: x => x }, op_type_categories: {}, merge_modes: {} },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-r2', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'OutsourcingContract.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          const cmd = { busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, saved: null, error: null, rejection: null, runRefresh: fn => fn(), clearRejection() {}, abandon() {} };
          const m = sb.mount(R.createElement(Editor, { item: null, command: cmd, memory: { open: () => '' }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onOpen() {} }));
          await sb.turns();
          // Switch to merged mode and select op1 + op2 (both s1)
          const mergedRadio = sb.document.find(n => n.tagName === 'INPUT' && n.value === 'merged');
          sb.change(mergedRadio, 'merged', true);
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-10'), '', true);
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-20'), '', true);
          // Fill required fields
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '发出'), '2026-10-12T08:00:00');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '计划回厂'), '2026-10-15T08:00:00');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '外协经办人'), '张三');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '外协核实原因'), '合并发出');
          // Refresh: op2 supplier changed from s1 -> s2
          refreshed = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新可登记工序'));
          await sb.turns();
          const selectedBar = sb.document.find(n => n.attributes['aria-label'] === '已选择成员');
          assert(selectedBar.textContent.includes('不同外协供应商'), 'MINOR 4: refreshed supplier conflict immediately reflected in selected bar');
          // Attempt preview -> MUST be intercepted locally instead of submitting stale s1 snapshot
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检核对'));
          await sb.turns();
          assert.equal(previewCalls, 0, 'MINOR 4: stale selection conflict blocks preview before sending');
          assert(sb.document.body.textContent.includes('同一外协供应商'));
          m.unmount();
        }

        // 7. MINOR 5: CalendarContract.input preserves existing holiday periods when editing note only.
        {
          const sb = createSandbox({});
          sb.ctx.__wbStubs = { 'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} } };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkPeriods.js', 'resource-contract.js', 'CalendarContract.js']);
          const K = getMod('CalendarContract.js');
          const holidayWithPeriods = {
            explicit: true,
            fields: { type: 'rest', periods: [{ start: '09:00', end: '12:00' }], eff: 100, allowNormal: 'no', allowUrgent: 'no', note: '旧备注' },
          };
          const patch = K.input({ type: 'rest', periods: [{ start: '09:00', end: '12:00' }], eff: '100', allowNormal: 'no', allowUrgent: 'no', note: '新备注' }, holidayWithPeriods);
          assert.equal('periods' in patch, false, 'MINOR 5: editing note on existing rest day with periods must not send periods: []');
          assert.equal(patch.note, '新备注');
          const workToRest = K.input({ type: 'rest', periods: [{ start: '08:00', end: '12:00' }], eff: '100', allowNormal: 'yes', allowUrgent: 'yes', note: '' }, {
            explicit: true,
            fields: { type: 'work', periods: [{ start: '08:00', end: '12:00' }], eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note: null },
          });
          sameJson(workToRest.periods, [], 'MINOR 5: switching workday to rest day still sends periods: []');
        }

        // 8. MINOR 11-1: ResourceForms locks unit input with hint when material is referenced by batch requirements.
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': {
              blocked: () => '', fieldErrors: () => [],
              draft: (_k, e) => ({ business_code: e.business_code, label: e.label, fields: { ...e.fields }, relationships: {} }),
              sameDraft: () => true, resourceName: () => '物料', codeLabel: () => '物料编号', nameLabel: () => '名称',
              statuses: { material: [['active', '在用']] }, relations: { material: [] }, fieldLabels: () => ({}),
              fieldValue: (_k, _f, v) => String(v || ''), own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), input: (_k, d) => d,
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Field: ({ label, hint, children }) => R.createElement('label', null, label, children, hint ? R.createElement('span', { 'data-hint': 'true' }, hint) : null),
            }),
            'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {}, refresh_latest: '刷新最新资料', outcomes: { done: x => x } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rf-m11', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
            'ResourceDetailRelations.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'ResourceForms.jsx']);
          const { ResourceForms } = getMod('ResourceForms.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const m11Cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {} });
          const m11Read = { meta: { source: 'production' }, data: {
            ref: ref(240), business_code: 'MAT-1', label: '钢材', fields: { spec: '', unit: 'kg', stock_qty: '10', status: 'active', remark: '' }, relationships: { batch_requirement_count: 3 }, issues: [],
            write_context: { write_token: tok('w'), capabilities: { 'material.update': true, 'material.delete': false }, blocked_reasons: [] },
          } };
          function M11Host() {
            const basis = useWriteBasis(m11Cmd.ledger, m11Read);
            return R.createElement(ResourceForms, { kind: 'material', action: 'update', basis, readLatest: async () => m11Read, command: m11Cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m = sb.mount(R.createElement(M11Host));
          const unitInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.name === 'unit');
          assert.equal(unitInput.disabled, true, 'MINOR 11-1: referenced material disables unit input');
          assert(sb.document.body.textContent.includes('已被 3 条批次物料需求引用'), 'MINOR 11-1: unit hint explains batch requirement lock');
          m.unmount();
        }

        // 8b. 单条删除只留危险色的「确认删除」：基础资料删除窗与设备组/班次目录的删除都没有重复勾选，打开删除窗不算未保存草稿。
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const dirtyCalls = [];
          sb.ctx.__wbStubs = {
            'resource-contract.js': {
              blocked: () => '', fieldErrors: () => [],
              draft: (_k, e) => ({ business_code: e.business_code, label: e.label, fields: { ...e.fields }, relationships: {} }),
              sameDraft: () => true, resourceName: () => '设备', codeLabel: () => '设备编号', nameLabel: () => '名称',
              statuses: { machine: [['active', '在用']] }, relations: { machine: [] }, fieldLabels: () => ({}),
              fieldValue: (_k, _f, v) => String(v || ''), own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), input: (_k, d) => d,
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {}, refresh_latest: '刷新最新资料', outcomes: { done: x => x } },
            'WorkbenchGuards.js': { useDirtyGuard: options => { dirtyCalls.push(options.dirty); return 'rf-del'; }, confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String, date: String },
            'ResourceDetailRelations.jsx': () => null,
            'ResourceCatalogModel.js': { names: { machine_group: '设备组' }, memberCount: () => 2 },
            'WorkPeriods.js': { describe: String },
            'WorkPeriodFields.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'ResourceForms.jsx', 'ResourceCatalogEditor.jsx']);
          const { ResourceForms } = getMod('ResourceForms.jsx');
          const { ResourceCatalogEditor } = getMod('ResourceCatalogEditor.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const sent = [];
          const delCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {},
            submit: async (...args) => { sent.push(args); } });
          const delRead = { meta: { source: 'production' }, data: {
            ref: ref(250), business_code: 'M-1', label: '车床', fields: { status: 'active' }, relationships: {}, issues: [],
            write_context: { write_token: tok('d'), capabilities: { 'machine.delete': true }, blocked_reasons: [] },
          } };
          function DeleteHost() {
            const basis = useWriteBasis(delCmd.ledger, delRead);
            return R.createElement(ResourceForms, { kind: 'machine', action: 'delete', basis, readLatest: async () => delRead, command: delCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m = sb.mount(R.createElement(DeleteHost));
          assert(!sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), 'Single resource delete has no acknowledgement checkbox');
          const confirm = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除');
          assert.equal(confirm.disabled, false, 'Single resource delete confirms with the danger button directly');
          assert(confirm.className.includes('danger'));
          assert.equal(dirtyCalls[dirtyCalls.length - 1], false, 'An opened delete window is not an unsaved draft');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(sent.length, 1);
          sameJson([sent[0][1], sent[0][2], sent[0][4]], ['delete', ref(250), {}]);
          m.unmount();
          const catalog = sb.mount(R.createElement(ResourceCatalogEditor, { kind: 'machine_group', editor: { action: 'delete', draft: {} },
            base: { business_code: 'G-1', label: '车床组', status: 'active', fields: { remark: '' } }, disabled: false, error: null, onChange() {}, onValidationError() {} }));
          assert(sb.document.body.textContent.includes('确认删除该设备组'));
          assert(!sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), 'Catalog delete has no acknowledgement checkbox');
          catalog.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_v52_r3_closure_slice1_contracts():
    """Round-3 Slice 1 closure contracts: OD1+OD2, MAJOR 1-4, MINOR 3-4, OD5, OD47."""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. OD1 + OD2 + OD47: command-session drops runCommandRefresh, exports hasCleanTerminalRejection; RunDecisionProcess drops Elapsed.
        //    hasCleanTerminalRejection 只收错误一个参数，constraint_conflict 恒不算明确终拒；外协会话与 useCommand 用同一条件
        //    （外协两窗登记同一成员，生产先核票报 stale_write，见 test_frontend_contract 的外协编辑器用例）。
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
            'resource-contract.js': { fieldErrors: e => (e && Array.isArray(e.fields) ? e.fields : []), stale: e => Boolean(e && e.code === 'stale_write') },
            'RunPresentation.js': { elapsed: () => '1s', stage: () => '' },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { run_status: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunDecisionProcess.jsx']);
          const CS = getMod('shared/session/command-session.js');
          assert.equal('runCommandRefresh' in CS, false, 'OD1: runCommandRefresh removed from command-session');
          assert.equal('runCommandRefresh' in CS.default, false, 'OD1: runCommandRefresh removed from default export');
          assert.equal(typeof CS.hasCleanTerminalRejection, 'function', 'OD2: hasCleanTerminalRejection exported');
          const ccErr = { confirmedUncommitted: true, code: 'constraint_conflict', status: 409, fields: [] };
          assert.equal(CS.hasCleanTerminalRejection(ccErr), false, 'OD2: constraint_conflict is not a clean terminal rejection');
          const RDP = getMod('RunDecisionProcess.jsx');
          assert.equal('Elapsed' in RDP, false, 'OD47: Elapsed named export removed');
          assert.equal('Elapsed' in RDP.default, false, 'OD47: Elapsed default property removed');
        }

        // 2. MAJOR 1: Adoption sessions (TrialAdoptionState + CalibrationAdoptionState) & RunJobPanel & BatchSplitPanel
        //    hold refresh lock during refresh, block replay/submit in flight, defer abandon() until success, keep unconfirmed on failure.
        {
          // (a) TrialAdoptionState
          let previewDef = null, submitKeys = [], submitShouldFail = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const scope = { scenario_ref: ref(301), draft_ref: ref(302), task_count: 2, baseline: { plan_ref: ref(303), version: 1 } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'b'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'ta-g', confirmLeave: async () => true },
            'RunAdoptionAPI.js': { input: d => d },
            'TrialAdoptionAPI.js': {
              source: s => s,
              sameScenario: () => true,
              preview: () => new Promise((res, rej) => { previewDef = { res, rej }; }),
              adopt: async (_preview, _tok, _values, key) => {
                submitKeys.push(key);
                if (submitShouldFail) throw Object.assign(new Error('采用超时'), { code: 'timeout', confirmedUncommitted: false });
                return { result: 'committed', data: { plan_ref: ref(304), version: 2 } };
              },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'TrialAdoptionState.js']);
          const useSession = getMod('TrialAdoptionState.js').useSession;
          let sess = null;
          function TaHost() { sess = useSession({ data: scope, disabled: false, onAdopted: () => {} }); return null; }
          const m = sb.mount(R.createElement(TaHost));
          const p1 = sess.inspect();
          previewDef.res({ scenario_ref: scope.scenario_ref, write_context: { write_token: tok('w'), capabilities: { 'trial.adopt': true } }, validation: { can_adopt: true, issues: [] } });
          await p1; await sb.turns();
          sb.ctx.ReactDOM.flushSync(() => sess.change({ reason: '测试采用', declared_operator: '王工' }));
          await sb.turns();
          await sess.submit(); await sb.turns();
          assert.equal(sess.unconfirmed, true, 'MAJOR 1: TrialAdoptionState enters unconfirmed on timeout');
          assert.equal(submitKeys.length, 1);
          // Start refresh -> while in flight, replay() and close() are blocked!
          const p2 = sess.inspect();
          await sb.turns();
          assert.equal(sess.busy, true);
          await sess.replay();
          assert.equal(submitKeys.length, 1, 'MAJOR 1: replay blocked while TrialAdoptionState refresh is in flight');
          previewDef.rej(new Error('刷新失败'));
          await p2; await sb.turns();
          assert.equal(sess.unconfirmed, true, 'MAJOR 1: failed refresh preserves unconfirmed key');
          // Now succeed refresh -> abandons unconfirmed!
          const p3 = sess.inspect();
          await sb.turns();
          previewDef.res({ scenario_ref: scope.scenario_ref, write_context: { write_token: tok('x'), capabilities: { 'trial.adopt': true } }, validation: { can_adopt: true, issues: [] } });
          await p3; await sb.turns();
          assert.equal(sess.unconfirmed, false, 'MAJOR 1: successful refresh abandons unconfirmed');
          m.unmount();

          // (b) BatchSplitPanel: inspect holds command.runRefresh, blocks replay during refresh, defers abandon on failure
          let splitDetailDef = null, splitKeys = [], liveSplitCmd = null;
          const sbS = createSandbox({});
          sbS.ctx.ReactDOM.createPortal = x => x;
          const Rs = sbS.ctx.React;
          const bRef = ref(310);
          const splitApi = {
            detail: () => new Promise((res, rej) => { splitDetailDef = { res, rej }; }),
            preview: async () => ({
              meta: { source: 'production' },
              data: {
                entity_ref: bRef, preview_ref: tok('p'), source_code: 'B-310', original_quantity: 10,
                child_code: 'B-310-1', quantity: 5, remaining_quantity: 5, child_tier: 'sub', has_materials: false, startable_quantity: null, maximum_quantity: 9,
                as_of_date: '2026-10-10', materials: [], warnings: [], can_confirm: true,
                write_context: { write_token: tok('s'), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
              },
            }),
            command: async (_k, _a, _r, body) => {
              splitKeys.push(body.request_key);
              if (splitKeys.length === 1) throw Object.assign(new Error('拆批超时'), { code: 'timeout', confirmedUncommitted: false });
              return { result: 'committed', receipt_ref: tok('r'), data: { child_ref: ref(311) } };
            },
          };
          let splitKeySeq = 0;
          sbS.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++splitKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'BatchAPI.js': splitApi,
            'BatchContract.js': { reason: () => '' },
            'ResourceControls.jsx': Object.assign(controlsStub(Rs), { Field: ({ label, children }) => Rs.createElement('label', null, label, children) }),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bs-g', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String },
            'ResourceForms.jsx': { Feedback: ({ command }) => { liveSplitCmd = command; return null; } },
          };
          const getModS = sbS.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'BatchSplitPanel.jsx']);
          const { BatchSplitPanel } = getModS('BatchSplitPanel.jsx');
          const mS = sbS.mount(Rs.createElement(BatchSplitPanel, {
            refs: [bRef], day: '2026-10-12', disabled: false, onCommitted() {}, onActivityChange() {},
          }));
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检可开工数量'));
          await sbS.turns();
          splitDetailDef.res({ meta: { source: 'production', snapshot_ref: tok('1') }, data: { ref: bRef, business_code: 'B-310', fields: { quantity: 10 }, write_context: { write_token: tok('1') } } });
          await sbS.turns();
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认拆批并选择子批'));
          await sbS.turns();
          assert.equal(liveSplitCmd.unconfirmed, true, 'MAJOR 1: BatchSplitPanel enters unconfirmed on timeout');
          // R3-OD18a + MAJOR 2: Trigger re-preview from inside the modal footer button; error renders inside modal!
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检可开工数量'));
          await sbS.turns();
          assert.equal(liveSplitCmd.refreshing, true, 'MAJOR 1: BatchSplitPanel holds command.runRefresh');
          await liveSplitCmd.replay();
          assert.equal(splitKeys.length, 1, 'MAJOR 1: replay blocked while BatchSplitPanel inspect is in flight');
          splitDetailDef.rej(new Error('详情失败'));
          await sbS.turns();
          assert.equal(liveSplitCmd.unconfirmed, true, 'MAJOR 1: BatchSplitPanel keeps unconfirmed on inspect failure');
          const splitModal = sbS.document.find(n => n.attributes && n.attributes['data-modal'] === '确认拆成两批');
          assert(splitModal && splitModal.textContent.includes('详情失败'), 'MAJOR 2: BatchSplitPanel renders inspect error inside modal');
          await liveSplitCmd.replay();
          await sbS.turns();
          assert.equal(splitKeys.length, 2);
          assert.equal(splitKeys[1], splitKeys[0], 'MAJOR 1: BatchSplitPanel replays same key after failed inspect');
          mS.unmount();
        }

        // 3. MAJOR 2: BatchForms create-mode reload uses Promise.allSettled; choices or list half-failure blocks review & abandon
        //    and locks stale createContext against non-unconfirmed submit until both fulfill and review is accepted.
        {
          let choicesShouldFail = true, listShouldFail = false, listCalls = 0, abandoned = 0, unconfirmed = true;
          const submittedTokens = [];
          const partRef = ref(320);
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              choices: async () => {
                if (choicesShouldFail) throw new Error('图号候选失败');
                return { data: { parts: [{ ref: partRef, business_code: 'P-320', label: '轴' }] } };
              },
              list: async () => {
                listCalls++;
                if (listShouldFail) throw new Error('批次列表刷新失败');
                return { meta: { source: 'production', snapshot_ref: tok('s') }, data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 }, create_context: { write_token: tok('c'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } };
              },
            },
            'resource-contract.js': { fieldErrors: () => [] },
            'ResourceControls.jsx': controlsStub(R),
            'BatchControls.jsx': {
              BaseFields: ({ value, setValue }) => R.createElement('div', null,
                R.createElement('input', { 'aria-label': '批次号', value: value.business_code, onChange: e => setValue({ ...value, business_code: e.target.value }) }),
                R.createElement('input', { 'aria-label': '图号', value: value.part_ref, onChange: e => setValue({ ...value, part_ref: e.target.value }) }),
                R.createElement('input', { 'aria-label': '数量', value: value.quantity, onChange: e => setValue({ ...value, quantity: e.target.value }) })),
              display: String, rawDateEntry: () => null, rawDateEntries: () => null,
            },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-m2', confirmLeave: async () => true },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {} },
            'WorkbenchFormat.js': { hours: String, number: String },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js', 'BatchForms.jsx']);
          const { BaseEditor } = getMod('BatchForms.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const bfFrozen = Object.freeze({ requestKey: 'bf-m2' });
          const bfCmd = commandStub({
            busy: false, stale: false,
            isUnconfirmed: () => unconfirmed, frozen: () => (unconfirmed ? bfFrozen : null),
            reset: () => true,
            abandon() { abandoned++; unconfirmed = false; }, runRefresh: fn => fn(),
            clearRejection() {},
            submit: async (_k, _a, _r, writeCtx) => { submittedTokens.push(writeCtx.write_token); }, replay: async () => {},
          });
          const listSource = { meta: { source: 'production', snapshot_ref: tok('l') }, data: { entities: [], page: { number: 2, size: 20, total: 30, pages: 2 },
            create_context: { write_token: tok('a'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } };
          let createBasis = null;
          function BfCreateHost() {
            createBasis = useWriteBasis(bfCmd.ledger, listSource);
            const cmd = Object.assign(bfCmd, { phase: unconfirmed ? 'rejected' : 'idle', unconfirmed, error: unconfirmed ? new Error('超时') : null });
            return R.createElement(BaseEditor, { creating: true, basis: createBasis, onReadFailure: createBasis.fail, subjectRetired: false, command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const m = sb.mount(R.createElement(BfCreateHost));
          await sb.turns();
          // (a) list succeeds while choices rejects -> MUST NOT publish review or call abandon()
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(createBasis.current, listSource, 'MAJOR 2: 图号候选失败时第 1 页读取不发布给新增依据持有者');
          assert.equal(createBasis.loadFailed, true, 'MAJOR 2: 半失败记为新增依据最近一次刷新失败');
          assert.equal(listCalls, 1);
          assert.equal(abandoned, 0, 'MAJOR 2: choices rejection prevents abandon() even when list succeeded');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), 'MAJOR 2: choices rejection prevents publishing review');
          // (b) Both fulfill -> publishes review & calls abandon()
          choicesShouldFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert.equal(abandoned, 1, 'MAJOR 2: abandon() called once both list and choices fulfill');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), 'MAJOR 2: review published when both fulfill');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          // (c) Symmetric non-unconfirmed half-failure: choices succeeds while list rejects -> locks stale create_context against submit!
          unconfirmed = false;
          m.render(R.createElement(BfCreateHost));
          await sb.turns();
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '批次号'), 'B-NEW');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '图号'), partRef);
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '数量'), '10');
          listShouldFail = true;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), 'M2: list rejection prevents publishing review');
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增').disabled, true, 'M2: list rejection locks 确认新增 button');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(submittedTokens.length, 0, 'M2: half-failed create reload blocks submitting stale create_context');
          listShouldFail = false;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns();
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增').disabled, false, 'M2: accepting fresh create review unlocks 确认新增');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submittedTokens, [tok('c')], 'M2: unlocked create form submits adopted fresh write_token');
          m.unmount();
        }

        // 4. MAJOR 1 + MINOR 2: SystemMaintenanceWorkspace + SystemMaintenanceConfig configRefreshLock,
        //    host operations_available=false does not block unconfirmed config replay, GET 503 preserves draft/replay,
        //    configUnconfirmed && changed allows both keep-draft refresh and discard (one guard confirmation each), and sameConfig avoids false 3-way merge.
        {
          let cfgDef = null, cfgCalls = 0, cfgSaveKeys = [], latestCmd = null, prompts = 0;
          let hostState = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
          const makeCfg = (retention, token) => ({
            data: {
              values: { auto_backup_enabled: 'yes', backup_retention_count: retention },
              defaulted_fields: [],
              write_context: { write_token: token },
            },
          });
          const sb = createSandbox({});
          let cryptoFillSeq = 0;
          sb.ctx.crypto = { getRandomValues: v => { v.fill(++cryptoFillSeq); return v; } };
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': {
              actions: { create: '新增备份', config: '保存八项维护配置' },
              fields: [
                { key: 'auto_backup_enabled', label: '自动备份', group: 'backup', switch: true },
                { key: 'backup_retention_count', label: '保留份数', group: 'backup', unit: '份' },
              ],
              normalize: v => ({ valid: true, values: v, errors: {} }),
              hasChanged: () => false,
              blocked: () => '',
              host: async () => ({ ...hostState }),
              read: async kind => {
                if (kind !== 'config') return { meta: { snapshot_ref: tok('b'), as_of: '2026-10-12' }, data: { rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 }, capabilities: { blocked_reason: '' }, create_context: { write_token: tok('w') } } };
                cfgCalls++;
                if (cfgCalls === 1) return makeCfg('10', tok('1'));
                return new Promise((res, rej) => { cfgDef = { res, rej }; });
              },
              command: async (_action, _tok, _input, key) => {
                cfgSaveKeys.push(key);
                throw Object.assign(new Error('配置超时'), { code: 'timeout', confirmedUncommitted: false });
              },
            },
            'SystemRestoreStatus.js': { labels: {}, hostLabels: { ready: '就绪' } },
            'SystemRestorePanel.jsx': () => null,
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: controlsStub(R).ErrorBox, errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-m3', confirmLeave: async () => { prompts++; return true; } },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null }),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceConfig.jsx', 'SystemMaintenanceWorkspace.jsx']);
          const { SystemMaintenanceWorkspace } = getMod('SystemMaintenanceWorkspace.jsx');
          const SMC = getMod('SystemMaintenanceControls.jsx').default;
          const origOutcome = SMC.Outcome;
          SMC.Outcome = props => { latestCmd = props.command; return origOutcome(props); };
          const m = sb.mount(R.createElement(SystemMaintenanceWorkspace, {
            tab: 'config', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
            revision: 0, onChanged() {}, onReadSuspendedChange() {},
            recordContexts: { backups: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null }, logs: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null } },
            onRecordContext() {}, children: null,
          }));
          await sb.turns();
          // Edit retention 10 -> 12 and submit while host returns operations_available=false after timeout -> replay stays unlocked!
          hostState = { state: 'ready', restart_required: false, operations_available: false, job_ref: null };
          const retInput = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-backup_retention_count');
          sb.change(retInput(), '12');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, true, 'MAJOR 1: config save timeout enters configUnconfirmed');
          const replayWhileBusyHost = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果');
          assert(replayWhileBusyHost && !replayWhileBusyHost.disabled, 'MAJOR 1: stale operations_available=false does not block unconfirmed config replay');
          // Clicking replay while stale host says operations_available=false dispatches same request_key and refreshes host!
          hostState = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
          sb.click(replayWhileBusyHost);
          await sb.turns();
          assert.equal(cfgSaveKeys.length, 2, 'MAJOR 1: replayConfig runs despite stale operations_available=false');
          assert.equal(cfgSaveKeys[1], cfgSaveKeys[0], 'MAJOR 1: replayConfig reuses original request_key');
          assert.equal(latestCmd.host.operations_available, true, 'MAJOR 1: replayConfig refreshes inspectHost after return');
          // 未决时点「放弃草稿」：不开「放弃当前草稿并刷新？」窗，只由守卫确认一次离开；
          // 读取在途时回执栏与宿主共用同一把刷新锁，重放与「确认结果」都发不出去。
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const discardModal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '放弃当前草稿并刷新？');
          prompts = 0;
          sb.click(btn('放弃草稿'));
          await sb.turns();
          assert(!discardModal(), '未决时点「放弃草稿」不开放弃窗');
          assert.equal(prompts, 1, '未决时点「放弃草稿」只由守卫确认一次');
          assert.equal(latestCmd.configRefreshing, true, 'MAJOR 1: configRefreshLock active during discard refresh');
          assert(btn('重试核对上次结果').disabled, '读取在途时回执栏的重放按钮禁用');
          assert(btn('确认结果').disabled, '读取在途时「确认结果」禁用');
          await latestCmd.replayConfig();
          assert.equal(cfgSaveKeys.length, 2, 'MAJOR 1: replayConfig blocked while config refresh is in flight');
          await latestCmd.acknowledgeOutcome();
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, true, '读取在途时「确认结果」不能放弃未决保存');
          // 重读 503：草稿、原键与重放入口都留着，重放仍用原键。
          cfgDef.rej(Object.assign(new Error('维护锁活跃 503'), { code: 'maintenance_active', status: 503 }));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, true, 'MAJOR 1: GET 503 keeps configUnconfirmed');
          assert.equal(retInput().value, '12', 'MAJOR 1: GET 503 preserves draft');
          const replayBtn = btn('重试核对上次结果');
          assert(replayBtn && !replayBtn.disabled, 'MAJOR 1: GET 503 keeps replay clickable');
          sb.click(replayBtn);
          await sb.turns();
          sameJson(cfgSaveKeys, [cfgSaveKeys[0], cfgSaveKeys[0], cfgSaveKeys[0]], 'GET 503 之后重放仍用原键');
          // 再点「放弃草稿」：守卫再确认一次，读到才放弃原键，并把草稿整份换成新读到的配置。
          sb.click(btn('放弃草稿'));
          await sb.turns();
          assert(!discardModal(), '未决时点「放弃草稿」不开放弃窗');
          assert.equal(prompts, 2, '每次放弃只确认一次');
          cfgDef.res(makeCfg('11', tok('2')));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, false, '重读成功才放弃未决保存');
          assert.equal(retInput().value, '11', '放弃草稿：整份换成新读到的配置');
          // 没有未决时「放弃草稿」仍先开放弃窗，确认后同一刷新，守卫不再弹。
          sb.change(retInput(), '13');
          sb.click(btn('放弃草稿'));
          await sb.turns();
          assert(discardModal() && discardModal().textContent.includes('未保存修改将被丢弃。'), '没有未决时放弃草稿先开放弃窗');
          sb.click(btn('放弃并刷新'));
          await sb.turns();
          assert(!discardModal(), '放弃并刷新后关窗');
          cfgDef.res(makeCfg('10', tok('3')));
          await sb.turns();
          assert.equal(prompts, 2, '没有未决时放弃草稿守卫不弹');
          assert.equal(retInput().value, '10', '放弃窗确认后整份换成新读到的配置');
          // 再次保存超时进入未决。
          sb.change(retInput(), '12');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, true, '再次保存超时进入未决');
          // MAJOR 1 + MINOR 2: while configUnconfirmed && changed, clicking 刷新配置 keeps the draft (no forced discard modal),
          // and returning identical 8 values silently updates base write_token without showing bogus 3-way merge notice!
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新配置'));
          await sb.turns();
          assert(!discardModal(), 'MAJOR 1: configUnconfirmed && changed keeps the draft directly');
          assert.equal(prompts, 3, '保留草稿刷新在未决时同样只确认一次');
          cfgDef.res(makeCfg('10', tok('4')));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, false, 'MAJOR 1: successful keep-draft refresh abandons unconfirmed');
          assert.equal(retInput().value, '12', 'MINOR 2: identical remote values preserve local draft 12');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新配置并合并草稿'), 'MINOR 2: identical remote values do not trigger false 3-way merge');
          const saveBtnAfterSame = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存维护配置');
          assert(saveBtnAfterSame && !saveBtnAfterSame.disabled, 'MINOR 2: identical remote values keep Save enabled with refreshed token');
          // Now edit retention 12 -> 15, then click 刷新配置 (keep-draft refresh) with remote change (auto_backup_enabled='no') -> three-way merge keeps '15'!
          sb.change(retInput(), '15');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新配置'));
          await sb.turns();
          cfgDef.res({ data: { values: { auto_backup_enabled: 'no', backup_retention_count: '10' }, defaulted_fields: [], write_context: { write_token: tok('5') } } });
          await sb.turns();
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新配置并合并草稿'), 'MINOR 2: actual remote diff populates three-way merge');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新配置并合并草稿'));
          await sb.turns();
          assert.equal(retInput().value, '15', 'MINOR 2: three-way merge kept local retention=15 while taking remote auto_backup_enabled=no');
          assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-auto_backup_enabled').checked, false, 'MINOR 2: three-way merge applied remote auto_backup_enabled=no');
          // 草稿与已存配置一致时保存超时进入未决，再点「刷新配置」：同样不开放弃窗，由守卫确认一次，读到才放弃原键并整份替换。
          sb.change(retInput(), '10');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, true, '未改动的配置保存超时同样进入未决');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新配置'));
          await sb.turns();
          assert(!discardModal(), '未决且草稿未改时点「刷新配置」不开放弃窗');
          assert.equal(prompts, 4, '未决且草稿未改时点「刷新配置」只由守卫确认一次');
          cfgDef.res(makeCfg('10', tok('6')));
          await sb.turns();
          assert.equal(latestCmd.configUnconfirmed, false, '读到才放弃未决保存');
          assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-auto_backup_enabled').checked, true, '整份换成新读到的配置');
          m.unmount();
        }

        // 5. MAJOR 4 + MINOR 3 + R3-OD18b Frontend: CalendarRangeDialog with real CalendarContract hex preview_ref,
        //    releases late preview_ref after unmount, clears dead preview on confirmedUncommitted, and releases/replaces lease on unconfirmed abandon.
        {
          let previewDef = null;
          const released = [], replaceRefs = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-api.js': {
              forNamespace: () => ({
                preview: (p, body) => {
                  if (p.endsWith('/range/release')) { released.push(body.input.preview_ref); return Promise.resolve({ ok: true }); }
                  replaceRefs.push(body.replace_preview_ref || null);
                  return new Promise(res => { previewDef = res; });
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cr-m4', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历', op_type_categories: {}, merge_modes: {} },
          };
          const mkRangePrev = pRef => ({
            meta: { source: 'production' }, warnings: [],
            data: {
              preview_ref: pRef, expires_at: '2026-10-12T10:00:00',
              counts: { selected: 2, changed: 2, unchanged: 0 },
              request: { start_date: '2026-10-01', end_date: '2026-10-02', scope: 'all' },
              days: [{ date: '2026-10-01', changed: true, before: {}, after: {} }],
              write_context: { write_token: tok('f'), capabilities: { 'calendar.confirm': true }, blocked_reasons: [] },
            },
          });
          const getMod = sb.load(['shared/contract/kit.js', 'WorkPeriods.js', 'resource-contract.js', 'CalendarContract.js', 'CalendarRangeDialog.jsx']);
          const { CalendarRangeDialog } = getMod('CalendarRangeDialog.jsx');
          let abandonCalls = 0;
          const crM4Frozen = Object.freeze({ requestKey: 'cr-m4' });
          let cmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, error: null, isUnconfirmed: () => Boolean(cmd.unconfirmed), frozen: () => (cmd.unconfirmed ? crM4Frozen : null), reset: () => true, abandon() { abandonCalls++; }, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          m.unmount();
          previewDef(mkRangePrev(tok('a')));
          await sb.turns();
          sameJson(released, [tok('a')], 'MAJOR 4: late preview arriving after unmount is immediately released');

          // MINOR 4: confirmedUncommitted rejection (even with revoked=false, e.g. 422 field error) clears dead preview
          const m2 = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          previewDef(mkRangePrev(tok('b')));
          await sb.turns();
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('确认全部')), 'Preview rendered before rejection');
          cmd = { ...cmd, phase: 'rejected', revoked: false, error: Object.assign(new Error('校验失败'), { confirmedUncommitted: true, status: 422, fields: [{ path: 'note', message: '过长' }] }) };
          m2.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('确认全部')), 'MINOR 4: confirmedUncommitted clears dead preview');
          m2.unmount();

          // MINOR 3: unconfirmed preview passes replace_preview_ref; unconfirmed back/close releases lease before abandon!
          released.length = 0; replaceRefs.length = 0; abandonCalls = 0;
          const crM3Frozen = Object.freeze({ requestKey: 'cr-m3' });
          let unconfCmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, error: null, isUnconfirmed: () => Boolean(unconfCmd.unconfirmed), frozen: () => (unconfCmd.unconfirmed ? crM3Frozen : null), reset: () => true, abandon() { abandonCalls++; unconfCmd = { ...unconfCmd, unconfirmed: false }; }, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m3 = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          previewDef(mkRangePrev(tok('c')));
          await sb.turns();
          unconfCmd = { ...unconfCmd, phase: 'rejected', unconfirmed: true, error: Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) };
          m3.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          assert.equal(replaceRefs.at(-1), tok('c'), 'MINOR 3: unconfirmed re-preview sends replace_preview_ref');
          previewDef(mkRangePrev(tok('d')));
          await sb.turns();
          assert.equal(abandonCalls, 1, 'MINOR 3: successful re-preview abandons old unconfirmed key');
          unconfCmd = { ...unconfCmd, phase: 'rejected', unconfirmed: true, error: Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) };
          m3.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '返回修改范围'));
          await sb.turns();
          sameJson(released, [tok('d')], 'MINOR 3: unconfirmed back releases old lease before abandon');
          assert.equal(abandonCalls, 2);
          m3.unmount();
        }

        // 6. MINOR 3 Frontend: OutsourcingContract sends check_operation_refs & validates checked_operations;
        //    OutsourcingControls syncs knownRows (not_external / missing) and disables preview during picker loading/error while keeping replay.
        {
          const op1 = ref(330), op2 = ref(331), b1 = ref(332), s1 = ref(333);
          const sentQueries = [];
          let targetDef = null, callNo = 0, osPreviewCalls = 0;
          const osPreviewOptions = [];
          const mkRow = (opRef, code) => ({
            operation_ref: opRef, batch_ref: b1, supplier_ref: s1, sequence: 10, label: code, business_code: code,
            piece: null, can_register: true, outsourcing_ref: null, batch: { business_code: 'B1', label: '轴' }, supplier: { label: 'S1' }, issues: [],
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + 'd'.repeat(48),
              preview: async (path, body, options) => { osPreviewCalls++; osPreviewOptions.push(options); return {}; },
              read: (url, wireQuery) => {
                sentQueries.push({ url, query: wireQuery });
                callNo++;
                if (callNo === 1) {
                  return Promise.resolve({
                    ok: true, schema_version: 1, meta: { request_ref: tok('r'), source: 'production', time_basis: 'factory_local', snapshot_ref: tok('1'), as_of: '2026-10-12' }, warnings: [],
                    data: { items: [mkRow(op1, 'OP-10'), mkRow(op2, 'OP-20')], page: { number: 1, size: 10, total: 2, pages: 1 } },
                  });
                }
                return new Promise((res, rej) => { targetDef = { res, rej }; });
              },
            },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'WorkbenchTerms.js': { outcomes: { done: x => x }, op_type_categories: {}, merge_modes: {} },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-m3', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'OutsourcingContract.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          let replayed = 0;
          const osFrozen = Object.freeze({ requestKey: 'outsourcing-' + 'd'.repeat(48) });
          const cmd = { busy: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => osFrozen, saved: null, error: new Error('超时'), rejection: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: () => { replayed++; } };
          const m = sb.mount(R.createElement(Editor, { item: null, command: { ...cmd, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null }, memory: { open: () => '' }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onOpen() {} }));
          await sb.turns();
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.value === 'merged'), 'merged', true);
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-10'), '', true);
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-20'), '', true);
          // Click refresh -> sends check_operation_refs=op1,op2 and disables 预检核对 while loading!
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新可登记工序'));
          await sb.turns();
          assert.equal(sentQueries.at(-1).query.check_operation_refs, op1 + ',' + op2, 'MINOR 3: refresh sends check_operation_refs');
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检核对').disabled, true, 'MINOR 3: preview disabled while TargetPicker is loading');
          // Resolve with checked_operations: op1=not_external, op2=missing
          targetDef.res({
            ok: true, schema_version: 1, meta: { request_ref: tok('r'), source: 'production', time_basis: 'factory_local', snapshot_ref: tok('2'), as_of: '2026-10-12' }, warnings: [],
            data: {
              items: [], page: { number: 1, size: 10, total: 0, pages: 1 },
              checked_operations: [
                { operation_ref: op1, status: 'not_external', item: null, outsourcing_ref: null },
                { operation_ref: op2, status: 'missing', item: null, outsourcing_ref: null },
              ],
            },
          });
          await sb.turns();
          const bar = sb.document.find(n => n.attributes['aria-label'] === '已选择成员');
          assert(bar.textContent.includes('已改为自制'), 'MINOR 3: not_external synced into knownRows');
          assert(bar.textContent.includes('工序已不存在'), 'MINOR 3: missing synced into knownRows');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检核对'));
          await sb.turns();
          assert.equal(osPreviewCalls, 0, 'MINOR 3: not_external/missing blocks sending new preview');
          // When picker errors while unconfirmed=true, new preview is disabled and replay remains enabled!
          m.render(R.createElement(Editor, { item: null, command: cmd, memory: { open: () => '' }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onOpen() {} }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新可登记工序'));
          await sb.turns();
          targetDef.rej(new Error('网络错误'));
          await sb.turns();
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检核对').disabled, true, 'MINOR 3: picker error disables new preview');
          const osReplay = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果');
          assert(osReplay && !osReplay.disabled, 'MINOR 3: replay stays clickable when TargetPicker errors');
          sb.click(osReplay);
          assert.equal(replayed, 1);
          m.unmount();
          // 外协预检与其它域一样把读取的取消信号交给传输层：取消读取时请求一并中止，不再跑完。
          const osSignal = { aborted: false };
          await getMod('OutsourcingContract.js').preview({ reason: '核实' }, osSignal);
          assert.strictEqual(osPreviewOptions.at(-1).signal, osSignal, '外协预检把取消信号交给 T.preview');
        }

        // 7. MAJOR 2 (RunJobPanel + RunJobControls unconfirmed budget/recheck) & MINOR 6 + R3-OD02 (CalibrationAdoptionControls refreshError + no refreshing field)
        {
          let recheckDef = null, acceptCalls = 0, confirmLeaveCalls = 0;
          const sbR = createSandbox({});
          const RR = sbR.ctx.React;
          const mkPreflight = (inRef, secs) => ({
            input_ref: inRef,
            normalized_input: { batch_refs: [ref(401)], start_date: '2026-10-12', end_date: '2026-10-15', material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip', completed_policy: 'keep', time_budget_seconds: secs },
            selected_batch_refs: [ref(401)], chassis_batch_refs: [], effective_batch_refs: [ref(401)],
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(401), batch_id: 'B-401' }], excluded_batches: [], counts: { selected_tasks: 3 }, blockers: [], warnings: [],
          });
          const mkRunPrev = inRef => ({
            input_ref: inRef,
            write_context: { write_token: tok('a'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] },
            warnings: [],
          });
          sbR.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'e'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(RR), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(RR).ErrorBox },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-m2', confirmLeave: async () => { confirmLeaveCalls++; return true; }, clearOwner() {} },
            'PreflightControls.jsx': { Reasons: () => null },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => mkRunPrev(inRef),
              accept: async () => { acceptCalls++; throw Object.assign(new Error('提交超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getModR = sbR.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getModR('RunJobPanel.jsx');
          const mR = sbR.mount(RR.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 10),
            preflightOwner: null,
            onRecheck: (body) => new Promise((res, rej) => { recheckDef = { res, rej, body }; }),
            onNavigate() {},
          }));
          await sbR.turns();
          sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sbR.turns();
          sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产'));
          await sbR.turns();
          assert.equal(acceptCalls, 1);
          const budgetSel = sbR.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间');
          const retryBtn = sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新核对');
          assert(budgetSel && !budgetSel.disabled, 'MAJOR 2: Budget stays interactive when unconfirmed && !busy');
          assert(retryBtn && !retryBtn.disabled, 'MAJOR 2: 重新核对 button shown inside modal when unconfirmed && !busy');
          sbR.click(retryBtn);
          await sbR.turns();
          assert.equal(confirmLeaveCalls, 1, 'MAJOR 2: 重新核对 asks confirmLeave when unconfirmed');
          recheckDef.res({ data: mkPreflight(tok('2'), 10), commit: () => true });
          await sbR.turns();
          assert(!sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果'), 'MAJOR 2: landed recheck abandons unconfirmed key');
          mR.unmount();

          // MINOR 6 + R3-OD02: CalibrationAdoptionControls displays refreshError inside modal & CalibrationAdoptionState omits refreshing
          const sbC = createSandbox({});
          const RC = sbC.ctx.React;
          sbC.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'f'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(RC), { Field: ({ label, children }) => RC.createElement('label', null, label, children) }),
            'CalibrationControls.jsx': { text: String, amount: String, unitHours: String },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-m6', confirmLeave: async () => true },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { outcomes: { stale: '已过期', done: x => x } },
            'CalibrationAdoptionAPI.js': { binding: () => ({}), preview: async () => ({}), adopt: async () => ({}) },
          };
          const getModC = sbC.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'CalibrationAdoptionState.js', 'CalibrationAdoptionControls.jsx']);
          const { useSession: useCalSession } = getModC('CalibrationAdoptionState.js');
          const { Dialog: CalDialog } = getModC('CalibrationAdoptionControls.jsx');
          let calSess = null;
          const calDetail = { suggestion: { template_operation_ref: ref(410), template_snapshot: tok('a'), part_no: 'P1', sequence: 10, operation_label: '车', template_revision: 1, old_unit_hours: 1, suggested_unit_hours: 1.2, sample_count: 3, excluded_count: 0 }, samples: [] };
          function CalHost() {
            calSess = useCalSession({
              selected: ref(410), detail: calDetail, loading: false, stale: false,
              onStageRefresh: async () => { throw new Error('模板列表读取失败'); },
            });
            return RC.createElement(CalDialog, { session: calSess, detail: calDetail, loading: false, stale: false });
          }
          const mC = sbC.mount(RC.createElement(CalHost));
          await sbC.turns();
          assert.equal('refreshing' in calSess, false, 'R3-OD02: CalibrationAdoptionState drops unread refreshing field');
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板'));
          await sbC.turns();
          const calModal = sbC.document.find(n => n.attributes && n.attributes['data-modal'] === '预检并采用模板定额');
          assert(calModal && calModal.textContent.includes('模板列表读取失败'), 'MINOR 6: CalibrationAdoptionControls renders onStageRefresh failure inside modal ErrorBox');
          sbC.change(sbC.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), '校准更新');
          await sbC.turns();
          assert(!calModal.textContent.includes('模板列表读取失败'), 'MINOR 6: editing draft clears refresh error');
          mC.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_r5_closure_shard1_frontend_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. MAJOR 1 + MIN2: RunJobPanel atomic recheckBudget commits confirmationData/timeBudget/preview/abandon only after both onRecheck & preview succeed;
        //    Budget blur/select same value while unconfirmed does not trigger confirmLeave or onRecheck.
        {
          let recheckDef = null, previewShouldFail = false, confirmLeaveCalls = 0;
          const acceptPayloads = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const mkPreflight = (inRef, secs, tasks) => ({
            input_ref: inRef,
            normalized_input: { batch_refs: [ref(501)], start_date: '2026-10-12', end_date: '2026-10-15', material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip', completed_policy: 'keep', time_budget_seconds: secs },
            selected_batch_refs: [ref(501)], chassis_batch_refs: [], effective_batch_refs: [ref(501)],
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(501), batch_id: 'B-501' }], excluded_batches: [], counts: { selected_tasks: tasks }, blockers: [], warnings: [],
          });
          let rjKeySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++rjKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-r5', confirmLeave: async () => { confirmLeaveCalls++; return true; }, clearOwner() {} },
            'PreflightControls.jsx': { Reasons: () => null },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => {
                if (previewShouldFail) throw Object.assign(new Error('预览超时'), { code: 'timeout' });
                return { input_ref: inRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] };
              },
              accept: async (inRef, _wt, key) => {
                acceptPayloads.push({ inRef, key });
                throw Object.assign(new Error('提交超时'), { code: 'timeout', confirmedUncommitted: false });
              },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 17, 3),
            preflightOwner: null,
            onRecheck: body => new Promise((res, rej) => { recheckDef = { res, rej, body }; }),
            onNavigate() {},
          }));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns();
          // Submit -> timeout -> enters unconfirmed with input_ref=tok('1'), 3 tasks, 17s custom budget
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产'));
          await sb.turns();
          assert.equal(acceptPayloads.length, 1);
          assert.equal(acceptPayloads[0].inRef, tok('1'));
          // MIN2: blurring unchanged custom budget '17' while unconfirmed does NOT prompt confirmLeave or call onRecheck!
          const customInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '自定义计算秒数');
          assert(customInput && customInput.value === '17');
          sb.handlers(customInput).onBlur();
          await sb.turns();
          assert.equal(confirmLeaveCalls, 0, 'MIN2: unchanged custom budget blur while unconfirmed must not trigger confirmLeave');
          assert.equal(recheckDef, null, 'MIN2: unchanged custom budget blur while unconfirmed must not trigger onRecheck');
          // MAJOR 1: change budget to 30 -> onRecheck succeeds with 9 tasks & tok('2'), then A.preview fails ->
          // confirmationData MUST stay at 3 tasks (not 9), budget stays 17, and replay still sends tok('1')!
          previewShouldFail = true;
          const budgetSel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间');
          sb.change(budgetSel, '30');
          await sb.turns();
          assert.equal(confirmLeaveCalls, 1);
          recheckDef.res({ data: mkPreflight(tok('2'), 30, 9), commit: () => true });
          await sb.turns();
          assert(sb.document.body.textContent.includes('3 道工序') && !sb.document.body.textContent.includes('9 道工序'), 'MAJOR 1: failed preview must NOT tear confirmationData to new preflight');
          assert(sb.document.body.textContent.includes('17 秒'), 'MAJOR 1: failed preview keeps original timeBudget');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果'));
          await sb.turns();
          assert.equal(acceptPayloads.length, 2);
          assert.equal(acceptPayloads[1].inRef, tok('1'), 'MAJOR 1: replay still targets original input_ref');
          assert.equal(acceptPayloads[1].key, acceptPayloads[0].key);
          m.unmount();
        }

        // 2. MIN1: SystemMaintenanceWorkspace keeps config panel visible & interactive when configUnconfirmed && hostError && !maintenanceRequired.
        {
          let hostFail = false, cfgReads = 0, saveKeys = [];
          const mkCfg = (val, t) => ({ data: { values: { auto_backup_enabled: 'yes', backup_retention_count: val }, defaulted_fields: [], write_context: { write_token: t } } });
          const sb = createSandbox({});
          sb.ctx.crypto = { getRandomValues: v => { v.fill(9); return v; } };
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': {
              actions: { config: '保存八项维护配置' },
              fields: [
                { key: 'auto_backup_enabled', label: '自动备份', group: 'backup', switch: true },
                { key: 'backup_retention_count', label: '保留份数', group: 'backup', unit: '份' },
              ],
              normalize: v => ({ valid: true, values: v, errors: {} }),
              hasChanged: () => false,
              blocked: () => '',
              host: async () => {
                if (hostFail) throw Object.assign(new Error('状态查询失败 503'), { code: 'unavailable', status: 503 });
                return { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
              },
              read: async () => { cfgReads++; return mkCfg('10', tok(String(cfgReads))); },
              command: async (_a, _t, _i, key) => {
                saveKeys.push(key);
                hostFail = true;
                throw Object.assign(new Error('503 服务忙'), { code: 'unavailable', status: 503, confirmedUncommitted: false });
              },
            },
            'SystemRestoreStatus.js': { labels: {}, hostLabels: { ready: '就绪' } },
            'SystemRestorePanel.jsx': () => null,
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: controlsStub(R).ErrorBox, errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-min1', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null }),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceConfig.jsx', 'SystemMaintenanceWorkspace.jsx']);
          const { SystemMaintenanceWorkspace } = getMod('SystemMaintenanceWorkspace.jsx');
          const m = sb.mount(R.createElement(SystemMaintenanceWorkspace, {
            tab: 'config', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
            revision: 0, onChanged() {}, onReadSuspendedChange() {},
            recordContexts: { backups: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null }, logs: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null } },
            onRecordContext() {}, children: null,
          }));
          await sb.turns();
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-backup_retention_count'), '15');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          const cfgRoot = sb.document.find(n => (n.className || n.attributes.class || '').includes('sm-configuration'));
          assert(cfgRoot && cfgRoot.parentNode && !cfgRoot.parentNode.hidden && !cfgRoot.parentNode.attributes.hidden, 'MIN1: config panel stays visible despite hostError while configUnconfirmed');
          // Clicking 刷新最新配置（保留草稿） works even with hostError!
          const keepBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新配置（保留草稿）');
          assert(keepBtn && !keepBtn.disabled, 'MIN1: 刷新最新配置（保留草稿） remains available during hostError');
          sb.click(keepBtn);
          await sb.turns();
          assert.equal(cfgReads, 2, 'MIN1: keep-draft refresh actually executes GET /system/config during hostError');
          m.unmount();
        }

        // 3. MIN10: ProcessAPI.listPage, BatchAPI.listPage, and SystemMaintenanceRecords clamp page > 1 without snapshot_ref via page 1 first.
        {
          const procCalls = [], batchCalls = [], sysCalls = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-api.js': {
              forNamespace: ns => ({
                query: async (_path, scope) => {
                  procCalls.push({ ...scope });
                  const page = scope.page, size = scope.size;
                  return { meta: { source: 'production', snapshot_ref: tok('p') }, data: { entities: [], page: { number: page, size, total: 30, pages: 2 }, metrics: { counts: {} } }, warnings: [] };
                },
                preview: async (_path, scope) => {
                  batchCalls.push({ ...scope });
                  return { meta: { source: 'production', snapshot_ref: tok('b') }, data: { entities: [], page: { number: scope.page, size: scope.size, total: 25, pages: 2 } }, warnings: [] };
                },
              }),
            },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { batch_priorities: {}, ready_statuses: {}, batch_statuses: {}, data_as_of: String },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null, Pager: () => null }),
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'SystemRestoreStatus.js': { labels: {} },
            'SystemMaintenanceControls.jsx': { Button: controlsStub(R).Button, ErrorBox: controlsStub(R).ErrorBox, Confirm: () => null },
            'SystemMaintenanceAPI.js': {
              read: async (_kind, input) => {
                sysCalls.push({ ...input });
                if (input.page > 1 && !input.snapshot_ref) throw Object.assign(new Error('400 翻页位置已失效'), { status: 400 });
                return { meta: { as_of: '2026-10-12', snapshot_ref: tok('s') }, data: { rows: [], sources: [], page: { number: input.page, size: input.page_size, total: 5, pages: 1 }, capabilities: { blocked_reason: '' }, create_context: { write_token: tok('w') } } };
              },
              blocked: () => '',
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/query.js', 'ProcessContract.js', 'ProcessAPI.js', 'BatchContract.js', 'BatchAPI.js', 'SystemMaintenanceRecords.jsx']);
          const { APSProcessAPI } = getMod('ProcessAPI.js');
          const { APSBatchAPI } = getMod('BatchAPI.js');
          const { SystemMaintenanceRecords } = getMod('SystemMaintenanceRecords.jsx');
          const procRes = await APSProcessAPI.listPage('part', { query: '', page: 5, size: 20, sort: [], column_filters: {} });
          assert.equal(procRes.data.page.number, 2, 'MIN10: ProcessAPI.listPage clamps page 5 to page 2');
          assert.deepEqual(procCalls.map(c => [c.page, c.snapshot_ref || null]), [[1, null], [2, tok('p')]]);
          const batchRes = await APSBatchAPI.listPage({ query: '', page: 4, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} });
          assert.equal(batchRes.data.page.number, 2, 'MIN10: BatchAPI.listPage clamps page 4 to page 2');
          assert.deepEqual(batchCalls.map(c => [c.page, c.snapshot_ref || null]), [[1, null], [2, tok('b')]]);
          const mSys = sb.mount(R.createElement(SystemMaintenanceRecords, {
            kind: 'backups', pageSize: 10, onPageSize() {}, revision: 0,
            command: { locked: false, lockedReason: '', unconfirmedFile: null, ledger: getMod('shared/session/write-basis.js').createBasisLedger(), clearOutcome() {} },
            active: true,
            initialContext: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 3, selection: null },
            onReadContext() {},
          }));
          await sb.turns();
          assert.deepEqual(sysCalls.map(c => [c.page, c.snapshot_ref]), [[1, '']], 'MIN10: SystemMaintenanceRecords reads page 1 first and stops at clamped page 1 without 400');
          mSys.unmount();
        }

        // 4. OD-12: ProcessCollectionActions openCreated passes initialDetail to ProcessDetail so detail is fetched only once.
        {
          const partRef = ref(520);
          let detailCalls = 0;
          const partDetail = {
            meta: { source: 'production', snapshot_ref: tok('p') }, warnings: [],
            data: {
              ref: partRef, business_code: 'P-520', label: '新建轴',
              fields: { route_raw: '', route_parsed: 'no', remark: '' },
              relationships: { batch_count: 0, operation_count: 0 },
              workflow: { stage: 'route', ready: false, route: { state: 'missing', confirmed_at: null }, source: { state: 'locked', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
              operations: [], external_groups: [], issues: [],
              write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '2'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Issues: () => null }),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ProcessControls.jsx': () => null,
            'WorkbenchGuards.js': { useDirtyGuard: () => 'pd-od12', confirmLeave: async () => true },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessActionPreview.jsx': () => null,
            'ProcessSourceEditor.jsx': () => null,
            'ProcessHoursEditor.jsx': () => null,
            'ProcessRouteEntry.jsx': () => null,
            'ProcessFileActions.jsx': () => null,
            'ProcessStageEditor.jsx': { location: () => ({}), usePage: () => ({ rows: [], page: { number: 1 } }), useFocus() {}, Search: () => null, Pager: () => null, Confirmation: () => null, Groups: () => null, value: String },
            'ProcessAPI.js': {
              detail: async () => { detailCalls++; return partDetail; },
              command: async () => ({ result: 'committed', receipt_ref: tok('r'), data: { entity_ref: partRef, business_code: 'P-520' } }),
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'ProcessContract.js', 'ProcessActionContract.js', 'ProcessCollectionActions.jsx', 'ProcessDetail.jsx']);
          const { useCommand: useProcCmd } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessCollectionActions } = getMod('ProcessCollectionActions.jsx');
          const { ProcessDetail } = getMod('ProcessDetail.jsx');
          let openedPayload = null;
          const createList = { meta: { source: 'production', snapshot_ref: tok('s') }, data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
          const req = { mode: 'create', refs: [], scope: {}, snapshot_ref: tok('s'), page_size: 20 };
          function PcaCreateHost() {
            const command = useProcCmd(sb.ctx.__wbStubs['ProcessAPI.js']);
            const basis = useWriteBasis(command.ledger, createList);
            return R.createElement(ProcessCollectionActions, {
              request: req, command, basis,
              onClose() {}, onCommitted() {},
              onOpen: (r, initialDetail) => { openedPayload = { r, initialDetail }; },
            });
          }
          const m = sb.mount(R.createElement(PcaCreateHost));
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '图号'), 'P-520');
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '零件名称'), '新建轴');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开工艺详情'));
          await sb.turns();
          assert.equal(detailCalls, 1, 'OD-12: openCreated fetches detail once');
          assert(openedPayload && openedPayload.r === partRef && openedPayload.initialDetail === partDetail);
          m.unmount();
          const m2 = sb.mount(R.createElement(ProcessDetail, { partRef, initialDetail: openedPayload.initialDetail, onClose() {}, onCommitted() {} }));
          await sb.turns();
          assert.equal(detailCalls, 1, 'OD-12: ProcessDetail consumes initialDetail without a duplicate second detail request');
          m2.unmount();
        }

        // 5. MIN4: ResourceWorkspace cross-category save waits for current view list reload (together with the capacity-chain counts) and reports error if it fails.
        {
          const mRef = ref(530), oRef = ref(531);
          let failMachineReload = false, machineReads = 0, summaryReloads = 0, lastFormProps = null, lastDetailProps = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const mkTableStub = () => {
            const fn = ({ onOpen }) => R.createElement('button', { onClick: () => onOpen(mRef) }, 'open-machine');
            fn.Pager = () => null;
            return fn;
          };
          const FormsStub = props => { lastFormProps = props; return null; };
          FormsStub.Detail = props => { lastDetailProps = props; return null; };
          FormsStub.Feedback = () => null;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '3'.repeat(48) },
            'resource-contract.js': {
              nodes: { machine: { kind: 'machine', label: '设备', chain: 'internal' }, operator: { kind: 'operator', label: '人员', chain: 'internal' } },
              statuses: { machine: [['active', '启用']], operator: [['active', '启用']] },
              own: (o, k) => Object.prototype.hasOwnProperty.call(o, k),
              blocked: () => '',
              fieldErrors: () => [],
              stale: () => false,
            },
            'resource-api.js': {
              forNamespace: () => ({
                listPage: async kind => {
                  if (kind === 'machine') {
                    machineReads++;
                    if (failMachineReload) throw new Error('当前设备列表刷新超时');
                    return { meta: { snapshot_ref: tok('m') }, warnings: [], data: { entities: [{ ref: mRef }], page: { number: 1, size: 20, total: 1 }, create_context: {} } };
                  }
                  return { meta: { snapshot_ref: tok('o') }, warnings: [], data: { entities: [{ ref: oRef }], page: { number: 1, size: 20, total: 1 }, create_context: {} } };
                },
                detail: async (kind, id) => ({ meta: { snapshot_ref: tok('d') }, data: { ref: id, kind, fields: {}, write_context: { write_token: tok('w') } } }),
                command: async (_k, _a, id) => ({ result: 'committed', receipt_ref: tok('r'), data: { entity_ref: id } }),
              }),
              useCounts: () => ({ summary: { reloadAndWait: async () => { summaryReloads++; } } }),
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Issues: () => null }),
            'ResourceForms.jsx': FormsStub,
            'ResourceTables.jsx': mkTableStub(),
            'ResourceTableFilterModel.js': { rules: f => f },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'ResourceMetrics.jsx': () => null,
            'OperatorMachinePermissions.jsx': () => null,
            'MachineDowntimePanel.jsx': () => null,
            'OperatorCalendarPanel.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'ResourceWorkspace.jsx']);
          const { ResourceWorkspace } = getMod('ResourceWorkspace.jsx');
          const host = { attachedFiles: () => [], supports: () => false };
          const m = sb.mount(R.createElement(ResourceWorkspace, {
            host, initialNode: 'machine', admittedTarget: { context: null }, onNavigate() {},
          }));
          await sb.turns();
          assert.equal(machineReads, 1);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'open-machine'));
          await sb.turns();
          lastDetailProps.onRelated('operator', oRef);
          await sb.turns();
          lastDetailProps.onEdit();
          await sb.turns();
          failMachineReload = true;
          await lastFormProps.command.submit('operator', 'update', oRef, { write_token: tok('w') }, { label: '新名字' });
          await sb.turns();
          assert.equal(machineReads, 2, 'MIN4: cross-category save awaited current machine list reload');
          assert.equal(summaryReloads, 1, 'MIN4: the same write-after-read also rereads the capacity-chain counts');
          assert.equal(lastFormProps.settlement.done, false, 'MIN4: failed current list reload must NOT settle the save');
          assert(lastFormProps.settlement.error && lastFormProps.settlement.error.message.includes('当前设备列表刷新超时'), 'MIN4: exposes current list reload error');
          m.unmount();
        }

        // 6. MIN5: DashboardWorkspace separates candidateBatch from analysisBatch so candidate-only batch never leaks into official analysis.
        {
          const officialBatch = ref(540), candidateOnlyBatch = ref(541);
          let candProps = null, analysisProps = null, lastSnapshot = null;
          const seenChecks = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'DashboardContract.js': {
              categories: { all: '全部', delivery: '交期', candidate: '候选' },
              scope: q => ({ category: 'delivery', status: 'open', page: 1, size: 20, ...q }),
              equal: (a, b) => JSON.stringify(a) === JSON.stringify(b),
              check: () => {},
              list: async (_q, _s, _sel, _ex, checkBatch) => {
                seenChecks.push(checkBatch || null);
                return {
                  meta: { snapshot_ref: tok('d') },
                  data: {
                    as_of: '2026-10-12T10:00:00',
                    plan: { plan_ref: ref(542), kind: 'official', is_current_official: true, version: 1, display_name: '正式 v1' },
                    categories: { delivery: {}, candidate: {} },
                    items: [], page: { number: 1, size: 20, total: 0 },
                    analysis: { issues: [], plan: { plan_ref: ref(542), kind: 'official', is_current_official: true, version: 1, display_name: '正式 v1' } },
                    candidate_catalog: { state: 'available', runs: [], issues: [] },
                  },
                };
              },
              detail: async () => ({ data: { item: null } }),
            },
            'DashboardSession.js': {
              tabs: { items: '处置清单', analysis: '影响分析', compare: '候选比较', records: '处置历史' },
              context: b => ({ q: { category: 'delivery', status: 'open', page: 1, size: 20 }, tab: b.tab || 'compare', selected: null, historyPage: 1 }),
              useCommand: () => ({ busy: false, saved: null, ledger: getMod('shared/session/write-basis.js').useBasisLedger(), clearRejection() {}, finish: () => false }),
            },
            'DashboardPanels.jsx': { Overview: () => null, Rail: () => null, CategoryState: () => null, Gaps: () => null, Filters: () => null, List: () => null, Pager: () => null, Detail: () => null, Candidates: () => null, NavigationConfirmation: () => null },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null }),
            'WorkbenchPageContext.jsx': { useSnapshot: (v, ok) => { if (ok) lastSnapshot = v; } },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchTerms.js': { delivery_coverage: String },
            'DashboardAnalysisPanels.jsx': { Workspace: props => { analysisProps = props; return null; } },
            'DashboardCandidates.jsx': props => { candProps = props; return null; },
            'DashboardHistory.jsx': () => null,
            'DashboardHandling.jsx': () => null,
            'DashboardCandidateComparisonAPI.js': { context: v => v || {} },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'DashboardWorkspace.jsx']);
          const { WorkbenchDashboardWorkspace } = getMod('DashboardWorkspace.jsx');
          const m = sb.mount(R.createElement(WorkbenchDashboardWorkspace, {
            initialContext: { scope: { category: 'delivery', status: 'open' }, tab: 'compare', analysis_batch_ref: officialBatch },
            onNavigate() {},
          }));
          await sb.turns();
          assert(candProps, 'MIN5: DashboardCandidates mounted');
          assert.equal(candProps.selectedBatch, null, 'MIN5: candidateBatch starts null independently of analysisBatch');
          assert.equal(candProps.issueBatchRef, officialBatch, 'MIN5: issueBatchRef falls back to officialAnalysisBatch before candidateBatch is picked');
          sb.ctx.ReactDOM.flushSync(() => candProps.onSelectBatch(candidateOnlyBatch));
          await sb.turns();
          assert.equal(candProps.selectedBatch, candidateOnlyBatch, 'MIN5: candidateBatch updated in compare tab');
          assert.equal(candProps.issueBatchRef, candidateOnlyBatch);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-analysis'));
          await sb.turns();
          assert(analysisProps && analysisProps.selected === officialBatch, 'MIN5: official analysis keeps officialBatch and never receives candidateOnlyBatch');
          assert.equal(lastSnapshot.analysis_batch_ref, officialBatch, 'MIN5: snapshot preserves officialBatch without candidateOnlyBatch');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新值班台'));
          await sb.turns();
          assert.equal(seenChecks.at(-1), officialBatch, 'MIN5: refresh check_batch_ref only checks officialBatch');
          m.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_r6_closure_shard1_frontend_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. R5-MAJ1: real parent-child <PreflightWorkspace> + <RunJobPanel> atomic commit.
        //    17s -> 30s preflight 200, /runs/preview 500 -> close modal -> re-click 核对并开始排产
        //    MUST still send original 17s input_ref (not leaked 30s input_ref).
        {
          const batchRef = ref(601);
          const baseInput = {
            batch_refs: [batchRef], start_date: '2026-10-12', end_date: '2026-10-15',
            material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip',
            completed_policy: 'keep', hold_window: null,
          };
          const mkPrefResp = (inRef, secs, tasks) => ({
            meta: { source: 'production', snapshot_ref: tok('s') },
            data: {
              input_ref: inRef,
              normalized_input: { ...baseInput, time_budget_seconds: secs },
              selected_batch_refs: [batchRef], chassis_batch_refs: [], effective_batch_refs: [batchRef],
              effective_config: { hold_window_source: 'default', hold_window: null },
              run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
              included_batches: [{ batch_ref: batchRef, batch_id: 'B-601' }],
              excluded_batches: [],
              no_route_batches: [], unready_batches: [], tasks: [], blockers: [], warnings: [],
              counts: { selected_batches: 1, selected_tasks: tasks, ready_tasks: tasks, auto_assign_required: 0, skipped_tasks: 0, blocked_tasks: 0, protected_tasks: 0, eligible_tasks: tasks, no_route_batches: 0, unready_batches: 0, missing_resource_tasks: 0, actual_fact_tasks: 0, held_tasks: 0, hold_window_tasks: 0 },
            },
          });
          let preflightSeq = 0, fail30Preview = true;
          const previewRefs = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          let rjKeySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++rjKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox, WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-r6-maj1', confirmLeave: async () => true, clearOwner() {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'PreflightContract.js': {
              initialState: v => ({ value: { ...baseInput, ...(v || {}) }, bounds: { min: '2026-10-12T00:00:00', max: '2026-10-16T00:00:00' } }),
              admitDraft: v => ({ input: { ...baseInput, ...v }, bounds: { min: '2026-10-12T00:00:00', max: '2026-10-16T00:00:00' }, error: null, holdProblem: '' }),
            },
            'PreflightAPI.js': {
              preferences: async () => ({ data: { input: baseInput, chassis_batch_refs: [] } }),
              savePreferences: async v => v,
              replayPreferences: async () => baseInput,
              preflight: async inp => {
                preflightSeq++;
                const secs = inp.time_budget_seconds || 17;
                return mkPrefResp(secs === 17 ? tok('1') : tok(String(preflightSeq)), secs, secs === 17 ? 3 : 9);
              },
            },
            'PreflightControls.jsx': {
              Button: controlsStub(R).Button, ErrorBox: controlsStub(R).ErrorBox,
              Rules: () => null, Metrics: () => null, Reasons: () => null, HoldSummary: () => null,
            },
            'PreflightBatchPicker.jsx': () => null,
            'BatchSplitPanel.jsx': () => null,
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => {
                previewRefs.push(inRef);
                if (fail30Preview && inRef !== tok('1')) {
                  throw Object.assign(new Error('预览服务失败'), { status: 500, code: 'storage_failure' });
                }
                return { input_ref: inRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] };
              },
              accept: async () => ({ ok: true, result: 'accepted', run_ref: ref(602), receipt_ref: tok('r'), replayed: false }),
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx', 'PreflightWorkspace.jsx']);
          const { PreflightWorkspace } = getMod('PreflightWorkspace.jsx');
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(PreflightWorkspace, {
            initialContext: {}, onNavigate() {},
            renderRunPanel: (data, opts) => R.createElement(RunJobPanel, { preflight: data, preflightOwner: opts.confirmationOwner, onRecheck: opts.onRecheck, onNavigate() {} }),
          }));
          await sb.turns(4);
          assert.deepEqual(previewRefs, [], '进页只跑只读预检，不自动调 /runs/preview');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(4);
          assert.deepEqual(previewRefs, [tok('1')], 'R5-MAJ1: initial 17s preflight opens confirmation via /runs/preview');
          // Switch budget to 30s -> preflight succeeds with tok('2'), /runs/preview fails 500
          const budgetSel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间');
          sb.change(budgetSel, '30');
          await sb.turns(4);
          assert.deepEqual(previewRefs, [tok('1'), tok('2')], 'R5-MAJ1: 30s preflight reached /runs/preview and failed');
          assert(sb.document.body.textContent.includes('3 道工序') && !sb.document.body.textContent.includes('9 道工序'),
            'R5-MAJ1: failed preview keeps modal on original 17s data');
          // Close confirmation modal, then click 核对并开始排产 -> MUST still send tok('1'), NOT leaked tok('2')!
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(4);
          assert.deepEqual(previewRefs, [tok('1'), tok('2'), tok('1')],
            'R6-MIN06: reopening after failed 30s preview MUST use original 17s input_ref, never leaked 30s input_ref');
          // Positive path: now allow 30s preview to succeed -> parent & child commit atomically -> preview sequence is [1, 2, 1, 3]
          fail30Preview = false;
          const budgetSel2 = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间');
          sb.change(budgetSel2, '30');
          await sb.turns(4);
          assert.deepEqual(previewRefs, [tok('1'), tok('2'), tok('1'), tok('3')],
            'R6-MIN06: successful 30s preflight + preview commits tok(3) with exact request sequence [1, 2, 1, 3]');
          assert(sb.document.body.textContent.includes('9 道工序'), 'R5-MAJ1: committed modal shows 9 tasks');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(4);
          assert.deepEqual(previewRefs, [tok('1'), tok('2'), tok('1'), tok('3'), tok('3')],
            'R6-MIN06: reopening after atomic commit uses newly committed 30s input_ref');
          m.unmount();
        }

        // 1b. A5: Confirmation derives currentPage = Math.min(page, pages) so shrinking effective_batch_refs
        //     from 21 to 20 after budget recheck on page 2 automatically renders 1..20 instead of an empty list.
        {
          const allRefs = Array.from({ length: 21 }, (_, idx) => ref(700 + idx));
          const allBatches = allRefs.map((batch_ref, idx) => ({ batch_ref, batch_id: 'B-' + String(idx + 1).padStart(2, '0') }));
          const mkPreflight = (inRef, secs, count) => {
            const refs = allRefs.slice(0, count);
            return {
              input_ref: inRef,
              normalized_input: { batch_refs: refs, start_date: '2026-10-12', end_date: '2026-10-15', material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip', completed_policy: 'keep', time_budget_seconds: secs },
              selected_batch_refs: refs, chassis_batch_refs: [], effective_batch_refs: refs,
              effective_config: { hold_window_source: 'default', hold_window: null },
              run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
              included_batches: allBatches.slice(0, count), excluded_batches: [], counts: { selected_tasks: count }, blockers: [], warnings: [],
            };
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          let rjKeySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++rjKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Pager: ({ page, pages, label, onPage }) => R.createElement('div', { 'data-confirm-pager': `${page}/${pages}` },
                R.createElement('button', { type: 'button', onClick: () => onPage(Math.min(pages, page + 1)) }, label + '下一页'),
              ),
            }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-a5', confirmLeave: async () => true, clearOwner() {} },
            'PreflightControls.jsx': { Reasons: () => null },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => ({ input_ref: inRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] }),
              accept: async () => ({ ok: true, result: 'accepted', run_ref: ref(799), receipt_ref: tok('r'), replayed: false }),
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 10, 21),
            preflightOwner: null,
            onRecheck: async () => ({ data: mkPreflight(tok('2'), 30, 20), commit: () => true }),
            onNavigate() {},
          }));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '批次下一页'));
          await sb.turns(2);
          let ol = sb.document.find(n => n.tagName === 'OL' && n.className === 'rj-confirm-batches');
          assert(ol && ol.attributes.start === '21' && ol.childNodes.length === 1 && ol.childNodes[0].textContent === 'B-21',
            'A5: page 2 initially renders 21st batch');
          sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间'), '30');
          await sb.turns(4);
          ol = sb.document.find(n => n.tagName === 'OL' && n.className === 'rj-confirm-batches');
          assert(ol && ol.attributes.start === '1' && ol.childNodes.length === 20,
            'A5: after recheck shrinks effective_batch_refs to 20, Confirmation renders page 1 (start=1, 20 items) without empty list');
          assert.equal(ol.childNodes[0].textContent, 'B-01');
          assert.equal(ol.childNodes[19].textContent, 'B-20');
          m.unmount();
        }

        // 2. R5-MIN01: RunJobControls Budget Enter + immediate blur while confirmLeave is pending
        //    must NOT fire duplicate commit / confirmLeave / drop intentSeq.
        {
          let resolveConfirm = null, confirmLeaveCalls = 0, recheckCalls = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const mkPreflight = (inRef, secs) => ({
            input_ref: inRef,
            normalized_input: { batch_refs: [ref(610)], start_date: '2026-10-12', end_date: '2026-10-15', material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip', completed_policy: 'keep', time_budget_seconds: secs },
            selected_batch_refs: [ref(610)], chassis_batch_refs: [], effective_batch_refs: [ref(610)],
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(610), batch_id: 'B-610' }], excluded_batches: [], counts: { selected_tasks: 2 }, blockers: [], warnings: [],
          });
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '2'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox },
            'WorkbenchGuards.js': {
              useDirtyGuard: () => 'rj-r6-min01',
              confirmLeave: () => new Promise(res => { confirmLeaveCalls++; resolveConfirm = res; }),
              clearOwner() {},
            },
            'PreflightControls.jsx': { Reasons: () => null },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => ({ input_ref: inRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] }),
              accept: async () => { throw Object.assign(new Error('提交超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 17), preflightOwner: null,
            onRecheck: async body => { recheckCalls++; return { data: mkPreflight(tok('2'), body.time_budget_seconds), commit: () => true }; },
            onNavigate() {},
          }));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns();
          // Enter unconfirmed state
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产'));
          await sb.turns();
          const inputEl = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '自定义计算秒数');
          sb.change(inputEl, '27');
          await sb.turns();
          // Fire Enter followed immediately by onBlur (simulating focus moving to confirmLeave modal)
          sb.ctx.ReactDOM.flushSync(() => {
            sb.handlers(inputEl).onKeyDown({ key: 'Enter', preventDefault() {} });
            sb.handlers(inputEl).onBlur();
          });
          await sb.turns();
          assert.equal(confirmLeaveCalls, 1, 'R5-MIN01: Enter + immediate blur invokes confirmLeave only ONCE');
          assert.equal(recheckCalls, 0);
          resolveConfirm(true);
          await sb.turns(4);
          assert.equal(recheckCalls, 1, 'R5-MIN01: single in-flight commit proceeds to onRecheck and settles cleanly');
          assert(sb.document.body.textContent.includes('27 秒'), 'R5-MIN01: committed budget updates to 27s');
          m.unmount();
        }

        // 3. R5-MIN02: RunAdoptionAction, TrialAdoptionState & CalibrationAdoptionState keep the unconfirmed adoption
        //    when re-inspect fails, and abandon it only when re-inspect succeeds (no consent step any more).
        {
          // (a) RunAdoptionAction
          let previewFail = true, adoptFail = true, confirmCalls = 0;
          const sbA = createSandbox({});
          const RA = sbA.ctx.React;
          const mkRunPrev = tokChar => ({
            candidate_ref: ref(620), run_ref: ref(621), candidate_label: '候选 A',
            effect_scope: 'official_plan', generated_at: '2026-10-12T08:00:00',
            validation: { can_adopt: true, issues: [] },
            write_context: { write_token: tok(tokChar), capabilities: { 'scheduling.adopt': true }, blocked_reasons: [] },
          });
          sbA.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '3'.repeat(48) },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'ra-min02', confirmLeave: async () => { confirmCalls++; return true; }, clearOwner() {} },
            'RunAdoptionAPI.js': {
              preview: async () => { if (previewFail) throw new Error('重检网络超时'); return mkRunPrev('b'); },
              adopt: async () => { if (adoptFail) throw Object.assign(new Error('采用超时'), { code: 'timeout', confirmedUncommitted: false }); return { data: { plan_ref: ref(622) } }; },
            },
            'RunAdoptionControls.jsx': {
              Button: controlsStub(RA).Button,
              Dialog: ({ onChange, onPreview, onConfirm, unconfirmed }) => RA.createElement('div', { 'data-unconfirmed': String(unconfirmed) },
                RA.createElement('button', { onClick: () => onChange({ reason: '确认采用', declared_operator: '李工' }) }, '填草稿'),
                RA.createElement('button', { onClick: onPreview }, '重新预检'),
                RA.createElement('button', { onClick: onConfirm }, '确认采用'),
              ),
            },
          };
          const getModA = sbA.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunAdoptionAction.jsx']);
          const { RunAdoptionAction } = getModA('RunAdoptionAction.jsx');
          const mA = sbA.mount(RA.createElement(RunAdoptionAction, {
            candidateRef: ref(620),
            candidateDisplay: { candidate_ref: ref(620), label: '候选 A' },
            candidateCatalog: [{ candidate_ref: ref(620), label: '候选 A' }],
            onNavigate() {},
          }));
          await sbA.turns();
          // Open adoption dialog & initial preview succeeds
          previewFail = false;
          sbA.click(sbA.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用前核对'));
          await sbA.turns();
          sbA.click(sbA.document.find(n => n.textContent === '填草稿'));
          sbA.click(sbA.document.find(n => n.textContent === '确认采用'));
          await sbA.turns();
          const boxA = () => sbA.document.find(n => n.attributes && 'data-unconfirmed' in n.attributes);
          assert.equal(boxA().attributes['data-unconfirmed'], 'true');
          // Re-inspect while unconfirmed -> preview fails -> the unconfirmed adoption MUST remain!
          previewFail = true;
          sbA.click(sbA.document.find(n => n.textContent === '重新预检'));
          await sbA.turns();
          assert.equal(confirmCalls, 1);
          assert.equal(boxA().attributes['data-unconfirmed'], 'true', 'R5-MIN02(Run): failed re-inspect keeps unconfirmed');
          // Re-inspect succeeds -> abandon()!
          previewFail = false;
          sbA.click(sbA.document.find(n => n.textContent === '重新预检'));
          await sbA.turns();
          assert.equal(boxA().attributes['data-unconfirmed'], 'false', 'R5-MIN02(Run): successful re-inspect abandons unconfirmed');
          mA.unmount();

          // (b) TrialAdoptionState
          let trialPreviewFail = false, trialSess = null;
          const sbT = createSandbox({});
          const RT = sbT.ctx.React;
          sbT.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '4'.repeat(48) },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'ta-min02', confirmLeave: async () => true, clearOwner() {} },
            'TrialAdoptionAPI.js': {
              source: d => d,
              sameScenario: () => true,
              preview: async () => { if (trialPreviewFail) throw new Error('试算重检失败'); return { validation: { can_adopt: true }, write_context: { write_token: tok('t'), capabilities: { 'trial.adopt': true } } }; },
              adopt: async () => { throw Object.assign(new Error('试算采用超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getModT = sbT.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'TrialAdoptionState.js']);
          const { useSession: useTrialSession } = getModT('TrialAdoptionState.js');
          function TrialHost() { trialSess = useTrialSession({ data: { scenario_ref: ref(626) }, disabled: false, onAdopted() {} }); return null; }
          const mT = sbT.mount(RT.createElement(TrialHost));
          await sbT.turns();
          await trialSess.inspect(); await sbT.turns();
          sbT.ctx.ReactDOM.flushSync(() => trialSess.change({ reason: '采用试算', declared_operator: '李工' }));
          await sbT.turns();
          await trialSess.submit(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, true);
          trialPreviewFail = true;
          await trialSess.inspect(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, true, 'R5-MIN02(Trial): failed re-inspect keeps unconfirmed');
          trialPreviewFail = false;
          await trialSess.inspect(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, false, 'R5-MIN02(Trial): successful re-inspect abandons unconfirmed');
          mT.unmount();

          // (c) CalibrationAdoptionState
          let calPreviewFail = false, calSess = null;
          const sbC = createSandbox({});
          const RC = sbC.ctx.React;
          const calDetail = { suggestion: { template_operation_ref: ref(627), template_snapshot: tok('a'), part_no: 'P1', sequence: 10, operation_label: '车', template_revision: 1, old_unit_hours: 1, suggested_unit_hours: 1.2, sample_count: 3, excluded_count: 0 }, samples: [] };
          sbC.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '5'.repeat(48) },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'ca-min02', confirmLeave: async () => true, clearOwner() {} },
            'CalibrationAdoptionAPI.js': {
              binding: () => ({ id: 'b1' }),
              preview: async () => { if (calPreviewFail) throw new Error('定额重检失败'); return { suggestion: calDetail.suggestion, validation: { can_adopt: true }, write_context: { write_token: tok('c'), capabilities: { 'calibration.adopt': true } } }; },
              adopt: async () => { throw Object.assign(new Error('定额采用超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getModC = sbC.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'CalibrationAdoptionState.js']);
          const { useSession: useCalSession } = getModC('CalibrationAdoptionState.js');
          function CalHost() {
            calSess = useCalSession({
              selected: ref(627), detail: calDetail, loading: false, stale: false,
              onStageRefresh: async () => ({ inScope: true, commit: () => true }),
            });
            return null;
          }
          const mC = sbC.mount(RC.createElement(CalHost));
          await sbC.turns();
          sbC.ctx.ReactDOM.flushSync(() => calSess.change({ reason: '定额校准', declared_operator: '李工' }));
          await sbC.turns();
          await calSess.inspect(); await sbC.turns();
          await calSess.submit(); await sbC.turns();
          assert.equal(calSess.unconfirmed, true);
          calPreviewFail = true;
          await calSess.inspect(); await sbC.turns();
          assert.equal(calSess.unconfirmed, true, 'R5-MIN02(Cal): failed re-inspect keeps unconfirmed');
          calPreviewFail = false;
          await calSess.inspect(); await sbC.turns();
          assert.equal(calSess.unconfirmed, false, 'R5-MIN02(Cal): successful re-inspect abandons unconfirmed');
          mC.unmount();
        }

        // 4. R5-MIN03: DashboardHandling outOfScope locks all inputs/selects/textareas and allows direct close without confirmLeave.
        {
          const itemRef = ref(630);
          let leaveCalls = 0, closed = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'DashboardContract.js': {
              fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
              labels: { owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明' },
              statuses: { new: '待分析', following: '跟进中', awaiting_verification: '待验证', closed: '已关闭' },
              scope: q => q, check() {},
              list: async () => ({ meta: { snapshot_ref: tok('s') }, data: { checked_item: { item_ref: itemRef, in_scope: false } } }),
              detail: async () => assert.fail('outOfScope must not call detail'),
            },
            'DashboardPanels.jsx': { Risk: () => null, Status: () => null, Facts: () => null },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/write-basis.js', 'DashboardHandling.jsx']);
          const WorkbenchGuards = getMod('WorkbenchGuards.js').default;
          const { DashboardHandling } = getMod('DashboardHandling.jsx');
          const WB = getMod('shared/session/write-basis.js');
          const unsubDH = WorkbenchGuards.subscribe(prompt => {
            if (prompt) { leaveCalls++; WorkbenchGuards.resolvePrompt(prompt.id, true); }
          });
          const outRead = { data: { item: {
            item_ref: itemRef, subject: '超期风险', risk: {},
            handling: { status: 'new', owner: '张三', deadline: '2026-10-20', action: '加急', remark: '说明', completed_at: '', completion_evidence: '', evidence_reference_text: '' },
            allowed_transitions: ['new', 'following'],
            transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
            write_context: { write_token: tok('a'), capabilities: { transition: true, reopen: false } },
          } } };
          const outCmd = { busy: false, saved: null, error: null, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, ledger: WB.createBasisLedger(), clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: async () => {}, submit: async () => {} };
          const OutHost = () => R.createElement(DashboardHandling, {
            basis: WB.useWriteBasis(outCmd.ledger, outRead), scope: { category: 'all' }, command: outCmd, onClose() { closed++; }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
          });
          const m = sb.mount(R.createElement(OutHost));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
          await sb.turns();
          const fields = sb.document.findAll(n => ['INPUT', 'SELECT', 'TEXTAREA'].includes(n.tagName));
          assert(fields.length > 0 && fields.every(n => n.disabled === true), 'R5-MIN03: DashboardHandling outOfScope disables all inputs/selects/textareas');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'));
          await sb.turns();
          assert.equal(leaveCalls, 0, 'R5-MIN03: outOfScope close does not prompt confirmLeave');
          assert.equal(closed, 1);
          unsubDH();
          m.unmount();
        }

        // 5. R5-MIN04 + R5-MIN08 + R6-MAJ3: Real mounted <DashboardWorkspace> + <DashboardCandidates> + <DashboardCandidatePanels>
        //    covers restoring batch_ref independently of analysis_batch_ref, selecting & clearing batch filter (toggle + clear button),
        //    auto-clearing old batch when switching run (preventing 404 entity_not_found), and readPagedPage clamping without duplicate requests.
        {
          const officialBatch = ref(640), candBatch = ref(641), candBatch2 = ref(646);
          const runRef1 = ref(642), candRef1 = ref(643), runRef2 = ref(647), candRef2 = ref(648), itemRef = ref(645);
          const listCalls = [], histCalls = [], compareCalls = [], snapshots = [];
          const mkMetricSummary = () => ({
            state: 'available', overdue_count: 0, total_tardiness_hours: 0, known_overdue_count: 0,
            known_tardiness_hours: 0, unknown_due_count: 0, changeovers: { value: 1, reason: null },
          });
          const mkBatchDelivery = () => ({
            due_date: '2026-10-20', due_state: 'known', due_issue: null, planned_finish: '2026-10-18T10:00:00',
            ordinary_unscheduled_operation_count: 0, deferred_operation_count: 0, partial_planned_finish: null,
            risk: 'on_time', delivery_source: 'planned', delay_hours: 0,
          });
          const mkComparePayload = (runRef, candRef, batches) => ({
            data: {
              candidate: { candidate_ref: candRef, label: runRef === runRef1 ? '候选一' : '候选二' },
              baseline: { available: true, baseline_ref: ref(649) },
              time_scope: { range_start: '2026-10-12T00:00:00', range_end: '2026-10-15T00:00:00' },
              tradeoffs: { benefits: [], costs: [], all_differences: [] },
              summary: { before: mkMetricSummary(), after: mkMetricSummary() },
              resource_common: {
                before: { machine: { occupied_hours: 4, available_hours: 8 }, operator: { occupied_hours: 4, available_hours: 8 } },
                after: { machine: { resource_count: 1, occupied_hours: 4, available_hours: 8, utilization_ratio: 0.5, demand_ratio: 0.5, balance_state: 'not_applicable', balance_cv: null, balance_reason: null },
                  operator: { resource_count: 1, occupied_hours: 4, available_hours: 8, utilization_ratio: 0.5, demand_ratio: 0.5, balance_state: 'not_applicable', balance_cv: null, balance_reason: null } },
              },
              resources: [], resource_scope_complete: true, resource_scope_unknown_rows: 0,
              batches,
              batch_refs: batches.map(b => b.batch_ref),
              generation: { run_ref: runRef, input: { ready_check: true, material_strategy: 'all', missing_resource_policy: 'skip', hold_window: null } },
              machine_changes: { count: 0, known_count: 0, unknown_count: 0, operation_refs: [] },
            },
          });
          const run1Batches = [
            { batch_ref: officialBatch, batch_id: 'B-OFF-0', part_label: '箱体', before: mkBatchDelivery(), after: mkBatchDelivery(), delay_delta_hours: 0 },
            { batch_ref: candBatch, batch_id: 'B-CAND-1', part_label: '主轴', before: mkBatchDelivery(), after: mkBatchDelivery(), delay_delta_hours: 0 },
            { batch_ref: candBatch2, batch_id: 'B-CAND-2', part_label: '齿轮', before: mkBatchDelivery(), after: mkBatchDelivery(), delay_delta_hours: 0 },
          ];
          const run2Batches = [
            { batch_ref: candBatch2, batch_id: 'B-CAND-2', part_label: '齿轮', before: mkBatchDelivery(), after: mkBatchDelivery(), delay_delta_hours: 0 },
          ];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'DashboardContract.js': {
              categories: { delivery: '交期风险', candidate: '候选比较' },
              scopes: { all: '全部', open: '未关闭' },
              scope: v => ({ category: 'delivery', status: 'open', page: 1, size: 20, sort: 'risk', direction: 'desc', ...v }),
              equal: (a, b) => JSON.stringify(a) === JSON.stringify(b),
              check(ok, msg) { if (!ok) throw new Error(msg || 'check failed'); },
              list: async (q) => {
                listCalls.push({ page: q.page, snap: q.snapshot_ref || null, category: q.category });
                return {
                  meta: { source: 'production', snapshot_ref: tok('l') },
                  data: {
                    as_of: '2026-10-12T10:00:00',
                    plan: { plan_ref: ref(644), kind: 'official', is_current_official: true, version: 1, display_name: '正式 v1' },
                    categories: { delivery: {}, candidate: {} },
                    items: [{ item_ref: itemRef, subject: '超期风险', source: { batch_ref: officialBatch } }],
                    page: { number: q.page, size: 20, total: 25, pages: 2 },
                    analysis: { issues: [], plan: { plan_ref: ref(644), kind: 'official', is_current_official: true, version: 1, display_name: '正式 v1' } },
                    candidate_catalog: {
                      state: 'available', issues: [],
                      runs: [
                        { run_ref: runRef1, accepted_at: '2026-10-12T08:00:00', candidate_count: 1, scope_summary: { start_date: '2026-10-12', end_date: '2026-10-15' } },
                        { run_ref: runRef2, accepted_at: '2026-10-13T08:00:00', candidate_count: 1, scope_summary: { start_date: '2026-10-13', end_date: '2026-10-16' } },
                      ],
                    },
                  },
                };
              },
              detail: async (_ref, _q, histPage) => {
                if (histPage !== undefined) histCalls.push(histPage);
                return {
                  meta: { source: 'production', snapshot_ref: tok('l') },
                  data: {
                    item: { item_ref: itemRef, subject: '超期风险', source: { batch_ref: officialBatch } },
                    history: { items: [], page: { number: histPage || 1, size: 20, total: 10, pages: 1 } },
                  },
                };
              },
            },
            'DashboardSession.js': {
              tabs: { items: '处置清单', analysis: '影响分析', compare: '候选比较', records: '处置历史' },
              context: b => ({
                q: { category: b.scope ? b.scope.category : 'delivery', status: 'open', page: b.scope ? b.scope.page : 1, size: 20 },
                tab: b.tab || 'compare', selected: itemRef, historyPage: b.history_page || 1,
                comparison: b.comparison || {},
              }),
              useCommand: () => ({ busy: false, saved: null, ledger: getMod('shared/session/write-basis.js').useBasisLedger(), clearRejection() {}, finish: () => false }),
            },
            'DashboardPanels.jsx': { Overview: () => null, Rail: () => null, CategoryState: () => null, Gaps: () => null, Filters: () => null, List: () => null, Pager: () => null, Detail: () => null, Candidates: () => null, NavigationConfirmation: () => null },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null, Issues: () => null }),
            'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => { if (ready) snapshots.push(JSON.parse(JSON.stringify(value))); } },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
            'WorkbenchFormat.js': { dateTime: String, compactDateTime: String, compactRange: (a, b) => a + '~' + b, number: v => String(v), percent: v => String(v) },
            'WorkbenchDatePickerModel.js': { factoryTime: String },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchTerms.js': {
              delivery_coverage: String, candidate_status: String, material_strategy: () => '全齐',
              missing_resource_policies: { skip: '跳过' }, hold_window: () => '不设',
              baseline_plan: '排产时的正式计划', overdue_label: () => '超期批次', total_tardiness_hours: '总超期',
              changeover_count: '换型次数', resource_kinds: { machine: '设备', operator: '人员' }, name_missing: '名称未填写',
              has_actual_delivery: () => false, finish_label: () => '预计完工', due_date: String,
              is_actual_delivery: () => false, delivery_completion_label: () => '已排齐', missing_arrangements: () => '',
              arrangement_labels: { partial_finish: '部分完工' }, delivery_risk_label: () => '按期',
            },
            'DashboardAnalysisPanels.jsx': {
              Workspace: ({ selected, onSelect, onCompare }) => R.createElement('div', { 'data-analysis-selected': selected || '' },
                R.createElement('button', { type: 'button', onClick: () => onSelect(officialBatch) }, '分析选中交期批次'),
                R.createElement('button', { type: 'button', onClick: onCompare }, '对比候选方案'),
              ),
            },
            'DashboardHistory.jsx': () => null,
            'DashboardHandling.jsx': () => null,
            'RunCandidateAPI.js': {
              catalog: async runRef => ({
                meta: { snapshot_ref: tok('c') },
                data: {
                  candidates: runRef === runRef1
                    ? [{ candidate_ref: candRef1, label: '候选一', status: 'saved', task_count: 2 }]
                    : [{ candidate_ref: candRef2, label: '候选二', status: 'saved', task_count: 1 }],
                  page: { has_more: false },
                },
              }),
            },
            'DashboardCandidateComparisonAPI.js': {
              context: v => {
                const out = {};
                for (const k of ['run_ref', 'candidate_ref', 'batch_ref', 'range_start', 'range_end']) {
                  if (v && v[k] !== undefined && v[k] !== null && v[k] !== '') out[k] = v[k];
                }
                return out;
              },
              rangeFor: s => ({ range_start: s.start_date + 'T00:00:00', range_end: s.end_date + 'T00:00:00' }),
              read: async q => {
                compareCalls.push({ run_ref: q.run_ref, candidate_ref: q.candidate_ref, batch_ref: q.batch_ref || null });
                if (q.run_ref === runRef2 && (q.batch_ref === candBatch || q.batch_ref === officialBatch)) {
                  throw Object.assign(new Error('批次不存在于目标排产'), { status: 404, code: 'entity_not_found' });
                }
                const all = q.run_ref === runRef1 ? run1Batches : run2Batches;
                const filtered = q.batch_ref ? all.filter(b => b.batch_ref === q.batch_ref) : all;
                return mkComparePayload(q.run_ref, q.candidate_ref, filtered.length ? filtered : all);
              },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/paged-read.js', 'DashboardCandidatePanels.jsx', 'DashboardCandidates.jsx', 'DashboardWorkspace.jsx']);
          const { WorkbenchDashboardWorkspace } = getMod('DashboardWorkspace.jsx');
          const m = sb.mount(R.createElement(WorkbenchDashboardWorkspace, {
            initialContext: {
              scope: { category: 'delivery', status: 'open', page: 5 },
              tab: 'compare', analysis_batch_ref: officialBatch,
              comparison: { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch },
              history_page: 4,
            },
            onNavigate() {},
          }));
          await sb.turns(5);
          assert.deepEqual(compareCalls[0], { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch },
            'R5-MIN04 + R6-MAJ3: real DashboardCandidates restores comparison.batch_ref independently of officialBatch');
          assert.deepEqual(listCalls, [{ page: 1, snap: null, category: 'delivery' }, { page: 2, snap: tok('l'), category: 'delivery' }],
            'R5-MIN08: DashboardWorkspace clamps q.page=5 via page-1 pages=2 and syncs state with ZERO extra request');
          // Switch to records tab -> historyPage=4 clamps to page 1 via single page-1 request and syncs state with ZERO extra request
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-records'));
          await sb.turns(4);
          assert.deepEqual(histCalls, [1],
            'R5-MIN08: DashboardWorkspace clamps historyPage=4 to page 1 via readPagedPage with ZERO extra request');
          m.unmount();

          // R6-MAJ3: Full candidate-category batch restore -> select -> toggle-clear -> banner-clear -> switch run auto-clears old batch (no 404)
          compareCalls.length = 0;
          const m2 = sb.mount(R.createElement(WorkbenchDashboardWorkspace, {
            initialContext: {
              scope: { category: 'candidate', status: 'open', page: 1 },
              tab: 'compare',
              comparison: { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch },
            },
            onNavigate() {},
          }));
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch },
            'R6-MAJ3: restored candidateBatch scopes initial comparison');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'),
            'R6-MAJ3: clear-batch button visible when selectedBatch is active');
          // Click already-selected batch button B-CAND-1 -> toggles off -> requests comparison without batch_ref
          const batch1Btn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-CAND-1');
          assert.equal(batch1Btn.attributes['aria-pressed'], 'true');
          sb.click(batch1Btn);
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: null },
            'R6-MAJ3: re-clicking selected batch button clears filter');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'), 'R6-MAJ3: clear-batch button hides when filter is cleared');
          // Click batch button B-CAND-2 -> selects it, then click 清除批次筛选 -> clears it
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-CAND-2'));
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch2 },
            'R6-MAJ3: clicking batch button selects batch filter');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'));
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: null },
            'R6-MAJ3: clicking 清除批次筛选 clears filter');
          // Select run1-only batch B-CAND-1, then switch run to runRef2 -> auto-clears candBatch so selecting candRef2 succeeds without 404!
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-CAND-1'));
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch });
          const runSel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择排产记录');
          sb.change(runSel, runRef2);
          await sb.turns(4);
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'), 'R6-MAJ3: switching run clears previous selectedBatch immediately');
          const cand2Radio = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'radio' && n.value === candRef2);
          sb.change(cand2Radio, candRef2, true);
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef2, candidate_ref: candRef2, batch_ref: null },
            'R6-MAJ3: switching run then picking candidate requests without stale batch_ref and succeeds without 404');
          assert(!sb.document.body.textContent.includes('批次不存在于目标排产'),
            'R6-MAJ3: no 404 error displayed after run switch');
          m2.unmount();

          // R6-MAJ3 (delivery category): inherit officialBatch -> clear via banner -> restore via analysis -> toggle-clear via batch row -> restore via analysis -> switch to runRef2 without officialBatch (no 404)
          compareCalls.length = 0;
          const m3 = sb.mount(R.createElement(WorkbenchDashboardWorkspace, {
            initialContext: {
              scope: { category: 'delivery', status: 'open', page: 1 },
              tab: 'compare',
              analysis_batch_ref: officialBatch,
            },
            onNavigate() {},
          }));
          await sb.turns(5);
          // First run selection from empty MUST preserve inherited officialBatch
          const dRunSel1 = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择排产记录');
          sb.change(dRunSel1, runRef1);
          await sb.turns(4);
          const dCand1Radio = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'radio' && n.value === candRef1);
          sb.change(dCand1Radio, candRef1, true);
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: officialBatch },
            'R6-MAJ3(delivery): initial delivery compare inherits officialBatch');
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'),
            'R6-MAJ3(delivery): clear-batch button visible for inherited delivery batch');
          const offBtn1 = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-OFF-0');
          assert.equal(offBtn1.attributes['aria-pressed'], 'true',
            'R6-MAJ3(delivery): inherited delivery batch row renders pressed state');
          // Click 清除批次筛选 -> requests batch_ref: null and hides issue-batch banner
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'));
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: null },
            'R6-MAJ3(delivery): clicking 清除批次筛选 clears inherited batch without falling back to officialBatch');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'), 'R6-MAJ3(delivery): issue-batch banner hides after clearing filter');
          // Switch to analysis tab -> analysisBatch remains officialBatch; click 对比候选方案 -> restores inheriting officialBatch
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-analysis'));
          await sb.turns(3);
          const analysisBox = sb.document.find(n => n.attributes && 'data-analysis-selected' in n.attributes);
          assert.equal(analysisBox.attributes['data-analysis-selected'], officialBatch,
            'R6-MAJ3(delivery): clearing compare filter preserves analysis tab officialBatch');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '对比候选方案'));
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: officialBatch },
            'R6-MAJ3(delivery): clicking 对比候选方案 from analysis restores inherited officialBatch');
          // Toggle off inherited delivery batch directly from batch table button
          const offBtn2 = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-OFF-0');
          assert.equal(offBtn2.attributes['aria-pressed'], 'true');
          sb.click(offBtn2);
          await sb.turns(4);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: null },
            'R6-MAJ3(delivery): clicking pressed batch button in delivery mode clears filter');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'), 'R6-MAJ3(delivery): banner hides after toggling off batch button');
          // Re-select in analysis & click compare -> restores officialBatch, then switch run to runRef2 -> auto-clears inherited officialBatch (no 404!)
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-analysis'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '分析选中交期批次'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '对比候选方案'));
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: officialBatch },
            'R6-MAJ3(delivery): re-selecting in analysis restores inherited officialBatch');
          const dRunSel2 = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择排产记录');
          sb.change(dRunSel2, runRef2);
          await sb.turns(4);
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除批次筛选'), 'R6-MAJ3(delivery): switching run clears inherited delivery batch immediately');
          const dCand2Radio = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'radio' && n.value === candRef2);
          sb.change(dCand2Radio, candRef2, true);
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef2, candidate_ref: candRef2, batch_ref: null },
            'R6-MAJ3(delivery): switching to runRef2 and picking candRef2 requests without stale officialBatch');
          assert(!sb.document.body.textContent.includes('批次不存在于目标排产'),
            'R6-MAJ3(delivery): no 404 error when switching to run without officialBatch');
          m3.unmount();

          // 比较批次只有值班台一个来源：方案对比里选批次 A → 切到影响分析改选批次 B（不回方案对比）→ 按此刻的页面快照恢复（F5）→
          //   打开方案对比请求的是 B，旧的 A 不复活。
          compareCalls.length = 0; snapshots.length = 0;
          const m4 = sb.mount(R.createElement(WorkbenchDashboardWorkspace, {
            initialContext: { scope: { category: 'delivery', status: 'open', page: 1 }, tab: 'compare', analysis_batch_ref: officialBatch,
              comparison: { run_ref: runRef1, candidate_ref: candRef1 } },
            onNavigate() {},
          }));
          await sb.turns(6);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === 'B-CAND-1'));
          await sb.turns(5);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: candBatch }, '方案对比里选中批次 A');
          assert.equal(snapshots.at(-1).comparison.batch_ref, candBatch, '页面快照记下方案对比的批次 A');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-analysis'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '分析选中交期批次'));
          await sb.turns(3);
          const restored = snapshots.at(-1);
          assert.deepEqual([restored.tab, restored.comparison.batch_ref], ['analysis', officialBatch], '影响分析改选批次 B 后，快照里的比较批次已是 B，不是旧的 A');
          m4.unmount();
          compareCalls.length = 0;
          const m5 = sb.mount(R.createElement(WorkbenchDashboardWorkspace, { initialContext: restored, onNavigate() {} }));
          await sb.turns(6);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.id === 'dy-tab-compare'));
          await sb.turns(6);
          assert.deepEqual(compareCalls.at(-1), { run_ref: runRef1, candidate_ref: candRef1, batch_ref: officialBatch }, '恢复后打开方案对比请求批次 B');
          assert(compareCalls.every(call => call.batch_ref !== candBatch), '恢复后从不请求旧批次 A');
          m5.unmount();
        }

        // 6. R5-MIN05 + R6-MIN02: PlanGanttModel frozen baseline labels (incl. baseline-only filtered lane & supplier) + PlanDetailsUI frozen supplier
        {
          const m1 = ref(650), mOld = ref(651), o1 = ref(652), b1 = ref(653), op1 = ref(654), op2 = ref(655), op3 = ref(659), sup1 = ref(661);
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'WorkbenchFormat.js': { dateTime: String, dateTimeWithTitle: v => ({ text: String(v).slice(0, 16), title: String(v) }), compactRange: (a, b) => a + '~' + b, rangeWithTitle: (a, b) => ({ text: a + '~' + b, title: a + ' 至 ' + b }), number: v => String(v), hours: v => v + ' 小时', percent: v => String(v) },
            'WorkbenchTerms.js': { delivery_issue: String, delivery_risk_label: String, due_date: String, delivery_completion_label: String, is_actual_delivery: () => false, has_actual_delivery: () => false, finish_label: () => '预计完工', arrangement_labels: { status: '状态', planned_finish: '预计完工', other_unplanned: '未排', deferred: '延后', partial_finish: '部分完工' }, delay_hours: '超期' },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Issues: () => null }),
            'GanttRouteList.jsx': () => null,
            'WorkbenchControls.jsx': { Pager: () => null, EmptyState: () => null },
            'PlanGantt.jsx': { PlanSegmentUI: () => null },
            'WorkbenchReferences.jsx': { errorText: e => String(e) },
          };
          const getMod = sb.load(['FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'PlanGanttModel.js', 'PlanDetailsUI.jsx']);
          const M = getMod('PlanGanttModel.js').default;
          const { TaskDetail } = getMod('PlanDetailsUI.jsx');
          const liveTask = {
            task_ref: ref(656), operation_ref: op1, batch_ref: b1, batch_id: 'B1', sequence: 10, piece_id: null,
            process_label: '车削', machine_ref: m1, operator_ref: o1, source: 'internal',
            start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00',
            occupied_segments: [{ start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00', machine: { ref: m1, label: '车床-新名' }, operator: { ref: o1, label: '张三-新名' } }],
          };
          const liveExtTask = {
            task_ref: ref(662), plan_ref: ref(664), operation_ref: op3, batch_ref: b1, batch_id: 'B1', sequence: 30, piece_id: null,
            process_label: '外协电镀', machine_ref: null, operator_ref: null, supplier_ref: sup1, supplier_label: '电镀厂-新名', source: 'external',
            quantity: 10, batch_quantity: 10, quantity_reason: null, quantity_basis: 'run_admission',
            start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', occupied_segments: [],
          };
          const beforeTask1 = {
            task_ref: ref(657), operation_ref: op1, batch_ref: b1, batch_id: 'B1', sequence: 10, piece_id: null,
            process_label: '车削', machine_ref: m1, operator_ref: o1, source: 'internal',
            start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00',
            occupied_segments: [{ start: '2026-10-12T08:00:00', end: '2026-10-12T09:00:00', machine: { ref: m1, label: '车床-旧名' }, operator: { ref: o1, label: '张三-旧名' } }],
          };
          const beforeTaskOnly = {
            task_ref: ref(658), operation_ref: op2, batch_ref: b1, batch_id: 'B1', sequence: 20, piece_id: null,
            process_label: '磨削', machine_ref: mOld, operator_ref: o1, machine_label: '已删除旧磨床', operator_label: '张三-旧名', source: 'internal',
            start: '2026-10-12T09:00:00', end: '2026-10-12T10:00:00',
            occupied_segments: [],
          };
          const beforeExtTask = {
            task_ref: ref(663), plan_ref: ref(665), operation_ref: op3, batch_ref: b1, batch_id: 'B1', sequence: 30, piece_id: null,
            process_label: '外协电镀', machine_ref: null, operator_ref: null, supplier_ref: sup1, supplier_label: '电镀厂-旧名', source: 'external',
            quantity: 10, batch_quantity: 10, quantity_reason: null, quantity_basis: 'run_admission',
            start: '2026-10-12T10:00:00', end: '2026-10-12T12:00:00', occupied_segments: [],
          };
          const data = {
            plan: { plan_ref: ref(664) },
            plan_span: { start: '2026-10-12T08:00:00', end: '2026-10-12T12:00:00', end_inclusive: false },
            time_scope: { range_start: '2026-10-12T08:00:00', range_end: '2026-10-12T12:00:00' },
            scope: { range_start: null },
            resources: [
              { ref: m1, kind: 'machine', business_code: 'M1', label: '车床-新名' },
              { ref: o1, kind: 'operator', business_code: 'O1', label: '张三-新名' },
              { ref: sup1, kind: 'supplier', business_code: 'S1', label: '电镀厂-新名' },
            ],
            tasks: [liveTask, liveExtTask],
            projections: {
              delivery_risks: { items: [] },
              occupancy: { resources: [] },
              baseline: {
                state: 'available', items_complete: true,
                items: [
                  { operation_ref: op1, change: 'changed', changed_fields: [], after_in_scope: true, before_in_scope: true, after: { task_ref: liveTask.task_ref }, before: beforeTask1, before_resources: { machine: [{ ref: m1, label: '车床-旧名' }], operator: [{ ref: o1, label: '张三-旧名' }] }, after_resources: { machine: [{ ref: m1, label: '车床-新名' }], operator: [{ ref: o1, label: '张三-新名' }] } },
                  { operation_ref: op2, change: 'removed', changed_fields: [], after_in_scope: false, before_in_scope: true, after: null, before: beforeTaskOnly, before_resources: { machine: [{ ref: mOld, label: '已删除旧磨床' }], operator: [{ ref: o1, label: '张三-旧名' }] }, after_resources: { machine: [], operator: [] } },
                  { operation_ref: op3, change: 'unchanged', changed_fields: [], after_in_scope: true, before_in_scope: true, after: { task_ref: liveExtTask.task_ref }, before: beforeExtTask, before_resources: { machine: [], operator: [] }, after_resources: { machine: [], operator: [] } },
                ],
              },
            },
          };
          const taskFacts = M.prepareTasks(data);
          const baseline = M.prepareBaseline(data, taskFacts);
          const occupancy = M.prepareOccupancy(data, null);
          const prepared = M.combinePrepared(taskFacts, baseline, occupancy);
          assert.equal(prepared.labels.get(m1), '车床-新名', 'R5-MIN05: live labels keep renamed machine');
          assert.equal(prepared.baselineLabels.get(m1), '车床-旧名', 'R5-MIN05: baselineLabels preserve frozen machine name');
          assert.equal(prepared.baselineLabels.get(mOld), '已删除旧磨床', 'R5-MIN05: baselineLabels preserve deleted baseline-only machine name');
          assert.equal(prepared.labels.get(sup1), '电镀厂-新名', 'R6-MIN02: live labels keep renamed supplier');
          const b1Item = baseline.before.find(item => item.task.operation_ref === op1);
          assert(b1Item.search.includes('车床-旧名') && b1Item.search.includes('张三-旧名'), 'R5-MIN05: baseline searchText uses frozen names');
          assert(!b1Item.search.includes('车床-新名'), 'R5-MIN05: baseline searchText does not leak renamed live name');
          assert.equal(M.barLabel({ task: beforeTask1, baseline: true, seg: beforeTask1.occupied_segments[0] }, 'machine'), '车床-旧名');
          assert.equal(M.barLabel({ task: liveTask, baseline: false, seg: liveTask.occupied_segments[0] }, 'machine'), '车床-新名');
          assert(M.taskTitle(beforeTask1, 0, false).includes('车床-旧名'), 'R5-MIN05: baseline taskTitle uses frozen name');
          assert(M.taskTitle(liveTask, 0, false).includes('车床-新名'), 'R5-MIN05: live taskTitle uses its segment frozen name');
          const grouped = M.groupPrepared(prepared, 'machine');
          const bg = M.groupBaseline(prepared, 'machine');
          const mOldGroup = bg.groups.get(mOld);
          assert(mOldGroup && mOldGroup.group.label === '已删除旧磨床', 'R5-MIN05: baseline-only lane group uses frozen label');
          // R6-MIN02: filtering by frozen name leaves m1 with 0 current tasks & 1 baseline row -> lane label MUST be frozen 车床-旧名
          const filteredPrepared = M.selectPrepared(grouped, '车床-旧名', false, true, baseline, bg);
          const filteredLayout = M.layoutPrepared(filteredPrepared, 800);
          const m1BaselineOnlyRow = filteredLayout.rows.find(r => r.id === m1);
          assert(m1BaselineOnlyRow && m1BaselineOnlyRow.before === true && m1BaselineOnlyRow.label === '车床-旧名',
            'R6-MIN02: filtered baseline-only lane uses frozen baseline group label instead of renamed live label');
          // R6-MIN02: TaskDetail shows each row's own frozen supplier label (plan task DTO supplier_label): baseline row 电镀厂-旧名, current row 电镀厂-新名
          const graphStub = { graph: { state: 'unavailable' } };
          const sliceStub = { loading: false, error: null, request() {} };
          const mBefore = sb.mount(R.createElement(TaskDetail, {
            data, prepared, graph: graphStub, selected: { task: beforeExtTask, before: true },
            onSelect() {}, onRelated() {}, renderTrial: () => null, scope: {}, query: '', disabled: false,
            baselineSlice: sliceStub, graphSlice: sliceStub,
          }));
          assert(sb.document.body.textContent.includes('电镀厂-旧名') && !sb.document.body.textContent.includes('电镀厂-新名'),
            'R6-MIN02: TaskDetail displays frozen supplier label when viewing baseline task');
          mBefore.render(R.createElement(TaskDetail, {
            data, prepared, graph: graphStub, selected: { task: liveExtTask, before: false },
            onSelect() {}, onRelated() {}, renderTrial: () => null, scope: {}, query: '', disabled: false,
            baselineSlice: sliceStub, graphSlice: sliceStub,
          }));
          assert(sb.document.body.textContent.includes('电镀厂-新名') && !sb.document.body.textContent.includes('电镀厂-旧名'),
            'R6-MIN02: TaskDetail displays the current row\'s own frozen supplier label when viewing current task');
          mBefore.unmount();
        }

        // 7. R5-MIN08: ReportWorkspace & SystemMaintenanceRecords clamp via readPagedPage and sync state without duplicate requests
        {
          // ReportWorkspace
          const reportCalls = [];
          const sbR = createSandbox({});
          const RR = sbR.ctx.React;
          sbR.ctx.__wbStubs = {
            'ReportAPI.js': {
              topics: ['delivery'],
              scope: v => ({ source: 'production', ...(v || {}) }),
              table: (v, topic) => ({ topic, page: 1, size: 20, sort: 'planned_end', direction: 'asc', ...(v || {}) }),
              read: async inp => {
                reportCalls.push({ page: inp.page, snap: inp.snapshot_ref || null });
                return {
                  meta: { as_of: '2026-10-12T08:00:00', snapshot_ref: tok('r') },
                  data: {
                    plan: { plan_ref: ref(660), display_name: '正式 v1', is_current_official: true, version: 1 },
                    scope: { source: 'production', plan_ref: ref(660) },
                    topic: 'delivery',
                    summary: { production_reports: 1, completion_rate: 1, on_time_rate: 1, confirmed_due: 1, due: 1, due_on_time: 1, late_open: 0, median_finish_minutes: 0, finish_sample: 1 },
                    choices: {}, items: [],
                    page: { number: inp.page, size: 20, pages: 2, total: 25, sort: [{ field: 'planned_end', direction: 'asc' }] },
                    data_gaps: [], exports: { url: '/api/workbench/v1/analytics/export' },
                  },
                };
              },
            },
            'ReportControls.jsx': { Scope: () => null, Tabs: () => null, Sort: () => null, Page: () => null, Button: controlsStub(RR).Button, ErrorBox: controlsStub(RR).ErrorBox },
            'ReportTable.jsx': { Table: () => null, Metrics: () => null },
            'ReportEvidence.jsx': { NoFeedback: () => null },
            'ReportDetail.jsx': () => null,
            'ReportCatalog.jsx': { default: () => null, useExport: () => ({ busy: false, error: null, notice: '', stale: false, reset() {}, start: async () => {} }) },
            'ReviewCharts.jsx': () => null,
            'ResourceControls.jsx': Object.assign(controlsStub(RR), { EmptyState: () => null }),
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: String, data_as_of: String },
          };
          const getModR = sbR.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/paged-read.js', 'ReportWorkspace.jsx']);
          const { ReportWorkspace } = getModR('ReportWorkspace.jsx');
          const mR = sbR.mount(RR.createElement(ReportWorkspace, { initialContext: { table: { page: 5 } }, onNav() {} }));
          await sbR.turns(4);
          assert.deepEqual(reportCalls, [{ page: 1, snap: null }, { page: 2, snap: tok('r') }],
            'R5-MIN08: ReportWorkspace clamps page=5 to page 2 via readPagedPage with ZERO duplicate request');
          mR.unmount();

          // SystemMaintenanceRecords
          const sysCalls = [];
          const sbS = createSandbox({});
          const RS = sbS.ctx.React;
          sbS.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': {
              blocked: () => '',
              read: async (kind, q) => {
                sysCalls.push({ kind, page: q.page, snap: q.snapshot_ref || null });
                return { meta: { snapshot_ref: tok('m'), as_of: '2026-10-12T08:00:00' }, data: { rows: [], sources: [], page: { number: q.page, size: 20, total: 25, pages: 2 } } };
              },
            },
            'SystemMaintenanceControls.jsx': { Button: controlsStub(RS).Button, ErrorBox: controlsStub(RS).ErrorBox, Confirm: () => null },
            'SystemRestoreStatus.js': { labels: {} },
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceControls.jsx': Object.assign(controlsStub(RS), { EmptyState: () => null, Pager: () => null }),
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
          };
          const getModS = sbS.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/paged-read.js', 'SystemMaintenanceRecords.jsx']);
          const { readPagedPage } = getModS('shared/session/paged-read.js');
          // Direct readPagedPage contract: already has snapshotRef -> single call
          const directCalls = [];
          const direct = await readPagedPage({
            page: 3, snapshotRef: tok('x'),
            load: async (p, s) => { directCalls.push([p, s]); return { meta: { snapshot_ref: s }, data: { page: { pages: 5 } } }; },
          });
          assert.deepEqual(directCalls, [[3, tok('x')]]);
          assert.equal(direct.page, 3);
          const { SystemMaintenanceRecords } = getModS('SystemMaintenanceRecords.jsx');
          const mS = sbS.mount(RS.createElement(SystemMaintenanceRecords, {
            kind: 'logs', pageSize: 20, onPageSize() {}, revision: 0, active: true,
            initialContext: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 4, selection: null },
            onReadContext() {},
            command: { locked: false, unconfirmedFile: false, ledger: getModS('shared/session/write-basis.js').createBasisLedger(), clearOutcome() {}, verifyUnconfirmedFile() {}, execute() {} },
          }));
          await sbS.turns(4);
          assert.deepEqual(sysCalls, [{ kind: 'logs', page: 1, snap: null }, { kind: 'logs', page: 2, snap: tok('m') }],
            'R5-MIN08: SystemMaintenanceRecords clamps page=4 to page 2 via readPagedPage with ZERO duplicate request');
          mS.unmount();
        }

        // 8. R5-MAJ2 / R5-MIN17: OutsourcingControls syncRows handles status === 'ineligible' with entry.item (not 工序已不存在)
        {
          const opRef = ref(670);
          let readCount = 0;
          const initialRow = {
            operation_ref: opRef, business_code: 'OP-670', sequence: 10, label: '电镀', piece: null,
            batch: { business_code: 'B1', label: '主轴' }, supplier: { label: '电镀厂' },
            can_register: true, outsourcing_ref: null, issues: [],
          };
          const ineligibleItem = {
            ...initialRow, supplier: null, can_register: false,
            issues: [{ code: 'supplier_missing', message: '未维护供应商' }],
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'OutsourcingContract.js': {
              labels: { sent: '发出时间', planned: '计划回厂', confirmedState: '状态', returned_quantity: '已回件数', last_arrival_at: '最近到货', returned: '全部回厂' },
              states: { in_transit: '外协在途', returned: '已回厂' },
              fields: ['sent', 'planned', 'confirmedState', 'returned_quantity', 'last_arrival_at', 'returned'],
              read: async (_kind, _q, _id, _sig, checkRefs) => {
                readCount++;
                if (readCount === 1) {
                  return { meta: { snapshot_ref: tok('o') }, data: { items: [initialRow], page: { number: 1, size: 10, total: 1, pages: 1 } } };
                }
                assert.deepEqual(checkRefs, [opRef]);
                return {
                  meta: { snapshot_ref: tok('p') },
                  data: {
                    items: [],
                    checked_operations: [{ operation_ref: opRef, status: 'ineligible', item: ineligibleItem }],
                    page: { number: 1, size: 10, total: 0, pages: 1 },
                  },
                };
              },
              preview: async () => ({}),
              input: () => ({}), memberConflict: () => '', arriving: () => false, choosesState: () => false, corrected: () => false, whole: () => 0, addCalendarDays: () => '',
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Field: ({ label, children }) => R.createElement('label', null, label, children),
              focusFirstInvalid() {}, EmptyState: () => null, Pager: () => null,
            }),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-r6', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          const m = sb.mount(R.createElement(Editor, {
            item: null,
            command: { busy: false, saved: null, error: null, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, rejection: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: async () => {}, submit: async () => {} },
            memory: { open: () => '' }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onOpen() {},
          }));
          await sb.turns(3);
          const radio = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '选择工序 OP-670');
          sb.change(radio, '', true);
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新可登记工序'));
          await sb.turns(3);
          const selectedBar = sb.document.find(n => n.attributes && n.attributes['aria-label'] === '已选择成员');
          assert(selectedBar && selectedBar.textContent.includes('未维护供应商'), 'R5-MIN17: status=ineligible updates selected row with entry.item showing specific issue message 未维护供应商');
          assert(!selectedBar.textContent.includes('工序已不存在'), 'R5-MIN17: status=ineligible must NOT fall into 工序已不存在');
          m.unmount();
        }

        // 9. Anti-Over-Defense regression checks (R5-OD04/17/49/51)
        {
          // R5-OD51: ProcessRouteEntry does not trigger op_type choices read while mode === 'text', and reads when switched to 'rows'
          let opTypeReads = 0;
          const sbP = createSandbox({});
          const RP = sbP.ctx.React;
          sbP.ctx.__wbStubs = {
            'resource-contract.js': { stale: () => false },
            'ProcessContract.js': { sourceLabel: String, valueText: String },
            'ProcessAPI.js': { routePreview: async () => ({}) },
            'resource-api.js': {
              forNamespace: () => ({
                list: async () => { opTypeReads++; return { data: { entities: [{ label: '车削' }], page: { total: 1 } } }; },
              }),
            },
            'ProcessStageEditor.jsx': {
              usePage: rows => ({ rows, page: { number: 1, size: 20 }, pages: 1, total: rows.length, setNumber() {} }),
              Pager: () => null, advancedDetail: () => false,
            },
            'ResourceControls.jsx': controlsStub(RP),
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getModP = sbP.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'ProcessRouteDraft.js', 'ProcessRouteEntry.jsx']);
          const ProcessRouteEntry = getModP('ProcessRouteEntry.jsx').default;
          const { useWriteBasis } = getModP('shared/session/write-basis.js');
          const od51Part = {
            meta: { source: 'production', snapshot_ref: tok('p') },
            data: { ref: ref(680), business_code: 'P1', label: '轴', fields: { route_raw: '' }, operations: [], write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] } },
          };
          const RouteHost = props => RP.createElement(ProcessRouteEntry, { ...props, basis: useWriteBasis(props.command.ledger, od51Part) });
          const mP = sbP.mount(RP.createElement(RouteHost, {
            command: commandStub({ phase: 'idle', busy: false, stale: false, error: null, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), reset: () => true, replay: async () => {}, submit: async () => {} }),
            guardOwner: 'pr-od51', onClose() {}, onDirty() {}, onReloadPart: async () => null,
            reloadingPart: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, active: true, disabled: false, subjectRetired: false,
          }));
          await sbP.turns();
          assert.equal(opTypeReads, 0, 'R5-OD51: ProcessRouteEntry skips op_type query in text mode');
          sbP.click(sbP.document.find(n => n.tagName === 'BUTTON' && n.textContent === '逐行表格'));
          await sbP.turns();
          assert.equal(opTypeReads, 1, 'R5-OD51: ProcessRouteEntry fetches op_type catalog when entering rows mode');
          mP.unmount();

          // R5-OD04/17/49 module surface checks
          const sbM = createSandbox({});
          sbM.ctx.__wbStubs = {
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'shared/network/transport.js': { read: async () => ({}), preview: async () => ({}), command: async () => ({}) },
            'resource-contract.js': { object: v => v && typeof v === 'object' && !Array.isArray(v), own: (o, k) => Object.hasOwn(o, k) },
            'ProcessContract.js': { externalGroup: () => true },
          };
          const getModM = sbM.load(['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'ActualGanttContract.js', 'RunPresentation.js', 'ProcessFileContract.js']);
          const ActualC = getModM('ActualGanttContract.js').default;
          assert.throws(() => ActualC.scope({ snapshot_ref: tok('s') }), /不认识的项/, 'R5-OD04: ActualGanttContract.scope rejects snapshot_ref');
          const RunPres = getModM('RunPresentation.js').default;
          assert.equal(RunPres.stage({ state: 'queued' }), '等待计算');
          assert.equal(RunPres.stage({ state: 'running' }), '正在共同优化方案');
          assert.equal(RunPres.stage({ state: 'complete' }), '排产已结束');
          const FileC = getModM('ProcessFileContract.js').default;
          const confirmBody = FileC.confirmInput({ preview_ref: tok('f'), affected_groups: [] }, []);
          assert.deepEqual(JSON.parse(JSON.stringify(confirmBody)), { preview_ref: tok('f'), discard_group_refs: [] }, 'R5-OD49: ProcessFileContract.confirmInput takes 2 args without unreachable zero param');

          // R6-OD-30: BatchContract.admitDraft + BatchForms.BaseEditor single-pass parse across edit, submit & error render
          {
            const partRef = ref(701), batchRef = ref(702), submittedPayloads = [];
            const sbB = createSandbox({});
            const RB = sbB.ctx.React;
            let lastFieldErrors = null;
            const rcStub = controlsStub(RB);
            sbB.ctx.__wbStubs = {
              'BatchAPI.js': {
                choices: async () => ({ data: { parts: [{ ref: partRef, business_code: 'P-701', label: '主轴' }] } }),
                list: async () => ({ data: {}, meta: { snapshot_ref: tok('s') } }),
                detail: async () => ({ data: { ref: batchRef } }),
              },
              'resource-contract.js': { fieldErrors: err => (err && err.fields) || [] },
              'ResourceControls.jsx': Object.assign({}, rcStub, {
                Field: ({ label, path, error, children }) => {
                  if (path === 'business_code') lastFieldErrors = (error && error.fields) || [];
                  return RB.createElement('label', null, label, children);
                },
              }),
              'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-od30', confirmLeave: async () => true },
              'ResourceForms.jsx': { Feedback: () => null },
              'WorkbenchFormat.js': { hours: String, number: String, date: String },
            };
            const getModB = sbB.load(['WorkbenchTerms.js', 'shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js', 'BatchControls.jsx', 'BatchForms.jsx']);
            const KitB = getModB('shared/contract/kit.js');
            const { BaseEditor } = getModB('BatchForms.jsx');
            const { useWriteBasis } = getModB('shared/session/write-basis.js');
            const EditorHost = ({ source, ...props }) => RB.createElement(BaseEditor, { settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, ...props, basis: useWriteBasis(props.command.ledger, source) });
            const createSource = { meta: { source: 'production' }, data: { create_context: { write_token: tok('c'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } };
            const origParseDec = KitB.parseDecimalText, origIsDate = KitB.isDate;
            const decCounts = new Map(), dateCounts = new Map(), nonStringDecInputs = [];
            KitB.parseDecimalText = v => { if (typeof v === 'string') decCounts.set(v, (decCounts.get(v) || 0) + 1); else nonStringDecInputs.push(v); return origParseDec(v); };
            KitB.isDate = v => { if (typeof v === 'string') dateCounts.set(v, (dateCounts.get(v) || 0) + 1); return origIsDate(v); };
            const cmdB = commandStub({
              phase: 'idle', busy: false, refreshing: false, stale: false, unconfirmed: false, error: null,
              isUnconfirmed: () => false, frozen: () => null,
              reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, replay: async () => {},
              submit: async (_ns, action, targetRef, _ctx, payload) => { submittedPayloads.push({ action, targetRef, payload }); },
            });
            // Create mode: edit quantity='10' & due_date='2026-10-20', leave business_code, plan_code & part_ref empty -> submit fails & passes exact non-duplicated fieldErrors
            // （新增表单的输入顺序：批次号、计划号、数量、交期……）
            const mCreate = sbB.mount(RB.createElement(EditorHost, {
              creating: true, source: createSource,
              command: cmdB, onClose() {}, onCommitted() {},
            }));
            await sbB.turns();
            const createInputs = sbB.document.findAll(n => n.tagName === 'INPUT');
            sbB.change(createInputs[2], '10');
            decCounts.clear(); dateCounts.clear();
            sbB.change(createInputs[3], '2026-10-20');
            assert.equal(decCounts.get('10'), 1, 'R6-OD-30: final create draft memoizes quantity parse once');
            assert.equal(dateCounts.get('2026-10-20'), 1, 'R6-OD-30: final create draft memoizes due_date parse once');
            sbB.submitForm(sbB.document.find(n => n.tagName === 'FORM'));
            await sbB.turns();
            assert(sbB.document.body.textContent.includes('请核对标红的项。'), 'R6-OD-30: invalid create submit displays validation alert');
            sameJson(lastFieldErrors, [
              { path: 'business_code', message: '请填写批次号，或填写计划号由系统按“计划号-图号”生成批次号。' },
              { path: 'part_ref', message: '请选择图号。' },
            ], 'R7-OD-20c: local fieldErrors contains each admitted error once without duplicate concatenation');
            assert.equal(decCounts.get('10'), 1, 'R6-OD-30: create submit + error render reuses memoized parse (0 extra parses)');
            assert.equal(dateCounts.get('2026-10-20'), 1, 'R6-OD-30: create submit + error render reuses memoized due_date (0 extra parses)');
            mCreate.unmount();

            // Server rejection on valid local create draft surfaces command.error.fields once
            const cmdServerErr = Object.assign({}, cmdB, {
              error: { message: '批次号冲突', fields: [{ path: 'business_code', message: '批次号已存在。' }] },
            });
            const mServerErr = sbB.mount(RB.createElement(EditorHost, {
              creating: true, source: createSource,
              command: cmdServerErr, onClose() {}, onCommitted() {},
            }));
            sameJson(lastFieldErrors, [{ path: 'business_code', message: '批次号已存在。' }], 'R7-OD-20c: server command.error.fields surfaces once');
            mServerErr.unmount();

            // Update mode: edit quantity='12' & due_date='2026-10-25' -> valid submit sends normalized patch with 1 parse each on final draft and 0 parseDecimalText on backend numeric base
            const existingBatch = {
              ref: batchRef, business_code: 'B-702', plan_code: null, label: '主轴批', display_ready_status: 'yes',
              fields: { quantity: 5, due_date: '2026-10-15', priority: 'normal', ready_status: 'yes', ready_date: null, remark: null },
              relationships: { part_no: 'P-701', material_requirement_count: 0 },
              write_context: { write_token: tok('u'), capabilities: { 'batch.update': true }, blocked_reasons: [] },
            };
            const mUpdate = sbB.mount(RB.createElement(EditorHost, {
              creating: false, source: { meta: { source: 'production' }, data: existingBatch },
              command: cmdB, onClose() {}, onCommitted() {},
            }));
            assert.equal(nonStringDecInputs.length, 0, 'R7-OD-20b: original.fields.quantity is compared directly as number without parseDecimalText');
            // BaseFields in update mode: [0]=business_code(readOnly), [1]=plan_code(readOnly), [2]=part(readOnly), [3]=quantity, [4]=due_date
            const editableInputs = sbB.document.findAll(n => n.tagName === 'INPUT');
            sbB.change(editableInputs[3], '12');
            decCounts.clear(); dateCounts.clear();
            sbB.change(editableInputs[4], '2026-10-25');
            assert.equal(nonStringDecInputs.length, 0, 'R7-OD-20b: update edits never send numeric baseline into parseDecimalText');
            assert.equal(decCounts.get('12'), 1, 'R6-OD-30: final update draft parses quantity once across admitDraft + dirty check');
            assert.equal(dateCounts.get('2026-10-25'), 1, 'R6-OD-30: final update draft parses due_date once');
            sbB.submitForm(sbB.document.find(n => n.tagName === 'FORM'));
            await sbB.turns();
            assert.equal(submittedPayloads.length, 1);
            sameJson(submittedPayloads[0].payload, { fields: { quantity: 12, due_date: '2026-10-25' } }, 'R6-OD-30: update submits exact changed patch');
            assert.equal(decCounts.get('12'), 1, 'R6-OD-30: update submit reuses memoized payload (0 extra quantity parses)');
            assert.equal(dateCounts.get('2026-10-25'), 1, 'R6-OD-30: update submit reuses memoized payload (0 extra date parses)');
            mUpdate.unmount();
          }

          // R6-OD-31 & R6-OD-32: PlanGanttModel.scopeWindow zero-duration point caption + PlanDetailsUI TimeValue single-pass dateTimeWithTitle
          {
            const sbG = createSandbox({});
            const RG = sbG.ctx.React;
            sbG.ctx.__wbStubs = {
              'ResourceControls.jsx': Object.assign(controlsStub(RG), { Issues: () => null }),
              'GanttRouteList.jsx': () => null,
              'WorkbenchControls.jsx': { Pager: () => null, EmptyState: () => null },
              'PlanGantt.jsx': { PlanSegmentUI: () => null },
              'WorkbenchReferences.jsx': { errorText: e => String(e) },
            };
            const getModG = sbG.load(['WorkbenchFormat.js', 'WorkbenchTerms.js', 'FieldContract.js', 'PointContract.js', 'PointGanttModel.js', 'SegmentLaneModel.js', 'PlanGanttModel.js', 'PlanDetailsUI.jsx']);
            const FG = getModG('WorkbenchFormat.js');
            const MG = getModG('PlanGanttModel.js').default;
            const { TaskDetail } = getModG('PlanDetailsUI.jsx');
            let dateTimeCalls = 0, compactCalls = 0, withTitleCalls = 0;
            const origDateTime = FG.dateTime, origCompact = FG.compactDateTime, origWithTitle = FG.dateTimeWithTitle;
            FG.dateTime = (...a) => { dateTimeCalls++; return origDateTime(...a); };
            FG.compactDateTime = (...a) => { compactCalls++; return origCompact(...a); };
            FG.dateTimeWithTitle = (...a) => { withTitleCalls++; return origWithTitle(...a); };

            const pointInstant = '2026-10-12T08:00:00.123456';
            const zeroPlan = {
              scope: { range_start: null, range_end: null },
              plan_span: { start: pointInstant, end: pointInstant, end_inclusive: true },
              time_scope: { range_start: pointInstant, range_end: pointInstant },
            };
            const win = MG.scopeWindow(zeroPlan);
            sameJson(win, { caption: '计划时刻：2026-10-12 08:00:00.123456', text: '10-12 08:00 至 08:00' }, 'R6-OD-31: zero-duration full plan caption reuses range.startExact');
            assert.equal(dateTimeCalls, 0, 'R6-OD-31: scopeWindow invokes zero extra external dateTime calls beyond rangeParts internal formatting');

            dateTimeCalls = 0; compactCalls = 0; withTitleCalls = 0;
            const tTask = {
              task_ref: ref(710), plan_ref: ref(711), operation_ref: ref(712), batch_ref: ref(713), batch_id: 'B-713',
              sequence: 10, piece_id: null, process_label: '精磨', machine_ref: ref(714), operator_ref: ref(715), supplier_ref: null, source: 'internal',
              quantity: 5, batch_quantity: 5, quantity_reason: null, quantity_basis: 'run_admission',
              start: '2026-10-12T08:03:09.123456', end: '2026-10-12T09:30:00', occupied_segments: [],
            };
            const tData = {
              plan: { plan_ref: ref(711) },
              plan_span: { start: tTask.start, end: tTask.end, end_inclusive: false },
              time_scope: { range_start: tTask.start, range_end: tTask.end },
              scope: { range_start: null },
              resources: [{ ref: ref(714), kind: 'machine', business_code: 'M1', label: '磨床' }, { ref: ref(715), kind: 'operator', business_code: 'O1', label: '李四' }],
              tasks: [tTask],
              projections: { delivery_risks: { items: [] }, occupancy: { resources: [] }, baseline: { state: 'unavailable' } },
            };
            const tFacts = MG.prepareTasks(tData);
            const tPrep = MG.combinePrepared(tFacts, MG.prepareBaseline(tData, tFacts), MG.prepareOccupancy(tData, null));
            const mDetail = sbG.mount(RG.createElement(TaskDetail, {
              data: tData, prepared: tPrep, graph: { graph: { state: 'unavailable' } }, selected: { task: tTask, before: false },
              onSelect() {}, onRelated() {}, renderTrial: () => null, scope: {}, query: '', disabled: false,
              baselineSlice: { loading: false, error: null, request() {} }, graphSlice: { loading: false, error: null, request() {} },
            }));
            const timeNodes = sbG.document.findAll(n => n.tagName === 'TIME');
            assert.equal(timeNodes.length, 2);
            assert.equal(timeNodes[0].textContent, '2026-10-12 08:03');
            assert.equal(timeNodes[0].attributes.title, '2026-10-12 08:03:09.123456');
            assert.equal(timeNodes[1].textContent, '2026-10-12 09:30');
            assert.equal(timeNodes[1].attributes.title, '2026-10-12 09:30:00');
            assert.equal(withTitleCalls, 2, 'R6-OD-32: TimeValue calls dateTimeWithTitle once per rendered timestamp');
            assert.equal(compactCalls, 0, 'R6-OD-32: TimeValue makes 0 separate compactDateTime calls');
            assert.equal(dateTimeCalls, 0, 'R6-OD-32: TimeValue makes 0 separate dateTime/timeLabel calls');
            mDetail.unmount();
          }
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_block4_preview_session_subject_lifecycle_and_expiry_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. RunJobPanel + PreflightWorkspace:
        // (a) 17s -> 30s step-2 /runs/preview 500 keeps original 17s preview active for immediate 确认开始排产 without closing modal;
        // (b) 10s -> 30s (in-flight) -> revert to 10s cancels in-flight 30s recheck immediately and blocks late 30s overwrite.
        {
          const acceptedInputs = [];
          let fail30Preview = true, pending30Recheck = null, pending30Aborted = false;
          const base17 = {
            batch_refs: [ref(801)], start_date: '2026-10-12', end_date: '2026-10-15',
            material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip',
            completed_policy: 'keep', time_budget_seconds: 17,
          };
          const mkPref = (inRef, secs, tasks) => ({
            input_ref: inRef,
            normalized_input: { ...base17, time_budget_seconds: secs },
            selected_batch_refs: [ref(801)], chassis_batch_refs: [], effective_batch_refs: [ref(801)],
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(801), batch_id: 'B-801' }], excluded_batches: [],
            counts: { selected_tasks: tasks }, blockers: [], warnings: [],
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '8'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox, WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-b4', confirmLeave: async () => true, clearOwner() {} },
            'PreflightControls.jsx': { Reasons: () => null },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => {
                if (fail30Preview && inRef === tok('2')) {
                  throw Object.assign(new Error('30秒预览失败'), { status: 500, code: 'storage_failure' });
                }
                return { input_ref: inRef, write_context: { write_token: inRef, capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] };
              },
              accept: async (inRef, writeToken) => {
                acceptedInputs.push({ inRef, writeToken });
                return { ok: true, result: 'accepted', run_ref: ref(802), receipt_ref: tok('r'), replayed: false };
              },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchDatePickerModel.js', 'RunPresentation.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m1 = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPref(tok('1'), 17, 3), preflightOwner: null,
            onRecheck: async body => ({ data: mkPref(tok('2'), body.time_budget_seconds, 9), commit: () => true }),
            onNavigate() {},
          }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(4);
          sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间'), '30');
          await sb.turns(4);
          const confirmBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产');
          assert.equal(confirmBtn.disabled, false, 'B4: failed 30s step-2 preview leaves original 17s confirmation immediately actionable');
          sb.click(confirmBtn);
          await sb.turns(4);
          sameJson(acceptedInputs, [{ inRef: tok('1'), writeToken: tok('1') }], 'B4: direct confirm after failed 30s preview submits original 17s input_ref and write_token');
          m1.unmount();

          acceptedInputs.length = 0;
          fail30Preview = false;
          const m2 = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPref(tok('a'), 10, 4), preflightOwner: null,
            onRecheck: (body, signal) => new Promise((res, rej) => {
              signal.addEventListener('abort', () => {
                pending30Aborted = true;
                rej(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
              }, { once: true });
              pending30Recheck = () => res({ data: mkPref(tok('b'), body.time_budget_seconds, 8), commit: () => true });
            }),
            onNavigate() {},
          }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
          await sb.turns(4);
          const sel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '计算时间');
          sb.change(sel, '30');
          await sb.turns(2);
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产').disabled, true, 'B4: confirm locked while 30s recheck in flight');
          sb.change(sel, '10');
          await sb.turns(3);
          assert.equal(pending30Aborted, true, 'B4: reverting 30s -> 10s aborts in-flight 30s recheck signal');
          assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产').disabled, false, 'B4: reverting to published 10s immediately unlocks confirm');
          pending30Recheck();
          await sb.turns(4);
          assert(sb.document.body.textContent.includes('4 道工序') && !sb.document.body.textContent.includes('8 道工序'), 'B4: late 30s response never overwrites 10s');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认开始排产'));
          await sb.turns(4);
          sameJson(acceptedInputs, [{ inRef: tok('a'), writeToken: tok('a') }]);
          m2.unmount();
        }

        // 2. CalendarRangeDialog cross-generation E1 -> E2 unconfirmed + non-aborted /range/preview onStale release + unmount during confirmLeave
        {
          const released = [], signals = [];
          let resolveLatePreview = null, previewCalls = 0;
          const mkRangePrev = pRef => ({
            meta: { source: 'production' }, warnings: [],
            data: {
              preview_ref: pRef, expires_at: '2026-10-12T10:00:00',
              counts: { selected: 2, changed: 2, unchanged: 0 },
              request: { start_date: '2026-10-01', end_date: '2026-10-02', scope: 'all' },
              days: [{ date: '2026-10-01', changed: true, before: {}, after: {} }],
              write_context: { write_token: tok('w'), capabilities: { 'calendar.confirm': true }, blocked_reasons: [] },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          let resolveLeave = null;
          sb.ctx.__wbStubs = {
            'CalendarContract.js': { path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }), sameDraft: () => true, input: () => ({ day_type: 'workday' }) },
            'resource-api.js': {
              forNamespace: () => ({
                preview: (p, body, signal) => {
                  if (p.endsWith('/range/release')) { released.push(body.input.preview_ref); return Promise.resolve({ data: { released: true } }); }
                  previewCalls++;
                  signals.push(signal);
                  if (previewCalls === 1) return Promise.resolve(mkRangePrev(tok('1')));
                  return new Promise(res => { resolveLatePreview = res; });
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': {
              useDirtyGuard: () => 'cr-b4',
              confirmLeave: () => (resolveLeave ? new Promise(res => { const fn = resolveLeave; resolveLeave = null; fn(res); }) : Promise.resolve(true)),
            },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'CalendarRangeDialog.jsx']);
          const { CalendarRangeDialog } = getMod('CalendarRangeDialog.jsx');
          const e1Frozen = Object.freeze({ requestKey: 'E1' }), e2Frozen = Object.freeze({ requestKey: 'E2' });
          let activeFrozen = null, e2Abandoned = 0;
          const makeCmd = () => commandStub({
            phase: activeFrozen ? 'rejected' : 'idle', busy: false, revoked: false, unconfirmed: Boolean(activeFrozen),
            error: activeFrozen ? Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) : null,
            isUnconfirmed: () => Boolean(activeFrozen), frozen: () => activeFrozen,
            reset: () => !activeFrozen,
            abandon() { if (activeFrozen === e2Frozen) e2Abandoned++; activeFrozen = null; },
            runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {},
          });
          const m = sb.mount(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(signals[0], undefined, 'B4: CalendarRangeDialog does NOT pass AbortSignal to /range/preview');
          activeFrozen = e1Frozen;
          m.render(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          assert.equal(previewCalls, 2);
          // Switch active unconfirmed intent to E2 before E1 re-preview resolves
          activeFrozen = e2Frozen;
          m.render(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          resolveLatePreview(mkRangePrev(tok('9')));
          await sb.turns();
          sameJson(released, [tok('9')], 'B4: superseded E1 re-preview immediately releases late lease via onStale');
          assert.equal(e2Abandoned, 0, 'B4: superseded E1 re-preview MUST NOT abandon new unconfirmed E2');
          assert.equal(activeFrozen, e2Frozen);
          // Unmount while confirmLeave is suspended -> 0 ghost network calls after unmount
          let pendingLeaveResolve = null;
          resolveLeave = res => { pendingLeaveResolve = res; };
          const callsBeforeUnmount = previewCalls;
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          m.unmount();
          pendingLeaveResolve(true);
          await sb.turns();
          assert.equal(previewCalls, callsBeforeUnmount, 'B4: unmounting while confirmLeave is pending fires 0 ghost preview requests');

          // M4 + m14a: 首次预览遇名额已满不留租约；unknown error with replace_preview_ref clears lease & withdraws in normal mode / preserves replay in unconfirmed mode;
          // live back() release failure surfaces error and retains leaseRef; 放大范围遇名额已满不动这份租约，缩回原范围仍凭它替换原槽。
          // 活预览按原范围重检不会满额（服务端先扣除被替换的旧槽，calendars_preview.retain_preview），所以名额已满只出现在没有租约或换了范围的预览上。
          const rangeBodies = [];
          const capacityFull = () => Promise.reject(Object.assign(new Error('待确认的日历变更太多，这次没有算出变更内容。'), { status: 503, code: 'preview_capacity', confirmedUncommitted: false }));
          let nextRangeOutcome = capacityFull, releaseShouldFail = false;
          const sbM4 = createSandbox({});
          const RM4 = sbM4.ctx.React;
          sbM4.ctx.__wbStubs = {
            'CalendarContract.js': { path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }), sameDraft: () => true, input: () => ({ day_type: 'workday' }) },
            'resource-api.js': {
              forNamespace: () => ({
                preview: (p, body) => {
                  if (p.endsWith('/range/release')) {
                    if (releaseShouldFail) return Promise.reject(new Error('释放租约失败'));
                    return Promise.resolve({ data: { released: true } });
                  }
                  rangeBodies.push(body);
                  return nextRangeOutcome();
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(RM4),
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cr-m4', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const { CalendarRangeDialog: CRD } = sbM4.load(['shared/contract/kit.js', 'CalendarRangeDialog.jsx'])('CalendarRangeDialog.jsx');
          let m4Frozen = null, m4Replayed = 0;
          const mkM4Cmd = () => commandStub({
            phase: m4Frozen ? 'rejected' : 'idle', busy: false, revoked: false, unconfirmed: Boolean(m4Frozen),
            error: m4Frozen ? Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) : null,
            isUnconfirmed: () => Boolean(m4Frozen), frozen: () => m4Frozen,
            reset: () => !m4Frozen, abandon() { m4Frozen = null; },
            runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => { m4Replayed++; },
          });
          const mM4 = sbM4.mount(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          // (i) 首次预览就遇名额已满（503）：不发布预览、不留租约，错误可见；名额空出后再预览得到 P1，仍不带 replace_preview_ref。
          sbM4.submitForm(sbM4.document.find(n => n.tagName === 'FORM'));
          await sbM4.turns();
          assert.equal(rangeBodies[0].replace_preview_ref, undefined);
          assert(!sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'M4: 首次预览名额已满不发布预览');
          assert(sbM4.document.body.textContent.includes('待确认的日历变更太多'), 'M4: 名额已满的错误可见');
          nextRangeOutcome = () => Promise.resolve(mkRangePrev(tok('1')));
          sbM4.submitForm(sbM4.document.find(n => n.tagName === 'FORM'));
          await sbM4.turns();
          assert.equal(rangeBodies[1].replace_preview_ref, undefined, 'M4: 首次名额已满没有留下租约，下一次预览不替换');
          assert(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'P1 confirmation view open');
          assert(!sbM4.document.body.textContent.includes('待确认的日历变更太多'), 'M4: 预览成功后名额已满的错误撤下');
          // (ii) unknown error in normal mode withdraws P1, clears leaseRef, and shows error
          nextRangeOutcome = () => Promise.reject(Object.assign(new Error('预检连接中断'), { code: 'timeout', confirmedUncommitted: false }));
          sbM4.click(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sbM4.turns();
          assert.equal(rangeBodies[2].replace_preview_ref, tok('1'));
          assert(!sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'M4: unknown error in normal mode withdraws old confirmation view');
          assert(sbM4.document.body.textContent.includes('预检连接中断'), 'M4: unknown error remains visible after withdrawing preview');
          nextRangeOutcome = () => Promise.resolve(mkRangePrev(tok('2')));
          sbM4.submitForm(sbM4.document.find(n => n.tagName === 'FORM'));
          await sbM4.turns();
          assert.equal(rangeBodies[3].replace_preview_ref, undefined, 'M4: cleared leaseRef omits replace_preview_ref on next preview');
          // (iii) unknown error while unconfirmed clears leaseRef while keeping confirmation & replay
          m4Frozen = Object.freeze({ requestKey: 'M4-U' });
          mM4.render(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          nextRangeOutcome = () => Promise.reject(Object.assign(new Error('未决态重预检超时'), { code: 'timeout', confirmedUncommitted: false }));
          sbM4.click(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sbM4.turns();
          assert.equal(rangeBodies[4].replace_preview_ref, tok('2'));
          const replayBtnM4 = sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天');
          assert(replayBtnM4 && !replayBtnM4.disabled, 'M4: unknown error in unconfirmed mode preserves replay button');
          sbM4.click(replayBtnM4);
          await sbM4.turns();
          assert.equal(m4Replayed, 1);
          nextRangeOutcome = () => Promise.resolve(mkRangePrev(tok('3')));
          sbM4.click(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sbM4.turns();
          assert.equal(rangeBodies[5].replace_preview_ref, undefined, 'M4: unconfirmed unknown error cleared leaseRef');
          mM4.render(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          // (iv) live back() release failure withdraws view, surfaces error, and retains leaseRef for next replace_preview_ref
          releaseShouldFail = true;
          sbM4.click(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '返回修改范围'));
          await sbM4.turns();
          assert(!sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'm14a: back() withdraws confirmation view immediately');
          assert(sbM4.document.body.textContent.includes('释放租约失败'), 'm14a: live release failure is surfaced on edit view');
          // 释放失败后本窗仍持有 P3 的租约：放大范围遇名额已满（503，拒绝在替换之前）不动它，缩回原范围仍凭它替换原槽。
          const endDateInput = () => sbM4.document.findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'date')[1];
          sbM4.change(endDateInput(), '2026-11-30');
          nextRangeOutcome = capacityFull;
          sbM4.submitForm(sbM4.document.find(n => n.tagName === 'FORM'));
          await sbM4.turns();
          assert.equal(rangeBodies[6].input.end_date, '2026-11-30', 'M4: 放大后的范围送到服务端');
          assert.equal(rangeBodies[6].replace_preview_ref, tok('3'), 'm14a: failed release retains leaseRef for next replace_preview_ref');
          assert(!sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'M4: 放大范围遇名额已满不发布预览');
          assert(sbM4.document.body.textContent.includes('待确认的日历变更太多'), 'M4: 放大范围的名额已满错误可见');
          sbM4.change(endDateInput(), '2026-10-31');
          nextRangeOutcome = () => Promise.resolve(mkRangePrev(tok('4')));
          sbM4.submitForm(sbM4.document.find(n => n.tagName === 'FORM'));
          await sbM4.turns();
          assert.equal(rangeBodies[7].input.end_date, '2026-10-31');
          assert.equal(rangeBodies[7].replace_preview_ref, tok('3'), 'M4: 名额已满没有动原租约，缩回原范围仍凭它替换原槽');
          assert(sbM4.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认全部 2 天'), 'M4: 缩回原范围得到 P4');
          mM4.unmount();
        }

        // 3. useSubjectLifecycle + FieldWorkspace (real WorkbenchGuards + SVG focus recovery) + ProcessGroupEditor + CalibrationAdoption 404
        {
          // (a) useSubjectLifecycle state machine (boolean surface + A -> null -> A synchronous reset)
          const sbL = createSandbox({});
          const RL = sbL.ctx.React;
          const { useSubjectLifecycle } = sbL.load(['shared/session/subject-lifecycle.js'])('shared/session/subject-lifecycle.js');
          let life = null;
          function LifeHost({ sRef }) { life = useSubjectLifecycle(sRef); return null; }
          const mL = sbL.mount(RL.createElement(LifeHost, { sRef: 'sub-1' }));
          sbL.ctx.ReactDOM.flushSync(() => life.markOutOfScope());
          assert.equal(life.outOfScope, true);
          assert.equal(life.inactive, true);
          assert.equal(life.guardDirty(true, { unconfirmed: false, busy: false }), false, 'B4: out_of_scope clears draft dirty guard when idle');
          assert.equal(life.guardDirty(true, { unconfirmed: true, busy: false }), true, 'B4: out_of_scope preserves unconfirmed guard');
          // m01: sub-1 (out_of_scope) -> null -> sub-1 resets synchronously on render!
          mL.render(RL.createElement(LifeHost, { sRef: null }));
          assert.equal(life.inactive, false, 'm01: null subjectRef is never inactive');
          mL.render(RL.createElement(LifeHost, { sRef: 'sub-1' }));
          assert.equal(life.outOfScope, false, 'm01: A -> null -> A resets stale out_of_scope synchronously');
          assert.equal(life.inactive, false);
          sbL.ctx.ReactDOM.flushSync(() => life.markOutOfScope());
          assert.equal(life.outOfScope, true);
          sbL.ctx.ReactDOM.flushSync(() => life.markActive());
          assert.equal(life.outOfScope, false, 'B4: markActive returns an out_of_scope subject to active once it is read again');
          assert.equal(life.inactive, false);
          sbL.ctx.ReactDOM.flushSync(() => life.retire());
          assert.equal(life.retired, true);
          assert.equal(life.inactive, true);
          sbL.ctx.ReactDOM.flushSync(() => { life.markActive(); life.markOutOfScope(); });
          assert.equal(life.retired, true, 'B4: subject_retired is terminal for same subjectRef');
          mL.render(RL.createElement(LifeHost, { sRef: 'sub-2' }));
          assert.equal(life.retired, false, 'B4: switching subjectRef resets retired synchronously on render');
          assert.equal(life.inactive, false);
          mL.render(RL.createElement(LifeHost, { sRef: null }));
          sbL.ctx.ReactDOM.flushSync(() => life.retire());
          assert.equal(life.retired, false, 'B4: null subjectRef never retires');
          mL.unmount();

          // (b) FieldWorkspace with REAL WorkbenchGuards + SVG className.baseVal + per-taskRef scope state + native querySelector focus recovery
          const sbF = createSandbox({});
          const RF = sbF.ctx.React;
          const t1 = ref(811), t2 = ref(812), planRef = ref(810);
          let t1InScope = true, t2InScope = true, readSeq = 0;
          const mkTaskRow = (tRef, code) => ({ task_ref: tRef, operation_ref: tRef, batch_id: code, sequence: 10, process_label: '铣削' });
          const SvgButton = props => {
            const baseBtn = controlsStub(RF).Button;
            return baseBtn({
              ...props,
              children: [
                RF.createElement('svg', { key: 'ico', ref: el => { if (el) el.className = { baseVal: 'ico' }; } }),
                props.children,
              ],
            });
          };
          sbF.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + 'f'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'FieldAPI.js': {
              initial: ctx => ({ plan_ref: planRef, state: 'all', page: 1, size: 20, ...ctx }),
              list: async sc => {
                const rows = [
                  ...(t1InScope ? [mkTaskRow(t1, 'B-1')] : []),
                  ...(t2InScope ? [mkTaskRow(t2, 'B-2')] : []),
                ];
                return {
                  meta: { snapshot_ref: tok(String((++readSeq % 9) + 1)) },
                  data: {
                    plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                    scope: { plan_ref: planRef, state: 'all' },
                    summary: {}, closed_out_batches: [],
                    page: { number: 1, size: 20, total: rows.length, pages: 1 },
                    tasks: rows,
                    ...(sc.check_task_ref ? { checked_task: { task_ref: sc.check_task_ref, in_scope: sc.check_task_ref === t1 ? t1InScope : t2InScope } } : {}),
                  },
                };
              },
              command: async () => ({}),
            },
            'FieldDraftModel.js': { continuation: () => '' },
            'FieldControls.jsx': {
              Button: SvgButton, ErrorBox: controlsStub(RF).ErrorBox,
              Feedback: () => null,
            },
            'FieldFilters.jsx': () => null,
            'FieldTable.jsx': ({ tasks, onOpen }) => RF.createElement('div', null, tasks.map(t => RF.createElement('div', {
              key: t.task_ref, 'data-field-task': t.task_ref,
            }, RF.createElement('button', { onClick: () => onOpen(t.task_ref) }, '打开 ' + t.batch_id)))),
            'FieldDetail.jsx': ({ taskRef, editor, taskOutOfScope, onEdit, onDraft, onClose, onCloseEditor }) => RF.createElement('div', { 'data-detail': taskRef, 'data-out-of-scope': String(taskOutOfScope) },
              RF.createElement('div', { className: 'field-detail-heading' }, RF.createElement('button', { onClick: onClose }, '关闭详情抽屉')),
              !editor && RF.createElement('button', { onClick: () => onEdit({ taskRef, action: 'create' }) }, '新建报工'),
              editor && editor.taskRef === taskRef && RF.createElement('button', { onClick: onCloseEditor }, '取消暂存编辑'),
              editor && editor.taskRef === taskRef && RF.createElement('button', { onClick: () => onDraft({ dirty: true, values: { remark: '草稿-' + taskRef.slice(-2) } }) }, '弄脏草稿')
            ),
            'FieldFiles.jsx': () => null,
            'ResourceControls.jsx': Object.assign({}, controlsStub(RF), { Button: SvgButton, Pager: () => null }),
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchTerms.js': { current_official: '当前正式计划', historical_official: '历史计划', plan_version: v => 'v' + v },
          };
          const getModF = sbF.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/command-session.js', 'WorkbenchGuards.js', 'FieldWorkspace.jsx']);
          const GuardsF = getModF('WorkbenchGuards.js').default;
          const { FieldWorkspace } = getModF('FieldWorkspace.jsx');
          let fPrompts = 0;
          const unsubF = GuardsF.subscribe(p => { if (p) { fPrompts++; GuardsF.resolvePrompt(p.id, true); } });
          const mF = sbF.mount(RF.createElement(FieldWorkspace, { initialContext: {}, onNavigate() {} }));
          await sbF.turns(4);
          // 1) Open T1, start & cancel editor while in-scope -> focusAfterEditorClose focuses [data-field-task=t1] button across SVG icons!
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-1'));
          await sbF.turns(2);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新建报工'));
          await sbF.turns(2);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑'));
          await sbF.turns(3);
          assert.equal(sbF.document.activeElement && sbF.document.activeElement.textContent, '打开 B-1', 'M6: closing in-scope editor returns focus to matching [data-field-task] button across SVG icons');
          // Now start editor on T1 again, make dirty draft -> refresh moves T1 out_of_scope -> switch to viewing clean T2:
          // T1 retained draft keeps taskOutOfScope=true so GuardsF.hasDirty() stays false!
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新建报工'));
          await sbF.turns(2);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '弄脏草稿'));
          await sbF.turns(2);
          assert.equal(GuardsF.hasDirty(), true);
          t1InScope = false;
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
          await sbF.turns(4);
          assert.equal(GuardsF.hasDirty(), false, 'M5: out_of_scope T1 clears dirty guard');
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-2'));
          await sbF.turns(3);
          assert.equal(GuardsF.hasDirty(), false, 'M5: switching from out_of_scope T1 to clean T2 keeps retained T1 out_of_scope (hasDirty === false)');
          // 2) Make T2 dirty, put T1 back in scope to switch to T1, then move both T1 & T2 out_of_scope on refresh:
          //    clicking 取消暂存编辑 on out_of_scope T1 triggers 0 prompts, keeps T2 retained dirty guard alive (T2 was not checked_task so its retained draft stays guarded),
          //    and with empty table returns focus to [data-field-refresh] toolbar button!
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新建报工'));
          await sbF.turns(2);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '弄脏草稿'));
          await sbF.turns(2);
          assert.equal(GuardsF.hasDirty(), true);
          t1InScope = true;
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
          await sbF.turns(4);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-1'));
          await sbF.turns(2);
          t1InScope = false; t2InScope = false;
          fPrompts = 0;
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
          await sbF.turns(4);
          sbF.click(sbF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑'));
          await sbF.turns(3);
          assert.equal(fPrompts, 0, 'B4: closing out_of_scope T1 editor triggers 0 confirmLeave prompts');
          assert.equal(GuardsF.hasDirty(), true, 'B4: T2 retained draft guard remains intact after closing T1');
          assert.equal(sbF.document.activeElement && sbF.document.activeElement.hasAttribute('data-field-refresh'), true,
            'M6: closing out_of_scope editor with empty table returns focus to [data-field-refresh] toolbar button without SVG crash');
          unsubF();
          mF.unmount();

          // (c) ProcessGroupEditor subjectRetired=true (with disabled=false): locks group edits/check/save, keeps Modal close & 关闭 button unlocked!
          const sbPG = createSandbox({});
          const RPG = sbPG.ctx.React;
          sbPG.ctx.ReactDOM.createPortal = x => x;
          sbPG.ctx.__wbStubs = {
            'ProcessAPI.js': { stagePreview: async () => ({}) },
            'ProcessContract.js': { sourceLabel: String, stageLabel: String, workflowStateLabel: String, valueText: String, groupIndex: () => new Map(), groupCycle: () => '' },
            'ResourceControls.jsx': controlsStub(RPG),
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchFormat.js': { dateTime: String, instant: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: { merged: '整段合并' } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'pg-b4', confirmLeave: async () => true },
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessSourceEditor.jsx': { ProcessSourcePicker: () => null },
          };
          const getPG = sbPG.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessGroupEditor.jsx']);
          const { ProcessGroupEditor: PGE } = getPG('ProcessGroupEditor.jsx');
          const { useWriteBasis } = getPG('shared/session/write-basis.js');
          const pgPart = {
            meta: { source: 'production', snapshot_ref: tok('1') },
            data: { ref: ref(820), business_code: 'P-820', label: '齿轮', write_context: { write_token: tok('w'), capabilities: { 'process.groups_confirm': true }, blocked_reasons: [] }, workflow: { stage: 'hours', ready: false, route: { state: 'confirmed' }, source: { state: 'confirmed' }, hours: { state: 'unconfirmed' } }, operations: [], external_groups: [] },
          };
          const PGHost = props => RPG.createElement(PGE, { ...props, basis: useWriteBasis(props.command.ledger, pgPart) });
          let pgClosed = 0;
          const mPG = sbPG.mount(RPG.createElement(PGHost, {
            command: commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, replay: async () => {}, submit: async () => {} }),
            guardOwner: 'pg-b4', disabled: false, subjectRetired: true, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose: () => { pgClosed++; },
          }));
          const pgModal = sbPG.document.find(n => n.attributes['data-modal'] === '管理外协段');
          assert.equal(pgModal.attributes['data-locked'], 'false', 'B4: subjectRetired MUST NOT lock ProcessGroupEditor Modal');
          assert.equal(sbPG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增外协段').disabled, true);
          assert.equal(sbPG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检外协段').disabled, true);
          const pgCloseBtn = sbPG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭');
          assert(pgCloseBtn && !pgCloseBtn.disabled, 'B4: ProcessGroupEditor footer shows enabled 关闭 when subjectRetired');
          sbPG.click(pgCloseBtn);
          assert.equal(pgClosed, 1);
          mPG.unmount();

          // (d) CalibrationAdoption 404 entity_not_found -> recoverable inactive/out_of_scope (locks inputs/inspect/submit, keeps 刷新所选模板 & 关闭 enabled,
          //     a failed list read (404) is only an error, the host answering inScope=false marks out_of_scope, recovers on an in-scope stageRefresh)
          const sbC = createSandbox({});
          const RC = sbC.ctx.React;
          let failPreview404 = true, stageRefreshMode = 'ok';
          sbC.ctx.__wbStubs = {
            'ResourceControls.jsx': controlsStub(RC),
            'CalibrationControls.jsx': { text: String, amount: String, unitHours: String },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-b4', confirmLeave: async () => true },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { outcomes: { stale: '已过期', done: x => x } },
            'CalibrationAdoptionAPI.js': {
              binding: s => ({ ref: s.template_operation_ref }), input: d => d,
              preview: async () => {
                if (failPreview404) throw Object.assign(new Error('模板已不在筛选范围'), { status: 404, code: 'entity_not_found', confirmedUncommitted: true });
                return { suggestion: { template_operation_ref: ref(830) }, validation: { can_adopt: true, issues: [] }, samples: [], write_context: { write_token: tok('c'), expires_at: null } };
              },
              adopt: async () => ({}),
            },
          };
          const getModC = sbC.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'CalibrationAdoptionState.js', 'CalibrationAdoptionControls.jsx']);
          const { useSession: useCalSess } = getModC('CalibrationAdoptionState.js');
          const { Dialog: CalDlg } = getModC('CalibrationAdoptionControls.jsx');
          let calSess = null;
          const calDet0 = { suggestion: { template_operation_ref: ref(830), template_snapshot: tok('s'), part_no: 'P-830', sequence: 10, operation_label: '磨', template_revision: 1, old_unit_hours: 1, suggested_unit_hours: 0.8, sample_count: 3, excluded_count: 0 }, samples: [] };
          // 同真实宿主（CalibrationWorkspace.stageRefresh）：仍在筛选里时 commit 落到页面，换上同票读到的新详情对象；
          // 离开筛选且还没有确收的回执时不落页面，详情原样不动。
          function CalHost() {
            const [calDet, setCalDet] = RC.useState(calDet0);
            calSess = useCalSess({
              selected: ref(830), detail: calDet, loading: false, stale: false,
              onStageRefresh: async () => {
                if (stageRefreshMode === 'list404') throw Object.assign(new Error('统计范围不存在'), { status: 404, code: 'entity_not_found' });
                if (stageRefreshMode === 'outOfScope') return { inScope: false, commit: () => assert.fail('还没有确收的回执：离开筛选不落页面') };
                return { inScope: true, commit: () => { setCalDet({ ...calDet0 }); return true; } };
              },
            });
            return calSess.open ? RC.createElement(CalDlg, { session: calSess, detail: calDet, loading: false, stale: false }) : null;
          }
          const mC = sbC.mount(RC.createElement(CalHost));
          sbC.ctx.ReactDOM.flushSync(() => calSess.openDialog());
          sbC.change(sbC.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), '校准采用');
          sbC.change(sbC.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人'), '张工');
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '检查是否可采用'));
          await sbC.turns(3);
          assert.equal(calSess.inactive, true, 'B4: 404 adopt-preview marks CalibrationAdoption inactive');
          assert.equal(sbC.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因').disabled, true);
          assert.equal(sbC.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人').disabled, true);
          assert.equal(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '检查是否可采用').disabled, true);
          const calRefreshBtn = sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板');
          assert.equal(calRefreshBtn.disabled, false, 'B4: 刷新所选模板 stays enabled during inactive');
          sbC.click(calRefreshBtn);
          await sbC.turns(3);
          assert.equal(calSess.inactive, false, 'B4: successful 刷新所选模板 recovers CalibrationAdoption from inactive');
          assert.equal(sbC.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因').disabled, false);
          // A failed list read (404) does NOT mark inactive: parent detail stays intact, error is shown, and 检查是否可采用 stays enabled!
          stageRefreshMode = 'list404';
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板'));
          await sbC.turns(3);
          assert.equal(calSess.inactive, false, 'M3: a list 404 does not mark template out_of_scope');
          assert(sbC.document.body.textContent.includes('统计范围不存在'), 'M3: the list 404 error is displayed inside modal');
          assert.equal(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '检查是否可采用').disabled, false, 'M3: a list 404 preserves parent detail and keeps inspect enabled');
          // The host answering inScope=false (template left the filter) marks inactive without landing the page, and shows no error.
          stageRefreshMode = 'outOfScope';
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板'));
          await sbC.turns(3);
          assert.equal(calSess.inactive, true, 'M3: inScope=false marks CalibrationAdoption inactive');
          assert.equal(calSess.error, null, 'M3: leaving the filter is not reported as an error');
          // 离开筛选后关窗：开窗资格随之失效，重开不会弹出一扇不能预检的窗。
          assert.equal(calSess.openReason, '所选模板已不在当前筛选结果里，请刷新列表后重新选择。', '离开筛选：开窗资格给出原因');
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭'));
          await sbC.turns(3);
          assert.equal(calSess.open, false, '离开筛选后可以直接关窗');
          sbC.ctx.ReactDOM.flushSync(() => calSess.openDialog());
          await sbC.turns(3);
          assert.equal(calSess.open, false, '离开筛选后 openDialog 不开窗');
          mC.unmount();
        }

        // 4. Expired write_context.expires_at dual-locks acknowledged checkbox + non-unconfirmed confirm button (BatchForms.Preview & BatchFiles), while keeping unconfirmed replay open
        {
          const sbE = createSandbox({});
          const RE = sbE.ctx.React;
          sbE.ctx.__wbStubs = {
            'BatchAPI.js': {
              importPreview: async () => ({
                data: {
                  preview_ref: tok('p'), can_confirm: true, count: 1,
                  rows: [], deleted: [], warnings: [], expires_at: '2020-01-01T00:00:00Z',
                  write_context: { write_token: tok('w'), expires_at: '2020-01-01T00:00:00Z', capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] },
                },
              }),
            },
            'resource-contract.js': { fieldErrors: () => [] },
            'ResourceControls.jsx': controlsStub(RE),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'be-b4', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, hours: String, date: String },
            'WorkbenchTerms.js': { download_started: String, operation_sources: {}, execution_states: {}, batch_priorities: {}, ready_statuses: {}, batch_statuses: {} },
            'WorkbenchControls.jsx': { Pager: () => null },
          };
          const getModE = sbE.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchContract.js', 'BatchControls.jsx', 'BatchForms.jsx', 'BatchFiles.jsx']);
          const { Preview: BatchPreview } = getModE('BatchForms.jsx');
          const BatchFiles = getModE('BatchFiles.jsx').default;
          const idleCmd = commandStub({ phase: 'idle', busy: false, refreshing: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const deleteRow = (n, code) => ({ entity_ref: ref(n), before: { business_code: code, relationships: { part_no: 'P1', material_requirement_count: 0 }, fields: {}, operations: [] }, after: null });
          const expiredDeletePrev = {
            operation: 'batch.bulk_confirm', action: 'delete', preview_ref: tok('d'),
            rows: [deleteRow(840, 'B-DEL'), deleteRow(841, 'B-DEL2')],
            warnings: [], can_confirm: true, expires_at: '2020-01-01T00:00:00Z',
            write_context: { write_token: tok('w'), expires_at: '2020-01-01T00:00:00Z', capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] },
          };
          // 单条删除只留危险色的「确认删除」，没有重复勾选；一次删多个批次仍要先勾选核对。
          const singleDeletePrev = { ...expiredDeletePrev, rows: [deleteRow(840, 'B-DEL')], expires_at: '2999-01-01T00:00:00Z', write_context: { ...expiredDeletePrev.write_context, expires_at: '2999-01-01T00:00:00Z' } };
          const mSingle = sbE.mount(RE.createElement(BatchPreview, { action: 'bulk_confirm', preview: singleDeletePrev, confirmable: true, loading: false, error: null, command: idleCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          assert(!sbE.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), 'B4: single batch delete has no acknowledgement checkbox');
          assert(sbE.document.find(n => n.attributes['data-modal'] === '确认删除批次 B-DEL'), 'B4: single batch delete names the batch in the title');
          assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除').disabled, false, 'B4: single batch delete confirms with the danger button directly');
          mSingle.unmount();
          const mDel = sbE.mount(RE.createElement(BatchPreview, { action: 'bulk_confirm', preview: expiredDeletePrev, confirmable: true, loading: false, error: null, command: idleCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          assert.equal(sbE.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox').disabled, true, 'B4: expired BatchForms.Preview disables acknowledged checkbox');
          assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除').disabled, true, 'B4: expired BatchForms.Preview disables confirm delete button');
          const unconfCmd = { ...idleCmd, phase: 'rejected', unconfirmed: true, isUnconfirmed: () => true, frozen: () => ({ requestKey: 'del-u' }) };
          mDel.render(RE.createElement(BatchPreview, { action: 'bulk_confirm', preview: expiredDeletePrev, confirmable: true, loading: false, error: null, command: unconfCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除').disabled, false, 'B4: unconfirmed BatchForms.Preview keeps replay enabled despite expired write_context');
          mDel.unmount();

          // 批次文件用宿主的列表票（真实 useSnapshotTicket）；本例预检直接用父查询的票，不应续票。
          const { useSnapshotTicket } = getModE('shared/session/query.js');
          function ImportHost() {
            const ticket = useSnapshotTicket(tok('s'), async () => { throw new Error('B4: 本例不应续票'); });
            return RE.createElement(BatchFiles, { mode: 'import', scope: {}, selected: [], ticket, command: idleCmd, onClose() {}, onCommitted() {} });
          }
          const mImp = sbE.mount(RE.createElement(ImportHost));
          await sbE.turns(2);
          sbE.change(sbE.document.find(n => n.tagName === 'SELECT'), 'replace');
          await sbE.turns(2);
          const fileInput = sbE.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sbE.ctx.ReactDOM.flushSync(() => sbE.handlers(fileInput).onChange({ target: { files: [{ name: 'b.xlsx', size: 128 }], value: 'b.xlsx' } }));
          await sbE.turns(2);
          sbE.click(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
          await sbE.turns(3);
          assert.equal(sbE.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox').disabled, true, 'B4: expired BatchFiles replace preview disables acknowledged checkbox');
          assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认导入').disabled, true, 'B4: expired BatchFiles replace preview disables confirm import button');
          mImp.unmount();
        }

        // 5. R2 Core Regressions (R2-M1 / R2-M2 / R2-M3):
        // ① ProcessDetail shared detail basis loadFailed across stage switch (source 503 -> hours 0 commands -> refresh+accept unlocks T2)
        {
          const pRef = ref(901), op1 = ref(902), ot1 = ref(903);
          let detailShouldFail = true, pKeySeq = 0;
          const cmdSubmits = [];
          const mkProcPart = token => ({
            meta: { source: 'production', snapshot_ref: token },
            warnings: [],
            data: {
              ref: pRef, business_code: 'P-901', label: '主轴',
              fields: { route_raw: '10: 车削', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1 },
              issues: [], external_groups: [], supplier_candidates: {},
              operations: [{
                ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
                op_type_ref: ot1, op_type_label: '车削', op_type_category: 'internal', supplier_ref: null, supplier_label: null,
                external_group_ref: null, external_days_source: null,
                setup_hours: 1, unit_hours: 2, external_days: null,
                confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
                issues: [], pending: null,
              }],
              workflow: {
                stage: 'source', ready: false,
                route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' },
                source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' },
                hours: { state: 'unconfirmed', confirmed_at: null },
              },
              write_context: { write_token: token, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++pKeySeq).toString(16).padStart(48, '0') },
            'ProcessContract.js': { workflowStateLabel: () => '待确认', stageLabel: s => s, groupIndex: () => new Map(), groupCycle: () => '', sourceLabel: s => s, valueText: v => String(v ?? '') },
            'ProcessAPI.js': {
              detail: async () => {
                if (detailShouldFail) throw Object.assign(new Error('详情服务503'), { status: 503, code: 'service_unavailable' });
                return mkProcPart(tok('2'));
              },
              command: async (_k, action, _r, body) => {
                cmdSubmits.push({ action, write_token: body.write_token });
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { number: 1, size: 50, total: 0 } }, warnings: [] }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ProcessControls.jsx': () => null,
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessRouteEntry.jsx': () => null,
            'ProcessFileActions.jsx': () => null,
            'ProcessGroupEditor.jsx': () => null,
            'ProcessOpTypeCreate.jsx': () => null,
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: {}, op_type_categories: {} },
            'WorkbenchFormat.js': { dateTime: String, instant: String, number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js',
            'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/subject-lifecycle.js', 'shared/session/query.js',
            'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx', 'ProcessDetail.jsx',
          ]);
          const { ProcessDetail } = getMod('ProcessDetail.jsx');
          const m = sb.mount(R.createElement(ProcessDetail, { partRef: pRef, initialDetail: mkProcPart(tok('1')), onClose() {}, onCommitted() {} }));
          await sb.turns(2);
          const panelOf = stage => sb.document.find(n => n.attributes && n.attributes.role === 'tabpanel' && String(n.attributes.id || '').endsWith('-' + stage));
          sb.click(panelOf('source').find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && String(n.className || '').includes('stp') && n.textContent.includes('工时定额')));
          await sb.turns(2);
          const hoursSaveBtn = panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '保存工时');
          assert.equal(hoursSaveBtn.disabled, true, 'R2-M1: source refresh 503 disables hours save button via the shared detail basis loadFailed');
          assert.equal(hoursSaveBtn.attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(hoursSaveBtn).onClick({ preventDefault() {} }));
          await sb.turns(2);
          assert.equal(cmdSubmits.length, 0, 'R2-M1: native/direct save trigger issues 0 commands while the detail basis loadFailed');
          detailShouldFail = false;
          // 工时草稿没改过：刷新读到的资料零冲突，直接接纳为新基线（不出「采用最新资料」核对），同时解除读取失败锁。
          sb.click(panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns(3);
          assert(!panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), 'R2-M1: an unchanged draft adopts the refresh without a review');
          const unlockedSaveBtn = panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '保存工时');
          assert.equal(unlockedSaveBtn.disabled, false, 'R2-M1: successful refresh clears the detail basis loadFailed and unlocks save');
          sb.click(unlockedSaveBtn);
          await sb.turns(3);
          assert.equal(cmdSubmits.length, 1);
          assert.equal(cmdSubmits[0].write_token, tok('2'), 'R2-M1: unlocked hours save submits new write_token T2');
          m.unmount();
        }

        // ② Global ResourceCalendar + CalendarDayDialog stale token across close/reopen & OperatorCalendarPanel T1 -> T2 refresh unlock
        {
          // (a) Global ResourceCalendar + CalendarDayDialog
          let calKeySeq = 0;
          const calSubmits = [];
          const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];
          const dayRow = {
            date: '2026-10-10', day: 10, weekday: 6, is_today: false, is_weekend: true, explicit: true,
            default_periods: periods,
            effective: { is_working: true },
            fields: { type: 'work', hours: 8, periods, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note: '' },
            write_context: { write_token: tok('1'), capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
          };
          const sbG = createSandbox({});
          const RG = sbG.ctx.React;
          sbG.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++calKeySeq).toString(16).padStart(48, '0') },
            'resource-api.js': {
              forNamespace: () => ({
                query: async () => ({
                  meta: { snapshot_ref: tok('m') }, warnings: [],
                  data: {
                    year: 2026, month: 10, as_of: '2026-10-10T08:00:00', previous_month: null, next_month: null,
                    default_periods: periods,
                    stats: { work_days: 1, configured: 1, overrides: 0, weekend_rest: 0 },
                    days: [dayRow],
                  },
                }),
                command: async (_k, action, _r, body) => {
                  calSubmits.push({ action, write_token: body.write_token });
                  throw Object.assign(new Error('写入依据已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(RG),
            'CalendarFields.jsx': { Fields: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { outcomes: { stale: '数据已过期' }, personal_calendar: '个人日历', data_as_of: String, refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', op_type_categories: {}, merge_modes: {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'CalendarDefaultsDialog.jsx': () => null,
            'CalendarRangeDialog.jsx': () => null,
          };
          const getModG = sbG.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkPeriods.js', 'resource-contract.js',
            'CalendarContract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/query.js', 'CalendarDayDialog.jsx', 'ResourceCalendar.jsx',
          ]);
          const { ResourceCalendar } = getModG('ResourceCalendar.jsx');
          const mG = sbG.mount(RG.createElement(ResourceCalendar, {
            admittedContext: { month: '2026-10' }, onOpenFile() {},
            summaryState: { loading: false, error: null, result: null, reloadAndWait: async () => {} },
          }));
          await sbG.turns(3);
          sbG.click(sbG.document.find(n => n.attributes && n.attributes['data-calendar-date'] === '2026-10-10'));
          await sbG.turns(2);
          sbG.submitForm(sbG.document.find(n => n.tagName === 'FORM'));
          await sbG.turns(3);
          assert.equal(calSubmits.length, 1);
          assert.equal(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存配置').disabled, true);
          assert.equal(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置').disabled, true);
          // Close dialog (command.reset() clears command.stale) and reopen same day (month grid still holds tok('1'))
          sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sbG.turns(2);
          sbG.click(sbG.document.find(n => n.attributes && n.attributes['data-calendar-date'] === '2026-10-10'));
          await sbG.turns(2);
          const reopenedSave = sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存配置');
          const reopenedClear = sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置');
          assert.equal(reopenedSave.disabled, true, 'R2-M1: reopening same day with stale write_token T1 keeps 保存配置 locked');
          assert.equal(reopenedSave.attributes['data-reason'], '数据已过期');
          assert.equal(reopenedClear.disabled, true, 'R2-M1: reopening same day with stale write_token T1 keeps 清除单独设置 locked');
          sbG.submitForm(sbG.document.find(n => n.tagName === 'FORM'));
          await sbG.turns(2);
          assert.equal(calSubmits.length, 1, 'R2-M1: reopened stale day issues 0 commands');
          mG.unmount();

          // (b) Personal OperatorCalendarPanel: T1 rejected with 409 stale_write -> refresh month gets T2 -> unlocks T2
          const opRef = ref(910);
          const now = new Date(), curY = now.getFullYear(), curM = now.getMonth() + 1;
          const day1 = curY + '-' + String(curM).padStart(2, '0') + '-01';
          let opMonthToken = tok('1'), opKeySeq = 0;
          const opSubmits = [];
          const opApi = {
            query: async () => ({
              meta: { snapshot_ref: opMonthToken }, warnings: [],
              data: {
                year: curY, month: curM, operator_ref: opRef, previous_month: null, next_month: null,
                stats: { configured: 1, work_days: 1 },
                days: [{
                  date: day1, day: 1, weekday: new Date(curY, curM - 1, 1).getDay() || 7, is_today: false,
                  explicit: true, calendar_ref: ref(911), periods, day_type: 'workday',
                  efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: '', default_periods: periods,
                }],
                write_context: { write_token: opMonthToken, capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] },
              },
            }),
            preview: async () => ({}),
            command: async (_k, action, _r, body) => {
              opSubmits.push({ action, write_token: body.write_token });
              if (body.write_token === tok('1')) {
                throw Object.assign(new Error('月度写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              }
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          const sbO = createSandbox({});
          const RO = sbO.ctx.React;
          sbO.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++opKeySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => opApi },
            'ResourceControls.jsx': controlsStub(RO),
            'WorkPeriodFields.jsx': () => null,
            'WorkbenchTerms.js': { personal_calendar: '个人日历', outcomes: { stale: '已过期' }, op_type_categories: {}, merge_modes: {} },
          };
          const getModO = sbO.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkPeriods.js', 'resource-contract.js',
            'CalendarContract.js', 'OperatorCalendarContract.js', 'shared/session/command-session.js',
            'shared/session/preview-session.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js',
            'OperatorCalendarPanel.jsx',
          ]);
          const { useCommand: useOpCmd } = getModO('shared/session/command-session.js');
          const { OperatorCalendarPanel } = getModO('OperatorCalendarPanel.jsx');
          let liveOpCmd = null;
          function OpCalHost() {
            liveOpCmd = useOpCmd(opApi);
            return RO.createElement(OperatorCalendarPanel, {
              entity: { ref: opRef, business_code: 'OP-910' }, command: liveOpCmd,
              onClose() {}, reloadList: async () => {}, Feedback: () => null,
            });
          }
          const mO = sbO.mount(RO.createElement(OpCalHost));
          await sbO.turns(3);
          sbO.click(sbO.document.find(n => n.attributes && n.attributes['data-operator-calendar-date'] === day1));
          await sbO.turns(2);
          sbO.click(sbO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存这一天'));
          await sbO.turns(3);
          assert.equal(liveOpCmd.stale, true);
          assert.equal(sbO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存这一天').disabled, true, 'R2-M1: T1 409 locks 保存这一天');
          opMonthToken = tok('2');
          sbO.click(sbO.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新本月'));
          await sbO.turns(3);
          assert.equal(liveOpCmd.stale, false, 'R2-M1: refreshing month to T2 clears stale rejection');
          const daySaveT2 = sbO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存这一天');
          assert.equal(daySaveT2.disabled, false, 'R2-M1: T2 unlocks 保存这一天');
          sbO.click(daySaveT2);
          await sbO.turns(3);
          assert.equal(opSubmits.length, 2);
          assert.equal(opSubmits[1].write_token, tok('2'), 'R2-M1: unlocked save submits fresh month token T2');
          mO.unmount();
        }

        // ③ MachineDowntimePanel: initial mount read hangs -> manual reload 500 -> late initial read 200 MUST NOT unlock save or publish stale token
        {
          const mRef = ref(920);
          let resolveInitialRead = null, dtCall = 0, dtKeySeq = 0;
          const dtSubmits = [];
          const dtApi = {
            downtimes: () => {
              dtCall++;
              if (dtCall === 1) return new Promise(resolve => { resolveInitialRead = resolve; });
              return Promise.reject(Object.assign(new Error('停机刷新500'), { status: 500, code: 'internal_error' }));
            },
            command: async (_k, action, _r, body) => {
              dtSubmits.push({ action, write_token: body.write_token });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          const sbD = createSandbox({});
          const RD = sbD.ctx.React;
          sbD.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++dtKeySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => dtApi },
            'ResourceControls.jsx': controlsStub(RD),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchDatePickerModel.js': { factoryTime: v => v },
            'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} },
          };
          const getModD = sbD.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js',
            'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx',
          ]);
          const { MachineDowntimePanel } = getModD('MachineDowntimePanel.jsx');
          const mD = sbD.mount(RD.createElement(MachineDowntimePanel, {
            entity: { ref: mRef, business_code: 'M-920' }, onClose() {}, onCommitted() {},
          }));
          await sbD.turns(3);
          assert.equal(dtCall, 1, 'initial mount read started and hanging');
          const reloadBtn = sbD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录');
          assert.equal(reloadBtn.disabled, false, 'R2-M2: 读取最新记录 remains clickable while initial mount read is in flight');
          sbD.click(reloadBtn);
          await sbD.turns(3);
          assert.equal(dtCall, 2);
          assert(sbD.document.body.textContent.includes('停机刷新500'));
          // Late resolution of superseded initial read (seq 1) with token T1
          resolveInitialRead({
            meta: { snapshot_ref: tok('1') },
            data: {
              reasons: { maintenance: '保养' },
              rows: [{ ref: ref(921), start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 10:00:00', reason_code: 'maintenance', reason_detail: '旧数据', status: 'active' }],
              write_context: { write_token: tok('1'), capabilities: { 'machine.downtime_create': true }, blocked_reasons: [] },
            },
          });
          await sbD.turns(4);
          const saveDtBtn = sbD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存停机计划');
          assert.equal(saveDtBtn.disabled, true, 'R2-M2: late initial 200 does NOT clear loadFailed or unlock save');
          assert(!sbD.document.body.textContent.includes('旧数据'), 'R2-M2: late initial 200 does NOT overwrite activeResult');
          const inputs = sbD.document.findAll(n => n.tagName === 'INPUT');
          sbD.change(inputs[0], '2026-10-12T08:00:00');
          sbD.change(inputs[1], '2026-10-12T10:00:00');
          sbD.submitForm(sbD.document.find(n => n.tagName === 'FORM'));
          await sbD.turns(2);
          assert.equal(dtSubmits.length, 0, 'R2-M2: native form submit issues 0 commands after manual reload 500 + late initial 200');
          mD.unmount();
        }

        // ④ CalibrationWorkspace: closing detail while list read is in flight settles listState.loading=false on both 200 and 500;
        //    the list read asks the backend about the selected template (check_suggestion_ref) and a template that left the filter
        //    is deselected together with the new list, without any detail read.
        {
          const tplRef = ref(930);
          let pendingList = null, listCalls = 0, detailCalls = 0, inScopeNow = true;
          const checks = [], snapshots = [];
          const mkCalList = (ver, total) => ({
            meta: { snapshot_ref: tok(String(ver)), as_of: '2026-10-12T08:00:00' },
            data: {
              summary: { total, over_20_percent: 0, suggested: 1, insufficient_data: 0 },
              source_constraints: [],
              items: inScopeNow ? [{
                suggestion_ref: tplRef, template_operation_ref: tplRef,
                part_no: 'P-930', part_name: '齿轮', sequence: 10, operation_label: '车削', source: 'internal',
                old_unit_hours: 1, suggested_unit_hours: 0.8, sample_count: 5,
                deviation_percent: -20, over_20_percent: false, status: 'suggested',
              }] : [],
              page: { number: 1, size: 20, total, pages: 1 },
            },
          });
          // 后端只在带了核对编号时回答 checked_suggestion。
          const withCheck = (list, checkRef) => checkRef === null ? list
            : { ...list, data: { ...list.data, checked_suggestion: { suggestion_ref: checkRef, in_scope: inScopeNow && checkRef === tplRef } } };
          const sbCW = createSandbox({});
          const RCW = sbCW.ctx.React;
          const cwCtrl = controlsStub(RCW);
          sbCW.ctx.__wbStubs = {
            'CalibrationAPI.js': {
              initial: ctx => ({ page: 1, size: 20, sort: 'part_no', direction: 'asc', column_filters: {}, query: '', source: null, status: 'all', deviation: 'all', part_ref: null, ...(ctx && ctx.scope) }),
              sorts: { part_no: '图号' },
              facetScope: s => s,
              exportReason: () => '',
              readView: (_value, _signal, checkRef) => {
                listCalls++;
                checks.push(checkRef);
                if (pendingList) return pendingList.then(list => withCheck(list, checkRef));
                return Promise.resolve(withCheck(mkCalList(1, 5), checkRef));
              },
              detail: async () => {
                detailCalls++;
                return { meta: { snapshot_ref: tok('1') }, data: { suggestion: { suggestion_ref: tplRef, template_operation_ref: tplRef }, samples: [] } };
              },
            },
            'ResourceControls.jsx': cwCtrl,
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot(value, ready) { snapshots.push({ value, ready }); } },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchTerms.js': { data_as_of: String, outcomes: { stale: '已过期' }, operation_sources: { internal: '自制', external: '外协' } },
            'WorkbenchFormat.js': { dateTime: String, number: String, hours: String, percent: String },
            'CalibrationAdoptionAction.jsx': () => null,
            'CalibrationDetail.jsx': ({ onClose }) => RCW.createElement('button', { type: 'button', 'data-close-cal-detail': 'true', onClick: onClose }, '关闭校准详情'),
            'ProcessDetail.jsx': { ProcessDetailView: () => null },
          };
          const getModCW = sbCW.load(['shared/contract/kit.js', 'shared/session/subject-lifecycle.js', 'CalibrationControls.jsx', 'CalibrationWorkspace.jsx']);
          const { CalibrationWorkspace } = getModCW('CalibrationWorkspace.jsx');
          const mCW = sbCW.mount(RCW.createElement(CalibrationWorkspace, { initialContext: { selected: tplRef }, onNavigate() {} }));
          await sbCW.turns(4);
          assert.equal(listCalls, 1);
          assert.equal(detailCalls, 1);
          assert(sbCW.document.find(n => n.attributes && n.attributes['data-close-cal-detail'] === 'true'), 'detail open initially');

          // Case A: list read in flight -> close detail -> list resolves 200 -> loading settles to false, detail stays closed
          let resolveList2 = null;
          pendingList = new Promise(resolve => { resolveList2 = resolve; });
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据'));
          await sbCW.turns(2);
          assert(sbCW.document.find(n => n.attributes && n.attributes['data-empty'] === '正在读取校准记录'), 'list loading true while in flight');
          sbCW.click(sbCW.document.find(n => n.attributes && n.attributes['data-close-cal-detail'] === 'true'));
          await sbCW.turns(2);
          resolveList2(mkCalList(2, 9));
          pendingList = null;
          await sbCW.turns(4);
          assert(!sbCW.document.find(n => n.attributes && n.attributes['data-empty'] === '正在读取校准记录'), 'R2-M3: list 200 settles loading=false after detail closed');
          assert.equal(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据').disabled, false);
          assert(!sbCW.document.find(n => n.attributes && n.attributes['data-close-cal-detail'] === 'true'), 'R2-M3: closed detail is not reopened');
          assert.equal(detailCalls, 1, 'R2-M3: no detail fetch issued after detail was closed');

          // Case B: re-select template via real CalibrationControls.Table row button -> list read in flight -> close detail -> list rejects 500 -> loading settles to false & surfaces error without fake empty table
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看 P-930 10 车削'));
          await sbCW.turns(3);
          assert.equal(detailCalls, 2);
          let rejectList3 = null;
          pendingList = new Promise((_res, reject) => { rejectList3 = reject; });
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据'));
          await sbCW.turns(2);
          assert(sbCW.document.find(n => n.attributes && n.attributes['data-empty'] === '正在读取校准记录'), 'list loading true before 500');
          sbCW.click(sbCW.document.find(n => n.attributes && n.attributes['data-close-cal-detail'] === 'true'));
          await sbCW.turns(2);
          rejectList3(Object.assign(new Error('校准列表500'), { status: 500 }));
          pendingList = null;
          await sbCW.turns(4);
          assert(!sbCW.document.find(n => n.attributes && n.attributes['data-empty'] === '正在读取校准记录'), 'R2-M3: list 500 settles loading=false after detail closed');
          assert.equal(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据').disabled, false);
          assert(sbCW.document.body.textContent.includes('校准列表500'), 'R2-M3: list 500 error surfaced');
          assert(!sbCW.document.body.textContent.includes('当前筛选没有记录'), 'R3-m06: list 500 does not render fake empty-filter state');
          sameJson(checks, [tplRef, tplRef, tplRef], '首屏与每次刷新都带上发起读取时的所选模板请后端核对');

          // Case C: no selection -> the list read asks nothing; selected template still in the filter -> its detail is read with the list's ticket;
          // after it leaves the filter, the reload deselects it together with the new list: no detail read, and the page memory settles clean.
          const isOpen = () => Boolean(sbCW.document.find(n => n.attributes && n.attributes['data-close-cal-detail'] === 'true'));
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据'));
          await sbCW.turns(4);
          assert.equal(checks.at(-1), null, '没有所选时列表读取不核对');
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看 P-930 10 车削'));
          await sbCW.turns(3);
          assert.equal(detailCalls, 3);
          inScopeNow = false;
          sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新校准数据'));
          await sbCW.turns(4);
          assert.equal(checks.at(-1), tplRef);
          assert.equal(detailCalls, 3, '所选模板离开筛选：不发详情读取');
          assert(!isOpen(), '所选模板离开筛选：当场退选、收起详情');
          assert(!sbCW.document.find(n => n.attributes && n.attributes.role === 'alert'), '离开筛选不当错误报');
          const settled = snapshots.at(-1);
          assert(settled.ready && settled.value.selected === null, '退选后页面记忆照常落成不带所选的干净快照');
          mCW.unmount();

          // Case D: the remembered selection (page memory / review return link) already left the filter on the first read: no detail read, no detail panel.
          const mFirst = sbCW.mount(RCW.createElement(CalibrationWorkspace, { initialContext: { selected: tplRef }, onNavigate() {} }));
          await sbCW.turns(4);
          assert.equal(checks.at(-1), tplRef, '首屏带上记住的所选模板请后端核对');
          assert.equal(detailCalls, 3, '首屏所选已离开筛选：不发详情读取');
          assert(!isOpen(), '首屏所选已离开筛选：不打开详情');
          assert(snapshots.at(-1).ready && snapshots.at(-1).value.selected === null, '首屏退选后页面记忆不再卡在旧所选上');
          mFirst.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_m1_process_hours_and_create_part_keep_stale_write_token_across_dialog_close():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // R3-M1 回归（返修裁决单 4.8）：真实 command-session.js 的 useCommand + 真实宿主组件 + 真实子弹窗，
        // 只把网络层 API 换成可编排应答；锁住时按钮禁用且直接触发提交发出 0 条命令，满足权威恢复条件后才能用新票提交。
        // M1-① 工艺工时：409 后打开导出文件窗再取消，宿主 ProcessDetail 仍按命令会话登记锁住旧票 T1；刷新采用 T2 后恢复。
        {
          const pRef = ref(1001), op1 = ref(1002), ot1 = ref(1003);
          let detailToken = tok('1'), keySeq = 0;
          const submits = [];
          const mkPart = token => ({
            meta: { source: 'production', snapshot_ref: token }, warnings: [],
            data: {
              ref: pRef, business_code: 'P-1001', label: '主轴',
              fields: { route_raw: '10: 车削', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [], supplier_candidates: {},
              operations: [{
                ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
                op_type_ref: ot1, op_type_label: '车削', op_type_category: 'internal', supplier_ref: null, supplier_label: null,
                external_group_ref: null, external_days_source: null, setup_hours: 1, unit_hours: 2, external_days: null,
                confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
                issues: [], pending: null,
              }],
              workflow: {
                stage: 'hours', ready: false,
                route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' },
                source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' },
                hours: { state: 'unconfirmed', confirmed_at: null },
              },
              write_context: { write_token: token, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'ProcessAPI.js': {
              detail: async () => mkPart(detailToken),
              command: async (_k, action, _r, body) => {
                submits.push({ action, write_token: body.write_token });
                if (body.write_token === tok('1')) throw Object.assign(new Error('工时写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: pRef, stage: 'hours' } };
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { number: 1, size: 50, total: 0 } }, warnings: [] }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: e => e.message },
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessRouteEntry.jsx': () => null,
            'ProcessGroupEditor.jsx': () => null,
            'ProcessOpTypeCreate.jsx': () => null,
            'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: {}, op_type_categories: {}, download_started: String },
            'WorkbenchFormat.js': { dateTime: String, instant: String, number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'ResourceMaterialContract.js', 'shared/ui/file-input.js',
            'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
            'shared/session/subject-lifecycle.js', 'shared/session/query.js',
            'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx', 'ProcessControls.jsx', 'ProcessFileActions.jsx', 'ProcessDetail.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { ProcessDetail } = getMod('ProcessDetail.jsx');
          const m = sb.mount(R.createElement(ProcessDetail, { partRef: pRef, onClose() {}, onCommitted() {} }));
          await sb.turns(3);
          const hoursPanel = () => sb.document.find(n => n.attributes && n.attributes.role === 'tabpanel' && String(n.attributes.id || '').endsWith('-hours'));
          const button = (root, text) => root.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const setupInput = () => hoursPanel().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 换型工时');
          sb.change(setupInput(), '1.5');
          sb.click(button(hoursPanel(), '保存工时'));
          await sb.turns(3);
          assert.equal(submits.length, 1);
          assert.equal(submits[0].write_token, tok('1'));
          assert.equal(button(hoursPanel(), '保存工时').disabled, true, 'M1-①: 409 后保存工时锁住');
          // 打开导出工时定额：草稿未保存先确认放弃，宿主 openFile 调 command.reset() 擦掉拒绝态
          sb.click(button(hoursPanel(), '导出工时定额'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '放弃草稿并打开文件'));
          await sb.turns(2);
          const fileModal = sb.document.find(n => n.attributes && n.attributes['data-modal'] === '导出工时定额');
          assert(fileModal, '真实导出文件窗已打开');
          sb.click(fileModal.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sb.turns(2);
          assert(!sb.document.find(n => n.attributes && n.attributes['data-modal'] === '导出工时定额'), '导出文件窗已关闭');
          const lockedSave = button(hoursPanel(), '保存工时');
          assert.equal(lockedSave.disabled, true, 'M1-①: 取消导出文件窗后旧票 T1 的保存工时仍锁住');
          assert.equal(lockedSave.attributes['data-reason'], '当前零件资料已变化，请先刷新并采用最新资料后再保存。');
          sb.change(setupInput(), '1.5');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(button(hoursPanel(), '保存工时')).onClick({ preventDefault() {} }));
          await sb.turns(3);
          assert.equal(submits.length, 1, 'M1-①: 直接触发保存不再发出旧票 T1 命令');
          // 权威恢复：刷新读到 T2 并采用后解锁，新提交带 T2
          detailToken = tok('2');
          sb.click(button(hoursPanel(), '刷新最新资料'));
          await sb.turns(3);
          sb.click(button(hoursPanel(), '采用最新资料'));
          await sb.turns(2);
          const unlockedSave = button(hoursPanel(), '保存工时');
          assert.equal(unlockedSave.disabled, false, 'M1-①: 刷新采用 T2 后解锁保存工时');
          sb.click(unlockedSave);
          await sb.turns(3);
          assert.equal(submits.length, 2);
          assert.equal(submits[1].write_token, tok('2'), 'M1-①: 恢复后提交新票 T2');
          unsubscribe();
          m.unmount();
        }

        // M1-② 工艺新增零件：集合命令会话归宿主 ProcessWorkspace；409 后关窗放弃、重开再提交 0 条旧票 T1；刷新采用 T2 后恢复。
        {
          let listToken = tok('1');
          const submits = [];
          const createCtx = token => ({ write_token: token, capabilities: { 'process.create': true }, blocked_reasons: [] });
          const listPayload = token => ({
            meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: {
              entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
              metrics: { counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0 } },
              create_context: createCtx(token),
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + String(submits.length + 1).padStart(48, '0') },
            'ProcessAPI.js': {
              listPage: async () => listPayload(tok('1')),
              list: async () => listPayload(listToken),
              command: async (kind, action, _r, body) => {
                submits.push({ kind, action, write_token: body.write_token, input: body.input });
                if (body.write_token === tok('1')) throw Object.assign(new Error('新增依据已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: ref(1101) } };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessFileActions.jsx': () => null,
            'ProcessSupplierReassignDialog.jsx': () => null,
            'ProcessOpTypeMatchDialog.jsx': () => null,
            'ProcessDetail.jsx': () => null,
            'ProcessActionPreview.jsx': () => null,
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {} },
            'WorkbenchFormat.js': { number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js',
            'ProcessActionContract.js', 'ProcessReadView.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/query.js', 'ProcessControls.jsx', 'ProcessCollectionActions.jsx', 'ProcessWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          let prompts = 0;
          const unsubscribe = Guards.subscribe(p => { if (p) { prompts++; Guards.resolvePrompt(p.id, true); } });
          const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
          const m = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {} }));
          await sb.turns(3);
          const modal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '新增零件');
          const inModal = text => modal().find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const fill = () => {
            sb.change(modal().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '图号'), 'P-NEW');
            sb.change(modal().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '零件名称'), '新零件');
          };
          const openCreate = async () => {
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增零件' && !n.attributes['data-modal-close']));
            await sb.turns(2);
            assert(modal(), '真实新增零件弹窗已打开');
          };
          await openCreate();
          fill();
          sb.submitForm(modal().find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          assert.equal(submits.length, 1);
          assert.equal(submits[0].write_token, tok('1'));
          assert.equal(inModal('保存零件').disabled, true, 'M1-②: 409 后保存零件锁住');
          // 关窗：填写未保存通过 WorkbenchGuards.confirmLeave 确认后调 command.reset() 关闭
          sb.click(inModal('取消'));
          await sb.turns(2);
          assert(!modal(), '新增零件弹窗已关闭');
          await openCreate();
          fill();
          const reopenedSave = inModal('保存零件');
          assert.equal(reopenedSave.disabled, true, 'M1-②: 关窗重开后旧票 T1 仍锁住保存零件');
          assert.equal(reopenedSave.attributes['data-reason'], '本次未保存，请刷新资料后再试。');
          sb.submitForm(modal().find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          assert.equal(submits.length, 1, 'M1-②: 重开后直接提交表单发出 0 条重复 T1 命令');
          // 权威恢复：刷新读到 T2 并采用后解锁，新提交带 T2
          listToken = tok('2');
          sb.click(inModal('刷新最新资料'));
          await sb.turns(3);
          sb.click(inModal('采用最新资料'));
          await sb.turns(2);
          assert.equal(inModal('保存零件').disabled, false, 'M1-②: 刷新采用 T2 后解锁保存零件');
          sb.submitForm(modal().find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          assert.equal(submits.length, 2);
          assert.equal(submits[1].write_token, tok('2'), 'M1-②: 恢复后提交新票 T2');
          unsubscribe();
          m.unmount();
        }

        // 工艺页两类入口互斥：跨页精确钻取（零件定位，带工艺阶段与模板工序）按定位只读打开详情，详情没关之前不发布浏览位置快照——
        //   哪怕这个零件就在当前第 1 页，当前历史条目也保住那次定位，F5 照原定位恢复；关掉详情后照常发布。
        //   普通浏览位置恢复（read_view）带着打开的零件时与列表点开一样进可维护详情，不显示只读定位，快照照常发布。
        {
          const partRef = ref(1201), templateRef = ref(1202), snapshots = [], details = [];
          const confirmed = { state: 'confirmed' };
          const row = { ref: partRef, business_code: 'P-LOC', label: '定位零件', issues: [],
            relationships: { batch_count: 0, operation_count: 1, pending_counts: { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 } },
            workflow: { stage: 'ready', ready: true, route: confirmed, source: confirmed, hours: confirmed } };
          const listPayload = { meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: { entities: [row], page: { number: 1, size: 20, total: 1, pages: 1 }, metrics: { counts: { total: 1, route: 0, source: 0, hours: 0, ready: 1 } },
              create_context: { write_token: tok('1'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '1'.padStart(48, '0') },
            'ProcessAPI.js': { listPage: async () => listPayload, list: async () => listPayload, command: async () => { throw new Error('本场景不提交'); } },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot: (value, ready) => { if (ready) snapshots.push(JSON.parse(JSON.stringify(value))); }, usePageLocate: () => ({ unlockSidebar() {} }) },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessFileActions.jsx': () => null,
            'ProcessSupplierReassignDialog.jsx': () => null,
            'ProcessOpTypeMatchDialog.jsx': () => null,
            'ProcessDetail.jsx': props => { details.push(props); return R.createElement('button', { type: 'button', onClick: props.onClose }, '关闭零件详情'); },
            'ProcessActionPreview.jsx': () => null,
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {} },
            'WorkbenchFormat.js': { number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js',
            'ProcessActionContract.js', 'ProcessReadView.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/query.js', 'ProcessControls.jsx', 'ProcessCollectionActions.jsx', 'ProcessWorkspace.jsx',
          ]);
          const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
          const located = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {},
            admittedContext: { source: 'production', kind: 'part', entity_ref: partRef, stage: 'hours', template_operation_ref: templateRef } }));
          await sb.turns(4);
          assert.deepEqual([details.at(-1).partRef, details.at(-1).navigationReadOnly, details.at(-1).initialStage, details.at(-1).templateOperationRef],
            [partRef, true, 'hours', templateRef], '跨页精确钻取按定位只读打开详情，带上工艺阶段与模板工序');
          assert.equal(snapshots.length, 0, '精确钻取的详情没关之前不发布浏览位置快照（零件就在第 1 页也一样），当前历史条目保住那次定位');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭零件详情'));
          await sb.turns(3);
          assert.deepEqual([snapshots.length > 0, snapshots.at(-1).read_view.entity_ref], [true, null], '关掉精确钻取的详情后照常发布浏览位置');
          located.unmount();
          details.length = 0; snapshots.length = 0;
          const restored = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {},
            admittedContext: { source: 'production', kind: 'part', read_view: { scope: { query: '', page: 1, size: 20, sort: [], column_filters: {} }, selected_refs: [], entity_ref: partRef } } }));
          await sb.turns(4);
          assert.deepEqual([details.at(-1).partRef, details.at(-1).navigationReadOnly, details.at(-1).initialStage, details.at(-1).templateOperationRef],
            [partRef, false, undefined, undefined], '普通浏览位置恢复打开的零件进可维护详情，不按只读定位打开');
          assert.equal(snapshots.at(-1).read_view.entity_ref, partRef, '普通浏览位置恢复带着打开的零件照常发布快照');
          restored.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_p_process_write_basis_shares_one_ledger_across_stages_and_create_refresh():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 域 P 迁移回归（裁决单三·域 P）：真实 ProcessDetail / ProcessRouteEntry / ProcessHoursEditor / ProcessWorkspace / ProcessCollectionActions
        // + 真实 command-session.js 与 write-basis.js，只把网络层 API 换成可编排应答。
        // 读快照票与写票同一张登记表：被拒登记认实际送出的票，各阶段只看自己消费的那张票。
        const pRef = ref(2001), op1 = ref(2002), ot1 = ref(2003);
        const S1 = tok('a'), S2 = tok('b'), S3 = tok('c'), T1 = tok('1'), T2 = tok('2'), T3 = tok('3'), P1 = tok('d'), P2 = tok('e');
        const confirmed = { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
        const mkPart = ({ snap, token, sourceConfirmed = true, remark = '' }) => ({
          meta: { source: 'production', snapshot_ref: snap }, warnings: [],
          data: {
            ref: pRef, business_code: 'P-2001', label: '主轴',
            fields: { route_raw: '10: 车削', route_parsed: 'yes', remark },
            relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [], supplier_candidates: {},
            operations: [{
              ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
              op_type_ref: ot1, op_type_label: '车削', op_type_category: 'internal', supplier_ref: null, supplier_label: null,
              external_group_ref: null, external_days_source: null, setup_hours: 1, unit_hours: 2, external_days: null,
              confirmation: { source: sourceConfirmed ? confirmed : unconfirmed, hours: unconfirmed }, issues: [], pending: null,
            }],
            workflow: sourceConfirmed
              ? { stage: 'hours', ready: false, route: confirmed, source: confirmed, hours: unconfirmed }
              : { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: { state: 'locked', confirmed_at: null } },
            // 工艺归属未确认的详情没有工时写票（B5 表里真实可空的入口）。
            write_context: token === null ? null : { write_token: token, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] },
          },
        });
        const routeOk = write => ({
          meta: { source: 'production', snapshot_ref: tok('p') }, warnings: [],
          data: {
            can_confirm_route: true, counts: { operations: 1, recognized: 1, unknown: 0 }, diagnostics: [], normalized_input: '10: 铣削',
            baseline: { operation_count: 1, external_group_count: 0, has_published_template: true },
            changes: { added: [], removed: [], retained: [10], text_corrected: [], same_sequence_changed: [10] },
            operations: [{ sequence: 10, op_type_name: '铣削', op_type_ref: ot1, source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '工种默认', issues: [], pending: null }],
            affected_groups: [], write_context: { write_token: write, capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
          },
        });
        const rejected = (message, code) => Object.assign(new Error(message), { status: 409, code, confirmedUncommitted: true });
        const committed = { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: pRef } };
        async function mountDetail(part) {
          const state = { part, detailError: null, routeCalls: [], routeAnswers: [], commandCalls: [], commandBodies: [], commandAnswers: [] };
          let keySeq = 0;
          const answer = queue => { const next = queue.shift(); assert(next, '每个请求都有编排好的应答'); if (next instanceof Error) throw next; return next; };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'ProcessAPI.js': {
              detail: async () => { if (state.detailError) throw state.detailError; return JSON.parse(JSON.stringify(state.part)); },
              routePreview: async (_ref, body) => { state.routeCalls.push(body); return answer(state.routeAnswers); },
              command: async (_k, action, _r, body) => {
                state.commandCalls.push({ action, write_token: body.write_token }); state.commandBodies.push(JSON.parse(JSON.stringify(body)));
                return answer(state.commandAnswers);
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { number: 1, size: 50, total: 0 } }, warnings: [] }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: e => e.message },
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessGroupEditor.jsx': () => null,
            'ProcessOpTypeCreate.jsx': () => null,
            'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: {}, op_type_categories: {}, download_started: String },
            'WorkbenchFormat.js': { dateTime: String, instant: String, number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'ResourceMaterialContract.js', 'shared/ui/file-input.js',
            'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
            'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'ProcessRouteDraft.js',
            'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx', 'ProcessRouteEntry.jsx', 'ProcessControls.jsx', 'ProcessFileActions.jsx', 'ProcessDetail.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { ProcessDetail } = getMod('ProcessDetail.jsx');
          const m = sb.mount(R.createElement(ProcessDetail, { partRef: pRef, onClose() {}, onCommitted() {} }));
          await sb.turns(3);
          const button = (root, text) => root.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const ui = {
            button,
            hoursPanel: () => sb.document.find(n => n.attributes && n.attributes.role === 'tabpanel' && String(n.attributes.id || '').endsWith('-hours')),
            hoursInput: () => ui.hoursPanel().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 换型工时'),
            entry: () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '录入工艺路线 · P-2001'),
            routeText: () => ui.entry().find(n => n.tagName === 'TEXTAREA'),
            preflight: () => button(ui.entry(), '预检路线'),
            async openEntry() {
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '录入路线'));
              await sb.turns(2);
              assert(ui.entry(), '真实路线录入窗已打开');
            },
            close() { unsubscribe(); m.unmount(); },
          };
          return { sb, state, ui };
        }

        // ① 工时写票 T1 被拒不连坐路线：路线预检照常带详情读快照票 S1；路线确认的预检票 P1 被拒只撤下 P1，可直接用 S1 重新预检。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: T1 }));
          state.commandAnswers.push(rejected('工时写票已过期', 'stale_write'));
          sb.change(ui.hoursInput(), '1.5');
          sb.click(ui.button(ui.hoursPanel(), '保存工时'));
          await sb.turns(3);
          sameJson(state.commandCalls, [{ action: 'hours_confirm', write_token: T1 }]);
          assert.equal(ui.button(ui.hoursPanel(), '保存工时').disabled, true, '①: T1 被拒后保存工时锁住');
          await ui.openEntry();
          sb.change(ui.routeText(), '10: 铣削');
          assert.equal(ui.preflight().disabled, false, '①: 工时写票被拒不连坐路线预检');
          state.routeAnswers.push(routeOk(P1));
          sb.click(ui.preflight());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 1);
          assert.equal(state.routeCalls[0].snapshot_ref, S1, '①: 路线预检消费详情读快照票 S1');
          const save = () => ui.button(ui.entry(), '保存路线');
          assert.equal(save().disabled, false, '①: 预检通过后可保存路线');
          state.commandAnswers.push(rejected('路线预检票已过期', 'stale_write'));
          sb.click(save());
          await sb.turns(3);
          sameJson(state.commandCalls.at(-1), { action: 'route_confirm', write_token: P1 }, '①: 路线确认消费预检签出的 P1');
          assert.equal(save().disabled, true, '①: P1 被拒后撤下预检，不能再确认');
          assert.equal(ui.preflight().disabled, false, '①: P1 被拒不连坐详情读快照票，可直接重新预检');
          state.routeAnswers.push(routeOk(P2));
          sb.click(ui.preflight());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 2);
          assert.equal(state.routeCalls[1].snapshot_ref, S1);
          assert.equal(save().disabled, false, '①: 重检取得 P2 后可确认');
          state.commandAnswers.push(committed);
          sb.click(save());
          await sb.turns(3);
          sameJson(state.commandCalls.slice(-2), [{ action: 'route_confirm', write_token: P1 }, { action: 'route_confirm', write_token: P2 }], '①: P1 被拒后确认真的 POST 了 P2');
          ui.close();
        }

        // ② 路线读快照票 S1 被拒不连坐工时：工时直写仍消费详情写票 T1 并照常提交。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: T1 }));
          await ui.openEntry();
          sb.change(ui.routeText(), '10: 铣削');
          state.routeAnswers.push(rejected('零件资料已更新', 'snapshot_stale'));
          sb.click(ui.preflight());
          await sb.turns(3);
          assert.equal(state.routeCalls[0].snapshot_ref, S1);
          assert.equal(ui.preflight().disabled, true, '②: S1 被拒后路线预检锁住');
          assert.equal(ui.preflight().attributes['data-reason'], '零件资料已更新，请先点「刷新最新资料」并核对后再预检。');
          sb.click(ui.button(ui.entry(), '取消'));
          await sb.turns(2);
          sb.change(ui.hoursInput(), '1.5');
          const hoursSave = ui.button(ui.hoursPanel(), '保存工时');
          assert.equal(hoursSave.disabled, false, '②: 读快照票 S1 被拒不连坐工时直写，写票 T1 仍可用');
          state.commandAnswers.push(committed);
          sb.click(hoursSave);
          await sb.turns(3);
          sameJson(state.commandCalls, [{ action: 'hours_confirm', write_token: T1 }], '②: 工时直写照常带 T1 提交');
          ui.close();
        }

        // ③ 归属未确认的详情没有工时写票（write_context 为 null）：详情与工时编辑器照常挂载，仍允许录路线并带 S1 预检。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: null, sourceConfirmed: false }));
          await ui.openEntry();
          sb.change(ui.routeText(), '10: 铣削');
          assert.equal(ui.preflight().disabled, false, '③: 没有工时写票时仍可预检路线');
          state.routeAnswers.push(routeOk(P1));
          sb.click(ui.preflight());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 1);
          assert.equal(state.routeCalls[0].snapshot_ref, S1);
          ui.close();
        }

        // ④ 远端真改路线时，“采用最新资料”先拿新读取 B 的快照解析本地文本；B 被判过期就登记 B（不是草稿依据 A），保留文本；
        //    再刷新到 C 后可采用，依据换成 C，读快照票 S3 可预检。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: T1 }));
          await ui.openEntry();
          sb.change(ui.routeText(), '10: 铣削');
          const accept = () => ui.button(ui.entry(), '采用最新资料');
          const withExtraOp = (snap, token, remark) => {
            const p = mkPart({ snap, token, remark });
            p.data.fields.route_raw = '10: 车削；20: 磨削';
            p.data.operations.push({ ...p.data.operations[0], ref: ref(2004), sequence: 20, label: '磨削', op_type_label: '磨削' });
            return p;
          };
          state.part = withExtraOp(S2, T2, '外部加了工序 20');
          sb.click(ui.button(ui.entry(), '刷新最新资料'));
          await sb.turns(3);
          assert(accept() && accept().disabled === false, '④: 新读取 B 到达后显示核对');
          assert.equal(ui.preflight().attributes['data-reason'], '请先核对最新资料。');
          assert(!ui.button(ui.hoursPanel(), '采用最新资料'), '④: 未改动的工时页对路线窗发布的新读取直接接纳');
          state.routeAnswers.push(rejected('零件资料已更新', 'snapshot_stale'));
          sb.click(accept());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 1);
          assert.equal(state.routeCalls[0].snapshot_ref, S2, '④: 采用时拿新读取 B 的读快照票解析本地文本');
          assert.equal(ui.routeText().value, '10: 铣削', '④: 解析失败保留用户输入');
          assert(ui.entry().find(n => n.attributes && n.attributes.role === 'alert' && n.textContent === '零件资料已更新'), '④: 显示解析被拒原因');
          assert.equal(accept().disabled, true, '④: 登记的是实际送出的 B，B 不能再拿来采用');
          state.part = withExtraOp(S3, T3, '外部又改过备注');
          sb.click(ui.button(ui.entry(), '刷新最新资料'));
          await sb.turns(3);
          assert.equal(accept().disabled, false, '④: 再刷新到 C 后可采用');
          state.routeAnswers.push(routeOk(P1));
          sb.click(accept());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 2);
          assert.equal(state.routeCalls[1].snapshot_ref, S3, '④: 采用 C 时拿 S3 解析');
          assert(!accept(), '④: 采用后核对区消失');
          assert.equal(ui.routeText().value, '10: 铣削；20: 磨削', '④: 合并后保留本地改动并入远端新增工序');
          assert.equal(ui.preflight().disabled, false, '④: 依据换成 C，读快照票 S3 可用');
          state.routeAnswers.push(routeOk(P1));
          sb.click(ui.preflight());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 3);
          assert.equal(state.routeCalls[2].snapshot_ref, S3);
          ui.close();
        }

        // ⑥ 首次提交结果未知、随后刷新失败（宿主依据记为读取失败）：重放走独立入口，按原键、原票、原载荷核对。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: T1 }));
          state.commandAnswers.push(Object.assign(new Error('网络中断'), { code: 'network_error' }));
          sb.change(ui.hoursInput(), '1.5');
          sb.click(ui.button(ui.hoursPanel(), '保存工时'));
          await sb.turns(3);
          state.detailError = Object.assign(new Error('服务暂不可用'), { status: 503, code: 'service_unavailable' });
          sb.click(ui.button(ui.hoursPanel(), '刷新最新资料'));
          await sb.turns(3);
          const replaySave = ui.button(ui.hoursPanel(), '保存工时');
          assert.equal(replaySave.attributes['data-reason'], '', '⑥: 刷新失败不拦未决提交的重放入口');
          assert.equal(replaySave.disabled, false);
          state.detailError = null;
          state.commandAnswers.push(committed);
          sb.click(replaySave);
          await sb.turns(3);
          assert.equal(state.commandBodies.length, 2);
          sameJson(state.commandBodies[1], state.commandBodies[0], '⑥: 重放按原键、原票、原载荷');
          assert.equal(state.commandBodies[1].write_token, T1);
          ui.close();
        }

        // ⑤ 新增零件：新增窗刷新成功即发布到宿主 ProcessWorkspace 的列表依据；未采用就关窗，重开以宿主现值（T2 读取）为依据，
        //    不另读列表、不报刷新失败、不因 T1 被拒锁住，提交带 T2。
        {
          let listToken = T1, listReads = 0, holdList = null;
          const submits = [];
          const listPayload = token => ({
            meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: {
              entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
              metrics: { counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0 } },
              create_context: { write_token: token, capabilities: { 'process.create': true }, blocked_reasons: [] },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + String(submits.length + 1).padStart(48, '0') },
            'ProcessAPI.js': {
              listPage: async () => holdList ? holdList.promise : listPayload(T1),
              list: async () => { listReads++; return listPayload(listToken); },
              command: async (kind, action, _r, body) => {
                submits.push({ kind, action, write_token: body.write_token });
                if (body.write_token === T1) throw rejected('新增依据已过期', 'stale_write');
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: ref(2101) } };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessFileActions.jsx': () => null,
            'ProcessSupplierReassignDialog.jsx': () => null,
            'ProcessOpTypeMatchDialog.jsx': () => null,
            'ProcessDetail.jsx': () => null,
            'ProcessActionPreview.jsx': () => null,
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {} },
            'WorkbenchFormat.js': { number: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js',
            'ProcessActionContract.js', 'ProcessReadView.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/query.js', 'ProcessControls.jsx', 'ProcessCollectionActions.jsx', 'ProcessWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
          const m = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {} }));
          await sb.turns(3);
          const modal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '新增零件');
          const inModal = text => modal().find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const fill = () => {
            sb.change(modal().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '图号'), 'P-NEW');
            sb.change(modal().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '零件名称'), '新零件');
          };
          const openCreate = async () => {
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增零件' && !n.attributes['data-modal-close']));
            await sb.turns(2);
            assert(modal(), '真实新增零件弹窗已打开');
          };
          await openCreate();
          fill();
          sb.submitForm(modal().find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          sameJson(submits.map(row => row.write_token), [T1]);
          assert.equal(inModal('保存零件').disabled, true, '⑤: T1 被拒后保存零件锁住');
          listToken = T2;
          sb.click(inModal('刷新最新资料'));
          await sb.turns(3);
          assert.equal(listReads, 1);
          assert(inModal('采用最新资料'), '⑤: 刷新成功后显示核对');
          assert.equal(inModal('保存零件').attributes['data-reason'], '请先核对新读取的资料。');
          sb.click(inModal('取消'));
          await sb.turns(2);
          assert(!modal(), '⑤: 未采用就关窗');
          await openCreate();
          assert.equal(listReads, 1, '⑤: 重开不另读列表，依据持有者留在工作区');
          assert(!inModal('采用最新资料'), '⑤: 重开后以宿主现值为依据，没有待核对');
          fill();
          const reopenedSave = inModal('保存零件');
          assert.equal(reopenedSave.attributes['data-reason'], '', '⑤: 重开后不报刷新失败，也不因 T1 被拒锁住');
          assert.equal(reopenedSave.disabled, false);
          // 保存成功后父列表随即重读，宿主现值暂空：回执窗不核对、不读现值。
          holdList = {};
          holdList.promise = new Promise(resolve => { holdList.resolve = resolve; });
          sb.submitForm(modal().find(n => n.tagName === 'FORM'));
          await sb.turns(3);
          sameJson(submits.map(row => row.write_token), [T1, T2], '⑤: 重开后提交带刷新读到的 T2');
          assert(modal().textContent.includes('零件已登记，工艺资料待补齐。'), '⑤: 父列表重读期间回执窗照常显示');
          assert(!inModal('采用最新资料'), '⑤: 回执窗不拿暂空的宿主现值做核对');
          assert.equal(inModal('打开工艺详情').disabled, false);
          const pending = holdList; holdList = null; pending.resolve(listPayload(T1));
          await sb.turns(3);
          unsubscribe();
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe2_process_previews_confirm_current_preview_and_hidden_pages_adopt_once():
    """工艺各预检入口只认当前已发布预检；隐藏的阶段页与收起的路线窗对每份新读取只在到达时决定一次：接纳或留待核对；
    确认被拒的反馈不随开始重检消失，新预检发布或用户换文件才结束它。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const confirmed = { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
        const rejected = (code, status, message = '依据已过期') => Object.assign(new Error(message), { code, status, confirmedUncommitted: true, fields: [] });
        const serverError = () => Object.assign(new Error('服务暂不可用'), { code: 'internal_error', status: 500, confirmedUncommitted: false, fields: [] });
        const answer = queue => { const next = queue.shift(); assert(next, '每个请求都有编排好的应答'); if (next instanceof Error) throw next; return next; };
        const future = () => new Date(Date.now() + 600000).toISOString();
        const keyed = () => { let seq = 0; return p => p + '-' + (++seq).toString(16).padStart(48, '0'); };
        const committed = data => ({ ok: true, result: 'committed', receipt_ref: tok('r'), data });

        // 一、外协段：真实 useCommand + 真实写入依据 + 真实 ProcessGroupEditor，预检与命令都在 API 边界作答。
        //    确认资格只看当前已发布预检：P1 被拒后重检取得 P2，确认真的 POST P2；重检被判旧（零件已被删除，本体 404）撤下当前预检，普通 500 不撤。
        {
          const partRef = ref(3001), groupRef = ref(3002), S1 = tok('a'), W1 = tok('1'), W2 = tok('2'), W3 = tok('3');
          const part = {
            meta: { source: 'production', snapshot_ref: S1 }, warnings: [],
            data: {
              ref: partRef, business_code: 'P-3001', label: '齿轮', operations: [],
              external_groups: [{ ref: groupRef, start_sequence: 10, end_sequence: 20, merge_mode: 'merged', total_days: 3, supplier_ref: ref(3003), supplier_label: '外协A', remark: '', issues: [] }],
              workflow: { stage: 'hours', ready: false, route: confirmed, source: confirmed, hours: unconfirmed },
              write_context: { write_token: tok('t'), capabilities: { 'process.hours_confirm': true }, blocked_reasons: [] },
            },
          };
          const previewOf = token => ({
            meta: { source: 'production' }, warnings: [],
            data: { part_ref: partRef, action: 'groups_confirm', affected_groups: [], changes: [{ action: 'discard', before: null, after: null }],
              write_context: { write_token: token, capabilities: { 'process.groups_confirm': true }, blocked_reasons: [] } },
          });
          const previewCalls = [], previewAnswers = [], sent = [], commandAnswers = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: keyed() },
            'ProcessAPI.js': {
              stagePreview: async (_ref, action, _body, snapshot) => { previewCalls.push({ action, snapshot }); return answer(previewAnswers); },
              command: async (_kind, action, _ref, body) => { sent.push({ action, write_token: body.write_token }); return answer(commandAnswers); },
            },
            'ProcessContract.js': { sourceLabel: String, stageLabel: String, workflowStateLabel: String, valueText: String, groupIndex: rows => new Map(rows.map(r => [r.ref, r])), groupCycle: () => '' },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessSourceEditor.jsx': { ProcessSourcePicker: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/session/write-basis.js', 'shared/session/command-session.js', 'ProcessGroupEditor.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessGroupEditor } = getMod('ProcessGroupEditor.jsx');
          const api = sb.ctx.__wbStubs['ProcessAPI.js'];
          let live = null;
          function Host() {
            const command = useCommand(api);
            const basis = useWriteBasis(command.ledger, part);
            live = command;
            return R.createElement(ProcessGroupEditor, { basis, command, guardOwner: 'fe2-groups', disabled: false, subjectRetired: false, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {} });
          }
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const confirm = () => button('保存外协段');
          const preflight = async () => { sb.click(button('预检外协段')); await sb.turns(); };

          let m = sb.mount(R.createElement(Host));
          sb.click(button('解除此段'));
          previewAnswers.push(previewOf(W1));
          await preflight();
          sameJson(previewCalls, [{ action: 'groups_confirm', snapshot: S1 }]);
          assert.equal(confirm().disabled, false, '一: P1 发布后可确认');
          commandAnswers.push(rejected('stale_write', 409));
          sb.click(confirm());
          await sb.turns();
          sameJson(sent, [{ action: 'groups_confirm', write_token: W1 }], '一: 确认送出 P1 签出的写票');
          assert.equal(live.rejection.writeToken, W1);
          assert.equal(confirm().disabled, true, '一: P1 被拒后撤下，不能再确认');
          sb.click(confirm());
          await sb.turns();
          assert.equal(sent.length, 1, '一: 直接触发确认也不再发出被拒的 P1');
          assert.equal(button('预检外协段').disabled, false, '一: 写票被拒不连坐读快照票，可直接重检');
          previewAnswers.push(previewOf(W2));
          await preflight();
          sameJson(previewCalls.map(row => row.snapshot), [S1, S1]);
          assert.equal(live.rejection, null, '一: 重检发布 P2 即结束上一笔拒绝');
          assert.equal(confirm().disabled, false, '一: P2 发布后可确认');
          commandAnswers.push(committed({ part_ref: partRef }));
          sb.click(confirm());
          await sb.turns();
          sameJson(sent.map(row => row.write_token), [W1, W2], '一: P1 被拒后确认真的 POST 了 P2');
          m.unmount();

          m = sb.mount(R.createElement(Host));
          sb.click(button('解除此段'));
          previewAnswers.push(previewOf(W3));
          await preflight();
          assert.equal(confirm().disabled, false);
          previewAnswers.push(serverError());
          await preflight();
          assert.equal(confirm().disabled, false, '一: 重检 500 保留当前预检');
          previewAnswers.push(rejected('entity_not_found', 404, '这个零件已经不在了。'));
          await preflight();
          assert.equal(confirm().disabled, true, '一: 重检收到本体 404（零件已被别处删除）撤下当前预检');
          assert(sb.document.find(n => n.attributes && n.attributes.role === 'alert' && n.textContent === '这个零件已经不在了。'), '一: 撤下后保留重检的错误');
          sb.click(confirm());
          await sb.turns();
          assert.equal(sent.length, 2, '一: 被判旧的预检 0 POST');
          m.unmount();
        }

        // 二、隐藏页先决定再丢弃：归属、工时两页隐藏挂着，路线窗打开过又收起（active=false），三者共用宿主同一份详情依据。
        //    宿主发布新读取（例如别的阶段保存后回读）时，干净的页面直接接纳——依据和草稿换成新读取，差异表一次都不挂；
        //    改过草稿的页面留待核对；之后把草稿改回原值，核对照旧保留、旧依据不被沿用，采用后才换依据。
        {
          const pRef = ref(3201), op1 = ref(3202), S1 = tok('a'), S2 = tok('b'), S3 = tok('c'), T1 = tok('1'), T2 = tok('2'), T3 = tok('3');
          const mkPart = ({ snap, token, opType, label, setup, unit }) => ({
            meta: { source: 'production', snapshot_ref: snap }, warnings: [],
            data: {
              ref: pRef, business_code: 'P-3201', label: '主轴',
              fields: { route_raw: '10: ' + label, route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [],
              operations: [{
                ref: op1, sequence: 10, label, status: 'active', source: 'internal', op_type_ref: opType, op_type_label: label,
                supplier_ref: null, supplier_label: null, external_group_ref: null, external_days_source: null, setup_hours: setup, unit_hours: unit, external_days: null,
                confirmation: { source: confirmed, hours: unconfirmed }, issues: [],
              }],
              workflow: { stage: 'hours', ready: false, route: confirmed, source: confirmed, hours: unconfirmed },
              write_context: { write_token: token, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] },
            },
          });
          const part1 = mkPart({ snap: S1, token: T1, opType: ref(3203), label: '车削', setup: 1, unit: 2 });
          const part2 = mkPart({ snap: S2, token: T2, opType: ref(3204), label: '铣削', setup: 2, unit: 2 });
          const part3 = mkPart({ snap: S3, token: T3, opType: ref(3204), label: '铣削', setup: 2, unit: 3 });
          const stageCalls = [], routeCalls = [], sent = [], commandAnswers = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: keyed() },
            'ProcessAPI.js': {
              stagePreview: async (_ref, action, _body, snapshot) => { stageCalls.push({ action, snapshot }); throw serverError(); },
              routePreview: async (_ref, body) => { routeCalls.push(body.snapshot_ref); throw serverError(); },
              command: async (_kind, action, _ref, body) => { sent.push({ action, write_token: body.write_token }); return answer(commandAnswers); },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { number: 1, size: 50, total: 0 } }, warnings: [] }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessControls.jsx': () => null,
            'ProcessGroupEditor.jsx': () => null,
            'ProcessOpTypeCreate.jsx': () => null,
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
          };
          const getMod = sb.load([
            'shared/session/write-basis.js', 'shared/session/command-session.js',
            'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx', 'ProcessRouteEntry.jsx',
          ]);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessSourceEditor } = getMod('ProcessSourceEditor.jsx');
          const { ProcessHoursEditor } = getMod('ProcessHoursEditor.jsx');
          const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
          const api = sb.ctx.__wbStubs['ProcessAPI.js'];
          const noop = () => {};
          let live = null;
          // 同 ProcessDetail：宿主持有命令与详情依据，各阶段页常驻挂载，只按当前阶段显示。
          function Host({ routeActive }) {
            const command = useCommand(api);
            const basis = useWriteBasis(command.ledger, part1);
            live = basis;
            const common = { basis, command, guardOwner: 'fe2-stage', disabled: false, subjectRetired: false, onDirty: noop, onReloadPart: async () => null, reloadingPart: false };
            return R.createElement('div', null,
              R.createElement('div', { hidden: true, 'data-stage': 'source' }, R.createElement(ProcessSourceEditor, { ...common, onOverlay: noop, onResourceCommitted: noop })),
              R.createElement('div', { hidden: true, 'data-stage': 'hours' }, R.createElement(ProcessHoursEditor, { ...common, onOverlay: noop, onFileAction: noop })),
              R.createElement('div', { hidden: !routeActive, 'data-stage': 'route' }, R.createElement(ProcessRouteEntry, { ...common, active: routeActive, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose: noop })));
          }
          const stage = name => sb.document.find(n => n.attributes && n.attributes['data-stage'] === name);
          const inStage = (name, text) => stage(name).find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const setupInput = () => stage('hours').find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 换型工时');
          const unitInput = () => stage('hours').find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 单件工时');
          const routeText = () => stage('route').find(n => n.tagName === 'TEXTAREA');
          // 差异表一挂上就会新建这张表；页面随即撤下它也照样留下记录。
          const created = [], createElement = sb.document.createElement;
          sb.document.createElement = tag => { const node = createElement(tag); created.push(node); return node; };
          const diffTables = () => created.filter(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '最新资料差异').length;
          const publish = async read => { sb.ctx.ReactDOM.flushSync(() => live.publish(read)); await sb.turns(); };

          const m = sb.mount(R.createElement(Host, { routeActive: true }));
          m.render(R.createElement(Host, { routeActive: false }));
          await sb.turns();
          assert.equal(routeText().value, '10: 车削');
          created.length = 0;
          await publish(part2);
          assert.equal(diffTables(), 0, '二: 干净的隐藏页与收起的路线窗直接接纳新读取，差异表一次都没挂');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), '二: 没有留下待核对');
          assert.equal(setupInput().value, '2', '二: 工时草稿按新读取重建');
          assert(stage('source').textContent.includes('铣削'), '二: 归属草稿按新读取重建');
          assert.equal(routeText().value, '10: 铣削', '二: 收起的路线窗按新读取重建路线文字');
          sb.click(inStage('source', '保存归属'));
          await sb.turns();
          sameJson(stageCalls, [{ action: 'source_confirm', snapshot: S2 }], '二: 归属预检带新读取的读快照票');

          sb.change(setupInput(), '1.5');
          created.length = 0;
          await publish(part3);
          assert.equal(diffTables(), 1, '二: 只有改过草稿的工时页挂差异表');
          assert(inStage('hours', '采用最新资料'), '二: 工时页留待核对');
          assert(!inStage('source', '采用最新资料') && !inStage('route', '采用最新资料'), '二: 干净的归属页与路线窗照常接纳');
          assert.equal(inStage('hours', '保存工时').attributes['data-reason'], '请先核对最新资料。');
          sb.change(setupInput(), '2');
          await sb.turns();
          assert(inStage('hours', '采用最新资料'), '二: 草稿改回原值，核对仍在');
          assert.equal(inStage('hours', '保存工时').attributes['data-reason'], '请先核对最新资料。', '二: 旧依据不被沿用');
          assert.equal(diffTables(), 1);
          sb.click(inStage('hours', '采用最新资料'));
          await sb.turns();
          assert(!inStage('hours', '采用最新资料'), '二: 采用后核对消失');
          assert.equal(unitInput().value, '3', '二: 采用后草稿取新读取的值');
          m.render(R.createElement(Host, { routeActive: true }));
          await sb.turns();
          sb.click(inStage('route', '预检路线'));
          await sb.turns();
          sameJson(routeCalls, [S3], '二: 路线窗依据已换成新读取，预检带它的读快照票');
          commandAnswers.push(committed({ part_ref: pRef }));
          sb.click(inStage('hours', '保存工时'));
          await sb.turns();
          sameJson(sent, [{ action: 'hours_confirm', write_token: T3 }], '二: 采用后工时直写带新读取的写票');
          m.unmount();
        }

        // 三、定向工艺文件导入：确认被拒撤下 P1；重检取得 P2 后解组选择复位、须重新勾选，确认真的 POST P2。
        //    另一页删除零件后原窗重检收到本体 404：撤下当前预检、不能再确认；已选文件保留，可直接再预检。
        {
          const partRef = ref(3301), groupRef = ref(3302), W1 = tok('1'), W2 = tok('2'), W3 = tok('3');
          const previewOf = (token, previewRef) => ({
            meta: { source: 'production' }, warnings: [],
            data: { preview_ref: previewRef, can_confirm: true, expires_at: future(), instructions: '核对后确认。',
              affected_groups: [{ ref: groupRef }], rows: [], summary: { new: 0, update: 0, unchanged: 0, delete: 0, rejected: 0 }, write_context: { write_token: token, capabilities: {}, blocked_reasons: [] } },
          });
          const previews = [], previewAnswers = [], sent = [], commandAnswers = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: keyed() },
            'ProcessAPI.js': {
              filePreview: async (_kind, _mode, body) => { previews.push(body.get('target_ref')); return answer(previewAnswers); },
              command: async (_kind, _action, _ref, body) => { sent.push([body.write_token, body.input.preview_ref, body.input.discard_group_refs]); return answer(commandAnswers); },
            },
            'ResourceMaterialContract.js': { validateFile: async () => {}, saveDownload: () => 'route.xlsx' },
            'ProcessFilePreview.jsx': {
              ProcessFilePreview: ({ groups, onGroups, disabled }) => R.createElement('button', { 'data-groups': String(groups.length), disabled, onClick: () => onGroups([groupRef]) }, '勾选解除外协组'),
              ProcessFileReceipt: () => null,
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchReferences.jsx': { errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe2-file', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ProcessFileActions.jsx']);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          const request = { target_ref: partRef, refs: [partRef], scope: {}, snapshot_ref: tok('s'), page_size: 20 };
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const pickGroups = () => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '勾选解除外协组');
          const chooseFile = () => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name: 'route.xlsx', size: 100 }], value: 'route.xlsx' } }));
          };
          const run = async text => { sb.click(button(text)); await sb.turns(); };

          let m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onCommitted() {} }));
          chooseFile();
          previewAnswers.push(previewOf(W1, 'p1'));
          await run('开始预检');
          sameJson(previews, [partRef], '三: 定向导入按 target_ref 预检');
          assert.equal(button('确认导入').disabled, true, '三: 受影响外协组未勾选前不能确认');
          sb.click(pickGroups());
          assert.equal(button('确认导入').disabled, false);
          commandAnswers.push(rejected('stale_write', 409));
          await run('确认导入');
          sameJson(sent, [[W1, 'p1', [groupRef]]]);
          assert(!button('确认导入') && !pickGroups(), '三: P1 被拒后撤下，确认与解组选择一并收起');
          assert(sb.document.body.textContent.includes('route.xlsx'), '三: 已选文件保留');
          previewAnswers.push(previewOf(W2, 'p2'));
          await run('重新预检');
          assert.equal(pickGroups().attributes['data-groups'], '0', '三: 解组选择随新预检复位');
          assert.equal(button('确认导入').disabled, true, '三: P2 须重新勾选受影响外协组');
          sb.click(pickGroups());
          commandAnswers.push(committed({ kind: 'route', rows: [], summary: {}, affected_refs: [] }));
          await run('确认导入');
          sameJson(sent.map(row => row.slice(0, 2)), [[W1, 'p1'], [W2, 'p2']], '三: P1 被拒后确认真的 POST 了 P2');
          m.unmount();

          m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onCommitted() {} }));
          chooseFile();
          previewAnswers.push(previewOf(W3, 'p3'));
          await run('开始预检');
          sb.click(pickGroups());
          assert.equal(button('确认导入').disabled, false);
          previewAnswers.push(rejected('entity_not_found', 404, '这个零件已经不在了。'));
          await run('重新预检');
          assert(!button('确认导入'), '三: 重检收到本体 404 撤下旧预检，不能再确认');
          assert(sb.document.find(n => n.attributes && n.attributes.role === 'alert' && n.textContent === '这个零件已经不在了。'), '三: 撤下后保留重检的错误');
          assert(sb.document.body.textContent.includes('route.xlsx'), '三: 已选文件保留');
          assert.equal(button('重新预检').disabled, false, '三: 可直接再预检');
          assert.equal(sent.length, 2, '三: 被判旧的预检 0 POST');
          m.unmount();
        }

        // 四、批量删除零件：确认被判过期撤下 P1，勾选随之失效（关窗不再追问放弃核对）；下次预检先续列表读快照票；
        //    重检取得 P2 后须重新勾选，确认真的 POST P2。新增零件不经预检，直接消费列表的 create_context（见 FE-P ⑤）。
        {
          const S1 = tok('a'), S2 = tok('b'), W1 = tok('1'), W2 = tok('2'), W3 = tok('3');
          const bulkOf = (token, previewRef) => ({
            meta: { source: 'production' }, warnings: [],
            data: { preview_ref: previewRef, expires_at: future(), can_confirm: true, summary: { rejected: 0 }, rows: [],
              write_context: { write_token: token, capabilities: { 'process_bulk.confirm': true }, blocked_reasons: [] } },
          });
          const bulkSnaps = [], lists = [], bulkAnswers = [], sent = [], commandAnswers = [];
          let closed = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: keyed() },
            'ProcessAPI.js': {
              bulkPreview: async body => { bulkSnaps.push(body.snapshot_ref); return answer(bulkAnswers); },
              list: async (_kind, scope) => { lists.push(scope.snapshot_ref); return { meta: { source: 'production', snapshot_ref: S2 }, warnings: [], data: {} }; },
              command: async (_kind, _action, _ref, body) => { sent.push([body.write_token, body.input.preview_ref]); return answer(commandAnswers); },
            },
            'ProcessActionPreview.jsx': () => null,
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe2-bulk', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/session/write-basis.js', 'shared/session/command-session.js', 'ProcessCollectionActions.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessCollectionActions } = getMod('ProcessCollectionActions.jsx');
          const api = sb.ctx.__wbStubs['ProcessAPI.js'];
          const listRead = { meta: { source: 'production', snapshot_ref: S1 }, warnings: [], data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
          let live = null;
          // 宿主开窗时固定请求对象（同 ProcessWorkspace 的 dialog），每次渲染交同一份。
          const request = { mode: 'bulk', source: 'production', scope: {}, snapshot_ref: S1, page_size: 30, refs: [ref(3401)] };
          function Host() {
            const command = useCommand(api);
            live = command;
            return R.createElement(ProcessCollectionActions, {
              request,
              command, basis: useWriteBasis(command.ledger, listRead), onClose: () => { closed++; }, onCommitted() {}, onOpen() {},
            });
          }
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const run = async text => { sb.click(button(text)); await sb.turns(); };

          let m = sb.mount(R.createElement(Host));
          bulkAnswers.push(bulkOf(W1, 'p1'));
          await run('检查删除范围');
          assert.equal(button('确认删除').attributes['data-reason'], '请先核对并勾选完整删除范围。');
          sb.change(ack(), '', true);
          assert.equal(button('确认删除').disabled, false);
          commandAnswers.push(rejected('stale_write', 409));
          await run('确认删除');
          sameJson(sent, [[W1, 'p1']]);
          assert(!button('确认删除') && !ack(), '四: P1 被拒后撤下，确认与勾选一并收起');
          let releaseBulk = null;
          bulkAnswers.push(new Promise(resolve => { releaseBulk = resolve; }));
          await run('重新预检');
          assert(live.error && live.error.code === 'stale_write', '四: 开始重检不清上一笔确认的拒绝反馈');
          releaseBulk(bulkOf(W2, 'p2'));
          await sb.turns();
          assert.equal(live.error, null, '四: P2 发布才结束上一笔确认的拒绝反馈');
          sameJson(bulkSnaps, [S1, S2], '四: 确认被判过期后，下次预检先续列表读快照票');
          assert.equal(lists.length, 1);
          assert.equal(ack().checked, false, '四: 勾选只属于勾选时的那份预检');
          assert.equal(button('确认删除').attributes['data-reason'], '请先核对并勾选完整删除范围。', '四: P2 须重新勾选');
          sb.change(ack(), '', true);
          commandAnswers.push(committed({ deleted_count: 1 }));
          await run('确认删除');
          sameJson(sent, [[W1, 'p1'], [W2, 'p2']], '四: P1 被拒后确认真的 POST 了 P2');
          m.unmount();

          m = sb.mount(R.createElement(Host));
          bulkAnswers.push(bulkOf(W3, 'p3'));
          await run('检查删除范围');
          sb.change(ack(), '', true);
          commandAnswers.push(rejected('stale_write', 409));
          await run('确认删除');
          await run('取消');
          assert.equal(closed, 1, '四: 预检撤下后勾选失效，关窗不再追问放弃核对');
          assert(!sb.document.find(n => n.attributes && n.attributes['data-modal'] === '放弃批量删除核对？'));
          m.unmount();
        }

        // 五、工艺文件换文件：文件 A 确认被判过期后选择文件 B，A 的拒绝反馈立即消失、B 尚未预检；
        //    同一文件原样重检则不同：开始重检不清上一笔拒绝，新预检发布才结束它。
        //    真实 ProcessFileActions（自带真实 useCommand、发布式预检）与真实 ResourceForms.Feedback，只换网络层与外观控件。
        {
          const W1 = tok('1'), W2 = tok('2'), W3 = tok('3');
          const previewOf = (token, previewRef) => ({
            meta: { source: 'production' }, warnings: [],
            data: { preview_ref: previewRef, can_confirm: true, expires_at: future(), instructions: '核对后确认。',
              affected_groups: [], rows: [], summary: { new: 0, update: 0, unchanged: 0, delete: 0, rejected: 0 }, write_context: { write_token: token, capabilities: {}, blocked_reasons: [] } },
          });
          const uploads = [], previewAnswers = [], sent = [], commandAnswers = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: keyed() },
            'ProcessAPI.js': {
              filePreview: async (_kind, _mode, body) => { uploads.push(body.get('file').name); return answer(previewAnswers); },
              command: async (_kind, _action, _ref, body) => { sent.push([body.write_token, body.input.preview_ref]); return answer(commandAnswers); },
            },
            'ResourceMaterialContract.js': { validateFile: async () => {}, saveDownload: () => 'route.xlsx' },
            'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceDetailRelations.jsx': () => null,
            'WorkbenchReferences.jsx': { errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe3-file', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {}, outcomes: { done: verb => verb + '已完成' }, download_started: String },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceForms.jsx', 'ProcessFileActions.jsx']);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          const request = { scope: {}, snapshot_ref: tok('s'), page_size: 20, refs: [] };
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const alerts = () => sb.document.findAll(n => n.attributes && n.attributes.role === 'alert').map(n => n.textContent);
          const chooseFile = name => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name, size: 100 }], value: name } }));
          };
          const run = async text => { sb.click(button(text)); await sb.turns(); };

          const m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onCommitted() {} }));
          chooseFile('路线A.xlsx');
          previewAnswers.push(previewOf(W1, 'p1'));
          await run('开始预检');
          commandAnswers.push(rejected('stale_write', 409, '导入依据已过期，请重新预检。'));
          await run('确认导入');
          sameJson(sent, [[W1, 'p1']], '五: 确认送出文件 A 的预检票');
          sameJson(alerts(), ['导入依据已过期，请重新预检。'], '五: 文件 A 被拒的反馈显示在窗内');
          assert(button('重新预检'), '五: 文件 A 被拒后提示重新预检');
          chooseFile('路线B.xlsx');
          sameJson(alerts(), [], '五: 选择文件 B 即结束文件 A 的拒绝反馈');
          assert(button('开始预检'), '五: 换文件后回到“开始预检”，不再沿用文件 A 的拒绝');
          assert(!button('确认导入'), '五: 文件 B 尚未预检，不能确认');
          sameJson(uploads, ['路线A.xlsx'], '五: 换文件不自动上传，文件 B 尚未预检');
          previewAnswers.push(previewOf(W2, 'p2'));
          await run('开始预检');
          sameJson(uploads, ['路线A.xlsx', '路线B.xlsx'], '五: 文件 B 只上传一次');
          // 文件 B 的确认也被判过期，原样重检：开始重检不清这笔拒绝，新预检发布才结束它。
          commandAnswers.push(rejected('stale_write', 409, '导入依据已过期，请重新预检。'));
          await run('确认导入');
          let releaseRecheck = null;
          previewAnswers.push(new Promise(resolve => { releaseRecheck = resolve; }));
          await run('重新预检');
          sameJson(alerts(), ['导入依据已过期，请重新预检。'], '五: 开始重检不清文件 B 上一笔确认的拒绝反馈');
          releaseRecheck(previewOf(W3, 'p3'));
          await sb.turns();
          sameJson(alerts(), [], '五: 文件 B 的新预检发布才结束上一笔拒绝反馈');
          commandAnswers.push(committed({ kind: 'route', rows: [], summary: {}, affected_refs: [] }));
          await run('确认导入');
          sameJson(sent, [[W1, 'p1'], [W2, 'p2'], [W3, 'p3']], '五: 确认送出的依次是 A、B、B 重检后的预检票');
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_m1_calendar_day_and_field_report_keep_stale_write_token_across_close_reopen():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // R3-M1 回归（返修裁决单 4.8）：真实 command-session.js 的 useCommand + 真实宿主组件 + 真实子弹窗，
        // 只把网络层 API 换成可编排应答；锁住时按钮禁用且直接触发提交发出 0 条命令，满足权威恢复条件后才能用新票提交。
        // M1-③ 全局单日日历：整月读取的写入依据归宿主 ResourceCalendar（日窗重读成功即发布、失败也记在宿主），日窗关窗重开不丢失写票判定。
        {
          const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];
          const mkDay = (token, note) => ({
            date: '2026-10-10', day: 10, weekday: 5, is_today: false, is_weekend: true, explicit: true,
            default_periods: periods, effective: { is_working: true },
            fields: { type: 'work', hours: 8, periods, eff: 100, allowNormal: 'yes', allowUrgent: 'yes', note },
            write_context: { write_token: token, capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
          });
          const mkMonth = day => ({
            meta: { snapshot_ref: tok('m') }, warnings: [],
            data: {
              year: 2026, month: 10, as_of: '2026-10-10T08:00:00', previous_month: null, next_month: null,
              default_periods: periods, stats: { work_days: 1, configured: 1, overrides: 0, weekend_rest: 0 }, days: [day],
            },
          });
          let monthDay = null, monthFail = null, monthHold = null, keySeq = 0, summaryReloads = 0;
          const rejectTokens = new Set(), submits = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': {
              forNamespace: () => ({
                query: async () => {
                  if (monthFail) throw monthFail;
                  if (monthHold) await monthHold;
                  return sb.arrive(mkMonth(monthDay));
                },
                command: async (_k, action, _r, body) => {
                  submits.push({ action, write_token: body.write_token });
                  if (rejectTokens.has(body.write_token)) throw Object.assign(new Error('日历写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            // 现状区只标出画的是哪一天的哪份配置（备注），不出文字。
            'CalendarFields.jsx': { Fields: () => null, Policy: ({ value }) => R.createElement('span', { 'data-policy-note': value.fields.note }), fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { outcomes: { stale: '数据已过期' }, personal_calendar: '个人日历', data_as_of: String, refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', op_type_categories: {}, merge_modes: {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'CalendarDefaultsDialog.jsx': () => null,
            'CalendarRangeDialog.jsx': () => null,
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkPeriods.js', 'resource-contract.js',
            'CalendarContract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/query.js', 'CalendarDayDialog.jsx', 'ResourceCalendar.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { ResourceCalendar } = getMod('ResourceCalendar.jsx');
          const tA = tok('a'), tB = tok('b'), tT = tok('c');
          const mountCalendar = async day => {
            monthDay = day; monthFail = null;
            const host = sb.mount(R.createElement(ResourceCalendar, {
              admittedContext: { month: '2026-10' }, onOpenFile() {},
              summaryState: { loading: false, error: null, result: null, reloadAndWait: async () => { summaryReloads++; } },
            }));
            await sb.turns(3);
            return host;
          };
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const openDay = async () => {
            sb.click(sb.document.find(n => n.attributes && n.attributes['data-calendar-date'] === '2026-10-10'));
            await sb.turns(2);
            assert(sb.document.find(n => n.attributes && n.attributes['data-modal'] === '2026-10-10 · 工作日历'), '真实单日日历弹窗已打开');
          };
          const closeDay = async () => {
            sb.click(btn('取消') || btn('关闭'));
            await sb.turns(2);
            assert(!sb.document.find(n => n.attributes && n.attributes['data-modal'] === '2026-10-10 · 工作日历'), '单日日历弹窗已关闭');
          };
          const submitDay = async () => {
            sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
            await sb.turns(3);
          };
          const refreshDay = async () => { sb.click(btn('刷新最新资料')); await sb.turns(3); };

          // ① 刷新读到 B 并采用后关窗重开，打开的仍是 B，提交带 B 的写票。
          {
            submits.length = 0;
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            monthDay = mkDay(tB, 'B');
            await refreshDay();
            assert.equal(btn('保存配置').disabled, true, 'M1-③①: 读到 B 待采用时保存锁住');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③①: 待采用时直接提交发出 0 条命令');
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, false, 'M1-③①: 采用 B 后关窗重开可直接保存');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tB], 'M1-③①: 重开后提交 B 的写票，未回退到 A');
            host.unmount();
          }

          // ② 刷新读到 B 但未点采用、直接取消重开：重开直接是 B，A 的提交资格永不恢复。
          {
            submits.length = 0;
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            monthDay = mkDay(tB, 'B');
            await refreshDay();
            assert.equal(btn('保存配置').disabled, true, 'M1-③②: 读到 B 未采用时 A 的保存锁住');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③②: 未采用时直接提交发出 0 条 A 命令');
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, false, 'M1-③②: 未采用直接取消重开后打开的是 B');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tB], 'M1-③②: 重开后只会提交 B 的写票，绝不提交 A');
            host.unmount();
          }

          // ③ 刷新 503 后关窗重开仍锁住 A，保留刷新入口；刷新成功并采用后恢复。
          {
            submits.length = 0;
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            monthFail = Object.assign(new Error('日历月读503'), { status: 503, code: 'service_unavailable' });
            await refreshDay();
            await closeDay();
            await openDay();
            const save = btn('保存配置');
            assert.equal(save.disabled, true, 'M1-③③: 刷新 503 后关窗重开保存仍锁住');
            assert.equal(save.attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。');
            assert.equal(btn('清除单独设置').disabled, true, 'M1-③③: 刷新 503 后关窗重开清除仍锁住');
            assert(btn('刷新最新资料'), 'M1-③③: 保留刷新最新资料入口');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③③: 重开后直接提交发出 0 条旧票 A 命令');
            monthFail = null; monthDay = mkDay(tB, 'B');
            await refreshDay();
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            assert.equal(btn('保存配置').disabled, false, 'M1-③③: 刷新成功并采用后解锁');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tB], 'M1-③③: 恢复后提交新票 B');
            host.unmount();
          }

          // ④ A → B → A：同串票 T 被 409 拒绝后锁住；权威重读仍是 T 且内容回到 A，采用后恢复提交 T。
          {
            submits.length = 0;
            rejectTokens.add(tT);
            const host = await mountCalendar(mkDay(tT, 'A'));
            await openDay();
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tT]);
            assert.equal(btn('保存配置').disabled, true, 'M1-③④: T 被 409 拒绝后锁住');
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, true, 'M1-③④: 关窗重开 T 仍锁住');
            await submitDay();
            assert.equal(submits.length, 1, 'M1-③④: 重开后直接提交发出 0 条重复 T 命令');
            rejectTokens.delete(tT);
            monthDay = mkDay(tT, 'A');
            await refreshDay();
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            assert.equal(btn('保存配置').disabled, false, 'M1-③④: 权威重读采用同串票 T 后恢复');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tT, tT], 'M1-③④: 恢复后再次提交同串票 T');
            host.unmount();
          }

          // ⑤ 同串票 T 被 409 拒绝后，日窗重读到拒绝之后的新月读（仍是 T、内容 A），不点采用直接关窗重开：
          //    未采用前本窗旧行锁住；重开取的是新月读，同串票 T 可以直接提交。
          {
            submits.length = 0;
            rejectTokens.add(tT);
            const host = await mountCalendar(mkDay(tT, 'A'));
            await openDay();
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tT]);
            rejectTokens.delete(tT);
            monthDay = mkDay(tT, 'A');
            await refreshDay();
            assert.equal(btn('保存配置').disabled, true, 'M1-③⑤: 新月读待核对时本窗旧行仍锁住');
            await submitDay();
            assert.equal(submits.length, 1, 'M1-③⑤: 待核对时直接提交发出 0 条命令');
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, false, 'M1-③⑤: 重开取拒绝之后的新月读，同串票 T 恢复提交资格');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tT, tT], 'M1-③⑤: 重开后用新月读的同串票 T 提交');
            host.unmount();
          }

          // ⑥ 单日窗保存确收后的写后读结算：宿主重读本月与资料汇总期间，网格仍画过渡展示值且格子禁点，日窗锁住关闭、点关闭不生效；
          //    读回后日窗留着，上方现状区换成读回的这一天并提示已刷新；关窗后重开用读回月读的票提交。
          {
            submits.length = 0; summaryReloads = 0;
            const modal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '2026-10-10 · 工作日历');
            const shownNote = () => modal().find(n => n.attributes && 'data-policy-note' in n.attributes).attributes['data-policy-note'];
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            let releaseMonth = null;
            monthHold = new Promise(resolve => { releaseMonth = resolve; });
            monthDay = mkDay(tB, 'B');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tA], 'M1-③⑥: 保存带开窗时这一天的写票');
            assert.equal(summaryReloads, 1, 'M1-③⑥: 保存确收后连同资料汇总一起重读');
            const cell = sb.document.find(n => n.attributes && n.attributes['data-calendar-date'] === '2026-10-10');
            assert(cell && cell.disabled, 'M1-③⑥: 宿主重读期间网格仍画过渡展示值且格子禁点');
            assert.equal(modal().attributes['data-locked'], 'true', 'M1-③⑥: 写后读进行中日窗锁住关闭');
            assert.equal(btn('关闭').disabled, true, 'M1-③⑥: 写后读进行中关闭按钮禁用');
            sb.click(btn('关闭'));
            await sb.turns(2);
            assert(modal(), 'M1-③⑥: 写后读进行中点关闭不生效');
            assert.equal(shownNote(), 'A', 'M1-③⑥: 读回之前现状区仍是开窗时那一行');
            monthHold = null; releaseMonth();
            await sb.turns(3);
            assert(modal(), 'M1-③⑥: 读回后单日窗留着');
            assert.equal(shownNote(), 'B', 'M1-③⑥: 读回后现状区显示最新的这一天');
            assert(modal().textContent.includes('已刷新，显示最新工作日历。'), 'M1-③⑥: 读回后提示已刷新');
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, false, 'M1-③⑥: 重开后可直接保存');
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tA, tB], 'M1-③⑥: 重开后用读回月读的票提交');
            host.unmount();
          }

          // ⑦ A 上的草稿读到 B 未采用，再刷新 503：旧的「采用 B」不能复活，保存锁住并保留刷新入口；
          //    关窗重开仍锁住；再刷新成功读到 C，核对采用后才用 C 的票提交。
          {
            submits.length = 0;
            const tC = tok('d');
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            monthDay = mkDay(tB, 'B');
            await refreshDay();
            assert(btn('采用最新资料'), 'M1-③⑦: 读到 B 后显示核对');
            monthFail = Object.assign(new Error('日历月读503'), { status: 503, code: 'service_unavailable' });
            await refreshDay();
            assert(!btn('采用最新资料'), 'M1-③⑦: 再刷新 503 后旧的「采用 B」不复活');
            assert.equal(btn('保存配置').attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。', 'M1-③⑦: 再刷新 503 后保存锁住');
            await closeDay();
            await openDay();
            assert.equal(btn('保存配置').disabled, true, 'M1-③⑦: 关窗重开仍锁住');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③⑦: 重开后直接提交发出 0 条命令');
            monthFail = null; monthDay = mkDay(tC, 'C');
            await refreshDay();
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tC], 'M1-③⑦: 刷新成功并采用后用 C 的票提交');
            host.unmount();
          }
          unsubscribe();
        }

        // M1-③b 个人日历：月读归面板自己持有。同月只有别的日期变了（月票换新），当前这一天的草稿不强制采用，
        // 直接用新月票保存；当前这一天本身变了才要求先采用最新配置。
        {
          const opRef = ref(1150);
          const now = new Date(), curY = now.getFullYear(), curM = now.getMonth() + 1;
          const dateOf = d => curY + '-' + String(curM).padStart(2, '0') + '-' + String(d).padStart(2, '0');
          const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];
          const mkOpDay = (d, remark) => ({
            date: dateOf(d), day: d, weekday: new Date(curY, curM - 1, d).getDay() || 7, is_today: false,
            explicit: true, calendar_ref: ref(1150 + d), periods, day_type: 'workday',
            efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark, default_periods: periods,
          });
          let monthToken = tok('1'), remarks = ['一号', '二号'], keySeq = 0;
          const submits = [];
          const opApi = {
            query: async () => ({
              meta: { snapshot_ref: monthToken }, warnings: [],
              data: {
                year: curY, month: curM, operator_ref: opRef, previous_month: null, next_month: null,
                stats: { configured: 2, work_days: 2 }, days: [mkOpDay(1, remarks[0]), mkOpDay(2, remarks[1])],
                write_context: { write_token: monthToken, capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] },
              },
            }),
            preview: async () => ({}),
            command: async (_k, action, _r, body) => {
              submits.push({ action, write_token: body.write_token, note: body.input.fields.note });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => opApi },
            'ResourceControls.jsx': controlsStub(R),
            'WorkPeriodFields.jsx': () => null,
            'WorkbenchTerms.js': { personal_calendar: '个人日历', outcomes: { stale: '已过期' }, op_type_categories: {}, merge_modes: {} },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkPeriods.js', 'resource-contract.js',
            'CalendarContract.js', 'OperatorCalendarContract.js', 'shared/session/command-session.js',
            'shared/session/preview-session.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js',
            'OperatorCalendarPanel.jsx',
          ]);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { OperatorCalendarPanel } = getMod('OperatorCalendarPanel.jsx');
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          function OpHost() {
            return R.createElement(OperatorCalendarPanel, {
              entity: { ref: opRef, business_code: 'OP-1150' }, command: useCommand(opApi),
              onClose() {}, reloadList: async () => {}, Feedback: () => null,
            });
          }
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const noteInput = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'text');
          const refreshMonth = async () => { sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新本月')); await sb.turns(3); };
          const openFirstDay = async () => {
            const host = sb.mount(R.createElement(OpHost));
            await sb.turns(3);
            sb.click(sb.document.find(n => n.attributes && n.attributes['data-operator-calendar-date'] === dateOf(1)));
            await sb.turns(2);
            sb.change(noteInput(), '本地备注');
            return host;
          };
          {
            const host = await openFirstDay();
            remarks = ['一号', '二号改']; monthToken = tok('2');
            await refreshMonth();
            assert(!sb.document.body.textContent.includes('这一天已被修改'), 'M1-③b: 同月只有别的日期变了，不强制采用当前日草稿');
            assert.equal(noteInput().value, '本地备注', 'M1-③b: 当前日草稿原样保留');
            assert.equal(btn('保存这一天').disabled, false, 'M1-③b: 别的日期变了仍可直接保存这一天');
            sb.click(btn('保存这一天'));
            await sb.turns(3);
            sameJson(submits, [{ action: 'calendar_upsert', write_token: tok('2'), note: '本地备注' }], 'M1-③b: 用新月票提交当前日草稿');
            host.unmount();
          }
          {
            submits.length = 0; remarks = ['一号', '二号']; monthToken = tok('3');
            const host = await openFirstDay();
            remarks = ['一号改', '二号']; monthToken = tok('4');
            await refreshMonth();
            assert(sb.document.body.textContent.includes('这一天已被修改'), 'M1-③b: 当前这一天本身变了才要求先采用');
            assert.equal(btn('保存这一天').disabled, true, 'M1-③b: 当前日已变化时保存锁住');
            sb.click(btn('保存这一天'));
            await sb.turns(2);
            assert.equal(submits.length, 0, 'M1-③b: 当前日已变化时直接保存发出 0 条命令');
            host.unmount();
          }
          unsubscribe();
        }

        // M1-③c 默认工作时间：窗内首读持有写入依据。保存被 409 判过期后锁住且不重复发；「刷新最新设置（保留草稿）」读到新设置后先核对，
        // 选「保留我的草稿」才用新票提交本地时段。
        {
          const local = [{ start: '09:00', end: '12:00', day_offset: 0 }];
          let periods = [{ start: '08:00', end: '12:00', day_offset: 0 }], token = tok('1'), keySeq = 0;
          const submits = [];
          const api = {
            calendarDefaults: async () => ({ meta: { source: 'production' }, data: { periods, write_context: { write_token: token, capabilities: { 'calendar.defaults': true }, blocked_reasons: [] } } }),
            command: async (_k, _a, _r, body) => {
              submits.push({ write_token: body.write_token, periods: body.input.periods });
              if (body.write_token === tok('1')) throw Object.assign(new Error('默认工作时间写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => api },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'cd-m1', confirmLeave: async () => true },
            'WorkPeriodFields.jsx': ({ onChange, disabled }) => R.createElement('button', { type: 'button', disabled: Boolean(disabled), onClick: () => onChange(local) }, '改成本地时段'),
            'WorkPeriods.js': { validate: () => '', describe: value => JSON.stringify(value) },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'CalendarDefaultsDialog.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { CalendarDefaultsDialog } = getMod('CalendarDefaultsDialog.jsx');
          const DefaultsHost = () => R.createElement(CalendarDefaultsDialog, { command: useCommand(api), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const submit = async () => { sb.submitForm(sb.document.find(n => n.tagName === 'FORM')); await sb.turns(3); };
          const host = sb.mount(R.createElement(DefaultsHost));
          await sb.turns(3);
          sb.click(btn('改成本地时段'));
          await submit();
          assert.equal(submits.length, 1);
          assert.equal(btn('保存默认工作时间').attributes['data-reason'], '默认工作时间已变化，请先刷新最新设置。', 'M1-③c: 409 后保存锁住');
          await submit();
          assert.equal(submits.length, 1, 'M1-③c: 锁住时直接提交发出 0 条命令');
          periods = [{ start: '10:00', end: '14:00', day_offset: 0 }]; token = tok('2');
          sb.click(btn('刷新最新设置（保留草稿）'));
          await sb.turns(3);
          assert.equal(btn('保存默认工作时间').attributes['data-reason'], '已读取最新默认工作时间，请先核对后继续保存。', 'M1-③c: 读到新设置后先核对');
          await submit();
          assert.equal(submits.length, 1, 'M1-③c: 待核对时直接提交发出 0 条命令');
          sb.click(btn('保留我的草稿（将覆盖最新设置）'));
          await sb.turns(2);
          await submit();
          sameJson(submits.slice(1), [{ write_token: tok('2'), periods: local }], 'M1-③c: 保留草稿后用新票提交本地时段');
          host.unmount();
        }

        // M1-④ 现场报工：命令会话归宿主 FieldWorkspace；新建/补齐/更正被 409 拒绝后取消重开仍锁住且显示「刷新写入依据」，刷新到新票后恢复。
        {
          const planRef = ref(1201), taskRef = ref(1202), opRef = ref(1203), reportRef = ref(1204), revRef = ref(1205);
          let generation = 1, listSeq = 0;
          const rejectTokens = new Set(), submits = [];
          const ctxOf = (token, actions) => ({ write_token: token, capabilities: Object.fromEntries(actions.map(a => [a, true])), blocked_reasons: [] });
          const taskTok = () => tok(String(generation)), reportTok = () => tok(String.fromCharCode(96 + generation));
          const mkTask = () => ({
            task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-1201', sequence: 10, operation_label: '车削',
            piece_id: null, quantity: 10, batch_quantity: 10, quantity_reason: null, source: 'internal',
            planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T12:00:00',
            execution: {
              execution_state: 'in_progress', closed_out_maintenance: false, known_completed_quantity: 2, remaining_quantity: 8,
              target_quantity: 10, unknown_record_count: 0, data_gaps: [], voided_reports: [],
              write_context: ctxOf(taskTok(), ['create']),
              reports: [{
                report_ref: reportRef, report_no: 'R-1', revision_ref: revRef, recorded_against_plan_ref: planRef, recorded_plan_relation: 'current',
                recorded_against_task_ref: taskRef, completed_quantity: 2, actual_start: '2026-10-12T08:00:00', actual_end: null,
                effective_processing_hours: 1, actual_machine_ref: null, actual_machine_label: null, actual_operator_ref: null, actual_operator_label: null,
                remark: '', recorded_at: '2026-10-12T09:00:00', local_operator: '张三', declared_operator: '', source: 'manual', correction_history: [],
                write_context: ctxOf(reportTok(), ['supplement', 'correct', 'report_void']),
              }],
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          // FieldDetail 打开任务后按视口位置决定是否滚动；最小 DOM 补齐布局读数。
          Object.getPrototypeOf(sb.document.body).getBoundingClientRect = () => ({ top: 0, left: 0, bottom: 10, right: 10, width: 10, height: 10 });
          sb.ctx.innerHeight = 800;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + String(submits.length + 1).padStart(48, '0'), types: {} },
            'resource-api.js': {
              forNamespace: () => ({
                preview: async (path, body) => {
                  if (path === 'execution/tasks') {
                    listSeq++;
                    return {
                      meta: { snapshot_ref: tok('s').slice(0, 31) + String(listSeq % 10) }, warnings: [],
                      data: {
                        plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                        scope: { plan_ref: planRef, state: 'all' }, summary: {}, closed_out_batches: [],
                        page: { number: 1, size: 20, total: 1, pages: 1 }, tasks: [mkTask()],
                        ...(body.check_task_ref ? { checked_task: { task_ref: body.check_task_ref, in_scope: true } } : {}),
                      },
                    };
                  }
                  if (path === 'execution/tasks/' + taskRef) return { meta: { snapshot_ref: tok('d') }, warnings: [], data: { task: mkTask() } };
                  throw new Error('unexpected preview ' + path);
                },
                execute: async (path, body) => {
                  submits.push({ path, write_token: body.write_token });
                  if (rejectTokens.has(body.write_token)) throw Object.assign(new Error('报工写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { machine_permissions_added: [] } };
                },
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchControls.jsx': { usePrintLayout: () => false },
            'GanttPresentation.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
            'FieldVoidEditor.jsx': () => null,
            'FieldFilters.jsx': () => null,
            'FieldFiles.jsx': () => null,
            'FieldTable.jsx': ({ tasks, onOpen }) => R.createElement('div', null, tasks.map(t => R.createElement('div', { key: t.task_ref, 'data-field-task': t.task_ref },
              R.createElement('button', { onClick: () => onOpen(t.task_ref) }, '打开 ' + t.batch_id)))),
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String, hours: String },
            'WorkbenchTerms.js': {
              execution_states: { in_progress: '进行中', complete: '已完工' }, report_actions: {}, current_official: '当前正式计划', historical_official: '历史计划',
              plan_version: v => 'v' + v, outcomes: { done: x => x + '已完成' },
            },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/session/subject-lifecycle.js', 'FieldContract.js', 'FieldDraftModel.js', 'FieldAPI.js', 'FieldControls.jsx',
            'FieldEditorFields.jsx', 'FieldEditor.jsx', 'FieldDetail.jsx', 'FieldWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { FieldWorkspace } = getMod('FieldWorkspace.jsx');
          const cases = [
            { action: 'create', open: '新增本次报工', title: '本次报工', save: '保存报工', token: taskTok,
              fill: form => sb.change(form.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量'), '3') },
            { action: 'supplement', open: '补齐 R-1', title: '补齐本次报工', save: '保存报工', token: reportTok,
              fill: form => {
                sb.change(form.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次实际完工'), '2026-10-12T10:00:00');
                sb.change(form.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '补齐原因'), '补录完工时间');
              } },
            { action: 'correct', open: '更正 R-1', title: '更正报工', save: '保存更正', token: reportTok,
              fill: form => {
                sb.change(form.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '作业备注'), '更正备注');
                sb.change(form.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '更正原因'), '备注写错');
              } },
          ];
          for (const item of cases) {
            generation = 1; submits.length = 0; rejectTokens.clear();
            const staleToken = item.token();
            rejectTokens.add(staleToken);
            const m = sb.mount(R.createElement(FieldWorkspace, { initialContext: {}, onNavigate() {} }));
            await sb.turns(4);
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-1201'));
            await sb.turns(4);
            const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === item.title);
            const inForm = text => form().find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const openEditor = async () => {
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && (n.textContent === item.open || n.attributes['aria-label'] === item.open)));
              await sb.turns(2);
              assert(form(), 'M1-④ ' + item.action + ': 真实报工编辑器已打开');
              form().reportValidity = () => true;
            };
            const submit = async () => { sb.submitForm(form()); await sb.turns(4); };
            await openEditor();
            item.fill(form());
            await submit();
            sameJson(submits.map(row => row.write_token), [staleToken], 'M1-④ ' + item.action + ': 首次提交带原写票');
            assert(inForm('刷新写入依据'), 'M1-④ ' + item.action + ': 409 后出现刷新写入依据');
            sb.click(inForm('取消'));
            await sb.turns(3);
            assert(!form(), 'M1-④ ' + item.action + ': 编辑器已关闭');
            await openEditor();
            item.fill(form());
            const save = inForm(item.save);
            assert.equal(save.disabled, true, 'M1-④ ' + item.action + ': 取消重开后保存仍锁住');
            assert.equal(save.attributes['data-reason'], '当前写入依据已过期，请点「刷新写入依据」刷新后再保存。');
            assert(inForm('刷新写入依据'), 'M1-④ ' + item.action + ': 取消重开后仍显示刷新写入依据');
            await submit();
            assert.equal(submits.length, 1, 'M1-④ ' + item.action + ': 重开后直接提交发出 0 条旧票命令');
            // 权威恢复：刷新写入依据读到新票并自动对齐后解锁，新提交带新票
            generation = 2;
            sb.click(inForm('刷新写入依据'));
            await sb.turns(6);
            assert(form(), 'M1-④ ' + item.action + ': 刷新后编辑器仍在');
            form().reportValidity = () => true;
            assert.equal(inForm(item.save).disabled, false, 'M1-④ ' + item.action + ': 刷新到新票后解锁');
            assert(!inForm('刷新写入依据'), 'M1-④ ' + item.action + ': 刷新到新票后不再提示刷新写入依据');
            await submit();
            sameJson(submits.map(row => row.write_token), [staleToken, item.token()], 'M1-④ ' + item.action + ': 恢复后提交新票');
            m.unmount();
          }
          unsubscribe();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_field_previews_publish_over_previous_result_and_withdraw_rejected_ticket():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 现场两个预检窗（报工文件、撤销报工）接发布式预检：真实 useCommand + 真实 preview-session + 真实组件，只换网络层。
        // 报工文件是文件型预检：同一文件重检任何失败都撤下旧预检（磁盘上的文件可能已改）；撤销报工不是文件预检，结果未知的读取失败保留上次仍有效的预检，
        // 明确否决或判过期才撤；预检票 P 确认被拒即撤下，之后重检失败也不能让它复活；
        // 换文件、改撤销原因、原报工换修订都撤旧预检；途中原报工又换了修订，晚到的撤销影响不发布。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const planRef = ref(1401), reportRef = ref(1402), rev1 = tok('1'), rev2 = tok('2'), rev3 = tok('3');
        const fileQueue = [], voidQueue = [], commandQueue = [], fileCalls = [], voidCalls = [], commands = [];
        let keySeq = 0;
        const take = queue => { const next = queue.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; };
        const serverError = () => Object.assign(new Error('服务暂不可用'), { status: 500, code: 'internal_error' });
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), saveBlob() {}, types: {} },
          'FieldAPI.js': {
            previewFile: async (file, signal) => { fileCalls.push({ name: file.name, signal: typeof signal.aborted === 'boolean' }); return take(fileQueue); },
            previewVoid: async (repRef, input) => { voidCalls.push(input); return take(voidQueue); },
            command: async (kind, action, target, body) => { commands.push({ action, request_key: body.request_key, write_token: body.write_token, input: body.input }); return take(commandQueue); },
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String, hours: String },
          'WorkbenchTerms.js': { execution_states: { in_progress: '进行中' }, report_actions: {}, outcomes: { done: x => x + '已完成' } },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'resource-contract.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/write-basis.js', 'shared/session/preview-session.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'FieldContract.js', 'FieldControls.jsx', 'FieldFiles.jsx', 'FieldVoidEditor.jsx',
        ]);
        const Guards = getMod('WorkbenchGuards.js').default;
        const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
        const { useCommand } = getMod('shared/session/command-session.js');
        const { FieldFiles } = getMod('FieldFiles.jsx');
        const { FieldVoidEditor } = getMod('FieldVoidEditor.jsx');
        const api = sb.ctx.__wbStubs['FieldAPI.js'];
        const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const confirmable = text => { const b = button(text); return Boolean(b) && !b.disabled; };

        // 一、报工文件
        {
          const filePreview = token => ({ data: { preview_ref: token, expires_at: new Date(Date.now() + 600000).toISOString(), can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command, reload: async () => {}, onImported() {}, onClose() {} });
          }
          const m = sb.mount(R.createElement(FilesHost));
          const choose = name => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '报工 XLSX 文件');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name, size: 10 }], value: name } }));
          };
          choose('报工A.xlsx');
          fileQueue.push(filePreview(tok('p')));
          sb.click(button('开始预检'));
          await sb.turns();
          assert(confirmable('确认导入'), '文件预检 P1 发布后可以确认');
          // 同一文件重检 500：文件型预检撤下旧预检 P1，确认按钮不可用，只显示这次的错误。
          fileQueue.push(serverError());
          sb.click(button('重新预检'));
          await sb.turns();
          assert(sb.document.body.textContent.includes('服务暂不可用'), '重检失败要显示错误');
          assert(!button('确认导入'), '文件重检 500 后旧预检 P1 撤下，确认按钮不可用');
          // 上传途中断连（没拿到服务端答复）：同样撤下，提示两种出路，不断言文件已被修改。
          fileQueue.push(filePreview(tok('p')));
          sb.click(button('重新预检'));
          await sb.turns();
          assert(confirmable('确认导入'), '重新预检后 P1 再次发布');
          fileQueue.push(getMod('shared/contract/kit.js').failure('无法连接本机服务，请确认软件仍在运行后刷新页面核对最新状态。'));
          sb.click(button('重新预检'));
          await sb.turns();
          assert(!button('确认导入'), '上传期断连同样撤下旧预检');
          assert(sb.document.body.textContent.includes('重新预检没有完成，旧的预检结果已作废。改过文件请重新选择文件；没改过请确认软件仍在运行后重试。'),
            '上传期断连统一提示两种出路');
          fileQueue.push(filePreview(tok('p')));
          sb.click(button('重新预检'));
          await sb.turns();
          assert(confirmable('确认导入'), '再次预检后 P1 重新可确认');
          // 确认 P1 被明确判过期：撤下这份预检，只能重新预检。
          commandQueue.push(() => { throw Object.assign(new Error('预检已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true }); });
          sb.click(button('确认导入'));
          await sb.turns();
          sameJson(commands.map(c => c.write_token), [tok('p')], '确认带预检票 P1');
          assert(!button('确认导入'), 'P1 确认被拒即撤下这份预检');
          assert(button('重新预检'), '撤下后回到重新预检');
          // 被拒之后重检又失败：被拒的 P1 不能复活；导入预检只交文件，不带页面读票。
          fileQueue.push(serverError());
          sb.click(button('重新预检'));
          await sb.turns();
          sameJson(fileCalls.at(-1), { name: '报工A.xlsx', signal: true }, '过期拒绝后重检只交这份文件');
          assert(!button('确认导入'), 'P1 被拒后重检 500 不得让它重新可确认');
          fileQueue.push(filePreview(tok('q')));
          sb.click(button('重新预检'));
          await sb.turns();
          assert(confirmable('确认导入'), '重新预检成功发布新的 P2');
          // 换文件撤旧预检。
          choose('报工B.xlsx');
          assert(!button('确认导入'), '换文件即撤下旧预检');
          assert.equal(commands.length, 1, '整个过程只发出一次确认');
          m.unmount();
        }

        // 二、撤销报工
        {
          const impact = (revision, token) => ({ data: { can_confirm: true, state: 'active', downstream_impacts: [], warnings: [],
            before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'in_progress' },
            target_report: { report_ref: reportRef, original_revision_ref: revision }, write_context: { write_token: token } } });
          const record = revision => ({ report_ref: reportRef, revision_ref: revision, report_no: 'R-1402', completed_quantity: 5, effective_processing_hours: 2 });
          function VoidHost({ revision }) {
            const command = useCommand(api);
            return R.createElement(FieldVoidEditor, { record: record(revision), command, retained: null, guardOwner: 'void-guard',
              onDraft() {}, onRefresh() {}, onClose() {} });
          }
          const m = sb.mount(R.createElement(VoidHost, { revision: rev1 }));
          const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === '撤销这次报工');
          form().reportValidity = () => true;
          const reason = text => sb.change(sb.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '撤销原因'), text);
          const inspect = async () => { sb.submitForm(form()); await sb.turns(); };
          reason('录错数量');
          voidQueue.push(impact(rev1, tok('v')));
          await inspect();
          assert(confirmable('确认撤销这次报工'), '撤销影响发布后可以确认');
          // 同一修订、同一原因普通重新查看失败：旧撤销影响照常显示、仍可确认。
          voidQueue.push(serverError());
          await inspect();
          assert(sb.document.body.textContent.includes('服务暂不可用'));
          assert(confirmable('确认撤销这次报工'), '重新查看 500 保留上次仍有效的撤销影响');
          // 改撤销原因：旧预检失去资格。
          reason('录错数量，重报');
          assert(!button('确认撤销这次报工'), '改撤销原因即撤下旧预检');
          voidQueue.push(impact(rev1, tok('w')));
          await inspect();
          assert(confirmable('确认撤销这次报工'));
          // 原报工换了修订：旧预检撤下，按最新修订重新查看，新预检与它对应的修订一起发布。
          m.render(R.createElement(VoidHost, { revision: rev2 }));
          await sb.turns();
          assert(!button('确认撤销这次报工'), '原报工换修订即撤下旧预检');
          assert(sb.document.body.textContent.includes('原报工已有更新'));
          // 按最新修订重新查看途中，原报工又换了修订：晚到的结果不发布。
          let release = null;
          voidQueue.push(() => new Promise(resolve => { release = () => resolve(impact(rev2, tok('x'))); }));
          sb.submitForm(form());
          await sb.turns();
          m.render(R.createElement(VoidHost, { revision: rev3 }));
          release();
          await sb.turns();
          assert.equal(voidCalls.at(-1).original_revision_ref, rev2);
          assert(!button('确认撤销这次报工'), '途中原报工又换了修订，晚到的撤销影响不发布');
          assert(button('按最新报工重新查看撤销影响'), '仍提示按最新报工重新查看');
          voidQueue.push(impact(rev3, tok('y')));
          await inspect();
          assert.equal(voidCalls.at(-1).original_revision_ref, rev3, '按当前修订重新查看');
          assert.equal(sb.document.body.textContent.includes('原报工已有更新'), false, '新预检与对应修订一起发布后不再提示更新');
          commandQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
          sb.click(button('确认撤销这次报工'));
          await sb.turns();
          sameJson(commands.slice(1).map(c => [c.action, c.write_token, c.input.original_revision_ref, c.input.reason]),
            [['report_void', tok('y'), rev3, '录错数量，重报']], '确认用新预检的票和它对应的修订');
          m.unmount();
        }

        // 二 b、报工文件确认结果未知后重检被服务端明确否决：预检撤下，未决的导入照旧按原键、原票重放。
        {
          const filePreview = token => ({ data: { preview_ref: token, expires_at: new Date(Date.now() + 600000).toISOString(), can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          const rejectedFile = () => Object.assign(new Error('表头第 1 列“报工编码”认不出，没有导入。'), { status: 422, code: 'invalid_input', confirmedUncommitted: true, fields: [] });
          let reloads = 0, closedFiles = 0;
          const imported = [];
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command,
              reload: async () => { reloads++; }, onImported: (notice, permissions) => imported.push([notice, permissions]), onClose() { closedFiles++; } });
          }
          const sent = commands.length;
          const m = sb.mount(R.createElement(FilesHost));
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '报工 XLSX 文件');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name: '报工C.xlsx', size: 10 }], value: '报工C.xlsx' } }));
          fileQueue.push(filePreview(tok('m')));
          sb.click(button('开始预检'));
          await sb.turns();
          commandQueue.push(serverError());
          sb.click(button('确认导入'));
          await sb.turns();
          fileQueue.push(rejectedFile());
          sb.click(button('重新预检'));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'TABLE') && !button('确认导入'), '重检被明确否决：撤下旧预检');
          assert(!button('重新预检').disabled, '未决导入期间撤票后的重新预检按钮保持未禁用，可直接再次重检');
          const recheckCount = fileCalls.length;
          fileQueue.push(rejectedFile());
          sb.click(button('重新预检'));
          await sb.turns();
          assert.equal(fileCalls.length, recheckCount + 1, '未决导入期间撤票后再次点击重新预检可正常触发重检');
          assert(!button('重新预检').disabled, '再次重检被明确否决后重新预检按钮仍保持未禁用');
          assert(confirmable('重试核对上次结果'), '预检撤下后未决导入的重放入口仍可用');
          // 导入确收回执按后端结构带汇总与这次加入的设备授权（production_report_commit）。
          commandQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: { summary: { total: 1, changed: 1, unchanged: 0 }, machine_permissions_added: [] } });
          sb.click(button('重试核对上次结果'));
          await sb.turns();
          const tail = commands.slice(sent);
          sameJson(tail.map(c => [c.action, c.write_token]), [['import_confirm', tok('m')], ['import_confirm', tok('m')]], '重放发的是原票');
          assert.equal(tail[1].request_key, tail[0].request_key, '重放沿用原键');
          sameJson([reloads, imported, closedFiles], [1, [['已导入报工文件（写入 1 行）', []]], 1], '重放确收后重读现场记录，读回才交回导入提示并关窗，各一次');
          m.unmount();
        }

        // 二 c、报工文件 A 的确认被明确拒绝后、新预检成功之前改选文件 B：A 的中文拒绝立即消失，B 既未上传也未确认；
        //      用户点预检时 B 只上传一次，只交这份文件。
        {
          const filePreview = token => ({ data: { preview_ref: token, expires_at: new Date(Date.now() + 600000).toISOString(), can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          const rejectedA = '现场记录已变化，报工文件 A 的预检已过期，报工还没有写入。';
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command, reload: async () => {}, onImported() {}, onClose() {} });
          }
          const sent = commands.length, uploads = fileCalls.length;
          const m = sb.mount(R.createElement(FilesHost));
          const choose = name => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '报工 XLSX 文件');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name, size: 10 }], value: name } }));
          };
          choose('报工A.xlsx');
          fileQueue.push(filePreview(tok('e')));
          sb.click(button('开始预检'));
          await sb.turns();
          commandQueue.push(() => { throw Object.assign(new Error(rejectedA), { status: 409, code: 'stale_write', confirmedUncommitted: true, fields: [] }); });
          sb.click(button('确认导入'));
          await sb.turns();
          assert(!button('确认导入'), 'A 的确认被拒即撤下 A 的预检');
          assert(sb.document.body.textContent.includes(rejectedA), 'A 的确认被拒：显示中文拒绝');
          choose('报工B.xlsx');
          assert(!sb.document.body.textContent.includes(rejectedA), '新预检成功之前改选 B：A 的拒绝立即消失');
          assert.equal(fileCalls.length, uploads + 1, '改选 B 不会自行上传 B');
          assert.equal(commands.length, sent + 1, '改选 B 不会确认任何东西');
          assert(button('开始预检') && !button('确认导入'), 'B 只能先预检');
          fileQueue.push(filePreview(tok('f')));
          sb.click(button('开始预检'));
          await sb.turns();
          sameJson(fileCalls.slice(uploads).map(c => c.name), ['报工A.xlsx', '报工B.xlsx'], 'B 由用户点预检才上传、只上传一次');
          assert(confirmable('确认导入'), 'B 的预检 P2 发布后才可确认');
          assert.equal(commands.length, sent + 1, '确认仍只发出过 A 的那一次');
          m.unmount();
        }

        // 三、撤销报工的重检被服务端否决：父页仍是修订 R1，另一页已把这条报工更正为 R2（或这道工序已结案、没有当前安排），
        //     原窗重检收到 409 context_stale / plan_not_writable：撤下依赖 R1 的旧预检并保留错误，确认入口没了、一条命令也不发，
        //     「刷新最新报工」按同一判定出现；已发出的未决命令照旧按原键、原票重放。
        {
          const impact = token => ({ data: { can_confirm: true, state: 'active', downstream_impacts: [], warnings: [],
            before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'in_progress' },
            target_report: { report_ref: reportRef, original_revision_ref: rev1 }, write_context: { write_token: token } } });
          const vetoed = (code, message) => () => { throw Object.assign(new Error(message), { status: 409, code, confirmedUncommitted: true, fields: [] }); };
          function VoidHost() {
            const command = useCommand(api);
            return R.createElement(FieldVoidEditor, { record: { report_ref: reportRef, revision_ref: rev1, report_no: 'R-1402', completed_quantity: 5, effective_processing_hours: 2 },
              command, retained: null, guardOwner: 'void-guard', onDraft() {}, onRefresh() {}, onClose() {} });
          }
          const sent = commands.length;
          const m = sb.mount(R.createElement(VoidHost));
          const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === '撤销这次报工');
          form().reportValidity = () => true;
          sb.change(sb.document.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '撤销原因'), '录错数量');
          const inspect = async () => { sb.submitForm(form()); await sb.turns(); };
          voidQueue.push(impact(tok('a')));
          await inspect();
          assert(confirmable('确认撤销这次报工'), '父页 R1 的撤销影响 P1 发布后可以确认');
          assert(!button('刷新最新报工'));
          voidQueue.push(vetoed('context_stale', '这条报工已更正，请刷新后重新核对撤销内容。'));
          await inspect();
          assert.equal(voidCalls.at(-1).original_revision_ref, rev1, '父页仍是 R1，重检按 R1 发出');
          assert(!button('确认撤销这次报工'), '重检被判 context_stale：撤下依赖 R1 的旧预检，确认不可用');
          assert(sb.document.body.textContent.includes('这条报工已更正'), '保留这次重检的错误');
          assert(button('刷新最新报工'), '刷新入口按同一判定出现');
          assert.equal(commands.length, sent, '旧预检撤下后一条命令也不发');
          // 已结案或没有当前安排（plan_not_writable）同样否决旧依据。
          voidQueue.push(impact(tok('b')));
          await inspect();
          assert(confirmable('确认撤销这次报工'));
          voidQueue.push(vetoed('plan_not_writable', '这批已完工结案，不能撤销报工。'));
          await inspect();
          assert(!button('确认撤销这次报工'), '重检被判 plan_not_writable 也撤下旧预检');
          assert(button('刷新最新报工'), 'plan_not_writable 也给出刷新入口');
          assert.equal(commands.length, sent);
          // 确认 P 被明确判过期：按实际送出的票撤下这份预检。
          voidQueue.push(impact(tok('c')));
          await inspect();
          commandQueue.push(vetoed('stale_write', '撤销依据已过期，请重新查看撤销影响。'));
          sb.click(button('确认撤销这次报工'));
          await sb.turns();
          sameJson(commands.slice(sent).map(c => c.write_token), [tok('c')], '确认送出的是当前预检的票');
          assert(!button('确认撤销这次报工'), '确认被拒即撤下这份预检');
          // 确认结果未知后重检被判旧：预检撤下，未决命令仍按原键、原票重放。
          voidQueue.push(impact(tok('d')));
          await inspect();
          commandQueue.push(serverError());
          sb.click(button('确认撤销这次报工'));
          await sb.turns();
          voidQueue.push(vetoed('context_stale', '这条报工已更正，请刷新后重新核对撤销内容。'));
          await inspect();
          assert(!button('确认撤销这次报工'), '未决期间重检被判旧也撤下预检');
          assert(confirmable('重试核对上次结果'), '预检撤下后未决命令的重放入口仍可用');
          assert.equal(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果').length, 1, '重放入口只在反馈区出现一次，底栏不再重复');
          commandQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
          sb.click(button('重试核对上次结果'));
          await sb.turns();
          const tail = commands.slice(sent);
          sameJson(tail.map(c => c.write_token), [tok('c'), tok('d'), tok('d')], '重放发的是原票');
          assert.equal(tail[2].request_key, tail[1].request_key, '重放沿用原键');
          m.unmount();
        }
        unsubscribe();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_outsourcing_member_change_ends_previous_rejection():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 外协新增登记：真实共享 command-session.useCommand + 真实预检会话 + 真实 Editor / TargetPicker / useQuery，只换外协契约的网络口。
        // 成员 A 的确认被明确拒绝（另一窗已抢先登记 A，stale_write）：撤下 A 的预检，回到表单显示 A 的命令错误；
        // 成员列表重新挂载、在后台同步 A 的新状态，只换行数据，不清这笔错误；用户手工改勾 B（单工序改选即取消 A）立即结束它，
        // B 既未预检也未确认；之后按 B 自己的预检确认。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const opA = ref(1501), opB = ref(1502), batchRef = ref(1503), supplierRef = ref(1504);
        const rejectedA = '这些工序刚被另一窗口登记，请重新预检。';
        const facts = { sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00', returned: null, confirmedState: 'in_transit', returned_quantity: 0, last_arrival_at: null };
        const reads = [], previews = [], posts = [];
        let aRegistered = false;
        const row = (opRef, code, registered) => ({ operation_ref: opRef, batch_ref: batchRef, supplier_ref: supplierRef, sequence: code === 'OP-10' ? 10 : 20,
          label: code, business_code: code, piece: null, can_register: !registered, outsourcing_ref: registered ? ref(1505) : null,
          batch: { business_code: 'B1', label: '轴' }, supplier: { label: '电镀厂' }, issues: [] });
        const targetOf = input => ({ kind: 'single', batch: { business_code: 'B1', label: '轴' }, supplier: { label: '电镀厂' }, part: { business_code: 'P-1', label: '轴' },
          operations: input.target.operation_refs.map(opRef => ({ operation_ref: opRef, sequence: 10, label: '电镀', business_code: opRef === opA ? 'OP-10' : 'OP-20', piece: null })) });
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
          'OutsourcingContract.js': {
            stamp: v => v, target: t => t, check: (ok, message) => { if (!ok) throw new Error(message); },
            read: async (kind, q, selected, signal, checked) => {
              reads.push(checked);
              return { meta: { snapshot_ref: tok('s') }, data: { items: [row(opA, 'OP-10', aRegistered), row(opB, 'OP-20', false)], page: { number: 1, size: 10, total: 2, pages: 1 } } };
            },
            preview: async input => {
              previews.push(input.target.operation_refs);
              return { meta: { as_of: '2026-10-10T08:00:00' }, data: { target: targetOf(input), before: null, after: facts, target_quantity: 10, remaining_quantity: 10,
                reason: input.reason, production_reports: [], input, write_context: { write_token: tok(String(previews.length)) } } };
            },
            command: async (_k, _a, _r, body) => {
              posts.push([body.write_token, body.input.target.operation_refs]);
              if (posts.length === 1) {
                aRegistered = true;
                throw Object.assign(new Error(rejectedA), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
              }
              return { receipt_ref: tok('r'), data: { target: targetOf(body.input), ...facts, target_quantity: 10, remaining_quantity: 10, production_reports: [],
                declared_operator: '张三', reason: '发出电镀', local_operator: 'u', confirmed_at: '2026-10-10T08:00:00' } };
            },
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchFormat.js': { dateTime: String, number: String },
          'WorkbenchTerms.js': { outcomes: { done: x => x + '已完成' }, op_type_categories: {}, merge_modes: {} },
          'WorkbenchGuards.js': { useDirtyGuard: ({ owner }) => owner, confirmLeave: async () => true },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'OutsourcingContract.js', 'OutsourcingControls.jsx']);
        const { useCommand } = getMod('shared/session/command-session.js');
        const osContractMod = getMod('OutsourcingContract.js');
        const { Editor } = getMod('OutsourcingControls.jsx');
        function Host() { return R.createElement(Editor, { item: null, command: useCommand(osContractMod), memory: { open: () => '' }, settlement: { loading: true, done: false, error: null, retry() {}, dismiss: () => false }, onClose() {}, onOpen() {} }); }
        const m = sb.mount(R.createElement(Host));
        await sb.turns();
        const text = () => sb.document.body.textContent;
        const button = label => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === label) || null;
        const labelled = label => sb.document.find(n => n.attributes['aria-label'] === label);
        sb.change(labelled('选择工序 OP-10'), '', true);
        sb.change(labelled('实际发出'), facts.sent);
        sb.change(labelled('计划回厂'), facts.planned);
        sb.change(labelled('外协经办人'), '张三');
        sb.change(labelled('外协核实原因'), '发出电镀');
        sb.click(button('预检核对'));
        await sb.turns();
        sb.click(button('确认保存外协登记'));
        await sb.turns();
        sameJson(posts, [[tok('1'), [opA]]], '确认送出的是 A 的预检 P1');
        assert(!button('确认保存外协登记'), 'A 的确认被明确拒绝即撤下 P1');
        sameJson(reads, [[], [opA]], '成员列表重新挂载后带着已选的 A 在后台重读');
        assert(labelled('已选择成员').textContent.includes('已有外协登记'), '后台同步把 A 标成已有外协登记');
        assert(text().includes(rejectedA), '回到表单显示 A 的命令错误，后台同步不清它');
        sb.change(labelled('选择工序 OP-20'), '', true);
        assert(!text().includes(rejectedA), '手工改勾 B 即结束 A 的命令错误');
        assert(!labelled('已选择成员').textContent.includes('OP-10'), '单工序改勾 B 即取消 A');
        assert.equal(previews.length, 1, '改勾 B 不会自行预检');
        assert.equal(posts.length, 1, '改勾 B 不会确认任何东西');
        assert(button('预检核对') && !button('确认保存外协登记'), 'B 只能先预检');
        sb.click(button('预检核对'));
        await sb.turns();
        sb.click(button('确认保存外协登记'));
        await sb.turns();
        sameJson(posts, [[tok('1'), [opA]], [tok('2'), [opB]]], 'B 按自己的预检 P2 确认');
        assert(text().includes('外协登记已完成'), 'B 登记成功');
        m.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_outsourcing_arrival_sync_exit_handler_memory_and_saved_close():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 外协收发：真实 OutsourcingWorkspace / Records / Editor / 共享 command-session / 预检会话 / useQuery / 经办人记忆，只换外协契约的网络口。
        // 列表把部分回厂写成“已回 X / 共 Y 件”；开窗按本机记忆预填经办人，改了已登记的内容才把原因标必填；
        // 同步报工被报工核对拒绝时给“取消同步报工，只登记物流”的出口；确收后只写一次经办人记忆，按这次回执刷新列表：
        // 刷新失败窗口保持并给「刷新保存结果」，重刷成功才关窗并显示保存提示。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const stored = { aps_workbench_handler_v1: '李四' }, writes = [];
        sb.ctx.localStorage = { getItem: key => key in stored ? stored[key] : null, setItem: (key, value) => { writes.push(value); stored[key] = value; } };
        const receiptRef = ref(1601), opRef = ref(1602);
        const target = { kind: 'single', batch: { business_code: 'B1', label: '轴' }, supplier: { label: '电镀厂' }, part: { business_code: 'P-1', label: '轴' },
          operations: [{ operation_ref: opRef, sequence: 10, label: '电镀', business_code: 'OP-10', piece: null }] };
        const receipt = { outsourcing_ref: receiptRef, latest_fact_ref: ref(1603), target, sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00',
          returned: null, confirmedState: 'partially_returned', returned_quantity: 4, last_arrival_at: '2026-10-10T08:00:00', target_quantity: 10, remaining_quantity: 6,
          state_label: '部分回厂', overdue: false, awaiting_return: true, issues: [], can_preview: true, reported_quantities: { [opRef]: 4 } };
        const page = items => ({ number: 1, size: 10, total: items.length, pages: 1 });
        let failList = false, listReads = 0;
        const previews = [], posts = [];
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
          'OutsourcingContract.js': {
            read: async kind => {
              if (kind === 'history') return { meta: { as_of: '2026-10-11T09:00:00', snapshot_ref: tok('h') }, data: { item: receipt, history: { items: [], page: page([]) } } };
              listReads++;
              if (failList) throw Object.assign(new Error('外协登记暂时读不到。'), { code: 'storage_failure' });
              return { meta: { as_of: '2026-10-11T09:00:00', snapshot_ref: tok('l') }, data: { items: [receipt], page: page([receipt]) } };
            },
            preview: async input => {
              previews.push(input);
              if (previews.length === 1) throw Object.assign(new Error('这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。'), { code: 'plan_not_writable', status: 409,
                fields: [{ path: 'sync_production_report', message: '这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。' }] });
              const after = { ...receipt, confirmedState: 'returned', returned_quantity: 10, last_arrival_at: input.arrival_at, returned: input.arrival_at };
              return { meta: { as_of: '2026-10-11T09:00:00' }, data: { outsourcing_ref: receiptRef, target, before: receipt, after, target_quantity: 10, remaining_quantity: 0,
                reason: '外协回厂登记', production_reports: [], input, can_confirm: true, write_context: { write_token: tok('w') } } };
            },
            command: async (_kind, _action, _ref, body) => {
              posts.push([body.write_token, body.input]);
              failList = true;
              return { receipt_ref: tok('r'), result: 'committed', data: { ...receipt, outsourcing_ref: receiptRef, confirmedState: 'returned', returned_quantity: 10,
                production_reports: [], declared_operator: body.input.declared_operator, reason: '外协回厂登记', local_operator: 'u', confirmed_at: '2026-10-11T09:00:00' } };
            },
          },
          'ResourceControls.jsx': { ...controlsStub(R), Field: ({ label, required, children }) => R.createElement('label', { 'data-field': label, 'data-required': String(Boolean(required)) }, label, children) },
          'ResourceForms.jsx': {
            SavedNotice: ({ notice }) => R.createElement('div', { 'data-saved-notice': 'true' }, notice.message),
          },
          'WorkbenchFormat.js': { dateTime: String },
          'WorkbenchTerms.js': { outcomes: { done: x => x + '已完成。' }, data_as_of: x => '数据时点 ' + x },
          'WorkbenchGuards.js': { useDirtyGuard: ({ owner }) => owner, confirmLeave: async () => true },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'WorkbenchHandlerMemory.js', 'WorkbenchPageContext.jsx', 'OutsourcingContract.js', 'OutsourcingControls.jsx', 'OutsourcingWorkspace.jsx']);
        const { Content } = getMod('OutsourcingWorkspace.jsx');
        const m = sb.mount(R.createElement(Content, {}));
        await sb.turns();
        const text = () => sb.document.body.textContent;
        const button = label => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === label) || null;
        const labelled = label => sb.document.find(n => n.attributes['aria-label'] === label) || null;
        const field = label => sb.document.find(n => n.attributes['data-field'] === label);
        assert(text().includes('部分回厂') && text().includes('已回 4 / 共 10 件'), '列表写出部分回厂与已回件数');
        sb.click(labelled('查看外协登记 OP-10'));
        await sb.turns();
        assert(text().includes('已报合格 4 件'), '详情并列显示成员已报合格数量');
        sb.click(button('登记到货 / 更正'));
        await sb.turns();
        assert.equal(sb.handlers(labelled('外协经办人')).value, '李四', '开窗按本机记忆预填经办人');
        assert.equal(sb.handlers(labelled('同步生成完工报工')).checked, true, '同步生成完工报工默认勾选');
        assert(!labelled('外协确认状态'), '已有到货件数时不再选确认状态');
        assert.equal(field('本次核实 / 更正原因').attributes['data-required'], 'false', '只登记到货时原因不必填');
        sb.change(labelled('实际发出'), '2026-10-09T07:00:00');
        assert.equal(field('本次核实 / 更正原因').attributes['data-required'], 'true', '改了已登记的发出时间时原因必填');
        sb.change(labelled('实际发出'), receipt.sent);
        sb.change(labelled('本次到货数量'), '6');
        sb.change(labelled('到货时间'), '2026-10-11T08:00:00');
        sb.click(button('预检核对'));
        await sb.turns();
        sameJson(previews[0], { declared_operator: '李四', outsourcing_ref: receiptRef, arrival_quantity: 6, arrival_at: '2026-10-11T08:00:00', sync_production_report: true },
          '到货三项一起提交，不带原因');
        assert(text().includes('这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。'), '显示报工核对的拒绝原因');
        sb.click(button('取消同步报工，只登记物流'));
        assert.equal(sb.handlers(labelled('同步生成完工报工')).checked, false, '出口把同步勾选取消');
        assert(!button('取消同步报工，只登记物流'), '取消勾选后出口收起');
        sb.click(button('预检核对'));
        await sb.turns();
        assert.equal(previews[1].sync_production_report, false, '只登记物流的预检');
        assert(text().includes('这次只登记物流，不生成完工报工'), '预检说明只登记物流');
        sb.click(button('确认保存外协登记'));
        await sb.turns();
        assert.equal(posts.length, 1);
        sameJson(writes, ['李四'], '服务端确收后写一次经办人记忆');
        assert(button('刷新保存结果'), '列表刷新失败时窗口保持并给「刷新保存结果」');
        assert(!sb.document.find(n => n.attributes['data-saved-notice']), '刷新成功之前不显示保存提示');
        failList = false;
        const readsBefore = listReads;
        sb.click(button('刷新保存结果'));
        await sb.turns();
        assert.equal(posts.length, 1, '刷新保存结果只重读，不重新提交');
        assert(listReads > readsBefore, '刷新保存结果重读列表');
        assert(!sb.document.find(n => n.attributes['data-modal']), '重刷成功即关窗');
        assert(sb.document.find(n => n.attributes['data-saved-notice']).textContent.includes('外协登记已完成。'), '关窗后显示保存提示');
        sameJson(writes, ['李四'], '经办人记忆只写一次');
        m.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_field_editor_drafts_replay_and_save_and_continue_contracts():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 真实 FieldWorkspace + FieldDetail + FieldEditor + useCommand，只换网络层。
        // 〇、按任务保留多份草稿：A 填了数量去看 B 再回 A，A 的草稿原样恢复，写入依据取 A 这次的新详情读取。
        // 一、新提交与重放分开：首次提交结果未知时按原键、原票、原载荷重放，不受新提交的依据判断限制；
        //     重放才收到明确过期拒绝，登记的是冻结的原票，此后新提交被拦，刷新到新依据才恢复。
        // 二、“保存并继续报工”是全仓唯一继续比较票串的地方：保存后重读的任务写票必须推进（事实已前进），
        //     同串的新响应不能自动打开下一份草稿。
        const planRef = ref(1501), taskRef = ref(1502), opRef = ref(1503), otherTaskRef = ref(1504), otherOpRef = ref(1505);
        let generation = 1, keySeq = 0;
        const executes = [], outcomes = [];
        const mkOther = () => ({ ...mkTask(), task_ref: otherTaskRef, operation_ref: otherOpRef, batch_id: 'B-1504',
          execution: { ...mkTask().execution, write_context: { write_token: tok('o'), capabilities: { create: true }, blocked_reasons: [] } } });
        const mkTask = () => ({
          task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, batch_id: 'B-1501', sequence: 10, operation_label: '车削',
          piece_id: null, quantity: 10, batch_quantity: 10, quantity_reason: null, source: 'internal',
          planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T12:00:00',
          execution: {
            execution_state: 'in_progress', closed_out_maintenance: false, known_completed_quantity: 2, remaining_quantity: 8,
            target_quantity: 10, unknown_record_count: 0, data_gaps: [], voided_reports: [], reports: [],
            write_context: { write_token: tok(String(generation)), capabilities: { create: true }, blocked_reasons: [] },
          },
        });
        const sb = createSandbox({});
        const R = sb.ctx.React;
        Object.getPrototypeOf(sb.document.body).getBoundingClientRect = () => ({ top: 0, left: 0, bottom: 10, right: 10, width: 10, height: 10 });
        sb.ctx.innerHeight = 800;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: {} },
          'resource-api.js': {
            forNamespace: () => ({
              preview: async (path, body) => {
                if (path === 'execution/tasks') {
                  return {
                    meta: { snapshot_ref: tok('s').slice(0, 31) + String(generation) }, warnings: [],
                    data: {
                      plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                      scope: { plan_ref: planRef, state: 'all' }, summary: {}, closed_out_batches: [],
                      page: { number: 1, size: 20, total: 2, pages: 1 }, tasks: [mkTask(), mkOther()],
                      ...(body.check_task_ref ? { checked_task: { task_ref: body.check_task_ref, in_scope: true } } : {}),
                    },
                  };
                }
                if (path === 'execution/tasks/' + taskRef) return { meta: { snapshot_ref: tok('d') }, warnings: [], data: { task: mkTask() } };
                if (path === 'execution/tasks/' + otherTaskRef) return { meta: { snapshot_ref: tok('d') }, warnings: [], data: { task: mkOther() } };
                throw new Error('unexpected preview ' + path);
              },
              execute: async (path, body) => {
                executes.push({ path, write_token: body.write_token, request_key: body.request_key, input: JSON.stringify(body.input) });
                const next = outcomes.shift();
                if (next) throw next;
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { machine_permissions_added: [] } };
              },
            }),
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          'WorkbenchControls.jsx': { usePrintLayout: () => false },
          'GanttPresentation.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
          'FieldVoidEditor.jsx': () => null,
          'FieldFilters.jsx': () => null,
          'FieldFiles.jsx': () => null,
          'FieldTable.jsx': ({ tasks, onOpen }) => R.createElement('div', null, tasks.map(t => R.createElement('div', { key: t.task_ref, 'data-field-task': t.task_ref },
            R.createElement('button', { onClick: () => onOpen(t.task_ref) }, '打开 ' + t.batch_id)))),
          'WorkbenchPageContext.jsx': { useSnapshot() {} },
          'WorkbenchCaption.jsx': { useCaption() {} },
          'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String, hours: String },
          'WorkbenchTerms.js': {
            execution_states: { in_progress: '进行中', complete: '已完工' }, report_actions: {}, current_official: '当前正式计划', historical_official: '历史计划',
            plan_version: v => 'v' + v, outcomes: { done: x => x + '已完成' },
          },
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/subject-lifecycle.js', 'FieldContract.js', 'FieldDraftModel.js', 'FieldAPI.js', 'FieldControls.jsx',
          'FieldEditorFields.jsx', 'FieldEditor.jsx', 'FieldDetail.jsx', 'FieldWorkspace.jsx',
        ]);
        const Guards = getMod('WorkbenchGuards.js').default;
        const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
        const { FieldWorkspace } = getMod('FieldWorkspace.jsx');
        const m = sb.mount(R.createElement(FieldWorkspace, { initialContext: {}, onNavigate() {} }));
        await sb.turns(4);
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 B-1501'));
        await sb.turns(4);
        const form = () => sb.document.find(n => n.tagName === 'FORM' && n.attributes['aria-label'] === '本次报工') || null;
        const saveAndContinue = async () => {
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增本次报工'));
          await sb.turns(2);
          form().reportValidity = () => true;
          sb.change(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量'), '1');
          const before = notice() ? notice().textContent : null;
          sb.click(form().find(n => n.tagName === 'BUTTON' && n.textContent === '保存并继续'));
          // 保存回执确认后编辑器经 setTimeout 交给工作区刷新、再核对最新详情：等到这一轮连续报工给出结论。
          const settled = () => notice() && notice().textContent !== before && !notice().textContent.includes('正在');
          for (let i = 0; i < 200 && !settled(); i++) await new Promise(resolve => setTimeout(resolve, 1));
        };
        const notice = () => sb.document.find(n => n.tagName === 'P' && n.attributes.role === 'status' && String(n.attributes.class || '').includes('field-save-status'));
        const inForm = text => form().find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const quantityInput = () => form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量');
        const openRow = async batch => { sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '打开 ' + batch)); await sb.turns(6); };
        // 〇、A 填数量 → 去 B → 回 A：A 的草稿原样恢复，B 没有草稿。
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增本次报工'));
        await sb.turns(2);
        sb.change(quantityInput(), '3');
        await openRow('B-1504');
        assert(!form(), '切到 B：B 没有草稿，不显示编辑器');
        await openRow('B-1501');
        assert(form(), '回到 A：恢复 A 的草稿编辑器');
        assert.equal(quantityInput().value, '3', '回到 A：恢复 A 填的数量');
        assert.equal(inForm('保存报工').disabled, false, '恢复的草稿取 A 这次的新详情读取作写入依据，可以保存');
        sb.click(inForm('取消'));
        await sb.turns(3);
        assert(!form(), '取消后 A 的草稿关闭');
        // 一、首次提交超时：结果未知，保存按钮转为按原键重放，不受新提交依据判断限制。
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增本次报工'));
        await sb.turns(2);
        form().reportValidity = () => true;
        sb.change(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量'), '1');
        outcomes.push(Object.assign(new Error('保存超时'), { code: 'timeout', confirmedUncommitted: false }));
        sb.submitForm(form());
        await sb.turns(4);
        assert.equal(executes.length, 1);
        assert.equal(inForm('保存报工').disabled, false, '结果未知：保存按钮转为重放，可点');
        assert.equal(inForm('保存报工').attributes['data-reason'], '', '重放不套新提交的依据判断');
        assert.equal(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量').disabled, true, '结果未知时草稿锁住');
        assert(inForm('重试核对上次结果'), '结果未知时反馈区给出重放入口');
        // 重放才收到明确过期拒绝：按原键、原票、原载荷发出；拒绝登记冻结的原票。
        outcomes.push(Object.assign(new Error('报工写票已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true }));
        sb.submitForm(form());
        await sb.turns(4);
        assert.equal(executes.length, 2);
        sameJson(executes.map(row => [row.request_key, row.write_token, row.input]), [0, 0].map(() => [executes[0].request_key, tok('1'), executes[0].input]),
          '重放沿用原键、原票、原载荷');
        assert.equal(inForm('保存报工').disabled, true, '重放被拒后新提交被拦');
        assert.equal(inForm('保存报工').attributes['data-reason'], '当前写入依据已过期，请点「刷新写入依据」刷新后再保存。');
        sb.submitForm(form());
        await sb.turns(4);
        assert.equal(executes.length, 2, '依据过期时直接提交发出 0 条命令');
        // 刷新写入依据：同一事实的新读取自动接纳（草稿照旧、写票随新详情），新提交带新票。
        generation = 2;
        sb.click(inForm('刷新写入依据'));
        await sb.turns(8);
        form().reportValidity = () => true;
        assert.equal(form().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次完成数量').value, '1', '自动接纳保留用户填的数量');
        assert(!inForm('刷新写入依据'), '自动接纳后不再提示刷新');
        sb.submitForm(form());
        await sb.turns(8);
        sameJson(executes.slice(2).map(row => row.write_token), [tok('2')], '恢复后的新提交带新票');
        // 这次提交确认后编辑器关闭、详情重读，再做“保存并继续”的两种情形。
        const createButton = () => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增本次报工');
        for (let i = 0; i < 200 && (form() || !createButton()); i++) await new Promise(resolve => setTimeout(resolve, 1));
        assert(!form(), '保存确认后编辑器关闭');
        executes.length = 0;
        // 二、保存成功后重读，任务写票仍是同一串：事实没有前进，不自动打开下一份草稿。
        await saveAndContinue();
        sameJson(executes.map(row => row.write_token), [tok('2')], '保存带当前任务写票');
        assert(!form(), '重读到同串写票：不自动打开下一份草稿');
        assert.equal(notice().textContent, '本页数据已过期，没有打开新的报工草稿。请点「刷新现场记录」后再新增。');
        // 事实前进（保存后重读到新写票）才自动打开下一份草稿。
        generation = 3;
        await saveAndContinue();
        sameJson(executes.map(row => row.write_token), [tok('2'), tok('2')], '第二次保存仍带当前详情里的写票');
        assert(form(), '保存后重读到推进的写票：自动打开下一份草稿');
        assert.equal(notice().textContent, '已核对最新报工，已打开新的报工草稿。');
        m.unmount();
        unsubscribe();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_m1_batch_resource_and_permission_write_basis_survive_close_reopen():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // R3-M1 回归（返修裁决单 4.8）：真实 command-session.js 的 useCommand + 真实宿主组件 + 真实子弹窗，
        // 只把网络层 API 换成可编排应答；锁住时按钮禁用且直接触发提交发出 0 条命令，满足权威恢复条件后才能用新票提交。
        // M1-⑤ 批次基础信息（无先行 409）：BatchWorkspace 按打开的批次持有详情写入依据（整份最新详情与最近一次刷新失败），兄弟编辑器关窗切换后不再用旧票。
        {
          const bRef = ref(1301), opRef = ref(1302), mRef = ref(1303), oRef = ref(1304);
          const mkBatch = (token, setupHours) => ({
            meta: { source: 'production', snapshot_ref: token }, warnings: [],
            data: {
              ref: bRef, business_code: 'B-1301', label: '轴', plan_code: null, status: 'pending', display_ready_status: 'yes',
              fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
              relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: 0, outsourcing_reference_count: 0, execution_reference_count: 0 },
              plan_membership: { state: 'not_in_plan', version: null }, pinned: false, pin_action: { allowed: false, reason_code: 'not_in_plan', reason: '不在当前正式计划里，不能钉死。' }, split_lineage: { tier: 'main', parent: null, children: [] },
              materials: { count: 0, requirements: [] }, template: { operation_count: 1, diagnostics: [] }, issues: [],
              operations: [{ ref: opRef, business_code: 'B-1301-10', sequence: 10, label: '车削', source: 'internal', resources: {},
                machine_ref: mRef, operator_ref: oRef, setup_hours: setupHours, unit_hours: 0.5, external_group: null, external_days: null, execution_state: 'pending', issues: [] }],
              write_context: { write_token: token, capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true,
              'batch.withdraw': false, 'batch.split_confirm': true, 'batch.unsplit_confirm': false }, blocked_reasons: [
              { action: 'batch.withdraw', message: '这个批次不在当前正式计划里，不需要撤出。' }, { action: 'batch.unsplit_confirm', message: '这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。' }] },
            },
          });
          let detailQueue = [], keySeq = 0;
          const submits = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'BatchAPI.js': {
              listPage: async () => ({ meta: { source: 'production', snapshot_ref: tok('l') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 }, create_context: { write_token: tok('n'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } }),
              detail: async () => {
                const next = detailQueue.length > 1 ? detailQueue.shift() : detailQueue[0];
                if (next instanceof Error) throw next;
                return next;
              },
              operationChoices: async () => ({
                data: {
                  machines: [{ ref: mRef, business_code: 'M1', label: '车床1', eligible: true }],
                  operators: [{ ref: oRef, business_code: 'O1', label: '工人1', eligible: true }],
                  suppliers: [], authorizations: [{ machine_ref: mRef, operator_ref: oRef }],
                },
              }),
              command: async (kind, action, _r, body) => {
                submits.push({ action, write_token: body.write_token, input: body.input });
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {}, warnings: [] };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'BatchControls.jsx': { BaseFields: () => R.createElement('div', { 'data-base-fields': '1' }), display: String, rawDateEntry: () => null, rawDateEntries: () => null },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { number: String, date: String, hours: String },
            'WorkbenchTerms.js': {
              refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', due_date: String, ready_date: String,
              operation_sources: { internal: '自制' }, execution_states: { pending: '待开工' },
              batch_priorities: { normal: '普通' }, ready_statuses: { yes: '已齐套' }, batch_statuses: { pending: '待排' },
            },
            'BatchTable.jsx': () => null,
            'BatchMaterialEditor.jsx': () => null,
            'BatchFiles.jsx': () => null,
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'BatchContract.js',
            'BatchForms.jsx', 'BatchOperationEditor.jsx', 'BatchDetail.jsx', 'BatchWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { BatchWorkspace } = getMod('BatchWorkspace.jsx');
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const modal = title => sb.document.find(n => n.attributes && n.attributes['data-modal'] === title);
          const opTitle = '工序 10 · 车削';
          const setupInput = () => modal(opTitle).findAll(n => n.tagName === 'INPUT')[0];
          const openBase = async () => { sb.click(btn('编辑基础信息')); await sb.turns(2); assert(modal('编辑批次基础信息'), '真实基础信息弹窗已打开'); };
          const cancelBase = async () => { sb.click(modal('编辑批次基础信息').find(n => n.tagName === 'BUTTON' && n.textContent === '取消')); await sb.turns(2); assert(!modal('编辑批次基础信息'), '真实基础信息弹窗已关闭'); };
          const openOperation = async () => {
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '补充资料'));
            await sb.turns(3);
            assert(modal(opTitle), '真实单工序弹窗已打开');
          };

          // ① 基础信息刷新拿到 T2 并采用 → 关窗 → 同批次单工序拿到最新工序（换型工时 3）与 T2。
          {
            submits.length = 0;
            detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('2'), 3)];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { entity_ref: bRef }, onNav: null }));
            await sb.turns(3);
            await openBase();
            sb.click(btn('刷新最新资料'));
            await sb.turns(3);
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            await cancelBase();
            await openOperation();
            assert.equal(setupInput().value, '3', 'M1-⑤①: 单工序弹窗拿到采用后的最新工序');
            assert.equal(btn('保存工序').disabled, false, 'M1-⑤①: 采用 T2 后单工序可保存');
            sb.change(setupInput(), '4');
            sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM'));
            await sb.turns(3);
            assert.equal(submits.length, 1);
            assert.equal(submits[0].action, 'operation_update');
            assert.equal(submits[0].write_token, tok('2'), 'M1-⑤①: 单工序提交最新批次写票 T2');
            // 宿主按这次回执重读列表与批次详情，读完才关窗；等读完再卸载，免得残留读取吃掉下一段的详情应答。
            for (let i = 0; i < 50 && modal(opTitle); i++) await sb.turns(1);
            assert(!modal(opTitle), 'M1-⑤①: 保存后刷新成功即关窗');
            m.unmount();
          }

          // ② 基础信息刷新 500 → 关窗 → 同批次单工序被详情写入依据的刷新失败锁住，直接提交 0 条旧票命令；单工序内刷新采用后恢复。
          {
            submits.length = 0;
            detailQueue = [mkBatch(tok('1'), 1), Object.assign(new Error('批次详情500'), { status: 500, code: 'internal_error' }), mkBatch(tok('2'), 3)];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { entity_ref: bRef }, onNav: null }));
            await sb.turns(3);
            await openBase();
            sb.click(btn('刷新最新资料'));
            await sb.turns(3);
            assert(sb.document.body.textContent.includes('批次详情500'));
            await cancelBase();
            await openOperation();
            const lockedSave = btn('保存工序');
            assert.equal(lockedSave.disabled, true, 'M1-⑤②: 基础信息刷新失败后单工序保存锁住');
            assert.equal(lockedSave.attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。');
            sb.change(setupInput(), '4');
            sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM'));
            await sb.turns(3);
            assert.equal(submits.length, 0, 'M1-⑤②: 直接提交表单发出 0 条旧票命令');
            sb.click(modal(opTitle).find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            sb.click(modal(opTitle).find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
            await sb.turns(3);
            assert.equal(btn('保存工序').disabled, false, 'M1-⑤②: 单工序刷新采用 T2 后解锁');
            sb.change(setupInput(), '4');
            sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM'));
            await sb.turns(3);
            assert.equal(submits.length, 1);
            assert.equal(submits[0].write_token, tok('2'), 'M1-⑤②: 恢复后提交新票 T2');
            await sb.turns(3);
            assert(!modal(opTitle), 'M1-⑤②: 保存后刷新成功即关窗');
            m.unmount();
          }
          unsubscribe();
        }

        // M1-⑥ 基础资料：命令会话归宿主 ResourceWorkspace；新增 409 或局部刷新失败后取消重开仍锁住 T1；人员授权确认阶段 P 被 409 拒绝不误锁人员详情票 T。
        {
          const opRef = ref(1401), mRef = ref(1402), matRef = ref(1403);
          const ctx = (token, caps) => ({ write_token: token, capabilities: caps, blocked_reasons: [] });
          let listFail = null, listToken = tok('2'), keySeq = 0, detailToken = tok('t'), previewFail = null, material = { token: tok('m'), spec: '' };
          const rejectTokens = new Set(), submits = [], previews = [], previewRows = [];
          const materialEntity = () => ({
            ref: matRef, business_code: 'MAT-1', label: '钢材', status: 'active', issues: [],
            fields: { spec: material.spec, unit: 'kg', stock_qty: 10, remark: '' }, relationships: { batch_requirement_count: 0 },
            write_context: ctx(material.token, { 'material.update': true, 'material.delete': true }),
          });
          const operator = token => ({
            ref: opRef, business_code: 'O-1401', label: '王五', status: 'active', issues: [],
            fields: { status: 'active' },
            relationships: { machine_permissions: [{ machine_ref: mRef, business_code: 'M1', label: '车床', skill_level: 'normal', is_primary: 'no' }] },
            write_context: ctx(token, { 'operator.update': true, 'operator.machine_permissions': true, 'operator.delete': true }),
          });
          const page = entities => ({ number: 1, size: 20, total: entities.length, pages: 1 });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': {
              forNamespace: () => ({
                listPage: async kind => {
                  if (kind === 'material' && listFail) throw listFail;
                  return {
                    meta: { source: 'production', snapshot_ref: tok('l') }, warnings: [],
                    data: kind === 'operator'
                      ? { entities: [operator(tok('t'))], page: page([1]), create_context: ctx(tok('k'), { 'operator.create': true }) }
                      : { entities: [materialEntity()], page: page([1]), create_context: ctx(listToken, { 'material.create': true }) },
                  };
                },
                list: async kind => {
                  if (kind === 'machine') return { meta: { snapshot_ref: tok('l') }, warnings: [], data: { entities: [{ ref: mRef, business_code: 'M1', label: '车床' }], page: page([1]) } };
                  throw new Error('新增刷新走宿主 list.reloadAndWait(listPage)，不得发私有 api.list');
                },
                detail: async kind => ({ meta: { source: 'production', snapshot_ref: tok('d'), as_of: '2026-10-12T08:00:00' }, warnings: [], data: kind === 'material' ? materialEntity() : operator(detailToken) }),
                machinePermissionChoices: async () => ({ operator_ref: opRef, op_types: [], machines: [{ machine_ref: mRef, business_code: 'M1', label: '车床', status: 'active', op_type_refs: [], qualified: true }] }),
                machinePermissionsPreview: async (_ref, body) => {
                  previews.push(body.write_token); previewRows.push(body.machine_permissions);
                  if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
                  return { preview_ref: tok(String(previews.length + 4)), rows: [{ entity_ref: mRef, business_code: 'M1', label: '车床', result: 'update', changes: { skill_level: { before: 'normal', after: 'expert' } } }],
                    write_context: ctx(tok(String(previews.length + 4)), { 'operator.machine_permissions': true }) };
                },
                command: async (kind, action, _r, body) => {
                  submits.push({ kind, action, write_token: body.write_token });
                  if (rejectTokens.has(body.write_token)) throw Object.assign(new Error('写入依据已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: kind === 'operator' ? opRef : ref(1499) }, warnings: [] };
                },
              }),
              useCounts: () => ({ summary: { reloadAndWait: async () => {} } }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTables.jsx': Object.assign(({ entities, onOpen }) => R.createElement('div', null, entities.map(row =>
              R.createElement('button', { key: row.ref, onClick: () => onOpen(row.ref) }, '查看 ' + row.business_code))), { Pager: () => null }),
            'ResourceTableFilterModel.js': { rules: f => f },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': () => null,
            'ResourceMetrics.jsx': () => null,
            'ResourceDetailRelations.jsx': () => null,
            'MachineDowntimePanel.jsx': () => null,
            'OperatorCalendarPanel.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': {
              op_type_categories: { internal: '自制', external: '外协' }, merge_modes: { merged: '整段合并' }, refresh_latest: '刷新最新资料',
              personal_calendar: '个人日历', data_as_of: String, outcomes: { done: x => x + '完成' },
              skill_levels: { normal: '普通', expert: '熟练' }, primary_machine: { no: '否', yes: '是' },
            },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'ResourceForms.jsx', 'OperatorMachinePermissions.jsx', 'ResourceWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { ResourceWorkspace } = getMod('ResourceWorkspace.jsx');
          const host = { attachedFiles: () => [], supports: () => false };
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const createModal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '新增物料');
          const mountNode = async node => {
            const m = sb.mount(R.createElement(ResourceWorkspace, { host, initialNode: node, admittedTarget: { context: null }, onNavigate() {} }));
            await sb.turns(3);
            return m;
          };
          const openCreate = async () => { sb.click(btn('新增物料')); await sb.turns(2); assert(createModal(), '真实新增物料弹窗已打开'); };
          const fillCreate = () => {
            const form = createModal().find(n => n.tagName === 'FORM');
            sb.change(form.find(n => n.tagName === 'INPUT' && n.attributes.name === 'business_code'), 'MAT-NEW');
            sb.change(form.find(n => n.tagName === 'INPUT' && n.attributes.name === 'label'), '新钢材');
            sb.change(form.find(n => n.tagName === 'SELECT' && n.attributes.name === 'status'), 'active');
          };
          const submitCreate = async () => { sb.submitForm(createModal().find(n => n.tagName === 'FORM')); await sb.turns(3); };
          const closeCreate = async () => {
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
            await sb.turns(2);
            assert(!createModal(), '新增物料弹窗已关闭');
          };
          const saveButton = () => createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '保存');

          // ① 新增 409：取消重开仍锁住 T1，直接提交 0 条；刷新走宿主 list.reloadAndWait 读到 T2 后恢复。
          {
            submits.length = 0; rejectTokens.clear(); rejectTokens.add(tok('1')); listFail = null; listToken = tok('1');
            const m = await mountNode('material');
            await openCreate();
            fillCreate();
            await submitCreate();
            sameJson(submits.map(row => row.write_token), [tok('1')]);
            await closeCreate();
            await openCreate();
            fillCreate();
            assert.equal(saveButton().disabled, true, 'M1-⑥①: 新增 409 后取消重开保存仍锁住');
            assert.equal(saveButton().attributes['data-reason'], '当前资料已变化，请先点「刷新最新资料」核对后再保存。');
            await submitCreate();
            assert.equal(submits.length, 1, 'M1-⑥①: 重开后直接提交发出 0 条重复 T1 命令');
            listToken = tok('2');
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert.equal(saveButton().disabled, false, 'M1-⑥①: 刷新读到 T2 后解锁');
            await submitCreate();
            sameJson(submits.map(row => row.write_token), [tok('1'), tok('2')], 'M1-⑥①: 恢复后提交新票 T2');
            m.unmount();
          }

          // ② A5 新增弹窗内刷新失败：直接走宿主同一个 list.reloadAndWait，失败时锁住保存并显示错误；
          //    再次点「刷新最新资料」成功，一次清除宿主 list.error、更新可见列表并发布新票 T2 解锁保存！
          {
            submits.length = 0; rejectTokens.clear(); listFail = null; listToken = tok('1');
            const m = await mountNode('material');
            await openCreate();
            fillCreate();
            listFail = Object.assign(new Error('新增依据刷新500'), { status: 500, code: 'internal_error' });
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert(createModal().textContent.includes('新增依据刷新500'));
            assert.equal(saveButton().disabled, true, 'M1-⑥②: 宿主列表刷新失败后保存锁住');
            assert.equal(saveButton().attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。');
            await submitCreate();
            assert.equal(submits.length, 0, 'M1-⑥②: 失败期间直接提交发出 0 条旧票 T1 命令');
            listFail = null; listToken = tok('2');
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert(!createModal().textContent.includes('新增依据刷新500'), 'M1-⑥②: 宿主流单源刷新成功后清除残留 list.error');
            assert.equal(saveButton().disabled, false, 'M1-⑥②: 再次刷新成功后解锁');
            await submitCreate();
            sameJson(submits.map(row => row.write_token), [tok('2')], 'M1-⑥②: 恢复后提交新票 T2');
            m.unmount();
          }

          // ③ 人员设备授权：确认阶段预检票 P 被 409 拒绝只登记 P，人员详情票 T 不被误锁，可立刻用 T 重新预检并提交新预检票。
          {
            submits.length = 0; rejectTokens.clear(); previews.length = 0;
            rejectTokens.add(tok('5'));
            const m = await mountNode('operator');
            sb.click(btn('查看 O-1401'));
            await sb.turns(3);
            sb.click(btn('编辑可操作设备'));
            await sb.turns(3);
            const ompModal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '可操作设备 · O-1401 · 王五');
            assert(ompModal(), '真实人员设备授权弹窗已打开');
            sb.change(ompModal().find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '技能等级 M1'), 'expert');
            sb.click(btn('预览变更'));
            await sb.turns(3);
            sameJson(previews, [tok('t')], 'M1-⑥③: 首次预检带人员详情票 T');
            sb.click(btn('确认保存设备关联'));
            await sb.turns(3);
            sameJson(submits.map(row => row.write_token), [tok('5')], 'M1-⑥③: 确认提交带预检票 P');
            assert(!btn('确认保存设备关联'), 'M1-⑥③: P 被拒后旧预检确认入口撤下，不能再提交 P');
            const reinspect = btn('预览变更');
            assert.equal(reinspect.disabled, false, 'M1-⑥③: 人员详情票 T 未被误锁，可直接重新预检');
            assert.equal(reinspect.attributes['data-reason'], '');
            // 开始重检不清上一笔确认拒绝：这次预检遇普通 500 失败时两条反馈各自可见；再次预检成功发布才结束那笔拒绝。
            previewFail = Object.assign(new Error('设备关联预检读取失败'), { status: 500, code: 'internal_error', confirmedUncommitted: false });
            sb.click(reinspect);
            await sb.turns(3);
            assert(ompModal().textContent.includes('设备关联预检读取失败'), 'M1-⑥③: 重检失败的错误可见');
            assert(ompModal().textContent.includes('写入依据已过期'), 'M1-⑥③: 开始重检不清上一笔确认拒绝');
            sb.click(btn('预览变更'));
            await sb.turns(3);
            sameJson(previews, [tok('t'), tok('t'), tok('t')], 'M1-⑥③: 重新预检仍带仍有效的人员详情票 T');
            assert(!ompModal().textContent.includes('写入依据已过期'), 'M1-⑥③: 新预检发布后结束上一笔确认拒绝');
            sb.click(btn('确认保存设备关联'));
            await sb.turns(3);
            sameJson(submits.map(row => row.write_token), [tok('5'), tok('7')], 'M1-⑥③: 新预检票 P2 提交成功');
            m.unmount();
          }

          // ④ 人员设备授权预检带人员详情票 T 被明确判过期：登记 T，改动设备行清掉错误后仍不能再用 T 预检；
          //   重读人员详情发布新资料并采用后用新票预检。预检 404（所选设备已不存在）不连坐人员详情票。
          {
            submits.length = 0; rejectTokens.clear(); previews.length = 0; detailToken = tok('t');
            const m = await mountNode('operator');
            sb.click(btn('查看 O-1401'));
            await sb.turns(3);
            sb.click(btn('编辑可操作设备'));
            await sb.turns(3);
            const ompModal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '可操作设备 · O-1401 · 王五');
            const level = () => ompModal().find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '技能等级 M1');
            const staleReason = '人员设备关联已变化，请先刷新最新资料核对后再预检。';
            previewFail = Object.assign(new Error('人员资料已变化'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
            sb.change(level(), 'expert');
            sb.click(btn('预览变更'));
            await sb.turns(3);
            sameJson(previews, [tok('t')], 'M1-⑥④: 预检带人员详情票 T');
            sb.change(level(), 'normal');
            sb.change(level(), 'expert');
            assert(!ompModal().textContent.includes('人员资料已变化'), 'M1-⑥④: 改动设备行清掉了上次预检错误');
            assert.equal(btn('预览变更').disabled, true, 'M1-⑥④: 改动设备行后仍锁住已被判过期的人员详情票 T');
            assert.equal(btn('预览变更').attributes['data-reason'], staleReason);
            sb.click(btn('预览变更'));
            await sb.turns(3);
            assert.equal(previews.length, 1, 'M1-⑥④: 被拒的 T 不再发出预检');
            detailToken = tok('u');
            sb.click(btn('刷新最新资料'));
            await sb.turns(3);
            assert.equal(btn('预览变更').attributes['data-reason'], '已读取最新设备关联，请先采用最新资料后再预检。', 'M1-⑥④: 读到新资料先等采用');
            sb.click(btn('采用最新资料并保留编辑'));
            await sb.turns(2);
            assert.equal(btn('预览变更').attributes['data-reason'], '', 'M1-⑥④: 采用新资料后恢复预检');
            previewFail = Object.assign(new Error('所选设备已不存在'), { status: 404, code: 'entity_not_found', confirmedUncommitted: true });
            sb.click(btn('预览变更'));
            await sb.turns(3);
            sameJson(previews, [tok('t'), tok('u')], 'M1-⑥④: 采用后用新票 U 预检');
            assert.equal(previewRows.at(-1)[0].skill_level, 'expert', 'M1-⑥④: 采用最新资料保留本地改动');
            sb.change(level(), 'normal');
            sb.change(level(), 'expert');
            assert.equal(btn('预览变更').attributes['data-reason'], '', 'M1-⑥④: 预检 404 不连坐人员详情票');
            sb.click(btn('预览变更'));
            await sb.turns(3);
            sameJson(previews, [tok('t'), tok('u'), tok('u')], 'M1-⑥④: 预检 404 后仍可用 U 重新预检');
            assert(btn('确认保存设备关联'), 'M1-⑥④: 重新预检成功后可确认');
            m.unmount();
          }

          // ⑤ 基础资料编辑表单：保存 409 登记写票 T；刷新成功即接纳——本地改动保留、远端改动并入，没有采用按钮，直接用新票保存。
          {
            submits.length = 0; rejectTokens.clear(); material = { token: tok('m'), spec: '' };
            rejectTokens.add(tok('m'));
            const m = await mountNode('material');
            sb.click(btn('查看 MAT-1'));
            await sb.turns(3);
            sb.click(btn('编辑'));
            await sb.turns(3);
            const editModal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '编辑物料');
            const input = name => editModal().find(n => n.tagName === 'INPUT' && n.attributes.name === name);
            const save = () => editModal().find(n => n.tagName === 'BUTTON' && n.textContent === '保存');
            sb.change(input('label'), '钢材改');
            sb.submitForm(editModal().find(n => n.tagName === 'FORM'));
            await sb.turns(3);
            sameJson(submits.map(row => row.write_token), [tok('m')], 'M1-⑥⑤: 首次保存带详情票 T');
            assert.equal(save().disabled, true, 'M1-⑥⑤: 保存 409 后锁住旧票');
            assert.equal(save().attributes['data-reason'], '当前资料已变化，请先点「刷新最新资料」核对后再保存。');
            material = { token: tok('v'), spec: 'φ20' };
            sb.click(editModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert.equal(input('label').value, '钢材改', 'M1-⑥⑤: 刷新后保留本地改动');
            assert.equal(input('spec').value, 'φ20', 'M1-⑥⑤: 刷新后并入远端改动');
            assert(editModal().textContent.includes('最新资料已刷新'), 'M1-⑥⑤: 提示已接纳最新资料');
            assert(!editModal().find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用')), 'M1-⑥⑤: 基础资料表单没有采用按钮');
            assert.equal(save().disabled, false, 'M1-⑥⑤: 接纳新资料后直接可保存');
            sb.submitForm(editModal().find(n => n.tagName === 'FORM'));
            await sb.turns(3);
            sameJson(submits.map(row => row.write_token), [tok('m'), tok('v')], 'M1-⑥⑤: 用新票 V 保存');
            m.unmount();
          }
          unsubscribe();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_r_resource_live_dispatches_each_entry_receipt():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // ResourceLive 三种入口的回执接法：目录维护把回执和关闭都交回打开它的表单，有回执时另推进宿主版本让背景列表与汇总重读；
        // 资料与全局日历文件导入确收后窗口留着，按回执写后读结算：等打开它的页面经 request.reload 重读完才关窗，
        // 再把回执交回资源页（或经 onNotice 交给日历页提示），宿主版本不动；重读进行中锁住关闭，重读失败留窗，手动关闭补交回执一次。
        // 批量删除回执直接交回资源页、保留回执窗。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        let ws = null, catalog = null, file = null, calendarFile = null;
        const capture = (set, marker) => props => { set(props); return marker ? R.createElement('div', { 'data-open': marker }) : null; };
        const open = marker => Boolean(sb.document.find(n => n.attributes && n.attributes['data-open'] === marker));
        sb.ctx.__wbStubs = {
          'ResourceWorkspace.jsx': Object.assign(capture(p => { ws = p; }), { navigation: () => ({ context: null }) }),
          'ResourceCatalog.jsx': capture(p => { catalog = p; }, 'catalog'),
          'ResourceFileActions.jsx': capture(p => { file = p; }, 'file'),
          'CalendarFileActions.jsx': capture(p => { calendarFile = p; }, 'calendar-file'),
          'RelationFileActions.jsx': () => null,
          'ResourceMaterialActions.jsx': () => null,
          'ProcessWorkspace.jsx': () => null,
          'ResourceCalendar.jsx': () => null,
          'CalendarFileContract.js': { labels: { work_calendar: '工作日历', operator_calendar: '个人日历' } },
          'RelationFileContract.js': { labels: { operator_machine: '可操作设备' } },
          'ResourceControls.jsx': controlsStub(R),
        };
        const getMod = sb.load(['shared/contract/kit.js', 'ResourceLive.jsx']);
        const { ResourceLive } = getMod('ResourceLive.jsx');
        const m = sb.mount(R.createElement(ResourceLive, { onNavigate() {}, initialContext: {} }));
        const act = fn => sb.ctx.ReactDOM.flushSync(fn);
        const committedAt = [], closed = [], fileReceipts = [];
        // 目录维护：有回执时推进宿主版本一次，回执原样交回表单并关窗；无回执关闭只交回表单，宿主版本不动。
        act(() => ws.host.openCatalog('machine_group', { onCommitted: (...args) => committedAt.push(args), onClosed: () => closed.push('catalog') }));
        assert(open('catalog'), '目录维护窗已打开');
        act(() => catalog.onCommitted('catalog-receipt', [{ ref: ref(1), deleted: false }]));
        sameJson(committedAt, [['catalog-receipt', [{ ref: ref(1), deleted: false }]]], '目录维护回执原样交回表单');
        assert.equal(open('catalog'), false, '目录维护有回执后关窗');
        assert.equal(ws.externalRevision, 1, '目录维护回执推进宿主版本一次');
        act(() => ws.host.openCatalog('shift_profile', { onCommitted: (...args) => committedAt.push(args), onClosed: () => closed.push('catalog') }));
        act(() => catalog.onClose());
        sameJson(closed, ['catalog'], '目录维护关闭交回表单');
        assert.equal(open('catalog'), false);
        assert.equal(ws.externalRevision, 1, '目录维护无回执关闭不推进宿主版本');
        // 资源导入：确收后等资源页按 request.reload 重读完才关窗并交回回执；重读进行中导入窗拿到 loading 的结算，关闭不生效。
        const calNotices = [];
        let reloads = 0, releaseReload = null;
        const deferredReload = () => { reloads++; return new Promise(resolve => { releaseReload = resolve; }); };
        const fileReceipt = { result: 'committed', receipt_ref: tok('f'), data: {} };
        act(() => ws.host.openImport('machine', { refs: [], scope: {}, reload: deferredReload, onCommitted: receipt => fileReceipts.push(receipt) }));
        assert.equal(file.settlement.loading, false, '导入确收前结算空闲');
        act(() => file.onCommitted(fileReceipt));
        await sb.turns(2);
        assert.equal(reloads, 1, '资源导入确收后按 request.reload 重读资源页一次');
        assert(open('file') && file.settlement.loading === true, '资源页重读进行中导入窗留着，结算为重读中');
        sameJson(fileReceipts, [], '资源页重读完之前不交回回执');
        act(() => file.onClose());
        assert(open('file'), '重读进行中关闭导入窗不生效');
        releaseReload();
        await sb.turns(2);
        sameJson(fileReceipts, [fileReceipt], '资源页重读完后导入回执交回资源页一次');
        assert.equal(open('file'), false, '资源页重读完后关窗');
        assert.equal(ws.externalRevision, 1, '资源导入回执不推进宿主版本');
        // 资源页重读失败：导入窗留着并带着结算错误（窗内给「刷新保存结果」）；手动关闭补交这张回执一次。
        const fileReceipt2 = { result: 'committed', receipt_ref: tok('g'), data: {} };
        act(() => ws.host.openImport('machine', { refs: [], scope: {}, reload: async () => { throw new Error('资源页重读失败'); }, onCommitted: receipt => fileReceipts.push(receipt) }));
        act(() => file.onCommitted(fileReceipt2));
        await sb.turns(2);
        assert(open('file') && file.settlement.error && file.settlement.error.message === '资源页重读失败', '资源页重读失败时导入窗留着并带结算错误');
        sameJson(fileReceipts, [fileReceipt], '资源页重读失败时不交回回执');
        act(() => file.onClose());
        sameJson(fileReceipts, [fileReceipt, fileReceipt2], '重读失败后手动关闭补交回执，只交一次');
        assert.equal(open('file'), false, '手动关闭导入窗');
        // 批量删除：回执直接交回资源页，保留回执窗直至手动关闭。
        act(() => ws.host.openBulk('machine', { refs: [ref(2)], scope: {}, onCommitted: receipt => fileReceipts.push(receipt) }));
        act(() => file.onCommitted('bulk-receipt'));
        sameJson(fileReceipts, [fileReceipt, fileReceipt2, 'bulk-receipt'], '批量删除回执交回资源页');
        assert(open('file'), '批量删除保留回执窗');
        act(() => file.onClose());
        assert.equal(open('file'), false, '批量删除回执窗手动关闭');
        // 全局日历文件导入：等日历页按 request.reload 重读完（本月与资料汇总）才关窗并经 onNotice 交给日历页提示，宿主版本不动。
        act(() => ws.host.openCalendarFile('import', { refs: [], scope: {}, reload: deferredReload, onNotice: item => calNotices.push(item) }));
        act(() => calendarFile.onCommitted({
          result: 'committed', receipt_ref: tok('d'),
          warnings: [{ code: 'cal_warn', message: '含假期排班。' }],
          data: { summary: { new: 2, update: 1, unchanged: 0 } },
        }));
        await sb.turns(2);
        assert.equal(reloads, 2, '全局日历导入确收后按 request.reload 重读日历页一次');
        assert(open('calendar-file') && calendarFile.settlement.loading === true, '日历页重读进行中导入窗留着');
        assert.equal(calNotices.length, 0, '日历页重读完之前不给导入提示');
        releaseReload();
        await sb.turns(2);
        assert.equal(open('calendar-file'), false, '日历页重读完后关窗');
        assert.equal(ws.externalRevision, 1, '全局日历导入回执不推进宿主版本，页面自己的重读就是刷新');
        assert.equal(calNotices.length, 1);
        assert(calNotices[0].message.includes('新增 2 条') && calNotices[0].message.includes('更新 1 条'));
        assert.equal(calNotices[0].issues.length, 1);
        sameJson(closed, ['catalog'], '其余入口关闭不通知目录维护');
        m.unmount();

        // 目录改名后背景列表跟着更新（真实 ResourceLive、资源页、表单、表格与写入会话，只替换资源读写和目录窗本身）：
        // 设备编辑窗里维护设备组，只浏览就关闭不重读；改名确收后编辑窗还开着，背景列表已显示新组名、编辑详情重读与汇总重读各自保真，窗内未保存的名称保住；
        // 新增设备窗里维护设备组改名确收后直接消费宿主列表刷新交出的 create_context，零 api.list 双读，列表刷新期间保住草稿并禁用旧票提交。
        {
          const M1 = ref(1501), G1 = ref(1502), T1 = ref(1503);
          const server = { group: '一组', version: 1 };
          const pageReads = [], listReads = [], detailReads = [], countKeys = [], catalogChanges = [], submits = [];
          let keySeq = 0, catalogProps = null, pendingPageResolve = null, holdNextPage = false;
          const writeContext = (token, capabilities) => ({ write_token: token, capabilities, blocked_reasons: [] });
          const machine = () => ({ ref: M1, business_code: 'M-1501', label: '车床', status: 'active', issues: [], fields: { category: 'internal' },
            relationships: { op_types: [{ ref: T1, business_code: 'T-1', label: '车削', status: 'active' }], op_type_refs: [T1],
              group: { ref: G1, business_code: 'G-1', label: server.group, status: 'active' }, group_ref: G1, counts: {} },
            write_context: writeContext(tok('abc'[server.version - 1]), { 'machine.update': true, 'machine.delete': true }) });
          const envelope = data => ({ meta: { source: 'production', snapshot_ref: tok(String(server.version)), as_of: '2026-10-12T08:00:00' }, warnings: [], data });
          const listing = () => envelope({ entities: [machine()], page: { number: 1, size: 20, total: 1, pages: 1 },
            create_context: writeContext(tok('klm'[server.version - 1]), { 'machine.create': true }) });
          const api = {
            listPage: async (kind, scope) => {
              pageReads.push([kind, scope.snapshot_ref || null]);
              if (holdNextPage) {
                holdNextPage = false;
                await new Promise(resolve => { pendingPageResolve = resolve; });
              }
              return listing();
            },
            list: async (kind, scope) => { listReads.push([kind, scope]); return listing(); },
            detail: async (kind, entityRef) => { detailReads.push([kind, entityRef]); return envelope(machine()); },
            command: async (kind, action, entityRef, body) => {
              submits.push({ action, write_token: body.write_token, input: body.input });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: entityRef || ref(1509) }, warnings: [] };
            },
          };
          const sbLive = createSandbox({});
          const RL = sbLive.ctx.React;
          sbLive.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => api, useCounts: key => { countKeys.push(key); return { summary: { reloadAndWait: async () => {} } }; } },
            'ResourceCatalog.jsx': props => { catalogProps = props; return RL.createElement('div', { 'data-open': 'catalog' }); },
            'ResourceControls.jsx': Object.assign(controlsStub(RL), {
              // 关系选择器只留目录维护入口；关系显示读投影里的关系对象名称（ResourceControls.relationLabels 的口径）。
              Choice: ({ field, onCatalog, disabled }) => field.catalog ? RL.createElement('button', { type: 'button', disabled: Boolean(disabled),
                onClick: () => onCatalog(field, changes => catalogChanges.push(changes)) }, '维护' + field.label) : null,
              Relation: ({ entity, field }) => RL.createElement('span', { 'data-relation': field },
                [].concat(entity.relationships[{ group_ref: 'group', op_type_refs: 'op_types' }[field]] || []).map(item => item.label).join('、') || '未选'),
            }),
            'ResourceTableHeader.jsx': ({ column }) => column.title,
            'ResourceTableFilterModel.js': { rules: f => f },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': () => null, 'ResourceMetrics.jsx': () => null, 'ResourceDetailRelations.jsx': () => null,
            'MachineDowntimePanel.jsx': () => null, 'OperatorCalendarPanel.jsx': () => null, 'OperatorMachinePermissions.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { op_type_categories: { internal: '自制', external: '外协' }, merge_modes: { merged: '整段合并' }, refresh_latest: '刷新最新资料',
              personal_calendar: '个人日历', data_as_of: String, outcomes: { done: x => x + '完成' } },
            'CalendarFileContract.js': { labels: {} }, 'RelationFileContract.js': { labels: {} },
            'ProcessWorkspace.jsx': () => null, 'ResourceCalendar.jsx': () => null, 'CalendarFileActions.jsx': () => null,
            'RelationFileActions.jsx': () => null, 'ResourceMaterialActions.jsx': () => null, 'ResourceFileActions.jsx': () => null,
          };
          const getLive = sbLive.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js',
            'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/query.js',
            'ResourceForms.jsx', 'ResourceTables.jsx', 'ResourceWorkspace.jsx', 'ResourceLive.jsx']);
          const LiveGuards = getLive('WorkbenchGuards.js').default;
          const unsubscribe = LiveGuards.subscribe(p => { if (p) LiveGuards.resolvePrompt(p.id, true); });
          const Live = getLive('ResourceLive.jsx').ResourceLive;
          const modal = title => sbLive.document.find(n => n.attributes && n.attributes['data-modal'] === title);
          const button = (text, within) => within.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const input = (title, name) => modal(title).find(n => n.tagName === 'INPUT' && n.attributes.name === name);
          const shownGroup = () => sbLive.document.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '设备列表')
            .find(n => n.attributes && n.attributes['data-relation'] === 'group_ref').textContent;
          const catalogOpen = () => Boolean(sbLive.document.find(n => n.attributes && n.attributes['data-open'] === 'catalog'));
          // 目录窗确收：后端设备组改了名，设备的写入依据随之换票；目录窗把回执与本窗内的改动交给宿主（ResourceCatalog.finish）。
          const renameGroup = async label => {
            server.group = label; server.version += 1;
            sbLive.ctx.ReactDOM.flushSync(() => catalogProps.onCommitted({ ok: true, result: 'committed', receipt_ref: tok('c'), data: { entity_ref: G1 } },
              [{ ref: G1, deleted: false, business_code: 'G-1', label, status: 'active', fields: {} }]));
            await sbLive.turns();
          };
          const live = sbLive.mount(RL.createElement(Live, { onNavigate() {}, initialContext: { source: 'production', kind: 'machine', entity_ref: M1 } }));
          await sbLive.turns();
          assert.equal(shownGroup(), '一组');
          sameJson(pageReads, [['machine', null]]);
          sbLive.click(button('编辑', modal('设备详情')));
          await sbLive.turns();
          assert(modal('编辑设备'), '真实设备编辑窗已打开');
          sbLive.change(input('编辑设备', 'label'), '车床改');
          sbLive.click(button('维护设备组', modal('编辑设备')));
          await sbLive.turns();
          assert(catalogOpen(), '设备组维护窗已打开');
          sbLive.ctx.ReactDOM.flushSync(() => catalogProps.onClose());
          await sbLive.turns();
          assert(!catalogOpen());
          sameJson(pageReads, [['machine', null]], '目录窗只浏览就关闭：背景列表不重读');
          sameJson(Array.from(new Set(countKeys)), ['0:0'], '目录窗只浏览就关闭：汇总不重读');
          sbLive.click(button('维护设备组', modal('编辑设备')));
          await sbLive.turns();
          await renameGroup('二组');
          assert(!catalogOpen(), '目录改名确收后关窗');
          assert(modal('编辑设备'), '编辑窗还开着');
          assert.equal(shownGroup(), '二组', '目录改名确收后背景列表显示新组名');
          sameJson(pageReads, [['machine', null], ['machine', null]], '背景列表丢开旧票重读一次');
          assert.equal(detailReads.length, 2, '编辑表单目录改名后重读一次详情拿新写票');
          sameJson(listReads, [], '编辑路径零多余 api.list 读取');
          sameJson(Array.from(new Set(countKeys)), ['0:0', '0:1'], '汇总随宿主版本重读');
          sameJson(catalogChanges, [[{ ref: G1, deleted: false, business_code: 'G-1', label: '二组', status: 'active', fields: {} }]], '目录改动原样交回设备组选择');
          assert.equal(input('编辑设备', 'label').value, '车床改', '编辑窗里未保存的名称保住');
          assert.equal(input('编辑设备', 'label').disabled, false, '编辑窗仍可接着编辑');
          assert.equal(button('保存', modal('编辑设备')).disabled, false, '编辑窗接着可以保存');
          sbLive.click(button('取消', modal('编辑设备')));
          await sbLive.turns();
          assert(!modal('编辑设备'), '取消编辑');
          assert.equal(shownGroup(), '二组', '取消编辑回到列表仍是新组名');
          sbLive.click(button('新增设备', sbLive.document));
          await sbLive.turns();
          assert(modal('新增设备'), '真实新增设备窗已打开');
          sbLive.change(input('新增设备', 'business_code'), 'M-NEW');
          sbLive.change(input('新增设备', 'label'), '新车床');
          sbLive.change(modal('新增设备').find(n => n.tagName === 'SELECT' && n.attributes.name === 'status'), 'active');
          sbLive.click(button('维护设备组', modal('新增设备')));
          await sbLive.turns();
          holdNextPage = true;
          server.group = '三组'; server.version += 1;
          sbLive.ctx.ReactDOM.flushSync(() => catalogProps.onCommitted({ ok: true, result: 'committed', receipt_ref: tok('c'), data: { entity_ref: G1 } },
            [{ ref: G1, deleted: false, business_code: 'G-1', label: '三组', status: 'active', fields: {} }]));
          await sbLive.turns();
          assert.equal(input('新增设备', 'business_code').value, 'M-NEW', '宿主列表刷新期间新增窗已填编号保住');
          assert.equal(input('新增设备', 'label').value, '新车床', '宿主列表刷新期间新增窗已填名称保住');
          assert.equal(button('保存', modal('新增设备')).disabled, true, '宿主列表刷新期间禁用旧票保存');
          assert.equal(pendingPageResolve !== null, true, '宿主列表刷新正在进行');
          pendingPageResolve();
          pendingPageResolve = null;
          await sbLive.turns();
          assert.equal(shownGroup(), '三组', '新增窗开着时背景列表显示新组名');
          assert.equal(pageReads.length, 3, '背景列表随这次确收仅重读一次');
          sameJson(listReads, [], '新增表单目录改名后直接消费宿主列表 create_context，零 api.list 双读');
          assert.equal(button('保存', modal('新增设备')).disabled, false, '宿主列表刷新完成后启用新票保存');
          assert.equal(input('新增设备', 'business_code').value, 'M-NEW', '新增窗已填编号保住');
          assert.equal(input('新增设备', 'label').value, '新车床', '新增窗已填名称保住');
          sbLive.submitForm(modal('新增设备').find(n => n.tagName === 'FORM'));
          await sbLive.turns();
          sameJson(submits.map(row => [row.action, row.write_token, row.input.business_code, row.input.label]), [['create', tok('m'), 'M-NEW', '新车床']],
            '新增用改名后读到的新票保存，已填内容原样提交');
          unsubscribe();
          live.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_process_restored_sort_is_admitted_once_by_the_resource_host():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 工艺排序只在恢复入口准入一次：资源页父层（ResourceLive → ResourceWorkspace.navigation → ProcessReadView.read）核过恢复的排序，
        // 把已准入的上下文交给工艺页；工艺页不再从头解析，表格、下一次点击与动作直接读 scope.sort，列面候选按不带排序的范围读。
        // 发给后端的排序形状与保存的浏览位置键不变。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const reads = [], headers = {}, snapshots = [];
        let fileRequest = null;
        sb.ctx.__wbStubs = {
          // 准入失败时资源页按默认资料页打开，它的列表读取挂起不答。
          'resource-api.js': { forNamespace: () => ({ listPage: () => new Promise(() => {}) }), useCounts: () => ({ summary: { reloadAndWait: async () => {} } }) },
          'shared/session/command-session.js': { useCommand: () => commandStub({ busy: false, phase: 'idle', unconfirmed: false }) },
          'shared/session/write-basis.js': { useWriteBasis: () => ({ current: null }) },
          'ProcessAPI.js': {
            listPage: async (_kind, scope) => {
              reads.push(JSON.parse(JSON.stringify(scope)));
              return { meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [], data: { entities: [],
                page: { number: scope.page, size: 20, total: 30, pages: 2 }, metrics: { counts: { total: 30, route: 30, source: 0, hours: 0, ready: 0 } } } };
            },
          },
          'ResourceTableHeader.jsx': props => { headers[props.column.key] = props; return null; },
          'ProcessControls.jsx': ({ onAction, disabled }) => R.createElement('button', { type: 'button', disabled: Boolean(disabled), onClick: () => onAction('route', 'export') }, '导出工艺路线'),
          'ProcessFileActions.jsx': props => { fileRequest = props.request; return null; },
          'ProcessCollectionActions.jsx': () => null, 'ProcessSupplierReassignDialog.jsx': () => null, 'ProcessOpTypeMatchDialog.jsx': () => null, 'ProcessDetail.jsx': () => null,
          'ResourceControls.jsx': controlsStub(R), 'ResourceTables.jsx': Object.assign(() => null, { Pager: () => null }),
          'ResourceForms.jsx': { Feedback: () => null }, 'ResourceRail.jsx': () => null, 'ResourceMetrics.jsx': () => null,
          'MachineDowntimePanel.jsx': () => null, 'OperatorCalendarPanel.jsx': () => null, 'OperatorMachinePermissions.jsx': () => null,
          'WorkbenchPageContext.jsx': { useSnapshot: (value, enabled) => { if (enabled) snapshots.push(JSON.parse(JSON.stringify(value))); } },
          'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {}, operation_sources: {} }, 'WorkbenchFormat.js': { number: String },
          'CalendarFileContract.js': { labels: {} }, 'RelationFileContract.js': { labels: {} },
          'ResourceCalendar.jsx': () => null, 'ResourceCatalog.jsx': () => null, 'CalendarFileActions.jsx': () => null,
          'RelationFileActions.jsx': () => null, 'ResourceMaterialActions.jsx': () => null, 'ResourceFileActions.jsx': () => null,
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/query.js', 'ResourceTableFilterModel.js',
          'ProcessContract.js', 'ProcessReadView.js', 'ProcessActionContract.js', 'ProcessWorkspace.jsx', 'ResourceWorkspace.jsx', 'ResourceLive.jsx']);
        const readView = getMod('ProcessReadView.js').default, admit = readView.read;
        let admissions = 0;
        readView.read = view => { admissions++; return admit(view); };
        const { ResourceLive } = getMod('ResourceLive.jsx');
        const act = fn => sb.ctx.ReactDOM.flushSync(fn);
        const label = { mode: 'include', values: ['k1'] };
        const sort = [{ field: 'label', direction: 'desc' }, { field: 'business_code', direction: 'asc' }];
        const open = view => sb.mount(R.createElement(ResourceLive, { onNavigate() {}, initialContext: { source: 'production', kind: 'part', read_view: view } }));
        const live = open({ scope: { query: '保留工艺', page: 2, size: 20, sort, stage: 'route', column_filters: { label } }, selected_refs: [], entity_ref: null });
        await sb.turns();
        assert.equal(admissions, 1, '恢复的工艺浏览位置只在资源页父层准入一次，工艺页不再从头解析');
        sameJson(reads, [{ query: '保留工艺', page: 2, size: 20, sort, stage: 'route', column_filters: { label } }], '首读照恢复的排序数组发出');
        sameJson(snapshots.at(-1).read_view.scope, { query: '保留工艺', page: 2, size: 20, sort, stage: 'route', column_filters: { label } }, '保存的浏览位置键不变');
        sameJson([headers.label.sort, headers.label.direction, headers.label.sortActive, headers.operation_count.sortActive], ['label', 'desc', true, false], '表头直接读 scope.sort');
        assert.equal(sb.document.find(n => n.tagName === 'TH' && n.attributes['data-column'] === 'label').attributes['aria-sort'], 'descending');
        sameJson(headers.label.scopeTransform(headers.label.scope, 'label'), { query: '保留工艺', column_filters: {}, stage: 'route' }, '列面候选不带排序、去掉本列筛选');
        sameJson(headers.label.scope.column_filters, { label }, '列面去掉本列筛选不动页面范围');
        act(() => headers.operation_count.onSort('operation_count', 'asc'));
        await sb.turns();
        act(() => headers.label.onSort('label', null));
        await sb.turns();
        act(() => headers.business_code.onSort('business_code', 'desc'));
        await sb.turns();
        sameJson(reads.slice(1).map(row => [row.page, Object.keys(row).includes('direction'), row.sort]), [
          [1, false, [...sort, { field: 'operation_count', direction: 'asc' }]],
          [1, false, [{ field: 'business_code', direction: 'asc' }, { field: 'operation_count', direction: 'asc' }]],
          [1, false, [{ field: 'business_code', direction: 'desc' }, { field: 'operation_count', direction: 'asc' }]],
        ], '点击列头按当前 scope.sort 增删改排序行，不再带顶层方向');
        sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出工艺路线'));
        sameJson(fileRequest.scope, { query: '保留工艺', sort: [{ field: 'business_code', direction: 'desc' }, { field: 'operation_count', direction: 'asc' }], column_filters: { label }, stage: 'route' },
          '文件动作的范围直接带当前排序数组');
        live.unmount();
        // 恢复的排序不合规（同一字段排两次）：父层准入时拒绝并显示原因，不带进工艺页。
        const rejected = open({ scope: { query: '', page: 1, size: 20, sort: [sort[0], sort[0]], column_filters: {} }, selected_refs: [], entity_ref: null });
        await sb.turns();
        assert.equal(admissions, 2, '不合规的恢复也只准入一次');
        assert.equal(sb.document.find(n => n.attributes && n.attributes.role === 'alert').textContent, '工艺排序不完整，请重新选择排序。');
        assert.equal(reads.length, 4, '不合规的恢复没有带进工艺页读取');
        rejected.unmount();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe5_resource_calendar_and_file_previews_follow_published_confirmability():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // FE5：个人日历按范围清除、全局日历批量维护、基础资料文件批量操作，能否确认只看当前有没有已发布预检。
        // 全部用真实 useCommand 与 usePublishedPreview，断言实际发了哪张票。
        const now = new Date(), curY = now.getFullYear(), curM = now.getMonth() + 1;
        const dateOf = d => curY + '-' + String(curM).padStart(2, '0') + '-' + String(d).padStart(2, '0');
        const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];

        // ① 个人日历按范围清除：确认被拒撤下 P1，确认入口不再出现；重新预检得到 P2，重检普通 500 保留 P2，确认实际送 P2。
        //    另开一窗：重检收到人员 404，撤下预检、保留错误并退役人员。
        {
          const opRef = ref(1601);
          let keySeq = 0, rangeSeq = 0, previewFail = null;
          const rangeTokens = [], clears = [];
          const opApi = {
            query: async () => sb.arrive({
              meta: { snapshot_ref: tok('m') }, warnings: [],
              data: {
                year: curY, month: curM, operator_ref: opRef, previous_month: null, next_month: null,
                stats: { configured: 1, work_days: 1 },
                days: [{ date: dateOf(1), day: 1, weekday: new Date(curY, curM - 1, 1).getDay() || 7, is_today: false,
                  explicit: true, calendar_ref: ref(1602), periods, day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes',
                  remark: '', default_periods: periods }],
                write_context: { write_token: tok('m'), capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] },
              },
            }),
            preview: async (_path, body) => {
              if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
              const token = tok(String(++rangeSeq));
              rangeTokens.push(token);
              return sb.arrive({ meta: { snapshot_ref: tok('p') }, warnings: [], data: {
                operator_ref: opRef, range: body.input, counts: { selected: 1, changed: 1 },
                days: [{ date: dateOf(1), result: 'delete', after: null, before: { date: dateOf(1), explicit: true, calendar_ref: ref(1602), periods,
                  day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: '' } }],
                write_context: { write_token: token, capabilities: { 'operator.calendar_range': true }, blocked_reasons: [] },
              } });
            },
            command: async (_k, action, _r, body) => {
              clears.push([action, body.write_token]);
              if (body.write_token === tok('1')) throw Object.assign(new Error('这段日期的个人日历已变化，没有清除。'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => opApi },
            'ResourceControls.jsx': controlsStub(R),
            'WorkPeriodFields.jsx': () => null,
            'ResourceDetailRelations.jsx': () => null,
            'WorkbenchTerms.js': { personal_calendar: '个人日历', outcomes: { stale: '已过期', done: verb => verb + '已完成。' }, op_type_categories: {}, merge_modes: {} },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkPeriods.js', 'resource-contract.js',
            'CalendarContract.js', 'OperatorCalendarContract.js', 'shared/session/command-session.js',
            'shared/session/preview-session.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js',
            'ResourceForms.jsx', 'OperatorCalendarPanel.jsx',
          ]);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { OperatorCalendarPanel } = getMod('OperatorCalendarPanel.jsx');
          const { Feedback } = getMod('ResourceForms.jsx');
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          function OpHost() {
            return R.createElement(OperatorCalendarPanel, {
              entity: { ref: opRef, business_code: 'OP-1601' }, command: useCommand(opApi),
              onClose() {}, reloadList: async () => {}, Feedback,
            });
          }
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const confirmBtn = () => btn('确认清除 1 天');
          const previewRange = async () => { sb.click(btn('预检要清除的日期')); await sb.turns(3); };
          const openRange = async () => {
            const host = sb.mount(R.createElement(OpHost));
            await sb.turns(3);
            sb.click(btn('按日期范围维护'));
            await sb.turns(2);
            sb.click(btn('清除单独设置，恢复默认'));
            await sb.turns(2);
            return host;
          };
          {
            const host = await openRange();
            await previewRange();
            sb.click(confirmBtn());
            await sb.turns(3);
            sameJson(clears, [['calendar_range', tok('1')]], 'FE5-①: 确认送范围预检票 P1');
            assert(!confirmBtn(), 'FE5-①: P1 被拒后撤下，确认入口不再出现');
            const clearRejected = '这段日期的个人日历已变化，没有清除。';
            assert(sb.document.body.textContent.includes(clearRejected), 'FE5-①: 范围清除被拒的反馈可见');
            // 开始重检不清上一笔确认拒绝：这次预检遇普通 500 失败时两条反馈各自可见；新预检发布才结束那笔拒绝。
            previewFail = Object.assign(new Error('范围预检连接中断'), { status: 500, code: 'internal_error' });
            await previewRange();
            assert(sb.document.body.textContent.includes('范围预检连接中断'), 'FE5-①: 重检失败的错误可见');
            assert(sb.document.body.textContent.includes(clearRejected), 'FE5-①: 开始重检不清上一笔范围清除的拒绝');
            await previewRange();
            sameJson(rangeTokens, [tok('1'), tok('2')], 'FE5-①: 重新预检得到 P2');
            assert(!sb.document.body.textContent.includes(clearRejected), 'FE5-①: 新预检发布后结束上一笔范围清除的拒绝');
            previewFail = Object.assign(new Error('范围预检读取失败'), { status: 500, code: 'internal_error' });
            await previewRange();
            assert(sb.document.body.textContent.includes('范围预检读取失败'), 'FE5-①: 重检普通 500 显示错误');
            assert(confirmBtn() && !confirmBtn().disabled, 'FE5-①: 重检普通 500 保留 P2，仍可确认');
            sb.click(confirmBtn());
            await sb.turns(3);
            sameJson(clears, [['calendar_range', tok('1')], ['calendar_range', tok('2')]], 'FE5-①: P1 被拒后重新预检，实际送 P2');
            host.unmount();
          }
          {
            const host = await openRange();
            await previewRange();
            assert(confirmBtn(), 'FE5-①: 新窗口得到 P3');
            previewFail = Object.assign(new Error('人员已删除或不存在。'), { status: 404, code: 'entity_not_found', confirmedUncommitted: true });
            await previewRange();
            assert(!confirmBtn(), 'FE5-①: 重检收到人员 404，旧范围预检撤下');
            assert(sb.document.body.textContent.includes('人员已删除或不存在。'), 'FE5-①: 撤下预检后保留这次错误');
            assert.equal(btn('预检要清除的日期').disabled, true, 'FE5-①: 人员权威 404 退役人员，不能再预检');
            assert.equal(clears.length, 2, 'FE5-①: 404 后没有发出新的范围清除');
            host.unmount();
          }
          unsubscribe();
        }

        // ② 全局日历批量维护：确认收到字段 422（明确未提交但不是终拒）也结束原租约，预览撤下，下次预览不再带 replace_preview_ref；
        //    确认被判过期同样撤下，并显示「重新预览变更」；每次确认实际送的都是当时那份预览的票。
        {
          let keySeq = 0, previewSeq = 0, confirmSeq = 0, previewFail = null;
          const bodies = [], confirms = [];
          const calApi = {
            preview: async (p, body) => {
              if (p.endsWith('/range/release')) return sb.arrive({ data: { released: true } });
              bodies.push(body);
              if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
              const n = ++previewSeq;
              return sb.arrive({ meta: { source: 'production' }, warnings: [], data: {
                preview_ref: tok(String(n)), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
                counts: { selected: 2, changed: 2, unchanged: 0 },
                request: { start_date: '2026-10-01', end_date: '2026-10-02', scope: 'all' },
                days: [{ date: '2026-10-01', changed: true, before: {}, after: {} }, { date: '2026-10-02', changed: true, before: {}, after: {} }],
                write_context: { write_token: tok(String.fromCharCode(96 + n)), capabilities: { 'calendar.confirm': true }, blocked_reasons: [] },
              } });
            },
            command: async (_k, _a, _r, body) => {
              confirms.push(body.write_token);
              const n = ++confirmSeq;
              if (n === 1) throw Object.assign(new Error('时段与班次冲突，日历没有修改。'), { status: 422, code: 'invalid_input', confirmedUncommitted: true,
                fields: [{ path: 'fields.periods', message: '时段与班次冲突。' }] });
              if (n === 2) throw Object.assign(new Error('预览变更已过期，日历没有修改。'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { dates: [] } };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => calApi },
            'CalendarContract.js': { path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }), sameDraft: () => true, input: () => ({ day_type: 'workday' }) },
            'ResourceControls.jsx': controlsStub(R),
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, fieldPaths: () => [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe5-range', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'CalendarRangeDialog.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { CalendarRangeDialog } = getMod('CalendarRangeDialog.jsx');
          function RangeHost() {
            return R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: useCommand(calApi), onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
          }
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const confirmBtn = () => btn('确认全部 2 天');
          const submitPreview = async () => { sb.submitForm(sb.document.find(n => n.tagName === 'FORM')); await sb.turns(3); };
          const host = sb.mount(R.createElement(RangeHost));
          await submitPreview();
          assert(confirmBtn(), 'FE5-②: 第一份预览 P1 已发布');
          sb.click(confirmBtn());
          await sb.turns(3);
          sameJson(confirms, [tok('a')], 'FE5-②: 确认送 P1 的票');
          assert(!confirmBtn(), 'FE5-②: 确认收到字段 422 也结束原租约，P1 撤下');
          assert(btn('预览变更'), 'FE5-②: 字段错误不是终拒，回到「预览变更」');
          await submitPreview();
          assert.equal(bodies.length, 2);
          assert.equal(bodies[1].replace_preview_ref, undefined, 'FE5-②: 原租约已结束，下次预览不再替换它');
          sb.click(confirmBtn());
          await sb.turns(3);
          assert(!confirmBtn(), 'FE5-②: P2 被判过期撤下');
          assert(btn('重新预览变更'), 'FE5-②: 保留「重新预览变更」文案');
          // 开始重检不清上一笔确认拒绝：重检遇普通 500 失败后仍是「重新预览变更」，这次读取错误另行可见。
          previewFail = Object.assign(new Error('预览变更读取失败'), { status: 500, code: 'internal_error', confirmedUncommitted: false });
          await submitPreview();
          assert(sb.document.body.textContent.includes('预览变更读取失败'), 'FE5-②: 重检失败的错误可见');
          assert(btn('重新预览变更'), 'FE5-②: 开始重检不清上一笔被判过期的反馈');
          assert.equal(bodies[2].replace_preview_ref, undefined, 'FE5-②: 被判过期的租约同样不再替换');
          await submitPreview();
          assert.equal(bodies[3].replace_preview_ref, undefined, 'FE5-②: 失败的重检没有留下租约');
          sb.click(confirmBtn());
          await sb.turns(3);
          sameJson(confirms, [tok('a'), tok('b'), tok('c')], 'FE5-②: 每次确认实际送的都是当时那份预览的票');
          host.unmount();
        }

        // ③ 基础资料文件批量删除（物料、基础资料文件、关联文件、日历文件共用这一流程）：确认被判过期撤下 P1 和删除勾选；
        //    下一次预检先续读列表快照票，新预检要重新勾选核对删除明细；确认实际送 P2。
        {
          let keySeq = 0, previewSeq = 0;
          const listCalls = [], previewSnapshots = [], confirms = [];
          const expiresAt = new Date(Date.now() + 600000).toISOString();
          const fileApi = {
            list: async (kind, scope) => {
              listCalls.push([kind, scope.snapshot_ref]);
              return sb.arrive({ meta: { snapshot_ref: tok('t') }, warnings: [], data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 } } });
            },
            preview: async (_path, body) => {
              previewSnapshots.push(body.snapshot_ref);
              const token = tok(String(++previewSeq));
              return sb.arrive({ meta: { snapshot_ref: body.snapshot_ref }, warnings: [], data: {
                preview_ref: token, operation: 'material.bulk_delete', expires_at: expiresAt, can_confirm: true, summary: { rejected: 0 },
                rows: [{ entity_ref: ref(1701), requires_confirmation: false }],
                write_context: { write_token: token, capabilities: { 'material.bulk_delete': true }, blocked_reasons: [] },
              } });
            },
            command: async (_kind, _action, _ref, body) => {
              confirms.push(body.write_token);
              if (body.write_token === tok('1')) throw Object.assign(new Error('物料已变化，没有删除。'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { deleted_count: 1 } };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' } },
            'resource-api.js': { forNamespace: () => fileApi },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceMaterialPreview.jsx': () => null,
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe5-file', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { download_started: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceMaterialContract.js', 'ResourceMaterialActions.jsx']);
          const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const host = sb.mount(R.createElement(ResourceMaterialActions, {
            mode: 'bulk', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [ref(1701)] }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onCommitted() {},
          }));
          sb.click(btn('开始预检'));
          await sb.turns(3);
          sb.change(ack(), '', true);
          sb.click(btn('确认删除'));
          await sb.turns(3);
          sameJson(confirms, [tok('1')], 'FE5-③: 确认送 P1 的票');
          assert(!btn('确认删除'), 'FE5-③: P1 被判过期撤下，确认入口不再出现');
          assert(!ack(), 'FE5-③: 删除勾选随 P1 一起撤下');
          sb.click(btn('重新预检'));
          await sb.turns(3);
          sameJson(listCalls, [['material', undefined]], 'FE5-③: 确认被判过期后，下一次预检先续读列表快照票');
          sameJson(previewSnapshots, [tok('s'), tok('t')], 'FE5-③: 新预检用续读到的快照票');
          assert.equal(ack().checked, false, 'FE5-③: 新预检要重新勾选核对删除明细');
          assert.equal(btn('确认删除').attributes['data-reason'], '请先核对并勾选确认项。');
          sb.click(btn('确认删除'));
          await sb.turns(3);
          assert.equal(confirms.length, 1, 'FE5-③: 未重新勾选时直接确认发出 0 条命令');
          sb.change(ack(), '', true);
          sb.click(btn('确认删除'));
          await sb.turns(3);
          sameJson(confirms, [tok('1'), tok('2')], 'FE5-③: P1 被拒后重新预检，实际送 P2');
          host.unmount();
        }

        // ④ 基础资料文件导入（同一流程承载基础资料文件、关联文件、日历文件三个宿主）：文件 A 确认被拒后选择文件 B，
        //    A 的拒绝立即消失、B 还没上传；换格式同样结束上一份文件的拒绝。之后预检才上传新文件，确认实际送新预检的票。
        //    导入窗由真实宿主 ResourceLive 挂出（资源页换成只拿宿主入口的占位），确收后走宿主的写后读结算收尾。
        //    真实 useCommand + usePublishedPreview + ResourceForms.Feedback，只替换网络应答和无关外观。
        {
          let keySeq = 0, previewSeq = 0, previewFail = null, ws = null, releaseReload = null;
          const uploads = [], confirms = [], reloads = [], delivered = [];
          const expiresAt = new Date(Date.now() + 600000).toISOString();
          const rejection = '导入预检已过期，物料没有导入。请重新预检。';
          const fileApi = {
            preview: async (_path, body) => {
              uploads.push([body.get('file').name, body.get('format')]);
              if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
              const token = tok(String(++previewSeq));
              return sb.arrive({ meta: { snapshot_ref: tok('i') }, warnings: [], data: {
                preview_ref: token, operation: 'material.import', expires_at: expiresAt, can_confirm: true, summary: { rejected: 0 },
                rows: [{ entity_ref: ref(1801), requires_confirmation: false, errors: [] }],
                write_context: { write_token: token, capabilities: { 'material.import': true }, blocked_reasons: [] },
              } });
            },
            command: async (_kind, _action, _ref, body) => {
              confirms.push(body.write_token);
              if (body.write_token !== tok('3')) throw Object.assign(new Error(rejection), { status: 409, code: 'stale_write', confirmedUncommitted: true });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { summary: {} } };
            },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          // 浏览器的 FormData：导入预检把所选文件和格式装进表单上传。
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' } },
            'resource-api.js': { forNamespace: () => fileApi },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceDetailRelations.jsx': () => null,
            'ResourceMaterialPreview.jsx': () => null,
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe4-file', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { download_started: String, op_type_categories: {}, merge_modes: {}, outcomes: { done: verb => verb + '已完成。' } },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceWorkspace.jsx': Object.assign(props => { ws = props; return null; }, { navigation: () => ({ context: null }) }),
            'ProcessWorkspace.jsx': () => null,
            'ResourceCalendar.jsx': () => null,
            'ResourceCatalog.jsx': () => null,
            'CalendarFileActions.jsx': () => null,
            'RelationFileActions.jsx': () => null,
            'ResourceFileActions.jsx': () => null,
            'CalendarFileContract.js': { labels: {} },
            'RelationFileContract.js': { labels: {} },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx', 'ResourceLive.jsx']);
          const { ResourceLive } = getMod('ResourceLive.jsx');
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const shows = text => sb.document.body.textContent.includes(text);
          const head = bytes => ({ arrayBuffer: async () => new Uint8Array(bytes).buffer });
          const xlsx = name => ({ name, size: 16, slice: () => head([80, 75, 3, 4]) });
          const csv = name => ({ name, size: 16, slice: () => head([0xe7, 0xbc, 0x96, 0xe5]) });
          const pick = file => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [file], value: file.name }, currentTarget: input }));
          };
          const preflightAndConfirm = async () => {
            sb.click(btn('开始预检'));
            await sb.turns(3);
            sb.click(btn('确认导入'));
            await sb.turns(3);
          };
          const host = sb.mount(R.createElement(ResourceLive, { onNavigate() {}, initialContext: {} }));
          sb.ctx.ReactDOM.flushSync(() => ws.host.openImport('material', { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [], onNotice() {},
            reload: () => new Promise(resolve => { reloads.push(1); releaseReload = resolve; }), onCommitted: receipt => delivered.push(receipt.receipt_ref) }));
          pick(xlsx('物料A.xlsx'));
          await preflightAndConfirm();
          sameJson(confirms, [tok('1')], 'FE4-④: 确认送文件 A 预检的票 P1');
          assert(shows(rejection), 'FE4-④: 文件 A 被拒的中文反馈可见');
          assert(!btn('确认导入'), 'FE4-④: P1 被拒后撤下');
          // 同一文件重新预检：开始重检不清上一笔拒绝，这次读取失败（普通 500）时两条反馈各自可见。
          previewFail = Object.assign(new Error('导入预检读取失败'), { status: 500, code: 'internal_error', confirmedUncommitted: false });
          sb.click(btn('重新预检'));
          await sb.turns(3);
          assert(shows('导入预检读取失败'), 'FE4-④: 重检失败的错误可见');
          assert(shows(rejection), 'FE4-④: 开始重检不清文件 A 的拒绝，重检失败后仍可见');
          pick(xlsx('物料B.xlsx'));
          assert(!shows(rejection), 'FE4-④: 选择文件 B 后，文件 A 的拒绝立即消失');
          assert(!shows('导入预检读取失败'), 'FE4-④: 选择文件 B 后，上一次重检的读取错误也撤下');
          sameJson(uploads, [['物料A.xlsx', 'xlsx'], ['物料A.xlsx', 'xlsx']], 'FE4-④: 只是选择文件 B 不上传');
          await preflightAndConfirm();
          sameJson(uploads, [['物料A.xlsx', 'xlsx'], ['物料A.xlsx', 'xlsx'], ['物料B.xlsx', 'xlsx']], 'FE4-④: 点预检才上传文件 B');
          sameJson(confirms, [tok('1'), tok('2')], 'FE4-④: 确认送文件 B 预检的票 P2');
          assert(shows(rejection), 'FE4-④: 文件 B 被拒的中文反馈可见');
          sb.click(btn('CSV (.csv)'));
          assert(shows(rejection), 'FE4-④: 切换模板下载格式不影响已选文件与既有拒绝反馈');
          assert.equal(uploads.length, 3, 'FE4-④: 换模板格式不上传');
          pick(csv('物料C.csv'));
          assert(!shows(rejection), 'FE4-④: 选择合规新文件 C 后，上一份文件的拒绝立即消失');
          await preflightAndConfirm();
          sameJson(uploads.at(-1), ['物料C.csv', 'csv'], 'FE4-④: 按新格式上传文件 C');
          sameJson(confirms, [tok('1'), tok('2'), tok('3')], 'FE4-④: 确认实际送文件 C 的新预检票 P3');
          // 文件 C 确收：宿主按回执让资源页经 request.reload 重读；读回进行中窗内由 SavedResult 说明状态、「完成」锁住，
          // 读回成功宿主当即关窗，把回执交回资源页一次，窗内不另出完成行。
          await sb.turns(3);
          sameJson([reloads.length, delivered], [1, []], 'FE4-④: 文件 C 确收后宿主按回执重读资源页一次，读回前不交回回执');
          assert(shows('正在刷新当前页面…') && btn('完成').disabled, 'FE4-④: 读回当前页面期间窗内由 SavedResult 说明状态，「完成」锁住');
          releaseReload();
          await sb.turns(3);
          assert(!sb.document.find(n => n.attributes && n.attributes['data-modal'] !== undefined), 'FE4-④: 读回成功宿主关窗');
          sameJson(delivered, [tok('r')], 'FE4-④: 回执交回资源页一次');
          host.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_file_import_followups_withdraw_issue_sheet_prune_and_one_step_export():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 文件导入窗的四件事，真实 useCommand + usePublishedPreview + 真实窗口，只换网络应答与外观控件：
        // ① 本地读文件失败撤下旧预检并统一提示；② 有问题项才给问题清单，点了按这份预检的编号下载 CSV；
        // ③ 剔除报错行后按保留源重跑，之后「重新预检」也不重传文件，换票清勾选，「更换文件」回到上传；
        // ④ 一次点击导出：过期整次重取一次（有读票续票、日历直接重取），存盘成功才带提示关窗，失败留窗。
        let keySeq = 0;
        const uploads = [], prunes = [], downloads = [], saved = [], closed = [], listCalls = [], exportBodies = [];
        const queue = [];
        const take = () => { const next = queue.shift(); if (next instanceof Error) throw next; return typeof next === 'function' ? next() : next; };
        const expiresAt = new Date(Date.now() + 600000).toISOString();
        const row = (number, errors = [], requires = false) => ({ row: number, business_code: 'MAT-' + number, entity_ref: null, action: 'create',
          result: errors.length ? 'rejected' : 'new', before: null, after: {}, changes: {}, notes: [], reference_fields: [], reference_count: 0,
          requires_confirmation: requires, errors: errors.map(message => ({ row: number, field: 'business_code', code: 'duplicate_entry', message })) });
        const imported = (token, rows) => ({ meta: { snapshot_ref: null }, warnings: [], data: {
          preview_ref: token, operation: 'material.import', expires_at: expiresAt, can_confirm: rows.every(item => !item.errors.length),
          summary: { rejected: rows.filter(item => item.errors.length).length }, rows,
          write_context: { write_token: token, capabilities: { 'material.import': true }, blocked_reasons: [] } } });
        const fileApi = {
          list: async (kind, scope) => { listCalls.push([kind, scope.snapshot_ref]); return { meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }; },
          preview: async (path, body) => {
            if (path.endsWith('/preview-prune')) prunes.push([path, body.preview_ref]);
            else if (path === 'imports/material/preview') uploads.push(body.get('file').name);
            else exportBodies.push([path, body]);
            return take();
          },
          download: async (path, scope) => { downloads.push([path, scope]); return take(); },
          command: async () => { throw new Error('这个用例不确认导入'); },
        };
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': {
            requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' },
            download: async (path, query, options) => { downloads.push([path, query, options.types]); return take(); },
            saveBlob: name => saved.push(name),
          },
          'resource-api.js': { forNamespace: () => fileApi },
          'ResourceControls.jsx': controlsStub(R),
          'ResourceForms.jsx': { Feedback: () => null },
          'ResourceMaterialPreview.jsx': () => null,
          'WorkbenchGuards.js': { useDirtyGuard: () => 'followups', confirmLeave: async () => true },
          'WorkbenchFormat.js': { number: String, dateTime: String },
          'WorkbenchTerms.js': { download_started: name => '已交给浏览器下载：' + name },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceMaterialContract.js', 'CalendarFileContract.js', 'ResourceMaterialActions.jsx', 'CalendarFileActions.jsx']);
        const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
        const { CalendarFileActions } = getMod('CalendarFileActions.jsx');
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
        const usable = text => Boolean(btn(text)) && !btn(text).disabled;
        const shows = text => sb.document.body.textContent.includes(text);
        const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox') || null;
        const xlsx = (name, reads) => ({ name, size: 16, slice: () => ({ arrayBuffer: async () => {
          const next = reads.shift();
          if (next === 'unreadable') throw new DOMException('The requested file could not be read.', 'NotReadableError');
          return new Uint8Array([80, 75, 3, 4]).buffer;
        } }) });
        const pick = file => {
          const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [file], value: file.name }, currentTarget: input }));
        };
        const importWindow = () => sb.mount(R.createElement(ResourceMaterialActions, {
          mode: 'import', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [] }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose(notice) { closed.push(notice); }, onCommitted() {},
        }));

        // ①
        {
          const host = importWindow();
          pick(xlsx('物料A.xlsx', ['ok', 'unreadable']));
          queue.push(imported(tok('1'), [row(2)]));
          sb.click(btn('开始预检'));
          await sb.turns(3);
          assert(usable('确认导入'), '①: 预检发布后可以确认');
          sb.click(btn('重新预检'));
          await sb.turns(3);
          assert(!btn('确认导入'), '①: 重检时读不到文件，旧预检撤下');
          assert(shows('重新预检没有完成，旧的预检结果已作废。改过文件请重新选择文件；没改过请确认软件仍在运行后重试。'), '①: 统一提示两种出路');
          sameJson(uploads, ['物料A.xlsx'], '①: 读不到文件就不上传');
          const fileInput1 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.click(btn('更换文件'));
          assert.equal(fileInput1._clicked, 1, '①: 点「更换文件」直接触发隐藏文件框');
          // 原生取消（空列表）不破坏已有状态
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(fileInput1).onChange({ target: { files: [], value: '' }, currentTarget: fileInput1 }));
          assert(shows('物料A.xlsx'), '①: 原生文件框点取消保留原文件');
          pick(xlsx('物料A2.xlsx', ['ok']));
          assert(!shows('重新预检没有完成') && shows('物料A2.xlsx'), '①: 选入新合规文件后替换来源并清除旧错');
          host.unmount();
        }

        // ② ③
        {
          uploads.length = 0;
          const host = importWindow();
          pick(xlsx('物料B.xlsx', ['ok', 'ok']));
          queue.push(imported(tok('2'), [row(2)]));
          sb.click(btn('开始预检'));
          await sb.turns(3);
          assert(!btn('下载问题清单') && !btn('剔除报错行后重新预检'), '②: 全部通过时不出问题清单和剔错');
          queue.push(imported(tok('3'), [row(2, ['文件里有重复的编号']), row(3, ['文件里有重复的编号']), row(4, [], true), row(5)]));
          sb.click(btn('重新预检'));
          await sb.turns(3);
          assert(!ack(), '②: 整批不能提交时不出核对勾选');
          assert(usable('下载问题清单') && usable('剔除报错行后重新预检'), '②: 有报错行也有可保留的行，两个按钮都给');
          queue.push({ filename: '物料导入问题.csv', blob: {} });
          sb.click(btn('下载问题清单'));
          await sb.turns(3);
          sameJson(downloads.at(-1), ['/api/workbench/v1/imports/material/import-errors', { preview_ref: tok('3') }, ['text/csv']], '②: 按这份预检的编号下载 CSV');
          sameJson(saved, ['物料导入问题.csv'], '②: 交给浏览器保存');
          assert(shows('已交给浏览器下载：物料导入问题.csv'), '②: 窗内提示已开始下载');
          queue.push(imported(tok('4'), [row(4, [], true), row(5)]));
          sb.click(btn('剔除报错行后重新预检'));
          await sb.turns(3);
          sameJson(prunes, [['imports/material/preview-prune', tok('3')]], '③: 剔错重检送当前预检的编号');
          sameJson(uploads, ['物料B.xlsx', '物料B.xlsx'], '③: 剔错重检不重传文件');
          assert(shows('已剔除第 2、3 行，共 2 行'), '③: 写明这次是按剔过报错行的内容预检，剔掉了原文件哪几行');
          assert(!btn('下载问题清单'), '③: 剔后没有问题项');
          assert.equal(ack().checked, false, '③: 剔后预检要核对关键项');
          sb.change(ack(), '', true);
          assert(usable('确认导入'), '③: 勾选后可以确认');
          queue.push(imported(tok('5'), [row(4, [], true), row(5)]));
          sb.click(btn('重新预检'));
          await sb.turns(3);
          sameJson(prunes.at(-1), ['imports/material/preview-prune', tok('4')], '③: 剔过之后的重新预检按保留源重跑');
          sameJson(uploads, ['物料B.xlsx', '物料B.xlsx'], '③: 重新预检也不重传文件');
          assert.equal(ack().checked, false, '③: 换票清掉旧的核对勾选');
          // 库在两次预检之间变了：首次上传就存在的第 5 行因库内变化被拒，再点「重新预检」时这行也一并剔掉，说明里的行号跟着累计。
          queue.push(imported(tok('7'), [row(4, [], true), row(5, ['库里已有这个编号'])]));
          sb.click(btn('重新预检'));
          await sb.turns(3);
          assert(!ack() && shows('已剔除第 2、3 行，共 2 行'), '③: 有新报错行时整批不能提交，说明仍是上次剔掉的行');
          queue.push(imported(tok('8'), [row(4, [], true)]));
          sb.click(btn('重新预检'));
          await sb.turns(3);
          sameJson(prunes.at(-1), ['imports/material/preview-prune', tok('7')], '③: 又一次按保留源重跑');
          assert(shows('已剔除第 2、3、5 行，共 3 行'), '③: 重跑时去掉的新报错行也写进说明');
          const fileInput3 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
          sb.click(btn('更换文件'));
          assert.equal(fileInput3._clicked, 1, '③: 更换文件直接打开隐藏文件框');
          // 误拖入多文件或非法后缀不破坏既有保留源与已发布预检票
          sb.ctx.ReactDOM.flushSync(() => sb.handlers(fileInput3).onChange({ target: { files: [xlsx('a.xlsx', []), xlsx('b.xlsx', [])], value: '' }, currentTarget: fileInput3 }));
          assert(Boolean(btn('确认导入')) && shows('一次只能上传一个文件。'), '③: 多文件错误提示但保留既有预检与保留源');
          pick(xlsx('物料C.xlsx', ['ok']));
          assert(!btn('确认导入') && shows('物料C.xlsx'), '③: 选入新合规文件后撤下旧预检并替换为本机新文件');
          queue.push(imported(tok('6'), [row(2)]));
          sb.click(btn('开始预检'));
          await sb.turns(3);
          sameJson(uploads.at(-1), '物料C.xlsx', '③: 换文件后重新上传');
          assert.equal(prunes.length, 4, '③: 换文件后的预检不走保留源');
          host.unmount();
        }

        // ④
        {
          saved.length = 0;
          const exported = (token, count) => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: { export_ref: token, row_count: count, expires_at: expiresAt } });
          const stale = () => Object.assign(new Error('导出依据已过期'), { code: 'snapshot_stale', status: 409 });
          const host = sb.mount(R.createElement(ResourceMaterialActions, {
            mode: 'export', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [] }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose(notice) { closed.push(notice); }, onCommitted() {},
          }));
          assert(!btn('开始预检') && !btn('下载文件'), '④: 导出没有单独的预检与下载两步');
          queue.push(exported(tok('e'), 7), stale(), exported(tok('f'), 7), { filename: '物料清单.xlsx', contentType: 'application/xlsx', blob: {} });
          sb.click(btn('导出'));
          await sb.turns(6);
          sameJson(exportBodies.map(([path, body]) => [path, body.selection, body.snapshot_ref]),
            [['exports/material/preview', 'filtered', tok('s')], ['exports/material/preview', 'filtered', tok('t')]], '④: 默认当前筛选；过期续票后整次重取一次');
          sameJson(listCalls, [['material', undefined]], '④: 只续一次列表读票');
          sameJson(saved, ['物料清单.xlsx'], '④: 一次点击就存盘');
          sameJson(closed, [{ message: '已交给浏览器下载：物料清单.xlsx（共 7 条）', issues: [] }], '④: 存盘成功才带提示关窗');
          queue.push(exported(tok('g'), 7), Object.assign(new Error('下载没有完成'), { code: 'storage_failure', status: 500 }));
          sb.click(btn('导出'));
          await sb.turns(6);
          assert(shows('下载没有完成') && closed.length === 1, '④: 下载失败留窗显示错误');
          host.unmount();
          exportBodies.length = 0; closed.length = 0;
          const calendar = sb.mount(R.createElement(CalendarFileActions, {
            kind: 'work_calendar', mode: 'export', request: { refs: [], scope: {}, month: { year: 2026, month: 10 } }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
            onClose(notice) { closed.push(notice); }, onCommitted() {},
          }));
          queue.push(exported(tok('h'), 3), stale(), exported(tok('i'), 3), { filename: '工作日历清单.xlsx', contentType: 'application/xlsx', blob: {} });
          sb.click(btn('导出'));
          await sb.turns(6);
          sameJson(exportBodies.map(([path, body]) => [path, body.range]),
            [['calendar-files/work_calendar/export-preview', { start_date: '2026-10-01', end_date: '2026-10-31' }],
             ['calendar-files/work_calendar/export-preview', { start_date: '2026-10-01', end_date: '2026-10-31' }]], '④: 日历按默认日期范围，过期直接重取一次');
          sameJson(listCalls, [['material', undefined]], '④: 日历没有列表读票');
          sameJson(closed, [{ message: '已交给浏览器下载：工作日历清单.xlsx（共 3 条）', issues: [] }], '④: 日历导出同样带提示关窗');
          calendar.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_one_step_export_hosts_close_window_and_show_saved_notice():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 一次点击导出的收尾在宿主：真实宿主（资源页 ResourceLive + ResourceWorkspace、零件列表 ProcessWorkspace、批次 BatchWorkspace）
        // + 真实导出窗，只换网络应答与外观控件。只有下载交给浏览器保存成功才关窗，宿主用保存提示件显示「已交给浏览器下载：…（共 N 条）」；
        // 下载失败窗口不关、宿主不给提示。
        const expiresAt = new Date(Date.now() + 600000).toISOString();
        const downloadFailure = () => Object.assign(new Error('下载没有完成，请重试。'), { code: 'storage_failure', status: 500 });
        const formsStub = R => {
          const Forms = () => null;
          Forms.Feedback = () => null;
          Forms.Detail = () => null;
          Forms.savedNotice = () => ({ message: '已保存', issues: [] });
          Forms.SavedNotice = ({ notice, onClose }) => R.createElement('section', { 'data-saved-notice': 'true' },
            R.createElement('p', null, notice.message), R.createElement('button', { type: 'button', onClick: onClose }, '关闭保存提示'));
          return Forms;
        };
        const transportStub = (saved, keys) => ({
          requestKey: p => p + '-' + (++keys.n).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' },
          saveBlob: name => saved.push(name),
        });
        const shownNotices = sb => sb.document.findAll(n => n.attributes && n.attributes['data-saved-notice'] === 'true')
          .map(n => n.find(child => child.tagName === 'P').textContent);
        const modalOf = (sb, title) => sb.document.find(n => n.attributes && n.attributes['data-modal'] === title) || null;
        const buttonIn = (node, text) => node.find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const page = (sb, text) => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
        // 同一套收尾：先让下载失败，再让下载成功。
        async function exportTwice(sb, title, exportLabel, saved, setFail, filename, message, where) {
          sb.click(buttonIn(modalOf(sb, title), exportLabel));
          await sb.turns(6);
          assert(modalOf(sb, title) && modalOf(sb, title).textContent.includes('下载没有完成'), where + '：下载失败窗口不关并显示原因');
          sameJson([saved, shownNotices(sb)], [[], []], where + '：下载失败不存盘、宿主不给提示');
          setFail(false);
          sb.click(buttonIn(modalOf(sb, title), exportLabel));
          await sb.turns(6);
          assert(!modalOf(sb, title), where + '：存盘成功才关窗');
          sameJson([saved, shownNotices(sb)], [[filename], [message]], where + '：宿主用保存提示件显示这次下载');
          sb.click(page(sb, '关闭保存提示'));
          sameJson(shownNotices(sb), [], where + '：提示可以关掉');
        }

        // 资源页：工具栏「导出」由 ResourceLive 挂出真实物料导出窗，提示回到资源页原有的保存提示位。
        {
          const saved = [], keys = { n: 0 };
          let fail = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const api = {
            listPage: async () => ({ meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
              data: { entities: [], page: { number: 1, size: 20, total: 0 }, create_context: {} } }),
            list: async () => ({ meta: { snapshot_ref: tok('t') }, warnings: [], data: {} }),
            preview: async () => ({ meta: { snapshot_ref: tok('s') }, warnings: [], data: { export_ref: tok('e'), row_count: 7, expires_at: expiresAt } }),
            download: async () => {
              if (fail) throw downloadFailure();
              return { filename: '物料清单.xlsx', contentType: 'application/xlsx', blob: {} };
            },
            detail: async () => { throw new Error('这个用例不读详情'); },
            command: async () => { throw new Error('这个用例不提交'); },
          };
          const Tables = () => null;
          Tables.Pager = () => null;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': transportStub(saved, keys),
            'resource-api.js': { forNamespace: () => api, useCounts: () => ({ summary: { reloadAndWait: async () => {} } }) },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': formsStub(R),
            'ResourceTables.jsx': Tables,
            'ResourceTableFilterModel.js': { rules: f => f },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': () => null,
            'ResourceMetrics.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'OperatorMachinePermissions.jsx': () => null,
            'MachineDowntimePanel.jsx': () => null,
            'OperatorCalendarPanel.jsx': () => null,
            'ProcessWorkspace.jsx': () => null,
            'ResourceCalendar.jsx': () => null,
            'ResourceCatalog.jsx': () => null,
            'CalendarFileActions.jsx': () => null,
            'RelationFileActions.jsx': () => null,
            'ResourceFileActions.jsx': () => null,
            'ResourceMaterialPreview.jsx': () => null,
            'WorkbenchGuards.js': { useDirtyGuard: () => 'export-host', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { download_started: name => '已交给浏览器下载：' + name },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/session/write-basis.js', 'shared/session/preview-session.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceMaterialContract.js',
            'CalendarFileContract.js', 'RelationFileContract.js', 'ResourceMaterialActions.jsx', 'ResourceWorkspace.jsx', 'ResourceLive.jsx']);
          const { ResourceLive } = getMod('ResourceLive.jsx');
          const m = sb.mount(R.createElement(ResourceLive, { onNavigate() {}, initialContext: {} }));
          await sb.turns();
          sb.click(page(sb, '导出'));
          await sb.turns(2);
          const title = sb.document.find(n => n.attributes && String(n.attributes['data-modal'] || '').startsWith('批量导出')).attributes['data-modal'];
          await exportTwice(sb, title, '导出', saved, value => { fail = value; }, '物料清单.xlsx', '已交给浏览器下载：物料清单.xlsx（共 7 条）', '资源页');
          m.unmount();
        }

        // 零件列表：「导出工时定额」由 ProcessWorkspace 挂出真实工艺文件窗。
        {
          const saved = [], keys = { n: 0 };
          let fail = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const listPayload = () => ({ meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 }, metrics: { counts: { total: 0, route: 0, source: 0, hours: 0, ready: 0 } },
              create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } });
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': transportStub(saved, keys),
            'ProcessAPI.js': {
              listPage: async () => listPayload(),
              list: async () => listPayload(),
              filePreview: async () => ({ meta: { snapshot_ref: tok('s') }, warnings: [], data: { export_ref: tok('e'), row_count: 3, expires_at: expiresAt } }),
              fileDownload: async () => {
                if (fail) throw downloadFailure();
                return { filename: '零件工序工时.xlsx', contentType: 'application/xlsx', blob: {} };
              },
              command: async () => { throw new Error('这个用例不提交'); },
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessCollectionActions.jsx': () => null,
            'ProcessSupplierReassignDialog.jsx': () => null,
            'ProcessOpTypeMatchDialog.jsx': () => null,
            'ProcessDetail.jsx': () => null,
            'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
            'ResourceForms.jsx': formsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'export-host', confirmLeave: async () => true },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: problem => problem.message },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: {}, download_started: name => '已交给浏览器下载：' + name },
            'WorkbenchFormat.js': { number: String, dateTime: String },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'resource-contract.js', 'ProcessContract.js', 'ResourceTableFilterModel.js', 'ProcessActionContract.js',
            'ProcessReadView.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/query.js',
            'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ProcessControls.jsx', 'ProcessFileContract.js', 'ResourceMaterialContract.js', 'ProcessFileActions.jsx',
            'ProcessWorkspace.jsx',
          ]);
          const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
          const m = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {} }));
          await sb.turns(3);
          sb.click(page(sb, '导出工时定额'));
          await sb.turns(2);
          assert(modalOf(sb, '导出工时定额'), '零件列表：打开真实工时定额导出窗');
          await exportTwice(sb, '导出工时定额', '导出', saved, value => { fail = value; }, '零件工序工时.xlsx', '已交给浏览器下载：零件工序工时.xlsx（共 3 条）', '零件列表');
          m.unmount();
        }

        // 批次页：「批量导出」由 BatchWorkspace 挂出真实批次文件窗，提示用批次页原有的保存提示位。
        {
          const saved = [], keys = { n: 0 };
          let fail = true;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const listPayload = () => ({ meta: { source: 'production', snapshot_ref: tok('l') }, warnings: [],
            data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 },
              create_context: { write_token: tok('n'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } });
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': transportStub(saved, keys),
            'BatchAPI.js': {
              listPage: async () => listPayload(),
              list: async () => listPayload(),
              exportPreview: async () => ({ meta: { snapshot_ref: tok('l') }, warnings: [], data: { export_ref: tok('e'), count: 2, expires_at: expiresAt } }),
              downloadExport: async () => {
                if (fail) throw downloadFailure();
                return { filename: '批次清单.xlsx', contentType: 'application/xlsx', blob: {} };
              },
              detail: async () => { throw new Error('这个用例不读详情'); },
              command: async () => { throw new Error('这个用例不提交'); },
            },
            'ResourceControls.jsx': controlsStub(R),
            'BatchControls.jsx': { BaseFields: () => null, display: String, rawDateEntry: () => null, rawDateEntries: () => null },
            'ResourceForms.jsx': formsStub(R),
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { number: String, date: String, hours: String },
            'WorkbenchTerms.js': {
              refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', due_date: String, ready_date: String, download_started: name => '已交给浏览器下载：' + name,
              operation_sources: { internal: '自制' }, execution_states: { pending: '待开工' },
              batch_priorities: { normal: '普通' }, ready_statuses: { yes: '已齐套' }, batch_statuses: { pending: '待排' },
            },
            'BatchTable.jsx': () => null,
            'BatchDetail.jsx': () => null,
            'BatchForms.jsx': () => null,
            'BatchOperationEditor.jsx': () => null,
            'BatchMaterialEditor.jsx': () => null,
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchContract.js', 'BatchFiles.jsx', 'BatchWorkspace.jsx',
          ]);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(prompt => { if (prompt) Guards.resolvePrompt(prompt.id, true); });
          const { BatchWorkspace } = getMod('BatchWorkspace.jsx');
          const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: {}, onNav: null }));
          await sb.turns(3);
          sb.click(page(sb, '批量导出'));
          await sb.turns(2);
          assert(modalOf(sb, '导出批次清单'), '批次页：打开真实批次导出窗');
          await exportTwice(sb, '导出批次清单', '下载批次清单', saved, value => { fail = value; }, '批次清单.xlsx', '已交给浏览器下载：批次清单.xlsx（共 2 条）', '批次页');
          unsubscribe();
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe_b_batch_write_basis_publishes_whole_detail_and_keeps_create_page():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 前端第 1 波 · 域 B：真实 useCommand + 真实 BatchWorkspace / BatchDetail / 三个编辑器，只把网络层换成可编排应答。
        // 新增依据归列表读取持有者，批次详情归按 batchRef 的详情读取持有者，两者共用会话的拒绝登记表。
        const bRef = ref(1501), opRef = ref(1502), mRef = ref(1503), oRef = ref(1504), matA = ref(1505), matNew = ref(1506), partRef = ref(1507);
        const requirement = (key, matRef, code) => ({ row_key: key, material_ref: matRef, business_code: code, label: code + '料', unit: 'kg', required_quantity: 5, available_quantity: 0,
          operation_ref: null, review_required: false, arrivals: [], issues: [] });
        // 详情读票（meta.snapshot_ref）与详情写票（write_token）是两张票：默认按写票派生一个不同的读票串，用例需要时显式给出。
        const mkBatch = (token, setupHours, { withOp = true, materials = [requirement('rk-a', matA, 'MA')], snapshot = 'detail-' + token } = {}) => ({
          meta: { source: 'production', snapshot_ref: snapshot }, warnings: [],
          data: {
            ref: bRef, business_code: 'B-1501', label: '轴', plan_code: null, status: 'pending', display_ready_status: 'yes',
            fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
            relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: materials.length, outsourcing_reference_count: 0, execution_reference_count: 0 },
            plan_membership: { state: 'not_in_plan', version: null }, pinned: false, pin_action: { allowed: false, reason_code: 'not_in_plan', reason: '不在当前正式计划里，不能钉死。' }, split_lineage: { tier: 'main', parent: null, children: [] },
            materials: { count: materials.length, requirements: materials }, template: { operation_count: 1, diagnostics: [] }, issues: [],
            operations: withOp ? [{ ref: opRef, business_code: 'B-1501-10', sequence: 10, label: '车削', source: 'internal', resources: {},
              machine_ref: mRef, operator_ref: oRef, setup_hours: setupHours, unit_hours: 0.5, external_group: null, external_days: null, execution_state: 'pending', issues: [] }] : [],
            write_context: { write_token: token, capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true,
              'batch.withdraw': false, 'batch.split_confirm': true, 'batch.unsplit_confirm': false }, blocked_reasons: [
              { action: 'batch.withdraw', message: '这个批次不在当前正式计划里，不需要撤出。' }, { action: 'batch.unsplit_confirm', message: '这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。' }] },
          },
        });
        const defaultListRows = Array.from({ length: 52 }, (_, index) => ({
          ref: index === 20 ? bRef : ref(1601 + index),
          business_code: 'B-' + String(1481 + index),
          write_context: { capabilities: {}, blocked_reasons: [] },
        }));
        // 服务端当前的读快照：列表读取签 listSnapshot，详情预检只认 detailSnapshot、批量预检只认 listSnapshot，旧读票送进来就 409。
        let listSnapshot = tok('l'), detailSnapshot = null, detailReads = 0, liveListRows = null;
        const currentRows = () => liveListRows || defaultListRows;
        const retireDetail = refId => {
          liveListRows = currentRows().filter(row => row.ref !== refId);
          listSnapshot = tok('z');
          throw Object.assign(new Error('该批次已不存在，请返回批次列表重新选择。'), { code: 'entity_not_found', status: 404, confirmedUncommitted: true });
        };
        let detailQueue = [], commandOutcomes = [], materialDetailFail = null, operationChoicesFail = null, keySeq = 0, previewQueue = [], listPageWait = null, listPageQueue = [];
        const submits = [], submitInputs = [], listCalls = [], listPageCalls = [], listReads = [], detailRefs = [], selectionCalls = [], pageViews = [], confirmedPreviews = [], previewCalls = [], previewInputs = [], listScopes = [];
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
          'BatchAPI.js': {
            listPage: async scope => {
              listPageCalls.push(scope.page); listReads.push([scope.page, scope.snapshot_ref]);
              if (scope.snapshot_ref !== undefined && scope.snapshot_ref !== listSnapshot) {
                throw Object.assign(new Error('批次资料已更新，请刷新后重新核对。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
              }
              const capturedSnapshot = listSnapshot;
              const size = scope.size;
              const rows = currentRows();
              const capturedRows = rows.slice((scope.page - 1) * size, scope.page * size);
              const capturedTotal = rows.length;
              const capturedPages = Math.max(1, Math.ceil(capturedTotal / size));
              if (listPageWait) { const wait = listPageWait; listPageWait = null; await wait; }
              if (listPageQueue.length) throw listPageQueue.shift();
              return sb.arrive({
                meta: { source: 'production', snapshot_ref: capturedSnapshot }, warnings: [],
                data: { entities: capturedRows, page: { number: scope.page, size, total: capturedTotal, pages: capturedPages }, create_context: { write_token: tok('n'), capabilities: { 'batch.create': true }, blocked_reasons: [] } },
              });
            },
            selection: async scope => {
              selectionCalls.push(scope.snapshot_ref);
              if (scope.snapshot_ref !== listSnapshot) {
                throw Object.assign(new Error('批次资料已更新，请刷新后重新核对。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
              }
              return { data: { refs: currentRows().map(row => row.ref) } };
            },
            preview: async (action, _ref, input, _scope, snapshot) => {
              previewCalls.push([action, snapshot]); previewInputs.push(input);
              if (snapshot !== (['sync', 'split', 'unsplit'].includes(action) ? detailSnapshot : listSnapshot)) {
                throw Object.assign(new Error('批次资料已更新，请刷新后重新核对。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
              }
              const next = previewQueue.shift();
              if (next instanceof Error) throw next;
              if (typeof next === 'function') return next();
              return sb.arrive(next);
            },
            list: async scope => {
              listCalls.push(scope.page); listScopes.push(scope);
              return sb.arrive({
                meta: { snapshot_ref: listSnapshot },
                data: { create_context: { write_token: tok('m') } },
              });
            },
            choices: async () => ({ data: { parts: [{ ref: partRef, business_code: 'P-1', label: '轴' }] } }),
            detail: async refId => {
              detailReads += 1;
              detailRefs.push(refId);
              const next = detailQueue.length > 1 ? detailQueue.shift() : detailQueue[0];
              const resolved = typeof next === 'function' ? await next(refId) : next;
              if (resolved instanceof Error) throw resolved;
              return sb.arrive(resolved);
            },
            operationChoices: async () => {
              if (operationChoicesFail) throw operationChoicesFail;
              return { data: {
                machines: [{ ref: mRef, business_code: 'M1', label: '车床1', eligible: true }],
                operators: [{ ref: oRef, business_code: 'O1', label: '工人1', eligible: true }],
                suppliers: [], authorizations: [{ machine_ref: mRef, operator_ref: oRef }],
              } };
            },
            materialChoices: async () => ({ meta: { snapshot_ref: tok('c') }, data: { entities: [{ ref: matNew, business_code: 'MN', label: '新料', fields: { unit: 'kg' } }], page: { number: 1, size: 20, total: 1, pages: 1 } } }),
            materialDetail: async refId => {
              if (materialDetailFail) throw materialDetailFail;
              return { data: { ref: refId, status: 'active', fields: { unit: 'kg' } } };
            },
            command: async (kind, action, _r, body) => {
              submits.push({ action, write_token: body.write_token, request_key: body.request_key });
              submitInputs.push(body.input);
              if (action.endsWith('_confirm')) confirmedPreviews.push([action, body.input.preview_ref]);
              const outcome = commandOutcomes.length ? commandOutcomes.shift() : null;
              if (outcome instanceof Error) throw outcome;
              return outcome || { ok: true, result: 'committed', receipt_ref: tok('r'), data: action === 'create' ? { entity_ref: ref(999), business_code: body.input.business_code } : {} };
            },
          },
          // 批次列表的翻页带上当前列表快照（宿主 onPage 的口径），用来核对退役后重读列表丢掉了旧快照。
          'ResourceControls.jsx': { ...controlsStub(R), Pager: ({ unit, onPage, disabled }) => unit === '个批次'
            ? R.createElement('button', { type: 'button', disabled: Boolean(disabled), onClick: () => onPage(2) }, '批次列表下一页') : null },
          'BatchControls.jsx': {
            BaseFields: ({ value, setValue }) => R.createElement('div', null,
              R.createElement('input', { 'aria-label': '批次号', value: value.business_code, onChange: e => setValue({ ...value, business_code: e.target.value }) }),
              R.createElement('input', { 'aria-label': '图号', value: value.part_ref, onChange: e => setValue({ ...value, part_ref: e.target.value }) }),
              R.createElement('input', { 'aria-label': '数量', value: value.quantity, onChange: e => setValue({ ...value, quantity: e.target.value }) })),
            display: String, rawDateEntry: () => null, rawDateEntries: () => null,
          },
          'ResourceForms.jsx': {
            Feedback: () => null,
            savedNotice: () => ({ message: '已保存', issues: [] }),
            SavedNotice: ({ notice }) => R.createElement('div', { 'data-saved-notice': 'true' }, notice.message),
          },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          // 记下宿主可以记住的查看状态：离开再回来时恢复的就是它。
          'WorkbenchPageContext.jsx': { useSnapshot(view, ready) { if (ready) pageViews.push(view.read_view); } },
          'WorkbenchFormat.js': { number: String, date: String, hours: String },
          'WorkbenchTerms.js': {
            refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', due_date: String, ready_date: String,
            operation_sources: { internal: '自制' }, execution_states: { pending: '待开工' },
            batch_priorities: { normal: '普通' }, ready_statuses: { yes: '已齐套' }, batch_statuses: { pending: '待排' },
            sync_outcomes: { keep: '不变', keep_batch: '保留批次修改', replace: '按新工艺替换', choose: '由你选择', remove: '删除', add: '新增' },
            sync_dispositions: { kept: '保留', replaced: '按新工艺替换', added: '新增', removed: '删除', pending: '待选择' },
            sync_choices: { use_template: '用新工艺', keep_batch: '保留批次现状' },
          },
          'BatchTable.jsx': ({ rows, selected, onOpen }) => R.createElement('div', {
            'data-list-rows': rows.map(row => row.business_code).join(','),
            'data-selected-refs': selected.join(','),
          },
            rows.map(row => R.createElement('button', { key: row.ref, type: 'button', onClick: () => onOpen(row.ref) }, '打开批次 ' + row.business_code))),
          'BatchFiles.jsx': () => null,
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
          'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js',
          'BatchForms.jsx', 'BatchOperationEditor.jsx', 'BatchMaterialEditor.jsx', 'BatchDetail.jsx', 'BatchWorkspace.jsx',
        ]);
        const Guards = getMod('WorkbenchGuards.js').default;
        // 离开保护的提示一律放行，记下提示原文：用来核对哪些窗有草稿时会提醒。
        const leavePrompts = [];
        const unsubscribe = Guards.subscribe(p => { if (p) { leavePrompts.push(...p.messages); Guards.resolvePrompt(p.id, true); } });
        const { BatchWorkspace } = getMod('BatchWorkspace.jsx');
        const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const modal = title => sb.document.find(n => n.attributes && n.attributes['data-modal'] === title);
        const inModal = (title, text) => modal(title).find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const opTitle = '工序 10 · 车削', baseTitle = '编辑批次基础信息', matTitle = '物料需求 · B-1501';
        const setupInput = () => modal(opTitle).findAll(n => n.tagName === 'INPUT')[0];
        const detailText = () => sb.document.find(n => n.attributes && n.attributes['data-batch-detail'] === bRef).textContent;
        const openBase = async () => { sb.click(btn('编辑基础信息')); await sb.turns(); assert(modal(baseTitle), '真实基础信息弹窗已打开'); };
        const openOperation = async () => { sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '补充资料')); await sb.turns(); assert(modal(opTitle), '真实单工序弹窗已打开'); };
        const openMaterials = async () => { sb.click(btn('维护物料需求')); await sb.turns(); assert(modal(matTitle), '真实物料弹窗已打开'); };
        const close = async title => { sb.click(inModal(title, '取消') || inModal(title, '关闭')); await sb.turns(); assert(!modal(title), title + ' 已关闭'); };
        const saveOperation = async value => { sb.change(setupInput(), value); sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM')); await sb.turns(); };
        const mountDetail = async () => { const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { entity_ref: bRef }, onNav: null })); await sb.turns(); return m; };
        const installFakeClock = ctx => {
          const realNow = ctx.Date.now;
          const realSetTimeout = ctx.setTimeout;
          const realClearTimeout = ctx.clearTimeout;
          let now = Date.parse('2026-10-12T10:00:00Z');
          let nextId = 1;
          const timers = new Map();
          ctx.Date.now = () => now;
          ctx.setTimeout = (fn, delay = 0, ...args) => {
            const id = nextId++;
            timers.set(id, { fn, args, at: now + Math.max(0, Number(delay) || 0) });
            return id;
          };
          ctx.clearTimeout = id => { timers.delete(id); };
          const advance = (ms, { fire = true } = {}) => {
            now += ms;
            if (!fire) return;
            while (true) {
              let due = null;
              for (const [id, item] of timers) {
                if (item.at <= now && (due === null || item.at < due.at || (item.at === due.at && id < due.id))) {
                  due = { id, ...item };
                }
              }
              if (due === null) break;
              timers.delete(due.id);
              due.fn(...due.args);
            }
          };
          const restore = () => {
            timers.clear();
            ctx.Date.now = realNow;
            ctx.setTimeout = realSetTimeout;
            ctx.clearTimeout = realClearTimeout;
          };
          return {
            isoAfter: ms => new Date(now + ms).toISOString(),
            pendingCount: () => timers.size,
            advance,
            restore,
          };
        };

        // ① A2：基础信息刷新读到 T2（工序换型 3、物料改成 MB）后不采用就关窗：详情页与兄弟窗下次打开拿到整份新批次和新票。
        {
          submits.length = 0;
          detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('2'), 3, { materials: [requirement('rk-b', matA, 'MB')] })];
          const m = await mountDetail();
          assert(detailText().includes('换型 1'));
          await openBase();
          sb.click(inModal(baseTitle, '刷新最新资料'));
          await sb.turns();
          assert(inModal(baseTitle, '采用最新资料'), '本窗显示核对、等用户采用');
          await close(baseTitle);
          assert(detailText().includes('换型 3'), 'A2①: 详情页显示弹窗发布的新工序');
          assert(detailText().includes('MB'), 'A2①: 详情页显示弹窗发布的新物料');
          await openMaterials();
          assert(modal(matTitle).textContent.includes('MB'), 'A2①: 物料弹窗打开即是新物料');
          await close(matTitle);
          await openOperation();
          assert.equal(setupInput().value, '3', 'A2①: 单工序弹窗打开即是新工序');
          assert.equal(btn('保存工序').attributes['data-reason'], '', 'A2①: 新票可直接保存，不要求再刷新');
          await saveOperation('4');
          sameJson(submits.map(s => [s.action, s.write_token]), [['operation_update', tok('2')]], 'A2①: 单工序用基础信息窗发布的新票提交');
          m.unmount();
        }

        // ② A2：物料刷新读到批次 T3 且新增物料核实成功，不采用就关窗：单工序窗拿到 T3 与新工序。
        {
          submits.length = 0; materialDetailFail = null;
          detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('3'), 5)];
          const m = await mountDetail();
          await openMaterials();
          sb.click(inModal(matTitle, '刷新最新资料'));
          await sb.turns();
          assert(inModal(matTitle, '采用最新资料并保留编辑'), '物料核实成功才显示采用');
          await close(matTitle);
          await openOperation();
          assert.equal(setupInput().value, '5', 'A2②: 物料窗发布的整份批次带出新工序');
          await saveOperation('6');
          sameJson(submits.map(s => s.write_token), [tok('3')], 'A2②: 单工序用物料窗发布的新票提交');
          m.unmount();
        }

        // ③ 物料先读批次再核实草稿新增的物料：后一步 503 不采用草稿、不弃未决键、不把整个批次标成读取失败；批次读取照常发布。
        {
          submits.length = 0; materialDetailFail = null;
          const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
          const unavailable = Object.assign(new Error('物料资料暂时读不到'), { code: 'service_unavailable', status: 503 });
          detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('a'), 1), mkBatch(tok('b'), 1), mkBatch(tok('c'), 1), mkBatch(tok('4'), 7)];
          const m = await mountDetail();
          await openMaterials();
          sb.change(modal(matTitle).find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), matNew);
          sb.click(inModal(matTitle, '新增物料'));
          sb.change(modal(matTitle).find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'MN需求量'), '2');
          // (a) 先成功核实一次（读到 A），再刷新读到 B 但物料核实 503：上一份核实结果不能借给 B 去采用。
          sb.click(inModal(matTitle, '刷新最新资料'));
          await sb.turns();
          assert(inModal(matTitle, '采用最新资料并保留编辑'));
          materialDetailFail = unavailable;
          sb.click(inModal(matTitle, '刷新最新资料'));
          await sb.turns();
          assert(!inModal(matTitle, '采用最新资料并保留编辑'), '③a: 新增物料核实失败不能采用草稿，上一份核实结果不复活');
          assert(modal(matTitle).textContent.includes('物料资料暂时读不到'), '③a: 核实失败原因显示在本窗');
          // (b) 核实成功并采用 C 后保存超时，再刷新读到 D 而物料核实 503：不弃未决键，重放用原键原票。
          materialDetailFail = null;
          sb.click(inModal(matTitle, '刷新最新资料'));
          await sb.turns();
          sb.click(inModal(matTitle, '采用最新资料并保留编辑'));
          await sb.turns();
          commandOutcomes = [timeout(), timeout()];
          sb.submitForm(modal(matTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(s => s.write_token), [tok('c')]);
          materialDetailFail = unavailable;
          sb.click(inModal(matTitle, '刷新最新资料'));
          await sb.turns();
          assert(!inModal(matTitle, '采用最新资料并保留编辑'), '③b: 核实失败不能采用草稿');
          sb.submitForm(modal(matTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(s => [s.request_key, s.write_token]), [[submits[0].request_key, tok('c')], [submits[0].request_key, tok('c')]], '③b: 未决原键仍按原键、原票重放');
          materialDetailFail = null;
          await close(matTitle);
          await openOperation();
          assert.equal(btn('保存工序').attributes['data-reason'], '', '③: 批次没有被标成读取失败');
          assert.equal(setupInput().value, '7', '③: 物料窗读到的批次照常发布给兄弟窗');
          await saveOperation('8');
          assert.equal(submits.at(-1).write_token, tok('4'), '③: 兄弟窗用发布的新票提交');
          m.unmount();
        }

        // ④ A4：单工序保存超时后刷新，批次 200 但原工序已被替换：新批次发布给详情页与兄弟窗，原工序退役，未决原键仍可重放。
        {
          submits.length = 0;
          const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
          detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('5'), 1, { withOp: false })];
          const m = await mountDetail();
          await openOperation();
          commandOutcomes = [timeout(), timeout()];
          await saveOperation('2');
          sb.click(inModal(opTitle, '刷新最新资料'));
          await sb.turns();
          assert(modal(opTitle).textContent.includes('该工序已不存在或已被替换'), 'A4: 原工序退役');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '补充资料'), 'A4: 详情页已换成没有这道工序的新批次');
          sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(s => [s.request_key, s.write_token]), [[submits[0].request_key, tok('1')], [submits[0].request_key, tok('1')]], 'A4: 按原键、原票重放核对结果');
          await close(opTitle);
          await openBase();
          assert(!inModal(baseTitle, '采用最新资料'), 'A4: 兄弟窗打开即是新批次，无需核对');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '数量'), '12');
          sb.submitForm(modal(baseTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.at(-1), { action: 'update', write_token: tok('5'), request_key: submits.at(-1).request_key }, 'A4: 兄弟窗用发布的新批次票提交');
          m.unmount();
        }

        // ⑤ 明确判过期的票：关窗重开仍锁；拒绝之后重读回同一串票（A→B→A）是新依据，采用后才能提交。
        {
          submits.length = 0;
          detailQueue = [mkBatch(tok('1'), 1), mkBatch(tok('1'), 1)];
          const m = await mountDetail();
          await openOperation();
          commandOutcomes = [Object.assign(new Error('资料已变化'), { code: 'stale_write', status: 409, confirmedUncommitted: true })];
          await saveOperation('2');
          await close(opTitle);
          await openOperation();
          const locked = btn('保存工序');
          assert.equal(locked.disabled, true, '⑤: 关窗重开仍锁住被拒的票');
          assert.equal(locked.attributes['data-reason'], '工序资料已变化，请先刷新并采用最新资料后再保存。');
          await saveOperation('3');
          assert.equal(submits.length, 1, '⑤: 直接提交表单发出 0 条旧票命令');
          sb.click(inModal(opTitle, '刷新最新资料'));
          await sb.turns();
          sb.click(inModal(opTitle, '采用最新资料'));
          await sb.turns();
          await saveOperation('3');
          sameJson(submits.map(s => s.write_token), [tok('1'), tok('1')], '⑤: 拒绝之后读回的同串票可以提交');
          m.unmount();
        }

        // ⑥ 新增批次：后台另读第 1 页及图号候选，双成功才发布；不改用户正在看的第 2 页；成功后未采用就关窗，重开直接拿到新票，不报刷新失败。
        {
          submits.length = 0; listCalls.length = 0; listPageCalls.length = 0;
          const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: { query: '', page: 2, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} } } }, onNav: null }));
          await sb.turns();
          const shownRows = () => sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes).attributes['data-list-rows'];
          const expectedPage2 = defaultListRows.slice(20, 40).map(row => row.business_code).join(',');
          assert.equal(shownRows(), expectedPage2);
          sb.click(btn('新增批次'));
          await sb.turns();
          sb.click(inModal('新增批次', '刷新最新资料'));
          await sb.turns();
          sameJson(listCalls, [1], '⑥: 新增依据后台另读第 1 页');
          assert(inModal('新增批次', '采用最新资料'), '⑥: 第 1 页与图号候选双成功才显示核对');
          await close('新增批次');
          assert.equal(shownRows(), expectedPage2, '⑥: 用户正在看的第 2 页没有被换掉');
          sameJson(listPageCalls, [2], '⑥: 列表页没有重读');
          sb.click(btn('新增批次'));
          await sb.turns();
          assert(!inModal('新增批次', '采用最新资料'), '⑥: 重开直接取发布的新依据');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '批次号'), 'B-NEW');
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '图号'), partRef);
          sb.change(sb.document.find(n => n.attributes['aria-label'] === '数量'), '10');
          assert.equal(btn('确认新增').attributes['data-reason'], '', '⑥: 成功后未采用就关窗，重开不报刷新失败');
          sb.submitForm(modal('新增批次').find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(s => [s.action, s.write_token]), [['create', tok('m')]], '⑥: 用第 1 页读取签的新增票提交');
          m.unmount();
        }
        // ⑦ U1：拆批普通重新预检不先撤下旧预检；只完成第一步（取到批次快照、拆分预检失败）不换预检；
        // 取消确认窗、回主页面改数量再预检，确认只发新数量对应的新预检票。
        {
          const sbS = createSandbox({});
          sbS.ctx.ReactDOM.createPortal = x => x;
          const Rs = sbS.ctx.React;
          const splitRef = ref(1511), splitKeys = [];
          let previewGate = null, previewSeq = 0;
          sbS.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'BatchAPI.js': {
              detail: async () => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { ref: splitRef } }),
              preview: async (_a, _r, input) => {
                await new Promise((res, rej) => { previewGate = { res, rej }; });
                const n = ++previewSeq;
                return { meta: { source: 'production' }, data: {
                  entity_ref: splitRef, preview_ref: tok(String(n)), source_code: 'B-1511', original_quantity: 10, child_code: 'B-1511-1',
                  quantity: input.quantity, remaining_quantity: 10 - input.quantity, child_tier: 'sub', has_materials: false, startable_quantity: null, maximum_quantity: 9,
                  as_of_date: '2026-10-10', materials: [], warnings: [], can_confirm: true,
                  write_context: { write_token: tok(String(n)), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
                } };
              },
              command: async (_k, _a, _r, body) => { splitKeys.push(body.write_token); return { result: 'committed', receipt_ref: tok('r'), data: { child_ref: ref(1512) } }; },
            },
            'ResourceControls.jsx': controlsStub(Rs),
            'WorkbenchFormat.js': { number: String },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getModS = sbS.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'BatchSplitPanel.jsx']);
          const { BatchSplitPanel } = getModS('BatchSplitPanel.jsx');
          const splitModal = () => sbS.document.find(n => n.attributes && n.attributes['data-modal'] === '确认拆成两批');
          const quantityInput = () => sbS.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次先做数量');
          const mS = sbS.mount(Rs.createElement(BatchSplitPanel, { refs: [splitRef], day: '2026-10-12', disabled: false, guardOwner: 'split-owner', onCommitted() {}, onActivityChange() {} }));
          sbS.change(quantityInput(), '4');
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检可开工数量'));
          await sbS.turns();
          previewGate.res(); await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 首次预检发布 P1');
          sbS.click(splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检可开工数量'));
          await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 普通重新预检进行中不先撤下旧预检');
          previewGate.rej(Object.assign(new Error('拆分预检暂时失败'), { code: 'internal_error', status: 500 })); await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 只取到批次快照、拆分预检失败时不换预检');
          assert(splitModal().textContent.includes('拆分预检暂时失败'), 'U1: 失败原因显示在确认窗里');
          sbS.click(splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sbS.turns();
          assert(!splitModal(), 'U1: 取消关掉确认窗、撤下旧预检');
          sbS.change(quantityInput(), '3');
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检可开工数量'));
          await sbS.turns();
          previewGate.res(); await sbS.turns();
          assert(splitModal().textContent.includes('B-1511-1 先做 3 件'), 'U1: 新数量签出新预检（没确认过拆批，仍编 -1）');
          sbS.click(splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === '确认拆批并选择子批'));
          await sbS.turns();
          sameJson(splitKeys, [tok('2')], 'U1: 确认用与当前数量对应的新预检票');
          mS.unmount();
        }
        // ⑧ 拆批重新预检判出原数量已做不了（constraint_conflict，另一页调低了可用物料）：撤下旧预检、保留输入的数量，旧预检发不出去；
        // 原命令未决时同样撤下，主页面的「重试核对上次结果」仍按原键、原票重放。
        {
          const sbS = createSandbox({});
          sbS.ctx.ReactDOM.createPortal = x => x;
          const Rs = sbS.ctx.React;
          const splitRef = ref(1521), sent = [];
          const conflict = () => Object.assign(new Error('按 2026-10-12 前的到料可开工 2 件；原批 10 件要至少留 1 件，最多可拆 2 件。'),
            { code: 'constraint_conflict', status: 409, confirmedUncommitted: true, fields: [] });
          const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
          // 卡号按制度取主批第一个空着的分卡号：确认成功一张后下一张才编 -2；(d) 之前另一窗删掉了唯一的物料需求，预检 '5' 起没有物料需求。
          let previewOutcomes = [], splitOutcomes = [], splitSnapshot = tok('s'), cards = 0;
          const previewSnapshots = [];
          const share = quantity => ({ business_code: 'MAT-1', label: '钢板', child_required: quantity, source_required: 10 - quantity,
            child_available: quantity, source_available: 10 - quantity, child_arrivals: [], source_arrivals: [] });
          sbS.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            // 服务端当前的批次读快照是 splitSnapshot：详情读到它，拆分预检只认它，旧读票送进来就 409。
            'BatchAPI.js': {
              detail: async () => ({ meta: { source: 'production', snapshot_ref: splitSnapshot }, data: { ref: splitRef } }),
              preview: async (_a, _r, input, _scope, snapshot) => {
                previewSnapshots.push(snapshot);
                if (snapshot !== splitSnapshot) throw Object.assign(new Error('批次资料已更新，请重新预检。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
                const next = previewOutcomes.shift();
                if (next instanceof Error) throw next;
                const materials = next === '5' ? [] : [share(input.quantity)];
                return { meta: { source: 'production' }, data: {
                  entity_ref: splitRef, preview_ref: tok(next), source_code: 'B-1521', original_quantity: 10, child_code: 'B-1521-' + (cards + 1),
                  quantity: input.quantity, remaining_quantity: 10 - input.quantity, child_tier: 'sub', has_materials: materials.length > 0,
                  startable_quantity: materials.length ? 9 : null, maximum_quantity: 9, as_of_date: '2026-10-12', materials, warnings: [], can_confirm: true,
                  write_context: { write_token: tok(next), expires_at: new Date(Date.now() + 15 * 60 * 1000).toISOString(), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
                } };
              },
              command: async (_k, _a, _r, body) => {
                sent.push([body.request_key, body.write_token]);
                const outcome = splitOutcomes.shift();
                if (outcome) throw outcome;
                cards++;
                return { result: 'committed', receipt_ref: tok('r'), data: { child_ref: ref(1522) } };
              },
            },
            'ResourceControls.jsx': controlsStub(Rs),
            'WorkbenchFormat.js': { number: String },
            // 与 ResourceForms.Feedback 同一条显示规则：未决且不在发送时给出重放按钮。
            'ResourceForms.jsx': { Feedback: ({ command }) => command.unconfirmed && !command.busy
              ? Rs.createElement('button', { type: 'button', disabled: Boolean(command.refreshing), onClick: command.replay }, '重试核对上次结果') : null },
          };
          const getModS = sbS.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'BatchSplitPanel.jsx']);
          const GuardsS = getModS('WorkbenchGuards.js').default;
          const unsubscribeS = GuardsS.subscribe(p => { if (p) GuardsS.resolvePrompt(p.id, true); });
          const { BatchSplitPanel } = getModS('BatchSplitPanel.jsx');
          const splitModal = () => sbS.document.find(n => n.attributes && n.attributes['data-modal'] === '确认拆成两批');
          const quantityInput = () => sbS.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次先做数量');
          const panelButton = text => sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const modalButton = text => splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const mS = sbS.mount(Rs.createElement(BatchSplitPanel, { refs: [splitRef], day: '2026-10-12', disabled: false, guardOwner: 'split-conflict', onCommitted() {}, onActivityChange() {} }));
          // (a) 预检先做 5 件得到 P1；重新预检收到 constraint_conflict：P1 撤下，数量还是 5，否决原因留在主页面。
          sbS.change(quantityInput(), '5');
          previewOutcomes = ['1', conflict()];
          sbS.click(panelButton('预检可开工数量'));
          await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1521-1 先做 5 件'), '⑧a: 先发布 P1');
          sbS.click(modalButton('重新预检可开工数量'));
          await sbS.turns();
          assert(!splitModal(), '⑧a: 重检判出原数量做不了，撤下 P1');
          assert.equal(quantityInput().value, '5', '⑧a: 保留输入的数量');
          assert(sbS.document.body.textContent.includes('按 2026-10-12 前的到料可开工 2 件'), '⑧a: 否决原因显示在主页面');
          sameJson(sent, [], '⑧a: 旧预检发出 0 条确认');
          // (b) 改成 2 件得到 P2，确认超时成未决；再重新预检又被判做不了：P2 同样撤下，主页面仍按原键、原票重放。
          sbS.change(quantityInput(), '2');
          previewOutcomes = ['2', conflict()];
          sbS.click(panelButton('预检可开工数量'));
          await sbS.turns();
          splitOutcomes = [timeout()];
          sbS.click(modalButton('确认拆批并选择子批'));
          await sbS.turns();
          sbS.click(modalButton('重新预检可开工数量'));
          await sbS.turns();
          assert(!splitModal(), '⑧b: 未决时重检被判做不了，同样撤下 P2');
          assert.equal(quantityInput().value, '2', '⑧b: 保留输入的数量');
          sbS.click(panelButton('重试核对上次结果'));
          await sbS.turns();
          sameJson(sent, [[sent[0][0], tok('2')], [sent[0][0], tok('2')]], '⑧b: 预检撤下后仍按原键、原票重放核对结果');
          mS.unmount();
          // (c) MAJOR 1：另一窗把批量从 5 改成 8（物料进入待复核），保存成功；原窗按原数量重新预检：
          //     先重读批次取到新读票，拆分预检据新事实明确否决——旧预检撤下、保留输入的数量，旧预检发出 0 条确认。
          //     新开一个面板，不沿用上面已确认成功的命令。
          const mM = sbS.mount(Rs.createElement(BatchSplitPanel, { refs: [splitRef], day: '2026-10-12', disabled: false, guardOwner: 'split-material', onCommitted() {}, onActivityChange() {} }));
          const sentBefore = sent.length;
          for (const [name, published, changed, rejection] of [
            ['⑧c 另一窗改批量', '3', tok('t'), Object.assign(new Error('批次数量或用料口径尚未核对，请在物料需求中核对并保存后再排产或拆批。'),
              { code: 'material_review_required', status: 409, confirmedUncommitted: true, fields: [] })],
          ]) {
            const readBefore = splitSnapshot;
            previewSnapshots.length = 0;
            sbS.change(quantityInput(), '2');
            previewOutcomes = [published];
            sbS.click(panelButton('预检可开工数量'));
            await sbS.turns();
            assert(splitModal() && splitModal().textContent.includes('B-1521-2 先做 2 件'), name + '：先发布旧预检（B-1521-1 已拆出，按制度编 -2）');
            splitSnapshot = changed; previewOutcomes = [rejection];
            sbS.click(modalButton('重新预检可开工数量'));
            await sbS.turns();
            sameJson(previewSnapshots, [readBefore, changed], name + '：重新预检用重读批次得到的新读票');
            assert(!splitModal(), name + '：重检被明确否决，撤下旧预检');
            assert.equal(quantityInput().value, '2', name + '：保留输入的数量');
            assert(sbS.document.body.textContent.includes(rejection.message), name + '：否决原因显示在主页面');
            assert(!panelButton('确认拆批并选择子批'), name + '：确认入口随旧预检撤下');
            assert.equal(sent.length, sentBefore, name + '：旧预检发出 0 条确认');
          }
          // (d) 另一窗移除唯一的物料需求，保存成功：批次成了没有物料需求的批次，按填的数量照样能拆。原窗重新预检先重读批次取到
          //     新读票，发布新预检（不带物料分配表）换掉旧预检；确认只发新预检的票。
          {
            const readBefore = splitSnapshot;
            previewSnapshots.length = 0;
            sbS.change(quantityInput(), '2');
            previewOutcomes = ['4'];
            sbS.click(panelButton('预检可开工数量'));
            await sbS.turns();
            assert(splitModal() && splitModal().textContent.includes('B-1521-2 先做 2 件'), '⑧d 另一窗删唯一需求：先发布旧预检');
            assert(splitModal().find(n => n.attributes && n.attributes['aria-label'] === '拆分物料分配'), '⑧d：旧预检带物料分配表');
            splitSnapshot = tok('u'); previewOutcomes = ['5'];
            sbS.click(modalButton('重新预检可开工数量'));
            await sbS.turns();
            sameJson(previewSnapshots, [readBefore, tok('u')], '⑧d：重新预检用重读批次得到的新读票');
            assert(splitModal() && splitModal().textContent.includes('B-1521-2 先做 2 件'), '⑧d：按没有物料需求的规则发布新预检，换掉旧预检');
            assert(!splitModal().find(n => n.attributes && n.attributes['aria-label'] === '拆分物料分配'), '⑧d：新预检不带物料分配表');
            assert.equal(sent.length, sentBefore, '⑧d：重新预检本身不发确认');
            sbS.click(modalButton('确认拆批并选择子批'));
            await sbS.turns();
            sameJson(sent.slice(sentBefore).map(item => item[1]), [tok('5')], '⑧d：确认只发新预检的票');
          }
          // (e) 排产拆批面板共用首次发送到期门：写票到期后定时器自动禁用按钮并拦截点击，实时 Date.now() 拦截未重绘点击，command.unconfirmed 照常重放。
          {
            let nextExpiresAt = new Date(Date.now() + 15 * 60 * 1000).toISOString();
            const sbExp = createSandbox({});
            sbExp.ctx.ReactDOM.createPortal = x => x;
            const Re = sbExp.ctx.React;
            const expRef = ref(1529), expSent = [];
            let expOutcome = null;
            sbExp.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
              'BatchAPI.js': {
                detail: async () => ({ meta: { source: 'production', snapshot_ref: tok('e') }, data: { ref: expRef } }),
                preview: async (_a, _r, input) => ({ meta: { source: 'production' }, data: {
                  entity_ref: expRef, preview_ref: tok('f'), source_code: 'B-1529', original_quantity: 10, child_code: 'B-1529-1',
                  quantity: input.quantity, remaining_quantity: 10 - input.quantity, child_tier: 'sub', has_materials: false,
                  startable_quantity: null, maximum_quantity: 9, as_of_date: '2026-10-12', materials: [], warnings: [], can_confirm: true,
                  expires_at: nextExpiresAt,
                  write_context: { write_token: tok('f'), expires_at: nextExpiresAt, capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
                } }),
                command: async (_k, _a, _r, body) => {
                  expSent.push([body.request_key, body.write_token]);
                  if (expOutcome) { const err = expOutcome; expOutcome = null; throw err; }
                  return { result: 'committed', receipt_ref: tok('r'), data: { child_ref: ref(1530) } };
                },
              },
              'ResourceControls.jsx': controlsStub(Re),
              'WorkbenchFormat.js': { number: String },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const getModE = sbExp.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'BatchSplitPanel.jsx']);
            const { BatchSplitPanel: ExpSplitPanel } = getModE('BatchSplitPanel.jsx');
            const expModal = () => sbExp.document.find(n => n.attributes && n.attributes['data-modal'] === '确认拆成两批');
            const expInput = () => sbExp.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次先做数量');
            const expBtn = label => sbExp.document.find(n => n.tagName === 'BUTTON' && n.textContent === label);
            const expModalBtn = label => expModal().find(n => n.tagName === 'BUTTON' && n.textContent === label);
            const clock = installFakeClock(sbExp.ctx);
            let mExp = null;
            try {
              mExp = sbExp.mount(Re.createElement(ExpSplitPanel, { refs: [expRef], day: '2026-10-12', disabled: false, guardOwner: 'split-expiry', onCommitted() {}, onActivityChange() {} }));
              // ① 短时写票到点触发定时器自动禁用并拦截首次确认
              sbExp.change(expInput(), '3');
              nextExpiresAt = clock.isoAfter(5000);
              sbExp.click(expBtn('预检可开工数量'));
              await sbExp.turns();
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, false, '⑧e①: 到期前拆批按钮可用');
              assert.equal(clock.pendingCount(), 1, '⑧e①: 到期前已挂接到期定时器');
              clock.advance(5001);
              await sbExp.turns();
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, true, '⑧e①: expires_at 到点自动禁用确认按钮');
              assert.equal(expModalBtn('确认拆批并选择子批').attributes['data-reason'], '当前预检已过期，请点「重新预检可开工数量」重新核对。');
              assert(expModal().textContent.includes('当前预检已过期，请点「重新预检可开工数量」重新核对。'), '⑧e①: 窗内给出到期提示');
              sbExp.click(expModalBtn('确认拆批并选择子批'));
              await sbExp.turns();
              sameJson(expSent, [], '⑧e①: 到期后点击不发首次确认请求');
              // ② 定时器尚未触发但 Date.now() 已跨过 expires_at：点击入口由 checkExpired() 实时拦截并刷新为过期态
              nextExpiresAt = clock.isoAfter(5000);
              sbExp.click(expModalBtn('重新预检可开工数量'));
              await sbExp.turns();
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, false, '⑧e②: 重新预检拿新票恢复按钮');
              assert.equal(clock.pendingCount(), 1, '⑧e②: 新票挂接到期定时器');
              clock.advance(5000, { fire: false });
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, false, '⑧e②: 定时器未触发前按钮尚未重绘');
              sbExp.click(expModalBtn('确认拆批并选择子批'));
              await sbExp.turns();
              sameJson(expSent, [], '⑧e②: 定时器未触发时点击入口实时 Date.now() 拦截首次确认');
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, true, '⑧e②: 实时拦截后刷新按钮为过期禁用态');
              assert.equal(clock.pendingCount(), 0, '⑧e②: 实时拦截重渲染后清理过期定时器');
              // ③ 未决重放态（command.unconfirmed）即使写票过期仍按原请求键照常重放
              nextExpiresAt = clock.isoAfter(5000);
              sbExp.click(expModalBtn('重新预检可开工数量'));
              await sbExp.turns();
              expOutcome = timeout();
              sbExp.click(expModalBtn('确认拆批并选择子批'));
              await sbExp.turns();
              assert.equal(expSent.length, 1, '⑧e③: 首次发送进入未决态');
              clock.advance(5001);
              await sbExp.turns();
              assert.equal(expModalBtn('确认拆批并选择子批').disabled, false, '⑧e③: 未决重放态下写票到期不禁用确认按钮');
              sbExp.click(expModalBtn('确认拆批并选择子批'));
              await sbExp.turns();
              assert.equal(expSent.length, 2, '⑧e③: 写票到期后 command.unconfirmed 照常放行重放');
              assert.equal(expSent[1][0], expSent[0][0], '⑧e③: 重放沿用原请求键');
            } finally {
              try { if (mExp) mExp.unmount(); } finally { clock.restore(); }
            }
          }
          unsubscribeS();
          mM.unmount();
        }
        // ⑨ A4：只有打开批次的权威详情 404 才退役批次，由宿主处理。
        {
          const listScope = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
          // 详情页（含读取失败页）都有「返回列表」，列表页没有。
          const detailShown = () => Boolean(btn('返回列表'));
          const remembered = () => { const view = pageViews.at(-1); return [view.entity_ref, view.selected_refs]; };
          // (a) 没有弹窗：详情自己读到 404 就退出详情、把它移出勾选，并丢掉旧快照重读当前页。
          {
            listReads.length = 0; pageViews.length = 0;
            detailQueue = [retireDetail];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: listScope, selected_refs: [bRef] } }, onNav: null }));
            try {
              await sb.turns();
              sb.click(btn('批次列表下一页'));
              await sb.turns();
              sameJson(listReads, [[1, undefined], [2, tok('l')]], '⑨a: 翻页带上列表快照');
              sb.click(btn('打开批次 B-1501'));
              await sb.turns();
              assert(!detailShown(), '⑨a: 详情读到 404 直接退出详情');
              assert(sb.document.body.textContent.includes('该批次已不存在'), '⑨a: 退出后说明原因');
              assert(sb.document.body.textContent.includes('已选 0 个批次'), '⑨a: 退役批次移出勾选');
              sameJson(listReads, [[1, undefined], [2, tok('l')], [2, undefined]], '⑨a: 丢掉旧快照只重读当前页一次');
              sameJson(remembered(), [null, []], '⑨a: 记住的查看状态不再指向旧批次');
              assert(!btn('打开批次 B-1501'), '⑨a: 刷新后的列表不再显示已删批次');
              const page2Rows = sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes).attributes['data-list-rows'].split(',');
              assert.equal(page2Rows[0], 'B-1502', '⑨a: 删除 B-1501 后第 2 页首行推进为 B-1502');
            } finally {
              m.unmount();
              liveListRows = null;
              listSnapshot = tok('l');
            }
          }
          // (b) 弹窗开着：基础信息、单工序、物料三个编辑器整批读到 404 都交给宿主——弹窗留着原因、停供新写，宿主立即移出勾选、重读列表；
          //     关窗才退出详情，之后记住的查看状态不再指向它，旧票一条也没发。
          for (const [open, title, saveText] of [[openBase, baseTitle, '保存基础信息'], [openOperation, opTitle, '保存工序'], [openMaterials, matTitle, '核对并保存需求']]) {
            submits.length = 0; listReads.length = 0; pageViews.length = 0;
            detailQueue = [mkBatch(tok('1'), 1), retireDetail];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: listScope, selected_refs: [bRef], entity_ref: bRef } }, onNav: null }));
            try {
              await sb.turns();
              await open();
              const listReadsBefore = listReads.length;
              sb.click(inModal(title, '刷新最新资料'));
              await sb.turns();
              assert(modal(title).textContent.includes('该批次已不存在'), title + '：弹窗留着退役原因');
              const save = inModal(title, saveText);
              assert.equal(save.disabled, true, title + '：停供新写');
              assert.equal(save.attributes['data-reason'], '该批次已不存在，请关闭后返回批次列表。', title + '：按批次已不存在提示');
              sb.submitForm(modal(title).find(n => n.tagName === 'FORM'));
              await sb.turns();
              assert(detailShown(), title + '：关窗前不退出详情，不打断用户正在核对的弹窗');
              assert.equal(listReads.length, listReadsBefore + 1, title + '：宿主立即重读列表');
              await close(title);
              assert(!detailShown(), title + '：关窗后退出详情');
              assert(sb.document.body.textContent.includes('已选 0 个批次'), title + '：退役批次已移出勾选');
              sameJson(remembered(), [null, []], title + '：记住的查看状态不再指向旧批次');
              sameJson(submits, [], title + '：旧票发出 0 条命令');
            } finally {
              m.unmount();
              liveListRows = null;
              listSnapshot = tok('l');
            }
          }
          // (c) 未决的单工序保存遇到整批 404：弹窗仍按原键、原票重放核对结果；关窗确认放弃后才退出详情，之后不再发命令。
          {
            submits.length = 0;
            const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
            detailQueue = [mkBatch(tok('1'), 1), retireDetail];
            const m = await mountDetail();
            try {
              await openOperation();
              commandOutcomes = [timeout(), timeout()];
              await saveOperation('2');
              sb.click(inModal(opTitle, '刷新最新资料'));
              await sb.turns();
              assert(detailShown(), '⑨c: 未决时关窗前不退出详情');
              sb.submitForm(modal(opTitle).find(n => n.tagName === 'FORM'));
              await sb.turns();
              sameJson(submits.map(s => [s.request_key, s.write_token]), [[submits[0].request_key, tok('1')], [submits[0].request_key, tok('1')]], '⑨c: 退役后仍按原键、原票重放');
              await close(opTitle);
              assert(!detailShown(), '⑨c: 关窗后退出详情');
              assert.equal(submits.length, 2, '⑨c: 关窗后不再发命令');
            } finally {
              m.unmount();
              liveListRows = null;
              listSnapshot = tok('l');
            }
          }
          // (d) 工序候选读到 404 只退役这道工序：单工序弹窗按工序已不存在锁住；批次不退役，关窗后仍在详情，基础信息照常保存。
          {
            submits.length = 0;
            detailQueue = [mkBatch(tok('1'), 1)];
            operationChoicesFail = Object.assign(new Error('该工序已不存在。'), { code: 'entity_not_found', status: 404 });
            const m = await mountDetail();
            await openOperation();
            assert.equal(btn('保存工序').attributes['data-reason'], '该工序已不存在或已被替换，请关闭后重新核对批次工序。', '⑨d: 候选 404 只退役工序');
            operationChoicesFail = null;
            await close(opTitle);
            assert(detailShown(), '⑨d: 批次没有退役，关窗后仍在详情');
            await openBase();
            sb.change(sb.document.find(n => n.attributes['aria-label'] === '数量'), '12');
            sb.submitForm(modal(baseTitle).find(n => n.tagName === 'FORM'));
            await sb.turns();
            sameJson(submits.map(s => [s.action, s.write_token]), [['update', tok('1')]], '⑨d: 批次照常可保存');
            m.unmount();
          }
        }
        // ⑩ MAJOR 2：确认窗只展示宿主发布的预检；确认被明确判过期后宿主按票撤下它，同步窗引导同窗「重新预检」，其余动作按「关闭后重新核对」锁住，再点发出 0 条。
        // 关窗重开或同窗重检时，宿主给签票所用的那张读票记待续：先续读票、首次预检就带新读票，用户再确认才送新预检。
        // 列表读票、详情读票、详情写票、预检确认票四者各不相同；桩只认服务端当前的读票，按实际送出的票作答。
        {
          const freshExpiry = () => new Date(sb.ctx.Date.now() + 15 * 60 * 1000).toISOString();
          const syncPreview = name => ({ meta: { source: 'production' }, warnings: [], data: {
            operation: 'batch.sync_confirm', entity_ref: bRef, business_code: 'B-1501', preview_ref: tok(name),
            choice_counts: { total: 0, pending: 0 }, disposition_counts: { kept: 0, replaced: 0, added: 0, removed: 0 }, changes: [], external_groups: { before: [], after: [] },
            materials: [], material_targets: [], problems: [], warnings: [], can_confirm: true, expires_at: freshExpiry(),
            write_context: { write_token: tok(name), expires_at: freshExpiry(), capabilities: { 'batch.sync_confirm': true }, blocked_reasons: [] },
          } });
          const copyPreview = name => ({ meta: { source: 'production' }, warnings: [], data: {
            operation: 'batch.bulk_confirm', action: 'copy', preview_ref: tok(name), count: 1, warnings: [], can_confirm: true, expires_at: freshExpiry(),
            rows: [{ entity_ref: bRef, before: mkBatch(tok('1'), 1).data, after: { ...mkBatch(tok('1'), 1).data, business_code: 'B-1501-C' } }],
            write_context: { write_token: tok(name), expires_at: freshExpiry(), capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] },
          } });
          const staleWrite = () => Object.assign(new Error('批次资料已变化，请重新核对。'), { code: 'stale_write', status: 409, confirmedUncommitted: true });
          const syncTitle = '确认更新批次工序', syncButton = () => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '预检工序更新');
          const copyTitle = '确认批量复制';
          // (a) 工序更新（详情读票）：S1 → P1 → 另一窗改了本批次 → 确认 409 → 关窗 → 点原按钮：先重读同一批次取到 S2，
          //     整份新详情发布给详情页，首次预检就带 S2 → P2 → 用户确认送 P2。
          {
            submits.length = 0; confirmedPreviews.length = 0; previewCalls.length = 0;
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [syncPreview('p')];
            const m = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            assert(modal(syncTitle), '⑩a: 宿主发布工序更新预检');
            sameJson(previewCalls, [['sync', tok('a')]], '⑩a: 首次预检送详情读票 S1');
            detailSnapshot = tok('b'); detailQueue = [mkBatch(tok('2'), 3, { snapshot: tok('b') })];
            commandOutcomes = [staleWrite()];
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            const locked = inModal(syncTitle, '确认更新工序');
            assert.equal(locked.disabled, true, '⑩a: 确认被拒后这份预检不能再确认');
            assert.equal(locked.attributes['data-reason'], '当前预检已失效，请点「重新预检」重新核对。');
            sb.click(locked);
            await sb.turns();
            sameJson(confirmedPreviews, [['sync_confirm', tok('p')]], '⑩a: 直接再点发出 0 条');
            await close(syncTitle);
            assert(detailText().includes('换型 1'), '⑩a: 关窗时详情页还是旧批次');
            const readsBefore = detailReads;
            previewQueue = [syncPreview('q')];
            sb.click(syncButton());
            await sb.turns();
            assert.equal(detailReads, readsBefore + 1, '⑩a: 重新核对先重读同一批次');
            sameJson(previewCalls, [['sync', tok('a')], ['sync', tok('b')]], '⑩a: 首次预检就带重读得到的 S2，只发一次');
            assert(detailText().includes('换型 3'), '⑩a: 重读到的整份详情发布给详情页');
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            sameJson(confirmedPreviews, [['sync_confirm', tok('p')], ['sync_confirm', tok('q')]], '⑩a: 用户确认送 P2');
            m.unmount();
          }
          // (b) 工序更新确认被判过期后另一窗删了这个批次：重新核对时重读批次 404，宿主退役批次、退出详情并说明原因，不发出预检。
          {
            previewCalls.length = 0; confirmedPreviews.length = 0;
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [syncPreview('p')];
            const m = await mountDetail();
            try {
              sb.click(syncButton());
              await sb.turns();
              commandOutcomes = [staleWrite()];
              sb.click(inModal(syncTitle, '确认更新工序'));
              await sb.turns();
              await close(syncTitle);
              detailQueue = [retireDetail];
              sb.click(syncButton());
              await sb.turns();
              assert(!btn('返回列表'), '⑩b: 重读批次 404，退出详情');
              assert(sb.document.body.textContent.includes('该批次已不存在'), '⑩b: 退出后说明原因');
              sameJson(previewCalls, [['sync', tok('a')]], '⑩b: 404 后不发出预检');
            } finally {
              m.unmount();
              liveListRows = null;
              listSnapshot = tok('l');
            }
          }
          // (c) 批量复制（列表读票）：列表停在第 2 页、按交期倒序、每页 50 条，列表读票 L1 → P1 → 另一窗改了所选批次 → 确认 409 → 关窗 →
          //     点原按钮：先按原筛选、排序与每页条数另读第 1 页取到 L2（正在看的第 2 页不重读），首次预检就带 L2 → P2 → 用户确认送 P2。
          {
            previewCalls.length = 0; confirmedPreviews.length = 0; listScopes.length = 0; listPageCalls.length = 0;
            listSnapshot = tok('c');
            const viewScope = { query: 'B-15', page: 2, size: 50, sort: 'due_date', direction: 'desc', column_filters: {} };
            previewQueue = [copyPreview('x')];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: viewScope, selected_refs: [bRef] } }, onNav: null }));
            await sb.turns();
            sb.click(btn('复制所选'));
            await sb.turns();
            assert(modal(copyTitle), '⑩c: 宿主发布批量复制预检');
            sameJson(previewCalls, [['bulk', tok('c')]], '⑩c: 首次预检送列表读票 L1');
            listSnapshot = tok('e');
            commandOutcomes = [staleWrite()];
            sb.click(inModal(copyTitle, '确认变更'));
            await sb.turns();
            assert.equal(inModal(copyTitle, '确认变更').disabled, true, '⑩c: 确认被拒后这份预检不能再确认');
            await close(copyTitle);
            previewQueue = [copyPreview('y')];
            sb.click(btn('复制所选'));
            await sb.turns();
            sameJson(listScopes, [{ query: 'B-15', page: 1, size: 50, sort: 'due_date', direction: 'desc', column_filters: {} }], '⑩c: 按原筛选、排序与每页条数另读第 1 页续票');
            sameJson(listPageCalls, [2], '⑩c: 正在看的第 2 页没有重读');
            sameJson(previewCalls, [['bulk', tok('c')], ['bulk', tok('e')]], '⑩c: 首次预检就带续到的 L2，只发一次');
            sb.click(inModal(copyTitle, '确认变更'));
            await sb.turns();
            sameJson(confirmedPreviews, [['bulk_confirm', tok('x')], ['bulk_confirm', tok('y')]], '⑩c: 用户确认送 P2');
            m.unmount();
          }
          const signed = name => ({ write_token: tok(name), expires_at: freshExpiry(), capabilities: {}, blocked_reasons: [] });
          // (d) 详情拆批（详情读票）：先填数量再预检，预检送打开批次的详情读票和这次的数量；改数量就撤下旧预检，重新预检后才能确认。
          {
            previewCalls.length = 0; previewInputs.length = 0; confirmedPreviews.length = 0;
            const splitPlan = (name, count) => ({ meta: { source: 'production' }, warnings: [], data: {
              entity_ref: bRef, operation: 'batch.split_confirm', preview_ref: tok(name), source_code: 'B-1501', child_code: 'B-1501-1', child_tier: 'sub',
              has_materials: false, original_quantity: 10, quantity: count, remaining_quantity: 10 - count, startable_quantity: null, maximum_quantity: 9, as_of_date: '2026-10-10', materials: [], warnings: [],
              can_confirm: true, expires_at: freshExpiry(), write_context: signed(name),
            } });
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [splitPlan('s', 4), splitPlan('t', 5)];
            const m = await mountDetail();
            sb.click(btn('拆批'));
            await sb.turns();
            const splitTitle = '拆批', quantity = () => modal(splitTitle).find(n => n.tagName === 'INPUT');
            assert.equal(inModal(splitTitle, '确认拆批').attributes['data-reason'], '请先预检可开工数量。', '⑩d: 还没预检不能确认');
            sb.change(quantity(), '4');
            sb.click(inModal(splitTitle, '预检可开工数量'));
            await sb.turns();
            sameJson(previewCalls, [['split', tok('a')]], '⑩d: 拆批预检送打开批次的详情读票');
            sameJson(previewInputs, [{ quantity: 4 }], '⑩d: 送这次填的数量');
            assert(modal(splitTitle).textContent.includes('B-1501-1 先做 4 件'), '⑩d: 窗内显示拆批预检');
            sb.change(quantity(), '5');
            await sb.turns();
            assert(!modal(splitTitle).textContent.includes('B-1501-1 先做 4 件'), '⑩d: 改数量撤下旧预检');
            assert.equal(inModal(splitTitle, '确认拆批').attributes['data-reason'], '请先预检可开工数量。');
            sb.click(inModal(splitTitle, '预检可开工数量'));
            await sb.turns();
            sameJson(previewInputs, [{ quantity: 4 }, { quantity: 5 }], '⑩d: 重新预检送改后的数量');
            assert(modal(splitTitle).textContent.includes('B-1501-1 先做 5 件'), '⑩d: 窗内显示按新数量的预检');
            sb.click(inModal(splitTitle, '确认拆批'));
            await sb.turns();
            sameJson(confirmedPreviews, [['split_confirm', tok('t')]], '⑩d: 确认送重新预检的那一份');
            m.unmount();
          }
          // (e) 撤销拆批（详情读票）：分卡详情点「撤销拆批」，预检送打开批次的详情读票；
          //     ① 母批正常存在：确收后切到 parentRef 读母批详情与第 1 页列表，刷新成功即关窗并留在母批详情；
          //     ② 母批先 503 再 404：503 时弹窗留在 done 态且命令仅发 1 次；点「刷新保存结果」仍读 parentRef 并收到 404，
          //        等待列表刷新完成后自动关窗退回批次列表（不滞留已删母批详情）并保留保存提示。
          {
            previewCalls.length = 0; confirmedPreviews.length = 0; detailRefs.length = 0;
            const parentRef = ref(1599);
            const card = mkBatch(tok('1'), 1, { snapshot: tok('a') });
            card.data.split_lineage = { tier: 'sub', parent: { ref: parentRef, business_code: 'B-1500' }, children: [] };
            card.data.write_context.capabilities['batch.unsplit_confirm'] = true;
            card.data.write_context.blocked_reasons = card.data.write_context.blocked_reasons.filter(row => row.action !== 'batch.unsplit_confirm');
            const parent = mkBatch(tok('2'), 1, { snapshot: tok('b') });
            parent.data.ref = parentRef; parent.data.business_code = 'B-1500';
            const unsplitPreview = () => ({ meta: { source: 'production' }, warnings: [], data: {
              entity_ref: bRef, operation: 'batch.unsplit_confirm', preview_ref: tok('u'), child_code: 'B-1501', parent_ref: parentRef, parent_code: 'B-1500',
              returned_quantity: 10, parent_quantity_before: 5, parent_quantity: 15, parent_ready_status: 'yes', parent_display_ready_status: 'yes', deleted_operation_count: 1, materials: [], warnings: [],
              can_confirm: true, expires_at: freshExpiry(), write_context: signed('u'),
            } });
            detailSnapshot = tok('a'); detailQueue = [card, parent];
            previewQueue = [unsplitPreview()];
            const m = await mountDetail();
            sb.click(btn('撤销拆批'));
            await sb.turns();
            const unsplitTitle = '撤销拆批 · B-1501';
            assert(modal(unsplitTitle), '⑩e: 宿主发布撤销拆批预检');
            sameJson(previewCalls, [['unsplit', tok('a')]], '⑩e: 撤销拆批预检送打开批次的详情读票');
            commandOutcomes = [{ ok: true, result: 'committed', receipt_ref: tok('v'),
              data: { entity_ref: bRef, parent_ref: parentRef, business_code: 'B-1500', parent_quantity: 15, deleted_refs: [bRef] } }];
            sb.click(inModal(unsplitTitle, '确认撤销拆批'));
            await sb.turns();
            sameJson(confirmedPreviews, [['unsplit_confirm', tok('u')]], '⑩e: 确认送这份预检');
            await sb.turns(3);
            assert(!modal(unsplitTitle), '⑩e: 确认后刷新成功即关窗');
            assert(sb.document.find(n => n.attributes && n.attributes['data-batch-detail'] === parentRef), '⑩e: 确认后打开原批详情');
            sameJson(detailRefs, [bRef, parentRef], '⑩e: 撤销拆批确收后读取母批详情');
            m.unmount();

            submits.length = 0; detailRefs.length = 0;
            const serviceDown = () => Object.assign(new Error('服务暂时不可用，请稍后重试。'), { code: 'service_unavailable', status: 503, confirmedUncommitted: false });
            detailSnapshot = tok('a'); detailQueue = [card, serviceDown(), retireDetail];
            previewQueue = [unsplitPreview()];
            const m2 = await mountDetail();
            try {
              sb.click(btn('撤销拆批'));
              await sb.turns();
              assert(modal(unsplitTitle), '⑩e②: 宿主发布撤销拆批预检');
              const listBeforeUnsplit = listPageCalls.length;
              commandOutcomes = [{ ok: true, result: 'committed', receipt_ref: tok('w'),
                data: { entity_ref: bRef, parent_ref: parentRef, business_code: 'B-1500', parent_quantity: 15, deleted_refs: [bRef] } }];
              sb.click(inModal(unsplitTitle, '确认撤销拆批'));
              await sb.turns();
              assert.equal(submits.length, 1, '⑩e②: 撤销拆批命令仅发 1 次');
              assert(modal(unsplitTitle), '⑩e②: 母批详情 503 后弹窗留在 done 态');
              assert(inModal(unsplitTitle, '刷新保存结果'), '⑩e②: 母批详情 503 后保留刷新保存结果入口');
              sameJson(detailRefs, [bRef, parentRef], '⑩e②: 撤销拆批确收后按 parentRef 读母批详情');
              assert.equal(listPageCalls.length, listBeforeUnsplit, '⑩e②: 母批详情 503 尚未触发列表刷新');
              let releaseUnsplitList = null;
              listPageWait = new Promise(resolve => { releaseUnsplitList = resolve; });
              sb.click(inModal(unsplitTitle, '刷新保存结果'));
              await sb.turns();
              sameJson(detailRefs, [bRef, parentRef, parentRef], '⑩e②: 点击刷新保存结果仍读 parentRef 并收到 404');
              assert.equal(submits.length, 1, '⑩e②: 点击刷新保存结果不重提撤销拆批命令');
              assert(modal(unsplitTitle), '⑩e②: 母批 404 后等待列表完成前弹窗保持打开');
              assert(!sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑩e②: 列表完成前尚未弹出保存提示');
              assert.equal(listPageCalls.length, listBeforeUnsplit + 1, '⑩e②: 母批 404 结算后才发一次第一页列表刷新');
              releaseUnsplitList();
              await sb.turns();
              assert(!modal(unsplitTitle), '⑩e②: 列表刷新完成后自动关窗');
              assert(!btn('返回列表'), '⑩e②: 已删母批不滞留在详情页，自动退回批次列表');
              assert(sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑩e②: 自动关窗回列表后保留保存提示');
              assert.equal(submits.length, 1, '⑩e②: 全程撤销拆批命令只发 1 次');
            } finally {
              m2.unmount();
              liveListRows = null;
              listSnapshot = tok('l');
            }
          }
          // (f) A1 同步窗草稿解耦、撤票、同草稿重试与离开守卫：
          //     ① 首次点击单选在途取消即弹出离开守卫，单选已反映本地草稿；
          //     ② 已拿票 P1 后二次改选遇 503：旧票立即撤下，控件保留新选择、隐藏“确认后按上表更新”，点确认发出 0 次旧票，取消仍提醒离开；
          //     ③ 点「重新预检」按完整新草稿拿到新票 P2 后确认只送 P2。
          {
            const op20 = { sequence: 20, piece_id: null, label: '铣削', source: 'internal', setup_hours: 1.25, unit_hours: 0.2, external_days: null,
              external_group: null, machine_ref: null, operator_ref: null, supplier_ref: null, op_type_ref: null, resources: {} };
            const op20New = { ...op20, label: '磨削', setup_hours: 0.5 };
            const syncDraftPreview = ({ name, choice = null, materialChosen = false, targetKey = null, canConfirm = false } = {}) => ({
              meta: { source: 'production' }, warnings: [], data: {
                operation: 'batch.sync_confirm', entity_ref: bRef, business_code: 'B-1501',
                preview_ref: canConfirm ? tok(name) : null,
                choice_counts: { total: 1, pending: choice === null ? 1 : 0 },
                disposition_counts: { kept: choice === 'keep_batch' ? 1 : 0, replaced: choice === 'use_template' ? 1 : 0, added: 0, removed: 1 },
                changes: [
                  { outcome: 'choose', choice, disposition: choice === null ? 'pending' : choice === 'keep_batch' ? 'kept' : 'replaced',
                    sequence: 20, template_operation_ref: 't20', operation_ref: 'o20', before: op20,
                    after: choice === null ? null : choice === 'keep_batch' ? op20 : op20New,
                    candidates: choice === null ? { keep_batch: op20, use_template: op20New } : null,
                    assignment: null, message: '请选择用新工艺还是保留批次现状。' },
                  { outcome: 'remove', choice: null, disposition: 'removed', sequence: 30, template_operation_ref: null, operation_ref: 'o30',
                    before: { ...op20, sequence: 30, label: '钻孔' }, after: null, candidates: null, assignment: null, message: '更新后删除。' },
                ],
                external_groups: { before: [], after: [] },
                materials: [{ row_key: 'rk-1', business_code: 'MAT-1', label: '钢板', sequence: 30, handling: 'choose', target_key: targetKey, chosen: materialChosen }],
                material_targets: [{ target_key: 't20', sequence: 20, label: '铣削' }],
                problems: canConfirm ? [] : [{ code: 'choice_missing', message: '请完成全部选择。' }],
                warnings: [], can_confirm: canConfirm,
                expires_at: canConfirm ? freshExpiry() : null,
                write_context: canConfirm ? signed(name) : null,
              },
            });
            const radioFor = labelText => modal(syncTitle).findAll(n => n.tagName === 'LABEL').find(n => n.textContent === labelText).find(n => n.tagName === 'INPUT');
            const matSelect = () => modal(syncTitle).find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === 'MAT-1更新后用在');
            const serviceDown = () => Object.assign(new Error('服务暂时不可用，请稍后重试。'), { code: 'service_unavailable', status: 503, confirmedUncommitted: false });

            // ① 首次点选在途取消即触发离开确认
            previewCalls.length = 0; previewInputs.length = 0; confirmedPreviews.length = 0; leavePrompts.length = 0;
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            let releaseInFlight = null;
            previewQueue = [syncDraftPreview(), () => new Promise(resolve => { releaseInFlight = resolve; })];
            const m1 = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            assert(modal(syncTitle), '⑩f①: 打开带待选项的同步窗');
            sb.change(radioFor('保留批次现状'), '', true);
            await sb.turns();
            assert.equal(radioFor('保留批次现状').checked, true, '⑩f①: 回包前单选立刻反映本地草稿');
            await close(syncTitle);
            sameJson(leavePrompts, ['批次变更确认尚未完成，离开会放弃本次填写和确认。'], '⑩f①: 首次选择在途取消弹出离开提醒');
            if (releaseInFlight) releaseInFlight(syncDraftPreview({ choice: 'keep_batch' }));
            await sb.turns();
            m1.unmount();

            // ② 拿票 P1 后二次改选遇 503：旧票被撤、点确认 0 次发出旧票；③ 点「重新预检」拿新票 P2 提交
            previewCalls.length = 0; previewInputs.length = 0; confirmedPreviews.length = 0; leavePrompts.length = 0; commandOutcomes = [];
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [
              syncDraftPreview(),
              syncDraftPreview({ choice: 'keep_batch' }),
              syncDraftPreview({ name: 'p', choice: 'keep_batch', materialChosen: true, targetKey: null, canConfirm: true }),
              serviceDown(),
              syncDraftPreview({ name: 'q', choice: 'use_template', materialChosen: true, targetKey: null, canConfirm: true }),
            ];
            const m2 = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            sb.change(radioFor('保留批次现状'), '', true);
            await sb.turns();
            sb.change(matSelect(), '__start__');
            await sb.turns();
            assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f②: 两项选完拿到有效票 P1');
            assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f②: 有效票展示确认后更新说明');
            // 二次改选“用新工艺”遇 503
            sb.change(radioFor('用新工艺'), '', true);
            await sb.turns();
            assert.equal(radioFor('用新工艺').checked, true, '⑩f②: 503 失败后控件保留新选择“用新工艺”');
            assert.equal(sb.handlers(matSelect()).value, '__start__', '⑩f②: 503 失败后保留已选用料去处“开工前”');
            assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f②: 503 失败后隐藏“确认后按上表更新”');
            const confirmAfter503 = inModal(syncTitle, '确认更新工序');
            assert.equal(confirmAfter503.disabled, true, '⑩f②: 503 失败后确认按钮保持禁用，不恢复旧票 P1');
            sb.click(confirmAfter503);
            await sb.turns();
            sameJson(confirmedPreviews, [], '⑩f②: 503 后点确认 0 次发出旧票 P1');
            // 503 失败后，点「重新预检」按完整新草稿重试拿到新票 P2
            const retryBtn = inModal(syncTitle, '重新预检');
            assert(retryBtn && !retryBtn.disabled, '⑩f③: 503 后窗内提供可点击的「重新预检」按钮');
            sb.click(retryBtn);
            await sb.turns();
            sameJson(previewInputs.at(-1), { choices: { o20: 'use_template' }, materials: { 'rk-1': null } }, '⑩f③: 重新预检送出当前完整草稿');
            assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f③: 重新预检成功拿到新票 P2');
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            sameJson(confirmedPreviews, [['sync_confirm', tok('q')]], '⑩f③: 确认只提交新票 P2');
            m2.unmount();

            // ④ 首次用料选“开工前”遇 503 失败后取消：草稿未丢，取消弹出离开确认
            previewCalls.length = 0; previewInputs.length = 0; leavePrompts.length = 0;
            detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [syncDraftPreview(), serviceDown()];
            const m3 = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            sb.change(matSelect(), '__start__');
            await sb.turns();
            assert.equal(sb.handlers(matSelect()).value, '__start__', '⑩f④: 首次选用料遇 503 仍保留“开工前”');
            await close(syncTitle);
            sameJson(leavePrompts, ['批次变更确认尚未完成，离开会放弃本次填写和确认。'], '⑩f④: 503 失败后取消仍弹出离开确认');
            m3.unmount();

            // ⑤ 同步窗遇到 choice_unexpected 与 material_choice_unexpected（HTTP 200 can_confirm: false 且剪枝后窗内 0 个选择控件）：
            //    宿主持有的 syncDraft 剪枝后与 submittedSync 不再同引用，窗内 0 个选择控件时仍显示并启用「重新预检」，
            //    禁用原因指向「重新预检」，点「重新预检」发出剪枝后干净请求拿到写票并成功确认。
            const zeroControlSyncPreview = ({ code, message, canConfirm = false, name = 'z', expiresAt = freshExpiry() }) => ({
              meta: { source: 'production' }, warnings: [], data: {
                operation: 'batch.sync_confirm', entity_ref: bRef, business_code: 'B-1501',
                preview_ref: canConfirm ? tok(name) : null,
                choice_counts: { total: 0, pending: 0 },
                disposition_counts: { kept: 1, replaced: 0, added: 0, removed: 0 },
                changes: [
                  { outcome: 'keep', choice: null, disposition: 'kept', sequence: 20, template_operation_ref: 't20', operation_ref: 'o20',
                    before: op20, after: op20, candidates: null, assignment: null, message: null },
                ],
                external_groups: { before: [], after: [] },
                materials: [],
                material_targets: [],
                problems: canConfirm ? [] : [{ code, message }],
                warnings: [], can_confirm: canConfirm,
                expires_at: canConfirm ? expiresAt : null,
                write_context: canConfirm ? { ...signed(name), expires_at: expiresAt } : null,
              },
            });
            for (const [label, trigger, code, message, ticketName] of [
              ['choice_unexpected', () => sb.change(radioFor('保留批次现状'), '', true), 'choice_unexpected',
                '提交的工序选择里有不需要选的工序，资料可能已变化。请按这次预检重新选择。', 'c'],
              ['material_choice_unexpected', () => sb.change(matSelect(), 't20'), 'material_choice_unexpected',
                '提交的物料去处里有不需要选的物料，资料可能已变化。请按这次预检重新选择。', 'm'],
            ]) {
              previewCalls.length = 0; previewInputs.length = 0; confirmedPreviews.length = 0; commandOutcomes = [];
              detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
              previewQueue = [
                syncDraftPreview(),
                zeroControlSyncPreview({ code, message, canConfirm: false }),
                zeroControlSyncPreview({ canConfirm: true, name: ticketName }),
              ];
              const mPrune = await mountDetail();
              sb.click(syncButton());
              await sb.turns();
              trigger();
              await sb.turns();
              assert.equal(modal(syncTitle).findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'radio').length, 0, '⑩f⑤(' + label + '): 剪枝后窗内 0 个单选');
              assert.equal(modal(syncTitle).findAll(n => n.tagName === 'SELECT').length, 0, '⑩f⑤(' + label + '): 剪枝后窗内 0 个下拉');
              assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑤(' + label + '): 剪枝后不显示确认后按上表更新');
              const confirmBtn = inModal(syncTitle, '确认更新工序');
              assert.equal(confirmBtn.disabled, true, '⑩f⑤(' + label + '): 剪枝后确认禁用');
              assert.equal(confirmBtn.attributes['data-reason'], '当前预检与当前选择不一致，请点「重新预检」重新核对。', '⑩f⑤(' + label + '): 禁用原因指向重新预检');
              const repreviewBtn = inModal(syncTitle, '重新预检');
              assert(repreviewBtn && !repreviewBtn.disabled, '⑩f⑤(' + label + '): 0 个选择控件仍显示并启用「重新预检」');
              sb.click(repreviewBtn);
              await sb.turns();
              sameJson(previewInputs.at(-1), { choices: {}, materials: {} }, '⑩f⑤(' + label + '): 点「重新预检」发出剪枝后干净请求');
              assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f⑤(' + label + '): 重新预检拿到写票后可确认');
              assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑤(' + label + '): 拿票后显示确认后按上表更新');
              assert(!inModal(syncTitle, '重新预检'), '⑩f⑤(' + label + '): 写票有效且无未决剪枝时不显示重新预检');
              sb.click(inModal(syncTitle, '确认更新工序'));
              await sb.turns();
              sameJson(confirmedPreviews, [['sync_confirm', tok(ticketName)]], '⑩f⑤(' + label + '): 拿票后确认成功');
              mPrune.unmount();
            }

            // ⑥ 同步窗写票到期后隐藏“确认后按上表更新”、禁用原因指向「重新预检」、定时器未触发时由 checkExpired() 实时拦截、点击「重新预检」恢复签票并确认成功
            {
              previewCalls.length = 0; previewInputs.length = 0; confirmedPreviews.length = 0; commandOutcomes = [];
              detailSnapshot = tok('a'); detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
              const clock = installFakeClock(sb.ctx);
              let mExp = null;
              try {
                previewQueue = [
                  zeroControlSyncPreview({ canConfirm: true, name: 'x', expiresAt: clock.isoAfter(5000) }),
                  zeroControlSyncPreview({ canConfirm: true, name: 'y', expiresAt: clock.isoAfter(10000) }),
                  zeroControlSyncPreview({ canConfirm: true, name: 'z', expiresAt: clock.isoAfter(15 * 60 * 1000) }),
                ];
                mExp = await mountDetail();
                sb.click(syncButton());
                await sb.turns();
                assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f⑥: 到期前可确认');
                assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑥: 到期前显示确认后按上表更新');
                assert.equal(clock.pendingCount(), 1, '⑩f⑥: 到期前挂接到期定时器');
                // 到点触发定时器自动刷新为过期态
                clock.advance(5001);
                await sb.turns();
                assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑥: 写票到期后隐藏“确认后按上表更新”');
                const expiredConfirm = inModal(syncTitle, '确认更新工序');
                assert.equal(expiredConfirm.disabled, true, '⑩f⑥: 写票到期后禁用确认按钮');
                assert.equal(expiredConfirm.attributes['data-reason'], '当前预检已过期，请点「重新预检」重新核对。', '⑩f⑥: 到期禁用原因指向重新预检');
                sb.click(expiredConfirm);
                await sb.turns();
                sameJson(confirmedPreviews, [], '⑩f⑥: 到期后点确认发出 0 条');
                // 点击「重新预检」拿到新票 y（expiresAt = 初始 + 10000，距当前 now=初始+5001 尚余 4999ms）
                const repreviewAfterExpiry = inModal(syncTitle, '重新预检');
                assert(repreviewAfterExpiry && !repreviewAfterExpiry.disabled, '⑩f⑥: 写票到期后提供可点击的「重新预检」');
                sb.click(repreviewAfterExpiry);
                await sb.turns();
                assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑥: 重新预检拿新票后恢复显示确认后按上表更新');
                assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f⑥: 重新预检后恢复可确认');
                assert.equal(clock.pendingCount(), 1, '⑩f⑥: 新票重新挂接到期定时器');
                // 定时器尚未触发但 Date.now() 已跨过 expires_at：点击确认由 checkExpired() 实时拦截并刷新过期态
                clock.advance(5000, { fire: false });
                assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f⑥: 定时器未触发前按钮尚未重绘');
                sb.click(inModal(syncTitle, '确认更新工序'));
                await sb.turns();
                sameJson(confirmedPreviews, [], '⑩f⑥: 定时器未触发时 checkExpired() 实时拦截首次确认');
                assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑥: 实时拦截后隐藏“确认后按上表更新”');
                assert.equal(inModal(syncTitle, '确认更新工序').disabled, true, '⑩f⑥: 实时拦截后禁用确认按钮');
                assert.equal(inModal(syncTitle, '确认更新工序').attributes['data-reason'], '当前预检已过期，请点「重新预检」重新核对。', '⑩f⑥: 实时拦截后禁用原因指向重新预检');
                assert.equal(clock.pendingCount(), 0, '⑩f⑥: 实时拦截重渲染后清理过期定时器');
                // 再次点击「重新预检」拿到新票 z 并成功确认
                const repreviewAfterCheck = inModal(syncTitle, '重新预检');
                assert(repreviewAfterCheck && !repreviewAfterCheck.disabled, '⑩f⑥: 实时拦截后提供可点击的「重新预检」');
                sb.click(repreviewAfterCheck);
                await sb.turns();
                assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑩f⑥: 再次重新预检拿新票后恢复显示确认后按上表更新');
                assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑩f⑥: 再次重新预检后恢复可确认');
                sb.click(inModal(syncTitle, '确认更新工序'));
                await sb.turns();
                sameJson(confirmedPreviews, [['sync_confirm', tok('z')]], '⑩f⑥: 恢复后确认提交新票');
              } finally {
                try { if (mExp) mExp.unmount(); } finally { clock.restore(); }
              }
            }
          }
        }
        // ⑪ 撤出窗与拆批确认窗的草稿走和编辑窗同一套离开保护；撤出确认被判写票过期（409）后，窗内提示关窗重开，
        //    重开时宿主先沿详情重读取到新写票再开窗，不拿旧票重交。
        {
          const inPlan = token => {
            const batch = mkBatch(token, 1, { materials: [] });
            batch.data.plan_membership = { state: 'in_plan', version: 3 };
            batch.data.write_context.capabilities['batch.withdraw'] = true;
            batch.data.write_context.blocked_reasons = batch.data.write_context.blocked_reasons.filter(row => row.action !== 'batch.withdraw');
            return batch;
          };
          const withdrawTitle = '从当前计划撤出 · B-1501', withdrawDraft = '撤出登记尚未完成，离开会放弃本次填写。';
          const operatorInput = () => modal(withdrawTitle).find(n => n.tagName === 'INPUT');
          const reasonInput = () => modal(withdrawTitle).find(n => n.tagName === 'TEXTAREA');
          const confirmWithdraw = () => inModal(withdrawTitle, '确认撤出');
          submits.length = 0; leavePrompts.length = 0; commandOutcomes = [];
          detailQueue = [inPlan(tok('1')), inPlan(tok('2'))];
          const m = await mountDetail();
          const readsAtOpen = detailReads;
          sb.click(btn('从当前计划撤出'));
          await sb.turns();
          assert(modal(withdrawTitle).textContent.includes('当前计划：在当前正式计划里（当前正式计划第 3 版）'), '⑪: 撤出窗显示当前计划');
          // (a) 只填了经办人：还不能确认，但已是草稿，取消时提醒。
          sb.change(operatorInput(), '张三');
          await sb.turns();
          assert.equal(confirmWithdraw().attributes['data-reason'], '请填写经办人和撤出原因。', '⑪a: 两项都填了才能确认');
          await close(withdrawTitle);
          sameJson(leavePrompts, [withdrawDraft], '⑪a: 只填一项关窗也提醒');
          // (b) 重开填两项确认，后端判写票过期：窗内保留填写、提示关窗重开，再点不发出。
          sb.click(btn('从当前计划撤出'));
          await sb.turns();
          assert.equal(detailReads, readsAtOpen, '⑪b: 写票仍可用时直接开窗，不重读');
          assert.equal(operatorInput().value, '', '⑪b: 重开是新的填写');
          sb.change(operatorInput(), '张三');
          sb.change(reasonInput(), '客户取消');
          await sb.turns();
          commandOutcomes = [Object.assign(new Error('批次资料已变化，请重新核对。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] })];
          sb.submitForm(modal(withdrawTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(row => [row.action, row.write_token]), [['withdraw', tok('1')]], '⑪b: 按详情写票提交');
          assert.equal(confirmWithdraw().attributes['data-reason'], '批次资料已变化，请关闭后重新打开撤出，会先读取最新资料。', '⑪b: 过期后提示关窗重开');
          assert.equal(operatorInput().value, '张三', '⑪b: 过期提示不清掉填写');
          sb.submitForm(modal(withdrawTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(submits.length, 1, '⑪b: 旧票不再提交');
          leavePrompts.length = 0;
          await close(withdrawTitle);
          sameJson(leavePrompts, [withdrawDraft], '⑪b: 有填写的过期窗关闭时提醒');
          // (c) 按提示重开：宿主先重读详情取到新写票再开窗，确认送新写票。
          sb.click(btn('从当前计划撤出'));
          await sb.turns();
          assert.equal(detailReads, readsAtOpen + 1, '⑪c: 写票被拒后重开先重读详情');
          assert(modal(withdrawTitle), '⑪c: 重读后打开撤出窗');
          assert.equal(confirmWithdraw().attributes['data-reason'], '请填写经办人和撤出原因。', '⑪c: 新写票可用，只差填写');
          sb.change(operatorInput(), '李四');
          sb.change(reasonInput(), '客户取消');
          await sb.turns();
          sb.submitForm(modal(withdrawTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          sameJson(submits.map(row => [row.action, row.write_token]), [['withdraw', tok('1')], ['withdraw', tok('2')]], '⑪c: 确认送重读得到的新写票');
          m.unmount();
        }
        {
          // (d) 详情拆批：填了数量就是确认窗草稿，取消时提醒；没填就直接关。
          leavePrompts.length = 0;
          detailQueue = [mkBatch(tok('1'), 1, { materials: [] })];
          const m = await mountDetail();
          const splitTitle = '拆批';
          sb.click(btn('拆批'));
          await sb.turns();
          await close(splitTitle);
          sameJson(leavePrompts, [], '⑪d: 没填数量直接关');
          sb.click(btn('拆批'));
          await sb.turns();
          sb.change(modal(splitTitle).find(n => n.tagName === 'INPUT'), '3');
          await sb.turns();
          await close(splitTitle);
          sameJson(leavePrompts, ['批次变更确认尚未完成，离开会放弃本次填写和确认。'], '⑪d: 填了数量关窗提醒');
          m.unmount();
        }
        // ⑫ Batch 3 R4 收口回归：
        // (a) BatchMaterialEditor 既有行未改 arrivals 仅改需求量时提交体不含 arrivals；修改 arrivals 后才提交 arrivals；
        //     201 笔归并存量行在草稿里删 1 笔到 200 笔时「新增一次到料」可用，补回第 201 笔后重新禁用。
        {
          submits.length = 0; submitInputs.length = 0; commandOutcomes = [];
          const matWithArrivals = {
            row_key: 'rk-arr', material_ref: matA, business_code: 'MA', label: '钢材A', unit: 'kg',
            required_quantity: 10, available_quantity: 2, operation_ref: null, review_required: false,
            arrivals: [{ arrival_date: '2026-10-20', quantity: 3 }], issues: [],
          };
          const b1 = mkBatch(tok('1'), 1, { materials: [matWithArrivals] });
          const b2 = mkBatch(tok('2'), 1, { materials: [{ ...matWithArrivals, required_quantity: 12 }] });
          detailQueue = [b1, b2, b2];
          const m = await mountDetail();
          await openMaterials();
          const reqInput = () => modal(matTitle).find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'MA需求量');
          sb.change(reqInput(), '12');
          sb.submitForm(modal(matTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert(!modal(matTitle), '⑫a: 首次保存并双路刷新后已关窗');
          assert(btn('维护物料需求') && !btn('维护物料需求').disabled, '⑫a: 首次关窗后详情操作按钮已恢复');
          assert.equal(submitInputs.length, 1, '⑫a: 仅改需求量保存成功');
          assert.equal(submitInputs[0].rows[0].required_quantity, 12);
          assert.equal(Object.prototype.hasOwnProperty.call(submitInputs[0].rows[0], 'arrivals'), false, '⑫a: 既有行未改 arrivals 提交体不含 arrivals 键');
          await openMaterials();
          const arrQtyInput = () => modal(matTitle).find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'MA第1次到料数量');
          sb.change(arrQtyInput(), '4');
          sb.submitForm(modal(matTitle).find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert(!modal(matTitle), '⑫a: 二次保存并双路刷新后已关窗');
          assert(btn('维护物料需求') && !btn('维护物料需求').disabled, '⑫a: 二次关窗后详情操作按钮已恢复');
          assert.equal(submitInputs.length, 2, '⑫a: 修改到料数量保存成功');
          sameJson(submitInputs[1].rows[0].arrivals, [{ arrival_date: '2026-10-20', quantity: 4 }], '⑫a: 修改 arrivals 后提交最新 arrivals');
          m.unmount();

          const matOver200 = {
            row_key: 'rk-201', material_ref: matA, business_code: 'MA', label: '钢材A', unit: 'kg',
            required_quantity: 201, available_quantity: 0, operation_ref: null, review_required: false,
            arrivals: Array.from({ length: 201 }, () => ({ arrival_date: '2026-10-20', quantity: 1 })), issues: [],
          };
          detailQueue = [mkBatch(tok('3'), 1, { materials: [matOver200] })];
          const m201 = await mountDetail();
          await openMaterials();
          assert.equal(inModal(matTitle, '新增一次到料').disabled, true, '⑫a: 201 笔存量行达到存量上限时禁用新增一次到料');
          sb.click(inModal(matTitle, '移除到料'));
          await sb.turns();
          assert.equal(inModal(matTitle, '新增一次到料').disabled, false, '⑫a: 201 笔存量行删 1 笔到 200 笔时允许补回第 201 笔');
          sb.click(inModal(matTitle, '新增一次到料'));
          await sb.turns();
          assert.equal(inModal(matTitle, '新增一次到料').disabled, true, '⑫a: 补回第 201 笔后再次禁用新增一次到料');
          m201.unmount();
        }
        // (b) 同步窗 done（刷新失败 503 留窗）与 command.unconfirmed 下隐藏“确认后按上表更新”和“请点「重新预检」重新核对”/重检按钮；
        //     详情 404 退役（subjectRetired=true）后同步窗与详情拆批窗禁用重检与首次确认。
        {
          const syncTitle = '确认更新批次工序', splitTitle = '拆批';
          const syncButton = () => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '预检工序更新');
          const serviceDown = () => Object.assign(new Error('服务暂时不可用，请稍后重试。'), { code: 'service_unavailable', status: 503, confirmedUncommitted: false });
          const staleWrite = () => Object.assign(new Error('批次资料已变化，请重新核对。'), { code: 'stale_write', status: 409, confirmedUncommitted: true });
          const timeout = () => Object.assign(new Error('确认超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
          const mkSyncRes = (name, expiresAt) => ({
            meta: { source: 'production' }, warnings: [], data: {
              operation: 'batch.sync_confirm', entity_ref: bRef, business_code: 'B-1501', preview_ref: tok(name),
              choice_counts: { total: 0, pending: 0 }, disposition_counts: { kept: 1, replaced: 0, added: 0, removed: 0 },
              changes: [], external_groups: { before: [], after: [] }, materials: [], material_targets: [],
              problems: [], warnings: [], can_confirm: true, expires_at: expiresAt,
              write_context: { write_token: tok(name), expires_at: expiresAt, capabilities: { 'batch.sync_confirm': true }, blocked_reasons: [] },
            },
          });
          const mkSplitRes = (name, count) => ({
            meta: { source: 'production' }, warnings: [], data: {
              entity_ref: bRef, operation: 'batch.split_confirm', preview_ref: tok(name), source_code: 'B-1501', child_code: 'B-1501-1', child_tier: 'sub',
              has_materials: false, original_quantity: 10, quantity: count, remaining_quantity: 10 - count, startable_quantity: null, maximum_quantity: 9,
              as_of_date: '2026-10-10', materials: [], warnings: [], can_confirm: true, expires_at: new Date(sb.ctx.Date.now() + 15 * 60 * 1000).toISOString(),
              write_context: { write_token: tok(name), expires_at: new Date(sb.ctx.Date.now() + 15 * 60 * 1000).toISOString(), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
            },
          });
          const clock = installFakeClock(sb.ctx);
          let m = null;
          try {
            // ① done + 刷新保存结果 503 留窗（即使写票随后到期也不出现重检或确认后更新提示）；
            //    另一窗删除批次后点「刷新保存结果」：详情先收到 404 才发列表查询，
            //    等待列表刷新完成前保持弹窗且未弹保存提示；列表完成后自动关窗回列表、保留保存提示，
            //    已删批次不在渲染行与 selected 中，且「全选当前筛选」使用删除后的新 snapshot_ref。
            submits.length = 0; confirmedPreviews.length = 0; selectionCalls.length = 0; commandOutcomes = [];
            const otherRef = ref(1699);
            const rowB = { ref: bRef, business_code: 'B-1501', write_context: { capabilities: {}, blocked_reasons: [] } };
            const rowOther = { ref: otherRef, business_code: 'B-1699', write_context: { capabilities: {}, blocked_reasons: [] } };
            const selectedSeed = [bRef, otherRef];
            const listScope = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
            listSnapshot = tok('l');
            liveListRows = [rowB, rowOther];
            detailSnapshot = tok('a');
            detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') }), serviceDown(), retireDetail];
            previewQueue = [mkSyncRes('p', clock.isoAfter(5000))];
            m = sb.mount(R.createElement(BatchWorkspace, {
              initialContext: { read_view: { scope: listScope, selected_refs: selectedSeed, entity_ref: bRef } },
              onNav: null,
            }));
            await sb.turns();
            sb.click(syncButton());
            await sb.turns();
            assert(modal(syncTitle).textContent.includes('确认后按上表更新'), '⑫b①: 确认前显示确认后按上表更新');
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            assert(modal(syncTitle), '⑫b①: 刷新保存结果 503 后窗口留在 done 态');
            assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑫b①: done 留窗隐藏确认后按上表更新');
            assert(!modal(syncTitle).textContent.includes('请点「重新预检」重新核对'), '⑫b①: done 留窗隐藏重新预检提示');
            assert(!inModal(syncTitle, '重新预检'), '⑫b①: done 留窗隐藏重新预检按钮');
            clock.advance(5001);
            await sb.turns();
            assert(!modal(syncTitle).textContent.includes('请点「重新预检」重新核对'), '⑫b①: done 留窗跨过期后仍不显示重新预检提示');
            assert(!inModal(syncTitle, '重新预检'), '⑫b①: done 留窗跨过期后仍不显示重新预检按钮');
            let releaseList = null;
            listPageWait = new Promise(resolve => { releaseList = resolve; });
            const listCountBeforeRetry = listPageCalls.length, detailReadsBeforeRetry = detailReads;
            sb.click(inModal(syncTitle, '刷新保存结果'));
            await sb.turns();
            assert.equal(detailReads, detailReadsBeforeRetry + 1, '⑫b①: 刷新保存结果重读一次详情并收到 404');
            assert.equal(listPageCalls.length, listCountBeforeRetry + 1, '⑫b①: 详情 404 结算后发出一次列表查询');
            assert(modal(syncTitle), '⑫b①: 放行列表前弹窗保持打开');
            assert(!sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b①: 放行列表前尚未显示保存提示');
            releaseList();
            await sb.turns();
            assert(!modal(syncTitle), '⑫b①: 详情 404 且列表刷新完成后自动关窗');
            assert(!btn('返回列表'), '⑫b①: 详情 404 退役收尾自动退出详情回列表');
            assert(sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b①: 自动关窗回列表后保留保存提示');
            assert.equal(listPageCalls.length, listCountBeforeRetry + 1, '⑫b①: 仅刷一次列表不被 404 退役中止');
            assert.equal(detailReads, detailReadsBeforeRetry + 1, '⑫b①: 不对已删批次死刷 404 详情');
            const tableNode = sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes);
            assert.equal(tableNode.attributes['data-list-rows'], 'B-1699', '⑫b①: 回列表后已删批次不在渲染行中');
            assert.equal(tableNode.attributes['data-selected-refs'], otherRef, '⑫b①: 404 后未删的 otherRef 保留在 selected 中且已删批次已移出');
            sb.click(btn('清除选择'));
            await sb.turns();
            assert.equal(sb.document.find(n => n.attributes && 'data-selected-refs' in n.attributes).attributes['data-selected-refs'], '', '⑫b①: 清除选择后勾选清空');
            sb.click(btn('全选当前筛选'));
            await sb.turns();
            sameJson(selectionCalls, [tok('z')], '⑫b①: 全选当前筛选使用删除后的新 snapshot_ref');
            assert.equal(sb.document.find(n => n.attributes && 'data-selected-refs' in n.attributes).attributes['data-selected-refs'], otherRef, '⑫b①: 新票全选重新选回 otherRef 且不含已删批次');
            m.unmount(); m = null;

            // 补验⑥：详情 404 → 列表 503 → 点「刷新保存结果」成功（只新增列表读取、对已删详情零追加读取）
            submits.length = 0;
            listSnapshot = tok('l');
            liveListRows = [rowB, rowOther];
            detailSnapshot = tok('a');
            detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') }), retireDetail];
            previewQueue = [mkSyncRes('p', clock.isoAfter(15 * 60 * 1000))];
            m = sb.mount(R.createElement(BatchWorkspace, {
              initialContext: { read_view: { scope: listScope, selected_refs: selectedSeed, entity_ref: bRef } },
              onNav: null,
            }));
            await sb.turns();
            sb.click(syncButton());
            await sb.turns();
            listPageQueue = [serviceDown()];
            const detailReadsBefore404 = detailReads, listReadsBefore404 = listReads.length;
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            assert.equal(submits.length, 1, '⑫b①-404+503: 命令仅提交 1 次');
            assert.equal(detailReads, detailReadsBefore404 + 1, '⑫b①-404+503: 详情重读 1 次并收到 404');
            sameJson(listReads.slice(listReadsBefore404), [[1, undefined]], '⑫b①-404+503: 详情 404 后发 1 次无旧票第 1 页列表请求并遇 503');
            assert(modal(syncTitle) && inModal(syncTitle, '刷新保存结果'), '⑫b①-404+503: 列表 503 留在 done 窗');
            assert(!sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b①-404+503: 列表失败尚未弹保存提示');
            const detailReadsBeforeListRetry = detailReads, listReadsBeforeListRetry = listReads.length;
            sb.click(inModal(syncTitle, '刷新保存结果'));
            await sb.turns();
            assert.equal(detailReads, detailReadsBeforeListRetry, '⑫b①-404+503: 点刷新保存结果对已删详情零追加读取');
            sameJson(listReads.slice(listReadsBeforeListRetry), [[1, undefined]], '⑫b①-404+503: 点刷新保存结果只新增 1 次无旧票第 1 页列表读取');
            assert(!modal(syncTitle), '⑫b①-404+503: 列表恢复成功后自动关窗');
            assert(!btn('返回列表'), '⑫b①-404+503: 自动退出已删详情回列表');
            assert(sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b①-404+503: 自动关窗后显示保存提示');
            assert.equal(sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes).attributes['data-list-rows'], 'B-1699', '⑫b①-404+503: 回列表后仅保留未删行');
            assert.equal(sb.document.find(n => n.attributes && 'data-selected-refs' in n.attributes).attributes['data-selected-refs'], otherRef, '⑫b①-404+503: 未删批次保留在勾选');
            assert.equal(submits.length, 1, '⑫b①-404+503: 全程命令仅提交 1 次');
            m.unmount(); m = null;

            // ③④ 列表 503 后手动关窗补刷并补交保存提示：（a）直接关窗；（b）点「刷新保存结果」遇详情 503 后再关窗
            const rowNew = { ref: ref(1698), business_code: 'B-NEW', write_context: { capabilities: {}, blocked_reasons: [] } };
            for (const [tag, retryDetail503] of [['③直接关窗', false], ['④重试详情503后关窗', true]]) {
              submits.length = 0;
              listSnapshot = tok('l');
              liveListRows = [rowB];
              detailSnapshot = tok('a');
              detailQueue = [
                mkBatch(tok('1'), 1, { snapshot: tok('a') }),
                () => {
                  liveListRows = [rowB, rowNew];
                  listSnapshot = tok('y');
                  return mkBatch(tok('2'), 1, { snapshot: tok('b') });
                },
                ...(retryDetail503 ? [serviceDown()] : []),
              ];
              previewQueue = [mkSyncRes('p', clock.isoAfter(15 * 60 * 1000))];
              m = sb.mount(R.createElement(BatchWorkspace, {
                initialContext: { read_view: { scope: listScope, selected_refs: [], entity_ref: bRef } },
                onNav: null,
              }));
              await sb.turns();
              sb.click(syncButton());
              await sb.turns();
              listPageQueue = [serviceDown()];
              const listReadsBeforeSave = listReads.length;
              sb.click(inModal(syncTitle, '确认更新工序'));
              await sb.turns();
              assert.equal(submits.length, 1, '⑫b' + tag + ': 命令仅提交 1 次');
              assert(modal(syncTitle) && inModal(syncTitle, '刷新保存结果'), '⑫b' + tag + ': 详情 200 列表 503 留窗');
              sameJson(listReads.slice(listReadsBeforeSave), [[1, undefined]], '⑫b' + tag + ': 保存后已发 1 次无旧票第 1 页列表请求');
              if (retryDetail503) {
                const readsBeforeRetry = detailRefs.length;
                sb.click(inModal(syncTitle, '刷新保存结果'));
                await sb.turns();
                sameJson(detailRefs.slice(readsBeforeRetry), [bRef], '⑫b' + tag + ': 点击刷新保存结果对原批次重读一次详情');
                assert(modal(syncTitle) && inModal(syncTitle, '刷新保存结果'), '⑫b' + tag + ': 重试遇详情 503 继续留窗');
                sameJson(listReads.slice(listReadsBeforeSave), [[1, undefined]], '⑫b' + tag + ': 详情 503 时不重发列表请求');
              }
              assert(!sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b' + tag + ': 读回失败留窗时尚未给保存提示');
              await close(syncTitle);
              assert(btn('返回列表'), '⑫b' + tag + ': 有效批次手动关窗后留在详情页');
              assert(sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b' + tag + ': 读回失败后手动关窗补交这张回执的保存提示');
              sameJson(listReads.slice(listReadsBeforeSave), [[1, undefined], [1, undefined]], '⑫b' + tag + ': 关窗补发 1 次无旧票第 1 页列表请求');
              sb.click(btn('返回列表'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes).attributes['data-list-rows'], 'B-1501,B-NEW', '⑫b' + tag + ': 返回列表后新行可见');
              assert.equal(submits.length, 1, '⑫b' + tag + ': 全程命令仅提交 1 次');
              m.unmount(); m = null;
            }

            // ⑤ 详情 200、列表在途时（写后读进行中）锁住全部关闭入口：点关闭不生效、弹窗留着、不补发请求；
            //    放行原列表后自动关窗并显示保存提示，请求总数始终为 1，新行可见
            submits.length = 0;
            listSnapshot = tok('l');
            liveListRows = [rowB];
            detailSnapshot = tok('a');
            detailQueue = [
              mkBatch(tok('1'), 1, { snapshot: tok('a') }),
              () => {
                liveListRows = [rowB, rowNew];
                listSnapshot = tok('y');
                return mkBatch(tok('2'), 1, { snapshot: tok('b') });
              },
            ];
            previewQueue = [mkSyncRes('p', clock.isoAfter(15 * 60 * 1000))];
            m = sb.mount(R.createElement(BatchWorkspace, {
              initialContext: { read_view: { scope: listScope, selected_refs: [], entity_ref: bRef } },
              onNav: null,
            }));
            await sb.turns();
            sb.click(syncButton());
            await sb.turns();
            let releaseInFlightList = null;
            listPageWait = new Promise(resolve => { releaseInFlightList = resolve; });
            const listReadsBeforeInFlight = listReads.length;
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            assert.equal(submits.length, 1, '⑫b⑤: 命令仅提交 1 次');
            assert(modal(syncTitle), '⑫b⑤: 列表在途时弹窗保持打开');
            sameJson(listReads.slice(listReadsBeforeInFlight), [[1, undefined]], '⑫b⑤: 详情 200 后发出 1 次无旧票第 1 页列表请求');
            assert.equal(modal(syncTitle).attributes['data-locked'], 'true', '⑫b⑤: 写后读进行中弹窗锁住关闭');
            assert.equal(inModal(syncTitle, '关闭').disabled, true, '⑫b⑤: 写后读进行中关闭按钮禁用');
            sb.click(inModal(syncTitle, '关闭'));
            await sb.turns();
            assert(modal(syncTitle), '⑫b⑤: 写后读进行中点关闭不生效，弹窗留着');
            sameJson(listReads.slice(listReadsBeforeInFlight), [[1, undefined]], '⑫b⑤: 列表在途点关闭不补发新请求');
            assert(!sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b⑤: 列表读回之前不给保存提示');
            releaseInFlightList();
            await sb.turns();
            sameJson(listReads.slice(listReadsBeforeInFlight), [[1, undefined]], '⑫b⑤: 放行原列表后请求总数仍仅 1 次');
            assert(!modal(syncTitle), '⑫b⑤: 列表读回后自动关窗');
            assert(btn('返回列表'), '⑫b⑤: 自动关窗后留在详情页');
            assert(sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true'), '⑫b⑤: 列表读回后显示保存提示');
            sb.click(btn('返回列表'));
            await sb.turns();
            assert.equal(sb.document.find(n => n.attributes && 'data-list-rows' in n.attributes).attributes['data-list-rows'], 'B-1501,B-NEW', '⑫b⑤: 原回包新行正常可见');
            assert.equal(submits.length, 1, '⑫b⑤: 全程命令仅提交 1 次');
            m.unmount(); m = null;
            liveListRows = null;
            listSnapshot = tok('l');

            // ② command.unconfirmed 下隐藏确认后更新与重新预检提示，跨过期后仍按原键重放
            submits.length = 0; confirmedPreviews.length = 0; commandOutcomes = [timeout(), { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} }];
            detailSnapshot = tok('a');
            detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') })];
            previewQueue = [mkSyncRes('q', clock.isoAfter(5000))];
            m = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            assert(!modal(syncTitle).textContent.includes('确认后按上表更新'), '⑫b②: unconfirmed 隐藏确认后按上表更新');
            assert(!modal(syncTitle).textContent.includes('请点「重新预检」重新核对'), '⑫b②: unconfirmed 隐藏重新预检提示');
            assert(!inModal(syncTitle, '重新预检'), '⑫b②: unconfirmed 隐藏重新预检按钮');
            assert.equal(inModal(syncTitle, '确认更新工序').disabled, false, '⑫b②: unconfirmed 保持重放按钮可用');
            clock.advance(5001);
            await sb.turns();
            assert(!modal(syncTitle).textContent.includes('请点「重新预检」重新核对'), '⑫b②: unconfirmed 写票到期后仍不显示重新预检提示');
            assert(!inModal(syncTitle, '重新预检'), '⑫b②: unconfirmed 写票到期后仍不显示重新预检按钮');
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns(3);
            assert.equal(submits.length, 2, '⑫b②: unconfirmed 写票到期后照常按原键重放');
            assert.equal(submits[1].request_key, submits[0].request_key, '⑫b②: 重放沿用原请求键');
            m.unmount(); m = null;

            // ③ 同步窗 409 后点「重新预检」重读详情遇 404（subjectRetired=true）：禁用首次确认、隐藏重检并无提醒关窗退回列表
            submits.length = 0; previewCalls.length = 0; leavePrompts.length = 0; commandOutcomes = [staleWrite()];
            detailSnapshot = tok('a');
            detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') }), retireDetail];
            previewQueue = [mkSyncRes('r', clock.isoAfter(15 * 60 * 1000))];
            m = await mountDetail();
            sb.click(syncButton());
            await sb.turns();
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            sb.click(inModal(syncTitle, '重新预检'));
            await sb.turns();
            assert.equal(inModal(syncTitle, '确认更新工序').disabled, true, '⑫b③: 404 退役后同步窗禁用首次确认');
            assert.equal(inModal(syncTitle, '确认更新工序').attributes['data-reason'], '该批次已不存在，请关闭后返回批次列表。');
            assert(!inModal(syncTitle, '重新预检'), '⑫b③: 404 退役后同步窗隐藏重新预检按钮');
            assert(!modal(syncTitle).textContent.includes('请点「重新预检」重新核对'), '⑫b③: 404 退役后同步窗隐藏重新预检提示');
            assert(inModal(syncTitle, '关闭'), '⑫b③: 404 退役后取消按钮改为关闭');
            await close(syncTitle);
            assert(!btn('返回列表'), '⑫b③: 退役同步窗关闭后退出详情回列表');
            sameJson(leavePrompts, [], '⑫b③: 退役同步窗无未决提交时关闭不弹离开提醒');
            m.unmount(); m = null;
            liveListRows = null;
            listSnapshot = tok('l');

            // ④ 详情拆批窗 409 后点「预检可开工数量」重读详情遇 404（subjectRetired=true）：禁用输入、预检按钮与首次确认
            leavePrompts.length = 0; commandOutcomes = [staleWrite()];
            detailSnapshot = tok('a');
            detailQueue = [mkBatch(tok('1'), 1, { snapshot: tok('a') }), retireDetail];
            previewQueue = [mkSplitRes('s', 4)];
            m = await mountDetail();
            sb.click(btn('拆批'));
            await sb.turns();
            sb.change(modal(splitTitle).find(n => n.tagName === 'INPUT'), '4');
            sb.click(inModal(splitTitle, '预检可开工数量'));
            await sb.turns();
            sb.click(inModal(splitTitle, '确认拆批'));
            await sb.turns();
            sb.click(inModal(splitTitle, '预检可开工数量'));
            await sb.turns();
            assert.equal(modal(splitTitle).find(n => n.tagName === 'INPUT').disabled, true, '⑫b④: 404 退役后拆批数量框禁用');
            assert.equal(inModal(splitTitle, '预检可开工数量').disabled, true, '⑫b④: 404 退役后禁用预检可开工数量');
            assert.equal(inModal(splitTitle, '确认拆批').disabled, true, '⑫b④: 404 退役后禁用首次确认拆批');
            assert.equal(inModal(splitTitle, '确认拆批').attributes['data-reason'], '该批次已不存在，请关闭后返回批次列表。');
            await close(splitTitle);
            assert(!btn('返回列表'), '⑫b④: 退役拆批窗关闭后退出详情回列表');
            sameJson(leavePrompts, [], '⑫b④: 退役拆批窗关闭不弹离开提醒');
            m.unmount(); m = null;
          } finally {
            liveListRows = null;
            listSnapshot = tok('l');
            try { if (m) m.unmount(); } finally { clock.restore(); }
          }
        }
        // (c) useWriteExpiry 渲染与 useEffect 之间跨期单次补刷（不死循环）
        //     + BatchFiles 接入共享 useWriteExpiry 在重绘前跨期点击「确认导入」由 checkExpired() 实时拦截（0 次请求）。
        {
          const sbW = createSandbox({});
          const RW = sbW.ctx.React;
          const importSubmits = [];
          let nextFileExpiry = null;
          sbW.ctx.__wbStubs = {
            'BatchAPI.js': {
              importPreview: async () => ({
                data: {
                  preview_ref: tok('f'), can_confirm: true, count: 1, rows: [], deleted: [], warnings: [],
                  expires_at: nextFileExpiry,
                  write_context: { write_token: tok('w'), expires_at: nextFileExpiry, capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] },
                },
              }),
            },
            'BatchControls.jsx': { display: String, rawDateEntry: () => null, rawDateEntries: () => null },
            'ResourceControls.jsx': controlsStub(RW),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-r4', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, hours: String, date: String },
            'WorkbenchTerms.js': { download_started: String, operation_sources: {}, execution_states: {}, batch_priorities: {}, ready_statuses: {}, batch_statuses: {} },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getModW = sbW.load(['shared/contract/kit.js', 'shared/ui/file-input.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/write-basis.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchContract.js', 'BatchPreviewBodies.jsx', 'BatchFiles.jsx']);
          const { useWriteExpiry } = getModW('shared/session/write-basis.js');
          const { BatchFiles } = getModW('BatchFiles.jsx');
          const { useSnapshotTicket } = getModW('shared/session/query.js');
          const clock = installFakeClock(sbW.ctx);
          let mProbe = null, mFiles = null;
          try {
            // ① 渲染与 useEffect 之间时钟跨过 expires_at：自动单次补刷禁用且绝不死循环
            let probeRenders = 0;
            const probeExpiry = clock.isoAfter(5000);
            function ExpiryProbe() {
              probeRenders += 1;
              const { expired } = useWriteExpiry(probeExpiry);
              if (probeRenders === 1) clock.advance(5000, { fire: false });
              return RW.createElement('button', { type: 'button', disabled: expired }, expired ? '已过期' : '有效');
            }
            mProbe = sbW.mount(RW.createElement(ExpiryProbe));
            await sbW.turns();
            assert.equal(probeRenders, 2, '⑫c①: 渲染与 useEffect 间跨期仅补刷 1 次（不死循环）');
            assert.equal(sbW.document.find(n => n.tagName === 'BUTTON').disabled, true, '⑫c①: 补刷后按钮立即可见为禁用态');
            assert.equal(clock.pendingCount(), 0, '⑫c①: 补刷后不残留定时器');
            mProbe.unmount(); mProbe = null;

            // ② BatchFiles 重绘前跨过 expires_at 点击「确认导入」被 checkExpired() 实时拦截（0 次请求）
            nextFileExpiry = clock.isoAfter(5000);
            const fileCmd = commandStub({
              phase: 'idle', busy: false, refreshing: false, revoked: false, unconfirmed: false,
              isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {},
              runRefresh: fn => fn(), clearRejection() {},
              submit: async (...args) => { importSubmits.push(args); }, replay: async () => {},
            });
            function FilesHost() {
              const ticket = useSnapshotTicket(tok('s'), async () => tok('s'));
              return RW.createElement(BatchFiles, { mode: 'import', scope: {}, selected: [], ticket, command: fileCmd, onClose() {}, onCommitted() {} });
            }
            mFiles = sbW.mount(RW.createElement(FilesHost));
            await sbW.turns();
            const fileInput = sbW.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sbW.ctx.ReactDOM.flushSync(() => sbW.handlers(fileInput).onChange({ target: { files: [{ name: 'b.xlsx', size: 128 }], value: 'b.xlsx' } }));
            await sbW.turns();
            sbW.click(sbW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sbW.turns(3);
            const confirmBtn = () => sbW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认导入');
            assert.equal(confirmBtn().disabled, false, '⑫c②: 到期前确认导入可用');
            assert.equal(clock.pendingCount(), 1, '⑫c②: 共享 useWriteExpiry 已挂接到期定时器');
            clock.advance(5000, { fire: false });
            assert.equal(confirmBtn().disabled, false, '⑫c②: 定时器未触发前按钮尚未重绘');
            sbW.click(confirmBtn());
            await sbW.turns();
            sameJson(importSubmits, [], '⑫c②: 重绘前跨期点击确认导入被 checkExpired() 实时拦截（0 次请求）');
            assert.equal(confirmBtn().disabled, true, '⑫c②: 实时拦截后立即刷新为过期禁用态');
            assert.equal(confirmBtn().attributes['data-reason'], '当前预检已过期，请重新预检后再确认。');
            assert.equal(clock.pendingCount(), 0, '⑫c②: 实时拦截重渲染后清理过期定时器');
            mFiles.unmount(); mFiles = null;
          } finally {
            try { if (mProbe) mProbe.unmount(); if (mFiles) mFiles.unmount(); } finally { clock.restore(); }
          }
        }
        unsubscribe();
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_d1_dashboard_trial_and_adoption_write_basis_survive_close_reopen():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 域 D 回归：真实会话 + 真实宿主/弹窗组件，只把网络层 API 换成可编排应答。
        // 值班台条目读取归 DashboardWorkspace 按条目持有：窗内重读向它发布、失败与拒绝也记在它那里，关窗重开不丢；
        // 试调草稿与新增预检各有依据，被拒票互不覆盖；候选、试调与定额校准采用预检经发布门，普通重检失败保留上次预检与勾选。
        const btnIn = (sb, text, scope) => (scope || sb.document).find(n => n.tagName === 'BUTTON' && n.textContent === text);
        // ① ② ③ 值班台
        {
          const X = ref(1401), T1 = tok('a'), T2 = tok('b');
          const batchA = ref(1402), batchB = ref(1403);
          const mkItem = (token, status = 'new') => ({
            item_ref: X, subject: '交期风险', category: 'delivery', risk: { message: '可能超期' },
            handling: { status, owner: '张三', deadline: '2026-10-20', action: '跟进', remark: '说明', completed_at: '', completion_evidence: '', evidence_reference_text: '', evidence_ref: null, history_count: 0 },
            allowed_transitions: ['new', 'following'], navigation: [], source: { batch_ref: null },
            transition_rules: status === 'closed'
              ? { reopen: { required_fields: ['reason'] }, transitions: {} }
              : { reopen: null, transitions: { new: { backward: status !== 'new', required_fields: status !== 'new' ? ['remark'] : [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
            write_context: { write_token: token, capabilities: { transition: true, reopen: true } },
          });
          const itemRes = item => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { item } });
          const historyRes = (item, page) => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { item, history: { items: [], page: { number: page, size: 20, total: 30, pages: 2 } } } });
          const stale = () => Object.assign(new Error('这条记录状态已变化。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
          function dashboard() {
            const env = { inScope: true, detailQueue: [], detailCalls: [], commands: [], nextCommand: null,
              historyToken: T1, historyFailures: [], historyReads: [], listSnap: tok('s'), listHold: null, unlocks: 0, snapshot: null, analysis: null };
            const sb = createSandbox({});
            const R = sb.ctx.React;
            let keySeq = 0;
            sb.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
              'DashboardContract.js': {
                categories: { all: '全部风险', delivery: '交期风险' },
                statuses: { new: '待分析', following: '跟进中', awaiting_verification: '待验证', closed: '已关闭' },
                states: {}, fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
                labels: { status: '处置状态', owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明', evidence_ref: '已核验附件编号' },
                equal: (a, b) => JSON.stringify(a) === JSON.stringify(b),
                check(ok, msg) { if (!ok) throw new Error(msg || 'check failed'); },
                scope: v => ({ category: 'all', status: 'all', query: '', sort: 'subject', direction: 'asc', page: 1, size: 20, source: 'production', ...v }),
                list: async (q, _signal, checkItemRef) => {
                  if (env.listHold) await env.listHold;
                  return {
                    meta: { source: 'production', snapshot_ref: env.listSnap },
                    data: {
                      as_of: '2026-10-12T10:00:00', plan: null, analysis: env.analysis, analysis_error: null,
                      categories: { delivery: {} }, items: [{ item_ref: X, subject: '交期风险', category: 'delivery' }],
                      page: { number: 1, size: 20, total: 1, pages: 1 },
                      checked_item: checkItemRef ? { item_ref: checkItemRef, in_scope: env.inScope } : null,
                      candidate_catalog: { state: 'unavailable', runs: [], issues: [] },
                    },
                  };
                },
                detail: async (_selected, q, historyPage) => {
                  env.detailCalls.push(historyPage === undefined ? 'detail' : 'history-' + historyPage);
                  if (historyPage !== undefined) {
                    env.historyReads.push({ page: historyPage, snap: q.snapshot_ref });
                    if (env.historyFailures.length) throw env.historyFailures.shift();
                    return sb.arrive(historyRes(mkItem(env.historyToken), historyPage));
                  }
                  const next = env.detailQueue.length ? env.detailQueue.shift() : itemRes(mkItem(T1));
                  if (next instanceof Error) throw next;
                  return sb.arrive(next);
                },
                command: async (intent, token) => {
                  env.commands.push({ action: intent.action, token });
                  if (env.nextCommand) throw env.nextCommand();
                  return { result: 'committed', receipt_ref: tok('r'), data: { handling: mkItem(token).handling } };
                },
              },
              'DashboardPanels.jsx': {
                Overview: () => null, Rail: () => null, CategoryState: () => null, Gaps: () => null, Filters: () => null,
                ExternalRegistration: () => null, ExternalHandlingState: () => null, Candidates: () => null, NavigationConfirmation: () => null,
                navigationTarget: () => '', Risk: () => null, Status: ({ handling }) => R.createElement('span', { 'data-handling-status': handling.status }), Facts: () => null, Evidence: () => null, value: v => v,
                List: ({ data, onSelect }) => R.createElement('div', null, data.items.map(row => R.createElement('button', { key: row.item_ref, type: 'button', onClick: () => onSelect(row.item_ref) }, '详情'))),
                Pager: ({ label, onPage }) => label === '历史' ? R.createElement('button', { type: 'button', onClick: () => onPage(2) }, '历史第 2 页') : null,
                Detail: ({ item, onHandle, onHistory }) => R.createElement('section', { 'data-detail-token': item.write_context.write_token },
                  R.createElement('button', { type: 'button', onClick: onHandle }, '登记处置'),
                  R.createElement('button', { type: 'button', onClick: onHistory }, '查看处置历史')),
              },
              'ResourceControls.jsx': controlsStub(R),
              'WorkbenchPageContext.jsx': { useSnapshot(value, ok) { env.snapshot = { value, ok }; }, usePageLocate: () => ({ unlockSidebar() { env.unlocks++; } }) },
              'WorkbenchCaption.jsx': { useCaption() {} },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
              'WorkbenchFormat.js': { dateTime: String },
              'WorkbenchTerms.js': { delivery_coverage: String, outcomes: { done: (a, b) => a + b } },
              'DashboardAnalysisPanels.jsx': { Workspace: ({ onSelect }) => R.createElement('div', null,
                R.createElement('button', { type: 'button', onClick: () => onSelect(batchA) }, '分析批次 A'),
                R.createElement('button', { type: 'button', onClick: () => onSelect(batchB) }, '分析批次 B')) },
              'DashboardCandidates.jsx': ({ onSelectBatch }) => R.createElement('button', { type: 'button', onClick: () => onSelectBatch(batchB) }, '对比批次 B'),
              'DashboardCandidateComparisonAPI.js': { context: v => v },
            };
            const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'DashboardSession.js', 'DashboardHandling.jsx', 'DashboardHistory.jsx', 'DashboardWorkspace.jsx']);
            const Guards = getMod('WorkbenchGuards.js').default;
            env.unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
            const { WorkbenchDashboardWorkspace } = getMod('DashboardWorkspace.jsx');
            env.m = sb.mount(R.createElement(WorkbenchDashboardWorkspace, { initialContext: {}, onNavigate() {} }));
            env.sb = sb;
            env.dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '登记条目处置');
            env.inDialog = text => btnIn(sb, text, env.dialog());
            env.click = async el => { sb.click(el); await sb.turns(); };
            env.detailToken = () => sb.document.find(n => n.attributes && 'data-detail-token' in n.attributes).attributes['data-detail-token'];
            env.submit = () => env.inDialog('提交处置');
            env.dispose = () => { env.unsubscribe(); env.m.unmount(); };
            return env;
          }

          // ① 窗内读到新条目但不采用就关窗：重开时直接取宿主持有者的最新条目，不再回到父页的旧详情。
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            assert.equal(d.detailToken(), T1);
            await d.click(btnIn(d.sb, '登记处置'));
            d.detailQueue.push(itemRes(mkItem(T2, 'following')));
            await d.click(d.inDialog('刷新最新条目'));
            assert(d.inDialog('采用最新条目并保留草稿'), '窗内读到新条目，等用户采用');
            await d.click(d.inDialog('关闭'));
            assert(!d.dialog(), '处置弹窗已关闭');
            assert.equal(d.detailToken(), T2, '窗内重读已发布给宿主：清单详情显示新条目');
            await d.click(btnIn(d.sb, '登记处置'));
            assert(!d.inDialog('采用最新条目并保留草稿'), '重开的弹窗直接以新条目为草稿依据');
            await d.click(d.submit());
            sameJson(d.commands, [{ action: 'transition', token: T2 }], '重开后用新条目的票提交，不再发旧票');
            d.dispose();
          }

          // ② 窗内刷新 500 或查到已出域后关窗：禁写状态记在宿主持有者，重开仍锁；拒绝之后成功读回才恢复。
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '登记处置'));
            d.detailQueue.push(Object.assign(new Error('值班台暂时读不出来。'), { status: 500, code: 'storage_failure' }));
            await d.click(d.inDialog('刷新最新条目'));
            await d.click(d.inDialog('关闭'));
            await d.click(btnIn(d.sb, '登记处置'));
            assert.equal(d.submit().attributes['data-reason'], '最新条目尚未刷新成功，请再次刷新或关闭窗口。', '刷新失败后关窗重开仍禁写');
            await d.click(d.submit());
            assert.equal(d.commands.length, 0, '刷新失败后关窗重开，直接提交发出 0 条命令');
            await d.click(d.inDialog('刷新最新条目'));
            await d.click(d.inDialog('采用最新条目并保留草稿'));
            assert.equal(d.submit().attributes['data-reason'], '', '再次刷新成功后恢复');
            await d.click(d.submit());
            sameJson(d.commands, [{ action: 'transition', token: T1 }]);
            d.dispose();
          }
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '登记处置'));
            d.inScope = false;
            await d.click(d.inDialog('刷新最新条目'));
            assert(d.dialog().textContent.includes('这条记录在最新列表中已消除或不在当前筛选范围'), '窗内查到已出域');
            await d.click(d.inDialog('关闭'));
            await d.click(btnIn(d.sb, '登记处置'));
            assert.notEqual(d.submit().attributes['data-reason'], '', '已出域后关窗重开仍禁写');
            await d.click(d.submit());
            assert.equal(d.commands.length, 0, '已出域后关窗重开，直接提交发出 0 条命令');
            d.dispose();
          }

          // ③ 普通详情 D 与历史第 2 页 H 带同一串票：用 H 提交被拒后回清单点“详情”复用拒绝前读到的 D，仍不能提交；
          // 只有拒绝之后真正到达的新读取才恢复。
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '查看处置历史'));
            await d.click(btnIn(d.sb, '历史第 2 页'));
            sameJson(d.detailCalls, ['detail', 'history-1', 'history-2']);
            await d.click(btnIn(d.sb, '登记处置'));
            d.nextCommand = stale;
            await d.click(d.submit());
            sameJson(d.commands, [{ action: 'transition', token: T1 }], '用历史第 2 页的条目提交');
            await d.click(d.inDialog('关闭'));
            d.nextCommand = null;
            await d.click(d.sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.role === 'tab' && n.textContent === '处置清单'));
            await d.click(btnIn(d.sb, '详情'));
            sameJson(d.detailCalls, ['detail', 'history-1', 'history-2'], '回到清单详情复用的是拒绝前读到的 D，没有重读');
            await d.click(btnIn(d.sb, '登记处置'));
            assert.equal(d.submit().attributes['data-reason'], '这条记录状态已变化，请点「刷新最新条目」核对，或请关闭后刷新列表重新打开。', '复用拒绝前的 D 不恢复提交资格');
            await d.click(d.submit());
            assert.equal(d.commands.length, 1, '复用 D 直接提交发出 0 条命令');
            await d.click(d.inDialog('刷新最新条目'));
            await d.click(d.inDialog('采用最新条目并保留草稿'));
            assert.equal(d.submit().attributes['data-reason'], '', '拒绝之后读回的同串票是新的依据');
            await d.click(d.submit());
            sameJson(d.commands.map(c => c.token), [T1, T1]);
            d.dispose();
          }

          // ③' 历史页的当前状态与处置按钮读宿主持有者的现值：打开待处置记录的历史，另一页已关闭这条记录，
          // 本窗在处置弹窗里刷新读到“已关闭”、不采用就关窗；历史查询没有重读，历史页也随即改为“重新打开处置”，点开就是重开操作。
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '查看处置历史'));
            const historyPage = () => d.sb.document.find(n => n.tagName === 'SECTION' && n.attributes['aria-label'] === '处置历史');
            const statusOf = () => historyPage().find(n => n.attributes && 'data-handling-status' in n.attributes).attributes['data-handling-status'];
            assert.equal(statusOf(), 'new', '历史页显示当前状态：待分析');
            await d.click(btnIn(d.sb, '登记处置', historyPage()));
            d.detailQueue.push(itemRes(mkItem(T2, 'closed')));
            await d.click(d.inDialog('刷新最新条目'));
            assert(d.inDialog('采用最新条目并保留草稿'), '窗内读到已关闭的条目');
            await d.click(d.inDialog('关闭'));
            assert(!d.dialog(), '处置弹窗已关闭');
            sameJson(d.detailCalls, ['detail', 'history-1', 'detail'], '关窗后历史查询没有重读，历史行仍是原来那份');
            assert(!btnIn(d.sb, '登记处置', historyPage()), '历史页不再显示过时的“登记处置”');
            assert.equal(statusOf(), 'closed', '历史页当前状态随宿主现值变为已关闭');
            await d.click(btnIn(d.sb, '重新打开处置', historyPage()));
            const reopenDialog = d.sb.document.find(n => n.attributes && n.attributes['data-modal'] === '重新打开处置');
            assert(reopenDialog, '历史页按钮与打开的弹窗是同一操作：重新打开处置');
            d.sb.change(reopenDialog.find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '重开原因'), '现场复查未通过');
            await d.click(btnIn(d.sb, '确认重新打开', reopenDialog));
            sameJson(d.commands, [{ action: 'reopen', token: T2 }], '用宿主现值的票发出重开命令');
            d.dispose();
          }

          // ⑤ 选中条目的活动读取只由页签决定：处置清单页签只认清单详情 D，处置历史页签只认处置历史 H，另一路停用后留着的结果不抢占写入依据；
          // 处置历史读取失败就撤下屏上条目、不发布页面快照。点当前页签（含键盘停在当前页签）不解锁侧栏，换页签才解锁。
          const tabOf = (sb, label) => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes.role === 'tab' && n.textContent === label);
          const pressKey = async (d, el, key) => {
            d.sb.ctx.ReactDOM.flushSync(() => d.sb.handlers(el).onKeyDown({ key, altKey: false, ctrlKey: false, metaKey: false, preventDefault() {} }));
            await d.sb.turns();
          };
          const historySection = d => d.sb.document.find(n => n.tagName === 'SECTION' && n.attributes['aria-label'] === '处置历史');
          {
            const d = dashboard();
            d.sb.document.getElementById = id => d.sb.document.find(n => n.attributes && n.attributes.id === id);
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            assert.equal(d.unlocks, 1, '点开条目解锁侧栏');
            await d.click(tabOf(d.sb, '处置清单'));
            await pressKey(d, tabOf(d.sb, '处置清单'), 'Home');
            assert.equal(d.unlocks, 1, '点当前页签、键盘停在当前页签都不改侧栏记忆键，不解锁');
            d.historyToken = T2;
            await d.click(tabOf(d.sb, '处置历史'));
            assert.equal(d.unlocks, 2, '换到处置历史页签解锁一次');
            await pressKey(d, tabOf(d.sb, '处置历史'), 'Home');
            assert.equal(d.unlocks, 3, '键盘换到处置清单页签解锁一次');
            sameJson(d.detailCalls, ['detail', 'history-1'], '回到处置清单沿用这一身份已读回的清单详情，不重读');
            assert.equal(d.detailToken(), T1, '处置清单页签只认清单详情 D，处置历史留着的 H 不抢占');
            await d.click(btnIn(d.sb, '登记处置'));
            await d.click(d.submit());
            sameJson(d.commands, [{ action: 'transition', token: T1 }], '写入依据取自活动读取 D 的票');
            d.dispose();
          }
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            assert.equal(d.snapshot.ok, true, '清单详情读回后发布页面快照');
            d.historyFailures.push(Object.assign(new Error('处置历史暂时读不出来。'), { status: 500, code: 'storage_failure' }));
            await d.click(btnIn(d.sb, '查看处置历史'));
            assert(historySection(d).textContent.includes('处置历史暂时读不出来。'), '处置历史读取失败如实显示');
            assert(!btnIn(d.sb, '登记处置', historySection(d)) && !historySection(d).find(n => n.attributes && 'data-handling-status' in n.attributes),
              '处置历史读取失败：停用的清单详情留着的 D 不顶替，屏上条目撤下');
            assert.equal(d.snapshot.ok, false, '活动读取失败时不发布页面快照');
            d.dispose();
          }
          // ⑤' 分析批次：真换了分析批次、或要顺带清掉方案对比里选的批次才解锁侧栏；没有方案对比批次时点已选的分析批次不改侧栏记忆键，不解锁。
          {
            const d = dashboard();
            await d.sb.turns();
            d.analysis = { issues: [] };
            await d.click(d.sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新值班台'));
            await d.click(tabOf(d.sb, '影响分析'));
            const base = d.unlocks;
            await d.click(btnIn(d.sb, '分析批次 A'));
            assert.equal(d.unlocks, base + 1, '选中分析批次解锁一次');
            await d.click(btnIn(d.sb, '分析批次 A'));
            assert.equal(d.unlocks, base + 1, '没有方案对比批次时点已选的分析批次不解锁');
            await d.click(btnIn(d.sb, '分析批次 B'));
            assert.equal(d.unlocks, base + 2, '换分析批次解锁一次');
            await d.click(tabOf(d.sb, '方案对比'));
            await d.click(btnIn(d.sb, '对比批次 B'));
            await d.click(tabOf(d.sb, '影响分析'));
            assert.equal(d.unlocks, base + 5, '换页签与选方案对比批次各解锁一次');
            await d.click(btnIn(d.sb, '分析批次 B'));
            assert.equal(d.unlocks, base + 6, '点已选的分析批次要清掉方案对比批次时解锁一次');
            await d.click(btnIn(d.sb, '分析批次 B'));
            assert.equal(d.unlocks, base + 6, '方案对比批次已清掉后再点已选的分析批次不解锁');
            d.dispose();
          }

          // ⑥ 刷新与处置写后重读把处置历史交接回第 1 页：列表在途时不拿屏上的旧读票先读第 1 页，新列表读回后只按新读票读一次第 1 页。
          const holdList = d => { let release; d.listHold = new Promise(resolve => { release = resolve; }); return async () => { d.listHold = null; release(); await d.sb.turns(); }; };
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '查看处置历史'));
            await d.click(btnIn(d.sb, '历史第 2 页'));
            sameJson(d.historyReads, [{ page: 1, snap: tok('s') }, { page: 2, snap: tok('s') }]);
            const release = holdList(d); d.listSnap = tok('n'); d.historyToken = T2;
            await d.click(d.sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新值班台'));
            assert.equal(d.historyReads.length, 2, '刷新列表在途时不拿旧读票先读处置历史第 1 页');
            await release();
            sameJson(d.historyReads.slice(2), [{ page: 1, snap: tok('n') }], '新列表读回后随它回到第 1 页，只按新读票读一次');
            await d.click(tabOf(d.sb, '处置清单'));
            sameJson(d.detailCalls.slice(-1), ['detail'], '回到处置清单在新读票下自己读一次清单详情，不等处置历史让位');
            assert.equal(d.detailToken(), T1, '新读票下的处置清单只认清单详情的票');
            d.dispose();
          }
          {
            const d = dashboard();
            await d.sb.turns();
            await d.click(btnIn(d.sb, '详情'));
            await d.click(btnIn(d.sb, '查看处置历史'));
            await d.click(btnIn(d.sb, '历史第 2 页'));
            await d.click(btnIn(d.sb, '登记处置', historySection(d)));
            const release = holdList(d); d.listSnap = tok('w');
            await d.click(d.submit());
            const receipt = () => d.sb.document.find(n => n.attributes && n.attributes['data-modal'] === '处置结果');
            sameJson(d.commands, [{ action: 'transition', token: T1 }]);
            assert(receipt(), '写后重读在途时处置结果窗还开着');
            assert.equal(d.historyReads.length, 2, '处置写后重读在途时不拿旧读票先读处置历史第 1 页');
            await release();
            assert(!receipt(), '写后重读读回后关窗');
            sameJson(d.historyReads.slice(2), [{ page: 1, snap: tok('w') }], '写后重读读回后随新列表回到第 1 页，只按新读票读一次');
            d.dispose();
          }
        }

        // ④ 试调：草稿保存票被拒后，再让新增窗的来源预检票被拒，原草稿的旧票仍不能发；刷新草稿读回后才恢复。
        {
          const D1 = ref(1411), plan = ref(1412), T = tok('t'), P = tok('p');
          const drafts = [];
          let holdRead = false, releaseRead = null, failRead = false, unknownResult = false;
          let draftValidation = { constraints_status: 'blocked', issues: [{ code: 'machine_overlap', severity: 'blocker', message: '设备重叠' }] };
          const draftRes = () => ({
            meta: { as_of: '2026-10-10T08:00:00', snapshot_ref: tok('s') },
            data: {
              draft_ref: D1, status: 'editing', name: '', base: { plan_ref: plan }, base_identity: { kind: 'official', plan_ref: plan, version: 1, display_name: '正式采用方案' }, baseline: { plan_ref: plan, version: 1 },
              baseline_freshness: { current: true, baseline: { plan_ref: plan, version: 1 }, current_official: { plan_ref: plan, version: 1 }, message: null },
              time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-12T08:00:00' }, comparison: { delivery_summary: {} },
              validation: draftValidation, task_count: 2, tasks: [{ task_ref: ref(1416) }, { task_ref: ref(1417) }], unplanned_operations: [],
              write_context: { write_token: T, capabilities: { 'trial.save': true, 'trial.discard': true } },
            },
          });
          const sent = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          let keySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'TrialAPI.js': {
              read: () => new Promise((resolve, reject) => {
                releaseRead = () => {
                  if (failRead) { reject(Object.assign(new Error('试调草稿没有读出来。'), { status: 500, code: 'storage_failure', retryable: true })); return; }
                  const res = sb.arrive(draftRes()); drafts.push(res); resolve(res);
                };
                if (!holdRead) releaseRead();
              }),
              preview: async () => ({ data: { base_identity: { kind: 'official', plan_ref: plan, version: 1, display_name: '正式采用方案' }, task_count: 2, validation: { issues: [] }, write_context: { write_token: P } } }),
              createInput: (base, scope) => ({ base, scope }),
              command: async (intent, token) => {
                sent.push({ action: intent.action, token });
                if (unknownResult) throw Object.assign(new Error('网络中断，保存结果未知。'), { code: 'network_error' });
                throw Object.assign(new Error('资料已变化。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
              },
            },
            'TrialContract.js': { target() {}, check() {}, originTask: () => null },
            'TrialControls.jsx': Object.assign(Object.fromEntries(Object.entries(controlsStub(R)).filter(([k]) => k !== 'default')), {
              Download: () => null, Tabs: () => null, timeLabel: String,
            }),
            'WorkbenchTerms.js': { trial_draft_status: String, delivery_coverage: () => '', trial_constraint_status: String, current_official: '当前正式', historical_official: '历史正式', candidate_status: String, run_status: String, trial_source_label: () => '正式采用方案 · v1' },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'DecisionHistoryAPI.js': { historyOrigin: () => null },
            'WorkbenchFormat.js': { dateTime: String, rangeWithTitle: () => ({ text: '', title: '' }) },
            'PlanAPI.js': { catalog: async () => ({ meta: {}, data: { plans: [], page: { has_more: false } } }) },
            'RunHistoryAPI.js': { scope: q => q, catalog: async () => ({ meta: {}, data: { runs: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
            'RunCandidateAPI.js': { catalog: async () => ({ meta: {}, data: { candidates: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
            'TrialResults.jsx': { Summary: () => null, Results: () => null },
            'TrialGantt.jsx': () => null,
            'TrialDetails.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'TrialSession.js', 'TrialCatalog.jsx', 'TrialWorkspace.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const prompts = [];
          const unsubscribe = Guards.subscribe(p => { if (p) { prompts.push(p); Guards.resolvePrompt(p.id, true); } });
          const { TrialWorkspaceSession } = getMod('TrialWorkspace.jsx');
          const m = sb.mount(R.createElement(TrialWorkspaceSession, { initialTarget: { draft_ref: D1 }, onNavigate() {}, renderAdoption: () => null, onTargetChange() {} }));
          await sb.turns();
          const modal = title => sb.document.find(n => n.attributes && n.attributes['data-modal'] === title);
          const checkbox = el => el.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const click = async el => { sb.click(el); await sb.turns(); };
          const openSave = async () => {
            await click(btnIn(sb, '保存试调方案', sb.document.find(n => n.tagName === 'FOOTER')));
            const save = modal('保存试调方案');
            sb.change(save.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '试调方案名称'), '方案一');
            await sb.turns();
            return btnIn(sb, '确认保存试调方案', modal('保存试调方案'));
          };
          let confirmSave = await openSave();
          assert.equal(confirmSave.disabled, false);
          await click(confirmSave);
          sameJson(sent, [{ action: 'save', token: T }], '草稿保存票 T 被明确拒绝');
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).attributes['data-reason'], '当前试调草稿或正式计划已更新，请点击「刷新草稿」后再提交', '草稿保存票被撤销：主按钮说明不能提交的原因');
          await click(btnIn(sb, '取消', modal('保存试调方案')));
          await click(btnIn(sb, '新增试调'));
          const create = modal('从原来源新增试调');
          assert(create, '新增窗已打开并预检原来源');
          assert.equal(checkbox(create), null, '新增窗没有确认勾选');
          await click(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')));
          sameJson(sent.map(s => s.token), [T, P], '新增预检签出的票 P 被明确拒绝');
          assert.equal(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')).disabled, true, '被拒的新增预检撤下，不能再确认');
          assert(modal('从原来源新增试调').textContent.includes('资料已变化。'), '新增被拒的原因照常显示');
          await click(btnIn(sb, '核对原来源', modal('从原来源新增试调')));
          assert(!modal('从原来源新增试调').textContent.includes('资料已变化。'), '重新核对原来源发布新预检，结束上一笔新增拒绝的反馈');
          assert.equal(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')).disabled, false, '拒绝之后读回的同串票新预检不受上一笔拒绝连坐');
          assert.equal(sent.length, 2);
          await click(btnIn(sb, '取消', modal('从原来源新增试调')));
          confirmSave = await openSave();
          assert.equal(confirmSave.disabled, true, '新增预检被拒不会覆盖草稿票的拒绝：原草稿的旧票仍不能发');
          assert.equal(confirmSave.attributes['data-reason'], '当前试调草稿或正式计划已更新，请点击「刷新草稿」后再提交', '关窗重开并改方案名清掉单次报错后，仍说明撤票原因');
          assert.equal(drafts.length, 1);
          holdRead = true;
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert(sb.document.body.textContent.includes('正在刷新，暂时不能提交。'), '刷新期间页面沿用上次草稿');
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).disabled, true, '刷新期间显示上次草稿但不能提交');
          holdRead = false; releaseRead();
          await sb.turns();
          assert.equal(drafts.length, 2, '刷新草稿读回同一串票');
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).disabled, false, '拒绝之后读回的草稿恢复保存资格');
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).attributes['data-reason'], '', '拒绝之后读回的草稿撤下撤票原因');
          // 保存结果未知后在保存窗点“刷新草稿”：页面的受守卫读取只确认离开一次；读回失败不放弃未决保存，读回成功才放弃。
          unknownResult = true;
          await click(btnIn(sb, '确认保存试调方案', modal('保存试调方案')));
          sameJson(sent.map(s => s.token), [T, P, T], '恢复资格后按读回的票发出保存');
          assert(btnIn(sb, '重试核对上次结果', modal('保存试调方案')), '保存结果未知，保存窗提供按原键核对');
          failRead = true;
          const asked = prompts.length;
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert.equal(prompts.length, asked + 1, '结果未知时刷新草稿只确认离开一次');
          assert(prompts[asked].messages.includes('上次操作结果尚未确认，离开前请先核对。'), '确认离开提示的是保存窗的未决保存');
          assert.equal(drafts.length, 2, '这次刷新没有读回草稿');
          assert(sb.document.body.textContent.includes('试调草稿没有读出来。'), '刷新失败如实显示');
          assert(btnIn(sb, '重试核对上次结果', modal('保存试调方案')), '刷新失败不放弃结果未知的保存，仍可按原键核对');
          failRead = false;
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert.equal(prompts.length, asked + 2, '再次刷新同样只确认一次');
          assert.equal(drafts.length, 3, '这次刷新读回了草稿');
          assert(!btnIn(sb, '重试核对上次结果', modal('保存试调方案')), '读回成功才放弃结果未知的保存');
          assert.equal(checkbox(modal('保存试调方案')), null, '保存窗没有确认勾选');
          // 保存被明确拒绝后刷新草稿：开始刷新不清这笔拒绝，读回当前草稿的新详情才结束它。
          unknownResult = false;
          await click(btnIn(sb, '确认保存试调方案', modal('保存试调方案')));
          sameJson(sent.map(s => s.token), [T, P, T, T], '按读回的票再次保存，被明确拒绝');
          assert(modal('保存试调方案').textContent.includes('资料已变化。'), '保存被拒的原因照常显示');
          holdRead = true;
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert(modal('保存试调方案').textContent.includes('资料已变化。'), '开始刷新草稿不清上一笔保存拒绝的反馈');
          holdRead = false; releaseRead();
          await sb.turns();
          assert.equal(drafts.length, 4, '这次刷新读回了草稿');
          assert(!modal('保存试调方案').textContent.includes('资料已变化。'), '读回当前草稿的新详情，结束上一笔保存拒绝的反馈');
          // 无校验问题且无未安排工序时，普通保存窗不渲染风险确认复选框，填名称即可确认保存。
          draftValidation = { constraints_status: 'valid', issues: [] };
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert.equal(drafts.length, 5, '刷新读回无校验问题的草稿');
          assert.equal(checkbox(modal('保存试调方案')), null, '无校验问题且无未安排工序时普通保存窗无复选框');
          await click(btnIn(sb, '取消', modal('保存试调方案')));
          await click(btnIn(sb, '保存试调方案', sb.document.find(n => n.tagName === 'FOOTER')));
          const cleanSave = modal('保存试调方案');
          assert.equal(checkbox(cleanSave), null, '重开无问题草稿的普通保存窗无复选框');
          assert.equal(btnIn(sb, '确认保存试调方案', cleanSave).disabled, true, '未填名称不能确认保存');
          sb.change(cleanSave.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '试调方案名称'), '方案二');
          await sb.turns();
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).disabled, false, '无校验问题且无未安排工序时填名称即可确认保存');
          unsubscribe();
          m.unmount();
        }

        // ⑤ 候选采用预检（真实 RunAdoptionAPI，只替换传输应答）：同一不可变候选的任务数固定，哪份预检在用由实际发出的票分辨。
        // 同一候选普通重检 500 保留上次预检；成功发布新预检后确认发出的是新预检的票；
        // 原因/经办人的字段 422 能就地改正：保留预检，改正后凭同一张票重发；非字段的明确终拒按票撤下预检，直接触发确认不发命令，
        // 重检取得新预检后确认实际发出新票；结果未知按原键核对；结果未知期间换了候选，晚到的旧候选预检不发布、不放弃未决意图；
        // 确认离开后发布的新预检放弃未决意图；另一页采用了新正式计划后重检，普通候选得 409 snapshot_stale：撤下预检、显示原因、不能确认。
        {
          const C1 = ref(1421), C2 = ref(1422);
          const previews = [], adopts = [];
          let adoptAnswer = null, keySeq = 0;
          const mkPreview = (candidateRef, token) => ({
            candidate_ref: candidateRef, run_ref: ref(1423), task_count: 11, baseline: { plan_ref: ref(1424), version: 3 },
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: token, expires_at: null, capabilities: { 'scheduling.candidate.adopt': true }, blocked_reasons: [] },
          });
          // run/candidate_adoption_storage.py 的 check_admission_current：排产时对照的正式计划已被另一页的采用换掉，没有拆组冲突明细，预检回 409 snapshot_stale。
          const movedMessage = '排产时的正式计划已经变了，这次没有采用，正式计划没有改动。请重新做排产检查。';
          const moved = () => Object.assign(new Error(movedMessage), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true, fields: [], conflicts: [] });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.localStorage = { getItem: () => '李工', setItem() {} };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: data => resolve({ data }), reject }); }),
              command: async (path, body) => { adopts.push({ token: body.write_token, key: body.request_key, reason: body.input.reason }); return adoptAnswer(); },
            },
            'WorkbenchTerms.js': { handler: '经办人' },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'RunAdoptionAPI.js', 'RunAdoptionControls.jsx', 'RunAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { RunAdoptionAction } = getMod('RunAdoptionAction.jsx');
          const props = candidateRef => ({ candidateRef, candidateDisplay: { candidate_ref: candidateRef, label: '候选' }, candidateCatalog: [], onNavigate() {} });
          const m = sb.mount(R.createElement(RunAdoptionAction, props(C1)));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '确认正式采用');
          const reason = () => dialog().find(n => n.tagName === 'TEXTAREA');
          const confirm = () => btnIn(sb, '确认正式采用', dialog());
          const answer = async (value) => { const req = previews.at(-1); if (value instanceof Error) req.reject(value); else req.resolve(value); await sb.turns(); };
          const rejected = (message, fields, code = fields.length ? 'invalid_input' : 'stale_write') => () => {
            throw Object.assign(new Error(message), { code, status: fields.length ? 422 : 409, confirmedUncommitted: true, fields });
          };
          const timeout = () => { throw Object.assign(new Error('采用超时'), { code: 'timeout', status: null, confirmedUncommitted: false, fields: [] }); };
          sb.click(btnIn(sb, '采用前核对'));
          await answer(mkPreview(C1, tok('1')));
          sb.change(reason(), '按候选采用');
          await sb.turns();
          assert(dialog().textContent.includes('11 道') && confirm().disabled === false, '取得预检、经办人已预填即可确认');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(Object.assign(new Error('预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert(dialog().textContent.includes('预检暂时读不出来。'), '重检失败照常报错');
          assert(dialog().textContent.includes('11 道'), '同一候选普通重检 500：上次预检保留');
          assert.equal(confirm().disabled, false, '上次仍有效的预检照样可确认');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(mkPreview(C1, tok('2')));
          adoptAnswer = rejected('采用原因或声明操作人为空、过长或含无效字符。', [{ path: 'reason', message: '采用原因过长。' }]);
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.map(a => a.token), [tok('2')], '同一候选成功发布新预检（任务数不变）后，确认发出的是新预检 P2 的票');
          assert(dialog().textContent.includes('11 道') && confirm().disabled === false, '原因的字段 422 能就地改正：预检保留');
          sb.change(reason(), '按候选采用，原因改短');
          await sb.turns();
          assert.equal(confirm().disabled, false, '改正原因后凭同一份预检照样可确认');
          adoptAnswer = rejected('计划已变化。', []);
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.map(a => [a.token, a.reason]), [[tok('2'), '按候选采用'], [tok('2'), '按候选采用，原因改短']], '字段错误改正后凭同一张票重发');
          assert(!dialog().textContent.includes('11 道') && confirm().disabled === true, '预检票遭明确终拒：撤下原预检');
          assert(dialog().textContent.includes('计划已变化。'), '撤下预检后照样显示这次拒绝');
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, 2, '撤下预检后直接触发确认不发命令');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          assert(dialog().textContent.includes('计划已变化。'), '开始重检不清上一笔采用拒绝的反馈');
          await answer(mkPreview(C1, tok('3')));
          assert(!dialog().textContent.includes('计划已变化。'), '重检发布新预检，结束上一笔采用拒绝的反馈');
          adoptAnswer = timeout;
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.at(-1).token, tok('3'), '重检取得新预检后，确认实际发出新预检的票');
          assert(dialog().textContent.includes('重试核对上次结果'), '结果未知，保留原键待核对');
          sb.click(btnIn(sb, '重试核对上次结果', dialog()));
          await sb.turns();
          const keys = adopts.map(a => a.key);
          sameJson(adopts.slice(2).map(a => a.token), [tok('3'), tok('3')], '结果未知按原票核对');
          assert(keys.length === 4 && keys[0] !== keys[1] && keys[1] !== keys[2] && keys[2] === keys[3], '每次新确认换新键，结果未知按原键核对');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          const lateRequest = previews.length;
          m.render(R.createElement(RunAdoptionAction, props(C2)));
          await sb.turns();
          await answer(mkPreview(C1, tok('4')));
          assert.equal(previews.length, lateRequest);
          assert(dialog().textContent.includes('11 道'), '换了候选后晚到的旧候选预检不发布：在用的仍是 P3');
          assert(dialog().textContent.includes('重试核对上次结果'), '晚到的旧候选预检不放弃未决意图');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await answer(mkPreview(C2, tok('5')));
          assert(!dialog().textContent.includes('重试核对上次结果'), '确认离开后发布的新预检放弃了未决意图');
          assert(!dialog().textContent.includes('采用超时'), '确认离开后发布的新预检结束上一笔结果未知的采用失败');
          assert.equal(confirm().disabled, false, '新候选的预检发布后可以确认');
          // 另一页采用了新正式计划，原页重检同一候选：普通候选得 409 snapshot_stale。
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await answer(moved());
          assert(dialog().textContent.includes(movedMessage), '显示不能采用的原因');
          assert(!dialog().textContent.includes('11 道'), '重检被明确否决：撤下在用的预检');
          assert.equal(confirm().disabled, true, '撤下预检后不能确认');
          const sent = adopts.length;
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, sent, '撤下预检后直接触发确认不发命令');
          unsubscribe();
          m.unmount();
        }

        // ⑥ 试调采用预检（真实 TrialAdoptionAPI，只替换传输应答）：改原因不撤预检；同一已保存方案普通重检 500 保留预检；结果未知按原键核对；
        // 另一页采用了新正式计划，原页重检同一已保存方案，收到 can_adopt:false 与空写票：显示原因、不能确认，直接触发确认也不发命令。
        {
          const S1 = ref(1431), DR = ref(1432), PLAN = ref(1433);
          const previews = [], adopts = [];
          let adoptAnswer = null, keySeq = 0;
          const data = { scenario_ref: S1, draft_ref: DR, name: '试调方案', task_count: 5, scenario_task_count: 5, baseline: { plan_ref: PLAN, version: 1 }, tasks: [], unplanned_operations: [], comparison: { preparation_common: { closed_out_operations: [] } } };
          const ready = token => ({
            scenario_ref: S1, draft_ref: DR, task_count: 5, scenario_task_count: 5, baseline: { plan_ref: PLAN, version: 1 },
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: token, expires_at: null, capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] },
          });
          // trial/adoption.py 的 preview：正式计划换了版本，validate_trial_adoption 判 snapshot_stale，回 200 + can_adopt:false 与空写票。
          const moved = { code: 'snapshot_stale', message: '正式计划已更新，请基于当前正式计划重新试调。', severity: 'blocker' };
          const baselineMoved = { scenario_ref: S1, validation: { status: 'blocked', can_adopt: false, issues: [moved] },
            write_context: { write_token: null, expires_at: null, capabilities: { 'trial.scenario.adopt': false }, blocked_reasons: [moved] } };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.localStorage = { getItem: () => '李工', setItem() {} };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => { adopts.push({ token: body.write_token, key: body.request_key }); return adoptAnswer(); },
            },
            'WorkbenchTerms.js': { handler: '经办人' },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'RunAdoptionAPI.js', 'TrialAdoptionAPI.js', 'TrialAdoptionControls.jsx', 'TrialAdoptionState.js', 'TrialAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { TrialAdoptionAction } = getMod('TrialAdoptionAction.jsx');
          const m = sb.mount(R.createElement(TrialAdoptionAction, { data, disabled: false, onAdopted() {}, onNavigate() {} }));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '确认正式采用试调方案');
          const confirm = () => btnIn(sb, '确认正式采用', dialog());
          const answer = async value => { const req = previews.at(-1); if (value instanceof Error) req.reject(value); else req.resolve(value); await sb.turns(); };
          sb.click(btnIn(sb, '采用方案'));
          await answer(ready(tok('t')));
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA'), '按试调采用');
          await sb.turns();
          assert(confirm().disabled === false);
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA'), '按试调采用，补充说明');
          await sb.turns();
          assert.equal(confirm().disabled, false, '改采用原因不撤预检：原因与经办人只在确认时送');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(Object.assign(new Error('试调预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert.equal(confirm().disabled, false, '同一来源普通重检 500：上次预检保留、照样可确认');
          adoptAnswer = () => { throw Object.assign(new Error('采用超时'), { code: 'timeout', status: null, confirmedUncommitted: false, fields: [] }); };
          sb.click(confirm());
          await sb.turns();
          assert(dialog().textContent.includes('重试核对上次结果'));
          sb.click(btnIn(sb, '重试核对上次结果', dialog()));
          await sb.turns();
          sameJson(adopts, [{ token: tok('t'), key: adopts[0].key }, { token: tok('t'), key: adopts[0].key }], '结果未知按原键、原票核对');
          // 另一页采用了新正式计划：原页重检同一已保存方案（结果未知时先确认离开，新预检发布才放弃未决意图）。
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await answer(baselineMoved);
          assert(dialog().textContent.includes(moved.message), '显示不能采用的原因');
          assert(!dialog().textContent.includes('采用超时'), '确认离开后发布的新预检结束上一笔结果未知的采用失败');
          assert(dialog().textContent.includes('本次采用预检未通过'), '预检结论如实显示');
          assert.equal(confirm().disabled, true, '业务阻断：不能确认');
          assert(!dialog().textContent.includes('重试核对上次结果'), '确认离开后发布的新预检放弃了未决意图');
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, 2, '业务阻断：直接触发确认不发命令');
          unsubscribe();
          m.unmount();
        }

        // ⑥b 试调采用确收后，已打开的采用记录跟着更新（真实宿主 TrialWorkspace、采用控件与采用记录读取，只替换读取与传输应答）：
        // 打开已保存试调的“采用记录”是空历史，改了采用状态与每页条数；在当前页采用，回执里的正式版、原因和经办人立即可见；
        // 打开着的采用记录丢弃旧读票、保留筛选与每页条数，从第一页无票重读，显示这次的新版本；采用只发一次，页面不在读完前提前宣告。
        // 试调是从排产记录带 return_to 打开的（地址栏直达，history.state 起初为空）：采用记录里点「查看正式计划」经试调页的导航
        // 打开这次采用写入的正式计划，原样带上试调的 return_to，不报错。
        {
          const S1 = ref(1461), DR = ref(1462), PLAN1 = ref(1463), PLAN2 = ref(1464), RECEIPT = 'd'.repeat(32);
          const baseline = { plan_ref: PLAN1, version: 1 };
          const scenarioReads = [], historyReads = [], previews = [], adopts = [];
          let adopted = false, historySeq = 0, keySeq = 0;
          const none = { state: 'complete', due_evaluation_count: 0, due_eligible_count: 0, known_due_count: 0, excluded_due_count: 0, invalid_due_count: 0, unknown_due_count: 0,
            closed_out_batch_count: 0, completed_actual_batch_count: 0, overdue_count: 0, known_overdue_count: 0, total_tardiness_hours: 0, known_tardiness_hours: 0 };
          // 单行正式来源、未挪动行的真实比较（trial/preparation.py 的 preparation_projection 与 trial_changeovers 实算）：原安排侧这道工序
          // 没有分别保存的需求，归“未知”，计入待执行与新安排两项；当前试调侧归“保留”，不进八项需求；两侧切换都是 0 次。
          const OP = ref(1466);
          const prepMetric = (unknown, groups) => ({ value: unknown ? null : 0, known_subtotal: 0, state: unknown ? 'unavailable' : 'not_applicable',
            known_count: 0, unknown_count: unknown, total_count: unknown, scope: 'full_admission', metric_version: 'decision-preparation-v4', member_unit: 'operation',
            reason: unknown ? { code: 'runtime_requirement_missing', message: '部分工序未分别保存准备和加工所需的标准工时；已保存的工时与原工时定额分别列出。' } : null,
            ...(groups ? { coverage_groups: groups } : {}) });
          const prepGroups = { pending: ['new_schedule', 'unplanned', 'deferred', 'unknown'], scheduled: ['new_schedule', 'unknown'], unplanned: ['unplanned'], deferred: ['deferred'] };
          const prepMetrics = unknownGroups => Object.fromEntries(['setup', 'processing'].flatMap(kind => Object.entries(prepGroups)
            .map(([group, groups]) => [group + '_' + kind + '_hours', prepMetric(unknownGroups.includes(group) ? 1 : 0, groups)])));
          const prepRoles = role => Object.fromEntries(['retained', 'execution', 'completed'].map(name => [name, { count: name === role ? 1 : 0,
            ...Object.fromEntries(['setup', 'processing', 'required'].map(kind => [kind + '_standard_hours', prepMetric(name === role ? 1 : 0)])) }]));
          const prepCoverage = allocation => Object.fromEntries(['new_schedule', 'unplanned', 'deferred', 'retained', 'execution', 'completed', 'external', 'unknown']
            .map(name => [name, name === allocation ? [OP] : []]));
          const prepBefore = prepMetrics(['pending', 'scheduled']), prepAfter = prepMetrics([]);
          const preparation = { metric_version: 'decision-preparation-v4', scope: 'full_admission', before: prepBefore, after: prepAfter,
            deltas: Object.fromEntries(Object.keys(prepBefore).map(key => [key, prepBefore[key].value === null
              ? { value: null, state: 'unavailable', direction: 'neutral', reference_value: null, selected_value: 0 }
              : { value: 0, state: 'comparable', direction: 'equal', reference_value: 0, selected_value: 0 }])),
            role_totals: { before: prepRoles(null), after: prepRoles('retained') }, coverage: { before: prepCoverage('unknown'), after: prepCoverage('retained') }, closed_out_operations: [] };
          const changeSide = { changed_machine_count: 0, conflict: false, conflict_count: 0, count: 0, covered_operation_refs: [OP], events: [], issues: [],
            known_changed_machine_count: 0, known_count: 0, metric_version: 'type_changeover_v2', source: 'saved_arrangement_sequence', state: 'complete', unknown_count: 0 };
          const changeovers = { metric_version: 'type_changeover_v2', scope: 'complete_trial', before: changeSide, after: changeSide };
          const scenario = () => ({ meta: { as_of: '2026-10-12T08:00:00' }, data: {
            scenario_ref: S1, draft_ref: DR, name: '试调方案', status: 'saved', base: { plan_ref: PLAN1 }, base_identity: { kind: 'official', plan_ref: PLAN1, version: 1, display_name: '正式采用方案' }, baseline,
            task_count: 1, scenario_task_count: 1, unplanned_operations: [], change_history: [], impacts: [], capacity: { resources: [] }, resources: { machines: [], operators: [], authorizations: [] },
            tasks: [{ task_ref: ref(1465), operation_ref: ref(1466), batch_id: 'B1', sequence: 10, process_label: '车削', piece_id: null }],
            time_scope: { start: '2026-10-12T08:00:00', end: '2026-10-13T08:00:00' }, validation: { constraints_status: 'valid', issues: [] },
            comparison: { delivery_summary: none, changed_operations: 0, moved_operations: 0, changeovers: 0, changeover_reason: null,
              preparation_common: preparation, changeover_common: changeovers } } });
          // trial/adoption_history.py 的读取：来源方案、本页这次采用的记录与当前状态，每次读取签一张新读票。
          const source = { base_identity: { kind: 'official', plan_ref: PLAN1, version: 1, display_name: '正式采用方案' }, base: { plan_ref: PLAN1 }, baseline, scenario_ref: S1, draft_ref: DR,
            saved_by: '王工', saved_at: '2026-10-12T07:00:00', save_request_key: 'trial-save-' + ref(1467) };
          const item = { receipt_ref: RECEIPT, request_key: 'trial-adoption-' + ref(1468), committed_at_utc: '2026-10-12T00:30:00Z', current_state: 'current',
            committed_plan: { plan_ref: PLAN2, version: 2, row_count: 1 }, adoption: { application_operator: 'local', declared_operator: '李工', reason: '按试调采用', adopted_at: '2026-10-12T08:30:00' } };
          const historyPage = q => ({ meta: { snapshot_ref: tok(String(++historySeq)), as_of: '2026-10-12T08:00:00' }, data: { total_adoptions: adopted ? 1 : 0, source,
            items: adopted ? [item] : [], page: { number: q.page, size: q.size, total: adopted ? 1 : 0, pages: 1 } } });
          const ready = { scenario_ref: S1, draft_ref: DR, task_count: 1, scenario_task_count: 1, baseline, validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: tok('p'), expires_at: null, capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] } };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.history = { state: null, replaceState(next) { this.state = next; } };
          sb.ctx.localStorage = { getItem: () => '李工', setItem() {} };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => {
                adopts.push({ path, token: body.write_token, reason: body.input.reason }); adopted = true;
                return { ok: true, result: 'committed', receipt_ref: RECEIPT, data: { scenario_ref: S1, draft_ref: DR, official_plan: { plan_ref: PLAN2, version: 2 }, row_count: 1 } };
              },
            },
            'TrialAPI.js': {
              read: async (path, q) => {
                if (path === '/trial/scenarios/' + S1) { scenarioReads.push(path); return scenario(); }
                assert.equal(path, '/trial/scenarios/' + S1 + '/adoption-history');
                historyReads.push({ ...q }); return historyPage(q);
              },
            },
            'TrialControls.jsx': Object.assign(Object.fromEntries(Object.entries(controlsStub(R)).filter(([k]) => k !== 'default')), {
              Download: () => null, Tabs: () => null, Table: () => null, timeLabel: String, number: String, percent: String,
            }),
            'TrialViewState.js': { useView: () => ({ value: { result_tab: 'adoptions' }, change: () => true, reset() {} }), Notice: () => null },
            'TrialGantt.jsx': Object.assign(() => null, { resourceNames: () => value => value, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) }),
            'TrialDetails.jsx': () => null,
            'TrialCatalog.jsx': { Directory: () => null, Create: () => null },
            'RunOperationEffort.jsx': { Effort: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'DecisionHistoryAPI.js': { historyOrigin: () => null },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/query.js', 'RunGenerationContract.js',
            'WorkbenchFormat.js', 'WorkbenchTerms.js', 'TrialContract.js', 'TrialSession.js', 'TrialAdoptionHistoryAPI.js', 'TrialAdoptionHistoryState.js', 'TrialAdoptionHistory.jsx',
            'TrialResults.jsx', 'RunAdoptionAPI.js', 'TrialAdoptionAPI.js', 'TrialAdoptionControls.jsx', 'TrialAdoptionState.js', 'TrialAdoptionAction.jsx', 'TrialWorkspace.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { WorkbenchTrialWorkspace } = getMod('TrialWorkspace.jsx');
          const { TrialAdoptionAction } = getMod('TrialAdoptionAction.jsx');
          const back = { view: 'analysis', context: { source: 'run_history', history_topic: 'run_catalog' } }, navigations = [];
          const m = sb.mount(R.createElement(WorkbenchTrialWorkspace, { initialTarget: { scenario_ref: S1, return_to: back },
            onNavigate: async (view, context) => { navigations.push([view, context]); }, onTargetChange() {},
            renderAdoption: props => R.createElement(TrialAdoptionAction, props) }));
          await sb.turns();
          const records = () => sb.document.find(n => n.attributes && n.attributes['aria-label'] === '本试调方案的采用记录');
          const select = label => records().find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === label);
          const asked = () => historyReads.map(q => [q.status, q.size, q.page, q.snapshot_ref || null]);
          assert(records().textContent.includes('这个试调方案还没有正式采用记录。'), '打开已保存试调的采用记录：还没有采用');
          sb.change(select('采用状态'), 'current'); await sb.turns();
          sb.change(select('采用记录每页'), '10'); await sb.turns();
          sameJson(asked(), [['all', 20, 1, null], ['current', 20, 1, null], ['current', 10, 1, null]], '改采用状态、每页条数各从第一页重读一次');
          assert.equal(sb.ctx.history.state.trialAdoptionHistory.snapshot_ref, tok('3'), '读到的读票存进本页查看状态');
          sb.click(btnIn(sb, '采用方案'));
          await sb.turns();
          previews.at(-1).resolve(ready);
          await sb.turns();
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '确认正式采用试调方案');
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA'), '按试调采用');
          await sb.turns();
          sb.click(btnIn(sb, '确认正式采用', dialog()));
          await sb.turns();
          const receipt = sb.document.find(n => n.attributes && n.attributes['data-modal'] === '试调方案采用结果');
          assert(receipt && receipt.textContent.includes('已确认：这次生成正式计划第 2 版') && receipt.textContent.includes('按试调采用') && receipt.textContent.includes('李工'),
            '回执里的正式版、采用原因和经办人立即可见');
          sameJson(adopts, [{ path: '/api/workbench/v1/trial/scenarios/' + S1 + '/adopt', token: tok('p'), reason: '按试调采用' }], '采用只发一次');
          sameJson(asked().slice(3), [['current', 10, 1, null]], '确收后打开着的采用记录丢弃旧读票，保留采用状态与每页条数，从第一页重读一次');
          assert(records().textContent.includes('共 1 次采用') && records().textContent.includes('正式计划第 2 版'), '采用记录显示这次采用的新版本');
          assert.equal(scenarioReads.length, 2, '试调详情照常重读一次');
          assert(!sb.document.body.textContent.includes('采用结果已更新'), '页面不在读完前提前宣告采用结果已更新');
          assert(!sb.ctx.history.state.workbench, '地址栏直达的试调页没有工作台导航条目');
          sb.click(btnIn(sb, '查看正式计划', records()));
          await sb.turns();
          sameJson(navigations, [['gantt', { plan_ref: PLAN2, return_to: back }]], '「查看正式计划」打开这次采用的正式计划，原样带上试调的 return_to');
          assert(!records().find(n => n.attributes && n.attributes.role === 'alert'), '直达试调页打开正式计划不报错');
          unsubscribe();
          m.unmount();
        }

        // ⑦ 定额校准采用（真实 CalibrationAdoptionAPI，只替换传输应答）：开窗自动预检（预检不收填写），另一页改了模板定额，原页重检。
        // 回包里的建议行与发起预检时的绑定事实不一致，按过期码 calibration_source_changed 报出：撤下预检、显示中文原因，
        // 直接触发确认不发命令；普通重检 500 保留预检；刷新所选模板读回新依据后重新预检，确认实际发出新预检的票；
        // 确收后按回执重读，落到页面就关窗，操作区留下成功提示。
        {
          const TPL = ref(1441);
          const rowV1 = { template_operation_ref: TPL, template_revision: 1, template_snapshot: tok('v'), part_ref: ref(1442), part_no: 'P-1441', part_name: '轴',
            sequence: 10, operation_label: '车削', source: 'internal', old_unit_hours: 2, suggested_unit_hours: 1.5, sample_count: 3, eligible_sample_count: 3,
            candidate_count: 3, excluded_count: 0, sample_refs: [], sample_revisions: [], exclusion_reasons: [], method_version: 'm1' };
          const rowV2 = { ...rowV1, template_revision: 2, template_snapshot: tok('w'), old_unit_hours: 1.8 };
          const filled = { reason: '按完工记录核定', declared_operator: '张工' };
          const previewOf = (suggestion, token) => ({ template_operation_ref: TPL, suggestion, generated_at: '2026-10-10T08:00:00', samples: [],
            latest_adoption: null, effect_scope: 'future_template_use_only', validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: token, expires_at: null, capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } });
          const previews = [], adopts = [];
          let keySeq = 0, stageReads = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.localStorage = { getItem: () => null, setItem() {} };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: (path, body) => new Promise((resolve, reject) => { previews.push({ body, resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => {
                adopts.push({ token: body.write_token, input: body.input });
                return { ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), data: { template_operation_ref: TPL, adoption_ref: ref(1443),
                  old_unit_hours: 1.8, new_unit_hours: 1.5, template_revision_before: 2, template_revision_after: 3, adopted_at: '2026-10-10T08:01:00',
                  declared_operator: filled.declared_operator, application_operator: 'local', reason: filled.reason } };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalibrationControls.jsx': { text: String, amount: String, unitHours: value => value + ' 小时' },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { outcomes: { stale: '已过期', done: (action, message) => action + message } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'CalibrationAPI.js', 'CalibrationAdoptionAPI.js',
            'CalibrationAdoptionControls.jsx', 'CalibrationAdoptionState.js', 'CalibrationAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { CalibrationAdoptionAction } = getMod('CalibrationAdoptionAction.jsx');
          const details = new Map([[rowV1, { suggestion: rowV1, samples: [] }], [rowV2, { suggestion: rowV2, samples: [] }]]);
          const props = row => ({ selected: TPL, detail: details.get(row), loading: false, stale: false,
            onStageRefresh: async () => { stageReads++; return { inScope: true, commit: () => true }; } });
          const m = sb.mount(R.createElement(CalibrationAdoptionAction, props(rowV1)));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '预检并采用模板定额');
          const confirm = () => btnIn(sb, '确认采用', dialog());
          const passed = () => dialog().textContent.includes('检查通过，可以采用。');
          const inspect = () => sb.click(btnIn(sb, '检查是否可采用', dialog()));
          const answer = async value => { const req = previews.at(-1); if (value instanceof Error) req.reject(value); else req.resolve(value); await sb.turns(); };
          sb.click(btnIn(sb, '预检采用'));
          await answer(previewOf(rowV1, tok('c')));
          sameJson(previews.map(p => p.body), [{}], '开窗即自动预检，预检不带原因与经办人');
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), filled.reason);
          sb.change(dialog().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人'), filled.declared_operator);
          await sb.turns();
          assert(passed() && confirm().disabled === false, '改填写不撤预检，填好后可确认');
          inspect();
          await answer(Object.assign(new Error('定额预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert(passed(), '普通重检 500：上次预检保留');
          assert.equal(confirm().disabled, false, '普通重检 500：上次预检照样可确认');
          inspect();
          await answer(previewOf(rowV2, tok('d')));
          assert(dialog().textContent.includes('模板、原定额或完工记录已变化，请点「刷新所选模板」后重新预检。'), '模板依据已变：显示中文原因');
          assert(!passed(), '模板依据已变：预检撤下');
          assert.equal(confirm().disabled, true, '模板依据已变：不能确认');
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, 0, '模板依据已变：直接触发确认不发出旧预检的票');
          sb.click(btnIn(sb, '刷新所选模板', dialog()));
          await sb.turns();
          m.render(R.createElement(CalibrationAdoptionAction, props(rowV2)));
          await sb.turns();
          inspect();
          await answer(previewOf(rowV2, tok('d')));
          const readsBefore = stageReads;
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts, [{ token: tok('d'), input: filled }], '读回新依据后重新预检，确认实际发出新预检的票与这次的填写');
          assert.equal(stageReads, readsBefore + 1, '确收后按回执重读一次');
          assert(!dialog(), '重读落到页面就关窗');
          assert(sb.document.body.textContent.includes('采用新定额 1.5 小时'), '操作区留下这次采用的成功提示');
          unsubscribe();
          m.unmount();
        }

        // ⑦b 定额校准采用的两项填写（真实 CalibrationAdoptionAPI/State/Controls；输入框与总错误框用真实 ResourceControls.Field/ErrorBox
        // 和 WorkbenchReferences.WorkbenchError，只替换传输与弹窗、按钮外观）：开窗自动预检；原因已填、经办人留空就点「确认采用」，
        // 采用请求不发出；“请填写经办人。”只在经办人输入框下出现一次，总错误框不重复。
        {
          const TPL = ref(1451);
          const row = { template_operation_ref: TPL, template_revision: 1, template_snapshot: tok('v'), part_ref: ref(1452), part_no: 'P-1451', part_name: '轴',
            sequence: 10, operation_label: '车削', source: 'internal', old_unit_hours: 2, suggested_unit_hours: 1.5, sample_count: 3, eligible_sample_count: 3,
            candidate_count: 3, excluded_count: 0, sample_refs: [], sample_revisions: [], exclusion_reasons: [], method_version: 'm1' };
          const previewData = { template_operation_ref: TPL, suggestion: row, generated_at: '2026-10-10T08:00:00', samples: [],
            latest_adoption: null, effect_scope: 'future_template_use_only', validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: tok('c'), expires_at: null, capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } };
          const posts = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const looks = controlsStub(R);
          sb.ctx.localStorage = { getItem: () => null, setItem() {} };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + '1'.padStart(48, '0'),
              preview: async path => { posts.push(['preview', path]); return { data: previewData }; },
              command: async path => { posts.push(['adopt', path]); throw new Error('不应发出采用'); },
            },
            // 弹窗与按钮的焦点、滚动管理依赖真实浏览器，换成测试外观；Field、ErrorBox 仍取真实 ResourceControls。
            'ResourceControls.jsx': { Modal: looks.Modal, Button: looks.Button },
            'CalibrationControls.jsx': { text: String, amount: String, unitHours: value => value + ' 小时' },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': { outcomes: { stale: '已过期', done: (action, message) => action + message } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'WorkbenchReferences.jsx',
            'ResourceControls.jsx', 'CalibrationAPI.js', 'CalibrationAdoptionAPI.js', 'CalibrationAdoptionControls.jsx', 'CalibrationAdoptionState.js', 'CalibrationAdoptionAction.jsx']);
          const { CalibrationAdoptionAction } = getMod('CalibrationAdoptionAction.jsx');
          const detail = { suggestion: row, samples: [] };
          const m = sb.mount(R.createElement(CalibrationAdoptionAction, { selected: TPL, detail, loading: false, stale: false,
            onStageRefresh: async () => ({ inScope: true, commit: () => true }) }));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '预检并采用模板定额');
          const field = path => dialog().find(n => n.attributes && n.attributes['data-field-path'] === path);
          sb.click(btnIn(sb, '预检采用'));
          await sb.turns();
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), '按完工记录核定');
          await sb.turns();
          sameJson(posts.map(p => p[0]), ['preview'], '开窗自动预检一次，不等经办人');
          sb.click(btnIn(sb, '确认采用', dialog()));
          await sb.turns();
          sameJson(posts.map(p => p[0]), ['preview'], '经办人留空：采用请求不发出');
          assert.equal(dialog().textContent.split('请填写经办人。').length - 1, 1, '经办人的提示只出现一次');
          assert(field('declared_operator').textContent.includes('请填写经办人。'), '提示标在经办人输入框下');
          assert(!field('reason').textContent.includes('请填写'), '已填的采用原因不标错');
          assert(!dialog().find(n => n.attributes && n.attributes.role === 'alert'), '总错误框不重复这项提示');
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_b4_adoptions_need_no_consent_remember_handler_after_receipt_and_calibration_closes_after_reread():
    """Batch 4 T7.2/T7.3/T7.5：三类正式采用没有同意勾选、原因选填；经办人记忆按“开窗初值 + 确收后写”（真实
    WorkbenchHandlerMemory 写进沙箱 localStorage）；定额校准开窗自动预检、改填写不撤预检，确收后按该次回执由宿主重读，
    读到才关窗并留可关闭的成功提示，重读失败窗口保持并可「刷新保存结果」（只重读不重提交），旧窗口晚到的重读不关窗。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const btnIn = (sb, text, scope) => (scope || sb.document).find(n => n.tagName === 'BUTTON' && n.textContent === text);
        const KEY = 'aps_workbench_handler_v1';
        // 沙箱的 window 就是 ctx：localStorage 桩记下每次写入，failWrite 为真时模拟本机存储写不进去。
        function memoryStore(sb, initial) {
          const store = { values: new Map([[KEY, initial]]), writes: [], failWrite: false };
          sb.ctx.localStorage = {
            getItem: key => store.values.has(key) ? store.values.get(key) : null,
            setItem: (key, value) => { if (store.failWrite) throw new Error('quota'); store.writes.push(value); store.values.set(key, value); },
          };
          return store;
        }
        const checkbox = scope => scope.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
        const timeout = () => { throw Object.assign(new Error('采用超时'), { code: 'timeout', status: null, confirmedUncommitted: false, fields: [] }); };
        const stale = () => { throw Object.assign(new Error('计划已变化。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] }); };

        // ① 候选采用：没有同意勾选，不填原因也能确认；结果未知与明确被拒都不写记忆，确收后才用冻结的经办人写一次；
        //    本机存储写不进去只提示，已确认的结果照常。
        {
          const C1 = ref(1501);
          const previews = [], adopts = [];
          let adoptAnswer = null, keySeq = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const store = memoryStore(sb, '李工');
          const committed = { ok: true, result: 'committed', receipt_ref: 'a'.repeat(32), data: { candidate_ref: C1, run_ref: ref(1502), official_plan: { plan_ref: ref(1503), version: 4 }, row_count: 11 } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: data => resolve({ data }), reject }); }),
              command: async (path, body) => { adopts.push(body); return adoptAnswer(); },
            },
            'WorkbenchTerms.js': { handler: '经办人' },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkbenchHandlerMemory.js', 'shared/session/command-session.js',
            'RunAdoptionAPI.js', 'RunAdoptionControls.jsx', 'RunAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { RunAdoptionAction } = getMod('RunAdoptionAction.jsx');
          const m = sb.mount(R.createElement(RunAdoptionAction, { candidateRef: C1, candidateDisplay: { candidate_ref: C1, label: '候选' }, candidateCatalog: [], onAdopted() {}, onNavigate() {} }));
          const dialog = () => sb.document.find(n => n.attributes && (n.attributes['data-modal'] === '确认正式采用' || n.attributes['data-modal'] === '正式采用结果'));
          const confirm = () => btnIn(sb, '确认正式采用', dialog());
          const operator = () => dialog().find(n => n.tagName === 'INPUT');
          const preview = async token => {
            previews.at(-1).resolve({ candidate_ref: C1, run_ref: ref(1502), task_count: 11, baseline: { plan_ref: ref(1504), version: 3 },
              validation: { status: 'valid', can_adopt: true, issues: [] },
              write_context: { write_token: token, expires_at: null, capabilities: { 'scheduling.candidate.adopt': true }, blocked_reasons: [] } });
            await sb.turns();
          };
          sb.click(btnIn(sb, '采用前核对'));
          await preview(tok('1'));
          assert.equal(checkbox(dialog()), null, '候选采用窗没有同意勾选');
          assert(dialog().textContent.includes('采用原因（选填）'), '采用原因标明选填');
          assert.equal(confirm().disabled, false, '预检通过、经办人已按本机记忆预填：不填原因也能确认');
          sb.change(operator(), '王工');
          adoptAnswer = stale;
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.map(body => body.input), [{ declared_operator: '王工' }], '不带 confirm，不填原因就不带原因');
          assert.equal(store.writes.length, 0, '明确被拒：不写经办人记忆');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await preview(tok('2'));
          adoptAnswer = timeout;
          sb.click(confirm());
          await sb.turns();
          assert(dialog().textContent.includes('重试核对上次结果'));
          assert.equal(store.writes.length, 0, '结果未知：不写经办人记忆');
          adoptAnswer = () => committed;
          sb.click(btnIn(sb, '重试核对上次结果', dialog()));
          await sb.turns();
          sameJson(store.writes, ['王工'], '确收后用冻结的经办人写一次');
          assert(dialog().textContent.includes('已确认：本次生成第 4 版正式计划') && dialog().textContent.includes('未填写，系统已自动记录采用说明')
            && dialog().textContent.includes('王工'), '结果如实显示：原因没填、经办人是这次提交的');
          sb.click(btnIn(sb, '完成', dialog()));
          await sb.turns();
          sb.click(btnIn(sb, '采用前核对'));
          await preview(tok('3'));
          assert.equal(operator().value, '王工', '重新开窗读一次记忆初值');
          store.failWrite = true;
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.at(-1).input, { declared_operator: '王工' });
          assert(dialog().textContent.includes('已确认') && !dialog().textContent.includes('重试核对上次结果'), '记忆写不进去：已确认的命令照常是已确认');
          assert(dialog().textContent.includes('本机经办人记忆无法写入，下次仍需手填。'), '记忆写不进去只提示');
          unsubscribe();
          m.unmount();
        }

        // ② 试调采用：没有同意勾选，不填原因也能确认；结果未知不写记忆，确收后写一次。
        {
          const S1 = ref(1511), DR = ref(1512), PLAN = ref(1513);
          const previews = [], adopts = [];
          let adoptAnswer = null, keySeq = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const store = memoryStore(sb, '李工');
          const data = { scenario_ref: S1, draft_ref: DR, name: '试调方案', task_count: 5, scenario_task_count: 5, baseline: { plan_ref: PLAN, version: 1 }, tasks: [], unplanned_operations: [], comparison: { preparation_common: { closed_out_operations: [] } } };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => { adopts.push(body); return adoptAnswer(); },
            },
            'WorkbenchTerms.js': { handler: '经办人' },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkbenchHandlerMemory.js', 'shared/session/command-session.js', 'RunAdoptionAPI.js',
            'TrialAdoptionAPI.js', 'TrialAdoptionControls.jsx', 'TrialAdoptionState.js', 'TrialAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { TrialAdoptionAction } = getMod('TrialAdoptionAction.jsx');
          const m = sb.mount(R.createElement(TrialAdoptionAction, { data, disabled: false, onAdopted() {}, onNavigate() {} }));
          const dialog = () => sb.document.find(n => n.attributes && (n.attributes['data-modal'] === '确认正式采用试调方案' || n.attributes['data-modal'] === '试调方案采用结果'));
          sb.click(btnIn(sb, '采用方案'));
          await sb.turns();
          previews.at(-1).resolve({ scenario_ref: S1, draft_ref: DR, task_count: 5, scenario_task_count: 5, baseline: { plan_ref: PLAN, version: 1 },
            validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: tok('t'), expires_at: null, capabilities: { 'trial.scenario.adopt': true }, blocked_reasons: [] } });
          await sb.turns();
          assert.equal(checkbox(dialog()), null, '试调采用窗没有同意勾选');
          assert.equal(btnIn(sb, '确认正式采用', dialog()).disabled, false, '不填原因也能确认');
          adoptAnswer = timeout;
          sb.click(btnIn(sb, '确认正式采用', dialog()));
          await sb.turns();
          assert.equal(store.writes.length, 0, '结果未知：不写经办人记忆');
          adoptAnswer = () => ({ ok: true, result: 'committed', receipt_ref: 'b'.repeat(32), data: { scenario_ref: S1, draft_ref: DR, official_plan: { plan_ref: ref(1514), version: 2 }, row_count: 5 } });
          sb.click(btnIn(sb, '重试核对上次结果', dialog()));
          await sb.turns();
          sameJson(adopts.map(body => body.input), [{ declared_operator: '李工' }, { declared_operator: '李工' }], '不带 confirm，结果未知按原键原输入核对');
          sameJson(store.writes, ['李工'], '确收后写一次');
          assert(dialog().textContent.includes('未填写，系统已自动记录采用说明'), '结果如实说明原因没填');
          unsubscribe();
          m.unmount();
        }

        // ③ 定额校准采用：开窗即自动预检（预检不带填写）；改原因不撤预检；没有同意勾选；确收后写记忆，宿主按该次回执重读：
        //    重读失败窗口保持、显示已确认结果与「刷新保存结果」，回执窗的刷新只重读不重提交，读到就关窗并留可关闭的成功提示；
        //    重读等待期间换了所选模板，旧窗口晚到的重读结果不关窗、不落页面。
        {
          const TPL = ref(1521), TPL2 = ref(1525);
          const row = { template_operation_ref: TPL, template_revision: 1, template_snapshot: tok('v'), part_ref: ref(1522), part_no: 'P-1521', part_name: '轴',
            sequence: 10, operation_label: '车削', source: 'internal', old_unit_hours: 2, suggested_unit_hours: 1.5, sample_count: 5, eligible_sample_count: 5,
            candidate_count: 5, excluded_count: 0, sample_refs: [], sample_revisions: [], exclusion_reasons: [], method_version: 'm1' };
          const previewOf = token => ({ template_operation_ref: TPL, suggestion: row, generated_at: '2026-10-10T08:00:00', samples: [], latest_adoption: null,
            effect_scope: 'future_template_use_only', validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: token, expires_at: null, capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } });
          const previews = [], adopts = [], rereads = [], commits = [];
          let keySeq = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const store = memoryStore(sb, '张工');
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: (path, body) => new Promise((resolve, reject) => { previews.push({ body, resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => {
                adopts.push(body);
                return { ok: true, result: 'committed', receipt_ref: String(adopts.length).repeat(32), data: { template_operation_ref: TPL, adoption_ref: ref(1523),
                  old_unit_hours: 2, new_unit_hours: 1.5, template_revision_before: 1, template_revision_after: 2, adopted_at: '2026-10-10T08:01:00',
                  declared_operator: body.input.declared_operator, application_operator: 'local', reason: body.input.reason || '采用实绩中位数校准定额' } };
              },
            },
            'ResourceControls.jsx': controlsStub(R),
            'CalibrationControls.jsx': { text: String, amount: String, unitHours: value => value + ' 小时' },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { outcomes: { stale: '已过期', done: (action, message) => action + '已完成。' + message } },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'WorkbenchHandlerMemory.js', 'shared/session/command-session.js', 'CalibrationAPI.js',
            'RunAdoptionAPI.js', 'CalibrationAdoptionAPI.js', 'CalibrationAdoptionControls.jsx', 'CalibrationAdoptionState.js', 'CalibrationAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { CalibrationAdoptionAction } = getMod('CalibrationAdoptionAction.jsx');
          // 宿主的暂存读取：每次调用登记一笔，由测试决定读到（交回 commit）还是失败。
          // 同真实宿主（CalibrationWorkspace.stageRefresh）：落页面时所选模板已换就不落、交回 false。
          let hostSelected = TPL;
          const onStageRefresh = () => {
            const target = hostSelected;
            return new Promise((resolve, reject) => {
              rereads.push({ resolve: () => resolve({ inScope: true, commit: () => { if (hostSelected !== target) return false; commits.push(rereads.length); return true; } }), reject });
            });
          };
          const props = selected => ({ selected, detail: { suggestion: { ...row, template_operation_ref: selected }, samples: [] }, loading: false, stale: false, onStageRefresh });
          const m = sb.mount(R.createElement(CalibrationAdoptionAction, props(TPL)));
          const modal = title => sb.document.find(n => n.attributes && n.attributes['data-modal'] === title);
          const dialog = () => modal('预检并采用模板定额');
          const action = () => sb.document.find(n => n.attributes && n.attributes['data-calibration-adoption'] === 'true');
          const dismiss = () => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '关闭采用提示');
          sb.click(btnIn(sb, '预检采用'));
          await sb.turns();
          assert.equal(previews.length, 1, '开窗即自动预检');
          sameJson(previews[0].body, {}, '预检不带原因与经办人');
          previews[0].resolve(previewOf(tok('c')));
          await sb.turns();
          assert.equal(checkbox(dialog()), null, '校准采用窗没有同意勾选');
          assert.equal(dialog().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人').value, '张工', '经办人按本机记忆预填');
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), '按完工记录核定');
          await sb.turns();
          assert.equal(previews.length, 1, '改原因不重新预检');
          assert.equal(btnIn(sb, '确认采用', dialog()).disabled, false, '改原因不撤预检，照样可确认');
          sb.click(btnIn(sb, '确认采用', dialog()));
          await sb.turns();
          sameJson(adopts.map(body => [body.write_token, body.input]), [[tok('c'), { reason: '按完工记录核定', declared_operator: '张工' }]], '采用请求带这次的填写，不带 confirm');
          sameJson(store.writes, ['张工'], '确收后写一次经办人记忆');
          assert.equal(rereads.length, 1, '确收后宿主按该次回执重读一次');
          assert(modal('模板采用结果'), '重读期间窗口显示已确认的结果');
          rereads[0].reject(Object.assign(new Error('模板列表读取失败'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          await sb.turns();
          const receipt = modal('模板采用结果');
          assert(receipt && receipt.textContent.includes('模板列表读取失败') && receipt.textContent.includes('已保存成功，但校准列表和所选模板还没刷新到最新'), '重读失败：窗口保持，显示已确认结果与失败原因');
          assert.equal(dismiss(), null, '重读失败：操作区没有成功提示');
          sb.click(btnIn(sb, '刷新保存结果', receipt));
          await sb.turns();
          assert.equal(rereads.length, 2, '回执窗的刷新只重读');
          assert.equal(adopts.length, 1, '回执窗的刷新不重提交');
          rereads[1].resolve();
          await sb.turns();
          assert.equal(modal('模板采用结果'), null, '读到并落到页面：关窗');
          sameJson(commits, [2], '这次重读落到了页面');
          assert(dismiss() && action().textContent.includes('采用已完成。新定额 1.5 小时，以后仍可继续修订'), '操作区留下可关闭的成功提示');
          sb.click(dismiss());
          await sb.turns();
          assert(dismiss() === null && !action().textContent.includes('采用已完成。'), '成功提示可以关掉');
          // 旧窗口晚到的重读：再采用一次，重读等待期间换了所选模板，晚到的读取不落页面、不关窗。
          sb.click(btnIn(sb, '预检采用'));
          await sb.turns();
          previews.at(-1).resolve(previewOf(tok('d')));
          await sb.turns();
          sb.click(btnIn(sb, '确认采用', dialog()));
          await sb.turns();
          sameJson(adopts.at(-1).input, { declared_operator: '张工' }, '不填原因就不带原因');
          assert.equal(rereads.length, 3);
          hostSelected = TPL2;
          m.render(R.createElement(CalibrationAdoptionAction, props(TPL2)));
          await sb.turns();
          rereads[2].resolve();
          await sb.turns();
          sameJson(commits, [2], '换了所选模板：晚到的重读不落页面');
          assert(modal('模板采用结果'), '晚到的重读不关窗');
          assert.equal(dismiss(), null, '晚到的重读不给成功提示');
          unsubscribe();
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_f0_write_basis_ledger_and_guarded_run_primitives():
    """写入依据原语（write-basis.js）与受守卫读取（useGuardedRun）：真实 useCommand、useWriteBasis、useGuardedRun 挂在同一宿主上。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const sent = [], outcomes = [];
        let leaves = 0, keySeq = 0;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
          'WorkbenchGuards.js': { confirmLeave: async () => { leaves++; return true; } },
        };
        const getMod = sb.load(['shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js']);
        const { useWriteBasis } = getMod('shared/session/write-basis.js');
        const stubArrive = require('./tests/_support/command_stub.cjs').arrive;
        const { useCommand } = getMod('shared/session/command-session.js');
        const { useGuardedRun, usePublishedPreview } = getMod('shared/session/preview-session.js');
        const api = {
          command: async (kind, action, ref, body) => {
            sent.push({ request_key: body.request_key, write_token: body.write_token });
            const next = outcomes.shift();
            if (next) throw next;
            return { result: 'committed', receipt_ref: 'r' };
          },
        };
        const staleError = () => Object.assign(new Error('写票已过期'), { code: 'stale_write', status: 409, confirmedUncommitted: true });
        const timeoutError = () => Object.assign(new Error('保存超时'), { code: 'timeout', confirmedUncommitted: false });
        // 模拟读取在交出时（read() 造出时）登记到达，与生产上传输出口登记同一时机。
        const read = (label, token) => sb.arrive({ label, write_context: { write_token: token } });
        const tokenOf = item => item.write_context.write_token;
        const act = fn => sb.ctx.ReactDOM.flushSync(fn);
        let live = null;
        const frames = [];
        // 编辑器：草稿依据取开窗时的现值，能否提交只问持有者。
        function Editor({ basis, command }) {
          const [base] = R.useState(() => basis.current);
          return R.createElement('button', {
            'data-save': base.label, disabled: !basis.usable(tokenOf(base)),
            onClick: () => command.submit('basis', 'save', 'subject', base.write_context, { label: base.label }),
          }, '保存');
        }
        function Host({ source, open }) {
          const command = useCommand(api);
          const basis = useWriteBasis(command.ledger, source);
          const guarded = useGuardedRun({ intent: command, guardOwner: 'basis-g', getSubject: () => 'subject' });
          const preview = usePublishedPreview({ intent: command, guardOwner: 'basis-g', getSubject: () => 'subject', tokenOf });
          live = { command, basis, guarded, preview };
          frames.push({ label: basis.current && basis.current.label, failed: basis.loadFailed });
          return R.createElement('div', null,
            R.createElement('span', {
              'data-basis': basis.current ? basis.current.label : '',
              'data-usable': String(Boolean(basis.current) && basis.usable(tokenOf(basis.current))),
            }),
            open ? R.createElement(Editor, { basis, command }) : null);
        }
        const shown = () => sb.document.find(n => n.attributes && 'data-usable' in n.attributes).attributes;
        const saveBtn = () => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['data-save'] !== undefined) || null;
        const host = (source, open) => R.createElement(Host, { source, open });

        // ① 关窗重开仍锁：明确过期拒绝登记的是所发写票；清反馈、关窗再开都从持有者取回同一份旧读取，仍然锁住。
        const A1 = read('A1', tok('a'));
        const m = sb.mount(host(A1, true));
        const ledgerAtMount = live.command.ledger;
        assert.equal(saveBtn().disabled, false, '①: 初读 A1 的票可以发起写入');
        outcomes.push(staleError());
        sb.click(saveBtn());
        await sb.turns();
        sameJson(sent.map(row => row.write_token), [tok('a')], '①: 提交带 A1 的票');
        assert.equal(live.command.stale, true);
        assert.equal(saveBtn().disabled, true, '①: 明确过期拒绝后依据 A1 的新提交立即被拦');
        assert.equal(act(() => live.command.reset()), true);
        assert.equal(live.command.stale, false, '①: 确认结果只清命令反馈');
        assert.equal(saveBtn().disabled, true, '①: 清反馈不恢复旧依据的提交资格');
        m.render(host(A1, false));
        assert(!saveBtn(), '①: 关窗后保存按钮随编辑器卸下');
        m.render(host(A1, true));
        assert.equal(saveBtn().disabled, true, '①: 关窗重开仍取到持有者里的 A1，仍然锁住');
        assert.equal(live.command.ledger, ledgerAtMount, '登记表随会话常驻，身份不变');

        // ② A→B→A：拒绝之后重新读回的资料即使带同一串票也是新的；同串票再被拒，拒绝前到达的读取一并失效。
        const A2 = read('A2', tok('a'));
        m.render(host(A2, false));
        assert.equal(shown()['data-usable'], 'true', '②: 拒绝之后到达的同串票新读取可用');
        m.render(host(A2, true));
        assert.equal(saveBtn().disabled, false, '②: 重开取到新依据 A2，可以提交');
        outcomes.push(staleError());
        sb.click(saveBtn());
        await sb.turns();
        sameJson(sent.map(row => row.write_token), [tok('a'), tok('a')]);
        assert.equal(saveBtn().disabled, true, '②: 同串票再次被拒后，拒绝前到达的 A2 也不能再写');
        m.render(host(read('A3', tok('a')), false));
        assert.equal(shown()['data-usable'], 'true', '②: 只比读取与拒绝的先后，不比票串新旧');

        // ③ 两个已读对象轮流供票：先读 D、再读 H（同串票），H 的票被拒后回到更早读到的 D 仍不可用，重读后才可用。
        act(() => live.command.reset());
        const D = read('D', tok('d')), H = read('H', tok('d'));
        m.render(host(D, false));
        m.render(host(H, true));
        assert.equal(saveBtn().attributes['data-save'], 'H');
        outcomes.push(staleError());
        sb.click(saveBtn());
        await sb.turns();
        m.render(host(D, false));
        assert.equal(shown()['data-basis'], 'D');
        assert.equal(shown()['data-usable'], 'false', '③: 回到拒绝前读到的 D 仍不能用同一张票写');
        m.render(host(read('D2', tok('d')), false));
        assert.equal(shown()['data-usable'], 'true', '③: 重读得到新对象才恢复');

        // 持有者：publish 立即成为 current；fail 置失败直到下一次 publish；source 换新对象，旧发布与失败标记在第一帧就失效。
        act(() => live.command.reset());
        const S1 = read('S1', tok('1')), P1 = read('P1', tok('2')), S2 = read('S2', tok('3'));
        m.render(host(S1, false));
        act(() => live.basis.publish(P1));
        assert.equal(shown()['data-basis'], 'P1', '子窗发布立即成为供给所有入口的现值');
        act(() => live.basis.fail());
        assert.equal(live.basis.current, P1, 'fail 不撤下已发布的读取');
        assert.equal(live.basis.loadFailed, true);
        assert.equal(shown()['data-usable'], 'false', '最近一次刷新失败时不能发起新写入');
        act(() => live.basis.publish(read('P2', tok('2'))));
        assert.equal(live.basis.loadFailed, false, '下一次 publish 清掉失败标记');
        act(() => live.basis.fail());
        frames.length = 0;
        m.render(host(S2, false));
        assert(frames.length >= 1);
        sameJson(frames.map(row => [row.label, row.failed]), frames.map(() => ['S2', false]), 'source 换新的第一帧起就不再用旧发布与旧失败标记');
        m.render(host(S1, false));
        assert.equal(live.basis.current, S1, '换回更早的对象时，已失效的发布不会复活');
        assert.equal(live.basis.loadFailed, false, '换回更早的对象时，已失效的失败标记不会复活');

        // ⑤ 预检等不经 runEntry 的拒绝由调用方登记实际送出的票；登记即让持有组件重渲染。
        const Q1 = read('Q1', tok('q'));
        m.render(host(Q1, false));
        assert.equal(shown()['data-usable'], 'true');
        await Promise.resolve().then(() => live.command.ledger.reject(tokenOf(Q1)));
        await sb.turns();
        assert.equal(shown()['data-usable'], 'false', '⑤: 预检拒绝登记后宿主随即重渲染并锁住');
        await Promise.resolve().then(() => {
          live.basis.publish(read('Q2', tok('r')));
          live.command.ledger.reject(tok('r'));
        });
        await sb.turns();
        assert.equal(shown()['data-basis'], 'Q2');
        assert.equal(shown()['data-usable'], 'false', '⑤: 先发布后拒绝（同一拍、尚未重渲染）：发布的读取仍算拒绝前到达');
        await Promise.resolve().then(() => live.basis.publish(read('Q3', tok('r'))));
        await sb.turns();
        assert.equal(shown()['data-usable'], 'true', '⑤: 拒绝之后发布的读取可用');

        // ⑥ keepIntent：保存超时后子窗重读成功并发布，但原键仍须可重放。
        const K1 = read('K1', tok('k'));
        m.render(host(K1, true));
        sent.length = 0;
        outcomes.push(timeoutError());
        sb.click(saveBtn());
        await sb.turns();
        assert.equal(live.command.unconfirmed, true);
        const frozenKey = live.command.frozen().requestKey;
        leaves = 0;
        let outcome = await live.guarded.run(async () => read('K2', tok('m')), { keepIntent: () => true, onCommit: item => live.basis.publish(item) });
        await sb.turns();
        assert.equal(outcome.status, 'committed');
        assert.equal(leaves, 1, '有未决命令时先确认离开');
        assert.equal(shown()['data-basis'], 'K2', '⑥: 新读取照常发布');
        assert.equal(live.command.unconfirmed, true, '⑥: keepIntent 为真时不放弃未决意图');
        assert.equal(live.command.frozen().requestKey, frozenKey);

        // ④ 未决重放后才收到拒绝：按原键原票重放，只登记冻结的那张票，不误伤之后发布的读取。
        outcomes.push(staleError());
        await live.command.replay();
        await sb.turns();
        sameJson(sent, [{ request_key: frozenKey, write_token: tok('k') }, { request_key: frozenKey, write_token: tok('k') }], '④: 重放沿用原键与原票');
        assert.equal(live.command.unconfirmed, false);
        assert.equal(live.command.ledger.usable(K1, tok('k')), false, '④: 冻结的原票被登记为拒绝');
        assert.equal(shown()['data-usable'], 'true', '④: 重放后才收到的拒绝不误伤之后发布的 K2');
        await live.guarded.run(async () => read('K3', tok('k')), { onCommit: item => live.basis.publish(item) });
        await sb.turns();
        assert.equal(shown()['data-usable'], 'true', '④: 拒绝之后发布的同串票新读取可用');

        // 受守卫读取失败不发布、不放弃未决意图，失败交给持有者；默认成功发布即放弃未决意图。
        m.render(host(live.basis.current, false));
        m.render(host(live.basis.current, true));
        outcomes.push(timeoutError());
        sb.click(saveBtn());
        await sb.turns();
        assert.equal(live.command.unconfirmed, true);
        outcome = await live.guarded.run(async () => { throw Object.assign(new Error('读取失败'), { status: 503 }); }, {
          onCommit: item => live.basis.publish(item), onError: () => live.basis.fail(),
        });
        await sb.turns();
        assert.equal(outcome.status, 'failed');
        assert.equal(live.command.unconfirmed, true, '读取失败不放弃未决意图');
        assert.equal(live.basis.loadFailed, true);
        assert.equal(shown()['data-basis'], 'K3');
        leaves = 0;
        outcome = await live.guarded.run(async () => read('K4', tok('n')), { onCommit: item => live.basis.publish(item) });
        await sb.turns();
        assert.equal(outcome.status, 'committed');
        assert.equal(leaves, 1);
        assert.equal(live.command.unconfirmed, false, '⑥: 默认成功发布即放弃未决意图');
        assert.equal(shown()['data-basis'], 'K4');
        assert.equal(live.basis.loadFailed, false);

        // 发布式预检建在受守卫读取之上：失败记 error，重跑一开始就撤下上次失败，成功才发布值。
        outcome = await live.preview.run(async () => { throw Object.assign(new Error('预检失败'), { status: 500 }); });
        await sb.turns();
        assert.equal(outcome.status, 'failed');
        assert.equal(live.preview.error.message, '预检失败');
        let releasePreview = null;
        const pendingPreview = live.preview.run(() => new Promise(resolve => { releasePreview = resolve; }));
        await sb.turns();
        assert.equal(live.preview.loading, true);
        assert.equal(live.preview.error, null, '预检重跑一开始就撤下上次失败');
        releasePreview({ preview_ref: 'preview-1', write_context: { write_token: tok('p') } });
        outcome = await pendingPreview;
        await sb.turns();
        assert.equal(outcome.status, 'committed');
        assert.equal(live.preview.value.preview_ref, 'preview-1');
        assert.equal(live.preview.valueRef.current, live.preview.value);
        assert.equal(live.preview.loading, false);
        m.unmount();

        // 测试替身的 ledger 就是真实 createBasisLedger 的产物，每个替身一张；替身模块的 arrive 与替身登记表同一时钟。
        const stubA = commandStub({}), stubB = commandStub({});
        const seen = stubArrive({});
        stubA.ledger.reject('stub-token');
        assert.equal(stubA.ledger.usable(seen, 'stub-token'), false);
        assert.equal(stubB.ledger.usable(seen, 'stub-token'), true, '替身之间不共用拒绝记录');
        assert.equal(stubA.ledger.usable(stubArrive({}), 'stub-token'), true, '替身登记拒绝之后交出的模拟读取可用');
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_fe1_published_preview_confirmability_and_read_arrival_at_transport_exit():
    """预检会话回答当前预检能否确认（确认被拒按票撤下、重检被明确否决撤下、发布结束旧反馈）；读取到达只在传输出口登记。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const err = (code, status, confirmedUncommitted, fields = []) => Object.assign(new Error(code), { code, status, confirmedUncommitted, fields });
        const staleError = () => err('stale_write', 409, true);
        const conflictError = () => err('constraint_conflict', 409, true);
        const fieldError = () => err('validation_error', 422, true, [{ path: 'reason', message: '原因太长' }]);
        const timeoutError = () => err('timeout', null, false);
        const serverError = () => err('request_failed', 500, false);
        const unavailableError = () => err('service_unavailable', 503, false);

        // 一、真实 useCommand + 真实 usePublishedPreview 挂在同一宿主上；命令在 API 边界作答，确认按钮与发送函数都只读预检会话的 value。
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const sent = [], outcomes = [];
          let keySeq = 0, leaves = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'WorkbenchGuards.js': { confirmLeave: async () => { leaves++; return true; } },
          };
          const getMod = sb.load(['shared/session/command-session.js', 'shared/session/preview-session.js']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { usePublishedPreview } = getMod('shared/session/preview-session.js');
          const { failure } = getMod('shared/contract/kit.js');
          const api = {
            command: async (kind, action, ref, body) => {
              sent.push({ request_key: body.request_key, write_token: body.write_token, preview_ref: body.input.preview_ref });
              const next = outcomes.shift();
              if (next) throw next;
              return { result: 'committed', receipt_ref: 'r' };
            },
          };
          const P = (previewRef, token) => ({ preview_ref: previewRef, write_context: { write_token: token } });
          const tokenOf = value => value.write_context.write_token;
          let live = null;
          const frames = [];
          function Host() {
            const command = useCommand(api);
            const preview = usePublishedPreview({ intent: command, guardOwner: 'fe1-g', getSubject: () => 'subject', tokenOf });
            live = { command, preview };
            frames.push({ rejection: command.rejection, value: preview.value });
            const confirm = () => command.submit('preview', 'confirm', 'subject', preview.value.write_context, { preview_ref: preview.value.preview_ref });
            return R.createElement('button', { 'data-confirm': '', disabled: preview.value === null, onClick: confirm }, '确认');
          }
          const confirmBtn = () => sb.document.find(n => n.tagName === 'BUTTON' && 'data-confirm' in n.attributes);
          const publish = async value => { const outcome = await live.preview.run(async () => value); await sb.turns(); return outcome; };
          const recheck = async problem => { const outcome = await live.preview.run(async () => { throw problem; }); await sb.turns(); return outcome; };
          const sentPairs = () => sent.map(row => [row.write_token, row.preview_ref]);
          const m = sb.mount(R.createElement(Host));
          assert.equal(live.command.rejection, null, '空闲时没有拒绝事件');

          // ① 确认被拒：命令会话交出 { writeToken, error }，实际送出的票就是当前预检的票 → 撤下；拒绝到达的第一帧起就看不到它。
          await publish(P('p1', tok('x')));
          assert.equal(confirmBtn().disabled, false);
          outcomes.push(staleError());
          frames.length = 0;
          sb.click(confirmBtn());
          await sb.turns();
          sameJson(sentPairs(), [[tok('x'), 'p1']]);
          const r1 = live.command.rejection;
          assert.equal(r1.writeToken, tok('x'), '①: rejection 带实际送出的票');
          assert.equal(r1.error.code, 'stale_write');
          assert.equal(live.command.revoked, true, '①: revoked 语义不变');
          assert.equal(live.command.stale, true, '①: stale 语义不变');
          assert.equal(live.preview.value, null, '①: 被拒的预检撤下');
          assert.equal(live.preview.valueRef.current, null);
          assert.equal(confirmBtn().disabled, true);
          assert(frames.some(row => row.rejection === r1), '①: 宿主渲染过带拒绝事件的帧');
          assert(frames.every(row => row.rejection === null || row.value === null), '①: 带拒绝事件的每一帧都已撤下被拒的预检');

          // ② 同串票不连坐：重检发布 P2（服务端复用票串 X）不受已处理的那笔拒绝影响；发布即结束上一笔拒绝反馈；确认真的发出 P2。
          await publish(P('p2', tok('x')));
          assert.equal(live.preview.value.preview_ref, 'p2', '②: 同串票的新预检留在发布处');
          assert.equal(live.command.rejection, null, '②: 发布新预检结束上一笔拒绝');
          assert.equal(live.command.phase, 'idle');
          assert.equal(live.command.stale, false, '②: 过期拒绝的反馈一并结束');
          outcomes.push(staleError());
          sb.click(confirmBtn());
          await sb.turns();
          sameJson(sentPairs(), [[tok('x'), 'p1'], [tok('x'), 'p2']], '②: P1 被拒后确实 POST 了 P2');
          assert.notEqual(live.command.rejection, r1, '每次明确终拒一个新对象');
          assert.equal(live.preview.value, null, '②: P2 被拒同样撤下');

          // ③ 同一命令上别的操作用另一张票被拒：不是当前预检的票，不撤。
          await publish(P('p3', tok('y')));
          outcomes.push(staleError());
          await live.command.submit('preview', 'other', 'subject', { write_token: tok('z') }, { preview_ref: 'other' });
          await sb.turns();
          assert.equal(live.command.rejection.writeToken, tok('z'));
          assert.equal(live.preview.value.preview_ref, 'p3', '③: 拒绝的不是当前预检的票，预检留着');

          // ④ 不是明确终拒就没有拒绝事件：可纠正的约束冲突、字段错误都不撤预检。
          for (const [name, make] of [['约束冲突', conflictError], ['字段错误', fieldError]]) {
            await publish(P('p4', tok('w')));
            outcomes.push(make());
            sb.click(confirmBtn());
            await sb.turns();
            assert.equal(live.command.phase, 'rejected');
            assert.equal(live.command.rejection, null, '④: ' + name + '不是明确终拒');
            assert.equal(live.command.revoked, false);
            assert.equal(live.preview.value.preview_ref, 'p4', '④: ' + name + '不撤预检');
          }
          // 无字段的 422 是明确终拒：拒绝事件带这次实发的票，按这张票撤下当前预检。
          await publish(P('p4b', tok('t')));
          outcomes.push(err('invalid_input', 422, true));
          sb.click(confirmBtn());
          await sb.turns();
          sameJson(sentPairs().at(-1), [tok('t'), 'p4b'], '④: 确认发出的是当前预检与它的票');
          const r4 = live.command.rejection;
          assert(r4, '④: 无字段 422 是明确终拒，命令会话交出拒绝事件');
          assert.equal(r4.writeToken, tok('t'), '④: 无字段 422 的拒绝事件带实发的票');
          assert.equal(r4.error.code, 'invalid_input');
          assert.equal(live.command.revoked, true);
          assert.equal(live.preview.value, null, '④: 无字段 422 终拒按实发票撤下预检');
          assert.equal(confirmBtn().disabled, true);

          // ⑤ 重检被否决即撤下、结果未知不撤：服务端对同一输入明确作答未通过（409、带字段的 422 等 confirmedUncommitted），
          //    或共同过期（含本地核出的 calibration_source_changed），撤下预检并保留这次的错误；500、503、超时、中止、晚到不撤。
          //    组件不传否决码清单，同一条规则对所有发布式预检生效。
          await publish(P('p5', tok('v')));
          assert.equal((await recheck(serverError())).status, 'failed');
          assert.equal(live.preview.value.preview_ref, 'p5', '⑤: 重检 500 保留上次预检');
          assert.equal(live.preview.error.code, 'request_failed');
          await recheck(unavailableError());
          assert.equal(live.preview.value.preview_ref, 'p5', '⑤: 重检 503 保留上次预检');
          await recheck(timeoutError());
          assert.equal(live.preview.value.preview_ref, 'p5', '⑤: 重检超时保留上次预检');
          const pending = live.preview.run(signal => new Promise((_, reject) => signal.addEventListener('abort', () => reject(new DOMException('读取已取消', 'AbortError')))));
          await sb.turns();
          sb.ctx.ReactDOM.flushSync(() => live.preview.cancel());
          assert.equal((await pending).status, 'superseded');
          await sb.turns();
          assert.equal(live.preview.value.preview_ref, 'p5', '⑤: 重检中止保留上次预检');
          let rejectLate = null;
          const late = live.preview.run(() => new Promise((_, reject) => { rejectLate = reject; }));
          await sb.turns();
          await publish(P('p5b', tok('v')));
          rejectLate(err('context_stale', 409, true));
          assert.equal((await late).status, 'superseded');
          await sb.turns();
          assert.equal(live.preview.value.preview_ref, 'p5b', '⑤: 已被后一次读取取代的重检晚到否决，不撤当前预检');
          assert.equal(live.preview.error, null);
          const sourceChanged = () => failure('模板、原定额或完工记录已变化，请点「刷新所选模板」后重新预检。', { code: 'calibration_source_changed' });
          for (const [name, make] of [['过期 409', () => err('context_stale', 409, true)], ['约束冲突 409', conflictError], ['带字段 422', fieldError], ['本地依据变化', sourceChanged]]) {
            await publish(P('p6', tok('u')));
            const problem = make();
            assert.equal((await recheck(problem)).status, 'failed');
            assert.equal(live.preview.value, null, '⑤: 重检' + name + '撤下预检');
            assert.equal(live.preview.valueRef.current, null);
            assert.equal(live.preview.error, problem, '⑤: 撤下保留这次的错误');
            assert.equal(confirmBtn().disabled, true);
          }
          await publish(P('p7', tok('u')));

          // ⑥ 以 null 发布是受守卫的交接，不算发布新预检，不结束拒绝反馈。
          outcomes.push(staleError());
          sb.click(confirmBtn());
          await sb.turns();
          const r6 = live.command.rejection;
          assert.equal(r6.writeToken, tok('u'));
          assert.equal((await publish(null)).status, 'committed');
          assert.equal(live.command.rejection, r6, '⑥: null 交接不清拒绝反馈');
          assert.equal(live.command.stale, true);

          // ⑦ 重放走冻结的原键与载荷，不依赖已发布预检：结果未知后重检被判旧撤下预检，重放仍按原键、原票、原载荷。
          await publish(P('p9', tok('s')));
          outcomes.push(timeoutError());
          sb.click(confirmBtn());
          await sb.turns();
          assert.equal(live.command.unconfirmed, true);
          assert.equal(live.command.rejection, null, '⑦: 结果未知不是拒绝');
          assert.equal(live.preview.value.preview_ref, 'p9');
          const frozen = live.command.frozen();
          leaves = 0;
          await recheck(staleError());
          assert.equal(leaves, 1, '⑦: 有未决命令时重检先确认离开');
          assert.equal(live.preview.value, null, '⑦: 未决期间重检被判旧照样撤下预检');
          assert.equal(live.command.unconfirmed, true, '⑦: 重检失败不放弃未决意图');
          await live.command.replay();
          await sb.turns();
          sameJson(sent.at(-1), { request_key: frozen.requestKey, write_token: tok('s'), preview_ref: 'p9' }, '⑦: 重放沿用冻结的原键、原票与载荷');
          assert.equal(live.command.phase, 'done');
          assert.equal(live.command.rejection, null, '成功之后没有拒绝事件');
          m.unmount();
        }

        // 二、读取到达只在传输出口登记：GET 与预检 POST 的成功信封登记，命令回执不登记；写入依据据此判断拒绝之后读回的同串票可用。
        {
          const sb = createSandbox({});
          sb.ctx.FormData = FormData;
          const methods = [];
          const envelopeBody = () => ({ ok: true, schema_version: 1, data: { write_context: { write_token: tok('e') } }, warnings: [],
            meta: { source: 'production', snapshot_ref: tok('s'), request_ref: 'a'.repeat(32), time_basis: 'factory_local', as_of: '2026-12-01T08:00:00' } });
          sb.ctx.fetch = async (url, init) => {
            methods.push(init.method + (init.body && JSON.parse(init.body).request_key ? ':command' : ''));
            const body = init.body && JSON.parse(init.body).request_key ? { ok: true, result: 'committed', receipt_ref: 'r' } : envelopeBody();
            return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } });
          };
          const getMod = sb.load(['shared/network/transport.js', 'shared/session/write-basis.js']);
          const T = getMod('shared/network/transport.js');
          const { createBasisLedger } = getMod('shared/session/write-basis.js');
          const ledger = createBasisLedger();
          const before = await T.read('/api/workbench/v1/fe1/detail', {});
          ledger.reject(tok('e'));
          const afterRead = await T.read('/api/workbench/v1/fe1/detail', {});
          const afterPreview = await T.preview('/api/workbench/v1/fe1/preview', { draft: 1 });
          const receipt = await T.command('/api/workbench/v1/fe1/command', { request_key: 'fe1-' + '1'.repeat(48), write_token: tok('e'), input: {} });
          sameJson(methods, ['GET', 'GET', 'POST', 'POST:command']);
          assert.equal(afterRead.data.write_context.write_token, tok('e'), '服务端复用同串票');
          assert.equal(ledger.usable(before, tok('e')), false, '拒绝之前到达的读取不能再用这张票');
          assert.equal(ledger.usable(afterRead, tok('e')), true, 'GET 成功信封在传输出口登记到达');
          assert.equal(ledger.usable(afterPreview, tok('e')), true, '预检 POST 与 GET 共用同一出口登记');
          assert.equal(ledger.usable(receipt, tok('e')), false, '命令回执不登记到达');
          assert.equal(ledger.usable({ data: {} }, tok('e')), false, '没经过读取出口的对象没有到达时刻');
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_s2_system_config_and_backup_rejection_survives_acknowledge_until_reread():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 真实的系统维护工作区、配置表单、备份清单与结果区：维护状态、读取和命令在 API 边界作答，其余走生产实现。
        const readyHost = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
        const cfgValues = { auto_backup_enabled: 'yes', auto_backup_interval_minutes: 60, auto_backup_cleanup_enabled: 'yes', auto_backup_keep_days: 7,
          auto_backup_cleanup_interval_minutes: 120, auto_log_cleanup_enabled: 'yes', auto_log_cleanup_keep_days: 30, auto_log_cleanup_interval_minutes: 180 };
        const emptyFilters = { query: '', type: '', status: '', level: '', file: '', start: '', end: '' };
        const recordContexts = { backups: { filters: emptyFilters, page: 1, selection: null }, logs: { filters: emptyFilters, page: 1, selection: null } };
        const rowKey = '1'.repeat(64), rowToken = tok('f'), createToken = tok('c'), cfgToken = tok('1');
        const backupRow = { key: rowKey, record_kind: 'backup_file', backup_ref: ref(5), filename: 'aps_backup_1.db', type: 'manual', status: 'unverified',
          size_bytes: 2048, time: '2026-10-12T08:00:00', summary: 'aps_backup_1.db', body: '', write_context: { write_token: rowToken } };
        const staleWrite = () => Object.assign(new Error('本页数据已过期，数据没有改动。请刷新页面后重试。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
        function maintenanceSandbox(answers) {
          const sb = createSandbox({});
          let keySeq = 0;
          sb.ctx.crypto = { getRandomValues: v => { v.fill(++keySeq); return v; } };
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': answers,
            'SystemRestoreStatus.js': { labels: { succeeded: '已完成' }, hostLabels: { ready: '就绪' } },
            'SystemRestorePanel.jsx': () => null,
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: controlsStub(R).ErrorBox, errorText: e => e.message },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-s2', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null }),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'SystemMaintenanceAPI.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceConfig.jsx', 'SystemMaintenanceWorkspace.jsx']);
          const { SystemMaintenanceWorkspace } = getMod('SystemMaintenanceWorkspace.jsx');
          const page = tab => R.createElement(SystemMaintenanceWorkspace, {
            tab, theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
            revision: 0, onChanged() {}, onReadSuspendedChange() {}, recordContexts, onRecordContext() {}, children: null,
          });
          const mount = tab => {
            const m = sb.mount(page(tab));
            return { ...m, switchTab: async next => { m.render(page(next)); await sb.turns(); } };
          };
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          return { sb, mount, button };
        }

        // 1. 系统配置：保存用 T1 被明确判过期，点「确认结果」只清反馈；没重读八项配置之前，表单和提交都不能再发 T1。
        {
          let hostReads = 0, cfgReads = 0, nextSave = null, heldHost = null;
          const saves = [];
          const { sb, mount, button } = maintenanceSandbox({
            host: async () => { hostReads++; if (heldHost) await heldHost; return { ...readyHost }; },
            read: async kind => {
              assert.equal(kind, 'config');
              cfgReads++;
              return sb.arrive({ data: { values: { ...cfgValues }, defaulted_fields: [], write_context: { write_token: cfgToken } } });
            },
            command: async (action, token, input, requestKey) => { saves.push({ action, token, requestKey }); return nextSave(); },
          });
          const m = mount('config');
          await sb.turns();
          const keepDays = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-auto_backup_keep_days');
          const form = () => sb.document.find(n => n.tagName === 'FORM');
          sb.change(keepDays(), '9');
          nextSave = () => { throw staleWrite(); };
          const hostReadsBeforeSave = hostReads;
          sb.submitForm(form());
          await sb.turns();
          sameJson(saves.map(s => s.token), [cfgToken], '第一次保存送出 T1');
          assert.equal(hostReads, hostReadsBeforeSave + 1, '被拒后只查了维护状态');
          const staleReason = '维护配置已变化，请先刷新最新配置并合并核对后再保存。';
          assert.equal(button('保存维护配置').attributes['data-reason'], staleReason, '明确过期拒绝后保存立即被拦');
          sb.click(button('确认结果'));
          await sb.turns();
          assert(!button('确认结果'), '「确认结果」清掉了本次命令反馈');
          assert.equal(cfgReads, 1, '拒绝与确认结果都没有重读八项配置');
          const save = button('保存维护配置');
          assert(save.disabled && save.attributes['data-reason'] === staleReason, '清掉反馈后仍不恢复 T1 的保存资格');
          assert(sb.document.body.textContent.includes('当前维护配置数据已过期'), '过期提示与刷新入口仍在');
          sb.submitForm(form());
          await sb.turns();
          assert.equal(saves.length, 1, '表单提交同样不再发 T1');
          // 离开配置页签再回来：同一读取身份复用已读到的那份配置，没有重读，仍不能保存。
          await m.switchTab('overview');
          await m.switchTab('config');
          assert.equal(cfgReads, 1, '切回配置页签没有重读');
          assert.equal(button('保存维护配置').attributes['data-reason'], staleReason, '离开再回来仍不恢复 T1 的保存资格');
          assert(keepDays().disabled, '依据被拒时表单锁定');
          // 重读八项配置：同一串票（事实 A→B→A 时服务端复用票串）在拒绝之后读回，就是新的依据。
          sb.click(button('刷新最新配置（保留草稿）'));
          await sb.turns();
          assert.equal(cfgReads, 2);
          assert(!keepDays().disabled, '重读配置后表单解锁');
          sb.change(keepDays(), '9');
          const reread = button('保存维护配置');
          assert(!reread.disabled && reread.attributes['data-reason'] === '', '重读配置后恢复保存资格');
          // 配置保存回执带回已保存的八项（后端 data.config）：确收后草稿的比较基线立即换成它，不再算未保存。
          const savedValues = { ...cfgValues, auto_backup_keep_days: 9 };
          nextSave = () => ({ kind: 'config', command: { ok: true, result: 'committed', receipt_ref: tok('r'), replayed: false, warnings: [],
            data: { config: { values: savedValues, stored_values: Object.fromEntries(Object.entries(savedValues).map(([k, v]) => [k, String(v)])), defaulted_fields: [] }, audit_persisted: true } } });
          assert(sb.document.body.textContent.includes('有未保存修改'), '保存前草稿有未保存修改');
          sb.submitForm(form());
          await sb.turns();
          sameJson(saves.map(s => s.token), [cfgToken, cfgToken], '重读后的同串票可以再保存');
          assert.notEqual(saves[1].requestKey, saves[0].requestKey, '被明确拒绝的保存已结束，新保存换新键');
          assert.equal(keepDays().value, '9', '保存确收后草稿保持已保存的值');
          assert(!sb.document.body.textContent.includes('有未保存修改'), '保存确收后按回执里的八项同步比较基线，不再算未保存');
          assert.equal(button('放弃草稿').disabled, true, '保存确收后没有可放弃的草稿');
          // 「确认结果」清掉反馈横幅（本工作台没接确收后的自动重读，相当于重读一直没落定）：已存基线稳在确收的八项，
          // 不退回保存前那次读取，不冒出假的未保存草稿；切走页签再回来，草稿按已存基线复位到的也是确收值。
          const savedNote = () => keepDays().parentNode.parentNode.textContent;
          sb.click(button('确认结果'));
          await sb.turns();
          assert(!button('确认结果'), '「确认结果」清掉了这次保存的反馈横幅');
          assert(!sb.document.body.textContent.includes('有未保存修改'), '清掉横幅后已存基线仍是确收的八项，没有假的未保存草稿');
          assert(savedNote().includes('已存值：9'), '清掉横幅后已存值仍是确收的 9 天：' + savedNote());
          assert.equal(button('放弃草稿').disabled, true, '清掉横幅后仍没有可放弃的草稿');
          await m.switchTab('overview');
          await m.switchTab('config');
          assert.equal(cfgReads, 2, '切回配置页签没有重读');
          assert.equal(keepDays().value, '9', '切走再回来草稿复位到确收的 9 天，不退回保存前读到的 7 天');
          assert(savedNote().includes('已存值：9'), '切走再回来已存值仍是确收的 9 天：' + savedNote());
          assert(!sb.document.body.textContent.includes('有未保存修改'), '切走再回来仍没有假的未保存草稿');
          // 配置没变（unchanged）的保存一到终态就放开执行锁，再按需查一次维护状态：那次只读查询挂着时结果区照常可确认，不显示“正在执行维护操作”。
          let releaseHost = null;
          heldHost = new Promise(resolve => { releaseHost = resolve; });
          nextSave = () => ({ kind: 'config', command: { ok: true, result: 'unchanged', receipt_ref: tok('u'), replayed: false, warnings: [],
            data: { config: { values: savedValues, stored_values: Object.fromEntries(Object.entries(savedValues).map(([k, v]) => [k, String(v)])), defaulted_fields: [] }, audit_persisted: false } } });
          const hostReadsBeforeUnchanged = hostReads;
          sb.submitForm(form());
          await sb.turns();
          assert.equal(saves.length, 3, '配置没改也照样发出这次保存');
          assert.equal(hostReads, hostReadsBeforeUnchanged + 1, '配置没变才再查一次维护状态');
          assert(sb.document.body.textContent.includes('配置没有变化，没有写入新的操作记录。'), '回执已到终态并显示在结果区');
          assert(sb.document.body.textContent.includes('正在查询维护状态'), '维护状态查询还挂着，由它自己的忙态提示');
          assert(button('确认结果'), '维护状态查询挂着时执行锁已放开，「确认结果」可用');
          assert(!sb.document.body.textContent.includes('正在执行维护操作'), '维护状态查询挂着时不再显示正在执行维护操作');
          heldHost = null; releaseHost();
          await sb.turns();
          assert(!sb.document.body.textContent.includes('正在查询维护状态'), '维护状态查询落定后忙态提示撤下');
          assert(!sb.document.body.textContent.includes('有未保存修改'), 'unchanged 回执带回的八项与草稿一致，仍没有未保存修改');
          m.unmount();
        }

        // 2. 系统备份：删除被明确判过期只锁这一文件行，新增被判过期锁这次清单的新增；「确认结果」不恢复资格，重新读取清单才恢复。
        //    文件命令不带 request_key；结果未知不是拒绝，按提交前定号的精确 job_ref 查询核对，不登记、不重放。
        {
          let hostReads = 0, nextCommand = null, lookupPhase = 'pending', heldHost = null;
          const listReads = [], commands = [], jobLookups = [];
          const { sb, mount, button } = maintenanceSandbox({
            host: async () => { hostReads++; if (heldHost) await heldHost; return { ...readyHost }; },
            read: async (kind, input) => {
              if (kind === 'logs') return sb.arrive({ meta: { snapshot_ref: tok('l'), as_of: '2026-10-12T08:00:00' }, data: { rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 } } });
              assert.equal(kind, 'backups');
              listReads.push({ ...input });
              return sb.arrive({ meta: { snapshot_ref: tok('s'), as_of: '2026-10-12T08:00:00' }, data: {
                rows: [{ ...backupRow }], sources: [], page: { number: 1, size: 10, total: 1, pages: 1 },
                capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' },
                create_context: { write_token: createToken } } });
            },
            lookupJob: async jobRef => {
              jobLookups.push(jobRef);
              if (lookupPhase === 'pending') {
                return { kind: 'not_recorded', host: readyHost, message: '外部维护记录里暂未查到这次操作，请稍后再次核对结果。' };
              }
              return {
                kind: 'file_operation', host: readyHost,
                operation: { job_ref: jobRef, action: 'delete', state: 'succeeded', state_label: '已完成', terminal: true, code: 'deleted', message: '已删除所选备份文件。', updated_at: '2026-10-12T08:01:00', audit_persisted: true, filename: backupRow.filename, note: '', history: [] },
              };
            },
            command: async (...args) => { commands.push(args); return nextCommand(); },
          });
          const m = mount('backups');
          await sb.turns();
          const openRow = () => { sb.click(sb.document.find(n => n.tagName === 'TR' && n.attributes['data-record-kind'] === 'backup_file')); };
          const confirm = async (opener, label) => {
            sb.click(button(opener));
            await sb.turns();
            const consent = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
            if (consent) sb.change(consent, undefined, true);
            sb.click(button(label));
            await sb.turns();
          };
          const listStale = '这份备份清单已过期，请先点「刷新清单」重新读取后再操作。';
          openRow();
          nextCommand = () => { throw staleWrite(); };
          const hostReadsBeforeDelete = hostReads;
          // 文件命令被明确拒绝（文件没变）也是一到终态就放开执行锁，再按需查一次维护状态：那次只读查询挂着时「确认结果」可用，不显示“正在执行维护操作”。
          let releaseHost = null;
          heldHost = new Promise(resolve => { releaseHost = resolve; });
          await confirm('删除备份', '确认删除');
          sameJson(commands.map(c => [c[0], c[1], c.length]), [['delete', rowToken, 3]], '删除送出该行的票，文件命令不带 request_key');
          assert.equal(hostReads, hostReadsBeforeDelete + 1, '被拒后只查了维护状态');
          assert(sb.document.body.textContent.includes('正在查询维护状态'), '文件命令被拒后的维护状态查询还挂着，由它自己的忙态提示');
          assert(button('确认结果'), '文件命令被拒后维护状态查询挂着时执行锁已放开，「确认结果」可用');
          assert(!sb.document.body.textContent.includes('正在执行维护操作'), '文件命令被拒后维护状态查询挂着时不再显示正在执行维护操作');
          heldHost = null; releaseHost();
          await sb.turns();
          assert(!sb.document.body.textContent.includes('正在查询维护状态'), '维护状态查询落定后忙态提示撤下');
          assert.equal(listReads.length, 1, '被拒后没有重读清单');
          sb.click(button('确认结果'));
          await sb.turns();
          assert(!button('确认结果'), '「确认结果」清掉了本次命令反馈');
          assert.equal(listReads.length, 1, '确认结果不重读备份清单');
          for (const label of ['删除备份', '恢复备份']) {
            const action = button(label);
            assert(action.disabled && action.attributes['data-reason'] === listStale, label + '：该行的票被拒后仍不能从原行取票');
          }
          assert.equal(sb.document.body.textContent.split(listStale).length - 1, 1, '该行的过期原因只说一次');
          assert.equal(button('新增备份').attributes['data-reason'], '', '新增依据属于清单的新增票，不受该行拒绝连坐');
          await confirm('新增备份', '确认新增');
          sameJson(commands.map(c => [c[0], c[1]]), [['delete', rowToken], ['create', createToken]]);
          sb.click(button('确认结果'));
          await sb.turns();
          const create = button('新增备份');
          assert(create.disabled && create.attributes['data-reason'] === listStale, '新增票被拒后仍不能从原清单取票');
          // 切到日志页签再回来：备份清单复用已读到的那次读取，没有重读，资格仍不恢复。
          await m.switchTab('logs');
          await m.switchTab('backups');
          assert.equal(listReads.length, 1, '切回备份页签没有重读清单');
          assert.equal(button('新增备份').attributes['data-reason'], listStale, '离开再回来仍不能从原清单取新增票');
          assert.equal(button('删除备份').attributes['data-reason'], listStale, '离开再回来仍不能从原行取票');
          // 重新读取清单：同一串票在拒绝之后读回，就是新的依据。
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新清单'));
          await sb.turns();
          assert.equal(listReads.length, 2);
          assert.equal(button('新增备份').attributes['data-reason'], '', '重读清单后恢复新增资格');
          openRow();
          assert.equal(button('删除备份').attributes['data-reason'], '', '重读清单后恢复该行的删除资格');
          assert.equal(button('恢复备份').attributes['data-reason'], '');
          // 结果未知：按提交前定号的精确 job_ref 查询核对，核对后该行的票没有被当成过期。
          nextCommand = () => { throw Object.assign(new Error('无法连接本机服务'), { code: 'timeout', status: null, confirmedUncommitted: false }); };
          await confirm('删除备份', '确认删除');
          sameJson(commands.map(c => [c[0], c[1], c.length]), [['delete', rowToken, 3], ['create', createToken, 3], ['delete', rowToken, 3]]);
          assert.equal(jobLookups.length, 1, '结果未知时按精确 job_ref 查询核对');
          assert.equal(jobLookups[0], commands[2][2].job_ref, '核对查询使用提交前生成的同一 job_ref');
          assert.equal(button('已核对维护记录').disabled, true, 'not_recorded 绝不是已核对终态');
          lookupPhase = 'terminal';
          sb.click(button('再次核对结果'));
          await sb.turns();
          assert.equal(button('已核对维护记录').disabled, false, '查得真实终态后解锁确认');
          sb.click(button('已核对维护记录'));
          await sb.turns();
          assert.equal(button('删除备份').attributes['data-reason'], '', '结果未知不是明确拒绝，不锁该行');
          assert.equal(commands.length, 3, '核对过程不重放文件命令');
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_page_refresh_and_retry_unlock_sidebar_only_when_remembered_place_moves():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 侧栏记忆只在用户真的挪动了记住的位置时解锁：读取失败后的重试按原范围、原页码纯重读，不解锁；
        // 「刷新」回到第 1 页并收起选中，原先不在第 1 页或有选中时才算挪动位置、才解锁，已在第 1 页且没有选中时原地刷新保锁。
        const unavailable = message => Object.assign(new Error(message), { status: 503, code: 'storage_failure', retryable: true });
        const byLabel = (sb, label) => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === label);
        const act = async (sb, fn) => { sb.ctx.ReactDOM.flushSync(fn); await sb.turns(); };
        const clickAndSettle = async (sb, el) => { sb.click(el); await sb.turns(); };

        // 1. 批次页：「刷新批次列表」与列表读取失败后的「刷新」。
        {
          let unlocks = 0, failNext = false, table = null, pager = null;
          const reads = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'BatchAPI.js': {
              listPage: async scope => {
                reads.push({ page: scope.page, snapshot_ref: scope.snapshot_ref });
                if (failNext) { failNext = false; throw unavailable('批次列表没有读出来。'); }
                return { meta: { source: 'production', snapshot_ref: tok(reads.length % 10) }, warnings: [],
                  data: { entities: [], page: { number: scope.page, size: 20, total: 30, pages: 2 },
                    create_context: { write_token: tok('n'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } };
              },
              detail: async () => { throw new Error('这个用例不读详情'); },
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: props => { pager = props; return null; } }),
            'ResourceForms.jsx': { SavedNotice: () => null, savedNotice: () => ({ message: '', issues: [] }) },
            'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {}, unlockSidebar() { unlocks++; } }) },
            'BatchTable.jsx': props => { table = props; return null; },
            'BatchDetail.jsx': () => null, 'BatchForms.jsx': () => null, 'BatchOperationEditor.jsx': () => null,
            'BatchMaterialEditor.jsx': () => null, 'BatchFiles.jsx': () => null, 'BatchWithdrawDialog.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/query.js', 'BatchContract.js', 'BatchWorkspace.jsx']);
          const { BatchWorkspace } = getMod('BatchWorkspace.jsx');
          const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: {}, onNav: null }));
          await sb.turns();
          assert.equal(reads.length, 1);
          await clickAndSettle(sb, byLabel(sb, '刷新批次列表'));
          assert.equal(reads.length, 2, '第 1 页刷新照常重读');
          assert.equal(unlocks, 0, '已在第 1 页时刷新不挪动记住的位置，保锁');
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 1, '翻页解锁');
          await clickAndSettle(sb, byLabel(sb, '刷新批次列表'));
          sameJson(reads.at(-1), { page: 1 }, '刷新回到第 1 页、换新读快照');
          assert.equal(unlocks, 2, '不在第 1 页时刷新挪回第 1 页，解锁');
          failNext = true;
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 3);
          assert.equal(table.error.code, 'storage_failure', '第 2 页读取失败，表格显示错误');
          await act(sb, () => table.onRetry());
          sameJson(reads.at(-1), { page: 2 }, '重试按原页码重读，丢掉旧读快照');
          assert.equal(table.error, null, '重读成功后错误撤下');
          assert.equal(unlocks, 3, '读取失败后的重试不是用户改位置，不解锁');
          m.unmount();
        }

        // 2. 零件工艺列表：「刷新工艺列表」与列表读取失败后的「刷新」；当前页零件的 ref 集合复用后，勾选提示、表头取消全选与快照发布照旧。
        {
          let unlocks = 0, failNext = false, pager = null;
          const reads = [], snapshots = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const part = page => ({ ref: ref(800 + page), business_code: 'P-' + page, label: '零件 ' + page, issues: [],
            relationships: { operation_count: 1, pending_counts: {} }, workflow: { stage: 'route', route: { state: 'missing' }, source: { state: 'locked' }, hours: { state: 'locked' } } });
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': {
              listPage: async (kind, scope) => {
                reads.push({ page: scope.page, snapshot_ref: scope.snapshot_ref });
                if (failNext) { failNext = false; throw unavailable('零件工艺没有读出来。'); }
                return { meta: { source: 'production', snapshot_ref: tok(reads.length % 10) }, warnings: [],
                  data: { entities: [part(scope.page)], page: { number: scope.page, size: 20, total: 30, pages: 2 }, metrics: { counts: { total: 30, route: 0, source: 0, hours: 0, ready: 0 } },
                    create_context: { write_token: tok('n'), capabilities: {}, blocked_reasons: [] } } };
              },
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: ({ title, action }) => R.createElement('div', { 'data-empty': title || '' }, title, action) }),
            'ResourceTables.jsx': { Pager: props => { pager = props; return null; } },
            'ResourceTableHeader.jsx': () => null,
            'ResourceForms.jsx': { SavedNotice: () => null },
            'WorkbenchPageContext.jsx': { useSnapshot(value, enabled) { if (enabled) snapshots.push(value); }, usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
            'ProcessControls.jsx': () => null, 'ProcessFileActions.jsx': () => null, 'ProcessCollectionActions.jsx': () => null,
            'ProcessOpTypeMatchDialog.jsx': () => null, 'ProcessSupplierReassignDialog.jsx': () => null, 'ProcessDetail.jsx': () => null,
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'ProcessContract.js', 'ProcessReadView.js', 'ProcessWorkspace.jsx']);
          const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
          const m = sb.mount(R.createElement(ProcessWorkspace, { onCommitted() {} }));
          await sb.turns();
          assert.equal(reads.length, 1);
          await clickAndSettle(sb, byLabel(sb, '刷新工艺列表'));
          assert.equal(reads.length, 2, '第 1 页刷新照常重读');
          assert.equal(unlocks, 0, '已在第 1 页时刷新不挪动记住的位置，保锁');
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 1, '翻页解锁');
          await clickAndSettle(sb, byLabel(sb, '刷新工艺列表'));
          sameJson(reads.at(-1), { page: 1 }, '刷新回到第 1 页、换新读快照');
          assert.equal(unlocks, 2, '不在第 1 页时刷新挪回第 1 页，解锁');
          failNext = true;
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 3);
          const retry = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新');
          assert(retry, '第 2 页读取失败，表格给出重试入口');
          await clickAndSettle(sb, retry);
          sameJson(reads.at(-1), { page: 2 }, '重试按原页码重读，丢掉旧读快照');
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新'), '重读成功后错误撤下');
          assert.equal(unlocks, 3, '读取失败后的重试不是用户改位置，不解锁');
          const checkbox = label => sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === label);
          const selection = () => sb.document.find(n => n.tagName === 'B' && n.attributes['data-process-selection-count'] !== undefined).parentNode.textContent;
          sb.change(checkbox('选择 P-2'), '', true);
          await sb.turns();
          assert.equal(selection(), '已选 1 项', '勾的是当前页的零件，不提示非当前页');
          await act(sb, () => pager.onPage(1));
          assert.equal(selection(), '已选 1 项 · 含非当前页记录', '翻到别的页，提示勾选里含非当前页记录');
          sb.change(checkbox('全选当前页'), '', true);
          await sb.turns();
          assert.equal(selection(), '已选 2 项 · 含非当前页记录');
          sb.change(checkbox('全选当前页'), '', false);
          await sb.turns();
          assert.equal(selection(), '已选 1 项 · 含非当前页记录', '表头取消全选只去掉当前页的零件，别页的勾选留着');
          await clickAndSettle(sb, sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看 P-1'));
          assert.equal(snapshots.at(-1).read_view.entity_ref, ref(801), '打开的零件在当前页里，浏览位置带着它发布');
          m.unmount();
        }

        // 3. 系统维护记录：「刷新清单」。
        {
          let unlocks = 0, pager = null;
          const reads = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const logRow = { key: 'k'.repeat(16), type: 'runtime', status: 'recorded', level: 'INFO', file: 'aps.log', time: '2026-10-12T08:00:00',
            summary: '启动完成', body: '', content_truncated: false };
          sb.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': {
              blocked: () => '',
              read: async (kind, q) => {
                reads.push({ page: q.page, snapshot_ref: q.snapshot_ref });
                return { meta: { snapshot_ref: tok('m'), as_of: '2026-10-12T08:00:00' }, data: { rows: [logRow], sources: [], page: { number: q.page, size: 10, total: 15, pages: 2 } } };
              },
            },
            'SystemMaintenanceControls.jsx': { Button: controlsStub(R).Button, ErrorBox: controlsStub(R).ErrorBox, Confirm: () => null },
            'SystemRestoreStatus.js': { labels: {} },
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: props => { pager = props; return null; } }),
            'WorkbenchPageContext.jsx': { usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/paged-read.js', 'SystemMaintenanceRecords.jsx']);
          const { SystemMaintenanceRecords } = getMod('SystemMaintenanceRecords.jsx');
          const m = sb.mount(R.createElement(SystemMaintenanceRecords, {
            kind: 'logs', pageSize: 10, onPageSize() {}, revision: 0, active: true, onReadContext() {}, onNavigate() {},
            initialContext: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null },
            command: { locked: false, unconfirmedFile: null, ledger: getMod('shared/session/write-basis.js').createBasisLedger(), clearOutcome() {}, verifyUnconfirmedFile() {}, execute() {} },
          }));
          await sb.turns();
          const detailOpen = () => Boolean(sb.document.find(n => n.attributes && n.attributes['aria-label'] === '日志详情'));
          assert.equal(reads.length, 1);
          await clickAndSettle(sb, byLabel(sb, '刷新清单'));
          assert.equal(reads.length, 2, '第 1 页刷新照常重读');
          assert.equal(unlocks, 0, '已在第 1 页且没有选中记录时刷新不挪动记住的位置，保锁');
          await clickAndSettle(sb, sb.document.find(n => n.tagName === 'TR' && n.textContent.includes('启动完成')));
          assert(detailOpen(), '选中一条记录打开详情');
          assert.equal(unlocks, 1, '选中记录解锁');
          await clickAndSettle(sb, byLabel(sb, '刷新清单'));
          assert(!detailOpen(), '刷新收起选中的记录');
          assert.equal(unlocks, 2, '有选中记录时刷新收起它，解锁');
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 3, '翻页解锁');
          await clickAndSettle(sb, byLabel(sb, '刷新清单'));
          sameJson(reads.at(-1), { page: 1, snapshot_ref: '' }, '刷新回到第 1 页、换新读快照');
          assert.equal(unlocks, 4, '不在第 1 页时刷新挪回第 1 页，解锁');
          await clickAndSettle(sb, byLabel(sb, '刷新清单'));
          assert.equal(unlocks, 4, '回到第 1 页后再刷新，保锁');
          m.unmount();
        }

        // 4. 资料总览：「刷新资料」与读取失败后的「刷新基础资料」（同一个刷新）。
        {
          let unlocks = 0, failList = false, table = null, pager = null, detail = null;
          const reads = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const rowRef = ref(9991);
          const row = { key: 'part:' + rowRef, ref: rowRef, domain: 'part', business_code: 'P-01', label: '主轴', status: 'attention', filled_fields: 2, checked_fields: 3,
            relation_count: 1, issue_count: 1, summary: '零件无有效模板工序', target: { view: 'process', context: { source: 'production', kind: 'part', entity_ref: rowRef } } };
          const overview = { stats: { entities: 1, issues: 1, affected: 1, relations: 1 }, domains: Array.from({ length: 8 }, () => ({ count: 0, attention: 0, unknown: 0 })) };
          sb.ctx.__wbStubs = {
            'ResourceControls.jsx': Object.assign(controlsStub(R), { MetricValue: ({ children }) => R.createElement('span', null, children) }),
            'MasterOverviewTable.jsx': {
              Table: props => { table = props; return R.createElement('div', { 'data-mo-rows': props.data.rows.length }); },
              Tabs: () => null,
              Pager: props => { pager = props; return null; },
            },
            'MasterOverviewDetail.jsx': props => { detail = props; return null; },
            'MasterOverviewAPI.js': {
              list: async (scope, page) => {
                reads.push({ page });
                if (failList) { failList = false; throw unavailable('资料总览没有读出来。'); }
                return { meta: { snapshot_ref: tok('m'), as_of: '2026-10-10T08:00:00' },
                  data: { rows: [row], overview, selected_detail: null, default_op_type_category: 'internal', page: { number: page, size: 20, total: 21, pages: 2 }, scope } };
              },
              detail: async (scope, selected, section, page) => ({ data: { entity: { domain: selected.domain, ref: selected.entity_ref }, scope, section, rows: [],
                counts: { issues: 0, relations: 0, fields: 0 }, page: { number: page, size: 10, total: 0, pages: 1 } } }),
              locate: async () => { throw new Error('这个用例不定位'); },
              export: async () => ({}),
            },
            'shared/network/transport.js': { saveBlob() {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() { unlocks++; } }) },
            'WorkbenchTerms.js': { data_as_of: s => s, download_started: s => s },
            'WorkbenchFormat.js': { dateTime: s => s },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'MasterOverviewContract.js', 'MasterOverviewWorkspace.jsx']);
          const { MasterOverviewWorkspace } = getMod('MasterOverviewWorkspace.jsx');
          const m = sb.mount(R.createElement(MasterOverviewWorkspace, { onNavigate() {}, initialContext: {} }));
          await sb.turns();
          const refresh = () => clickAndSettle(sb, byLabel(sb, '刷新资料'));
          assert.equal(reads.length, 1);
          await refresh();
          assert.equal(reads.length, 2, '第 1 页刷新照常重读');
          assert.equal(unlocks, 0, '已在第 1 页且没有打开详情时刷新不挪动记住的位置，保锁');
          await act(sb, () => table.onSelect(row, null));
          assert.equal(detail.selected.entity_ref, rowRef, '选中资料打开详情');
          assert.equal(unlocks, 1, '选中资料解锁');
          await refresh();
          assert.equal(detail.selected, null, '刷新收起详情');
          assert.equal(unlocks, 2, '详情开着时刷新收起它，解锁');
          await act(sb, () => table.onSelect(row, null));
          await act(sb, () => detail.onSection('relations'));
          await act(sb, () => detail.onPage(2));
          assert.equal([detail.section, detail.page].join('|'), 'relations|2', '详情停在相关项第 2 页');
          await act(sb, () => detail.onBack());
          assert.equal(unlocks, 6);
          assert.equal([detail.selected, detail.section, detail.page].join('|'), '|issues|1', '关掉详情把详情页签与页码复位到待维护项第 1 页');
          await refresh();
          assert.equal(unlocks, 6, '关掉详情后在第 1 页刷新：没有选中资料，页签与页码已复位，保锁');
          await act(sb, () => pager.onPage(2));
          assert.equal(unlocks, 7, '翻页解锁');
          await refresh();
          sameJson(reads.at(-1), { page: 1 }, '刷新回到第 1 页');
          assert.equal(unlocks, 8, '不在第 1 页时刷新挪回第 1 页，解锁');
          failList = true;
          await refresh();
          assert.equal(table.error.code, 'storage_failure', '第 1 页读取失败，清单显示错误');
          assert.equal(unlocks, 8, '已在第 1 页且没有打开详情时刷新保锁');
          await act(sb, () => table.onRetry());
          sameJson(reads.at(-1), { page: 1 });
          assert.equal(table.error, null, '重读成功后错误撤下');
          assert.equal(unlocks, 8, '第 1 页读取失败后的重试不挪动记住的位置，不解锁');
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_shard_a_route_raw_import_orthogonality_receipts_and_drawer_observer():
    """锁定分片 A 三组前端契约：ProcessRouteEntry 紧凑原文保真、共享导入正交状态与统一回执、WorkbenchDetailPanel 容器状态观测。"""
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. ProcessRouteEntry: 未编辑路线内容（含切换文本/逐行模式）时提交已存紧凑 route_raw；明确编辑后提交新文本。
        {
          const pRef = ref(9901), previewBodies = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const partRead = {
            meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: {
              ref: pRef, business_code: 'P-COMPACT', label: '轴',
              fields: { route_raw: '104面铣200钳工', route_parsed: 'yes', remark: '' },
              operations: [
                { ref: ref(9902), sequence: 104, label: '面铣', status: 'active' },
                { ref: ref(9903), sequence: 200, label: '钳工', status: 'active' },
              ],
              external_groups: [], issues: [], relationships: { batch_count: 0, operation_count: 2 },
              write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
            },
          };
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': {
              routePreview: async (_ref, body) => {
                previewBodies.push(body);
                return {
                  meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
                  data: {
                    can_confirm_route: true, normalized_input: body.route_raw,
                    counts: { operations: 2, recognized: 2, unknown: 0 }, diagnostics: [],
                    baseline: { operation_count: 2, external_group_count: 0, has_published_template: true },
                    changes: { added: [], removed: [], retained: [104, 200], text_corrected: [], same_sequence_changed: [] },
                    operations: [
                      { sequence: 104, op_type_name: '面铣', op_type_ref: ref(9910), source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '', issues: [], pending: null },
                      { sequence: 200, op_type_name: '钳工', op_type_ref: ref(9911), source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '', issues: [], pending: null },
                    ],
                    affected_groups: [],
                    write_context: { write_token: tok('t'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
                  },
                };
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } } }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', operation_sources: { internal: '自制', external: '外协' } },
            'ProcessStageEditor.jsx': {
              usePage: rows => ({ rows, page: { number: 1, size: 50, total: rows.length, pages: 1 }, setNumber() {} }),
              Pager: () => null, Groups: () => null, Review: () => null, Pending: () => null,
              advancedDetail: () => false,
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/preview-session.js', 'ProcessContract.js', 'ProcessRouteDraft.js', 'ProcessRouteEntry.jsx']);
          const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, runRefresh: fn => fn(), reset: () => true, clearRejection() {}, submit: async () => {} });
          const Host = () => R.createElement(ProcessRouteEntry, {
            basis: useWriteBasis(cmd.ledger, partRead), command: cmd, guardOwner: 'r-compact',
            onClose() {}, onDirty() {}, onReloadPart: async () => null, reloadingPart: false,
            settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, active: true, disabled: false, subjectRetired: false,
          });
          const m = sb.mount(R.createElement(Host));
          assert.equal(sb.document.find(n => n.tagName === 'TEXTAREA').value, '104: 面铣；200: 钳工');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
          await sb.turns(3);
          assert.equal(previewBodies[0].route_raw, '104面铣200钳工', '未编辑时预检提交已存紧凑 route_raw');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '逐行表格'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '整条录入'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
          await sb.turns(3);
          assert.equal(previewBodies.at(-1).route_raw, '104面铣200钳工', '模式切换投影不视为编辑，继续保真已存原文');
          sb.change(sb.document.find(n => n.tagName === 'TEXTAREA'), '104: 面铣\n200: 钳工');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
          await sb.turns(3);
          assert.equal(previewBodies.at(-1).route_raw, '104: 面铣\n200: 钳工', '用户明确编辑后提交新文本');
          // 编辑后再撤回为基线文本：无黏性 routeEdited，实时净差异归零后仍提交存量紧凑 route_raw
          sb.change(sb.document.find(n => n.tagName === 'TEXTAREA'), '104: 面铣；200: 钳工');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
          await sb.turns(3);
          assert.equal(previewBodies.at(-1).route_raw, '104面铣200钳工', '编辑后撤回原值，实时净差异归零仍保真存量紧凑 route_raw');
          m.unmount();
        }

        // 2. useImportFlow 单所有者一次结算 + 无消费导出清创 + BatchFiles 唯一预检按钮与回执窗保留 + ProcessFileActions / Calendar import。
        {
          let keySeq = 0;
          const closedRoute = [], committedRoute = [], closedBatch = [], committedBatch = [], closedCal = [], committedCal = [];
          const expiresAt = new Date(Date.now() + 600000).toISOString();
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(k, v) { this.fields.set(k, v); } get(k) { return this.fields.get(k); } };
          const xlsx = name => ({ name, size: 32, slice: () => ({ arrayBuffer: async () => new Uint8Array([80, 75, 3, 4]).buffer }) });
          const badTxt = { name: 'notes.txt', size: 12 };
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0'), types: { csv: 'text/csv', xlsx: 'application/xlsx' }, saveBlob() {} },
            'ProcessAPI.js': {
              filePreview: async () => ({
                warnings: [],
                data: {
                  kind: 'route', preview_ref: tok('p'), expires_at: expiresAt, can_confirm: true, instructions: '核对后确认。',
                  rows: [{ row: 2, business_code: 'P-1', errors: [] }],
                  summary: { new: 1, update: 0, unchanged: 0, delete: 0, rejected: 0 },
                  affected_groups: [{ ref: ref(9920) }],
                  write_context: { write_token: tok('p'), capabilities: { 'process_route_import.confirm': true }, blocked_reasons: [] },
                },
              }),
              command: async () => ({
                ok: true, result: 'committed', receipt_ref: tok('r'),
                warnings: [{ code: 'info', message: '已保留原外协设置。' }],
                data: { kind: 'route', rows: [], summary: { new: 1, update: 2, unchanged: 0 }, affected_refs: [] },
              }),
            },
            'BatchAPI.js': {
              importPreview: async () => ({
                warnings: [],
                data: {
                  preview_ref: tok('b'), expires_at: expiresAt, can_confirm: true, count: 2,
                  rows: [], deleted: [], warnings: [],
                  write_context: { write_token: tok('b'), capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] },
                },
              }),
              command: async () => ({
                ok: true, result: 'committed', receipt_ref: tok('c'),
                warnings: [{ code: 'operations_not_generated', message: '部分新批次工艺未齐，未自动生成工序。' }],
                data: { items: [{ result: 'committed' }, { result: 'unchanged' }], count: 2, deleted_count: 1, deleted_refs: [], mode: 'replace' },
              }),
            },
            'resource-api.js': {
              forNamespace: () => ({
                preview: async () => ({
                  warnings: [],
                  data: {
                    preview_ref: tok('k'), expires_at: expiresAt, can_confirm: true,
                    rows: [{ row: 2, errors: [], requires_confirmation: false }],
                    summary: { new: 2, update: 1, unchanged: 0, rejected: 0 },
                    write_context: { write_token: tok('k'), capabilities: { 'work_calendar.import': true }, blocked_reasons: [] },
                  },
                }),
                command: async () => ({
                  ok: true, result: 'committed', receipt_ref: tok('d'),
                  warnings: [{ code: 'cal_warn', message: '含假期排班。' }],
                  data: { rows: [], summary: { new: 2, update: 1, unchanged: 0 } },
                }),
              }),
            },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'ProcessFilePreview.jsx': {
              ProcessFilePreview: ({ groups, onGroups }) => R.createElement('button', { type: 'button', 'data-toggle-group': '1', onClick: () => onGroups(groups.length ? [] : [ref(9920)]) }, '解组:' + groups.length),
              ProcessFileReceipt: () => null,
            },
            'ResourceMaterialPreview.jsx': () => null,
            'BatchControls.jsx': { display: String, rawDateEntry: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g-orth', confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { download_started: String, batch_priorities: {}, ready_statuses: {}, batch_statuses: {}, due_date: String, plan_memberships: {} },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: e => e.message },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/session/preview-session.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'ResourceMaterialContract.js', 'CalendarFileContract.js',
            'ProcessFileActions.jsx', 'BatchContract.js', 'BatchFiles.jsx', 'ResourceMaterialActions.jsx',
          ]);
          const shellMod = getMod('shared/ui/ImportDialogShell.jsx');
          const flowMod = getMod('shared/session/useImportFlow.js');
          assert.equal(shellMod.ImportDialogShell, undefined, 'ImportDialogShell 无生产消费的聚合导出已移除');
          assert.equal(flowMod.SINGLE_FILE_MESSAGE, undefined, 'useImportFlow 停止导出无消费的 SINGLE_FILE_MESSAGE');
          assert.equal(flowMod.detectUploadFormat, undefined, 'useImportFlow 停止导出无消费的 detectUploadFormat');
          assert.equal(flowMod.checkSingleFile, undefined, 'useImportFlow 停止导出无消费的 checkSingleFile');
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          const { BatchFiles } = getMod('BatchFiles.jsx');
          const { ResourceFileActionFlow } = getMod('ResourceMaterialActions.jsx');
          const CalendarFile = getMod('CalendarFileContract.js').default;
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);

          // 2a. ProcessFileActions 正交验证 + 单所有者只触发一次 onCommitted（不暗自追加 onClose）
          const mP = sb.mount(R.createElement(ProcessFileActions, {
            kind: 'route', mode: 'import', request: { refs: [], scope: {}, snapshot_ref: tok('s'), page_size: 20 }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
            onClose: done => closedRoute.push(done), onCommitted: receipt => committedRoute.push(receipt),
          }));
          const pickInto = files => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files, value: '' }, currentTarget: input }));
          };
          pickInto([xlsx('route.xlsx')]);
          sb.click(btn('开始预检'));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.attributes['data-toggle-group'] === '1'));
          assert(sb.document.body.textContent.includes('解组:1'));
          sb.click(btn('CSV (.csv)'));
          assert(sb.document.body.textContent.includes('解组:1') && Boolean(btn('确认导入')), '切换模板格式保留预检与解组勾选');
          pickInto([xlsx('a.xlsx'), xlsx('b.xlsx')]);
          assert(sb.document.body.textContent.includes('一次只能上传一个文件。') && sb.document.body.textContent.includes('解组:1') && Boolean(btn('确认导入')));
          pickInto([badTxt]);
          assert(sb.document.body.textContent.includes('请选择 CSV 或 XLSX 文件。') && sb.document.body.textContent.includes('解组:1') && Boolean(btn('确认导入')));
          sb.click(btn('确认导入'));
          await sb.turns(3);
          assert.equal(committedRoute.length, 1, 'useImportFlow 对同一回执只触发唯一一次 onCommitted');
          assert.equal(closedRoute.length, 0, 'useImportFlow 不再在 onCommitted 后暗自追加 onClose');
          assert.equal(committedRoute[0].data.summary.new, 1);
          assert.equal(committedRoute[0].data.summary.update, 2);
          mP.unmount();

          // 2b. BatchFiles 首次选文件唯一预检按钮 + 确认后只发一次 onCommitted、保留回执窗展示汇总
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useSnapshotTicket } = getMod('shared/session/query.js');
          const batchScope = {};
          const BatchHost = () => {
            const command = useCommand(sb.ctx.__wbStubs['BatchAPI.js']);
            const ticket = useSnapshotTicket(tok('s'), async () => tok('s'));
            return R.createElement(BatchFiles, { mode: 'import', scope: batchScope, selected: [], ticket, command,
              onClose: done => closedBatch.push(done), onCommitted: receipt => committedBatch.push(receipt) });
          };
          const mB = sb.mount(R.createElement(BatchHost));
          pickInto([xlsx('batches.xlsx')]);
          await sb.turns(2);
          assert(Boolean(btn('开始预检')) && !btn('重新预检'), 'BatchFiles 首次选文件仅显示唯一「开始预检」按钮，无重复「重新预检」');
          sb.click(btn('开始预检'));
          await sb.turns(3);
          assert(Boolean(btn('重新预检')) && Boolean(btn('确认导入')), '已有预检时提供「重新预检」与「确认导入」');
          pickInto([badTxt]);
          assert(sb.document.body.textContent.includes('请选择 .xlsx 格式的 Excel 文件。') && Boolean(btn('确认导入')), 'BatchFiles 误选非法后缀保留原预检');
          sb.click(btn('确认导入'));
          await sb.turns(3);
          assert.equal(committedBatch.length, 1, 'BatchFiles 确收只触发唯一一次 onCommitted');
          assert.equal(closedBatch.length, 0, 'BatchFiles 回执窗保持打开，不自动触发 onClose');
          assert(sb.document.body.textContent.includes('写入 1 个批次') && sb.document.body.textContent.includes('清除 1 个批次') && sb.document.body.textContent.includes('不变 1 个批次'));
          sb.click(btn('关闭'));
          await sb.turns(2);
          assert.equal(closedBatch.length, 1, '手动点击关闭走 requestClose 一次收口');
          mB.unmount();

          // 2c. ResourceFileActionFlow (Calendar import) -> 单所有者只发一次 onCommitted（不暗自追加 onClose）
          const mC = sb.mount(R.createElement(ResourceFileActionFlow, {
            mode: 'import', request: { refs: [], scope: {} }, contract: CalendarFile.create('work_calendar'), settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
            onClose: done => closedCal.push(done), onCommitted: receipt => committedCal.push(receipt),
          }));
          pickInto([xlsx('cal.xlsx')]);
          sb.click(btn('开始预检'));
          await sb.turns(3);
          sb.click(btn('确认导入'));
          await sb.turns(3);
          assert.equal(committedCal.length, 1, 'ResourceFileActionFlow 确收只触发唯一一次 onCommitted');
          assert.equal(closedCal.length, 0, 'ResourceFileActionFlow 不再暗自追加 onClose');
          assert.equal(committedCal[0].data.summary.new, 2);
          assert.equal(committedCal[0].data.summary.update, 1);
          mC.unmount();
        }

        // 3. WorkbenchDetailPanel 接共享并排预算（shared/ui/detail-stack.js）：容器内容宽 < --wb-main-min + --wb-detail-w + 实际 column-gap 时堆叠，
        //    从容器计算样式读；同一次挂载提交里的滚入判断已是实测堆叠；ResizeObserver 维护 data-detail-stacked，卸载清理。
        {
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = { 'ResourceControls.jsx': controlsStub(R) };
          // 沙盒没有样式表：按 00-tokens.css 与 .wb-detail-layout 给出并排预算 token、两栏间距与（为 0 的）边框内边距的计算值。
          const tokens = { '--wb-main-min': '720px', '--wb-detail-w': '320px' };
          let box = { columnGap: '16px', borderLeftWidth: '0px', borderRightWidth: '0px', paddingLeft: '0px', paddingRight: '0px' };
          sb.ctx.getComputedStyle = () => ({ getPropertyValue: name => tokens[name], ...box });
          const getMod = sb.load(['WorkbenchDetailPanel.jsx']);
          const { WorkbenchDetailPanel } = getMod('WorkbenchDetailPanel.jsx');
          const layout = sb.document.body.appendChild(sb.document.createElement('div'));
          layout.className = 'wb-detail-layout';
          layout._rect = { top: 0, left: 0, bottom: 500, right: 1055, width: 1055, height: 500 };
          const proto = Object.getPrototypeOf(layout), scrollIntoView = proto.scrollIntoView, scrolled = [];
          proto.scrollIntoView = function () { scrolled.push(this); };
          const root18 = sb.ctx.ReactDOM.createRoot(layout);
          sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(WorkbenchDetailPanel, { title: '详情', detailKey: 'k1', onClose() {} }, '内容')));
          proto.scrollIntoView = scrollIntoView;
          assert.equal(layout.getAttribute('data-detail-stacked'), 'true', '容器宽 1055px < 并排预算 1056px（720 + 320 + 16），初测为堆叠');
          assert.equal(scrolled.length, 1, '标题已在视口内，仍按同一次挂载提交里的实测堆叠把抽屉滚到顶部');
          assert.equal(sb.ctx.__resizeObservers.length, 1);
          layout._rect = { top: 0, left: 0, bottom: 500, right: 1056, width: 1056, height: 500 };
          sb.ctx.__resizeObservers[0].trigger();
          assert.equal(layout.getAttribute('data-detail-stacked'), 'false', '容器宽到 1056px 后 ResizeObserver 切回并排');
          sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          assert.equal(layout.getAttribute('data-detail-stacked'), null, '卸载后清理 data-detail-stacked');
          assert.equal(sb.ctx.__resizeObservers[0]._disconnected, true, '卸载后断开 ResizeObserver');
          // 内容宽扣除容器自身的边框与内边距（甘特展开浮层带边框与内边距）：外框 1061px、左右边框各 1px、内边距各 12px，
          //   内容 1035px < 720 + 320 + 12 = 1052 → 堆叠；按外框宽算会误判为并排。
          box = { columnGap: '12px', borderLeftWidth: '1px', borderRightWidth: '1px', paddingLeft: '12px', paddingRight: '12px' };
          layout._rect = { top: 0, left: 0, bottom: 500, right: 1061, width: 1061, height: 500 };
          const framed = sb.ctx.ReactDOM.createRoot(layout);
          sb.ctx.ReactDOM.flushSync(() => framed.render(R.createElement(WorkbenchDetailPanel, { title: '详情', detailKey: 'k2', onClose() {} }, '内容')));
          assert.equal(layout.getAttribute('data-detail-stacked'), 'true', '外框 1061px 扣除边框与内边距后内容 1035px < 1052px，堆叠');
          sb.ctx.ReactDOM.flushSync(() => framed.unmount());
          // 两栏间距取容器实际的 column-gap（报表结果区写 0）：容器 1049px ≥ 720 + 320 + 0 = 1040 → 并排；按固定 16px 间距算会误判为堆叠。
          box = { columnGap: '0px', borderLeftWidth: '0px', borderRightWidth: '0px', paddingLeft: '0px', paddingRight: '0px' };
          layout._rect = { top: 0, left: 0, bottom: 500, right: 1049, width: 1049, height: 500 };
          const gapless = sb.ctx.ReactDOM.createRoot(layout);
          sb.ctx.ReactDOM.flushSync(() => gapless.render(R.createElement(WorkbenchDetailPanel, { title: '详情', detailKey: 'k3', onClose() {} }, '内容')));
          assert.equal(layout.getAttribute('data-detail-stacked'), 'false', '间距为 0 时 1049px ≥ 1040px，并排');
          sb.ctx.ReactDOM.flushSync(() => gapless.unmount());
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_r3_a3_a5_a6_route_fidelity_resource_single_refresh_and_detail_route_notice():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        // 1. A3：工艺原文草稿跨表格视图切换与非路线远端刷新 100% 保真；表格实际修改后才走 rows 模式。
        {
          const partRef = ref(9951);
          const previewBodies = [];
          const mkPart = (snap, remark = '') => ({
            meta: { source: 'production', snapshot_ref: snap },
            warnings: [],
            data: {
              ref: partRef, business_code: 'P-A3', label: 'A3保真件',
              fields: { route_raw: '104面铣200钳工', route_parsed: 'yes', remark },
              operations: [
                { ref: ref(9952), sequence: 104, label: '面铣', status: 'active' },
                { ref: ref(9953), sequence: 200, label: '钳工', status: 'active' },
              ],
              external_groups: [],
              workflow: { stage: 'route', ready: false, route: { state: 'confirmed', confirmed_at: '2026-10-01T08:00:00Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
            },
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': {
              routePreview: async (_ref, body) => {
                previewBodies.push(JSON.parse(JSON.stringify(body)));
                const ops = body.mode === 'rows'
                  ? body.rows.map(r => ({ sequence: r.seq, op_type_name: r.op_type_name, op_type_ref: ref(9954), source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '测试', issues: [], pending: null }))
                  : [
                      { sequence: 104, op_type_name: '面铣', op_type_ref: ref(9954), source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '测试', issues: [], pending: null },
                      { sequence: 200, op_type_name: '钳工', op_type_ref: ref(9955), source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '测试', issues: [], pending: null },
                    ];
                return {
                  warnings: [],
                  data: {
                    can_confirm_route: true, counts: { operations: ops.length, recognized: ops.length, unknown: 0 }, diagnostics: [],
                    normalized_input: '104: 面铣；200: 钳工',
                    baseline: { operation_count: 2, external_group_count: 0, has_published_template: true },
                    changes: { added: [], removed: [], retained: [104, 200], text_corrected: [], same_sequence_changed: [] },
                    operations: ops, affected_groups: [],
                    write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
                  },
                };
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } } }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchFormat.js': { number: String, dateTime: String },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', operation_sources: { internal: '自制', external: '外协' } },
            'ProcessStageEditor.jsx': {
              usePage: rows => ({ rows, page: { number: 1, size: 50, total: rows.length, pages: 1 }, setNumber() {} }),
              Pager: () => null, Groups: () => null, Pending: () => null,
              Review: ({ onAccept, disabled }) => R.createElement('button', { type: 'button', disabled, onClick: onAccept }, '采用最新资料'),
              advancedDetail: (a, b) => a !== b,
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/preview-session.js', 'ProcessContract.js', 'ProcessRouteDraft.js', 'ProcessRouteEntry.jsx']);
          const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, runRefresh: fn => fn(), reset: () => true, clearRejection() {}, submit: async () => {} });
          let basisRef = null, nextFresh = mkPart(tok('2'), '仅改了零件备注');
          const initPart = mkPart(tok('1'), '');
          const Host = () => {
            basisRef = useWriteBasis(cmd.ledger, initPart);
            return R.createElement(ProcessRouteEntry, {
              basis: basisRef, command: cmd, guardOwner: 'g-a3',
              onClose() {}, onDirty() {},
              onReloadPart: async () => ({ fresh: nextFresh, commit: () => { basisRef.publish(nextFresh); return true; } }),
              reloadingPart: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, active: true, disabled: false, subjectRetired: false,
            });
          };
          const m = sb.mount(R.createElement(Host));
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);

          // 编辑为两行等价文本 -> 切逐行表格查看 -> 直接预检：提交的仍是两行新原文
          sb.change(sb.document.find(n => n.tagName === 'TEXTAREA'), '104: 面铣\n200: 钳工');
          sb.click(btn('逐行表格'));
          await sb.turns(3);
          sb.click(btn('预检路线'));
          await sb.turns(3);
          assert.deepEqual(previewBodies.at(-1), { mode: 'text', route_raw: '104: 面铣\n200: 钳工', snapshot_ref: tok('1') }, '表格未改时预检保真两行字面原文');

          // 表格改后撤回原行 -> 切回整条录入：原文仍为两行，不被 D.serialize 改写
          const row2Op = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '第 2 行工种');
          sb.change(row2Op(), '钻孔');
          sb.change(row2Op(), '钳工');
          sb.click(btn('整条录入'));
          await sb.turns(2);
          assert.equal(sb.document.find(n => n.tagName === 'TEXTAREA').value, '104: 面铣\n200: 钳工', '表格撤回原行切回整条录入保留字面两行原文');
          sb.click(btn('预检路线'));
          await sb.turns(3);
          assert.deepEqual(previewBodies.at(-1), { mode: 'text', route_raw: '104: 面铣\n200: 钳工', snapshot_ref: tok('1') });

          // 远端仅修改零件备注（route_raw 与活跃工序均未变）：刷新与本地草稿零冲突，直接接纳新写票、不出「采用最新资料」人工核对，
          // 零 routePreview、完整保留两行原文，并提示录入内容保留。
          const callsBeforeRefresh = previewBodies.length;
          sb.click(btn('刷新最新资料'));
          await sb.turns(3);
          assert.equal(btn('采用最新资料'), null, '远端非路线刷新零冲突自动接纳，不出人工核对');
          assert(sb.document.body.textContent.includes('已刷新详情，录入内容保留；请核对后重新预检。'), '自动接纳后提示录入内容保留');
          assert.equal(previewBodies.length, callsBeforeRefresh, '远端非路线刷新接纳不重发 routePreview');
          assert.equal(sb.document.find(n => n.tagName === 'TEXTAREA').value, '104: 面铣\n200: 钳工', '远端非路线刷新完整保留本地两行原文');
          sb.click(btn('预检路线'));
          await sb.turns(3);
          assert.deepEqual(previewBodies.at(-1), { mode: 'text', route_raw: '104: 面铣\n200: 钳工', snapshot_ref: tok('2') }, '采用新写票后预检带新 snapshot_ref 与两行原文');

          // 切逐行表格实际修改行 -> 预检走 mode: 'rows'
          sb.click(btn('逐行表格'));
          await sb.turns(2);
          sb.change(row2Op(), '钻孔');
          sb.click(btn('预检路线'));
          await sb.turns(3);
          assert.deepEqual(previewBodies.at(-1), {
            mode: 'rows',
            rows: [{ seq: 104, op_type_name: '面铣' }, { seq: 200, op_type_name: '钻孔' }],
            snapshot_ref: tok('2'),
          }, '表格实际修改后预检走 rows 模式');
          m.unmount();
        }

        // 2. A5：跨类别编辑确收零不可见 listPage、operator_calendar 留窗零多余 detail、ResourceCatalog 开新增窗零重复 list；
        //    B 档：useImportFlow 去掉 default 导出。
        {
          const M1 = ref(9961), OT1 = ref(9962), OP1 = ref(9963);
          const listPageKinds = [], detailKinds = [], catalogListCalls = [];
          let keySeq = 0;
          const ctx = (token, caps) => ({ write_token: token, capabilities: caps, blocked_reasons: [] });
          const machine = {
            ref: M1, business_code: 'M-1', label: '车床1', status: 'active', issues: [], fields: { category: 'internal', remark: '' },
            relationships: { op_types: [{ ref: OT1, business_code: 'OT-1', label: '车削', status: 'active' }], op_type_refs: [OT1], group: null, group_ref: null, counts: {} },
            write_context: ctx(tok('m'), { 'machine.update': true, 'machine.delete': true }),
          };
          const opType = {
            ref: OT1, business_code: 'OT-1', label: '车削', status: null, issues: [], fields: { category: 'internal', default_merge_mode: null, remark: '旧备注' },
            relationships: {},
            write_context: ctx(tok('t'), { 'op_type.update': true, 'op_type.delete': true }),
          };
          const operator = {
            ref: OP1, business_code: 'OP-1', label: '张三', status: 'active', issues: [], fields: { remark: '' },
            relationships: { skills: [], skill_refs: [], skills_declared: true, shift_profile: null, shift_profile_ref: null, machine_permissions: [] },
            write_context: ctx(tok('o'), { 'operator.update': true, 'operator.delete': true }),
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': {
              forNamespace: ns => ({
                listPage: async kind => {
                  listPageKinds.push(kind);
                  const entity = kind === 'operator' ? operator : machine;
                  return {
                    meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
                    data: { entities: [entity], page: { number: 1, size: 20, total: 1, pages: 1 }, create_context: ctx(tok('c'), { [kind + '.create']: true }) },
                  };
                },
                list: async kind => {
                  catalogListCalls.push(kind);
                  return {
                    meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
                    data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 }, create_context: ctx(tok('g'), { [kind + '.create']: true }) },
                  };
                },
                detail: async (kind, entityRef) => {
                  detailKinds.push([kind, entityRef]);
                  return {
                    meta: { source: 'production', snapshot_ref: tok('d'), as_of: '2026-10-12T08:00:00' }, warnings: [],
                    data: kind === 'op_type' ? opType : kind === 'operator' ? operator : machine,
                  };
                },
                command: async (_kind, _action, entityRef) => ({
                  ok: true, result: 'committed', receipt_ref: tok(String(++keySeq)), warnings: [],
                  data: { entity_ref: entityRef },
                }),
              }),
              useCounts: () => ({ summary: { reloadAndWait: async () => {} } }),
            },
            'ResourceControls.jsx': Object.assign(controlsStub(R), {
              Relation: ({ entity, field, onOpen }) => {
                const items = field === 'op_type_refs' ? entity.relationships.op_types : [];
                return R.createElement('span', null, items.map(item => onOpen
                  ? R.createElement('button', { key: item.ref, type: 'button', onClick: () => onOpen(item.ref) }, '打开关联 ' + item.label)
                  : item.label));
              },
            }),
            'ResourceTables.jsx': Object.assign(({ entities, onOpen }) => R.createElement('div', null, entities.map(row =>
              R.createElement('button', { key: row.ref, type: 'button', onClick: () => onOpen(row.ref) }, '查看 ' + row.business_code))), { Pager: () => null }),
            'ResourceTableFilterModel.js': { rules: f => f },
            'ProcessReadView.js': { read: v => v },
            'ResourceRail.jsx': () => null, 'ResourceMetrics.jsx': () => null, 'ResourceDetailRelations.jsx': () => null,
            'MachineDowntimePanel.jsx': () => null, 'OperatorMachinePermissions.jsx': () => null,
            // 个人日历面板自己按回执结算：确收后重读本月，并经宿主交来的 reloadList 重读宿主列表。
            'OperatorCalendarPanel.jsx': ({ entity, command, reloadList }) => R.createElement('div', { 'data-op-cal': true },
              R.createElement('button', { type: 'button', onClick: async () => {
                await command.submit('operator', 'calendar_upsert', entity.ref, entity.write_context, { date: '2026-10-12', fields: {} });
                await reloadList();
              } }, '保存单日日历')),
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': {
              op_type_categories: { internal: '自制', external: '外协' }, merge_modes: { merged: '整段合并' },
              refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', personal_calendar: '个人日历',
              data_as_of: String, outcomes: { done: x => x + '完成', stale: '已变化' },
            },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceCatalogModel.js': { names: { machine_group: '设备组' }, memberCount: () => 0, draft: () => ({ business_code: '', label: '', status: 'active', remark: '' }), isDirty: () => false, input: () => ({}) },
            'ResourceCatalogEditor.jsx': Object.assign(() => R.createElement('div', { 'data-cat-editor': true }), { Facts: () => null, fieldPaths: () => [] }),
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js',
            'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/query.js',
            'shared/session/write-basis.js', 'shared/session/useImportFlow.js',
            'ResourceForms.jsx', 'ResourceWorkspace.jsx', 'ResourceCatalog.jsx',
          ]);
          assert.equal(getMod('shared/session/useImportFlow.js').default, undefined, 'useImportFlow 已移除无消费 default 导出');
          const { ResourceWorkspace } = getMod('ResourceWorkspace.jsx');
          const { ResourceCatalog } = getMod('ResourceCatalog.jsx');
          const host = { attachedFiles: () => [], supports: () => false, openCatalog() {} };
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);

          // 2a. 跨类别编辑（设备 -> 可做工种 -> 编辑保存）：确收后只刷 machine 列表，绝不发 listPage('op_type')
          const mMac = sb.mount(R.createElement(ResourceWorkspace, { host, initialNode: 'machine', admittedTarget: { context: null }, onNavigate() {} }));
          await sb.turns(3);
          sb.click(btn('查看 M-1'));
          await sb.turns(3);
          sb.click(btn('打开关联 车削'));
          await sb.turns(3);
          sb.click(btn('编辑'));
          await sb.turns(3);
          const editModal = sb.document.find(n => n.attributes && n.attributes['data-modal'] === '编辑自制工种');
          sb.change(editModal.find(n => n.tagName === 'TEXTAREA' && n.attributes.name === 'remark'), '新产能备注');
          sb.submitForm(editModal.find(n => n.tagName === 'FORM'));
          await sb.turns(4);
          assert(!listPageKinds.includes('op_type'), '跨类别编辑确收后绝不向不可见目标类别发 listPage');
          assert(listPageKinds.filter(k => k === 'machine').length >= 2, '跨类别编辑确收后刷新当前可见宿主列表 machine');
          assert(detailKinds.filter(([k, r]) => k === 'op_type' && r === OT1).length >= 2, '确收后读取所改记录详情');
          mMac.unmount();

          // 2b. operator_calendar 留窗确收：只刷 operator 列表，不发多余 api.detail
          detailKinds.length = 0; listPageKinds.length = 0;
          const mOp = sb.mount(R.createElement(ResourceWorkspace, { host, initialNode: 'operator', admittedTarget: { context: null }, onNavigate() {} }));
          await sb.turns(3);
          sb.click(btn('查看 OP-1'));
          await sb.turns(3);
          assert.equal(detailKinds.length, 1, '打开人员详情读 1 次 detail');
          sb.click(btn('编辑个人日历'));
          await sb.turns(2);
          sb.click(btn('保存单日日历'));
          await sb.turns(4);
          assert.equal(detailKinds.length, 1, 'operator_calendar 留窗确收后不再多余重读 api.detail');
          assert.equal(listPageKinds.filter(k => k === 'operator').length, 2, '留窗确收后仅刷新可见人员列表');
          mOp.unmount();

          // 2c. ResourceCatalog 开新增窗直接消费已读列表的 create_context，零重复 api.list
          const mCat = sb.mount(R.createElement(ResourceCatalog, { kind: 'machine_group', onClose() {}, onCommitted() {} }));
          await sb.turns(3);
          assert.equal(catalogListCalls.length, 1, '目录首次挂载读 1 次列表');
          sb.click(btn('新增设备组'));
          await sb.turns(2);
          assert.equal(catalogListCalls.length, 1, '目录开新增窗直接消费宿主已读列表 create_context，不重发 api.list');
          assert(sb.document.find(n => n.attributes && n.attributes['data-cat-editor'] === 'true'), '新增编辑器已打开');
          mCat.unmount();
        }

        // 3. A6：ProcessDetail 导入路线文件确收后与列表共用 ProcessFileContract.routeImportNotice 提示摘要（含「不变 1 条」）；
        //    读回这道零件后宿主自动关掉导入窗，完成提示交到详情页（窗内不出完成行）。
        {
          const pRef = ref(9971);
          const partData = {
            meta: { source: 'production', snapshot_ref: tok('s') }, warnings: [],
            data: {
              ref: pRef, business_code: 'P-A6', label: 'A6详情导入件',
              fields: { route_raw: '10: 车削', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [], supplier_candidates: {},
              operations: [],
              workflow: { stage: 'route', ready: false, route: { state: 'confirmed', confirmed_at: '2026-10-01T08:00:00Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
            },
          };
          let fileActionProps = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': { detail: async () => partData },
            'shared/session/command-session.js': { useCommand: () => commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, reset: () => true, runRefresh: fn => fn() }) },
            'ProcessStageEditor.jsx': {
              location: () => ({}), usePage: () => ({ rows: [], page: { number: 1, size: 20 }, setNumber() {} }),
              useFocus() {}, Search: () => null, Pager: () => null, Confirmation: () => null, Groups: () => null, value: String,
            },
            'ProcessControls.jsx': ({ onAction }) => R.createElement('button', { type: 'button', onClick: () => onAction('route', 'import') }, '导入工艺路线'),
            'ProcessSourceEditor.jsx': () => null,
            'ProcessHoursEditor.jsx': () => null,
            'ProcessRouteEntry.jsx': () => null,
            'ProcessFileActions.jsx': props => { fileActionProps = props; return R.createElement('div', { 'data-file-modal': true }); },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': {
              Feedback: () => null,
              SavedNotice: ({ notice }) => R.createElement('div', { 'data-saved-notice': true }, notice.message),
            },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g-a6' },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          };
          const getMod = sb.load([
            'shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/subject-lifecycle.js',
            'ProcessContract.js', 'ProcessActionContract.js', 'ProcessFileContract.js', 'ProcessDetail.jsx',
          ]);
          const { ProcessDetail } = getMod('ProcessDetail.jsx');
          const m = sb.mount(R.createElement(ProcessDetail, { partRef: pRef, onClose() {}, onCommitted() {} }));
          await sb.turns(3);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导入工艺路线'));
          await sb.turns(2);
          assert(fileActionProps && fileActionProps.kind === 'route' && fileActionProps.mode === 'import');
          const fileModal = () => sb.document.find(n => n.attributes && n.attributes['data-file-modal'] === 'true');
          assert(fileModal(), '详情挂出路线导入窗');
          sb.ctx.ReactDOM.flushSync(() => fileActionProps.onCommitted({
            ok: true, result: 'committed', receipt_ref: tok('r'), warnings: [],
            data: { kind: 'route', summary: { new: 0, update: 0, unchanged: 1 }, rows: [] },
          }));
          await sb.turns(3);
          const notice = sb.document.find(n => n.attributes && n.attributes['data-saved-notice'] === 'true');
          assert(notice && notice.textContent === '工艺路线导入已完成：不变 1 条。', '详情路线导入弹出与列表同源的回执摘要：' + (notice && notice.textContent));
          assert(!fileModal(), '读回这道零件后宿主自动关掉路线导入窗');
          m.unmount();
        }

        // 4. R4 分片 A：资料总览「工种」顶栏维护按钮单按钮精确路由（选中外协 / 纯外协匹配集 / 第1页全外协但全集含自制双用）。
        {
          const extRef = ref(9981), intRef = ref(9982);
          const extRow = {
            key: 'opType:' + extRef, ref: extRef, domain: 'opType', business_code: 'EXT-01', label: '镀铬',
            status: 'attention', filled_fields: 2, checked_fields: 3, relation_count: 0, issue_count: 1,
            summary: '外协周期算法未设置', target: { view: 'process', context: { source: 'production', kind: 'op_type', entity_ref: extRef, category: 'external' } },
          };
          const intRow = {
            key: 'opType:' + intRef, ref: intRef, domain: 'opType', business_code: 'INT-01', label: '车削',
            status: 'checked', filled_fields: 3, checked_fields: 3, relation_count: 0, issue_count: 0,
            summary: '暂无待维护项。', target: { view: 'process', context: { source: 'production', kind: 'op_type', entity_ref: intRef, category: 'internal' } },
          };
          const overview = { stats: { entities: 2, issues: 1, affected: 1, relations: 0 }, domains: Array.from({ length: 8 }, () => ({ count: 0, attention: 0, unknown: 0 })) };
          let listResp = null, holdList = false, releaseList = null, failList = false;
          let tableSelect = null;
          const navigated = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ResourceControls.jsx': Object.assign(controlsStub(R), { MetricValue: ({ children }) => R.createElement('span', null, children) }),
            'MasterOverviewTable.jsx': {
              Table: ({ data, onSelect }) => { tableSelect = onSelect; return R.createElement('div', { 'data-mo-rows': data.rows.length }); },
              Tabs: () => null,
              Pager: () => null,
            },
            'MasterOverviewDetail.jsx': () => null,
            'MasterOverviewAPI.js': {
              list: async scope => {
                if (failList) throw Object.assign(new Error('资料总览没有读出来。'), { status: 500, code: 'storage_failure', retryable: true });
                if (holdList) await new Promise(resolve => { releaseList = resolve; });
                return { meta: { snapshot_ref: tok('m'), as_of: '2026-10-10T08:00:00' }, data: { ...listResp, scope } };
              },
              detail: async (scope, selected) => ({ data: { entity: { domain: selected.domain, ref: selected.entity_ref }, scope, section: 'issues', rows: [], counts: { issues: 0, relations: 0, fields: 0 }, page: { number: 1, size: 10, total: 0, pages: 1 } } }),
              locate: async scope => ({ meta: { snapshot_ref: tok('m'), as_of: '2026-10-10T08:00:00' }, data: { ...listResp, scope } }),
              export: async () => ({}),
            },
            'shared/network/transport.js': { saveBlob() {} },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchTerms.js': { data_as_of: s => s, download_started: s => s },
            'WorkbenchFormat.js': { dateTime: s => s },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'MasterOverviewContract.js', 'MasterOverviewWorkspace.jsx']);
          const { MasterOverviewWorkspace } = getMod('MasterOverviewWorkspace.jsx');
          const opScope = { view: 'entities', domain: 'opType', status: 'all', query: '', sort: 'business_code', direction: 'asc', size: 20, column_filters: {} };
          const maintainButton = () => {
            const buttons = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '维护基础资料');
            assert.equal(buttons.length, 1, '资料总览顶栏仅保留单颗「维护基础资料」按钮');
            return buttons[0];
          };
          const clickMaintain = () => sb.click(maintainButton());

          // 4a. 第 1 页全外协，但分页前全集含自制/双用（后端 default_op_type_category === 'internal'）：
          // 无选中时跳 internal；选中外协行时跳 external。
          listResp = { rows: [extRow], overview, selected_detail: null, default_op_type_category: 'internal', page: { number: 1, size: 20, total: 21, pages: 2 } };
          const m1 = sb.mount(R.createElement(MasterOverviewWorkspace, {
            onNavigate: (view, context) => { navigated.push({ view, context }); },
            initialContext: { read_view: { scope: opScope, page: 1, selected: null, section: 'issues', detail_page: 1 } },
          }));
          await sb.turns(4);
          clickMaintain();
          await sb.turns(2);
          sameJson(navigated[0], { view: 'process', context: { source: 'production', kind: 'op_type', category: 'internal' } }, '第1页全外协但全集含非外协时无选中跳 internal');
          sb.ctx.ReactDOM.flushSync(() => tableSelect(extRow, null));
          await sb.turns(2);
          clickMaintain();
          await sb.turns(2);
          sameJson(navigated[1], { view: 'process', context: { source: 'production', kind: 'op_type', category: 'external' } }, '选中外协工种行时顶栏按钮精准跳 external');
          m1.unmount();

          // 4b. 恢复纯外协工种搜索（后端 default_op_type_category === 'external'）：清单读回前工种分类未知，
          // 按钮禁用并写明原因、不偷跳 internal；读回后无选中直接跳 external。
          listResp = { rows: [extRow], overview, selected_detail: null, default_op_type_category: 'external', page: { number: 1, size: 20, total: 1, pages: 1 } };
          holdList = true;
          const m2 = sb.mount(R.createElement(MasterOverviewWorkspace, {
            onNavigate: (view, context) => { navigated.push({ view, context }); },
            initialContext: { read_view: { scope: { ...opScope, query: 'EXT-' }, page: 1, selected: null, section: 'issues', detail_page: 1 } },
          }));
          await sb.turns(4);
          assert(releaseList, '恢复读取挂起中');
          assert.equal(maintainButton().disabled, true, '清单读回前工种分类未知，维护按钮禁用');
          assert.equal(maintainButton().attributes['data-reason'], '正在读取工种分类，请稍候。', '挂起期间按钮写明在读取工种分类');
          holdList = false;
          releaseList();
          await sb.turns(4);
          assert.equal(maintainButton().disabled, false, '清单读回后维护按钮可用');
          clickMaintain();
          await sb.turns(2);
          sameJson(navigated[2], { view: 'process', context: { source: 'production', kind: 'op_type', category: 'external' } }, '纯外协工种清单读回后无选中跳 external');
          m2.unmount();

          // 4c. 混合工种页（后端 default_op_type_category === 'internal'）：点选清单里实际返回的行，选中行的分类优先于默认分类。
          listResp = { rows: [extRow, intRow], overview, selected_detail: null, default_op_type_category: 'internal', page: { number: 1, size: 20, total: 2, pages: 1 } };
          const m3 = sb.mount(R.createElement(MasterOverviewWorkspace, {
            onNavigate: (view, context) => { navigated.push({ view, context }); },
            initialContext: { read_view: { scope: opScope, page: 1, selected: null, section: 'issues', detail_page: 1 } },
          }));
          await sb.turns(4);
          sb.ctx.ReactDOM.flushSync(() => tableSelect(extRow, null));
          await sb.turns(2);
          clickMaintain();
          await sb.turns(2);
          sameJson(navigated[3], { view: 'process', context: { source: 'production', kind: 'op_type', category: 'external' } }, '混合页选中外协行跳 external');
          sb.ctx.ReactDOM.flushSync(() => tableSelect(intRow, null));
          await sb.turns(2);
          clickMaintain();
          await sb.turns(2);
          sameJson(navigated[4], { view: 'process', context: { source: 'production', kind: 'op_type', category: 'internal' } }, '混合页改选自制行跳 internal');
          m3.unmount();

          // 4d. 工种清单读取失败且没有选中行：分类未知，按钮禁用并提示先刷新资料。
          failList = true;
          const m4 = sb.mount(R.createElement(MasterOverviewWorkspace, {
            onNavigate: (view, context) => { navigated.push({ view, context }); },
            initialContext: { read_view: { scope: opScope, page: 1, selected: null, section: 'issues', detail_page: 1 } },
          }));
          await sb.turns(4);
          assert.equal(maintainButton().disabled, true, '读取失败时维护按钮禁用');
          assert.equal(maintainButton().attributes['data-reason'], '工种列表读取失败，请先刷新资料后再进入维护。', '读取失败时按钮提示先刷新资料');
          assert.equal(navigated.length, 5, '分类未知时没有发生任何跳转');
          m4.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_r2_dirty_guards_skip_read_only_checks_and_settled_saves_show_one_status_line():
    report = _run_node(
        _SANDBOX_PREAMBLE
        + r"""
        const future = () => new Date(Date.now() + 15 * 60 * 1000).toISOString();
        let keySeq = 0;
        const requestKey = prefix => prefix + '-' + (++keySeq).toString(16).padStart(48, '0');
        const held = () => { let resolve, reject; const promise = new Promise((a, b) => { resolve = a; reject = b; }); return { promise, resolve, reject }; };

        // 1. 批量删除零件：删除预检与其上的核对勾选都是只读核对。预检进行中、预检可确认并勾选核对后，离开守卫都不算有草稿；
        //    确认删除送出后（提交在途）才守。离开守卫用真实 WorkbenchGuards。
        {
          const W1 = tok('1'), S1 = tok('a');
          const bulk = { meta: { source: 'production' }, warnings: [],
            data: { preview_ref: 'p1', expires_at: future(), can_confirm: true, summary: { rejected: 0 }, rows: [],
              write_context: { write_token: W1, capabilities: { 'process_bulk.confirm': true }, blocked_reasons: [] } } };
          let bulkAnswer = null, sendAnswer = null;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey },
            'ProcessAPI.js': {
              bulkPreview: () => bulkAnswer.promise,
              list: async () => ({ meta: { source: 'production', snapshot_ref: S1 }, warnings: [], data: {} }),
              command: () => sendAnswer.promise,
            },
            'ProcessActionPreview.jsx': () => null,
            'ResourceControls.jsx': controlsStub(R),
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/session/write-basis.js', 'shared/session/command-session.js', 'WorkbenchGuards.js', 'ProcessCollectionActions.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const Guards = getMod('WorkbenchGuards.js').default;
          const { ProcessCollectionActions } = getMod('ProcessCollectionActions.jsx');
          const api = sb.ctx.__wbStubs['ProcessAPI.js'];
          const listRead = { meta: { source: 'production', snapshot_ref: S1 }, warnings: [], data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
          const request = { mode: 'bulk', source: 'production', scope: {}, snapshot_ref: S1, page_size: 30, refs: [ref(3501), ref(3502)] };
          function Host() {
            const command = useCommand(api);
            return R.createElement(ProcessCollectionActions, { request, command, basis: useWriteBasis(command.ledger, listRead), onClose() {}, onCommitted() {}, onOpen() {} });
          }
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const m = sb.mount(R.createElement(Host));
          bulkAnswer = held();
          sb.click(button('检查删除范围'));
          await sb.turns();
          assert(sb.document.body.textContent.includes('正在检查完整删除范围'), '1: 删除预检进行中');
          assert.equal(Guards.hasDirty(), false, '1: 删除预检进行中不算草稿');
          bulkAnswer.resolve(bulk);
          await sb.turns();
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), '', true);
          assert.equal(button('确认删除').disabled, false, '1: 预检可确认并已勾选核对');
          assert.equal(Guards.hasDirty(), false, '1: 可确认的删除预检与核对勾选不算草稿');
          sendAnswer = held();
          sb.click(button('确认删除'));
          await sb.turns();
          assert.equal(Guards.hasDirty(), true, '1: 确认删除送出后守住提交在途');
          sendAnswer.resolve({ ok: true, result: 'committed', receipt_ref: tok('r'), replayed: false, warnings: [], data: { rows: [], deleted_count: 2 } });
          await sb.turns();
          assert.equal(Guards.hasDirty(), false, '1: 删除确收后不再守');
          m.unmount();
        }

        // 2. 拆批面板：数量留空时按最多可拆数量预检。预检进行中与预检发布后，数量框仍是空的，离开守卫都不算有草稿。
        {
          const sb = createSandbox({});
          sb.ctx.ReactDOM.createPortal = x => x;
          const R = sb.ctx.React;
          const splitRef = ref(3511), quantities = [];
          let previewAnswer = null;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey },
            'BatchAPI.js': {
              detail: async () => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { ref: splitRef } }),
              preview: (_action, _ref, input) => { quantities.push(input.quantity); return previewAnswer.promise; },
            },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { number: String },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'BatchSplitPanel.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const { BatchSplitPanel } = getMod('BatchSplitPanel.jsx');
          const m = sb.mount(R.createElement(BatchSplitPanel, { refs: [splitRef], day: '2026-10-12', disabled: false, guardOwner: 'split-blank', onCommitted() {}, onActivityChange() {} }));
          assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '本次先做数量').value, '', '2: 数量留空');
          previewAnswer = held();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检可开工数量'));
          await sb.turns();
          sameJson(quantities, [null], '2: 留空按最多可拆数量预检');
          assert.equal(Guards.hasDirty(), false, '2: 留空数量的默认预检进行中不算草稿');
          const material = { business_code: 'MAT-1', label: '钢板', child_required: 6, source_required: 4, child_available: 6, source_available: 4, child_arrivals: [], source_arrivals: [] };
          previewAnswer.resolve({ meta: { source: 'production' }, data: {
            entity_ref: splitRef, preview_ref: tok('p'), source_code: 'B-3511', original_quantity: 10, child_code: 'B-3511-1',
            quantity: 6, remaining_quantity: 4, child_tier: 'sub', has_materials: true, startable_quantity: 6, maximum_quantity: 9,
            as_of_date: '2026-10-12', materials: [material], warnings: [], can_confirm: true,
            write_context: { write_token: tok('w'), expires_at: future(), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] } } });
          await sb.turns();
          const modal = sb.document.find(n => n.attributes && n.attributes['data-modal'] === '确认拆成两批');
          assert(modal && modal.textContent.includes('B-3511-1 先做 6 件'), '2: 默认预检已发布');
          assert.equal(Guards.hasDirty(), false, '2: 留空数量的默认预检发布后不算草稿');
          m.unmount();
        }

        // 3. 系统维护配置：保存确收后、确收触发的配置重读读到之前，草稿就是已保存的八项；这时切到别的页签，离开守卫不算有草稿。
        {
          const cfgValues = { auto_backup_enabled: 'yes', auto_backup_interval_minutes: 60, auto_backup_cleanup_enabled: 'yes', auto_backup_keep_days: 7,
            auto_backup_cleanup_interval_minutes: 120, auto_log_cleanup_enabled: 'yes', auto_log_cleanup_keep_days: 30, auto_log_cleanup_interval_minutes: 180 };
          const savedValues = { ...cfgValues, auto_backup_keep_days: 9 };
          const emptyFilters = { query: '', type: '', status: '', level: '', file: '', start: '', end: '' };
          const recordContexts = { backups: { filters: emptyFilters, page: 1, selection: null }, logs: { filters: emptyFilters, page: 1, selection: null } };
          const configRead = (values, token) => ({ data: { values: { ...values }, defaulted_fields: [], write_context: { write_token: token } } });
          const reads = [];
          let changes = 0;
          const sb = createSandbox({});
          sb.ctx.crypto = { getRandomValues: v => { v.fill(++keySeq); return v; } };
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'SystemMaintenanceAPI.js': {
              host: async () => ({ state: 'ready', restart_required: false, operations_available: true, job_ref: null }),
              read: kind => { assert.equal(kind, 'config'); const next = reads.shift(); return next.then ? next : Promise.resolve(sb.arrive(next)); },
              command: async () => ({ kind: 'config', command: { ok: true, result: 'committed', receipt_ref: tok('r'), replayed: false, warnings: [],
                data: { config: { values: savedValues, stored_values: Object.fromEntries(Object.entries(savedValues).map(([k, v]) => [k, String(v)])), defaulted_fields: [] }, audit_persisted: true } } }),
            },
            'SystemRestoreStatus.js': { labels: { succeeded: '已完成' }, hostLabels: { ready: '就绪' } },
            'SystemRestorePanel.jsx': () => null,
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: controlsStub(R).ErrorBox, errorText: e => e.message },
            'WorkbenchFormat.js': { dateTime: String, number: String },
            'WorkbenchTerms.js': { data_as_of: String },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { EmptyState: () => null }),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js', 'WorkbenchGuards.js',
            'SystemMaintenanceAPI.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceConfig.jsx', 'SystemMaintenanceWorkspace.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const { SystemMaintenanceWorkspace } = getMod('SystemMaintenanceWorkspace.jsx');
          // 宿主（SystemLive）在保存确收改动了数据时推进 revision，配置页按新 revision 重读八项配置。
          const page = (tab, revision) => R.createElement(SystemMaintenanceWorkspace, {
            tab, theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {}, compact: false, onCompact() {},
            revision, onChanged() { changes++; }, onReadSuspendedChange() {}, recordContexts, onRecordContext() {}, children: null,
          });
          reads.push(configRead(cfgValues, tok('1')));
          const m = sb.mount(page('config', 0));
          await sb.turns();
          const keepDays = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.id === 'sm-maintenance-auto_backup_keep_days');
          sb.change(keepDays(), '9');
          assert.equal(Guards.hasDirty(), true, '3: 改了配置还没保存时守住草稿');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(changes, 1, '3: 保存确收改动了数据，交宿主推进 revision');
          const reread = held();
          reads.push(reread.promise);
          m.render(page('config', 1));
          await sb.turns();
          assert.equal(reads.length, 0, '3: 确收触发的配置重读已发出、还没读到');
          assert.equal(keepDays().value, '9', '3: 草稿保持已保存的值');
          assert.equal(Guards.hasDirty(), false, '3: 确收之后、重读读到之前，已保存的草稿不算未保存');
          m.render(page('overview', 1));
          await sb.turns();
          assert.equal(Guards.hasDirty(), false, '3: 这时切到别的页签，离开守卫不算有草稿');
          reread.resolve(sb.arrive(configRead(savedValues, tok('2'))));
          await sb.turns();
          assert.equal(Guards.hasDirty(), false, '3: 重读读到已保存的八项后仍不算草稿');
          // 草稿没改时点「刷新配置」：只读的配置重读进行中也不算草稿。
          m.render(page('config', 1));
          await sb.turns();
          const manual = held();
          reads.push(manual.promise);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新配置'));
          await sb.turns();
          assert(sb.document.body.textContent.includes('正在读取八项维护配置'), '3: 手动刷新配置进行中');
          assert.equal(Guards.hasDirty(), false, '3: 草稿没改时手动刷新配置进行中不算草稿');
          manual.resolve(sb.arrive(configRead(savedValues, tok('3'))));
          await sb.turns();
          m.unmount();
        }

        // 4. 停机计划（MINOR #13）：保存确收到写后读结算落定期间，「已保存、正在刷新 / 还没刷新到最新」只由 SavedResult 说一次，
        //    Feedback 不再同时写一行保存完成。Feedback 与 SavedResult 都是真实组件。
        {
          const mRef = ref(3521);
          const downtimes = token => ({
            data: { entity_ref: mRef, rows: [], reasons: { maintenance: '维保' },
              write_context: { write_token: token, capabilities: { 'machine.downtime_create': true }, blocked_reasons: [] } },
            meta: { source: 'production', snapshot_ref: token },
          });
          const reads = [];
          const dtApi = {
            downtimes: () => { const next = reads.shift(); return next.then ? next : Promise.resolve(next); },
            command: async () => ({ ok: true, result: 'committed', receipt_ref: tok('r'), replayed: false, warnings: [], data: {} }),
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey },
            'resource-api.js': { forNamespace: () => dtApi },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchGuards.js': { useDirtyGuard: () => 'md-13', confirmLeave: async () => true },
            'WorkbenchFormat.js': { dateTime: String },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'shared/session/command-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx']);
          const { MachineDowntimePanel } = getMod('MachineDowntimePanel.jsx');
          const committed = [];
          reads.push(downtimes(tok('1')));
          const m = sb.mount(R.createElement(MachineDowntimePanel, { entity: { ref: mRef, business_code: 'M3' }, onClose() {}, onCommitted: receipt => committed.push(receipt.receipt_ref) }));
          await sb.turns(3);
          const modal = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '停机计划 · M3');
          const statusLines = () => modal().findAll(n => n.attributes && n.attributes.role === 'status').map(n => n.textContent);
          const first = held();
          reads.push(first.promise);
          const inputs = sb.document.findAll(n => n.tagName === 'INPUT');
          sb.change(inputs[0], '2026-10-12T08:00:00');
          sb.change(inputs[1], '2026-10-12T10:00:00');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns(4);
          sameJson(statusLines(), ['正在刷新停机记录…'], '4: 写后读进行中只有 SavedResult 一条状态行');
          first.reject(Object.assign(new Error('停机回读503'), { status: 503, code: 'service_unavailable' }));
          await sb.turns(4);
          sameJson(statusLines(), [], '4: 读回失败时不再另写一行保存完成');
          assert(modal().textContent.includes('已保存成功，但停机记录还没刷新到最新。请点「刷新保存结果」核对。'), '4: 读回失败由 SavedResult 说明已保存、还没刷新');
          const second = held();
          reads.push(second.promise);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新保存结果'));
          await sb.turns(2);
          sameJson(statusLines(), ['正在刷新停机记录…'], '4: 重新读回进行中仍只有 SavedResult 一条状态行');
          second.resolve(downtimes(tok('3')));
          await sb.turns(4);
          sameJson(committed, [tok('r')], '4: 读回后把回执交给宿主一次');
          sameJson(statusLines(), [], '4: 结算落定、表单复位后不留状态行');
          m.unmount();
        }
        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True
