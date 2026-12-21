package slot

import (
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
)

// gridUs 是随机用例的时间格：放行、截止、占用、停机与班段边界都落在 10 分钟格上（工时为格的整数倍；跨 50% 效率日时完工可能落在
// 半格，早停界亦无需落在格上），但最早可行开工只由放行、班段边界、占用终点与停机终点决定，恒落在格上，神谕逐格扫描不会漏掉它。
const gridUs = 10 * minuteUs

// splitMix 是测试用的确定性随机源。
type splitMix struct{ state uint64 }

func (r *splitMix) next() uint64 {
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

func (r *splitMix) below(n int64) int64 { return int64(r.next() % uint64(n)) }

// mergedDowntimes 是机台停机行的朴素合并（相交或首尾相接即并成一段）：放置避让的是停机并集，而不是逐行停机。
func mergedDowntimes(machine model.ResourceID) []calendar.Span {
	var rows []calendar.Span
	for _, r := range downtimeRows {
		if model.ResourceID(r.MachineIdx) == machine {
			rows = append(rows, calendar.Span{StartUs: r.StartUs, EndUs: r.EndUs})
		}
	}
	for i := 1; i < len(rows); i++ {
		for j := i; j > 0 && rows[j].StartUs < rows[j-1].StartUs; j-- {
			rows[j], rows[j-1] = rows[j-1], rows[j]
		}
	}
	var out []calendar.Span
	for _, g := range rows {
		if n := len(out); n > 0 && g.StartUs <= out[n-1].EndUs {
			out[n-1].EndUs = max(out[n-1].EndUs, g.EndUs)
			continue
		}
		out = append(out, g)
	}
	return out
}

// bruteShiftEnd 独立按候选终点枚举求正长尝试 [startUs, endUs) 在容量 cap 下的饱和推进终点：
// 候选终点 e 满足 e > startUs 且至少有 cap 段同时满足 StartUs < min(endUs, e) 与 EndUs >= e，取最大者。
func bruteShiftEnd(segs []calendar.Span, cap int, startUs, endUs int64) (int64, bool) {
	if cap == 0 {
		return 0, false
	}
	var best int64
	hit := false
	for _, g := range segs {
		e := g.EndUs
		if e <= startUs || hit && e <= best {
			continue
		}
		cutoff := min(endUs, e)
		count := 0
		for _, other := range segs {
			if other.StartUs < cutoff && other.EndUs >= e {
				count++
			}
		}
		if count >= cap {
			best, hit = e, true
		}
	}
	return best, hit
}

// oraclePlace 是 Place 的暴力神谕：冲突用独立候选终点枚举 bruteShiftEnd 判（机台容量 1、人员容量 opCap、停机用朴素合并并集），
// 冲突后的下一起点不直接跳终点，而是从当前起点逐格后移直到推出的尝试开工不早于本轮饱和推进终点。结局判定照 Place 文档的规则。
func oraclePlace(env *model.CardEnv, p Probe, bound Bound, machineSegs, operatorSegs []calendar.Span, opCap int) (Slot, bool) {
	downtimes := mergedDowntimes(p.Machine)
	forward := func(cur int64) (int64, int64, calendar.ForwardStatus, bool) {
		s, e, status := env.ForwardBounded(p.Operator, p.Urgent, cur, p.WorkUs, calendar.SearchEndDay(cur), p.HasFinishBy, p.FinishByUs)
		return s, e, status, status != calendar.ForwardCalendarExhausted && (p.WorkUs == 0 || e > s)
	}
	conflictTarget := func(s, e int64) (int64, bool) {
		mTo, mHit := bruteShiftEnd(machineSegs, 1, s, e)
		oTo, oHit := bruteShiftEnd(operatorSegs, opCap, s, e)
		dtTo, dtHit := bruteShiftEnd(downtimes, 1, s, e)
		if !mHit && !oHit && !dtHit {
			return 0, false
		}
		var target int64
		set := false
		for _, c := range [...]struct {
			to  int64
			hit bool
		}{{mTo, mHit}, {oTo, oHit}, {dtTo, dtHit}} {
			if c.hit && (!set || c.to > target) {
				target, set = c.to, true
			}
		}
		return target, true
	}
	placed := func(s, e int64, outcome Outcome) Slot {
		return Slot{StartUs: s, EndUs: e, Outcome: outcome, EndProven: true}
	}
	cur := p.ReleaseUs
	for {
		s, e, status, real := forward(cur)
		var target int64
		hit := false
		if real && p.WorkUs > 0 {
			target, hit = conflictTarget(s, e)
		}
		switch status {
		case calendar.ForwardCalendarExhausted:
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: CalendarExhausted}, false
		case calendar.ForwardDeadlineExceeded:
			if real && !hit {
				return placed(s, e, DeadlineExceeded), false
			}
			return Slot{StartUs: p.ReleaseUs, EndUs: p.ReleaseUs, Outcome: DeadlineExceeded}, false
		}
		if bound.Active && s > bound.EndUs {
			return Slot{}, true
		}
		if !hit {
			return placed(s, e, Placed), false
		}
		next := cur + gridUs
		for {
			s2, _, _, real2 := forward(next)
			if !real2 || s2 >= target {
				break
			}
			next += gridUs
		}
		cur = next
	}
}

// randomSegs 是 n 段落在格上的正长占用（可重叠）。
func randomSegs(r *splitMix, n int) []calendar.Span {
	var out []calendar.Span
	for range n {
		start := at(monday, 0) + gridUs*r.below(6*144)
		out = append(out, calendar.Span{StartUs: start, EndUs: start + gridUs*(1+r.below(47))})
	}
	return out
}

func timelineOfCap(segs []calendar.Span, cap uint8) Timeline {
	var t Timeline
	t.Init(cap)
	for _, g := range segs {
		t.Occupy(g.StartUs, g.EndUs, -1)
	}
	return t
}

func timelineOf(segs []calendar.Span) Timeline { return timelineOfCap(segs, 1) }

func randomProbe(r *splitMix) (Probe, Bound) {
	p := Probe{
		Machine:   [...]model.ResourceID{m0, m1}[r.below(2)],
		Operator:  [...]model.ResourceID{o0, o1, o2}[r.below(3)],
		Urgent:    r.below(2) == 0,
		ReleaseUs: at(monday, 0) + gridUs*r.below(5*144),
	}
	if r.below(8) != 0 {
		p.WorkUs = gridUs * (1 + r.below(90))
	}
	if r.below(3) == 0 {
		p.HasFinishBy, p.FinishByUs = true, p.ReleaseUs+gridUs*r.below(3*144)
	}
	var bound Bound
	if r.below(4) == 0 {
		bound = Bound{Active: true, EndUs: p.ReleaseUs + gridUs*r.below(2*144)}
	}
	return p, bound
}

// TestPlaceAgainstOracle：固定种子的随机放置逐字段对拍暴力神谕，并要求各种结局（含避让后放下）都被覆盖到。
func TestPlaceAgainstOracle(t *testing.T) {
	env := slotEnv(t)
	r := splitMix{state: 2026}
	var outcomes [3]int
	aborted, proven, shifted, zeroWork := 0, 0, 0, 0
	for range 1500 {
		p, bound := randomProbe(&r)
		opCap := uint8(1)
		switch r.below(4) {
		case 1:
			opCap = 2
		case 2:
			opCap = 3
		case 3:
			opCap = uint8(4 + r.below(calendar.MaxOperatorMachines-3))
		}
		machineSegs, operatorSegs := randomSegs(&r, int(r.below(7))), randomSegs(&r, int(r.below(10)))
		machine, operator := timelineOf(machineSegs), timelineOfCap(operatorSegs, opCap)
		got, gotAborted, lb := Place(&env, p, bound, p.ReleaseUs, &machine, &operator)
		want, wantAborted := oraclePlace(&env, p, bound, machineSegs, operatorSegs, int(opCap))
		if got != want || gotAborted != wantAborted {
			t.Fatalf("放置 %+v 早停界 %+v cap=%d（设备占用 %v，人员占用 %v）得 %+v/%v，神谕 %+v/%v", p, bound, opCap, machineSegs, operatorSegs, got,
				gotAborted, want, wantAborted)
		}
		if gotAborted {
			if !bound.prunes(lb) {
				t.Fatalf("放置 %+v 早停界 %+v 放弃却交出未越界下界 %d", p, bound, lb)
			}
			full, _ := oraclePlace(&env, p, Bound{}, machineSegs, operatorSegs, int(opCap))
			if full.Outcome == Placed && full.StartUs < lb {
				t.Fatalf("放置 %+v 放弃下界 %d 大于无界实际开工 %d", p, lb, full.StartUs)
			}
			aborted++
			continue
		}
		if lb != 0 {
			t.Fatalf("放置 %+v 未放弃却交出非零下界 %d", p, lb)
		}
		outcomes[got.Outcome]++
		if got.EndProven && got.Outcome == DeadlineExceeded {
			proven++
		}
		if first, _, status := env.ForwardBounded(p.Operator, p.Urgent, p.ReleaseUs, p.WorkUs, calendar.SearchEndDay(p.ReleaseUs), false, 0); got.Outcome == Placed && status == calendar.ForwardOK && got.StartUs > first {
			shifted++
		}
		if p.WorkUs == 0 && got.Outcome == Placed {
			zeroWork++
		}
	}
	t.Logf("结局 %v，已证越截止 %d，放弃 %d，避让后放下 %d，零工时 %d", outcomes, proven, aborted, shifted, zeroWork)
	if outcomes[Placed] < 300 || outcomes[DeadlineExceeded]-proven < 30 || proven < 30 || outcomes[CalendarExhausted] < 10 ||
		aborted < 30 || shifted < 100 || zeroWork < 30 {
		t.Fatalf("覆盖不足：结局 %v，已证越截止 %d，放弃 %d，避让后放下 %d，零工时 %d", outcomes, proven, aborted, shifted, zeroWork)
	}
}

// TestPairMemoMatchesDirectPlacement：多趟（每趟新时间线、每探针独立 PairMemo）里交错写占用与放置，记忆结果逐字段等于直接放置。
// 查询成串落在同一配对上，串内每次查询前可能写入单侧一段、两侧同区间一段（像一道自制工序排在该配对上次放下的槽位附近）或任意两段；
// 按测试侧记下的两次查询之间的新增，四类输入都要充分出现：没有新增、原结局放下且新增不使原槽位饱和冲突、原结局放下且新增使原槽位饱和冲突、
// 原结局不是放下；前两类之外的多段新增也要充分出现。
func TestPairMemoMatchesDirectPlacement(t *testing.T) {
	env := slotEnv(t)
	r := splitMix{state: 7}
	type pair struct{ machine, operator model.ResourceID }
	pairs := []pair{{m0, o0}, {m0, o1}, {m1, o1}, {m1, o2}}
	probeOf := func(k int, release int64) Probe {
		return Probe{
			Machine: pairs[k].machine, Operator: pairs[k].operator, Urgent: k%2 == 0, WorkUs: gridUs * (3 + 7*int64(k)),
			ReleaseUs: release, HasFinishBy: k == 3, FinishByUs: at(monday+3, 12),
		}
	}
	randomSpan := func() calendar.Span {
		start := at(monday, 0) + gridUs*r.below(3*144)
		return calendar.Span{StartUs: start, EndUs: start + gridUs*(1+r.below(12))}
	}
	type seen struct {
		machinePos, operatorPos int
		slot                    Slot
	}
	var classes [4]int // 没有新增、放下且不使原槽位饱和冲突、放下且使原槽位饱和冲突、原结局不是放下
	multi := 0         // 放下的原结局之后新增了不止一段
	for trial := range 150 {
		var timelines [5]Timeline
		var caps [5]uint8
		for i := range timelines {
			cap := uint8(1)
			if i >= int(o0) {
				cap = uint8(1 + (trial+i)%3)
			}
			caps[i] = cap
			timelines[i].Init(cap)
		}
		var logs [5][]calendar.Span // 每条时间线按写入顺序的段
		write := func(res int, g calendar.Span) {
			timelines[res].Occupy(g.StartUs, g.EndUs, -1)
			logs[res] = append(logs[res], g)
		}
		last := map[Probe]seen{}
		memos := map[Probe]*PairMemo{}
		for range 8 {
			k := int(r.below(int64(len(pairs))))
			p := probeOf(k, at(monday+int32(r.below(2)), 9))
			mi, oi := int(p.Machine), int(p.Operator)
			memo := memos[p]
			if memo == nil {
				memo = &PairMemo{}
				memos[p] = memo
			}
			for range 6 {
				prev, queried := last[p]
				near := randomSpan()
				if queried && prev.slot.Outcome == Placed {
					shift := gridUs * (r.below(9) - 4)
					near = calendar.Span{StartUs: prev.slot.StartUs + shift, EndUs: prev.slot.EndUs + shift}
				}
				switch r.below(6) {
				case 1:
					write([...]int{mi, oi}[r.below(2)], randomSpan())
				case 2, 3:
					write(mi, near)
					write(oi, near)
				case 4:
					write(int(r.below(5)), randomSpan())
					write(int(r.below(5)), randomSpan())
				}
				if queried {
					class := cacheInputClass(p, prev.slot, prev.machinePos, prev.operatorPos, logs[mi], logs[oi], int(caps[oi]))
					classes[class]++
					if (class == 1 || class == 2) && (len(logs[mi])-prev.machinePos)+(len(logs[oi])-prev.operatorPos) > 1 {
						multi++
					}
				}
				got, pruned := memo.Place(&env, p, Bound{}, &timelines[mi], &timelines[oi])
				want, _, _ := Place(&env, p, Bound{}, p.ReleaseUs, &timelines[mi], &timelines[oi])
				if got != want || pruned {
					t.Fatalf("配对 %d 放行 %d：记忆 %+v（剪掉=%v），直接放置 %+v", k, p.ReleaseUs, got, pruned, want)
				}
				last[p] = seen{machinePos: len(logs[mi]), operatorPos: len(logs[oi]), slot: got}
			}
		}
	}
	t.Logf("没有新增 %d、放下且不使原槽位饱和冲突 %d、放下且使原槽位饱和冲突 %d、原结局不是放下 %d；其中多段新增 %d",
		classes[0], classes[1], classes[2], classes[3], multi)
	for c, n := range classes {
		if n < 200 {
			t.Fatalf("第 %d 类查询只有 %d 次：%v", c, n, classes)
		}
	}
	if multi < 200 {
		t.Fatalf("放下后多段新增的查询只有 %d 次", multi)
	}
}

// cacheInputClass 按两次查询之间是否新增段及完整占用日志在容量 opCap 下是否使原槽位失效归类：
// 0 没有新增；1 上次放下且零工时点事件或原槽位在完整日志下仍不命中饱和避让；2 上次放下且正工时在完整日志下命中避让；3 上次不是放下。
func cacheInputClass(p Probe, prev Slot, prevMachinePos, prevOperatorPos int, machineLogs, operatorLogs []calendar.Span, opCap int) int {
	switch {
	case len(machineLogs) == prevMachinePos && len(operatorLogs) == prevOperatorPos:
		return 0
	case prev.Outcome != Placed:
		return 3
	case p.WorkUs == 0:
		return 1
	}
	if _, hit := bruteShiftEnd(machineLogs, 1, prev.StartUs, prev.EndUs); hit {
		return 2
	}
	if _, hit := bruteShiftEnd(operatorLogs, opCap, prev.StartUs, prev.EndUs); hit {
		return 2
	}
	return 1
}

// TestPairMemoDeadlineTrap：有闭截止时被撞的放下结果不能从原开工续算。闭截止 14 格、放行 0、10 格工时、设备忙段 [0,4)：先放下
// [4,14)；之后设备相继写入 [5,11) 与 [12,22) 两段才首次重查。直接放置从 0 起：[0,10) 冲突跳到 11，[11,21) 越截止又撞 [12,22)，是
// 未证的越截止；若从 4 续算：[4,14) 冲突跳到 22，[22,32) 越截止且无冲突，会错成已证。
func TestPairMemoDeadlineTrap(t *testing.T) {
	env := slotEnv(t)
	base := at(monday, 8)
	u := func(k int64) int64 { return base + k*gridUs }
	p := Probe{Machine: m1, Operator: o0, WorkUs: 10 * gridUs, ReleaseUs: u(0), HasFinishBy: true, FinishByUs: u(14)}
	first := Slot{StartUs: u(4), EndUs: u(14), Outcome: Placed, EndProven: true}
	unproven := Slot{StartUs: u(0), EndUs: u(0), Outcome: DeadlineExceeded}
	var memo PairMemo
	var machine, operator Timeline
	machine.Init(1)
	operator.Init(1)
	machine.Occupy(u(0), u(4), -1)
	if got, _ := memo.Place(&env, p, Bound{}, &machine, &operator); got != first {
		t.Fatalf("首查 %+v，应为 %+v", got, first)
	}
	machine.Occupy(u(5), u(11), -1)
	machine.Occupy(u(12), u(22), -1)
	direct, _, _ := Place(&env, p, Bound{}, p.ReleaseUs, &machine, &operator)
	if got, _ := memo.Place(&env, p, Bound{}, &machine, &operator); got != unproven || direct != unproven {
		t.Fatalf("重查：记忆 %+v，直接放置 %+v，应为 %+v", got, direct, unproven)
	}
}

// TestPairMemoResumesWithoutDeadline：没有截止、10 格工时、设备忙段 [0,4)，先放下 [4,14)。每次两段一起写入后重查，记忆与直接放置
// 逐字段相同：[30,33) 与人员上的 [40,41) 都不碰原槽位，原样复用；[5,11) 与人员上的 [12,22) 撞了原槽位，从原开工续算，一路避让到
// 14:50 的尝试跨夜又撞上设备停机（周一 22:00 到周二 01:00），最终周二 08:00 开工；[1,3) 与 [23,25) 都在新槽位之前，再次原样复用。
func TestPairMemoResumesWithoutDeadline(t *testing.T) {
	env := slotEnv(t)
	base := at(monday, 8)
	u := func(k int64) int64 { return base + k*gridUs }
	p := Probe{Machine: m1, Operator: o0, WorkUs: 10 * gridUs, ReleaseUs: u(0)}
	var memo PairMemo
	var machine, operator Timeline
	machine.Init(1)
	operator.Init(1)
	machine.Occupy(u(0), u(4), -1)
	placed := func(startUs, endUs int64) Slot {
		return Slot{StartUs: startUs, EndUs: endUs, Outcome: Placed, EndProven: true}
	}
	resumed := placed(at(monday+1, 8), at(monday+1, 8)+10*gridUs)
	for _, c := range []struct {
		machine, operator [2]int64
		want              Slot
	}{
		{[2]int64{0, 0}, [2]int64{0, 0}, placed(u(4), u(14))},
		{[2]int64{30, 33}, [2]int64{40, 41}, placed(u(4), u(14))},
		{[2]int64{5, 11}, [2]int64{12, 22}, resumed},
		{[2]int64{1, 3}, [2]int64{23, 25}, resumed},
	} {
		if c.machine != c.operator {
			machine.Occupy(u(c.machine[0]), u(c.machine[1]), -1)
			operator.Occupy(u(c.operator[0]), u(c.operator[1]), -1)
		}
		direct, _, _ := Place(&env, p, Bound{}, p.ReleaseUs, &machine, &operator)
		if got, _ := memo.Place(&env, p, Bound{}, &machine, &operator); got != c.want || direct != c.want {
			t.Fatalf("写入 %v/%v 后：记忆 %+v，直接放置 %+v，应为 %+v", c.machine, c.operator, got, direct, c.want)
		}
	}
}

// TestPairMemoTransitions 显式核对 PairMemo 8 条状态转移规则：
//   - memoEmpty 剪枝写入 memoPrunedLB(lbStartUs)；后续更紧/同界直接 O(1) 剪掉；界等于 lbStartUs、放宽或撤销从放行重算并覆写；
//   - memoComplete 段数未变时被更紧界剪掉仍保持 memoComplete；
//   - memoComplete(Placed) 零工时点事件在新增覆盖段后仍走无冲突复用且被更紧界剪掉仍保持 memoComplete；
//   - memoComplete(Placed) 被新增占用撞毁且重算被界剪掉时覆写为 memoPrunedLB；
//   - memoComplete(DeadlineExceeded / CalendarExhausted) 段数变化时严禁走无冲突复用，必从放行重算（含已证越截止被新增占用变为未证，
//     及未证越截止被新增占用变为日历耗尽）。
func TestPairMemoTransitions(t *testing.T) {
	env := slotEnv(t)

	// 1. memoEmpty -> memoPrunedLB -> O(1) 命中不重算 -> 界等于旧 lb 重算并刷新 lb -> 放宽转 memoComplete -> 收紧界仍保持 memoComplete。
	t.Run("prunedLB_lifecycle", func(t *testing.T) {
		p := Probe{Machine: m1, Operator: o0, WorkUs: hourUs, ReleaseUs: at(monday, 8)}
		var memo PairMemo
		var machine, operator Timeline
		machine.Init(1)
		operator.Init(1)
		machine.Occupy(at(monday, 8), at(monday, 10), -1)
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 9)}, &machine, &operator); !pruned {
			t.Fatalf("首次应被早停界剪掉")
		}
		if memo.state != memoPrunedLB || memo.lbStartUs != at(monday, 10) {
			t.Fatalf("剪枝后状态 (%v, lb=%d)，应为 (memoPrunedLB, %d)", memo.state, memo.lbStartUs, at(monday, 10))
		}
		// 新增人员占用至 11:00 后再按原界 09:00 查询：O(1) 命中 memoPrunedLB，不重算，lbStartUs 仍保持 10:00。
		operator.Occupy(at(monday, 8), at(monday, 11), -1)
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 9)}, &machine, &operator); !pruned || memo.state != memoPrunedLB || memo.lbStartUs != at(monday, 10) {
			t.Fatalf("仍严于旧 lb 时应直接命中剪掉且 lb 保持 10:00：pruned=%v state=%v lb=%d", pruned, memo.state, memo.lbStartUs)
		}
		// 界放宽到恰好等于旧 lb（10:00）：从放行重算，受人员占用推到 11:00 再次被剪并更新 lb 为 11:00。
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 10)}, &machine, &operator); !pruned || memo.state != memoPrunedLB || memo.lbStartUs != at(monday, 11) {
			t.Fatalf("界等于旧 lb 重算后应更新 lb 为 11:00：pruned=%v state=%v lb=%d", pruned, memo.state, memo.lbStartUs)
		}
		// 界等于新 lb（11:00）：不剪，从放行重算放下 [11:00, 12:00) 并转 memoComplete。
		full := Slot{StartUs: at(monday, 11), EndUs: at(monday, 12), Outcome: Placed, EndProven: true}
		if got, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 11)}, &machine, &operator); pruned || got != full || memo.state != memoComplete {
			t.Fatalf("界等于新 lb 时应重算放下并转 memoComplete：got=%+v pruned=%v state=%v", got, pruned, memo.state)
		}
		// 收紧界剪掉已完成的槽位：保持 memoComplete。
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 9)}, &machine, &operator); !pruned || memo.state != memoComplete {
			t.Fatalf("Complete 被更紧界剪掉后仍应保持 memoComplete：pruned=%v state=%v", pruned, memo.state)
		}
		// 撤销界后直接复用 Complete 槽位。
		if got, pruned := memo.Place(&env, p, Bound{}, &machine, &operator); pruned || got != full || memo.state != memoComplete {
			t.Fatalf("撤销界后应交出原槽位：got=%+v pruned=%v state=%v", got, pruned, memo.state)
		}
	})

	// 2. memoComplete(Placed) 冲突重算被剪掉 -> 覆写为 memoPrunedLB，随后放宽界重算得到新槽位。
	t.Run("conflict_overwrites_to_prunedLB", func(t *testing.T) {
		p := Probe{Machine: m1, Operator: o0, WorkUs: hourUs, ReleaseUs: at(monday, 8)}
		var memo PairMemo
		var machine, operator Timeline
		machine.Init(1)
		operator.Init(1)
		first := Slot{StartUs: at(monday, 8), EndUs: at(monday, 9), Outcome: Placed, EndProven: true}
		if got, pruned := memo.Place(&env, p, Bound{}, &machine, &operator); pruned || got != first {
			t.Fatalf("首查 %+v/%v，应为 %+v", got, pruned, first)
		}
		machine.Occupy(at(monday, 8), at(monday, 12), -1)
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 10)}, &machine, &operator); !pruned {
			t.Fatalf("冲突重算后应被早停界剪掉")
		}
		if memo.state != memoPrunedLB || memo.lbStartUs != at(monday, 12) {
			t.Fatalf("冲突重算被剪后应覆写为 memoPrunedLB(12:00)：state=%v lb=%d", memo.state, memo.lbStartUs)
		}
		second := Slot{StartUs: at(monday, 12), EndUs: at(monday, 13), Outcome: Placed, EndProven: true}
		if got, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: at(monday, 13)}, &machine, &operator); pruned || got != second || memo.state != memoComplete {
			t.Fatalf("放宽界重算得 %+v/%v state=%v，应为 %+v", got, pruned, memo.state, second)
		}
	})

	// 3. 零工时点事件：周二 12:30 放行，o1 午休至 13:00 落点 13:00，同工序在 o0（08-16）上落点 12:30 形成真实早停界 12:30；
	// 新增覆盖 13:00 的占用仍视作无冲突，更新段数并保持 memoComplete（含被 12:30 界剪掉）。
	t.Run("zero_work_ignores_occupancy", func(t *testing.T) {
		release := at(monday+1, 12) + 30*minuteUs
		p := Probe{Machine: m1, Operator: o1, WorkUs: 0, ReleaseUs: release}
		want := Slot{StartUs: at(monday+1, 13), EndUs: at(monday+1, 13), Outcome: Placed, EndProven: true}
		var memo PairMemo
		var machine, operator Timeline
		machine.Init(1)
		operator.Init(1)
		if got, pruned := memo.Place(&env, p, Bound{}, &machine, &operator); pruned || got != want {
			t.Fatalf("首查 %+v/%v，应为 %+v", got, pruned, want)
		}
		machine.Occupy(at(monday+1, 12), at(monday+1, 14), -1)
		operator.Occupy(at(monday+1, 12), at(monday+1, 14), -1)
		// o0 同期零工时落点在 12:30，作为自动派工真实早停界剪掉 o1 的 13:00。
		var emptyOp Timeline
		emptyOp.Init(1)
		other, _, _ := Place(&env, Probe{Machine: m1, Operator: o0, WorkUs: 0, ReleaseUs: release}, Bound{}, release, &machine, &emptyOp)
		if other.Outcome != Placed || other.EndUs != release {
			t.Fatalf("对照人员 o0 应在 12:30 放下，实际 %+v", other)
		}
		if _, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: other.EndUs}, &machine, &operator); !pruned {
			t.Fatalf("真实早停界 12:30 应剪掉 o1 的 13:00 零工时槽位")
		}
		if memo.state != memoComplete || memo.machineSegs != 1 || memo.operatorSegs != 1 {
			t.Fatalf("零工时无冲突复用被剪后应刷新段数并保持 memoComplete：%+v", memo)
		}
		if got, pruned := memo.Place(&env, p, Bound{Active: true, EndUs: want.StartUs}, &machine, &operator); pruned || got != want {
			t.Fatalf("界等于零工时开工 13:00 时不应剪掉：got=%+v pruned=%v", got, pruned)
		}
	})

	// 4. DeadlineExceeded / CalendarExhausted 段数一变必从放行重算（禁止走无冲突复用），覆盖三类真实结局翻转：
	//    (a) 已证越截止 -> 未证越截止；(b) 日历耗尽 -> 未证越截止；(c) 未证越截止 -> 日历耗尽。
	t.Run("non_placed_recomputes_on_seg_change", func(t *testing.T) {
		// (a) 周二 08:00 放行、10h 工时、截止周二 16:00：空时间线已证越截止，新增占用后翻转为未证越截止。
		pA := Probe{Machine: m1, Operator: o0, WorkUs: 10 * hourUs, ReleaseUs: at(monday+1, 8), HasFinishBy: true, FinishByUs: at(monday+1, 16)}
		provenA := Slot{StartUs: at(monday+1, 8), EndUs: at(monday+2, 10), Outcome: DeadlineExceeded, EndProven: true}
		unprovenA := Slot{StartUs: pA.ReleaseUs, EndUs: pA.ReleaseUs, Outcome: DeadlineExceeded}
		var memoA PairMemo
		var mA, oA Timeline
		mA.Init(1)
		oA.Init(1)
		if got, pruned := memoA.Place(&env, pA, Bound{}, &mA, &oA); pruned || got != provenA {
			t.Fatalf("(a) 首查 %+v/%v，应为 %+v", got, pruned, provenA)
		}
		mA.Occupy(at(monday+1, 10), at(monday+1, 11), -1)
		directA, _, _ := Place(&env, pA, Bound{}, pA.ReleaseUs, &mA, &oA)
		if got, pruned := memoA.Place(&env, pA, Bound{}, &mA, &oA); pruned || got != unprovenA || directA != unprovenA {
			t.Fatalf("(a) 已证越截止遇新增占用：记忆 %+v/%v，直接 %+v，应为 %+v", got, pruned, directA, unprovenA)
		}

		// (b) 周五 08:00 放行、3h 工时、截止 12:00、设备占 08-09 与 11:30-16:00：首查日历耗尽，新增人员占 08-10 后翻转为未证越截止。
		fri := monday + 4
		pB := Probe{Machine: m1, Operator: o0, WorkUs: 3 * hourUs, ReleaseUs: at(fri, 8), HasFinishBy: true, FinishByUs: at(fri, 12)}
		exhaustedB := Slot{StartUs: pB.ReleaseUs, EndUs: pB.ReleaseUs, Outcome: CalendarExhausted}
		unprovenB := Slot{StartUs: pB.ReleaseUs, EndUs: pB.ReleaseUs, Outcome: DeadlineExceeded}
		var memoB PairMemo
		var mB, oB Timeline
		mB.Init(1)
		oB.Init(1)
		mB.Occupy(at(fri, 8), at(fri, 9), -1)
		mB.Occupy(at(fri, 11)+30*minuteUs, at(fri, 16), -1)
		if got, pruned := memoB.Place(&env, pB, Bound{}, &mB, &oB); pruned || got != exhaustedB {
			t.Fatalf("(b) 首查 %+v/%v，应为 %+v", got, pruned, exhaustedB)
		}
		oB.Occupy(at(fri, 8), at(fri, 10), -1)
		directB, _, _ := Place(&env, pB, Bound{}, pB.ReleaseUs, &mB, &oB)
		if got, pruned := memoB.Place(&env, pB, Bound{}, &mB, &oB); pruned || got != unprovenB || directB != unprovenB {
			t.Fatalf("(b) 日历耗尽遇新增占用：记忆 %+v/%v，直接 %+v，应为 %+v", got, pruned, directB, unprovenB)
		}

		// (c) 周五 08:00 放行、3h 工时、截止 11:30、设备占 08-09 与 11:30-16:00：首查未证越截止，新增人员占 08-16 后翻转为日历耗尽。
		pC := Probe{Machine: m1, Operator: o0, WorkUs: 3 * hourUs, ReleaseUs: at(fri, 8), HasFinishBy: true, FinishByUs: at(fri, 11) + 30*minuteUs}
		unprovenC := Slot{StartUs: pC.ReleaseUs, EndUs: pC.ReleaseUs, Outcome: DeadlineExceeded}
		exhaustedC := Slot{StartUs: pC.ReleaseUs, EndUs: pC.ReleaseUs, Outcome: CalendarExhausted}
		var memoC PairMemo
		var mC, oC Timeline
		mC.Init(1)
		oC.Init(1)
		mC.Occupy(at(fri, 8), at(fri, 9), -1)
		mC.Occupy(at(fri, 11)+30*minuteUs, at(fri, 16), -1)
		if got, pruned := memoC.Place(&env, pC, Bound{}, &mC, &oC); pruned || got != unprovenC {
			t.Fatalf("(c) 首查 %+v/%v，应为 %+v", got, pruned, unprovenC)
		}
		oC.Occupy(at(fri, 8), at(fri, 16), -1)
		directC, _, _ := Place(&env, pC, Bound{}, pC.ReleaseUs, &mC, &oC)
		if got, pruned := memoC.Place(&env, pC, Bound{}, &mC, &oC); pruned || got != exhaustedC || directC != exhaustedC {
			t.Fatalf("(c) 未证越截止遇新增占用：记忆 %+v/%v，直接 %+v，应为 %+v", got, pruned, directC, exhaustedC)
		}
	})
}

// TestTimelineShiftEnd：乱序写入可重叠的段后，正长尝试避让到起点早于其完工的段里最大的终点；覆盖空时间线、首尾 O(1) 快路径与二分路径，
// 并核对停机并集在统一 shiftEnd 下的相同边界。
func TestTimelineShiftEnd(t *testing.T) {
	var empty Timeline
	empty.Init(1)
	if to, hit := shiftEnd(empty.steps, 0, 10); to != 0 || hit {
		t.Fatalf("空时间线 shiftEnd=(%d,%v)，应为 (0,false)", to, hit)
	}
	if to, hit := shiftEnd(nil, 0, 10); to != 0 || hit {
		t.Fatalf("空停机 shiftEnd=(%d,%v)，应为 (0,false)", to, hit)
	}
	var tl Timeline
	tl.Init(1)
	for _, g := range [][2]int64{{30, 40}, {10, 50}, {20, 25}, {10, 12}, {60, 61}, {2, 5}} {
		tl.Occupy(g[0], g[1], -1)
	}
	for _, c := range []struct {
		s, e, to int64
		hit      bool
	}{
		{0, 2, 0, false},   // 完工恰在首段起点（首段快路径边界）
		{50, 60, 0, false}, // 完工恰在末段起点且前序 maxEnd==startUs（末段快路径边界）
		{5, 10, 0, false},
		{5, 11, 50, true},
		{49, 50, 50, true},
		{55, 70, 61, true}, // 末段命中快路径
		{61, 90, 0, false}, // 开工恰在最大终点（尾部无冲突快路径边界）
		{26, 29, 50, true}, // 落在 [10,50) 里
		{3, 4, 5, true},
	} {
		if to, hit := shiftEnd(tl.steps, c.s, c.e); to != c.to || hit != c.hit {
			t.Fatalf("shiftEnd(%d,%d)=(%d,%v)，应为 (%d,%v)", c.s, c.e, to, hit, c.to, c.hit)
		}
	}
	tl.Occupy(62, 71, -1)
	tl.Occupy(63, 71, -1)
	if to, hit := shiftEnd(tl.steps, 61, 62); to != 0 || hit {
		t.Fatalf("shiftEnd(61,62)=(%d,%v)，应为 (0,false)", to, hit)
	}
	if to, hit := shiftEnd(tl.steps, 61, 63); to != 71 || !hit {
		t.Fatalf("shiftEnd(61,63)=(%d,%v)，应为 (71,true)", to, hit)
	}
	for i := 1; i < len(tl.steps); i++ {
		if tl.steps[i].StartUs <= tl.steps[i-1].StartUs || tl.steps[i].EndUs <= tl.steps[i-1].EndUs {
			t.Fatalf("K=1 饱和推进记录应严格递增：%+v", tl.steps)
		}
	}
	spans := []calendar.Span{{StartUs: 10, EndUs: 20}, {StartUs: 30, EndUs: 40}, {StartUs: 60, EndUs: 70}}
	for _, c := range []struct {
		s, e, to int64
		hit      bool
	}{
		{0, 10, 0, false},
		{70, 80, 0, false},
		{40, 60, 0, false},
		{20, 30, 0, false},
		{25, 35, 40, true},
		{55, 65, 70, true},
		{65, 90, 70, true},
	} {
		if to, hit := shiftEnd(spans, c.s, c.e); to != c.to || hit != c.hit {
			t.Fatalf("shiftEnd(停机 %d,%d)=(%d,%v)，应为 (%d,%v)", c.s, c.e, to, hit, c.to, c.hit)
		}
	}
}

// TestTimelineSaturationStepsAndMultiBlockers：在 cap ∈ [1..16] 上随机乱序写入并核对饱和推进记录与暴力定义逐点等价
// （含 K=1 逐位等价、乱序写入、同起点合批），并核对 PlaceWithBlockers 收集 K>1 多阻塞工序集合与过滤硬底/停机覆盖。
func TestTimelineSaturationStepsAndMultiBlockers(t *testing.T) {
	r := splitMix{state: 20261220}
	hits, misses := 0, 0
	for cap := uint8(1); cap <= calendar.MaxOperatorMachines; cap++ {
		capHits, capMisses := 0, 0
		for trial := range 40 {
			var tl Timeline
			tl.Init(cap)
			mid := int64(15 + r.below(15))
			dense := int(cap)
			extra := int(r.below(8))
			if cap > 1 && trial < 8 {
				// 前 8 趟只放 cap-1 段覆盖共同时间点，直接检验未饱和（cap-1）放行边界。
				dense = int(cap) - 1
				extra = 0
			}
			segs := make([]calendar.Span, 0, dense+extra)
			for range dense {
				s := mid - int64(r.below(10))
				e := mid + 1 + int64(r.below(10))
				tl.Occupy(s, e, -1)
				segs = append(segs, calendar.Span{StartUs: s, EndUs: e})
			}
			for range extra {
				s := int64(r.below(40))
				e := s + 1 + int64(r.below(20))
				tl.Occupy(s, e, -1)
				segs = append(segs, calendar.Span{StartUs: s, EndUs: e})
			}
			for i := 1; i < len(tl.steps); i++ {
				if tl.steps[i].StartUs <= tl.steps[i-1].StartUs || tl.steps[i].EndUs <= tl.steps[i-1].EndUs {
					t.Fatalf("cap=%d steps 非严格递增：%+v", cap, tl.steps)
				}
			}
			// 独立按候选终点枚举 bruteShiftEnd 核对 shiftEnd 逐点等价。
			for range 25 {
				qs := int64(r.below(50))
				qe := qs + 1 + int64(r.below(15))
				gotTo, gotHit := shiftEnd(tl.steps, qs, qe)
				wantTo, wantHit := bruteShiftEnd(segs, int(cap), qs, qe)
				if gotHit != wantHit || gotTo != wantTo {
					t.Fatalf("cap=%d query=[%d,%d)：got=(%d,%v) want=(%d,%v)", cap, qs, qe, gotTo, gotHit, wantTo, wantHit)
				}
				if gotHit {
					capHits++
					hits++
				} else {
					capMisses++
					misses++
				}
			}
		}
		if capHits == 0 || capMisses == 0 {
			t.Fatalf("cap=%d 饱和推进覆盖不足：hits=%d misses=%d", cap, capHits, capMisses)
		}
	}
	if hits < 500 || misses < 500 {
		t.Fatalf("饱和推进差分命中不足：hits=%d misses=%d", hits, misses)
	}

	// K=2 多阻塞者收集：08:00-11:00(op 5) 与 09:00-10:00(op 6) 满载 [09:00, 10:00)，
	// 1) 08:00 起 1h 槽位不触发满载直接放下；
	// 2) 08:00 起 2h 槽位推至 10:00，返回双阻塞 {5, 6}；
	// 3) 若其中一段是固定占用 (-1)，仅返回可移动阻塞者；
	// 4) 若被停机同终点/更晚终点覆盖，阻塞集合清空。
	env := slotEnv(t)
	var emptyM, opTL Timeline
	emptyM.Init(1)
	opTL.Init(2)
	opTL.Occupy(at(monday, 8), at(monday, 11), 5)
	opTL.Occupy(at(monday, 9), at(monday, 10), 6)
	pShort := Probe{Machine: m1, Operator: o0, ReleaseUs: at(monday, 8), WorkUs: hourUs}
	if s, bm, bp := PlaceWithBlockers(&env, pShort, &emptyM, &opTL); s.Outcome != Placed || s.StartUs != at(monday, 8) || bm != -1 || bp.N != 0 {
		t.Fatalf("K=2 未满载应直接放下且无阻塞：s=%+v bm=%d bp=%+v", s, bm, bp)
	}
	pLong := Probe{Machine: m1, Operator: o0, ReleaseUs: at(monday, 8), WorkUs: 2 * hourUs}
	s, bm, bp := PlaceWithBlockers(&env, pLong, &emptyM, &opTL)
	if s.Outcome != Placed || s.StartUs != at(monday, 10) || bm != -1 || bp.N != 2 || bp.Ops[0] != 5 || bp.Ops[1] != 6 {
		t.Fatalf("K=2 应推至 10:00 并收双阻塞 {5,6}：s=%+v bm=%d bp=%+v", s, bm, bp)
	}
	opTL.Init(2)
	opTL.Occupy(at(monday, 8), at(monday, 11), -1)
	opTL.Occupy(at(monday, 9), at(monday, 10), 7)
	s, bm, bp = PlaceWithBlockers(&env, pLong, &emptyM, &opTL)
	if s.Outcome != Placed || s.StartUs != at(monday, 10) || bm != -1 || bp.N != 1 || bp.Ops[0] != 7 {
		t.Fatalf("K=2 应过滤硬底 -1 仅保留 {7}：s=%+v bm=%d bp=%+v", s, bm, bp)
	}
	// 机台 0 在 10:00-11:00 有停机：停机终点 11:00 > 人员饱和终点 10:00，阻塞集合清空。
	pDT := Probe{Machine: m0, Operator: o0, ReleaseUs: at(monday, 9), WorkUs: 2 * hourUs}
	s, bm, bp = PlaceWithBlockers(&env, pDT, &emptyM, &opTL)
	if s.Outcome != Placed || s.StartUs != at(monday, 11) || bm != -1 || bp.N != 0 {
		t.Fatalf("停机胜出时阻塞集合应清空：s=%+v bm=%d bp=%+v", s, bm, bp)
	}
	// 同起点写入保持插入序（含合法 owner=0），且 to < endUs 时不误收恰在 to 时刻开工的并行工序。
	opTL.Init(2)
	opTL.Occupy(at(monday, 8), at(monday, 9), 0)
	opTL.Occupy(at(monday, 8), at(monday, 9), 1)
	opTL.Occupy(at(monday, 9), at(monday, 10), 2)
	s, bm, bp = PlaceWithBlockers(&env, pLong, &emptyM, &opTL)
	if s.Outcome != Placed || s.StartUs != at(monday, 9) || bm != -1 || bp.N != 2 || bp.Ops[0] != 0 || bp.Ops[1] != 1 {
		t.Fatalf("同起点插入序与 cutoff 边界不符：s=%+v bm=%d bp=%+v", s, bm, bp)
	}
}

// TestTimelineDeterministicSequences：在 K ∈ {0, 1, 2, 4, 16} 上对单一 Timeline 实例交叉执行 1970 前负微秒、跨零点、
// 尾插、中插、重复高度、Reset、换容量 Init 及同起点多 owner 写入，每步与独立参照 bruteShiftEnd 全网格对账。
func TestTimelineDeterministicSequences(t *testing.T) {
	type op struct {
		start, end int64
		owner      int32
	}
	checkAll := func(t *testing.T, label string, tl *Timeline, log []calendar.Span, wantOwners []int32, cap uint8) {
		t.Helper()
		if tl.Len() != len(log) {
			t.Fatalf("%s：Len()=%d，应为 %d", label, tl.Len(), len(log))
		}
		if !slices.Equal(tl.owners, wantOwners) {
			t.Fatalf("%s：owners=%v，应为 %v", label, tl.owners, wantOwners)
		}
		if cap == 0 {
			if len(tl.steps) != 0 || len(tl.tailTop) != 0 {
				t.Fatalf("%s：K=0 不应产出 steps/tailTop：steps=%+v tailTop=%+v", label, tl.steps, tl.tailTop)
			}
		}
		for i := 1; i < len(tl.steps); i++ {
			if tl.steps[i].StartUs <= tl.steps[i-1].StartUs || tl.steps[i].EndUs <= tl.steps[i-1].EndUs {
				t.Fatalf("%s：steps 非严格递增：%+v", label, tl.steps)
			}
		}
		var pts []int64
		for _, g := range log {
			pts = append(pts, g.StartUs-1, g.StartUs, g.StartUs+1, g.EndUs-1, g.EndUs, g.EndUs+1)
		}
		pts = append(pts, -2000, -500, 0, 500, 2000)
		slices.Sort(pts)
		pts = slices.Compact(pts)
		for i, qs := range pts {
			for _, qe := range pts[i+1:] {
				gotTo, gotHit := shiftEnd(tl.steps, qs, qe)
				wantTo, wantHit := bruteShiftEnd(log, int(cap), qs, qe)
				if gotHit != wantHit || gotTo != wantTo {
					t.Fatalf("%s query=[%d,%d)：got=(%d,%v) want=(%d,%v) steps=%+v", label, qs, qe, gotTo, gotHit, wantTo, wantHit, tl.steps)
				}
			}
		}
	}

	insertLog := func(log []calendar.Span, owners []int32, o op) ([]calendar.Span, []int32) {
		k := 0
		for k < len(log) && log[k].StartUs <= o.start {
			k++
		}
		log = slices.Insert(log, k, calendar.Span{StartUs: o.start, EndUs: o.end})
		owners = slices.Insert(owners, k, o.owner)
		return log, owners
	}

	var tl Timeline
	// 1. 依次按 K ∈ {0, 1, 2, 4, 16, 2, 0} 复用同一 Timeline 实例，验证跨容量 Init、Reset、负微秒、跨零点与重复高度。
	caps := []uint8{0, 1, 2, 4, 16, 2, 0}
	baseSeq := []op{
		{-1000, -400, 10}, // 1970 前负微秒
		{-600, -200, 11},  // 尾插，负微秒
		{-800, -200, 12},  // 中插，重复高度 -200
		{-800, -100, 13},  // 同起点 -800，插入在 12 之后
		{-300, 300, 14},   // 跨零点
		{-900, -500, 15},  // 负区间中插
		{0, 400, 16},      // 零点起点
		{0, 400, 17},      // 零点同起点同高度
		{-500, 400, 18},   // 跨零点中插，重复高度 400
		{100, 600, 19},    // 尾插
		{-100, 500, 20},   // 跨零点中插
		{50, 250, 21},     // 短段中插
	}
	for _, cap := range caps {
		tl.Init(cap)
		var log []calendar.Span
		var wantOwners []int32
		for step, o := range baseSeq {
			tl.Occupy(o.start, o.end, o.owner)
			log, wantOwners = insertLog(log, wantOwners, o)
			checkAll(t, "base", &tl, log, wantOwners, cap)
			if cap == 16 && step == len(baseSeq)-1 {
				// 写入 16 条共同覆盖 [0, 100) 的段（含中插与同起点），确认 K=16 真正触发饱和推进。
				for k := range 16 {
					extra := op{start: int64(-200 + (k%8)*25), end: int64(100 + (k%4)*50), owner: int32(100 + k)}
					tl.Occupy(extra.start, extra.end, extra.owner)
					log, wantOwners = insertLog(log, wantOwners, extra)
					checkAll(t, "k16-sat", &tl, log, wantOwners, cap)
				}
				if len(tl.steps) == 0 {
					t.Fatalf("K=16 共同覆盖 [0,100) 后 steps 为空，未达到饱和推进")
				}
				if to, hit := shiftEnd(tl.steps, 0, 100); !hit || to < 100 {
					t.Fatalf("K=16 在 [0,100) 未触发饱和推进：to=%d hit=%v steps=%+v", to, hit, tl.steps)
				}
			}
		}
		// Reset 清空后保留容量并重新写入另一组跨零点序列。
		tl.Reset()
		log, wantOwners = nil, nil
		checkAll(t, "after-reset", &tl, log, wantOwners, cap)
		for _, o := range []op{{-200, 100, 30}, {-200, 200, 31}, {-300, 150, 32}, {-100, 200, 33}} {
			tl.Occupy(o.start, o.end, o.owner)
			log, wantOwners = insertLog(log, wantOwners, o)
			checkAll(t, "post-reset", &tl, log, wantOwners, cap)
		}
	}

	// 2. 核对同起点写入在尾插与中插两种路径下都严格保持 owner 插入序。
	tl.Init(2)
	tl.Occupy(-500, -100, 1)
	tl.Occupy(-500, -200, 2)
	tl.Occupy(0, 200, 3)
	tl.Occupy(-500, -50, 4) // 中插到相同起点 -500 组尾部
	tl.Occupy(0, 300, 5)    // 尾插到相同起点 0 组尾部
	wantOwners := []int32{1, 2, 4, 3, 5}
	if !slices.Equal(tl.owners, wantOwners) {
		t.Fatalf("同起点 owner 顺序不符：got=%v want=%v", tl.owners, wantOwners)
	}
	bs := tl.collectBlockers(-50, -100)
	if bs.N != 2 || bs.Ops[0] != 1 || bs.Ops[1] != 4 {
		t.Fatalf("负微秒同起点阻塞集合不符：%+v", bs)
	}
}
