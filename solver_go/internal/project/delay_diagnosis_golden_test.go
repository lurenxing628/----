package project

import (
	"slices"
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

	t.Run("停用资源与K=0不伪装休班_正式计划归档四域联动不伪报ResourceMissing与OccupancyUnknown", func(t *testing.T) {
		const officialArchiveMissing = wire.DelayMissingCalendar | wire.DelayMissingDowntime | wire.DelayMissingCapacity | wire.DelayMissingRelease
		ops := []wire.CalOperatorRow{
			{State: wire.CalResourceInactive, MaxMachines: 1},
			{State: wire.CalResourceMissing, MaxMachines: 0},
			{State: wire.CalResourceActive, MaxMachines: 1},
		}
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(2), ops)
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 1},
			// 2: 历史正式计划归档四域联动且未传人员，M1 在 [08, 09) 占机、[09, 10) 有当前停机（不得按当前停机推断）
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 2, HasMachine: true, MachineIdx: 1, HasOperator: false},
			// 3: 同源 M1 占机 [08, 09)
			{StartUs: hm(8, 0), EndUs: hm(9, 0), OpIdx: 3, HasMachine: true, MachineIdx: 1, HasOperator: false},
			// 4: 历史正式计划归档四域联动且带在岗人员 O2，不应因缺 K 打 OccupancyUnknown
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 4, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 2},
		}
		req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 1, StartUs: hm(9, 0), EndUs: hm(10, 0), RowID: 5}}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0), MemberCount: 1}}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 3}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1, Missing: officialArchiveMissing},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 1, Missing: officialArchiveMissing},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 2, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 4, Role: wire.DelayRolePlanned},
		}
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		bOff := 0
		sliceBuckets := func(i int) []wire.DelayBucketRow {
			n := int(resp.DelayResults[i].BucketCount)
			out := resp.DelayBuckets[bOff : bOff+n]
			bOff += n
			return out
		}
		b0, b1, b2, b3 := sliceBuckets(0), sliceBuckets(1), sliceBuckets(2), sliceBuckets(3)
		if bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceResourceInactive) != 2*hourUs ||
			bucketDuration(b0, wire.DelayPhasePlannedCalendarUnknown, wire.DelayEvidenceResourceInactive) != 2*hourUs {
			t.Fatalf("停用人员应标 ResourceInactive，得到 %+v", b0)
		}
		if bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceResourceMissing) != 2*hourUs ||
			bucketDuration(b1, wire.DelayPhasePlannedCalendarUnknown, wire.DelayEvidenceResourceMissing) != 2*hourUs {
			t.Fatalf("K=0 缺失人员应标 ResourceMissing，得到 %+v", b1)
		}
		archiveGapBase := wire.DelayEvidenceGateUnknown | wire.DelayEvidenceCalendarUnknown
		for label, bk := range map[string][]wire.DelayBucketRow{"归档四域无人员": b2, "归档四域有在岗人员": b3} {
			for _, row := range bk {
				if row.Evidence&(wire.DelayEvidenceResourceMissing|wire.DelayEvidenceOccupancyUnknown|wire.DelayEvidenceMachineDowntime) != 0 {
					t.Fatalf("%s 不得伪报 ResourceMissing/OccupancyUnknown 或误用当前停机: %+v", label, bk)
				}
			}
			if bucketDuration(bk, wire.DelayPhaseGap, archiveGapBase|wire.DelayEvidenceMachineBusy) != hourUs ||
				bucketDuration(bk, wire.DelayPhaseGap, archiveGapBase) != hourUs ||
				bucketDuration(bk, wire.DelayPhasePlannedCalendarUnknown, 0) != 2*hourUs {
				t.Fatalf("%s 应保留设备占机并诚实落 PlannedCalendarUnknown: %+v", label, bk)
			}
		}
		if resp.DelayResults[2].Missing != officialArchiveMissing || resp.DelayResults[3].Missing != officialArchiveMissing ||
			!resp.DelayResults[2].HasCalendarUnknown || resp.DelayResults[2].FirstCalendarUnknownUs != hm(8, 0) ||
			!resp.DelayResults[3].HasCalendarUnknown || resp.DelayResults[3].FirstCalendarUnknownUs != hm(8, 0) {
			t.Fatalf("归档四域联动应保持 Missing 与 HasCalendarUnknown: r2=%+v r3=%+v", resp.DelayResults[2], resp.DelayResults[3])
		}
	})

	t.Run("同刻设备与人员原因各自独立焦点_成员零互串_x0裁剪与纯休班内停机零焦点", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(3), activeOperators(2, 1))
		// 安排 0: 目标任务 M0, O0(K=2) [12:00, 14:00)
		// 安排 1: 异任务1 仅占 M0 [10:00, 12:00) (machine axis only!)
		// 安排 2: 异任务2 占 O0 [08:00, 12:00) (planned)
		// 安排 3: 异任务2 占 O0 [08:00, 12:00) (actual -> 优于计划 2 入人员焦点成员)
		// 安排 4: 异任务3 占 O0 [10:00, 12:00) (planned -> [10, 12) 达 K=2 饱和)
		// 安排 5: 目标任务2 M2, O1 [08:00, 10:00)，Anchor=00:00，M2 有纯休班停机 [02:00, 06:00)
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: false},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 2, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 2, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 3, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 4, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 1},
		}
		req.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(12, 0), RowID: 99},
			{MachineIdx: 2, StartUs: hm(2, 0), EndUs: hm(6, 0), RowID: 100}, // 纯休班停机！
		}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(14, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(14, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{
			{AnchorUs: hm(8, 0), MemberCount: 5},
			{AnchorUs: hm(0, 0), MemberCount: 0},
		}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{
			{ArrangementIdx: 0, IsActual: false},
			{ArrangementIdx: 1, IsActual: false},
			{ArrangementIdx: 2, IsActual: false},
			{ArrangementIdx: 3, IsActual: true},
			{ArrangementIdx: 4, IsActual: false},
		}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 1, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRolePaused},
			{ArrangementIdx: 5, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRolePaused},
		}
		req.DelayGates = []wire.DelayGateInputRow{
			{Kind: wire.DelayGatePause, ReleaseUs: hm(12, 0)},
			{Kind: wire.DelayGatePause, ReleaseUs: hm(11, 0)},
		}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		r0, r1, r2 := resp.DelayResults[0], resp.DelayResults[1], resp.DelayResults[2]
		b0 := resp.DelayBuckets[:r0.BucketCount]
		wantFourEv := wire.DelayEvidenceGatePause | wire.DelayEvidenceMachineBusy | wire.DelayEvidenceOperatorSaturated | wire.DelayEvidenceMachineDowntime
		if got := bucketDuration(b0, wire.DelayPhaseGap, wantFourEv); got != 2*hourUs {
			t.Fatalf("Target 0 [10,12) 应并列四因=2h，得到 %+v", b0)
		}
		// Target 0：12:00 放行且三资源同时在 12:00 结束，放行前区间不声称资源阻断，只签发门控焦点！
		f0 := resp.DelayFocuses[:r0.FocusCount]
		if len(f0) != 1 || f0[0].Kind != wire.DelayFocusGate || f0[0].Evidence != wire.DelayEvidenceGatePause ||
			f0[0].StartUs != hm(8, 0) || f0[0].AtUs != hm(12, 0) || f0[0].MemberCount != 0 {
			t.Fatalf("Target 0 12:00 放行时应只签 1 条门控焦点，得到 %+v", f0)
		}

		// Target 1: 纯休班内停机 [02:00, 06:00) 在时间账占 0 微秒，绝不签发停机焦点！
		b1 := resp.DelayBuckets[r0.BucketCount : r0.BucketCount+r1.BucketCount]
		if bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking) != 8*hourUs ||
			bucketDuration(b1, wire.DelayPhasePlannedWorking, 0) != 2*hourUs {
			t.Fatalf("纯休班停机时间账不符: %+v", b1)
		}
		f1 := resp.DelayFocuses[r0.FocusCount : r0.FocusCount+r1.FocusCount]
		if len(f1) != 1 || f1[0].Kind != wire.DelayFocusFinish {
			t.Fatalf("纯休班停机绝不可签发停机焦点，应回退 Finish，得到 %+v", f1)
		}

		// Target 2: 11:00 放行对照，三资源跨越 11:00 持续到 12:00 -> 3 条独立单原因焦点起点均裁至 [11:00, 12:00) 且成员零互串！
		b2 := resp.DelayBuckets[r0.BucketCount+r1.BucketCount : r0.BucketCount+r1.BucketCount+r2.BucketCount]
		wantThreeEv := wire.DelayEvidenceMachineBusy | wire.DelayEvidenceOperatorSaturated | wire.DelayEvidenceMachineDowntime
		if bucketDuration(b2, wire.DelayPhaseGap, wantFourEv) != hourUs ||
			bucketDuration(b2, wire.DelayPhaseGap, wantThreeEv) != hourUs {
			t.Fatalf("Target 2 11:00 放行时间账不符: %+v", b2)
		}
		f2 := resp.DelayFocuses[r0.FocusCount+r1.FocusCount : r0.FocusCount+r1.FocusCount+r2.FocusCount]
		if len(f2) != 3 {
			t.Fatalf("Target 2 期望 3 条单原因独立焦点，得到 %d: %+v", len(f2), f2)
		}
		fMach, fOp, fDt := f2[0], f2[1], f2[2]
		if fMach.Kind != wire.DelayFocusMachine || fMach.Evidence != wire.DelayEvidenceMachineBusy ||
			fMach.StartUs != hm(11, 0) || fMach.AtUs != hm(12, 0) || fMach.ActiveCount != 1 || fMach.CapLimit != 1 || fMach.MemberCount != 1 {
			t.Fatalf("设备焦点起点应裁至 11:00: %+v", fMach)
		}
		if fOp.Kind != wire.DelayFocusOperator || fOp.Evidence != wire.DelayEvidenceOperatorSaturated ||
			fOp.StartUs != hm(11, 0) || fOp.AtUs != hm(12, 0) || fOp.ActiveCount != 2 || fOp.CapLimit != 2 || fOp.MemberCount != 2 {
			t.Fatalf("人员焦点起点应裁至 11:00: %+v", fOp)
		}
		if fDt.Kind != wire.DelayFocusDowntime || fDt.Evidence != wire.DelayEvidenceMachineDowntime ||
			fDt.StartUs != hm(11, 0) || fDt.AtUs != hm(12, 0) || fDt.MemberCount != 0 {
			t.Fatalf("停机焦点起点应裁至 11:00: %+v", fDt)
		}
		machMembers := resp.DelayFocusMembers[:1]
		opMembers := resp.DelayFocusMembers[1:3]
		if !slices.Equal(machMembers, []wire.DelayFocusMemberRow{{Index: 1}}) {
			t.Fatalf("设备焦点成员不应混入人员成员: %+v", machMembers)
		}
		if !slices.Equal(opMembers, []wire.DelayFocusMemberRow{{Index: 3}, {Index: 4}}) {
			t.Fatalf("人员焦点成员应仅含人员轴（实绩 3 优于计划 2）: %+v", opMembers)
		}
	})

	t.Run("NonWorking剥离跨休班包络机人停机但保留Gate_夜班停机阻断跨夜排槽签发Insufficient与Tier2停机焦点", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(34, 0), EndUs: hm(36, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
			{StartUs: hm(15, 0), EndUs: hm(34, 0), OpIdx: 1, HasMachine: true, HasOperator: true},
		}
		req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(18, 0), EndUs: hm(22, 0), RowID: 1}}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(30, 0), FinishUs: hm(36, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(15, 0), MemberCount: 2}}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 0}, {ArrangementIdx: 1}}
		req.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		req.DelayNodes = []wire.DelayNodeInputRow{{ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRolePlanned}}
		req.DelayGates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)}}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		r0 := resp.DelayResults[0]
		b0 := resp.DelayBuckets[:r0.BucketCount]
		if got := bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceGateReady|wire.DelayEvidenceMachineBusy|wire.DelayEvidenceOperatorSaturated); got != 2*hourUs {
			t.Fatalf("day0 15-17 班内桶不符: %+v", b0)
		}
		if got := bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking|wire.DelayEvidenceGateReady); got != 7*hourUs {
			t.Fatalf("day0 17-24 夜间应剥离机人停机并保留 GateReady=7h: %+v", b0)
		}
		if got := bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking); got != 8*hourUs {
			t.Fatalf("day1 00-08 凌晨应纯 NonWorking=8h: %+v", b0)
		}
		if got := bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceMachineBusy|wire.DelayEvidenceOperatorSaturated); got != 2*hourUs {
			t.Fatalf("day1 08-10 班内应为 MachineBusy|OperatorSaturated=2h: %+v", b0)
		}
		if sumBuckets(b0) != 21*hourUs {
			t.Fatalf("守恒失败: %d", sumBuckets(b0))
		}

		// 白班 08:00-18:00，14:00 放行，夜班 20:00-22:00 设备停机，6h 工序跨夜包络被停机阻断推至次日 08:00：
		// 14:00-18:00 仅 4h < 6h -> 必签发 [14:00, 20:00) InsufficientBeforeBarrier + Tier-2 [20:00, 22:00) 停机焦点，绝不误签 SufficientCapacity！
		nightReq := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		nightReq.CalPeriods = []wire.CalPeriodRow{{LowMin: 8 * 60, HighMin: 18 * 60}}
		nightReq.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(32, 0), EndUs: hm(38, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		nightReq.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(20, 0), EndUs: hm(22, 0), RowID: 2}}
		nightReq.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(30, 0), FinishUs: hm(38, 0),
		}}
		nightReq.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(14, 0)}}
		nightReq.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		nightReq.DelayNodes = []wire.DelayNodeInputRow{{
			ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 6 * hourUs,
		}}
		nightResp, nightRej, nightOk := Run(nightReq)
		if !nightOk {
			t.Fatalf("夜班停机跨夜阻断用例失败: %+v", nightRej)
		}
		if len(nightResp.DelayProofs) != 1 ||
			nightResp.DelayProofs[0].Kind != wire.DelayProofInsufficientBeforeBarrier ||
			nightResp.DelayProofs[0].StartUs != hm(14, 0) || nightResp.DelayProofs[0].EndUs != hm(20, 0) ||
			nightResp.DelayProofs[0].BarrierMask != wire.DelayEvidenceMachineDowntime {
			t.Fatalf("夜班停机阻断跨夜排槽应签发 [14:00, 20:00) InsufficientBeforeBarrier 且绝不误签 SufficientCapacity，得到 %+v", nightResp.DelayProofs)
		}
		if nightResp.DelayResults[0].ProvenExplainedGapUs != 4*hourUs {
			t.Fatalf("跨休班证明 [14:00, 20:00) 有效班内工时应为 4h（绝不误算 6h），得到 %s", dur(nightResp.DelayResults[0].ProvenExplainedGapUs))
		}
		if len(nightResp.DelayFocuses) != 1 ||
			nightResp.DelayFocuses[0].Kind != wire.DelayFocusDowntime ||
			nightResp.DelayFocuses[0].StartUs != hm(20, 0) || nightResp.DelayFocuses[0].AtUs != hm(22, 0) ||
			nightResp.DelayFocuses[0].Evidence != wire.DelayEvidenceMachineDowntime || nightResp.DelayFocuses[0].MemberCount != 0 {
			t.Fatalf("夜班停机阻断应回退原始障碍签发 Tier-2 [20:00, 22:00) 停机焦点，得到 %+v", nightResp.DelayFocuses)
		}
	})

	t.Run("ForwardBounded跨效率容量不足证明与严禁拿curStart当障碍", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+3, 5000, activeMachines(2), activeOperators(1, 1))
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(14, 0), EndUs: hm(17, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(14, 0), EndUs: hm(17, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(11, 0), EndUs: hm(15, 0), OpIdx: 2, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
			{StartUs: hm(14, 0), EndUs: hm(15, 0), OpIdx: 3, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
		}
		req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(12, 0), EndUs: hm(14, 0), RowID: 7}}
		for i := 0; i < 4; i++ {
			req.DlvBatches = append(req.DlvBatches, wire.DlvBatchInputRow{
				Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
				Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: req.Arrangements[i].EndUs,
			})
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
			{ArrangementIdx: 1, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 2 * hourUs},
			{ArrangementIdx: 2, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
			{ArrangementIdx: 3, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 1 * hourUs},
		}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		pOff := 0
		p0 := resp.DelayProofs[pOff : pOff+int(resp.DelayResults[0].ProofCount)]
		pOff += len(p0)
		p1 := resp.DelayProofs[pOff : pOff+int(resp.DelayResults[1].ProofCount)]
		pOff += len(p1)
		p2 := resp.DelayProofs[pOff : pOff+int(resp.DelayResults[2].ProofCount)]
		pOff += len(p2)
		p3 := resp.DelayProofs[pOff : pOff+int(resp.DelayResults[3].ProofCount)]

		if len(p0) != 1 || p0[0].Kind != wire.DelayProofInsufficientBeforeBarrier || p0[0].BarrierMask != wire.DelayEvidenceMachineDowntime || p0[0].StartUs != hm(8, 0) || p0[0].EndUs != hm(12, 0) {
			t.Fatalf("批次 0 应签发停机前工时不足证明，得到 %+v", p0)
		}
		if len(p1) != 1 || p1[0].Kind != wire.DelayProofSufficientCapacity || p1[0].BarrierMask != wire.DelayEvidenceMachineDowntime {
			t.Fatalf("批次 1 应签发停机前工时充足证明，得到 %+v", p1)
		}
		if len(p2) != 0 {
			t.Fatalf("批次 2 无真实硬障碍绝不可拿 curStart 签发证明，得到 %+v", p2)
		}
		if len(p3) != 1 || p3[0].Kind != wire.DelayProofSufficientCapacity || p3[0].BarrierMask != 0 {
			t.Fatalf("批次 3 应签发无障碍工时充足证明，得到 %+v", p3)
		}
	})

	t.Run("暂停实绩段不计暂停等待_余段正常签发障碍前工时不足证明", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		// 暂停工序：实绩段 [08:00, 10:00) + 余段 [14:00, 18:00)，暂停释放 10:00，余段前 [13:00, 14:00) 停机，WorkUs=4h
		// 自由段 [10:00, 13:00) 仅 3h < 4h -> 必签发 InsufficientBeforeBarrier！且 [00:00, 08:00) 绝不可计入 GatePause！
		req.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(18, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(14, 0), EndUs: hm(18, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 批次 1：同结构但暂停释放 11:00 -> [10:00, 11:00) 计 GatePause，[11:00, 13:00) 撞 [13:00, 14:00) 停机
			{StartUs: hm(8, 0), EndUs: hm(18, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(14, 0), EndUs: hm(18, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 0, StartUs: hm(13, 0), EndUs: hm(14, 0), RowID: 12}}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(18, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(18, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRolePaused, HasWork: true, WorkUs: 4 * hourUs, SegCount: 2},
			{ArrangementIdx: 3, GateCount: 1, Role: wire.DelayRolePaused, HasWork: true, WorkUs: 4 * hourUs, SegCount: 2},
		}
		req.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 1, IsActual: true},
			{ArrangementIdx: 2, IsActual: false},
			{ArrangementIdx: 4, IsActual: true},
			{ArrangementIdx: 5, IsActual: false},
		}
		req.DelayGates = []wire.DelayGateInputRow{
			{Kind: wire.DelayGatePause, ReleaseUs: hm(10, 0)},
			{Kind: wire.DelayGatePause, ReleaseUs: hm(11, 0)},
		}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		r0, r1 := resp.DelayResults[0], resp.DelayResults[1]
		b0 := resp.DelayBuckets[:r0.BucketCount]
		b1 := resp.DelayBuckets[r0.BucketCount : r0.BucketCount+r1.BucketCount]

		// 批次 0：00-08 纯 NonWorking（绝无 GatePause！），08-10 Actual，10-13 Gap(0)，13-14 Downtime，14-17 Working，17-18 NonWorking
		for _, bk := range b0 {
			if bk.Evidence&wire.DelayEvidenceGatePause != 0 {
				t.Fatalf("暂停释放 10:00 的批次 0 不应在任何区间计 GatePause（尤其 00-08 实绩段前）: %+v", b0)
			}
		}
		if bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking) != 8*hourUs ||
			bucketDuration(b0, wire.DelayPhaseActualOccupied, 0) != 2*hourUs ||
			bucketDuration(b0, wire.DelayPhaseGap, 0) != 3*hourUs ||
			bucketDuration(b0, wire.DelayPhaseGap, wire.DelayEvidenceMachineDowntime) != hourUs ||
			bucketDuration(b0, wire.DelayPhasePlannedWorking, 0) != 3*hourUs ||
			bucketDuration(b0, wire.DelayPhasePlannedNonWorking, 0) != hourUs {
			t.Fatalf("批次 0 暂停分段账本不符: %+v", b0)
		}
		p0 := resp.DelayProofs[:r0.ProofCount]
		if len(p0) != 1 || p0[0].Kind != wire.DelayProofInsufficientBeforeBarrier ||
			p0[0].StartUs != hm(10, 0) || p0[0].EndUs != hm(13, 0) || p0[0].BarrierMask != wire.DelayEvidenceMachineDowntime {
			t.Fatalf("暂停余段 [10,13) 撞 13-14 停机应签发 InsufficientBeforeBarrier，得到 %+v", p0)
		}
		// Tier-1 与 Tier-2 同落停机 [13, 14) 必去重为 1 条焦点
		if r0.FocusCount != 1 || resp.DelayFocuses[0].Kind != wire.DelayFocusDowntime ||
			resp.DelayFocuses[0].StartUs != hm(13, 0) || resp.DelayFocuses[0].AtUs != hm(14, 0) {
			t.Fatalf("批次 0 Tier-1/Tier-2 同停机应去重为 1 条停机焦点，得到 %+v", resp.DelayFocuses[:r0.FocusCount])
		}
		// 批次 1：GatePause 仅在余段前 [10:00, 11:00) 计 1h，绝不污染 [00:00, 08:00)！
		if bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking) != 8*hourUs ||
			bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceGatePause) != hourUs ||
			bucketDuration(b1, wire.DelayPhaseGap, 0) != 2*hourUs {
			t.Fatalf("批次 1 暂停释放 11:00 账本不符: %+v", b1)
		}
		p1 := resp.DelayProofs[r0.ProofCount : r0.ProofCount+r1.ProofCount]
		if len(p1) != 1 || p1[0].StartUs != hm(11, 0) || p1[0].EndUs != hm(13, 0) {
			t.Fatalf("批次 1 余段容量证明起点应推进到暂停释放 11:00，得到 %+v", p1)
		}
	})

	t.Run("合并外协含Actual只计一次_双串联菱形TiedPathCount为4_零时长串联为1_局部倒置入Unresolved", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req.Arrangements = []wire.ArrangementInputRow{
			// 0, 1, 2: 同合并外协组 GroupPlusOne=5（含 1 道 DelayRoleExternalActual + 2 道 ExternalFixed 派生）均占 [08:00, 12:00)
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 1},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 2},
			// 3: 多段续占任务 [12:00, 16:00)，段 4 实绩 [12:00, 13:00)，段 5 续占 [14:00, 16:00)
			{StartUs: hm(12, 0), EndUs: hm(16, 0), OpIdx: 3, HasMachine: true, HasOperator: true},
			{StartUs: hm(12, 0), EndUs: hm(13, 0), OpIdx: 3, HasMachine: true, HasOperator: true},
			{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 3, HasMachine: true, HasOperator: true},
			// 6..12: 双串联菱形 S(08-09) -> {A1,A2}(09-10) -> M(10-11) -> {B1,B2}(11-12) -> T(12-13)
			{StartUs: hm(8, 0), EndUs: hm(9, 0), OpIdx: 6, HasMachine: true, HasOperator: true},
			{StartUs: hm(9, 0), EndUs: hm(10, 0), OpIdx: 7, HasMachine: true, HasOperator: true},
			{StartUs: hm(9, 0), EndUs: hm(10, 0), OpIdx: 8, HasMachine: true, HasOperator: true},
			{StartUs: hm(10, 0), EndUs: hm(11, 0), OpIdx: 9, HasMachine: true, HasOperator: true},
			{StartUs: hm(11, 0), EndUs: hm(12, 0), OpIdx: 10, HasMachine: true, HasOperator: true},
			{StartUs: hm(11, 0), EndUs: hm(12, 0), OpIdx: 11, HasMachine: true, HasOperator: true},
			{StartUs: hm(12, 0), EndUs: hm(13, 0), OpIdx: 12, HasMachine: true, HasOperator: true},
			// 13, 14: 零时长串联 A(08-10) -> B(10-10)
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 13, HasMachine: true, HasOperator: true},
			{StartUs: hm(10, 0), EndUs: hm(10, 0), OpIdx: 14, HasMachine: true, HasOperator: true},
			// 15, 16, 17: 局部倒置 pred(08-12)->cur(10-14) + 并列末端(10-14)
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 15, HasMachine: true, HasOperator: true},
			{StartUs: hm(10, 0), EndUs: hm(14, 0), OpIdx: 16, HasMachine: true, HasOperator: true},
			{StartUs: hm(10, 0), EndUs: hm(14, 0), OpIdx: 17, HasMachine: true, HasOperator: true},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(16, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(13, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(10, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(14, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 4},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 7},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 2},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 3},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			// Target 0: 外协组 5 (ExternalActual -> ExternalFixed -> ExternalFixed) -> 多段续占 3
			{ArrangementIdx: 0, GroupPlusOne: 5, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 1, PredCount: 1, GroupPlusOne: 5, Role: wire.DelayRoleExternalFixed},
			{ArrangementIdx: 2, PredCount: 1, GroupPlusOne: 5, Role: wire.DelayRoleExternalFixed},
			{ArrangementIdx: 3, PredCount: 1, Role: wire.DelayRoleContinuation, SegCount: 2},
			// Target 1: 双串联菱形
			{ArrangementIdx: 6, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 7, PredCount: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 8, PredCount: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 9, PredCount: 2, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 10, PredCount: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 11, PredCount: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 12, PredCount: 2, Role: wire.DelayRolePlanned},
			// Target 2: 零时长串联 A(08-10) -> B(10-10)
			{ArrangementIdx: 13, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 14, PredCount: 1, Role: wire.DelayRolePlanned},
			// Target 3: 局部倒置 + 并列末端
			{ArrangementIdx: 15, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 16, PredCount: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 17, Role: wire.DelayRolePlanned},
		}
		req.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 4, IsActual: true},
			{ArrangementIdx: 5, IsActual: false},
		}
		req.DelayPredecessors = []wire.DelayPredecessorInputRow{
			// Target 0
			{PredNodeIdx: 0}, {PredNodeIdx: 1}, {PredNodeIdx: 2},
			// Target 1
			{PredNodeIdx: 0}, {PredNodeIdx: 0},
			{PredNodeIdx: 1}, {PredNodeIdx: 2},
			{PredNodeIdx: 3}, {PredNodeIdx: 3},
			{PredNodeIdx: 4}, {PredNodeIdx: 5},
			// Target 2
			{PredNodeIdx: 0},
			// Target 3
			{PredNodeIdx: 0},
		}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		r0, r1, r2, r3 := resp.DelayResults[0], resp.DelayResults[1], resp.DelayResults[2], resp.DelayResults[3]
		b0 := resp.DelayBuckets[:r0.BucketCount]
		if r0.TiedPathCount != 1 || sumBuckets(b0) != 8*hourUs {
			t.Fatalf("合并外协组 TiedPathCount 应为 1 且守恒 8h: res=%+v buckets=%+v", r0, b0)
		}
		if bucketDuration(b0, wire.DelayPhaseExternalCycle, 0) != 4*hourUs ||
			bucketDuration(b0, wire.DelayPhaseActualOccupied, 0) != hourUs ||
			bucketDuration(b0, wire.DelayPhaseGap, 0) != hourUs ||
			bucketDuration(b0, wire.DelayPhaseContinuation, 0) != 2*hourUs ||
			bucketDuration(b0, wire.DelayPhaseUnresolved, 0) != 0 {
			t.Fatalf("合并外协含 Actual 周期应只计 1 次且零 Unresolved: %+v", b0)
		}
		f0 := resp.DelayFocuses[0]
		if r0.FocusCount != 1 || f0.Kind != wire.DelayFocusProcess || f0.NodeIdx != 3 || f0.ArrangementIdx != 3 ||
			f0.StartUs != hm(8, 0) || f0.AtUs != hm(12, 0) || f0.MemberCount != 1 ||
			len(resp.DelayFocusMembers) < 1 || resp.DelayFocusMembers[0].Index != 0 {
			t.Fatalf("Target 0 工艺前驱焦点不符: focus=%+v members=%+v", f0, resp.DelayFocusMembers)
		}
		if r1.TiedPathCount != 4 {
			t.Fatalf("双串联菱形 TiedPathCount 期望 4，得到 %d", r1.TiedPathCount)
		}
		if r2.TiedPathCount != 1 {
			t.Fatalf("零时长串联 A(end=10)->B(10..10) TiedPathCount 期望 1，得到 %d", r2.TiedPathCount)
		}
		b3Off := r0.BucketCount + r1.BucketCount + r2.BucketCount
		b3 := resp.DelayBuckets[b3Off : b3Off+r3.BucketCount]
		if r3.TiedPathCount != 2 || bucketDuration(b3, wire.DelayPhaseUnresolved, 0) != 2*hourUs ||
			bucketDuration(b3, wire.DelayPhasePlannedWorking, 0) != 4*hourUs {
			t.Fatalf("局部倒置与并列末端结果不符: res=%+v buckets=%+v", r3, b3)
		}
	})

	t.Run("超16名共占成员上限与HasFirstStart未证执行段", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(2))
		req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
			StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 0, HasMachine: true, HasOperator: true,
		})
		req.DelaySourceMembers = append(req.DelaySourceMembers, wire.DelaySourceMemberInputRow{ArrangementIdx: 0})
		for i := 1; i <= 18; i++ {
			req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
				StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: uint32(i), HasOperator: true, OperatorIdx: 0,
			})
			req.DelaySourceMembers = append(req.DelaySourceMembers, wire.DelaySourceMemberInputRow{ArrangementIdx: uint32(i)})
		}
		req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
			StartUs: hm(11, 0), EndUs: hm(12, 0), OpIdx: 19, HasMachine: true, HasOperator: true,
		})
		// 安排 20: 续占工序 HasFirstStart=true 且 FirstStartUs == segStart (10:00)，紧接 O0 满载 [08,10)，保留满载账与无缺执行、不签资源焦点而回退 Finish
		req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
			StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 20, HasMachine: true, HasOperator: true,
		})
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0), MemberCount: 19}}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(12, 0)},
		}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 19, Role: wire.DelayRoleContinuation, HasFirstStart: true, FirstStartUs: hm(9, 0)},
			{ArrangementIdx: 20, Role: wire.DelayRoleContinuation, HasFirstStart: true, FirstStartUs: hm(10, 0)},
		}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		f0 := resp.DelayFocuses[0]
		if f0.ActiveCount != 18 || f0.CapLimit != 2 || f0.MemberCount != 16 {
			t.Fatalf("18 共占应报 ActiveCount=18 CapLimit=2 MemberCount=16，得到 %+v", f0)
		}
		r1 := resp.DelayResults[1]
		b1 := resp.DelayBuckets[resp.DelayResults[0].BucketCount : resp.DelayResults[0].BucketCount+r1.BucketCount]
		if r1.Missing&wire.DelayMissingExecution == 0 || bucketDuration(b1, wire.DelayPhaseUnresolved, 0) != 2*hourUs {
			t.Fatalf("HasFirstStart 缺实绩段应入 Unresolved=2h 并标 DelayMissingExecution: res=%+v buckets=%+v", r1, b1)
		}
		r2 := resp.DelayResults[2]
		b2Off := resp.DelayResults[0].BucketCount + r1.BucketCount
		b2 := resp.DelayBuckets[b2Off : b2Off+r2.BucketCount]
		f2Off := resp.DelayResults[0].FocusCount + r1.FocusCount
		f2 := resp.DelayFocuses[f2Off : f2Off+r2.FocusCount]
		if r2.Missing&wire.DelayMissingExecution != 0 ||
			bucketDuration(b2, wire.DelayPhaseGap, wire.DelayEvidenceOperatorSaturated) != 2*hourUs ||
			len(f2) != 1 || f2[0].Kind != wire.DelayFocusFinish {
			t.Fatalf("在制续占应保留人员满载账与无缺执行，不签资源阻断焦点而回退 Finish: res=%+v buckets=%+v focuses=%+v", r2, b2, f2)
		}
	})

	t.Run("Tier2占机焦点为真实障碍区间10到12而非自由段08到10_点工序不误标缺日历", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(2), activeOperators(2, 1))
		req.Arrangements = []wire.ArrangementInputRow{
			// 0..4: 并列前驱 0/1(end=10), 2(end=9), 3(end=8:30) -> 4(10-12)
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(9, 0), OpIdx: 2, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(8, 30), OpIdx: 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 4, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 5: 计划角色无人员（缺 K 未设 -> 应标 ResourceMissing）；6: 续占角色无人员（不应标 ResourceMissing）
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 5, HasMachine: true, MachineIdx: 0, HasOperator: false},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 6, HasMachine: true, MachineIdx: 0, HasOperator: false},
			// 7: 08-10 自由段 + 10-12 占机(成员 arrIdx=8) + 12-14 停机，工序 [14:00, 16:00) WorkUs=3h
			{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 7, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 8, HasMachine: true, MachineIdx: 1, HasOperator: false},
		}
		req.Downtimes = []wire.DowntimeInputRow{{MachineIdx: 1, StartUs: hm(12, 0), EndUs: hm(14, 0), RowID: 10}}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(16, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0), MemberCount: 1}}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 8}}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 5},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 2, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 3, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 4, PredCount: 4, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 5, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 6, Role: wire.DelayRoleContinuation},
			{ArrangementIdx: 7, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
		}
		req.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}, {PredNodeIdx: 1}, {PredNodeIdx: 2}, {PredNodeIdx: 3}}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		r0 := resp.DelayResults[0]
		if r0.TiedPathCount != 2 {
			t.Fatalf("并列前驱计数不符: res=%+v", r0)
		}
		bOff := int(r0.BucketCount)
		b1 := resp.DelayBuckets[bOff : bOff+int(resp.DelayResults[1].BucketCount)]
		bOff += len(b1)
		b2 := resp.DelayBuckets[bOff : bOff+int(resp.DelayResults[2].BucketCount)]
		if bucketDuration(b1, wire.DelayPhaseGap, wire.DelayEvidenceResourceMissing) != 2*hourUs {
			t.Fatalf("Planned 无人员应标 ResourceMissing: %+v", b1)
		}
		if bucketDuration(b2, wire.DelayPhaseGap, 0) != 2*hourUs {
			t.Fatalf("Continuation 无人员不应标 ResourceMissing: %+v", b2)
		}

		// Target 3: Proof=[08,10) 自由段；Tier-1 停机焦点=[12,14)；Tier-2 占机焦点必为真实障碍 [10,12) 且成员=[8]！
		r3 := resp.DelayResults[3]
		if r3.ProofCount != 1 {
			t.Fatalf("Target 3 应含 1 条容量不足证明: %+v", resp.DelayProofs)
		}
		p3 := resp.DelayProofs[len(resp.DelayProofs)-1]
		if p3.Kind != wire.DelayProofInsufficientBeforeBarrier || p3.StartUs != hm(8, 0) || p3.EndUs != hm(10, 0) || p3.BarrierMask != wire.DelayEvidenceMachineBusy {
			t.Fatalf("Target 3 容量证明应表达自由段 [08,10): %+v", p3)
		}
		if r3.FocusCount != 2 {
			t.Fatalf("Target 3 应含 2 条焦点，得到 %d: %+v", r3.FocusCount, resp.DelayFocuses)
		}
		fOff := int(resp.DelayResults[0].FocusCount + resp.DelayResults[1].FocusCount + resp.DelayResults[2].FocusCount)
		fTier1, fTier2 := resp.DelayFocuses[fOff], resp.DelayFocuses[fOff+1]
		if fTier1.Kind != wire.DelayFocusDowntime || fTier1.StartUs != hm(12, 0) || fTier1.AtUs != hm(14, 0) || fTier1.MemberCount != 0 {
			t.Fatalf("Tier-1 停机焦点不符: %+v", fTier1)
		}
		if fTier2.Kind != wire.DelayFocusMachine || fTier2.StartUs != hm(10, 0) || fTier2.AtUs != hm(12, 0) ||
			fTier2.Evidence != wire.DelayEvidenceMachineBusy || fTier2.ActiveCount != 1 || fTier2.CapLimit != 1 || fTier2.MemberCount != 1 {
			t.Fatalf("Tier-2 占机焦点区间必为真实障碍 [10,12) 而非 [08,10): %+v", fTier2)
		}
		mLast := resp.DelayFocusMembers[len(resp.DelayFocusMembers)-1]
		if mLast.Index != 8 {
			t.Fatalf("Tier-2 占机成员应为 ArrangementIdx=8，得到 %+v", mLast)
		}

		// CalUnread 下 0 时长 Planned 点工序紧接 Actual 工序：0 时长 Planned 段不得误触发 DelayMissingCalendar
		ptReq := wire.ProjectRequest{
			OutputMask:    wire.BitDeliveryVerdict | wire.BitDelayDiagnosis,
			MachineCount:  1,
			OperatorCount: 1,
			CalUnread:     true,
			CalMachines:   activeMachines(1),
			CalOperators:  activeOperators(1),
			Arrangements: []wire.ArrangementInputRow{
				{StartUs: hm(8, 0), EndUs: hm(8, 0), OpIdx: 0, HasMachine: true, HasOperator: true},
				{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 1, HasMachine: true, HasOperator: true},
			},
			DlvBatches: []wire.DlvBatchInputRow{{
				Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
				Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(9, 0), FinishUs: hm(10, 0),
			}},
			DelaySources:      []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}},
			DelayTargets:      []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2}},
			DelayNodes:        []wire.DelayNodeInputRow{{ArrangementIdx: 0, Role: wire.DelayRolePlanned}, {ArrangementIdx: 1, PredCount: 1, Role: wire.DelayRoleActual}},
			DelayPredecessors: []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}},
		}
		ptResp, ptRej, ptOk := Run(ptReq)
		if !ptOk {
			t.Fatalf("点工序请求失败: %+v", ptRej)
		}
		if ptResp.DelayResults[0].Missing&wire.DelayMissingCalendar != 0 ||
			ptResp.DelayResults[0].HasCalendarUnknown ||
			ptResp.DelayResults[0].FirstCalendarUnknownUs != 0 {
			t.Fatalf("0 时长 Planned 点段不应触发 DelayMissingCalendar/HasCalendarUnknown: %+v", ptResp.DelayResults[0])
		}

		// 外协工序（无班次日历上下文）门控恰好释放于开工时刻 vs 早于开工时刻：前者签发 Gate 焦点，后者回退 Finish
		extReq := wire.ProjectRequest{
			OutputMask: wire.BitDeliveryVerdict | wire.BitDelayDiagnosis,
			CalUnread:  true,
			Arrangements: []wire.ArrangementInputRow{
				{StartUs: hm(12, 0), EndUs: hm(16, 0), OpIdx: 0},
				{StartUs: hm(12, 0), EndUs: hm(16, 0), OpIdx: 1},
			},
			DlvBatches: []wire.DlvBatchInputRow{
				{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(14, 0), FinishUs: hm(16, 0)},
				{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(14, 0), FinishUs: hm(16, 0)},
			},
			DelaySources: []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}},
			DelayTargets: []wire.DelayTargetInputRow{
				{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
				{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			},
			DelayNodes: []wire.DelayNodeInputRow{
				{ArrangementIdx: 0, GateCount: 2, Role: wire.DelayRoleExternal},
				{ArrangementIdx: 1, GateCount: 1, Role: wire.DelayRoleExternal},
			},
			DelayGates: []wire.DelayGateInputRow{
				{Kind: wire.DelayGateMaterial, ReleaseUs: hm(12, 0)},
				{Kind: wire.DelayGateFixed, ReleaseUs: hm(12, 0)},
				{Kind: wire.DelayGateMaterial, ReleaseUs: hm(10, 0)},
			},
		}
		extResp, extRej, extOk := Run(extReq)
		if !extOk {
			t.Fatalf("外协门控请求失败: %+v", extRej)
		}
		if extResp.DelayResults[0].FocusCount != 2 ||
			extResp.DelayFocuses[0].Kind != wire.DelayFocusGate || extResp.DelayFocuses[0].Evidence != wire.DelayEvidenceGateMaterial || extResp.DelayFocuses[0].AtUs != hm(12, 0) ||
			extResp.DelayFocuses[1].Kind != wire.DelayFocusGate || extResp.DelayFocuses[1].Evidence != wire.DelayEvidenceGateFixed || extResp.DelayFocuses[1].AtUs != hm(12, 0) {
			t.Fatalf("外协紧接开工双门控应分别签发 GateMaterial 与 GateFixed 独立焦点: %+v", extResp.DelayFocuses[:extResp.DelayResults[0].FocusCount])
		}
		fExt1 := extResp.DelayFocuses[extResp.DelayResults[0].FocusCount:]
		if extResp.DelayResults[1].FocusCount != 1 || fExt1[0].Kind != wire.DelayFocusFinish {
			t.Fatalf("外协早于开工门控（无日历）应回退 Finish 焦点: %+v", fExt1)
		}
	})

	t.Run("R2源头根治_转机焦点分段定位与原门控时刻_零时长余段不连坐_续占单计划段_单道外协实绩", func(t *testing.T) {
		// ① 暂停转机 M2/O2 实绩 09-11（M2 在 08-09 停机）+ 余段 M1/O1 次日 08-10（齐套日次日 00:00）
		req1 := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(2), activeOperators(1, 1))
		// M0=M1, M1=M2; O0=O1, O1=O2
		req1.Arrangements = []wire.ArrangementInputRow{
			// 0: 节点主安排（余段资源 M1/O1）
			{StartUs: hm(9, 0), EndUs: hm(34, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1: 历史实绩段 M2/O2 [09:00, 11:00)
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 0, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
			// 2: 计划余段 M1/O1 次日 [08:00, 10:00)
			{StartUs: hm(32, 0), EndUs: hm(34, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req1.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 1, StartUs: hm(8, 0), EndUs: hm(9, 0), RowID: 1},
		}
		req1.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(34, 0),
		}}
		req1.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req1.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		req1.DelayNodes = []wire.DelayNodeInputRow{{
			ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRolePaused, HasWork: true, WorkUs: 2 * hourUs, SegCount: 2,
		}}
		req1.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 1, IsActual: true},
			{ArrangementIdx: 2, IsActual: false},
		}
		req1.DelayGates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)}}

		resp1, rej1, ok1 := Run(req1)
		if !ok1 {
			t.Fatalf("转机用例失败: %+v", rej1)
		}
		if sumBuckets(resp1.DelayBuckets) != 26*hourUs {
			t.Fatalf("转机时间账守恒失败: got=%d want=%d", sumBuckets(resp1.DelayBuckets), 26*hourUs)
		}
		if got := bucketDuration(resp1.DelayBuckets, wire.DelayPhaseGap, wire.DelayEvidenceGateReady|wire.DelayEvidenceMachineDowntime); got != hourUs {
			t.Fatalf("历史实绩段前 M2 [08:00, 09:00) 停机应保留客观并列时间账 1h，得到 %+v", resp1.DelayBuckets)
		}
		if len(resp1.DelayFocuses) != 1 {
			t.Fatalf("历史实绩段前停机不得签发焦点，应只签 1 条计划余段真实齐套焦点，得到 %+v", resp1.DelayFocuses)
		}
		fGate := resp1.DelayFocuses[0]
		if fGate.Kind != wire.DelayFocusGate || fGate.Evidence != wire.DelayEvidenceGateReady ||
			fGate.AtUs != hm(24, 0) || fGate.ArrangementIdx != 2 {
			t.Fatalf("真齐套焦点不符: %+v", fGate)
		}

		// ② 08-10 实绩 + [13:00, 13:00] 零时长余段点事件（前有 12-13 停机）+ 后序正工时工序（前有 15-16 停机）
		req2 := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req2.Arrangements = []wire.ArrangementInputRow{
			// 0: 节点 0 主安排（包络 [08:00, 13:00)）
			{StartUs: hm(8, 0), EndUs: hm(13, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1: 节点 0 实绩段 [08:00, 10:00)
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 2: 节点 0 零时长余段点事件 [13:00, 13:00)
			{StartUs: hm(13, 0), EndUs: hm(13, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 3: 节点 1 正工时后续工序 [16:00, 17:00)（WorkUs=3h，自由段 13-15 仅 2h < 3h 撞 15-16 停机）
			{StartUs: hm(16, 0), EndUs: hm(17, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req2.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(12, 0), EndUs: hm(13, 0), RowID: 1},
			{MachineIdx: 0, StartUs: hm(15, 0), EndUs: hm(16, 0), RowID: 2},
		}
		req2.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(14, 0), FinishUs: hm(17, 0),
		}}
		req2.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req2.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2}}
		req2.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePaused, HasWork: true, WorkUs: 0, SegCount: 2},
			{ArrangementIdx: 3, PredCount: 1, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
		}
		req2.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 1, IsActual: true},
			{ArrangementIdx: 2, IsActual: false},
		}
		req2.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}

		resp2, rej2, ok2 := Run(req2)
		if !ok2 {
			t.Fatalf("零时长余段用例失败: %+v", rej2)
		}
		if bucketDuration(resp2.DelayBuckets, wire.DelayPhaseActualOccupied, 0) != 2*hourUs ||
			bucketDuration(resp2.DelayBuckets, wire.DelayPhaseGap, 0) != 4*hourUs ||
			bucketDuration(resp2.DelayBuckets, wire.DelayPhaseGap, wire.DelayEvidenceMachineDowntime) != 2*hourUs ||
			bucketDuration(resp2.DelayBuckets, wire.DelayPhasePlannedWorking, 0) != hourUs ||
			bucketDuration(resp2.DelayBuckets, wire.DelayPhaseUnresolved, 0) != 0 {
			t.Fatalf("08-10 实绩 + [13,13] 零时长余段账本不符，得到 %+v", resp2.DelayBuckets)
		}
		if len(resp2.DelayFocuses) != 1 ||
			resp2.DelayFocuses[0].NodeIdx != 1 ||
			resp2.DelayFocuses[0].Kind != wire.DelayFocusDowntime ||
			resp2.DelayFocuses[0].StartUs != hm(15, 0) || resp2.DelayFocuses[0].AtUs != hm(16, 0) {
			t.Fatalf("零时长点余段前 [12,13) 停机不得签发焦点，应仅保留正工时节点 1 的 [15,16) 停机焦点，得到 %+v", resp2.DelayFocuses)
		}
		if len(resp2.DelayProofs) != 1 ||
			resp2.DelayProofs[0].NodeIdx != 1 ||
			resp2.DelayProofs[0].Kind != wire.DelayProofInsufficientBeforeBarrier ||
			resp2.DelayProofs[0].StartUs != hm(13, 0) || resp2.DelayProofs[0].EndUs != hm(15, 0) ||
			resp2.DelayProofs[0].BarrierMask != wire.DelayEvidenceMachineDowntime ||
			resp2.DelayResults[0].ProvenExplainedGapUs != 2*hourUs {
			t.Fatalf("正工时节点 1 必须正常签发 InsufficientBeforeBarrier 且核销 2h: proofs=%+v res=%+v", resp2.DelayProofs, resp2.DelayResults[0])
		}

		// ③ SegCount == 1（无实绩段）的续占/未证在制/计划对照（FirstStartUs=08:00 < segStart=09:00）
		req3 := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req3.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 2, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req3.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(11, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(11, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(11, 0)},
		}
		req3.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req3.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 1},
		}
		req3.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRoleContinuation, HasFirstStart: true, FirstStartUs: hm(8, 0), SegCount: 1},
			{ArrangementIdx: 1, Role: wire.DelayRoleWipUnproven, HasFirstStart: true, FirstStartUs: hm(8, 0), SegCount: 1},
			{ArrangementIdx: 2, Role: wire.DelayRolePlanned, HasFirstStart: true, FirstStartUs: hm(8, 0), SegCount: 1},
		}
		req3.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 0, IsActual: false},
			{ArrangementIdx: 1, IsActual: false},
			{ArrangementIdx: 2, IsActual: false},
		}

		resp3, rej3, ok3 := Run(req3)
		if !ok3 {
			t.Fatalf("续占单计划段用例失败: %+v", rej3)
		}
		b3Off := 0
		b3Cont := resp3.DelayBuckets[b3Off : b3Off+int(resp3.DelayResults[0].BucketCount)]
		b3Off += len(b3Cont)
		b3Wip := resp3.DelayBuckets[b3Off : b3Off+int(resp3.DelayResults[1].BucketCount)]
		b3Off += len(b3Wip)
		b3Plan := resp3.DelayBuckets[b3Off : b3Off+int(resp3.DelayResults[2].BucketCount)]
		if resp3.DelayResults[0].Missing&wire.DelayMissingExecution == 0 ||
			bucketDuration(b3Cont, wire.DelayPhaseUnresolved, 0) != hourUs ||
			bucketDuration(b3Cont, wire.DelayPhaseContinuation, 0) != 2*hourUs {
			t.Fatalf("SegCount==1 无实绩段续占工序应产出 1h Unresolved + DelayMissingExecution: res=%+v buckets=%+v",
				resp3.DelayResults[0], b3Cont)
		}
		if resp3.DelayResults[1].Missing&wire.DelayMissingExecution == 0 ||
			bucketDuration(b3Wip, wire.DelayPhaseUnresolved, 0) != 3*hourUs {
			t.Fatalf("SegCount==1 无实绩段 WipUnproven 应产出 3h Unresolved + DelayMissingExecution: res=%+v buckets=%+v",
				resp3.DelayResults[1], b3Wip)
		}
		if resp3.DelayResults[2].Missing&wire.DelayMissingExecution != 0 ||
			bucketDuration(b3Plan, wire.DelayPhaseGap, 0) != hourUs ||
			bucketDuration(b3Plan, wire.DelayPhasePlannedWorking, 0) != 2*hourUs ||
			bucketDuration(b3Plan, wire.DelayPhaseUnresolved, 0) != 0 {
			t.Fatalf("Planned 角色携带 FirstStartUs 不应误入 Unresolved 或标 DelayMissingExecution: res=%+v buckets=%+v",
				resp3.DelayResults[2], b3Plan)
		}

		// ④ 最晚代表路径为单道 DelayRoleExternalActual 或全员 DelayRoleExternalActual 合并外协组
		// （各配 1 条更早完工的独立计划分件，使整批按真实交付语义归属 DlvSourcePlanned）：占用计 ActualOccupied 且夜间间隔零 NonWorking
		req4 := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req4.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 1},
			{StartUs: hm(8, 0), EndUs: hm(12, 0), OpIdx: 2},
			// 3, 4: 更早完工的独立计划分件 [08:00, 10:00)，不加入外协组且无前驱依赖，不改变最晚代表路径与完工焦点
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 4, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req4.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(12, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(10, 0), FinishUs: hm(12, 0)},
		}
		req4.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0)}}
		req4.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 3},
		}
		req4.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 3, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 1, GroupPlusOne: 9, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 2, PredCount: 1, GroupPlusOne: 9, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 4, Role: wire.DelayRolePlanned},
		}
		req4.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}

		resp4, rej4, ok4 := Run(req4)
		if !ok4 {
			t.Fatalf("外协实绩用例失败: %+v", rej4)
		}
		b4Single := resp4.DelayBuckets[:resp4.DelayResults[0].BucketCount]
		b4Group := resp4.DelayBuckets[resp4.DelayResults[0].BucketCount:]
		for label, bk := range map[string][]wire.DelayBucketRow{"单道外协实绩": b4Single, "合并外协全实绩": b4Group} {
			if bucketDuration(bk, wire.DelayPhaseGap, 0) != 8*hourUs ||
				bucketDuration(bk, wire.DelayPhaseActualOccupied, 0) != 4*hourUs ||
				bucketDuration(bk, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking) != 0 ||
				bucketDuration(bk, wire.DelayPhaseExternalCycle, 0) != 0 {
				t.Fatalf("%s 必须夜间零 NonWorking 且占用计 ActualOccupied，得到 %+v", label, bk)
			}
		}
		if resp4.DelayFocuses[0].Kind != wire.DelayFocusFinish || resp4.DelayFocuses[0].ArrangementIdx != 0 ||
			resp4.DelayFocuses[1].Kind != wire.DelayFocusFinish || resp4.DelayFocuses[1].ArrangementIdx != 1 {
			t.Fatalf("外协实绩完工焦点 ArrangementIdx 不符: %+v", resp4.DelayFocuses)
		}

		// ⑤ >16 条证明截断时 ProvenExplainedGapUs 仍等于全量未截断证明有效班内工时之和
		req5 := delayCalRequest(testDay0-1, testDay0+6, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		// 连续 5 个工作日（day0..day4），每日 08-17 班内放 4 段 1h 停机（09-10, 11-12, 13-14, 15-16），留出 4 段 1h 自由班内间隔（共 20 段）
		// 末尾安排落在 day4 16:00-18:00（WorkUs=2h，每段 1h < 2h -> 共 20 条 InsufficientBeforeBarrier 证明，截断后输出 16 条）
		rowID := int64(1)
		for d := int64(0); d < 5; d++ {
			for _, h := range []int64{9, 11, 13, 15} {
				req5.Downtimes = append(req5.Downtimes, wire.DowntimeInputRow{
					MachineIdx: 0, StartUs: hm(d*24+h, 0), EndUs: hm(d*24+h+1, 0), RowID: rowID,
				})
				rowID++
			}
		}
		req5.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(4*24+16, 0), EndUs: hm(4*24+17, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req5.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(12, 0), FinishUs: hm(4*24+17, 0),
		}}
		req5.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0)}}
		req5.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		req5.DelayNodes = []wire.DelayNodeInputRow{{
			ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 2 * hourUs,
		}}
		resp5, rej5, ok5 := Run(req5)
		if !ok5 {
			t.Fatalf("超 16 条证明截断用例失败: %+v", rej5)
		}
		r5 := resp5.DelayResults[0]
		if r5.ProofCount != maxDelayProofs || len(resp5.DelayProofs) != maxDelayProofs {
			t.Fatalf("期望截断保留 %d 条证明，得到 count=%d len=%d", maxDelayProofs, r5.ProofCount, len(resp5.DelayProofs))
		}
		// day0 16:00-17:00 与 day1 08:00-09:00 在同一自由区间 [day0 16:00, day1 09:00) 内合为 2h 有效班内工时，
		// 4 个跨日间隔(共 8h，均触发 SufficientCapacity) + 16 个日内 1h 间隔(均触发 InsufficientBeforeBarrier) = 20 条证明、24h 有效班内工时！
		if r5.ProvenExplainedGapUs != 24*hourUs {
			t.Fatalf("超 16 条截断时 ProvenExplainedGapUs 应等于全量未截断 20 条证明的有效班内工时之和 24h，得到 %s (buckets=%+v)",
				dur(r5.ProvenExplainedGapUs), resp5.DelayBuckets)
		}

		// ⑥ 纯休班自由区间 [00:00, 08:00) 紧接 [08:00, 10:00) 停机：纯休班无工作工时，绝不签发障碍前证明
		req6 := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		req6.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req6.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(8, 0), EndUs: hm(10, 0), RowID: 1},
		}
		req6.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(12, 0),
		}}
		req6.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0)}}
		req6.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1}}
		req6.DelayNodes = []wire.DelayNodeInputRow{{
			ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 2 * hourUs,
		}}
		resp6, rej6, ok6 := Run(req6)
		if !ok6 {
			t.Fatalf("纯休班障碍前用例失败: %+v", rej6)
		}
		if len(resp6.DelayProofs) != 0 || resp6.DelayResults[0].ProvenExplainedGapUs != 0 {
			t.Fatalf("纯休班 [00:00, 08:00) 无工作班段，绝不得签发障碍前证明: proofs=%+v res=%+v", resp6.DelayProofs, resp6.DelayResults[0])
		}
	})

	t.Run("R4源头根治_缺放行资料禁发资源焦点与容量证明_实绩段不签发门控焦点", func(t *testing.T) {
		// ① 复用三类资源焦点命中正例 + 切换 Missing: DelayMissingRelease 对照：
		// [08,10) 自由班内间隔（2h < WorkUs 3h）+ [10,12) 设备占机/人员满载(K=2)/设备停机三因同刻阻断 + [12,14) 计划加工。
		reqRes := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(3), activeOperators(2))
		reqRes.Arrangements = []wire.ArrangementInputRow{
			// 0: 目标工序 M0, O0(K=2) [12:00, 14:00)
			{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1: 异工序占 M0 [10:00, 12:00)
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: false},
			// 2, 3: 两道异工序同占 O0 [10:00, 12:00) 达 K=2 饱和
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 2, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 3, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 0},
		}
		reqRes.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(12, 0), RowID: 1},
		}
		reqRes.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(14, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(11, 0), FinishUs: hm(14, 0)},
		}
		reqRes.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(8, 0), MemberCount: 4}}
		reqRes.DelaySourceMembers = []wire.DelaySourceMemberInputRow{
			{ArrangementIdx: 0}, {ArrangementIdx: 1}, {ArrangementIdx: 2}, {ArrangementIdx: 3},
		}
		reqRes.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1, Missing: 0},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1, Missing: wire.DelayMissingRelease},
		}
		reqRes.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
		}

		respRes, rejRes, okRes := Run(reqRes)
		if !okRes {
			t.Fatalf("R4 放行资料对照用例失败: %+v", rejRes)
		}
		rPos, rMiss := respRes.DelayResults[0], respRes.DelayResults[1]
		wantThreeEv := wire.DelayEvidenceMachineBusy | wire.DelayEvidenceOperatorSaturated | wire.DelayEvidenceMachineDowntime

		// 正例（Missing == 0）：三类资源焦点 + 容量不足证明全数命中
		bPos := respRes.DelayBuckets[:rPos.BucketCount]
		pPos := respRes.DelayProofs[:rPos.ProofCount]
		fPos := respRes.DelayFocuses[:rPos.FocusCount]
		if bucketDuration(bPos, wire.DelayPhaseGap, 0) != 2*hourUs ||
			bucketDuration(bPos, wire.DelayPhaseGap, wantThreeEv) != 2*hourUs ||
			bucketDuration(bPos, wire.DelayPhasePlannedWorking, 0) != 2*hourUs {
			t.Fatalf("正例时间账不符: %+v", bPos)
		}
		if len(pPos) != 1 || pPos[0].Kind != wire.DelayProofInsufficientBeforeBarrier ||
			pPos[0].StartUs != hm(8, 0) || pPos[0].EndUs != hm(10, 0) ||
			pPos[0].BarrierMask != wantThreeEv || rPos.ProvenExplainedGapUs != 2*hourUs {
			t.Fatalf("正例应签发障碍前容量不足证明并核销 2h: proofs=%+v res=%+v", pPos, rPos)
		}
		if len(fPos) != 3 ||
			fPos[0].Kind != wire.DelayFocusMachine ||
			fPos[1].Kind != wire.DelayFocusOperator ||
			fPos[2].Kind != wire.DelayFocusDowntime {
			t.Fatalf("正例应签发三类 Tier-1 资源焦点，得到 %+v", fPos)
		}

		// 对照（Missing == DelayMissingRelease）：客观并列桶保留，三类资源焦点与容量证明全部归零，产出 GateUnknown 驱动的 DelayFocusIntegrity
		bMiss := respRes.DelayBuckets[rPos.BucketCount : rPos.BucketCount+rMiss.BucketCount]
		pMiss := respRes.DelayProofs[rPos.ProofCount : rPos.ProofCount+rMiss.ProofCount]
		fMiss := respRes.DelayFocuses[rPos.FocusCount : rPos.FocusCount+rMiss.FocusCount]
		if sumBuckets(bMiss) != 6*hourUs ||
			bucketDuration(bMiss, wire.DelayPhaseGap, wire.DelayEvidenceGateUnknown) != 2*hourUs ||
			bucketDuration(bMiss, wire.DelayPhaseGap, wire.DelayEvidenceGateUnknown|wantThreeEv) != 2*hourUs ||
			bucketDuration(bMiss, wire.DelayPhasePlannedWorking, 0) != 2*hourUs {
			t.Fatalf("缺放行资料对照应完整保留客观并列资源时间账并叠加 GateUnknown: %+v", bMiss)
		}
		if len(pMiss) != 0 || rMiss.ProvenExplainedGapUs != 0 {
			t.Fatalf("缺放行资料对照必须清空容量证明与核销工时: proofs=%+v res=%+v", pMiss, rMiss)
		}
		if len(fMiss) != 1 || fMiss[0].Kind != wire.DelayFocusIntegrity ||
			fMiss[0].Evidence != wire.DelayEvidenceGateUnknown ||
			fMiss[0].StartUs != hm(8, 0) || fMiss[0].AtUs != hm(12, 0) || fMiss[0].MemberCount != 0 {
			t.Fatalf("缺放行资料对照不得签发任何资源焦点，应产出 GateUnknown 驱动的 DelayFocusIntegrity: %+v", fMiss)
		}

		// ② 历史实绩段恰始于 GateReady（次日 00:00）不签发 DelayFocusGate；
		// 后续计划段、零工时计划点与含计划成员的合并外协组正常签发 DelayFocusGate。
		reqGate := delayCalRequest(testDay0-1, testDay0+3, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		reqGate.Arrangements = []wire.ArrangementInputRow{
			// 0: 纯实绩自制节点，恰始于次日 00:00 (24h) [24:00, 26:00)
			{StartUs: hm(24, 0), EndUs: hm(26, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1..3: 暂停节点（主安排 1，历史实绩段 2 恰始于 24:00，后续计划段 3 始于 32:00）
			{StartUs: hm(24, 0), EndUs: hm(34, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(24, 0), EndUs: hm(26, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(32, 0), EndUs: hm(34, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 4, 5: 实绩前序 4 [24:00, 26:00) -> 零工时计划点 5 [32:00, 32:00)
			{StartUs: hm(24, 0), EndUs: hm(26, 0), OpIdx: 2, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(32, 0), EndUs: hm(32, 0), OpIdx: 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 6, 7: 全实绩合并外协组（GroupPlusOne=11）恰始于 24:00 [24:00, 28:00)
			{StartUs: hm(24, 0), EndUs: hm(28, 0), OpIdx: 4},
			{StartUs: hm(24, 0), EndUs: hm(28, 0), OpIdx: 5},
			// 8, 9: 含计划成员的合并外协组（GroupPlusOne=12）恰始于 24:00 [24:00, 28:00)
			{StartUs: hm(24, 0), EndUs: hm(28, 0), OpIdx: 6},
			{StartUs: hm(24, 0), EndUs: hm(28, 0), OpIdx: 7},
			// 10, 11: 更早完工的独立计划分件 [08:00, 10:00)，使 Target 0/3 按真实交付语义合法归属 DlvSourcePlanned 且不改变最晚代表路径
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 8, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 9, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		reqGate.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(25, 0), FinishUs: hm(26, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(30, 0), FinishUs: hm(34, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(30, 0), FinishUs: hm(32, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(25, 0), FinishUs: hm(28, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(25, 0), FinishUs: hm(28, 0)},
		}
		reqGate.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0)}}
		reqGate.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 2, SourceIdx: 0, NodeCount: 2},
			{DlvBatchIdx: 3, SourceIdx: 0, NodeCount: 3},
			{DlvBatchIdx: 4, SourceIdx: 0, NodeCount: 2},
		}
		reqGate.DelayNodes = []wire.DelayNodeInputRow{
			// Target 0: 最晚代表路径为纯实绩自制节点，另含更早完工的独立计划分件
			{ArrangementIdx: 0, GateCount: 1, Role: wire.DelayRoleActual},
			{ArrangementIdx: 10, Role: wire.DelayRolePlanned},
			// Target 1: 暂停多段（实绩段始于 24:00 + 计划段始于 32:00）
			{ArrangementIdx: 1, GateCount: 2, Role: wire.DelayRolePaused, SegCount: 2},
			// Target 2: 实绩节点 0（始于 24:00）-> 零工时计划点节点 1（始于 32:00）
			{ArrangementIdx: 4, GateCount: 1, Role: wire.DelayRoleActual},
			{ArrangementIdx: 5, PredCount: 1, GateCount: 1, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 0},
			// Target 3: 最晚代表路径为全实绩合并外协组，另含更早完工的独立计划分件
			{ArrangementIdx: 6, GateCount: 1, GroupPlusOne: 11, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 7, PredCount: 1, GroupPlusOne: 11, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 11, Role: wire.DelayRolePlanned},
			// Target 4: 计划合并外协组（含 ExternalFixed）
			{ArrangementIdx: 8, GateCount: 1, GroupPlusOne: 12, Role: wire.DelayRoleExternalActual},
			{ArrangementIdx: 9, PredCount: 1, GroupPlusOne: 12, Role: wire.DelayRoleExternalFixed},
		}
		reqGate.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 2, IsActual: true},
			{ArrangementIdx: 3, IsActual: false},
		}
		reqGate.DelayPredecessors = []wire.DelayPredecessorInputRow{
			{PredNodeIdx: 0},
			{PredNodeIdx: 0},
			{PredNodeIdx: 0},
		}
		reqGate.DelayGates = []wire.DelayGateInputRow{
			// Target 0
			{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)},
			// Target 1
			{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)},
			{Kind: wire.DelayGatePause, ReleaseUs: hm(32, 0)},
			// Target 2
			{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)},
			{Kind: wire.DelayGateMaterial, ReleaseUs: hm(32, 0)},
			// Target 3
			{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)},
			// Target 4
			{Kind: wire.DelayGateReady, ReleaseUs: hm(24, 0)},
		}

		respGate, rejGate, okGate := Run(reqGate)
		if !okGate {
			t.Fatalf("R4 实绩门控边界用例失败: %+v", rejGate)
		}
		fOff := 0
		sliceFocus := func(i int) []wire.DelayFocusRow {
			n := int(respGate.DelayResults[i].FocusCount)
			out := respGate.DelayFocuses[fOff : fOff+n]
			fOff += n
			return out
		}
		fg0, fg1, fg2, fg3, fg4 := sliceFocus(0), sliceFocus(1), sliceFocus(2), sliceFocus(3), sliceFocus(4)

		// Target 0: 最晚代表路径纯实绩始于 GateReady 24:00 -> 禁发 DelayFocusGate，回退该实绩节点的 Finish 焦点
		if len(fg0) != 1 || fg0[0].Kind != wire.DelayFocusFinish || fg0[0].ArrangementIdx != 0 {
			t.Fatalf("纯实绩节点恰始于 GateReady 不得签发 DelayFocusGate，应回退 Finish(arr=0)，得到 %+v", fg0)
		}
		// Target 1: 实绩段(arr=2)始于 24:00 不签门控，后续计划段(arr=3)始于 GatePause 32:00 正常签发 GatePause 焦点
		if len(fg1) != 1 || fg1[0].Kind != wire.DelayFocusGate || fg1[0].Evidence != wire.DelayEvidenceGatePause ||
			fg1[0].AtUs != hm(32, 0) || fg1[0].ArrangementIdx != 3 {
			t.Fatalf("多段节点应跳过实绩段 GateReady，仅在后续计划段签发 GatePause 焦点，得到 %+v", fg1)
		}
		// Target 2: 实绩前序(Node 0)不签 GateReady，零工时计划点(Node 1, arr=5)正常签发 GateMaterial 焦点
		if len(fg2) != 1 || fg2[0].Kind != wire.DelayFocusGate || fg2[0].NodeIdx != 1 ||
			fg2[0].Evidence != wire.DelayEvidenceGateMaterial || fg2[0].AtUs != hm(32, 0) || fg2[0].ArrangementIdx != 5 {
			t.Fatalf("零工时计划点应正常签发 GateMaterial 焦点且实绩前序不得签发门控焦点，得到 %+v", fg2)
		}
		// Target 3: 最晚代表路径为全实绩合并外协组始于 24:00 -> 禁发 DelayFocusGate，回退该组代表的 Finish 焦点
		if len(fg3) != 1 || fg3[0].Kind != wire.DelayFocusFinish || fg3[0].ArrangementIdx != 6 {
			t.Fatalf("全实绩合并外协组恰始于 GateReady 不得签发 DelayFocusGate，应回退 Finish(arr=6)，得到 %+v", fg3)
		}
		// Target 4: 含计划成员的合并外协组始于 24:00 -> 正常签发 GateReady 焦点
		if len(fg4) != 1 || fg4[0].Kind != wire.DelayFocusGate || fg4[0].Evidence != wire.DelayEvidenceGateReady ||
			fg4[0].AtUs != hm(24, 0) {
			t.Fatalf("含计划成员的合并外协组应正常签发 GateReady 焦点，得到 %+v", fg4)
		}
	})

	t.Run("R7源头清创_首序自制多段分离完工实绩间隔计Gap不误吞入ActualOccupied", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(2), activeOperators(1, 1))
		req.Arrangements = []wire.ArrangementInputRow{
			// 0: 首序主安排包络 [08:00, 14:00)
			{StartUs: hm(8, 0), EndUs: hm(14, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1: 首序第 1 笔实绩报工 [08:00, 10:00) (M0, O0)
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 2: 首序第 2 笔实绩报工 [12:00, 14:00) (M1, O1)，与第 1 笔间隔 [10:00, 12:00) 必须计入 DelayPhaseGap
			{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 0, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 1},
			// 3: 次序计划工序 [14:00, 16:00) (M0, O0)
			{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{{
			Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete,
			Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(0, 0), FinishUs: hm(16, 0),
		}}
		req.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0)}}
		req.DelayTargets = []wire.DelayTargetInputRow{{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 2}}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRoleActual, SegCount: 2},
			{ArrangementIdx: 3, PredCount: 1, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 2 * hourUs},
		}
		req.DelayNodeSegments = []wire.DelayNodeSegmentInputRow{
			{ArrangementIdx: 1, IsActual: true},
			{ArrangementIdx: 2, IsActual: true},
		}
		req.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}

		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("多段完工实绩用例失败: %+v", rej)
		}
		bk := resp.DelayBuckets
		if sumBuckets(bk) != 16*hourUs ||
			bucketDuration(bk, wire.DelayPhaseGap, wire.DelayEvidenceNonWorking) != 8*hourUs ||
			bucketDuration(bk, wire.DelayPhaseActualOccupied, 0) != 4*hourUs ||
			bucketDuration(bk, wire.DelayPhaseGap, 0) != 2*hourUs ||
			bucketDuration(bk, wire.DelayPhasePlannedWorking, 0) != 2*hourUs {
			t.Fatalf("首序两段分离实绩 [08,10)+[12,14) 中间 [10,12) 必计 DelayPhaseGap=2h 且 ActualOccupied=4h，得到 %+v", bk)
		}
		if len(resp.DelayFocuses) != 1 || resp.DelayFocuses[0].Kind != wire.DelayFocusProcess ||
			resp.DelayFocuses[0].NodeIdx != 1 || resp.DelayFocuses[0].StartUs != hm(8, 0) || resp.DelayFocuses[0].AtUs != hm(14, 0) ||
			len(resp.DelayFocusMembers) != 1 || resp.DelayFocusMembers[0].Index != 0 {
			t.Fatalf("工艺前驱焦点不符: focuses=%+v members=%+v", resp.DelayFocuses, resp.DelayFocusMembers)
		}

		// 同批补充覆盖：Tier-2 人员满载焦点（BarrierMask 含 OperatorSaturated）+ 非零偏移单成员外协组带门控
		reqExtOp := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(3), activeOperators(2))
		reqExtOp.Arrangements = []wire.ArrangementInputRow{
			// 0: Target 0 目标计划工序 M0, O0(K=2) [14:00, 16:00)，WorkUs=3h；[08,10) 自由段 2h < 3h 撞 [10,12) O0 满载，[12,14) M0 停机
			{StartUs: hm(14, 0), EndUs: hm(16, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1, 2: 两道异工序在 [10:00, 12:00) 同占 O0（不占 M0）达 K=2 饱和
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 1, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 2, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 0},
			// 3: Target 1 前序自制工序 [08:00, 10:00)
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 3, HasMachine: true, MachineIdx: 1, HasOperator: true, OperatorIdx: 0},
			// 4: Target 1 后序单成员外协组（GroupPlusOne=7）始于 12:00，配 GateReady=12:00
			{StartUs: hm(12, 0), EndUs: hm(16, 0), OpIdx: 4},
		}
		reqExtOp.Downtimes = []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(12, 0), EndUs: hm(14, 0), RowID: 20},
		}
		reqExtOp.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(0, 0), FinishUs: hm(16, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(0, 0), FinishUs: hm(16, 0)},
		}
		reqExtOp.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0), MemberCount: 2}}
		reqExtOp.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 1}, {ArrangementIdx: 2}}
		reqExtOp.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 0, NodeCount: 2},
		}
		reqExtOp.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned, HasWork: true, WorkUs: 3 * hourUs},
			{ArrangementIdx: 3, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 4, PredCount: 1, GateCount: 1, GroupPlusOne: 7, Role: wire.DelayRoleExternal},
		}
		reqExtOp.DelayPredecessors = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}
		reqExtOp.DelayGates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: hm(12, 0)}}

		respExtOp, rejExtOp, okExtOp := Run(reqExtOp)
		if !okExtOp {
			t.Fatalf("Tier2人员满载与单成员外协组用例失败: %+v", rejExtOp)
		}
		rOp, rExt := respExtOp.DelayResults[0], respExtOp.DelayResults[1]
		if rOp.ProofCount != 1 || respExtOp.DelayProofs[0].Kind != wire.DelayProofInsufficientBeforeBarrier ||
			respExtOp.DelayProofs[0].StartUs != hm(0, 0) || respExtOp.DelayProofs[0].EndUs != hm(10, 0) ||
			respExtOp.DelayProofs[0].BarrierMask != wire.DelayEvidenceOperatorSaturated {
			t.Fatalf("Target 0 应签发撞人员满载障碍前证明，得到 %+v", respExtOp.DelayProofs)
		}
		fOp := respExtOp.DelayFocuses[:rOp.FocusCount]
		if len(fOp) != 2 ||
			fOp[0].Kind != wire.DelayFocusDowntime || fOp[0].StartUs != hm(12, 0) || fOp[0].AtUs != hm(14, 0) ||
			fOp[1].Kind != wire.DelayFocusOperator || fOp[1].StartUs != hm(10, 0) || fOp[1].AtUs != hm(12, 0) ||
			fOp[1].ActiveCount != 2 || fOp[1].CapLimit != 2 || fOp[1].MemberCount != 2 {
			t.Fatalf("Target 0 应同时签发 Tier-1 停机与 Tier-2 人员满载焦点，得到 %+v", fOp)
		}
		if !slices.Equal(respExtOp.DelayFocusMembers, []wire.DelayFocusMemberRow{{Index: 1}, {Index: 2}}) {
			t.Fatalf("Tier-2 人员满载焦点成员应为 [1, 2]，得到 %+v", respExtOp.DelayFocusMembers)
		}
		fExt := respExtOp.DelayFocuses[rOp.FocusCount : rOp.FocusCount+rExt.FocusCount]
		if len(fExt) != 1 || fExt[0].Kind != wire.DelayFocusGate || fExt[0].Evidence != wire.DelayEvidenceGateReady || fExt[0].AtUs != hm(12, 0) {
			t.Fatalf("非零偏移单成员外协组应正常签发 GateReady=12:00 焦点，得到 %+v", fExt)
		}

		// 确定性边界：设备 M0(cap=1) 在 [08,10) 存在 2 道重叠占用(count>cap)，紧接从 lo=10:00 起查 busySpans 不得产出零长伪区间 [10,10)
		reqEdge := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(1))
		reqEdge.Arrangements = []wire.ArrangementInputRow{
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0},
		}
		reqEdge.DelaySources = []wire.DelaySourceInputRow{{AnchorUs: hm(0, 0), MemberCount: 2}}
		reqEdge.DelaySourceMembers = []wire.DelaySourceMemberInputRow{{ArrangementIdx: 0}, {ArrangementIdx: 1}}
		calEdge, _, okCal := calendar.Admit(calendarTables(&reqEdge))
		inEdge, _, okIn := admitDelayDiagnosis(&reqEdge)
		if !okCal || !okIn {
			t.Fatalf("边界索引准入失败: okCal=%v okIn=%v", okCal, okIn)
		}
		idxEdge := buildDelayResIndex(&reqEdge, inEdge, calEdge)
		if got := idxEdge.resource(0, false, 0).busySpans(hm(10, 0), hm(12, 0), 99); len(got) != 0 {
			t.Fatalf("r.hi==lo 且 count>cap 时 busySpans 不得产出零长区间，得到 %+v", got)
		}
	})
}
