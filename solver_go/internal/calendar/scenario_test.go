package calendar

import "aps/solver_go/internal/wire"

// 属性测试与 Fuzz 共用的随机用例生成：小视界日历（30 分钟网格上的时段、网格点 ±1µs 的停机与查询窗口），固定种子与字节流
// 驱动同一个生成器。

// source 是确定性随机源：固定种子走 SplitMix64，Fuzz 时逐字节读取（读完返回 0）。
type source struct {
	state uint64
	data  []byte
	fuzz  bool
}

func (r *source) next() uint64 {
	if r.fuzz {
		if len(r.data) == 0 {
			return 0
		}
		b := r.data[0]
		r.data = r.data[1:]
		return uint64(b)
	}
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

func (r *source) intn(n int) int { return int(r.next() % uint64(n)) }

type scenario struct {
	t        Tables
	subjects []Subject
	windows  []Span
}

// randomPeriods 在 30 分钟网格上给一集时段：偶尔是 24h，其余 1～3 段、段间可首尾相接、总跨度不超过 24h。
func randomPeriods(r *source) []wire.CalPeriodRow {
	start := uint16(r.intn(48) * 30)
	if r.intn(6) == 0 {
		return []wire.CalPeriodRow{{LowMin: start, HighMin: start + dayMinutes}}
	}
	var out []wire.CalPeriodRow
	cursor := start
	for i := 0; i < 1+r.intn(3); i++ {
		if i > 0 {
			cursor += uint16(r.intn(3) * 30)
		}
		length := uint16((1 + r.intn(16)) * 30)
		if cursor+length-start > dayMinutes {
			break
		}
		out = append(out, wire.CalPeriodRow{LowMin: cursor, HighMin: cursor + length})
		cursor += length
	}
	return out
}

func jitter(r *source) int64 { return int64(r.intn(3)) - 1 }

func gridPoint(r *source, from, to int32) int64 {
	return dayStart(from+int32(r.intn(int(to-from)+1))) + int64(r.intn(48)*30)*minuteUs
}

func genScenario(r *source) scenario {
	first := dec10 + int32(r.intn(14))
	if r.intn(4) == 0 {
		first = int32(r.intn(8)) - 8
	}
	last := first + 2 + int32(r.intn(5))
	f := newFixture(first, last)
	sets := []uint32{0, f.set()}
	for i := 0; i < 1+r.intn(3); i++ {
		sets = append(sets, f.set(randomPeriods(r)...))
	}
	effs := []uint16{minEffBp, 5000, 8000, FullEffBp, maxEffBp}
	row := func() rowSpec {
		spec := rowSpec{holiday: r.intn(2) == 0, eff: effs[r.intn(len(effs))], set: sets[r.intn(len(sets))]}
		switch r.intn(5) {
		case 0:
		case 1:
			spec.normal = true
		case 2:
			spec.urgent = true
		default:
			spec.normal, spec.urgent = true, true
		}
		return spec
	}
	for d := first; d <= last; d++ {
		if r.intn(2) == 0 {
			f.global(d, row())
		}
	}
	profiles := r.intn(3)
	for i := 0; i < profiles; i++ {
		days := make([]uint32, 1+r.intn(3))
		for k := range days {
			days[k] = sets[r.intn(len(sets))]
		}
		f.profile(first-3+int32(r.intn(int(last-first)+7)), days...)
	}
	states := []wire.CalResourceState{wire.CalResourceActive, wire.CalResourceActive, wire.CalResourceInactive, wire.CalResourceMissing}
	sc := scenario{subjects: []Subject{global}}
	var machines []Subject
	for i := 0; i < 1+r.intn(2); i++ {
		m := f.machine(states[r.intn(len(states))])
		machines = append(machines, m)
		sc.subjects = append(sc.subjects, m)
	}
	for i := 0; i < 1+r.intn(3); i++ {
		shift, idx := wire.CalShiftBinding(r.intn(3)), uint32(0)
		if shift == wire.CalShiftProfile {
			if profiles == 0 {
				shift = wire.CalShiftNone
			} else {
				idx = uint32(r.intn(profiles))
			}
		}
		op := f.operator(states[r.intn(len(states))], shift, idx)
		sc.subjects = append(sc.subjects, op)
		for d := first; d <= last; d++ {
			if r.intn(4) == 0 {
				f.personal(op.Idx, d, row())
			}
		}
	}
	for _, m := range machines {
		for k := 0; k < r.intn(4); k++ {
			start := gridPoint(r, first, last) + jitter(r)
			length := int64(1 + r.intn(3))
			if r.intn(3) > 0 {
				length = int64(1+r.intn(12))*30*minuteUs + jitter(r)
			}
			f.downtime(m, start, start+length)
		}
	}
	lower, limit := dayStart(first+1), dayStart(last+1)
	for k := 0; k < 3; k++ {
		a := min(max(gridPoint(r, first+1, last)+jitter(r), lower), limit-1)
		b := a
		switch r.intn(4) {
		case 0:
		case 1:
			b = limit
		default:
			b = min(limit, a+int64(1+r.intn(96))*30*minuteUs+jitter(r))
		}
		sc.windows = append(sc.windows, Span{StartUs: a, EndUs: b})
	}
	sc.t = f.tables()
	return sc
}
