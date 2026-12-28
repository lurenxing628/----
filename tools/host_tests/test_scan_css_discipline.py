"""Host-only contracts for tools.scan_css_discipline (CSS-VAR-01 / CSS-IMP-01)."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Dict, Optional

from tools import scan_css_discipline as scanner

REPO_ROOT = Path(__file__).resolve().parents[2]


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
        "--js-dyn-alpha",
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


def test_css_var_01_controlled_js_patterns_and_strict_negative_rejection(tmp_path: Path):
    """仅放行 3 类受控显式写入；动态模板、字符串拼接、解构赋值、孤立函数与只读字典 0 误放行。"""
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./jsvars.css";\n',
            "jsvars.css": """
                .panel {
                    width: var(--wb-after-regex);
                    height: var(--wb-opt-chain);
                    color: var(--wb-metric-color);
                    background: var(--wb-computed-key);
                    border-color: var(--wb-obj-style);
                    outline-color: var(--wb-local-map);
                    /* 以下全为受控子集外或非写入场景，必须报 CSS-VAR-01 */
                    min-height: var(--wb-tpl-prefix-alpha);
                    max-height: var(--wb-cat-prefix-alpha);
                    padding-left: var(--wb-read-only);
                    padding-right: var(--wb-destructured-const);
                    padding-top: var(--wb-destructured-param);
                    margin-left: var(--wb-local-helper);
                    margin-right: var(--wb-sibling-fn-ghost);
                }
            """,
        },
        scripts={
            "Controlled.jsx": """
                function reader() {
                    const map = { '--wb-sibling-fn-ghost': 'red' };
                    return map;
                }
                function setProperty(_target, _prop, _val) {
                    return null;
                }
                function readParam({ style: { '--wb-destructured-param': fromParam } }) {
                    return fromParam;
                }
                export function Controlled({ flag, k, el, props, dynamicProp }) {
                    const r = /['"]/g;
                    document.body.style.setProperty('--wb-after-regex', '1px');
                    el?.style?.setProperty('--wb-opt-chain', '2px');
                    const color = flag ? { '--wb-metric-color': 'red' } : {};
                    const styleObj = { style: { '--wb-obj-style': 'blue' } };
                    const map = { '--wb-local-map': 'green' };
                    const READ_ONLY = { '--wb-read-only': 'width' };
                    const {
                        style: { '--wb-destructured-const': local },
                    } = props;
                    el.style.setProperty(dynamicProp, '1px');
                    el.style.setProperty(`--wb-tpl-prefix-${k}`, '1px');
                    el.style.setProperty('--wb-cat-prefix-' + k, '1px');
                    setProperty(el, '--wb-local-helper', '1px');
                    void reader;
                    void readParam;
                    void READ_ONLY;
                    void local;
                    return (
                        <div
                            data-re={String(r)}
                            {...styleObj}
                            style={{
                                ...color,
                                ['--wb-computed-key']: '1px',
                                [`--wb-tpl-prefix-${k}`]: '2px',
                                ['--wb-cat-prefix-' + k]: '3px',
                            }}
                        >
                            <span style={map} />
                        </div>
                    );
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert result["by_rule"][scanner.RULE_CSS_IMP] == 0
    assert [item["symbol"] for item in result["findings"]] == [
        "--wb-tpl-prefix-alpha",
        "--wb-cat-prefix-alpha",
        "--wb-read-only",
        "--wb-destructured-const",
        "--wb-destructured-param",
        "--wb-local-helper",
        "--wb-sibling-fn-ghost",
    ]


def test_css_var_01_setproperty_write_cleanup_fallback_and_missing_mutation(tmp_path: Path):
    """覆盖显式写入、变量/空串清理不误判、CSS 带 fallback 跳过与删除显式写入必报 CSS-VAR-01。"""
    script_body = """
        export function syncVars(style, name, value, priority, suffix) {
            style.setProperty('--icon-active', value);
            style.setProperty('--icon-concat', '' + suffix);
            style.setProperty(name, value, priority);
            style.setProperty('--icon-cleared-single', '');
            style.setProperty('--icon-cleared-double', "", 'important');
            style.setProperty('--icon-cleared-tpl', ``);
            style.setProperty('--icon-cleared-omit');
        }
    """
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./controls.css";\n',
            "controls.css": """
                .ctrl {
                    background-image: var(--icon-active);
                    mask-image: var(--icon-concat);
                    list-style-image: var(--icon-with-fallback, none);
                    border-image: var(--icon-cleared-single);
                    content: var(--icon-cleared-double);
                    cursor: var(--icon-cleared-tpl);
                    clip-path: var(--icon-cleared-omit);
                }
            """,
        },
        scripts={"Controls.jsx": script_body},
    )

    baseline = scanner.scan(root)
    assert baseline["by_rule"][scanner.RULE_CSS_IMP] == 0
    assert [item["symbol"] for item in baseline["findings"]] == [
        "--icon-cleared-single",
        "--icon-cleared-double",
        "--icon-cleared-tpl",
        "--icon-cleared-omit",
    ]

    ctrl_path = tmp_path / "frontend" / "workbench" / "app" / "Controls.jsx"
    ctrl_path.write_text(
        textwrap.dedent(script_body).lstrip("\n").replace("style.setProperty('--icon-active', value);\n", ""),
        encoding="utf-8",
    )
    mutated = scanner.scan(root)
    assert [item["symbol"] for item in mutated["findings"]] == [
        "--icon-active",
        "--icon-cleared-single",
        "--icon-cleared-double",
        "--icon-cleared-tpl",
        "--icon-cleared-omit",
    ]


def test_css_discipline_real_repo_clean():
    """全仓实扫 0 报错。"""
    real = scanner.scan(str(REPO_ROOT))
    assert real["total"] == 0, real["findings"]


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
