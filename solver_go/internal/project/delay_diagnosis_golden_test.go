package project

import (
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

const testDay0 = int32(20705) // 2026-09-09（同 oracle_test.go dayBase）

// delayCalRequest 构造标准单班（08:00-17:00，可调效率与视界）的 BitDeliveryVerdict|BitDelayDiagnosis 基础请求。
func delayCalRequest(firstDay, lastDay int32, effBp uint16, machines []wire.CalMachineRow, ops []wire.CalOperatorRow) wire.ProjectRequest {
	var globalDays []wire.CalGlobalDayRow
	for d := firstDay; d <= lastDay; d++ {
		globalDays = append(globalDays, wire.CalGlobalDayRow{
			Day: d, AllowNormal: true, AllowUrgent: true, EffBp: effBp, PeriodSet: 0,
		})
	}
	return wire.ProjectRequest{
		OutputMask:          wire.BitDeliveryVerdict | wire.BitDelayDiagnosis,
		MachineCount:        uint32(len(machines)),
		OperatorCount:       uint32(len(ops)),
		CalFirstDay:         firstDay,
		CalLastDay:          lastDay,
		CalDefaultPeriodSet: 0,
		CalPeriodSets:       []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:          []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 17 * 60}},
		CalGlobalDays:       globalDays,
		CalMachines:         machines,
		CalOperators:        ops,
	}
}

func activeMachines(n int) []wire.CalMachineRow {
	out := make([]wire.CalMachineRow, n)
	for i := range out {
		out[i] = wire.CalMachineRow{State: wire.CalResourceActive}
	}
	return out
}

func activeOperators(caps ...uint8) []wire.CalOperatorRow {
	out := make([]wire.CalOperatorRow, len(caps))
	for i, c := range caps {
		out[i] = wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: c}
	}
	return out
}

func sumBuckets(buckets []wire.DelayBucketRow) int64 {
	var total int64
	for _, b := range buckets {
		total += b.DurationUs
	}
	return total
}

func bucketDuration(buckets []wire.DelayBucketRow, phase wire.DelayPhase, ev uint16) int64 {
	for _, b := range buckets {
		if b.Phase == phase && b.Evidence == ev {
			return b.DurationUs
		}
	}
	return 0
}

func TestDelayDiagnosisAdmission(t *testing.T) {
	base := func() wire.ProjectRequest {
		req := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(12, 0),
		}}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0), MemberCount: 1}}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 0}}
		req.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2}}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, PredCount: 1, GateCount: 1, Role: wire.DelayRolePlanned, SegCount: 1},
		}
		req.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{{ArrangementIdx: 1}}
		req.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}
		req.DelayGates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: hm(9, 0)}}
		return req
	}

	if _, rej, ok := Run(base()); !ok {
		t.Fatalf("合法基准请求被拒: %+v", rej)
	}

	cases := []struct {
		name    string
		mutate  func(*wire.ProjectRequest)
		code    wire.RejectCode
		subject uint32
	}{
		{"来源成员计数不符", func(r *wire.ProjectRequest) { r.DelaySources[0].MemberCount = 2 }, wire.RejectMalformedBody, 0},
		{"来源成员安排越界", func(r *wire.ProjectRequest) { r.DelaySourceMembers[0].ArrangementIdx = 2 }, wire.RejectInvalidDelaySourceMember, 0},
		{"目标批次越界", func(r *wire.ProjectRequest) { r.DelayTargets[0].DlvBatchIdx = 1 }, wire.RejectInvalidDelayTarget, 0},
		{"目标来源越界", func(r *wire.ProjectRequest) { r.DelayTargets[0].SourceIdx = 1 }, wire.RejectInvalidDelayTarget, 0},
		{"目标未知缺失位", func(r *wire.ProjectRequest) { r.DelayTargets[0].Missing = 0x0100 }, wire.RejectInvalidDelayTarget, 0},
		{"目标节点计数不符", func(r *wire.ProjectRequest) { r.DelayTargets[0].NodeCount = 1 }, wire.RejectMalformedBody, 0},
		{"节点安排越界", func(r *wire.ProjectRequest) { r.DelayNodes[1].ArrangementIdx = 9 }, wire.RejectInvalidDelayNode, 1},
		{"节点角色越界", func(r *wire.ProjectRequest) { r.DelayNodes[0].Role = 9 }, wire.RejectInvalidDelayNode, 0},
		{"无工时却带正WorkUs", func(r *wire.ProjectRequest) { r.DelayNodes[0].WorkUs = 1 }, wire.RejectInvalidDelayNode, 0},
		{"有工时却带负WorkUs", func(r *wire.ProjectRequest) { r.DelayNodes[0].HasWork = true; r.DelayNodes[0].WorkUs = -1 }, wire.RejectInvalidDelayNode, 0},
		{"无首开却带FirstStartUs", func(r *wire.ProjectRequest) { r.DelayNodes[0].FirstStartUs = 1 }, wire.RejectInvalidDelayNode, 0},
		{"节点段计数不符", func(r *wire.ProjectRequest) { r.DelayNodes[1].SegCount = 2 }, wire.RejectMalformedBody, 0},
		{"节点前驱计数不符", func(r *wire.ProjectRequest) { r.DelayNodes[1].PredCount = 2 }, wire.RejectMalformedBody, 0},
		{"节点门控计数不符", func(r *wire.ProjectRequest) { r.DelayNodes[1].GateCount = 2 }, wire.RejectMalformedBody, 0},
		{"节点段安排越界", func(r *wire.ProjectRequest) { r.DelayNodeSegments[0].ArrangementIdx = 5 }, wire.RejectInvalidDelayNodeSegment, 0},
		{"门控枚举越界", func(r *wire.ProjectRequest) { r.DelayGates[0].Kind = 4 }, wire.RejectInvalidDelayGate, 0},
		{"前驱局部下标越界", func(r *wire.ProjectRequest) { r.DelayPredecessors[0].PredNodeIdx = 2 }, wire.RejectInvalidDelayPredecessor, 0},
		{"工艺自环", func(r *wire.ProjectRequest) { r.DelayPredecessors[0].PredNodeIdx = 1 }, wire.RejectCyclicDelayDependencies, 1},
		{"工艺二元环", func(r *wire.ProjectRequest) {
			r.DelayNodes[0].PredCount = 1
			r.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 1}, {PredNodeIdx: 0}}
		}, wire.RejectCyclicDelayDependencies, 0},
		{"同外协组内部环", func(r *wire.ProjectRequest) {
			r.DelayNodes[0].GroupPlusOne = 5
			r.DelayNodes[1].GroupPlusOne = 5
			r.DelayNodes[0].PredCount = 1
			r.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 1}, {PredNodeIdx: 0}}
		}, wire.RejectCyclicDelayDependencies, 0},
		{"非首批次非零偏移同外协组内部环", func(r *wire.ProjectRequest) {
			r.Arrangements = append(r.Arrangements,
				wire.ArrangementInputRow{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 2},
				wire.ArrangementInputRow{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 3},
			)
			r.DelayTargets = []wire.DelayTargetInputRow{
				{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
				{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 3},
			}
			r.DelayNodes = []wire.DelayNodeInputRow{
				{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
				{ArrangementIdx: 1, Role: wire.DelayRolePlanned},
				{ArrangementIdx: 2, PredCount: 1, GroupPlusOne: 5, Role: wire.DelayRoleExternal},
				{ArrangementIdx: 3, PredCount: 1, GroupPlusOne: 5, Role: wire.DelayRoleExternal},
			}
			r.DelayNodeSegments = nil
			r.DelayGates = nil
			r.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 2}, {PredNodeIdx: 1}}
		}, wire.RejectCyclicDelayDependencies, 2},
		{"非凸外协组收缩成环", func(r *wire.ProjectRequest) {
			r.Arrangements = append(r.Arrangements, wire.ArrangementInputRow{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 2})
			r.DelayTargets[0].NodeCount = 3
			r.DelayNodes = []wire.DelayNodeInputRow{
				{ArrangementIdx: 0, GroupPlusOne: 5, Role: wire.DelayRoleExternal},
				{ArrangementIdx: 1, PredCount: 1, Role: wire.DelayRolePlanned},
				{ArrangementIdx: 2, PredCount: 1, GroupPlusOne: 5, Role: wire.DelayRoleExternalFixed},
			}
			r.DelayNodeSegments = nil
			r.DelayGates = nil
			r.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}, {PredNodeIdx: 1}}
		}, wire.RejectCyclicDelayDependencies, 0},
	}

	for _, c := range cases {
		req := base()
		c.mutate(&req)
		_, rej, ok := Run(req)
		if ok || rej.Code != c.code || rej.SubjectIdx != c.subject {
			t.Errorf("%s: 得到 ok=%v code=%d subject=%d，期望 ok=false code=%d subject=%d",
				c.name, ok, rej.Code, rej.SubjectIdx, c.code, c.subject)
		}
	}
}

func TestDelayDiagnosisGolden(t *testing.T) {
	t.Run("跳过按期与无交期齐批_保留临界零拖期与实绩超期与未齐批", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, HasOperator: true},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueUnspecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourceCompletedActual, HasFinish: true, DeadlineUs: hm(7, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionDeferred, Source: wire.DlvSourcePlanned, DeadlineUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueInvalid, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, FinishUs: hm(10, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 4, SourceIdx: 0, NodeCount: 0, Missing: wire.DelayMissingRelease},
			{DlvBatchIdx: 5, SourceIdx: 0, NodeCount: 0},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, Role: wire.DelayRoleActual},
		}
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		if len(resp.DelayResults) != 4 {
			t.Fatalf("期望 4 条结果（跳过前 2 批），得到 %d: %+v", len(resp.DelayResults), resp.DelayResults)
		}
		r2 := resp.DelayResults[0]
		b2 := resp.DelayBuckets[:r2.BucketCount]
		if r2.TargetIdx != 2 || r2.DelayBeforeUs != 0 || r2.DelayWithinUs != 0 || sumBuckets(b2) != 2*hourUs {
			t.Fatalf("临界超期结果不符: res=%+v buckets=%+v", r2, b2)
		}
		r3 := resp.DelayResults[1]
		if r3.TargetIdx != 3 || r3.DelayBeforeUs != hourUs || r3.DelayWithinUs != 4*hourUs ||
			r3.BucketCount != 0 || r3.FocusCount != 0 || r3.TiedPathCount != 0 || r3.ProvenExplainedGapUs != 0 {
			t.Fatalf("实绩超期结果不符: %+v", r3)
		}
		r4 := resp.DelayResults[2]
		if r4.TargetIdx != 4 || r4.BucketCount != 0 || r4.Missing != wire.DelayMissingRelease {
			t.Fatalf("待料批结果不符: %+v", r4)
		}
		if resp.DelayResults[3].TargetIdx != 5 {
			t.Fatalf("交期异常结果不符: %+v", resp.DelayResults[3])
		}
	})

	t.Run("开排前已完工与视界外日历越界不炸帧且诚实标CalendarUnknown", func(t *testing.T) {
		// 日历视界 [dayStart(testDay0+1), dayStart(testDay0+2)) = [24h, 48h)
		req := delayCalRequest(testDay0, testDay0+1, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
			{StartUs: hm(34, 0), EndUs: hm(60, 0), OpIdx: 1, HasMachine: true, HasOperator: true},
			{StartUs: hm(56, 0), EndUs: hm(60, 0), OpIdx: 2, HasMachine: true, HasOperator: true},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(24, 0), FinishUs: hm(60, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(24, 0), FinishUs: hm(60, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(24, 0), FinishUs: hm(60, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(12, 0)}, {AnchorUs: hm(0, 0)}, {AnchorUs: hm(24, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 1, NodeCount: 1},
			// Target 2: Anchor=24h，间隔 [24h, 34h) 已知，计划段 [34h, 60h) 前半已知后半从 48h 起越界
			{DlvBatchIdx: 2, SourceIdx: 2, NodeCount: 1},
			// Target 3: Anchor=24h，间隔 [24h, 56h) 前半已知后半从 48h 起越界
			{DlvBatchIdx: 3, SourceIdx: 2, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 2, Role: wire.DelayRolePlanned},
		}
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("越界观察范围不应整帧拒绝: %+v", rej)
		}
		r0 := resp.DelayResults[0]
		if !r0.PreAnchorFinished || r0.DelayBeforeUs != hourUs || r0.DelayWithinUs != 0 || r0.BucketCount != 0 ||
			r0.HasCalendarUnknown || r0.FirstCalendarUnknownUs != 0 {
			t.Fatalf("开排前已完工结果不符: %+v", r0)
		}
		r1 := resp.DelayResults[1]
		b1 := resp.DelayBuckets[:r1.BucketCount]
		if r1.Missing&wire.DelayMissingCalendar == 0 || !r1.HasCalendarUnknown || r1.FirstCalendarUnknownUs != hm(0, 0) ||
			sumBuckets(b1) != 60*hourUs {
			t.Fatalf("跨视界结果应守恒 60h 且标 DelayMissingCalendar 及 FirstCalendarUnknownUs=00:00: res=%+v total=%d", r1, sumBuckets(b1))
		}
		if got := bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceCalendarUnknown); got != 24*hourUs {
			t.Fatalf("视界外前段应为 24h CalendarUnknown，得到 %s", dur(got))
		}
		if got := bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking); got != 8*hourUs {
			t.Fatalf("视界内早班前应为 8h NonWorking，得到 %s", dur(got))
		}
		if got := bucketDuration(b1, wire.DelayPhaseGap, 0); got != 2*hourUs {
			t.Fatalf("视界内班内留白应为 2h，得到 %s", dur(got))
		}
		if got := bucketDuration(b1, wire.DelayPhasePlannedWorking, 0); got != 7*hourUs {
			t.Fatalf("PlannedWorking 应为 7h，得到 %s", dur(got))
		}
		if got := bucketDuration(b1, wire.DelayPhasePlannedNonWorking, 0); got != 7*hourUs {
			t.Fatalf("PlannedNonWorking 应为 7h，得到 %s", dur(got))
		}
		if got := bucketDuration(b1, wire.DelayPhasePlannedCalendarUnknown, 0); got != 12*hourUs {
			t.Fatalf("PlannedCalendarUnknown 应为 12h，得到 %s", dur(got))
		}
		r2 := resp.DelayResults[2]
		if r2.Missing&wire.DelayMissingCalendar == 0 || !r2.HasCalendarUnknown || r2.FirstCalendarUnknownUs != hm(48, 0) {
			t.Fatalf("计划段前半已知后半越界应精确报告 FirstCalendarUnknownUs=48:00(s) 而非 34:00(lo): res=%+v", r2)
		}
		r3 := resp.DelayResults[3]
		if r3.Missing&wire.DelayMissingCalendar == 0 || !r3.HasCalendarUnknown || r3.FirstCalendarUnknownUs != hm(48, 0) {
			t.Fatalf("间隔前半已知后半越界应精确报告 FirstCalendarUnknownUs=48:00(s) 而非 24:00(lo): res=%+v", r3)
		}
	})

	t.Run("已报实绩后暂停续排_实绩前间隙归齐套门控_续排前间隙归暂停门控", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(9, 0), EndUs: hm(16, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
			{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(14, 0), FinishUs: hm(16, 0),
		}}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		req.DelayNodes = []wire.DelayNodeInputRow{{
			ArrangementIdx: 0, GateCount: 2, Role: wire.DelayRolePaused, HasWork: true, WorkUs: 2 * hourUs, SegCount: 2,
		}}
		req.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 1, IsActual: true},
			{ArrangementIdx: 2, IsActual: false},
		}
		req.DelayGates = []wire.DelayGateInputRow{
			{Kind: wire.DelayGateReady, ReleaseUs: hm(9, 0)},
			{Kind: wire.DelayGatePause, ReleaseUs: hm(14, 0)},
		}
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		if len(resp.DelayResults) != 1 {
			t.Fatalf("期望 1 条结果，得到 %d: %+v", len(resp.DelayResults), resp.DelayResults)
		}
		buckets := resp.DelayBuckets[:resp.DelayResults[0].BucketCount]
		if sumBuckets(buckets) != 8*hourUs {
			t.Fatalf("总账应守恒 8h，得到 %s: %+v", dur(sumBuckets(buckets)), buckets)
		}
		if got := bucketDuration(buckets, wire.DelayPhaseGap, wire.DelayEvidenceGateReady); got != hourUs {
			t.Fatalf("实绩段前间隙应为 1h GateReady，得到 %s: %+v", dur(got), buckets)
		}
		if got := bucketDuration(buckets, wire.DelayPhaseActualOccupied, 0); got != 2*hourUs {
			t.Fatalf("实绩段应为 2h ActualOccupied，得到 %s: %+v", dur(got), buckets)
		}
		if got := bucketDuration(buckets, wire.DelayPhaseGap, wire.DelayEvidenceGatePause); got != 3*hourUs {
			t.Fatalf("续排前间隙应为 3h GatePause，得到 %s: %+v", dur(got), buckets)
		}
		if got := bucketDuration(buckets, wire.DelayPhasePlannedWorking, 0); got != 2*hourUs {
			t.Fatalf("计划余段应为 2h PlannedWorking，得到 %s: %+v", dur(got), buckets)
		}
	})
}
