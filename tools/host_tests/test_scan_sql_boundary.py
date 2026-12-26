"""SQL 边界扫描器正负双轨测试：大小写无关、真实 docstring 放行、f-string（含前置 CTE 插值）整体匹配且不重复计数。"""

from __future__ import annotations

from tools.scan_sql_boundary import scan_sql_boundary_file


def test_sql_literal_and_schema_probe_case_insensitive_and_fstring_single_hit():
    source = "\n".join(
        [
            'q1 = "select id from T"',
            'q2 = "Pragma table_info(t)"',
            'q3 = "SQLITE_MASTER"',
            'q4 = f"select {cols} from T"',
            'q5 = f"{candidate_cte} SELECT COUNT(*) FROM candidate_batches"',
            'q6 = f"{prefix} INSERT INTO t VALUES (1)"',
            'q7 = f"{prefix} UPDATE t SET x = 1"',
            'q8 = f"{prefix} DELETE FROM t"',
            'q9 = f"{prefix}\\nWITH cte AS (SELECT 1) SELECT * FROM cte"',
            'q10 = f"pragma {key}"',
            "def f():",
            '    "not a docstring after stmt"',
            '    "select 1 from t"',
        ]
    )
    hits = scan_sql_boundary_file("core/services/workbench/dashboard/facts.py", source)
    assert [(h["kind"], h["line"]) for h in hits] == [
        ("sql_literal", 1),
        ("schema_probe", 2),
        ("schema_probe", 3),
        ("sql_literal", 4),
        ("sql_literal", 5),
        ("sql_literal", 6),
        ("sql_literal", 7),
        ("sql_literal", 8),
        ("sql_literal", 9),
        ("schema_probe", 10),
        ("sql_literal", 13),
    ]


def test_real_docstrings_and_non_sql_fstrings_are_not_flagged():
    source = "\n".join(
        [
            '"""Select items for display."""',
            "",
            "class Repo:",
            '    """Create a record holder."""',
            "",
            "    def insert_item(self):",
            '        """Insert rows into memory."""',
            '        label = f"{name} 已完成"',
            "        return label",
            "",
            "async def fetch():",
            '    """Update view state."""',
            '    return f"{name} SELECTED 2"',
        ]
    )
    hits = scan_sql_boundary_file("core/services/workbench/dashboard/facts.py", source)
    assert hits == []
