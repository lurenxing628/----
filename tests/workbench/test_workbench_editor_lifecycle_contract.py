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
  doc.find = pred => doc.body.find(pred);
  doc.findAll = pred => doc.body.findAll(pred);
  return doc;
}

function createSandbox(stubs = {}) {
  const doc = createMinimalDocument();
  const ctx = vm.createContext({
    console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
    DOMException, AbortController, URL, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
    MessageChannel, performance, HTMLIFrameElement: class {},
    addEventListener() {}, removeEventListener() {},
    requestAnimationFrame: fn => setTimeout(fn, 0), cancelAnimationFrame: clearTimeout,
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
            basis: WB.useWriteBasis(ledger, initRead), scope: { category: 'all' }, command, onClose() {}, onFinish() {},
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

        // 2b. MachineDowntimePanel: 保存后的刷新状态由同一组读取状态派生（自动回读 503 → 手动重读待采用 → 采用后已刷新），
        //     自动回读失败与手动重读失败一样记为最近一次读取失败，锁住新保存。
        {
          const mRef = ref(21);
          let reads = [], dtKeySeq = 0;
          const saved = [];
          const downtimes = token => ({
            data: { entity_ref: mRef, rows: [], reasons: { maintenance: '维保' },
              write_context: { write_token: token, capabilities: { 'machine.downtime_create': true }, blocked_reasons: [] } },
            meta: { source: 'production', snapshot_ref: token },
          });
          const dtApi = {
            downtimes: async () => { const next = reads.shift(); if (next instanceof Error) throw next; return next; },
            command: async (_k, action, _r, body) => { saved.push({ action, write_token: body.write_token }); return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} }; },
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
          reads = [downtimes(tok('1')), Object.assign(new Error('停机回读503'), { status: 503, code: 'service_unavailable' }), downtimes(tok('3'))];
          const m = sb.mount(R.createElement(MachineDowntimePanel, { entity: { ref: mRef, business_code: 'M2' }, onClose() {}, onCommitted() {} }));
          await sb.turns(3);
          const inputs = sb.document.findAll(n => n.tagName === 'INPUT');
          sb.change(inputs[0], '2026-10-12T08:00:00');
          sb.change(inputs[1], '2026-10-12T10:00:00');
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns(4);
          sameJson(saved, [{ action: 'downtime_create', write_token: tok('1') }], '2b: 保存带首读的写票');
          const status = () => sb.document.findAll(n => n.attributes && n.attributes.role === 'status').map(n => n.textContent).join('|');
          const save = () => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存停机计划');
          assert(status().includes('保存结果已确认，列表尚未刷新；请关闭后重新查看。'), '2b: 自动回读 503 后提示列表尚未刷新：' + status());
          assert.equal(save().attributes['data-reason'], '最新停机记录尚未读取成功，请再次读取最新记录。', '2b: 自动回读失败锁住新保存');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录'));
          await sb.turns(3);
          assert(status().includes('保存结果已确认，请采用最新停机记录完成刷新。'), '2b: 手动重读成功后待采用：' + status());
          assert.equal(save().attributes['data-reason'], '请先采用最新停机记录后再保存。');
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('采用最新记录')));
          await sb.turns(2);
          assert(status().includes('已刷新停机记录。'), '2b: 采用后显示已刷新：' + status());
          assert.equal(save().attributes['data-reason'], '', '2b: 采用后恢复保存');
          m.unmount();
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
            source: initSource, operationRef: opRef, command: makeCmd(), onCommitted() {}, onClose() { closedCount++; },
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
            source: initSource, operationRef: opRef, command: makeCmd(),onCommitted() {}, onClose() { closedCount++; },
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
            source: initSource, operationRef: opRef, command: makeCmd(),onCommitted() {}, onClose() {},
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
            source: initSource, operationRef: opRef, command: makeCmd(),onCommitted() {}, onClose() { closedCount++; },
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
            source: initSource, subjectRetired: true, operationRef: opRef, command: makeCmd(), onCommitted() {}, onClose() { closedCount++; },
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
            source: initSource, subjectRetired: true, operationRef: opRef, command: makeCmd(),onCommitted() {}, onClose() { closedCount++; },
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
                list: async () => ({ data: { entities: [], page: { total: 0 } } }),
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
            return R.createElement(OperatorMachinePermissions, { basis, command: makeCmd(), onClose() {}, refreshState: {}, onRefresh() {}, Feedback: () => null });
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
              own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), input: (_k, d) => d, resultRef: () => ref(60),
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
            effective: { is_working: true, periods: [] }, stored: null,
            write_context: { write_token: tok('a'), capabilities: { 'calendar.upsert': true, 'calendar.delete': true }, blocked_reasons: [] },
          };
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'resource-contract.js': { blocked: () => '' },
            'CalendarContract.js': {
              path: 'calendar', draft: () => ({ type: 'work', eff: '100', note: '', periods: [] }), sameDraft: () => true,
              reconcile: (_v, _o, fresh) => ({ draft: { type: 'work', eff: '100', note: '', periods: [] }, notice: '' }),
              input: v => v,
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
            'CalendarFields.jsx': { Fields: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
          const cdProps = () => ({ day, command: makeCmd(), onClose() {}, refreshState: {}, onRefresh() {} });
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
            return R.createElement(BaseEditor, { creating: true, basis, onReadFailure: basis.fail, subjectRetired: false, command: cmd, onClose() {}, onCommitted() {} });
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
          const op = { ref: opRef, business_code: 'OP-10', sequence: 10, label: '车削', source: 'internal', editable: true, resources: {}, machine_ref: mRef, operator_ref: null, setup_hours: 1, unit_hours: 0.5, external_group: null, execution_state: 'pending', issues: [] };
          const batchEntity = {
            ref: bRef, business_code: 'B-85', label: '轴', status: 'pending', protected: false, display_ready_status: 'yes',
            fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
            relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: 0, plan_reference_count: 0, execution_reference_count: 0 },
            materials: { count: 0, requirements: [] }, template: { operation_count: 1, diagnostics: [] }, operations: [op], issues: [],
            write_context: { write_token: tok('w'), capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true }, blocked_reasons: [] },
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
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; },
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
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; },
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          cmd = { ...cmd, unconfirmed: true };
          m2.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose: () => { closed++; },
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
                      draft_ref: d1, status: 'editing', base: { plan_ref: plan1 }, base_identity: { kind: 'official', plan_ref: plan1, version: 1, display_name: '正式采用方案' }, baseline: { version: 1 },
                      time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-12T08:00:00' },
                      comparison: { delivery_summary: {} }, validation: { constraints_status: 'valid' },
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
              fields: ['sent', 'planned', 'returned', 'confirmedState'],
              labels: { sent: '发出', planned: '计划回厂', returned: '实际回厂', confirmedState: '状态' },
              states: { in_transit: '外协中' },
              read: async () => {
                if (readShouldFail) throw new Error('翻页失败');
                return { meta: { snapshot_ref: tok('o') }, data: { items: [row1, row2], page: { number: 1, size: 10, total: 2, pages: 1 } } };
              },
              preview: async () => ({}),
            },
            'OutsourcingSession.js': { memberConflict: () => '', input: () => ({}) },
            'ResourceControls.jsx': controlsStub(R),
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchTerms.js': { outcomes: { done: x => x } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-g', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/query.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          const cmd = { busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, saved: null, error: null, rejection: null, runRefresh: fn => fn(), clearRejection() {}, abandon() {} };
          const m = sb.mount(R.createElement(Editor, { item: null, command: cmd, onClose() {}, onFinish() {}, onOpen() {} }));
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

        // 4. OperatorCalendarPanel: mode === 'range' renders independently of monthly editorData so month failure never hides range clear.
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
            },
            'resource-api.js': {
              forNamespace: () => ({
                query: async () => { if (failMonth) throw new Error('本月个人日历读取失败'); return {}; },
                preview: async () => ({ data: { count: 2, days: [{ date: '2026-10-01' }], range: { start_date: '2026-10-01', end_date: '2026-10-31' }, write_context: { write_token: tok('r'), capabilities: { 'operator.calendar_range_clear': true }, blocked_reasons: [] } } }),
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
          // Switch to range clear mode even though editorData === null
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '按日期范围清除'));
          await sb.turns();
          const previewBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检要清除的日期');
          assert(previewBtn && !previewBtn.disabled, 'RangeClear renders and stays usable when monthly editorData failed');
          sb.click(previewBtn);
          await sb.turns();
          const confirmBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认清除 2 天');
          assert(confirmBtn && !confirmBtn.disabled, 'RangeClear confirmation button is reachable independent of monthly read');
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
            list: async () => ({ data: { entities: [], page: { total: 0 } } }),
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
            return R.createElement(OperatorMachinePermissions, { basis, command: liveCmd, onClose() {}, refreshState: {}, onRefresh() {}, Feedback: () => null });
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
          const agreeCb = sbT.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          sbT.change(agreeCb, '', true);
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
            'CalendarFields.jsx': { RefreshResult: () => null },
          };
          const getMod2 = sb2.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'CalendarDefaultsDialog.jsx']);
          const { useCommand: useCdCmd } = getMod2('shared/session/command-session.js');
          const { CalendarDefaultsDialog } = getMod2('CalendarDefaultsDialog.jsx');
          let liveCdCmd = null;
          function CdHost() {
            liveCdCmd = useCdCmd(calApiMock);
            return R2.createElement(CalendarDefaultsDialog, { command: liveCdCmd, onClose() {} });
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
              readView: () => {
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
            command: cmd, onCommitted() {}, onClose() {},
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
              fields: ['sent', 'planned', 'returned', 'confirmedState'],
              labels: { sent: '发出', planned: '计划回厂', returned: '实际回厂', confirmedState: '状态' },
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
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'os-r2', confirmLeave: async () => true },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'OutsourcingSession.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          const cmd = { busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, saved: null, error: null, rejection: null, runRefresh: fn => fn(), clearRejection() {}, abandon() {} };
          const m = sb.mount(R.createElement(Editor, { item: null, command: cmd, onClose() {}, onFinish() {}, onOpen() {} }));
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
          assert(selectedBar.textContent.includes('不同供应商'), 'MINOR 4: refreshed supplier conflict immediately reflected in selected bar');
          // Attempt preview -> MUST be intercepted locally instead of submitting stale s1 snapshot
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检核对'));
          await sb.turns();
          assert.equal(previewCalls, 0, 'MINOR 4: stale selection conflict blocks preview before sending');
          assert(sb.document.body.textContent.includes('同一供应商'));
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
            return R.createElement(ResourceForms, { kind: 'material', action: 'update', basis, readLatest: async () => m11Read, command: m11Cmd, onClose() {}, refreshState: {}, onRefresh() {} });
          }
          const m = sb.mount(R.createElement(M11Host));
          const unitInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.name === 'unit');
          assert.equal(unitInput.disabled, true, 'MINOR 11-1: referenced material disables unit input');
          assert(sb.document.body.textContent.includes('已被 3 条批次物料需求引用'), 'MINOR 11-1: unit hint explains batch requirement lock');
          m.unmount();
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
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '王工', error: null }), write: () => ({ error: null }) },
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
          sb.ctx.ReactDOM.flushSync(() => sess.setConsent(true));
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
                child_code: 'B-310-1', quantity: 5, remaining_quantity: 5, materials: [],
                write_context: { write_token: tok('s'), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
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
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看可做数量'));
          await sbS.turns();
          splitDetailDef.res({ meta: { source: 'production', snapshot_ref: tok('1') }, data: { ref: bRef, business_code: 'B-310', fields: { quantity: 10 }, write_context: { write_token: tok('1') } } });
          await sbS.turns();
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认拆批并选择子批'));
          await sbS.turns();
          assert.equal(liveSplitCmd.unconfirmed, true, 'MAJOR 1: BatchSplitPanel enters unconfirmed on timeout');
          // R3-OD18a + MAJOR 2: Trigger re-preview from inside the modal footer button; error renders inside modal!
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检可做数量'));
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
            return R.createElement(BaseEditor, { creating: true, basis: createBasis, onReadFailure: createBasis.fail, subjectRetired: false, command: cmd, onClose() {}, onCommitted() {} });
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
          let cfgDef = null, cfgCalls = 0, cfgSaveKeys = [], saveShouldTimeout = true, latestCmd = null, prompts = 0;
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
                if (saveShouldTimeout) throw Object.assign(new Error('配置超时'), { code: 'timeout', confirmedUncommitted: false });
                return { kind: 'config', command: { receipt_ref: tok('r'), result: 'committed' }, data: { config: makeCfg('12', tok('2')).data } };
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
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {},
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          m.unmount();
          previewDef(mkRangePrev(tok('a')));
          await sb.turns();
          sameJson(released, [tok('a')], 'MAJOR 4: late preview arriving after unmount is immediately released');

          // MINOR 4: confirmedUncommitted rejection (even with revoked=false, e.g. 422 field error) clears dead preview
          const m2 = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {},
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          previewDef(mkRangePrev(tok('b')));
          await sb.turns();
          assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('确认全部')), 'Preview rendered before rejection');
          cmd = { ...cmd, phase: 'rejected', revoked: false, error: Object.assign(new Error('校验失败'), { confirmedUncommitted: true, status: 422, fields: [{ path: 'note', message: '过长' }] }) };
          m2.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: cmd, onClose() {},
          }));
          await sb.turns();
          assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent.includes('确认全部')), 'MINOR 4: confirmedUncommitted clears dead preview');
          m2.unmount();

          // MINOR 3: unconfirmed preview passes replace_preview_ref; unconfirmed back/close releases lease before abandon!
          released.length = 0; replaceRefs.length = 0; abandonCalls = 0;
          const crM3Frozen = Object.freeze({ requestKey: 'cr-m3' });
          let unconfCmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, error: null, isUnconfirmed: () => Boolean(unconfCmd.unconfirmed), frozen: () => (unconfCmd.unconfirmed ? crM3Frozen : null), reset: () => true, abandon() { abandonCalls++; unconfCmd = { ...unconfCmd, unconfirmed: false }; }, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const m3 = sb.mount(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {},
          }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          previewDef(mkRangePrev(tok('c')));
          await sb.turns();
          unconfCmd = { ...unconfCmd, phase: 'rejected', unconfirmed: true, error: Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) };
          m3.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {},
          }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          assert.equal(replaceRefs.at(-1), tok('c'), 'MINOR 3: unconfirmed re-preview sends replace_preview_ref');
          previewDef(mkRangePrev(tok('d')));
          await sb.turns();
          assert.equal(abandonCalls, 1, 'MINOR 3: successful re-preview abandons old unconfirmed key');
          unconfCmd = { ...unconfCmd, phase: 'rejected', unconfirmed: true, error: Object.assign(new Error('请求超时，提交结果未知。'), { code: 'timeout', confirmedUncommitted: false }) };
          m3.render(R.createElement(CalendarRangeDialog, {
            month: { year: 2026, month: 10 }, defaultPeriods: [], command: unconfCmd, onClose() {},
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
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/query.js', 'OutsourcingContract.js', 'OutsourcingSession.js', 'OutsourcingControls.jsx']);
          const { Editor } = getMod('OutsourcingControls.jsx');
          let replayed = 0;
          const osFrozen = Object.freeze({ requestKey: 'outsourcing-' + 'd'.repeat(48) });
          const cmd = { busy: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => osFrozen, saved: null, error: new Error('超时'), rejection: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: () => { replayed++; } };
          const m = sb.mount(R.createElement(Editor, { item: null, command: { ...cmd, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null }, onClose() {}, onFinish() {}, onOpen() {} }));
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
          m.render(R.createElement(Editor, { item: null, command: cmd, onClose() {}, onFinish() {}, onOpen() {} }));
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
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(401), batch_id: 'B-401' }], excluded_batches: [], counts: { selected_tasks: 3 }, warnings: [],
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
            'RunPresentation.js': { stage: String, elapsed: () => '0s' },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(RR).ErrorBox },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-m2', confirmLeave: async () => { confirmLeaveCalls++; return true; }, clearOwner() {} },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => mkRunPrev(inRef),
              accept: async () => { acceptCalls++; throw Object.assign(new Error('提交超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getModR = sbR.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getModR('RunJobPanel.jsx');
          const mR = sbR.mount(RR.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 10),
            preflightOwner: null,
            onRecheck: (body) => new Promise((res, rej) => { recheckDef = { res, rej, body }; }),
            onNavigate() {},
          }));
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
            'CalibrationAdoptionAPI.js': { binding: () => ({}), input: d => d, preview: async () => ({}), adopt: async () => ({}) },
          };
          const getModC = sbC.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'CalibrationAdoptionState.js', 'CalibrationAdoptionControls.jsx']);
          const { useSession: useCalSession } = getModC('CalibrationAdoptionState.js');
          const { Dialog: CalDialog } = getModC('CalibrationAdoptionControls.jsx');
          let calSess = null;
          const calDetail = { suggestion: { template_operation_ref: ref(410), template_snapshot: tok('a'), part_no: 'P1', sequence: 10, operation_label: '车', template_revision: 1, old_unit_hours: 1, suggested_unit_hours: 1.2, sample_count: 3, excluded_count: 0 }, samples: [] };
          function CalHost() {
            calSess = useCalSession({
              selected: ref(410), detail: calDetail, loading: false, detailError: null, stale: false,
              onStageRefresh: async () => { throw new Error('模板列表读取失败'); }, onCommitted() {},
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
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(501), batch_id: 'B-501' }], excluded_batches: [], counts: { selected_tasks: tasks }, warnings: [],
          });
          let rjKeySeq = 0;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++rjKeySeq).toString(16).padStart(48, '0') },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunPresentation.js': { stage: String, elapsed: () => '0s' },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-r5', confirmLeave: async () => { confirmLeaveCalls++; return true; }, clearOwner() {} },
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
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 17, 3),
            preflightOwner: null,
            onRecheck: body => new Promise((res, rej) => { recheckDef = { res, rej, body }; }),
            onNavigate() {},
          }));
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

        // 5. MIN4: ResourceWorkspace cross-category save waits for current view list reload and reports error if it fails.
        {
          const mRef = ref(530), oRef = ref(531);
          let failMachineReload = false, machineReads = 0, lastFormProps = null, lastDetailProps = null;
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
              resultRef: (res, fallback) => res && res.data && res.data.entity_ref || fallback,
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
              useCounts: () => ({ summary: { reload() {} } }),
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
          assert.equal(lastFormProps.refreshState.done, undefined, 'MIN4: failed current list reload must NOT report done=true');
          assert(lastFormProps.refreshState.error && lastFormProps.refreshState.error.message.includes('当前设备列表刷新超时'), 'MIN4: exposes current list reload error');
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
            'OutsourcingWorkspace.jsx': () => null,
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
            'RunPresentation.js': { stage: String, elapsed: () => '0s', step: () => 'ready' },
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
              preferences: async () => ({ data: { input: baseInput } }),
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
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunJobControls.jsx', 'RunJobPanel.jsx', 'PreflightWorkspace.jsx']);
          const { PreflightWorkspace } = getMod('PreflightWorkspace.jsx');
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(PreflightWorkspace, {
            initialContext: {}, onNavigate() {},
            renderRunPanel: (data, opts) => R.createElement(RunJobPanel, { preflight: data, preflightOwner: opts.confirmationOwner, onRecheck: opts.onRecheck, onNavigate() {} }),
          }));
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

        // 2. R5-MIN01: RunJobControls Budget Enter + immediate blur while confirmLeave is pending
        //    must NOT fire duplicate commit / confirmLeave / drop intentSeq.
        {
          let resolveConfirm = null, confirmLeaveCalls = 0, recheckCalls = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const mkPreflight = (inRef, secs) => ({
            input_ref: inRef,
            normalized_input: { batch_refs: [ref(610)], start_date: '2026-10-12', end_date: '2026-10-15', material_strategy: 'all', ready_check: true, missing_resource_policy: 'skip', completed_policy: 'keep', time_budget_seconds: secs },
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(610), batch_id: 'B-610' }], excluded_batches: [], counts: { selected_tasks: 2 }, warnings: [],
          });
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '2'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunPresentation.js': { stage: String, elapsed: () => '0s' },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox },
            'WorkbenchGuards.js': {
              useDirtyGuard: () => 'rj-r6-min01',
              confirmLeave: () => new Promise(res => { confirmLeaveCalls++; resolveConfirm = res; }),
              clearOwner() {},
            },
            'RunJobAPI.js': {
              terminal: () => false,
              preview: async inRef => ({ input_ref: inRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] }),
              accept: async () => { throw Object.assign(new Error('提交超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
          const { RunJobPanel } = getMod('RunJobPanel.jsx');
          const m = sb.mount(R.createElement(RunJobPanel, {
            preflight: mkPreflight(tok('1'), 17), preflightOwner: null,
            onRecheck: async body => { recheckCalls++; return { data: mkPreflight(tok('2'), body.time_budget_seconds), commit: () => true }; },
            onNavigate() {},
          }));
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

        // 3. R5-MIN02: RunAdoptionAction, TrialAdoptionState & CalibrationAdoptionState keep consent=true
        //    when re-inspect fails while unconfirmed, and clear consent atomically when re-inspect succeeds.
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
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李工' }), write() {}, useHint: () => '' },
            'RunAdoptionAPI.js': {
              input: d => ({ confirm: true, reason: d.reason, declared_operator: d.declared_operator }),
              preview: async () => { if (previewFail) throw new Error('重检网络超时'); return mkRunPrev('b'); },
              adopt: async () => { if (adoptFail) throw Object.assign(new Error('采用超时'), { code: 'timeout', confirmedUncommitted: false }); return { data: { plan_ref: ref(622) } }; },
            },
            'RunAdoptionControls.jsx': {
              Button: controlsStub(RA).Button,
              Dialog: ({ consent, onConsent, onChange, onPreview, onConfirm, unconfirmed }) => RA.createElement('div', { 'data-consent': String(consent), 'data-unconfirmed': String(unconfirmed) },
                RA.createElement('button', { onClick: () => onChange({ reason: '确认采用', declared_operator: '李工' }) }, '填草稿'),
                RA.createElement('button', { onClick: () => onConsent(true) }, '勾选同意'),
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
          sbA.click(sbA.document.find(n => n.textContent === '勾选同意'));
          sbA.click(sbA.document.find(n => n.textContent === '确认采用'));
          await sbA.turns();
          const boxA = () => sbA.document.find(n => n.attributes && 'data-consent' in n.attributes);
          assert.equal(boxA().attributes['data-unconfirmed'], 'true');
          assert.equal(boxA().attributes['data-consent'], 'true');
          // Re-inspect while unconfirmed -> preview fails -> consent MUST remain true!
          previewFail = true;
          sbA.click(sbA.document.find(n => n.textContent === '重新预检'));
          await sbA.turns();
          assert.equal(confirmCalls, 1);
          assert.equal(boxA().attributes['data-unconfirmed'], 'true', 'R5-MIN02(Run): failed re-inspect keeps unconfirmed');
          assert.equal(boxA().attributes['data-consent'], 'true', 'R5-MIN02(Run): failed re-inspect does NOT prematurely clear consent');
          // Re-inspect succeeds -> consent clears atomically with abandon()!
          previewFail = false;
          sbA.click(sbA.document.find(n => n.textContent === '重新预检'));
          await sbA.turns();
          assert.equal(boxA().attributes['data-unconfirmed'], 'false');
          assert.equal(boxA().attributes['data-consent'], 'false', 'R5-MIN02(Run): successful re-inspect clears consent atomically');
          mA.unmount();

          // (b) TrialAdoptionState
          let trialPreviewFail = false, trialSess = null;
          const sbT = createSandbox({});
          const RT = sbT.ctx.React;
          sbT.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '4'.repeat(48) },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'ta-min02', confirmLeave: async () => true, clearOwner() {} },
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李工' }), write() {}, useHint: () => '' },
            'RunAdoptionAPI.js': { input: d => ({ confirm: true, reason: d.reason, declared_operator: d.declared_operator }) },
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
          sbT.ctx.ReactDOM.flushSync(() => trialSess.setConsent(true));
          await sbT.turns();
          await trialSess.submit(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, true);
          assert.equal(trialSess.consent, true);
          trialPreviewFail = true;
          await trialSess.inspect(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, true, 'R5-MIN02(Trial): failed re-inspect keeps unconfirmed');
          assert.equal(trialSess.consent, true, 'R5-MIN02(Trial): failed re-inspect keeps consent=true');
          trialPreviewFail = false;
          await trialSess.inspect(); await sbT.turns();
          assert.equal(trialSess.unconfirmed, false);
          assert.equal(trialSess.consent, false, 'R5-MIN02(Trial): successful re-inspect clears consent atomically');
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
              input: d => d,
              preview: async () => { if (calPreviewFail) throw new Error('定额重检失败'); return { suggestion: calDetail.suggestion, validation: { can_adopt: true }, write_context: { write_token: tok('c'), capabilities: { 'calibration.adopt': true } } }; },
              adopt: async () => { throw Object.assign(new Error('定额采用超时'), { code: 'timeout', confirmedUncommitted: false }); },
            },
          };
          const getModC = sbC.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'CalibrationAdoptionState.js']);
          const { useSession: useCalSession } = getModC('CalibrationAdoptionState.js');
          function CalHost() {
            calSess = useCalSession({
              selected: ref(627), detail: calDetail, loading: false, detailError: null, stale: false,
              onStageRefresh: async () => ({ commit: () => true }), onCommitted() {},
            });
            return null;
          }
          const mC = sbC.mount(RC.createElement(CalHost));
          await sbC.turns();
          sbC.ctx.ReactDOM.flushSync(() => calSess.change({ reason: '定额校准', declared_operator: '李工' }));
          await sbC.turns();
          await calSess.inspect(); await sbC.turns();
          sbC.ctx.ReactDOM.flushSync(() => calSess.setConsent(true));
          await sbC.turns();
          await calSess.submit(); await sbC.turns();
          assert.equal(calSess.unconfirmed, true);
          assert.equal(calSess.consent, true);
          calPreviewFail = true;
          await calSess.inspect(); await sbC.turns();
          assert.equal(calSess.unconfirmed, true, 'R5-MIN02(Cal): failed re-inspect keeps unconfirmed');
          assert.equal(calSess.consent, true, 'R5-MIN02(Cal): failed re-inspect keeps consent=true');
          calPreviewFail = false;
          await calSess.inspect(); await sbC.turns();
          assert.equal(calSess.unconfirmed, false);
          assert.equal(calSess.consent, false, 'R5-MIN02(Cal): successful re-inspect clears consent atomically');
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
            write_context: { write_token: tok('a'), capabilities: { transition: true, reopen: false } },
          } } };
          const outCmd = { busy: false, saved: null, error: null, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, ledger: WB.createBasisLedger(), clearRejection() {}, abandon() {}, runRefresh: fn => fn(), replay: async () => {}, submit: async () => {} };
          const OutHost = () => R.createElement(DashboardHandling, {
            basis: WB.useWriteBasis(outCmd.ledger, outRead), scope: { category: 'all' }, command: outCmd, onClose() { closed++; }, onFinish() {},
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
          const listCalls = [], histCalls = [], compareCalls = [];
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
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
            'OutsourcingWorkspace.jsx': () => null,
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
            process_label: '外协电镀', machine_ref: null, operator_ref: null, supplier_ref: sup1, source: 'external',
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
            process_label: '磨削', machine_ref: mOld, operator_ref: o1, source: 'internal',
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
          assert.equal(M.barLabel({ task: beforeTask1, baseline: true, seg: beforeTask1.occupied_segments[0] }, 'machine', prepared.baselineLabels), '车床-旧名');
          assert.equal(M.barLabel({ task: liveTask, baseline: false, seg: liveTask.occupied_segments[0] }, 'machine', prepared.labels), '车床-新名');
          assert(M.taskTitle(beforeTask1, 0, prepared.baselineLabels, false, true).includes('车床-旧名'), 'R5-MIN05: baseline taskTitle uses frozen name');
          assert(M.taskTitle(liveTask, 0, prepared.labels, false, false).includes('车床-新名'), 'R5-MIN05: live taskTitle uses live name');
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
          // R6-MIN02: TaskDetail viewing selected.before shows frozen supplier label (电镀厂-旧名), while current shows live (电镀厂-新名)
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
          assert(sb.document.body.textContent.includes('电镀厂-新名'),
            'R6-MIN02: TaskDetail displays live supplier label when viewing current task');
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
              labels: { sent: '发出时间', planned: '计划回厂', returned: '实际回厂', in_transit: '外协在途', returned_state: '已回厂' },
              states: { in_transit: '外协在途', returned: '已回厂' },
              fields: ['sent', 'planned', 'returned', 'confirmedState'],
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
            },
            'OutsourcingSession.js': { input: () => ({}), memberConflict: () => '' },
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
            onClose() {}, onFinish() {}, onOpen() {},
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
            'ProcessRouteDraft.js': { fromEntity: () => [], serialize: () => '', parse: () => [] },
            'ResourceControls.jsx': controlsStub(RP),
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const getModP = sbP.load(['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'ProcessRouteEntry.jsx']);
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
            reloadingPart: false, refreshState: {}, onRefresh() {}, active: true, disabled: false, subjectRetired: false,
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
          const confirmBody = FileC.confirmInput({ preview_ref: tok('f'), affected_groups: [], zero_review_required: false }, []);
          assert.deepEqual(JSON.parse(JSON.stringify(confirmBody)), { preview_ref: tok('f'), discard_group_refs: [], confirm_zero_unit_hours: false }, 'R5-OD49: ProcessFileContract.confirmInput takes 2 args without unreachable zero param');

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
            const EditorHost = ({ source, ...props }) => RB.createElement(BaseEditor, { ...props, basis: useWriteBasis(props.command.ledger, source) });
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
            // Create mode: edit quantity='10' & due_date='2026-10-20', leave business_code & part_ref empty -> submit fails & passes exact non-duplicated fieldErrors
            const mCreate = sbB.mount(RB.createElement(EditorHost, {
              creating: true, source: createSource,
              command: cmdB, onClose() {}, onCommitted() {},
            }));
            await sbB.turns();
            const createInputs = sbB.document.findAll(n => n.tagName === 'INPUT');
            sbB.change(createInputs[1], '10');
            decCounts.clear(); dateCounts.clear();
            sbB.change(createInputs[2], '2026-10-20');
            assert.equal(decCounts.get('10'), 1, 'R6-OD-30: final create draft memoizes quantity parse once');
            assert.equal(dateCounts.get('2026-10-20'), 1, 'R6-OD-30: final create draft memoizes due_date parse once');
            sbB.submitForm(sbB.document.find(n => n.tagName === 'FORM'));
            await sbB.turns();
            assert(sbB.document.body.textContent.includes('请核对标红的项。'), 'R6-OD-30: invalid create submit displays validation alert');
            sameJson(lastFieldErrors, [
              { path: 'business_code', message: '请填写批次号。' },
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
              ref: batchRef, business_code: 'B-702', label: '主轴批', display_ready_status: 'yes',
              fields: { quantity: 5, due_date: '2026-10-15', priority: 'normal', ready_status: 'yes', ready_date: null, remark: null },
              relationships: { part_no: 'P-701', material_requirement_count: 0 },
              write_context: { write_token: tok('u'), capabilities: { 'batch.update': true }, blocked_reasons: [] },
            };
            const mUpdate = sbB.mount(RB.createElement(EditorHost, {
              creating: false, source: { meta: { source: 'production' }, data: existingBatch },
              command: cmdB, onClose() {}, onCommitted() {},
            }));
            assert.equal(nonStringDecInputs.length, 0, 'R7-OD-20b: original.fields.quantity is compared directly as number without parseDecimalText');
            // BaseFields in update mode: [0]=business_code(readOnly), [1]=part(readOnly), [2]=quantity, [3]=due_date
            const editableInputs = sbB.document.findAll(n => n.tagName === 'INPUT');
            sbB.change(editableInputs[2], '12');
            decCounts.clear(); dateCounts.clear();
            sbB.change(editableInputs[3], '2026-10-25');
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
            effective_config: { hold_window_source: 'default', hold_window: null },
            run_options: { primary_objective: 'tardiness', target_objectives: ['tardiness'], time_budget_seconds: secs, algo_mode: 'unified' },
            included_batches: [{ batch_ref: ref(801), batch_id: 'B-801' }], excluded_batches: [],
            counts: { selected_tasks: tasks }, warnings: [],
          });
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + '8'.repeat(48) },
            'resource-contract.js': { fieldErrors: () => [], stale: () => false },
            'ResourceControls.jsx': Object.assign(controlsStub(R), { Pager: () => null }),
            'WorkbenchTerms.js': { material_strategy: () => '全齐', missing_resource_policies: { skip: '跳过' }, completed_policies: { keep: '保留' }, hold_window: () => '不设', condition_value: () => '统一', run_status: String },
            'RunPresentation.js': { stage: String, elapsed: () => '0s', step: () => 'ready' },
            'RunGenerationContract.js': { budget: n => Number.isInteger(n) && n >= 1, objectiveLabel: String },
            'WorkbenchFormat.js': { date: String, dateTime: String },
            'WorkbenchReferences.jsx': { WorkbenchError: controlsStub(R).ErrorBox, WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'rj-b4', confirmLeave: async () => true, clearOwner() {} },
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
          const getMod = sb.load(['shared/contract/kit.js', 'shared/session/command-session.js', 'RunJobControls.jsx', 'RunJobPanel.jsx']);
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
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
          const m = sb.mount(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {} }));
          sb.submitForm(sb.document.find(n => n.tagName === 'FORM'));
          await sb.turns();
          assert.equal(signals[0], undefined, 'B4: CalendarRangeDialog does NOT pass AbortSignal to /range/preview');
          activeFrozen = e1Frozen;
          m.render(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {} }));
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预览'));
          await sb.turns();
          assert.equal(previewCalls, 2);
          // Switch active unconfirmed intent to E2 before E1 re-preview resolves
          activeFrozen = e2Frozen;
          m.render(R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: makeCmd(), onClose() {} }));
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
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
          const mM4 = sbM4.mount(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {} }));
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
          mM4.render(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {} }));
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
          mM4.render(RM4.createElement(CRD, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: mkM4Cmd(), onClose() {} }));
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
              readView: async sc => {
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

          // (d) CalibrationAdoption 404 entity_not_found -> recoverable inactive/out_of_scope (locks inputs/inspect/submit, keeps 刷新所选模板 & 关闭 enabled, distinguishes step-1 list 404 vs step-2 templateNotFound 404, recovers on stageRefresh)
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
          const calDet = { suggestion: { template_operation_ref: ref(830), template_snapshot: tok('s'), part_no: 'P-830', sequence: 10, operation_label: '磨', template_revision: 1, old_unit_hours: 1, suggested_unit_hours: 0.8, sample_count: 3, excluded_count: 0 }, samples: [] };
          function CalHost() {
            calSess = useCalSess({
              selected: ref(830), detail: calDet, loading: false, detailError: null, stale: false,
              onStageRefresh: async () => {
                if (stageRefreshMode === 'list404') throw Object.assign(new Error('统计范围不存在'), { status: 404, code: 'entity_not_found' });
                if (stageRefreshMode === 'detail404') throw Object.assign(new Error('模板已移除'), { status: 404, code: 'entity_not_found', templateNotFound: true });
                return { commit: () => true };
              },
              onCommitted() {},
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
          // Step-1 list 404 (without templateNotFound) does NOT mark inactive: parent detail stays intact, error is shown, and 检查是否可采用 stays enabled!
          stageRefreshMode = 'list404';
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板'));
          await sbC.turns(3);
          assert.equal(calSess.inactive, false, 'M3: step-1 list 404 without templateNotFound does not mark template out_of_scope');
          assert(sbC.document.body.textContent.includes('统计范围不存在'), 'M3: step-1 list 404 error is displayed inside modal');
          assert.equal(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '检查是否可采用').disabled, false, 'M3: step-1 list 404 preserves parent detail and keeps inspect enabled');
          // Step-2 detail 404 (with templateNotFound: true) marks inactive
          stageRefreshMode = 'detail404';
          sbC.click(sbC.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新所选模板'));
          await sbC.turns(3);
          assert.equal(calSess.inactive, true, 'M3: step-2 templateNotFound 404 marks CalibrationAdoption inactive');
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
                  rows: [], deleted: [], warnings: [],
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
          const getModE = sbE.load(['shared/contract/kit.js', 'shared/ui/file-input.js', 'BatchContract.js', 'BatchControls.jsx', 'BatchForms.jsx', 'BatchFiles.jsx']);
          const { Preview: BatchPreview } = getModE('BatchForms.jsx');
          const BatchFiles = getModE('BatchFiles.jsx').default;
          const idleCmd = commandStub({ phase: 'idle', busy: false, refreshing: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon() {}, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {}, replay: async () => {} });
          const expiredDeletePrev = {
            operation: 'batch.bulk_confirm', action: 'delete', preview_ref: tok('d'),
            rows: [{ entity_ref: ref(840), before: { business_code: 'B-DEL', relationships: { part_no: 'P1', material_requirement_count: 0 }, fields: {}, operations: [] }, after: null }],
            warnings: [], write_context: { write_token: tok('w'), expires_at: '2020-01-01T00:00:00Z', capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] },
          };
          const mDel = sbE.mount(RE.createElement(BatchPreview, { preview: expiredDeletePrev, confirmable: true, command: idleCmd, onClose() {}, onCommitted() {} }));
          assert.equal(sbE.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox').disabled, true, 'B4: expired BatchForms.Preview disables acknowledged checkbox');
          assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除').disabled, true, 'B4: expired BatchForms.Preview disables confirm delete button');
          const unconfCmd = { ...idleCmd, phase: 'rejected', unconfirmed: true, isUnconfirmed: () => true, frozen: () => ({ requestKey: 'del-u' }) };
          mDel.render(RE.createElement(BatchPreview, { preview: expiredDeletePrev, confirmable: true, command: unconfCmd, onClose() {}, onCommitted() {} }));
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
              issues: [], external_groups: [],
              operations: [{
                ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
                op_type_ref: ot1, op_type_label: '车削', supplier_ref: null, supplier_label: null,
                external_group_ref: null, external_days_source: null,
                setup_hours: 1, unit_hours: 2, external_days: null,
                confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
                issues: [],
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
          sb.click(panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
          await sb.turns(3);
          sb.click(panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
          await sb.turns(2);
          const unlockedSaveBtn = panelOf('hours').find(n => n.tagName === 'BUTTON' && n.textContent === '保存工时');
          assert.equal(unlockedSaveBtn.disabled, false, 'R2-M1: successful refresh + accept clears the detail basis loadFailed and unlocks save');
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
            'CalendarFields.jsx': { Fields: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
            admittedContext: { month: '2026-10' }, onCommitted() {}, onOpenFile() {},
            summaryState: { loading: false, error: null, result: null, reload() {} },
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
              onClose() {}, refreshState: {}, onRefresh() {}, Feedback: () => null,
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

        // ④ CalibrationWorkspace: closing detail while list read is in flight settles listState.loading=false on both 200 and 500
        {
          const tplRef = ref(930);
          let pendingList = null, listCalls = 0, detailCalls = 0;
          const mkCalList = (ver, total) => ({
            meta: { snapshot_ref: tok(String(ver)), as_of: '2026-10-12T08:00:00' },
            data: {
              summary: { total, over_20_percent: 0, suggested: 1, insufficient_data: 0 },
              source_constraints: [],
              items: [{
                suggestion_ref: tplRef, template_operation_ref: tplRef,
                part_no: 'P-930', part_name: '齿轮', sequence: 10, operation_label: '车削', source: 'internal',
                old_unit_hours: 1, suggested_unit_hours: 0.8, sample_count: 5,
                deviation_percent: -20, over_20_percent: false, status: 'suggested',
              }],
              page: { number: 1, size: 20, total, pages: 1 },
            },
          });
          const sbCW = createSandbox({});
          const RCW = sbCW.ctx.React;
          const cwCtrl = controlsStub(RCW);
          sbCW.ctx.__wbStubs = {
            'CalibrationAPI.js': {
              initial: ctx => ({ page: 1, size: 20, sort: 'part_no', direction: 'asc', column_filters: {}, query: '', source: null, status: 'all', deviation: 'all', part_ref: null, ...(ctx && ctx.scope) }),
              sorts: { part_no: '图号' },
              facetScope: s => s,
              exportReason: () => '',
              readView: () => {
                listCalls++;
                if (pendingList) return pendingList;
                return Promise.resolve(mkCalList(1, 5));
              },
              detail: async () => {
                detailCalls++;
                return { meta: { snapshot_ref: tok('1') }, data: { suggestion: { suggestion_ref: tplRef, template_operation_ref: tplRef }, samples: [] } };
              },
            },
            'ResourceControls.jsx': cwCtrl,
            'ResourceTableHeader.jsx': () => null,
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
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
          mCW.unmount();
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
              relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [],
              operations: [{
                ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
                op_type_ref: ot1, op_type_label: '车削', supplier_ref: null, supplier_label: null,
                external_group_ref: null, external_days_source: null, setup_hours: 1, unit_hours: 2, external_days: null,
                confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
                issues: [],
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
            'shared/session/command-session.js', 'shared/session/preview-session.js',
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
          // 关窗：填写未保存先进放弃确认，再经真实 close(true) 调 command.reset() 关闭
          sb.click(inModal('取消'));
          await sb.turns(2);
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '放弃填写并关闭'));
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
            relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [],
            operations: [{
              ref: op1, sequence: 10, label: '车削', status: 'active', source: 'internal',
              op_type_ref: ot1, op_type_label: '车削', supplier_ref: null, supplier_label: null,
              external_group_ref: null, external_days_source: null, setup_hours: 1, unit_hours: 2, external_days: null,
              confirmation: { source: sourceConfirmed ? confirmed : unconfirmed, hours: unconfirmed }, issues: [],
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
            changes: { added: [], removed: [], retained: [10], same_sequence_changed: [10] },
            operations: [{ sequence: 10, op_type_name: '铣削', op_type_ref: ot1, source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '工种默认', issues: [] }],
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
            'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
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
          const save = () => ui.button(ui.entry(), '确认保存路线');
          assert.equal(save().disabled, false, '①: 预检通过后可确认保存路线');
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

        // ④ 路线“采用最新资料”先拿新读取 B 的快照解析本地文本；B 被判过期就登记 B（不是草稿依据 A），保留文本；
        //    再刷新到 C 后可采用，依据换成 C，读快照票 S3 可预检。
        {
          const { sb, state, ui } = await mountDetail(mkPart({ snap: S1, token: T1 }));
          await ui.openEntry();
          sb.change(ui.routeText(), '10: 铣削');
          const accept = () => ui.button(ui.entry(), '采用最新资料');
          state.part = mkPart({ snap: S2, token: T2, remark: '外部改过备注' });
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
          state.part = mkPart({ snap: S3, token: T3, remark: '外部又改过备注' });
          sb.click(ui.button(ui.entry(), '刷新最新资料'));
          await sb.turns(3);
          assert.equal(accept().disabled, false, '④: 再刷新到 C 后可采用');
          state.routeAnswers.push(routeOk(P1));
          sb.click(accept());
          await sb.turns(3);
          assert.equal(state.routeCalls.length, 2);
          assert.equal(state.routeCalls[1].snapshot_ref, S3, '④: 采用 C 时拿 S3 解析');
          assert(!accept(), '④: 采用后核对区消失');
          assert.equal(ui.routeText().value, '10: 铣削', '④: 合并后保留本地改动');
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
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '放弃填写并关闭'));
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
          assert(modal().textContent.includes('零件已登记，工艺仍待确认。'), '⑤: 父列表重读期间回执窗照常显示');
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
          const confirm = () => button('确认保存外协段');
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
              R.createElement('div', { hidden: !routeActive, 'data-stage': 'route' }, R.createElement(ProcessRouteEntry, { ...common, active: routeActive, refreshState: {}, onRefresh: noop, onClose: noop })));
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
          sb.click(inStage('source', '保存归属并继续'));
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
            data: { preview_ref: previewRef, can_confirm: true, expires_at: future(), zero_review_required: false, instructions: '核对后确认。',
              affected_groups: [{ ref: groupRef }], rows: [], write_context: { write_token: token, capabilities: {}, blocked_reasons: [] } },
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
          const getMod = sb.load(['ProcessFileActions.jsx']);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          const request = { target_ref: partRef, refs: [partRef], scope: {}, snapshot_ref: tok('s'), page_size: 20 };
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const pickGroups = () => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '勾选解除外协组');
          const chooseFile = () => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name: 'route.xlsx', size: 100 }], value: 'route.xlsx' } }));
          };
          const run = async text => { sb.click(button(text)); await sb.turns(); };

          let m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, onClose() {}, onCommitted() {}, disabled: false }));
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

          m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, onClose() {}, onCommitted() {}, disabled: false }));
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
            data: { preview_ref: previewRef, can_confirm: true, expires_at: future(), zero_review_required: false, instructions: '核对后确认。',
              affected_groups: [], rows: [], write_context: { write_token: token, capabilities: {}, blocked_reasons: [] } },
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
          const getMod = sb.load(['ResourceForms.jsx', 'ProcessFileActions.jsx']);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          const request = { scope: {}, snapshot_ref: tok('s'), page_size: 20, refs: [] };
          const button = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const alerts = () => sb.document.findAll(n => n.attributes && n.attributes.role === 'alert').map(n => n.textContent);
          const chooseFile = name => {
            const input = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(input).onChange({ target: { files: [{ name, size: 100 }], value: name } }));
          };
          const run = async text => { sb.click(button(text)); await sb.turns(); };

          const m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, onClose() {}, onCommitted() {}, disabled: false }));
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
          let monthDay = null, monthFail = null, monthHold = null, keySeq = 0;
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
            'CalendarFields.jsx': { Fields: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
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
              admittedContext: { month: '2026-10' }, onCommitted() {}, onOpenFile() {},
              summaryState: { loading: false, error: null, result: null, reload() {} },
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
            sb.click(btn('取消'));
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

          // ⑥ 日窗开着时宿主换了新的月读：读取进行中网格仍画过渡展示值且格子禁点、保存锁住；
          //    读到的这一天换了新行就先核对，采用后才用新月读的票提交。
          {
            submits.length = 0;
            const hostProps = revision => ({
              admittedContext: { month: '2026-10' }, onCommitted() {}, onOpenFile() {}, externalRevision: revision,
              summaryState: { loading: false, error: null, result: null, reload() {} },
            });
            const host = await mountCalendar(mkDay(tA, 'A'));
            await openDay();
            let releaseMonth = null;
            monthHold = new Promise(resolve => { releaseMonth = resolve; });
            monthDay = mkDay(tB, 'B');
            host.render(R.createElement(ResourceCalendar, hostProps(1)));
            await sb.turns(2);
            const cell = sb.document.find(n => n.attributes && n.attributes['data-calendar-date'] === '2026-10-10');
            assert(cell && cell.disabled, 'M1-③⑥: 宿主重读期间网格仍画过渡展示值且格子禁点');
            assert.equal(btn('保存配置').attributes['data-reason'], '正在读取最新工作日历，请稍候。', 'M1-③⑥: 宿主重读期间没有当前月读，保存锁住');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③⑥: 宿主重读期间直接提交发出 0 条命令');
            monthHold = null; releaseMonth();
            await sb.turns(3);
            assert.equal(btn('保存配置').attributes['data-reason'], '请先核对最新资料。', 'M1-③⑥: 宿主读到这一天的新行后先核对');
            await submitDay();
            assert.equal(submits.length, 0, 'M1-③⑥: 未采用新行时直接提交发出 0 条命令');
            sb.click(btn('采用最新资料'));
            await sb.turns(2);
            await submitDay();
            sameJson(submits.map(row => row.write_token), [tB], 'M1-③⑥: 采用后用新月读的票提交');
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
              onClose() {}, refreshState: {}, onRefresh() {}, Feedback: () => null,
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
            'CalendarFields.jsx': { RefreshResult: () => null },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js', 'CalendarDefaultsDialog.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { CalendarDefaultsDialog } = getMod('CalendarDefaultsDialog.jsx');
          const DefaultsHost = () => R.createElement(CalendarDefaultsDialog, { command: useCommand(api), onClose() {}, refreshState: {}, onRefresh() {} });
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
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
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
        // 普通重新预检不先撤旧预检（结果未知的读取失败也保留上次仍有效的预检，明确否决或判过期才撤）；预检票 P 确认被拒即撤下，之后重检失败也不能让它复活；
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
            previewFile: async (file, scope, snapshot) => { fileCalls.push({ name: file.name, snapshot }); return take(fileQueue); },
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
          'shared/session/preview-session.js', 'shared/ui/file-input.js', 'FieldContract.js', 'FieldControls.jsx', 'FieldFiles.jsx', 'FieldVoidEditor.jsx',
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
          const filePreview = token => ({ data: { preview_ref: token, can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command, onClose() {}, onDone() {} });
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
          // 同一文件普通重检失败：旧预检照常显示、仍可确认，不先撤。
          fileQueue.push(serverError());
          sb.click(button('重新预检'));
          await sb.turns();
          assert(sb.document.body.textContent.includes('服务暂不可用'), '重检失败要显示错误');
          assert(confirmable('确认导入'), '同一文件重检 500 保留上次仍有效的预检 P1');
          // 确认 P1 被明确判过期：撤下这份预检，只能重新预检。
          commandQueue.push(() => { throw Object.assign(new Error('预检已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true }); });
          sb.click(button('确认导入'));
          await sb.turns();
          sameJson(commands.map(c => c.write_token), [tok('p')], '确认带预检票 P1');
          assert(!button('确认导入'), 'P1 确认被拒即撤下这份预检');
          assert(button('开始预检'), '撤下后回到重新预检');
          // 被拒之后重检又失败：被拒的 P1 不能复活；过期拒绝让下次预检先续读快照。
          fileQueue.push(serverError());
          sb.click(button('开始预检'));
          await sb.turns();
          assert.equal(fileCalls.at(-1).snapshot, tok('t'), '过期拒绝后重检先续读快照');
          assert(!button('确认导入'), 'P1 被拒后重检 500 不得让它重新可确认');
          fileQueue.push(filePreview(tok('q')));
          sb.click(button('开始预检'));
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
              onDraft() {}, onRefresh() {}, onClose() {}, onDone() {} });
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

        // 二 b、报工文件确认结果未知后重检被判旧（续读票后仍 snapshot_stale）：预检撤下，未决的导入照旧按原键、原票重放。
        {
          const filePreview = token => ({ data: { preview_ref: token, can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          const snapshotStale = () => Object.assign(new Error('现场记录已变化，请刷新后重试。'), { status: 409, code: 'snapshot_stale', confirmedUncommitted: true, fields: [] });
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command, onClose() {}, onDone() {} });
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
          fileQueue.push(snapshotStale(), snapshotStale());
          sb.click(button('重新预检'));
          await sb.turns();
          assert(!button('重新预检') && !button('确认导入'), '续读票后仍被判旧：撤下旧预检');
          assert(confirmable('重试核对上次结果'), '预检撤下后未决导入的重放入口仍可用');
          commandQueue.push({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
          sb.click(button('重试核对上次结果'));
          await sb.turns();
          const tail = commands.slice(sent);
          sameJson(tail.map(c => [c.action, c.write_token]), [['import_confirm', tok('m')], ['import_confirm', tok('m')]], '重放发的是原票');
          assert.equal(tail[1].request_key, tail[0].request_key, '重放沿用原键');
          m.unmount();
        }

        // 二 c、报工文件 A 的确认被明确拒绝后、新预检成功之前改选文件 B：A 的中文拒绝立即消失，B 既未上传也未确认；
        //      过期拒绝留下的读快照待续标记不随之丢掉，用户点预检时 B 只上传一次、首发就带续读后的读快照。
        {
          const filePreview = token => ({ data: { preview_ref: token, can_confirm: true, write_context: { write_token: token }, rows: [],
            summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 } } });
          const rejectedA = '现场记录已变化，报工文件 A 的预检已过期，报工还没有写入。';
          function FilesHost() {
            const command = useCommand(api);
            return R.createElement(FieldFiles, { scope: { plan_ref: planRef }, snapshot: tok('s'), onRefreshSnapshot: async () => tok('t'), command, onClose() {}, onDone() {} });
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
          sameJson(fileCalls.slice(uploads).map(c => [c.name, c.snapshot]), [['报工A.xlsx', tok('s')], ['报工B.xlsx', tok('t')]],
            'B 由用户点预检才上传、只上传一次，首发就带续读后的读快照');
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
              command, retained: null, guardOwner: 'void-guard', onDraft() {}, onRefresh() {}, onClose() {}, onDone() {} });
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
        // 外协新增登记：真实 OutsourcingSession.useCommand + 真实预检会话 + 真实 Editor / TargetPicker / useQuery，只换外协契约的网络口。
        // 成员 A 的确认被明确拒绝（另一窗已抢先登记 A，stale_write）：撤下 A 的预检，回到表单显示 A 的命令错误；
        // 成员列表重新挂载、在后台同步 A 的新状态，只换行数据，不清这笔错误；用户手工改勾 B（单工序改选即取消 A）立即结束它，
        // B 既未预检也未确认；之后按 B 自己的预检确认。
        const sb = createSandbox({});
        const R = sb.ctx.React;
        const opA = ref(1501), opB = ref(1502), batchRef = ref(1503), supplierRef = ref(1504);
        const rejectedA = '这些工序刚被另一窗口登记，请重新预检。';
        const facts = { sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00', returned: null, confirmedState: 'in_transit' };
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
            fields: ['sent', 'planned', 'returned', 'confirmedState'], labels: { sent: '实际发出', planned: '计划回厂', returned: '实际回厂', confirmedState: '确认状态' },
            states: { in_transit: '在途' }, stamp: v => v, target: t => t, check: (ok, message) => { if (!ok) throw new Error(message); },
            read: async (kind, q, selected, signal, checked) => {
              reads.push(checked);
              return { meta: { snapshot_ref: tok('s') }, data: { items: [row(opA, 'OP-10', aRegistered), row(opB, 'OP-20', false)], page: { number: 1, size: 10, total: 2, pages: 1 } } };
            },
            preview: async input => {
              previews.push(input.target.operation_refs);
              return { meta: { as_of: '2026-10-10T08:00:00' }, data: { target: targetOf(input), before: null, after: facts, input, write_context: { write_token: tok(String(previews.length)) } } };
            },
            command: async (intent, token) => {
              posts.push([token, intent.input.target.operation_refs]);
              if (posts.length === 1) {
                aRegistered = true;
                throw Object.assign(new Error(rejectedA), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
              }
              return { receipt_ref: tok('r'), data: { target: targetOf(intent.input), ...facts, declared_operator: '张三', reason: '发出电镀', local_operator: 'u', confirmed_at: '2026-10-10T08:00:00' } };
            },
          },
          'ResourceControls.jsx': controlsStub(R),
          'WorkbenchFormat.js': { dateTime: String },
          'WorkbenchTerms.js': { outcomes: { done: x => x + '已完成' }, op_type_categories: {}, merge_modes: {} },
          'WorkbenchGuards.js': { useDirtyGuard: ({ owner }) => owner, confirmLeave: async () => true },
        };
        const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
          'shared/session/preview-session.js', 'OutsourcingSession.js', 'OutsourcingControls.jsx']);
        const { useCommand } = getMod('OutsourcingSession.js');
        const { Editor } = getMod('OutsourcingControls.jsx');
        function Host() { return R.createElement(Editor, { item: null, command: useCommand(), onClose() {}, onFinish() {}, onOpen() {} }); }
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
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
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
              ref: bRef, business_code: 'B-1301', label: '轴', status: 'pending', protected: false, display_ready_status: 'yes',
              fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
              relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: 0, plan_reference_count: 0, execution_reference_count: 0 },
              materials: { count: 0, requirements: [] }, template: { operation_count: 1, diagnostics: [] }, issues: [],
              operations: [{ ref: opRef, business_code: 'B-1301-10', sequence: 10, label: '车削', source: 'internal', editable: true, resources: {},
                machine_ref: mRef, operator_ref: oRef, setup_hours: setupHours, unit_hours: 0.5, external_group: null, external_days: null, execution_state: 'pending', issues: [] }],
              write_context: { write_token: token, capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true }, blocked_reasons: [] },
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
                return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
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
                listPage: async kind => ({
                  meta: { source: 'production', snapshot_ref: tok('l') }, warnings: [],
                  data: kind === 'operator'
                    ? { entities: [operator(tok('t'))], page: page([1]), create_context: ctx(tok('k'), { 'operator.create': true }) }
                    : { entities: [materialEntity()], page: page([1]), create_context: ctx(tok('1'), { 'material.create': true }) },
                }),
                list: async kind => {
                  if (kind === 'machine') return { meta: { snapshot_ref: tok('l') }, warnings: [], data: { entities: [{ ref: mRef, business_code: 'M1', label: '车床' }], page: page([1]) } };
                  if (listFail) throw listFail;
                  return { meta: { source: 'production', snapshot_ref: tok('l') }, warnings: [], data: { entities: [], page: page([]), create_context: ctx(listToken, { 'material.create': true }) } };
                },
                detail: async kind => ({ meta: { source: 'production', snapshot_ref: tok('d'), as_of: '2026-10-12T08:00:00' }, warnings: [], data: kind === 'material' ? materialEntity() : operator(detailToken) }),
                machinePermissionsPreview: async (_ref, body) => {
                  previews.push(body.write_token); previewRows.push(body.machine_permissions);
                  if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
                  return { preview_ref: tok(String(previews.length + 4)), rows: [{ entity_ref: mRef, business_code: 'M1', label: '车床', result: 'update', changes: { skill_level: ['normal', 'expert'] } }],
                    write_context: ctx(tok(String(previews.length + 4)), { 'operator.machine_permissions': true }) };
                },
                command: async (kind, action, _r, body) => {
                  submits.push({ kind, action, write_token: body.write_token });
                  if (rejectTokens.has(body.write_token)) throw Object.assign(new Error('写入依据已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: kind === 'operator' ? opRef : ref(1499) } };
                },
              }),
              useCounts: () => ({ summary: { reload() {} } }),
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

          // ① 新增 409：取消重开仍锁住 T1，直接提交 0 条；刷新读到 T2 后恢复。
          {
            submits.length = 0; rejectTokens.clear(); rejectTokens.add(tok('1')); listFail = null;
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
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert.equal(saveButton().disabled, false, 'M1-⑥①: 刷新读到 T2 后解锁');
            await submitCreate();
            sameJson(submits.map(row => row.write_token), [tok('1'), tok('2')], 'M1-⑥①: 恢复后提交新票 T2');
            m.unmount();
          }

          // ② 新增弹窗内刷新失败：取消重开仍锁住 T1，直接提交 0 条；再次刷新成功后恢复。
          {
            submits.length = 0; rejectTokens.clear();
            listFail = Object.assign(new Error('新增依据刷新500'), { status: 500, code: 'internal_error' });
            const m = await mountNode('material');
            await openCreate();
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
            assert(createModal().textContent.includes('新增依据刷新500'));
            await closeCreate();
            await openCreate();
            fillCreate();
            assert.equal(saveButton().disabled, true, 'M1-⑥②: 刷新失败后取消重开保存仍锁住');
            assert.equal(saveButton().attributes['data-reason'], '最新资料尚未刷新成功，请再次刷新或取消关闭。');
            await submitCreate();
            assert.equal(submits.length, 0, 'M1-⑥②: 重开后直接提交发出 0 条旧票 T1 命令');
            listFail = null;
            sb.click(createModal().find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns(3);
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
        // 资源文件把回执交回资源页、关闭不用通知；全局日历文件不带回调，回执只推进宿主版本。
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
        // 资源文件：回执交回资源页，窗口留着显示回执；关闭不通知。
        act(() => ws.host.openImport('machine', { refs: [], scope: {}, onCommitted: receipt => fileReceipts.push(receipt) }));
        act(() => file.onCommitted('file-receipt'));
        sameJson(fileReceipts, ['file-receipt'], '资源文件回执交回资源页');
        assert(open('file'), '资源文件回执后窗口留着');
        assert.equal(ws.externalRevision, 1, '资源文件回执不推进宿主版本');
        act(() => file.onClose());
        assert.equal(open('file'), false, '资源文件关闭');
        // 全局日历文件：没有回调，回执推进宿主版本。
        act(() => ws.host.openCalendarFile('import', { refs: [], scope: {} }));
        act(() => calendarFile.onCommitted('calendar-receipt'));
        assert.equal(ws.externalRevision, 2, '全局日历文件回执推进宿主版本');
        assert(open('calendar-file'), '全局日历文件回执后窗口留着');
        act(() => calendarFile.onClose());
        assert.equal(open('calendar-file'), false, '全局日历文件关闭');
        sameJson(closed, ['catalog'], '其余入口关闭不通知目录维护');
        m.unmount();

        // 目录改名后背景列表跟着更新（真实 ResourceLive、资源页、表单、表格与写入会话，只替换资源读写和目录窗本身）：
        // 设备编辑窗里维护设备组，只浏览就关闭不重读；改名确收后编辑窗还开着，背景列表已显示新组名、汇总重读，窗内未保存的名称保住，
        // 取消编辑回到列表仍是新名。新增设备窗里维护设备组改名确收后，已填内容保住，用改名后读到的新票保存。
        {
          const M1 = ref(1501), G1 = ref(1502), T1 = ref(1503);
          const server = { group: '一组', version: 1 };
          const pageReads = [], countKeys = [], catalogChanges = [], submits = [];
          let keySeq = 0, catalogProps = null;
          const writeContext = (token, capabilities) => ({ write_token: token, capabilities, blocked_reasons: [] });
          const machine = () => ({ ref: M1, business_code: 'M-1501', label: '车床', status: 'active', issues: [], fields: { category: 'internal' },
            relationships: { op_types: [{ ref: T1, business_code: 'T-1', label: '车削', status: 'active' }], op_type_refs: [T1],
              group: { ref: G1, business_code: 'G-1', label: server.group, status: 'active' }, group_ref: G1, counts: {} },
            write_context: writeContext(tok('abc'[server.version - 1]), { 'machine.update': true, 'machine.delete': true }) });
          const envelope = data => ({ meta: { source: 'production', snapshot_ref: tok(String(server.version)), as_of: '2026-10-12T08:00:00' }, warnings: [], data });
          const listing = () => envelope({ entities: [machine()], page: { number: 1, size: 20, total: 1, pages: 1 },
            create_context: writeContext(tok('klm'[server.version - 1]), { 'machine.create': true }) });
          const api = {
            listPage: async (kind, scope) => { pageReads.push([kind, scope.snapshot_ref || null]); return listing(); },
            list: async () => listing(),
            detail: async () => envelope(machine()),
            command: async (kind, action, entityRef, body) => {
              submits.push({ action, write_token: body.write_token, input: body.input });
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: { entity_ref: entityRef || ref(1509) } };
            },
          };
          const sbLive = createSandbox({});
          const RL = sbLive.ctx.React;
          sbLive.ctx.__wbStubs = {
            'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
            'resource-api.js': { forNamespace: () => api, useCounts: key => { countKeys.push(key); return { summary: { reload() {} } }; } },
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
          await renameGroup('三组');
          assert.equal(shownGroup(), '三组', '新增窗开着时背景列表显示新组名');
          assert.equal(pageReads.length, 3, '背景列表随这次确收再重读一次');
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
          'resource-api.js': { forNamespace: () => ({ listPage: () => new Promise(() => {}) }), useCounts: () => ({ summary: { reload() {} } }) },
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
          'ProcessCollectionActions.jsx': () => null, 'ProcessDetail.jsx': () => null,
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
        // FE5：个人日历范围清除、全局日历批量维护、基础资料文件批量操作，能否确认只看当前有没有已发布预检。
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
                operator_ref: opRef, range: body.input, count: 1, days: [{ date: dateOf(1) }],
                write_context: { write_token: token, capabilities: { 'operator.calendar_range_clear': true }, blocked_reasons: [] },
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
              onClose() {}, refreshState: {}, onRefresh() {}, Feedback,
            });
          }
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const confirmBtn = () => btn('确认清除 1 天');
          const previewRange = async () => { sb.click(btn('预检要清除的日期')); await sb.turns(3); };
          const openRange = async () => {
            const host = sb.mount(R.createElement(OpHost));
            await sb.turns(3);
            sb.click(btn('按日期范围清除'));
            await sb.turns(2);
            return host;
          };
          {
            const host = await openRange();
            await previewRange();
            sb.click(confirmBtn());
            await sb.turns(3);
            sameJson(clears, [['calendar_range_clear', tok('1')]], 'FE5-①: 确认送范围预检票 P1');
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
            sameJson(clears, [['calendar_range_clear', tok('1')], ['calendar_range_clear', tok('2')]], 'FE5-①: P1 被拒后重新预检，实际送 P2');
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
                preview_ref: tok(String(n)), expires_at: '2099-10-12T10:00:00',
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
            'CalendarFields.jsx': { Fields: () => null, Segment: () => null, Policy: () => null, RefreshResult: () => null, fieldPaths: [] },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchFormat.js': { dateTime: String },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'fe5-range', confirmLeave: async () => true },
            'WorkbenchTerms.js': { personal_calendar: '个人日历' },
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'CalendarRangeDialog.jsx']);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { CalendarRangeDialog } = getMod('CalendarRangeDialog.jsx');
          function RangeHost() {
            return R.createElement(CalendarRangeDialog, { month: { year: 2026, month: 10 }, defaultPeriods: [], command: useCommand(calApi), onClose() {}, refreshState: {}, onRefresh() {} });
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
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/ui/file-input.js', 'ResourceMaterialContract.js', 'ResourceMaterialActions.jsx']);
          const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
          const btn = text => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const ack = () => sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const host = sb.mount(R.createElement(ResourceMaterialActions, {
            mode: 'bulk', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [ref(1701)] }, onClose() {}, onCommitted() {},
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
        //    真实 useCommand + usePublishedPreview + ResourceForms.Feedback，只替换网络应答和无关外观。
        {
          let keySeq = 0, previewSeq = 0, previewFail = null;
          const uploads = [], confirms = [];
          const expiresAt = new Date(Date.now() + 600000).toISOString();
          const rejection = '导入预检已过期，物料没有导入。请重新预检。';
          const fileApi = {
            preview: async (_path, body) => {
              uploads.push([body.get('file').name, body.get('format')]);
              if (previewFail) { const problem = previewFail; previewFail = null; throw problem; }
              const token = tok(String(++previewSeq));
              return sb.arrive({ meta: { snapshot_ref: tok('i') }, warnings: [], data: {
                preview_ref: token, operation: 'material.import', expires_at: expiresAt, can_confirm: true, summary: { rejected: 0 },
                rows: [{ entity_ref: ref(1801), requires_confirmation: false }],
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
          };
          const getMod = sb.load(['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/query.js',
            'shared/ui/file-input.js', 'ResourceMaterialContract.js', 'ResourceForms.jsx', 'ResourceMaterialActions.jsx']);
          const { ResourceMaterialActions } = getMod('ResourceMaterialActions.jsx');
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
          const host = sb.mount(R.createElement(ResourceMaterialActions, {
            mode: 'import', request: { snapshot_ref: tok('s'), scope: { size: 20 }, refs: [] }, onClose() {}, onCommitted() {},
          }));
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
          assert(!shows(rejection), 'FE4-④: 换格式后，上一份文件的拒绝立即消失');
          assert.equal(uploads.length, 3, 'FE4-④: 换格式不上传');
          pick(csv('物料C.csv'));
          await preflightAndConfirm();
          sameJson(uploads.at(-1), ['物料C.csv', 'csv'], 'FE4-④: 按新格式上传文件 C');
          sameJson(confirms, [tok('1'), tok('2'), tok('3')], 'FE4-④: 确认实际送文件 C 的新预检票 P3');
          assert(shows('导入结果已确认。'), 'FE4-④: 文件 C 导入完成');
          host.unmount();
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
          operation_ref: null, stage_operation_label: null, review_required: false, arrivals: [], issues: [] });
        // 详情读票（meta.snapshot_ref）与详情写票（write_token）是两张票：默认按写票派生一个不同的读票串，用例需要时显式给出。
        const mkBatch = (token, setupHours, { withOp = true, materials = [requirement('rk-a', matA, 'MA')], snapshot = 'detail-' + token } = {}) => ({
          meta: { source: 'production', snapshot_ref: snapshot }, warnings: [],
          data: {
            ref: bRef, business_code: 'B-1501', label: '轴', status: 'pending', protected: false, display_ready_status: 'yes',
            fields: { quantity: 10, due_date: '2026-10-30', priority: 'normal', ready_status: 'yes', ready_date: null, remark: '' },
            relationships: { part_no: 'P-1', part_name: '轴', completed_count: 0, gap_count: 0, material_requirement_count: materials.length, plan_reference_count: 0, execution_reference_count: 0 },
            materials: { count: materials.length, requirements: materials }, template: { operation_count: 1, diagnostics: [] }, issues: [],
            operations: withOp ? [{ ref: opRef, business_code: 'B-1501-10', sequence: 10, label: '车削', source: 'internal', editable: true, resources: {},
              machine_ref: mRef, operator_ref: oRef, setup_hours: setupHours, unit_hours: 0.5, external_group: null, external_days: null, execution_state: 'pending', issues: [] }] : [],
            write_context: { write_token: token, capabilities: { 'batch.update': true, 'batch.delete': true, 'batch.operation_update': true, 'batch.materials_update': true, 'batch.sync_confirm': true }, blocked_reasons: [] },
          },
        });
        const listRow = code => ({ ref: ref(1600 + code.length), business_code: code, write_context: { capabilities: {}, blocked_reasons: [] } });
        // 服务端当前的读快照：列表读取签 listSnapshot，详情预检只认 detailSnapshot、批量预检只认 listSnapshot，旧读票送进来就 409。
        let listSnapshot = tok('l'), detailSnapshot = null, detailReads = 0;
        const mkList = (token, page, codes) => ({ meta: { source: 'production', snapshot_ref: listSnapshot }, warnings: [],
          data: { entities: codes.map(listRow), page: { number: page, size: 20, total: 40, pages: 2 }, create_context: { write_token: token, capabilities: { 'batch.create': true }, blocked_reasons: [] } } });
        let detailQueue = [], commandOutcomes = [], materialDetailFail = null, operationChoicesFail = null, keySeq = 0, previewQueue = [];
        const submits = [], listCalls = [], listPageCalls = [], listReads = [], pageViews = [], confirmedPreviews = [], previewCalls = [], listScopes = [];
        const sb = createSandbox({});
        const R = sb.ctx.React;
        sb.ctx.__wbStubs = {
          'shared/network/transport.js': { requestKey: p => p + '-' + (++keySeq).toString(16).padStart(48, '0') },
          'BatchAPI.js': {
            listPage: async scope => {
              listPageCalls.push(scope.page); listReads.push([scope.page, scope.snapshot_ref]);
              return sb.arrive(mkList(tok('n'), scope.page, ['B-P' + scope.page + '-1', 'B-P' + scope.page + '-2']));
            },
            preview: async (action, _ref, _input, _scope, snapshot) => {
              previewCalls.push([action, snapshot]);
              if (snapshot !== (action === 'sync' ? detailSnapshot : listSnapshot)) {
                throw Object.assign(new Error('批次资料已更新，请刷新后重新核对。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
              }
              return sb.arrive(previewQueue.shift());
            },
            list: async scope => { listCalls.push(scope.page); listScopes.push(scope); return sb.arrive(mkList(tok('m'), scope.page, ['B-P1-1'])); },
            choices: async () => ({ data: { parts: [{ ref: partRef, business_code: 'P-1', label: '轴' }] } }),
            detail: async () => {
              detailReads += 1;
              const next = detailQueue.length > 1 ? detailQueue.shift() : detailQueue[0];
              if (next instanceof Error) throw next;
              return sb.arrive(next);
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
              if (['sync_confirm', 'bulk_confirm'].includes(action)) confirmedPreviews.push([action, body.input.preview_ref]);
              const outcome = commandOutcomes.length ? commandOutcomes.shift() : null;
              if (outcome) throw outcome;
              return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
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
          'ResourceForms.jsx': { Feedback: () => null },
          'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
          // 记下宿主可以记住的查看状态：离开再回来时恢复的就是它。
          'WorkbenchPageContext.jsx': { useSnapshot(view, ready) { if (ready) pageViews.push(view.read_view); } },
          'WorkbenchFormat.js': { number: String, date: String, hours: String },
          'WorkbenchTerms.js': {
            refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', due_date: String, ready_date: String,
            operation_sources: { internal: '自制' }, execution_states: { pending: '待开工' },
            batch_priorities: { normal: '普通' }, ready_statuses: { yes: '已齐套' }, batch_statuses: { pending: '待排' },
          },
          'BatchTable.jsx': ({ rows, onOpen }) => R.createElement('div', { 'data-list-rows': rows.map(row => row.business_code).join(',') },
            R.createElement('button', { type: 'button', onClick: () => onOpen(bRef) }, '打开批次 B-1501')),
          'BatchFiles.jsx': () => null,
        };
        const getMod = sb.load([
          'shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
          'shared/session/subject-lifecycle.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'BatchContract.js',
          'BatchForms.jsx', 'BatchOperationEditor.jsx', 'BatchMaterialEditor.jsx', 'BatchDetail.jsx', 'BatchWorkspace.jsx',
        ]);
        const Guards = getMod('WorkbenchGuards.js').default;
        const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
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
          assert.equal(shownRows(), 'B-P2-1,B-P2-2');
          sb.click(btn('新增批次'));
          await sb.turns();
          sb.click(inModal('新增批次', '刷新最新资料'));
          await sb.turns();
          sameJson(listCalls, [1], '⑥: 新增依据后台另读第 1 页');
          assert(inModal('新增批次', '采用最新资料'), '⑥: 第 1 页与图号候选双成功才显示核对');
          await close('新增批次');
          assert.equal(shownRows(), 'B-P2-1,B-P2-2', '⑥: 用户正在看的第 2 页没有被换掉');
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
                  entity_ref: splitRef, preview_ref: tok(String(n)), source_code: 'B-1511', original_quantity: 10, child_code: 'B-1511-' + n,
                  quantity: input.quantity, remaining_quantity: 10 - input.quantity, materials: [],
                  write_context: { write_token: tok(String(n)), expires_at: '2099-01-01T00:00:00', capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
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
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看可做数量'));
          await sbS.turns();
          previewGate.res(); await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 首次预检发布 P1');
          sbS.click(splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检可做数量'));
          await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 普通重新预检进行中不先撤下旧预检');
          previewGate.rej(Object.assign(new Error('拆分预检暂时失败'), { code: 'internal_error', status: 500 })); await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1511-1 先做 4 件'), 'U1: 只取到批次快照、拆分预检失败时不换预检');
          assert(splitModal().textContent.includes('拆分预检暂时失败'), 'U1: 失败原因显示在确认窗里');
          sbS.click(splitModal().find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
          await sbS.turns();
          assert(!splitModal(), 'U1: 取消关掉确认窗、撤下旧预检');
          sbS.change(quantityInput(), '3');
          sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看可做数量'));
          await sbS.turns();
          previewGate.res(); await sbS.turns();
          assert(splitModal().textContent.includes('B-1511-2 先做 3 件'), 'U1: 新数量签出新预检');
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
          const conflict = () => Object.assign(new Error('当前可开工 2 件，原批 10 件；拆分数量须大于 0、小于原批且不超过可开工数量。'),
            { code: 'constraint_conflict', status: 409, confirmedUncommitted: true, fields: [] });
          const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
          let previewOutcomes = [], splitOutcomes = [], splitSnapshot = tok('s');
          const previewSnapshots = [];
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
                return { meta: { source: 'production' }, data: {
                  entity_ref: splitRef, preview_ref: tok(next), source_code: 'B-1521', original_quantity: 10, child_code: 'B-1521-' + next,
                  quantity: input.quantity, remaining_quantity: 10 - input.quantity, materials: [],
                  write_context: { write_token: tok(next), expires_at: '2099-01-01T00:00:00', capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] },
                } };
              },
              command: async (_k, _a, _r, body) => {
                sent.push([body.request_key, body.write_token]);
                const outcome = splitOutcomes.shift();
                if (outcome) throw outcome;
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
          sbS.click(panelButton('查看可做数量'));
          await sbS.turns();
          assert(splitModal() && splitModal().textContent.includes('B-1521-1 先做 5 件'), '⑧a: 先发布 P1');
          sbS.click(modalButton('重新预检可做数量'));
          await sbS.turns();
          assert(!splitModal(), '⑧a: 重检判出原数量做不了，撤下 P1');
          assert.equal(quantityInput().value, '5', '⑧a: 保留输入的数量');
          assert(sbS.document.body.textContent.includes('当前可开工 2 件'), '⑧a: 否决原因显示在主页面');
          sameJson(sent, [], '⑧a: 旧预检发出 0 条确认');
          // (b) 改成 2 件得到 P2，确认超时成未决；再重新预检又被判做不了：P2 同样撤下，主页面仍按原键、原票重放。
          sbS.change(quantityInput(), '2');
          previewOutcomes = ['2', conflict()];
          sbS.click(panelButton('查看可做数量'));
          await sbS.turns();
          splitOutcomes = [timeout()];
          sbS.click(modalButton('确认拆批并选择子批'));
          await sbS.turns();
          sbS.click(modalButton('重新预检可做数量'));
          await sbS.turns();
          assert(!splitModal(), '⑧b: 未决时重检被判做不了，同样撤下 P2');
          assert.equal(quantityInput().value, '2', '⑧b: 保留输入的数量');
          sbS.click(panelButton('重试核对上次结果'));
          await sbS.turns();
          sameJson(sent, [[sent[0][0], tok('2')], [sent[0][0], tok('2')]], '⑧b: 预检撤下后仍按原键、原票重放核对结果');
          mS.unmount();
          // (c)(d) MAJOR 1：另一窗把批量从 5 改成 8（物料进入待复核），或移除唯一的物料需求，保存成功；原窗按原数量重新预检：
          //     先重读批次取到新读票，拆分预检据新事实明确否决——旧预检撤下、保留输入的数量，旧预检发出 0 条确认。
          //     新开一个面板，不沿用上面已确认成功的命令。
          const mM = sbS.mount(Rs.createElement(BatchSplitPanel, { refs: [splitRef], day: '2026-10-12', disabled: false, guardOwner: 'split-material', onCommitted() {}, onActivityChange() {} }));
          const sentBefore = sent.length;
          for (const [name, published, changed, rejection] of [
            ['⑧c 另一窗改批量', '3', tok('t'), Object.assign(new Error('批次数量或用料口径尚未核对，请在物料需求中核对并保存后再排产或拆批。'),
              { code: 'material_review_required', status: 409, confirmedUncommitted: true, fields: [] })],
            ['⑧d 另一窗删唯一需求', '4', tok('u'), Object.assign(new Error('请先登记物料需求，再预览可开工数量。'),
              { code: 'material_requirements_missing', status: 409, confirmedUncommitted: true, fields: [] })],
          ]) {
            const readBefore = splitSnapshot;
            previewSnapshots.length = 0;
            sbS.change(quantityInput(), '2');
            previewOutcomes = [published];
            sbS.click(panelButton('查看可做数量'));
            await sbS.turns();
            assert(splitModal() && splitModal().textContent.includes('B-1521-' + published + ' 先做 2 件'), name + '：先发布旧预检');
            splitSnapshot = changed; previewOutcomes = [rejection];
            sbS.click(modalButton('重新预检可做数量'));
            await sbS.turns();
            sameJson(previewSnapshots, [readBefore, changed], name + '：重新预检用重读批次得到的新读票');
            assert(!splitModal(), name + '：重检被明确否决，撤下旧预检');
            assert.equal(quantityInput().value, '2', name + '：保留输入的数量');
            assert(sbS.document.body.textContent.includes(rejection.message), name + '：否决原因显示在主页面');
            assert(!panelButton('确认拆批并选择子批'), name + '：确认入口随旧预检撤下');
            assert.equal(sent.length, sentBefore, name + '：旧预检发出 0 条确认');
          }
          unsubscribeS();
          mM.unmount();
        }
        // ⑨ A4：只有打开批次的权威详情 404 才退役批次，由宿主处理。
        {
          const gone = () => Object.assign(new Error('该批次已不存在，请返回批次列表重新选择。'), { code: 'entity_not_found', status: 404 });
          const listScope = { query: '', page: 1, size: 20, sort: 'business_code', direction: 'asc', column_filters: {} };
          // 详情页（含读取失败页）都有「返回列表」，列表页没有。
          const detailShown = () => Boolean(btn('返回列表'));
          const remembered = () => { const view = pageViews.at(-1); return [view.entity_ref, view.selected_refs]; };
          // (a) 没有弹窗：详情自己读到 404 就退出详情、把它移出勾选，并丢掉旧快照重读当前页。
          {
            listReads.length = 0; pageViews.length = 0;
            detailQueue = [gone()];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: listScope, selected_refs: [bRef] } }, onNav: null }));
            await sb.turns();
            sb.click(btn('批次列表下一页'));
            await sb.turns();
            sameJson(listReads, [[1, undefined], [2, tok('l')]], '⑨a: 翻页带上列表快照');
            sb.click(btn('打开批次 B-1501'));
            await sb.turns();
            assert(!detailShown(), '⑨a: 详情读到 404 直接退出详情');
            assert(sb.document.body.textContent.includes('该批次已不存在'), '⑨a: 退出后说明原因');
            assert(sb.document.body.textContent.includes('已选 0 个批次'), '⑨a: 退役批次移出勾选');
            sameJson(listReads.at(-1), [2, undefined], '⑨a: 丢掉旧快照重读当前页');
            sameJson(remembered(), [null, []], '⑨a: 记住的查看状态不再指向旧批次');
            m.unmount();
          }
          // (b) 弹窗开着：基础信息、单工序、物料三个编辑器整批读到 404 都交给宿主——弹窗留着原因、停供新写，宿主立即移出勾选、重读列表；
          //     关窗才退出详情，之后记住的查看状态不再指向它，旧票一条也没发。
          for (const [open, title, saveText] of [[openBase, baseTitle, '保存基础信息'], [openOperation, opTitle, '保存工序'], [openMaterials, matTitle, '核对并保存需求']]) {
            submits.length = 0; listReads.length = 0; pageViews.length = 0;
            detailQueue = [mkBatch(tok('1'), 1), gone()];
            const m = sb.mount(R.createElement(BatchWorkspace, { initialContext: { read_view: { scope: listScope, selected_refs: [bRef], entity_ref: bRef } }, onNav: null }));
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
            m.unmount();
          }
          // (c) 未决的单工序保存遇到整批 404：弹窗仍按原键、原票重放核对结果；关窗确认放弃后才退出详情，之后不再发命令。
          {
            submits.length = 0;
            const timeout = () => Object.assign(new Error('保存超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
            detailQueue = [mkBatch(tok('1'), 1), gone()];
            const m = await mountDetail();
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
            m.unmount();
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
        // ⑩ MAJOR 2：确认窗只展示宿主发布的预检；确认被明确判过期后宿主按票撤下它，窗里按「已失效、关闭后重新核对」锁住，再点发出 0 条。
        // 按界面提示关窗重新核对，宿主给签票所用的那张读票记待续：先续读票、首次预检就带新读票，用户再确认才送新预检。
        // 列表读票、详情读票、详情写票、预检确认票四者各不相同；桩只认服务端当前的读票，按实际送出的票作答。
        {
          const syncPreview = name => ({ meta: { source: 'production' }, warnings: [], data: {
            operation: 'batch.sync_confirm', entity_ref: bRef, preview_ref: tok(name), change_counts: { added: 0, removed: 0, updated: 0, unchanged: 1 },
            changes: [], external_groups: { before: [], after: [] }, cleared_resources: [], warnings: [],
            write_context: { write_token: tok(name), expires_at: '2099-01-01T00:00:00', capabilities: { 'batch.sync_confirm': true }, blocked_reasons: [] },
          } });
          const copyPreview = name => ({ meta: { source: 'production' }, warnings: [], data: {
            operation: 'batch.bulk_confirm', action: 'copy', preview_ref: tok(name), count: 1, warnings: [],
            rows: [{ entity_ref: bRef, before: mkBatch(tok('1'), 1).data, after: { ...mkBatch(tok('1'), 1).data, business_code: 'B-1501-C' } }],
            write_context: { write_token: tok(name), expires_at: '2099-01-01T00:00:00', capabilities: { 'batch.bulk_confirm': true }, blocked_reasons: [] },
          } });
          const staleWrite = () => Object.assign(new Error('批次资料已变化，请重新核对。'), { code: 'stale_write', status: 409, confirmedUncommitted: true });
          const gone = () => Object.assign(new Error('该批次已不存在，请返回批次列表重新选择。'), { code: 'entity_not_found', status: 404, confirmedUncommitted: true });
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
            assert.equal(locked.attributes['data-reason'], '当前预检已失效，请关闭后重新核对再确认。');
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
            sb.click(syncButton());
            await sb.turns();
            commandOutcomes = [staleWrite()];
            sb.click(inModal(syncTitle, '确认更新工序'));
            await sb.turns();
            await close(syncTitle);
            detailQueue = [gone()];
            sb.click(syncButton());
            await sb.turns();
            assert(!btn('返回列表'), '⑩b: 重读批次 404，退出详情');
            assert(sb.document.body.textContent.includes('该批次已不存在'), '⑩b: 退出后说明原因');
            sameJson(previewCalls, [['sync', tok('a')]], '⑩b: 404 后不发出预检');
            m.unmount();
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
          const mkItem = (token, status = 'new') => ({
            item_ref: X, subject: '交期风险', category: 'delivery', risk: { message: '可能超期' },
            handling: { status, owner: '张三', deadline: '2026-10-20', action: '跟进', remark: '说明', completed_at: '', completion_evidence: '', evidence_reference_text: '', evidence_ref: null, history_count: 0 },
            allowed_transitions: ['new', 'following'], navigation: [], source: { batch_ref: null },
            write_context: { write_token: token, capabilities: { transition: true, reopen: true } },
          });
          const itemRes = item => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { item } });
          const historyRes = (item, page) => ({ meta: { source: 'production', snapshot_ref: tok('s') }, data: { item, history: { items: [], page: { number: page, size: 20, total: 30, pages: 2 } } } });
          const stale = () => Object.assign(new Error('这条记录状态已变化。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
          function dashboard() {
            const env = { inScope: true, detailQueue: [], detailCalls: [], commands: [], nextCommand: null };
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
                list: async (q, _signal, checkItemRef) => ({
                  meta: { source: 'production', snapshot_ref: tok('s') },
                  data: {
                    as_of: '2026-10-12T10:00:00', plan: null, analysis: null, analysis_error: null,
                    categories: { delivery: {} }, items: [{ item_ref: X, subject: '交期风险', category: 'delivery' }],
                    page: { number: 1, size: 20, total: 1, pages: 1 },
                    checked_item: checkItemRef ? { item_ref: checkItemRef, in_scope: env.inScope } : null,
                    candidate_catalog: { state: 'unavailable', runs: [], issues: [] },
                  },
                }),
                detail: async (_selected, q, historyPage) => {
                  env.detailCalls.push(historyPage === undefined ? 'detail' : 'history-' + historyPage);
                  if (historyPage !== undefined) return sb.arrive(historyRes(mkItem(T1), historyPage));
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
              'WorkbenchPageContext.jsx': { useSnapshot() {} },
              'WorkbenchCaption.jsx': { useCaption() {} },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: () => null },
              'OutsourcingWorkspace.jsx': () => null,
              'WorkbenchFormat.js': { dateTime: String },
              'WorkbenchTerms.js': { delivery_coverage: String, outcomes: { done: (a, b) => a + b } },
              'DashboardAnalysisPanels.jsx': { Workspace: () => null },
              'DashboardCandidates.jsx': () => null,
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
        }

        // ④ 试调：草稿保存票被拒后，再让新增窗的来源预检票被拒，原草稿的旧票仍不能发；刷新草稿读回后才恢复。
        {
          const D1 = ref(1411), plan = ref(1412), T = tok('t'), P = tok('p');
          const drafts = [];
          let holdRead = false, releaseRead = null, failRead = false, unknownResult = false;
          const draftRes = () => ({
            meta: { as_of: '2026-10-10T08:00:00', snapshot_ref: tok('s') },
            data: {
              draft_ref: D1, status: 'editing', name: '', base: { plan_ref: plan }, base_identity: { kind: 'official', plan_ref: plan, version: 1, display_name: '正式采用方案' }, baseline: { plan_ref: plan, version: 1 },
              time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-12T08:00:00' }, comparison: { delivery_summary: {} },
              validation: { constraints_status: 'valid' }, task_count: 2, tasks: [{ task_ref: ref(1416) }, { task_ref: ref(1417) }], unplanned_operations: [],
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
            sb.change(checkbox(save), true, true);
            await sb.turns();
            return btnIn(sb, '确认保存试调方案', modal('保存试调方案'));
          };
          let confirmSave = await openSave();
          assert.equal(confirmSave.disabled, false);
          await click(confirmSave);
          sameJson(sent, [{ action: 'save', token: T }], '草稿保存票 T 被明确拒绝');
          await click(btnIn(sb, '取消', modal('保存试调方案')));
          await click(btnIn(sb, '新增试调'));
          const create = modal('从原来源新增试调');
          assert(create, '新增窗已打开并预检原来源');
          sb.change(checkbox(create), true, true);
          await sb.turns();
          await click(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')));
          sameJson(sent.map(s => s.token), [T, P], '新增预检签出的票 P 被明确拒绝');
          assert.equal(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')).disabled, true, '被拒的新增预检撤下，不能再确认');
          assert(modal('从原来源新增试调').textContent.includes('资料已变化。'), '新增被拒的原因照常显示');
          await click(btnIn(sb, '核对原来源', modal('从原来源新增试调')));
          assert(!modal('从原来源新增试调').textContent.includes('资料已变化。'), '重新核对原来源发布新预检，结束上一笔新增拒绝的反馈');
          assert.equal(checkbox(modal('从原来源新增试调')).checked, false, '重新核对原来源发布新预检：勾选复位');
          assert.equal(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')).disabled, true, '新预检要重新勾选才能确认');
          sb.change(checkbox(modal('从原来源新增试调')), true, true);
          await sb.turns();
          assert.equal(btnIn(sb, '确认新增草稿', modal('从原来源新增试调')).disabled, false, '拒绝之后读回的同串票新预检不受上一笔拒绝连坐');
          assert.equal(sent.length, 2);
          await click(btnIn(sb, '取消', modal('从原来源新增试调')));
          confirmSave = await openSave();
          assert.equal(confirmSave.disabled, true, '新增预检被拒不会覆盖草稿票的拒绝：原草稿的旧票仍不能发');
          assert.equal(drafts.length, 1);
          holdRead = true;
          await click(btnIn(sb, '刷新草稿', modal('保存试调方案')));
          assert(sb.document.body.textContent.includes('正在刷新，暂时不能提交。'), '刷新期间页面沿用上次草稿');
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).disabled, true, '刷新期间显示上次草稿但不能提交');
          holdRead = false; releaseRead();
          await sb.turns();
          assert.equal(drafts.length, 2, '刷新草稿读回同一串票');
          sb.change(checkbox(modal('保存试调方案')), true, true);
          await sb.turns();
          assert.equal(btnIn(sb, '确认保存试调方案', modal('保存试调方案')).disabled, false, '拒绝之后读回的草稿恢复保存资格');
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
          assert.equal(checkbox(modal('保存试调方案')).checked, false, '读回成功后保存确认复位');
          // 保存被明确拒绝后刷新草稿：开始刷新不清这笔拒绝，读回当前草稿的新详情才结束它。
          unknownResult = false;
          sb.change(checkbox(modal('保存试调方案')), true, true);
          await sb.turns();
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
          unsubscribe();
          m.unmount();
        }

        // ⑤ 候选采用预检（真实 RunAdoptionAPI，只替换传输应答）：同一不可变候选的任务数固定，哪份预检在用由勾选与实际发出的票分辨。
        // 同一候选普通重检 500 保留上次预检与勾选；成功发布新预检才复位勾选，之后确认发出的是新预检的票；
        // 原因/经办人的字段 422 能就地改正：保留预检与勾选，改正后凭同一张票重发；非字段的明确终拒按票撤下预检，直接触发确认不发命令，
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
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: data => resolve({ data }), reject }); }),
              command: async (path, body) => { adopts.push({ token: body.write_token, key: body.request_key, reason: body.input.reason }); return adoptAnswer(); },
            },
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李工' }), write() {}, useHint: () => '' },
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
          const consent = () => dialog().find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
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
          sb.change(consent(), true, true);
          await sb.turns();
          assert(dialog().textContent.includes('11 道') && consent().checked === true && confirm().disabled === false);
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(Object.assign(new Error('预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert(dialog().textContent.includes('预检暂时读不出来。'), '重检失败照常报错');
          assert(dialog().textContent.includes('11 道'), '同一候选普通重检 500：上次预检保留');
          assert.equal(consent().checked, true, '同一候选普通重检 500：勾选保留');
          assert.equal(confirm().disabled, false, '上次仍有效的预检照样可确认');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(mkPreview(C1, tok('2')));
          assert(dialog().textContent.includes('11 道') && consent().checked === false, '同一候选成功发布新预检（任务数不变）才复位勾选');
          sb.change(consent(), true, true);
          adoptAnswer = rejected('采用原因或声明操作人为空、过长或含无效字符。', [{ path: 'reason', message: '采用原因过长。' }]);
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.map(a => a.token), [tok('2')], '重新勾选后确认发出的是新预检 P2 的票');
          assert(dialog().textContent.includes('11 道') && consent().checked === true, '原因的字段 422 能就地改正：预检与勾选保留');
          sb.change(reason(), '按候选采用，原因改短');
          await sb.turns();
          assert.equal(confirm().disabled, false, '改正原因后凭同一份预检照样可确认');
          adoptAnswer = rejected('计划已变化。', []);
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts.map(a => [a.token, a.reason]), [[tok('2'), '按候选采用'], [tok('2'), '按候选采用，原因改短']], '字段错误改正后凭同一张票重发');
          assert(!dialog().textContent.includes('11 道') && confirm().disabled === true && consent().disabled === true, '预检票遭明确终拒：撤下原预检');
          assert(dialog().textContent.includes('计划已变化。'), '撤下预检后照样显示这次拒绝');
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, 2, '撤下预检后直接触发确认不发命令');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          assert(dialog().textContent.includes('计划已变化。'), '开始重检不清上一笔采用拒绝的反馈');
          await answer(mkPreview(C1, tok('3')));
          assert(!dialog().textContent.includes('计划已变化。'), '重检发布新预检，结束上一笔采用拒绝的反馈');
          sb.change(consent(), true, true);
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
          assert(dialog().textContent.includes('11 道') && consent().checked === true, '换了候选后晚到的旧候选预检不发布：在用的仍是 P3 与它的勾选');
          assert(dialog().textContent.includes('重试核对上次结果'), '晚到的旧候选预检不放弃未决意图');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await answer(mkPreview(C2, tok('5')));
          assert(!dialog().textContent.includes('重试核对上次结果'), '确认离开后发布的新预检放弃了未决意图');
          assert(!dialog().textContent.includes('采用超时'), '确认离开后发布的新预检结束上一笔结果未知的采用失败');
          assert.equal(consent().checked, false, '新候选的预检发布：勾选复位');
          sb.change(consent(), true, true);
          await sb.turns();
          assert.equal(confirm().disabled, false, '新候选的预检勾选后可以确认');
          // 另一页采用了新正式计划，原页重检同一候选：普通候选得 409 snapshot_stale。
          sb.click(btnIn(sb, '重新预检', dialog()));
          await sb.turns();
          await answer(moved());
          assert(dialog().textContent.includes(movedMessage), '显示不能采用的原因');
          assert(!dialog().textContent.includes('11 道'), '重检被明确否决：撤下在用的预检');
          assert.equal(consent().checked, false, '撤下预检：勾选随之撤下');
          assert.equal(consent().disabled, true, '撤下预检后不能勾选');
          assert.equal(confirm().disabled, true, '撤下预检后不能确认');
          const sent = adopts.length;
          sb.click(confirm());
          await sb.turns();
          assert.equal(adopts.length, sent, '撤下预检后直接触发确认不发命令');
          unsubscribe();
          m.unmount();
        }

        // ⑥ 试调采用预检（真实 TrialAdoptionAPI，只替换传输应答）：同一已保存方案普通重检 500 保留预检与勾选；结果未知按原键核对；
        // 另一页采用了新正式计划，原页重检同一已保存方案，收到 can_adopt:false 与空写票：显示原因、不能确认，直接触发确认也不发命令。
        {
          const S1 = ref(1431), DR = ref(1432), PLAN = ref(1433);
          const previews = [], adopts = [];
          let adoptAnswer = null, keySeq = 0;
          const data = { scenario_ref: S1, draft_ref: DR, name: '试调方案', task_count: 5, scenario_task_count: 5, baseline: { plan_ref: PLAN, version: 1 }, tasks: [] };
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
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => { adopts.push({ token: body.write_token, key: body.request_key }); return adoptAnswer(); },
            },
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李工' }), write() {}, useHint: () => '' },
            'WorkbenchTerms.js': { handler: '经办人' },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'RunAdoptionAPI.js', 'TrialAdoptionAPI.js', 'TrialAdoptionControls.jsx', 'TrialAdoptionState.js', 'TrialAdoptionAction.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { TrialAdoptionAction } = getMod('TrialAdoptionAction.jsx');
          const m = sb.mount(R.createElement(TrialAdoptionAction, { data, disabled: false, onAdopted() {}, onNavigate() {} }));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '确认正式采用试调方案');
          const consent = () => dialog().find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const confirm = () => btnIn(sb, '确认正式采用', dialog());
          const answer = async value => { const req = previews.at(-1); if (value instanceof Error) req.reject(value); else req.resolve(value); await sb.turns(); };
          sb.click(btnIn(sb, '采用方案'));
          await answer(ready(tok('t')));
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA'), '按试调采用');
          sb.change(consent(), true, true);
          await sb.turns();
          assert(confirm().disabled === false);
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA'), '按试调采用，补充说明');
          await sb.turns();
          assert.equal(consent().checked, true, '改采用原因不撤勾选：原因与经办人只在确认时送，勾选属于它指向的那份预检');
          sb.click(btnIn(sb, '重新预检', dialog()));
          await answer(Object.assign(new Error('试调预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert.equal(consent().checked, true, '同一来源普通重检 500：勾选保留');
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
          assert.equal(consent().checked, false, '业务阻断：勾选复位');
          assert.equal(consent().disabled, true, '业务阻断：不能勾选');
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
            role_totals: { before: prepRoles(null), after: prepRoles('retained') }, coverage: { before: prepCoverage('unknown'), after: prepCoverage('retained') } };
          const changeSide = { changed_machine_count: 0, conflict: false, conflict_count: 0, count: 0, covered_operation_refs: [OP], events: [], issues: [],
            known_changed_machine_count: 0, known_count: 0, metric_version: 'type_changeover_v2', source: 'saved_arrangement_sequence', state: 'complete', unknown_count: 0 };
          const changeovers = { metric_version: 'type_changeover_v2', scope: 'complete_trial', before: changeSide, after: changeSide };
          const scenario = () => ({ meta: { as_of: '2026-10-12T08:00:00' }, data: {
            scenario_ref: S1, draft_ref: DR, name: '试调方案', status: 'saved', base: { plan_ref: PLAN1 }, base_identity: { kind: 'official', plan_ref: PLAN1, version: 1, display_name: '正式采用方案' }, baseline,
            task_count: 1, scenario_task_count: 1, unplanned_operations: [], change_history: [], resources: { machines: [], operators: [], authorizations: [] },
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
            'TrialViewState.js': { useView: () => ({ value: { result_tab: 'adoptions' }, change: () => true, reset() {} }), defaults: () => ({ result_tab: 'adoptions' }), Notice: () => null },
            'TrialGantt.jsx': Object.assign(() => null, { resourceNames: () => value => value }),
            'TrialDetails.jsx': () => null,
            'TrialCatalog.jsx': { Directory: () => null, Create: () => null },
            'RunOperationEffort.jsx': { Effort: () => null },
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李工' }), write() {}, useHint: () => '' },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchCaption.jsx': { useCaption() {} },
            'WorkbenchPageContext.jsx': { useNavigate: () => () => {} },
            'DecisionHistoryAPI.js': { historyOrigin: () => null },
            'ResourceControls.jsx': controlsStub(R),
          };
          const getMod = sb.load(['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/query.js', 'RunGenerationContract.js',
            'WorkbenchFormat.js', 'WorkbenchTerms.js', 'TrialContract.js', 'TrialSession.js', 'TrialAdoptionHistoryAPI.js', 'TrialAdoptionHistoryState.js', 'TrialAdoptionHistory.jsx',
            'TrialResults.jsx', 'RunAdoptionAPI.js', 'TrialAdoptionAPI.js', 'TrialAdoptionControls.jsx', 'TrialAdoptionState.js', 'TrialAdoptionAction.jsx', 'TrialWorkspace.jsx']);
          const Guards = getMod('WorkbenchGuards.js').default;
          const unsubscribe = Guards.subscribe(p => { if (p) Guards.resolvePrompt(p.id, true); });
          const { TrialWorkspaceSession } = getMod('TrialWorkspace.jsx');
          const { TrialAdoptionAction } = getMod('TrialAdoptionAction.jsx');
          const m = sb.mount(R.createElement(TrialWorkspaceSession, { initialTarget: { scenario_ref: S1 }, onNavigate() {}, onTargetChange() {},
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
          sb.change(dialog().find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), true, true);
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
          unsubscribe();
          m.unmount();
        }

        // ⑦ 定额校准采用（真实 CalibrationAdoptionAPI，只替换传输应答）：一页取得预检并勾选，另一页改了模板定额，原页重检。
        // 回包里的建议行与发起预检时的绑定事实不一致，按过期码 calibration_source_changed 报出：撤下预检与勾选、显示中文原因，
        // 直接触发确认不发命令；普通重检 500 保留预检与勾选；刷新所选模板读回新依据后重新预检，确认实际发出新预检的票。
        {
          const TPL = ref(1441);
          const rowV1 = { template_operation_ref: TPL, template_revision: 1, template_snapshot: tok('v'), part_ref: ref(1442), part_no: 'P-1441', part_name: '轴',
            sequence: 10, operation_label: '车削', source: 'internal', old_unit_hours: 2, suggested_unit_hours: 1.5, sample_count: 3, eligible_sample_count: 3,
            candidate_count: 3, excluded_count: 0, sample_refs: [], sample_revisions: [], exclusion_reasons: [], method_version: 'm1' };
          const rowV2 = { ...rowV1, template_revision: 2, template_snapshot: tok('w'), old_unit_hours: 1.8 };
          const filled = { reason: '按完工记录核定', declared_operator: '张工' };
          const previewOf = (suggestion, token) => ({ template_operation_ref: TPL, suggestion, generated_at: '2026-10-10T08:00:00', input: filled, samples: [],
            latest_adoption: null, effect_scope: 'future_template_use_only', validation: { status: 'valid', can_adopt: true, issues: [] },
            write_context: { write_token: token, expires_at: null, capabilities: { 'calibration.adopt': true }, blocked_reasons: [] } });
          const previews = [], adopts = [];
          let keySeq = 0;
          const sb = createSandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + String(++keySeq).padStart(48, '0'),
              preview: () => new Promise((resolve, reject) => { previews.push({ resolve: value => resolve({ data: value }), reject }); }),
              command: async (path, body) => {
                adopts.push(body.write_token);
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
          const props = row => ({ selected: TPL, detail: { suggestion: row, samples: [] }, loading: false, detailError: null, stale: false,
            onStageRefresh: async () => ({ commit: () => true }), onCommitted() {} });
          const m = sb.mount(R.createElement(CalibrationAdoptionAction, props(rowV1)));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '预检并采用模板定额');
          const consent = () => dialog().find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
          const confirm = () => btnIn(sb, '确认采用', dialog());
          const inspect = () => sb.click(btnIn(sb, '检查是否可采用', dialog()));
          const answer = async value => { const req = previews.at(-1); if (value instanceof Error) req.reject(value); else req.resolve(value); await sb.turns(); };
          sb.click(btnIn(sb, '预检采用'));
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), filled.reason);
          sb.change(dialog().find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '经办人'), filled.declared_operator);
          inspect();
          await answer(previewOf(rowV1, tok('c')));
          sb.change(consent(), true, true);
          await sb.turns();
          assert.equal(confirm().disabled, false, '取得预检并勾选后可确认');
          inspect();
          await answer(Object.assign(new Error('定额预检暂时读不出来。'), { status: 500, code: 'storage_failure', confirmedUncommitted: false, fields: [] }));
          assert.equal(consent().checked, true, '普通重检 500：勾选保留');
          assert.equal(confirm().disabled, false, '普通重检 500：上次预检保留、照样可确认');
          inspect();
          await answer(previewOf(rowV2, tok('d')));
          assert(dialog().textContent.includes('模板、原定额或完工记录已变化，请点「刷新所选模板」后重新预检。'), '模板依据已变：显示中文原因');
          assert(consent() === null, '模板依据已变：预检与勾选一并撤下');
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
          sb.change(consent(), true, true);
          await sb.turns();
          sb.click(confirm());
          await sb.turns();
          sameJson(adopts, [tok('d')], '读回新依据后重新预检，确认实际发出新预检的票');
          assert(sb.document.find(n => n.attributes && n.attributes['data-modal'] === '模板采用结果'), '确认成功显示采用结果');
          unsubscribe();
          m.unmount();
        }

        // ⑦b 定额校准采用的两项填写（真实 CalibrationAdoptionAPI/State/Controls；输入框与总错误框用真实 ResourceControls.Field/ErrorBox
        // 和 WorkbenchReferences.WorkbenchError，只替换传输与弹窗、按钮外观）：原因已填、经办人留空就点「检查是否可采用」，
        // 预检与采用都不发请求；“请填写经办人。”只在经办人输入框下出现一次，总错误框不重复。
        {
          const TPL = ref(1451);
          const row = { template_operation_ref: TPL, template_revision: 1, template_snapshot: tok('v'), part_ref: ref(1452), part_no: 'P-1451', part_name: '轴',
            sequence: 10, operation_label: '车削', source: 'internal', old_unit_hours: 2, suggested_unit_hours: 1.5, sample_count: 3, eligible_sample_count: 3,
            candidate_count: 3, excluded_count: 0, sample_refs: [], sample_revisions: [], exclusion_reasons: [], method_version: 'm1' };
          const posts = [];
          const sb = createSandbox({});
          const R = sb.ctx.React;
          const looks = controlsStub(R);
          sb.ctx.__wbStubs = {
            'shared/network/transport.js': {
              requestKey: p => p + '-' + '1'.padStart(48, '0'),
              preview: async path => { posts.push(path); throw new Error('不应发出预检'); },
              command: async path => { posts.push(path); throw new Error('不应发出采用'); },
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
          const m = sb.mount(R.createElement(CalibrationAdoptionAction, { selected: TPL, detail: { suggestion: row, samples: [] }, loading: false, detailError: null, stale: false,
            onStageRefresh: async () => ({ commit: () => true }), onCommitted() {} }));
          const dialog = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '预检并采用模板定额');
          const field = path => dialog().find(n => n.attributes && n.attributes['data-field-path'] === path);
          sb.click(btnIn(sb, '预检采用'));
          sb.change(dialog().find(n => n.tagName === 'TEXTAREA' && n.attributes['aria-label'] === '采用原因'), '按完工记录核定');
          sb.click(btnIn(sb, '检查是否可采用', dialog()));
          await sb.turns();
          assert.equal(posts.length, 0, '经办人留空：预检不发请求');
          assert.equal(dialog().textContent.split('请填写经办人。').length - 1, 1, '经办人的提示只出现一次');
          assert(field('declared_operator').textContent.includes('请填写经办人。'), '提示标在经办人输入框下');
          assert(!field('reason').textContent.includes('请填写'), '已填的采用原因不标错');
          assert(!dialog().find(n => n.attributes && n.attributes.role === 'alert'), '总错误框不重复这项提示');
          sb.click(btnIn(sb, '确认采用', dialog()));
          await sb.turns();
          assert.equal(posts.length, 0, '没有预检：直接触发确认也不发采用请求');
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
          let hostReads = 0, cfgReads = 0, nextSave = null;
          const saves = [];
          const { sb, mount, button } = maintenanceSandbox({
            host: async () => { hostReads++; return { ...readyHost }; },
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
          nextSave = () => ({ kind: 'config', command: { ok: true, result: 'committed', receipt_ref: tok('r'), replayed: false, warnings: [] } });
          sb.submitForm(form());
          await sb.turns();
          sameJson(saves.map(s => s.token), [cfgToken, cfgToken], '重读后的同串票可以再保存');
          assert.notEqual(saves[1].requestKey, saves[0].requestKey, '被明确拒绝的保存已结束，新保存换新键');
          m.unmount();
        }

        // 2. 系统备份：删除被明确判过期只锁这一文件行，新增被判过期锁这次清单的新增；「确认结果」不恢复资格，重新读取清单才恢复。
        //    文件命令不带 request_key；结果未知不是拒绝，按无筛选维护记录核对，不登记、不重放。
        {
          let hostReads = 0, nextCommand = null;
          const listReads = [], commands = [];
          const { sb, mount, button } = maintenanceSandbox({
            host: async () => { hostReads++; return { ...readyHost }; },
            read: async (kind, input) => {
              if (kind === 'logs') return sb.arrive({ meta: { snapshot_ref: tok('l'), as_of: '2026-10-12T08:00:00' }, data: { rows: [], sources: [], page: { number: 1, size: 10, total: 0, pages: 1 } } });
              assert.equal(kind, 'backups');
              listReads.push({ ...input });
              return sb.arrive({ meta: { snapshot_ref: tok('s'), as_of: '2026-10-12T08:00:00' }, data: {
                rows: [{ ...backupRow }], sources: [], page: { number: 1, size: 10, total: 1, pages: 1 },
                capabilities: { create: true, delete: true, restore: true, blocked_reason: '', restore_reason: '' },
                create_context: { write_token: createToken } } });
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
          await confirm('删除备份', '确认删除');
          sameJson(commands.map(c => [c[0], c[1], c.length]), [['delete', rowToken, 3]], '删除送出该行的票，文件命令不带 request_key');
          assert.equal(hostReads, hostReadsBeforeDelete + 1, '被拒后只查了维护状态');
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
          // 结果未知：从无筛选维护记录核对，核对后该行的票没有被当成过期。
          nextCommand = () => { throw Object.assign(new Error('无法连接本机服务'), { code: 'timeout', status: null, confirmedUncommitted: false }); };
          await confirm('删除备份', '确认删除');
          sameJson(commands.map(c => [c[0], c[1], c.length]), [['delete', rowToken, 3], ['create', createToken, 3], ['delete', rowToken, 3]]);
          sameJson(listReads.at(-1), { ...emptyFilters, page: 1, page_size: 50, snapshot_ref: '' }, '结果未知时按无筛选维护记录核对');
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
