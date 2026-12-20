package preflight

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

const (
	normalBit uint8 = 1 // 需求与班段许可的普通件位
	urgentBit uint8 = 2 // 急件位
	fullBp          = 10000
)

// demand 是一档未放大的需求（标准工时微秒）：总量与普通件、急件两份。
type demand struct{ total, normal, urgent uint64 }

func (d *demand) add(us uint64, urgent bool) {
	d.total += us
	if urgent {
		d.urgent += us
	} else {
		d.normal += us
	}
}

func scaled(us uint64) num.U128 { return num.Mul64(us, fullBp) }

// typeDemand 是一个工种的需求。
type typeDemand struct {
	workType uint32
	demand
}

// comboMask 是一次配对查询与它承担的需求优先级位。
type comboMask struct {
	combo model.Combo
	mask  uint8
}

// edgeMask 是需求桶收集的一条人机边与需求优先级位（同一条边可重复出现，准备时按位或合并）。
type edgeMask struct {
	edge model.Edge
	mask uint8
}

// machineMask 是一名人员名下的一台设备与需求优先级位。
type machineMask struct {
	machine model.ResourceID
	mask    uint8
}

// operatorEdges 是需求桶里的一名人员：所在日历桶的游标下标、同时看机容量与名下各设备。
type operatorEdges struct {
	cal      int
	cap      uint8
	machines []machineMask
}

// supplyBucket 是一档需求（全局或单工种的总量、普通件、急件）与它的逐日供给累计；active 为假的档不累计（只在普通件与急件需求
// 同时存在时才单独累计这两档）。cals 是本档人员用到的日历桶游标下标（去重升序），本档只按这些游标的班段端点切分基本小段。
type supplyBucket struct {
	edges     []edgeMask
	operators []operatorEdges
	cals      []int
	need      num.U128
	cum       num.U128
	active    bool
}

func (b *supplyBucket) pressure() pressure { return pressure{demand: b.need, supply: b.cum} }

// coverage 是一个日历桶在一个基本小段上的在岗情况。
type coverage struct {
	ok   bool
	eff  uint64
	bits uint8
}

// supply 逐自然日累计各档名义供给：每个用到的日历桶一个日游标；各档按本档游标当日的班段端点切出基本
// 小段，小段供给 = 长度 × min(Σ设备最大效率, 人员效率和)，人员段完整覆盖小段且与边的需求位有交集才计入。
type supply struct {
	env     model.PreflightEnv
	buckets []supplyBucket
	fromDay int32
	cursors []calendar.DayCursor
	calOf   map[int]int
	segs    [][]calendar.Piece
	at      []int
	cover   []coverage
	points  []int64
	best    []uint64
	seen    []bool
	touched []model.ResourceID
}

// cal 是人员 operator 所在日历桶的游标下标，首次用到时建游标。
func (s *supply) cal(operator model.ResourceID) int {
	b := s.env.OperatorBucket(operator)
	if k, ok := s.calOf[b]; ok {
		return k
	}
	s.calOf[b] = len(s.cursors)
	s.cursors = append(s.cursors, s.env.Days(operator, s.fromDay))
	return len(s.cursors) - 1
}

// prepare 把档 b 收集的边按人员、设备排序合并，每名人员带上所在日历桶的游标，并记下本档用到的游标。
func (s *supply) prepare(b *supplyBucket) {
	slices.SortFunc(b.edges, func(x, y edgeMask) int {
		return cmp.Or(cmp.Compare(x.edge.Operator, y.edge.Operator), cmp.Compare(x.edge.Machine, y.edge.Machine))
	})
	for i := 0; i < len(b.edges); {
		operator := b.edges[i].edge.Operator
		var machines []machineMask
		for ; i < len(b.edges) && b.edges[i].edge.Operator == operator; i++ {
			e := b.edges[i]
			if n := len(machines); n > 0 && machines[n-1].machine == e.edge.Machine {
				machines[n-1].mask |= e.mask
			} else {
				machines = append(machines, machineMask{machine: e.edge.Machine, mask: e.mask})
			}
		}
		cal := s.cal(operator)
		b.operators = append(b.operators, operatorEdges{cal: cal, cap: s.env.Capacity(operator), machines: machines})
		b.cals = append(b.cals, cal)
	}
	slices.Sort(b.cals)
	b.cals = slices.Compact(b.cals)
}

// accumulate 把各游标的下一自然日计入各在用档：每个游标当日各取一次班段，各档只按自己的游标切分并累计。档内端点包含本档游标的
// 全部班段端点，所以每个游标在本档的基本小段上覆盖与否恒定，与按全部游标细分后逐段累计的结果相同。
func (s *supply) accumulate() {
	for k := range s.cursors {
		s.segs[k] = s.cursors[k].Next()
	}
	for b := range s.buckets {
		if bk := &s.buckets[b]; bk.active {
			s.accumulateBucket(bk)
		}
	}
}

// accumulateBucket 按档 b 的游标当日班段端点切出基本小段，逐段累计供给。
func (s *supply) accumulateBucket(b *supplyBucket) {
	s.points = s.points[:0]
	for _, k := range b.cals {
		s.at[k] = 0
		for _, p := range s.segs[k] {
			s.points = append(s.points, p.StartUs, p.EndUs)
		}
	}
	slices.Sort(s.points)
	s.points = slices.Compact(s.points)
	for i := 1; i < len(s.points); i++ {
		t0, t1 := s.points[i-1], s.points[i]
		for _, k := range b.cals {
			segs := s.segs[k]
			for s.at[k] < len(segs) && segs[s.at[k]].EndUs <= t0 {
				s.at[k]++
			}
			s.cover[k] = coverage{}
			if j := s.at[k]; j < len(segs) && segs[j].StartUs <= t0 && segs[j].EndUs >= t1 {
				p := segs[j]
				s.cover[k] = coverage{ok: true, eff: uint64(p.EffBp), bits: allowBits(p)}
			}
		}
		b.cum = b.cum.Add(num.Mul64(uint64(t1-t0), s.rate(b)))
	}
}

func allowBits(p calendar.Piece) uint8 {
	var bits uint8
	if p.AllowNormal {
		bits |= normalBit
	}
	if p.AllowUrgent {
		bits |= urgentBit
	}
	return bits
}

// rate 是档 b 在当前小段上的供给速率（效率万分比）。
func (s *supply) rate(b *supplyBucket) uint64 {
	var operators, machines uint64
	s.touched = s.touched[:0]
	for _, op := range b.operators {
		cv := s.cover[op.cal]
		if !cv.ok {
			continue
		}
		matched := 0
		for _, e := range op.machines {
			if cv.bits&e.mask == 0 {
				continue
			}
			matched++
			if !s.seen[e.machine] {
				s.seen[e.machine], s.best[e.machine] = true, 0
				s.touched = append(s.touched, e.machine)
			}
			s.best[e.machine] = max(s.best[e.machine], cv.eff)
		}
		if matched > 0 {
			operators += uint64(min(int(op.cap), matched)) * cv.eff
		}
	}
	for _, m := range s.touched {
		machines += s.best[m]
		s.seen[m] = false
	}
	return min(machines, operators)
}

// need 登记从下标 first 起的三档需求：总量一直累计；普通件与急件同时有需求时才单独累计这两档。
func (s *supply) need(first int, d demand) {
	split := d.normal > 0 && d.urgent > 0
	for i, us := range [3]uint64{d.total, d.normal, d.urgent} {
		s.buckets[first+i].need, s.buckets[first+i].active = scaled(us), i == 0 || split
	}
}

// met 报告各在用档的累计供给都不少于需求。
func (s *supply) met() bool {
	return !slices.ContainsFunc(s.buckets, func(b supplyBucket) bool { return b.active && b.cum.Less(b.need) })
}

// capacity 是有界名义产能概览：固定完工与固定后道取第 4 步的结论（有固定完工的是固定行），没有固定放行。需求只计健康可扩窗链
// 的自制占槽工时；有需求时供给按日历逐日累计到排产止日，缺产能时再逐日延伸找推荐止日；没有需求时供给记 0、产能不缺、没有瓶颈，
// 只看串行与齐套。
func (f *frame) capacity(env *model.PreflightEnv, states []rowState, fixed fixedEnds, resp *wire.PreflightResponse) {
	res := f.runChain(env, chainInput{states: states, fixedFinish: fixed.finish, fixedSucc: fixed.successor}, false)
	startDay, endDay := calendar.DayOf(f.startUs), calendar.DayOf(f.endExclUs)-1
	maxDay := startDay + probeDays - 1
	var latest day
	var global demand
	var types []typeDemand
	var combos []comboMask
	typeOf, comboOf := map[uint32]int{}, map[model.Combo]int{}
	for row, c := range f.chain {
		if !res.healthy[row] {
			continue
		}
		if c.HasReadyDay && c.ReadyDay > startDay {
			latest = latest.later(c.ReadyDay)
		}
		if c.HasMaterialDay && c.MaterialDay > startDay {
			latest = latest.later(c.MaterialDay)
		}
		if c.External || c.SlotWorkUs == 0 {
			continue
		}
		us, combo := uint64(c.SlotWorkUs), res.combo[row]
		global.add(us, c.Urgent)
		t, ok := typeOf[combo.WorkType]
		if !ok {
			t = len(types)
			typeOf[combo.WorkType] = t
			types = append(types, typeDemand{workType: combo.WorkType})
		}
		types[t].add(us, c.Urgent)
		k, ok := comboOf[combo]
		if !ok {
			k = len(combos)
			comboOf[combo] = k
			combos = append(combos, comboMask{combo: combo})
		}
		if c.Urgent {
			combos[k].mask |= urgentBit
		} else {
			combos[k].mask |= normalBit
		}
	}
	var s supply
	var nominal num.U128
	capShort := false
	if global.total != 0 {
		s = newSupply(env, startDay, global, types, combos, typeOf)
		for d := startDay; d <= endDay; d++ {
			s.accumulate()
		}
		nominal, capShort = s.buckets[0].cum, !s.met()
		s.bottleneck(types, resp)
	}
	serialShort := res.serialMinEnd.set && res.serialMinEnd.d > endDay
	readyShort := latest.set && latest.d > endDay
	short := capShort || serialShort || readyShort
	minEnd := endDay
	for _, x := range [2]day{res.serialMinEnd, latest} {
		if x.set {
			minEnd = max(minEnd, x.d)
		}
	}
	switch {
	case !short || minEnd > maxDay:
	case !capShort:
		resp.CapHasRecommended, resp.CapRecommendedDay = true, minEnd
	default:
		for cur := endDay + 1; cur <= maxDay; cur++ {
			if s.accumulate(); s.met() {
				resp.CapHasRecommended, resp.CapRecommendedDay = true, max(cur, minEnd)
				break
			}
		}
	}
	resp.CapSufficient = !short && !res.unprovable && !res.conflict
	resp.CapDemandUs = global.total
	resp.CapSupplyHi, resp.CapSupplyLo = nominal.Hi, nominal.Lo
	resp.CapMaxExtUs = res.maxExtUs
	resp.CapHasLatestReady, resp.CapLatestReadyDay = latest.set, latest.d
	resp.CapHasSerialMinEnd, resp.CapSerialMinEndDay = res.serialMinEnd.set, res.serialMinEnd.d
	resp.CapFixedConflict, resp.CapUnprovable = res.conflict, res.unprovable
	resp.CapCapacityShort, resp.CapSerialShort, resp.CapReadyShort = capShort, serialShort, readyShort
	resp.CapExtShort = res.extMinEnd.set && res.extMinEnd.d > endDay
}

// newSupply 登记各档需求，把各配对查询的边按需求位分进在用档，再准备好各在用档的人员与游标。
func newSupply(
	env *model.PreflightEnv, fromDay int32, global demand, types []typeDemand, combos []comboMask, typeOf map[uint32]int,
) supply {
	s := supply{
		env: *env, buckets: make([]supplyBucket, 3+3*len(types)), fromDay: fromDay, calOf: map[int]int{},
		best: make([]uint64, env.ResourceCount()), seen: make([]bool, env.ResourceCount()),
	}
	s.need(0, global)
	for t, d := range types {
		s.need(3+3*t, d.demand)
	}
	for _, cm := range combos {
		for _, e := range env.Pool(cm.combo).Edges {
			for _, b := range [2]int{0, 3 + 3*typeOf[cm.combo.WorkType]} {
				s.buckets[b].edges = append(s.buckets[b].edges, edgeMask{edge: e, mask: cm.mask})
				if normal := &s.buckets[b+1]; normal.active && cm.mask&normalBit != 0 {
					normal.edges = append(normal.edges, edgeMask{edge: e, mask: normalBit})
				}
				if urgent := &s.buckets[b+2]; urgent.active && cm.mask&urgentBit != 0 {
					urgent.edges = append(urgent.edges, edgeMask{edge: e, mask: urgentBit})
				}
			}
		}
	}
	for b := range s.buckets {
		if s.buckets[b].active {
			s.prepare(&s.buckets[b])
		}
	}
	s.segs, s.at, s.cover = make([][]calendar.Piece, len(s.cursors)), make([]int, len(s.cursors)), make([]coverage, len(s.cursors))
	return s
}

// bottleneck 在各工种（按首次出现的行序）里取压力严格最大者：一个工种的压力是它在用各档的最大压力。
func (s *supply) bottleneck(types []typeDemand, resp *wire.PreflightResponse) {
	var worst pressure
	for t, d := range types {
		b := 3 + 3*t
		p := s.buckets[b].pressure()
		for _, x := range [2]int{b + 1, b + 2} {
			if q := s.buckets[x].pressure(); s.buckets[x].active && q.greater(p) {
				p = q
			}
		}
		if t == 0 || p.greater(worst) {
			worst = p
			resp.CapHasBottleneck, resp.CapBottleneckWorkType = true, d.workType
		}
	}
}
