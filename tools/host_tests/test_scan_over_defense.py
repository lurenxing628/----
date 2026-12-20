"""Host-only contracts for tools.scan_over_defense; these tests do not enter the product gate."""

from __future__ import annotations

import json
import re
import textwrap

from tools import over_defense_comments as comments
from tools import over_defense_findings as findings
from tools import scan_over_defense as scanner

PROD_SAMPLE = '''
import os
from copy import copy


class Holder:
    def __init__(self):
        self._value = 1

    def derive(self):
        derived = Holder()
        derived._value = 2
        return derived

    @classmethod
    def build(cls):
        built = cls.__new__(cls)
        built._value = 3
        return built

    def zz_unused_method(self):
        return self._value


def reflect_examples(obj, settings, name):
    first = getattr(obj, "zz_attr", None)
    second = hasattr(settings, "flag")
    third = getattr(os, "sep")
    fourth = getattr(obj, name)
    return first, second, third, fourth


def overwrite(value, keep):
    """The docstring is skipped before looking at the first statement."""
    value = compute_default()
    return value, keep


def reuse(value):
    value = value + 1
    return value


def read_first(value):
    print(value)
    value = 2
    return value


def compute_default():
    return 0


def smuggle(target, payload):
    target._cache = payload
    target._count += 1
    target._left, target._right = payload
    target.public = payload
    target.__mangled = payload
    os._zz_patch = payload
    cloned = copy(target)
    cloned._cache = None
    return cloned


module_holder = Holder()
module_holder._value = 9


def zz_dead_helper():
    return 1


def zz_only_tested_helper():
    return 2


def zz_tool_used_helper():
    return 3


def zz_frontend_used_helper():
    return 4


def zz_host_tested_helper():
    return 9


def zz_root_script_helper():
    return 10


def register(func):
    return func


@register
def zz_decorated_hook():
    return 5


def outer():
    def zz_nested_unused():
        return 6
    return 7


def abc():
    return 8


EXAMPLE = Holder().derive()
__all__ = ["reflect_examples", "overwrite", "reuse", "read_first", "smuggle", "outer"]
'''

FRONTEND_COMPONENT = """
// backend helper mentioned by a contract string: zz_frontend_used_helper
export function Comp({ command, adapter }) {
  if (command.phase === 'rejected' && typeof command.reset === 'function') command.reset();
  if (typeof command.reset === "function") command.reset();
  if (typeof adapter.lookup === 'function') adapter.lookup();
}
"""


def _write(root, rel_path, text):
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")


def _mini_repo(root):
    _write(root, "core/__init__.py", "")
    _write(root, "core/sample.py", PROD_SAMPLE)
    _write(root, "core/dup_a.py", "def zz_duplicate_name():\n    return 1\n")
    _write(root, "core/dup_b.py", "def zz_duplicate_name():\n    return 2\n")
    _write(root, "tests/test_sample.py", """
        from core.sample import zz_only_tested_helper


        def test_helper():
            assert zz_only_tested_helper() == 2
    """)
    _write(root, "tools/gen_doc.py", """
        from core.sample import zz_tool_used_helper

        print(zz_tool_used_helper())
    """)
    _write(root, _p("tools/host_tests", "test_gen_doc.py"), """
        from core.sample import zz_host_tested_helper


        def test_host_helper():
            assert zz_host_tested_helper() == 9
    """)
    _write(root, "release_check.py", """
        from core.sample import zz_root_script_helper

        print(zz_root_script_helper())
    """)
    _write(root, "frontend/workbench/app/Comp.jsx", FRONTEND_COMPONENT)
    _write(root, "frontend/workbench/prototype/Proto.jsx", "if (typeof command.reset === 'function') command.reset();\n")


def _by_kind(result):
    grouped = {}
    for entry in result["entries"]:
        grouped.setdefault(entry["kind"], []).append(entry)
    return grouped


def _symbols(grouped, kind):
    return sorted(symbol for entry in grouped.get(kind, []) for symbol in entry["symbols"])


def test_scan_hits_each_signal_and_skips_exemptions(tmp_path):
    _mini_repo(tmp_path)
    result = scanner.scan(str(tmp_path))
    grouped = _by_kind(result)

    assert result["kind_totals"] == {
        "internal_reflect_literal": 2,
        "param_overwritten": 1,
        "zero_ref_func": 2,
        "test_only_func": 2,
        "foreign_private_attr_assign": 4,
        "dict_subscript_write": 0,
        "js_typeof_command_reset": 2,
        "js_raw_fetch": 0,
        "js_raw_write_expiry": 0,
        "excuse_comment": 0,
        "suppression_or_todo_comment": 0,
        "test_vacuous_assertion": 0,
    }
    # 扫描文件数是生产、测试角色 Python 加前端 app；引用文件数是测试与宿主工具角色 Python。
    assert (result["file_count"], result["reference_file_count"]) == (7, 4)
    assert _symbols(grouped, "internal_reflect_literal") == ["getattr:zz_attr", "hasattr:flag"]
    assert _symbols(grouped, "param_overwritten") == ["overwrite(value)"]
    assert _symbols(grouped, "zero_ref_func") == ["zz_dead_helper", "zz_unused_method"]
    # tools/host_tests 归测试角色；仓库根下的工具脚本归宿主工具角色，它的引用让函数算在用。
    assert _symbols(grouped, "test_only_func") == ["zz_host_tested_helper", "zz_only_tested_helper"]
    assert _symbols(grouped, "foreign_private_attr_assign") == [
        "target._cache", "target._count", "target._left", "target._right",
    ]
    assert [(entry["path"], entry["lines"]) for entry in grouped["js_typeof_command_reset"]] == [
        ("frontend/workbench/app/Comp.jsx", [3, 4]),
    ]
    assert {entry["path"] for entry in grouped["internal_reflect_literal"]} == {"core/sample.py"}


PRESCRIPTION_LINE = re.compile(
    r"\[(?P<code>OD-[A-Z0-9]+)\] (?P<place>[^｜]+)｜事实：(?P<fact>[^｜]+)｜源头修法：[^｜]+｜禁止修法：[^｜]+"
)

COMMENT_PROD_SAMPLE = """
\"\"\"模块说明里的兜底与 TODO 不是注释。\"\"\"
MESSAGE = "# 兜底 workaround TODO noqa"


def pick(value):  # 为了兼容旧调用方
    # Just In Case the caller forgets
    return value  # noqa: E501


def typed():
    return 1  # type: ignore[return-value]


# todo: 以后再改
# 已做完的 TODOs 与 xxxlarge 不是待办标记
"""

COMMENT_FRONTEND_SAMPLE = r"""
const url = 'http://host/path'; // 兜底
const text = "/* workaround */ // TODO";
const tpl = `${'// TODO'} ${ { a: `/* 兜底 */` }.a } // HACK`;
const re = /\/\/ TODO/;
const ratio = total / count / 2;
/* eslint-disable no-console */
export function Comp() {
  return (
    <div title="// HACK">
      {/* @ts-ignore 临时绕过 */}
    </div>
  ); // FIXME 防御性
}
/**
 * 说明
 * workaround：多行注释按命中词所在的行报
 */
"""


def _comment_repo(root):
    _write(root, _p("core", "comments.py"), COMMENT_PROD_SAMPLE)
    _write(root, _p("frontend/workbench/app", "Comments.jsx"), COMMENT_FRONTEND_SAMPLE)
    # 注释规则只看生产 Python 与前端 app：测试、宿主工具与原型目录不查。
    _write(root, _p("tests", "test_comments.py"), "def test_ok():\n    assert True  # noqa: S101 兜底\n")
    _write(root, _p("tools", "gen.py"), "VALUE = 1  # TODO workaround\n")
    _write(root, _p("frontend/workbench/prototype", "Proto.jsx"), "// TODO 兜底\n")


def _hits(result, kind):
    return sorted(
        (entry["path"], line)
        for entry in result["entries"] if entry["kind"] == kind
        for line in entry["lines"]
    )


def test_comment_rules_hit_real_comments_only(tmp_path):
    _comment_repo(tmp_path)
    result = scanner.scan(str(tmp_path))
    grouped = _by_kind(result)
    prod, front = _p("core", "comments.py"), _p("frontend/workbench/app", "Comments.jsx")

    assert _hits(result, "excuse_comment") == [
        (prod, 5), (prod, 6), (front, 1), (front, 10), (front, 12), (front, 16),
    ]
    assert _symbols(grouped, "excuse_comment") == sorted(["Just In Case", "workaround", "兜底", "临时绕过", "为了兼容", "防御性"])
    assert _hits(result, "suppression_or_todo_comment") == [
        (prod, 7), (prod, 11), (prod, 14), (front, 6), (front, 10), (front, 12),
    ]
    assert _symbols(grouped, "suppression_or_todo_comment") == [
        "@ts-ignore", "FIXME", "eslint-disable", "noqa", "todo", "type: ignore",
    ]


def test_js_comment_lexer_skips_strings_templates_and_regex_literals():
    text = textwrap.dedent(COMMENT_FRONTEND_SAMPLE).lstrip("\n")
    assert [(line, comment.split()[1]) for line, comment in comments.js_comments(text)] == [
        (1, "兜底"), (6, "eslint-disable"), (10, "@ts-ignore"), (12, "FIXME"), (14, "*"),
    ]
    # 后缀 ++ 之后的 / 是除号，`</span>` 之后照常识别注释，`${}` 里的对象字面量花括号不提前结束插值。
    assert comments.js_comments("x = a++ / 2; // c1\nreturn <a>{`${{ k: '}' }.k}`}</a>; // c2\n") == [
        (1, "// c1"), (2, "// c2"),
    ]


LEXER_BOUNDARY_SAMPLE = """
export function Note({ ok, name, hours, total }) {
  const share = hours /* 班内 */ / total; // 兜底
  const label = <span>Don't</span>; // TODO
  if (ok) /["']/.test(name); // TODO 'quoted'
  const link = <code>https://example.org/TODO</code>;
  const tip = (
    <abbr
      title='第一行
        // TODO 属性值的第二行'
    />
  );
  return [label, share, link, tip];
}
"""


def test_js_comment_lexer_tracks_jsx_text_division_and_control_parens():
    text = textwrap.dedent(LEXER_BOUNDARY_SAMPLE).lstrip("\n")
    # JSX 文本里的撇号与网址、跨行属性值里的 // 都不是注释；块注释之后的 / 仍是除号；if (...) 之后的 / 开始正则。
    assert comments.js_comments(text) == [(2, "/* 班内 */"), (2, "// 兜底"), (3, "// TODO"), (4, "// TODO 'quoted'")]
    assert [(hit.line, hit.kind, hit.symbol) for hit in comments.frontend_comment_hits("Note.jsx", text)] == [
        (2, "excuse_comment", "兜底"),
        (3, "suppression_or_todo_comment", "TODO"),
        (4, "suppression_or_todo_comment", "TODO"),
    ]


def test_js_comment_lexer_keeps_context_across_comments_default_and_unpaired_closers():
    # 控制流关键字与括号之间隔着注释仍是控制流括号，其后的 / 开始正则：`[)]` 不闭合括号，`["']` 不开字符串。
    assert comments.js_comments("if /* 校验 */ (ok) /[)]/.test(x); // TODO\n") == [(1, "/* 校验 */"), (1, "// TODO")]
    assert comments.js_comments("if /* 校验 */ (ok) /[\"']/.test(x); // TODO 'q'\n") == [
        (1, "/* 校验 */"), (1, "// TODO 'q'"),
    ]
    # export default 之后的 < 是 JSX 开标签：标签体里的网址与撇号都不是注释。
    assert comments.frontend_comment_hits("Link.jsx", "export default <code>https://example.org/TODO</code>;\n") == []
    assert [(hit.line, hit.kind, hit.symbol) for hit in comments.frontend_comment_hits(
        "Label.jsx", "export default <span>Don't</span>; // TODO 'x'\n")] == [(1, "suppression_or_todo_comment", "TODO")]
    # 与栈顶对不上的 ) 和 } 不动栈，其后的注释照常检出。
    assert comments.js_comments(") // TODO\n") == [(1, "// TODO")]
    assert comments.js_comments("} // TODO\n") == [(1, "// TODO")]
    assert comments.js_comments("foo(} // TODO\n") == [(1, "// TODO")]


def test_python_comment_rule_treats_pyright_ignore_as_suppression():
    text = 'VALUE = load()  # pyright: ignore[reportUnknownVariableType]\nLABEL = "# pyright: ignore"\n'
    assert [(hit.line, hit.kind, hit.symbol) for hit in comments.python_comment_hits("note.py", text)] == [
        (1, "suppression_or_todo_comment", "pyright: ignore"),
    ]


VACUOUS_SAMPLE = """
import pytest

for _unused in ():  # 命中
    pass


def test_empty_literal_loops():
    for item in []:  # 命中
        assert item
    for key in {}:  # 命中
        assert key
    for value in set():  # 命中
        assert value
    for value in (1,):
        assert value


def test_swallowing_handlers():
    try:
        run()
    except Exception:  # 命中
        pass
    try:
        run()
    except:  # 命中
        ...
    try:
        run()
    except BaseException:  # 命中
        "ignored"


def pytest_sessionfinish():
    try:
        cleanup()
    except Exception:  # 命中
        pass


def test_precise_or_failing_handlers():
    try:
        run()
    except RuntimeError:
        pass
    try:
        run()
    except Exception:
        pass
    else:
        raise AssertionError("run() must fail")
    try:
        run()
    except Exception:
        pass
    else:
        pytest.fail("run() must fail")
    try:
        run()
    except Exception as exc:
        assert "boom" in str(exc)


def test_filtered_loops(rows, seen):
    for row in rows:  # 命中
        if row["kind"] == "target":
            assert row["value"] == 1
    with open_rows() as nested:
        for row in nested:  # 命中
            if row["kind"] in ("a", "b"):
                assert row["value"]
    for row in rows:
        if row["kind"] != "skip":
            assert row["value"]
    for row in rows:
        if row["kind"] not in ("skip",):
            assert row["value"]
    for row in rows:
        if row["value"] is not None:
            assert row["value"] > 0
    assert sum(1 for row in rows if row["kind"] == "counted") == 2
    for row in rows:
        if row["kind"] == "counted":
            assert row["value"]
    for row in rows:
        if row["kind"] == "target":
            assert row["value"]
        else:
            assert not row["value"]
    for row in rows:
        if row["kind"] == "target":
            assert row["value"]
            seen.append(row)


def filtered_helper(rows):
    for row in rows:
        if row["kind"] == "target":
            assert row["value"]
"""


def test_vacuous_assertion_rule_hits_only_deterministic_shapes(tmp_path):
    test_path, host_path = _p("tests", "test_vacuous.py"), _p("tools/host_tests", "test_host_vacuous.py")
    _write(tmp_path, test_path, VACUOUS_SAMPLE)
    _write(tmp_path, host_path, "def test_host():\n    for item in []:\n        assert item\n")
    # 测试空跑规则只看测试角色：生产代码里同样的写法不报。
    _write(tmp_path, _p("core", "loops.py"), "def run():\n    for item in []:\n        assert item\n")
    result = scanner.scan(str(tmp_path))

    expected = [
        index for index, line in enumerate(textwrap.dedent(VACUOUS_SAMPLE).lstrip("\n").splitlines(), 1)
        if line.endswith("# 命中")
    ]
    assert len(expected) == 10
    assert _hits(result, "test_vacuous_assertion") == [(test_path, line) for line in expected] + [(host_path, 2)]
    assert _symbols(_by_kind(result), "test_vacuous_assertion") == [
        "<模块>：for 遍历空字面量",
        "pytest_sessionfinish：except Exception 只有 pass",
        "test_empty_literal_loops：for 遍历空字面量",
        "test_filtered_loops：for 只在过滤命中时断言",
        "test_host：for 遍历空字面量",
        "test_swallowing_handlers：except BaseException 只有 pass",
        "test_swallowing_handlers：except Exception 只有 pass",
        "test_swallowing_handlers：except 只有 pass",
    ]


PROOF_SAMPLE = """
def test_proofs_that_do_not_count(rows, expected):
    assert all(row["value"] for row in rows if row["kind"] == "a")
    for row in rows:  # 命中
        if row["kind"] == "a":
            assert row["value"]
    assert rows, len([row for row in rows if row["kind"] == "b"]) >= 1
    for row in rows:  # 命中
        if row["kind"] == "b":
            assert row["value"]
    for row in rows:  # 命中
        if row["kind"] == "c":
            assert row["value"]
    assert sum(1 for row in rows if row["kind"] == "c") == 1
    assert sum(1 for row in rows if row["kind"] == "d") >= 0
    for row in rows:  # 命中
        if row["kind"] == "d":
            assert row["value"]
    assert len([row for row in rows if row["kind"] == "e"]) == 0
    for row in rows:  # 命中
        if row["kind"] == "e":
            assert row["value"]
    assert any(row["kind"] == "f" for row in rows)
    rows = reload(rows)
    for row in rows:  # 命中
        if row["kind"] == "f":
            assert row["value"]
    assert rows or any(row["kind"] == "g" for row in rows)
    for row in rows:  # 命中
        if row["kind"] == "g":
            assert row["value"]
    assert sum(1 for row in rows if row["kind"] == "h") >= True
    for row in rows:  # 命中
        if row["kind"] == "h":
            assert row["value"]
    assert [row for row in rows if row["kind"] == "i"] == [*expected]
    for row in rows:  # 命中
        if row["kind"] == "i":
            assert row["value"]


def test_proofs_that_count(rows, item):
    assert any(row["kind"] == "a" for row in rows)
    for row in rows:
        if row["kind"] == "a":
            assert row["value"]
    assert len([row for row in rows if row["kind"] == "b"]) >= 1
    for row in rows:
        if row["kind"] == "b":
            assert row["value"]
    assert [row for row in rows if row["kind"] == "c"] == [item]
    for row in rows:
        if row["kind"] == "c":
            assert row["value"]
    assert any(row["id"] for row in rows if row["kind"] == "d")
    assert rows
    for row in rows:
        if row["kind"] == "d":
            assert row["value"]
    assert rows and 0 < sum(1 for row in rows if row["kind"] == "e")
    for row in rows:
        if row["kind"] == "e":
            assert row["value"]


def test_handler_shapes(rows):
    try:
        run()
    except (ValueError, Exception):  # 命中
        pass
    try:
        run()
    except (ValueError, KeyError):
        pass
    try:
        run()
    except RuntimeError:
        for row in rows:  # 命中
            if row["kind"] == "z":
                assert row["value"]
"""


def test_filtered_loop_needs_nonempty_proof_right_before_it_and_tuple_handlers_count(tmp_path):
    path = _p("tests", "test_proofs.py")
    _write(tmp_path, path, PROOF_SAMPLE)
    result = scanner.scan(str(tmp_path))

    expected = [
        index for index, line in enumerate(textwrap.dedent(PROOF_SAMPLE).lstrip("\n").splitlines(), 1)
        if line.endswith("# 命中")
    ]
    # all(...)、assert 的 msg、循环之后的断言、>= 0 / == 0、中间隔着赋值、or 之下、布尔字面量、只有星号的字面量都不算证明。
    assert len(expected) == 11
    assert _hits(result, "test_vacuous_assertion") == [(path, line) for line in expected]
    assert _symbols(_by_kind(result), "test_vacuous_assertion") == [
        "test_handler_shapes：except Exception 只有 pass",
        "test_handler_shapes：for 只在过滤命中时断言",
        "test_proofs_that_do_not_count：for 只在过滤命中时断言",
    ]


def test_every_kind_has_a_four_part_prescription(tmp_path, capsys):
    assert {kind: rule.code for kind, rule in findings.PRESCRIPTIONS.items()} == {
        "internal_reflect_literal": "OD-REFLECT",
        "param_overwritten": "OD-PARAM",
        "zero_ref_func": "OD-ZEROREF",
        "test_only_func": "OD-TESTONLY",
        "foreign_private_attr_assign": "OD-PRIVATTR",
        "dict_subscript_write": "OD-DICTWRITE",
        "js_typeof_command_reset": "OD-JSRESET",
        "js_raw_fetch": "OD-JSFETCH",
        "js_raw_write_expiry": "OD-JSEXPIRY",
        "excuse_comment": "OD-C2",
        "suppression_or_todo_comment": "OD-C1",
        "test_vacuous_assertion": "OD-TV1",
    }

    _mini_repo(tmp_path)
    _comment_repo(tmp_path)
    _write(tmp_path, _p("frontend/workbench/app", "BadAsync.jsx"), """
        export function BadAsync({ data }) {
          fetch('/api/raw');
          return Date.parse(data.expires_at);
        }
    """)
    _write(tmp_path, _p("core", "dict_write.py"), """
        class BadCarrier:
            def seed(self):
                self.__dict__["cached"] = 1
    """)
    _write(tmp_path, _p("tests", "test_vacuous.py"), VACUOUS_SAMPLE)
    assert scanner.main(["--repo-root", str(tmp_path)]) == 0
    out_lines = capsys.readouterr().out.splitlines()
    result = scanner.scan(str(tmp_path))
    prescription_lines = [line for line in out_lines if line.startswith("[OD-")]
    # 文字输出在汇总之后逐条列出全部命中的处方。
    assert prescription_lines == [item["text"] for item in result["prescriptions"]]
    assert out_lines[-len(prescription_lines):] == prescription_lines
    matches = [PRESCRIPTION_LINE.fullmatch(line) for line in prescription_lines]
    assert all(match is not None for match in matches)
    assert {match["code"] for match in matches} == {rule.code for rule in findings.PRESCRIPTIONS.values()}
    assert any(line.startswith("[OD-C2] core/comments.py:5｜事实：注释含开脱说法“为了兼容”｜源头修法：") for line in out_lines)
    assert any(
        line.startswith("[OD-TV1] tests/test_vacuous.py:3｜事实：测试断言可能一次都不执行（<模块>：for 遍历空字面量）｜")
        for line in out_lines
    )


def test_frontend_fetch_and_write_expiry_rules_use_lexer_and_exemptions(tmp_path):
    clean_sample = r"""
        // fetch('/comment') Date.parse(data.expires_at)
        /* window.fetch('/block') Date.parse(preview.expires_at) */
        const s1 = "fetch('/str') Date.parse(data.expires_at)";
        const s2 = 'globalThis.fetch("/str2")';
        const tpl = `fetch('/tpl') Date.parse(data.expires_at)`;
        const re1 = /fetch\(/;
        const re2 = /Date\.parse\(data\.expires_at\)/;
        const cache = { fetch(key) { return key; }, async fetch(x) { return x; } };
        class Store { fetch(x) { return x; } async fetch(y) { return y; } }
        function fetch(x) { return x; }
        export function Clean({ api, currentSource, data, job }) {
          api.fetch('/method');
          api.
            fetch('/multiline-method');
          api?.fetch('/optional-method');
          const prefetch = x => x;
          prefetch('/ok');
          const jobDeadline = Date.parse(currentSource.job.expiresAt) + Date.parse(job.expiresAt);
          const other = Date.parse(data.created_at) + Number(Boolean(data.expires_at));
          return (
            <div title="fetch('/attr') Date.parse(data.expires_at)">
              fetch('/jsx-text') Date.parse(data.expires_at)
              {jobDeadline + other}
            </div>
          );
        }
    """
    violation_sample = r"""
        export function Bad({ data, url }) {
          fetch(url);
          window.fetch(url);
          globalThis.fetch(url);
          window?.fetch(url);
          globalThis?.fetch(url);
          const a = Date.parse(data.expires_at);
          const b = Date.parse(data['expires_at']);
          const c = Date.parse(data["expires_at"]);
          const d = Date.parse(data?.expires_at);
          const e = Date.parse(
            String(data ? data.expires_at : '')
          );
          const t1 = `${fetch(url)}`;
          const t2 = `${self.fetch('/tpl-expr')}`;
          return <button onClick={() => fetch('/jsx-expr')}>{a + b + c + d + e + t1.length + t2.length}</button>;
        }
    """
    _write(tmp_path, _p("frontend/workbench/app", "Clean.jsx"), clean_sample)
    _write(tmp_path, _p("frontend/workbench/app", "Bad.jsx"), violation_sample)
    # 唯一豁免文件内合法使用不误报
    _write(
        tmp_path,
        _p("frontend/workbench/app/shared/network", "transport.js"),
        "export async function read(url) { return fetch(url); }\n",
    )
    _write(
        tmp_path,
        _p("frontend/workbench/app/shared/session", "write-basis.js"),
        "export function check(data) { return Date.parse(data.expires_at); }\n",
    )
    # 原型目录不纳入 app 扫描范围
    _write(
        tmp_path,
        _p("frontend/workbench/prototype", "Proto.jsx"),
        "fetch('/proto'); Date.parse(data.expires_at);\n",
    )

    result = scanner.scan(str(tmp_path))
    bad_path = _p("frontend/workbench/app", "Bad.jsx")
    assert _hits(result, "js_raw_fetch") == [
        (bad_path, 2), (bad_path, 3), (bad_path, 4), (bad_path, 5), (bad_path, 6),
        (bad_path, 14), (bad_path, 15), (bad_path, 16),
    ]
    assert _hits(result, "js_raw_write_expiry") == [
        (bad_path, 7), (bad_path, 8), (bad_path, 9), (bad_path, 10), (bad_path, 11),
    ]
    rx_by_kind = {item["kind"]: item["text"] for item in result["prescriptions"]}
    assert PRESCRIPTION_LINE.fullmatch(rx_by_kind["js_raw_fetch"]) is not None
    assert PRESCRIPTION_LINE.fullmatch(rx_by_kind["js_raw_write_expiry"]) is not None
    assert "[OD-JSFETCH]" in rx_by_kind["js_raw_fetch"]
    assert "[OD-JSEXPIRY]" in rx_by_kind["js_raw_write_expiry"]
    assert "在 write-basis.js 之外手写写票预检过期解析" in rx_by_kind["js_raw_write_expiry"]


def test_render_comparison_prints_prescriptions_only_under_growth():
    from tools.boundary_baseline import compare_counts, render_comparison

    comparison = compare_counts(
        {("a.py", "k"): 2, ("b.py", "k"): 1, ("c.py", "k"): 1},
        {("a.py", "k"): 1, ("c.py", "k"): 2, ("d.py", "k"): 1},
    )
    prescriptions = {
        ("a.py", "k"): ["[X] a.py:1", "[X] a.py:2"],
        ("b.py", "k"): ["[X] b.py:3"],
        ("c.py", "k"): ["[X] c.py:4"],
    }
    assert render_comparison("r", comparison, prescriptions) == [
        "[r] 新增债务：b.py kind=k count=1",
        "  [X] b.py:3",
        "[r] 债务增加：a.py kind=k 1 -> 2",
        "  [X] a.py:1",
        "  [X] a.py:2",
        "[r] 基线条目已清理，请从基线移除（--refresh）：d.py kind=k count=1",
        "[r] 债务减少（建议 --refresh 收紧基线）：c.py kind=k 2 -> 1",
    ]
    assert render_comparison("r", comparison) == [
        line for line in render_comparison("r", comparison, prescriptions) if not line.startswith("  ")
    ]


def test_cli_refresh_then_fail_on_new_ratchet(tmp_path, capsys):
    _mini_repo(tmp_path)
    root = ["--repo-root", str(tmp_path)]

    assert scanner.main(root + ["--fail-on-new"]) == 2
    assert "基线缺失" in capsys.readouterr().err

    assert scanner.main(root + ["--refresh"]) == 0
    baseline_path = tmp_path / ".codestable" / "checkup" / "over_defense_baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert baseline["rule"] == "over_defense"
    assert sum(entry["count"] for entry in baseline["entries"]) == 13
    capsys.readouterr()

    assert scanner.main(root + ["--fail-on-new", "--quiet-when-clean"]) == 0
    assert capsys.readouterr().out == ""
    assert scanner.main(root + ["--fail-on-new"]) == 0
    assert "相对基线无新增债务" in capsys.readouterr().out

    _write(tmp_path, "core/extra.py", 'def run_extra(obj):\n    return getattr(obj, "late")\n\n\n__all__ = ["run_extra"]\n')
    with (tmp_path / "frontend/workbench/app/Comp.jsx").open("a", encoding="utf-8") as handle:
        handle.write("if (typeof command.reset === 'function') command.reset();\n")
    assert scanner.main(root + ["--fail-on-new"]) == 1
    lines = capsys.readouterr().out.splitlines()
    # 每条新增/增加的条目下紧跟该条目全部命中的处方行（增加的条目分不出哪一处是新的，全部列出）。
    new_at = lines.index("[over_defense] 新增债务：core/extra.py kind=internal_reflect_literal count=1")
    assert lines[new_at + 1] == "  " + findings.render_prescription(
        findings.Hit(_p("core", "extra.py"), "internal_reflect_literal", 2, "getattr:late")
    )
    increased_at = lines.index("[over_defense] 债务增加：frontend/workbench/app/Comp.jsx kind=js_typeof_command_reset 2 -> 3")
    assert [line.split("｜")[0] for line in lines[increased_at + 1:increased_at + 4]] == [
        f"  [OD-JSRESET] frontend/workbench/app/Comp.jsx:{line}" for line in (3, 4, 7)
    ]
    assert len(lines) == increased_at + 4

    assert scanner.main(root + ["--refresh"]) == 1
    assert "刷新被拒绝" in capsys.readouterr().err
    assert scanner.main(root + ["--refresh", "--allow-growth"]) == 0
    capsys.readouterr()
    assert scanner.main(root + ["--fail-on-new"]) == 0

    # --allow-growth 是人工核对后整份重写、不读旧基线：旧格式基线（受控格式迁移）不用先删文件就能重建；
    # 不加 --allow-growth 的刷新仍要先读旧基线，格式不符直接退出 2。
    baseline_path.write_text('{"schema_version": 2, "rule": "dead_code_islands", "items": []}', encoding="utf-8")
    capsys.readouterr()
    assert scanner.main(root + ["--refresh"]) == 2
    assert "schema_version" in capsys.readouterr().err
    assert scanner.main(root + ["--refresh", "--allow-growth"]) == 0
    capsys.readouterr()
    assert scanner.main(root + ["--fail-on-new", "--quiet-when-clean"]) == 0
    assert json.loads(baseline_path.read_text(encoding="utf-8"))["rule"] == "over_defense"


def test_private_import_cli_ratchets_exported_private_names_per_path_and_kind(tmp_path, capsys):
    from tools import scan_private_imports

    root = ["--repo-root", str(tmp_path)]
    _write(tmp_path, _p("core", "mod_a.py"), "_secret = 1\n")
    _write(tmp_path, _p("core", "facade.py"), """
        from core.mod_a import _secret

        __all__ = ["_secret", "__version__", "public"]
    """)
    assert scan_private_imports.main(root + ["--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    # 同一文件的跨模块私有导入与 __all__ 导出私有名按 (path, kind) 各成一条；dunder 名不算私有名。
    assert [(entry["path"], entry["kind"], entry["count"], entry["symbols"]) for entry in entries] == [
        (_p("core", "facade.py"), "private_name_exported", 1, ["_secret"]),
        (_p("core", "facade.py"), "private_symbol", 1, ["_secret"]),
    ]
    assert scan_private_imports.main(root + ["--refresh"]) == 0
    capsys.readouterr()

    # 再导出一个私有名：只有 private_name_exported 条目计数增加，刷新默认拒绝。
    _write(tmp_path, _p("core", "facade.py"), """
        from core.mod_a import _secret

        _helper = 2
        __all__ = ["_secret", "__version__", "public"]
        __all__ += ["_helper"]
    """)
    assert scan_private_imports.main(root + ["--fail-on-new"]) == 1
    out = capsys.readouterr().out
    assert f"债务增加：{_p('core', 'facade.py')} kind=private_name_exported 1 -> 2" in out
    assert "kind=private_symbol" not in out
    # 不提供处方的扫描器输出不变：比较结果之外没有处方行。
    assert out.splitlines() == [f"[private_import] 债务增加：{_p('core', 'facade.py')} kind=private_name_exported 1 -> 2"]
    assert scan_private_imports.main(root + ["--refresh"]) == 1
    assert "刷新被拒绝" in capsys.readouterr().err

    # 私有名全部移出 __all__：该 kind 的基线条目失效，门禁要求收紧基线。
    _write(tmp_path, _p("core", "facade.py"), """
        from core.mod_a import _secret

        __all__ = ["__version__", "public"]
    """)
    assert scan_private_imports.main(root + ["--fail-on-new"]) == 1
    assert (
        f"基线条目已清理，请从基线移除（--refresh）：{_p('core', 'facade.py')} kind=private_name_exported count=1"
        in capsys.readouterr().out
    )
    assert scan_private_imports.main(root + ["--refresh"]) == 0
    capsys.readouterr()
    assert scan_private_imports.main(root + ["--fail-on-new", "--quiet-when-clean"]) == 0


def test_private_import_counts_exports_in_module_control_blocks_not_in_function_scope(tmp_path, capsys):
    from tools import scan_private_imports

    # 平台分支与可选依赖分支里的 __all__ 仍是模块导出；函数体里的同名变量只是局部变量。
    _write(tmp_path, _p("core", "file_lock.py"), """
        import sys

        if sys.platform == "win32":
            __all__ = ["acquire", "_win_handle"]
        else:
            __all__ = ["acquire"]

        try:
            import fcntl
        except ImportError:
            __all__ += ["_spin_lock"]


        def _debug_exports():
            __all__ = ["_debug_only"]
            return __all__
    """)
    assert scan_private_imports.main(["--repo-root", str(tmp_path), "--json"]) == 0
    entries = json.loads(capsys.readouterr().out)["entries"]
    assert [(entry["kind"], entry["count"], entry["symbols"]) for entry in entries] == [
        ("private_name_exported", 2, ["_spin_lock", "_win_handle"]),
    ]


def test_cli_json_and_parse_failure(tmp_path, capsys):
    _mini_repo(tmp_path)
    assert scanner.main(["--repo-root", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rule"] == "over_defense"
    assert payload["total"] == 13
    # 处方只放在新增的顶层键里；entries 条目形状与基线一致。
    assert {frozenset(entry) for entry in payload["entries"]} == {frozenset({"path", "kind", "count", "lines", "symbols"})}
    assert len(payload["prescriptions"]) == 13
    assert {(item["path"], item["kind"]) for item in payload["prescriptions"]} == {
        (entry["path"], entry["kind"]) for entry in payload["entries"]
    }
    assert all(
        item["text"].startswith(f"[{findings.PRESCRIPTIONS[item['kind']].code}] {item['path']}:{item['line']}｜事实：")
        for item in payload["prescriptions"]
    )

    _write(tmp_path, "core/broken.py", "def broken(:\n    pass\n")
    assert scanner.main(["--repo-root", str(tmp_path), "--fail-on-new"]) == 2
    assert "源码解析失败" in capsys.readouterr().err


def _p(top: str, name: str) -> str:
    return f"{top}/{name}"


def test_refresh_rejects_offsetting_new_debt_with_removed_old_debt(tmp_path, capsys):
    from tools import boundary_baseline, scan_private_imports, scan_sql_boundary

    # 1) boundary_baseline.refresh_growth_error：删 2 处旧债、增 1 处新债（总数 2 -> 1 下降），仍必须拒绝
    previous = {(_p("core", "old.py"), "private_symbol"): 2}
    current_new = {(_p("core", "new.py"), "private_symbol"): 1}
    err = boundary_baseline.refresh_growth_error("private_import", current_new, previous)
    assert err is not None and "刷新被拒绝" in err and f"新增：{_p('core', 'new.py')}" in err

    # 同键计数增加（另一键删更多，总数 3 -> 2 下降），仍必须拒绝
    previous_inc = {(_p("core", "a.py"), "private_symbol"): 1, (_p("core", "b.py"), "private_symbol"): 2}
    current_inc = {(_p("core", "a.py"), "private_symbol"): 2}
    err_inc = boundary_baseline.refresh_growth_error("private_import", current_inc, previous_inc)
    assert err_inc is not None and f"增加：{_p('core', 'a.py')} kind=private_symbol 1 -> 2" in err_inc

    # 纯减少（无 new 无 increased）允许刷新
    assert boundary_baseline.refresh_growth_error("private_import", {(_p("core", "a.py"), "private_symbol"): 1}, previous_inc) is None

    # 2) scan_private_imports & scan_sql_boundary CLI 端到端验证：删旧抵新被拒绝
    _write(tmp_path, _p("core", "mod_a.py"), "_secret_a = 1\n_secret_b = 2\n")
    _write(tmp_path, _p("core", "use_old.py"), "from core.mod_a import _secret_a, _secret_b\n")
    assert scan_private_imports.main(["--repo-root", str(tmp_path), "--refresh"]) == 0
    capsys.readouterr()

    # 删掉 use_old.py 的 2 处旧债，但在 use_new.py 新增 1 处新债（总数 2 -> 1）
    (tmp_path / _p("core", "use_old.py")).unlink()
    _write(tmp_path, _p("core", "use_new.py"), "from core.mod_a import _secret_a\n")
    assert scan_private_imports.main(["--repo-root", str(tmp_path), "--refresh"]) == 1
    assert "刷新被拒绝" in capsys.readouterr().err

    _write(tmp_path, _p("core", "sql_old.py"), 'def q(conn):\n    conn.execute("SELECT 1")\n')
    assert scan_sql_boundary.main(["--repo-root", str(tmp_path), "--rule", "sql_boundary", "--refresh"]) == 0
    capsys.readouterr()
    (tmp_path / _p("core", "sql_old.py")).unlink()
    _write(tmp_path, _p("core", "sql_new.py"), 'def q2(conn):\n    conn.execute("SELECT 1")\n')
    assert scan_sql_boundary.main(["--repo-root", str(tmp_path), "--rule", "sql_boundary", "--refresh"]) == 1
    assert "刷新被拒绝" in capsys.readouterr().err


def test_load_baseline_strictly_validates_external_json_and_all_scanners_preserve_json_exit_codes(tmp_path, capsys):
    import pytest

    from tools import (
        boundary_baseline,
        scan_dead_path_literals,
        scan_private_imports,
        scan_sql_boundary,
    )
    from tools.boundary_baseline import BoundaryBaselineError, load_baseline

    baseline_file = tmp_path / "strict_baseline.json"
    sample_path = _p("core", "sample.py")

    def _write_raw(payload):
        baseline_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    valid_entry = {"path": sample_path, "kind": "private_symbol", "count": 2}
    _write_raw({"schema_version": 1, "rule": "private_import", "entries": [valid_entry]})
    assert load_baseline(str(baseline_file), expected_rule="private_import") == {(sample_path, "private_symbol"): 2}

    for bad_version in (True, False, 1.0, "1", 0, 2, None):
        _write_raw({"schema_version": bad_version, "rule": "private_import", "entries": []})
        with pytest.raises(BoundaryBaselineError, match="schema_version"):
            load_baseline(str(baseline_file), expected_rule="private_import")

    for bad_count in (True, False, 1.5, 1.0, 0, -1, "1", None):
        _write_raw({
            "schema_version": 1,
            "rule": "private_import",
            "entries": [{"path": sample_path, "kind": "private_symbol", "count": bad_count}],
        })
        with pytest.raises(BoundaryBaselineError, match="正整数"):
            load_baseline(str(baseline_file), expected_rule="private_import")

    for bad_entry in (
        "not-a-dict",
        {"path": 123, "kind": "private_symbol", "count": 1},
        {"path": sample_path, "kind": None, "count": 1},
        {"path": "   ", "kind": "private_symbol", "count": 1},
        {"path": sample_path, "kind": "   ", "count": 1},
    ):
        _write_raw({"schema_version": 1, "rule": "private_import", "entries": [bad_entry]})
        with pytest.raises(BoundaryBaselineError):
            load_baseline(str(baseline_file), expected_rule="private_import")

    _write_raw({
        "schema_version": 1,
        "rule": "private_import",
        "entries": [valid_entry, {"path": sample_path.replace("/", "\\"), "kind": " private_symbol ", "count": 1}],
    })
    with pytest.raises(BoundaryBaselineError, match="重复条目"):
        load_baseline(str(baseline_file), expected_rule="private_import")

    # 验证 4 个扫描器在 --json --fail-on-new 下的退出码（0 / 1 / 2）且 stdout 始终为合法 JSON
    repo = tmp_path / "ratchet_repo"
    _mini_repo(repo)
    _write(repo, _p("core", "priv_mod.py"), "_hidden = 1\n")
    _write(repo, _p("core", "priv_use.py"), "from core.priv_mod import _hidden\n")
    _write(repo, _p("core", "sql_use.py"), 'def run_q(conn):\n    conn.execute("SELECT 1")\n')
    _write(repo, _p("core", "dead_ref.py"), f'DEAD = "{_p("core", "vanished.py")}"\n')

    scanner_cases = [
        ("over_defense", scanner.main, ["--repo-root", str(repo)]),
        ("sql_boundary", scan_sql_boundary.main, ["--repo-root", str(repo), "--rule", "sql_boundary"]),
        ("private_import", scan_private_imports.main, ["--repo-root", str(repo)]),
        ("dead_path_literal", scan_dead_path_literals.main, ["--repo-root", str(repo)]),
    ]

    for rule_name, main_fn, base_args in scanner_cases:
        # 1) 缺基线：rc == 2，stdout 仍是合法 JSON，错误在 stderr
        assert main_fn(base_args + ["--json", "--fail-on-new"]) == 2
        captured = capsys.readouterr()
        assert json.loads(captured.out)["rule"] == rule_name
        assert "基线缺失" in captured.err

        # 2) --refresh --json：rc == 0，stdout 为合法 JSON
        assert main_fn(base_args + ["--refresh", "--json"]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["rule"] == rule_name
        assert captured.err == ""

        # 3) 干净通过（含 --quiet-when-clean）：rc == 0，--json 仍输出合法 JSON
        assert main_fn(base_args + ["--json", "--fail-on-new", "--quiet-when-clean"]) == 0
        captured = capsys.readouterr()
        assert json.loads(captured.out)["rule"] == rule_name
        assert captured.err == ""

    # 4) 各扫描器新增债务：rc == 1，stdout 仍是合法 JSON（不混入比较文本）
    _write(repo, _p("core", "extra_od.py"), 'def f_od(obj):\n    return getattr(obj, "x")\n\n__all__ = ["f_od"]\n')
    _write(repo, _p("core", "sql_use2.py"), 'def run_q2(conn):\n    conn.execute("SELECT 2")\n')
    _write(repo, _p("core", "priv_use2.py"), "from core.priv_mod import _hidden\n")
    _write(repo, _p("core", "dead_ref2.py"), f'DEAD2 = "{_p("core", "vanished_2.py")}"\n')

    for rule_name, main_fn, base_args in scanner_cases:
        assert main_fn(base_args + ["--json", "--fail-on-new"]) == 1
        captured = capsys.readouterr()
        parsed = json.loads(captured.out)
        assert parsed["rule"] == rule_name
        assert parsed["total"] >= 2
        assert captured.err == ""

    # 5) 坏基线（count=0）：rc == 2，stdout 仍是合法 JSON，stderr 报正整数错误
    for rule_name, main_fn, base_args in scanner_cases:
        bpath = boundary_baseline.default_baseline_path(str(repo), rule_name)
        with open(bpath, "w", encoding="utf-8") as handle:
            json.dump(
                {"schema_version": 1, "rule": rule_name, "entries": [{"path": sample_path, "kind": "k", "count": 0}]},
                handle,
            )
        assert main_fn(base_args + ["--json", "--fail-on-new"]) == 2
        captured = capsys.readouterr()
        assert json.loads(captured.out)["rule"] == rule_name
        assert "正整数" in captured.err

    # 6) scan_sql_boundary 默认 --rule all --json：信息模式、--refresh、--fail-on-new 均输出单个合法 JSON 对象
    _write(repo, _p("data", "policy_use.py"), "from core.errors import reject\n")
    assert scan_sql_boundary.main(["--repo-root", str(repo), "--json"]) == 0
    captured = capsys.readouterr()
    parsed_all = json.loads(captured.out)
    assert parsed_all["rule"] == "all"
    assert set(parsed_all["rules"]) == {"sql_boundary", "data_policy"}
    assert parsed_all["total"] == (
        parsed_all["rules"]["sql_boundary"]["total"] + parsed_all["rules"]["data_policy"]["total"]
    )
    assert len(parsed_all["entries"]) == (
        len(parsed_all["rules"]["sql_boundary"]["entries"]) + len(parsed_all["rules"]["data_policy"]["entries"])
    )
    assert captured.err == ""

    # 清理步骤 5 留下的坏基线，验证默认 --rule all 下 --refresh --json 与 --fail-on-new --json
    (repo / ".codestable" / "checkup" / "sql_boundary_baseline.json").unlink()
    assert scan_sql_boundary.main(["--repo-root", str(repo), "--refresh", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["rule"] == "all"
    assert captured.err == ""

    assert scan_sql_boundary.main(["--repo-root", str(repo), "--fail-on-new", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["rule"] == "all"
    assert captured.err == ""

    _write(repo, _p("data", "policy_use.py"), "from core.errors import reject, fail\n")
    assert scan_sql_boundary.main(["--repo-root", str(repo), "--fail-on-new", "--json"]) == 1
    captured = capsys.readouterr()
    parsed_debt = json.loads(captured.out)
    assert parsed_debt["rule"] == "all"
    assert parsed_debt["rules"]["data_policy"]["total"] == 2
    assert captured.err == ""


def test_full_test_debt_verifies_shard_nodeids_and_terminal_reports(tmp_path):
    import pytest

    from tools import collect_full_test_debt as collector_mod
    from tools import full_test_debt_proof as registry
    from tools.quality_gate_shared import FORMAL_FULL_TEST_PYTEST_ARGS, QualityGateError

    assert collector_mod._merge_exitstatus(0, [{"exitstatus": 1}, {"exitstatus": 3}]) == 3
    assert collector_mod._merge_exitstatus(0, [{"exitstatus": 3}, {"exitstatus": 1}]) == 3
    assert collector_mod._merge_exitstatus(0, [{"exitstatus": 0}, {"exitstatus": 1}]) == 1

    suite_dir = tmp_path / "late_sessionfinish_suite"
    _write(
        suite_dir,
        "conftest.py",
        """
        import pytest


        @pytest.hookimpl(trylast=True)
        def pytest_sessionfinish(session, exitstatus):
            pytest.exit("late sessionfinish failure", returncode=3)
        """,
    )
    _write(
        suite_dir,
        "test_sample_debt.py",
        """
        def test_regular_failure():
            assert False
        """,
    )
    late_collector, late_exitstatus = collector_mod._run_pytest_collect(
        [str(suite_dir), "-q", "-p", "no:cacheprovider"]
    )
    assert late_exitstatus == 3
    assert late_collector.exitstatus == 3
    late_payload = collector_mod._build_payload(
        baseline_kind="after_main_style_isolation",
        pytest_args=list(FORMAL_FULL_TEST_PYTEST_ARGS),
        exitstatus=late_exitstatus,
        collector=late_collector,
        pytest_version="7.4.4",
        generated_at="2026-10-31T00:00:00+08:00",
        head_sha="deadbeef",
        required_paths=[],
        collector_argv=[],
        git_status_short_before=[],
        worktree_clean_before=True,
    )
    with pytest.raises(QualityGateError, match="exitstatus 必须为 0：3"):
        registry.validate_full_test_proof(late_payload)

    n1 = _p("tests", "test_a.py::test_1")
    n2 = _p("tests", "test_a.py::test_2")
    n_ok = _p("tests", "test_a.py::test_ok")
    n_inc = _p("tests", "test_a.py::test_incomplete")
    n_skip = _p("tests", "test_a.py::test_setup_skip")

    # 1) 分片计划与 worker 实际收集不一致必须报错
    errs = collector_mod._worker_payload_errors(
        {
            "collected_nodeids": [n1],
            "reports": [],
        },
        [n1, n2],
        planned_nodeids=[n1, n2],
        label="parallel-1",
    )
    assert any(
        item["nodeid"] == n2 and "did not collect planned nodeid" in item["longrepr"]
        for item in errs
    )

    # 2) 只有 setup:passed 而缺少 call 终态报告必须报错
    missing_term = collector_mod._missing_terminal_report_errors(
        [n_ok, n_inc, n_skip],
        [
            {"nodeid": n_ok, "when": "setup", "outcome": "passed"},
            {"nodeid": n_ok, "when": "call", "outcome": "passed"},
            {"nodeid": n_inc, "when": "setup", "outcome": "passed"},
            {"nodeid": n_skip, "when": "setup", "outcome": "skipped"},
        ],
    )
    assert [item["nodeid"] for item in missing_term] == [n_inc]

    # 3) full_test_debt_proof.validate_full_test_proof 核验全集终态与 teardown 失败
    def _make_report(nodeid: str, when: str, outcome: str):
        return {
            "nodeid": nodeid,
            "when": when,
            "outcome": outcome,
            "xfail_marker_present": False,
            "xfail_marker_reason": "",
            "xfail_marker_strict": False,
            "xfail_marker_run": False,
            "wasxfail_reason": "",
            "strict_xpass": False,
        }

    base_payload = {
        "schema_version": registry.BASELINE_SCHEMA_VERSION,
        "baseline_kind": "after_main_style_isolation",
        "exitstatus": 0,
        "pytest_args": list(FORMAL_FULL_TEST_PYTEST_ARGS),
        "collected_nodeids": [n1, n2],
        "collection_errors": [],
        "reports": [
            _make_report(n1, "call", "passed"),
            _make_report(n2, "setup", "skipped"),
        ],
        "classifications": {
            "candidate_test_debt": [],
            "main_style_isolation_candidate": [],
            "required_or_quality_gate_self_failure": [],
        },
        "summary": {
            "collected_count": 2,
            "failed_nodeid_count": 0,
            "collection_error_count": 0,
            "outcome_counts": {"call:passed": 1, "setup:skipped": 1},
            "classification_counts": {
                "candidate_test_debt": 0,
                "main_style_isolation_candidate": 0,
                "required_or_quality_gate_self_failure": 0,
            },
        },
    }
    registry.validate_full_test_proof(base_payload)

    # 分类先于 reports 交叉校验准入：坏结构统一报 QualityGateError，不再炸出 AttributeError 或被 str() 改写
    with pytest.raises(QualityGateError, match="classifications 必须是对象"):
        registry.validate_full_test_proof({**base_payload, "classifications": [n1]})
    with pytest.raises(QualityGateError, match="candidate_test_debt 必须只包含非空字符串"):
        registry.validate_full_test_proof(
            {**base_payload, "classifications": {**base_payload["classifications"], "candidate_test_debt": [123]}},
        )

    # 缺少终态报告（只有 setup:passed）必须拒绝
    incomplete_payload = {
        **base_payload,
        "reports": [
            _make_report(n1, "call", "passed"),
            _make_report(n2, "setup", "passed"),
        ],
    }
    with pytest.raises(QualityGateError, match="终态报告"):
        registry.validate_full_test_proof(incomplete_payload)

    # teardown 失败必须拒绝（注册表核验与 collect_full_test_debt 生成阶段双重阻断）
    teardown_fail_payload = {
        **base_payload,
        "reports": [
            _make_report(n1, "call", "passed"),
            _make_report(n1, "teardown", "failed"),
            _make_report(n2, "setup", "skipped"),
        ],
        "classifications": {
            "candidate_test_debt": [n1],
            "main_style_isolation_candidate": [],
            "required_or_quality_gate_self_failure": [],
        },
        "summary": {
            "collected_count": 2,
            "failed_nodeid_count": 1,
            "collection_error_count": 0,
            "outcome_counts": {"call:passed": 1, "teardown:failed": 1, "setup:skipped": 1},
            "classification_counts": {
                "candidate_test_debt": 1,
                "main_style_isolation_candidate": 0,
                "required_or_quality_gate_self_failure": 0,
            },
        },
    }
    assert collector_mod._teardown_failed_nodeids(teardown_fail_payload["reports"]) == [n1]
    with pytest.raises(QualityGateError, match="teardown 失败"):
        registry.validate_full_test_proof(teardown_fail_payload)

    # check/verify 共用的 full pytest 证明：普通用例失败按“证明不成立”报，不再借用导入口径的“承接”文案
    ordinary_failure_payload = {
        **base_payload,
        "exitstatus": 1,
        "reports": [_make_report(n1, "call", "passed"), _make_report(n2, "call", "failed")],
        "classifications": {**base_payload["classifications"], "candidate_test_debt": [n2]},
        "summary": {
            **base_payload["summary"],
            "failed_nodeid_count": 1,
            "outcome_counts": {"call:passed": 1, "call:failed": 1},
            "classification_counts": {**base_payload["summary"]["classification_counts"], "candidate_test_debt": 1},
        },
    }
    with pytest.raises(QualityGateError, match="full pytest 证明不成立") as proof_error:
        registry.validate_full_test_proof(ordinary_failure_payload)
    assert "承接" not in str(proof_error.value)

    # 干净工作区证明：收集器在脏工作区写出的形态被拒，干净形态放行
    registry.validate_clean_worktree_proof({"worktree_clean_before": True, "git_status_short_before": []})
    with pytest.raises(QualityGateError, match="worktree_clean_before 必须为 true"):
        registry.validate_clean_worktree_proof({"worktree_clean_before": False, "git_status_short_before": [" M x.py"]})

    # 全量零 xfail 硬禁令：xfail 信号统一由 quality_gate_shared.is_xfail_signal_report 判定；verify 的拒绝见 test_long_gate_content
    from tools import check_full_test_debt as check_mod

    assert check_mod.build_full_test_debt_summary(base_payload, require_clean_worktree_proof=False) == {
        "schema_version": check_mod.CHECK_SCHEMA_VERSION,
        "status": "passed",
        "collected_count": 2,
    }
    with pytest.raises(QualityGateError, match="worktree_clean_before 必须为 true"):
        check_mod.build_full_test_debt_summary(base_payload, require_clean_worktree_proof=True)

    xfail_fields = {"xfail_marker_present": True, "xfail_marker_reason": "r", "xfail_marker_strict": False, "xfail_marker_run": True}
    xfailed_n1 = [
        {**_make_report(n1, "setup", "passed"), **xfail_fields},
        {**_make_report(n1, "call", "skipped"), **xfail_fields, "wasxfail_reason": "r"},
        {**_make_report(n1, "teardown", "passed"), **xfail_fields},
    ]
    passing_with_xfail = {**base_payload, "reports": [*xfailed_n1, _make_report(n2, "setup", "skipped")]}
    # 机器契约本身放行 xfail 报告，拒绝来自 check 的零 xfail 禁令
    registry.validate_full_test_proof(passing_with_xfail)
    with pytest.raises(QualityGateError, match="全量 pytest 不允许 xfail") as xfail_error:
        check_mod.build_full_test_debt_summary(passing_with_xfail, require_clean_worktree_proof=False)
    assert n1 in str(xfail_error.value) and n2 not in str(xfail_error.value)
    # 收集器真实产出的两类 xfail 信号各自都足以拒绝：带 xfail marker 却没留下 wasxfail 的报告行（如条件未成立的
    # marker），与没有 marker、运行时 pytest.xfail() 留下 wasxfail_reason 的报告行
    for signal_report in (
        {**_make_report(n1, "call", "passed"), **xfail_fields},
        {**_make_report(n1, "call", "skipped"), "wasxfail_reason": "r"},
    ):
        single_signal = {**base_payload, "reports": [signal_report, _make_report(n2, "setup", "skipped")]}
        with pytest.raises(QualityGateError, match="全量 pytest 不允许 xfail"):
            check_mod.build_full_test_debt_summary(single_signal, require_clean_worktree_proof=False)


def test_dict_subscript_write_rule_distinguishes_reads_and_writes(tmp_path):
    dict_rw_path = _p("core", "dict_rw.py")
    _write(tmp_path, dict_rw_path, """
        class Sample:
            def read_only(self, obj, k):
                a = self.__dict__.get("x")
                b = "y" in obj.__dict__
                c = obj.__dict__[k]
                return a, b, c

            def write_cases(self, obj, k):
                self.__dict__["x"] = 1
                obj.__dict__[k] += 1
                left, obj.__dict__["y"] = 1, 2
                obj.__dict__["z"]: int = 3
                return left
    """)
    result = scanner.scan(str(tmp_path))
    grouped = _by_kind(result)
    assert result["kind_totals"]["dict_subscript_write"] == 4
    assert _symbols(grouped, "dict_subscript_write") == [
        "obj.__dict__['y']",
        "obj.__dict__['z']",
        "obj.__dict__[k]",
        "self.__dict__['x']",
    ]
    prescriptions = [item["text"] for item in result["prescriptions"] if item["kind"] == "dict_subscript_write"]
    assert len(prescriptions) == 4
    assert all(
        text.startswith(f"[OD-DICTWRITE] {dict_rw_path}:")
        and "｜事实：直接向实例 __dict__ 下标写入属性 " in text
        and "｜源头修法：回到对象的构造函数显式保存定型字段，由唯一属性或方法读取原语消费｜禁止修法：" in text
        for text in prescriptions
    )
