package main

import (
	"io"
	"os"
	"os/exec"
	"slices"
	"testing"
	"time"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/preflight"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/search"
	"aps/solver_go/internal/wire"
)

// 进程测试真实拉起 aps-solver 子进程，扮演 Python 宿主收发二进制帧，核对退出码契约、零死锁与结果往返。

const (
	childEnv        = "APS_SOLVER_PROCESS_TEST_CHILD"
	processDeadline = 30 * time.Second
	hourUs          = int64(3_600_000_000)
	minuteUs        = int64(60_000_000)
	dayBase         = int64(1_788_912_000_000_000) // 2026-09-09 00:00 本地时间的微秒
)

// TestMain 让测试二进制兼当被测子进程：带上 childEnv 时直接执行 main()。main 正常返回时与真实进程一样以 0 退出，
// 不再往下跑测试。
func TestMain(m *testing.M) {
	if os.Getenv(childEnv) == "1" {
		main()
		os.Exit(0)
	}
	os.Exit(m.Run())
}

func hm(h, m int64) int64 { return dayBase + h*hourUs + m*minuteUs }

type solver struct {
	t      *testing.T
	cmd    *exec.Cmd
	stdin  io.WriteCloser
	stdout io.ReadCloser
	timer  *time.Timer
	waited bool
}

// startSolver 拉起子进程；超过 processDeadline 仍未结束就强杀，退出码变成 -1，测试随之失败而不是挂死。
func startSolver(t *testing.T) *solver {
	t.Helper()
	cmd := exec.Command(os.Args[0])
	cmd.Env = append(os.Environ(), childEnv+"=1")
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatalf("建 stdin 管道: %v", err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatalf("建 stdout 管道: %v", err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatalf("拉起子进程: %v", err)
	}
	s := &solver{t: t, cmd: cmd, stdin: stdin, stdout: stdout}
	s.timer = time.AfterFunc(processDeadline, func() { cmd.Process.Kill() })
	t.Cleanup(func() {
		s.timer.Stop()
		if !s.waited {
			cmd.Process.Kill()
			io.Copy(io.Discard, stdout)
			cmd.Wait()
		}
	})
	return s
}

func (s *solver) write(chunks ...[]byte) {
	s.t.Helper()
	for _, c := range chunks {
		if _, err := s.stdin.Write(c); err != nil {
			s.t.Fatalf("写 stdin: %v", err)
		}
	}
}

// writeUntilExit 用于子进程会中途退出的场景：子进程先退出导致写失败不算测试失败，退出码另行核对。
func (s *solver) writeUntilExit(chunks ...[]byte) {
	for _, c := range chunks {
		if _, err := s.stdin.Write(c); err != nil {
			return
		}
	}
}

func (s *solver) send(command wire.CommandID, seq uint32, body []byte) {
	s.t.Helper()
	s.write(mirrorEncodeRequestHeader(command, seq, uint32(len(body))), body)
}

func (s *solver) project(seq uint32, req wire.ProjectRequest) {
	s.t.Helper()
	s.send(wire.CommandProject, seq, mirrorEncodeProjectRequest(req))
}

func (s *solver) evaluate(seq uint32, req wire.EvalRequest) {
	s.t.Helper()
	s.send(wire.CommandEvaluate, seq, mirrorEncodeEvalRequest(req))
}

func (s *solver) solve(seq uint32, req wire.SolveRequest) {
	s.t.Helper()
	s.send(wire.CommandSolve, seq, mirrorEncodeSolveRequest(req))
}

func (s *solver) preflight(seq uint32, req wire.PreflightRequest) {
	s.t.Helper()
	s.send(wire.CommandPreflight, seq, mirrorEncodePreflightRequest(req))
}

// response 读一帧响应，核对帧类型、回显的命令号与序号，以及 8 字节耗时观测体；返回确定性结果体。
func (s *solver) response(command wire.CommandID, kind wire.FrameKind, seq uint32) []byte {
	s.t.Helper()
	head := make([]byte, wire.ResponseHeaderSize)
	if _, err := io.ReadFull(s.stdout, head); err != nil {
		s.t.Fatalf("读响应帧头: %v", err)
	}
	h, ok := mirrorParseResponseHeader(head)
	if !ok {
		s.t.Fatalf("响应帧头的协议指纹或保留位不对")
	}
	if h.Kind != kind || h.Command != command || h.Seq != seq || h.ObsLen != 8 {
		s.t.Fatalf("响应帧头 kind=%d command=%d seq=%d obs=%d，期望 kind=%d command=%d seq=%d obs=8",
			int(h.Kind), int(h.Command), h.Seq, h.ObsLen, int(kind), int(command), seq)
	}
	det := make([]byte, h.DetLen)
	obs := make([]byte, h.ObsLen)
	if _, err := io.ReadFull(s.stdout, det); err != nil {
		s.t.Fatalf("读结果体: %v", err)
	}
	if _, err := io.ReadFull(s.stdout, obs); err != nil {
		s.t.Fatalf("读观测体: %v", err)
	}
	if o, ok := mirrorDecodeCommandObservation(obs); !ok || o.ElapsedUs < 0 {
		s.t.Fatalf("观测体不是非负的微秒耗时")
	}
	return det
}

func (s *solver) rejection(command wire.CommandID, seq uint32, code wire.RejectCode, subject uint32) {
	s.t.Helper()
	r, ok := mirrorDecodeAdmissionRejection(s.response(command, wire.FrameAdmissionRejected, seq))
	if !ok || r.Code != code || r.SubjectIdx != subject {
		s.t.Fatalf("拒绝帧 ok=%t code=%d subject=%d，期望 code=%d subject=%d", ok, int(r.Code), r.SubjectIdx, int(code), subject)
	}
}

func (s *solver) result(seq uint32) wire.ProjectResponse {
	s.t.Helper()
	resp, ok := mirrorDecodeProjectResponse(s.response(wire.CommandProject, wire.FrameOK, seq))
	if !ok {
		s.t.Fatalf("结果体解不开")
	}
	return resp
}

func (s *solver) evalResult(seq uint32) wire.EvalResponse {
	s.t.Helper()
	resp, ok := mirrorDecodeEvalResponse(s.response(wire.CommandEvaluate, wire.FrameOK, seq))
	if !ok {
		s.t.Fatalf("评估结果体解不开")
	}
	return resp
}

func (s *solver) preflightResult(seq uint32) wire.PreflightResponse {
	s.t.Helper()
	resp, ok := mirrorDecodePreflightResponse(s.response(wire.CommandPreflight, wire.FrameOK, seq))
	if !ok {
		s.t.Fatalf("预检结果体解不开")
	}
	return resp
}

// sameProjectResponse 报告两份投影响应的 1 个标量与 39 张子表逐行相同。
func sameProjectResponse(a, b wire.ProjectResponse) bool {
	return a.LimitExceeded == b.LimitExceeded &&
		slices.Equal(a.MachineImpacts, b.MachineImpacts) && slices.Equal(a.TaskOverlaps, b.TaskOverlaps) &&
		slices.Equal(a.TaskHits, b.TaskHits) && slices.Equal(a.GanttCriticalTasks, b.GanttCriticalTasks) &&
		slices.Equal(a.GanttCriticalEdges, b.GanttCriticalEdges) &&
		slices.Equal(a.CalDayPolicies, b.CalDayPolicies) && slices.Equal(a.CalDayPolicyWindows, b.CalDayPolicyWindows) &&
		slices.Equal(a.CalDayOwned, b.CalDayOwned) && slices.Equal(a.CalDayNaturalDays, b.CalDayNaturalDays) &&
		slices.Equal(a.CalDayPieces, b.CalDayPieces) && slices.Equal(a.CalDayDowntimes, b.CalDayDowntimes) &&
		slices.Equal(a.RcIssueCounts, b.RcIssueCounts) &&
		slices.Equal(a.OccSubjectFacts, b.OccSubjectFacts) && slices.Equal(a.OccQueryFacts, b.OccQueryFacts) &&
		slices.Equal(a.OccBuckets, b.OccBuckets) && slices.Equal(a.OccCells, b.OccCells) &&
		slices.Equal(a.OccDayCells, b.OccDayCells) && slices.Equal(a.OccDetails, b.OccDetails) &&
		slices.Equal(a.OccSpans, b.OccSpans) && slices.Equal(a.OccSpanOps, b.OccSpanOps) &&
		slices.Equal(a.OccSpanRowRanks, b.OccSpanRowRanks) && slices.Equal(a.OccSegments, b.OccSegments) &&
		slices.Equal(a.OccConflictSegments, b.OccConflictSegments) &&
		slices.Equal(a.OccConflictSegmentOps, b.OccConflictSegmentOps) &&
		slices.Equal(a.ChgScanResults, b.ChgScanResults) && slices.Equal(a.ChgCovered, b.ChgCovered) &&
		slices.Equal(a.ChgEvents, b.ChgEvents) && slices.Equal(a.ChgGaps, b.ChgGaps) &&
		slices.Equal(a.ChgConflicts, b.ChgConflicts) && slices.Equal(a.ChgConsulted, b.ChgConsulted) &&
		slices.Equal(a.DlvVerdicts, b.DlvVerdicts) && slices.Equal(a.DlvSummaries, b.DlvSummaries) &&
		slices.Equal(a.DlvPairDeltas, b.DlvPairDeltas) && slices.Equal(a.DlvOverdueItems, b.DlvOverdueItems) &&
		slices.Equal(a.DelayResults, b.DelayResults) && slices.Equal(a.DelayBuckets, b.DelayBuckets) &&
		slices.Equal(a.DelayProofs, b.DelayProofs) && slices.Equal(a.DelayFocuses, b.DelayFocuses) &&
		slices.Equal(a.DelayFocusMembers, b.DelayFocusMembers)
}

// sameEvalResponse 报告两份评估响应的 5 个标量与 8 张子表逐行相同。
func sameEvalResponse(a, b wire.EvalResponse) bool {
	return a.OccLimitExceeded == b.OccLimitExceeded && a.AdoptOverlap == b.AdoptOverlap &&
		a.CascadeBlocked == b.CascadeBlocked && a.CascadeBlockKind == b.CascadeBlockKind &&
		a.CascadeBlockIdx == b.CascadeBlockIdx &&
		slices.Equal(a.QualViolations, b.QualViolations) && slices.Equal(a.DurVerdicts, b.DurVerdicts) &&
		slices.Equal(a.DowntimeHits, b.DowntimeHits) && slices.Equal(a.BoundViolations, b.BoundViolations) &&
		slices.Equal(a.PredIssues, b.PredIssues) && slices.Equal(a.OccIssues, b.OccIssues) &&
		slices.Equal(a.AdjustResults, b.AdjustResults) && slices.Equal(a.CascadeApplied, b.CascadeApplied)
}

// samePreflightResponse 报告两份预检响应的 19 个标量与 10 张子表逐行相同。
func samePreflightResponse(a, b wire.PreflightResponse) bool {
	return a.CapSufficient == b.CapSufficient && a.CapDemandUs == b.CapDemandUs &&
		a.CapSupplyHi == b.CapSupplyHi && a.CapSupplyLo == b.CapSupplyLo && a.CapMaxExtUs == b.CapMaxExtUs &&
		a.CapHasLatestReady == b.CapHasLatestReady && a.CapLatestReadyDay == b.CapLatestReadyDay &&
		a.CapHasBottleneck == b.CapHasBottleneck && a.CapBottleneckWorkType == b.CapBottleneckWorkType &&
		a.CapHasRecommended == b.CapHasRecommended && a.CapRecommendedDay == b.CapRecommendedDay &&
		a.CapHasSerialMinEnd == b.CapHasSerialMinEnd && a.CapSerialMinEndDay == b.CapSerialMinEndDay &&
		a.CapFixedConflict == b.CapFixedConflict && a.CapUnprovable == b.CapUnprovable &&
		a.CapCapacityShort == b.CapCapacityShort && a.CapExtShort == b.CapExtShort &&
		a.CapReadyShort == b.CapReadyShort && a.CapSerialShort == b.CapSerialShort &&
		slices.Equal(a.RowStates, b.RowStates) && slices.Equal(a.AdmitIssues, b.AdmitIssues) &&
		slices.Equal(a.SeedIssues, b.SeedIssues) && slices.Equal(a.TailDowntimes, b.TailDowntimes) &&
		slices.Equal(a.ScanConflicts, b.ScanConflicts) && slices.Equal(a.MandatorySkips, b.MandatorySkips) &&
		slices.Equal(a.OrderViolations, b.OrderViolations) && slices.Equal(a.WindowBlocks, b.WindowBlocks) &&
		slices.Equal(a.PausedWarnings, b.PausedWarnings) && slices.Equal(a.HardReasons, b.HardReasons)
}

// expectExit 读完 stdout 剩下的字节后等子进程退出，核对退出码，并要求 stdout 再没有多余字节。
func (s *solver) expectExit(code int) {
	s.t.Helper()
	rest, _ := io.ReadAll(s.stdout)
	s.cmd.Wait()
	s.waited = true
	s.timer.Stop()
	if got := s.cmd.ProcessState.ExitCode(); got != code || len(rest) != 0 {
		s.t.Fatalf("退出码 %d（-1 表示超时被强杀），stdout 余下 %d 字节；期望退出码 %d、0 字节", got, len(rest), code)
	}
}

func shutdownFrame(seq uint32) []byte { return mirrorEncodeRequestHeader(wire.CommandShutdown, seq, 0) }

// summaryRequest 是报表口径样例：机台 0 两条首尾相接停机，机台 1 两条重叠停机，机台 2 一条停机无任务。
func summaryRequest() wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeMachineWindowSummary, MachineCount: 3,
		WindowStartUs: hm(7, 0), WindowEndExclUs: hm(12, 0),
		Downtimes: []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(8, 0), EndUs: hm(9, 0), RowID: 1},
			{MachineIdx: 0, StartUs: hm(9, 0), EndUs: hm(10, 0), RowID: 2},
			{MachineIdx: 1, StartUs: hm(8, 0), EndUs: hm(10, 0), RowID: 3},
			{MachineIdx: 1, StartUs: hm(9, 0), EndUs: hm(11, 0), RowID: 4},
			{MachineIdx: 2, StartUs: hm(8, 0), EndUs: hm(9, 0), RowID: 5},
		},
		Tasks: []wire.TaskInputRow{
			{HasMachine: true, MachineIdx: 0, StartUs: hm(7, 0), EndUs: hm(8, 0)},
			{HasMachine: true, MachineIdx: 0, StartUs: hm(8, 0), EndUs: hm(10, 0)},
			{HasMachine: true, MachineIdx: 0, StartUs: hm(8, 30), EndUs: hm(9, 30)},
			{HasMachine: true, MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(11, 0)},
			{HasMachine: true, MachineIdx: 1, StartUs: hm(8, 30), EndUs: hm(9, 30)},
		},
	}
}

// scanRequest 是值班台设计样例：两条首尾相接停机，一条任务跨两条，外加一条无机台任务。
func scanRequest() wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeTaskIntersectionScan,
		MaxIntersections: 5000, MachineCount: 1,
		Downtimes: []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(8, 0), EndUs: hm(9, 0), RowID: 12},
			{MachineIdx: 0, StartUs: hm(9, 0), EndUs: hm(10, 0), RowID: 11},
		},
		Tasks: []wire.TaskInputRow{
			{HasMachine: true, MachineIdx: 0, StartUs: hm(8, 30), EndUs: hm(9, 30)},
			{StartUs: hm(8, 0), EndUs: hm(10, 0)},
		},
	}
}

// pipelineRequest 是一台机 20,000 条互不重叠的停机、20,000 条任务的扫描请求（约 1 MB）：偶数号任务与同号停机相交，
// 奇数号任务落在两条停机之间的空档里，命中 10,000 条。
func pipelineRequest() wire.ProjectRequest {
	const n = 20_000
	req := wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeTaskIntersectionScan,
		MaxIntersections: 50_000, MachineCount: 1,
		Downtimes: make([]wire.DowntimeInputRow, n), Tasks: make([]wire.TaskInputRow, n),
	}
	for i := range n {
		at := dayBase + int64(i)*10
		req.Downtimes[i] = wire.DowntimeInputRow{StartUs: at, EndUs: at + 5, RowID: int64(i)}
		req.Tasks[i] = wire.TaskInputRow{HasMachine: true, StartUs: at + 3, EndUs: at + 7}
		if i%2 == 1 {
			req.Tasks[i].StartUs, req.Tasks[i].EndUs = at+6, at+9
		}
	}
	return req
}

func TestShutdownAtFrameBoundaryExitsZero(t *testing.T) {
	t.Parallel()
	idle := startSolver(t)
	idle.write(shutdownFrame(0))
	idle.expectExit(0)

	served := startSolver(t)
	served.project(1, summaryRequest())
	served.result(1)
	served.write(shutdownFrame(1))
	served.expectExit(0)

	// 请求、停机命令连发后立刻关 stdin：在途响应完整写回后才以 0 退出，不会因关管道变成 70。
	pipelined := startSolver(t)
	pipelined.project(1, pipelineRequest())
	pipelined.write(shutdownFrame(1))
	pipelined.stdin.Close()
	if got := pipelined.result(1); got.LimitExceeded || len(got.TaskOverlaps) != 20_000 || len(got.TaskHits) != 10_000 {
		t.Fatalf("停机前的在途请求结果不对: limit=%t overlaps=%d hits=%d，期望不超限、任务 20000 条、命中 10000 条",
			got.LimitExceeded, len(got.TaskOverlaps), len(got.TaskHits))
	}
	pipelined.expectExit(0)
}

func TestStdinClosedWithoutShutdownExits70(t *testing.T) {
	t.Parallel()
	idle := startSolver(t)
	idle.stdin.Close()
	idle.expectExit(70)

	between := startSolver(t)
	between.project(1, summaryRequest())
	between.result(1)
	between.stdin.Close()
	between.expectExit(70)
}

func TestCorruptFramesExit71WithoutOutput(t *testing.T) {
	t.Parallel()
	edited := func(edit func([]byte)) []byte {
		h := mirrorEncodeRequestHeader(wire.CommandProject, 1, 0)
		edit(h)
		return h
	}
	type corruptCase struct {
		name   string
		frames [][]byte
	}
	// 帧头读满即可判定不合格：stdin 保持打开，子进程也必须当场以 71 退出，不能等到父进程断开。
	rejected := []corruptCase{
		{"协议指纹不符", [][]byte{edited(func(h []byte) { h[0] ^= 1 })}},
		{"标志位非 0", [][]byte{edited(func(h []byte) { h[9] = 1 })}},
		{"保留位非 0", [][]byte{edited(func(h []byte) { h[11] = 1 })}},
		{"未知命令号", [][]byte{edited(func(h []byte) { h[8] = 99 })}},
		{"停机命令带请求体", [][]byte{mirrorEncodeRequestHeader(wire.CommandShutdown, 0, 4), make([]byte, 4)}},
		{"请求体长度超过上限", [][]byte{mirrorEncodeRequestHeader(wire.CommandProject, 1, wire.MaxBodyBytes+1)}},
	}
	// 帧头或请求体读到一半 stdin 就结束：截断同样以 71 退出。
	truncated := []corruptCase{
		{"帧头只到一半", [][]byte{mirrorEncodeRequestHeader(wire.CommandProject, 1, 0)[:10]}},
		{"请求体读到一半断开", [][]byte{mirrorEncodeRequestHeader(wire.CommandProject, 1, 100), make([]byte, 50)}},
		{"请求体一个字节都没来就断开", [][]byte{mirrorEncodeRequestHeader(wire.CommandProject, 1, 100)}},
	}
	for _, c := range rejected {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			s := startSolver(t)
			s.writeUntilExit(c.frames...)
			s.expectExit(71)
		})
	}
	for _, c := range truncated {
		t.Run(c.name, func(t *testing.T) {
			t.Parallel()
			s := startSolver(t)
			s.write(c.frames...)
			s.stdin.Close()
			s.expectExit(71)
		})
	}
	t.Run("合法往返之后的坏帧", func(t *testing.T) {
		t.Parallel()
		s := startSolver(t)
		s.project(1, scanRequest())
		s.result(1)
		s.writeUntilExit(edited(func(h []byte) { h[0] ^= 1 }))
		s.expectExit(71)
	})
}

// TestLargeRejectedBodiesAreDrainedBeforeReply：约 2 MiB 的请求体被拒绝时，子进程先读完整个请求体再回拒绝帧；
// 父进程同步写完请求体不会卡住，拒绝之后同一进程照常服务下一帧。
func TestLargeRejectedBodiesAreDrainedBeforeReply(t *testing.T) {
	t.Parallel()
	s := startSolver(t)

	wrongMode := wire.ProjectRequest{
		OutputMask: wire.BitDowntimeOverlap, Mode: wire.ProjectModeGanttCriticalChain, MachineCount: 1,
		Downtimes: make([]wire.DowntimeInputRow, 75_000),
	}
	body := mirrorEncodeProjectRequest(wrongMode)
	if len(body) < 2<<20 {
		t.Fatalf("请求体只有 %d 字节", len(body))
	}
	s.send(wire.CommandProject, 1, body)
	s.rejection(wire.CommandProject, 1, wire.RejectInvalidMode, 0)

	malformed := make([]byte, 2<<20) // 两张表长度都是 0，后面还剩大量多余字节
	s.send(wire.CommandProject, 2, malformed)
	s.rejection(wire.CommandProject, 2, wire.RejectMalformedBody, 0)

	badRow := summaryRequest()
	badRow.Downtimes[1].EndUs = badRow.Downtimes[1].StartUs
	s.project(3, badRow)
	s.rejection(wire.CommandProject, 3, wire.RejectInvalidDowntimeRow, 1)

	s.project(4, scanRequest())
	if got := s.result(4); len(got.MachineImpacts) != 0 || len(got.TaskOverlaps) != 2 || len(got.TaskHits) != 2 {
		t.Fatalf("拒绝之后的合法请求结果不对: impacts=%d overlaps=%d hits=%d", len(got.MachineImpacts), len(got.TaskOverlaps), len(got.TaskHits))
	}
	s.write(shutdownFrame(4))
	s.expectExit(0)
}

func TestProjectRoundTrip(t *testing.T) {
	t.Parallel()
	s := startSolver(t)

	s.project(1, summaryRequest())
	summary := s.result(1)
	wantImpacts := []wire.MachineDowntimeImpactRow{
		{MachineIdx: 0, RawCount: 2, MergedWindowUs: 2 * hourUs, OverlapUs: 3 * hourUs, OverlapPairCount: 4},
		{MachineIdx: 1, RawCount: 2, MergedWindowUs: 3 * hourUs, OverlapUs: hourUs, OverlapPairCount: 1},
		{MachineIdx: 2, RawCount: 1, MergedWindowUs: hourUs, OverlapUs: 0, OverlapPairCount: 0},
	}
	if summary.LimitExceeded || !slices.Equal(summary.MachineImpacts, wantImpacts) ||
		len(summary.TaskOverlaps) != 0 || len(summary.TaskHits) != 0 {
		t.Fatalf("模式 0 结果不对: %d 行机台汇总", len(summary.MachineImpacts))
	}

	s.project(2, scanRequest())
	detailed := s.result(2)
	wantOverlaps := []wire.TaskDowntimeOverlapRow{{UnionOverlapUs: hourUs, HitOffset: 0, HitCount: 2}, {HitOffset: 2}}
	wantHits := []wire.TaskDowntimeHitRow{
		{DowntimeIdx: 1, OverlapStartUs: hm(9, 0), OverlapEndUs: hm(9, 30)},
		{DowntimeIdx: 0, OverlapStartUs: hm(8, 30), OverlapEndUs: hm(9, 0)},
	}
	if detailed.LimitExceeded || len(detailed.MachineImpacts) != 0 ||
		!slices.Equal(detailed.TaskOverlaps, wantOverlaps) || !slices.Equal(detailed.TaskHits, wantHits) {
		t.Fatalf("模式 1 明细结果不对: overlaps=%d hits=%d", len(detailed.TaskOverlaps), len(detailed.TaskHits))
	}

	limited := scanRequest()
	limited.MaxIntersections = 1
	s.project(3, limited)
	if got := s.result(3); !got.LimitExceeded || len(got.TaskOverlaps) != 0 || len(got.TaskHits) != 0 {
		t.Fatalf("超限短路结果不对: limit=%t overlaps=%d hits=%d", got.LimitExceeded, len(got.TaskOverlaps), len(got.TaskHits))
	}

	s.write(shutdownFrame(3))
	s.expectExit(0)
}

// ganttRequest 是甘特关键链样例：同工序多段重入 X -> A 第 0 段 -> B -> A 第 2 段。任务 X、A、B 的下标为 0、1、2，
// 身份名次按 A、B、X 排；设备 M1、M3、M2 编为 0、1、2，人员 O4、O1、O2、O3 编为 0～3。
func ganttRequest() wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitGanttGraph, Mode: wire.ProjectModeGanttCriticalChain, MachineCount: 3, OperatorCount: 4,
		CalOperators: []wire.CalOperatorRow{
			{State: wire.CalResourceActive, MaxMachines: 1},
			{State: wire.CalResourceActive, MaxMachines: 1},
			{State: wire.CalResourceActive, MaxMachines: 1},
			{State: wire.CalResourceActive, MaxMachines: 1},
		},
		GanttTasks: []wire.GanttTaskInputRow{
			{StartUs: hm(8, 0), EndUs: hm(9, 0), SortRank: 2, SegOffset: 0, SegCount: 1},
			{StartUs: hm(9, 0), EndUs: hm(12, 0), SortRank: 0, SegOffset: 1, SegCount: 3},
			{StartUs: hm(10, 0), EndUs: hm(11, 0), SortRank: 1, SegOffset: 4, SegCount: 1},
		},
		GanttSegments: []wire.GanttSegmentInputRow{
			{StartUs: hm(8, 0), EndUs: hm(9, 0), HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(9, 0), EndUs: hm(10, 0), HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 1},
			{StartUs: hm(10, 0), EndUs: hm(11, 0), HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 2},
			{StartUs: hm(11, 0), EndUs: hm(12, 0), HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 3},
			{StartUs: hm(10, 0), EndUs: hm(11, 0), HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 1},
		},
	}
}

// TestGanttCriticalChainRoundTrip：甘特关键链经真实子进程帧往返；前驱成环被拒绝后，同一进程照常服务下一帧甘特与停机请求。
func TestGanttCriticalChainRoundTrip(t *testing.T) {
	t.Parallel()
	s := startSolver(t)
	wantTasks := []wire.GanttCriticalTaskRow{{TaskIdx: 0}, {TaskIdx: 1}, {TaskIdx: 2}}
	wantEdges := []wire.GanttCriticalEdgeRow{
		{FromTaskIdx: 0, ToTaskIdx: 1, EdgeKind: wire.GanttEdgeMachine, HasToSegment: true, ToSegment: 0},
		{FromTaskIdx: 1, ToTaskIdx: 2, EdgeKind: wire.GanttEdgeOperator, HasFromSegment: true, FromSegment: 0},
		{FromTaskIdx: 2, ToTaskIdx: 1, EdgeKind: wire.GanttEdgeMachine, HasToSegment: true, ToSegment: 2},
	}
	requireChain := func(seq uint32) {
		t.Helper()
		got := s.result(seq)
		if got.LimitExceeded || len(got.MachineImpacts)+len(got.TaskOverlaps)+len(got.TaskHits) != 0 ||
			!slices.Equal(got.GanttCriticalTasks, wantTasks) || !slices.Equal(got.GanttCriticalEdges, wantEdges) {
			t.Fatalf("甘特关键链结果不对: 链上任务 %v，边 %v", got.GanttCriticalTasks, got.GanttCriticalEdges)
		}
	}
	s.project(1, ganttRequest())
	requireChain(1)

	cyclic := wire.ProjectRequest{
		OutputMask: wire.BitGanttGraph, Mode: wire.ProjectModeGanttCriticalChain,
		GanttTasks: []wire.GanttTaskInputRow{
			{StartUs: hm(8, 0), EndUs: hm(9, 0), SortRank: 1, PredOffset: 0, PredCount: 1},
			{StartUs: hm(9, 0), EndUs: hm(10, 0), SortRank: 0, PredOffset: 1, PredCount: 1},
		},
		GanttPredecessors: []wire.GanttPredecessorInputRow{{PredTaskIdx: 1}, {PredTaskIdx: 0}},
	}
	s.project(2, cyclic)
	s.rejection(wire.CommandProject, 2, wire.RejectCyclicGanttDependencies, 0)

	s.project(3, ganttRequest())
	requireChain(3)
	s.project(4, scanRequest())
	if got := s.result(4); len(got.TaskOverlaps) != 2 || len(got.TaskHits) != 2 || len(got.GanttCriticalTasks)+len(got.GanttCriticalEdges) != 0 {
		t.Fatalf("甘特请求之后的停机请求结果不对: overlaps=%d hits=%d 甘特表 %d/%d", len(got.TaskOverlaps), len(got.TaskHits), len(got.GanttCriticalTasks), len(got.GanttCriticalEdges))
	}
	s.write(shutdownFrame(4))
	s.expectExit(0)
}

// combinedRequest 是置满六个组合位的一帧：日历视界 09-08 至 09-11，默认时段 08:00-17:00，机台 0 停机 10:00-11:00；
// 窗口 0 为 09-09 全天，行约束按末端含点核对。安排 0、2 在机台 0 上 08:00-10:00 与 09:00-10:30 重叠，安排 1 在机台 1 上 09:00-12:00；
// 安排 3 在机台 0 上 08:30-10:00 占用且衔接 10:00-11:00 停机，致超期诊断目标安排 4（11:00-12:00，工时 1h）超期 1h 且 08:00-08:30 容不下；
// 换型来源里机台 0 的第 2、3 条重叠、第 4 条缺型号。样例让每张输出表都至少有一行，于是新输入表都经子进程解码、新输出表都经子进程编码。
func combinedRequest() wire.ProjectRequest {
	const day = int32(20705) // 2026-09-09
	return wire.ProjectRequest{
		OutputMask: wire.BitCalendarDays | wire.BitRowConstraints | wire.BitPlanOccupancy |
			wire.BitChangeovers | wire.BitDeliveryVerdict | wire.BitDelayDiagnosis,
		MachineCount: 2, OperatorCount: 2,
		CalFirstDay: day - 1, CalLastDay: day + 2,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}},
		CalPersonalDays: []wire.CalPersonalDayRow{
			{OperatorIdx: 1, Day: day, AllowNormal: true, AllowUrgent: true, EffBp: 12000, PeriodSet: 0},
		},
		CalMachines:  []wire.CalMachineRow{{State: wire.CalResourceActive}, {State: wire.CalResourceInactive}},
		CalOperators: []wire.CalOperatorRow{{State: wire.CalResourceActive, MaxMachines: 1}, {State: wire.CalResourceActive, MaxMachines: 1}},
		Downtimes:    []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(11, 0)}},
		Windows:      []wire.WindowInputRow{{StartUs: hm(0, 0), EndExclUs: hm(24, 0)}},
		Arrangements: []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(9, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
			{StartUs: hm(9, 0), EndUs: hm(10, 30), OpIdx: 2, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 30), EndUs: hm(10, 0), OpIdx: 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(11, 0), EndUs: hm(12, 0), OpIdx: 4, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		},
		CalDayNeedPieces: true, CalDayNeedOwned: true,
		CalDayPolicyQueries:     []wire.CalDayPolicyQueryRow{{Kind: wire.CalSubjectOperator, Idx: 1, FirstDay: day, DayCount: 2}},
		CalDayProjectionQueries: []wire.CalDayProjectionQueryRow{{Kind: wire.CalSubjectMachine, Idx: 0, WindowIdx: 0}},
		RcEndIncludesPoint:      true,
		RcRows: []wire.RcRowInputRow{
			{ArrangementIdx: 0, HasWorkType: true, WorkTypeIdx: 0},
			{ArrangementIdx: 1, PriorityUrgent: true, HasWorkType: true, WorkTypeIdx: 0},
		},
		RcWorkTypes:      []wire.RcWorkTypeInputRow{{InternalAllowed: true}},
		RcMachines:       []wire.RcMachineInputRow{{HasCapability: true}, {HasCapability: true}},
		RcMachineTypes:   []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 0}},
		RcAuthorizations: []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}},
		RcOperators:      []wire.RcOperatorInputRow{{SkillsDeclared: true}, {}},
		RcSkills:         []wire.RcSkillInputRow{{OperatorIdx: 0, WorkTypeIdx: 0}},
		OccSources:       []wire.OccSourceInputRow{{WindowIdx: 0}},
		OccRows: []wire.OccRowInputRow{
			{ArrangementIdx: 0, SourceIdx: 0, RowRank: 0},
			{ArrangementIdx: 1, SourceIdx: 0, RowRank: 1},
			{ArrangementIdx: 2, SourceIdx: 0, RowRank: 2},
		},
		OccSubjects: []wire.OccSubjectInputRow{
			{SourceIdx: 0, ResourceIdx: 0, NeedSegments: true, NeedConflictSegments: true, NeedDayCells: true},
		},
		OccQueries: []wire.OccQueryInputRow{
			{SubjectIdx: 0, Grain: wire.OccGrainShift, LowUs: hm(0, 0), HighUs: hm(24, 0)},
			{SubjectIdx: 0, LowUs: hm(0, 0), HighUs: hm(24, 0), Whole: true, NeedDetails: true},
		},
		ChgOperationCount: 4,
		ChgSources:        []wire.ChgSourceRow{{ArrangementCount: 4}},
		ChgArrangements: []wire.ChgArrangementRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), SortRank: 0, OperationIdx: 0, HasMachine: true, MachineIdx: 0, HasType: true, TypeIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), SortRank: 1, OperationIdx: 1, HasMachine: true, MachineIdx: 0, HasType: true, TypeIdx: 1},
			{StartUs: hm(11, 0), EndUs: hm(13, 0), SortRank: 2, OperationIdx: 2, HasMachine: true, MachineIdx: 0, HasType: true, TypeIdx: 0},
			{StartUs: hm(13, 0), EndUs: hm(14, 0), SortRank: 3, OperationIdx: 3, HasMachine: true, MachineIdx: 0},
		},
		ChgScans:           []wire.ChgScanRow{{SourceIdx: 0, HasWindow: true, WindowIdx: 0, ScopeCount: 2}},
		ChgScopeOperations: []wire.ChgScopeOperationRow{{OperationIdx: 1}, {OperationIdx: 3}},
		DlvAsOfUs:          hm(9, 0),
		DlvBatches: []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchCoverage, DueKind: wire.DlvDueSpecified, DeadlineUs: hm(11, 0), OpCount: 1},
			{Kind: wire.DlvBatchCoverage, DueKind: wire.DlvDueSpecified, DeadlineUs: hm(11, 0), OpCount: 1},
		},
		DlvOperations: []wire.DlvOperationInputRow{
			{HasTask: true, FinishUs: hm(10, 0)},
			{HasTask: true, FinishUs: hm(12, 0)},
		},
		DlvSummaryGroups:   []wire.DlvSummaryGroupRow{{MemberCount: 2}},
		DlvSummaryMembers:  []wire.DlvBatchRefRow{{BatchIdx: 0}, {BatchIdx: 1}},
		DlvPairs:           []wire.DlvPairRow{{BeforeIdx: 0, AfterIdx: 1}},
		DlvOverdueMembers:  []wire.DlvBatchRefRow{{BatchIdx: 1}},
		DelaySources:       []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0), MemberCount: 1}},
		DelaySourceMembers: []wire.DelaySourceMemberInputRow{{ArrangementIdx: 3}},
		DelayTargets:       []wire.DelayTargetInputRow{{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1}},
		DelayNodes: []wire.DelayNodeInputRow{
			{ArrangementIdx: 4, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: hourUs},
		},
	}
}

// TestCombinedFrameRoundTrip：组合帧经真实子进程往返，结果体与进程内计算逐字节相同，且每一位的输出表都非空；
// 停机位与日历日位混用被拒绝后，同一进程照常服务下一帧。
func TestCombinedFrameRoundTrip(t *testing.T) {
	t.Parallel()
	req := combinedRequest()
	want, rejection, ok := project.Run(req)
	if !ok {
		t.Fatalf("组合帧样例被进程内准入拒绝: code=%d subject=%d", int(rejection.Code), rejection.SubjectIdx)
	}
	for _, table := range []struct {
		name string
		rows int
	}{
		{"日历日策略", len(want.CalDayPolicies)}, {"日历日策略班段", len(want.CalDayPolicyWindows)}, {"日历日归属", len(want.CalDayOwned)},
		{"日历日自然日", len(want.CalDayNaturalDays)}, {"日历日班段", len(want.CalDayPieces)}, {"日历日停机", len(want.CalDayDowntimes)},
		{"行约束", len(want.RcIssueCounts)},
		{"占用主体", len(want.OccSubjectFacts)}, {"占用查询", len(want.OccQueryFacts)}, {"占用桶", len(want.OccBuckets)},
		{"占用格", len(want.OccCells)}, {"占用日格", len(want.OccDayCells)}, {"占用明细", len(want.OccDetails)},
		{"占用跨段", len(want.OccSpans)}, {"占用跨段工序", len(want.OccSpanOps)}, {"占用跨段行", len(want.OccSpanRowRanks)},
		{"占用段", len(want.OccSegments)}, {"占用冲突段", len(want.OccConflictSegments)}, {"占用冲突段工序", len(want.OccConflictSegmentOps)},
		{"换型扫描", len(want.ChgScanResults)}, {"换型覆盖", len(want.ChgCovered)}, {"换型事件", len(want.ChgEvents)},
		{"换型缺口", len(want.ChgGaps)}, {"换型冲突", len(want.ChgConflicts)}, {"换型查阅", len(want.ChgConsulted)},
		{"交期判定", len(want.DlvVerdicts)}, {"交期汇总", len(want.DlvSummaries)}, {"交期配对", len(want.DlvPairDeltas)},
		{"超期", len(want.DlvOverdueItems)},
		{"超期诊断结果", len(want.DelayResults)}, {"超期诊断分桶", len(want.DelayBuckets)},
		{"超期诊断证明", len(want.DelayProofs)}, {"超期诊断焦点", len(want.DelayFocuses)},
		{"超期诊断焦点成员", len(want.DelayFocusMembers)},
	} {
		if table.rows == 0 {
			t.Errorf("样例的%s输出为空，往返没有覆盖这张表", table.name)
		}
	}
	if !slices.Equal(want.CalDayDowntimes, []wire.CalDaySpanRow{{StartUs: hm(10, 0), EndUs: hm(11, 0)}}) {
		t.Fatalf("组合帧日历日停机区间不对: %+v", want.CalDayDowntimes)
	}
	if !slices.Equal(want.OccConflictSegments, []wire.OccConflictSegmentRow{{StartUs: hm(9, 0), EndUs: hm(10, 0), Layers: 2, OpCount: 2}}) {
		t.Fatalf("组合帧占用冲突段不对: %+v", want.OccConflictSegments)
	}
	if len(want.DlvOverdueItems) != 1 || want.DlvOverdueItems[0].BatchIdx != 1 || want.DlvOverdueItems[0].DelayUs != hourUs {
		t.Fatalf("组合帧超期微秒时长不对: %+v", want.DlvOverdueItems)
	}
	if len(want.DlvPairDeltas) != 1 || !want.DlvPairDeltas[0].HasFinishDelta || want.DlvPairDeltas[0].FinishDeltaUs != 2*hourUs ||
		!want.DlvPairDeltas[0].HasDelayDelta || want.DlvPairDeltas[0].DelayDeltaUs != hourUs {
		t.Fatalf("组合帧交期配对微秒差值不对: %+v", want.DlvPairDeltas)
	}
	var delayBucketTotalUs int64
	for _, b := range want.DelayBuckets {
		delayBucketTotalUs += b.DurationUs
	}
	if len(want.DelayResults) != 1 || want.DelayResults[0].DelayBeforeUs != 0 ||
		want.DelayResults[0].DelayWithinUs != hourUs || want.DelayResults[0].ProvenExplainedGapUs != 30*minuteUs ||
		delayBucketTotalUs != 4*hourUs {
		t.Fatalf("组合帧超期诊断微秒时长不对: results=%+v bucketTotalUs=%d", want.DelayResults, delayBucketTotalUs)
	}
	s := startSolver(t)
	s.project(1, req)
	body1 := s.response(wire.CommandProject, wire.FrameOK, 1)
	if !slices.Equal(body1, wire.EncodeProjectResponse(want)) {
		t.Fatalf("子进程结果体与进程内计算不同")
	}
	if got1, ok := mirrorDecodeProjectResponse(body1); !ok || !sameProjectResponse(got1, want) {
		t.Fatalf("子进程组合帧经镜像解码与进程内结果不同: ok=%t", ok)
	}
	s.project(2, wire.ProjectRequest{OutputMask: wire.BitDowntimeOverlap | wire.BitCalendarDays})
	s.rejection(wire.CommandProject, 2, wire.RejectInvalidOutputMask, 0)
	s.project(3, req)
	if got3 := s.result(3); !sameProjectResponse(got3, want) {
		t.Fatalf("拒绝之后的组合帧经镜像解码与进程内结果不同")
	}
	s.write(shutdownFrame(3))
	s.expectExit(0)
}

// TestOutOfRangeEnumBytesAreMalformed：线上越界的封闭枚举字节（project 模式 7、评估模式 0 与 4）在解码期就回 RejectMalformedBody，
// 拒绝帧回显原命令号；同一进程随后照常服务合法的评估与 project 请求。
func TestOutOfRangeEnumBytesAreMalformed(t *testing.T) {
	t.Parallel()
	s := startSolver(t)
	s.project(1, wire.ProjectRequest{OutputMask: wire.BitDowntimeOverlap, Mode: 7, MachineCount: 1})
	s.rejection(wire.CommandProject, 1, wire.RejectMalformedBody, 0)
	for i, mode := range []wire.EvalMode{0, 4} {
		seq := uint32(2 + i)
		req := validateRequest()
		req.Mode = mode
		s.evaluate(seq, req)
		s.rejection(wire.CommandEvaluate, seq, wire.RejectMalformedBody, 0)
	}
	s.evaluate(4, validateRequest())
	if got := s.evalResult(4); len(got.PredIssues) == 0 {
		t.Fatalf("越界枚举之后的合法评估结果不对: %+v", got)
	}
	s.project(5, scanRequest())
	if got := s.result(5); len(got.TaskOverlaps) != 2 || len(got.TaskHits) != 2 {
		t.Fatalf("越界枚举之后的合法 project 结果不对: overlaps=%d hits=%d", len(got.TaskOverlaps), len(got.TaskHits))
	}
	s.write(shutdownFrame(5))
	s.expectExit(0)
}

// evalCalendar 给评估帧铺日历：视界 09-08 至 09-11，每日 08:00-17:00，机台与人员全部在用。
func evalCalendar(req wire.EvalRequest) wire.EvalRequest {
	const day = int32(20705) // 2026-09-09
	req.CalFirstDay, req.CalLastDay = day-1, day+2
	req.CalPeriodSets = []wire.CalPeriodSetRow{{Count: 1}}
	req.CalPeriods = []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}}
	req.CalMachines = make([]wire.CalMachineRow, req.MachineCount)
	for i := range req.CalMachines {
		req.CalMachines[i].State = wire.CalResourceActive
	}
	req.CalOperators = make([]wire.CalOperatorRow, req.OperatorCount)
	for i := range req.CalOperators {
		req.CalOperators[i].State = wire.CalResourceActive
		req.CalOperators[i].MaxMachines = 1
	}
	return req
}

// validateRequest 是一帧 ValidateOnly：每张输入表至少一行，资质、工时、停机、下界、前序、分裂、占用与采用各至少出一条结果。试调工序 0
// 的预约同时占机台 0 与人员 0，它的释放核对也同时核这两样：机台 0 上有占用时间不完整的持有者，人员 0 上有释放未知的持有者。
func validateRequest() wire.EvalRequest {
	return evalCalendar(wire.EvalRequest{
		Mode: wire.EvalModeValidateOnly, MachineCount: 2, OperatorCount: 2, MaxOccupancyIssues: 50_000,
		Downtimes:          []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(11, 0)}},
		QualMachineTypes:   []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 0}},
		QualAuthorizations: []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}},
		QualOperators:      []wire.RcOperatorInputRow{{SkillsDeclared: true}, {}},
		QualSkills:         []wire.RcSkillInputRow{{OperatorIdx: 0, WorkTypeIdx: 0}},
		QualQueries: []wire.EvalQualQueryRow{
			{Kind: wire.QualPlanned, HasWorkType: true, HasMachine: true, MachineIdx: 1, HasOperator: true},
			{Kind: wire.QualExternal, HasMachine: true},
		},
		DurQueries: []wire.EvalDurQueryRow{
			{Subject: wire.DurSubjectOperator, StartUs: hm(8, 0), EndUs: hm(10, 0), WorkUs: 2 * hourUs},
			{Subject: wire.DurSubjectGlobal, StartUs: hm(8, 0), EndUs: hm(9, 0), WorkUs: 2 * hourUs},
		},
		DowntimeQueries: []wire.EvalDowntimeQueryRow{
			{MachineIdx: 0, StartUs: hm(9, 0), EndUs: hm(10, 30)},
			{MachineIdx: 0, StartUs: hm(11, 0), EndUs: hm(12, 0)},
		},
		BoundQueries:     []wire.EvalBoundQueryRow{{StartUs: hm(9, 0), BoundUs: hm(10, 0)}},
		PredRowEdgeCount: 1,
		PredEdges:        []wire.EvalPredEdgeRow{{TargetStartUs: hm(10, 0), Presence: wire.PredMissing}},
		SplitGroups:      []wire.EvalCountRow{{Count: 2}},
		SplitMembers:     []wire.EvalSpanRow{{StartUs: hm(8, 0), EndUs: hm(9, 0)}, {StartUs: hm(8, 0), EndUs: hm(10, 0)}},
		OccIntervals: []wire.EvalOccIntervalRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), Role: wire.OccRoleTrialPlanned, HasMachine: true, HasOperator: true},
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OperationIdx: 1, Role: wire.OccRoleOutsidePlanned, HasMachine: true},
		},
		OccHolders: []wire.EvalOccHolderRow{
			{Kind: wire.OccHoldRelease, OperationIdx: 5, HasOperator: true},
			{Kind: wire.OccHoldInterval, OperationIdx: 6, HasMachine: true},
		},
		OccChecks: []wire.EvalOccCheckRow{{HasMachine: true, HasOperator: true}},
		AdoptSegments: []wire.EvalAdoptSegmentRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), HasMachine: true, MachineIdx: 1},
			{StartUs: hm(9, 0), EndUs: hm(11, 0), IsHistory: true, HasMachine: true, MachineIdx: 1},
		},
	})
}

// cascadeRequest 是一帧 CascadeDrag：A→B→C 三道自制工序，设备人员不换、把 A 拖到 12:00，B、C 依次顺延。
func cascadeRequest() wire.EvalRequest {
	row := func(op uint32, start, end int64) wire.EvalCascadeRow {
		return wire.EvalCascadeRow{
			OpIdx: op, CurStartUs: start, CurEndUs: end, FinishUs: end, SettledStartUs: start,
			WorkUs: end - start,
		}
	}
	return evalCalendar(wire.EvalRequest{
		Mode: wire.EvalModeCascadeDrag, OperatorCount: 1, CascadePrimaryUnchanged: true,
		Adjustments:  []wire.EvalAdjustmentRow{{StartUs: hm(12, 0), WorkUs: 2 * hourUs}},
		CascadeRows:  []wire.EvalCascadeRow{row(0, hm(8, 0), hm(10, 0)), row(1, hm(10, 0), hm(12, 0)), row(2, hm(13, 0), hm(15, 0))},
		CascadeOps:   []wire.EvalCascadeOpRow{{}, {PredCount: 1}, {PredCount: 1}},
		CascadePreds: []wire.EvalIndexRow{{Idx: 0}, {Idx: 1}},
	})
}

// replayRequest 是一帧 RebaseReplay：一条估时成功、一条的人员绑失效班次（无个人行）证明不了、一条点事件落到班外，三种结果
// 都经子进程编码。
func replayRequest() wire.EvalRequest {
	req := evalCalendar(wire.EvalRequest{
		Mode: wire.EvalModeRebaseReplay, OperatorCount: 2,
		Adjustments: []wire.EvalAdjustmentRow{
			{StartUs: hm(8, 0), WorkUs: hourUs},
			{StartUs: hm(9, 0), OperatorIdx: 1, WorkUs: hourUs},
			{StartUs: hm(18, 0)},
		},
	})
	req.CalOperators[1].Shift = wire.CalShiftInvalid
	return req
}

// TestEvaluateRoundTrip：三种评估模式经真实子进程往返，结果体与进程内计算逐字节相同，且样例让每张输出表都非空；同一道试调工序在
// 机台与人员两侧的占用与释放核对、顺延被阻断时的阻断原因与对象、设备人员没换且原地不动时的不顺延也经子进程编码；model 与 eval 两处
// 准入的拒绝帧都带出拒绝码与出错行下标，拒绝之后同一进程照常服务下一帧。
func TestEvaluateRoundTrip(t *testing.T) {
	t.Parallel()
	// 宿主已拒绝的顺延行不带估时口径：cascadeRequest 的行本就不是外协、不加急、人员下标为 0，这里再清掉工时。
	blocked := cascadeRequest()
	rejected := &blocked.CascadeRows[2]
	rejected.Blocked, rejected.WorkUs = true, 0
	// A 拖回它的当前开工 08:00：估时恰是当前区间，设备人员又没换，整次不顺延；B 与 A 存量倒挂（09:00–11:00），一旦照常顺延就会被推到 10:00。
	inPlace := cascadeRequest()
	inPlace.Adjustments[0].StartUs = hm(8, 0)
	inverted := &inPlace.CascadeRows[1]
	inverted.CurStartUs, inverted.CurEndUs, inverted.FinishUs, inverted.SettledStartUs = hm(9, 0), hm(11, 0), hm(11, 0), hm(9, 0)
	frames := []wire.EvalRequest{validateRequest(), cascadeRequest(), blocked, replayRequest(), inPlace}
	want := make([]wire.EvalResponse, len(frames))
	for i, req := range frames {
		resp, rejection, ok := eval.Run(req)
		if !ok {
			t.Fatalf("样例 %d 被进程内准入拒绝: code=%d subject=%d", i, int(rejection.Code), rejection.SubjectIdx)
		}
		want[i] = resp
	}
	v, c, b, r, p := want[0], want[1], want[2], want[3], want[4]
	for _, table := range []struct {
		name string
		rows int
	}{
		{"资质", len(v.QualViolations)}, {"工时", len(v.DurVerdicts)}, {"停机", len(v.DowntimeHits)}, {"下界", len(v.BoundViolations)},
		{"前序", len(v.PredIssues)}, {"占用", len(v.OccIssues)}, {"顺延估时", len(c.AdjustResults)}, {"顺延套用", len(c.CascadeApplied)},
		{"重放", len(r.AdjustResults)},
	} {
		if table.rows == 0 {
			t.Errorf("样例的%s输出为空，往返没有覆盖这张表", table.name)
		}
	}
	replayOutcomes := []wire.AdjustOutcome{wire.AdjustApplied, wire.AdjustCalendarUnproven, wire.AdjustPointCalendarConflict}
	if !v.AdoptOverlap || !b.CascadeBlocked || b.CascadeBlockKind != wire.CascadeBlockRowRejected || b.CascadeBlockIdx != 2 ||
		len(r.AdjustResults) != len(replayOutcomes) {
		t.Fatalf("样例没有命中采用重叠、顺延阻断或三种重放结果: %+v %+v %+v", v, b, r)
	}
	for i, outcome := range replayOutcomes {
		if r.AdjustResults[i].Outcome != outcome {
			t.Fatalf("重放结果 %d 是 %d，期望 %d", i, r.AdjustResults[i].Outcome, outcome)
		}
	}
	wantOcc := []wire.EvalOccIssueRow{
		{Code: wire.ViolationMachineOverlap, HasTask: true},
		{Code: wire.ViolationExecutionIntervalUnknown, HasTask: true},
		{Code: wire.ViolationExecutionReleaseUnknown, HasTask: true},
	}
	if !slices.Equal(v.OccIssues, wantOcc) {
		t.Fatalf("双资源试调工序的占用问题 %+v，期望 %+v", v.OccIssues, wantOcc)
	}
	if len(p.AdjustResults) != 1 || p.AdjustResults[0].Outcome != wire.AdjustApplied || p.CascadeApplied != nil || p.CascadeBlocked {
		t.Fatalf("原地不动的被拖行不该顺延: %+v", p)
	}

	wantCascadeAdjust := []wire.EvalAdjustResultRow{{Outcome: wire.AdjustApplied, EstStartUs: hm(12, 0), EndUs: hm(14, 0)}}
	wantCascadeApplied := []wire.EvalCascadeAppliedRow{
		{RowIdx: 1, StartUs: hm(14, 0), EndUs: hm(16, 0)},
		{RowIdx: 2, StartUs: hm(16, 0), EndUs: hm(33, 0)},
	}
	if !slices.Equal(c.AdjustResults, wantCascadeAdjust) || !slices.Equal(c.CascadeApplied, wantCascadeApplied) {
		t.Fatalf("顺延估时与套用微秒区间不对: adjust=%+v applied=%+v", c.AdjustResults, c.CascadeApplied)
	}

	s := startSolver(t)
	for i, req := range frames {
		seq := uint32(1 + i)
		s.evaluate(seq, req)
		body := s.response(wire.CommandEvaluate, wire.FrameOK, seq)
		if !slices.Equal(body, wire.EncodeEvalResponse(want[i])) {
			t.Fatalf("样例 %d 子进程结果体与进程内计算不同", i)
		}
		if got, ok := mirrorDecodeEvalResponse(body); !ok || !sameEvalResponse(got, want[i]) {
			t.Fatalf("样例 %d 子进程评估结果经镜像解码与进程内结果不同: ok=%t", i, ok)
		}
	}
	twoDrags := cascadeRequest()
	twoDrags.Adjustments = append(twoDrags.Adjustments, twoDrags.Adjustments[0])
	s.evaluate(6, twoDrags)
	s.rejection(wire.CommandEvaluate, 6, wire.RejectInvalidEvalAdjustment, 0)
	bothResources := validateRequest()
	bothResources.OccHolders = append(bothResources.OccHolders, wire.EvalOccHolderRow{HasMachine: true, HasOperator: true})
	s.evaluate(7, bothResources)
	s.rejection(wire.CommandEvaluate, 7, wire.RejectInvalidEvalOccHolder, 2)
	s.evaluate(8, cascadeRequest())
	if got := s.evalResult(8); !sameEvalResponse(got, want[1]) {
		t.Fatalf("拒绝之后的顺延结果经镜像解码与进程内结果不同: %+v", got)
	}
	s.write(shutdownFrame(8))
	s.expectExit(0)
}

// preflightBase 给预检帧铺日历与资质：视界 09-08 至 09-11，每日 08:00-17:00；一台机台能做工种 0，两名人员都授权、未声明技能。
func preflightBase(mode wire.PreflightMode) wire.PreflightRequest {
	const day = int32(20705) // 2026-09-09
	return wire.PreflightRequest{
		Mode: mode, MachineCount: 1, OperatorCount: 2, CalFirstDay: day - 1, CalLastDay: day + 2,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}}, CalPeriods: []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}},
		CalMachines:        []wire.CalMachineRow{{State: wire.CalResourceActive}},
		CalOperators:       []wire.CalOperatorRow{{State: wire.CalResourceActive, MaxMachines: 1}, {State: wire.CalResourceActive, MaxMachines: 1}},
		QualMachineTypes:   []wire.RcMachineTypeInputRow{{}},
		QualAuthorizations: []wire.RcAuthorizationInputRow{{}, {OperatorIdx: 1}},
		QualOperators:      make([]wire.RcOperatorInputRow, 2),
		WindowStartUs:      hm(0, 0),
	}
}

// preflightOps 按行号给出工序：OpID 与序号随行号递增，两个名次都等于行号；preds[i] 是第 i 行的前道。
func preflightOps(req *wire.PreflightRequest, preds ...[]uint32) {
	for row, ps := range preds {
		req.PfOps = append(req.PfOps, wire.PfOpRow{
			OpID: int64(10 * (row + 1)), Seq: int64(row + 1), RefRank: uint32(row), OrderRank: uint32(row), PredCount: uint32(len(ps)),
		})
		for _, p := range ps {
			req.PfPreds = append(req.PfPreds, wire.PfIndexRow{Idx: p})
		}
	}
}

// evaluatePreflightRequest 是一帧按宿主口径分类的 Evaluate（缺资源按自动派工）：暂停后道卡住的待排前道（暂停后余段放行，下游有受保护
// 必出的续占）、早于在制前道预计完工就开工的续占、压上停机的续占尾段、撞上续占的钉死种子、物料被拦的保留种子、缺设备池的自动派工行、
// 齐套越窗的必出前道、只有暂停后道的待排前道，各张输出表都至少一行，产能概览也算。
func evaluatePreflightRequest() wire.PreflightRequest {
	req := preflightBase(wire.PreflightModeEvaluate)
	req.AutoAssign, req.EvaluateCapacity, req.WindowEndExclUs = true, true, hm(24, 0)
	preflightOps(&req, nil, []uint32{0}, nil, nil, nil, []uint32{2, 1, 3, 4}, nil, nil, nil, nil, []uint32{9})
	// auto 是没有预设设备人员的待派自制行，preset 是预设机台 0、人员 0 的待排自制行；暂停的工序按可变分类，余段占槽 1h，自身放行
	// 按暂停余段的放行时刻、不早于首开（第 0、9 行 07:00 首开、10:00 放行，第 1、10 行 08:00 首开即放行）。
	auto := func(release int64) wire.PfChainRow {
		return wire.PfChainRow{
			Status: wire.PfAutoAssignRequired, IssueBits: wire.PfIssueMachineMissing | wire.PfIssueOperatorMissing, HasWorkType: true,
			SlotWorkUs: hourUs, ReleaseUs: release,
		}
	}
	preset := wire.PfChainRow{HasWorkType: true, HasMachine: true, HasOperator: true, SlotWorkUs: hourUs, ReleaseUs: hm(0, 0)}
	mandatory := wire.PfChainRow{Status: wire.PfProtected, IssueBits: wire.PfIssueOther, Mandatory: true, HasWorkType: true, ReleaseUs: hm(0, 0)}
	skipped := auto(hm(24, 0))
	skipped.Status, skipped.IssueBits = wire.PfSkipped, skipped.IssueBits|wire.PfIssueWindowSkip
	skipped.HasReadyDay, skipped.ReadyDay = true, 20706
	materialBlocked := preset
	materialBlocked.Status, materialBlocked.IssueBits = wire.PfSkipped, wire.PfIssueOther
	noMachinePool := auto(hm(0, 0))
	noMachinePool.WorkTypeIdx = 9
	req.PfChain = []wire.PfChainRow{
		auto(hm(10, 0)), auto(hm(8, 0)), auto(hm(0, 0)), skipped, mandatory, mandatory, preset, materialBlocked, noMachinePool,
		auto(hm(10, 0)), auto(hm(8, 0)),
	}
	// 第 4 行 08:00 首开、报到 08:30 后续占到 09:30；第 5 行 09:00 首开即续占（还没有报完的历史段），早于第 4 行的预计完工。
	req.PfLedger = []wire.PfLedgerRow{
		{OpIdx: 0, Kind: wire.PfLedgerPaused, HasFirstStart: true, FirstStartUs: hm(7, 0)},
		{OpIdx: 1, Kind: wire.PfLedgerPaused, HasFirstStart: true, FirstStartUs: hm(8, 0)},
		{
			OpIdx: 4, Kind: wire.PfLedgerContinuation, HasFirstStart: true, FirstStartUs: hm(8, 0), StartUs: hm(8, 30), EndUs: hm(9, 30),
			HasMachine: true, HasOperator: true, SegCount: 1,
		},
		{
			OpIdx: 5, Kind: wire.PfLedgerContinuation, HasFirstStart: true, FirstStartUs: hm(9, 0), StartUs: hm(9, 0), EndUs: hm(12, 0),
			HasMachine: true, HasOperator: true, OperatorIdx: 1,
		},
		{OpIdx: 9, Kind: wire.PfLedgerPaused, HasFirstStart: true, FirstStartUs: hm(7, 0)},
		{OpIdx: 10, Kind: wire.PfLedgerPaused, HasFirstStart: true, FirstStartUs: hm(8, 0)},
	}
	req.PfFrozenSegs = []wire.PfFrozenSegRow{{StartUs: hm(8, 0), EndUs: hm(8, 30)}}
	req.Downtimes = []wire.DowntimeInputRow{{StartUs: hm(11, 0), EndUs: hm(11, 30), RowID: 1}}
	req.PfSeeds = []wire.PfSeedRow{
		{OpIdx: 6, Source: wire.PfSeedBatchPinned, StartUs: hm(10, 0), EndUs: hm(11, 0), WorkUs: hourUs, HasWorkType: true, HasMachine: true, HasOperator: true},
		{OpIdx: 7, Source: wire.PfSeedFreezeWindow, StartUs: hm(13, 0), EndUs: hm(14, 0), WorkUs: hourUs, HasWorkType: true, HasMachine: true, HasOperator: true, MaterialBlocked: true},
	}
	return req
}

// TestPreflightRoundTrip：两种预检模式经真实子进程往返，结果体与进程内计算逐字节相同，且样例让每张输出表都非空；模式外的表与名次
// 在后的前道各回带下标的拒绝帧，拒绝之后同一进程照常服务下一帧，并经镜像解码器解回保留种子问题。
func TestPreflightRoundTrip(t *testing.T) {
	t.Parallel()
	// 跳过诊断：预设机台 0、人员 0 的自制行齐套越窗、自次日零点放行，机台 0 有范围外未证占用。
	diagnose := preflightBase(wire.PreflightModeDiagnoseSkipped)
	preflightOps(&diagnose, nil)
	diagnose.PfChain = []wire.PfChainRow{{
		Status: wire.PfSkipped, IssueBits: wire.PfIssueWindowSkip, HasWorkType: true, HasMachine: true, HasOperator: true,
		SlotWorkUs: hourUs, ReleaseUs: hm(24, 0),
	}}
	diagnose.PfFixed = make([]wire.PfFixedRow, 1)
	diagnose.PfUnprovenMachines = []wire.PfUnprovenMachineRow{{}}
	frames := []wire.PreflightRequest{evaluatePreflightRequest(), diagnose}
	want := make([]wire.PreflightResponse, len(frames))
	for i, req := range frames {
		resp, rejection, ok := preflight.Run(req)
		if !ok {
			t.Fatalf("样例 %d 被进程内准入拒绝: code=%d subject=%d", i, int(rejection.Code), rejection.SubjectIdx)
		}
		want[i] = resp
	}
	e := want[0]
	for _, table := range []struct {
		name string
		rows int
	}{
		{"行终态", len(e.RowStates)}, {"准入", len(e.AdmitIssues)}, {"种子", len(e.SeedIssues)}, {"尾段停机", len(e.TailDowntimes)},
		{"重叠", len(e.ScanConflicts)}, {"必出跳过", len(e.MandatorySkips)}, {"倒置", len(e.OrderViolations)},
		{"窗口阻断", len(e.WindowBlocks)}, {"暂停告警", len(e.PausedWarnings)}, {"硬因", len(want[1].HardReasons)},
	} {
		if table.rows == 0 {
			t.Errorf("样例的%s输出为空，往返没有覆盖这张表", table.name)
		}
	}
	if !e.CapHasBottleneck || e.CapDemandUs != uint64(hourUs) || e.CapSupplyHi != 0 || e.CapSupplyLo != uint64(9*hourUs*10_000) || !e.CapFixedConflict {
		t.Fatalf("样例产能概览微秒量纲不对: %+v", e)
	}
	if !slices.Equal(e.TailDowntimes, []wire.PfTailDowntimeRow{{RowIdx: 5, StartUs: hm(11, 0), EndUs: hm(11, 30)}}) {
		t.Fatalf("样例尾段停机微秒区间不对: %+v", e.TailDowntimes)
	}

	s := startSolver(t)
	for i, req := range frames {
		seq := uint32(1 + i)
		s.preflight(seq, req)
		body := s.response(wire.CommandPreflight, wire.FrameOK, seq)
		if !slices.Equal(body, wire.EncodePreflightResponse(want[i])) {
			t.Fatalf("样例 %d 子进程结果体与进程内计算不同", i)
		}
		if got, ok := mirrorDecodePreflightResponse(body); !ok || !samePreflightResponse(got, want[i]) {
			t.Fatalf("样例 %d 子进程预检结果经镜像解码与进程内结果不同: ok=%t", i, ok)
		}
	}
	withFixed := evaluatePreflightRequest()
	withFixed.PfFixed = make([]wire.PfFixedRow, len(withFixed.PfOps))
	s.preflight(4, withFixed)
	s.rejection(wire.CommandPreflight, 4, wire.RejectInvalidMode, 0)
	laterPred := evaluatePreflightRequest()
	laterPred.PfPreds[2].Idx = 6
	s.preflight(5, laterPred)
	s.rejection(wire.CommandPreflight, 5, wire.RejectInvalidPfPred, 2)
	s.preflight(6, evaluatePreflightRequest())
	if got := s.preflightResult(6); !samePreflightResponse(got, e) {
		t.Fatalf("拒绝之后的预检结果经镜像解码与进程内结果不同")
	}
	s.write(shutdownFrame(6))
	s.expectExit(0)
}

// solveRequest 是一帧无底盘 CMD_SOLVE（贪心、主目标最少超期）：视界 09-08 至 09-12，每日 08:00-17:00；两台机台都能做工种 0，
// 人员 0 授权两台（机台 0 是主授权）、人员 1 只授权机台 1；机台 1 在 09:00-10:00 停机。批次 0 是一道自动派工的自制接一道外协，
// 批次 1（急件）是一道双固定自制接一道 9 小时的自动派工自制。
func solveRequest() wire.SolveRequest {
	const day = int32(20705) // 2026-09-09
	active := wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1}
	return wire.SolveRequest{
		AlgoMode: wire.SolveAlgoGreedy, SearchDepthTier: wire.SolveDepthFast, Objective: wire.SolveObjMinOverdue,
		DispatchMode: wire.SolveDispatchSgs, SortStrategy: wire.SolveSortPriority, DispatchRule: wire.SolveRuleSlack,
		AutoAssign: true, PriorityWeight: 160, DueWeight: 160,
		MachineCount: 2, OperatorCount: 2, CalFirstDay: day - 1, CalLastDay: day + 3,
		WindowStartUs: hm(8, 0), WindowEndExclUs: hm(48, 0),
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 1}}, CalPeriods: []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}},
		CalMachines:      []wire.CalMachineRow{{State: wire.CalResourceActive}, {State: wire.CalResourceActive}},
		CalOperators:     []wire.CalOperatorRow{active, active},
		Downtimes:        []wire.DowntimeInputRow{{MachineIdx: 1, StartUs: hm(9, 0), EndUs: hm(10, 0), RowID: 1}},
		QualMachineTypes: []wire.RcMachineTypeInputRow{{MachineIdx: 0}, {MachineIdx: 1}},
		SolveAuthorizations: []wire.SolveAuthorizationRow{
			{MachineIdx: 0, OperatorIdx: 0, IsPrimary: true}, {MachineIdx: 1, OperatorIdx: 0, SkillLevel: wire.SolveSkillNormal},
			{MachineIdx: 1, OperatorIdx: 1, IsPrimary: true},
		},
		QualOperators: make([]wire.RcOperatorInputRow, 2),
		SolveBatches: []wire.SolveBatchRow{
			{Priority: wire.SolvePriorityNormal, HasDueDay: true, DueDay: day, BaseUs: hm(8, 0)},
			{Priority: wire.SolvePriorityUrgent, HasDueDay: true, DueDay: day + 1, BaseUs: hm(8, 0)},
		},
		SolveOps: []wire.SolveOpRow{
			{BatchIdx: 0, OpID: 10, Seq: 1, RefRank: 0, OrderRank: 0, Role: wire.SolveOpPending, HasWorkType: true, WorkUs: 2 * hourUs},
			{BatchIdx: 0, OpID: 20, Seq: 2, RefRank: 1, OrderRank: 1, Role: wire.SolveOpPending, External: true, WorkUs: 3 * hourUs,
				PredCount: 1},
			{BatchIdx: 1, OpID: 30, Seq: 1, RefRank: 2, OrderRank: 2, Role: wire.SolveOpPending, HasWorkType: true, HasMachine: true,
				MachineIdx: 1, HasOperator: true, OperatorIdx: 1, WorkUs: hourUs},
			{BatchIdx: 1, OpID: 40, Seq: 2, RefRank: 3, OrderRank: 3, Role: wire.SolveOpPending, HasWorkType: true, WorkUs: 9 * hourUs,
				PredCount: 1},
		},
		SolvePreds: []wire.SolvePredRow{{PredOpIdx: 0}, {PredOpIdx: 2}},
	}
}

// chassisSolveRequest 是一帧有底盘的 CMD_SOLVE：同 solveRequest，两批都在在用底盘里；批次 0 的自制工序原排在排产起点之前的
// 07:00–09:00（保留原安排问题），批次 1 的双固定自制工序原在机台 1 的 10:00–11:00，撞上范围外工序 900 在机台 1 同一时段的已完工
// 实占（底盘执行实占重叠）。
func chassisSolveRequest() wire.SolveRequest {
	req := solveRequest()
	for b := range req.SolveBatches {
		req.SolveBatches[b].InChassis = true
	}
	req.SolveFills = []wire.SolveFillRow{
		{OpIdx: 0, StartUs: hm(7, 0), EndUs: hm(9, 0), HasMachine: true, HasOperator: true},
		{OpIdx: 2, StartUs: hm(10, 0), EndUs: hm(11, 0), HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
	}
	req.SolveOutside = []wire.SolveOutsideRow{{OpID: 900, MachineIdx: 1, StartUs: hm(10, 0), EndUs: hm(11, 0)}}
	return req
}

// solved 是进程内求解的期望：进度帧序列、原始响应与它编出的终帧结果体。
type solved struct {
	frames []wire.SolveProgress
	resp   wire.SolveResponse
	body   []byte
}

// solveInProcess 在本进程里跑同一帧求解，作子进程往返的期望。
func solveInProcess(t *testing.T, req wire.SolveRequest) solved {
	t.Helper()
	var want solved
	resp, rejection, ok := search.Run(req, func(p wire.SolveProgress) { want.frames = append(want.frames, p) })
	if !ok {
		t.Fatalf("样例被进程内准入拒绝: code=%d subject=%d", int(rejection.Code), rejection.SubjectIdx)
	}
	want.resp, want.body = resp, wire.EncodeSolveResponse(resp)
	return want
}

// sameSolveResponse 报告两份求解响应的 8 个标量与 17 张子表逐行相同。
func sameSolveResponse(a, b wire.SolveResponse) bool {
	return a.HasSelectedCard == b.HasSelectedCard && a.SelectedCardIdx == b.SelectedCardIdx &&
		a.ProcBudgetDecodes == b.ProcBudgetDecodes && a.ProcConsumedDecodes == b.ProcConsumedDecodes &&
		a.ProcReusedDecodes == b.ProcReusedDecodes && a.ProcStopReason == b.ProcStopReason &&
		a.ProcHasFirstComplete == b.ProcHasFirstComplete && a.ProcFirstCompleteSeq == b.ProcFirstCompleteSeq &&
		slices.Equal(a.HeldIssues, b.HeldIssues) && slices.Equal(a.SolveFillIssues, b.SolveFillIssues) &&
		slices.Equal(a.SolvePlans, b.SolvePlans) && slices.Equal(a.SolveCards, b.SolveCards) &&
		slices.Equal(a.SolveCardFills, b.SolveCardFills) && slices.Equal(a.SolveCardRushBatches, b.SolveCardRushBatches) &&
		slices.Equal(a.SolveResults, b.SolveResults) && slices.Equal(a.SolveFailures, b.SolveFailures) &&
		slices.Equal(a.SolveCardPreExclusions, b.SolveCardPreExclusions) &&
		slices.Equal(a.SolveCardRejections, b.SolveCardRejections) && slices.Equal(a.ProcDirections, b.ProcDirections) &&
		slices.Equal(a.ProcStages, b.ProcStages) && slices.Equal(a.ProcScopes, b.ProcScopes) &&
		slices.Equal(a.ProcScopeOps, b.ProcScopeOps) && slices.Equal(a.ProcScopeBatches, b.ProcScopeBatches) &&
		slices.Equal(a.ProcPoints, b.ProcPoints) && slices.Equal(a.ProcPointScores, b.ProcPointScores)
}

// progress 读一帧求解进度：帧类型 FrameSolveProgress、回显命令号与序号、观测体为空。
func (s *solver) progress(seq uint32) wire.SolveProgress {
	s.t.Helper()
	head := make([]byte, wire.ResponseHeaderSize)
	if _, err := io.ReadFull(s.stdout, head); err != nil {
		s.t.Fatalf("读进度帧头: %v", err)
	}
	h, ok := mirrorParseResponseHeader(head)
	if !ok || h.Kind != wire.FrameSolveProgress || h.Command != wire.CommandSolve || h.Seq != seq || h.ObsLen != 0 {
		s.t.Fatalf("进度帧头 ok=%t kind=%d command=%d seq=%d obs=%d，期望 kind=%d seq=%d obs=0", ok, int(h.Kind), int(h.Command),
			h.Seq, h.ObsLen, int(wire.FrameSolveProgress), seq)
	}
	det := make([]byte, h.DetLen)
	if _, err := io.ReadFull(s.stdout, det); err != nil {
		s.t.Fatalf("读进度体: %v", err)
	}
	p, ok := mirrorDecodeSolveProgress(det)
	if !ok {
		s.t.Fatalf("进度体解不开")
	}
	return p
}

// expectSolved 读一次求解的全部响应：先是与进程内逐帧相同的进度帧，再是 8 字节观测体的终帧，结果体与进程内逐字节相同，并经镜像
// 解码器解回进程内的原始响应。
func (s *solver) expectSolved(seq uint32, want solved) {
	s.t.Helper()
	for k, p := range want.frames {
		if got := s.progress(seq); got != p {
			s.t.Fatalf("第 %d 帧进度 %+v，期望 %+v", k, got, p)
		}
	}
	body := s.response(wire.CommandSolve, wire.FrameOK, seq)
	if !slices.Equal(body, want.body) {
		s.t.Fatalf("子进程终帧结果体与进程内求解不同")
	}
	if got, ok := mirrorDecodeSolveResponse(body); !ok || !sameSolveResponse(got, want.resp) {
		s.t.Fatalf("终帧结果体解不回进程内的原始响应: ok=%t", ok)
	}
}

// TestSolveRoundTrip：协议头相邻字段各取不等合法值的请求帧经解码再镜像编码回到同一串字节（头部任一字段读错偏移都编不回）；CMD_SOLVE
// 经真实子进程往返（无底盘的贪心与 improve 各一帧，另有一帧带两类底盘可行性问题的有底盘求解），进度帧（观测体为空）逐帧、终帧（8 字节
// 观测体）逐字节与进程内求解相同、并解回原始响应；进度严格递增、不超过总预算；拒绝之后同一进程照常服务。
func TestSolveRoundTrip(t *testing.T) {
	t.Parallel()
	distinct := solveRequest()
	distinct.AlgoMode, distinct.SearchDepthTier, distinct.Objective = wire.SolveAlgoImprove, wire.SolveDepthFast, wire.SolveObjMinWeightedTardiness
	distinct.DispatchMode, distinct.SortStrategy, distinct.DispatchRule = wire.SolveDispatchBatchOrder, wire.SolveSortFifo, wire.SolveRuleCr
	distinct.GraphSearchEnabled, distinct.AutoAssign, distinct.PriorityWeight, distinct.DueWeight = true, false, 123, 160
	distinct.OperatorCount = 3 // 只核解码，不求解
	enc := mirrorEncodeSolveRequest(distinct)
	if got, ok := wire.DecodeSolveRequest(enc); !ok || !slices.Equal(mirrorEncodeSolveRequest(got), enc) {
		t.Fatalf("协议头相邻字段各取不等值的请求解码后编不回原字节: ok=%t %+v", ok, got)
	}
	greedy := solveInProcess(t, solveRequest())
	improveReq := solveRequest()
	improveReq.AlgoMode = wire.SolveAlgoImprove
	improve := solveInProcess(t, improveReq)
	chassis := solveInProcess(t, chassisSolveRequest())
	if len(chassis.resp.HeldIssues) == 0 || len(chassis.resp.SolveFillIssues) == 0 {
		t.Fatalf("有底盘样例应同时有保留原安排问题与底盘问题: %+v %+v", chassis.resp.HeldIssues, chassis.resp.SolveFillIssues)
	}
	for _, w := range []solved{greedy, improve, chassis} {
		if len(w.frames) == 0 || len(w.resp.SolvePlans) == 0 || len(w.resp.SolveCards) == 0 || len(w.resp.SolveResults) == 0 || len(w.resp.ProcPoints) == 0 {
			t.Fatalf("求解没有写进度帧，或响应缺方案、卡、结果行或过程点: frames=%d", len(w.frames))
		}
		for k, p := range w.frames {
			if p.CompletedDecodes > p.TotalBudgetDecodes || k > 0 && p.CompletedDecodes <= w.frames[k-1].CompletedDecodes {
				t.Fatalf("进度帧不严格递增或越过总预算: %+v", w.frames)
			}
		}
	}
	if greedy.frames[0] != (wire.SolveProgress{CompletedDecodes: 1, TotalBudgetDecodes: 1, Stage: wire.SolveStageConstruct}) {
		t.Fatalf("贪心只做一次配置构造: %+v", greedy.frames)
	}
	s := startSolver(t)
	s.solve(1, solveRequest())
	s.expectSolved(1, greedy)
	s.solve(2, improveReq)
	s.expectSolved(2, improve)
	selfPred := solveRequest()
	selfPred.SolvePreds[1].PredOpIdx = 3
	s.solve(3, selfPred)
	s.rejection(wire.CommandSolve, 3, wire.RejectInvalidSolvePred, 1)
	s.solve(4, solveRequest())
	s.expectSolved(4, greedy)
	s.solve(5, chassisSolveRequest())
	s.expectSolved(5, chassis)
	s.write(shutdownFrame(6))
	s.expectExit(0)
}

// TestSolveRejectionsKeepServing：各类非法 CMD_SOLVE 帧（越界枚举字节、前道计数没有铺满、同一工序前道重复、前道不早于本行、工序设备
// 下标越界、日历视界越过 40180 日、授权表乱序）经真实子进程各回带拒绝码与出错行下标的拒绝帧，不写进度帧；每次拒绝之后同一进程照常
// 求解合法帧。
func TestSolveRejectionsKeepServing(t *testing.T) {
	t.Parallel()
	valid := solveInProcess(t, solveRequest())
	edit := func(f func(*wire.SolveRequest)) wire.SolveRequest {
		r := solveRequest()
		f(&r)
		return r
	}
	cases := []struct {
		name    string
		req     wire.SolveRequest
		code    wire.RejectCode
		subject uint32
	}{
		{"越界枚举字节", edit(func(r *wire.SolveRequest) { r.DispatchMode = 3 }), wire.RejectMalformedBody, 0},
		{"前道计数没有铺满", edit(func(r *wire.SolveRequest) { r.SolveOps[3].PredCount = 0 }), wire.RejectMalformedBody, 0},
		{"同一工序前道重复", edit(func(r *wire.SolveRequest) {
			r.SolveOps[3].PredCount = 2
			r.SolvePreds = []wire.SolvePredRow{{PredOpIdx: 0}, {PredOpIdx: 2}, {PredOpIdx: 2}}
		}), wire.RejectInvalidSolvePred, 2},
		{"前道不早于本行", edit(func(r *wire.SolveRequest) { r.SolvePreds[0].PredOpIdx = 3 }), wire.RejectInvalidSolvePred, 0},
		{"工序设备下标越界", edit(func(r *wire.SolveRequest) { r.SolveOps[2].MachineIdx = 2 }), wire.RejectInvalidSolveOp, 2},
		{"日历视界越过 40180 日", edit(func(r *wire.SolveRequest) { r.CalLastDay = r.CalFirstDay + 40180 }),
			wire.RejectInvalidCalendarHorizon, 0},
		{"授权表乱序", edit(func(r *wire.SolveRequest) {
			r.SolveAuthorizations[1], r.SolveAuthorizations[2] = r.SolveAuthorizations[2], r.SolveAuthorizations[1]
		}), wire.RejectInvalidSolveAuthorization, 2},
	}
	s := startSolver(t)
	seq := uint32(1)
	for _, c := range cases {
		s.solve(seq, c.req)
		s.rejection(wire.CommandSolve, seq, c.code, c.subject)
		seq++
		s.solve(seq, solveRequest())
		s.expectSolved(seq, valid)
		seq++
	}
	s.write(shutdownFrame(seq))
	s.expectExit(0)
}
