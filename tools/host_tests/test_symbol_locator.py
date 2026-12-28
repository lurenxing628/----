"""Host-only contracts for tools.symbol_locator; these tests do not enter the product gate.

走公开 CLI 入口（``python -m tools.symbol_locator``），夹具是只含一个产品函数的临时仓库。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from tools.symbol_locator.static_index import FUNCTIONS_FILE, StaticIndex

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKUP_SCRIPTS = Path(".codestable", "checkup", "scripts")
# 夹具文件只在临时仓库里存在，拼出路径，不写成会被失效路径扫描器当成仓库路径的字面量。
SAMPLE_REL = "/".join(("core", "sample.py"))


def _fixture_repo(root: Path) -> Path:
    """临时仓库带上 symbol_locator 依赖的 tools 文件与调用图提取脚本：工具按 tools 包所在仓库定根。"""
    tools_dir = root / "tools"
    tools_dir.mkdir(parents=True)
    for name in ("__init__.py", "long_gate_paths.py"):
        shutil.copy2(REPO_ROOT / "tools" / name, tools_dir / name)
    usage_dir = tools_dir / "dead_code_usage"
    usage_dir.mkdir()
    for name in ("__init__.py", "source_ast.py"):
        shutil.copy2(REPO_ROOT / "tools" / "dead_code_usage" / name, usage_dir / name)
    shutil.copytree(
        REPO_ROOT / "tools" / "symbol_locator",
        tools_dir / "symbol_locator",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    scripts_dir = root / CHECKUP_SCRIPTS
    scripts_dir.mkdir(parents=True)
    for script in (REPO_ROOT / CHECKUP_SCRIPTS).glob("callgraph_*.py"):
        shutil.copy2(script, scripts_dir / script.name)
    sample = root / SAMPLE_REL
    sample.parent.mkdir()
    sample.write_text("def located_here():\n    return 1\n", encoding="utf-8")
    return root


def _utf16_range(line_idx: int, line_text: str, token: str, *, around: str = ""):
    if around:
        base = line_text.index(around) + around.index(token)
    else:
        base = line_text.index(token)
        assert line_text.count(token) == 1, f"{token!r} must be unique in {line_text!r}"
    prefix = line_text[:base]
    start = len(prefix.encode("utf-16-le")) // 2
    return [line_idx, start, start + len(token)]


def test_relative_callgraph_dir_is_read_where_the_rebuild_wrote_it(tmp_path):
    """仓库外运行且快照缺失需要重建时，相对 CHECKUP_CALLGRAPH 按调用方 cwd 解析一次，读与写落在同一目录。"""
    repo = _fixture_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    env = dict(
        os.environ,
        CHECKUP_CALLGRAPH="relative-callgraph",
        PYTHONPATH=str(repo),
        PYTHONDONTWRITEBYTECODE="1",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "tools.symbol_locator", "whereis", "located_here"],
        cwd=str(outside),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split(":", 1)[0] == SAMPLE_REL
    assert (outside / "relative-callgraph" / FUNCTIONS_FILE).is_file()
    assert not (repo / "relative-callgraph").exists()


def test_scip_deep_utf16_column_alignment_on_cjk_line_and_end_passthrough(tmp_path):
    """含中文前缀行的 SCIP UTF-16 列号与 AST UTF-8 字节列号正确对齐，且静态定义 end 透传免全表扫描。"""
    from tools.symbol_locator import scip_deep

    rel = "/".join(("core", "cjk_caller.py"))
    src_file = tmp_path / rel
    src_file.parent.mkdir(parents=True)
    # 中文前缀使 UTF-8 字节列号与 UTF-16 码元列号不同：
    # '    标签 = "排产计划"; target_fn()' -> target_fn 起始 UTF-16 列号 = 17，UTF-8 字节列号 = 29
    src_file.write_text(
        'def target_fn():\n    return 1\n\ndef caller_fn():\n    标签 = "排产计划"; target_fn()\n    return target_fn\n',
        encoding="utf-8",
    )
    target_sym = "scip-python python aps deadbeef `core.cjk_caller`/target_fn()."
    caller_sym = "scip-python python aps deadbeef `core.cjk_caller`/caller_fn()."
    call_line = '    标签 = "排产计划"; target_fn()'
    prefix = call_line[: call_line.index("target_fn")]
    utf16_start = len(prefix.encode("utf-16-le")) // 2
    utf16_end = utf16_start + len("target_fn")
    utf8_start = len(prefix.encode("utf-8"))
    utf8_end = utf8_start + len("target_fn")
    assert utf16_start != utf8_start
    ref_line = "    return target_fn"
    ref_col = ref_line.index("target_fn")

    docs = [
        {
            "relative_path": rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": [
                {"symbol": target_sym, "symbol_roles": 1, "range": [0, 4, 13]},
                {"symbol": caller_sym, "symbol_roles": 1, "range": [3, 4, 13]},
                {"symbol": target_sym, "symbol_roles": 0, "range": [4, utf16_start, utf16_end]},
                {"symbol": target_sym, "symbol_roles": 0, "range": [5, ref_col, ref_col + len("target_fn")]},
            ],
        }
    ]

    static = StaticIndex(
        functions={
            f"{rel}::target_fn": {"rel": rel, "line": 1, "end": 2, "name": "target_fn"},
            f"{rel}::caller_fn": {"rel": rel, "line": 4, "end": 6, "name": "caller_fn"},
        },
        edges=[],
        dynamic=[],
    )
    target_defs = scip_deep._definitions_for_name(docs, "target_fn", static)
    assert len(target_defs) == 1 and target_defs[0]["end"] == 2
    callers = scip_deep._callers_for_defs(docs, target_defs, str(tmp_path))
    # 仅第 5 行真实调用命中；第 6 行裸引用 return target_fn 被排除
    assert [(row["path"], row["line"]) for row in callers] == [(rel, 5)]

    caller_defs = scip_deep._definitions_for_name(docs, "caller_fn", static)
    assert len(caller_defs) == 1 and caller_defs[0]["end"] == 6
    callees = scip_deep._callees_for_defs(docs, caller_defs, str(tmp_path))
    assert [(row["path"], row["line"], row["symbol"]) for row in callees] == [(rel, 5, target_sym)]

    # 同行 UTF-8 编码声明也经 scip_occ_span 归一化到 UTF-16 后准确命中调用位
    utf8_docs = [
        {
            "relative_path": rel,
            "position_encoding": "UTF8CodeUnitOffsetFromLineStart",
            "occurrences": [
                {"symbol": target_sym, "symbol_roles": 1, "range": [0, 4, 13]},
                {"symbol": target_sym, "symbol_roles": 0, "range": [4, utf8_start, utf8_end]},
                {"symbol": target_sym, "symbol_roles": 0, "range": [5, ref_col, ref_col + len("target_fn")]},
            ],
        }
    ]
    utf8_callers = scip_deep._callers_for_defs(utf8_docs, target_defs, str(tmp_path))
    assert [(row["path"], row["line"]) for row in utf8_callers] == [(rel, 5)]


def test_scip_deep_adjacent_cjk_fstring_and_call_arg_exclusion(tmp_path):
    """相邻中文 f-string 在 Py3.8 下不崩溃且准确命中内嵌调用；factory(target).run() 不把实参 target 误判为调用位。"""
    from tools.symbol_locator import scip_deep

    rel = "/".join(("core", "fstring_and_chain.py"))
    src_file = tmp_path / rel
    src_file.parent.mkdir(parents=True)
    fstring_line = '    msg = f"中文前缀" f"第二段{target_fn()}"'
    chain_line = "    factory(target_fn).run()"
    src_file.write_text(
        "\n".join(
            [
                "def target_fn():",
                "    return 1",
                "",
                "def caller_fn(factory):",
                fstring_line,
                chain_line,
                "    return msg",
                "",
            ]
        ),
        encoding="utf-8",
    )

    target_sym = "scip-python python aps deadbeef `core.fstring_and_chain`/target_fn()."
    factory_sym = "scip-python python aps deadbeef `core.fstring_and_chain`/factory()."
    run_sym = "scip-python python aps deadbeef `core.fstring_and_chain`/Runner#run()."
    docs = [
        {
            "relative_path": rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": [
                {"symbol": target_sym, "symbol_roles": 1, "range": [0, 4, 13]},
                {"symbol": target_sym, "symbol_roles": 0, "range": _utf16_range(4, fstring_line, "target_fn")},
                {"symbol": factory_sym, "symbol_roles": 0, "range": _utf16_range(5, chain_line, "factory")},
                {"symbol": target_sym, "symbol_roles": 0, "range": _utf16_range(5, chain_line, "target_fn")},
                {"symbol": run_sym, "symbol_roles": 0, "range": _utf16_range(5, chain_line, "run")},
            ],
        }
    ]
    static = StaticIndex(
        functions={f"{rel}::target_fn": {"rel": rel, "line": 1, "end": 2, "name": "target_fn"}},
        edges=[],
        dynamic=[],
    )
    target_defs = scip_deep._definitions_for_name(docs, "target_fn", static)
    callers = scip_deep._callers_for_defs(docs, target_defs, str(tmp_path))
    # 仅第 5 行相邻中文 f-string 内的 target_fn() 命中；第 6 行 factory(target_fn).run() 中的实参被排除
    assert [(row["path"], row["line"]) for row in callers] == [(rel, 5)]

    # 本仓含相邻中文 f-string 的真实文件扫描零崩溃
    real_lines, real_spans = scip_deep._call_func_ranges(str(REPO_ROOT), "tools/boundary_baseline.py")
    assert real_lines and real_spans


def test_scip_deep_three_elem_enclosing_and_prod_test_same_name_coexistence(tmp_path):
    """单行三元 enclosing_range 不跨行串线；静态表有同名产品函数时仍完整保留测试独有同名定义及其调用。"""
    from tools.symbol_locator import scip_deep

    one_liner_rel = "/".join(("core", "one_liner.py"))
    (tmp_path / one_liner_rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / one_liner_rel).write_text(
        "def one_liner(): return a()\n\ndef other(): return b()\n",
        encoding="utf-8",
    )
    one_sym = "scip-python python aps deadbeef `core.one_liner`/one_liner()."
    a_sym = "scip-python python aps deadbeef `core.one_liner`/a()."
    b_sym = "scip-python python aps deadbeef `core.one_liner`/b()."
    one_docs = [
        {
            "relative_path": one_liner_rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": [
                # 三元 enclosing_range=[0, 0, 28] 终列 28 远超文件行数，止行必须仍为第 1 行
                {"symbol": one_sym, "symbol_roles": 1, "range": [0, 4, 13], "enclosing_range": [0, 0, 28]},
                {"symbol": a_sym, "symbol_roles": 0, "range": [0, 24, 25]},
                {"symbol": b_sym, "symbol_roles": 0, "range": [2, 20, 21]},
            ],
        }
    ]
    empty_static = StaticIndex({}, [], [])
    one_defs = scip_deep._definitions_for_name(one_docs, "one_liner", empty_static)
    assert len(one_defs) == 1 and one_defs[0]["line"] == 1 and one_defs[0]["end"] == 1
    one_callees = scip_deep._callees_for_defs(one_docs, one_defs, str(tmp_path))
    assert [(row["path"], row["line"], row["symbol"]) for row in one_callees] == [(one_liner_rel, 1, a_sym)]

    # 产品与测试各自定义同名 _at：StaticIndex 仅索引产品文件，SCIP 含两侧定义，测试 _at 及其被调不能丢失
    prod_rel = "/".join(("core", "prod_at.py"))
    test_rel = "/".join(("tests", "test_prod_at.py"))
    (tmp_path / test_rel).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / prod_rel).write_text("def _at():\n    return prod_helper()\n", encoding="utf-8")
    (tmp_path / test_rel).write_text(
        "def _at():\n    return test_helper()\n\ndef test_case():\n    _at()\n", encoding="utf-8"
    )

    prod_at_sym = "scip-python python aps deadbeef `core.prod_at`/_at()."
    prod_helper_sym = "scip-python python aps deadbeef `core.prod_at`/prod_helper()."
    test_at_sym = "scip-python python aps deadbeef `tests.test_prod_at`/_at()."
    test_helper_sym = "scip-python python aps deadbeef `tests.test_prod_at`/test_helper()."
    coexist_docs = [
        {
            "relative_path": prod_rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": [
                {"symbol": prod_at_sym, "symbol_roles": 1, "range": [0, 4, 7]},
                {"symbol": prod_helper_sym, "symbol_roles": 0, "range": [1, 11, 22]},
            ],
        },
        {
            "relative_path": test_rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": [
                {"symbol": test_at_sym, "symbol_roles": 1, "range": [0, 4, 7], "enclosing_range": [0, 0, 1, 24]},
                {"symbol": test_helper_sym, "symbol_roles": 0, "range": [1, 11, 22]},
                {"symbol": test_at_sym, "symbol_roles": 0, "range": [4, 4, 7]},
            ],
        },
    ]
    prod_only_static = StaticIndex(
        functions={f"{prod_rel}::_at": {"rel": prod_rel, "line": 1, "end": 2, "name": "_at"}},
        edges=[],
        dynamic=[],
    )
    at_defs = scip_deep._definitions_for_name(coexist_docs, "_at", prod_only_static)
    assert {(d["path"], d["line"], d["end"]) for d in at_defs} == {(prod_rel, 1, 2), (test_rel, 1, 2)}
    at_callees = scip_deep._callees_for_defs(coexist_docs, at_defs, str(tmp_path))
    assert {(row["path"], row["line"], row["symbol"]) for row in at_callees} == {
        (prod_rel, 2, prod_helper_sym),
        (test_rel, 2, test_helper_sym),
    }
    at_callers = scip_deep._callers_for_defs(coexist_docs, at_defs, str(tmp_path))
    assert [(row["path"], row["line"], row["target_symbol"]) for row in at_callers] == [(test_rel, 5, test_at_sym)]


def test_scip_deep_dynamic_dispatch_callees_and_real_repo_candidates(tmp_path):
    """条件表达式、内联字典分派与 or 兜底的被调目标均被双向识别，且排除条件实参、下标、解包字典与调用参数。"""
    from tools.symbol_locator import scip_deep

    rel = "/".join(("core", "dispatch_targets.py"))
    src_file = tmp_path / rel
    src_file.parent.mkdir(parents=True)
    ifexp_line = "    (fn_a if cond_fn(flag) else obj.fn_b)(arg_fn)"
    dict_line = '    {"k1": h1, **extra_handlers, "k2": obj.h2}[pick_key(k)](arg_fn)'
    dict_key_kw_line = "    {key_fn: h3}[k](kw=kw_fn)"
    or_line = "    (primary_cb or fallback_cb)(arg_fn)"
    lines = [
        "def fn_a(x): return x",
        "def cond_fn(x): return x",
        "def flag(): return True",
        "def arg_fn(): return 1",
        "def h1(x): return x",
        "def extra_handlers(): return {}",
        "def pick_key(x): return x",
        "def k(): return 'k1'",
        "def key_fn(): return 'k3'",
        "def h3(kw=None): return kw",
        "def kw_fn(): return 2",
        "def primary_cb(x): return x",
        "def fallback_cb(x): return x",
        "class Obj:",
        "    def fn_b(self, x): return x",
        "    def h2(self, x): return x",
        "def dispatch_caller(obj):",
        ifexp_line,
        dict_line,
        dict_key_kw_line,
        or_line,
    ]
    src_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _fn_sym(name: str) -> str:
        return f"scip-python python aps deadbeef `core.dispatch_targets`/{name}()."

    def _method_sym(name: str) -> str:
        return f"scip-python python aps deadbeef `core.dispatch_targets`/Obj#{name}()."

    sym_map = {
        "fn_a": _fn_sym("fn_a"),
        "cond_fn": _fn_sym("cond_fn"),
        "flag": _fn_sym("flag"),
        "arg_fn": _fn_sym("arg_fn"),
        "h1": _fn_sym("h1"),
        "extra_handlers": _fn_sym("extra_handlers"),
        "pick_key": _fn_sym("pick_key"),
        "k": _fn_sym("k"),
        "key_fn": _fn_sym("key_fn"),
        "h3": _fn_sym("h3"),
        "kw_fn": _fn_sym("kw_fn"),
        "primary_cb": _fn_sym("primary_cb"),
        "fallback_cb": _fn_sym("fallback_cb"),
        "fn_b": _method_sym("fn_b"),
        "h2": _method_sym("h2"),
        "dispatch_caller": _fn_sym("dispatch_caller"),
    }

    occurrences = [
        {"symbol": sym_map["fn_a"], "symbol_roles": 1, "range": _utf16_range(0, lines[0], "fn_a")},
        {"symbol": sym_map["cond_fn"], "symbol_roles": 1, "range": _utf16_range(1, lines[1], "cond_fn")},
        {"symbol": sym_map["flag"], "symbol_roles": 1, "range": _utf16_range(2, lines[2], "flag")},
        {"symbol": sym_map["arg_fn"], "symbol_roles": 1, "range": _utf16_range(3, lines[3], "arg_fn")},
        {"symbol": sym_map["h1"], "symbol_roles": 1, "range": _utf16_range(4, lines[4], "h1")},
        {
            "symbol": sym_map["extra_handlers"],
            "symbol_roles": 1,
            "range": _utf16_range(5, lines[5], "extra_handlers"),
        },
        {"symbol": sym_map["pick_key"], "symbol_roles": 1, "range": _utf16_range(6, lines[6], "pick_key")},
        {"symbol": sym_map["k"], "symbol_roles": 1, "range": _utf16_range(7, lines[7], "k", around="def k(")},
        {"symbol": sym_map["key_fn"], "symbol_roles": 1, "range": _utf16_range(8, lines[8], "key_fn")},
        {"symbol": sym_map["h3"], "symbol_roles": 1, "range": _utf16_range(9, lines[9], "h3")},
        {"symbol": sym_map["kw_fn"], "symbol_roles": 1, "range": _utf16_range(10, lines[10], "kw_fn")},
        {"symbol": sym_map["primary_cb"], "symbol_roles": 1, "range": _utf16_range(11, lines[11], "primary_cb")},
        {"symbol": sym_map["fallback_cb"], "symbol_roles": 1, "range": _utf16_range(12, lines[12], "fallback_cb")},
        {"symbol": sym_map["fn_b"], "symbol_roles": 1, "range": _utf16_range(14, lines[14], "fn_b")},
        {"symbol": sym_map["h2"], "symbol_roles": 1, "range": _utf16_range(15, lines[15], "h2")},
        {
            "symbol": sym_map["dispatch_caller"],
            "symbol_roles": 1,
            "range": _utf16_range(16, lines[16], "dispatch_caller"),
            "enclosing_range": [16, 0, 20, len(or_line)],
        },
        # 第 18 行（index 17）: (fn_a if cond_fn(flag) else obj.fn_b)(arg_fn)
        {"symbol": sym_map["fn_a"], "symbol_roles": 0, "range": _utf16_range(17, ifexp_line, "fn_a")},
        {"symbol": sym_map["cond_fn"], "symbol_roles": 0, "range": _utf16_range(17, ifexp_line, "cond_fn")},
        {"symbol": sym_map["flag"], "symbol_roles": 0, "range": _utf16_range(17, ifexp_line, "flag")},
        {"symbol": sym_map["fn_b"], "symbol_roles": 0, "range": _utf16_range(17, ifexp_line, "fn_b")},
        {"symbol": sym_map["arg_fn"], "symbol_roles": 0, "range": _utf16_range(17, ifexp_line, "arg_fn")},
        # 第 19 行（index 18）: {"k1": h1, **extra_handlers, "k2": obj.h2}[pick_key(k)](arg_fn)
        {"symbol": sym_map["h1"], "symbol_roles": 0, "range": _utf16_range(18, dict_line, "h1")},
        {
            "symbol": sym_map["extra_handlers"],
            "symbol_roles": 0,
            "range": _utf16_range(18, dict_line, "extra_handlers"),
        },
        {"symbol": sym_map["h2"], "symbol_roles": 0, "range": _utf16_range(18, dict_line, "h2")},
        {"symbol": sym_map["pick_key"], "symbol_roles": 0, "range": _utf16_range(18, dict_line, "pick_key")},
        {"symbol": sym_map["k"], "symbol_roles": 0, "range": _utf16_range(18, dict_line, "k", around="(k)")},
        {"symbol": sym_map["arg_fn"], "symbol_roles": 0, "range": _utf16_range(18, dict_line, "arg_fn")},
        # 第 20 行（index 19）: {key_fn: h3}[k](kw=kw_fn)
        {"symbol": sym_map["key_fn"], "symbol_roles": 0, "range": _utf16_range(19, dict_key_kw_line, "key_fn")},
        {"symbol": sym_map["h3"], "symbol_roles": 0, "range": _utf16_range(19, dict_key_kw_line, "h3")},
        {"symbol": sym_map["k"], "symbol_roles": 0, "range": _utf16_range(19, dict_key_kw_line, "k", around="[k]")},
        {"symbol": sym_map["kw_fn"], "symbol_roles": 0, "range": _utf16_range(19, dict_key_kw_line, "kw_fn")},
        # 第 21 行（index 20）: (primary_cb or fallback_cb)(arg_fn)
        {"symbol": sym_map["primary_cb"], "symbol_roles": 0, "range": _utf16_range(20, or_line, "primary_cb")},
        {"symbol": sym_map["fallback_cb"], "symbol_roles": 0, "range": _utf16_range(20, or_line, "fallback_cb")},
        {"symbol": sym_map["arg_fn"], "symbol_roles": 0, "range": _utf16_range(20, or_line, "arg_fn")},
    ]
    docs = [
        {
            "relative_path": rel,
            "position_encoding": "UTF16CodeUnitOffsetFromLineStart",
            "occurrences": occurrences,
        }
    ]
    empty_static = StaticIndex({}, [], [])

    expected_hits = {
        "fn_a": [(rel, 18)],
        "cond_fn": [(rel, 18)],
        "fn_b": [(rel, 18)],
        "h1": [(rel, 19)],
        "h2": [(rel, 19)],
        "pick_key": [(rel, 19)],
        "h3": [(rel, 20)],
        "primary_cb": [(rel, 21)],
        "fallback_cb": [(rel, 21)],
    }
    for name, expected_locs in expected_hits.items():
        defs = scip_deep._definitions_for_name(docs, name, empty_static)
        assert len(defs) == 1
        callers = scip_deep._callers_for_defs(docs, defs, str(tmp_path))
        assert [(row["path"], row["line"]) for row in callers] == expected_locs

    for excluded in ("flag", "extra_handlers", "k", "key_fn", "arg_fn", "kw_fn"):
        defs = scip_deep._definitions_for_name(docs, excluded, empty_static)
        assert len(defs) == 1
        assert scip_deep._callers_for_defs(docs, defs, str(tmp_path)) == []

    caller_defs = scip_deep._definitions_for_name(docs, "dispatch_caller", empty_static)
    assert len(caller_defs) == 1
    callees = scip_deep._callees_for_defs(docs, caller_defs, str(tmp_path))
    assert {(row["line"], row["symbol"]) for row in callees} == {
        (18, sym_map["fn_a"]),
        (18, sym_map["cond_fn"]),
        (18, sym_map["fn_b"]),
        (19, sym_map["h1"]),
        (19, sym_map["h2"]),
        (19, sym_map["pick_key"]),
        (20, sym_map["h3"]),
        (21, sym_map["primary_cb"]),
        (21, sym_map["fallback_cb"]),
    }

    # 验证本仓 3 个真实生产文件中的 2 + 2 + 5 = 9 个动态分派候选跨度均被 _call_func_ranges 精确纳入
    def _span_on_unique_line(file_lines, anchor: str, token: str):
        matches = [(idx + 1, line) for idx, line in enumerate(file_lines) if anchor in line]
        assert len(matches) == 1, f"expected unique line matching {anchor!r}, got {len(matches)}"
        line_no, line_text = matches[0]
        assert line_text.count(token) == 1, f"{token!r} must be unique on line {line_no}"
        start_char = line_text.index(token)
        start_u16 = len(line_text[:start_char].encode("utf-16-le")) // 2
        return (line_no, start_u16), (line_no, start_u16 + len(token))

    real_cases = [
        (
            "core/services/workbench/report/catalog.py",
            [
                ("(utilization_report if", "utilization_report"),
                ("(utilization_report if", "downtime_report"),
            ],
            [("(utilization_report if", "scope")],
        ),
        (
            "core/services/workbench/process/file_hours_values.py",
            [
                ("(us_to_hours if", "us_to_hours"),
                ("(us_to_hours if", "us_to_days"),
            ],
            [("(us_to_hours if", "_HOURS_LABELS")],
        ),
        (
            "core/services/workbench/resource/projection.py",
            [
                ('"op_type": _op_type,', "_op_type"),
                ('"machine": _machine,', "_machine"),
                ('"operator": _operator,', "_operator"),
                ('"machine_group": _machine_group,', "_machine_group"),
                ('"shift_profile": _shift_profile,', "_shift_profile"),
            ],
            [("}[kind](entity, raw, state)", "kind")],
        ),
    ]
    checked_count = 0
    for real_rel, required_targets, excluded_tokens in real_cases:
        file_lines, spans = scip_deep._call_func_ranges(str(REPO_ROOT), real_rel)
        for anchor, token in required_targets:
            assert _span_on_unique_line(file_lines, anchor, token) in spans
            checked_count += 1
        for anchor, token in excluded_tokens:
            assert _span_on_unique_line(file_lines, anchor, token) not in spans
    assert checked_count == 9
