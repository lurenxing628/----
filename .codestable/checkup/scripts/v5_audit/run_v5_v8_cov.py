"""V5 Module 4 Part B Runner: Run all official Node UI contract tests with isolated NODE_V8_COVERAGE."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Tuple

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import common  # noqa: E402

REPO_ROOT = Path(common.REPO_ROOT)
OUT_DIR = Path(common.OUT_DIR)
RUN_META_PATH = OUT_DIR / "v8_run_meta_v5.json"
COV_JSON_PATH = OUT_DIR / "v5_v8_cov.json"
V8_PUBLISH_LOCK_PATH = OUT_DIR / ".v5_v8_publish.lock"
PARSER_SCRIPT = Path(_SCRIPT_DIR) / "parse_v8_cov_v5.cjs"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from scripts.workbench.node_runtime import execute_selected_node, select_node_runtime  # noqa: E402
from tests.workbench.test_ui_refinement_node_contracts import (  # noqa: E402
    history_condition_field_sets,
    test_shared_ui_node_contract,
)
from web.routes.workbench.navigation_metadata import NAVIGATION_RULES  # noqa: E402


def load_official_contracts() -> Tuple[str, ...]:
    """Read the single source of truth for Node UI contract tests from pytest parametrization."""
    for mark in test_shared_ui_node_contract.pytestmark:
        if mark.name == "parametrize" and len(mark.args) >= 2 and mark.args[0] == "name":
            contracts = tuple(mark.args[1])
            if not contracts:
                raise RuntimeError("Official Node UI contract list is empty")
            return contracts
    raise RuntimeError("Failed to locate parametrized Node UI contract list in test_ui_refinement_node_contracts.py")


def _safe_cleanup_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _read_published_dump_dir(run_meta_path: Path, out_dir: Path) -> Optional[Path]:
    if not run_meta_path.is_file():
        return None
    meta = json.loads(run_meta_path.read_text(encoding="utf-8"))
    raw = meta.get("v8_dump_dir") if isinstance(meta, dict) else None
    return (out_dir / raw.strip()) if isinstance(raw, str) and raw.strip() else None


def _publish_v8_artifacts_atomically(
    staging_meta: Path,
    staging_cov: Path,
    *,
    batch_v8_dir: Path,
    publish_state: Dict[str, bool],
    out_dir: Path = OUT_DIR,
    run_meta_path: Path = RUN_META_PATH,
    cov_json_path: Path = COV_JSON_PATH,
    lock_path: Path = V8_PUBLISH_LOCK_PATH,
) -> None:
    """Atomically publish matching V8 meta & coverage JSON under an exclusive lock,
    then remove the previously published superseded batch dir without disturbing concurrent peers."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out_real = out_dir.resolve()
    batch_real = batch_v8_dir.resolve()
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            prev_dump_dir = _read_published_dump_dir(run_meta_path, out_dir)
            os.replace(staging_meta, run_meta_path)
            os.replace(staging_cov, cov_json_path)
            publish_state["published"] = True
            if prev_dump_dir is not None and prev_dump_dir.exists():
                prev_real = prev_dump_dir.resolve()
                if (
                    prev_real != batch_real
                    and prev_real.parent == out_real
                    and prev_real.name.startswith("v8_cov_v5_")
                ):
                    shutil.rmtree(prev_real)
            legacy_dir = out_dir / "v8_cov_v5"
            if legacy_dir.is_dir():
                shutil.rmtree(legacy_dir)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def main() -> None:
    contracts = load_official_contracts()
    base_env = dict(os.environ)
    base_env["WORKBENCH_NAVIGATION_RULES"] = json.dumps(NAVIGATION_RULES)
    # 历史契约的条件字段与官方登记入口同源：取自真实历史响应，流程临时库放仓外。
    with tempfile.TemporaryDirectory(prefix="v5_history_fields_") as history_dir:
        base_env["WORKBENCH_HISTORY_CONDITION_FIELDS"] = json.dumps(history_condition_field_sets(Path(history_dir)))

    explicit_node = (base_env.get("APS_V5_NODE_BIN") or "").strip() or None
    runtime = select_node_runtime(base_env, explicit_node=explicit_node)

    v8_batch_id = uuid.uuid4().hex
    staging_tag = f"{os.getpid()}_{v8_batch_id[:12]}"
    batch_v8_dir = OUT_DIR / f"v8_cov_v5_{v8_batch_id}"
    staging_meta = OUT_DIR / f".v8_run_meta_v5.staging.{staging_tag}.json"
    staging_cov = OUT_DIR / f".v5_v8_cov.staging.{staging_tag}.json"

    publish_state: Dict[str, bool] = {"published": False}
    try:
        batch_v8_dir.mkdir(parents=True, exist_ok=False)
        runs = []
        for idx, name in enumerate(contracts):
            t0 = time.time()
            contract_dir = batch_v8_dir / f"{idx:02d}_{Path(name).stem}"
            contract_dir.mkdir(parents=True, exist_ok=False)
            run_env = dict(base_env)
            run_env["NODE_V8_COVERAGE"] = str(contract_dir)
            proc = execute_selected_node(
                runtime,
                [REPO_ROOT / "tests" / name],
                cwd=REPO_ROOT,
                env=run_env,
                timeout=60,
            )
            new_files = sorted(
                p.relative_to(batch_v8_dir).as_posix()
                for p in contract_dir.glob("*.json")
            )
            dt = round(time.time() - t0, 3)
            runs.append(
                {
                    "name": name,
                    "returncode": proc.returncode,
                    "elapsed_seconds": dt,
                    "contract_dir": contract_dir.name,
                    "v8_dump_files": new_files,
                    "stderr_tail": proc.stderr[-400:] if proc.returncode != 0 else "",
                }
            )
            status = "PASS" if proc.returncode == 0 else f"FAIL({proc.returncode})"
            print(f"  [{status}] {name} ({dt}s, +{len(new_files)} v8 files)")

        passed = sum(1 for r in runs if r["returncode"] == 0)
        print(f"V5 Node contracts finished ({runtime.version}): {passed}/{len(runs)} passed.")
        if passed != len(runs):
            sys.exit(1)

        with open(staging_meta, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "v8_batch_id": v8_batch_id,
                    "v8_dump_dir": batch_v8_dir.name,
                    "node_realpath": runtime.realpath,
                    "node_version": runtime.version,
                    "runs": runs,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        parse_env = dict(base_env)
        parse_env.pop("NODE_V8_COVERAGE", None)
        proc_parse = execute_selected_node(
            runtime,
            [PARSER_SCRIPT, "--meta", str(staging_meta), "--out", str(staging_cov)],
            cwd=REPO_ROOT,
            env=parse_env,
            timeout=60,
        )
        if proc_parse.stdout:
            sys.stdout.write(proc_parse.stdout)
        if proc_parse.stderr:
            sys.stderr.write(proc_parse.stderr)
        if proc_parse.returncode != 0:
            sys.exit(proc_parse.returncode)

        _publish_v8_artifacts_atomically(
            staging_meta,
            staging_cov,
            batch_v8_dir=batch_v8_dir,
            publish_state=publish_state,
            out_dir=OUT_DIR,
            run_meta_path=RUN_META_PATH,
            cov_json_path=COV_JSON_PATH,
            lock_path=V8_PUBLISH_LOCK_PATH,
        )
    finally:
        if not publish_state["published"]:
            _safe_cleanup_path(staging_meta)
            _safe_cleanup_path(staging_cov)
            _safe_cleanup_path(batch_v8_dir)


if __name__ == "__main__":
    main()
