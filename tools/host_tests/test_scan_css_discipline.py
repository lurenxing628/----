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
            """,
            "view.css": """
                /* 注释里的 var(--in-comment) 和 !important 必须忽略 */
                .card {
                    content: "var(--in-string) !important";
                    mask-image: url("data:image/svg+xml,var(--in-quoted-url)!important");
                    background: var(--defined-bg);
                    margin: calc(var(--defined-gap) + 4px);
                    width: var(--js-exact);
                    opacity: var(--js-multiline);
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
                export function View({ flag, value, el }) {
                    const pick = flag ? '--ternary-not-write' : '--other';
                    el.style.setProperty('--js-setprop', '12px');
                    el.style.setProperty(`--js-dyn-${pick}`, '20px');
                    return (
                        <div style={{ '--js-exact': '100px' }}>
                            <span
                                style={{
                                    '--js-multiline': value === null ? 0 : Math.min(Math.abs(value), 1),
                                }}
                            />
                        </div>
                    );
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


def test_css_container_and_supports_rules_are_scanned_recursively(tmp_path: Path):
    """@container 与 @supports 规则容器内部必须递归扫描悬空变量与违规 !important，且合法定义/白名单零误报。"""
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./containers.css";\n',
            "containers.css": """
                :root {
                    --ok-bg: #fff;
                }
                @container batch-content (min-width: 930px) {
                    .ok-c {
                        --container-local: 12px;
                        background: var(--ok-bg);
                        padding: var(--container-local);
                        margin: var(--missing-with-fallback, 4px);
                    }
                    .ok-c[hidden] {
                        display: none !important;
                    }
                    .bad-c {
                        color: var(--missing-in-container);
                        gap: 8px !important;
                    }
                }
                @supports not (container-type: inline-size) {
                    .ok-s {
                        background: var(--ok-bg);
                        padding: var(--container-local);
                    }
                    .bad-s {
                        border-color: var(--missing-in-supports);
                        width: 100% !important;
                    }
                }
                @media print {
                    @container batch-content (min-width: 930px) {
                        .ok-print-c {
                            overflow: visible !important;
                        }
                    }
                }
            """,
        },
    )

    result = scanner.scan(root)
    assert [(item["rule"], item["symbol"]) for item in result["findings"]] == [
        (scanner.RULE_CSS_VAR, "--missing-in-container"),
        (scanner.RULE_CSS_IMP, "gap"),
        (scanner.RULE_CSS_VAR, "--missing-in-supports"),
        (scanner.RULE_CSS_IMP, "width"),
    ]


def test_css_imp_01_media_whitelist_and_reduced_motion_values(tmp_path: Path):
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./media.css";\n',
            "media.css": """
                /* 合法打印媒体与动效抑制白名单 */
                @media print {
                    @page { margin: 8mm; }
                    .ok-p1 { overflow: visible !important; }
                }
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
                    @media (min-width: 600px) {
                        .ok-rm-nested { transition-duration: 0.01ms !important; }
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

                /* 非法媒体条件：宽化、否定或非字面条件一律拦截 */
                @media screen, print { .bad-p1 { margin: 0 !important; } }
                @media not print { .bad-p2 { margin: 0 !important; } }
                @media print or screen { .bad-p3 { margin: 0 !important; } }
                @media not (prefers-reduced-motion: reduce) {
                    .bad-rm-not { transition-duration: 0ms !important; }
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
        ("margin", _line(".bad-p1")),
        ("margin", _line(".bad-p2")),
        ("margin", _line(".bad-p3")),
        ("transition-duration", _line(".bad-rm-not")),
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
                /* 合法 [hidden] 宿主（含实仓 20-controls.css 写法） */
                [hidden] { display: none !important; }
                .card[hidden] { display: none !important; }
                body.aps-workbench [hidden],
                body.aps-workbench :is(button, input, select, textarea, summary)[hidden] { display: none !important; }
                [hidden]:hover { display: none !important; }

                /* 非法用例：后代、否定、伪元素、属性值字符串、非 display:none */
                .btn { padding: 4px !important; }
                [hidden], .btn { display: none !important; }
                :not([hidden]) { display: none !important; }
                [hidden] .child { display: none !important; }
                :has([hidden]) { display: none !important; }
                [hidden]::before { display: none !important; }
                [hidden]::after { display: none !important; }
                [hidden]:before { display: none !important; }
                [hidden]:after { display: none !important; }
                [hidden]:first-line { display: none !important; }
                [hidden]:first-letter { display: none !important; }
                [hidden="false"] { display: none !important; }
                [title="[hidden]"] { display: none !important; }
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
        ("display", _line(":has([hidden]) {")),
        ("display", _line("[hidden]::before {")),
        ("display", _line("[hidden]::after {")),
        ("display", _line("[hidden]:before {")),
        ("display", _line("[hidden]:after {")),
        ("display", _line("[hidden]:first-line {")),
        ("display", _line("[hidden]:first-letter {")),
        ("display", _line('[hidden="false"] {')),
        ("display", _line('[title="[hidden]"] {')),
        ("display", _line("display: block !important;")),
        ("color", _line("color: blue !important;")),
    ]


def test_css_var_01_controlled_js_patterns_and_strict_negative_rejection(tmp_path: Path):
    """仅放行 .setProperty 与 JSX style={{ ... }}；动态拼接、普通对象与只读字典 0 误放行。"""
    root = _write_repo(
        tmp_path,
        styles={
            "index.css": '@import "./jsvars.css";\n',
            "jsvars.css": """
                .panel {
                    width: var(--wb-after-regex);
                    height: var(--wb-opt-chain);
                    background: var(--wb-computed-key);
                    opacity: var(--wb-multiline-jsx);
                    /* 以下全为受控子集外或非写入场景，必须报 CSS-VAR-01 */
                    min-height: var(--wb-tpl-prefix-alpha);
                    max-height: var(--wb-cat-prefix-alpha);
                    padding-left: var(--wb-read-only);
                    padding-right: var(--wb-obj-style);
                    margin-left: var(--wb-local-helper);
                }
            """,
        },
        scripts={
            "Controlled.jsx": """
                function setProperty(_target, _prop, _val) {
                    return null;
                }
                export function Controlled({ k, el, value }) {
                    const r = /['"]/g;
                    document.body.style.setProperty('--wb-after-regex', '1px');
                    el?.style?.setProperty('--wb-opt-chain', '2px');
                    const styleObj = { style: { '--wb-obj-style': 'blue' } };
                    const READ_ONLY = { '--wb-read-only': 'width' };
                    el.style.setProperty(`--wb-tpl-prefix-${k}`, '1px');
                    el.style.setProperty('--wb-cat-prefix-' + k, '1px');
                    setProperty(el, '--wb-local-helper', '1px');
                    void styleObj;
                    void READ_ONLY;
                    return (
                        <div
                            data-re={String(r)}
                            style={{
                                ['--wb-computed-key']: '1px',
                                '--wb-multiline-jsx': value === null ? 0 : value,
                                [`--wb-tpl-prefix-${k}`]: '2px',
                                ['--wb-cat-prefix-' + k]: '3px',
                            }}
                        />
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
        "--wb-obj-style",
        "--wb-local-helper",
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
    assert real["style_file_count"] > 0
    assert real["defined_var_count"] > 0
    assert real["js_written_var_count"] > 0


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
