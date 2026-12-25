"""Host-only contracts for tools.scan_css_discipline (CSS-VAR-01 / CSS-IMP-01)."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Dict, Optional

from tools import scan_css_discipline as scanner


def _write_repo(tmp_path: Path, styles: Dict[str, str], scripts: Optional[Dict[str, str]] = None) -> str:
    styles_dir = tmp_path / "frontend" / "workbench" / "app" / "styles"
    styles_dir.mkdir(parents=True, exist_ok=True)
    for name, body in styles.items():
        (styles_dir / name).write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    if scripts:
        app_dir = tmp_path / "frontend" / "workbench" / "app"
        for rel, body in scripts.items():
            target = app_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    return str(tmp_path)


def test_css_var_01_positive_negative_nested_and_js_writes(tmp_path: Path):
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": """
                /* @import "./ignored.css"; */
                @import "./tokens.css";
                @import "./view.css";
            """,
            "tokens.css": """
                :root {
                    --defined-bg: #fff;
                    --defined-gap: 8px;
                }
                @property --prop-defined {
                    syntax: "<length>";
                    inherits: false;
                    initial-value: 0px;
                }
            """,
            "view.css": """
                /* 注释里的 var(--in-comment) 和 !important 必须忽略 */
                .card {
                    content: "var(--in-string) !important";
                    background-image: url(data:image/svg+xml,var\\(--in-url\\)!important);
                    mask-image: url("data:image/svg+xml,var(--in-quoted-url)!important");
                    background: var(--defined-bg);
                    margin: calc(var(--defined-gap) + var(--prop-defined));
                    width: var(--js-exact);
                    min-width: var(--js-setprop);
                    max-width: var(--js-dyn-alpha);
                    padding: var(--undefined-with-fallback, calc(1px + 2px));
                    border-color: var(--outer-missing, var(--defined-bg));
                    box-shadow: var(--shadow-2);
                    color: var(--outer-ok, var(--nested-dangling));
                    --alias-broken: var(--alias-target-missing);
                    border-radius: var(--commented-in-js);
                    outline-color: var(--ternary-not-write);
                }
            """,
        },
        scripts={
            "View.jsx": """
                // 注释里的 '--commented-in-js': 1 不能算 JS 写入
                /* '--commented-in-js': 2 */
                export function View({ flag, el }) {
                    const pick = flag ? '--ternary-not-write' : '--other';
                    el.style.setProperty('--js-setprop', '12px');
                    el.style.setProperty(`--js-dyn-${pick}`, '20px');
                    return <div style={{ '--js-exact': '100px' }} />;
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["style_file_count"] == 2
    assert result["by_rule"][scanner.RULE_CSS_IMP] == 0
    var_hits = [item for item in result["findings"] if item["rule"] == scanner.RULE_CSS_VAR]
    assert [item["symbol"] for item in var_hits] == [
        "--shadow-2",
        "--nested-dangling",
        "--alias-target-missing",
        "--commented-in-js",
        "--ternary-not-write",
    ]
    for item in var_hits:
        parts = item["message"].split("｜")
        assert len(parts) == 4 and parts[0].startswith("[CSS-VAR-01] ")


def test_css_escape_consumption_preserves_subsequent_rules_and_line_numbers(tmp_path: Path):
    css_body = (
        '.size-2\\" { color: red; }\n'
        ".a\\.b, .a\\'b, .a\\\\b, .\\31 23 { display: block; }\n"
        ":root { --\\66 oo: 1px; }\n"
        "@\\6d edia print { .p { margin: 0 !important; } }\n"
        ".card {\n"
        "  color: var(--foo);\n"
        "  padding: 12px !important;\n"
        "  background: var(--oops);\n"
        "  border-color: \\76 ar(--hex-fn-missing);\n"
        "  outline-color: v\\000061r(--hex-var-\\6f ops);\n"
        "  margin: 4px !\\69 mportant;\n"
        "  gap: v\\61\n"
        "r(--after-nl-escape);\n"
        "}\n"
    )
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./escaped.css";\n',
            "escaped.css": css_body,
        },
    )

    result = scanner.scan(root)
    assert [(item["rule"], item["symbol"], item["line"]) for item in result["findings"]] == [
        (scanner.RULE_CSS_IMP, "padding", 7),
        (scanner.RULE_CSS_VAR, "--oops", 8),
        (scanner.RULE_CSS_VAR, "--hex-fn-missing", 9),
        (scanner.RULE_CSS_VAR, "--hex-var-oops", 10),
        (scanner.RULE_CSS_IMP, "margin", 11),
        (scanner.RULE_CSS_VAR, "--after-nl-escape", 12),
    ]


def test_css_imp_01_media_boolean_and_reduced_motion_value_whitelist(tmp_path: Path):
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./media.css";\n',
            "media.css": """
                /* 合法打印媒体：单分支、only print、正向 and、多分支均限定 print */
                @media print { .ok-p1 { overflow: visible !important; } }
                @media only print and (min-width: 600px) { .ok-p2 { overflow: visible !important; } }
                @media print and (color), only print and (monochrome) { .ok-p3 { max-height: none !important; } }
                .nested-print { @media print { padding: 0 !important; } }

                /* 非法打印媒体：逗号宽化、not、or 宽化 */
                @media screen, print { .bad-p1 { margin: 0 !important; } }
                @media not print { .bad-p2 { margin: 0 !important; } }
                @media print or screen { .bad-p3 { margin: 0 !important; } }
                @media print and (color) or (monochrome) { .bad-p4 { margin: 0 !important; } }

                /* 合法 reduced-motion：括号嵌套、正向 and、嵌套 @media 与动效抑制白名单值（时间值必须带单位） */
                @media (prefers-reduced-motion: reduce) {
                    .ok-rm {
                        transition-duration: 0.01ms !important;
                        transition-delay: 0ms !important;
                        animation-duration: 0s !important;
                        animation-delay: 0s !important;
                        animation-iteration-count: 1 !important;
                        scroll-behavior: auto !important;
                        animation: none !important;
                        transition: none !important;
                        animation-name: none !important;
                        transition-property: none !important;
                    }
                    .bad-rm-vals {
                        transition-duration: 0 !important;
                        animation-delay: 0 !important;
                        transition-duration: 2s !important;
                        animation-duration: 0.01s !important;
                        transition-delay: 0.01ms !important;
                        animation-delay: 10ms !important;
                        animation-iteration-count: infinite !important;
                        animation-iteration-count: 2 !important;
                        scroll-behavior: smooth !important;
                        animation: fade 1s !important;
                        transition: opacity 0.2s !important;
                        animation-name: spin !important;
                        transition-property: opacity !important;
                        transition-timing-function: linear !important;
                        color: red !important;
                    }
                }
                @media screen and (prefers-reduced-motion: reduce) and (min-width: 600px) {
                    .ok-rm2 { transition-duration: 0s !important; animation-iteration-count: 0 !important; }
                }
                @media ((prefers-reduced-motion: reduce)) {
                    .ok-rm3 { animation-duration: 0.01ms !important; }
                }
                @media ((prefers-reduced-motion: reduce) and (min-width: 600px)) {
                    .ok-rm4 { transition-delay: 0s !important; }
                }
                @media (prefers-reduced-motion: reduce) and ((min-width: 600px) or (hover: none)) {
                    .ok-rm5 { scroll-behavior: auto !important; }
                }
                @media (prefers-reduced-motion: reduce) {
                    @media (min-width: 600px) {
                        .ok-rm-nested { transition-duration: 0.01ms !important; }
                    }
                }
                /* 混合媒体逐分支联合证明：print 与 reduced-motion 仅共同放行白名单动效抑制，拦截常规样式 */
                @media print, (prefers-reduced-motion: reduce) {
                    .ok-mixed { transition: none !important; }
                    .bad-mixed { color: red !important; }
                }

                /* 非法 reduced-motion 布尔逻辑：not、not all and、顶层/嵌套 or 宽化、逗号宽化、no-preference */
                @media not (prefers-reduced-motion: reduce) {
                    .bad-rm-not1 { transition-duration: 0ms !important; }
                }
                @media not all and (prefers-reduced-motion: reduce) {
                    .bad-rm-not2 { transition-duration: 0ms !important; }
                }
                @media (not (prefers-reduced-motion: reduce)) {
                    .bad-rm-not3 { transition-duration: 0ms !important; }
                }
                @media (prefers-reduced-motion: reduce) or (min-width: 600px) {
                    .bad-rm-or1 { transition-duration: 0ms !important; }
                }
                @media ((prefers-reduced-motion: reduce) or (min-width: 600px)) {
                    .bad-rm-or2 { transition-duration: 0ms !important; }
                }
                @media (prefers-reduced-motion: reduce), (min-width: 600px) {
                    .bad-rm-comma { transition-duration: 0ms !important; }
                }
                @media (prefers-reduced-motion: no-preference) {
                    .bad-rm-nopref { transition-duration: 0ms !important; }
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_VAR] == 0
    lines = (
        (tmp_path / "frontend" / "workbench" / "app" / "styles" / "media.css").read_text(encoding="utf-8").splitlines()
    )

    def _line(snippet: str) -> int:
        return next(idx for idx, line in enumerate(lines, 1) if snippet in line)

    imp_hits = [(item["symbol"], item["line"]) for item in result["findings"]]
    assert imp_hits == [
        ("margin", _line(".bad-p1")),
        ("margin", _line(".bad-p2")),
        ("margin", _line(".bad-p3")),
        ("margin", _line(".bad-p4")),
        ("transition-duration", _line("transition-duration: 0 !important;")),
        ("animation-delay", _line("animation-delay: 0 !important;")),
        ("transition-duration", _line("transition-duration: 2s !important;")),
        ("animation-duration", _line("animation-duration: 0.01s !important;")),
        ("transition-delay", _line("transition-delay: 0.01ms !important;")),
        ("animation-delay", _line("animation-delay: 10ms !important;")),
        ("animation-iteration-count", _line("animation-iteration-count: infinite !important;")),
        ("animation-iteration-count", _line("animation-iteration-count: 2 !important;")),
        ("scroll-behavior", _line("scroll-behavior: smooth !important;")),
        ("animation", _line("animation: fade 1s !important;")),
        ("transition", _line("transition: opacity 0.2s !important;")),
        ("animation-name", _line("animation-name: spin !important;")),
        ("transition-property", _line("transition-property: opacity !important;")),
        ("transition-timing-function", _line("transition-timing-function: linear !important;")),
        ("color", _line("color: red !important;")),
        ("color", _line(".bad-mixed")),
        ("transition-duration", _line(".bad-rm-not1")),
        ("transition-duration", _line(".bad-rm-not2")),
        ("transition-duration", _line(".bad-rm-not3")),
        ("transition-duration", _line(".bad-rm-or1")),
        ("transition-duration", _line(".bad-rm-or2")),
        ("transition-duration", _line(".bad-rm-comma")),
        ("transition-duration", _line(".bad-rm-nopref")),
    ]
    for item in result["findings"]:
        parts = item["message"].split("｜")
        assert len(parts) == 4 and parts[0].startswith("[CSS-IMP-01] ")


def test_css_imp_01_hidden_host_and_pseudo_element_proof(tmp_path: Path):
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./hidden.css";\n',
            "hidden.css": """
                /* 合法 [hidden] 宿主与嵌套 @media 继承父选择器 */
                [hidden] { display: none !important; }
                .card[hidden] { display: none !important; }
                :is([hidden]) { display: none !important; }
                :where([hidden]) { display: none !important; }
                :is(.a[hidden], .b[hidden]) { display: none !important; }
                body.aps-workbench [hidden],
                body.aps-workbench :is(button, input)[hidden] { display: none !important; }
                [hidden]:hover { display: none !important; }
                [hidden] {
                    @media (min-width: 600px) {
                        display: none !important;
                    }
                }

                /* 非法用例：后代、否定、宽化 :is/:where、:has、双冒号与单冒号伪元素、属性值字符串、非 display:none */
                .btn { padding: 4px !important; }
                [hidden], .btn { display: none !important; }
                :not([hidden]) { display: none !important; }
                [hidden] .child { display: none !important; }
                :is([hidden], .visible) { display: none !important; }
                :where([hidden], .visible) { display: none !important; }
                :has([hidden]) { display: none !important; }
                [hidden]::before { display: none !important; }
                [hidden]::after { display: none !important; }
                [hidden]:before { display: none !important; }
                [hidden]:after { display: none !important; }
                [hidden]:first-line { display: none !important; }
                [hidden]:first-letter { display: none !important; }
                :is([hidden])::before { display: none !important; }
                :is([hidden]):after { display: none !important; }
                [hidden="false"] { display: none !important; }
                [title="[hidden]"] { display: none !important; }
                [hidden] {
                    @media (min-width: 600px) {
                        .nested-child { display: none !important; }
                    }
                }
                [hidden] {
                    display: block !important;
                    color: blue !important;
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_VAR] == 0
    lines = (
        (tmp_path / "frontend" / "workbench" / "app" / "styles" / "hidden.css").read_text(encoding="utf-8").splitlines()
    )

    def _line(snippet: str) -> int:
        return next(idx for idx, line in enumerate(lines, 1) if snippet in line)

    imp_hits = [(item["symbol"], item["line"]) for item in result["findings"]]
    assert imp_hits == [
        ("padding", _line(".btn { padding: 4px !important; }")),
        ("display", _line("[hidden], .btn {")),
        ("display", _line(":not([hidden]) {")),
        ("display", _line("[hidden] .child {")),
        ("display", _line(":is([hidden], .visible) {")),
        ("display", _line(":where([hidden], .visible) {")),
        ("display", _line(":has([hidden]) {")),
        ("display", _line("[hidden]::before {")),
        ("display", _line("[hidden]::after {")),
        ("display", _line("[hidden]:before {")),
        ("display", _line("[hidden]:after {")),
        ("display", _line("[hidden]:first-line {")),
        ("display", _line("[hidden]:first-letter {")),
        ("display", _line(":is([hidden])::before {")),
        ("display", _line(":is([hidden]):after {")),
        ("display", _line('[hidden="false"] {')),
        ("display", _line('[title="[hidden]"] {')),
        ("display", _line(".nested-child {")),
        ("display", _line("display: block !important;")),
        ("color", _line("color: blue !important;")),
    ]


def test_css_var_01_shared_js_lexer_write_evidence_and_readonly_rejection(tmp_path: Path):
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./jsvars.css";\n',
            "jsvars.css": """
                .panel {
                    width: var(--wb-after-regex);
                    height: var(--wb-computed-key);
                    min-height: var(--wb-tpl-prefix-ok);
                    max-height: var(--wb-cat-prefix-ok);
                    color: var(--wb-metric-color);
                    border-color: var(--wb-obj-style);
                    background-image: var(--wb-icon-a);
                    mask-image: var(--wb-icon-b);
                    gap: var(--wb-for-of-key);
                    /* 以下全为只读字典/解构/非写入调用，必须报 CSS-VAR-01 */
                    padding-left: var(--wb-read-width);
                    padding-right: var(--wb-sibling-readonly);
                    margin-left: var(--wb-destructured-not-write);
                    margin-right: var(--wb-local-helper-not-write);
                }
            """,
        },
        scripts={
            "RegexAndStyle.jsx": """
                export function RegexAndStyle({ flag, k }) {
                    const r = /['"]/g;
                    document.body.style.setProperty('--wb-after-regex', '1px');
                    const color = flag ? { '--wb-metric-color': 'red' } : {};
                    const props = { style: { '--wb-obj-style': 'blue' } };
                    return (
                        <div
                            data-re={String(r)}
                            {...props}
                            style={{
                                ...color,
                                ['--wb-computed-key']: '1px',
                                [`--wb-tpl-prefix-${k}`]: '2px',
                                ['--wb-cat-prefix-' + k]: '3px',
                            }}
                        />
                    );
                }
            """,
            "IconFlowAndReadonly.jsx": """
                const ICONS = Object.freeze({
                    '--wb-icon-a': 'chevron-down',
                    '--wb-icon-b': 'clock-3',
                });
                const READ_ONLY = { '--wb-read-width': 'width' };
                const SIBLING_READ_ONLY = { '--wb-sibling-readonly': 'height' };
                const FOR_MAP = { '--wb-for-of-key': '8px' };

                function themedIcons() {
                    return Object.entries(ICONS).map(([name, icon]) => [name, icon]);
                }

                function setProperty(_target, _prop, _val) {
                    return null;
                }

                export function applyIcons(el, props, dynamicProp) {
                    const {
                        style: { '--wb-destructured-not-write': local }
                    } = props;
                    Object.keys(READ_ONLY).map((k) => getComputedStyle(el).getPropertyValue(k));
                    Object.keys(SIBLING_READ_ONLY).forEach((k) => getComputedStyle(el).getPropertyValue(k));
                    el.style.setProperty(dynamicProp, '1px');
                    setProperty(el, '--wb-local-helper-not-write', '1px');
                    themedIcons().forEach(([name, value]) => el.style.setProperty(name, value));
                    for (const [k, v] of Object.entries(FOR_MAP)) {
                        el.style.setProperty(k, v);
                    }
                    return local;
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_IMP] == 0
    assert [item["symbol"] for item in result["findings"]] == [
        "--wb-read-width",
        "--wb-sibling-readonly",
        "--wb-destructured-not-write",
        "--wb-local-helper-not-write",
    ]


def test_css_var_01_lexical_scope_bindings_and_counterexamples(tmp_path: Path):
    """覆盖 B3.1 全部 6 类词法作用域反例，以及分支重赋、后置辅助函数、闭包重绑与递归防环。"""
    cases = {
        "dual_fn_same_map": """
            function reader() {
                const map = { '--wb-ghost': 'red' };
                return map;
            }
            export function Writer() {
                const map = { '--wb-real': 'blue' };
                return <div style={map} />;
            }
        """,
        "param_destructuring_shadow": """
            const obj = { '--wb-ghost': 'red' };
            function read({ style: obj }) {
                return <div style={obj} />;
            }
            export function Write() {
                return <div style={{ '--wb-real': 'blue' }} />;
            }
        """,
        "let_sequential_reassign": """
            export function apply(el) {
                let key = '--wb-ghost';
                key = '--wb-real';
                el.style.setProperty(key, 'blue');
            }
        """,
        "static_concat_exact": """
            export function apply(el) {
                el.style.setProperty('--wb-' + 'real', 'blue');
            }
        """,
        "entries_callback_local_alias": """
            export function apply(el) {
                const obj = { '--wb-real': 'blue' };
                const unused = { '--wb-ghost': 'red' };
                Object.entries(obj).forEach(([k, v]) => {
                    const name = k;
                    el.style.setProperty(name, v);
                });
                return unused;
            }
        """,
        "jsx_from_entries_tuple": """
            export function View() {
                const unused = { '--wb-ghost': 'red' };
                return <div data-unused={unused} style={Object.fromEntries([['--wb-real', 'blue']])} />;
            }
        """,
    }
    for name, script in cases.items():
        root = _write_repo(
            tmp_path / name,
            styles={
                "index.css": '@import "./case.css";\n',
                "case.css": ".x { color: var(--wb-real); background: var(--wb-ghost); }\n",
            },
            scripts={"Case.jsx": script},
        )
        result = scanner.scan(root)
        assert [item["symbol"] for item in result["findings"]] == ["--wb-ghost"], name

    # 分支重赋（两臂覆盖、缺失 else 保留）、后置辅助函数、闭包重绑前后调用、var/let 作用域与递归防环
    flow_root = _write_repo(
        tmp_path / "control_flow",
        styles={
            "index.css": '@import "./flow.css";\n',
            "flow.css": """
                .flow {
                    --ok: 0;
                    color: var(--wb-arm-a);
                    background: var(--wb-arm-b);
                    border-color: var(--wb-opt-before);
                    outline-color: var(--wb-opt-after);
                    fill: var(--wb-hoisted);
                    stroke: var(--wb-rebind-1);
                    caret-color: var(--wb-rebind-2);
                    accent-color: var(--wb-var-out);
                    column-rule-color: var(--wb-rec);
                    /* 未写入的旧值与内层 let 遮蔽值必须报 CSS-VAR-01 */
                    text-decoration-color: var(--wb-overwritten-both);
                    flood-color: var(--wb-block-let-ghost);
                    lighting-color: var(--wb-deferred-ghost);
                }
            """,
        },
        scripts={
            "Flow.jsx": """
                export function run(el, cond) {
                    let both = '--wb-overwritten-both';
                    if (cond) {
                        both = '--wb-arm-a';
                    } else {
                        both = '--wb-arm-b';
                    }
                    el.style.setProperty(both, '1px');

                    let opt = '--wb-opt-before';
                    if (cond) {
                        opt = '--wb-opt-after';
                    }
                    el.style.setProperty(opt, '1px');

                    el.style.setProperty(hoistedPick(), '1px');

                    let live = '--wb-rebind-1';
                    const writeArrow = () => el.style.setProperty(live, '1px');
                    function writeNamed() { el.style.setProperty(live, '1px'); }
                    writeArrow();
                    live = '--wb-rebind-2';
                    writeNamed();

                    let deferred = '--wb-deferred-ghost';
                    const onlyAfter = () => el.style.setProperty(deferred, '1px');
                    deferred = '--wb-rebind-2';
                    onlyAfter();

                    if (cond) {
                        let innerOnly = '--wb-block-let-ghost';
                        var hoistedVar = '--wb-var-out';
                        void innerOnly;
                    }
                    el.style.setProperty(hoistedVar, '1px');
                    recurse(el, 2);
                }
                function hoistedPick() {
                    return '--wb-hoisted';
                }
                function recurse(el, n) {
                    el.style.setProperty('--wb-rec', '1px');
                    if (n > 0) recurse(el, n - 1);
                }
            """,
        },
    )
    flow_res = scanner.scan(flow_root)
    assert [item["symbol"] for item in flow_res["findings"]] == [
        "--wb-overwritten-both",
        "--wb-block-let-ghost",
        "--wb-deferred-ghost",
    ]


def test_css_var_01_deferred_closure_fixpoint_termination_and_rebind(tmp_path: Path):
    """覆盖 G1：RAF/onclick/双向相互注册及值增长有限不动点收敛，同时保留闭包二级传递与长字面量重绑。"""
    long_a = "--wb-" + ("a" * 70) + "-1"
    long_b = "--wb-" + ("a" * 70) + "-2"
    divergence_cases = {
        "raf_self": (
            """
            export function render(el) {
                el.style.setProperty('--wb-raf', '1px');
                requestAnimationFrame(() => render(el));
            }
            """,
            ".x { color: var(--wb-raf); background: var(--wb-ghost); }\n",
            ["--wb-ghost"],
        ),
        "onclick_self": (
            """
            export function paint(el) {
                el.style.setProperty('--wb-click', '1px');
                el.onclick = () => paint(el);
            }
            """,
            ".x { color: var(--wb-click); background: var(--wb-ghost); }\n",
            ["--wb-ghost"],
        ),
        "mutual_registration": (
            """
            export function ping(el) {
                el.style.setProperty('--wb-ping', '1px');
                requestAnimationFrame(() => pong(el));
            }
            function pong(el) {
                el.style.setProperty('--wb-pong', '1px');
                requestAnimationFrame(() => ping(el));
            }
            """,
            ".x { color: var(--wb-ping); border-color: var(--wb-pong); background: var(--wb-ghost); }\n",
            ["--wb-ghost"],
        ),
        "widening_growth": (
            """
            export function grow(el) {
                function stepStr(s) {
                    el.style.setProperty(s, '1px');
                    requestAnimationFrame(() => stepStr(s + 'a'));
                }
                function stepObj(box) {
                    el.style.setProperty('--wb-obj', '1px');
                    requestAnimationFrame(() => stepObj({ next: box }));
                }
                function stepArr(arr) {
                    el.style.setProperty('--wb-arr', '1px');
                    requestAnimationFrame(() => stepArr([arr]));
                }
                stepStr('--wb-seed');
                stepObj('--wb-box');
                stepArr('--wb-box');
            }
            """,
            ".x { color: var(--wb-seed); border-color: var(--wb-obj); outline-color: var(--wb-arr); background: var(--wb-ghost); }\n",
            ["--wb-ghost"],
        ),
        "factory_and_long_literal_rebind": (
            f"""
            export function dispatch(el) {{
                function makeWriter(key) {{
                    return () => el.style.setProperty(key, '1px');
                }}
                function schedule(fn) {{
                    requestAnimationFrame(() => fn());
                }}
                schedule(makeWriter('--wb-factory-1'));
                schedule(makeWriter('--wb-factory-2'));
                schedule(makeWriter('{long_a}'));
                schedule(makeWriter('{long_b}'));
            }}
            """,
            (
                ".x {\n"
                "  color: var(--wb-factory-1);\n"
                "  border-color: var(--wb-factory-2);\n"
                f"  fill: var({long_a});\n"
                f"  stroke: var({long_b});\n"
                "  background: var(--wb-ghost);\n"
                "}\n"
            ),
            ["--wb-ghost"],
        ),
    }

    for name, (script, css_text, expected_missing) in divergence_cases.items():
        root = _write_repo(
            tmp_path / name,
            styles={"index.css": '@import "./case.css";\n', "case.css": css_text},
            scripts={"Case.jsx": script},
        )
        result = scanner.scan(root)
        assert [item["symbol"] for item in result["findings"]] == expected_missing, name


def test_css_var_01_reachable_exits_async_hoist_and_esm_block_scope(tmp_path: Path):
    """覆盖 G2：退出分支不污染、循环/switch/finally 控制流、async 声明不重复登记与 ESM 块级函数遮蔽。"""
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./g2.css";\n',
            "g2.css": """
                .g2 {
                    color: var(--wb-if-then-live);
                    background: var(--wb-if-else-live);
                    border-color: var(--wb-loop-break);
                    outline-color: var(--wb-switch-a);
                    fill: var(--wb-switch-b);
                    stroke: var(--wb-finally-ran);
                    caret-color: var(--wb-async-real);
                    accent-color: var(--wb-outer-fn);
                    /* 退出后死代码、return 分支污染、async 重绑旧值与块函数遮蔽值均必报 CSS-VAR-01 */
                    column-rule-color: var(--wb-then-exit-ghost);
                    text-decoration-color: var(--wb-else-exit-ghost);
                    flood-color: var(--wb-after-both-exit-ghost);
                    lighting-color: var(--wb-after-break-ghost);
                    stop-color: var(--wb-after-try-finally-ghost);
                    border-top-color: var(--wb-async-ghost);
                    border-bottom-color: var(--wb-block-fn-ghost);
                    border-left-color: var(--wb-leaked-fn-ghost);
                }
            """,
        },
        scripts={
            "ControlFlow.jsx": """
                export function controlFlow(el, cond, items, mode) {
                    let keep = '--wb-if-then-live';
                    if (cond) {
                        keep = '--wb-then-exit-ghost';
                        return;
                    }
                    el.style.setProperty(keep, '1px');

                    let fromThen = '--wb-init';
                    if (cond) {
                        fromThen = '--wb-if-else-live';
                    } else {
                        fromThen = '--wb-else-exit-ghost';
                        throw new Error('abort');
                    }
                    el.style.setProperty(fromThen, '1px');

                    let found = '--wb-if-then-live';
                    for (const _item of items) {
                        if (cond) {
                            found = '--wb-loop-break';
                            break;
                            el.style.setProperty('--wb-after-break-ghost', '1px');
                        }
                    }
                    el.style.setProperty(found, '1px');

                    let sw = '--wb-switch-a';
                    switch (mode) {
                        case 'a':
                            sw = '--wb-switch-a';
                            break;
                        case 'b':
                            sw = '--wb-switch-b';
                            break;
                    }
                    el.style.setProperty(sw, '1px');
                }

                export function bothExitAndFinally(el, cond) {
                    if (cond) {
                        return;
                    } else {
                        throw new Error('stop');
                    }
                    el.style.setProperty('--wb-after-both-exit-ghost', '1px');
                }

                export function withFinally(el) {
                    try {
                        return;
                    } finally {
                        el.style.setProperty('--wb-finally-ran', '1px');
                    }
                    el.style.setProperty('--wb-after-try-finally-ghost', '1px');
                }

                export function asyncRebind(el) {
                    let key = '--wb-async-real';
                    async function apply() {
                        el.style.setProperty(key, '1px');
                    }
                    apply();
                    key = '--wb-async-ghost';
                }

                export function esmBlockFunctions(el, cond) {
                    function pick() {
                        return '--wb-outer-fn';
                    }
                    {
                        function pick() {
                            return '--wb-block-fn-ghost';
                        }
                        void pick;
                    }
                    el.style.setProperty(pick(), '1px');

                    if (cond) {
                        function scopedOnly() {
                            return '--wb-leaked-fn-ghost';
                        }
                        void scopedOnly;
                    }
                    el.style.setProperty(scopedOnly(), '1px');
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_IMP] == 0
    assert [item["symbol"] for item in result["findings"]] == [
        "--wb-then-exit-ghost",
        "--wb-else-exit-ghost",
        "--wb-after-both-exit-ghost",
        "--wb-after-break-ghost",
        "--wb-after-try-finally-ghost",
        "--wb-async-ghost",
        "--wb-block-fn-ghost",
        "--wb-leaked-fn-ghost",
    ]


def test_css_var_01_object_props_shorthand_methods_and_destructuring_defaults(tmp_path: Path):
    """覆盖 G3：对象属性映射、对象简写/计算方法与别名调用，以及解构已提供/缺失/undefined/未知/分支合流默认值规则。"""
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./g3.css";\n',
            "g3.css": """
                .g3 {
                    color: var(--wb-method-call);
                    background: var(--wb-method-alias);
                    border-color: var(--wb-method-destructured);
                    outline-color: var(--wb-computed-method);
                    fill: var(--wb-provided);
                    stroke: var(--wb-missing-default);
                    caret-color: var(--wb-undef-default);
                    accent-color: var(--wb-branch-real);
                    column-rule-color: var(--wb-branch-default);
                    /* 已提供属性不触发默认、显式 null 不触发默认、未知对象不造假默认 */
                    text-decoration-color: var(--wb-provided-default-ghost);
                    flood-color: var(--wb-null-default-ghost);
                    lighting-color: var(--wb-unknown-default-ghost);
                }
            """,
        },
        scripts={
            "ObjAndDefaults.jsx": """
                export function applyAll(el, unknownOpts, cond) {
                    const methodName = 'writeComputed';
                    const controls = {
                        apply(key) {
                            el.style.setProperty(key, '1px');
                        },
                        async [methodName](key) {
                            el.style.setProperty(key, '1px');
                        },
                    };
                    controls.apply('--wb-method-call');
                    const alias = controls.apply;
                    alias('--wb-method-alias');
                    const { apply } = controls;
                    apply('--wb-method-destructured');
                    controls[methodName]('--wb-computed-method');

                    function writeCfg({ key: k = '--wb-provided-default-ghost' }) {
                        el.style.setProperty(k, '1px');
                    }
                    writeCfg({ key: '--wb-provided' });

                    const { key: missingKey = '--wb-missing-default' } = {};
                    el.style.setProperty(missingKey, '1px');

                    const { key: undefKey = '--wb-undef-default' } = { key: undefined };
                    el.style.setProperty(undefKey, '1px');

                    const { key: nullKey = '--wb-null-default-ghost' } = { key: null };
                    el.style.setProperty(nullKey, '1px');

                    const { key: unknownKey = '--wb-unknown-default-ghost' } = unknownOpts;
                    el.style.setProperty(unknownKey, '1px');

                    const branchCfg = cond ? { key: '--wb-branch-real' } : {};
                    const { key: branchKey = '--wb-branch-default' } = branchCfg;
                    el.style.setProperty(branchKey, '1px');
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_IMP] == 0
    assert [item["symbol"] for item in result["findings"]] == [
        "--wb-provided-default-ghost",
        "--wb-null-default-ghost",
        "--wb-unknown-default-ghost",
    ]


def test_css_discipline_cli_exit_codes_and_quiet_mode(tmp_path: Path, capsys):
    clean_root = _write_repo(
        tmp_path / "clean",
        styles={
            "index.css": '@import "./base.css";\n',
            "base.css": ":root { --ok: 1px; } .a { margin: var(--ok); }\n",
        },
    )
    assert scanner.main(["--root", clean_root, "--quiet-when-clean"]) == 0
    assert capsys.readouterr().out == ""

    assert scanner.main(["--root", clean_root, "--fail-on-new", "--quiet-when-clean"]) == 0
    assert capsys.readouterr().out == ""

    assert scanner.main(["--repo-root", clean_root, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 0

    dirty_root = _write_repo(
        tmp_path / "dirty",
        styles={
            "index.css": '@import "./bad.css";\n',
            "bad.css": ".a { color: var(--missing); margin: 0 !important; }\n",
        },
    )
    assert scanner.main(["--root", dirty_root, "--fail-on-new", "--quiet-when-clean"]) == 1
    out = capsys.readouterr().out
    assert "[CSS-VAR-01]" in out and "[CSS-IMP-01]" in out

    # 缺少 index.css 时 fail-closed 返回退出码 2
    assert scanner.main(["--root", str(tmp_path / "missing_index")]) == 2
    assert "[css-discipline]" in capsys.readouterr().err
