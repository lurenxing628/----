"""端到端运行时自证探针：仓外建五分厂样板库，经真实 HTTP 与真实 Go 求解器跑通静态建库 → 首版采用 v1 →
六类现场变化 → 试调拖动顺延采用 v2 → 带在用底盘二次重排采用 v3 → 甘特/负荷/历史/导出四方对账。

用法：
    python -m tools.verify_dynamic_site_e2e [--start-date YYYY-MM-DD] [--work-dir 仓外空目录] [--keep-work-dir]

退出码：0 全闭环通过（末行 ``[dynamic-site-e2e] PASSED``）；1 某一步或不变量失败（打印失败上下文并保留工作目录）；
2 工作目录（或默认模式下的系统临时目录）不在仓外、或显式工作目录不是空目录，此时不建任何目录。
"""

import argparse
import shutil
import sys
import tempfile
import time
import traceback
from datetime import date
from pathlib import Path
from typing import Optional, Sequence

from tools.dynamic_site_e2e.report import PASSED_LINE, Summary, admit_temp_parent, admit_work_dir, format_summary

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_START_DATE = "2026-09-07"


def _arguments(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="五分厂样板动态现场端到端运行时自证（真实 HTTP + 真实 Go 求解器）。")
    parser.add_argument(
        "--start-date",
        type=date.fromisoformat,
        default=date.fromisoformat(DEFAULT_START_DATE),
        help="排产起日，周末顺延到周一（以建库写入的排产窗口起日为准），默认 " + DEFAULT_START_DATE + "（周一）",
    )
    parser.add_argument("--work-dir", help="仓库之外、不存在或为空的工作目录；省略时在系统临时目录新建")
    parser.add_argument("--keep-work-dir", action="store_true", help="成功后也保留工作目录")
    return parser.parse_args(argv)


def _print_failure(summary: Summary, work_dir: Path) -> None:
    stage, action = summary.current if summary.current is not None else ("-", "-")
    print(format_summary(summary.rows))
    print(f"[dynamic-site-e2e] FAILED 阶段 {stage} · {action}")
    traceback.print_exc(file=sys.stdout)
    print(f"[dynamic-site-e2e] 工作目录已保留：{work_dir}")


def _work_dir(requested: Optional[str]) -> Path:
    """The admitted work directory, created only after its guard passed: a fresh directory in the system temporary
    directory, or the explicit ``requested`` one."""
    if requested is None:
        parent = admit_temp_parent(tempfile.gettempdir(), str(REPO_ROOT))
        return Path(tempfile.mkdtemp(prefix="aps-dynamic-site-e2e-", dir=str(parent)))
    work_dir = admit_work_dir(requested, str(REPO_ROOT))
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir


def main(argv: Optional[Sequence[str]] = None) -> int:
    arguments = _arguments(argv)
    created = arguments.work_dir is None
    try:
        work_dir = _work_dir(arguments.work_dir)
    except ValueError as exc:
        print("[dynamic-site-e2e] " + str(exc))
        return 2
    from tools.dynamic_site_e2e.flow import run_probe

    summary = Summary()
    started = time.monotonic()
    try:
        run_probe(work_dir, arguments.start_date, summary)
    except Exception:
        _print_failure(summary, work_dir)
        return 1
    print(format_summary(summary.rows))
    print(f"[dynamic-site-e2e] 总耗时 {time.monotonic() - started:.1f}s")
    if created and not arguments.keep_work_dir:
        shutil.rmtree(str(work_dir))
    else:
        print(f"[dynamic-site-e2e] 工作目录：{work_dir}")
    print(PASSED_LINE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
