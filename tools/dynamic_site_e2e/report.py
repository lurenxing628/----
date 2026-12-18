"""Pure pieces of the probe: the out-of-repository directory guards and the reconciliation summary table."""

import os
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, NamedTuple, Optional, Sequence, Tuple

PASSED_LINE = "[dynamic-site-e2e] PASSED"
HEADER = ("阶段", "动作", "关键计数 / 版本", "耗时(s)", "结论")


def _outside_repository(path: str, repo_root: str, role: str) -> Path:
    """The real path of ``path`` (symbolic links resolved) once none of its existing ancestors is the repository by file
    identity, so another letter case of the repository path on a case-insensitive host is refused as well."""
    real = Path(os.path.realpath(path))
    if any(ancestor.exists() and os.path.samefile(str(ancestor), repo_root) for ancestor in (real, *real.parents)):
        raise ValueError(f"{role}必须在仓库之外：{real} 落在仓库 {repo_root} 内。")
    return real


def admit_temp_parent(parent: str, repo_root: str) -> Path:
    """The system temporary directory the default work directory is created in: an existing directory outside the
    repository (it may hold other entries)."""
    real = _outside_repository(parent, repo_root, "系统临时目录")
    if not real.is_dir():
        raise ValueError(f"系统临时目录必须是已存在的目录：{real}")
    return real


def admit_work_dir(path: str, repo_root: str) -> Path:
    """An explicit work directory outside the repository that is missing or empty. Every database, log and backup of
    the probe lives there."""
    real = _outside_repository(path, repo_root, "工作目录")
    if real.exists() and (not real.is_dir() or any(real.iterdir())):
        raise ValueError(f"工作目录必须不存在或为空目录：{real}")
    return real


class SummaryRow(NamedTuple):
    stage: str
    action: str
    facts: str
    seconds: float
    verdict: str


def display_width(text: str) -> int:
    """Terminal columns of ``text``: wide and full-width characters take two."""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def _cells(row: Sequence[str], widths: Sequence[int]) -> str:
    return "  ".join(cell + " " * (width - display_width(cell)) for cell, width in zip(row, widths)).rstrip()


def format_summary(rows: Sequence[SummaryRow]) -> str:
    """The aligned summary table: a header, a rule and one line per finished step."""
    table: List[Tuple[str, ...]] = [HEADER]
    table.extend((row.stage, row.action, row.facts, f"{row.seconds:.2f}", row.verdict) for row in rows)
    widths = [max(display_width(line[column]) for line in table) for column in range(len(HEADER))]
    lines = [_cells(table[0], widths), "  ".join("-" * width for width in widths)]
    lines.extend(_cells(line, widths) for line in table[1:])
    return "\n".join(lines)


class Summary:
    """Records each finished step; ``current`` names the step still running when a failure stops the probe."""

    def __init__(self) -> None:
        self.rows: List[SummaryRow] = []
        self.current: Optional[Tuple[str, str]] = None

    @contextmanager
    def step(self, stage: str, action: str) -> Iterator[List[str]]:
        """Time one step; the caller appends its key facts to the yielded list. A step that raises is not recorded
        and stays ``current``."""
        started = time.monotonic()
        self.current = (stage, action)
        facts: List[str] = []
        yield facts
        self.rows.append(SummaryRow(stage, action, "；".join(facts), time.monotonic() - started, "PASS"))
        self.current = None
