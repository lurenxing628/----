package model

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// TestFrameCalendar 核 Frame 经目录取到的日历判定：人员 0 不绑班次，按默认时段 08:00–16:00；机台 1 有一段停机。
func TestFrameCalendar(t *testing.T) {
	f := mustAdmitFrame(t, solveFrame())
	if got := f.WorkingUsBetween(operatorRes(0), false, at(monday, 8), at(monday+1, 10)); got != 10*hourUs {
		t.Fatalf("工作时长 %d", got)
	}
	if got := f.WorkingUsBetween(NoResource, true, at(monday+1, 10), at(monday, 8)); got != -10*hourUs {
		t.Fatalf("倒序工作时长 %d", got)
	}
	if span, hit := f.DowntimeHit(1, at(monday, 9), at(monday, 10)+1); !hit || span.StartUs != at(monday, 10) {
		t.Fatalf("停机命中 %+v %v", span, hit)
	}
	if got := f.Downtimes(1); len(got) != 1 || got[0].EndUs != at(monday, 11) || len(f.Downtimes(0)) != 0 {
		t.Fatalf("停机并集 %+v", got)
	}
}

// lcg 是测试用的确定性伪随机源。
type lcg uint64

func (r *lcg) below(n int) int {
	*r = *r*6364136223846793005 + 1442695040888963407
	return int(uint64(*r>>33) % uint64(n))
}

// enumerateCandidates 直接从请求的原始资源表枚举工序 op 在有效预设下的合格候选，再扣掉排除人员 excluded：设备取预设（没有时取全部
// 设备）里在用、不是可用时刻不明、能做该工种的；人员取有该设备授权（预设人员时只取他）、在用、不是可用时刻不明、有该工种资格（未
// 声明技能视为合格）且不在 excluded 里的，授权秩 = (主授权 ? 0 : 1) × 10 + 技能等级；没有人员的设备不进候选。
func enumerateCandidates(req *wire.SolveRequest, op int, excluded []ResourceID) []MachineCandidate {
	row := &req.SolveOps[op]
	unproven := func(isOperator bool, idx uint32) bool {
		return slices.Contains(req.SolveUnproven, wire.SolveUnprovenRow{IsOperator: isOperator, ResourceIdx: idx})
	}
	var out []MachineCandidate
	for m := range req.MachineCount {
		if row.HasMachine && m != row.MachineIdx || req.CalMachines[m].State != active || unproven(false, m) ||
			!slices.Contains(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: m, WorkTypeIdx: row.WorkTypeIdx}) {
			continue
		}
		mc := MachineCandidate{Machine: ResourceID(m)}
		for _, a := range req.SolveAuthorizations {
			o := a.OperatorIdx
			skilled := !req.QualOperators[o].SkillsDeclared ||
				slices.Contains(req.QualSkills, wire.RcSkillInputRow{OperatorIdx: o, WorkTypeIdx: row.WorkTypeIdx})
			if a.MachineIdx != m || row.HasOperator && o != row.OperatorIdx || req.CalOperators[o].State != active ||
				unproven(true, o) || !skilled || slices.Contains(excluded, operatorRes(o)) {
				continue
			}
			rank := int32(a.SkillLevel)
			if !a.IsPrimary {
				rank += 10
			}
			mc.Operators = append(mc.Operators, RankedOperator{Operator: operatorRes(o), Rank: rank})
		}
		if len(mc.Operators) > 0 {
			out = append(out, mc)
		}
	}
	return out
}

// TestCandidatesPropertiesRandom 用随机授权、设备工种、停用、未证、技能、预设与个人休息日（人员随机从周二起休到日历末日，证明据此
// 给出排除人员）生成大量准入通过的帧，逐工序核：
//   - Candidates 恰是从原始资源表独立枚举、再扣掉本卡证明排除人员的候选（enumerateCandidates，含授权秩）；
//   - 对应需求掩码位置位当且仅当工序的每条候选配对都在静态独占语义下被这台设备或这名容量为 1 的人员挡住（逐 (设备, 人员) 对拍）。
func TestCandidatesPropertiesRandom(t *testing.T) {
	r := lcg(7)
	admitted, checked, blocking, tightened, presetOperator, multiCapDiff := 0, 0, 0, 0, 0, 0
	allCap1 := []wire.CalOperatorRow{{MaxMachines: 1}, {MaxMachines: 1}, {MaxMachines: 1}}
	for range 3000 {
		req := solveFrame()
		req.QualMachineTypes, req.SolveAuthorizations, req.SolveUnproven = nil, nil, nil
		for m := range uint32(3) {
			for _, typ := range []uint32{7, 9} {
				if r.below(3) > 0 {
					req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: m, WorkTypeIdx: typ})
				}
			}
			req.CalMachines[m].State = []wire.CalResourceState{active, active, active, inactive}[r.below(4)]
			for o := range uint32(3) {
				if r.below(3) > 0 {
					req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{
						MachineIdx: m, OperatorIdx: o, IsPrimary: r.below(2) == 0, SkillLevel: wire.SolveSkillLevel(r.below(3)),
					})
				}
			}
		}
		for _, row := range []wire.SolveUnprovenRow{{ResourceIdx: 2}, {IsOperator: true, ResourceIdx: 2}} {
			if r.below(5) == 0 {
				req.SolveUnproven = append(req.SolveUnproven, row)
			}
		}
		req.QualOperators[2].SkillsDeclared = r.below(2) == 0
		for o := range uint32(3) {
			req.CalOperators[o].MaxMachines = uint8(1 + r.below(3))
			if r.below(3) == 0 {
				req.CalPersonalDays = append(req.CalPersonalDays, proveHoliday(o, monday+1, req.CalLastDay)...)
			}
		}
		for _, i := range []int{2, 5} {
			op := &req.SolveOps[i]
			op.WorkTypeIdx = []uint32{7, 9}[r.below(2)]
			op.HasMachine, op.MachineIdx = r.below(3) == 0, 0
			if op.HasMachine {
				op.MachineIdx = uint32(r.below(3))
			}
			op.HasOperator, op.OperatorIdx = r.below(3) == 0, 0
			if op.HasOperator {
				op.OperatorIdx = uint32(r.below(3))
			}
		}
		f, _, ok := AdmitFrame(&req)
		if !ok {
			continue
		}
		admitted++
		c := f.Card(CardSpec{})
		ops := pendingInternalOps(&c, &req)
		masks := demandMaskTable(&c, ops...)
		for _, op := range ops {
			cands := c.Candidates(int(op))
			if want := enumerateCandidates(&req, int(op), c.proof.exhausted[op]); !slices.EqualFunc(cands, want, equalCandidate) {
				t.Fatalf("工序 %d：候选 %+v，按原始资源表应为 %+v", op, cands, want)
			}
			if len(c.proof.exhausted[op]) > 0 {
				tightened++
			}
			if op != 0 && req.SolveOps[op].HasOperator {
				presetOperator++
			}
			for m := range ResourceID(3) {
				for o := operatorRes(0); o <= operatorRes(2); o++ {
					want := allPairsHit(cands, m, o, req.MachineCount, req.CalOperators)
					if got := masks[m][o]&(1<<op) != 0; got != want {
						t.Fatalf("工序 %d 候选 %+v：需求掩码(%d,%d)=%v，枚举为 %v", op, cands, m, o, got, want)
					}
					checked++
					if want {
						blocking++
					} else if allPairsHit(cands, m, o, req.MachineCount, allCap1) {
						multiCapDiff++
					}
				}
			}
		}
	}
	if admitted < 300 || tightened < 100 || presetOperator < 150 || blocking == 0 || blocking == checked || multiCapDiff == 0 {
		t.Fatalf("对拍覆盖不足：准入 %d 帧（排除人员 %d 次，预设人员 %d 次），判定 %d 次，其中挡住 %d 次，多机独占差异 %d 次",
			admitted, tightened, presetOperator, checked, blocking, multiCapDiff)
	}
}
