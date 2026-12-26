package search

import (
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 有底盘样例的请求构造件，与经真实准入、卡派生的单项测试：急单争用资源、切点保留集、对底盘原安排的扰动。

// chassisFill 是一条底盘候选：工序 op 原在设备 m、人员 o 上的 [startH, endH)（距 09-09 00:00 的小时）。
func chassisFill(op, m, o uint32, startH, endH int64) wire.SolveFillRow {
	return wire.SolveFillRow{
		OpIdx: op, StartUs: dayBase + startH*hourUs, EndUs: dayBase + endH*hourUs,
		HasMachine: true, MachineIdx: m, HasOperator: true, OperatorIdx: o,
	}
}

// chassisExtFill 是一条外协底盘候选：工序 op 原在 [startH, endH)，外协原安排不占本厂资源。
func chassisExtFill(op uint32, startH, endH int64) wire.SolveFillRow {
	return wire.SolveFillRow{OpIdx: op, StartUs: dayBase + startH*hourUs, EndUs: dayBase + endH*hourUs}
}

// chassisOp 是一道串行自制工序：工种 work、工时 hours 小时。
type chassisOp struct {
	work  uint32
	hours int64
}

// chassisBatch 是一个批次：优先级、交期日（相对 09-09 的天数）、是否在在用底盘里与它的串行自制工序。
type chassisBatch struct {
	priority  wire.SolvePriority
	dueDay    int32
	inChassis bool
	ops       []chassisOp
}

// chassisRequest 在 scenarioRequest 的日历、资源与授权上铺 batches（工序按批次连续编号，批内串行）与底盘候选 fills。
func chassisRequest(batches []chassisBatch, fills ...wire.SolveFillRow) wire.SolveRequest {
	req := scenarioRequest(0, 0)
	for b, cb := range batches {
		req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{
			Priority: cb.priority, HasDueDay: true, DueDay: day0 + cb.dueDay, BaseUs: dayBase + 8*hourUs, InChassis: cb.inChassis,
		})
		for k, op := range cb.ops {
			i := uint32(len(req.SolveOps))
			row := wire.SolveOpRow{
				BatchIdx: uint32(b), OpID: int64(10 * (i + 1)), Seq: int64(k + 1), RefRank: i, OrderRank: i, Role: wire.SolveOpPending,
				HasWorkType: true, WorkTypeIdx: op.work, WorkUs: op.hours * hourUs,
			}
			if k > 0 {
				row.PredCount = 1
				req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: i - 1})
			}
			req.SolveOps = append(req.SolveOps, row)
		}
	}
	req.SolveFills = fills
	return req
}

// withResources 把请求的资源换成 len(types) 台机台（types[m] 是机台 m 能做的工种，升序）与 operators 名人员，授权是 auths 里的
// (机台, 人员) 对（须按机台、人员升序；同号为主授权且熟练，其余普通）。日历都在用、无班次。
func withResources(req *wire.SolveRequest, types [][]uint32, operators uint32, auths [][2]uint32) {
	req.MachineCount, req.OperatorCount = uint32(len(types)), operators
	req.CalMachines = make([]wire.CalMachineRow, len(types))
	for m := range req.CalMachines {
		req.CalMachines[m].State = wire.CalResourceActive
	}
	req.CalOperators = make([]wire.CalOperatorRow, operators)
	for o := range req.CalOperators {
		req.CalOperators[o] = wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1}
	}
	req.QualOperators = make([]wire.RcOperatorInputRow, operators)
	req.QualMachineTypes = nil
	for m, ts := range types {
		for _, w := range ts {
			req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: uint32(m), WorkTypeIdx: w})
		}
	}
	req.SolveAuthorizations = nil
	for _, a := range auths {
		row := wire.SolveAuthorizationRow{MachineIdx: a[0], OperatorIdx: a[1], IsPrimary: a[0] == a[1], SkillLevel: wire.SolveSkillNormal}
		if row.IsPrimary {
			row.SkillLevel = wire.SolveSkillExpert
		}
		req.SolveAuthorizations = append(req.SolveAuthorizations, row)
	}
}

// chassisSolver 准入请求并建求解状态与只含硬底卡的派生账。
func chassisSolver(t *testing.T, req wire.SolveRequest) (solver, chassisRun) {
	t.Helper()
	f, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("样例被准入拒绝: code=%d subject=%d", rejection.Code, rejection.SubjectIdx)
	}
	s := newSolver(f, func(wire.SolveProgress) {})
	r := chassisRun{del: newDelivery(&s.frame)}
	r.derive(&s.frame, nil)
	return s, r
}

// TestRushCompetition 核急单争用资源与争用开工时刻。
// 四台机台：0 做工种 0、1 与 3 都做、2 做工种 1；人员 k 授权机台 k，人员 3 另授权机台 1，人员 0 另授权机台 3。急单批次 0 的工序：0 是
// 硬底（机台 2/人员 2），1 预设机台 0（并入机台 0 上的合格人员 0），2 预设人员 1（并入他的授权设备机台 1，不并入机台 1 上的人员 3），
// 3 待料未排（工种 0，计入就会并入机台 3）。
// 争用的底盘候选：设备或人员是争用资源，或本身属急单批次；外协候选不占资源；同一开工时刻只计一次。底盘是正式采用过的原安排：各批
// 串行工序依次排开（急单工序 1、2 在硬底之后），人员都授权所在机台、机台能做该工种，同一资源上互不重叠。
func TestRushCompetition(t *testing.T) {
	normal, critical := wire.SolvePriorityNormal, wire.SolvePriorityCritical
	req := chassisRequest([]chassisBatch{
		{critical, 3, true, []chassisOp{{1, 1}, {0, 1}, {1, 1}, {0, 1}}},
		{normal, 3, true, []chassisOp{{0, 1}, {0, 1}, {0, 1}, {0, 1}, {1, 1}}},
	},
		chassisFill(4, 3, 3, 8, 9),   // 0：机台 3/人员 3，不争用
		chassisFill(5, 3, 0, 9, 10),  // 1：人员 0 争用
		chassisFill(1, 0, 0, 10, 11), // 2：属急单批次（原安排也在争用的机台 0/人员 0 上），与候选 3 同时开工
		chassisFill(6, 1, 3, 10, 11), // 3：机台 1 争用
		chassisExtFill(7, 11, 12),    // 4：外协，不占资源
		chassisFill(2, 3, 3, 12, 13), // 5：只因属急单批次而争用
		chassisFill(8, 1, 3, 13, 14), // 6：机台 1 争用
	)
	withResources(&req, [][]uint32{{0}, {0, 1}, {1}, {0, 1}}, 4, [][2]uint32{{0, 0}, {1, 1}, {1, 3}, {2, 2}, {3, 0}, {3, 3}})
	ops := req.SolveOps
	ops[0].Role, ops[0].HasMachine, ops[0].MachineIdx, ops[0].HasOperator, ops[0].OperatorIdx = wire.SolveOpHardSeed, true, 2, true, 2
	req.SolveSeeds = []wire.SolveSeedRow{{
		OpIdx: 0, Kind: wire.SolveSeedPinned, HasMachine: true, MachineIdx: 2, HasOperator: true, OperatorIdx: 2,
		StartUs: dayBase + 8*hourUs, EndUs: dayBase + 9*hourUs,
	}}
	ops[1].HasMachine, ops[1].MachineIdx = true, 0
	ops[2].HasOperator, ops[2].OperatorIdx = true, 1
	ops[3].Role, ops[3].WorkUs = wire.SolveOpInactive, 0
	ops[7].External, ops[7].HasWorkType, ops[7].WorkTypeIdx = true, false, 0
	s, r := chassisSolver(t, req)
	var used []string
	resources := s.rushResources(&r, r.del.isRush)
	for id, u := range resources {
		if u {
			used = append(used, resourceName(id))
		}
	}
	if want := []string{"m0", "m1", "m2", "o0", "o1", "o2"}; !slices.Equal(used, want) {
		t.Errorf("急单争用资源 = %v，期望 %v", used, want)
	}
	all := []uint32{0, 1, 2, 3, 4, 5, 6}
	want := []int64{dayBase + 13*hourUs, dayBase + 12*hourUs, dayBase + 10*hourUs, dayBase + 9*hourUs}
	if got := s.competingStarts(s.competingFills(all, r.del.isRush, resources)); !slices.Equal(got, want) {
		t.Errorf("争用开工时刻 = %v，期望 %v", got, want)
	}
}

// TestRushCompetitionSinglePool 核删掉 hardResourcePool 后的单池急单争用口径（B3）：
//   - 零合格人员的机台（m1 做工种 0/1，其上唯一授权人员 o1 只会工种 1）不进入工种 0 急单的候选，不误标为争用；
//   - 急单硬底种子按真实分段占用 CardSeedOccupancies 标记（含多分段 Completed 的各段真实机人，不读工种池），零长点待排/点种子不标资源；
//   - 其他批次按资源争用命中时排除零长点底盘候选，急单自身点底盘候选仍保留命中。
func TestRushCompetitionSinglePool(t *testing.T) {
	h := func(x int64) int64 { return dayBase + x*hourUs }
	t.Run("zeroQualifiedMachineExcluded", func(t *testing.T) {
		req := chassisRequest([]chassisBatch{
			{wire.SolvePriorityCritical, 3, false, []chassisOp{{0, 1}}},
			{wire.SolvePriorityNormal, 3, true, []chassisOp{{1, 1}}},
		}, chassisFill(1, 1, 1, 8, 9))
		withResources(&req, [][]uint32{{0}, {0, 1}}, 2, [][2]uint32{{0, 0}, {1, 1}})
		req.QualOperators[1].SkillsDeclared = true
		req.QualSkills = []wire.RcSkillInputRow{{OperatorIdx: 1, WorkTypeIdx: 1}}
		s, r := chassisSolver(t, req)
		res := s.rushResources(&r, r.del.isRush)
		var used []string
		for id, u := range res {
			if u {
				used = append(used, [...]string{"m0", "m1", "o0", "o1"}[id])
			}
		}
		if want := []string{"m0", "o0"}; !slices.Equal(used, want) {
			t.Fatalf("急单争用资源 = %v，期望 %v（不应误标零合格人员机台 m1）", used, want)
		}
		if pool := s.competingFills([]uint32{0}, r.del.isRush, res); len(pool) != 0 {
			t.Fatalf("使用 m1/o1 的底盘候选不应被误入争用池：%v", pool)
		}
	})

	t.Run("seedOccupanciesAndZeroPointFilter", func(t *testing.T) {
		req := chassisRequest([]chassisBatch{
			{wire.SolvePriorityCritical, 3, true, []chassisOp{{0, 0}, {0, 0}}},
			{wire.SolvePriorityNormal, 3, true, []chassisOp{{0, 0}, {0, 1}}},
		},
			chassisFill(1, 3, 3, 8, 8),   // 0：急单自身零长点底盘候选（仍应命中）
			chassisFill(2, 0, 0, 9, 9),   // 1：他批零长点底盘候选，落在争用资源 m0/o0 上（应排除）
			chassisFill(3, 1, 2, 10, 11), // 2：他批正长底盘候选，命中分段实占 m1/o2
		)
		withResources(&req, [][]uint32{{0}, {0}, {0}, {0}}, 4, [][2]uint32{{0, 0}, {1, 2}, {2, 1}, {3, 3}})
		// 急单工序 0 是两段 Completed 实绩（[6,7) m0/o0 + [7,8) m1/o2），工序 1 是零工时待排点工序。
		op0 := &req.SolveOps[0]
		op0.Role = wire.SolveOpHardSeed
		op0.HasFirstStart, op0.FirstStartUs = true, h(6)
		req.SolveSeeds = []wire.SolveSeedRow{{
			OpIdx: 0, Kind: wire.SolveSeedCompleted, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0,
			StartUs: h(6), EndUs: h(8), SegCount: 2,
		}}
		req.SolveSeedSegs = []wire.SolveSeedSegRow{
			{MachineIdx: 0, OperatorIdx: 0, StartUs: h(6), EndUs: h(7)},
			{MachineIdx: 1, OperatorIdx: 2, StartUs: h(7), EndUs: h(8)},
		}
		s, r := chassisSolver(t, req)
		res := s.rushResources(&r, r.del.isRush)
		var used []string
		for id, u := range res {
			if u {
				used = append(used, resourceName(id))
			}
		}
		if want := []string{"m0", "m1", "o0", "o2"}; !slices.Equal(used, want) {
			t.Fatalf("急单争用资源 = %v，期望 %v（仅按真实分段占用，不标零工时待排与工种池外资源）", used, want)
		}
		if pool := s.competingFills([]uint32{0, 1, 2}, r.del.isRush, res); !slices.Equal(pool, []uint32{0, 2}) {
			t.Fatalf("争用底盘候选 = %v，期望 [0 2]（保留急单自身点候选，排除他批点候选）", pool)
		}
	})
}

// resourceName 是四机四人样例里 ResourceID 的可读名（机台在前、人员在后）。
func resourceName(id int) string {
	return [...]string{"m0", "m1", "m2", "m3", "o0", "o1", "o2", "o3"}[id]
}

// TestCutFills 核切点保留集：规格 0 全保留、末规格全释放；中间第 k 个释放原开工不早于第 k 个争用时刻（降序）的候选，与它是否争用
// 无关；开工早于争用时刻的候选照样保留。
func TestCutFills(t *testing.T) {
	normal := wire.SolvePriorityNormal
	s, _ := chassisSolver(t, chassisRequest([]chassisBatch{
		{normal, 3, true, opsOf(2)}, {normal, 3, true, opsOf(2)},
	}, chassisFill(0, 0, 0, 8, 9), chassisFill(1, 0, 0, 9, 10), chassisFill(2, 1, 1, 10, 11), chassisFill(3, 1, 1, 12, 13)))
	fills := []uint32{0, 1, 2, 3}
	starts := []int64{dayBase + 12*hourUs, dayBase + 10*hourUs}
	want := [][]uint32{{0, 1, 2, 3}, {0, 1, 2}, {0, 1}, nil}
	for k, w := range want {
		if got := s.cutFills(fills, fills, starts, k); !slices.Equal(got, w) {
			t.Errorf("规格 %d：保留 %v，期望 %v", k, got, w)
		}
	}
}

// TestDisruption 核 B 卡对底盘原安排的扰动：保留的候选不算；其余候选没原样（原时段、原设备人员）排回的都算挪动（含未排出）；后移
// 只累计完工晚于原完工的部分。
func TestDisruption(t *testing.T) {
	normal := wire.SolvePriorityNormal
	s, r := chassisSolver(t, chassisRequest([]chassisBatch{
		{normal, 3, true, opsOf(5)}, {normal, 3, false, opsOf(1)},
	}, chassisFill(0, 0, 0, 8, 9), chassisFill(1, 0, 0, 9, 10), chassisFill(2, 0, 0, 10, 11), chassisFill(3, 0, 0, 11, 12),
		chassisFill(4, 0, 0, 12, 13)))
	card := &r.cards[r.derive(&s.frame, []uint32{0})]
	m0, o0 := s.frame.FillResources(0)
	h := func(x int64) int64 { return dayBase + x*hourUs }
	results := []wire.SolveResultRow{
		card.BuildSolveResultRow(1, m0, o0, h(9), h(10)),   // 候选 1 原样排回
		card.BuildSolveResultRow(2, m0+1, o0, h(9), h(10)), // 候选 2 换机台且提前：挪动、不后移
		card.BuildSolveResultRow(3, m0, o0, h(13), h(14)),  // 候选 3 后移 2 小时
		card.BuildSolveResultRow(5, m0, o0, h(8), h(9)),    // 新批次工序，不是底盘候选
	} // 候选 4 未排出
	if moved, shift := s.disruption(card, results); moved != 3 || shift != 2*hourUs {
		t.Errorf("扰动 = (%d, %d)，期望 (3, %d)", moved, shift, 2*hourUs)
	}
}
