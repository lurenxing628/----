package slot

import (
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
)

// slotFuzzSeeds 是 FuzzPlaceAgainstOracle 的种子语料：覆盖越截止、日历耗尽、写回、全部记忆剪枝路径以及 K>1 人员饱和推进与缓存失效；
// 合计命中的分支见 TestPlaceSequenceSeedsCoverCachePruning。
var slotFuzzSeeds = []uint64{2026, 7, 1, 8, 31, 324, 2635, 142}

// placeSequenceHits 数一趟放置序列命中的分支：按两次查询之间两侧时间线的新增归类（cacheInputClass），unchangedPruned 是两侧都没有
// 新增段、clearPruned 是上次放下且新增段不使原槽位饱和冲突，这两类记忆命中的放下被早停界剪掉的次数；lbPruned 与 lbRelaxed 是 memoPrunedLB
// 命中继续剪掉与界放宽/撤销重算的次数；deadline 与 exhausted 是无界结局越截止与日历耗尽的探针数，writeBack 是写回时间线的放下槽位数。
type placeSequenceHits struct {
	unchangedPruned, clearPruned, lbPruned, lbRelaxed, deadline, exhausted, writeBack int
	multiCapParallel, multiCapSaturated                                               int
}

// FuzzPlaceAgainstOracle：一个种子是一趟解码的放置序列（checkPlaceSequence），时间线只增不减、每个探针持有独立 PairMemo，人员容量覆盖 1..16。首探针是
// 空时间线上开班前放行、工时至多两小时的配对（设备 0 或 1、人员 0 或 1，周一 08:00 起必能放下）；其后每步先定探针（随机新探针，
// 或重查先前的探针），再像一道自制工序那样在一对设备与人员上同区间写入随机占用（本步配对或任一配对），最后一半的步按自动派工（decode/assign.go）
// 的口径设早停界：同一探针在其余配对上实际放下的最早完工扣除最高 200% 效率工时下界（EndUs - (WorkUs+1)/2）。没有被早停界剪掉、端点落在格上的正长放下槽位
// 一半写回本步配对（剪掉的候选不会被选中）。
// 写入的占用都在周五 16:00（人员 0、1 日历的最后班段收班）前结束：避让越过人员最后班段且有截止时，Place 跳到避让终点报日历耗尽，神谕逐格后移停在首个推不完的尝试上报
// 越截止，两者对这种失败的归类不同。每次探针核：
//   - 直接 Place（同一早停界）与暴力神谕 oraclePlace 逐字段相同，且放弃时的 lbStartUs 满足界剪枝并不晚于无界实际开工；
//   - PairMemo.Place 不设界时与无界神谕逐字段相同；设界时未剪掉的与无界神谕逐字段相同、且不是开工晚于界的放下，剪掉的无界结局不是
//     开工不晚于界的放下；
//   - 放下的结果不早于放行下界；正长放下的完工晚于开工，且不命中设备、人员（按各自容量）与设备停机并集的饱和避让。
func FuzzPlaceAgainstOracle(f *testing.F) {
	for _, seed := range slotFuzzSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed uint64) { checkPlaceSequence(t, seed) })
}

func (h *placeSequenceHits) add(o placeSequenceHits) {
	h.unchangedPruned += o.unchangedPruned
	h.clearPruned += o.clearPruned
	h.lbPruned += o.lbPruned
	h.lbRelaxed += o.lbRelaxed
	h.deadline += o.deadline
	h.exhausted += o.exhausted
	h.writeBack += o.writeBack
	h.multiCapParallel += o.multiCapParallel
	h.multiCapSaturated += o.multiCapSaturated
}

// TestPlaceSequenceSeedsCoverCachePruning：FuzzPlaceAgainstOracle 的种子语料合计走到全部关键记忆分支（两侧没有新增、上次放下且新增
// 不使原槽位饱和冲突时按界剪掉，以及 memoPrunedLB 命中剪掉与放宽重算），也有越截止、日历耗尽、写回与多机并行/饱和。
func TestPlaceSequenceSeedsCoverCachePruning(t *testing.T) {
	var total placeSequenceHits
	for _, seed := range slotFuzzSeeds {
		total.add(checkPlaceSequence(t, seed))
	}
	t.Logf("种子语料命中 %+v", total)
	if total.unchangedPruned == 0 || total.clearPruned == 0 || total.lbPruned == 0 || total.lbRelaxed == 0 || total.deadline == 0 ||
		total.exhausted == 0 || total.writeBack == 0 || total.multiCapParallel == 0 || total.multiCapSaturated == 0 {
		t.Fatalf("种子语料覆盖不足：%+v", total)
	}
}

// checkPlaceSequence 按种子跑一趟放置序列并逐次核对（口径见 FuzzPlaceAgainstOracle），交出命中的分支；每趟都要求至少核过一次正长放下。
func checkPlaceSequence(t testing.TB, seed uint64) placeSequenceHits {
	t.Helper()
	env := slotEnv(t)
	r := splitMix{state: seed}
	var hits placeSequenceHits
	var timelines [5]Timeline
	var caps [5]uint8
	for i := range timelines {
		cap := uint8(1)
		if i >= int(o0) {
			switch r.below(4) {
			case 0:
				cap = 1
			case 1:
				cap = 2
			case 2:
				cap = 3
			default:
				cap = uint8(4 + r.below(calendar.MaxOperatorMachines-3))
			}
		}
		caps[i] = cap
		timelines[i].Init(cap)
	}
	var logs [5][]calendar.Span
	occupy := func(machine, operator model.ResourceID, g calendar.Span) bool {
		if g.EndUs >= at(monday+4, 16) {
			return false
		}
		for _, res := range [...]model.ResourceID{machine, operator} {
			timelines[res].Occupy(g.StartUs, g.EndUs, -1)
			logs[res] = append(logs[res], g)
		}
		return true
	}
	// stored 是测试侧记下的完整结果条目：最近一次处于 memoComplete 时的槽位与当时两侧时间线的段数。
	type stored struct {
		machinePos, operatorPos int
		slot                    Slot
	}
	entries := map[Probe]stored{}
	memos := map[Probe]*PairMemo{}
	placed := 0
	checkPlaced := func(p Probe, s Slot, what string) {
		t.Helper()
		if s.Outcome != Placed {
			return
		}
		if s.StartUs < p.ReleaseUs {
			t.Fatalf("种子 %d：%s %+v 早于放行下界（探针 %+v）", seed, what, s, p)
		}
		if p.WorkUs == 0 {
			return
		}
		if s.EndUs <= s.StartUs {
			t.Fatalf("种子 %d：%s %+v 正工时却不是正长（探针 %+v）", seed, what, s, p)
		}
		if to, hit := bruteShiftEnd(logs[p.Machine], 1, s.StartUs, s.EndUs); hit {
			t.Fatalf("种子 %d：%s %+v 命中设备避让 %d（探针 %+v）", seed, what, s, to, p)
		}
		if to, hit := bruteShiftEnd(logs[p.Operator], int(caps[p.Operator]), s.StartUs, s.EndUs); hit {
			t.Fatalf("种子 %d：%s %+v 命中人员(cap=%d)避让 %d（探针 %+v）", seed, what, s, caps[p.Operator], to, p)
		}
		if to, hit := bruteShiftEnd(mergedDowntimes(p.Machine), 1, s.StartUs, s.EndUs); hit {
			t.Fatalf("种子 %d：%s %+v 命中停机避让 %d（探针 %+v）", seed, what, s, to, p)
		}
		placed++
	}
	probe := func(p Probe, bound Bound) (Slot, bool) {
		t.Helper()
		m, o := p.Machine, p.Operator
		opCap := int(caps[o])
		got, aborted, lb := Place(&env, p, bound, p.ReleaseUs, &timelines[m], &timelines[o])
		want, wantAborted := oraclePlace(&env, p, bound, logs[m], logs[o], opCap)
		if got != want || aborted != wantAborted {
			t.Fatalf("种子 %d：放置 %+v 早停界 %+v cap=%d（设备占用 %v，人员占用 %v）得 %+v/%v，神谕 %+v/%v",
				seed, p, bound, opCap, logs[m], logs[o], got, aborted, want, wantAborted)
		}
		full := want
		if bound.Active {
			full, _ = oraclePlace(&env, p, Bound{}, logs[m], logs[o], opCap)
		}
		if aborted && (!bound.prunes(lb) || full.Outcome == Placed && full.StartUs < lb) {
			t.Fatalf("种子 %d：放弃下界 %d 非法（界 %+v，无界神谕 %+v）", seed, lb, bound, full)
		}
		if !aborted && lb != 0 {
			t.Fatalf("种子 %d：未放弃却交出非零下界 %d", seed, lb)
		}
		memo := memos[p]
		if memo == nil {
			memo = &PairMemo{}
			memos[p] = memo
		}
		prevState := memo.state
		prevLB := memo.lbStartUs
		class := -1
		prev, queried := entries[p]
		if prevState == memoComplete && queried {
			class = cacheInputClass(p, prev.slot, prev.machinePos, prev.operatorPos, logs[m], logs[o], opCap)
		}
		cached, pruned := memo.Place(&env, p, bound, &timelines[m], &timelines[o])
		switch {
		case !pruned && cached != full:
			t.Fatalf("种子 %d：记忆放置 %+v 早停界 %+v 得 %+v，无界神谕 %+v", seed, p, bound, cached, full)
		case !pruned && bound.Active && full.Outcome == Placed && full.StartUs > bound.EndUs:
			t.Fatalf("种子 %d：记忆放置 %+v 早停界 %+v 得 %+v，开工晚于界却没有剪掉（类别 %d）", seed, p, bound, cached, class)
		case pruned && (!bound.Active || full.Outcome == Placed && full.StartUs <= bound.EndUs):
			t.Fatalf("种子 %d：记忆放置 %+v 早停界 %+v 被剪掉，无界神谕 %+v", seed, p, bound, full)
		}
		if prevState == memoPrunedLB {
			if bound.prunes(prevLB) {
				if !pruned || memo.state != memoPrunedLB || memo.lbStartUs != prevLB {
					t.Fatalf("种子 %d：memoPrunedLB 命中异常（prevLB=%d bound=%+v pruned=%v state=%v lb=%d）",
						seed, prevLB, bound, pruned, memo.state, memo.lbStartUs)
				}
				hits.lbPruned++
			} else {
				hits.lbRelaxed++
			}
		}
		switch {
		case memo.state == memoPrunedLB:
			delete(entries, p)
		case class == 0 || class == 1:
			if pruned && full.Outcome == Placed && class == 0 {
				hits.unchangedPruned++
			} else if pruned && full.Outcome == Placed {
				hits.clearPruned++
			}
			entries[p] = stored{machinePos: len(logs[m]), operatorPos: len(logs[o]), slot: prev.slot}
		case !pruned:
			entries[p] = stored{machinePos: len(logs[m]), operatorPos: len(logs[o]), slot: cached}
		}
		switch full.Outcome {
		case DeadlineExceeded:
			hits.deadline++
		case CalendarExhausted:
			hits.exhausted++
		case Placed:
			if p.WorkUs > 0 && opCap > 1 {
				for _, g := range logs[o] {
					if g.StartUs < full.EndUs && full.StartUs < g.EndUs {
						hits.multiCapParallel++
						break
					}
				}
			}
		}
		if p.WorkUs > 0 && opCap > 1 && len(logs[o]) >= opCap {
			noOpFull, _ := oraclePlace(&env, p, Bound{}, logs[m], nil, opCap)
			onlyOpInvalidated := false
			if prevState == memoComplete && queried && prev.slot.Outcome == Placed {
				_, mHit := bruteShiftEnd(logs[m], 1, prev.slot.StartUs, prev.slot.EndUs)
				_, oHit := bruteShiftEnd(logs[o], opCap, prev.slot.StartUs, prev.slot.EndUs)
				onlyOpInvalidated = !mHit && oHit
			}
			if full != noOpFull || onlyOpInvalidated {
				hits.multiCapSaturated++
			}
		}
		if !aborted {
			checkPlaced(p, got, "直接放置")
		}
		if !pruned {
			checkPlaced(p, cached, "记忆放置")
		}
		return full, pruned
	}
	machines := [...]model.ResourceID{m0, m1}
	operators := [...]model.ResourceID{o0, o1, o2}
	first := Probe{
		Machine: machines[r.below(2)], Operator: operators[r.below(2)],
		Urgent: r.below(2) == 0, WorkUs: gridUs * (1 + r.below(12)), ReleaseUs: at(monday, 0) + gridUs*r.below(48),
	}
	probe(first, Bound{})
	seen := []Probe{first}
	for range 24 {
		p, _ := randomProbe(&r)
		if r.below(3) == 0 {
			p = seen[r.below(int64(len(seen)))]
		} else {
			seen = append(seen, p)
		}
		switch r.below(4) {
		case 1:
			occupy(p.Machine, p.Operator, randomSegs(&r, 1)[0])
		case 2:
			occupy(machines[r.below(2)], operators[r.below(3)], randomSegs(&r, 1)[0])
		}
		var bound Bound
		if r.below(2) == 0 {
			var bestEndUs int64
			hasBest := false
			for _, machine := range machines {
				for _, operator := range operators {
					other := p
					other.Machine, other.Operator = machine, operator
					if other == p {
						continue
					}
					s, _, _ := Place(&env, other, Bound{}, other.ReleaseUs, &timelines[machine], &timelines[operator])
					if s.Outcome == Placed && (!hasBest || s.EndUs < bestEndUs) {
						bestEndUs, hasBest = s.EndUs, true
					}
				}
			}
			if hasBest {
				bound = Bound{Active: true, EndUs: bestEndUs - (p.WorkUs+1)/2}
			}
		}
		// 神谕逐格扫描要求占用端点都在格上；跨 50% 效率日的放下完工可能落在半格，这样的槽位不写回。
		if s, pruned := probe(p, bound); !pruned && s.Outcome == Placed && s.StartUs < s.EndUs && s.StartUs%gridUs == 0 &&
			s.EndUs%gridUs == 0 && r.below(2) == 0 && occupy(p.Machine, p.Operator, calendar.Span{StartUs: s.StartUs, EndUs: s.EndUs}) {
			hits.writeBack++
		}
	}
	if placed == 0 {
		t.Fatalf("种子 %d：没有一次正长放下被核对", seed)
	}
	return hits
}
