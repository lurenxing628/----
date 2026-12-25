"""Host-only contracts for tools.scan_constant_arguments; these tests do not enter the product gate.

夹具是临时仓库里的真实写法：正例锁住“该报的报出来、依据写对”，反例锁住“引用表不完整或有一处不同就不报”。
"""

from __future__ import annotations

import json
import textwrap

from tools import scan_constant_arguments as scanner


def _p(*parts):
    # 夹具文件只在临时仓库里存在，拼出路径，不写成会被失效路径扫描器当成仓库路径的字面量。
    return "/".join(parts)


M = _p("core", "m.py")
T = _p("tests", "test_m.py")


def _scan(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return scanner.scan(str(root))


def _arguments(result):
    return {
        (item["function"].split("::", 1)[1], item["parameter"]): item
        for item in result["findings"]
        if item["kind"] == scanner.CONSTANT_ARGUMENT
    }


def _empties(result):
    return {item["name"]: item for item in result["findings"] if item["kind"] == scanner.CONSTANT_EMPTY}


def test_constant_arguments_report_omitted_shared_and_always_passed_literals(tmp_path):
    result = _scan(
        tmp_path,
        {
            M: """
            def fetch(key, *, strict=False, limit=10, mode="fast", label=None):
                return key, strict, limit, mode, label

            def load(path, required=False):
                return path, required

            def read_all():
                fetch("a", label="x")
                fetch("b", limit=10, mode="fast", label="y")
                return load("p", required=True), load("q", required=True)
        """,
            T: """
            from core.m import fetch, load

            def test_strict_fetch():
                assert fetch("t", strict=True)
                assert load("t")
        """,
        },
    )
    found = _arguments(result)
    assert set(found) == {("fetch", "strict"), ("fetch", "limit"), ("fetch", "mode"), ("load", "required")}
    strict = found[("fetch", "strict")]
    assert (strict["value"], strict["value_source"], strict["calls"]) == ("False", "default", [f"{M}:8", f"{M}:9"])
    assert strict["test_deviations"] == [{"site": f"{T}:4", "value": "传 True"}]
    assert (found[("fetch", "limit")]["value"], found[("fetch", "limit")]["value_source"]) == (
        "10",
        "default_and_literal",
    )
    assert found[("fetch", "mode")]["value"] == "'fast'"
    required = found[("load", "required")]
    assert (required["value"], required["value_source"], required["default"]) == ("True", "literal", "False")
    assert required["test_deviations"] == [{"site": f"{T}:5", "value": "没传（用默认值）"}]


def test_constant_arguments_skip_escapes_unresolved_names_star_calls_and_differing_values(tmp_path):
    result = _scan(
        tmp_path,
        {
            M: """
        def escaped(value, flag=False):
            return value

        def mirrored(value, flag=False):
            return value

        def starred(value, flag=False):
            return value

        def spread(value, flag=False):
            return value

        def varied(value, flag=False):
            return value

        HANDLERS = {"escaped": escaped}

        def caller(row, args, options, plugin):
            escaped(row)
            mirrored(row)
            plugin.mirrored(row, flag=True)
            starred(row)
            starred(*args)
            spread(row)
            spread(row, **options)
            varied(row)
            return varied(row, flag=True)
    """
        },
    )
    assert _arguments(result) == {}


def test_constant_arguments_literal_dict_unpack_keeps_original_ast_binding_undecidable(tmp_path):
    # A-06：直接调用 f(**{"x": 1}) 保持原始 AST Binding（decidable=False 且不泄露合成表达式），
    # 既不误报生产恒定实参，测试里出现 **{"x": 1} 也不崩溃且按不可判定引用报告。
    result = _scan(
        tmp_path,
        {
            M: """
            def direct_unpack(x=0, y=1):
                return x, y

            def prod_const(x=0):
                return x

            def main():
                direct_unpack(**{"x": 1})
                return prod_const()
        """,
            T: """
            from core.m import prod_const

            def test_unpack():
                assert prod_const(**{"x": 1}) == 1
        """,
        },
    )
    found = _arguments(result)
    assert set(found) == {("prod_const", "x")}
    assert found[("prod_const", "x")]["test_deviations"] == [{"site": f"{T}:4", "value": "不可判定的引用（call）"}]


def test_constant_arguments_need_a_production_call_and_skip_dispatch_that_the_index_cannot_see(tmp_path):
    result = _scan(
        tmp_path,
        {
            M: """
            import queue

            JOBS = queue.Queue()
            FACTORIES = queue.Queue()

            def tested_only(value, flag=False):
                return value

            class Job:
                def run(self, fast=False):
                    return fast

            class RetryJob(Job):
                def run(self, fast=False):
                    return not fast

            class Widget:
                def __init__(self, size=1):
                    self.size = size

            def submit():
                JOBS.put(RetryJob())
                FACTORIES.put(Widget)
                return RetryJob().run(), Widget()

            def drive():
                job: Job = JOBS.get()
                job.run(fast=True)
                return FACTORIES.get()(size=2)

            def scaled(values):
                scale = lambda value, factor=2: value * factor
                return scale(1), list(map(scale, values))
        """,
            T: """
            from core.m import tested_only

            def test_tested_only():
                assert tested_only(1, flag=True) == 1
        """,
        },
    )
    # RetryJob.run 真实会经 Job 注解的接收者收到 fast=True，Widget 会经队列里的类对象收到 size=2，
    # lambda 经 map 被外部调用：索引对这三处都不留标记，所以都不判定。
    assert _arguments(result) == {}


def test_constant_arguments_skip_call_sites_whose_binding_depends_on_the_path(tmp_path):
    # 经实例调用时 True 对到 x，经类调用时 True 对到 self、x 用默认值：同一调用点两种绑定，不判定。
    result = _scan(
        tmp_path,
        {
            M: """
        class C:
            def f(self, x=False, y=False):
                return x, y

        def main(choose):
            c = C()
            return (c.f if choose else C.f)(True)
    """
        },
    )
    assert _arguments(result) == {}


def test_constant_empty_reports_read_only_module_containers_and_lists_test_writes(tmp_path):
    result = _scan(
        tmp_path,
        {
            M: """
            from typing import Dict, Tuple

            EXTRA_RULES = []
            ALIASES: Dict[str, str] = {}
            IGNORED_ERRORS: Tuple[type, ...] = ()
            SEEN = frozenset()

            def rules():
                for rule in EXTRA_RULES:
                    yield rule

            def alias(key):
                return ALIASES.get(key, key)

            def check(name, action):
                if name in SEEN or IGNORED_ERRORS:
                    return [rule for rule in EXTRA_RULES if rule]
                try:
                    return action()
                except IGNORED_ERRORS:
                    return None
        """,
            T: """
            from core import m

            def test_rules():
                m.EXTRA_RULES.append("x")
                assert list(m.rules()) == ["x"]
        """,
        },
    )
    found = _empties(result)
    assert set(found) == {"EXTRA_RULES", "ALIASES", "IGNORED_ERRORS", "SEEN"}
    assert [read["use"] for read in found["EXTRA_RULES"]["reads"]] == ["迭代", "迭代"]
    assert found["ALIASES"]["reads"] == [{"site": f"{M}:13", "use": "调用 .get()"}]
    assert {read["use"] for read in found["IGNORED_ERRORS"]["reads"]} == {"真值", "异常匹配"}
    assert (found["SEEN"]["value"], found["SEEN"]["reads"][0]["use"]) == ("frozenset()", "比较")
    assert found["EXTRA_RULES"]["test_deviations"] == [{"site": f"{T}:4", "value": "调用 .append()"}]


def test_constant_empty_skips_written_escaping_aliased_rebound_and_unresolved_containers(tmp_path):
    result = _scan(
        tmp_path,
        {
            M: """
        CACHE = {}
        REGISTRY = {}
        PENDING = []
        DEFAULTS = ()
        STATE = []
        OPTIONS = []
        LEFT = RIGHT = []

        def remember(key, value, sink, module):
            CACHE.update({key: value})
            REGISTRY[key] = value
            sink(PENDING)
            for item in OPTIONS:
                module.OPTIONS.append(item)
            return key in LEFT or key in RIGHT

        def defaults():
            return DEFAULTS

        def reset():
            global STATE
            for item in STATE:
                print(item)
            STATE = [1]
    """
        },
    )
    assert _empties(result) == {}


def test_constant_empty_needs_the_real_builtin_constructor(tmp_path):
    # 模块里自定义的同名工厂不是内置构造器，它返回的容器不空。
    result = _scan(
        tmp_path,
        {
            M: """
            def dict():
                return {"hot": 1}

            REGISTRY = dict()

            def lookup(key):
                return REGISTRY.get(key)
        """,
            _p("core", "n.py"): """
            CACHE = dict()

            def read(key):
                return CACHE.get(key)
        """,
        },
    )
    assert set(_empties(result)) == {"CACHE"}


def test_constant_empty_counts_operands_the_other_side_may_take_as_escapes(tmp_path):
    # 作比较、运算、增量赋值的操作数或下标（含切片分量、扩展切片 grid[x:, 0] 的各维）时，接收它的另一方不是字面量，
    # 就可能经协议方法把它当实参拿走：仓库对象的 __eq__ / __getitem__，列表里元素的 __eq__（in），类型未知的队列
    # 取出物、累加目标都算传出。另一方是字面量、或它自己作 in 右边的容器时只读。
    result = _scan(
        tmp_path,
        {
            M: """
        from queue import Queue

        EMPTY = []
        WINDOW = []
        ROWS = []
        COLUMN = []
        NEEDLE = []
        PENDING = []
        TAIL = ()
        NESTED = ()
        PLAIN = ()
        TAGS = ()

        class Consumer:
            def __eq__(self, other):
                other.append(1)
                return True

            def __getitem__(self, key):
                key.start.append(1)
                return 0

        def make_consumer():
            queue = Queue()
            queue.put(Consumer())
            return queue.get()

        def check(consumer: Consumer, total, first, second):
            total += TAIL
            return (consumer == EMPTY, Consumer()[WINDOW:], Consumer()[ROWS:, 0], Consumer()[1:, COLUMN],
                    NEEDLE in [Consumer()], make_consumer() == PENDING, first + second == NESTED, total, PLAIN == (),
                    "x" in TAGS, TAGS + ("y",))
    """
        },
    )
    assert set(_empties(result)) == {"PLAIN", "TAGS"}


def test_constant_empty_counts_import_def_and_class_rebinding_as_writes(tmp_path):
    # import / def / class 重新绑定同名模块变量也是写入：BACKEND 在运行时是 json 模块，真值为真。
    result = _scan(
        tmp_path,
        {
            M: """
        BACKEND = {}
        try:
            import json as BACKEND
        except ImportError:
            pass

        HANDLERS = []

        def HANDLERS():
            return []

        TIMEOUTS = {}

        def enabled():
            if BACKEND or HANDLERS:
                return True
            return bool(TIMEOUTS.get("default"))
    """
        },
    )
    assert set(_empties(result)) == {"TIMEOUTS"}


def test_module_alias_cycles_do_not_stop_the_scan(tmp_path):
    # os.path.os 就是 os：沿模块别名环取属性的写法照常求解收敛，同一份代码里的恒定实参照常报出。
    result = _scan(
        tmp_path,
        {
            M: """
        import os

        root = os

        def step():
            global root
            root = root.path.os

        def fetch(key, strict=False):
            return key, strict

        def main():
            step()
            return fetch("a")
    """
        },
    )
    assert set(_arguments(result)) == {("fetch", "strict")}


def test_cli_prints_json_and_text_grouped_by_file(tmp_path, capsys):
    _scan(
        tmp_path,
        {
            M: """
        IGNORED = ()

        def fetch(key, strict=False):
            return key

        def read(key):
            if key in IGNORED:
                return None
            return fetch(key)
    """
        },
    )
    assert scanner.main(["--json", "--repo-root", str(tmp_path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["totals"] == {scanner.CONSTANT_ARGUMENT: 1, scanner.CONSTANT_EMPTY: 1}
    assert scanner.main(["--repo-root", str(tmp_path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1:] == [
        M,
        f"  :1 恒空常量 IGNORED = ()：1 处生产/工具读取都只读（{M}:7 比较）",
        f"  :3 恒定实参 fetch(strict) 恒用默认值 False：1 处生产/工具调用都没传（{M}:9）",
    ]


def test_constant_arguments_partial_real_origin_and_non_type_dict_strings(tmp_path):
    # A-01 & A-07：普通字典/dict()/update() 中的 HTTP ETag、NUL、Optional[()] 字符串绝不崩溃；
    # 跨文件 partial 保留真实来源：x=0 与生产默认 0 一致时无偏差，改为 x=4 时准确展示真实来源字面量 "传 4"；
    # 多来源不一致时放弃恒定结论；无真实源码合成调用不崩溃。
    helper = _p("tests", "helper.py")
    base_files = {
        _p("core", "__init__.py"): "",
        M: """
            from flask import Flask

            HEADERS = {"ETag": '"v1.2.3"'}
            D1 = dict(ETag='"v1.2.3"')
            D2 = {}
            D2.update(ETag='"v1.2.3"')
            BAD_NUL = {"x": "a\\x00b"}
            BAD_OPT = {"x": "Optional[()]"}

            def f(x=0):
                return x

            def multi(x=0):
                return x

            def wsgi(environ, start_response, strict=False):
                return [b"ok"]

            def prod(app: Flask):
                app.wsgi_app = wsgi
                return f(), multi()
        """,
        helper: """
            from functools import partial
            from core.m import f, multi

            g_zero = partial(f, x=0)
            g_four = partial(f, x=4)

            def make_multi(flag):
                return partial(multi, x=1) if flag else partial(multi, x=2)
        """,
        T: """
            from tests.helper import g_four, g_zero, make_multi

            def test_partial_calls(flag):
                g_zero()
                g_four()
                make_multi(flag)()
        """,
    }
    result = _scan(tmp_path, base_files)
    found = _arguments(result)
    assert ("f", "x") in found
    devs_by_site = {d["site"]: d["value"] for d in found[("f", "x")]["test_deviations"]}
    # g_zero() 在第 4 行传的真实字面量 0 与生产默认值 0 一致，不报偏差；g_four() 在第 5 行准确显示 "传 4"。
    assert f"{T}:4" not in devs_by_site
    assert devs_by_site.get(f"{T}:5") == "传 4"
    # 多来源不一致的 make_multi(flag)() 在测试中记为不可判定，不误报单一片段。
    assert ("multi", "x") in found
    multi_devs = {d["site"]: d["value"] for d in found[("multi", "x")]["test_deviations"]}
    assert multi_devs.get(f"{T}:6") == "不可判定的引用（call）"
    # 生产侧如果存在多来源不一致的 partial（经反向运算符 __ror__ 避免逃逸提前过滤），真进 _value 判定：
    # 1) x=1/x=2 多来源不一致 -> 不报 x，但正对照 keep=9 正常报出；
    # 2) x=1/x=1 多来源一致 -> 报 x 恒传 1；
    # 3) sorted(..., key=functions[0]) 合成无源码调用 -> 不报 x，正对照 keep=9 正常报出。
    from tools.dead_code_usage.model import CALL, CodeRoles
    from tools.dead_code_usage.reference_index import build_reference_index
    from tools.path_roles import ROLES, TEST, iter_role_files, role_of

    for case_name, ror_body, call_tail, expect_x, expect_sources, expect_syn in [
        (
            "diff_multi",
            "return partial(*functions, x=1) if flag else partial(*functions, x=2)",
            "return f()",
            False,
            2,
            False,
        ),
        (
            "same_multi",
            "return partial(*functions, x=1) if flag else partial(*functions, x=1)",
            "return f()",
            True,
            2,
            False,
        ),
        (
            "synthetic",
            "return sorted([2, 1], key=functions[0])",
            "return f",
            False,
            0,
            True,
        ),
    ]:
        case_root = tmp_path / f"prod_{case_name}"
        case_files = {
            _p("core", "__init__.py"): "",
            M: f"""
                from functools import partial

                flag = True

                class Configure:
                    def __ror__(self, *functions):
                        {ror_body}

                def caller():
                    def f(x=0, keep=9):
                        return x

                    f |= Configure()
                    {call_tail}

                caller()
            """,
        }
        res_case = _scan(case_root, case_files)
        rels = iter_role_files(str(case_root), ROLES, (".py",))
        idx_case = build_reference_index(str(case_root), {}, rels, CodeRoles(role_of, TEST))
        f_refs = idx_case.references[f"{M}::caller.<locals>.f"]
        assert len(f_refs) == 1 and f_refs[0].kind == CALL and f_refs[0].binding is not None
        assert f_refs[0].binding.decidable
        x_origin = dict(f_refs[0].binding.arguments)["x"]
        assert len(x_origin.sources) == expect_sources and x_origin.has_synthetic is expect_syn
        args_case = _arguments(res_case)
        assert ("caller.<locals>.f", "keep") in args_case, case_name
        if expect_x:
            assert args_case[("caller.<locals>.f", "x")]["value"] == "1"
        else:
            assert ("caller.<locals>.f", "x") not in args_case, case_name


def test_r4_constant_arguments_multiline_cn_fstring_var_origins_and_self_default(tmp_path):
    # A4-01：测试偏差位于中文多行隐式拼接 f-string 内时精准切出 "传 4" 不崩溃；
    # A3-03：跨模块 from core.a import rows; rows.append(1); rows = [] 与 del rows 均记 LOAD，0 误报 constant_empty；
    # A1-04：def m(self=None, k=1) 隐式接收者 self 绝不误报恒用默认 None。
    a_file = _p("core", "a.py")
    b_file = _p("core", "b.py")
    c_file = _p("core", "c.py")
    d_file = _p("core", "d.py")
    result = _scan(
        tmp_path,
        {
            _p("core", "__init__.py"): "",
            a_file: """
                rows = []

                def empty():
                    return not rows
            """,
            b_file: """
                from core.a import rows

                rows.append(1)
                rows = []
            """,
            c_file: """
                items = []

                def has_items():
                    return bool(items)
            """,
            d_file: """
                from core.c import items

                items.append(2)
                del items
            """,
            M: """
                def f(x=0):
                    return x

                f()

                class Holder:
                    def m(self=None, k=1):
                        return k

                Holder().m()
            """,
            T: """
                from core.m import f

                y = 1
                value = (f"开始{y}"
                         f"汉{f(4)}")
            """,
        },
    )
    assert result["totals"][scanner.CONSTANT_EMPTY] == 0, result["findings"]
    args = _arguments(result)
    assert ("f", "x") in args
    assert args[("f", "x")]["test_deviations"] == [{"site": f"{T}:5", "value": "传 4"}]
    assert ("Holder.m", "k") in args
    assert ("Holder.m", "self") not in args


def test_r5_lambda_ancestor_chain_nested_closure_var_origins_and_walrus_if_test(tmp_path):
    # A5-3.2 / A5-3.5 / A5-3.8 / B6-12：
    # 改用 not rows / not lam_rows / not flag_box 真触达恒空候选检查，正断言闭包 LOAD 与海象 STORE/LOAD，
    # 并对照“移除闭包消费时必报 constant_empty，放回归零”。
    from tools.dead_code_usage.model import LOAD, STORE, CodeRoles
    from tools.dead_code_usage.reference_index import build_reference_index
    from tools.path_roles import ROLES, TEST, iter_role_files, role_of

    a_file = _p("core", "a.py")
    b_file = _p("core", "b.py")
    files = {
        _p("core", "__init__.py"): "",
        a_file: """
            rows = []
            lam_rows = []

            def has_any():
                return (not rows) or (not lam_rows)
        """,
        b_file: """
            from core.a import lam_rows

            get_app = lambda: lam_rows.append

            def outer():
                from core.a import rows

                def add():
                    rows.append(1)

                add()
                return get_app()
        """,
        M: """
            if (flag_box := []):
                pass

            def read_box():
                return not flag_box
        """,
    }
    full_root = tmp_path / "full"
    result = _scan(full_root, files)
    assert _empties(result) == {}
    rels = iter_role_files(str(full_root), ROLES, (".py",))
    idx = build_reference_index(str(full_root), {}, rels, CodeRoles(role_of, TEST))
    rows_refs = idx.references[f"{a_file}::rows"]
    assert any(r.kind == LOAD and r.source_qual == f"{b_file}::outer.<locals>.add" for r in rows_refs)
    lam_refs = idx.references[f"{a_file}::lam_rows"]
    assert any(r.kind == LOAD and r.source_rel == b_file for r in lam_refs)
    box_refs = idx.references[f"{M}::flag_box"]
    assert any(r.kind == STORE for r in box_refs) and any(r.kind == LOAD for r in box_refs)

    # 反对照：移除闭包消费 add() 与 lambda 消费后，rows 与 lam_rows 立即报出 constant_empty
    no_use_files = dict(files)
    no_use_files[b_file] = """
        def outer():
            return None
    """
    no_use_res = _scan(tmp_path / "no_use", no_use_files)
    assert set(_empties(no_use_res).keys()) == {"rows", "lam_rows"}
