package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// frameCase 是一处改法与期望的拒绝；code 为 0 表示改后仍合法。
type frameCase struct {
	name    string
	edit    func(*wire.SolveRequest)
	code    wire.RejectCode
	subject uint32
}

func runFrameCases(t *testing.T, cases []frameCase) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := solveFrame()
			c.edit(&req)
			if c.code == 0 {
				mustAdmitFrame(t, req)
				return
			}
			expectFrameRejection(t, req, c.code, c.subject)
		})
	}
}

// TestAdmitFrameWeights：权重只有 (T ≤ 401, 160) 与 ({0, 1}, 0) 两种量化形态。
func TestAdmitFrameWeights(t *testing.T) {
	const bad = wire.RejectInvalidMode
	weights := func(priority, due uint16) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) { r.PriorityWeight, r.DueWeight = priority, due }
	}
	runFrameCases(t, []frameCase{
		{"401/160", weights(401, 160), 0, 0},
		{"0/160", weights(0, 160), 0, 0},
		{"402/160", weights(402, 160), bad, 0},
		{"1/159", weights(1, 159), bad, 0},
		{"1/161", weights(1, 161), bad, 0},
		{"1/0", weights(1, 0), 0, 0},
		{"0/0", weights(0, 0), 0, 0},
		{"2/0", weights(2, 0), bad, 0},
	})
}

// TestAdmitFrameCounts：前道与种子分段按计数铺满，人员资质行恰好每人一行。
func TestAdmitFrameCounts(t *testing.T) {
	const bad = wire.RejectMalformedBody
	runFrameCases(t, []frameCase{
		{"前道少一行", func(r *wire.SolveRequest) { r.SolvePreds = r.SolvePreds[:4] }, bad, 0},
		{"前道多一行", func(r *wire.SolveRequest) { r.SolvePreds = append(r.SolvePreds, wire.SolvePredRow{}) }, bad, 0},
		{"分段计数没有行", func(r *wire.SolveRequest) { r.SolveSeeds[0].SegCount = 1 }, bad, 0},
		{"分段行没有计数", func(r *wire.SolveRequest) {
			r.SolveSeedSegs = []wire.SolveSeedSegRow{{StartUs: 1, EndUs: 2}}
		}, bad, 0},
		{"资质行少一人", func(r *wire.SolveRequest) { r.QualOperators = r.QualOperators[:2] }, bad, 0},
		{"资质行为空", func(r *wire.SolveRequest) { r.QualOperators, r.QualSkills = nil, nil }, bad, 0},
		{"资质行多一人", func(r *wire.SolveRequest) {
			r.QualOperators = append(r.QualOperators, wire.RcOperatorInputRow{})
		}, bad, 0},
	})
}

// TestAdmitFrameWindow：窗口须非空且落在日历可查询范围 [monday 零点, monday+7 零点] 内。
func TestAdmitFrameWindow(t *testing.T) {
	for _, w := range []struct {
		start, end int64
		ok         bool
	}{
		{at(monday, 0), at(monday+7, 0), true},
		{at(monday, 0) - 1, at(monday+3, 0), false},
		{at(monday, 8), at(monday+7, 0) + 1, false},
		{at(monday, 8), at(monday, 8), false},
		{at(monday, 8), at(monday, 8) - 1, false},
		{at(monday, 8), at(monday, 8) + 1, true},
	} {
		req := solveFrame()
		req.WindowStartUs, req.WindowEndExclUs = w.start, w.end
		req.SolveBatches[0].BaseUs, req.SolveBatches[1].BaseUs = w.start, w.start
		if w.ok {
			mustAdmitFrame(t, req)
			continue
		}
		expectFrameRejection(t, req, wire.RejectInvalidWindow, 0)
	}
}

// TestAdmitFrameCalendarAndCatalog：日历与目录的拒绝原样交出。
func TestAdmitFrameCalendarAndCatalog(t *testing.T) {
	runFrameCases(t, []frameCase{
		{"视界越过 40180 日", func(r *wire.SolveRequest) { r.CalLastDay = r.CalFirstDay + 40180 }, wire.RejectInvalidCalendarHorizon, 0},
		{"视界恰为 40179 日", func(r *wire.SolveRequest) { r.CalLastDay = r.CalFirstDay + 40179 }, 0, 0},
		{"设备工种乱序", func(r *wire.SolveRequest) {
			r.QualMachineTypes[1], r.QualMachineTypes[2] = r.QualMachineTypes[2], r.QualMachineTypes[1]
		}, wire.RejectInvalidRcMachineType, 2},
		{"技能人员越界", func(r *wire.SolveRequest) { r.QualSkills[0].OperatorIdx = 3 }, wire.RejectInvalidRcSkill, 0},
	})
}

// TestAdmitFrameAuthorizations：授权表按（设备，人员）严格升序、机人在目录内；目录要的（人员，设备）表与授权秩由它换算。
func TestAdmitFrameAuthorizations(t *testing.T) {
	const bad = wire.RejectInvalidSolveAuthorization
	runFrameCases(t, []frameCase{
		{"设备越界", func(r *wire.SolveRequest) { r.SolveAuthorizations[3].MachineIdx = 3 }, bad, 3},
		{"人员越界", func(r *wire.SolveRequest) { r.SolveAuthorizations[3].OperatorIdx = 3 }, bad, 3},
		{"设备降序", func(r *wire.SolveRequest) {
			r.SolveAuthorizations[1], r.SolveAuthorizations[2] = r.SolveAuthorizations[2], r.SolveAuthorizations[1]
		}, bad, 2},
		{"同设备人员降序", func(r *wire.SolveRequest) {
			r.SolveAuthorizations[0], r.SolveAuthorizations[1] = r.SolveAuthorizations[1], r.SolveAuthorizations[0]
		}, bad, 1},
		{"重复", func(r *wire.SolveRequest) {
			r.SolveAuthorizations = slices.Insert(r.SolveAuthorizations, 1, r.SolveAuthorizations[0])
		}, bad, 1},
		{"空表", func(r *wire.SolveRequest) {
			r.SolveAuthorizations = nil
			r.AutoAssign = false
			r.SolveOps[2].HasMachine, r.SolveOps[2].MachineIdx, r.SolveOps[2].HasOperator = true, 1, true
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx = true, 1
		}, wire.RejectSolveResourceUnavailable, 0},
	})
	f := mustAdmitFrame(t, solveFrame())
	want := []wire.RcAuthorizationInputRow{
		{OperatorIdx: 0, MachineIdx: 0}, {OperatorIdx: 0, MachineIdx: 1}, {OperatorIdx: 1, MachineIdx: 1}, {OperatorIdx: 2, MachineIdx: 0},
	}
	if !slices.Equal(f.authorizations, want) || !slices.Equal(f.authRow, []uint32{0, 2, 3, 1}) {
		t.Fatalf("目录授权 %v、对应行 %v", f.authorizations, f.authRow)
	}
}

func TestAuthRank(t *testing.T) {
	for _, c := range []struct {
		primary bool
		level   wire.SolveSkillLevel
		want    int32
	}{
		{true, wire.SolveSkillExpert, 0}, {true, wire.SolveSkillNormal, 1}, {true, wire.SolveSkillBeginner, 2},
		{false, wire.SolveSkillExpert, 10}, {false, wire.SolveSkillBeginner, 12},
	} {
		if got := authRank(wire.SolveAuthorizationRow{IsPrimary: c.primary, SkillLevel: c.level}); got != c.want {
			t.Fatalf("授权秩 (%v, %v) = %d，应为 %d", c.primary, c.level, got, c.want)
		}
	}
}

func TestAdmitFrameBatchRows(t *testing.T) {
	const bad = wire.RejectInvalidSolveBatch
	runFrameCases(t, []frameCase{
		{"无交期带交期日", func(r *wire.SolveRequest) { r.SolveBatches[1].DueDay = 1 }, bad, 1},
		{"哨兵交期不核日历", func(r *wire.SolveRequest) { r.SolveBatches[0].DueDay = NoDueDay }, 0, 0},
		{"交期排他时刻早于可查询起点", func(r *wire.SolveRequest) { r.SolveBatches[0].DueDay = monday - 2 }, bad, 0},
		{"交期排他时刻恰在可查询起点", func(r *wire.SolveRequest) { r.SolveBatches[0].DueDay = monday - 1 }, 0, 0},
		{"无创建时刻带时刻", func(r *wire.SolveRequest) { r.SolveBatches[0].CreatedAtUs = 1 }, bad, 0},
		{"进度起点早于窗口", func(r *wire.SolveRequest) { r.SolveBatches[1].BaseUs = r.WindowStartUs - 1 }, bad, 1},
		{"进度起点恰为窗口起点", func(r *wire.SolveRequest) { r.SolveBatches[1].BaseUs = r.WindowStartUs }, 0, 0},
		{"底盘完工缺省带时刻", func(r *wire.SolveRequest) {
			r.SolveBatches[0].InChassis, r.SolveBatches[0].BaselineFinishUs = true, 1
		}, bad, 0},
		{"底盘完工不在底盘", func(r *wire.SolveRequest) {
			r.SolveBatches[0].HasBaselineFinish, r.SolveBatches[0].BaselineFinishUs = true, at(monday, 9)
		}, bad, 0},
		{"底盘完工", func(r *wire.SolveRequest) {
			r.SolveBatches[0].InChassis, r.SolveBatches[0].HasBaselineFinish, r.SolveBatches[0].BaselineFinishUs = true, true, at(monday, 9)
		}, 0, 0},
		{"组周期为 0", func(r *wire.SolveRequest) { r.SolveExtGroups[0].TotalUs = 0 }, wire.RejectInvalidSolveExtGroup, 0},
		{"组周期为 1", func(r *wire.SolveRequest) { r.SolveExtGroups[0].TotalUs = 1 }, 0, 0},
		{"组周期恰为上限", func(r *wire.SolveRequest) { r.SolveExtGroups[0].TotalUs = maxExternalWorkUs }, 0, 0},
		{"组周期越过上限", func(r *wire.SolveRequest) { r.SolveExtGroups[0].TotalUs = maxExternalWorkUs + 1 },
			wire.RejectInvalidSolveExtGroup, 0},
	})
}

func TestAdmitFrameOpRows(t *testing.T) {
	const bad = wire.RejectInvalidSolveOp
	runFrameCases(t, []frameCase{
		{"OpID 为 0", func(r *wire.SolveRequest) { r.SolveOps[0].OpID = 0 }, bad, 0},
		{"OpID 为 1", func(r *wire.SolveRequest) { r.SolveOps[0].OpID = 1 }, 0, 0},
		{"OpID 相等", func(r *wire.SolveRequest) { r.SolveOps[2].OpID = 20 }, bad, 2},
		{"OpID 降序", func(r *wire.SolveRequest) { r.SolveOps[2].OpID = 19 }, bad, 2},
		{"批次越界", func(r *wire.SolveRequest) { r.SolveOps[1].BatchIdx = 2 }, bad, 1},
		{"RefRank 越界", func(r *wire.SolveRequest) { r.SolveOps[0].RefRank = 7 }, bad, 0},
		{"RefRank 重复", func(r *wire.SolveRequest) { r.SolveOps[1].RefRank = 6 }, bad, 1},
		{"OrderRank 越界", func(r *wire.SolveRequest) { r.SolveOps[6].OrderRank = 7 }, bad, 6},
		{"OrderRank 重复", func(r *wire.SolveRequest) { r.SolveOps[1].OrderRank = 0 }, bad, 1},
		{"名次序上序号逆序：拒绝右侧的工序 1", func(r *wire.SolveRequest) { r.SolveOps[0].Seq = 9 }, bad, 1},
		{"名次序上批次逆序：拒绝右侧的工序 2", func(r *wire.SolveRequest) {
			r.SolveOps[2].OrderRank, r.SolveOps[3].OrderRank = 3, 2
		}, bad, 2},
		{"同序号按 OpIdx：名次对调时拒绝右侧的工序 1", func(r *wire.SolveRequest) {
			r.SolveOps[2].Seq = 2
			r.SolveOps[1].OrderRank, r.SolveOps[2].OrderRank = 2, 1
		}, bad, 1},
		{"同序号按 OpIdx 排名次", func(r *wire.SolveRequest) { r.SolveOps[2].Seq = 2 }, 0, 0},
		{"序号跳跃不改名次序", func(r *wire.SolveRequest) { r.SolveOps[2].Seq = 100 }, 0, 0},
		{"无工种带工种号", func(r *wire.SolveRequest) { r.SolveOps[1].WorkTypeIdx = 1 }, bad, 1},
		{"无分件带分件号", func(r *wire.SolveRequest) { r.SolveOps[1].PieceIdx = 1 }, bad, 1},
		{"组号越界", func(r *wire.SolveRequest) { r.SolveOps[4].ExtGroupIdx = 1 }, bad, 4},
		{"无组带组号", func(r *wire.SolveRequest) { r.SolveOps[1].ExtGroupIdx = 1 }, bad, 1},
		{"自制带组", func(r *wire.SolveRequest) { r.SolveOps[0].HasExtGroup = true }, bad, 0},
		{"物料日缺省带日", func(r *wire.SolveRequest) { r.SolveOps[0].MaterialDay = 1 }, bad, 0},
		{"物料日", func(r *wire.SolveRequest) { r.SolveOps[0].HasMaterialDay, r.SolveOps[0].MaterialDay = true, monday+1 }, 0, 0},
		{"执行放行缺省带时刻", func(r *wire.SolveRequest) { r.SolveOps[0].ExecReleaseUs = 1 }, bad, 0},
		{"执行放行", func(r *wire.SolveRequest) {
			r.SolveOps[0].HasExecRelease, r.SolveOps[0].ExecReleaseUs = true, at(monday, 9)
		}, 0, 0},
		{"首次实开缺省带时刻", func(r *wire.SolveRequest) { r.SolveOps[1].FirstStartUs = 1 }, bad, 1},
		{"首次实开", func(r *wire.SolveRequest) {
			r.SolveOps[1].HasFirstStart, r.SolveOps[1].FirstStartUs = true, at(monday, 9)
		}, 0, 0},
		{"外协周期为 0", func(r *wire.SolveRequest) { r.SolveOps[1].WorkUs = 0 }, bad, 1},
		{"外协周期为 1", func(r *wire.SolveRequest) { r.SolveOps[1].WorkUs = 1 }, 0, 0},
		{"外协周期恰为上限", func(r *wire.SolveRequest) { r.SolveOps[1].WorkUs = maxExternalWorkUs }, 0, 0},
		{"外协周期越过上限", func(r *wire.SolveRequest) { r.SolveOps[1].WorkUs = maxExternalWorkUs + 1 }, bad, 1},
		{"合并组成员带周期", func(r *wire.SolveRequest) { r.SolveOps[4].WorkUs = 1 }, bad, 4},
		{"外协带设备", func(r *wire.SolveRequest) { r.SolveOps[1].HasMachine = true }, bad, 1},
		{"外协带设备号", func(r *wire.SolveRequest) { r.SolveOps[1].MachineIdx = 1 }, bad, 1},
		{"外协带人员", func(r *wire.SolveRequest) { r.SolveOps[1].HasOperator = true }, bad, 1},
		{"外协带人员号", func(r *wire.SolveRequest) { r.SolveOps[1].OperatorIdx = 1 }, bad, 1},
		{"外协是点候选", func(r *wire.SolveRequest) { r.SolveOps[1].PointEligible = true }, bad, 1},
		{"自制是点候选", func(r *wire.SolveRequest) { r.SolveOps[0].PointEligible = true }, 0, 0},
		{"自制工时为负", func(r *wire.SolveRequest) { r.SolveOps[0].WorkUs = -1 }, bad, 0},
		{"自制零工时", func(r *wire.SolveRequest) { r.SolveOps[0].WorkUs = 0 }, 0, 0},
		{"自制工时恰为上限", func(r *wire.SolveRequest) { r.SolveOps[0].WorkUs = maxInternalWorkUs }, 0, 0},
		{"自制工时越过上限", func(r *wire.SolveRequest) { r.SolveOps[0].WorkUs = maxInternalWorkUs + 1 }, bad, 0},
		{"自制设备越界", func(r *wire.SolveRequest) { r.SolveOps[0].MachineIdx = 3 }, bad, 0},
		{"自制无设备带设备号", func(r *wire.SolveRequest) { r.SolveOps[2].MachineIdx = 1 }, bad, 2},
		{"自制人员越界", func(r *wire.SolveRequest) { r.SolveOps[5].OperatorIdx = 3 }, bad, 5},
		{"自制无人员带人员号", func(r *wire.SolveRequest) { r.SolveOps[2].OperatorIdx = 1 }, bad, 2},
		{"硬底行没有种子", func(r *wire.SolveRequest) { r.SolveSeeds = nil }, bad, 3},
	})
}

// TestAdmitFrameInactiveRows：非活动行（待料、跳过）没有工时与预设机人，外协行不是点候选，自制行照实保留点候选身份。工序 1 是单道
// 外协、工序 4 是合并组成员、工序 6 是跳过的自制。
func TestAdmitFrameInactiveRows(t *testing.T) {
	const bad = wire.RejectInvalidSolveOp
	skip := func(i int, edit func(*wire.SolveOpRow)) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) {
			op := &r.SolveOps[i]
			op.Role, op.WorkUs = wire.SolveOpInactive, 0
			edit(op)
		}
	}
	runFrameCases(t, []frameCase{
		{"跳过的单道外协零工时", skip(1, func(*wire.SolveOpRow) {}), 0, 0},
		{"跳过的单道外协带周期", skip(1, func(op *wire.SolveOpRow) { op.WorkUs = dayUs }), bad, 1},
		{"跳过的单道外协带设备", skip(1, func(op *wire.SolveOpRow) { op.HasMachine = true }), bad, 1},
		{"跳过的单道外协是点候选", skip(1, func(op *wire.SolveOpRow) { op.PointEligible = true }), bad, 1},
		{"跳过的合并组成员", skip(4, func(*wire.SolveOpRow) {}), 0, 0},
		{"跳过的合并组成员带周期", skip(4, func(op *wire.SolveOpRow) { op.WorkUs = 1 }), bad, 4},
		{"跳过的自制零工时", skip(6, func(*wire.SolveOpRow) {}), 0, 0},
		{"跳过的自制带工时", skip(6, func(op *wire.SolveOpRow) { op.WorkUs = hourUs }), bad, 6},
		{"跳过的自制带设备", skip(6, func(op *wire.SolveOpRow) { op.HasMachine = true }), bad, 6},
		{"跳过的自制带设备号", skip(6, func(op *wire.SolveOpRow) { op.MachineIdx = 1 }), bad, 6},
		{"跳过的自制带人员", skip(6, func(op *wire.SolveOpRow) { op.HasOperator = true }), bad, 6},
		{"跳过的自制带人员号", skip(6, func(op *wire.SolveOpRow) { op.OperatorIdx = 1 }), bad, 6},
		{"跳过的自制是点候选", skip(6, func(op *wire.SolveOpRow) { op.PointEligible = true }), 0, 0},
		{"跳过的自制带组", skip(6, func(op *wire.SolveOpRow) { op.HasExtGroup = true }), bad, 6},
	})
}

func TestAdmitFramePreds(t *testing.T) {
	const bad = wire.RejectInvalidSolvePred
	runFrameCases(t, []frameCase{
		{"前道越界", func(r *wire.SolveRequest) { r.SolvePreds[0].PredOpIdx = 7 }, bad, 0},
		{"前道是自己", func(r *wire.SolveRequest) { r.SolvePreds[2].PredOpIdx = 4 }, bad, 2},
		{"前道名次更大", func(r *wire.SolveRequest) { r.SolvePreds[1].PredOpIdx = 5 }, bad, 1},
		{"前道在后面的行但名次更小", func(r *wire.SolveRequest) {
			// 工序 1 的前道改为工序 2，序号与名次对调：OrderRank 序 0, 2, 1。
			r.SolvePreds[0].PredOpIdx, r.SolvePreds[1].PredOpIdx = 2, 0
			r.SolveOps[1].Seq, r.SolveOps[2].Seq = 3, 2
			r.SolveOps[1].OrderRank, r.SolveOps[2].OrderRank = 2, 1
		}, 0, 0},
		{"同工序前道重复", func(r *wire.SolveRequest) {
			r.SolveOps[2].PredCount = 2
			r.SolvePreds = slices.Insert(r.SolvePreds, 2, wire.SolvePredRow{PredOpIdx: 1})
		}, bad, 2},
		{"不同工序同一前道", func(r *wire.SolveRequest) {
			r.SolveOps[2].PredCount = 2
			r.SolvePreds = slices.Insert(r.SolvePreds, 2, wire.SolvePredRow{PredOpIdx: 0})
		}, 0, 0},
	})
}

// internalSeed 把工序 3 改成自制硬底（钉死 (机1,人1) 的一小时），工序 4 退出合并组改为单道外协。
func internalSeed(r *wire.SolveRequest) {
	r.SolveOps[3].External, r.SolveOps[3].HasExtGroup = false, false
	r.SolveOps[3].HasWorkType, r.SolveOps[3].WorkTypeIdx = true, 7
	r.SolveOps[4].HasExtGroup, r.SolveOps[4].WorkUs = false, dayUs
	r.SolveExtGroups = nil
	r.SolveSeeds[0] = wire.SolveSeedRow{OpIdx: 3, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: 1, HasOperator: true,
		OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 9)}
}

// withSegs 把工序 3 的自制种子改成 kind 依据并带分段 segs；执行实绩依据时工序 3 有执行首次实开（种子开工）。
func withSegs(kind wire.SolveSeedKind, segs ...wire.SolveSeedSegRow) func(*wire.SolveRequest) {
	return func(r *wire.SolveRequest) {
		internalSeed(r)
		r.SolveSeeds[0].Kind, r.SolveSeeds[0].SegCount = kind, uint32(len(segs))
		r.SolveSeedSegs = segs
		withActualStart(r, 0)
	}
}

// withActualStart 给执行实绩依据（Completed、Continuation）的第 k 条种子的工序补上执行首次实开（种子开工）。
func withActualStart(r *wire.SolveRequest, k int) {
	if s := &r.SolveSeeds[k]; s.Kind == wire.SolveSeedCompleted || s.Kind == wire.SolveSeedContinuation {
		r.SolveOps[s.OpIdx].HasFirstStart, r.SolveOps[s.OpIdx].FirstStartUs = true, s.StartUs
	}
}

// ownTail 是工序 3 自制种子自身的分段（续占末段）。
var ownTail = wire.SolveSeedSegRow{MachineIdx: 1, OperatorIdx: 1, StartUs: at(monday, 8), EndUs: at(monday, 9)}

func TestAdmitFrameSeedRows(t *testing.T) {
	const bad = wire.RejectInvalidSolveSeed
	const badSeg = wire.RejectInvalidSolveSeedSeg
	history := wire.SolveSeedSegRow{MachineIdx: 0, OperatorIdx: 0, StartUs: at(monday-1, 8), EndUs: at(monday-1, 9)}
	tailWith := func(edit func(*wire.SolveSeedSegRow)) wire.SolveSeedSegRow {
		s := ownTail
		edit(&s)
		return s
	}
	noGroup := func(r *wire.SolveRequest) { r.SolveOps[4].HasExtGroup, r.SolveOps[4].WorkUs = false, dayUs }
	secondGroupSeed := func(startUs, endUs int64) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) {
			r.SolveOps[4].Role = wire.SolveOpHardSeed
			r.SolveSeeds = append(r.SolveSeeds, wire.SolveSeedRow{OpIdx: 4, Kind: wire.SolveSeedGroupDerived, StartUs: startUs, EndUs: endUs})
		}
	}
	runFrameCases(t, []frameCase{
		{"指向待排行", func(r *wire.SolveRequest) { r.SolveSeeds[0].OpIdx = 1 }, bad, 0},
		{"指向跳过行", func(r *wire.SolveRequest) { r.SolveSeeds[0].OpIdx = 6 }, bad, 0},
		{"工序越界", func(r *wire.SolveRequest) { r.SolveSeeds[0].OpIdx = 7 }, bad, 0},
		{"同一工序两个种子", func(r *wire.SolveRequest) { r.SolveSeeds = append(r.SolveSeeds, r.SolveSeeds[0]) }, bad, 1},
		{"外协种子倒置", func(r *wire.SolveRequest) { r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs - 1 }, bad, 0},
		{"外协点种子", func(r *wire.SolveRequest) { r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs }, bad, 0},
		{"外协种子 1µs", func(r *wire.SolveRequest) { r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs + 1 }, 0, 0},
		{"外协种子带设备", func(r *wire.SolveRequest) { r.SolveSeeds[0].HasMachine = true }, bad, 0},
		{"外协种子带设备号", func(r *wire.SolveRequest) { r.SolveSeeds[0].MachineIdx = 1 }, bad, 0},
		{"外协种子带人员", func(r *wire.SolveRequest) { r.SolveSeeds[0].HasOperator = true }, bad, 0},
		{"外协种子带人员号", func(r *wire.SolveRequest) { r.SolveSeeds[0].OperatorIdx = 1 }, bad, 0},
		{"外协实绩种子", func(r *wire.SolveRequest) {
			r.SolveSeeds[0].Kind = wire.SolveSeedCompleted
			withActualStart(r, 0)
		}, 0, 0},
		{"外协实绩种子带分段", func(r *wire.SolveRequest) {
			r.SolveSeeds[0].Kind, r.SolveSeeds[0].SegCount = wire.SolveSeedCompleted, 1
			r.SolveSeedSegs = []wire.SolveSeedSegRow{{StartUs: 1, EndUs: 2}}
			withActualStart(r, 0)
		}, bad, 0},
		{"外协实绩种子缺首次实开", func(r *wire.SolveRequest) { r.SolveSeeds[0].Kind = wire.SolveSeedCompleted }, bad, 0},
		{"外协续占", func(r *wire.SolveRequest) {
			s := &r.SolveSeeds[0]
			s.Kind, s.SegCount = wire.SolveSeedContinuation, 1
			r.SolveSeedSegs = []wire.SolveSeedSegRow{{StartUs: s.StartUs, EndUs: s.EndUs}}
			withActualStart(r, 0)
		}, bad, 0},
		{"实绩缺首次实开", func(r *wire.SolveRequest) {
			withSegs(wire.SolveSeedCompleted, ownTail)(r)
			r.SolveOps[3].HasFirstStart, r.SolveOps[3].FirstStartUs = false, 0
		}, bad, 0},
		{"续占缺首次实开", func(r *wire.SolveRequest) {
			withSegs(wire.SolveSeedContinuation, ownTail)(r)
			r.SolveOps[3].HasFirstStart, r.SolveOps[3].FirstStartUs = false, 0
		}, bad, 0},
		{"钉死带首次实开", func(r *wire.SolveRequest) {
			internalSeed(r)
			r.SolveOps[3].HasFirstStart, r.SolveOps[3].FirstStartUs = true, at(monday, 8)
		}, 0, 0},
		{"组块早于可查询起点", func(r *wire.SolveRequest) { r.SolveSeeds[0].StartUs = at(monday, 0) - 1 }, bad, 0},
		{"组块恰在可查询起点", func(r *wire.SolveRequest) { r.SolveSeeds[0].StartUs = at(monday, 0) }, 0, 0},
		{"组里没有待排成员时组块不核日历", func(r *wire.SolveRequest) { noGroup(r); r.SolveSeeds[0].StartUs = at(monday, 0) - 1 }, 0, 0},
		{"组派生给组成员", func(r *wire.SolveRequest) { r.SolveSeeds[0].Kind = wire.SolveSeedGroupDerived }, 0, 0},
		{"同组种子完工不同", secondGroupSeed(at(monday, 8), at(monday+1, 9)), bad, 1},
		{"同组种子开工不同", secondGroupSeed(at(monday, 9), at(monday+1, 8)), bad, 1},
		{"同组种子起止相同", secondGroupSeed(at(monday, 8), at(monday+1, 8)), 0, 0},
		{"自制种子", internalSeed, 0, 0},
		{"自制组派生", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].Kind = wire.SolveSeedGroupDerived }, bad, 0},
		{"自制点种子", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs }, 0, 0},
		{"自制种子倒置", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs - 1 }, bad, 0},
		{"自制种子缺设备", func(r *wire.SolveRequest) {
			internalSeed(r)
			r.SolveSeeds[0].HasMachine, r.SolveSeeds[0].MachineIdx = false, 0
		}, bad, 0},
		{"自制种子缺人员", func(r *wire.SolveRequest) {
			internalSeed(r)
			r.SolveSeeds[0].HasOperator, r.SolveSeeds[0].OperatorIdx = false, 0
		}, bad, 0},
		{"自制种子设备越界", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].MachineIdx = 3 }, bad, 0},
		{"自制种子设备恰为末台", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].MachineIdx = 2 }, 0, 0},
		{"自制种子人员越界", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].OperatorIdx = 3 }, bad, 0},
		{"自制种子人员恰为末位", func(r *wire.SolveRequest) { internalSeed(r); r.SolveSeeds[0].OperatorIdx = 2 }, 0, 0},
		{"实绩点种子带分段", func(r *wire.SolveRequest) {
			withSegs(wire.SolveSeedCompleted, history)(r)
			r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs
		}, bad, 0},
		{"实绩点种子", func(r *wire.SolveRequest) {
			withSegs(wire.SolveSeedCompleted)(r)
			r.SolveSeeds[0].EndUs = r.SolveSeeds[0].StartUs
		}, 0, 0},
		{"正长实绩没有分段", withSegs(wire.SolveSeedCompleted), bad, 0},
		{"实绩一段", withSegs(wire.SolveSeedCompleted, history), 0, 0},
		{"实绩两段", withSegs(wire.SolveSeedCompleted, history, ownTail), 0, 0},
		{"续占没有分段", withSegs(wire.SolveSeedContinuation), bad, 0},
		{"续占只有尾段", withSegs(wire.SolveSeedContinuation, ownTail), 0, 0},
		{"续占末段是自身", withSegs(wire.SolveSeedContinuation, history, ownTail), 0, 0},
		{"续占末段设备不同", withSegs(wire.SolveSeedContinuation, tailWith(func(s *wire.SolveSeedSegRow) { s.MachineIdx = 0 })), bad, 0},
		{"续占末段人员不同", withSegs(wire.SolveSeedContinuation, tailWith(func(s *wire.SolveSeedSegRow) { s.OperatorIdx = 0 })), bad, 0},
		{"续占末段开工不同", withSegs(wire.SolveSeedContinuation, tailWith(func(s *wire.SolveSeedSegRow) { s.StartUs++ })), bad, 0},
		{"续占末段完工不同", withSegs(wire.SolveSeedContinuation, tailWith(func(s *wire.SolveSeedSegRow) { s.EndUs-- })), bad, 0},
		{"续占首段是自身不够", withSegs(wire.SolveSeedContinuation, ownTail, history), bad, 0},
		{"钉死带分段", withSegs(wire.SolveSeedPinned, ownTail), bad, 0},
		{"不重排时段带分段", withSegs(wire.SolveSeedHoldWindow, ownTail), bad, 0},
		{"分段设备越界", withSegs(wire.SolveSeedCompleted, wire.SolveSeedSegRow{MachineIdx: 3, StartUs: 1, EndUs: 2}), badSeg, 0},
		{"分段人员越界", withSegs(wire.SolveSeedCompleted, wire.SolveSeedSegRow{OperatorIdx: 3, StartUs: 1, EndUs: 2}), badSeg, 0},
		{"分段设备人员恰为末位", withSegs(wire.SolveSeedCompleted,
			wire.SolveSeedSegRow{MachineIdx: 2, OperatorIdx: 2, StartUs: 1, EndUs: 2}), 0, 0},
		{"分段倒置", withSegs(wire.SolveSeedCompleted, wire.SolveSeedSegRow{StartUs: 2, EndUs: 1}), badSeg, 0},
		{"分段零长", withSegs(wire.SolveSeedCompleted, wire.SolveSeedSegRow{StartUs: 2, EndUs: 2}), badSeg, 0},
		{"分段 1µs", withSegs(wire.SolveSeedCompleted, wire.SolveSeedSegRow{StartUs: 2, EndUs: 3}), 0, 0},
	})
}

// chassisFills 把批次 0 放进在用底盘，给工序 0（自制，(机0,人0) 两小时）与工序 1（外协）各一条底盘候选。
func chassisFills(r *wire.SolveRequest) {
	r.SolveBatches[0].InChassis = true
	r.SolveFills = []wire.SolveFillRow{
		{OpIdx: 0, StartUs: at(monday, 8), EndUs: at(monday, 10), HasMachine: true, HasOperator: true},
		{OpIdx: 1, StartUs: at(monday, 10), EndUs: at(monday+1, 10)},
	}
}

// TestAdmitFrameFills：底盘候选的次序与指向，以及按工序现在是否外协核的底盘版本原安排形态（与硬底种子同一口径）：自制候选有目录内
// 的设备与人员、起止不倒置，外协候选没有资源、为正长。候选 0 是自制、候选 1 是外协。指向类反例把候选 1 换成只违反所测那一条的
// 候选：所在批次在底盘里（只测批次时除外）、安排形态合法、组成员取组 0 硬底种子的周期。
func TestAdmitFrameFills(t *testing.T) {
	const bad = wire.RejectInvalidSolveFill
	fills := func(edit func(r *wire.SolveRequest)) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) { chassisFills(r); edit(r) }
	}
	// second 把批次 1 是否在底盘设为 batch1，候选 1 换成 fill。
	second := func(batch1 bool, fill wire.SolveFillRow) func(*wire.SolveRequest) {
		return fills(func(r *wire.SolveRequest) { r.SolveBatches[1].InChassis, r.SolveFills[1] = batch1, fill })
	}
	block, blockEnd := at(monday, 8), at(monday+1, 8)
	runFrameCases(t, []frameCase{
		{"合法", chassisFills, 0, 0},
		{"指向硬底行", second(true, wire.SolveFillRow{OpIdx: 3, StartUs: block, EndUs: blockEnd}), bad, 1},
		{"指向跳过行", second(true, wire.SolveFillRow{
			OpIdx: 6, StartUs: at(monday, 10), EndUs: at(monday, 11), HasMachine: true, HasOperator: true,
		}), bad, 1},
		{"工序越界", fills(func(r *wire.SolveRequest) { r.SolveFills[1].OpIdx = 7 }), bad, 1},
		{"批次不在底盘", second(false, wire.SolveFillRow{OpIdx: 4, StartUs: block, EndUs: blockEnd}), bad, 1},
		{"同一工序两条", second(false, wire.SolveFillRow{
			OpIdx: 0, StartUs: at(monday, 10), EndUs: at(monday, 12), HasMachine: true, HasOperator: true,
		}), bad, 1},
		{"开工降序", fills(func(r *wire.SolveRequest) { r.SolveFills[1].StartUs = at(monday, 8) - 1 }), bad, 1},
		{"开工相同按工序升序", fills(func(r *wire.SolveRequest) { r.SolveFills[1].StartUs = at(monday, 8) }), 0, 0},
		{"开工相同工序降序", fills(func(r *wire.SolveRequest) {
			r.SolveFills[1].StartUs = at(monday, 8)
			r.SolveFills[0], r.SolveFills[1] = r.SolveFills[1], r.SolveFills[0]
		}), bad, 1},
		{"自制倒置", fills(func(r *wire.SolveRequest) { r.SolveFills[0].EndUs = r.SolveFills[0].StartUs - 1 }), bad, 0},
		{"自制点安排", fills(func(r *wire.SolveRequest) { r.SolveFills[0].EndUs = r.SolveFills[0].StartUs }), 0, 0},
		{"自制设备越界", fills(func(r *wire.SolveRequest) { r.SolveFills[0].MachineIdx = 3 }), bad, 0},
		{"自制设备恰为末台", fills(func(r *wire.SolveRequest) { r.SolveFills[0].MachineIdx = 2 }), 0, 0},
		{"自制人员越界", fills(func(r *wire.SolveRequest) { r.SolveFills[0].OperatorIdx = 3 }), bad, 0},
		{"自制人员恰为末位", fills(func(r *wire.SolveRequest) { r.SolveFills[0].OperatorIdx = 2 }), 0, 0},
		{"自制缺设备", fills(func(r *wire.SolveRequest) { r.SolveFills[0].HasMachine = false }), bad, 0},
		{"自制缺人员", fills(func(r *wire.SolveRequest) { r.SolveFills[0].HasOperator = false }), bad, 0},
		{"外协带设备", fills(func(r *wire.SolveRequest) { r.SolveFills[1].HasMachine = true }), bad, 1},
		{"外协带设备号", fills(func(r *wire.SolveRequest) { r.SolveFills[1].MachineIdx = 1 }), bad, 1},
		{"外协带人员", fills(func(r *wire.SolveRequest) { r.SolveFills[1].HasOperator = true }), bad, 1},
		{"外协带人员号", fills(func(r *wire.SolveRequest) { r.SolveFills[1].OperatorIdx = 1 }), bad, 1},
		{"外协零长", fills(func(r *wire.SolveRequest) { r.SolveFills[1].EndUs = r.SolveFills[1].StartUs }), bad, 1},
		{"外协 1µs", fills(func(r *wire.SolveRequest) { r.SolveFills[1].EndUs = r.SolveFills[1].StartUs + 1 }), 0, 0},
	})
}

// groupFills 把批次 1 放进在用底盘，组 0 的硬底种子（工序 3，不重排时段 [monday 08:00, monday+1 08:00)）之外给待排组成员工序 4
// 一条底盘候选 [startUs, endUs)。
func groupFills(startUs, endUs int64) func(*wire.SolveRequest) {
	return func(r *wire.SolveRequest) {
		r.SolveBatches[1].InChassis = true
		r.SolveFills = []wire.SolveFillRow{{OpIdx: 4, StartUs: startUs, EndUs: endUs}}
	}
}

// siblingFills 把工序 3 改成没有种子的待排组 0 成员，给它与工序 4 各一条底盘候选（按 (StartUs, OpIdx) 升序排好）；other 为真时工序 4
// 改进另一个合并外协组 1。
func siblingFills(start3, end3, start4, end4 int64, other bool) func(*wire.SolveRequest) {
	return func(r *wire.SolveRequest) {
		r.SolveBatches[1].InChassis = true
		r.SolveOps[3].Role, r.SolveSeeds = wire.SolveOpPending, nil
		if other {
			r.SolveExtGroups = append(r.SolveExtGroups, wire.SolveExtGroupRow{TotalUs: dayUs})
			r.SolveOps[4].ExtGroupIdx = 1
		}
		r.SolveFills = []wire.SolveFillRow{{OpIdx: 3, StartUs: start3, EndUs: end3}, {OpIdx: 4, StartUs: start4, EndUs: end4}}
		slices.SortFunc(r.SolveFills, func(a, b wire.SolveFillRow) int { return compareFill(&a, &b) })
	}
}

// TestAdmitFrameFillGroupSpans：同一合并外协组的底盘候选与组里的硬底种子、与同组先到的候选起止都相同，不同即拒绝后到的那条候选；
// 不同组各自登记，起止不同照样放行。
func TestAdmitFrameFillGroupSpans(t *testing.T) {
	const bad = wire.RejectInvalidSolveFill
	block, blockEnd := at(monday, 8), at(monday+1, 8)
	later, laterEnd := at(monday+1, 9), at(monday+2, 9)
	runFrameCases(t, []frameCase{
		{"与硬底种子起止相同", groupFills(block, blockEnd), 0, 0},
		{"与硬底种子开工不同", groupFills(block+1, blockEnd), bad, 0},
		{"与硬底种子完工不同", groupFills(block, blockEnd+1), bad, 0},
		{"兄弟候选起止相同", siblingFills(later, laterEnd, later, laterEnd, false), 0, 0},
		{"兄弟候选开工不同", siblingFills(later, laterEnd, later+1, laterEnd, false), bad, 1},
		{"兄弟候选完工不同", siblingFills(later, laterEnd, later, laterEnd+1, false), bad, 1},
		{"异组候选起止不同", siblingFills(later, laterEnd, later+1, laterEnd+1, true), 0, 0},
	})
}

func TestAdmitFrameOutsideAndBackground(t *testing.T) {
	runFrameCases(t, []frameCase{
		{"占用 OpID 为 0", func(r *wire.SolveRequest) { r.SolveOutside[0].OpID = 0 }, wire.RejectInvalidSolveOutside, 0},
		{"占用 OpID 为 1", func(r *wire.SolveRequest) { r.SolveOutside[0].OpID = 1 }, 0, 0},
		{"占用设备越界", func(r *wire.SolveRequest) { r.SolveOutside[0].MachineIdx = 3 }, wire.RejectInvalidSolveOutside, 0},
		{"占用设备恰为末台", func(r *wire.SolveRequest) { r.SolveOutside[0].MachineIdx = 2 }, 0, 0},
		{"占用人员越界", func(r *wire.SolveRequest) { r.SolveOutside[0].OperatorIdx = 3 }, wire.RejectInvalidSolveOutside, 0},
		{"占用人员恰为末位", func(r *wire.SolveRequest) { r.SolveOutside[0].OperatorIdx = 2 }, 0, 0},
		{"占用无工种带工种号", func(r *wire.SolveRequest) { r.SolveOutside[0].WorkTypeIdx = 1 }, wire.RejectInvalidSolveOutside, 0},
		{"占用倒置", func(r *wire.SolveRequest) { r.SolveOutside[0].EndUs = r.SolveOutside[0].StartUs - 1 },
			wire.RejectInvalidSolveOutside, 0},
		{"占用零长", func(r *wire.SolveRequest) { r.SolveOutside[0].EndUs = r.SolveOutside[0].StartUs },
			wire.RejectInvalidSolveOutside, 0},
		{"占用 1µs", func(r *wire.SolveRequest) { r.SolveOutside[0].EndUs = r.SolveOutside[0].StartUs + 1 }, 0, 0},
		{"背景 OpID 为 0", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].OpID = 0 }, wire.RejectInvalidSolveChangeoverBg, 0},
		{"背景 OpID 为 1", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].OpID = 1 }, 0, 0},
		{"背景设备越界", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].MachineIdx = 3 }, wire.RejectInvalidSolveChangeoverBg, 0},
		{"背景设备恰为末台", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].MachineIdx = 2 }, 0, 0},
		{"背景无工种带工种号", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].HasWorkType = false }, wire.RejectInvalidSolveChangeoverBg, 0},
		{"背景零长", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].EndUs = 1 }, wire.RejectInvalidSolveChangeoverBg, 0},
		{"背景 1µs", func(r *wire.SolveRequest) { r.SolveChangeoverBg[0].EndUs = 3 }, 0, 0},
	})
}

func TestAdmitFrameUnproven(t *testing.T) {
	const bad = wire.RejectInvalidSolveUnproven
	rows := func(rs ...wire.SolveUnprovenRow) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) { r.SolveUnproven = rs }
	}
	m2, o2 := wire.SolveUnprovenRow{ResourceIdx: 2}, wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 2}
	runFrameCases(t, []frameCase{
		{"设备在人员前", rows(m2, o2), 0, 0},
		{"人员在设备前", rows(o2, m2), bad, 1},
		{"设备重复", rows(m2, m2), bad, 1},
		{"人员重复", rows(o2, o2), bad, 1},
		{"设备降序", rows(m2, wire.SolveUnprovenRow{ResourceIdx: 1}), bad, 1},
		{"人员升序", rows(wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 1}, o2), wire.RejectSolveResourceUnavailable, 5},
		{"设备越界", rows(wire.SolveUnprovenRow{ResourceIdx: 3}), bad, 0},
		{"人员越界", rows(wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 3}), bad, 0},
	})
	req := solveFrame()
	req.SolveUnproven = []wire.SolveUnprovenRow{m2, o2}
	f := mustAdmitFrame(t, req)
	for r := range ResourceID(6) {
		if want := r == 2 || r == operatorRes(2); f.Unproven(r) != want {
			t.Fatalf("资源 %d 未证 %v", r, f.Unproven(r))
		}
	}
}

// TestAdmitFrameResources 核静态资源：非自动派工须双固定；自制工序须有工种；停用、未证、无授权与无资格的资源不进候选，每道至少一条
// 候选配对；未完工的自制硬底种子不得占用未证资源。
func TestAdmitFrameResources(t *testing.T) {
	const bad = wire.RejectSolveResourceUnavailable
	unproven := func(rs ...wire.SolveUnprovenRow) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) { r.SolveUnproven = rs }
	}
	seedUnproven := func(kind wire.SolveSeedKind, row wire.SolveUnprovenRow) func(*wire.SolveRequest) {
		return func(r *wire.SolveRequest) {
			internalSeed(r)
			r.SolveSeeds[0].Kind = kind
			if kind == wire.SolveSeedCompleted || kind == wire.SolveSeedContinuation {
				r.SolveSeeds[0].SegCount, r.SolveSeedSegs = 1, []wire.SolveSeedSegRow{ownTail}
			}
			withActualStart(r, 0)
			// 种子用 (机1,人1)；工序 5 改为跳过，免得它的候选受未证资源影响。
			deactivate(&r.SolveOps[5])
			r.SolveUnproven = []wire.SolveUnprovenRow{row}
		}
	}
	m1, o1 := wire.SolveUnprovenRow{ResourceIdx: 1}, wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: 1}
	runFrameCases(t, []frameCase{
		{"非自动派工双固定", func(r *wire.SolveRequest) {
			r.AutoAssign = false
			r.SolveOps[2].HasMachine, r.SolveOps[2].MachineIdx, r.SolveOps[2].HasOperator = true, 1, true
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx = true, 1
		}, 0, 0},
		{"非自动派工两侧都没预设", func(r *wire.SolveRequest) {
			r.AutoAssign = false
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx = true, 1
		}, bad, 2},
		{"非自动派工缺设备", func(r *wire.SolveRequest) {
			r.AutoAssign = false
			r.SolveOps[2].HasMachine, r.SolveOps[2].MachineIdx, r.SolveOps[2].HasOperator = true, 1, true
		}, bad, 5},
		{"非自动派工缺人员", func(r *wire.SolveRequest) {
			r.AutoAssign = false
			r.SolveOps[2].HasMachine, r.SolveOps[2].MachineIdx = true, 1
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx = true, 1
		}, bad, 2},
		{"自制没有工种", func(r *wire.SolveRequest) { r.SolveOps[0].HasWorkType, r.SolveOps[0].WorkTypeIdx = false, 0 }, bad, 0},
		{"跳过的自制没有工种", func(r *wire.SolveRequest) { r.SolveOps[6].HasWorkType, r.SolveOps[6].WorkTypeIdx = false, 0 }, 0, 0},
		{"双固定没有授权", func(r *wire.SolveRequest) { r.SolveOps[0].OperatorIdx = 1 }, bad, 0},
		{"双固定设备停用", func(r *wire.SolveRequest) {
			r.SolveOps[0].MachineIdx = 2
			r.SolveAuthorizations = append(r.SolveAuthorizations, wire.SolveAuthorizationRow{MachineIdx: 2, OperatorIdx: 0})
		}, bad, 0},
		{"双固定设备在用", func(r *wire.SolveRequest) {
			r.SolveOps[0].MachineIdx = 2
			r.SolveAuthorizations = append(r.SolveAuthorizations, wire.SolveAuthorizationRow{MachineIdx: 2, OperatorIdx: 0})
			r.CalMachines[2].State = active
		}, 0, 0},
		{"双固定换到有授权的设备", func(r *wire.SolveRequest) { r.SolveOps[0].MachineIdx = 1 }, 0, 0},
		{"双固定人员无工种资格", func(r *wire.SolveRequest) { r.SolveOps[0].OperatorIdx = 2 }, bad, 0},
		{"人员停用", func(r *wire.SolveRequest) { r.CalOperators[1].State = inactive }, bad, 5},
		{"人员技能不含工种", func(r *wire.SolveRequest) {
			r.QualOperators[1].SkillsDeclared = true
			r.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 1, WorkTypeIdx: 7}, {OperatorIdx: 2, WorkTypeIdx: 9}}
		}, bad, 5},
		{"人员技能含工种", func(r *wire.SolveRequest) {
			r.QualOperators[1].SkillsDeclared = true
			r.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 1, WorkTypeIdx: 9}, {OperatorIdx: 2, WorkTypeIdx: 9}}
		}, 0, 0},
		{"设备做不了工种", func(r *wire.SolveRequest) { r.SolveOps[5].WorkTypeIdx = 8 }, bad, 5},
		{"只预设做不了工种的设备", func(r *wire.SolveRequest) {
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx, r.SolveOps[5].HasOperator, r.SolveOps[5].OperatorIdx = true, 0, false, 0
		}, bad, 5},
		{"只预设能做工种的设备", func(r *wire.SolveRequest) {
			r.SolveOps[5].HasMachine, r.SolveOps[5].MachineIdx, r.SolveOps[5].HasOperator, r.SolveOps[5].OperatorIdx = true, 1, false, 0
		}, 0, 0},
		{"自动派工工种没有合格人员", func(r *wire.SolveRequest) {
			r.CalOperators[0].State, r.CalOperators[1].State = inactive, inactive
			r.SolveOps[0].HasMachine, r.SolveOps[0].HasOperator = false, false
			r.SolveOps[5].OperatorIdx = 2
		}, bad, 0},
		{"预设人员未证", unproven(o1), bad, 5},
		{"预设设备未证", unproven(wire.SolveUnprovenRow{ResourceIdx: 0}), bad, 0},
		{"自动派工只剩未证设备", func(r *wire.SolveRequest) {
			deactivate(&r.SolveOps[0])
			deactivate(&r.SolveOps[5])
			r.SolveUnproven = []wire.SolveUnprovenRow{{ResourceIdx: 0}, m1}
		}, bad, 2},
		{"钉死种子设备未证", seedUnproven(wire.SolveSeedPinned, m1), bad, 3},
		{"钉死种子人员未证", seedUnproven(wire.SolveSeedPinned, o1), bad, 3},
		{"续占种子人员未证", seedUnproven(wire.SolveSeedContinuation, o1), bad, 3},
		{"实绩种子用未证资源", seedUnproven(wire.SolveSeedCompleted, o1), 0, 0},
		// 外协种子没有资源（下标恒 0）：机台 0 未证时也不核（工序 0 换到机台 1 以免它的候选受影响）。
		{"外协种子不核资源", func(r *wire.SolveRequest) {
			r.SolveOps[0].MachineIdx = 1
			r.SolveUnproven = []wire.SolveUnprovenRow{{ResourceIdx: 0}}
		}, 0, 0},
	})
}
