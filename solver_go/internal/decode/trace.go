package decode

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
)

// OpBlocker 记录放行时刻与最后一次避让的可移动阻塞者：MachBlocker 为 -1 表示机台侧无可移动阻塞者，OperBlockers 收集人员侧覆盖
// 阻塞点的可移动工序集合；HasRelease 标明该工序已有放行时刻（已排或根因失败）。
type OpBlocker struct {
	ReleaseUs    int64
	MachBlocker  int32
	OperBlockers slot.BlockerSet
	HasRelease   bool
}

// TraceBlockers 按真实派工顺序回放已选配对与合并外协组块，返回各工序的放行时刻与资源阻塞者。
func TraceBlockers(c *model.CardEnv, dec Decision, out *Outcome) []OpBlocker {
	rows := c.Request().SolveOps
	d := decoder{
		c: *c, graph: dec.usesGraph(c), timelines: make([]slot.Timeline, c.ResourceCount()),
		groups: make([]groupBlock, len(c.Request().SolveExtGroups)),
	}
	for r := range d.timelines {
		d.timelines[r].Init(c.Capacity(model.ResourceID(r)))
	}
	if d.graph {
		d.lower = make([]int64, c.OpCount())
	} else {
		d.progress = make([]int64, len(c.Request().SolveBatches))
	}
	d.injectTiming()
	trace := make([]OpBlocker, c.OpCount())
	for i := range trace {
		trace[i].MachBlocker = -1
	}
	for _, r := range out.Results {
		op := r.OpIdx
		row := rows[op]
		entry := &trace[op]
		entry.HasRelease = true
		if row.External {
			entry.ReleaseUs = r.StartUs
			if row.HasExtGroup && !d.groups[row.ExtGroupIdx].set {
				d.groups[row.ExtGroupIdx] = groupBlock{set: true, startUs: r.StartUs, endUs: r.EndUs}
			}
		} else {
			m, p := c.ResultResources(r)
			probe := d.probe(op, resourcePair{m, p}, d.prevEnd(op))
			entry.ReleaseUs = probe.ReleaseUs
			if probe.WorkUs > 0 {
				_, entry.MachBlocker, entry.OperBlockers = slot.PlaceWithBlockers(c, probe, &d.timelines[m], &d.timelines[p])
				d.occupy(m, p, r.StartUs, r.EndUs, int32(op))
			}
		}
		if d.graph {
			for _, succ := range c.DispatchSuccs(int(op)) {
				d.lower[succ] = max(d.lower[succ], r.EndUs)
			}
		} else {
			d.progress[row.BatchIdx] = max(d.progress[row.BatchIdx], r.EndUs)
		}
	}
	for _, f := range out.Failures {
		if f.HasSourceOp {
			continue
		}
		row := rows[f.OpIdx]
		rel := max(d.prevEnd(f.OpIdx), c.ReleaseUs(int(f.OpIdx)))
		if row.External && row.HasExtGroup {
			if g := d.groups[row.ExtGroupIdx]; g.set && g.endUs == f.EstimatedEndUs {
				rel = g.startUs
			}
		}
		trace[f.OpIdx].ReleaseUs, trace[f.OpIdx].HasRelease = rel, true
	}
	return trace
}
