package eval

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 试调草稿的占用核对：现场资源编号缺失时先报一条资源未知；再逐个资源桶做扫描线配对；最后逐条释放核对报释放未知与
// 占用时间不完整。
// 每条问题按 (问题码, 任务对) 去重、保留首次出现的顺序（任务与关联任务都有时是无序对）；去重后的第 limit+1 条问题一产生，
// 整条链立即停下。去重的查与记都是 O(1)：任务号先压成密号，只带任务的问题按密号记码位集，任务对按两级位图记。

// trialRole 是试调行的占用：预约与已完工实绩。
func trialRole(r wire.OccRole) bool {
	return r == wire.OccRoleTrialPlanned || r == wire.OccRoleTrialActual
}

// actualRole 是历史实占：已完工的试调行、范围外已完工工序与其余真实生产。它们彼此重叠是现场真实发生过的，不配对。
func actualRole(r wire.OccRole) bool {
	return r == wire.OccRoleTrialActual || r == wire.OccRoleOutsideActual || r == wire.OccRoleActual
}

// holdCodes 是两种持有者各自的未证问题码，下标是 wire.OccHold。
var holdCodes = [...]wire.ViolationCode{
	wire.OccHoldRelease:  wire.ViolationExecutionReleaseUnknown,
	wire.OccHoldInterval: wire.ViolationExecutionIntervalUnknown,
}

// holder 是一个资源上一种持有者集合的摘要：非空时 op 是首个持有工序，multi 表示不止一道工序。
type holder struct {
	held  bool
	op    uint32
	multi bool
}

// add 登记一名持有者：宿主在同一资源上的同种持有者里每道工序只发一行，所以第二次登记就是第二道工序。
func (h *holder) add(op uint32) {
	if !h.held {
		h.held, h.op = true, op
		return
	}
	h.multi = true
}

// blocks：持有者非空，且不止一道工序或唯一的持有者不是工序 op 自己。
func (h holder) blocks(op uint32) bool { return h.held && (h.multi || h.op != op) }

// 任务对位图：pair 只承载设备重叠与人员重叠两种码，每个无序任务对占 2 bit（码差 0、1 就是对内的位）。一页覆盖同一较小密号下
// 2048 个连续的较大密号，按 (较小密号, 较大密号>>11) 在目录里登记 1-based 页号，0 表示这一格的页还没触达。
const (
	pairPageShift = 11
	pairPageMask  = 1<<pairPageShift - 1
)

type pairPage [2 << pairPageShift / 64]uint64

// occSink 收集占用问题并去重。任务密号是试调行号在 tasks 里的下标；intervalTask、checkTask 是每条试调占用段与每条释放核对
// 的任务密号（非试调段不带任务，记 0、不读）。
type occSink struct {
	limit        int
	tasks        []uint32 // 本帧出现的试调行号，升序去重
	intervalTask []int
	checkTask    []int
	singles      []uint32 // 按任务密号：已出过的只带任务的问题码位集
	pageCols     int      // 目录每个较小密号一行的格数
	pairDir      []uint32 // 第 lo*pageCols + hi>>pairPageShift 格是 (lo, hi) 所在页的 1-based 页号
	pages        []pairPage
	issues       []wire.EvalOccIssueRow
}

// occupancy 给出去重后的占用问题；条数超过 MaxOccupancyIssues 时第二个返回值为 true，不交出问题表。
func occupancy(env *model.Env, req *wire.EvalRequest) ([]wire.EvalOccIssueRow, bool) {
	s := newOccSink(req)
	if !s.collect(env, req) {
		return nil, true
	}
	return s.issues, false
}

// collect 依次报资源未知、逐桶扫描、释放核对；任一步超过上限即返回 false，后续步骤不再执行。
func (s *occSink) collect(env *model.Env, req *wire.EvalRequest) bool {
	if req.OccResourceUnknown && !s.emit(wire.EvalOccIssueRow{Code: wire.ViolationExecutionResourceUnknown}) {
		return false
	}
	intervals := req.OccIntervals
	buckets, order := occupancyBuckets(env, len(intervals))
	for _, r := range order {
		if cap := int(env.Capacity(r)); cap > 0 && !s.scan(env.IsMachine(r), cap, intervals, buckets[r]) {
			return false
		}
	}
	return s.unproven(env, req)
}

// newOccSink 一次压密本帧的任务号，并给每条试调占用段与释放核对记下任务密号，扫描与核对时不再查找。
func newOccSink(req *wire.EvalRequest) *occSink {
	var tasks []uint32
	for _, iv := range req.OccIntervals {
		if trialRole(iv.Role) {
			tasks = append(tasks, iv.TaskIdx)
		}
	}
	for _, c := range req.OccChecks {
		tasks = append(tasks, c.TaskIdx)
	}
	slices.Sort(tasks)
	tasks = slices.Compact(tasks)
	dense := func(task uint32) int {
		k, _ := slices.BinarySearch(tasks, task)
		return k
	}
	intervalTask := make([]int, len(req.OccIntervals))
	for i, iv := range req.OccIntervals {
		if trialRole(iv.Role) {
			intervalTask[i] = dense(iv.TaskIdx)
		}
	}
	checkTask := make([]int, len(req.OccChecks))
	for i, c := range req.OccChecks {
		checkTask[i] = dense(c.TaskIdx)
	}
	n := len(tasks)
	cols := (n + pairPageMask) >> pairPageShift
	return &occSink{
		limit:        int(req.MaxOccupancyIssues),
		tasks:        tasks,
		intervalTask: intervalTask,
		checkTask:    checkTask,
		singles:      make([]uint32, n),
		pageCols:     cols,
		pairDir:      make([]uint32, n*cols),
	}
}

// occupancyBuckets 把占用段落进它的设备、人员两个桶（缺的一侧不占），桶内保持行序；order 是桶按行序首次被触及的顺序，
// 同一行先设备后人员。
func occupancyBuckets(env *model.Env, n int) ([][]int, []model.ResourceID) {
	buckets := make([][]int, env.ResourceCount())
	var order []model.ResourceID
	for i := range n {
		m, o := env.OccIntervalResources(i)
		for _, r := range [...]model.ResourceID{m, o} {
			if r == model.NoResource {
				continue
			}
			if len(buckets[r]) == 0 {
				order = append(order, r)
			}
			buckets[r] = append(buckets[r], i)
		}
	}
	return buckets, order
}

// emit 记下一条去重后的新问题；条数超过上限时返回 false，调用方立即停下。
func (s *occSink) emit(row wire.EvalOccIssueRow) bool {
	s.issues = append(s.issues, row)
	return len(s.issues) <= s.limit
}

// single 记一条只带任务（密号 k）的问题，同码同任务只记首次。
func (s *occSink) single(code wire.ViolationCode, k int) bool {
	bit := uint32(1) << code
	if s.singles[k]&bit != 0 {
		return true
	}
	s.singles[k] |= bit
	return s.emit(wire.EvalOccIssueRow{Code: code, HasTask: true, TaskIdx: s.tasks[k]})
}

// pair 记一条带任务（密号 a）与关联任务（密号 b）的问题，code 是设备重叠或人员重叠；同码的无序任务对只记首次，
// 交出首次的先后。页在任务对第一次落进它的格时才分配。
func (s *occSink) pair(code wire.ViolationCode, a, b int) bool {
	lo, hi := min(a, b), max(a, b)
	cell := lo*s.pageCols + hi>>pairPageShift
	if s.pairDir[cell] == 0 {
		s.pages = append(s.pages, pairPage{})
		s.pairDir[cell] = uint32(len(s.pages))
	}
	page := s.pairDir[cell] - 1
	bit := (hi&pairPageMask)<<1 | int(code-wire.ViolationMachineOverlap)
	word, mask := bit>>6, uint64(1)<<(bit&63)
	if s.pages[page][word]&mask != 0 {
		return true
	}
	s.pages[page][word] |= mask
	return s.emit(wire.EvalOccIssueRow{Code: code, HasTask: true, TaskIdx: s.tasks[a], HasRelated: true, RelatedTaskIdx: s.tasks[b]})
}

// occPools 是一个资源桶扫描线上按角色分开的四个活动池，池内按到达先后：active 收全部段，planned 收预约（试调预约与
// 范围外预约），trial 收试调段（预约与实绩），trialPlanned 只收试调预约。
type occPools struct {
	active, planned, trial, trialPlanned []int
}

// arrive 让段 k 到达：按角色只清扫唯一的目标池（移走结束不晚于 k 开工的段，其余保持到达先后），交出清扫后的目标池供配对，
// 再把 k 登记进它所属的池——试调预约查全部活动段、进四个池；试调实绩只查预约、进 active 与 trial；范围外预约只查试调段、
// 进 active 与 planned；范围外实绩与其余真实生产只查试调预约、只进 active，历史实占之间从不相遇。
// 交出的切片长度已定，登记的追加不改变它的内容。
func (p *occPools) arrive(intervals []wire.EvalOccIntervalRow, k int) []int {
	start := intervals[k].StartUs
	var target []int
	switch intervals[k].Role {
	case wire.OccRoleTrialPlanned:
		p.active = sweep(intervals, p.active, start)
		target = p.active
		p.active, p.planned, p.trial, p.trialPlanned = append(p.active, k), append(p.planned, k), append(p.trial, k), append(p.trialPlanned, k)
	case wire.OccRoleTrialActual:
		p.planned = sweep(intervals, p.planned, start)
		target = p.planned
		p.active, p.trial = append(p.active, k), append(p.trial, k)
	case wire.OccRoleOutsidePlanned:
		p.trial = sweep(intervals, p.trial, start)
		target = p.trial
		p.active, p.planned = append(p.active, k), append(p.planned, k)
	case wire.OccRoleOutsideActual, wire.OccRoleActual:
		p.trialPlanned = sweep(intervals, p.trialPlanned, start)
		target = p.trialPlanned
		p.active = append(p.active, k)
	}
	return target
}

func sweep(intervals []wire.EvalOccIntervalRow, pool []int, startUs int64) []int {
	return slices.DeleteFunc(pool, func(j int) bool { return intervals[j].EndUs <= startUs })
}

// scan 扫一个资源桶；桶里有试调段、也有非历史实占段才可能配出问题。cap == 1 保持角色池二元无序对逻辑；
// cap > 1 按工序归并执行 O(n log n) 同刻事件扫描判定三类超容区间，对命中试调任务发单端问题（HasTask=true, HasRelated=false）。
// 超过上限即返回 false。
func (s *occSink) scan(machine bool, cap int, intervals []wire.EvalOccIntervalRow, segs []int) bool {
	if !slices.ContainsFunc(segs, func(k int) bool { return trialRole(intervals[k].Role) }) ||
		!slices.ContainsFunc(segs, func(k int) bool { return !actualRole(intervals[k].Role) }) {
		return true
	}
	overlap := wire.ViolationOperatorOverlap
	if machine {
		overlap = wire.ViolationMachineOverlap
	}
	if cap > 1 {
		return s.scanMultiCap(overlap, cap, intervals, segs)
	}
	slices.SortStableFunc(segs, func(a, b int) int {
		return cmp.Or(cmp.Compare(intervals[a].StartUs, intervals[b].StartUs), cmp.Compare(intervals[a].EndUs, intervals[b].EndUs))
	})
	var pools occPools
	for _, k := range segs {
		trial := trialRole(intervals[k].Role)
		for _, j := range pools.arrive(intervals, k) {
			if intervals[j].OperationIdx == intervals[k].OperationIdx {
				continue
			}
			t, o := j, k
			if trial {
				t, o = k, j
			}
			if !s.pairIssues(intervals, overlap, t, o) {
				return false
			}
		}
	}
	return true
}

type occEventKind uint8

const (
	occEventPlanned occEventKind = iota
	occEventHistory
	occEventArrange
)

type occEvent struct {
	at    int64
	delta int
	kind  occEventKind
}

func mergeSpans(xs []calendar.Span) []calendar.Span {
	if len(xs) <= 1 {
		return xs
	}
	slices.SortFunc(xs, func(a, b calendar.Span) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.EndUs, b.EndUs))
	})
	out := xs[:1]
	for _, s := range xs[1:] {
		if last := &out[len(out)-1]; s.StartUs <= last.EndUs {
			last.EndUs = max(last.EndUs, s.EndUs)
		} else {
			out = append(out, s)
		}
	}
	return out
}

func subtractSpans(base, sub []calendar.Span) []calendar.Span {
	var out []calendar.Span
	for _, b := range base {
		cur := b.StartUs
		for _, s := range sub {
			if hi := min(b.EndUs, s.StartUs); cur < hi {
				out = append(out, calendar.Span{StartUs: cur, EndUs: hi})
			}
			cur = max(cur, s.EndUs)
		}
		if cur < b.EndUs {
			out = append(out, calendar.Span{StartUs: cur, EndUs: b.EndUs})
		}
	}
	return out
}

func appendMergedSpan(dst []calendar.Span, lo, hi int64) []calendar.Span {
	if n := len(dst); n > 0 && dst[n-1].EndUs == lo {
		dst[n-1].EndUs = hi
		return dst
	}
	return append(dst, calendar.Span{StartUs: lo, EndUs: hi})
}

func spansIntersect(spans []calendar.Span, lo, hi int64) bool {
	if len(spans) == 0 {
		return false
	}
	k := sort.Search(len(spans), func(i int) bool { return spans[i].EndUs > lo })
	return k < len(spans) && spans[k].StartUs < hi
}

// scanMultiCap 在 cap > 1 的资源桶上按工序归并并执行 O(n log n) 同刻事件扫描：
// 涉计划超容判据为 P > 0 && P + H > cap（记 q > 0）；q > 0 && R >= 2 命中的试调段发 overlap 单端问题，
// q > 0 && H > 0 命中的试调预约段发 ViolationExecutionResourceOverlap 单端问题。
func (s *occSink) scanMultiCap(overlap wire.ViolationCode, cap int, intervals []wire.EvalOccIntervalRow, segs []int) bool {
	byOp := slices.Clone(segs)
	slices.SortFunc(byOp, func(a, b int) int {
		return cmp.Compare(intervals[a].OperationIdx, intervals[b].OperationIdx)
	})
	var events []occEvent
	var pSpans, aSpans, rSpans []calendar.Span
	appendEvents := func(xs []calendar.Span, kind occEventKind) {
		for _, sp := range xs {
			events = append(events, occEvent{sp.StartUs, 1, kind}, occEvent{sp.EndUs, -1, kind})
		}
	}
	for lo := 0; lo < len(byOp); {
		op := intervals[byOp[lo]].OperationIdx
		hi := lo + 1
		for hi < len(byOp) && intervals[byOp[hi]].OperationIdx == op {
			hi++
		}
		pSpans, aSpans, rSpans = pSpans[:0], aSpans[:0], rSpans[:0]
		for _, k := range byOp[lo:hi] {
			iv := intervals[k]
			sp := calendar.Span{StartUs: iv.StartUs, EndUs: iv.EndUs}
			if actualRole(iv.Role) {
				aSpans = append(aSpans, sp)
			} else {
				pSpans = append(pSpans, sp)
			}
			if iv.Role != wire.OccRoleActual {
				rSpans = append(rSpans, sp)
			}
		}
		pSpans = mergeSpans(pSpans)
		aSpans = mergeSpans(aSpans)
		hSpans := subtractSpans(aSpans, pSpans)
		rSpans = mergeSpans(rSpans)
		appendEvents(pSpans, occEventPlanned)
		appendEvents(hSpans, occEventHistory)
		appendEvents(rSpans, occEventArrange)
		lo = hi
	}
	slices.SortFunc(events, func(a, b occEvent) int { return cmp.Compare(a.at, b.at) })
	var overlapSpans, execSpans []calendar.Span
	pCount, hCount, rCount := 0, 0, 0
	for i := 0; i < len(events); {
		t := events[i].at
		for i < len(events) && events[i].at == t {
			switch events[i].kind {
			case occEventPlanned:
				pCount += events[i].delta
			case occEventHistory:
				hCount += events[i].delta
			case occEventArrange:
				rCount += events[i].delta
			}
			i++
		}
		if i < len(events) && pCount > 0 && pCount+hCount > cap {
			next := events[i].at
			if rCount >= 2 {
				overlapSpans = appendMergedSpan(overlapSpans, t, next)
			}
			if hCount > 0 {
				execSpans = appendMergedSpan(execSpans, t, next)
			}
		}
	}
	if len(overlapSpans) == 0 && len(execSpans) == 0 {
		return true
	}
	for _, k := range segs {
		iv := intervals[k]
		if !trialRole(iv.Role) {
			continue
		}
		task := s.intervalTask[k]
		if spansIntersect(overlapSpans, iv.StartUs, iv.EndUs) && !s.single(overlap, task) {
			return false
		}
		if iv.Role == wire.OccRoleTrialPlanned && spansIntersect(execSpans, iv.StartUs, iv.EndUs) &&
			!s.single(wire.ViolationExecutionResourceOverlap, task) {
			return false
		}
	}
	return true
}

// pairIssues 配对试调段 t 与重叠的另一段 o（都是占用段下标）。o 是范围外占用或真实生产时，o 不是其余真实生产就是安排重叠，
// o 是历史实占就是与真实生产资源占用重叠；o 也是试调段时是一对安排重叠，其中一方是已完工实绩时另记计划那一方与真实生产重叠。
// 超过上限即返回 false，同一配对的后一条问题不再产生。
func (s *occSink) pairIssues(intervals []wire.EvalOccIntervalRow, overlap wire.ViolationCode, t, o int) bool {
	task, role := s.intervalTask[t], intervals[o].Role
	if !trialRole(role) {
		if role != wire.OccRoleActual && !s.single(overlap, task) {
			return false
		}
		if actualRole(role) {
			return s.single(wire.ViolationExecutionResourceOverlap, task)
		}
		return true
	}
	related := s.intervalTask[o]
	if !s.pair(overlap, task, related) {
		return false
	}
	switch {
	case intervals[t].Role == wire.OccRoleTrialActual:
		return s.single(wire.ViolationExecutionResourceOverlap, related)
	case role == wire.OccRoleTrialActual:
		return s.single(wire.ViolationExecutionResourceOverlap, task)
	}
	return true
}

// unproven 逐条释放核对：先设备后人员、每种资源先释放未知后占用时间不完整，该资源上这种持有者非空、且不只是本行工序自己时
// 报一条。没有核对行时什么也不报（宿主只给至少一种资源上有持有者的行发核对）；超过上限即返回 false。
func (s *occSink) unproven(env *model.Env, req *wire.EvalRequest) bool {
	if len(req.OccChecks) == 0 {
		return true
	}
	var holders [len(holdCodes)][]holder
	for kind := range holders {
		holders[kind] = make([]holder, env.ResourceCount())
	}
	for i, h := range req.OccHolders {
		holders[h.Kind][env.OccHolderResource(i)].add(h.OperationIdx)
	}
	for i, c := range req.OccChecks {
		m, o := env.OccCheckResources(i)
		for _, r := range [...]model.ResourceID{m, o} {
			if r == model.NoResource {
				continue
			}
			for kind, code := range holdCodes {
				if holders[kind][r].blocks(c.OperationIdx) && !s.single(code, s.checkTask[i]) {
					return false
				}
			}
		}
	}
	return true
}
