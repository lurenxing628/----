package search

// 有底盘求解的整批交付判定：急单统计（只在 B 卡出表）、受挤老批次与在用底盘老批次逾期、B 卡对底盘原安排的扰动。

import (
	"cmp"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// relaxEpsilonUs 是受挤老批次松弛比较拖期时的容差。
const relaxEpsilonUs = 3600

// delivery 是一次有底盘求解的整批交付口径：opRows 是每批工序行数，即交付分母（活跃批次的全部处置工序，含待料未排的 Inactive 行与
// 硬底）；rush 是急单批次（Frame.RushBatch）、chassis 是在用底盘批次（都按 BatchIdx 升序），isRush 是按批次的急单标记。batches、
// ops 与请求共享底层数组，只读。
type delivery struct {
	batches []wire.SolveBatchRow
	ops     []wire.SolveOpRow
	opRows  []uint32
	isRush  []bool
	rush    []uint32
	chassis []uint32
}

func newDelivery(f *model.Frame) delivery {
	req := f.Request()
	n := len(req.SolveBatches)
	d := delivery{batches: req.SolveBatches, ops: req.SolveOps, opRows: make([]uint32, n), isRush: make([]bool, n)}
	for b := range uint32(n) {
		if f.RushBatch(b) {
			d.isRush[b] = true
			d.rush = append(d.rush, b)
		}
		if req.SolveBatches[b].InChassis {
			d.chassis = append(d.chassis, b)
		}
	}
	for i := range req.SolveOps {
		d.opRows[req.SolveOps[i].BatchIdx]++
	}
	return d
}

// tally 是一张卡一组安排（固定安排 + 本卡新排结果）按批次的已覆盖工序数与最晚完工；finishUs 只在该批有安排时有意义。
type tally struct {
	covered  []uint32
	finishUs []int64
}

func (d *delivery) tally(seeds []model.CardSeed, results []wire.SolveResultRow) tally {
	t := tally{covered: make([]uint32, len(d.batches)), finishUs: make([]int64, len(d.batches))}
	for _, seed := range seeds {
		t.add(d.ops[seed.OpIdx].BatchIdx, seed.EndUs)
	}
	for i := range results {
		t.add(d.ops[results[i].OpIdx].BatchIdx, results[i].EndUs)
	}
	return t
}

func (t *tally) add(b uint32, endUs int64) {
	if t.covered[b] == 0 {
		t.finishUs[b] = endUs
	}
	t.finishUs[b] = max(t.finishUs[b], endUs)
	t.covered[b]++
}

// verdict 是一批的整批交付判定：整批工序都有安排且交期已知时 known，overdue 是最晚完工不早于排他交期，delayUs 是超出排他交期的微
// 秒（不逾期为 0）。
type verdict struct {
	known, overdue bool
	delayUs        int64
}

func (d *delivery) verdict(t *tally, b uint32) verdict {
	row := &d.batches[b]
	dueUs, dueKnown := model.DueExclusive(row.HasDueDay, row.DueDay)
	n := d.opRows[b]
	if n == 0 || t.covered[b] != n || !dueKnown {
		return verdict{}
	}
	finish := t.finishUs[b]
	return verdict{known: true, overdue: finish >= dueUs, delayUs: max(0, finish-dueUs)}
}

// rushStats 是一组安排的急单整批交付统计：onTime 是按期批次（BatchIdx 升序）；unmet 是其余急单批次（BatchIdx 升序，即
// SolveCardRushBatches），Unknown 是交付无从判定（含待料未排或未排出的工序、交期未知），unknown 是它们的个数；tardinessUs 是交付
// 已知而逾期的急单批次的拖期之和。
type rushStats struct {
	onTime      []uint32
	unmet       []wire.SolveCardRushBatchRow
	unknown     int
	tardinessUs int64
}

func (d *delivery) rushOf(t *tally) rushStats {
	var st rushStats
	for _, b := range d.rush {
		v := d.verdict(t, b)
		switch {
		case !v.known:
			st.unknown++
			st.unmet = append(st.unmet, wire.SolveCardRushBatchRow{BatchIdx: b, Unknown: true})
		case v.overdue:
			st.tardinessUs += v.delayUs
			st.unmet = append(st.unmet, wire.SolveCardRushBatchRow{BatchIdx: b})
		default:
			st.onTime = append(st.onTime, b)
		}
	}
	return st
}

// rushWorse 是松弛卡的急单三元组劣于原卡：(按期数降序, 无从判定数, 已知拖期) 字典序大于原卡的 (按期数降序, 无从判定数, 已知拖期 +
// 3600 微秒)。
func rushWorse(relaxed, orig *rushStats) bool {
	return cmp.Or(
		cmp.Compare(len(orig.onTime), len(relaxed.onTime)),
		cmp.Compare(relaxed.unknown, orig.unknown),
		cmp.Compare(relaxed.tardinessUs, orig.tardinessUs+relaxEpsilonUs),
	) > 0
}

// chassisDelta 逐批保护非急老单，并汇总逾期变化。松弛原有的总量口径包括在用底盘急单。
func (d *delivery) chassisDelta(cand, base *tally, includeRush bool) (over int, delayUs int64, intact bool) {
	for _, b := range d.chassis {
		if d.isRush[b] && !includeRush {
			continue
		}
		vb, vc := d.verdict(base, b), d.verdict(cand, b)
		if !d.isRush[b] && vb.known && (!vc.known || !vb.overdue && vc.overdue) {
			return 0, 0, false
		}
		if vc.overdue {
			over++
		}
		if vb.overdue {
			over--
		}
		delayUs += vc.delayUs - vb.delayUs
	}
	return over, delayUs, true
}

func (d *delivery) protectedOldIntact(cand, base *tally) bool {
	over, delay, intact := d.chassisDelta(cand, base, false)
	return intact && over <= 0 && delay <= 0
}

func (d *delivery) oldRelieved(relaxed, base *tally) bool {
	over, delay, intact := d.chassisDelta(relaxed, base, true)
	return intact && (over < 0 || over == 0 && delay < -relaxEpsilonUs)
}

// squeezedOps 是一张 B 卡里受挤老批次带有效预设设备或人员的本卡待排工序（外协没有预设；没有预设的自制工序清空前后候选相同，不
// 收）：受挤批次是在用底盘批次在这组安排里交付已知且逾期、而它在底盘版本里的最晚完工早于交期。
func (d *delivery) squeezedOps(t *tally, card *model.CardEnv) []uint32 {
	var ops []uint32
	for _, b := range d.chassis {
		v := d.verdict(t, b)
		if !v.known || !v.overdue || !d.baselineOnTime(b) {
			continue
		}
		for _, op := range card.PendingOps(b) {
			if m, p := card.OpResources(int(op)); m != model.NoResource || p != model.NoResource {
				ops = append(ops, op)
			}
		}
	}
	return ops
}

// baselineOnTime 是批次 b 在底盘版本里本来按期：有底盘最晚完工（宿主 solve_wire.baseline_batch_finishes 组的 BaselineFinishUs）且
// 早于排他交期。
func (d *delivery) baselineOnTime(b uint32) bool {
	row := &d.batches[b]
	dueUs, _ := model.DueExclusive(row.HasDueDay, row.DueDay)
	return row.HasBaselineFinish && row.BaselineFinishUs < dueUs
}

// disruption 是一组新排结果对底盘原安排的扰动：moved 是没留在原时段、原设备人员上的底盘候选数（未排出也算），shiftUs 是它们完工晚
// 于原完工的微秒之和。本卡保留的候选原样在固定安排里，不算扰动；其余候选只可能出现在新排结果里。
func (s *solver) disruption(card *model.CardEnv, results []wire.SolveResultRow) (moved int, shiftUs int64) {
	f := &s.frame
	fills := f.Request().SolveFills
	moved = len(fills) - len(card.Spec().Fills)
	for i := range results {
		row := &results[i]
		k, ok := f.FillOf(int(row.OpIdx))
		if !ok {
			continue
		}
		fill := &fills[k]
		m, o := f.FillResources(k)
		if *row == card.BuildSolveResultRow(fill.OpIdx, m, o, fill.StartUs, fill.EndUs) {
			moved--
		}
		shiftUs += max(0, row.EndUs-fill.EndUs)
	}
	return moved, shiftUs
}
