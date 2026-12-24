#!/usr/bin/env python3
"""扫描工作台用户可见文案里的内部词、英文单位和纯英文提示。

词表来源：tools/ui_copy_glossary.json（决策见 .codestable/compound/2026-09-13-decision-ui-copy-glossary.md）。

用法：
  python3 -m tools.scan_ui_copy                  # 明细 + 按词统计，有残留则退出码 1
  python3 -m tools.scan_ui_copy --summary        # 只看统计
  python3 -m tools.scan_ui_copy --paths frontend/workbench/app/Run core/services/workbench/run
  python3 -m tools.scan_ui_copy --json           # 机器可读输出
  python3 -m tools.scan_ui_copy --quiet-when-clean  # 零命中时静默退出

扫描范围（按词表 scan 段）：
  frontend：.js/.jsx 里的字符串字面量与 JSX 文本（去掉注释）
  templates：模板文本行（去掉 Jinja 注释）
  backend：Python 字符串常量（去掉 docstring、assert、日志调用与开发者异常的参数）
  docs：页内说明书 Markdown 行
"""

import argparse
import ast
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

if __name__ == "__main__":  # 按文件路径运行时让仓库根下的 tools 包可导入
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tools.long_gate_paths import resolve_repo_root
from tools.over_defense_comments import HTML_VISIBLE_ATTRS, input_value_is_visible, js_copy_texts

GLOSSARY_REL = "tools/ui_copy_glossary.json"
CJK = re.compile(r"[一-鿿]")
JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
JINJA_TAG = re.compile(r"\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}")
JINJA_DIRECTIVE = re.compile(r"^\{%-?\s*(?:extends|include|from|import|block|endblock)\b")
JINJA_STR = re.compile(r"'((?:[^'\\\n]|\\.)*)'|\"((?:[^\"\\\n]|\\.)*)\"")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
MD_LINK = re.compile(r"!?\[([^\]]*)\]\((?:[^()\n]|\([^()\n]*\))*\)")
MD_AUTOLINK = re.compile(r"<https?://[^>]+>")
MD_REF_DEF = re.compile(r"^\s*\[[^\]]+\]:\s*\S+")
SQL_START = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|PRAGMA|WITH|ALTER|DROP|BEGIN|COMMIT)\b", re.I)
ENGLISH_SENTENCE = re.compile(r"^[A-Z][^一-鿿]*\.$")
DEV_CALLS = {
    "ValueError",
    "TypeError",
    "RuntimeError",
    "AssertionError",
    "KeyError",
    "NotImplementedError",
    "AttributeError",
    "LookupError",
    "KernelProtocolError",
    "RuntimeLockError",
    "info",
    "debug",
    "warning",
    "error",
    "exception",
    "critical",
    "log",
}


class Rule:
    def __init__(self, item, kind):
        self.term = item["term"]
        self.pattern = re.compile(item["pattern"])
        self.replace = item.get("replace", "")
        self.scope = item.get("scope", "cjk")
        self.kinds = set(item.get("kinds", ("frontend", "templates", "backend", "docs")))
        self.kind = kind


def load_glossary(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    rules = [Rule(item, "banned") for item in data["banned"]] + [Rule(item, "unit") for item in data["units"]]
    allow = [
        (item["path"], item.get("term"), re.compile(item["text"]) if item.get("text") else None)
        for item in data.get("allow", [])
    ]
    return data["scan"], rules, allow


def frontend_texts(path):
    yield from js_copy_texts(path.read_text(encoding="utf-8"))


def _exported_names(tree):
    exported = set()
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "__all__"
            and isinstance(stmt.value, (ast.List, ast.Tuple, ast.Set))
        ):
            for elt in stmt.value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    exported.add(elt.value)
    return exported


def _module_string_constants(tree):
    consts = {}
    targets = {}
    reassigned = set()
    for stmt in tree.body:
        target = None
        value = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            target, value = stmt.target, stmt.value
        if target is None:
            continue
        name = target.id
        if name in consts or name in reassigned:
            consts.pop(name, None)
            targets.pop(name, None)
            reassigned.add(name)
            continue
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            consts[name] = value
            targets[name] = id(target)
        else:
            reassigned.add(name)
    return consts, targets


def python_texts(path):
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    skip = set()
    dev_call_arg_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                skip.add(id(body[0].value))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name in DEV_CALLS:
                for arg in node.args:
                    for sub in ast.walk(arg):
                        skip.add(id(sub))
                        dev_call_arg_ids.add(id(sub))
                for keyword in node.keywords:
                    for sub in ast.walk(keyword.value):
                        skip.add(id(sub))
                        dev_call_arg_ids.add(id(sub))
            for keyword in node.keywords:
                if keyword.arg and "log" in keyword.arg.lower():
                    skip.update(id(sub) for sub in ast.walk(keyword.value))
        elif isinstance(node, ast.Assert):
            skip.update(id(sub) for sub in ast.walk(node))
    consts, const_targets = _module_string_constants(tree)
    if consts:
        exported = _exported_names(tree)
        loads = {name: [] for name in consts}
        mutated = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id in consts:
                if isinstance(node.ctx, ast.Load):
                    loads[node.id].append(id(node))
                elif id(node) != const_targets[node.id]:
                    mutated.add(node.id)
        for name, value_node in consts.items():
            if (
                name not in exported
                and name not in mutated
                and loads[name]
                and all(ref_id in dev_call_arg_ids for ref_id in loads[name])
            ):
                skip.add(id(value_node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            text = node.value
            if SQL_START.match(text):
                continue
            yield node.lineno, text


_JINJA_DYNAMIC_MARKER = "\x00"


def _mask_preserving_newlines(text):
    return "".join("\n" if ch == "\n" else " " for ch in text)


def _strip_jinja_code(source):
    source = JINJA_COMMENT.sub(lambda m: _mask_preserving_newlines(m.group(0)), source)

    def _replace_tag(match):
        expr = match.group(0)
        if JINJA_DIRECTIVE.match(expr):
            return _mask_preserving_newlines(expr)
        buf = ["\n" if ch == "\n" else " " for ch in expr]
        buf[0] = _JINJA_DYNAMIC_MARKER
        for str_match in JINJA_STR.finditer(expr):
            group = 1 if str_match.group(1) is not None else 2
            start = str_match.start(group)
            for idx, ch in enumerate(str_match.group(group)):
                buf[start + idx] = " " if ch in "<>\"'" else ch
        return "".join(buf)

    return JINJA_TAG.sub(_replace_tag, source)


def _emit_lines(text, start_line):
    text = text.replace(_JINJA_DYNAMIC_MARKER, " ")
    for offset, chunk in enumerate(text.split("\n")):
        stripped = chunk.strip()
        if stripped:
            yield start_line + offset, stripped


class _TemplateCopyParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []
        self._in_style = False
        self._script_kind = None
        self._script_start = 1
        self._script_chunks = []

    def _attr_line(self, attr_name, start_line):
        raw_tag = self.get_starttag_text() or ""
        if "\n" not in raw_tag:
            return start_line
        match = re.search(rf"(?<![A-Za-z0-9_-]){re.escape(attr_name)}\s*=", raw_tag, re.I)
        return start_line + raw_tag.count("\n", 0, match.start()) if match else start_line

    def handle_starttag(self, tag, attrs):
        lower = tag.lower()
        if lower == "style":
            self._in_style = True
            return
        if lower == "script":
            attr_map = {name.lower(): (val or "").strip().lower() for name, val in attrs}
            script_type = attr_map.get("type", "")
            self._script_kind = "json" if script_type == "application/json" else "js"
            self._script_start = self.getpos()[0]
            self._script_chunks = []
            return
        start_line = self.getpos()[0]
        is_input = lower == "input"
        input_type = None
        seen_input_type = False
        input_values = []
        for name, value in attrs:
            attr_lower = name.lower()
            if is_input:
                if attr_lower == "type" and not seen_input_type:
                    seen_input_type = True
                    input_type = "" if value is None else value
                    continue
                if attr_lower == "value":
                    if value and _JINJA_DYNAMIC_MARKER not in value:
                        input_values.append((name, value))
                    continue
            if not value or attr_lower not in HTML_VISIBLE_ATTRS:
                continue
            self.items.extend(_emit_lines(value, self._attr_line(name, start_line)))
        if is_input and input_values and input_value_is_visible(input_type):
            for name, value in input_values:
                self.items.extend(_emit_lines(value, self._attr_line(name, start_line)))

    def handle_endtag(self, tag):
        lower = tag.lower()
        if lower == "style":
            self._in_style = False
        elif lower == "script":
            if self._script_kind == "js" and self._script_chunks:
                code = "".join(self._script_chunks).replace(_JINJA_DYNAMIC_MARKER, " ")
                for rel_line, text in js_copy_texts(code):
                    self.items.append((self._script_start + rel_line - 1, text))
            self._script_kind = None
            self._script_chunks = []

    def handle_data(self, data):
        if self._in_style:
            return
        if self._script_kind is not None:
            if self._script_kind == "js":
                if not self._script_chunks:
                    self._script_start = self.getpos()[0]
                self._script_chunks.append(data)
            return
        self.items.extend(_emit_lines(data, self.getpos()[0]))


def template_texts(path):
    source = _strip_jinja_code(path.read_text(encoding="utf-8"))
    parser = _TemplateCopyParser()
    parser.feed(source)
    parser.close()
    yield from parser.items


def markdown_texts(path):
    source = path.read_text(encoding="utf-8")
    source = HTML_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), source)
    for number, line in enumerate(source.split("\n"), 1):
        if MD_REF_DEF.match(line):
            continue
        visible = MD_AUTOLINK.sub(" ", MD_LINK.sub(r"\1", line)).strip()
        if visible:
            yield number, visible


def iter_files(root, root_paths, suffixes):
    for entry in root_paths:
        if "*" in entry:
            for child in sorted(root.glob(entry)):
                if child.is_file() and child.suffix in suffixes:
                    yield child
            continue
        path = root / entry
        if path.is_file():
            yield path
            continue
        for child in sorted(path.rglob("*")):
            if child.is_file() and child.suffix in suffixes:
                yield child


def collect(root, scan, rules, allow, prefixes):
    sources = (
        ("frontend", iter_files(root, scan["frontend"], {".js", ".jsx"}), frontend_texts),
        ("templates", iter_files(root, scan["templates"], {".html"}), template_texts),
        ("backend", iter_files(root, scan["backend"], {".py"}), python_texts),
        ("docs", iter_files(root, scan["docs"], {".md"}), markdown_texts),
    )
    hits = []
    for kind, files, extractor in sources:
        for path in files:
            rel = path.relative_to(root).as_posix()
            if prefixes and not any(rel.startswith(prefix) for prefix in prefixes):
                continue
            for line, text in extractor(path):
                if not text:
                    continue
                has_cjk = bool(CJK.search(text))
                for rule in rules:
                    if kind not in rule.kinds or (rule.scope == "cjk" and not has_cjk):
                        continue
                    if not rule.pattern.search(text):
                        continue
                    if any(
                        rel.startswith(prefix)
                        and (term is None or term == rule.term)
                        and (pattern is None or pattern.search(text))
                        for prefix, term, pattern in allow
                    ):
                        continue
                    hits.append(
                        {
                            "file": rel,
                            "line": line,
                            "kind": rule.kind,
                            "term": rule.term,
                            "replace": rule.replace,
                            "text": text.strip()[:160],
                        }
                    )
                if (
                    kind == "backend"
                    and not has_cjk
                    and ENGLISH_SENTENCE.match(text.strip())
                    and len(text.split()) >= 3
                ):
                    if any(
                        rel.startswith(prefix)
                        and term in (None, "英文提示")
                        and (pattern is None or pattern.search(text))
                        for prefix, term, pattern in allow
                    ):
                        continue
                    hits.append(
                        {
                            "file": rel,
                            "line": line,
                            "kind": "english",
                            "term": "英文提示",
                            "replace": "改成中文",
                            "text": text.strip()[:160],
                        }
                    )
    return hits


def summarize(hits):
    by_term = {}
    by_file = {}
    for hit in hits:
        by_term[hit["term"]] = by_term.get(hit["term"], 0) + 1
        by_file[hit["file"]] = by_file.get(hit["file"], 0) + 1
    return by_term, by_file


def main(argv=None):
    root = Path(resolve_repo_root())
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--paths", nargs="*", default=None, help="只扫这些仓库相对路径前缀")
    parser.add_argument("--summary", action="store_true", help="只输出统计")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument("--quiet-when-clean", action="store_true", help="零命中时静默退出")
    parser.add_argument("--glossary", default=str(root / GLOSSARY_REL))
    args = parser.parse_args(argv)
    scan, rules, allow = load_glossary(Path(args.glossary))
    hits = collect(root, scan, rules, allow, args.paths)
    by_term, by_file = summarize(hits)
    if args.json:
        json.dump({"hits": hits, "by_term": by_term, "by_file": by_file}, sys.stdout, ensure_ascii=False, indent=1)
        sys.stdout.write("\n")
    elif hits or not args.quiet_when_clean:
        if not args.summary:
            for hit in hits:
                sys.stdout.write(
                    f"{hit['file']}:{hit['line']} [{hit['kind']}] {hit['term']} → {hit['replace']} | {hit['text']}\n"
                )
        sys.stdout.write(f"按词统计（共 {len(hits)} 处，{len(by_file)} 个文件）：\n")
        for term, count in sorted(by_term.items(), key=lambda item: -item[1]):
            sys.stdout.write(f"  {term:<8} {count}\n")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
