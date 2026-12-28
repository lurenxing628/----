package project

import (
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 超期诊断（BitDelayDiagnosis）：消费 BitDeliveryVerdict 的批次判定，对超期、未齐、待料或交期异常批次产出
// 结构化微秒时间账、容量不足证明与 Top-3 紧接复核焦点。观察范围 [AnchorUs, max(AnchorUs, FinishUs)) 与
// req.Windows 解耦，仅将落在日历可查视界 [dayStart(FirstDay+1), dayStart(LastDay+1)) 内的子段送入 cal.Project，
// 越界子段诚实标为日历不可证。

const (
	delayDayUs           = int64(86_400_000_000)
	allDelayMissingBits  = uint16(0x00FF)
	maxDelayFocusMembers = 16
	maxDelayProofs       = 16
)

type delayNodeSpan struct {
	startUs int64
	endUs   int64
}

// delaySuperNode 是按 GroupPlusOne > 0 收缩合并外协组后的工艺超节点；未分组节点为单成员超节点。
type delaySuperNode struct {
	repNode      uint32
	groupPlusOne uint32
	allActual    bool
	span         delayNodeSpan
	members      []uint32
	preds        []int
	succs        []int
}

// delayTargetGraph 是目标批次通过外协组收缩与无环准入后的超节点 DAG 及 Kahn 拓扑序。
type delayTargetGraph struct {
	nodes []delaySuperNode
	topo  []int
}

// delayInput 是通过准入的诊断表偏移索引与收缩后工艺图，计算阶段直接访问，不再重复校验或重算前缀和。
type delayInput struct {
	sourceMemberOff []int
	targetNodeOff   []int
	nodeSegOff      []int
	nodePredOff     []int
	nodeGateOff     []int
	targets         []delayTargetGraph
}

// admitDelayDiagnosis 核对 BitDelayDiagnosis 的 7 张输入表及每个目标批次（原始图与外协组收缩图）无环。
func admitDelayDiagnosis(req *wire.ProjectRequest) (delayInput, wire.AdmissionRejection, bool) {
	nArr := len(req.Arrangements)
	nDlv := len(req.DlvBatches)
	nSrc := len(req.DelaySources)

	srcOff := make([]int, nSrc+1)
	var totalSrcMembers uint64
	for i, s := range req.DelaySources {
		srcOff[i] = int(totalSrcMembers)
		totalSrcMembers += uint64(s.MemberCount)
	}
	if totalSrcMembers != uint64(len(req.DelaySourceMembers)) {
		return delayInput{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	srcOff[nSrc] = len(req.DelaySourceMembers)

	for i, m := range req.DelaySourceMembers {
		if int(m.ArrangementIdx) >= nArr {
			return delayInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelaySourceMember, SubjectIdx: uint32(i)}, false
		}
	}

	tgtOff := make([]int, len(req.DelayTargets)+1)
	var totalNodes uint64
	for i, t := range req.DelayTargets {
		if int(t.DlvBatchIdx) >= nDlv || int(t.SourceIdx) >= nSrc || t.Missing&^allDelayMissingBits != 0 {
			return delayInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelayTarget, SubjectIdx: uint32(i)}, false
		}
		tgtOff[i] = int(totalNodes)
		totalNodes += uint64(t.NodeCount)
	}
	if totalNodes != uint64(len(req.DelayNodes)) {
		return delayInput{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	tgtOff[len(req.DelayTargets)] = len(req.DelayNodes)

	nNodes := len(req.DelayNodes)
	segOff := make([]int, nNodes+1)
	predOff := make([]int, nNodes+1)
	gateOff := make([]int, nNodes+1)
	var totalSegs, totalPreds, totalGates uint64
	for i, n := range req.DelayNodes {
		if !admittedDelayNode(n, nArr) {
			return delayInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelayNode, SubjectIdx: uint32(i)}, false
		}
		segOff[i] = int(totalSegs)
		predOff[i] = int(totalPreds)
		gateOff[i] = int(totalGates)
		totalSegs += uint64(n.SegCount)
		totalPreds += uint64(n.PredCount)
		totalGates += uint64(n.GateCount)
	}
	if totalSegs != uint64(len(req.DelayNodeSegments)) ||
		totalPreds != uint64(len(req.DelayPredecessors)) ||
		totalGates != uint64(len(req.DelayGates)) {
		return delayInput{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	segOff[nNodes] = len(req.DelayNodeSegments)
	predOff[nNodes] = len(req.DelayPredecessors)
	gateOff[nNodes] = len(req.DelayGates)

	for i, s := range req.DelayNodeSegments {
		if int(s.ArrangementIdx) >= nArr {
			return delayInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelayNodeSegment, SubjectIdx: uint32(i)}, false
		}
	}
	for i, g := range req.DelayGates {
		if g.Kind > wire.DelayGateFixed {
			return delayInput{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelayGate, SubjectIdx: uint32(i)}, false
		}
	}

	in := delayInput{
		sourceMemberOff: srcOff,
		targetNodeOff:   tgtOff,
		nodeSegOff:      segOff,
		nodePredOff:     predOff,
		nodeGateOff:     gateOff,
		targets:         make([]delayTargetGraph, len(req.DelayTargets)),
	}
	for ti, t := range req.DelayTargets {
		g, rejection, ok := admitDelayTargetDAG(req, in, ti, t.NodeCount)
		if !ok {
			return delayInput{}, rejection, false
		}
		in.targets[ti] = g
	}
	return in, wire.AdmissionRejection{}, true
}

func admittedDelayNode(n wire.DelayNodeInputRow, arrCount int) bool {
	if int(n.ArrangementIdx) >= arrCount || n.Role > wire.DelayRoleExternalActual {
		return false
	}
	if (!n.HasWork && n.WorkUs != 0) || (n.HasWork && n.WorkUs < 0) {
		return false
	}
	if !n.HasFirstStart && n.FirstStartUs != 0 {
		return false
	}
	return true
}

func delayRawNodeSpan(req *wire.ProjectRequest, in delayInput, globalIdx int) delayNodeSpan {
	node := req.DelayNodes[globalIdx]
	if node.SegCount == 0 {
		a := req.Arrangements[node.ArrangementIdx]
		return delayNodeSpan{startUs: a.StartUs, endUs: a.EndUs}
	}
	segs := req.DelayNodeSegments[in.nodeSegOff[globalIdx]:in.nodeSegOff[globalIdx+1]]
	first := req.Arrangements[segs[0].ArrangementIdx]
	lo, hi := first.StartUs, first.EndUs
	for _, s := range segs[1:] {
		a := req.Arrangements[s.ArrangementIdx]
		lo = min(lo, a.StartUs)
		hi = max(hi, a.EndUs)
	}
	return delayNodeSpan{startUs: lo, endUs: hi}
}

// kahnTopo 按 Kahn 算法返回拓扑序；若存在环，第二个返回值给出首个入度非零节点下标，否则为 -1。
func kahnTopo(n int, indeg []uint32, succs [][]int) ([]int, int) {
	queue := make([]int, 0, n)
	for i := 0; i < n; i++ {
		if indeg[i] == 0 {
			queue = append(queue, i)
		}
	}
	for head := 0; head < len(queue); head++ {
		u := queue[head]
		for _, v := range succs[u] {
			indeg[v]--
			if indeg[v] == 0 {
				queue = append(queue, v)
			}
		}
	}
	if len(queue) != n {
		return nil, slices.IndexFunc(indeg, func(d uint32) bool { return d != 0 })
	}
	return queue, -1
}

// admitDelayTargetDAG 核对目标批次前驱下标合法性，先按 GroupPlusOne > 0 收缩共享外协组为超节点，
// 再分别保证原始工艺图与收缩超节点图均无环，返回超节点 DAG 与 Kahn 拓扑序。
func admitDelayTargetDAG(req *wire.ProjectRequest, in delayInput, targetIdx int, nodeCount uint32) (delayTargetGraph, wire.AdmissionRejection, bool) {
	base := in.targetNodeOff[targetIdx]
	n := int(nodeCount)
	if n == 0 {
		return delayTargetGraph{}, wire.AdmissionRejection{}, true
	}

	nodeToSuper := make([]int, n)
	superNodes := make([]delaySuperNode, 0, n)
	var groupToSuper map[uint32]int
	hasMultiMemberGroup := false

	for local := 0; local < n; local++ {
		gi := base + local
		for pi := in.nodePredOff[gi]; pi < in.nodePredOff[gi+1]; pi++ {
			if req.DelayPredecessors[pi].PredNodeIdx >= nodeCount {
				return delayTargetGraph{}, wire.AdmissionRejection{Code: wire.RejectInvalidDelayPredecessor, SubjectIdx: uint32(pi)}, false
			}
		}
		node := req.DelayNodes[gi]
		sp := delayRawNodeSpan(req, in, gi)
		if node.GroupPlusOne == 0 {
			nodeToSuper[local] = len(superNodes)
			superNodes = append(superNodes, delaySuperNode{
				repNode: uint32(local),
				span:    sp,
				members: []uint32{uint32(local)},
			})
			continue
		}
		if groupToSuper == nil {
			groupToSuper = make(map[uint32]int)
		}
		if s, ok := groupToSuper[node.GroupPlusOne]; ok {
			hasMultiMemberGroup = true
			sn := &superNodes[s]
			sn.span.startUs = min(sn.span.startUs, sp.startUs)
			sn.span.endUs = max(sn.span.endUs, sp.endUs)
			sn.allActual = sn.allActual && delayRoleIsActual(node.Role)
			sn.members = append(sn.members, uint32(local))
			nodeToSuper[local] = s
			continue
		}
		s := len(superNodes)
		groupToSuper[node.GroupPlusOne] = s
		nodeToSuper[local] = s
		superNodes = append(superNodes, delaySuperNode{
			repNode:      uint32(local),
			groupPlusOne: node.GroupPlusOne,
			allActual:    delayRoleIsActual(node.Role),
			span:         sp,
			members:      []uint32{uint32(local)},
		})
	}

	if hasMultiMemberGroup {
		rawSuccs := make([][]int, n)
		rawIndeg := make([]uint32, n)
		for local := 0; local < n; local++ {
			gi := base + local
			pStart, pEnd := in.nodePredOff[gi], in.nodePredOff[gi+1]
			rawIndeg[local] = uint32(pEnd - pStart)
			for pi := pStart; pi < pEnd; pi++ {
				pred := int(req.DelayPredecessors[pi].PredNodeIdx)
				rawSuccs[pred] = append(rawSuccs[pred], local)
			}
		}
		if _, cycleAt := kahnTopo(n, rawIndeg, rawSuccs); cycleAt >= 0 {
			return delayTargetGraph{}, wire.AdmissionRejection{Code: wire.RejectCyclicDelayDependencies, SubjectIdx: uint32(base + cycleAt)}, false
		}
	}

	m := len(superNodes)
	for local := 0; local < n; local++ {
		gi := base + local
		curSuper := nodeToSuper[local]
		for pi := in.nodePredOff[gi]; pi < in.nodePredOff[gi+1]; pi++ {
			pred := int(req.DelayPredecessors[pi].PredNodeIdx)
			predSuper := nodeToSuper[pred]
			if predSuper == curSuper && pred != local {
				continue
			}
			superNodes[curSuper].preds = append(superNodes[curSuper].preds, predSuper)
		}
	}

	superIndeg := make([]uint32, m)
	superSuccs := make([][]int, m)
	for s := 0; s < m; s++ {
		if len(superNodes[s].preds) == 0 {
			continue
		}
		slices.Sort(superNodes[s].preds)
		superNodes[s].preds = slices.Compact(superNodes[s].preds)
		superIndeg[s] = uint32(len(superNodes[s].preds))
		for _, p := range superNodes[s].preds {
			superNodes[p].succs = append(superNodes[p].succs, s)
			superSuccs[p] = superNodes[p].succs
		}
	}
	topo, cycleAt := kahnTopo(m, superIndeg, superSuccs)
	if cycleAt >= 0 {
		return delayTargetGraph{}, wire.AdmissionRejection{
			Code:       wire.RejectCyclicDelayDependencies,
			SubjectIdx: uint32(base + int(superNodes[cycleAt].repNode)),
		}, false
	}
	return delayTargetGraph{nodes: superNodes, topo: topo}, wire.AdmissionRejection{}, true
}

// delayCalSubject 是某个日历主体在所需裁剪区间上的合并投影缓存：known 为可证覆盖并集，permitted[0/1] 分别为
// 普通/急件许可班段并集，均升序、两两不相接。
type delayCalSubject struct {
	known     []calendar.Span
	permitted [2][]calendar.Span
}

// knownCovers 报告正长区间 [lo, hi) 整段落在可证覆盖内。
func (s delayCalSubject) knownCovers(lo, hi int64) bool {
	i := sort.Search(len(s.known), func(i int) bool { return s.known[i].EndUs >= hi })
	return i < len(s.known) && s.known[i].StartUs <= lo
}

// delayCalCache 按主体缓存已裁入日历可查视界的投影，杜绝对 cal.Project 越界调用。
type delayCalCache struct {
	cal        calendar.Calendar
	hasHorizon bool
	horizonLo  int64
	horizonHi  int64
	wanted     map[calendar.Subject][]calendar.Span
	built      map[calendar.Subject]delayCalSubject
}

func newDelayCalCache(req *wire.ProjectRequest, cal calendar.Calendar) delayCalCache {
	lo := int64(req.CalFirstDay+1) * delayDayUs
	hi := int64(req.CalLastDay+1) * delayDayUs
	return delayCalCache{
		cal:        cal,
		hasHorizon: !cal.Unread() && lo < hi,
		horizonLo:  lo,
		horizonHi:  hi,
		wanted:     map[calendar.Subject][]calendar.Span{},
		built:      map[calendar.Subject]delayCalSubject{},
	}
}

// addRange 登记主体 s 在 [lo, hi) 上需要查询日历；自动裁剪到日历可查视界内。
func (c *delayCalCache) addRange(s calendar.Subject, lo, hi int64) {
	if !c.hasHorizon {
		return
	}
	cLo, cHi := max(lo, c.horizonLo), min(hi, c.horizonHi)
	if cLo >= cHi {
		return
	}
	c.wanted[s] = append(c.wanted[s], calendar.Span{StartUs: cLo, EndUs: cHi})
}

// get 返回主体 s 在已登记合并视界内的投影（首次访问时按合并后的不交区间调用 cal.Project 一次）。
func (c *delayCalCache) get(s calendar.Subject) delayCalSubject {
	if cached, ok := c.built[s]; ok {
		return cached
	}
	spans := c.wanted[s]
	if !c.hasHorizon || len(spans) == 0 {
		c.built[s] = delayCalSubject{}
		return delayCalSubject{}
	}
	merged := occUnion(spans)
	var known, normal, urgent []calendar.Span
	for _, m := range merged {
		p := c.cal.Project(s, m.StartUs, m.EndUs)
		known = append(known, p.Known...)
		for _, piece := range p.Pieces {
			sp := calendar.Span{StartUs: piece.StartUs, EndUs: piece.EndUs}
			if piece.AllowNormal {
				normal = append(normal, sp)
			}
			if piece.AllowUrgent {
				urgent = append(urgent, sp)
			}
		}
	}
	res := delayCalSubject{
		known:     occUnion(known),
		permitted: [2][]calendar.Span{occUnion(normal), occUnion(urgent)},
	}
	c.built[s] = res
	return res
}

func delayUrgentIdx(urgent bool) int {
	if urgent {
		return 1
	}
	return 0
}

// projectDelayDiagnosis 逐个目标批次执行超期诊断，跳过正常按期或未指定交期排齐的批次。
func projectDelayDiagnosis(req *wire.ProjectRequest, in delayInput, cal calendar.Calendar, resp *wire.ProjectResponse) {
	if len(req.DelayTargets) == 0 {
		return
	}
	calCache := newDelayCalCache(req, cal)

	// 第一趟：选出需全量计划诊断的目标、代表超节点链与需投影的日历主体范围，合并后一次性建缓存与按需资源索引。
	type plannedPrep struct {
		active    bool
		repSupers []int
		tied      uint32
	}
	preps := make([]plannedPrep, len(req.DelayTargets))
	neededSources := make([]bool, len(req.DelaySources))
	anyActive := false
	for ti, t := range req.DelayTargets {
		v := resp.DlvVerdicts[t.DlvBatchIdx]
		if v.Completion != wire.DlvCompletionComplete || !v.HasFinish || v.Risk != wire.DlvRiskOverdue || v.Source != wire.DlvSourcePlanned {
			continue
		}
		anchor := req.DelaySources[t.SourceIdx].AnchorUs
		finish := v.FinishUs
		g := in.targets[ti]
		rep, tied := buildRepChain(g)
		preps[ti] = plannedPrep{active: true, repSupers: rep, tied: tied}
		neededSources[t.SourceIdx] = true
		anyActive = true
		if finish > anchor && t.Missing&wire.DelayMissingCalendar == 0 && !cal.Unread() {
			base := in.targetNodeOff[ti]
			for _, sIdx := range rep {
				sn := g.nodes[sIdx]
				if sn.groupPlusOne > 0 {
					continue
				}
				gi := base + int(sn.repNode)
				node := req.DelayNodes[gi]
				if delayRoleIsExternal(node.Role) {
					continue
				}
				for _, seg := range delayNodeSegs(req, in, gi, node) {
					a := req.Arrangements[seg.ArrangementIdx]
					if subj, ok := delayShiftSubject(cal, a); ok {
						calCache.addRange(subj, anchor, finish)
					}
				}
			}
		}
	}

	var idx delayResIndex
	if anyActive {
		idx = buildDelayResIndex(req, in, cal, neededSources)
	}

	for ti, t := range req.DelayTargets {
		b := req.DlvBatches[t.DlvBatchIdx]
		v := resp.DlvVerdicts[t.DlvBatchIdx]
		if v.Completion == wire.DlvCompletionComplete && (v.Risk == wire.DlvRiskOnTime || v.Risk == wire.DlvRiskNotApplicable) {
			continue
		}
		if preps[ti].active {
			diagnosePlannedOverdue(req, in, &cal, &calCache, &idx, ti, t, b, v, in.targets[ti], preps[ti].repSupers, preps[ti].tied, resp)
			continue
		}
		diagnoseNonPlanned(req, ti, t, b, v, resp)
	}
}

// delaySplitOverdue 将完整完工超期批次的拖期精确拆为开排前超期与观察期内新增超期，两者之和恒等于 FinishUs - DeadlineUs。
func delaySplitOverdue(anchorUs, deadlineUs, finishUs int64) (beforeUs, withinUs int64) {
	beforeUs = min(finishUs, anchorUs) - min(deadlineUs, anchorUs)
	withinUs = max(0, finishUs-max(anchorUs, deadlineUs))
	return beforeUs, withinUs
}

// diagnoseNonPlanned 处理实绩完工超期、待料/未齐/未知或交期异常批次：不生成虚拟计划时间账与容量证明。
func diagnoseNonPlanned(
	req *wire.ProjectRequest, targetIdx int,
	t wire.DelayTargetInputRow, b wire.DlvBatchInputRow, v wire.DlvVerdictRow,
	resp *wire.ProjectResponse,
) {
	row := wire.DelayResultRow{
		TargetIdx: uint32(targetIdx),
		Missing:   t.Missing,
	}
	if v.Completion == wire.DlvCompletionComplete && v.HasFinish && v.Risk == wire.DlvRiskOverdue {
		anchor := req.DelaySources[t.SourceIdx].AnchorUs
		row.DelayBeforeUs, row.DelayWithinUs = delaySplitOverdue(anchor, b.DeadlineUs, v.FinishUs)
		row.PreAnchorFinished = v.FinishUs < anchor
	}
	resp.DelayResults = append(resp.DelayResults, row)
}

func delayRoleIsPlanned(role wire.DelayRole) bool {
	switch role {
	case wire.DelayRolePlanned, wire.DelayRoleRetained, wire.DelayRolePaused:
		return true
	case wire.DelayRoleContinuation, wire.DelayRoleActual, wire.DelayRoleExternal,
		wire.DelayRoleExternalFixed, wire.DelayRoleWipUnproven, wire.DelayRoleExternalActual:
		return false
	}
	return false
}

func delayRoleIsActual(role wire.DelayRole) bool {
	switch role {
	case wire.DelayRoleActual, wire.DelayRoleExternalActual:
		return true
	case wire.DelayRolePlanned, wire.DelayRoleRetained, wire.DelayRolePaused,
		wire.DelayRoleContinuation, wire.DelayRoleExternal, wire.DelayRoleExternalFixed,
		wire.DelayRoleWipUnproven:
		return false
	}
	return false
}

func delayRoleIsExternal(role wire.DelayRole) bool {
	switch role {
	case wire.DelayRoleExternal, wire.DelayRoleExternalFixed, wire.DelayRoleExternalActual:
		return true
	case wire.DelayRolePlanned, wire.DelayRoleRetained, wire.DelayRolePaused,
		wire.DelayRoleContinuation, wire.DelayRoleActual, wire.DelayRoleWipUnproven:
		return false
	}
	return false
}

// delayShiftSubject 给出一条安排用于判定班次工作/休班的日历主体；若对应资源已停用或缺失则返回 false，防空班段伪装休班。
func delayShiftSubject(cal calendar.Calendar, a wire.ArrangementInputRow) (calendar.Subject, bool) {
	if a.HasOperator {
		subj := calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
		if cal.State(subj) != wire.CalResourceActive || cal.OperatorCapacity(a.OperatorIdx) == 0 {
			return calendar.Subject{}, false
		}
		return subj, true
	}
	if a.HasMachine && cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) != wire.CalResourceActive {
		return calendar.Subject{}, false
	}
	return calendar.Subject{Kind: wire.CalSubjectGlobal}, true
}
