package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// qualFrame 的资质目录：机台 0 在用、能做工种 5 与 7；机台 1 停用、能做工种 5；机台 2 已不在目录。
// 人员 0 在用、已声明技能 {5}、授权机台 0；人员 1 停用、已声明技能 {}、无授权；人员 2 已不在目录；
// 人员 3 在用、未声明技能、无授权；人员 4 在用、已声明技能 {5}、无授权。
func qualFrame(queries []wire.EvalQualQueryRow) wire.EvalRequest {
	req := calendarFrame(wire.EvalModeValidateOnly,
		[]wire.CalResourceState{active, inactive, missing},
		[]wire.CalResourceState{active, inactive, missing, active, active})
	req.QualMachineTypes = []wire.RcMachineTypeInputRow{{MachineIdx: 0, WorkTypeIdx: 5}, {MachineIdx: 0, WorkTypeIdx: 7}, {MachineIdx: 1, WorkTypeIdx: 5}}
	req.QualAuthorizations = []wire.RcAuthorizationInputRow{{OperatorIdx: 0, MachineIdx: 0}}
	req.QualOperators = []wire.RcOperatorInputRow{{SkillsDeclared: true}, {SkillsDeclared: true}, {}, {}, {SkillsDeclared: true}}
	req.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 0, WorkTypeIdx: 5}, {OperatorIdx: 4, WorkTypeIdx: 5}}
	req.QualQueries = queries
	return req
}

type qualCase struct {
	name  string
	query wire.EvalQualQueryRow
	want  []wire.ViolationCode
}

func planned(workType, machine, operator int) wire.EvalQualQueryRow {
	q := wire.EvalQualQueryRow{Kind: wire.QualPlanned}
	setQualResources(&q, workType, machine, operator)
	return q
}

func protected(machine, operator int) wire.EvalQualQueryRow {
	q := wire.EvalQualQueryRow{Kind: wire.QualProtected}
	setQualResources(&q, -1, machine, operator)
	return q
}

func external(machine, operator int) wire.EvalQualQueryRow {
	q := wire.EvalQualQueryRow{Kind: wire.QualExternal}
	setQualResources(&q, -1, machine, operator)
	return q
}

// setQualResources 以 -1 表示该项没填。
func setQualResources(q *wire.EvalQualQueryRow, workType, machine, operator int) {
	if workType >= 0 {
		q.HasWorkType, q.WorkTypeIdx = true, uint32(workType)
	}
	if machine >= 0 {
		q.HasMachine, q.MachineIdx = true, uint32(machine)
	}
	if operator >= 0 {
		q.HasOperator, q.OperatorIdx = true, uint32(operator)
	}
}

const (
	machineMissing    = wire.ViolationMachineMissing
	operatorMissing   = wire.ViolationOperatorMissing
	skillMissing      = wire.ViolationOperatorSkillMissing
	authMissing       = wire.ViolationMachineAuthorizationMissing
	machineIdentity   = wire.ViolationMachineIdentityMissing
	operatorIdentity  = wire.ViolationOperatorIdentityMissing
	externalOccupying = wire.ViolationExternalInternalResource
)

var qualCases = []qualCase{
	{"全部合格", planned(5, 0, 0), nil},
	{"技能不含该工种", planned(7, 0, 0), []wire.ViolationCode{skillMissing}},
	{"无工种：设备不合格且已声明技能者不合格，不核授权", planned(-1, 0, 0), []wire.ViolationCode{machineMissing, skillMissing}},
	{"无工种：未声明技能者合格", planned(-1, 0, 3), []wire.ViolationCode{machineMissing}},
	{"设备不能做该工种", planned(9, 0, 3), []wire.ViolationCode{machineMissing}},
	{"技能未声明视为合格，只缺授权", planned(5, 0, 3), []wire.ViolationCode{authMissing}},
	{"先技能后授权", planned(7, 0, 4), []wire.ViolationCode{skillMissing, authMissing}},
	{"停用设备不核授权", planned(5, 1, 3), []wire.ViolationCode{machineMissing}},
	{"停用设备仍核技能", planned(7, 1, 0), []wire.ViolationCode{machineMissing, skillMissing}},
	{"不在目录的设备", planned(5, 2, 0), []wire.ViolationCode{machineMissing}},
	{"没填设备", planned(5, -1, 4), []wire.ViolationCode{machineMissing}},
	{"停用人员不核技能与授权", planned(5, 0, 1), []wire.ViolationCode{operatorMissing}},
	{"不在目录的人员", planned(5, 0, 2), []wire.ViolationCode{operatorMissing}},
	{"没填人员", planned(5, 0, -1), []wire.ViolationCode{operatorMissing}},
	{"设备人员都没填", planned(5, -1, -1), []wire.ViolationCode{machineMissing, operatorMissing}},
	{"受保护：停用设备与人员身份仍在", protected(1, 1), nil},
	{"受保护：先设备后人员", protected(2, 2), []wire.ViolationCode{machineIdentity, operatorIdentity}},
	{"受保护：没填设备与人员", protected(-1, -1), []wire.ViolationCode{machineIdentity, operatorIdentity}},
	{"受保护：只缺人员身份", protected(0, 2), []wire.ViolationCode{operatorIdentity}},
	{"受保护：只缺设备身份", protected(2, 3), []wire.ViolationCode{machineIdentity}},
	{"外协不占资源", external(-1, -1), nil},
	{"外协占设备", external(0, -1), []wire.ViolationCode{externalOccupying}},
	{"外协占人员", external(-1, 3), []wire.ViolationCode{externalOccupying}},
	{"外协占设备与人员只记一条", external(2, 2), []wire.ViolationCode{externalOccupying}},
}

func TestQualViolationsPerQuery(t *testing.T) {
	for _, c := range qualCases {
		t.Run(c.name, func(t *testing.T) {
			env := mustAdmit(t, qualFrame([]wire.EvalQualQueryRow{c.query}))
			var got []wire.ViolationCode
			for _, v := range env.Verdicts().QualViolations {
				if v.QueryIdx != 0 {
					t.Fatalf("单条查询的问题指向查询 %d", v.QueryIdx)
				}
				got = append(got, v.Code)
			}
			if !slices.Equal(got, c.want) {
				t.Fatalf("问题 %v，期望 %v", got, c.want)
			}
		})
	}
}

// 全部用例放进一帧：问题按查询序排列，查询内按判定序，QueryIdx 指回各自查询。
func TestQualViolationsFollowQueryOrder(t *testing.T) {
	var queries []wire.EvalQualQueryRow
	var want []wire.EvalQualViolationRow
	for i, c := range qualCases {
		queries = append(queries, c.query)
		for _, code := range c.want {
			want = append(want, wire.EvalQualViolationRow{QueryIdx: uint32(i), Code: code})
		}
	}
	if len(want) == 0 {
		t.Fatal("用例没有任何期望问题")
	}
	env := mustAdmit(t, qualFrame(queries))
	if got := env.Verdicts().QualViolations; !slices.Equal(got, want) {
		t.Fatalf("问题 %v，期望 %v", got, want)
	}
}

// durFrame：人员 0 用全局日历；人员 1 在周一有个人行（只许加急）；人员 2 绑失效班次、没有个人行，视界内每日都未知。
func durFrame(queries []wire.EvalDurQueryRow) wire.EvalRequest {
	req := calendarFrame(wire.EvalModeValidateOnly, nil, []wire.CalResourceState{active, active, active})
	req.CalOperators[2].Shift = wire.CalShiftInvalid
	req.CalPersonalDays = []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: monday, AllowUrgent: true, EffBp: 10000}}
	req.DurQueries = queries
	return req
}

// TestDurVerdicts：工时判定的三种结果。查询都在宿主声明的视界内：自制起点落在可查询自然日上，日历证明不了的是绑失效班次、
// 没有个人行的人员（正工时与点事件都一样）；外协按自然时长核对，周期为正，不看日历视界。视界边界本身由 calendar 包的
// Forward 黄金表单独锁定。
func TestDurVerdicts(t *testing.T) {
	const op = wire.DurSubjectOperator
	cases := []struct {
		name  string
		query wire.EvalDurQueryRow
		want  wire.DurationVerdict
	}{
		{"自制恰好一小时", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 8), EndUs: at(monday, 9), WorkUs: hourUs}, wire.DurMatches},
		{"自制完工不符", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 8), EndUs: at(monday, 10), WorkUs: hourUs}, wire.DurConflict},
		{"自制开工在班外", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 7), EndUs: at(monday, 8), WorkUs: hourUs}, wire.DurConflict},
		{"自制跨夜推到次日", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 15), EndUs: at(monday+1, 9), WorkUs: 2 * hourUs}, wire.DurMatches},
		{"失效班次的自制证明不了", wire.EvalDurQueryRow{Subject: op, OperatorIdx: 2, StartUs: at(monday, 8), EndUs: at(monday, 9), WorkUs: hourUs}, wire.DurUnproven},
		{"点事件在班内", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 9), EndUs: at(monday, 9)}, wire.DurMatches},
		{"点事件在班外", wire.EvalDurQueryRow{Subject: op, StartUs: at(monday, 7), EndUs: at(monday, 7)}, wire.DurConflict},
		{"失效班次的点事件证明不了", wire.EvalDurQueryRow{Subject: op, OperatorIdx: 2, StartUs: at(monday, 9), EndUs: at(monday, 9)}, wire.DurUnproven},
		{"个人行只许加急：普通推到周二", wire.EvalDurQueryRow{Subject: op, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 9), WorkUs: hourUs}, wire.DurConflict},
		{"个人行只许加急：加急相符", wire.EvalDurQueryRow{Subject: op, Urgent: true, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 9), WorkUs: hourUs}, wire.DurMatches},
		{"外协自然时长相符", wire.EvalDurQueryRow{Subject: wire.DurSubjectExternal, StartUs: at(monday, 20), EndUs: at(monday, 23), WorkUs: 3 * hourUs}, wire.DurMatches},
		{"外协自然时长不符", wire.EvalDurQueryRow{Subject: wire.DurSubjectExternal, StartUs: at(monday, 20), EndUs: at(monday, 22), WorkUs: 3 * hourUs}, wire.DurConflict},
		{"外协在视界外也可证", wire.EvalDurQueryRow{Subject: wire.DurSubjectExternal, StartUs: at(monday+30, 1), EndUs: at(monday+30, 4), WorkUs: 3 * hourUs}, wire.DurMatches},
		{"外协在视界外不符仍是冲突", wire.EvalDurQueryRow{Subject: wire.DurSubjectExternal, StartUs: at(monday-9, 1), EndUs: at(monday-9, 2), WorkUs: 2 * hourUs}, wire.DurConflict},
	}
	queries := make([]wire.EvalDurQueryRow, len(cases))
	for i, c := range cases {
		queries[i] = c.query
	}
	env := mustAdmit(t, durFrame(queries))
	got := env.Verdicts().DurVerdicts
	if len(got) != len(cases) {
		t.Fatalf("判定 %d 条，查询 %d 条", len(got), len(cases))
	}
	for i, c := range cases {
		if got[i].Verdict != c.want {
			t.Errorf("%s：判定 %v，期望 %v", c.name, got[i].Verdict, c.want)
		}
	}
}

// 永久人员已删除的工时按全局日历推：目录里每名人员（含第 0 人）周一都只许加急，全局日历周一普通也开。
func TestDurGlobalSubjectIgnoresCatalogOperators(t *testing.T) {
	req := calendarFrame(wire.EvalModeValidateOnly, nil, []wire.CalResourceState{active, active})
	req.CalPersonalDays = []wire.CalPersonalDayRow{
		{OperatorIdx: 0, Day: monday, AllowUrgent: true, EffBp: 10000},
		{OperatorIdx: 1, Day: monday, AllowUrgent: true, EffBp: 10000},
	}
	hour := func(subject wire.DurSubject, idx uint32, startHour int64) wire.EvalDurQueryRow {
		return wire.EvalDurQueryRow{
			Subject: subject, OperatorIdx: idx, StartUs: at(monday, startHour), EndUs: at(monday, startHour+1), WorkUs: hourUs,
		}
	}
	req.DurQueries = []wire.EvalDurQueryRow{
		hour(wire.DurSubjectGlobal, 0, 8), hour(wire.DurSubjectOperator, 0, 8), hour(wire.DurSubjectOperator, 1, 8),
		hour(wire.DurSubjectGlobal, 0, 7),
	}
	want := []wire.DurationVerdict{wire.DurMatches, wire.DurConflict, wire.DurConflict, wire.DurConflict}
	env := mustAdmit(t, req)
	got := env.Verdicts().DurVerdicts
	for i, w := range want {
		if got[i].Verdict != w {
			t.Errorf("查询 %d：判定 %v，期望 %v", i, got[i].Verdict, w)
		}
	}
}

func TestDowntimeHits(t *testing.T) {
	req := calendarFrame(wire.EvalModeValidateOnly, []wire.CalResourceState{active, inactive, active}, nil)
	// 机台 0：[10,11) 与 [10:30,12) 相交、[12,13) 首尾相接，并集是 [10,13)；机台 1（停用）：[15,16) 嵌在 [14,18) 里，
	// 并集是 [14,18)；机台 2 没有停机。
	req.Downtimes = []wire.DowntimeInputRow{
		{MachineIdx: 0, StartUs: at(monday, 12), EndUs: at(monday, 13), RowID: 3},
		{MachineIdx: 0, StartUs: at(monday, 10), EndUs: at(monday, 11), RowID: 1},
		{MachineIdx: 1, StartUs: at(monday, 14), EndUs: at(monday, 18), RowID: 4},
		{MachineIdx: 0, StartUs: at(monday, 10) + hourUs/2, EndUs: at(monday, 12), RowID: 2},
		{MachineIdx: 1, StartUs: at(monday, 15), EndUs: at(monday, 16), RowID: 5},
	}
	cases := []struct {
		query wire.EvalDowntimeQueryRow
		hit   bool
	}{
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 9), EndUs: at(monday, 10)}, false},         // 终点接停机起点
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 13), EndUs: at(monday, 14)}, false},        // 起点接并集终点
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 9), EndUs: at(monday, 10) + 1}, true},      // 重叠 1µs
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 13) - 1, EndUs: at(monday, 14)}, true},     // 重叠 1µs
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 12), EndUs: at(monday, 12) + 1}, true},     // 并集内部的接缝处
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 15), EndUs: at(monday, 16)}, false},        // 晚于全部停机
		{wire.EvalDowntimeQueryRow{MachineIdx: 1, StartUs: at(monday, 14) + 1, EndUs: at(monday, 14) + 2}, true}, // 停用机台照样有停机
		{wire.EvalDowntimeQueryRow{MachineIdx: 1, StartUs: at(monday, 17), EndUs: at(monday, 17) + 1}, true},     // 只在外层长停机里
		{wire.EvalDowntimeQueryRow{MachineIdx: 2, StartUs: at(monday, 10), EndUs: at(monday, 13)}, false},        // 别的机台的停机不算
		{wire.EvalDowntimeQueryRow{MachineIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 16)}, true},          // 包住整个并集
	}
	var want []wire.EvalIndexRow
	for i, c := range cases {
		req.DowntimeQueries = append(req.DowntimeQueries, c.query)
		if c.hit {
			want = append(want, wire.EvalIndexRow{Idx: uint32(i)})
		}
	}
	if len(want) == 0 || len(want) == len(cases) {
		t.Fatal("用例须同时含命中与不命中")
	}
	env := mustAdmit(t, req)
	if got := env.Verdicts().DowntimeHits; !slices.Equal(got, want) {
		t.Fatalf("命中 %v，期望 %v", got, want)
	}
}
