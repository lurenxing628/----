"""秒级纯逻辑宿主单测：不启动浏览器，核验 CDP 冒烟单源 17 入口、确定性静默窗、预算边界、进程组回收与正负裁决器。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

import tools.verify_ui_cdp_smoke as smoke_mod
from tools.verify_ui_cdp_smoke import (
    _BOOT_PROBE_JS,
    _DOM_SNAPSHOT_JS,
    DEFAULT_TARGETS,
    STAGE_EMPTY,
    STAGE_POPULATED,
    TRIAL_STANDALONE_PATH,
    PageEventTracker,
    SmokeTarget,
    _check_target,
    _install_signal_handlers,
    _pgid_has_members,
    _run_stage,
    _running_flask_and_solver,
    _SmokeInterrupted,
    _terminate_posix_process_group,
    evaluate_page_result,
    resolve_targets,
)
from web.routes.workbench.navigation_metadata import VIEW_TITLES

_BASE_URL = "http://127.0.0.1:51234"
_TARGET_MAP = {target.name: target for target in DEFAULT_TARGETS}


def _clean_dom(target: SmokeTarget, **overrides: Any) -> Dict[str, Any]:
    hits = {
        "planProjectionButtons": 0,
        "planBars": 0,
        "planGraphState": 0,
        "fieldTasks": 0,
        "actualGanttRows": 0,
        "reportRows": 0,
        "outsourcingRefs": 0,
        "trialRefs": 0,
        "choosePlanButtons": 0,
    }
    if "dataHits" in overrides:
        hits.update(overrides.pop("dataHits"))
    dom: Dict[str, Any] = {
        "readyState": "complete",
        "path": target.path,
        "title": f"{target.expected_title} · APS 智能排产",
        "bootState": "ready",
        "hasPanel": True,
        "panelChildren": 3,
        "panelTextLen": 80,
        "unknownViewFallback": False,
        "renderFailures": 0,
        "wbErrors": [],
        "serverErrorMessages": [],
        "busyNodes": [],
        "activeTabId": f"wb-view-tab-{target.view}" if target.view in ("analysis", "gantt", "delay") else "",
        "dataHits": hits,
    }
    dom.update(overrides)
    return dom


def _http_exchange(
    tracker: PageEventTracker,
    *,
    req_id: str,
    path: str,
    status: int,
    method: str = "GET",
    now: float = 1.0,
    error_code: str = "",
) -> None:
    url = _BASE_URL + path
    tracker.consume(
        {
            "method": "Network.requestWillBeSent",
            "params": {"requestId": req_id, "request": {"url": url, "method": method}},
        },
        now=now,
    )
    tracker.consume(
        {
            "method": "Network.responseReceived",
            "params": {"requestId": req_id, "response": {"url": url, "status": status}},
        },
        now=now + 0.01,
    )
    tracker.consume({"method": "Network.loadingFinished", "params": {"requestId": req_id}}, now=now + 0.02)
    if error_code:
        tracker.attach_error_code(req_id, error_code)


def _assert_rejected(
    stage: str,
    target_name: str,
    expect_fragment: str,
    *,
    dom_patch: Optional[Dict[str, Any]] = None,
    tracker: Optional[PageEventTracker] = None,
    plans_empty: Optional[bool] = None,
    timed_out: bool = False,
) -> Dict[str, Any]:
    target = _TARGET_MAP[target_name]
    ok, report = evaluate_page_result(
        stage=stage,
        target=target,
        dom=_clean_dom(target, **(dom_patch or {})),
        tracker=tracker or PageEventTracker(started_at=0.0),
        timed_out=timed_out,
        plans_list_empty=plans_empty,
    )
    assert ok is False
    assert any(expect_fragment in item for item in report["failures"]), report["failures"]
    return report


class FakeCdpClient:
    """确定性单调时钟内存 CDP 桩：按时间表投递事件并记录首次 DOM 采样时刻与诊断调用数。"""

    def __init__(
        self,
        *,
        nav_result: Dict[str, Any],
        scheduled_events: Sequence[Tuple[float, Dict[str, Any]]],
        dom_snapshot: Dict[str, Any],
        response_bodies: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self._nav_result = nav_result
        self._pending: List[Tuple[float, Dict[str, Any]]] = sorted(scheduled_events, key=lambda item: item[0])
        self._dom_snapshot = dom_snapshot
        self._response_bodies = response_bodies or {}
        self.now = 0.0
        self.events: List[Dict[str, Any]] = []
        self.navigate_calls = 0
        self.probe_calls = 0
        self.snapshot_calls = 0
        self.body_calls = 0
        self.snapshot_times: List[float] = []

    def clock(self) -> float:
        return self.now

    def _flush_due(self) -> None:
        while self._pending and self._pending[0][0] <= self.now + 1e-12:
            _, event = self._pending.pop(0)
            self.events.append(event)

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 15.0) -> Dict[str, Any]:
        if method == "Page.navigate":
            self.navigate_calls += 1
            self._flush_due()
            return self._nav_result
        if method == "Network.getResponseBody":
            self.body_calls += 1
            req_id = (params or {})["requestId"]
            return {"body": json.dumps(self._response_bodies[req_id]), "base64Encoded": False}
        raise AssertionError(f"unexpected CDP call: {method}")

    def drain_events(self, wait_seconds: float) -> None:
        if wait_seconds > 0:
            self.now = round(self.now + wait_seconds, 9)
        self._flush_due()

    def eval_js(self, expression: str, timeout: float = 10.0) -> Any:
        if expression == _BOOT_PROBE_JS:
            self.probe_calls += 1
            return {"readyState": "complete", "bootState": "ready", "renderFailures": 0}
        if expression == _DOM_SNAPSHOT_JS:
            self.snapshot_calls += 1
            self.snapshot_times.append(self.now)
            return self._dom_snapshot
        raise AssertionError(f"unexpected eval_js expression: {expression[:40]}")


def test_targets_derive_from_view_titles_and_resolve_views():
    assert len(DEFAULT_TARGETS) == len(VIEW_TITLES) + 1 == 17
    standard = DEFAULT_TARGETS[:-1]
    assert [t.name for t in standard] == list(VIEW_TITLES.keys())
    assert all(
        t.view == t.name and t.path == f"/workbench?view={t.view}" and t.expected_title == VIEW_TITLES[t.view]
        for t in standard
    )
    assert DEFAULT_TARGETS[-1] == SmokeTarget(
        name=TRIAL_STANDALONE_PATH,
        view="trial",
        path=TRIAL_STANDALONE_PATH,
        expected_title=VIEW_TITLES["trial"],
    )

    assert resolve_targets(None) == DEFAULT_TARGETS
    subset = resolve_targets("dashboard, /workbench/trial, dashboard, reports")
    assert [t.name for t in subset] == ["dashboard", "/workbench/trial", "reports"]
    with pytest.raises(ValueError, match="不能为空"):
        resolve_targets(" , ")
    with pytest.raises(ValueError, match="未知入口"):
        resolve_targets("dashboard,nonexistent_view")


def test_page_event_tracker_frame_inflight_cancel_and_external_boundaries():
    tracker = PageEventTracker(frame_id="F1", loader_id="L1", started_at=0.0)
    tracker.consume({"method": "Page.frameNavigated", "params": {"frame": {"id": "F2", "loaderId": "L2"}}}, now=0.1)
    assert tracker.navigated is False
    tracker.consume({"method": "Page.frameNavigated", "params": {"frame": {"id": "F1", "loaderId": "L1"}}}, now=0.2)
    assert tracker.navigated is True

    # data:/blob: 与本地 WS 不进在途集；外网 WS 记入 external_urls
    for req_id, url in (("d1", "data:image/png;base64,AA"), ("b1", "blob:http://127.0.0.1/x")):
        tracker.consume(
            {"method": "Network.requestWillBeSent", "params": {"requestId": req_id, "request": {"url": url}}},
            now=0.3,
        )
    tracker.consume({"method": "Network.webSocketCreated", "params": {"url": "ws://127.0.0.1:51234/live"}}, now=0.3)
    tracker.consume({"method": "Network.webSocketCreated", "params": {"url": "wss://cdn.example.com/ws"}}, now=0.3)
    assert tracker.in_flight == {}
    assert tracker.external_urls == ["wss://cdn.example.com/ws"]

    # 重定向沿用同 requestId 不重复计数；取消清在途不报错，真失败清在途并报错
    for path in ("/a", "/b"):
        tracker.consume(
            {
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "r1", "request": {"url": _BASE_URL + path}},
            },
            now=0.4,
        )
    assert list(tracker.in_flight) == ["r1"]
    tracker.consume(
        {
            "method": "Network.loadingFailed",
            "params": {"requestId": "r1", "canceled": True, "errorText": "net::ERR_ABORTED"},
        },
        now=0.5,
    )
    assert tracker.in_flight == {} and tracker.failed_requests == []

    tracker.consume(
        {"method": "Network.requestWillBeSent", "params": {"requestId": "r2", "request": {"url": _BASE_URL + "/c"}}},
        now=0.6,
    )
    tracker.consume(
        {
            "method": "Network.loadingFailed",
            "params": {"requestId": "r2", "canceled": False, "errorText": "net::ERR_CONNECTION_REFUSED"},
        },
        now=0.7,
    )
    assert tracker.in_flight == {}
    assert tracker.failed_requests == [f"net::ERR_CONNECTION_REFUSED {_BASE_URL}/c"]


def test_check_target_quiet_window_slow_500_nav_fail_and_timeout_budget(monkeypatch: pytest.MonkeyPatch):
    target = _TARGET_MAP["process"]
    slow_url = _BASE_URL + "/api/workbench/v1/resources/summary"
    # 25ms 页面 ready -> 75ms 新请求打断静默 -> 225ms 500 -> 275ms finished -> 静默 110ms，首次 DOM 采样须落在 [385, 600)ms
    client = FakeCdpClient(
        nav_result={"frameId": "F1", "loaderId": "L1"},
        scheduled_events=[
            (0.025, {"method": "Page.frameNavigated", "params": {"frame": {"id": "F1", "loaderId": "L1"}}}),
            (
                0.075,
                {
                    "method": "Network.requestWillBeSent",
                    "params": {"requestId": "slow1", "request": {"url": slow_url, "method": "GET"}},
                },
            ),
            (
                0.225,
                {
                    "method": "Network.responseReceived",
                    "params": {"requestId": "slow1", "response": {"url": slow_url, "status": 500}},
                },
            ),
            (0.275, {"method": "Network.loadingFinished", "params": {"requestId": "slow1"}}),
        ],
        dom_snapshot=_clean_dom(target),
        response_bodies={"slow1": {"error": {"code": "internal_error"}}},
    )
    monkeypatch.setattr(smoke_mod.time, "monotonic", client.clock)

    ok, report = _check_target(
        client, _BASE_URL, target, stage=STAGE_POPULATED, settle_seconds=0.110, page_timeout=0.600
    )
    assert ok is False
    assert report["timed_out"] is False
    assert report["in_flight_remaining"] == []
    assert client.snapshot_calls == 1
    assert 0.385 <= client.snapshot_times[0] < 0.600
    assert report["http_errors"] == [{"method": "GET", "status": 500, "url": slow_url, "error_code": "internal_error"}]
    assert any("http_errors" in item for item in report["failures"])

    # 导航即失败时 dom=None，不触发 eval_js 且明确报 navigation_error 与 dom_snapshot_missing
    nav_fail_client = FakeCdpClient(
        nav_result={"errorText": "net::ERR_CONNECTION_REFUSED"}, scheduled_events=[], dom_snapshot=_clean_dom(target)
    )
    monkeypatch.setattr(smoke_mod.time, "monotonic", nav_fail_client.clock)
    ok_nav, report_nav = _check_target(
        nav_fail_client, _BASE_URL, target, stage=STAGE_EMPTY, settle_seconds=0.110, page_timeout=0.600
    )
    assert ok_nav is False and nav_fail_client.probe_calls == 0 and nav_fail_client.snapshot_calls == 0
    assert any("navigation_error" in item for item in report_nav["failures"])
    assert "dom_snapshot_missing" in report_nav["failures"]

    # 页面超时后停止追加无预算 DOM/响应体诊断，且 _run_stage 立即中止后续页面
    hanging_client = FakeCdpClient(
        nav_result={"frameId": "F1", "loaderId": "L1"},
        scheduled_events=[
            (0.025, {"method": "Page.frameNavigated", "params": {"frame": {"id": "F1", "loaderId": "L1"}}}),
            (
                0.025,
                {
                    "method": "Network.requestWillBeSent",
                    "params": {"requestId": "hang1", "request": {"url": slow_url, "method": "GET"}},
                },
            ),
            (
                0.050,
                {
                    "method": "Network.responseReceived",
                    "params": {"requestId": "hang1", "response": {"url": slow_url, "status": 500}},
                },
            ),
        ],
        dom_snapshot=_clean_dom(target),
        response_bodies={"hang1": {"error": {"code": "internal_error"}}},
    )
    monkeypatch.setattr(smoke_mod.time, "monotonic", hanging_client.clock)
    stage_ok, aborted = _run_stage(
        hanging_client,
        _BASE_URL,
        (_TARGET_MAP["process"], _TARGET_MAP["dashboard"]),
        stage=STAGE_EMPTY,
        settle_seconds=0.110,
        page_timeout=0.100,
    )
    assert stage_ok is False and aborted is True
    assert hanging_client.navigate_calls == 1
    assert hanging_client.snapshot_calls == 0
    assert hanging_client.body_calls == 0


def test_empty_stage_exact_whitelists_and_drifts():
    # 正例 1/2：reports 与 review 空库 409 plan_unavailable 精确白名单
    for view in ("reports", "review"):
        target = _TARGET_MAP[view]
        tracker = PageEventTracker(started_at=0.0)
        _http_exchange(
            tracker,
            req_id="a1",
            path="/api/workbench/v1/analytics?source=production",
            status=409,
            error_code="plan_unavailable",
        )
        dom = _clean_dom(
            target,
            wbErrors=[{"text": "当前没有正式计划，不能生成现场分析。", "codes": ["plan_unavailable", "409"]}],
            busyNodes=["nav.wb-pager"],
        )
        ok, report = evaluate_page_result(stage=STAGE_EMPTY, target=target, dom=dom, tracker=tracker)
        assert ok is True, report["failures"]

    # 正例 3：fieldgantt 空库无正式计划精确白名单
    fg_target = _TARGET_MAP["fieldgantt"]
    fg_tracker = PageEventTracker(started_at=0.0)
    _http_exchange(fg_tracker, req_id="p1", path="/api/workbench/v1/plans?collection=history&size=1", status=200)
    fg_dom = _clean_dom(
        fg_target,
        wbErrors=[{"text": "没有可读取的当前正式计划，请先选择计划。", "codes": []}],
        dataHits={"choosePlanButtons": 1},
    )
    ok_fg, report_fg = evaluate_page_result(
        stage=STAGE_EMPTY, target=fg_target, dom=fg_dom, tracker=fg_tracker, plans_list_empty=True
    )
    assert ok_fg is True, report_fg["failures"]

    # 反例：analytics 错误码漂移或缺失、额外 busy 节点、有计划态仍返 409
    for bad_error_code in ("other_conflict", ""):
        bad_code = PageEventTracker(started_at=0.0)
        _http_exchange(bad_code, req_id="a1", path="/api/workbench/v1/analytics", status=409, error_code=bad_error_code)
        _assert_rejected(
            STAGE_EMPTY,
            "reports",
            "unexpected_analytics_error_code",
            dom_patch={"wbErrors": [{"text": "冲突", "codes": ["plan_unavailable"]}], "busyNodes": ["nav.wb-pager"]},
            tracker=bad_code,
        )

    analytics_409 = PageEventTracker(started_at=0.0)
    _http_exchange(
        analytics_409, req_id="a1", path="/api/workbench/v1/analytics", status=409, error_code="plan_unavailable"
    )
    _assert_rejected(
        STAGE_EMPTY,
        "review",
        "expected_single_pager_busy",
        dom_patch={
            "wbErrors": [{"text": "无正式计划", "codes": ["plan_unavailable"]}],
            "busyNodes": ["nav.wb-pager", "div.wb-skeleton"],
        },
        tracker=analytics_409,
    )
    _assert_rejected(
        STAGE_POPULATED,
        "reports",
        "http_errors",
        dom_patch={"wbErrors": [{"text": "无正式计划", "codes": ["plan_unavailable"]}], "busyNodes": ["nav.wb-pager"]},
        tracker=analytics_409,
    )

    # 反例：fieldgantt 错文案、缺失 /plans 200、plans 非空、空库多发 actual-gantt 请求
    _assert_rejected(
        STAGE_EMPTY,
        "fieldgantt",
        "expected_missing_plan_wb_error",
        dom_patch={"wbErrors": [{"text": "服务器内部异常", "codes": []}], "dataHits": {"choosePlanButtons": 1}},
        tracker=fg_tracker,
        plans_empty=True,
    )
    _assert_rejected(
        STAGE_EMPTY,
        "fieldgantt",
        "missing_plans_200_request",
        dom_patch={"wbErrors": fg_dom["wbErrors"], "dataHits": {"choosePlanButtons": 1}},
        tracker=PageEventTracker(started_at=0.0),
        plans_empty=None,
    )
    _assert_rejected(
        STAGE_EMPTY,
        "fieldgantt",
        "plans_list_not_empty",
        dom_patch={"wbErrors": fg_dom["wbErrors"], "dataHits": {"choosePlanButtons": 1}},
        tracker=fg_tracker,
        plans_empty=False,
    )
    extra_req = PageEventTracker(started_at=0.0)
    _http_exchange(extra_req, req_id="p1", path="/api/workbench/v1/plans", status=200)
    _http_exchange(extra_req, req_id="ag1", path="/api/workbench/v1/actual-gantt", method="POST", status=200)
    _assert_rejected(
        STAGE_EMPTY,
        "fieldgantt",
        "unexpected_actual_gantt_request_on_empty_db",
        dom_patch={"wbErrors": fg_dom["wbErrors"], "dataHits": {"choosePlanButtons": 1}},
        tracker=extra_req,
        plans_empty=True,
    )


@pytest.mark.parametrize(
    ("stage", "target_name", "dom_patch", "expect_fragment"),
    [
        (STAGE_EMPTY, "batches", {"renderFailures": 1}, "render_failures"),
        (STAGE_EMPTY, "system", {"unknownViewFallback": True}, "unknown_view_fallback"),
        (STAGE_EMPTY, "run", {"bootState": "failed"}, "boot_state"),
        (STAGE_EMPTY, "dashboard", {"wbErrors": [{"text": "读取失败", "codes": []}]}, "wb_errors"),
        (STAGE_EMPTY, "dashboard", {"serverErrorMessages": ["保存失败"]}, "server_error_messages"),
        (STAGE_POPULATED, "analysis", {}, "plan-projection-table"),
        (STAGE_POPULATED, "gantt", {}, "data-plan-bar"),
        (STAGE_POPULATED, "gantt", {"dataHits": {"planBars": 2, "planGraphState": 1}}, "data-plan-graph-state"),
        (STAGE_POPULATED, "field", {}, "data-field-task"),
        (STAGE_POPULATED, "fieldgantt", {}, "data-actual-scroll"),
        (STAGE_POPULATED, "reports", {}, "report-primary-table"),
        (STAGE_POPULATED, "outsourcing", {}, "data-outsourcing-ref"),
        (STAGE_POPULATED, "/workbench/trial", {}, "data-trial-ref"),
    ],
)
def test_evaluator_rejects_dom_failures_and_populated_gaps(
    stage: str, target_name: str, dom_patch: Dict[str, Any], expect_fragment: str
):
    _assert_rejected(stage, target_name, expect_fragment, dom_patch=dom_patch)


def test_evaluator_rejects_404_and_timeout():
    err_404 = PageEventTracker(started_at=0.0)
    _http_exchange(err_404, req_id="r1", path="/api/workbench/v1/dashboard", status=404)
    _assert_rejected(STAGE_EMPTY, "dashboard", "http_errors", tracker=err_404)

    hanging = PageEventTracker(started_at=0.0)
    hanging.consume(
        {
            "method": "Network.requestWillBeSent",
            "params": {"requestId": "hang1", "request": {"url": _BASE_URL + "/api/slow"}},
        },
        now=0.1,
    )
    report_t = _assert_rejected(STAGE_EMPTY, "dashboard", "timeout", tracker=hanging, timed_out=True)
    assert report_t["in_flight_remaining"] == [_BASE_URL + "/api/slow"]


def test_signal_handlers_and_env_restore_on_compile_interrupt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    orig_sigint = signal.getsignal(signal.SIGINT)
    orig_sigterm = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
    seen: List[int] = []
    with pytest.raises(_SmokeInterrupted):
        with _install_signal_handlers(seen.append):
            assert signal.getsignal(signal.SIGINT) is not orig_sigint
            raise _SmokeInterrupted("interrupted")
    assert signal.getsignal(signal.SIGINT) is orig_sigint
    if hasattr(signal, "SIGTERM"):
        assert signal.getsignal(signal.SIGTERM) is orig_sigterm

    monkeypatch.delenv("APS_ENV", raising=False)

    def _interrupt_compile(_work_dir: Path, *, deadline: Optional[float] = None) -> Optional[str]:
        assert os.environ.get("APS_ENV") == "production"
        raise KeyboardInterrupt("compile interrupted")

    monkeypatch.setattr(smoke_mod, "_ensure_solver_bin", _interrupt_compile)
    with pytest.raises(KeyboardInterrupt):
        with _running_flask_and_solver(tmp_path):
            raise AssertionError("should not yield")
    assert "APS_ENV" not in os.environ


@pytest.mark.skipif(os.name == "nt", reason="POSIX 进程组回收验证")
def test_posix_process_group_reclaims_detached_grandchild_after_leader_exit(monkeypatch: pytest.MonkeyPatch):
    grand_code = (
        "import os, signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print(os.getpid(), flush=True); "
        "time.sleep(30)"
    )
    child_code = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {grand_code!r}])"
    proc = subprocess.Popen(
        [sys.executable, "-c", child_code],
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    signals_sent: List[int] = []
    real_killpg = os.killpg

    def _record_killpg(pgid: int, sig: int) -> None:
        if pgid == proc.pid and sig != 0:
            signals_sent.append(sig)
        real_killpg(pgid, sig)

    try:
        assert proc.stdout is not None
        # 孙进程完成 SIGTERM -> SIG_IGN 安装后再向 stdout 报就绪，避免组长先退出时孙进程尚未装好处理器导致假绿
        grand_pid_line = proc.stdout.readline().strip()
        assert grand_pid_line.isdigit()
        assert int(grand_pid_line) != proc.pid
        assert proc.wait(timeout=5.0) == 0
        assert _pgid_has_members(proc.pid) is True
        monkeypatch.setattr(os, "killpg", _record_killpg)
        _terminate_posix_process_group(proc, grace_seconds=0.1)
        assert signals_sent == [signal.SIGTERM, signal.SIGKILL]
        assert _pgid_has_members(proc.pid) is False
    finally:
        monkeypatch.undo()
        _terminate_posix_process_group(proc, grace_seconds=0.05)
        if proc.stdout is not None:
            proc.stdout.close()
