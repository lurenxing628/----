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

// cardB 是急单按期最小挪动卡：先定 B 卡安排（searchB，fills 是 AssessFills 产出的安全保留集），自动派工且不是复用时再试受挤老批
// 次松弛，最后出卡并写切点结论与未达标急单批次。stats 是最终 B 卡的急单统计。
func (s *solver) cardB(r *chassisRun, a cardRun, fills []uint32) (b cardRun, stats rushStats) {
	t, fromA, ok := s.searchB(r, a, fills)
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

// searchB 先完整保留全局切点的救急机会。找到首个全按期基准后才用剩余额度缩小释放范围。
func (s *solver) searchB(r *chassisRun, a cardRun, fills []uint32) (t trial, fromA, ok bool) {
	dec := s.configured(wire.SolveSortPriority)
	if len(r.del.rush) == 0 {
		if a.ok {
			return trial{dc: a.dc}, true, true
		}
		dc := s.decodeOn(r, r.derive(&s.frame, fills), dec, wire.SolveStageCutpoints)
		if dc.found.a.rejected {
			return trial{dc: dc}, false, false
		}
		return r.assess(dc), false, true
	}
	var tried []trial
	var aTrial trial
	if a.ok {
		aTrial = r.assess(a.dc)
		if len(aTrial.st.unmet) == 0 {
			return aTrial, true, true
		}
		tried = append(tried, aTrial)
	}
	var starts []int64
	if len(fills) != 0 {
		used := s.rushResources(r, r.del.isRush)
		starts = s.competingStarts(s.competingFills(fills, r.del.isRush, used))
	}
	var seen [][]uint32
	var last decodedCard
	try := func(retained []uint32) (trial, bool) {
		if a.ok && slices.Equal(retained, a.out.fills) && a.dc.found.a.dec.Sort == wire.SolveSortPriority {
			return trial{}, false
		}
		dc := s.decodeOn(r, r.derive(&s.frame, retained), dec, wire.SolveStageCutpoints)
		if dc.found.a.rejected {
			last = dc
			return trial{}, false
		}
		return r.assess(dc), true
	}
	for _, k := range cutIndices(len(starts)+2, maxCutpoints) {
		retained := s.cutFills(fills, fills, starts, k)
		if containsSet(seen, retained) {
			continue
		}
		seen = append(seen, retained)
		t, valid := try(retained)
		if !valid {
			continue
		}
		if len(t.st.unmet) != 0 {
			tried = append(tried, t)
			continue
		}
		if !a.ok || len(seen) == maxCutpoints {
			return t, false, true
		}
		// 全按期时 bKey 前三项相同，只比挪动数与完工后移。老单与覆盖始终对照首个全按期切点。
		best, key := t, s.bKeyOf(r, &t)
		if key.moved == 0 {
			return best, false, true
		}
		for _, retained := range s.narrowCuts(r, aTrial, fills, seen) {
			cand, valid := try(retained)
			if !valid || len(cand.st.unmet) != 0 || !isSubset(t.dc.found.a.out.Scope.ScheduledOps, cand.dc.found.a.out.Scope.ScheduledOps) ||
				!r.del.protectedOldIntact(&cand.t, &t.t) {
				continue
			}
			if next := s.bKeyOf(r, &cand); next.less(key) {
				best, key = cand, next
			}
		}
		return best, false, true
	}
	if len(tried) == 0 {
		return trial{dc: last}, false, false
	}
	best := s.bestB(r, tried)
	return tried[best], a.ok && best == 0, true
}

// narrowCuts 先给 A 卡未达急单实际占用的资源一半名额，再从硬底候选资源中采样，两个范围共用保留集去重。
func (s *solver) narrowCuts(r *chassisRun, a trial, fills []uint32, seen [][]uint32) [][]uint32 {
	initial := len(seen)
	budget := maxCutpoints - initial
	target := make([]bool, len(r.del.batches))
	for _, u := range a.st.unmet {
		target[u.BatchIdx] = true
	}
	used := make([]bool, s.frame.ResourceCount())
	card := &r.cards[a.dc.card]
	for i, seed := range card.Seeds() {
		if target[r.del.ops[seed.OpIdx].BatchIdx] {
			for _, occ := range card.CardSeedOccupancies(i) {
				used[occ.Machine], used[occ.Operator] = true, true
			}
		}
	}
	for _, row := range a.dc.found.a.out.Results {
		op := &r.del.ops[row.OpIdx]
		if target[op.BatchIdx] && !op.External && row.StartUs < row.EndUs {
			m, p := card.ResultResources(row)
			used[m], used[p] = true, true
		}
	}
	for layer := range 2 {
		take := (budget + 1) / 2
		if layer == 1 {
			used = s.rushResources(r, target)
			take = maxCutpoints - len(seen)
		}
		pool := s.competingFills(fills, target, used)
		starts := s.competingStarts(pool)
		for _, j := range cutIndices(len(starts), take) {
			retained := s.cutFills(fills, pool, starts, j+1)
			if !containsSet(seen, retained) {
				seen = append(seen, retained)
				if len(seen) == maxCutpoints {
					return seen[initial:]
				}
			}
		}
	}
	return seen[initial:]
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

// cutIndices 从晚到早等距取样，单个名额取最晚切点。全局扫描始终用 maxCutpoints，含全保留、全释放两端。
func cutIndices(count, limit int) []int {
	out := make([]int, min(count, limit))
	last := len(out) - 1
	for i := 1; i <= last; i++ {
		out[i] = (i*(count-1) + last/2) / last
	}
	return out
}

// cutFills 从 pool 里释放原开工不早于切点的候选及其闭包。全局扫描的 pool 为全部保留集，定向扫描仅含争用候选。
func (s *solver) cutFills(fills, pool []uint32, starts []int64, k int) []uint32 {
	switch k {
	case 0:
		return fills
	case len(starts) + 1:
		return nil
	}
	rows := s.frame.Request().SolveFills
	first, _ := slices.BinarySearchFunc(pool, starts[k-1], func(x uint32, at int64) int {
		return cmp.Compare(rows[x].StartUs, at)
	})
	return s.frame.ReleaseFills(fills, pool[first:])
}

func (s *solver) competingFills(fills []uint32, target, used []bool) []uint32 {
	req := s.frame.Request()
	var pool []uint32
	for _, k := range fills {
		fl := &req.SolveFills[k]
		m, p := s.frame.FillResources(int(k))
		if target[req.SolveOps[fl.OpIdx].BatchIdx] || m != model.NoResource && fl.StartUs < fl.EndUs && (used[m] || used[p]) {
			pool = append(pool, k)
		}
	}
	return pool
}

// 准入保证 FillIdx 顺序下原开工不减，逆序即切点从晚到早。
func (s *solver) competingStarts(pool []uint32) []int64 {
	rows := s.frame.Request().SolveFills
	var starts []int64
	for _, k := range slices.Backward(pool) {
		at := rows[k].StartUs
		if len(starts) == 0 || starts[len(starts)-1] != at {
			starts = append(starts, at)
		}
	}
	return starts
}

// rushResources 是急单自制工序可能占用的设备与人员（按 ResourceID 标记）：硬底卡上急单批次的正工时待排自制工序（去掉预隔离）
// 遍历其有效候选配对（Candidates），急单固定安排按种子序号遍历其真实正长占用（CardSeedOccupancies）。
func (s *solver) rushResources(r *chassisRun, target []bool) []bool {
	req := s.frame.Request()
	hard := &r.cards[0]
	used := make([]bool, s.frame.ResourceCount())
	for b, active := range target {
		if !active {
			continue
		}
		for _, op := range hard.PendingOps(uint32(b)) {
			if row := &req.SolveOps[op]; !row.External && row.WorkUs > 0 {
				for _, mc := range hard.Candidates(int(op)) {
					used[mc.Machine] = true
					for _, ro := range mc.Operators {
						used[ro.Operator] = true
					}
				}
			}
		}
	}
	for i, seed := range hard.Seeds() {
		if target[req.SolveOps[seed.OpIdx].BatchIdx] {
			for _, occ := range hard.CardSeedOccupancies(i) {
				used[occ.Machine], used[occ.Operator] = true, true
			}
		}
	}
	return used
}

// relaxSqueezed 是受挤老批次松弛：B 卡里有受挤批次的有预设待排自制工序时，清掉它们的预设再证一张卡；候选配对确有新增才按优先级排
// 序单趟解码。松弛卡通过发布复核、不丢 B 卡已排工序、急单按期集不缩、急单三元组不劣、非急底盘按期批次不受挤且底盘逾期减轻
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
