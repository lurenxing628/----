package project

import (
	"cmp"
	"math"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// delayNodeSegs 返回工序节点的有序段列表：SegCount==0 时退化为单段 ArrangementIdx，否则按 (StartUs, EndUs, IsActual 降序) 排好。
func delayNodeSegs(req *wire.ProjectRequest, in delayInput, globalNodeIdx int, node wire.DelayNodeInputRow) []wire.DelayNodeSegmentInputRow {
	if node.SegCount == 0 {
		return []wire.DelayNodeSegmentInputRow{{
			ArrangementIdx: node.ArrangementIdx,
			IsActual:       delayRoleIsActual(node.Role),
		}}
	}
	segs := slices.Clone(req.DelayNodeSegments[in.nodeSegOff[globalNodeIdx]:in.nodeSegOff[globalNodeIdx+1]])
	slices.SortStableFunc(segs, func(x, y wire.DelayNodeSegmentInputRow) int {
		ax, ay := req.Arrangements[x.ArrangementIdx], req.Arrangements[y.ArrangementIdx]
		return cmp.Or(cmp.Compare(ax.StartUs, ay.StartUs), cmp.Compare(ax.EndUs, ay.EndUs), cmp.Compare(boolRank(y.IsActual), boolRank(x.IsActual)))
	})
	return segs
}

// buildRepChain 在收缩后的超节点 DAG 上按 Kahn 拓扑序执行 uint32 饱和精确最晚路径计数，
// 并从最小代表节点的最晚极大汇点逆推唯一代表超节点链。
func buildRepChain(g delayTargetGraph) ([]int, uint32) {
	m := len(g.nodes)
	if m == 0 {
		return nil, 0
	}
	count := make([]uint32, m)
	bestPred := make([]int, m)
	for _, v := range g.topo {
		preds := g.nodes[v].preds
		if len(preds) == 0 {
			count[v] = 1
			bestPred[v] = -1
			continue
		}
		best := preds[0]
		maxPredEnd := g.nodes[best].span.endUs
		for _, u := range preds[1:] {
			if eu := g.nodes[u].span.endUs; eu > maxPredEnd {
				maxPredEnd = eu
				best = u
			}
		}
		bestPred[v] = best
		var total uint64
		for _, u := range preds {
			if g.nodes[u].span.endUs == maxPredEnd {
				total += uint64(count[u])
				if total >= math.MaxUint32 {
					total = math.MaxUint32
					break
				}
			}
		}
		count[v] = uint32(total)
	}

	maxEnd := g.nodes[0].span.endUs
	for i := 1; i < m; i++ {
		if g.nodes[i].span.endUs > maxEnd {
			maxEnd = g.nodes[i].span.endUs
		}
	}

	sink := -1
	var tied uint64
	for v := 0; v < m; v++ {
		if g.nodes[v].span.endUs != maxEnd {
			continue
		}
		hasMaxSucc := false
		for _, w := range g.nodes[v].succs {
			if g.nodes[w].span.endUs == maxEnd {
				hasMaxSucc = true
				break
			}
		}
		if hasMaxSucc {
			continue
		}
		if sink < 0 {
			sink = v
		}
		tied += uint64(count[v])
		if tied > math.MaxUint32 {
			tied = math.MaxUint32
		}
	}

	var chain []int
	for cur := sink; cur >= 0; cur = bestPred[cur] {
		chain = append(chain, cur)
	}
	slices.Reverse(chain)
	return chain, uint32(tied)
}

type delayBucketAcc struct {
	rows                   []wire.DelayBucketRow
	missing                uint16
	hasCalendarUnknown     bool
	firstCalendarUnknownUs int64
}

func (a *delayBucketAcc) add(phase wire.DelayPhase, evidence uint16, durUs int64) {
	a.rows = append(a.rows, wire.DelayBucketRow{Phase: phase, Evidence: evidence, DurationUs: durUs})
}

func (a *delayBucketAcc) calendarUnknown(atUs int64) {
	a.missing |= wire.DelayMissingCalendar
	if !a.hasCalendarUnknown || atUs < a.firstCalendarUnknownUs {
		a.firstCalendarUnknownUs = atUs
		a.hasCalendarUnknown = true
	}
}

func (a *delayBucketAcc) sorted() []wire.DelayBucketRow {
	if len(a.rows) == 0 {
		return nil
	}
	slices.SortFunc(a.rows, func(x, y wire.DelayBucketRow) int {
		return cmp.Or(cmp.Compare(x.Phase, y.Phase), cmp.Compare(x.Evidence, y.Evidence))
	})
	out := a.rows[:0]
	for _, r := range a.rows {
		if last := len(out) - 1; last >= 0 && out[last].Phase == r.Phase && out[last].Evidence == r.Evidence {
			out[last].DurationUs += r.DurationUs
			continue
		}
		out = append(out, r)
	}
	return out
}

type delayHardBarrier struct {
	lo        int64
	hi        int64
	startMask uint16
}

type delayFocusCand struct {
	tier           uint8
	repPos         int
	nodeIdx        uint32
	arrangementIdx uint32
	kind           wire.DelayFocusKind
	startUs        int64
	atUs           int64
	evidence       uint16
	activeCount    uint32
	capLimit       uint8
	members        []wire.DelayFocusMemberRow
}

func filterNonPauseGates(gates []wire.DelayGateInputRow) []wire.DelayGateInputRow {
	hasPause := false
	for _, g := range gates {
		if g.Kind == wire.DelayGatePause {
			hasPause = true
			break
		}
	}
	if !hasPause {
		return gates
	}
	out := make([]wire.DelayGateInputRow, 0, len(gates)-1)
	for _, g := range gates {
		if g.Kind != wire.DelayGatePause {
			out = append(out, g)
		}
	}
	return out
}

func superNodeGates(req *wire.ProjectRequest, in delayInput, base int, sn delaySuperNode) []wire.DelayGateInputRow {
	var out []wire.DelayGateInputRow
	for _, m := range sn.members {
		gi := base + int(m)
		out = append(out, req.DelayGates[in.nodeGateOff[gi]:in.nodeGateOff[gi+1]]...)
	}
	return out
}

// diagnosePlannedOverdue 对完整完工且按计划交付的超期批次构建守恒微秒账本、容量证明与 Top-3 单原因焦点。
// 不变量：输出桶时长之和恒等于 max(0, FinishUs - AnchorUs)，[TestDelayDiagnosisGolden] 与 [FuzzDelayDiagnosis] 锁死。
func diagnosePlannedOverdue(
	req *wire.ProjectRequest, in delayInput, cal *calendar.Calendar, calCache *delayCalCache, idx *delayResIndex,
	targetIdx int, t wire.DelayTargetInputRow, b wire.DlvBatchInputRow, v wire.DlvVerdictRow,
	g delayTargetGraph, repSupers []int, tiedPathCount uint32, resp *wire.ProjectResponse,
) {
	anchor := req.DelaySources[t.SourceIdx].AnchorUs
	finish := v.FinishUs
	beforeUs, withinUs := delaySplitOverdue(anchor, b.DeadlineUs, finish)
	preAnchor := finish < anchor

	if finish <= anchor {
		var focusCount uint32
		if len(repSupers) > 0 {
			sink := g.nodes[repSupers[len(repSupers)-1]]
			sinkArrIdx := req.DelayNodes[in.targetNodeOff[targetIdx]+int(sink.repNode)].ArrangementIdx
			focusCount = 1
			resp.DelayFocuses = append(resp.DelayFocuses, wire.DelayFocusRow{
				NodeIdx:        sink.repNode,
				Kind:           wire.DelayFocusFinish,
				StartUs:        sink.span.startUs,
				AtUs:           sink.span.endUs,
				ArrangementIdx: sinkArrIdx,
			})
		}
		resp.DelayResults = append(resp.DelayResults, wire.DelayResultRow{
			TargetIdx:         uint32(targetIdx),
			DelayBeforeUs:     beforeUs,
			DelayWithinUs:     withinUs,
			PreAnchorFinished: preAnchor,
			TiedPathCount:     tiedPathCount,
			FocusCount:        focusCount,
			Missing:           t.Missing,
		})
		return
	}

	endUs := finish
	acc := delayBucketAcc{missing: t.Missing}
	var proofs []wire.DelayProofRow
	var provenExplainedGapUs int64
	var focusCands []delayFocusCand

	if len(repSupers) == 0 {
		acc.add(wire.DelayPhaseUnresolved, 0, endUs-anchor)
	} else {
		base := in.targetNodeOff[targetIdx]
		cursor := anchor
		for pos, sIdx := range repSupers {
			sn := g.nodes[sIdx]
			u := sn.repNode
			gi := base + int(u)

			// 若与下一代表超节点存在局部前序倒置，将倒置重叠区落入 DelayPhaseUnresolved，杜绝负时长。
			cleanHi := sn.span.endUs
			if pos+1 < len(repSupers) {
				nextStart := g.nodes[repSupers[pos+1]].span.startUs
				if nextStart < cleanHi {
					cleanHi = nextStart
				}
			}

			if sn.groupPlusOne > 0 {
				gates := superNodeGates(req, in, base, sn)
				if gapHi := min(sn.span.startUs, endUs); cursor < gapHi {
					gapCtx := classifyGap(
						cursor, gapHi, true, false, false, wire.ArrangementInputRow{}, gates,
						t.SourceIdx, t.Missing, cal, calCache, idx, &acc,
					)
					collectGapFocuses(
						pos, u, req.DelayNodes[gi].ArrangementIdx, cursor, gapHi, sn.span.startUs == gapHi, !sn.allActual, false, wire.ArrangementInputRow{},
						t.SourceIdx, idx, gapCtx, nil, &focusCands,
					)
					cursor = gapHi
				}
				if segLo, segHi := max(cursor, sn.span.startUs), min(sn.span.endUs, min(cleanHi, endUs)); segLo < segHi {
					phase := wire.DelayPhaseExternalCycle
					if sn.allActual {
						phase = wire.DelayPhaseActualOccupied
					}
					acc.add(phase, 0, segHi-segLo)
					cursor = segHi
				}
			} else {
				node := req.DelayNodes[gi]
				gates := req.DelayGates[in.nodeGateOff[gi]:in.nodeGateOff[gi+1]]
				nonPauseGates := filterNonPauseGates(gates)
				segs := delayNodeSegs(req, in, gi, node)
				hasActual := slices.ContainsFunc(segs, func(s wire.DelayNodeSegmentInputRow) bool {
					return s.IsActual
				})
				firstPlannedSegIdx := slices.IndexFunc(segs, func(s wire.DelayNodeSegmentInputRow) bool {
					return !s.IsActual
				})
				isExt := delayRoleIsExternal(node.Role)
				isPlannedRole := delayRoleIsPlanned(node.Role)

				for si, seg := range segs {
					a := req.Arrangements[seg.ArrangementIdx]
					segStart, segEnd := a.StartUs, a.EndUs
					// 无实绩段明细的在制续占/未证在制节点，FirstStartUs 至续占起点之间无法拆分，入 Unresolved 并标缺执行记录。
					if si == 0 && !hasActual && node.HasFirstStart && node.FirstStartUs < segStart &&
						(node.Role == wire.DelayRoleContinuation || node.Role == wire.DelayRoleWipUnproven) {
						if preHi := min(node.FirstStartUs, endUs); cursor < preHi {
							classifyGap(
								cursor, preHi, isExt, isPlannedRole, node.Urgent, a, nonPauseGates,
								t.SourceIdx, t.Missing, cal, calCache, idx, &acc,
							)
							cursor = preHi
						}
						if unresHi := min(segStart, endUs); cursor < unresHi {
							acc.add(wire.DelayPhaseUnresolved, 0, unresHi-cursor)
							acc.missing |= wire.DelayMissingExecution
							cursor = unresHi
						}
					}
					if gapHi := min(segStart, endUs); cursor < gapHi {
						segGates := nonPauseGates
						if si == firstPlannedSegIdx {
							segGates = gates
						}
						gapCtx := classifyGap(
							cursor, gapHi, isExt, isPlannedRole, node.Urgent, a, segGates,
							t.SourceIdx, t.Missing, cal, calCache, idx, &acc,
						)
						canBlockResource := isPlannedRole && !seg.IsActual && segEnd > segStart &&
							(!node.HasWork || node.WorkUs > 0) && t.Missing&wire.DelayMissingRelease == 0
						var newProofs []wire.DelayProofRow
						if si == firstPlannedSegIdx && canBlockResource && node.HasWork {
							var gapProvenUs int64
							newProofs, gapProvenUs = proveGapCapacity(
								u, gapHi, node, a, t.Missing,
								cal, gapCtx,
							)
							proofs = append(proofs, newProofs...)
							provenExplainedGapUs += gapProvenUs
						}
						collectGapFocuses(
							pos, u, seg.ArrangementIdx, cursor, gapHi, segStart == gapHi, !seg.IsActual, canBlockResource, a,
							t.SourceIdx, idx, gapCtx, newProofs, &focusCands,
						)
						cursor = gapHi
					}

					if segLo, segHi := max(cursor, segStart), min(segEnd, min(cleanHi, endUs)); segLo < segHi {
						classifySegment(segLo, segHi, seg.IsActual, node, a, t.Missing, cal, calCache, &acc)
						cursor = segHi
					}
				}
			}

			// 局部前序倒置重叠段（cleanHi < sn.span.endUs）按 DelayPhaseUnresolved 结算。
			if invHi := min(sn.span.endUs, endUs); cursor < invHi {
				acc.add(wire.DelayPhaseUnresolved, 0, invHi-cursor)
				focusCands = append(focusCands, delayFocusCand{
					tier:           3,
					repPos:         pos,
					nodeIdx:        u,
					arrangementIdx: req.DelayNodes[gi].ArrangementIdx,
					kind:           wire.DelayFocusIntegrity,
					startUs:        cursor,
					atUs:           invHi,
				})
				cursor = invHi
			}
		}

		if cursor < endUs {
			acc.add(wire.DelayPhaseUnresolved, 0, endUs-cursor)
		}

		// 若尚未集满焦点且存在工艺前驱衔接，补充末端工艺控制点或末端完工焦点。
		if len(focusCands) == 0 {
			sink := g.nodes[repSupers[len(repSupers)-1]]
			sinkArrIdx := req.DelayNodes[base+int(sink.repNode)].ArrangementIdx
			if len(repSupers) >= 2 {
				pred := g.nodes[repSupers[len(repSupers)-2]]
				focusCands = append(focusCands, delayFocusCand{
					tier:           4,
					repPos:         len(repSupers) - 1,
					nodeIdx:        sink.repNode,
					arrangementIdx: sinkArrIdx,
					kind:           wire.DelayFocusProcess,
					startUs:        pred.span.startUs,
					atUs:           pred.span.endUs,
					members:        []wire.DelayFocusMemberRow{{Index: pred.repNode}},
				})
			} else {
				focusCands = append(focusCands, delayFocusCand{
					tier:           4,
					repPos:         0,
					nodeIdx:        sink.repNode,
					arrangementIdx: sinkArrIdx,
					kind:           wire.DelayFocusFinish,
					startUs:        sink.span.startUs,
					atUs:           sink.span.endUs,
				})
			}
		}
	}

	buckets := acc.sorted()
	if len(proofs) > maxDelayProofs {
		proofs = proofs[len(proofs)-maxDelayProofs:]
	}
	selectedFocuses := selectTopFocuses(focusCands)

	resp.DelayBuckets = append(resp.DelayBuckets, buckets...)
	resp.DelayProofs = append(resp.DelayProofs, proofs...)
	for _, f := range selectedFocuses {
		resp.DelayFocuses = append(resp.DelayFocuses, wire.DelayFocusRow{
			NodeIdx:        f.nodeIdx,
			Kind:           f.kind,
			StartUs:        f.startUs,
			AtUs:           f.atUs,
			Evidence:       f.evidence,
			ActiveCount:    f.activeCount,
			CapLimit:       f.capLimit,
			MemberCount:    uint32(len(f.members)),
			ArrangementIdx: f.arrangementIdx,
		})
		resp.DelayFocusMembers = append(resp.DelayFocusMembers, f.members...)
	}
	resp.DelayResults = append(resp.DelayResults, wire.DelayResultRow{
		TargetIdx:              uint32(targetIdx),
		DelayBeforeUs:          beforeUs,
		DelayWithinUs:          withinUs,
		PreAnchorFinished:      preAnchor,
		TiedPathCount:          tiedPathCount,
		BucketCount:            uint32(len(buckets)),
		ProofCount:             uint32(len(proofs)),
		FocusCount:             uint32(len(selectedFocuses)),
		Missing:                acc.missing,
		ProvenExplainedGapUs:   provenExplainedGapUs,
		HasCalendarUnknown:     acc.hasCalendarUnknown,
		FirstCalendarUnknownUs: acc.firstCalendarUnknownUs,
	})
}

func classifySegment(
	lo, hi int64, isActual bool, node wire.DelayNodeInputRow, a wire.ArrangementInputRow,
	targetMissing uint16, cal *calendar.Calendar, calCache *delayCalCache,
	acc *delayBucketAcc,
) {
	if isActual {
		acc.add(wire.DelayPhaseActualOccupied, 0, hi-lo)
		return
	}
	switch node.Role {
	case wire.DelayRoleActual, wire.DelayRoleExternalActual:
		acc.add(wire.DelayPhaseActualOccupied, 0, hi-lo)
	case wire.DelayRoleContinuation:
		acc.add(wire.DelayPhaseContinuation, 0, hi-lo)
	case wire.DelayRoleExternal, wire.DelayRoleExternalFixed:
		acc.add(wire.DelayPhaseExternalCycle, 0, hi-lo)
	case wire.DelayRoleWipUnproven:
		acc.add(wire.DelayPhaseUnresolved, 0, hi-lo)
	case wire.DelayRolePlanned, wire.DelayRoleRetained, wire.DelayRolePaused:
		classifyPlannedSpan(lo, hi, node, a, targetMissing, cal, calCache, acc)
	}
}

func classifyPlannedSpan(
	lo, hi int64, node wire.DelayNodeInputRow, a wire.ArrangementInputRow,
	targetMissing uint16, cal *calendar.Calendar, calCache *delayCalCache,
	acc *delayBucketAcc,
) {
	if cal.Unread() || targetMissing&wire.DelayMissingCalendar != 0 {
		acc.add(wire.DelayPhasePlannedCalendarUnknown, 0, hi-lo)
		acc.calendarUnknown(lo)
		return
	}
	machInactive := a.HasMachine && cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) == wire.CalResourceInactive
	machMissing := !a.HasMachine || cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx}) == wire.CalResourceMissing
	opInactive := a.HasOperator && cal.State(calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}) == wire.CalResourceInactive
	opMissing := !a.HasOperator || cal.State(calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}) == wire.CalResourceMissing || cal.OperatorCapacity(a.OperatorIdx) == 0
	if machInactive || opInactive {
		acc.add(wire.DelayPhasePlannedCalendarUnknown, wire.DelayEvidenceResourceInactive, hi-lo)
		return
	}
	if machMissing || opMissing {
		acc.add(wire.DelayPhasePlannedCalendarUnknown, wire.DelayEvidenceResourceMissing, hi-lo)
		return
	}
	cs := calCache.get(calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx})
	perm := cs.permitted[delayUrgentIdx(node.Urgent)]
	cuts := collectSpanCuts(lo, hi, cs.known, perm)
	for i := 0; i+1 < len(cuts); i++ {
		s, e := cuts[i], cuts[i+1]
		if !spanListContains(cs.known, s, e) {
			acc.add(wire.DelayPhasePlannedCalendarUnknown, 0, e-s)
			acc.calendarUnknown(s)
		} else if spanListContains(perm, s, e) {
			acc.add(wire.DelayPhasePlannedWorking, 0, e-s)
		} else {
			acc.add(wire.DelayPhasePlannedNonWorking, 0, e-s)
		}
	}
}

type delayGapContext struct {
	hasShiftCal       bool
	shiftCal          delayCalSubject
	perm              []calendar.Span
	machActive        bool
	opActive          bool
	opCap             uint8
	gateRelease       [4]int64
	rawMach           []calendar.Span
	rawOp             []calendar.Span
	rawDt             []calendar.Span
	effMach           []calendar.Span
	effOp             []calendar.Span
	effDt             []calendar.Span
	integrityEvidence uint16
}

func appendMergedSpan(dst []calendar.Span, lo, hi int64) []calendar.Span {
	if last := len(dst) - 1; last >= 0 && dst[last].EndUs == lo {
		dst[last].EndUs = hi
		return dst
	}
	return append(dst, calendar.Span{StartUs: lo, EndUs: hi})
}

func classifyGap(
	lo, hi int64, isExt, isPlannedRole, urgent bool, a wire.ArrangementInputRow, gates []wire.DelayGateInputRow,
	sourceIdx uint32, targetMissing uint16, cal *calendar.Calendar, calCache *delayCalCache, idx *delayResIndex,
	acc *delayBucketAcc,
) delayGapContext {
	ctx := delayGapContext{gateRelease: [4]int64{lo, lo, lo, lo}}
	for _, g := range gates {
		if g.ReleaseUs > ctx.gateRelease[g.Kind] {
			ctx.gateRelease[g.Kind] = g.ReleaseUs
		}
	}

	var baseEv uint16
	if targetMissing&wire.DelayMissingRelease != 0 {
		baseEv |= wire.DelayEvidenceGateUnknown
	}
	if !isExt {
		capKnown := targetMissing&wire.DelayMissingCapacity == 0
		var machState, opState wire.CalResourceState
		if a.HasMachine {
			machState = cal.State(calendar.Subject{Kind: wire.CalSubjectMachine, Idx: a.MachineIdx})
			ctx.machActive = machState == wire.CalResourceActive
		}
		if a.HasOperator {
			opState = cal.State(calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx})
			ctx.opCap = cal.OperatorCapacity(a.OperatorIdx)
			ctx.opActive = opState == wire.CalResourceActive && ctx.opCap >= 1
		}

		resInactive := (a.HasMachine && machState == wire.CalResourceInactive) || (a.HasOperator && opState == wire.CalResourceInactive)
		resMissing := (isPlannedRole && !a.HasMachine) ||
			(a.HasMachine && machState == wire.CalResourceMissing) ||
			(capKnown && ((isPlannedRole && !a.HasOperator) || (a.HasOperator && (opState == wire.CalResourceMissing || ctx.opCap == 0))))
		if resInactive {
			baseEv |= wire.DelayEvidenceResourceInactive
		}
		if resMissing {
			baseEv |= wire.DelayEvidenceResourceMissing
		}

		if cal.Unread() || targetMissing&wire.DelayMissingCalendar != 0 {
			baseEv |= wire.DelayEvidenceCalendarUnknown
			acc.calendarUnknown(lo)
		} else if subj, ok := delayShiftSubject(*cal, a); ok {
			ctx.hasShiftCal = true
			ctx.shiftCal = calCache.get(subj)
			ctx.perm = ctx.shiftCal.permitted[delayUrgentIdx(urgent)]
		}

		if targetMissing&wire.DelayMissingOccupancy != 0 {
			baseEv |= wire.DelayEvidenceOccupancyUnknown
		} else {
			if ctx.machActive {
				ctx.rawMach = idx.resource(sourceIdx, false, a.MachineIdx).busySpans(lo, hi, a.OpIdx)
			}
			if ctx.opActive && capKnown {
				ctx.rawOp = idx.resource(sourceIdx, true, a.OperatorIdx).busySpans(lo, hi, a.OpIdx)
			}
		}
		if ctx.machActive && !cal.Unread() && targetMissing&wire.DelayMissingDowntime == 0 {
			ctx.rawDt = clipOrderedSpans(cal.Downtimes(a.MachineIdx), lo, hi)
		}
	}

	cuts := make([]int64, 0, 16)
	cuts = append(cuts, lo, hi)
	for _, g := range gates {
		if lo < g.ReleaseUs && g.ReleaseUs < hi {
			cuts = append(cuts, g.ReleaseUs)
		}
	}
	if ctx.hasShiftCal {
		cuts = appendSpanCutpoints(cuts, lo, hi, ctx.shiftCal.known)
		cuts = appendSpanCutpoints(cuts, lo, hi, ctx.perm)
	}
	cuts = appendSpanCutpoints(cuts, lo, hi, ctx.rawMach)
	cuts = appendSpanCutpoints(cuts, lo, hi, ctx.rawOp)
	cuts = appendSpanCutpoints(cuts, lo, hi, ctx.rawDt)
	slices.Sort(cuts)
	cuts = slices.Compact(cuts)

	const integrityBits = wire.DelayEvidenceResourceInactive | wire.DelayEvidenceCalendarUnknown |
		wire.DelayEvidenceOccupancyUnknown | wire.DelayEvidenceGateUnknown | wire.DelayEvidenceResourceMissing

	for i := 0; i+1 < len(cuts); i++ {
		s, e := cuts[i], cuts[i+1]
		ev := baseEv
		for _, g := range gates {
			if e <= g.ReleaseUs {
				ev |= gateEvidenceBit(g.Kind)
			}
		}
		if ctx.hasShiftCal {
			if !spanListContains(ctx.shiftCal.known, s, e) {
				ev |= wire.DelayEvidenceCalendarUnknown
				acc.calendarUnknown(s)
			} else if !spanListContains(ctx.perm, s, e) {
				ev |= wire.DelayEvidenceNonWorking
			}
		}
		if spanListContains(ctx.rawMach, s, e) {
			ev |= wire.DelayEvidenceMachineBusy
		}
		if spanListContains(ctx.rawOp, s, e) {
			ev |= wire.DelayEvidenceOperatorSaturated
		}
		if spanListContains(ctx.rawDt, s, e) {
			ev |= wire.DelayEvidenceMachineDowntime
		}
		if ev&wire.DelayEvidenceNonWorking != 0 {
			ev &^= wire.DelayEvidenceMachineBusy | wire.DelayEvidenceOperatorSaturated | wire.DelayEvidenceMachineDowntime
		}
		if ev&wire.DelayEvidenceMachineDowntime != 0 {
			ctx.effDt = appendMergedSpan(ctx.effDt, s, e)
		}
		if ev&wire.DelayEvidenceMachineBusy != 0 {
			ctx.effMach = appendMergedSpan(ctx.effMach, s, e)
		}
		if ev&wire.DelayEvidenceOperatorSaturated != 0 {
			ctx.effOp = appendMergedSpan(ctx.effOp, s, e)
		}
		ctx.integrityEvidence |= ev & integrityBits
		acc.add(wire.DelayPhaseGap, ev, e-s)
	}
	return ctx
}

func gateEvidenceBit(kind wire.DelayGateKind) uint16 {
	switch kind {
	case wire.DelayGateReady:
		return wire.DelayEvidenceGateReady
	case wire.DelayGateMaterial:
		return wire.DelayEvidenceGateMaterial
	case wire.DelayGatePause:
		return wire.DelayEvidenceGatePause
	case wire.DelayGateFixed:
		return wire.DelayEvidenceGateFixed
	}
	return 0
}

// proveGapCapacity 严格按前提用 cal.ForwardBounded 证明无硬资源障碍区间的可用工时是否足以装下 WorkUs，
// 同时累加全量已签发证明区间的许可班段墙钟工时（先于截断计入 ProvenExplainedGapUs）。
// 严禁拿 cur.StartUs 当硬资源障碍签发 DelayProofInsufficientBeforeBarrier。
func proveGapCapacity(
	nodeIdx uint32, gapHi int64, node wire.DelayNodeInputRow, a wire.ArrangementInputRow,
	targetMissing uint16, cal *calendar.Calendar, ctx delayGapContext,
) ([]wire.DelayProofRow, int64) {
	const proofBlockedMissing = wire.DelayMissingCalendar | wire.DelayMissingDowntime | wire.DelayMissingCapacity |
		wire.DelayMissingOccupancy
	if targetMissing&proofBlockedMissing != 0 || cal.Unread() || !ctx.machActive || !ctx.opActive || !ctx.hasShiftCal {
		return nil, 0
	}
	x0 := slices.Max(ctx.gateRelease[:])
	barriers := mergeHardBarriers(x0, gapHi, ctx.rawDt, ctx.rawMach, ctx.rawOp)
	opSubj := calendar.Subject{Kind: wire.CalSubjectOperator, Idx: a.OperatorIdx}
	cs := ctx.shiftCal

	var proofs []wire.DelayProofRow
	var provenGapUs int64
	freeLo := x0
	for _, bar := range barriers {
		if cs.knownCovers(freeLo, bar.lo) {
			if workWallUs := cal.WorkingUsBetween(opSubj, node.Urgent, freeLo, bar.lo); workWallUs > 0 {
				_, _, st := cal.ForwardBounded(opSubj, node.Urgent, freeLo, node.WorkUs, calendar.DayOf(bar.lo), true, bar.lo)
				kind := wire.DelayProofSufficientCapacity
				if st != calendar.ForwardOK {
					kind = wire.DelayProofInsufficientBeforeBarrier
				}
				proofs = append(proofs, wire.DelayProofRow{
					NodeIdx:     nodeIdx,
					StartUs:     freeLo,
					EndUs:       bar.lo,
					Kind:        kind,
					BarrierMask: bar.startMask,
				})
				provenGapUs += workWallUs
			}
		}
		freeLo = max(freeLo, bar.hi)
	}
	// 末尾无真实硬障碍区间 [freeLo, gapHi) 绝不签发 InsufficientBeforeBarrier，仅在确实充足时签发 SufficientCapacity。
	if cs.knownCovers(freeLo, gapHi) {
		_, _, st := cal.ForwardBounded(opSubj, node.Urgent, freeLo, node.WorkUs, calendar.DayOf(gapHi), true, gapHi)
		if st == calendar.ForwardOK {
			proofs = append(proofs, wire.DelayProofRow{
				NodeIdx:     nodeIdx,
				StartUs:     freeLo,
				EndUs:       gapHi,
				Kind:        wire.DelayProofSufficientCapacity,
				BarrierMask: 0,
			})
			provenGapUs += cal.WorkingUsBetween(opSubj, node.Urgent, freeLo, gapHi)
		}
	}
	return proofs, provenGapUs
}

func mergeHardBarriers(lo, hi int64, dtSpans, machBusy, opSat []calendar.Span) []delayHardBarrier {
	type tagged struct {
		lo, hi int64
		bit    uint16
	}
	var all []tagged
	appendClipped := func(spans []calendar.Span, bit uint16) {
		for _, s := range spans {
			cLo, cHi := max(lo, s.StartUs), min(hi, s.EndUs)
			if cLo < cHi {
				all = append(all, tagged{lo: cLo, hi: cHi, bit: bit})
			}
		}
	}
	appendClipped(dtSpans, wire.DelayEvidenceMachineDowntime)
	appendClipped(machBusy, wire.DelayEvidenceMachineBusy)
	appendClipped(opSat, wire.DelayEvidenceOperatorSaturated)
	if len(all) == 0 {
		return nil
	}
	slices.SortFunc(all, func(x, y tagged) int {
		return cmp.Or(cmp.Compare(x.lo, y.lo), cmp.Compare(x.hi, y.hi), cmp.Compare(x.bit, y.bit))
	})
	var out []delayHardBarrier
	for _, s := range all {
		if last := len(out) - 1; last >= 0 && s.lo <= out[last].hi {
			out[last].hi = max(out[last].hi, s.hi)
			if s.lo == out[last].lo {
				out[last].startMask |= s.bit
			}
			continue
		}
		out = append(out, delayHardBarrier{lo: s.lo, hi: s.hi, startMask: s.bit})
	}
	return out
}

func arrIdxToFocusMembers(arrs []uint32) []wire.DelayFocusMemberRow {
	if len(arrs) == 0 {
		return nil
	}
	members := make([]wire.DelayFocusMemberRow, len(arrs))
	for i, arrIdx := range arrs {
		members[i] = wire.DelayFocusMemberRow{Index: arrIdx}
	}
	return members
}

// spanEndAt 返回有序不交段集中覆盖时刻 b^+（StartUs <= b < EndUs）那一段的终点。
func spanEndAt(spans []calendar.Span, b int64) (int64, bool) {
	i := sort.Search(len(spans), func(j int) bool { return spans[j].EndUs > b })
	if i < len(spans) && spans[i].StartUs <= b {
		return spans[i].EndUs, true
	}
	return 0, false
}

// barrierEndAt 优先在剥离休班后的有效段中查找 b^+ 所在障碍终点，若障碍恰始于休班（阻断跨夜排槽包络）则回退原始障碍段。
func barrierEndAt(eff, raw []calendar.Span, b int64) (int64, bool) {
	if end, ok := spanEndAt(eff, b); ok {
		return end, true
	}
	return spanEndAt(raw, b)
}

// collectGapFocuses 收集单原因的 Tier-1 紧接开工焦点、Tier-2 容量不足硬障碍真实区间焦点与 Tier-3 资料缺口焦点。
func collectGapFocuses(
	repPos int, nodeIdx, arrangementIdx uint32, gapLo, gapHi int64, reachesStart, canBlockGate, canBlockResource bool,
	a wire.ArrangementInputRow, sourceIdx uint32, idx *delayResIndex,
	ctx delayGapContext, proofs []wire.DelayProofRow, out *[]delayFocusCand,
) {
	// 判断时刻 t 到 gapHi 之间是否无有效工作时间（即 t 紧接开工，中间至多隔着已知休班）。
	noWorkUntilStart := func(t int64) bool {
		if t == gapHi {
			return true
		}
		if !ctx.hasShiftCal {
			return false
		}
		return ctx.shiftCal.knownCovers(t, gapHi) && !spanListOverlaps(ctx.perm, t, gapHi)
	}

	baseOut := len(*out)
	addDedup := func(cand delayFocusCand) {
		for _, prev := range (*out)[baseOut:] {
			if prev.kind == cand.kind && prev.startUs == cand.startUs {
				return
			}
		}
		*out = append(*out, cand)
	}

	if reachesStart {
		// 1. 放行门控：仅对非实绩段按 4 类各自独立生成单原因焦点，AtUs 严格绑定原始 g.ReleaseUs。
		if canBlockGate {
			for k := wire.DelayGateKind(0); k <= wire.DelayGateFixed; k++ {
				release := ctx.gateRelease[k]
				if gapLo < release && release <= gapHi && noWorkUntilStart(release) {
					*out = append(*out, delayFocusCand{
						tier:           1,
						repPos:         repPos,
						nodeIdx:        nodeIdx,
						arrangementIdx: arrangementIdx,
						kind:           wire.DelayFocusGate,
						startUs:        gapLo,
						atUs:           release,
						evidence:       gateEvidenceBit(k),
					})
				}
			}
		}

		// 2/3/4. 资源阻断焦点：仅对因果可受资源阻断的正工时计划段签发，且必须严格晚于放行下界 x0 并裁去放行前区间。
		if canBlockResource {
			x0 := slices.Max(ctx.gateRelease[:])
			// 2. 设备停机：仅基于剥离休班后的有效停机段签发，members 为空。
			if len(ctx.effDt) > 0 {
				last := ctx.effDt[len(ctx.effDt)-1]
				if last.EndUs > x0 && noWorkUntilStart(last.EndUs) {
					addDedup(delayFocusCand{
						tier:           1,
						repPos:         repPos,
						nodeIdx:        nodeIdx,
						arrangementIdx: arrangementIdx,
						kind:           wire.DelayFocusDowntime,
						startUs:        max(x0, last.StartUs),
						atUs:           last.EndUs,
						evidence:       wire.DelayEvidenceMachineDowntime,
					})
				}
			}

			// 3. 设备占机：仅取设备轴成员。
			if len(ctx.effMach) > 0 {
				last := ctx.effMach[len(ctx.effMach)-1]
				if last.EndUs > x0 && noWorkUntilStart(last.EndUs) {
					arrs, activeCnt := idx.resource(sourceIdx, false, a.MachineIdx).membersAt(last.EndUs, true, a.OpIdx)
					addDedup(delayFocusCand{
						tier:           1,
						repPos:         repPos,
						nodeIdx:        nodeIdx,
						arrangementIdx: arrangementIdx,
						kind:           wire.DelayFocusMachine,
						startUs:        max(x0, last.StartUs),
						atUs:           last.EndUs,
						evidence:       wire.DelayEvidenceMachineBusy,
						activeCount:    activeCnt,
						capLimit:       1,
						members:        arrIdxToFocusMembers(arrs),
					})
				}
			}

			// 4. 人员满载：仅取人员轴成员。
			if len(ctx.effOp) > 0 {
				last := ctx.effOp[len(ctx.effOp)-1]
				if last.EndUs > x0 && noWorkUntilStart(last.EndUs) {
					arrs, activeCnt := idx.resource(sourceIdx, true, a.OperatorIdx).membersAt(last.EndUs, true, a.OpIdx)
					addDedup(delayFocusCand{
						tier:           1,
						repPos:         repPos,
						nodeIdx:        nodeIdx,
						arrangementIdx: arrangementIdx,
						kind:           wire.DelayFocusOperator,
						startUs:        max(x0, last.StartUs),
						atUs:           last.EndUs,
						evidence:       wire.DelayEvidenceOperatorSaturated,
						activeCount:    activeCnt,
						capLimit:       ctx.opCap,
						members:        arrIdxToFocusMembers(arrs),
					})
				}
			}
		}
	}

	// Tier-2：容量不足硬障碍焦点，表达从障碍起点 b 开始的真实障碍有效区间 [b, obsEnd)。
	for _, p := range proofs {
		if p.Kind != wire.DelayProofInsufficientBeforeBarrier {
			continue
		}
		b := p.EndUs
		if p.BarrierMask&wire.DelayEvidenceMachineDowntime != 0 {
			if obsEnd, ok := barrierEndAt(ctx.effDt, ctx.rawDt, b); ok {
				addDedup(delayFocusCand{
					tier:           2,
					repPos:         repPos,
					nodeIdx:        nodeIdx,
					arrangementIdx: arrangementIdx,
					kind:           wire.DelayFocusDowntime,
					startUs:        b,
					atUs:           obsEnd,
					evidence:       wire.DelayEvidenceMachineDowntime,
				})
			}
		}
		if p.BarrierMask&wire.DelayEvidenceMachineBusy != 0 {
			if obsEnd, ok := barrierEndAt(ctx.effMach, ctx.rawMach, b); ok {
				arrs, activeCnt := idx.resource(sourceIdx, false, a.MachineIdx).membersAt(b, false, a.OpIdx)
				addDedup(delayFocusCand{
					tier:           2,
					repPos:         repPos,
					nodeIdx:        nodeIdx,
					arrangementIdx: arrangementIdx,
					kind:           wire.DelayFocusMachine,
					startUs:        b,
					atUs:           obsEnd,
					evidence:       wire.DelayEvidenceMachineBusy,
					activeCount:    activeCnt,
					capLimit:       1,
					members:        arrIdxToFocusMembers(arrs),
				})
			}
		}
		if p.BarrierMask&wire.DelayEvidenceOperatorSaturated != 0 {
			if obsEnd, ok := barrierEndAt(ctx.effOp, ctx.rawOp, b); ok {
				arrs, activeCnt := idx.resource(sourceIdx, true, a.OperatorIdx).membersAt(b, false, a.OpIdx)
				addDedup(delayFocusCand{
					tier:           2,
					repPos:         repPos,
					nodeIdx:        nodeIdx,
					arrangementIdx: arrangementIdx,
					kind:           wire.DelayFocusOperator,
					startUs:        b,
					atUs:           obsEnd,
					evidence:       wire.DelayEvidenceOperatorSaturated,
					activeCount:    activeCnt,
					capLimit:       ctx.opCap,
					members:        arrIdxToFocusMembers(arrs),
				})
			}
		}
	}

	// Tier-3：关键资料/日历/停用资源缺口。
	if ctx.integrityEvidence != 0 {
		*out = append(*out, delayFocusCand{
			tier:           3,
			repPos:         repPos,
			nodeIdx:        nodeIdx,
			arrangementIdx: arrangementIdx,
			kind:           wire.DelayFocusIntegrity,
			startUs:        gapLo,
			atUs:           gapHi,
			evidence:       ctx.integrityEvidence,
		})
	}
}

func selectTopFocuses(cands []delayFocusCand) []delayFocusCand {
	if len(cands) == 0 {
		return nil
	}
	slices.SortStableFunc(cands, func(a, b delayFocusCand) int {
		return cmp.Or(
			cmp.Compare(a.tier, b.tier),
			cmp.Compare(b.repPos, a.repPos),
			cmp.Compare(b.atUs, a.atUs),
			cmp.Compare(a.kind, b.kind),
			cmp.Compare(a.evidence, b.evidence),
			cmp.Compare(a.nodeIdx, b.nodeIdx),
		)
	})
	return cands[:min(len(cands), 3)]
}

func collectSpanCuts(lo, hi int64, a, b []calendar.Span) []int64 {
	cuts := make([]int64, 0, 8)
	cuts = append(cuts, lo, hi)
	cuts = appendSpanCutpoints(cuts, lo, hi, a)
	cuts = appendSpanCutpoints(cuts, lo, hi, b)
	slices.Sort(cuts)
	return slices.Compact(cuts)
}

func appendSpanCutpoints(dst []int64, lo, hi int64, spans []calendar.Span) []int64 {
	if len(spans) == 0 {
		return dst
	}
	i := sort.Search(len(spans), func(j int) bool { return spans[j].EndUs > lo })
	for ; i < len(spans) && spans[i].StartUs < hi; i++ {
		if spans[i].StartUs > lo {
			dst = append(dst, spans[i].StartUs)
		}
		if spans[i].EndUs < hi {
			dst = append(dst, spans[i].EndUs)
		}
	}
	return dst
}

// spanListContains 报告正长区间 [lo, hi) 整段落在有序不交段集 spans 中某一段内。
func spanListContains(spans []calendar.Span, lo, hi int64) bool {
	if len(spans) == 0 {
		return false
	}
	i := sort.Search(len(spans), func(j int) bool { return spans[j].EndUs >= hi })
	return i < len(spans) && spans[i].StartUs <= lo
}

// spanListOverlaps 报告正长区间 [lo, hi) 与有序不交段集 spans 是否存在正长交集。
func spanListOverlaps(spans []calendar.Span, lo, hi int64) bool {
	if len(spans) == 0 || lo >= hi {
		return false
	}
	i := sort.Search(len(spans), func(j int) bool { return spans[j].EndUs > lo })
	return i < len(spans) && spans[i].StartUs < hi
}
