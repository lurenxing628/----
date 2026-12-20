package project

import (
	"math/rand"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// rcRandomFrame 生成一帧随机行约束请求：全部时刻在分钟网格上，计划行都落在窗口内且不引用缺失资源。
func rcRandomFrame(rng *rand.Rand) *occTestFrame {
	states := []wire.CalResourceState{wire.CalResourceActive, wire.CalResourceActive, wire.CalResourceInactive, wire.CalResourceMissing}
	machines := make([]wire.CalResourceState, 1+rng.Intn(3))
	for i := range machines {
		machines[i] = states[rng.Intn(len(states))]
	}
	operators := make([]wire.CalOperatorRow, 1+rng.Intn(3))
	for i := range operators {
		operators[i].State = states[rng.Intn(len(states))]
		if operators[i].State != wire.CalResourceMissing {
			operators[i].MaxMachines = 1
		}
		if rng.Intn(4) == 0 {
			operators[i].Shift = wire.CalShiftInvalid
		}
	}
	f := newOccTestFrame(wire.BitRowConstraints, machines, operators)
	for d := occTestDay0 - 1; d <= occTestDay0+5; d++ {
		if rng.Intn(2) == 0 {
			f.req.CalGlobalDays = append(f.req.CalGlobalDays, wire.CalGlobalDayRow{
				Day: d, AllowNormal: rng.Intn(3) > 0, AllowUrgent: rng.Intn(2) == 0, EffBp: 10000, PeriodSet: uint32(rng.Intn(3)),
			})
		}
	}
	for o := range operators {
		for d := occTestDay0 - 1; d <= occTestDay0+5; d++ {
			if rng.Intn(4) == 0 {
				f.req.CalPersonalDays = append(f.req.CalPersonalDays, wire.CalPersonalDayRow{
					OperatorIdx: uint32(o), Day: d, AllowNormal: rng.Intn(2) == 0, AllowUrgent: rng.Intn(2) == 0,
					EffBp: 10000, PeriodSet: uint32(rng.Intn(3)),
				})
			}
		}
	}
	for m := range machines {
		for k := rng.Intn(3); k > 0; k-- {
			lo := occAt(-1, int64(rng.Intn(7*1440)))
			f.req.Downtimes = append(f.req.Downtimes, wire.DowntimeInputRow{MachineIdx: uint32(m), StartUs: lo, EndUs: lo + int64(30+rng.Intn(600))*occTestMinute})
		}
	}
	ws := occAt(0, int64(rng.Intn(4*1440)))
	we := min(ws+int64(1+rng.Intn(2*1440))*occTestMinute, occAt(6, 0))
	f.req.RcWindowIdx = f.window(ws, we)
	nTypes := rng.Intn(4)
	for w := 0; w < nTypes; w++ {
		f.req.RcWorkTypes = append(f.req.RcWorkTypes, wire.RcWorkTypeInputRow{InternalAllowed: rng.Intn(4) > 0})
	}
	for m := range machines {
		capable := rng.Intn(4) > 0
		f.req.RcMachines = append(f.req.RcMachines, wire.RcMachineInputRow{HasCapability: capable})
		for w := 0; w < nTypes && capable; w++ {
			if rng.Intn(2) == 0 {
				f.req.RcMachineTypes = append(f.req.RcMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: uint32(m), WorkTypeIdx: uint32(w)})
			}
		}
	}
	for o := range operators {
		f.req.RcOperators = append(f.req.RcOperators, wire.RcOperatorInputRow{SkillsDeclared: rng.Intn(2) == 0})
		for m := range machines {
			if rng.Intn(3) > 0 {
				f.req.RcAuthorizations = append(f.req.RcAuthorizations, wire.RcAuthorizationInputRow{OperatorIdx: uint32(o), MachineIdx: uint32(m)})
			}
		}
		for w := 0; w < nTypes; w++ {
			if rng.Intn(2) == 0 {
				f.req.RcSkills = append(f.req.RcSkills, wire.RcSkillInputRow{OperatorIdx: uint32(o), WorkTypeIdx: uint32(w)})
			}
		}
	}
	present := func(n int, missing func(int) bool) int {
		if k := rng.Intn(n + 1); k < n && !missing(k) {
			return k
		}
		return rcNone
	}
	nRows := 1 + rng.Intn(12)
	for r := 0; r < nRows; r++ {
		minute := func(lo, hi int64) int64 { return lo + int64(rng.Intn(int((hi-lo)/occTestMinute)))*occTestMinute }
		var lo, hi int64
		if rng.Intn(3) == 0 {
			lo = minute(ws, we)
			hi = lo
		} else {
			lo = minute(ws-600*occTestMinute, we)
			hi = minute(max(lo, ws)+occTestMinute, we+600*occTestMinute+occTestMinute)
		}
		c := rcCase{
			lo: lo, hi: hi,
			machine:  present(len(machines), func(k int) bool { return machines[k] == wire.CalResourceMissing }),
			operator: present(len(operators), func(k int) bool { return operators[k].State == wire.CalResourceMissing }),
			workType: rng.Intn(nTypes+1) - 1, urgent: rng.Intn(3) == 0, wip: rng.Intn(5) == 0,
		}
		f.rcRow(c, uint32(rng.Intn(min(5, nRows))))
	}
	return f
}

// rcOracle 逐行按规则重算问题集，再按工序去重计数。资源状态、主人班段、日策略与人员投影（班段、可证覆盖）取 CAL 的事实：
// 点事件看排产口径的主人班段，正时长人员行逐分钟核对裁到窗口后的区间都落在可证覆盖里、再核真实两端的许可；停机直接读原始
// 停机行，授权、能力与技能直接按对表成员判断。
func rcOracle(f *occTestFrame) []wire.RcIssueCountRow {
	cal := f.admittedCalendar()
	req := &f.req
	w := req.Windows[req.RcWindowIdx]
	hasPair := func(n int, at func(int) [2]uint32, key [2]uint32) bool {
		for i := 0; i < n; i++ {
			if at(i) == key {
				return true
			}
		}
		return false
	}
	machineType := func(m, wt uint32) bool {
		return hasPair(len(req.RcMachineTypes), func(i int) [2]uint32 {
			return [2]uint32{req.RcMachineTypes[i].MachineIdx, req.RcMachineTypes[i].WorkTypeIdx}
		}, [2]uint32{m, wt})
	}
	authorized := func(o, m uint32) bool {
		return hasPair(len(req.RcAuthorizations), func(i int) [2]uint32 {
			return [2]uint32{req.RcAuthorizations[i].OperatorIdx, req.RcAuthorizations[i].MachineIdx}
		}, [2]uint32{o, m})
	}
	skilled := func(o, wt uint32) bool {
		return hasPair(len(req.RcSkills), func(i int) [2]uint32 { return [2]uint32{req.RcSkills[i].OperatorIdx, req.RcSkills[i].WorkTypeIdx} }, [2]uint32{o, wt})
	}
	byOp := make([]map[wire.RcIssue]bool, len(req.Arrangements))
	for i := range byOp {
		byOp[i] = map[wire.RcIssue]bool{}
	}
	for _, r := range req.RcRows {
		a := req.Arrangements[r.ArrangementIdx]
		got := byOp[a.OpIdx]
		point := a.StartUs == a.EndUs
		if point && !r.WipContinuation {
			subject := calendar.Subject{Kind: wire.CalSubjectGlobal}
			if a.HasOperator {
				subject = calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
			}
			owner, owned := cal.Owner(subject, a.StartUs)
			switch {
			case owned && owner.Permits(r.PriorityUrgent):
			case owned:
				got[wire.RcIssueOutsideCalendar] = true
			case cal.Day(subject, int32(a.StartUs/occTestDay)).State == wire.CalStateInvalid:
				got[wire.RcIssueCalendarUnavailable] = true
			default:
				got[wire.RcIssueOutsideCalendar] = true
			}
		}
		if !a.HasMachine {
			got[wire.RcIssueResourceMissing] = true
		} else if cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) == wire.CalResourceInactive {
			got[wire.RcIssueResourceInactive] = true
		}
		if !a.HasOperator {
			got[wire.RcIssueResourceMissing] = true
		} else {
			subject := calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
			if cal.State(subject) == wire.CalResourceInactive {
				got[wire.RcIssueResourceInactive] = true
			}
			if !point && !r.WipContinuation {
				p := cal.Project(subject, w.StartUs, w.EndExclUs)
				covered := true
				for t := max(a.StartUs, w.StartUs); t < min(a.EndUs, w.EndExclUs); t += occTestMinute {
					covered = covered && occKnownAt(p.Known, t)
				}
				allowedMinute := func(t int64) bool {
					for _, piece := range p.Pieces {
						if piece.StartUs <= t && t < piece.EndUs && (r.PriorityUrgent && piece.AllowUrgent || !r.PriorityUrgent && piece.AllowNormal) {
							return true
						}
					}
					return false
				}
				switch {
				case !covered:
					got[wire.RcIssueCalendarUnavailable] = true
				case a.StartUs >= w.StartUs && !allowedMinute(a.StartUs), a.EndUs <= w.EndExclUs && !allowedMinute(a.EndUs-occTestMinute):
					got[wire.RcIssueOutsideCalendar] = true
				}
			}
		}
		if !point && a.HasMachine {
			lo, hi := max(a.StartUs, w.StartUs), min(a.EndUs, w.EndExclUs)
			for _, d := range req.Downtimes {
				if d.MachineIdx == a.MachineIdx && d.StartUs < hi && d.EndUs > lo {
					got[wire.RcIssueMachineDowntime] = true
				}
			}
		}
		if r.WipContinuation {
			continue
		}
		if !r.HasWorkType || !a.HasMachine || !req.RcMachines[a.MachineIdx].HasCapability {
			got[wire.RcIssueWorkTypeUnknown] = true
		} else if !machineType(a.MachineIdx, r.WorkTypeIdx) || !req.RcWorkTypes[r.WorkTypeIdx].InternalAllowed {
			got[wire.RcIssueWorkTypeMismatch] = true
		}
		switch {
		case !a.HasOperator:
		case a.HasMachine && !authorized(a.OperatorIdx, a.MachineIdx):
			got[wire.RcIssueNotAuthorized] = true
		case req.RcOperators[a.OperatorIdx].SkillsDeclared && (!r.HasWorkType || !skilled(a.OperatorIdx, r.WorkTypeIdx)):
			got[wire.RcIssueNotQualified] = true
		}
	}
	var out []wire.RcIssueCountRow
	for issue := wire.RcIssueCalendarUnavailable; issue <= wire.RcIssueWorkTypeUnknown; issue++ {
		var n uint32
		for _, set := range byOp {
			if set[issue] {
				n++
			}
		}
		if n > 0 {
			out = append(out, wire.RcIssueCountRow{Code: issue, OperationCount: n})
		}
	}
	return out
}

// TestRowConstraintsOracle 随机帧与逐行重算一致，且九类问题都被命中。
func TestRowConstraintsOracle(t *testing.T) {
	var hits [wire.RcIssueWorkTypeUnknown + 1]int
	for seed := int64(1); seed <= 800; seed++ {
		f := rcRandomFrame(rand.New(rand.NewSource(seed)))
		resp, verdict := f.run()
		if verdict != "ok" {
			t.Fatalf("种子 %d：随机帧被拒绝 %s", seed, verdict)
		}
		want := rcOracle(f)
		if got, exp := rcIssueText(resp.RcIssueCounts), rcIssueText(want); got != exp {
			t.Fatalf("种子 %d：得到 %q，期望 %q", seed, got, exp)
		}
		for _, r := range want {
			hits[r.Code]++
		}
	}
	for issue := wire.RcIssueCalendarUnavailable; issue <= wire.RcIssueWorkTypeUnknown; issue++ {
		if hits[issue] == 0 {
			t.Errorf("随机帧没有命中 %s", rcIssueNames[issue])
		}
	}
	t.Logf("命中次数 %v", hits[1:])
}

// TestRowConstraintsRowOrderInvariant 打乱计划行与安排的提交顺序，计数不变。
func TestRowConstraintsRowOrderInvariant(t *testing.T) {
	rng := rand.New(rand.NewSource(5))
	for iter := 0; iter < 300; iter++ {
		f := rcRandomFrame(rng)
		base, _ := f.run()
		g := &occTestFrame{req: f.req}
		arrangements := rng.Perm(len(f.req.Arrangements))
		g.req.Arrangements = make([]wire.ArrangementInputRow, len(arrangements))
		for from, to := range arrangements {
			g.req.Arrangements[to] = f.req.Arrangements[from]
		}
		rows := rng.Perm(len(f.req.RcRows))
		g.req.RcRows = make([]wire.RcRowInputRow, len(rows))
		for from, to := range rows {
			r := f.req.RcRows[from]
			r.ArrangementIdx = uint32(arrangements[r.ArrangementIdx])
			g.req.RcRows[to] = r
		}
		shuffled, verdict := g.run()
		if verdict != "ok" || rcIssueText(shuffled.RcIssueCounts) != rcIssueText(base.RcIssueCounts) {
			t.Fatalf("第 %d 帧：%s %q，原序 %q", iter, verdict, rcIssueText(shuffled.RcIssueCounts), rcIssueText(base.RcIssueCounts))
		}
	}
}

// FuzzRowConstraintsOracle 是行约束暴力对照的模糊入口。
func FuzzRowConstraintsOracle(f *testing.F) {
	for seed := int64(1); seed <= 8; seed++ {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed int64) {
		g := rcRandomFrame(rand.New(rand.NewSource(seed)))
		resp, verdict := g.run()
		if verdict != "ok" || rcIssueText(resp.RcIssueCounts) != rcIssueText(rcOracle(g)) {
			t.Fatalf("种子 %d：%s %q，期望 %q", seed, verdict, rcIssueText(resp.RcIssueCounts), rcIssueText(rcOracle(g)))
		}
	})
}
