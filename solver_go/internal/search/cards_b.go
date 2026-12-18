package search

// B 卡（急单按期最小挪动）：复用 A、无急单重算、16 切点试算与挑选、急单争用资源、受挤老批次松弛与切点结论。

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// maxCutpoints 是 B 卡一次求解至多试算的切点规格数，含全保留与全释放两端。
const maxCutpoints = 16

// cardB 是急单按期最小挪动卡：先定 B 卡安排（searchB，aFills 与 infeasible 是 A 卡保留集与其中的个体不可行候选），自动派工且不是
// 复用时再试受挤老批次松弛，最后出卡并写切点结论与未达标急单批次。stats 是最终 B 卡的急单统计。
func (s *solver) cardB(r *chassisRun, a cardRun, aFills, infeasible []uint32) (b cardRun, stats rushStats) {
	t, fromA, ok := s.searchB(r, a, aFills, infeasible)
	relaxed := false
	if ok && !fromA && s.frame.Request().AutoAssign {
		t, relaxed = s.relaxSqueezed(r, t)
	}
	if fromA {
		b = cardRun{out: reuse(a.out, wire.SolveCardRushMinimalShift, wire.SolveCardInsertOnly), dc: a.dc, ok: true}
	} else {
		b = r.run(wire.SolveCardRushMinimalShift, t.dc)
	}
	b.out.cut = cutStatus(ok, fromA, len(r.del.rush) > 0, len(t.st.unmet) > 0, relaxed)
	b.out.relaxed, b.out.rush = relaxed, t.st.unmet
	return b, t.st
}

// cutStatus 是 B 卡切点结论（逻辑预算下没有预算耗尽）。
func cutStatus(available, reused, rush, unmet, relaxed bool) wire.SolveCutStatus {
	switch {
	case !available:
		return wire.SolveCutUnavailable
	case !rush && reused:
		return wire.SolveCutNoRushReusedInsertOnly
	case !rush:
		return wire.SolveCutNoRushRecomputed
	case unmet:
		return wire.SolveCutAllReleasedUnmet
	case reused:
		return wire.SolveCutReusedInsertOnly
	case relaxed:
		return wire.SolveCutRelaxedFeasible
	}
	return wire.SolveCutLatestFeasible
}

// trial 是 B 卡的一次有效试算：卡上的解码与它（连同该卡固定安排）的整批交付账、急单统计。挑选、松弛与 C 卡替换判定都读这一份。
type trial struct {
	dc decodedCard
	t  tally
	st rushStats
}

// assess 是有效解码 dc 的试算结论。
func (r *chassisRun) assess(dc decodedCard) trial {
	t := r.del.tally(r.cards[dc.card].Seeds(), dc.found.a.out.Results)
	return trial{dc: dc, t: t, st: r.del.rushOf(&t)}
}

// searchB 定 B 卡安排，fromA 时复用 A 卡。不复用 A 时才推 B 保留集（A 卡保留集 aFills 释放个体不可行候选 infeasible 的闭包）。没
// 有急单时 A 卡有效即复用 A，否则在 B 保留集上按优先级排序单趟解码；有急单时 A 卡有效且急单全部按期就复用 A，否则按切点从全保留到
// 全释放逐个试算（同保留集只算一次，与按优先级排序的 A 卡同保留集时不重算；B 保留集为空时全保留与全释放是同一个空集，不必找争用开
// 工时刻），第一个让急单全部按期的切点即 B 卡，否则在 A 卡与各有效切点里取 bKey 最小者。都被发布复核拒绝时 ok 为假，t.dc 是最后一
// 次被拒的解码。没有急单而复用 A 时不算交付账（松弛不对复用卡做），急单统计为空。
func (s *solver) searchB(r *chassisRun, a cardRun, aFills, infeasible []uint32) (t trial, fromA, ok bool) {
	dec := s.configured(wire.SolveSortPriority)
	if len(r.del.rush) == 0 {
		if a.ok {
			return trial{dc: a.dc}, true, true
		}
		dc := s.decodeOn(r, r.derive(&s.frame, s.frame.ReleaseFills(aFills, infeasible)), dec, wire.SolveStageCutpoints)
		if dc.found.a.rejected {
			return trial{dc: dc}, false, false
		}
		return r.assess(dc), false, true
	}
	var tried []trial
	if a.ok {
		t := r.assess(a.dc)
		if len(t.st.unmet) == 0 {
			return t, true, true
		}
		tried = append(tried, t)
	}
	fills := s.frame.ReleaseFills(aFills, infeasible)
	var starts []int64
	if len(fills) != 0 {
		starts = s.competingStarts(r, fills)
	}
	var seen [][]uint32
	var last decodedCard
	for _, k := range cutIndices(len(starts) + 2) {
		retained := s.cutFills(fills, starts, k)
		if containsSet(seen, retained) {
			continue
		}
		seen = append(seen, retained)
		if a.ok && slices.Equal(retained, a.out.fills) && a.dc.found.a.dec.Sort == wire.SolveSortPriority {
			continue
		}
		dc := s.decodeOn(r, r.derive(&s.frame, retained), dec, wire.SolveStageCutpoints)
		if dc.found.a.rejected {
			last = dc
			continue
		}
		t := r.assess(dc)
		if len(t.st.unmet) == 0 {
			return t, false, true
		}
		tried = append(tried, t)
	}
	if len(tried) == 0 {
		return trial{dc: last}, false, false
	}
	best := s.bestB(r, tried)
	return tried[best], a.ok && best == 0, true
}

// bKey 是没有切点让急单全部按期时挑 B 卡的键：按期急单数降序、无从判定数、已知拖期、挪动的底盘候选数、底盘完工后移微秒，依次升
// 序。
type bKey struct {
	onTime, unknown, moved int
	tardinessUs, shiftUs   int64
}

func (a bKey) less(b bKey) bool {
	return cmp.Or(
		cmp.Compare(b.onTime, a.onTime),
		cmp.Compare(a.unknown, b.unknown),
		cmp.Compare(a.tardinessUs, b.tardinessUs),
		cmp.Compare(a.moved, b.moved),
		cmp.Compare(a.shiftUs, b.shiftUs),
	) < 0
}

// bestB 是 tried 里 bKey 最小者的下标，平局取先试算者。
func (s *solver) bestB(r *chassisRun, tried []trial) int {
	best, bestKey := 0, s.bKeyOf(r, &tried[0])
	for k := 1; k < len(tried); k++ {
		if key := s.bKeyOf(r, &tried[k]); key.less(bestKey) {
			best, bestKey = k, key
		}
	}
	return best
}

func (s *solver) bKeyOf(r *chassisRun, t *trial) bKey {
	moved, shift := s.disruption(&r.cards[t.dc.card], t.dc.found.a.out.Results)
	return bKey{onTime: len(t.st.onTime), unknown: t.st.unknown, moved: moved, tardinessUs: t.st.tardinessUs, shiftUs: shift}
}

// cutIndices 是 count 个切点规格里实际试算的规格下标（升序）：等距取 16 个 round(i·last/15)，即整数 (i·last+7)/15（i·last/15 的小
// 数部分不会恰为 1/2）；规格不足 16 个时恰好全部取到。
func cutIndices(count int) []int {
	last := count - 1
	var out []int
	for i := range maxCutpoints {
		k := (i*last + (maxCutpoints-1)/2) / (maxCutpoints - 1)
		if len(out) == 0 || k != out[len(out)-1] {
			out = append(out, k)
		}
	}
	return out
}

// cutFills 是第 k 个切点规格的保留集：规格依次是全保留 fills、按 starts（降序）逐个释放原开工不早于该时刻的候选及其后继与合并外协
// 组闭包、全释放。
func (s *solver) cutFills(fills []uint32, starts []int64, k int) []uint32 {
	switch k {
	case 0:
		return fills
	case len(starts) + 1:
		return nil
	}
	f := &s.frame
	req := f.Request()
	var roots []uint32
	for _, x := range fills {
		if req.SolveFills[x].StartUs >= starts[k-1] {
			roots = append(roots, x)
		}
	}
	return f.ReleaseFills(fills, roots)
}

// competingStarts 是 B 保留集里与急单争用的底盘候选的不同原开工时刻（降序）：候选的原设备或原人员是急单自制工序可能占用的资源
// （rushResources），或候选本身属急单批次。fills 按 FillIdx 升序，准入保证原开工随之不减，倒着扫即降序。
func (s *solver) competingStarts(r *chassisRun, fills []uint32) []int64 {
	f := &s.frame
	req := f.Request()
	used := s.rushResources(r)
	var starts []int64
	for _, k := range slices.Backward(fills) {
		fill := &req.SolveFills[k]
		m, o := f.FillResources(int(k))
		competing := m != model.NoResource && used[m] || o != model.NoResource && used[o] || r.del.isRush[req.SolveOps[fill.OpIdx].BatchIdx]
		if competing && (len(starts) == 0 || starts[len(starts)-1] != fill.StartUs) {
			starts = append(starts, fill.StartUs)
		}
	}
	return starts
}

// rushResources 是急单自制工序可能占用的设备与人员（按 ResourceID 标记）：硬底卡上急单批次的待排自制工序（去掉预隔离）与硬底自制
// 工序，各按 CardEnv.MarkHardRushResources 标记。
func (s *solver) rushResources(r *chassisRun) []bool {
	req := s.frame.Request()
	hard := &r.cards[0]
	used := make([]bool, s.frame.ResourceCount())
	for _, b := range r.del.rush {
		for _, op := range hard.PendingOps(b) {
			if !req.SolveOps[op].External {
				hard.MarkHardRushResources(int(op), used)
			}
		}
	}
	for i := range req.SolveOps {
		if op := &req.SolveOps[i]; op.Role == wire.SolveOpHardSeed && !op.External && r.del.isRush[op.BatchIdx] {
			hard.MarkHardRushResources(i, used)
		}
	}
	return used
}

// relaxSqueezed 是受挤老批次松弛：B 卡里有受挤批次的有预设待排自制工序时，清掉它们的预设再证一张卡；候选配对确有新增才按优先级排
// 序单趟解码。松弛卡通过发布复核、不丢 B 卡已排工序、急单按期集不缩、急单三元组不劣（拖期放宽 3600 微秒）且在用底盘老批次逾期减轻
// 时取代 B 卡（relaxed 为真），否则 B 卡不变。
func (s *solver) relaxSqueezed(r *chassisRun, b trial) (t trial, relaxed bool) {
	d := &r.del
	ops := d.squeezedOps(&b.t, &r.cards[b.dc.card])
	if len(ops) == 0 {
		return b, false
	}
	k := r.relax(b.dc.card, ops)
	if !gainsPairs(&r.cards[b.dc.card], &r.cards[k], ops) {
		return b, false
	}
	rx := s.decodeOn(r, k, s.configured(wire.SolveSortPriority), wire.SolveStageRelax)
	if rx.found.a.rejected || !isSubset(b.dc.found.a.out.Scope.ScheduledOps, rx.found.a.out.Scope.ScheduledOps) {
		return b, false
	}
	t = r.assess(rx)
	if !isSubset(b.st.onTime, t.st.onTime) || rushWorse(&t.st, &b.st) || !d.oldRelieved(&t.t, &b.t) {
		return b, false
	}
	return t, true
}

// gainsPairs 是松弛卡给某道受挤工序带来了原卡没有的候选配对。候选按设备、设备上的人员都按 ResourceID 升序，逐条在原卡候选里二分查
// 找。
func gainsPairs(orig, relaxed *model.CardEnv, ops []uint32) bool {
	for _, op := range ops {
		have := orig.Candidates(int(op))
		for _, c := range relaxed.Candidates(int(op)) {
			k, ok := slices.BinarySearchFunc(have, c.Machine, func(mc model.MachineCandidate, m model.ResourceID) int {
				return cmp.Compare(mc.Machine, m)
			})
			if !ok {
				return true
			}
			for _, x := range c.Operators {
				if _, ok := slices.BinarySearchFunc(have[k].Operators, x.Operator, func(ro model.RankedOperator, o model.ResourceID) int {
					return cmp.Compare(ro.Operator, o)
				}); !ok {
					return true
				}
			}
		}
	}
	return false
}
