package model

import (
	"cmp"

	"aps/solver_go/internal/wire"
)

// 本文件是 CMD_SOLVE 一张卡的固定端点：本卡固定安排（硬底种子 + 保留底盘）的完工与首开（有执行首次实开的行一律按实开）沿未裁剪工
// 艺图（含待料、跳过的行，可穿过非算法工序）正反各传一遍，交出每行可达异组固定前道的最晚完工与可达异组固定后继的最早首开。两槽传
// 播用 fixedtopo.go 的 Reachable。

// boundResult 是一张卡的固定端点结论，rows 与 seedStarts 均按工序行。
type boundResult struct {
	rows       []boundRow
	seedStarts []seedEndpoint // 仅固定行（rows[i].seeded）有效：该行的有效首开与依据，与 starts/basis 同源
}

// seedEndpoint 是一行本卡固定安排的有效首开与依据。
type seedEndpoint struct {
	startUs int64
	basis   wire.FixedBasis
}

// boundRow 是一行在本卡固定安排下的固定端点。seeded/seedEndUs 是本行是否本卡固定安排及其完工；hasPred/predEndUs 是可达异组固定前
// 道的最晚完工；succ 是最早可达异组固定后继的工序行（-1 没有），succStartUs 是它的有效首开，也就是本行的闭截止（闭截止与最早后继
// 出自同一次异组选取），succBasis 是首开依据。
type boundRow struct {
	seeded      bool
	seedEndUs   int64
	hasPred     bool
	predEndUs   int64
	succ        int32
	succStartUs int64
	succBasis   wire.FixedBasis
}

// releaseUs 是工序行 i 的放行下界：批次进度起点（已含排产起点与齐套门槛）、物料到齐日零点、暂停工序的执行放行与可达异组固定前道最
// 晚完工之大者。
func (b *boundResult) releaseUs(f *Frame, i int) int64 {
	op := &f.req.SolveOps[i]
	lower := f.req.SolveBatches[op.BatchIdx].BaseUs
	if op.HasMaterialDay {
		lower = max(lower, int64(op.MaterialDay)*DayUs)
	}
	if op.HasExecRelease {
		lower = max(lower, op.ExecReleaseUs)
	}
	if r := &b.rows[i]; r.hasPred {
		lower = max(lower, r.predEndUs)
	}
	return lower
}

// finishBy 是工序行 i 的可达固定后道闭截止。
func (b *boundResult) finishBy(i int) (int64, bool) {
	r := &b.rows[i]
	return r.succStartUs, r.succ >= 0
}

// boundEarlierSucc 是固定后继首开的“更早”：(首开, 工序行) 严格更小（工序行与 OpID 同序）。
func boundEarlierSucc(a, b Endpoint) bool {
	return cmp.Or(cmp.Compare(a.At, b.At), cmp.Compare(a.Row, b.Row)) == -1
}

// boundWindows 算保留底盘 fills（FillIdx 升序，硬底卡为 nil）这张卡的固定端点：固定安排的完工沿直接前道向下游传（只比完工时刻），
// 首开沿直接后道向上游传；每行取与自己异组的那一槽。
func (f *Frame) boundWindows(fills []uint32) boundResult {
	ops := f.req.SolveOps
	n := len(ops)
	rows := make([]boundRow, n)
	finishes := make([]MaybeEndpoint, n)
	starts := make([]MaybeEndpoint, n)
	basis := make([]wire.FixedBasis, n)
	for i := range ops {
		if ops[i].HasFirstStart {
			starts[i] = MaybeEndpoint{OK: true, E: Endpoint{At: ops[i].FirstStartUs, Row: i, Group: f.Group(i)}}
			basis[i] = wire.FixedBasisActual
		}
	}
	// fix 记一行本卡固定安排的完工；planned 给没有执行首次实开的固定安排补原安排起点作首开。
	fix := func(row int, endUs int64) {
		rows[row].seeded, rows[row].seedEndUs = true, endUs
		finishes[row] = MaybeEndpoint{OK: true, E: Endpoint{At: endUs, Row: row, Group: f.Group(row)}}
	}
	planned := func(row int, startUs int64, b wire.FixedBasis) {
		if !ops[row].HasFirstStart {
			starts[row] = MaybeEndpoint{OK: true, E: Endpoint{At: startUs, Row: row, Group: f.Group(row)}}
			basis[row] = b
		}
	}
	for _, s := range f.req.SolveSeeds {
		row := int(s.OpIdx)
		fix(row, s.EndUs)
		switch s.Kind {
		case wire.SolveSeedCompleted, wire.SolveSeedContinuation:
			// 执行实绩的首开就是执行首次实开（准入 seedStartOK 保证有），上面已按实开记。
		case wire.SolveSeedGroupDerived:
			planned(row, s.StartUs, wire.FixedBasisMergedExternalGroup)
		case wire.SolveSeedPinned:
			planned(row, s.StartUs, wire.FixedBasisBatchPinned)
		case wire.SolveSeedHoldWindow:
			planned(row, s.StartUs, wire.FixedBasisHoldWindow)
		}
	}
	for _, k := range fills {
		fl := &f.req.SolveFills[k]
		fix(int(fl.OpIdx), fl.EndUs)
		planned(int(fl.OpIdx), fl.StartUs, wire.FixedBasisBaselineFill)
	}
	preds := Reachable(f.topo, f.preds, finishes, LaterFinish)
	succs := Reachable(f.revTopo, f.succs, starts, boundEarlierSucc)
	seedStarts := make([]seedEndpoint, n)
	for i := range rows {
		g, r := f.Group(i), &rows[i]
		if r.seeded {
			seedStarts[i] = seedEndpoint{startUs: starts[i].E.At, basis: basis[i]}
		}
		pred, ok := preds[i].Other(g)
		r.hasPred, r.predEndUs = ok, pred.At
		r.succ = -1
		if succ, ok := succs[i].Other(g); ok {
			r.succ, r.succStartUs, r.succBasis = int32(succ.Row), succ.At, basis[succ.Row]
		}
	}
	return boundResult{rows: rows, seedStarts: seedStarts}
}

// violatesOrder 是一条底盘原安排 [startUs, endUs) 落在工序行 row 上时越过本卡固定端点的前后顺序（A 卡 S4 在准入时建的硬底端点上
// 查）：早于可达异组固定前道完工开工，或晚于可达异组固定后道首开完工。
func (b *boundResult) violatesOrder(row int, startUs, endUs int64) bool {
	r := &b.rows[row]
	finishBy, bounded := b.finishBy(row)
	return r.hasPred && r.predEndUs > startUs || bounded && endUs > finishBy
}
