package project

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// 交期随机对拍：对拍器照整批规则的集合写法逐条计算（期望集合减去已安排与结案、原因列表为空即已齐、可选值成对比较），
// 不复用被测实现的计数、位运算与前缀和；再核对计数守恒、汇总分区、前后对比反对称与超期报表分类次序，
// 并要求每种完成状态、来源、判定、汇总状态、变化种类与报表分类都被随机用例真实命中。

// dlvOBatch 是对拍器眼里一个批次的整批交付：finish 只在 hasFinish 时有意义，whole 是整批完工时刻成立。
type dlvOBatch struct {
	due       wire.DlvDueKind
	deadline  int64
	state     wire.DlvCompletion
	source    wire.DlvSource
	hasFinish bool
	finish    int64
	reasons   []string
	scheduled []int
	missing   []int
	deferred  []int
	ordinary  []int
}

func (b dlvOBatch) whole() bool { return b.state == wire.DlvCompletionComplete && b.hasFinish }

// known/overdue/delay 是 evaluate 的结论：整批完工时刻成立且有明确交期才判得出。
func (b dlvOBatch) known() bool { return b.whole() && b.due == wire.DlvDueSpecified }

func (b dlvOBatch) overdue() bool { return b.known() && b.finish >= b.deadline }

func (b dlvOBatch) delay() int64 {
	if !b.overdue() {
		return 0
	}
	return b.finish - b.deadline
}

func (b dlvOBatch) risk() wire.DlvRisk {
	switch {
	case b.due == wire.DlvDueUnspecified:
		return wire.DlvRiskNotApplicable
	case b.overdue():
		return wire.DlvRiskOverdue
	case b.known():
		return wire.DlvRiskOnTime
	}
	return wire.DlvRiskUnknown
}

func dlvIndices(n int, keep func(int) bool) []int {
	var out []int
	for i := range n {
		if keep(i) {
			out = append(out, i)
		}
	}
	return out
}

func dlvMinus(a, b []int) []int {
	var out []int
	for _, x := range a {
		if !slices.Contains(b, x) {
			out = append(out, x)
		}
	}
	return out
}

func dlvSubset(a, b []int) bool {
	for _, x := range a {
		if !slices.Contains(b, x) {
			return false
		}
	}
	return true
}

func dlvOracleCover(b wire.DlvBatchInputRow, ops []wire.DlvOperationInputRow) dlvOBatch {
	n := len(ops)
	expected := dlvIndices(n, func(int) bool { return true })
	closed := dlvIndices(n, func(i int) bool { return ops[i].ClosedOut })
	tasks := dlvIndices(n, func(i int) bool { return ops[i].HasTask })
	actual := dlvIndices(n, func(i int) bool { return ops[i].Actual })
	scheduled := dlvMinus(tasks, closed)
	missing := dlvMinus(dlvMinus(expected, scheduled), closed)
	deferred := dlvIndices(n, func(i int) bool { return slices.Contains(missing, i) && ops[i].Deferred })
	ordinary := dlvMinus(missing, deferred)
	var reasons []string
	if b.Uncertain {
		reasons = append(reasons, "batch_issue")
	}
	if len(ordinary) > 0 {
		reasons = append(reasons, "operations_unscheduled")
	}
	if len(deferred) > 0 {
		reasons = append(reasons, "material_deferred")
	}
	if b.SavedIncomplete && !(len(deferred) > 0 && len(ordinary) == 0) {
		reasons = append(reasons, "saved_plan_incomplete")
	}
	out := dlvOBatch{due: b.DueKind, deadline: b.DeadlineUs, source: wire.DlvSourcePlanned, reasons: reasons,
		scheduled: scheduled, missing: missing, deferred: deferred, ordinary: ordinary}
	switch {
	case len(reasons) == 0:
		out.state = wire.DlvCompletionComplete
	case len(deferred) > 0 && len(ordinary) == 0 && !b.Uncertain:
		out.state = wire.DlvCompletionDeferred
	case len(ordinary) > 0 || b.SavedIncomplete:
		out.state = wire.DlvCompletionIncomplete
	default:
		out.state = wire.DlvCompletionUnknown
	}
	if b.Uncertain {
		return out
	}
	for _, i := range tasks {
		if !out.hasFinish || ops[i].FinishUs > out.finish {
			out.hasFinish, out.finish = true, ops[i].FinishUs
		}
	}
	if dlvSubset(expected, closed) {
		out.source = wire.DlvSourceClosedOutActual
	} else if dlvSubset(expected, append(slices.Clone(closed), actual...)) {
		out.source = wire.DlvSourceCompletedActual
	}
	return out
}

func dlvOracleBatches(req wire.ProjectRequest) []dlvOBatch {
	var out []dlvOBatch
	offset := 0
	for _, b := range req.DlvBatches {
		if b.Kind == wire.DlvBatchSettled {
			out = append(out, dlvOBatch{due: b.DueKind, deadline: b.DeadlineUs, state: b.Completion, source: b.Source,
				hasFinish: b.HasFinish, finish: b.FinishUs})
			continue
		}
		out = append(out, dlvOracleCover(b, req.DlvOperations[offset:offset+int(b.OpCount)]))
		offset += int(b.OpCount)
	}
	return out
}

func dlvOracleSummary(rows []dlvOBatch) wire.DlvSummaryRow {
	var s wire.DlvSummaryRow
	var eligible, known []dlvOBatch
	for _, r := range rows {
		if r.due == wire.DlvDueSpecified {
			eligible = append(eligible, r)
		}
		if r.due == wire.DlvDueUnspecified {
			s.ExcludedCount++
		}
		if r.due == wire.DlvDueInvalid {
			s.InvalidCount++
		}
	}
	for _, r := range eligible {
		if r.risk() == wire.DlvRiskOnTime || r.risk() == wire.DlvRiskOverdue {
			known = append(known, r)
		}
	}
	s.EligibleCount, s.KnownCount = uint32(len(eligible)), uint32(len(known))
	s.EvaluationCount = uint32(len(eligible)) + s.InvalidCount
	s.UnknownCount = s.EvaluationCount - s.KnownCount
	for _, r := range known {
		if r.overdue() {
			s.KnownOverdueCount++
		}
		s.TardinessUs += r.delay()
	}
	s.KnownOnTimeCount = s.KnownCount - s.KnownOverdueCount
	for _, r := range rows {
		if r.state == wire.DlvCompletionComplete && r.source != wire.DlvSourceClosedOutActual {
			s.CompleteCount++
		}
		if r.source == wire.DlvSourceClosedOutActual {
			s.ClosedOutCount++
		}
		if r.source == wire.DlvSourceCompletedActual {
			s.CompletedActualCount++
		}
		if r.state == wire.DlvCompletionDeferred {
			s.DeferredCount++
		}
	}
	s.IncompleteCount = uint32(len(rows)) - s.CompleteCount - s.ClosedOutCount
	switch {
	case s.EvaluationCount == 0:
		s.State = wire.DlvSummaryNotApplicable
	case s.UnknownCount == 0:
		s.State = wire.DlvSummaryComplete
	case s.KnownCount > 0:
		s.State = wire.DlvSummaryPartial
	default:
		s.State = wire.DlvSummaryUnavailable
	}
	return s
}

// dlvOptInt 是可缺的整数：两侧都给出才有差值。
type dlvOptInt struct {
	has bool
	v   int64
}

func dlvOracleCompare(before, after dlvOBatch) wire.DlvPairDeltaRow {
	finishOf := func(r dlvOBatch) dlvOptInt {
		if !r.whole() {
			return dlvOptInt{}
		}
		return dlvOptInt{true, r.finish}
	}
	delayOf := func(r dlvOBatch) dlvOptInt { return dlvOptInt{r.known(), r.delay()} }
	first, second := delayOf(before), delayOf(after)
	src := before.source
	if src != after.source || (src != wire.DlvSourcePlanned && (finishOf(before) != finishOf(after) || first != second)) {
		return wire.DlvPairDeltaRow{ChangeKinds: wire.DlvChangeUnknown}
	}
	d := wire.DlvPairDeltaRow{Comparable: true}
	if first.has && second.has {
		d.HasDelayDelta, d.DelayDeltaUs = true, second.v-first.v
	}
	oldFinish, newFinish := finishOf(before), finishOf(after)
	if oldFinish.has && newFinish.has {
		d.HasFinishDelta, d.FinishDeltaUs = true, newFinish.v-oldFinish.v
	}
	var kinds []uint8
	if d.HasFinishDelta && d.FinishDeltaUs < 0 {
		kinds = append(kinds, wire.DlvChangeEarlier)
	} else if d.HasFinishDelta && d.FinishDeltaUs > 0 {
		kinds = append(kinds, wire.DlvChangeLater)
	}
	if before.known() && after.known() {
		if after.overdue() && !before.overdue() {
			kinds = append(kinds, wire.DlvChangeNewOverdue)
		} else if before.overdue() && !after.overdue() {
			kinds = append(kinds, wire.DlvChangeRelievedOverdue)
		}
	}
	if before.state != wire.DlvCompletionUnknown && after.state != wire.DlvCompletionUnknown {
		beforeDone, afterDone := before.state == wire.DlvCompletionComplete, after.state == wire.DlvCompletionComplete
		if afterDone && !beforeDone {
			kinds = append(kinds, wire.DlvChangeCompletionImproved)
		} else if beforeDone && !afterDone {
			kinds = append(kinds, wire.DlvChangeCompletionWorsened)
		}
	}
	if len(kinds) == 0 {
		if !d.HasFinishDelta || before.due == wire.DlvDueInvalid || after.due == wire.DlvDueInvalid {
			kinds = append(kinds, wire.DlvChangeUnknown)
		} else {
			kinds = append(kinds, wire.DlvChangeUnchanged)
		}
	}
	for _, k := range kinds {
		d.ChangeKinds |= k
	}
	return d
}

func dlvOracleOverdue(rows []dlvOBatch, members []wire.DlvBatchRefRow, asOf int64) []wire.DlvOverdueItemRow {
	var finished, invalid, unscheduled []wire.DlvOverdueItemRow
	for _, m := range members {
		r := rows[m.BatchIdx]
		if r.due == wire.DlvDueInvalid {
			invalid = append(invalid, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: wire.DlvOverdueInvalidDue})
			continue
		}
		if r.whole() {
			if r.due != wire.DlvDueSpecified || r.finish < r.deadline {
				continue
			}
			bucket := wire.DlvOverduePlanned
			if r.source != wire.DlvSourcePlanned {
				bucket = wire.DlvOverdueActual
			}
			finished = append(finished, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: bucket, DelayUs: r.finish - r.deadline})
			continue
		}
		if r.due != wire.DlvDueSpecified || asOf < r.deadline {
			continue
		}
		unscheduled = append(unscheduled, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: wire.DlvOverdueUnscheduled, DelayUs: asOf - r.deadline})
	}
	return slices.Concat(finished, invalid, unscheduled)
}

func dlvOracleDelivery(req wire.ProjectRequest) wire.ProjectResponse {
	rows := dlvOracleBatches(req)
	var resp wire.ProjectResponse
	for _, r := range rows {
		v := wire.DlvVerdictRow{Completion: r.state, Source: r.source, Risk: r.risk(), HasFinish: r.hasFinish, FinishUs: r.finish,
			ScheduledCount: uint32(len(r.scheduled)), UnscheduledCount: uint32(len(r.missing)),
			DeferredCount: uint32(len(r.deferred)), OrdinaryUnscheduledCount: uint32(len(r.ordinary))}
		if r.known() {
			v.DelayUs, v.SlackUs = r.delay(), r.deadline-r.finish
		}
		for _, reason := range r.reasons {
			if i := slices.Index(dlvReasonNames, reason); i >= 0 {
				v.Reasons |= 1 << i
			}
		}
		resp.DlvVerdicts = append(resp.DlvVerdicts, v)
	}
	offset := 0
	for _, g := range req.DlvSummaryGroups {
		var group []dlvOBatch
		for _, m := range req.DlvSummaryMembers[offset : offset+int(g.MemberCount)] {
			group = append(group, rows[m.BatchIdx])
		}
		offset += int(g.MemberCount)
		resp.DlvSummaries = append(resp.DlvSummaries, dlvOracleSummary(group))
	}
	for _, p := range req.DlvPairs {
		resp.DlvPairDeltas = append(resp.DlvPairDeltas, dlvOracleCompare(rows[p.BeforeIdx], rows[p.AfterIdx]))
	}
	resp.DlvOverdueItems = dlvOracleOverdue(rows, req.DlvOverdueMembers, req.DlvAsOfUs)
	return resp
}

// dlvRandomDelivery 造一帧交期请求：时刻集中在截止 ±1µs 与整点附近，交期、完成与来源各取值都能出现。
func dlvRandomDelivery(r *splitMix) wire.ProjectRequest {
	instants := []int64{dlvDeadline - hourUs, dlvDeadline - 1, dlvDeadline, dlvDeadline + 1, dlvDeadline + 2*hourUs}
	pick := func() int64 { return instants[r.intn(len(instants))] }
	dues := []dlvDueSpec{dlvDueAt(dlvDeadline), dlvDueAt(dlvDeadline + hourUs), dlvUnspecifiedDue, dlvInvalidDue}
	var batches []dlvDbatch
	for range 1 + r.intn(6) {
		d := dues[r.intn(len(dues))]
		if r.intn(4) == 0 {
			var finish []int64
			if r.intn(3) > 0 {
				finish = append(finish, pick())
			}
			batches = append(batches, dlvSettledAt(d, wire.DlvCompletion(r.intn(4)), wire.DlvSource(r.intn(3)), finish...))
			continue
		}
		var ops []wire.DlvOperationInputRow
		for range r.intn(5) {
			op := wire.DlvOperationInputRow{HasTask: r.intn(3) > 0, ClosedOut: r.intn(4) == 0, Deferred: r.intn(3) == 0, Actual: r.intn(3) == 0}
			if op.HasTask {
				op.FinishUs = pick()
			}
			ops = append(ops, op)
		}
		b := dlvCovered(d, ops...)
		b.row.Uncertain, b.row.SavedIncomplete = r.intn(5) == 0, r.intn(5) == 0
		batches = append(batches, b)
	}
	req := dlvDeliveryRequest(batches...)
	n := uint32(len(batches))
	for range r.intn(4) {
		var group []uint32
		for i := range n {
			if r.intn(2) == 0 {
				group = append(group, i)
			}
		}
		req = dlvWithGroups(req, group)
	}
	for range r.intn(5) {
		req.DlvPairs = append(req.DlvPairs, wire.DlvPairRow{BeforeIdx: uint32(r.intn(int(n))), AfterIdx: uint32(r.intn(int(n)))})
	}
	for i := range n {
		if r.intn(3) > 0 {
			req.DlvOverdueMembers = append(req.DlvOverdueMembers, wire.DlvBatchRefRow{BatchIdx: i})
		}
	}
	req.DlvAsOfUs = pick()
	return req
}

// dlvSwappedKinds 是前后两侧对调后的变化种类：方向成对互换，不变与未知原样。
func dlvSwappedKinds(k uint8) uint8 {
	pairs := [][2]uint8{{wire.DlvChangeEarlier, wire.DlvChangeLater}, {wire.DlvChangeNewOverdue, wire.DlvChangeRelievedOverdue},
		{wire.DlvChangeCompletionImproved, wire.DlvChangeCompletionWorsened}}
	out := k & (wire.DlvChangeUnchanged | wire.DlvChangeUnknown)
	for _, p := range pairs {
		if k&p[0] != 0 {
			out |= p[1]
		}
		if k&p[1] != 0 {
			out |= p[0]
		}
	}
	return out
}

func TestDeliveryMatchesOracle(t *testing.T) {
	r := splitMix{state: 20261214}
	hits := map[string]int{}
	for iter := range 4000 {
		req := dlvRandomDelivery(&r)
		resp, rejection, ok := Run(req)
		if !ok {
			t.Fatalf("用例 %d 被拒绝 %s subject=%d", iter, rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		want := dlvOracleDelivery(req)
		if !slices.Equal(resp.DlvVerdicts, want.DlvVerdicts) || !slices.Equal(resp.DlvSummaries, want.DlvSummaries) ||
			!slices.Equal(resp.DlvPairDeltas, want.DlvPairDeltas) || !slices.Equal(resp.DlvOverdueItems, want.DlvOverdueItems) {
			t.Fatalf("用例 %d 与对拍器不符:\n得到:\n%s期望:\n%s", iter, dlvRenderDelivery(resp), dlvRenderDelivery(want))
		}
		offset := 0
		for i, b := range req.DlvBatches {
			v := resp.DlvVerdicts[i]
			hits["completion "+dlvCompletionNames[v.Completion]]++
			hits["source "+dlvSourceNames[v.Source]]++
			hits["risk "+dlvRiskNames[v.Risk]]++
			if b.Kind == wire.DlvBatchSettled {
				continue
			}
			ops := req.DlvOperations[offset : offset+int(b.OpCount)]
			offset += int(b.OpCount)
			closed := uint32(len(dlvIndices(len(ops), func(j int) bool { return ops[j].ClosedOut })))
			if v.ScheduledCount+v.UnscheduledCount+closed != b.OpCount || v.UnscheduledCount != v.DeferredCount+v.OrdinaryUnscheduledCount {
				t.Fatalf("用例 %d 批次 %d 工序计数不守恒: %+v", iter, i, v)
			}
		}
		for g, s := range resp.DlvSummaries {
			members := req.DlvSummaryGroups[g].MemberCount
			if s.EligibleCount+s.ExcludedCount+s.InvalidCount != members || s.CompleteCount+s.IncompleteCount+s.ClosedOutCount != members {
				t.Fatalf("用例 %d 汇总 %d 分区不守恒: %+v", iter, g, s)
			}
			hits["summary "+dlvSummaryNames[s.State]]++
		}
		rev := req
		rev.DlvPairs = nil
		for _, p := range req.DlvPairs {
			rev.DlvPairs = append(rev.DlvPairs, wire.DlvPairRow{BeforeIdx: p.AfterIdx, AfterIdx: p.BeforeIdx})
		}
		reversed, _, _ := Run(rev)
		for i, d := range resp.DlvPairDeltas {
			back := reversed.DlvPairDeltas[i]
			if back.Comparable != d.Comparable || back.HasFinishDelta != d.HasFinishDelta || back.FinishDeltaUs != -d.FinishDeltaUs ||
				back.HasDelayDelta != d.HasDelayDelta || back.DelayDeltaUs != -d.DelayDeltaUs || back.ChangeKinds != dlvSwappedKinds(d.ChangeKinds) {
				t.Fatalf("用例 %d 配对 %d 对调后不反对称: %+v / %+v", iter, i, d, back)
			}
			if !d.Comparable {
				hits["incomparable"]++
			}
			for bit, name := range dlvChangeNames {
				if d.ChangeKinds&(1<<bit) != 0 {
					hits["change "+name]++
				}
			}
		}
		rank := map[wire.DlvOverdueBucket]int{wire.DlvOverdueActual: 0, wire.DlvOverduePlanned: 0, wire.DlvOverdueInvalidDue: 1, wire.DlvOverdueUnscheduled: 2}
		for i, item := range resp.DlvOverdueItems {
			hits["bucket "+dlvBucketNames[item.Bucket]]++
			if i > 0 && rank[resp.DlvOverdueItems[i-1].Bucket] > rank[item.Bucket] {
				t.Fatalf("用例 %d 超期报表分类次序错乱: %+v", iter, resp.DlvOverdueItems)
			}
		}
	}
	var want []string
	for _, name := range dlvCompletionNames {
		want = append(want, "completion "+name)
	}
	for _, name := range dlvSourceNames {
		want = append(want, "source "+name)
	}
	for _, name := range dlvRiskNames {
		want = append(want, "risk "+name)
	}
	for _, name := range dlvSummaryNames {
		want = append(want, "summary "+name)
	}
	for _, name := range dlvChangeNames {
		want = append(want, "change "+name)
	}
	for _, name := range dlvBucketNames {
		want = append(want, "bucket "+name)
	}
	want = append(want, "incomparable")
	for _, name := range want {
		if hits[name] == 0 {
			t.Errorf("随机用例没有命中 %s", name)
		}
	}
}
