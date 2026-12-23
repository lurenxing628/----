"""五分厂样板库（93 批 858 工序）与它上面的一次排产业务准备，供 CMD_SOLVE 端到端契约测试取真实业务输入。

样板库建在仓外临时目录（建库器在独立进程里跑），业务准备走后台计算的同一条准备链（``business_input``），不经任何求解实现。
"""

from __future__ import annotations

import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence

import pytest

from core.infrastructure.database import get_connection
from core.models.workbench_preflight import SCHEDULING_PREFERENCES_KEY, admit_preflight_input
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.execution.projection import projection_resource_refs
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.archived_capture import ArchivedFactsCapture
from core.services.workbench.facts.plan_closeout import closeout_scope
from core.services.workbench.facts.production_capture import (
    ProductionFactsCapture,
    official_version,
    resolve_active_scope,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.facts.run_input_rows import admit_run_dispositions
from core.services.workbench.facts.scheduling_preferences import decode_stored_preferences
from core.services.workbench.run.input import prepare_business_input, select_scope
from core.services.workbench.run.jobs_facts import materialize_closure, run_execution_projections
from core.services.workbench.run.preflight_facts import ArchivedPreflightFacts, LivePreflightFacts
from data.repositories.system_config_repo import SystemConfigRepository
from data.repositories.workbench_preflight_facts_repo import WorkbenchActiveScopeRepository
from tests._support.paths import REPO_ROOT

#: 样板库的固定起排日；压力变体在同一库上把运行起始日覆盖成 ``WUFENCHANG_STRESS_START``（紧窗口：超窗失败与超期）。
WUFENCHANG_START = "2026-12-21"
WUFENCHANG_STRESS_START = "2027-01-11"
WUFENCHANG_DEMO_AVAILABLE = (REPO_ROOT / "tools" / "wufenchang_demo" / "data" / "scenario.json").is_file()
SKIP_WITHOUT_WUFENCHANG_DEMO = pytest.mark.skipif(
    not WUFENCHANG_DEMO_AVAILABLE,
    reason="local-only wufenchang demo dataset is absent",
)


def build_wufenchang_database(directory: Path) -> Path:
    """在 ``directory``（仓外临时目录）里建五分厂样板库，起排日固定 ``WUFENCHANG_START``。

    建库器自起一个完整的应用宿主（环境变量、退出备份管理器、默认内核会话都是进程级状态），所以走它的命令行入口在
    独立进程里建，测试进程不留宿主状态。"""
    path = directory / "aps.db"
    subprocess.run(
        [sys.executable, "-m", "tools.wufenchang_demo", "--database", str(path), "--start-date", WUFENCHANG_START],
        cwd=str(REPO_ROOT),
        check=True,
        stdout=subprocess.DEVNULL,
    )
    return path


@contextmanager
def open_database(path: Path) -> Iterator[Any]:
    with closing(get_connection(str(path))) as conn:
        yield conn


def stored_settings(conn: Any, batch_codes: Sequence[str] = ()) -> Dict[str, Any]:
    """库里保存的排产窗口设置（建库器写入），批次换成库里全部批次（``batch_codes`` 给定时只取这些）的永久编号。"""
    settings = dict(decode_stored_preferences(SystemConfigRepository(conn).get_value(SCHEDULING_PREFERENCES_KEY)))
    refs = dict(
        conn.execute(
            "SELECT r.entity_key, r.ref FROM WorkbenchEntityRefs r JOIN Batches b "
            "ON b.batch_id = r.entity_key WHERE r.kind = 'batch' AND r.active = 1"
        )
    )
    settings["batch_refs"] = sorted(refs[code] for code in (batch_codes or refs))
    return settings


def run_projections(conn: Any, run_input: Any) -> Any:
    """生产形态的执行投影：所选批次、上一版正式计划所涉批次与起日之后的范围外报工。同排产检查：读事务里读整批结案
    闭包的原始台账事实，读事务外投影，范围外报工在读完事实的写入标记上补读。"""
    with LivePreflightFacts.open(conn) as facts:
        active = facts.bind_scope(resolve_active_scope(conn, batch_refs=run_input.settings["batch_refs"]))
        selected = {row["batch_id"] for row in facts.capture.table("Batches")}
        closeout = closeout_scope(
            facts.capture.table("BatchOperations"),
            selected,
            facts.active_chassis_scope(active.latest_version or 0).batch_ids,
        )
        loaded = materialize_closure(facts, closeout)
    return run_execution_projections(run_input.dates.start, project_loaded_fact_map(loaded), facts=facts)


@contextmanager
def business_input(
    conn: Any, settings: Mapping[str, Any], *, evaluated_at: Optional[datetime] = None, **config: Any
) -> Iterator[Any]:
    """后台计算形态的一次业务准备（同 ``compute_candidate_run`` 的准备）：批次取有效范围（手选 ∪ 最新正式版在用底盘批次，
    同排产检查写回的 ``batch_refs``），提交侧准入输入、生产执行投影与受理归档的处置，在冻结的运行归档
    （``ArchivedFactsCapture``）上准备；业务准备只在 ``with`` 块里有效（归档台账快照随它关闭）。``config`` 覆盖配置快照的字段
    （算法、目标、构造方式、图模式、排序与权重）。"""
    scope = WorkbenchActiveScopeRepository(conn)
    refs = sorted({*settings["batch_refs"], *scope.active_chassis_batch_refs(scope.latest_official_head()["version"])})
    run_input = admit_preflight_input(dict(settings, batch_refs=refs))
    when = evaluated_at or run_input.dates.start
    projections = run_projections(conn, run_input)
    with LivePreflightFacts.open(conn) as live:
        active = live.bind_scope(resolve_active_scope(conn, batch_refs=refs))
        live.materialize_preflight()
        selection = select_scope(live, refs)
        live.active_chassis_scope(active.latest_version or 0)
        live.materialize_ledger_facts(
            operation_refs=projections.by_ref,
            resource_refs={ref for row in projections.by_ref.values() for ref in projection_resource_refs(row)},
        )
    live.bind_execution(projections)
    dispositions = prepare_business_input(
        run_input,
        projections,
        facts=live,
        selection=selection,
        evaluated_at=when,
        baseline_version=active.latest_version,
    ).dispositions
    with candidate_read_snapshot(conn):
        capture = ProductionFactsCapture(conn)
        active = resolve_active_scope(conn, batch_refs=refs)
        capture.bind_scope(active)
        baseline_version = active.latest_version
        busy_refs = [ref for ref, row in projections.by_ref.items() if row.execution_state != "unreported"]
        with ExecutionLedgerService(conn).read_snapshot() as ledger:
            busy = {ref: row["batch_id"] for ref, row in ledger.reader.operation_rows(ledger, busy_refs).items()}
        archive = capture.scoped_archive(
            capture.prepare_scoped_archive(refs, baseline_version=baseline_version, busy_operations=busy)
        )
    with ArchivedPreflightFacts.open(ArchivedFactsCapture(archive)) as facts:
        facts.bind_execution(projections)
        yield prepare_business_input(
            run_input,
            projections,
            facts=facts,
            selection=select_scope(facts, refs),
            evaluated_at=when,
            baseline_version=official_version(facts.capture),
            admitted_dispositions=admit_run_dispositions(dispositions),
            config_snapshot=replace(facts.configuration(), **config),
        )
