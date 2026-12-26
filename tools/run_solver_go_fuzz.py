"""solver_go 原生 Fuzz 巡检：发现全部 ``func FuzzXxx(f *testing.F)`` 目标，默认跑种子语料快检，给出时长时逐目标随机撞击。

目标只认 ``go test -list '^Fuzz' ./...`` 的列举（写在测试源码字符串里的门禁夹具不算目标），并要求覆盖
``REQUIRED_PACKAGES`` 全部 9 个领域包、目标数不少于 ``MIN_TARGETS``，否则不跑任何目标直接失败。Go 可执行文件与子进程环境同
``tools/run_solver_go_gate.py``：经 ``core.infrastructure.kernel_session.resolve_go_binary`` 解析一次，环境取 ``go_command_env``。

- 默认（省略 ``--fuzztime`` 或写 0）：``go test -json -count=1 -run '^Fuzz' <含目标的包>``，只跑各目标的种子语料。顶层
  ``pass`` 不算数（空种子语料与种子全 ``skip`` 时 go 照样报顶层通过）：每个选中目标必须顶层通过且至少一条种子子测试通过，
  否则原样打出所在包的输出并列出缺失目标；全部达标时打印通过目标数与种子子测试数。
- ``--fuzztime 2s``：``-fuzz`` 每次只能跑一个包的一个目标，按发现顺序逐个执行 ``go test -fuzz=^目标$ -fuzztime=2s -run=^$ <包>``，
  全部跑完后打印结果表。go 在预热语料（baseline coverage）跑完前耗尽预算时照样退出 0，而预热后执行 0 次：退出 0 的目标还要从
  输出读出预热语料数与最后一条累计执行数，后者大于前者才算撞击过，否则记 ``NO_MUTATION`` 失败。go 把撞击中积累的语料写在
  GOCACHE（仓外），正常跑完不改动工作区；目标失败时 go 把崩溃输入写进该包 ``testdata/fuzz/<目标>/``，这些文件原样保留并列出路径。
- ``--package <子串>``：只跑包路径含该子串的目标。

工具链不可用退出 2；目标发现不达标、过滤后为空、种子快检有目标没跑到种子或任一撞击目标失败（含 ``NO_MUTATION``）退出 1；
go 命令自身失败沿用它的退出码。

用法：python tools/run_solver_go_fuzz.py [--fuzztime 2s] [--package search]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from typing import Dict, List, NamedTuple, Optional, Sequence, Set, Tuple

if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.infrastructure.kernel_session import KernelToolchainError, go_command_env, resolve_go_binary

SOLVER_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "solver_go")
MODULE_PATH = "aps/solver_go"
REQUIRED_PACKAGES = (
    "internal/calendar",
    "internal/num",
    "internal/project",
    "internal/model",
    "internal/slot",
    "internal/preflight",
    "internal/eval",
    "internal/decode",
    "internal/search",
)
MIN_TARGETS = 15
SEED_MODE_FUZZTIME = "0"

_TAG = "[solver-go-fuzz]"
_TARGET_LINE = re.compile(r"^Fuzz\w*$")
_PACKAGE_LINE = re.compile(r"^ok\s+(\S+)")
_BASELINE_DONE = re.compile(r"gathering baseline coverage:\s+\d+/(\d+)\s+completed,\s+now fuzzing with")
_EXECS = re.compile(r"execs:\s+(\d+)")


class FuzzTarget(NamedTuple):
    package: str  # 相对模块根的包路径，如 internal/calendar
    name: str


def parse_listing(output: str) -> List[FuzzTarget]:
    """解析 ``go test -list '^Fuzz'`` 的输出：每个包先列目标名，再以 ``ok  <导入路径>`` 行收尾。"""
    targets: List[FuzzTarget] = []
    pending: List[str] = []
    for line in output.splitlines():
        if _TARGET_LINE.match(line):
            pending.append(line)
            continue
        matched = _PACKAGE_LINE.match(line)
        if matched:
            package = matched.group(1)[len(MODULE_PATH) + 1 :]
            targets.extend(FuzzTarget(package, name) for name in pending)
            pending = []
    return targets


def coverage_problems(targets: Sequence[FuzzTarget]) -> List[str]:
    packages = {target.package for target in targets}
    problems = [f"包 {package} 没有发现任何 Fuzz 目标" for package in REQUIRED_PACKAGES if package not in packages]
    if len(targets) < MIN_TARGETS:
        problems.append(f"只发现 {len(targets)} 个 Fuzz 目标，至少应有 {MIN_TARGETS} 个")
    return problems


def _by_package(targets: Sequence[FuzzTarget]) -> Dict[str, List[str]]:
    grouped: Dict[str, List[str]] = {}
    for target in targets:
        grouped.setdefault(target.package, []).append(target.name)
    return grouped


def _corpus_files(target: FuzzTarget) -> List[str]:
    corpus_dir = os.path.join(SOLVER_DIR, *target.package.split("/"), "testdata", "fuzz", target.name)
    try:
        return [os.path.join(corpus_dir, name) for name in os.listdir(corpus_dir)]
    except FileNotFoundError:
        return []


class SeedEvents(NamedTuple):
    """``go test -json`` 事件归并；包键是完整导入路径（``aps/solver_go/internal/...``）。"""

    run_targets: Set[Tuple[str, str]]  # 顶层 run 事件里出现的 Fuzz 目标（包, 目标）
    passed: Set[Tuple[str, str]]  # 顶层通过的 Fuzz 目标（包, 目标）
    seeds: Dict[Tuple[str, str], int]  # Fuzz 目标下通过的直接种子子测试数
    failed_packages: Set[str]  # 包级结论为 fail 或构建失败的包
    outputs: Dict[str, List[str]]  # 各包原样输出，构建输出归到被构建的包


class SeedVerification(NamedTuple):
    """Fuzz 种子核验结果：实际核验目标列表、未通过目标、覆盖度问题与通过的种子子测试总数。"""

    targets: List[FuzzTarget]
    missing: List[FuzzTarget]
    coverage_errors: List[str]
    seeds: int


def read_seed_events(stdout: str) -> SeedEvents:
    events = SeedEvents(set(), set(), {}, set(), {})
    for line in stdout.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        action = event["Action"]
        if action == "build-output":
            events.outputs.setdefault(event["ImportPath"].split(" ")[0], []).append(event["Output"])
        elif action == "build-fail":
            events.failed_packages.add(event["ImportPath"].split(" ")[0])
        elif action == "output":
            events.outputs.setdefault(event["Package"], []).append(event["Output"])
        elif action == "fail" and "Test" not in event:
            events.failed_packages.add(event["Package"])
        elif action == "run" and "Test" in event:
            test_name = event["Test"]
            if "/" not in test_name and _TARGET_LINE.match(test_name):
                events.run_targets.add((event["Package"], test_name))
        elif action == "pass" and "Test" in event:
            target, sep, seed = event["Test"].partition("/")
            if not _TARGET_LINE.match(target):
                continue
            key = (event["Package"], target)
            if not sep:
                events.passed.add(key)
            elif "/" not in seed:
                events.seeds[key] = events.seeds.get(key, 0) + 1
    return events


def verify_seed_events(
    events: SeedEvents,
    expected_targets: Optional[Sequence[FuzzTarget]] = None,
) -> SeedVerification:
    """核验 ``go test -json`` 事件里的 Fuzz 目标覆盖与非空种子通过。

    ``expected_targets`` 为 None 时（全量 ``go test -json -count=1 ./...``），从顶层 ``run`` 事件识别全部
    ``^Fuzz`` 目标并检查 ``REQUIRED_PACKAGES`` 与 ``MIN_TARGETS``；传入目标列表时逐项核验。
    """
    if expected_targets is None:
        prefix = MODULE_PATH + "/"
        targets = sorted(
            (FuzzTarget(pkg[len(prefix) :], name) for pkg, name in events.run_targets if pkg.startswith(prefix)),
            key=lambda item: (item.package, item.name),
        )
        coverage_errors = coverage_problems(targets)
    else:
        targets = list(expected_targets)
        coverage_errors = []
    missing: List[FuzzTarget] = []
    seeds = 0
    for target in targets:
        key = (f"{MODULE_PATH}/{target.package}", target.name)
        if key in events.passed and events.seeds.get(key, 0) > 0:
            seeds += events.seeds[key]
        else:
            missing.append(target)
    return SeedVerification(targets=targets, missing=missing, coverage_errors=coverage_errors, seeds=seeds)


def _run_seeds(go: str, env: Dict[str, str], targets: Sequence[FuzzTarget]) -> int:
    packages = ["./" + package for package in _by_package(targets)]
    print(f"{_TAG} 种子语料快检：go test -json -count=1 -run '^Fuzz' {' '.join(packages)}", flush=True)
    completed = subprocess.run(
        [go, "test", "-json", "-count=1", "-run", "^Fuzz", *packages],
        cwd=SOLVER_DIR,
        env=env,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    events = read_seed_events(completed.stdout)
    result = verify_seed_events(events, targets)
    shown = events.failed_packages | {f"{MODULE_PATH}/{target.package}" for target in result.missing}
    for package, lines in sorted(events.outputs.items()):
        if package in shown:
            print("".join(lines), end="", flush=True)
    for target in result.missing:
        print(
            f"{_TAG} 未通过：{target.package} {target.name}（须顶层通过且至少一条种子子测试通过）",
            file=sys.stderr,
            flush=True,
        )
    if completed.returncode != 0:
        return completed.returncode
    if result.missing:
        return 1
    print(f"{_TAG} 种子语料通过：{len(result.targets)}/{len(result.targets)} 个目标，{result.seeds} 条种子", flush=True)
    return 0


def mutation_count(output: str) -> int:
    """``-fuzz`` 输出里能证实的预热后执行次数（go 的 ``execs`` 含新语料最小化执行，不全是随机变异）：最后一条 ``execs:`` 累计执行数
    减去预热语料数；预热没跑完或没有执行计数时为 0。"""
    baseline = _BASELINE_DONE.search(output)
    execs = _EXECS.findall(output)
    if baseline is None or not execs:
        return 0
    return int(execs[-1]) - int(baseline.group(1))


def _run_fuzz(go: str, env: Dict[str, str], targets: Sequence[FuzzTarget], fuzztime: str) -> int:
    rows = []
    for index, target in enumerate(targets, start=1):
        print(f"{_TAG} ({index}/{len(targets)}) {target.package} {target.name} -fuzztime={fuzztime}", flush=True)
        before = set(_corpus_files(target))
        started = time.monotonic()
        completed = subprocess.run(
            [
                go,
                "test",
                "-count=1",
                "-run=^$",
                f"-fuzz=^{target.name}$",
                f"-fuzztime={fuzztime}",
                "./" + target.package,
            ],
            cwd=SOLVER_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
        elapsed = time.monotonic() - started
        mutations = mutation_count(completed.stdout)
        if completed.returncode != 0:
            status = f"FAIL({completed.returncode})"
            print(completed.stdout, end="", flush=True)
            for path in sorted(set(_corpus_files(target)) - before):
                print(f"{_TAG} 崩溃输入已保留：{os.path.relpath(path, os.path.dirname(SOLVER_DIR))}", flush=True)
        elif mutations < 1:
            status = "NO_MUTATION"
            print(completed.stdout, end="", flush=True)
            print(
                f"{_TAG} {target.name} 预热语料跑完前预算已耗尽，预热后执行 0 次：请增大 --fuzztime",
                file=sys.stderr,
                flush=True,
            )
        else:
            status = "ok"
        rows.append((target, status, mutations, elapsed))
    width = max(len(target.package) for target, _, _, _ in rows)
    print(f"{_TAG} 结果（每个目标 -fuzztime={fuzztime}）：", flush=True)
    for target, status, mutations, elapsed in rows:
        print(
            f"  {status:<11} {target.package:<{width}}  {target.name}  预热后执行 {mutations} 次  {elapsed:.1f}s",
            flush=True,
        )
    failed = sum(1 for _, status, _, _ in rows if status != "ok")
    if failed:
        print(f"{_TAG} failed: {failed}/{len(rows)} 个目标失败", file=sys.stderr, flush=True)
        return 1
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="solver_go 原生 Fuzz 巡检：种子语料快检或逐目标随机撞击")
    parser.add_argument(
        "--fuzztime",
        default=SEED_MODE_FUZZTIME,
        help="每个目标的随机撞击时长，写法同 go test -fuzztime（如 2s、10s）；省略或 0 只跑种子语料",
    )
    parser.add_argument("--package", default="", help="只跑包路径含该子串的目标（如 search、internal/eval）")
    args = parser.parse_args(argv)
    try:
        go = resolve_go_binary()
    except KernelToolchainError as exc:
        print(f"{_TAG} {exc}", file=sys.stderr, flush=True)
        return 2
    env = go_command_env()
    started = time.monotonic()
    listing = subprocess.run(
        [go, "test", "-list", "^Fuzz", "./..."],
        cwd=SOLVER_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    if listing.returncode != 0:
        print(listing.stdout, end="", flush=True)
        print(f"{_TAG} failed: go test -list returncode={listing.returncode}", file=sys.stderr, flush=True)
        return listing.returncode
    targets = parse_listing(listing.stdout)
    problems = coverage_problems(targets)
    if problems:
        for problem in problems:
            print(f"{_TAG} {problem}", file=sys.stderr, flush=True)
        return 1
    selected = [target for target in targets if args.package in target.package]
    if not selected:
        print(f"{_TAG} 没有包路径含 {args.package!r} 的 Fuzz 目标", file=sys.stderr, flush=True)
        return 1
    grouped = _by_package(selected)
    print(f"{_TAG} 发现 {len(targets)} 个目标，本次运行 {len(grouped)} 个包 {len(selected)} 个目标：", flush=True)
    for package, names in grouped.items():
        print(f"{_TAG}   {package}: {' '.join(names)}", flush=True)
    if args.fuzztime == SEED_MODE_FUZZTIME:
        returncode = _run_seeds(go, env, selected)
    else:
        returncode = _run_fuzz(go, env, selected, args.fuzztime)
    elapsed = time.monotonic() - started
    if returncode != 0:
        print(f"{_TAG} failed: returncode={returncode}，总耗时 {elapsed:.1f}s", file=sys.stderr, flush=True)
        return returncode
    print(f"{_TAG} passed，总耗时 {elapsed:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
