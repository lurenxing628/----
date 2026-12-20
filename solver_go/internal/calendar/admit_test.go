package calendar

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// 准入表：每条规则各给“恰在界上接受 / 越界一步拒绝”。基准上下文本身踩满各条界：首末日的全局行、1bp 与 20000bp、
// 首尾相接的时段、零点起的 24h 时段、8 段时段集、空时段集、第二个人员的个人行早于第一个人员的、绑定最后一个班次档、
// 最后一台机上 1µs 的停机。

func admissionBase() Tables {
	f := newFixture(dec13, dec16)
	touching := f.set(period(20, 0, 0, 0), later(period(0, 0, 4, 0)))
	allDay := f.set(period(0, 0, 0, 0))
	eight := f.set(period(0, 0, 1, 0), period(1, 0, 2, 0), period(2, 0, 3, 0), period(3, 0, 4, 0),
		period(4, 0, 5, 0), period(5, 0, 6, 0), period(6, 0, 7, 0), period(7, 0, 8, 0))
	empty := f.set()
	f.global(dec13, workday(touching).withEff(minEffBp))
	f.global(dec16, workday(allDay).withEff(maxEffBp))
	first := f.profile(dec14, eight)
	last := f.profile(dec10, touching, empty)
	f.operator(wire.CalResourceActive, wire.CalShiftNone, 0)
	op1 := f.operator(wire.CalResourceInactive, wire.CalShiftProfile, last)
	f.operator(wire.CalResourceMissing, wire.CalShiftInvalid, 0)
	f.operator(wire.CalResourceActive, wire.CalShiftProfile, first)
	f.personal(0, dec16, workday(empty))
	f.personal(op1.Idx, dec13, workday(eight))
	f.personal(op1.Idx, dec15, workday(allDay))
	f.machine(wire.CalResourceActive)
	m := f.machine(wire.CalResourceInactive)
	f.downtime(m, at(dec14, 9, 0), at(dec14, 9, 0)+1)
	return f.tables()
}

type admissionCase struct {
	name string
	edit func(t *Tables)
	want string
}

func admissionCases() []admissionCase {
	return []admissionCase{
		{"基准上下文", func(t *Tables) {}, "ok"},
		{"单日视界", func(t *Tables) { *t = newFixture(dec14, dec14).tables() }, "ok"},
		{"视界倒置", func(t *Tables) { *t = newFixture(dec14, dec13).tables() }, "reject invalid_calendar_horizon 0"},
		{"视界 3661 日", func(t *Tables) { *t = newFixture(dec10, dec10+3661-1).tables() }, "ok"},
		{"视界 3662 日", func(t *Tables) { *t = newFixture(dec10, dec10+3661).tables() }, "reject invalid_calendar_horizon 0"},
		{"首日是 0001-01-01 的前一日", func(t *Tables) { *t = newFixture(minDay, minDay+1).tables() }, "ok"},
		{"首日再早一日", func(t *Tables) { *t = newFixture(minDay-1, minDay+1).tables() }, "reject invalid_calendar_horizon 0"},
		{"末日是 9999-12-31 的次日", func(t *Tables) { *t = newFixture(maxDay-1, maxDay).tables() }, "ok"},
		{"末日再晚一日", func(t *Tables) { *t = newFixture(maxDay-1, maxDay+1).tables() }, "reject invalid_calendar_horizon 0"},

		{"时段集 9 段", func(t *Tables) {
			end := t.periodEnd(3)
			t.Periods = append(t.Periods[:end:end], append([]wire.CalPeriodRow{period(8, 0, 9, 0)}, t.Periods[end:]...)...)
			t.PeriodSets[3].Count++
		}, "reject invalid_period_set 3"},
		{"时段明细多一行", func(t *Tables) { t.Periods = append(t.Periods, period(1, 0, 2, 0)) }, "reject malformed_body 0"},
		{"默认时段集下标越界", func(t *Tables) { t.DefaultPeriodSet = uint32(len(t.PeriodSets)) }, "reject malformed_body 0"},
		{"默认时段集是最后一集", func(t *Tables) { t.DefaultPeriodSet = uint32(len(t.PeriodSets) - 1) }, "ok"},
		{"零长时段", func(t *Tables) { t.Periods[t.periodStart(2)].HighMin = t.Periods[t.periodStart(2)].LowMin }, "reject invalid_period_set 2"},
		{"首段起点在次日 00:00", func(t *Tables) {
			t.Periods[t.periodStart(2)] = wire.CalPeriodRow{LowMin: dayMinutes, HighMin: dayMinutes + 60}
		}, "reject invalid_period_set 2"},
		{"段间重叠 1 分钟", func(t *Tables) { t.Periods[t.periodStart(1)+1].LowMin-- }, "reject invalid_period_set 1"},
		{"总跨度 24h 加 1 分钟", func(t *Tables) { t.Periods[t.periodStart(2)].HighMin++ }, "reject invalid_period_set 2"},
		{"首段起点恰在 23:59 的 24h 时段", func(t *Tables) { t.Periods[t.periodStart(2)] = period(23, 59, 23, 59) }, "ok"},

		{"全局行同日重复", func(t *Tables) { t.GlobalDays[1].Day = t.GlobalDays[0].Day }, "reject invalid_calendar_day 1"},
		{"全局行早于视界", func(t *Tables) { t.GlobalDays[0].Day = dec12 }, "reject invalid_calendar_day 0"},
		{"全局行晚于视界", func(t *Tables) { t.GlobalDays[1].Day = dec17 }, "reject invalid_calendar_day 1"},
		{"全局行效率 0", func(t *Tables) { t.GlobalDays[0].EffBp = 0 }, "reject invalid_calendar_day 0"},
		{"全局行效率 20001", func(t *Tables) { t.GlobalDays[1].EffBp = maxEffBp + 1 }, "reject invalid_calendar_day 1"},
		{"全局行时段集越界", func(t *Tables) { t.GlobalDays[1].PeriodSet = uint32(len(t.PeriodSets)) }, "reject invalid_calendar_day 1"},

		{"个人行人员越界", func(t *Tables) { t.PersonalDays[2].OperatorIdx = t.OperatorCount }, "reject invalid_personal_day 2"},
		{"个人行同人同日重复", func(t *Tables) { t.PersonalDays[2].Day = t.PersonalDays[1].Day }, "reject invalid_personal_day 2"},
		{"个人行人员倒序", func(t *Tables) {
			t.PersonalDays[0], t.PersonalDays[1] = t.PersonalDays[1], t.PersonalDays[0]
			t.PersonalDays[1].Day = dec16
		}, "reject invalid_personal_day 1"},
		{"个人行早于视界", func(t *Tables) { t.PersonalDays[1].Day = dec12 }, "reject invalid_personal_day 1"},
		{"个人行晚于视界", func(t *Tables) { t.PersonalDays[0].Day = dec17 }, "reject invalid_personal_day 0"},
		{"个人行效率 0", func(t *Tables) { t.PersonalDays[0].EffBp = 0 }, "reject invalid_personal_day 0"},
		{"个人行时段集越界", func(t *Tables) { t.PersonalDays[0].PeriodSet = uint32(len(t.PeriodSets)) }, "reject invalid_personal_day 0"},

		{"班次档轮换 0 天", func(t *Tables) { t.ShiftProfiles[1].CycleDays = 0 }, "reject invalid_shift_profile 1"},
		{"轮换日多一行", func(t *Tables) { t.ShiftDays = append(t.ShiftDays, wire.CalShiftDayRow{}) }, "reject malformed_body 0"},
		{"轮换日时段集越界", func(t *Tables) { t.ShiftDays[2].PeriodSet = uint32(len(t.PeriodSets)) }, "reject invalid_shift_day 2"},

		{"机台行数不符", func(t *Tables) { t.MachineCount++ }, "reject malformed_body 0"},
		{"机台状态越界", func(t *Tables) { t.Machines[1].State = wire.CalResourceInactive + 1 }, "reject invalid_calendar_machine 1"},
		{"人员行数不符", func(t *Tables) { t.Operators = t.Operators[:3] }, "reject malformed_body 0"},
		{"人员状态越界", func(t *Tables) { t.Operators[2].State = wire.CalResourceInactive + 1 }, "reject invalid_calendar_operator 2"},
		{"班次绑定越界", func(t *Tables) { t.Operators[0].Shift = wire.CalShiftInvalid + 1 }, "reject invalid_calendar_operator 0"},
		{"班次档下标越界", func(t *Tables) { t.Operators[1].ShiftProfileIdx = uint32(len(t.ShiftProfiles)) }, "reject invalid_calendar_operator 1"},
		{"未绑班次却带下标", func(t *Tables) { t.Operators[0].ShiftProfileIdx = 1 }, "reject invalid_calendar_operator 0"},
		{"失效绑定却带下标", func(t *Tables) { t.Operators[2].ShiftProfileIdx = 1 }, "reject invalid_calendar_operator 2"},
		{"在岗人员同时看机数为 0", func(t *Tables) { t.Operators[0].MaxMachines = 0 }, "reject invalid_calendar_operator 0"},
		{"在岗人员同时看机数越界 17", func(t *Tables) { t.Operators[0].MaxMachines = MaxOperatorMachines + 1 }, "reject invalid_calendar_operator 0"},
		{"在岗人员同时看机数恰为 16", func(t *Tables) { t.Operators[0].MaxMachines = MaxOperatorMachines }, "ok"},
		{"停用人员同时看机数为 0", func(t *Tables) { t.Operators[1].MaxMachines = 0 }, "reject invalid_calendar_operator 1"},
		{"缺失人员同时看机数非 0", func(t *Tables) { t.Operators[2].MaxMachines = 1 }, "reject invalid_calendar_operator 2"},

		{"停机机台越界", func(t *Tables) { t.Downtimes[0].MachineIdx = t.MachineCount }, "reject invalid_downtime_row 0"},
		{"零长停机", func(t *Tables) { t.Downtimes[0].EndUs = t.Downtimes[0].StartUs }, "reject invalid_downtime_row 0"},

		{"未读的零值空目录", func(t *Tables) { *t = Tables{Unread: true} }, "ok"},
		{"未读计数非零而目录为空", func(t *Tables) { *t = Tables{Unread: true, MachineCount: 3, OperatorCount: 2} }, "reject malformed_body 0"},
		{"未读仅省略人员目录", func(t *Tables) {
			*t = Tables{Unread: true, MachineCount: 1, OperatorCount: 1, Machines: []wire.CalMachineRow{{State: wire.CalResourceActive}}}
		}, "reject malformed_body 0"},
		{"未读携带静态目录", func(t *Tables) {
			*t = Tables{
				Unread:        true,
				MachineCount:  2,
				OperatorCount: 2,
				Machines:      []wire.CalMachineRow{{State: wire.CalResourceActive}, {State: wire.CalResourceInactive}},
				Operators: []wire.CalOperatorRow{
					{State: wire.CalResourceActive, MaxMachines: 3},
					{State: wire.CalResourceMissing, MaxMachines: 0},
				},
			}
		}, "ok"},
		{"未读静态机台状态越界", func(t *Tables) {
			*t = Tables{Unread: true, MachineCount: 1, Machines: []wire.CalMachineRow{{State: wire.CalResourceInactive + 1}}}
		}, "reject invalid_calendar_machine 0"},
		{"未读静态机台行数不符", func(t *Tables) {
			*t = Tables{Unread: true, MachineCount: 2, Machines: []wire.CalMachineRow{{State: wire.CalResourceActive}}}
		}, "reject malformed_body 0"},
		{"未读静态人员带班次绑定", func(t *Tables) {
			*t = Tables{
				Unread:        true,
				OperatorCount: 1,
				Operators:     []wire.CalOperatorRow{{State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1}},
			}
		}, "reject invalid_calendar_operator 0"},
		{"未读静态人员在岗容量为 0", func(t *Tables) {
			*t = Tables{
				Unread:        true,
				OperatorCount: 1,
				Operators:     []wire.CalOperatorRow{{State: wire.CalResourceActive, MaxMachines: 0}},
			}
		}, "reject invalid_calendar_operator 0"},
		{"未读却带视界", func(t *Tables) { *t = Tables{Unread: true, LastDay: dec14} }, "reject malformed_body 0"},
		{"未读却带停机", func(t *Tables) { t.Unread = true }, "reject malformed_body 0"},
	}
}

func verdict(_ Calendar, rejection wire.AdmissionRejection, ok bool) string {
	if ok {
		return "ok"
	}
	return renderRejection(rejection)
}

// TestAdmission 逐条核对 Admit；原料已读的用例同时过 AdmitEval 与 AdmitSolve（同一套规则，只把视界上限分别放宽到 10675 日与
// 40180 日），期望相同，只有“视界 3662 日”在评估与求解口径下通过。原料未读的用例不适用：评估与求解日历恒已读。
func TestAdmission(t *testing.T) {
	evalWant := map[string]string{"视界 3662 日": "ok"}
	for _, tc := range admissionCases() {
		t.Run(tc.name, func(t *testing.T) {
			tables := admissionBase()
			tc.edit(&tables)
			if got := verdict(Admit(tables)); got != tc.want {
				t.Errorf("%s：Admit got %s，want %s", tc.name, got, tc.want)
			}
			if tables.Unread {
				return
			}
			want, ok := evalWant[tc.name]
			if !ok {
				want = tc.want
			}
			if got := verdict(AdmitEval(tables)); got != want {
				t.Errorf("%s：AdmitEval got %s，want %s", tc.name, got, want)
			}
			if got := verdict(AdmitSolve(tables)); got != want {
				t.Errorf("%s：AdmitSolve got %s，want %s", tc.name, got, want)
			}
		})
	}
}

// TestAdmitEvalHorizon：评估视界至多 10675 日、求解视界至多 40180 日（跨度 LastDay-FirstDay 分别至多 10674、40179 日）。
func TestAdmitEvalHorizon(t *testing.T) {
	for _, tc := range []struct {
		name       string
		admit      func(Tables) (Calendar, wire.AdmissionRejection, bool)
		first, end int32
		want       string
	}{
		{"评估视界 10675 日", AdmitEval, dec10, dec10 + 10675 - 1, "ok"},
		{"评估视界 10676 日", AdmitEval, dec10, dec10 + 10675, "reject invalid_calendar_horizon 0"},
		{"求解视界 40180 日", AdmitSolve, dec10, dec10 + 40180 - 1, "ok"},
		{"求解视界 40181 日", AdmitSolve, dec10, dec10 + 40180, "reject invalid_calendar_horizon 0"},
	} {
		if got := verdict(tc.admit(newFixture(tc.first, tc.end).tables())); got != tc.want {
			t.Errorf("%s：got %s，want %s", tc.name, got, tc.want)
		}
	}
}

// TestAdmitDefersBuckets：准入只登记各桶的日策略来源，不逐日展开日策略与班段。评估视界 10675 日的准入交出的全局、失效、
// 20 个班次档与 20 名带个人行人员的桶都未展开：班段、失效日位集与两条工作轴都没有分配；同样的上下文在 10675 日与 3 日视界上
// 准入的分配次数相同。点窗口投影不展开桶；正长窗口才展开被查询的桶，展开出的失效日位集按视界日数分配，其余桶原样不动。
func TestAdmitDefersBuckets(t *testing.T) {
	const profiles, personal = 20, 20
	context := func(last int32) Tables {
		f := newFixture(dec10, last)
		night := f.set(period(22, 0, 6, 0))
		f.global(dec10, workday(night))
		f.global(last, workday(night).withEff(8000))
		for i := range personal {
			op := f.operator(wire.CalResourceActive, wire.CalShiftProfile, f.profile(dec10+int32(i), 0, night))
			f.personal(op.Idx, dec10, workday(night))
			f.personal(op.Idx, last, workday(0).asHoliday())
		}
		f.operator(wire.CalResourceActive, wire.CalShiftInvalid, 0)
		return f.tables()
	}
	admit := func(tables Tables) Calendar {
		c, rejection, ok := AdmitEval(tables)
		if !ok {
			t.Fatalf("评估准入被拒：%s", renderRejection(rejection))
		}
		return c
	}
	const days = 10675
	c := admit(context(dec10 + days - 1))
	if len(c.buckets) != firstShiftBucket+profiles+personal {
		t.Fatalf("准入交出 %d 个桶，want %d", len(c.buckets), firstShiftBucket+profiles+personal)
	}
	untouched := func(b bucket) bool {
		return !b.built && cap(b.pieces) == 0 && cap(b.invalid) == 0 && cap(b.prefixes[0].segs) == 0 &&
			cap(b.prefixes[0].prefix) == 0 && cap(b.prefixes[0].raw) == 0 && cap(b.prefixes[1].segs) == 0 &&
			cap(b.prefixes[1].prefix) == 0 && cap(b.prefixes[1].raw) == 0
	}
	for i, b := range c.buckets {
		if !untouched(b) {
			t.Fatalf("准入后桶 %d 已展开或已分配：built=%v 班段 cap %d 失效日 cap %d", i, b.built, cap(b.pieces), cap(b.invalid))
		}
	}
	shortTables, longTables := context(dec10+2), context(dec10+days-1)
	short := testing.AllocsPerRun(5, func() { admit(shortTables) })
	if long := testing.AllocsPerRun(5, func() { admit(longTables) }); short != long {
		t.Errorf("准入分配次数随视界日数增长：3 日 %v 次，10675 日 %v 次", short, long)
	}

	rest := Subject{Kind: wire.CalSubjectOperator, Idx: personal}
	at := dayStart(dec10 + 1)
	point := c.Project(rest, at, at)
	if want := []NaturalDay{{Day: dec10 + 1, StartUs: at, EndUs: at, Known: true}}; !slices.Equal(point.Days, want) ||
		!slices.Equal(point.Known, []Span{{StartUs: at, EndUs: at}}) {
		t.Fatalf("失效桶的点窗口投影 Days %+v、Known %+v，want 一个零长已知日、一段零长覆盖", point.Days, point.Known)
	}
	if !untouched(*c.bucketOf(rest)) {
		t.Fatalf("点窗口投影展开了失效桶")
	}
	c.Project(rest, at, dayStart(dec10+3))
	queried := c.bucketOf(rest)
	if !queried.built || len(queried.invalid) != (days+63)/64 {
		t.Fatalf("查询过的失效桶 built=%v、失效日位集 %d 字，want 已展开、%d 字", queried.built, len(queried.invalid), (days+63)/64)
	}
	for i, b := range c.buckets {
		if &c.buckets[i] != queried && !untouched(b) {
			t.Errorf("只查询失效桶，桶 %d 却已展开或已分配", i)
		}
	}
}

func (t *Tables) periodStart(set int) int {
	start := 0
	for _, s := range t.PeriodSets[:set] {
		start += int(s.Count)
	}
	return start
}

func (t *Tables) periodEnd(set int) int { return t.periodStart(set) + int(t.PeriodSets[set].Count) }

// TestOperatorCapacityIsolationAndNaturalCalendar：同班次不同人员配置不同 MaxMachines 时共享日历桶、容量严格按人下标隔离，
// 自然日投影六项班时绝不乘以 MaxMachines；日历未读但携带静态目录时保留状态与容量，投影日仍全未知。
func TestOperatorCapacityIsolationAndNaturalCalendar(t *testing.T) {
	f := newFixture(dec13, dec16)
	dayShift := f.set(period(8, 0, 16, 0))
	f.global(dec14, workday(dayShift))
	prof := f.profile(dec13, dayShift)
	opA := f.operator(wire.CalResourceActive, wire.CalShiftProfile, prof)
	opB := f.operator(wire.CalResourceActive, wire.CalShiftProfile, prof)
	tables := f.tables()
	tables.Operators[opA.Idx].MaxMachines = 1
	tables.Operators[opB.Idx].MaxMachines = 4
	cal, rej, ok := Admit(tables)
	if !ok {
		t.Fatalf("准入失败：%s", renderRejection(rej))
	}
	if cal.Bucket(opA) != cal.Bucket(opB) {
		t.Fatalf("同班次人员应共享日历桶：%d vs %d", cal.Bucket(opA), cal.Bucket(opB))
	}
	if gotA, gotB := cal.OperatorCapacity(opA.Idx), cal.OperatorCapacity(opB.Idx); gotA != 1 || gotB != 4 {
		t.Fatalf("容量串台：opA=%d opB=%d，期望 1, 4", gotA, gotB)
	}
	projA := cal.Project(opA, dayStart(dec14), dayStart(dec15))
	projB := cal.Project(opB, dayStart(dec14), dayStart(dec15))
	if projA.Days[0].Capacity != projB.Days[0].Capacity || projB.Days[0].Capacity.AvailableUs != 8*3600_000_000 {
		t.Fatalf("自然班时不应乘容量：A=%+v B=%+v", projA.Days[0].Capacity, projB.Days[0].Capacity)
	}

	unreadTables := Tables{
		Unread:        true,
		MachineCount:  1,
		OperatorCount: 2,
		Machines:      []wire.CalMachineRow{{State: wire.CalResourceActive}},
		Operators: []wire.CalOperatorRow{
			{State: wire.CalResourceActive, MaxMachines: 3},
			{State: wire.CalResourceMissing, MaxMachines: 0},
		},
	}
	ucal, rej, ok := Admit(unreadTables)
	if !ok {
		t.Fatalf("未读静态目录准入失败：%s", renderRejection(rej))
	}
	if !ucal.Unread() || ucal.OperatorCapacity(0) != 3 || ucal.OperatorCapacity(1) != 0 ||
		ucal.State(Subject{Kind: wire.CalSubjectOperator, Idx: 0}) != wire.CalResourceActive {
		t.Fatalf("未读静态目录状态异常：unread=%v cap0=%d cap1=%d", ucal.Unread(), ucal.OperatorCapacity(0), ucal.OperatorCapacity(1))
	}
	if up := ucal.Project(Subject{Kind: wire.CalSubjectOperator, Idx: 0}, dayStart(dec14), dayStart(dec15)); up.Days[0].Known {
		t.Fatalf("未读日历投影日应仍未知：%+v", up.Days[0])
	}
}
