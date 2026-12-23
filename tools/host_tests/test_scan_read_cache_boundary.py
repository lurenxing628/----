"""Host-only unit tests for tools.scan_read_cache_boundary (CACHE-01 / CACHE-02)."""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Dict

import pytest

from tools import scan_read_cache_boundary as scanner


def _vpath(*parts: str) -> str:
    """Build synthetic repository-relative paths without triggering dead-path-literal scans."""
    return "/".join(parts)


def _write_repo(tmp_path: Path, files: Dict[str, str]) -> Path:
    for rel_path, content in files.items():
        target = tmp_path / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(textwrap.dedent(content).lstrip("\n"), encoding="utf-8")
    return tmp_path


def test_clean_typed_factories_and_wave_only_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(
        tmp_path,
        {
            "web/read_cache.py": """
                from dataclasses import dataclass

                @dataclass(frozen=True)
                class CachedValue:
                    payload: object

                    @classmethod
                    def encoded_bytes(cls, payload: bytes) -> "CachedValue":
                        return CachedValue(payload=payload)

                    @classmethod
                    def structured_snapshot(cls, payload: object) -> "CachedValue":
                        return cls(payload=payload)

                    @classmethod
                    def wave_only(cls, payload: object) -> "CachedValue":
                        return cls(payload=payload)
            """,
            _vpath("web", "routes", "workbench", "clean_route.py"): """
                from web.read_cache import CachedValue

                def load_view(cache, raw_bytes: bytes, snapshot):
                    encoded = CachedValue.encoded_bytes(raw_bytes)
                    snap = CachedValue.structured_snapshot(snapshot)
                    wave_dict = CachedValue.wave_only({"rows": [1, 2, 3]})
                    wave_list = CachedValue.wave_only([1, 2, 3])
                    typed_from_compute = cache.get_or_compute(
                        "k",
                        encode=CachedValue.structured_snapshot,
                    )
                    return encoded, snap, wave_dict, wave_list, typed_from_compute
            """,
            _vpath("core", "services", "system", "overview.py"): """
                def report_file_size(info):
                    result = {"size_bytes": None}
                    result.update(status="available", size_bytes=info.st_size)
                    return result
            """,
            _vpath("tests", "ignored_outside_scan_roots.py"): """
                import gc
                import sys
                from web.read_cache import CachedValue
                from web.read_cache_sizing import resident_size_bytes

                x = CachedValue({"not_scanned": True}, size_bytes=128)
                y = sys.getsizeof(x) + len(gc.get_referents(x)) + resident_size_bytes(x, limit=10)
            """,
        },
    )

    code = scanner.main(["--root", str(tmp_path), "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["file_count"] == 3
    assert payload["total"] == 0
    assert payload["by_rule"] == {"CACHE-01": 0, "CACHE-02": 0}
    assert payload["findings"] == []

    code_quiet = scanner.main(["--root", str(tmp_path), "--quiet-when-clean"])
    assert code_quiet == 0
    assert capsys.readouterr().out == ""


def test_cache_01_blocks_direct_instantiation_and_aliases() -> None:
    source = textwrap.dedent(
        """
        from functools import partial
        from web.read_cache import CachedValue, CachedValue as CV
        import web.read_cache as rc

        def bad_calls(cache, payload):
            a = CachedValue(payload)
            b = CV(payload=payload)
            c = rc.CachedValue(payload)
            alias = CachedValue
            d = alias(payload)
            e = cache.get_or_compute("k", encode=CachedValue)
            f = partial(CachedValue, allow_lru=True)
            return a, b, c, d, e, f
        """
    ).lstrip("\n")

    rel_path = _vpath("web", "routes", "workbench", "bad_init.py")
    findings = scanner.scan_file(rel_path, source)
    assert len(findings) == 6
    assert [f.rule for f in findings] == ["CACHE-01"] * 6
    assert [f.kind for f in findings] == ["direct_cached_value_init"] * 6
    assert [f.line for f in findings] == [6, 7, 8, 10, 11, 12]
    prescription = scanner.render_prescription(findings[0])
    assert prescription.startswith(f"[CACHE-01] {rel_path}:6｜")
    assert (
        "｜改用 CachedValue.encoded_bytes（已编码字节信封）、CachedValue.structured_snapshot（受控不可变快照类）或 CachedValue.wave_only｜"
        in prescription
    )
    assert prescription.endswith("禁止手填字节估算常数、用包装函数绕过或将裸 dict/list 塞入长期缓存")


def test_cache_01_blocks_generic_subscript_violations_without_false_positives() -> None:
    bad_source = textwrap.dedent(
        """
        from functools import partial
        from web.read_cache import CachedValue, CachedValue as CV
        import web.read_cache as rc

        def bad_generics(cache, payload, raw_bytes):
            a = CachedValue[bytes](payload)
            b = CV[bytes](payload)
            c = rc.CachedValue[dict].structured_snapshot({})
            d = CachedValue[bytes].encoded_bytes(raw_bytes, size_bytes=64)
            e = cache.get_or_compute("k", encode=CachedValue[bytes])
            f = partial(CachedValue[bytes], allow_lru=True)
            alias = CachedValue[bytes]
            g = alias(payload)
            return a, b, c, d, e, f, g
        """
    ).lstrip("\n")

    bad_hits = scanner.scan_file(_vpath("web", "routes", "workbench", "bad_generic.py"), bad_source)
    assert [(f.rule, f.kind, f.line, f.symbol) for f in bad_hits] == [
        ("CACHE-01", "direct_cached_value_init", 6, "CachedValue"),
        ("CACHE-01", "direct_cached_value_init", 7, "CachedValue"),
        ("CACHE-01", "bare_container_payload", 8, "CachedValue.structured_snapshot"),
        ("CACHE-01", "manual_size_kwarg", 9, "CachedValue.encoded_bytes(size_bytes=...)"),
        ("CACHE-01", "direct_cached_value_init", 10, "encode=CachedValue"),
        ("CACHE-01", "direct_cached_value_init", 11, "partial(CachedValue, ...)"),
        ("CACHE-01", "direct_cached_value_init", 13, "CachedValue"),
    ]

    clean_source = textwrap.dedent(
        """
        from web.read_cache import CachedValue

        class MySnap:
            pass

        class Other:
            @classmethod
            def structured_snapshot(cls, value):
                return value

        def ok_generics(snap: MySnap, payload: bytes) -> CachedValue[dict]:
            a = CachedValue[dict].wave_only({})
            b = CachedValue[MySnap].structured_snapshot(snap)
            c = Other[bytes](payload)
            d = Other[dict].structured_snapshot({})
            return a if b and c and d else CachedValue[dict].wave_only({})
        """
    ).lstrip("\n")

    clean_hits = scanner.scan_file(_vpath("web", "routes", "workbench", "clean_generic.py"), clean_source)
    assert clean_hits == []


def test_cache_01_blocks_manual_size_kwargs_everywhere() -> None:
    source = textwrap.dedent(
        """
        from web.read_cache import CachedValue

        def bad_sizes(cache, payload):
            a = CachedValue.encoded_bytes(payload, size_bytes=4096)
            b = CachedValue.structured_snapshot(payload, estimated_bytes=2048)
            c = CachedValue.wave_only(payload, resident_bytes=1024)
            d = CachedValue.encoded_bytes(payload, byte_length=512)
            e = cache.get_or_compute("k", size_bytes=512, encode=CachedValue.wave_only)
            f = cache.get_or_compute("k", **{"resident_bytes": 256}, encode=CachedValue.wave_only)
            g = cache.get_or_compute("k", byte_length=128, encode=CachedValue.wave_only)
            return a, b, c, d, e, f, g
        """
    ).lstrip("\n")

    findings = scanner.scan_file(_vpath("core", "services", "workbench", "bad_sizes.py"), source)
    assert [(f.rule, f.kind, f.line, f.symbol) for f in findings] == [
        ("CACHE-01", "manual_size_kwarg", 4, "CachedValue.encoded_bytes(size_bytes=...)"),
        ("CACHE-01", "manual_size_kwarg", 5, "CachedValue.structured_snapshot(estimated_bytes=...)"),
        ("CACHE-01", "manual_size_kwarg", 6, "CachedValue.wave_only(resident_bytes=...)"),
        ("CACHE-01", "manual_size_kwarg", 7, "CachedValue.encoded_bytes(byte_length=...)"),
        ("CACHE-01", "manual_size_kwarg", 8, "get_or_compute(size_bytes=...)"),
        ("CACHE-01", "manual_size_kwarg", 9, "get_or_compute(resident_bytes=...)"),
        ("CACHE-01", "manual_size_kwarg", 10, "get_or_compute(byte_length=...)"),
    ]


@pytest.mark.parametrize(
    ("expr", "expected_fact_fragment"),
    [
        ('{"k": 1}', "裸 dict 字面量"),
        ("[1, 2]", "裸 list 字面量"),
        ("{1, 2}", "裸 set 字面量"),
        ("{k: v for k, v in items}", "裸 dict 推导式"),
        ("[x for x in items]", "裸 list 推导式"),
        ("{x for x in items}", "裸 set 推导式"),
        ("dict(a=1)", "裸 dict(...) 构造调用"),
        ("list(items)", "裸 list(...) 构造调用"),
        ("set(items)", "裸 set(...) 构造调用"),
        ("dict.fromkeys(items)", "裸 dict.fromkeys(...) 构造调用"),
        ("{} if empty else snap", "裸 dict 字面量"),
        ("snap or []", "裸 list 字面量"),
    ],
)
@pytest.mark.parametrize("factory", ["encoded_bytes", "structured_snapshot"])
def test_cache_01_blocks_bare_containers_in_persistent_factories(
    factory: str,
    expr: str,
    expected_fact_fragment: str,
) -> None:
    positional_src = f"from web.read_cache import CachedValue\nCachedValue.{factory}({expr})\n"
    keyword_src = f"from web.read_cache import CachedValue\nCachedValue.{factory}(payload={expr})\n"
    rel_path = _vpath("web", "routes", "workbench", "sample.py")

    pos_hits = scanner.scan_file(rel_path, positional_src)
    assert len(pos_hits) == 1
    assert pos_hits[0].rule == "CACHE-01"
    assert pos_hits[0].kind == "bare_container_payload"
    assert pos_hits[0].line == 2
    assert expected_fact_fragment in pos_hits[0].fact

    kw_hits = scanner.scan_file(rel_path, keyword_src)
    assert len(kw_hits) == 1
    assert kw_hits[0].rule == "CACHE-01"
    assert kw_hits[0].kind == "bare_container_payload"
    assert kw_hits[0].line == 2
    assert expected_fact_fragment in kw_hits[0].fact


def test_cache_02_blocks_deprecated_sizing_imports_and_calls() -> None:
    source = textwrap.dedent(
        """
        import web.read_cache_sizing
        import web.read_cache_sizing as sizing
        from web import read_cache_sizing
        from web.read_cache_sizing import resident_size_bytes
        from web.read_cache_sizing import resident_size_bytes as measure

        def probe(obj):
            a = resident_size_bytes(obj, limit=10)
            b = measure(obj, limit=10)
            c = sizing.resident_size_bytes(obj, limit=10)
            return a, b, c
        """
    ).lstrip("\n")

    findings = scanner.scan_file(_vpath("web", "routes", "workbench", "old_sizing.py"), source)
    assert [(f.rule, f.kind, f.line, f.symbol) for f in findings] == [
        ("CACHE-02", "deprecated_sizing_import", 1, "web.read_cache_sizing"),
        ("CACHE-02", "deprecated_sizing_import", 2, "web.read_cache_sizing"),
        ("CACHE-02", "deprecated_sizing_import", 3, "web.read_cache_sizing"),
        ("CACHE-02", "deprecated_sizing_import", 4, "web.read_cache_sizing.resident_size_bytes"),
        ("CACHE-02", "deprecated_sizing_import", 5, "web.read_cache_sizing.resident_size_bytes"),
        ("CACHE-02", "deprecated_sizing_call", 8, "resident_size_bytes"),
        ("CACHE-02", "deprecated_sizing_call", 9, "resident_size_bytes"),
        ("CACHE-02", "deprecated_sizing_call", 10, "resident_size_bytes"),
    ]


def test_cache_02_blocks_gc_get_referents_and_sys_getsizeof_in_all_forms() -> None:
    source = textwrap.dedent(
        """
        import gc
        import gc as _gc
        import sys
        import sys as _sys
        from gc import get_referents as _refs
        from sys import getsizeof as _sizeof

        def sneaky_measure(obj):
            a = gc.get_referents(obj)
            b = _gc.get_referents(obj)
            c = _refs(obj)
            d = sys.getsizeof(obj)
            e = _sys.getsizeof(obj)
            f = _sizeof(obj)
            g = getattr(gc, "get_referents")(obj)
            h = getattr(_sys, "getsizeof")(obj)
            ref_fn = sys.getsizeof
            return a, b, c, d, e, f, g, h, ref_fn
        """
    ).lstrip("\n")

    rel_path = _vpath("core", "services", "workbench", "sneaky.py")
    findings = scanner.scan_file(rel_path, source)
    assert [(f.rule, f.line, f.symbol) for f in findings] == [
        ("CACHE-02", 5, "gc.get_referents"),
        ("CACHE-02", 6, "sys.getsizeof"),
        ("CACHE-02", 9, "gc.get_referents"),
        ("CACHE-02", 10, "gc.get_referents"),
        ("CACHE-02", 11, "gc.get_referents"),
        ("CACHE-02", 12, "sys.getsizeof"),
        ("CACHE-02", 13, "sys.getsizeof"),
        ("CACHE-02", 14, "sys.getsizeof"),
        ("CACHE-02", 15, "gc.get_referents"),
        ("CACHE-02", 16, "sys.getsizeof"),
        ("CACHE-02", 17, "sys.getsizeof"),
    ]
    call_prescription = scanner.render_prescription(findings[2])
    assert call_prescription == (
        f"[CACHE-02] {rel_path}:9｜"
        "生产路径调用 gc.get_referents 进行运行时对象内存探测｜"
        "已编码响应直接用 len(bytes)，结构化读模型走有界快照槽 CachedValue.structured_snapshot 或 wave_only｜"
        "禁止在路由、读模型构造器或辅助函数中反射遍历对象图或手搓内存会计"
    )


def test_cli_exit_codes_and_output_modes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad_rel = _vpath("web", "routes", "workbench", "bad.py")
    _write_repo(
        tmp_path,
        {
            bad_rel: """
                import sys
                from web.read_cache import CachedValue

                def handle(payload):
                    _ = sys.getsizeof(payload)
                    return CachedValue(payload)
            """,
        },
    )

    code_default = scanner.main(["--root", str(tmp_path)])
    assert code_default == 1
    out_text = capsys.readouterr().out
    assert f"[CACHE-01] {bad_rel}:6｜" in out_text
    assert f"[CACHE-02] {bad_rel}:5｜生产路径调用 sys.getsizeof 进行运行时对象内存探测｜" in out_text

    code_json = scanner.main(["--root", str(tmp_path), "--json"])
    assert code_json == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["total"] == 2
    assert payload["by_rule"] == {"CACHE-01": 1, "CACHE-02": 1}
    assert [(item["rule"], item["line"]) for item in payload["findings"]] == [
        ("CACHE-02", 5),
        ("CACHE-01", 6),
    ]


def test_cli_fails_closed_on_syntax_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_repo(tmp_path, {_vpath("core", "broken.py"): "def broken(:\n    pass\n"})
    code = scanner.main(["--root", str(tmp_path)])
    assert code == 2
    assert "源码解析失败" in capsys.readouterr().err
