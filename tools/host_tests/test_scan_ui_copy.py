"""Unit and gate-wiring tests for tools.scan_ui_copy."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import daily_gate_scope as scope_mod
from tools import generate_table_docs as table_docs
from tools import over_defense_comments as od_comments
from tools import scan_ui_copy as scanner
from tools.quality_gate_shared import (
    ENTRY_TABLE_DOCS_SYNC,
    ENTRY_UI_COPY,
    FORMAL_FULL_TEST_PYTEST_ARGS,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _scan_single(tmp_path: Path, rel_path: str, content: str, *, kind: str):
    file_path = tmp_path / rel_path
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding="utf-8")
    _, rules, allow = scanner.load_glossary(REPO_ROOT / scanner.GLOSSARY_REL)
    scan = {"frontend": [], "templates": [], "backend": [], "docs": []}
    scan[kind] = [rel_path]
    return scanner.collect(tmp_path, scan, rules, allow, None)


def test_frontend_jsx_object_keys_suppress_js_expr_false_positives_and_catch_units(tmp_path):
    clean_jsx = (
        "export function Demo({ h, report, command, WorkbenchTerms }) {\n"
        "  return (\n"
        "    <WorkbenchReference\n"
        "      entries={{\n"
        "        结果编号: h.receipt_ref,\n"
        "        来源: WorkbenchTerms.report_sources,\n"
        "        操作编号: command.intent.request_key,\n"
        "        列表: Object.values(report),\n"
        "      }}\n"
        "    />\n"
        "  );\n"
        "}\n"
    )
    assert _scan_single(tmp_path, "demo.jsx", clean_jsx, kind="frontend") == []

    dirty_jsx = (
        "export function Bad({ hours, mins, candidate }) {\n"
        "  return (\n"
        "    <div>\n"
        "      <span>{hours}h</span>\n"
        "      <span>{mins}m</span>\n"
        "      <Ref entries={{ 生成策略: candidate.strategy, 比较基准: candidate.base }} />\n"
        "    </div>\n"
        "  );\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "bad.jsx", dirty_jsx, kind="frontend")
    terms = {(hit["line"], hit["term"]) for hit in hits}
    assert (4, "裸单位字面量") in terms
    assert (5, "裸单位字面量") in terms
    assert (6, "策略") in terms
    assert (6, "基准") in terms


def test_template_line_texts_strips_html_and_script_comments_preserving_line_numbers(tmp_path):
    html = (
        "<!doctype html>\n"
        "<!-- 注释里的快照和服务端不应命中 -->\n"
        "<script>\n"
        "  // 只认本地口径，不调用服务端\n"
        "  /* 块注释里的实例和回执 */\n"
        "  var ok = 1;\n"
        "</script>\n"
        "<p>正常页面提示</p>\n"
        "<p>这里的回执应该命中</p>\n"
    )
    hits = _scan_single(tmp_path, "sample.html", html, kind="templates")
    assert [(hit["line"], hit["term"]) for hit in hits] == [(9, "回执")]


def test_python_texts_skips_dev_only_module_constants_and_flags_user_facing_constants(tmp_path):
    py = (
        "from core.errors import KernelProtocolError, RuntimeLockError\n"
        '_SEALED = "快照已关闭，投影阶段不能再查数据库。"\n'
        '_USER_MSG = "这里的快照要给用户看。"\n'
        "def internal():\n"
        "    raise RuntimeError(_SEALED)\n"
        "def protocol():\n"
        '    raise KernelProtocolError("服务端响应行数不匹配")\n'
        "def lock_err():\n"
        '    raise RuntimeLockError("原实例运行锁释放失败")\n'
        "def public_msg():\n"
        "    return _USER_MSG\n"
    )
    hits = _scan_single(tmp_path, "sample.py", py, kind="backend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [(3, "快照")]


def test_table_col_rule_catches_sql_literals_without_hitting_relative_js_imports(tmp_path):
    js = "import Foo from './ActualGanttModel.js';\nexport const label = 'WorkbenchRuns.run_ref';\n"
    hits = _scan_single(tmp_path, "imp.js", js, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [(2, "表名列名")]


def test_jsx_catches_english_visible_copy_and_ignores_structural_attrs_and_urls(tmp_path):
    jsx = (
        "export function Demo({ flag, WorkbenchRuns }) {\n"
        "  // WorkbenchRuns.run_ref UTC\n"
        "  const safeTemplate = `${WorkbenchRuns.run_ref}`;\n"
        "  const badTemplate = `WorkbenchRuns.run_ref`;\n"
        "  return (\n"
        "    <div\n"
        '      className="WorkbenchRuns.run_ref"\n'
        '      id="WorkbenchRuns.run_ref"\n'
        '      data-ref="WorkbenchRuns.run_ref"\n'
        "      style={{ fontFamily: 'WorkbenchRuns.run_ref' }}\n"
        "      className={flag ? 'WorkbenchRuns.run_ref' : 's'}\n"
        '      title="WorkbenchRuns.run_ref"\n'
        "    >\n"
        '      <a href="https://example.test/doc?ref=WorkbenchRuns.run_ref#UTC">查看</a>\n'
        '      <input placeholder="UTC" name="h" />\n'
        '      <form action="/api/x?timezone=UTC"><button>提交</button></form>\n'
        "      <EmptyState action={<Button>UTC</Button>} />\n"
        '      <EmptyState action={<input type="button" value="WorkbenchRuns.run_ref" />} />\n'
        '      <Notice className="WorkbenchRuns.run_ref" message="WorkbenchRuns.run_ref" />\n'
        "      <span>WorkbenchRuns.run_ref</span>\n"
        "      <span>{safeTemplate}{badTemplate}</span>\n"
        "    </div>\n"
        "  );\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "demo.jsx", jsx, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (4, "表名列名"),
        (12, "表名列名"),
        (15, "UTC"),
        (17, "UTC"),
        (18, "表名列名"),
        (19, "表名列名"),
        (20, "表名列名"),
    ]


def test_html_catches_english_visible_copy_and_ignores_css_urls_and_structural_attrs(tmp_path):
    html = (
        "<!doctype html>\n"
        "<!-- WorkbenchRuns.run_ref -->\n"
        "{# WorkbenchRuns.run_ref UTC #}\n"
        "<style>.WorkbenchRuns.run_ref { content: 'UTC'; }</style>\n"
        "<script>const id = WorkbenchRuns.run_ref;</script>\n"
        '<div class="WorkbenchRuns.run_ref" id="WorkbenchRuns.run_ref" data-ref="WorkbenchRuns.run_ref">\n'
        '  <a href="https://example.test/page?ref=WorkbenchRuns.run_ref#UTC">查看说明</a>\n'
        '  <section aria-label="WorkbenchRuns.run_ref">\n'
        '    <input placeholder="UTC">\n'
        "    <p>WorkbenchRuns.run_ref</p>\n"
        "  </section>\n"
        "</div>\n"
    )
    hits = _scan_single(tmp_path, "sample.html", html, kind="templates")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (8, "表名列名"),
        (9, "UTC"),
        (10, "表名列名"),
    ]


def test_markdown_catches_english_visible_copy_and_strips_link_urls(tmp_path):
    md = (
        "<!-- WorkbenchRuns.run_ref -->\n"
        "[查看说明书](https://example.test/doc?ref=WorkbenchRuns.run_ref#UTC)\n"
        "![示意图](assets/WorkbenchRuns.run_ref)\n"
        "<https://example.test/doc?ref=WorkbenchRuns.run_ref>\n"
        "[manual]: https://example.test/doc?ref=WorkbenchRuns.run_ref\n"
        "WorkbenchRuns.run_ref\n"
        "| 名称 | WorkbenchRuns.run_ref |\n"
        "[WorkbenchRuns.run_ref](https://example.test/doc)\n"
    )
    hits = _scan_single(tmp_path, "manual.md", md, kind="docs")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (6, "表名列名"),
        (7, "表名列名"),
        (8, "表名列名"),
    ]


def test_new_banned_phrases_and_objective_terms_are_caught(tmp_path):
    py = 'A = "录错请删除后重新新增。"\nB = "两次条件不同，请下方查看具体差异。"\nC = "已排跨度与最少拖期小时"\n'
    hits = _scan_single(tmp_path, "phrases.py", py, kind="backend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (1, "重新新增"),
        (2, "请下方查看"),
        (3, "跨度"),
        (3, "拖期"),
    ]


def test_generate_table_docs_enforces_exact_13_closed_known_sections():
    manual_text = (REPO_ROOT / table_docs.MANUAL_REL).read_text(encoding="utf-8")
    expected_names = table_docs.expected_section_names()
    assert len(expected_names) == 13
    assert table_docs.render(manual_text)

    # 删 1 块剩 12 块 -> 报错
    begin_marker = f"{table_docs.BEGIN}batch -->"
    start = manual_text.index(begin_marker)
    end = manual_text.index(table_docs.END, start) + len(table_docs.END)
    batch_block = manual_text[start:end]
    with pytest.raises(SystemExit) as missing_exc:
        table_docs.render(manual_text[:start] + manual_text[end:])
    assert "缺失区块" in str(missing_exc.value) and "batch" in str(missing_exc.value)

    # 重 1 块变 14 块 -> 报错
    with pytest.raises(SystemExit) as dup_exc:
        table_docs.render(manual_text + "\n" + batch_block + "\n")
    assert "重复区块" in str(dup_exc.value) and "batch" in str(dup_exc.value)

    # 未闭合 -> 报错
    unclosed = manual_text[:start] + manual_text[start:end].replace(table_docs.END, "") + manual_text[end:]
    with pytest.raises(SystemExit) as unclosed_exc:
        table_docs.render(unclosed)
    assert "没有收尾" in str(unclosed_exc.value)

    # 未知区块 -> 报错
    unknown = manual_text + f"\n{table_docs.BEGIN}ghost_table -->\n{table_docs.END}\n"
    with pytest.raises(SystemExit) as unknown_exc:
        table_docs.render(unknown)
    assert "未知区块" in str(unknown_exc.value) and "ghost_table" in str(unknown_exc.value)


def test_quiet_when_clean_outputs_nothing_and_returns_zero(capsys):
    code = scanner.main(["--paths", "core/shared/field_labels.py", "--quiet-when-clean"])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == ""


def test_jsx_input_static_value_and_default_value_respect_full_tag_type(tmp_path):
    jsx = (
        "export function Inputs({ kind, expr }) {\n"
        "  return (\n"
        "    <form>\n"
        '      <input value="UTC" />\n'
        '      <input defaultValue="UTC" />\n'
        '      <input type="text" value="UTC" />\n'
        '      <input type="SUBMIT" value="UTC" />\n'
        '      <input type="button" defaultValue="UTC" />\n'
        '      <input readOnly value="UTC" />\n'
        '      <input value="UTC" type="search" />\n'
        "      <input\n"
        '        value="UTC"\n'
        '        type="email"\n'
        "      />\n"
        '      <input type="hidden" value="UTC" />\n'
        '      <input value="UTC" type="hidden" />\n'
        '      <input type="radio" value="UTC" />\n'
        '      <input type="checkbox" value="UTC" />\n'
        '      <input type="password" value="UTC" />\n'
        '      <input type="file" value="UTC" />\n'
        '      <input type={kind} value="UTC" />\n'
        '      <input type="text" value={expr} />\n'
        "      <input type=\"text\" defaultValue={'UTC'} />\n"
        '      <option value="UTC">选项</option>\n'
        '      <button value="UTC">按钮</button>\n'
        "    </form>\n"
        "  );\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "inputs.jsx", jsx, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (4, "UTC"),
        (5, "UTC"),
        (6, "UTC"),
        (7, "UTC"),
        (8, "UTC"),
        (9, "UTC"),
        (10, "UTC"),
        (12, "UTC"),
    ]


def test_jsx_native_style_tag_skips_copy_without_affecting_comments_or_components(tmp_path):
    jsx = (
        "export function Styled() {\n"
        "  return (\n"
        "    <div>\n"
        "      <style>{/* TODO: keep comment */\n"
        '        `.a { content: "UTC"; }`\n'
        "      }</style>\n"
        '      <style>.b { content: "UTC"; }</style>\n'
        '      <style media="screen">{".c { content: \'WorkbenchRuns.run_ref\'; }"}</style>\n'
        "      <div>UTC</div>\n"
        "      <Style>UTC</Style>\n"
        "    </div>\n"
        "  );\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "styled.jsx", jsx, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (9, "UTC"),
        (10, "UTC"),
    ]
    assert [(line, text) for line, text in od_comments.js_comments(jsx)] == [(4, "/* TODO: keep comment */")]


def test_dom_selector_calls_skip_args_including_nested_parens_without_affecting_tokens(tmp_path):
    js = (
        "export function pick(el, node, helper, otherFn) {\n"
        "  const a = document.querySelector('[data-ref=\"WorkbenchRuns.run_ref\"]');\n"
        "  const b = document.querySelectorAll('div:not([title=\"UTC\"])', helper('WorkbenchRuns.run_ref'));\n"
        "  const c = el?.closest('[title=\"UTC\"]');\n"
        "  const d = node.matches('[data-col=\"WorkbenchRuns.run_ref\"]');\n"
        "  const e = el.querySelector?.('[title=\"UTC\"]');\n"
        "  const f = document.querySelector /* TODO: keep */ ('[title=\"UTC\"]');\n"
        "  const visible = 'UTC';\n"
        "  const other = otherFn('[title=\"UTC\"]');\n"
        "  return [a, b, c, d, e, f, visible, other];\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "dom.js", js, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (8, "UTC"),
        (9, "UTC"),
    ]
    assert [(line, text) for line, text in od_comments.js_comments(js)] == [(7, "/* TODO: keep */")]
    str_tokens = [tok.value for tok in od_comments.js_code_tokens(js) if tok.kind == "str"]
    assert '[data-ref="WorkbenchRuns.run_ref"]' in str_tokens
    assert '[title="UTC"]' in str_tokens


def test_js_string_urls_skip_structural_urls_and_keep_non_url_copy(tmp_path):
    js = (
        "export const urls = [\n"
        "  '/api/items?timezone=UTC',\n"
        "  '/workbench?view=run&ref=WorkbenchRuns.run_ref',\n"
        "  '/workbench/manual#UTC',\n"
        "  'https://example.test/doc?tz=UTC',\n"
        "  'http://127.0.0.1:5000/api?ref=WorkbenchRuns.run_ref',\n"
        "];\n"
        "export const texts = [\n"
        "  '显示 UTC 时间',\n"
        "  '查看 https://example.test UTC',\n"
        "  '/other/path?tz=UTC',\n"
        "  'WorkbenchRuns.run_ref',\n"
        "];\n"
    )
    hits = _scan_single(tmp_path, "urls.js", js, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (9, "UTC"),
        (10, "UTC"),
        (11, "UTC"),
        (12, "表名列名"),
    ]


def test_js_template_urls_track_prefix_across_fragments_and_nested_templates(tmp_path):
    js = (
        "export function build(id, tab, page, x, utc, range) {\n"
        "  const u1 = `/api/x/${id}?timezone=UTC`;\n"
        "  const u2 = `/workbench?tab=${tab}&ref=WorkbenchRuns.run_ref&tz=UTC`;\n"
        "  const u3 = `/workbench/${page}#UTC`;\n"
        "  const u4 = `https://example.test/${x}?ref=WorkbenchRuns.run_ref&tz=UTC`;\n"
        "  const u5 = `http://localhost:5000/${page}?tz=UTC`;\n"
        "  const u6 = `https://example.test/static?tz=UTC`;\n"
        "  const u7 = `/api/x/${id}${utc ? `?timezone=UTC&range=${range}` : ''}`;\n"
        "  const u8 = `/api/x/${id}?timezone=${utc ? 'UTC' : 'local'}`;\n"
        "  const u9 = `/api/outer?next=${`/api/inner?tz=${utc ? 'UTC' : 'local'}`}`;\n"
        "  const bad1 = `显示 ${x} UTC`;\n"
        "  const bad2 = `结果 ${`/api/x/${id}?timezone=UTC`} 尾部 UTC`;\n"
        "  const bad3 = `显示 ${utc ? 'UTC' : '本地'}`;\n"
        "  return [u1, u2, u3, u4, u5, u6, u7, u8, u9, bad1, bad2, bad3];\n"
        "}\n"
    )
    hits = _scan_single(tmp_path, "tpl_urls.js", js, kind="frontend")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (11, "UTC"),
        (12, "UTC"),
        (13, "UTC"),
    ]


def test_markdown_balanced_parens_link_strips_url_and_scans_label(tmp_path):
    md = (
        "[说明](https://en.wikipedia.org/wiki/Time_(UTC))\n"
        "![图示](assets/img_(WorkbenchRuns.run_ref).png)\n"
        "[甲](https://a.test/x_(UTC)) 与 [乙](https://b.test/y_(UTC))\n"
        "[UTC](https://example.test/a_(b))\n"
        "[WorkbenchRuns.run_ref](https://example.test/a_(UTC))\n"
    )
    hits = _scan_single(tmp_path, "parens.md", md, kind="docs")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (4, "UTC"),
        (5, "表名列名"),
    ]


def test_html_input_static_value_respects_full_tag_type_and_skips_jinja_bindings(tmp_path):
    html = (
        "<!doctype html>\n"
        '<input value="UTC">\n'
        '<input type="text" value="UTC">\n'
        '<input type="SUBMIT" value="UTC">\n'
        '<input type="button" value="UTC">\n'
        '<input readonly value="UTC">\n'
        '<input value="UTC" type="search">\n'
        "<input\n"
        '  value="UTC"\n'
        '  type="text"\n'
        ">\n"
        '<input type="hidden" value="UTC">\n'
        '<input value="UTC" type="hidden">\n'
        '<input type="radio" value="UTC">\n'
        '<input type="checkbox" value="UTC">\n'
        '<input type="password" value="UTC">\n'
        '<input type="file" value="UTC">\n'
        '<option value="UTC">选项</option>\n'
        '<button value="UTC">按钮</button>\n'
        '<input type="text" value="{{ user_tz or \'UTC\' }}">\n'
        '<input type="{{ kind or \'text\' }}" value="UTC">\n'
        '<input type="{{ kind }}" value="UTC">\n'
    )
    hits = _scan_single(tmp_path, "inputs.html", html, kind="templates")
    assert [(hit["line"], hit["term"]) for hit in hits] == [
        (2, "UTC"),
        (3, "UTC"),
        (4, "UTC"),
        (5, "UTC"),
        (6, "UTC"),
        (7, "UTC"),
        (9, "UTC"),
    ]


def test_glossary_backend_scan_includes_objective_model_file():
    scan, _, _ = scanner.load_glossary(REPO_ROOT / scanner.GLOSSARY_REL)
    backend_rels = {
        path.relative_to(REPO_ROOT).as_posix() for path in scanner.iter_files(REPO_ROOT, scan["backend"], {".py"})
    }
    assert "core/models/objective.py" in backend_rels


def test_daily_gate_scope_triggers_ui_copy_and_table_docs_sync_accurately():
    specs = scope_mod.scanner_specs(str(REPO_ROOT))
    assert "tools/host_tests/test_scan_ui_copy.py" in FORMAL_FULL_TEST_PYTEST_ARGS

    for changed_path in (
        "frontend/workbench/app/PlanGantt.jsx",
        "frontend/workbench/app/shared/runtime/theme.js",
        "templates/workbench/page_base.html",
        "core/models/objective.py",
    ):
        plan = scope_mod.plan_daily_gate_scope(
            str(REPO_ROOT),
            scope_mod.ChangedPathSet([changed_path], True, changed_path),
            specs,
        )
        assert ENTRY_UI_COPY in plan.ruff_plan.boundary_scanners, changed_path

    # 单独只传 static/docs/scheduler_manual.md 必须同时触发 ui_copy、table_docs_sync 与 ui_copy 回归组
    manual_plan = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["static/docs/scheduler_manual.md"], True, "manual"),
        specs,
    )
    assert manual_plan.impact_plan.all_required_groups is False
    assert "ui_copy" in manual_plan.impact_plan.selected_group_ids
    assert "tools/host_tests/test_scan_ui_copy.py" in manual_plan.impact_plan.target_paths
    assert ENTRY_UI_COPY in manual_plan.ruff_plan.boundary_scanners
    assert ENTRY_TABLE_DOCS_SYNC in manual_plan.ruff_plan.boundary_scanners

    model_plan = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/models/workbench_material_file.py"], True, "material_file"),
        specs,
    )
    assert ENTRY_TABLE_DOCS_SYNC in model_plan.ruff_plan.boundary_scanners
    assert ENTRY_UI_COPY in model_plan.ruff_plan.boundary_scanners
    assert "file_protocol" in model_plan.impact_plan.selected_group_ids
    assert "ui_copy" in model_plan.impact_plan.selected_group_ids

    file_codec_plan = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["core/services/workbench/facts/file_codec.py"], True, "file_codec"),
        specs,
    )
    assert file_codec_plan.impact_plan.all_required_groups is False
    assert "file_protocol" in file_codec_plan.impact_plan.selected_group_ids
    assert "tests/workbench/test_workbench_file_clear_protocol.py" in file_codec_plan.impact_plan.target_paths

    docs_plan = scope_mod.plan_daily_gate_scope(
        str(REPO_ROOT),
        scope_mod.ChangedPathSet(["开发文档/README.md"], True, "readme"),
        specs,
    )
    assert ENTRY_UI_COPY not in docs_plan.ruff_plan.boundary_scanners
    assert ENTRY_TABLE_DOCS_SYNC not in docs_plan.ruff_plan.boundary_scanners
