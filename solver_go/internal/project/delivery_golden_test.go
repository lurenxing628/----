package project

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 交期黄金表锁定整批规则、排他截止的 ±1µs 边界、汇总四态、前后对比的全部变化种类与不可比条件、超期报表三类与次序，
// 以及交期准入的每个拒绝码（合法与非法成对）。期望写成 dlvRenderDelivery/dlvDeliveryOutcome 的逐行文本。

// dlvDeadline 是交期为 dayBase 当天时的排他截止（次日 0 点）。
var dlvDeadline = hm(24, 0)

type dlvDueSpec struct {
	kind     wire.DlvDueKind
	deadline int64
}

func dlvDueAt(at int64) dlvDueSpec { return dlvDueSpec{kind: wire.DlvDueSpecified, deadline: at} }

var (
	dlvUnspecifiedDue = dlvDueSpec{kind: wire.DlvDueUnspecified}
	dlvInvalidDue     = dlvDueSpec{kind: wire.DlvDueInvalid}
)

func dlvOpTask(finish int64) wire.DlvOperationInputRow {
	return wire.DlvOperationInputRow{HasTask: true, FinishUs: finish}
}

func dlvOpMissing() wire.DlvOperationInputRow  { return wire.DlvOperationInputRow{} }
func dlvOpDeferred() wire.DlvOperationInputRow { return wire.DlvOperationInputRow{Deferred: true} }
func dlvOpClosed() wire.DlvOperationInputRow   { return wire.DlvOperationInputRow{ClosedOut: true} }

func dlvOpClosedTask(finish int64) wire.DlvOperationInputRow {
	return wire.DlvOperationInputRow{HasTask: true, ClosedOut: true, FinishUs: finish}
}

func dlvOpActual(finish int64) wire.DlvOperationInputRow {
	return wire.DlvOperationInputRow{HasTask: true, Actual: true, FinishUs: finish}
}

// dlvDbatch 是一行批次与它的工序明细（Settled 行没有明细）。
type dlvDbatch struct {
	row wire.DlvBatchInputRow
	ops []wire.DlvOperationInputRow
}

func dlvCovered(d dlvDueSpec, ops ...wire.DlvOperationInputRow) dlvDbatch {
	return dlvDbatch{row: wire.DlvBatchInputRow{Kind: wire.DlvBatchCoverage, DueKind: d.kind, DeadlineUs: d.deadline,
		OpCount: uint32(len(ops))}, ops: ops}
}

func (b dlvDbatch) uncertain() dlvDbatch       { b.row.Uncertain = true; return b }
func (b dlvDbatch) savedIncomplete() dlvDbatch { b.row.SavedIncomplete = true; return b }

// dlvSettledAt 是给定整批事实的 Settled 行；finish 为空表示没有完工时刻。
func dlvSettledAt(d dlvDueSpec, state wire.DlvCompletion, source wire.DlvSource, finish ...int64) dlvDbatch {
	row := wire.DlvBatchInputRow{Kind: wire.DlvBatchSettled, DueKind: d.kind, DeadlineUs: d.deadline, Completion: state, Source: source}
	if len(finish) > 0 {
		row.HasFinish, row.FinishUs = true, finish[0]
	}
	return dlvDbatch{row: row}
}

func dlvDeliveryRequest(batches ...dlvDbatch) wire.ProjectRequest {
	req := wire.ProjectRequest{OutputMask: wire.BitDeliveryVerdict}
	for _, b := range batches {
		req.DlvBatches = append(req.DlvBatches, b.row)
		req.DlvOperations = append(req.DlvOperations, b.ops...)
	}
	return req
}

// dlvWithGroups 给请求加汇总组，每组是批次下标表。
func dlvWithGroups(req wire.ProjectRequest, groups ...[]uint32) wire.ProjectRequest {
	for _, g := range groups {
		req.DlvSummaryGroups = append(req.DlvSummaryGroups, wire.DlvSummaryGroupRow{MemberCount: uint32(len(g))})
		for _, idx := range g {
			req.DlvSummaryMembers = append(req.DlvSummaryMembers, wire.DlvBatchRefRow{BatchIdx: idx})
		}
	}
	return req
}

var (
	dlvCompletionNames = [...]string{"complete", "deferred", "incomplete", "unknown"}
	dlvSourceNames     = [...]string{"planned", "completed_actual", "closed_out_actual"}
	dlvRiskNames       = [...]string{"on_time", "overdue", "unknown", "not_applicable"}
	dlvSummaryNames    = [...]string{"not_applicable", "complete", "partial", "unavailable"}
	dlvBucketNames     = [...]string{"actual", "planned", "invalid_due", "unscheduled"}
	dlvReasonNames     = []string{"operations_unscheduled", "material_deferred", "saved_plan_incomplete"}
	dlvChangeNames     = []string{"earlier", "later", "new_overdue", "relieved_overdue", "completion_improved",
		"completion_worsened", "unchanged", "unknown"}
)

// dlvBitNames 按位从低到高写出置位的名字，没有时写 -。
func dlvBitNames(bits uint8, names []string) string {
	var parts []string
	for i, name := range names {
		if bits&(1<<i) != 0 {
			parts = append(parts, name)
		}
	}
	if len(parts) == 0 {
		return "-"
	}
	return strings.Join(parts, ",")
}

func dlvOptional(has bool, text string) string {
	if !has {
		return "-"
	}
	return text
}

// dlvRenderDelivery 把交期四张输出表写成逐行文本；别的位的表出现即报 unexpected。
func dlvRenderDelivery(resp wire.ProjectResponse) string {
	var b strings.Builder
	for i, v := range resp.DlvVerdicts {
		fmt.Fprintf(&b, "batch %d %s %s %s finish=%s delay=%s slack=%s sched=%d unsched=%d deferred=%d ordinary=%d reasons=%s\n",
			i, dlvCompletionNames[v.Completion], dlvSourceNames[v.Source], dlvRiskNames[v.Risk], dlvOptional(v.HasFinish, clock(v.FinishUs)),
			dur(v.DelayUs), dur(v.SlackUs), v.ScheduledCount, v.UnscheduledCount, v.DeferredCount, v.OrdinaryUnscheduledCount,
			dlvBitNames(v.Reasons, dlvReasonNames))
	}
	for i, s := range resp.DlvSummaries {
		fmt.Fprintf(&b, "summary %d %s eligible=%d excluded=%d invalid=%d evaluated=%d known=%d unknown=%d overdue=%d on_time=%d tardiness=%s complete=%d incomplete=%d closed_out=%d completed_actual=%d deferred=%d\n",
			i, dlvSummaryNames[s.State], s.EligibleCount, s.ExcludedCount, s.InvalidCount, s.EvaluationCount, s.KnownCount,
			s.UnknownCount, s.KnownOverdueCount, s.KnownOnTimeCount, dur(s.TardinessUs), s.CompleteCount, s.IncompleteCount,
			s.ClosedOutCount, s.CompletedActualCount, s.DeferredCount)
	}
	for i, d := range resp.DlvPairDeltas {
		fmt.Fprintf(&b, "pair %d comparable=%v finish=%s delay=%s kinds=%s\n", i, d.Comparable,
			dlvOptional(d.HasFinishDelta, dur(d.FinishDeltaUs)), dlvOptional(d.HasDelayDelta, dur(d.DelayDeltaUs)), dlvBitNames(d.ChangeKinds, dlvChangeNames))
	}
	for _, o := range resp.DlvOverdueItems {
		fmt.Fprintf(&b, "overdue batch=%d %s delay=%s\n", o.BatchIdx, dlvBucketNames[o.Bucket], dur(o.DelayUs))
	}
	if len(resp.MachineImpacts)+len(resp.TaskOverlaps)+len(resp.GanttCriticalTasks)+len(resp.ChgScanResults)+len(resp.OccSubjectFacts) != 0 {
		b.WriteString("unexpected tables\n")
	}
	return b.String()
}

func dlvDeliveryOutcome(req wire.ProjectRequest) string {
	resp, rejection, ok := Run(req)
	if !ok {
		return fmt.Sprintf("reject %s subject=%d\n", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	return dlvRenderDelivery(resp)
}

func dlvCheckDeliveryGolden(t *testing.T, name string, req wire.ProjectRequest, want string) {
	t.Helper()
	got := dlvDeliveryOutcome(req)
	if got != strings.TrimPrefix(want, "\n")+"\n" {
		t.Errorf("%s:\n得到:\n%s期望:\n%s", name, got, strings.TrimPrefix(want, "\n")+"\n")
	}
}

func TestDeliveryGoldenBatches(t *testing.T) {
	cases := []struct {
		name    string
		batches []dlvDbatch
		want    string
	}{
		{"恰在排他截止时刻完工也算超期，拖期 0、余量 0", []dlvDbatch{dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(10, 0)), dlvOpTask(dlvDeadline))}, `
batch 0 complete planned overdue finish=d+1 00:00 delay=0 slack=0 sched=2 unsched=0 deferred=0 ordinary=0 reasons=-`},
		{"早 1µs 完工准时，晚 1µs 完工超期 1µs", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(dlvDeadline-1)), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(dlvDeadline+1)),
		}, `
batch 0 complete planned on_time finish=23:59+59999999us delay=0 slack=+1us sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 complete planned overdue finish=d+1 00:00+1us delay=+1us slack=-+1us sched=1 unsched=0 deferred=0 ordinary=0 reasons=-`},
		{"未齐、待料与 Settled 回显", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(10, 0)), dlvOpDeferred(), dlvOpMissing()),
			dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourceCompletedActual, hm(26, 0)),
		}, `
batch 0 incomplete planned unknown finish=10:00 delay=0 slack=0 sched=1 unsched=2 deferred=1 ordinary=1 reasons=operations_unscheduled,material_deferred
batch 1 complete completed_actual overdue finish=d+1 02:00 delay=2h slack=-2h sched=0 unsched=0 deferred=0 ordinary=0 reasons=-`},
	}
	for _, c := range cases {
		dlvCheckDeliveryGolden(t, c.name, dlvDeliveryRequest(c.batches...), c.want)
	}
}

func TestDeliveryGoldenPairs(t *testing.T) {
	cases := []struct {
		name          string
		before, after dlvDbatch
		want          string
	}{
		{"提前并解除超期", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(25, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(23, 0))),
			`pair 0 comparable=true finish=-2h delay=-1h kinds=earlier,relieved_overdue`},
		{"交付来源不同不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(20, 0))),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
	}
	for _, c := range cases {
		req := dlvDeliveryRequest(c.before, c.after)
		req.DlvPairs = []wire.DlvPairRow{{BeforeIdx: 0, AfterIdx: 1}}
		resp, rejection, ok := Run(req)
		if !ok {
			t.Errorf("%s: 被拒绝 %s", c.name, rejectNames[rejection.Code])
			continue
		}
		resp.DlvVerdicts = nil
		if got := dlvRenderDelivery(resp); got != c.want+"\n" {
			t.Errorf("%s:\n得到 %s期望 %s", c.name, got, c.want+"\n")
		}
	}
}

// TestDeliveryAdmissionBoundaries 成对锁定每个交期拒绝码：一条刚好合法、一条刚好越界；坏行放在第 1 行以核对下标。
func TestDeliveryAdmissionBoundaries(t *testing.T) {
	good := dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(9, 0)))
	batchCase := func(mutate func(*wire.DlvBatchInputRow)) wire.ProjectRequest {
		bad := good
		mutate(&bad.row)
		return dlvDeliveryRequest(good, bad)
	}
	settledCase := func(mutate func(*wire.DlvBatchInputRow)) wire.ProjectRequest {
		row := dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourcePlanned, hm(9, 0))
		mutate(&row.row)
		return dlvDeliveryRequest(good, row)
	}
	withOps := func(ops ...wire.DlvOperationInputRow) wire.ProjectRequest {
		return dlvDeliveryRequest(good, dlvCovered(dlvDueAt(dlvDeadline), ops...))
	}
	refs := func(idx ...uint32) []wire.DlvBatchRefRow {
		var out []wire.DlvBatchRefRow
		for _, i := range idx {
			out = append(out, wire.DlvBatchRefRow{BatchIdx: i})
		}
		return out
	}
	cases := []struct {
		name string
		req  wire.ProjectRequest
		want string
	}{
		{"交期写法异常且截止为 0", batchCase(func(r *wire.DlvBatchInputRow) { r.DueKind, r.DeadlineUs = wire.DlvDueInvalid, 0 }), "ok"},
		{"交期种类越界", batchCase(func(r *wire.DlvBatchInputRow) { r.DueKind, r.DeadlineUs = wire.DlvDueInvalid+1, 0 }), "reject invalid_delivery_batch subject=1"},
		{"未指定交期截止为 0", batchCase(func(r *wire.DlvBatchInputRow) { r.DueKind, r.DeadlineUs = wire.DlvDueUnspecified, 0 }), "ok"},
		{"未指定交期带截止", batchCase(func(r *wire.DlvBatchInputRow) { r.DueKind = wire.DlvDueUnspecified }), "reject invalid_delivery_batch subject=1"},
		{"交期写法异常带截止", batchCase(func(r *wire.DlvBatchInputRow) { r.DueKind = wire.DlvDueInvalid }), "reject invalid_delivery_batch subject=1"},
		{"明确交期截止为 0", batchCase(func(r *wire.DlvBatchInputRow) { r.DeadlineUs = 0 }), "ok"},
		{"批次种类越界", batchCase(func(r *wire.DlvBatchInputRow) { r.Kind = wire.DlvBatchSettled + 1 }), "reject invalid_delivery_batch subject=1"},
		{"Coverage 行带完成状态", batchCase(func(r *wire.DlvBatchInputRow) { r.Completion = wire.DlvCompletionDeferred }), "reject invalid_delivery_batch subject=1"},
		{"Coverage 行带来源", batchCase(func(r *wire.DlvBatchInputRow) { r.Source = wire.DlvSourceCompletedActual }), "reject invalid_delivery_batch subject=1"},
		{"Coverage 行带完工标记", batchCase(func(r *wire.DlvBatchInputRow) { r.HasFinish = true }), "reject invalid_delivery_batch subject=1"},
		{"Coverage 行带完工时刻", batchCase(func(r *wire.DlvBatchInputRow) { r.FinishUs = 1 }), "reject invalid_delivery_batch subject=1"},
		{"Coverage 行带覆盖标记", batchCase(func(r *wire.DlvBatchInputRow) { r.Uncertain, r.SavedIncomplete = true, true }), "ok"},
		{"Settled 行完成状态未知", settledCase(func(r *wire.DlvBatchInputRow) { r.Completion = wire.DlvCompletionUnknown }), "ok"},
		{"Settled 行完成状态越界", settledCase(func(r *wire.DlvBatchInputRow) { r.Completion = wire.DlvCompletionUnknown + 1 }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行按结案实绩", settledCase(func(r *wire.DlvBatchInputRow) { r.Source = wire.DlvSourceClosedOutActual }), "ok"},
		{"Settled 行来源越界", settledCase(func(r *wire.DlvBatchInputRow) { r.Source = wire.DlvSourceClosedOutActual + 1 }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行带工序", settledCase(func(r *wire.DlvBatchInputRow) { r.OpCount = 1 }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行带阻止原因", settledCase(func(r *wire.DlvBatchInputRow) { r.Uncertain = true }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行带保存不完整", settledCase(func(r *wire.DlvBatchInputRow) { r.SavedIncomplete = true }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行完工时刻为 0", settledCase(func(r *wire.DlvBatchInputRow) { r.FinishUs = 0 }), "ok"},
		{"Settled 行没有完工却带完工时刻", settledCase(func(r *wire.DlvBatchInputRow) { r.HasFinish = false }), "reject invalid_delivery_batch subject=1"},
		{"Settled 行没有完工且完工时刻为 0", settledCase(func(r *wire.DlvBatchInputRow) { r.HasFinish, r.FinishUs = false, 0 }), "ok"},
		{"工序计数少于工序表", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good)
			r.DlvOperations = append(r.DlvOperations, dlvOpMissing())
			return r
		}(), "reject malformed_body subject=0"},
		{"工序计数多于工序表", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good)
			r.DlvOperations = nil
			return r
		}(), "reject malformed_body subject=0"},
		{"有任务的工序完工时刻为 0", withOps(dlvOpMissing(), dlvOpTask(0)), "ok"},
		{"没有任务的工序带完工时刻", withOps(dlvOpMissing(), wire.DlvOperationInputRow{FinishUs: 1}), "reject invalid_delivery_operation subject=2"},
		{"汇总组计数多于成员表", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good)
			r.DlvSummaryGroups = []wire.DlvSummaryGroupRow{{MemberCount: 1}}
			return r
		}(), "reject malformed_body subject=0"},
		{"汇总组计数少于成员表", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good)
			r.DlvSummaryMembers = refs(0)
			return r
		}(), "reject malformed_body subject=0"},
		{"汇总成员指向最后一个批次", dlvWithGroups(dlvDeliveryRequest(good, good), []uint32{0, 1}), "ok"},
		{"汇总成员越界", dlvWithGroups(dlvDeliveryRequest(good, good), []uint32{0, 2}), "reject invalid_delivery_member subject=1"},
		{"配对指向最后一个批次", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good, good)
			r.DlvPairs = []wire.DlvPairRow{{BeforeIdx: 1, AfterIdx: 1}}
			return r
		}(), "ok"},
		{"配对前侧越界", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good, good)
			r.DlvPairs = []wire.DlvPairRow{{BeforeIdx: 0, AfterIdx: 1}, {BeforeIdx: 2, AfterIdx: 0}}
			return r
		}(), "reject invalid_delivery_pair subject=1"},
		{"配对后侧越界", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good, good)
			r.DlvPairs = []wire.DlvPairRow{{BeforeIdx: 0, AfterIdx: 1}, {BeforeIdx: 0, AfterIdx: 2}}
			return r
		}(), "reject invalid_delivery_pair subject=1"},
		{"超期成员指向最后一个批次", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good, good)
			r.DlvOverdueMembers = refs(0, 1)
			return r
		}(), "ok"},
		{"超期成员越界", func() wire.ProjectRequest {
			r := dlvDeliveryRequest(good, good)
			r.DlvOverdueMembers = refs(0, 2)
			return r
		}(), "reject invalid_overdue_member subject=1"},
	}
	for _, c := range cases {
		got := dlvDeliveryOutcome(c.req)
		if c.want == "ok" {
			if strings.HasPrefix(got, "reject") {
				t.Errorf("%s: 得到 %s期望放行", c.name, got)
			}
			continue
		}
		if got != c.want+"\n" {
			t.Errorf("%s: 得到 %s期望 %s", c.name, got, c.want)
		}
	}
}
