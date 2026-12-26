package eval

import (
	"cmp"
	"math/rand/v2"
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// evalFuzzSeeds 是 FuzzEvalOccupancyAndCascade 的种子语料，每组种子出一帧占用核对与 cascadeFramesPerIteration 帧顺延；
// 种子集合合起来覆盖占用出问题与超上限、顺延放行（含被推挤套用、非主组整组对齐、暂停余段的可重排时刻决定套用开工、原地不动跳过
// 后道倒挂）与被阻断。
var evalFuzzSeeds = [][2]uint64{{1, 2}, {7, 11}, {2026, 9}, {0x5eed, 0xa11}, {42, 4242}, {99, 1}, {3, 5}, {17, 19}, {6047, 2}}

const (
	cascadeFramesPerIteration = 24
	halfHourUs                = 30 * minuteUs
)

// evalFuzzHits 数一次迭代命中的分支，种子集合上合计后证明各分支都被命中。
type evalFuzzHits struct {
	occIssues, occOver, multiCapAllowed, multiCapSingleEnded int
	unblocked, pushed, aligned, pausedRelease, inPlace       int
	rowRejected, rowStarted, unarrangedStarted               int
}

func (h *evalFuzzHits) add(o evalFuzzHits) {
	h.occIssues += o.occIssues
	h.occOver += o.occOver
	h.multiCapAllowed += o.multiCapAllowed
	h.multiCapSingleEnded += o.multiCapSingleEnded
	h.unblocked += o.unblocked
	h.pushed += o.pushed
	h.aligned += o.aligned
	h.pausedRelease += o.pausedRelease
	h.inPlace += o.inPlace
	h.rowRejected += o.rowRejected
	h.rowStarted += o.rowStarted
	h.unarrangedStarted += o.unarrangedStarted
}

// FuzzEvalOccupancyAndCascade：合法占用帧上与参照实现逐条一致（含一道同时占机台与人员、同时核两样释放的试调工序）；合法顺延帧
// 被拖行原地不动时不顺延也不阻断；放行时，套用后的各行满足单元外直接前序完工下界、受保护行与已开工无槽工序不被推过首开、被推的暂停
// 余段不早于可重排时刻、非主组合并外协组整组同周期对齐、套用的自制行与日历工时相符；被阻断时阻断对象确是宿主已拒绝的行或已开工的
// 无槽工序。
func FuzzEvalOccupancyAndCascade(f *testing.F) {
	for _, s := range evalFuzzSeeds {
		f.Add(s[0], s[1])
	}
	f.Fuzz(func(t *testing.T, s1, s2 uint64) { checkEvalFuzz(t, s1, s2) })
}

// TestEvalFuzzSeedsCover 独立核对 FuzzEvalOccupancyAndCascade 固定种子集合覆盖全部预期分支，避免在 fuzz worker 初始化阶段重复执行。
func TestEvalFuzzSeedsCover(t *testing.T) {
	var total evalFuzzHits
	for _, s := range evalFuzzSeeds {
		total.add(checkEvalFuzz(t, s[0], s[1]))
	}
	for name, n := range map[string]int{
		"占用出问题": total.occIssues, "占用超上限": total.occOver, "多机未超容放行": total.multiCapAllowed, "多机单端超容": total.multiCapSingleEnded,
		"顺延放行": total.unblocked, "被推挤套用": total.pushed,
		"非主组整组对齐": total.aligned, "暂停放行决定套用开工": total.pausedRelease, "原地不动跳过后道倒挂": total.inPlace,
		"按行被拒阻断": total.rowRejected, "已开工有行阻断": total.rowStarted, "无槽工序已开工阻断": total.unarrangedStarted,
	} {
		if n == 0 {
			t.Fatalf("种子语料没有命中%s", name)
		}
	}
	t.Logf("种子语料命中 %+v", total)
}

// checkEvalFuzz 由种子 (s1, s2) 出一帧占用与 cascadeFramesPerIteration 帧顺延逐帧核对，交出命中的分支：每帧都断言自己命中的
// 分支非空（占用出了双资源试调行的释放问题或超上限，顺延核实了原地不动、核到了前序下界或核实了阻断对象）。
func checkEvalFuzz(t testing.TB, s1, s2 uint64) evalFuzzHits {
	t.Helper()
	rng := rand.New(rand.NewPCG(s1, s2))
	var hits evalFuzzHits
	req, task, witnessOver := dualOccFrame(rng)
	want, wantOver := oracleOccupancy(req)
	resp, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("合法占用帧被拒绝: code=%d subject=%d\n%+v", rejection.Code, rejection.SubjectIdx, req)
	}
	if resp.OccLimitExceeded != wantOver || !slices.Equal(resp.OccIssues, want) {
		t.Fatalf("占用与参照不一致\n请求 %+v\n得到 over=%t %+v\n期望 over=%t %+v", req, resp.OccLimitExceeded, resp.OccIssues, wantOver, want)
	}
	switch {
	case wantOver:
		hits.occOver++
	case slices.ContainsFunc(want, func(r wire.EvalOccIssueRow) bool {
		return r.HasTask && r.TaskIdx == task &&
			(r.Code == wire.ViolationExecutionReleaseUnknown || r.Code == wire.ViolationExecutionIntervalUnknown)
	}):
		hits.occIssues++
		if witnessOver {
			hasSingleEnded := slices.ContainsFunc(want, func(r wire.EvalOccIssueRow) bool {
				return r.Code == operatorOverlap && r.HasTask && !r.HasRelated && (r.TaskIdx == 25 || r.TaskIdx == 26 || r.TaskIdx == 27)
			})
			if !hasSingleEnded {
				t.Fatalf("K=2 3 道超容见证未报出单端人员重叠: %+v", want)
			}
			hits.multiCapSingleEnded++
		} else {
			if slices.ContainsFunc(want, func(r wire.EvalOccIssueRow) bool {
				return r.Code == operatorOverlap && r.HasTask && (r.TaskIdx == 25 || r.TaskIdx == 26)
			}) {
				t.Fatalf("K=2 2 道允许见证误报人员重叠: %+v", want)
			}
			hits.multiCapAllowed++
		}
	default:
		t.Fatalf("双资源试调行 %d 的释放核对没报出问题: %+v", task, want)
	}
	for range cascadeFramesPerIteration {
		hits.add(randomCascade(rng).check(t))
	}
	return hits
}

// dualOccFrame 在 randomOccFrame 的占用段与持有者上追加一条自制试调行：它的预约同时占机台 m 与人员 o；再添一名别的工序在其中一样
// 上的持有者，于是按宿主口径重编（hostOccChecks）后这条试调行的释放核对核两样资源、至少报出一条问题（条数先超上限时整表不交出）。
// 同时追加 K=2 独立人员 2，交替注入 2 道允许与 3 道单端超容见证（工序 9/10/11、任务 25/26/27，均与 randomOccFrame 不冲突）。
func dualOccFrame(rng *rand.Rand) (wire.EvalRequest, uint32, bool) {
	const operation, task, holderOp = 7, 1, 8
	req := randomOccFrame(rng)
	req.OperatorCount = 3
	req.CalOperators = append(req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceActive, Shift: wire.CalShiftNone, MaxMachines: 2})
	req.QualOperators = append(req.QualOperators, wire.RcOperatorInputRow{})
	m, o := rng.IntN(2), rng.IntN(2)
	start := hm(8+int64(rng.IntN(5)), 0)
	req.OccIntervals = append(req.OccIntervals, seg(tp, operation, task, start, start+int64(1+rng.IntN(3))*hourUs, m, o))
	witnessOver := rng.IntN(2) == 0
	req.OccIntervals = append(req.OccIntervals,
		seg(tp, 9, 25, hm(8, 0), hm(10, 0), none, 2),
		seg(tp, 10, 26, hm(9, 0), hm(11, 0), none, 2),
	)
	if witnessOver {
		req.OccIntervals = append(req.OccIntervals, seg(tp, 11, 27, hm(9, 0), hm(10, 0), none, 2))
	}
	h := wire.EvalOccHolderRow{Kind: wire.OccHold(rng.IntN(2)), OperationIdx: holderOp}
	if rng.IntN(2) == 0 {
		h.HasMachine, h.MachineIdx = true, uint32(m)
	} else {
		h.HasOperator, h.OperatorIdx = true, uint32(o)
	}
	req.OccHolders = append(req.OccHolders, h)
	hostOccChecks(&req)
	return req, task, witnessOver
}

// hostOccChecks 按宿主口径重编 req 的释放核对、持有者与工序号：每条试调行按当前预约（试调预约段）实际占用的设备人员核释放，只留
// 至少一侧资源上有持有者的行，按任务号（试调行的行序）升序；持有者只编在某条释放核对用到的资源上；工序号按占用段、持有者、释放
// 核对的先后首次出现重编为 0..K-1。
func hostOccChecks(req *wire.EvalRequest) {
	holds := func(c wire.EvalOccCheckRow, h wire.EvalOccHolderRow) bool {
		return h.HasMachine && c.HasMachine && h.MachineIdx == c.MachineIdx ||
			h.HasOperator && c.HasOperator && h.OperatorIdx == c.OperatorIdx
	}
	req.OccChecks = nil
	for _, iv := range req.OccIntervals {
		c := wire.EvalOccCheckRow{
			TaskIdx: iv.TaskIdx, OperationIdx: iv.OperationIdx,
			HasMachine: iv.HasMachine, MachineIdx: iv.MachineIdx, HasOperator: iv.HasOperator, OperatorIdx: iv.OperatorIdx,
		}
		if iv.Role == tp && slices.ContainsFunc(req.OccHolders, func(h wire.EvalOccHolderRow) bool { return holds(c, h) }) {
			req.OccChecks = append(req.OccChecks, c)
		}
	}
	slices.SortFunc(req.OccChecks, func(a, b wire.EvalOccCheckRow) int { return cmp.Compare(a.TaskIdx, b.TaskIdx) })
	req.OccHolders = slices.DeleteFunc(req.OccHolders, func(h wire.EvalOccHolderRow) bool {
		return !slices.ContainsFunc(req.OccChecks, func(c wire.EvalOccCheckRow) bool { return holds(c, h) })
	})
	ids := map[uint32]uint32{}
	renumber := func(operation *uint32) {
		id, ok := ids[*operation]
		if !ok {
			id = uint32(len(ids))
			ids[*operation] = id
		}
		*operation = id
	}
	for i := range req.OccIntervals {
		renumber(&req.OccIntervals[i].OperationIdx)
	}
	for i := range req.OccHolders {
		renumber(&req.OccHolders[i].OperationIdx)
	}
	for i := range req.OccChecks {
		renumber(&req.OccChecks[i].OperationIdx)
	}
}

// mark 是可缺的时刻。
type mark struct {
	set bool
	us  int64
}

// or 取两者较晚者，缺的一侧不参与。
func (a mark) or(b mark) mark {
	if !a.set || b.set && b.us > a.us {
		return b
	}
	return a
}

// cascadeCase 是一帧合法顺延与它的工序结构：工序按下标即拓扑序，合并外协组是连续的几道工序、组内串成链；primaryOp 是被拖行的
// 工序，最后一道工序自成一行、是它的直接后道。
type cascadeCase struct {
	req       wire.EvalRequest
	preds     [][]int
	group     []int // 合并外协组号，不在组里为 -1
	rowOf     []int // 顺延行，没有行为 -1
	primaryOp int
}

func (c *cascadeCase) primaryGroup(op int) bool {
	g := c.group[c.primaryOp]
	return g >= 0 && c.group[op] == g
}

// merged：工序在非主组的合并外协组里，整组是一个顺延单元。
func (c *cascadeCase) merged(op int) bool { return c.group[op] >= 0 && !c.primaryGroup(op) }

// finishBounds 按顺延单元的完工口径，依拓扑序给出每道工序的进入下界 in（单元外直接前序完工下界之大者）、所在单元的进入下界 unitIn
// （非主组合并外协组取全组成员的进入下界之大者，其余同 in）与向后道交出的完工下界 fb。own 交出一道工序自己的完工（有行的取行的
// 完工，无槽工序取范围外完工，没有为缺），按工序序调用、调用时它的 in 与 unitIn 已定。被拖行交出自己的完工，在合并外协组里时再与 in
// 取大；主组其余成员不替用户挪，交出自己的完工与 in 之大者；非主组合并外协组整组交出成员完工之大者，没有成员有完工时透传 unitIn；
// 其余有完工的交出完工，没有的透传 in。
func (c *cascadeCase) finishBounds(own func(op int, in, unitIn mark) mark) (in, unitIn, fb []mark) {
	n := len(c.preds)
	in, unitIn, fb = make([]mark, n), make([]mark, n), make([]mark, n)
	for lo := 0; lo < n; {
		hi := lo + 1
		if c.merged(lo) {
			for hi < n && c.group[hi] == c.group[lo] {
				hi++
			}
		}
		var unit, out mark
		for op := lo; op < hi; op++ {
			for _, p := range c.preds[op] {
				if p < lo {
					in[op] = in[op].or(fb[p])
				}
			}
			unit = unit.or(in[op])
		}
		for op := lo; op < hi; op++ {
			unitIn[op] = unit
			o := own(op, in[op], unit)
			switch {
			case c.merged(op):
				out = out.or(o)
			case op == c.primaryOp && c.group[op] < 0:
				fb[op] = o
			case c.primaryGroup(op):
				fb[op] = o.or(in[op])
			case o.set:
				fb[op] = o
			default:
				fb[op] = in[op]
			}
		}
		if c.merged(lo) {
			if !out.set {
				out = unit
			}
			for op := lo; op < hi; op++ {
				fb[op] = out
			}
		}
		lo = hi
	}
	return in, unitIn, fb
}

// shiftStart 是 frame 日历上不早于 t、能在同一班内排下 work 的最早开工：周一至周五 08:00–17:00，work 不超过一班；零工时点事件
// 落在班内（不含下班时刻）。
func shiftStart(t, work int64) int64 {
	for {
		day := t / dayUs
		open, shut := day*dayUs+8*hourUs, day*dayUs+17*hourUs
		switch weekday := (day + 4) % 7; {
		case weekday == 0 || weekday == 6 || t >= shut || t+work > shut:
			t = (day+1)*dayUs + 8*hourUs
		case t < open:
			t = open
		default:
			return t
		}
	}
}

// randomCascade 按宿主口径随机拼一帧合法顺延：3–7 道工序，被拖行在前半段、恒有行、不受保护，宿主给它的结算开工与完工就是它的当前
// 区间；合并外协组成员共用组周期、整组对齐（偶有一名有行成员错后成分裂组），组内无槽成员可带组完工与组首开；其余工序是自制行（含零
// 工时点事件、暂停余段）、外协行或无槽工序（可带范围外完工与实际开工）；被拖行之外的行可能是已开工受保护（宿主已拒绝，首开不晚于
// 当前开工）或宿主已拒绝的行。直接前序只留同一直接前序集里不是别人祖先的工序（不带冗余的传递边）。一帧是同一批，准入放行的自制行
// 共用一个是否加急（外协与宿主已拒绝的行不加急）。各工序当前开工不早于单元外前序的完工下界（finishBounds 按当前区间求），自制行
// 落在同一班内；两名在用人员都在默认日历上，被拖行与被推挤的行恒可在视界内估时。最后一道（被拖行的直接后道）的自制行一半是暂停
// 余段。两类存量倒挂照样编帧：被拖行之外的暂停余段约一半的现安排排定在登记暂停之前，当前开工早于可重排时刻；被拖行原地不动的帧里，
// 最后一道的当前开工提早到被拖行的当前完工之前。
// 被拖行的估时口径与调整行相同（宿主就这样编帧）：自制时可能换到另一名人员（设备人员换了），外协时恒按设备人员没换；调整开工
// 1/6 原地不动，其余在当前开工前 4 小时到后 10 小时之间；最后一道是这种倒挂的暂停余段时约一半改为对准它，让被拖行的新完工落在它的
// 当前开工与（可重排时刻、当天下班）里较早者的正中（自制被拖行在同一班内排不下时不对准）；暂停余段不早于可重排时刻，零工时点事件
// 吸附到班内。
func randomCascade(rng *rand.Rand) cascadeCase {
	n := 3 + rng.IntN(5)
	c := cascadeCase{preds: make([][]int, n), group: slices.Repeat([]int{-1}, n), primaryOp: rng.IntN((n + 1) / 2)}
	ancestors := make([]uint16, n)
	// link 去掉 op 的直接前序集里是另一名直接前序祖先的工序，再记下 op 的祖先。
	link := func(op int) {
		preds := c.preds[op]
		var direct []int
		for _, p := range preds {
			if !slices.ContainsFunc(preds, func(q int) bool { return ancestors[q]&(1<<p) != 0 }) {
				direct = append(direct, p)
			}
		}
		c.preds[op] = direct
		for _, p := range direct {
			ancestors[op] |= 1<<p | ancestors[p]
		}
	}
	groups := 0
	for lo := 0; lo < n-1; {
		size := 1
		if room := n - 1 - lo; room >= 2 && rng.IntN(2) == 0 {
			size = 2 + rng.IntN(min(room, 3)-1)
		}
		for op := lo; op < lo+size; op++ {
			if size > 1 {
				c.group[op] = groups
			}
			if op > lo {
				c.preds[op] = []int{op - 1}
			} else {
				for range rng.IntN(3) {
					if p := rng.IntN(max(lo, 1)); p < lo && !slices.Contains(c.preds[op], p) {
						c.preds[op] = append(c.preds[op], p)
					}
				}
			}
			link(op)
		}
		if size > 1 {
			groups++
		}
		lo += size
	}
	last := n - 1
	c.preds[last] = []int{c.primaryOp}
	if p := rng.IntN(last); p != c.primaryOp && ancestors[p]&(1<<c.primaryOp) == 0 && rng.IntN(2) == 0 {
		c.preds[last] = append(c.preds[last], p)
	}
	link(last)
	arranged := make([]bool, n)
	for op := range n {
		arranged[op] = op == c.primaryOp || op == last || rng.IntN(3) != 0
	}
	// 被拖行的调整：stay 时原地不动；自制被拖行 retarget 时换到另一名人员，否则 unchanged 时宿主判设备人员没换。
	stay, retarget, unchanged, urgent := rng.IntN(6) == 0, rng.IntN(3) == 0, rng.IntN(2) == 0, rng.IntN(4) == 0
	samePair := func(primary wire.EvalCascadeRow) bool { return primary.External || !retarget && unchanged }

	req := frame(wire.EvalModeCascadeDrag, 0, 2)
	ops := make([]wire.EvalCascadeOpRow, n)
	var rows []wire.EvalCascadeRow
	c.rowOf = slices.Repeat([]int{-1}, n)
	slack := func() int64 { return int64(rng.IntN(5)) * halfHourUs }
	var groupLower, groupStart, groupCycle int64
	c.finishBounds(func(op int, in, unitIn mark) mark {
		lower := hm(8, 0)
		if in.set {
			lower = max(lower, in.us)
		}
		o := &ops[op]
		mayGuard := op != c.primaryOp
		if g := c.group[op]; g >= 0 {
			o.HasGroup, o.GroupIdx = true, uint32(g)
			if op == 0 || c.group[op-1] != g {
				groupLower = hm(8, 0)
				if unitIn.set {
					groupLower = max(groupLower, unitIn.us)
				}
				groupStart, groupCycle = groupLower+slack(), int64(1+rng.IntN(8))*hourUs
			}
			if !arranged[op] {
				var end mark
				if rng.IntN(2) == 0 {
					o.HasOutsideEnd, o.OutsideEndUs = true, groupStart+groupCycle
					end = mark{set: true, us: o.OutsideEndUs}
				}
				if rng.IntN(4) == 0 {
					o.HasStarted, o.StartedAtUs = true, groupStart
				}
				return end
			}
			start := groupStart
			if rng.IntN(4) == 0 {
				start += int64(1+rng.IntN(4)) * halfHourUs
			}
			row := ext(uint32(op), start, start+groupCycle)
			if mayGuard && rng.IntN(5) == 0 {
				first := max(groupLower, start-int64(rng.IntN(3))*halfHourUs)
				o.HasStarted, o.StartedAtUs = true, first
				row = refused(row)
				row.Protected, row.SettledStartUs = true, first
			}
			c.rowOf[op] = len(rows)
			rows = append(rows, row)
			return mark{set: true, us: row.FinishUs}
		}
		begin := lower + slack()
		if !arranged[op] {
			var end mark
			if rng.IntN(2) == 0 {
				o.HasStarted, o.StartedAtUs = true, begin
			}
			if rng.IntN(2) == 0 {
				o.HasOutsideEnd, o.OutsideEndUs = true, begin+int64(1+rng.IntN(4))*hourUs
				end = mark{set: true, us: o.OutsideEndUs}
			}
			return end
		}
		if op == last {
			if p := rows[c.rowOf[c.primaryOp]]; stay && samePair(p) {
				begin = max(hm(8, 0), p.CurEndUs-int64(1+rng.IntN(4))*halfHourUs)
			}
		}
		var row wire.EvalCascadeRow
		started := mark{}
		if rng.IntN(3) == 0 {
			if mayGuard && rng.IntN(5) == 0 {
				started = mark{set: true, us: begin}
				begin += slack()
			}
			row = ext(uint32(op), begin, begin+int64(1+rng.IntN(8))*hourUs)
		} else {
			work := int64(1+rng.IntN(6)) * halfHourUs
			if rng.IntN(8) == 0 {
				work = 0
			}
			var release mark
			var start int64
			switch k := rng.IntN(4); {
			case k == 0 || op == last && k == 2:
				if mayGuard && rng.IntN(2) == 0 {
					start = shiftStart(begin, work)
					started = mark{set: true, us: start + int64(2+rng.IntN(6))*halfHourUs}
					release = mark{set: true, us: started.us + int64(1+rng.IntN(10))*halfHourUs}
				} else {
					started = mark{set: true, us: begin}
					release = mark{set: true, us: begin + int64(1+rng.IntN(4))*halfHourUs}
					begin = max(begin+slack(), release.us)
					start = shiftStart(begin, work)
				}
			case k == 1 && mayGuard:
				started = mark{set: true, us: begin}
				begin += slack()
				start = shiftStart(begin, work)
			default:
				start = shiftStart(begin, work)
			}
			row = inner(uint32(op), start, start+work)
			row.HasPause, row.PauseReleaseUs = release.set, release.us
			row.OperatorIdx, row.Urgent = uint32(rng.IntN(2)), urgent
		}
		if started.set {
			o.HasStarted, o.StartedAtUs = true, started.us
		}
		switch {
		case op == c.primaryOp:
			// 被拖行的结算开工就是当前开工。
		case started.set:
			row.SettledStartUs = started.us
			if !row.HasPause {
				row = refused(row)
				row.Protected = true
			}
		case rng.IntN(10) == 0:
			row = refused(row)
		}
		c.rowOf[op] = len(rows)
		rows = append(rows, row)
		return mark{set: true, us: row.FinishUs}
	})

	order := rng.Perm(len(rows))
	req.CascadeRows = make([]wire.EvalCascadeRow, len(rows))
	for i, r := range order {
		req.CascadeRows[r] = rows[i]
	}
	for op, r := range c.rowOf {
		if r >= 0 {
			c.rowOf[op] = order[r]
		}
	}
	for op, o := range ops {
		o.PredCount = uint32(len(c.preds[op]))
		req.CascadeOps = append(req.CascadeOps, o)
		for _, p := range c.preds[op] {
			req.CascadePreds = append(req.CascadePreds, wire.EvalIndexRow{Idx: uint32(p)})
		}
	}
	req.CascadePrimaryRow = uint32(c.rowOf[c.primaryOp])
	primary := &req.CascadeRows[req.CascadePrimaryRow]
	drag := wire.EvalAdjustmentRow{External: primary.External, Urgent: primary.Urgent, OperatorIdx: primary.OperatorIdx, WorkUs: primary.WorkUs}
	req.CascadePrimaryUnchanged = samePair(*primary)
	if !primary.External && retarget {
		drag.OperatorIdx = 1 - primary.OperatorIdx
		primary.OperatorIdx = drag.OperatorIdx
	}
	drag.StartUs = primary.CurStartUs
	if !stay {
		drag.StartUs += int64(rng.IntN(29)-8) * halfHourUs
		if tail := req.CascadeRows[c.rowOf[last]]; tail.HasPause && tail.CurStartUs < req.CascadeOps[last].StartedAtUs && rng.IntN(2) == 0 {
			shut := tail.CurStartUs/dayUs*dayUs + 17*hourUs
			if upper := min(req.CascadeOps[last].StartedAtUs, shut); tail.CurStartUs < upper {
				end := tail.CurStartUs + (upper-tail.CurStartUs+1)/2
				if start := end - primary.WorkUs; primary.External ||
					shiftStart(start, primary.WorkUs) == start && (!primary.HasPause || start >= primary.PauseReleaseUs) {
					drag.StartUs = start
				}
			}
		}
	}
	if primary.HasPause {
		drag.StartUs = max(drag.StartUs, primary.PauseReleaseUs)
	}
	if !primary.External && primary.WorkUs == 0 {
		drag.StartUs = shiftStart(drag.StartUs, 0)
	}
	req.Adjustments = []wire.EvalAdjustmentRow{drag}
	c.req = req
	return c
}

// check 跑一帧顺延并核对结论，交出命中的分支。
func (c cascadeCase) check(t testing.TB) evalFuzzHits {
	t.Helper()
	env, rejection, ok := model.AdmitEval(c.req)
	if !ok {
		t.Fatalf("合法顺延帧被 model 拒绝: code=%d subject=%d\n%+v", rejection.Code, rejection.SubjectIdx, c.req)
	}
	resp, rejection, ok := Run(c.req)
	if !ok {
		t.Fatalf("合法顺延帧被拒绝: code=%d subject=%d\n%+v", rejection.Code, rejection.SubjectIdx, c.req)
	}
	if len(resp.AdjustResults) != 1 || resp.AdjustResults[0].Outcome != wire.AdjustApplied {
		t.Fatalf("被拖行恒可估时: %+v\n%+v", resp.AdjustResults, c.req)
	}
	rows, ops := c.req.CascadeRows, c.req.CascadeOps
	drag, primary := resp.AdjustResults[0], rows[c.req.CascadePrimaryRow]
	var hits evalFuzzHits
	if c.req.CascadePrimaryUnchanged && c.req.Adjustments[0].StartUs == primary.CurStartUs && drag.EndUs == primary.CurEndUs {
		if resp.CascadeBlocked || resp.CascadeApplied != nil {
			t.Fatalf("设备人员没换、区间也没变却顺延了: blocked=%t %+v\n%+v", resp.CascadeBlocked, resp.CascadeApplied, c.req)
		}
		if rows[c.rowOf[len(c.preds)-1]].CurStartUs < primary.CurEndUs {
			hits.inPlace++
		}
		return hits
	}
	if resp.CascadeBlocked {
		idx := int(resp.CascadeBlockIdx)
		switch {
		case resp.CascadeApplied != nil:
			t.Fatalf("阻断时交出了顺延结果 %+v\n%+v", resp.CascadeApplied, c.req)
		case resp.CascadeBlockKind == wire.CascadeBlockRowRejected && idx < len(rows) && rows[idx].Blocked:
			hits.rowRejected++
		case resp.CascadeBlockKind == wire.CascadeBlockRowStarted && idx < len(rows) && !rows[idx].Blocked && ops[rows[idx].OpIdx].HasStarted:
			hits.rowStarted++
		case resp.CascadeBlockKind == wire.CascadeBlockUnarrangedStarted && idx < len(ops) && c.rowOf[idx] < 0 && ops[idx].HasStarted:
			hits.unarrangedStarted++
		default:
			t.Fatalf("阻断对象不对: kind=%d idx=%d\n%+v", resp.CascadeBlockKind, idx, c.req)
		}
		return hits
	}
	hits.unblocked++
	start, finish := make([]int64, len(rows)), make([]int64, len(rows))
	for r, row := range rows {
		start[r], finish[r] = row.CurStartUs, row.FinishUs
	}
	opOf := make([]int, len(rows))
	for op, r := range c.rowOf {
		if r >= 0 {
			opOf[r] = op
		}
	}
	moved := make([]bool, len(rows))
	for _, a := range resp.CascadeApplied {
		r := int(a.RowIdx)
		if r >= len(rows) || moved[r] || opOf[r] == c.primaryOp || c.primaryGroup(opOf[r]) || rows[r].Blocked {
			t.Fatalf("套用了不该挪的行 %+v\n%+v", a, c.req)
		}
		row := rows[r]
		if a.StartUs < row.CurStartUs {
			t.Fatalf("行 %d 被反向拉早到 %d（当前 %d）\n%+v", r, a.StartUs, row.CurStartUs, c.req)
		}
		if row.External {
			if a.EndUs-a.StartUs != row.WorkUs {
				t.Fatalf("外协行 %d 套用 %+v 与周期 %d 不符\n%+v", r, a, row.WorkUs, c.req)
			}
		} else {
			operator := env.CascadeOperator(r)
			if env.DurationVerdict(operator, row.Urgent, a.StartUs, a.EndUs, row.WorkUs) != wire.DurMatches ||
				env.WorkingUsBetween(operator, row.Urgent, a.StartUs, a.EndUs) != row.WorkUs {
				t.Fatalf("自制行 %d 套用 %+v 与日历工时 %d 不符\n%+v", r, a, row.WorkUs, c.req)
			}
		}
		moved[r], start[r], finish[r] = true, a.StartUs, a.EndUs
		hits.pushed++
	}
	in, unitIn, _ := c.finishBounds(func(op int, _, _ mark) mark {
		switch r := c.rowOf[op]; {
		case op == c.primaryOp:
			return mark{set: true, us: drag.EndUs}
		case r >= 0:
			return mark{set: true, us: finish[r]}
		case ops[op].HasOutsideEnd:
			return mark{set: true, us: ops[op].OutsideEndUs}
		}
		return mark{}
	})
	edges := 0
	for op := range c.preds {
		if op == c.primaryOp || c.primaryGroup(op) {
			continue
		}
		guard := in[op]
		if c.merged(op) {
			guard = unitIn[op]
		}
		r := c.rowOf[op]
		if r < 0 {
			if o := ops[op]; o.HasStarted && guard.set && o.StartedAtUs < guard.us {
				t.Fatalf("已开工的无槽工序 %d 被推过实际开工 %d（下界 %d）\n%+v", op, o.StartedAtUs, guard.us, c.req)
			}
			continue
		}
		row := rows[r]
		if in[op].set {
			edges++
			if start[r] < in[op].us {
				t.Fatalf("行 %d 开工 %d 早于单元外前序完工下界 %d\n%+v\n%+v", r, start[r], in[op].us, resp.CascadeApplied, c.req)
			}
		}
		if o := ops[op]; o.HasStarted && guard.set && o.StartedAtUs < guard.us {
			t.Fatalf("已开工的有行工序 %d（行 %d）首开 %d 被推过（下界 %d）\n%+v", op, r, o.StartedAtUs, guard.us, c.req)
		}
		if row.Protected && guard.set && row.SettledStartUs < guard.us {
			t.Fatalf("受保护行 %d 首开 %d 被推过（下界 %d）\n%+v", r, row.SettledStartUs, guard.us, c.req)
		}
		if !moved[r] || !row.HasPause {
			continue
		}
		if start[r] < row.PauseReleaseUs {
			t.Fatalf("被推的暂停余段 %d 开工 %d 早于可重排时刻 %d\n%+v", r, start[r], row.PauseReleaseUs, c.req)
		}
		// 推挤目标早于可重排时刻、从目标按日历本可更早开工时，套用开工由可重排时刻决定。
		target := max(in[op].us, row.CurStartUs)
		if slot, _, ok := env.Forward(env.CascadeOperator(r), row.Urgent, target, row.WorkUs); ok && slot < row.PauseReleaseUs {
			hits.pausedRelease++
		}
	}
	if edges == 0 {
		t.Fatalf("没有核到任何前序下界\n%+v", c.req)
	}
	for lo := 0; lo < len(c.preds); lo++ {
		if !c.merged(lo) || lo > 0 && c.group[lo-1] == c.group[lo] {
			continue
		}
		var members []int
		for op := lo; op < len(c.preds) && c.group[op] == c.group[lo]; op++ {
			if c.rowOf[op] >= 0 {
				members = append(members, c.rowOf[op])
			}
		}
		if len(members) < 2 || !slices.ContainsFunc(members, func(r int) bool { return moved[r] }) {
			continue
		}
		for _, r := range members {
			if start[r] != start[members[0]] || finish[r] != finish[members[0]] {
				t.Fatalf("合并外协组 %d 被推后没有整组对齐: %+v\n%+v", c.group[lo], resp.CascadeApplied, c.req)
			}
		}
		hits.aligned++
	}
	return hits
}
