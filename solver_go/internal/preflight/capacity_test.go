package preflight

import (
	"reflect"
	"testing"

	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// capacityWorld 是要算产能概览的 Evaluate 帧：排产窗口只有周一。
func capacityWorld(machines, operators int) *world {
	w := newWorld(wire.PreflightModeEvaluate, machines, operators)
	w.req.EvaluateCapacity, w.req.WindowEndExclUs = true, midnight(monday+1)
	return w
}

// overview 是产能概览的标量部分。
func overview(resp wire.PreflightResponse) wire.PreflightResponse {
	resp.RowStates, resp.AdmitIssues, resp.SeedIssues, resp.TailDowntimes, resp.ScanConflicts = nil, nil, nil, nil, nil
	resp.MandatorySkips, resp.OrderViolations, resp.WindowBlocks, resp.PausedWarnings, resp.HardReasons = nil, nil, nil, nil, nil
	return resp
}

func supplyOf(hours int64) (hi, lo uint64) {
	s := num.Mul64(uint64(hours*hourUs), fullBp)
	return s.Hi, s.Lo
}

func expectOverview(t *testing.T, w *world, want wire.PreflightResponse) {
	t.Helper()
	if got := overview(run(t, w)); !reflect.DeepEqual(got, want) {
		t.Fatalf("产能概览\n%+v\n期望\n%+v", got, want)
	}
}

func TestCapacitySufficient(t *testing.T) {
	w := capacityWorld(1, 1)
	w.internal(w.op(), 4*hourUs, -1, -1)
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(4 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo,
		CapHasBottleneck: true, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	})
}

// TestCapacityShortRecommendsEndDay：并行三道各 6h 都能在周一完工，但一人一机每天只有 8h：逐日延伸到周三才够；两人两机每天 16h，
// 周二就够（供给取设备最大效率和与人员效率和之小者）。
func TestCapacityShortRecommendsEndDay(t *testing.T) {
	for _, c := range []struct {
		pairs  int
		supply int64
		day    int32
	}{{1, 8, monday + 2}, {2, 16, monday + 1}} {
		w := capacityWorld(c.pairs, c.pairs)
		for range 3 {
			w.internal(w.op(), 6*hourUs, -1, -1)
		}
		hi, lo := supplyOf(c.supply)
		expectOverview(t, w, wire.PreflightResponse{
			CapDemandUs: uint64(18 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
			CapHasRecommended: true, CapRecommendedDay: c.day, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
			CapCapacityShort: true,
		})
	}
	// 两台设备一名人员：人员效率和封顶，仍是每天 8h。
	w := capacityWorld(2, 1)
	for range 3 {
		w.internal(w.op(), 6*hourUs, -1, -1)
	}
	if got := run(t, w); got.CapRecommendedDay != monday+2 || got.CapSupplyLo != uint64(8*hourUs*fullBp) {
		t.Fatalf("人员效率和应封顶供给：%+v", overview(got))
	}
}

// TestCapacitySerialAndExternalChain：串行链经外协跨到周二：产能够但串行与外协都超窗，推荐止日取串行最早完工日；最长外协链计入。
func TestCapacitySerialAndExternalChain(t *testing.T) {
	w := capacityWorld(1, 1)
	a := w.op()
	b := w.op(a)
	c := w.op(b)
	w.internal(a, 4*hourUs, -1, -1)
	w.external(b, 24*hourUs)
	w.internal(c, hourUs, -1, -1)
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(5 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapMaxExtUs: 24 * hourUs, CapHasBottleneck: true,
		CapHasRecommended: true, CapRecommendedDay: monday + 1, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday + 1,
		CapExtShort: true, CapSerialShort: true,
	})
}

// TestCapacityFinishDayBoundary：完工日取最后在制的那一刻所在日：外协与有工时的自制恰在零点完工算前一日、不超窗，多 1µs 才落到
// 次日；零工时的自制在零点完成就落在当日。
func TestCapacityFinishDayBoundary(t *testing.T) {
	w := capacityWorld(1, 1)
	w.external(w.op(), 24*hourUs)
	expectOverview(t, w, wire.PreflightResponse{CapSufficient: true, CapMaxExtUs: 24 * hourUs, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday})
	w.req.PfChain[0].ExtCycleUs++
	expectOverview(t, w, wire.PreflightResponse{
		CapMaxExtUs: 24*hourUs + 1, CapHasRecommended: true, CapRecommendedDay: monday + 1, CapHasSerialMinEnd: true,
		CapSerialMinEndDay: monday + 1, CapExtShort: true, CapSerialShort: true,
	})
	// 全天班：周一 22:00 开工、23:00 暂停的工序，余下 1h 自 23:00 放行，在周二零点完工，算周一。
	w = capacityWorld(1, 1)
	w.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 0, HighMin: 24 * 60}}
	row := w.op()
	w.internal(row, hourUs, -1, -1)
	w.pause(row, at(monday, 22))
	w.req.PfChain[row].ReleaseUs = at(monday, 23)
	hi, lo := supplyOf(24)
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	})
	// 余下零工时：周二零点放行即在周二零点完成，串行超窗、推荐止日周二。
	w.req.PfChain[row].SlotWorkUs, w.req.PfChain[row].ReleaseUs = 0, midnight(monday+1)
	got := run(t, w)
	if !got.CapHasSerialMinEnd || got.CapSerialMinEndDay != monday+1 || !got.CapSerialShort || got.CapRecommendedDay != monday+1 {
		t.Fatalf("零工时自制的完工日：%+v", overview(got))
	}
}

// TestCapacityReadyDays：健康行（含可扩窗排进的越窗跳过行）晚于排产起日的齐套日与物料到齐日取最晚；起日当天及不健康行的不算。
// a 齐套越窗、c 到料越窗；c 预设的人员 1 绑定失效班次，视界内没有班段。
func TestCapacityReadyDays(t *testing.T) {
	w := capacityWorld(1, 2)
	w.req.CalOperators[1].Shift = wire.CalShiftInvalid
	a, b, c := w.op(), w.op(), w.op()
	w.internal(a, hourUs, -1, -1)
	w.readyAfterWindow(a, monday+2)
	w.internal(b, hourUs, -1, -1)
	w.req.PfChain[b].HasMaterialDay, w.req.PfChain[b].MaterialDay = true, monday
	w.internal(c, hourUs, 0, 1)
	w.materialAfterWindow(c, monday+5)
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(2 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasLatestReady: true, CapLatestReadyDay: monday + 2,
		CapHasBottleneck: true, CapHasRecommended: true, CapRecommendedDay: monday + 2, CapHasSerialMinEnd: true,
		CapSerialMinEndDay: monday + 2, CapUnprovable: true, CapReadyShort: true, CapSerialShort: true,
	})
}

// TestFixedSuccessorConflictIsolatesChain：前道按班表赶不上保留后道首开的链只记固定后道冲突、不计需求；另一条健康链的推荐止日
// 与没有这条链时相同。
func TestFixedSuccessorConflictIsolatesChain(t *testing.T) {
	healthy := func(w *world) {
		w.internal(w.op(), 20*hourUs, -1, -1)
	}
	alone := capacityWorld(1, 1)
	healthy(alone)
	want := overview(run(t, alone))
	if !want.CapHasRecommended || want.CapRecommendedDay != monday+2 || want.CapFixedConflict {
		t.Fatalf("健康链单独时的概览 %+v", want)
	}
	w := capacityWorld(1, 1)
	pending := w.op()
	held := w.op(pending)
	w.op(held)
	w.internal(pending, 2*hourUs, -1, -1)
	w.seed(held, wire.PfSeedBatchPinned, at(monday, 9), at(monday, 10), hourUs, 0, 0)
	healthy(w)
	want.CapFixedConflict = true
	expectOverview(t, w, want)
}

// TestUnprovableChain：视界内没有班段的自制行（预设人员 1 绑定失效班次）与它的后道都不健康、不计需求；没有需求时人员 0 照常上班
// 也不累计供给。
func TestUnprovableChain(t *testing.T) {
	w := capacityWorld(1, 2)
	w.req.CalOperators[1].Shift = wire.CalShiftInvalid
	a := w.op()
	b := w.op(a)
	w.internal(a, hourUs, 0, 1)
	w.internal(b, hourUs, -1, -1)
	expectOverview(t, w, wire.PreflightResponse{CapUnprovable: true})
}

// TestMergedGroupAdvancesAsOneNode：可移动的合并外协组收缩成一个节点：按整组周期推进，下界取组外前道最早完工，组的后道从组完工起。
func TestMergedGroupAdvancesAsOneNode(t *testing.T) {
	w := capacityWorld(1, 1)
	a := w.op()
	g1 := w.op(a)
	g2 := w.op()
	d := w.op(g2)
	w.internal(a, 4*hourUs, -1, -1)
	w.external(g1, 24*hourUs)
	w.external(g2, 24*hourUs)
	w.group(g1, 5)
	w.group(g2, 5)
	w.internal(d, 6*hourUs, -1, -1)
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(10 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapMaxExtUs: 24 * hourUs, CapHasBottleneck: true,
		CapHasRecommended: true, CapRecommendedDay: monday + 2, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday + 2,
		CapCapacityShort: true, CapExtShort: true, CapSerialShort: true,
	})
}

// typeWorld：机台 t 只做工种 t、人员 t 只授权机台 t，每个工种每天各有 8h 供给。
func typeWorld(types int) *world {
	w := capacityWorld(types, types)
	w.req.QualMachineTypes, w.req.QualAuthorizations = nil, nil
	for i := range uint32(types) {
		w.req.QualMachineTypes = append(w.req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: i, WorkTypeIdx: i})
		w.req.QualAuthorizations = append(w.req.QualAuthorizations, wire.RcAuthorizationInputRow{OperatorIdx: i, MachineIdx: i})
	}
	return w
}

// work 追加一道工种 workType、占槽 us 的自制工序。
func (w *world) work(workType uint32, us int64, urgent bool) int {
	row := w.op()
	w.internal(row, us, -1, -1)
	w.req.PfChain[row].WorkTypeIdx, w.req.PfChain[row].Urgent = workType, urgent
	return row
}

// TestBottleneckExactPressure：瓶颈按工种首次出现的行序取压力严格最大者；某档供给为 0 是 +∞；普通件与急件同时有需求时急件档单独
// 计压力；两个 +∞ 并列时先出现者胜。
func TestBottleneckExactPressure(t *testing.T) {
	w := typeWorld(2)
	w.work(0, 2*hourUs, false)
	w.work(1, 6*hourUs, false)
	if got := run(t, w); got.CapBottleneckWorkType != 1 {
		t.Fatalf("工种 1 压力 6/8 大于工种 0 的 2/8：%+v", overview(got))
	}
	// 工种 0 再加 2h 急件：总量 4/8 仍小，但急件只能在周二上班（周一全局不许急件），急件档供给为 0 即 +∞。
	w.work(0, 2*hourUs, true)
	w.req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, AllowNormal: true, EffBp: 10000}}
	got := run(t, w)
	if !got.CapHasBottleneck || got.CapBottleneckWorkType != 0 || !got.CapCapacityShort || got.CapRecommendedDay != monday+1 {
		t.Fatalf("急件档供给为 0 应成瓶颈并缺产能：%+v", overview(got))
	}
	// 两个工种在窗口内都没有供给：并列 +∞ 先出现的工种 0 胜。
	w = typeWorld(2)
	w.rest(0, monday, monday)
	w.rest(1, monday, monday)
	w.work(0, hourUs, false)
	w.work(1, 6*hourUs, false)
	if got := run(t, w); !got.CapHasBottleneck || got.CapBottleneckWorkType != 0 || got.CapSupplyLo != 0 {
		t.Fatalf("并列 +∞ 先出现者胜：%+v", overview(got))
	}
}

// TestCapacityPerTypeBuckets：每个工种用自己的三档需求与供给。总量够而某工种不够也是缺产能；只有急件的工种不单独分档；工种多于
// 两个时各自定位；急件档的压力只与本工种比。
func TestCapacityPerTypeBuckets(t *testing.T) {
	// 工种 1 两道 6h 并行：全局 14h/16h 够，工种 1 的 12h/8h 不够，到周二才补齐。
	w := typeWorld(2)
	w.work(0, 2*hourUs, false)
	w.work(1, 6*hourUs, false)
	w.work(1, 6*hourUs, false)
	if got := run(t, w); got.CapSufficient || !got.CapCapacityShort || got.CapRecommendedDay != monday+1 || got.CapBottleneckWorkType != 1 {
		t.Fatalf("单工种缺产能：%+v", overview(got))
	}
	// 三个工种：工种 0 普通件 6/8 最紧；工种 1 只有急件 1/8，不单独分出普通件档。
	w = typeWorld(3)
	w.work(0, 6*hourUs, false)
	w.work(1, hourUs, true)
	w.work(2, hourUs, false)
	if got := run(t, w); !got.CapSufficient || got.CapBottleneckWorkType != 0 {
		t.Fatalf("三个工种的瓶颈：%+v", overview(got))
	}
	// 周一、周二两天，周一全局不许急件：工种 1 急件 2h 只有周二 8h，压力 2/8 是全场最紧；全局急件档同样是 2/8，但不归工种 0。
	w = typeWorld(2)
	w.req.WindowEndExclUs = midnight(monday + 2)
	w.req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: monday, AllowNormal: true, EffBp: 10000}}
	w.work(0, hourUs, false)
	w.work(1, hourUs, false)
	w.work(1, 2*hourUs, true)
	if got := run(t, w); !got.CapSufficient || got.CapBottleneckWorkType != 1 {
		t.Fatalf("急件档只与本工种比：%+v", overview(got))
	}
}

// TestCapacitySharedEdgeCountedOnce：两次配对查询共用同一条人机边（不预设设备的普通件与预设设备 0 的急件）时，这条边在需求桶里
// 合并位、只计一次供给。
func TestCapacitySharedEdgeCountedOnce(t *testing.T) {
	w := capacityWorld(1, 1)
	w.internal(w.op(), hourUs, -1, -1)
	urgent := w.op()
	w.internal(urgent, hourUs, 0, -1)
	w.req.PfChain[urgent].Urgent = true
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(2 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	})
}

// withPeriodSets 追加时段集 1 = 06:00–10:00、时段集 2 = 22:00–次日 06:00。
func withPeriodSets(w *world) {
	w.req.CalPeriodSets = append(w.req.CalPeriodSets, wire.CalPeriodSetRow{Count: 1}, wire.CalPeriodSetRow{Count: 1})
	w.req.CalPeriods = append(w.req.CalPeriods, wire.CalPeriodRow{LowMin: 6 * 60, HighMin: 10 * 60}, wire.CalPeriodRow{LowMin: 22 * 60, HighMin: 30 * 60})
}

// TestCapacitySupplyAcrossCalendars：基本小段按全部日历桶的班段端点切分。人员 1 周一只上 06:00–10:00：06–08 只有他、08–10 两人、
// 10–16 只有人员 0，供给 2+4+6=12h。周一 22:00 起的夜班跨入周二 00–06，周二又排只许普通件的 06–10：首尾相接的两段各自覆盖
// 自己的小段，普通件供给 2+6+4=12h。
func TestCapacitySupplyAcrossCalendars(t *testing.T) {
	w := capacityWorld(2, 2)
	withPeriodSets(w)
	w.req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: monday, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 1}}
	w.internal(w.op(), hourUs, -1, -1)
	hi, lo := supplyOf(12)
	want := wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	}
	expectOverview(t, w, want)
	w = capacityWorld(1, 1)
	withPeriodSets(w)
	w.req.CalGlobalDays = []wire.CalGlobalDayRow{
		{Day: monday, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 2},
		{Day: monday + 1, AllowNormal: true, EffBp: 10000, PeriodSet: 1},
	}
	w.req.WindowEndExclUs = midnight(monday + 2)
	w.internal(w.op(), hourUs, -1, -1)
	expectOverview(t, w, want)
}

// TestCapacityPerTypeCalendars：各档只按本档人员的日历切分供给。工种 0 由人员 0（08:00–16:00）做，工种 1 由人员 1 做，人员 1 周一
// 只上 06:00–10:00、周二起照常：全局周一 2+4+6=12h，工种 0 8h，工种 1 4h；工种 1 并行的 3h 与 2h 各自周一能完工，合计 5h 周一
// 不够，周二补齐，是瓶颈。
func TestCapacityPerTypeCalendars(t *testing.T) {
	w := typeWorld(2)
	withPeriodSets(w)
	w.req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: monday, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 1}}
	w.work(0, 2*hourUs, false)
	w.work(1, 3*hourUs, false)
	w.work(1, 2*hourUs, false)
	hi, lo := supplyOf(12)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(7 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true, CapBottleneckWorkType: 1,
		CapHasRecommended: true, CapRecommendedDay: monday + 1, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
		CapCapacityShort: true,
	})
	// 工种 1 只要 4h 时周一恰好够：每档的供给与按全部人员日历细分时相同。
	w.req.PfChain[2].SlotWorkUs = hourUs
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(6 * hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapBottleneckWorkType: 1, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	})
}

// TestCapacityReadyDayBoundaries：齐套日与物料到齐日落在排产起日当天不算；最晚齐套日恰是排产止日不算超窗。
func TestCapacityReadyDayBoundaries(t *testing.T) {
	w := capacityWorld(1, 1)
	row := w.op()
	w.internal(row, hourUs, -1, -1)
	c := &w.req.PfChain[row]
	c.HasReadyDay, c.ReadyDay, c.HasMaterialDay, c.MaterialDay = true, monday, true, monday
	hi, lo := supplyOf(8)
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapHasSerialMinEnd: true, CapSerialMinEndDay: monday,
	})
	w.req.WindowEndExclUs = midnight(monday + 2)
	c.ReadyDay, c.ReleaseUs = monday+1, midnight(monday+1)
	hi, lo = supplyOf(16)
	expectOverview(t, w, wire.PreflightResponse{
		CapSufficient: true, CapDemandUs: uint64(hourUs), CapSupplyHi: hi, CapSupplyLo: lo, CapHasLatestReady: true,
		CapLatestReadyDay: monday + 1, CapHasBottleneck: true, CapHasSerialMinEnd: true, CapSerialMinEndDay: monday + 1,
	})
}

// TestCapacityProbeHorizon：统一日期预算末日是起日后第 3659 日（周六，这里设为上班日）。正好推到末日的自制行健康、推荐止日就是
// 末日；再多 1µs 推不完，不健康、不计需求；另加一道 1µs 的工序让需求多出 1µs 时，下一个上班日在预算外、不推荐。
func TestCapacityProbeHorizon(t *testing.T) {
	maxDay := monday + probeDays - 1
	build := func() *world {
		w := capacityWorld(1, 1)
		w.req.CalLastDay = maxDay + 40
		w.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 0, HighMin: 24 * 60}}
		w.req.CalGlobalDays = []wire.CalGlobalDayRow{{Day: maxDay, AllowNormal: true, AllowUrgent: true, EffBp: 10000}}
		return w
	}
	// 起日到末日共 2616 个上班日：2615 个工作日加上末日。
	full := 2616 * 24 * hourUs
	w := build()
	w.internal(w.op(), full, -1, -1)
	hi, lo := supplyOf(24)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(full), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true, CapHasRecommended: true,
		CapRecommendedDay: maxDay, CapHasSerialMinEnd: true, CapSerialMinEndDay: maxDay, CapCapacityShort: true, CapSerialShort: true,
	})
	w.internal(w.op(), 1, -1, -1)
	if got := run(t, w); got.CapHasRecommended || !got.CapCapacityShort {
		t.Fatalf("预算内补不齐时不推荐：%+v", overview(got))
	}
	w = build()
	w.internal(w.op(), full+1, -1, -1)
	expectOverview(t, w, wire.PreflightResponse{CapUnprovable: true})
}

// TestCapacityDemandBeyondInt64：十道各 1e14µs 的自制工序（日历全天班、五人五机）：放大后的需求 1e19 超过 MaxInt64，按 num.U128
// 精确累计与比较；串行最早完工与产能推荐止日分别落在第 1158、2315 个工作日。
func TestCapacityDemandBeyondInt64(t *testing.T) {
	w := capacityWorld(5, 5)
	w.req.CalLastDay = monday + probeDays + 40
	w.req.CalPeriods = []wire.CalPeriodRow{{LowMin: 0, HighMin: 24 * 60}}
	const work = int64(100_000_000_000_000)
	for range 10 {
		w.internal(w.op(), work, -1, -1)
	}
	weekday := func(n int32) int32 { return monday + (n-1)/5*7 + (n-1)%5 }
	hi, lo := supplyOf(5 * 24)
	expectOverview(t, w, wire.PreflightResponse{
		CapDemandUs: uint64(10 * work), CapSupplyHi: hi, CapSupplyLo: lo, CapHasBottleneck: true,
		CapHasRecommended: true, CapRecommendedDay: weekday(2315), CapHasSerialMinEnd: true, CapSerialMinEndDay: weekday(1158),
		CapCapacityShort: true, CapSerialShort: true,
	})
	// 推荐止日超出统一日期预算时不给。
	w.internal(w.op(), work, -1, -1)
	w.internal(w.op(), work, -1, -1)
	w.internal(w.op(), work, -1, -1)
	if got := run(t, w); got.CapHasRecommended || !got.CapCapacityShort {
		t.Fatalf("预算内补不齐时不推荐：%+v", overview(got))
	}
}

// TestCapacityMultiMachineOperators：同班次不同人员配置不同 MaxMachines 时供给按各自容量计，单名人员按 min(cap, matched)*eff 限幅，
// 且遍历完该人全部匹配设备以不漏更新 best[m]。
func TestCapacityMultiMachineOperators(t *testing.T) {
	// 1. 3 台设备 + 同班 2 名人员（op0 K=3 仅授权 1 台机台 0，op1 K=1 授权全部 3 台）：
	//    机台侧触及 3 台（24h），人员侧 op0 按 min(3, 1)=1 限幅、op1 按 min(1, 3)=1 限幅，合 16h（若漏限幅按 K 计会错成 24h）。
	w := capacityWorld(3, 2)
	w.req.CalOperators[0].MaxMachines = 3
	w.req.CalOperators[1].MaxMachines = 1
	w.req.QualAuthorizations = []wire.RcAuthorizationInputRow{
		{OperatorIdx: 0, MachineIdx: 0},
		{OperatorIdx: 1, MachineIdx: 0},
		{OperatorIdx: 1, MachineIdx: 1},
		{OperatorIdx: 1, MachineIdx: 2},
	}
	w.internal(w.op(), 8*hourUs, -1, -1)
	hi, lo := supplyOf(16)
	if got := run(t, w); got.CapSupplyHi != hi || got.CapSupplyLo != lo {
		t.Fatalf("K=3 仅授权 1 台机 + K=1 授权 3 台机供给应为 16h：got=(%d,%d) want=(%d,%d)", got.CapSupplyHi, got.CapSupplyLo, hi, lo)
	}

	// 2. 3 台设备 + 同班 2 名人员（op0 K=2 授权 3 台，op1 K=1 仅授权与 op0 共享的机台 0）：
	//    op0 遍历 3 台机全更新 best[0..2]（若匹配满 K=2 提前 break 则漏记机台 2，退化为 16h），人员侧供给 2*8h + 1*8h = 24h，机台侧 3*8h = 24h -> 24h。
	w = capacityWorld(3, 2)
	w.req.CalOperators[0].MaxMachines = 2
	w.req.CalOperators[1].MaxMachines = 1
	w.req.QualAuthorizations = []wire.RcAuthorizationInputRow{
		{OperatorIdx: 0, MachineIdx: 0},
		{OperatorIdx: 0, MachineIdx: 1},
		{OperatorIdx: 0, MachineIdx: 2},
		{OperatorIdx: 1, MachineIdx: 0},
	}
	w.internal(w.op(), 8*hourUs, -1, -1)
	hi, lo = supplyOf(24)
	if got := run(t, w); got.CapSupplyHi != hi || got.CapSupplyLo != lo {
		t.Fatalf("同班不同 K 供给应为 24h：got=(%d,%d) want=(%d,%d)", got.CapSupplyHi, got.CapSupplyLo, hi, lo)
	}
}
