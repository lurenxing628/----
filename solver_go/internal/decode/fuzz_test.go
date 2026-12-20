package decode

import (
	"reflect"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// withAnchorChain 在请求末尾追加一个专用批次（普通优先级、无交期、从排产起点开始）：一台只做新工种的设备、一名只授权在它上面的
// 人员，批内两道双预设在这一对上的半小时自制工序，后道以前道为前道。其余工序的候选、预设、种子、底盘、范围外占用与停机都不涉及
// 这一对，于是两道在任何决策下都从周一 08:00 起首尾相接排出。交出两道的工序行。
func withAnchorChain(req *wire.SolveRequest) (first, second uint32) {
	m, p := req.MachineCount, req.OperatorCount
	typ := uint32(0)
	for _, row := range req.QualMachineTypes {
		typ = max(typ, row.WorkTypeIdx+1)
	}
	req.MachineCount, req.OperatorCount = m+1, p+1
	req.CalMachines = append(req.CalMachines, wire.CalMachineRow{State: wire.CalResourceActive})
	req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 1})
	req.QualOperators = append(req.QualOperators, wire.RcOperatorInputRow{})
	req.QualMachineTypes = append(req.QualMachineTypes, wire.RcMachineTypeInputRow{MachineIdx: m, WorkTypeIdx: typ})
	req.SolveAuthorizations = append(req.SolveAuthorizations, wire.SolveAuthorizationRow{
		MachineIdx: m, OperatorIdx: p, IsPrimary: true, SkillLevel: wire.SolveSkillNormal,
	})
	b := uint32(len(req.SolveBatches))
	req.SolveBatches = append(req.SolveBatches, wire.SolveBatchRow{Priority: wire.SolvePriorityNormal, BaseUs: req.WindowStartUs})
	n := uint32(len(req.SolveOps))
	lastID := req.SolveOps[n-1].OpID
	for k := range uint32(2) {
		op := fixed(internalOp(b, lastID+10*int64(k+1), int64(k+1), typ, gridUs), m, p)
		op.RefRank, op.OrderRank, op.PredCount = n+k, n+k, k
		req.SolveOps = append(req.SolveOps, op)
	}
	req.SolvePreds = append(req.SolvePreds, wire.SolvePredRow{PredOpIdx: n})
	return n, n + 1
}

// FuzzDecodeInvariants：任意种子由 randomRequest 生成合法请求、追加锚定链后过准入，在硬底卡上按两次随机决策（randomDecision：
// 批次序或 SGS、SLACK/CR/ATC、显式批次序、图优先秩与钉选）各用两个独立 Workspace 解码，核：
//   - 两次解码逐字段相同；
//   - checkOutcome 的全部性质（正长自制结果与固定安排占用含历史分段、范围外占用、停机及其他结果在设备与人员上都不重叠等）；
//   - 已排直接前后道不倒序（checkScheduledOrder，含建组块的合并外协组首个成员），排出的合并外协组成员同起止（sharedGroupWindows）；
//   - 自制结果按所选人员日历从开工有界推进工时（含本卡固定后道截止）恰好得到同一开工与完工。
//
// 锚定链的两道在每趟都排出，于是每趟至少核两条正长自制结果与一对前后道。种子语料 decodeFuzzSeeds 的覆盖面由
// [TestDecodeFuzzSeedsCover] 核。
func FuzzDecodeInvariants(f *testing.F) {
	for _, seed := range decodeFuzzSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, seed uint64) {
		checkDecodeSeed(t, seed, &decodeFuzzCoverage{})
	})
}

// decodeFuzzSeeds 是 FuzzDecodeInvariants 的种子语料。
var decodeFuzzSeeds = []uint64{2, 314159, 7, 11, 216, 271828, 2186, 104, 69, 232, 179}

// decodeFuzzCoverage 是种子语料的覆盖面：checkDecodeSeed 按 propertyCoverage 记派工路径、钉选、失败、预隔离、种子分段、同窗的合并
// 外协组与换型，另记被非同组已排前道推迟开工（开工恰是前道完工、晚于放行下界）的建组块成员。
type decodeFuzzCoverage struct {
	propertyCoverage
	delayedBuilders int
}

// TestDecodeFuzzSeedsCover：FuzzDecodeInvariants 的种子语料覆盖批次序、线性 SGS、分件图与带秩图四种派工路径，自动派工选槽、钉选、
// 失败、图阻塞、求解前隔离、种子分段、同窗的合并外协组与非零换型，并确有建组块的合并外协组首个成员被非同组已排前道推迟开工。
func TestDecodeFuzzSeedsCover(t *testing.T) {
	var cov decodeFuzzCoverage
	for _, seed := range decodeFuzzSeeds {
		checkDecodeSeed(t, seed, &cov)
	}
	t.Logf("覆盖 %+v", cov)
	p := &cov.propertyCoverage
	if p.batchOrder == 0 || p.linearSgs == 0 || p.pieceGraph == 0 || p.rankedGraph == 0 || p.autoFilled == 0 || p.pinned == 0 ||
		p.failures == 0 || p.graphBlocked == 0 || p.preExcluded == 0 || p.segmentedSeeds == 0 || p.sharedGroups == 0 ||
		p.changeovers == 0 || cov.delayedBuilders == 0 {
		t.Fatalf("种子语料覆盖不全：%+v", cov)
	}
}

// checkDecodeSeed 跑 FuzzDecodeInvariants 对种子 seed 的全部核对，覆盖面累计进 cov。
func checkDecodeSeed(t *testing.T, seed uint64, cov *decodeFuzzCoverage) {
	t.Helper()
	r := splitMix{state: seed}
	req := randomRequest(&r)
	first, second := withAnchorChain(&req)
	frame, rejection, ok := model.AdmitFrame(&req)
	if !ok {
		t.Fatalf("种子 %d 的合法请求被拒 %+v：%+v", seed, rejection, req)
	}
	card := frame.Card(model.CardSpec{})
	for _, s := range req.SolveSeeds {
		if s.SegCount > 0 {
			cov.segmentedSeeds++
		}
	}
	if len(card.PreExclusions()) > 0 {
		cov.preExcluded++
	}
	for range 2 {
		dec := randomDecision(&r, &card)
		ws1, ws2 := NewWorkspace(&card), NewWorkspace(&card)
		out := Decode(&card, &dec, &ws1)
		if again := Decode(&card, &dec, &ws2); !reflect.DeepEqual(out, again) {
			t.Fatalf("种子 %d：同一 (卡, 决策) 两个 Workspace 解码不同\n决策 %+v\n一 %+v\n二 %+v", seed, dec, out, again)
		}
		checkOutcome(t, &req, &card, &dec, out)
		cov.observe(&req, &card, &dec, out)
		internal, edges, delayed := checkScheduledOrder(t, &req, &card, &dec, out)
		cov.delayedBuilders += delayed
		anchored := 0
		for _, row := range out.Results {
			if row.OpIdx == first || row.OpIdx == second {
				anchored++
			}
		}
		if internal == 0 || edges == 0 || anchored != 2 {
			t.Fatalf("种子 %d：核对自制结果 %d 条、前后道 %d 对，锚定链排出 %d 道", seed, internal, edges, anchored)
		}
	}
}

// checkScheduledOrder 核本趟自制结果的日历推进与已排直接前后道的先后，交出核过推进的自制结果数、核过的前后道对数与被非同组已排前道
// 推迟开工（开工恰是该前道完工、晚于本卡放行下界）的建组块成员数：后道是本趟结果时，它的每个本卡待排前道都已排（本趟结果或硬底
// 种子）；前后道至少一方是本趟结果时，前道完工不晚于后道开工。合并外协组里组块已由本卡固定安排或先到的成员定下时，后到的成员沿用
// 组块，不比前道完工；同组前后道共用组块（同起止由 sharedGroupWindows 核），也不比；组里没有本卡固定安排时，按派工顺序首个排出的
// 成员建组块，与其余工序一样核前道完工。硬底种子之间的先后是执行实绩，不核。
func checkScheduledOrder(t *testing.T, req *wire.SolveRequest, c *model.CardEnv, dec *Decision, out Outcome) (internal, edges, delayed int) {
	t.Helper()
	ops := req.SolveOps
	n := len(ops)
	pending := pendingRows(c)
	isResult, follower := make([]bool, n), make([]bool, n)
	startOf, endOf := make([]int64, n), make([]int64, n)
	groupSet := make([]bool, len(req.SolveExtGroups))
	for _, s := range c.Seeds() {
		startOf[s.OpIdx], endOf[s.OpIdx] = s.StartUs, s.EndUs
		if op := &ops[s.OpIdx]; op.HasExtGroup {
			groupSet[op.ExtGroupIdx] = true
		}
	}
	for _, row := range out.Results {
		i := row.OpIdx
		isResult[i], startOf[i], endOf[i] = true, row.StartUs, row.EndUs
		op := &ops[i]
		if op.HasExtGroup {
			follower[i], groupSet[op.ExtGroupIdx] = groupSet[op.ExtGroupIdx], true
		}
		if op.External {
			continue
		}
		_, operator := c.ResultResources(row)
		finishBy, bounded := c.FinishBy(int(i))
		s, e, status := c.ForwardBounded(operator, c.RushBatch(op.BatchIdx), row.StartUs, op.WorkUs,
			calendar.SearchEndDay(row.StartUs), bounded, finishBy)
		if status != calendar.ForwardOK || s != row.StartUs || e != row.EndUs {
			t.Fatalf("自制结果 %+v 从开工有界推进 %d 工时得 (%d, %d, %v)", row, op.WorkUs, s, e, status)
		}
		internal++
	}
	lo := 0
	for i := range ops {
		preds := req.SolvePreds[lo : lo+int(ops[i].PredCount)]
		lo += int(ops[i].PredCount)
		if !isResult[i] && !c.IsSeed(i) {
			continue
		}
		pushed := false
		for _, pr := range preds {
			p := pr.PredOpIdx
			if !isResult[p] && !c.IsSeed(int(p)) {
				if isResult[i] && pending[p] {
					t.Fatalf("工序 %d（批 %d）已排，本卡待排前道 %d 未排\n请求 %+v\n决策 %+v", i, ops[i].BatchIdx, p, *req, *dec)
				}
				continue
			}
			sameGroup := ops[i].HasExtGroup && ops[p].HasExtGroup && ops[i].ExtGroupIdx == ops[p].ExtGroupIdx
			if !isResult[i] && !isResult[p] || follower[i] || sameGroup {
				continue
			}
			edges++
			if endOf[p] > startOf[i] {
				t.Fatalf("工序 %d（批 %d）开工 %d 早于前道 %d（固定=%v）完工 %d\n请求 %+v\n决策 %+v", i, ops[i].BatchIdx,
					startOf[i], p, c.IsSeed(int(p)), endOf[p], *req, *dec)
			}
			pushed = pushed || endOf[p] == startOf[i] && startOf[i] > c.ReleaseUs(i)
		}
		if pushed && isResult[i] && ops[i].HasExtGroup {
			delayed++
		}
	}
	return internal, edges, delayed
}
