"""Host-only contracts for tools.scan_dead_code_islands; these tests do not enter the product gate.

规则测试都走公开入口（``build_reference_index`` / ``scan``），夹具是生产里真实出现的写法：
每条规则一个“该有证据”的正例和一个“不该有证据”的反例，锁住的是扫描器对合法代码的判定，不是给哪条防御续命。
"""

from __future__ import annotations

import ast
import importlib
import json
import sys
import textwrap
import types

import pytest

from tools import scan_dead_code_islands as scanner
from tools.dead_code_usage.binder import ArgSource, signature_of
from tools.dead_code_usage.call_bind import CallPack, PosItem, bind_call_pack
from tools.dead_code_usage.imports import ModuleInfo
from tools.dead_code_usage.model import (
    CALL,
    CALLBACK,
    DECORATOR,
    LOAD,
    PROTOCOL,
    REFERENCE,
    STORE,
    CodeRoles,
    FunctionRecord,
)
from tools.dead_code_usage.reference_index import build_reference_index
from tools.dead_code_usage.scip_usage import ScipUsageError, collect_scip_usage
from tools.dead_code_usage.source_ast import parse_source
from tools.dead_code_usage.values import (
    EMPTY,
    KEYMAP_EMPTY,
    SLOT_ABSENT,
    keymap_combine,
    keymap_from_unknown,
    make_keymap,
    slot_present,
)
from tools.path_roles import PRODUCTION, TEST, role_of


def _write(root, rel_path, text):
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def _p(*parts):
    # 夹具文件只在临时仓库里存在，拼出路径，不写成会被失效路径扫描器当成仓库路径的字面量。
    return "/".join(parts)


M = _p("core", "m.py")


def _index(root, files):
    for rel, text in files.items():
        _write(root, rel, text)
    return build_reference_index(str(root), {}, sorted(files), CodeRoles(role_of, TEST))


def _uses(index, name, rel=M):
    """目标的引用：(种类, 引用所在函数)。"""
    return sorted({(ref.kind, ref.source_qual) for ref in index.references.get(f"{rel}::{name}", ())})


def _mini_repo(root):
    _write(root, _p("core", "__init__.py"), "")
    _write(
        root,
        _p("core", "sample.py"),
        """
        def zz_wired_callee():
            return 1


        def zz_wired_caller():
            return zz_wired_callee()


        WIRED_RESULT = zz_wired_caller()


        def zz_never_used():
            return 2


        def zz_tool_used():
            return 3


        def zz_host_tested():
            return 4


        def zz_product_tested():
            return 5
    """,
    )
    _write(root, _p("tools", "__init__.py"), "")
    _write(
        root,
        _p("tools", "report.py"),
        """
        from core.sample import zz_tool_used

        print(zz_tool_used())
    """,
    )
    _write(root, _p("tools", "host_tests", "__init__.py"), "")
    _write(
        root,
        _p("tools", "host_tests", "test_sample.py"),
        """
        def test_host():
            from core.sample import zz_host_tested
            assert zz_host_tested() == 4


        def zz_host_helper_never_used():
            return 6
    """,
    )
    _write(
        root,
        _p("tests", "test_sample.py"),
        """
        from core.sample import zz_product_tested


        def test_product():
            assert zz_product_tested() == 5
    """,
    )


def test_scan_drops_test_role_nodes_and_splits_evidence_by_role(tmp_path):
    _mini_repo(tmp_path)
    result = scanner.scan(str(tmp_path))

    # 宿主测试里的调用边不再让被测函数退出候选；测试角色自己的函数不当候选；
    # 宿主工具的引用算在用，只有测试引用的归 test_only。
    assert result["entries"] == [
        {
            "path": "core/sample.py::zz_host_tested",
            "kind": "test_only",
            "count": 1,
            "test_refs": ["tools/host_tests/test_sample.py:3"],
        },
        {"path": "core/sample.py::zz_never_used", "kind": "suspect_dead", "count": 1},
        {
            "path": "core/sample.py::zz_product_tested",
            "kind": "test_only",
            "count": 1,
            "test_refs": ["tests/test_sample.py:5"],
        },
    ]
    assert result["kind_totals"] == {"suspect_dead": 1, "test_only": 2}
    assert result["live_count"] == 2


def test_cli_uses_shared_ratchet_and_precise_mode_never_touches_baseline(tmp_path, capsys):
    _mini_repo(tmp_path)
    root = ["--repo-root", str(tmp_path)]

    assert scanner.main(root + ["--fail-on-new"]) == 2
    assert "基线缺失" in capsys.readouterr().err

    assert scanner.main(root + ["--refresh"]) == 0
    baseline_path = tmp_path / ".codestable" / "checkup" / "dead_code_islands_baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert baseline["rule"] == "dead_code_islands"
    assert [(entry["path"], entry["kind"], entry["count"]) for entry in baseline["entries"]] == [
        ("core/sample.py::zz_host_tested", "test_only", 1),
        ("core/sample.py::zz_never_used", "suspect_dead", 1),
        ("core/sample.py::zz_product_tested", "test_only", 1),
    ]
    capsys.readouterr()

    assert scanner.main(root + ["--fail-on-new", "--quiet-when-clean"]) == 0
    assert capsys.readouterr().out == ""

    _write(tmp_path, _p("core", "extra.py"), "def zz_new_dead():\n    return 7\n")
    assert scanner.main(root + ["--fail-on-new"]) == 1
    assert "新增债务：core/extra.py::zz_new_dead kind=suspect_dead count=1" in capsys.readouterr().out
    assert scanner.main(root + ["--refresh"]) == 1
    assert "刷新被拒绝" in capsys.readouterr().err

    with pytest.raises(SystemExit):
        scanner.main(root + ["--mode", "precise", "--refresh"])
    assert "precise 模式只出报告" in capsys.readouterr().err


def test_precise_mode_checks_scip_before_running_callgraph(tmp_path, monkeypatch):
    _mini_repo(tmp_path)

    def callgraph_reached(_repo_root):
        raise scanner.CallgraphError("调用图已运行")

    monkeypatch.setattr(scanner, "_callgraph", callgraph_reached)
    # 临时目录不是干净的 git 工作区：前置检查先失败，调用图根本没跑。
    with pytest.raises(ScipUsageError) as caught:
        scanner.scan(str(tmp_path), mode="precise")
    assert caught.value.code == "dirty_worktree"
    # quick 模式不做 SCIP 前置检查，直接进调用图。
    with pytest.raises(scanner.CallgraphError):
        scanner.scan(str(tmp_path), mode="quick")


def test_test_files_get_their_own_scope_index(tmp_path):
    # DC-25 的形状：测试函数体内局部 import、闭包里构造、经列表元素取回再调用；调用图不索引测试文件。
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(
        tmp_path,
        _p("core", "cache.py"),
        """
        class Cache:
            @classmethod
            def build(cls):
                return cls()

            def stats(self):
                return {}

            def reset(self):
                return None
    """,
    )
    _write(
        tmp_path,
        _p("tests", "test_cache.py"),
        """
        def test_stats():
            from core.cache import Cache
            created = []

            def capture():
                cache = Cache.build()
                created.append(cache)
                return cache

            capture()
            assert created[-1].stats() == {}


        def test_untyped(fake):
            fake.reset()
    """,
    )
    result = scanner.scan(str(tmp_path))
    by_path = {entry["path"].split("::")[1]: entry for entry in result["entries"]}
    assert by_path["Cache.stats"] == {
        "path": _p("core", "cache.py") + "::Cache.stats",
        "kind": "test_only",
        "count": 1,
        "test_refs": [_p("tests", "test_cache.py") + ":11"],
    }
    assert by_path["Cache.build"]["kind"] == "test_only"
    # 接收者类型不明的同名调用不算证据。
    assert by_path["Cache.reset"]["kind"] == "suspect_dead"


def test_mro_dispatch_reaches_inherited_method_only(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        class Base:
            def run(self):
                return 1

        class Child(Base):
            pass

        class Other:
            def run(self):
                return 2

        def main():
            return Child().run()
    """
        },
    )
    assert _uses(index, "Base.run") == [(CALL, f"{M}::main")]
    assert _uses(index, "Other.run") == []


def test_super_and_explicit_base_call_reach_parent_but_plain_override_does_not(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        class Base:
            def run(self):
                return 1

            def stop(self):
                return 2

            def pause(self):
                return 3

        class Child(Base):
            def run(self):
                return super().run()

            def stop(self):
                return Base.stop(self)

            def pause(self):
                return 0

        def main():
            child = Child()
            return child.run(), child.stop(), child.pause()
    """
        },
    )
    assert _uses(index, "Base.run") == [(CALL, f"{M}::Child.run")]
    assert _uses(index, "Base.stop") == [(CALL, f"{M}::Child.stop")]
    assert _uses(index, "Base.pause") == []
    assert _uses(index, "Child.pause") == [(CALL, f"{M}::main")]


def test_assignment_overrides_type_set_and_branches_merge(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        class A:
            def go(self):
                return 1

            def stay(self):
                return 1

        class B:
            def go(self):
                return 2

            def stay(self):
                return 2

        def override():
            x = A()
            x = B()
            return x.go()

        def branches(flag):
            if flag:
                y = A()
            else:
                y = B()
            return y.stay()
    """
        },
    )
    assert _uses(index, "B.go") == [(CALL, f"{M}::override")]
    assert _uses(index, "A.go") == []
    assert _uses(index, "A.stay") == _uses(index, "B.stay") == [(CALL, f"{M}::branches")]


def test_tuple_unpacking_follows_position_annotation_and_return_branches(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        from typing import Tuple

        class A:
            def ping(self):
                return 1

            def pong(self):
                return 1

            def close(self):
                return 1

        class B:
            def ping(self):
                return 2

            def pong(self):
                return 2

            def close(self):
                return 2

        def annotated(source) -> Tuple[A, B]:
            return source()

        def branched(flag):
            if flag:
                return A(), B()
            return B(), A()

        def main(source, flag):
            _first, second = annotated(source)
            second.ping()
            annotated(source)[0].pong()
            left, _right = branched(flag)
            return left.close()
    """
        },
    )
    assert _uses(index, "B.ping") == _uses(index, "A.pong") == [(CALL, f"{M}::main")]
    assert _uses(index, "A.ping") == _uses(index, "B.pong") == []
    assert _uses(index, "A.close") == _uses(index, "B.close") == [(CALL, f"{M}::main")]


def test_attribute_receivers_follow_instance_and_dataclass_field_types(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        from dataclasses import dataclass

        class Repo:
            def load(self):
                return 1

        class Cache:
            def fetch(self):
                return 2

        class Spare:
            def load(self):
                return 3

        class Service:
            def __init__(self, repo: Repo):
                self.repo = repo

            def run(self):
                return self.repo.load()

        @dataclass
        class Holder:
            cache: Cache

        def main():
            Service(Repo()).run()
            return Holder(Cache()).cache.fetch()
    """
        },
    )
    assert _uses(index, "Repo.load") == [(CALL, f"{M}::Service.run")]
    assert _uses(index, "Cache.fetch") == [(CALL, f"{M}::main")]
    assert _uses(index, "Spare.load") == []


def test_module_level_instance_import_carries_its_type(tmp_path):
    store = _p("core", "store.py")
    index = _index(
        tmp_path,
        {
            store: """
            class Store:
                def get(self):
                    return 1

                def put(self):
                    return 2

            CACHE = Store()
        """,
            _p("core", "user.py"): """
            from core.store import CACHE

            def main():
                return CACHE.get()
        """,
        },
    )
    assert _uses(index, "Store.get", store) == [(CALL, _p("core", "user.py") + "::main")]
    assert _uses(index, "Store.put", store) == []


def test_protocol_parameter_only_reaches_types_that_flow_in(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        from typing import Protocol

        class Runner(Protocol):
            def go(self) -> int: ...

        class Real:
            def go(self):
                return 1

        class Lookalike:
            def go(self):
                return 2

        def drive(runner: Runner):
            return runner.go()

        def main():
            return drive(Real())
    """
        },
    )
    assert _uses(index, "Real.go") == [(CALL, f"{M}::drive")]
    # 结构上满足协议但没有流入的类不算被调用。
    assert _uses(index, "Lookalike.go") == []


def test_generated_init_runs_post_init_only_for_dataclasses(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        from dataclasses import dataclass

        @dataclass
        class Item:
            size: int

            def __post_init__(self):
                self.area = self.size * 2

        class Plain:
            def __init__(self, size):
                self.size = size

            def __post_init__(self):
                self.area = self.size * 2

        def main():
            return Item(1), Plain(2)
    """
        },
    )
    assert _uses(index, "Item.__post_init__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Plain.__post_init__") == []


def test_post_init_follows_the_decorated_class_at_decoration_time_for_construction_and_replace(tmp_path):
    # CPython 只在装饰那一刻检查 __post_init__：生成初始化的类当时 MRO 上有它，生成的 __init__ 才经 self 调用它。
    index = _index(
        tmp_path,
        {
            M: """
        from dataclasses import dataclass, replace

        class Checked:
            def __post_init__(self):
                self.checked = True

        @dataclass
        class Window(Checked):
            start: int

        class StrictWindow(Window):
            def __post_init__(self):
                self.strict = True

        @dataclass
        class Plain:
            size: int

        class Later(Plain):
            def __post_init__(self):
                self.area = self.size * 2

        class Renewed(Plain):
            def __post_init__(self):
                self.area = 0

        def main(renewed: Renewed):
            return Window(1), StrictWindow(2), Later(3), replace(renewed, size=4)
    """
        },
    )
    # 继承来的 __post_init__ 在装饰时可见；子类覆写后按实例派发到子类。
    assert _uses(index, "Checked.__post_init__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "StrictWindow.__post_init__") == [(PROTOCOL, f"{M}::main")]
    # Plain 装饰时没有 __post_init__：子类后加的不会被调用，构造与 replace 一样。
    assert _uses(index, "Later.__post_init__") == []
    assert _uses(index, "Renewed.__post_init__") == []


def test_operations_and_external_api_reach_protocol_members_of_typed_operands(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        import bisect

        class Rows:
            def __len__(self):
                return 0

            def __getitem__(self, index):
                return index

            def insert(self, index, value):
                return None

            def __add__(self, other):
                return self

            def __neg__(self):
                return self

        class Loose:
            def __len__(self):
                return 0

        def main(unknown):
            rows = Rows()
            bisect.insort(rows, 3)
            len(unknown)
            return rows + rows
    """
        },
    )
    for member in ("Rows.__len__", "Rows.__getitem__", "Rows.insert", "Rows.__add__"):
        assert _uses(index, member) == [(PROTOCOL, f"{M}::main")], member
    # 接收者类型不明的 len 不给任何同名成员记证据；没被运算用到的协议成员也没有证据。
    assert _uses(index, "Loose.__len__") == []
    assert _uses(index, "Rows.__neg__") == []


def test_iteration_apis_separate_getting_advancing_and_consuming_an_iterator(tmp_path):
    # iter(x) 只取迭代器；推进（next、for、sum/any 等消费型 API）才调用 __next__；
    # iter(callable, sentinel) 由库以零实参反复调用 callable（读子进程输出的 iter(stream.readline, "") 写法）。
    index = _index(
        tmp_path,
        {
            M: """
        class Cursor:
            def __next__(self):
                raise StopIteration

        class Probe:
            def __iter__(self):
                return Cursor()

        class Lines:
            def __iter__(self):
                return LineCursor()

        class LineCursor:
            def __next__(self):
                raise StopIteration

        class Totals:
            def __iter__(self):
                return TotalCursor()

        class TotalCursor:
            def __next__(self):
                raise StopIteration

        class Ticker:
            def __call__(self):
                return 1

            def __iter__(self):
                return iter(())

        class Reader:
            def readline(self):
                return ""

        def peek(probe: Probe):
            return iter(probe)

        def main(lines: Lines, totals: Totals, ticker: Ticker, reader: Reader):
            first = next(iter(lines))
            for chunk in iter(reader.readline, ""):
                print(chunk)
            return first, sum(totals), any(totals), list(iter(ticker, None))
    """
        },
    )
    assert _uses(index, "Probe.__iter__") == [(PROTOCOL, f"{M}::peek")]
    assert _uses(index, "Cursor.__next__") == []
    assert _uses(index, "LineCursor.__next__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "TotalCursor.__next__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Ticker.__call__") == [(CALL, f"{M}::main")]
    assert _uses(index, "Ticker.__iter__") == []
    assert _uses(index, "Reader.readline") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]


def test_reversed_uses_reversed_or_the_sequence_protocol_and_never_iterates_the_original(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        class History:
            def __iter__(self):
                return iter(())

            def __reversed__(self):
                return Rewind()

        class Rewind:
            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

        class Segments:
            def __len__(self):
                return 0

            def __getitem__(self, index):
                return index

            def __iter__(self):
                return iter(())

        def main(history: History, segments: Segments):
            for entry in reversed(history):
                print(entry)
            return list(reversed(segments))
    """
        },
    )
    for member in (
        "History.__reversed__",
        "Rewind.__iter__",
        "Rewind.__next__",
        "Segments.__len__",
        "Segments.__getitem__",
    ):
        assert _uses(index, member) == [(PROTOCOL, f"{M}::main")], member
    assert _uses(index, "History.__iter__") == []
    assert _uses(index, "Segments.__iter__") == []


def test_reflected_operators_need_unknown_or_different_left_operand(tmp_path):
    # 同类型运算 Python 不试反射；增量赋值先 __iadd__，同样不试反射；左值未知时右操作数的反射方法可能被调用。
    index = _index(
        tmp_path,
        {
            M: """
        class Vector:
            def __add__(self, other):
                return self

            def __radd__(self, other):
                return self

        class Tally:
            def __iadd__(self, other):
                return self

            def __radd__(self, other):
                return self

        class Amount:
            def __radd__(self, other):
                return self

        def main(vector: Vector, tally: Tally, amount: Amount, total):
            doubled = vector + vector
            tally += Tally()
            return doubled, tally, total + amount
    """
        },
    )
    assert _uses(index, "Vector.__add__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Tally.__iadd__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Amount.__radd__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Vector.__radd__") == []
    assert _uses(index, "Tally.__radd__") == []


def test_external_api_operands_are_bound_by_parameter_name(tmp_path):
    # Python 3.8 的 bisect.insort(a, x, ...) 接受关键字实参：操作数按形参名取，不按位置猜。
    index = _index(
        tmp_path,
        {
            M: """
        import bisect

        class Rows:
            def __len__(self):
                return 0

            def __getitem__(self, index):
                return index

            def insert(self, index, value):
                return None

        class Marker:
            def __len__(self):
                return 0

            def insert(self, index, value):
                return None

        def main(rows: Rows, plain):
            bisect.insort(x=3, a=rows)
            bisect.insort(plain, x=Marker())
    """
        },
    )
    for member in ("Rows.__len__", "Rows.__getitem__", "Rows.insert"):
        assert _uses(index, member) == [(PROTOCOL, f"{M}::main")], member
    assert _uses(index, "Marker.__len__") == _uses(index, "Marker.insert") == []


def test_starred_arguments_spread_elements_into_every_parameter_they_can_reach(tmp_path):
    # *x 展开成个数不定的位置实参：取值是 x 的元素；排在全部具名形参之后时进 *args，前面还有具名形参时它与其后的
    # 实参可能落在任一剩余形参上，排在它前面的实参落点不变（starts, ends = zip(*segs) 是 downtime 里的写法）。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import List, Tuple

        class Row:
            def __str__(self):
                return ""

            def draw(self):
                return None

        class Footer:
            def draw(self):
                return None

        class Start:
            def shift(self):
                return None

        class End:
            def close(self):
                return None

        class Head:
            def lead(self):
                return None

        class Middle:
            def lead(self):
                return None

            def finish(self):
                return None

        class Tail:
            def lead(self):
                return None

            def finish(self):
                return None

        def render(*parts):
            for part in parts:
                part.draw()

        def arrange(head, body, tail):
            head.lead()
            return tail.finish()

        def main(rows: List[Row], segments: List[Tuple[Start, End]], middles: List[Middle]):
            print(*rows)
            render(*rows, Footer())
            starts, ends = zip(*segments)
            for start in starts:
                start.shift()
            for end in ends:
                end.close()
            return arrange(Head(), *middles, Tail())
    """
        },
    )
    assert _uses(index, "Row.__str__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "Row.draw") == _uses(index, "Footer.draw") == [(CALL, f"{M}::render")]
    assert _uses(index, "Start.shift") == _uses(index, "End.close") == [(CALL, f"{M}::main")]
    assert _uses(index, "Middle.finish") == _uses(index, "Tail.finish") == [(CALL, f"{M}::arrange")]
    assert _uses(index, "Head.lead") == [(CALL, f"{M}::arrange")]
    assert _uses(index, "Middle.lead") == _uses(index, "Tail.lead") == []


def test_external_calls_return_every_value_python_may_hand_back(tmp_path):
    # getattr / next / min / max 取不到时原样返回 default；min / max 收到多个位置实参时返回其中之一。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import List

        class Item:
            pass

        class Missing:
            def label(self):
                return ""

        class Exhausted:
            def label(self):
                return ""

        class Lowest:
            def label(self):
                return ""

        class First:
            def rank(self):
                return 1

        class Second:
            def rank(self):
                return 2

        def main(items: List[Item], target: Item):
            getattr(target, "label", Missing()).label()
            next(iter(items), Exhausted()).label()
            min(items, default=Lowest()).label()
            return max(First(), Second()).rank()
    """
        },
    )
    for member in ("Missing.label", "Exhausted.label", "Lowest.label", "First.rank", "Second.rank"):
        assert _uses(index, member) == [(CALL, f"{M}::main")], member


def test_external_callbacks_follow_real_base_chain_and_exact_names(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        import io
        from html.parser import HTMLParser
        from http.server import HTTPServer
        from socketserver import BaseServer
        from typing import Dict

        import pytest

        class Table(Dict[str, str]):
            def __str__(self):
                return ""

        class Parser(HTMLParser):
            def handle_starttag(self, tag, attrs):
                return None

            def handle_banana(self):
                return None

        class Server(HTTPServer):
            def handle_error(self, request, client_address):
                return None

            def server_bind(self):
                return None

        class Loop(BaseServer):
            def server_bind(self):
                return None

            def service_actions(self):
                return None

        class NotAParser:
            def handle_starttag(self, tag, attrs):
                return None

        class Chunks(io.RawIOBase):
            def readable(self):
                return True

            def readinto(self, buffer):
                return 0

            def read_banana(self):
                return None

        class Plugin:
            def pytest_collection_modifyitems(self, items):
                return None

            def pytest_not_a_hook(self):
                return None

        def run():
            return pytest.main(["-q"], plugins=[Plugin()])
    """
        },
    )
    assert _uses(index, "Parser.handle_starttag") == [(CALLBACK, "<module>")]
    # HTTPServer -> TCPServer -> BaseServer：继承链从已安装的库读取。
    assert _uses(index, "Server.handle_error") == [(CALLBACK, "<module>")]
    # 绑定由 TCPServer.__init__ 调用：HTTPServer 的子类有，直接继承 BaseServer 的没有。
    assert _uses(index, "Server.server_bind") == _uses(index, "Loop.service_actions") == [(CALLBACK, "<module>")]
    assert _uses(index, "Loop.server_bind") == []
    # 原始字节流包进 BufferedReader 后，readable/readinto 由它回调。
    assert _uses(index, "Chunks.readable") == _uses(index, "Chunks.readinto") == [(CALLBACK, "<module>")]
    assert _uses(index, "Chunks.read_banana") == []
    assert _uses(index, "Plugin.pytest_collection_modifyitems") == [(PROTOCOL, f"{M}::run")]
    assert _uses(index, "Parser.handle_banana") == []
    # typing 的泛型别名作基类时按它代表的类（dict）读继承链，不是 BaseException，__str__ 不是回调。
    assert _uses(index, "Table.__str__") == []
    assert _uses(index, "NotAParser.handle_starttag") == []
    assert _uses(index, "Plugin.pytest_not_a_hook") == []


def test_wsgi_app_assigned_on_flask_instances_is_called_iterated_and_closed(tmp_path):
    # 三种真实接入：闭包、带 __call__ 的实例、工厂函数返回的实例；接收者经构造、注解或仓库子类得到 Flask 身份。
    index = _index(
        tmp_path,
        {
            M: """
        import types
        from typing import Any

        from flask import Flask

        class Body:
            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

            def close(self):
                return None

        class Transport:
            def __init__(self, application):
                self.application = application

            def __call__(self, environ, start_response):
                return self.application(environ, start_response)

        class Never:
            def __iter__(self):
                return iter(())

        class Holder:
            wsgi_app = None

        class App(Flask):
            pass

        def wrap(app):
            def wsgi(environ, start_response):
                return Body()
            app.wsgi_app = wsgi

        def install(app: Flask):
            app.wsgi_app = Transport(app.wsgi_app)

        def recovery_app():
            return Transport(None)

        def subclassed():
            App(__name__).wsgi_app = recovery_app()

        def stray(environ, start_response):
            return Never()

        def elsewhere(app: Flask, holder: Holder, loose: Any):
            app.json_handler = stray
            holder.wsgi_app = stray
            types.SimpleNamespace().wsgi_app = stray
            loose.wsgi_app = stray

        def main():
            app = Flask(__name__)
            wrap(app)
            install(app)
    """
        },
    )
    assert _uses(index, "wrap.<locals>.wsgi") == [(CALL, f"{M}::wrap"), (REFERENCE, f"{M}::wrap")]
    (binding,) = [ref.binding for ref in index.references[f"{M}::wrap.<locals>.wsgi"] if ref.kind == CALL]
    assert binding is not None and binding.decidable
    assert [name for name, _ in binding.arguments] == ["environ", "start_response"]
    for member in ("Body.__iter__", "Body.__next__", "Body.close"):
        assert _uses(index, member) == [(PROTOCOL, f"{M}::wrap")], member
    assert _uses(index, "Transport.__call__") == [(CALL, f"{M}::install"), (CALL, f"{M}::subclassed")]
    # 别的外部属性、仓库对象的同名属性、不是 Flask 的外部对象、类型未知（Any）的接收者都不调用存进去的值；
    # 没有接入的可迭代类仍无证据。
    assert _uses(index, "stray") == [(REFERENCE, f"{M}::elsewhere")]
    assert _uses(index, "Never.__iter__") == []


def test_external_class_instances_flow_through_fields_and_other_external_values_stay_unknown(tmp_path):
    # 外部类的实例（注解给出，或调用外部类得到，含模块级 __getattr__ 惰性给出的 ThreadPoolExecutor）存进字段后，
    # 字段照常解析、身份随值流动：经 self.app 接入 wsgi_app 同样被库调用（RequestFrame 把 app 存进字段的写法）。
    # 外部函数与途经类成员的名字（json.loads、datetime.now）返回值类型未知，存进字段后读取记为未解析；
    # 外部实例的成员一律不跟踪。
    index = _index(
        tmp_path,
        {
            M: """
        import json
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime

        from flask import Flask

        class Body:
            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

        def handler(environ, start_response):
            return Body()

        class Frame:
            def __init__(self, app: Flask, raw):
                self.app = app
                self.pool = ThreadPoolExecutor(max_workers=1)
                self.payload = json.loads(raw)
                self.started = datetime.now()

            def install(self):
                self.app.wsgi_app = handler

            def report(self):
                return self.pool, self.payload, self.started, self.pool.submit

        def main():
            Frame(Flask(__name__), "{}").install()
    """
        },
    )
    assert _uses(index, "handler") == [(CALL, f"{M}::Frame.install"), (REFERENCE, f"{M}::Frame.install")]
    assert _uses(index, "Body.__iter__") == [(PROTOCOL, f"{M}::Frame.install")]
    unresolved = index.unresolved_attributes
    assert "app" not in unresolved and "pool" not in unresolved
    for name in ("payload", "started", "submit"):
        assert [site.line for site in unresolved[name]], name


def test_nested_functions_resolve_through_lexical_scope(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        class Tool:
            def use(self):
                return 1

        def helper():
            return 0

        def outer():
            tool = Tool()

            def helper():
                return tool.use()

            return helper()
    """
        },
    )
    assert _uses(index, "outer.<locals>.helper") == [(CALL, f"{M}::outer")]
    assert _uses(index, "Tool.use") == [(CALL, f"{M}::outer.<locals>.helper")]
    assert _uses(index, "helper") == []


def test_decorators_count_only_when_they_take_the_function(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        import atexit

        def register(fn):
            fn()
            return fn

        @atexit.register
        def on_exit():
            return None

        @register
        def repo_decorated():
            return None

        class Holder:
            @staticmethod
            def quiet():
                return None
    """
        },
    )
    assert _uses(index, "on_exit") == [(DECORATOR, "<module>")]
    # 仓库装饰器按真实调用展开：在 register 里被调用一次，又作为返回值逃逸一次。
    assert _uses(index, "repo_decorated") == [(CALL, f"{M}::register"), (REFERENCE, f"{M}::register")]
    assert _uses(index, "Holder.quiet") == []


def _pack_from_ast_call(call: ast.Call) -> CallPack:
    pos = tuple(
        PosItem(slot_present(EMPTY, source=ArgSource("t.py", 0, arg)), starred=isinstance(arg, ast.Starred))
        for arg in call.args
    )
    kw_map = KEYMAP_EMPTY
    same_dup = False
    direct_kw = False
    for kw in call.keywords:
        if kw.arg is not None:
            kw_map, dup = keymap_combine(
                kw_map, make_keymap({kw.arg: slot_present(EMPTY, source=ArgSource("t.py", 0, kw.value))}, SLOT_ABSENT)
            )
            same_dup = same_dup or dup
        else:
            direct_kw = True
            kw_map, dup = keymap_combine(kw_map, keymap_from_unknown(EMPTY))
            same_dup = same_dup or dup
    return CallPack(
        pos,
        kw_map,
        exact_kw=not direct_kw,
        has_star_syntax=any(item.starred for item in pos),
        direct_kw_spread=direct_kw,
        same_layer_dup=same_dup,
    )


def test_binder_binds_receiver_keywords_and_defaults_and_rejects_unknowable_calls():
    function = ast.parse("def f(self, a, b=1, *, key, opt=2):\n    pass").body[0]
    assert isinstance(function, ast.FunctionDef)
    signature = signature_of(function.args, exact=True)

    def call(source, bound=True):
        node = ast.parse(source, mode="eval").body
        assert isinstance(node, ast.Call)
        return bind_call_pack(signature, _pack_from_ast_call(node), bound=bound).binding

    binding = call("obj.f(10, key=20)")
    assert binding.decidable and binding.receiver == "self"
    assert [name for name, _ in binding.arguments] == ["a", "key"]
    assert binding.defaulted == ("b", "opt")
    # 调用处 *args / **kwargs、缺必填关键字、重复赋值都不可判定。
    assert not call("obj.f(*values, key=1)").decidable
    assert not call("obj.f(1, **options)").decidable
    assert not call("obj.f(1)").decidable
    assert not call("obj.f(1, a=2, key=3)").decidable
    # 不经实例调用时 self 是普通位置形参。
    unbound = call("Cls.f(obj, 1, key=2)", bound=False)
    assert unbound.decidable and unbound.receiver is None
    assert [name for name, _ in unbound.arguments] == ["self", "a", "key"]
    # *values 之后的位置实参落点不定：每个可能落到的形参均保留全部候选来源，整个绑定不可判定。
    spread = call("obj.f(*values, 5, key=1)")
    assert not spread.decidable
    origins = dict(spread.arguments)
    assert sorted(type(src.expr).__name__ for src in origins["a"].sources) == ["Constant", "Starred"]
    assert sorted(type(src.expr).__name__ for src in origins["b"].sources) == ["Constant", "Starred"]
    assert [type(src.expr).__name__ for src in origins["key"].sources] == ["Constant"]


def test_reference_index_reports_bindings_escapes_unresolved_attributes_and_variable_context(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        LIMIT = 3

        def handler(value, *, scale=1):
            return value * scale

        def setup(item):
            global LIMIT
            callbacks = [handler]
            item.zz_mystery()
            LIMIT = 4
            return callbacks, handler(LIMIT)

        def untouched():
            return None
    """
        },
    )
    refs = {ref.kind: ref for ref in index.references[f"{M}::handler"]}
    assert set(refs) == {CALL, REFERENCE}
    binding = refs[CALL].binding
    assert binding is not None and binding.decidable and binding.defaulted == ("scale",)
    assert refs[REFERENCE].binding is None
    assert [(site.name, site.line) for site in index.unresolved_attributes["zz_mystery"]] == [("zz_mystery", 9)]
    variable = sorted((ref.kind, ref.line, type(ref.context[0]).__name__) for ref in index.references[f"{M}::LIMIT"])
    assert variable == [(LOAD, 11, "Call"), (STORE, 1, "Assign"), (STORE, 10, "Assign")]
    assert index.functions[f"{M}::handler"].signature.kwonly == ("scale",)
    # 没有引用的函数不出现在引用表里。
    assert f"{M}::untouched" not in index.references


def test_reference_index_keeps_every_binding_variant_of_one_call_site(tmp_path):
    # 同一调用点经实例与经类取到同一方法：实参对到的形参不同，两种绑定都留在索引里。
    index = _index(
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
    shapes = []
    for ref in index.references[f"{M}::C.f"]:
        assert ref.kind == CALL and ref.binding is not None
        shapes.append((ref.binding.receiver, tuple(name for name, _ in ref.binding.arguments)))
    assert len(shapes) == 2 and set(shapes) == {(None, ("self",)), ("self", ("x",))}


def _origins(index, name, rel=M):
    """目标的引用：(种类, 引用所在函数, 证据来源)。"""
    return sorted({(ref.kind, ref.source_qual, ref.origin) for ref in index.references.get(f"{rel}::{name}", ())})


T = _p("tests", "test_m.py")


def test_scan_follows_last_protocol_use_from_closure_to_test_to_dead(tmp_path):
    report = _p("core", "report.py")
    _write(
        tmp_path,
        M,
        """
        class Rows:
            def __len__(self):
                return 0
    """,
    )
    _write(
        tmp_path,
        report,
        """
        from core.m import Rows

        def make_counter():
            rows = Rows()
            def count():
                return len(rows)
            return count

        counter = make_counter()
    """,
    )
    _write(
        tmp_path,
        T,
        """
        from core.m import Rows

        def test_rows():
            assert len(Rows()) == 0
    """,
    )
    target = f"{M}::Rows.__len__"
    result = scanner.scan(str(tmp_path))
    assert result["live_count"] == result["candidate_count"] > 0
    (tmp_path / report).unlink()
    assert scanner.scan(str(tmp_path))["entries"] == [
        {"path": target, "kind": "test_only", "count": 1, "test_refs": [f"{T}:4"]},
    ]
    (tmp_path / T).unlink()
    assert scanner.scan(str(tmp_path))["entries"] == [
        {"path": target, "kind": "suspect_dead", "count": 1},
    ]


def test_types_only_tests_pass_in_give_test_evidence_even_inside_production_code(tmp_path):
    # 生产 helper 只拿到生产传入的 Rows；Pages 只有测试传进来，它经 helper 形成的协议引用是测试证据。
    files = {
        M: """
            class Rows:
                def __len__(self):
                    return 0

            class Pages:
                def __len__(self):
                    return 1

            def count(items):
                return len(items)

            def total():
                return count(Rows())

            TOTAL = total()
        """,
        T: """
            from core.m import Pages, count

            def test_count():
                assert count(Pages()) == 1
        """,
    }
    index = _index(tmp_path, files)
    assert _origins(index, "Rows.__len__") == [(PROTOCOL, f"{M}::count", PRODUCTION)]
    assert _origins(index, "Pages.__len__") == [(PROTOCOL, f"{M}::count", TEST)]
    assert _origins(index, "count") == [(CALL, f"{M}::total", PRODUCTION), (CALL, f"{T}::test_count", TEST)]
    # 扫描器只认生产证据：Pages.__len__ 只靠测试续命，列为 test_only，证据位置在生产 helper 里。
    assert scanner.scan(str(tmp_path))["entries"] == [
        {"path": f"{M}::Pages.__len__", "kind": "test_only", "count": 1, "test_refs": [f"{M}:10"]},
    ]


def test_default_factories_and_container_constructors_build_containers_production_fills(tmp_path):
    # dataclass 的 field(default_factory=list/dict) 每个实例一个新容器，与不带实参的 list()/dict() 一样之后可被改写；
    # 生产代码 append 进去的阶段经同一字段被消费（schedule_shared_optimizer 的 view.stages 写法）。
    index = _index(
        tmp_path,
        {
            M: """
        from dataclasses import dataclass, field
        from typing import Dict, List

        class Stage:
            def unavailable_reason(self):
                return None

        class WarmStage(Stage):
            def unavailable_reason(self):
                return "finished"

        class Charge:
            def seconds(self):
                return 0.0

        class Note:
            def text(self):
                return ""

        @dataclass
        class View:
            stages: List[Stage] = field(default_factory=list)
            charged: Dict[int, Charge] = field(default_factory=dict)

        def prepare(view: View):
            view.stages.append(WarmStage())
            view.charged[0] = Charge()

        def reasons(view: View):
            return [stage.unavailable_reason() for stage in view.stages], [c.seconds() for c in view.charged.values()]

        class Tag:
            def text(self):
                return ""

        def notes():
            found = list()
            found.append(Note())
            by_name = dict()
            by_name["first"] = Tag()
            return [note.text() for note in found], [tag.text() for tag in by_name.values()]
    """
        },
    )
    assert _uses(index, "WarmStage.unavailable_reason") == [(CALL, f"{M}::reasons")]
    assert _uses(index, "Charge.seconds") == [(CALL, f"{M}::reasons")]
    assert _uses(index, "Note.text") == _uses(index, "Tag.text") == [(CALL, f"{M}::notes")]


def test_consuming_apis_apply_their_element_operations(tmp_path):
    # any/all 对元素做真值测试，sum 从 0 起累加（先 __radd__，之后上一次的和 + 元素），min/max/sorted 两两比较
    # （给了 key 时比较 key 的返回值，元素本身不比），in 逐个元素与被测值做 ==。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import List

        class Flag:
            def __bool__(self):
                return True

        class Cost:
            def __radd__(self, other):
                return self

            def __add__(self, other):
                return self

        class Rank:
            def __lt__(self, other):
                return True

            def __gt__(self, other):
                return False

        class Task:
            def __lt__(self, other):
                return True

        class Member:
            def __eq__(self, other):
                return True

        def rank_of(task: Task) -> Rank:
            return Rank()

        def main(flags: List[Flag], costs: List[Cost], ranks: List[Rank], tasks: List[Task], members: List[Member], wanted):
            ready = any(flags) and all(flags)
            total = sum(costs)
            lowest = min(ranks)
            ordered = sorted(tasks, key=rank_of)
            return ready, total, lowest, ordered, wanted in members
    """
        },
    )
    for member in ("Flag.__bool__", "Cost.__radd__", "Cost.__add__", "Rank.__lt__", "Rank.__gt__", "Member.__eq__"):
        assert _uses(index, member) == [(PROTOCOL, f"{M}::main")], member
    assert _uses(index, "rank_of") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]
    assert _uses(index, "Task.__lt__") == []


def test_list_sort_compares_like_sorted(tmp_path):
    # list.sort 与 sorted 同一规则：新建列表与序列副本的元素两两用 < 比较；给了 key 时库以每个元素调用 key、
    # 比较 key 的返回值，元素本身不比。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import List

        class Slot:
            def __lt__(self, other):
                return True

        class Rank:
            def __lt__(self, other):
                return True

        class Job:
            def __lt__(self, other):
                return True

        def rank_of(job: Job) -> Rank:
            return Rank()

        def main(jobs: List[Job]):
            slots = []
            slots.append(Slot())
            slots.sort()
            queue = list(jobs)
            queue.sort(key=rank_of, reverse=True)
            return slots, queue
    """
        },
    )
    assert _uses(index, "Slot.__lt__") == _uses(index, "Rank.__lt__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "rank_of") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]
    assert _uses(index, "Job.__lt__") == []


def test_protocol_calls_pass_their_operands_into_parameters(tmp_path):
    # 解释器调用协议方法时把另一操作数、下标、被测值作实参交给它：方法体里对实参的调用由此得到证据。
    index = _index(
        tmp_path,
        {
            M: """
        class Result:
            def finish(self):
                return 1

        class Key:
            def result(self):
                return Result()

        class Table:
            def __getitem__(self, key):
                return key.result()

        class Right:
            def work(self):
                return 1

        class Left:
            def __add__(self, other):
                return other.work()

        class Item:
            def check(self):
                return True

        class Bag:
            def __contains__(self, item):
                return item.check()

        def main():
            return Table()[Key()].finish(), Left() + Right(), Item() in Bag()
    """
        },
    )
    assert _uses(index, "Key.result") == [(CALL, f"{M}::Table.__getitem__")]
    assert _uses(index, "Result.finish") == [(CALL, f"{M}::main")]
    assert _uses(index, "Right.work") == [(CALL, f"{M}::Left.__add__")]
    assert _uses(index, "Item.check") == [(CALL, f"{M}::Bag.__contains__")]


def test_operator_values_are_what_the_protocol_methods_return(tmp_path):
    # 一元运算、abs/round/copy.copy 与增量赋值的值是被调方法的返回值；__iadd__ 换了类型后旧类的方法不再被调用；
    # 内置列表原地 += 仍是同一个列表。
    index = _index(
        tmp_path,
        {
            M: """
        import copy

        class Result:
            def live(self):
                return 1

        class Operand:
            def __neg__(self):
                return Result()

            def __abs__(self):
                return Result()

            def __round__(self, ndigits=None):
                return Result()

            def __copy__(self):
                return Result()

        class Draft:
            def __iadd__(self, other):
                return Final()

            def finish(self):
                return "draft"

        class Final:
            def finish(self):
                return "final"

        class Entry:
            def run(self):
                return None

        def main():
            values = [(-Operand()).live(), abs(Operand()).live(), round(Operand(), 2).live(), copy.copy(Operand()).live()]
            document = Draft()
            document += "tail"
            entries = []
            entries += [Entry()]
            return values, document.finish(), [entry.run() for entry in entries]
    """
        },
    )
    assert _uses(index, "Result.live") == [(CALL, f"{M}::main")]
    assert _uses(index, "Final.finish") == [(CALL, f"{M}::main")]
    assert _uses(index, "Draft.finish") == []
    assert _uses(index, "Entry.run") == [(CALL, f"{M}::main")]


def test_in_place_set_operators_add_the_right_side_elements(tmp_path):
    # 新建集合的 |= 与 ^= 和列表 += 同一规则：原地把右边的元素加进去，集合仍是同一个；-= 只去掉元素。
    index = _index(
        tmp_path,
        {
            M: """
        class Plan:
            def publish(self):
                return 1

        class Flip:
            def apply(self):
                return 1

        class Gone:
            def cleanup(self):
                return 1

        def pending():
            return [Plan()]

        def main():
            seen = set()
            seen |= set(pending())
            toggled = set()
            toggled ^= {Flip()}
            kept = set()
            kept -= {Gone()}
            return [plan.publish() for plan in seen], [flip.apply() for flip in toggled], [gone.cleanup() for gone in kept]
    """
        },
    )
    assert _uses(index, "Plan.publish") == _uses(index, "Flip.apply") == [(CALL, f"{M}::main")]
    assert _uses(index, "Gone.cleanup") == []


def test_percent_formatting_calls_what_each_conversion_needs(tmp_path):
    # %r 只调 __repr__，%d/%f 走数值转换，映射形式按键经 __getitem__ 取值；格式串不是常量时各种转换都可能。
    index = _index(
        tmp_path,
        {
            M: """
        class Shown:
            def __str__(self):
                return "s"

            def __repr__(self):
                return "r"

        class Count:
            def __int__(self):
                return 1

            def __float__(self):
                return 1.0

            def __str__(self):
                return "1"

        class Shelf:
            def __getitem__(self, key):
                return Shown()

        class Loose:
            def __str__(self):
                return "s"

            def __repr__(self):
                return "r"

        def render(shown: Shown, count: Count, shelf: Shelf, loose: Loose, template):
            return "%r" % shown, "%d items, %.1f%%" % (count, count), "%(name)s" % shelf, template % loose
    """
        },
    )
    assert _uses(index, "Shown.__repr__") == [(PROTOCOL, f"{M}::render")]
    assert _uses(index, "Count.__int__") == _uses(index, "Count.__float__") == [(PROTOCOL, f"{M}::render")]
    assert _uses(index, "Count.__str__") == []
    assert _uses(index, "Shelf.__getitem__") == [(PROTOCOL, f"{M}::render")]
    # Shelf 交出的 Shown 按 %s 取 __str__。
    assert _uses(index, "Shown.__str__") == [(PROTOCOL, f"{M}::render")]
    assert _uses(index, "Loose.__str__") == _uses(index, "Loose.__repr__") == [(PROTOCOL, f"{M}::render")]


def _protocol_lines(index, name):
    """协议证据所在的行：一个夹具里每行一种写法，按行锁住每条路径各自给出了证据。"""
    return sorted({ref.line for ref in index.references.get(f"{M}::{name}", ()) if ref.kind == PROTOCOL})


def test_sets_and_dicts_hash_what_they_store_or_look_up(tmp_path):
    # 新建的集合与字典插入元素或键（字面量、add、下标写入、update、set(x)、推导式）以及按键查找（discard、in、get、
    # 下标读取与删除、字典注解值的下标）时，解释器对元素或键调用 __hash__；元组键逐个元素取哈希。列表的插入与 in 不取哈希。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import Dict, List

        class Key:
            def __init__(self, name):
                self.name = name

            def __hash__(self):
                return hash(self.name)

        class Listed:
            def __hash__(self):
                return 0

        def main(table: Dict[Key, int], collected: List[Key], wanted: Key):
            members = {Key("a")}
            members.add(Key("b"))
            members.discard(wanted)
            by_key = {}
            by_key[Key("d")] = 1
            by_key.update(zip(collected, range(3)))
            unique = set(collected)
            probed = wanted in members
            fetched = by_key.get(wanted)
            paired = by_key[(wanted, 1)]
            annotated = table[wanted]
            del by_key[wanted]
            positions = {key: 1 for key in collected}
            listed = [Listed()]
            return members, unique, probed, fetched, paired, annotated, positions, Listed() in listed
    """
        },
    )
    assert _protocol_lines(index, "Key.__hash__") == [15, 16, 17, 19, 20, 21, 22, 23, 24, 25, 26, 27]
    assert _uses(index, "Listed.__hash__") == []


def test_text_of_builtin_containers_takes_the_repr_of_every_element(tmp_path):
    # print、f-string、str、repr、% 格式化作用在内置容器上时，容器对每个元素取 repr（字典的键与值都取，嵌套容器
    # 逐层展开），不调元素的 __str__；直接格式化实例本身才走 __str__。
    index = _index(
        tmp_path,
        {
            M: """
        from typing import Dict, List

        class Step:
            def __str__(self):
                return "step"

            def __repr__(self):
                return "Step()"

        def render(steps: List[Step], by_name: Dict[str, Step], step: Step):
            print(steps)
            shown = f"{[step]}"
            text = str(by_name)
            nested = repr(((step,), {"k": [step]}))
            keyed = "%s" % ({step: 1},)
            return shown, text, nested, keyed, f"{step}"
    """
        },
    )
    assert _protocol_lines(index, "Step.__repr__") == [11, 12, 13, 14, 15]
    assert _protocol_lines(index, "Step.__str__") == [16]


def test_attributes_of_external_objects_are_values_not_new_symbols(tmp_path):
    # logging.root 是实例：它的属性不再拼成新的外部符号，反复向上取 parent 的字段因此收敛，访问记为未解析。
    index = _index(
        tmp_path,
        {
            M: """
        import logging

        class Chain:
            def __init__(self):
                self.logger = logging.root

            def climb(self):
                self.logger = self.logger.parent
                return self.logger
    """
        },
    )
    assert [(site.name, site.line) for site in index.unresolved_attributes["parent"]] == [("parent", 8)]


def test_attribute_chains_around_module_alias_cycles_converge(tmp_path):
    # os.path.os 就是 os：沿别名环反复取属性只在这两个真实模块的符号之间转，传播收敛，每次访问都已解析。
    # 读不到的模块（本机没装的库）是叶子，它的属性不再拼成新符号，访问记为未解析。
    index = _index(
        tmp_path,
        {
            M: """
        import os
        import zz_not_installed

        root = os
        missing = zz_not_installed

        def step():
            global root, missing
            root = root.path.os
            missing = missing.child

        step()
    """
        },
    )
    unresolved = index.unresolved_attributes
    assert "path" not in unresolved and "os" not in unresolved
    assert [site.line for site in unresolved["child"]] == [10]
    assert _uses(index, "step") == [(CALL, "<module>")]


def test_aliases_of_one_real_module_or_class_share_its_symbol(tmp_path):
    # 同一个真实模块或类只有一个外部符号：经变量别名到达、经别的模块转出（dataclasses 导入的 builtins 就是 builtins
    # 模块，typing.Text 就是 str），都按它自己的身份对上外部 API 表，协议成员照常得到证据。
    index = _index(
        tmp_path,
        {
            M: """
        import builtins
        import dataclasses
        from typing import Text

        class Rows:
            def __len__(self):
                return 0

        class Pages:
            def __len__(self):
                return 0

        class Label:
            def __str__(self):
                return "label"

        def size(rows: Rows, pages: Pages):
            native = builtins
            return native.len(rows) + dataclasses.builtins.len(pages)

        def render(label: Label):
            return Text(label)
    """
        },
    )
    assert _uses(index, "Rows.__len__") == [(PROTOCOL, f"{M}::size")]
    assert _uses(index, "Pages.__len__") == [(PROTOCOL, f"{M}::size")]
    assert _uses(index, "Label.__str__") == [(PROTOCOL, f"{M}::render")]


def test_imports_under_repository_packages_are_never_read_as_installed_libraries(tmp_path, monkeypatch):
    # 首段是仓库包的导入目标属于仓库：没有索引到的（被忽略的本机文件导入已删除的模块）不知道指向什么，
    # 也不会被当成已安装的库去导入执行。
    imported = []
    import_module = importlib.import_module

    def spy(name, package=None):
        imported.append(name)
        return import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", spy)
    index = _index(
        tmp_path,
        {
            _p("tools", "__init__.py"): "",
            M: """
            from core.gone import helper
            import tools.gone as gone_tools

            def main():
                helper()
                return gone_tools.run()
        """,
        },
    )
    assert not [name for name in imported if name.partition(".")[0] in ("core", "tools")]
    assert [site.line for site in index.unresolved_attributes["run"]] == [6]


@pytest.fixture
def library(tmp_path, monkeypatch):
    """仓库外的库：写进被扫描仓库（tmp_path/repo）以外的 site 目录并放上 sys.path；结束时移除它们登记的模块。"""
    registered = []

    def install(files, modules):
        for rel, text in files.items():
            _write(tmp_path / "site", rel, text)
        monkeypatch.syspath_prepend(str(tmp_path / "site"))
        registered.extend(modules)

    yield install
    for name in registered:
        sys.modules.pop(name, None)


def test_classes_of_dynamic_modules_without_spec_keep_their_identity(tmp_path, library):
    # 外部库新建 ModuleType 登记进 sys.modules（没有 __spec__），在里面定义类再导出：读回声明全名时直接用已加载的模块，
    # 类仍是命名空间，仓库子类经它的真实继承链得到库的回调。
    library(
        {
            "zz_generated_lib.py": """
        import sys
        from types import ModuleType

        generated = ModuleType("zz_generated_namespace")
        exec("from html.parser import HTMLParser\\nclass Public(HTMLParser):\\n    pass", generated.__dict__)
        sys.modules[generated.__name__] = generated
        Public = generated.Public
    """
        },
        ["zz_generated_lib", "zz_generated_namespace"],
    )
    index = _index(
        tmp_path / "repo",
        {
            M: """
        from zz_generated_lib import Public

        class Child(Public):
            def handle_data(self, data):
                return data
    """
        },
    )
    assert _uses(index, "Child.handle_data") == [(CALLBACK, "<module>")]


def test_repository_scripts_put_on_sys_path_are_never_imported(tmp_path, monkeypatch):
    # 测试把仓库里的脚本目录加进 sys.path 再导入（.codestable/tools 的写法）：模块来源在仓库里，不是已安装的库，
    # 扫描器不导入它，名字没有外部符号，访问记为未解析。
    repo = tmp_path / "repo"
    _write(repo, _p(".codestable", "tools", "zz_frontmatter.py"), 'raise RuntimeError("仓库脚本被扫描器执行")\n')
    monkeypatch.syspath_prepend(str(repo / ".codestable" / "tools"))
    index = _index(
        repo,
        {
            T: """
        import zz_frontmatter as frontmatter

        def test_parse():
            assert frontmatter.parse("x")
    """
        },
    )
    assert [site.line for site in index.unresolved_attributes["parse"]] == [4]


def test_declared_names_inside_the_repository_are_never_imported(tmp_path, monkeypatch, library):
    # 外部库的类可以把声明模块写成仓库里的模块（namedtuple 的 module=）：读回声明全名要先判归属，
    # 仓库模块不导入，类按读到它的名字作叶子。
    library(
        {
            "zz_widgets.py": """
        from collections import namedtuple

        Widget = namedtuple("Widget", "value", module="zz_bridge")
    """
        },
        ["zz_widgets"],
    )
    repo = tmp_path / "repo"
    monkeypatch.syspath_prepend(str(repo))
    index = _index(
        repo,
        {
            "zz_bridge.py": 'raise RuntimeError("仓库模块被扫描器执行")\n',
            M: """
            from zz_widgets import Widget

            def build():
                return Widget(1).value
        """,
        },
    )
    assert [site.line for site in index.unresolved_attributes["value"]] == [4]


def test_long_dotted_imports_stop_at_the_first_leaf(tmp_path):
    # 合法的长点分导入（首段就读不到）逐段解析，遇到叶子即结束，不随段数加深调用栈。
    dotted = ".".join(["zz_missing"] * 1100)
    index = _index(tmp_path, {M: f"if False:\n    import {dotted} as deep\n\ndef main():\n    return deep.run()\n"})
    assert [site.line for site in index.unresolved_attributes["run"]] == [5]


def test_mutual_recursion_scc_verdict_is_atomic_across_dead_test_only_and_live(tmp_path):
    # 奇偶互递归构成确定边 2 元 SCC：
    # 1) 无任何环外入口时整环均为 suspect_dead；
    # 2) 仅测试调用入口 even 时整环均为 test_only（odd 继承环外测试引用位置）；
    # 3) 模块顶层调用入口 even 时整环均为 live（不误杀 odd）。
    core_file = _p("core", "parity.py")
    test_file = _p("tests", "test_parity.py")
    base_code = """
        def even(n):
            return True if n == 0 else odd(n - 1)


        def odd(n):
            return False if n == 0 else even(n - 1)
    """
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(tmp_path, core_file, base_code)

    dead = scanner.scan(str(tmp_path))
    assert dead["entries"] == [
        {"path": f"{core_file}::even", "kind": "suspect_dead", "count": 1},
        {"path": f"{core_file}::odd", "kind": "suspect_dead", "count": 1},
    ]

    _write(
        tmp_path,
        test_file,
        """
        from core.parity import even


        def test_even():
            assert even(2) is True
    """,
    )
    test_only = scanner.scan(str(tmp_path))
    assert test_only["entries"] == [
        {"path": f"{core_file}::even", "kind": "test_only", "count": 1, "test_refs": [f"{test_file}:5"]},
        {"path": f"{core_file}::odd", "kind": "test_only", "count": 1, "test_refs": [f"{test_file}:5"]},
    ]

    _write(tmp_path, core_file, base_code + "\n        READY = even(4)\n")
    live = scanner.scan(str(tmp_path))
    assert live["entries"] == []
    assert live["live_count"] == 2


def test_ambiguous_edges_do_not_form_false_scc(tmp_path):
    # 不同类的同名模糊属性边不能把互不相干的方法拼成多成员确定边 SCC。
    a_file = _p("core", "a.py")
    b_file = _p("core", "b.py")
    a_ping = f"{a_file}::A.ping"
    b_pong = f"{b_file}::B.pong"
    functions = {
        a_ping: {"rel": a_file, "line": 2, "end": 4, "cls": "A", "name": "ping"},
        b_pong: {"rel": b_file, "line": 2, "end": 4, "cls": "B", "name": "pong"},
    }
    edges = [
        {"from": a_ping, "to": b_pong, "kind": "attr", "ambiguous": True},
        {"from": b_pong, "to": a_ping, "kind": "attr", "ambiguous": True},
    ]
    # 两条均为环外模糊入边，不会形成 2 元 SCC（两者各自为单点 SCC 且均有外部模糊入边，因此都不进确定边孤岛候选）。
    assert scanner._candidate_groups(functions, edges) == []


def _utf16_range(source: str, line_no: int, needle: str, occurrence: int = 0):
    """根据真实源码文本计算 SCIP 0-based [line, start_utf16_col, end_utf16_col]。"""
    line_text = source.splitlines()[line_no - 1]
    start = -1
    for _ in range(occurrence + 1):
        start = line_text.index(needle, start + 1)
    start_u16 = len(line_text[:start].encode("utf-16-le")) // 2
    end_u16 = len(line_text[: start + len(needle)].encode("utf-16-le")) // 2
    return [line_no - 1, start_u16, end_u16]


def test_scip_usage_resolves_2d_utf16_body_spans_and_filters_imports_and_intra_scc_refs(tmp_path, monkeypatch):
    # SCIP 证据用真实源码二维 UTF-16 区间归属到起点最晚的包围函数体（顶层记 <module>）：
    # 1) 同行多 lambda、嵌套 lambda、默认参数与自身装饰器严格按二维区间划分；
    # 2) 中文/emoji 前缀把 AST UTF-8 字节列准确换算成 SCIP UTF-16 列，lambda_label 保持 UTF-8 列号；
    # 3) 合法双模块下 ImportFrom 整语句过滤，同行后续调用保留；
    # 4) A-09：类方法定义只精确匹配 ``#method().`` 后缀，不匹配 ``#method().(self)/(x)`` 形参子符号；
    # 5) 环内互引不能把死环判活，环外顶层引用则整环判活。
    core_file = _p("core", "cycle.py")
    entry_file = _p("core", "entry.py")
    _write(tmp_path, _p("core", "__init__.py"), "")
    cycle_source = textwrap.dedent(
        """
        def register(fn):
            return fn

        def even(n):
            def inner():
                return odd(n - 1)
            return True if n == 0 else inner()

        def odd(n):
            return False if n == 0 else even(n - 1)

        @register
        def decorated(x=even(1)):
            return odd(x)

        class Factory:
            def build(self, x):
                return x + 1

        消息 = "😀"; pair = (lambda a=even(0): odd(a), lambda b: (lambda c: even(c))(b))
        """
    ).lstrip("\n")
    entry_source = "from core.cycle import even; _ = even(2)\n"
    _write(tmp_path, core_file, cycle_source)
    _write(tmp_path, entry_file, entry_source)

    # 双模块夹具真实可导入执行，消除定义前自导入 ImportError。
    old_sys_path = list(sys.path)
    old_mods = {k: sys.modules.pop(k) for k in ("core", "core.cycle", "core.entry") if k in sys.modules}
    sys.path.insert(0, str(tmp_path))
    try:
        entry_mod = importlib.import_module("core.entry")
        assert entry_mod._ is True
    finally:
        sys.path[:] = old_sys_path
        for k in ("core", "core.cycle", "core.entry"):
            sys.modules.pop(k, None)
        sys.modules.update(old_mods)

    # 定位真实 AST 中每个 lambda 的 UTF-8 col_offset，确认 lambda_label 口径一致。
    parsed = ast.parse(cycle_source)
    lambdas = sorted(
        (node for node in ast.walk(parsed) if isinstance(node, ast.Lambda)),
        key=lambda node: (node.lineno, node.col_offset),
    )
    assert len(lambdas) == 3
    lam1, lam2, lam3 = lambdas
    lam1_qual = f"{core_file}::<lambda>@{lam1.lineno}:{lam1.col_offset}"
    lam3_qual = (
        f"{core_file}::<lambda>@{lam2.lineno}:{lam2.col_offset}.<locals>.<lambda>@{lam3.lineno}:{lam3.col_offset}"
    )

    records = {
        f"{core_file}::even": FunctionRecord(f"{core_file}::even", core_file, 4, 7, None, "even"),
        f"{core_file}::even.<locals>.inner": FunctionRecord(
            f"{core_file}::even.<locals>.inner", core_file, 5, 6, None, "inner"
        ),
        f"{core_file}::odd": FunctionRecord(f"{core_file}::odd", core_file, 9, 10, None, "odd"),
        f"{core_file}::register": FunctionRecord(f"{core_file}::register", core_file, 1, 2, None, "register"),
        f"{core_file}::decorated": FunctionRecord(f"{core_file}::decorated", core_file, 13, 14, None, "decorated"),
        f"{core_file}::Factory.build": FunctionRecord(
            f"{core_file}::Factory.build", core_file, 17, 18, "Factory", "build"
        ),
    }
    even_sym = "scip-python python aps deadbeef core/cycle/even()."
    odd_sym = "scip-python python aps deadbeef core/cycle/odd()."
    reg_sym = "scip-python python aps deadbeef core/cycle/register()."
    build_sym = "scip-python python aps deadbeef core/cycle/Factory#build()."
    build_self_sym = "scip-python python aps deadbeef core/cycle/Factory#build().(self)"
    build_x_sym = "scip-python python aps deadbeef core/cycle/Factory#build().(x)"
    docs = [
        {
            "relative_path": entry_file,
            "occurrences": [
                # 第 1 行 import 内的 even 被过滤，同行的 even(2) 保留且归 <module>
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(entry_source, 1, "even", 0)},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(entry_source, 1, "even", 1)},
            ],
        },
        {
            "relative_path": core_file,
            "occurrences": [
                {"symbol": reg_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 1, "register")},
                {"symbol": even_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 4, "even")},
                {"symbol": odd_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 9, "odd")},
                # A-09：方法定义同行含 self / x 形参定义符号，引用 x 时绝不得误匹配为 Factory.build 的调用证据
                {"symbol": build_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 17, "build")},
                {"symbol": build_self_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 17, "self")},
                {"symbol": build_x_sym, "symbol_roles": 1, "range": _utf16_range(cycle_source, 17, "x")},
                {"symbol": build_x_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 18, "x")},
                # 第 6 行位于最内层 even.<locals>.inner
                {"symbol": odd_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 6, "odd")},
                # 第 10 行位于 odd 内部，指向 even（环内互引）
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 10, "even")},
                # 第 12 行装饰器与第 13 行默认参数均归外层 <module>，第 14 行函数体归 decorated
                {"symbol": reg_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 12, "register")},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 13, "even")},
                {"symbol": odd_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 14, "odd")},
                # 第 20 行（含中文+emoji 前缀）：默认参数 even(0) 归 <module>；odd(a) 归 lam1；嵌套 lambda 的 even(c) 归 lam3
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 20, "even", 0)},
                {"symbol": odd_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 20, "odd")},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(cycle_source, 20, "even", 1)},
            ],
        },
    ]
    ev = collect_scip_usage(str(tmp_path), docs, records, CodeRoles(role_of, TEST))
    assert [(item.source_rel, item.line, item.source_qual) for item in ev[f"{core_file}::register"]] == [
        (core_file, 12, "<module>")
    ]
    assert [(item.source_rel, item.line, item.source_qual) for item in ev[f"{core_file}::odd"]] == [
        (core_file, 6, f"{core_file}::even.<locals>.inner"),
        (core_file, 14, f"{core_file}::decorated"),
        (core_file, 20, lam1_qual),
    ]
    assert [(item.source_rel, item.line, item.source_qual) for item in ev[f"{core_file}::even"]] == [
        (entry_file, 1, "<module>"),
        (core_file, 10, f"{core_file}::odd"),
        (core_file, 13, "<module>"),
        (core_file, 20, "<module>"),
        (core_file, 20, lam3_qual),
    ]
    # A-09：Factory#build().(x) 形参引用不得误计为 Factory.build 的 SCIP 证据。
    assert f"{core_file}::Factory.build" not in ev

    # 精确模式端到端：纯净 2 元环仅保留环内 SCIP 引用时仍为 suspect_dead；加入真实顶层调用后整环为 live。
    (tmp_path / entry_file).unlink()
    cycle_only = textwrap.dedent(
        """
        def even(n):
            return True if n == 0 else odd(n - 1)


        def odd(n):
            return False if n == 0 else even(n - 1)
        """
    ).lstrip("\n")
    _write(tmp_path, core_file, cycle_only)
    intra_only_docs = [
        {
            "relative_path": core_file,
            "occurrences": [
                {"symbol": even_sym, "symbol_roles": 1, "range": _utf16_range(cycle_only, 1, "even")},
                {"symbol": odd_sym, "symbol_roles": 1, "range": _utf16_range(cycle_only, 5, "odd")},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(cycle_only, 6, "even")},
            ],
        }
    ]
    monkeypatch.setattr(scanner, "load_precise_index", lambda _root, index_path=None: intra_only_docs)
    still_dead = scanner.scan(str(tmp_path), mode="precise")
    assert [entry["path"] for entry in still_dead["entries"]] == [f"{core_file}::even", f"{core_file}::odd"]

    # 顶层真实存在对外引用（不直接被 AST 静态解析，如经外部动态入口），SCIP 引用位置与源码完全一致。
    with_trigger = cycle_only + "\nTRIGGER = even(4)\n"
    _write(tmp_path, core_file, with_trigger)
    ext_docs = [
        {
            "relative_path": core_file,
            "occurrences": [
                {"symbol": even_sym, "symbol_roles": 1, "range": _utf16_range(with_trigger, 1, "even")},
                {"symbol": odd_sym, "symbol_roles": 1, "range": _utf16_range(with_trigger, 5, "odd")},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(with_trigger, 6, "even")},
                {"symbol": even_sym, "symbol_roles": 0, "range": _utf16_range(with_trigger, 8, "even")},
            ],
        }
    ]
    monkeypatch.setattr(scanner, "load_precise_index", lambda _root, index_path=None: ext_docs)
    rescued = scanner.scan(str(tmp_path), mode="precise")
    assert rescued["entries"] == []
    assert rescued["live_count"] == 2


def test_ast_node_visitor_and_wsgi_request_handler_callbacks_only_allow_real_methods(tmp_path):
    index = _index(
        tmp_path,
        {
            M: """
        import ast
        from werkzeug.serving import WSGIRequestHandler

        class RealVisitor(ast.NodeVisitor):
            def visit_Call(self, node):
                return node

            def generic_visit(self, node):
                return node

            def visit_Bogus(self, node):
                return node

        class RealTransformer(ast.NodeTransformer):
            def visit_Assign(self, node):
                return node

        class PlainVisitor:
            def visit_Call(self, node):
                return node

        class CustomHandler(WSGIRequestHandler):
            def run_wsgi(self):
                return super().run_wsgi()

            def run_banana(self):
                return None

        class PlainHandler:
            def run_wsgi(self):
                return None
    """
        },
    )
    assert _uses(index, "RealVisitor.visit_Call") == [(CALLBACK, "<module>")]
    assert _uses(index, "RealVisitor.generic_visit") == [(CALLBACK, "<module>")]
    assert _uses(index, "RealTransformer.visit_Assign") == [(CALLBACK, "<module>")]
    assert _uses(index, "RealVisitor.visit_Bogus") == []
    assert _uses(index, "PlainVisitor.visit_Call") == []
    assert _uses(index, "CustomHandler.run_wsgi") == [(CALLBACK, "<module>")]
    assert _uses(index, "CustomHandler.run_banana") == []
    assert _uses(index, "PlainHandler.run_wsgi") == []


def test_wsgi_server_call_slots_cover_direct_calls_and_three_subclass_init_states(tmp_path):
    # 直接调用 BaseWSGIServer/ThreadedWSGIServer/make_server，以及仓库子类的三种 __init__ 形态：
    # 1) 无自定义 __init__（继承基类构造）→ 调用 app；
    # 2) 自定义 __init__ 且调 super().__init__ → 调用 app；
    # 3) 自定义 __init__ 不调 super().__init__ → 不调用 app。
    index = _index(
        tmp_path,
        {
            M: """
        from werkzeug.serving import BaseWSGIServer, ThreadedWSGIServer, make_server

        class Resp:
            def __iter__(self):
                return self

            def __next__(self):
                raise StopIteration

            def close(self):
                return None

        class Transport:
            def __call__(self, environ, start_response):
                return Resp()

        class InheritedServer(ThreadedWSGIServer):
            pass

        class SuperInitServer(BaseWSGIServer):
            def __init__(self, host, port, app):
                super().__init__(host, port, app)

        class NoSuperServer(BaseWSGIServer):
            def __init__(self, host, port, app):
                self._ignored = app

        def direct_app(environ, start_response):
            return Resp()

        def kw_app(environ, start_response):
            return Resp()

        def inherited_app(environ, start_response):
            return Resp()

        def super_app(environ, start_response):
            return Resp()

        def swallowed_app(environ, start_response):
            return Resp()

        def main():
            make_server("127.0.0.1", 0, direct_app)
            BaseWSGIServer("127.0.0.1", 0, app=kw_app)
            ThreadedWSGIServer("127.0.0.1", 0, Transport())
            InheritedServer("127.0.0.1", 0, inherited_app)
            SuperInitServer("127.0.0.1", 0, super_app)
            NoSuperServer("127.0.0.1", 0, swallowed_app)
    """
        },
    )
    assert _uses(index, "direct_app") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]
    assert _uses(index, "kw_app") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]
    assert _uses(index, "Transport.__call__") == [(CALL, f"{M}::main")]
    assert _uses(index, "inherited_app") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]
    assert _uses(index, "super_app") == [
        (CALL, f"{M}::SuperInitServer.__init__"),
        (REFERENCE, f"{M}::SuperInitServer.__init__"),
        (REFERENCE, f"{M}::main"),
    ]
    # 未调用 super().__init__ 的子类不触发外部槽位调用，仅有传参与赋值逃逸引用。
    assert _uses(index, "swallowed_app") == [
        (REFERENCE, f"{M}::NoSuperServer.__init__"),
        (REFERENCE, f"{M}::main"),
    ]
    for member in ("Resp.__iter__", "Resp.__next__", "Resp.close"):
        assert (PROTOCOL, f"{M}::main") in _uses(index, member), member


def test_functools_partial_flattens_overrides_keywords_preserves_undecidable_and_converges(tmp_path):
    source = textwrap.dedent(
        """
        from functools import partial
        from typing import List

        class First:
            def use_first(self):
                return 1

        class Second:
            def use_second(self):
                return 2

        class OldOpt:
            def apply(self):
                return 3

        class NewOpt:
            def apply(self):
                return 4

        class SpreadItem:
            def use_spread(self):
                return 5

        def target(a, b, *, opt):
            return a.use_first() + b.use_second() + opt.apply()

        def spread_target(head, tail):
            return head.use_first() + tail.use_spread()

        def varkw_target(a, b, **extra):
            return a.use_first() + b.use_second() + len(extra)

        def looped_target(*items):
            return sum(item.use_first() for item in items)

        def accumulate(fn, n):
            if n <= 0:
                return fn
            return accumulate(partial(fn, First()), n - 1)

        def main(extras: List[SpreadItem], raw_kwargs):
            nested = partial(partial(target, First(), opt=OldOpt()), Second())
            r1 = nested(opt=NewOpt())

            spread_fn = partial(spread_target, First(), *extras)
            r2 = spread_fn()

            varkw_fn = partial(varkw_target, First(), **raw_kwargs)
            r3 = varkw_fn(Second())

            repeated = accumulate(partial(looped_target, First()), 12)
            r4 = repeated()
            return r1, r2, r3, r4
        """
    ).lstrip("\n")
    # 夹具源码本身必须可真实运行，无 AttributeError / TypeError。
    ns = {}
    exec(compile(source, "<partial_fixture>", "exec"), ns)
    assert ns["main"]([ns["SpreadItem"]()], {"flag": True}) == (7, 6, 4, 13)

    index = _index(tmp_path, {M: source})
    assert _uses(index, "First.use_first") == [
        (CALL, f"{M}::looped_target"),
        (CALL, f"{M}::spread_target"),
        (CALL, f"{M}::target"),
        (CALL, f"{M}::varkw_target"),
    ]
    assert _uses(index, "Second.use_second") == [(CALL, f"{M}::target"), (CALL, f"{M}::varkw_target")]
    # 调用处显式关键字 opt=NewOpt() 覆盖预绑定 opt=OldOpt()，不污染 OldOpt 且保持可判定。
    assert _uses(index, "NewOpt.apply") == [(CALL, f"{M}::target")]
    assert _uses(index, "OldOpt.apply") == []
    (target_call,) = [ref for ref in index.references[f"{M}::target"] if ref.kind == CALL]
    assert target_call.binding is not None and target_call.binding.decidable is True

    # *extras 展开保留不可判定语义并传播元素类型。
    assert _uses(index, "SpreadItem.use_spread") == [(CALL, f"{M}::spread_target")]
    (spread_call,) = [ref for ref in index.references[f"{M}::spread_target"] if ref.kind == CALL]
    assert spread_call.binding is not None and spread_call.binding.decidable is False

    # **raw_kwargs 展开保留不可判定语义。
    (varkw_call,) = [ref for ref in index.references[f"{M}::varkw_target"] if ref.kind == CALL]
    assert varkw_call.binding is not None and varkw_call.binding.decidable is False

    # 递归叠加 partial 经 MAX_PARTIAL_ARGS 折叠收敛，同时产出超限折叠后的不可判定绑定。
    looped_calls = [ref for ref in index.references[f"{M}::looped_target"] if ref.kind == CALL]
    assert looped_calls and any(ref.binding is not None and ref.binding.decidable is False for ref in looped_calls)


def test_binder_posonly_params_and_bound_receiver_keyword_rules(tmp_path):
    # A1：PEP 570 位置专用形参的关键字资格与接收者重复赋值检查（直测生产唯一绑定器 bind_call_pack）。
    posonly_fn = ast.parse("def f(func, /, **kw):\n    return func, kw").body[0]
    assert isinstance(posonly_fn, ast.FunctionDef)
    posonly_sig = signature_of(posonly_fn.args, exact=True)
    call_node = ast.parse("f(1, func=2)", mode="eval").body
    assert isinstance(call_node, ast.Call)
    b1 = bind_call_pack(posonly_sig, _pack_from_ast_call(call_node), bound=False).binding
    assert b1.decidable is True
    assert [name for name, _ in b1.arguments] == ["func"]
    assert [name for name, _ in b1.var_keyword] == ["func"]

    # 普通接收者 self 不是位置专用，obj.f(self=2) 属重复赋值不可判定。
    method_fn = ast.parse("def f(self, a=1, **kw):\n    return self, a, kw").body[0]
    assert isinstance(method_fn, ast.FunctionDef)
    method_sig = signature_of(method_fn.args, exact=True)
    bad_self = ast.parse("obj.f(self=2)", mode="eval").body
    assert isinstance(bad_self, ast.Call)
    b2 = bind_call_pack(method_sig, _pack_from_ast_call(bad_self), bound=True).binding
    assert b2.decidable is False

    # 位置专用接收者 self / 允许 self=... 合法落入 **kw 且保持可判定。
    posonly_method = ast.parse("def f(self, /, a=1, **kw):\n    return self, a, kw").body[0]
    assert isinstance(posonly_method, ast.FunctionDef)
    posonly_method_sig = signature_of(posonly_method.args, exact=True)
    b3 = bind_call_pack(posonly_method_sig, _pack_from_ast_call(bad_self), bound=True).binding
    assert b3.decidable is True
    assert b3.receiver == "self"
    assert [name for name, _ in b3.var_keyword] == ["self"]

    # partial(target, func=Val())()：functools.partial 首参 func 是位置专用，func= 合法进入关键字转发。
    source = textwrap.dedent(
        """
        from functools import partial

        class Val:
            def run(self):
                return 7

        def target(func):
            return func.run()

        def main():
            return partial(target, func=Val())()
        """
    ).lstrip("\n")
    ns = {}
    exec(compile(source, "<a1_partial_func>", "exec"), ns)
    assert ns["main"]() == 7
    index = _index(tmp_path, {M: source})
    assert _uses(index, "Val.run") == [(CALL, f"{M}::target")]


def test_partial_preserves_const_str_and_cast_types_and_dict_unpack_boundaries(tmp_path):
    # A2 / A-06 / B-01：partial 保留常量字符串与定义点作用域 cast 类型（每种 cast 形态独立目标类防假绿）；
    # **mapping 区分同层重复与跨层精确覆盖、未知展开与外部槽位，且显式断言 2 处 use_app CALL 绑定非空。
    defs_file = _p("core", "defs.py")
    defs_source = textwrap.dedent(
        """
        from functools import partial
        from typing import Optional, cast

        class PosHandler:
            def handle(self):
                return 11

        class OptHandler:
            def handle(self):
                return 12

        class StrHandler:
            def handle(self):
                return 13

        class KwHandler:
            def handle(self):
                return 14

        class UnpackOptHandler:
            def handle(self):
                return 15

        class UnpackStrHandler:
            def handle(self):
                return 16

        class DictKwHandler:
            def handle(self):
                return 17

        cast_by_pos = partial(cast, PosHandler)
        cast_by_opt = partial(cast, Optional[OptHandler])
        cast_by_str = partial(cast, "StrHandler")
        cast_by_kw = partial(cast, typ=KwHandler)
        cast_by_unpack_opt = partial(cast, **{"typ": Optional[UnpackOptHandler]})
        cast_by_unpack_str = partial(cast, **{"typ": "UnpackStrHandler"})
        cast_by_dict_kw = partial(cast, **dict(typ=Optional[DictKwHandler]))
        """
    ).lstrip("\n")
    main_source = textwrap.dedent(
        """
        from functools import partial
        from typing import Dict
        from werkzeug.serving import make_server
        from core.defs import (
            cast_by_dict_kw,
            cast_by_kw,
            cast_by_opt,
            cast_by_pos,
            cast_by_str,
            cast_by_unpack_opt,
            cast_by_unpack_str,
        )

        class Worker:
            def run(self):
                return 1

        class Box:
            def __init__(self):
                self.item = None

        class Val:
            def ping(self):
                return 2

        class DirectA:
            def act(self):
                return 10

        class DirectB:
            def act(self):
                return 20

        class NestedA:
            def act(self):
                return 11

        class NestedB:
            def act(self):
                return 21

        class ClearedOld:
            def act(self):
                return 40

        class DupA:
            def act(self):
                return 50

        class DupB:
            def act(self):
                return 60

        class SameA:
            def act(self):
                return 70

        class SameB:
            def act(self):
                return 80

        class UnknownOld:
            def act(self):
                return 90

        class UnknownDyn:
            def act(self):
                return 100

        class FinalB:
            def act(self):
                return 110

        class WsgiApp:
            def __call__(self, environ, start_response):
                return [b"ok"]

        def use_app_direct(app):
            return app.act()

        def use_app_nested(app):
            return app.act()

        def use_cleared(app):
            return None if app is None else app.act()

        def use_dup(app):
            return app.act()

        def use_same(app):
            return app.act()

        def use_unknown(app):
            return app.act()

        def use_final(app):
            return app.act()

        def run_valid(raws, dyn_map: Dict[str, UnknownDyn]):
            r_get = partial(getattr, Worker(), "run")()()
            box = Box()
            partial(setattr, box, "item")(Val())
            r_set = box.item.ping()

            r_casts = (
                cast_by_pos(raws[0]).handle(),
                cast_by_opt(raws[1]).handle(),
                cast_by_str(raws[2]).handle(),
                cast_by_kw(val=raws[3]).handle(),
                cast_by_unpack_opt(val=raws[4]).handle(),
                cast_by_unpack_str(val=raws[5]).handle(),
                cast_by_dict_kw(val=raws[6]).handle(),
            )

            # 跨 partial 层必有键精确覆盖（拆开独立目标类防 B-01 假绿）
            r_override1 = partial(use_app_direct, app=DirectA())(**{"app": DirectB()})
            r_override2 = partial(partial(use_app_nested, app=NestedA()), **{"app": NestedB()})()
            # 值为 None/EMPTY 时必有键同样覆盖旧值
            r_cleared = partial(use_cleared, app=ClearedOld())(**{"app": None})
            # 字典字面量内重复键按从左到右后值覆盖
            r_dup = use_dup(**{"app": DupA(), "app": DupB()})
            # 未知动态展开保留旧值与动态值并集，且不可判定
            r_unk = partial(use_unknown, app=UnknownOld())(**dyn_map)
            # 更晚层显式 app=FinalB() 彻底覆盖早层旧值与早层未知展开
            r_final = partial(partial(use_final, app=UnknownOld()), **dyn_map)(app=FinalB())
            return r_get, r_set, r_casts, r_override1, r_override2, r_cleared, r_dup, r_unk, r_final

        def trigger_wsgi_and_same_layer():
            make_server("127.0.0.1", 0, **{"app": WsgiApp()})
            # 同层重复属于 Python TypeError：不可判定但保守并集不丢引用
            use_same(app=SameA(), **{"app": SameB()})
        """
    ).lstrip("\n")

    # 真实执行正例，验证零运行期异常。
    defs_ns = {}
    exec(compile(defs_source, "<a2_defs>", "exec"), defs_ns)
    fake_pkg = types.ModuleType("core")
    fake_defs = types.ModuleType("core.defs")
    fake_defs.__dict__.update(defs_ns)
    old_core, old_defs = sys.modules.get("core"), sys.modules.get("core.defs")
    sys.modules["core"] = fake_pkg
    sys.modules["core.defs"] = fake_defs
    try:
        main_ns = {}
        exec(compile(main_source, "<a2_main>", "exec"), main_ns)
        raws = [
            defs_ns["PosHandler"](),
            defs_ns["OptHandler"](),
            defs_ns["StrHandler"](),
            defs_ns["KwHandler"](),
            defs_ns["UnpackOptHandler"](),
            defs_ns["UnpackStrHandler"](),
            defs_ns["DictKwHandler"](),
        ]
        res = main_ns["run_valid"](raws, {})
        assert res == (1, 2, (11, 12, 13, 14, 15, 16, 17), 20, 21, None, 60, 90, 110)
    finally:
        if old_core is None:
            sys.modules.pop("core", None)
        else:
            sys.modules["core"] = old_core
        if old_defs is None:
            sys.modules.pop("core.defs", None)
        else:
            sys.modules["core.defs"] = old_defs

    index = _index(tmp_path, {_p("core", "__init__.py"): "", defs_file: defs_source, M: main_source})
    assert _uses(index, "Worker.run") == [(CALL, f"{M}::run_valid"), (REFERENCE, f"{M}::run_valid")]
    assert _uses(index, "Val.ping") == [(CALL, f"{M}::run_valid")]
    for cls_name in (
        "PosHandler",
        "OptHandler",
        "StrHandler",
        "KwHandler",
        "UnpackOptHandler",
        "UnpackStrHandler",
        "DictKwHandler",
    ):
        assert _uses(index, f"{cls_name}.handle", defs_file) == [(CALL, f"{M}::run_valid")], cls_name
    # 跨层必有键覆盖（独立目标类）：只留 DirectB/NestedB，不留 DirectA/NestedA，且绑定均可判定。
    assert _uses(index, "DirectB.act") == [(CALL, f"{M}::use_app_direct")]
    assert _uses(index, "DirectA.act") == []
    assert _uses(index, "NestedB.act") == [(CALL, f"{M}::use_app_nested")]
    assert _uses(index, "NestedA.act") == []
    for fn_name in ("use_app_direct", "use_app_nested"):
        (ref,) = [r for r in index.references[f"{M}::{fn_name}"] if r.kind == CALL]
        assert ref.binding is not None
        assert ref.binding.decidable is True
        assert [name for name, _expr in ref.binding.arguments] == ["app"]
    # **{"app": None} 同样清除 ClearedOld。
    assert _uses(index, "ClearedOld.act") == []
    # 字典字面量重复键：只留 DupB，不留 DupA。
    assert _uses(index, "DupB.act") == [(CALL, f"{M}::use_dup")]
    assert _uses(index, "DupA.act") == []
    # 同层重复：decidable=False 且保守并集保留 SameA 与 SameB。
    assert _uses(index, "SameA.act") == [(CALL, f"{M}::use_same")]
    assert _uses(index, "SameB.act") == [(CALL, f"{M}::use_same")]
    (same_call,) = [ref for ref in index.references[f"{M}::use_same"] if ref.kind == CALL]
    assert same_call.binding is not None and same_call.binding.decidable is False
    # 晚层未知展开保留早层 UnknownOld 与动态 UnknownDyn，且不可判定。
    assert _uses(index, "UnknownOld.act") == [(CALL, f"{M}::use_unknown")]
    assert _uses(index, "UnknownDyn.act") == [(CALL, f"{M}::use_unknown")]
    (unk_call,) = [ref for ref in index.references[f"{M}::use_unknown"] if ref.kind == CALL]
    assert unk_call.binding is not None and unk_call.binding.decidable is False
    # 更晚层显式 app=FinalB() 覆盖早层 UnknownOld 与早层 UnknownDyn，仍因早层未知展开保持不可判定。
    assert _uses(index, "FinalB.act") == [(CALL, f"{M}::use_final")]
    (final_call,) = [ref for ref in index.references[f"{M}::use_final"] if ref.kind == CALL]
    assert final_call.binding is not None and final_call.binding.decidable is False
    # 外部 API 槽位支持 **mapping 解包。
    assert _uses(index, "WsgiApp.__call__") == [(CALL, f"{M}::trigger_wsgi_and_same_layer")]


def test_hybrid_c3_mro_callback_second_hop_explicit_external_init_and_http_handlers(tmp_path):
    # A3：混合 C3 MRO、类定义期回调第二跳连通、显式外部 .__init__ 与标准库请求处理器回调表。
    source = textwrap.dedent(
        """
        import ast
        from http.server import BaseHTTPRequestHandler
        from socketserver import BaseRequestHandler
        from werkzeug.serving import BaseWSGIServer, ThreadedWSGIServer, WSGIRequestHandler

        class CallsMixin:
            def visit_Call(self, node):
                return self.record_call(node)

        class Visitor(CallsMixin, ast.NodeVisitor):
            def record_call(self, node):
                return node

        class HandlerMixin:
            def run_wsgi(self):
                return self.real_run()

            def do_GET(self):
                return self.real_get()

        class InterceptedHandler(WSGIRequestHandler, HandlerMixin):
            def real_run(self):
                return "intercepted"

            def real_get(self):
                return "penetrated"

        class FrontMixin:
            def run_wsgi(self):
                return self.front_real()

        class FrontHandler(FrontMixin, WSGIRequestHandler):
            def front_real(self):
                return "front"

        class InitMixin:
            def __init__(self, *args, **kwargs):
                self.server_mixin_only()

        class ExternalFirstServer(BaseWSGIServer, InitMixin):
            def server_mixin_only(self):
                return 0

        class ExplicitBaseInitServer(BaseWSGIServer):
            def __init__(self, host, port, app):
                BaseWSGIServer.__init__(self, host, port, app)

        class ExplicitThreadedInitServer(ThreadedWSGIServer):
            def __init__(self, host, port, app):
                ThreadedWSGIServer.__init__(self, host, port, app=app)

        class RawSocketHandler(BaseRequestHandler):
            def setup(self):
                return self.on_setup()

            def handle(self):
                return None

            def finish(self):
                return None

            def on_setup(self):
                return 1

        class StdHttpHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                return self.on_post()

            def on_post(self):
                return 2

        def app_external_first(environ, start_response):
            return [b"1"]

        def app_explicit_base(environ, start_response):
            return [b"2"]

        def app_explicit_threaded(environ, start_response):
            return [b"3"]

        def main():
            ExternalFirstServer("127.0.0.1", 0, app_external_first)
            ExplicitBaseInitServer("127.0.0.1", 0, app_explicit_base)
            ExplicitThreadedInitServer("127.0.0.1", 0, app_explicit_threaded)
        """
    ).lstrip("\n")
    index = _index(tmp_path, {M: source})

    # Mixin + ast.NodeVisitor：回调命中 CallsMixin.visit_Call，并打通 self.record_call() 第二跳。
    assert _uses(index, "CallsMixin.visit_Call") == [(CALLBACK, "<module>")]
    assert _uses(index, "Visitor.record_call") == [(CALL, f"{M}::CallsMixin.visit_Call")]

    # WSGIRequestHandler 在前时截断 run_wsgi（Mixin.run_wsgi 不触发、real_run 不可达），但穿透未定义的 do_GET 并打通 real_get。
    assert _uses(index, "HandlerMixin.run_wsgi") == []
    assert _uses(index, "InterceptedHandler.real_run") == []
    assert _uses(index, "HandlerMixin.do_GET") == [(CALLBACK, "<module>")]
    assert _uses(index, "InterceptedHandler.real_get") == [(CALL, f"{M}::HandlerMixin.do_GET")]

    # Mixin 在前时命中 FrontMixin.run_wsgi 并打通 self.front_real() 第二跳。
    assert _uses(index, "FrontMixin.run_wsgi") == [(CALLBACK, "<module>")]
    assert _uses(index, "FrontHandler.front_real") == [(CALL, f"{M}::FrontMixin.run_wsgi")]

    # Server(BaseWSGIServer, InitMixin) 命中外部 BaseWSGIServer.__init__ 槽位，而非后置 InitMixin.__init__。
    assert _uses(index, "InitMixin.__init__") == []
    assert _uses(index, "ExternalFirstServer.server_mixin_only") == []
    assert _uses(index, "app_external_first") == [(CALL, f"{M}::main"), (REFERENCE, f"{M}::main")]

    # 显式 BaseWSGIServer.__init__(self, ...) / ThreadedWSGIServer.__init__(self, ...) 触发 WSGI_APPLICATION 槽位。
    assert (CALL, f"{M}::ExplicitBaseInitServer.__init__") in _uses(index, "app_explicit_base")
    assert (CALL, f"{M}::ExplicitThreadedInitServer.__init__") in _uses(index, "app_explicit_threaded")

    # 标准库 BaseRequestHandler / BaseHTTPRequestHandler 回调与第二跳。
    for member in (
        "RawSocketHandler.setup",
        "RawSocketHandler.handle",
        "RawSocketHandler.finish",
        "StdHttpHandler.do_POST",
    ):
        assert _uses(index, member) == [(CALLBACK, "<module>")], member
    assert _uses(index, "RawSocketHandler.on_setup") == [(CALL, f"{M}::RawSocketHandler.setup")]
    assert _uses(index, "StdHttpHandler.on_post") == [(CALL, f"{M}::StdHttpHandler.do_POST")]


def test_callgraph_lexical_shadowing_blocks_false_edges_and_keeps_closures_and_first_iter(tmp_path):
    # A4：调用图按真实 Python LEGB 词法作用域解析，形参/局部变量/推导式变量遮蔽模块函数与导入，
    # 推导式首 iter 归外层，嵌套 def 与闭包及 global 正确连边。
    other_file = _p("core", "other.py")
    main_file = _p("core", "shadow.py")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(
        tmp_path,
        other_file,
        """
        def imported_dead():
            return 1

        def mod_attr_dead():
            return 2
        """,
    )
    _write(
        tmp_path,
        main_file,
        """
        import core.other as other
        from core.other import imported_dead

        def param_dead():
            return 1

        def local_dead():
            return 2

        def comp_dead():
            return 3

        def comp_live():
            return [1, 2]

        def nested_shadow_dead():
            return 4

        def outer_param_dead():
            return 5

        def global_live():
            return 6

        def run_all(param_dead, outer_param_dead, other, items, fn):
            a = param_dead()
            local_dead = fn
            b = local_dead()
            imported_dead = fn
            c = imported_dead()
            d = [comp_dead() for comp_dead in items]
            e = [comp_live for comp_live in comp_live()]
            f = other.mod_attr_dead()

            def nested_shadow_dead():
                return 40

            def inner_closure():
                g1 = nested_shadow_dead()
                g2 = outer_param_dead()
                return g1, g2

            global_live = 1

            def inner_global():
                global global_live
                return global_live()

            return a, b, c, d, e, f, inner_closure(), inner_global()

        READY = run_all(lambda: 0, lambda: 0, type("O", (), {"mod_attr_dead": lambda self: 0})(), [lambda: 0], lambda: 0)
        """,
    )
    result = scanner.scan(str(tmp_path))
    dead_paths = {entry["path"] for entry in result["entries"] if entry["kind"] == "suspect_dead"}
    # 所有被词法遮蔽的模块函数与导入目标均不得误连实边，仍准确报出为 suspect_dead。
    for expected_dead in (
        f"{other_file}::imported_dead",
        f"{other_file}::mod_attr_dead",
        f"{main_file}::param_dead",
        f"{main_file}::local_dead",
        f"{main_file}::comp_dead",
        f"{main_file}::nested_shadow_dead",
        f"{main_file}::outer_param_dead",
    ):
        assert expected_dead in dead_paths, (expected_dead, dead_paths)
    # 推导式首 iter、嵌套 def 闭包目标与 global 声明目标均正常判活。
    for expected_live in (
        f"{main_file}::comp_live",
        f"{main_file}::global_live",
        f"{main_file}::run_all.<locals>.nested_shadow_dead",
        f"{main_file}::run_all.<locals>.inner_closure",
        f"{main_file}::run_all.<locals>.inner_global",
    ):
        assert expected_live not in dead_paths, (expected_live, dead_paths)

    # B-02：直接对 _callgraph 提取的确定边集合做精确断言，锁死无假确定边。
    _funcs, edges = scanner._callgraph(str(tmp_path))
    confident = {(e["from"], e["to"], e["kind"]) for e in edges if not e["ambiguous"]}
    run_all_q = f"{main_file}::run_all"
    inner_closure_q = f"{main_file}::run_all.<locals>.inner_closure"
    inner_global_q = f"{main_file}::run_all.<locals>.inner_global"
    nested_q = f"{main_file}::run_all.<locals>.nested_shadow_dead"
    assert (run_all_q, f"{main_file}::comp_live", "local") in confident
    assert (run_all_q, inner_closure_q, "local") in confident
    assert (run_all_q, inner_global_q, "local") in confident
    assert (inner_closure_q, nested_q, "local") in confident
    assert (inner_global_q, f"{main_file}::global_live", "local") in confident
    for forbidden_target in (
        f"{other_file}::imported_dead",
        f"{other_file}::mod_attr_dead",
        f"{main_file}::param_dead",
        f"{main_file}::local_dead",
        f"{main_file}::comp_dead",
        f"{main_file}::nested_shadow_dead",
        f"{main_file}::outer_param_dead",
    ):
        assert all(dst != forbidden_target for _src, dst, _kind in confident), forbidden_target


def test_generic_protocol_mro_linearizes_and_real_c3_conflict_still_raises(tmp_path):
    # A-01：Generic[T], Protocol（含跨模块仓内 Protocol 子类）与 Python 3.8 真实 __mro__ 一致；
    # 真实继承顺序冲突仍抛 ValueError。
    proto_file = _p("core", "z_proto.py")
    proto_source = textwrap.dedent(
        """
        from typing import Generic, Protocol, TypeVar

        U = TypeVar("U")

        class LocalProto(Protocol):
            def pong(self) -> int:
                return 2

        class LocalGeneric(Generic[U]):
            def echo(self, v: U) -> U:
                return v
        """
    ).lstrip("\n")
    source = textwrap.dedent(
        """
        from typing import Generic, Protocol, TypeVar
        from core.z_proto import LocalGeneric, LocalProto

        T = TypeVar("T")

        class Handler(Generic[T], Protocol):
            def handle(self, x: T) -> T:
                ...

        class SubHandler(Generic[T], LocalProto, Protocol):
            def ping(self) -> int:
                return 1

        class SubGeneric(Generic[T], LocalGeneric[T]):
            pass

        class Impl(SubHandler[int], SubGeneric[int]):
            pass

        def main():
            obj = Impl()
            return obj.ping() + obj.pong() + obj.echo(4)
        """
    ).lstrip("\n")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(tmp_path, proto_file, proto_source)
    _write(tmp_path, M, source)
    old_sys_path = list(sys.path)
    old_mods = {k: sys.modules.pop(k) for k in ("core", "core.z_proto", "core.m") if k in sys.modules}
    sys.path.insert(0, str(tmp_path))
    try:
        mod = importlib.import_module("core.m")
        assert mod.main() == 7
        assert mod.Handler.__mro__ == (mod.Handler, mod.Protocol, mod.Generic, object)
    finally:
        sys.path[:] = old_sys_path
        for k in ("core", "core.z_proto", "core.m"):
            sys.modules.pop(k, None)
        sys.modules.update(old_mods)
    index = _index(tmp_path, {_p("core", "__init__.py"): "", proto_file: proto_source, M: source})
    assert _uses(index, "SubHandler.ping") == [(CALL, f"{M}::main")]
    assert _uses(index, "LocalProto.pong", proto_file) == [(CALL, f"{M}::main")]
    assert _uses(index, "LocalGeneric.echo", proto_file) == [(CALL, f"{M}::main")]

    bad_root = tmp_path / "bad_c3"
    with pytest.raises(ValueError, match="无法线性化"):
        _index(
            bad_root,
            {
                M: """
            class Base:
                pass

            class Sub(Base):
                pass

            class Conflict(Base, Sub):
                pass
        """
            },
        )


def test_class_attr_shadows_inherited_callback_and_local_base_external_init_hits_wsgi_slot(tmp_path):
    # A-02：
    # 1) 类体直接赋值非方法类属性（visit_Call = ast.NodeVisitor.generic_visit）沿混合 MRO 遮蔽继承的 Mixin.visit_Call；
    # 2) LocalBase(BaseWSGIServer) 子类调用 LocalBase.__init__(self, host, port, app) 解析到外部 BaseWSGIServer.__init__ 槽位。
    source = textwrap.dedent(
        """
        import ast
        from werkzeug.serving import BaseWSGIServer, ThreadedWSGIServer

        class CallsMixin:
            def visit_Call(self, node):
                return self.mixin_target(node)

        class ShadowedVisitor(CallsMixin, ast.NodeVisitor):
            visit_Call = ast.NodeVisitor.generic_visit

            def mixin_target(self, node):
                return node

        class UnshadowedVisitor(CallsMixin, ast.NodeVisitor):
            def mixin_target(self, node):
                return node

        class LocalBase(BaseWSGIServer):
            pass

        class LocalThreadedBase(ThreadedWSGIServer):
            pass

        class SubBaseServer(LocalBase):
            def __init__(self, app):
                LocalBase.__init__(self, "127.0.0.1", 0, app)

        class SubThreadedServer(LocalThreadedBase):
            def __init__(self, app):
                LocalThreadedBase.__init__(self, "127.0.0.1", 0, app=app)

        def wsgi_from_base(environ, start_response):
            return [b"ok"]

        def wsgi_from_threaded(environ, start_response):
            return [b"ok"]

        def main():
            SubBaseServer(wsgi_from_base)
            SubThreadedServer(wsgi_from_threaded)
        """
    ).lstrip("\n")
    index = _index(tmp_path, {M: source})
    # ShadowedVisitor 用类属性遮蔽 visit_Call，不触发 Mixin.visit_Call，但 UnshadowedVisitor 仍触发。
    assert _uses(index, "CallsMixin.visit_Call") == [(CALLBACK, "<module>")]
    assert _uses(index, "ShadowedVisitor.mixin_target") == []
    assert _uses(index, "UnshadowedVisitor.mixin_target") == [(CALL, f"{M}::CallsMixin.visit_Call")]
    # LocalBase.__init__ 与 LocalThreadedBase.__init__ 均解析为外部 BaseWSGIServer.__init__ 槽位并调用 app。
    assert (CALL, f"{M}::SubBaseServer.__init__") in _uses(index, "wsgi_from_base")
    assert (CALL, f"{M}::SubThreadedServer.__init__") in _uses(index, "wsgi_from_threaded")


def test_star_args_and_optional_keys_do_not_block_varkw_and_bottom_and_ordered_dict_modeling(tmp_path):
    # A-03：*args / 可选键不屏蔽 **kwargs 或早层预绑定；
    # A-04：Bottom (⊥) 保护防止 partial(use, app=A())(**opts()) 抢跑泄出 A，同时 **{} 正常保留 A；
    # A-05：{**defaults, "app": B()} 与 dict(defaults, app=B()) 覆盖此前未知桶，且 dict(**kwargs) 不误触发 Job.__iter__。
    source = textwrap.dedent(
        """
        from functools import partial
        from typing import Dict
        from werkzeug.serving import make_server

        class RelayApp:
            def run(self):
                return 1

        class RelayWsgi:
            def __call__(self, environ, start_response):
                return [b"ok"]

        class OptA:
            def act(self):
                return 10

        class OptB:
            def act(self):
                return 20

        class EarlyA1:
            def act(self):
                return 31

        class LateB1:
            def act(self):
                return 41

        class EarlyA2:
            def act(self):
                return 32

        class LateB2:
            def act(self):
                return 42

        class EarlyA3:
            def act(self):
                return 33

        class LateB3:
            def act(self):
                return 43

        class KeepA:
            def act(self):
                return 50

        class KeepEmptyFnA:
            def act(self):
                return 55

        class ShadowedA:
            def act(self):
                return 60

            def extra(self):
                return 61

        class OverrideB:
            def act(self):
                return 70

        class PostMutC:
            def act(self):
                return 75

        class DictCallB:
            def act(self):
                return 80

        class DictDefaultsA:
            def act(self):
                return 85

            def extra(self):
                return 86

        class DictCallB2:
            def act(self):
                return 90

        class Job:
            def __iter__(self):
                yield 1

        def target(app):
            return app.run()

        def relay(*args, **kwargs):
            return target(*args, **kwargs)

        def relay_wsgi(*args, **kwargs):
            return make_server(*args, **kwargs)

        def use_opt(app):
            return app.act()

        def use_late1(app):
            return app.act()

        def use_late2(app):
            return app.act()

        def use_late3(app):
            return app.act()

        def use_keep(app):
            return app.act()

        def use_keep_fn(app):
            return app.act()

        def use_pair(app, other):
            return app.act() + other.extra()

        def use_post(app, **extra):
            return app.act()

        def use_dict(app):
            return app.act()

        def use_dict2(app, other):
            return app.act() + other.extra()

        def copy_kw(**kwargs):
            return dict(**kwargs)

        def main(
            defaults_opt: Dict[str, OptA],
            defaults_shadow: Dict[str, ShadowedA],
            defaults_dict: Dict[str, DictDefaultsA],
            flag: bool,
            dyn_key: str,
        ):
            r_relay = relay(app=RelayApp())
            r_opt = partial(use_opt, **defaults_opt)(**({"app": OptB()} if flag else {}))
            r_late1 = partial(use_late1, app=EarlyA1())(**make_opts1())
            r_late2 = partial(partial(use_late2, app=EarlyA2()), **make_opts2())()
            r_late3 = partial(use_late3, app=EarlyA3())(**{**make_opts3()})
            r_keep = partial(use_keep, app=KeepA())(**{})
            r_keep_fn = partial(use_keep_fn, app=KeepEmptyFnA())(**make_empty_dict())

            merged = {**defaults_shadow, "app": OverrideB()}
            r_merged = use_pair(**merged)

            mutated = {**defaults_shadow, "app": OverrideB()}
            mutated[dyn_key] = PostMutC()
            r_mutated = use_post(**mutated)

            r_dict1 = use_dict(**dict(app=DictCallB()))
            r_dict2 = use_dict2(**dict(defaults_dict, app=DictCallB2()))

            copied = copy_kw(job=Job())
            return r_relay, r_opt, r_late1, r_late2, r_late3, r_keep, r_keep_fn, r_merged, r_mutated, r_dict1, r_dict2, copied

        def trigger_wsgi():
            relay_wsgi("127.0.0.1", 0, app=RelayWsgi())

        def make_opts1():
            return {"app": LateB1()}

        def make_opts2():
            return {"app": LateB2()}

        def make_opts3():
            return {"app": LateB3()}

        def make_empty_dict():
            return {}
        """
    ).lstrip("\n")
    ns = {}
    exec(compile(source, "<a03_a05_fixture>", "exec"), ns)
    res = ns["main"](
        {"app": ns["OptA"]()},
        {"app": ns["ShadowedA"](), "other": ns["ShadowedA"]()},
        {"app": ns["DictDefaultsA"](), "other": ns["DictDefaultsA"]()},
        True,
        "other",
    )
    assert res[:-1] == (1, 20, 41, 42, 43, 50, 55, 131, 70, 80, 176)

    index = _index(tmp_path, {M: source})
    # A-03：*args 不屏蔽 **kwargs；可选字典键不屏蔽早层 **defaults。
    assert _uses(index, "RelayApp.run") == [(CALL, f"{M}::target")]
    assert _uses(index, "RelayWsgi.__call__") == [(CALL, f"{M}::relay_wsgi")]
    assert _uses(index, "OptA.act") == [(CALL, f"{M}::use_opt")]
    assert _uses(index, "OptB.act") == [(CALL, f"{M}::use_opt")]
    (opt_call,) = [ref for ref in index.references[f"{M}::use_opt"] if ref.kind == CALL]
    assert opt_call.binding is not None and opt_call.binding.decidable is False

    # A-04 / B-01：独立目标类与独立工厂确保 3 条展开路径各自受测，且 **{} 与 **make_empty_dict() 保留早层预绑定。
    assert _uses(index, "LateB1.act") == [(CALL, f"{M}::use_late1")]
    assert _uses(index, "EarlyA1.act") == []
    assert _uses(index, "LateB2.act") == [(CALL, f"{M}::use_late2")]
    assert _uses(index, "EarlyA2.act") == []
    assert _uses(index, "LateB3.act") == [(CALL, f"{M}::use_late3")]
    assert _uses(index, "EarlyA3.act") == []
    assert _uses(index, "KeepA.act") == [(CALL, f"{M}::use_keep")]
    assert _uses(index, "KeepEmptyFnA.act") == [(CALL, f"{M}::use_keep_fn")]

    # A-05：{**defaults, "app": OverrideB()} 与 dict(defaults, app=DictCallB2()) 精准覆盖此前未知桶；
    # 构造后再写 mutated[dyn_key] = PostMutC() 仅混入 PostMutC，仍不泄出 ShadowedA；
    # dict(**kwargs) 绝不对 Job 触发虚假 __iter__。
    assert _uses(index, "OverrideB.act") == [(CALL, f"{M}::use_pair"), (CALL, f"{M}::use_post")]
    assert _uses(index, "ShadowedA.act") == []
    assert _uses(index, "ShadowedA.extra") == [(CALL, f"{M}::use_pair")]
    assert _uses(index, "PostMutC.act") == [(CALL, f"{M}::use_post")]
    assert _uses(index, "DictCallB.act") == [(CALL, f"{M}::use_dict")]
    assert _uses(index, "DictCallB2.act") == [(CALL, f"{M}::use_dict2")]
    assert _uses(index, "DictDefaultsA.act") == []
    assert _uses(index, "DictDefaultsA.extra") == [(CALL, f"{M}::use_dict2")]
    assert _uses(index, "Job.__iter__") == []


def test_callgraph_dataclass_recognition_comprehension_shadowing_reassigned_import_and_posonly(tmp_path):
    # A-07 & A-08：
    # 1) 纯字段 @dataclass（无方法无基类）被 TypeResolver.all_classes 完整识别，不产生假模糊边且字段类型可链式消解；
    # 2) 推导式局部接收者 [item.check() / item.flag for item in rows] 遮蔽外层形参 item: Fallback 注解，
    #    但首 iter 的 item.iter_rows() 仍归外层作用域；
    # 3) 同作用域 import 后再普通赋值降为 value，不连假确定 import 边；
    # 4) PEP 570 posonly 形参不接受同名关键字实参传播污染。
    lib_file = _p("core", "lib.py")
    main_file = _p("core", "cg_cases.py")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(
        tmp_path,
        lib_file,
        """
        def mod_convert(x):
            return x

        def fn_convert(x):
            return x
        """,
    )
    _write(
        tmp_path,
        main_file,
        """
        from dataclasses import dataclass
        from typing import Callable
        from core.lib import mod_convert

        mod_convert = str

        class Worker:
            def process(self):
                return 1

        class OtherWithHook:
            def hook(self, key):
                return key

        @dataclass(frozen=True)
        class PureInput:
            hook: Callable[[str], str]
            worker: Worker

        def make_input():
            return PureInput(hook=lambda k: k, worker=Worker())

        class Metrics:
            def __init__(self, inputs):
                self.inputs = inputs

            def run(self):
                a = self.inputs.hook("k")
                b = self.inputs.worker.process()
                return a, b

        class Fallback:
            def check(self):
                return 1

            @property
            def flag(self):
                return True

            def iter_rows(self):
                return []

        class RealPos:
            def act(self):
                return 10

        class WrongKw:
            def act(self):
                return 20

        def use_posonly(item, /, **kw):
            return item.act()

        def comp_shadow(item: Fallback, rows):
            a = [item.check() for item in rows]
            b = [item.flag for item in rows]
            c = [row for row in item.iter_rows()]
            return a, b, c

        def reassigned_imports(x):
            from core.lib import fn_convert
            fn_convert = str
            return mod_convert(x), fn_convert(x)

        def entry():
            m = Metrics(make_input())
            return m.run(), use_posonly(RealPos(), item=WrongKw())
        """,
    )
    _funcs, edges = scanner._callgraph(str(tmp_path))
    confident = {(e["from"], e["to"], e["kind"]) for e in edges if not e["ambiguous"]}
    ambiguous = {(e["from"], e["to"], e["kind"]) for e in edges if e["ambiguous"]}

    # A-08：PureInput 被识别为仓内类，self.inputs.hook 不向 OtherWithHook.hook 连假模糊边，
    # 且 self.inputs.worker.process() 精准连到 Worker.process。
    metrics_run = f"{main_file}::Metrics.run"
    assert (metrics_run, f"{main_file}::Worker.process", "typed") in confident
    assert all(
        not (src == metrics_run and dst == f"{main_file}::OtherWithHook.hook")
        for src, dst, _kind in (confident | ambiguous)
    )

    # A-07 ①：推导式局部 item 遮蔽外层 Fallback.check 与 Fallback.flag，但首 iter 仍连 Fallback.iter_rows。
    comp_q = f"{main_file}::comp_shadow"
    assert (comp_q, f"{main_file}::Fallback.iter_rows", "typed") in confident
    assert (comp_q, f"{main_file}::Fallback.check", "typed") not in confident
    assert (comp_q, f"{main_file}::Fallback.flag", "typed") not in confident

    # A-07 ②：同作用域 import 后普通赋值降为 value，不连假确定 import 边。
    reassigned_q = f"{main_file}::reassigned_imports"
    assert (reassigned_q, f"{lib_file}::mod_convert", "import") not in confident
    assert (reassigned_q, f"{lib_file}::fn_convert", "import") not in confident

    # A-07 ③：posonly 形参 item 不被关键字 item=WrongKw() 污染，保持 RealPos 确定边。
    posonly_q = f"{main_file}::use_posonly"
    assert (posonly_q, f"{main_file}::RealPos.act", "typed") in confident
    assert (posonly_q, f"{main_file}::WrongKw.act", "typed") not in confident


def test_r3_a01_deferred_cast_and_safe_non_type_dict_strings(tmp_path):
    # A-01：普通字典/dict()/update() 中的非法类型语法、NUL、Optional[()] 与 Literal 值绝不崩溃也不当类型解析；
    # 延迟至 typing.cast.typ 消费端时按真实来源作用域求类型（含下标赋值、update、copy、partial(dict)、**kw 转发及 type_comment）。
    defs_file = _p("core", "defs.py")
    main_file = _p("core", "m.py")
    index = _index(
        tmp_path,
        {
            _p("core", "__init__.py"): "",
            defs_file: """
                from functools import partial
                from typing import Optional, cast

                class H1:
                    def run(self):
                        return 1

                class H2:
                    def run(self):
                        return 2

                class H3:
                    def run(self):
                        return 3

                class H4:
                    def run(self):
                        return 4

                class H5:
                    def run(self):
                        return 5

                class DeadLit:
                    def run(self):
                        return 99

                def make_sub():
                    d = {}
                    d["typ"] = "H1"
                    return d

                def make_upd():
                    d = {}
                    d.update({"typ": "H2"})
                    return d

                def make_copy():
                    return {"typ": "H3"}.copy()

                def make_pdict():
                    return partial(dict, typ="H4")()

                def relay_cast(**kw):
                    return cast(**kw)
            """,
            main_file: """
                from typing import Literal, Optional, Union, cast
                from core.defs import DeadLit, H5, make_copy, make_pdict, make_sub, make_upd, relay_cast

                HEADERS = {"ETag": '"v1.2.3"'}
                D1 = dict(ETag='"v1.2.3"')
                D2 = {}
                D2.update(ETag='"v1.2.3"')
                NUL_DICT = {"k": "a\\x00b"}
                OPT_EMPTY = {"k": "Optional[()]"}

                class LoopItem:
                    def step(self):
                        return 1

                class CtxItem:
                    def enter_run(self):
                        return 2

                class KwItem:
                    def ping(self):
                        return 3

                def typed_comments(items, mgr, *, kw):
                    # type: (object, object, KwItem) -> None
                    for x in items:  # type: LoopItem
                        x.step()
                    with mgr as y:  # type: CtxItem
                        y.enter_run()
                    kw.ping()

                class Runnable:
                    def run(self):
                        return 10

                def bad_ann(a: Union[Literal["DeadLit"], Runnable], b: "Optional[()]"):
                    return a.run(), b

                def main(raw):
                    return (
                        cast(**make_sub(), val=raw).run(),
                        cast(**make_upd(), val=raw).run(),
                        cast(**make_copy(), val=raw).run(),
                        cast(**make_pdict(), val=raw).run(),
                        relay_cast(typ="H5", val=raw).run(),
                    )
            """,
        },
    )
    for cls_name in ("H1", "H2", "H3", "H4", "H5"):
        assert _uses(index, f"{cls_name}.run", defs_file) == [(CALL, f"{main_file}::main")], cls_name
    assert _uses(index, "Runnable.run", main_file) == [(CALL, f"{main_file}::bad_ann")]
    assert _uses(index, "DeadLit.run", defs_file) == []
    assert _uses(index, "LoopItem.step", main_file) == [(CALL, f"{main_file}::typed_comments")]
    assert _uses(index, "CtxItem.enter_run", main_file) == [(CALL, f"{main_file}::typed_comments")]
    assert _uses(index, "KwItem.ping", main_file) == [(CALL, f"{main_file}::typed_comments")]


def test_r3_a02_cpython38_raw_base_expansion_and_c3_matches_interpreter(tmp_path):
    # A-02：按 Python 3.8.10 typing._GenericAlias.__mro_entries__ 展开完整原始基类元组，
    # Pipeline/Good/C 直接基类与 MRO 与本机解释器逐项一致；Bad(Generic[T], LocalGeneric) 与重复基类拒绝。
    from tools.dead_code_usage.program import Program

    mod_file = _p("core", "mro_cases.py")
    source = textwrap.dedent(
        """
        import collections.abc as abc
        from typing import Generic, Iterable, Protocol, TypeVar

        T = TypeVar("T")

        class LocalGeneric(Generic[T]):
            pass

        class Stream(Generic[T], Iterable[T]):
            pass

        class Source(Iterable[T], Protocol[T]):
            pass

        class Pipeline(Stream[T], Source[T]):
            pass

        class Good(Generic[T], LocalGeneric[T]):
            pass

        class C(Iterable[T], abc.Iterable):
            pass
        """
    ).lstrip("\n")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(tmp_path, mod_file, source)
    ns = {"__name__": "<a02_mro>"}
    exec(compile(source, "<a02_mro>", "exec"), ns)
    prog = Program(str(tmp_path), {}, [mod_file])

    def norm_runtime_mro(cls):
        return [
            f"{mod_file}::{c.__name__}" if c.__module__ == "<a02_mro>" else f"{c.__module__}.{c.__qualname__}"
            for c in cls.__mro__
        ]

    for cls_name in ("Stream", "Source", "Pipeline", "Good", "C"):
        assert list(prog.classes[f"{mod_file}::{cls_name}"].mros[0]) == norm_runtime_mro(ns[cls_name]), cls_name

    for bad_sub, bad_src in (
        (
            "bad_local",
            'from typing import Generic, TypeVar\nT = TypeVar("T")\nclass LG(Generic[T]): pass\nclass Bad(Generic[T], LG): pass\n',
        ),
        (
            "dup_iter",
            "from typing import Iterable\nclass Dup(Iterable[int], Iterable[str]): pass\n",
        ),
    ):
        with pytest.raises(ValueError, match="无法线性化"):
            _index(tmp_path / bad_sub, {M: bad_src})


def test_r3_a03_unique_class_namespace_aliases_descriptors_and_shadowing(tmp_path):
    # A-03：唯一类成员命名空间覆盖方法别名、__post_init__ 别名与 None 遮蔽、@staticmethod __call__、
    # @handler.deleter 保留 setter、子类普通属性遮蔽父类 property/类属性（含调用图上游零错误父类边）。
    mod_file = _p("core", "ns.py")
    source = textwrap.dedent(
        """
        import ast
        from dataclasses import dataclass

        class JobCall:
            def __call__(self):
                return 1

        class JobAdd:
            def __call__(self):
                return 2

        class JobGo:
            def __call__(self):
                return 3

        class JobInit:
            def __call__(self):
                return 4

        class JobPost:
            def __call__(self):
                return 5

        class JobStatic:
            def __call__(self):
                return 6

        class JobShadow:
            def __call__(self):
                return 7

        class DeadParentVal:
            def __call__(self):
                return 99

        def run_call(self, job):
            return job()

        def run_add(self, job):
            return job()

        def run_go(self, job):
            return job()

        def run_init(self, job):
            self.j = job
            job()

        def validate_post(self):
            return self.j()

        def visit_fn(self, node):
            return node

        class Immediate:
            __call__ = run_call
            __add__ = run_add
            go = run_go
            __init__ = run_init

        class StaticCallable:
            @staticmethod
            def __call__(job):
                return job()

        @dataclass
        class BaseDC:
            j: JobPost

            def __post_init__(self):
                return 0

        class ChildDC(BaseDC):
            __post_init__ = validate_post

        class BaseProp:
            @property
            def handler(self):
                return DeadParentVal()

            @handler.setter
            def handler(self, v):
                self._v = v

            @handler.deleter
            def handler(self):
                self._v = None

        class ChildShadow(BaseProp):
            handler = None

        class ParentAttr:
            cb: DeadParentVal = DeadParentVal()

        class ChildAttr(ParentAttr):
            cb = None
            tmp = DeadParentVal()
            tmp = None

        class MyVisitor(ast.NodeVisitor):
            visit_Name = visit_fn

        def main():
            im = Immediate(JobInit())
            im(JobCall())
            im + JobAdd()
            im.go(JobGo())
            StaticCallable()(JobStatic())
            ChildDC(JobPost())
            cs = ChildShadow()
            cs.handler = JobShadow()
            cs.handler()
            ca = ChildAttr()
            if ca.cb is not None:
                ca.cb()
            if ca.tmp is not None:
                ca.tmp()
            bp = BaseProp()
            bp.handler = 1
            del bp.handler
        """
    ).lstrip("\n")
    # B4-02：正例夹具真实 exec 并跑通 main()，确认所有目标行为在真实解释器下 100% 可达无异常。
    ns: dict = {}
    exec(compile(source, mod_file, "exec"), ns)
    ns["main"]()

    index = _index(tmp_path, {_p("core", "__init__.py"): "", mod_file: source})
    for target in (
        "JobCall.__call__",
        "JobAdd.__call__",
        "JobGo.__call__",
        "JobInit.__call__",
        "JobPost.__call__",
        "JobStatic.__call__",
        "JobShadow.__call__",
    ):
        assert any(r.kind == CALL for r in index.references.get(f"{mod_file}::{target}", ())), target
    assert _uses(index, "DeadParentVal.__call__", mod_file) == []
    assert any(r.kind == CALLBACK for r in index.references.get(f"{mod_file}::visit_fn", ()))
    prop_refs = [r for r in index.references.get(f"{mod_file}::BaseProp.handler", ()) if r.kind == "property"]
    # BaseProp setter 与 deleter 均被独立触发（ChildShadow.handler= 绝不触发 BaseProp.handler setter）
    assert len(prop_refs) == 2

    # B4-02 独立负例：NullPostDC.__post_init__ = None 真实执行抛 TypeError，且扫描器不回退调用父类 __post_init__。
    null_post_src = textwrap.dedent(
        """
        from dataclasses import dataclass

        class DeadPost:
            def __call__(self):
                return 1

        @dataclass
        class BaseNullDC:
            j: object

            def __post_init__(self):
                return self.j()

        class NullPostDC(BaseNullDC):
            __post_init__ = None

        def trigger():
            return NullPostDC(DeadPost())
        """
    ).lstrip("\n")
    neg_ns: dict = {}
    exec(compile(null_post_src, "null_post.py", "exec"), neg_ns)
    with pytest.raises(TypeError):
        neg_ns["trigger"]()
    neg_idx = _index(tmp_path / "null_post_neg", {_p("core", "__init__.py"): "", mod_file: null_post_src})
    assert _uses(neg_idx, "DeadPost.__call__", mod_file) == []
    assert _uses(neg_idx, "BaseNullDC.__post_init__", mod_file) == []

    # 调用图上游同步核验：ChildShadow.handler 遮蔽父类 property，绝不向 BaseProp.handler 发射确定边。
    _funcs, edges = scanner._callgraph(str(tmp_path))
    main_q = f"{mod_file}::main"
    assert not any(
        e["from"] == main_q and e["to"] == f"{mod_file}::BaseProp.handler" and not e["ambiguous"] for e in edges
    )


def test_r3_a04_six_permutations_varkw_key_isolation_and_copy(tmp_path):
    # A-04：prod / caller / opts 全部 6 种函数定义顺序排列均稳定识别 A.__call__ 与 B.__call__；
    # **kwargs 保键名（空/同名覆盖/异名不串台）与 dict.copy() 保精确按键覆盖。
    import itertools

    defs = {
        "prod": 'def prod(flag):\n    return {**({"app": B()} if flag else opts())}\n',
        "caller": "def caller(flag):\n    return partial(use, app=A())(**prod(flag))\n",
        "opts": "def opts():\n    return {}\n",
    }
    header = textwrap.dedent(
        """
        from functools import partial

        class A:
            def __call__(self):
                return "a"

        class B:
            def __call__(self):
                return "b"

        def use(app):
            return app()
        """
    ).lstrip("\n")
    for perm in itertools.permutations(["prod", "caller", "opts"]):
        src = header + "\n".join(defs[k] for k in perm)
        idx = _index(tmp_path / ("perm_" + "_".join(perm)), {M: src})
        assert _uses(idx, "A.__call__") == [(CALL, f"{M}::use")], perm
        assert _uses(idx, "B.__call__") == [(CALL, f"{M}::use")], perm

    idx_kw = _index(
        tmp_path / "kw_copy",
        {
            M: """
            from functools import partial

            class A1:
                def __call__(self):
                    return 1

            class A2:
                def __call__(self):
                    return 2

            class B2:
                def __call__(self):
                    return 3

            class A3:
                def __call__(self):
                    return 4

            class B3:
                def __call__(self):
                    return 5

            class CopyA:
                def __call__(self):
                    return 6

            class CopyB:
                def __call__(self):
                    return 7

            class SubIdx:
                def __call__(self):
                    return 8

            class SubGet:
                def __call__(self):
                    return 9

            class SubVals:
                def __call__(self):
                    return 10

            def use(app, other=None):
                return app()

            def relay1(**kw):
                return partial(use, app=A1())(**kw)

            def relay2(**kw):
                return partial(use, app=A2())(**kw)

            def relay3(**kw):
                return partial(use, app=A3())(**kw)

            def read_idx(**kw):
                kw["app"]()

            def read_get(**kw):
                kw.get("app")()

            def read_vals(**kw):
                for v in kw.values():
                    v()

            def make_opts():
                return {"app": CopyB()}

            def main():
                relay1()
                relay2(app=B2())
                relay3(other=B3())
                partial(use, app=CopyA())(**make_opts().copy())
                read_idx(app=SubIdx())
                read_get(app=SubGet())
                read_vals(app=SubVals())
            """
        },
    )
    assert _uses(idx_kw, "A1.__call__") == [(CALL, f"{M}::use")]
    assert _uses(idx_kw, "B2.__call__") == [(CALL, f"{M}::use")]
    assert _uses(idx_kw, "A2.__call__") == []
    assert _uses(idx_kw, "A3.__call__") == [(CALL, f"{M}::use")]
    assert _uses(idx_kw, "B3.__call__") == []
    assert _uses(idx_kw, "CopyB.__call__") == [(CALL, f"{M}::use")]
    assert _uses(idx_kw, "CopyA.__call__") == []
    assert _uses(idx_kw, "SubIdx.__call__") == [(CALL, f"{M}::read_idx")]
    assert _uses(idx_kw, "SubGet.__call__") == [(CALL, f"{M}::read_get")]
    assert _uses(idx_kw, "SubVals.__call__") == [(CALL, f"{M}::read_vals")]


def test_r3_a05_order_key_semantics_and_star_args_tuple_arity(tmp_path):
    # A-05：sorted/list.sort/min/max 精确处理 key=None、条件 None、条件空字典、转发 key=A()；
    # *args 对已知元组保留元数与来源，打通 iter/type/getattr/setattr(*args)。
    index = _index(
        tmp_path,
        {
            M: """
            class RowSortedNone:
                def __lt__(self, other):
                    return True

            class RowCondNone:
                def __lt__(self, other):
                    return True

            class RowCondEmpty:
                def __lt__(self, other):
                    return True

            class RowCondDictNone:
                def __lt__(self, other):
                    return True

            class RowForwarded:
                def __lt__(self, other):
                    return True

            class RowListSort:
                def __lt__(self, other):
                    return True

            class RowMin:
                def __lt__(self, other):
                    return True

            class RowMax:
                def __gt__(self, other):
                    return True

            class KeyVal1:
                def __lt__(self, other):
                    return True

            class KeyVal2:
                def __lt__(self, other):
                    return True

            class KeyVal3:
                def __lt__(self, other):
                    return True

            class KeyVal4:
                def __lt__(self, other):
                    return True

            class KeyFn1:
                def __call__(self, x):
                    return KeyVal1()

            class KeyFn2:
                def __call__(self, x):
                    return KeyVal2()

            class KeyFn3:
                def __call__(self, x):
                    return KeyVal3()

            class KeyFn4:
                def __call__(self, x):
                    return KeyVal4()

            class IterObj:
                def __iter__(self):
                    return iter([])

                def __call__(self):
                    return 1

            class TypObj:
                def act(self):
                    return 1

            class GetObj:
                def run(self):
                    return 1

            class SetBox:
                def __init__(self):
                    self.item = None

            class SetVal:
                def ping(self):
                    return 1

            def relay_sort(*args, **kw):
                return sorted(*args, **kw)

            def relay_iter(*args):
                return iter(*args)

            def relay_type(*args):
                return type(*args)().act()

            def relay_get(*args):
                return getattr(*args)()

            def relay_set(*args):
                setattr(*args)

            def main(flag):
                sorted([RowSortedNone(), RowSortedNone()], key=None)
                sorted([RowCondNone(), RowCondNone()], key=KeyFn1() if flag else None)
                sorted([RowCondEmpty(), RowCondEmpty()], **({"key": KeyFn2()} if flag else {}))
                sorted([RowCondDictNone(), RowCondDictNone()], **({"key": KeyFn3()} if flag else {"key": None}))
                relay_sort([RowForwarded(), RowForwarded()], key=KeyFn4())
                xs = [RowListSort(), RowListSort()]
                xs.sort(key=None)
                min([RowMin(), RowMin()], key=None)
                max([RowMax(), RowMax()], key=None)
                relay_iter(IterObj())
                relay_type(TypObj())
                relay_get(GetObj(), "run")
                box = SetBox()
                relay_set(box, "item", SetVal())
                box.item.ping()
            """
        },
    )
    for cls_name in ("RowSortedNone", "RowCondNone", "RowCondEmpty", "RowCondDictNone", "RowListSort", "RowMin"):
        assert _uses(index, f"{cls_name}.__lt__") == [(PROTOCOL, f"{M}::main")], cls_name
    assert _uses(index, "RowMax.__gt__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "RowForwarded.__lt__") == []
    for kidx in (1, 2, 3):
        assert _uses(index, f"KeyFn{kidx}.__call__") == [(CALL, f"{M}::main")]
        assert _uses(index, f"KeyVal{kidx}.__lt__") == [(PROTOCOL, f"{M}::main")]
    assert _uses(index, "KeyFn4.__call__") == [(CALL, f"{M}::relay_sort")]
    assert _uses(index, "KeyVal4.__lt__") == [(PROTOCOL, f"{M}::relay_sort")]
    assert _uses(index, "IterObj.__iter__") == [(PROTOCOL, f"{M}::relay_iter")]
    assert _uses(index, "IterObj.__call__") == []
    assert _uses(index, "TypObj.act") == [(CALL, f"{M}::relay_type")]
    assert _uses(index, "GetObj.run") == [(CALL, f"{M}::relay_get"), (REFERENCE, f"{M}::relay_get")]
    assert _uses(index, "SetVal.ping") == [(CALL, f"{M}::main")]


def test_r3_b02_pure_field_dataclass_three_paths_no_wrong_edge(tmp_path):
    # B-02：纯字段 @dataclass WindowInput 同步覆盖跨模块导入别名注解(:450)、跨模块直接构造(:614)、
    # 同模块直接构造(:830)三条 all_classes 消费路径，且绝不向 Other.hook 发射确定或模糊边。
    model_file = _p("core", "models.py")
    consumer_file = _p("core", "consumer.py")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(
        tmp_path,
        model_file,
        """
        from dataclasses import dataclass
        from typing import Callable

        class Worker:
            def process(self):
                return 1

        class Other:
            def hook(self, key):
                return key

        @dataclass
        class WindowInput:
            worker: Worker
            hook: Callable

        def same_module_ctor():
            x = WindowInput(worker=Worker(), hook=lambda k: k)
            return x.worker.process(), x.hook("k")
        """,
    )
    _write(
        tmp_path,
        consumer_file,
        """
        from core.models import WindowInput as Inp, Worker

        def cross_ann(x: Inp):
            return x.worker.process(), x.hook("k")

        def cross_ctor():
            x = Inp(worker=Worker(), hook=lambda k: k)
            return x.worker.process(), x.hook("k")
        """,
    )
    _funcs, edges = scanner._callgraph(str(tmp_path))
    confident = {(e["from"], e["to"], e["kind"]) for e in edges if not e["ambiguous"]}
    all_edges = {(e["from"], e["to"]) for e in edges}
    worker_process = f"{model_file}::Worker.process"
    other_hook = f"{model_file}::Other.hook"
    for caller in (
        f"{model_file}::same_module_ctor",
        f"{consumer_file}::cross_ann",
        f"{consumer_file}::cross_ctor",
    ):
        assert (caller, worker_process, "typed") in confident, caller
        assert (caller, other_hook) not in all_edges, caller


def test_r3_a08_b03_scip_disambiguation_and_generic_field_rescue(tmp_path, monkeypatch):
    # A-08 & B-03：
    # 1) Box[Factory] 泛型字段夹具：quick 下 Factory.build 判死，注入真实 SCIP 方法引用后 precise 救活，
    #    删除方法引用 occurrence 后重新判死；
    # 2) 同类不同方法内两个局部 mutate（共享 Service#mutate().）精准分离不串台；
    # 3) One.run 与 One.use.<locals>.run（共享 One#run().）：run() 归局部，self.run() 归方法，歧义弃权。
    box_file = _p("core", "box_mod.py")
    box_source = textwrap.dedent(
        """
        from typing import Generic, TypeVar

        T = TypeVar("T")

        class Factory:
            def build(self, x):
                return x + 1

        class Box(Generic[T]):
            value: T

        def pick(box: Box[Factory]):
            return box.value.build
        """
    ).lstrip("\n")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(tmp_path, box_file, box_source)
    quick_res = scanner.scan(str(tmp_path), mode="quick")
    assert {e["path"] for e in quick_res["entries"]} == {f"{box_file}::Factory.build", f"{box_file}::pick"}

    build_sym = "scip-python python aps deadbeef core/box_mod/Factory#build()."
    x_sym = "scip-python python aps deadbeef core/box_mod/Factory#build().(x)"
    full_docs = [
        {
            "relative_path": box_file,
            "occurrences": [
                {"symbol": build_sym, "symbol_roles": 1, "range": _utf16_range(box_source, 6, "build")},
                {"symbol": x_sym, "symbol_roles": 1, "range": _utf16_range(box_source, 6, "x")},
                {"symbol": x_sym, "symbol_roles": 0, "range": _utf16_range(box_source, 7, "x")},
                {"symbol": build_sym, "symbol_roles": 0, "range": _utf16_range(box_source, 13, "build")},
            ],
        }
    ]
    monkeypatch.setattr(scanner, "load_precise_index", lambda _root, index_path=None: full_docs)
    precise_res = scanner.scan(str(tmp_path), mode="precise")
    assert [e["path"] for e in precise_res["entries"]] == [f"{box_file}::pick"]

    # 删除方法引用 occurrence（保留定义与参数 occurrence）后，Factory.build 重新回到 suspect_dead。
    without_method_ref = [
        {
            "relative_path": box_file,
            "occurrences": full_docs[0]["occurrences"][:-1],
        }
    ]
    monkeypatch.setattr(scanner, "load_precise_index", lambda _root, index_path=None: without_method_ref)
    mutated_res = scanner.scan(str(tmp_path), mode="precise")
    assert {e["path"] for e in mutated_res["entries"]} == {f"{box_file}::Factory.build", f"{box_file}::pick"}

    # A-08：同名局部 mutate 与 run() vs self.run() 语法消歧
    disambig_file = _p("core", "disambig.py")
    disambig_src = textwrap.dedent(
        """
        class Service:
            def set_pin(self):
                def mutate():
                    return 1
                return mutate()

            def bulk_set_pin(self):
                def mutate():
                    return 2
                return mutate()

        class One:
            def run(self):
                return 10

            def use(self):
                def run():
                    return 20
                return run() + self.run()
        """
    ).lstrip("\n")
    dis_root = tmp_path / "disambig"
    _write(dis_root, disambig_file, disambig_src)
    records = {
        f"{disambig_file}::Service.set_pin.<locals>.mutate": FunctionRecord(
            f"{disambig_file}::Service.set_pin.<locals>.mutate", disambig_file, 3, 4, None, "mutate"
        ),
        f"{disambig_file}::Service.bulk_set_pin.<locals>.mutate": FunctionRecord(
            f"{disambig_file}::Service.bulk_set_pin.<locals>.mutate", disambig_file, 8, 9, None, "mutate"
        ),
        f"{disambig_file}::One.run": FunctionRecord(f"{disambig_file}::One.run", disambig_file, 13, 14, "One", "run"),
        f"{disambig_file}::One.use.<locals>.run": FunctionRecord(
            f"{disambig_file}::One.use.<locals>.run", disambig_file, 17, 18, None, "run"
        ),
    }
    mutate_sym = "scip-python python aps deadbeef core/disambig/Service#mutate()."
    run_sym = "scip-python python aps deadbeef core/disambig/One#run()."

    # 同行 return run() + self.run() 拆两次单投 occurrence，确保不会因对调归属假绿。
    def _single_run_doc(occ_index: int):
        return [
            {
                "relative_path": disambig_file,
                "occurrences": [
                    {"symbol": run_sym, "symbol_roles": 1, "range": _utf16_range(disambig_src, 13, "run")},
                    {"symbol": run_sym, "symbol_roles": 1, "range": _utf16_range(disambig_src, 17, "run")},
                    {"symbol": run_sym, "symbol_roles": 0, "range": _utf16_range(disambig_src, 19, "run", occ_index)},
                ],
            }
        ]

    dis_docs = [
        {
            "relative_path": disambig_file,
            "occurrences": [
                {"symbol": mutate_sym, "symbol_roles": 1, "range": _utf16_range(disambig_src, 3, "mutate")},
                {"symbol": mutate_sym, "symbol_roles": 0, "range": _utf16_range(disambig_src, 5, "mutate")},
                {"symbol": mutate_sym, "symbol_roles": 1, "range": _utf16_range(disambig_src, 8, "mutate")},
                {"symbol": mutate_sym, "symbol_roles": 0, "range": _utf16_range(disambig_src, 10, "mutate")},
            ],
        }
    ]
    ev = collect_scip_usage(str(dis_root), dis_docs, records, CodeRoles(role_of, TEST))
    assert [(i.line, i.source_qual) for i in ev[f"{disambig_file}::Service.set_pin.<locals>.mutate"]] == [
        (5, f"{disambig_file}::Service.set_pin")
    ]
    assert [(i.line, i.source_qual) for i in ev[f"{disambig_file}::Service.bulk_set_pin.<locals>.mutate"]] == [
        (10, f"{disambig_file}::Service.bulk_set_pin")
    ]
    ev_local_run = collect_scip_usage(str(dis_root), _single_run_doc(0), records, CodeRoles(role_of, TEST))
    assert [(i.line, i.source_qual) for i in ev_local_run[f"{disambig_file}::One.use.<locals>.run"]] == [
        (19, f"{disambig_file}::One.use")
    ]
    assert f"{disambig_file}::One.run" not in ev_local_run
    ev_method_run = collect_scip_usage(str(dis_root), _single_run_doc(1), records, CodeRoles(role_of, TEST))
    assert [(i.line, i.source_qual) for i in ev_method_run[f"{disambig_file}::One.run"]] == [
        (19, f"{disambig_file}::One.use")
    ]
    assert f"{disambig_file}::One.use.<locals>.run" not in ev_method_run


def test_r3_a06_lexical_binding_callgraph_and_ast_end_to_end_dead_detection(tmp_path):
    # A-06 & B-05：调用图 + AST 双端按使用点词法绑定闭环：
    # 1) lambda / 嵌套无注解函数 / 推导式局部形参遮蔽外层注解，不回填 Fallback；
    # 2) [self.check() for self in rows] 与局部覆盖 super 不连宿主类或父类；
    # 3) format(4) 等未绑定裸名不连其他模块同名函数；
    # 4) 模块顶层/局部无条件重赋值 Client = Live、convert = str 及跨模块导出重赋值后，
    #    端到端 scan_dead_code_islands 真把旧 Client.check 与旧 convert 判为 suspect_dead；
    # 5) 同行异作用域两个 item.check() 交换书写顺序后确定边结果完全一致。
    lib_file = _p("core", "lib.py")
    mod_file = _p("core", "app.py")
    export_file = _p("core", "exporter.py")
    # 1) lambda / 嵌套无注解函数不回填外层 Fallback；[self.check() for self in rows] 与局部 super 遮蔽；format(4) 不连异模块。
    shadow_root = tmp_path / "shadow"
    _write(shadow_root, _p("core", "__init__.py"), "")
    _write(
        shadow_root,
        lib_file,
        """
        def format(x):
            return str(x)
        """,
    )
    _write(
        shadow_root,
        mod_file,
        """
        class Fallback:
            def check(self):
                return 1

            @property
            def flag(self):
                return True

        class Parent:
            def work(self):
                return 1

        class Host(Parent):
            def check(self):
                return 2

            def run_shadow(self, rows, super):
                a = [self.check() for self in rows]
                b = super().work()
                return a, b

        def shadow_cases(item: Fallback, rows):
            f_lam = lambda item: (item.check(), item.flag)
            def inner(item):
                return item.check()
            return f_lam, inner, format(4)
        """,
    )
    _funcs, edges = scanner._callgraph(str(shadow_root))
    confident = {(e["from"], e["to"], e["kind"]) for e in edges if not e["ambiguous"]}
    all_edges = {(e["from"], e["to"]) for e in edges}

    shadow_q = f"{mod_file}::shadow_cases"
    host_q = f"{mod_file}::Host.run_shadow"
    assert (shadow_q, f"{mod_file}::Fallback.check", "typed") not in confident
    assert (shadow_q, f"{mod_file}::Fallback.flag") not in all_edges
    assert all(dst != f"{mod_file}::Fallback.check" for _src, dst, _k in confident)
    assert (host_q, f"{mod_file}::Host.check", "typed") not in confident
    assert (host_q, f"{mod_file}::Parent.work", "typed") not in confident
    assert (shadow_q, f"{lib_file}::format") not in all_edges

    # 2) 端到端 scan_dead_code_islands（隔离无未知 .check() 模糊边干扰）：
    #    模块顶层/局部无条件重赋值 Client = Live、convert = str、跨模块导出重赋值后，
    #    被覆盖的旧 Client.check、旧 convert、旧导出与未导入 format 均为 suspect_dead，而 Live.check 与 new_export 为 live。
    e2e_root = tmp_path / "e2e_overwrite"
    _write(e2e_root, _p("core", "__init__.py"), "")
    _write(
        e2e_root,
        lib_file,
        """
        class OldClient:
            def check(self):
                return "old"

        def format(x):
            return str(x)
        """,
    )
    _write(
        e2e_root,
        export_file,
        """
        def exported():
            return 1

        def new_export():
            return 2

        exported = new_export
        """,
    )
    _write(
        e2e_root,
        mod_file,
        """
        from core.exporter import exported
        from core.lib import OldClient as Client

        class Live:
            def check(self):
                return "live"

        Client = Live

        def convert(x):
            return x

        convert = str

        def entry():
            return Client().check(), convert(9), exported(), format(4)
        """,
    )
    scan_res = scanner.scan(str(e2e_root), mode="quick")
    dead_set = {e["path"] for e in scan_res["entries"] if e["kind"] == "suspect_dead"}
    assert f"{lib_file}::OldClient.check" in dead_set
    assert f"{lib_file}::format" in dead_set
    assert f"{mod_file}::convert" in dead_set
    assert f"{export_file}::exported" in dead_set
    assert f"{mod_file}::Live.check" not in dead_set
    assert f"{export_file}::new_export" not in dead_set

    # 5) 同行异作用域两个 item.check() 交换书写顺序，确定边完全一致。
    order_results = []
    for tag, line_expr in (
        ("a", "return item.check(), [item.check() for item in rows]"),
        ("b", "return [item.check() for item in rows], item.check()"),
    ):
        sub_root = tmp_path / f"same_line_{tag}"
        _write(sub_root, _p("core", "__init__.py"), "")
        _write(
            sub_root,
            M,
            f"""
            class Outer:
                def check(self):
                    return 1

            def run(item: Outer, rows):
                {line_expr}
            """,
        )
        _f, e_list = scanner._callgraph(str(sub_root))
        order_results.append({(e["from"], e["to"], e["kind"]) for e in e_list if not e["ambiguous"]})
    assert order_results[0] == order_results[1]
    assert (f"{M}::run", f"{M}::Outer.check", "typed") in order_results[0]


def test_r4_a1_star_args_permutations_mutable_kwargs_absent_binding_and_unpacked_type_comment(tmp_path):
    # A1-01：outer(*args) -> relay(*args) -> getattr(*args)() 全部 6 种定义排列均稳定识别 B.ping。
    import itertools

    funcs = {
        "relay": "def relay(*args):\n    return getattr(*args)()\n",
        "outer": "def outer(*args):\n    return relay(*args)\n",
        "main": 'def main():\n    return outer(B(), "ping")\n',
    }
    for perm in itertools.permutations(["relay", "outer", "main"]):
        code = "class B:\n    def ping(self):\n        return 3\n" + "".join(funcs[k] for k in perm) + "main()\n"
        idx = _index(tmp_path / ("a101_" + "_".join(perm)), {M: code})
        assert _uses(idx, "B.ping") == [(CALL, f"{M}::relay"), (REFERENCE, f"{M}::relay")], perm

    # A1-02：**kwargs 局部独占可写字典支持 []=、update、setdefault、pop、del、clear、copy 强更新与隔离。
    for tag, mut_stmt, call_line, live, dead in [
        ("setitem", 'kw["app"] = B()', "relay()", "B.__call__", "A.__call__"),
        ("update", "kw.update(app=B())", "relay()", "B.__call__", "A.__call__"),
        ("setdefault", 'kw.setdefault("app", B())', "relay()", "B.__call__", "A.__call__"),
        ("pop", 'kw.pop("app")', "relay(app=B())", "A.__call__", "B.__call__"),
        ("del", 'del kw["app"]', "relay(app=B())", "A.__call__", "B.__call__"),
        ("clear", "kw.clear()", "relay(app=B())", "A.__call__", "B.__call__"),
    ]:
        src = textwrap.dedent(
            f"""
            from functools import partial

            class A:
                def __call__(self):
                    return 2

            class B:
                def __call__(self):
                    return 3

            def use(app):
                return app()

            def relay(**kw):
                {mut_stmt}
                return partial(use, app=A())(**kw)

            {call_line}
            """
        )
        idx = _index(tmp_path / f"a102_{tag}", {M: src})
        assert _uses(idx, live) == [(CALL, f"{M}::use")], tag
        assert _uses(idx, dead) == [], tag

    # B5-06：d.copy() 修改副本后原字典与副本隔离，且多接收者 (d1 if flag else d2).copy() 结果确定。
    copy_src = textwrap.dedent(
        """
        class OrigA:
            def __call__(self):
                return 1

        class CopyB:
            def __call__(self):
                return 2

        class AltC:
            def __call__(self):
                return 3

        def use_orig(fn):
            return fn()

        def use_copy(fn):
            return fn()

        def run(flag):
            d1 = {"app": OrigA()}
            c = d1.copy()
            c["app"] = CopyB()
            r1 = use_orig(d1["app"])
            r2 = use_copy(c["app"])
            d2 = {"app": AltC()}
            m = (d1 if flag else d2).copy()
            return r1 + r2 + m["app"]()

        run(True)
        run(False)
        """
    ).lstrip("\n")
    ns_copy: dict = {}
    exec(compile(copy_src, M, "exec"), ns_copy)
    assert ns_copy["run"](True) == 4 and ns_copy["run"](False) == 6
    idx_copy = _index(tmp_path / "b506_copy", {M: copy_src})
    assert _uses(idx_copy, "OrigA.__call__") == [(CALL, f"{M}::run"), (CALL, f"{M}::use_orig")]
    assert _uses(idx_copy, "CopyB.__call__") == [(CALL, f"{M}::use_copy")]
    assert _uses(idx_copy, "AltC.__call__") == [(CALL, f"{M}::run")]

    # A1-03 / B5-02：get(k) / get(k, None) 仅在 absent 时补默认值；dict(*args) 保留空分支；
    # round(x) / round(x, None) 走 0 参、round(x, 2) 走 1 参（真实 exec 验证）；默认值按需注入。
    a103_src = textwrap.dedent(
        """
        from functools import partial

        class RBoth:
            def __lt__(self, other):
                return True

        class ROnlyKey:
            def __lt__(self, other):
                return True

        class K1:
            def __call__(self, x):
                return 1

        class K2:
            def __call__(self, x):
                return 2

        def sort_both(**kw):
            return sorted([RBoth(), RBoth()], key=kw.get("key"))

        def sort_present(**kw):
            return sorted([ROnlyKey(), ROnlyKey()], key=kw.get("key", None))

        sort_both(key=K1())
        sort_both()
        sort_present(key=K2())

        class DictA:
            def __call__(self):
                return 1

        class DictB:
            def __call__(self):
                return 2

        def use_d(app):
            return app()

        def opts(*args):
            return dict(*args)

        partial(use_d, app=DictA())(**opts())
        partial(use_d, app=DictA())(**opts({"app": DictB()}))

        class ZeroRnd:
            def __call__(self):
                return 10

        class ZeroNoneRnd:
            def __call__(self):
                return 11

        class OneRnd:
            def __call__(self):
                return 20

        class UnusedRnd:
            def __call__(self):
                return 30

        class RndZeroObj:
            def __round__(self, ndigits=ZeroRnd()):
                return ndigits()

        class RndNoneObj:
            def __round__(self, ndigits=ZeroNoneRnd()):
                return ndigits()

        class RndOneObj:
            def __round__(self, ndigits=UnusedRnd()):
                return ndigits() if callable(ndigits) else 20

        class RndCallObj:
            def __round__(self, ndigits=UnusedRnd()):
                return ndigits()

        def call_round_zero(*args):
            return round(*args)

        def call_round_one(*args):
            return round(*args)

        assert call_round_zero(RndZeroObj()) == 10
        assert round(RndNoneObj(), None) == 11
        assert call_round_one(RndOneObj(), 2) == 20
        assert round(RndCallObj(), OneRnd()) == 20

        class DefA:
            def __call__(self):
                return 1

        class DefB:
            def __call__(self):
                return 2

        def use_def(app=DefA()):
            return app()

        use_def(app=DefB())
        """
    ).lstrip("\n")
    ns_a103: dict = {}
    exec(compile(a103_src, M, "exec", dont_inherit=True), ns_a103)
    idx_absent = _index(tmp_path / "a103", {M: a103_src})
    assert _uses(idx_absent, "RBoth.__lt__") == [(PROTOCOL, f"{M}::sort_both")]
    assert _uses(idx_absent, "ROnlyKey.__lt__") == []
    assert _uses(idx_absent, "K2.__call__") == [(CALL, f"{M}::sort_present")]
    assert _uses(idx_absent, "DictA.__call__") == [(CALL, f"{M}::use_d")]
    assert _uses(idx_absent, "DictB.__call__") == [(CALL, f"{M}::use_d")]
    assert _uses(idx_absent, "ZeroRnd.__call__") == [(CALL, f"{M}::RndZeroObj.__round__")]
    assert _uses(idx_absent, "ZeroNoneRnd.__call__") == [(CALL, f"{M}::RndNoneObj.__round__")]
    assert _uses(idx_absent, "OneRnd.__call__") == [(CALL, f"{M}::RndCallObj.__round__")]
    assert _uses(idx_absent, "UnusedRnd.__call__") == []
    assert _uses(idx_absent, "DefB.__call__") == [(CALL, f"{M}::use_def")]
    assert _uses(idx_absent, "DefA.__call__") == []

    # A1-04 / B5-03：统一 6 字段 Binding 保留变长多来源，且跨文件同行同列 p1/p2 汇合至同一调用点保留双文件 rel 来源。
    a_file = _p("core", "a.py")
    b_file = _p("core", "b.py")
    idx_var = _index(
        tmp_path / "a104",
        {
            _p("core", "__init__.py"): "",
            M: """
            from functools import partial
            from core.a import p1
            from core.b import p2

            def f(*args, **kw):
                return args, kw

            def run(flag):
                p = partial(f, 1, x=3) if flag else partial(f, 2, x=4)
                q = p1 if flag else p2
                return p(), q()
            """,
            a_file: """
            from functools import partial

            def g(*args, **kw):
                return args, kw

            p1 = partial(g, 1, x=3)
            """,
            b_file: """
            from functools import partial
            from core.a import g
            _pad = None


            p2 = partial(g, 2, x=4)
            """,
        },
    )
    f_calls = [r for r in idx_var.references[f"{M}::f"] if r.kind == CALL]
    assert len(f_calls) == 1 and f_calls[0].binding is not None
    assert len(f_calls[0].binding.var_positional) == 1 and len(f_calls[0].binding.var_positional[0].sources) == 2
    assert len(f_calls[0].binding.var_keyword) == 1 and len(f_calls[0].binding.var_keyword[0][1].sources) == 2
    g_calls = [r for r in idx_var.references[f"{a_file}::g"] if r.kind == CALL]
    assert len(g_calls) == 1 and g_calls[0].binding is not None
    pos_srcs = g_calls[0].binding.var_positional[0].sources
    kw_srcs = g_calls[0].binding.var_keyword[0][1].sources
    assert len({(s.expr.lineno, s.expr.col_offset) for s in pos_srcs}) == 1
    assert len({(s.expr.lineno, s.expr.col_offset) for s in kw_srcs}) == 1
    assert {s.rel for s in pos_srcs} == {a_file, b_file}
    assert {s.rel for s in kw_srcs} == {a_file, b_file}

    # A1-05：解包型 for / with type_comment 逐槽传播，保留空槽不左移。
    idx_tc = _index(
        tmp_path / "a105",
        {
            M: """
            class HFor:
                def __call__(self):
                    return 1

            class HForParen:
                def __call__(self):
                    return 2

            class HWith1:
                def run1(self):
                    return 3

            class HWith2:
                def run2(self):
                    return 4

            def run(rows, cm1, cm2):
                for i, cb in rows:  # type: int, HFor
                    cb()
                for j, cb2 in rows:  # type: (int, HForParen)
                    cb2()
                with cm1 as x, cm2 as y:  # type: HWith1, HWith2
                    x.run1()
                    y.run2()
            """
        },
    )
    assert _uses(idx_tc, "HFor.__call__") == [(CALL, f"{M}::run")]
    assert _uses(idx_tc, "HForParen.__call__") == [(CALL, f"{M}::run")]
    assert _uses(idx_tc, "HWith1.run1") == [(CALL, f"{M}::run")]
    assert _uses(idx_tc, "HWith2.run2") == [(CALL, f"{M}::run")]


def test_r4_a2_external_generic_bases_dynamic_members_and_explicit_super(tmp_path):
    # A2-01 / B5-01：Stream(Generic[T], IO[T])、SupportsAbs[T]、SupportsRound[T]、Dual(BoxA[T], BoxB[U])
    # 全部在真实 Python 3.8 中 exec 并逐类对账 __mro__；重复 Generic[T], Generic[T] 拒绝线性化。
    from tools.dead_code_usage.program import Program

    gen_root = tmp_path / "a201"
    gen_src = textwrap.dedent(
        """
        from typing import IO, Generic, SupportsAbs, SupportsRound, TypeVar

        T = TypeVar("T", str, bytes)
        U = TypeVar("U")

        class Stream(Generic[T], IO[T]):
            pass

        class AbsBox(Generic[T], SupportsAbs[T]):
            pass

        class RndBox(Generic[T], SupportsRound[T]):
            pass

        class BoxA(Generic[T]):
            pass

        class BoxB(Generic[U]):
            pass

        class Dual(BoxA[T], BoxB[U]):
            pass
        """
    ).lstrip("\n")
    ns_gen: dict = {}
    exec(compile(gen_src, M, "exec"), ns_gen)
    _write(gen_root, _p("core", "__init__.py"), "")
    _write(gen_root, M, gen_src)
    prog_gen = Program(str(gen_root), {}, [M])

    local_gen_names = {"Stream", "AbsBox", "RndBox", "BoxA", "BoxB", "Dual"}

    def _norm_mro(cls_obj):
        return [
            f"{M}::{base.__qualname__}"
            if base.__qualname__ in local_gen_names
            else f"{base.__module__}.{base.__qualname__}"
            for base in cls_obj.__mro__
        ]

    for cls_name in ("Stream", "AbsBox", "RndBox", "BoxA", "BoxB", "Dual"):
        assert list(prog_gen.classes[f"{M}::{cls_name}"].mros[0]) == _norm_mro(ns_gen[cls_name]), cls_name

    res_gen = scanner.scan(str(gen_root), mode="quick")
    assert res_gen["entries"] == []
    with pytest.raises(ValueError, match="无法线性化"):
        _index(
            tmp_path / "a201_dup",
            {
                M: """
                from typing import Generic, TypeVar

                T = TypeVar("T")

                class DupGen(Generic[T], Generic[T]):
                    pass
                """
            },
        )

    # A2-02：动态类属性、cached_property 实例覆盖、dataclass 继承 setter、跨类别名 self 绑定、跨类 setter、replace。
    idx_mem = _index(
        tmp_path / "a202",
        {
            M: """
            from dataclasses import dataclass, replace
            from functools import cached_property

            class J1:
                def __call__(self): return 1

            class J2:
                def __call__(self): return 2

            class J3:
                def __call__(self): return 3

            class J4:
                def __call__(self): return 4

            class J5:
                def __call__(self): return 5

            class J6:
                def __call__(self): return 6

            class Base1:
                cb = None

            class Child1(Base1):
                pass

            Child1.cb = J1()
            Child1().cb()

            class C2:
                @cached_property
                def job(self):
                    return None

            c2 = C2()
            c2.job = J2()
            c2.job()

            class Base3:
                @property
                def cb(self):
                    return self._cb

                @cb.setter
                def cb(self, v):
                    self._cb = v

            @dataclass
            class Child3(Base3):
                cb: object

            Child3(J3()).cb()

            class Base4:
                def run(self):
                    return self.job()

            class Child4(Base4):
                go = Base4.run

            c4 = Child4()
            c4.job = J4()
            c4.go()

            class Base5:
                @property
                def work(self):
                    return self._w

            class Child5(Base5):
                @Base5.work.setter
                def work(self, v):
                    self._w = v

            c5 = Child5()
            c5.work = J5()
            c5.work()

            @dataclass
            class D6:
                job: object

            replace(D6(None), job=J6()).job()
            """
        },
    )
    for name in ("J1", "J2", "J3", "J4", "J5", "J6"):
        assert any(r.kind == CALL for r in idx_mem.references.get(f"{M}::{name}.__call__", ())), name
    assert any(r.kind == "property" for r in idx_mem.references.get(f"{M}::Base5.work", ()))
    assert any(r.kind == "property" for r in idx_mem.references.get(f"{M}::Child5.work", ()))

    # A2-03：显式 2 参 super(B, self)（含菱形继承 C(B, D) -> D.run）精准定位且绝不漏入全仓模糊搜索。
    sup_root = tmp_path / "a203"
    _write(sup_root, _p("core", "__init__.py"), "")
    _write(
        sup_root,
        M,
        """
        class A:
            def run(self):
                return "A"

        class B(A):
            def run(self):
                return "B"

        class D(A):
            def run(self):
                return "D"

        class C(B, D):
            def run(self):
                return super(B, self).run()

        class Unrelated:
            def run(self):
                return "U"

        def entry():
            return C().run()
        """,
    )
    _funcs, edges = scanner._callgraph(str(sup_root))
    c_edges = [(e["to"], e["ambiguous"]) for e in edges if e["from"] == f"{M}::C.run"]
    assert (f"{M}::D.run", False) in c_edges
    assert all(dst != f"{M}::B.run" and dst != f"{M}::Unrelated.run" for dst, _amb in c_edges)
    scan_sup = scanner.scan(str(sup_root), mode="quick")
    dead_sup = {e["path"] for e in scan_sup["entries"] if e["kind"] == "suspect_dead"}
    assert f"{M}::B.run" in dead_sup
    assert f"{M}::D.run" not in dead_sup


def test_r4_a3_type_checking_eval_order_def_anchor_and_on_demand_free_vars(tmp_path):
    # A3-01：if TYPE_CHECKING 内推导式不触发 KeyError；if not t.TYPE_CHECKING 建索引且子类静态臂不遮蔽运行时方法。
    tc_root = tmp_path / "a301"
    _write(tc_root, _p("core", "__init__.py"), "")
    _write(
        tc_root,
        M,
        """
        import typing as t
        from typing import TYPE_CHECKING

        if not t.TYPE_CHECKING:
            def real_fn():
                return 1
        else:
            def stub_only():
                return 2

        class Base:
            def hook(self):
                return 10

        class Sub(Base):
            if TYPE_CHECKING:
                def hook(self):
                    return 20

        def run(xs):
            if TYPE_CHECKING:
                reveal_type([x for x in xs])
            return real_fn() + Sub().hook()

        run([1])
        """,
    )
    tc_funcs, tc_edges = scanner._callgraph(str(tc_root))
    # B5-04：先证 real_fn 确已进入函数索引表（排除漏索引空跑假绿），再断言存活与 Base.hook 确定边。
    assert f"{M}::real_fn" in tc_funcs
    assert f"{M}::stub_only" not in tc_funcs
    assert any(e["from"] == f"{M}::run" and e["to"] == f"{M}::Base.hook" and not e["ambiguous"] for e in tc_edges)
    res_tc = scanner.scan(str(tc_root), mode="quick")
    dead_tc = {e["path"] for e in res_tc["entries"]}
    assert f"{M}::real_fn" not in dead_tc
    assert f"{M}::Base.hook" not in dead_tc

    # A3-02：求值顺序 old((old := str)(1))、CachedBuffer(Buffer)、Alias=Old/New、len('abc') 不污染、
    # @register 多跳 del notify、wrapper() 与 old=str 双向顺序、闭包重绑 fn=str。
    a302_root = tmp_path / "a302"
    _write(a302_root, _p("core", "__init__.py"), "")
    _write(
        a302_root,
        M,
        """
        def old_eval(x):
            return x

        old_eval((old_eval := str)(1))

        class Buffer:
            def __len__(self):
                return 1

        class CachedBuffer(Buffer):
            pass

        Buffer = CachedBuffer
        len(Buffer())

        class OldAnn:
            def check(self):
                return 1

        class NewAnn:
            def check(self):
                return 2

        Alias = OldAnn

        def check_alias(x: Alias):
            return x.check()

        Alias = NewAnn

        def convert(x):
            return x

        stamp = len("abc")
        convert = str

        def run_convert():
            return convert(4)

        run_convert()

        def notify(name):
            return name

        def bridge(name):
            return notify(name)

        def register(fn):
            bridge(fn.__name__)
            return fn

        @register
        def job():
            pass

        del notify

        def live_before():
            return 1

        def wrap_before():
            return live_before()

        _r1 = wrap_before()
        live_before = str

        def dead_after():
            return 2

        def wrap_after():
            return dead_after()

        dead_after = str
        _r2 = wrap_after()

        def dead_closure_target():
            return 3

        def outer_closure():
            fn = dead_closure_target

            def inner():
                return fn()

            fn = str
            return inner()

        outer_closure()
        """,
    )
    _funcs, edges_a302 = scanner._callgraph(str(a302_root))
    assert any(
        e["from"] == f"{M}::check_alias" and e["to"] == f"{M}::OldAnn.check" and not e["ambiguous"] for e in edges_a302
    )
    assert not any(
        e["from"] == f"{M}::check_alias" and e["to"] == f"{M}::NewAnn.check" and not e["ambiguous"] for e in edges_a302
    )
    assert not any(
        e["from"] == f"{M}::outer_closure.<locals>.inner" and e["to"] == f"{M}::dead_closure_target" for e in edges_a302
    )
    res_a302 = scanner.scan(str(a302_root), mode="quick")
    dead_a302 = {e["path"] for e in res_a302["entries"] if e["kind"] == "suspect_dead"}
    for must_live in (
        f"{M}::old_eval",
        f"{M}::Buffer.__len__",
        f"{M}::notify",
        f"{M}::live_before",
    ):
        assert must_live not in dead_a302, must_live
    for must_dead in (f"{M}::convert", f"{M}::dead_after"):
        assert must_dead in dead_a302, must_dead


def test_r4_a4_source_ast_multiline_cn_fstring_nfkc_and_scip_disambiguation(tmp_path):
    # A4-01 / A4-02 / B5-05：中文多行拼接 f-string、真实全角 NFKC 属性名 widget.ｈｉｄｅ() 零崩溃且精确产出跨度；
    # SCIP 对重绑定 convert = str; convert(4) 与独立实例属性写 Widget().hide = str 零假证据，
    # 同时验证真实拼接 f-string 内 occurrence、全角调用 occurrence、生产限定名 @property 读写与独立 += aug occurrence。
    from tools.dead_code_usage.scip_usage import _collect_file_layout

    scip_file = _p("core", "scip_r4.py")
    src = textwrap.dedent(
        """
        def convert(x):
            return "unused"

        convert = str

        def caller():
            return convert(4)

        class Widget:
            def hide(self):
                return 9

            def fullwidth_only(self):
                return 7

            @property
            def level(self):
                return 1

            @level.setter
            def level(self, v):
                self._v = v

            @level.deleter
            def level(self):
                self._v = 0

        def update(widget: Widget):
            Widget().hide = str
            widget.level = 2
            del widget.level
            widget.level += 1
            a = widget.ｆｕｌｌｗｉｄｔｈ＿ｏｎｌｙ()
            y = 1
            return (f"开始{y}"
                    f"汉{widget.hide()}"
                    f"{a}")
        """
    ).lstrip("\n")
    ns_scip: dict = {}
    exec(compile(src, scip_file, "exec", dont_inherit=True), ns_scip)
    assert ns_scip["update"](ns_scip["Widget"]()) == "开始1汉97"
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(tmp_path, scip_file, src)
    layout = _collect_file_layout(str(tmp_path), scip_file, {})
    assert layout.ref_sites

    records = {
        f"{scip_file}::convert": FunctionRecord(f"{scip_file}::convert", scip_file, 1, 2, None, "convert"),
        f"{scip_file}::Widget.hide": FunctionRecord(f"{scip_file}::Widget.hide", scip_file, 10, 11, "Widget", "hide"),
        f"{scip_file}::Widget.fullwidth_only": FunctionRecord(
            f"{scip_file}::Widget.fullwidth_only", scip_file, 13, 14, "Widget", "fullwidth_only"
        ),
        f"{scip_file}::Widget.level": FunctionRecord(
            f"{scip_file}::Widget.level", scip_file, 17, 18, "Widget", "level"
        ),
        f"{scip_file}::Widget.level@21": FunctionRecord(
            f"{scip_file}::Widget.level@21", scip_file, 21, 22, "Widget", "level"
        ),
        f"{scip_file}::Widget.level@25": FunctionRecord(
            f"{scip_file}::Widget.level@25", scip_file, 25, 26, "Widget", "level"
        ),
    }
    sym_conv = "scip-python python aps deadbeef core/scip_r4/convert()."
    sym_hide = "scip-python python aps deadbeef core/scip_r4/Widget#hide()."
    sym_fw = "scip-python python aps deadbeef core/scip_r4/Widget#fullwidth_only()."
    sym_lvl = "scip-python python aps deadbeef core/scip_r4/Widget#level()."
    docs = [
        {
            "relative_path": scip_file,
            "occurrences": [
                {"symbol": sym_conv, "symbol_roles": 1, "range": _utf16_range(src, 1, "convert")},
                {"symbol": sym_conv, "symbol_roles": 0, "range": _utf16_range(src, 7, "convert")},
                {"symbol": sym_hide, "symbol_roles": 1, "range": _utf16_range(src, 10, "hide")},
                {"symbol": sym_hide, "symbol_roles": 0, "range": _utf16_range(src, 29, "hide")},
                {"symbol": sym_hide, "symbol_roles": 0, "range": _utf16_range(src, 36, "hide")},
                {"symbol": sym_fw, "symbol_roles": 1, "range": _utf16_range(src, 13, "fullwidth_only")},
                {"symbol": sym_fw, "symbol_roles": 0, "range": _utf16_range(src, 33, "ｆｕｌｌｗｉｄｔｈ＿ｏｎｌｙ")},
                {"symbol": sym_lvl, "symbol_roles": 1, "range": _utf16_range(src, 17, "level")},
                {"symbol": sym_lvl, "symbol_roles": 1, "range": _utf16_range(src, 21, "level")},
                {"symbol": sym_lvl, "symbol_roles": 1, "range": _utf16_range(src, 25, "level")},
                {"symbol": sym_lvl, "symbol_roles": 0, "range": _utf16_range(src, 30, "level")},
                {"symbol": sym_lvl, "symbol_roles": 0, "range": _utf16_range(src, 31, "level")},
                {"symbol": sym_lvl, "symbol_roles": 0, "range": _utf16_range(src, 32, "level")},
            ],
        }
    ]
    ev = collect_scip_usage(str(tmp_path), docs, records, CodeRoles(role_of, TEST))
    assert f"{scip_file}::convert" not in ev
    # 第 29 行独立实例属性写 Widget().hide = str 被过滤，仅第 36 行拼接中文 f-string 内 widget.hide() 留存真实证据。
    assert [(i.line, i.source_qual) for i in ev[f"{scip_file}::Widget.hide"]] == [(36, f"{scip_file}::update")]
    # 第 33 行全角 NFKC 属性调用精确命中。
    assert [(i.line, i.source_qual) for i in ev[f"{scip_file}::Widget.fullwidth_only"]] == [
        (33, f"{scip_file}::update")
    ]
    # 第 30 行 setter、第 31 行 deleter、第 32 行独立 += aug 同时触发 getter 与 setter。
    assert [(i.line, i.source_qual) for i in ev[f"{scip_file}::Widget.level"]] == [(32, f"{scip_file}::update")]
    assert [(i.line, i.source_qual) for i in ev[f"{scip_file}::Widget.level@21"]] == [
        (30, f"{scip_file}::update"),
        (32, f"{scip_file}::update"),
    ]
    assert [(i.line, i.source_qual) for i in ev[f"{scip_file}::Widget.level@25"]] == [(31, f"{scip_file}::update")]


def test_r5_cluster1_star_tuple_varargs_recv_dict_methods_bottom_escaping_and_control_flow(tmp_path):
    # A5-1.1..A5-1.9：(*args,) 空元组与直接传参等价、纯 *args 方法接收者、字典 get/pop/setdefault/update/popitem
    # 星号解包、format/deepcopy 精确 1 参、BOTTOM 零抢跑定义顺序全排列一致、多接收者弱更新、逃逸字典增量同步、
    # IfExp / BoolOp 短路与循环回边不动点（全部正例真实 exec 验证）。
    import itertools

    # A5-1.1 & A5-1.2 & A5-1.3 & A5-1.4 & A5-1.6 & A5-1.7 & A5-1.8 & A5-1.9
    src = textwrap.dedent(
        """
        import copy

        class EmptyTupTarget:
            def __call__(self):
                return 1

        class StarRecvTarget:
            def __call__(self):
                return 2

            def go(*args):
                return args[0]()

        class PopKey:
            def __hash__(self):
                return 1

        class PopVal:
            def __call__(self):
                return 3

        class PopDflt:
            def __call__(self):
                return 4

        class FmtUnused:
            def __call__(self):
                return 99

        class FmtObj:
            def __format__(self, spec=FmtUnused()):
                return spec() if callable(spec) else "ok"

        class DeepObj:
            def __deepcopy__(self, memo=FmtUnused()):
                return memo() if callable(memo) else self

        class WeakKeep:
            def __call__(self):
                return 5

        class WeakNew:
            def __call__(self):
                return 6

        class EscAdded:
            def __call__(self):
                return 7

        class LoopThird:
            def __call__(self):
                return 8

        class ShortA:
            def __call__(self):
                return 9

        class ShortB:
            def __call__(self):
                return 10

        def relay_empty(*args):
            params = (*args,)
            return use_empty(*params)

        def use_empty(fn=EmptyTupTarget()):
            return fn()

        def run_dict_star(args_get, args_pop):
            d = {"k": PopVal()}
            r1 = d.get(*args_get)()
            d2 = {PopKey(): PopVal()}
            k_item, v_item = d2.popitem()
            d3 = {}
            r2 = d3.pop(*args_pop)()
            return r1 + v_item() + r2

        class Holder:
            pass

        def use_holder(h):
            return h.d["k"]()

        def run_all(flag):
            a = relay_empty()
            b = StarRecvTarget().go()
            c = run_dict_star(("k",), ("missing", PopDflt()))
            _f1 = format(FmtObj())
            _f2 = f"{FmtObj()}"
            _dc = copy.deepcopy(DeepObj())
            kw = {"k": WeakKeep()}
            (kw if flag else {}).update(k=WeakNew())
            d_weak = kw["k"]()
            h = Holder()
            esc = {"k": WeakKeep()}
            h.d = esc
            esc.update(k=EscAdded())
            e_esc = use_holder(h)
            x, y, z = WeakKeep(), WeakNew(), LoopThird()
            acc = 0
            for i in [0, 1, 2]:
                acc += x()
                x, y = y, z
            s = ShortA()
            _ = flag and (s := ShortB())
            return a + b + c + d_weak + e_esc + acc + s()

        assert run_all(True) > 0
        assert run_all(False) > 0
        """
    ).lstrip("\n")
    ns: dict = {}
    exec(compile(src, M, "exec", dont_inherit=True), ns)
    idx = _index(tmp_path / "r5_c1", {M: src})
    for live in (
        "EmptyTupTarget.__call__",
        "StarRecvTarget.__call__",
        "PopKey.__hash__",
        "PopVal.__call__",
        "PopDflt.__call__",
        "WeakKeep.__call__",
        "WeakNew.__call__",
        "EscAdded.__call__",
        "LoopThird.__call__",
        "ShortA.__call__",
        "ShortB.__call__",
    ):
        assert _uses(idx, live), live
    # B6-03：精确核对 get / popitem / pop 各自调用行
    src_lines = src.splitlines()
    get_line = next(i for i, ln in enumerate(src_lines, 1) if "d.get(*args_get)()" in ln)
    popitem_call_line = next(i for i, ln in enumerate(src_lines, 1) if "v_item()" in ln)
    pop_line = next(i for i, ln in enumerate(src_lines, 1) if "d3.pop(*args_pop)()" in ln)
    assert {r.line for r in idx.references[f"{M}::PopVal.__call__"] if r.kind == CALL} == {get_line, popitem_call_line}
    assert {r.line for r in idx.references[f"{M}::PopDflt.__call__"] if r.kind == CALL} == {pop_line}
    # B6-04：弱更新 kw["k"]() 同一行号同时命中 WeakKeep 与 WeakNew
    weak_line = next(i for i, ln in enumerate(src_lines, 1) if 'd_weak = kw["k"]()' in ln)
    assert any(r.kind == CALL and r.line == weak_line for r in idx.references[f"{M}::WeakKeep.__call__"])
    assert any(r.kind == CALL and r.line == weak_line for r in idx.references[f"{M}::WeakNew.__call__"])
    # B6-06：正断言 2 次 FmtObj.__format__ 与 1 次 DeepObj.__deepcopy__ PROTOCOL 调用
    f1_line = next(i for i, ln in enumerate(src_lines, 1) if "_f1 = format(FmtObj())" in ln)
    f2_line = next(i for i, ln in enumerate(src_lines, 1) if '_f2 = f"{FmtObj()}"' in ln)
    dc_line = next(i for i, ln in enumerate(src_lines, 1) if "_dc = copy.deepcopy(DeepObj())" in ln)
    assert {r.line for r in idx.references[f"{M}::FmtObj.__format__"] if r.kind == PROTOCOL} == {f1_line, f2_line}
    assert {r.line for r in idx.references[f"{M}::DeepObj.__deepcopy__"] if r.kind == PROTOCOL} == {dc_line}
    assert _uses(idx, "FmtUnused.__call__") == []

    # A5-1.5 / B6-05：setdefault / update 遇 BOTTOM 零抢跑，全部 6 种函数定义排列均分别断言 relay 与 use 两条 CALL。
    blocks = {
        "opts": 'def opts():\n    return {"k": B()}\n',
        "use": "def use(k):\n    return k()\n",
        "relay": (
            "def relay(**kw):\n"
            '    v = kw.setdefault("k", A())\n'
            '    d = {"k": A()}\n'
            "    d.update(opts())\n"
            "    return v() + use(**d)\n"
        ),
    }
    for perm in itertools.permutations(["opts", "use", "relay"]):
        code = (
            "class A:\n    def __call__(self):\n        return 1\n"
            "class B:\n    def __call__(self):\n        return 2\n"
            + "".join(blocks[k] for k in perm)
            + "assert relay(k=B()) == 4\n"
        )
        ns_p: dict = {}
        exec(compile(code, M, "exec"), ns_p)
        idx_p = _index(tmp_path / ("r5_a15_" + "_".join(perm)), {M: code})
        assert set(_uses(idx_p, "B.__call__")) == {(CALL, f"{M}::relay"), (CALL, f"{M}::use")}, perm
        assert _uses(idx_p, "A.__call__") == [], perm


def test_r5_cluster2_generic_ctor_multibase_descriptor_dataclass_and_super_star(tmp_path):
    # A5-2.1..A5-2.5：泛型下标构造 Box[int]()、分支多候选基类独立 C3、跨类 X.sm / X.cm 重绑、
    # 动态类属性含 owner 及 super().cb()、@dataclass field() 去类属性/空值触发 setter/InitVar/replace、
    # 星号 super(*(Y, self)) 与继承方法真实接收者 super(Y, self).run()（全部真实 exec 验证）。
    root = tmp_path / "r5_c2"
    src = textwrap.dedent(
        """
        from dataclasses import InitVar, dataclass, field, replace
        from typing import Generic, TypeVar

        T = TypeVar("T")

        class Box(Generic[T]):
            def run(self):
                return 1

        class BaseA:
            def ping(self):
                return 2

        class BaseB:
            def ping(self):
                return 3

        flag = True
        DynBase = BaseA if flag else BaseB

        class SubDyn(DynBase):
            pass

        class CrossStatic:
            @staticmethod
            def sm(self):
                return self.hit()

            @classmethod
            def cm(cls):
                return cls.cls_hit()

            @staticmethod
            def cls_hit():
                return 4

        class CrossDst:
            go_sm = CrossStatic.sm
            go_cm = CrossStatic.cm

            def hit(self):
                return 5

            @staticmethod
            def cls_hit():
                return 99

        class DynOwner:
            def cb(self):
                return 0

        class DynSub(DynOwner):
            def call_super(self):
                return super().cb()

        class DynCallable:
            def __call__(self):
                return 6

        DynOwner.cb = DynCallable()

        class PropBase:
            @property
            def n(self):
                return self._n

            @n.setter
            def n(self, v):
                self._n = v

            @property
            def keep(self):
                return self._keep

            @keep.setter
            def keep(self, v):
                self._keep = v

        class InitHook:
            def __call__(self):
                return 7

        class ReplaceKeep:
            def __call__(self):
                return 8

        @dataclass
        class ChildDC(PropBase):
            n: int = field()
            keep: object = field()
            hook: InitVar[object] = None

            def __post_init__(self, hook):
                if hook is not None:
                    hook()

        class SupX:
            def run(self):
                return 100

        class SupY(SupX):
            def go(self):
                return super(SupY, self).run()

            def go_star(self):
                return super(*(SupY, self)).run()

        class SupZ(SupX):
            def run(self):
                return 10

        class SupC(SupY, SupZ):
            pass

        def main():
            r1 = Box[int]().run()
            r2 = SubDyn().ping()
            r3 = CrossDst().go_sm() + CrossDst().go_cm()
            r4 = DynSub().call_super() + DynOwner().cb()
            dc = ChildDC(9, keep=ReplaceKeep(), hook=InitHook())
            dc2 = replace(dc, n=10)
            r5 = dc2.keep()
            r6 = SupC().go() + SupC().go_star()
            return r1 + r2 + r3 + r4 + r5 + r6

        assert main() > 0
        """
    ).lstrip("\n")
    ns: dict = {}
    exec(compile(src, M, "exec", dont_inherit=True), ns)
    _write(root, _p("core", "__init__.py"), "")
    _write(root, M, src)
    idx = _index(tmp_path / "r5_c2_idx", {M: src})
    for live in (
        "Box.run",
        "BaseA.ping",
        "BaseB.ping",
        "CrossDst.hit",
        "CrossStatic.cls_hit",
        "DynCallable.__call__",
        "InitHook.__call__",
        "ReplaceKeep.__call__",
        "SupZ.run",
    ):
        assert _uses(idx, live), live
    assert _uses(idx, "CrossDst.cls_hit") == []
    # B6-07：精确核对 SupY.go、SupY.go_star 与 DynSub.call_super 各自 source_qual
    assert set(_uses(idx, "SupZ.run")) == {(CALL, f"{M}::SupY.go"), (CALL, f"{M}::SupY.go_star")}
    assert set(_uses(idx, "DynCallable.__call__")) == {(CALL, f"{M}::DynSub.call_super"), (CALL, f"{M}::main")}
    # B6-08：replace(dc, n=10) 区分 getter / setter，验证触发 n setter 与 keep getter，绝不误读被覆盖的 n getter
    from tools.dead_code_usage.model import PROPERTY, records_from_functions
    from tools.dead_code_usage.reference_index import build_reference_index
    from tools.path_roles import TEST, role_of

    _funcs, edges = scanner._callgraph(str(root))
    idx_rec = build_reference_index(
        str(root), records_from_functions(_funcs), [_p("core", "__init__.py"), M], CodeRoles(role_of, TEST)
    )
    src_lines = src.splitlines()
    n_setter_line = next(i for i, ln in enumerate(src_lines, 1) if "@n.setter" in ln) + 1
    keep_setter_line = next(i for i, ln in enumerate(src_lines, 1) if "@keep.setter" in ln) + 1
    ctor_line = next(i for i, ln in enumerate(src_lines, 1) if "dc = ChildDC(" in ln)
    replace_line = next(i for i, ln in enumerate(src_lines, 1) if "dc2 = replace(dc, n=10)" in ln)
    read_keep_line = next(i for i, ln in enumerate(src_lines, 1) if "r5 = dc2.keep()" in ln)
    assert [r for r in idx_rec.references.get(f"{M}::PropBase.n", ()) if r.kind == PROPERTY] == []
    assert {r.line for r in idx_rec.references[f"{M}::PropBase.n@{n_setter_line}"] if r.kind == PROPERTY} == {
        ctor_line,
        replace_line,
    }
    assert {r.line for r in idx_rec.references[f"{M}::PropBase.keep"] if r.kind == PROPERTY} == {
        replace_line,
        read_keep_line,
    }
    assert {r.line for r in idx_rec.references[f"{M}::PropBase.keep@{keep_setter_line}"] if r.kind == PROPERTY} == {
        ctor_line,
        replace_line,
    }
    assert any(e["from"] == f"{M}::SupY.go" and e["to"] == f"{M}::SupZ.run" and not e["ambiguous"] for e in edges)
    assert not any(e["from"] == f"{M}::SupY.go" and e["to"] == f"{M}::SupX.run" for e in edges)


def test_r5_cluster3_and_4_scopes_redef_class_fallback_exports_lazy_and_try_finally(tmp_path):
    # A5-3.1..A5-3.9 & A5-4.1..A5-4.4：推导式逃逸闭包、重名类 V(Base)、类体 TYPE_CHECKING 回退模块作用域、
    # from m import x 与 m.x 等价、@partial 装饰器、map/filter/双参 iter 惰性消费、纯检查内置 callable 不误触发、
    # try/finally 正常后继隔离与 try: return task finally: old = str、嵌套 def_snapshots 祖先环境、f"{n:=5}"/"\{n}"。
    from tools.dead_code_usage.scip_usage import _collect_file_layout

    root = tmp_path / "r5_c34"
    a_file = _p("core", "exp_a.py")
    a_src = textwrap.dedent(
        """
        class OldExp:
            def __call__(self):
                return 1

        class NewExp:
            def __call__(self):
                return 2

        val = OldExp()
        val = NewExp()
        """
    ).lstrip("\n")
    m_src = textwrap.dedent(
        """
        from functools import partial
        from typing import TYPE_CHECKING
        from core.exp_a import val as imp_val
        import core.exp_a as exp_mod

        class CompItem:
            def __call__(self):
                return 1

        def comp_escape():
            fns = [lambda: x() for x in [CompItem()]]
            return fns[0]()

        class V:
            def old_m(self):
                return 2

        BaseV = V

        class V(BaseV):
            def new_m(self):
                return self.old_m()

        def mod_make():
            return 3

        def outer_fn():
            def mod_make():
                return 99

            class ClsFallback:
                if TYPE_CHECKING:
                    mod_make: dict
                else:
                    data = mod_make()

            return ClsFallback.data

        class DecTarget:
            def __call__(self):
                return 4

        def reg(tag, fn):
            return fn

        @partial(reg, "boot")
        def boot_job():
            return DecTarget()()

        class LazyLive:
            def __call__(self):
                return 5

        class LazyDead:
            def __call__(self):
                return 6

        def run_lazy():
            def live_cb(x):
                return x()

            def dead_cb(x):
                return x()

            _unused = map(dead_cb, [LazyDead()])
            _empty = list(map(dead_cb, []))
            old_lazy = LazyDead

            def closure_cb(x):
                return old_lazy()()

            it_c = map(closure_cb, [1])
            old_lazy = LazyLive
            it = map(live_cb, [LazyLive()])
            return list(it) + list(it_c)

        class OldCheckCallable:
            def __call__(self):
                return 7

        def old_check():
            return 70

        def check_callable():
            old = OldCheckCallable()
            old_fn = old_check

            def task():
                return old() + old_fn()

            assert callable(task)
            old = str
            old_fn = str
            return task()

        class OldTryCallable:
            def __call__(self):
                return 8

        def try_normal():
            old = OldTryCallable()
            try:
                old = str
            finally:
                _x = 1
            return old(42)

        def try_return_closure():
            old = OldTryCallable()

            def task():
                return old()

            try:
                return task
            finally:
                old = str

        def fstring_edge(n):
            return f"{n:=5}" + rf"\\{n}"

        def main():
            return (
                comp_escape(),
                V().new_m(),
                outer_fn(),
                imp_val(),
                exp_mod.val(),
                boot_job(),
                run_lazy(),
                check_callable(),
                try_normal(),
                try_return_closure()(),
                fstring_edge(7),
            )

        main()
        """
    ).lstrip("\n")
    _write(root, _p("core", "__init__.py"), "")
    _write(root, a_file, a_src)
    _write(root, M, m_src)

    # 校验 _collect_file_layout 对 f"{n:=5}" 与 f"\{n}" 零崩溃
    layout = _collect_file_layout(str(root), M, {})
    assert layout.ref_sites

    # 校验 AST 引用索引（含 B6-09 / B6-10 / B6-11 精确断言）
    idx = _index(tmp_path / "r5_c34_idx", {_p("core", "__init__.py"): "", a_file: a_src, M: m_src})
    assert _uses(idx, "CompItem.__call__")
    assert _uses(idx, "V.old_m")
    assert _uses(idx, "mod_make")
    m_lines = m_src.splitlines()
    imp_val_line = next(i for i, ln in enumerate(m_lines, 1) if "imp_val()," in ln)
    exp_val_line = next(i for i, ln in enumerate(m_lines, 1) if "exp_mod.val()," in ln)
    assert {r.line for r in idx.references[f"{a_file}::NewExp.__call__"] if r.kind == CALL} == {
        imp_val_line,
        exp_val_line,
    }
    assert _uses(idx, "OldExp.__call__", a_file) == []
    assert _uses(idx, "DecTarget.__call__")
    assert any(kind == CALL for kind, _src in _uses(idx, "reg"))
    assert any(kind == CALL for kind, _src in _uses(idx, "run_lazy.<locals>.closure_cb"))
    assert any(kind == CALL for kind, _src in _uses(idx, "run_lazy.<locals>.live_cb"))
    assert all(kind != CALL for kind, _src in _uses(idx, "run_lazy.<locals>.dead_cb"))
    assert _uses(idx, "LazyLive.__call__")
    assert _uses(idx, "LazyDead.__call__") == []
    assert _uses(idx, "OldCheckCallable.__call__") == []
    assert _uses(idx, "OldTryCallable.__call__") == []
    assert all(kind != CALL for kind, _src in _uses(idx, "old_check"))

    # 校验调用图与全链死代码扫描
    _cg_funcs, cg_edges = scanner._callgraph(str(root))
    assert not any(e["to"] == f"{M}::old_check" for e in cg_edges)
    res = scanner.scan(str(root), mode="quick")
    dead = {e["path"] for e in res["entries"] if e["kind"] == "suspect_dead"}
    assert f"{M}::OldCheckCallable.__call__" in dead
    assert f"{M}::OldTryCallable.__call__" in dead
    assert f"{M}::mod_make" not in dead
    assert f"{M}::LazyDead.__call__" in dead
    assert f"{M}::LazyLive.__call__" not in dead


def test_r6_containers_loops_try_finally_and_higher_order_chains(tmp_path):
    # A6-01 / A6-02 / A6-03 / A6-04 / A6-10：
    # 推导式字典摘要、d.update(*args) BOTTOM 6 排列 + 空 args=[]、逃逸字典 clear() 键集分离、
    # 绑定容器方法 read=d.get 与多候选 partial(d.update)、MapT.get(*args) 不误哈希默认值、
    # for 耗尽出口保留循环体改写、循环内推进惰性 map、while True 不可达剪枝、
    # try 逐语句异常累计与 finally 覆写 return、reduce / filter __bool__ / 惰性 enumerate+zip / sorted(map, key)。
    import itertools

    src = textwrap.dedent(
        """
        from functools import partial, reduce
        from typing import Dict

        class CompA:
            def __call__(self):
                return 1

        class CompB:
            def __call__(self):
                return 2

        class BoundA:
            def __call__(self):
                return 3

        class BoundB:
            def __call__(self):
                return 4

        class BoundC:
            def __call__(self):
                return 5

        class BadHash:
            def __hash__(self):
                return 1

        class ForKeep:
            def __call__(self):
                return 6

        class ForOverwritten:
            def __call__(self):
                return 7

        class TryUndo:
            def __call__(self):
                return 8

        class RetOverridden:
            def __call__(self):
                return 9

        class RetFinal:
            def __call__(self):
                return 10

        class ClearDead:
            def __call__(self):
                return 11

        class ClearLive:
            def __call__(self):
                return 12

        class TwiceFn:
            def __call__(self, x):
                return x * 2

        class AddFn:
            def __call__(self, a, b):
                return a + b

        class ReduceUnused:
            def __call__(self, a, b):
                return a + b

        class Verdict:
            def __bool__(self):
                return True

        class FilterPred:
            def __call__(self, x):
                return Verdict()

        class LoopMapA:
            def __call__(self, x):
                return x

        class LoopMapB:
            def __call__(self, x):
                return x

        class EnumDead:
            def __call__(self, x):
                return x

        class EnumLive:
            def __call__(self, x):
                return x

        class WhileLive:
            def __call__(self):
                return 13

        class WhileDead:
            def __call__(self):
                return 14

        class EmptyUpdateKeep:
            def __call__(self):
                return 15

        def dump(d):
            return len(d)

        def map_get_star(d: Dict[str, int]):
            args = ("k", BadHash())
            return d.get(*args)

        def bump_sorted(x):
            return x + 1

        def key_sorted(x):
            return -x

        def try_fn(raw):
            undo = None
            try:
                undo = TryUndo()
                int(raw)
                undo = None
            except ValueError:
                if undo is not None:
                    return undo()
            return 0

        def finally_ret():
            try:
                return RetOverridden()
            finally:
                return RetFinal()

        def while_forever():
            while True:
                return WhileLive()
            else:
                WhileDead()()
            WhileDead()()

        def main(flag):
            rows = [{"k": CompA()} for _ in range(2)]
            rows[0]["k"] = CompB()
            r1 = rows[1]["k"]()

            d = {"k": BoundA()}
            read = d.get
            r2 = read("k")()
            e = {"k": BoundC()}
            (partial(d.update, k=BoundB()) if flag else partial(e.update, k=BoundB()))()
            r3 = d["k"]() + e["k"]()

            args_empty = []
            d_keep = {"k": EmptyUpdateKeep()}
            d_keep.update(*args_empty)
            r4 = d_keep["k"]()

            esc = {ClearDead(): 1}
            dump(esc)
            esc.clear()
            esc[ClearLive()] = 2
            r5 = sum(k() for k in esc)

            for job in [ForOverwritten()]:
                job = ForKeep()
            r6 = job()

            fn_m = LoopMapB()
            it_m = map(lambda x: fn_m(x), [1, 2])
            for _ in it_m:
                fn_m = LoopMapA()

            _u1 = enumerate(map(EnumDead(), [1]))
            _u2 = zip(map(EnumDead(), [1]), [2])
            _e_live = list(enumerate(map(EnumLive(), [1])))
            _f_live = list(filter(FilterPred(), [1]))
            _red = reduce(AddFn(), map(TwiceFn(), [1, 2]))
            _red1 = reduce(ReduceUnused(), (1,))
            _red0 = reduce(ReduceUnused(), [], 0)
            _srt = sorted(map(bump_sorted, [1, 2]), key=key_sorted)

            return (
                r1
                + r2
                + r3
                + r4
                + r5
                + r6
                + try_fn("bad")
                + finally_ret()()
                + while_forever()()
                + _red
                + _red1
                + _red0
                + len(_e_live)
                + len(_f_live)
                + len(_srt)
            )

        assert main(True) > 0
        assert main(False) > 0
        """
    ).lstrip("\n")
    ns: dict = {}
    exec(compile(src, M, "exec", dont_inherit=True), ns)
    root = tmp_path / "r6_c1"
    _write(root, _p("core", "__init__.py"), "")
    _write(root, M, src)
    idx = _index(tmp_path / "r6_c1_idx", {M: src})
    for live in (
        "CompA.__call__",
        "CompB.__call__",
        "BoundA.__call__",
        "BoundB.__call__",
        "BoundC.__call__",
        "EmptyUpdateKeep.__call__",
        "ClearLive.__call__",
        "ForKeep.__call__",
        "LoopMapA.__call__",
        "LoopMapB.__call__",
        "EnumLive.__call__",
        "Verdict.__bool__",
        "TwiceFn.__call__",
        "AddFn.__call__",
        "TryUndo.__call__",
        "RetFinal.__call__",
        "WhileLive.__call__",
        "bump_sorted",
        "key_sorted",
    ):
        assert _uses(idx, live), live
    for dead_sym in (
        "BadHash.__hash__",
        "ClearDead.__call__",
        "ForOverwritten.__call__",
        "EnumDead.__call__",
        "ReduceUnused.__call__",
        "RetOverridden.__call__",
        "WhileDead.__call__",
    ):
        assert _uses(idx, dead_sym) == [], dead_sym

    # B7-01：精确核对 read = d.get 与 d["k"]() 两处独立调用行
    src_lines = src.splitlines()
    line_bound_get = src_lines.index('    r2 = read("k")()') + 1
    line_bound_sub = src_lines.index('    r3 = d["k"]() + e["k"]()') + 1
    assert {ref.line for ref in idx.references[f"{M}::BoundA.__call__"] if ref.kind == CALL} == {
        line_bound_get,
        line_bound_sub,
    }

    _funcs, edges = scanner._callgraph(str(root))
    edge_pairs = {(e["from"], e["to"]) for e in edges}
    assert (f"{M}::main", f"{M}::bump_sorted") in edge_pairs
    assert (f"{M}::main", f"{M}::key_sorted") in edge_pairs
    assert not any(e["from"] == f"{M}::while_forever" and "WhileDead" in e["to"] for e in edges)

    # A6-01：d.update(*args) 6 种定义顺序全排列一致
    blocks = {
        "mk": 'def mk():\n    return ({"k": B()},)\n',
        "use": "def use(k):\n    return k()\n",
        "relay": 'def relay():\n    d = {"k": A()}\n    d.update(*mk())\n    return use(**d)\n',
    }
    for perm in itertools.permutations(["mk", "use", "relay"]):
        code = (
            "class A:\n    def __call__(self):\n        return 1\n"
            "class B:\n    def __call__(self):\n        return 2\n"
            + "".join(blocks[k] for k in perm)
            + "assert relay() == 2\n"
        )
        exec(compile(code, M, "exec"), {})
        idx_p = _index(tmp_path / ("r6_upd_" + "_".join(perm)), {M: code})
        assert _uses(idx_p, "B.__call__"), perm
        assert _uses(idx_p, "A.__call__") == [], perm


def test_r6_classes_dataclasses_unbound_methods_and_sibling_scripts(tmp_path):
    # A6-05 / A6-06 / A6-07 / A6-13 / A6-14：
    # 内联 IfExp 基类、跨文件类成员别名双向文件名顺序、@dataclass init=False 工厂触发 setter 与
    # Job(Other()) 显式覆盖不触发 Hook.fire（双引擎同步）、未绑定 Y.go(self) 首实参接收者、
    # 非包兄弟脚本导入（及包目录 logging.py 反对照）。
    for f_dst, f_src in [(_p("core", "a.py"), _p("core", "z.py")), (_p("core", "z.py"), _p("core", "a.py"))]:
        src_mod = f_src[:-3].replace("/", ".")
        idx_alias = _index(
            tmp_path / ("r6_alias_" + f_dst.replace("/", "_")),
            {
                _p("core", "__init__.py"): "",
                f_src: """
                    class X:
                        def run(self):
                            return self.ping()
                """,
                f_dst: f"""
                    from {src_mod} import X

                    class Y:
                        go = X.run

                        def ping(self):
                            return 1

                    assert Y().go() == 1
                """,
            },
        )
        assert _uses(idx_alias, "Y.ping", f_dst), (f_dst, f_src)

    src = textwrap.dedent(
        """
        from dataclasses import dataclass, field

        flag = True

        class IfA:
            def hit(self):
                return 1

        class IfB:
            def hit(self):
                return 2

        class IfSub(IfA if flag else IfB):
            pass

        class SetterHit:
            def __call__(self):
                return 3

        class BaseProp:
            @property
            def items(self):
                return self._items

            @items.setter
            def items(self, v):
                SetterHit()()
                self._items = v

        @dataclass
        class InitFalseSub(BaseProp):
            items: list = field(init=False, default_factory=list)

        class Hook:
            def fire(self):
                return 99

        class Other:
            def fire(self):
                return 4

        @dataclass
        class Job:
            hook: object = field(default_factory=Hook)

        class UX:
            def run(self):
                return 100

        class UY(UX):
            def go(self):
                return super(UY, self).run()

        class UZ(UX):
            def run(self):
                return 5

        class UC(UY, UZ):
            def kick(self):
                return UY.go(self)

        def main():
            InitFalseSub()
            return IfSub().hit() + Job(Other()).hook.fire() + UC().kick()

        assert main() > 0
        """
    ).lstrip("\n")
    exec(compile(src, M, "exec", dont_inherit=True), {})
    root = tmp_path / "r6_c2"
    _write(root, _p("core", "__init__.py"), "")
    _write(root, M, src)
    idx = _index(tmp_path / "r6_c2_idx", {M: src})
    for live in ("IfA.hit", "IfB.hit", "SetterHit.__call__", "Other.fire", "UZ.run"):
        assert _uses(idx, live), live
    assert _uses(idx, "Hook.fire") == []

    _funcs, edges = scanner._callgraph(str(root))
    assert any(e["from"] == f"{M}::UY.go" and e["to"] == f"{M}::UZ.run" and not e["ambiguous"] for e in edges)
    assert not any(e["from"] == f"{M}::UY.go" and e["to"] == f"{M}::UX.run" for e in edges)
    assert any(e["from"] == f"{M}::main" and e["to"] == f"{M}::Other.fire" for e in edges)
    assert not any(e["from"] == f"{M}::main" and e["to"] == f"{M}::Hook.fire" for e in edges)
    res_c2 = scanner.scan(str(root), mode="quick")
    dead_c2 = {e["path"] for e in res_c2["entries"] if e["kind"] == "suspect_dead"}
    assert f"{M}::Hook.fire" in dead_c2 and f"{M}::Other.fire" not in dead_c2
    assert f"{M}::UX.run" in dead_c2

    # A6-14 / B7-02：非包脚本目录兄弟导入命中，且包内同名模块与同名函数 getLogger 不误撞标准库
    sib_root = tmp_path / "r6_sib"
    _write(sib_root, _p("scripts", "helper.py"), "def total():\n    return 1\n")
    _write(sib_root, _p("scripts", "main.py"), "from helper import total\n\nassert total() == 1\n")
    _write(sib_root, _p("core", "__init__.py"), "")
    _write(sib_root, _p("core", "logging.py"), "def getLogger(name=None):\n    return 1\n")
    _write(sib_root, _p("core", "use_std.py"), "import logging\n\ndef ok():\n    return logging.getLogger('x')\nok()\n")
    res_sib = scanner.scan(str(sib_root), mode="quick")
    dead_sib = {e["path"] for e in res_sib["entries"] if e["kind"] == "suspect_dead"}
    assert _p("scripts", "helper.py") + "::total" not in dead_sib
    assert _p("core", "logging.py") + "::getLogger" in dead_sib


def test_r6_closures_sync_callbacks_nonlocal_eager_annotations_and_callable(tmp_path):
    # A6-08 / A6-09 / A6-11 / A6-12：
    # 多跳 relay->invoke->cb、box.job=job 同步回调槽零跨域投递、nonlocal 写回与短路防强写、
    # 内嵌类体 LOAD_NAME 模块回退、callable() 不触发逃逸与默认参数、嵌套 def 即时注解前后重绑双向精准。
    src = textwrap.dedent(
        """
        class RelayA:
            def __call__(self):
                return 1

        class RelayDead:
            def __call__(self):
                return 99

        def invoke(fn):
            return fn()

        def relay(cb):
            return invoke(cb)

        def run_relay():
            x = RelayA()

            def job():
                return x()

            r = relay(job)
            x = RelayDead()
            return r

        class BoxA:
            def __call__(self):
                return 2

        class BoxDead:
            def __call__(self):
                return 98

        class Box:
            pass

        def run_box(b):
            return b.job()

        def test_box():
            x = BoxA()

            def job():
                return x()

            box = Box()
            box.job = job
            r = run_box(box)
            x = BoxDead()
            return r

        class NlA:
            def __call__(self):
                return 3

        class NlB:
            def __call__(self):
                return 4

        class NlDead:
            def __call__(self):
                return 97

        def run_nonlocal(flag):
            x = None

            def prepare():
                nonlocal x
                x = NlA()

            def never():
                nonlocal x
                x = NlDead()

            prepare()
            r1 = x()
            y = NlB()

            def set_y():
                nonlocal y
                y = NlA()

            _ = flag and set_y()
            return r1 + y()

        class FallbackA:
            def __call__(self):
                return 5

        class FallbackDead:
            def __call__(self):
                return 96

        def timeout():
            return FallbackA()

        def settings():
            class Config:
                timeout = timeout()
                val = timeout()

            return Config.val

        _r_set = settings()
        timeout = lambda: FallbackDead()

        class CallDead:
            def __call__(self):
                return 95

        class TopDefDead:
            def __call__(self):
                return 94

        def top_fn(x=TopDefDead()):
            return x()

        def test_callable():
            def job():
                return x()

            assert callable(job)
            assert callable(top_fn)
            x = CallDead()

        assert run_relay() + test_box() + run_nonlocal(True) + run_nonlocal(False) + _r_set > 0
        test_callable()
        """
    ).lstrip("\n")
    exec(compile(src, M, "exec", dont_inherit=True), {})
    idx = _index(tmp_path / "r6_c3", {M: src})
    for live in ("RelayA.__call__", "BoxA.__call__", "NlA.__call__", "NlB.__call__", "FallbackA.__call__", "top_fn"):
        assert _uses(idx, live), live
    for dead_sym in (
        "RelayDead.__call__",
        "BoxDead.__call__",
        "NlDead.__call__",
        "FallbackDead.__call__",
        "CallDead.__call__",
        "TopDefDead.__call__",
    ):
        assert _uses(idx, dead_sym) == [], dead_sym

    # B7-03：精确核对直接写 r1 = x() 与短路写 return r1 + y() 两处 NlA.__call__ 调用行
    src_lines = src.splitlines()
    line_nl_direct = src_lines.index("    r1 = x()") + 1
    line_nl_short = src_lines.index("    return r1 + y()") + 1
    assert {ref.line for ref in idx.references[f"{M}::NlA.__call__"] if ref.kind == CALL} == {
        line_nl_direct,
        line_nl_short,
    }

    # A6-12：嵌套 def 即时注解在调用点按当时可变全局求值（重绑后只见 New，重绑前只见 Old）
    idx_after = _index(
        tmp_path / "r6_ann_after",
        {
            M: """
                class Old:
                    def go(self):
                        return 1

                class New:
                    def go(self):
                        return 2

                Alias = Old

                def make():
                    def apply(x: Alias):
                        return x.go()

                    return apply

                Alias = New
                f = make()
            """
        },
    )
    assert _uses(idx_after, "New.go") and _uses(idx_after, "Old.go") == []

    idx_before = _index(
        tmp_path / "r6_ann_before",
        {
            M: """
                class Old:
                    def go(self):
                        return 1

                class New:
                    def go(self):
                        return 2

                Alias = Old

                def make():
                    def apply(x: Alias):
                        return x.go()

                    return apply

                f = make()
                Alias = New
            """
        },
    )
    assert _uses(idx_before, "Old.go") and _uses(idx_before, "New.go") == []


def test_r7_containers_iterators_with_suppress_closures_and_setattr(tmp_path):
    # A7-01 / A7-02 / A7-03 / A7-05 / A7-06 / A7-07 / A7-09 / A7-15：
    # 动态 DictView（含 iter(d.values()) 延迟读取）、set 多参更新、with 真实可抛点吞异常恢复与纯 return 1 不复活、
    # 高阶同步 nonlocal 写回（含分支弱写与形参重绑过滤）、字段闭包调用点投递（First/Current/Last 仅 Current 存活）、
    # 迭代器创建期立即 __iter__ / 延迟 __getitem__ / zip 按列空短路（7 组全覆）、动态 setattr 与 __getattr__ 并存。
    src = textwrap.dedent(
        """
        from contextlib import suppress
        from queue import Empty, Queue

        class ViewJob:
            def __call__(self):
                return 1

        class ViewOld:
            def __call__(self):
                return 91

        class ViewNew:
            def __call__(self):
                return 2

        class SetJob:
            def __call__(self):
                return 3

        class SetFilterHash:
            def __hash__(self):
                return 7

        class SuppressLive:
            def __call__(self):
                return 4

        def suppress_dead():
            return 92

        def drain(q, done):
            with suppress(Empty):
                while True:
                    q.get_nowait()
            return done()

        def suppress_pure_return():
            with suppress(ValueError):
                return 1
            return suppress_dead()

        class NlJob:
            def __call__(self):
                return 5

        class NlKeep:
            def __call__(self):
                return 6

        class NlBranch:
            def __call__(self):
                return 7

        class NlRebindDead:
            def __call__(self):
                return 93

        def invoke_cb(cb):
            cb()

        def maybe_cb(cb, flag):
            if flag:
                cb()

        def rebind_cb(cb):
            cb = lambda: None
            cb()

        def run_nonlocal_sync(flag):
            x = None

            def prepare():
                nonlocal x
                x = NlJob()

            invoke_cb(prepare)
            r1 = x()

            y = NlKeep()

            def set_branch():
                nonlocal y
                y = NlBranch()

            maybe_cb(set_branch, flag)
            r2 = y()

            z = NlKeep()

            def set_dead():
                nonlocal z
                z = NlRebindDead()

            rebind_cb(set_dead)
            return r1 + r2 + z()

        class First:
            def __call__(self):
                return 94

        class Current:
            def __call__(self):
                return 8

        class Last:
            def __call__(self):
                return 95

        class Box:
            pass

        def invoke_box(b):
            return b.job()

        def run_field_timing():
            b = Box()
            x = First()

            def job():
                return x()

            b.job = job
            x = Current()
            r = invoke_box(b)
            x = Last()
            return r

        class DynJob:
            def __call__(self):
                return 9

        class DynFallback:
            def __call__(self):
                return 10

        class DynBox:
            def __getattr__(self, name):
                return DynFallback()

        def setup_dyn(b, key):
            x = DynJob()

            def job():
                return x()

            setattr(b, key, job)

        class RowsEnum:
            def __iter__(self):
                return iter([1])

        class RowsZip:
            def __iter__(self):
                return iter([1])

        class RowsZipRight:
            def __iter__(self):
                return iter([1])

        class ItemsGetItemOnly:
            def __getitem__(self, i):
                if i == 0:
                    return 1
                raise IndexError

        class BumpDeadZip:
            def __call__(self, i):
                return i + 1

        class BumpDeadIter:
            def __call__(self, i):
                return i + 1

        class BumpLiveLeft:
            def __call__(self, i):
                return i + 1

        def main(flag):
            d = {}
            jobs = d.values()
            d.update(k=ViewJob())
            r_view = sum(j() for j in jobs)

            d2 = {"k": ViewOld()}
            v2 = iter(d2.values())
            d2["k"] = ViewNew()
            r_view2 = next(v2)()

            s = set()
            put = s.update
            put([], [SetJob()])
            s.intersection_update([SetFilterHash()])
            r_set = sum(j() for j in s)

            r_sup = drain(Queue(), SuppressLive()) + suppress_pure_return()
            r_nl = run_nonlocal_sync(flag)
            r_fld = run_field_timing()

            db = DynBox()
            setup_dyn(db, "handle")
            r_dyn = db.handle() + db.other()

            _it1 = enumerate(RowsEnum())
            _it2 = zip(RowsZip(), [1])
            _it3 = zip([], RowsZipRight())
            _it4 = enumerate(ItemsGetItemOnly())
            assert list(zip([], map(BumpDeadZip(), [1]))) == []
            assert list(map(BumpDeadIter(), iter([]))) == []
            assert list(zip(map(BumpLiveLeft(), [1]), [])) == []

            return r_view + r_view2 + r_set + r_sup + r_nl + r_fld + r_dyn

        assert main(True) > 0 and main(False) > 0
        """
    ).lstrip("\n")
    exec(compile(src, M, "exec", dont_inherit=True), {})
    root = tmp_path / "r7_c1"
    _write(root, _p("core", "__init__.py"), "")
    _write(root, M, src)
    idx = _index(tmp_path / "r7_c1_idx", {M: src})
    for live in (
        "ViewJob.__call__",
        "ViewNew.__call__",
        "SetJob.__call__",
        "SetFilterHash.__hash__",
        "SuppressLive.__call__",
        "NlJob.__call__",
        "NlKeep.__call__",
        "NlBranch.__call__",
        "Current.__call__",
        "DynJob.__call__",
        "DynFallback.__call__",
        "RowsEnum.__iter__",
        "RowsZip.__iter__",
        "RowsZipRight.__iter__",
        "BumpLiveLeft.__call__",
    ):
        assert _uses(idx, live), live
    for dead_sym in (
        "ViewOld.__call__",
        "suppress_dead",
        "NlRebindDead.__call__",
        "First.__call__",
        "Last.__call__",
        "ItemsGetItemOnly.__getitem__",
        "BumpDeadZip.__call__",
        "BumpDeadIter.__call__",
    ):
        assert _uses(idx, dead_sym) == [], dead_sym

    res = scanner.scan(str(root), mode="quick")
    dead = {e["path"] for e in res["entries"] if e["kind"] == "suspect_dead"}
    for must_dead in (
        "ViewOld.__call__",
        "suppress_dead",
        "NlRebindDead.__call__",
        "First.__call__",
        "Last.__call__",
        "ItemsGetItemOnly.__getitem__",
        "BumpDeadZip.__call__",
        "BumpDeadIter.__call__",
    ):
        assert f"{M}::{must_dead}" in dead, must_dead


def test_r7_classes_dataclasses_defaultdict_finally_classmethod_and_open_methods(tmp_path):
    # A7-04 / A7-08 / A7-10 / A7-11 / A7-12 / A7-13 / A7-14：
    # @dataclass(init=False) 类属性、Task(Other()) 与 Task(**{'hook': Other()}) 均报死 Hook.fire、
    # defaultdict(Box)/defaultdict(Task) 零参工厂、类体 IfExp 条件方法别名、finally 截断 return A()、
    # 跨类 @classmethod 别名 Config.default = Factory.build / Sub.build 固定绑定类、
    # 两阶段按需播种 self（无 Thread 报死 X.run，有 Thread(target=Y().go) 保活 X.run，开放方法逐波不污染）。
    src = textwrap.dedent(
        """
        from collections import defaultdict
        from dataclasses import dataclass, field

        flag = True

        class A:
            def run(self):
                return 91

        class B(A):
            def run(self):
                return 1

        def get_final():
            try:
                return A()
            finally:
                return B()

        class Factory:
            @classmethod
            def build(cls):
                return cls.make()

            @classmethod
            def make(cls):
                return 2

        class SubFactory(Factory):
            @classmethod
            def make(cls):
                return 3

        class Config:
            default = Factory.build
            sub_default = SubFactory.build

            @classmethod
            def make(cls):
                return 92

        class InitFalseJob:
            def __call__(self):
                return 4

        @dataclass(init=False)
        class InitFalseBox:
            job: object = InitFalseJob()

        class HookPos:
            def fire(self):
                return 93

        class OtherPos:
            def fire(self):
                return 5

        @dataclass
        class TaskPos:
            hook: object = HookPos()

        class HookKw:
            def fire(self):
                return 94

        class OtherKw:
            def fire(self):
                return 6

        @dataclass
        class TaskKw:
            hook: object = field(default_factory=HookKw)

        class DefBoxJob:
            def __call__(self):
                return 7

        @dataclass
        class DefBox:
            job: object = DefBoxJob()

        class DefTaskHook:
            def fire(self):
                return 8

        @dataclass
        class DefTask:
            hook: object = DefTaskHook()

        class BaseCond:
            def run(self):
                return self.hit()

            def hit(self):
                return 95

        class ChildCond(BaseCond):
            def hit(self):
                return 9

            def fast(self):
                return 10

            run = BaseCond.run if flag else fast

        class X:
            def run(self):
                return 96

        class Y(X):
            def go(self):
                return super(Y, self).run()

        class Z(X):
            def run(self):
                return 11

        class C(Y, Z):
            def kick(self):
                return Y.go(self)

        def handle_box(b: DefBox):
            return b.job()

        def main():
            boxes = defaultdict(DefBox)
            tasks = defaultdict(DefTask)
            return (
                get_final().run()
                + Config.default()
                + Config.sub_default()
                + InitFalseBox().job()
                + TaskPos(OtherPos()).hook.fire()
                + TaskKw(**{"hook": OtherKw()}).hook.fire()
                + handle_box(boxes["new"])
                + tasks["new"].hook.fire()
                + ChildCond().run()
                + C().kick()
            )

        assert main() > 0
        """
    ).lstrip("\n")
    exec(compile(src, M, "exec", dont_inherit=True), {})
    root = tmp_path / "r7_c2"
    _write(root, _p("core", "__init__.py"), "")
    _write(root, M, src)
    res = scanner.scan(str(root), mode="quick")
    dead = {e["path"] for e in res["entries"] if e["kind"] == "suspect_dead"}
    for must_live in (
        "B.run",
        "Factory.make",
        "SubFactory.make",
        "InitFalseJob.__call__",
        "OtherPos.fire",
        "OtherKw.fire",
        "DefBoxJob.__call__",
        "DefTaskHook.fire",
        "ChildCond.hit",
        "ChildCond.fast",
        "Z.run",
    ):
        assert f"{M}::{must_live}" not in dead, must_live
    for must_dead in ("A.run", "Config.make", "HookPos.fire", "HookKw.fire", "BaseCond.hit", "X.run"):
        assert f"{M}::{must_dead}" in dead, must_dead

    # 铁律 2 反例：Thread(target=Y().go) 逃逸绑定方法时同时保活 Z.run 与 X.run；嵌套开放方法逐波补播不污染 X.run
    src_thread = textwrap.dedent(
        """
        from threading import Thread

        class X:
            def run(self):
                return 1

        class Y(X):
            def go(self):
                return super(Y, self).run()

        class Z(X):
            def run(self):
                return 2

        class C(Y, Z):
            def kick(self):
                return Y.go(self)

        assert C().kick() == 2
        t = Thread(target=Y().go)
        """
    ).lstrip("\n")
    exec(compile(src_thread, M, "exec", dont_inherit=True), {})
    idx_thread = _index(tmp_path / "r7_thread", {M: src_thread})
    assert _uses(idx_thread, "Z.run") and _uses(idx_thread, "X.run")

    src_open_wave = textwrap.dedent(
        """
        class X:
            def run(self):
                return 1

        class Y(X):
            def go(self):
                return super(Y, self).run()

        class Z(X):
            def run(self):
                return 2

        class C(Y, Z):
            def kick(self):
                return Y.go(self)

        class Open:
            def make(self):
                return C()

            def start(self):
                return self.make().kick()

        assert Open().start() == 2 if False else True
        """
    ).lstrip("\n")
    idx_open = _index(tmp_path / "r7_open_wave", {M: src_open_wave})
    assert _uses(idx_open, "Z.run") and _uses(idx_open, "X.run") == []

    # 抽象基类纯 raise NotImplementedError 契约：活跃子类覆写判活，无人调用的抽象基类与子类覆写双双报死
    src_abstract = textwrap.dedent(
        """
        class BaseCap:
            def holds(self, name):
                raise NotImplementedError

            def unused_hook(self):
                raise NotImplementedError

            def check(self):
                return self.holds("k")

        class SubCap(BaseCap):
            def holds(self, name):
                return name == "k"

            def unused_hook(self):
                return 0

        assert SubCap().check() is True
        """
    ).lstrip("\n")
    exec(compile(src_abstract, M, "exec", dont_inherit=True), {})
    abs_root = tmp_path / "r7_abstract"
    _write(abs_root, _p("core", "__init__.py"), "")
    _write(abs_root, M, src_abstract)
    dead_abs = {e["path"] for e in scanner.scan(str(abs_root), mode="quick")["entries"] if e["kind"] == "suspect_dead"}
    assert f"{M}::BaseCap.holds" not in dead_abs
    assert f"{M}::SubCap.holds" not in dead_abs
    assert f"{M}::BaseCap.unused_hook" in dead_abs and f"{M}::SubCap.unused_hook" in dead_abs


def test_r8_overload_stubs_and_multilevel_module_forwarding(tmp_path):
    # 1. 两级模块自由变量转发：重绑前仅见 Old.go、重绑后仅见 New.go、前后均调双见
    relay_before = textwrap.dedent(
        """
        class Old:
            def go(self):
                return 1

        class New:
            def go(self):
                return 2

        T = Old

        def outer():
            def inner(x: T):
                return x.go()

            return inner

        def bridge():
            return outer()

        def relay():
            return bridge()

        fn = relay()
        T = New
        """
    ).lstrip("\n")
    idx_before = _index(tmp_path / "r8_relay_before", {M: relay_before})
    assert _uses(idx_before, "Old.go") and _uses(idx_before, "New.go") == []

    relay_after = textwrap.dedent(
        """
        class Old:
            def go(self):
                return 1

        class New:
            def go(self):
                return 2

        T = Old

        def outer():
            def inner(x: T):
                return x.go()

            return inner

        def bridge():
            return outer()

        def relay():
            return bridge()

        T = New
        fn = relay()
        """
    ).lstrip("\n")
    idx_after = _index(tmp_path / "r8_relay_after", {M: relay_after})
    assert _uses(idx_after, "New.go") and _uses(idx_after, "Old.go") == []

    relay_both = textwrap.dedent(
        """
        class Old:
            def go(self):
                return 1

        class New:
            def go(self):
                return 2

        T = Old

        def outer():
            def inner(x: T):
                return x.go()

            return inner

        def bridge():
            return outer()

        def relay():
            return bridge()

        f1 = relay()
        T = New
        f2 = relay()
        """
    ).lstrip("\n")
    idx_both = _index(tmp_path / "r8_relay_both", {M: relay_both})
    assert _uses(idx_both, "Old.go") and _uses(idx_both, "New.go")

    # 2. 未在重绑前顶层调用的开放函数转发链：bridge -> caller 读取模块终态导出 b，不命中旧值 a
    open_chain = textwrap.dedent(
        """
        def a():
            return 1

        def b():
            return 2

        f = a
        f = b

        def caller():
            return f()

        def bridge():
            return caller()
        """
    ).lstrip("\n")
    idx_open = _index(tmp_path / "r8_open_chain", {M: open_chain})
    assert [(k, q) for k, q in _uses(idx_open, "b") if k == CALL] == [(CALL, f"{M}::caller")]
    assert [(k, q) for k, q in _uses(idx_open, "a") if k == CALL] == []

    # 3. @overload 存根不污染 mutated_globals、不覆盖真实实现，同时保留存根上的装饰器/默认值/嵌套即时注解求值
    overload_src = textwrap.dedent(
        """
        import typing as t
        import typing_extensions as te
        from typing import overload as ov

        def deco_factory():
            def passthrough(fn):
                return fn

            return passthrough

        def make_default():
            return 0

        def ann_marker():
            return 1

        def ret_marker():
            return 2

        @ov
        def decode_clear_or_text(raw, *, multi: bool = False): ...

        @t.overload
        def decode_clear_or_text(raw, *, multi: bool = True): ...

        @te.overload
        def decode_clear_or_text(raw, *, multi: int = 0): ...

        def decode_clear_or_text(raw, *, multi=False):
            return [raw] if multi else raw

        def same_module_caller(raw):
            one = decode_clear_or_text(raw, multi=False)
            many = decode_clear_or_text(raw, multi=True)
            return one, many

        def make_nested():
            @deco_factory()
            @ov
            def helper(x: ann_marker = make_default()) -> ret_marker: ...

            def helper(x=None):
                return x

            return helper(1)
        """
    ).lstrip("\n")
    idx_ov = _index(tmp_path / "r8_overload", {M: overload_src})
    decode_refs = [ref for ref in idx_ov.references.get(f"{M}::decode_clear_or_text", ()) if ref.kind == CALL]
    assert len(decode_refs) == 2
    assert {ref.source_qual for ref in decode_refs} == {f"{M}::same_module_caller"}
    assert _uses(idx_ov, "deco_factory") == [(CALL, f"{M}::make_nested")]
    assert _uses(idx_ov, "make_default") == [(CALL, f"{M}::make_nested")]
    assert _uses(idx_ov, "ann_marker") == [(REFERENCE, f"{M}::make_nested")]
    assert _uses(idx_ov, "ret_marker") == [(REFERENCE, f"{M}::make_nested")]

    # 4. 负对照：自定义同名 @overload 装饰器（含遮蔽 typing.overload 与嵌套局部遮蔽）绝不误判为存根
    shadow_src = textwrap.dedent(
        """
        from typing import overload

        def custom_hook():
            return 1

        def overload(fn):
            custom_hook()
            return fn

        @overload
        def real_top():
            return 42

        def call_top():
            return real_top()

        def outer_shadow():
            def inner_hook():
                return 2

            def overload(fn):
                inner_hook()
                return fn

            @overload
            def real_inner():
                return 7

            return real_inner()
        """
    ).lstrip("\n")
    exec(compile(shadow_src, M, "exec", dont_inherit=True), {})
    idx_shadow = _index(tmp_path / "r8_shadow", {M: shadow_src})
    assert f"{M}::real_top" in idx_shadow.functions
    assert [(k, q) for k, q in _uses(idx_shadow, "real_top") if k == CALL] == [(CALL, f"{M}::call_top")]
    assert _uses(idx_shadow, "custom_hook") == [(CALL, f"{M}::overload")]
    assert [(k, q) for k, q in _uses(idx_shadow, "outer_shadow.<locals>.real_inner") if k == CALL] == [
        (CALL, f"{M}::outer_shadow")
    ]
    assert _uses(idx_shadow, "outer_shadow.<locals>.inner_hook") == [(CALL, f"{M}::outer_shadow.<locals>.overload")]


def test_b1_1_overload_identity_and_late_rebind(tmp_path):
    # 1. 顶层 typing.overload 存根后重绑自定义同名装饰器：真实 scan 入口下 f/f@5 假死归零、g 保留、自定义 overload 恢复 CALL
    top_rebind_root = tmp_path / "b1_1_top_rebind"
    top_rebind_src = textwrap.dedent(
        """
        from typing import overload

        @overload
        def f(x: int) -> int: ...

        @overload
        def f(x: str) -> str: ...

        def f(x):
            return x

        def custom_hook():
            return 1

        def overload(fn):
            custom_hook()
            return fn

        @overload
        def g():
            return 2

        RESULT = f(1)
        """
    ).lstrip("\n")
    _write(top_rebind_root, _p("core", "__init__.py"), "")
    _write(top_rebind_root, M, top_rebind_src)
    scan_res = scanner.scan(str(top_rebind_root), mode="quick")
    dead_paths = {entry["path"] for entry in scan_res["entries"]}
    assert not any(path == f"{M}::f" or path.startswith(f"{M}::f@") for path in dead_paths)
    assert f"{M}::overload" not in dead_paths
    assert f"{M}::custom_hook" not in dead_paths
    idx_top = _index(top_rebind_root, {M: top_rebind_src})
    assert f"{M}::f" in idx_top.functions
    assert f"{M}::g" in idx_top.functions
    assert [(k, q) for k, q in _uses(idx_top, "overload") if k == CALL] == [(CALL, "<module>")]
    assert [(k, q) for k, q in _uses(idx_top, "custom_hook") if k == CALL] == [(CALL, f"{M}::overload")]

    # 2. 嵌套函数在模块末尾重绑自定义 overload 后执行（分开验收）：恢复 active 真实 CALL 及实参 flag=True
    nested_after_root = tmp_path / "b1_1_nested_after"
    nested_after_src = textwrap.dedent(
        """
        from typing import overload

        def outer():
            @overload
            def active(flag=False):
                return flag

            return active(True)

        def overload(fn):
            return fn

        OUT = outer()
        """
    ).lstrip("\n")
    idx_nested_after = _index(nested_after_root, {M: nested_after_src})
    active_calls = [
        ref for ref in idx_nested_after.references.get(f"{M}::outer.<locals>.active", ()) if ref.kind == CALL
    ]
    assert len(active_calls) == 1
    assert active_calls[0].source_qual == f"{M}::outer"
    assert active_calls[0].binding is not None
    flag_origin = dict(active_calls[0].binding.arguments)["flag"]
    assert any(isinstance(src.expr, ast.Constant) and src.expr.value is True for src in flag_origin.sources)
    _write(nested_after_root, _p("core", "__init__.py"), "")
    nested_scan = scanner.scan(str(nested_after_root), mode="quick")
    assert f"{M}::outer.<locals>.active" not in {entry["path"] for entry in nested_scan["entries"]}

    # 3. 嵌套函数在模块重绑前调用：精确断言实现行号、主名、make -> pick -> New.run、Old.run 无 CALL
    nested_before_root = tmp_path / "b1_1_nested_before"
    nested_before_src = textwrap.dedent(
        """
        from typing import overload

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        def make():
            @overload
            def pick(x: Old, flag: bool = False) -> int: ...

            @overload
            def pick(x: New, flag: bool = False) -> int: ...

            def pick(x, flag=False):
                return x.run()

            return pick(New(), flag=True)

        OUT = make()

        def overload(fn):
            return fn
        """
    ).lstrip("\n")
    idx_before = _index(nested_before_root, {M: nested_before_src})
    pick_qual = f"{M}::make.<locals>.pick"
    assert pick_qual in idx_before.functions
    assert idx_before.functions[pick_qual].line == 18
    pick_calls = [ref for ref in idx_before.references.get(pick_qual, ()) if ref.kind == CALL]
    assert len(pick_calls) == 1
    assert pick_calls[0].source_qual == f"{M}::make"
    assert pick_calls[0].binding is not None
    pick_flag = dict(pick_calls[0].binding.arguments)["flag"]
    assert any(isinstance(src.expr, ast.Constant) and src.expr.value is True for src in pick_flag.sources)
    assert _uses(idx_before, "New.run") == [(CALL, pick_qual)]
    assert _uses(idx_before, "Old.run") == []
    _write(nested_before_root, _p("core", "__init__.py"), "")
    before_scan = scanner.scan(str(nested_before_root), mode="quick")
    before_dead = {entry["path"] for entry in before_scan["entries"]}
    assert pick_qual not in before_dead
    assert f"{M}::New.run" not in before_dead
    assert f"{M}::Old.run" in before_dead

    # 4. 类体局部重绑前后 + TYPE_CHECKING 独立臂不污染 mutated_globals + 函数局部导入 overload
    cls_tc_root = tmp_path / "b1_1_cls_tc"
    cls_tc_src = textwrap.dedent(
        """
        from typing import TYPE_CHECKING, overload

        if TYPE_CHECKING:
            from typing import overload as tc_ov

            @tc_ov
            def helper(x: int) -> int: ...

            TC_ONLY = 1

        def helper(x):
            return x

        class Box:
            @overload
            def method(self, x: int) -> int: ...

            def method(self, x):
                return x

            def overload(fn):
                return fn

            @overload
            def real_decorated(self):
                return 9

        def with_local_import():
            from typing import overload as local_ov

            @local_ov
            def step(x: int) -> int: ...

            def step(x):
                return x

            return step(1)

        VAL = (helper(1), Box().method(2), with_local_import())
        """
    ).lstrip("\n")
    ns: dict = {}
    exec(compile(cls_tc_src, M, "exec"), ns)
    assert ns["Box"]().real_decorated() == 9
    mod_info = ModuleInfo(M, parse_source(cls_tc_src, M))
    assert "helper" not in mod_info.mutated_globals
    assert "TC_ONLY" not in mod_info.var_names
    assert "tc_ov" not in mod_info.mutated_globals
    idx_cls_tc = _index(cls_tc_root, {M: cls_tc_src})
    assert f"{M}::Box.method" in idx_cls_tc.functions
    assert f"{M}::Box.real_decorated" in idx_cls_tc.functions
    assert [(k, q) for k, q in _uses(idx_cls_tc, "Box.method") if k == CALL] == [(CALL, "<module>")]
    assert [(k, q) for k, q in _uses(idx_cls_tc, "with_local_import.<locals>.step") if k == CALL] == [
        (CALL, f"{M}::with_local_import")
    ]

    # 5. try/except ImportError 标准双导入恢复主名，且混合迟绑定（重绑前后双调）保留自定义装饰器与真实实现
    try_import_root = tmp_path / "b1_1_try_import"
    try_import_src = textwrap.dedent(
        """
        try:
            from typing import overload
        except ImportError:
            from typing_extensions import overload

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        @overload
        def pick(x: Old, flag: bool = False) -> int: ...

        @overload
        def pick(x: New, flag: bool = False) -> int: ...

        def pick(x, flag=False):
            return x.run()

        OUT = pick(New(), flag=True)
        """
    ).lstrip("\n")
    idx_try = _index(try_import_root, {M: try_import_src})
    assert f"{M}::pick" in idx_try.functions
    assert idx_try.functions[f"{M}::pick"].line == 20
    assert _uses(idx_try, "New.run") == [(CALL, f"{M}::pick")]
    assert _uses(idx_try, "Old.run") == []
    _write(try_import_root, _p("core", "__init__.py"), "")
    try_dead = {entry["path"] for entry in scanner.scan(str(try_import_root), mode="quick")["entries"]}
    assert f"{M}::pick" not in try_dead
    assert f"{M}::Old.run" in try_dead

    mixed_root = tmp_path / "b1_1_mixed"
    mixed_src = textwrap.dedent(
        """
        from typing import overload

        def custom_hook():
            return 1

        def make():
            @overload
            def pick(x: int) -> int: ...

            def pick(x):
                return x

            return pick(1)

        A = make()

        def overload(fn):
            custom_hook()
            return fn

        B = make()
        """
    ).lstrip("\n")
    idx_mixed = _index(mixed_root, {M: mixed_src})
    assert [(k, q) for k, q in _uses(idx_mixed, "custom_hook") if k == CALL] == [(CALL, f"{M}::overload")]
    _write(mixed_root, _p("core", "__init__.py"), "")
    mixed_dead = {entry["path"] for entry in scanner.scan(str(mixed_root), mode="quick")["entries"]}
    assert f"{M}::custom_hook" not in mixed_dead
    assert f"{M}::overload" not in mixed_dead
    assert not any(path.startswith(f"{M}::make.<locals>.pick@10") for path in mixed_dead)


def test_b1_2_eager_signature_annotations_single_eval(tmp_path):
    # 1. 非 future 模块：Python 3.8.10 合法类型夹具 + 4 处独立 pop 杀双次求值变异，且真实独立编译执行零异常
    eager_src = textwrap.dedent(
        """
        from typing import Tuple, overload

        def marker(flag):
            return int if flag else str

        def positive(pred):
            return int if pred(1) else str

        def stub_ann():
            return int

        def ret_ann():
            return int

        class Target:
            def go(self):
                return 1

        def existing():
            return Target

        def fallback_new():
            return Target

        mod_handlers = {"data": existing}
        stub_handlers = {"data": existing}
        cls_handlers = {"data": existing}

        @overload
        def api(x: Tuple[int, stub_ann()], s: stub_handlers.pop("data", fallback_new)()) -> ret_ann(): ...

        def api(
            x: Tuple[int, marker(True)],
            /,
            y: Tuple[int, positive(lambda v: v > 0)] = 1,
            z: mod_handlers.pop("data", fallback_new)() = None,
        ):
            return x + y

        class Holder:
            def method(self, x: cls_handlers.pop("data", fallback_new)()) -> Target:
                return x

        def outer():
            handlers = {"data": existing}

            def inner(x: handlers.pop("data", fallback_new)()) -> Target:
                return x.go()

            return inner

        OUT = (api(1), Holder().method(Target()).go(), outer()(Target()))
        """
    ).lstrip("\n")
    ns: dict = {}
    exec(compile(eager_src, M, "exec", dont_inherit=True), ns)
    assert ns["OUT"] == (2, 1, 1)

    idx_eager = _index(tmp_path / "b1_2_eager", {M: eager_src})
    marker_calls = [ref for ref in idx_eager.references.get(f"{M}::marker", ()) if ref.kind == CALL]
    assert len(marker_calls) == 1
    assert marker_calls[0].binding is not None
    flag_orig = dict(marker_calls[0].binding.arguments)["flag"]
    assert any(isinstance(src.expr, ast.Constant) and src.expr.value is True for src in flag_orig.sources)
    assert len([ref for ref in idx_eager.references.get(f"{M}::stub_ann", ()) if ref.kind == CALL]) == 1
    assert len([ref for ref in idx_eager.references.get(f"{M}::ret_ann", ()) if ref.kind == CALL]) == 1
    assert len([ref for ref in idx_eager.references.get(f"{M}::positive", ()) if ref.kind == CALL]) == 1
    lambda_quals = [q for q in idx_eager.functions if "<lambda>" in q]
    assert len(lambda_quals) == 1
    assert [ref for ref in idx_eager.references.get(lambda_quals[0], ()) if ref.kind == CALL]
    # 模块函数、类方法、存根、嵌套函数四处即时注解各自只求值一次（4 次 existing、0 次 fallback_new）
    assert len([ref for ref in idx_eager.references.get(f"{M}::existing", ()) if ref.kind == CALL]) == 4
    assert [ref for ref in idx_eager.references.get(f"{M}::fallback_new", ()) if ref.kind == CALL] == []
    assert _uses(idx_eager, "Target.go") == [
        (CALL, "<module>"),
        (CALL, f"{M}::outer.<locals>.inner"),
    ]

    # 2. 负对照：from __future__ import annotations 保持零提前执行
    future_src = "from __future__ import annotations\n" + eager_src
    ns_future: dict = {}
    exec(compile(future_src, M, "exec", dont_inherit=True), ns_future)
    assert ns_future["OUT"] == (2, 1, 1)
    idx_future = _index(tmp_path / "b1_2_future", {M: future_src})
    assert [ref for ref in idx_future.references.get(f"{M}::marker", ()) if ref.kind == CALL] == []
    assert [ref for ref in idx_future.references.get(f"{M}::stub_ann", ()) if ref.kind == CALL] == []
    assert [ref for ref in idx_future.references.get(f"{M}::positive", ()) if ref.kind == CALL] == []
    assert [ref for ref in idx_future.references.get(f"{M}::existing", ()) if ref.kind == CALL] == []
    assert [ref for ref in idx_future.references.get(f"{M}::fallback_new", ()) if ref.kind == CALL] == []


def test_b1_2_multi_candidate_generic_annotations_deterministic(tmp_path):
    # 多候选泛型（List / Optional）与混合普通类（List / Box）确定性合流，跨 PYTHONHASHSEED 稳定不漏分支
    src = textwrap.dedent(
        """
        from typing import Generic, List, Optional, TypeVar

        T = TypeVar("T")

        class Target:
            def from_opt(self):
                return 1

            def from_list(self):
                return 2

            def elem_only(self):
                return 3

        class Box(Generic[T]):
            def box_only(self):
                return 4

        def make(flag):
            Kind = List if flag else Optional
            Mix = List if flag else Box

            def handle_kind(x: Kind[Target]):
                x.from_opt()
                for item in x:
                    item.from_list()

            def handle_mix(y: Mix[Target]):
                y.box_only()
                for item in y:
                    item.elem_only()

            return handle_kind, handle_mix

        OUT = make(True)
        """
    ).lstrip("\n")
    idx = _index(tmp_path / "b1_2_multi_generic", {M: src})
    assert _uses(idx, "Target.from_opt") == [(CALL, f"{M}::make.<locals>.handle_kind")]
    assert _uses(idx, "Target.from_list") == [(CALL, f"{M}::make.<locals>.handle_kind")]
    assert _uses(idx, "Box.box_only") == [(CALL, f"{M}::make.<locals>.handle_mix")]
    assert _uses(idx, "Target.elem_only") == [(CALL, f"{M}::make.<locals>.handle_mix")]


def test_b2_cross_module_sync_callback_delivery(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        from functools import reduce

        def relay(cb):
            return cb()

        def relay2(cb):
            return relay(cb)

        def noop(cb):
            return None

        def replace_cb(cb):
            cb = lambda: 1
            return cb()

        def relay_first(cb, other):
            return cb()

        def apply_map(cb, xs):
            return list(map(cb, xs))

        def unconsumed_map(cb, xs):
            _it = map(cb, xs)
            return None

        def apply_filter(cb, xs):
            return list(filter(cb, xs))

        def unconsumed_filter(cb, xs):
            _it = filter(cb, xs)
            return None

        def apply_iter2(cb):
            return list(iter(cb, None))

        def unconsumed_iter2(cb):
            _it = iter(cb, None)
            return None

        def consume_iter(it):
            return list(it)

        def apply_reduce(cb, xs):
            return reduce(cb, xs)

        def apply_reduce_empty(cb):
            return reduce(cb, (), 0)

        def apply_sorted(xs, key):
            return sorted(xs, key=key)

        def rec_relay(cb, n):
            if n:
                return rec_relay(cb, n - 1)
            return cb()
        """
    ).lstrip("\n")

    # 1. 重绑前调用（含两跳转发 + 后到需求）：只有 Old.run，绝不被模块终态 New 污染
    before_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        dispatch = Old()

        def leaf():
            return dispatch.run()

        def bridge():
            return leaf()

        def wrap():
            return util.relay2(bridge)

        wrap()
        dispatch = New()
        """
    ).lstrip("\n")
    idx_before = _index(tmp_path / "b2_before", {U: util_src, M: before_src})
    assert _uses(idx_before, "Old.run") == [(CALL, f"{M}::leaf")]
    assert _uses(idx_before, "New.run") == []

    # 2. 重绑后调用：只有 New.run，绝无 Old.run
    after_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        dispatch = Old()

        def bridge():
            return dispatch.run()

        def wrap():
            return util.relay(bridge)

        dispatch = New()
        wrap()
        """
    ).lstrip("\n")
    idx_after = _index(tmp_path / "b2_after", {U: util_src, M: after_src})
    assert _uses(idx_after, "New.run") == [(CALL, f"{M}::bridge")]
    assert _uses(idx_after, "Old.run") == []

    # 3. 重绑前后均调用：双见 Old.run 与 New.run
    both_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        dispatch = Old()

        def bridge():
            return dispatch.run()

        def wrap():
            return util.relay(bridge)

        wrap()
        dispatch = New()
        wrap()
        """
    ).lstrip("\n")
    idx_both = _index(tmp_path / "b2_both", {U: util_src, M: both_src})
    assert _uses(idx_both, "Old.run") == [(CALL, f"{M}::bridge")]
    assert _uses(idx_both, "New.run") == [(CALL, f"{M}::bridge")]

    # 4. 仅传递未调用 / 形参被 lambda 局部替换 / 未消费 map/filter/iter / 空序列 reduce 均不投递 Old，局部闭包也不被投递
    uncalled_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        class LocalOnly:
            def run(self):
                return 3

        dispatch = Old()

        def bridge(*_args):
            return dispatch.run()

        def wrap_local():
            local_obj = LocalOnly()

            def local_cb(*_args):
                return local_obj.run()

            util.noop(local_cb)
            util.replace_cb(local_cb)
            util.unconsumed_map(local_cb, [1])
            util.unconsumed_filter(local_cb, [1])
            util.unconsumed_iter2(local_cb)
            util.apply_reduce_empty(local_cb)

        util.noop(bridge)
        util.replace_cb(bridge)
        util.unconsumed_map(bridge, [1])
        util.unconsumed_filter(bridge, [1])
        util.unconsumed_iter2(bridge)
        util.apply_reduce_empty(bridge)
        wrap_local()
        dispatch = New()
        """
    ).lstrip("\n")
    idx_uncalled = _index(tmp_path / "b2_uncalled", {U: util_src, M: uncalled_src})
    assert _uses(idx_uncalled, "Old.run") == []
    assert _uses(idx_uncalled, "LocalOnly.run") == []
    assert [ref for ref in idx_uncalled.references.get(f"{M}::bridge", ()) if ref.kind == CALL] == []

    # 5. 双形参交换不同回调不串槽：f1 仅在 Old 时进入 cb 槽，f2 仅在 New 时进入 cb 槽
    swap_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run1(self):
                return 1

            def run2(self):
                return 2

        class New:
            def run1(self):
                return 3

            def run2(self):
                return 4

        dispatch = Old()

        def f1():
            return dispatch.run1()

        def f2():
            return dispatch.run2()

        util.relay_first(f1, f2)
        dispatch = New()
        util.relay_first(f2, f1)
        """
    ).lstrip("\n")
    idx_swap = _index(tmp_path / "b2_swap", {U: util_src, M: swap_src})
    assert _uses(idx_swap, "Old.run1") == [(CALL, f"{M}::f1")]
    assert _uses(idx_swap, "New.run1") == []
    assert _uses(idx_swap, "New.run2") == [(CALL, f"{M}::f2")]
    assert _uses(idx_swap, "Old.run2") == []

    # 6. 跨模块 map / filter / 双参 iter / 跨模块消费 LazyIter / reduce / sorted(key=...) / 递归转发：均精准投递 Old
    hof_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run_map(self): return 1
            def run_filter(self): return 1
            def run_iter2(self): return 1
            def run_consume(self): return 1
            def run_reduce(self): return 1
            def run_sort(self): return 1
            def run_rec(self): return 1

        class New:
            def run_map(self): return 2
            def run_filter(self): return 2
            def run_iter2(self): return 2
            def run_consume(self): return 2
            def run_reduce(self): return 2
            def run_sort(self): return 2
            def run_rec(self): return 2

        dispatch = Old()

        def cb_map(x): return dispatch.run_map()
        def cb_filter(x): return dispatch.run_filter()
        iter_steps = [1, None]
        def cb_iter2():
            dispatch.run_iter2()
            return iter_steps.pop(0)
        def cb_consume(x): return dispatch.run_consume()
        def cb_reduce(a, b): return dispatch.run_reduce()
        def cb_sort(x): return dispatch.run_sort()
        def cb_rec(): return dispatch.run_rec()

        util.apply_map(cb_map, [1])
        util.apply_filter(cb_filter, [1])
        util.apply_iter2(cb_iter2)
        util.consume_iter(map(cb_consume, [1]))
        util.apply_reduce(cb_reduce, [1, 2])
        util.apply_sorted([1, 2], key=cb_sort)
        util.rec_relay(cb_rec, 2)
        dispatch = New()
        """
    ).lstrip("\n")
    idx_hof = _index(tmp_path / "b2_hof", {U: util_src, M: hof_src})
    for suffix, fn_name in [
        ("run_map", "cb_map"),
        ("run_filter", "cb_filter"),
        ("run_iter2", "cb_iter2"),
        ("run_consume", "cb_consume"),
        ("run_reduce", "cb_reduce"),
        ("run_sort", "cb_sort"),
        ("run_rec", "cb_rec"),
    ]:
        assert _uses(idx_hof, f"Old.{suffix}") == [(CALL, f"{M}::{fn_name}")]
        assert _uses(idx_hof, f"New.{suffix}") == []

    # 7. 普通真实跨域直调保留原有跨域终态语义
    direct_util = textwrap.dedent(
        """
        from core import m

        def direct_call():
            return m.bridge()
        """
    ).lstrip("\n")
    direct_src = textwrap.dedent(
        """
        class Old:
            def run(self):
                return 1

        class New:
            def run(self):
                return 2

        dispatch = Old()

        def bridge():
            return dispatch.run()

        dispatch = New()
        """
    ).lstrip("\n")
    idx_direct = _index(tmp_path / "b2_direct", {U: direct_util, M: direct_src})
    assert _uses(idx_direct, "New.run") == [(CALL, f"{M}::bridge")]
    assert _uses(idx_direct, "Old.run") == []


def test_b2_1_field_supply_and_partial_callback_precision(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        def run_box(b):
            return b.cb()

        def relay(fn):
            return fn()

        def call_arg(x):
            return x()

        def ignore_arg(x):
            return 1
        """
    ).lstrip("\n")

    # 1. 本地对象字段不提前捕获，真实调用时用当时活动帧；跨模块传对象与 setattr 均精准投递
    local_field_src = textwrap.dedent(
        """
        class Old:
            def run_before(self): return 1
            def run_after(self): return 2

        class New:
            def run_before(self): return 3
            def run_after(self): return 4

        class BoxBefore:
            pass

        class BoxAfter:
            pass

        def run():
            dispatch = Old()

            def cb_before():
                return dispatch.run_before()

            def cb_after():
                return dispatch.run_after()

            b1 = BoxBefore()
            b1.cb = cb_before
            b1.cb()

            b2 = BoxAfter()
            setattr(b2, "cb", cb_after)
            dispatch = New()
            b2.cb()

        run()
        """
    ).lstrip("\n")
    idx_local = _index(tmp_path / "b2_1_local_field", {M: local_field_src})
    assert _uses(idx_local, "Old.run_before") == [(CALL, f"{M}::run.<locals>.cb_before")]
    assert _uses(idx_local, "New.run_before") == []
    assert _uses(idx_local, "New.run_after") == [(CALL, f"{M}::run.<locals>.cb_after")]
    assert _uses(idx_local, "Old.run_after") == []

    cross_field_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run_obj(self): return 1
            def run_set(self): return 2

        class New:
            def run_obj(self): return 3
            def run_set(self): return 4

        class BoxA:
            pass

        class BoxB:
            pass

        dispatch = Old()

        def cb_obj():
            return dispatch.run_obj()

        def cb_set():
            return dispatch.run_set()

        def run():
            ba = BoxA()
            ba.cb = cb_obj
            util.run_box(ba)

            bb = BoxB()
            setattr(bb, "cb", cb_set)
            util.run_box(bb)

        run()
        dispatch = New()
        """
    ).lstrip("\n")
    idx_cross = _index(tmp_path / "b2_1_cross_field", {U: util_src, M: cross_field_src})
    assert _uses(idx_cross, "Old.run_obj") == [(CALL, f"{M}::cb_obj")]
    assert _uses(idx_cross, "New.run_obj") == []
    assert _uses(idx_cross, "Old.run_set") == [(CALL, f"{M}::cb_set")]
    assert _uses(idx_cross, "New.run_set") == []

    # 2. partial(other, bridge)：调用预绑实参恢复 Old.run，未调用预绑实参绝不提前投递
    partial_src = textwrap.dedent(
        """
        from functools import partial
        from core import util

        class Old:
            def run_called(self): return 1
            def run_ignored(self): return 2

        class New:
            def run_called(self): return 3
            def run_ignored(self): return 4

        dispatch = Old()

        def cb_called():
            return dispatch.run_called()

        def cb_ignored():
            return dispatch.run_ignored()

        def run():
            p_called = partial(util.call_arg, cb_called)
            p_ignored = partial(util.ignore_arg, cb_ignored)
            util.relay(p_called)
            util.relay(p_ignored)

        run()
        dispatch = New()
        """
    ).lstrip("\n")
    idx_partial = _index(tmp_path / "b2_1_partial", {U: util_src, M: partial_src})
    assert _uses(idx_partial, "Old.run_called") == [(CALL, f"{M}::cb_called")]
    assert _uses(idx_partial, "New.run_called") == []
    assert _uses(idx_partial, "Old.run_ignored") == []
    assert [ref for ref in idx_partial.references.get(f"{M}::cb_ignored", ()) if ref.kind == CALL] == []


def test_b2_2_construction_origin_and_seven_compound_no_cross_slot(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        from functools import partial

        def rebind_after_map(cb, other):
            it = map(cb, [1])
            cb = other
            return [x for x in it]

        def consume_star_and_extend(cb_star, other, ext_iter):
            it1 = map(cb_star, [1])
            cb_star = other
            xs = [*it1]
            xs.extend(ext_iter)
            return xs

        def s1_list_map_list(cb, other):
            return list(map(cb, [other]))

        def s2_list_map_tuple(cb, other):
            return list(map(cb, (other,)))

        def s3_var_map_list(cb, other):
            x = map(cb, [other])
            return list(x)

        def s4_tuple_subscript(cb, other):
            p = (cb, other)
            return p[0]()

        def s5_dict_subscript(cb, other):
            p = {"a": cb, "b": other}
            return p["a"]()

        def s6_tuple_unpack(cb, other):
            a, b = cb, other
            return a()

        def s7_partial_call(cb, other):
            return partial(cb, other)()
        """
    ).lstrip("\n")

    # 1. 构造后 cb = other 重绑 + 推导式 / 星号展开 / extend 独立回调，杀死 extend 丢 sync_slots 变异
    rebind_src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run_cb(self): return 1
            def run_star(self): return 2
            def run_extend(self): return 3
            def run_other(self): return 4

        class New:
            def run_cb(self): return 5
            def run_star(self): return 6
            def run_extend(self): return 7
            def run_other(self): return 8

        dispatch = Old()

        def f_cb(x): return dispatch.run_cb()
        def f_star(x): return dispatch.run_star()
        def f_extend(x): return dispatch.run_extend()
        def f_other(x): return dispatch.run_other()

        util.rebind_after_map(f_cb, f_other)
        util.consume_star_and_extend(f_star, f_other, filter(f_extend, [1]))
        dispatch = New()
        """
    ).lstrip("\n")
    idx_rebind = _index(tmp_path / "b2_2_rebind", {U: util_src, M: rebind_src})
    assert _uses(idx_rebind, "Old.run_cb") == [(CALL, f"{M}::f_cb")]
    assert _uses(idx_rebind, "New.run_cb") == []
    assert _uses(idx_rebind, "Old.run_star") == [(CALL, f"{M}::f_star")]
    assert _uses(idx_rebind, "New.run_star") == []
    assert _uses(idx_rebind, "Old.run_extend") == [(CALL, f"{M}::f_extend")]
    assert _uses(idx_rebind, "New.run_extend") == []
    assert _uses(idx_rebind, "Old.run_other") == []
    assert [ref for ref in idx_rebind.references.get(f"{M}::f_other", ()) if ref.kind == CALL] == []

    # 2. 7 类复合场景全交换对照：f1 仅在 Old 时走主位，f2 仅在 New 时走主位，严禁串槽
    for fn_name in (
        "s1_list_map_list",
        "s2_list_map_tuple",
        "s3_var_map_list",
        "s4_tuple_subscript",
        "s5_dict_subscript",
        "s6_tuple_unpack",
        "s7_partial_call",
    ):
        swap_src = textwrap.dedent(
            f"""
            from core import util

            class Old:
                def run1(self): return 1
                def run2(self): return 2

            class New:
                def run1(self): return 3
                def run2(self): return 4

            dispatch = Old()

            def f1(*_a): return dispatch.run1()
            def f2(*_a): return dispatch.run2()

            util.{fn_name}(f1, f2)
            dispatch = New()
            util.{fn_name}(f2, f1)
            """
        ).lstrip("\n")
        idx_s = _index(tmp_path / f"b2_2_{fn_name}", {U: util_src, M: swap_src})
        assert _uses(idx_s, "Old.run1") == [(CALL, f"{M}::f1")], fn_name
        assert _uses(idx_s, "New.run1") == [], fn_name
        assert _uses(idx_s, "New.run2") == [(CALL, f"{M}::f2")], fn_name
        assert _uses(idx_s, "Old.run2") == [], fn_name


def test_b2_3_empty_and_single_element_callback_short_circuit(tmp_path):
    src = textwrap.dedent(
        """
        from functools import reduce

        def dead_reduce_list(a, b): return a + b
        def dead_reduce_tup(a, b): return a + b
        def dead_sorted_tup(x): return x
        def dead_list_sort(x): return x
        def dead_max_empty(x): return x

        def live_reduce_init_none(a, b): return b
        def live_reduce_two(a, b): return a + b
        def live_reduce_mut_append(a, b): return a + b
        def live_reduce_mut_mul(a, b): return a + b
        def live_reduce_mut_iadd(a, b): return a + b
        def live_sorted_single(x): return x
        def live_sort_single(x): return x
        def live_min_single(x): return x
        def live_reduce_unknown(a, b): return a + b

        # 短路零调用
        reduce(dead_reduce_list, [1])
        reduce(dead_reduce_tup, (1,))
        sorted((), key=dead_sorted_tup)
        [].sort(key=dead_list_sort)
        max((), default=0, key=dead_max_empty)

        # 真实调用保留
        reduce(live_reduce_init_none, [1], None)
        reduce(live_reduce_two, [1, 2])
        xs1 = [1]
        xs1.append(2)
        reduce(live_reduce_mut_append, xs1)
        xs2 = [1]
        xs2 *= 2
        reduce(live_reduce_mut_mul, xs2)
        xs3 = [1]
        xs3 += [2]
        reduce(live_reduce_mut_iadd, xs3)
        sorted([1], key=live_sorted_single)
        [1].sort(key=live_sort_single)
        min([1], key=live_min_single)

        def with_unknown(xs):
            return reduce(live_reduce_unknown, xs)
        """
    ).lstrip("\n")
    idx = _index(tmp_path / "b2_3_short_circuit", {M: src})
    for dead_fn in (
        "dead_reduce_list",
        "dead_reduce_tup",
        "dead_sorted_tup",
        "dead_list_sort",
        "dead_max_empty",
    ):
        assert [ref for ref in idx.references.get(f"{M}::{dead_fn}", ()) if ref.kind == CALL] == [], dead_fn
    for live_fn in (
        "live_reduce_init_none",
        "live_reduce_two",
        "live_reduce_mut_append",
        "live_reduce_mut_mul",
        "live_reduce_mut_iadd",
        "live_sorted_single",
        "live_sort_single",
        "live_min_single",
        "live_reduce_unknown",
    ):
        assert [ref for ref in idx.references.get(f"{M}::{live_fn}", ()) if ref.kind == CALL], live_fn


def _exec_isolated_pkg(modules: dict) -> dict:
    """在隔离内存模块表下以 ``compile(..., dont_inherit=True)`` 真实执行 Python 3.8.10 夹具源码。"""
    saved = {}
    created = []
    pkg_name = "dcu_exec_pkg"
    pkg_mod = types.ModuleType(pkg_name)
    pkg_mod.__path__ = []  # type: ignore[attr-defined]
    sys.modules[pkg_name] = pkg_mod
    created.append(pkg_name)
    last_ns: dict = {}
    try:
        for mod_name, src in modules.items():
            full = f"{pkg_name}.{mod_name}"
            if full in sys.modules:
                saved[full] = sys.modules[full]
            mod = types.ModuleType(full)
            sys.modules[full] = mod
            setattr(pkg_mod, mod_name, mod)
            created.append(full)
            rewritten = src.replace("from core import ", f"from {pkg_name} import ")
            exec(compile(rewritten, f"{mod_name}.py", "exec", dont_inherit=True), mod.__dict__)
            last_ns = mod.__dict__
        return last_ns
    finally:
        for name in reversed(created):
            if name in saved:
                sys.modules[name] = saved[name]
            else:
                sys.modules.pop(name, None)


def test_d1_overload_comp_slice_tc_and_genexp_timing(tmp_path):
    # 1. 急切推导式 / Py3.8 下标切片 / 非 future 注解 / 生成器延后重绑消费 + TYPE_CHECKING 静态分支不污染运行期函数
    src = textwrap.dedent(
        """
        from typing import TYPE_CHECKING, overload

        class Target:
            def run(self, flag=False):
                return flag

        def custom(fn):
            return fn

        def rebind_ov():
            global overload
            overload = custom
            return 0

        def tc_only_target():
            @overload
            def pick(x: int) -> int: ...

            def pick(x):
                return x

            return pick(1)

        if TYPE_CHECKING:
            overload = custom
            tc_only_target()

            @overload
            def tc_stub(x: int) -> int: ...

        TC_RES = tc_only_target()

        # 生成器构造在重绑前，消费在重绑后：消费时 overload 已为 custom，故 real_after_gen 保留并恢复 Target.run(flag=True)
        def make_after_gen():
            @overload
            def real_after_gen():
                return Target().run(True)

            return real_after_gen()

        gen = (make_after_gen() for _ in [1])

        class Grid:
            def __getitem__(self, item):
                return item

        _ = [rebind_ov() for _ in [1]]
        _ = Grid()[rebind_ov():rebind_ov(), rebind_ov()]

        def ann_rebind(x: (rebind_ov(), int)[1]):
            return x

        RES = (list(gen), ann_rebind(1), TC_RES)
        """
    ).lstrip("\n")
    ns = _exec_isolated_pkg({"m": src})
    assert ns["RES"] == ([True], 1, 1)

    idx = _index(tmp_path / "d1_combo", {M: src})
    # 生成器延后消费后 real_after_gen 不被误分类为存根，Target.run 恢复 flag=True 调用
    run_calls = [ref for ref in idx.references.get(f"{M}::Target.run", ()) if ref.kind == CALL]
    assert len(run_calls) == 1
    assert run_calls[0].binding is not None
    flag_orig = dict(run_calls[0].binding.arguments)["flag"]
    assert any(isinstance(s.expr, ast.Constant) and s.expr.value is True for s in flag_orig.sources)
    # 静态分支内 overload=custom + tc_only_target() 绝不污染运行期 tc_only_target.<locals>.pick 的实现行号
    assert f"{M}::tc_only_target.<locals>.pick" in idx.functions
    assert idx.functions[f"{M}::tc_only_target.<locals>.pick"].line == 19
    assert not any("@17" in q for q in idx.functions)
    # 静态分支内自身声明的 tc_stub 因之前 overload=custom 而非标准存根；独立测试静态分支内标准 @overload 存根分类
    tc_std_src = textwrap.dedent(
        """
        from typing import TYPE_CHECKING, overload

        if TYPE_CHECKING:
            @overload
            def tc_stub(x: int) -> int: ...

        def tc_stub(x):
            return x
        """
    ).lstrip("\n")
    tc_mod = ModuleInfo(M, parse_source(tc_std_src, M))
    tc_stub_nodes = sorted(
        (node for node in ast.walk(tc_mod.tree) if isinstance(node, ast.FunctionDef) and node.name == "tc_stub"),
        key=lambda n: n.lineno,
    )
    assert len(tc_stub_nodes) == 2
    assert id(tc_stub_nodes[0]) in tc_mod.overload_stub_nodes
    assert id(tc_stub_nodes[1]) not in tc_mod.overload_stub_nodes

    # 2. 独立核验急切推导式、Py3.8 ExtSlice、非 future 注解与 for 消费生成器各自触发重绑，不误判为存根并恢复调用
    for label, trigger in (
        ("listcomp", "_ = [rebind_ov() for _ in [1]]"),
        ("dictcomp", "_ = {k: rebind_ov() for k in [1]}"),
        ("extslice", "_ = Grid()[0:1, rebind_ov()]"),
        ("eager_ann", "def f_ann(x: (rebind_ov(), int)[1]): return x"),
        ("gen_for", "g = (rebind_ov() for _ in [1])\nfor _ in g: pass"),
    ):
        case_src = (
            textwrap.dedent(
                """
                from typing import overload

                def custom(fn):
                    return fn

                def rebind_ov():
                    global overload
                    overload = custom
                    return 0

                class Grid:
                    def __getitem__(self, item):
                        return item
                """
            ).lstrip("\n")
            + f"\n{trigger}\n\n"
            + textwrap.dedent(
                """
                def run_case():
                    @overload
                    def kept():
                        return 7

                    return kept()

                OUT = run_case()
                """
            ).lstrip("\n")
        )
        c_ns = _exec_isolated_pkg({"m": case_src})
        assert c_ns["OUT"] == 7, label
        c_mod = ModuleInfo(M, parse_source(case_src, M))
        kept_nodes = [
            node for node in ast.walk(c_mod.tree) if isinstance(node, ast.FunctionDef) and node.name == "kept"
        ]
        assert len(kept_nodes) == 1 and id(kept_nodes[0]) not in c_mod.overload_stub_nodes, label
        c_idx = _index(tmp_path / f"d1_{label}", {M: case_src})
        kept_qual = f"{M}::run_case.<locals>.kept"
        assert kept_qual in c_idx.functions, label
        assert [ref for ref in c_idx.references.get(kept_qual, ()) if ref.kind == CALL], label


def test_d2_compound_target_data_separation_and_late_rebind(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        def relay(fn):
            return fn()

        def relay_deep(fn):
            return relay(fn)

        def apply_cb(cb):
            return cb()

        def consume_discard(it):
            list(it)
            return None

        def consume_return(it):
            return list(it)
        """
    ).lstrip("\n")

    # 1. relay(partial(cb, other)) 与 consume_discard(map/filter(cb, [other])) 严禁把数据槽混入外层目标串槽
    no_cross_src = textwrap.dedent(
        """
        from functools import partial
        from core import util

        class Old:
            def r1(self): return 1
            def r2(self): return 2

        class New:
            def r1(self): return 3
            def r2(self): return 4

        dispatch = Old()

        def f1(*_a): return dispatch.r1()
        def f2(*_a): return dispatch.r2()

        util.relay(partial(f1, f2))
        util.consume_discard(map(f1, [f2]))
        util.consume_discard(filter(f1, [f2]))
        dispatch = New()
        util.relay(partial(f2, f1))
        util.consume_discard(map(f2, [f1]))
        util.consume_discard(filter(f2, [f1]))
        """
    ).lstrip("\n")
    _exec_isolated_pkg({"util": util_src, "m": no_cross_src})
    idx_nc = _index(tmp_path / "d2_no_cross", {U: util_src, M: no_cross_src})
    assert _uses(idx_nc, "Old.r1") == [(CALL, f"{M}::f1")]
    assert _uses(idx_nc, "New.r1") == []
    assert _uses(idx_nc, "New.r2") == [(CALL, f"{M}::f2")]
    assert _uses(idx_nc, "Old.r2") == []

    # 2. 构造 partial / map / filter 后重绑再传参（含多层 relay_deep），真实被调内嵌数据必须读取 New 而非 Old
    late_src = textwrap.dedent(
        """
        from functools import partial
        from core import util

        class Old:
            def rp(self): return 1
            def rm(self): return 2
            def rf(self): return 3

        class New:
            def rp(self): return 4
            def rm(self): return 5
            def rf(self): return 6

        dispatch = Old()

        def inner_p(): return dispatch.rp()
        def inner_m(): return dispatch.rm()
        def inner_f(): return dispatch.rf()

        p = partial(util.apply_cb, inner_p)
        m_it = map(util.apply_cb, [inner_m])
        f_it = filter(util.apply_cb, [inner_f])
        dispatch = New()
        OUT = (util.relay_deep(p), util.consume_discard(m_it), util.consume_discard(f_it))
        """
    ).lstrip("\n")
    l_ns = _exec_isolated_pkg({"util": util_src, "m": late_src})
    assert l_ns["OUT"] == (4, None, None)
    idx_late = _index(tmp_path / "d2_late", {U: util_src, M: late_src})
    assert _uses(idx_late, "New.rp") == [(CALL, f"{M}::inner_p")]
    assert _uses(idx_late, "Old.rp") == []
    assert _uses(idx_late, "New.rm") == [(CALL, f"{M}::inner_m")]
    assert _uses(idx_late, "Old.rm") == []
    assert _uses(idx_late, "New.rf") == [(CALL, f"{M}::inner_f")]
    assert _uses(idx_late, "Old.rf") == []


def test_d3_iter_next_reversed_tuple_and_dict_views_sync_sources(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        def via_next_iter(it):
            return next(iter(it))()

        def via_next_iter_list(bridge):
            return next(iter([bridge]))()

        def via_next_reversed(it):
            return next(reversed(it))()

        def via_tuple_for(it):
            for fn in (it,):
                return fn()

        def via_dict_copy(d):
            c = d.copy()
            return c["fn"]()

        def via_dict_values(d):
            for fn in d.values():
                return fn()

        def via_dict_items(d):
            for _k, fn in d.items():
                return fn()

        def via_zip_first_only(xs, ys):
            for a, _b in zip(xs, ys):
                return a()
        """
    ).lstrip("\n")
    src = textwrap.dedent(
        """
        from core import util

        class Old:
            def run(self): return 1
            def other(self): return 2

        class New:
            def run(self): return 3
            def other(self): return 4

        dispatch = Old()

        def f_next(): return dispatch.run()
        def f_bridge(): return dispatch.run()
        def f_rev(): return dispatch.run()
        def f_tup(): return dispatch.run()
        def f_copy(): return dispatch.run()
        def f_vals(): return dispatch.run()
        def f_items(): return dispatch.run()
        def f_zip1(): return dispatch.run()
        def f_zip2(): return dispatch.other()

        OUT = (
            util.via_next_iter([f_next]),
            util.via_next_iter_list(f_bridge),
            util.via_next_reversed([f_rev]),
            util.via_tuple_for(f_tup),
            util.via_dict_copy({"fn": f_copy}),
            util.via_dict_values({"fn": f_vals}),
            util.via_dict_items({"fn": f_items}),
            util.via_zip_first_only([f_zip1], [f_zip2]),
        )
        dispatch = New()
        """
    ).lstrip("\n")
    ns = _exec_isolated_pkg({"util": util_src, "m": src})
    assert ns["OUT"] == (1, 1, 1, 1, 1, 1, 1, 1)
    idx = _index(tmp_path / "d3_sources", {U: util_src, M: src})
    assert _uses(idx, "Old.run") == [
        (CALL, f"{M}::f_bridge"),
        (CALL, f"{M}::f_copy"),
        (CALL, f"{M}::f_items"),
        (CALL, f"{M}::f_next"),
        (CALL, f"{M}::f_rev"),
        (CALL, f"{M}::f_tup"),
        (CALL, f"{M}::f_vals"),
        (CALL, f"{M}::f_zip1"),
    ]
    assert _uses(idx, "New.run") == []
    assert _uses(idx, "Old.other") == []
    assert [ref for ref in idx.references.get(f"{M}::f_zip2", ()) if ref.kind == CALL] == []


def test_d4_genexp_laziness_cross_unit_rebind_and_consumers(tmp_path):
    U = _p("core", "util.py")
    util_src = textwrap.dedent(
        """
        def consume(it):
            return list(it)

        def ignore(it):
            return None

        def call_all(it):
            return [fn() for fn in it]
        """
    ).lstrip("\n")
    src = textwrap.dedent(
        """
        from core import util

        class IterBox:
            def __init__(self, vals):
                self._vals = list(vals)
            def __iter__(self):
                return self
            def __next__(self):
                if not self._vals:
                    raise StopIteration
                return self._vals.pop(0)

        def dead_zip_empty(x): return x + 1
        def live_zip_right(x): return x + 1
        def live_zip_left(x): return x + 1
        def dead_unconsumed(x): return x + 1
        def dead_ignored(x): return x + 1
        def live_join(x): return str(x)
        def live_fromkeys(x): return x

        # 1. zip 短路与未消费生成器零回调
        A = list(zip([], (dead_zip_empty(x) for x in IterBox([1]))))
        B = list(zip([1], (live_zip_right(x) for x in IterBox([1]))))
        C = list(zip((live_zip_left(x) for x in IterBox([1])), []))
        _unused = (dead_unconsumed(x) for x in [1])
        util.ignore((dead_ignored(x) for x in [1]))

        # 2. 字符串字面量 join 与 dict.fromkeys 真实消费路径
        J = ",".join(live_join(x) for x in [1, 2])
        K = dict.fromkeys(live_fromkeys(x) for x in [1, 2])

        # 3. 创建后重绑再交给外部函数消费（含先 ignore 再重绑再 consume、传出后再重绑、以及 return 后消费）
        class Old:
            def run_pass(self): return 10
            def run_ret(self): return 20
            def run_cb(self): return 30
            def run_after(self): return 40

        class New:
            def run_pass(self): return 11
            def run_ret(self): return 21
            def run_cb(self): return 31
            def run_after(self): return 41

        dispatch = Old()
        g_pass = (dispatch.run_pass() for _ in [1])
        util.ignore(g_pass)
        dispatch = New()
        P = util.consume(g_pass)

        def make_ret():
            local_d = Old()
            g = (local_d.run_ret() for _ in [1])
            box = [g]
            local_d = New()
            return box

        R = list(make_ret()[0])

        def cb_fn():
            return dispatch.run_cb()

        dispatch = Old()
        g_cb = (cb_fn for _ in [1])
        dispatch = New()
        CB = util.call_all(g_cb)

        dispatch = Old()
        g_before = (dispatch.run_after() for _ in [1])
        BF = util.consume(g_before)
        dispatch = New()

        OUT = (A, B, C, J, sorted(K), P, R, CB, BF)
        """
    ).lstrip("\n")
    ns = _exec_isolated_pkg({"util": util_src, "m": src})
    assert ns["OUT"] == ([], [(1, 2)], [], "1,2", [1, 2], [11], [21], [31], [40])
    idx = _index(tmp_path / "d4_genexp", {U: util_src, M: src})
    for dead_fn in ("dead_zip_empty", "dead_unconsumed", "dead_ignored"):
        assert [ref for ref in idx.references.get(f"{M}::{dead_fn}", ()) if ref.kind == CALL] == [], dead_fn
    for live_fn in ("live_zip_right", "live_zip_left", "live_join", "live_fromkeys"):
        assert [ref for ref in idx.references.get(f"{M}::{live_fn}", ()) if ref.kind == CALL], live_fn
    assert _uses(idx, "New.run_pass") == [(CALL, "<module>")]
    assert _uses(idx, "Old.run_pass") == []
    assert _uses(idx, "New.run_ret") == [(CALL, f"{M}::make_ret")]
    assert _uses(idx, "Old.run_ret") == []
    assert _uses(idx, "New.run_cb") == [(CALL, f"{M}::cb_fn")]
    assert _uses(idx, "Old.run_cb") == []
    assert _uses(idx, "Old.run_after") == [(CALL, "<module>")]
    assert _uses(idx, "New.run_after") == []


def test_d5_len_cap_subscript_slice_update_list_and_range_branch(tmp_path):
    src = textwrap.dedent(
        """
        from functools import reduce

        def dead_index_overwrite(a, b): return a + b
        def dead_slice_empty(x): return x
        def dead_set_single(a, b): return a + b
        def dead_list_single(a, b): return a + b
        def dead_list_empty(x): return x
        def dead_set_ctor_single(a, b): return a + b

        def live_slice_two(a, b): return a + b
        def live_set_two_args(a, b): return a + b
        def live_range_branch(a, b): return a + b
        def live_overwritten_fn(): return 99

        # 1. 单下标覆写 count=0（不误涨长度），但仍更新元素值与来源
        xs_single = [1]
        xs_single[0] = 2
        R1 = reduce(dead_index_overwrite, xs_single)
        fn_box = [None]
        fn_box[0] = live_overwritten_fn
        R_FN = fn_box[0]()

        # 2. 切片赋值按 RHS 上界更新
        xs_empty = []
        xs_empty[:] = []
        R2 = sorted(xs_empty, key=dead_slice_empty)
        xs_slice = []
        xs_slice[:] = [1, 2]
        R3 = reduce(live_slice_two, xs_slice)

        # 3. set.update 多参数累加封顶 2
        s_one = set()
        s_one.update([], [1])
        R4 = reduce(dead_set_single, s_one)
        s_two = set()
        s_two.update([1], [2])
        R5 = reduce(live_set_two_args, s_two)

        # 4. list(x) / set(x) 传参同样构造真实 Site 保留上界
        R6 = reduce(dead_list_single, list([1]))
        R7 = sorted(list([]), key=dead_list_empty)
        R8 = reduce(dead_set_ctor_single, set([1]))

        # 5. [1] if single else range(2) 未知可迭代分支合流保留上界 2
        def pick_branch(single):
            seq = [1] if single else range(2)
            return reduce(live_range_branch, seq)

        OUT = (R1, R_FN, R2, R3, R4, R5, R6, R7, R8, pick_branch(True), pick_branch(False))
        """
    ).lstrip("\n")
    ns = _exec_isolated_pkg({"m": src})
    assert ns["OUT"] == (2, 99, [], 3, 1, 3, 1, [], 1, 1, 1)
    idx = _index(tmp_path / "d5_len_cap", {M: src})
    for dead_fn in (
        "dead_index_overwrite",
        "dead_slice_empty",
        "dead_set_single",
        "dead_list_single",
        "dead_list_empty",
        "dead_set_ctor_single",
    ):
        assert [ref for ref in idx.references.get(f"{M}::{dead_fn}", ()) if ref.kind == CALL] == [], dead_fn
    for live_fn in ("live_slice_two", "live_set_two_args", "live_range_branch", "live_overwritten_fn"):
        assert [ref for ref in idx.references.get(f"{M}::{live_fn}", ()) if ref.kind == CALL], live_fn


def test_flask_request_max_content_length_callback_requires_real_base(tmp_path):
    req_file = _p("core", "req.py")
    _write(tmp_path, _p("core", "__init__.py"), "")
    _write(
        tmp_path,
        req_file,
        """
        from flask import Request

        class CustomRequest(Request):
            @property
            def max_content_length(self):
                return super().max_content_length

            @property
            def unused_limit(self):
                return 0

        class MethodRequest(Request):
            def max_content_length(self):
                return 0

        class PlainRequest:
            @property
            def max_content_length(self):
                return 0
    """,
    )
    index = build_reference_index(str(tmp_path), {}, [req_file], CodeRoles(role_of, TEST))
    assert _uses(index, "CustomRequest.max_content_length", req_file) == [(CALLBACK, "<module>")]
    assert _uses(index, "CustomRequest.unused_limit", req_file) == []
    assert _uses(index, "MethodRequest.max_content_length", req_file) == []
    assert _uses(index, "PlainRequest.max_content_length", req_file) == []

    result = scanner.scan(str(tmp_path), mode="quick")
    dead = {entry["path"] for entry in result["entries"] if entry["kind"] == "suspect_dead"}
    assert f"{req_file}::PlainRequest.max_content_length" in dead
    assert f"{req_file}::CustomRequest.unused_limit" in dead
    assert f"{req_file}::MethodRequest.max_content_length" in dead
    assert f"{req_file}::CustomRequest.max_content_length" not in dead
