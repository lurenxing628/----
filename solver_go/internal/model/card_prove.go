package model

import (
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 本文件是 CMD_SOLVE 一张卡的求解前日历可达证明：只看本卡的活跃行（固定安排与尚未隔离的待排行）与它们之间的直接前道，可移动合并外
// 协组收缩成超节点（supernode.go），按超节点拓扑序推进最早完工下界；自制行按候选人员日历在统一视界（排产起日起 3660 个自然日，即
// calendar.SearchEndDay）与可达固定后道闭截止内推进，推不出的隔离并沿必经后道级联。

// proveInput 是一张卡求解前日历可达证明的输入（按工序行）：pending 是本卡待排（Pending − 保留底盘，不扣预隔离）；candidates 是本
// 卡自制待排行的候选（松弛工序按空预设），证明只读其中的人员集合（预设了人员的工序候选人员恰是该人员）；windows 是本卡固定端点；
// prior 是再证的起点（新卡为零值，松弛卡是被松弛卡的证明结论：已隔离的行不再参与）。
type proveInput struct {
	pending    []bool
	candidates [][]MachineCandidate
	windows    boundResult
	prior      proveResult
}

// proveResult 是日历可达证明的结论：excluded 是被隔离的行（含 prior 的），rows 是 prior.rows 之后接本次按证明推进顺序新增的
// 预隔离行，exhausted 是本次证明下自动派工工序的逐工序排除人员（视界内无足够班段的候选人员，ResourceID 升序；只在该工序还有
// 能排的人员时记）。
type proveResult struct {
	excluded  []bool
	rows      []wire.SolveCardPreExclusionRow
	exhausted [][]ResourceID
}

// proveNodes 是本卡证明拓扑的超节点序：活跃行（本卡固定安排与 excluded 之外的待排行）按处置行序（TopoOrder）参与收缩，活跃非固定
// 的外协组成员收缩成可移动合并外协组。
func (f *Frame) proveNodes(in proveInput, excluded []bool) []Supernode {
	ops := f.req.SolveOps
	var rows []SupernodeRow
	for _, i := range f.TopoOrder() {
		seeded := in.windows.rows[i].seeded
		if !seeded && (!in.pending[i] || excluded[i]) {
			continue
		}
		g := f.Group(i)
		g.Has = g.Has && !seeded && ops[i].External
		rows = append(rows, SupernodeRow{Row: i, Rank: ops[i].RefRank, Merge: g})
	}
	return Supernodes(rows, f.PredLists())
}

// prover 是一次证明的推进状态：帧与输入按值持有（切片与日历缓存同原件共用），earliest 是已推进行的最早完工（固定安排是它的完工），
// rootOf 是本次被隔离行的首个被隔离源头，people 是逐行候选人员的复用缓冲。
type prover struct {
	f        Frame
	in       proveInput
	res      proveResult
	earliest []int64
	rootOf   []int
	maxDay   int32
	people   []ResourceID
}

// proveCard 是一张卡的日历可达证明。
func (f *Frame) proveCard(in proveInput) proveResult {
	n := f.OpCount()
	p := prover{
		f: *f, in: in, earliest: make([]int64, n), rootOf: make([]int, n), maxDay: calendar.SearchEndDay(f.req.WindowStartUs),
		res: proveResult{excluded: make([]bool, n), rows: slices.Clone(in.prior.rows), exhausted: make([][]ResourceID, n)},
	}
	copy(p.res.excluded, in.prior.excluded)
	for _, nd := range f.proveNodes(in, p.res.excluded) {
		p.advance(nd)
	}
	return p.res
}

// advance 推进一个超节点：外部前道已被隔离的（取外部前道序里首个被隔离者的源头）整节点级联隔离；固定安排直接以完工定型。
func (p *prover) advance(nd Supernode) {
	row := nd.Members[0]
	if w := &p.in.windows.rows[row]; w.seeded {
		p.earliest[row] = w.seedEndUs
		return
	}
	for _, q := range nd.Outside {
		if p.res.excluded[q] {
			for _, m := range nd.Members {
				p.exclude(wire.SolveCardPreExclusionRow{
					OpIdx: uint32(m), Code: wire.SolvePreExcludePredecessorExcluded, HasRootOp: true, RootOpIdx: uint32(p.rootOf[q]),
				}, p.rootOf[q])
			}
			return
		}
	}
	if nd.Group {
		p.advanceGroup(nd)
		return
	}
	lower := p.lower(row, nd.Outside)
	finishBy, bounded := p.in.windows.finishBy(row)
	if op := &p.f.req.SolveOps[row]; op.External {
		p.settleExternal(nd.Members, lower+op.WorkUs, finishBy, bounded)
		return
	}
	p.advanceInternal(row, lower, finishBy, bounded)
}

// lower 是行 row 的最早开工下界：自身放行下界与外部前道最早完工之大者。走到这里的外部前道都已推进且未被隔离。
func (p *prover) lower(row int, outside []int) int64 {
	lower := p.in.windows.releaseUs(&p.f, row)
	for _, q := range outside {
		lower = max(lower, p.earliest[q])
	}
	return lower
}

// advanceGroup 推进一个可移动合并外协组：下界取各成员下界之大者，完工 = 下界 + 整组周期，截止取各成员截止之最早者。
func (p *prover) advanceGroup(nd Supernode) {
	lower := p.lower(nd.Members[0], nd.Outside)
	var finishBy int64
	bounded := false
	for _, m := range nd.Members {
		lower = max(lower, p.in.windows.releaseUs(&p.f, m))
		if fb, ok := p.in.windows.finishBy(m); ok {
			if !bounded {
				finishBy = fb
			}
			finishBy, bounded = min(finishBy, fb), true
		}
	}
	total := p.f.req.SolveExtGroups[p.f.req.SolveOps[nd.Members[0]].ExtGroupIdx].TotalUs
	p.settleExternal(nd.Members, lower+total, finishBy, bounded)
}

// settleExternal 定型外协（单道或合并组成员）的最早完工 finishUs；越过闭截止时各成员按固定后道截止隔离，各自是源头。
func (p *prover) settleExternal(members []int, finishUs, finishBy int64, bounded bool) {
	if bounded && finishUs > finishBy {
		for _, m := range members {
			p.exclude(wire.SolveCardPreExclusionRow{
				OpIdx: uint32(m), Code: wire.SolvePreExcludeFixedSuccessorDeadline,
				HasEstimatedEnd: true, EstimatedEndUs: finishUs, HasDeadline: true, DeadlineUs: finishBy,
			}, m)
		}
		return
	}
	for _, m := range members {
		p.earliest[m] = finishUs
	}
}

// advanceInternal 推进一道自制行：逐个候选人员按其日历有界推进，取视界与截止内的最早完工；有人能排时只把视界内无足够班段的人员
// 记为本工序排除人员（截止竞争项留给解码判定）；都排不了时，有人因真实班段越过截止即按固定后道截止隔离（估算完工取越界者里已推
// 出完工的最早者），否则按视界内无工作时间隔离。
func (p *prover) advanceInternal(row int, lower, finishBy int64, bounded bool) {
	people := p.people[:0]
	for _, mc := range p.in.candidates[row] {
		for _, o := range mc.Operators {
			people = append(people, o.Operator)
		}
	}
	slices.Sort(people)
	people = slices.Compact(people)
	p.people = people
	op := &p.f.req.SolveOps[row]
	rush := p.f.RushBatch(op.BatchIdx)
	var best, estimated int64
	found, missed, estimatedKnown := false, false, false
	var exhausted []ResourceID
	for _, o := range people {
		_, end, status := p.f.ForwardBounded(o, rush, lower, op.WorkUs, p.maxDay, bounded, finishBy)
		switch status {
		case calendar.ForwardOK:
			if !found {
				best = end
			}
			best, found = min(best, end), true
		case calendar.ForwardDeadlineExceeded:
			missed = true
			// 推不完而途中触及截止时 ForwardBounded 交出的完工为 0（没有估算完工）。
			if end != 0 {
				if !estimatedKnown {
					estimated = end
				}
				estimated, estimatedKnown = min(estimated, end), true
			}
		case calendar.ForwardCalendarExhausted:
			exhausted = append(exhausted, o)
		}
	}
	switch {
	case found:
		p.earliest[row] = best
		p.res.exhausted[row] = exhausted
	case missed:
		p.exclude(wire.SolveCardPreExclusionRow{
			OpIdx: uint32(row), Code: wire.SolvePreExcludeFixedSuccessorDeadline,
			HasEstimatedEnd: estimatedKnown, EstimatedEndUs: estimated, HasDeadline: true, DeadlineUs: finishBy,
		}, row)
	default:
		p.exclude(wire.SolveCardPreExclusionRow{OpIdx: uint32(row), Code: wire.SolvePreExcludeCalendarNoWorkingTime}, row)
	}
}

// exclude 隔离一行并记下它的源头 root（自身失败时是它自己，级联时是前道的源头）。
func (p *prover) exclude(r wire.SolveCardPreExclusionRow, root int) {
	p.res.excluded[r.OpIdx] = true
	p.rootOf[r.OpIdx] = root
	p.res.rows = append(p.res.rows, r)
}
