"""Fast host tests of the dynamic-site probe's pure pieces: the out-of-repository directory guards, the CLI's
refusal exit code and the summary table. Nothing here builds a database or starts the site."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from typing import Dict

import pytest

from tools.dynamic_site_e2e.invariants import MergedGroupKey, plan_invariants
from tools.dynamic_site_e2e.ledger import open_readonly_db
from tools.dynamic_site_e2e.report import (
    HEADER,
    Summary,
    SummaryRow,
    admit_temp_parent,
    admit_work_dir,
    display_width,
    format_summary,
)
from tools.verify_dynamic_site_e2e import REPO_ROOT, main

ROOT = str(REPO_ROOT)


@pytest.mark.parametrize("inside", ["", "tools", "tools/dynamic_site_e2e", "no-such-dynamic-site-e2e-dir"])
def test_paths_in_the_repository_are_refused(inside):
    with pytest.raises(ValueError, match="仓库之外"):
        admit_work_dir(os.path.join(ROOT, inside), ROOT)


@pytest.mark.parametrize("inside", ["tools", "no-such-dynamic-site-e2e-dir"])
def test_directory_links_back_into_the_repository_are_refused(tmp_path, inside):
    link = tmp_path / "work"
    target = os.path.join(ROOT, inside)
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), target], check=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="仓库之外"):
        admit_work_dir(str(link), ROOT)
    assert not os.path.exists(os.path.join(ROOT, "no-such-dynamic-site-e2e-dir"))


def _case_alias(path: str) -> str:
    alias = path.swapcase()
    if not os.path.exists(alias) or not os.path.samefile(alias, path):
        pytest.skip("宿主文件系统区分大小写，换大小写的仓库路径不是同一目录。")
    return alias


@pytest.mark.parametrize("inside", ["", "tools", "no-such-dynamic-site-e2e-dir"])
def test_another_letter_case_of_the_repository_is_refused(inside):
    alias = os.path.join(_case_alias(ROOT), inside)
    with pytest.raises(ValueError, match="仓库之外"):
        admit_work_dir(alias, ROOT)
    with pytest.raises(ValueError, match="仓库之外"):
        admit_temp_parent(alias, ROOT)
    assert not os.path.exists(os.path.join(ROOT, "no-such-dynamic-site-e2e-dir"))


def test_a_non_empty_temporary_parent_outside_the_repository_is_admitted(tmp_path):
    (tmp_path / "other-tool.log").write_text("x", encoding="utf-8")
    assert admit_temp_parent(str(tmp_path), ROOT) == tmp_path.resolve()
    with pytest.raises(ValueError, match="已存在的目录"):
        admit_temp_parent(str(tmp_path / "missing"), ROOT)


def test_cli_exits_2_before_creating_a_work_dir_in_a_temporary_parent_inside_the_repository(monkeypatch, capsys):
    inside = os.path.join(ROOT, "tools", "dynamic_site_e2e")
    before = sorted(os.listdir(inside))
    monkeypatch.setattr(tempfile, "tempdir", inside)
    assert tempfile.gettempdir() == inside
    assert main([]) == 2
    assert sorted(os.listdir(inside)) == before
    assert capsys.readouterr().out.startswith("[dynamic-site-e2e] 系统临时目录必须在仓库之外")


def test_missing_or_empty_directories_outside_the_repository_are_admitted(tmp_path):
    missing = tmp_path / "missing" / "work"
    assert admit_work_dir(str(missing), ROOT) == missing.resolve()
    assert not missing.exists()
    assert admit_work_dir(str(tmp_path), ROOT) == tmp_path.resolve()


def test_non_empty_directories_and_files_are_refused(tmp_path):
    (tmp_path / "left-over.log").write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="不存在或为空目录"):
        admit_work_dir(str(tmp_path), ROOT)
    with pytest.raises(ValueError, match="不存在或为空目录"):
        admit_work_dir(str(tmp_path / "left-over.log"), ROOT)


def test_cli_exits_2_before_touching_a_refused_work_dir(tmp_path, capsys):
    inside = os.path.join(ROOT, "no-such-dynamic-site-e2e-dir")
    assert main(["--work-dir", inside]) == 2
    assert not os.path.exists(inside)
    (tmp_path / "left-over.log").write_text("x", encoding="utf-8")
    assert main(["--work-dir", str(tmp_path)]) == 2
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 2 and all(line.startswith("[dynamic-site-e2e] 工作目录必须") for line in out)


def test_display_width_counts_wide_characters_twice():
    assert display_width("阶段A") == 5
    assert display_width("关键计数 / 版本") == 15
    assert display_width("①") == 1


def test_summary_table_aligns_columns_by_display_width():
    rows = [SummaryRow("A", "建库", "批次93", 5.0, "PASS"), SummaryRow("C1", "试调拖动", "顺延后道1", 2.5, "PASS")]
    assert format_summary(rows).splitlines() == [
        "阶段  动作      关键计数 / 版本  耗时(s)  结论",
        "----  --------  ---------------  -------  ----",
        "A     建库      批次93           5.00     PASS",
        "C1    试调拖动  顺延后道1        2.50     PASS",
    ]


def test_empty_summary_is_header_and_rule():
    assert format_summary([]).splitlines() == [
        "  ".join(HEADER),
        "  ".join("-" * display_width(cell) for cell in HEADER),
    ]


def test_summary_records_finished_steps_and_keeps_the_failing_one_current():
    summary = Summary()
    with summary.step("B", "采用 v1") as facts:
        facts.extend(["v1 工序858", "重叠0"])
    assert [(row.stage, row.action, row.facts, row.verdict) for row in summary.rows] == [
        ("B", "采用 v1", "v1 工序858；重叠0", "PASS")
    ]
    assert summary.current is None and summary.rows[0].seconds >= 0
    with pytest.raises(RuntimeError):
        with summary.step("C2", "二次排产"):
            raise RuntimeError("boom")
    assert len(summary.rows) == 1 and summary.current == ("C2", "二次排产")


def test_open_readonly_db_handles_hash_in_directory_path(tmp_path):
    db_path = tmp_path / "db#test" / "aps.db"
    db_path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.execute("CREATE TABLE ProbeCheck(id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
        conn.execute("INSERT INTO ProbeCheck(id, label) VALUES (1, 'ok')")
        conn.commit()
    with closing(open_readonly_db(db_path)) as conn:
        assert conn.execute("SELECT id, label FROM ProbeCheck").fetchall() == [(1, "ok")]
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO ProbeCheck(id, label) VALUES (2, 'blocked')")


def test_plan_invariants_requires_explicit_merged_external_group_for_shared_window():
    def _ext(seq, op_ref, start, end):
        return {
            "task_ref": f"t-{seq}",
            "operation_ref": op_ref,
            "batch_id": "B1",
            "sequence": seq,
            "source": "external",
            "machine_ref": None,
            "operator_ref": None,
            "start": start,
            "end": end,
            "occupied_segments": [],
        }

    same_window = [
        _ext(10, "op-10", "2026-09-10T08:00:00", "2026-09-12T08:00:00"),
        _ext(20, "op-20", "2026-09-10T08:00:00", "2026-09-12T08:00:00"),
    ]
    with pytest.raises(RuntimeError, match="同批前后道倒挂"):
        plan_invariants(same_window, operator_capacities={})

    groups: Dict[MergedGroupKey, str] = {("B1", "op-10"): "B1::G0", ("B1", "op-20"): "B1::G0"}
    verdict = plan_invariants(same_window, operator_capacities={}, merged_external_groups=groups)
    assert verdict["precedence_pairs"] == 1

    mismatched_window = [
        _ext(10, "op-10", "2026-09-10T08:00:00", "2026-09-12T08:00:00"),
        _ext(20, "op-20", "2026-09-12T08:00:00", "2026-09-14T08:00:00"),
    ]
    with pytest.raises(RuntimeError, match="同一合并外协组成员起止不一致"):
        plan_invariants(mismatched_window, operator_capacities={}, merged_external_groups=groups)
