package decode

import (
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// tally 是评估按批次的计数缓冲：expected 是期望工序数，scheduled 是有结果的工序数，evidence 是有失败证据，finish 是结果的最晚
// 完工（scheduled 为 0 时无意义）。
type tally struct {
	expected  []uint32
	scheduled []uint32
	evidence  []bool
	finish    []int64
}

func newTally(nb int) tally {
	return tally{expected: make([]uint32, nb), scheduled: make([]uint32, nb), evidence: make([]bool, nb), finish: make([]int64, nb)}
}

// evaluate 给出本趟的精确目标指标与评分范围：
//   - 期望工序是本卡解码目标（CardEnv.Expected：待排减去保留底盘，含求解前隔离）加上本卡固定安排；有结果（固定安排或本趟排出）即
//     完成。批次未完工：没有期望工序、有期望工序没出结果，或有失败证据（失败明细或求解前隔离）。没有未完工批次是 Complete；未完工
//     批次都有失败证据是 PartialKnown，否则 PartialUnknown。
//   - 拖期只算已完工、交期有限的批次：批次完工（结果的最晚完工）不早于交期排他时刻即超期，拖期是两者之差，加权拖期再乘优先级权重。
//   - 制造跨度是全部结果（含固定安排与外协）的最晚完工减最早开工；失败数含求解前隔离的工序；未排批次是没有任何结果的批次。
//   - 评分范围：有结果的工序与完工批次。全部完工时它们就是期望工序与全部批次，范围完整（此时没有缺失与意外结果、失败数为 0）；目
//     标分量已知当且仅当不是 PartialUnknown。
func (d *decoder) evaluate() Outcome {
	req := d.c.Request()
	ops, batches := req.SolveOps, req.SolveBatches
	t := &d.tally
	clear(t.scheduled)
	clear(t.evidence)
	var minStart, maxEnd int64
	seen := false
	observe := func(op uint32, startUs, endUs int64) {
		b := ops[op].BatchIdx
		if t.scheduled[b] == 0 {
			t.finish[b] = endUs
		}
		t.scheduled[b]++
		t.finish[b] = max(t.finish[b], endUs)
		if !seen {
			minStart, maxEnd, seen = startUs, endUs, true
		}
		minStart, maxEnd = min(minStart, startUs), max(maxEnd, endUs)
	}
	for b := range batches {
		t.expected[b] = uint32(len(d.c.Expected(uint32(b))))
	}
	for _, s := range d.c.Seeds() {
		t.expected[ops[s.OpIdx].BatchIdx]++
		observe(s.OpIdx, s.StartUs, s.EndUs)
	}
	for _, r := range d.results {
		observe(r.OpIdx, r.StartUs, r.EndUs)
	}
	for _, f := range d.failures {
		t.evidence[ops[f.OpIdx].BatchIdx] = true
	}
	preExcluded := d.c.PreExclusions()
	for _, p := range preExcluded {
		t.evidence[ops[p.OpIdx].BatchIdx] = true
	}
	m := Metrics{
		FailedOps: d.failedOps + uint32(len(preExcluded)), MakespanUs: maxEnd - minStart, ChangeoverCount: d.countChangeovers(),
	}
	var scope Scope
	incomplete, unexplained := 0, false
	for b, batch := range batches {
		if t.scheduled[b] == 0 {
			m.UnscheduledBatches++
		}
		if t.expected[b] == 0 || t.scheduled[b] < t.expected[b] || t.evidence[b] {
			incomplete++
			unexplained = unexplained || !t.evidence[b]
			continue
		}
		if scope.CompleteBatches == nil {
			scope.CompleteBatches = make([]uint32, 0, len(batches))
		}
		scope.CompleteBatches = append(scope.CompleteBatches, uint32(b))
		if d.dueKnown[b] && t.finish[b] >= d.dueExclUs[b] {
			late := uint64(t.finish[b] - d.dueExclUs[b])
			m.OverdueCount++
			m.TotalTardiness = m.TotalTardiness.Add(num.U128{Lo: late})
			m.WeightedTardiness = m.WeightedTardiness.Add(num.Mul64(late, uint64(PriorityWeight(batch.Priority))))
		}
	}
	m.CompletedBatches = uint32(len(batches) - incomplete)
	switch {
	case incomplete == 0:
		m.CompletionKind = wire.SolveComplete
	case unexplained:
		m.CompletionKind = wire.SolvePartialUnknown
	default:
		m.CompletionKind = wire.SolvePartialKnown
	}
	if n := len(d.results) + len(d.c.Seeds()); n > 0 {
		scope.ScheduledOps = make([]uint32, 0, n)
		for i, done := range d.done {
			if done {
				scope.ScheduledOps = append(scope.ScheduledOps, uint32(i))
			}
		}
	}
	scope.IsComplete = m.CompletionKind == wire.SolveComplete
	scope.ComponentsKnown = m.CompletionKind != wire.SolvePartialUnknown
	return Outcome{Results: d.results, Failures: d.failures, Conflicts: d.conflicts, Metrics: m, Scope: scope}
}
