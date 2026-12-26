package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// candidateOps 是 solveFrame 里的待排自制工序（工序 0、2、5）。
var candidateOps = [...]uint32{0, 2, 5}

// candidateFrame 由种子在 solveFrame 上随机扰动出一帧合法求解帧：设备工种、设备在用态、人机授权（主副与技能等级）、可用时刻不明的
// 设备与人员、技能声明与技能行（同宿主只给声明了技能的人员写技能行）、人员从某日起休到日历末日，以及三道待排自制工序的工种与预设。
// 每道待排自制工序先抽一对见证设备与人员，扰动后再把见证对补成合格配对（设备在用、能做该工种、有授权、两侧可用时刻已证、人员有
// 该工种资格），预设只取见证对上的设备或人员；补齐只增加资格、不撤销任何资格，于是每道待排自制工序都至少有见证对这一条候选，帧必
// 过准入。各表按准入要求的升序写出。
func candidateFrame(seed uint64) wire.SolveRequest {
	r := lcg(seed)
	types := [...]uint32{7, 9}
	type auth struct {
		present, primary bool
		level            wire.SolveSkillLevel
	}
	var does [3][2]bool
	var auths [3][3]auth
	var skills [3][2]bool
	var unprovenMachine, unprovenOperator, declared [3]bool
	states := [3]wire.CalResourceState{}
	for m := range 3 {
		states[m] = []wire.CalResourceState{active, active, active, inactive}[r.below(4)]
		unprovenMachine[m] = r.below(5) == 0
		for t := range types {
			does[m][t] = r.below(3) > 0
		}
		for o := range 3 {
			auths[m][o] = auth{present: r.below(3) > 0, primary: r.below(2) == 0, level: wire.SolveSkillLevel(r.below(3))}
		}
	}
	for o := range 3 {
		unprovenOperator[o], declared[o] = r.below(5) == 0, r.below(2) == 0
		for t := range types {
			skills[o][t] = r.below(2) == 0
		}
	}
	req := solveFrame()
	// 工序 3 的不重排时段种子出自上一版在用底盘，从排产起点开始：批次 1 是在用底盘批次，进度起点就是排产起点。
	req.SolveBatches[1].InChassis, req.SolveBatches[1].BaseUs = true, req.WindowStartUs
	for _, i := range candidateOps {
		t := r.below(len(types))
		wm, wo := r.below(3), r.below(3)
		does[wm][t], states[wm], unprovenMachine[wm], unprovenOperator[wo] = true, active, false, false
		auths[wm][wo].present = true
		if declared[wo] {
			skills[wo][t] = true
		}
		op := &req.SolveOps[i]
		op.WorkTypeIdx = types[t]
		op.HasMachine, op.MachineIdx = r.below(3) == 0, 0
		if op.HasMachine {
			op.MachineIdx = uint32(wm)
		}
		op.HasOperator, op.OperatorIdx = r.below(3) == 0, 0
		if op.HasOperator {
			op.OperatorIdx = uint32(wo)
		}
	}
	req.QualMachineTypes, req.SolveAuthorizations, req.SolveUnproven, req.QualSkills = nil, nil, nil, nil
	for m := range uint32(3) {
		req.CalMachines[m].State = states[m]
		for t, typ := range types {
			if does[m][t] {
				req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: m, WorkTypeIdx: typ})
			}
		}
		for o := range uint32(3) {
			if a := auths[m][o]; a.present {
				req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{
					MachineIdx: m, OperatorIdx: o, IsPrimary: a.primary, SkillLevel: a.level,
				})
			}
		}
		if unprovenMachine[m] {
			req.SolveUnproven = append(req.SolveUnproven, wire.SolveUnprovenRow{ResourceIdx: m})
		}
	}
	for o := range uint32(3) {
		req.CalOperators[o].MaxMachines = []uint8{1, 2, 3, uint8(1 + r.below(calendar.MaxOperatorMachines))}[r.below(4)]
		if unprovenOperator[o] {
			req.SolveUnproven = append(req.SolveUnproven, wire.SolveUnprovenRow{IsOperator: true, ResourceIdx: o})
		}
		req.QualOperators[o].SkillsDeclared = declared[o]
		for t, typ := range types {
			if declared[o] && skills[o][t] {
				req.QualSkills = append(req.QualSkills, wire.RcSkillInputRow{OperatorIdx: o, WorkTypeIdx: typ})
			}
		}
		if r.below(3) == 0 {
			req.CalPersonalDays = append(req.CalPersonalDays, proveHoliday(o, monday+[...]int32{0, 1, 3}[r.below(3)], req.CalLastDay)...)
		}
	}
	return req
}

// pendingInternalOps 从本卡实际未被预隔离的待排工序中筛出自制工序。
func pendingInternalOps(c *CardEnv, req *wire.SolveRequest) []uint32 {
	var ops []uint32
	for _, op := range c.Pending() {
		if !req.SolveOps[op].External {
			ops = append(ops, op)
		}
	}
	return ops
}

func checkCandidateFrame(t testing.TB, seed uint64) int {
	t.Helper()
	req := candidateFrame(seed)
	frame, rejection, ok := AdmitFrame(&req)
	if !ok {
		t.Fatalf("种子 %d 的合法求解帧被拒 %+v：%+v", seed, rejection, req)
	}
	c := frame.Card(CardSpec{})
	ops := pendingInternalOps(&c, &req)
	masks := demandMaskTable(&c, ops...)
	allCap1 := []wire.CalOperatorRow{{MaxMachines: 1}, {MaxMachines: 1}, {MaxMachines: 1}}
	multiCapDiff := 0
	for _, op := range ops {
		cands := c.Candidates(int(op))
		if len(cands) == 0 {
			t.Fatalf("种子 %d：待排自制工序 %d 没有候选", seed, op)
		}
		if want := enumerateCandidates(&req, int(op), c.proof.exhausted[op]); !slices.EqualFunc(cands, want, equalCandidate) {
			t.Fatalf("种子 %d 工序 %d：候选 %+v，按原始资源表应为 %+v", seed, op, cands, want)
		}
		for m := range ResourceID(3) {
			for o := operatorRes(0); o <= operatorRes(2); o++ {
				want := allPairsHit(cands, m, o, req.MachineCount, req.CalOperators)
				if got := masks[m][o]&(1<<op) != 0; got != want {
					t.Fatalf("种子 %d 工序 %d 候选 %+v：需求掩码(%d,%d)=%v，枚举为 %v", seed, op, cands, m, o, got, want)
				}
				if !want && allPairsHit(cands, m, o, req.MachineCount, allCap1) {
					multiCapDiff++
				}
			}
		}
	}
	return multiCapDiff
}

// modelCandidateFuzzSeeds 合计覆盖预设与不预设组合、停用与未证资源、技能声明、证明排除人员与预隔离，以及 K=1 与 K>1 静态独占掩码差异（含 offMachine 精确配对与 firstOperator 两条路径）。
var modelCandidateFuzzSeeds = []uint64{5, 60, 31, 7, 63, 14}

// FuzzAdmitFrameCandidates：任意种子扰动出的合法求解帧都过准入；硬底卡上每道未预隔离的待排自制工序至少有一条候选，候选恰是从原始资源表独立
// 枚举、再扣掉本卡证明排除人员的结果（enumerateCandidates，含授权秩），且需求掩码在全部 (设备, 人员) 上与逐对枚举（按人员容量静态独占语义）一致。
func FuzzAdmitFrameCandidates(f *testing.F) {
	for _, seed := range modelCandidateFuzzSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed uint64) {
		checkCandidateFrame(t, seed)
	})
}

// TestModelCandidateFuzzSeedsCover 独立核对 FuzzAdmitFrameCandidates 固定种子语料命中 K=1 vs K>1 静态独占掩码差异。
func TestModelCandidateFuzzSeedsCover(t *testing.T) {
	multiCapDiff := 0
	for _, seed := range modelCandidateFuzzSeeds {
		multiCapDiff += checkCandidateFrame(t, seed)
	}
	if multiCapDiff == 0 {
		t.Fatalf("固定语料未命中 K=1 vs K>1 静态独占掩码差异")
	}
}
