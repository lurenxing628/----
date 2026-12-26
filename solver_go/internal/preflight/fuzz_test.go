package preflight

import (
	"cmp"
	"fmt"
	"math/rand/v2"
	"reflect"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// preflightFuzzSeeds 是 FuzzPreflightInvariants 的种子语料，每组种子拼 preflightWorldsPerIteration 帧 Evaluate 预检；种子集合
// 合起来覆盖保留标记的留与去、本帧准入阻断与传播跳过、种子问题与排除、重叠冲突、未归责计划段恰接在历史段止点上、尾段停机、必出
// 前道被跳过、已开工倒置、后道首开挡住待排行与暂停提示，以及产能概览的有需求、无需求、缺产能、串行超窗、外协超窗与推荐止日。
var preflightFuzzSeeds = [][2]uint64{{1, 2}, {7, 11}, {2026, 12}, {0x5eed, 0xa11}, {42, 4242}, {99, 1}, {3, 5}, {17, 19}}

const preflightWorldsPerIteration = 32

// 种子集合上要证明命中的分支。
const (
	hitHeldKept = iota
	hitHeldDropped
	hitAdmitBlocked
	hitAdmitSkipped
	hitSeedIssue
	hitSeedExcluded
	hitScanConflict
	hitHistoryTouch
	hitTailDowntime
	hitMandatorySkip
	hitOrderViolation
	hitWindowBlock
	hitPausedWarning
	hitCapacityOff
	hitCapDemand
	hitCapIdle
	hitCapShort
	hitSerialShort
	hitExtShort
	hitRecommended
	hitSufficient
	hitMultiCapAllowed
	hitMultiCapConflict
	hitKinds
)

var preflightHitNames = [hitKinds]string{
	"保留标记留下", "保留标记去掉", "本帧准入阻断", "本帧传播跳过", "种子问题", "种子随工序排除", "重叠冲突", "计划段恰接历史段", "尾段停机",
	"必出前道被跳过", "已开工倒置", "后道首开挡住待排行", "暂停提示", "不算产能概览", "产能有需求", "产能无需求", "缺产能",
	"串行超窗", "外协超窗", "推荐止日", "产能够用", "多机人员并行允许", "多机人员超容归责",
}

type preflightFuzzHits [hitKinds]int

// FuzzPreflightInvariants：按宿主口径拼出的合法 Evaluate 预检帧都被受理；行状态与工序表逐行对齐；状态只在宿主分类为待排且本帧
// 资源准入记了问题时改写（阻断问题改为阻断、前道排除改为跳过），保留标记恰在不在合并外协周期里的种子行上、只随这一改写去掉，与
// 种子问题互不牵连；种子问题每条种子至多一条，随工序排除的只落在宿主分类为跳过的行上，跳过行的种子必有问题；各诊断表的下标在
// 范围内、区间为正、所指的行合乎各自口径，重叠冲突的归责段与对照段是帧里同一资源上的真实段、严格正长相交；产能概览只在宿主要求
// 时出，无需求时供给为 0、产能不缺、没有瓶颈，够用恰是不缺、可证且没有固定后道冲突，推荐止日只在有缺口时出且晚于排产止日。
func FuzzPreflightInvariants(f *testing.F) {
	for _, s := range preflightFuzzSeeds {
		f.Add(s[0], s[1])
	}
	f.Fuzz(func(t *testing.T, s1, s2 uint64) { checkPreflightFuzz(t, s1, s2) })
}

// TestPreflightFuzzSeedsCover 独立核对 FuzzPreflightInvariants 固定种子集合覆盖全部预期分支，避免在 fuzz worker 初始化阶段重复执行。
func TestPreflightFuzzSeedsCover(t *testing.T) {
	var total preflightFuzzHits
	for _, s := range preflightFuzzSeeds {
		hits := checkPreflightFuzz(t, s[0], s[1])
		for k := range total {
			total[k] += hits[k]
		}
	}
	for k, n := range total {
		if n == 0 {
			t.Fatalf("种子语料没有命中%s", preflightHitNames[k])
		}
	}
	named := make([]string, hitKinds)
	for k, n := range total {
		named[k] = fmt.Sprintf("%s=%d", preflightHitNames[k], n)
	}
	t.Logf("种子语料命中 %s", strings.Join(named, " "))
}

func checkPreflightFuzz(t testing.TB, s1, s2 uint64) preflightFuzzHits {
	t.Helper()
	rng := rand.New(rand.NewPCG(s1, s2))
	var hits preflightFuzzHits
	for range preflightWorldsPerIteration {
		checkPreflight(t, randomPreflight(rng).req, &hits)
	}
	return hits
}

// preflightGen 按行号依次拼一帧 Evaluate 预检（追加顺序就是拓扑序）。floor 是已开工工序首开的下界：起于周日 20:00（排产起点
// 之前就已开工）或周一 08:00，随已确认完工的止点抬高——报工写入口对全部传递前后道拦截实际完工晚于实际开工，这里更保守地让之后
// 每道已开工工序的首开都不早于它。一帧是同一批的工序：src 是全批保留种子的来源（钉死批次或不重排时段），hasReady 时 readyDay 是
// 核齐套时全批共用的有效齐套日。
type preflightGen struct {
	rng       *rand.Rand
	w         *world
	preds     [][]int
	floor     int64
	pointOnly bool
	focusOp   int // >=0 时将时间与人员集中到该多机人员上以高频覆盖 K>1 并行与超容
	groups    uint32
	src       wire.PfSeedSource
	hasReady  bool
	readyDay  int32
}

// randomPreflight 拼一帧合法 Evaluate 预检：三台机台、三名人员，4–9 道工序（缺自制种子时另补一道）。行有单道外协（可带外协原安排，偶有资料缺口而阻断）、
// 合并外协组（待排的整组同一原安排，或已回厂：一名成员已完工、其余是带组实际周期的派生成员）、已报工的自制工序（已完工、续占、暂停
// 余段、在制已过预计完工、台账已确认完工），以及待排自制行（自动派工、预设或只预设一侧，可本序物料越窗跳过、因资料阻断或带保留种子，
// 种子可能日历重算对不上或物料被拦）；约六分之一的帧自制工时全为 0（零工时点事件）。全批的齐套日约一半没有、约四分之一在排产起日、
// 约四分之一越窗：越窗时宿主把没有阻断、不受保护的可变行都按越窗跳过。保留种子按 (开工, 工序) 升序。随后按宿主第一轮排除向后道
// 传播跳过，有要核停机的占机段时补机台停机，约三分之一的帧人员 1、2 周一至周三休假；约三分之二的帧做资源准入（随机未证资源，有
// 计划段时另带范围外实占）；约一半的帧算产能概览。帧里至少有一条自制保留种子。
func randomPreflight(rng *rand.Rand) *world {
	g := &preflightGen{
		rng: rng, w: newWorld(wire.PreflightModeEvaluate, 3, 3), floor: at(monday, 8), pointOnly: rng.IntN(6) == 0,
		focusOp: -1, src: wire.PfSeedFreezeWindow,
	}
	if rng.IntN(3) == 0 {
		g.focusOp = 0
		g.pointOnly = false
	}
	if rng.IntN(2) == 0 {
		g.floor = at(monday-1, 20)
	}
	if rng.IntN(2) == 0 {
		g.src = wire.PfSeedBatchPinned
	}
	switch rng.IntN(4) {
	case 0:
		g.hasReady, g.readyDay = true, monday
	case 1:
		g.hasReady, g.readyDay = true, afterWindow
	}
	w := g.w
	for o := range w.req.CalOperators {
		w.req.CalOperators[o].MaxMachines = []uint8{1, 1, 2, 3}[rng.IntN(4)]
	}
	if g.focusOp >= 0 {
		w.req.CalOperators[g.focusOp].MaxMachines = []uint8{2, 3}[rng.IntN(2)]
	}
	for n := 4 + rng.IntN(6); len(w.req.PfOps) < n; {
		if left := n - len(w.req.PfOps); left >= 2 && rng.IntN(4) == 0 {
			g.mergedExternal(2 + rng.IntN(min(2, left-1)))
			continue
		}
		switch row, k := g.op(), rng.IntN(12); {
		case k < 3:
			g.external(row)
		case k < 6:
			g.reported(row)
		default:
			g.pending(row)
		}
	}
	if !slices.ContainsFunc(w.req.PfSeeds, func(s wire.PfSeedRow) bool { return !s.External }) {
		row, wk := g.op(), g.work()
		w.internal(row, wk, -1, -1)
		g.internalSeed(row, wk)
	}
	if g.hasReady && g.readyDay == afterWindow {
		for row, c := range w.req.PfChain {
			if c.Status == wire.PfEligible || c.Status == wire.PfAutoAssignRequired {
				w.status(row, wire.PfSkipped, wire.PfIssueWindowSkip)
			}
		}
	}
	slices.SortFunc(w.req.PfSeeds, func(a, b wire.PfSeedRow) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.OpIdx, b.OpIdx))
	})
	g.propagate()
	g.downtimes()
	if rng.IntN(3) == 0 {
		w.rest(1, monday, monday+2)
		w.rest(2, monday, monday+2)
	}
	// 宿主只在有计划段（续占尾段或自制正时长种子）时编报工历史段与范围外实占。
	history := slices.ContainsFunc(w.req.PfLedger, func(l wire.PfLedgerRow) bool { return l.Kind == wire.PfLedgerContinuation }) ||
		slices.ContainsFunc(w.req.PfSeeds, func(s wire.PfSeedRow) bool { return !s.External && s.StartUs < s.EndUs })
	if !history {
		for i := range w.req.PfLedger {
			w.req.PfLedger[i].SegCount = 0
		}
		w.req.PfFrozenSegs = nil
	}
	if rng.IntN(3) != 0 || g.focusOp >= 0 {
		mc, oc := w.req.MachineCount, w.req.OperatorCount
		if g.focusOp >= 0 {
			w.unproven(nil, nil)
		} else {
			w.unproven(g.subset(mc), g.subset(oc))
		}
		outCount := rng.IntN(4)
		if g.focusOp >= 0 {
			outCount = 1 + rng.IntN(3)
		}
		for i := range outCount {
			if history {
				start := g.clock(0)
				oo := g.pickOperator()
				mm := uint32(rng.IntN(int(mc)))
				if g.focusOp >= 0 {
					mm = uint32(i % int(mc))
				}
				w.outside(int64(900+i), start, start+int64(1+rng.IntN(3))*hourUs, mm, uint32(oo))
			}
		}
	}
	if rng.IntN(2) == 0 {
		w.req.EvaluateCapacity, w.req.WindowEndExclUs = true, midnight(monday+1+int32(rng.IntN(3)))
	}
	return w
}

// downtimes 补 0–3 条机台停机：宿主只在帧里有要核停机的占机段——续占尾段，或过了物料与齐套筛选的自制正长保留种子——时编停机；
// 约一半落在某段这样的占机段的机台上、开工前后一小时内（设备在加工中故障）。
func (g *preflightGen) downtimes() {
	type spot struct {
		machine uint32
		startUs int64
	}
	var spots []spot
	for _, l := range g.w.req.PfLedger {
		if l.Kind == wire.PfLedgerContinuation {
			spots = append(spots, spot{l.MachineIdx, l.StartUs})
		}
	}
	for _, s := range g.w.req.PfSeeds {
		if !s.External && s.StartUs < s.EndUs && !s.MaterialBlocked && (!s.HasReadyDay || s.StartUs >= midnight(s.ReadyDay)) {
			spots = append(spots, spot{s.MachineIdx, s.StartUs})
		}
	}
	if len(spots) == 0 {
		return
	}
	for i := range g.rng.IntN(4) {
		at := spot{uint32(g.rng.IntN(int(g.w.req.MachineCount))), g.clock(0)}
		if g.rng.IntN(2) == 0 {
			at = spots[g.rng.IntN(len(spots))]
			at.startUs += int64(g.rng.IntN(3)-1) * hourUs
		}
		g.w.req.Downtimes = append(g.w.req.Downtimes, wire.DowntimeInputRow{
			MachineIdx: at.machine, StartUs: at.startUs, EndUs: at.startUs + int64(1+g.rng.IntN(3))*hourUs, RowID: int64(i + 1),
		})
	}
}

// op 追加一道工序，直接前道是之前 0–2 道随机的行；after 给定时前道就是它（合并外协组成员串成一条链）。全批有齐套日时链路行带上它，
// 自身放行抬到它的零点。
func (g *preflightGen) op(after ...int) int {
	row := len(g.w.req.PfOps)
	preds := after
	if len(after) == 0 && row > 0 {
		preds = g.rng.Perm(row)[:g.rng.IntN(min(row, 2)+1)]
		slices.Sort(preds)
	}
	g.preds = append(g.preds, preds)
	g.w.op(preds...)
	if g.hasReady {
		c := &g.w.req.PfChain[row]
		c.HasReadyDay, c.ReadyDay, c.ReleaseUs = true, g.readyDay, max(c.ReleaseUs, midnight(g.readyDay))
	}
	return row
}

func (g *preflightGen) work() int64 {
	if g.pointOnly || g.rng.IntN(6) == 0 {
		return 0
	}
	return int64(1+g.rng.IntN(6)) * hourUs
}

// pickOperator 选一名人员；焦点多机帧高概率落在焦点多机人员上。
func (g *preflightGen) pickOperator() int {
	if g.focusOp >= 0 && g.rng.IntN(4) != 0 {
		return g.focusOp
	}
	return g.rng.IntN(int(g.w.req.OperatorCount))
}

// clock 是周一或周二班内的整点，从它起再干 workUs 仍在 16:00 下班前；焦点多机帧集中在周一上午以便多段真实重叠。
func (g *preflightGen) clock(workUs int64) int64 {
	span := 8 - int(workUs/hourUs)
	if g.focusOp >= 0 {
		return at(monday, 8+int64(g.rng.IntN(min(3, span))))
	}
	return at(monday+int32(g.rng.IntN(2)), 8+int64(g.rng.IntN(span)))
}

// started 是一道已开工工序的首开：不早于已确认完工的最晚止点。
func (g *preflightGen) started() int64 { return g.floor + int64(g.rng.IntN(4))*hourUs }

// subset 是 [0, n) 的随机子集，升序。
func (g *preflightGen) subset(n uint32) []uint32 {
	var out []uint32
	for i := range n {
		if g.rng.IntN(3) == 0 {
			out = append(out, i)
		}
	}
	return out
}

// external 让行 row 成为单道外协待排：可带周期一致的外协原安排；外协原安排有资料缺口（如供应商停用）时宿主把链路行分类为阻断。
func (g *preflightGen) external(row int) {
	cycle := int64(1+g.rng.IntN(24)) * hourUs
	g.w.external(row, cycle)
	if g.rng.IntN(2) == 0 {
		start := g.clock(0)
		i := g.w.seed(row, g.src, start, start+cycle, 0, 0, 0)
		g.w.externalSeed(i, cycle)
		if g.rng.IntN(4) == 0 {
			g.w.req.PfSeeds[i].FieldGaps = true
			g.w.status(row, wire.PfBlocked, wire.PfIssueOther)
		}
	}
}

// mergedExternal 追加 size 道串成链的合并外协组（同组同周期）：待排时整组可带同一份外协原安排；已回厂时整组受保护必出，一名成员
// 有已完工处置、其余是带组实际周期的派生成员，派生成员可整组带落在周期里的种子（偶有止点对不上）。
func (g *preflightGen) mergedExternal(size int) {
	w, rng := g.w, g.rng
	cycle := int64(2+rng.IntN(30)) * hourUs
	gi := g.groups
	g.groups++
	first := g.op()
	for j := 1; j < size; j++ {
		g.op(first + j - 1)
	}
	for r := first; r < first+size; r++ {
		w.external(r, cycle)
		w.group(r, gi)
	}
	if rng.IntN(2) == 0 {
		if rng.IntN(2) == 0 {
			start := g.clock(0)
			for r := first; r < first+size; r++ {
				w.externalSeed(w.seed(r, g.src, start, start+cycle, 0, 0, 0), cycle)
			}
		}
		return
	}
	s := g.started()
	e := s + cycle
	reported, derived := first+rng.IntN(size), rng.IntN(2) == 0
	seedEnd := e
	if rng.IntN(3) == 0 {
		seedEnd += hourUs
	}
	for r := first; r < first+size; r++ {
		w.mandatory(r)
		if r == reported {
			w.ledger(r, wire.PfLedgerCompleted, s, e, 0, 0)
			continue
		}
		w.cycle(r, s, e)
		if derived {
			w.derivedSeed(r, g.src, s, seedEnd)
		}
	}
	g.floor = max(g.floor, e)
}

// reported 让行 row 成为已报工的自制工序（实际设备与人员即预设）：已完工（带报工段）、续占（尾段前可有一段历史段）、暂停后待排
// 的余段（暂停前可有一段历史段，余段放行在暂停时刻）、在制已过预计完工（受保护不必出），或台账已确认完工而处置未证（同刻完工）。
func (g *preflightGen) reported(row int) {
	w, rng := g.w, g.rng
	mm, oo, wk := rng.IntN(int(w.req.MachineCount)), g.pickOperator(), g.work()
	w.internal(row, wk, mm, oo)
	first := g.started()
	seg := func(from, to int64) []wire.PfFrozenSegRow {
		if from >= to {
			return nil
		}
		return []wire.PfFrozenSegRow{{StartUs: from, EndUs: to, MachineIdx: uint32(mm), OperatorIdx: uint32(oo)}}
	}
	switch k := rng.IntN(6); {
	case k == 0:
		end := first + int64(1+rng.IntN(3))*hourUs
		w.mandatory(row)
		w.ledger(row, wire.PfLedgerCompleted, first, end, 0, 0, seg(first, end)...)
		g.floor = max(g.floor, end)
	case k == 1:
		tail := first + int64(rng.IntN(3))*hourUs
		w.mandatory(row)
		w.ledger(row, wire.PfLedgerContinuation, tail, tail+int64(1+rng.IntN(4))*hourUs, mm, oo, seg(first, tail)...)
	case (k == 2 || k == 5) && wk > 0:
		release := first + int64(rng.IntN(3))*hourUs
		w.pausedRemainder(row, first, release, seg(first, release)...)
	case k == 3:
		w.unresolved(row, wire.PfLedgerUnresolved, first, 0)
	default:
		w.unresolved(row, wire.PfLedgerConfirmedUnresolved, first, first)
		g.floor = max(g.floor, first)
	}
}

// pending 让行 row 成为待排自制行：自动派工、预设或只预设一侧；可因资料缺口阻断（没有种子）、本序物料越窗跳过，或带保留种子。
// 本序齐套有问题时宿主给种子记物料被拦：物料越窗的行已按越窗跳过；其余物料被拦的行宿主分类为跳过。
func (g *preflightGen) pending(row int) {
	w, rng := g.w, g.rng
	wk := g.work()
	machine, operator := -1, -1
	if rng.IntN(2) == 0 {
		machine = rng.IntN(int(w.req.MachineCount))
	}
	if rng.IntN(2) == 0 {
		operator = rng.IntN(int(w.req.OperatorCount))
	}
	w.internal(row, wk, machine, operator)
	late := false
	switch rng.IntN(8) {
	case 0:
		w.status(row, wire.PfBlocked, wire.PfIssueOther)
		return
	case 1, 2:
		w.materialAfterWindow(row, afterWindow)
		late = true
	}
	if rng.IntN(2) == 0 {
		return
	}
	i := g.internalSeed(row, wk)
	switch {
	case late:
		w.req.PfSeeds[i].MaterialBlocked = true
	case rng.IntN(6) == 0:
		w.req.PfSeeds[i].MaterialBlocked = true
		w.status(row, wire.PfSkipped, wire.PfIssueOther)
	}
}

// internalSeed 给自制行 row 追加一条原安排在班内、工时 workUs 的保留种子（零工时是点事件）；约五分之一的正工时种子止点晚一小时，
// 日历重算对不上。
func (g *preflightGen) internalSeed(row int, workUs int64) int {
	start := g.clock(workUs)
	end := start + workUs
	if workUs > 0 && g.rng.IntN(5) == 0 {
		end += hourUs
	}
	return g.w.seed(row, g.src, start, end, workUs, g.rng.IntN(int(g.w.req.MachineCount)), g.pickOperator())
}

// propagate 按宿主第一轮排除向后道传播：直接前道既不待排、也不是受保护必出行时，后道带前道排除位，非阻断的改为跳过（受保护行不动）。
func (g *preflightGen) propagate() {
	chain := g.w.req.PfChain
	for row := range chain {
		c := &chain[row]
		if c.Status == wire.PfProtected {
			continue
		}
		for _, p := range g.preds[row] {
			switch pc := chain[p]; {
			case pc.Status == wire.PfEligible, pc.Status == wire.PfAutoAssignRequired, pc.Status == wire.PfProtected && pc.Mandatory:
				continue
			}
			if c.Status != wire.PfBlocked {
				c.Status = wire.PfSkipped
			}
			c.IssueBits |= wire.PfIssuePredecessorExcluded
		}
	}
}

// checkPreflight 核一帧并把命中的分支记进 hits；每帧都断言核到了至少一条自制保留种子行的保留标记。
func checkPreflight(t testing.TB, req wire.PreflightRequest, hits *preflightFuzzHits) {
	t.Helper()
	env, rejection, ok := model.AdmitPreflight(req)
	if !ok {
		t.Fatalf("合法预检帧被 model 拒绝：%+v\n%+v", rejection, req)
	}
	resp, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("合法预检帧被拒：%+v\n%+v", rejection, req)
	}
	n := len(req.PfOps)
	if len(resp.RowStates) != n {
		t.Fatalf("行状态 %d 行，工序 %d 行", len(resp.RowStates), n)
	}
	fail := func(format string, args ...any) {
		t.Helper()
		t.Fatalf(format+"\n请求 %+v\n结果 %+v", append(args, req, resp)...)
	}
	if len(resp.HardReasons) != 0 {
		fail("Evaluate 帧不出硬因")
	}
	seedOf, ledgerOf, inCycle, preds := unindexed(n), unindexed(n), make([]bool, n), make([][]uint32, n)
	first := 0
	for row, op := range req.PfOps {
		for _, p := range req.PfPreds[first : first+int(op.PredCount)] {
			preds[row] = append(preds[row], p.Idx)
		}
		first += int(op.PredCount)
	}
	for i, s := range req.PfSeeds {
		seedOf[s.OpIdx] = i
	}
	for i, l := range req.PfLedger {
		ledgerOf[l.OpIdx] = i
	}
	for _, c := range req.PfCycles {
		inCycle[c.OpIdx] = true
	}
	blockIssue, predIssue := make([]bool, n), make([]bool, n)
	for _, a := range resp.AdmitIssues {
		switch {
		case int(a.RowIdx) >= n:
			fail("准入问题行号越界：%+v", a)
		case a.Kind != wire.PfAdmitPredecessorExcluded:
			blockIssue[a.RowIdx] = true
		case !slices.Contains(preds[a.RowIdx], a.RelatedIdx):
			fail("前道排除所指的不是直接前道：%+v", a)
		default:
			predIssue[a.RowIdx] = true
		}
	}
	internalSeedRows := 0
	for row, st := range resp.RowStates {
		in := req.PfChain[row].Status
		active := in == wire.PfEligible || in == wire.PfAutoAssignRequired
		changed := active && (blockIssue[row] || predIssue[row])
		seeded := seedOf[row] >= 0 && !inCycle[row]
		switch {
		case changed != (st.Status != in):
			fail("行 %d 宿主分类 %v、准入问题 阻断=%t 前道=%t，终态 %v", row, in, blockIssue[row], predIssue[row], st.Status)
		case changed && blockIssue[row] && (predIssue[row] || st.Status != wire.PfBlocked):
			fail("行 %d 被本帧准入阻断，终态应为阻断且不再记前道排除：%v", row, st.Status)
		case changed && !blockIssue[row] && st.Status != wire.PfSkipped:
			fail("行 %d 只有前道排除，终态应为跳过：%v", row, st.Status)
		case st.Held != (seeded && !changed):
			fail("行 %d 保留标记 %t：有种子=%t 在周期里=%t 本帧改写=%t", row, st.Held, seedOf[row] >= 0, inCycle[row], changed)
		}
		if seeded && !req.PfSeeds[seedOf[row]].External {
			internalSeedRows++
		}
		switch {
		case seeded && st.Held:
			hits[hitHeldKept]++
		case seeded:
			hits[hitHeldDropped]++
		}
		switch {
		case changed && st.Status == wire.PfBlocked:
			hits[hitAdmitBlocked]++
		case changed:
			hits[hitAdmitSkipped]++
		}
	}
	if internalSeedRows == 0 {
		fail("帧里没有核到自制保留种子行")
	}
	flagged := make([]bool, len(req.PfSeeds))
	for _, s := range resp.SeedIssues {
		if int(s.HeldIdx) >= len(req.PfSeeds) || flagged[s.HeldIdx] {
			fail("种子问题下标越界或重复：%+v", s)
		}
		flagged[s.HeldIdx] = true
		hits[hitSeedIssue]++
		if s.Code == wire.PfSeedOperationExcluded {
			hits[hitSeedExcluded]++
			if req.PfChain[req.PfSeeds[s.HeldIdx].OpIdx].Status != wire.PfSkipped {
				fail("随工序排除的种子 %d 不在宿主分类为跳过的行上", s.HeldIdx)
			}
		}
	}
	for i, s := range req.PfSeeds {
		if req.PfChain[s.OpIdx].Status == wire.PfSkipped && !flagged[i] {
			fail("宿主分类为跳过的行 %d 上的种子 %d 没有问题", s.OpIdx, i)
		}
	}
	checkPreflightTables(fail, &env, req, resp, ledgerOf, inCycle, hits)
	checkPreflightCapacity(fail, req, resp, hits)
}

// scanSpan 是资源时间轴上的一段 [startUs, endUs)，machine、operator 是它占的设备与人员资源号（人员号排在设备号之后）。
type scanSpan struct {
	startUs, endUs    int64
	machine, operator uint32
}

func (s scanSpan) on(resource uint32) bool { return s.machine == resource || s.operator == resource }

// checkPreflightTables 核各诊断表：重叠冲突的归责行各一次，归责段是它的续占尾段或仍保留的自制正时长种子，对照段是帧里的历史段
// （报工段、范围外实占）或另一行的这种计划段，两段都在所报资源上、严格正长相交（首尾相接不算）；未归责的计划段恰接在同资源历史段
// 止点上的记作相接；尾段停机落在续占行、与尾段严格相交；必出前道被跳过的行终态跳过且不带保留标记，依据行是必出行或仍保留的种子
// 行；已开工倒置的行确已开工、首开早于前道完工；后道首开挡住的行与暂停提示的行都是终态待排、不带保留标记，从下界（不早于自身
// 放行）开工赶不上后道首开。
func checkPreflightTables(
	fail func(string, ...any), env *model.PreflightEnv, req wire.PreflightRequest, resp wire.PreflightResponse, ledgerOf []int, inCycle []bool,
	hits *preflightFuzzHits,
) {
	n, mc := uint32(len(req.PfOps)), req.MachineCount
	plannedSpan := func(row uint32) (scanSpan, bool) {
		if row >= n {
			return scanSpan{}, false
		}
		if l := ledgerOf[row]; l >= 0 && req.PfLedger[l].Kind == wire.PfLedgerContinuation {
			lg := req.PfLedger[l]
			return scanSpan{lg.StartUs, lg.EndUs, lg.MachineIdx, mc + lg.OperatorIdx}, true
		}
		for _, s := range req.PfSeeds {
			if s.OpIdx == row && resp.RowStates[row].Held && !s.External && s.StartUs < s.EndUs {
				return scanSpan{s.StartUs, s.EndUs, s.MachineIdx, mc + s.OperatorIdx}, true
			}
		}
		return scanSpan{}, false
	}
	var history []scanSpan
	for _, s := range req.PfFrozenSegs {
		history = append(history, scanSpan{s.StartUs, s.EndUs, s.MachineIdx, mc + s.OperatorIdx})
	}
	for _, o := range req.PfOutside {
		history = append(history, scanSpan{o.StartUs, o.EndUs, o.MachineIdx, mc + o.OperatorIdx})
	}
	allSpans := append([]scanSpan(nil), history...)
	for row := range n {
		if p, ok := plannedSpan(row); ok {
			allSpans = append(allSpans, p)
		}
	}
	blamed := make([]bool, n)
	for _, c := range resp.ScanConflicts {
		isOther := func(s scanSpan) bool {
			return s.startUs == c.OtherStartUs && s.endUs == c.OtherEndUs && s.on(c.ResourceIdx)
		}
		own, ok := plannedSpan(c.BlamedIdx)
		var otherOK bool
		if c.OtherIsHistory {
			otherOK = slices.ContainsFunc(history, isOther)
		} else {
			p, isPlanned := plannedSpan(c.OtherIdx)
			otherOK = isPlanned && c.OtherIdx != c.BlamedIdx && isOther(p)
		}
		if !ok || blamed[c.BlamedIdx] || !own.on(c.ResourceIdx) || !otherOK ||
			own.startUs >= c.OtherEndUs || c.OtherStartUs >= own.endUs {
			fail("重叠冲突不合口径：%+v", c)
		}
		cap := 1
		if c.ResourceIdx >= mc {
			cap = int(req.CalOperators[c.ResourceIdx-mc].MaxMachines)
		}
		winLo, winHi := max(own.startUs, c.OtherStartUs), min(own.endUs, c.OtherEndUs)
		pts := []int64{winLo, winHi}
		for _, sp := range allSpans {
			if !sp.on(c.ResourceIdx) || sp.endUs <= winLo || sp.startUs >= winHi {
				continue
			}
			pts = append(pts, max(sp.startUs, winLo), min(sp.endUs, winHi))
		}
		slices.Sort(pts)
		pts = slices.Compact(pts)
		overCap := false
		for i := range len(pts) - 1 {
			t0 := pts[i]
			depth := 0
			for _, sp := range allSpans {
				if sp.on(c.ResourceIdx) && sp.startUs <= t0 && t0 < sp.endUs {
					depth++
				}
			}
			if depth > cap {
				overCap = true
				break
			}
		}
		if !overCap {
			fail("重叠冲突交集 [%d,%d) 内未出现正长时间片活跃深度 > %d：%+v", winLo, winHi, cap, c)
		}
		blamed[c.BlamedIdx] = true
		hits[hitScanConflict]++
		if c.ResourceIdx >= mc && cap > 1 {
			hits[hitMultiCapConflict]++
		}
	}
	// 反查防漏报：移除全部已归责计划段后，每个资源上包含未归责计划段的正长时间片活跃总深度必须 <= cap。
	for res := range mc + req.OperatorCount {
		cap := 1
		if res >= mc {
			cap = int(req.CalOperators[res-mc].MaxMachines)
		}
		var remPlan, remHist []scanSpan
		for row := range n {
			if blamed[row] {
				continue
			}
			if p, ok := plannedSpan(row); ok && p.on(res) {
				remPlan = append(remPlan, p)
			}
		}
		if len(remPlan) == 0 {
			continue
		}
		var pts []int64
		for _, sp := range remPlan {
			pts = append(pts, sp.startUs, sp.endUs)
		}
		for _, h := range history {
			if h.on(res) {
				remHist = append(remHist, h)
				pts = append(pts, h.startUs, h.endUs)
			}
		}
		slices.Sort(pts)
		pts = slices.Compact(pts)
		for i := range len(pts) - 1 {
			t0 := pts[i]
			planDepth, histDepth := 0, 0
			for _, sp := range remPlan {
				if sp.startUs <= t0 && t0 < sp.endUs {
					planDepth++
				}
			}
			if planDepth == 0 {
				continue
			}
			for _, h := range remHist {
				if h.startUs <= t0 && t0 < h.endUs {
					histDepth++
				}
			}
			if planDepth+histDepth > cap {
				fail("资源 %d 在 [%d,%d) 移除已归责计划段后仍存在未归责计划段超容：plan=%d hist=%d cap=%d",
					res, t0, pts[i+1], planDepth, histDepth, cap)
			}
			if res >= mc && cap > 1 && planDepth+histDepth >= 2 {
				hits[hitMultiCapAllowed]++
			}
		}
	}
	for row := range n {
		p, ok := plannedSpan(row)
		if ok && !blamed[row] && slices.ContainsFunc(history, func(h scanSpan) bool {
			return h.endUs == p.startUs && (h.machine == p.machine || h.operator == p.operator)
		}) {
			hits[hitHistoryTouch]++
		}
	}
	for _, d := range resp.TailDowntimes {
		l := -1
		if d.RowIdx < n {
			l = ledgerOf[d.RowIdx]
		}
		if l < 0 || req.PfLedger[l].Kind != wire.PfLedgerContinuation || d.StartUs >= d.EndUs ||
			d.StartUs >= req.PfLedger[l].EndUs || req.PfLedger[l].StartUs >= d.EndUs {
			fail("尾段停机不合口径：%+v", d)
		}
		hits[hitTailDowntime]++
	}
	for _, s := range resp.MandatorySkips {
		if s.RowIdx >= n || s.SeedRowIdx >= n || resp.RowStates[s.RowIdx] != (wire.PfRowStateRow{Status: wire.PfSkipped}) ||
			!req.PfChain[s.SeedRowIdx].Mandatory && !resp.RowStates[s.SeedRowIdx].Held {
			fail("必出前道被跳过不合口径：%+v", s)
		}
		hits[hitMandatorySkip]++
	}
	for _, v := range resp.OrderViolations {
		if v.RowIdx >= n || v.PredRowIdx >= n || ledgerOf[v.RowIdx] < 0 && !inCycle[v.RowIdx] || v.StartUs >= v.PredFinishUs {
			fail("已开工倒置不合口径：%+v", v)
		}
		hits[hitOrderViolation]++
	}
	// cannotBeat：行 row 从 lowerUs 起按真实日历与工时（外协按周期）赶不上 succUs，且确为截止越界而非视界无班段。
	maxDay := calendar.SearchEndDay(req.WindowStartUs)
	cannotBeat := func(row uint32, lowerUs, succUs int64) bool {
		c := req.PfChain[row]
		if lowerUs < c.ReleaseUs {
			return false
		}
		if c.External {
			return lowerUs+c.ExtCycleUs > succUs
		}
		deadline := false
		for _, operator := range env.Pool(env.ChainCombo(int(row), c.IssueBits)).Candidates {
			_, _, st := env.ForwardBounded(operator, c.Urgent, lowerUs, c.SlotWorkUs, maxDay, true, succUs)
			if st == calendar.ForwardOK {
				return false
			}
			if st == calendar.ForwardDeadlineExceeded {
				deadline = true
			}
		}
		return deadline
	}
	pendingRow := func(row uint32) bool {
		st := resp.RowStates[row]
		return !st.Held && (st.Status == wire.PfEligible || st.Status == wire.PfAutoAssignRequired)
	}
	for _, b := range resp.WindowBlocks {
		if b.RowIdx >= n || b.SuccRowIdx >= n || !pendingRow(b.RowIdx) || !cannotBeat(b.RowIdx, b.LowerUs, b.SuccStartUs) {
			fail("后道首开挡住待排行不合口径：%+v", b)
		}
		hits[hitWindowBlock]++
	}
	for _, p := range resp.PausedWarnings {
		l := -1
		if p.SuccRowIdx < n {
			l = ledgerOf[p.SuccRowIdx]
		}
		if p.RowIdx >= n || l < 0 || req.PfLedger[l].Kind != wire.PfLedgerPaused || !pendingRow(p.RowIdx) ||
			!cannotBeat(p.RowIdx, p.LowerUs, p.SuccStartUs) {
			fail("暂停提示不合口径：%+v", p)
		}
		hits[hitPausedWarning]++
	}
}

// checkPreflightCapacity 核产能概览：不算时全部为零；算时按排产起止日核各标量自洽。
func checkPreflightCapacity(fail func(string, ...any), req wire.PreflightRequest, resp wire.PreflightResponse, hits *preflightFuzzHits) {
	o := overview(resp)
	if !req.EvaluateCapacity {
		if !reflect.DeepEqual(o, wire.PreflightResponse{}) {
			fail("不算产能概览的帧带了概览：%+v", o)
		}
		hits[hitCapacityOff]++
		return
	}
	startDay, endDay := calendar.DayOf(req.WindowStartUs), calendar.DayOf(req.WindowEndExclUs)-1
	short := o.CapCapacityShort || o.CapSerialShort || o.CapReadyShort
	switch {
	case o.CapDemandUs == 0 && (o.CapSupplyHi != 0 || o.CapSupplyLo != 0 || o.CapCapacityShort || o.CapHasBottleneck):
		fail("无需求时供给应为 0、产能不缺、没有瓶颈：%+v", o)
	case o.CapDemandUs > 0 && !o.CapHasBottleneck:
		fail("有需求时应有瓶颈工种：%+v", o)
	case o.CapSufficient != (!short && !o.CapUnprovable && !o.CapFixedConflict):
		fail("够用应恰是不缺、可证且没有固定后道冲突：%+v", o)
	case o.CapSerialShort != (o.CapHasSerialMinEnd && o.CapSerialMinEndDay > endDay):
		fail("串行超窗应恰是串行最晚完工日晚于排产止日 %d：%+v", endDay, o)
	case o.CapReadyShort != (o.CapHasLatestReady && o.CapLatestReadyDay > endDay),
		o.CapHasLatestReady && o.CapLatestReadyDay <= startDay:
		fail("齐套超窗应恰是最晚齐套日晚于排产止日 %d，且最晚齐套日晚于起日：%+v", endDay, o)
	case o.CapExtShort && !o.CapSerialShort:
		fail("外协超窗时串行必然超窗：%+v", o)
	case o.CapHasRecommended && (!short || o.CapRecommendedDay <= endDay):
		fail("推荐止日只在有缺口时出且晚于排产止日 %d：%+v", endDay, o)
	case o.CapMaxExtUs < 0:
		fail("最长外协链为负：%+v", o)
	}
	for k, on := range map[int]bool{
		hitCapDemand: o.CapDemandUs > 0, hitCapIdle: o.CapDemandUs == 0, hitCapShort: o.CapCapacityShort,
		hitSerialShort: o.CapSerialShort, hitExtShort: o.CapExtShort, hitRecommended: o.CapHasRecommended,
		hitSufficient: o.CapSufficient,
	} {
		if on {
			hits[k]++
		}
	}
}
