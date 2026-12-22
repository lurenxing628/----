"""Frontend workbench contracts for navigation, dirty guards, memoized projections, and single-pass receipt validation."""

import json
import os
from datetime import datetime
from pathlib import Path

from core.models.enums import PYTHON38_ISSPACE_CODEPOINTS, RETENTION_REASON_VALUES
from core.models.process_route_text import parse_explicit_route, serialize_route_rows
from core.services.workbench.facts.archived_calendar import ArchivedCalendar, public_archived_calendar
from core.shared.local_datetime import datetime_to_us
from tests._support.node_runtime_support import run_node
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES

ROOT = Path(__file__).resolve().parents[2]


def _run_node(script: str) -> dict:
    wrapped = f"'use strict';\n(async () => {{\n{script}\n}})().catch(err => {{ console.error(err); process.exit(1); }});"
    result = run_node(
        ["-"],
        input=wrapped,
        cwd=ROOT,
        env=dict(os.environ, WORKBENCH_NAVIGATION_RULES=json.dumps(NAVIGATION_RULES)),
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_scroll_and_context_save_errors_keep_workspace_and_dirty_guard_mounted():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const os = require('node:os');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile, bundleProduction } = require('./scripts/workbench/compile.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const files = ['WorkbenchGuards.js', 'WorkbenchNavigation.js', 'shell/main.jsx'];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        function createHarness(initialHref = 'http://127.0.0.1:8080/workbench?view=batches', instanceLabel = '') {
          let cursor = 0, rootTree = null, replaceError = null;
          const slots = [], effects = [], layoutEffects = [], listeners = new Map(), docListeners = new Map();
          const boot = {
            schema_version: 1,
            view: 'batches',
            entry_url: '/workbench',
            trial_url: '/workbench/trial',
            help_url: '/docs/manual',
            instance_label: instanceLabel,
            messages: [],
            titles: { dashboard: '值班台', batches: '批次管理', system: '系统管理' },
            enabled_views: ['dashboard', 'batches', 'system'],
            view_aliases: {},
            navigation_rules: JSON.parse(process.env.WORKBENCH_NAVIGATION_RULES),
            nav_groups: [{ title: '主导航', items: [
              { id: 'dashboard', label: '值班台', icon: 'home' },
              { id: 'batches', label: '批次管理', icon: 'box' },
              { id: 'system', label: '系统管理', icon: 'settings' },
            ] }],
          };
          const rootEl = {
            attrs: {},
            setAttribute(k, v) { this.attrs[k] = v; },
            replaceChildren() {},
          };
          const sameDeps = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
          let AppComp = null;
          const React = {
            Fragment: 'fragment',
            createElement(type, props, ...children) {
              const flat = children.flat(Infinity);
              if (props && props.ref && typeof props.ref === 'object' && props.ref.current === null) {
                props.ref.current = { clientWidth: 640, clientHeight: 600, scrollHeight: 1600, scrollTop: 0, focus() {}, scrollIntoView() {}, closest: sel => sel === '.page-content' ? { getBoundingClientRect: () => ({ top: 60, left: 0, bottom: 800 }) } : null, getBoundingClientRect: () => ({ top: 100, left: 0, bottom: 120 }) };
              }
              return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
            },
            useId() { return ':r' + (cursor++) + ':'; },
            useRef(val) {
              const i = cursor++;
              if (!slots[i]) slots[i] = { current: val };
              return slots[i];
            },
            useState(init) {
              const i = cursor++;
              if (!slots[i]) slots[i] = { value: typeof init === 'function' ? init() : init };
              const slot = slots[i];
              return [slot.value, next => { slot.value = typeof next === 'function' ? next(slot.value) : next; }];
            },
            useCallback(fn, deps) { return this.useMemo(() => fn, deps); },
            useMemo(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) slots[i] = { deps, value: fn() };
              return slots[i].value;
            },
            useLayoutEffect(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
                const prev = slots[i];
                slots[i] = { deps };
                layoutEffects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
              }
            },
            useEffect(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
                const prev = slots[i];
                slots[i] = { deps };
                effects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
              }
            },
          };

          let scheduledSave = null, isDirty = true;
          const historyObj = {
            state: { workbench: { view: 'batches', context: {}, key: 0 } },
            scrollRestoration: 'auto',
            replaceState(nextState, _title, nextUrl) {
              if (replaceError) throw replaceError;
              this.state = nextState;
              if (nextUrl) w.location.href = new URL(nextUrl, w.location.origin).href;
            },
            pushState(nextState, _title, nextUrl) {
              this.state = nextState;
              if (nextUrl) w.location.href = new URL(nextUrl, w.location.origin).href;
            },
            go() {},
          };

          let workspaceMounts = 0, workspaceUnmounts = 0, rememberedCallback = null;
          function BatchWorkspace() {
            w.__wbRuntime.getModule('WorkbenchGuards.js').useDirtyGuard({ owner: 'batch-editor', dirty: isDirty, message: '批次草稿未保存' });
            React.useEffect(() => {
              workspaceMounts++;
              return () => { workspaceUnmounts++; };
            }, []);
            return React.createElement('div', { 'data-workspace': 'batches' }, 'batches-mounted');
          }

          const w = vm.createContext({
            console, URL, Set, Map, Error, TypeError, Event: class { constructor(t) { this.type = t; } },
            performance: { now: () => 0 },
            requestAnimationFrame: () => 1,
            cancelAnimationFrame: () => {},
            setTimeout: fn => { scheduledSave = fn; return 1; },
            clearTimeout: () => { scheduledSave = null; },
            location: new URL(initialHref),
            history: historyObj,
            document: {
              title: '',
              activeElement: null,
              body: {},
              documentElement: { getAttribute: () => null },
              getElementById(id) {
                if (id === 'root') return rootEl;
                if (id === 'workbench-boot') return { textContent: JSON.stringify(boot) };
                return null;
              },
              querySelector() { return { scrollTop: 10, scrollLeft: 0, querySelectorAll: () => [] }; },
              addEventListener(type, fn) { if (!docListeners.has(type)) docListeners.set(type, new Set()); docListeners.get(type).add(fn); },
              removeEventListener(type, fn) { docListeners.get(type)?.delete(fn); },
            },
            React,
            ReactDOM: {
              createRoot() {
                return { render(el) { AppComp = el.type; } };
              },
            },
            __wbStubs: {
              'shared/runtime/theme.js': { get: () => ({ theme: 'light', error: '' }), subscribe: () => () => {}, set() {} },
              'WorkbenchScrollShadows.js': { attach: () => () => {} },
              'BatchAPI.js': { create: () => ({}) },
              'ResourceControls.jsx': { Icon: () => null, hasOpenModal: () => false },
              'shared/ui/icons.jsx': { Ico: () => null },
              'WorkbenchControlStyles.jsx': () => null,
              'WorkbenchControls.jsx': () => null,
              'WorkbenchNumberControls.jsx': () => null,
              'WorkbenchGuardHost.jsx': () => null,
              'WorkbenchPageContext.jsx': {
                Provider({ remember, children }) { rememberedCallback = remember; return children; },
              },
              'WorkbenchCaption.jsx': {
                Caption: () => null,
                Provider({ children }) { return children; },
              },
              'WorkbenchBoundary.jsx': ({ children }) => children,
              'BatchWorkspace.jsx': BatchWorkspace,
              'DashboardWorkspace.jsx': () => React.createElement('div', { 'data-workspace': 'dashboard' }, 'dashboard-mounted'),
            },
            addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); },
            removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
            dispatchEvent() {},
            scrollTo() {},
            scrollX: 0,
            scrollY: 20,
          });
          w.window = w;

          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const WorkbenchGuards = w.__wbRuntime.getModule('WorkbenchGuards.js');

          function renderTree(node) {
            if (!node || typeof node !== 'object') return node;
            if (Array.isArray(node)) return node.map(renderTree);
            if (typeof node.type === 'function') return renderTree(node.type(node.props || {}));
            const children = node.props && node.props.children !== undefined ? renderTree(node.props.children) : undefined;
            return { ...node, props: { ...(node.props || {}), children } };
          }
          function render() {
            cursor = 0;
            rootTree = renderTree(React.createElement(AppComp, {}));
            while (layoutEffects.length) layoutEffects.shift()();
            while (effects.length) effects.shift()();
            return rootTree;
          }
          function find(node, pred) {
            if (!node || typeof node !== 'object') return null;
            if (Array.isArray(node)) {
              for (const item of node) { const hit = find(item, pred); if (hit) return hit; }
              return null;
            }
            if (pred(node)) return node;
            return find(node.props && node.props.children, pred);
          }

          return {
            w,
            render,
            find,
            setReplaceError(err) { replaceError = err; },
            setDirty(val) { isDirty = val; },
            triggerScroll() { for (const fn of docListeners.get('scroll') || []) fn(); },
            flushScheduledSave() { if (scheduledSave) { const fn = scheduledSave; scheduledSave = null; fn(); } },
            triggerPagehide() { for (const fn of listeners.get('pagehide') || []) fn(); },
            triggerPopstate() { for (const fn of listeners.get('popstate') || []) fn(); },
            getRemembered: () => rememberedCallback,
            stats: () => ({ workspaceMounts, workspaceUnmounts, dirty: WorkbenchGuards.hasDirty() }),
          };
        }

        // 1. Save / pagehide / rememberPage and onRestore replaceState error keeps workspace and dirty guard mounted.
        const h = createHarness();
        let tree = h.render();
        const instance = n => n.props && n.props.className === 'wb-instance-label';
        assert(!h.find(tree, instance), '正式数据的顶栏不显示默认标签，也不留空占位');
        const sample = createHarness(undefined, '复杂样例 · 独立数据');
        assert.equal(sample.find(sample.render(), instance).props.title, '复杂样例 · 独立数据');
        assert.equal(h.stats().workspaceMounts, 1);
        assert.equal(h.stats().dirty, true);

        // Navigation errors go through WorkbenchError: kit copy is shown, other errors show the shell fallback and keep
        // their original text only in the collapsed reference.
        const shown = node => !node || typeof node !== 'object' ? (node == null || typeof node === 'boolean' ? '' : String(node))
          : Array.isArray(node) ? node.map(shown).join('') : node.type === 'details' ? '' : shown(node.props && node.props.children);
        const errorBox = tree => h.find(tree, n => n.props && n.props.className === 'wb-error' && n.props.role === 'alert');

        // Trigger rememberPage while restoring is true and replaceState throws a browser (non-kit) error.
        const browserError = "Failed to execute 'replaceState' on 'History': QuotaExceededError";
        h.setReplaceError(new Error(browserError));
        h.getRemembered()({ filter: 'urgent' });
        h.triggerPagehide();
        tree = h.render();
        assert.equal(h.stats().workspaceMounts, 1);
        assert.equal(h.stats().workspaceUnmounts, 0, 'Active workspace must NOT unmount on replaceState failure');
        assert.equal(h.stats().dirty, true, 'Dirty guard must remain active');
        assert.ok(h.find(tree, n => n.props && n.props['data-workspace'] === 'batches'), 'BatchWorkspace stays mounted');
        let navAlert = errorBox(tree);
        assert.equal(shown(navAlert), '页面跳转或位置记录没有完成，请从侧栏重新打开。');
        assert.ok(JSON.stringify(navAlert).includes(browserError), 'The original browser message stays in the collapsed reference');

        // Trigger onRestore via popstate when captured snapshot exists and remember throws: sets navigationError and keeps workspace mounted.
        h.setDirty(false);
        h.render();
        h.setReplaceError(h.w.__wbRuntime.getModule('shared/contract/kit.js').failure('恢复历史状态失败：达到配额上限'));
        h.triggerPopstate();
        tree = h.render();
        assert.equal(h.stats().workspaceMounts, 1);
        assert.equal(h.stats().workspaceUnmounts, 0);
        assert.ok(h.find(tree, n => n.props && n.props['data-workspace'] === 'batches'), 'Restored BatchWorkspace stays mounted when remember throws');
        navAlert = errorBox(tree);
        assert.equal(shown(navAlert), '恢复历史状态失败：达到配额上限');

        // 2. Unresolvable initial route still sets page.error and does not mount workspace.
        const bad = createHarness('http://127.0.0.1:8080/workbench?view=nonexistent');
        const badTree = bad.render();
        assert.equal(bad.stats().workspaceMounts, 0);
        assert(!bad.find(badTree, n => n.props && n.props['data-workspace'] === 'batches'), 'Unresolvable initial route does not mount BatchWorkspace');
        assert.equal(shown(errorBox(badTree)), '页面地址里的定位信息无效，没有自动改成别的记录或范围。请从侧栏重新打开。');

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_system_maintenance_config_dirty_guard_and_cleanup_status_contract():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const os = require('node:os');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile, bundleProduction } = require('./scripts/workbench/compile.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const files = [
          'WorkbenchTerms.js', 'shared/network/transport.js', 'WorkbenchGuards.js', 'SystemRestoreStatus.js',
          'SystemMaintenanceAPI.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx',
          'SystemMaintenanceConfig.jsx', 'SystemLive.jsx'
        ];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        let cursor = 0;
        const slots = [], effects = [], layoutEffects = [];
        const sameDeps = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
        const React = {
          Fragment: 'fragment',
          createElement(type, props, ...children) {
            const flat = children.flat(Infinity);
            return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
          },
          useId() { return ':id-' + (cursor++) + ':'; },
          useRef(v) { const i = cursor++; if (!slots[i]) slots[i] = { current: v }; return slots[i]; },
          useState(init) {
            const i = cursor++;
            if (!slots[i]) slots[i] = { value: typeof init === 'function' ? init() : init };
            const s = slots[i];
            return [s.value, next => { s.value = typeof next === 'function' ? next(s.value) : next; }];
          },
          useReducer(red, init) {
            const [v, set] = this.useState(init);
            return [v, act => set(old => red(old, act))];
          },
          useCallback(fn, deps) { return this.useMemo(() => fn, deps); },
          useMemo(fn, deps) {
            const i = cursor++;
            if (!slots[i] || !sameDeps(slots[i].deps, deps)) slots[i] = { deps, value: fn() };
            return slots[i].value;
          },
          useLayoutEffect(fn, deps) {
            const i = cursor++;
            if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
              const prev = slots[i];
              slots[i] = { deps };
              layoutEffects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
            }
          },
          useEffect(fn, deps) {
            const i = cursor++;
            if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
              const prev = slots[i];
              slots[i] = { deps };
              effects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
            }
          },
        };

        const configPayload = {
          data: {
            values: {
              auto_backup_enabled: 'yes',
              auto_backup_interval_minutes: 60,
              auto_backup_cleanup_enabled: 'yes',
              auto_backup_keep_days: 7,
              auto_backup_cleanup_interval_minutes: 120,
              auto_log_cleanup_enabled: 'yes',
              auto_log_cleanup_keep_days: 30,
              auto_log_cleanup_interval_minutes: 180,
            },
            defaulted_fields: [],
            write_context: { write_token: 'w'.repeat(32) },
          },
        };

        const w = vm.createContext({
          console, URL, Set, Map, Error, TypeError, Date, Math, Number, String, Boolean, Array, Object, JSON, RegExp, Promise,
          AbortController,
          setTimeout, clearTimeout,
          React,
          addEventListener() {},
          removeEventListener() {},
          document: {
            activeElement: null,
            getElementById: () => ({ focus() {} }),
          },
          __wbStubs: {
            'shared/ui/icons.jsx': { SMIcon: () => null },
            'shell/SystemManagementScreen.jsx': { SMUnavailable: () => null, SMStatus: () => null },
            'shared/ui/Metric.jsx': { MetricStrip: 'div', Metric: 'div' },
            'shared/runtime/environment.js': { inspectEnvironment: () => ({ schemaVersion: 1, checkedAt: '2026-10-30T08:00:00Z', protocol: 'http:', checks: [] }) },
            'WorkbenchPageContext.jsx': { useSnapshot() {} },
            'WorkbenchFormat.js': { dateTime: String, instant: String, number: String },
            'WorkbenchReferences.jsx': { WorkbenchReference: 'reference', WorkbenchError: 'error-box' },
            'ResourceControls.jsx': {
              Button(props) { return React.createElement('button', props, props.children); },
              Modal: 'modal',
              EmptyState: 'empty',
              Pager: 'pager',
            },
            'shared/session/query.js': {
              useQuery() { return { result: configPayload, error: null, loading: false }; },
            },
          },
        });
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });

        const WorkbenchGuards = w.__wbRuntime.getModule('WorkbenchGuards.js');
        const SystemMaintenanceConfig = w.__wbRuntime.getModule('SystemMaintenanceConfig.jsx').SystemMaintenanceConfig;

        const prompts = [];
        WorkbenchGuards.subscribe(p => prompts.push(p));

        function renderNode(node) {
          if (!node || typeof node !== 'object') return node;
          if (Array.isArray(node)) return node.map(renderNode);
          if (typeof node.type === 'function') return renderNode(node.type(node.props || {}));
          const children = node.props && node.props.children !== undefined ? renderNode(node.props.children) : undefined;
          return { ...node, props: { ...(node.props || {}), children } };
        }
        function find(node, pred) {
          if (!node || typeof node !== 'object') return null;
          if (Array.isArray(node)) {
            for (const item of node) { const hit = find(item, pred); if (hit) return hit; }
            return null;
          }
          if (pred(node)) return node;
          return find(node.props && node.props.children, pred);
        }

        let currentTab = 'config', isActive = true, isSuspended = false;
        const ledger = w.__wbRuntime.getModule('shared/session/write-basis.js').createBasisLedger();
        const command = { locked: false, lockedReason: '', get suspended() { return isSuspended; }, configRefreshing: false, ledger, isConfigBusy: () => false, execute() {}, clearConfigRejection() {} };
        function renderConfig() {
          cursor = 0;
          const tree = renderNode(React.createElement(SystemMaintenanceConfig, {
            revision: '1:0', command, active: isActive, tab: currentTab,
            theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {},
          }));
          while (layoutEffects.length) layoutEffects.shift()();
          while (effects.length) effects.shift()();
          return tree;
        }

        let tree = renderConfig();
        tree = renderConfig();
        assert.equal(WorkbenchGuards.hasDirty(), false);

        const intervalInput = find(tree, n => n.type === 'input' && n.props.id === 'sm-maintenance-auto_backup_interval_minutes');
        assert.ok(intervalInput);
        intervalInput.props.onChange({ target: { value: '90' } });
        tree = renderConfig();
        assert.equal(WorkbenchGuards.hasDirty(), true, 'Modified config draft must register dirty guard');

        // Prompt contains exact expected message.
        const leavePromise = WorkbenchGuards.confirmLeave();
        const prompt = WorkbenchGuards.getPrompt();
        assert.ok(prompt && prompt.messages.includes('系统自动维护配置存在未保存修改，确认离开当前页面吗？'));
        WorkbenchGuards.resolvePrompt(prompt.id, false);
        assert.equal(await leavePromise, false);

        // Temporarily suspending read (active=false while tab==='config') preserves the unsaved draft!
        isActive = false; isSuspended = true;
        tree = renderConfig();
        isActive = true; isSuspended = false;
        tree = renderConfig();
        const afterSuspendInput = find(tree, n => n.type === 'input' && n.props.id === 'sm-maintenance-auto_backup_interval_minutes');
        assert.equal(String(afterSuspendInput.props.value), '90', 'Draft must survive temporary readSuspended pause on config tab');

        // Leaving the config tab (tab !== 'config') resets the unsaved draft back to base values.
        currentTab = 'overview'; isActive = false;
        tree = renderConfig();
        currentTab = 'config'; isActive = true;
        tree = renderConfig();
        const afterLeaveInput = find(tree, n => n.type === 'input' && n.props.id === 'sm-maintenance-auto_backup_interval_minutes');
        assert.equal(String(afterLeaveInput.props.value), '60', 'Draft resets after leaving config tab');
        assert.equal(WorkbenchGuards.hasDirty(), false);

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_four_interactive_views_do_zero_redundant_work_on_unrelated_state_changes():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const os = require('node:os');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile, bundleProduction } = require('./scripts/workbench/compile.cjs');
        const { routeFetch, browser, envelope } = require('./tests/workbench/route_fetch.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const files = [
          'FieldDetail.jsx',
          'OperatorMachinePermissions.jsx',
          'BatchMaterialEditor.jsx',
          'ProcessStageEditor.jsx',
          'ProcessGroupEditor.jsx',
        ];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        function createHookHost() {
          let cursor = 0;
          const slots = [], effects = [], layoutEffects = [];
          const sameDeps = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
          const React = {
            Fragment: 'fragment',
            createElement(type, props, ...children) {
              const flat = children.flat(Infinity);
              if (props && props.ref && typeof props.ref === 'object' && props.ref.current === null) {
                props.ref.current = { clientWidth: 640, clientHeight: 600, scrollHeight: 1600, scrollTop: 0, focus() {}, scrollIntoView() {}, closest: sel => sel === '.page-content' ? { getBoundingClientRect: () => ({ top: 60, left: 0, bottom: 800 }) } : null, getBoundingClientRect: () => ({ top: 100, left: 0, bottom: 120 }) };
              }
              return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
            },
            useId() { return ':id-' + (cursor++) + ':'; },
            useRef(v) { const i = cursor++; if (!slots[i]) slots[i] = { current: v }; return slots[i]; },
            useState(init) {
              const i = cursor++;
              if (!slots[i]) slots[i] = { value: typeof init === 'function' ? init() : init };
              const s = slots[i];
              return [s.value, next => { s.value = typeof next === 'function' ? next(s.value) : next; }];
            },
            useReducer(red, init) {
              const [v, set] = this.useState(init);
              return [v, act => set(old => red(old, act))];
            },
            useCallback(fn, deps) { return this.useMemo(() => fn, deps); },
            useMemo(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) slots[i] = { deps, value: fn() };
              return slots[i].value;
            },
            useLayoutEffect(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
                const prev = slots[i];
                slots[i] = { deps };
                layoutEffects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
              }
            },
            useEffect(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
                const prev = slots[i];
                slots[i] = { deps };
                effects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
              }
            },
          };
          function expand(node) {
            if (!node || typeof node !== 'object') return node;
            if (Array.isArray(node)) return node.map(expand);
            if (typeof node.type === 'function') return expand(node.type(node.props || {}));
            const children = node.props && node.props.children !== undefined ? expand(node.props.children) : undefined;
            return { ...node, props: { ...(node.props || {}), children } };
          }
          return {
            React,
            render(fn) {
              cursor = 0;
              const tree = expand(fn());
              while (layoutEffects.length) layoutEffects.shift()();
              while (effects.length) effects.shift()();
              return tree;
            },
          };
        }

        function findAll(node, pred, out = []) {
          if (!node || typeof node !== 'object') return out;
          if (Array.isArray(node)) { node.forEach(n => findAll(n, pred, out)); return out; }
          if (pred(node)) out.push(node);
          if (node.props && node.props.children !== undefined) findAll(node.props.children, pred, out);
          return out;
        }

        const ref = n => n.toString(16).padStart(48, '0');

        // 1. FieldDetail Timeline: 0 PointGanttModel.instant calls on hover and selection.
        {
          const host = createHookHost();
          let instantCalls = 0;
          const task = {
            task_ref: ref(1),
            plan_ref: ref(2),
            operation_ref: ref(3),
            batch_id: 'B-01',
            operation_label: '10 车削',
            quantity: 10,
            batch_quantity: 10,
            planned_start: '2026-10-20T08:00:00',
            planned_end: '2026-10-20T12:00:00',
            execution: {
              execution_state: 'started',
              data_gaps: [],
              voided_reports: [],
              write_context: { capabilities: { create: true }, blocked_reasons: [] },
              reports: [
                {
                  report_ref: ref(4),
                  report_no: 'R-01',
                  recorded_against_plan_ref: ref(2),
                  recorded_plan_relation: 'current',
                  completed_quantity: 5,
                  actual_start: '2026-10-20T08:30:00',
                  actual_end: '2026-10-20T10:30:00',
                  effective_processing_hours: 2,
                  actual_machine_label: 'M1',
                  actual_operator_label: 'O1',
                  remark: '',
                  write_context: { capabilities: {}, blocked_reasons: [] },
                  correction_history: [],
                },
              ],
            },
          };
          const w = vm.createContext({
            console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, Date,
            ResizeObserver: class { observe() {} disconnect() {} },
            innerWidth: 1280, innerHeight: 800,
            React: host.React,
            __wbStubs: {
              'FieldContract.js': {
                detail: v => v,
                pieceLabel: () => '整批',
                quantity: String,
                quantityReasons: {},
                blocked: () => '',
                date: String,
                display: String,
                hours: String,
                reportActions: {},
                fields: [],
              },
              'FieldControls.jsx': { Button: p => host.React.createElement('button', p, p.children), ErrorBox: () => null, Issues: () => null, State: () => null },
              'WorkbenchControls.jsx': { usePrintLayout: () => false },
              'GanttPresentation.js': { axis: () => ({ ticks: [{ at: 1, x: 100 }] }), taskLines: () => ({ primary: 'R-01', secondary: '' }) },
              'GanttPresentationUI.jsx': { Axis: () => null },
              'PointContract.js': { isPoint: () => false },
              'PointGanttModel.js': { bounds: (s, e) => ({ start: s, end: e }), instant: v => { instantCalls++; return Date.parse(v + 'Z'); } },
              'PointGantt.jsx': { Marker: 'marker' },
              // 详情画面读过渡展示值 shown，写入依据只认 result：已读回的稳定态两者是同一份。
              'shared/session/query.js': { useQuery: () => { const read = { data: { task } }; return { loading: false, result: read, shown: read, error: null }; } },
              'ResourceControls.jsx': { EmptyState: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'FieldVoidEditor.jsx': () => null,
              'FieldEditor.jsx': () => null,
            },
          });
          w.window = w;
          vm.runInContext(compiled.outputs[0].code, w);
          const FieldDetail = w.__wbRuntime.getModule('FieldDetail.jsx').FieldDetail;

          const detailCmd = commandStub({ locked: false });
          const renderDetail = () => host.render(() => host.React.createElement(FieldDetail, {
            taskRef: ref(1), scope: {}, snapshot: 's', revision: 0,
            command: detailCmd, editor: null, retained: null,
            taskOutOfScope: false, reportRetired: false,
            isCurrentOfficial: false, refreshing: false, progress: { locked: false }, onTaskStatus() {},
            onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {},
          }));
          let tree = renderDetail();
          const toggleBtn = findAll(tree, n => n.type === 'button' && n.props.children === '作业时间线')[0];
          toggleBtn.props.onClick();
          instantCalls = 0;
          tree = renderDetail();
          assert.ok(instantCalls > 0, 'Initial timeline open parses instants once');
          instantCalls = 0;
          const bar = findAll(tree, n => n.type === 'button' && String(n.props.className || '').includes('field-timeline-bar'))[0];
          bar.props.onMouseEnter({ currentTarget: { getBoundingClientRect: () => ({ left: 20, bottom: 40 }) } });
          tree = renderDetail();
          bar.props.onClick();
          tree = renderDetail();
          bar.props.onBlur();
          tree = renderDetail();
          assert.equal(instantCalls, 0, 'Hover and selection on Timeline must do 0 PointGanttModel.instant calls');

          // 1b. FieldDetail with real useQuery skips transient null snapshot during parent refresh and preserves nextDraft.
          const realHost = createHookHost();
          const detailCalls = [], continueResults = [];
          const realCtx = vm.createContext({
            console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map, WeakMap, WeakSet, Date, Promise, Error, TypeError,
            AbortController, DOMException,
            ResizeObserver: class { observe() {} disconnect() {} },
            innerWidth: 1280, innerHeight: 800,
            React: realHost.React,
            __wbStubs: {
              'FieldContract.js': {
                detail: v => v,
                pieceLabel: () => '整批',
                quantity: String,
                quantityReasons: {},
                blocked: () => '',
                date: String,
                display: String,
                hours: String,
                reportActions: {},
                fields: [],
              },
              'FieldControls.jsx': { Button: p => realHost.React.createElement('button', p, p.children), ErrorBox: () => null, Issues: () => null, State: () => null },
              'WorkbenchControls.jsx': { usePrintLayout: () => false },
              'GanttPresentation.js': { axis: () => ({ ticks: [] }), taskLines: () => ({ primary: '', secondary: '' }) },
              'GanttPresentationUI.jsx': { Axis: () => null },
              'PlanGanttModel.js': { instant: v => Date.parse(v + 'Z') },
              'PointContract.js': { isPoint: () => false },
              'PointGanttModel.js': { bounds: (s, e) => ({ start: s, end: e }) },
              'PointGantt.jsx': { Marker: 'marker' },
              'ResourceControls.jsx': { EmptyState: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'FieldVoidEditor.jsx': () => null,
              'FieldEditor.jsx': () => null,
            },
          });
          realCtx.window = realCtx;
          // 详情读取走真实 FieldAPI 与 transport，只替换网络应答。
          browser(realCtx, routeFetch({ 'POST /api/workbench/v1/execution/tasks/*': call => {
            detailCalls.push({ targetRef: call.path.split('/').at(-1), snapshot_ref: call.body.snapshot_ref });
            return envelope({ task });
          } }));
          vm.runInContext(compiled.outputs[0].code, realCtx);
          const RealFieldDetail = realCtx.__wbRuntime.getModule('FieldDetail.jsx').FieldDetail;
          let snap = null, rev = 1, pendingNextDraft = { continueAfter: true };
          const fixedScope = { plan_ref: ref(2) };
          const handleContinueReady = res => continueResults.push(res);
          const realDetailCmd = commandStub({ locked: false });
          const renderRealDetail = () => realHost.render(() => realHost.React.createElement(RealFieldDetail, {
            taskRef: ref(1), scope: fixedScope, snapshot: snap, revision: rev,
            command: realDetailCmd, editor: null, retained: null,
            taskOutOfScope: false, reportRetired: false,
            isCurrentOfficial: false, refreshing: false, progress: { locked: false }, onTaskStatus() {},
            onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {},
            nextDraft: pendingNextDraft, onContinueReady: handleContinueReady, onRefresh() {},
          }));
          let waitTree = renderRealDetail();
          await Promise.resolve(); await Promise.resolve();
          waitTree = renderRealDetail();
          assert.equal(detailCalls.length, 0, 'Null snapshot during parent refresh must issue 0 detail requests');
          assert.equal(continueResults.length, 0, 'Null snapshot transition must not settle or cancel nextDraft');
          assert.equal(waitTree.props.children, '正在读取逐次报工…', 'Null snapshot transition must render loading status');

          snap = 'snap-2';
          renderRealDetail();
          for (let tick = 0; tick < 3; tick++) await new Promise(resolve => setImmediate(resolve));
          renderRealDetail();
          assert.deepEqual(detailCalls, [{ targetRef: ref(1), snapshot_ref: 'snap-2' }], 'Ready snapshot issues exactly 1 detail request');
          assert.equal(continueResults.length, 1, 'Ready detail resolves nextDraft continuation once');
          assert.equal(continueResults[0].task_ref, ref(1));

          // 1c. 同一道工序换票重读（keep: taskRef）：屏上接着显示上一次读回的详情、不回落成读取提示，但标读取中并锁住依赖读取身份的跳转；读回后解锁。
          pendingNextDraft = null;
          const ganttButton = tree => findAll(tree, n => n.type === 'button' && n.props.children === '现场实际甘特')[0];
          let settledTree = renderRealDetail();
          assert.equal(settledTree.props['aria-busy'], false, '1c: 已读回的详情不标读取中');
          assert.equal(ganttButton(settledTree).props.disabled, false, '1c: 已读回时可跳现场实际甘特');
          snap = 'snap-3';
          renderRealDetail();
          const rereadTree = renderRealDetail();
          assert.equal(rereadTree.type, 'section', '1c: 同主体重读期间保留上一次读回的详情');
          assert.equal(rereadTree.props['aria-busy'], true, '1c: 同主体重读期间标读取中');
          assert.equal(ganttButton(rereadTree).props.disabled, true, '1c: 同主体重读期间锁住依赖读取身份的跳转');
          for (let tick = 0; tick < 3; tick++) await new Promise(resolve => setImmediate(resolve));
          settledTree = renderRealDetail();
          assert.deepEqual(detailCalls.at(-1), { targetRef: ref(1), snapshot_ref: 'snap-3' }, '1c: 按新票重读一次');
          assert.equal(settledTree.props['aria-busy'], false, '1c: 读回后不再标读取中');
          assert.equal(ganttButton(settledTree).props.disabled, false, '1c: 读回后解锁跳转');
        }

        // 2. OperatorMachinePermissions: 0 row scans on search/query/selected changes.
        {
          const host = createHookHost();
          let originalReads = 0;
          const basePermissions = [
            new Proxy({ machine_ref: ref(10), business_code: 'M1', label: '车床1', skill_level: 'normal', is_primary: 'no' }, {
              get(target, prop) { if (prop === 'machine_ref') originalReads++; return target[prop]; },
            }),
          ];
          const w = vm.createContext({
            console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map,
            AbortController,
            React: host.React,
            __wbStubs: {
              'resource-contract.js': { blocked: () => '', stale: () => false },
              'shared/session/query.js': {
                useQuery: () => ({
                  loading: false,
                  error: null,
                  result: {
                    operator_ref: ref(20),
                    op_types: [{ ref: ref(1), business_code: 'OT1', label: '车削' }],
                    machines: [
                      { machine_ref: ref(10), business_code: 'M1', label: '车床1', status: 'active', op_type_refs: [ref(1)], qualified: true },
                      { machine_ref: ref(11), business_code: 'M2', label: '车床2', status: 'active', op_type_refs: [ref(1)], qualified: true },
                    ],
                  },
                }),
              },
              'ResourceControls.jsx': {
                Button: p => host.React.createElement('button', p, p.children),
                Icon: () => null,
                ErrorBox: () => null,
                Modal: p => host.React.createElement('div', p, p.children, p.footer),
                Status: () => null,
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
              'WorkbenchTerms.js': { refresh_latest: '刷新', skill_levels: { normal: '普通' }, primary_machine: { no: '否', yes: '是' } },
            },
          });
          w.window = w;
          vm.runInContext(compiled.outputs[1].code, w);
          const OperatorMachinePermissions = w.__wbRuntime.getModule('OperatorMachinePermissions.jsx').OperatorMachinePermissions;

          const entity = {
            ref: ref(20),
            business_code: 'OP1',
            label: '张三',
            write_context: { write_token: 'w'.repeat(32) },
            relationships: { machine_permissions: basePermissions },
          };
          const permCmd = commandStub({ phase: 'idle', locked: false, reset() {} });
          const permBasis = { current: { meta: { snapshot_ref: 's' }, data: entity }, loadFailed: false, usable: () => true };
          const renderPerm = () => host.render(() => host.React.createElement(OperatorMachinePermissions, {
            basis: permBasis, command: permCmd,
            onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, Feedback: () => null,
          }));
          let tree = renderPerm();
          originalReads = 0;
          const searchInput = findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '筛选设备')[0];
          searchInput.props.onChange({ target: { value: '车床' } });
          tree = renderPerm();
          findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '筛选设备')[0].props.onChange({ target: { value: 'M2' } });
          tree = renderPerm();
          findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '筛选设备')[0].props.onChange({ target: { value: '' } });
          tree = renderPerm();
          // Across 3 filter renders, rows shares original directly without shallow-copying and reads rows[0].machine_ref only once per render for <tr key={row.machine_ref}> (total 3),
          // never re-running fields(rows), samePermissionRows(rows, original), or MachineGroup scanning rows.
          assert.equal(originalReads, 3, 'rows shares original without shallow copy and reads machine_ref only once per render for <tr key>, with 0 memo/filter scans');
          let stringifyCalls = 0;
          const origStringify = w.JSON.stringify;
          w.JSON.stringify = (...args) => { stringifyCalls++; return origStringify(...args); };
          searchInput.props.onChange({ target: { value: '车床2' } });
          tree = renderPerm();
          // PermissionSelect uses the stored codes as option values (no JSON encoding); only re-running fields(rows)/fields(original) would call JSON.stringify.
          w.JSON.stringify = origStringify;
          assert.equal(stringifyCalls, 0, 'Search change must do 0 JSON.stringify calls on fields(rows) or fields(original)');
        }

        // 3. BatchMaterialEditor: 0 operation scans and 0 op.label reads on material search changes (#28).
        {
          const host = createHookHost();
          let opScans = 0, labelReads = 0;
          const operations = [
            new Proxy({ ref: ref(30), sequence: 10, label: '下料', piece_id: null }, {
              get(target, prop) {
                if (prop === 'piece_id') opScans++;
                if (prop === 'label') labelReads++;
                return target[prop];
              },
            }),
          ];
          const entity = {
            ref: ref(31),
            business_code: 'B-100',
            fields: { quantity: 10 },
            write_context: { write_token: 'w'.repeat(32) },
            operations,
            materials: {
              requirements: [
                { row_key: 'rk1', material_ref: ref(32), business_code: 'MAT-1', label: '钢材', unit: 'kg', required_quantity: 5, available_quantity: 2, operation_ref: null, arrivals: [], issues: [] },
              ],
            },
          };
          const w = vm.createContext({
            console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map,
            React: host.React,
            __wbStubs: {
              'BatchContract.js': {},
              'shared/session/query.js': {
                useQuery: () => ({ loading: false, error: null, reload() {}, result: { meta: { snapshot_ref: 's' }, data: { page: {}, entities: [] } } }),
              },
              'ResourceControls.jsx': {
                Button: p => host.React.createElement('button', p, p.children),
                Modal: p => host.React.createElement('div', p, p.children, p.footer),
                ErrorBox: () => null,
                Field: p => host.React.createElement('label', p, p.children),
                FieldCell: p => p.children,
                Pager: () => null,
              },
              'ResourceForms.jsx': { Feedback: () => null },
              'WorkbenchControls.jsx': { Pager: () => null },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
              'WorkbenchTerms.js': { refresh_latest: '刷新' },
            },
          });
          w.window = w;
          vm.runInContext(compiled.outputs[2].code, w);
          const BatchMaterialEditor = w.__wbRuntime.getModule('BatchMaterialEditor.jsx').BatchMaterialEditor;

          const matCmd = commandStub({ phase: 'idle', locked: false, clearRejection() {}, reset() {} });
          // 这里只数渲染期的扫描，不刷新：宿主写入依据给出开窗现值、没有失败、票可用即可。
          const matBasis = { current: { meta: { snapshot_ref: 's' }, data: entity }, loadFailed: false, usable: () => true };
          const renderMat = () => host.render(() => host.React.createElement(BatchMaterialEditor, {
            basis: matBasis, command: matCmd,
            settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {},
          }));
          let tree = renderMat();
          assert.equal(opScans, 1);
          assert.equal(labelReads, 1);
          opScans = 0;
          labelReads = 0;
          const search = findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '搜索物料')[0];
          search.props.onChange({ target: { value: '铝合金' } });
          tree = renderMat();
          assert.equal(opScans, 0, 'Material search input change must do 0 scans of entity.operations');
          assert.equal(labelReads, 0, 'Material search input change must do 0 reads of op.label');
        }

        // 4. ProcessGroupEditor: memoizes E.active(entity), preserves operation sequence order in members, and does 0 scans on total_days change.
        {
          const host = createHookHost();
          let activeCalls = 0, sourceScans = 0, sequenceReads = 0;
          const op1 = new Proxy({ ref: ref(41), sequence: 10, label: '热处理', source: 'external', status: 'active', op_type_ref: ref(44), op_type_label: '热处理', external_group_ref: null, supplier_label: '供方A' }, {
            get(t, p) { if (p === 'source') sourceScans++; return t[p]; },
          });
          const op2 = new Proxy({ ref: ref(42), sequence: 20, label: '表处', source: 'external', status: 'active', op_type_ref: ref(45), op_type_label: '表处', external_group_ref: null, supplier_label: '供方A' }, {
            get(t, p) { if (p === 'source') sourceScans++; return t[p]; },
          });
          const trackedOp = new Proxy({ ref: ref(43), sequence: 30, label: '停用工序', source: 'external', status: 'inactive', external_group_ref: null, supplier_label: '供方A' }, {
            get(t, p) { if (p === 'sequence') sequenceReads++; return t[p]; },
          });
          const entity = {
            ref: ref(40),
            operations: [op1, op2, trackedOp],
            external_groups: [],
            supplier_candidates: {},
            workflow: { stage: 'hours', ready: false, route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } },
            write_context: { write_token: 'w'.repeat(32) },
          };
          const w = vm.createContext({
            console, Math, Number, String, Boolean, Array, Object, JSON, Set, Map,
            AbortController,
            requestAnimationFrame: () => 1,
            cancelAnimationFrame: () => {},
            document: { body: {} },
            React: host.React,
            ReactDOM: { createPortal: el => el },
            __wbStubs: {
              'resource-contract.js': { own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), blocked: () => '' },
              'ProcessContract.js': { sourceLabel: s => s, stagePreview: v => v },
              'ResourceControls.jsx': {
                Button: p => host.React.createElement('button', p, p.children),
                Modal: p => host.React.createElement('div', p, p.children, p.footer),
                Search: p => host.React.createElement('input', p),
                ErrorBox: () => null,
                Issues: () => null,
                FieldCell: p => p.children,
              },
              'ResourceTables.jsx': { Pager: () => null },
              'ResourceForms.jsx': { Feedback: () => null },
              'ProcessSourceEditor.jsx': { ProcessSourcePicker: p => host.React.createElement('div', { 'data-picker': true, target: p.target }) },
              'WorkbenchTerms.js': { refresh_latest: '刷新', accept_latest: '接受' },
            },
          });
          w.window = w;
          vm.runInContext(compiled.outputs[3].code, w);
          const origActive = w.__wbRuntime.getModule('ProcessStageEditor.jsx').active;
          w.__wbRuntime.setStub('ProcessStageEditor.jsx', { active: ent => { activeCalls++; return origActive(ent); } });
          vm.runInContext(compiled.outputs[4].code, w);
          const ProcessGroupEditor = w.__wbRuntime.getModule('ProcessGroupEditor.jsx').ProcessGroupEditor;

          const result = { data: entity, meta: { source: 'production', snapshot_ref: 's'.repeat(32) } };
          const groupCmd = commandStub({ phase: 'idle', locked: false, clearRejection() {} });
          // 这里只数渲染期的扫描，不刷新：宿主写入依据给出开窗现值、没有失败、票可用即可。
          const groupBasis = { current: result, loadFailed: false, usable: () => true };
          const renderGroups = () => host.render(() => host.React.createElement(ProcessGroupEditor, {
            basis: groupBasis, command: groupCmd, guardOwner: 'pg', disabled: false,
            subjectRetired: false, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {},
          }));
          let tree = renderGroups();
          assert.equal(activeCalls, 1, 'E.active(entity) called once on mount');

          // Start a new group and click op2 (sequence 20) BEFORE op1 (sequence 10).
          const addBtn = findAll(tree, n => n.type === 'button' && n.props.children === '新增外协段')[0];
          addBtn.props.onClick();
          tree = renderGroups();
          const check20 = findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '外协段包含工序 20')[0];
          check20.props.onChange({ target: { checked: true } });
          tree = renderGroups();
          const check10 = findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '外协段包含工序 10')[0];
          check10.props.onChange({ target: { checked: true } });
          tree = renderGroups();

          // Verify start_sequence is 10 and end_sequence is 20 even though 20 was clicked first!
          const pickBtn = findAll(tree, n => n.type === 'button' && n.props.children === '选择整段供应商')[0];
          pickBtn.props.onClick();
          tree = renderGroups();
          const picker = findAll(tree, n => n.props && n.props['data-picker'] === true)[0];
          assert.equal(JSON.stringify(picker.props.target.choice.group), JSON.stringify({ start_sequence: 10, end_sequence: 20 }));

          // Now change total_days (lead_time_days): E.active must be called 0 times and externalOperations filter must run 0 times.
          activeCalls = 0;
          assert.equal(sequenceReads, 0);
          const daysInput = findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '整段外协周期')[0];
          sourceScans = 0;
          daysInput.props.onChange({ target: { value: '5' } });
          tree = renderGroups();
          assert.equal(activeCalls, 0, 'Changing total_days must do 0 E.active(entity) calls');
          assert.equal(sequenceReads, 0, 'Inactive operation in entity.operations must have 0 sequence reads before and after total_days change');
          // Only the 2 visible table rows in paging.rows read row.source 5 times each for JSX cell rendering (自制 / 外协 / 归属未定三种说明，2 * 5 = 10), 0 in E.active / members / elsewhere.
          assert.equal(sourceScans, 10, 'Changing total_days does 0 operation scans in E.active, members, or elsewhere');
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_field_editor_choices_and_single_receipt_validation():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const os = require('node:os');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile, bundleProduction } = require('./scripts/workbench/compile.cjs');
        const { envelope } = require('./tests/workbench/route_fetch.cjs');
        const { memoryStorage } = require('./tests/_support/memory_storage.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const files = [
          'WorkbenchTerms.js', 'shared/network/transport.js', 'resource-contract.js', 'resource-api.js', 'shared/session/command-session.js',
          'ResourceControls.jsx', 'FieldEditorFields.jsx',
          'BatchContract.js', 'BatchAPI.js', 'BatchForms.jsx', 'BatchMaterialEditor.jsx',
          'BatchOperationEditor.jsx', 'BatchSplitPanel.jsx', 'shared/ui/file-input.js', 'shared/session/write-basis.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchFiles.jsx',
          'SystemRestoreStatus.js', 'SystemMaintenanceAPI.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceConfig.jsx', 'shared/session/query.js'
        ];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        const ref = n => n.toString(16).padStart(48, '0');
        const w = vm.createContext({
          console, URL, URLSearchParams, AbortController, Set, Map, WeakMap, WeakSet, Error, TypeError, DOMException,
          Math, Number, String, Boolean, Array, Object, JSON, RegExp, Promise, Date, FormData: class {},
          setTimeout, clearTimeout, queueMicrotask,
          crypto: { getRandomValues: b => b.fill(7) },
          CustomEvent: class { constructor(t, o) { this.type = t; this.detail = o && o.detail; } },
          location: new URL('http://127.0.0.1:8080/workbench'),
          sessionStorage: memoryStorage(),
          localStorage: memoryStorage(),
          navigator: { locks: { request: (_k, _o, fn) => fn({}) } },
          document: { body: {}, activeElement: null, addEventListener() {}, removeEventListener() {} },
          addEventListener() {}, removeEventListener() {}, dispatchEvent() {},
          __wbStubs: {
            'shared/ui/icons.jsx': { WorkbenchIcon: () => null, SMIcon: () => null, Ico: () => null, TransferIcon: () => null },
            'WorkbenchReferences.jsx': { WorkbenchError: () => null, WorkbenchReference: () => null },
            'WorkbenchFormat.js': { hours: String, number: String, dateTime: String, resourceLabel: (code, label) => code && label ? code + ' · ' + label : (label || code || '未知') },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'owner', confirmLeave: async () => true },
            'WorkbenchHandlerMemory.js': { read: () => ({ value: '李四' }), write() {}, useHint: () => '' },
            'FieldContract.js': { quantity: String, fieldReadonly: () => false },
            'FieldControls.jsx': { Button: 'button' },
            'BatchControls.jsx': { BaseFields: () => null, display: String, rawDateEntry: () => null, rawDateEntries: () => null },
            'ResourceForms.jsx': { Feedback: () => null },
            'WorkbenchControls.jsx': { Pager: () => null },
            'RunAdoptionControls.jsx': { Button: 'button', Dialog: 'dialog' },
          },
        });
        w.window = w;

        let cursor = 0;
        const slots = [], effects = [];
        const sameDeps = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
        w.React = {
          Fragment: 'fragment',
          Children: { only: c => c, map: (c, fn) => Array.isArray(c) ? c.map(fn) : c ? [fn(c)] : [] },
          createContext: def => ({ _current: def, Provider: p => p.children }),
          useContext: ctx => ctx._current,
          createElement(type, props, ...children) {
            const flat = children.flat(Infinity);
            return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
          },
          cloneElement(el, props) { return { ...el, props: { ...(el.props || {}), ...props } }; },
          useId() { return ':id-' + (cursor++) + ':'; },
          useRef(v) { const i = cursor++; if (!slots[i]) slots[i] = { current: v }; return slots[i]; },
          useState(init) {
            const i = cursor++;
            if (!slots[i]) slots[i] = { value: typeof init === 'function' ? init() : init };
            const s = slots[i];
            return [s.value, next => { s.value = typeof next === 'function' ? next(s.value) : next; }];
          },
          useReducer(red, init) {
            const [v, set] = this.useState(init);
            return [v, act => set(old => red(old, act))];
          },
          useCallback(fn, deps) { return this.useMemo(() => fn, deps); },
          useMemo(fn, deps) {
            const i = cursor++;
            if (!slots[i] || !sameDeps(slots[i].deps, deps)) slots[i] = { deps, value: fn() };
            return slots[i].value;
          },
          useLayoutEffect() {},
          useEffect(fn, deps) {
            const i = cursor++;
            if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
              const prev = slots[i];
              slots[i] = { deps };
              effects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
            }
          },
        };
        w.ReactDOM = { createPortal: el => el };

        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });

        const ResourceControls = w.__wbRuntime.getModule('ResourceControls.jsx');
        const FieldEditorFields = w.__wbRuntime.getModule('FieldEditorFields.jsx').FieldEditorFields;
        const APSBatchContract = w.__wbRuntime.getModule('BatchContract.js');
        const APSBatchAPI = w.__wbRuntime.getModule('BatchAPI.js');
        const APSResourceSession = w.__wbRuntime.getModule('shared/session/command-session.js');
        const BatchOperationEditor = w.__wbRuntime.getModule('BatchOperationEditor.jsx').BatchOperationEditor;
        const SystemMaintenanceConfig = w.__wbRuntime.getModule('SystemMaintenanceConfig.jsx').SystemMaintenanceConfig;

        // #44: relationLabels stays internal to ResourceControls; Relation/Choice preserve original.relationships.group,
        // and FieldEditorFields forwards selectedResources[key] as selectedMeta + onChange(ref, meta).
        assert.equal('relationLabels' in ResourceControls, false, 'relationLabels must not be exported from ResourceControls');
        const groupEntity = {
          relationships: {
            group_ref: ref(10),
            group: { ref: ref(10), business_code: 'G-01', label: '加工中心组', status: 'inactive', fields: { category: 'machine' } },
          },
        };
        function hostRender(node) {
          if (!node || typeof node !== 'object') return node;
          if (Array.isArray(node)) return node.map(hostRender);
          if (typeof node.type === 'function') return hostRender(node.type(node.props || {}));
          const children = node.props && node.props.children !== undefined ? hostRender(node.props.children) : undefined;
          return { ...node, props: { ...(node.props || {}), children } };
        }
        function collectText(node) {
          if (node === null || node === undefined || typeof node === 'boolean') return '';
          if (typeof node !== 'object') return String(node);
          if (Array.isArray(node)) return node.map(collectText).join('');
          return collectText(node.props && node.props.children);
        }
        const relationTree = hostRender(w.React.createElement(ResourceControls.Relation, { entity: groupEntity, field: 'group_ref' }));
        assert.equal(collectText(relationTree), '加工中心组', 'ResourceControls.Relation renders original.relationships.group label');

        slots.length = 0;
        effects.length = 0;
        cursor = 0;
        const groupChoiceTree = hostRender(w.React.createElement(ResourceControls.Choice, {
          field: { key: 'group_ref', label: '设备组', kind: 'machine_group' },
          value: ref(10),
          original: groupEntity,
          onChange() {},
          disabled: false,
          error: null,
        }));
        const groupChoiceText = collectText(groupChoiceTree);
        assert(groupChoiceText.includes('G-01 · 加工中心组（停用 / 未确认）'),
          'ResourceControls.Choice preserves business_code/label/status from original.relationships.group: ' + groupChoiceText);

        const record = {
          completed_quantity: 5,
          actual_machine_ref: ref(1),
          actual_machine_label: 'M-01 数控车床',
          actual_operator_ref: ref(2),
          actual_operator_label: 'OP-01 王工',
        };
        const selectedResources = {
          actual_machine_ref: { ref: ref(1), business_code: 'M-01', label: '数控车床', status: null, fields: {} },
          actual_operator_ref: { ref: ref(2), business_code: 'OP-01', label: '王工', status: null, fields: {} },
        };
        const capturedChoices = [];
        const origChoice = ResourceControls.Choice;
        w.__wbRuntime.setStub('ResourceControls.jsx', {
          Choice: props => {
            capturedChoices.push(props);
            return hostRender(origChoice(props));
          },
        });
        const task = { source: 'internal', execution: { known_completed_quantity: 5, remaining_quantity: 5, target_quantity: 10, unknown_record_count: 0 } };
        const forwardedChanges = [];
        slots.length = 0;
        effects.length = 0;
        cursor = 0;
        const fieldTree = hostRender(w.React.createElement(FieldEditorFields, {
          task, record, action: 'correct',
          draft: { completed_quantity: '5', effective_processing_hours: '1', actual_start: '', actual_end: '', actual_machine_ref: ref(1), actual_operator_ref: ref(2), remark: '', reason: '纠偏', declared_operator: '王工' },
          selectedResources,
          suggestions: {}, disabled: false, first: { current: null },
          change: (key, value, meta) => forwardedChanges.push({ key, value, meta }),
          error: null,
        }));
        assert.equal(capturedChoices.length, 2);
        assert.equal(capturedChoices[0].original, undefined);
        assert.deepEqual(capturedChoices[0].selectedMeta, selectedResources.actual_machine_ref);
        assert.deepEqual(capturedChoices[1].selectedMeta, selectedResources.actual_operator_ref);
        const fieldText = collectText(fieldTree);
        assert(fieldText.includes('M-01 · 数控车床') && !fieldText.includes('M-01 · 数控车床（停用 / 未确认）'),
          'Choice consumes selectedMeta with status:null without false unavailable badge');
        const nextMeta = { ref: ref(3), business_code: 'M-03', label: '立式铣床', status: 'active', fields: {} };
        capturedChoices[0].onChange(ref(3), nextMeta);
        assert.deepEqual(forwardedChanges, [{ key: 'actual_machine_ref', value: ref(3), meta: nextMeta }]);
        w.__wbRuntime.setStub('ResourceControls.jsx', undefined);
        slots.length = 0;
        effects.length = 0;
        cursor = 0;

        // #49: BatchAPI + useCommand 确收后，BatchOperationEditor 不再自己通知宿主：宿主按回执做写后读结算，窗内只显示宿主交来的结算。
        let mockResponse = null;
        w.fetch = async () => ({
          ok: true,
          status: 200,
          headers: { get: () => 'application/json' },
          json: async () => mockResponse,
        });

        const batchApi = APSBatchAPI.APSBatchAPI;
        mockResponse = {
          ok: true, result: 'committed', receipt_ref: 'a'.repeat(32), replayed: false, warnings: [],
          data: { entity_ref: ref(50), operation_ref: ref(51) },
        };
        const cmdSlot = slots.length;
        function runBatchSession() {
          cursor = cmdSlot;
          const s = APSResourceSession.useCommand(batchApi);
          while (effects.length) effects.shift()();
          return s;
        }
        let session = runBatchSession();
        await session.submit('batch', 'operation_update', ref(50), { write_token: 'w'.repeat(32) }, { operation_ref: ref(51), fields: { setup_hours: 2 } });
        session = runBatchSession();
        assert.equal(session.phase, 'done');

        const opEditorSlot = slots.length;
        cursor = opEditorSlot;
        const opSource = { meta: {}, data: {
          ref: ref(50), write_context: { write_token: 'w'.repeat(32), capabilities: { 'batch.operation_update': true }, blocked_reasons: [] },
          operations: [{ ref: ref(51), sequence: 10, label: '车削', source: 'internal', external_group: null }],
        } };
        const hostSettlement = { loading: true, done: false, error: null, retry() {}, dismiss: () => false };
        const opTree = BatchOperationEditor({
          operationRef: ref(51),
          basis: w.__wbRuntime.getModule('shared/session/write-basis.js').useWriteBasis(session.ledger, opSource),
          command: session,
          settlement: hostSettlement,
          onClose() {},
        });
        while (effects.length) effects.shift()();
        const SavedResult = w.__wbRuntime.getModule('shared/ui/SavedResult.jsx').SavedResult;
        const savedIn = node => !node || typeof node !== 'object' ? null
          : Array.isArray(node) ? node.map(savedIn).find(Boolean) || null
          : node.type === SavedResult ? node : savedIn(node.props && node.props.children);
        assert.equal(savedIn(opTree).props.settlement, hostSettlement, '#49: 确收后的工序窗显示宿主交来的写后读结算');
        session.reset();

        // #5: SystemMaintenanceConfig keeps dirty=true even when active=false while on config tab.
        {
          let lastGuard = null;
          w.__wbRuntime.setStub('WorkbenchGuards.js', {
            useDirtyGuard: spec => { lastGuard = spec; return 'owner'; },
            confirmLeave: async () => true,
          });
          // 配置读取走真实的 useQuery、SystemMaintenanceAPI 与 transport，只替换网络应答。
          mockResponse = envelope({
            section: { state: 'available', message: '正常', error: null },
            write_context: { write_token: 't'.repeat(32) },
            write_blocked_reasons: [],
            defaulted_fields: [],
            values: {
              auto_backup_enabled: true,
              auto_backup_interval_minutes: 60,
              auto_backup_cleanup_enabled: true,
              auto_backup_keep_days: 7,
              auto_backup_cleanup_interval_minutes: 120,
              auto_log_cleanup_enabled: true,
              auto_log_cleanup_keep_days: 14,
              auto_log_cleanup_interval_minutes: 180,
            },
          });
          const cfgSlot = slots.length;
          const cfgLedger = w.__wbRuntime.getModule('shared/session/write-basis.js').createBasisLedger();
          function renderCfg(active, locked = false) {
            cursor = cfgSlot;
            const tree = hostRender(w.React.createElement(SystemMaintenanceConfig, {
              revision: 1,
              active,
              tab: 'config',
              command: { locked, maintenanceRequired: false, configRefreshing: false, ledger: cfgLedger, isConfigBusy: () => false, execute: async () => true, clearConfigRejection() {} },
            }));
            while (effects.length) effects.shift()();
            return tree;
          }
          renderCfg(true);
          await new Promise(resolve => setImmediate(resolve));
          renderCfg(true);
          let tree = renderCfg(true);
          assert.equal(lastGuard.dirty, false);
          function findInput(node) {
            if (!node || typeof node !== 'object') return null;
            if (Array.isArray(node)) {
              for (const child of node) { const found = findInput(child); if (found) return found; }
              return null;
            }
            if (node.type === 'input' && node.props && node.props.type === 'number') return node;
            return node.props ? findInput(node.props.children) : null;
          }
          const numInput = findInput(tree);
          assert.ok(numInput, 'SystemMaintenanceConfig number input should be rendered');
          numInput.props.onChange({ target: { value: '90' } });
          renderCfg(true, true);
          assert.equal(lastGuard.dirty, true);
          renderCfg(false, true);
          assert.equal(lastGuard.dirty, true, 'SystemMaintenanceConfig must preserve dirty=true when active=false');
        }

        // Compiler contract: re-export validation and transitive domain dependencies across shared modules.
        assert.throws(
          () => compile({ sources: [{ path: 'BatchContract.js', code: "export { nonExistent } from './resource-contract.js';" }] }),
          /No matching export in "resource-contract\.js" for import "nonExistent"/,
          'Re-export of non-existent symbol must fail with No matching export'
        );
        {
          const isolatedCode = compile({
            sources: [{ path: 'resource-api.js', code: fs.readFileSync(path.join(appDir, 'resource-api.js'), 'utf8') }],
            check_combined: false,
          }).outputs[0].code;
          const isoCtx = vm.createContext({
            console, Set, Map, WeakMap, WeakSet, Object, Array, String, Number, Boolean, Promise, Error, TypeError,
            AbortController, DOMException,
            React: {
              useRef: v => ({ current: v }),
              useState: v => [typeof v === 'function' ? v() : v, () => {}],
              useEffect() {},
              useLayoutEffect() {},
              useCallback: fn => fn,
              useMemo: fn => fn(),
            },
          });
          isoCtx.window = isoCtx;
          vm.runInContext(isolatedCode, isoCtx, { filename: 'resource-api.js' });
          const countsRes = isoCtx.__wbRuntime.getModule('resource-api.js').useCounts(0);
          assert.ok(countsRes && 'machine' in countsRes && 'summary' in countsRes,
            'useCounts() in isolated context resolves transitive C.nodes from resource-contract.js without preloading window.APSResourceContract');

          // Circular dependency: hoisted export function is callable and returns 7 during child evaluation, while uninitialized export default / const is undefined and dereferencing throws TypeError.
          const cycleHoisted = compile({
            sources: [
              {
                path: 'BatchContract.js',
                code: "import BatchAPI from './BatchAPI.js'; export function f() { return 7; } export const x = 1; export default { f, x, childVal: BatchAPI.val };",
              },
              {
                path: 'BatchAPI.js',
                code: "import BatchContract, { f, x } from './BatchContract.js'; const val = f(); export default { val, xDuringEval: x, defaultDuringEval: BatchContract };",
              },
            ],
            check_combined: false,
          });
          const hoistedCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          hoistedCtx.window = hoistedCtx;
          vm.runInContext(cycleHoisted.outputs[0].code, hoistedCtx, { filename: 'BatchContract.js' });
          assert.equal(hoistedCtx.__wbRuntime.getModule('BatchAPI.js').val, 7, 'Child module top-level call to parent hoisted export function must return 7');
          assert.equal(hoistedCtx.__wbRuntime.getModule('BatchAPI.js').xDuringEval, undefined, 'Parent export const must still be undefined during child evaluation');
          assert.equal(hoistedCtx.__wbRuntime.getModule('BatchAPI.js').defaultDuringEval, undefined, 'Parent export default must still be undefined during child evaluation');
          assert.equal(hoistedCtx.__wbRuntime.getModule('BatchContract.js').childVal, 7, 'Parent receives child export computed from hoisted function');

          const cycleDerefDefault = compile({
            sources: [
              {
                path: 'BatchContract.js',
                code: "import './BatchAPI.js'; export function f() { return 7; } export default { create() { return f(); } };",
              },
              {
                path: 'BatchAPI.js',
                code: "import BatchContract, { f } from './BatchContract.js'; const ok = f(); const D = BatchContract; D.create(); export default { ok };",
              },
            ],
            check_combined: false,
          });
          const cycleCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          cycleCtx.window = cycleCtx;
          assert.throws(
            () => vm.runInContext(cycleDerefDefault.outputs[0].code, cycleCtx, { filename: 'BatchContract.js' }),
            err => err.name === 'TypeError' && /Cannot read properties of undefined/.test(err.message),
            'Top-level dereference of parent export default in circular child module must throw TypeError'
          );

          const cycleSelfOut = compile({
            sources: [{
              path: 'BatchAPI.js',
              code: "import BatchAPI, { f as selfF } from './BatchAPI.js'; export function f() { return 7; } assert.equal(selfF(), 7); const D = BatchAPI; D.create(); export default {};",
            }],
            check_combined: false,
          }).outputs[0].code;
          const selfCtx = vm.createContext({ console, assert, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          selfCtx.window = selfCtx;
          assert.throws(
            () => vm.runInContext(cycleSelfOut, selfCtx, { filename: 'BatchAPI.js' }),
            err => err.name === 'TypeError' && /Cannot read properties of undefined/.test(err.message),
            'Top-level dereference of an evaluating circular module must throw TypeError instead of returning a lazy proxy'
          );

          // Shared module singleton across multiple entries in the same vm.Context sandbox.
          const sharedThemeEntries = compile({
            sources: [
              {
                path: 'a.js',
                code: "import { subscribe as subscribeTheme } from './shared/runtime/theme.js'; export default { listen: subscribeTheme };",
              },
              {
                path: 'b.js',
                code: "import { set as setTheme } from './shared/runtime/theme.js'; export default { update: setTheme };",
              },
            ],
            check_combined: false,
          });
          const themeObserved = [];
          const themeCtx = vm.createContext({
            console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError,
            localStorage: memoryStorage(),
            document: {
              cookie: '',
              documentElement: { setAttribute() {} },
            },
            addEventListener() {},
            removeEventListener() {},
          });
          themeCtx.window = themeCtx;
          for (const out of sharedThemeEntries.outputs) {
            vm.runInContext(out.code, themeCtx, { filename: out.path });
          }
          const unsubTheme = themeCtx.__wbRuntime.getModule('a.js').listen(ev => themeObserved.push(ev));
          themeCtx.__wbRuntime.getModule('b.js').update('dark');
          unsubTheme();
          assert.equal(
            JSON.stringify(themeObserved),
            JSON.stringify([{ theme: 'dark', error: '' }]),
            'Two entries importing ./shared/runtime/theme.js must share a single theme runtime instance'
          );

          // Default import from a module without export default fails at compile time.
          assert.throws(
            () => compile({
              sources: [
                { path: 'a.js', code: "import b from './b.js'; export const value = b;" },
                { path: 'b.js', code: "export const present = 7;" },
              ],
            }),
            /No matching export in "b\.js" for import "default"/,
            'Default import of module without export default must fail with No matching export for default'
          );

          // Production bundle and test compiler reject remote/bare imports and dynamic import().
          const tmpAppDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-offline-guard-'));
          try {
            fs.mkdirSync(path.join(tmpAppDir, 'shell'), { recursive: true });
            fs.writeFileSync(path.join(tmpAppDir, 'theme.js'), 'import "https://example.invalid/x.js";\n', 'utf8');
            fs.writeFileSync(path.join(tmpAppDir, 'shell/main.jsx'), 'export default {};\n', 'utf8');
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Unsupported bare or remote import specifier in offline build: https:\/\/example\.invalid\/x\.js/,
              'bundleProduction must reject static remote import specifiers'
            );

            fs.writeFileSync(path.join(tmpAppDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
            fs.writeFileSync(path.join(tmpAppDir, 'shell/main.jsx'), 'export const load = () => import("https://example.invalid/x.js");\n', 'utf8');
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: shell\/main\.jsx/,
              'bundleProduction must reject dynamic import() expressions'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              "export const note = 'x//y'; export const load = () => import('https://example.invalid/x.js');\n",
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: shell\/main\.jsx/,
              'bundleProduction must reject dynamic import() after a string literal containing //'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              "export const load = () => `${import('https://example.invalid/x.js')}`;\n",
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: shell\/main\.jsx/,
              'bundleProduction must reject dynamic import() inside template literal ${...}'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              "if (1) /'/; export const load = () => import('https://example.invalid/x.js');\n",
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: shell\/main\.jsx/,
              'bundleProduction must reject dynamic import() after condition regex literal'
            );

            for (const blockSnippet of [
              "if (1) {} /'/; export const load = () => import('https://example.invalid/x.js');\n",
              "try {} finally {} /'/; export const load = () => import('https://example.invalid/x.js');\n",
            ]) {
              fs.writeFileSync(path.join(tmpAppDir, 'shell/main.jsx'), blockSnippet, 'utf8');
              assert.throws(
                () => bundleProduction({ appDir: tmpAppDir }),
                /Dynamic import\(\) is forbidden in offline workbench build: shell\/main\.jsx/,
                'bundleProduction must reject dynamic import() after block-closed regex literal'
              );
            }

            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              'const fakeImport = "import \'./ghost.js\'";\nexport default { fakeImport };\n',
              'utf8'
            );
            const okBundle = bundleProduction({ appDir: tmpAppDir });
            assert.equal(okBundle.outputs.length, 2, 'bundleProduction must not treat string literal import as missing module');

            fs.writeFileSync(path.join(tmpAppDir, 'shell/export-probe.js'), 'export const obj = { ok: 1, missing: 2 };\n', 'utf8');
            fs.writeFileSync(path.join(tmpAppDir, 'shell/main.jsx'), "import { missing } from './export-probe.js';\nexport default { missing };\n", 'utf8');
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /No matching export/,
              'bundleProduction must reject importing object property name as top-level export'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/sub.js'),
              'export const x = 1;\nexport const y = () => import("https://example.invalid/x.js");\n',
              'utf8'
            );
            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              'import {\n  x,\n  y\n} from "./sub.js";\nexport default { x, y };\n',
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: shell\/sub\.js/,
              'bundleProduction must traverse multiline import statements and reject downstream dynamic import()'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'b.js'),
              'export const x = () => import("https://example.invalid/x.js");\nexport { x as "run-dyn" };\n',
              'utf8'
            );
            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              'import { "run-dyn" as go } from "../b.js";\nexport default { go };\n',
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: b\.js/,
              'bundleProduction must traverse string-named imports and reject downstream dynamic import()'
            );

            fs.writeFileSync(
              path.join(tmpAppDir, 'b.js'),
              'const val = () => import("https://example.invalid/x.js");\nexport { val as "x;y" };\n',
              'utf8'
            );
            fs.writeFileSync(
              path.join(tmpAppDir, 'shell/main.jsx'),
              'import { "x;y" as go } from "../b.js";\nglobalThis.probe = go;\n',
              'utf8'
            );
            assert.throws(
              () => bundleProduction({ appDir: tmpAppDir }),
              /Dynamic import\(\) is forbidden in offline workbench build: b\.js/,
              'bundleProduction must traverse string-named imports containing semicolons and reject downstream dynamic import()'
            );
          } finally {
            fs.rmSync(tmpAppDir, { recursive: true, force: true });
          }

          assert.throws(
            () => compile({
              sources: [{ path: 'BatchContract.js', code: 'export const load = () => import("https://example.invalid/x.js");' }],
            }),
            /Dynamic import\(\) is forbidden in offline workbench build/,
            'Test compiler must also reject dynamic import() expressions'
          );

          assert.throws(
            () => compile({
              sources: [{ path: 'BatchContract.js', code: "export const note = 'x//y'; export const load = () => import('https://example.invalid/x.js');" }],
            }),
            /Dynamic import\(\) is forbidden in offline workbench build/,
            'Test compiler must reject dynamic import() after a string literal containing //'
          );

          assert.throws(
            () => compile({
              sources: [{ path: 'BatchContract.js', code: "export const load = () => `${import('https://example.invalid/x.js')}`;" }],
            }),
            /Dynamic import\(\) is forbidden in offline workbench build/,
            'Test compiler must reject dynamic import() inside template literal ${...}'
          );

          assert.throws(
            () => compile({
              sources: [{ path: 'BatchContract.js', code: "if (1) /'/; export const load = () => import('https://example.invalid/x.js');" }],
            }),
            /Dynamic import\(\) is forbidden in offline workbench build/,
            'Test compiler must reject dynamic import() after condition regex literal'
          );

          for (const blockSnippet of [
            "if (1) {} /'/; export const load = () => import('https://example.invalid/x.js');",
            "try {} finally {} /'/; export const load = () => import('https://example.invalid/x.js');",
          ]) {
            assert.throws(
              () => compile({
                sources: [{ path: 'BatchContract.js', code: blockSnippet }],
              }),
              /Dynamic import\(\) is forbidden in offline workbench build/,
              'Test compiler must reject dynamic import() after block-closed regex literal'
            );
          }

          for (const csvOrder of [
            [
              { path: 'csv-consumer.js', code: "import { csvCell } from './shared/csv.js'; export default { run: () => csvCell('v') };" },
              { path: 'shared/csv.js', code: "export function csvCell(v) { return 'overridden:' + v; } export default { csvCell };" },
            ],
            [
              { path: 'shared/csv.js', code: "export function csvCell(v) { return 'overridden:' + v; } export default { csvCell };" },
              { path: 'csv-consumer.js', code: "import { csvCell } from './shared/csv.js'; export default { run: () => csvCell('v') };" },
            ],
          ]) {
            const csvCompiled = compile({ sources: csvOrder, check_combined: false });
            const csvCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            csvCtx.window = csvCtx;
            for (const out of csvCompiled.outputs) {
              vm.runInContext(out.code, csvCtx, { filename: out.path });
            }
            assert.equal(
              csvCtx.__wbRuntime.getModule('csv-consumer.js').run(),
              'overridden:v',
              'Shared module sourceOverrides must be consumed regardless of source order'
            );
          }

          for (const namedOrder of [
            [
              { path: 'b.js', code: 'export const x = 1; export default { x: 2 };' },
              { path: 'a.js', code: "import { x } from './b.js'; export default { x };" },
            ],
            [
              { path: 'a.js', code: "import { x } from './b.js'; export default { x };" },
              { path: 'b.js', code: 'export const x = 1; export default { x: 2 };' },
            ],
          ]) {
            const namedCompiled = compile({ sources: namedOrder, check_combined: false });
            const namedCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            namedCtx.window = namedCtx;
            for (const out of namedCompiled.outputs) {
              vm.runInContext(out.code, namedCtx, { filename: out.path });
            }
            assert.equal(
              namedCtx.__wbRuntime.getModule('a.js').x,
              1,
              'Named import must resolve direct named export (1) instead of default property (2)'
            );
          }

          assert.throws(
            () => compile({
              sources: [
                { path: 'export-probe.js', code: 'export const obj = { ok: 1, missing: 2 };' },
                { path: 'consumer.js', code: "import { missing } from './export-probe.js'; export default { missing };" },
              ],
            }),
            /No matching export in "export-probe\.js" for import "missing"/,
            'Test compiler must not treat object literal property names inside export const as top-level exports'
          );

          assert.throws(
            () => compile({
              sources: [
                { path: 'string-export-probe.js', code: 'export const ok = 1; const fake = "export { missing }";' },
                { path: 'consumer.js', code: "import { missing } from './string-export-probe.js'; export default { missing };" },
              ],
            }),
            /No matching export in "string-export-probe\.js" for import "missing"/,
            'Test compiler must not treat string literal "export { missing }" as a real module export'
          );

          const fakeImportCompiled = compile({
            sources: [{ path: 'BatchContract.js', code: 'const fake = "import \'./ghost.js\'"; export default { fake };' }],
            check_combined: false,
          });
          assert.equal(fakeImportCompiled.outputs.length, 1, 'Test compiler must not treat string literal "import \'./ghost.js\'" as a real import');

          const multilineCompiled = compile({
            sources: [
              { path: 'b.js', code: 'export const x = 1;\nexport const y = 2;\n' },
              { path: 'a.js', code: "import {\n  x,\n  y\n} from './b.js';\nexport default { sum: x + y };\n" },
            ],
            check_combined: false,
          });
          const multilineCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          multilineCtx.window = multilineCtx;
          for (const out of multilineCompiled.outputs) {
            vm.runInContext(out.code, multilineCtx, { filename: out.path });
          }
          assert.equal(multilineCtx.__wbRuntime.getModule('a.js').sum, 3, 'Multiline named import must resolve all imported bindings');

          assert.throws(
            () => compile({
              sources: [
                { path: 'b.js', code: 'export const x = 1;\n' },
                { path: 'a.js', code: "import {\n  x,\n  missing\n} from './b.js';\nexport default { x, missing };\n" },
              ],
            }),
            /No matching export in "b\.js" for import "missing"/,
            'Multiline named import of non-existent export must fail at compile time'
          );

          for (const sharedNamedOrder of [
            [
              { path: 'shared/runtime/theme.js', code: 'export const x = 1; export default { x: 2 };' },
              { path: 'theme-consumer.js', code: "import { x } from './shared/runtime/theme.js'; export default { x };" },
            ],
            [
              { path: 'theme-consumer.js', code: "import { x } from './shared/runtime/theme.js'; export default { x };" },
              { path: 'shared/runtime/theme.js', code: 'export const x = 1; export default { x: 2 };' },
            ],
          ]) {
            const sharedNamedCompiled = compile({ sources: sharedNamedOrder, check_combined: false });
            const sharedNamedCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            sharedNamedCtx.window = sharedNamedCtx;
            for (const out of sharedNamedCompiled.outputs) {
              vm.runInContext(out.code, sharedNamedCtx, { filename: out.path });
            }
            assert.equal(
              sharedNamedCtx.__wbRuntime.getModule('theme-consumer.js').x,
              1,
              'Shared module named import must resolve direct named export (1) instead of default property (2)'
            );
          }

          for (const primDefaultOrder of [
            [
              { path: 'b.js', code: "export const length = 7; export default 'foo';" },
              { path: 'a.js', code: "import { length } from './b.js'; export default { length };" },
            ],
            [
              { path: 'a.js', code: "import { length } from './b.js'; export default { length };" },
              { path: 'b.js', code: "export const length = 7; export default 'foo';" },
            ],
          ]) {
            const primCompiled = compile({ sources: primDefaultOrder, check_combined: false });
            const primCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            primCtx.window = primCtx;
            for (const out of primCompiled.outputs) {
              vm.runInContext(out.code, primCtx, { filename: out.path });
            }
            assert.equal(
              primCtx.__wbRuntime.getModule('a.js').length,
              7,
              'Named import { length } must resolve exported length (7) without boxing primitive string default'
            );
          }

          const strNamedCompiled = compile({
            sources: [
              { path: 'b.js', code: 'const val = 7; export { val as "x-y" };' },
              { path: 'a.js', code: 'import { "x-y" as x } from "./b.js"; export default { x };' },
            ],
            check_combined: false,
          });
          const strNamedCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          strNamedCtx.window = strNamedCtx;
          for (const out of strNamedCompiled.outputs) {
            vm.runInContext(out.code, strNamedCtx, { filename: out.path });
          }
          assert.equal(strNamedCtx.__wbRuntime.getModule('a.js').x, 7, 'String-named export and import must resolve to 7');

          for (const fnDefaultOrder of [
            [
              { path: 'b.js', code: 'export const length = 7; export default function f(a, b) { return a + b; }' },
              { path: 'a.js', code: "import { length } from './b.js'; export default { length };" },
            ],
            [
              { path: 'a.js', code: "import { length } from './b.js'; export default { length };" },
              { path: 'b.js', code: 'export const length = 7; export default function f(a, b) { return a + b; }' },
            ],
          ]) {
            const fnCompiled = compile({ sources: fnDefaultOrder, check_combined: false });
            const fnCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            fnCtx.window = fnCtx;
            for (const out of fnCompiled.outputs) {
              vm.runInContext(out.code, fnCtx, { filename: out.path });
            }
            assert.equal(
              fnCtx.__wbRuntime.getModule('a.js').length,
              7,
              'Named import { length } must resolve exported length (7) instead of function default.length (2)'
            );
          }

          for (const sharedFnDefaultOrder of [
            [
              { path: 'shared/runtime/theme.js', code: 'export const length = 7; export default function f(a, b) { return a + b; }' },
              { path: 'theme-consumer.js', code: "import { length } from './shared/runtime/theme.js'; export default { length };" },
            ],
            [
              { path: 'theme-consumer.js', code: "import { length } from './shared/runtime/theme.js'; export default { length };" },
              { path: 'shared/runtime/theme.js', code: 'export const length = 7; export default function f(a, b) { return a + b; }' },
            ],
          ]) {
            const sharedFnCompiled = compile({ sources: sharedFnDefaultOrder, check_combined: false });
            const sharedFnCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
            sharedFnCtx.window = sharedFnCtx;
            for (const out of sharedFnCompiled.outputs) {
              vm.runInContext(out.code, sharedFnCtx, { filename: out.path });
            }
            assert.equal(
              sharedFnCtx.__wbRuntime.getModule('theme-consumer.js').length,
              7,
              'Shared module named import { length } must resolve exported length (7) instead of function default.length (2)'
            );
          }

          assert.throws(
            () => compile({
              sources: [
                { path: 'a.js', code: 'export const x = 1;' },
                { path: 'b.js', code: 'export const x = 2;' },
                { path: 'c.js', code: "export * from './a.js'; export * from './b.js';" },
                { path: 'd.js', code: "import { x } from './c.js'; export default { x };" },
              ],
            }),
            /No matching export in "c\.js" for import "x"|Ambiguous import/,
            'Ambiguous export * of same symbol from multiple modules must be rejected at compile time'
          );

          // String-named exports/imports with comma, "as", semicolon, brace, and empty string in both sandbox and production.
          for (const specialName of ['x,y', 'x as y', '', 'x;y', 'x}y']) {
            const specialSources = [
              { path: 'b.js', code: `const val = 7; export { val as ${JSON.stringify(specialName)} };` },
              { path: 'a.js', code: `import { ${JSON.stringify(specialName)} as x } from './b.js'; export default { x };` },
            ];
            for (const ordered of [specialSources, [...specialSources].reverse()]) {
              const specialCompiled = compile({ sources: ordered, check_combined: false });
              const specialCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
              specialCtx.window = specialCtx;
              for (const out of specialCompiled.outputs) {
                vm.runInContext(out.code, specialCtx, { filename: out.path });
              }
              assert.equal(specialCtx.__wbRuntime.getModule('a.js').x, 7, `Sandbox string export name ${JSON.stringify(specialName)} must resolve to 7`);
            }
            const specDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-spec-name-'));
            try {
              fs.mkdirSync(path.join(specDir, 'shell'), { recursive: true });
              fs.writeFileSync(path.join(specDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
              fs.writeFileSync(path.join(specDir, 'b.js'), specialSources[0].code, 'utf8');
              fs.writeFileSync(
                path.join(specDir, 'shell/main.jsx'),
                `import { ${JSON.stringify(specialName)} as x } from '../b.js'; globalThis.probe = x;\n`,
                'utf8'
              );
              const prodOuts = bundleProduction({ appDir: specDir }).outputs;
              const prodCtx = vm.createContext({});
              for (const out of prodOuts) vm.runInContext(out.code, prodCtx);
              assert.equal(prodCtx.probe, 7, `Production string export name ${JSON.stringify(specialName)} must resolve to 7`);
            } finally {
              fs.rmSync(specDir, { recursive: true, force: true });
            }
          }

          // Diamond export * forwarding the same source binding succeeds in both sandbox and production.
          const diamondSources = [
            { path: 'base.js', code: 'export const x = 7;' },
            { path: 'left.js', code: 'export * from "./base.js";' },
            { path: 'right.js', code: 'export * from "./base.js";' },
            { path: 'middle.js', code: 'export * from "./left.js"; export * from "./right.js";' },
            { path: 'consumer.js', code: 'import { x } from "./middle.js"; export default { x };' },
          ];
          const diamondCompiled = compile({ sources: diamondSources, check_combined: false });
          const diamondCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          diamondCtx.window = diamondCtx;
          for (const out of diamondCompiled.outputs) {
            vm.runInContext(out.code, diamondCtx, { filename: out.path });
          }
          assert.equal(diamondCtx.__wbRuntime.getModule('consumer.js').x, 7, 'Same-origin diamond export * must resolve to 7 in sandbox');
          {
            const diamondDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-diamond-'));
            try {
              fs.mkdirSync(path.join(diamondDir, 'shell'), { recursive: true });
              fs.writeFileSync(path.join(diamondDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
              for (const s of diamondSources.slice(0, 4)) {
                fs.writeFileSync(path.join(diamondDir, s.path), s.code, 'utf8');
              }
              fs.writeFileSync(path.join(diamondDir, 'shell/main.jsx'), 'import { x } from "../middle.js"; globalThis.probe = x;\n', 'utf8');
              const prodOuts = bundleProduction({ appDir: diamondDir }).outputs;
              const prodCtx = vm.createContext({});
              for (const out of prodOuts) vm.runInContext(out.code, prodCtx);
              assert.equal(prodCtx.probe, 7, 'Same-origin diamond export * must resolve to 7 in production');
            } finally {
              fs.rmSync(diamondDir, { recursive: true, force: true });
            }
          }

          // Inherited prototype properties (call, toString) of default export do not shadow named exports in either loading order.
          for (const [key, defExpr] of [['call', 'function f() {}'], ['toString', '{}']]) {
            const inhSources = [
              { path: 'inherited.js', code: `export const ${key} = 7; export default ${defExpr};` },
              { path: 'inheritedconsumer.js', code: `import { ${key} } from './inherited.js'; export default { value: ${key} };` },
            ];
            for (const ordered of [inhSources, [...inhSources].reverse()]) {
              const inhCompiled = compile({ sources: ordered, check_combined: false });
              const inhCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
              inhCtx.window = inhCtx;
              for (const out of inhCompiled.outputs) {
                vm.runInContext(out.code, inhCtx, { filename: out.path });
              }
              assert.equal(
                inhCtx.__wbRuntime.getModule('inheritedconsumer.js').value,
                7,
                `Named export ${key} must not be shadowed by inherited default property`
              );
            }
          }

          // Default export with throwing getter is not invoked during module initialization.
          const getterCompiled = compile({
            sources: [{
              path: 'getter-probe.js',
              code: 'globalThis.count = 0; const o = {}; Object.defineProperty(o, "x", { get() { globalThis.count++; throw new Error("getter-bug"); } }); export default o;',
            }],
            check_combined: false,
          });
          const getterCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
          getterCtx.window = getterCtx;
          for (const out of getterCompiled.outputs) {
            vm.runInContext(out.code, getterCtx, { filename: out.path });
          }
          assert.equal(getterCtx.count, 0, 'Throwing accessor on default export must be called 0 times during module initialization');

          // Codex R13-1: Unicode named export (export const café = 7) resolves to 7 in both VM sandbox and bundleProduction.
          {
            const unicodeSources = [
              { path: 'unicode-dep.js', code: 'export const café = 7;' },
              { path: 'unicode-consumer.js', code: "import { café } from './unicode-dep.js'; export default { café };" },
            ];
            for (const ordered of [unicodeSources, [...unicodeSources].reverse()]) {
              const unicodeCompiled = compile({ sources: ordered, check_combined: false });
              const unicodeCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
              unicodeCtx.window = unicodeCtx;
              for (const out of unicodeCompiled.outputs) {
                vm.runInContext(out.code, unicodeCtx, { filename: out.path });
              }
              assert.equal(unicodeCtx.__wbRuntime.getModule('unicode-consumer.js').café, 7, 'Unicode named export café must resolve to 7 in VM sandbox');
            }
            const unicodeDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-unicode-'));
            try {
              fs.mkdirSync(path.join(unicodeDir, 'shell'), { recursive: true });
              fs.writeFileSync(path.join(unicodeDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
              fs.writeFileSync(path.join(unicodeDir, 'unicode-dep.js'), 'export const café = 7;\n', 'utf8');
              fs.writeFileSync(path.join(unicodeDir, 'shell/main.jsx'), 'import { café } from "../unicode-dep.js"; globalThis.probe = café;\n', 'utf8');
              const prodOuts = bundleProduction({ appDir: unicodeDir }).outputs;
              const prodCtx = vm.createContext({});
              for (const out of prodOuts) vm.runInContext(out.code, prodCtx);
              assert.equal(prodCtx.probe, 7, 'Unicode named export café must resolve to 7 in bundleProduction');
            } finally {
              fs.rmSync(unicodeDir, { recursive: true, force: true });
            }
          }

          // Codex R13-2: Foo.js with `export const Foo = 1; export default 2;` default import resolves to 2 in both VM and bundleProduction, and window.Foo === undefined.
          {
            const fooSources = [
              { path: 'Foo.js', code: 'export const Foo = 1; export default 2;' },
              { path: 'foo-consumer.js', code: "import FooDefault, { Foo as FooNamed } from './Foo.js'; export const defVal = FooDefault; export const namedVal = FooNamed;" },
            ];
            for (const ordered of [fooSources, [...fooSources].reverse()]) {
              const fooCompiled = compile({ sources: ordered, check_combined: false });
              const fooCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
              fooCtx.window = fooCtx;
              for (const out of fooCompiled.outputs) {
                vm.runInContext(out.code, fooCtx, { filename: out.path });
              }
              const fooConsumer = fooCtx.__wbRuntime.getModule('foo-consumer.js');
              assert.equal(fooConsumer.defVal, 2, 'Default import from Foo.js must resolve to 2 in VM sandbox');
              assert.equal(fooConsumer.namedVal, 1, 'Named import Foo from Foo.js must resolve to 1 in VM sandbox');
              assert.equal(fooCtx.window.Foo, undefined, 'Foo.js must not leak window.Foo in VM sandbox');
            }
            const fooDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-foo-'));
            try {
              fs.mkdirSync(path.join(fooDir, 'shell'), { recursive: true });
              fs.writeFileSync(path.join(fooDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
              fs.writeFileSync(path.join(fooDir, 'Foo.js'), 'export const Foo = 1; export default 2;\n', 'utf8');
              fs.writeFileSync(path.join(fooDir, 'shell/main.jsx'), 'import FooDefault from "../Foo.js"; globalThis.probe = FooDefault;\n', 'utf8');
              const prodOuts = bundleProduction({ appDir: fooDir }).outputs;
              const prodCtx = vm.createContext({ window: {} });
              for (const out of prodOuts) vm.runInContext(out.code, prodCtx);
              assert.equal(prodCtx.probe, 2, 'Default import from Foo.js must resolve to 2 in bundleProduction');
              assert.equal(prodCtx.window.Foo, undefined, 'Foo.js must not leak window.Foo in bundleProduction');
            } finally {
              fs.rmSync(fooDir, { recursive: true, force: true });
            }
          }

          // Codex R13-3: Exporting and importing "__esModule" resolves to 7 in both VM sandbox and bundleProduction.
          {
            const esmSources = [
              { path: 'esm-flag.js', code: 'const x = 7; export { x as "__esModule" };' },
              { path: 'esm-consumer.js', code: 'import { "__esModule" as flag } from "./esm-flag.js"; export const value = flag;' },
            ];
            for (const ordered of [esmSources, [...esmSources].reverse()]) {
              const esmCompiled = compile({ sources: ordered, check_combined: false });
              const esmCtx = vm.createContext({ console, Object, Array, Set, Map, WeakMap, WeakSet, Error, TypeError });
              esmCtx.window = esmCtx;
              for (const out of esmCompiled.outputs) {
                vm.runInContext(out.code, esmCtx, { filename: out.path });
              }
              assert.equal(esmCtx.__wbRuntime.getModule('esm-consumer.js').value, 7, 'Importing "__esModule" must resolve to 7 in VM sandbox');
            }
            const esmDir = fs.mkdtempSync(path.join(os.tmpdir(), 'wb-esm-flag-'));
            try {
              fs.mkdirSync(path.join(esmDir, 'shell'), { recursive: true });
              fs.writeFileSync(path.join(esmDir, 'theme.js'), 'export const theme = "light";\n', 'utf8');
              fs.writeFileSync(path.join(esmDir, 'esm-flag.js'), 'const x = 7; export { x as "__esModule" };\n', 'utf8');
              fs.writeFileSync(path.join(esmDir, 'shell/main.jsx'), 'import { "__esModule" as flag } from "../esm-flag.js"; globalThis.probe = flag;\n', 'utf8');
              const prodOuts = bundleProduction({ appDir: esmDir }).outputs;
              const prodCtx = vm.createContext({});
              for (const out of prodOuts) vm.runInContext(out.code, prodCtx);
              assert.equal(prodCtx.probe, 7, 'Importing "__esModule" must resolve to 7 in bundleProduction');
            } finally {
              fs.rmSync(esmDir, { recursive: true, force: true });
            }
          }

          assert.throws(
            () => compile({ sources: [{ path: 'shell/../../outside.js', code: 'export const x = 1;' }] }),
            /Missing module in frontend\/workbench\/app/,
            'compile must reject relative .. escape out of frontend/workbench/app'
          );
          assert.throws(
            () => compile({ sources: [{ path: 'frontend/workbench/app/../../../outside.js', code: 'export const x = 1;' }] }),
            /Missing module in frontend\/workbench\/app/,
            'compile must reject prefixed relative .. escape out of frontend/workbench/app'
          );
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_build_strict_module_style_asset_and_retired_cleanup_contracts(tmp_path, monkeypatch):
    import importlib
    import shutil
    import sys

    import pytest

    for mod_name in (
        "scripts.workbench.asset_sources",
        "scripts.workbench.entry_bundle",
        "scripts.workbench.build",
    ):
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    build_mod = importlib.import_module("scripts.workbench.build")
    project_root, output_dir = tmp_path / "repo", tmp_path / "static_workbench"
    app_dir = project_root / "frontend/workbench/app"
    shutil.copytree(ROOT / "frontend/workbench/vendor", project_root / "frontend/workbench/vendor")
    for sub in ("shell", "styles", "assets"):
        (app_dir / sub).mkdir(parents=True)
    for rel, content in (
        ("theme.js", 'export const theme = "light";\n'),
        ("shared.js", "export const value = 7;\n"),
        ("shell/main.jsx", 'import { value } from "../shared.js"; globalThis.ready = value;\n'),
        ("styles/index.css", '@import "./tokens.css";\n@import "./typography.css";\n'),
        ("styles/tokens.css", ":root { --ink: #111; }\n"),
        ("styles/typography.css", '@font-face { font-family: "Test"; src: url("../assets/MicrosoftYaHei-Regular.ttf"); }\n'),
        ("assets/lucide-LICENSE", "ISC\n"),
    ):
        (app_dir / rel).write_text(content, encoding="utf-8")
    (app_dir / "assets/MicrosoftYaHei-Regular.ttf").write_bytes(b"TTF")

    for orphan_rel in ("orphan.js", "shell/orphan.jsx"):
        orphan = app_dir / orphan_rel
        orphan.write_text("export const unused = 1;\n", encoding="utf-8")
        with pytest.raises(ValueError, match=r"JS module graph out of sync; missing=; unlisted=" + orphan_rel):
            build_mod.build(project_root, output_dir)
        orphan.unlink()
    with pytest.raises(ValueError, match=r"JS module graph out of sync; missing=missing\.js; unlisted="):
        build_mod.verify_js_module_graph(app_dir, ["theme.js", "shared.js", "shell/main.jsx", "missing.js"])

    for target_rel, extra_rel, missing_pat, extra_pat in (
        ("styles/tokens.css", "styles/extra.css", r"Live styles not ready; missing=tokens\.css; unlisted=", r"Live styles not ready; missing=; unlisted=extra\.css"),
        ("assets/lucide-LICENSE", "assets/unlisted.svg", r"App assets out of sync; missing=app/assets/lucide-LICENSE; unlisted=", r"App assets out of sync; missing=; unlisted=app/assets/unlisted\.svg"),
    ):
        target_file, extra_file = app_dir / target_rel, app_dir / extra_rel
        saved = target_file.read_bytes()
        target_file.unlink()
        with pytest.raises(ValueError, match=missing_pat):
            build_mod.build(project_root, output_dir)
        target_file.write_bytes(saved)
        extra_file.write_text("extra\n", encoding="utf-8")
        with pytest.raises(ValueError, match=extra_pat):
            build_mod.build(project_root, output_dir)
        extra_file.unlink()

    for stale_rel in (
        "prototype/assets/MicrosoftYaHei-Regular.ttf", "app/assets/logo-mark.svg",
        "prototype/ui_kits/workbench/assets/lucide-LICENSE", "prototype/styles.css",
        "/".join(("assets", "foundation-0123456789abcdef.js")), "app/styles/legacy/old.css", "app/assets/stale/old.svg", "app/retired.js",
    ):
        stale_file = output_dir / stale_rel
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_bytes(b"stale")

    built = build_mod.build(project_root, output_dir)
    assert built["status"] == "built"
    for removed in ("prototype", "assets", "app/styles", "app/assets/stale", "app/assets/logo-mark.svg", "app/retired.js"):
        assert not (output_dir / removed).exists()
    for kept in ("app/theme.js", "app/main.js", "app/workbench.css", "app/assets/lucide-LICENSE", "app/assets/MicrosoftYaHei-Regular.ttf"):
        assert (output_dir / kept).is_file()
    manifest = json.loads((output_dir / "asset-manifest.json").read_text(encoding="utf-8"))
    assert "icon" not in manifest
    assert manifest["notices"][2] == "workbench/app/assets/lucide-LICENSE"

    caller_dir = tmp_path / "caller_cwd"
    caller_dir.mkdir()
    probe_host_env = {k: v for k, v in os.environ.items() if k != "NODE_OPTIONS"}
    real_exec = json.loads(
        run_node(["-p", "JSON.stringify(process.execPath)"], env=probe_host_env).stdout
    )
    if os.name == "nt":
        shutil.copy2(real_exec, caller_dir / "node.exe")
        rel_node = os.path.join(".", "node")
    else:
        (caller_dir / "node").symlink_to(real_exec)
        rel_node = "./node"
    monkeypatch.chdir(caller_dir)
    rel_compiled = build_mod.compile_production(rel_node, project_root)
    assert sorted(rel_compiled["inputs"]) == ["shared.js", "shell/main.jsx", "theme.js"]

    (app_dir / "theme.js").write_text("import('./forbidden.js');\n", encoding="utf-8")
    with pytest.raises(
        ValueError,
        match=r"Node compiler failed with returncode 1:\nstderr:\nBuild failed",
    ):
        build_mod.compile_production(rel_node, project_root)


_STYLES = ROOT / "frontend/workbench/app/styles"
_SELECTED_ROW_STATES = '[aria-selected="true"],[aria-current="true"],[data-selected="true"],.selected,.is-selected'


def _css_split(text):
    """按顶层逗号切分选择器列表（括号里的逗号属于 :is / :not 的参数）。"""
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        depth += char == "("
        depth -= char == ")"
        if char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
    parts.append(text[start:].strip())
    return parts


def _css_key(selector):
    import re

    return re.sub(r"\s*([>,+~])\s*", r"\1", re.sub(r"\s+", " ", selector.strip()))


def _css_specificity(selector):
    """CSS 选择器优先级 (id, 类/属性/伪类, 类型/伪元素)；:is / :not / :has 取参数里最高的一项，:where 记零。"""
    import re

    a = b = c = 0
    index = 0
    while index < len(selector):
        char = selector[index]
        ident = re.compile(r"-?[A-Za-z_][\w-]*").match(selector, index + (2 if selector.startswith("::", index) else 1))
        if char == "[":
            b += 1
            index = selector.index("]", index) + 1
        elif char in "#.":
            a, b = (a + 1, b) if char == "#" else (a, b + 1)
            index = ident.end()
        elif selector.startswith("::", index):
            c += 1
            index = ident.end()
        elif char == ":":
            index = ident.end()
            argument = ""
            if index < len(selector) and selector[index] == "(":
                depth, close = 0, index
                for close in range(index, len(selector)):
                    depth += selector[close] == "("
                    depth -= selector[close] == ")"
                    if depth == 0:
                        break
                argument, index = selector[index + 1:close], close + 1
            if ident.group() in ("is", "not", "has"):
                inner = max(_css_specificity(part) for part in _css_split(argument))
                a, b, c = a + inner[0], b + inner[1], c + inner[2]
            elif ident.group() != "where":
                b += 1
        elif re.match(r"[A-Za-z]", char):
            c += 1
            index = re.compile(r"[\w-]+").match(selector, index).end()
        else:
            index += 1
    return a, b, c


def _style_rules(name):
    """按源码顺序读出样式文件的规则：(序号, 所在 @media 条件或 None, 选择器列表, {属性: (值, 是否 !important)})。"""
    import re
    from collections import namedtuple

    rule_type = namedtuple("StyleRule", "index media selectors decls")
    text = re.sub(r"/\*.*?\*/", "", (_STYLES / name).read_text(encoding="utf-8"), flags=re.S)
    rules, contexts, position = [], [], 0
    for brace in re.finditer(r"[{}]", text):
        if brace.start() < position:
            continue
        if brace.group() == "}":
            contexts.pop()
            position = brace.end()
            continue
        prelude = text[position:brace.start()].rsplit(";", 1)[-1].strip()
        if prelude.startswith("@") and not prelude.startswith(("@page", "@font-face")):
            contexts.append(prelude)
            position = brace.end()
            continue
        end = text.index("}", brace.end())
        decls = {}
        for part in text[brace.end():end].split(";"):
            prop, sep, value = part.partition(":")
            if sep:
                value = value.strip()
                important = value.endswith("!important")
                decls[prop.strip()] = (value[:-len("!important")].strip() if important else value, important)
        if not prelude.startswith("@"):
            rules.append(rule_type(len(rules), contexts[-1] if contexts else None, _css_split(prelude), decls))
        position = end + 1
    return rules


def _style_rule(rules, selector, media=None, prop=None):
    found = [rule for rule in rules if _css_key(selector) in map(_css_key, rule.selectors)
             and (rule.media is None if media is None else media in (rule.media or "")) and (prop is None or prop in rule.decls)]
    assert len(found) == 1, (selector, media, found)
    return found[0]


def test_standard_table_rows_keep_selected_surface_through_hover_and_focus():
    import re

    controls, frame = _style_rules("20-controls.css"), _style_rules("21-table-frame.css")
    # 行底色：同为 !important，已选中行规则优先级不低于悬停 / 行内聚焦规则且排在后面，选中行悬停或聚焦时仍是选中底色。
    hover_row = _style_rule(controls, "body.aps-workbench table.wb-table tbody tr:is(:hover,:focus-within)")
    selected_row = _style_rule(controls, "body.aps-workbench table.wb-table tbody tr:is(" + _SELECTED_ROW_STATES + ")")
    assert hover_row.decls["background"] == ("var(--ui-table-row-hover-bg)", True)
    assert selected_row.decls["background"] == ("var(--ui-info-bg)", True)
    assert _css_specificity(selected_row.selectors[0]) >= _css_specificity(hover_row.selectors[0]) and selected_row.index > hover_row.index
    # 贴边固定列自带卡片底色；跟随行状态的两条规则必须压过它，且选中规则压过悬停规则。
    pinned = [rule for rule in frame if rule.decls.get("position") == ("sticky", False) and rule.decls.get("background") == ("var(--ui-card-bg)", False)]
    assert len(pinned) == 2
    cells = "body.aps-workbench .wb-table-frame[data-sticky-actions] > table.wb-table > tbody > tr:is({}) > :is(.wb-col-key,.wb-col-actions)"
    hover_cells, selected_cells = _style_rule(frame, cells.format(":hover,:focus-within")), _style_rule(frame, cells.format(_SELECTED_ROW_STATES))
    assert hover_cells.decls["background"] == ("var(--ui-table-row-hover-bg)", False)
    assert selected_cells.decls["background"] == ("var(--ui-info-bg)", False)
    assert all(_css_specificity(hover_cells.selectors[0]) > _css_specificity(selector) for rule in pinned for selector in rule.selectors)
    assert _css_specificity(selected_cells.selectors[0]) >= _css_specificity(hover_cells.selectors[0]) and selected_cells.index > hover_cells.index
    # 表框画内侧滚动阴影时只有静止行透明：悬停、行内聚焦和已选中的行保留各自底色。
    resting = [selector for rule in frame if rule.decls.get("background") == ("transparent", True) for selector in rule.selectors if "> tr:" in selector]
    assert len(resting) == 2
    for selector in resting:
        assert all(":not(" + state + ")" in selector for state in [":hover", ":focus-within"] + _css_split(_SELECTED_ROW_STATES)), selector
    # 行状态底色只走上面这套：原型层与各工作区样式不再给悬停或选中的行、格另涂底色。
    # 34-run.css 唯一留下的一条只落在候选明细打印表（table.rc-print-table，不是 wb-table，打印时才渲染）的选中行上。
    state = (":hover", ":focus-within", "[aria-selected", "[aria-current", "[data-selected", ".selected", ".is-selected")
    expected = {"workbench-ui.css": [], "plana.css": [], "32-calendar-outsourcing.css": [], "33-gantt-foundation.css": [],
                "34-run.css": [".run-candidate-workspace tr[aria-selected=true]"], "34-run-result.css": [], "36-analysis.css": [],
                "36-decision-history.css": [], "37-reports.css": [], "37-system.css": []}
    for name, allowed in expected.items():
        painted = [selector for rule in _style_rules(name) if "background" in rule.decls for selector in rule.selectors
                   if any(token in part for part in re.split(r"[\s>+~]+", selector) if part.startswith("tr") for token in state)]
        assert painted == allowed, (name, painted)


def test_trial_and_candidate_comparison_print_rows_grow_with_wrapped_text():
    import re

    trial, run, controls = _style_rules("42-trial-gantt-alignment.css"), _style_rules("34-run.css"), _style_rules("20-controls.css")
    # 试调甘特打印：行不再定高（至少容纳条形，对照原安排时再容纳原安排条），两类执行主体说明折行写全。
    row = _style_rule(trial, "body.aps-workbench .trial-workspace .tt-gantt-row", "print")
    baseline_row = _style_rule(trial, "body.aps-workbench .trial-workspace .tt-gantt-row[data-show-baseline]", "print")
    notes = _style_rule(trial, "body.aps-workbench .trial-workspace .tt-task-label small:is([data-trial-print-current],[data-trial-print-original])", "print")
    assert (row.decls["height"], row.decls["min-height"], baseline_row.decls["min-height"]) == (("auto", False), ("62px", False), ("80px", False))
    assert "height" not in baseline_row.decls
    wrapped = {"white-space": ("normal", False), "overflow": ("visible", False), "text-overflow": ("clip", False), "overflow-wrap": ("anywhere", False)}
    assert {key: notes.decls[key] for key in wrapped} == wrapped
    screen_rows = [selector for rule in trial if rule.media is None for selector in rule.selectors if selector.startswith(".trial-workspace .tt-gantt-row")]
    assert screen_rows and all(_css_specificity(selector) < _css_specificity(row.selectors[0]) for selector in screen_rows)
    label_small = _style_rule(_style_rules("32-process-trial.css"), ".tt-task-label small", prop="white-space")
    assert label_small.decls["white-space"] == ("nowrap", False) and _css_specificity(notes.selectors[0]) > _css_specificity(".tt-task-label small")
    for name in sorted(path.name for path in _STYLES.glob("*.css")):
        if name != "42-trial-gantt-alignment.css":
            duplicated = [selector for rule in _style_rules(name) if "print" in (rule.media or "") for selector in rule.selectors
                          if "tt-gantt-row" in selector or "data-trial-print-" in selector]
            assert duplicated == [], (name, duplicated)
    # 候选甘特原安排对照打印：列表放开限高与内滚，行回到文档流且不定高，各格折行写全。
    scroll_release = [rule for rule in controls if "print" in (rule.media or "") and "max-height" in rule.decls
                      and any(".rb-list" in _css_split(match.group(1)) for selector in rule.selectors for match in re.finditer(r":is\(([^()]*)\)", selector))]
    assert len(scroll_release) == 1
    assert {key: scroll_release[0].decls[key] for key in ("max-height", "height", "overflow")} == {"max-height": ("none", True), "height": ("auto", True), "overflow": ("visible", True)}
    assert _style_rule(controls, "body.aps-workbench :is(.rc-list-row, .rb-row, .rb-segment)", "print").decls["position"] == ("static", True)
    screen_row, print_row = _style_rule(run, ".rc-gantt .rb-row"), _style_rule(run, ".rc-gantt .rb-row", "print")
    screen_cell, print_cell = _style_rule(run, ".rb-row span"), _style_rule(run, ".rc-gantt .rb-row span", "print")
    assert screen_row.decls["height"] == ("40px", False) and print_row.decls["height"] == ("auto", False) and print_row.index > screen_row.index
    assert screen_cell.decls["white-space"] == ("nowrap", False) and {key: print_cell.decls[key] for key in wrapped} == wrapped
    assert _css_specificity(print_cell.selectors[0]) > _css_specificity(screen_cell.selectors[0])


def test_history_table_columns_keep_readable_widths_and_row_heads_do_not_stick():
    import re

    run, history = _style_rules("34-run.css"), _style_rules("36-decision-history.css")
    order = re.findall(r'@import "\./([^"]+)"', (_STYLES / "index.css").read_text(encoding="utf-8"))
    # 历史数值表按内容排宽：压过排产记录区表格的固定均分布局，各列以常用列最小可读宽为下限。
    fixed, layout = _style_rule(run, ".run-history-workspace table"), _style_rule(history, ".dh-history-table table")
    assert fixed.decls["table-layout"] == ("fixed", False) and layout.decls["table-layout"] == ("auto", False)
    assert _css_specificity(layout.selectors[0]) >= _css_specificity(fixed.selectors[0]) and order.index("36-decision-history.css") > order.index("34-run.css")
    columns = {"th.wb-col-key": "--wb-col-time-min", "th:nth-child(2)": "--wb-col-status-min", "th:nth-child(3)": "--wb-col-name-min",
               "th.dh-number": "--wb-col-qty-min", "th.wb-col-actions": "--wb-col-actions-min"}
    for column, token in columns.items():
        assert _style_rule(history, ".dh-history-table thead " + column).decls["min-width"] == ("var(" + token + ")", False)
    assert not any("--wb-table-min" in rule.decls for rule in history if any(selector.startswith(".dh-history-table") for selector in rule.selectors))
    # 数值格不换行；表头不被 nowrap 命中，沿用排产记录区表头的 normal + anywhere 在列宽内折行。
    nowrap = [selector for rule in history if rule.decls.get("white-space") == ("nowrap", False) for selector in rule.selectors if selector.startswith(".dh-history-table")]
    assert nowrap == [".dh-history-table tbody td.dh-number"]
    cells = _style_rule(run, ".run-history-workspace th", prop="white-space")
    assert (cells.decls["white-space"], cells.decls["overflow-wrap"]) == (("normal", False), ("anywhere", False))
    # 表头吸顶只走标准表框 data-sticky-head（或裸 .rm-table 的 thead）；私有规则不再让行头 tbody th[scope=row] 吸顶。
    for name in ("34-run.css", "33-gantt-foundation.css", "31-batches-resources.css", "37-reports.css"):
        for rule in _style_rules(name):
            if rule.decls.get("position") == ("sticky", False):
                for selector in rule.selectors:
                    assert not re.match(r"th\b", re.split(r"[\s>+~]+", selector.strip())[-1]) or " thead th" in selector, (name, selector)
    bare = _style_rule(_style_rules("31-batches-resources.css"), ".rm-actions .rm-table:not(.wb-table) thead th")
    assert bare.decls["position"] == ("sticky", False)


def test_vendor_react_metadata_size_contracts_and_esbuild_already_installed_short_circuit(tmp_path, monkeypatch):
    import io
    import tarfile

    import pytest

    from scripts.workbench import vendor_react

    def make_tarball(members):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            for rel_path, content in members.items():
                info = tarfile.TarInfo(name="package/" + rel_path)
                info.size = len(content)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(content))
        return buf.getvalue()

    wrong_version_react_tarball = make_tarball({
        "umd/react.production.min.js": b"/* react umd */",
        "LICENSE": b"Permission is hereby granted",
        "package.json": json.dumps({
            "name": "react",
            "version": "18.2.0",
            "license": "MIT",
        }).encode("utf-8"),
    })
    react_meta_url = f"https://registry.npmjs.org/react/{vendor_react.VERSION}"
    react_tar_url = f"https://registry.npmjs.org/react/-/react-{vendor_react.VERSION}.tgz"

    def fake_read_url_react(url):
        if url == react_meta_url:
            return json.dumps({
                "name": "react",
                "version": vendor_react.VERSION,
                "license": "MIT",
                "dist": {
                    "tarball": react_tar_url,
                },
            }).encode("utf-8")
        if url == react_tar_url:
            return wrong_version_react_tarball
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(vendor_react, "read_url", fake_read_url_react)
    with pytest.raises(ValueError, match=r"Package payload identity mismatch"):
        vendor_react.checked_payload("react")

    manifest = vendor_react.load_esbuild_manifest()
    pkg_tar_url = manifest["package"]["tarball"]
    plat_spec = manifest["platforms"]["win32-x64"]
    plat_tar_url = plat_spec["tarball"]
    optional_deps = {f"@esbuild/{key}": vendor_react.ESBUILD_VERSION for key in vendor_react.ESBUILD_PLATFORMS}
    pkg_json_bytes = json.dumps({
        "name": "esbuild",
        "version": vendor_react.ESBUILD_VERSION,
        "optionalDependencies": optional_deps,
    }).encode("utf-8")
    valid_pkg_tarball = make_tarball({
        "package.json": pkg_json_bytes,
        "lib/main.js": b"x" * 16,
        "bin/esbuild": b"y" * 8,
    })
    custom_manifest_path = tmp_path / "esbuild-manifest.json"
    custom_manifest = json.loads((ROOT / "scripts/workbench/esbuild-manifest.json").read_text(encoding="utf-8"))
    custom_manifest["package"]["files"]["package.json"]["size"] = len(pkg_json_bytes)
    custom_manifest["package"]["files"]["lib/main.js"]["size"] = 16
    custom_manifest["package"]["files"]["bin/esbuild"]["size"] = 8
    custom_manifest["platforms"]["win32-x64"]["binary_size"] = 1024
    custom_manifest_path.write_text(json.dumps(custom_manifest), encoding="utf-8")

    wrong_size_plat_tarball = make_tarball({
        "package.json": json.dumps({"name": "@esbuild/win32-x64", "version": vendor_react.ESBUILD_VERSION}).encode("utf-8"),
        "esbuild.exe": b"MZ-truncated",
    })
    esbuild_root = tmp_path / "esbuild_repo"

    def fake_read_url_esbuild(url):
        if url == pkg_tar_url:
            return valid_pkg_tarball
        if url == plat_tar_url:
            return wrong_size_plat_tarball
        raise AssertionError(f"Unexpected URL: {url}")

    host_platform = vendor_react.current_esbuild_platform_key()
    monkeypatch.setattr(vendor_react, "read_url", fake_read_url_esbuild)
    with pytest.raises(ValueError, match=r"esbuild binary size mismatch"):
        vendor_react.install_esbuild_vendor(
            esbuild_root,
            vendor_react.load_esbuild_manifest(custom_manifest_path),
            host_platform=host_platform,
            target_platform="win32-x64",
        )

    def forbidden_read_url(_url):
        raise AssertionError("install_esbuild_vendor must not call read_url when local vendor passes verification")

    monkeypatch.setattr(vendor_react, "read_url", forbidden_read_url)
    short_circuited = vendor_react.install_esbuild_vendor(
        ROOT, manifest, host_platform=host_platform, target_platform=host_platform
    )
    assert short_circuited["status"] == "already_installed"
    assert short_circuited["version"] == vendor_react.ESBUILD_VERSION


def test_cross_language_objective_and_execution_state_vocabularies_match():
    from core.models.objective import OBJECTIVE_SPECS
    from core.services.workbench.facts.execution_projection import EXECUTION_STATE_TEXT

    expected_objectives = {k: spec.candidate_label for k, spec in OBJECTIVE_SPECS.items()}
    keys_json = json.dumps(list(expected_objectives), ensure_ascii=False)
    report = _run_node(
        f"""
        const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
        const {{ compile }} = require('./scripts/workbench/compile.cjs');
        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const files = ['WorkbenchFormat.js', 'RunGenerationContract.js', 'WorkbenchTerms.js'];
        const compiled = compile({{
          sources: files.map(name => ({{ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') }})),
          check_combined: false,
        }});
        const w = vm.createContext({{ console, Intl, Number, String, Object, Array, RegExp, Math, Date }});
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, {{ filename: out.path }});
        const G = w.__wbRuntime.getModule('RunGenerationContract.js');
        const T = w.__wbRuntime.getModule('WorkbenchTerms.js');
        const keys = {keys_json};
        const objectives = Object.fromEntries(keys.map(k => [k, G.objective(k) ? G.objectiveLabel(k) : null]));
        console.log(JSON.stringify({{ objectives, execution_states: T.execution_states }}));
        """
    )
    assert report["objectives"] == expected_objectives
    assert report["execution_states"] == EXECUTION_STATE_TEXT


# 后端导出照抄的页面词表（core/models/workbench_terms.py）：键是后端表名，值是在页面模块作用域里求出同一张表的表达式。
# 页面模块局部的表在源码末尾追加一行导出读出，读到的就是页面真正用的那份字面量；改名或删表会编不过而红。
_FRONTEND_TERM_TABLES = {
    "WorkbenchTerms.js": {
        "EFFORT_QUANTITY_BASIS_LABELS": "WorkbenchTerms.effort_quantity_bases",
        "SETUP_STATE_LABELS": "WorkbenchTerms.setup_states",
        "EFFORT_ROLE_LABELS": "WorkbenchTerms.effort_roles",
        "PREPARATION_ALLOCATION_LABELS": "WorkbenchTerms.preparation_allocations",
        "EFFORT_BASIS_LABELS": "WorkbenchTerms.effort_basis_labels",
        "CHANGEOVER_SIDE_LABELS": "WorkbenchTerms.changeover_sides",
        "RESOURCE_VIEW_LABELS": "WorkbenchTerms.resource_views",
        "BASELINE_KIND_LABELS": "({ candidate: WorkbenchTerms.candidate, admission_official: WorkbenchTerms.baseline_plan })",
        "DELIVERY_ISSUE_LABELS": "deliveryIssues",
        "DELIVERY_COMPLETION_STATE_LABELS": "WorkbenchTerms.delivery_completion_states",
        "ACTUAL_DELIVERY_COMPLETION_LABELS": "Object.fromEntries(['closed_out_actual', 'completed_actual']"
                                             ".map(source => [source, deliveryCompletionLabel({ delivery_source: source })]))",
        "DUE_STATE_LABELS": "WorkbenchTerms.due_states",
        "DUE_ISSUE_LABELS": "WorkbenchTerms.due_issues",
        "SEARCH_STAGE_LABELS": "searchStages",
        "SEARCH_DEPTH_TIER_LABELS": "conditionValues.search_depth_tier",
        "PROCESS_FLAG_LABELS": "processFlags",
        "CANDIDATE_STATUS_LABELS": "WorkbenchTerms.candidate_statuses",
        "SORT_STRATEGY_LABELS": "conditionValues.sort_strategy",
        "DISPATCH_MODE_LABELS": "conditionValues.dispatch_mode",
        "DISPATCH_RULE_LABELS": "conditionValues.dispatch_rule",
        "REPORT_ACTION_LABELS": "WorkbenchTerms.report_actions",
        "REPORT_SOURCE_LABELS": "WorkbenchTerms.report_sources",
        "RESOURCE_STATE_LABELS": "WorkbenchTerms.resource_states",
        "DELIVERY_RISK_LABELS": "WorkbenchTerms.delivery_risks",
        "ACTUAL_DELIVERY_RISK_LABELS": "actualDeliveryRisks",
        "EFFORT_STATE_LABELS": "WorkbenchTerms.effort_states",
        "METRIC_SCOPE_LABELS": "WorkbenchTerms.metric_scopes",
        "DECISION_ARRANGEMENT_STATE_LABELS": "WorkbenchTerms.arrangement_states",
        "RECOMMENDATION_STATE_LABELS": "WorkbenchTerms.delta_states",
        "DECISION_DIRECTION_LABELS": "WorkbenchTerms.delta_directions",
        "RETENTION_REASON_LABELS": "WorkbenchTerms.retention_reasons",
        "PLAN_IMPACT_COLOR_TIER_LABELS": "WorkbenchTerms.plan_impact_color_tiers",
        "PLAN_IMPACT_ATTRIBUTION_LABELS": "WorkbenchTerms.plan_impact_attributions",
        "PLAN_IMPACT_REASON_LABELS": "WorkbenchTerms.plan_impact_reasons",
        "STRATEGY_ROLE_LABELS": "WorkbenchTerms.strategy_roles",
    },
    "RunDecisionComparison.jsx": {"METRIC_SOURCE_LABELS": "metricSources", "METRIC_GROUP_LABELS": "groups"},
    "PreflightWorkspace.jsx": {"ADMISSION_STATUS_LABELS": "labels"},
    "RunDecisionProcess.jsx": {"PROCESS_STOP_REASON_LABELS": "stopLabels", "OBJECTIVE_STATUS_LABELS": "opportunityLabels",
                               "DECISION_PROCESS_SORT_LABELS": "Object.fromEntries(sorts)"},
    "RunDecisionProcessChart.jsx": {"PROCESS_SCOPE_LABELS": "scopeLabels"},
    "ReportDetail.jsx": {"REPORT_REVISION_FIELD_LABELS": "Object.fromEntries(fields)"},
    "resource-contract.js": {"INACTIVE_REASON_LABELS": "Object.fromEntries(['disabled', 'leave', 'pending_review']"
                                                       ".map(code => [code, fieldValue('operator', 'inactive_reason', code)]))"},
    "ResourceFileContract.js": {"RESOURCE_DETAIL_FIELD_LABELS": "detailFields"},
    "ReportControls.jsx": {"REPORT_FOCUS_LABELS": "Object.fromEntries(focuses)", "REPORT_SCOPE_LABELS": "scopeNames"},
    "ActualGanttModel.js": {"ACTUAL_GANTT_LATE_FILTER_LABELS": "lateLabels", "ACTUAL_GANTT_FEEDBACK_FILTER_LABELS": "feedbackLabels"},
    "CalibrationAPI.js": {"CALIBRATION_SORT_LABELS": "sorts"},
    "RunDecisionDetails.jsx": {
        "DECISION_BATCH_CHANGE_LABELS": "Object.fromEntries(batchChanges)",
        "DECISION_OPERATION_CHANGE_LABELS": "Object.fromEntries(operationChanges)",
        "DECISION_DELIVERY_FILTER_LABELS": "Object.fromEntries(deliveryFilters)",
        "DECISION_BATCH_SORT_LABELS": "Object.fromEntries(batchSorts)",
        "DECISION_CHANGE_KIND_LABELS": "changeLabels",
    },
    "RunDecisionResources.jsx": {
        "DECISION_RESOURCE_SORT_LABELS": "Object.fromEntries(sorts)",
        "DECISION_PRESSURE_FILTER_LABELS": "Object.fromEntries(pressureFilters)",
        "DECISION_GRAIN_LABELS": "Object.fromEntries(grains)",
    },
    "RunDecisionPreparation.jsx": {
        "DECISION_PREPARATION_SORT_LABELS": "Object.fromEntries(prepSorts)",
        "DECISION_CHANGEOVER_SORT_LABELS": "Object.fromEntries(eventSorts)",
    },
    "WorkbenchDelayDiagnosis.jsx": {
        "DELAY_DIAGNOSIS_EXPORT_HEADERS": "DELAY_DIAGNOSIS_EXPORT_HEADERS",
        "DELAY_DIAGNOSIS_SECTION_LABELS": "DELAY_DIAGNOSIS_SECTION_LABELS",
    },
}

#: 外协确认状态：前端 OutsourcingContract.js 与后端 core.models.workbench_outsourcing 各写一份，由同一个测试钉住。
_FRONTEND_OUTSOURCING_TABLES = {
    "OutsourcingContract.js": {"OUTSOURCING_STATE_LABELS": "states", "OUTSOURCING_RECORDABLE_STATES": "recordableStates"},
}


def test_backend_export_terms_copy_the_frontend_tables_word_for_word():
    from core.models import workbench_outsourcing, workbench_terms

    tables = {**_FRONTEND_TERM_TABLES, **_FRONTEND_OUTSOURCING_TABLES}
    report = _run_node(
        "const tables = " + json.dumps(tables, ensure_ascii=False) + ";\n" + r"""
        const fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const appDir = path.join(process.cwd(), 'frontend/workbench/app'), result = {};
        for (const [file, expressions] of Object.entries(tables)) {
          const entries = Object.entries(expressions).map(([name, expression]) => JSON.stringify(name) + ': ' + expression);
          const code = fs.readFileSync(path.join(appDir, file), 'utf8') + '\nexport const __exportTerms = { ' + entries.join(', ') + ' };\n';
          const context = vm.createContext({ window: {}, React: {} });
          for (const out of compile({ sources: [{ path: file, code }] }).outputs) vm.runInContext(out.code, context, { filename: out.path });
          Object.assign(result, JSON.parse(JSON.stringify(context.__wbRuntime.getModule(file).__exportTerms)));
        }
        console.log(JSON.stringify(result));
        """
    )
    expected = {name: getattr(workbench_terms, name) for expressions in _FRONTEND_TERM_TABLES.values() for name in expressions}
    for name, table in expected.items():
        actual = tuple(report[name]) if isinstance(table, tuple) else report[name]
        assert actual == table, name
    # 保留原因列由 CHECK 约束取值，导出按码直接查表：词表覆盖全部取值。
    assert tuple(workbench_terms.RETENTION_REASON_LABELS) == RETENTION_REASON_VALUES
    assert report["OUTSOURCING_STATE_LABELS"] == workbench_outsourcing.STATE_LABELS
    assert tuple(report["OUTSOURCING_RECORDABLE_STATES"]) == workbench_outsourcing.RECORDABLE_STATES


def test_r2_frontend_behavioral_fixes_and_guards():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');

        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
        const ref = n => n.toString(16).padStart(48, '0');
        const sameDeps = (a, b) => Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
        function createHooks() {
          let cursor = 0;
          const slots = [], effects = [];
          const React = {
            Fragment: 'fragment',
            createElement(type, props, ...children) {
              const flat = children.flat(Infinity).filter(v => v !== null && v !== undefined && v !== false);
              return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
            },
            useId: () => ':r2:',
            useRef(val) { const i = cursor++; if (!slots[i]) slots[i] = { current: val }; return slots[i]; },
            useState(init) {
              const i = cursor++;
              if (!slots[i]) slots[i] = { value: typeof init === 'function' ? init() : init };
              const s = slots[i];
              return [s.value, next => { s.value = typeof next === 'function' ? next(s.value) : next; }];
            },
            useReducer(red, init) { const [v, set] = this.useState(init); return [v, a => set(old => red(old, a))]; },
            useMemo(fn, deps) { const i = cursor++; if (!slots[i] || !sameDeps(slots[i].deps, deps)) slots[i] = { deps, value: fn() }; return slots[i].value; },
            useCallback(fn, deps) { return this.useMemo(() => fn, deps); },
            useEffect(fn, deps) {
              const i = cursor++;
              if (!slots[i] || !sameDeps(slots[i].deps, deps)) {
                const prev = slots[i]; slots[i] = { deps };
                effects.push(() => { if (prev && prev.cleanup) prev.cleanup(); slots[i].cleanup = fn(); });
              }
            },
            useLayoutEffect(fn, deps) { this.useEffect(fn, deps); },
          };
          return {
            React,
            render(fn) { cursor = 0; const tree = fn(); while (effects.length) effects.shift()(); return tree; },
          };
        }

        // 1. MAJOR 3 + MINOR 1 + MINOR 2 + OD-R2-18 + v52: SystemMaintenanceAPI backup commands omit request_key in POST body while config keeps it;
        //    SystemMaintenanceWorkspace syncs job.host on lookupJob, preserves known host.job_ref when stopped host returns null, clears timeout errors, and preserves 503.
        {
          const timeouts = [], sentBodies = [];
          const jobRef = '9'.repeat(32);
          const op = { job_ref: jobRef, action: 'restore', state: 'succeeded', terminal: true, code: 'restored',
            message: '恢复完成。', filename: 'bk.db', protection_filename: 'prot.db', database_origin: 'selected_backup',
            audit_persisted: true, updated_at: '2026-10-10T08:05:00', history: [],
            source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' } };
          const compiled = compile({ sources: ['SystemRestoreStatus.js', 'SystemMaintenanceAPI.js'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error,
            __wbStubs: {
              'shared/network/transport.js': {
                requestKey: p => p + '-' + 'a'.repeat(48),
                envelope: v => v,
                command: async (p, body, opts) => {
                  timeouts.push(opts.timeout);
                  sentBodies.push({ path: p, body });
                  if (p.endsWith('/config/save')) return { ok: true, result: 'committed', receipt_ref: 'b'.repeat(32), warnings: [], data: { config: {} } };
                  return { ok: true, schema_version: 1, data: { kind: 'file_operation', operation: { ...op, action: p.endsWith('/restore') ? 'restore' : p.endsWith('/delete') ? 'delete' : 'create' } }, meta: { source: 'production' } };
                },
              },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const api = w.__wbRuntime.getModule('SystemMaintenanceAPI.js');
          const restoreRes = await api.command('restore', 'tok', { backup_ref: ref(1) });
          await api.command('create', 'tok', {});
          await api.command('delete', 'tok', { backup_ref: ref(1) });
          await api.command('config', 'tok', { page_size: 20 }, 'system-' + 'c'.repeat(48));
          assert.deepEqual(timeouts, [120000, 30000, 30000, 30000]);
          assert.equal(Object.prototype.hasOwnProperty.call(restoreRes, 'request_key'), false);
          assert.equal('request_key' in sentBodies[0].body, false, 'restore must not send request_key');
          assert.equal('request_key' in sentBodies[1].body, false, 'create must not send request_key');
          assert.equal('request_key' in sentBodies[2].body, false, 'delete must not send request_key');
          assert.equal(sentBodies[3].body.request_key, 'system-' + 'c'.repeat(48), 'config keeps request_key');

          // Real SystemMaintenanceWorkspace recovery tests:
          // (a) transport timeout (status=null) -> inspectHost gets restoring host + lookupJob returns terminal op with restart_required host -> syncs host and clears timeout error.
          // (b) HTTP 503 maintenance_unconfirmed (status=503) -> inspectHost gets recovery_required host + lookupJob returns checking non-terminal op -> preserves 503 error and syncs job.host.
          // (c) syncLookup with stopped host where host.job_ref === null must NOT clobber known non-null host.job_ref.
          const wsHooks = createHooks();
          const readyHost = { state: 'ready', restart_required: false, operations_available: true, job_ref: null };
          const restoringHost = { state: 'restoring', restart_required: false, operations_available: false, job_ref: jobRef };
          const restartHost = { state: 'restart_required', restart_required: true, operations_available: false, job_ref: jobRef };
          const recoveryHost = { state: 'recovery_required', restart_required: true, operations_available: false, job_ref: jobRef };
          const checkingOp = { ...op, state: 'checking', terminal: false, code: 'checking', message: '正在检查。' };
          let mode = 'ready';
          let lastPanelCmd = null;
          const wsCompiled = compile({ sources: ['SystemMaintenanceWorkspace.jsx'].map(readSrc), check_combined: false });
          const wsCtx = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, setImmediate, React: wsHooks.React,
            crypto: require('node:crypto').webcrypto,
            addEventListener() {}, removeEventListener() {},
            __wbStubs: {
              'shared/session/command-session.js': {
                useIntentKey: () => ({ peek: () => null, isUnconfirmed: () => false, acquire: (wt, payload) => ({ requestKey: 'system-' + 'd'.repeat(48), writeToken: wt, payload }), settle() {}, clear() {}, abandon() {}, unconfirmed: false }),
              },
              'SystemMaintenanceAPI.js': {
                actions: { restore: '恢复所选备份' },
                hasChanged: () => false,
                read: async () => ({ meta: { snapshot_ref: 's'.repeat(32), as_of: '2026-10-10T09:00:00' }, data: { rows: [] } }),
                host: async () => mode === 'ready' ? readyHost : mode === 'timeout' ? restoringHost : { ...restoringHost, state: 'draining' },
                lookupJob: async () => mode === 'timeout'
                  ? { kind: 'file_operation', operation: op, host: restartHost }
                  : { kind: 'file_operation', operation: checkingOp, host: recoveryHost },
                command: async () => {
                  if (mode === 'timeout') throw Object.assign(new Error('无法连接本机服务'), { code: 'timeout', status: null, confirmedUncommitted: false });
                  throw Object.assign(new Error('维护记录终态落盘失败'), { code: 'maintenance_unconfirmed', status: 503, confirmedUncommitted: false });
                },
              },
              'SystemMaintenanceControls.jsx': {
                Button: 'button',
                Outcome: props => { lastPanelCmd = props.command; return null; },
              },
              'SystemRestoreStatus.js': { hostLabels: { ready: '就绪', draining: '准备中', restoring: '恢复中', restart_required: '需重启', recovery_required: '需核对' } },
              'SystemRestorePanel.jsx': props => { lastPanelCmd = props.command; return null; },
              'SystemMaintenanceRecords.jsx': () => null,
              'SystemMaintenanceConfig.jsx': () => null,
              'WorkbenchReferences.jsx': { WorkbenchError: 'wb-error', errorText: e => e.message },
            },
          });
          wsCtx.window = wsCtx;
          for (const out of wsCompiled.outputs) vm.runInContext(out.code, wsCtx, { filename: out.path });
          const { SystemMaintenanceWorkspace } = wsCtx.__wbRuntime.getModule('SystemMaintenanceWorkspace.jsx');
          let wsRev = 0;
          const renderWs = () => {
            const tree = wsHooks.render(() => SystemMaintenanceWorkspace({
              tab: 'overview', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {},
              revision: wsRev, onChanged() { wsRev++; }, onReadSuspendedChange() {}, recordContexts: {}, onRecordContext() {}, children: null,
            }));
            const walkRender = n => {
              if (!n || typeof n !== 'object') return;
              if (Array.isArray(n)) { n.forEach(walkRender); return; }
              if (typeof n.type === 'function') { walkRender(n.type(n.props)); return; }
              if (n.props && n.props.children) walkRender(n.props.children);
            };
            walkRender(tree);
          };
          const settleWs = async () => {
            renderWs();
            await new Promise(resolve => setImmediate(resolve));
            renderWs();
          };
          await settleWs();
          assert.equal(lastPanelCmd.host.state, 'ready');

          // Case (a): transport timeout -> onChanged bumps revision -> [revision] inspectHost -> lookupJob updates host to restart_required and clears timeout error
          mode = 'timeout';
          await lastPanelCmd.execute('restore', 'tok', { backup_ref: ref(1) });
          await settleWs();
          assert.equal(lastPanelCmd.host.state, 'restart_required', 'MINOR 2: lookupJob atomically syncs job.host');
          assert.equal(lastPanelCmd.result.operation.state, 'succeeded');
          assert.equal(lastPanelCmd.error, null, 'MINOR 1: transport timeout error (no HTTP status) is cleared after job confirmation');

          // Case (c): syncLookup with stopped host having job_ref=null preserves known non-null host.job_ref
          lastPanelCmd.syncLookup({ kind: 'file_operation', operation: { ...op, job_ref: '8'.repeat(32) }, host: { ...restartHost, job_ref: null } });
          renderWs();
          assert.equal(lastPanelCmd.host.job_ref, jobRef, 'R3 MINOR 2: stopped host with null job_ref must not clobber known host.job_ref');

          // Reset to ready for Case (b): HTTP 503 maintenance_unconfirmed + checking non-terminal
          mode = 'ready';
          await lastPanelCmd.inspectHost();
          renderWs();
          assert.equal(lastPanelCmd.host.state, 'ready');
          assert.ok(lastPanelCmd.unconfirmedFile && lastPanelCmd.locked, 'M2: unconfirmedFile keeps lock until explicitly acknowledged');
          lastPanelCmd.acknowledgeUnconfirmedFile();
          renderWs();
          assert.equal(lastPanelCmd.unconfirmedFile, null);
          mode = 'http503';
          await lastPanelCmd.execute('restore', 'tok', { backup_ref: ref(1) });
          await settleWs();
          assert.equal(lastPanelCmd.host.state, 'recovery_required', 'MINOR 2: lookupJob syncs recovery_required host from job.host');
          assert.equal(lastPanelCmd.result.operation.state, 'checking');
          assert.equal(lastPanelCmd.error && lastPanelCmd.error.status, 503, 'MINOR 1: HTTP 503 maintenance_unconfirmed must NOT be swallowed by non-terminal lookupJob');
          assert.equal(lastPanelCmd.error.code, 'maintenance_unconfirmed');
        }

        // 2. B1 + v52: TrialSession.useCommands ignores stale non-create receipt, replays same requestKey on timeout, and isolates callback errors.
        {
          const hooks = createHooks();
          let resolveCmd = null, rejectCmd = null, keySeq = 0;
          const receipts = [], sentKeys = [];
          const compiled = compile({ sources: ['shared/session/command-session.js', 'TrialSession.js'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, React: hooks.React,
            __wbStubs: {
              'resource-contract.js': { fieldErrors: () => [], stale: () => false, createIntent: () => ({}) },
              'shared/network/transport.js': { requestKey: p => p + '-' + String(++keySeq).padStart(48, '0') },
              'TrialAPI.js': {
                command: (_spec, _tok, reqKey) => {
                  sentKeys.push(reqKey);
                  return new Promise((res, rej) => { resolveCmd = res; rejectCmd = rej; });
                },
              },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const S = w.__wbRuntime.getModule('TrialSession.js');
          let activeKey = ref(1), session;
          const render = () => { session = hooks.render(() => S.useCommands(r => receipts.push(r), activeKey)); };
          render();
          const p1 = session.execute({ action: 'save', draft_ref: ref(1), input: { name: 'A' } }, 'tok');
          activeKey = ref(2);
          render();
          resolveCmd({ data: { draft_ref: ref(1), scenario_ref: ref(10) } });
          await p1;
          assert.equal(receipts.length, 0, 'Stale non-create receipt must not hijack switched draft');
          // Timeout retains same requestKey on retry
          const t1 = session.execute({ action: 'save', draft_ref: ref(2), input: { name: 'B' } }, 'tok2');
          rejectCmd(Object.assign(new Error('timeout'), { code: 'timeout', status: null, confirmedUncommitted: false }));
          await t1; render();
          assert.equal(session.unconfirmed, true);
          assert.equal(session.ledger.usable({}, 'tok2'), true, 'A timeout does not reject the sent write token');
          const t2 = session.execute({ action: 'save', draft_ref: ref(2), input: { name: 'B' } }, 'tok2');
          resolveCmd({ data: { draft_ref: ref(2), scenario_ref: ref(12) } });
          await t2; render();
          assert.equal(sentKeys[1], sentKeys[2], 'Timeout retry must reuse the exact same request_key');
          assert.equal(receipts.length, 1);
          const p2 = session.execute({ action: 'create', input: {} }, 'tok');
          activeKey = ref(3);
          render();
          resolveCmd({ data: { draft_ref: ref(11) } });
          await p2;
          assert.equal(receipts.length, 2, 'Create receipt still updates target');
        }

        // 3. B2 + B3 + R3 MINOR 7: TrialAdoptionState clears preview on confirmed 409 (keeps draft), freezes committedPreview, and freezes the handler's opening value.
        {
          const hooks = createHooks();
          const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/command-session.js', 'WorkbenchHandlerMemory.js', 'WorkbenchPlanImpact.jsx', 'TrialContract.js', 'TrialAdoptionState.js', 'TrialAdoptionControls.jsx'].map(readSrc), check_combined: false });
          // 真实 TrialAdoptionAPI / RunAdoptionAPI / WorkbenchHandlerMemory，只替换传输应答与本机存储；预检回包与打开的试调方案是同一份已保存方案（同一草稿、同一基准版本）。
          const data = { scenario_ref: ref(20), draft_ref: ref(21), task_count: 10, scenario_task_count: 10, baseline: { plan_ref: ref(22), version: 2 }, base_identity: { kind: 'official', plan_ref: ref(22), version: 2, display_name: '正式采用方案' } };
          const previewVal = {
            scenario_ref: ref(20), draft_ref: ref(21), task_count: 8, scenario_task_count: 10,
            baseline: { plan_ref: ref(22), version: 2 },
            impact_summary: { red: 0, orange: 0, yellow: 1, green: 2, neutral: 0 },
            validation: { can_adopt: true, issues: [] },
            write_context: { write_token: 'wt' },
          };
          let adoptBehavior = 'conflict', storedOperator = '张三', lastDirty = false;
          const w = vm.createContext({
            console, Promise, Object, Array, String, Number, Boolean, JSON, Map, Set, AbortController, React: hooks.React,
            localStorage: { getItem: () => storedOperator, setItem() {} },
            __wbStubs: {
              'resource-contract.js': { fieldErrors: e => (e && Array.isArray(e.fields) ? e.fields : []), stale: () => false, createIntent: () => ({}) },
              'shared/network/transport.js': {
                requestKey: p => p + '-' + 'a'.repeat(48),
                preview: async () => ({ data: previewVal }),
                command: async () => {
                  if (adoptBehavior === 'conflict') throw Object.assign(new Error('计划已变化'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [], conflicts: [{ batch_id: 'B1', message: '批次已结案' }] });
                  return { ok: true, result: 'committed', receipt_ref: 'c'.repeat(32), data: { official_plan: { plan_ref: ref(23), version: 3 }, row_count: 8 } };
                },
              },
              'WorkbenchGuards.js': { useDirtyGuard: opts => { lastDirty = opts.dirty; return 'trial-adopt-guard'; }, confirmLeave: async () => true },
              'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error-box', Field: 'field' },
              'TrialControls.jsx': { Issues: () => null },
              'WorkbenchFormat.js': { number: String },
              'WorkbenchTerms.js': {
                handler: '经办人',
                plan_impact_color_tiers: { red: '新增超期', orange: '超期加剧', yellow: '顺延或换设备', green: '无变化或提前', neutral: '不可比或待排齐' },
                trial_source_label: id => id.kind === 'official' ? id.display_name + ' · v' + id.version : id.display_name,
              },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const State = w.__wbRuntime.getModule('TrialAdoptionState.js');
          const Controls = w.__wbRuntime.getModule('TrialAdoptionControls.jsx');
          let disabled = false, session;
          const render = () => { session = hooks.render(() => State.useSession({ data, disabled, onAdopted() { disabled = true; } })); };
          render();
          assert.equal(lastDirty, false);
          // R3 MINOR 7: another tab mutating WorkbenchHandlerMemory must NOT flip clean dialog to dirty
          storedOperator = '李四';
          render();
          assert.equal(lastDirty, false, 'R3 MINOR 7: the opening value read once prevents cross-tab localStorage flip');
          await session.inspect(); render();
          session.change({ reason: '保留原因', declared_operator: '张三' }); render();
          await session.submit(); render();
          assert.equal(session.preview, null, 'B2: 409 conflict clears stale preview');
          assert.equal(session.draft.reason, '保留原因', 'B2: draft reason is preserved');
          assert.equal(session.error.conflicts.length, 1);

          adoptBehavior = 'ok';
          await session.inspect(); render();
          await session.submit(); render(); render();
          // Parent refresh toggled disabled=true -> live preview cleared by effect, committedPreview preserved!
          assert.equal(session.preview, null, 'Live preview cleared on parent refresh');
          assert.strictEqual(session.committedPreview, previewVal, 'B3: committedPreview frozen across refresh');
          const expand = n => !n || typeof n !== 'object' ? n : Array.isArray(n) ? n.map(expand) : typeof n.type === 'function' ? expand(n.type(n.props)) : { ...n, props: { ...n.props, children: expand(n.props.children) } };
          const dialogStr = JSON.stringify(expand(hooks.render(() => Controls.Dialog({ session, baseIdentity: data.base_identity, name: '试调1', tasks: [], unplannedOperations: [], closedOutOperations: [], onNavigate() {} }))));
          assert(dialogStr.includes('完整试调方案共 10 道工序，写入新正式计划 8 道工序'), 'B3: result dialog renders excluded-closed-out count from committedPreview');
          assert(dialogStr.includes('批次影响对比来源') && dialogStr.includes('正式采用方案 · v2') && dialogStr.includes('这次预检核对的正式计划'), 'R2-A2: result dialog renders comparison source from baseIdentity');
          const candDialogStr = JSON.stringify(expand(hooks.render(() => Controls.Dialog({ session, baseIdentity: { kind: 'candidate', candidate_ref: ref(24), display_name: '候选方案 1', completeness: 'complete' }, name: '试调1', tasks: [], unplannedOperations: [], closedOutOperations: [], onNavigate() {} }))));
          assert(candDialogStr.includes('批次影响对比来源') && candDialogStr.includes('排产候选《候选方案 1》') && candDialogStr.includes('这次预检核对的正式计划'), 'R2-A2: candidate-root result dialog renders candidate comparison source');
        }

        // 4. B6: ResourceMaterialActions keeps dirty guard true during command.busy.
        {
          const hooks = createHooks();
          const guards = [];
          const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'ResourceMaterialActions.jsx'].map(readSrc), check_combined: false });
          const busyCommand = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, abandon() {}, stale: false, intent: null, result: null, error: null, reset: () => true, runRefresh: fn => fn() });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Set, AbortController, DOMException, React: hooks.React,
            __wbStubs: {
              'shared/session/command-session.js': { useCommand: () => busyCommand },
              'resource-api.js': { forNamespace: () => ({}) },
              'shared/session/query.js': { useQuery: () => ({ result: null, error: null, loading: false, reloadAndWait: async () => null }), useSnapshotTicket: snap => ({ markStale() {}, withFresh: fn => fn(snap) }) },
              'ResourceMaterialContract.js': { kind: 'material', label: '物料', paths: { bulk: 'x' }, requestBody: () => ({}) },
              'ResourceControls.jsx': { Button: 'button', Modal: 'modal', Icon: 'icon', ErrorBox: 'error', Issues: 'issues' },
              'ResourceForms.jsx': { Feedback: 'feedback' },
              'ResourceMaterialPreview.jsx': 'preview',
              'WorkbenchGuards.js': { useDirtyGuard: opts => { guards.push(opts.dirty); return 'g'; }, confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String },
              'WorkbenchTerms.js': { download_started: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { ResourceMaterialActions } = w.__wbRuntime.getModule('ResourceMaterialActions.jsx');
          // 批量删除不经宿主的写后读结算，窗口照常收宿主的结算对象：交空闲态。
          const props = { mode: 'bulk', request: { scope: {}, refs: [ref(1)] }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {}, onCommitted() {} };
          const flow = hooks.render(() => { const el = ResourceMaterialActions(props); return el.type(el.props); });
          const findBtn = n => !n || typeof n !== 'object' ? null : Array.isArray(n) ? n.map(findBtn).find(Boolean) : n.type === 'button' && n.props.children === '开始预检' ? n : findBtn(n.props && (n.props.footer || n.props.children));
          findBtn(flow).props.onClick();
          busyCommand.phase = 'sending'; busyCommand.busy = true;
          guards.length = 0;
          hooks.render(() => { const el = ResourceMaterialActions(props); return el.type(el.props); });
          assert.equal(guards.at(-1), true, 'B6: dirty guard must stay true while command.busy is sending');
          busyCommand.phase = 'done'; busyCommand.busy = false; busyCommand.intent = { request_key: 'material-' + 'a'.repeat(48) }; busyCommand.result = { data: { deleted_count: 1 } };
          hooks.render(() => { const el = ResourceMaterialActions(props); return el.type(el.props); });
          assert.equal(guards.at(-1), false, 'B6: dirty guard clears when command reaches done');
        }

        // 5. v52: FieldWorkspace.refreshSnapshot reads independently without calling read.reloadAndWait or closing opened task.
        {
          const hooks = createHooks();
          const readCalls = [];
          let reloadWaitCalls = 0, snapSeq = 1;
          let currentTasks = [{ task_ref: ref(30), operation_ref: ref(31) }];
          let capturedFilesProps = null;
          let capturedTableProps = null;
          const compiled = compile({ sources: ['FieldWorkspace.jsx'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, Map, Set, JSON, Promise, Error, React: hooks.React,
            __wbStubs: {
              'shared/session/command-session.js': { useCommand: () => commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, reset: () => true }) },
              'shared/session/query.js': {
                useQuery: () => ({
                  result: {
                    meta: { snapshot_ref: 'f'.repeat(32) },
                    data: { scope: { plan_ref: ref(32), query: 'Q' }, plan: { plan_ref: ref(32), display_name: 'P', is_current_official: true, version: 1 }, tasks: currentTasks, page: { number: 3, size: 20, total: 50, pages: 3 }, summary: {}, closed_out_batches: [] },
                  },
                  shown: null, loading: false, error: null,
                  reloadAndWait: async fn => { reloadWaitCalls++; return fn(null); },
                }),
              },
              'FieldControls.jsx': { Button: 'button', ErrorBox: 'error', Feedback: 'feedback' },
              'FieldAPI.js': {
                initial: ctx => ({ plan_ref: ctx.plan_ref, query: 'Q', page: 3, size: 20, task_ref: ctx.task_ref, operation_ref: ctx.operation_ref }),
                list: async input => {
                  readCalls.push(input);
                  return { meta: { snapshot_ref: ('S' + (++snapSeq)).padEnd(32, '0') }, data: { tasks: currentTasks } };
                },
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'g', confirmLeave: async () => true },
              'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: v => 'v' + v },
              'WorkbenchCaption.jsx': { useCaption() {} },
              'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ unlockSidebar() {} }) },
              'FieldDraftModel.js': { continuation: () => '' },
              'FieldFilters.jsx': 'filters',
              'FieldTable.jsx': props => { capturedTableProps = props; return null; },
              'ResourceControls.jsx': { Pager: 'pager' },
              'FieldDetail.jsx': 'detail',
              'FieldFiles.jsx': props => { capturedFilesProps = props; return null; },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { FieldWorkspace } = w.__wbRuntime.getModule('FieldWorkspace.jsx');
          const findBtn = (n, label) => !n || typeof n !== 'object' ? null : Array.isArray(n) ? n.map(c => findBtn(c, label)).find(Boolean) : n.type === 'button' && n.props.children === label ? n : findBtn(n.props && n.props.children, label);
          const expandAll = n => { if (!n || typeof n !== 'object') return; if (Array.isArray(n)) { n.forEach(expandAll); return; } if (typeof n.type === 'function') { expandAll(n.type(n.props)); return; } if (n.props && n.props.children) expandAll(n.props.children); };
          const renderFW = () => { const t = hooks.render(() => FieldWorkspace({ initialContext: { plan_ref: ref(32), task_ref: ref(30), operation_ref: ref(31) }, onNavigate() {} })); expandAll(t); return t; };
          let t = renderFW();
          assert.equal(capturedTableProps.opened, ref(30));
          findBtn(t, '报工文件').props.onClick();
          renderFW();
          currentTasks = [{ task_ref: ref(39), operation_ref: ref(40) }];
          const freshSnap = await capturedFilesProps.onRefreshSnapshot({ plan_ref: ref(32), query: 'Q' });
          renderFW();
          assert.equal(freshSnap, 'S2'.padEnd(32, '0'));
          assert.equal(reloadWaitCalls, 0, 'v52: dialog refreshSnapshot must NOT call main list reloadAndWait');
          assert.equal(readCalls[0].page, 1);
          assert.equal(readCalls[0].task_ref, undefined);
          assert.equal(readCalls[0].operation_ref, undefined);
          assert.equal(readCalls[0].snapshot_ref, undefined);
          assert.equal(capturedTableProps.opened, ref(30), 'v52: independent snapshot refresh preserves opened task and page');
        }

        // 6. R3 MINOR 3 + R3 MINOR 4: BatchFiles on the host's list ticket (real useSnapshotTicket) survives parent snapshot=null & failed refresh,
        //    and retries exportPreview+downloadExport when downloadExport throws snapshot_stale.
        {
          const hooks = createHooks();
          const importSnaps = [], exportSnaps = [], savedFiles = [], sheetDownloads = [], closedNotices = [];
          let refreshCount = 0, importStaleOnce = false, exportStaleOnce = false, downloadStaleOnce = false, failRefreshOnce = false, undeletable = false, previewExpiresAt = new Date(Date.now() + 15 * 60 * 1000).toISOString();
          const cmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, abandon() {}, runRefresh: fn => fn(), clearRejection: () => { cmd.phase = 'idle'; cmd.stale = false; cmd.revoked = false; return true; } });
          const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/session/query.js', 'shared/ui/file-input.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchFiles.jsx'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Error, AbortController, DOMException, setTimeout: () => 0, clearTimeout() {}, React: hooks.React,
            __wbStubs: {
              'BatchContract.js': { fields: [] },
              'BatchAPI.js': {
                importPreview: async (_f, _m, _s, snap) => {
                  importSnaps.push(snap);
                  if (importStaleOnce) { importStaleOnce = false; throw Object.assign(new Error('旧快照'), { code: 'snapshot_stale', status: 409 }); }
                  // 整批替换时库里删不掉的批次是文档级问题项：上传的行全过也要给问题清单。整批不能提交时不签确认票，write_context 为 null，顶层 expires_at 仍有值。
                  const deleted = undeletable ? [{ entity_ref: 'b'.repeat(48), before: { ref: 'b'.repeat(48), business_code: 'B1', operation_count: 1, material_requirement_count: 0 },
                    errors: ['这个批次在当前正式计划里，请先在批次详情点「从当前计划撤出」，再删除、改数量、拆批或更新工序。'] }] : [];
                  return { data: { preview_ref: 'p'.repeat(32), can_confirm: !undeletable, count: 1, rows: [], deleted, warnings: [], expires_at: previewExpiresAt,
                    write_context: undeletable ? null : { write_token: 'w'.repeat(32), expires_at: previewExpiresAt, capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] } } };
                },
                exportPreview: async (_sel, scope) => {
                  exportSnaps.push(scope.snapshot_ref);
                  if (exportStaleOnce) { exportStaleOnce = false; throw Object.assign(new Error('旧快照'), { code: 'snapshot_stale', status: 409 }); }
                  return { data: { export_ref: 'e'.repeat(32), count: 2 } };
                },
                downloadExport: async () => {
                  if (downloadStaleOnce) { downloadStaleOnce = false; throw Object.assign(new Error('导出票已过期'), { code: 'snapshot_stale', status: 409 }); }
                  return { filename: 'batches.xlsx', blob: {} };
                },
              },
              'WorkbenchTerms.js': { download_started: n => '已下载 ' + n },
              'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error', Issues: 'issues', Icon: 'icon', Field: 'field' },
              'shared/network/transport.js': {
                saveBlob: name => savedFiles.push(name), types: { csv: 'text/csv' },
                download: async (path, query, options) => { sheetDownloads.push([path, query.preview_ref, options.types]); return { filename: '批次导入问题.csv', blob: {} }; },
              },
              'BatchControls.jsx': { display: String, rawDateEntry: () => null, rawDateEntries: () => null },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'g', confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String },
              'ResourceForms.jsx': { Feedback: 'feedback' },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { BatchFiles } = w.__wbRuntime.getModule('BatchFiles.jsx');
          const { useSnapshotTicket } = w.__wbRuntime.getModule('shared/session/query.js');
          const findAll = (n, pred, out = []) => {
            if (!n || typeof n !== 'object') return out;
            if (Array.isArray(n)) { n.forEach(c => findAll(c, pred, out)); return out; }
            if (typeof n.type === 'function') { findAll(n.type(n.props), pred, out); return out; }
            if (pred(n)) out.push(n);
            if (n.props) { findAll(n.props.footer, pred, out); findAll(n.props.children, pred, out); }
            return out;
          };
          let currentSnap = 'snap-1';
          const renderBF = (mode = 'import') => hooks.render(() => BatchFiles({
            mode, scope: { query: '' }, selected: [],
            ticket: useSnapshotTicket(currentSnap, async () => {
              if (failRefreshOnce) { failRefreshOnce = false; throw new Error('temporary refresh fail'); }
              return 'snap-' + (++refreshCount + 1);
            }),
            command: cmd, onClose() {}, onCommitted() {},
          }));
          let tree = renderBF('import');
          findAll(tree, n => n.type === 'input' && n.props.type === 'file')[0].props.onChange({ target: { files: [{ name: 'b.xlsx', size: 10 }], value: '' } });
          await Promise.resolve();
          tree = renderBF('import');
          importStaleOnce = true;
          await findAll(tree, n => n.type === 'button' && n.props.children === '开始预检')[0].props.onClick();
          tree = renderBF('import');
          assert.deepEqual(importSnaps, ['snap-1', 'snap-2'], 'MINOR 7: importPreview retries once with fresh snapshot on snapshot_stale');
          // R3 MINOR 3: parent snapshot becomes null -> first refresh fails -> second click retries refresh and recovers
          currentSnap = null;
          failRefreshOnce = true;
          tree = renderBF('import');
          await findAll(tree, n => n.type === 'button' && n.props.children === '重新预检')[0].props.onClick();
          tree = renderBF('import');
          await findAll(tree, n => n.type === 'button' && n.props.children === '重新预检')[0].props.onClick();
          assert.equal(importSnaps.at(-1), 'snap-3', 'R3 MINOR 3 + B4: failed refresh preserves published preview (button stays 重新预检) and next click recovers');
          assert.equal(findAll(tree, n => n.type === 'button' && n.props.children === '下载问题清单').length, 0, 'T6.2: a preview without problem items offers no problem sheet');
          undeletable = true;
          await findAll(tree, n => n.type === 'button' && n.props.children === '重新预检')[0].props.onClick();
          tree = renderBF('import');
          await findAll(tree, n => n.type === 'button' && n.props.children === '下载问题清单')[0].props.onClick();
          assert.equal(JSON.stringify(sheetDownloads), JSON.stringify([['/api/workbench/v1/entities/batch/import-errors', 'p'.repeat(32), ['text/csv']]]),
            'T6.2: undeletable batches alone make a problem item; the sheet downloads by this preview');
          assert.deepEqual(savedFiles, ['批次导入问题.csv']);
          savedFiles.length = 0;
          // S9: 不可确认预检（write_context 为 null）顶层 expires_at 已过期时，下载问题清单按钮必须禁用且不发下载请求。
          previewExpiresAt = '2000-01-01T00:00:00';
          await findAll(tree, n => n.type === 'button' && n.props.children === '重新预检')[0].props.onClick();
          tree = renderBF('import');
          const expiredBtn = findAll(tree, n => n.type === 'button' && n.props.children === '下载问题清单')[0];
          assert.equal(expiredBtn.props.disabled, true, 'S9: expired top-level expires_at disables problem sheet button even when write_context is null');
          assert.equal(expiredBtn.props.reason, '当前预检已过期，请重新预检。');
          await expiredBtn.props.onClick();
          assert.equal(sheetDownloads.length, 1, 'S9: clicking expired problem sheet button sends no request');
          // R3 MINOR 4: second-step downloadExport throwing snapshot_stale retries exportPreview + downloadExport
          const expHooks = createHooks();
          w.React = expHooks.React;
          const expCmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, abandon() {}, runRefresh: fn => fn(), clearRejection: () => true });
          const renderExp = () => expHooks.render(() => BatchFiles({
            mode: 'export', scope: { query: '' }, selected: [],
            ticket: useSnapshotTicket('snap-10', async () => 'snap-11'),
            command: expCmd, onClose(notice) { closedNotices.push(notice); }, onCommitted() {},
          }));
          downloadStaleOnce = true;
          let expTree = renderExp();
          await findAll(expTree, n => n.type === 'button' && n.props.children === '下载批次清单')[0].props.onClick();
          assert.deepEqual(exportSnaps, ['snap-10', 'snap-11'], 'R3 MINOR 4: downloadExport 409 snapshot_stale retries full exportPreview + downloadExport');
          assert.deepEqual(savedFiles, ['batches.xlsx']);
          assert.equal(JSON.stringify(closedNotices), JSON.stringify([{ message: '已下载 batches.xlsx（共 2 条）', issues: [] }]),
            'T7.4: a saved batch export closes with the host notice counted by count');
        }

        // 7. MINOR 10 + RC-6: CalibrationAdoptionState clears preview on a confirmed non-field 409 and, on receipt, rereads the host once
        //    (onStageRefresh) and closes the dialog with a success notice.
        //    原因与经办人随确认送出：非字段的明确拒绝撤下预检，只有这两项的字段错误能就地改正。
        {
          const hooks = createHooks();
          const suggestion = { template_operation_ref: ref(40), template_revision: 1 };
          const detail = { suggestion };
          const previewVal = { suggestion, validation: { can_adopt: true, issues: [] }, write_context: { write_token: 'wt' } };
          let adoptErr = null, rereadCount = 0;
          const sent = [];
          const compiled = compile({ sources: ['shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'CalibrationAdoptionState.js'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, Set, AbortController, setImmediate, React: hooks.React,
            localStorage: { getItem: () => '张工', setItem() {} },
            __wbStubs: {
              'resource-contract.js': { fieldErrors: e => (e && Array.isArray(e.fields) ? e.fields : []), stale: () => false, createIntent: () => ({}) },
              'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-guard', confirmLeave: async () => true },
              'CalibrationAdoptionAPI.js': {
                binding: s => ({ ref: s.template_operation_ref }),
                preview: async () => previewVal,
                adopt: async (_preview, _token, values) => {
                  sent.push(values);
                  if (adoptErr) throw adoptErr;
                  return { ok: true, result: 'committed', receipt_ref: 'e'.repeat(32), data: { suggestion } };
                },
              },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { useSession } = w.__wbRuntime.getModule('CalibrationAdoptionState.js');
          let s;
          const render = () => { s = hooks.render(() => useSession({ selected: ref(40), detail, loading: false, stale: false, onStageRefresh: async () => { rereadCount++; return { inScope: true, commit: () => true }; } })); };
          render();
          s.openDialog(); render();
          await new Promise(r => setImmediate(r)); render();
          s.change({ reason: '核定原因', declared_operator: '张工' }); render();
          assert(s.preview, 'MINOR 10: 改填写不撤开窗时自动做的预检');
          adoptErr = Object.assign(new Error('已过期'), { status: 409, code: 'stale_write', confirmedUncommitted: true, fields: [] });
          await s.submit(); render();
          assert.equal(s.preview, null, 'MINOR 10: 409 rejection clears stale preview');
          assert.equal(s.draft.reason, '核定原因', 'MINOR 10: draft is preserved');
          assert.equal(s.error.status, 409, '撤下预检后照样显示这次拒绝');

          adoptErr = null;
          await s.inspect(); render();
          assert.equal(s.error, null, '重新预检发布新预检，结束上一笔采用拒绝的反馈');
          await s.submit(); render();
          // 确收后由写后读结算按回执重读：读取在下一轮微任务里发起，读回后再画一次。
          await new Promise(r => setImmediate(r)); render();
          assert.deepEqual(sent.map(v => ({ ...v })), [{ reason: '核定原因', declared_operator: '张工' }, { reason: '核定原因', declared_operator: '张工' }]);
          assert.equal(rereadCount, 1, 'RC-6: confirmed receipt rereads the host once');
          assert.equal(s.open, false, '重读落到页面就关窗');
          assert.equal(s.notice.receipt.receipt_ref, 'e'.repeat(32), '关窗后留下这次回执的成功提示');
          assert.equal(s.notice.leftScope, false, '模板仍在当前筛选里：提示不说离开筛选');
        }

        // 8. MINOR 11 + v52: RunJobPanel preserves preview + replays same requestKey on timeout, clears preview on confirmed 409.
        {
          const hooks = createHooks();
          const inputRef = '1'.repeat(32);
          const preflight = {
            input_ref: inputRef, normalized_input: { batch_refs: [ref(50)] },
            selected_batch_refs: [ref(50)], chassis_batch_refs: [], effective_batch_refs: [ref(50)],
            effective_config: {}, included_batches: [], excluded_batches: [], counts: { selected_tasks: 2 },
            run_options: { search_depth_tier: 'standard' }, blockers: [], warnings: [],
          };
          const previewVal = { input_ref: inputRef, write_context: { write_token: 'wt', capabilities: { 'scheduling.run': true }, blocked_reasons: [] }, warnings: [] };
          let capturedConf = null, startClick = null, acceptMode = 'timeout', previewMode = 'ok', keySeq = 0;
          const acceptKeys = [];
          const compiled = compile({ sources: ['shared/session/command-session.js', 'shared/session/preview-session.js', 'RunJobPanel.jsx'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, AbortController, setImmediate, React: hooks.React,
            __wbStubs: {
              'resource-contract.js': { fieldErrors: () => [], stale: () => false },
              'shared/network/transport.js': { requestKey: p => p + '-' + String(++keySeq).padStart(48, '0') },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'run-guard', clearOwner() {}, confirmLeave: async () => true },
              'RunJobAPI.js': {
                preview: async () => {
                  if (previewMode === 'fail') throw Object.assign(new Error('排产预检暂时读不出来'), { code: 'storage_failure', status: 500, confirmedUncommitted: false });
                  return previewVal;
                },
                accept: async (_ref, _wt, reqKey) => {
                  acceptKeys.push(reqKey);
                  if (acceptMode === 'timeout') throw Object.assign(new Error('请求超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
                  throw Object.assign(new Error('凭据已占用'), { code: 'input_already_used', status: 409, confirmedUncommitted: true });
                },
              },
              'PreflightControls.jsx': { Reasons: 'reasons' },
              'RunJobControls.jsx': {
                Button: props => { if (props.children === '核对并开始排产') startClick = props.onClick; return null; }, Scope: 'scope',
                Confirmation: props => { capturedConf = props; return null; },
              },
              'RunGenerationContract.js': { searchDepthTier: v => ['fast', 'standard', 'deep'].includes(v) },
              'WorkbenchReferences.jsx': { WorkbenchError: 'error' },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { RunJobPanel } = w.__wbRuntime.getModule('RunJobPanel.jsx');
          const expandAll = n => { if (!n || typeof n !== 'object') return; if (Array.isArray(n)) { n.forEach(expandAll); return; } if (typeof n.type === 'function') { expandAll(n.type(n.props)); return; } if (n.props && n.props.children) expandAll(n.props.children); };
          const renderRJP = () => { const t = hooks.render(() => RunJobPanel({ preflight, preflightOwner: null, onRecheck: async () => ({ data: preflight, commit: () => true }), onNavigate() {} })); expandAll(t); return t; };
          renderRJP();
          await new Promise(resolve => setImmediate(resolve));
          renderRJP();
          assert.strictEqual(capturedConf, null, 'Mount does not auto-open Confirmation');
          await startClick();
          await new Promise(resolve => setImmediate(resolve));
          renderRJP();
          assert.strictEqual(capturedConf.preview, previewVal);
          await capturedConf.onConfirm();
          renderRJP();
          assert.strictEqual(capturedConf.preview, previewVal, 'v52: timeout preserves preview for same-key replay');
          acceptMode = 'conflict';
          await capturedConf.onConfirm();
          renderRJP();
          assert.equal(acceptKeys[0], acceptKeys[1], 'v52: timeout retry reuses identical request_key');
          assert.equal(capturedConf.preview, null, 'MINOR 11: confirmed HTTP 409 clears stale preview while keeping confirmation modal open');
          assert.equal(capturedConf.error.status, 409);
          // 重新核对：本次读取错误优先于上一笔提交错误显示；新预检发布才结束这笔提交失败。
          previewMode = 'fail';
          await capturedConf.onRetry();
          renderRJP();
          assert.equal(capturedConf.error.status, 500, '重新核对失败：显示本次读取错误，不被上一笔提交错误盖住');
          previewMode = 'ok';
          await capturedConf.onRetry();
          renderRJP();
          assert.strictEqual(capturedConf.preview, previewVal, '重新核对成功：发布新预检');
          assert.equal(capturedConf.error, null, '新预检发布结束上一笔提交失败');
        }

        // 9. MINOR 12 + OD-R2-8: DashboardHandling registers dirty guard, confirms leave on close, clears rejection, and omits request_key.
        {
          const hooks = createHooks();
          const guardStates = [];
          let allowLeave = false, confirmCalls = 0, closed = 0, cleared = 0;
          const compiled = compile({ sources: ['shared/session/write-basis.js', 'DashboardHandling.jsx'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, React: hooks.React,
            __wbStubs: {
              'DashboardContract.js': { fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'], statuses: { new: '待分析', following: '跟进中' }, labels: { status: '处置状态', owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明', evidence_ref: '已核验附件编号' }, scope: v => ({ ...v }), list: async () => ({ meta: { snapshot_ref: 's'.repeat(32) }, data: { items: [], checked_item: null } }), detail: async () => ({ data: { item: null } }), check() {} },
              'DashboardPanels.jsx': { Facts: 'facts', Risk: 'risk', Status: 'status' },
              'ResourceControls.jsx': { Button: 'button', Modal: 'modal', ErrorBox: 'error' },
              'WorkbenchGuards.js': {
                useDirtyGuard: opts => { guardStates.push(opts.dirty); return 'dash-guard'; },
                confirmLeave: async () => { confirmCalls++; return allowLeave; },
              },
              'WorkbenchTerms.js': { outcomes: { done: (a, b) => a + b } },
              'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { DashboardHandling } = w.__wbRuntime.getModule('DashboardHandling.jsx');
          const WB = w.__wbRuntime.getModule('shared/session/write-basis.js');
          const item = { item_ref: ref(60), subject: '风险1', handling: { status: 'new' }, allowed_transitions: ['new', 'following'],
            transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
            risk: {}, write_context: { capabilities: { transition: true } } };
          const cmd = { saved: null, busy: false, error: null, ledger: WB.createBasisLedger(), submit: async () => {}, clearRejection: () => { cleared++; } };
          const itemRead = { data: { item } };
          const findAll = (n, pred, out = []) => {
            if (!n || typeof n !== 'object') return out;
            if (Array.isArray(n)) { n.forEach(c => findAll(c, pred, out)); return out; }
            if (typeof n.type === 'function') { findAll(n.type(n.props), pred, out); return out; }
            if (pred(n)) out.push(n);
            if (n.props) { findAll(n.props.footer, pred, out); findAll(n.props.children, pred, out); }
            return out;
          };
          // 写后读结算只在有确收回执后才会进行：未保存时宿主交空闲态，确收后才可能处在读回中。
          const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
          const renderDH = (settlement = idleSettlement) => hooks.render(() => DashboardHandling({ basis: WB.useWriteBasis(cmd.ledger, itemRead), command: cmd, onClose: () => { closed++; }, settlement }));
          let tree = renderDH();
          assert.equal(guardStates.at(-1), false, 'Pristine handling draft is not dirty');
          assert.equal(tree.props.guardOwner, 'dash-guard');
          findAll(tree, n => n.type === 'input' && n.props['aria-label'] === '责任人')[0].props.onChange({ target: { value: '王工' } });
          tree = renderDH();
          assert.equal(guardStates.at(-1), true, 'MINOR 12: edited handling draft activates dirty guard');
          await findAll(tree, n => n.type === 'button' && n.props.children === '关闭')[0].props.onClick();
          assert.equal(confirmCalls, 1);
          assert.equal(closed, 0, 'Canceling confirmLeave keeps dialog open');
          allowLeave = true;
          await findAll(tree, n => n.type === 'button' && n.props.children === '关闭')[0].props.onClick();
          assert.equal(closed, 1, 'Confirming leave closes dialog');
          assert.ok(cleared >= 1, 'MINOR 12: closing clears rejection');
          // Receipt renders only 结果编号, never 操作编号
          cmd.saved = { subject: '风险1', receipt: { result: 'committed', receipt_ref: 'a'.repeat(32), data: { handling: { status: 'following' } } } };
          // 确收后值班台读回进行中：关闭入口全部锁住，点了也不关窗。
          tree = renderDH({ loading: true, done: false, error: null, retry() {}, dismiss: () => false });
          const readingClose = findAll(tree, n => n.type === 'button' && n.props.children === '关闭')[0];
          assert.equal(readingClose.props.disabled, true, '读回值班台期间关闭按钮锁住');
          assert.equal(tree.props.locked, true, '读回值班台期间弹窗本身锁住关闭');
          await readingClose.props.onClick();
          assert.equal(closed, 1, '读回值班台期间点关闭不关窗');
          tree = renderDH();
          assert.equal(guardStates.at(-1), false, 'Saved state clears dirty guard');
          const expand = n => !n || typeof n !== 'object' ? n : Array.isArray(n) ? n.map(expand) : typeof n.type === 'function' ? expand(n.type(n.props)) : { ...n, props: { ...n.props, children: expand(n.props.children) } };
          const receiptStr = JSON.stringify(expand(tree));
          assert(!receiptStr.includes('操作编号') && receiptStr.includes('结果编号'));
          // R3 MINOR 8: reopen textarea locks during command.busy
          const closedItem = { ...item, handling: { status: 'closed' }, allowed_transitions: ['closed', 'following'],
            transition_rules: { reopen: { required_fields: ['reason'] }, transitions: {} },
            write_context: { capabilities: { reopen: true } } };
          const reopenHooks = createHooks();
          w.React = reopenHooks.React;
          const reopenCmd = { saved: null, busy: true, error: null, ledger: WB.createBasisLedger(), submit: async () => {}, clearRejection() {} };
          const closedRead = { data: { item: closedItem } };
          const reopenTree = reopenHooks.render(() => DashboardHandling({ basis: WB.useWriteBasis(reopenCmd.ledger, closedRead), command: reopenCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } }));
          const reopenArea = findAll(reopenTree, n => n.type === 'textarea' && n.props['aria-label'] === '重开原因')[0];
          assert.equal(reopenArea.props.disabled, true, 'R3 MINOR 8: reopen textarea must lock during command.busy');
        }

        // 10. MINOR 13: OutsourcingWorkspace clears rejection on transitions.
        {
          const hooks = createHooks();
          let clears = 0, editorProps = null;
          const cmd = { phase: 'idle', result: null, busy: false, error: new Error('stale'), clearRejection: () => { clears++; }, reset: () => true };
          const compiled = compile({ sources: ['OutsourcingWorkspace.jsx'].map(readSrc), check_combined: false });
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, JSON, Promise, Error, React: hooks.React,
            __wbStubs: {
              'OutsourcingContract.js': { states: { in_transit: '在途' }, read: async () => ({}), command: async () => ({}) },
              'shared/session/command-session.js': { useCommand: () => cmd },
              'OutsourcingControls.jsx': {
                value: String, when: String, Pager: 'pager', Target: 'target', Facts: 'facts',
                Editor: props => { editorProps = props; return null; },
              },
              'ResourceControls.jsx': { Button: 'button', ErrorBox: 'error', Issues: 'issues', EmptyState: 'empty' },
              'WorkbenchTerms.js': { data_as_of: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
              'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ consumeEntry() {} }) },
              'shared/session/query.js': { useQuery: () => ({ result: { meta: { as_of: '2026-10-10T08:00:00' }, data: { items: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }, shown: { meta: { as_of: '2026-10-10T08:00:00' }, data: { items: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }, loading: false, error: null, reload() {} }) },
            },
          });
          w.window = w;
          for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const { Content } = w.__wbRuntime.getModule('OutsourcingWorkspace.jsx');
          const findBtn = (n, label) => !n || typeof n !== 'object' ? null : Array.isArray(n) ? n.map(c => findBtn(c, label)).find(Boolean) : n.type === 'button' && n.props.children === label ? n : findBtn(n.props && n.props.children, label);
          const expandAll = n => { if (!n || typeof n !== 'object') return; if (Array.isArray(n)) { n.forEach(expandAll); return; } if (typeof n.type === 'function') { expandAll(n.type(n.props)); return; } if (n.props && n.props.children) expandAll(n.props.children); };
          const renderOW = () => { const t = hooks.render(() => Content({})); expandAll(t); return t; };
          let t = renderOW();
          findBtn(t, '新增外协登记').props.onClick();
          renderOW();
          assert.equal(clears, 1, 'MINOR 13: opening create dialog clears stale rejection');
          editorProps.onClose();
          renderOW();
          assert.equal(clears, 2, 'MINOR 13: closing editor clears stale rejection');
          findBtn(t, '新增外协登记').props.onClick();
          renderOW();
          editorProps.onOpen(ref(70));
          renderOW();
          assert.equal(clears, 4, 'MINOR 13: switching to existing record clears stale rejection');
        }

        // 11. v52: shared commandReceipt, SystemRestorePanel single lookupJob + tri-state attribution, and useCommand same-key replay vs confirmed revocation.
        {
          const kitCompiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/command-session.js'].map(readSrc), check_combined: false });
          const hooks = createHooks();
          let keyCounter = 0;
          const w = vm.createContext({
            console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error, React: hooks.React,
            __wbStubs: {
              'resource-contract.js': {
                fieldErrors: e => (e && Array.isArray(e.fields) ? e.fields : []),
                stale: e => Boolean(e && ['stale_write', 'snapshot_stale'].includes(e.code)),
              },
              'shared/network/transport.js': { requestKey: p => p + '-' + String(++keyCounter).padStart(48, '0') },
            },
          });
          w.window = w;
          for (const out of kitCompiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
          const kit = w.__wbRuntime.getModule('shared/contract/kit.js');
          const S = w.__wbRuntime.getModule('shared/session/command-session.js');
          const validReceipt = { ok: true, result: 'committed', receipt_ref: 'a'.repeat(32), data: { id: 1 } };
          assert.strictEqual(kit.commandReceipt(validReceipt, ['committed', 'unchanged']), validReceipt);
          assert.throws(() => kit.commandReceipt({ ...validReceipt, receipt_ref: 'short' }, ['committed', 'unchanged']));

          const calls = [];
          let outcome = 'timeout';
          const api = {
            command: async (_k, _a, _r, body) => {
              calls.push(body);
              if (outcome === 'timeout') throw Object.assign(new Error('timeout'), { code: 'timeout', status: null, confirmedUncommitted: false });
              if (outcome === 'conflict') throw Object.assign(new Error('stale'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] });
              return validReceipt;
            },
          };
          let cmd;
          const renderCmd = () => { cmd = hooks.render(() => S.useCommand(api)); };
          renderCmd();
          await cmd.submit('batch', 'update', ref(1), { write_token: 'wt-1' }, { quantity: 5 });
          renderCmd();
          assert.equal(cmd.unconfirmed, true);
          assert.equal(cmd.revoked, false);
          outcome = 'ok';
          await cmd.submit('batch', 'update', ref(1), { write_token: 'wt-2' }, { quantity: 5 });
          renderCmd();
          assert.equal(calls[0].request_key, calls[1].request_key, 'useCommand timeout retry reuses exact request_key');
          assert.equal(calls[0].write_token, calls[1].write_token, 'useCommand timeout retry reuses original write_token');
          assert.equal(cmd.phase, 'done');
          cmd.reset(); renderCmd();
          outcome = 'conflict';
          await cmd.submit('batch', 'update', ref(1), { write_token: 'wt-3' }, { quantity: 6 });
          renderCmd();
          assert.equal(cmd.revoked, true, 'Confirmed non-field 409 sets revoked=true');
          assert.equal(cmd.unconfirmed, false);

          // SystemRestorePanel single lookupJob (no trailing inspectHost) & tri-state attribution
          const rpHooks = createHooks();
          const rpCompiled = compile({ sources: ['SystemRestoreStatus.js', 'SystemRestorePanel.jsx'].map(readSrc), check_combined: false });
          let inspectCalls = 0, syncCalls = 0;
          const jobRef = '9'.repeat(32);
          const op = { job_ref: jobRef, action: 'restore', state: 'succeeded', state_label: '已完成', terminal: true, code: 'restored', message: '完成', filename: 'bk.db', protection_filename: 'prot.db', database_origin: 'selected_backup', action_origin: '来自所选备份', audit_persisted: true, updated_at: '2026-10-10T08:05:00', history: [], source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' }, source_facts: [{ label: '所选备份文件', value: '文件信息未变' }] };
          const rpCtx = vm.createContext({
            console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error, AbortController, URLSearchParams, React: rpHooks.React,
            ReactDOM: { createPortal: x => x }, document: { body: {}, activeElement: null, getElementById: () => null },
            location: { href: 'http://127.0.0.1:8080/workbench', search: '' },
            history: { state: null, replaceState() {} },
            addEventListener() {}, removeEventListener() {},
            __wbStubs: {
              'SystemMaintenanceAPI.js': {
                lookupJob: async () => ({ kind: 'file_operation', operation: op, host: { state: 'restart_required', restart_required: true, operations_available: false, job_ref: null } }),
              },
              'SystemMaintenanceControls.jsx': { Button: 'button', ErrorBox: 'error', ResultCard: props => ({ type: 'result-card', props }) },
              'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
              'WorkbenchFormat.js': { dateTime: String },
              'WorkbenchTerms.js': { outcomes: {} },
            },
          });
          rpCtx.window = rpCtx;
          for (const out of rpCompiled.outputs) vm.runInContext(out.code, rpCtx, { filename: out.path });
          const { SystemRestorePanel } = rpCtx.__wbRuntime.getModule('SystemRestorePanel.jsx');
          const rpCmd = {
            host: { state: 'restart_required', restart_required: true, operations_available: false, job_ref: null },
            busy: false, result: null,
            inspectHost: async () => { inspectCalls++; },
            syncLookup: () => { syncCalls++; },
          };
          const renderRP = () => rpHooks.render(() => SystemRestorePanel({ command: rpCmd, theme: 'light', onSetTheme() {} }));
          const findAllRP = (n, pred, out = []) => {
            if (!n || typeof n !== 'object') return out;
            if (Array.isArray(n)) { n.forEach(c => findAllRP(c, pred, out)); return out; }
            if (pred(n)) out.push(n);
            if (n.props) findAllRP(n.props.children, pred, out);
            return out;
          };
          let rpTree = renderRP();
          findAllRP(rpTree, n => n.type === 'input' && n.props.type !== 'radio')[0].props.onChange({ target: { value: jobRef } });
          rpTree = renderRP();
          await findAllRP(rpTree, n => n.type === 'form')[0].props.onSubmit({ preventDefault() {} });
          rpTree = renderRP();
          assert.equal(inspectCalls, 0, 'R3 MINOR 2: lookupJob must NOT issue a trailing inspectHost');
          assert.equal(syncCalls, 1, 'R3 MINOR 2: lookupJob syncs value to workspace atomically');
          const rpStr = JSON.stringify(rpTree);
          assert(rpStr.includes('当前归属待确认'), 'R3 MINOR 2: stopped host with null job_ref shows unconfirmed attribution instead of mislabeling as history');
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_report_api_sorts_match_backend_columns():
    from core.services.workbench.report.columns import DEFAULT_REPORT_TOPIC, REPORT_TOPICS

    report = _run_node(
        r"""
        'use strict';
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const compiled = compile({
          sources: [{ path: 'ReportAPI.js', code: fs.readFileSync(path.join(appDir, 'ReportAPI.js'), 'utf8') }],
          check_combined: false,
        });
        const w = vm.createContext({
          Object, Array, String, Number, Boolean, RegExp, JSON,
          __wbStubs: { 'shared/network/transport.js': { types: {} } },
        });
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
        const ReportAPI = w.__wbRuntime.getModule('ReportAPI.js');
        const defaultSorts = Object.fromEntries(ReportAPI.topics.map(t => [t, ReportAPI.table({}, t).sort]));
        console.log(JSON.stringify({
          topics: ReportAPI.topics,
          topicLabels: ReportAPI.topicLabels,
          sorts: ReportAPI.sorts,
          defaultSorts,
          defaultTopic: ReportAPI.table({}).topic,
        }));
        """
    )
    assert report["defaultTopic"] == DEFAULT_REPORT_TOPIC
    assert report["topics"] == list(REPORT_TOPICS.keys())
    for topic, spec in REPORT_TOPICS.items():
        assert report["topicLabels"][topic] == spec.title
        assert report["sorts"][topic] == list(spec.sorts)
        assert report["defaultSorts"][topic] == spec.sorts[0]


def test_v52_r4_react18_snapshot_ticket_and_frontend_contracts():
    """Real React 18 mount + trigger preflight (B1) and all v52 R4 frontend regressions."""
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');
        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = rel => ({ path: rel, code: fs.readFileSync(path.join(appDir, rel), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = ch => ch.repeat(32);

        function createMinimalDocument() {
          const listeners = new Map();
          const listenersOf = t => listeners.get(t) || listeners.set(t, new Set()).get(t);
          const doc = {
            nodeType: 9, nodeName: '#document',
            addEventListener: (t, fn) => listenersOf(t).add(fn),
            removeEventListener: (t, fn) => listenersOf(t).delete(fn),
          };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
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
              this.childNodes.splice(this.childNodes.indexOf(child), 1);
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
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: {}, namespaceURI: ns, _disabled: false });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get options() { return this.childNodes.filter(c => c.nodeName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            addEventListener() {} removeEventListener() {}
            focus() { doc.activeElement = this; }
          }
          const all = n => [n, ...n.childNodes.flatMap(all)];
          Object.assign(doc, {
            contains: n => Node.prototype.contains.call(doc, n),
            createElement: t => new Element(t),
            createElementNS: (ns, t) => new Element(t, ns),
            createTextNode: v => Object.assign(new Node(3, '#text'), { nodeValue: String(v) }),
            all: () => all(doc.documentElement),
            find: pred => all(doc.documentElement).find(n => n.nodeType === 1 && pred(n)),
            findAll: pred => all(doc.documentElement).filter(n => n.nodeType === 1 && pred(n)),
          });
          doc.documentElement = new Element('html'); doc.documentElement.parentNode = doc;
          doc.body = doc.documentElement.appendChild(new Element('body')); doc.activeElement = doc.body;
          return doc;
        }

        function createReact18Sandbox(stubs) {
          const document = createMinimalDocument();
          const ctx = vm.createContext({
            document, navigator: { userAgent: 'node' }, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            MessageChannel, performance, console, AbortController, DOMException, URLSearchParams,
            HTMLIFrameElement: class {},
            addEventListener() {}, removeEventListener() {},
            __wbStubs: stubs,
          });
          ctx.window = ctx; ctx.self = ctx;
          for (const name of ['react-18.3.1.production.min.js', 'react-dom-18.3.1.production.min.js']) {
            vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor', name), 'utf8'), ctx);
          }
          const handlers = node => node[Object.keys(node).find(k => k.startsWith('__reactProps$'))];
          const click = node => ctx.ReactDOM.flushSync(() => handlers(node).onClick({ currentTarget: node, target: node, preventDefault() {} }));
          const change = (node, event) => ctx.ReactDOM.flushSync(() => handlers(node).onChange(event));
          const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
          return { ctx, document, click, change, handlers, turns };
        }

        function simpleControlsStub(R) {
          return {
            Button: ({ children, onClick, disabled, reason, busy, ...rest }) => R.createElement('button', {
              type: rest.type || 'button',
              disabled: Boolean(disabled || reason),
              'data-reason': reason || '',
              'data-busy': busy ? 'true' : 'false',
              onClick: () => { if (!disabled && !reason && onClick) onClick(); },
            }, children),
            Modal: ({ title, children, footer, onClose }) => R.createElement('div', { 'data-modal': title },
              R.createElement('button', { 'data-close': 'modal', onClick: () => onClose && onClose() }, 'X'),
              children,
              R.createElement('div', { 'data-footer': 'true' }, footer)
            ),
            ErrorBox: ({ error }) => error ? R.createElement('div', { role: 'alert' }, error.message || String(error)) : null,
            Issues: () => null,
            Icon: () => null,
            Field: ({ label, children }) => R.createElement('label', null, label, children),
            FieldCell: ({ children }) => children,
            EmptyState: ({ title }) => R.createElement('div', null, title),
            Pager: () => null,
            Search: () => null,
            focusFirstInvalid: () => false,
          };
        }

        (async () => {
          // 1. B1 + M1 + M5 + m10 (REAL React 18, REAL useQuery, REAL useSnapshotTicket, REAL useCommand):
          // ProcessFileActions, ProcessCollectionActions, ResourceMaterialActions zero duplicate requests & zero self-abort.
          {
            const filePreviewCalls = [], bulkPreviewCalls = [], listCalls = [], downloadCalls = [], savedFiles = [], closed = [];
            let downloadStaleOnce = true, previewFailAfter = Infinity, previewSeq = 0;
            const guardAllow = { allow: false, calls: 0 };
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const controls = simpleControlsStub(R);
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': controls,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceMaterialPreview.jsx': () => null,
              'ProcessFilePreview.jsx': { ProcessFilePreview: () => null, ProcessFileReceipt: () => null },
              'ProcessActionPreview.jsx': () => null,
              'WorkbenchFormat.js': { number: String, dateTime: String },
              'WorkbenchTerms.js': { download_started: n => '已下载 ' + n, refresh_latest: '刷新最新资料', accept_latest: '接受最新资料' },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null, errorText: e => e.message },
              'WorkbenchGuards.js': {
                useDirtyGuard: () => 'g1',
                confirmLeave: async () => { guardAllow.calls++; return guardAllow.allow; },
              },
              'shared/network/transport.js': {
                types: { xlsx: 'application/xlsx', csv: 'text/csv' },
                requestKey: p => p + '-' + 'a'.repeat(48),
                saveBlob: name => savedFiles.push(name),
              },
              'ProcessContract.js': {
                list: v => v,
                detail: v => v,
              },
              'ProcessActionContract.js': {
                deleteBody: req => ({ snapshot_ref: req.snapshot_ref, refs: req.refs, page_size: req.page_size, scope: req.scope }),
                blocked: res => (!res ? '请先完成预检。' : ''),
                createReason: () => '',
              },
              'ProcessFileContract.js': {
                exportBody: (req, sel, fmt) => ({ snapshot_ref: req.snapshot_ref, selection: sel, format: fmt }),
                exportPreview: v => v,
                preview: v => v,
                confirmInput: () => ({}),
                receipt: v => v.data,
              },
              'ProcessAPI.js': {
                list: async (_kind, scope, signal) => {
                  listCalls.push({ scope, aborted: signal ? signal.aborted : null, hasSignal: Boolean(signal) });
                  return { meta: { snapshot_ref: tok('s') }, data: { entities: [] } };
                },
                detail: async (_kind, _ref, signal) => ({ meta: { snapshot_ref: tok('d') }, data: {} }),
                filePreview: async (_kind, _mode, body, signal) => {
                  previewSeq++;
                  filePreviewCalls.push({ body, signal });
                  if (previewSeq > previewFailAfter) throw Object.assign(new Error('重检失败'), { code: 'internal_error' });
                  return { data: { export_ref: tok('e'), format: 'xlsx', part_count: 2, row_count: 5, expires_at: new Date(Date.now() + 600000).toISOString() }, warnings: [] };
                },
                fileDownload: async (_kind, _tpl, _scope, signal) => {
                  downloadCalls.push({ signal });
                  if (downloadStaleOnce) {
                    downloadStaleOnce = false;
                    throw Object.assign(new Error('导出票已过期'), { code: 'snapshot_stale', status: 409 });
                  }
                  return { filename: 'route.xlsx', contentType: 'application/xlsx', blob: {} };
                },
                bulkPreview: async (body, signal) => {
                  bulkPreviewCalls.push({ body, signal });
                  return {
                    data: {
                      preview_ref: tok('p'),
                      expires_at: new Date(Date.now() + 600000).toISOString(),
                      can_confirm: true,
                      summary: { rejected: 0 },
                      rows: [],
                      write_context: { write_token: tok('w'), capabilities: { 'process_bulk.confirm': true }, blocked_reasons: [] },
                    },
                    warnings: [],
                  };
                },
                command: async () => {
                  throw Object.assign(new Error('timeout'), { code: 'timeout', status: null, confirmedUncommitted: false });
                },
              },
              'resource-api.js': {
                forNamespace: () => ({
                  list: async (_kind, scope, signal) => {
                    listCalls.push({ resourceScope: scope, hasSignal: Boolean(signal) });
                    return { meta: { snapshot_ref: tok('r') }, data: {} };
                  },
                  preview: async (_path, body, signal) => {
                    bulkPreviewCalls.push({ resourceBody: body, signal });
                    return {
                      data: {
                        preview_ref: tok('m'),
                        operation: 'material.bulk_delete',
                        expires_at: '2000-01-01T00:00:00Z', // already expired for M5 test!
                        can_confirm: true,
                        summary: { rejected: 0 },
                        rows: [{ entity_ref: ref(1), requires_confirmation: false }],
                        write_context: { write_token: tok('w'), capabilities: { 'material.bulk_delete': true }, blocked_reasons: [] },
                      },
                      warnings: [],
                    };
                  },
                  command: async () => {
                    throw Object.assign(new Error('timeout'), { code: 'timeout', status: null, confirmedUncommitted: false });
                  },
                }),
              },
            };
            const compiled = compile({
              sources: [
                'shared/contract/kit.js',
                'resource-contract.js',
                'shared/session/query.js',
                'shared/session/command-session.js',
                'shared/ui/file-input.js',
                'shared/session/write-basis.js',
                'shared/session/useImportFlow.js',
                'shared/ui/ImportDialogShell.jsx',
                'ResourceMaterialContract.js',
                'ProcessFileActions.jsx',
                'ProcessCollectionActions.jsx',
                'ResourceMaterialActions.jsx',
              ].map(readSrc),
              check_combined: false,
            });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { ProcessFileActions } = sb.ctx.__wbRuntime.getModule('ProcessFileActions.jsx');
            const { ProcessCollectionActions } = sb.ctx.__wbRuntime.getModule('ProcessCollectionActions.jsx');
            const { ResourceMaterialActions } = sb.ctx.__wbRuntime.getModule('ResourceMaterialActions.jsx');
            // 导出与批量删除不经宿主的写后读结算，但窗口照常收宿主的结算对象：直挂组件时交空闲态。
            const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
            const rootEl = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(rootEl);

            // (a) ProcessFileActions export: one click runs export preflight + download; a 409 download retakes the whole export once
            //     with a refreshed list ticket; only a saved file closes the window with the host notice, a failure keeps it open.
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(ProcessFileActions, {
              kind: 'route', mode: 'export',
              request: { source: 'production', scope: {}, snapshot_ref: tok('1'), page_size: 25, refs: [ref(1)] },
              settlement: idleSettlement, onClose(notice) { closed.push(notice); }, onCommitted() {},
            })));
            assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'), 'T7.4: export has no separate preflight step');
            const radio = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'radio');
            sb.change(radio, {});
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            await sb.turns();
            assert.equal(listCalls.length, 1, '409 download refreshes snapshot once');
            assert.equal(listCalls[0].scope.size, 25, 'OD 04: uses original.page_size without || 20');
            assert.equal(listCalls[0].hasSignal, true, 'refreshSnapshot forwards AbortSignal');
            assert.equal(filePreviewCalls.length, 2, 'T7.4: 409 download retakes export preflight exactly once');
            assert.equal(filePreviewCalls[0].body.selection, 'filtered', 'T7.4: the clicked scope is frozen into the export');
            assert.equal(filePreviewCalls[1].body.snapshot_ref, tok('s'), 'T7.4: retake uses the refreshed list ticket');
            assert.equal(filePreviewCalls[0].signal.aborted, false, 'B1: ProcessFileActions must NOT self-abort its preflight');
            const asJson = value => JSON.stringify(value);
            assert.equal(asJson(savedFiles), asJson(['route.xlsx']), 'T7.4: one click saves the file');
            assert.equal(asJson(closed), asJson([{ message: '已下载 route.xlsx（共 5 条）', issues: [] }]), 'T7.4: saved export closes with the host notice');

            // A retake that fails keeps the window open with the error and saves nothing.
            downloadStaleOnce = true; previewFailAfter = previewSeq + 1;
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            await sb.turns();
            assert.equal(filePreviewCalls.length, 4, 'T7.4: the retake after a 409 download runs once more and then stops');
            assert(rootEl.textContent.includes('重检失败'), 'T7.4: failed retake renders its error in the window');
            assert.equal(closed.length, 1, 'T7.4: failed export does not close the window');
            assert.equal(asJson(savedFiles), asJson(['route.xlsx']), 'T7.4: failed export saves nothing');

            // (b) ProcessCollectionActions bulk delete: single preflight, zero self-abort
            // 集合命令会话由宿主持有（同 ProcessWorkspace），这里用真实 useCommand 构造后传入。
            const { useCommand } = sb.ctx.__wbRuntime.getModule('shared/session/command-session.js');
            const { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const processApi = sb.ctx.__wbStubs['ProcessAPI.js'];
            const processList = { meta: { source: 'production', snapshot_ref: tok('2') }, data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
            function CollectionHost(props) {
              const command = useCommand(processApi);
              return R.createElement(ProcessCollectionActions, { ...props, command, basis: useWriteBasis(command.ledger, processList) });
            }
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(CollectionHost, {
              request: { mode: 'bulk', source: 'production', scope: {}, snapshot_ref: tok('2'), page_size: 30, refs: [ref(1)] },
              onClose() {}, onCommitted() {}, onOpen() {},
            })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '检查删除范围'));
            await sb.turns();
            assert.equal(bulkPreviewCalls.length, 1, 'B1: ProcessCollectionActions must issue exactly 1 bulkPreview request');
            assert.equal(bulkPreviewCalls[0].signal.aborted, false, 'B1: ProcessCollectionActions must NOT self-abort');

            // (c) ResourceMaterialActions bulk: single preflight, zero self-abort, M5 unconfirmed bypasses local expiry & guards re-preflight
            bulkPreviewCalls.length = 0;
            // Temporarily give future expiry for first confirm, then simulate timeout -> expired still allows confirm!
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(ResourceMaterialActions, {
              mode: 'bulk',
              request: { source: 'production', snapshot_ref: tok('3'), scope: { size: 20 }, refs: [ref(1)] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sb.turns();
            assert.equal(bulkPreviewCalls.length, 1, 'B1: ResourceMaterialActions must issue exactly 1 preview request');
            assert.equal(bulkPreviewCalls[0].signal.aborted, false, 'B1: ResourceMaterialActions must NOT self-abort');
            // Since expires_at is in year 2000 and command.unconfirmed is false, confirm button is disabled with expiry reason
            const confirmBtnExpired = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除');
            assert.equal(confirmBtnExpired.disabled, true, 'Expired preview disables confirm when not unconfirmed');
            assert(confirmBtnExpired.attributes['data-reason'].includes('过期'));

            // Now test M5 with future expiry -> timeout -> unconfirmed keeps confirm enabled even after expiry, and re-preflight asks confirmLeave!
            let materialExpiresAt = new Date(Date.now() + 60000).toISOString();
            const resApi = sb.ctx.__wbStubs['resource-api.js'];
            const origNs = resApi.forNamespace;
            resApi.forNamespace = () => {
              const baseApi = origNs();
              return {
                ...baseApi,
                preview: async (_path, body, signal) => {
                  bulkPreviewCalls.push({ resourceBody: body, signal });
                  return {
                    data: {
                      preview_ref: tok('m'),
                      operation: 'material.bulk_delete',
                      expires_at: materialExpiresAt,
                      can_confirm: true,
                      summary: { rejected: 0 },
                      rows: [{ entity_ref: ref(1), requires_confirmation: false }],
                      write_context: { write_token: tok('w'), capabilities: { 'material.bulk_delete': true }, blocked_reasons: [] },
                    },
                    warnings: [],
                  };
                },
              };
            };
            sb.ctx.ReactDOM.flushSync(() => root18.render(null));
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(ResourceMaterialActions, {
              mode: 'bulk',
              request: { source: 'production', snapshot_ref: tok('4'), scope: { size: 20 }, refs: [ref(1)] },
              settlement: idleSettlement, onClose() {}, onCommitted() {},
            })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sb.turns();
            // Acknowledge checkbox and submit -> timeout -> command.unconfirmed becomes true
            const ackBox = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox');
            sb.change(ackBox, { target: { checked: true } });
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认删除'));
            await sb.turns();
            // Clicking "重新预检" while unconfirmed must call confirmLeave and NOT clear request_key if denied!
            const beforeRePreflight = bulkPreviewCalls.length;
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检'));
            await sb.turns();
            assert.equal(guardAllow.calls, 1, 'M5: re-preflight while unconfirmed requires confirmLeave');
            assert.equal(bulkPreviewCalls.length, beforeRePreflight, 'M5: cancelling confirmLeave blocks re-preflight');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 2. m10 + m11: ReportAPI.download never calls saveBlob when signal aborted; ReportCatalog keeps the parent's settled ticket while parentBusy, reloads once on a new ticket.
          {
            let saveBlobCalls = 0, resolveDownload = null;
            const sb = createReact18Sandbox({
              'shared/network/transport.js': {
                types: { xlsx: 'application/xlsx' },
                download: () => new Promise(r => { resolveDownload = r; }),
                saveBlob: () => { saveBlobCalls++; },
                read: async () => ({ meta: { snapshot_ref: tok('a') }, data: {} }),
              },
            });
            const compiled = compile({ sources: ['shared/contract/kit.js', 'ReportAPI.js'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const ReportAPI = sb.ctx.__wbRuntime.getModule('ReportAPI.js');
            const ac = new AbortController();
            const p = ReportAPI.download('/api/workbench/v1/reports/overdue/export', { format: 'xlsx' }, ac.signal);
            ac.abort();
            resolveDownload({ filename: 'late.xlsx', blob: { size: 10 } });
            await assert.rejects(p, err => err.name === 'AbortError');
            assert.equal(saveBlobCalls, 0, 'm10: aborted ReportAPI.download must NEVER call saveBlob');

            // m11: ReportCatalog 父票交接。父报表读取期间沿用上一次落定的票并传 parentBusy：本表不重发读取，
            // 照画已读回的那页，排序、翻页、导出锁住；父报表读回新票的首帧回到第 1 页，普通报表不带子表旧票重读。
            const catalogReads = [];
            let tableProps = null, pageProps = null;
            const sb2 = createReact18Sandbox({});
            const R2 = sb2.ctx.React;
            sb2.ctx.__wbStubs = {
              'ReportControls.jsx': {
                Button: simpleControlsStub(R2).Button, ErrorBox: () => null,
                Page: props => { pageProps = props; return null; },
              },
              'ReportTable.jsx': { Table: props => { tableProps = props; return null; } },
              'WorkbenchTerms.js': { download_started: String },
              'ReportAPI.js': {
                scope: s => s,
                catalog: async (kind, input) => {
                  catalogReads.push({ kind, input });
                  return {
                    meta: { snapshot_ref: tok('c') },
                    data: { columns: [{ key: 'batch_label', label: '批次' }], rows: [], data_gaps: [], scope: {}, page: { number: input.page, size: 10, pages: 3, total: 25, sort: [{ field: 'batch_label', direction: 'asc' }] } },
                  };
                },
                download: async () => ({ filename: 'x.xlsx' }),
              },
            };
            const c2 = compile({ sources: ['shared/session/query.js', 'ReportCatalog.jsx'].map(readSrc), check_combined: false });
            for (const out of c2.outputs) vm.runInContext(out.code, sb2.ctx, { filename: out.path });
            const Catalog = sb2.ctx.__wbRuntime.getModule('ReportCatalog.jsx').default;
            const rootEl2 = sb2.document.body.appendChild(sb2.document.createElement('div'));
            const root18_2 = sb2.ctx.ReactDOM.createRoot(rootEl2);
            const scope = { source: 'production', plan_ref: ref(1) };
            const renderCatalog = props => sb2.ctx.ReactDOM.flushSync(() => root18_2.render(R2.createElement(Catalog, { scope, ...props })));
            const sortColumn = () => sb2.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '报表排序列');
            const sortDirection = () => sb2.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '报表排序方向');
            const exportButton = () => sb2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出 XLSX');
            renderCatalog({ snapshot: 'snap-1', parentBusy: false });
            await sb2.turns();
            assert.equal(catalogReads.length, 1, 'initial catalog read');
            assert.equal(catalogReads[0].input.snapshot_ref, undefined, 'm11: first read of an ordinary report carries no sub-table ticket');
            // 同票翻到第 2 页：普通报表钉住当前结果的子表票。
            sb2.ctx.ReactDOM.flushSync(() => pageProps.onChange({ page: 2 }));
            await sb2.turns();
            assert.equal(catalogReads.length, 2, 'm11: same-ticket page turn reads once');
            assert.equal(catalogReads[1].input.page, 2);
            assert.equal(catalogReads[1].input.snapshot_ref, tok('c'), 'm11: same-ticket page turn pins the sub-table ticket of the current result');
            assert.equal(tableProps.busy, false);
            assert.equal(exportButton().disabled, false);
            // 父报表读取中：沿用上一次落定的票 snap-1 并传 parentBusy。
            renderCatalog({ snapshot: 'snap-1', parentBusy: true });
            await sb2.turns();
            assert.equal(catalogReads.length, 2, 'm11: parent read in flight on the same ticket must NOT trigger extra GET');
            assert.equal(tableProps.data.page.number, 2, 'm11: catalog keeps painting the page already read back while the parent reads');
            assert.equal(tableProps.busy, true, 'm11: table is marked busy while the parent reads');
            assert.equal(pageProps.busy, true, 'm11: paging is locked while the parent reads');
            assert.equal(sortColumn().disabled, true, 'm11: sort column is locked while the parent reads');
            assert.equal(sortDirection().disabled, true, 'm11: sort direction is locked while the parent reads');
            assert.equal(exportButton().disabled, true, 'm11: export is locked while the parent reads');
            // 父报表读回新票 snap-2：首帧回到第 1 页，普通报表不带子表旧票，只重读 1 次。
            renderCatalog({ snapshot: 'snap-2', parentBusy: false });
            await sb2.turns();
            assert.equal(catalogReads.length, 3, 'm11: new parent ticket triggers exactly 1 reload');
            assert.equal(catalogReads[2].input.page, 1, 'm11: new parent ticket returns the catalog to page 1');
            assert.equal(catalogReads[2].input.snapshot_ref, undefined, 'm11: ordinary report drops the old sub-table ticket on a new parent ticket');
            assert.equal(tableProps.data.page.number, 1);
            assert.equal(tableProps.busy, false);
            assert.equal(exportButton().disabled, false, 'm11: export unlocks once the new parent ticket is read');
            sb2.ctx.ReactDOM.flushSync(() => root18_2.unmount());
          }

          // 3. m06 + m07 + m09 + m04 + M4 + m08 + m02 + m03:
          // RunJobPanel synchronous clearOwner before onNavigate, TrialCatalog M4+m08, PlanExportUI in-place workspace refresh, CalibrationAdoptionState m09.
          {
            // (a) RunJobPanel m07: dirty during submitting, synchronously cleared BEFORE onNavigate so navigation guard sees hasDirty() === false!
            const navSawDirty = [];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            let resolveAccept = null;
            sb.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
              'resource-contract.js': { fieldErrors: () => [], stale: () => false },
              'RunGenerationContract.js': { searchDepthTier: () => true },
              'WorkbenchReferences.jsx': { WorkbenchError: () => null },
              'RunJobAPI.js': {
                preview: async () => ({
                  input_ref: tok('1'),
                  write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] },
                }),
                accept: () => new Promise(r => { resolveAccept = r; }),
              },
              'PreflightControls.jsx': { Reasons: () => null },
              'RunJobControls.jsx': {
                Button: simpleControlsStub(R).Button, Scope: () => null,
                Confirmation: ({ onConfirm }) => R.createElement('button', { 'data-confirm-run': 'true', onClick: onConfirm }, '确认排产'),
              },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'RunJobPanel.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const Guards = sb.ctx.__wbRuntime.getModule('WorkbenchGuards.js');
            const { RunJobPanel } = sb.ctx.__wbRuntime.getModule('RunJobPanel.jsx');
            const rootEl = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(rootEl);
            const preflight = {
              input_ref: tok('1'), normalized_input: { batch_refs: [ref(1)] },
              selected_batch_refs: [ref(1)], chassis_batch_refs: [], effective_batch_refs: [ref(1)],
              effective_config: {}, included_batches: [], excluded_batches: [],
              counts: { selected_tasks: 1 }, run_options: { search_depth_tier: 'standard' }, blockers: [],
            };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(RunJobPanel, {
              preflight, preflightOwner: null, onRecheck: async () => ({ data: preflight, commit: () => true }),
              onNavigate: () => { navSawDirty.push(Guards.hasDirty()); },
            })));
            await sb.turns();
            assert.equal(sb.document.find(n => n.attributes && n.attributes['data-confirm-run'] === 'true'), undefined, 'Mount does not auto-open Confirmation');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
            await sb.turns();
            sb.click(sb.document.find(n => n.attributes && n.attributes['data-confirm-run'] === 'true'));
            await sb.turns(2);
            assert.equal(Guards.hasDirty(), true, 'm07: RunJobPanel dirty guard must be active while submitting');
            resolveAccept({ ok: true, result: 'accepted', run_ref: ref(9), receipt_ref: tok('a'), replayed: false });
            await sb.turns();
            assert.deepEqual(navSawDirty, [false], 'm07: dirty guard synchronously cleared BEFORE onNavigate');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            // (b) PlanExportUI m04: 409 snapshot_stale refreshes in-place via APSPlanAPI.workspace without closing modal
            const wsCalls = [], expSnaps = [];
            let expStale = true;
            const sbPlan = createReact18Sandbox({});
            const Rp = sbPlan.ctx.React;
            sbPlan.ctx.__wbStubs = {
              'ResourceControls.jsx': simpleControlsStub(Rp),
              'PlanGanttModel.js': { scopeCaption: () => '完整计划' },
              'PlanGantt.jsx': { PlanSegmentUI: () => null },
              'WorkbenchTerms.js': { download_started: n => '已下载 ' + n },
              'shared/network/transport.js': { saveBlob() {} },
              'PlanAPI.js': {
                export: async (_ref, scope) => {
                  expSnaps.push(scope.snapshot_ref);
                  if (expStale) { expStale = false; throw Object.assign(new Error('快照已过期'), { code: 'snapshot_stale', status: 409 }); }
                  return { filename: 'plan.csv', blob: {} };
                },
                workspace: async (planRef, wsScope, _signal, options) => {
                  wsCalls.push({ planRef, wsScope, options });
                  return {
                    meta: { snapshot_ref: tok('n') },
                    data: { plan: { plan_ref: planRef, display_name: '计划V2' }, scope: { range_start: null, range_end: null }, task_count: 42 },
                  };
                },
              },
            };
            const cPlan = compile({ sources: ['PlanExportUI.jsx'].map(readSrc), check_combined: false });
            for (const out of cPlan.outputs) vm.runInContext(out.code, sbPlan.ctx, { filename: out.path });
            const { PlanExportUI } = sbPlan.ctx.__wbRuntime.getModule('PlanExportUI.jsx');
            const planEl = sbPlan.document.body.appendChild(sbPlan.document.createElement('div'));
            const planRoot = sbPlan.ctx.ReactDOM.createRoot(planEl);
            sbPlan.ctx.ReactDOM.flushSync(() => planRoot.render(Rp.createElement(PlanExportUI, {
              result: {
                meta: { snapshot_ref: tok('o') },
                data: { plan: { plan_ref: ref(2), display_name: '计划V1' }, scope: { range_start: null, range_end: null }, task_count: 10 },
              },
              query: '', matched: 0, disabled: false,
            })));
            sbPlan.click(sbPlan.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            sbPlan.click(sbPlan.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV'));
            await sbPlan.turns();
            assert.equal(wsCalls.length, 1, 'm04: 409 snapshot_stale refreshes via APSPlanAPI.workspace in-place');
            assert.equal(wsCalls[0].options && wsCalls[0].options.includeAllTasks, false, 'OD04: empty-query export refresh skips paging all tasks');
            assert(planEl.textContent.includes('共 42 道工序安排'), 'm04: modal stays open and updates task_count in-place');
            sbPlan.click(sbPlan.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV'));
            await sbPlan.turns();
            assert.deepEqual(expSnaps, [tok('o'), tok('n')], 'm04: second download uses refreshed snapshot_ref');
            sbPlan.ctx.ReactDOM.flushSync(() => planRoot.unmount());

            // (b2) PlanAPI.workspace OD04: includeAllTasks=false skips /tasks paging while default true loads all pages
            {
              const apiReads = [];
              const page1Tasks = Array.from({ length: 5000 }, (_, i) => ({ id: i + 1 }));
              const sbApi = createReact18Sandbox({});
              sbApi.ctx.__wbStubs = {
                'shared/network/transport.js': {
                  read: async (url, query) => {
                    apiReads.push({ url, query });
                    if (url.endsWith('/workspace')) {
                      return {
                        meta: { snapshot_ref: tok('s') },
                        data: { task_count: 5001, tasks_complete: false, tasks: page1Tasks },
                      };
                    }
                    return { meta: { snapshot_ref: tok('s') }, data: { task_count: 5001, tasks_complete: false, tasks: [{ id: 5001 }],
                      page: { number: 2, size: 5000, total: 5001, pages: 2, has_more: false } } };
                  },
                },
                'PlanContract.js': {
                  workspaceScope: (_ref, s) => s,
                  catalogScope: s => s,
                  snapshotScope: (_ref, s) => s,
                  baselineScope: (_ref, s) => s,
                  exportScope: (_ref, s) => s,
                },
              };
              const cApi = compile({ sources: ['PlanAPI.js'].map(readSrc), check_combined: false });
              for (const out of cApi.outputs) vm.runInContext(out.code, sbApi.ctx, { filename: out.path });
              const PlanAPI = sbApi.ctx.__wbRuntime.getModule('PlanAPI.js').APSPlanAPI;
              const lightWs = await PlanAPI.workspace(ref(2), {}, undefined, { includeAllTasks: false });
              assert.equal(apiReads.length, 1, 'OD04: includeAllTasks=false issues only /workspace and skips /tasks');
              assert.equal(lightWs.data.tasks_complete, false, 'OD04: light refresh preserves tasks_complete=false');
              apiReads.length = 0;
              const fullWs = await PlanAPI.workspace(ref(2), {}, undefined);
              assert.equal(apiReads.length, 2, 'OD04: default includeAllTasks=true still fetches remaining /tasks pages');
              assert.equal(fullWs.data.tasks_complete, true);
              assert.equal(fullWs.data.tasks.length, 5001);
            }

            // (c) CalibrationAdoptionState m09:
            // - 采用确收后按回执重读失败时窗口保留回执；宿主详情 null -> 新版本也不冲掉回执，窗里只显示回执（不漏出新行）
            // - 回执窗的「刷新保存结果」只重读：落到页面就关窗并在操作区留下成功提示
            // - same template_operation_ref detail -> null -> new binding preserves draft while clearing preview
            // - different template_operation_ref resets draft; stale preserves draft; close clears draft; openDialog resets, opens and previews
            const sbCal = createReact18Sandbox({});
            const Rc = sbCal.ctx.React;
            let calAdoptErr = null, calKeySeq = 0;
            const seenAdoptKeys = [], seenAdoptValues = [];
            sbCal.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + String(++calKeySeq).padStart(48, '0') },
              'resource-contract.js': { fieldErrors: () => [], stale: () => false },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-g', confirmLeave: async () => true },
              'ResourceControls.jsx': simpleControlsStub(Rc),
              'CalibrationControls.jsx': { text: String, amount: String, unitHours: v => v + ' 小时' },
              'WorkbenchFormat.js': { dateTime: String },
              'WorkbenchTerms.js': { outcomes: { done: (a, m) => a + m, stale: '数据已过期' } },
              'CalibrationAdoptionAPI.js': {
                binding: s => ({ ref: s.template_operation_ref, old: s.old_unit_hours, rev: s.template_revision }),
                preview: async s => ({ suggestion: s, samples: [], generated_at: '2026-10-10T08:00:00', validation: { can_adopt: true, issues: [] }, write_context: { write_token: tok('w') } }),
                adopt: async (_prev, _tok, values, reqKey) => {
                  seenAdoptKeys.push(reqKey);
                  seenAdoptValues.push(values);
                  if (calAdoptErr) throw calAdoptErr;
                  return {
                    ok: true, result: 'committed', receipt_ref: tok('a'),
                    data: {
                      template_operation_ref: ref(1), old_unit_hours: 3, new_unit_hours: 6,
                      template_revision_before: 1, template_revision_after: 2,
                      adopted_at: '2026-10-10T08:00:00', declared_operator: 'Op', application_operator: 'app',
                      reason: 'R', adoption_ref: ref(9),
                    },
                  };
                },
              },
            };
            const cCal = compile({ sources: ['shared/contract/kit.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'WorkbenchReferences.jsx', 'CalibrationAdoptionControls.jsx', 'CalibrationAdoptionState.js'].map(readSrc), check_combined: false });
            for (const out of cCal.outputs) vm.runInContext(out.code, sbCal.ctx, { filename: out.path });
            const { useSession } = sbCal.ctx.__wbRuntime.getModule('CalibrationAdoptionState.js');
            const { Dialog: CalDialog } = sbCal.ctx.__wbRuntime.getModule('CalibrationAdoptionControls.jsx');
            let calSession = null, stageRefreshImpl = async () => ({ inScope: true, commit: () => true });
            function CalProbe(props) {
              calSession = useSession(props);
              return calSession.open ? Rc.createElement(CalDialog, { session: calSession, detail: props.detail, loading: props.loading, stale: props.stale }) : null;
            }
            const calEl = sbCal.document.body.appendChild(sbCal.document.createElement('div'));
            const calRoot = sbCal.ctx.ReactDOM.createRoot(calEl);
            const detail1v1 = { suggestion: { template_operation_ref: ref(1), part_no: 'P1', sequence: 10, operation_label: '车削', old_unit_hours: 3, suggested_unit_hours: 6, template_revision: 1, template_snapshot: 'snap-v1', sample_count: 5, excluded_count: 0 }, samples: [] };
            const detail1v2 = { suggestion: { template_operation_ref: ref(1), part_no: 'P1', sequence: 10, operation_label: '车削', old_unit_hours: 6, suggested_unit_hours: 6, template_revision: 2, template_snapshot: 'snap-v2', sample_count: 5, excluded_count: 0 }, samples: [] };
            const detail2 = { suggestion: { template_operation_ref: ref(2), part_no: 'P2', sequence: 20, operation_label: '铣削', old_unit_hours: 4, suggested_unit_hours: 5, template_revision: 1, template_snapshot: 'snap-2', sample_count: 3, excluded_count: 0 }, samples: [] };
            const onStageRefresh = signal => stageRefreshImpl(signal);
            const mount = (props) => sbCal.ctx.ReactDOM.flushSync(() => calRoot.render(Rc.createElement(CalProbe, { onStageRefresh, ...props })));
            mount({ selected: ref(1), detail: detail1v1, loading: false, stale: false });
            sbCal.ctx.ReactDOM.flushSync(() => calSession.openDialog());
            await sbCal.turns();
            assert(calSession.preview, 'm09: 开窗即自动预检，不等原因与经办人');
            sbCal.ctx.ReactDOM.flushSync(() => calSession.change({ reason: 'R', declared_operator: 'Op' }));
            assert(calSession.preview, 'm09: 改填写不撤这份预检');
            stageRefreshImpl = async () => { throw Object.assign(new Error('采用后重读500失败'), { status: 500 }); };
            await calSession.submit();
            await sbCal.turns();
            assert.deepEqual(seenAdoptValues.map(v => ({ ...v })), [{ reason: 'R', declared_operator: 'Op' }], 'm09: 原因与经办人随确认送出');
            assert(calSession.result !== null && calSession.open, 'm09: 按回执重读失败时窗口保留已确认的回执');
            // 宿主别的读取把详情换成 null -> 新版本，回执不被冲掉
            mount({ selected: ref(1), detail: null, loading: true, stale: true });
            mount({ selected: ref(1), detail: detail1v2, loading: false, stale: false });
            await sbCal.turns();
            assert(calSession.result !== null, 'm09: parent detail -> null -> new revision refresh MUST NOT wipe confirmed result');
            assert.equal(calSession.result.data.old_unit_hours, 3, 'm09: confirmed result retains receipt old_unit_hours');
            const dialogText = calEl.textContent;
            assert(dialogText.includes('原定额3 小时'), 'm09: receipt dialog displays receipt old_unit_hours (3 小时)');
            assert(!dialogText.includes('原定额6 小时'), 'm09: receipt dialog must not display refreshed parent old_unit_hours');
            assert(!dialogText.includes('snap-v2'), 'm09: receipt dialog must not leak refreshed parent row.template_snapshot');
            assert(!dialogText.includes('采用后更新模板当前定额'), 'm09: receipt dialog must render only Receipt without pre-adoption scope text');
            assert(dialogText.includes(ref(1)), 'm09: receipt dialog shows template_operation_ref from receipt');
            assert(dialogText.includes('采用后重读500失败'), 'm09: 重读失败如实显示');
            assert(sbCal.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新保存结果'), 'm09: 回执窗给出「刷新保存结果」');
            stageRefreshImpl = async () => ({ inScope: true, commit: () => true });
            sbCal.ctx.ReactDOM.flushSync(() => calSession.settlement.retry());
            await sbCal.turns();
            assert.equal(seenAdoptKeys.length, 1, 'm09: 回执窗的刷新只重读，不再次采用');
            assert.equal(calSession.open, false, 'm09: 重读落到页面就关窗');
            assert.equal(calSession.result, null, 'm09: 关窗清掉窗内回执');
            assert.equal(calSession.notice.receipt.receipt_ref, tok('a'), 'm09: 操作区留下这次回执的成功提示');
            sbCal.ctx.ReactDOM.flushSync(() => calSession.dismissNotice());
            assert.equal(calSession.notice, null, 'm09: 成功提示可关闭');

            // Reset to detail1v1 and verify same-template refresh preserves draft while different template clears draft
            mount({ selected: ref(1), detail: detail1v1, loading: false, stale: false });
            sbCal.ctx.ReactDOM.flushSync(() => calSession.openDialog());
            await sbCal.turns();
            sbCal.ctx.ReactDOM.flushSync(() => calSession.change({ reason: '草稿1', declared_operator: '王工' }));
            // M3: step-2 500 during refresh() leaves parent detail & valid preview untouched so 确认采用 stays enabled, and displays 500 error!
            stageRefreshImpl = async () => { throw Object.assign(new Error('详情刷新500失败'), { status: 500 }); };
            await calSession.refresh();
            await sbCal.turns();
            assert(calEl.textContent.includes('详情刷新500失败'), 'M3: step-2 500 error is visible');
            assert.equal(sbCal.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认采用').disabled, false, 'M3: valid preview stays confirmable after step-2 500');
            // M3 + M1: unconfirmed submit timeout -> subsequent refresh 500 is NOT masked by old timeout; a list 404 keeps active;
            // the template having left the filter (inScope=false) marks inactive without landing the host page and keeps the unconfirmed requestKey for replay.
            calAdoptErr = Object.assign(new Error('旧采用提交超时'), { confirmedUncommitted: false });
            seenAdoptKeys.length = 0;
            await calSession.submit();
            await sbCal.turns();
            assert.equal(calSession.unconfirmed, true);
            const frozenAdoptKey = seenAdoptKeys[0];
            stageRefreshImpl = async () => { throw Object.assign(new Error('最新重检500错误'), { status: 500 }); };
            await calSession.refresh();
            await sbCal.turns();
            assert(calEl.textContent.includes('最新重检500错误') && !calEl.textContent.includes('旧采用提交超时'), 'M3: latest refresh 500 is shown instead of being masked by old timeout');
            assert.equal(calSession.unconfirmed, true);
            stageRefreshImpl = async () => { throw Object.assign(new Error('筛选零件不存在'), { status: 404, code: 'entity_not_found' }); };
            await calSession.refresh();
            await sbCal.turns();
            assert.equal(calSession.inactive, false, 'M3: a list 404 does NOT mark template out_of_scope');
            let outOfScopeLandings = 0;
            stageRefreshImpl = async () => ({ inScope: false, commit: () => { outOfScopeLandings++; return true; } });
            await calSession.refresh();
            await sbCal.turns();
            assert.equal(calSession.inactive, true, 'M3: the template having left the filter marks it out_of_scope');
            assert.equal(calSession.unconfirmed, true, 'M1: leaving the filter before a receipt preserves the unconfirmed intent');
            assert.equal(outOfScopeLandings, 0, '还没有确收的回执：离开筛选不落页面、不退选');
            assert(calEl.textContent.includes('当前所选工序模板不在筛选范围或已停用') && !calEl.textContent.includes('最新重检500错误'), '离开筛选只停用编辑并说明，不当错误报');
            calAdoptErr = null;
            await calSession.replay();
            await sbCal.turns();
            assert.equal(seenAdoptKeys.at(-1), frozenAdoptKey, 'M1: replay after leaving the filter sends the exact frozen requestKey');
            assert.equal(outOfScopeLandings, 1, '确收后按回执重读：离开筛选的新列表落到页面（宿主退选）');
            assert.equal(calSession.open, false, '确收后按回执重读：模板离开筛选也算刷新完成，关窗');
            assert.equal(calSession.notice.receipt.receipt_ref, tok('a'), '离开筛选时同样留下成功提示');
            assert.equal(calSession.notice.leftScope, true, '成功提示说明模板已离开当前筛选');
            // Re-open on refreshed detail1v1 to verify stale/same-template/different-template transitions
            const refreshedDetail1v1 = { ...detail1v1 };
            mount({ selected: ref(1), detail: refreshedDetail1v1, loading: false, stale: false });
            sbCal.ctx.ReactDOM.flushSync(() => calSession.openDialog());
            await sbCal.turns();
            assert.equal(calSession.notice, null, 'm09: 再次开窗收起上次的成功提示');
            assert(calSession.preview, 'm09: 重新读到详情后开窗照常自动预检');
            sbCal.ctx.ReactDOM.flushSync(() => calSession.change({ reason: '草稿1', declared_operator: '王工' }));
            // Only stale changes -> draft MUST be preserved!
            mount({ selected: ref(1), detail: refreshedDetail1v1, loading: false, stale: true });
            await sbCal.turns();
            assert.equal(calSession.draft.reason, '草稿1', 'm09: stale=true preserves draft');
            // Same template_operation_ref goes detail -> null -> new binding -> preserves draft, clears preview!
            mount({ selected: ref(1), detail: null, loading: true, stale: true });
            await sbCal.turns();
            mount({ selected: ref(1), detail: detail1v2, loading: false, stale: false });
            await sbCal.turns();
            assert.equal(calSession.draft.reason, '草稿1', 'm09: same template detail -> null -> new binding preserves draft');
            assert.equal(calSession.preview, null, 'm09: same template new binding clears stale preview');
            // Different template_operation_ref -> draft MUST be reset!
            mount({ selected: ref(2), detail: detail2, loading: false, stale: false });
            await sbCal.turns();
            assert.equal(calSession.draft.reason, '', 'm09: switching template_operation_ref resets draft');
            sbCal.ctx.ReactDOM.flushSync(() => calSession.change({ reason: '草稿2', declared_operator: '李工' }));
            await calSession.close();
            await sbCal.turns();
            assert.equal(calSession.draft.reason, '', 'm09: close() clears draft');
            sbCal.ctx.ReactDOM.flushSync(() => calRoot.unmount());

            // CalibrationWorkspace + CalibrationAdoptionAction: a failed single-template detail read (500) does NOT pollute global stale, while list/download snapshot_stale does
            {
              const sbCW = createReact18Sandbox({});
              const Rcw = sbCW.ctx.React;
              const tplRef = ref(44);
              let listFailOnce = false;
              const checkRefs = [];
              let capturedActionProps = null;
              // 列表行按后端 build_suggestion 的真实字段返回：suggestion_ref 是行身份，选中与详情读取都用它。
              const calItem = {
                suggestion_ref: tplRef, operation_ref: tplRef, template_operation_ref: tplRef, template_revision: 1, part_ref: ref(45),
                part_no: 'P-44', part_name: '轴', sequence: 10, operation_label: '车削', source: 'internal',
                old_unit_hours: 1, sample_count: 5, suggested_unit_hours: 0.8, status: 'suggested',
                deviation_percent: -20, absolute_deviation_percent: 20, over_20_percent: false, blocked_reasons: [],
              };
              // 真实 CalibrationControls 的按钮带 aria-label（行内「查看」按钮只有图标），桩按钮原样转发。
              const calControls = simpleControlsStub(Rcw);
              calControls.Button = ({ children, onClick, disabled, reason, busy, icon, className, reasonDisplay, transfer, ...rest }) => Rcw.createElement('button', {
                ...rest, type: rest.type || 'button', disabled: Boolean(disabled || reason), 'data-reason': reason || '',
                onClick: () => { if (!disabled && !reason && onClick) onClick(); },
              }, children);
              sbCW.ctx.__wbStubs = {
                'CalibrationAPI.js': {
                  sorts: { part_no: '图号' },
                  initial: () => ({ part_ref: null, status: 'all', sort: 'part_no', direction: 'asc', page: 1, size: 20, column_filters: {} }),
                  input: v => v,
                  readView: async (_value, _signal, checkRef) => {
                    checkRefs.push(checkRef);
                    if (listFailOnce) { listFailOnce = false; throw Object.assign(new Error('校准列表读取失败'), { status: 500, code: 'internal_error' }); }
                    return {
                      meta: { snapshot_ref: tok('c'), as_of: '2026-10-10T08:00:00' },
                      data: {
                        items: [calItem],
                        summary: { total: 1, over_20_percent: 0, suggested: 1, insufficient_data: 0 },
                        source_constraints: [],
                        page: { number: 1, size: 20, pages: 1, total: 1 },
                        ...(checkRef === null ? {} : { checked_suggestion: { suggestion_ref: checkRef, in_scope: checkRef === tplRef } }),
                      },
                    };
                  },
                  detail: async () => { throw Object.assign(new Error('完工记录来源读取失败'), { status: 500, code: 'storage_failure' }); },
                  exportReason: () => '',
                  download: async () => { throw Object.assign(new Error('快照已更新'), { status: 409, code: 'snapshot_stale' }); },
                },
                'ResourceTableHeader.jsx': () => null,
                'CalibrationDetail.jsx': () => null,
                'CalibrationAdoptionControls.jsx': { Button: simpleControlsStub(Rcw).Button, Dialog: () => null },
                // 采用会话用真实 CalibrationAdoptionState（工具栏按钮的开窗资格由它给出），只替换它的网络与离开守卫。
                'CalibrationAdoptionAPI.js': { binding: s => ({ ref: s.template_operation_ref }) },
                'RunAdoptionAPI.js': { input: v => v, invalidatesAdoptionPreview: () => false },
                'resource-contract.js': { fieldErrors: () => [], stale: () => false },
                'shared/network/transport.js': { requestKey: p => p + '-' + 'b'.repeat(48) },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'cal-b4-guard', confirmLeave: async () => true },
                'ProcessDetail.jsx': { ProcessDetailView: () => null },
                'ResourceControls.jsx': calControls,
                'WorkbenchCaption.jsx': { useCaption() {} },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'WorkbenchFormat.js': { dateTime: String, number: String, hours: String, percent: String },
                'WorkbenchTerms.js': { data_as_of: String, outcomes: { stale: '校准数据已更新' }, operation_sources: { internal: '自制', external: '外协' } },
              };
              sbCW.ctx.localStorage = { getItem: () => null, setItem() {} };
              const cCW = compile({ sources: ['shared/session/subject-lifecycle.js', 'CalibrationAdoptionState.js', 'CalibrationControls.jsx', 'CalibrationAdoptionAction.jsx', 'CalibrationWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of cCW.outputs) vm.runInContext(out.code, sbCW.ctx, { filename: out.path });
              // 记下宿主交给采用操作的参数，会话本身照常运行。
              const realUseSession = sbCW.ctx.__wbRuntime.getModule('CalibrationAdoptionState.js').useSession;
              sbCW.ctx.__wbRuntime.setStub('CalibrationAdoptionState.js', { useSession: props => { capturedActionProps = props; return realUseSession(props); } });
              const { CalibrationWorkspace } = sbCW.ctx.__wbRuntime.getModule('CalibrationWorkspace.jsx');
              const cwEl = sbCW.document.body.appendChild(sbCW.document.createElement('div'));
              const cwRoot = sbCW.ctx.ReactDOM.createRoot(cwEl);
              sbCW.ctx.ReactDOM.flushSync(() => cwRoot.render(Rcw.createElement(CalibrationWorkspace, { initialContext: {}, onNavigate() {} })));
              await sbCW.turns(4);
              sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看 P-44 10 车削'));
              await sbCW.turns(4);
              const cwSec = sbCW.document.find(n => n.tagName === 'SECTION');
              assert.equal(cwSec.attributes['data-stale'], 'false', 'B4: a failed single-template detail read MUST NOT set global CalibrationWorkspace stale');
              assert.equal(sbCW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出全部筛选').disabled, false, 'B4: global export stays enabled on a failed single detail read');
              assert.equal(capturedActionProps.selected, tplRef);
              assert.equal(capturedActionProps.stale, false);
              assert.equal(capturedActionProps.detail, null, 'B4: the failed detail read hands the adoption action no detail');
              assert.equal('detailError' in capturedActionProps, false, 'B4: the host no longer hands its detail error to the adoption action');
              const adoptButton = sbCW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检采用');
              assert.equal(adoptButton.disabled, true, 'B4: missing detail disables 预检采用');
              assert.equal(adoptButton.attributes['data-reason'], '请先读取有效的所选模板和完工记录。', 'B4: 会话给出没有详情时的开窗原因');
              sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出全部筛选'));
              await sbCW.turns(3);
              assert.equal(cwSec.attributes['data-stale'], 'true', 'B4: 409 snapshot_stale sets global stale');
              assert.equal(sbCW.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '导出格式').disabled, true, 'B4: stale CalibrationWorkspace disables export format select');
              // m06: 刷新时列表读取失败，只报错并保留重读入口，不把「没有成功结果」渲染成成功的空筛选。
              listFailOnce = true;
              sbCW.click(sbCW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新'));
              await sbCW.turns(4);
              assert(cwEl.textContent.includes('校准列表读取失败'), 'm06: list read failure surfaces its error');
              assert.equal(sbCW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看 P-44 10 车削'), undefined, 'm06: failed list read shows no stale rows');
              assert(!cwEl.textContent.includes('当前筛选没有记录'), 'm06: failed list read must NOT render the successful empty-filter state');
              assert(sbCW.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新'), 'm06: failed list read keeps the reload entry');
              assert.deepEqual(checkRefs, [null, tplRef], '首屏没有所选不核对；刷新带上所选模板请后端核对去留');
              sbCW.ctx.ReactDOM.flushSync(() => cwRoot.unmount());
            }
          }

          // 4. M4 + m08 (TrialCatalog), m03 (DashboardSession + DashboardHandling), m05 (CalendarDayDialog), m04+m05 (ProcessGroupEditor), RC-4 (OutsourcingWorkspace)
          {
            // (a) TrialCatalog M4 + m08
            const sbT = createReact18Sandbox({});
            const Rt = sbT.ctx.React;
            let confirmCalls = 0, allowLeave = false, clearErrors = 0;
            sbT.ctx.__wbStubs = {
              'TrialAPI.js': {
                createInput: (base, scope) => ({ base, scope }),
                preview: async () => ({
                  data: {
                    base_identity: { plan_ref: ref(1), version: 1, kind: 'official', is_current_official: true, display_name: '正式采用方案' },
                    task_count: 5,
                    validation: { issues: [] },
                    write_context: { write_token: tok('w') },
                  },
                }),
              },
              'PlanAPI.js': {
                catalog: async () => ({
                  meta: { snapshot_ref: tok('p') },
                  data: { plans: [{ kind: 'official', plan_ref: ref(1), version: 1, display_name: '正式采用方案', is_current_official: true }], page: { has_more: false } },
                }),
              },
              'RunHistoryAPI.js': { scope: q => q, catalog: async () => ({ meta: { snapshot_ref: tok('h') }, data: { runs: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
              'RunCandidateAPI.js': { catalog: async () => ({ meta: { snapshot_ref: tok('c') }, data: { candidates: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
              'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', candidate_status: String, trial_draft_statuses: {}, trial_draft_status: String },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'trial-g', confirmLeave: async () => { confirmCalls++; return allowLeave; } },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceControls.jsx': simpleControlsStub(Rt),
              'WorkbenchFormat.js': { compactDateTime: String, number: String, percent: String, hours: String },
              'WorkbenchControls.jsx': { Pager: () => null },
              'TrialExport.js': {},
              'shared/network/transport.js': { saveBlob() {} },
            };
            const cT = compile({ sources: ['shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/write-basis.js', 'TrialControls.jsx', 'TrialCatalog.jsx'].map(readSrc), check_combined: false });
            for (const out of cT.outputs) vm.runInContext(out.code, sbT.ctx, { filename: out.path });
            const { Create } = sbT.ctx.__wbRuntime.getModule('TrialCatalog.jsx');
            const tEl = sbT.document.body.appendChild(sbT.document.createElement('div'));
            const tRoot = sbT.ctx.ReactDOM.createRoot(tEl);
            const trialFrozen = Object.freeze({ requestKey: 'tc-m4' });
            const commands = { busy: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => trialFrozen, rejection: null, error: new Error('timeout'), execute() {}, replay() {}, runRefresh: fn => fn(), abandon() { clearErrors++; }, clearRejection() { clearErrors++; } };
            sbT.ctx.ReactDOM.flushSync(() => tRoot.render(Rt.createElement(Create, {
              initialBase: { plan_ref: ref(1) }, initialScope: {}, commands, onClose() {}, fixedBase: false,
            })));
            await sbT.turns();
            // M4: clicking 核对原来源 or 更换来源 while unconfirmed requires confirmLeave
            sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对原来源'));
            await sbT.turns();
            assert.equal(confirmCalls, 1, 'M4: 核对原来源 while unconfirmed calls confirmLeave');
            assert.equal(clearErrors, 0, 'M4: cancelled confirmLeave preserves unconfirmed intent');
            sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '更换来源'));
            await sbT.turns();
            assert.equal(confirmCalls, 2, 'M4: 更换来源 while unconfirmed calls confirmLeave');
            // m08: SourceCatalog locks tabs & radio when commands.busy === true
            allowLeave = true;
            sbT.click(sbT.document.find(n => n.tagName === 'BUTTON' && n.textContent === '更换来源'));
            await sbT.turns();
            sbT.ctx.ReactDOM.flushSync(() => tRoot.render(Rt.createElement(Create, {
              initialBase: { plan_ref: ref(1) }, initialScope: {}, commands: { ...commands, busy: true, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null }, onClose() {}, fixedBase: false,
            })));
            await sbT.turns();
            const tabs = sbT.document.findAll(n => n.tagName === 'BUTTON' && n.attributes.role === 'tab');
            assert(tabs.length === 2 && tabs.every(t => t.disabled), 'm08: SourceCatalog tabs disabled while commands.busy');
            const sourceRadios = sbT.document.findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'radio');
            assert(sourceRadios.length >= 1 && sourceRadios.every(r => r.disabled), 'm08: SourceCatalog radios disabled while commands.busy');
            sbT.ctx.ReactDOM.flushSync(() => tRoot.unmount());

            // (b) DashboardSession + DashboardHandling m03: confirmed non-field 409 sets revoked & disables submit
            {
              const sbD = createReact18Sandbox({});
              const Rd = sbD.ctx.React;
              sbD.ctx.__wbStubs = {
                'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
                'DashboardContract.js': {
                  fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
                  statuses: { new: '待分析', following: '跟进中' },
                  labels: { status: '处置状态', owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明', evidence_ref: '已核验附件编号' },
                  scope: v => ({ ...v }),
                  list: async () => ({ meta: { snapshot_ref: tok('s') }, data: { items: [], checked_item: null } }),
                  detail: async () => ({ data: { item: null } }),
                  check() {},
                  command: async () => { throw Object.assign(new Error('状态已变化'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] }); },
                },
                'DashboardPanels.jsx': { Facts: () => null, Risk: () => null, Status: () => null },
                'ResourceControls.jsx': simpleControlsStub(Rd),
                'WorkbenchGuards.js': { useDirtyGuard: () => 'd-g', confirmLeave: async () => true },
                'WorkbenchTerms.js': { outcomes: { done: String } },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              };
              const cD = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'DashboardSession.js', 'DashboardHandling.jsx'].map(readSrc), check_combined: false });
              for (const out of cD.outputs) vm.runInContext(out.code, sbD.ctx, { filename: out.path });
              const { useCommand: useDashCmd } = sbD.ctx.__wbRuntime.getModule('DashboardSession.js');
              const { DashboardHandling } = sbD.ctx.__wbRuntime.getModule('DashboardHandling.jsx');
              const dEl = sbD.document.body.appendChild(sbD.document.createElement('div'));
              const dRoot = sbD.ctx.ReactDOM.createRoot(dEl);
              const { useWriteBasis } = sbD.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const dashItem = { item_ref: ref(1), subject: '风险', handling: { status: 'new' }, allowed_transitions: ['new', 'following'],
                transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
                risk: {}, write_context: { write_token: tok('w'), capabilities: { transition: true } } };
              const dashRead = { data: { item: dashItem } };
              let dashCmd = null;
              function DashWrap() {
                dashCmd = useDashCmd();
                return Rd.createElement(DashboardHandling, { basis: useWriteBasis(dashCmd.ledger, dashRead), command: dashCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
              }
              sbD.ctx.ReactDOM.flushSync(() => dRoot.render(Rd.createElement(DashWrap)));
              await dashCmd.submit(dashItem, 'transition', { target_status: 'new', remark: 'x' });
              await sbD.turns();
              assert.equal(dashCmd.ledger.usable(dashRead, tok('w')), false, 'm03: confirmed non-field 409 rejects the sent token for the item read it came from');
              assert.equal('revoked' in dashCmd, false, 'OD-2: DashboardSession removes unused boolean revoked');
              assert.equal(dashCmd.unconfirmed, false, 'm06: confirmed 409 is not unconfirmed');
              const submitDashBtn = sbD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '提交处置');
              assert.equal(submitDashBtn.disabled, true, 'm03: DashboardHandling disables submit when command.revoked');
              assert(submitDashBtn.attributes['data-reason'].includes('请关闭后刷新列表'), 'm03: DashboardHandling shows close & refresh guidance');
              sbD.ctx.ReactDOM.flushSync(() => dRoot.unmount());
            }

            // (c) ProcessGroupEditor m04 + m05: 预检送出的读快照票被判 snapshot_stale 后登记进命令会话的登记表，锁住再预检直到刷新并采用新读取；
            // discard calls command.reset + onDirty false + onClose
            {
              const sbG = createReact18Sandbox({});
              const Rg = sbG.ctx.React;
              let gReset = 0, gClearStale = 0, gClosed = 0;
              const gDirtyCalls = [];
              const gCmd = commandStub({
                phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false,
                isUnconfirmed: () => false, frozen: () => null, abandon() {},
                error: null,
                runRefresh: fn => fn(),
                reset: () => { gReset++; gCmd.phase = 'idle'; gCmd.stale = false; gCmd.revoked = false; gCmd.error = null; return true; },
                clearRejection: opts => { if (opts && opts.includeStale) { gClearStale++; gCmd.reset(); return true; } return false; },
              });
              const gGroup = { ref: ref(9), start_sequence: 10, end_sequence: 20, merge_mode: 'merged', total_days: 3, supplier_ref: ref(8), supplier_label: '外协A', remark: '', issues: [] };
              const gFresh = { meta: { source: 'production', snapshot_ref: tok('2') }, data: { ref: ref(1), operations: [], external_groups: [gGroup], workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null }, stage: 'hours', ready: false } } };
              sbG.ctx.__wbStubs = {
                'ProcessContract.js': { sourceLabel: String },
                'ProcessAPI.js': {
                  detail: async () => gFresh,
                  stagePreview: async () => { throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true }); },
                },
                'ResourceControls.jsx': simpleControlsStub(Rg),
                'ResourceForms.jsx': { Feedback: () => null },
                'ResourceTables.jsx': { Pager: () => null },
                'ProcessSourceEditor.jsx': { ProcessSourcePicker: () => null },
                'WorkbenchFormat.js': { dateTime: String, instant: String },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: {} },
              };
              const cG = compile({ sources: ['shared/contract/kit.js', 'WorkbenchGuards.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessGroupEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cG.outputs) vm.runInContext(out.code, sbG.ctx, { filename: out.path });
              const { ProcessGroupEditor } = sbG.ctx.__wbRuntime.getModule('ProcessGroupEditor.jsx');
              const { useWriteBasis } = sbG.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const gEl = sbG.document.body.appendChild(sbG.document.createElement('div'));
              const gRoot = sbG.ctx.ReactDOM.createRoot(gEl);
              const gResult = { meta: { source: 'production', snapshot_ref: tok('1') }, data: { ref: ref(1), operations: [], external_groups: [gGroup], workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null }, stage: 'hours', ready: false } } };
              // 宿主（ProcessDetail）持有零件详情读取，刷新成功即向它发布。
              let gBasis = null;
              const GHost = props => { gBasis = useWriteBasis(props.command.ledger, gResult); return Rg.createElement(ProcessGroupEditor, { ...props, basis: gBasis }); };
              sbG.ctx.ReactDOM.flushSync(() => gRoot.render(Rg.createElement(GHost, {
                command: gCmd, guardOwner: 'g-stale', disabled: false, subjectRetired: false,
                onDirty: (k, v) => gDirtyCalls.push([k, v]), onReloadPart: async () => ({ fresh: gFresh, commit: () => { gBasis.publish(gFresh); return true; } }), reloadingPart: false, onClose: () => { gClosed++; },
              })));
              const preGrpBtn = () => sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检外协段');
              // 解除现有外协段是一份合法的段草稿，预检请求会真的发出。
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '解除此段'));
              assert.equal(preGrpBtn().disabled, false, 'm04: a fresh detail read lets the edited groups preflight');
              sbG.click(preGrpBtn());
              await sbG.turns();
              assert.equal(gCmd.ledger.usable(gResult, tok('1')), false, 'm04: the snapshot_ref actually sent with the preflight is registered as rejected');
              assert.equal(preGrpBtn().disabled, true, 'm04: snapshot_stale ProcessGroupEditor guides refresh before preflight');
              assert.equal(preGrpBtn().attributes['data-reason'], '零件资料已更新，请先点「刷新最新资料」后再预检。');
              // Click 刷新最新资料 -> 接受最新资料 -> clears stale command rejection and unlocks preflight on the new read
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sbG.turns();
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
              await sbG.turns();
              assert.equal(gClearStale, 1, 'm04: accepting latest snapshot clears stale command rejection');
              assert.equal(preGrpBtn().disabled, false, 'm04: accepting the newly published read unlocks preflight');
              // Edit draft -> close -> discard -> calls command.reset(), onDirty('groups', false), onClose()
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增外协段'));
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '返回工时'));
              const beforeReset = gReset;
              sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '放弃段修改并返回'));
              assert.equal(gReset, beforeReset + 1, 'm05: discard calls command.reset()');
              assert.deepEqual(gDirtyCalls.at(-1), ['groups', false], 'm05: discard clears groups dirty flag');
              assert.equal(gClosed, 1, 'm05: discard invokes onClose');
              sbG.ctx.ReactDOM.flushSync(() => gRoot.unmount());
            }

            // (d) CalendarDayDialog m05: entering clearing mode activates dirty guard and returning to edit clears it
            {
              const sbDay = createReact18Sandbox({});
              const Rday = sbDay.ctx.React;
              sbDay.ctx.__wbStubs = {
                'resource-contract.js': { blocked: () => '' },
                'CalendarContract.js': { path: '/api/workbench/v1/calendar', draft: d => ({ ...d.fields }), storedRest: () => false, input: v => v },
                'resource-api.js': { forNamespace: () => ({ query: async () => ({}) }) },
                'ResourceControls.jsx': { ...simpleControlsStub(Rday), focusFirstInvalid() {} },
                'CalendarFields.jsx': { Fields: () => null, Policy: () => null, fieldPaths: () => [] },
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchTerms.js': { outcomes: { stale: '数据已过期' }, personal_calendar: '个人日历', refresh_latest: '刷新最新资料', accept_latest: '接受最新资料' },
              };
              const cDay = compile({ sources: ['WorkbenchGuards.js', 'shared/session/write-basis.js', 'CalendarDayDialog.jsx'].map(readSrc), check_combined: false });
              for (const out of cDay.outputs) vm.runInContext(out.code, sbDay.ctx, { filename: out.path });
              const DayGuards = sbDay.ctx.__wbRuntime.getModule('WorkbenchGuards.js');
              const { CalendarDayDialog } = sbDay.ctx.__wbRuntime.getModule('CalendarDayDialog.jsx');
              const { useWriteBasis } = sbDay.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const dayEl = sbDay.document.body.appendChild(sbDay.document.createElement('div'));
              const dayRoot = sbDay.ctx.ReactDOM.createRoot(dayEl);
              const dayObj = { date: '2026-10-10', explicit: true, fields: { type: 'work', hours: 8 }, write_context: { write_token: tok('w') } };
              const idleDayCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection() {} });
              // 整月写入依据归宿主持有：用真实持有者包一层，宿主当前月读里就是这一天。
              const dayMonth = { data: { days: [dayObj] } };
              const DayHost = props => Rday.createElement(CalendarDayDialog, { ...props, basis: useWriteBasis(props.command.ledger, dayMonth) });
              sbDay.ctx.ReactDOM.flushSync(() => dayRoot.render(Rday.createElement(DayHost, {
                day: dayObj, command: idleDayCmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
              })));
              assert.equal(DayGuards.hasDirty(), false, 'm05: clean CalendarDayDialog is not dirty');
              sbDay.click(sbDay.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置'));
              await sbDay.turns();
              // 清除确认只是确认步骤，不是用户草稿（R13）：进出清除确认都不触发离开提醒。
              assert.equal(DayGuards.hasDirty(), false, 'm05: clearing confirmation alone is not a draft');
              sbDay.click(sbDay.document.find(n => n.tagName === 'BUTTON' && n.textContent === '返回编辑'));
              await sbDay.turns();
              assert.equal(DayGuards.hasDirty(), false, 'm05: returning from clearing mode stays clean');
              sbDay.ctx.ReactDOM.flushSync(() => dayRoot.unmount());
            }
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err); process.exit(1); });
        """
    )
    assert report["ok"] is True


def test_v52_r5_frontend_replay_merge_and_minor_contracts():
    """Real React 18 contracts for v52 R5 RC-A1~A5, RC-C 3-way merge, and MINOR 4~11."""
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');
        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = rel => ({ path: rel, code: fs.readFileSync(path.join(appDir, rel), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = ch => ch.repeat(32);

        function createMinimalDocument() {
          const listeners = new Map();
          const listenersOf = t => listeners.get(t) || listeners.set(t, new Set()).get(t);
          const doc = {
            nodeType: 9, nodeName: '#document',
            addEventListener: (t, fn) => listenersOf(t).add(fn),
            removeEventListener: (t, fn) => listenersOf(t).delete(fn),
          };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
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
              this.childNodes.splice(this.childNodes.indexOf(child), 1);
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
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } }, namespaceURI: ns, _disabled: false, _value: '', clientWidth: 1000, clientHeight: 480, scrollLeft: 0, scrollTop: 0 });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get value() { return this._value; }
            set value(v) { this._value = v == null ? '' : String(v); }
            get options() { return this.childNodes.filter(c => c.nodeName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            hasAttribute(n) { return n in this.attributes; }
            addEventListener(t, fn) { if (!this._l) this._l = new Map(); if (!this._l.has(t)) this._l.set(t, new Set()); this._l.get(t).add(fn); }
            removeEventListener(t, fn) { if (this._l && this._l.has(t)) this._l.get(t).delete(fn); }
            focus() { doc.activeElement = this; }
            scrollIntoView() {}
            // 本沙盒不测两栏堆叠：详情并排预算 Hook 找不到布局容器就不观察。
            closest() { return null; }
            getBoundingClientRect() { return { top: 0, left: 0, width: 1000, height: 480, right: 1000, bottom: 480 }; }
            dispatchEvent(ev) {
              ev.target = ev.target || this;
              const chain = [];
              for (let cur = this; cur; cur = cur.parentNode) chain.push(cur);
              for (let i = chain.length - 1; i >= 0; i--) {
                const n = chain[i];
                if (n === doc) { for (const fn of listenersOf(ev.type)) fn(ev); }
                else if (n._l && n._l.has(ev.type)) { for (const fn of n._l.get(ev.type)) fn(ev); }
              }
              return true;
            }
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

        function createReact18Sandbox(stubs = {}) {
          const doc = createMinimalDocument();
          const ctx = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
            DOMException, AbortController, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            crypto: require('node:crypto').webcrypto,
            MessageChannel, performance, HTMLIFrameElement: class {},
            ResizeObserver: class { observe() {} disconnect() {} },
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
          const change = (el, event) => ctx.ReactDOM.flushSync(() => handlers(el).onChange(event));
          const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
          return { ctx, document: doc, click, change, handlers, turns };
        }

        function simpleControlsStub(R) {
          return {
            Button: ({ children, onClick, disabled, busy, reason, className, ...rest }) =>
              R.createElement('button', { type: rest.type || 'button', 'aria-label': rest['aria-label'], disabled: Boolean(disabled || busy || reason), 'data-reason': reason || '', className, onClick }, children),
            Modal: ({ title, children, footer, onClose }) =>
              R.createElement('div', { 'data-modal': title },
                R.createElement('button', { type: 'button', 'data-modal-close': 'true', onClick: () => onClose && onClose() }, '关闭'),
                children,
                R.createElement('div', { 'data-modal-footer': 'true' }, footer)),
            ErrorBox: ({ error }) => error ? R.createElement('div', { role: 'alert', 'data-error': error.code || '' }, error.message) : null,
            Issues: ({ issues }) => issues && issues.length ? R.createElement('div', { 'data-issues': 'true' }, issues.map((x, i) => R.createElement('span', { key: i }, x.message || String(x)))) : null,
            Icon: () => null,
            Pager: () => null,
            Field: ({ label, children }) => R.createElement('label', null, label, children),
            FieldCell: ({ children }) => children,
            focusFirstInvalid() {},
          };
        }

        (async () => {
          // 1. RC-A2 + RC-A3: useCommand frozen replay, abandon, exact 409 constraint_conflict vs stale_write, Feedback replay button
          {
            const calls = [];
            let nextOutcome = null;
            // 与真实 transport.requestKey 同形（前缀-48 位十六进制），每次申请递增，才能区分「重放原键」与「重新申请新键」。
            let reqKeySeq = 0;
            const keyOf = n => 'resource-' + n.toString(16).padStart(48, '0');
            const sb = createReact18Sandbox({
              'shared/network/transport.js': { requestKey: p => p + '-' + (++reqKeySeq).toString(16).padStart(48, '0') },
            });
            const R = sb.ctx.React;
            const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { useCommand } = sb.ctx.__wbRuntime.getModule('shared/session/command-session.js');
            const api = {
              command: async (kind, action, refId, body) => {
                calls.push({ kind, action, refId, body: JSON.parse(JSON.stringify(body)) });
                if (typeof nextOutcome === 'function') return nextOutcome();
                return nextOutcome;
              },
            };
            let cmd = null;
            function Probe() { cmd = useCommand(api); return null; }
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Probe)));

            // (a) Unconfirmed timeout -> freezes exact request_key + write_token + input + meta; reset/clearRejection refused; replay re-sends identical payload!
            nextOutcome = () => { throw Object.assign(new Error('timeout'), { code: 'timeout', confirmedUncommitted: false }); };
            await cmd.submit('batch', 'update', ref(1), { write_token: tok('w') }, { qty: 10 }, null, { continueAfter: true });
            await sb.turns();
            assert.equal(reqKeySeq, 1, 'RC-A2: first submit acquires exactly one request_key');
            assert.equal(calls[0].body.request_key, keyOf(1));
            assert.equal(cmd.unconfirmed, true, 'RC-A2: timeout marks command unconfirmed');
            assert.equal(cmd.clearRejection(), false, 'RC-A2: clearRejection refuses to clear unconfirmed');
            assert.equal(cmd.reset(), false, 'RC-A2: reset refuses to clear unconfirmed');
            assert.equal(cmd.meta.continueAfter, true, 'RC-A2: meta preserved on unconfirmed intent');

            nextOutcome = { ok: true, result: 'committed', receipt_ref: tok('r'), replayed: true, warnings: [], data: {} };
            await cmd.replay();
            await sb.turns();
            assert.equal(calls.length, 2, 'RC-A2: replay invokes api.command');
            assert.equal(reqKeySeq, 1, 'RC-A2: replay must NOT acquire a new request_key');
            assert.equal(calls[1].body.request_key, keyOf(1), 'RC-A2: replay re-sends the frozen first request_key');
            assert.deepEqual(calls[1].body, calls[0].body, 'RC-A2: replay sends identical frozen request_key/write_token/input');
            assert.equal(cmd.phase, 'done', 'RC-A2: replay transitions to done');
            assert.equal(cmd.unconfirmed, false, 'RC-A2: replay clears unconfirmed');
            assert.equal(cmd.meta.continueAfter, true, 'RC-A2: replay preserves meta for post-commit continuation');

            // (b) abandon() explicitly clears unconfirmed
            assert.equal(cmd.reset(), true);
            await sb.turns();
            nextOutcome = () => { throw Object.assign(new Error('500'), { code: 'storage_failure', status: 500, confirmedUncommitted: false }); };
            await cmd.submit('batch', 'update', ref(1), { write_token: tok('x') }, { qty: 20 });
            await sb.turns();
            assert.equal(reqKeySeq, 2, 'RC-A2: a new submit after the settled intent acquires a fresh request_key');
            assert.equal(calls[2].body.request_key, keyOf(2));
            assert.equal(cmd.unconfirmed, true);
            assert.equal(cmd.abandon(), true, 'RC-A2: abandon() clears unconfirmed');
            await sb.turns();
            assert.equal(cmd.phase, 'idle');
            assert.equal(cmd.unconfirmed, false);

            // (c) 409 constraint_conflict (no fields) is correctable (NOT stale, NOT revoked); 409 stale_write IS stale!
            nextOutcome = () => { throw Object.assign(new Error('规则冲突'), { code: 'constraint_conflict', status: 409, confirmedUncommitted: true, fields: [] }); };
            await cmd.submit('batch', 'update', ref(1), { write_token: tok('y') }, { qty: 30 });
            await sb.turns();
            assert.equal(cmd.stale, false, 'RC-A3: constraint_conflict is NOT stale');
            assert.equal(cmd.revoked, false, 'RC-A3: constraint_conflict is NOT revoked');
            assert.equal(cmd.clearRejection(), true, 'RC-A3: constraint_conflict clears on field edit');
            await sb.turns();
            assert.equal(cmd.phase, 'idle');

            nextOutcome = () => { throw Object.assign(new Error('资料已更新'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] }); };
            await cmd.submit('batch', 'update', ref(1), { write_token: tok('y') }, { qty: 30 });
            await sb.turns();
            assert.equal(cmd.stale, true, 'RC-A3: stale_write sets stale=true');
            assert.equal(cmd.clearRejection(), false, 'RC-A3: stale_write refuses ordinary clearRejection');
            assert.equal(cmd.clearRejection({ includeStale: true }), true, 'RC-A3: includeStale clears stale rejection');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 2. RC-A1 + RC-A3: FieldControls Feedback replay button & FieldFiles suppresses '尚未写入报工' when unconfirmed
          {
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': simpleControlsStub(R),
              'WorkbenchFormat.js': { dateTime: String, number: String },
              'WorkbenchTerms.js': { outcomes: { done: () => '已保存', stale: '资料已过期' }, download_started: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'g', confirmLeave: async () => true },
              'FieldContract.js': { formats: { csv: 'CSV' }, templatePath: () => '/t', importPath: () => '/i', source: () => 'production' },
              'resource-api.js': { forNamespace: () => ({ preview: async () => ({}), download: async () => ({}) }) },
              'shared/network/transport.js': { saveBlob() {} },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'FieldControls.jsx', 'FieldFiles.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { Feedback } = sb.ctx.__wbRuntime.getModule('FieldControls.jsx');
            const { FieldFiles } = sb.ctx.__wbRuntime.getModule('FieldFiles.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            let replayed = 0;
            const ffFrozen = Object.freeze({ requestKey: 'ff-1' });
            const unconfirmedCmd = commandStub({
              phase: 'rejected', busy: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => ffFrozen, revoked: false, stale: false,
              error: Object.assign(new Error('尚未确认'), { confirmedUncommitted: false }),
              replay: () => { replayed++; }, abandon: () => true, reset: () => false, runRefresh: fn => fn(), clearRejection: () => false,
            });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Feedback, { command: unconfirmedCmd })));
            const replayBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果');
            assert(replayBtn, 'RC-A3: FieldControls Feedback renders replay button when unconfirmed');
            sb.click(replayBtn);
            assert.equal(replayed, 1, 'RC-A3: clicking Feedback replay invokes command.replay()');

            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldFiles, {
              command: unconfirmedCmd, reload: async () => {}, onImported() {}, onClose() {},
            })));
            assert(!el.textContent.includes('尚未写入报工'), 'RC-A1: FieldFiles does not say 尚未写入报工 when unconfirmed');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 3. RC-A2 + RC-A4: TrialSession & DashboardSession ledger registers the exact sent token + replay + abandon
          {
            let reqKeySeq = 0;
            const sb = createReact18Sandbox({
              'shared/network/transport.js': { requestKey: p => p + '-' + (++reqKeySeq).toString(16).padStart(48, '0') },
              'TrialAPI.js': {
                command: async (intent, token, requestKey) => {
                  trialCalls.push({ intent: JSON.parse(JSON.stringify(intent)), write_token: token, request_key: requestKey });
                  return trialOutcome();
                },
              },
              'DashboardContract.js': {
                command: async (intent, token) => {
                  dashCalls.push({ intent: JSON.parse(JSON.stringify(intent)), token });
                  return dashOutcome();
                },
              },
            });
            const R = sb.ctx.React;
            const trialCalls = [], dashCalls = [];
            let trialOutcome = null, dashOutcome = null;
            const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'TrialSession.js', 'DashboardSession.js'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const TrialSession = sb.ctx.__wbRuntime.getModule('TrialSession.js');
            const DashboardSession = sb.ctx.__wbRuntime.getModule('DashboardSession.js');
            let ts = null, ds = null;
            function Probe() { ts = TrialSession.useCommands(() => {}, ref(1)); ds = DashboardSession.useCommand(); return null; }
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Probe)));

            // TrialSession: constraint_conflict does NOT reject the token; stale_write rejects it for every read that arrived before the rejection.
            // 读取到达由传输出口登记；这里的模拟读取在交出时用同一沙箱里的 read-arrival.js 登记。
            const { recordArrival } = sb.ctx.__wbRuntime.getModule('shared/network/read-arrival.js');
            const trialRead = recordArrival({});
            trialOutcome = () => { throw Object.assign(new Error('冲突'), { code: 'constraint_conflict', status: 409, confirmedUncommitted: true, fields: [] }); };
            await ts.execute({ action: 'finish', draft_ref: ref(1), input: {} }, tok('1'));
            await sb.turns();
            assert.equal(ts.ledger.usable(trialRead, tok('1')), true, 'RC-A4: TrialSession does not reject token on constraint_conflict');
            trialOutcome = () => { throw Object.assign(new Error('已过期'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] }); };
            await ts.execute({ action: 'finish', draft_ref: ref(1), input: {} }, tok('1'));
            await sb.turns();
            assert.equal(ts.ledger.usable(trialRead, tok('1')), false, 'RC-A4: TrialSession rejects old token on stale_write');
            ts.clearRejection();
            await sb.turns();
            assert.equal(ts.ledger.usable(trialRead, tok('1')), false, 'RC-A4: rejection persists across clearRejection for the read it came from');
            assert.equal(ts.ledger.usable(trialRead, tok('2')), true, 'RC-A4: a new write_token is not affected');
            const rereadTrial = recordArrival({});
            assert.equal(ts.ledger.usable(rereadTrial, tok('1')), true, 'RC-A4: a read arriving after the rejection may carry the same token again');

            // TrialSession replay
            trialCalls.length = 0;
            trialOutcome = () => { throw Object.assign(new Error('timeout'), { code: 'timeout', confirmedUncommitted: false }); };
            await ts.execute({ action: 'finish', draft_ref: ref(1), input: {} }, tok('2'));
            await sb.turns();
            assert.equal(ts.unconfirmed, true);
            trialOutcome = () => ({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
            await ts.replay();
            await sb.turns();
            assert.equal(trialCalls.length, 2);
            assert.equal(trialCalls[1].request_key, trialCalls[0].request_key, 'RC-A2: TrialSession.replay reuses exact request_key');
            assert.equal(trialCalls[1].write_token, trialCalls[0].write_token, 'RC-A2: TrialSession.replay reuses exact write_token');
            assert.equal(ts.unconfirmed, false);

            // DashboardSession: constraint_conflict does NOT revoke; stale_write revokes old token; replay reuses frozen intent & token
            const dashItem = { item_ref: ref(1), write_context: { write_token: tok('a'), capabilities: { transition: true } } };
            const dashRead = recordArrival({ data: { item: dashItem } });
            dashOutcome = () => { throw Object.assign(new Error('冲突'), { code: 'constraint_conflict', status: 409, confirmedUncommitted: true, fields: [] }); };
            await ds.submit(dashItem, 'transition', { remark: 'r1' });
            await sb.turns();
            assert.equal(ds.ledger.usable(dashRead, tok('a')), true, 'RC-A4: DashboardSession does not reject token on constraint_conflict');
            dashOutcome = () => { throw Object.assign(new Error('超时'), { code: 'timeout', confirmedUncommitted: false }); };
            dashCalls.length = 0;
            await ds.submit(dashItem, 'transition', { remark: 'r2' });
            await sb.turns();
            assert.equal(ds.unconfirmed, true);
            dashOutcome = () => ({ ok: true, result: 'committed', receipt_ref: tok('r'), data: {} });
            await ds.replay();
            await sb.turns();
            assert.equal(dashCalls.length, 2);
            assert.equal(dashCalls[1].intent.request_key, dashCalls[0].intent.request_key, 'RC-A2: DashboardSession.replay reuses exact request_key');
            assert.equal(dashCalls[1].token, tok('a'), 'RC-A2: DashboardSession.replay reuses frozen write_token');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 4. RC-C: BatchMaterialEditor 3-way merge across 4 units & all 3 conflict classes
          {
            let reviewResponse = null;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'BatchAPI.js': {
                detail: async () => reviewResponse,
                materialChoices: async () => ({ meta: { snapshot_ref: tok('m') }, data: { entities: [], page: { number: 1, size: 20, total: 0 } } }),
              },
              'BatchContract.js': {},
              'shared/session/query.js': { useQuery: () => ({ result: null, loading: false, error: null, reload() {} }) },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'mat-g', confirmLeave: async () => true },
              'ResourceControls.jsx': simpleControlsStub(R),
              'ResourceForms.jsx': { Feedback: () => null },
              'WorkbenchTerms.js': { outcomes: { stale: '数据已过期' }, refresh_latest: '刷新最新资料', accept_latest: '接受最新资料' },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
            const op1 = ref(11), op2 = ref(12), mat1 = ref(21), mat2 = ref(22);
            const baseEntity = {
              ref: ref(1), business_code: 'B-1', fields: { quantity: 10 },
              operations: [
                { ref: op1, sequence: 10, label: '粗车', piece_id: null },
                { ref: op2, sequence: 20, label: '精车', piece_id: null },
              ],
              materials: {
                requirements: [
                  { row_key: 'rk-1', material_ref: mat1, business_code: 'M-1', label: '钢材A', unit: 'kg', required_quantity: 10, available_quantity: 5, operation_ref: op1, arrivals: [{ arrival_date: '2026-10-10', quantity: '2' }], issues: [] },
                  { row_key: 'rk-2', material_ref: mat2, business_code: 'M-2', label: '钢材B', unit: 'kg', required_quantity: 8, available_quantity: 4, operation_ref: null, arrivals: [], issues: [] },
                ],
              },
              write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
            };
            const staleCmd = commandStub({ phase: 'rejected', busy: false, stale: true, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, runRefresh: fn => fn(), submit: async () => {}, reset: () => true, abandon: () => true });
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MatHost, {
              source: { meta: {}, data: baseEntity }, command: staleCmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {},
            })));

            // Case A: Non-overlapping 3-way merge (local changes M-1 required_quantity to 12; remote changes M-1 available_quantity to 9) -> ZERO conflict!
            const reqInput1 = sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1需求量');
            sb.change(reqInput1, { target: { value: '12' } });
            reviewResponse = {
              data: {
                ...baseEntity,
                materials: {
                  requirements: [
                    { ...baseEntity.materials.requirements[0], available_quantity: 9 },
                    baseEntity.materials.requirements[1],
                  ],
                },
                write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            assert(!sb.document.find(n => n.attributes.role === 'alert'), 'RC-C: non-overlapping 3-way merge produces no conflict alert');
            assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1需求量').value, '12', 'RC-C: local required_quantity preserved');
            assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量').value, '9', 'RC-C: remote available_quantity merged');

            // Case B: Conflict 1 (local edited M-1, remote deleted M-1) + Conflict 3 (local draft picked op2 before save, remote removed op2 from review.operations while keeping M-2 valid)
            const addArrivalBtns2 = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '新增一次到料');
            sb.click(addArrivalBtns2[0]); // local edits M-1 arrivals
            const stageSelect2 = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === 'M-2使用工序');
            sb.change(stageSelect2, { target: { value: op2 } }); // local draft selects op2 before save
            reviewResponse = {
              data: {
                ...baseEntity,
                operations: [baseEntity.operations[0]], // op2 removed by another tab; M-2 in backend remains valid (operation_ref: null)
                materials: { requirements: [baseEntity.materials.requirements[1]] }, // M-1 deleted!
                write_context: { write_token: tok('3'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            const alert1 = sb.document.find(n => n.attributes.role === 'alert');
            assert(alert1 && alert1.textContent.includes('并发改动冲突') && alert1.textContent.includes('M-1 已被远端删除') && alert1.textContent.includes('M-2 所选使用工序在最新资料中已失效'),
              'RC-C: deleted edited row & invalid operation_ref both reported: ' + (alert1 && alert1.textContent));

            // Case C: Conflict 2 (both local and remote modified M-2 arrivals to different lists)
            const addArrivalBtns3 = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '新增一次到料');
            sb.click(addArrivalBtns3[0]); // local modifies M-2 arrivals
            reviewResponse = {
              data: {
                ...baseEntity,
                operations: [baseEntity.operations[0]],
                materials: { requirements: [{ ...baseEntity.materials.requirements[1], operation_ref: null, arrivals: [{ arrival_date: '2026-10-15', quantity: '7' }] }] },
                write_context: { write_token: tok('4'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            const alert2 = sb.document.find(n => n.attributes.role === 'alert');
            assert(alert2 && alert2.textContent.includes('M-2 已有到料量与分次到料'), 'RC-C: concurrent arrivals conflict reported: ' + (alert2 && alert2.textContent));
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 5. MINOR 6: PlanExportUI stale persists across failed refresh + close/reopen, live matchedCount from current.data.tasks
          //    同一结果对象的匹配条数直接复用宿主已准备的任务事实（taskFacts），重新核对拿到新结果对象时才按新对象准备。
          {
            let wsShouldFail = true, prepareCalls = 0;
            const wsOptions = [];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': simpleControlsStub(R),
              'PlanGanttModel.js': {
                scopeCaption: () => '完整计划',
                prepareTasks: d => { prepareCalls++; return d.tasks; },
                matching: (tasks, q) => tasks.filter(t => t.name.includes(q)),
              },
              'PlanGantt.jsx': { PlanSegmentUI: ({ disabled }) => R.createElement('div', { 'data-plan-format-disabled': String(Boolean(disabled)) }) },
              'WorkbenchTerms.js': { download_started: String },
              'shared/network/transport.js': { saveBlob() {} },
              'PlanAPI.js': {
                export: async () => { throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409 }); },
                workspace: async (planRef, _wsScope, _signal, options) => {
                  wsOptions.push(options);
                  if (wsShouldFail) throw Object.assign(new Error('网络断开'), { code: null });
                  return {
                    meta: { snapshot_ref: tok('2') },
                    data: {
                      plan: { plan_ref: planRef, display_name: '计划V2' },
                      scope: { range_start: null, range_end: null },
                      task_count: 3,
                      tasks: [{ name: '齿轮A' }, { name: '齿轮B' }, { name: '轴C' }],
                    },
                  };
                },
              },
            };
            const compiled = compile({ sources: ['PlanExportUI.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { PlanExportUI } = sb.ctx.__wbRuntime.getModule('PlanExportUI.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const oldResult = {
              meta: { snapshot_ref: tok('1') },
              data: {
                plan: { plan_ref: ref(1), display_name: '计划V1' },
                scope: { range_start: null, range_end: null },
                task_count: 1,
                tasks: [{ name: '轴C' }],
              },
            };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PlanExportUI, { result: oldResult, taskFacts: oldResult.data.tasks, query: '齿轮', disabled: false })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            assert(el.textContent.includes('找到 0 道安排'), 'MINOR 6: initial matchedCount from old tasks is 0');
            assert.equal(prepareCalls, 0, '导出弹窗对宿主同一结果直接复用已准备的任务事实，不重新准备');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV'));
            await sb.turns();
            // Refresh failed -> stale MUST remain true even after close & reopen!
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            const dlBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV');
            assert.equal(dlBtn.disabled, true, 'MINOR 6: stale parent ticket stays blocked after failed refresh + close/reopen');
            assert.equal(sb.document.find(n => n.attributes['data-plan-format-disabled']).attributes['data-plan-format-disabled'], 'true', 'B4: stale PlanExportUI locks format selector');
            const recheckBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新核对最新计划');
            assert(recheckBtn, 'MINOR 6: recheck button remains visible after reopen');
            wsShouldFail = false;
            sb.click(recheckBtn);
            await sb.turns();
            assert(el.textContent.includes('找到 2 道安排'), 'MINOR 6: live matchedCount recomputed from refreshed current.data.tasks');
            assert.equal(prepareCalls, 1, '重新核对拿到新结果对象时按新对象准备一次任务事实');
            assert.deepEqual(wsOptions.map(o => o && o.includeAllTasks), [true, true], 'OD04: non-empty query refresh fetches all task pages');
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, false, 'MINOR 6: fresh snapshot unlocks download');
            assert.equal(sb.document.find(n => n.attributes['data-plan-format-disabled']).attributes['data-plan-format-disabled'], 'false', 'B4: fresh snapshot unlocks PlanExportUI format selector');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 6. MINOR 7: RunDecisionExport.Export persists stale across reopen, locks format/section controls, and ignores stale_write
          {
            let exportErr = Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409 });
            let refreshed = 0;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'RunDecisionAPI.js': { decisionExport: async () => { throw exportErr; } },
              'ResourceControls.jsx': simpleControlsStub(R),
              'shared/network/transport.js': { saveBlob() {} },
              'WorkbenchTerms.js': { download_started: String },
            };
            const compiled = compile({ sources: ['RunDecisionExport.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { Export } = sb.ctx.__wbRuntime.getModule('RunDecisionExport.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const res = {
              meta: { snapshot_ref: tok('1') },
              data: {
                run_ref: ref(1), candidates: [{}], metric_definitions: [{}],
                scope: { comparison_mode: 'official', resource_view: 'all', selected_candidate_ref: ref(2), range_start: null, range_end: null },
              },
            };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Export, {
              result: res, initialSection: 'overview', filterQuery: {}, onRefresh: () => { refreshed++; },
            })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出方案对比'));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 XLSX'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出方案对比'));
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 XLSX').disabled, true, 'MINOR 7: stale decision export stays blocked after reopen');
            assert(sb.document.findAll(n => n.tagName === 'INPUT' && n.attributes.type === 'radio').every(r => r.disabled), 'B4: stale decision export locks format radios');
            assert.equal(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '方案对比导出内容').disabled, true, 'B4: stale decision export locks section select');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新后重新核对'));
            assert.equal(refreshed, 1, 'MINOR 7: onRefresh invoked from stale export modal');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            const sbDH = createReact18Sandbox({});
            const Rdh = sbDH.ctx.React;
            // 历史走势经公开页挂载：读取边界答一份历史响应，页面读成功后打开导出，下载遇到快照过期。
            const historyRead = { ok: true, schema_version: 1, warnings: [], meta: { request_ref: tok('a'), source: 'production', time_basis: 'factory_local', snapshot_ref: tok('1'), as_of: '2026-10-14T12:00:00' },
              data: { metric_definitions: [], entries: [], page: { number: 1, size: 20, total: 0, pages: 1, has_more: false }, totals: { run: 0, official: 0, filtered: 0 }, filters: { timeline: 'run' }, selection: { entry: null, reference: null } } };
            sbDH.ctx.__wbStubs = {
              'DecisionHistoryAPI.js': { read: async () => historyRead, historyExport: async () => { throw exportErr; } },
              'ResourceControls.jsx': simpleControlsStub(Rdh),
              'WorkbenchFormat.js': {},
              'WorkbenchTerms.js': { download_started: String },
              'WorkbenchDatePickerModel.js': {},
              'shared/network/transport.js': { saveBlob() {} },
              'shared/session/query.js': {},
              'WorkbenchPageContext.jsx': {},
              'DecisionHistoryChart.jsx': { Chart: () => null },
              'DecisionHistoryDetails.jsx': { Details: () => null, Sources: () => null },
              'WorkbenchReferences.jsx': { WorkbenchError: () => null },
            };
            const cDH = compile({ sources: ['DecisionHistoryWorkspace.jsx'].map(readSrc), check_combined: false });
            for (const out of cDH.outputs) vm.runInContext(out.code, sbDH.ctx, { filename: out.path });
            const { DecisionHistoryWorkspace } = sbDH.ctx.__wbRuntime.getModule('DecisionHistoryWorkspace.jsx');
            const dhEl = sbDH.document.body.appendChild(sbDH.document.createElement('div'));
            const dhRoot = sbDH.ctx.ReactDOM.createRoot(dhEl);
            sbDH.ctx.ReactDOM.flushSync(() => dhRoot.render(Rdh.createElement(DecisionHistoryWorkspace, {
              initialContext: {}, pageContext: {}, onNavigate() {}, renderTopics: () => null,
            })));
            await sbDH.turns();
            sbDH.click(sbDH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出历史'));
            sbDH.click(sbDH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 XLSX'));
            await sbDH.turns();
            assert.equal(sbDH.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '历史导出文件格式').disabled, true, 'B4: stale DecisionHistory export locks format select');
            assert.equal(sbDH.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '历史导出内容').disabled, true, 'B4: stale DecisionHistory export locks section select');
            sbDH.ctx.ReactDOM.flushSync(() => dhRoot.unmount());
          }

          // 7. MINOR 8: ReportCatalog cross-plan switch fires 1 GET directly with new plan + page:1 + no old snapshot_ref
          {
            const reads = [];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'ReportControls.jsx': {
                Button: simpleControlsStub(R).Button, ErrorBox: () => null,
                Page: ({ onChange }) => R.createElement('button', { 'data-page-2': 'true', onClick: () => onChange({ page: 2 }) }, '第2页'),
              },
              'ReportTable.jsx': { Table: () => null },
              'WorkbenchTerms.js': { download_started: String },
              'ReportAPI.js': {
                scope: s => s,
                catalog: async (kind, input) => {
                  reads.push({ kind, input: { ...input } });
                  return {
                    meta: { snapshot_ref: 'child-' + reads.length },
                    data: { columns: [], rows: [], data_gaps: [], scope: {}, page: { number: input.page, size: 10, total: 20, sort: [{ field: 'batch_label', direction: 'asc' }] } },
                  };
                },
                download: async () => ({ filename: 'x.xlsx' }),
              },
            };
            const compiled = compile({ sources: ['shared/session/query.js', 'ReportCatalog.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const Catalog = sb.ctx.__wbRuntime.getModule('ReportCatalog.jsx').default;
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Catalog, { scope: { source: 'production', plan_ref: ref(1) }, snapshot: 'p1-snap' })));
            await sb.turns();
            sb.click(sb.document.find(n => n.attributes['data-page-2'] === 'true'));
            await sb.turns();
            assert.equal(reads.length, 2);
            assert.equal(reads[1].input.page, 2);
            assert.equal(reads[1].input.snapshot_ref, 'child-1');
            // Cross-plan switch to plan 2 -> MUST fire ONLY 1 GET with page: 1 and NO old child snapshot_ref!
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Catalog, { scope: { source: 'production', plan_ref: ref(2) }, snapshot: 'p2-snap' })));
            await sb.turns();
            assert.equal(reads.length, 3, 'MINOR 8: cross-plan switch fires exactly 1 GET (not 2)');
            assert.equal(reads[2].input.plan_ref, ref(2));
            assert.equal(reads[2].input.page, 1);
            assert.equal(reads[2].input.snapshot_ref, undefined, 'MINOR 8: cross-plan switch drops old child snapshot_ref on first render');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 8. MINOR 9: useSnapshotTicket marks needsRefresh=true when retry after refresh also throws snapshot_stale, and drops dead current()
          {
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const compiled = compile({ sources: ['shared/session/query.js'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { useSnapshotTicket } = sb.ctx.__wbRuntime.getModule('shared/session/query.js');
            let ticket = null, refreshCount = 0;
            function Probe() {
              ticket = useSnapshotTicket('snap-0', async () => 'snap-' + (++refreshCount));
              return null;
            }
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Probe)));
            assert.equal('current' in ticket, false, 'MINOR 9: dead current() removed from useSnapshotTicket');
            await assert.rejects(
              ticket.withFresh(async () => { throw Object.assign(new Error('stale'), { code: 'snapshot_stale' }); }, { isAlive: () => true }),
              err => err.code === 'snapshot_stale'
            );
            assert.equal(refreshCount, 1);
            const seenSnaps = [];
            await ticket.withFresh(async s => { seenSnaps.push(s); return 'ok'; }, { isAlive: () => true });
            assert.equal(refreshCount, 2, 'MINOR 9: second stale on retry sets needsRefresh so next call refreshes first');
            assert.deepEqual(seenSnaps, ['snap-2']);
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 9. MINOR 11: ProcessCollectionActions uses create-specific vs bulk-delete-specific discard confirmation copy
          {
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const guardMessages = []; let confirmLeaveCalls = 0;
            sb.ctx.__wbStubs = {
              'ProcessAPI.js': { list: async () => ({ meta: { snapshot_ref: tok('s') }, data: {} }), bulkPreview: async () => ({}) },
              'ProcessContract.js': {},
              'ProcessActionContract.js': { createReason: () => '', blocked: () => '', createInput: d => d },
              'shared/session/query.js': { useQuery: () => ({ result: null, loading: false, error: null }), useSnapshotTicket: () => ({ markStale() {}, withFresh: fn => fn(tok('s')) }) },
              'ResourceControls.jsx': simpleControlsStub(R),
              'ResourceForms.jsx': { Feedback: () => null },
              'ProcessActionPreview.jsx': () => null,
              'WorkbenchTerms.js': { outcomes: { stale: '过期' }, refresh_latest: '刷新最新资料', accept_latest: '接受最新资料' },
              'WorkbenchGuards.js': { useDirtyGuard: opts => { if (opts && opts.dirty) guardMessages.push(opts.message); return 'g'; }, confirmLeave: async () => { confirmLeaveCalls += 1; return false; } },
            };
            const compiled = compile({ sources: ['shared/session/preview-session.js', 'shared/session/write-basis.js', 'ProcessCollectionActions.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { ProcessCollectionActions } = sb.ctx.__wbRuntime.getModule('ProcessCollectionActions.jsx');
            const { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const createCmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection: () => false });
            const createList = { meta: { source: 'production', snapshot_ref: tok('s') }, data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
            const CreateHost = props => R.createElement(ProcessCollectionActions, { ...props, basis: useWriteBasis(props.command.ledger, createList) });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(CreateHost, {
              request: { mode: 'create', scope: {}, refs: [], snapshot_ref: tok('s'), page_size: 20 },
              command: createCmd, onClose() {}, onCommitted() {}, onOpen() {},
            })));
            await sb.turns();
            sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '图号'), { target: { value: 'P-100' } });
            await sb.turns();
            sb.click(sb.document.find(n => n.attributes['data-modal-close'] === 'true'));
            await sb.turns();
            assert(confirmLeaveCalls >= 1, 'MINOR 11: create mode delegates dirty close to WorkbenchGuards.confirmLeave');
            assert(!sb.document.find(n => n.attributes['data-modal'] === '放弃新增零件的填写内容？'), 'MINOR 11: no private discard modal');
            assert(guardMessages.some(msg => msg.includes('新增零件') && !msg.includes('批量删除')), 'MINOR 11: create mode registers create-specific guard message');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 10. R6 MAJOR 1 + MINOR 2: BatchMaterialEditor numeric equivalence (10 vs 10.0, 2 vs "2") & removed-row remote edit cancels removal
          {
            let reviewResponse = null;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': simpleControlsStub(R),
              'ResourceForms.jsx': { Feedback: () => null },
              'BatchContract.js': {},
              'BatchAPI.js': {
                materialChoices: async () => ({ meta: { snapshot_ref: tok('m') }, data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 } } }),
                detail: async () => reviewResponse,
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'r6-mat', confirmLeave: async () => true },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
              'shared/session/query.js': { useQuery: () => ({ result: null, loading: false, error: null, reload() {} }) },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
            const op1 = ref(31), mat1 = ref(32), mat2 = ref(33);
            const baseEntity = {
              ref: ref(30), business_code: 'B-R6', fields: { quantity: 10 },
              operations: [{ ref: op1, sequence: 10, label: '粗车', piece_id: null }],
              materials: {
                requirements: [
                  { row_key: 'rk-a', material_ref: mat1, business_code: 'M-A', label: '铝料', unit: 'kg', required_quantity: 10, available_quantity: 5, operation_ref: op1, arrivals: [{ arrival_date: '2026-10-10', quantity: 2 }], issues: [] },
                  { row_key: 'rk-b', material_ref: mat2, business_code: 'M-B', label: '铜料', unit: 'kg', required_quantity: 8, available_quantity: 0, operation_ref: null, arrivals: [], issues: [] },
                ],
              },
              write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
            };
            const submitted = [];
            const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, runRefresh: fn => fn(), submit: async (_k, _a, _r, _c, payload) => submitted.push(payload), reset: () => true, abandon: () => true });
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MatHost, { source: { meta: {}, data: baseEntity }, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
            // (a) Format-only change: local types "10.0" and arrival quantity "2.0"; remote keeps 10 and 2 -> ZERO conflict!
            sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-A需求量'), { target: { value: '10.0' } });
            sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-A第1次到料数量'), { target: { value: '2.0' } });
            reviewResponse = {
              data: {
                ...baseEntity,
                materials: {
                  requirements: [
                    { ...baseEntity.materials.requirements[0], required_quantity: 10, arrivals: [{ arrival_date: '2026-10-10', quantity: 2 }] },
                    baseEntity.materials.requirements[1],
                  ],
                },
                write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            assert(!sb.document.find(n => n.attributes.role === 'alert'), 'R6 MINOR 2: 10.0 vs 10 and 2.0 vs 2 produce zero false conflict');
            // (b) Local removes M-B, remote concurrently adds an arrival on M-B -> removal cancelled, remote row kept, conflict alert shown!
            const removeBtns = sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '移除需求');
            sb.click(removeBtns[1]); // remove M-B
            reviewResponse = {
              data: {
                ...baseEntity,
                materials: {
                  requirements: [
                    baseEntity.materials.requirements[0],
                    { ...baseEntity.materials.requirements[1], arrivals: [{ arrival_date: '2026-11-01', quantity: 3 }] },
                  ],
                },
                write_context: { write_token: tok('3'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            const rmAlert = sb.document.find(n => n.attributes.role === 'alert');
            assert(rmAlert && rmAlert.textContent.includes('M-B 在最新资料中已有新改动，已取消移除'), 'R6 MAJOR 1: concurrent edit on removed row cancels removal and warns user');
            assert(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-B第1次到料数量'), 'R6 MAJOR 1: remote arrival row is preserved in merged table');
            assert(!el.textContent.includes('本次将移除'), 'R6 MAJOR 1: removed_keys cleared for cancelled removal');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 11. R6 MAJOR 2: OperatorCalendarPanel clearDay obeys staleDraft and acceptStaleDraft resets clearing
          {
            let monthVer = 1;
            const submissions = [];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const makeMonth = (month, remark, calRef) => ({
              meta: { source: 'production' }, warnings: [],
              data: {
                ...month, operator_ref: ref(1), as_of: '2026-10-20T09:00:00', time_basis: 'factory_local',
                previous_month: null, next_month: null, stats: { configured: 1, work_days: 0 },
                days: [{ date: String(month.year).padStart(4, '0') + '-' + String(month.month).padStart(2, '0') + '-01', day: 1, weekday: 3, is_weekend: false, is_today: false, explicit: true, calendar_ref: calRef, periods: [], day_type: 'holiday', efficiency: 1, allow_normal: 'no', allow_urgent: 'no', remark, default_periods: [] }],
                write_context: { write_token: tok(String(monthVer)), capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] },
              },
            });
            sb.ctx.__wbStubs = {
              'resource-contract.js': { blocked: () => '', monthGrid: days => days },
              'OperatorCalendarContract.js': {
                draftOf: day => ({ type: day.day_type === 'holiday' ? 'rest' : 'work', periods: day.periods || [], eff: 100, allowNormal: 'no', allowUrgent: 'no', note: day.remark || '' }),
                tag: () => ({ tone: 'rest', text: '休息' }),
                input: d => d,
              },
              'resource-api.js': { forNamespace: () => ({ query: async (_path, month) => makeMonth(month, monthVer === 1 ? 'v1' : 'v2', ref(monthVer)), preview: async () => ({}) }) },
              'ResourceControls.jsx': simpleControlsStub(R),
              'WorkPeriodFields.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'op-cal', confirmLeave: async () => true },
              'WorkbenchTerms.js': { personal_calendar: '个人日历' },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'OperatorCalendarPanel.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { OperatorCalendarPanel } = sb.ctx.__wbRuntime.getModule('OperatorCalendarPanel.jsx');
            const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, revoked: false, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection: () => false, submit: (...args) => submissions.push(args) });
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(OperatorCalendarPanel, {
              entity: { ref: ref(1), business_code: 'OP-1' }, command: cmd, onClose() {}, reloadList: async () => {}, Feedback: () => null, externalRevision: 0,
            })));
            await sb.turns();
            sb.click(sb.document.find(n => n.attributes && n.attributes['data-operator-calendar-date']));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除单独设置'));
            assert(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认清除，恢复默认'), 'Entered clearing step');
            // Refresh month with changed day -> staleDraft becomes true while still in clearing step!
            monthVer = 2;
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新本月'));
            await sb.turns();
            const confirmClearBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认清除，恢复默认');
            assert.equal(confirmClearBtn.disabled, true, 'R6 MAJOR 2: confirm clear button disabled when staleDraft');
            assert(confirmClearBtn.attributes['data-reason'].includes('请先采用最新配置后再清除'), 'R6 MAJOR 2: clearReason explains staleDraft');
            sb.click(confirmClearBtn);
            assert.equal(submissions.length, 0, 'R6 MAJOR 2: clearDay blocked during staleDraft');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新配置并重新填写'));
            await sb.turns();
            assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认清除，恢复默认'), 'R6 MAJOR 2: acceptStaleDraft resets clearing=false');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 12. R6 MAJOR 4 + MINOR 10: SystemMaintenanceConfig abandons unconfirmed on tab leave; Outcome replay button respects command.locked
          {
            let abandoned = 0;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const fields = [{ key: 'auto_backup_enabled', label: '自动备份', group: 'backup', switch: true }];
            const cfgBase = { values: { auto_backup_enabled: 'yes' }, defaulted_fields: [], write_context: { write_token: tok('t') } };
            // 与真实 useQuery 一致：同一读取身份的结果是同一个对象。
            const cfgRead = { data: cfgBase };
            sb.ctx.__wbStubs = {
              'SystemMaintenanceAPI.js': { fields, read: async () => ({ data: cfgBase }), normalize: v => ({ valid: true, values: v, errors: {} }), actions: { config: '保存配置' } },
              'SystemMaintenanceControls.jsx': {
                Button: simpleControlsStub(R).Button, ErrorBox: () => null, Preferences: () => null,
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-g', confirmLeave: async () => true },
              'ResourceControls.jsx': simpleControlsStub(R),
              'resource-contract.js': { fieldErrors: () => [], fieldMessages: () => [] },
              'shared/session/query.js': { useQuery: () => ({ result: cfgRead, loading: false, error: null }) },
            };
            const compiled = compile({ sources: ['SystemMaintenanceConfig.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { SystemMaintenanceConfig } = sb.ctx.__wbRuntime.getModule('SystemMaintenanceConfig.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const ledger = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js').createBasisLedger();
            const cmd = { busy: false, locked: false, lockedReason: '', configUnconfirmed: true, configReplayLocked: false, configReplayReason: '', configRefreshing: false, ledger, isConfigBusy: () => false, abandonConfig() { abandoned++; }, clearConfigRejection() {}, replayConfig() {}, execute() {} };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemMaintenanceConfig, { revision: 1, command: cmd, active: true, tab: 'config' })));
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemMaintenanceConfig, { revision: 1, command: cmd, active: false, tab: 'overview' })));
            assert.equal(abandoned, 1, 'R6 MAJOR 4: leaving config tab while configUnconfirmed abandons unconfirmed intent');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            const sbCtrl = createReact18Sandbox({});
            const Rc = sbCtrl.ctx.React;
            sbCtrl.ctx.__wbStubs = {
              'SystemMaintenanceAPI.js': { actions: {} },
              'SystemRestoreStatus.js': { labels: {} },
              'ResourceControls.jsx': simpleControlsStub(Rc),
              'shared/ui/icons.jsx': { SMIcon: () => null },
              'WorkbenchReferences.jsx': { WorkbenchError: () => null, WorkbenchReference: () => null },
              'WorkbenchFormat.js': { dateTime: String },
            };
            const cCtrl = compile({ sources: ['SystemMaintenanceControls.jsx'].map(readSrc), check_combined: false });
            for (const out of cCtrl.outputs) vm.runInContext(out.code, sbCtrl.ctx, { filename: out.path });
            const { Outcome } = sbCtrl.ctx.__wbRuntime.getModule('SystemMaintenanceControls.jsx');
            const cEl = sbCtrl.document.body.appendChild(sbCtrl.document.createElement('div'));
            const cRoot = sbCtrl.ctx.ReactDOM.createRoot(cEl);
            sbCtrl.ctx.ReactDOM.flushSync(() => cRoot.render(Rc.createElement(Outcome, {
              command: { intent: { summary: '保存配置' }, result: null, error: null, busy: false, maintenanceRequired: false, configUnconfirmed: true, configReplayLocked: true, configReplayReason: '正在执行维护操作。', configRefreshing: false, replayConfig() {}, acknowledge() {} },
            })));
            const replayBtn = sbCtrl.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果');
            assert.equal(replayBtn.disabled, true, 'R6 MINOR 10: Outcome replay button disabled when configReplayLocked');
            assert.equal(replayBtn.attributes['data-reason'], '正在执行维护操作。', 'R6 MINOR 10: Outcome replay button shows configReplayReason');
            sbCtrl.ctx.ReactDOM.flushSync(() => cRoot.unmount());
          }

          // 13. R6 MAJOR 5 + MINOR 9: TrialSession.isUnconfirmed + TrialWorkspace busy/unconfirmed switch guard + TrialCatalog recheckSource exits choosing
          {
            let resolveLeave = null;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            let unconfirmedNow = false, abandonCalls = 0, busyNow = true;
            let ganttProps = null, twLedger = null;
            sb.ctx.__wbStubs = {
              'TrialAPI.js': { read: async () => ({ meta: { as_of: '2026-10-10T08:00:00' }, data: { draft_ref: ref(1), status: 'editing', base: { plan_ref: ref(2) }, base_identity: { plan_ref: ref(2), version: 1, kind: 'official', is_current_official: true, display_name: '正式采用方案' }, baseline: { version: 1 }, baseline_freshness: { current: true, baseline: { plan_ref: ref(2), version: 1 }, current_official: { plan_ref: ref(2), version: 1 }, message: null }, time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-11T08:00:00' }, comparison: { delivery_summary: {} }, validation: { constraints_status: 'valid' }, write_context: { write_token: tok('w'), capabilities: { 'trial.save': true, 'trial.discard': true } }, tasks: [], unplanned_operations: [] } }) },
              'TrialContract.js': { target: v => v, check() {}, originTask: () => null },
              'TrialControls.jsx': { Button: simpleControlsStub(R).Button, Modal: simpleControlsStub(R).Modal, ErrorBox: () => null, Download: () => null },
              'TrialSession.js': {
                useCommands: () => {
                  const twFrozen = Object.freeze({ requestKey: 'tw-1' });
                  return {
                    get busy() { return busyNow; },
                    error: null, ledger: twLedger,
                    unconfirmed: false, // stale closure value on purpose!
                    isUnconfirmed: () => unconfirmedNow,
                    frozen: () => (unconfirmedNow ? twFrozen : null),
                    execute: async () => false, replay: async () => false,
                    abandon: () => { abandonCalls++; unconfirmedNow = false; }, clearRejection() {},
                  };
                },
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'tw-g', confirmLeave: () => new Promise(r => { resolveLeave = r; }) },
              'WorkbenchTerms.js': { trial_draft_status: String, delivery_coverage: () => '', trial_constraint_status: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchCaption.jsx': { useCaption() {} },
              'DecisionHistoryAPI.js': { historyOrigin: () => null },
              'WorkbenchFormat.js': { dateTime: String, compactRange: () => '', rangeWithTitle: () => ({ text: '', title: '' }) },
              'TrialCatalog.jsx': { Directory: () => null, Create: () => null },
              'TrialResults.jsx': { Summary: () => null, Results: () => null },
              'TrialGantt.jsx': props => { ganttProps = props; return null; },
              'TrialDetails.jsx': () => null,
              'shared/session/query.js': { useQuery: () => ({ result: { meta: { as_of: '2026-10-10T08:00:00' }, data: { draft_ref: ref(1), status: 'editing', base: { plan_ref: ref(2) }, base_identity: { plan_ref: ref(2), version: 1, kind: 'official', is_current_official: true, display_name: '正式采用方案' }, baseline: { version: 1 }, baseline_freshness: { current: true, baseline: { plan_ref: ref(2), version: 1 }, current_official: { plan_ref: ref(2), version: 1 }, message: null }, time_scope: { start: '2026-10-10T08:00:00', end: '2026-10-11T08:00:00' }, comparison: { delivery_summary: {} }, validation: { constraints_status: 'valid' }, write_context: { write_token: tok('w'), capabilities: { 'trial.save': true, 'trial.discard': true } }, tasks: [], unplanned_operations: [] } }, loading: false, error: null }) },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'TrialWorkspace.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { TrialWorkspaceSession } = sb.ctx.__wbRuntime.getModule('TrialWorkspace.jsx');
            twLedger = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js').createBasisLedger();
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(TrialWorkspaceSession, { initialTarget: { draft_ref: ref(1) }, onNavigate() {}, renderAdoption: () => null, onTargetChange() {} })));
            // While busy, select & toggleDetails must immediately return false without prompting
            assert.equal(await ganttProps.onInspect(ref(9)), false, 'R6 MAJOR 5: select blocked while commands.busy');
            assert.equal(await ganttProps.onToggleDetails(), false, 'R6 MAJOR 5: toggleDetails blocked while commands.busy');
            assert.equal(resolveLeave, null, 'R6 MAJOR 5: no confirmLeave while commands.busy');
            // When not busy, start select -> while awaiting confirmLeave, command settles as unconfirmed -> guard reads live isUnconfirmed() and calls abandon()!
            busyNow = false;
            const pendingSelect = ganttProps.onInspect(ref(9));
            unconfirmedNow = true;
            resolveLeave(true);
            assert.equal(await pendingSelect, true);
            assert.equal(abandonCalls, 1, 'R6 MAJOR 5: guard uses live commands.isUnconfirmed() and abandons after confirmLeave');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            // R6 MINOR 9: TrialCatalog.Create recheckSource exits choosing mode
            const sbCat = createReact18Sandbox({});
            const Rc = sbCat.ctx.React;
            sbCat.ctx.__wbStubs = {
              'TrialAPI.js': { createInput: (b, s) => ({ b, s }), preview: async () => ({ data: { base_identity: { plan_ref: ref(1), version: 1, kind: 'official', is_current_official: true, display_name: '正式采用方案' }, task_count: 3, validation: { issues: [] }, write_context: { write_token: tok('w') } } }) },
              'PlanAPI.js': { catalog: async () => ({ meta: { snapshot_ref: tok('p') }, data: { plans: [], page: { has_more: false } } }) },
              'RunHistoryAPI.js': { scope: q => q, catalog: async () => ({ meta: { snapshot_ref: tok('h') }, data: { runs: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
              'RunCandidateAPI.js': { catalog: async () => ({ meta: { snapshot_ref: tok('c') }, data: { candidates: [], page: { number: 1, size: 10, total: 0, pages: 1 } } }) },
              'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', candidate_status: String, trial_draft_statuses: {}, trial_draft_status: String },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'cat-g', confirmLeave: async () => true },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceControls.jsx': simpleControlsStub(Rc),
              'WorkbenchFormat.js': { compactDateTime: String, number: String, percent: String, hours: String },
              'WorkbenchControls.jsx': { Pager: () => null },
              'TrialExport.js': {},
              'shared/network/transport.js': { saveBlob() {} },
            };
            const cCat = compile({ sources: ['shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/write-basis.js', 'TrialControls.jsx', 'TrialCatalog.jsx'].map(readSrc), check_combined: false });
            for (const out of cCat.outputs) vm.runInContext(out.code, sbCat.ctx, { filename: out.path });
            const { Create } = sbCat.ctx.__wbRuntime.getModule('TrialCatalog.jsx');
            const catEl = sbCat.document.body.appendChild(sbCat.document.createElement('div'));
            const catRoot = sbCat.ctx.ReactDOM.createRoot(catEl);
            const catCmds = { busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, rejection: null, error: null, execute() {}, replay() {}, runRefresh: fn => fn(), abandon() {}, clearRejection() {} };
            sbCat.ctx.ReactDOM.flushSync(() => catRoot.render(Rc.createElement(Create, { initialBase: { plan_ref: ref(1) }, initialScope: {}, commands: catCmds, onClose() {}, fixedBase: false })));
            await sbCat.turns();
            sbCat.click(sbCat.document.find(n => n.tagName === 'BUTTON' && n.textContent === '更换来源'));
            await sbCat.turns();
            assert(sbCat.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增草稿').attributes['data-reason'].includes('请先完成来源选择'), 'Entered choosing state');
            sbCat.click(sbCat.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对原来源'));
            await sbCat.turns();
            assert(!sbCat.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认新增草稿').attributes['data-reason'].includes('请先完成来源选择'), 'R6 MINOR 9: recheckSource exits choosing state');
            sbCat.ctx.ReactDOM.flushSync(() => catRoot.unmount());
          }

          // 14. R6 MAJOR 6: RunJobPanel acceptedRunRef notice & inspect lock when user stays on page, cleared on new input_ref
          {
            let previewCalls = 0;
            const navCalls = [];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
              'resource-contract.js': { fieldErrors: () => [], stale: () => false },
              'RunGenerationContract.js': { searchDepthTier: () => true },
              'WorkbenchReferences.jsx': { WorkbenchError: () => null },
              'RunJobAPI.js': {
                preview: async inputRef => {
                  previewCalls++;
                  return { input_ref: inputRef, write_context: { write_token: tok('w'), capabilities: { 'scheduling.run': true }, blocked_reasons: [] } };
                },
                accept: async () => ({ ok: true, result: 'accepted', run_ref: ref(77), receipt_ref: tok('a'), replayed: false }),
              },
              'PreflightControls.jsx': { Reasons: () => null },
              'RunJobControls.jsx': {
                Button: simpleControlsStub(R).Button, Scope: () => null,
                Confirmation: ({ onConfirm }) => R.createElement('button', { 'data-confirm-run': 'true', onClick: onConfirm }, '确认排产'),
              },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'RunJobPanel.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { RunJobPanel } = sb.ctx.__wbRuntime.getModule('RunJobPanel.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const makePref = id => ({ input_ref: tok(id), normalized_input: { batch_refs: [ref(1)] }, selected_batch_refs: [ref(1)], chassis_batch_refs: [], effective_batch_refs: [ref(1)], effective_config: {}, included_batches: [], excluded_batches: [], counts: { selected_tasks: 1 }, run_options: { search_depth_tier: 'standard' }, blockers: [] });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(RunJobPanel, {
              preflight: makePref('1'), preflightOwner: null, onRecheck: async () => ({ data: makePref('1'), commit: () => true }),
              onNavigate: (...args) => navCalls.push(args), // simulates user staying on page
            })));
            await sb.turns();
            assert.equal(previewCalls, 0, 'Mount does not auto-request /runs/preview');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产'));
            await sb.turns();
            sb.click(sb.document.find(n => n.attributes && n.attributes['data-confirm-run'] === 'true'));
            await sb.turns();
            assert(el.textContent.includes(ref(77)), 'R6 MAJOR 6: acceptedRunRef displayed in-place when user stays on page');
            const startBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产');
            assert.equal(startBtn.disabled, true, 'R6 MAJOR 6: inspect disabled for same accepted input_ref');
            const progressBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看本次排产进度');
            assert(progressBtn, 'R6 MAJOR 6: progress jump button visible');
            sb.click(progressBtn);
            assert.equal(navCalls.length, 2, 'R6 MAJOR 6: progress button navigates to accepted run_ref');
            assert.equal(navCalls[1][1].run_ref, ref(77));
            // Changing to a new input_ref clears acceptedRunRef and re-enables explicit inspect!
            const beforeNewPref = previewCalls;
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(RunJobPanel, {
              preflight: makePref('2'), preflightOwner: null, onRecheck: async () => ({ data: makePref('2'), commit: () => true }),
              onNavigate: (...args) => navCalls.push(args),
            })));
            await sb.turns();
            assert(!el.textContent.includes(ref(77)), 'R6 MAJOR 6: acceptedRunRef cleared on new input_ref');
            assert.equal(previewCalls, beforeNewPref, 'R6 MAJOR 6: new input_ref does not auto-request /runs/preview');
            const startBtn2 = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并开始排产');
            assert.equal(startBtn2.disabled, false, 'R6 MAJOR 6: new input_ref re-enables inspect button');
            sb.click(startBtn2);
            await sb.turns();
            assert.equal(previewCalls, beforeNewPref + 1, 'R6 MAJOR 6: explicit click on new input_ref runs inspect without stale frame block');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 15. R6 MINOR 1: SystemRestorePanel keeps restart banner when viewing historical job while host restore succeeded
          {
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const activeJob = '1'.repeat(32), historyJob = '2'.repeat(32);
            const makeOp = jobRef => ({ job_ref: jobRef, action: 'restore', state: 'succeeded', state_label: '已完成', terminal: true, code: 'restored', message: '完成 ' + jobRef.slice(0, 4), filename: 'bk.db', protection_filename: 'prot.db', database_origin: 'selected_backup', action_origin: '来自所选备份', audit_persisted: true, updated_at: '2026-10-10T08:05:00', history: [], source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' }, source_facts: [{ label: '所选备份文件', value: '文件信息未变' }] });
            const stoppedHost = { state: 'restart_required', restart_required: true, operations_available: false, job_ref: activeJob };
            let lookupCalls = 0;
            sb.ctx.ReactDOM.createPortal = x => x;
            sb.document.getElementById = () => null;
            sb.ctx.history = { state: null, replaceState() {} };
            sb.ctx.__wbStubs = {
              'SystemMaintenanceAPI.js': {
                lookupJob: async id => { lookupCalls++; return { kind: 'file_operation', operation: makeOp(id), host: stoppedHost }; },
              },
              'SystemMaintenanceControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchFormat.js': { dateTime: String },
              'WorkbenchTerms.js': { download_started: String },
            };
            const compiled = compile({ sources: ['SystemRestoreStatus.js', 'SystemRestorePanel.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { SystemRestorePanel } = sb.ctx.__wbRuntime.getModule('SystemRestorePanel.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemRestorePanel, {
              command: { host: stoppedHost, busy: false, hostBusy: false, result: { kind: 'file_operation', operation: makeOp(activeJob) }, inspectHost() {}, syncLookup() {} },
              theme: 'light', onSetTheme() {},
            })));
            sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '查询编号'), { target: { value: historyJob } });
            const form = sb.document.find(n => n.tagName === 'FORM');
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(form).onSubmit({ preventDefault() {} }));
            await sb.turns();
            assert.equal(lookupCalls, 1, 'R6 MINOR 1: single lookupJob when activeOp is already known from command.result');
            assert(el.textContent.includes('维护已结束，请重启整个软件'), 'R6 MINOR 1: header keeps restart-required title when viewing historical job');
            assert(el.textContent.includes('当前显示历史维护记录；软件仍处于维护停止状态'), 'R6 MINOR 1: historical record banner shown');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 16. R6 MINOR 4: PlanExportUI empty-query 409 refresh skips /tasks; closed modal skips completeTasks; reopen completes pages without fake partial count
          {
            let wsCalls = 0, completeCalls = 0, finishComplete = null;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'ResourceControls.jsx': simpleControlsStub(R),
              'PlanGanttModel.js': {
                scopeCaption: () => '完整计划',
                prepareTasks: d => d.tasks || [],
                matching: (tasks, q) => tasks.filter(t => t.name.includes(q)),
              },
              'PlanGantt.jsx': { PlanSegmentUI: () => null },
              'WorkbenchTerms.js': { download_started: String },
              'shared/network/transport.js': { saveBlob() {} },
              'PlanAPI.js': {
                export: async () => { throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409 }); },
                workspace: async (planRef, _wsScope, _signal, options) => {
                  wsCalls++;
                  const page1 = Array.from({ length: 5000 }, (_, i) => ({ name: i === 0 ? '齿轮A' : '轴' + i }));
                  return {
                    meta: { snapshot_ref: tok('2') },
                    data: {
                      plan: { plan_ref: planRef, display_name: '计划V2' },
                      scope: { range_start: null, range_end: null },
                      task_count: 5001, tasks_complete: Boolean(options && options.includeAllTasks),
                      tasks: page1,
                    },
                  };
                },
                completeTasks: env => {
                  completeCalls++;
                  return new Promise(resolve => {
                    finishComplete = () => resolve({
                      ...env,
                      data: { ...env.data, tasks_complete: true, tasks: [...env.data.tasks, { name: '齿轮B' }] },
                    });
                  });
                },
              },
            };
            const compiled = compile({ sources: ['PlanExportUI.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { PlanExportUI } = sb.ctx.__wbRuntime.getModule('PlanExportUI.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const oldResult = { meta: { snapshot_ref: tok('1') }, data: { plan: { plan_ref: ref(1), display_name: '计划V1' }, scope: { range_start: null, range_end: null }, task_count: 1, tasks_complete: true, tasks: [{ name: '轴C' }] } };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PlanExportUI, { result: oldResult, taskFacts: oldResult.data.tasks, query: '', disabled: false })));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV'));
            await sb.turns();
            assert.equal(wsCalls, 1, 'R6 MINOR 4: empty query 409 refresh fetches lightweight workspace once');
            assert.equal(completeCalls, 0, 'R6 MINOR 4: empty query keeps single-request refresh');
            // Closing modal and typing a non-empty query must NOT trigger background completeTasks or lock toolbar button.
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PlanExportUI, { result: oldResult, taskFacts: oldResult.data.tasks, query: '齿轮', disabled: false })));
            await sb.turns();
            assert.equal(completeCalls, 0, 'R6 MINOR 4: closed modal does not fetch completeTasks while typing query');
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出').disabled, false, 'R6 MINOR 4: closed modal keeps toolbar export button unlocked');
            // Reopening modal triggers completeTasks; while incomplete, never show fake page-1 matchedCount and keep download disabled.
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
            await sb.turns();
            assert.equal(completeCalls, 1, 'R6 MINOR 4: reopening modal with non-empty query triggers PlanAPI.completeTasks');
            assert(!el.textContent.includes('找到 1 道安排'), 'R6 MINOR 4: incomplete page-1 tasks must not render fake matchedCount');
            assert(el.textContent.includes('正在核对搜索“齿轮”匹配的工序条数'), 'R6 MINOR 4: shows verifying status while completing tasks');
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, true, 'R6 MINOR 4: download disabled until tasks_complete becomes true');
            finishComplete();
            await sb.turns();
            assert(el.textContent.includes('找到 2 道安排'), 'R6 MINOR 4: matchedCount accurate after completing task pages');
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, false, 'R6 MINOR 4: download unlocked once tasks_complete becomes true');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // 17. R6 MINOR 6: FieldFiles suppresses 尚未写入报工 when command.busy; 外协两窗登记同一成员的真实拒票（stale_write）按票撤下预检
          {
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'FieldAPI.js': { previewFile: async () => ({ data: { preview_ref: tok('p'), expires_at: new Date(Date.now() + 600000).toISOString(), can_confirm: true, summary: { total: 1, changed: 1, unchanged: 0, blank: 0, rejected: 0 }, rows: [], write_context: { write_token: tok('w') } } }) },
              'FieldControls.jsx': { Button: simpleControlsStub(R).Button, Modal: simpleControlsStub(R).Modal, ErrorBox: () => null, Feedback: () => null, Conflicts: () => null },
              'shared/network/transport.js': { saveBlob() {} },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'ff-g', confirmLeave: async () => true },
              'shared/session/query.js': { useSnapshotTicket: () => ({ markStale() {}, withFresh: fn => fn(tok('s')) }) },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'FieldFiles.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { FieldFiles } = sb.ctx.__wbRuntime.getModule('FieldFiles.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const busyCmd = commandStub({ phase: 'sending', busy: true, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection: () => false });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldFiles, { scope: {}, snapshot: tok('s'), onRefreshSnapshot: async () => tok('s'), command: { ...busyCmd, phase: 'idle', busy: false }, reload: async () => {}, onImported() {}, onClose() {} })));
            const fileInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.change(fileInput, { target: { files: [{ name: 'r.xlsx', size: 100 }] } });
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sb.turns();
            assert(el.textContent.includes('尚未写入报工'), 'Preview shown before submit');
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldFiles, { scope: {}, snapshot: tok('s'), onRefreshSnapshot: async () => tok('s'), command: busyCmd, reload: async () => {}, onImported() {}, onClose() {} })));
            assert(!el.textContent.includes('尚未写入报工'), 'R6 MINOR 6: FieldFiles hides 尚未写入报工 while command.busy');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            // 外协编辑器：真实共享 command-session.useCommand + 真实预检会话 + 真实 Editor，只换外协契约的网络口。
            // 两窗登记同一成员，生产先核票，真实拒绝码是 stale_write：确认 P1 被拒即按票撤下预检、回到可编辑表单；
            // 重新预检拿到同串票的 P2（不被上一笔拒绝连坐）照常确认，实际 POST 依次是 P1、P2。
            const sbO = createReact18Sandbox({});
            const Ro = sbO.ctx.React;
            const osTarget = { kind: 'single', batch: { business_code: 'B1', label: '轴' }, supplier: { label: '电镀厂' }, part: { business_code: 'P-1', label: '轴' },
              operations: [{ operation_ref: ref(51), sequence: 10, label: '电镀', business_code: 'OP-10', piece: null }] };
            const osFacts = { sent: '2026-10-09T08:00:00', planned: '2026-10-11T08:00:00', returned: null, confirmedState: 'in_transit', returned_quantity: 0, last_arrival_at: null };
            const osItem = { outsourcing_ref: ref(50), latest_fact_ref: ref(52), target: osTarget, ...osFacts, target_quantity: 10 };
            const osPreviews = [], osSignals = [], osPosts = [];
            const osOutcomes = [
              () => { throw Object.assign(new Error('这些工序刚被另一窗口登记，请重新预检。'), { code: 'stale_write', status: 409, confirmedUncommitted: true, fields: [] }); },
              () => ({ receipt_ref: tok('r'), data: { target: osTarget, ...osFacts, target_quantity: 10, remaining_quantity: 10, production_reports: [],
                declared_operator: '张三', reason: '核实回厂', local_operator: 'u', confirmed_at: '2026-10-10T08:00:00' } }),
            ];
            sbO.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + 'a'.repeat(48) },
              'OutsourcingContract.js': {
                preview: async (input, signal) => {
                  osPreviews.push(input); osSignals.push(signal);
                  return { meta: { as_of: '2026-10-10T08:00:00' }, data: { target: osTarget, before: osFacts, after: osFacts, target_quantity: 10, remaining_quantity: 10,
                    reason: input.reason, production_reports: [], input: { ...input, marker: 'p' + osPreviews.length }, write_context: { write_token: tok('w') } } };
                },
                command: async (_k, _a, _r, body) => { osPosts.push([body.write_token, body.input.marker]); return osOutcomes.shift()(); },
              },
              'ResourceControls.jsx': simpleControlsStub(Ro),
              'WorkbenchFormat.js': { dateTime: String, number: String },
              'WorkbenchTerms.js': { outcomes: { done: x => x + '已完成' } },
              'WorkbenchGuards.js': { useDirtyGuard: ({ owner }) => owner, confirmLeave: async () => true },
            };
            const cO = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'OutsourcingContract.js', 'OutsourcingControls.jsx'].map(readSrc), check_combined: false });
            for (const out of cO.outputs) vm.runInContext(out.code, sbO.ctx, { filename: out.path });
            const { useCommand: useSharedCmd } = sbO.ctx.__wbRuntime.getModule('shared/session/command-session.js');
            const osContractMod = sbO.ctx.__wbRuntime.getModule('OutsourcingContract.js');
            const { Editor: OutEditor } = sbO.ctx.__wbRuntime.getModule('OutsourcingControls.jsx');
            // 宿主的写后读结算只在确收回执后才进行：预检、确认期间是空闲态，确收后再切到读回中 / 读回失败核对关窗锁。
            let osSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, osClosed = 0;
            function OutHost() { return Ro.createElement(OutEditor, { item: osItem, command: useSharedCmd(osContractMod), memory: { open: () => '' }, settlement: osSettlement, onClose() { osClosed++; }, onOpen() {} }); }
            const oEl = sbO.document.body.appendChild(sbO.document.createElement('div'));
            const oRoot = sbO.ctx.ReactDOM.createRoot(oEl);
            sbO.ctx.ReactDOM.flushSync(() => oRoot.render(Ro.createElement(OutHost)));
            const osButton = text => sbO.document.find(n => n.tagName === 'BUTTON' && n.textContent === text) || null;
            sbO.change(sbO.document.find(n => n.attributes && n.attributes['aria-label'] === '外协经办人'), { target: { value: '张三' } });
            sbO.change(sbO.document.find(n => n.attributes && n.attributes['aria-label'] === '外协核实原因'), { target: { value: '核实回厂' } });
            sbO.click(osButton('预检核对'));
            await sbO.turns();
            assert(osSignals[0] && osSignals[0].aborted === false, '外协：预检请求带着这次读取的取消信号，取消读取时一并中止');
            sbO.click(osButton('确认保存外协登记'));
            await sbO.turns();
            assert.equal(JSON.stringify(osPosts), JSON.stringify([[tok('w'), 'p1']]), '外协：确认送出的是 P1');
            // 断言节点不存在用 assert(!节点)：失败时 assert.equal 会序列化挂着 React fiber 的整棵节点树，耗尽内存卡死。
            assert(!osButton('确认保存外协登记'), '外协：P1 确认被 stale_write 拒绝即撤下这份预检');
            assert(osButton('预检核对'), '外协：撤下后回到可编辑表单、可重新预检');
            assert(oEl.textContent.includes('这些工序刚被另一窗口登记'), '外协：显示拒绝原因');
            sbO.click(osButton('预检核对'));
            await sbO.turns();
            assert.equal(osPreviews.length, 2, '外协：重新预检了一次');
            sbO.click(osButton('确认保存外协登记'));
            await sbO.turns();
            assert.equal(JSON.stringify(osPosts), JSON.stringify([[tok('w'), 'p1'], [tok('w'), 'p2']]), '外协：同串票的 P2 不被上一笔拒绝连坐，实际 POST 依次是 P1、P2');
            assert(oEl.textContent.includes('外协登记已完成'), '外协：P2 确认成功显示回执');
            // 确收后宿主重读外协登记列表：读回进行中锁住全部关闭入口，点了也不关窗。
            osSettlement = { loading: true, done: false, error: null, retry() {}, dismiss: () => false };
            sbO.ctx.ReactDOM.flushSync(() => oRoot.render(Ro.createElement(OutHost)));
            // 弹窗桩自带的关闭键不看 locked、直接调编辑窗的 close：用它核对 close 本身也拒绝关窗；页脚「关闭」核对按钮锁住。
            const osFooterClose = () => sbO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '关闭' && !('data-modal-close' in n.attributes)) || null;
            const osModalClose = () => sbO.document.find(n => n.tagName === 'BUTTON' && 'data-modal-close' in n.attributes);
            assert(oEl.textContent.includes('正在刷新外协登记列表…'), '外协：确收后显示正在读回列表');
            assert.equal(osFooterClose().disabled, true, '外协：读回列表期间页脚关闭按钮锁住');
            sbO.click(osModalClose());
            await sbO.turns();
            assert.equal(osClosed, 0, '外协：读回列表期间关窗入口不关窗');
            // 读回失败：窗口留着回执与「刷新保存结果」，关闭入口解锁，用户关窗交给宿主（经 dismiss 补交）。
            osSettlement = { loading: false, done: false, error: Object.assign(new Error('读取失败'), { code: 'read_failed' }), retry() {}, dismiss: () => true };
            sbO.ctx.ReactDOM.flushSync(() => oRoot.render(Ro.createElement(OutHost)));
            assert(osButton('刷新保存结果'), '外协：读回失败给「刷新保存结果」');
            assert.equal(osFooterClose().disabled, false, '外协：读回失败后可关窗');
            sbO.click(osFooterClose());
            await sbO.turns();
            assert.equal(osClosed, 1, '外协：读回失败后关窗交给宿主');
            sbO.ctx.ReactDOM.flushSync(() => oRoot.unmount());
          }

          // 18. R6 MINOR 3 + MINOR 5: BatchOperationEditor acceptReview reloads choices & trusts backend eligible; MachineDowntimePanel select preserves stale
          {
            let choiceCalls = 0;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const op = { ref: ref(41), sequence: 10, label: '粗车', source: 'internal', machine_ref: ref(42), operator_ref: null, setup_hours: 1, unit_hours: 2, external_group: null };
            const entity = { ref: ref(40), business_code: 'B-40', operations: [op], write_context: { write_token: tok('1'), capabilities: { 'batch.operation_update': true }, blocked_reasons: [] } };
            sb.ctx.__wbStubs = {
              'BatchContract.js': { reason: () => '' },
              'BatchAPI.js': {
                operationChoices: async () => {
                  choiceCalls++;
                  return {
                    data: {
                      machines: [{ ref: ref(42), business_code: 'M1', label: '机床1', status: 'active', eligible: false, unavailable_reason: '未具备该工序工种能力' }],
                      operators: [], suppliers: [], authorizations: [],
                    },
                  };
                },
                detail: async () => ({ meta: { source: 'production' }, data: entity }),
              },
              'ResourceControls.jsx': simpleControlsStub(R),
              'WorkbenchGuards.js': { useDirtyGuard: () => 'boe-g', confirmLeave: async () => true },
              'WorkbenchFormat.js': { number: String },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchOperationEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { BatchOperationEditor } = sb.ctx.__wbRuntime.getModule('BatchOperationEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const OpHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchOperationEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {} });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(OpHost, { source: { meta: {}, data: entity }, operationRef: op.ref, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
            await sb.turns();
            assert.equal(choiceCalls, 1);
            assert(el.textContent.includes('设备：未具备该工序工种能力'), 'R6 OD-10: trusts backend eligible & unavailable_reason');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            assert.equal(choiceCalls, 1, 'R7: reload does not redundantly refetch operationChoices before acceptReview');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
            await sb.turns();
            assert.equal(choiceCalls, 2, 'R6 MINOR 3 + R7: acceptReview reloads choices once');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            const clearOpts = [];
            const sbM = createReact18Sandbox({});
            const Rm = sbM.ctx.React;
            const dtRow = { ref: ref(51), start_time: '2026-10-10 08:00:00', end_time: '2026-10-10 10:00:00', reason_code: 'maintenance', reason_detail: '保养', status: 'active' };
            const mdCmd = commandStub({ phase: 'rejected', busy: false, stale: true, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection: opts => { clearOpts.push(opts); return false; } });
            sbM.ctx.__wbStubs = {
              'resource-contract.js': { blocked: () => '' },
              'shared/session/command-session.js': {
                useCommand: () => mdCmd,
              },
              'resource-api.js': { forNamespace: () => ({ downtimes: async () => ({ data: { rows: [dtRow], reasons: { maintenance: '保养' }, write_context: { write_token: tok('w'), capabilities: {} } } }) }) },
              'ResourceControls.jsx': simpleControlsStub(Rm),
              'WorkbenchGuards.js': { useDirtyGuard: () => 'md-g', confirmLeave: async () => true },
              'WorkbenchFormat.js': { dateTime: String },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const cM = compile({ sources: ['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx'].map(readSrc), check_combined: false });
            for (const out of cM.outputs) vm.runInContext(out.code, sbM.ctx, { filename: out.path });
            const { MachineDowntimePanel } = sbM.ctx.__wbRuntime.getModule('MachineDowntimePanel.jsx');
            const mEl = sbM.document.body.appendChild(sbM.document.createElement('div'));
            const mRoot = sbM.ctx.ReactDOM.createRoot(mEl);
            sbM.ctx.ReactDOM.flushSync(() => mRoot.render(Rm.createElement(MachineDowntimePanel, { entity: { ref: ref(50), business_code: 'M-50' }, onClose() {}, onCommitted() {} })));
            await sbM.turns();
            sbM.click(sbM.document.find(n => n.tagName === 'BUTTON' && n.textContent === '编辑 / 取消'));
            assert.deepEqual(clearOpts, [undefined], 'R6 MINOR 5: MachineDowntimePanel.select calls clearRejection() without includeStale');
            sbM.ctx.ReactDOM.flushSync(() => mRoot.unmount());
          }

          // 19. R7 MAJOR 1 (review_required + arrival reorder) + MAJOR 2 (numeric text equivalence) + MAJOR 5 (activeOp terminal precedence) + MINOR 6/7/8/9
          {
            // (a) R7 MAJOR 1 + MINOR 4: BatchMaterialEditor remote review_required change cancels removal; reordered arrivals produce zero false conflict
            {
              let reviewResp = null;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'ResourceForms.jsx': { Feedback: () => null },
                'BatchContract.js': {},
                'BatchAPI.js': {
                  materialChoices: async () => ({ meta: { snapshot_ref: tok('m') }, data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 } } }),
                  detail: async () => reviewResp,
                },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'r7-mat', confirmLeave: async () => true },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
                'shared/session/query.js': { useQuery: () => ({ result: null, loading: false, error: null, reload() {} }) },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
              const op1 = ref(61), mat1 = ref(62), mat2 = ref(63);
              const baseEntity = {
                ref: ref(60), business_code: 'B-R7', fields: { quantity: 10 },
                operations: [{ ref: op1, sequence: 10, label: '粗车', piece_id: null }],
                materials: {
                  requirements: [
                    { row_key: 'rk-1', material_ref: mat1, business_code: 'M-1', label: '钢料', unit: 'kg', required_quantity: 10, available_quantity: 0, operation_ref: op1, review_required: false, arrivals: [{ arrival_date: '2026-10-10', quantity: 2 }, { arrival_date: '2026-10-12', quantity: 3 }], issues: [] },
                    { row_key: 'rk-2', material_ref: mat2, business_code: 'M-2', label: '铜料', unit: 'kg', required_quantity: 8, available_quantity: 0, operation_ref: null, review_required: true, arrivals: [], issues: [] },
                  ],
                },
                write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              };
              const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, runRefresh: fn => fn(), submit: async () => {}, reset: () => true, abandon: () => true });
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MatHost, { source: { meta: {}, data: baseEntity }, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
              // Reorder M-1 arrivals locally (delete 1st, re-add at end) while remote has same set in sorted order -> ZERO conflict!
              sb.click(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '移除到料')[0]);
              sb.click(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '新增一次到料')[0]);
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1第2次到料日期'), { target: { value: '2026-10-10' } });
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1第2次到料数量'), { target: { value: '2.0' } });
              // Locally remove M-2 while remote clears review_required (true -> false) -> removal cancelled & conflict reported!
              sb.click(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '移除需求')[1]);
              reviewResp = {
                data: {
                  ...baseEntity,
                  materials: {
                    requirements: [
                      baseEntity.materials.requirements[0],
                      { ...baseEntity.materials.requirements[1], review_required: false },
                    ],
                  },
                  write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
                },
              };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
              await sb.turns();
              const alertBox = sb.document.find(n => n.attributes.role === 'alert');
              assert(alertBox && alertBox.textContent.includes('M-2 在最新资料中已有新改动，已取消移除'), 'R7 MAJOR 1: remote review_required flip cancels local removal');
              assert(!alertBox.textContent.includes('M-1'), 'R7 MINOR 4: reordered equivalent arrivals produce zero false conflict');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // (b) R7 MAJOR 2: BatchOperationEditor & ProcessHoursEditor numeric text equivalence ("1.0" does not overwrite remote "2")
            {
              let remoteOp = null;
              let dirtyFlag = false;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const op1 = { ref: ref(71), sequence: 10, label: '精车', source: 'internal', machine_ref: ref(72), operator_ref: null, setup_hours: 1, unit_hours: 2, external_group: null };
              const entity = { ref: ref(70), business_code: 'B-70', operations: [op1], write_context: { write_token: tok('1'), capabilities: { 'batch.operation_update': true }, blocked_reasons: [] } };
              sb.ctx.__wbStubs = {
                'BatchContract.js': { reason: () => '' },
                'BatchAPI.js': {
                  operationChoices: async () => ({ data: { machines: [{ ref: ref(72), business_code: 'M1', label: '机床1', status: 'active', eligible: true, unavailable_reason: null }], operators: [], suppliers: [], authorizations: [] } }),
                  detail: async () => ({ meta: { source: 'production' }, data: { ...entity, operations: [remoteOp] } }),
                },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title), Field: ({ label, children }) => R.createElement('label', { 'data-field-label': label }, label, children) },
                'WorkbenchGuards.js': { useDirtyGuard: cfg => { dirtyFlag = cfg.dirty; return 'r7-boe'; }, confirmLeave: async () => true },
                'WorkbenchFormat.js': { number: String },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料' },
                'ResourceForms.jsx': { Feedback: () => null },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchOperationEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { BatchOperationEditor } = sb.ctx.__wbRuntime.getModule('BatchOperationEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const OpHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchOperationEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {}, submit: async () => {} });
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(OpHost, { source: { meta: {}, data: entity }, operationRef: op1.ref, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
              await sb.turns();
              const setupInput = sb.document.findAll(n => n.tagName === 'INPUT')[0];
              sb.change(setupInput, { target: { value: '1.0' } });
              assert.equal(dirtyFlag, false, 'R7 MAJOR 2: typing 1.0 over 1 is not dirty');
              remoteOp = { ...op1, setup_hours: 2 };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'));
              await sb.turns();
              assert.equal(sb.document.findAll(n => n.tagName === 'INPUT')[0].value, '2', 'R7 MAJOR 2: BatchOperationEditor acceptReview receives remote 2 instead of keeping local 1.0');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());

              // ProcessHoursEditor reconcile: "1.0" over "1" and "3.0" over "3" accept remote "2" and "5"
              const sbP = createReact18Sandbox({});
              const Rp = sbP.ctx.React;
              const pOp = ref(73), pGrp = ref(74);
              const makeProc = (setup, totalDays) => ({
                meta: { source: 'production' },
                data: {
                  ref: ref(75),
                  workflow: { stage: 'ready', ready: true, route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' } },
                  write_context: { write_token: tok('p'), capabilities: { 'process.hours_confirm': true }, blocked_reasons: [] },
                  operations: [
                    { ref: pOp, sequence: 10, label: '车削', status: 'active', source: 'internal', op_type_ref: ref(76), op_type_label: '车', setup_hours: setup, unit_hours: 1, external_days: null, external_group_ref: null, issues: [], confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' } } },
                    { ref: ref(77), sequence: 20, label: '发黑', status: 'active', source: 'external', op_type_ref: ref(78), op_type_label: '外协', setup_hours: null, unit_hours: null, external_days: null, external_group_ref: pGrp, issues: [], confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' } } },
                  ],
                  external_groups: [{ ref: pGrp, start_sequence: 20, end_sequence: 20, merge_mode: 'merged', total_days: totalDays, supplier_label: 'S1', remark: '', issues: [] }],
                },
              });
              let freshProc = makeProc(2, 5);
              sbP.ctx.__wbStubs = {
                'resource-contract.js': { own: (o, k) => Object.prototype.hasOwnProperty.call(o, k), fieldErrors: () => [], blocked: () => '', stale: () => false },
                'ProcessContract.js': { groupIndex: () => new Map(), groupCycle: () => '合并', valueText: String, stageLabel: String, workflowStateLabel: String, sourceLabel: String },
                'ProcessAPI.js': { detail: async () => freshProc },
                'ResourceControls.jsx': { ...simpleControlsStub(Rp), Search: () => null },
                'ResourceTables.jsx': { Pager: () => null },
                'WorkbenchFormat.js': { dateTime: String, instant: String },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '采用最新资料', merge_modes: { merged: '合并' } },
                'ProcessControls.jsx': () => null,
                'ProcessGroupEditor.jsx': () => null,
                'WorkbenchGuards.js': { confirmLeave: async () => true },
              };
              const cP = compile({ sources: ['shared/contract/kit.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessHoursEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cP.outputs) vm.runInContext(out.code, sbP.ctx, { filename: out.path });
              const { ProcessHoursEditor } = sbP.ctx.__wbRuntime.getModule('ProcessHoursEditor.jsx');
              const { useWriteBasis: useProcBasis } = sbP.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const pEl = sbP.document.body.appendChild(sbP.document.createElement('div'));
              const pRoot = sbP.ctx.ReactDOM.createRoot(pEl);
              const pCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async () => {} });
              const initialProc = makeProc(1, 3);
              let pBasis = null;
              const PHost = props => { pBasis = useProcBasis(props.command.ledger, initialProc); return Rp.createElement(ProcessHoursEditor, { ...props, basis: pBasis }); };
              sbP.ctx.ReactDOM.flushSync(() => pRoot.render(Rp.createElement(PHost, { command: pCmd, guardOwner: 'p', disabled: false, subjectRetired: false, onDirty() {}, onOverlay() {}, onFileAction() {}, onReloadPart: async () => ({ fresh: freshProc, commit: () => { pBasis.publish(freshProc); return true; } }), reloadingPart: false })));
              sbP.change(sbP.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 换型工时'), { target: { value: '1.0' } });
              sbP.change(sbP.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协组 20 至 20 总周期'), { target: { value: '3.0' } });
              // 1.0、3.0 与原值数值相同，草稿不算改过：本页刷新读到的资料零冲突，直接接纳为新基线，不出差异核对。
              sbP.click(sbP.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sbP.turns();
              assert(!sbP.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料'), 'R7 MAJOR 2: numerically unchanged draft adopts the refresh without a review');
              assert.equal(sbP.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 换型工时').value, '2', 'R7 MAJOR 2: ProcessHoursEditor accepts remote 2 over local 1.0');
              assert.equal(sbP.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协组 20 至 20 总周期').value, '5', 'R7 MAJOR 2: ProcessHoursEditor accepts remote group total_days 5 over local 3.0');
              sbP.ctx.ReactDOM.flushSync(() => pRoot.unmount());
            }

            // (c) R7 MAJOR 5: SystemRestorePanel refreshes non-terminal activeOp on history lookup and never lets old restoring shadow terminal succeeded
            {
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const activeJob = 'a'.repeat(32), historyJob = 'b'.repeat(32);
              const restoringOp = { job_ref: activeJob, action: 'restore', state: 'restoring', state_label: '恢复中', terminal: false, code: 'in_progress', message: '恢复中', filename: 'bk.db', protection_filename: 'prot.db', database_origin: 'unconfirmed', action_origin: '维护记录尚未确认数据库来源', audit_persisted: false, updated_at: '2026-10-10T08:01:00', history: [{ time: '2026-10-10T08:01:00', state: 'restoring', label: '恢复中' }], source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'not_checked' }, source_facts: [{ label: '所选备份文件', value: '文件信息未变' }] };
              const succeededOp = { ...restoringOp, state: 'succeeded', state_label: '已完成', terminal: true, code: 'restored', message: '恢复完成', database_origin: 'selected_backup', action_origin: '来自所选备份', audit_persisted: true, updated_at: '2026-10-10T08:05:00', history: [{ time: '2026-10-10T08:01:00', state: 'restoring', label: '恢复中' }, { time: '2026-10-10T08:05:00', state: 'succeeded', label: '已完成' }], source_verification: { target: 'verified', protection: 'verified', sqlite_integrity: 'passed' }, source_facts: [{ label: '所选备份文件', value: '文件信息未变' }, { label: '数据库完整性检查', value: '完整性检查通过' }] };
              const historyOp = { ...succeededOp, job_ref: historyJob, message: '历史记录' };
              const stoppedHost = { state: 'restart_required', restart_required: true, operations_available: false, job_ref: activeJob };
              const lookedUp = [], synced = [];
              sb.ctx.ReactDOM.createPortal = x => x;
              sb.document.getElementById = () => null;
              sb.ctx.history = { state: null, replaceState() {} };
              sb.ctx.__wbStubs = {
                'SystemMaintenanceAPI.js': {
                  lookupJob: async id => {
                    lookedUp.push(id);
                    return { kind: 'file_operation', operation: id === historyJob ? historyOp : succeededOp, host: stoppedHost };
                  },
                },
                'SystemMaintenanceControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: () => null },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'WorkbenchFormat.js': { dateTime: String },
                'WorkbenchTerms.js': { download_started: String },
              };
              const compiled = compile({ sources: ['SystemRestoreStatus.js', 'SystemRestorePanel.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { SystemRestorePanel } = sb.ctx.__wbRuntime.getModule('SystemRestorePanel.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemRestorePanel, {
                command: { host: { state: 'restoring', restart_required: false, operations_available: false, job_ref: activeJob }, busy: false, hostBusy: false, result: { kind: 'file_operation', operation: restoringOp }, inspectHost() {}, syncLookup: job => synced.push(job) },
                theme: 'light', onSetTheme() {},
              })));
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '查询编号'), { target: { value: historyJob } });
              sb.ctx.ReactDOM.flushSync(() => sb.handlers(sb.document.find(n => n.tagName === 'FORM')).onSubmit({ preventDefault() {} }));
              await sb.turns();
              assert.deepEqual(lookedUp, [historyJob, activeJob], 'R7 MAJOR 5: non-terminal activeOp refreshes activeJobRef on history lookup');
              assert.equal(synced.length, 2, 'R7 MAJOR 5: syncLookup called for both history and refreshed activeJob');
              // Even while command.result still holds stale restoringOp, re-render with updated host -> activeOp picks terminal succeededOp from activeResult!
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemRestorePanel, {
                command: { host: stoppedHost, busy: false, hostBusy: false, result: { kind: 'file_operation', operation: restoringOp }, inspectHost() {}, syncLookup() {} },
                theme: 'light', onSetTheme() {},
              })));
              assert(el.textContent.includes('维护已结束，请重启整个软件'), 'R7 MAJOR 5: terminal succeeded activeResult beats stale restoring command.result');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // (d) R7 MINOR 6: ActualGanttWorkspace keeps exportStale across modal close/reopen until snapshot_ref refreshes
            {
              let snapVer = 1;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const makeRes = v => ({
                meta: { snapshot_ref: tok(String(v)), as_of: '2026-10-10T08:00:00' },
                data: {
                  plan: { plan_ref: ref(80), display_name: '正式计划', is_current_official: true, version: 1 },
                  scope: { plan_ref: ref(80) },
                  gantt_graph: { state: 'unavailable', critical_task_refs: [] },
                  resources: { machines: [], operators: [], suppliers: [] },
                  items: [], task_count: 0,
                },
              });
              sb.ctx.ResizeObserver = class { observe() {} disconnect() {} };
              sb.ctx.window.matchMedia = sb.ctx.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
              sb.ctx.requestAnimationFrame = () => 1;
              sb.ctx.cancelAnimationFrame = () => {};
              sb.ctx.__wbStubs = {
                'ActualGanttModel.js': {
                  views: { machine: '设备' }, lateLabels: { all: '全部' }, feedbackLabels: { all: '全部工序' }, isExternal: () => false,
                  prepare: () => ({ taskIndex: new Map() }),
                  groupPrepared: () => ({}), selectPrepared: () => ({}),
                  layoutPrepared: () => ({ start: 0, end: 10, asOf: 5, height: 100, items: [], groups: [], shownRefs: new Set(), locations: new Map(), reportLocations: new Map(), taskIndex: new Map(), labels: {} }),
                  metrics: () => ({ complete: 0, reported: 0, pending: 0, average: null }),
                  graphLocations: () => null, time: String, wire: String, describe: () => [], taskLaneId: () => 'm1', relaxFilters: () => ({}),
                },
                'ActualGanttContract.js': { scope: s => s },
                'ActualGanttWindow.js': { dimensions: () => ({ labelWidth: 160, viewport: 800 }), capture: () => null, initial: () => ({ zoom: 1, centerTime: 5, taskRef: null, reportRef: null, groupId: null }), recentFocus: () => null },
                'ResourceControls.jsx': { ...simpleControlsStub(R), timelineZoomKey: () => null },
                'ActualGanttControls.jsx': {
                  Toolbar: ({ onExport, exportReady }) => R.createElement('button', { 'data-open-export': 'true', disabled: !exportReady, onClick: onExport }, '导出甘特'),
                  Range: () => null, Chain: () => null,
                },
                'PlanAPI.js': { catalog: async () => ({ data: { plans: [] } }) },
                'ActualGanttAPI.js': {
                  load: async () => makeRes(snapVer),
                  export: async () => { throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409 }); },
                },
                'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', data_as_of: String, overdue: '超期', download_started: String },
                'WorkbenchCaption.jsx': { useCaption() {} },
                'GanttGraph.js': { create: () => null, selection: () => null, locationIndex: () => null, paths: () => null },
                'WorkbenchPageContext.jsx': { useSnapshot() {}, usePageLocate: () => ({ scrollRestored: true, locateBoard: false, consumeLocateBoard() {} }) },
                'GanttPresentation.js': { axis: () => ({ ticks: [] }) },
                'shared/network/transport.js': { saveBlob() {} },
                'WorkbenchControls.jsx': { EmptyState: () => null, usePrintLayout: () => false },
                'WorkbenchFormat.js': { number: String },
                'GanttGraphLayer.jsx': { Controls: () => null, Lines: () => null },
                'GanttPresentationUI.jsx': { Axis: () => null },
                'ActualGanttRows.jsx': () => null,
                'GanttRouteList.jsx': () => null,
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'ActualGanttWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { ActualGanttSession } = sb.ctx.__wbRuntime.getModule('ActualGanttWorkspace.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(ActualGanttSession, { initialContext: { plan_ref: ref(80), scope: { plan_ref: ref(80) } }, onNavigate() {} })));
              await sb.turns();
              sb.click(sb.document.find(n => n.attributes['data-open-export'] === 'true'));
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, true, 'R7 MINOR 6: download disabled after snapshot_stale');
              // Close and reopen modal -> must stay disabled for same snapshot_ref!
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消'));
              sb.click(sb.document.find(n => n.attributes['data-open-export'] === 'true'));
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, true, 'R7 MINOR 6: reopening modal preserves staleSnapshot lock');
              // Refreshing snapshot_ref unlocks download!
              snapVer = 2;
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新后重新核对'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载 CSV').disabled, false, 'R7 MINOR 6: new snapshot_ref unlocks download');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // (e) R7 MINOR 7: PreflightWorkspace navigate(kind) does not invalidate preflight result when staying on page
            {
              const navCalls = [];
              let lastRunData = null;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const bRef = ref(85);
              const prefData = {
                input_ref: tok('i'), input_expires_at: '2026-10-10T10:00:00',
                selected_batch_refs: [bRef], chassis_batch_refs: [], effective_batch_refs: [bRef],
                effective_config: { hold_window_source: 'default', hold_window: null },
                included_batches: [{ batch_ref: bRef, batch_id: 'B-85' }], excluded_batches: [],
                unready_batches: [{ batch_ref: bRef, batch_id: 'B-85' }], no_route_batches: [],
                blockers: [], tasks: [],
                counts: { missing_resource_tasks: 0, auto_assign_required: 0, unready_batches: 1, no_route_batches: 0 },
              };
              // 偏好首读按真实应答形状交回已存输入、在用计划批次与服务端默认日期范围；草稿准入走真实 PreflightContract。
              const savedInput = { batch_refs: [bRef], start_date: '2026-10-10', end_date: '2026-10-17', ready_check: true,
                material_strategy: 'strict', missing_resource_policy: 'auto_assign', completed_policy: 'preserve_actuals' };
              sb.ctx.__wbStubs = {
                'PreflightControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: () => null, Rules: () => null, Metrics: () => null, Reasons: () => null, HoldSummary: () => null },
                'WorkbenchFormat.js': { dateTime: String, date: String },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'PreflightAPI.js': {
                  preferences: async () => ({ data: { input: savedInput, chassis_batch_refs: [], default_date_window: { start_date: '2026-10-10', end_date: '2026-10-16' } } }),
                  preflight: async () => ({ meta: { as_of: '2026-10-10T08:00:00' }, data: prefData }),
                },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'pf-g', confirmLeave: async () => true },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'shared/session/command-session.js': { useIntentKey: () => ({ unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, clear() {}, abandon() {} }) },
                'RunPresentation.js': { step: () => 3 },
                'PreflightBatchPicker.jsx': () => null,
                'BatchSplitPanel.jsx': () => null,
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'RunGenerationContract.js', 'PreflightContract.js', 'PreflightWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { PreflightWorkspace } = sb.ctx.__wbRuntime.getModule('PreflightWorkspace.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PreflightWorkspace, {
                initialContext: {}, onNavigate: (...args) => navCalls.push(args),
                renderRunPanel: data => { lastRunData = data; return null; },
              })));
              await sb.turns();
              assert.equal(lastRunData.input_ref, tok('i'));
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看批次'));
              await sb.turns();
              assert.equal(navCalls.length, 1);
              assert.equal(lastRunData && lastRunData.input_ref, tok('i'), 'R7 MINOR 7: navigate does not invalidate preflight result when staying on page');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // (f) R7 MINOR 8: FieldFiles clears input.value on file change so re-selecting same path fires change
            {
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'FieldAPI.js': {},
                'FieldControls.jsx': { Button: simpleControlsStub(R).Button, Modal: simpleControlsStub(R).Modal, ErrorBox: () => null, Feedback: () => null, Conflicts: () => null },
                'shared/network/transport.js': { saveBlob() {} },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'ff-r7', confirmLeave: async () => true },
                'shared/session/query.js': { useSnapshotTicket: () => ({ markStale() {}, withFresh: fn => fn(tok('s')) }) },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'FieldFiles.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { FieldFiles } = sb.ctx.__wbRuntime.getModule('FieldFiles.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              const cmd = commandStub({ phase: 'idle', busy: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection: () => false });
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldFiles, { scope: {}, snapshot: tok('s'), onRefreshSnapshot: async () => tok('s'), command: cmd, reload: async () => {}, onImported() {}, onClose() {} })));
              const fileInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
              const fakeTarget = { files: [{ name: 'same.xlsx', size: 120 }], value: 'C:\\fakepath\\same.xlsx' };
              sb.change(fileInput, { target: fakeTarget });
              assert.equal(fakeTarget.value, '', 'R7 MINOR 8: FieldFiles resets input.value after reading file');
              assert(el.textContent.includes('same.xlsx'), 'R7 MINOR 8: selected file is still stored');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // (g) R7 MINOR 9: FieldWorkspace refresh works while editor open & clears stale; FieldEditor shows 刷新写入依据; FieldVoidEditor re-inspects with latest record.revision_ref
            {
              let detailProps = null, clearCalls = [], viewReads = 0;
              const sbW = createReact18Sandbox({});
              const Rw = sbW.ctx.React;
              const tRef = ref(90), pRef = ref(91);
              const mockCmd = commandStub({ phase: 'rejected', busy: false, stale: true, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, clearRejection: opts => { clearCalls.push(opts); return true; } });
              sbW.ctx.__wbStubs = {
                'shared/session/command-session.js': { useCommand: () => mockCmd },
                'FieldControls.jsx': { Button: simpleControlsStub(Rw).Button, ErrorBox: () => null, Feedback: () => null },
                'FieldAPI.js': {
                  initial: () => ({ plan_ref: pRef, page: 1, size: 20 }),
                  list: async () => ({ meta: { snapshot_ref: tok(String(++viewReads)) }, data: { plan: { plan_ref: pRef, display_name: 'P1', is_current_official: true, version: 1 }, scope: { plan_ref: pRef }, page: { number: 1, size: 20, total: 1 }, summary: {}, closed_out_batches: [], tasks: [{ task_ref: tRef, operation_ref: ref(92) }] } }),
                },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'fw-g', confirmLeave: async () => true },
                'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式' },
                'WorkbenchCaption.jsx': { useCaption() {} },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'FieldDraftModel.js': { continuation: () => '' },
                'FieldFilters.jsx': () => null,
                'FieldTable.jsx': () => null,
                'ResourceControls.jsx': { Pager: () => null },
                'FieldDetail.jsx': props => { detailProps = props; return null; },
                'FieldFiles.jsx': () => null,
              };
              const cW = compile({ sources: ['shared/session/query.js', 'shared/session/subject-lifecycle.js', 'FieldWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of cW.outputs) vm.runInContext(out.code, sbW.ctx, { filename: out.path });
              const { FieldWorkspace } = sbW.ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
              const wEl = sbW.document.body.appendChild(sbW.document.createElement('div'));
              const wRoot = sbW.ctx.ReactDOM.createRoot(wEl);
              sbW.ctx.ReactDOM.flushSync(() => wRoot.render(Rw.createElement(FieldWorkspace, { initialContext: { task_ref: tRef }, onNavigate() {} })));
              await sbW.turns();
              sbW.ctx.ReactDOM.flushSync(() => detailProps.onEdit({ taskRef: tRef, action: 'create' }));
              const refreshBtn = sbW.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录');
              assert.equal(refreshBtn.disabled, false, 'R7 MINOR 9: top-bar refresh stays enabled while editor is open');
              sbW.click(refreshBtn);
              await sbW.turns();
              assert.equal(JSON.stringify(clearCalls), JSON.stringify([]), 'FieldWorkspace.refresh must not prematurely clear stale rejection before new write_token arrives');
              assert.equal(viewReads, 2, 'R7 MINOR 9: FieldWorkspace.refresh reloads view');
              sbW.ctx.ReactDOM.flushSync(() => wRoot.unmount());

              // FieldEditor stale button calls onRefresh, and clears stale only after receiving a fresh write_token with unchanged baseline
              let editorRefreshed = 0;
              const editorClears = [];
              const sbE = createReact18Sandbox({});
              const Re = sbE.ctx.React;
              sbE.ctx.__wbStubs = {
                'FieldContract.js': { fields: [], blocked: () => '' },
                'FieldDraftModel.js': { initialize: () => ({ draft: { reason: '' }, initialDraft: { reason: '' }, suggestions: {} }), previous: () => null },
                'FieldControls.jsx': { Button: simpleControlsStub(Re).Button, ErrorBox: () => null, Feedback: () => null },
                'ResourceControls.jsx': { focusFirstInvalid() {} },
                'FieldEditorFields.jsx': ({ first }) => Re.createElement('input', { ref: first }),
              };
              const cE = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'FieldEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cE.outputs) vm.runInContext(out.code, sbE.ctx, { filename: out.path });
              const { FieldEditor } = sbE.ctx.__wbRuntime.getModule('FieldEditor.jsx');
              const { useWriteBasis } = sbE.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const eEl = sbE.document.body.appendChild(sbE.document.createElement('div'));
              const eRoot = sbE.ctx.ReactDOM.createRoot(eEl);
              const editorCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection: opts => editorClears.push(opts) });
              // FieldDetail 用详情读取建写入依据持有者交给编辑器；每个读取对象代表一次详情读取。
              const EditorHost = ({ read, ...props }) => Re.createElement(FieldEditor, { ...props, basis: useWriteBasis(props.command.ledger, read) });
              const readOf = writeToken => ({ data: { task: { task_ref: tRef, plan_ref: pRef, execution: { reports: [], write_context: { write_token: writeToken, capabilities: { create: true }, blocked_reasons: [] } } } } });
              const renderEditor = read => sbE.ctx.ReactDOM.flushSync(() => eRoot.render(Re.createElement(EditorHost, {
                read, task: read.data.task, record: null, action: 'create',
                command: editorCmd,
                retained: null, onDraft() {}, onRefresh: () => { editorRefreshed++; }, onClose() {},
              })));
              const firstRead = readOf(tok('w'));
              renderEditor(firstRead);
              // 用这次读取的写票提交被明确判过期：会话登记所发写票（真实 useCommand 在 runEntry 里做）并进入过期拒绝态。
              Object.assign(editorCmd, { phase: 'rejected', stale: true });
              editorCmd.ledger.reject(tok('w'));
              renderEditor(firstRead);
              const refreshTicketBtn = sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新写入依据');
              assert(refreshTicketBtn, 'R7 MINOR 9: FieldEditor renders 刷新写入依据 button when stale');
              sbE.click(refreshTicketBtn);
              assert.equal(editorRefreshed, 1);
              assert.equal(editorClears.length, 0, 'FieldEditor keeps stale before new write_token arrives');
              renderEditor(readOf(tok('w2')));
              await sbE.turns();
              assert.equal(JSON.stringify(editorClears), JSON.stringify([{ includeStale: true }]), 'FieldEditor clears stale after receiving a fresh write_token with unchanged baseline');
              sbE.ctx.ReactDOM.flushSync(() => eRoot.unmount());

              // FieldVoidEditor re-inspects using latest record.revision_ref and submits aligned revision without losing draft
              const voidPreviews = [], voidSubmits = [];
              const sbV = createReact18Sandbox({});
              const Rv = sbV.ctx.React;
              const rRef = ref(95), rev1 = tok('1'), rev2 = tok('2');
              sbV.ctx.__wbStubs = {
                'FieldContract.js': { hours: String, quantity: String, states: { started: '进行中' } },
                'FieldAPI.js': {
                  previewVoid: async (repRef, body) => {
                    voidPreviews.push({ repRef, body });
                    return {
                      data: {
                        can_confirm: true, state: 'active', downstream_impacts: [], warnings: [],
                        before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'started' },
                        target_report: { report_ref: repRef, original_revision_ref: body.original_revision_ref },
                        write_context: { write_token: tok('v') },
                      },
                    };
                  },
                },
                'FieldControls.jsx': { Button: simpleControlsStub(Rv).Button, ErrorBox: () => null, Feedback: () => null, Issues: () => null, Conflicts: () => null },
                'ResourceControls.jsx': { Field: ({ label, children }) => Rv.createElement('label', null, label, children) },
                'WorkbenchGuards.js': { confirmLeave: async () => true },
              };
              const cV = compile({ sources: ['shared/contract/kit.js', 'shared/session/preview-session.js', 'FieldVoidEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cV.outputs) vm.runInContext(out.code, sbV.ctx, { filename: out.path });
              const { FieldVoidEditor } = sbV.ctx.__wbRuntime.getModule('FieldVoidEditor.jsx');
              const vEl = sbV.document.body.appendChild(sbV.document.createElement('div'));
              const vRoot = sbV.ctx.ReactDOM.createRoot(vEl);
              const vCmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async (...args) => voidSubmits.push(args) });
              const renderVoid = rev => sbV.ctx.ReactDOM.flushSync(() => vRoot.render(Rv.createElement(FieldVoidEditor, {
                record: { report_ref: rRef, revision_ref: rev, report_no: 'R-95', completed_quantity: 5, effective_processing_hours: 2 },
                command: vCmd, retained: null, guardOwner: 'v-g', onDraft() {}, onRefresh() {}, onClose() {},
              })));
              renderVoid(rev1);
              sbV.change(sbV.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '录错数量' } });
              // Remote updates record revision_ref -> changed becomes true, draft stays intact, re-preview uses rev2 and aligns baseline!
              renderVoid(rev2);
              const vForm = sbV.document.find(n => n.tagName === 'FORM');
              vForm.reportValidity = () => true;
              const recheckBtn = sbV.document.find(n => n.tagName === 'BUTTON' && n.textContent === '按最新报工重新查看撤销影响');
              assert(recheckBtn && !recheckBtn.disabled, 'R7 MINOR 9: FieldVoidEditor enables re-preview on updated revision without losing draft');
              sbV.ctx.ReactDOM.flushSync(() => sbV.handlers(vForm).onSubmit({ preventDefault() {} }));
              await sbV.turns();
              assert.equal(voidPreviews.length, 1);
              assert.equal(voidPreviews[0].body.original_revision_ref, rev2, 'R7 MINOR 9: inspect sends latest record.revision_ref');
              assert.equal(voidPreviews[0].body.reason, '录错数量', 'R7 MINOR 9: draft reason preserved');
              sbV.click(sbV.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认撤销这次报工'));
              await sbV.turns();
              assert.equal(voidSubmits.length, 1);
              assert.equal(voidSubmits[0][4].original_revision_ref, rev2, 'R7 MINOR 9: submit uses aligned latest revision_ref');
              sbV.ctx.ReactDOM.flushSync(() => vRoot.unmount());
            }

            // (h) R7b: FieldEditor three-way merge acceptLatestRecord after 409 stale_write; FieldVoidEditor refresh on 409 context_stale
            {
              // 1. FieldEditor correct mode: 409 stale_write -> 刷新写入依据 -> new revision -> 采用最新记录继续编辑 -> submit with new revision_ref & write_token
              const submits = [], drafts = [];
              let refreshed = 0, cleared = 0;
              const sbE = createReact18Sandbox({});
              const Re = sbE.ctx.React;
              const tRef = ref(96), pRef = ref(97), rRef = ref(98), rev1 = tok('1'), rev2 = tok('2');
              sbE.ctx.__wbStubs = {
                'WorkbenchTerms.js': { execution_states: {}, report_actions: {} },
                'WorkbenchFormat.js': { integerText: String, number: String, dateTime: String },
                'FieldControls.jsx': { Button: simpleControlsStub(Re).Button, ErrorBox: () => null, Feedback: () => null },
                'ResourceControls.jsx': { focusFirstInvalid() {} },
                'FieldEditorFields.jsx': ({ draft, disabled, first, change }) => Re.createElement('div', null,
                  Re.createElement('input', { ref: first, 'data-field': 'completed_quantity', value: draft.completed_quantity, disabled, onChange: e => change('completed_quantity', e.target.value) }),
                  Re.createElement('input', { 'data-field': 'effective_processing_hours', value: draft.effective_processing_hours, disabled, onChange: e => change('effective_processing_hours', e.target.value) }),
                  Re.createElement('input', { 'data-field': 'remark', value: draft.remark, disabled, onChange: e => change('remark', e.target.value) }),
                  Re.createElement('input', { 'data-field': 'reason', value: draft.reason, disabled, onChange: e => change('reason', e.target.value) }),
                  Re.createElement('input', { 'data-field': 'declared_operator', value: draft.declared_operator, disabled, onChange: e => change('declared_operator', e.target.value) }),
                ),
              };
              const cE = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'FieldContract.js', 'FieldDraftModel.js', 'FieldEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cE.outputs) vm.runInContext(out.code, sbE.ctx, { filename: out.path });
              const { FieldEditor } = sbE.ctx.__wbRuntime.getModule('FieldEditor.jsx');
              const { useWriteBasis } = sbE.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const EditorHost = ({ read, ...props }) => Re.createElement(FieldEditor, { ...props, basis: useWriteBasis(props.command.ledger, read) });
              const eEl = sbE.document.body.appendChild(sbE.document.createElement('div'));
              const eRoot = sbE.ctx.ReactDOM.createRoot(eEl);
              const makeTask = (taskRef = tRef) => ({ task_ref: taskRef, plan_ref: pRef, operation_ref: ref(92), execution: { reports: [], write_context: { write_token: tok('t'), capabilities: { create: true }, blocked_reasons: [] } } });
              const rec1 = {
                report_ref: rRef, revision_ref: rev1, report_no: 'R-96',
                completed_quantity: 5, actual_start: '2026-10-20T08:00:00', actual_end: '2026-10-20T10:00:00',
                effective_processing_hours: 2, actual_machine_ref: null, actual_operator_ref: null, remark: '旧备注',
                write_context: { write_token: tok('1'), capabilities: { correct: true }, blocked_reasons: [] },
              };
              const rec2 = {
                ...rec1, revision_ref: rev2, effective_processing_hours: 3, remark: '远端备注',
                write_context: { write_token: tok('2'), capabilities: { correct: true }, blocked_reasons: [] },
              };
              const cmd = commandStub({
                phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null,
                clearRejection() { cleared++; Object.assign(this, { phase: 'idle', stale: false, error: null }); return true; },
                submit: async (...args) => { submits.push(args); },
              });
              // read 是 FieldDetail 的详情读取响应；同一次读取内重渲染（如收到 409）沿用同一个响应对象。
              const readOf = task => ({ data: { task } });
              const renderEditor = (read, record) => sbE.ctx.ReactDOM.flushSync(() => eRoot.render(Re.createElement(EditorHost, {
                read, task: read.data.task, record, action: 'correct', command: cmd,
                retained: null, onDraft: d => drafts.push(d), onRefresh: () => { refreshed++; }, onClose() {},
              })));
              const firstRead = readOf(makeTask());
              renderEditor(firstRead, rec1);
              sbE.change(sbE.document.find(n => n.attributes['data-field'] === 'completed_quantity'), { target: { value: '6' } });
              sbE.change(sbE.document.find(n => n.attributes['data-field'] === 'effective_processing_hours'), { target: { value: '2.0' } });
              sbE.change(sbE.document.find(n => n.attributes['data-field'] === 'reason'), { target: { value: '更正数量' } });
              sbE.change(sbE.document.find(n => n.attributes['data-field'] === 'declared_operator'), { target: { value: '王五' } });
              // Receive 409 stale_write：会话登记所发写票（真实 useCommand 在 runEntry 里做）-> click 刷新写入依据
              Object.assign(cmd, { phase: 'rejected', stale: true, error: Object.assign(new Error('写入依据过期'), { code: 'stale_write', status: 409 }) });
              cmd.ledger.reject(rec1.write_context.write_token);
              renderEditor(firstRead, rec1);
              const staleRefreshBtn = sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新写入依据');
              assert(staleRefreshBtn && !staleRefreshBtn.disabled, 'R7b: FieldEditor shows 刷新写入依据 on 409 stale_write');
              sbE.click(staleRefreshBtn);
              assert.equal(refreshed, 1);
              // Refresh returns updated revision rec2 -> changed === true, offers 采用最新记录继续编辑
              renderEditor(readOf(makeTask()), rec2);
              const saveBtnBefore = sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存更正');
              assert.equal(saveBtnBefore.disabled, true, 'R7b: save stays locked before accepting updated revision');
              assert.equal(saveBtnBefore.attributes['data-reason'], '原报工记录已更新，暂存内容未写入；请核对上方最新记录后点「采用最新记录继续编辑」或取消重选。');
              const acceptBtn = sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新记录继续编辑');
              assert(acceptBtn && !acceptBtn.disabled, 'R7b: FieldEditor renders 采用最新记录继续编辑 for same-report revision update');
              sbE.click(acceptBtn);
              assert.equal(sbE.document.find(n => n.attributes['data-field'] === 'completed_quantity').value, '6', 'R7b: preserves locally edited field');
              assert.equal(sbE.document.find(n => n.attributes['data-field'] === 'effective_processing_hours').value, '3', 'R7b: absorbs remote numeric update when local text is numerically unchanged (2.0 === 2)');
              assert.equal(sbE.document.find(n => n.attributes['data-field'] === 'remark').value, '远端备注', 'R7b: absorbs untouched remote field');
              assert.equal(sbE.document.find(n => n.attributes['data-field'] === 'reason').value, '更正数量', 'R7b: preserves reason');
              assert.equal(sbE.document.find(n => n.attributes['data-field'] === 'declared_operator').value, '王五', 'R7b: preserves declared_operator');
              assert.equal(drafts.at(-1).baseline.revision_ref, rev2, 'R7b: updates retained baseline to latest revision');
              assert.equal(drafts.at(-1).initialDraft.remark, '远端备注', 'R7b: updates retained initialDraft to latest record');
              const saveBtnAfter = sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存更正');
              assert.equal(saveBtnAfter.disabled, false, 'R7b: save unlocks after accepting latest record');
              const eForm = sbE.document.find(n => n.tagName === 'FORM');
              eForm.reportValidity = () => true;
              sbE.ctx.ReactDOM.flushSync(() => sbE.handlers(eForm).onSubmit({ preventDefault() {} }));
              await sbE.turns();
              assert.equal(submits.length, 1);
              assert.equal(submits[0][3].write_token, tok('2'), 'R7b: submit uses refreshed write_token');
              assert.equal(submits[0][4].original_revision_ref, rev2, 'R7b: submit uses refreshed revision_ref');
              assert.equal(submits[0][4].completed_quantity, 6);
              assert.equal(submits[0][4].reason, '更正数量');
              assert.equal(submits[0][4].declared_operator, '王五');
              assert.equal('effective_processing_hours' in submits[0][4], false, 'R7b: does not overwrite remote effective_processing_hours');
              assert.equal('remark' in submits[0][4], false, 'R7b: does not overwrite remote remark');
              assert(cleared > 0, 'R7b: clearRejection called');
              // Switching task_ref does NOT offer 采用最新记录继续编辑 and shows generic cancel prompt
              renderEditor(readOf(makeTask(ref(99))), rec2);
              assert(!sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新记录继续编辑'), 'R7b: task change hides acceptLatestRecord');
              assert.equal(sbE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存更正').attributes['data-reason'], '原记录或任务已变化，暂存内容未写入；请取消后重新核对。');
              sbE.ctx.ReactDOM.flushSync(() => eRoot.unmount());

              // 2. FieldVoidEditor: 409 context_stale shows 刷新最新报工 and keeps draft reason
              let voidRefreshed = 0, previewAttempt = 0;
              const seenVoidBodies = [];
              const sbV2 = createReact18Sandbox({});
              const Rv2 = sbV2.ctx.React;
              sbV2.ctx.__wbStubs = {
                'FieldContract.js': { hours: String, quantity: String, states: { started: '进行中' } },
                'FieldAPI.js': {
                  previewVoid: async (repRef, body) => {
                    previewAttempt++;
                    seenVoidBodies.push(body);
                    if (previewAttempt === 1) {
                      throw Object.assign(new Error('这条报工已更正，请刷新后重新核对撤销内容。'), { code: 'context_stale', status: 409 });
                    }
                    return {
                      data: {
                        can_confirm: true, state: 'active', downstream_impacts: [], warnings: [],
                        before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 0, remaining_quantity: 10, execution_state: 'started' },
                        target_report: { report_ref: repRef, original_revision_ref: body.original_revision_ref },
                        write_context: { write_token: tok('v') },
                      },
                    };
                  },
                },
                'FieldControls.jsx': { Button: simpleControlsStub(Rv2).Button, ErrorBox: () => null, Feedback: () => null, Issues: () => null, Conflicts: () => null },
                'ResourceControls.jsx': { Field: ({ label, children }) => Rv2.createElement('label', null, label, children) },
                'WorkbenchGuards.js': { confirmLeave: async () => true },
              };
              const cV2 = compile({ sources: ['shared/contract/kit.js', 'shared/session/preview-session.js', 'FieldVoidEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cV2.outputs) vm.runInContext(out.code, sbV2.ctx, { filename: out.path });
              const { FieldVoidEditor } = sbV2.ctx.__wbRuntime.getModule('FieldVoidEditor.jsx');
              const vEl2 = sbV2.document.body.appendChild(sbV2.document.createElement('div'));
              const vRoot2 = sbV2.ctx.ReactDOM.createRoot(vEl2);
              const vCmd2 = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async () => {} });
              const renderVoid2 = rev => sbV2.ctx.ReactDOM.flushSync(() => vRoot2.render(Rv2.createElement(FieldVoidEditor, {
                record: { report_ref: rRef, revision_ref: rev, report_no: 'R-96', completed_quantity: 5, effective_processing_hours: 2 },
                command: vCmd2, retained: null, guardOwner: 'v2-g', onDraft() {}, onRefresh: () => { voidRefreshed++; }, onClose() {},
              })));
              renderVoid2(rev1);
              sbV2.change(sbV2.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '录错数量' } });
              const vForm2 = sbV2.document.find(n => n.tagName === 'FORM');
              vForm2.reportValidity = () => true;
              sbV2.ctx.ReactDOM.flushSync(() => sbV2.handlers(vForm2).onSubmit({ preventDefault() {} }));
              await sbV2.turns();
              const refreshLatestBtn = sbV2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新报工');
              assert(refreshLatestBtn && !refreshLatestBtn.disabled, 'R7b: FieldVoidEditor renders 刷新最新报工 on 409 context_stale');
              assert.equal(sbV2.document.find(n => n.tagName === 'TEXTAREA').value, '录错数量', 'R7b: draft reason preserved after 409 context_stale');
              sbV2.click(refreshLatestBtn);
              assert.equal(voidRefreshed, 1);
              renderVoid2(rev2);
              assert.equal(sbV2.document.find(n => n.tagName === 'TEXTAREA').value, '录错数量', 'R7b: draft reason preserved after refreshing latest record');
              const recheckBtn2 = sbV2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '按最新报工重新查看撤销影响');
              assert(recheckBtn2 && !recheckBtn2.disabled, 'R7b: re-preview enabled with updated revision');
              sbV2.ctx.ReactDOM.flushSync(() => sbV2.handlers(vForm2).onSubmit({ preventDefault() {} }));
              await sbV2.turns();
              assert.equal(seenVoidBodies.length, 2);
              assert.equal(seenVoidBodies[1].original_revision_ref, rev2, 'R7b: second preview sends refreshed revision_ref');
              assert.equal(seenVoidBodies[1].reason, '录错数量', 'R7b: second preview keeps draft reason');
              assert(sbV2.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认撤销这次报工'), 'R7b: confirm void button shown after successful re-preview');
              sbV2.ctx.ReactDOM.flushSync(() => vRoot2.unmount());
            }

            // (h) v52 Shard 2: live FileList sync extraction, multi-guard atomic transition, BatchSplitPanel unconfirmed cleanup, PlanExportUI lazy/owned matching, ActualGanttWorkspace export abort
            {
              // 1. BatchFiles preserves file even when target.value='' empties a live FileList before async invalidate() resumes
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'BatchContract.js': { fields: [] },
                'BatchAPI.js': { importPreview: async () => ({ data: { preview_ref: tok('p'), can_confirm: true, count: 1, rows: [], deleted: [], warnings: [], write_context: {} } }) },
                'WorkbenchTerms.js': { download_started: String },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'shared/network/transport.js': { saveBlob() {} },
                'BatchControls.jsx': { display: String, rawDateEntry: () => null, rawDateEntries: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-g', confirmLeave: async () => true },
                'WorkbenchFormat.js': { number: String },
                'ResourceForms.jsx': { Feedback: () => null },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchFiles.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { BatchFiles } = sb.ctx.__wbRuntime.getModule('BatchFiles.jsx');
              const { useSnapshotTicket } = sb.ctx.__wbRuntime.getModule('shared/session/query.js');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              const cmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), clearRejection: () => true, abandon() {} });
              // 宿主的批次列表票；本例只选文件、不预检，不应续票。
              function FilesHost() {
                const ticket = useSnapshotTicket(tok('s'), async () => { throw new Error('v52: 本例不应续票'); });
                return R.createElement(BatchFiles, { mode: 'import', scope: { query: '' }, selected: [], ticket, command: cmd, onClose() {}, onCommitted() {} });
              }
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FilesHost)));
              const fileInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
              const liveList = [{ name: 'live-batches.xlsx', size: 256 }];
              const liveTarget = {
                get files() { return liveList; },
                _value: 'C:\\fakepath\\live-batches.xlsx',
                get value() { return this._value; },
                set value(v) { this._value = v; if (v === '') liveList.length = 0; },
              };
              sb.change(fileInput, { target: liveTarget });
              await sb.turns();
              assert.equal(liveTarget.value, '', 'v52: BatchFiles clears input value synchronously');
              assert.equal(liveList.length, 0, 'v52: live FileList emptied by value reset');
              assert(el.textContent.includes('live-batches.xlsx'), 'v52: BatchFiles retains extracted file across async invalidate');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            {
              // 2. WorkbenchGuards owners[] atomic prompt + PreflightBatchPicker cancels in-flight select on disabled + BatchSplitPanel abandons unconfirmed on scope change
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const compiled = compile({ sources: ['WorkbenchGuards.js'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const G = sb.ctx.__wbRuntime.getModule('WorkbenchGuards.js');
              let promptSeen = null;
              const unsub = G.subscribe(p => { promptSeen = p; });
              const r1 = G.register({ owner: 'pref', dirty: true, message: '偏好未确认' });
              const r2 = G.register({ owner: 'split', dirty: true, message: '拆批未确认' });
              const r3 = G.register({ owner: 'other', dirty: true, message: '其他无关守卫' });
              const p = G.confirmLeave({ owners: ['pref', 'split'] });
              assert(promptSeen, 'v52: multi-owner confirmLeave opens one combined prompt');
              assert.deepEqual(promptSeen.messages, ['偏好未确认', '拆批未确认'], 'v52: combined prompt only includes targeted owners');
              G.resolvePrompt(promptSeen.id, false);
              assert.equal(await p, false);
              r1(); r2(); r3(); unsub();

              // BatchSplitPanel abandons command.unconfirmed when refs/day scope changes
              let splitAbandoned = 0;
              const sbSplit = createReact18Sandbox({});
              const Rs = sbSplit.ctx.React;
              const spFrozen = Object.freeze({ requestKey: 'sp-1' });
              sbSplit.ctx.__wbStubs = {
                'ResourceControls.jsx': simpleControlsStub(Rs),
                'BatchContract.js': {},
                'WorkbenchFormat.js': { number: String },
                'BatchAPI.js': {},
                'shared/session/command-session.js': {
                  useCommand: () => commandStub({ phase: 'rejected', busy: false, unconfirmed: true, isUnconfirmed: () => true, frozen: () => spFrozen, revoked: false, stale: false, reset: () => false, abandon: () => { splitAbandoned++; }, runRefresh: fn => fn(), clearRejection() {} }),
                },
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'sp-g', confirmLeave: async () => true },
              };
              const cSplit = compile({ sources: ['shared/contract/kit.js', 'shared/session/preview-session.js', 'BatchSplitPanel.jsx'].map(readSrc), check_combined: false });
              for (const out of cSplit.outputs) vm.runInContext(out.code, sbSplit.ctx, { filename: out.path });
              const { BatchSplitPanel } = sbSplit.ctx.__wbRuntime.getModule('BatchSplitPanel.jsx');
              const sEl = sbSplit.document.body.appendChild(sbSplit.document.createElement('div'));
              const sRoot = sbSplit.ctx.ReactDOM.createRoot(sEl);
              sbSplit.ctx.ReactDOM.flushSync(() => sRoot.render(Rs.createElement(BatchSplitPanel, {
                refs: [ref(1)], day: '2026-10-10', onCommitted() {}, disabled: false, onActivityChange() {}, guardOwner: 'sp-g',
              })));
              assert.equal(splitAbandoned, 0);
              sbSplit.ctx.ReactDOM.flushSync(() => sRoot.render(Rs.createElement(BatchSplitPanel, {
                refs: [ref(2)], day: '2026-10-10', onCommitted() {}, disabled: false, onActivityChange() {}, guardOwner: 'sp-g',
              })));
              assert.equal(splitAbandoned, 1, 'v52: BatchSplitPanel abandons stale unconfirmed command when scope changes');
              sbSplit.ctx.ReactDOM.flushSync(() => sRoot.unmount());
            }

            {
              // 3. PlanExportUI skips matching while modal is closed; opening counts matches once on the host's prepared task facts
              let prepareCalls = 0, matchingCalls = 0;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'PlanGanttModel.js': {
                  scopeCaption: () => '完整计划',
                  prepareTasks: d => { prepareCalls++; return d.tasks; },
                  matching: (tasks, q) => { matchingCalls++; return tasks.filter(t => t.name.includes(q)); },
                },
                'PlanGantt.jsx': { PlanSegmentUI: () => null },
                'WorkbenchTerms.js': { download_started: String },
                'shared/network/transport.js': { saveBlob() {} },
                'PlanAPI.js': {},
              };
              const compiled = compile({ sources: ['PlanExportUI.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { PlanExportUI } = sb.ctx.__wbRuntime.getModule('PlanExportUI.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              const res = { meta: { snapshot_ref: tok('1') }, data: { plan: { plan_ref: ref(1), display_name: '计划V1' }, scope: { range_start: null, range_end: null }, task_count: 1, tasks_complete: true, tasks: [{ name: '齿轮A' }] } };
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PlanExportUI, { result: res, taskFacts: res.data.tasks, query: '齿轮', disabled: false })));
              assert.equal(matchingCalls, 0, 'v52: closed PlanExportUI does not run matching on query updates');
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出'));
              assert.deepEqual([matchingCalls, prepareCalls], [1, 0], 'v52: opening PlanExportUI computes matchedCount once on the host-prepared task facts');
              assert(el.textContent.includes('找到 1 道安排'));
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err); process.exit(1); });
        """
    )
    assert report["ok"] is True


def test_v52_final_r2_frontend_contracts():
    """Real React 18 contracts for v52 Final R2 M1, M3, M4, M5, M6, M7, M8, M9, M10 and BM2~BM5."""
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');
        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = rel => ({ path: rel, code: fs.readFileSync(path.join(appDir, rel), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = ch => ch.repeat(32);

        function createMinimalDocument() {
          const listeners = new Map();
          const listenersOf = t => listeners.get(t) || listeners.set(t, new Set()).get(t);
          const doc = {
            nodeType: 9, nodeName: '#document',
            addEventListener: (t, fn) => listenersOf(t).add(fn),
            removeEventListener: (t, fn) => listenersOf(t).delete(fn),
          };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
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
              this.childNodes.splice(this.childNodes.indexOf(child), 1);
              child.parentNode = null;
              return child;
            }
            contains(node) { for (let at = node; at; at = at.parentNode) if (at === this) return true; return false; }
            get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
            set textContent(v) { for (const c of this.childNodes.slice()) this.removeChild(c); if (v !== '') this.appendChild(doc.createTextNode(v)); }
          }
          function matchesSimpleSelector(node, token) {
            if (!node || node.nodeType !== 1) return false;
            const attrRe = /\[([a-zA-Z0-9_-]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g;
            let m;
            while ((m = attrRe.exec(token)) !== null) {
              const name = m[1];
              if (m[2] === undefined && m[3] === undefined && m[4] === undefined) {
                if (!node.hasAttribute(name)) return false;
              } else {
                const expected = m[2] ?? m[3] ?? m[4];
                if (node.getAttribute(name) !== expected) return false;
              }
            }
            const rest = token.replace(attrRe, '');
            const [tagPart, ...classes] = rest.split('.');
            if (tagPart && tagPart !== '*' && node.tagName !== tagPart.toUpperCase()) return false;
            if (classes.length) {
              const nodeClasses = node.className.trim().split(/\s+/).filter(Boolean);
              if (!classes.every(cls => nodeClasses.includes(cls))) return false;
            }
            return true;
          }
          function matchesSelectorChain(node, parts, scopeRoot) {
            if (!matchesSimpleSelector(node, parts[parts.length - 1])) return false;
            let cur = node.parentNode;
            for (let i = parts.length - 2; i >= 0; i--) {
              while (cur && cur.nodeType === 1 && !matchesSimpleSelector(cur, parts[i])) {
                if (cur === scopeRoot) { cur = null; break; }
                cur = cur.parentNode;
              }
              if (!cur || cur.nodeType !== 1) return false;
              cur = cur === scopeRoot ? null : cur.parentNode;
            }
            return true;
          }
          class Element extends Node {
            constructor(tag, ns = 'http://www.w3.org/1999/xhtml') {
              super(1, tag.toUpperCase());
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } }, namespaceURI: ns, _disabled: false, _value: '', clientWidth: 1000, clientHeight: 480, scrollLeft: 0, scrollTop: 0 });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get className() { return this.attributes.class || ''; }
            set className(v) { if (v == null || v === '') delete this.attributes.class; else this.attributes.class = String(v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get value() { return this._value; }
            set value(v) { this._value = v == null ? '' : String(v); }
            get options() { return this.childNodes.filter(c => c.nodeName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            hasAttribute(n) { return n in this.attributes; }
            addEventListener(t, fn) { if (!this._l) this._l = new Map(); if (!this._l.has(t)) this._l.set(t, new Set()); this._l.get(t).add(fn); }
            removeEventListener(t, fn) { if (this._l && this._l.has(t)) this._l.get(t).delete(fn); }
            focus() { doc.activeElement = this; }
            scrollIntoView() {}
            // 本沙盒不测两栏堆叠：详情并排预算 Hook 找不到布局容器就不观察。
            closest() { return null; }
            getBoundingClientRect() { return { top: 0, left: 0, width: 1000, height: 480, right: 1000, bottom: 480 }; }
            dispatchEvent(ev) {
              ev.target = ev.target || this;
              const chain = [];
              for (let cur = this; cur; cur = cur.parentNode) chain.push(cur);
              for (let i = chain.length - 1; i >= 0; i--) {
                const n = chain[i];
                if (n === doc) { for (const fn of listenersOf(ev.type)) fn(ev); }
                else if (n._l && n._l.has(ev.type)) { for (const fn of n._l.get(ev.type)) fn(ev); }
              }
              return true;
            }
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
            querySelectorAll(sel) {
              const parts = String(sel).trim().split(/\s+(?![^\[]*\])/).filter(Boolean);
              const out = [];
              for (const c of this.childNodes) {
                if (c.findAll) c.findAll(n => matchesSelectorChain(n, parts, this), out);
              }
              return out;
            }
            querySelector(sel) {
              const parts = String(sel).trim().split(/\s+(?![^\[]*\])/).filter(Boolean);
              for (const c of this.childNodes) {
                if (c.find) {
                  const hit = c.find(n => matchesSelectorChain(n, parts, this));
                  if (hit) return hit;
                }
              }
              return null;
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
          doc.querySelector = sel => doc.documentElement.querySelector(sel);
          doc.querySelectorAll = sel => doc.documentElement.querySelectorAll(sel);
          return doc;
        }

        function createReact18Sandbox(stubs = {}) {
          const doc = createMinimalDocument();
          const ctx = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
            DOMException, AbortController, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            crypto: require('node:crypto').webcrypto,
            MessageChannel, performance, HTMLIFrameElement: class {},
            ResizeObserver: class { observe() {} disconnect() {} },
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
          const change = (el, event) => ctx.ReactDOM.flushSync(() => handlers(el).onChange(event));
          const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
          return { ctx, document: doc, click, change, handlers, turns };
        }

        function simpleControlsStub(R) {
          return {
            Button: ({ children, onClick, disabled, busy, reason, className, icon: _icon, transfer: _transfer, ...rest }) =>
              R.createElement('button', { ...rest, type: rest.type || 'button', 'aria-busy': busy ? 'true' : undefined, disabled: Boolean(disabled || busy || reason), 'data-reason': reason || '', className, onClick }, children),
            Modal: ({ title, children, footer, onClose }) =>
              R.createElement('div', { 'data-modal': title },
                R.createElement('button', { type: 'button', 'data-modal-close': 'true', onClick: () => onClose && onClose() }, '关闭'),
                children,
                R.createElement('div', { 'data-modal-footer': 'true' }, footer)),
            ErrorBox: ({ error }) => error ? R.createElement('div', { role: 'alert', 'data-error': error.code || '' }, error.message) : null,
            Issues: ({ issues }) => issues && issues.length ? R.createElement('div', { 'data-issues': 'true' }, issues.map((x, i) => R.createElement('span', { key: i }, x.message || String(x)))) : null,
            Icon: () => null,
            Pager: () => null,
            Search: () => null,
            EmptyState: () => null,
            Field: ({ label, children }) => R.createElement('label', null, label, children),
            FieldCell: ({ children }) => children,
            focusFirstInvalid() {},
          };
        }

        (async () => {
          // M1 + R9-1：偏好保存结果未知时拆批面板停用；按正常顺序拆批确收后，宿主记下子批业务编号、把所选母批换成子批，
          // 展开着的批次选择器回第一页无票重读一次（已提交的搜索词、筛选、每页条数和搜索框里未提交的词都保留）；
          // 之后普通勾选不重读，全选当前筛选用新数据版本，清除非当前页已选留下这一页的子批，被筛到列表外的子批按业务编号取消；再展开不为旧拆批多读。
          {
            const parentRef = ref(1);
            const batchRows = [{ ref: parentRef, code: 'FREE-001', quantity: 10 }]
              .concat(Array.from({ length: 20 }, (_, i) => ({ ref: ref(200 + i), code: 'W-' + String(i + 1).padStart(2, '0'), quantity: 5 })));
            const lists = [], selections = [], splitCommands = [];
            let version = 1, runData = null, runOpts = null, resolveReplay = null, keySeq = 0;
            const ticket = () => String(version).repeat(32);
            const rowOf = r => batchRows.find(row => row.ref === r);
            const matching = q => batchRows.filter(row => row.code.includes(q.query)).sort((a, b) => (a.code < b.code ? -1 : 1));
            // 子批编号取母批末尾序号之后第一个没被占用的号，与后端复制编号同一规则：FREE-001 先拆出 FREE-002，再拆出 FREE-003。
            const nextCode = code => {
              const [, prefix, digits] = /^(.*?)(\d+)$/.exec(code);
              for (let n = Number(digits) + 1; ; n++) {
                const candidate = prefix + String(n).padStart(digits.length, '0');
                if (!batchRows.some(row => row.code === candidate)) return candidate;
              }
            };
            const entityOf = row => ({ ref: row.ref, business_code: row.code, label: '齿轮', status: 'pending', display_ready_status: 'yes',
              fields: { due_date: '2026-10-20', priority: 'normal', quantity: row.quantity }, relationships: { part_no: 'P-1', operation_count: 2 } });
            const makeInput = refs => ({ start_date: '2026-10-10', end_date: '2026-10-17', batch_refs: refs, ready_check: true, material_strategy: 'strict', missing_resource_policy: 'auto_assign', completed_policy: 'preserve_actuals' });
            const makePrefData = (id, refs) => ({
              input_ref: tok(id), input_expires_at: '2026-10-10T10:00:00',
              normalized_input: makeInput(refs),
              selected_batch_refs: refs, chassis_batch_refs: [], effective_batch_refs: refs,
              effective_config: { hold_window_source: 'default', hold_window: null },
              included_batches: refs.map(r => ({ batch_ref: r, batch_id: rowOf(r).code })), excluded_batches: [],
              unready_batches: [], no_route_batches: [], blockers: [], tasks: [],
              counts: { missing_resource_tasks: 0, auto_assign_required: 0, unready_batches: 0, no_route_batches: 0 },
            });
            const sb = createReact18Sandbox({});
            sb.ctx.ReactDOM.createPortal = node => node;
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'RunGenerationContract.js': { searchDepthTier: v => ['fast', 'standard', 'deep'].includes(v) },
              'PreflightControls.jsx': {
                Button: simpleControlsStub(R).Button, ErrorBox: simpleControlsStub(R).ErrorBox,
                Rules: ({ onInspectMaterials, materialPanel }) => R.createElement('div', null, R.createElement('button', { onClick: onInspectMaterials }, '拆批面板'), materialPanel),
                Metrics: () => null, Reasons: () => null, HoldSummary: () => null,
              },
              'WorkbenchFormat.js': { dateTime: String, date: String, number: String },
              'WorkbenchTerms.js': { due_date: String, op_type_categories: {}, merge_modes: {} },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceControls.jsx': {
                ...simpleControlsStub(R), default: { Search: 'input' },
                Pager: ({ label, page, onPage }) => label === '批次' ? R.createElement('button', { type: 'button', onClick: () => onPage(page.number + 1) }, '批次下一页') : null,
              },
              'BatchControls.jsx': { rawDateEntry: () => null },
              'BatchContract.js': { ready: [], label: String, readyLabel: String },
              // 内存批次表：列表按业务编号排序分页并交出当前数据版本；确收一次拆批就多一个子批、母批数量减少、数据版本前进。
              'BatchAPI.js': {
                list: async q => {
                  lists.push({ ...q });
                  const rows = matching(q), start = (q.page - 1) * q.size;
                  return { meta: { snapshot_ref: ticket() }, data: { entities: rows.slice(start, start + q.size).map(entityOf),
                    page: { number: q.page, size: q.size, total: rows.length, pages: Math.max(1, Math.ceil(rows.length / q.size)) } } };
                },
                selection: async q => { selections.push({ ...q }); return { data: { refs: matching(q).map(row => row.ref) } }; },
                detail: async r => ({ meta: { snapshot_ref: ticket() }, data: { ref: r, business_code: rowOf(r).code } }),
                preview: async (_kind, r) => {
                  const row = rowOf(r);
                  return { data: { entity_ref: r, preview_ref: tok('v'), source_code: row.code, original_quantity: row.quantity, child_code: nextCode(row.code),
                    quantity: 1, remaining_quantity: row.quantity - 1, child_tier: 'sub', has_materials: false, startable_quantity: null, maximum_quantity: row.quantity - 1,
                    as_of_date: '2026-10-10', materials: [], warnings: [], can_confirm: true,
                    write_context: { write_token: tok('s'), capabilities: { 'batch.split_confirm': true }, blocked_reasons: [] } } };
                },
                command: async (kind, action, r) => {
                  splitCommands.push([kind, action, r]);
                  const row = rowOf(r), child = { ref: ref(300 + splitCommands.length), code: nextCode(row.code), quantity: 1 };
                  row.quantity -= 1; batchRows.push(child); version++;
                  return { result: 'committed', receipt_ref: String(version).repeat(32),
                    data: { entity_ref: r, child_ref: child.ref, business_code: child.code, quantity: 1, remaining_quantity: row.quantity } };
                },
              },
              'PreflightAPI.js': {
                preferences: async () => ({ data: { input: makeInput([parentRef]), chassis_batch_refs: [], default_date_window: { start_date: '2026-10-10', end_date: '2026-10-16' } } }),
                savePreferences: async (input, _signal, prefKey) => { prefKey.acquire(tok('w'), { input }); throw Object.assign(new Error('偏好保存超时'), { code: 'timeout' }); },
                replayPreferences: prefKey => new Promise(resolve => { resolveReplay = () => resolve(prefKey.frozen().payload.input); }),
                preflight: async inp => ({ meta: { as_of: '2026-10-10T08:00:00' }, data: makePrefData(inp.batch_refs[0] === parentRef ? 'p' : 'c', inp.batch_refs) }),
              },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'pf-g', confirmLeave: async () => true },
              'WorkbenchPageContext.jsx': { useSnapshot() {} },
              'ResourceForms.jsx': { Feedback: () => null },
              'shared/network/transport.js': { requestKey: p => p + '-' + String(++keySeq).padStart(48, '0') },
              'RunPresentation.js': { step: () => 2 },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'resource-contract.js', 'shared/session/command-session.js',
              'shared/session/preview-session.js', 'shared/session/query.js', 'PreflightContract.js', 'PreflightBatchPicker.jsx', 'BatchSplitPanel.jsx', 'PreflightWorkspace.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { PreflightWorkspace } = sb.ctx.__wbRuntime.getModule('PreflightWorkspace.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const button = label => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === label);
            const labelled = (tag, label) => sb.document.find(n => n.tagName === tag && n.attributes['aria-label'] === label);
            const checked = code => sb.handlers(labelled('INPUT', '选择 ' + code)).checked;
            const tick = async code => { sb.change(labelled('INPUT', '选择 ' + code), { target: {} }); await sb.turns(); };
            const split = async () => {
              sb.click(button('预检可开工数量'));
              await sb.turns();
              sb.click(button('确认拆批并选择子批'));
              await sb.turns();
            };
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PreflightWorkspace, {
              initialContext: {}, onNavigate() {},
              renderRunPanel: (data, opts) => { runData = data; runOpts = opts; return null; },
            })));
            await sb.turns();
            assert.equal(runData.input_ref, tok('p'));
            sb.click(button('拆批面板'));
            await sb.turns();
            assert.equal(button('预检可开工数量').disabled, false);
            sb.click(button('开始排产检查'));
            await sb.turns();
            assert.equal(button('预检可开工数量').disabled, true, 'M1: BatchSplitPanel disabled while prefKey.unconfirmed');
            sb.click(button('重试核对上次结果'));
            await sb.turns();
            resolveReplay();
            await sb.turns();
            assert.equal(runData.input_ref, tok('p'));
            assert.equal(button('预检可开工数量').disabled, false, 'M1: BatchSplitPanel usable again once the replay confirms the saved input');
            // 展开选择器只读一次第一页；翻到第二页带着这一页的数据版本。
            sb.click(button('选择批次'));
            await sb.turns();
            assert.equal(lists.length, 1);
            sb.click(button('批次下一页'));
            await sb.turns();
            assert.deepEqual([lists.length, lists[1].page, lists[1].snapshot_ref], [2, 2, '1'.repeat(32)]);
            // 停在第二页时确认拆批：选择器回第一页无票重读一次；子批就在这一页，保持勾选，不算非当前页。
            await split();
            const firstChild = ref(301);
            assert.deepEqual(splitCommands, [['batch', 'split_confirm', parentRef]]);
            assert.equal(lists.length, 3, 'R9-1: a confirmed split rereads the open picker exactly once');
            assert.deepEqual([lists[2].page, lists[2].snapshot_ref, lists[2].query, lists[2].size], [1, undefined, '', 20],
              'R9-1: the reread drops the old ticket, returns to page 1 and keeps the filter');
            assert.equal(checked('FREE-002'), true, 'R9-1: the child on the current page stays selected');
            assert(!el.textContent.includes('含非当前页'), 'R9-1: the child on the current page is not counted as off-page');
            assert(!button('清除非当前页已选'), 'R9-1: no off-page clear is offered for the child on the current page');
            // 按子批加预算重检通过，commit 后才发布。
            // 运行面板主动改档时把所选档位作为 tierOverride 交给排产检查页（RunJobPanel.recheckTier）。
            const childRecheck = await runOpts.onRecheck({ ...makeInput([firstChild]), search_depth_tier: 'deep' }, new AbortController().signal, { owner: 2 }, 'deep');
            assert.equal(childRecheck.data.input_ref, tok('c'), 'M1: recheckForRun accepts matching child batch_refs with a search depth override');
            assert.equal(runData, null, 'R5-MAJ1: recheckForRun does not publish parent result before commit()');
            assert.equal(childRecheck.commit(), true, 'R5-MAJ1: commit() publishes parent result atomically');
            await sb.turns();
            assert.equal(runData.input_ref, tok('c'), 'R5-MAJ1: parent result published after commit()');
            // 普通勾选不重读；全选当前筛选用重读后的数据版本；清除非当前页已选留下这一页的子批。
            await tick('W-01');
            assert.equal(checked('W-01'), true);
            assert.equal(lists.length, 3, 'R9-1: ordinary toggles never reread the picker');
            sb.click(button('全选当前筛选'));
            await sb.turns();
            assert.deepEqual(selections.map(q => [q.page, q.snapshot_ref]), [[1, '2'.repeat(32)]], 'R9-1: select-filtered uses the ticket of the reread list');
            assert(el.textContent.includes('已选 22 批 · 含非当前页 2 批'));
            sb.click(button('清除非当前页已选'));
            await sb.turns();
            assert.equal(checked('FREE-002'), true, 'R9-1: clearing off-page selections keeps the child on the current page');
            assert(el.textContent.includes('已选 20 批') && !el.textContent.includes('含非当前页'));
            // 按 FREE-001 搜索后再拆：重读回第一页无票、仍按这个搜索词，搜索框里改了没提交的词不被清掉；
            // 新子批 FREE-003 不在这个搜索里，页外已选按业务编号显示，可单独取消。
            sb.click(button('清除选择'));
            await sb.turns();
            sb.change(labelled('INPUT', '搜索排产批次'), { target: { value: 'FREE-001' } });
            sb.ctx.ReactDOM.flushSync(() => sb.handlers(sb.document.find(n => n.tagName === 'FORM')).onSubmit({ preventDefault() {} }));
            await sb.turns();
            assert.deepEqual([lists.length, lists[3].query], [4, 'FREE-001']);
            await tick('FREE-001');
            sb.change(labelled('INPUT', '搜索排产批次'), { target: { value: 'FREE' } });
            await split();
            assert.equal(lists.length, 5, 'R9-1: a split under a search rereads exactly once');
            assert.deepEqual([lists[4].page, lists[4].snapshot_ref, lists[4].query], [1, undefined, 'FREE-001'], 'R9-1: the reread keeps the submitted search');
            assert.equal(sb.handlers(labelled('INPUT', '搜索排产批次')).value, 'FREE', 'R9-1: unsubmitted search text survives the reread');
            sb.click(button('查看非当前页已选（1 批）'));
            const cancelChild = labelled('BUTTON', '取消选择 FREE-003');
            assert(cancelChild, 'R9-1: a filtered-out child is listed by its business code');
            sb.click(cancelChild);
            await sb.turns();
            assert(el.textContent.includes('已选 0 批'));
            // 收起再展开：重新挂载只读一次第一页，不为展开前已确收的拆批再读。
            sb.click(button('收起范围'));
            sb.click(button('选择批次'));
            await sb.turns();
            assert.equal(lists.length, 6, 'R9-1: mounting after an earlier split reads the list once');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // M3: DashboardHandling.reloadItem calls C.list(cleanQuery, signal, item_ref) first, blocks out-of-scope, then calls C.detail with fresh snapshot_ref
          {
            const calls = [];
            let inScopeNow = true;
            const itemRef = ref(3);
            const freshItem = {
              item_ref: itemRef, subject: '交期风险-新',
              handling: { status: 'following', owner: '李工', deadline: '2026-10-20', action: '跟进', remark: '已更新', completed_at: '', completion_evidence: '', evidence_reference_text: '' },
              allowed_transitions: ['following', 'closed'], risk: {},
              transition_rules: { reopen: null, transitions: { following: { backward: false, required_fields: ['owner', 'deadline', 'action'] }, closed: { backward: false, required_fields: ['owner', 'deadline', 'action', 'completed_at', 'completion_evidence', 'evidence_reference_text'] } } },
              write_context: { write_token: tok('n'), capabilities: { transition: true } },
            };
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'DashboardContract.js': {
                fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
                statuses: { new: '待分析', following: '跟进中', closed: '已关闭' },
                labels: { status: '处置状态', owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明', evidence_ref: '已核验附件编号' },
                scope: v => ({ category: 'all', status: 'all', query: '', sort: 'subject', direction: 'asc', page: 1, size: 20, source: 'production', ...v }),
                check() {},
                list: async (q, _sig, checkRef) => {
                  calls.push({ op: 'list', q: { ...q }, checkRef });
                  assert.equal('snapshot_ref' in q, false, 'M3: list must NOT send stale snapshot_ref');
                  return {
                    meta: { snapshot_ref: tok('s') },
                    data: { items: [], checked_item: { item_ref: checkRef, in_scope: inScopeNow } },
                  };
                },
                detail: async (id, q) => {
                  calls.push({ op: 'detail', id, q: { ...q } });
                  assert.equal(q.snapshot_ref, tok('s'), 'M3: detail must carry fresh snapshot_ref from list');
                  return { data: { item: freshItem } };
                },
              },
              'DashboardPanels.jsx': { Facts: () => null, Risk: () => null, Status: () => null },
              'ResourceControls.jsx': simpleControlsStub(R),
              'WorkbenchGuards.js': { useDirtyGuard: () => 'dh-g', confirmLeave: async () => true },
              'WorkbenchTerms.js': { outcomes: { done: String } },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'DashboardHandling.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { DashboardHandling } = sb.ctx.__wbRuntime.getModule('DashboardHandling.jsx');
            const WB = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const initItem = { ...freshItem, handling: { ...freshItem.handling, status: 'new' }, allowed_transitions: ['new', 'following'],
              transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
              write_context: { write_token: tok('o'), capabilities: { transition: true } } };
            const initRead = { data: { item: initItem } };
            const cmd = { saved: null, busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, ledger: WB.createBasisLedger(), clearRejection() {}, abandon() {}, runRefresh: fn => fn(), submit: async () => {} };
            // 宿主按条目持有读取：弹窗重读向它发布，待核对由宿主现值与草稿依据派生。
            function Host() {
              return R.createElement(DashboardHandling, { basis: WB.useWriteBasis(cmd.ledger, initRead), scope: { category: 'delivery', snapshot_ref: tok('x') }, command: cmd, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true } });
            }
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Host)));
            // (a) Out of scope -> stops after list and alerts
            inScopeNow = false;
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
            await sb.turns();
            assert.equal(calls.length, 1);
            assert.equal(calls[0].op, 'list');
            assert(el.textContent.includes('这条记录在最新列表中已消除或不在当前筛选范围，请关闭后刷新列表查看。'), 'M3: out-of-scope alert shown');
            // (b) In scope -> list then detail with fresh snapshot_ref
            inScopeNow = true;
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
            await sb.turns();
            assert.deepEqual(calls.map(c => c.op), ['list', 'list', 'detail'], 'M3: list -> detail chain executed');
            assert(el.textContent.includes('已读到最新条目（当前状态：跟进中）'), 'M3: review updated from detail');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // M4: SystemMaintenanceRecords abortTransfer clears busy state so switching backup A->B->A or tab hide/show never revives aria-busy
          {
            const bA = { key: 'a'.repeat(64), record_kind: 'backup_file', backup_ref: ref(10), filename: 'a.db', type: 'manual', status: 'unverified', size_bytes: 100, time: '2026-10-10T08:00:00', summary: 'a.db', body: '', write_context: { write_token: tok('a') } };
            const bB = { key: 'b'.repeat(64), record_kind: 'backup_file', backup_ref: ref(11), filename: 'b.db', type: 'manual', status: 'unverified', size_bytes: 100, time: '2026-10-10T09:00:00', summary: 'b.db', body: '', write_context: { write_token: tok('b') } };
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'SystemMaintenanceAPI.js': {
                read: async () => ({ meta: { snapshot_ref: tok('s'), as_of: '2026-10-10T09:00:00' }, data: { rows: [bA, bB], sources: [], page: { number: 1, size: 10, total: 2, pages: 1 }, capabilities: { blocked_reason: '' }, create_context: { write_token: tok('w') } } }),
                blocked: () => '',
                downloadBackup: () => new Promise(() => {}),
              },
              'SystemMaintenanceControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: simpleControlsStub(R).ErrorBox, Confirm: () => null },
              'SystemRestoreStatus.js': { labels: {} },
              'shared/ui/icons.jsx': { SMIcon: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchFormat.js': { dateTime: String, number: String },
              'WorkbenchTerms.js': { data_as_of: String },
              'ResourceControls.jsx': simpleControlsStub(R),
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'SystemMaintenanceRecords.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { SystemMaintenanceRecords } = sb.ctx.__wbRuntime.getModule('SystemMaintenanceRecords.jsx');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const baseProps = {
              kind: 'backups', pageSize: 10, onPageSize() {}, revision: 0,
              command: commandStub({ locked: false, lockedReason: '', execute() {}, clearOutcome() {} }),
              initialContext: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null },
              onReadContext() {},
            };
            const renderRecs = active => sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemMaintenanceRecords, { ...baseProps, active })));
            renderRecs(true);
            await sb.turns();
            const rows = () => sb.document.findAll(n => n.tagName === 'TR' && n.attributes['data-record-kind'] === 'backup_file');
            sb.click(rows()[0]);
            const selectedRows = () => rows().map(row => row.attributes['data-selected'] === 'true');
            assert.deepEqual(selectedRows(), [true, false]);
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份'));
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份').attributes['aria-busy'], 'true');
            // Switch A -> B -> A: busy must NOT revive on A!
            sb.click(rows()[1]);
            assert.deepEqual(selectedRows(), [false, true]);
            sb.click(rows()[0]);
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份').attributes['aria-busy'], undefined, 'M4: switching A->B->A clears aborted transfer busy');
            // Start download again -> hide tab (active=false) -> show tab (active=true): busy must NOT revive!
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份'));
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份').attributes['aria-busy'], 'true');
            renderRecs(false);
            await sb.turns();
            renderRecs(true);
            await sb.turns();
            assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '下载备份').attributes['aria-busy'], undefined, 'M4: tab hide->show clears aborted transfer busy');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // M5 + BM2 + AOD-10: ProcessDetail owns single partReadSeq/AbortController; ProcessRouteEntry & ProcessGroupEditor stale lock + dirty clear + reloadingPart disable
          {
            // (a) ProcessDetail aborts earlier in-flight reloadLatestPart and ignores out-of-order stale response
            const detailDeferreds = [];
            const partRef = ref(20);
            const makePart = (snap, label) => ({
              meta: { source: 'production', snapshot_ref: snap }, warnings: [],
              data: {
                ref: partRef, business_code: 'P-20', label, fields: { route_raw: '10: 车削', route_parsed: 'yes', remark: '' },
                operations: [{ ref: ref(21), sequence: 10, label: '车削', status: 'active', source: 'internal', op_type_ref: ref(22), op_type_label: '车削', supplier_ref: null, supplier_label: null, setup_hours: 1, unit_hours: 2, external_days: null, external_group_ref: null, external_days_source: null, confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [], pending: null }],
                external_groups: [], issues: [], relationships: { batch_count: 0, operation_count: 1 },
                workflow: { stage: 'source', ready: false, route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
                write_context: { write_token: snap, capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] },
              },
            });
            let srcProps = null;
            const sbP = createReact18Sandbox({});
            const Rp = sbP.ctx.React;
            const detailCmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, reset: () => true, abandon: () => true, clearRejection: () => true, runRefresh: fn => fn() });
            const initialRead = makePart(tok('0'), '初始');
            sbP.ctx.__wbStubs = {
              'ProcessContract.js': { workflowStateLabel: () => '已确认', groupIndex: () => new Map(), sourceLabel: String, groupCycle: () => '' },
              'shared/session/command-session.js': { useCommand: () => detailCmd },
              'ProcessAPI.js': {
                detail: (_k, _r, signal) => new Promise((resolve, reject) => detailDeferreds.push({ resolve, reject, signal })),
              },
              'shared/session/query.js': { useQuery: () => ({ result: initialRead, error: null, loading: false, reload() {} }) },
              'ResourceControls.jsx': simpleControlsStub(Rp),
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ProcessControls.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'pd-g', confirmLeave: async () => true },
              'ResourceForms.jsx': { Feedback: () => null },
              'ProcessSourceEditor.jsx': props => { srcProps = props; return null; },
              'ProcessHoursEditor.jsx': () => null,
              'ProcessRouteEntry.jsx': () => null,
              'ProcessFileActions.jsx': () => null,
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchFormat.js': { dateTime: String, instant: String },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: {} },
            };
            const cP = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/subject-lifecycle.js', 'ProcessStageEditor.jsx', 'ProcessDetail.jsx'].map(readSrc), check_combined: false });
            for (const out of cP.outputs) vm.runInContext(out.code, sbP.ctx, { filename: out.path });
            const { ProcessDetail } = sbP.ctx.__wbRuntime.getModule('ProcessDetail.jsx');
            const pEl = sbP.document.body.appendChild(sbP.document.createElement('div'));
            const pRoot = sbP.ctx.ReactDOM.createRoot(pEl);
            sbP.ctx.ReactDOM.flushSync(() => pRoot.render(Rp.createElement(ProcessDetail, { partRef, onClose() {}, onCommitted() {} })));
            await sbP.turns();
            const p1 = srcProps.onReloadPart(new AbortController().signal);
            const p2 = srcProps.onReloadPart(new AbortController().signal);
            assert.equal(detailDeferreds[0].signal.aborted, true, 'M5: second reloadLatestPart aborts first controller');
            assert.equal(detailDeferreds[1].signal.aborted, false);
            detailDeferreds[1].resolve(makePart(tok('2'), '版本2'));
            detailDeferreds[0].resolve(makePart(tok('1'), '旧版本1'));
            const [r1, r2] = await Promise.all([p1, p2]);
            await sbP.turns();
            assert.equal(r1, null, 'M5: superseded reload returns null');
            assert.equal(r2.fresh.meta.snapshot_ref, tok('2'));
            assert.equal(srcProps.basis.current.meta.snapshot_ref, tok('0'), 'M5: staged reload does not publish before commit()');
            sbP.ctx.ReactDOM.flushSync(() => assert.equal(r2.commit(), true));
            assert.equal(srcProps.basis.current.meta.snapshot_ref, tok('2'), 'M5: the detail basis publishes the read at commit()');
            assert.equal(srcProps.reloadingPart, false);
            sbP.ctx.ReactDOM.flushSync(() => pRoot.unmount());

            // (b) BM2: ProcessRouteEntry keeps stale lock across edit & failed reload, and clears dirty on acceptMerged same-value route
            const dirtyHistory = [];
            let routePreviewFail = true, reloadFail = true;
            const sbR = createReact18Sandbox({});
            const Rr = sbR.ctx.React;
            const routePart = (snap, opName) => ({
              meta: { source: 'production', snapshot_ref: snap },
              data: {
                ref: partRef, business_code: 'P-20', fields: { route_raw: '10: ' + opName },
                operations: [{ ref: ref(25), sequence: 10, label: opName, status: 'active', source: 'internal', op_type_ref: null, op_type_label: opName, supplier_ref: null, supplier_label: null, external_group_ref: null, setup_hours: null, unit_hours: null, external_days: null, confirmation: { source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'unconfirmed', confirmed_at: null } } }],
                external_groups: [],
                workflow: { stage: 'source', ready: false, route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
              },
            });
            sbR.ctx.__wbStubs = {
              'ProcessContract.js': { previewBody: (_m, raw, _rows, snap) => ({ mode: 'text', route_raw: raw, snapshot_ref: snap }), sourceLabel: String, valueText: String, stageLabel: String, workflowStateLabel: String },
              'ProcessAPI.js': {
                routePreview: async (_ref, body) => {
                  if (routePreviewFail) throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
                  return { data: { operations: [{ sequence: 10, op_type_name: body.route_raw.replace(/^10:\s*/, '') }], diagnostics: [], affected_groups: [], can_confirm_route: true, counts: { operations: 1, recognized: 1, unknown: 0 }, normalized_input: body.route_raw, baseline: { operation_count: 1, external_group_count: 0, has_published_template: false }, changes: { added: [], removed: [], retained: [10], text_corrected: [], same_sequence_changed: [] }, write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] } }, meta: { source: 'production' }, warnings: [] };
                },
              },
              'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } } }) }) },
              'shared/session/query.js': { useQuery: () => ({ result: null, error: null, loading: false }) },
              'ResourceControls.jsx': simpleControlsStub(Rr),
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchGuards.js': { confirmLeave: async () => true },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: {} },
              'WorkbenchFormat.js': { dateTime: String, instant: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const cR = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessRouteDraft.js', 'ProcessStageEditor.jsx', 'ProcessRouteEntry.jsx'].map(readSrc), check_combined: false });
            for (const out of cR.outputs) vm.runInContext(out.code, sbR.ctx, { filename: out.path });
            const { ProcessRouteEntry } = sbR.ctx.__wbRuntime.getModule('ProcessRouteEntry.jsx');
            const { useWriteBasis } = sbR.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const rEl = sbR.document.body.appendChild(sbR.document.createElement('div'));
            const rRoot = sbR.ctx.ReactDOM.createRoot(rEl);
            const rCmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, abandon() {}, clearRejection() {}, runRefresh: fn => fn() });
            // 宿主（ProcessDetail）持有零件详情读取：刷新失败记在它身上，成功即向它发布。
            const rInit = routePart(tok('1'), '车削');
            let rBasis = null;
            const RHost = props => { rBasis = useWriteBasis(props.command.ledger, rInit); return Rr.createElement(ProcessRouteEntry, { ...props, basis: rBasis }); };
            const renderR = () => sbR.ctx.ReactDOM.flushSync(() => rRoot.render(Rr.createElement(RHost, {
              command: rCmd, guardOwner: 'rg', active: true, disabled: false,
              reloadingPart: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, subjectRetired: false,
              onClose() {}, onDirty: (k, v) => dirtyHistory.push([k, v]),
              onReloadPart: async () => {
                if (reloadFail) { rBasis.fail(); throw new Error('网络中断'); }
                const fresh = routePart(tok('2'), '铣削');
                return { fresh, commit: () => { rBasis.publish(fresh); return true; } };
              },
            })));
            renderR();
            // Edit text to '10: 铣削' -> dirty true -> preflight throws snapshot_stale -> stale lock engages
            sbR.change(sbR.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '10: 铣削' } });
            assert.deepEqual(dirtyHistory.at(-1), ['route', true]);
            sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
            await sbR.turns();
            assert.equal(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线').disabled, true, 'BM2: snapshot_stale locks preflight');
            // Editing input or failed reload must NOT unlock stale!
            sbR.change(sbR.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '10: 铣削 ' } });
            assert.equal(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线').disabled, true, 'BM2: editing input does NOT clear stale lock');
            sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sbR.turns();
            assert.equal(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线').disabled, true, 'BM2: failed reload does NOT clear stale lock');
            // Now reload succeeds with same route '10: 铣削' on snapshot tok('2') -> acceptMerged clears BOTH stale AND dirty!
            sbR.change(sbR.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '10: 铣削' } });
            reloadFail = false; routePreviewFail = false;
            sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sbR.turns();
            sbR.click(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
            await sbR.turns();
            assert.equal(sbR.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线').disabled, false, 'BM2: advancing to new snapshot_ref unlocks preflight');
            assert.deepEqual(dirtyHistory.at(-1), ['route', false], 'BM2: accepting remote same-value route clears dirty guard');
            sbR.ctx.ReactDOM.flushSync(() => rRoot.unmount());
          }

          // M6: ProcessSourceEditor / ProcessGroupEditor / ProcessHoursEditor linked 3-way merges + BM2 ProcessGroupEditor reloadingPart lock
          {
            // (a) ProcessSourceEditor: concurrent local op_type T3 + remote supplier S2 -> aligns to after, NO hybrid T3/S2!
            const op1 = ref(31), t1 = ref(32), t3 = ref(33), s1 = ref(34), s2 = ref(35);
            const makeSrcPart = (snap, opTypeRef, opTypeLabel, supRef, supLabel) => ({
              meta: { source: 'production', snapshot_ref: snap },
              data: {
                ref: ref(30),
                operations: [{ ref: op1, sequence: 10, label: '外协热处理', status: 'active', source: 'external', op_type_ref: opTypeRef, op_type_label: opTypeLabel, op_type_category: 'external', supplier_ref: supRef, supplier_label: supLabel, external_group_ref: null, confirmation: { source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [], pending: null }],
                external_groups: [], supplier_candidates: { [t1]: [s1, s2] },
                workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null }, stage: 'source', ready: false },
                write_context: { write_token: snap, capabilities: { 'process.source_confirm': true }, blocked_reasons: [] },
              },
            });
            const sbS = createReact18Sandbox({});
            const Rs = sbS.ctx.React;
            sbS.ctx.ReactDOM.createPortal = x => x;
            sbS.ctx.__wbStubs = {
              'ProcessContract.js': { groupIndex: () => new Map(), groupCycle: () => '', sourceLabel: s => s, workflowStateLabel: String, stageLabel: String, valueText: String },
              'ProcessAPI.js': {},
              'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [{ ref: t3, business_code: 'T3', label: '工种T3', status: 'active', fields: { category: 'external' } }], page: { number: 1, size: 50, total: 1 } }, warnings: [] }) }) },
              'shared/session/query.js': { useQuery: (_fn, _deps, opts) => opts && opts.enabled !== undefined ? { result: null, loading: false, error: null } : ({ result: { data: { entities: [{ ref: t3, business_code: 'T3', label: '工种T3', status: 'active', fields: { category: 'external' } }], page: { number: 1, size: 50, total: 1 } }, warnings: [] }, loading: false, error: null }) },
              'ResourceControls.jsx': simpleControlsStub(Rs),
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchGuards.js': { confirmLeave: async () => true },
              'WorkbenchFormat.js': { dateTime: String, instant: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: {} },
              'ProcessOpTypeCreate.jsx': () => null,
            };
            const cS = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of cS.outputs) vm.runInContext(out.code, sbS.ctx, { filename: out.path });
            const { ProcessSourceEditor } = sbS.ctx.__wbRuntime.getModule('ProcessSourceEditor.jsx');
            // 宿主（ProcessDetail）持有零件详情读取，三个阶段编辑器各自刷新成功都向它发布。
            const { useWriteBasis } = sbS.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const sEl = sbS.document.body.appendChild(sbS.document.createElement('div'));
            const sRoot = sbS.ctx.ReactDOM.createRoot(sEl);
            const sCmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, abandon() {}, runRefresh: fn => fn(), clearRejection() {} });
            const sInit = makeSrcPart(tok('1'), t1, '工种T1', s1, '供应商S1'), sFresh = makeSrcPart(tok('2'), t1, '工种T1', s2, '供应商S2');
            let sBasis = null;
            const SHost = props => { sBasis = useWriteBasis(props.command.ledger, sInit); return Rs.createElement(ProcessSourceEditor, { ...props, basis: sBasis }); };
            sbS.ctx.ReactDOM.flushSync(() => sRoot.render(Rs.createElement(SHost, {
              command: sCmd, guardOwner: 'sg', disabled: false, subjectRetired: false,
              onDirty() {}, onOverlay() {}, onReloadPart: async () => ({ fresh: sFresh, commit: () => { sBasis.publish(sFresh); return true; } }), reloadingPart: false,
            })));
            // Locally pick op_type T3 (which also clears supplier locally), while remote changed supplier to S2
            sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 10 工种'));
            sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '采用 工种T3'));
            sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sbS.turns();
            sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
            await sbS.turns();
            const srcAlert = sbS.document.find(n => n.attributes.role === 'alert');
            assert(srcAlert && srcAlert.textContent.includes('工序 10 归属、工种与供应商'), 'M6: Source linked conflict reported: ' + (srcAlert && srcAlert.textContent));
            assert(sEl.textContent.includes('工种T1') && sEl.textContent.includes('供应商S2') && !sEl.textContent.includes('工种T3'), 'M6: Source aligned to after without T3/S2 hybrid');
            sbS.ctx.ReactDOM.flushSync(() => sRoot.unmount());

            // (b) ProcessHoursEditor: remote group member change + local total_days edit -> conflict; remote merges op into group -> locked!
            const hOp1 = ref(41), hOp2 = ref(42), hOp3 = ref(43), gRef = ref(44), sup1 = ref(45);
            const makeHoursPart = (snap, op2InGroup, op3InGroup, grpDays) => ({
              meta: { source: 'production', snapshot_ref: snap },
              data: {
                ref: ref(40),
                operations: [
                  { ref: hOp1, sequence: 10, label: '外协1', status: 'active', source: 'external', op_type_ref: ref(46), op_type_label: '热处理', supplier_ref: sup1, supplier_label: 'S1', setup_hours: null, unit_hours: null, external_days: null, external_group_ref: gRef, external_days_source: 'group', confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                  { ref: hOp2, sequence: 20, label: '外协2', status: 'active', source: 'external', op_type_ref: ref(46), op_type_label: '热处理', supplier_ref: sup1, supplier_label: 'S1', setup_hours: null, unit_hours: null, external_days: op2InGroup ? null : 4, external_group_ref: op2InGroup ? gRef : null, external_days_source: op2InGroup ? 'group' : 'operation', confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                  { ref: hOp3, sequence: 30, label: '外协3', status: 'active', source: 'external', op_type_ref: ref(46), op_type_label: '热处理', supplier_ref: sup1, supplier_label: 'S1', setup_hours: null, unit_hours: null, external_days: op3InGroup ? null : 3, external_group_ref: op3InGroup ? gRef : null, external_days_source: op3InGroup ? 'group' : 'operation', confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                ],
                external_groups: [{ ref: gRef, start_sequence: 10, end_sequence: op3InGroup ? 30 : 20, merge_mode: 'merged', total_days: grpDays, supplier_ref: sup1, supplier_label: 'S1', remark: '', issues: [] }],
                workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null }, stage: 'hours', ready: false },
                write_context: { write_token: snap, capabilities: { 'process.hours_confirm': true }, blocked_reasons: [] },
              },
            });
            const sbH = createReact18Sandbox({});
            const Rh = sbH.ctx.React;
            sbH.ctx.__wbStubs = {
              'ProcessContract.js': { groupIndex: rows => new Map(rows.map(r => [r.ref, r])), groupCycle: (row, groups) => row.external_days_source === 'group' ? '整段 ' + groups.get(row.external_group_ref).total_days + ' 天' : '', sourceLabel: String, workflowStateLabel: String, stageLabel: String, valueText: String },
              'ResourceControls.jsx': simpleControlsStub(Rh),
              'ResourceTables.jsx': { Pager: () => null },
              'ProcessControls.jsx': () => null,
              'ProcessGroupEditor.jsx': () => null,
              'WorkbenchGuards.js': { confirmLeave: async () => true },
              'WorkbenchFormat.js': { dateTime: String, instant: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: { merged: '合并' } },
            };
            const cH = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessHoursEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of cH.outputs) vm.runInContext(out.code, sbH.ctx, { filename: out.path });
            const { ProcessHoursEditor } = sbH.ctx.__wbRuntime.getModule('ProcessHoursEditor.jsx');
            const { useWriteBasis: useHoursBasis } = sbH.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const hEl = sbH.document.body.appendChild(sbH.document.createElement('div'));
            const hRoot = sbH.ctx.ReactDOM.createRoot(hEl);
            const hInit = makeHoursPart(tok('1'), true, false, 5), hFresh = makeHoursPart(tok('2'), true, true, 5);
            let hBasis = null;
            const HHost = props => { hBasis = useHoursBasis(props.command.ledger, hInit); return Rh.createElement(ProcessHoursEditor, { ...props, basis: hBasis }); };
            sbH.ctx.ReactDOM.flushSync(() => hRoot.render(Rh.createElement(HHost, {
              command: sCmd, guardOwner: 'hg', disabled: false, subjectRetired: false,
              onDirty() {}, onOverlay() {}, onFileAction() {},
              onReloadPart: async () => ({ fresh: hFresh, commit: () => { hBasis.publish(hFresh); return true; } }), reloadingPart: false,
            })));
            // Local edits group total_days 5 -> 9 AND local edits op3 standalone external_days 3 -> 7
            sbH.change(sbH.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协组 10 至 20 总周期'), { target: { value: '9' } });
            sbH.change(sbH.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 30 外协周期'), { target: { value: '7' } });
            // Remote expands group to include op3 (10..30) while keeping total_days=5 -> group total_days conflicts AND op3 external_days is locked!
            sbH.click(sbH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sbH.turns();
            sbH.click(sbH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
            await sbH.turns();
            const hAlert = sbH.document.find(n => n.attributes.role === 'alert');
            assert(hAlert && hAlert.textContent.includes('外协组 10 至 30 总周期'), 'M6: Hours reports group total_days conflict when members changed: ' + (hAlert && hAlert.textContent));
            assert(hAlert && hAlert.textContent.includes('工序 30 外协周期') && hAlert.textContent.includes('锁定或改为只读'), 'M6: Hours reports locked notice when op merged into group');
            assert.equal(sbH.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协组 10 至 30 总周期').value, '5', 'M6: group total_days aligned to after');
            sbH.ctx.ReactDOM.flushSync(() => hRoot.unmount());

            // (c) ProcessGroupEditor: linked (operation_refs, supplier_ref, total_days) conflict + BM2 reloadingPart blocks preview/submit
            const sbG = createReact18Sandbox({});
            const Rg = sbG.ctx.React;
            sbG.ctx.ReactDOM.createPortal = x => x;
            sbG.ctx.__wbStubs = {
              'ProcessContract.js': { sourceLabel: String, valueText: String, workflowStateLabel: String, stageLabel: String },
              'ProcessAPI.js': {
                stagePreview: async () => ({ data: { changes: [], write_context: { write_token: tok('w') } }, meta: { source: 'production' } }),
              },
              'ResourceControls.jsx': simpleControlsStub(Rg),
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'ProcessSourceEditor.jsx': { ProcessSourcePicker: () => null },
              'WorkbenchGuards.js': { confirmLeave: async () => true },
              'WorkbenchFormat.js': { dateTime: String, instant: String },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: { merged: '合并' } },
            };
            const cG = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessGroupEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of cG.outputs) vm.runInContext(out.code, sbG.ctx, { filename: out.path });
            const { ProcessGroupEditor } = sbG.ctx.__wbRuntime.getModule('ProcessGroupEditor.jsx');
            const { useWriteBasis: useGroupBasis } = sbG.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const gEl = sbG.document.body.appendChild(sbG.document.createElement('div'));
            const gRoot = sbG.ctx.ReactDOM.createRoot(gEl);
            const gInit = makeHoursPart(tok('1'), true, false, 5);
            const gAfter = makeHoursPart(tok('2'), true, true, 5);
            let gBasis = null;
            const GHost = props => { gBasis = useGroupBasis(props.command.ledger, gInit); return Rg.createElement(ProcessGroupEditor, { ...props, basis: gBasis }); };
            const renderG = reloading => sbG.ctx.ReactDOM.flushSync(() => gRoot.render(Rg.createElement(GHost, {
              command: sCmd, guardOwner: 'gg', disabled: false, subjectRetired: false, onDirty() {},
              onReloadPart: async () => ({ fresh: gAfter, commit: () => { gBasis.publish(gAfter); return true; } }), reloadingPart: reloading, onClose() {},
            })));
            renderG(false);
            sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '修改范围 / 供应商'));
            sbG.change(sbG.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '整段外协周期'), { target: { value: '9' } });
            sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检外协段'));
            await sbG.turns();
            assert.equal(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存外协段').disabled, false);
            // While reloadingPart=true (model.busy), submit and preflight MUST disable with '正在读取最新资料。'!
            renderG(true);
            const confirmGrpBtn = sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存外协段');
            assert.equal(confirmGrpBtn.disabled, true, 'BM2: ProcessGroupEditor disables confirm during reloadingPart');
            assert.equal(confirmGrpBtn.attributes['data-reason'], '正在读取最新资料。');
            renderG(false);
            sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sbG.turns();
            sbG.click(sbG.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
            await sbG.turns();
            const gAlert = sbG.document.find(n => n.attributes.role === 'alert');
            assert(gAlert && gAlert.textContent.includes('外协段 10 至 30成员工序、供应商与整段周期'), 'M6: ProcessGroupEditor linked conflict reported: ' + (gAlert && gAlert.textContent));
            assert.equal(sbG.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '整段外协周期').value, '5', 'M6: ProcessGroupEditor aligns total_days to after when members changed');
            sbG.ctx.ReactDOM.flushSync(() => gRoot.unmount());
          }

          // M7 + M8: resource-contract.js rebaseDraft linked groups (material unit+stock_qty, op_type category+default_merge_mode)
          {
            const sb = createReact18Sandbox({ 'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} } });
            const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const C = sb.ctx.__wbRuntime.getModule('resource-contract.js');
            // M7 material: remote changes unit 件 -> 箱, local changes stock_qty 100 -> 120 => conflict '计量单位与当前库存', aligned to fresh!
            const matBefore = { business_code: 'M1', label: '螺栓', status: 'active', fields: { spec: '', unit: '件', remark: '', stock_qty: 100 }, relationships: {} };
            const matAfter = { ...matBefore, fields: { ...matBefore.fields, unit: '箱', stock_qty: 10 } };
            const matLocal = C.draft('material', matBefore);
            matLocal.fields.stock_qty = '120';
            const matMerged = C.rebaseDraft('material', matLocal, C.draft('material', matBefore), matAfter);
            assert.equal(matMerged.draft.fields.unit, '箱');
            assert.equal(matMerged.draft.fields.stock_qty, '10', 'M7: never merges 120 件 into 120 箱');
            assert.deepEqual(Array.from(matMerged.conflicts), ['计量单位与当前库存']);

            // M8 op_type (1): local switches external -> internal, remote changes default_merge_mode separate -> merged => conflict, aligned to fresh!
            const opBefore = { business_code: 'OT1', label: '热处理', fields: { category: 'external', default_merge_mode: 'separate', remark: '' }, relationships: {} };
            const opAfter = { ...opBefore, fields: { ...opBefore.fields, default_merge_mode: 'merged' } };
            const opLocal1 = C.draft('op_type', opBefore);
            opLocal1.fields.category = 'internal';
            opLocal1.fields.default_merge_mode = '';
            const opMerged1 = C.rebaseDraft('op_type', opLocal1, C.draft('op_type', opBefore), opAfter);
            assert.equal(opMerged1.draft.fields.category, 'external');
            assert.equal(opMerged1.draft.fields.default_merge_mode, 'merged', 'M8: remote default_merge_mode preserved on category conflict');
            assert.deepEqual(Array.from(opMerged1.conflicts), ['工种归属与默认周期规则']);

            // M8 op_type (2): remote switches external -> internal, local ONLY edited default_merge_mode => locked ['默认周期规则']!
            const opAfterInt = { ...opBefore, fields: { ...opBefore.fields, category: 'internal', default_merge_mode: null } };
            const opLocal2 = C.draft('op_type', opBefore);
            opLocal2.fields.default_merge_mode = 'merged';
            const opMerged2 = C.rebaseDraft('op_type', opLocal2, C.draft('op_type', opBefore), opAfterInt);
            assert.equal(opMerged2.draft.fields.category, 'internal');
            assert.equal(opMerged2.draft.fields.default_merge_mode, '');
            assert.deepEqual(Array.from(opMerged2.conflicts), []);
            assert.deepEqual(Array.from(opMerged2.locked), ['默认周期规则'], 'M8: revoked default_merge_mode reported in locked');
          }

          // M7 + M9: BatchMaterialEditor unit-qty conflict, new-row unit change, header quantity display & batch quantity change alert
          {
            let reviewResponse = null, choiceEntities = [{ ref: ref(55), business_code: 'M-NEW', label: '新料', status: 'active', fields: { unit: '件' } }];
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'BatchAPI.js': {
                detail: async () => reviewResponse,
                materialChoices: async () => ({ meta: { snapshot_ref: tok('m') }, data: { entities: choiceEntities, page: { number: 1, size: 20, total: 1 } } }),
                materialDetail: async refId => {
                  const found = choiceEntities.find(item => item.ref === refId) || { status: 'active', fields: { unit: '件' } };
                  return { data: found };
                },
              },
              'BatchContract.js': {},
              'WorkbenchGuards.js': { useDirtyGuard: () => 'bm-g', confirmLeave: async () => true },
              'ResourceControls.jsx': simpleControlsStub(R),
              'ResourceForms.jsx': { Feedback: () => null },
              'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
            const mat1 = ref(51), mat2 = ref(52);
            const baseEntity = {
              ref: ref(50), business_code: 'B-50', fields: { quantity: 10 },
              operations: [],
              materials: {
                requirements: [
                  { row_key: 'rk-1', material_ref: mat1, business_code: 'M-1', label: '铜棒', unit: '件', required_quantity: 10, available_quantity: 2, operation_ref: null, review_required: false, arrivals: [], issues: [] },
                  { row_key: 'rk-2', material_ref: mat2, business_code: 'M-2', label: '铝棒', unit: 'kg', required_quantity: 8, available_quantity: 0, operation_ref: null, review_required: false, arrivals: [], issues: [] },
                ],
              },
              write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
            };
            const cmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection() {}, runRefresh: fn => fn(), submit: async () => {}, reset: () => true, abandon: () => true });
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MatHost, { source: { meta: {}, data: baseEntity }, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
            await sb.turns();
            assert(el.textContent.includes('当前批次数量：10 件'), 'M9: displays current batch quantity in modal header');
            // Local edits M-1 required_quantity to 120, removes M-2, adds M-NEW (unit '件')
            sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1需求量'), { target: { value: '120' } });
            sb.click(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '移除需求')[1]);
            sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: ref(55) } });
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
            // Remote changes batch quantity 10 -> 25, M-1 unit 件 -> 箱 (req 5), M-2 review_required -> true, M-NEW choice unit 件 -> 盒
            choiceEntities = [{ ref: ref(55), business_code: 'M-NEW', label: '新料', status: 'active', fields: { unit: '盒' } }];
            reviewResponse = {
              data: {
                ...baseEntity,
                fields: { quantity: 25 },
                materials: {
                  requirements: [
                    { ...baseEntity.materials.requirements[0], unit: '箱', required_quantity: 5 },
                    { ...baseEntity.materials.requirements[1], review_required: true, issues: [{ code: 'quantity_review', message: '批次数量已变，请复核' }] },
                  ],
                },
                write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              },
            };
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
            await sb.turns();
            assert(el.textContent.includes('当前批次数量：25 件'), 'M9: updated batch quantity shown');
            assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1需求量').value, '5', 'M7: unit change aligns M-1 quantity to fresh');
            const mAlert = sb.document.find(n => n.attributes.role === 'alert');
            assert(mAlert && mAlert.textContent.includes('批次数量已由 10 变更为 25，请逐行核对物料需求量后再保存。'), 'M9: explicit batch quantity change warning');
            assert(mAlert && mAlert.textContent.includes('M-1 计量单位已变更为「箱」'), 'M7: existing row unit change conflict');
            assert(mAlert && mAlert.textContent.includes('M-2 在最新资料中已有新改动，已取消移除'), 'M9: remote review_required cancels removal');
            assert(mAlert && mAlert.textContent.includes('M-NEW 计量单位已变更为「盒」'), 'M1/M7: new row unit change conflict caught directly via materialDetail on accept(): ' + (mAlert && mAlert.textContent));
            assert.equal(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '已按新单位核对数量').length, 2, 'MAJOR 1: both M-1 and M-NEW require explicit per-row unit confirmation');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // M10: OperatorCalendarPanel explicit=true -> false concurrent clear + local note/eff edit aligns to explicit=false with conflict
          {
            const opRef = ref(60);
            const now = new Date();
            const curYear = now.getFullYear(), curMonth = now.getMonth() + 1;
            const day1 = curYear + '-' + String(curMonth).padStart(2, '0') + '-01';
            const periods = [{ start: '08:00', end: '17:00', day_offset: 0 }];
            const makeMonth = (explicit, tokCh) => ({
              meta: { snapshot_ref: tok(tokCh) }, warnings: [],
              data: {
                year: curYear, month: curMonth, operator_ref: opRef, previous_month: null, next_month: null,
                stats: { configured: explicit ? 1 : 0, work_days: explicit ? 1 : 0 },
                days: [{
                  date: day1, day: 1, weekday: new Date(curYear, curMonth - 1, 1).getDay() || 7, is_today: false,
                  explicit, calendar_ref: explicit ? ref(61) : null,
                  periods: explicit ? periods : null, day_type: explicit ? 'workday' : null,
                  efficiency: explicit ? 1 : null, allow_normal: explicit ? 'yes' : null, allow_urgent: explicit ? 'yes' : null, remark: explicit ? '' : null,
                  default_periods: periods,
                }],
                write_context: { write_token: tok(tokCh), capabilities: { 'operator.calendar_upsert': true, 'operator.calendar_delete': true }, blocked_reasons: [] },
              },
            });
            let monthResp = makeMonth(true, 'a');
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            sb.ctx.__wbStubs = {
              'resource-api.js': { forNamespace: () => ({ query: async () => monthResp, preview: async () => ({}) }) },
              'ResourceControls.jsx': simpleControlsStub(R),
              'WorkPeriodFields.jsx': () => null,
              'WorkbenchGuards.js': { useDirtyGuard: () => 'oc-g', confirmLeave: async () => true },
              'WorkbenchTerms.js': { personal_calendar: '个人日历', op_type_categories: {}, merge_modes: {} },
            };
            const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'CalendarContract.js', 'OperatorCalendarContract.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'OperatorCalendarPanel.jsx'].map(readSrc), check_combined: false });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { OperatorCalendarPanel } = sb.ctx.__wbRuntime.getModule('OperatorCalendarPanel.jsx');
            const { draftOf } = sb.ctx.__wbRuntime.getModule('OperatorCalendarContract.js');
            const workdayDraft = draftOf({ explicit: true, periods, day_type: 'workday', efficiency: 1, allow_normal: 'yes', allow_urgent: 'yes', remark: '' });
            assert.equal(workdayDraft.explicit, true, 'M10: draftOf includes explicit=true');
            assert.equal(workdayDraft.type, 'work', 'M10: backend day_type workday maps to draft type work');
            assert.equal(draftOf({ explicit: false, default_periods: periods }).explicit, false, 'M10: draftOf includes explicit=false');
            const el = sb.document.body.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(el);
            const cmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {} });
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(OperatorCalendarPanel, {
              entity: { ref: opRef, business_code: 'OP-1' }, command: cmd, onClose() {}, reloadList: async () => {}, Feedback: () => null,
            })));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['data-operator-calendar-date'] === day1));
            await sb.turns();
            // Locally edit note while remote clears explicit (true -> false)
            const noteInput = sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'text');
            sb.change(noteInput, { target: { value: '本地备注' } });
            monthResp = makeMonth(false, 'b');
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新本月'));
            await sb.turns();
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新配置并合并草稿'));
            await sb.turns();
            const ocAlert = sb.document.find(n => n.attributes.role === 'alert');
            assert(ocAlert && ocAlert.textContent.includes('个人单独设置与工作日安排'), 'M10: concurrent clear + note edit reports conflict: ' + (ocAlert && ocAlert.textContent));
            assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'text').value, '', 'M10: note aligned to cleared default state');
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());
          }

          // BM3 + BM4 + BM5: FieldEditor blocked create, FieldVoidEditor deferred clearRejection, MachineDowntimePanel revoked lock, MasterOverviewWorkspace stale export, BatchFiles revoked recovery
          {
            // (a) FieldEditor BM3: when another tab completes task so create is blocked, hide 采用最新任务资料继续编辑 and show blocked message
            const sbFE = createReact18Sandbox({});
            const Rfe = sbFE.ctx.React;
            sbFE.ctx.__wbStubs = {
              'FieldContract.js': { fields: [], blocked: ctx => ctx.capabilities.create ? '' : '该工序已确认完工，不能再新增报工。' },
              'FieldDraftModel.js': { initialize: () => ({ draft: { reason: '', declared_operator: '' }, initialDraft: { reason: '', declared_operator: '' }, suggestions: {} }), previous: () => null },
              'FieldControls.jsx': { Button: simpleControlsStub(Rfe).Button, ErrorBox: () => null, Feedback: () => null },
              'ResourceControls.jsx': { focusFirstInvalid() {} },
              'FieldEditorFields.jsx': ({ first }) => Rfe.createElement('input', { ref: first }),
            };
            const cFE = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'FieldEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of cFE.outputs) vm.runInContext(out.code, sbFE.ctx, { filename: out.path });
            const { FieldEditor } = sbFE.ctx.__wbRuntime.getModule('FieldEditor.jsx');
            const { useWriteBasis } = sbFE.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
            const FieldEditorHost = ({ read, ...props }) => Rfe.createElement(FieldEditor, { ...props, basis: useWriteBasis(props.command.ledger, read) });
            const feEl = sbFE.document.body.appendChild(sbFE.document.createElement('div'));
            const feRoot = sbFE.ctx.ReactDOM.createRoot(feEl);
            const tRef = ref(70), pRef = ref(71);
            const feCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection() {} });
            // 两次渲染各对应一次详情读取（第二次是别的标签页完工后的刷新），写入依据随读取换新。
            const startedTask = { task_ref: tRef, plan_ref: pRef, execution: { execution_state: 'started', reports: [], known_completed_quantity: 5, write_context: { write_token: tok('1'), capabilities: { create: true } } } };
            const completedTask = { task_ref: tRef, plan_ref: pRef, execution: { execution_state: 'complete', reports: [{}], known_completed_quantity: 10, write_context: { write_token: null, capabilities: {} } } };
            sbFE.ctx.ReactDOM.flushSync(() => feRoot.render(Rfe.createElement(FieldEditorHost, {
              read: { data: { task: startedTask } }, task: startedTask,
              record: null, action: 'create', command: feCmd, retained: null, onDraft() {}, onRefresh() {}, onClose() {},
            })));
            sbFE.ctx.ReactDOM.flushSync(() => feRoot.render(Rfe.createElement(FieldEditorHost, {
              read: { data: { task: completedTask } }, task: completedTask,
              record: null, action: 'create', command: feCmd, retained: null, onDraft() {}, onRefresh() {}, onClose() {},
            })));
            assert(!sbFE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新任务资料继续编辑'), 'BM3: hides accept button when create is blocked');
            assert(sbFE.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存报工').attributes['data-reason'].includes('该工序已确认完工'), 'BM3: displays blocked reason');
            sbFE.ctx.ReactDOM.flushSync(() => feRoot.unmount());

            // (b) FieldVoidEditor：重检普通失败不结束上一笔拒绝的反馈；新预检发布即结束它（含 can_confirm=false 的业务结果，照常显示但不能确认）
            const clearVoidCalls = [];
            let voidOutcome = null;
            const sbFV = createReact18Sandbox({});
            const Rfv = sbFV.ctx.React;
            sbFV.ctx.__wbStubs = {
              'FieldContract.js': { hours: String, quantity: String, states: { started: '进行中' } },
              'FieldAPI.js': { previewVoid: async () => voidOutcome() },
              'FieldControls.jsx': { Button: simpleControlsStub(Rfv).Button, ErrorBox: () => null, Feedback: () => null, Issues: () => null, Conflicts: () => null },
              'ResourceControls.jsx': { Field: ({ label, children }) => Rfv.createElement('label', null, label, children) },
              'WorkbenchGuards.js': { confirmLeave: async () => true },
            };
            const cFV = compile({ sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'shared/session/preview-session.js', 'FieldVoidEditor.jsx'].map(readSrc), check_combined: false });
            for (const out of cFV.outputs) vm.runInContext(out.code, sbFV.ctx, { filename: out.path });
            const { FieldVoidEditor } = sbFV.ctx.__wbRuntime.getModule('FieldVoidEditor.jsx');
            const fvEl = sbFV.document.body.appendChild(sbFV.document.createElement('div'));
            const fvRoot = sbFV.ctx.ReactDOM.createRoot(fvEl);
            const rRef = ref(72), rev1 = tok('1');
            sbFV.ctx.ReactDOM.flushSync(() => fvRoot.render(Rfv.createElement(FieldVoidEditor, {
              record: { report_ref: rRef, revision_ref: rev1, report_no: 'R-72', completed_quantity: 0, effective_processing_hours: null },
              command: commandStub({ phase: 'rejected', busy: false, stale: true, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, clearRejection: opts => clearVoidCalls.push(opts), abandon() {}, runRefresh: fn => fn() }),
              retained: null, guardOwner: 'fv-g', onDraft() {}, onRefresh() {}, onClose() {},
            })));
            const fvForm = sbFV.document.find(n => n.tagName === 'FORM');
            // 这条报工只报了数量 0：0 照写带单位，没填的有效工时写“未填写”、不拼“小时”。
            assert(fvForm.find(n => n.tagName === 'P').textContent.startsWith('本次数量 0 件 · 有效工时 未填写。'), fvForm.textContent);
            fvForm.reportValidity = () => true;
            voidOutcome = () => { throw Object.assign(new Error('服务暂不可用'), { status: 500, code: 'internal_error' }); };
            sbFV.ctx.ReactDOM.flushSync(() => sbFV.handlers(fvForm).onSubmit({ preventDefault() {} }));
            await sbFV.turns();
            assert.equal(clearVoidCalls.length, 0, '重检 500 不结束上一笔拒绝的反馈');
            voidOutcome = () => ({ data: { can_confirm: false, state: 'active', downstream_impacts: [], warnings: [], before: { known_completed_quantity: 5 }, after: { known_completed_quantity: 5, remaining_quantity: 5, execution_state: 'started' }, target_report: { report_ref: rRef, original_revision_ref: rev1 }, write_context: { write_token: null } } });
            sbFV.ctx.ReactDOM.flushSync(() => sbFV.handlers(fvForm).onSubmit({ preventDefault() {} }));
            await sbFV.turns();
            assert.equal(JSON.stringify(clearVoidCalls), JSON.stringify([{ includeStale: true }]), 'can_confirm=false 的业务结果也是新发布的预检，发布即结束上一笔拒绝的反馈');
            assert.equal(sbFV.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认撤销这次报工').disabled, true, 'can_confirm=false 的预检照常显示但不能确认');
            sbFV.ctx.ReactDOM.flushSync(() => fvRoot.unmount());

            // (c) MachineDowntimePanel BM4：真实命令会话收到真实拒票（写票已旧 stale_write 409）→ 所发写票登记为拒绝，保存锁住、直接提交 0 条；
            //     读取最新记录并采用后，用新写票提交。停机是直接写，没有预检。
            const sbMD = createReact18Sandbox({});
            const Rmd = sbMD.ctx.React;
            const dtRow = { ref: ref(76), start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 12:00:00', reason_code: 'maintenance', reason_detail: '', status: 'active' };
            let dtToken = tok('w');
            const dtCommands = [];
            sbMD.ctx.__wbStubs = {
              'shared/network/transport.js': { requestKey: p => p + '-' + 'd'.repeat(48) },
              'resource-api.js': { forNamespace: () => ({
                downtimes: async () => ({ data: { entity_ref: ref(75), rows: [dtRow], reasons: { maintenance: '保养' }, write_context: { write_token: dtToken, capabilities: {} } } }),
                command: async (_kind, action, _ref, body) => {
                  dtCommands.push([action, body.write_token]);
                  if (body.write_token === tok('w')) throw Object.assign(new Error('停机记录已变化，请读取最新记录。'), { status: 409, code: 'stale_write', confirmedUncommitted: true });
                  return { ok: true, result: 'committed', receipt_ref: tok('r'), data: {} };
                },
              }) },
              'ResourceControls.jsx': simpleControlsStub(Rmd),
              'WorkbenchGuards.js': { useDirtyGuard: () => 'md-g', confirmLeave: async () => true },
              'WorkbenchFormat.js': { dateTime: String },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const cMD = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'WorkbenchDatePickerModel.js', 'shared/session/command-session.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx'].map(readSrc), check_combined: false });
            for (const out of cMD.outputs) vm.runInContext(out.code, sbMD.ctx, { filename: out.path });
            const { MachineDowntimePanel } = sbMD.ctx.__wbRuntime.getModule('MachineDowntimePanel.jsx');
            const mdEl = sbMD.document.body.appendChild(sbMD.document.createElement('div'));
            const mdRoot = sbMD.ctx.ReactDOM.createRoot(mdEl);
            sbMD.ctx.ReactDOM.flushSync(() => mdRoot.render(Rmd.createElement(MachineDowntimePanel, { entity: { ref: ref(75), business_code: 'M-75' }, onClose() {}, onCommitted() {} })));
            await sbMD.turns();
            const dtButton = label => sbMD.document.find(n => n.tagName === 'BUTTON' && n.textContent === label);
            const submitDt = async () => {
              sbMD.ctx.ReactDOM.flushSync(() => sbMD.handlers(sbMD.document.find(n => n.tagName === 'FORM')).onSubmit({ preventDefault() {} }));
              await sbMD.turns();
            };
            sbMD.click(dtButton('编辑 / 取消'));
            sbMD.click(dtButton('取消这段停机'));
            await submitDt();
            assert.deepEqual(dtCommands, [['downtime_cancel', tok('w')]], 'BM4: 首次撤销带写票 W');
            assert.equal(dtButton('确认取消这段停机').disabled, true, 'BM4: 写票被判过期后保存锁住');
            assert(dtButton('确认取消这段停机').attributes['data-reason'].includes('已变化或已取消'));
            await submitDt();
            assert.equal(dtCommands.length, 1, 'BM4: 锁住时直接提交发出 0 条命令');
            dtToken = tok('x');
            sbMD.click(dtButton('读取最新记录'));
            await sbMD.turns();
            sbMD.click(dtButton('采用最新记录并保留有效草稿'));
            assert.equal(dtButton('确认取消这段停机').disabled, false, 'BM4: 采用新写票后恢复');
            await submitDt();
            assert.deepEqual(dtCommands, [['downtime_cancel', tok('w')], ['downtime_cancel', tok('x')]], 'BM4: 恢复后用新写票 X 提交');
            sbMD.ctx.ReactDOM.flushSync(() => mdRoot.unmount());

            // (d) MasterOverviewWorkspace BM5: snapshot_stale disables export until refreshed
            let listSeq = 0;
            const sbMO = createReact18Sandbox({});
            const Rmo = sbMO.ctx.React;
            sbMO.ctx.__wbStubs = {
              'MasterOverviewContract.js': { scope: v => ({ view: 'issues', domain: 'all', status: 'all', query: '', sort: 'issue_count', direction: 'desc', size: 20, column_filters: {}, ...v }), domains: [], statuses: {}, columns: { issues: [] }, value: String, target() {} },
              'ResourceControls.jsx': { ...simpleControlsStub(Rmo), MetricValue: ({ children }) => children },
              'MasterOverviewTable.jsx': { Table: () => null, Tabs: () => null, Pager: () => null },
              'MasterOverviewAPI.js': {
                list: async scope => ({ meta: { snapshot_ref: tok(String(++listSeq)), as_of: '2026-10-10T08:00:00' }, data: { scope, rows: [], page: { number: 1, size: 20, total: 0, pages: 1 }, overview: { stats: { entities: 0, issues: 0, affected: 0, relations: 0 }, domains: [] }, selected: null, selected_detail: null } }),
                export: async () => { throw Object.assign(new Error('快照过期'), { code: 'snapshot_stale', status: 409 }); },
              },
              'shared/network/transport.js': { saveBlob() {} },
              'WorkbenchPageContext.jsx': { useSnapshot() {} },
              'WorkbenchTerms.js': { data_as_of: String, download_started: String },
              'WorkbenchFormat.js': { dateTime: String },
              'MasterOverviewDetail.jsx': () => null,
            };
            const cMO = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'MasterOverviewWorkspace.jsx'].map(readSrc), check_combined: false });
            for (const out of cMO.outputs) vm.runInContext(out.code, sbMO.ctx, { filename: out.path });
            const { MasterOverviewWorkspace } = sbMO.ctx.__wbRuntime.getModule('MasterOverviewWorkspace.jsx');
            const moEl = sbMO.document.body.appendChild(sbMO.document.createElement('div'));
            const moRoot = sbMO.ctx.ReactDOM.createRoot(moEl);
            sbMO.ctx.ReactDOM.flushSync(() => moRoot.render(Rmo.createElement(MasterOverviewWorkspace, { onNavigate() {}, initialContext: {} })));
            await sbMO.turns();
            sbMO.click(sbMO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出筛选结果'));
            await sbMO.turns();
            const expBtn = sbMO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出筛选结果');
            assert.equal(expBtn.disabled, true, 'BM5: MasterOverviewWorkspace disables export after snapshot_stale');
            assert.equal(expBtn.attributes['data-reason'], '资料数据已更新，请先点「刷新资料」后再导出。');
            sbMO.click(sbMO.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新资料'));
            await sbMO.turns();
            assert.equal(sbMO.document.find(n => n.tagName === 'BUTTON' && n.textContent === '导出筛选结果').disabled, false, 'BM5: refreshing snapshot unlocks export');
            sbMO.ctx.ReactDOM.flushSync(() => moRoot.unmount());

            // m03: MasterOverviewWorkspace refreshInPlace stages clamped detail_page in chosen.pending without blanking detail during list refresh
            {
              const mRef = ref(77), detailPages = [];
              let holdList = null, detailProps = null, focusHandler = null, mSeq = 0;
              const sbM3 = createReact18Sandbox({});
              const Rm3 = sbM3.ctx.React;
              sbM3.ctx.addEventListener = (type, fn) => { if (type === 'focus') focusHandler = fn; };
              sbM3.ctx.window = sbM3.ctx;
              const makeListResp = () => ({
                meta: { snapshot_ref: tok('m' + (++mSeq)), as_of: '2026-10-10T08:00:00' },
                data: {
                  scope: { view: 'issues', domain: 'all', status: 'all', query: '', sort: 'issue_count', direction: 'desc', size: 20, column_filters: {} },
                  rows: [{ domain: 'material', entity_ref: mRef }],
                  page: { number: 1, size: 20, total: 1, pages: 1 },
                  overview: { stats: { entities: 1, issues: 1, affected: 1, relations: 0 }, domains: [{ count: 1, attention: 1, unknown: 0 }] },
                  selected: null,
                  selected_detail: { entity: { domain: 'material', ref: mRef }, rows: [], page: { number: 1, size: 10, total: 1, pages: 1 } },
                },
              });
              sbM3.ctx.__wbStubs = {
                'MasterOverviewContract.js': { scope: v => ({ view: 'issues', domain: 'all', status: 'all', query: '', sort: 'issue_count', direction: 'desc', size: 20, column_filters: {}, ...v }), domains: [['material', '物料']], statuses: {}, columns: { issues: [] }, value: String, target() {} },
                'ResourceControls.jsx': { ...simpleControlsStub(Rm3), MetricValue: ({ children }) => children },
                'MasterOverviewTable.jsx': { Table: () => null, Tabs: () => null, Pager: () => null },
                'MasterOverviewAPI.js': {
                  list: () => holdList || Promise.resolve(makeListResp()),
                  detail: async (_sc, _sel, _sec, pg) => {
                    detailPages.push(pg);
                    return { data: { entity: { domain: 'material', ref: mRef }, rows: [{ label: '规格' }], page: { number: 1, size: 10, total: 2, pages: 1 } } };
                  },
                },
                'shared/network/transport.js': { saveBlob() {} },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'WorkbenchTerms.js': { data_as_of: String, download_started: String },
                'WorkbenchFormat.js': { dateTime: String },
                'MasterOverviewDetail.jsx': props => { detailProps = props; return null; },
              };
              const cM3 = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'MasterOverviewWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of cM3.outputs) vm.runInContext(out.code, sbM3.ctx, { filename: out.path });
              const { MasterOverviewWorkspace: MOW3 } = sbM3.ctx.__wbRuntime.getModule('MasterOverviewWorkspace.jsx');
              const m3El = sbM3.document.body.appendChild(sbM3.document.createElement('div'));
              const m3Root = sbM3.ctx.ReactDOM.createRoot(m3El);
              sbM3.ctx.ReactDOM.flushSync(() => m3Root.render(Rm3.createElement(MOW3, {
                onNavigate() {},
                initialContext: { read_view: { scope: {}, page: 1, selected: { domain: 'material', entity_ref: mRef }, section: 'fields', detail_page: 5 } },
              })));
              await sbM3.turns();
              assert.deepEqual(detailPages, [5]);
              assert.ok(detailProps && detailProps.result, 'm03: initial clamped detail loaded');
              sbM3.ctx.ReactDOM.flushSync(() => focusHandler());
              let resolveHold = null;
              holdList = new Promise(resolve => { resolveHold = resolve; });
              sbM3.click(m3El.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新本页'));
              await sbM3.turns();
              assert.ok(detailProps.result !== null, 'm03: refreshInPlace preserves clamped detail result while list refresh is pending');
              assert.equal(detailPages.length, 1, 'm03: no premature detail request during pending list refresh');
              holdList = null;
              resolveHold(makeListResp());
              await sbM3.turns();
              assert.deepEqual(detailPages, [5, 1], 'm03: settled refreshInPlace requests clamped page 1 from chosen.pending');
              sbM3.ctx.ReactDOM.flushSync(() => m3Root.unmount());
            }

            // (e) BatchFiles BM5 + MAJOR 2：真实 BatchWorkspace 持有批次列表读票，批次文件窗复用它；真实命令会话、发布式预检与持票原语，只换网络层。
            //     桩按服务端当前的列表读票作答：上传只认当前读票，旧读票送进来就 409。
            //     确认导入被明确判过期：预检按票撤下、确认按钮随之撤下，旧票只发出被拒的那一次，已选文件留着并提示「上次预检已失效」；
            //     宿主给列表读票记待续，下一次预检先读到新读票、只上传一次且首发就是新读票——关窗重开后的首次上传与窗内重新预检都是如此。
            let bfKeys = 0, bfPreviews = 0, bfReceipts = 0, bfOutcome = null, bfServer = tok('a');
            const bfSent = [], bfLog = [];
            const bfList = () => ({ meta: { source: 'production', snapshot_ref: bfServer }, warnings: [],
              data: { entities: [], page: { number: 1, size: 20, total: 0, pages: 1 }, create_context: { write_token: tok('n'), capabilities: { 'batch.create': true }, blocked_reasons: [] } } });
            const sbBF = createReact18Sandbox({});
            const Rbf = sbBF.ctx.React;
            sbBF.ctx.__wbStubs = {
              'BatchContract.js': { fields: [], statuses: [], ready: [], priority: [] },
              'BatchAPI.js': {
                listPage: async scope => { bfLog.push(['page', scope.page, scope.snapshot_ref]); return bfList(); },
                list: async scope => { bfLog.push(['list', scope.page, scope.snapshot_ref]); return bfList(); },
                importPreview: async (_file, _mode, _scope, snapshot) => {
                  bfLog.push(['upload', snapshot]);
                  if (snapshot !== bfServer) throw Object.assign(new Error('批次列表已更新，请刷新后重新预检。'), { code: 'snapshot_stale', status: 409, confirmedUncommitted: true });
                  const n = String(++bfPreviews);
                  const validExpiry = new Date(Date.now() + 15 * 60 * 1000).toISOString();
                  return { data: { preview_ref: tok(n), can_confirm: true, count: 1, rows: [], deleted: [], warnings: [], expires_at: validExpiry,
                    write_context: { write_token: tok(n), expires_at: validExpiry, capabilities: { 'batch.import_confirm': true }, blocked_reasons: [] } } };
                },
                command: async (_k, _a, _r, body) => {
                  bfSent.push(body.write_token);
                  const outcome = bfOutcome; bfOutcome = null;
                  if (outcome) throw outcome;
                  return {
                    ok: true, result: 'committed', receipt_ref: tok('r' + (++bfReceipts)), replayed: false, warnings: [],
                    data: { items: [{ entity_ref: ref(1), business_code: 'B-1', result: 'committed' }], count: 1, deleted_count: 0, deleted_refs: [], mode: 'overwrite' },
                  };
                },
              },
              'WorkbenchTerms.js': { download_started: String },
              'ResourceControls.jsx': simpleControlsStub(Rbf),
              'shared/network/transport.js': { saveBlob() {}, requestKey: p => p + '-' + (++bfKeys).toString(16).padStart(48, '0') },
              'BatchControls.jsx': { display: String, rawDateEntry: () => null, rawDateEntries: () => null },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-g', confirmLeave: async () => true },
              'WorkbenchPageContext.jsx': { useSnapshot() {} },
              'WorkbenchFormat.js': { number: String },
              'ResourceForms.jsx': { Feedback: () => null },
              'BatchTable.jsx': () => null, 'BatchDetail.jsx': () => null, 'BatchForms.jsx': { BaseEditor: () => null, Preview: () => null },
              'BatchOperationEditor.jsx': () => null, 'BatchMaterialEditor.jsx': () => null,
            };
            const cBF = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/query.js', 'shared/ui/file-input.js',
              'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchFiles.jsx', 'BatchWorkspace.jsx'].map(readSrc), check_combined: false });
            for (const out of cBF.outputs) vm.runInContext(out.code, sbBF.ctx, { filename: out.path });
            const { BatchWorkspace } = sbBF.ctx.__wbRuntime.getModule('BatchWorkspace.jsx');
            const bfEl = sbBF.document.body.appendChild(sbBF.document.createElement('div'));
            const bfRoot = sbBF.ctx.ReactDOM.createRoot(bfEl);
            sbBF.ctx.ReactDOM.flushSync(() => bfRoot.render(Rbf.createElement(BatchWorkspace, { initialContext: {}, onNav: null })));
            await sbBF.turns();
            const bfButton = text => sbBF.document.find(n => n.tagName === 'BUTTON' && n.textContent === text);
            const bfModal = () => sbBF.document.find(n => n.attributes && n.attributes['data-modal'] === '批量导入批次');
            const openImport = async () => { sbBF.click(bfButton('批量导入')); await sbBF.turns(); assert(bfModal(), 'BM5: 批量导入窗已打开'); };
            const chooseFile = async () => {
              sbBF.change(sbBF.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file'), { target: { files: [{ name: 'b.xlsx', size: 120 }], value: '' } });
              await sbBF.turns();
            };
            const staleImport = () => Object.assign(new Error('批次资料已变化，请重新预检。'), { code: 'stale_write', status: 409, confirmedUncommitted: true });
            assert.deepEqual(bfLog, [['page', 1, undefined]], 'BM5: 宿主读到列表读票 S1');
            // ① 关窗重开：S1 → P1 → 另一页改了批次（S2）→ 确认 409 → 关窗 → 重开、重选文件 → 先读 S2，再只上传一次且首发就是 S2 → 用户确认才送 P2。
            await openImport();
            await chooseFile();
            assert(bfButton('开始预检') && !bfButton('重新预检'), 'BM5: 首次选文件只呈现唯一主预检按钮「开始预检」');
            sbBF.click(bfButton('开始预检'));
            await sbBF.turns();
            bfServer = tok('b');
            bfOutcome = staleImport();
            sbBF.click(bfButton('确认导入'));
            await sbBF.turns();
            assert(!bfButton('确认导入'), 'BM5: 被拒的预检撤下，确认按钮随之撤下');
            assert(bfEl.textContent.includes('上次预检已失效，请重新预检或更换文件'), 'BM5: 已选文件留着并提示上次预检已失效');
            assert(bfButton('重新预检') && bfButton('更换文件'), 'BM5: 可以重新预检或更换文件');
            assert.deepEqual(bfSent, [tok('1')], 'BM5: 旧票只发出被拒的那一次');
            sbBF.click(bfButton('取消'));
            await sbBF.turns();
            assert(!bfModal(), 'BM5: 关掉导入窗');
            await openImport();
            await chooseFile();
            assert(bfButton('开始预检') && !bfButton('重新预检'), 'BM5: 首次选文件只呈现唯一主预检按钮「开始预检」');
            sbBF.click(bfButton('开始预检'));
            await sbBF.turns();
            assert.deepEqual(bfLog, [['page', 1, undefined], ['upload', tok('a')], ['list', 1, undefined], ['upload', tok('b')]],
              'MAJOR 2: 父查询仍是 S1；关窗重开后先读列表取到 S2，再只上传一次且首发就是 S2，累计上传票为 S1、S2');
            assert.deepEqual(bfSent, [tok('1')], 'BM5: 用户还没确认，不发新预检');
            sbBF.click(bfButton('确认导入'));
            await sbBF.turns();
            assert.deepEqual(bfSent, [tok('1'), tok('2')], 'BM5: 用户确认才送 P2');
            assert(bfModal() && bfEl.textContent.includes('批次导入已完成：写入 1 个批次。'), 'BM5: 批次导入回执窗保持打开并展示导入汇总');
            sbBF.click(bfButton('关闭'));
            await sbBF.turns();
            assert(!bfModal(), 'BM5: 点关闭后退出导入回执窗');
            // ② 窗内重新预检：导入成功后宿主重读列表取到 S2；新开一窗 S2 → P3 → 另一页改了批次（S3）→ 确认 409 → 点「重新预检」→ 先读 S3，再只上传一次且首发就是 S3。
            await openImport();
            await chooseFile();
            bfLog.length = 0;
            sbBF.click(bfButton('开始预检'));
            await sbBF.turns();
            assert.deepEqual(bfLog, [['upload', tok('b')]], 'BM5: 导入成功后宿主重读的列表读票直接可用');
            bfServer = tok('c');
            bfOutcome = staleImport();
            sbBF.click(bfButton('确认导入'));
            await sbBF.turns();
            assert.deepEqual(bfSent, [tok('1'), tok('2'), tok('3')], 'BM5: 旧票只发出被拒的那一次');
            bfLog.length = 0;
            sbBF.click(bfButton('重新预检'));
            await sbBF.turns();
            assert.deepEqual(bfLog, [['list', 1, undefined], ['upload', tok('c')]], 'MAJOR 2: 窗内重新预检先读列表取到 S3，再只上传一次且首发就是 S3');
            sbBF.click(bfButton('确认导入'));
            await sbBF.turns();
            assert.deepEqual(bfSent, [tok('1'), tok('2'), tok('3'), tok('4')], 'BM5: 重新预检后实际发出的是新预检');
            sbBF.ctx.ReactDOM.flushSync(() => bfRoot.unmount());
          }

          // v52 R10 Slice 3 contracts: M1 + BM-11①, M2, M8 + BM-7, BM-6, BM-8 + BM-9, BM-10 + BM-11② + AOD-20/21/22, BM-14
          {
            const rProps = node => node[Object.keys(node).find(k => k.startsWith('__reactProps$'))];
            // 1) MAJOR 1 + M1 + BM-11①: BatchMaterialEditor per-row unit_review_required lock, deleted-material 404 isolation, and review_required false->true
            {
              const matDetailCalls = [], submitted = [];
              const offPageMat = ref(81), existingMat = ref(82), deletedMat = ref(83);
              let choicePage = 1, reviewResp = null, detailMode = 'unit_change';
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'BatchAPI.js': {
                  detail: async () => reviewResp,
                  materialChoices: async scope => ({
                    meta: { snapshot_ref: tok('m') },
                    data: {
                      entities: scope.query === 'other'
                        ? [{ ref: deletedMat, business_code: 'M-DEL', label: '待删料', fields: { unit: 'kg' } }]
                        : [{ ref: offPageMat, business_code: 'M-OFF', label: '跨页料', fields: { unit: '件' } }],
                      page: { number: choicePage, size: 20, total: 1 },
                    },
                  }),
                  materialDetail: async refId => {
                    matDetailCalls.push(refId);
                    if (refId === deletedMat && detailMode === 'deleted_404') {
                      throw Object.assign(new Error('物料不存在'), { code: 'entity_not_found', status: 404 });
                    }
                    if (refId === deletedMat && detailMode === 'server_500') {
                      throw Object.assign(new Error('服务暂时不可用'), { code: 'internal_error', status: 500 });
                    }
                    return { data: { ref: refId, status: 'active', fields: { unit: '箱' } } };
                  },
                },
                'BatchContract.js': {},
                'WorkbenchGuards.js': { useDirtyGuard: () => 'm1-g', confirmLeave: async () => true },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
              const baseEntity = {
                ref: ref(80), business_code: 'B-80', fields: { quantity: 10 }, operations: [],
                materials: {
                  requirements: [
                    { row_key: 'rk-82', material_ref: existingMat, business_code: 'M-EX', label: '存量料', unit: 'kg', required_quantity: 10, available_quantity: 0, operation_ref: null, review_required: false, arrivals: [], issues: [] },
                  ],
                },
                write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              };
              const cmd = commandStub({
                phase: 'idle', busy: false, stale: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null,
                clearRejection() {}, reset: () => true, abandon: () => true, runRefresh: fn => fn(),
                submit: async (_k, _a, _r, _wc, body) => { submitted.push(body); },
              });
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MatHost, { source: { meta: {}, data: baseEntity }, command: cmd, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} })));
              await sb.turns();
              // Add M-OFF (unit '件'), then switch choices to add M-DEL (unit 'kg')
              sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: offPageMat } });
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-OFF需求量'), { target: { value: '5' } });
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '搜索物料'), { target: { value: 'other' } });
              await sb.turns();
              sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: deletedMat } });
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-DEL需求量'), { target: { value: '2' } });
              // Remote: M-EX review_required flips false->true; M-OFF unit 件->箱; M-DEL returns 404 entity_not_found
              detailMode = 'deleted_404';
              reviewResp = {
                data: {
                  ...baseEntity,
                  materials: {
                    requirements: [{ ...baseEntity.materials.requirements[0], review_required: true }],
                  },
                  write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
                },
              };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              assert.deepEqual(matDetailCalls, [offPageMat, deletedMat], 'M1: reload() fetches materialDetail for deduplicated unsaved rows without aborting on 404');
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
              await sb.turns();
              const alertTexts = sb.document.findAll(n => n.attributes.role === 'alert').map(n => n.textContent).join(' ');
              assert(alertTexts.includes('M-OFF 计量单位已变更为「箱」'), 'M1: off-page new row unit change caught on accept()');
              assert(alertTexts.includes('M-EX 批次数量变动触发待复核'), 'BM-11①: review_required false->true raises conflict notice');
              assert(alertTexts.includes('该物料基础资料已删除，请点击「移除需求」后再保存。'), 'MAJOR 1: deleted material row shows inline removal alert');
              // Save must be blocked while material_deleted or unit_review_required is active
              const saveBtn = () => sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并保存需求');
              assert.equal(saveBtn().disabled, true, 'MAJOR 1: save disabled while deleted material row exists');
              const formNode = sb.document.find(n => n.tagName === 'FORM');
              sb.ctx.ReactDOM.flushSync(() => rProps(formNode).onSubmit({ preventDefault() {} }));
              await sb.turns();
              assert.equal(submitted.length, 0, 'MAJOR 1: save() intercepts direct submit while blocked');
              // Remove deleted row (M-DEL is index 2); M-OFF unit_review_required still blocks save!
              sb.click(sb.document.findAll(n => n.tagName === 'BUTTON' && n.textContent === '移除需求')[2]);
              assert.equal(saveBtn().disabled, true, 'MAJOR 1: save still disabled while M-OFF unit_review_required is true');
              assert(String(saveBtn().attributes['data-reason']).includes('已按新单位核对数量'));
              // Editing another row (M-EX) must NOT clear M-OFF unit_review_required!
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-EX需求量'), { target: { value: '12' } });
              assert.equal(saveBtn().disabled, true, 'MAJOR 1: editing another row never clears unit_review_required');
              // Editing M-OFF quantity alone must NOT auto-clear unit_review_required!
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-OFF需求量'), { target: { value: '1' } });
              assert.equal(saveBtn().disabled, true, 'MAJOR 1: editing quantity without clicking confirmation button keeps unit_review_required locked');
              // Explicitly click 「已按新单位核对数量」 -> unlocks save!
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已按新单位核对数量'));
              assert.equal(saveBtn().disabled, false, 'MAJOR 1: explicit per-row confirmation unlocks save');
              sb.ctx.ReactDOM.flushSync(() => rProps(formNode).onSubmit({ preventDefault() {} }));
              await sb.turns();
              assert.equal(submitted.length, 1);
              assert.deepEqual(submitted[0].rows.map(r => [r.material_ref, r.unit]), [[existingMat, 'kg'], [offPageMat, '箱']], 'M1: save() submits unit on every row after confirmation');
              // Non-404 error from materialDetail still aborts reload() and surfaces via setError
              sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: deletedMat } });
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
              detailMode = 'server_500';
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'), 'MAJOR 1: non-404 error aborts reload()');
              assert(sb.document.findAll(n => n.attributes.role === 'alert').some(n => n.textContent.includes('服务暂时不可用')), 'MAJOR 1: non-404 error surfaces via setError');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // 2) MAJOR 2 + MAJOR 3 + AOD M2: SystemMaintenanceWorkspace session latch, single inspectHost, split acknowledge exits, backup_create/backup_delete types
            {
              let changedCalls = 0, hostCalls = 0, cmdCalls = 0, failKind = 'timeout', readFail = false, throwOnChanged = false;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              let latestCmd = null;
              sb.ctx.__wbStubs = {
                'SystemMaintenanceAPI.js': {
                  actions: { create: '新增备份', delete: '删除所选备份', restore: '恢复所选备份', config: '保存八项维护配置' },
                  hasChanged: value => value.kind === 'file_operation' && value.operation.state !== 'failed',
                  blocked: () => '',
                  host: async () => { hostCalls++; return { state: 'ready', restart_required: false, operations_available: true, job_ref: null }; },
                  read: async () => {
                    if (readFail) throw Object.assign(new Error('维护记录读取失败'), { code: 'read_failed' });
                    return {
                      meta: { snapshot_ref: tok('s'), as_of: '2026-10-10T09:00:00' },
                      data: {
                        rows: [
                          { key: 'ev-1', record_kind: 'backup_create_event', event_source: 'external_maintenance_journal', type: 'backup_create', status: 'succeeded', time: '2026-10-10T09:00:00', summary: '已新增手动备份', body: '' },
                          { key: 'ev-2', record_kind: 'backup_delete_event', event_source: 'external_maintenance_journal', type: 'backup_delete', status: 'succeeded', time: '2026-10-10T09:01:00', summary: '已删除备份', body: '' },
                        ],
                        sources: [], page: { number: 1, size: 10, total: 2, pages: 1 }, capabilities: { blocked_reason: '' }, create_context: { write_token: tok('w') },
                      },
                    };
                  },
                  lookupJob: async jobRef => {
                    if (readFail) throw Object.assign(new Error('查询维护结果失败'), { code: 'read_failed' });
                    return { kind: 'file_operation', operation: { job_ref: jobRef, action: 'create', state: 'succeeded', terminal: true, code: 'ok', message: '完成', updated_at: '2026-10-10T09:00:00', audit_persisted: true, history: [] } };
                  },
                  command: async () => {
                    cmdCalls++;
                    if (failKind === 'timeout') throw Object.assign(new Error('响应超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
                    if (failKind === 'rejected') throw Object.assign(new Error('校验失败'), { code: 'invalid_input', status: 422, confirmedUncommitted: true });
                    return { kind: 'file_operation', operation: { job_ref: '1'.repeat(32), state: 'succeeded', code: 'ok', message: '完成', updated_at: '2026-10-10T09:00:00', audit_persisted: true, history: [] } };
                  },
                },
                'SystemRestoreStatus.js': { labels: { succeeded: '已完成' }, hostLabels: { ready: '就绪' } },
                'SystemRestorePanel.jsx': () => null,
                'SystemMaintenanceConfig.jsx': () => null,
                'shared/ui/icons.jsx': { SMIcon: () => null },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: simpleControlsStub(R).ErrorBox, errorText: e => e.message },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-g', confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String, number: String },
                'WorkbenchTerms.js': { data_as_of: String },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { SystemMaintenanceWorkspace } = sb.ctx.__wbRuntime.getModule('SystemMaintenanceWorkspace.jsx');
              const SMC = sb.ctx.__wbRuntime.getModule('SystemMaintenanceControls.jsx');
              const origOutcome = SMC.default.Outcome;
              SMC.default.Outcome = props => { latestCmd = props.command; return origOutcome(props); };
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              let root18 = sb.ctx.ReactDOM.createRoot(el);
              let rev = 0;
              const defaultCtx = { backups: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null }, logs: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null } };
              const renderSM = () => sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemMaintenanceWorkspace, {
                tab: 'backups', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {},
                revision: rev, onChanged() { changedCalls++; rev++; if (throwOnChanged) throw new Error('ui callback failure'); }, onReadSuspendedChange() {},
                recordContexts: defaultCtx, onRecordContext() {}, children: null,
              })));
              renderSM();
              await sb.turns();
              // MAJOR 3: backup_create & backup_delete types rendered in table & type filter
              assert(el.textContent.includes('新增备份') && el.textContent.includes('删除备份'), 'MAJOR 3: backup_create and backup_delete rendered with labels');
              const typeSelect = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '记录类型');
              assert(typeSelect && typeSelect.textContent.includes('新增备份') && typeSelect.textContent.includes('删除备份'), 'MAJOR 3: type filter includes backup_create and backup_delete');
              // (a) Confirmed uncommitted error must NOT latch unconfirmedFile
              failKind = 'rejected';
              await latestCmd.execute('create', tok('w'), {});
              renderSM();
              await sb.turns();
              assert.equal(latestCmd.unconfirmedFile, null, 'M2: confirmedUncommitted error does not latch unconfirmedFile');
              assert.equal(latestCmd.locked, false);
              // (b) UI callback error after A.command succeeds must NOT latch unconfirmedFile (AOD M2·D/K/N)
              failKind = 'ok'; throwOnChanged = true;
              let callbackErr = null;
              try { await latestCmd.execute('create', tok('w'), {}); } catch (e) { callbackErr = e; }
              throwOnChanged = false;
              assert(callbackErr && callbackErr.message === 'ui callback failure');
              renderSM();
              await sb.turns();
              assert.equal(latestCmd.unconfirmedFile, null, 'AOD M2: post-command UI callback error does not falsely set unconfirmedFile');
              // (c) Timeout latches unconfirmedFile, single inspectHost (no double GET /restore-host), Outcome hides 确认结果, failed record read keeps 已核对维护记录 disabled
              failKind = 'timeout'; readFail = true;
              const changedBefore = changedCalls, hostBefore = hostCalls;
              await latestCmd.execute('create', tok('w'), {});
              renderSM();
              await sb.turns();
              assert.ok(latestCmd.unconfirmedFile && latestCmd.unconfirmedFile.summary === '新增备份', 'MAJOR 2: timeout latches unconfirmedFile');
              assert.equal(latestCmd.locked, true, 'MAJOR 2: workspace stays locked until verified');
              assert.equal(changedCalls, changedBefore + 1, 'MAJOR 2: timeout triggers onChanged()');
              assert.equal(hostCalls, hostBefore + 1, 'AOD M2·G/N: timeout triggers inspectHost() exactly once via [revision] effect');
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认结果'), 'MAJOR 2: Outcome hides 确认结果 while unconfirmedFile is active');
              await latestCmd.acknowledgeOutcome();
              assert.ok(latestCmd.unconfirmedFile, 'MAJOR 2: acknowledgeOutcome never clears unconfirmedFile');
              const cmdsBeforeBlocked = cmdCalls;
              await latestCmd.execute('create', tok('w'), {});
              assert.equal(cmdCalls, cmdsBeforeBlocked, 'MAJOR 2: second execute is blocked while unconfirmedFile is active');
              const disabledAckBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已核对维护记录');
              assert.ok(disabledAckBtn && disabledAckBtn.disabled === true, 'MAJOR 2: 已核对维护记录 stays disabled when lookupJob failed');
              assert.equal(disabledAckBtn.attributes['data-reason'], '请先按维护编号查询到明确结果后再确认。');
              // (d) Sidebar switch (unmount & remount with reset revision=0) MUST preserve unconfirmedFile latch!
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
              rev = 0;
              root18 = sb.ctx.ReactDOM.createRoot(el);
              renderSM();
              await sb.turns();
              assert.ok(latestCmd.unconfirmedFile && latestCmd.locked === true, 'MAJOR 2: unconfirmedFile latch persists across component unmount/remount');
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已核对维护记录').disabled, true, 'MAJOR 2: remains disabled on remount while lookup fails');
              // (e) Once lookupJob succeeds, 已核对维护记录 unlocks and clears unconfirmedFile!
              readFail = false;
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '再次核对结果'));
              await sb.turns();
              const enabledAckBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已核对维护记录');
              assert.ok(enabledAckBtn && enabledAckBtn.disabled === false, 'MAJOR 2: successful lookupJob enables 已核对维护记录');
              sb.click(enabledAckBtn);
              await sb.turns();
              renderSM();
              assert.equal(latestCmd.unconfirmedFile, null, 'MAJOR 2: acknowledgeUnconfirmedFile clears unconfirmedFile');
              assert.equal(latestCmd.locked, false, 'MAJOR 2: unlocks maintenance operations after verified record read');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // 3) M8 + BM-7 + AOD BM-7·D: DashboardHandling keeps outOfScope across second reload timeout, and real DashboardSession timeout replay stays unblocked
            {
              const listQueries = [];
              let listOutcome = 'out_of_scope', cmdCalls = 0, cmdOutcome = 'timeout';
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              const itemRef = ref(84);
              const initItem = {
                item_ref: itemRef, subject: '超期风险',
                handling: { status: 'new', owner: '张三', deadline: '2026-10-20', action: '跟进', remark: '说明', completed_at: '', completion_evidence: '', evidence_reference_text: '' },
                allowed_transitions: ['new', 'following'], risk: {},
                transition_rules: { reopen: null, transitions: { new: { backward: false, required_fields: [] }, following: { backward: false, required_fields: ['owner', 'deadline', 'action'] } } },
                write_context: { write_token: tok('o'), capabilities: { transition: true } },
              };
              sb.ctx.__wbStubs = {
                'DashboardContract.js': {
                  fields: ['owner', 'deadline', 'action', 'remark', 'completed_at', 'completion_evidence', 'evidence_reference_text', 'evidence_ref'],
                  statuses: { new: '待分析', following: '跟进中', closed: '已关闭' },
                  labels: { status: '处置状态', owner: '责任人', deadline: '责任期限', action: '处置行动', remark: '原因说明', completed_at: '完成时间', completion_evidence: '具体完成结果', evidence_reference_text: '凭据说明', evidence_ref: '已核验附件编号' },
                  scope: v => ({ category: 'all', status: 'all', query: '', sort: 'subject', direction: 'asc', page: 1, size: 20, source: 'production', ...v }),
                  check() {},
                  list: async (q, _sig, checkRef) => {
                    listQueries.push({ ...q });
                    if (listOutcome === 'timeout') throw Object.assign(new Error('值班台读取超时'), { code: 'timeout', status: null });
                    return { meta: { snapshot_ref: tok('s') }, data: { items: [], checked_item: { item_ref: checkRef, in_scope: false } } };
                  },
                  detail: async () => { throw new Error('must not read detail when out of scope'); },
                  command: async () => {
                    cmdCalls++;
                    if (cmdOutcome === 'timeout') throw Object.assign(new Error('提交超时'), { code: 'timeout', status: null, confirmedUncommitted: false });
                    return { result: 'committed', receipt_ref: tok('r'), data: { item_ref: itemRef, history_ref: tok('h'), handling: { status: 'new', owner: '张三', deadline: '2026-10-20', action: '跟进', remark: '说明' } } };
                  },
                },
                'DashboardPanels.jsx': { Facts: () => null, Risk: () => null, Status: () => null },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'dh-8', confirmLeave: async () => true },
                'WorkbenchTerms.js': { outcomes: { done: String } },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'shared/network/transport.js': { requestKey: p => p + '-' + '1'.repeat(48) },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js', 'DashboardSession.js', 'DashboardHandling.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const DashboardSession = sb.ctx.__wbRuntime.getModule('DashboardSession.js').default;
              const { DashboardHandling } = sb.ctx.__wbRuntime.getModule('DashboardHandling.jsx');
              const { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const initRead = { data: { item: initItem } };
              function Harness() {
                const command = DashboardSession.useCommand();
                return R.createElement(DashboardHandling, {
                  basis: useWriteBasis(command.ledger, initRead), scope: { category: 'delivery', status: 'all', query: '', sort: 'subject', direction: 'asc', page: 2, size: 20, source: 'production' },
                  command, onClose() {}, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true },
                });
              }
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Harness)));
              // (a) First reload -> out_of_scope locks submit
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
              await sb.turns();
              assert.equal(listQueries.length, 1);
              assert.equal(listQueries[0].page, 1, 'M8: reloadItem forces page: 1');
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '提交处置').disabled, true, 'BM-7: outOfScope disables submit button');
              // (b) Second reload times out -> outOfScope MUST stay true (does NOT reopen stale ticket!)
              listOutcome = 'timeout';
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新条目'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '提交处置').disabled, true, 'BM-7: second reload timeout preserves outOfScope lock');
              sb.ctx.ReactDOM.flushSync(() => rProps(sb.document.find(n => n.tagName === 'FORM')).onSubmit({ preventDefault() {} }));
              await sb.turns();
              assert.equal(cmdCalls, 0, 'BM-7: submit() remains blocked after failed second reload');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());

              // (c) Real submit timeout -> command.unconfirmed replay works cleanly even if subsequent check finds item out of scope
              const el2 = sb.document.body.appendChild(sb.document.createElement('div'));
              const root2 = sb.ctx.ReactDOM.createRoot(el2);
              sb.ctx.ReactDOM.flushSync(() => root2.render(R.createElement(Harness)));
              cmdOutcome = 'timeout';
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '提交处置'));
              await sb.turns();
              assert.equal(cmdCalls, 1, 'BM-7: initial submit timed out and entered unconfirmed');
              assert.ok(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果'), 'BM-7: real timeout offers replay');
              cmdOutcome = 'ok';
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重试核对上次结果'));
              await sb.turns();
              assert.equal(cmdCalls, 2, 'BM-7: real unconfirmed replay succeeds');
              sb.ctx.ReactDOM.flushSync(() => root2.unmount());
            }

            // 4) BM-6: PreflightBatchPicker read.error does NOT misclassify selected batches as non-current-page or wipe them via clearHidden
            {
              const changes = [];
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'PreflightControls.jsx': simpleControlsStub(R),
                'WorkbenchTerms.js': { due_date: String },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'ResourceControls.jsx': { default: { Search: 'input' }, EmptyState: () => null, Pager: () => null },
                'BatchContract.js': { ready: [], label: String, readyLabel: String, selection: () => [] },
                'BatchAPI.js': { list: async () => { throw new Error('网络中断'); }, selection: async () => ({}) },
                'PreflightAPI.js': { preferences: async () => ({ data: { input: null, chassis_batch_refs: [] } }) },
              };
              const compiled = compile({ sources: ['shared/session/query.js', 'PreflightBatchPicker.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { PreflightBatchPicker } = sb.ctx.__wbRuntime.getModule('PreflightBatchPicker.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(PreflightBatchPicker, {
                selected: [ref(85), ref(86)], onChange: next => changes.push(next), disabled: false,
                startDate: '2026-10-12', knownCodes: new Map(), onRememberCodes() {}, chassisRefs: [],
              })));
              await sb.turns();
              assert(!el.textContent.includes('含非当前页'), 'BM-6: read.error must NOT mislabel selected batches as non-current-page');
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '清除非当前页已选'), 'BM-6: clearHidden not offered when shownData is null');
              const viewSelectedBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '查看已选批次（2 批）');
              assert.ok(viewSelectedBtn, 'BM-6: read.error still offers 查看已选批次 for per-item management');
              sb.click(viewSelectedBtn);
              const cancelOne = sb.document.find(n => n.tagName === 'BUTTON' && String(n.attributes['aria-label'] || '').startsWith('取消选择 '));
              assert.ok(cancelOne && !cancelOne.disabled);
              sb.click(cancelOne);
              assert.equal(changes.length, 1);
              assert.equal(changes[0].batch_refs.length, 1, 'BM-6: per-item cancel removes only the chosen batch');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // 5) BM-8 + BM-9: downtime_cancelled persists across clearRejection(); MachineDowntimePanel merges start_time+end_time atomically
            {
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              let nextError = null;
              sb.ctx.__wbStubs = {
                'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} },
                'shared/network/transport.js': { requestKey: p => p + '-' + '1'.repeat(48) },
              };
              const cCS = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/command-session.js'].map(readSrc), check_combined: false });
              for (const out of cCS.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { useCommand } = sb.ctx.__wbRuntime.getModule('shared/session/command-session.js');
              const { failure } = sb.ctx.__wbRuntime.getModule('shared/contract/kit.js');
              let cmdRef = null;
              function Probe() {
                cmdRef = useCommand({ command: async () => { throw nextError; } });
                return null;
              }
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(Probe)));
              // (a) downtime_cancelled is stale and survives clearRejection(), only cleared by reset() / includeStale
              nextError = failure('已取消', { code: 'downtime_cancelled', confirmedUncommitted: true });
              await sb.ctx.ReactDOM.flushSync(() => { cmdRef.submit('machine', 'downtime_update', ref(87), { write_token: tok('w') }, {}); });
              await sb.turns();
              assert.equal(cmdRef.stale, true, 'BM-8: downtime_cancelled marks command.stale');
              assert.equal(cmdRef.clearRejection(), false, 'BM-8: plain clearRejection() preserves downtime_cancelled');
              assert.equal(cmdRef.error && cmdRef.error.code, 'downtime_cancelled');
              assert.equal(cmdRef.clearRejection({ includeStale: true }), true, 'BM-8: includeStale clears downtime_cancelled');
              // (b) constraint_conflict is still cleared by plain clearRejection()
              nextError = failure('时间重叠', { code: 'constraint_conflict', confirmedUncommitted: true });
              await sb.ctx.ReactDOM.flushSync(() => { cmdRef.submit('machine', 'downtime_update', ref(87), { write_token: tok('w') }, {}); });
              await sb.turns();
              assert.equal(cmdRef.stale, false);
              assert.equal(cmdRef.clearRejection(), true, 'BM-8: constraint_conflict still cleared by plain clearRejection()');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());

              // BM-9: MachineDowntimePanel atomic start_time+end_time merge
              const rowRef = ref(88);
              let dtRows = [{ ref: rowRef, start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 10:00:00', reason_code: 'maintenance', reason_detail: '', status: 'active' }];
              const sbMD = createReact18Sandbox({});
              const Rmd = sbMD.ctx.React;
              const mergeDtCmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {} });
              sbMD.ctx.__wbStubs = {
                'shared/session/command-session.js': { useCommand: () => mergeDtCmd },
                'resource-api.js': { forNamespace: () => ({ downtimes: async () => ({ data: { rows: dtRows, reasons: { maintenance: '保养' }, write_context: { write_token: tok('w'), capabilities: { 'machine.downtime_update': true }, blocked_reasons: [] } } }) }) },
                'ResourceControls.jsx': simpleControlsStub(Rmd),
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'md-9', confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String },
                'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} },
              };
              const cMD = compile({ sources: ['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'resource-contract.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx'].map(readSrc), check_combined: false });
              for (const out of cMD.outputs) vm.runInContext(out.code, sbMD.ctx, { filename: out.path });
              const { MachineDowntimePanel } = sbMD.ctx.__wbRuntime.getModule('MachineDowntimePanel.jsx');
              const mdEl = sbMD.document.body.appendChild(sbMD.document.createElement('div'));
              const mdRoot = sbMD.ctx.ReactDOM.createRoot(mdEl);
              sbMD.ctx.ReactDOM.flushSync(() => mdRoot.render(Rmd.createElement(MachineDowntimePanel, { entity: { ref: ref(89), business_code: 'M-89' }, onClose() {}, onCommitted() {} })));
              await sbMD.turns();
              sbMD.click(sbMD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '编辑 / 取消'));
              // Local changes start_time to 09:30, remote changes end_time to 09:00 -> atomic 停机时段 conflict, BOTH aligned to remote (08:00..09:00)!
              const dtInputs = sbMD.document.findAll(n => n.tagName === 'INPUT' && n.attributes['data-picker-type'] === 'factory-local');
              sbMD.change(dtInputs[0], { target: { value: '2026-10-12T09:30:00' } });
              dtRows = [{ ref: rowRef, start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 09:00:00', reason_code: 'maintenance', reason_detail: '', status: 'active' }];
              sbMD.click(sbMD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录'));
              await sbMD.turns();
              sbMD.click(sbMD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新记录并保留有效草稿'));
              await sbMD.turns();
              const mdAlert = sbMD.document.find(n => n.attributes.role === 'alert');
              assert(mdAlert && mdAlert.textContent.includes('停机时段'), 'BM-9: atomic 停机时段 conflict reported');
              const afterInputs = sbMD.document.findAll(n => n.tagName === 'INPUT' && n.attributes['data-picker-type'] === 'factory-local');
              assert.equal(afterInputs[0].value, '2026-10-12T08:00:00', 'BM-9: start_time aligned to fresh');
              assert.equal(afterInputs[1].value, '2026-10-12T09:00:00', 'BM-9: end_time aligned to fresh (no inverted 09:30..09:00)');
              sbMD.ctx.ReactDOM.flushSync(() => mdRoot.unmount());

              // BM-8/9 monotonic read generation: slow initial query resolving AFTER reload()+acceptReview() must NOT clear override or revive cancelled row
              let resolveInitial = null, callNo = 0;
              const sbGen = createReact18Sandbox({});
              const Rgen = sbGen.ctx.React;
              const genDtCmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {} });
              sbGen.ctx.__wbStubs = {
                'shared/session/command-session.js': { useCommand: () => genDtCmd },
                'resource-api.js': {
                  forNamespace: () => ({
                    downtimes: () => {
                      callNo++;
                      if (callNo === 1) return new Promise(resolve => { resolveInitial = resolve; });
                      return Promise.resolve({
                        data: {
                          rows: [{ ref: rowRef, start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 10:00:00', reason_code: 'maintenance', reason_detail: '', status: 'cancelled' }],
                          reasons: { maintenance: '保养' },
                          write_context: { write_token: tok('2'), capabilities: { 'machine.downtime_update': true }, blocked_reasons: [] },
                        },
                      });
                    },
                  }),
                },
                'ResourceControls.jsx': simpleControlsStub(Rgen),
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'md-gen', confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String },
                'WorkbenchTerms.js': { op_type_categories: {}, merge_modes: {} },
              };
              const cGen = compile({ sources: ['shared/contract/kit.js', 'WorkbenchDatePickerModel.js', 'resource-contract.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'MachineDowntimePanel.jsx'].map(readSrc), check_combined: false });
              for (const out of cGen.outputs) vm.runInContext(out.code, sbGen.ctx, { filename: out.path });
              const { MachineDowntimePanel: GenPanel } = sbGen.ctx.__wbRuntime.getModule('MachineDowntimePanel.jsx');
              const gEl = sbGen.document.body.appendChild(sbGen.document.createElement('div'));
              const gRoot = sbGen.ctx.ReactDOM.createRoot(gEl);
              sbGen.ctx.ReactDOM.flushSync(() => gRoot.render(Rgen.createElement(GenPanel, { entity: { ref: ref(89), business_code: 'M-89' }, onClose() {}, onCommitted() {} })));
              await sbGen.turns();
              sbGen.click(sbGen.document.find(n => n.tagName === 'BUTTON' && n.textContent === '读取最新记录'));
              await sbGen.turns();
              sbGen.click(sbGen.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新记录并保留有效草稿'));
              await sbGen.turns();
              assert.equal(sbGen.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已取消').disabled, true);
              // Now late initial response with stale active status arrives
              resolveInitial({
                data: {
                  rows: [{ ref: rowRef, start_time: '2026-10-12 08:00:00', end_time: '2026-10-12 10:00:00', reason_code: 'maintenance', reason_detail: '', status: 'active' }],
                  reasons: { maintenance: '保养' },
                  write_context: { write_token: tok('1'), capabilities: { 'machine.downtime_update': true }, blocked_reasons: [] },
                },
              });
              await sbGen.turns();
              assert(!sbGen.document.find(n => n.tagName === 'BUTTON' && n.textContent === '编辑 / 取消'), 'BM-8/9: late initial read must not clear adopted override or revive cancelled row');
              assert.equal(sbGen.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已取消').disabled, true);
              sbGen.ctx.ReactDOM.flushSync(() => gRoot.unmount());
            }

            // 6) BM-10 + BM-11② + AOD-21 + AOD-22: ProcessSourceEditor merged supplier alignment, ProcessHoursEditor unmerged group conflict, ProcessStageEditor advancedDetail & single reconcile
            {
              // (a) AOD-21 + R3 ProcessContract/ProcessStageEditor: advancedDetail, stages copy, row sequence 1..JS_SAFE_INT_MAX, UTC instant confirmation
              const sbStage = createReact18Sandbox({
                'RunGenerationContract.js': { objectiveLabel: String }, 'ResourceControls.jsx': {}, 'ResourceTables.jsx': {}, 'WorkbenchReferences.jsx': {},
              });
              const cStage = compile({ sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'resource-contract.js', 'shared/session/subject-lifecycle.js', 'ProcessContract.js', 'ProcessStageEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cStage.outputs) vm.runInContext(out.code, sbStage.ctx, { filename: out.path });
              const PC = sbStage.ctx.__wbRuntime.getModule('ProcessContract.js');
              assert.deepEqual(Array.from(PC.stages.find(r => r[0] === 'route')), ['route', '待完善路线', 'route']);
              assert.deepEqual(JSON.parse(JSON.stringify(PC.previewBody('rows', '', [{ seq: ' 009007199254740991 ', op_type_name: '车削' }], tok('s')))),
                { mode: 'rows', rows: [{ seq: 9007199254740991, op_type_name: '车削' }], snapshot_ref: tok('s') });
              for (const badSeq of ['', '0', '-1', '9007199254740992', '10000000000000000']) {
                assert.throws(() => PC.previewBody('rows', '', [{ seq: badSeq, op_type_name: '车削' }]),
                  err => err.message === '请核对逐行输入。' && err.fields.length === 1
                    && err.fields[0].path === 'rows.0.seq'
                    && err.fields[0].message === '第 1 行工序号必须是正整数，而且不能超出可用范围。');
              }
              const PSE = sbStage.ctx.__wbRuntime.getModule('ProcessStageEditor.jsx');
              const confEl = sbStage.document.body.appendChild(sbStage.document.createElement('div'));
              const confRoot = sbStage.ctx.ReactDOM.createRoot(confEl);
              sbStage.ctx.ReactDOM.flushSync(() => confRoot.render(sbStage.ctx.React.createElement(PSE.Confirmation, { record: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' } })));
              assert.equal(confEl.textContent, '已齐 · 齐全时间 2026-09-09 16:00:00');
              sbStage.ctx.ReactDOM.flushSync(() => confRoot.unmount());
              assert.equal(PSE.advancedDetail({ meta: { snapshot_ref: tok('1') }, data: {} }, { meta: { snapshot_ref: tok('1') }, data: {} }), false, 'AOD-21: identical snapshot_ref with null write_context is NOT advanced');
              assert.equal(PSE.advancedDetail({ meta: { snapshot_ref: tok('1') }, data: { write_context: { write_token: tok('a') } } }, { meta: { snapshot_ref: tok('1') }, data: { write_context: { write_token: tok('b') } } }), true, 'AOD-21: changed write_token IS advanced');

              // (b) BM-10: ProcessSourceEditor aligns mixed merged-group member tuple (op_type + supplier) back to fresh[row.ref] (never stitching unqualified T2/S1)
              const op10 = ref(91), op20 = ref(92), g90 = ref(93), t90 = ref(94), t91 = ref(101), s1 = ref(95), s2 = ref(96);
              const makeMergedSrc = (snap, op20Grouped) => ({
                meta: { source: 'production', snapshot_ref: snap },
                data: {
                  ref: ref(90),
                  operations: [
                    { ref: op10, sequence: 10, label: '热处理1', status: 'active', source: 'external', op_type_ref: t90, op_type_label: '热处理', op_type_category: 'external', supplier_ref: s1, supplier_label: 'S1', external_group_ref: op20Grouped ? g90 : null, confirmation: { source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [], pending: null },
                    { ref: op20, sequence: 20, label: '热处理2', status: 'active', source: 'external', op_type_ref: t90, op_type_label: '热处理', op_type_category: 'external', supplier_ref: s1, supplier_label: 'S1', external_group_ref: op20Grouped ? g90 : null, confirmation: { source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [], pending: null },
                  ],
                  external_groups: op20Grouped ? [{ ref: g90, start_sequence: 10, end_sequence: 20, merge_mode: 'merged', total_days: 5, supplier_ref: s1, supplier_label: 'S1', remark: '', issues: [] }] : [],
                  supplier_candidates: { [t90]: [s1], [t91]: [s2] },
                  workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null }, stage: 'source', ready: false },
                  write_context: { write_token: snap, capabilities: { 'process.source_confirm': true }, blocked_reasons: [] },
                },
              });
              const sbS = createReact18Sandbox({});
              const Rs = sbS.ctx.React;
              sbS.ctx.ReactDOM.createPortal = x => x;
              sbS.ctx.__wbStubs = {
                'ProcessContract.js': { groupIndex: rows => new Map(rows.map(r => [r.ref, r])), groupCycle: () => '', sourceLabel: s => s, workflowStateLabel: String, stageLabel: String, valueText: String },
                'ProcessAPI.js': {},
                'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [] } }) }) },
                'shared/session/query.js': {
                  useQuery: (_fn, deps, opts) => {
                    if (opts && opts.enabled !== undefined) return { result: null, loading: false, error: null };
                    const kind = deps && deps[0];
                    if (kind === 'op_type') {
                      return { result: { data: { entities: [{ ref: t91, business_code: 'T2', label: '电镀T2', status: 'active', fields: { category: 'external' }, relationships: {} }], page: { number: 1, size: 50, total: 1 } }, warnings: [] }, loading: false, error: null };
                    }
                    return { result: { data: { entities: [{ ref: s2, business_code: 'S2', label: '供应商S2', status: 'active', relationships: { op_type_refs: [t91], op_types: [{ label: '电镀T2' }] } }], page: { number: 1, size: 50, total: 1 } }, warnings: [] }, loading: false, error: null };
                  },
                },
                'ResourceControls.jsx': simpleControlsStub(Rs),
                'ResourceTables.jsx': { Pager: () => null },
                'WorkbenchGuards.js': { confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String, instant: String },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: { merged: '合并' } },
                'ProcessOpTypeCreate.jsx': () => null,
              };
              const cS = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cS.outputs) vm.runInContext(out.code, sbS.ctx, { filename: out.path });
              const { ProcessSourceEditor } = sbS.ctx.__wbRuntime.getModule('ProcessSourceEditor.jsx');
              const { useWriteBasis: useSrcBasis } = sbS.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const sEl = sbS.document.body.appendChild(sbS.document.createElement('div'));
              const sRoot = sbS.ctx.ReactDOM.createRoot(sEl);
              const sCmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, abandon() {}, runRefresh: fn => fn(), clearRejection() {} });
              // 宿主（ProcessDetail）持有零件详情读取，刷新成功即向它发布。
              const srcInit = makeMergedSrc(tok('1'), false), srcFresh = makeMergedSrc(tok('2'), true);
              let srcBasis = null;
              const SrcHost = props => { srcBasis = useSrcBasis(props.command.ledger, srcInit); return Rs.createElement(ProcessSourceEditor, { ...props, basis: srcBasis }); };
              sbS.ctx.ReactDOM.flushSync(() => sRoot.render(Rs.createElement(SrcHost, {
                command: sCmd, guardOwner: 'sg2', disabled: false, subjectRetired: false,
                onDirty() {}, onOverlay() {}, onResourceCommitted() {}, onReloadPart: async () => ({ fresh: srcFresh, commit: () => { srcBasis.publish(srcFresh); return true; } }), reloadingPart: false,
              })));
              // Locally change op20 op_type T1 -> T2 AND supplier S1 -> S2 while remote merges op10+op20 into merged group with (T1, S1)!
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 20 工种'));
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '采用 电镀T2'));
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 20 供应商'));
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '采用 供应商S2'));
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sbS.turns();
              sbS.click(sbS.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
              await sbS.turns();
              const srcAlert = sbS.document.find(n => n.attributes.role === 'alert');
              assert(srcAlert && srcAlert.textContent.includes('外协段 10 至 20 供应商'), 'BM-10: mixed merged-group suppliers aligned & reported: ' + (srcAlert && srcAlert.textContent));
              assert(!sEl.textContent.includes('供应商S2'), 'BM-10: op20 reverted to merged group supplier S1');
              assert(!sEl.textContent.includes('电镀T2'), 'BM-10: op20 op_type also reverted to fresh T1 (never stitched unqualified T2/S1)');
              sbS.ctx.ReactDOM.flushSync(() => sRoot.unmount());

              // (c) BM-11②: ProcessHoursEditor reports conflict when locally edited merged group is unmerged remotely
              const hOp10 = ref(97), hOp20 = ref(98), hg = ref(99);
              const makeHrsPart = (snap, merged) => ({
                meta: { source: 'production', snapshot_ref: snap },
                data: {
                  ref: ref(100),
                  operations: [
                    { ref: hOp10, sequence: 10, label: '外协1', status: 'active', source: 'external', op_type_ref: t90, op_type_label: '热处理', supplier_ref: s1, supplier_label: 'S1', setup_hours: null, unit_hours: null, external_days: merged ? null : 2, external_group_ref: merged ? hg : null, external_days_source: merged ? 'group' : 'operation', confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                    { ref: hOp20, sequence: 20, label: '外协2', status: 'active', source: 'external', op_type_ref: t90, op_type_label: '热处理', supplier_ref: s1, supplier_label: 'S1', setup_hours: null, unit_hours: null, external_days: merged ? null : 3, external_group_ref: merged ? hg : null, external_days_source: merged ? 'group' : 'operation', confirmation: { source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null } }, issues: [] },
                  ],
                  external_groups: merged ? [{ ref: hg, start_sequence: 10, end_sequence: 20, merge_mode: 'merged', total_days: 5, supplier_ref: s1, supplier_label: 'S1', remark: '', issues: [] }] : [],
                  workflow: { route: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, source: { state: 'confirmed', confirmed_at: '2026-09-09T08:00:00.000000Z' }, hours: { state: 'unconfirmed', confirmed_at: null }, stage: 'hours', ready: false },
                  write_context: { write_token: snap, capabilities: { 'process.hours_confirm': true }, blocked_reasons: [] },
                },
              });
              const sbH = createReact18Sandbox({});
              const Rh = sbH.ctx.React;
              sbH.ctx.__wbStubs = {
                'ProcessContract.js': { groupIndex: rows => new Map(rows.map(r => [r.ref, r])), groupCycle: (row, groups) => row.external_days_source === 'group' ? '整段 ' + groups.get(row.external_group_ref).total_days + ' 天' : '', sourceLabel: String, workflowStateLabel: String, stageLabel: String, valueText: String },
                'ResourceControls.jsx': simpleControlsStub(Rh),
                'ResourceTables.jsx': { Pager: () => null },
                'ProcessControls.jsx': () => null,
                'ProcessGroupEditor.jsx': () => null,
                'WorkbenchGuards.js': { confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String, instant: String },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料', accept_latest: '接受最新资料', merge_modes: { merged: '合并' } },
              };
              const cH = compile({ sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessStageEditor.jsx', 'ProcessHoursEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of cH.outputs) vm.runInContext(out.code, sbH.ctx, { filename: out.path });
              const { ProcessHoursEditor } = sbH.ctx.__wbRuntime.getModule('ProcessHoursEditor.jsx');
              const { useWriteBasis: useHrsBasis } = sbH.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const hEl = sbH.document.body.appendChild(sbH.document.createElement('div'));
              const hRoot = sbH.ctx.ReactDOM.createRoot(hEl);
              const hrsInit = makeHrsPart(tok('1'), true), hrsFresh = makeHrsPart(tok('2'), false);
              let hrsBasis = null;
              const HrsHost = props => { hrsBasis = useHrsBasis(props.command.ledger, hrsInit); return Rh.createElement(ProcessHoursEditor, { ...props, basis: hrsBasis }); };
              sbH.ctx.ReactDOM.flushSync(() => hRoot.render(Rh.createElement(HrsHost, {
                command: sCmd, guardOwner: 'hg2', disabled: false, subjectRetired: false,
                onDirty() {}, onOverlay() {}, onFileAction() {},
                onReloadPart: async () => ({ fresh: hrsFresh, commit: () => { hrsBasis.publish(hrsFresh); return true; } }), reloadingPart: false,
              })));
              sbH.change(sbH.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协组 10 至 20 总周期'), { target: { value: '8' } });
              sbH.click(sbH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sbH.turns();
              sbH.click(sbH.document.find(n => n.tagName === 'BUTTON' && n.textContent === '接受最新资料'));
              await sbH.turns();
              const hAlert = sbH.document.find(n => n.attributes.role === 'alert');
              assert(hAlert && hAlert.textContent.includes('外协组 10 至 20 总周期（已解除合并）'), 'BM-11②: unmerged group conflict reported: ' + (hAlert && hAlert.textContent));
              sbH.ctx.ReactDOM.flushSync(() => hRoot.unmount());
            }

            // 7) BM-14: BatchFiles rejects multi-file drop with explicit error while empty [] clears file without error
            {
              const sbBF = createReact18Sandbox({});
              const Rbf = sbBF.ctx.React;
              sbBF.ctx.__wbStubs = {
                'BatchContract.js': { fields: [] },
                'BatchAPI.js': {},
                'WorkbenchTerms.js': { download_started: String },
                'ResourceControls.jsx': simpleControlsStub(Rbf),
                'shared/network/transport.js': { saveBlob() {} },
                'BatchControls.jsx': { display: String, rawDateEntry: () => null, rawDateEntries: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'bf-14', confirmLeave: async () => true },
                'WorkbenchFormat.js': { number: String },
                'ResourceForms.jsx': { Feedback: () => null },
              };
              const cBF = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'shared/ui/file-input.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'BatchFiles.jsx'].map(readSrc), check_combined: false });
              for (const out of cBF.outputs) vm.runInContext(out.code, sbBF.ctx, { filename: out.path });
              const { BatchFiles } = sbBF.ctx.__wbRuntime.getModule('BatchFiles.jsx');
              const { useSnapshotTicket } = sbBF.ctx.__wbRuntime.getModule('shared/session/query.js');
              const bfEl = sbBF.document.body.appendChild(sbBF.document.createElement('div'));
              const bfRoot = sbBF.ctx.ReactDOM.createRoot(bfEl);
              const bfCmd = commandStub({ phase: 'idle', busy: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, runRefresh: fn => fn(), clearRejection: () => true, abandon() {} });
              // 宿主的批次列表票；本例只选文件、不预检，不应续票。
              function FilesHost() {
                const ticket = useSnapshotTicket(tok('s'), async () => { throw new Error('BM-14: 本例不应续票'); });
                return Rbf.createElement(BatchFiles, { mode: 'import', scope: { query: '' }, selected: [], ticket, command: bfCmd, onClose() {}, onCommitted() {} });
              }
              sbBF.ctx.ReactDOM.flushSync(() => bfRoot.render(Rbf.createElement(FilesHost)));
              const dropZone = sbBF.document.find(n => n.tagName === 'DIV' && String(n.attributes.class || '').includes('drop rm-upload'));
              sbBF.ctx.ReactDOM.flushSync(() => rProps(dropZone).onDrop({ preventDefault() {}, dataTransfer: { files: [{ name: 'a.xlsx', size: 10 }, { name: 'b.xlsx', size: 20 }] } }));
              await sbBF.turns();
              const bfAlert = sbBF.document.find(n => n.attributes.role === 'alert');
              assert(bfAlert && bfAlert.textContent.includes('一次只能上传一个文件。'), 'BM-14: multi-file drop rejected with explicit error');
              assert.equal(sbBF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检').disabled, true, 'BM-14: multi-file drop clears selected file');
              // Selecting 1 file then clicking 更换文件 triggers the hidden file input directly; native cancel keeps ok.xlsx without error, and picking a valid file replaces it in one step.
              sbBF.change(sbBF.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file'), { target: { files: [{ name: 'ok.xlsx', size: 10 }], value: '' } });
              await sbBF.turns();
              assert(!sbBF.document.find(n => n.attributes.role === 'alert'), 'BM-14: selecting one file shows no error');
              const hiddenInput = sbBF.document.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
              let pickerClicks = 0;
              hiddenInput.click = () => { pickerClicks++; };
              sbBF.click(sbBF.document.find(n => n.tagName === 'BUTTON' && n.textContent === '更换文件'));
              await sbBF.turns();
              assert.equal(pickerClicks, 1, 'BM-14: 更换文件 directly opens hidden file input');
              sbBF.change(hiddenInput, { target: { files: [], value: '' } });
              await sbBF.turns();
              assert(!sbBF.document.find(n => n.attributes.role === 'alert') && bfEl.textContent.includes('ok.xlsx'), 'BM-14: native cancel keeps current file without error');
              sbBF.change(hiddenInput, { target: { files: [{ name: 'next.xlsx', size: 12 }], value: '' } });
              await sbBF.turns();
              assert(!sbBF.document.find(n => n.attributes.role === 'alert') && bfEl.textContent.includes('next.xlsx'), 'BM-14: picking a new valid file replaces current file directly');
              sbBF.ctx.ReactDOM.flushSync(() => bfRoot.unmount());
            }

            // 8) MAJOR 7 frontend: FieldAPI check_task_ref + checked_task, FieldWorkspace refresh/done out-of-scope escape (zero confirmLeave with real WorkbenchGuards while preserving other task draft), FieldDetail parentError escape
            {
              const planRef = ref(110), taskRef = ref(111), opRef = ref(112), otherTaskRef = ref(113);
              const listCalls = [];
              let inScope = true, detailProps = null, guardPrompts = 0;
              const cmdState = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null, reset: () => true, abandon: () => true });
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'resource-api.js': {
                  forNamespace: () => ({
                    preview: async (path, body) => {
                      listCalls.push({ path, body: { ...body } });
                      return {
                        meta: { snapshot_ref: tok('f') },
                        data: {
                          scope: { plan_ref: planRef, state: 'started' },
                          plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                          tasks: inScope ? [{ task_ref: taskRef, operation_ref: opRef }, { task_ref: otherTaskRef, operation_ref: ref(114) }] : [{ task_ref: otherTaskRef, operation_ref: ref(114) }],
                          checked_task: body.check_task_ref ? { task_ref: body.check_task_ref, in_scope: inScope } : undefined,
                          page: { number: 1, size: 20, total: inScope ? 2 : 1, pages: 1 },
                          summary: {},
                          closed_out_batches: [],
                        },
                      };
                    },
                  }),
                },
                'shared/network/transport.js': { types: { xlsx: 'xlsx' } },
                'shared/session/command-session.js': { useCommand: () => cmdState },
                'FieldControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: simpleControlsStub(R).ErrorBox, Feedback: () => null },
                'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: v => 'v' + v, execution_states: {}, report_actions: {} },
                'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String },
                'WorkbenchCaption.jsx': { useCaption() {} },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'FieldDraftModel.js': { continuation: () => '' },
                'FieldFilters.jsx': () => null,
                'FieldTable.jsx': ({ tasks, onOpen, disabled }) => R.createElement('div', null, tasks.map(t => R.createElement('div', { key: t.task_ref, 'data-field-task': t.task_ref }, R.createElement('button', { type: 'button', disabled, onClick: () => onOpen(t.task_ref) }, '查看 ' + t.task_ref)))),
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'FieldDetail.jsx': props => { detailProps = props; return null; },
                'FieldFiles.jsx': () => null,
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'WorkbenchGuards.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'FieldContract.js', 'FieldAPI.js', 'FieldWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const WorkbenchGuards = sb.ctx.__wbRuntime.getModule('WorkbenchGuards.js').default;
              const unsubGuards = WorkbenchGuards.subscribe(prompt => { if (prompt) { guardPrompts++; WorkbenchGuards.resolvePrompt(prompt.id, true); } });
              const { FieldWorkspace } = sb.ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldWorkspace, {
                initialContext: { plan_ref: planRef, task_ref: taskRef, operation_ref: opRef, scope: { state: 'started' } },
                onNavigate() {},
              })));
              await sb.turns();
              assert.ok(detailProps && detailProps.taskRef === taskRef);
              // Retain a dirty draft on otherTaskRef (via real task switch) AND on current taskRef, then another tab finishes taskRef so refresh() returns checked_task.in_scope=false
              sb.click(el.find(n => n.tagName === 'BUTTON' && n.textContent === '查看 ' + otherTaskRef));
              await sb.turns();
              assert.equal(detailProps.taskRef, otherTaskRef);
              sb.ctx.ReactDOM.flushSync(() => detailProps.onEdit({ taskRef: otherTaskRef, action: 'create' }));
              sb.ctx.ReactDOM.flushSync(() => detailProps.onDraft({ dirty: true, draft: { completed_quantity: '3' } }));
              sb.click(el.find(n => n.tagName === 'BUTTON' && n.textContent === '查看 ' + taskRef));
              await sb.turns();
              assert.equal(detailProps.taskRef, taskRef);
              sb.ctx.ReactDOM.flushSync(() => detailProps.onEdit({ taskRef, action: 'create' }));
              sb.ctx.ReactDOM.flushSync(() => detailProps.onDraft({ dirty: true, draft: { completed_quantity: '5' } }));
              assert.equal(WorkbenchGuards.hasDirty(), true);
              guardPrompts = 0;
              inScope = false;
              sb.click(el.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
              await sb.turns();
              assert.equal(listCalls.at(-1).body.check_task_ref, taskRef, 'MAJOR 7: refresh() sends check_task_ref');
              assert.equal(listCalls.at(-1).body.task_ref, undefined, 'MAJOR 7: refresh() omits task_ref');
              const cancelEditBtn = el.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑');
              assert.ok(cancelEditBtn && !cancelEditBtn.disabled, 'MAJOR 7: out-of-scope refresh while editing renders clickable 取消暂存编辑 escape button');
              sb.click(cancelEditBtn);
              await sb.turns();
              assert.equal(guardPrompts, 0, 'B4: out-of-scope 取消暂存编辑 bypasses confirmLeave on current task');
              assert.equal(WorkbenchGuards.hasDirty(), true, 'B4: retained dirty draft on otherTaskRef remains guarded');
              assert(!el.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑'), 'MAJOR 7: clicking 取消暂存编辑 clears editor and opened');
              assert.equal(sb.document.activeElement && sb.document.activeElement.textContent, '查看 ' + otherTaskRef, 'M6: focus returns to remaining task row button after out-of-scope closeEditor');
              unsubGuards();
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());

              // Save (done) moves task out of filter -> clears opened without 404 and displays save completion notice
              inScope = true;
              const root2 = sb.ctx.ReactDOM.createRoot(sb.document.body.appendChild(sb.document.createElement('div')));
              sb.ctx.ReactDOM.flushSync(() => root2.render(R.createElement(FieldWorkspace, {
                initialContext: { plan_ref: planRef, task_ref: taskRef, operation_ref: opRef, scope: { state: 'started' } },
                onNavigate() {},
              })));
              await sb.turns();
              inScope = false;
              // 确收的报工命令：冻结提交与回执同真实命令会话（回执带本次顺带加入的设备授权，这里为空）。
              Object.assign(cmdState, { phase: 'done', intent: { kind: 'execution', action: 'create', ref: taskRef, input: { declared_operator: '' } },
                result: { result: 'committed', data: { machine_permissions_added: [] } } });
              // 单条报工确收后由 FieldWorkspace 的 effect 自动收口（详情不再交 onDone）：再渲染一次让它看到 done。
              assert.equal('onDone' in detailProps, false, 'MAJOR 7: 详情不再收 onDone，确收收口归 FieldWorkspace');
              sb.ctx.ReactDOM.flushSync(() => root2.render(R.createElement(FieldWorkspace, {
                initialContext: { plan_ref: planRef, task_ref: taskRef, operation_ref: opRef, scope: { state: 'started' } },
                onNavigate() {},
              })));
              await sb.turns();
              assert.equal(listCalls.at(-1).body.check_task_ref, taskRef, 'MAJOR 7: done() sends check_task_ref');
              assert(sb.document.body.textContent.includes('已保存并刷新最新报工。'), 'MAJOR 7: done() shows save completion notice without 404 when leaving filter');
              sb.ctx.ReactDOM.flushSync(() => root2.unmount());

              // FieldDetail with !snapshot && parentError must render error + 取消暂存编辑 instead of hanging on 正在读取逐次报工…
              let closedEd = 0;
              const sbFD = createReact18Sandbox({});
              const Rfd = sbFD.ctx.React;
              sbFD.ctx.__wbStubs = {
                'FieldContract.js': { pieceLabel: String, quantity: String, quantityReasons: {}, blocked: () => '', display: String, date: String, hours: String },
                'FieldAPI.js': { detail: async () => { throw new Error('must not run without snapshot'); } },
                'FieldControls.jsx': { Button: simpleControlsStub(Rfd).Button, ErrorBox: simpleControlsStub(Rfd).ErrorBox, Issues: () => null, State: () => null },
                'WorkbenchControls.jsx': { usePrintLayout: () => false },
                'GanttPresentation.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {}, 'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {},
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
                'ResourceControls.jsx': simpleControlsStub(Rfd),
                'FieldVoidEditor.jsx': () => null, 'FieldEditor.jsx': () => null,
              };
              const cFD = compile({ sources: ['shared/session/query.js', 'shared/session/subject-lifecycle.js', 'FieldDetail.jsx'].map(readSrc), check_combined: false });
              for (const out of cFD.outputs) vm.runInContext(out.code, sbFD.ctx, { filename: out.path });
              const { FieldDetail } = sbFD.ctx.__wbRuntime.getModule('FieldDetail.jsx');
              const fdShell = sbFD.document.body.appendChild(sbFD.document.createElement('main'));
              fdShell.className = 'page-content';
              const fdEl = fdShell.appendChild(sbFD.document.createElement('div'));
              const fdRoot = sbFD.ctx.ReactDOM.createRoot(fdEl);
              sbFD.ctx.ReactDOM.flushSync(() => fdRoot.render(Rfd.createElement(FieldDetail, {
                taskRef, scope: { plan_ref: planRef }, returnContext: null, snapshot: null, parentError: new Error('列表读取失败'),
                revision: 0, command: commandStub({ busy: false }), editor: { taskRef, action: 'create' }, retained: null, guardOwner: 'fd-g',
                taskOutOfScope: false, reportRetired: false,
                isCurrentOfficial: false, refreshing: false, progress: { locked: false }, onTaskStatus() {},
                onDraft() {}, onEdit() {}, onCloseEditor: () => { closedEd++; }, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {},
              })));
              assert(!fdEl.textContent.includes('正在读取逐次报工'), 'MAJOR 7: FieldDetail does not hang on loading when !snapshot && parentError');
              assert(fdEl.textContent.includes('列表读取失败'), 'MAJOR 7: FieldDetail renders parentError');
              sbFD.click(sbFD.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑'));
              assert.equal(closedEd, 1, 'MAJOR 7: FieldDetail 取消暂存编辑 invokes onCloseEditor');
              sbFD.ctx.ReactDOM.flushSync(() => fdRoot.unmount());
            }

            // 9) v52 root-fix shard 3 (B1 + C1 frontend + E1 frontend + FieldAPI.js + TrialAdoptionAPI.js)
            // 9a) B1: SystemMaintenanceAPI.pageContext round-trip with backup_create_event / backup_delete_event,
            //     in-flight unmount/remount anti-duplicate & late timeout -> unfiltered verifyUnconfirmedFile() even when table is filtered empty,
            //     and SystemMaintenanceConfig configUnconfirmed + locked coexistence.
            {
              const apiCompiled = compile({ sources: ['shared/contract/kit.js', 'SystemRestoreStatus.js', 'SystemMaintenanceAPI.js'].map(readSrc), check_combined: false });
              const apiCtx = vm.createContext({
                console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error,
                __wbStubs: { 'shared/network/transport.js': { envelope: v => v, types: {} } },
              });
              apiCtx.window = apiCtx;
              for (const out of apiCompiled.outputs) vm.runInContext(out.code, apiCtx, { filename: out.path });
              const SMA = apiCtx.__wbRuntime.getModule('SystemMaintenanceAPI.js');
              for (const kind of ['backup_file', 'restore_event', 'backup_create_event', 'backup_delete_event', 'cleanup_event']) {
                const ctx = SMA.pageContext({ tab: 'backups', records: { backups: { page: 1, selection: { key: 'k-' + kind, record_kind: kind } } } });
                assert.deepEqual(JSON.parse(JSON.stringify(ctx.records.backups.selection)), { key: 'k-' + kind, record_kind: kind }, 'B1: pageContext preserves ' + kind);
              }
              assert.throws(() => SMA.pageContext({ tab: 'backups', records: { backups: { selection: { key: 'k-bad', record_kind: 'backup_event' } } } }), /失效/);

              const readQueries = [], lookedUpJobs = [];
              let cmdCalls = 0, rejectInFlight = null, verifyShouldFail = false, latestCmd = null;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'SystemMaintenanceAPI.js': {
                  actions: { create: '新增备份', delete: '删除所选备份', restore: '恢复所选备份', config: '保存八项维护配置' },
                  fields: [{ key: 'auto_backup_enabled', label: '自动备份', group: 'backup', switch: true, unit: '分钟' }],
                  normalize: d => ({ values: d, errors: {}, valid: true }),
                  hasChanged: value => value.kind === 'file_operation' && value.operation.state !== 'failed',
                  blocked: () => '',
                  host: async () => ({ state: 'ready', restart_required: false, operations_available: true, job_ref: null }),
                  read: async (kind, input) => {
                    if (kind === 'config') {
                      return { data: { values: { auto_backup_enabled: 'yes' }, defaulted_fields: [], write_context: { write_token: tok('c') } } };
                    }
                    readQueries.push({ kind, ...input });
                    const rows = input.query === 'no-match' ? [] : [
                      { key: 'ev-c', record_kind: 'backup_create_event', event_source: 'external_maintenance_journal', type: 'backup_create', status: 'succeeded', time: '2026-10-10T09:10:00', summary: '新增备份 · manual_01.db', body: '' },
                    ];
                    return {
                      meta: { snapshot_ref: tok('s'), as_of: '2026-10-10T09:10:00' },
                      data: { rows, sources: [], page: { number: 1, size: input.page_size || 10, total: rows.length, pages: 1 }, capabilities: { blocked_reason: '' }, create_context: { write_token: tok('w') } },
                    };
                  },
                  lookupJob: async jobRef => {
                    lookedUpJobs.push(jobRef);
                    if (verifyShouldFail) throw Object.assign(new Error('核对查询失败'), { code: 'read_failed' });
                    return {
                      kind: 'file_operation',
                      operation: { job_ref: jobRef, action: 'create', state: 'succeeded', terminal: true, code: 'ok', filename: 'manual_01.db', message: '新增备份 · manual_01.db', updated_at: '2026-10-10T09:10:00', audit_persisted: true, history: [] },
                    };
                  },
                  command: async () => {
                    cmdCalls++;
                    return new Promise((_res, rej) => { rejectInFlight = rej; });
                  },
                },
                'SystemRestoreStatus.js': { labels: { succeeded: '已完成' }, hostLabels: { ready: '就绪' } },
                'SystemRestorePanel.jsx': () => null,
                'shared/ui/icons.jsx': { SMIcon: () => null },
                'WorkbenchReferences.jsx': { WorkbenchReference: () => null, WorkbenchError: simpleControlsStub(R).ErrorBox, errorText: e => e.message },
                'WorkbenchGuards.js': { useDirtyGuard: () => 'sm-g2', confirmLeave: async () => true },
                'WorkbenchFormat.js': { dateTime: String, number: String },
                'WorkbenchTerms.js': { data_as_of: String },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
              };
              const compiled = compile({
                sources: ['shared/contract/kit.js', 'resource-contract.js', 'shared/network/transport.js', 'shared/session/command-session.js', 'shared/session/query.js', 'SystemMaintenanceControls.jsx', 'SystemMaintenanceRecords.jsx', 'SystemMaintenanceConfig.jsx', 'SystemMaintenanceWorkspace.jsx'].map(readSrc),
                check_combined: false,
              });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { SystemMaintenanceWorkspace } = sb.ctx.__wbRuntime.getModule('SystemMaintenanceWorkspace.jsx');
              const { SystemMaintenanceConfig } = sb.ctx.__wbRuntime.getModule('SystemMaintenanceConfig.jsx');
              const SMC = sb.ctx.__wbRuntime.getModule('SystemMaintenanceControls.jsx');
              const origOutcome = SMC.default.Outcome;
              SMC.default.Outcome = props => { latestCmd = props.command; return origOutcome(props); };
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              let root18 = sb.ctx.ReactDOM.createRoot(el);
              const filteredCtx = {
                backups: { filters: { query: 'no-match', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null },
                logs: { filters: { query: '', type: '', status: '', level: '', file: '', start: '', end: '' }, page: 1, selection: null },
              };
              const renderWS = () => sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(SystemMaintenanceWorkspace, {
                tab: 'backups', theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {},
                revision: 0, onChanged() {}, onReadSuspendedChange() {}, recordContexts: filteredCtx, onRecordContext() {}, children: null,
              })));
              renderWS();
              await sb.turns();
              assert(el.textContent.includes('当前筛选下暂无记录'), 'B1: table is filtered to empty list');

              const pendingExec = latestCmd.execute('create', tok('w'), {});
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
              root18 = sb.ctx.ReactDOM.createRoot(el);
              renderWS();
              await sb.turns();
              assert.equal(latestCmd.busy, true, 'B1: remount while in-flight keeps busy=true');
              assert.equal(latestCmd.locked, true, 'B1: remount while in-flight keeps locked=true');
              await latestCmd.execute('create', tok('w'), {});
              assert.equal(cmdCalls, 1, 'B1: concurrent second execute is blocked across remount');

              verifyShouldFail = true;
              rejectInFlight(Object.assign(new Error('响应超时'), { code: 'timeout', status: null, confirmedUncommitted: false }));
              await pendingExec;
              await sb.turns();
              assert.ok(latestCmd.unconfirmedFile && latestCmd.unconfirmedFile.action === 'create', 'B1: late timeout transitions to module-level unconfirmed');
              assert.equal(latestCmd.unconfirmedVerified, false, 'B1: failed unfiltered verification keeps unconfirmedVerified=false');
              const ackDisabled = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已核对维护记录');
              assert.ok(ackDisabled && ackDisabled.disabled === true, 'B1: 已核对维护记录 stays disabled on verify error');

              verifyShouldFail = false;
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '再次核对结果'));
              await sb.turns();
              assert(lookedUpJobs.length >= 2, 'B1: exact job_ref lookup verification calls were issued');
              assert.equal(readQueries.filter(q => q.page_size === 50).length, 0, 'B1: no 50-row blind scan');
              assert(el.textContent.includes('新增备份 · manual_01.db'), 'B1: Outcome renders exact job_ref verification summary');
              assert(el.textContent.includes('当前筛选下暂无记录'), 'B1: records table remained filtered empty');
              const ackEnabled = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已核对维护记录');
              assert.ok(ackEnabled && ackEnabled.disabled === false, 'B1: exact job_ref verification unlocks 已核对维护记录 despite filtered empty table');

              const cfgEl = sb.document.body.appendChild(sb.document.createElement('div'));
              const cfgRoot = sb.ctx.ReactDOM.createRoot(cfgEl);
              const lockedConfigCmd = commandStub({
                busy: false, locked: true, lockedReason: '上次「新增备份」结果待确认，请核对无筛选读取的维护记录后再继续。',
                configReplayLocked: true, configReplayReason: '上次「新增备份」结果待确认，请核对无筛选读取的维护记录后再继续。',
                configUnconfirmed: true, configRefreshing: false, intent: { action: 'config', summary: '保存八项维护配置' }, error: null, isConfigBusy: () => false,
                clearConfigRejection() {}, abandonConfig() {}, replayConfig() {}, execute() {},
              });
              sb.ctx.ReactDOM.flushSync(() => cfgRoot.render(R.createElement(SystemMaintenanceConfig, {
                revision: 0, command: lockedConfigCmd, active: true, tab: 'config',
                theme: 'light', onSetTheme() {}, pageSize: 10, onPageSize() {},
              })));
              await sb.turns();
              const cfgSaveBtn = sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '保存维护配置');
              assert.ok(cfgSaveBtn && cfgSaveBtn.disabled === true, 'B1: SystemMaintenanceConfig disables submit when configUnconfirmed && locked');
              assert.equal(cfgSaveBtn.attributes['data-reason'], lockedConfigCmd.lockedReason, 'B1: SystemMaintenanceConfig shows command.lockedReason');
              sb.ctx.ReactDOM.flushSync(() => cfgRoot.unmount());

              sb.click(ackEnabled);
              await sb.turns();
              assert.equal(latestCmd.unconfirmedFile, null, 'B1: clicking 已核对维护记录 clears latch');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // 9b) C1 frontend: BatchMaterialEditor coupled allocation merge, no choices side-effect, editLocked during review,
            //     reload() clears stale review & preserves unconfirmed on failed read, inactive material lock, and duplicate collision detection.
            {
              const existingMat = ref(201), newMat = ref(202), inactiveMat = ref(203);
              let choiceItems = [
                { ref: newMat, business_code: 'M-NEW', label: '新料', status: 'active', fields: { unit: '件' } },
                { ref: inactiveMat, business_code: 'M-OFF', label: '停用料', status: 'active', fields: { unit: 'kg' } },
              ];
              let detailResp = null, detailShouldFail = false;
              const matStatuses = { [newMat]: 'active', [inactiveMat]: 'inactive' };
              let abandonCalls = 0;
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'BatchAPI.js': {
                  detail: async () => {
                    if (detailShouldFail) throw Object.assign(new Error('网络中断'), { code: 'timeout' });
                    return detailResp;
                  },
                  materialChoices: async () => ({ meta: { snapshot_ref: tok('m') }, data: { entities: choiceItems, page: { number: 1, size: 20, total: choiceItems.length } } }),
                  materialDetail: async refId => ({ data: { ref: refId, status: matStatuses[refId] || 'active', fields: { unit: refId === newMat ? '件' : 'kg' } } }),
                },
                'BatchContract.js': {},
                'WorkbenchGuards.js': { useDirtyGuard: () => 'c1-g', confirmLeave: async () => true },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'ResourceForms.jsx': { Feedback: () => null },
                'WorkbenchTerms.js': { refresh_latest: '刷新最新资料' },
              };
              const compiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'BatchMaterialEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { BatchMaterialEditor } = sb.ctx.__wbRuntime.getModule('BatchMaterialEditor.jsx'), { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const MatHost = ({ source, ...props }) => { const basis = useWriteBasis(props.command.ledger, source); return R.createElement(BatchMaterialEditor, { ...props, basis, onReadFailure: basis.fail, subjectRetired: false }); };
              const baseEntity = {
                ref: ref(200), business_code: 'B-200', fields: { quantity: 30 }, operations: [],
                materials: {
                  requirements: [
                    { row_key: 'rk-201', material_ref: existingMat, business_code: 'M-1', label: '铜棒', unit: 'kg', required_quantity: 30, available_quantity: 0, operation_ref: null, review_required: false, arrivals: [{ arrival_date: '2026-10-20', quantity: '20' }], issues: [] },
                  ],
                },
                write_context: { write_token: tok('1'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
              };
              const bmFrozen = Object.freeze({ requestKey: 'bm-c1' });
              const cmd = commandStub({
                phase: 'idle', busy: false, stale: false, unconfirmed: true, error: null,
                isUnconfirmed: () => cmd.unconfirmed, frozen: () => (cmd.unconfirmed ? bmFrozen : null),
                clearRejection() {}, reset: () => true, runRefresh: fn => fn(),
                abandon: () => { abandonCalls++; cmd.unconfirmed = false; return true; },
                replay: async () => {},
                submit: async () => {},
              });
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              // 宿主按 BatchWorkspace 的口径持有批次详情写入依据（现值与最近一次刷新失败），编辑器从它取资料并向它发布。
              const detailSource = { meta: {}, data: baseEntity };
              function MaterialsHost() {
                return R.createElement(MatHost, { source: detailSource, command: { ...cmd }, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onClose() {} });
              }
              const renderBM = () => sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MaterialsHost)));
              renderBM();
              await sb.turns();

              detailShouldFail = true;
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              assert.equal(abandonCalls, 0, 'C1: failed reload() does NOT abandon command.unconfirmed');
              assert.equal(cmd.unconfirmed, true, 'C1: unconfirmed stays true for replay after failed reload()');

              detailShouldFail = false;
              detailResp = {
                data: {
                  ...baseEntity,
                  write_context: { write_token: tok('2'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
                },
              };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              assert.equal(abandonCalls, 1, 'C1: successful reload() calls command.abandon()');
              renderBM();
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量').disabled, true, 'C1: row inputs locked while review is pending');
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '搜索物料').disabled, true, 'C1: material search locked while review is pending');

              detailShouldFail = true;
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'), 'C1: failed 2nd reload() clears stale 1st review');
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量').disabled, true, 'R3-M1: failed batch read locks editing through the host write basis');

              // 刷新失败后要先成功读取并采用最新资料，宿主才解除批次级锁；之后才能继续编辑。
              detailShouldFail = false;
              detailResp = {
                data: {
                  ...baseEntity,
                  write_context: { write_token: tok('3'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
                },
              };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量').disabled, false, 'R3-M1: accepting the fresh read releases the host batch lock');

              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量'), { target: { value: '20' } });
              sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: newMat } });
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
              sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '选择物料'), { target: { value: inactiveMat } });
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '新增物料'));
              choiceItems = [{ ref: newMat, business_code: 'M-NEW', label: '新料', status: 'active', fields: { unit: '吨' } }];
              sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '搜索物料'), { target: { value: 'new' } });
              await sb.turns();
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '已按新单位核对数量'), 'C1: choices query never silently mutates draft rows');

              detailResp = {
                data: {
                  ...baseEntity,
                  materials: {
                    requirements: [
                      { ...baseEntity.materials.requirements[0], available_quantity: 10, arrivals: [{ arrival_date: '2026-10-20', quantity: '10' }] },
                      { row_key: 'rk-202', material_ref: newMat, business_code: 'M-NEW', label: '新料', unit: '件', required_quantity: 5, available_quantity: 0, operation_ref: null, review_required: false, arrivals: [], issues: [] },
                    ],
                  },
                  write_context: { write_token: tok('4'), capabilities: { 'batch.materials_update': true }, blocked_reasons: [] },
                },
              };
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新最新资料'));
              await sb.turns();
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新资料并保留编辑'));
              await sb.turns();
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1到料量').value, '10', 'C1: coupled allocation aligns available_quantity to fresh (10, not 20)');
              assert.equal(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === 'M-1第1次到料数量').value, '10', 'C1: coupled allocation keeps fresh arrival (10)');
              const alerts = sb.document.findAll(n => n.attributes.role === 'alert').map(n => n.textContent).join(' | ');
              assert(alerts.includes('M-1 已有到料量与分次到料'), 'C1: coupled allocation conflict reported');
              assert(alerts.includes('M-OFF 基础资料已停用'), 'C1: inactive new material reported');
              assert(alerts.includes('M-NEW 与最新资料中同用料工序的需求重复'), 'C1: duplicate (material_ref, operation_ref) collision reported');
              assert.equal(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '核对并保存需求').disabled, true, 'C1: save blocked while inactive/duplicate rows exist');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());
            }

            // 9c) E1 frontend + FieldAPI.js + TrialAdoptionAPI.js
            {
              const taCompiled = compile({ sources: ['shared/contract/kit.js', 'TrialAdoptionAPI.js'].map(readSrc), check_combined: false });
              const taCtx = vm.createContext({
                console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error,
                __wbStubs: { 'shared/network/transport.js': {} },
              });
              taCtx.window = taCtx;
              for (const out of taCompiled.outputs) vm.runInContext(out.code, taCtx, { filename: out.path });
              const TA = taCtx.__wbRuntime.getModule('TrialAdoptionAPI.js');
              const RA = taCtx.__wbRuntime.getModule('RunAdoptionAPI.js');
              const sRef = ref(301), dRef = ref(302), pRef = ref(303);
              const src = TA.source({ scenario_ref: sRef, draft_ref: dRef, status: 'saved', baseline: { plan_ref: pRef, version: 1 }, task_count: 4, scenario_task_count: 4 });
              assert.equal(src.scenario_ref, sRef, 'F1: TrialAdoptionAPI.source accepts saved scenario without tasks_complete');
              // R1: RunAdoptionAPI 与 TrialAdoptionAPI 共享准入契约（admitInput / INPUT_FIELDS / invalidatesAdoptionPreview）及草稿 revision 绑定。
              assert.deepEqual(Array.from(TA.SAVE_AND_ADOPT_FIELDS), ['name', ...RA.INPUT_FIELDS], 'R1: SAVE_AND_ADOPT_FIELDS extends RunAdoptionAPI.INPUT_FIELDS');
              assert.deepEqual(JSON.parse(JSON.stringify(RA.admitInput({ reason: '  ', declared_operator: ' 王工 ' }))), { values: { declared_operator: '王工' }, fields: [] });
              assert.deepEqual(JSON.parse(JSON.stringify(RA.admitInput({ reason: '原因', declared_operator: '  ' }))), { values: null, fields: [{ path: 'declared_operator', message: '请填写经办人。' }] });
              assert.deepEqual(JSON.parse(JSON.stringify(TA.saveAndAdoptInput({ name: ' 方案一 ', reason: ' 调整确认 ', declared_operator: ' 王工 ' }))), { name: '方案一', reason: '调整确认', declared_operator: '王工' });
              assert.throws(
                () => TA.saveAndAdoptInput({ name: '   ', reason: '', declared_operator: '  ' }),
                err => err.message === '请填写试调方案名称。' && JSON.stringify(err.fields.map(f => f.path)) === JSON.stringify(['name', 'declared_operator']),
                'R1: saveAndAdoptInput aggregates name error ahead of shared RunAdoptionAPI.admitInput operator error'
              );
              assert.throws(
                () => TA.saveAndAdoptInput({ name: '有效名', reason: '', declared_operator: '  ' }),
                err => err.message === '请填写经办人。' && JSON.stringify(err.fields.map(f => f.path)) === JSON.stringify(['declared_operator']),
                'R1: saveAndAdoptInput delegates blank declared_operator to shared RunAdoptionAPI.admitInput'
              );
              assert.equal(RA.invalidatesAdoptionPreview({ confirmedUncommitted: true, fields: [{ path: 'name' }] }, TA.SAVE_AND_ADOPT_FIELDS), false, 'R1: editable name 422 keeps save-and-adopt preview');
              assert.equal(RA.invalidatesAdoptionPreview({ confirmedUncommitted: true, fields: [{ path: 'name' }] }), true, 'R1: non-editable name 422 invalidates standard adoption preview');
              assert.equal(RA.invalidatesAdoptionPreview({ confirmedUncommitted: true, fields: [] }, TA.SAVE_AND_ADOPT_FIELDS), true, 'R1: non-field confirmed failure invalidates preview');
              const dSrc = TA.draftSource({ draft_ref: dRef, revision: 3, baseline: { plan_ref: pRef, version: 1 }, task_count: 5 });
              assert.equal(dSrc.revision, 3, 'R1: draftSource binds draft revision');
              assert.equal(TA.sameDraft(dSrc, { draft_ref: dRef, expected_revision: 3, baseline: { plan_ref: pRef, version: 1 } }), true, 'R1: sameDraft matches equal revision');
              assert.equal(TA.sameDraft(dSrc, { draft_ref: dRef, expected_revision: 2, baseline: { plan_ref: pRef, version: 1 } }), false, 'R1: sameDraft rejects mismatched revision');

              const fcCompiled = compile({ sources: ['shared/contract/kit.js', 'FieldContract.js', 'FieldAPI.js'].map(readSrc), check_combined: false });
              let mockPageResponse = null;
              const fcCtx = vm.createContext({
                console, Object, Array, String, Number, Boolean, RegExp, JSON, Promise, Error,
                __wbStubs: {
                  'WorkbenchTerms.js': { execution_states: {}, report_actions: {} },
                  'WorkbenchFormat.js': { integerText: String, number: String, dateTime: String },
                  'shared/network/transport.js': { types: { xlsx: 'xlsx' } },
                  'resource-api.js': { forNamespace: () => ({ preview: async () => mockPageResponse }) },
                },
              });
              fcCtx.window = fcCtx;
              for (const out of fcCompiled.outputs) vm.runInContext(out.code, fcCtx, { filename: out.path });
              const FA = fcCtx.__wbRuntime.getModule('FieldAPI.js');
              const rawList = { meta: { snapshot_ref: tok('f') }, data: { scope: { plan_ref: ref(310) }, page: { number: 2, size: 20, total: 25, pages: 2 }, tasks: [] } };
              mockPageResponse = rawList;
              const clamped = await FA.list({ plan_ref: ref(310), page: 3, size: 20 });
              assert.equal(clamped.data.page.number, 2, 'E1: FieldAPI accepts clamped page on new-snapshot browse');
              // 恢复的浏览位置带原任务和原页号：给排在它前面的任务报工后，原任务仍在筛选里但挪到了第 1 页；后端按任务定位到它现在所在的页，现场照这一页显示。
              mockPageResponse = { meta: { snapshot_ref: tok('f') }, data: { scope: { plan_ref: ref(310) }, page: { number: 1, size: 20, total: 25, pages: 2 }, tasks: [{ task_ref: ref(311), operation_ref: ref(312) }] } };
              const restoredTask = { plan_ref: ref(310), task_ref: ref(311), operation_ref: ref(312), size: 20 };
              assert.equal((await FA.list({ ...restoredTask, page: 2 })).data.page.number, 1, 'E1: restored task that moved pages reads the page the backend located it on');

              const planRef = ref(320), taskRef = ref(321), opRef = ref(322);
              const listBodies = [], guardMessages = [];
              let resolvePendingRead = null, nextPageNum = 2, detailProps = null, lastTableProps = null;
              const fwFrozen = Object.freeze({ requestKey: 'fw-e1' });
              const cmdState = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => cmdState.unconfirmed, frozen: () => (cmdState.unconfirmed ? fwFrozen : null), error: null, meta: null, reset: () => true, abandon: () => true });
              const sb = createReact18Sandbox({});
              const R = sb.ctx.React;
              sb.ctx.__wbStubs = {
                'resource-api.js': {
                  forNamespace: () => ({
                    preview: (_path, body) => {
                      listBodies.push({ ...body });
                      if (nextPageNum === 'hold') return new Promise(resolve => { resolvePendingRead = resolve; });
                      return Promise.resolve({
                        meta: { snapshot_ref: tok('g') },
                        data: {
                          scope: { plan_ref: planRef },
                          plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                          tasks: [{ task_ref: taskRef, operation_ref: opRef }],
                          page: { number: nextPageNum, size: 20, total: 25, pages: 2 },
                          summary: {}, closed_out_batches: [],
                        },
                      });
                    },
                  }),
                },
                'shared/network/transport.js': { types: { xlsx: 'xlsx' } },
                'shared/session/command-session.js': { useCommand: () => cmdState },
                'FieldControls.jsx': { Button: simpleControlsStub(R).Button, ErrorBox: simpleControlsStub(R).ErrorBox, Feedback: () => null },
                'WorkbenchGuards.js': { useDirtyGuard: opts => { guardMessages.push(opts); return 'e1-g'; }, confirmLeave: async () => true },
                'WorkbenchTerms.js': { current_official: '当前正式', historical_official: '历史正式', plan_version: v => 'v' + v, execution_states: {}, report_actions: {} },
                'WorkbenchFormat.js': { dateTime: String, number: String, integerText: String },
                'WorkbenchCaption.jsx': { useCaption() {} },
                'WorkbenchPageContext.jsx': { useSnapshot() {} },
                'FieldDraftModel.js': { continuation: () => '' },
                'FieldFilters.jsx': () => null,
                'FieldTable.jsx': props => { lastTableProps = props; return null; },
                'ResourceControls.jsx': { ...simpleControlsStub(R), EmptyState: ({ title }) => R.createElement('div', null, title) },
                'FieldDetail.jsx': props => { detailProps = props; return null; },
                'FieldFiles.jsx': () => null,
              };
              const fwCompiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/query.js', 'shared/session/subject-lifecycle.js', 'FieldContract.js', 'FieldAPI.js', 'FieldWorkspace.jsx'].map(readSrc), check_combined: false });
              for (const out of fwCompiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
              const { FieldWorkspace } = sb.ctx.__wbRuntime.getModule('FieldWorkspace.jsx');
              const el = sb.document.body.appendChild(sb.document.createElement('div'));
              const root18 = sb.ctx.ReactDOM.createRoot(el);
              const renderFW = () => sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(FieldWorkspace, {
                initialContext: { plan_ref: planRef, table: { page: 3, size: 20 } },
                onNavigate() {},
              })));
              renderFW();
              await sb.turns();
              assert.equal(listBodies.length, 1, 'E1: clamped page sync does NOT trigger redundant extra read');
              assert.equal(listBodies[0].page, 3);
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
              await sb.turns();
              assert.equal(listBodies.length, 2);
              assert.equal(listBodies[1].page, 2, 'E1: synced local page=2 sent on subsequent refresh');

              sb.ctx.ReactDOM.flushSync(() => lastTableProps.onOpen(taskRef));
              sb.ctx.ReactDOM.flushSync(() => detailProps.onEdit({ taskRef, action: 'create' }));
              nextPageNum = 'hold';
              sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '刷新现场记录'));
              await sb.turns();
              // MINOR 2b: while displayTask is still mounted during list loading, FieldDetail owns the single 取消暂存编辑 escape button; FieldWorkspace does not render a duplicate one.
              assert(!sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '取消暂存编辑'), 'MINOR 2b: FieldWorkspace does not duplicate 取消暂存编辑 while FieldDetail is mounted');
              resolvePendingRead({
                meta: { snapshot_ref: tok('h') },
                data: {
                  scope: { plan_ref: planRef },
                  plan: { plan_ref: planRef, display_name: '正式计划', is_current_official: true, version: 1 },
                  tasks: [{ task_ref: taskRef, operation_ref: opRef }],
                  page: { number: 1, size: 20, total: 1, pages: 1 },
                  summary: {}, closed_out_batches: [],
                },
              });
              await sb.turns();

              cmdState.unconfirmed = true;
              renderFW();
              assert(guardMessages.slice(-3).some(g => g.dirty && g.message.includes('尚未确认')), 'E1: dirty guard uses unconfirmed message when command.unconfirmed');
              cmdState.unconfirmed = false;

              Object.assign(cmdState, { phase: 'done', intent: { kind: 'execution', action: 'create', ref: taskRef, input: { declared_operator: '' } },
                result: { result: 'committed', data: { machine_permissions_added: [] } } });
              cmdState.meta = { continueAfter: true, previousContext: { write_token: tok('1') }, taskRef, operationRef: opRef };
              nextPageNum = 1;
              renderFW();
              await sb.turns();
              assert.ok(detailProps.nextDraft && detailProps.nextDraft.continueAfter === true, 'E1: 确收后由 FieldWorkspace 自动收口，保留 command.meta.continueAfter 交给下一条');
              sb.ctx.ReactDOM.flushSync(() => root18.unmount());

              const feSb = createReact18Sandbox({});
              const Rfe = feSb.ctx.React;
              feSb.ctx.__wbStubs = {
                'WorkbenchTerms.js': { execution_states: {}, report_actions: {} },
                'WorkbenchFormat.js': { integerText: String, number: String, dateTime: String },
                'FieldControls.jsx': { Button: simpleControlsStub(Rfe).Button, ErrorBox: simpleControlsStub(Rfe).ErrorBox, Feedback: () => null },
                'ResourceControls.jsx': { focusFirstInvalid() {} },
                'FieldEditorFields.jsx': ({ first }) => Rfe.createElement('input', { ref: first }),
              };
              const feCompiled = compile({ sources: ['shared/contract/kit.js', 'shared/session/write-basis.js', 'FieldContract.js', 'FieldDraftModel.js', 'FieldEditor.jsx'].map(readSrc), check_combined: false });
              for (const out of feCompiled.outputs) vm.runInContext(out.code, feSb.ctx, { filename: out.path });
              const FDM = feSb.ctx.__wbRuntime.getModule('FieldDraftModel.js');
              const { FieldEditor } = feSb.ctx.__wbRuntime.getModule('FieldEditor.jsx');
              const { useWriteBasis } = feSb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
              const FieldEditorHost = ({ read, ...props }) => Rfe.createElement(FieldEditor, { ...props, basis: useWriteBasis(props.command.ledger, read) });
              const taskObj = { task_ref: taskRef, plan_ref: planRef, source: 'internal', execution: { closed_out_maintenance: false } };
              const recBase = {
                report_ref: ref(330), revision_ref: tok('1'), completed_quantity: '5',
                actual_start: '2026-10-10T08:00:00', actual_end: '2026-10-10T10:00:00', effective_processing_hours: '2',
                actual_machine_ref: ref(331), actual_operator_ref: ref(332), remark: '',
              };
              const localDraft = { ...recBase, actual_end: '2026-10-10T11:00:00', actual_machine_ref: ref(333), reason: '修正', declared_operator: '' };
              const freshDraft = { ...recBase, effective_processing_hours: '1.5', actual_operator_ref: ref(334), reason: '', declared_operator: '' };
              const merged = FDM.reconcile(localDraft, recBase, freshDraft, taskObj, recBase, 'correct');
              assert.equal(merged.draft.actual_end, '2026-10-10T10:00:00', 'E1: time/hours coupled group aligns actual_end to fresh on concurrent hours edit');
              assert.equal(merged.draft.effective_processing_hours, '1.5', 'E1: time/hours coupled group keeps fresh hours');
              assert.equal(merged.draft.actual_machine_ref, ref(331), 'E1: machine/operator coupled group aligns machine to fresh on concurrent operator edit');
              assert.equal(merged.draft.actual_operator_ref, ref(334), 'E1: machine/operator coupled group keeps fresh operator');
              assert.deepEqual(Array.from(merged.conflicts), ['实际起止时间与有效工时', '实际设备与实际人员'], 'E1: both coupled groups report conflict labels');

              const clears = [];
              const feEl = feSb.document.body.appendChild(feSb.document.createElement('div'));
              const feRoot = feSb.ctx.ReactDOM.createRoot(feEl);
              const makeTask = (wt, rev) => ({
                task_ref: taskRef, plan_ref: planRef, operation_ref: opRef, source: 'internal',
                execution: {
                  execution_state: 'started', known_completed_quantity: 5, closed_out_maintenance: false,
                  reports: [{ report_ref: ref(340), report_no: 'R-1', revision_ref: rev, recorded_against_task_ref: taskRef, actual_start: '2026-10-10T08:00:00', actual_end: rev === tok('a') ? '2026-10-10T10:00:00' : '2026-10-10T11:00:00' }],
                  write_context: { write_token: wt, capabilities: { create: true }, blocked_reasons: [] },
                },
              });
              const feCmd = commandStub({ phase: 'idle', busy: false, stale: false, unconfirmed: false, error: null, clearRejection: opts => clears.push(opts) });
              // 第二次读取是刷新详情读到的新响应：新写票 + 前序报工已更正。
              const firstTask = makeTask(tok('1'), tok('a')), refreshedTask = makeTask(tok('2'), tok('b'));
              const firstRead = { data: { task: firstTask } }, refreshedRead = { data: { task: refreshedTask } };
              const renderFE = (read) => feSb.ctx.ReactDOM.flushSync(() => feRoot.render(Rfe.createElement(FieldEditorHost, {
                read, task: read.data.task, record: null, action: 'create', command: feCmd, retained: null,
                onDraft() {}, onRefresh() {}, onClose() {},
              })));
              renderFE(firstRead);
              // 用首读写票提交被明确判过期：会话登记所发写票并进入过期拒绝态。
              Object.assign(feCmd, { phase: 'rejected', stale: true });
              feCmd.ledger.reject(tok('1'));
              renderFE(firstRead);
              renderFE(refreshedRead);
              await feSb.turns();
              assert.equal(clears.length, 0, 'E1: correcting previous report revision_ref blocks silent write_token swap');
              const acceptBtn = feSb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '采用最新任务资料继续编辑');
              assert.ok(acceptBtn && !acceptBtn.disabled, 'E1: previous report revision_ref change requires explicit acceptLatestRecord');
              feSb.click(acceptBtn);
              await feSb.turns();
              assert(feEl.textContent.includes('前序有效报工已更新'), 'E1: accepting after previous report change alerts user to recheck start/end times');
              feSb.ctx.ReactDOM.flushSync(() => feRoot.unmount());
            }
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err); process.exit(1); });
        """
    )
    assert report["ok"] is True


def test_resource_and_outsourcing_typed_dto_rendering_contracts():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');

        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const files = [
          'shared/contract/kit.js',
          'WorkbenchFormat.js',
          'CalendarContract.js',
          'ResourceMetrics.jsx',
          'ResourceDetailRelations.jsx',
          'ResourceCatalogModel.js',
          'ResourceCatalogEditor.jsx',
          'ResourceTables.jsx',
          'OutsourcingControls.jsx',
        ];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        let relationResults = {};
        const React = {
          Fragment: 'fragment',
          createElement(type, props, ...children) {
            const flat = children.flat(Infinity);
            return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
          },
          useState(init) { return [typeof init === 'function' ? init() : init, () => {}]; },
          useRef(v) { return { current: v }; },
          useMemo(fn) { return fn(); },
          useCallback(fn) { return fn; },
          useEffect() {},
          useId() { return ':r0:'; },
        };

        const w = vm.createContext({
          console, Object, Array, String, Number, Boolean, JSON, Map, Set, Date, Math, RegExp, Error, TypeError,
          AbortController,
          React,
          __wbStubs: {
            'resource-contract.js': {
              codeLabel: () => '工种编号',
              nameLabel: () => '名称',
              resourceName: (kind, category) => kind === 'op_type' ? (category === 'internal' ? '自制工种' : '外协工种') : kind === 'machine' ? '设备' : '人员',
              fieldValue: (_kind, _key, val) => val === 'merged' ? '合并设置' : '未填写',
              listBlocked: () => '',
            },
            'ResourceTableHeader.jsx': ({ column }) => column.title,
            'shared/session/query.js': { useQuery: (_load, deps) => ({ loading: false, error: null, result: relationResults[deps[1].relation] }) },
            'resource-api.js': { forNamespace: () => ({ relations: async (_ref, scope) => relationResults[scope.relation] }) },
            'ResourceControls.jsx': {
              Button: 'button', Icon: 'icon', Issues: () => null, Status: () => null,
              EmptyState: 'empty', Pager: 'pager', Field: 'field', FieldCell: 'field-cell', Modal: 'modal', ErrorBox: 'error',
              focusFirstInvalid: () => false,
            },
            'WorkPeriodFields.jsx': () => null,
            'OutsourcingContract.js': { fields: [], labels: {}, states: {} },
            'WorkbenchTerms.js': { outcomes: { done: String } },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g', confirmLeave: async () => true },
          },
        });
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });

        const expand = node => {
          if (!node || typeof node !== 'object') return node;
          if (Array.isArray(node)) return node.map(expand);
          if (typeof node.type === 'function') return expand(node.type(node.props || {}));
          const children = node.props && node.props.children !== undefined ? expand(node.props.children) : undefined;
          return { ...node, props: { ...(node.props || {}), children } };
        };
        const text = node => {
          if (Array.isArray(node)) return node.map(text).join('');
          if (!node || typeof node !== 'object') return node == null || typeof node === 'boolean' ? '' : String(node);
          return text(node.props && node.props.children);
        };
        const all = node => {
          if (Array.isArray(node)) return node.flatMap(all);
          return node && typeof node === 'object' ? [node, ...all(node.props && node.props.children)] : [];
        };

        // OD-3: ResourceMetrics 未读取态、物料计数（物料没有低库存口径，只有三张卡）与设备组数；列数随这一类的卡数。
        const { ResourceMetrics } = w.__wbRuntime.getModule('ResourceMetrics.jsx');
        const unloaded = expand(ResourceMetrics({ node: 'material', data: null }));
        const unloadedCards = all(unloaded).filter(n => n.props && n.props.className === 'stat wb-metric');
        assert.deepEqual(unloadedCards.map(c => text(c.props.children[1])), ['未读取', '未读取', '未读取']);
        assert.deepEqual(unloadedCards.map(c => c.props['data-tone']), ['neutral', 'neutral', 'neutral']);
        assert.equal(unloaded.props.style['--wb-columns'], 3);

        const materialLoaded = expand(ResourceMetrics({
          node: 'material',
          data: { metrics: { scope: 'filtered', counts: { total: 4, active: 3, inactive: 1 }, basis: {} } },
        }));
        const materialCards = all(materialLoaded).filter(n => n.props && n.props.className === 'stat wb-metric');
        assert.deepEqual(materialCards.map(c => text(c.props.children[1])), ['4', '3', '1']);
        assert.deepEqual(materialCards.map(c => c.props['data-tone']), ['primary', 'ok', 'neutral']);

        const machineLoaded = expand(ResourceMetrics({
          node: 'machine',
          data: { metrics: { scope: 'filtered', counts: { total: 5, active: 3, maintain: 1, groups: 2 }, basis: { groups: '筛选范围内设备实际绑定的不同设备组数。' } } },
        }));
        const machineCards = all(machineLoaded).filter(n => n.props && n.props.className === 'stat wb-metric');
        assert.deepEqual(machineCards.map(c => text(c.props.children[0])), ['设备总数', '可用', '停机', '已关联设备组']);
        assert.deepEqual(machineCards.map(c => text(c.props.children[1])), ['5', '3', '1', '2']);
        assert.equal(machineCards[3].props.title, '筛选范围内设备实际绑定的不同设备组数。');
        assert.equal(machineLoaded.props.style['--wb-columns'], 4);

        // OD-4: ResourceDetailRelations renders non-negative auth count and boolean qualification_matches directly
        const { ResourceDetailRelations } = w.__wbRuntime.getModule('ResourceDetailRelations.jsx');
        const parentRef = '0'.repeat(48);
        relationResults = {
          machines: {
            warnings: [],
            meta: { snapshot_ref: 's'.repeat(32) },
            data: {
              parent_ref: parentRef,
              parent_kind: 'op_type',
              relation: 'machines',
              basis: { code: 'machine_op_type_binding', message: '与此工种关联的全部设备，含停机和停用的设备。' },
              page: { number: 1, size: 5, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] },
              entities: [
                {
                  kind: 'machine', ref: 'a'.repeat(48), business_code: 'M-1', label: '数控车床 1', status: 'active',
                  fields: { remark: null, category: '车削', relation_source: 'op_type_binding', relation_source_label: '设备实际工种绑定' },
                  issues: [], write_context: null,
                },
                {
                  kind: 'machine', ref: 'b'.repeat(48), business_code: 'M-2', label: '数控车床 2', status: 'active',
                  fields: { remark: null, category: '车削', relation_source: 'op_type_binding', relation_source_label: '设备实际工种绑定' },
                  issues: [], write_context: null,
                },
              ],
            },
          },
          operators: {
            warnings: [],
            meta: { snapshot_ref: 's'.repeat(32) },
            data: {
              parent_ref: parentRef,
              parent_kind: 'op_type',
              relation: 'operators',
              basis: { code: 'recorded_skills_and_machine_authorizations', message: '与此工种关联的技能人员及设备授权人员，包含停用和资格待核对的人员。' },
              page: { number: 1, size: 5, total: 2, pages: 1, sort: [{ field: 'business_code', direction: 'asc' }] },
              entities: [
                {
                  kind: 'operator', ref: '1'.repeat(48), business_code: 'OP-1', label: '张三', status: 'active',
                  fields: {
                    remark: null, relation_source: 'skill', relation_source_label: '工种技能记录',
                    skill_registered: true, skills_declared: true, explicit_declaration: true,
                    skill_level: 'normal', skill_is_primary: 'yes',
                    machine_authorization_count: 0, matching_machine_authorization_count: 0, enabled_matching_machine_authorization_count: 0,
                    qualification_basis: 'explicit_match', qualification_matches: true,
                  },
                  issues: [
                    { code: 'qualification_scope', message: '匹配授权数包含停机和停用的设备。' },
                    { code: 'matching_machine_authorization_missing', message: '请为该人员设置此工种设备的操作授权。' },
                  ],
                  write_context: null,
                },
                {
                  kind: 'operator', ref: '2'.repeat(48), business_code: 'OP-2', label: '李四', status: 'active',
                  fields: {
                    remark: null, relation_source: 'machine_authorization', relation_source_label: '匹配设备的操作授权',
                    skill_registered: false, skills_declared: true, explicit_declaration: true,
                    skill_level: null, skill_is_primary: null,
                    machine_authorization_count: 2, matching_machine_authorization_count: 2, enabled_matching_machine_authorization_count: 2,
                    qualification_basis: 'explicit_mismatch', qualification_matches: false,
                  },
                  issues: [
                    { code: 'qualification_scope', message: '匹配授权数包含停机和停用的设备。' },
                    { code: 'operator_skill_not_qualified', message: '请为该人员登记此工种的技能。' },
                  ],
                  write_context: null,
                },
              ],
            },
          },
        };
        const relTree = expand(ResourceDetailRelations({
          entity: { ref: parentRef, fields: { category: 'internal' }, availability: { machines: 2, operators: 0 } },
          onOpen() {},
        }));
        const relText = text(relTree);
        assert(relText.includes('当前可用数量：设备 2 台 · 人员 0 人'));
        assert(relText.includes('M-1 · 数控车床 1设备实际工种绑定'));
        assert(relText.includes('M-2 · 数控车床 2设备实际工种绑定'));
        assert(relText.includes('匹配设备授权 0 项 · 工种资格匹配'));
        assert(relText.includes('匹配设备授权 2 项 · 工种资格不匹配'));

        // OD-5: ResourceCatalogModel.memberCount and ResourceCatalogEditor.Facts return integer count directly
        const M = w.__wbRuntime.getModule('ResourceCatalogModel.js');
        const { Facts } = w.__wbRuntime.getModule('ResourceCatalogEditor.jsx');
        const groupEntity = {
          ref: '3'.repeat(48), business_code: 'G1', label: '车床组', status: 'active',
          fields: { remark: null }, relationships: { machine_count: 0 },
        };
        const shiftEntity = {
          ref: '4'.repeat(48), business_code: 'S1', label: '白班', status: 'active',
          fields: {
            anchor_date: '2026-10-01', cycle_days: 1,
            pattern: [{ day_offset: 0, is_rest: false, periods: [{ start: '08:30', end: '17:30', day_offset: 0 }] }],
            remark: '默认',
          },
          relationships: { operator_count: 5 },
        };
        assert.equal(M.memberCount('machine_group', groupEntity), 0);
        assert.equal(M.memberCount('shift_profile', shiftEntity), 5);
        assert(text(expand(Facts({ kind: 'machine_group', entity: groupEntity }))).includes('已关联设备：0'));
        const shiftFactsText = text(expand(Facts({ kind: 'shift_profile', entity: shiftEntity })));
        assert(shiftFactsText.includes('已关联人员：5'));
        assert(shiftFactsText.includes('08:30–17:30'));

        // OD-19: OutsourcingControls.value handles string | null directly
        const { value } = w.__wbRuntime.getModule('OutsourcingControls.jsx');
        assert.equal(value(null), '未填写');
        assert.equal(value(''), '未填写');
        assert.equal(value('OP-10'), 'OP-10');

        // R8 OD-3: ResourceTables renders op_type columns directly from explicit 'internal' / 'external' category
        const { ResourceTables } = w.__wbRuntime.getModule('ResourceTables.jsx');
        const intTable = expand(ResourceTables({
          selected: ['5'.repeat(48)],
          kind: 'op_type', category: 'internal', scope: { query: '', column_filters: {} }, matchingCount: 1,
          entities: [{
            ref: '5'.repeat(48), business_code: 'T-INT', label: '车削',
            fields: { category: 'internal', default_merge_mode: null, remark: '三班制' },
            availability: { machines: 3, operators: 4 }, issues: [],
            write_context: { capabilities: { 'op_type.delete': true }, blocked_reasons: [] },
          }],
          onSelect() {}, onOpen() {}, onDelete() {}, onSort() {}, onColumnFilter() {},
        }));
        const extTable = expand(ResourceTables({
          kind: 'op_type', category: 'external', scope: { query: '', column_filters: {} }, matchingCount: 1,
          entities: [{
            ref: '6'.repeat(48), business_code: 'T-EXT', label: '电镀',
            fields: { category: 'external', default_merge_mode: 'merged', remark: null },
            issues: [],
            write_context: { capabilities: { 'op_type.delete': true }, blocked_reasons: [] },
          }],
          onSelect() {}, onOpen() {}, onDelete() {}, onSort() {}, onColumnFilter() {},
        }));
        for (const [table, checked] of [[intTable, true], [extTable, false]]) {
          const row = all(table).find(n => n.type === 'tr' && all(n).some(i => i.props['aria-label']?.startsWith('选择 T-')));
          assert(row);
          assert.equal(row.props['data-selected'], checked);
        }
        assert(text(intTable).includes('自制工种列表') && text(intTable).includes('可用设备') && text(intTable).includes('产能备注'));
        assert(text(extTable).includes('外协工种列表') && text(extTable).includes('默认周期规则') && text(extTable).includes('合并设置'));

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True



def test_process_route_draft_serialize_matches_python38_isspace_and_explicit_route_roundtrip():
    single_line_codepoints = [cp for cp in PYTHON38_ISSPACE_CODEPOINTS if cp not in (10, 13)]
    assert len(single_line_codepoints) == 27
    all_codepoints_json = json.dumps(list(PYTHON38_ISSPACE_CODEPOINTS))
    single_line_json = json.dumps(single_line_codepoints)
    script = (
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');

        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const files = ['shared/contract/kit.js', 'ProcessRouteDraft.js'];
        const compiled = compile({
          sources: files.map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });
        const w = vm.createContext({ window: {}, Object, Array, String, RegExp, Map, Set, Error });
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });
        const Kit = w.__wbRuntime.getModule('shared/contract/kit.js');
        const Draft = w.__wbRuntime.getModule('ProcessRouteDraft.js');

        assert.equal(Draft.serialize([{ seq: '10', op_type_name: '\u0085车削\u0085' }]), '10: "\u0085车削\u0085"');
        assert.equal(Draft.serialize([{ seq: '\u0085', op_type_name: '\u0085' }]), '');
        assert.equal(Draft.serialize([{ seq: '10\u00a0', op_type_name: '5轴铣' }]), '10: 5轴铣');

        for (const cp of __ALL_CODEPOINTS__) {
          const ch = String.fromCodePoint(cp);
          assert.equal(Kit.isBlankPySpace(ch), true);
          assert.equal(Kit.trimPySpace(ch + '10' + ch), '10');
          assert.equal(Kit.hasSurroundingPySpace(ch + '10'), true);
          assert.equal(Kit.hasSurroundingPySpace('10' + ch), true);
          assert.equal(Draft.serialize([{ seq: ch, op_type_name: ch }]), '');
        }
        assert.equal(Kit.isBlankPySpace('\u200b'), false);
        assert.equal(Kit.trimPySpace('\u200b10\u200b'), '\u200b10\u200b');
        assert.equal(Kit.hasSurroundingPySpace('\u200b10\u200b'), false);
        assert.equal(Kit.hasSurroundingPySpace('10 20'), false);

        const codepoints = __SINGLE_LINE_CODEPOINTS__;
        const serializedByCp = {};
        for (const cp of codepoints) {
          const ch = String.fromCodePoint(cp);
          serializedByCp[String(cp)] = [
            Draft.serialize([{ seq: '10', op_type_name: ch + '车削' }]),
            Draft.serialize([{ seq: '10', op_type_name: '车削' + ch }]),
            Draft.serialize([{ seq: '10', op_type_name: ch + '车削' + ch }]),
          ];
        }
        const nonSpace = Draft.serialize([{ seq: '10', op_type_name: '\u200b车削\u200b' }]);
        const lineSafeJson = JSON.stringify({ serializedByCp, nonSpace }).replace(
          /[\x1c-\x1f\x85\u2028\u2029]/g,
          ch => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')
        );
        console.log(lineSafeJson);
        """
        .replace("__ALL_CODEPOINTS__", all_codepoints_json)
        .replace("__SINGLE_LINE_CODEPOINTS__", single_line_json)
    )
    report = _run_node(script)
    assert report["nonSpace"] == '10: \u200b车削\u200b'
    assert report["nonSpace"] == serialize_route_rows([("10", "\u200b车削\u200b")])
    assert parse_explicit_route(report["nonSpace"]) == [("10", "\u200b车削\u200b")]

    for cp in single_line_codepoints:
        ch = chr(cp)
        cases = (f"{ch}车削", f"车削{ch}", f"{ch}车削{ch}")
        actual_list = report["serializedByCp"][str(cp)]
        for name, actual in zip(cases, actual_list):
            assert actual == serialize_route_rows([("10", name)])
            assert parse_explicit_route(actual) == [("10", name)]


def test_r10_route_rows_mode_switch_and_report_whitespace_contracts():
    css_text = (ROOT / "static/workbench/app/workbench.css").read_text(encoding="utf-8")
    assert ".rw-workbench .wb-table td {white-space:pre-wrap!important;" in css_text
    assert ".rw-workbench .wb-table td {white-space:normal" not in css_text
    assert ".rw-detail .wb-detail-heading h2 {white-space:pre-wrap;}" in css_text
    assert ".rw-workbench .rw-record-evidence :is(summary, p) {white-space:pre-wrap;}" in css_text
    assert ".er-resource-hours .er-resource-name { white-space:pre-wrap;" in css_text

    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = rel => ({ path: rel, code: fs.readFileSync(path.join(appDir, rel), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = ch => ch.repeat(32);

        function createMinimalDocument() {
          const listeners = new Map();
          const listenersOf = t => listeners.get(t) || listeners.set(t, new Set()).get(t);
          const doc = {
            nodeType: 9, nodeName: '#document',
            addEventListener: (t, fn) => listenersOf(t).add(fn),
            removeEventListener: (t, fn) => listenersOf(t).delete(fn),
            querySelector: () => null,
          };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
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
              this.childNodes.splice(this.childNodes.indexOf(child), 1);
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
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } }, namespaceURI: ns, _disabled: false, _value: '', clientWidth: 1000, clientHeight: 480, scrollLeft: 0, scrollTop: 0 });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get className() { return this.attributes.class || ''; }
            set className(v) { this.setAttribute('class', v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get value() { return this._value; }
            set value(v) { this._value = v == null ? '' : String(v); }
            get options() { return this.findAll(n => n.tagName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            hasAttribute(n) { return n in this.attributes; }
            addEventListener(t, fn) { if (!this._l) this._l = new Map(); if (!this._l.has(t)) this._l.set(t, new Set()); this._l.get(t).add(fn); }
            removeEventListener(t, fn) { if (this._l && this._l.has(t)) this._l.get(t).delete(fn); }
            focus() { doc.activeElement = this; }
            scrollIntoView() {}
            getClientRects() { return [{ width: 100, height: 24 }]; }
            getBoundingClientRect() { return { top: 0, left: 0, width: 1000, height: 480, right: 1000, bottom: 480 }; }
            closest(sel) {
              const cls = sel && sel.startsWith('.') ? sel.slice(1) : null;
              for (let at = this; at && at.nodeType === 1; at = at.parentNode) {
                if (cls && String(at.className || '').split(/\s+/).includes(cls)) return at;
                if (!cls && sel && at.tagName === sel.toUpperCase()) return at;
              }
              return null;
            }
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
          doc.activeElement = doc.body;
          doc.createElement = tag => new Element(tag);
          doc.createElementNS = (ns, tag) => new Element(tag, ns);
          doc.createTextNode = text => Object.assign(new Node(3, '#text'), { nodeValue: String(text) });
          doc.createComment = text => Object.assign(new Node(8, '#comment'), { nodeValue: String(text) });
          doc.contains = node => doc.documentElement.contains(node);
          doc.find = pred => doc.body.find(pred);
          doc.findAll = pred => doc.body.findAll(pred);
          return doc;
        }

        function createReact18Sandbox(stubs = {}) {
          const doc = createMinimalDocument();
          const ctx = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, Intl, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
            DOMException, AbortController, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            MessageChannel, performance, HTMLIFrameElement: class {},
            ResizeObserver: class { observe() {} disconnect() {} },
            innerHeight: 900, matchMedia: () => ({ matches: false }),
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
          const change = (el, event) => ctx.ReactDOM.flushSync(() => handlers(el).onChange(event));
          const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
          return { ctx, document: doc, click, change, turns };
        }

        function controlsStub(R) {
          return {
            Button: ({ children, onClick, disabled, busy, reason, className, ...rest }) =>
              R.createElement('button', { type: rest.type || 'button', 'aria-label': rest['aria-label'], disabled: Boolean(disabled || busy || reason), className, onClick }, children),
            Modal: ({ title, children, footer, onClose }) =>
              R.createElement('div', { 'data-modal': title },
                R.createElement('button', { type: 'button', onClick: () => onClose && onClose() }, '关闭'),
                children,
                R.createElement('div', null, footer)),
            ErrorBox: ({ error }) => error ? R.createElement('div', { role: 'alert' }, error.message) : null,
            Issues: () => null,
            Icon: () => null,
            Pager: () => null,
            Search: () => null,
            EmptyState: ({ title }) => R.createElement('div', null, title),
            Page: () => null,
          };
        }

        // 1) MAJOR-1: ProcessRouteEntry rows -> text switch & acceptLatest send { mode: 'rows', ... } via previewBody, keeping single op '10: 5轴铣'
        {
          const partRef = ref(77);
          const previewCalls = [];
          const sb = createReact18Sandbox({});
          const R = sb.ctx.React;
          sb.ctx.__wbStubs = {
            'ProcessAPI.js': {
              routePreview: async (_ref, body) => {
                previewCalls.push(JSON.parse(JSON.stringify(body)));
                const ops = body.mode === 'rows'
                  ? body.rows.map(r => ({ sequence: r.seq, op_type_name: r.op_type_name, op_type_ref: null, source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '测试', issues: [] }))
                  : [{ sequence: 10, op_type_name: '5轴铣', op_type_ref: null, source_suggestion: 'internal', supplier_label: null, external_days: null, basis: '测试', issues: [] }];
                return {
                  data: {
                    part_ref: partRef,
                    mode: body.mode,
                    operations: ops,
                    diagnostics: [],
                    affected_groups: [],
                    can_confirm_route: true,
                    counts: { operations: ops.length, recognized: 0, unknown: ops.length },
                    normalized_input: '10: 5轴铣',
                    baseline: { operation_count: 0, external_group_count: 0, has_published_template: false },
                    changes: { added: [10], removed: [], retained: [], text_corrected: [], same_sequence_changed: [] },
                    write_context: { write_token: tok('w'), capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
                  },
                  meta: { source: 'production' },
                  warnings: [],
                };
              },
            },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } } }) }) },
            'ResourceControls.jsx': controlsStub(R),
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchGuards.js': { confirmLeave: async () => true },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'ResourceForms.jsx': { Feedback: () => null },
          };
          const compiled = compile({
            sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'resource-contract.js', 'shared/session/query.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/write-basis.js', 'ProcessRouteDraft.js', 'ProcessContract.js', 'ProcessStageEditor.jsx', 'ProcessRouteEntry.jsx'].map(readSrc),
            check_combined: false,
          });
          for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
          const Draft = sb.ctx.__wbRuntime.getModule('ProcessRouteDraft.js');
          const PC = sb.ctx.__wbRuntime.getModule('ProcessContract.js');
          const Terms = sb.ctx.__wbRuntime.getModule('WorkbenchTerms.js').default;
          const { ProcessRouteEntry } = sb.ctx.__wbRuntime.getModule('ProcessRouteEntry.jsx');

          assert.equal(Draft.serialize([{ seq: '10\u00a0', op_type_name: '5轴铣' }]), '10: 5轴铣');
          assert.deepEqual(
            JSON.parse(JSON.stringify(PC.previewBody('rows', '', [{ seq: '10\u00a0', op_type_name: '5轴铣' }], tok('1')))),
            { mode: 'rows', rows: [{ seq: 10, op_type_name: '5轴铣' }], snapshot_ref: tok('1') },
          );
          assert.deepEqual(
            JSON.parse(JSON.stringify(PC.previewBody('rows', '', [{ seq: '\u008510\u0085', op_type_name: '5轴铣' }]))),
            { mode: 'rows', rows: [{ seq: 10, op_type_name: '5轴铣' }] },
          );

          const makePart = (snap, ops) => ({
            meta: { source: 'production', snapshot_ref: snap },
            data: {
              ref: partRef, business_code: 'P-77', label: '测试件', fields: { route_raw: '' },
              operations: ops, external_groups: [],
              workflow: { stage: 'route', ready: false, route: { state: 'missing', confirmed_at: null }, source: { state: 'locked', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
            },
          });

          const el = sb.document.body.appendChild(sb.document.createElement('div'));
          const root18 = sb.ctx.ReactDOM.createRoot(el);
          const cmd = commandStub({ phase: 'idle', busy: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, stale: false, revoked: false, error: null, abandon() {}, clearRejection() {}, runRefresh: fn => fn() });
          // 宿主（ProcessDetail）持有零件详情读取，刷新成功即向它发布。
          const { useWriteBasis } = sb.ctx.__wbRuntime.getModule('shared/session/write-basis.js');
          const entryInit = makePart(tok('1'), []);
          const entryFresh = makePart(tok('2'), [{ ref: ref(78), sequence: 20, label: '精磨', status: 'active', source: 'internal', op_type_ref: null, op_type_label: '精磨', supplier_ref: null, supplier_label: null, external_group_ref: null, setup_hours: null, unit_hours: null, external_days: null, confirmation: { source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'unconfirmed', confirmed_at: null } } }]);
          let entryBasis = null;
          const EntryHost = props => { entryBasis = useWriteBasis(props.command.ledger, entryInit); return R.createElement(ProcessRouteEntry, { ...props, basis: entryBasis }); };
          sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(EntryHost, {
            command: cmd, guardOwner: 'r10-g', active: true, disabled: false,
            reloadingPart: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, subjectRetired: false,
            onClose() {}, onDirty() {},
            onReloadPart: async () => ({ fresh: entryFresh, commit: () => { entryBasis.publish(entryFresh); return true; } }),
          })));

          // Blank text with Python 3.8 NEL (\u0085) switches directly to rows without routePreview
          sb.change(sb.document.find(n => n.tagName === 'TEXTAREA'), { target: { value: '\u0085\u00a0' } });
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '逐行表格'));
          await sb.turns();
          assert.equal(previewCalls.length, 0);

          // Enter seq '10\u00a0' + op_type_name '5轴铣' in rows mode, then switch to text mode
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '第 1 行工序号'), { target: { value: '10\u00a0' } });
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '第 1 行工种'), { target: { value: '5轴铣' } });
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '整条录入'));
          await sb.turns();

          assert.deepEqual(previewCalls, [{ mode: 'rows', rows: [{ seq: 10, op_type_name: '5轴铣' }], snapshot_ref: tok('1') }]);
          const textarea = sb.document.find(n => n.tagName === 'TEXTAREA');
          assert(textarea, 'switched to text mode');
          assert.equal(textarea.value, '10: 5轴铣');

          // Switch back to rows, re-enter '10\u00a0', refresh latest (op 20), and verify acceptLatest also sends mode: 'rows'
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '逐行表格'));
          await sb.turns();
          sb.change(sb.document.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '第 1 行工序号'), { target: { value: '10\u00a0' } });
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === Terms.refresh_latest));
          await sb.turns();
          sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === Terms.accept_latest));
          await sb.turns();
          assert.deepEqual(previewCalls.at(-1), { mode: 'rows', rows: [{ seq: 10, op_type_name: '5轴铣' }], snapshot_ref: tok('2') });
          assert.deepEqual(
            sb.document.findAll(n => n.tagName === 'INPUT' && (n.attributes['aria-label'] || '').endsWith('行工种')).map(n => n.value),
            ['5轴铣', '精磨'],
          );
          sb.ctx.ReactDOM.flushSync(() => root18.unmount());
        }

        // 2) MIN-1: ReportTable & ReportDetail preserve 'OP-PAD /  A ' consecutive and trailing spaces verbatim
        {
          const opRef = ref(88);
          const references = [];
          const sb = createReact18Sandbox({});
          const R = sb.ctx.React;
          const ctl = controlsStub(R);
          sb.ctx.__wbStubs = {
            'ReportControls.jsx': ctl,
            'ResourceControls.jsx': ctl,
            'WorkbenchReferences.jsx': { WorkbenchReference: ({ entries }) => { references.push(entries); return null; } },
            'ReportAPI.js': {
              detail: async () => ({
                meta: { snapshot_ref: tok('r'), as_of: '2026-10-12T12:00:00' },
                data: {
                  detail: {
                    operation: {
                      operation_ref: opRef, batch_label: 'B-01', operation_label: '10 · OP-PAD /  A ',
                      execution_label: '已完成', confirmed_finish: '2026-10-12T11:30:00',
                      known_completed_quantity: 10, unknown_record_count: 0,
                      effective_processing_hours: 3.5, known_effective_processing_hours: 3.5,
                      production_report_count: 1, remaining_quantity: 0, data_gaps: [],
                    },
                    records: [{
                      record_kind: 'production_report', record_kind_label: '逐次报工', projection_index: 0,
                      report_ref: ref(89), report_no: 'RP-1',
                      actual_start: '2026-10-12T07:59:55', actual_end: '2026-10-12T11:30:00',
                      event_time: '2026-10-12T11:30:00', recorded_at: '2026-10-12T11:31:00',
                      completed_quantity: 10, effective_processing_hours: 3.5,
                      machine_label: 'M-1', operator_label: 'OP-PAD /  A ', remark: '备注  B ',
                      local_operator: '甲  乙 ', declared_operator: 'OP-PAD /  A ', source: 'manual',
                      // 新增一次（结束时间待补）、更正一次：更正前后各项写法与报工导出同字。
                      correction_history: [
                        { revision_ref: ref(90), previous_revision_ref: null, action: 'create', before: null, reason: null,
                          local_operator: '甲  乙 ', declared_operator: null, recorded_at: '2026-10-12T11:31:00', receipt_ref: tok('c'),
                          after: { actual_start: '2026-10-12T08:00:00', actual_end: null, completed_quantity: 10,
                            effective_processing_hours: 1.2345, actual_machine_ref: ref(91), actual_operator_ref: ref(92), remark: '' } },
                        { revision_ref: ref(93), previous_revision_ref: ref(90), action: 'correct', reason: '按工单更正',
                          local_operator: '甲  乙 ', declared_operator: null, recorded_at: '2026-10-12T11:40:00', receipt_ref: tok('d'),
                          before: { actual_start: '2026-10-12T08:00:00', actual_end: null, completed_quantity: 10,
                            effective_processing_hours: 1.2345, actual_machine_ref: ref(91), actual_operator_ref: ref(92), remark: '' },
                          after: { actual_start: '2026-10-12T07:59:55', actual_end: '2026-10-12T11:30:00', completed_quantity: 10,
                            effective_processing_hours: 3.5, actual_machine_ref: ref(94), actual_operator_ref: ref(92), remark: '备注  B ' } },
                      ],
                    }],
                  },
                },
              }),
            },
          };
          const compiled = compile({
            sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'shared/session/query.js', 'shared/ui/Metric.jsx', 'ReportEvidence.jsx', 'WorkbenchDetailPanel.jsx', 'ArrangementExecutor.js', 'ReportTable.jsx', 'ReportDetail.jsx'].map(readSrc),
            check_combined: false,
          });
          for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
          const { Table } = sb.ctx.__wbRuntime.getModule('ReportTable.jsx');
          const { ReportDetail } = sb.ctx.__wbRuntime.getModule('ReportDetail.jsx');

          const pageShell = sb.document.body.appendChild(sb.document.createElement('main'));
          pageShell.className = 'page-content';
          const host = pageShell.appendChild(sb.document.createElement('div'));
          host.className = 'rw-workbench';
          const root18 = sb.ctx.ReactDOM.createRoot(host);
          sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(R.Fragment, null,
            R.createElement(Table, {
              title: '工序交付统计', primary: true,
              data: {
                topic: 'delivery',
                summary: { operations: 1, reported_operations: 1, unreported: 0 },
                rows: [{
                  operation_ref: opRef, batch_label: 'B-01', operation_label: '10 · OP-PAD /  A ',
                  planned_start: '2026-10-12T08:00:00', planned_end: '2026-10-12T12:00:00',
                  actual_start: '2026-10-12T08:00:00', confirmed_finish: '2026-10-12T11:30:00',
                  execution_label: '已完成', complete: true, finish_late: false, late_open: false,
                  unclosed: false, due: true, finish_deviation_minutes: -30,
                  known_completed_quantity: 10, unknown_record_count: 0,
                  effective_processing_hours: 3.5, known_effective_processing_hours: 3.5,
                }],
              },
            }),
            // 数据完整性专题的“数据缺口”取报表行交出的展示格：有报工且核过没有缺项写“无”，有缺项用“；”连接，
            // 零报工又没有具体原因留空，与报表导出同一格同字；页面不再自己由缺口列表推这一格。
            R.createElement(Table, {
              title: '数据完整性',
              data: {
                topic: 'quality',
                summary: { operations: 3, production_reports: 3 },
                rows: [
                  { operation_ref: ref(95), batch_label: 'B-02', operation_label: '20 · 磨', execution_label: '已完成', complete: true,
                    finish_late: false, late_open: false, production_report_count: 1, data_gaps: [], data_gaps_text: '无' },
                  { operation_ref: ref(96), batch_label: 'B-03', operation_label: '30 · 检', execution_label: '已完成', complete: true,
                    finish_late: false, late_open: false, production_report_count: 2,
                    data_gaps: ['这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。', '已报的累计完工数量超过了这道工序的目标数量，旧完工记录仍然保留，请核对数量。'],
                    data_gaps_text: '这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。；已报的累计完工数量超过了这道工序的目标数量，旧完工记录仍然保留，请核对数量。' },
                  { operation_ref: ref(97), batch_label: 'B-04', operation_label: '40 · 装', execution_label: '未开工', complete: false,
                    finish_late: false, late_open: false, production_report_count: 0, data_gaps: [], data_gaps_text: '' },
                ],
              },
            }),
            // 报工记录表里一笔只报了数量 0 的报工：0 是值，其余没填的项写“未填写”（设备、人员的“未填写”由报表行交出）。
            R.createElement(Table, {
              title: '报工记录明细',
              data: {
                topic: 'records',
                summary: { operations: 1, production_reports: 1 },
                rows: [{
                  operation_ref: ref(98), batch_label: 'B-05', operation_label: '50 · 洗', record_kind: 'production_report', record_kind_label: '逐次报工',
                  projection_index: 0, report_ref: ref(99), report_no: 'RP-5', actual_start: null, actual_end: null, event_time: null,
                  completed_quantity: 0, effective_processing_hours: null, machine_ref: null, machine_label: '未填写', operator_ref: null,
                  operator_label: '未填写', remark: '',
                }],
              },
            }),
            R.createElement(ReportDetail, {
              operationRef: opRef, input: { source: 'production' }, busy: false,
              view: { page: 1, size: 10 }, onView() {}, onClose() {}, onOpenOperation() {},
            }),
          )));
          await sb.turns();

          const primaryTable = host.find(n => n.className && n.className.includes('rw-primary-table'));
          const detailAside = host.find(n => n.tagName === 'ASIDE' && n.className.includes('rw-detail'));
          assert(primaryTable.findAll(n => n.tagName === 'TD').some(n => n.textContent.includes('10 · OP-PAD /  A ')), 'ReportTable primary td preserves OP-PAD /  A ');
          assert(detailAside.findAll(n => n.tagName === 'TD').some(n => n.textContent.includes('OP-PAD /  A ') && !n.textContent.includes('10 ·')), 'ReportDetail inner table td preserves OP-PAD /  A ');
          const evidence = detailAside.find(n => n.className && n.className.includes('rw-record-evidence'));
          assert(evidence && evidence.textContent.includes('OP-PAD /  A ') && evidence.textContent.includes('甲  乙 '), 'ReportEvidence preserves consecutive and trailing spaces');
          const heading = detailAside
            .find(n => n.className.includes('wb-detail-heading'))
            .find(n => n.tagName === 'H2');
          assert.equal(heading.textContent, 'B-01 · 10 · OP-PAD /  A ');
          assert(references.some(entries => entries['报工来源'] === '手工填写'), '报工来源取词表的中文叫法');
          assert(!references.some(entries => entries['报工来源'] === 'manual'), '报工来源不外显原码');
          const cells = row => row.findAll(n => n.tagName === 'TD').map(n => n.textContent);
          const bodyRows = table => table.findAll(n => n.tagName === 'TR' && n.parentNode.tagName === 'TBODY').map(cells);
          const qualityTable = host.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '数据完整性');
          assert.deepEqual(bodyRows(qualityTable).map(row => row[3]), ['无',
            '这条逐次报工还有必填项没填，系统按记录不完整处理，请补齐。；已报的累计完工数量超过了这道工序的目标数量，旧完工记录仍然保留，请核对数量。', ''],
            '数据缺口：核过没有缺项写“无”，有缺项用“；”连接，零报工无原因留空');
          const recordsTable = host.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '报工记录明细');
          assert.deepEqual(bodyRows(recordsTable)[0].slice(2), ['未填写未填写', '0', '未填写', '未填写未填写', '未填写'],
            '报工记录：没填的时刻、工时、备注写“未填写”，数量 0 照写');
          // 报工更正前后的值与报工导出同字：时刻空格写法保留秒、工时原精度无单位、没有值写“未知”、空备注原样；新建记录写“新增，无原值”。
          const revisionTables = detailAside.findAll(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '报工更正前后的值').map(bodyRows);
          assert.deepEqual(revisionTables, [
            [['实际开工', '新增，无原值', '2026-10-12 08:00:00'], ['本次实际结束', '新增，无原值', '未知'],
              ['本次完成数量', '新增，无原值', '10'], ['有效加工工时（小时）', '新增，无原值', '1.2345'], ['备注', '新增，无原值', '']],
            [['实际开工', '2026-10-12 08:00:00', '2026-10-12 07:59:55'], ['本次实际结束', '未知', '2026-10-12 11:30:00'],
              ['本次完成数量', '10', '10'], ['有效加工工时（小时）', '1.2345', '3.5'], ['备注', '', '备注  B ']],
          ], '报工更正前后的值与报工导出同字');
          assert(references.some(entries => entries['版本编号'] === ref(93) && entries['原设备编号'] === ref(91) && entries['新设备编号'] === ref(94)),
            '报表详情保留原、新设备编号');
          sb.ctx.ReactDOM.flushSync(() => root18.unmount());
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report["ok"] is True


def test_b2_business_code_29_whitespace_op_type_newline_and_microsecond_downtime_contracts():
    all_codepoints_json = json.dumps(list(PYTHON38_ISSPACE_CODEPOINTS))
    machine_ref, missing_ref = "0" * 47 + "1", "0" * 47 + "2"
    calendar_tables = {
        "SchemaVersion": [{"id": 1, "version": 52}],
        "WorkbenchEntityRefs": [{"kind": "machine", "ref": machine_ref, "entity_key": "M1", "active": 1}],
        "Machines": [{"machine_id": "M1", "name": "精密车床", "status": "active"}],
        "Operators": [],
        "WorkCalendar": [{
            "date": "2026-10-14",
            "day_type": "workday",
            "efficiency_bp": 10000,
            "allow_normal": "yes",
            "allow_urgent": "yes",
            "remark": None,
            "periods_json": '[{"start":"08:00","end":"16:00","day_offset":0}]',
        }],
        "OperatorCalendar": [],
        "MachineDowntimes": [{
            "machine_id": "M1",
            "start_us": datetime_to_us(datetime.fromisoformat("2026-10-14T09:00:00.123456")),
            "end_us": datetime_to_us(datetime.fromisoformat("2026-10-14T10:00:00.234567")),
            "status": "active",
        }],
        "WorkbenchOperatorProfiles": [],
        "WorkbenchShiftProfiles": [],
        "WorkbenchShiftPatternDays": [],
        "WorkbenchCalendarDefaults": [],
    }
    projected_calendars = {
        resource["ref"]: calendar
        for resource, calendar in ArchivedCalendar(calendar_tables, source_ref="trial-calendar-ref").project(
            [
                {"kind": "machine", "ref": machine_ref, "saved_id": "M1"},
                {"kind": "machine", "ref": missing_ref, "saved_id": None},
            ],
            datetime(2026, 10, 14),
            datetime(2026, 10, 15),
        ).resources
    }
    trial_calendars_json = json.dumps({
        "available": public_archived_calendar(projected_calendars[machine_ref]),
        "unavailable": public_archived_calendar(projected_calendars[missing_ref]),
    })
    script = (
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { commandStub } = require('./tests/_support/command_stub.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = c => String(c).repeat(32).slice(0, 32);

        function createReact18Sandbox(stubs = {}) {
          const doc = { nodeType: 9, nodeName: '#document', addEventListener() {}, removeEventListener() {}, querySelector: () => null };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
            get firstChild() { return this.childNodes[0] || null; }
            get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
            get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
            get isConnected() { return doc.contains(this); }
            appendChild(child) { return this.insertBefore(child, null); }
            insertBefore(child, before) {
              if (child.parentNode) child.parentNode.removeChild(child);
              this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
              child.parentNode = this; return child;
            }
            removeChild(child) { this.childNodes.splice(this.childNodes.indexOf(child), 1); child.parentNode = null; return child; }
            contains(node) { for (let at = node; at; at = at.parentNode) if (at === this) return true; return false; }
            get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
            set textContent(v) { for (const c of this.childNodes.slice()) this.removeChild(c); if (v !== '') this.appendChild(doc.createTextNode(v)); }
          }
          class Element extends Node {
            constructor(tag, ns = 'http://www.w3.org/1999/xhtml') {
              super(1, tag.toUpperCase());
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } }, namespaceURI: ns, _disabled: false, _value: '' });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get className() { return this.attributes.class || ''; }
            set className(v) { this.setAttribute('class', v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get value() { return this._value; }
            set value(v) { this._value = v == null ? '' : String(v); }
            get options() { return this.findAll(n => n.tagName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            hasAttribute(n) { return n in this.attributes; }
            addEventListener() {}
            removeEventListener() {}
            focus() { doc.activeElement = this; }
            scrollIntoView() {}
            find(pred) { if (pred(this)) return this; for (const c of this.childNodes) if (c.find) { const hit = c.find(pred); if (hit) return hit; } return null; }
            findAll(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.childNodes) if (c.findAll) c.findAll(pred, out); return out; }
          }
          doc.documentElement = new Element('html'); doc.body = new Element('body'); doc.documentElement.appendChild(doc.body); doc.activeElement = doc.body;
          doc.createElement = tag => new Element(tag); doc.createElementNS = (ns, tag) => new Element(tag, ns);
          doc.createTextNode = text => Object.assign(new Node(3, '#text'), { nodeValue: String(text) });
          doc.createComment = text => Object.assign(new Node(8, '#comment'), { nodeValue: String(text) });
          doc.contains = node => doc.documentElement.contains(node); doc.find = pred => doc.body.find(pred); doc.findAll = pred => doc.body.findAll(pred);
          const ctx = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, Intl, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
            DOMException, AbortController, URLSearchParams, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            MessageChannel, performance, HTMLIFrameElement: class {},
            ResizeObserver: class { observe() {} disconnect() {} },
            innerHeight: 900, matchMedia: () => ({ matches: false }), addEventListener() {}, removeEventListener() {},
            requestAnimationFrame: fn => setTimeout(fn, 0), cancelAnimationFrame: clearTimeout,
            document: doc, navigator: { userAgent: 'node-test' }, location: { origin: 'http://localhost', href: 'http://localhost/' },
            __wbStubs: stubs,
          });
          ctx.window = ctx; ctx.self = ctx; ctx.globalThis = ctx;
          for (const vendor of ['react-18.3.1.production.min.js', 'react-dom-18.3.1.production.min.js']) {
            vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor', vendor), 'utf8'), ctx, { filename: vendor });
          }
          const handlers = node => node[Object.keys(node).find(k => k.startsWith('__reactProps$'))];
          const click = el => { assert(el, 'expected element to click'); ctx.ReactDOM.flushSync(() => handlers(el).onClick({ currentTarget: el, target: el, preventDefault() {} })); };
          const change = (el, event) => ctx.ReactDOM.flushSync(() => handlers(el).onChange(event));
          const submit = el => ctx.ReactDOM.flushSync(() => handlers(el).onSubmit({ preventDefault() {} }));
          const turns = async (n = 8) => { for (let i = 0; i < n; i++) await new Promise(r => setImmediate(r)); };
          return { ctx, document: doc, click, change, submit, turns };
        }

        (async () => {
          // 1. 29 Python 3.8 whitespace codepoints rejected on create business_code across all 4 contracts; internal spaces preserved; op_type label rejects \r/\n only.
          {
            const sb = createReact18Sandbox({});
            const compiled = compile({
              sources: [
                'shared/contract/kit.js',
                'WorkbenchFormat.js',
                'WorkbenchTerms.js',
                'resource-contract.js',
                'ResourceCatalogModel.js',
                'ProcessContract.js',
                'ProcessActionContract.js',
                'BatchContract.js',
              ].map(readSrc),
              check_combined: false,
            });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const ResC = sb.ctx.__wbRuntime.getModule('resource-contract.js');
            const CatM = sb.ctx.__wbRuntime.getModule('ResourceCatalogModel.js');
            const ProcA = sb.ctx.__wbRuntime.getModule('ProcessActionContract.js');
            const BatchC = sb.ctx.__wbRuntime.getModule('BatchContract.js');

            const assertCodeError = (fn, expectedSubstring) => {
              let caught = null;
              try { fn(); } catch (err) { caught = err; }
              assert(caught && Array.isArray(caught.fields), 'Expected field validation failure');
              const bcErr = caught.fields.find(f => f.path === 'business_code');
              assert(bcErr && bcErr.message.includes(expectedSubstring), 'Expected business_code error containing ' + expectedSubstring + ', got: ' + JSON.stringify(caught.fields));
            };

            const assertAdmittedCodeError = (admitted, expectedSubstring) => {
              assert.equal(admitted.body, null, 'Expected admitDraft rejection');
              const bcErr = admitted.errors.find(f => f.path === 'business_code');
              assert(bcErr && bcErr.message.includes(expectedSubstring), 'Expected business_code error containing ' + expectedSubstring + ', got: ' + JSON.stringify(admitted.errors));
            };

            // 批次新增表单只把真正为空的批次号、计划号按没填（null）提交；只填了空格、带首尾空格都原样提交，由后端同一套编号准入拒绝。
            const batchDraft = code => ({ plan_code: '', business_code: code, part_ref: ref(1), quantity: '10', due_date: '', priority: 'normal', ready_status: 'yes', ready_date: '', remark: '' });
            const admittedBatch = code => {
              const admitted = BatchC.admitDraft(batchDraft(code), null);
              assert.equal(JSON.stringify(admitted.errors), '[]', 'Batch code admission defers spacing to the backend: ' + JSON.stringify(code));
              return admitted.body;
            };
            for (const cp of __ALL_CODEPOINTS__) {
              const ch = String.fromCodePoint(cp);
              for (const padded of [ch + 'CODE1', 'CODE1' + ch, ch + 'CODE1' + ch]) {
                assertCodeError(() => ResC.input('op_type', { business_code: padded, label: '车削', fields: { category: 'internal' }, relationships: {} }, null, 'internal'), '首尾空格');
                assertCodeError(() => ResC.input('machine', { business_code: padded, label: '车床', fields: { status: 'active' }, relationships: {} }, null), '首尾空格');
                assertCodeError(() => ResC.input('material', { business_code: padded, label: '棒材', fields: { status: 'active', unit: '件', stock_qty: '5' }, relationships: {} }, null), '首尾空格');
                assertCodeError(() => CatM.input('machine_group', { business_code: padded, label: '车床组', status: 'active', remark: '', anchor_date: '', cycle_days: '', pattern: [] }, null), '首尾空格');
                assertCodeError(() => ProcA.createInput({ business_code: padded, label: '零件', route_raw: '', remark: '' }), '首尾空格');
                assert.equal(admittedBatch(padded).business_code, padded);
              }
              assertCodeError(() => ResC.input('machine', { business_code: ch, label: '车床', fields: { status: 'active' }, relationships: {} }, null), '请填写编号');
              assertCodeError(() => CatM.input('machine_group', { business_code: ch, label: '车床组', status: 'active', remark: '', anchor_date: '', cycle_days: '', pattern: [] }, null), '请填写编号');
              assertCodeError(() => ProcA.createInput({ business_code: ch, label: '零件', route_raw: '', remark: '' }), '请填写图号');
              assert.equal(admittedBatch(ch).business_code, ch, 'A whitespace-only batch code is submitted verbatim, not as blank');
            }
            assertAdmittedCodeError(BatchC.admitDraft(batchDraft(''), null), '请填写批次号');

            // Internal spaces and non-whitespace U+200B pass verbatim without stripping.
            assert.equal(ResC.input('machine', { business_code: 'M 01', label: '车床', fields: { status: 'active' }, relationships: {} }, null).business_code, 'M 01');
            assert.equal(CatM.input('machine_group', { business_code: 'GRP 01', label: '车床组', status: 'active', remark: '', anchor_date: '', cycle_days: '', pattern: [] }, null).business_code, 'GRP 01');
            assert.equal(ProcA.createInput({ business_code: 'PROC 001', label: '零件', route_raw: '', remark: '' }).business_code, 'PROC 001');
            assert.equal(BatchC.admitDraft({ plan_code: '', business_code: 'B 001', part_ref: ref(1), quantity: '10', due_date: '', priority: 'normal', ready_status: 'yes', ready_date: '', remark: '' }, null).body.business_code, 'B 001');
            // 计划号同样原样提交，由后端拒绝首尾空格；批次号留空、填了计划号时按没填（null）提交，由后端按“计划号-图号”生成批次号。
            const planDraft = code => ({ business_code: '', plan_code: code, part_ref: ref(1), quantity: '10', due_date: '', priority: 'normal', ready_status: 'yes', ready_date: '', remark: '' });
            const paddedPlan = BatchC.admitDraft(planDraft(' JH-1'), null);
            assert.equal(JSON.stringify(paddedPlan.errors), '[]');
            assert.equal(paddedPlan.body.plan_code, ' JH-1');
            assert.equal(BatchC.admitDraft(planDraft(' '), null).body.plan_code, ' ', 'A whitespace-only plan code is submitted verbatim');
            const planOnly = BatchC.admitDraft(planDraft('JH-1'), null).body;
            assert.equal(planOnly.business_code, null);
            assert.equal(planOnly.plan_code, 'JH-1');

            // Dirty check treats padded business_code as dirty on create drafts.
            const emptyResDraft = ResC.draft('machine', null);
            assert.equal(ResC.sameDraft('machine', { ...emptyResDraft, business_code: ' ' }, emptyResDraft), false);
            const emptyCatDraft = CatM.draft(null);
            assert.equal(CatM.isDirty('machine_group', { ...emptyCatDraft, business_code: '\u3000' }, emptyCatDraft), true);
          }

          // 2. MachineDowntimePanel microsecond display, sameLocalTimeText clean edit, and factoryTime normalization on submit; TrialResults downtime_windows microsecond precision.
          {
            const submitted = [];
            let dirtyFlag = false;
            const sb = createReact18Sandbox({});
            const R = sb.ctx.React;
            const dtRow = { ref: ref(91), start_time: '2026-10-14 08:00:00.100000', end_time: '2026-10-14 08:00:00.900000', reason_code: 'maintenance', reason_detail: '精密保养', status: 'active' };
            const dtCmd = commandStub({
              phase: 'idle', busy: false, refreshing: false, stale: false, revoked: false, unconfirmed: false, isUnconfirmed: () => false, frozen: () => null, error: null,
              reset: () => true, abandon: () => true, runRefresh: fn => fn(), clearRejection() {},
              submit: async (_k, action, entityRef, _ctx, payload) => { submitted.push({ action, entityRef, payload }); },
            });
            sb.ctx.__wbStubs = {
              'shared/session/command-session.js': {
                useCommand: () => dtCmd,
              },
              'resource-api.js': {
                forNamespace: () => ({
                  downtimes: async () => ({
                    data: {
                      rows: [dtRow],
                      reasons: { maintenance: '计划维护' },
                      write_context: { write_token: tok('w'), capabilities: { 'machine.downtime_create': true, 'machine.downtime_update': true }, blocked_reasons: [] },
                    },
                  }),
                }),
              },
              'WorkbenchGuards.js': { useDirtyGuard: ({ dirty }) => { dirtyFlag = dirty; return 'md-us'; }, confirmLeave: async () => true },
              'ResourceControls.jsx': {
                Button: ({ children, onClick, disabled, type = 'button', form }) => R.createElement('button', { type, form, disabled, onClick }, children),
                Modal: ({ title, children, footer }) => R.createElement('div', { 'data-modal': title }, children, footer),
                Field: ({ label, children }) => R.createElement('label', null, label, children),
                ErrorBox: ({ error }) => error ? R.createElement('div', { role: 'alert' }, error.message) : null,
              },
              'ResourceForms.jsx': { Feedback: () => null },
            };
            const compiled = compile({
              sources: [
                'shared/contract/kit.js',
                'WorkbenchFormat.js',
                'WorkbenchTerms.js',
                'WorkbenchDatePickerModel.js',
                'resource-contract.js',
                'shared/session/query.js',
                'shared/session/preview-session.js',
                'shared/session/subject-lifecycle.js',
                'MachineDowntimePanel.jsx',
              ].map(readSrc),
              check_combined: false,
            });
            for (const out of compiled.outputs) vm.runInContext(out.code, sb.ctx, { filename: out.path });
            const { MachineDowntimePanel } = sb.ctx.__wbRuntime.getModule('MachineDowntimePanel.jsx');
            const pageShell = sb.document.body.appendChild(sb.document.createElement('main'));
          pageShell.className = 'page-content';
          const host = pageShell.appendChild(sb.document.createElement('div'));
            const root18 = sb.ctx.ReactDOM.createRoot(host);
            sb.ctx.ReactDOM.flushSync(() => root18.render(R.createElement(MachineDowntimePanel, { entity: { ref: ref(90), business_code: 'M-90' }, onClose() {}, onCommitted() {} })));
            await sb.turns();

            const cells = host.findAll(n => n.tagName === 'TD').map(n => n.textContent);
            assert(cells.includes('2026-10-14 08:00:00.100000') && cells.includes('2026-10-14 08:00:00.900000'), 'Downtime table displays full microseconds');
            sb.click(host.find(n => n.tagName === 'BUTTON' && n.textContent === '编辑 / 取消'));
            await sb.turns();
            assert.equal(dirtyFlag, false, 'Selecting microsecond downtime row keeps dirty=false via sameLocalTimeText');

            const inputs = host.findAll(n => n.tagName === 'INPUT' && n.attributes['data-picker-type'] === 'factory-local');
            assert.equal(inputs.length, 2);
            sb.change(inputs[0], { target: { value: '2026-10-14 08:00:00.25' } });
            assert.equal(dirtyFlag, true, 'Changing microsecond endpoint marks draft dirty');
            const formNode = host.find(n => n.tagName === 'FORM');
            await sb.submit(formNode);
            await sb.turns();
            assert.equal(submitted.length, 1);
            assert.deepEqual(JSON.parse(JSON.stringify(submitted[0].payload)), {
              start_time: '2026-10-14T08:00:00.250000',
              end_time: '2026-10-14T08:00:00.900000',
              reason_code: 'maintenance',
              reason_detail: '精密保养',
              downtime_ref: ref(91),
            });
            sb.ctx.ReactDOM.flushSync(() => root18.unmount());

            // TrialResults downtime_windows microsecond precision
            const sbT = createReact18Sandbox({});
            const RT = sbT.ctx.React;
            sbT.ctx.__wbStubs = {
              'TrialControls.jsx': {
                Button: ({ children, onClick }) => RT.createElement('button', { onClick }, children),
                ErrorBox: () => null,
                Tabs: () => null,
                Issues: () => null,
                Table: ({ label, rows, columns }) => RT.createElement('table', { 'aria-label': label }, RT.createElement('tbody', null, rows.map((r, i) => RT.createElement('tr', { key: i }, columns.map(c => RT.createElement('td', { key: c[0] }, c[1](r))))))),
                number: String, percent: String, timeLabel: v => String(v).slice(0, 16),
              },
              'RunOperationEffort.jsx': { Effort: () => null },
              'TrialAdoptionHistoryState.js': { restore: () => ({ tab: null }), remember() {} },
              'TrialViewState.js': {
                useView: () => ({ value: { result_tab: 'capacity' }, change: () => true, reset() {} }),
                Notice: () => null,
              },
              'TrialGantt.jsx': { resourceNames: () => r => r, drawableResourceLanes: () => ({ batch: new Set(), machine: new Set(), operator: new Set() }) },
              'TrialAdoptionHistory.jsx': () => null,
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceControls.jsx': { Issues: () => null },
            };
            const compiledT = compile({
              sources: ['shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'WorkbenchPlanImpact.jsx', 'RunGenerationContract.js', 'TrialResults.jsx'].map(readSrc),
              check_combined: false,
            });
            for (const out of compiledT.outputs) vm.runInContext(out.code, sbT.ctx, { filename: out.path });
            const { Results } = sbT.ctx.__wbRuntime.getModule('TrialResults.jsx');
            const trialCalendars = __TRIAL_CALENDARS__;
            assert.equal(trialCalendars.unavailable.state, 'unavailable');
            assert.deepEqual(trialCalendars.unavailable.downtime_windows, []);
            const hostT = sbT.document.body.appendChild(sbT.document.createElement('div'));
            const rootT = sbT.ctx.ReactDOM.createRoot(hostT);
            sbT.ctx.ReactDOM.flushSync(() => rootT.render(RT.createElement(Results, {
              onSelect() {},
              data: {
                scenario_ref: null,
                comparison: {},
                tasks: [],
                impacts: [],
                resources: [],
                change_history: [],
                unplanned_operations: [],
                validation: { constraints_status: 'valid', issues: [] },
                capacity: {
                  start: '2026-10-14T00:00:00', end: '2026-10-15T00:00:00',
                  state: 'partial',
                  resource_common: {
                    machine: { state: 'partial', unknown_workload_count: 0, issues: trialCalendars.unavailable.issues },
                    operator: { state: 'not_applicable', unknown_workload_count: 0, issues: [] },
                  },
                  resources: [
                    {
                      resource_ref: ref(1), resource_type: 'machine',
                      arranged_hours: 1, overlap_hours: 0, outside_available_hours: 0, segments: [],
                      window_metrics: { available_hours: 7, occupied_hours: 1, utilization_ratio: 1 / 7, summed_load_hours: 1, overlap_hours: 0, demand_ratio: 1 / 7, state: 'complete', unknown_days: 0, issues: [] },
                      calendar: trialCalendars.available,
                    },
                    {
                      resource_ref: ref(2), resource_type: 'machine',
                      arranged_hours: 0, overlap_hours: 0, outside_available_hours: 0, segments: [],
                      window_metrics: { available_hours: null, occupied_hours: null, utilization_ratio: null, summed_load_hours: null, overlap_hours: null, demand_ratio: null, state: 'unavailable', unknown_days: 1, issues: trialCalendars.unavailable.issues },
                      calendar: trialCalendars.unavailable,
                    },
                  ],
                },
              },
            })));
            await sbT.turns();
            const dtTables = hostT.findAll(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '停机时段');
            assert.equal(dtTables.length, 1);
            const dtTexts = dtTables[0].findAll(n => n.tagName === 'TD').map(n => n.textContent);
            assert.deepEqual(dtTexts, ['2026-10-14 09:00:00.123456', '2026-10-14 10:00:00.234567']);
            sbT.ctx.ReactDOM.flushSync(() => rootT.unmount());

            // DashboardPanels.Detail and DashboardHistory sub-second downtime & overlap evidence display
            const sbD = createReact18Sandbox({});
            const RD = sbD.ctx.React;
            sbD.ctx.__wbStubs = {
              'shared/network/transport.js': {},
              'OutsourcingControls.jsx': { Facts: () => null },
              'OutsourcingContract.js': { labels: {} },
              'WorkbenchDetailPanel.jsx': ({ children }) => RD.createElement('div', { 'data-detail-panel': 'true' }, children),
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'ResourceControls.jsx': {
                Button: ({ children, onClick, 'aria-label': ariaLabel }) => RD.createElement('button', { type: 'button', 'aria-label': ariaLabel, onClick }, children),
                Issues: () => null,
                MetricValue: () => null,
                Pager: () => null,
                EmptyState: () => null,
                Modal: () => null,
                ErrorBox: () => null,
              },
            };
            const compiledD = compile({
              sources: [
                'shared/contract/kit.js',
                'WorkbenchFormat.js',
                'WorkbenchTerms.js',
                'DashboardContract.js',
                'DashboardEvidence.jsx',
                'DashboardPanels.jsx',
                'DashboardHistory.jsx',
              ].map(readSrc),
              check_combined: false,
            });
            for (const out of compiledD.outputs) vm.runInContext(out.code, sbD.ctx, { filename: out.path });
            const DashPanels = sbD.ctx.__wbRuntime.getModule('DashboardPanels.jsx');
            const { DashboardHistory } = sbD.ctx.__wbRuntime.getModule('DashboardHistory.jsx');
            const downtimeSource = {
              kind: 'registered_downtime_overlap',
              plan_ref: ref(1),
              task_ref: ref(2),
              operation_ref: ref(3),
              machine_ref: ref(4),
              planned_start: '2026-10-12T08:00:00.200000',
              planned_end: '2026-10-12T08:00:00.700000',
              downtimes: [{
                downtime_ref: ref(5),
                start: '2026-10-12T08:00:00.100000',
                end: '2026-10-12T08:00:00.900000',
                overlap_start: '2026-10-12T08:00:00.200000',
                overlap_end: '2026-10-12T08:00:00.700000',
                reason_code: 'maintenance',
                reason: '2026-11-29 08:00 设备出现异响',
                recorded_at: '2026-10-12T07:30:00',
              }],
              overlap_hours: 0.5 / 3600,
              known_overlap_hours: 0.5 / 3600,
              delay_after_reschedule_hours: null,
              basis: 'union_of_registered_downtime_intersections',
            };
            const emptyHandling = {
              status: 'following', owner: '值班长', deadline: '2026-10-13', action: '协调机台',
              remark: '跟进微秒重叠', completed_at: null, completion_evidence: null, evidence_reference_text: null, evidence_ref: null,
            };
            const obsItem = {
              item_ref: ref(10), subject: 'B-10 · 精车', category: 'downtime',
              risk: { active: true, code: 'downtime_overlap', message: '计划安排与停机时段重叠。' },
              handling: emptyHandling, source: downtimeSource, navigation: [],
            };
            const expectedEndpoints = [
              '2026-10-12 08:00:00.100000',
              '2026-10-12 08:00:00.900000',
              '2026-10-12 08:00:00.200000',
              '2026-10-12 08:00:00.700000',
            ];
            const hostD = sbD.document.body.appendChild(sbD.document.createElement('div'));
            const rootD = sbD.ctx.ReactDOM.createRoot(hostD);
            sbD.ctx.ReactDOM.flushSync(() => rootD.render(RD.createElement(DashPanels.Detail, {
              item: obsItem, onHandle() {}, onHistory() {}, navigate() {}, onClose() {},
            })));
            await sbD.turns();
            const detailText = hostD.textContent;
            for (const ep of expectedEndpoints) {
              assert(detailText.includes(ep), 'DashboardPanels.Detail missing sub-second endpoint ' + ep);
            }
            assert(detailText.includes('2026-11-29 08:00 设备出现异响'), 'R2-MAJ-1: DashboardPanels.Detail renders date-prefixed downtime reason verbatim');
            const histEntry = {
              history_ref: ref(11), sequence: 1, action: 'update', reason: null,
              recorded_at: '2026-10-12T07:35:00', local_operator: '班长', receipt_ref: 'a'.repeat(32),
              before: { ...emptyHandling, status: 'new' }, after: emptyHandling,
              source_snapshot: {
                as_of: '2026-10-12T07:35:00', snapshot_ref: tok('h'),
                source: { risk: obsItem.risk, source: downtimeSource },
              },
            };
            sbD.ctx.ReactDOM.flushSync(() => rootD.render(RD.createElement(DashboardHistory, {
              read: {
                shown: { data: { item: obsItem, history: { items: [histEntry], page: { number: 1, pages: 1, total: 1, size: 20 } } } },
                loading: false, error: null,
              },
              item: obsItem, selected: obsItem.item_ref, onPage() {}, onSelect() {}, rows: [obsItem], onHandle() {}, busy: false,
            })));
            await sbD.turns();
            sbD.click(hostD.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '查看第 1 次原始依据'));
            await sbD.turns();
            const histText = hostD.textContent;
            for (const ep of expectedEndpoints) {
              assert(histText.includes(ep), 'DashboardHistory source evidence missing sub-second endpoint ' + ep);
            }
            assert(histText.includes('2026-11-29 08:00 设备出现异响'), 'R2-MAJ-1: DashboardHistory renders date-prefixed downtime reason verbatim');
            sbD.ctx.ReactDOM.flushSync(() => rootD.unmount());
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
        """
        .replace("__ALL_CODEPOINTS__", all_codepoints_json)
        .replace("__TRIAL_CALENDARS__", trial_calendars_json)
    )
    report = _run_node(script)
    assert report["ok"] is True


# 工艺界面契约共用的 React 18 沙箱：真实 React 与组件源码，只替换网络层、外观控件与文档对象。
_PROCESS_UI_SANDBOX = r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { routeFetch, envelope, browser, loadTransport } = require('./tests/workbench/route_fetch.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const readSrc = name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') });
        const ref = n => String(n).padStart(48, '0');
        const tok = c => String(c).repeat(32).slice(0, 32);

        function createReact18Sandbox(stubs = {}, routes = null) {
          const doc = { nodeType: 9, nodeName: '#document', addEventListener() {}, removeEventListener() {}, querySelector: () => null };
          class Node {
            constructor(nodeType, nodeName) { Object.assign(this, { nodeType, nodeName, ownerDocument: doc, parentNode: null, childNodes: [] }); }
            get firstChild() { return this.childNodes[0] || null; }
            get lastChild() { return this.childNodes[this.childNodes.length - 1] || null; }
            get parentElement() { return this.parentNode && this.parentNode.nodeType === 1 ? this.parentNode : null; }
            get isConnected() { return doc.contains(this); }
            appendChild(child) { return this.insertBefore(child, null); }
            insertBefore(child, before) {
              if (child.parentNode) child.parentNode.removeChild(child);
              this.childNodes.splice(before ? this.childNodes.indexOf(before) : this.childNodes.length, 0, child);
              child.parentNode = this; return child;
            }
            removeChild(child) { this.childNodes.splice(this.childNodes.indexOf(child), 1); child.parentNode = null; return child; }
            contains(node) { for (let at = node; at; at = at.parentNode) if (at === this) return true; return false; }
            get textContent() { return this.nodeType === 3 ? this.nodeValue : this.childNodes.map(c => c.textContent).join(''); }
            set textContent(v) { for (const c of this.childNodes.slice()) this.removeChild(c); if (v !== '') this.appendChild(doc.createTextNode(v)); }
          }
          class Element extends Node {
            constructor(tag, ns = 'http://www.w3.org/1999/xhtml') {
              super(1, tag.toUpperCase());
              Object.assign(this, { tagName: tag.toUpperCase(), attributes: {}, style: { setProperty(k, v) { this[k] = v; } }, namespaceURI: ns, _disabled: false, _value: '', _checked: false });
            }
            get id() { return this.attributes.id || ''; }
            set id(v) { this.setAttribute('id', v); }
            get className() { return this.attributes.class || ''; }
            set className(v) { this.setAttribute('class', v); }
            get disabled() { return this._disabled; }
            set disabled(v) { this._disabled = Boolean(v); if (this._disabled) this.attributes.disabled = ''; else delete this.attributes.disabled; }
            get value() { return this._value; }
            set value(v) { this._value = v == null ? '' : String(v); }
            get checked() { return this._checked; }
            set checked(v) { this._checked = Boolean(v); if (this._checked) this.attributes.checked = ''; else delete this.attributes.checked; }
            get options() { return this.findAll(n => n.tagName === 'OPTION'); }
            setAttribute(n, v) { if (n === 'disabled') { this.disabled = true; return; } if (n === 'value') this._value = String(v); this.attributes[n] = String(v); }
            removeAttribute(n) { if (n === 'disabled') { this.disabled = false; return; } delete this.attributes[n]; }
            getAttribute(n) { return n in this.attributes ? this.attributes[n] : null; }
            hasAttribute(n) { return n in this.attributes; }
            addEventListener() {}
            removeEventListener() {}
            focus() { doc.activeElement = this; }
            scrollIntoView() {}
            find(pred) { if (pred(this)) return this; for (const c of this.childNodes) if (c.find) { const hit = c.find(pred); if (hit) return hit; } return null; }
            findAll(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.childNodes) if (c.findAll) c.findAll(pred, out); return out; }
          }
          doc.documentElement = new Element('html'); doc.body = new Element('body'); doc.documentElement.appendChild(doc.body); doc.activeElement = doc.body;
          doc.createElement = tag => new Element(tag); doc.createElementNS = (ns, tag) => new Element(tag, ns);
          doc.createTextNode = text => Object.assign(new Node(3, '#text'), { nodeValue: String(text) });
          doc.createComment = text => Object.assign(new Node(8, '#comment'), { nodeValue: String(text) });
          doc.contains = node => doc.documentElement.contains(node); doc.find = pred => doc.body.find(pred); doc.findAll = pred => doc.body.findAll(pred);
          const ctx = vm.createContext({
            console, Object, Array, String, Number, Boolean, Date, Intl, JSON, Promise, Set, Map, Math, RegExp, Error, TypeError,
            DOMException, AbortController, URLSearchParams, FormData, setTimeout, clearTimeout, setImmediate, queueMicrotask,
            MessageChannel, performance, HTMLIFrameElement: class {},
            ResizeObserver: class { observe() {} disconnect() {} },
            innerHeight: 900, matchMedia: () => ({ matches: false }), addEventListener() {}, removeEventListener() {},
            requestAnimationFrame: fn => setTimeout(fn, 0), cancelAnimationFrame: clearTimeout,
            document: null, navigator: { userAgent: 'node-test' }, location: { origin: 'http://localhost', href: 'http://localhost/' },
            __wbStubs: stubs,
          });
          ctx.window = ctx; ctx.self = ctx; ctx.globalThis = ctx;
          if (routes) {
            browser(ctx, routeFetch(routes));
            loadTransport(ctx);
          }
          ctx.document = doc;
          for (const vendor of ['react-18.3.1.production.min.js', 'react-dom-18.3.1.production.min.js']) {
            vm.runInContext(fs.readFileSync(path.join(root, 'static/workbench/vendor', vendor), 'utf8'), ctx, { filename: vendor });
          }
          const handlers = node => node[Object.keys(node).find(k => k.startsWith('__reactProps$'))];
          const click = node => { assert(node, 'click target missing'); ctx.ReactDOM.flushSync(() => handlers(node).onClick({ preventDefault() {}, stopPropagation() {}, currentTarget: node, target: node })); };
          const change = (node, value) => { assert(node, 'change target missing'); node.value = value; ctx.ReactDOM.flushSync(() => handlers(node).onChange({ target: node, currentTarget: node })); };
          const toggle = (node, checked) => { assert(node, 'toggle target missing'); node.checked = checked; ctx.ReactDOM.flushSync(() => handlers(node).onChange({ target: node, currentTarget: node })); };
          const turns = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r)); };
          const load = names => {
            const built = compile({ sources: names.map(readSrc), check_combined: false });
            for (const out of built.outputs) vm.runInContext(out.code, ctx, { filename: out.path });
            return name => ctx.__wbRuntime.getModule(name);
          };
          const mount = element => {
            const host = doc.body.appendChild(doc.createElement('div'));
            const rootNode = ctx.ReactDOM.createRoot(host);
            ctx.ReactDOM.flushSync(() => rootNode.render(element));
            return {
              host,
              render(el) { ctx.ReactDOM.flushSync(() => rootNode.render(el)); },
              unmount() { ctx.ReactDOM.flushSync(() => rootNode.unmount()); }
            };
          };
          return { ctx, document: doc, click, change, toggle, turns, load, mount };
        }

        function simpleControlsStub(R) {
          return {
            Button: ({ children, reason, busy, icon, transfer, reasonDisplay, ...rest }) => R.createElement('button', { ...rest, 'data-reason': reason || '' }, children),
            Modal: ({ title, footer, children }) => R.createElement('div', { 'data-modal': title }, R.createElement('h2', null, title), children, R.createElement('div', { 'data-footer': '1' }, footer)),
            ErrorBox: ({ error }) => error ? R.createElement('div', { 'data-error': '1' }, error.message || String(error)) : null,
            Issues: ({ issues = [] }) => issues.length ? R.createElement('div', { 'data-issues': '1' }, issues.map((item, i) => R.createElement('span', { key: i }, item.message || String(item)))) : null,
            FieldCell: ({ children }) => children,
            Search: () => null,
            Icon: () => null,
            EmptyState: ({ title }) => R.createElement('div', null, title),
            MetricValue: ({ children }) => children,
          };
        }
"""


def test_b2w1_process_ui_readiness_highlight_and_supplier_reassign_contract():
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          // 1. A5 资料齐全口径：ProcessContract + ProcessStageEditor + ProcessFileContract + ProcessActionContract
          {
            const sb = createReact18Sandbox({
              'WorkbenchFormat.js': { number: v => String(v), instant: v => v, dateTime: v => v },
              'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
              'ResourceControls.jsx': null,
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            });
            const R = sb.ctx.React;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'resource-contract.js', 'ResourceTableFilterModel.js',
              'ProcessContract.js', 'ProcessActionContract.js', 'ProcessFileContract.js', 'ProcessStageEditor.jsx',
            ]);
            const P = getMod('ProcessContract.js');
            const A = getMod('ProcessActionContract.js');
            const F = getMod('ProcessFileContract.js');
            const E = getMod('ProcessStageEditor.jsx');

            assert.equal(P.workflowStateLabel('route', 'confirmed'), '已齐');
            assert.equal(P.workflowStateLabel('source', 'unconfirmed'), '待补');
            assert.equal(P.workflowStateLabel('source', 'locked'), '待路线齐全');
            assert.equal(P.workflowStateLabel('hours', 'locked'), '待归属齐全');

            // ProcessStageEditor.Confirmation
            const mDone = sb.mount(R.createElement(E.Confirmation, { record: { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' } }));
            assert(mDone.host.textContent.includes('已齐') && mDone.host.textContent.includes('齐全时间'), mDone.host.textContent);
            assert(!mDone.host.textContent.includes('已确认'), mDone.host.textContent);
            mDone.unmount();

            const mPending = sb.mount(R.createElement(E.Confirmation, { record: { state: 'unconfirmed', confirmed_at: null } }));
            assert(mPending.host.textContent.includes('待补') && !mPending.host.textContent.includes('未人工确认'), mPending.host.textContent);
            mPending.unmount();

            // ProcessFileContract.confirmInput 删掉 confirm_zero_unit_hours
            const filePayload = F.confirmInput({ preview_ref: tok('a'), affected_groups: [] }, []);
            assert.deepEqual(Object.keys(filePayload).sort(), ['discard_group_refs', 'preview_ref']);

            // ProcessActionContract.reassignSupplierBody 契约校验
            const rBody = A.reassignSupplierBody(
              { refs: [ref(1)], scope: { query: '', sort: [], column_filters: {} }, snapshot_ref: tok('b'), page_size: 20 },
              ref(10),
              ref(11),
            );
            assert.deepEqual(Object.keys(rBody).sort(), ['from_supplier_ref', 'page_size', 'refs', 'scope', 'snapshot_ref', 'to_supplier_ref']);
            assert.throws(() => A.reassignSupplierBody({ refs: [ref(1)], scope: {}, snapshot_ref: tok('b'), page_size: 20 }, ref(10), ref(10)), /不能与原供应商相同/);
            // 四种待选原因的界面文案只在 ProcessContract：逐道标识、按原因计数与拟建外协段说明；草稿判定由归属页渲染用例锁定。
            const plain = value => JSON.parse(JSON.stringify(value));
            assert.equal(P.sourceLabel(null), '归属未定');
            assert.equal(P.pendingText({ code: 'op_type_required', message: '后端说明', candidate_count: null }), '待选工种');
            // 归属页上工种和归属都空时，工种选择窗要先有归属才能用：只在这一种情形补一句先选归属。
            assert.equal(P.pendingText({ code: 'op_type_required', message: '后端说明', candidate_count: null }, true), '待选工种 · 请先选自制或外协');
            assert.equal(P.pendingText({ code: 'source_choice_required', message: '后端说明', candidate_count: null }, true), '待选自制或外协');
            assert.equal(P.pendingText({ code: 'source_choice_required', message: '后端说明', candidate_count: null }), '待选自制或外协');
            assert.equal(P.pendingText({ code: 'supplier_choice_required', message: '后端说明', candidate_count: 2 }), '待选供应商 · 有 2 家可选');
            assert.equal(P.pendingText({ code: 'no_supplier_available', message: '后端说明', candidate_count: 0 }), '无人承接 · 暂无可用供应商');
            assert.deepEqual(plain(P.pendingCountItems({ op_type_required: 0, source_choice_required: 2, supplier_choice_required: 0, no_supplier_available: 1 })),
              [{ code: 'source_choice_required', tone: 'warn', text: '待选自制或外协 2 道' }, { code: 'no_supplier_available', tone: 'danger', text: '无人承接 1 道' }]);
            assert.deepEqual(plain(P.pendingCounts([null, { code: 'op_type_required' }, { code: 'op_type_required' }, { code: 'no_supplier_available' }])),
              { op_type_required: 2, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 1 });
            assert.equal(P.createdGroupText({ start_sequence: 10, end_sequence: 20, supplier_label: '热处理甲厂', total_days: 3.5 }),
              '保存后将新增外协段 10 至 20，供应商 热处理甲厂，按统一周期 3.5 天计算一次。');
          }

          // 2. ProcessSourceEditor：待选原因按草稿的最终工种、归属、供应商与零件的可承接供应商即时算（补选供应商后旧提示消失，
          //    合并外协段取各成员候选的交集）；换归属只清掉不相容的工种；会新增外协段时先在预检交代再保存；提交载荷不含 confirmed。
          //    ProcessHoursEditor：单件工时 0 直接保存；归属未定的工序单列、不能填写。
          {
            const plain = value => JSON.parse(JSON.stringify(value));
            const pRef = ref(201), opBoth = ref(202), opMulti = ref(203), opNone = ref(204), opNoType = ref(205), opInt = ref(206);
            const otBoth = ref(210), otMulti = ref(211), otNone = ref(212), otInt = ref(213);
            const sup1 = ref(220), sup2 = ref(221), supOff = ref(222);
            const stageSubmissions = [];
            const hourSubmissions = [];
            let createdGroups = [], supplierRows = [];
            const sb = createReact18Sandbox({
              'shared/network/transport.js': { requestKey: () => tok('1') },
              'ProcessAPI.js': {
                stagePreview: async (_ref, action) => ({
                  meta: { snapshot_ref: tok('2') }, warnings: [],
                  data: { affected_groups: [], created_groups: createdGroups, write_context: { write_token: tok('3'), actions: ['process.' + action], capabilities: { ['process.' + action]: true }, blocked_reasons: [] } },
                }),
                command: async (_kind, action, _ref, body) => {
                  if (action === 'source_confirm') stageSubmissions.push(body);
                  if (action === 'hours_confirm') hourSubmissions.push(body);
                  return { ok: true, receipt_ref: tok('4'), data: {} };
                },
              },
              'resource-api.js': {
                forNamespace: () => ({
                  list: async (kind) => {
                    assert.equal(kind, 'supplier', '归属页只在打开选商窗时读供应商');
                    return { meta: { snapshot_ref: tok('5') }, warnings: [], data: { page: { number: 1, pages: 1, size: 50, total: supplierRows.length }, entities: supplierRows } };
                  },
                }),
              },
              'ResourceControls.jsx': null,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'ProcessControls.jsx': () => null,
              'ProcessGroupEditor.jsx': () => null,
              'ProcessOpTypeCreate.jsx': () => null,
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
              'WorkbenchGuards.js': { confirmLeave: async () => true, useDirtyGuard: () => 'g' },
            });
            const R = sb.ctx.React;
            sb.ctx.ReactDOM.createPortal = node => node;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js',
              'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
              'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx',
            ]);
            const { useCommand } = getMod('shared/session/command-session.js');
            const { useWriteBasis } = getMod('shared/session/write-basis.js');
            const { ProcessSourceEditor } = getMod('ProcessSourceEditor.jsx');
            const { ProcessHoursEditor } = getMod('ProcessHoursEditor.jsx');
            const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' };
            const unconfirmed = { state: 'unconfirmed', confirmed_at: null };
            const locked = { state: 'locked', confirmed_at: null };
            const noPending = { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 };
            const writeContext = { write_token: tok('t'), capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] };
            // 零件详情的工序（后端 project_operation 的形状，带工种类别与逐道待选原因）。
            const op = fields => ({ status: 'active', supplier_ref: null, supplier_label: null, external_group_ref: null, external_days_source: null,
              setup_hours: null, unit_hours: null, external_days: null, confirmation: { source: unconfirmed, hours: unconfirmed }, issues: [], pending: null, ...fields });
            const pending = (code, candidate_count = null) => ({ code, message: '后端的中文说明', candidate_count });
            const supplierMissing = [{ code: 'supplier_missing', message: '这道工序的供应商未填写。' }];
            const supplierEntity = (r, code, label, status, opTypeRef, opTypeLabel) => ({ ref: r, business_code: code, label, status, fields: { default_days: 3 },
              relationships: { op_type_refs: [opTypeRef], op_types: [{ ref: opTypeRef, label: opTypeLabel }] } });
            const part = (snapshot, fields) => ({ meta: { snapshot_ref: snapshot }, warnings: [], data: {
              ref: pRef, business_code: 'P-201', label: '轴件', fields: { route_raw: '10调质20热处理', route_parsed: 'yes', remark: '' },
              issues: [], external_groups: [], write_context: writeContext, ...fields } });
            const SourceHost = ({ read }) => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, read);
              return R.createElement(ProcessSourceEditor, { basis, command, guardOwner: 'g1', disabled: false, subjectRetired: false, onDirty() {}, onOverlay() {}, onResourceCommitted() {}, onReloadPart: async () => null, reloadingPart: false });
            };
            const adopt = label => sb.document.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '采用 ' + label);

            // (a) 四种待选原因逐行标出并按原因汇总；无人承接用危险色。
            const partPending = part(tok('a'), {
              relationships: { batch_count: 0, operation_count: 5, pending_counts: { op_type_required: 1, source_choice_required: 1, supplier_choice_required: 1, no_supplier_available: 1 } },
              supplier_candidates: { [otBoth]: [sup1], [otMulti]: [sup1, sup2] },
              operations: [
                op({ ref: opBoth, sequence: 10, label: '调质', source: null, op_type_ref: otBoth, op_type_label: '调质', op_type_category: 'both', pending: pending('source_choice_required') }),
                op({ ref: opMulti, sequence: 20, label: '热处理', source: 'external', op_type_ref: otMulti, op_type_label: '热处理', op_type_category: 'external', issues: supplierMissing, pending: pending('supplier_choice_required', 2) }),
                op({ ref: opNone, sequence: 30, label: '发黑', source: 'external', op_type_ref: otNone, op_type_label: '发黑', op_type_category: 'external', issues: supplierMissing, pending: pending('no_supplier_available', 0) }),
                op({ ref: opNoType, sequence: 40, label: '现场工序', source: null, op_type_ref: null, op_type_label: null, op_type_category: null, pending: pending('op_type_required') }),
                op({ ref: opInt, sequence: 50, label: '车削', source: 'internal', op_type_ref: otInt, op_type_label: '车削', op_type_category: 'internal', confirmation: { source: confirmed, hours: unconfirmed } }),
              ],
              workflow: { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: locked },
            });
            const mSrc = sb.mount(R.createElement(SourceHost, { read: partPending }));
            await sb.turns();
            const rowOf = r => mSrc.host.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === r);
            const banner = () => mSrc.host.find(n => n.attributes && 'data-process-pending-choices' in n.attributes);
            const sourceButton = (r, text) => rowOf(r).find(n => n.tagName === 'BUTTON' && n.textContent === text);
            assert.equal(banner().textContent, '还有工序留空待选：待选工种 1 道、待选自制或外协 1 道、待选供应商 1 道、无人承接 1 道。请逐行补选后保存。');
            assert.deepEqual([opBoth, opMulti, opNone, opNoType, opInt].map(r => rowOf(r).attributes['data-process-pending-choice'] || null),
              ['source_choice_required', 'supplier_choice_required', 'no_supplier_available', 'op_type_required', null]);
            assert(rowOf(opBoth).textContent.includes('待选自制或外协'), rowOf(opBoth).textContent);
            assert(rowOf(opMulti).textContent.includes('待选供应商 · 有 2 家可选'), rowOf(opMulti).textContent);
            assert(rowOf(opNone).textContent.includes('无人承接 · 暂无可用供应商'), rowOf(opNone).textContent);
            assert(rowOf(opNoType).textContent.includes('待选工种 · 请先选自制或外协'), rowOf(opNoType).textContent);
            assert.equal(rowOf(opNone).style.background, 'var(--ui-danger-bg)');
            assert.equal(rowOf(opMulti).style.background, 'var(--ui-warning-bg)');
            assert(mSrc.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存归属'), '保存按钮应改为保存归属语义');

            // R12：已绑两用工种点外协或自制都保留工种，外协时按候选提示有几家可选；纯自制工种改外协不相容，才清掉工种。
            sb.click(sourceButton(opBoth, '外协'));
            assert(rowOf(opBoth).textContent.includes('调质') && rowOf(opBoth).textContent.includes('待选供应商 · 有 1 家可选'), rowOf(opBoth).textContent);
            sb.click(sourceButton(opBoth, '自制'));
            assert(rowOf(opBoth).textContent.includes('调质') && !rowOf(opBoth).attributes['data-process-pending-choice'], rowOf(opBoth).textContent);
            sb.click(sourceButton(opInt, '外协'));
            assert(rowOf(opInt).textContent.includes('未选工种') && rowOf(opInt).attributes['data-process-pending-choice'] === 'op_type_required', rowOf(opInt).textContent);
            assert(!rowOf(opInt).textContent.includes('请先选自制或外协'), '已选归属的工序只提示待选工种');

            // R2：补选供应商后，本行待选标识与已保存记录的“供应商未填写”一起消失；选择器与提示同一份候选。
            supplierRows = [supplierEntity(sup1, 'S1', '热处理甲厂', 'active', otMulti, '热处理'), supplierEntity(sup2, 'S2', '热处理乙厂', 'active', otMulti, '热处理'),
              supplierEntity(supOff, 'S3', '停用表面厂', 'inactive', otNone, '发黑')];
            assert(rowOf(opMulti).textContent.includes('供应商未填写'), '未改的行照旧显示已保存记录的问题');
            sb.click(rowOf(opMulti).find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 20 供应商'));
            await sb.turns();
            assert.deepEqual(['热处理甲厂', '热处理乙厂', '停用表面厂'].map(label => adopt(label).attributes['data-reason']), ['', '', '供应商未启用，不能选择。']);
            sb.click(adopt('热处理甲厂'));
            await sb.turns();
            assert(rowOf(opMulti).textContent.includes('热处理甲厂') && !rowOf(opMulti).attributes['data-process-pending-choice'], rowOf(opMulti).textContent);
            assert(!rowOf(opMulti).textContent.includes('供应商未填写'), '补选供应商后旧记录的“供应商未填写”随草稿消失');
            assert.equal(banner().textContent, '还有工序留空待选：待选工种 2 道、无人承接 1 道。请逐行补选后保存。');
            mSrc.unmount();

            // (b) 合并外协段整段选商：提示与选择器都取各成员工种候选的交集——两家各承接一种，整段无人承接、两家都不能采用。
            const gRef = ref(230), opX = ref(231), opY = ref(232), otX = ref(233), otY = ref(234), supA = ref(235), supB = ref(236), supC = ref(237);
            const invalid = [{ code: 'supplier_invalid', message: '这道工序的供应商不存在、已停用或有停用原因，或未登记本序能力。' }];
            const partGroup = part(tok('g'), {
              relationships: { batch_count: 0, operation_count: 2, pending_counts: noPending },
              external_groups: [{ ref: gRef, start_sequence: 60, end_sequence: 70, merge_mode: 'merged', total_days: 4, supplier_ref: supA, supplier_label: '停用甲厂', remark: null, issues: [] }],
              supplier_candidates: { [otX]: [supB], [otY]: [supC] },
              operations: [
                op({ ref: opX, sequence: 60, label: '渗碳', source: 'external', op_type_ref: otX, op_type_label: 'X工种', op_type_category: 'external', supplier_ref: supA, supplier_label: '停用甲厂', external_group_ref: gRef, external_days_source: 'group', issues: invalid }),
                op({ ref: opY, sequence: 70, label: '淬火', source: 'external', op_type_ref: otY, op_type_label: 'Y工种', op_type_category: 'external', supplier_ref: supA, supplier_label: '停用甲厂', external_group_ref: gRef, external_days_source: 'group', issues: invalid }),
              ],
              workflow: { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: locked },
            });
            supplierRows = [supplierEntity(supA, 'SA', '停用甲厂', 'inactive', otX, 'X工种'), supplierEntity(supB, 'SB', '乙厂', 'active', otX, 'X工种'), supplierEntity(supC, 'SC', '丙厂', 'active', otY, 'Y工种')];
            const mGroup = sb.mount(R.createElement(SourceHost, { read: partGroup }));
            await sb.turns();
            const groupRow = r => mGroup.host.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === r);
            sb.click(groupRow(opX).find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '清除工序 60 供应商'));
            await sb.turns();
            [opX, opY].forEach(r => assert(groupRow(r).textContent.includes('无人承接 · 暂无可用供应商'), groupRow(r).textContent));
            sb.click(groupRow(opX).find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 60 供应商'));
            await sb.turns();
            assert.deepEqual(['乙厂', '丙厂'].map(label => adopt(label).attributes['data-reason']), ['不能承接：工序 70 Y工种。', '不能承接：工序 60 X工种。']);
            mGroup.unmount();

            // (c) R3：给相邻两道选同一家，预检返回拟建外协段时先停下交代保存结果，再点保存才提交。
            const c10 = ref(241), c20 = ref(242);
            createdGroups = [{ start_sequence: 10, end_sequence: 20, supplier_label: '热处理甲厂', total_days: 3 }];
            supplierRows = [supplierEntity(sup1, 'S1', '热处理甲厂', 'active', otMulti, '热处理')];
            const partCreate = part(tok('c'), {
              relationships: { batch_count: 0, operation_count: 2, pending_counts: { ...noPending, supplier_choice_required: 2 } },
              supplier_candidates: { [otMulti]: [sup1] },
              operations: [
                op({ ref: c10, sequence: 10, label: '热处理', source: 'external', op_type_ref: otMulti, op_type_label: '热处理', op_type_category: 'external', issues: supplierMissing, pending: pending('supplier_choice_required', 1) }),
                op({ ref: c20, sequence: 20, label: '热处理', source: 'external', op_type_ref: otMulti, op_type_label: '热处理', op_type_category: 'external', issues: supplierMissing, pending: pending('supplier_choice_required', 1) }),
              ],
              workflow: { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: locked },
            });
            const mCreate = sb.mount(R.createElement(SourceHost, { read: partCreate }));
            await sb.turns();
            for (const seq of [10, 20]) {
              sb.click(mCreate.host.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === '选择工序 ' + seq + ' 供应商'));
              await sb.turns();
              sb.click(adopt('热处理甲厂'));
              await sb.turns();
            }
            sb.click(mCreate.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存归属'));
            await sb.turns();
            assert.equal(stageSubmissions.length, 0, '会新增外协段时先停在预检，不直接提交');
            const createdNote = mCreate.host.find(n => n.attributes && 'data-process-created-group' in n.attributes);
            assert(createdNote && createdNote.textContent === '保存后将新增外协段 10 至 20，供应商 热处理甲厂，按统一周期 3 天计算一次。', createdNote && createdNote.textContent);
            sb.click(mCreate.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存归属'));
            await sb.turns();
            assert.equal(stageSubmissions.length, 1);
            assert.deepEqual(plain(stageSubmissions[0].input.operations.map(row => row.supplier_ref)), [sup1, sup1]);
            createdGroups = [];
            mCreate.unmount();

            // (d) ProcessSourceEditor 提交载荷不含 confirmed 字段；没有要解除和要新建的段时预检后直接提交。
            const partReadySource = part(tok('b'), {
              fields: { route_raw: '10车削', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1, pending_counts: noPending },
              supplier_candidates: {},
              operations: [
                op({ ref: opInt, sequence: 10, label: '车削', source: 'internal', op_type_ref: otInt, op_type_label: '车削', op_type_category: 'internal', setup_hours: 0.5, unit_hours: 0, confirmation: { source: confirmed, hours: unconfirmed } }),
              ],
              workflow: { stage: 'hours', ready: false, route: confirmed, source: confirmed, hours: unconfirmed },
            });
            const mSrcSubmit = sb.mount(R.createElement(SourceHost, { read: partReadySource }));
            await sb.turns();
            sb.click(mSrcSubmit.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存归属'));
            await sb.turns();
            assert.equal(stageSubmissions.length, 2);
            assert.deepEqual(Object.keys(stageSubmissions[1].input.operations[0]).sort(), ['op_type_ref', 'ref', 'source', 'supplier_ref']);
            mSrcSubmit.unmount();

            // (e) ProcessHoursEditor: 单件工时=0 直接保存，无按零单件工时保存弹窗、载荷无 confirm_zero_unit_hours
            const HoursHost = ({ read }) => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, read);
              return R.createElement(ProcessHoursEditor, { basis, command, guardOwner: 'g2', disabled: false, subjectRetired: false, onDirty() {}, onOverlay() {}, onFileAction() {}, onReloadPart: async () => null, reloadingPart: false });
            };
            const mHours = sb.mount(R.createElement(HoursHost, { read: partReadySource }));
            await sb.turns();
            sb.click(mHours.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存工时'));
            await sb.turns();
            assert(!sb.document.find(n => n.attributes && n.attributes['data-modal'] === '按零单件工时保存'), '单件工时为 0 不再弹出按零确认窗');
            assert.equal(hourSubmissions.length, 1);
            assert.deepEqual(Object.keys(hourSubmissions[0].input).sort(), ['groups', 'operations']);
            assert.equal(hourSubmissions[0].input.operations[0].unit_hours, 0);
            mHours.unmount();

            // (f) R12 工时页：自制、外协、归属未定分三处；归属未定的写明在等选什么，没有工时或周期输入框。
            const partUndecided = part(tok('u'), {
              relationships: { batch_count: 0, operation_count: 3, pending_counts: { ...noPending, source_choice_required: 1 } },
              supplier_candidates: { [otMulti]: [sup1] },
              operations: [
                op({ ref: opInt, sequence: 10, label: '车削', source: 'internal', op_type_ref: otInt, op_type_label: '车削', op_type_category: 'internal', setup_hours: 0.5, unit_hours: 1, confirmation: { source: confirmed, hours: unconfirmed } }),
                op({ ref: opBoth, sequence: 20, label: '调质', source: null, op_type_ref: otBoth, op_type_label: '调质', op_type_category: 'both', issues: [{ code: 'source_unknown', message: '这道工序尚未明确自制或外协归属。' }], pending: pending('source_choice_required') }),
                op({ ref: opMulti, sequence: 30, label: '热处理', source: 'external', op_type_ref: otMulti, op_type_label: '热处理', op_type_category: 'external', supplier_ref: sup1, supplier_label: '热处理甲厂', external_days: 3, external_days_source: 'operation', confirmation: { source: confirmed, hours: unconfirmed } }),
              ],
              workflow: { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: locked },
              write_context: null,
            });
            const mUndecided = sb.mount(R.createElement(HoursHost, { read: partUndecided }));
            await sb.turns();
            const table = label => mUndecided.host.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === label);
            assert(table('自制工时明细').textContent.includes('车削') && !table('自制工时明细').textContent.includes('调质'), '归属未定的工序不进自制工时');
            assert(table('外协周期明细').textContent.includes('热处理') && !table('外协周期明细').textContent.includes('调质'));
            assert(table('归属未定工序').textContent.includes('调质') && table('归属未定工序').textContent.includes('待选自制或外协'), table('归属未定工序').textContent);
            assert(!mUndecided.host.find(n => n.tagName === 'INPUT' && (n.attributes['aria-label'] || '').startsWith('工序 20 ')), '归属未定的工序不能填写工时或周期');
            mUndecided.unmount();
          }

          // 2b. ProcessGroupEditor：选序器把工序分成自制、外协、归属未定三种，归属未定的不能选；整段选商按勾选的成员与零件的可承接供应商算出这次选商交给选择器。
          {
            const plain = value => JSON.parse(JSON.stringify(value));
            const gp = ref(251), g10 = ref(252), g20 = ref(253), g30 = ref(254), gtInt = ref(255), gtBoth = ref(256), gtExt = ref(257), gs = ref(258);
            let pickerProps = null;
            const sb = createReact18Sandbox({
              'shared/network/transport.js': { requestKey: () => tok('1') },
              'ProcessAPI.js': { stagePreview: async () => { throw new Error('本用例不预检'); }, command: async () => { throw new Error('本用例不提交'); } },
              'ProcessSourceEditor.jsx': { ProcessSourcePicker: props => { pickerProps = props; return null; } },
              'ResourceControls.jsx': null,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
            });
            const R = sb.ctx.React;
            sb.ctx.ReactDOM.createPortal = node => node;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js',
              'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
              'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessGroupEditor.jsx',
            ]);
            const { useCommand } = getMod('shared/session/command-session.js');
            const { useWriteBasis } = getMod('shared/session/write-basis.js');
            const { ProcessGroupEditor } = getMod('ProcessGroupEditor.jsx');
            const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
            const op = fields => ({ status: 'active', supplier_ref: null, supplier_label: null, external_group_ref: null, external_days_source: null,
              setup_hours: null, unit_hours: null, external_days: null, confirmation: { source: unconfirmed, hours: unconfirmed }, issues: [], pending: null, ...fields });
            const read = { meta: { snapshot_ref: tok('6') }, warnings: [], data: {
              ref: gp, business_code: 'P-251', label: '支架', fields: { route_raw: '10车削20调质30热处理', route_parsed: 'yes', remark: null },
              relationships: { batch_count: 0, operation_count: 3, pending_counts: { op_type_required: 0, source_choice_required: 1, supplier_choice_required: 0, no_supplier_available: 0 } },
              issues: [], external_groups: [], supplier_candidates: { [gtExt]: [gs] },
              operations: [
                op({ ref: g10, sequence: 10, label: '车削', source: 'internal', op_type_ref: gtInt, op_type_label: '车削', op_type_category: 'internal' }),
                op({ ref: g20, sequence: 20, label: '调质', source: null, op_type_ref: gtBoth, op_type_label: '调质', op_type_category: 'both', pending: { code: 'source_choice_required', message: '后端的中文说明', candidate_count: null } }),
                op({ ref: g30, sequence: 30, label: '热处理', source: 'external', op_type_ref: gtExt, op_type_label: '热处理', op_type_category: 'external', supplier_ref: gs, supplier_label: '热处理甲厂', external_days: 3, external_days_source: 'operation' }),
              ],
              workflow: { stage: 'source', ready: false, route: confirmed, source: unconfirmed, hours: { state: 'locked', confirmed_at: null } },
              write_context: null,
            } };
            const GroupHost = () => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, read);
              return R.createElement(ProcessGroupEditor, { basis, command, guardOwner: 'g5', disabled: false, subjectRetired: false, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {} });
            };
            const mGroups = sb.mount(R.createElement(GroupHost));
            await sb.turns();
            sb.click(mGroups.host.find(n => n.tagName === 'BUTTON' && n.textContent === '新增外协段'));
            const member = seq => mGroups.host.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '外协段包含工序 ' + seq);
            assert.deepEqual([10, 20, 30].map(seq => member(seq).parentNode.textContent), ['自制工序', '归属未定，请先补归属', '选择']);
            assert.deepEqual([10, 20, 30].map(seq => member(seq).disabled), [true, true, false]);
            const memberRow = seq => mGroups.host.find(n => n.tagName === 'TR' && n.contains(member(seq)));
            assert(memberRow(20).textContent.includes('归属未定 · 未选供应商'), memberRow(20).textContent);
            sb.toggle(member(30), true);
            sb.click(mGroups.host.find(n => n.tagName === 'BUTTON' && n.textContent === '选择整段供应商'));
            assert(pickerProps, '应打开整段选商');
            assert.deepEqual(plain(pickerProps.target.choice.members.map(row => row.ref)), [g30]);
            assert.deepEqual(plain(pickerProps.target.choice.shared), [gs], '整段选商按勾选的成员算出可采用的供应商');
            mGroups.unmount();
          }

          // 3. ProcessRouteEntry：路线预检逐道显示后端给出的待选原因（四种）并高亮，按原因汇总；按钮为“保存路线”
          {
            const pRef = ref(301);
            const pending = (code, candidate_count = null) => ({ code, message: '后端的中文说明', candidate_count });
            const sb = createReact18Sandbox({
              'shared/network/transport.js': { requestKey: () => tok('k') },
              'ProcessAPI.js': {
                routePreview: async () => ({
                  meta: { snapshot_ref: tok('s') }, warnings: [],
                  data: {
                    can_confirm_route: true, normalized_input: '10: 现场写法；20: 调质；30: 热处理；40: 发黑；50: 车削',
                    counts: { operations: 5, recognized: 4, unknown: 1 },
                    diagnostics: [{ code: 'unknown_op_type', severity: 'warning', sequence: 10, message: '这个工种还没登记，工艺路线可以先保存；归属要先建档，暂时不能据此排产。' }],
                    baseline: { operation_count: 0, external_group_count: 0, has_published_template: false },
                    changes: { added: [10, 20, 30, 40, 50], removed: [], retained: [], text_corrected: [], same_sequence_changed: [] },
                    affected_groups: [],
                    write_context: { write_token: tok('w'), actions: ['process.route_confirm'], capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
                    operations: [
                      { sequence: 10, op_type_name: '现场写法', op_type_ref: null, source_suggestion: null, supplier_ref: null, supplier_label: null, external_days: null, basis: '没有匹配到已登记的工种，归属这一步还要先建档再补齐。',
                        issues: [{ code: 'unknown_op_type', message: '这个工种还没登记，工艺路线可以先保存；归属要先建档，暂时不能据此排产。' }], pending: pending('op_type_required') },
                      { sequence: 20, op_type_name: '调质', op_type_ref: ref(310), source_suggestion: null, supplier_ref: null, supplier_label: null, external_days: null, basis: '该工种自制和外协都可，请在归属页选择自制或外协。', issues: [], pending: pending('source_choice_required') },
                      { sequence: 30, op_type_name: '热处理', op_type_ref: ref(311), source_suggestion: 'external', supplier_ref: null, supplier_label: null, external_days: null, basis: '按工种类别匹配；可在归属步骤修改。', issues: [], pending: pending('supplier_choice_required', 2) },
                      { sequence: 40, op_type_name: '发黑', op_type_ref: ref(312), source_suggestion: 'external', supplier_ref: null, supplier_label: null, external_days: null, basis: '按工种类别匹配；可在归属步骤修改。', issues: [], pending: pending('no_supplier_available', 0) },
                      { sequence: 50, op_type_name: '车削', op_type_ref: ref(313), source_suggestion: 'internal', supplier_ref: null, supplier_label: null, external_days: null, basis: '按工种类别匹配；可在归属步骤修改。', issues: [], pending: null },
                    ],
                  },
                }),
                command: async () => ({ ok: true, receipt_ref: tok('r'), data: {} }),
              },
              'resource-api.js': { forNamespace: () => ({ list: async () => ({ data: { entities: [], page: { total: 0 } }, warnings: [] }) }) },
              'ResourceControls.jsx': null,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
              'WorkbenchGuards.js': { confirmLeave: async () => true },
            });
            const R = sb.ctx.React;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js', 'ProcessRouteDraft.js',
              'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
              'ProcessStageEditor.jsx', 'ProcessRouteEntry.jsx',
            ]);
            const { useCommand } = getMod('shared/session/command-session.js');
            const { useWriteBasis } = getMod('shared/session/write-basis.js');
            const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
            const partRead = {
              meta: { snapshot_ref: tok('s') }, warnings: [],
              data: {
                ref: pRef, business_code: 'P-301', label: '壳体',
                fields: { route_raw: '10现场写法20调质30热处理40发黑50车削', route_parsed: 'no', remark: '' },
                relationships: { batch_count: 0, operation_count: 0 }, issues: [], external_groups: [], operations: [],
                workflow: { stage: 'route', ready: false, route: { state: 'missing', confirmed_at: null }, source: { state: 'locked', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
                write_context: null,
              },
            };
            const RouteHost = () => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, partRead);
              return R.createElement(ProcessRouteEntry, { basis, command, guardOwner: 'g3', active: true, disabled: false, subjectRetired: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {} });
            };
            const mRoute = sb.mount(R.createElement(RouteHost));
            await sb.turns();
            assert(mRoute.host.find(n => n.tagName === 'BUTTON' && n.textContent === '保存路线'), '路线保存按钮应改为保存路线');
            sb.click(mRoute.host.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
            await sb.turns();
            const previewEl = mRoute.host.find(n => n.attributes && 'data-process-preview' in n.attributes);
            const pendingBanner = previewEl.find(n => n.attributes && 'data-process-pending-choices' in n.attributes);
            assert(pendingBanner, '路线预检应展示留空待选汇总横幅');
            assert.equal(pendingBanner.textContent, '以下工序留空待选：待选工种 1 道、待选自制或外协 1 道、待选供应商 1 道、无人承接 1 道。保存路线后请到「归属」页逐行选择。');
            const previewRows = previewEl.findAll(n => n.tagName === 'TR').slice(1);
            assert.deepEqual(previewRows.map(tr => tr.attributes['data-process-pending-choice'] || null),
              ['op_type_required', 'source_choice_required', 'supplier_choice_required', 'no_supplier_available', null]);
            const cellsOf = tr => tr.childNodes.map(td => td.textContent);
            // 标识放在等待的那一列：工种、建议归属或供应商。
            assert.equal(cellsOf(previewRows[0])[1], '现场写法未识别待选工种');
            assert.equal(cellsOf(previewRows[1])[2], '待选自制或外协');
            assert.equal(cellsOf(previewRows[2])[3], '待选供应商 · 有 2 家可选');
            assert.equal(cellsOf(previewRows[3])[3], '无人承接 · 暂无可用供应商');
            assert.deepEqual(cellsOf(previewRows[4]).slice(2, 4), ['自制', '未选']);
            assert.deepEqual(previewRows.map(tr => tr.style.background || null),
              ['var(--ui-warning-bg)', 'var(--ui-warning-bg)', 'var(--ui-warning-bg)', 'var(--ui-danger-bg)', null]);
            mRoute.unmount();
          }

          // 4. ProcessWorkspace（列表按四种原因分类醒目标识 + 批量改派供应商端到端 HTTP 契约，空筛选与整份无匹配分开说明）
          {
            const p1 = ref(401), p2 = ref(402), sOld = ref(410), sNew = ref(411), prevRef = tok('a'), wTok = tok('b');
            const previewReqs = [], confirmReqs = [], committed = [];
            const routes = {
              'GET /api/workbench/v1/entities/part': () => envelope({
                entities: [
                  {
                    ref: p1, business_code: 'P-401', label: '高亮件', status: null,
                    fields: { route_raw: '10两用20热处理30发黑', route_parsed: 'yes', remark: null },
                    relationships: { batch_count: 0, operation_count: 3, internal_count: 0, external_count: 2,
                      pending_counts: { op_type_required: 0, source_choice_required: 1, supplier_choice_required: 1, no_supplier_available: 1 } },
                    workflow: { stage: 'source', ready: false, route: { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
                    issues: [], write_context: null,
                  },
                  {
                    ref: p2, business_code: 'P-402', label: '齐全件', status: null,
                    fields: { route_raw: '10车削', route_parsed: 'yes', remark: null },
                    relationships: { batch_count: 0, operation_count: 1, internal_count: 1, external_count: 0,
                      pending_counts: { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 } },
                    workflow: { stage: 'ready', ready: true, route: { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, source: { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, hours: { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' } },
                    issues: [], write_context: null,
                  },
                ],
                page: { number: 1, pages: 1, size: 20, total: 2, sort: [] },
                metrics: { counts: { total: 2, route: 0, source: 1, hours: 0, ready: 1 } },
                create_context: { write_token: tok('c'), actions: ['process.create'], capabilities: { 'process.create': true }, blocked_reasons: [] },
              }, { snapshot_ref: tok('d') }),
              'GET /api/workbench/v1/entities/supplier': () => envelope({
                entities: [
                  { ref: sOld, business_code: 'SUP-OLD', label: '已停用旧厂', status: 'inactive', fields: { default_days: 4 }, relationships: { op_types: [], op_type_refs: [] } },
                  { ref: sNew, business_code: 'SUP-NEW', label: '启用新厂', status: 'active', fields: { default_days: 6 }, relationships: { op_types: [], op_type_refs: [] } },
                ],
                page: { number: 1, pages: 1, size: 200, total: 2 },
              }, { snapshot_ref: tok('e') }),
              'POST /api/workbench/v1/process/parts/reassign-supplier-preview': call => {
                previewReqs.push(call.body);
                const answer = (summary, rows, preview_ref = tok(String(previewReqs.length))) => envelope({
                  preview_ref,
                  expires_at: new Date(Date.now() + 600000).toISOString(),
                  can_confirm: summary.rejected === 0,
                  summary: { new: 0, delete: 0, ...summary },
                  write_context: { write_token: wTok, actions: ['process_bulk.reassign_supplier'], capabilities: { 'process_bulk.reassign_supplier': true }, blocked_reasons: [] },
                  rows,
                }, { snapshot_ref: tok('d') });
                // 第一次预检时所选零件已被删除：被拒行只有行号、所选引用和原因，展示列都为空。
                if (previewReqs.length === 1) return answer({ update: 0, unchanged: 0, rejected: 1 }, [
                  { row: 1, entity_ref: p1, business_code: null, label: null, scope_kind: null, sequence: null, start_sequence: null, end_sequence: null, op_type_label: null, kept_days: null, new_supplier_default_days: null, result: 'rejected', reason: '零件已不存在，请返回列表重新选择。' },
                ]);
                // 第二次预检整份都没有挂原供应商的外协工序。
                if (previewReqs.length === 2) return answer({ update: 0, unchanged: 0, rejected: 0 }, []);
                return answer({ update: 2, unchanged: 1, rejected: 0 }, [
                  { row: 1, entity_ref: p1, business_code: 'P-401', label: '高亮件', scope_kind: 'operation', sequence: 10, start_sequence: null, end_sequence: null, op_type_label: '热处理', kept_days: 3, new_supplier_default_days: 6, result: 'update', reason: '' },
                  { row: 2, entity_ref: p1, business_code: 'P-401', label: '高亮件', scope_kind: 'merged_group', sequence: null, start_sequence: 20, end_sequence: 30, op_type_label: '热处理、发黑', kept_days: 5, new_supplier_default_days: 6, result: 'update', reason: '' },
                  { row: 3, entity_ref: p2, business_code: 'P-402', label: '齐全件', scope_kind: 'operation', sequence: 40, start_sequence: null, end_sequence: null, op_type_label: '电镀', kept_days: 2, new_supplier_default_days: 6, result: 'unchanged', reason: '新供应商不承接工种「电镀」。' },
                ], prevRef);
              },
              'POST /api/workbench/v1/process/parts/reassign-supplier-confirm': call => {
                confirmReqs.push(call.body);
                return {
                  ok: true, result: 'committed', receipt_ref: tok('f'), replayed: false, warnings: [],
                  data: { summary: { new: 0, update: 2, unchanged: 1, delete: 0, rejected: 0 }, updated_part_count: 1, updated_operation_count: 3 },
                };
              },
            };
            const sb = createReact18Sandbox({
              'ResourceControls.jsx': null,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'ResourceTableHeader.jsx': ({ column }) => column.title,
              'ProcessControls.jsx': () => null,
              'ProcessFileActions.jsx': () => null,
              'ProcessCollectionActions.jsx': () => null,
              'ProcessDetail.jsx': () => null,
              'WorkbenchPageContext.jsx': { useSnapshot() {} },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'g4' },
            }, routes);
            const R = sb.ctx.React;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'WorkbenchFormat.js', 'WorkbenchTerms.js', 'resource-contract.js', 'resource-api.js',
              'ResourceTableFilterModel.js', 'ProcessContract.js', 'ProcessActionContract.js', 'ProcessReadView.js', 'ProcessAPI.js',
              'shared/session/paged-read.js', 'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
              'ProcessSupplierReassignDialog.jsx', 'ProcessOpTypeMatchDialog.jsx', 'ProcessWorkspace.jsx',
            ]);
            const { ProcessWorkspace } = getMod('ProcessWorkspace.jsx');
            const mWs = sb.mount(R.createElement(ProcessWorkspace, { onCommitted: r => committed.push(r) }));
            await sb.turns();

            // 列表行按原因分类醒目标识；有无人承接的零件用危险色。
            const row1 = mWs.host.find(n => n.tagName === 'TR' && n.attributes['data-process-ref'] === p1);
            const row2 = mWs.host.find(n => n.tagName === 'TR' && n.attributes['data-process-ref'] === p2);
            assert.equal(row1.attributes['data-process-pending-choice'], 'source_choice_required supplier_choice_required no_supplier_available');
            assert.deepEqual(row1.findAll(n => n.attributes && 'data-process-pending' in n.attributes).map(n => [n.attributes['data-process-pending'], n.className, n.textContent]),
              [['source_choice_required', 'pill warn', '待选自制或外协 1 道'], ['supplier_choice_required', 'pill warn', '待选供应商 1 道'], ['no_supplier_available', 'pill danger', '无人承接 1 道']]);
            assert.equal(row1.style.background, 'var(--ui-danger-bg)');
            assert(!row2.attributes['data-process-pending-choice'] && !row2.style.background, '资料已齐的行不标待选高亮');
            assert(row1.textContent.includes('补齐归属') && !row1.textContent.includes('确认归属'), row1.textContent);

            // 选中零件后打开批量改派供应商弹窗
            sb.toggle(row1.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), true);
            await sb.turns();
            sb.click(mWs.host.find(n => n.tagName === 'BUTTON' && n.textContent === '批量改派供应商'));
            await sb.turns();
            assert.equal(row1.attributes['data-selected'], 'true');
            assert.equal(row2.attributes['data-selected'], 'false');
            assert.equal(row1.findAll(n => n.attributes && 'data-process-pending' in n.attributes).length, 3, '勾选待维护零件后仍保留警示');

            const fromSel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '原供应商');
            const toSel = sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '新供应商');
            assert(fromSel && toSel, '弹窗应包含原供应商与新供应商选择框');
            assert(fromSel.options.some(o => o.value === sOld), '原供应商允许选择停用供应商');
            assert(!toSel.options.some(o => o.value === sOld) && toSel.options.some(o => o.value === sNew), '新供应商仅列可用供应商');

            sb.change(fromSel, sOld);
            sb.change(toSel, sNew);
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '预检改派范围'));
            await sb.turns();
            const reassignText = () => sb.document.find(n => n.attributes && n.attributes['data-modal'] === '批量改派供应商').textContent;
            const rejectedText = reassignText();
            assert(rejectedText.includes('零件已不存在') && rejectedText.includes('不能提交 1'), rejectedText);
            assert(!rejectedText.includes('null') && !rejectedText.includes('未选工种') && !rejectedText.includes('未填写'), rejectedText);
            // R13：当前筛选没有记录与整份预检没有匹配分开说明。
            sb.change(sb.document.find(n => n.tagName === 'SELECT' && n.attributes['aria-label'] === '改派明细筛选'), 'update');
            assert(reassignText().includes('当前筛选没有记录。') && !reassignText().includes('所选零件中没有匹配该原供应商的外协工序。'), reassignText());
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检'));
            await sb.turns();
            assert(reassignText().includes('所选零件中没有匹配该原供应商的外协工序。') && !reassignText().includes('当前筛选没有记录。'), reassignText());
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检'));
            await sb.turns();

            assert.equal(previewReqs.length, 3);
            assert.deepEqual(previewReqs[0].refs, [p1]);
            assert.equal(previewReqs[0].from_supplier_ref, sOld);
            assert.equal(previewReqs[0].to_supplier_ref, sNew);
            const modalText = reassignText();
            assert(modalText.includes('合并外协段') && modalText.includes('20 至 30'), modalText);
            assert(modalText.includes('3 天') && modalText.includes('6 天'), modalText);
            assert(modalText.includes('新供应商不承接工种「电镀」。'), modalText);

            // 预检→确认两步就够：预检结果里没有额外的核对勾选框，可改派时确认按钮直接可用。
            const reassignModal = sb.document.find(n => n.attributes && n.attributes['data-modal'] === '批量改派供应商');
            assert(!reassignModal.find(n => n.tagName === 'INPUT' && n.attributes.type === 'checkbox'), '改派预检不应再要求勾选核对');
            assert(modalText.includes('不改派 1'), modalText);
            sb.click(sb.document.find(n => n.tagName === 'BUTTON' && n.textContent === '确认改派'));
            await sb.turns();

            assert.equal(confirmReqs.length, 1);
            assert.equal(confirmReqs[0].write_token, wTok);
            assert.deepEqual(confirmReqs[0].input, { preview_ref: prevRef });
            assert.equal(committed.length, 1);
            const doneText = reassignText();
            assert(doneText.includes('已改派 1 个零件') && doneText.includes('3 道工序') && doneText.includes('1 项不改派'), doneText);
            mWs.unmount();
          }

          // 5. 只读归属详情（ProcessDetailView）：行内资料章跟随所在页（归属页用归属章、不带工时列），待选的工序逐行写明原因并高亮。
          {
            const dRef = ref(501), d10 = ref(502), d20 = ref(503), d30 = ref(504), dSup = ref(505);
            let detailRead = null;
            const sb = createReact18Sandbox({
              'ProcessAPI.js': { detail: async () => detailRead },
              'ProcessSourceEditor.jsx': () => null,
              'ProcessHoursEditor.jsx': () => null,
              'ProcessRouteEntry.jsx': () => null,
              'ProcessFileActions.jsx': () => null,
              'ProcessControls.jsx': () => null,
              'ResourceControls.jsx': null,
              'ResourceForms.jsx': { Feedback: () => null },
              'ResourceTables.jsx': { Pager: () => null },
              'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
              'WorkbenchGuards.js': { useDirtyGuard: () => 'g6', confirmLeave: async () => true },
              'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
            });
            const R = sb.ctx.React;
            // 浏览时把焦点放到步骤页签上，这里不验证焦点。
            sb.ctx.requestAnimationFrame = () => 0;
            sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
            const getMod = sb.load([
              'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js',
              'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/subject-lifecycle.js',
              'ProcessStageEditor.jsx', 'ProcessDetail.jsx',
            ]);
            const { ProcessDetailView } = getMod('ProcessDetail.jsx');
            const stamped = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
            const op = fields => ({ status: 'active', supplier_ref: null, supplier_label: null, external_group_ref: null, external_days_source: null,
              setup_hours: null, unit_hours: null, external_days: null, issues: [], pending: null, ...fields });
            const detail = fields => ({ meta: { snapshot_ref: tok('7') }, warnings: [], data: {
              ref: dRef, business_code: 'P-501', label: '端盖', fields: { route_raw: '10车削20热处理30调质', route_parsed: 'yes', remark: null },
              issues: [], external_groups: [], supplier_candidates: {}, write_context: null, ...fields } });
            const sourcePanel = () => sb.document.find(n => n.attributes && n.attributes['data-process-navigation-stage'] === 'source');

            // (a) 归属已齐、工时未填：只读归属页页头和行内都用归属章（已齐），不出现工时章的“待补”，也不带工时列。
            detailRead = detail({
              relationships: { batch_count: 0, operation_count: 2, pending_counts: { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 } },
              operations: [
                op({ ref: d10, sequence: 10, label: '车削', source: 'internal', op_type_ref: ref(510), op_type_label: '车削', op_type_category: 'internal', confirmation: { source: stamped, hours: unconfirmed }, issues: [{ code: 'value_missing', message: '换型工时未填写。' }] }),
                op({ ref: d20, sequence: 20, label: '热处理', source: 'external', op_type_ref: ref(511), op_type_label: '热处理', op_type_category: 'external', supplier_ref: dSup, supplier_label: '热处理甲厂', confirmation: { source: stamped, hours: unconfirmed }, issues: [{ code: 'value_missing', message: '外协周期未填写。' }] }),
              ],
              workflow: { stage: 'hours', ready: false, route: stamped, source: stamped, hours: unconfirmed },
            });
            const mStamp = sb.mount(R.createElement(ProcessDetailView, { partRef: dRef, onClose() {}, initialStage: 'source' }));
            await sb.turns();
            const stampRows = sourcePanel().findAll(n => n.tagName === 'TR').slice(1);
            assert.equal(stampRows.length, 2);
            assert(stampRows.every(tr => tr.textContent.includes('已齐 · 齐全时间') && !tr.textContent.includes('待补')), stampRows.map(tr => tr.textContent).join(' | '));
            assert(!sourcePanel().find(n => n.tagName === 'TH' && n.textContent === '换型工时（小时）'), '只读归属页不带工时列');
            mStamp.unmount();

            // (b) 归属未齐：逐行在等待的那一列写明原因并高亮。
            detailRead = detail({
              relationships: { batch_count: 0, operation_count: 3, pending_counts: { op_type_required: 0, source_choice_required: 1, supplier_choice_required: 1, no_supplier_available: 0 } },
              operations: [
                op({ ref: d10, sequence: 10, label: '车削', source: 'internal', op_type_ref: ref(510), op_type_label: '车削', op_type_category: 'internal', confirmation: { source: stamped, hours: unconfirmed } }),
                op({ ref: d20, sequence: 20, label: '热处理', source: 'external', op_type_ref: ref(511), op_type_label: '热处理', op_type_category: 'external', confirmation: { source: unconfirmed, hours: unconfirmed },
                  issues: [{ code: 'supplier_missing', message: '这道工序的供应商未填写。' }], pending: { code: 'supplier_choice_required', message: '后端的中文说明', candidate_count: 2 } }),
                op({ ref: d30, sequence: 30, label: '调质', source: null, op_type_ref: ref(512), op_type_label: '调质', op_type_category: 'both', confirmation: { source: unconfirmed, hours: unconfirmed },
                  issues: [{ code: 'source_unknown', message: '这道工序尚未明确自制或外协归属。' }], pending: { code: 'source_choice_required', message: '后端的中文说明', candidate_count: null } }),
              ],
              workflow: { stage: 'source', ready: false, route: stamped, source: unconfirmed, hours: { state: 'locked', confirmed_at: null } },
            });
            const mPending = sb.mount(R.createElement(ProcessDetailView, { partRef: dRef, onClose() {}, initialStage: 'source' }));
            await sb.turns();
            const pendingRows = sourcePanel().findAll(n => n.tagName === 'TR').slice(1);
            assert.deepEqual(pendingRows.map(tr => tr.attributes['data-process-pending-choice'] || null), [null, 'supplier_choice_required', 'source_choice_required']);
            assert.equal(pendingRows[1].childNodes[3].textContent, '待选供应商 · 有 2 家可选');
            assert.equal(pendingRows[2].childNodes[2].textContent, '待选自制或外协');
            assert.deepEqual(pendingRows.map(tr => tr.style.background || null), [null, 'var(--ui-warning-bg)', 'var(--ui-warning-bg)']);
            mPending.unmount();
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report["ok"] is True


def test_b2r2_source_editor_judges_supplier_targets_once():
    """归属页这次给哪些工序选供应商、能不能选、为什么不能只判一次：保留的合并段整段选商，行内、选择窗与保存都指向
    缺工种的那一序；将解除的段各序按自己的工种选商，页面上能完成后端预检与确认接受的最终分配。"""
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          const plain = value => JSON.parse(JSON.stringify(value));
          const pRef = ref(601), g = ref(602), o10 = ref(603), o20 = ref(604), o30 = ref(605);
          const otHeat = ref(610), otBlack = ref(611), otTurn = ref(612), supHeat = ref(620), supBlack = ref(621);
          const submissions = [];
          let affectedGroups = [];
          const opTypeRows = [
            { ref: otHeat, business_code: 'T1', label: '热处理', status: 'active', fields: { category: 'external' } },
            { ref: otBlack, business_code: 'T2', label: '发黑', status: 'active', fields: { category: 'external' } },
            { ref: otTurn, business_code: 'T3', label: '车削', status: 'active', fields: { category: 'internal' } },
          ];
          const supplierRows = [
            { ref: supHeat, business_code: 'S1', label: '热处理厂', status: 'active', fields: { default_days: 3 }, relationships: { op_type_refs: [otHeat], op_types: [{ ref: otHeat, label: '热处理' }] } },
            { ref: supBlack, business_code: 'S2', label: '发黑厂', status: 'active', fields: { default_days: 2 }, relationships: { op_type_refs: [otBlack], op_types: [{ ref: otBlack, label: '发黑' }] } },
          ];
          const sb = createReact18Sandbox({
            'shared/network/transport.js': { requestKey: () => tok('1') },
            'ProcessAPI.js': {
              stagePreview: async (_ref, action) => ({ meta: { snapshot_ref: tok('2') }, warnings: [],
                data: { affected_groups: affectedGroups, created_groups: [], write_context: { write_token: tok('3'), actions: ['process.' + action], capabilities: { ['process.' + action]: true }, blocked_reasons: [] } } }),
              command: async (_kind, _action, _ref, body) => { submissions.push(body); return { ok: true, receipt_ref: tok('4'), data: {} }; },
            },
            'resource-api.js': { forNamespace: () => ({ list: async kind => {
              const entities = kind === 'op_type' ? opTypeRows : supplierRows;
              return { meta: { snapshot_ref: tok('5') }, warnings: [], data: { page: { number: 1, pages: 1, size: 50, total: entities.length }, entities } };
            } }) },
            'ResourceControls.jsx': null,
            'ResourceTables.jsx': { Pager: () => null },
            'ProcessOpTypeCreate.jsx': () => null,
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
          });
          const R = sb.ctx.React;
          sb.ctx.ReactDOM.createPortal = node => node;
          sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js',
            'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx',
          ]);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessSourceEditor } = getMod('ProcessSourceEditor.jsx');
          const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
          const noPending = { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 };
          // 已存的合并外协段：各道热处理都由热处理厂承接，周期按整段算。
          const op = (r, sequence) => ({ ref: r, sequence, label: '热处理', status: 'active', source: 'external', op_type_ref: otHeat, op_type_label: '热处理', op_type_category: 'external',
            supplier_ref: supHeat, supplier_label: '热处理厂', external_group_ref: g, external_days_source: 'group', setup_hours: null, unit_hours: null, external_days: null,
            confirmation: { source: confirmed, hours: unconfirmed }, issues: [], pending: null });
          const part = (members, candidates) => ({ meta: { snapshot_ref: tok('a') }, warnings: [], data: {
            ref: pRef, business_code: 'P-601', label: '齿轮', fields: { route_raw: null, route_parsed: 'yes', remark: null }, issues: [],
            relationships: { batch_count: 0, operation_count: members.length, pending_counts: noPending },
            external_groups: [{ ref: g, start_sequence: members[0][1], end_sequence: members[members.length - 1][1], merge_mode: 'merged', total_days: 4,
              supplier_ref: supHeat, supplier_label: '热处理厂', remark: null, issues: [] }],
            supplier_candidates: candidates, operations: members.map(([r, sequence]) => op(r, sequence)),
            workflow: { stage: 'hours', ready: false, route: confirmed, source: confirmed, hours: unconfirmed },
            write_context: { write_token: tok('t'), capabilities: { 'process.source_confirm': true }, blocked_reasons: [] } } });
          const SourceHost = ({ read }) => {
            const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
            const basis = useWriteBasis(command.ledger, read);
            return R.createElement(ProcessSourceEditor, { basis, command, guardOwner: 'g1', disabled: false, subjectRetired: false, onDirty() {}, onOverlay() {}, onResourceCommitted() {}, onReloadPart: async () => null, reloadingPart: false });
          };
          const labelled = (root, label) => root.find(n => n.tagName === 'BUTTON' && n.attributes['aria-label'] === label);
          const titled = (root, text) => root.find(n => n.tagName === 'BUTTON' && n.textContent === text);
          const adopt = label => labelled(sb.document, '采用 ' + label);

          // (a) 保留的合并段里 20 序要重选工种：10 序不报“有 1 家可选”，行内、选择窗、保存都指向 20 序，待选只给 20 序计一次。
          {
            const m = sb.mount(R.createElement(SourceHost, { read: part([[o10, 10], [o20, 20]], { [otHeat]: [supHeat] }) }));
            await sb.turns();
            const row = r => m.host.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === r);
            sb.click(labelled(row(o10), '清除工序 10 供应商'));
            sb.click(titled(row(o20), '自制'));
            sb.click(titled(row(o20), '外协'));
            await sb.turns();
            assert.equal(row(o20).attributes['data-process-pending-choice'], 'op_type_required');
            assert(row(o10).textContent.includes('请先为工序 20 选择外协工种。') && !row(o10).textContent.includes('家可选'), row(o10).textContent);
            assert.equal(row(o10).attributes['data-process-pending-choice'], undefined, '等 20 序补工种的 10 序不另计待选');
            assert.equal(m.host.find(n => n.attributes && 'data-process-pending-choices' in n.attributes).textContent, '还有工序留空待选：待选工种 1 道。请逐行补选后保存。');
            sb.click(labelled(row(o10), '选择工序 10 供应商'));
            await sb.turns();
            assert(sb.document.find(n => n.attributes && n.attributes['data-modal'] === '选择供应商 · 外协段 10 至 20'), '保留的段整段选商');
            assert.equal(adopt('热处理厂').attributes['data-reason'], '请先为工序 20 选择外协工种。');
            sb.click(titled(sb.document, '取消'));
            sb.click(titled(m.host, '保存归属'));
            await sb.turns();
            const error = m.host.find(n => n.attributes && n.attributes['data-error'] === '1');
            assert(error && error.textContent.startsWith('工序 20 '), error && error.textContent);
            assert.equal(submissions.length, 0);
            m.unmount();
          }

          // (b) 三道合并段：30 序改自制、10 序改另一家承接的发黑。这一段将解除：不再引导先拆段，改 10 序工种不清 20 序供应商，
          //     10 序按自己的工种选商；保存先交代要解除的段，明确同意后提交的就是这次最终分配。
          {
            affectedGroups = [{ ref: g, start_sequence: 10, end_sequence: 30, merge_mode: 'merged', total_days: 4, supplier_ref: supHeat, supplier_label: '热处理厂', remark: null, issues: [] }];
            const m = sb.mount(R.createElement(SourceHost, { read: part([[o10, 10], [o20, 20], [o30, 30]], { [otHeat]: [supHeat], [otBlack]: [supBlack] }) }));
            await sb.turns();
            const row = r => m.host.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === r);
            const splitHint = '需要让段内工序改用不同供应商时，请先到工时定额页管理、拆分外协段。';
            assert(m.host.textContent.includes(splitHint), m.host.textContent);
            assert(row(o10).textContent.includes('选择或清除供应商会应用到本外协段。'), row(o10).textContent);
            sb.click(titled(row(o30), '自制'));
            assert(!m.host.textContent.includes('拆分外协段'), '这一段将解除，不再引导先去拆段');
            assert(!row(o10).textContent.includes('应用到本外协段'), row(o10).textContent);
            sb.click(labelled(row(o30), '选择工序 30 工种'));
            await sb.turns();
            sb.click(adopt('车削'));
            sb.click(labelled(row(o10), '选择工序 10 工种'));
            await sb.turns();
            sb.click(adopt('发黑'));
            await sb.turns();
            assert(row(o20).textContent.includes('热处理厂') && row(o20).attributes['data-process-pending-choice'] === undefined, row(o20).textContent);
            assert(row(o10).textContent.includes('待选供应商 · 有 1 家可选'), row(o10).textContent);
            sb.click(labelled(row(o10), '选择工序 10 供应商'));
            await sb.turns();
            assert(sb.document.find(n => n.attributes && n.attributes['data-modal'] === '选择供应商 · 工序 10'), '将解除的段各序单独选商');
            assert.deepEqual(['热处理厂', '发黑厂'].map(label => adopt(label).attributes['data-reason']), ['不能承接：工序 10 发黑。', '']);
            sb.click(adopt('发黑厂'));
            await sb.turns();
            sb.click(titled(m.host, '保存归属'));
            await sb.turns();
            assert.equal(submissions.length, 0, '要解除旧段时先停在预检');
            assert(m.host.textContent.includes('本次修改将解除 1 个外协组'), m.host.textContent);
            sb.toggle(m.host.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '解除外协组 10 至 30'), true);
            sb.click(titled(m.host, '保存归属'));
            await sb.turns();
            assert.equal(submissions.length, 1);
            assert.deepEqual(plain(submissions[0].input), { operations: [
              { ref: o10, source: 'external', op_type_ref: otBlack, supplier_ref: supBlack },
              { ref: o20, source: 'external', op_type_ref: otHeat, supplier_ref: supHeat },
              { ref: o30, source: 'internal', op_type_ref: otTurn, supplier_ref: null }], discard_group_refs: [g] });
            m.unmount();
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report["ok"] is True


def test_b2r2_history_operations_show_only_original_values():
    """已停用的历史工序不进当前办理清单：路线、归属、工时、已就绪汇总四个只读视图和归属、工时两个编辑页都只显示序号、
    名称、原值和“已停用工序”，不出现缺项、待选、补选提示、确认章状态，也没有编辑控件。"""
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          const pRef = ref(701), o10 = ref(702), o20 = ref(703), otHeat = ref(710), supHeat = ref(711);
          const sb = createReact18Sandbox({
            'shared/network/transport.js': { requestKey: () => tok('1') },
            'ProcessAPI.js': { detail: async () => read, stagePreview: async () => { throw new Error('本用例不预检'); }, command: async () => { throw new Error('本用例不提交'); } },
            'resource-api.js': { forNamespace: () => ({ list: async () => { throw new Error('本用例不读选项'); } }) },
            'ProcessRouteEntry.jsx': () => null,
            'ProcessFileActions.jsx': () => null,
            'ProcessControls.jsx': () => null,
            'ProcessGroupEditor.jsx': () => null,
            'ProcessOpTypeCreate.jsx': () => null,
            'ResourceControls.jsx': null,
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g7', confirmLeave: async () => true },
            'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
          });
          const R = sb.ctx.React;
          // 浏览时把焦点放到步骤页签上，这里不验证焦点。
          sb.ctx.requestAnimationFrame = () => 0;
          sb.ctx.ReactDOM.createPortal = node => node;
          sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ProcessContract.js',
            'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js',
            'ProcessStageEditor.jsx', 'ProcessSourceEditor.jsx', 'ProcessHoursEditor.jsx', 'ProcessDetail.jsx',
          ]);
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const { ProcessDetailView } = getMod('ProcessDetail.jsx');
          const { ProcessSourceEditor } = getMod('ProcessSourceEditor.jsx');
          const { ProcessHoursEditor } = getMod('ProcessHoursEditor.jsx');
          const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' }, unconfirmed = { state: 'unconfirmed', confirmed_at: null };
          // 保存“10热处理20现场工序”后删掉 20 序：零件已就绪，四项待选计数全 0；20 序是历史行，删除时按规则清掉了章。
          const read = { meta: { snapshot_ref: tok('7') }, warnings: [], data: {
            ref: pRef, business_code: 'P-701', label: '法兰', fields: { route_raw: '10热处理', route_parsed: 'yes', remark: null }, issues: [],
            relationships: { batch_count: 0, operation_count: 1, pending_counts: { op_type_required: 0, source_choice_required: 0, supplier_choice_required: 0, no_supplier_available: 0 } },
            external_groups: [], supplier_candidates: { [otHeat]: [supHeat] },
            operations: [
              { ref: o10, sequence: 10, label: '热处理', status: 'active', source: 'external', op_type_ref: otHeat, op_type_label: '热处理', op_type_category: 'external',
                supplier_ref: supHeat, supplier_label: '热处理厂', external_group_ref: null, setup_hours: null, unit_hours: null, external_days: 3, external_days_source: 'operation',
                confirmation: { source: confirmed, hours: confirmed }, issues: [], pending: null },
              { ref: o20, sequence: 20, label: '现场工序', status: 'deleted', source: null, op_type_ref: null, op_type_label: null, op_type_category: null,
                supplier_ref: null, supplier_label: null, external_group_ref: null, setup_hours: null, unit_hours: null, external_days: null, external_days_source: null,
                confirmation: { source: unconfirmed, hours: unconfirmed }, issues: [], pending: null },
            ],
            workflow: { stage: 'ready', ready: true, route: confirmed, source: confirmed, hours: confirmed },
            write_context: { write_token: tok('t'), capabilities: { 'process.source_confirm': true, 'process.hours_confirm': true }, blocked_reasons: [] } } };
          const historyRow = root => root.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === o20);
          const assertHistory = (tr, where) => {
            assert(tr, where + '：历史行仍可查看');
            const text = tr.textContent;
            assert(text.includes('20') && text.includes('现场工序') && text.includes('已停用工序'), where + '：' + text);
            for (const word of ['待补', '已齐', '未选工种', '归属未定', '未选供应商', '待选', '补选', '未填写'])
              assert(!text.includes(word), where + '：历史行不出现“' + word + '”：' + text);
            assert.equal(tr.attributes['data-process-pending-choice'], undefined, where);
            assert(!tr.find(n => n.tagName === 'BUTTON' || n.tagName === 'INPUT'), where + '：历史行没有编辑控件');
          };

          // 路线、归属、工时三个只读视图按原零件记录定位打开；不带定位时打开的是已就绪汇总。
          for (const stage of ['route', 'source', 'hours', 'ready']) {
            const m = sb.mount(R.createElement(ProcessDetailView, { partRef: pRef, onClose() {}, ...(stage === 'ready' ? {} : { initialStage: stage }) }));
            await sb.turns();
            const panel = sb.document.find(n => n.attributes && n.attributes['data-process-navigation-stage'] === stage);
            assertHistory(historyRow(panel), '只读' + stage);
            m.unmount();
          }

          const Host = ({ Editor }) => {
            const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
            const basis = useWriteBasis(command.ledger, read);
            return R.createElement(Editor, { basis, command, guardOwner: 'g7', disabled: false, subjectRetired: false, onDirty() {}, onOverlay() {}, onResourceCommitted() {}, onFileAction() {}, onReloadPart: async () => null, reloadingPart: false });
          };
          const mSource = sb.mount(R.createElement(Host, { Editor: ProcessSourceEditor }));
          await sb.turns();
          assertHistory(historyRow(mSource.host), '归属页');
          assert(mSource.host.find(n => n.tagName === 'TR' && n.attributes['data-process-location'] === o10).textContent.includes('已齐'), '有效工序照旧显示归属章');
          mSource.unmount();

          const mHours = sb.mount(R.createElement(Host, { Editor: ProcessHoursEditor }));
          await sb.turns();
          assert(!mHours.host.find(n => n.attributes && 'data-process-undecided-source' in n.attributes), '历史行不进“归属未定”');
          assert(!mHours.host.textContent.includes('补选'), mHours.host.textContent);
          const retired = mHours.host.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '已停用工序明细');
          assertHistory(retired && historyRow(retired), '工时页');
          assert(mHours.host.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '工序 10 外协周期'), '有效工序照旧可填周期');
          mHours.unmount();

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report["ok"] is True


def test_b2r2_process_previews_show_stored_and_saved_facts():
    """工艺预检显示的就是已存或保存后会存下的事实：路线文件原样回导也有逐道明细与问题，只说有没有批次引用，仅更正文字
    说成仅更正文字，只漏图号的行说图号未识别；被拒的行不说“删除后不再存在”。路线表单同样交代仅更正文字的序号；
    工时文件错行只报真错的那一格。"""
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          const pRef = ref(801), otHeat = ref(810), supHeat = ref(811);
          let routeAnswer = null;
          const sb = createReact18Sandbox({
            'shared/network/transport.js': { requestKey: () => tok('1') },
            'ProcessAPI.js': { routePreview: async () => routeAnswer, command: async () => ({ ok: true, receipt_ref: tok('r'), data: {} }) },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ meta: { snapshot_ref: tok('5') }, warnings: [], data: { entities: [], page: { number: 1, pages: 1, size: 200, total: 0 } } }) }) },
            'ResourceControls.jsx': null,
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchReferences.jsx': { WorkbenchReference: () => null },
            'WorkbenchGuards.js': { confirmLeave: async () => true, useDirtyGuard: () => 'g8' },
            'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
          });
          const R = sb.ctx.React;
          sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ResourceTableFilterModel.js', 'ProcessContract.js',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'ProcessRouteDraft.js',
            'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js',
            'ProcessStageEditor.jsx', 'ProcessActionPreview.jsx', 'ProcessFilePreview.jsx', 'ProcessRouteEntry.jsx',
          ]);
          const { ProcessActionPreview } = getMod('ProcessActionPreview.jsx');
          const { ProcessFilePreview } = getMod('ProcessFilePreview.jsx');
          const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cells = tr => tr.childNodes.map(td => td.textContent);
          // 预检表的主行（行号在第一格）；问题行与逐道明细是紧跟其后的说明行。
          const mainRows = (root, label) => root.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === label)
            .find(n => n.tagName === 'TBODY').childNodes.filter(tr => tr.attributes.class !== 'rm-row-note');
          const kept = '保留原工序已选的实际工种“热处理”、归属、供应商和工时；本次没有重新套用默认值。';
          const invalid = { code: 'supplier_invalid', message: '这道工序的供应商不存在、已停用或有停用原因，或未登记本序能力。' };
          const keptOperation = issues => ({ source_suggestion: 'external', supplier_label: '停用厂', external_days: 3, basis: kept, pending: null, issues });
          const header = (code, label, route) => ({ business_code: code, label, route_raw: route, remark: null });

          // (a) 路线文件：原样回导零写入也有逐道明细（已选供应商停用看得见）；有无批次引用；仅更正文字；只漏图号的行。
          {
            const data = { kind: 'route', preview_ref: 'p'.repeat(32), can_confirm: false, affected_groups: [], expires_at: '2026-10-09T09:15:00',
              columns: [['business_code', '图号'], ['label', '名称'], ['route_raw', '工艺路线'], ['remark', '备注']].map(([key, label]) => ({ key, label })),
              summary: { new: 0, update: 1, unchanged: 1, delete: 0, rejected: 1 },
              rows: [
                { row: 2, action: 'update', result: 'unchanged', entity_ref: ref(802), business_code: 'P-802', has_batch_reference: true, errors: [], changes: {},
                  before: header('P-802', '轴', '10热处理'), after: header('P-802', '轴', '10热处理'),
                  route_summary: { counts: { operations: 1, recognized: 1, unknown: 0 }, diagnostics: [], can_confirm_route: true,
                    differences: [{ sequence: 10, change: 'retained', before: '热处理', after: '热处理', operation: keptOperation([invalid]) }] } },
                { row: 3, action: 'update', result: 'update', entity_ref: ref(803), business_code: 'P-803', has_batch_reference: false, errors: [],
                  changes: { route_raw: { before: '10热处理', after: '10外发热处理' } },
                  before: header('P-803', '套', '10热处理'), after: header('P-803', '套', '10外发热处理'),
                  route_summary: { counts: { operations: 1, recognized: 0, unknown: 1 }, diagnostics: [], can_confirm_route: true,
                    differences: [{ sequence: 10, change: 'text_corrected', before: '热处理', after: '外发热处理', operation: keptOperation([]) }] } },
                { row: 4, action: null, result: 'rejected', entity_ref: null, business_code: null, has_batch_reference: null, before: null, after: null, changes: {},
                  errors: [{ row: 4, field: 'business_code', code: 'invalid_input', message: '请填写图号。' }], route_summary: null },
              ] };
            const m = sb.mount(R.createElement(ProcessFilePreview, { data, groups: [], onGroups() {}, disabled: false }));
            const [unchanged, corrected, unknown] = mainRows(m.host, '零件操作预检').map(cells);
            assert.equal(unchanged[4], '已有批次使用');
            assert.equal(corrected[4], '未被使用');
            assert.equal(unknown[4], '—', '认不出图号的行不下引用结论');
            assert(unknown[1].startsWith('图号未识别'), unknown[1]);
            assert.equal(unknown[3], '不能提交，原因见下方。');
            const summaries = m.host.findAll(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '导入路线工序变化');
            assert.equal(summaries.length, 2, '原样回导与有改动的行都带逐道明细');
            const summaryRows = table => table.find(n => n.tagName === 'TBODY').childNodes.map(cells);
            assert.equal(summaries[0].findAll(n => n.tagName === 'TH').map(n => n.textContent).pop(), '依据 / 问题');
            assert.deepEqual(summaryRows(summaries[0]), [['10', '保留', '热处理', '热处理', '外协', '停用厂', '3', kept + invalid.message]]);
            assert.equal(summaryRows(summaries[1])[0][1], '仅更正文字，工种绑定保留');
            m.unmount();
          }

          // (b) 零件批量删除：被批次引用而被拒的行只交代请求的动作，原因在下一行；真实引用数照旧。
          {
            const before = code => ({ business_code: code, label: '盖', route_raw: null, route_parsed: 'no', remark: null, operation_count: 0, external_group_count: 0 });
            const data = { preview_ref: 'q'.repeat(32), summary: { new: 0, update: 0, unchanged: 0, delete: 1, rejected: 1 }, rows: [
              { row: 1, action: 'delete', result: 'rejected', entity_ref: ref(811), business_code: 'P-811', reference_count: 2, before: before('P-811'), after: null, changes: {},
                errors: [{ row: 1, field: 'entity_ref', code: 'constraint_conflict', message: '该零件已被批次使用，不能删除。' }] },
              { row: 2, action: 'delete', result: 'delete', entity_ref: ref(812), business_code: 'P-812', reference_count: 0, before: before('P-812'), after: null, changes: {}, errors: [] },
            ] };
            const m = sb.mount(R.createElement(ProcessActionPreview, { data }));
            const [refused, deleted] = mainRows(m.host, '零件操作预检').map(cells);
            assert.deepEqual(refused.slice(3), ['本行要删除，不能提交，原因见下方。', '2 处']);
            assert.deepEqual(deleted.slice(3), ['删除后不再存在', '0 处']);
            m.unmount();
          }

          // (c) 路线表单：仅更正文字的序号单列，不再算进保留或同序号内容变化。
          {
            routeAnswer = { meta: { snapshot_ref: tok('s') }, warnings: [], data: {
              can_confirm_route: true, normalized_input: '10: 外发热处理', counts: { operations: 1, recognized: 0, unknown: 1 }, diagnostics: [],
              baseline: { operation_count: 1, external_group_count: 0, has_published_template: true },
              changes: { added: [], removed: [], retained: [], text_corrected: [10], same_sequence_changed: [] }, affected_groups: [],
              write_context: { write_token: tok('w'), actions: ['process.route_confirm'], capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
              operations: [{ sequence: 10, op_type_name: '外发热处理', op_type_ref: otHeat, source_suggestion: 'external', supplier_ref: supHeat, supplier_label: '热处理厂',
                external_days: 3, basis: kept, issues: [], pending: null }] } };
            const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' };
            const partRead = { meta: { snapshot_ref: tok('s') }, warnings: [], data: {
              ref: pRef, business_code: 'P-801', label: '轴', fields: { route_raw: '10热处理', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 1 }, issues: [], external_groups: [],
              operations: [{ ref: ref(804), sequence: 10, label: '热处理', status: 'active' }],
              workflow: { stage: 'source', ready: false, route: confirmed, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
              write_context: null } };
            const RouteHost = () => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, partRead);
              return R.createElement(ProcessRouteEntry, { basis, command, guardOwner: 'g8', active: true, disabled: false, subjectRetired: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {} });
            };
            const m = sb.mount(R.createElement(RouteHost));
            await sb.turns();
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
            await sb.turns();
            const facts = m.host.find(n => n.attributes && 'data-process-preview' in n.attributes).findAll(n => n.tagName === 'DT')
              .map(dt => [dt.textContent, dt.parentNode.childNodes[dt.parentNode.childNodes.indexOf(dt) + 1].textContent]);
            assert.deepEqual(facts.filter(([label]) => ['保留序号', '仅更正文字，工种绑定保留', '同序号内容变化'].includes(label)),
              [['保留序号', '无'], ['仅更正文字，工种绑定保留', '10'], ['同序号内容变化', '无']]);
            m.unmount();
          }

          // (d) 工时文件：一行只漏序号、一行只漏图号，认出的那一格照常显示（认不出的为 null），按图号也搜得到。
          {
            const data = { kind: 'hours', preview_ref: 'h'.repeat(32), can_confirm: false, affected_groups: [], expires_at: '2026-10-09T09:15:00',
              columns: [['business_code', '图号'], ['sequence', '工序号'], ['unit_hours', '单件工时（小时）']].map(([key, label]) => ({ key, label })),
              summary: { new: 0, update: 0, unchanged: 0, delete: 0, rejected: 2 },
              rows: [
                { row: 2, action: 'update', result: 'rejected', entity_ref: null, business_code: 'P-821', sequence: null, before: null, after: null, changes: {},
                  errors: [{ row: 2, field: 'sequence', code: 'invalid_input', message: '请填写工序号。' }] },
                { row: 3, action: 'update', result: 'rejected', entity_ref: null, business_code: null, sequence: 20, before: null, after: null, changes: {},
                  errors: [{ row: 3, field: 'business_code', code: 'invalid_input', message: '请填写图号。' }] },
              ] };
            const m = sb.mount(R.createElement(ProcessFilePreview, { data, groups: [], onGroups() {}, disabled: false }));
            const located = () => m.host.findAll(n => n.tagName === 'TR' && n.attributes['data-quota-row'] !== undefined).map(tr => tr.childNodes[1].textContent);
            assert.deepEqual(located(), ['P-821工序 未识别', '图号未识别工序 20']);
            sb.change(m.host.find(n => n.tagName === 'INPUT' && n.attributes['aria-label'] === '查找图号或工序'), 'P-821');
            assert.deepEqual(located(), ['P-821工序 未识别']);
            m.unmount();
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report["ok"] is True


def test_b2r2_process_file_import_done_window_follows_receipt():
    """工艺文件原样导回确认后回执是 unchanged：窗内不出完成行，工时导入窗按真实逐行回执说明没有变化，不再固定说已导入、已自动更新。"""
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          let previewAnswer = null, receipt = null;
          const sb = createReact18Sandbox({
            'shared/network/transport.js': { requestKey: () => tok('1') },
            'ProcessAPI.js': { filePreview: async () => previewAnswer, command: async () => receipt },
            'ResourceMaterialContract.js': { validateFile: async () => {}, saveDownload: () => 'process.xlsx' },
            'ResourceControls.jsx': null,
            'ResourceDetailRelations.jsx': () => null,
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchReferences.jsx': { errorText: error => error.message, WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g9', confirmLeave: async () => true },
            'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, op_type_categories: {},
              outcomes: { done: action => action + '已完成。' }, download_started: name => '已开始下载 ' + name, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
          });
          const R = sb.ctx.React;
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
          sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ResourceTableFilterModel.js', 'ProcessContract.js',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'shared/ui/file-input.js',
            'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/subject-lifecycle.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'shared/ui/SavedResult.jsx',
            'ProcessStageEditor.jsx', 'ProcessActionPreview.jsx', 'ProcessFilePreview.jsx', 'ResourceForms.jsx', 'ProcessFileActions.jsx',
          ]);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          // 宿主（工艺列表 / 零件详情）的写后读结算与预检、回执文案正交：直挂组件时交空闲态。
          const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
          const writeContext = { write_token: tok('w'), capabilities: {}, blocked_reasons: [] };
          const expires = new Date(Date.now() + 10 * 60 * 1000).toISOString();
          const header = { business_code: 'P-901', label: '轴', route_raw: '10车削', remark: null };
          const kept = '保留原工序已选的实际工种“车削”、归属、供应商和工时；本次没有重新套用默认值。';
          const answers = {
            route: { data: { kind: 'route', preview_ref: 'p'.repeat(32), can_confirm: true, expires_at: expires, instructions: '核对后确认。', affected_groups: [], write_context: writeContext,
              columns: [['business_code', '图号'], ['label', '名称'], ['route_raw', '工艺路线'], ['remark', '备注']].map(([key, label]) => ({ key, label })),
              summary: { new: 0, update: 0, unchanged: 1, delete: 0, rejected: 0 },
              rows: [{ row: 2, action: 'update', result: 'unchanged', entity_ref: ref(901), business_code: 'P-901', has_batch_reference: false, errors: [], changes: {}, before: header, after: header,
                route_summary: { counts: { operations: 1, recognized: 1, unknown: 0 }, diagnostics: [], can_confirm_route: true,
                  differences: [{ sequence: 10, change: 'retained', before: '车削', after: '车削', operation: { source_suggestion: 'internal', supplier_label: null, external_days: null, basis: kept, pending: null, issues: [] } }] } }] },
              receipt: { kind: 'route', rows: [], summary: { new: 0, update: 0, unchanged: 1, delete: 0, rejected: 0 }, affected_refs: [] } },
            hours: { data: { kind: 'hours', preview_ref: 'h'.repeat(32), can_confirm: true, expires_at: expires, instructions: '核对后确认。', affected_groups: [], write_context: writeContext,
              columns: [['business_code', '图号'], ['sequence', '工序号'], ['unit_hours', '单件工时（小时）']].map(([key, label]) => ({ key, label })),
              summary: { new: 0, update: 0, unchanged: 1, delete: 0, rejected: 0 },
              rows: [{ row: 2, action: 'update', result: 'unchanged', entity_ref: ref(901), business_code: 'P-901', sequence: 10, errors: [], changes: {}, before: { unit_hours: 0.5 }, after: { unit_hours: 0.5 } }] },
              receipt: { kind: 'hours', rows: [{ row: 2, entity_ref: ref(901), business_code: 'P-901', sequence: 10, result: 'unchanged' }], summary: { new: 0, update: 0, unchanged: 1, delete: 0, rejected: 0 }, affected_refs: [] } },
          };
          const request = { scope: {}, snapshot_ref: tok('s'), page_size: 20, refs: [] };
          for (const kind of ['route', 'hours']) {
            previewAnswer = { meta: { source: 'production' }, warnings: [], data: answers[kind].data };
            receipt = { ok: true, result: 'unchanged', receipt_ref: tok('r'), replayed: false, warnings: [], data: answers[kind].receipt };
            let closed = 0;
            const windowFor = settlement => R.createElement(ProcessFileActions, { kind, mode: 'import', request, settlement, onClose() { closed++; }, onCommitted() {} });
            const m = sb.mount(windowFor(idleSettlement));
            const input = m.host.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => input[Object.keys(input).find(k => k.startsWith('__reactProps$'))].onChange({ target: { files: [{ name: kind + '.xlsx', size: 100 }], value: kind + '.xlsx' } }));
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sb.turns();
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '确认导入'));
            await sb.turns();
            // 窗内不出完成行：工时导入以逐行回执本身为完成展示，确收即出；工艺路线导入读回后由宿主关窗、在父页给导入提示（见宿主生命周期用例）。
            const doneLine = '内容没有变化，已确认。', hoursReceipt = '本次没有导入任何工时，业务数据未变化。';
            const text = m.host.textContent;
            assert(!text.includes(doneLine) && (kind === 'route' || text.includes(hoursReceipt)), kind + '：' + text);
            assert(!text.includes('已导入，系统已自动更新'), kind + '：原样导回不说已导入、已自动更新：' + text);
            // 确收后宿主重读工艺列表：读回进行中锁住「完成」，点了也不关窗，窗内只有 SavedResult 一行结算状态。
            const doneButton = () => m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '完成');
            m.render(windowFor({ loading: true, done: false, error: null, retry() {}, dismiss: () => false }));
            assert(m.host.textContent.includes('正在刷新工艺列表…'), kind + '：确收后显示正在读回工艺列表');
            assert(!m.host.textContent.includes(doneLine), kind + '：读回工艺列表期间不出完成行');
            assert.equal(doneButton().disabled, true, kind + '：读回工艺列表期间「完成」锁住');
            sb.click(doneButton());
            await sb.turns();
            assert.equal(closed, 0, kind + '：读回工艺列表期间点「完成」不关窗');
            // 读回成功：工时导入留窗，仍只有逐行回执，不另出完成行（工艺路线导入这时已由宿主关窗，窗内不经历这一态）。
            if (kind === 'hours') {
              m.render(windowFor({ loading: false, done: true, error: null, retry() {}, dismiss: () => true }));
              const settledText = m.host.textContent;
              assert(settledText.includes(hoursReceipt) && !settledText.includes(doneLine), kind + '：' + settledText);
              assert(!settledText.includes('正在刷新工艺列表') && !settledText.includes('已导入，系统已自动更新'), kind + '：' + settledText);
            }
            // 读回失败：窗口留着回执与「刷新保存结果」，「完成」解锁，关窗交给宿主（经 dismiss 补交）。
            m.render(windowFor({ loading: false, done: false, error: Object.assign(new Error('读取失败'), { code: 'read_failed' }), retry() {}, dismiss: () => true }));
            assert(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '刷新保存结果'), kind + '：读回失败给「刷新保存结果」');
            assert.equal(doneButton().disabled, false, kind + '：读回失败后「完成」可用');
            sb.click(doneButton());
            await sb.turns();
            assert.equal(closed, 1, kind + '：读回失败后点「完成」关窗交给宿主');
            m.unmount();
          }

          console.log(JSON.stringify({ ok: true }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report["ok"] is True


def test_b2r3_process_previews_follow_the_final_verdict():
    """工艺预检的勾选、承诺与逐行说明只服从最终裁决：整批不能提交时不出解除外协组、确认删除的勾选；保存不了的路线不说
    “将删除”，表单保存按钮指向待修的错误；被拒行保留文件拟改的值并写明不写入；行错误点名出错的列。"""
    script = _PROCESS_UI_SANDBOX + r"""
        (async () => {
          let previewAnswer = null, routeAnswer = null, bulkAnswer = null;
          const sb = createReact18Sandbox({
            'shared/network/transport.js': { requestKey: () => tok('1') },
            'ProcessAPI.js': {
              filePreview: async () => previewAnswer, routePreview: async () => routeAnswer, bulkPreview: async () => bulkAnswer,
              list: async () => ({ meta: { snapshot_ref: tok('s') }, warnings: [], data: { entities: [] } }),
              command: async () => ({ ok: true, receipt_ref: tok('r'), data: {} }),
            },
            'ResourceMaterialContract.js': { validateFile: async () => {}, saveDownload: () => 'process.xlsx' },
            'resource-api.js': { forNamespace: () => ({ list: async () => ({ meta: { snapshot_ref: tok('5') }, warnings: [], data: { entities: [], page: { number: 1, pages: 1, size: 200, total: 0 } } }) }) },
            'ResourceControls.jsx': null,
            'ResourceForms.jsx': { Feedback: () => null },
            'ResourceTables.jsx': { Pager: () => null },
            'WorkbenchReferences.jsx': { errorText: error => error.message, WorkbenchReference: () => null },
            'WorkbenchGuards.js': { useDirtyGuard: () => 'g10', confirmLeave: async () => true },
            'WorkbenchTerms.js': { operation_sources: { internal: '自制', external: '外协' }, merge_modes: { merged: '合并设置', separate: '分别设置' }, op_type_categories: {},
              outcomes: { done: action => action + '已完成。' }, download_started: name => '已开始下载 ' + name, refresh_latest: '刷新最新资料', accept_latest: '已核对，继续编辑' },
          });
          const R = sb.ctx.React;
          sb.ctx.FormData = class { constructor() { this.fields = new Map(); } append(key, value) { this.fields.set(key, value); } get(key) { return this.fields.get(key); } };
          sb.ctx.__wbStubs['ResourceControls.jsx'] = simpleControlsStub(R);
          const getMod = sb.load([
            'shared/contract/kit.js', 'WorkbenchFormat.js', 'resource-contract.js', 'ResourceTableFilterModel.js', 'ProcessContract.js',
            'ProcessActionContract.js', 'ProcessFileContract.js', 'ProcessRouteDraft.js', 'shared/ui/file-input.js',
            'shared/session/query.js', 'shared/session/write-basis.js', 'shared/session/command-session.js', 'shared/session/preview-session.js', 'shared/session/useImportFlow.js', 'shared/ui/ImportDialogShell.jsx', 'shared/ui/SavedResult.jsx',
            'ProcessStageEditor.jsx', 'ProcessActionPreview.jsx', 'ProcessFilePreview.jsx', 'ProcessFileActions.jsx', 'ProcessRouteEntry.jsx',
            'ProcessCollectionActions.jsx',
          ]);
          const { ProcessFileActions } = getMod('ProcessFileActions.jsx');
          // 宿主（工艺列表 / 零件详情）的写后读结算与预检、回执文案正交：直挂组件时交空闲态。
          const idleSettlement = { loading: false, done: false, error: null, retry() {}, dismiss: () => true };
          const { ProcessFilePreview } = getMod('ProcessFilePreview.jsx');
          const { ProcessRouteEntry } = getMod('ProcessRouteEntry.jsx');
          const { ProcessCollectionActions } = getMod('ProcessCollectionActions.jsx');
          const { useCommand } = getMod('shared/session/command-session.js');
          const { useWriteBasis } = getMod('shared/session/write-basis.js');
          const cells = tr => tr.childNodes.map(td => td.textContent);
          const mainRows = (root, label) => root.find(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === label)
            .find(n => n.tagName === 'TBODY').childNodes.filter(tr => tr.attributes.class !== 'rm-row-note');
          const reasonOf = (root, text) => root.find(n => n.tagName === 'BUTTON' && n.textContent === text).attributes['data-reason'];
          const writeContext = { write_token: tok('w'), capabilities: {}, blocked_reasons: [] };
          const expires = new Date(Date.now() + 10 * 60 * 1000).toISOString();
          const notWritten = '文件拟改，本行不写入';

          // (a) 路线文件：一行合法改动会解除 40～50 段，另三行被拒（路线重号、名称只填空格、整行多余列）。
          const header = (code, route) => ({ business_code: code, label: '轴', route_raw: route, remark: null });
          const kept = '保留原工序已选的实际工种“热处理”、归属、供应商和工时；本次没有重新套用默认值。';
          const op = (basis, days) => ({ source_suggestion: 'external', supplier_label: '热处理厂', external_days: days, basis, pending: null, issues: [] });
          const discarding = op(kept + '本次会解除原外协段，保存后按本序周期计算，请核对显示值。', 3.25);
          const keeping = op(kept + '按外协段 40 至 50 的统一周期计算一次；原逐序周期不参与排产。', 7);
          const group = { ref: ref(951), part_ref: ref(950), business_code: 'P-950', start_sequence: 40, end_sequence: 50, merge_mode: 'merged',
            total_days: 7, supplier_label: '热处理厂', remark: null, issues: [] };
          const valid = { row: 2, action: 'update', result: 'update', entity_ref: ref(950), business_code: 'P-950', has_batch_reference: false, errors: [],
            changes: { route_raw: { before: '40热处理50热处理', after: '40热处理' } }, before: header('P-950', '40热处理50热处理'), after: header('P-950', '40热处理'),
            route_summary: { counts: { operations: 1, recognized: 1, unknown: 0 }, diagnostics: [], can_confirm_route: true,
              differences: [{ sequence: 40, change: 'retained', before: '热处理', after: '热处理', operation: discarding },
                { sequence: 50, change: 'removed', before: '热处理', after: null, operation: null }] } };
          const repeated = { row: 3, action: 'update', result: 'rejected', entity_ref: ref(960), business_code: 'P-960', has_batch_reference: true, changes: {},
            errors: [{ row: 3, field: 'route_raw', code: 'route_invalid', message: '工艺路线无效，这批不能导入。请按下面的逐条提示改好后重新预检。' }],
            before: header('P-960', '40热处理50热处理'), after: header('P-960', '40: 热处理；40: 热处理'),
            route_summary: { counts: { operations: 2, recognized: 2, unknown: 0 }, can_confirm_route: false,
              diagnostics: [{ code: 'duplicate_sequence', severity: 'error', sequence: 40, message: '工序号40重复出现，未自动合并或丢弃。' }],
              differences: [{ sequence: 40, change: 'retained', before: '热处理', after: '热处理', operation: keeping },
                { sequence: 40, change: 'retained', before: '热处理', after: '热处理', operation: keeping },
                { sequence: 50, change: 'removed', before: '热处理', after: null, operation: null }] } };
          const blankName = { row: 4, action: 'update', result: 'rejected', entity_ref: ref(970), business_code: 'P-970', has_batch_reference: false, changes: {},
            errors: [{ row: 4, field: 'label', code: 'invalid_input', message: '只填了空格。已有名称留空表示保留，要修改请填写有效名称。' }],
            before: header('P-970', '10车削'), after: null, route_summary: null };
          const extra = { row: 5, action: 'update', result: 'rejected', entity_ref: ref(971), business_code: 'P-971', has_batch_reference: false, changes: {},
            errors: [{ row: 5, field: 'columns', code: 'invalid_input', message: '这一行有表头里没有的多余列。请删掉多余的列后重新导入。' }],
            before: header('P-971', '10车削'), after: null, route_summary: null };
          const routeData = (rows, canConfirm) => ({ meta: { source: 'production' }, warnings: [], data: { kind: 'route', preview_ref: 'p'.repeat(32),
            can_confirm: canConfirm, expires_at: expires, instructions: '核对后确认。', affected_groups: [group], write_context: writeContext,
            columns: [['business_code', '图号'], ['label', '名称'], ['route_raw', '工艺路线'], ['remark', '备注']].map(([key, label]) => ({ key, label })),
            summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: rows.length - 1 }, rows } });
          {
            previewAnswer = routeData([valid, repeated, blankName, extra], false);
            const request = { scope: {}, snapshot_ref: tok('s'), page_size: 20, refs: [] };
            const m = sb.mount(R.createElement(ProcessFileActions, { kind: 'route', mode: 'import', request, settlement: idleSettlement, onClose() {}, onCommitted() {} }));
            const input = m.host.find(n => n.tagName === 'INPUT' && n.attributes.type === 'file');
            sb.ctx.ReactDOM.flushSync(() => input[Object.keys(input).find(k => k.startsWith('__reactProps$'))].onChange({ target: { files: [{ name: 'route.xlsx', size: 100 }], value: 'route.xlsx' } }));
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '开始预检'));
            await sb.turns();
            // 整批不能提交：外协组的事实照常显示，解除勾选（全部与逐组）都不出现。
            const groups = () => m.host.find(n => n.tagName === 'SECTION' && n.attributes['aria-label'] === '受影响的外协组');
            assert.equal(groups().findAll(n => n.tagName === 'INPUT').length, 0, groups().textContent);
            for (const fact of ['P-950', '40 至 50', '7 天', '热处理厂']) assert(groups().textContent.includes(fact), fact + '：' + groups().textContent);
            assert(!groups().textContent.includes('同意解除'), groups().textContent);
            assert.equal(reasonOf(m.host, '确认导入'), '预检含有不能提交的行，本次全部不提交。');
            // 被拒且有拟值的行保留拟值作对照并写明不写入；合法行照旧显示预案；没拟值的被拒行沿用原说法。
            const [legal, refused, blank, whole] = mainRows(m.host, '零件操作预检').map(cells);
            assert(refused[3].startsWith(notWritten) && refused[3].includes('40: 热处理；40: 热处理'), refused[3]);
            assert(!legal[3].includes(notWritten) && legal[3].includes('40热处理'), legal[3]);
            assert.equal(blank[3], '本行要修改，不能提交，原因见下方。');
            assert.equal(whole[3], '本行要修改，不能提交，原因见下方。');
            // 行错误点名出错的列；整行错误只写行号。
            const errors = m.host.findAll(n => n.tagName === 'DIV' && n.attributes.class === 'rm-danger' && n.textContent.startsWith('第 ')).map(n => n.textContent);
            assert.deepEqual(errors, ['第 3 行 · 工艺路线：工艺路线无效，这批不能导入。请按下面的逐条提示改好后重新预检。',
              '第 4 行 · 名称：只填了空格。已有名称留空表示保留，要修改请填写有效名称。', '第 5 行：这一行有表头里没有的多余列。请删掉多余的列后重新导入。']);
            // 能保存的路线照旧写“将删除”；保存不了的路线只说本稿未列此序，保留序照原段周期。
            const [legalSummary, refusedSummary] = m.host.findAll(n => n.tagName === 'TABLE' && n.attributes['aria-label'] === '导入路线工序变化')
              .map(table => table.find(n => n.tagName === 'TBODY').childNodes.map(cells));
            assert.deepEqual(legalSummary[1], ['50', '删除', '热处理', '将删除', '—', '—', '—', '—']);
            assert.deepEqual(refusedSummary[2], ['50', '未列出', '热处理', '本稿未列此序', '—', '—', '—', '—']);
            assert.deepEqual(refusedSummary.slice(0, 2).map(row => row[6]), ['7', '7']);

            // 去掉被拒行后整批可提交：组照旧显示，并要求逐组勾选解除。
            previewAnswer = routeData([valid], true);
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检'));
            await sb.turns();
            assert.equal(groups().findAll(n => n.tagName === 'INPUT').length, 2, '全部核对与逐组解除两处勾选');
            assert(groups().textContent.includes('同意解除'), groups().textContent);
            assert.equal(reasonOf(m.host, '确认导入'), '请逐项核对并勾选全部受影响的外协组，未自动解除任何组。');
            m.unmount();
          }

          // (b) 工时文件：错格点名到列；同一工序重复填两个工时的两行保留拟值并写明不写入；合法行照旧。
          {
            const columns = [['business_code', '图号'], ['sequence', '工序'], ['op_type_name', '工种'], ['unit_hours', '单件工时(h)']].map(([key, label]) => ({ key, label }));
            const facts = unit => ({ business_code: 'P-980', sequence: 10, op_type_name: '车削', unit_hours: unit });
            const duplicate = first => ({ row: 0, field: 'sequence', code: 'duplicate_entry', message: '同一图号和工序在文件中重复，第一次出现在第 ' + first + ' 行。请合并重复行后重新导入。' });
            const data = { kind: 'hours', preview_ref: 'h'.repeat(32), can_confirm: false, affected_groups: [], expires_at: expires, columns,
              summary: { new: 0, update: 1, unchanged: 0, delete: 0, rejected: 4 },
              rows: [
                { row: 2, action: 'update', result: 'rejected', entity_ref: ref(980), business_code: 'P-980', sequence: 10, before: facts(0.125), after: facts(2),
                  changes: { unit_hours: { before: 0.125, after: 2 } }, errors: [duplicate(2)] },
                { row: 3, action: 'update', result: 'rejected', entity_ref: ref(980), business_code: 'P-980', sequence: 10, before: facts(0.125), after: facts(3),
                  changes: { unit_hours: { before: 0.125, after: 3 } }, errors: [duplicate(2)] },
                { row: 4, action: 'update', result: 'rejected', entity_ref: ref(980), business_code: 'P-980', sequence: 20, before: facts(0.5), after: null, changes: {},
                  errors: [{ row: 4, field: 'op_type_name', code: 'invalid_input', message: '这一列只用来核对原记录，改不了归属、工种或外协组范围。' }] },
                { row: 5, action: 'update', result: 'rejected', entity_ref: ref(980), business_code: 'P-980', sequence: 30, before: facts(0.5), after: null, changes: {},
                  errors: [{ row: 5, field: 'input', code: 'stage_not_ready', message: '目标工序的归属尚未齐全，请先补齐归属。' }] },
                { row: 6, action: 'update', result: 'update', entity_ref: ref(980), business_code: 'P-980', sequence: 40, before: facts(0.5), after: facts(1),
                  changes: { unit_hours: { before: 0.5, after: 1 } }, errors: [] },
              ] };
            const m = sb.mount(R.createElement(ProcessFilePreview, { data, groups: [], onGroups() {}, disabled: false }));
            const rows = m.host.findAll(n => n.tagName === 'TR' && n.attributes['data-quota-row'] !== undefined).map(cells);
            assert.deepEqual(rows.map(row => row[2]), [
              '不能提交工序：' + duplicate(2).message, '不能提交工序：' + duplicate(2).message,
              '不能提交工种：这一列只用来核对原记录，改不了归属、工种或外协组范围。', '不能提交目标工序的归属尚未齐全，请先补齐归属。', '待导入']);
            assert(rows[0][4].startsWith(notWritten) && rows[0][4].endsWith('2'), rows[0][4]);
            assert(rows[1][4].startsWith(notWritten) && rows[1][4].endsWith('3'), rows[1][4]);
            assert(!rows[4][4].includes(notWritten) && rows[4][4].endsWith('1'), rows[4][4]);
            m.unmount();
          }

          // (c) 路线表单：保存不了的路线，保存按钮指向待修的错误；本稿没列的原序号不说成移除。
          {
            routeAnswer = { meta: { snapshot_ref: tok('s') }, warnings: [], data: {
              can_confirm_route: false, normalized_input: '40: 热处理；40: 热处理', counts: { operations: 2, recognized: 2, unknown: 0 },
              diagnostics: [{ code: 'duplicate_sequence', severity: 'error', sequence: 40, message: '工序号40重复出现，未自动合并或丢弃。' }],
              baseline: { operation_count: 2, external_group_count: 1, has_published_template: true },
              changes: { added: [], removed: [50], retained: [40, 40], text_corrected: [], same_sequence_changed: [] }, affected_groups: [],
              write_context: { write_token: tok('w'), actions: ['process.route_confirm'], capabilities: { 'process.route_confirm': true }, blocked_reasons: [] },
              operations: [40, 40].map(sequence => ({ sequence, op_type_name: '热处理', op_type_ref: ref(990), supplier_ref: ref(991), ...keeping })) } };
            const confirmed = { state: 'confirmed', confirmed_at: '2026-10-12T08:00:00Z' };
            const partRead = { meta: { snapshot_ref: tok('s') }, warnings: [], data: {
              ref: ref(960), business_code: 'P-960', label: '轴', fields: { route_raw: '40热处理50热处理', route_parsed: 'yes', remark: '' },
              relationships: { batch_count: 0, operation_count: 2 }, issues: [], external_groups: [],
              operations: [{ ref: ref(961), sequence: 40, label: '热处理', status: 'active' }, { ref: ref(962), sequence: 50, label: '热处理', status: 'active' }],
              workflow: { stage: 'source', ready: false, route: confirmed, source: { state: 'unconfirmed', confirmed_at: null }, hours: { state: 'locked', confirmed_at: null } },
              write_context: null } };
            const RouteHost = () => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              const basis = useWriteBasis(command.ledger, partRead);
              return R.createElement(ProcessRouteEntry, { basis, command, guardOwner: 'g10', active: true, disabled: false, subjectRetired: false, settlement: { loading: false, done: false, error: null, retry() {}, dismiss: () => true }, onDirty() {}, onReloadPart: async () => null, reloadingPart: false, onClose() {} });
            };
            const m = sb.mount(R.createElement(RouteHost));
            await sb.turns();
            assert.equal(reasonOf(m.host, '保存路线'), '请先完成当前路线预检。');
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '预检路线'));
            await sb.turns();
            assert.equal(reasonOf(m.host, '保存路线'), '路线预检还有错误，请按预检里的错误提示改好后重新预检。');
            const facts = m.host.find(n => n.attributes && 'data-process-preview' in n.attributes).findAll(n => n.tagName === 'DT').map(dt => dt.textContent);
            assert(facts.includes('本稿未列的原序号') && !facts.includes('移除序号'), facts.join('|'));
            m.unmount();
          }

          // (d) 零件删除窗（单选与批量共用）：整批不能提交时不出“确认删除这些零件”勾选，逐行事实与原因照常显示。
          {
            const before = code => ({ business_code: code, label: '盖', route_raw: null, route_parsed: 'no', remark: null, operation_count: 0, external_group_count: 0 });
            const refused = { row: 1, action: 'delete', result: 'rejected', entity_ref: ref(931), business_code: 'P-931', reference_count: 2, before: before('P-931'), after: null, changes: {},
              errors: [{ row: 1, field: 'entity_ref', code: 'constraint_conflict', message: '该零件已被批次使用，不能删除。' }] };
            const deleted = { row: 2, action: 'delete', result: 'delete', entity_ref: ref(932), business_code: 'P-932', reference_count: 0, before: before('P-932'), after: null, changes: {}, errors: [] };
            // 已失效的零件认不出是哪一条，关联数未知（共用行构造给 reference_count: null）。
            const gone = { row: 3, action: 'delete', result: 'rejected', entity_ref: ref(933), business_code: null, reference_count: null, before: null, after: null, changes: {},
              errors: [{ row: 3, field: 'entity_ref', code: 'entity_not_found', message: '零件已不存在，请返回列表重新选择。' }] };
            const bulk = (rows, canConfirm) => ({ meta: { snapshot_ref: tok('s') }, warnings: [], data: { preview_ref: tok('p'), expires_at: expires, can_confirm: canConfirm,
              summary: { new: 0, update: 0, unchanged: 0, delete: 1, rejected: rows.length - 1 }, rows, write_context: writeContext } });
            const processList = { meta: { source: 'production', snapshot_ref: tok('2') }, data: { create_context: { write_token: tok('c'), capabilities: { 'process.create': true }, blocked_reasons: [] } } };
            const CollectionHost = props => {
              const command = useCommand(sb.ctx.__wbStubs['ProcessAPI.js']);
              return R.createElement(ProcessCollectionActions, { ...props, command, basis: useWriteBasis(command.ledger, processList) });
            };
            bulkAnswer = bulk([refused, deleted, gone], false);
            const m = sb.mount(R.createElement(CollectionHost, { request: { mode: 'bulk', source: 'production', scope: {}, snapshot_ref: tok('2'), page_size: 30, refs: [ref(931), ref(932), ref(933)] },
              onClose() {}, onCommitted() {}, onOpen() {} }));
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '检查删除范围'));
            await sb.turns();
            const ack = () => m.host.find(n => n.tagName === 'LABEL' && n.textContent.includes('确认删除这些零件'));
            assert(!ack(), '整批不能提交时不出确认删除勾选');
            assert.equal(reasonOf(m.host, '确认删除'), '预检含有不能提交的行，本次全部不提交。');
            // 被使用一格：可删零件给真实数量，已失效的零件显示“—”而不是拼出数量。
            assert.deepEqual(mainRows(m.host, '零件操作预检').map(tr => cells(tr).slice(3)),
              [['本行要删除，不能提交，原因见下方。', '2 处'], ['删除后不再存在', '0 处'], ['本行要删除，不能提交，原因见下方。', '—']]);
            assert(mainRows(m.host, '零件操作预检')[2].childNodes[1].textContent.startsWith('原零件已不存在'));
            assert(m.host.textContent.includes('第 1 行：该零件已被批次使用，不能删除。'), m.host.textContent);
            assert(m.host.textContent.includes('第 3 行：零件已不存在，请返回列表重新选择。'), m.host.textContent);
            bulkAnswer = bulk([deleted], true);
            sb.click(m.host.find(n => n.tagName === 'BUTTON' && n.textContent === '重新预检'));
            await sb.turns();
            assert(ack(), '整批可删时要求勾选确认');
            assert.equal(reasonOf(m.host, '确认删除'), '请先核对并勾选完整删除范围。');
            m.unmount();
          }

          console.log(JSON.stringify({ ok: true, done: 'b2r3-process-verdicts' }));
        })().catch(err => { console.error(err && err.stack ? err.stack : err); process.exit(1); });
    """
    report = _run_node(script)
    assert report == {"ok": True, "done": "b2r3-process-verdicts"}


def test_strict_icon_registry_and_non_table_scroll_shadows():
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');

        const root = process.cwd();
        const appDir = path.join(root, 'frontend/workbench/app');
        const compiled = compile({
          sources: ['shared/ui/icons.jsx', 'WorkbenchScrollShadows.js'].map(name => ({
            path: name,
            code: fs.readFileSync(path.join(appDir, name), 'utf8'),
          })),
          check_combined: false,
        });

        const React = {
          createElement(type, props, ...children) {
            const flat = children.flat(Infinity);
            return { type, props: { ...(props || {}), children: flat.length <= 1 ? flat[0] : flat } };
          },
        };
        const observed = new Set();
        let resizeCb = null, mutationCb = null;
        const w = vm.createContext({
          React,
          ResizeObserver: class {
            constructor(cb) { resizeCb = cb; }
            observe(node) { observed.add(node); }
            unobserve(node) { observed.delete(node); }
            disconnect() { observed.clear(); }
          },
          MutationObserver: class {
            constructor(cb) { mutationCb = cb; }
            observe() {}
            disconnect() {}
          },
        });
        w.window = w;
        for (const out of compiled.outputs) vm.runInContext(out.code, w, { filename: out.path });

        const icons = w.__wbRuntime.getModule('shared/ui/icons.jsx');
        assert.equal(icons.default, undefined, 'shared/ui/icons.jsx retires default export');
        for (const name of ['panel-right-open', 'panel-right-close', 'refresh-cw', 'rotate-ccw', 'file-input', 'plus', 'arrow-left', 'chevron-up']) {
          const el = icons.WorkbenchIcon({ name });
          assert.equal(el.type, 'svg');
          const kids = Array.isArray(el.props.children) ? el.props.children : [el.props.children].filter(Boolean);
          assert(kids.length > 0, name + ' must render SVG primitives');
        }
        const truck = icons.WorkbenchIcon({ name: 'truck' });
        assert.equal(truck.props.children.filter(c => c.type === 'circle').length, 2, 'truck keeps both wheel circles');
        const isUnknownIcon = err => err && err.name === 'TypeError' && /Unknown workbench icon/.test(err.message);
        for (const bad of ['nonexistent-icon', '', undefined, 'toString', 'save', 'upload', 'check-check', 'file-plus']) {
          assert.throws(() => icons.getIconNodes(bad), isUnknownIcon);
          assert.throws(() => icons.WorkbenchIcon({ name: bad }), isUnknownIcon);
          assert.throws(() => icons.Ico({ name: bad }), isUnknownIcon);
          assert.throws(() => icons.SMIcon({ name: bad }), isUnknownIcon);
        }
        assert.throws(() => icons.TransferIcon({ kind: 'unknown' }), isUnknownIcon);

        // Non-table .wb-table-frame (e.g. .pf-picker-list.wb-table-frame) observes firstElementChild and refreshes on child mutations.
        const attrs = new Map(), listeners = new Map();
        const row1 = { nodeType: 1, matches: () => false, querySelectorAll: () => [], closest: s => s === '.wb-table-frame' ? frame : null };
        const row2 = { nodeType: 1, matches: () => false, querySelectorAll: () => [], closest: s => s === '.wb-table-frame' ? frame : null };
        const frame = {
          nodeType: 1, isConnected: true, scrollWidth: 800, clientWidth: 400, scrollLeft: 0,
          firstElementChild: null,
          matches: s => s === '.wb-table-frame',
          closest: s => s === '.wb-table-frame' ? frame : null,
          querySelector: () => null,
          querySelectorAll: () => [],
          hasAttribute: k => attrs.has(k),
          setAttribute: (k, v) => attrs.set(k, v),
          removeAttribute: k => attrs.delete(k),
          addEventListener: (k, fn) => listeners.set(k, fn),
          removeEventListener: k => listeners.delete(k),
        };
        const container = { nodeType: 1, matches: () => false, querySelectorAll: () => [frame] };
        const shadows = w.__wbRuntime.getModule('WorkbenchScrollShadows.js').default;
        const dispose = shadows.attach(container);
        assert.equal(attrs.has('data-overflow-right'), true);
        assert.equal(attrs.has('data-overflow-left'), false);
        assert(observed.has(frame) && !observed.has(row1));
        frame.firstElementChild = row1;
        mutationCb([{ target: frame, addedNodes: [row1], removedNodes: [] }]);
        assert(observed.has(row1), 'firstElementChild is observed when no table exists');
        frame.scrollLeft = 100;
        listeners.get('scroll')();
        assert.equal(attrs.has('data-overflow-left'), true);
        assert.equal(attrs.has('data-overflow-right'), true);
        frame.firstElementChild = row2;
        frame.scrollWidth = 400; frame.scrollLeft = 0;
        mutationCb([{ target: frame, addedNodes: [row2], removedNodes: [row1] }]);
        assert(!observed.has(row1) && observed.has(row2));
        assert.equal(attrs.has('data-overflow-left'), false);
        assert.equal(attrs.has('data-overflow-right'), false);
        dispose();
        assert.equal(observed.size, 0);

        // data-sticky-release：带 data-sticky-actions 的表框在横向溢出、且中间业务列的可视宽被贴边的键列与操作列挤到不足 160px 时，
        //   先释放操作列（"right"），仍不够连键列一起释放（"both"）；表框变宽或不再溢出时恢复贴边。右侧详情抽屉里的表框恒为 "both"。
        {
          const stickyAttrs = new Map();
          const head = width => ({ nodeType: 1, getBoundingClientRect: () => ({ width }), closest: () => stickyFrame });
          const keyHead = head(120), actionHead = head(140), table = { nodeType: 1, closest: () => stickyFrame };
          const stickyFrame = {
            nodeType: 1, scrollWidth: 1200, clientWidth: 600, scrollLeft: 0, firstElementChild: table,
            matches: s => s === '.wb-table-frame', closest: s => s === '.wb-table-frame' ? stickyFrame : null,
            querySelector: s => s === 'table' ? table : null,
            querySelectorAll: s => s.endsWith('th.wb-col-key') ? [keyHead] : s.endsWith('th.wb-col-actions') ? [actionHead] : [],
            hasAttribute: k => k === 'data-sticky-actions' || stickyAttrs.has(k), getAttribute: k => stickyAttrs.has(k) ? stickyAttrs.get(k) : null,
            setAttribute: (k, v) => stickyAttrs.set(k, v), removeAttribute: k => stickyAttrs.delete(k),
            addEventListener() {}, removeEventListener() {},
          };
          const disposeSticky = shadows.attach({ nodeType: 1, matches: () => false, querySelectorAll: () => [stickyFrame] });
          const resizeFrame = () => resizeCb([{ target: stickyFrame }]);
          const release = () => stickyAttrs.has('data-sticky-release') ? stickyAttrs.get('data-sticky-release') : null;
          assert(observed.has(keyHead) && observed.has(actionHead), '首行固定列表头纳入尺寸观察');
          assert.equal(release(), null, '中间可视宽 600 − 120 − 140 = 340 ≥ 160：左右都贴边');
          stickyFrame.clientWidth = 400; resizeFrame();
          assert.equal(release(), 'right', '400 − 120 − 140 = 140 < 160、只扣键列还剩 280：先释放操作列');
          stickyFrame.clientWidth = 250; resizeFrame();
          assert.equal(release(), 'both', '250 − 120 = 130 < 160：连键列一起释放');
          stickyFrame.clientWidth = 400; resizeFrame();
          assert.equal(release(), 'right', '表框变宽回 400：键列恢复贴边');
          stickyFrame.clientWidth = 600; resizeFrame();
          assert.equal(release(), null, '表框变宽回 600：操作列也恢复贴边');
          stickyFrame.clientWidth = 250; stickyFrame.scrollWidth = 250; resizeFrame();
          assert.equal(release(), null, '不横向溢出时不释放');
          disposeSticky();
          assert.equal(release(), null, '卸载时移除释放标记');
          const drawerAttrs = new Map();
          const drawerFrame = {
            nodeType: 1, scrollWidth: 300, clientWidth: 300, scrollLeft: 0, firstElementChild: null,
            matches: s => s === '.wb-table-frame', closest: s => s === '.wb-table-frame' ? drawerFrame : s === '.wb-detail' ? {} : null,
            querySelector: () => null, querySelectorAll: () => [],
            hasAttribute: k => k === 'data-sticky-actions' || drawerAttrs.has(k), getAttribute: k => drawerAttrs.has(k) ? drawerAttrs.get(k) : null,
            setAttribute: (k, v) => drawerAttrs.set(k, v), removeAttribute: k => drawerAttrs.delete(k),
            addEventListener() {}, removeEventListener() {},
          };
          const disposeDrawer = shadows.attach({ nodeType: 1, matches: () => false, querySelectorAll: () => [drawerFrame] });
          assert.equal(drawerAttrs.get('data-sticky-release'), 'both', '右侧详情抽屉里的表框恒为 both（不溢出也一样）');
          disposeDrawer();
          assert.equal(drawerAttrs.has('data-sticky-release'), false);
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report == {"ok": True}


def test_unified_shell_scroll_ownership_and_detail_viewport_visibility():
    def _exact_media_rule(rules, selector, media, prop=None):
        found = [rule for rule in rules if _css_key(selector) in map(_css_key, rule.selectors)
                 and rule.media == media and (prop is None or prop in rule.decls)]
        assert len(found) == 1, (selector, media, found)
        return found[0]

    shell, controls, shared = _style_rules("10-shell.css"), _style_rules("20-controls.css"), _style_rules("22-shared-controls.css")
    inline = _style_rules("index-inline.css")
    # 1. 全视口单一壳层滚动坐标系（精确匹配 @media screen，不允许收窄到 max-height 条件）：
    #    顶栏在滚动区外、.page-content 为唯一页面滚动容器且建定位包含块、根节点 data-wb-scroll-lock 控制滚锁，矮屏填满链与打印解除保留。
    inline_header = _style_rule(inline, ".top-header")
    assert "position" not in inline_header.decls and inline_header.decls["flex"] == ("none", False)
    screen_main = _exact_media_rule(shell, "body.aps-workbench .main-content", "@media screen")
    assert (screen_main.decls["height"], screen_main.decls["min-height"], screen_main.decls["overflow"]) == (("100vh", False), ("0", False), ("hidden", False))
    shell_header = _exact_media_rule(shell, "body.aps-workbench .top-header", None)
    assert "position" not in shell_header.decls and "flex" not in shell_header.decls
    assert not any(_css_key("body.aps-workbench .top-header") in map(_css_key, rule.selectors) and rule.media == "@media screen" for rule in shell)
    screen_page = _exact_media_rule(shell, "body.aps-workbench .page-content", "@media screen")
    for prop, expected in (("position", ("relative", False)), ("flex", ("1 1 auto", False)), ("min-height", ("0", False)),
                           ("overflow", ("auto", False)), ("scrollbar-gutter", ("stable", False))):
        assert screen_page.decls[prop] == expected
    for lock_sel in ('html[data-wb-scroll-lock="true"]', 'html[data-wb-scroll-lock="true"] body',
                     'html[data-wb-scroll-lock="true"] body.aps-workbench .page-content'):
        assert _exact_media_rule(shell, lock_sel, "@media screen").decls["overflow"] == ("hidden", False)
    short_page = _exact_media_rule(shell, "body.aps-workbench .page-content:has(.wb-fill-viewport)", "@media screen and (max-height: 820px)")
    assert (short_page.decls["display"], short_page.decls["flex-direction"], short_page.decls["padding-top"], short_page.decls["padding-bottom"]) == (
        ("flex", False), ("column", False), ("12px", False), ("12px", False)
    )
    assert not any("scrollbar-gutter" in rule.decls for rule in shared)
    print_main = _exact_media_rule(controls, "body.aps-workbench .main-content", "@media print")
    print_page = _exact_media_rule(controls, "body.aps-workbench .page-content", "@media print")
    assert (print_main.decls["height"], print_main.decls["overflow"]) == (("auto", False), ("visible", False))
    assert (print_page.decls["height"], print_page.decls["overflow"], print_page.decls["scrollbar-gutter"]) == (("auto", False), ("visible", False), ("auto", False))
    # 2. 清理局部 60px 顶栏补偿，保留有效阅读留白与相对 .page-content 的 sticky 偏移与限高。
    assert _style_rule(shared, "body.aps-workbench .wb-detail").decls["scroll-margin-top"] == ("16px", False)
    assert _style_rule(_style_rules("34-run-resources.css"), ".rd-workspace .rres-selected-window h3").decls["scroll-margin-top"] == ("16px", False)
    assert _style_rule(_style_rules("35-field.css"), ".field-workspace .field-editor").decls["scroll-margin-top"] == ("16px", False)
    assert _style_rule(_style_rules("36-decision-history.css"), ".decision-history-workspace [data-history-detail-title]").decls["scroll-margin-top"] == ("16px", False)
    for name, selector in (("33-gantt-foundation.css", ".plan-inspector"), ("39-gantt-details.css", "body.aps-workbench .wb-gantt-detail-layout .wb-gantt-detail-panel")):
        rule = _style_rule(_style_rules(name), selector, prop="top")
        assert rule.decls["top"] == ("16px", False)
        assert rule.decls["max-height"] == ("calc(100vh - var(--wb-header-height) - 32px)", False)
    # 3. WorkbenchDetailPanel / FieldDetail 可见性三态（可见 / 上越界 / 下越界）与 WorkbenchShell 冷启动无焦点键盘滚动。
    report = _run_node(
        r"""
        'use strict';
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const path = require('node:path');
        const vm = require('node:vm');
        const { compile } = require('./scripts/workbench/compile.cjs');
        const { createHookHost } = require('./tests/_support/hook_host.cjs');

        const appDir = path.join(process.cwd(), 'frontend/workbench/app');
        const compiled = compile({
          sources: ['WorkbenchDetailPanel.jsx', 'FieldDetail.jsx', 'shell/main.jsx'].map(name => ({ path: name, code: fs.readFileSync(path.join(appDir, name), 'utf8') })),
          check_combined: false,
        });

        const plain = value => JSON.parse(JSON.stringify(value));

        // 3a. WorkbenchDetailPanel 相对 .page-content 覆盖可见 / 上越界 / 下越界三态，保留 preventScroll 与关闭焦点归还。
        {
          let headingRect = { top: 64, bottom: 96 }, scrollerRect = { top: 60, bottom: 720 };
          let headerQueries = 0;
          const focusCalls = [], scrollCalls = [], triggerFocus = [];
          const scroller = { getBoundingClientRect: () => scrollerRect };
          const panelDom = {
            contains: () => false,
            closest: sel => (sel === '.page-content' ? scroller : null),
            scrollIntoView: opts => scrollCalls.push(opts),
          };
          const headingDom = {
            focus: opts => focusCalls.push(opts),
            getBoundingClientRect: () => headingRect,
          };
          const trigger = { isConnected: true, disabled: false, getClientRects: () => [{ width: 80, height: 32 }], focus: opts => triggerFocus.push(opts) };
          const host = createHookHost(), scope = host.scope();
          const React = {
            ...host.hooks, Fragment: 'fragment',
            createElement(type, props, ...children) {
              if (type === 'aside' && props && props.ref) props.ref.current = panelDom;
              if (type === 'h2' && props && props.ref) props.ref.current = headingDom;
              return { type, props: { ...(props || {}), children } };
            },
          };
          const ctx = vm.createContext({
            React, innerHeight: 720, queueMicrotask,
            document: {
              activeElement: trigger, body: {},
              querySelector: sel => { if (sel === '.top-header') headerQueries++; return null; },
            },
            __wbStubs: {
              'ResourceControls.jsx': { Button: 'button' },
              'shared/ui/detail-stack.js': { useDetailStack: () => () => false },
            },
          });
          vm.runInContext(compiled.outputs[0].code, ctx);
          const { WorkbenchDetailPanel } = ctx.__wbRuntime.getModule('WorkbenchDetailPanel.jsx');
          scope.render('panel', () => WorkbenchDetailPanel({ title: '详情', detailKey: 'k1', onClose() {}, children: 'body' }));
          scope.flush();
          assert.equal(headerQueries, 0, 'WorkbenchDetailPanel 不再查询 .top-header');
          assert.deepEqual(plain(focusCalls), [{ preventScroll: true }], '标题聚焦保留 preventScroll');
          assert.equal(scrollCalls.length, 0, '可见态：标题在 .page-content [60, 720] 内时不滚动');
          headingRect = { top: 48, bottom: 80 };
          scope.render('panel', () => WorkbenchDetailPanel({ title: '详情', detailKey: 'k2', onClose() {}, children: 'body' }));
          scope.flush();
          assert.deepEqual(plain(scrollCalls), [{ block: 'start', inline: 'nearest' }], '上越界：标题滚出 .page-content 上缘（48 < 60）时滚入');
          headingRect = { top: 700, bottom: 736 };
          scope.render('panel', () => WorkbenchDetailPanel({ title: '详情', detailKey: 'k3', onClose() {}, children: 'body' }));
          scope.flush();
          assert.deepEqual(plain(scrollCalls), [{ block: 'start', inline: 'nearest' }, { block: 'start', inline: 'nearest' }], '下越界：标题底超出 .page-content 下缘（736 > 720）时滚入');
          scope.unmount();
          await Promise.resolve();
          assert.deepEqual(plain(triggerFocus), [{ preventScroll: true }], '关闭卸载后无滚归还焦点给触发按钮');
        }

        // 3b. FieldDetail 相对 .page-content 覆盖可见 / 上越界 / 下越界三态（同任务新快照重读，符合生产 key 语义）。
        {
          let detailRect = { top: 64, bottom: 260 }, scrollerRect = { top: 60, bottom: 600 };
          const scrollCalls = [];
          const scroller = { getBoundingClientRect: () => scrollerRect };
          const detailDom = {
            closest: sel => (sel === '.page-content' ? scroller : null),
            getBoundingClientRect: () => detailRect,
            scrollIntoView: opts => scrollCalls.push(opts),
          };
          const host = createHookHost(), scope = host.scope();
          const React = {
            ...host.hooks, Fragment: 'fragment',
            createElement(type, props, ...children) {
              if (type === 'section' && props && props.ref) props.ref.current = detailDom;
              return { type, props: { ...(props || {}), children } };
            },
          };
          const makeTask = () => ({
            task_ref: 't1', plan_ref: 'p', operation_ref: 'o', batch_id: 'B1', operation_label: '10', quantity: 1, batch_quantity: 1,
            source: 'internal', planned_start: '2026-10-20T08:00:00', planned_end: '2026-10-20T09:00:00',
            execution: { execution_state: 'started', data_gaps: [], voided_reports: [], reports: [], write_context: { capabilities: {}, blocked_reasons: [] } },
          });
          let currentRead = { data: { task: makeTask() } };
          const ctx = vm.createContext({
            React, innerHeight: 900, innerWidth: 1280,
            __wbStubs: {
              'FieldContract.js': { pieceLabel: () => '整批', quantity: String, quantityReasons: {}, blocked: () => '', date: String, display: String, hours: String, reportActions: {}, fields: [] },
              'FieldAPI.js': {}, 'FieldControls.jsx': { Button: 'button', ErrorBox: 'err', Issues: 'issues', State: 'state' },
              'WorkbenchControls.jsx': { usePrintLayout: () => false }, 'GanttPresentation.js': {}, 'PointContract.js': {}, 'PointGanttModel.js': {},
              'GanttPresentationUI.jsx': {}, 'PointGantt.jsx': {}, 'WorkbenchReferences.jsx': { WorkbenchReference: 'ref' },
              'WorkbenchTerms.js': { report_sources: {} }, 'ArrangementExecutor.js': { isExternal: () => false, slot: (_s, v) => v },
              'WorkbenchFormat.js': { currentReportValue: v => v, resourceLabel: () => '' }, 'WorkbenchDatePickerModel.js': {},
              'shared/session/query.js': { useQuery: () => ({ loading: false, result: currentRead, shown: currentRead, error: null }) },
              'shared/session/write-basis.js': { useWriteBasis: (_l, r) => ({ current: r }) },
              'shared/session/subject-lifecycle.js': { isEntityNotFound: () => false },
              'shared/contract/kit.js': { failure: m => new Error(m) },
              'ResourceControls.jsx': { EmptyState: 'empty', Field: 'field', focusFirstInvalid() {} },
              'FieldVoidEditor.jsx': 'void', 'FieldEditor.jsx': 'editor',
            },
          });
          ctx.window = ctx;
          vm.runInContext(compiled.outputs[1].code, ctx);
          const { FieldDetail } = ctx.__wbRuntime.getModule('FieldDetail.jsx');
          const props = snapshot => ({
            taskRef: 't1', scope: {}, snapshot, command: { busy: false, ledger: {} }, editor: null, retained: null,
            taskOutOfScope: false, reportRetired: false, isCurrentOfficial: false, refreshing: false, progress: { locked: false },
            onTaskStatus() {}, onDraft() {}, onEdit() {}, onCloseEditor() {}, onNavigate() {}, nextDraft: null, onContinueReady() {}, onRefresh() {},
          });
          scope.render('fd:t1', () => FieldDetail(props('s1')));
          scope.flush();
          assert.equal(scrollCalls.length, 0, '可见态：详情顶端在 .page-content [60, 480] 内时不滚');
          detailRect = { top: 42, bottom: 240 };
          currentRead = { data: { task: makeTask() } };
          scope.render('fd:t1', () => FieldDetail(props('s2')));
          scope.flush();
          assert.deepEqual(plain(scrollCalls), [{ block: 'start', inline: 'nearest' }], '上越界：详情顶端滚出 .page-content 上缘（42 < 60）时滚入');
          detailRect = { top: 490, bottom: 700 };
          currentRead = { data: { task: makeTask() } };
          scope.render('fd:t1', () => FieldDetail(props('s3')));
          scope.flush();
          assert.deepEqual(plain(scrollCalls), [{ block: 'start', inline: 'nearest' }, { block: 'start', inline: 'nearest' }], '下越界：详情顶端超出 .page-content 下缘保留区（490 > 600 - 120）时滚入');
          scope.unmount();
        }

        // 3c. A2 + C3：冷启动及切页后无内容焦点（activeElement 与 target 均为 body/html）且无弹窗/浮层/inert/锁定时，键盘滚动键交由 .page-content，不挪动焦点且不干扰输入法/弹窗/浮层/快捷键。
        {
          const listeners = new Map(), scrollerNode = { clientHeight: 600, scrollHeight: 2000, scrollTop: 0 };
          const bodyEl = { tagName: 'BODY' }, htmlEl = { tagName: 'HTML', locked: false, getAttribute(k) { return k === 'data-wb-scroll-lock' && this.locked ? 'true' : null; } };
          const inputEl = { tagName: 'INPUT' };
          let modalOpen = false, openPopup = null, shellInert = false;
          const mainContentNode = { closest: sel => (sel === '[inert]' && shellInert ? {} : null) };
          const boot = {
            schema_version: 1, view: 'dashboard', entry_url: '/workbench', trial_url: '/workbench/trial', help_url: '/help',
            instance_label: '本机', messages: [], titles: { dashboard: '值班台' }, view_aliases: {},
            nav_groups: [{ title: '主导航', items: [{ id: 'dashboard', label: '值班台', icon: 'home' }] }],
          };
          const host = createHookHost(), scope = host.scope();
          const React = {
            ...host.hooks, Fragment: 'fragment',
            createElement(type, props, ...children) {
              if (type === 'main' && props && props.ref) props.ref.current = scrollerNode;
              if (type === 'div' && props && props.className === 'main-content' && props.ref) props.ref.current = mainContentNode;
              return { type, props: { ...(props || {}), children } };
            },
          };
          const ctx = vm.createContext({
            React, ReactDOM: { createRoot: () => ({ render() {} }) },
            document: {
              activeElement: bodyEl, body: bodyEl, documentElement: htmlEl,
              querySelector: sel => (openPopup && sel.includes('.wb-control-popup') ? openPopup : null),
              getElementById: id => id === 'workbench-boot' ? { textContent: JSON.stringify(boot) } : id === 'root' ? { setAttribute() {}, replaceChildren() {} } : null,
            },
            addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, new Set()); listeners.get(type).add(fn); },
            removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
            __wbStubs: {
              'shared/runtime/theme.js': { set() {} }, 'shared/ui/icons.jsx': { Ico: () => null },
              'WorkbenchNavigation.js': { PLAN_CENTER: [], href: () => '/workbench', title: () => '值班台', helpUrl: () => '/help', historyView: () => false },
              'WorkbenchScrollShadows.js': { attach: () => () => {} },
              'ResourceControls.jsx': { Icon: () => null, Button: 'button', hasOpenModal: () => modalOpen },
              'WorkbenchCaption.jsx': { Caption: () => null },
              'WorkbenchGuards.js': {}, 'TrialContract.js': {}, 'WorkbenchControlStyles.jsx': () => null,
              'WorkbenchControls.jsx': () => null, 'WorkbenchNumberControls.jsx': () => null,
              'WorkbenchGuardHost.jsx': () => null, 'WorkbenchPageContext.jsx': {}, 'WorkbenchBoundary.jsx': () => null,
              'DashboardWorkspace.jsx': () => null, 'SystemLive.jsx': () => null, 'ResourceLive.jsx': () => null,
              'BatchWorkspace.jsx': () => null, 'SchedulingWorkspace.jsx': { PlanCenterWorkspace: () => null, RunWorkspace: () => null },
              'ReportWorkspace.jsx': () => null, 'ReviewWorkspace.jsx': () => null, 'CalibrationWorkspace.jsx': () => null,
              'MasterOverviewWorkspace.jsx': () => null, 'FieldWorkspace.jsx': () => null, 'ActualGanttWorkspace.jsx': () => null,
              'OutsourcingWorkspace.jsx': () => null, 'TrialWorkspace.jsx': () => null, 'TrialAdoptionAction.jsx': () => null,
              'WorkbenchTerms.js': { outcomes: {} }, 'WorkbenchReferences.jsx': { WorkbenchError: () => null },
              'shared/session/query.js': { hasPendingReads: () => false }, 'shared/contract/kit.js': { failure: m => new Error(m), object: v => !!v && typeof v === 'object' },
            },
          });
          ctx.window = ctx;
          vm.runInContext(compiled.outputs[2].code, ctx);
          const { WorkbenchShell } = ctx.__wbRuntime.getModule('shell/main.jsx');
          scope.render('shell', () => WorkbenchShell({
            page: { view: 'dashboard', context: {}, key: 0 }, theme: 'light',
            navigate() {}, switchTab() {}, openHelp() {}, messages: [], dismissMessage() {}, navigationError: null, children: null,
          }));
          scope.flush();
          const press = (key, extra = {}) => {
            const ev = { key, target: bodyEl, isComposing: false, defaultPrevented: false, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false, ...extra, preventDefault() { this.defaultPrevented = true; } };
            for (const fn of listeners.get('keydown') || []) fn(ev);
            return ev;
          };
          const evDown = press('PageDown');
          assert.equal(evDown.defaultPrevented, true, '无焦点时 PageDown 由 .page-content 接管');
          assert.equal(scrollerNode.scrollTop, 525, 'PageDown 向下滚动 0.875 屏');
          assert.strictEqual(ctx.document.activeElement, bodyEl, '接管键盘滚动不挪动焦点，保留冷启动首 Tab 落到 .wb-skip-link');
          press('ArrowDown'); assert.equal(scrollerNode.scrollTop, 565);
          press('ArrowUp'); assert.equal(scrollerNode.scrollTop, 525);
          press(' '); assert.equal(scrollerNode.scrollTop, 1050);
          press(' ', { shiftKey: true }); assert.equal(scrollerNode.scrollTop, 525);
          press('End'); assert.equal(scrollerNode.scrollTop, 1400);
          press('Home'); assert.equal(scrollerNode.scrollTop, 0);
          // 修饰键、输入法合成、非空闲 target、输入框焦点、活动弹窗、浮层菜单、inert 主壳、全局滚动锁、已消费事件均不误拦截。
          assert.equal(press('PageDown', { ctrlKey: true }).defaultPrevented, false);
          assert.equal(press('PageDown', { isComposing: true }).defaultPrevented, false);
          assert.equal(press('PageDown', { target: inputEl }).defaultPrevented, false);
          assert.equal(scrollerNode.scrollTop, 0);
          ctx.document.activeElement = inputEl;
          assert.equal(press('PageDown').defaultPrevented, false);
          assert.equal(scrollerNode.scrollTop, 0);
          ctx.document.activeElement = bodyEl; modalOpen = true;
          assert.equal(press('PageDown').defaultPrevented, false);
          modalOpen = false; openPopup = { className: 'wb-control-popup' };
          assert.equal(press('PageDown').defaultPrevented, false);
          openPopup = null; shellInert = true;
          assert.equal(press('PageDown').defaultPrevented, false);
          shellInert = false; htmlEl.locked = true;
          assert.equal(press('PageDown').defaultPrevented, false);
          htmlEl.locked = false;
          assert.equal(press('PageDown', { defaultPrevented: true }).defaultPrevented, true);
          assert.equal(scrollerNode.scrollTop, 0);
          scope.unmount();
        }

        console.log(JSON.stringify({ ok: true }));
        """
    )
    assert report == {"ok": True}
