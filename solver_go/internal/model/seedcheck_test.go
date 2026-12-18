package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// heldCase 是一次原安排复核：目录是一台机台、一名人员（默认 08:00–16:00、周末休息），工艺图行 0 → 行 1，原安排在行 1；pred 是
// 行 0 的自身完工、predBasis 是它的依据。
type heldCase struct {
	a         HeldArrangement
	startUs   int64
	pred      MaybeEndpoint
	predBasis wire.PfFinishBasis
	downtimes []wire.DowntimeInputRow
	noPeriods bool
}

// heldBase 是没有任何问题的自制原安排：机台 0、人员 0 周一 10:00–11:00、工时 1h，排产起点周一零点，前道周一 10:00 确认完工。
func heldBase() heldCase {
	return heldCase{
		a: HeldArrangement{
			Row: 1, StartUs: at(monday, 10), EndUs: at(monday, 11), Machine: 0, Operator: 1, WorkUs: hourUs,
		},
		startUs: at(monday, 0),
		pred:    MaybeEndpoint{OK: true, E: Endpoint{At: at(monday, 10), Seq: 1, Row: 0}},
	}
}

func (c heldCase) run(t *testing.T) (HeldIssue, bool) {
	t.Helper()
	req := preflightCalendar(wire.PreflightModeEvaluate, []wire.CalResourceState{active}, []wire.CalResourceState{active})
	req.Downtimes = c.downtimes
	if c.noPeriods {
		req.CalPeriodSets, req.CalPeriods = []wire.CalPeriodSetRow{{Count: 0}}, nil
	}
	env := mustAdmitPreflight(t, req)
	finishes := Reachable([]int{0, 1}, [][]int{nil, {0}}, []MaybeEndpoint{c.pred, {}}, LaterFinish)
	return env.HeldProblem(c.a, c.startUs, finishes, []wire.PfFinishBasis{c.predBasis, wire.PfFinishCompleted})
}

func heldCode(code wire.PfSeedCode) *HeldIssue { return &HeldIssue{Code: code} }

// TestHeldProblemChain：每个问题码至少一例，锁定优先链的先后与各比较的相等边界（want 为 nil 表示没有问题）。资料缺口只出现在外协
// 原安排上（已进正式计划的自制原安排资料恒齐），自制原安排的资源资料不符用计划资质缺口表达。
func TestHeldProblemChain(t *testing.T) {
	const us = int64(1)
	g7 := GroupRef{Has: true, Idx: 7}
	cases := []struct {
		name  string
		spoil func(c *heldCase)
		want  *HeldIssue
	}{
		{"基准原安排没有问题", func(c *heldCase) {}, nil},
		{"派生成员与组周期一致即放过、不再核起点与前道", func(c *heldCase) {
			c.a.InCycle, c.a.CycleStartUs, c.a.CycleEndUs = true, c.a.StartUs, c.a.EndUs
			c.startUs, c.pred.E.At = c.a.EndUs, c.a.EndUs
		}, nil},
		{"派生成员周期起点差 1µs", func(c *heldCase) {
			c.a.InCycle, c.a.CycleStartUs, c.a.CycleEndUs = true, c.a.StartUs-us, c.a.EndUs
		}, heldCode(wire.PfSeedCycleConflict)},
		{"派生成员周期止点差 1µs", func(c *heldCase) {
			c.a.InCycle, c.a.CycleStartUs, c.a.CycleEndUs = true, c.a.StartUs, c.a.EndUs+us
		}, heldCode(wire.PfSeedCycleConflict)},
		{"早于排产起点 1µs", func(c *heldCase) { c.startUs = c.a.StartUs + us }, heldCode(wire.PfSeedBeforeRunStart)},
		{"恰在排产起点", func(c *heldCase) { c.startUs = c.a.StartUs }, nil},
		{"不重排时段不核排产起点", func(c *heldCase) {
			c.a.FreezeWindow, c.startUs = true, c.a.StartUs+us
		}, nil},
		{"起点先于前道", func(c *heldCase) {
			c.startUs, c.pred.E.At = c.a.StartUs+us, c.a.EndUs
		}, heldCode(wire.PfSeedBeforeRunStart)},
		{"早于前道完工 1µs，交出前道行、下界与依据", func(c *heldCase) {
			c.pred.E.At, c.predBasis = c.a.StartUs+us, wire.PfFinishContinuation
		}, &HeldIssue{Code: wire.PfSeedPredecessorFinish, RelatedRow: 0, AtUs: at(monday, 10) + us, PredBasis: wire.PfFinishContinuation}},
		{"同组前道不设下界", func(c *heldCase) {
			c.a.Group, c.pred.E.Group, c.pred.E.At = g7, g7, c.a.EndUs
		}, nil},
		{"没有自身完工的前道不设下界", func(c *heldCase) { c.pred = MaybeEndpoint{} }, nil},
		{"前道先于资质", func(c *heldCase) {
			c.pred.E.At, c.a.QualGaps = c.a.EndUs, 1<<wire.ViolationMachineAuthorizationMissing
		}, &HeldIssue{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 11)}},
		{"计划资质缺口交出位集", func(c *heldCase) {
			c.a.QualGaps = 1 << wire.ViolationMachineAuthorizationMissing
		}, &HeldIssue{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationMachineAuthorizationMissing}},
		{"资质先于物料", func(c *heldCase) {
			c.a.QualGaps, c.a.MaterialBlocked = 1<<wire.ViolationOperatorMissing, true
		}, &HeldIssue{Code: wire.PfSeedResourceInvalid, Gaps: 1 << wire.ViolationOperatorMissing}},
		{"物料被拦", func(c *heldCase) { c.a.MaterialBlocked = true }, heldCode(wire.PfSeedMaterialLate)},
		{"早于物料到齐 1µs", func(c *heldCase) {
			c.a.HasMaterialAt, c.a.MaterialAtUs = true, c.a.StartUs+us
		}, heldCode(wire.PfSeedMaterialLate)},
		{"恰在物料到齐", func(c *heldCase) { c.a.HasMaterialAt, c.a.MaterialAtUs = true, c.a.StartUs }, nil},
		{"没有物料到齐时刻不核", func(c *heldCase) { c.a.MaterialAtUs = c.a.EndUs }, nil},
		{"物料先于齐套", func(c *heldCase) {
			c.a.MaterialBlocked, c.a.HasReadyAt, c.a.ReadyAtUs = true, true, c.a.EndUs
		}, heldCode(wire.PfSeedMaterialLate)},
		{"早于齐套 1µs", func(c *heldCase) {
			c.a.HasReadyAt, c.a.ReadyAtUs = true, c.a.StartUs+us
		}, heldCode(wire.PfSeedBeforeReadyDate)},
		{"恰在齐套", func(c *heldCase) { c.a.HasReadyAt, c.a.ReadyAtUs = true, c.a.StartUs }, nil},
		{"没有齐套时刻不核", func(c *heldCase) { c.a.ReadyAtUs = c.a.EndUs }, nil},
		{"外协也核前道完工", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator, c.pred.E.At = true, NoResource, NoResource, c.a.StartUs+us
		}, &HeldIssue{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 10) + us}},
		{"外协前道先于资料", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator, c.a.FieldGaps, c.pred.E.At = true, NoResource, NoResource, true, c.a.EndUs
		}, &HeldIssue{Code: wire.PfSeedPredecessorFinish, AtUs: at(monday, 11)}},
		{"外协也核资料", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator, c.a.FieldGaps = true, NoResource, NoResource, true
		}, heldCode(wire.PfSeedResourceInvalid)},
		{"外协也核物料", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator, c.a.MaterialBlocked = true, NoResource, NoResource, true
		}, heldCode(wire.PfSeedMaterialLate)},
		{"外协也核齐套", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator, c.a.HasReadyAt, c.a.ReadyAtUs = true, NoResource, NoResource, true, c.a.EndUs
		}, heldCode(wire.PfSeedBeforeReadyDate)},
		{"外协过了齐套即无问题：按标准周期跨过下班、压着停机也不核本厂日历", func(c *heldCase) {
			c.a.External, c.a.Machine, c.a.Operator = true, NoResource, NoResource
			c.a.StartUs, c.a.EndUs, c.a.WorkUs = at(monday, 15), at(monday, 17), 2*hourUs
			c.downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 14), EndUs: at(monday, 19), RowID: 1}}
		}, nil},
		{"自制压上停机", func(c *heldCase) {
			c.downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 10) + us, EndUs: at(monday, 12), RowID: 1}}
		}, &HeldIssue{Code: wire.PfSeedDowntimeConflict, AtUs: at(monday, 10) + us, UntilUs: at(monday, 12)}},
		{"停机首尾相接不算", func(c *heldCase) {
			c.downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 11), EndUs: at(monday, 12), RowID: 1}}
		}, nil},
		{"停机先于日历", func(c *heldCase) {
			c.a.EndUs += us
			c.downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 10) + us, RowID: 1}}
		}, &HeldIssue{Code: wire.PfSeedDowntimeConflict, AtUs: at(monday, 9), UntilUs: at(monday, 10) + us}},
		{"日历重算对不上", func(c *heldCase) { c.a.EndUs += us }, heldCode(wire.PfSeedCalendarConflict)},
		{"视界内推不完工时", func(c *heldCase) { c.a.WorkUs = 100 * hourUs }, heldCode(wire.PfSeedCalendarUnproven)},
		{"零工时点事件成立（不核停机）", func(c *heldCase) {
			c.a.EndUs, c.a.WorkUs = c.a.StartUs, 0
			c.downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 12), RowID: 1}}
		}, nil},
		{"零工时点事件班外吸附到次日开班", func(c *heldCase) {
			c.a.StartUs, c.a.EndUs, c.a.WorkUs = at(monday, 17), at(monday, 17), 0
		}, &HeldIssue{Code: wire.PfSeedPointConflict, AtUs: at(monday+1, 8)}},
		{"没有班段时零工时点事件推不出", func(c *heldCase) {
			c.a.EndUs, c.a.WorkUs, c.noPeriods = c.a.StartUs, 0, true
		}, heldCode(wire.PfSeedCalendarUnproven)},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := heldBase()
			tc.spoil(&c)
			got, found := c.run(t)
			if tc.want == nil {
				if found {
					t.Fatalf("不该有问题，得 %+v", got)
				}
				return
			}
			if !found || got != *tc.want {
				t.Fatalf("问题 %+v %v，期望 %+v", got, found, *tc.want)
			}
		})
	}
}
