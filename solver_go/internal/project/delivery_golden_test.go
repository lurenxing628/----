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
		{"结案工序上的任务也参与完工时刻，但结案工序不计入已安排", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(9, 0)), dlvOpClosedTask(hm(30, 0))),
		}, `
batch 0 complete planned overdue finish=d+1 06:00 delay=6h slack=-6h sched=1 unsched=0 deferred=0 ordinary=0 reasons=-`},
		{"全部结案按结案实绩交付，结案加实绩按完工实绩交付，有一道只是计划就按计划", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosed(), dlvOpClosedTask(hm(8, 0))),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosed(), dlvOpActual(hm(23, 0))),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(20, 0)), dlvOpTask(hm(21, 0))),
		}, `
batch 0 complete closed_out_actual on_time finish=08:00 delay=0 slack=16h sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 complete completed_actual on_time finish=23:00 delay=0 slack=1h sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 2 complete planned on_time finish=21:00 delay=0 slack=3h sched=2 unsched=0 deferred=0 ordinary=0 reasons=-`},
		{"没有工序的批次已齐、按结案实绩交付，没有完工时刻判不出", []dlvDbatch{dlvCovered(dlvDueAt(dlvDeadline))}, `
batch 0 complete closed_out_actual unknown finish=- delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-`},
		{"普通未安排为未齐，只缺待料为待料，两者都有为未齐，都照给部分完工", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(10, 0)), dlvOpMissing()),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(11, 0)), dlvOpDeferred()),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(12, 0)), dlvOpDeferred(), dlvOpMissing(), dlvOpMissing()),
		}, `
batch 0 incomplete planned unknown finish=10:00 delay=0 slack=0 sched=1 unsched=1 deferred=0 ordinary=1 reasons=operations_unscheduled
batch 1 deferred planned unknown finish=11:00 delay=0 slack=0 sched=1 unsched=1 deferred=1 ordinary=0 reasons=material_deferred
batch 2 incomplete planned unknown finish=12:00 delay=0 slack=0 sched=1 unsched=3 deferred=1 ordinary=2 reasons=operations_unscheduled,material_deferred`},
		{"保存的方案不完整：工序都齐为未齐；只缺待料仍是待料且不另记原因", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(10, 0))).savedIncomplete(),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpDeferred()).savedIncomplete(),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpMissing()).savedIncomplete(),
		}, `
batch 0 incomplete planned unknown finish=10:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=saved_plan_incomplete
batch 1 deferred planned unknown finish=- delay=0 slack=0 sched=0 unsched=1 deferred=1 ordinary=0 reasons=material_deferred
batch 2 incomplete planned unknown finish=- delay=0 slack=0 sched=0 unsched=1 deferred=0 ordinary=1 reasons=operations_unscheduled,saved_plan_incomplete`},
		{"有阻止声明完成的原因时不给完工时刻、来源按计划；只缺待料也是未知，有普通未安排是未齐", []dlvDbatch{
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosedTask(hm(8, 0))).uncertain(),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(9, 0)), dlvOpDeferred()).uncertain(),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(9, 0)), dlvOpMissing()).uncertain(),
			dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(9, 0))).uncertain().savedIncomplete(),
		}, `
batch 0 unknown planned unknown finish=- delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 unknown planned unknown finish=- delay=0 slack=0 sched=1 unsched=1 deferred=1 ordinary=0 reasons=material_deferred
batch 2 incomplete planned unknown finish=- delay=0 slack=0 sched=1 unsched=1 deferred=0 ordinary=1 reasons=operations_unscheduled
batch 3 incomplete planned unknown finish=- delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=saved_plan_incomplete`},
		{"未指定交期不适用，交期写法异常判不出", []dlvDbatch{
			dlvCovered(dlvUnspecifiedDue, dlvOpTask(hm(30, 0))), dlvCovered(dlvInvalidDue, dlvOpTask(hm(30, 0))),
			dlvCovered(dlvUnspecifiedDue, dlvOpMissing()),
		}, `
batch 0 complete planned not_applicable finish=d+1 06:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 complete planned unknown finish=d+1 06:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 2 incomplete planned not_applicable finish=- delay=0 slack=0 sched=0 unsched=1 deferred=0 ordinary=1 reasons=operations_unscheduled`},
		{"Settled 行照给定事实判定，部分完工照样回显", []dlvDbatch{
			dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourceCompletedActual, hm(26, 0)),
			dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionIncomplete, wire.DlvSourcePlanned, hm(20, 0)),
			dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourceClosedOutActual),
			dlvSettledAt(dlvUnspecifiedDue, wire.DlvCompletionUnknown, wire.DlvSourcePlanned),
		}, `
batch 0 complete completed_actual overdue finish=d+1 02:00 delay=2h slack=-2h sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 incomplete planned unknown finish=20:00 delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 2 complete closed_out_actual unknown finish=- delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 3 unknown planned not_applicable finish=- delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-`},
	}
	for _, c := range cases {
		dlvCheckDeliveryGolden(t, c.name, dlvDeliveryRequest(c.batches...), c.want)
	}
}

func TestDeliveryGoldenSummaries(t *testing.T) {
	batches := []dlvDbatch{
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))),                               // 0 准时
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(26, 0))),                               // 1 超期 2h
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(27, 0)), dlvOpMissing()),               // 2 未齐，判不出
		dlvCovered(dlvInvalidDue, dlvOpTask(hm(9, 0))),                                        // 3 交期写法异常
		dlvCovered(dlvUnspecifiedDue, dlvOpTask(hm(9, 0))),                                    // 4 未指定交期
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosedTask(hm(25, 0))),                         // 5 结案实绩，超期 1h
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(24, 0))),                             // 6 完工实绩，恰在截止
		dlvCovered(dlvDueAt(dlvDeadline), dlvOpDeferred()),                                    // 7 待料
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionUnknown, wire.DlvSourcePlanned), // 8 无基线
	}
	req := dlvWithGroups(dlvDeliveryRequest(batches...),
		nil,
		[]uint32{0, 1, 2, 3, 4},
		[]uint32{3},
		[]uint32{0, 4},
		[]uint32{0, 1, 5, 6},
		[]uint32{7, 8},
		[]uint32{4},
	)
	want := `
batch 0 complete planned on_time finish=20:00 delay=0 slack=4h sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 1 complete planned overdue finish=d+1 02:00 delay=2h slack=-2h sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 2 incomplete planned unknown finish=d+1 03:00 delay=0 slack=0 sched=1 unsched=1 deferred=0 ordinary=1 reasons=operations_unscheduled
batch 3 complete planned unknown finish=09:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 4 complete planned not_applicable finish=09:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 5 complete closed_out_actual overdue finish=d+1 01:00 delay=1h slack=-1h sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
batch 6 complete completed_actual overdue finish=d+1 00:00 delay=0 slack=0 sched=1 unsched=0 deferred=0 ordinary=0 reasons=-
batch 7 deferred planned unknown finish=- delay=0 slack=0 sched=0 unsched=1 deferred=1 ordinary=0 reasons=material_deferred
batch 8 unknown planned unknown finish=- delay=0 slack=0 sched=0 unsched=0 deferred=0 ordinary=0 reasons=-
summary 0 not_applicable eligible=0 excluded=0 invalid=0 evaluated=0 known=0 unknown=0 overdue=0 on_time=0 tardiness=0 complete=0 incomplete=0 closed_out=0 completed_actual=0 deferred=0
summary 1 partial eligible=3 excluded=1 invalid=1 evaluated=4 known=2 unknown=2 overdue=1 on_time=1 tardiness=2h complete=4 incomplete=1 closed_out=0 completed_actual=0 deferred=0
summary 2 unavailable eligible=0 excluded=0 invalid=1 evaluated=1 known=0 unknown=1 overdue=0 on_time=0 tardiness=0 complete=1 incomplete=0 closed_out=0 completed_actual=0 deferred=0
summary 3 complete eligible=1 excluded=1 invalid=0 evaluated=1 known=1 unknown=0 overdue=0 on_time=1 tardiness=0 complete=2 incomplete=0 closed_out=0 completed_actual=0 deferred=0
summary 4 complete eligible=4 excluded=0 invalid=0 evaluated=4 known=4 unknown=0 overdue=3 on_time=1 tardiness=3h complete=3 incomplete=0 closed_out=1 completed_actual=1 deferred=0
summary 5 unavailable eligible=2 excluded=0 invalid=0 evaluated=2 known=0 unknown=2 overdue=0 on_time=0 tardiness=0 complete=0 incomplete=2 closed_out=0 completed_actual=0 deferred=1
summary 6 not_applicable eligible=0 excluded=1 invalid=0 evaluated=0 known=0 unknown=0 overdue=0 on_time=0 tardiness=0 complete=1 incomplete=0 closed_out=0 completed_actual=0 deferred=0`
	dlvCheckDeliveryGolden(t, "汇总", req, want)
}

func TestDeliveryGoldenPairs(t *testing.T) {
	cases := []struct {
		name          string
		before, after dlvDbatch
		want          string
	}{
		{"提前并解除超期", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(25, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(23, 0))),
			`pair 0 comparable=true finish=-2h delay=-1h kinds=earlier,relieved_overdue`},
		{"推后并新增超期", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(23, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(26, 0))),
			`pair 0 comparable=true finish=3h delay=2h kinds=later,new_overdue`},
		{"一直超期只记推后", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(25, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(26, 0))),
			`pair 0 comparable=true finish=1h delay=1h kinds=later`},
		{"一直准时只记提前", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(22, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(21, 0))),
			`pair 0 comparable=true finish=-1h delay=0 kinds=earlier`},
		{"完工不变记不变", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(25, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(25, 0))),
			`pair 0 comparable=true finish=0 delay=0 kinds=unchanged`},
		{"由未齐变齐", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0)), dlvOpMissing()), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0)), dlvOpTask(hm(21, 0))),
			`pair 0 comparable=true finish=- delay=- kinds=completion_improved`},
		{"由齐变待料", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpDeferred()),
			`pair 0 comparable=true finish=- delay=- kinds=completion_worsened`},
		{"一侧完成状态未知不记齐变化，完工变化缺失记未知", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))).uncertain(), dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))),
			`pair 0 comparable=true finish=- delay=- kinds=unknown`},
		{"交期写法异常时完工不变也记未知", dlvCovered(dlvInvalidDue, dlvOpTask(hm(20, 0))), dlvCovered(dlvInvalidDue, dlvOpTask(hm(20, 0))),
			`pair 0 comparable=true finish=0 delay=- kinds=unknown`},
		{"后一侧交期写法异常同样记未知", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))), dlvCovered(dlvInvalidDue, dlvOpTask(hm(20, 0))),
			`pair 0 comparable=true finish=0 delay=- kinds=unknown`},
		{"交付来源不同不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpTask(hm(20, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(20, 0))),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
		{"同为完工实绩且完工与拖期都没变可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(26, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(26, 0))),
			`pair 0 comparable=true finish=0 delay=0 kinds=unchanged`},
		{"同为完工实绩而完工变了不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(20, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(21, 0))),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
		{"同为完工实绩、完工没变而交期改了导致拖期变了不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(26, 0))), dlvCovered(dlvDueAt(hm(25, 0)), dlvOpActual(hm(26, 0))),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
		{"同为完工实绩、一侧判不出拖期不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpActual(hm(26, 0))), dlvCovered(dlvInvalidDue, dlvOpActual(hm(26, 0))),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
		{"同为结案实绩而一侧已齐一侧不完整不可比", dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosedTask(hm(20, 0))), dlvCovered(dlvDueAt(dlvDeadline), dlvOpClosedTask(hm(20, 0))).savedIncomplete(),
			`pair 0 comparable=false finish=- delay=- kinds=unknown`},
		{"同为结案实绩、两侧都判不出拖期且完工没变可比", dlvCovered(dlvInvalidDue, dlvOpClosedTask(hm(20, 0))), dlvCovered(dlvInvalidDue, dlvOpClosedTask(hm(20, 0))),
			`pair 0 comparable=true finish=0 delay=- kinds=unknown`},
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

func TestDeliveryGoldenOverdueReport(t *testing.T) {
	asOf := hm(26, 0)
	batches := []dlvDbatch{
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourcePlanned, hm(25, 0)),           // 0 预计超期 1h
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourceCompletedActual, dlvDeadline), // 1 实际超期 0
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourcePlanned, dlvDeadline-1),       // 2 准时，不上榜
		dlvSettledAt(dlvInvalidDue, wire.DlvCompletionComplete, wire.DlvSourcePlanned, hm(30, 0)),                   // 3 交期写法异常
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionIncomplete, wire.DlvSourcePlanned),                    // 4 未排程超期 2h
		dlvSettledAt(dlvDueAt(asOf+1), wire.DlvCompletionIncomplete, wire.DlvSourcePlanned),                         // 5 截止未到，不上榜
		dlvSettledAt(dlvUnspecifiedDue, wire.DlvCompletionComplete, wire.DlvSourcePlanned, hm(30, 0)),               // 6 未指定交期，不上榜
		dlvSettledAt(dlvUnspecifiedDue, wire.DlvCompletionIncomplete, wire.DlvSourcePlanned),                        // 7 未指定交期，不上榜
		dlvSettledAt(dlvDueAt(asOf), wire.DlvCompletionIncomplete, wire.DlvSourcePlanned),                           // 8 恰在截止，未排程超期 0
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourceClosedOutActual, hm(27, 0)),   // 9 结案实绩超期 3h
		dlvSettledAt(dlvInvalidDue, wire.DlvCompletionIncomplete, wire.DlvSourcePlanned),                            // 10 交期写法异常
		dlvSettledAt(dlvDueAt(dlvDeadline), wire.DlvCompletionComplete, wire.DlvSourcePlanned),                      // 11 已齐无完工时刻，按查询时刻
	}
	req := dlvDeliveryRequest(batches...)
	req.DlvAsOfUs = asOf
	for _, idx := range []uint32{11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0} {
		req.DlvOverdueMembers = append(req.DlvOverdueMembers, wire.DlvBatchRefRow{BatchIdx: idx})
	}
	resp, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("被拒绝 %s", rejectNames[rejection.Code])
	}
	resp.DlvVerdicts = nil
	want := `overdue batch=9 actual delay=3h
overdue batch=1 actual delay=0
overdue batch=0 planned delay=1h
overdue batch=10 invalid_due delay=0
overdue batch=3 invalid_due delay=0
overdue batch=11 unscheduled delay=2h
overdue batch=8 unscheduled delay=0
overdue batch=4 unscheduled delay=2h
`
	if got := dlvRenderDelivery(resp); got != want {
		t.Errorf("超期报表:\n得到:\n%s期望:\n%s", got, want)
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
