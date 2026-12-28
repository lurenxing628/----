package project

import (
	"math/bits"
	"math/rand/v2"
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// bruteBusySpans 按定义对每个原子切点独立统计排除 selfOp 后的活跃不同工序数，作为 delayResTimeline 的对拍器。
func bruteBusySpans(arrs []wire.ArrangementInputRow, members []wire.DelaySourceMemberInputRow, isOp bool, resIdx uint32, cap uint8, lo, hi int64, selfOp uint32) []calendar.Span {
	if cap == 0 || lo >= hi {
		return nil
	}
	cuts := []int64{lo, hi}
	for _, m := range members {
		a := arrs[m.ArrangementIdx]
		if a.EndUs <= a.StartUs || a.OpIdx == selfOp {
			continue
		}
		if isOp && (!a.HasOperator || a.OperatorIdx != resIdx) {
			continue
		}
		if !isOp && (!a.HasMachine || a.MachineIdx != resIdx) {
			continue
		}
		if lo < a.StartUs && a.StartUs < hi {
			cuts = append(cuts, a.StartUs)
		}
		if lo < a.EndUs && a.EndUs < hi {
			cuts = append(cuts, a.EndUs)
		}
	}
	slices.Sort(cuts)
	cuts = slices.Compact(cuts)
	var out []calendar.Span
	for i := 0; i+1 < len(cuts); i++ {
		s, e := cuts[i], cuts[i+1]
		ops := map[uint32]bool{}
		for _, m := range members {
			a := arrs[m.ArrangementIdx]
			if a.EndUs <= a.StartUs || a.OpIdx == selfOp {
				continue
			}
			if isOp && (!a.HasOperator || a.OperatorIdx != resIdx) {
				continue
			}
			if !isOp && (!a.HasMachine || a.MachineIdx != resIdx) {
				continue
			}
			if a.StartUs <= s && e <= a.EndUs {
				ops[a.OpIdx] = true
			}
		}
		if len(ops) >= int(cap) {
			if last := len(out) - 1; last >= 0 && out[last].EndUs == s {
				out[last].EndUs = e
			} else {
				out = append(out, calendar.Span{StartUs: s, EndUs: e})
			}
		}
	}
	return out
}

func bruteDowntimeCovers(dts []wire.DowntimeInputRow, machIdx uint32, lo, hi int64) bool {
	if lo >= hi {
		return false
	}
	var spans []calendar.Span
	for _, d := range dts {
		if d.MachineIdx == machIdx && d.EndUs > lo && d.StartUs < hi {
			spans = append(spans, calendar.Span{StartUs: max(lo, d.StartUs), EndUs: min(hi, d.EndUs)})
		}
	}
	u := occUnion(spans)
	return len(u) == 1 && u[0].StartUs == lo && u[0].EndUs == hi
}

const (
	propOfficialArchiveMissing = wire.DelayMissingCalendar | wire.DelayMissingDowntime | wire.DelayMissingCapacity | wire.DelayMissingRelease
	propOptionalMissingBits    = wire.DelayMissingOccupancy | wire.DelayMissingEffort | wire.DelayMissingExecution
)

func genRandomDelayMissing(rng *rand.Rand) uint16 {
	var opt uint16
	if rng.IntN(3) == 0 {
		opt = uint16(rng.IntN(256)) & propOptionalMissingBits
	}
	switch rng.IntN(6) {
	case 0:
		// 历史正式计划归档四域联动（Calendar|Downtime|Capacity|Release）+ 可选缺项
		return propOfficialArchiveMissing | opt
	case 1:
		// 缺放行资料（report_live / run_admission 对照），保留大部分无 DelayMissingOccupancy 以命中资源桶
		if rng.IntN(3) != 0 {
			opt &^= wire.DelayMissingOccupancy
		}
		return wire.DelayMissingRelease | opt
	case 2:
		return opt
	default:
		return 0
	}
}

func genRandomDelayRequest(rng *rand.Rand) wire.ProjectRequest {
	nMachines := 1 + rng.IntN(3)
	nOps := 1 + rng.IntN(3)
	unread := rng.IntN(8) == 0

	machines := make([]wire.CalMachineRow, nMachines)
	for i := range machines {
		machines[i].State = wire.CalResourceActive
		switch rng.IntN(10) {
		case 0:
			machines[i].State = wire.CalResourceInactive
		case 1:
			machines[i].State = wire.CalResourceMissing
		}
	}
	ops := make([]wire.CalOperatorRow, nOps)
	for i := range ops {
		st := wire.CalResourceActive
		cap := uint8(1 + rng.IntN(4))
		switch rng.IntN(10) {
		case 0:
			st = wire.CalResourceInactive
		case 1:
			st = wire.CalResourceMissing
			cap = 0
		}
		ops[i] = wire.CalOperatorRow{State: st, MaxMachines: cap}
	}

	var req wire.ProjectRequest
	if unread {
		req = wire.ProjectRequest{
			OutputMask:    wire.BitDeliveryVerdict | wire.BitDelayDiagnosis,
			MachineCount:  uint32(nMachines),
			OperatorCount: uint32(nOps),
			CalUnread:     true,
			CalMachines:   machines,
			CalOperators:  ops,
		}
	} else {
		eff := uint16(5000 + rng.IntN(3)*2500)
		spanDays := int32(1 + rng.IntN(4))
		req = delayCalRequest(testDay0-1, testDay0+spanDays, eff, machines, ops)
		nDt := rng.IntN(4)
		for i := 0; i < nDt; i++ {
			s := hm(int64(rng.IntN(48)), 0)
			e := s + int64(1+rng.IntN(6))*hourUs
			req.Downtimes = append(req.Downtimes, wire.DowntimeInputRow{
				MachineIdx: uint32(rng.IntN(nMachines)), StartUs: s, EndUs: e, RowID: int64(i + 1),
			})
		}
	}

	nSources := 2
	req.DelaySources = make([]wire.DelaySourceInputRow, nSources)
	nBg := rng.IntN(6)
	for i := 0; i < nBg; i++ {
		s := hm(int64(rng.IntN(60)-12), 0)
		e := s + int64(rng.IntN(8))*hourUs
		hasM := rng.IntN(5) != 0
		hasO := rng.IntN(5) != 0
		var mIdx, oIdx uint32
		if hasM {
			mIdx = uint32(rng.IntN(nMachines))
		}
		if hasO {
			oIdx = uint32(rng.IntN(nOps))
		}
		req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
			StartUs: s, EndUs: e, OpIdx: uint32(i), HasMachine: hasM, MachineIdx: mIdx, HasOperator: hasO, OperatorIdx: oIdx,
		})
	}

	type tgtBuild struct {
		dlvIdx  uint32
		srcIdx  uint32
		missing uint16
		nodes   []wire.DelayNodeInputRow
		segs    []wire.DelayNodeSegmentInputRow
		preds   []wire.DelayPredecessorInputRow
		gates   []wire.DelayGateInputRow
	}
	var tgts []tgtBuild
	nTargets := 1 + rng.IntN(3)
	for ti := 0; ti < nTargets; ti++ {
		srcIdx := uint32(rng.IntN(nSources))
		batchUrgent := rng.IntN(2) == 0
		var tb tgtBuild
		tb.srcIdx = srcIdx
		tb.missing = genRandomDelayMissing(rng)

		pattern := rng.IntN(8)
		var maxEnd int64 = hm(10, 0)
		switch pattern {
		case 0:
			// 合法凸合并外协组（含 1 道实绩外协锚定 + 2 道 ExternalFixed 派生）-> 后继自制工序
			s := hm(int64(8+rng.IntN(8)), 0)
			e := s + 4*hourUs
			maxEnd = e + 2*hourUs
			baseArr := uint32(len(req.Arrangements))
			req.Arrangements = append(req.Arrangements,
				wire.ArrangementInputRow{StartUs: s, EndUs: e, OpIdx: baseArr},
				wire.ArrangementInputRow{StartUs: s, EndUs: e, OpIdx: baseArr + 1},
				wire.ArrangementInputRow{StartUs: s, EndUs: e, OpIdx: baseArr + 2},
				wire.ArrangementInputRow{StartUs: e, EndUs: maxEnd, OpIdx: baseArr + 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			)
			var firstRole, tailRole wire.DelayRole
			switch rng.IntN(3) {
			case 0:
				firstRole, tailRole = wire.DelayRoleExternal, wire.DelayRoleExternal
			case 1:
				firstRole, tailRole = wire.DelayRoleExternalActual, wire.DelayRoleExternalFixed
			default:
				firstRole, tailRole = wire.DelayRoleExternalActual, wire.DelayRoleExternalActual
			}
			tb.nodes = []wire.DelayNodeInputRow{
				{ArrangementIdx: baseArr, GateCount: 1, GroupPlusOne: 5, Role: firstRole, Urgent: batchUrgent},
				{ArrangementIdx: baseArr + 1, PredCount: 1, GroupPlusOne: 5, Role: tailRole, Urgent: batchUrgent},
				{ArrangementIdx: baseArr + 2, PredCount: 1, GroupPlusOne: 5, Role: tailRole, Urgent: batchUrgent},
				{ArrangementIdx: baseArr + 3, PredCount: 1, Role: wire.DelayRolePlanned, Urgent: batchUrgent, HasWork: true, WorkUs: 2 * hourUs},
			}
			tb.preds = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}, {PredNodeIdx: 1}, {PredNodeIdx: 2}}
			tb.gates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: s}}
		case 1:
			// 长线性工艺链（5 节点，轮换机台/人员以覆盖资源争用与工艺前驱）
			t0 := hm(int64(8+rng.IntN(4)), 0)
			baseArr := uint32(len(req.Arrangements))
			const chainLen = 5
			for i := 0; i < chainLen; i++ {
				s := t0 + int64(i)*hourUs
				e := s + hourUs
				req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
					StartUs: s, EndUs: e, OpIdx: baseArr + uint32(i),
					HasMachine: true, MachineIdx: uint32(i % nMachines),
					HasOperator: true, OperatorIdx: uint32(i % nOps),
				})
				var predCnt uint32
				if i > 0 {
					predCnt = 1
					tb.preds = append(tb.preds, wire.DelayPredecessorInputRow{PredNodeIdx: uint32(i - 1)})
				}
				tb.nodes = append(tb.nodes, wire.DelayNodeInputRow{
					ArrangementIdx: baseArr + uint32(i), PredCount: predCnt,
					Role: wire.DelayRolePlanned, Urgent: batchUrgent,
				})
				maxEnd = e
			}
		case 2:
			// 带历史实绩段 + 自由间隔 + 计划余段的 DelayRolePaused（覆盖转机 M2/O2 -> M1/O1 与跨段齐套门控）
			mIdxA := uint32(rng.IntN(nMachines))
			oIdxA := uint32(rng.IntN(nOps))
			mIdxB := uint32((int(mIdxA) + 1) % nMachines)
			oIdxB := uint32((int(oIdxA) + 1) % nOps)
			baseArr := uint32(len(req.Arrangements))
			remStart := hm(14, 0)
			remEnd := hm(18, 0)
			workUs := int64(2+rng.IntN(4)) * hourUs
			if rng.IntN(3) == 0 {
				// 零工时点余段 [14:00, 14:00)
				remEnd = remStart
				workUs = 0
			}
			req.Arrangements = append(req.Arrangements,
				wire.ArrangementInputRow{StartUs: hm(9, 0), EndUs: remEnd, OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxB, HasOperator: true, OperatorIdx: oIdxB},
				wire.ArrangementInputRow{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxA, HasOperator: true, OperatorIdx: oIdxA},
				wire.ArrangementInputRow{StartUs: remStart, EndUs: remEnd, OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxB, HasOperator: true, OperatorIdx: oIdxB},
			)
			maxEnd = remEnd
			tb.nodes = []wire.DelayNodeInputRow{{
				ArrangementIdx: baseArr, GateCount: 2, Role: wire.DelayRolePaused, Urgent: batchUrgent,
				HasWork: true, WorkUs: workUs, SegCount: 2,
			}}
			tb.segs = []wire.DelayNodeSegmentInputRow{
				{ArrangementIdx: baseArr + 1, IsActual: true},
				{ArrangementIdx: baseArr + 2, IsActual: false},
			}
			readyAt := hm(int64(12+rng.IntN(4)), 0)
			if rng.IntN(3) == 0 {
				readyAt = hm(9, 0)
			}
			tb.gates = []wire.DelayGateInputRow{
				{Kind: wire.DelayGatePause, ReleaseUs: hm(int64(11+rng.IntN(3)), 0)},
				{Kind: wire.DelayGateReady, ReleaseUs: readyAt},
			}
		case 3:
			// 线性链：前序计划工序 → 末序 DelayRoleExternalActual（使整批合法属 DlvSourcePlanned 且末序实绩带门控）或无实绩单计划段续占
			baseArr := uint32(len(req.Arrangements))
			s := hm(int64(8+rng.IntN(6)), 0)
			if rng.IntN(2) == 0 {
				extStart := s + hourUs
				extEnd := extStart + 4*hourUs
				maxEnd = extEnd
				req.Arrangements = append(req.Arrangements,
					wire.ArrangementInputRow{
						StartUs: s, EndUs: extStart, OpIdx: baseArr,
						HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0,
					},
					wire.ArrangementInputRow{StartUs: extStart, EndUs: extEnd, OpIdx: baseArr + 1},
				)
				tb.nodes = []wire.DelayNodeInputRow{
					{ArrangementIdx: baseArr, Role: wire.DelayRolePlanned, Urgent: batchUrgent},
					{ArrangementIdx: baseArr + 1, PredCount: 1, GateCount: 1, Role: wire.DelayRoleExternalActual, Urgent: batchUrgent},
				}
				tb.preds = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}
				tb.gates = []wire.DelayGateInputRow{{Kind: wire.DelayGateReady, ReleaseUs: extStart}}
			} else {
				e := s + 4*hourUs
				maxEnd = e
				req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
					StartUs: s, EndUs: e, OpIdx: baseArr, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0,
				})
				tb.nodes = []wire.DelayNodeInputRow{{
					ArrangementIdx: baseArr, Role: wire.DelayRoleContinuation, Urgent: batchUrgent, HasFirstStart: true, FirstStartUs: s - 2*hourUs, SegCount: 1,
				}}
				tb.segs = []wire.DelayNodeSegmentInputRow{{ArrangementIdx: baseArr, IsActual: false}}
			}
		case 4:
			// 首序自制多段分离完工实绩（DelayRoleActual + SegCount==2，全段 IsActual=true）-> 次序计划工序
			mIdxA := uint32(rng.IntN(nMachines))
			oIdxA := uint32(rng.IntN(nOps))
			mIdxB := uint32((int(mIdxA) + 1) % nMachines)
			oIdxB := uint32((int(oIdxA) + 1) % nOps)
			baseArr := uint32(len(req.Arrangements))
			s1 := hm(int64(8+rng.IntN(4)), 0)
			e1 := s1 + 2*hourUs
			s2 := e1 + int64(1+rng.IntN(3))*hourUs
			e2 := s2 + 2*hourUs
			pEnd := e2 + 2*hourUs
			maxEnd = pEnd
			req.Arrangements = append(req.Arrangements,
				wire.ArrangementInputRow{StartUs: s1, EndUs: e2, OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxA, HasOperator: true, OperatorIdx: oIdxA},
				wire.ArrangementInputRow{StartUs: s1, EndUs: e1, OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxA, HasOperator: true, OperatorIdx: oIdxA},
				wire.ArrangementInputRow{StartUs: s2, EndUs: e2, OpIdx: baseArr, HasMachine: true, MachineIdx: mIdxB, HasOperator: true, OperatorIdx: oIdxB},
				wire.ArrangementInputRow{StartUs: e2, EndUs: pEnd, OpIdx: baseArr + 1, HasMachine: true, MachineIdx: mIdxA, HasOperator: true, OperatorIdx: oIdxA},
			)
			tb.nodes = []wire.DelayNodeInputRow{
				{ArrangementIdx: baseArr, Role: wire.DelayRoleActual, Urgent: batchUrgent, SegCount: 2},
				{ArrangementIdx: baseArr + 3, PredCount: 1, Role: wire.DelayRolePlanned, Urgent: batchUrgent, HasWork: true, WorkUs: 2 * hourUs},
			}
			tb.segs = []wire.DelayNodeSegmentInputRow{
				{ArrangementIdx: baseArr + 1, IsActual: true},
				{ArrangementIdx: baseArr + 2, IsActual: true},
			}
			tb.preds = []wire.DelayPredecessorInputRow{{PredNodeIdx: 0}}
		default:
			nNodes := rng.IntN(5)
			for ni := 0; ni < nNodes; ni++ {
				s := hm(int64(rng.IntN(60)-12), 0)
				e := s + int64(rng.IntN(8))*hourUs
				if ni == 0 || e > maxEnd {
					maxEnd = e
				}
				role := wire.DelayRole(rng.IntN(9))
				isExt := delayRoleIsExternal(role)
				var hasM, hasO bool
				var mIdx, oIdx uint32
				if !isExt {
					hasM = rng.IntN(4) != 0
					hasO = rng.IntN(4) != 0
					if hasM {
						mIdx = uint32(rng.IntN(nMachines))
					}
					if hasO {
						oIdx = uint32(rng.IntN(nOps))
					}
				}
				arrIdx := uint32(len(req.Arrangements))
				req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
					StartUs: s, EndUs: e, OpIdx: arrIdx, HasMachine: hasM, MachineIdx: mIdx, HasOperator: hasO, OperatorIdx: oIdx,
				})
				var hasWork bool
				var workUs int64
				if delayRoleIsPlanned(role) && rng.IntN(2) == 0 {
					hasWork = true
					workUs = int64(rng.IntN(6)) * hourUs
				}
				hasFirst := rng.IntN(4) == 0
				var firstUs int64
				if hasFirst {
					firstUs = s - int64(rng.IntN(5))*hourUs
				}
				var predCnt, gateCnt, segCnt uint32
				if ni > 0 {
					tb.preds = append(tb.preds, wire.DelayPredecessorInputRow{PredNodeIdx: uint32(ni - 1)})
					predCnt = 1
				}
				if rng.IntN(2) == 0 {
					tb.gates = append(tb.gates, wire.DelayGateInputRow{
						Kind: wire.DelayGateKind(rng.IntN(4)), ReleaseUs: s + int64(rng.IntN(10)-5)*hourUs,
					})
					gateCnt = 1
				}
				if role == wire.DelayRoleActual && e-s >= 2*hourUs && rng.IntN(3) == 0 {
					// 自制多段完工实绩（全段 IsActual=true，中间可留真实间隔）
					spanH := (e - s) / hourUs
					seg1End := s + hourUs
					seg2Start := e - hourUs
					if spanH >= 3 && rng.IntN(2) == 0 {
						seg1End = s + hourUs
						seg2Start = s + (spanH-1)*hourUs
					}
					var mIdxB, oIdxB uint32
					if hasM {
						mIdxB = uint32(rng.IntN(nMachines))
					}
					if hasO {
						oIdxB = uint32(rng.IntN(nOps))
					}
					segA := uint32(len(req.Arrangements))
					req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
						StartUs: s, EndUs: seg1End, OpIdx: arrIdx, HasMachine: hasM, MachineIdx: mIdx, HasOperator: hasO, OperatorIdx: oIdx,
					})
					segB := uint32(len(req.Arrangements))
					req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
						StartUs: seg2Start, EndUs: e, OpIdx: arrIdx, HasMachine: hasM, MachineIdx: mIdxB, HasOperator: hasO, OperatorIdx: oIdxB,
					})
					tb.segs = append(tb.segs,
						wire.DelayNodeSegmentInputRow{ArrangementIdx: segA, IsActual: true},
						wire.DelayNodeSegmentInputRow{ArrangementIdx: segB, IsActual: true},
					)
					segCnt = 2
				} else if !isExt && !delayRoleIsActual(role) && e > s && rng.IntN(4) == 0 {
					mid := s + (e-s)/2
					var mIdxA, oIdxA uint32
					if hasM {
						mIdxA = uint32(rng.IntN(nMachines))
					}
					if hasO {
						oIdxA = uint32(rng.IntN(nOps))
					}
					segA := uint32(len(req.Arrangements))
					req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
						StartUs: s, EndUs: mid, OpIdx: arrIdx, HasMachine: hasM, MachineIdx: mIdxA, HasOperator: hasO, OperatorIdx: oIdxA,
					})
					segBStart := mid
					if rng.IntN(3) == 0 {
						// 零时长点余段 [e, e)
						segBStart = e
					}
					segB := uint32(len(req.Arrangements))
					req.Arrangements = append(req.Arrangements, wire.ArrangementInputRow{
						StartUs: segBStart, EndUs: e, OpIdx: arrIdx, HasMachine: hasM, MachineIdx: mIdx, HasOperator: hasO, OperatorIdx: oIdx,
					})
					tb.segs = append(tb.segs,
						wire.DelayNodeSegmentInputRow{ArrangementIdx: segA, IsActual: true},
						wire.DelayNodeSegmentInputRow{ArrangementIdx: segB, IsActual: false},
					)
					segCnt = 2
				}
				tb.nodes = append(tb.nodes, wire.DelayNodeInputRow{
					ArrangementIdx: arrIdx, PredCount: predCnt, GateCount: gateCnt,
					Role: role, Urgent: batchUrgent, HasWork: hasWork, WorkUs: workUs,
					HasFirstStart: hasFirst, FirstStartUs: firstUs, SegCount: segCnt,
				})
			}
		}

		hasPlannedNode := slices.ContainsFunc(tb.nodes, func(n wire.DelayNodeInputRow) bool {
			return !delayRoleIsActual(n.Role)
		})
		dueKind := wire.DlvDueSpecified
		comp := wire.DlvCompletionComplete
		finishDay := calendar.DayOf(maxEnd)
		var deadline int64
		switch rng.IntN(10) {
		case 0:
			dueKind = wire.DlvDueInvalid
		case 1:
			comp = wire.DlvCompletionDeferred
			deadline = int64(finishDay) * delayDayUs
		case 2:
			// 按期完成批次（DueDay 排他截止晚于 maxEnd 所在自然日，验证期望 targetIdx 过滤精确性）
			deadline = int64(finishDay+1+int32(rng.IntN(2))) * delayDayUs
		default:
			// 自然日排他截止边界（含临界零拖期与超期）
			deadline = int64(finishDay-int32(rng.IntN(3))) * delayDayUs
		}
		// 按 delivery.go:coverBatch 真实语义推导交付来源：全部节点均为实绩且无未排/待料时归入 DlvSourceCompletedActual；
		// 凡走 DlvSourcePlanned 的齐批必至少含 1 个非实绩计划节点，消除不可达合成组合。
		srcKind := wire.DlvSourcePlanned
		hasFinish := comp == wire.DlvCompletionComplete
		if comp == wire.DlvCompletionComplete && !hasPlannedNode {
			if len(tb.nodes) > 0 {
				srcKind = wire.DlvSourceCompletedActual
			} else {
				srcKind = wire.DlvSourceClosedOutActual
				hasFinish = false
			}
		}
		var finishUs int64
		if hasFinish {
			finishUs = maxEnd
		}
		tb.dlvIdx = uint32(len(req.DlvBatches))
		req.DlvBatches = append(req.DlvBatches, wire.DlvBatchInputRow{
			Kind: wire.DlvBatchSettled, DueKind: dueKind, Completion: comp, Source: srcKind,
			HasFinish: hasFinish, DeadlineUs: deadline, FinishUs: finishUs,
		})
		tgts = append(tgts, tb)
	}

	for si := 0; si < nSources; si++ {
		anchor := int64(testDay0+int32(rng.IntN(4)-1)) * delayDayUs
		var cnt uint32
		for ai := range req.Arrangements {
			if rng.IntN(3) == 0 {
				req.DelaySourceMembers = append(req.DelaySourceMembers, wire.DelaySourceMemberInputRow{
					ArrangementIdx: uint32(ai), IsActual: rng.IntN(3) == 0,
				})
				cnt++
			}
		}
		req.DelaySources[si] = wire.DelaySourceInputRow{AnchorUs: anchor, MemberCount: cnt}
	}

	for _, tb := range tgts {
		req.DelayTargets = append(req.DelayTargets, wire.DelayTargetInputRow{
			DlvBatchIdx: tb.dlvIdx, SourceIdx: tb.srcIdx, NodeCount: uint32(len(tb.nodes)), Missing: tb.missing,
		})
		req.DelayNodes = append(req.DelayNodes, tb.nodes...)
		req.DelayNodeSegments = append(req.DelayNodeSegments, tb.segs...)
		req.DelayPredecessors = append(req.DelayPredecessors, tb.preds...)
		req.DelayGates = append(req.DelayGates, tb.gates...)
	}
	return req
}

type delayVerifyStats struct {
	machineFocus           int
	operatorFocus          int
	downtimeFocus          int
	gateFocus              int
	processFocus           int
	provenGapPositive      int
	missingReleaseWithRes  int
	actualGateBlocked      int
	completedActualOverdue int
	hasCalendarUnknown     int
	noCalendarUnknown      int
	multiSegActual         int
}

func nodeOwnsArrIdx(req wire.ProjectRequest, in delayInput, globalNodeIdx int, arrIdx uint32) bool {
	node := req.DelayNodes[globalNodeIdx]
	if node.ArrangementIdx == arrIdx {
		return true
	}
	for _, s := range req.DelayNodeSegments[in.nodeSegOff[globalNodeIdx]:in.nodeSegOff[globalNodeIdx+1]] {
		if s.ArrangementIdx == arrIdx {
			return true
		}
	}
	return false
}

func evidenceToGateKind(ev uint16) (wire.DelayGateKind, bool) {
	switch ev {
	case wire.DelayEvidenceGateReady:
		return wire.DelayGateReady, true
	case wire.DelayEvidenceGateMaterial:
		return wire.DelayGateMaterial, true
	case wire.DelayEvidenceGatePause:
		return wire.DelayGatePause, true
	case wire.DelayEvidenceGateFixed:
		return wire.DelayGateFixed, true
	}
	return 0, false
}

func verifyDelayInvariants(t *testing.T, req wire.ProjectRequest, resp wire.ProjectResponse, stats *delayVerifyStats) {
	t.Helper()

	// 1) 独立从 DlvVerdicts 计算期望返回 DelayResultRow 的 targetIdx 集合（无漏、无重、无多余）。
	var wantTargets []uint32
	for ti, tgt := range req.DelayTargets {
		v := resp.DlvVerdicts[tgt.DlvBatchIdx]
		if v.Completion == wire.DlvCompletionComplete && (v.Risk == wire.DlvRiskOnTime || v.Risk == wire.DlvRiskNotApplicable) {
			continue
		}
		wantTargets = append(wantTargets, uint32(ti))
	}
	gotTargets := make([]uint32, len(resp.DelayResults))
	for i, res := range resp.DelayResults {
		gotTargets[i] = res.TargetIdx
	}
	if !slices.Equal(gotTargets, wantTargets) {
		t.Fatalf("DelayResults TargetIdx 集合不符: got=%v want=%v", gotTargets, wantTargets)
	}

	in, _, ok := admitDelayDiagnosis(&req)
	if !ok {
		t.Fatalf("合法请求 admitDelayDiagnosis 失败")
	}
	cal, _, ok := calendar.Admit(calendarTables(&req))
	if !ok {
		t.Fatalf("合法请求 calendar.Admit 失败")
	}

	// 1.5) 生产合法域不变量（[TestDelayDiagnosisProperties] 与 [FuzzDelayDiagnosis] 锁死）：
	// 自然日零点锚点与交期、合法四域联动缺失掩码、同批一致急件、合并外协组与资源归属、以及允许自制多段全实绩结构。
	for si, src := range req.DelaySources {
		if src.AnchorUs%delayDayUs != 0 {
			t.Fatalf("不可达合成样本：来源锚点 AnchorUs 必须落在自然日零点: source=%d anchor=%d", si, src.AnchorUs)
		}
	}
	for bi, b := range req.DlvBatches {
		if b.DueKind == wire.DlvDueSpecified && b.DeadlineUs%delayDayUs != 0 {
			t.Fatalf("不可达合成样本：指定交期 DeadlineUs 必须落在自然日零点边界: batch=%d deadline=%d", bi, b.DeadlineUs)
		}
	}
	for ti, tgt := range req.DelayTargets {
		const archiveGuardBits = wire.DelayMissingCalendar | wire.DelayMissingDowntime | wire.DelayMissingCapacity
		if tgt.Missing&archiveGuardBits != 0 && tgt.Missing&propOfficialArchiveMissing != propOfficialArchiveMissing {
			t.Fatalf("不可达合成样本：历史日历/停机/容量缺项仅随正式计划归档四域联动置位: target=%d missing=%#x", ti, tgt.Missing)
		}
		base := in.targetNodeOff[ti]
		for local := 0; local < int(tgt.NodeCount); local++ {
			gi := base + local
			node := req.DelayNodes[gi]
			a := req.Arrangements[node.ArrangementIdx]
			if local > 0 && node.Urgent != req.DelayNodes[base].Urgent {
				t.Fatalf("不可达合成样本：同批目标所有节点必须共用一致 Urgent: target=%d node=%d", ti, local)
			}
			if node.GroupPlusOne > 0 && !delayRoleIsExternal(node.Role) {
				t.Fatalf("不可达合成样本：合并外协组不得混入非外协角色: target=%d node=%+v", ti, node)
			}
			if delayRoleIsExternal(node.Role) && (a.HasMachine || a.HasOperator || node.SegCount != 0) {
				t.Fatalf("不可达合成样本：外协节点不得带机/人资源或多段结构: target=%d node=%+v arr=%+v", ti, node, a)
			}
			if !delayRoleIsPlanned(node.Role) && (node.HasWork || node.WorkUs != 0) {
				t.Fatalf("不可达合成样本：非计划角色不得携带可信排槽工时: target=%d node=%+v", ti, node)
			}
			if node.Role == wire.DelayRoleActual && node.SegCount > 0 {
				for _, s := range req.DelayNodeSegments[in.nodeSegOff[gi]:in.nodeSegOff[gi+1]] {
					if !s.IsActual {
						t.Fatalf("不可达合成样本：自制多段实绩节点的所有段必须 IsActual=true: target=%d node=%+v seg=%+v", ti, node, s)
					}
				}
			}
		}
	}

	var bOff, pOff, fOff, mOff int
	for _, res := range resp.DelayResults {
		tgt := req.DelayTargets[res.TargetIdx]
		b := req.DlvBatches[tgt.DlvBatchIdx]
		v := resp.DlvVerdicts[tgt.DlvBatchIdx]
		anchor := req.DelaySources[tgt.SourceIdx].AnchorUs
		srcMembers := req.DelaySourceMembers[in.sourceMemberOff[tgt.SourceIdx]:in.sourceMemberOff[tgt.SourceIdx+1]]

		var wantLedger int64
		if v.Completion == wire.DlvCompletionComplete && v.Risk == wire.DlvRiskOverdue && v.HasFinish {
			if res.DelayBeforeUs < 0 || res.DelayWithinUs < 0 {
				t.Fatalf("超期拆分出现负值: %+v", res)
			}
			if res.DelayBeforeUs+res.DelayWithinUs != v.FinishUs-b.DeadlineUs || v.FinishUs-b.DeadlineUs != v.DelayUs {
				t.Fatalf("超期拆分不守恒: before=%d within=%d delay=%d", res.DelayBeforeUs, res.DelayWithinUs, v.DelayUs)
			}
			if res.PreAnchorFinished != (v.FinishUs < anchor) {
				t.Fatalf("PreAnchorFinished 标记错: got=%v F=%d A=%d", res.PreAnchorFinished, v.FinishUs, anchor)
			}
			if v.Source == wire.DlvSourcePlanned {
				tgtNodes := req.DelayNodes[in.targetNodeOff[res.TargetIdx]:in.targetNodeOff[res.TargetIdx+1]]
				if !slices.ContainsFunc(tgtNodes, func(n wire.DelayNodeInputRow) bool { return !delayRoleIsActual(n.Role) }) {
					t.Fatalf("不可达合成样本：DlvSourcePlanned 齐批必须至少含 1 个非实绩计划节点: target=%d nodes=%+v", res.TargetIdx, tgtNodes)
				}
				wantLedger = max(int64(0), v.FinishUs-anchor)
			} else if res.BucketCount != 0 || res.ProofCount != 0 || res.FocusCount != 0 || res.ProvenExplainedGapUs != 0 {
				t.Fatalf("实绩批不应产出计划时间账/证明/焦点/核销工时: %+v", res)
			} else if stats != nil && v.Source == wire.DlvSourceCompletedActual {
				stats.completedActualOverdue++
			}
		} else if res.BucketCount != 0 || res.ProofCount != 0 || res.FocusCount != 0 || res.ProvenExplainedGapUs != 0 {
			t.Fatalf("非完整超期批不应产出计划时间账/证明/焦点/核销工时: %+v", res)
		}

		buckets := resp.DelayBuckets[bOff : bOff+int(res.BucketCount)]
		bOff += int(res.BucketCount)
		var total int64
		for i, bk := range buckets {
			if bk.DurationUs <= 0 {
				t.Fatalf("出现非正时长桶: %+v", bk)
			}
			if i > 0 && (bk.Phase < buckets[i-1].Phase || (bk.Phase == buckets[i-1].Phase && bk.Evidence <= buckets[i-1].Evidence)) {
				t.Fatalf("桶未严格升序去重: %+v", buckets)
			}
			if bk.Phase == wire.DelayPhaseGap && bk.Evidence&wire.DelayEvidenceNonWorking != 0 &&
				bk.Evidence&(wire.DelayEvidenceMachineBusy|wire.DelayEvidenceOperatorSaturated|wire.DelayEvidenceMachineDowntime) != 0 {
				t.Fatalf("NonWorking 桶未剥离机人停机: %+v", bk)
			}
			total += bk.DurationUs
		}
		// 2) 直接对照 max(0, v.FinishUs - anchor) 核验账本守恒，并核验 ProvenExplainedGapUs 与 HasCalendarUnknown 不变量。
		if total != wantLedger {
			t.Fatalf("桶总时长=%d != wantLedger=%d (F=%d A=%d)", total, wantLedger, v.FinishUs, anchor)
		}
		hasCalUnknownBucket := slices.ContainsFunc(buckets, func(bk wire.DelayBucketRow) bool {
			return (bk.Phase == wire.DelayPhaseGap && bk.Evidence&wire.DelayEvidenceCalendarUnknown != 0) ||
				(bk.Phase == wire.DelayPhasePlannedCalendarUnknown && bk.Evidence == 0)
		})
		if res.HasCalendarUnknown != hasCalUnknownBucket {
			t.Fatalf("HasCalendarUnknown=%v 与日历未知桶存在性=%v 不一致: res=%+v buckets=%+v",
				res.HasCalendarUnknown, hasCalUnknownBucket, res, buckets)
		}
		if res.HasCalendarUnknown {
			if res.Missing&wire.DelayMissingCalendar == 0 {
				t.Fatalf("HasCalendarUnknown=true 时必置 DelayMissingCalendar: res=%+v", res)
			}
			if res.FirstCalendarUnknownUs < anchor || res.FirstCalendarUnknownUs >= v.FinishUs {
				t.Fatalf("FirstCalendarUnknownUs=%d 越出观察区间 [%d, %d): res=%+v",
					res.FirstCalendarUnknownUs, anchor, v.FinishUs, res)
			}
			if stats != nil {
				stats.hasCalendarUnknown++
			}
		} else {
			if res.FirstCalendarUnknownUs != 0 {
				t.Fatalf("HasCalendarUnknown=false 时 FirstCalendarUnknownUs 必为 0: res=%+v", res)
			}
			if tgt.Missing&wire.DelayMissingCalendar == 0 && res.Missing&wire.DelayMissingCalendar != 0 {
				t.Fatalf("无日历未知段且输入未预置 DelayMissingCalendar 时不应误置位: res=%+v", res)
			}
			if stats != nil {
				stats.noCalendarUnknown++
			}
		}
		zeroEvidenceGapUs := bucketDuration(buckets, wire.DelayPhaseGap, 0)
		if res.ProvenExplainedGapUs < 0 || res.ProvenExplainedGapUs > zeroEvidenceGapUs {
			t.Fatalf("ProvenExplainedGapUs=%d 越界 [0, %d]: res=%+v buckets=%+v",
				res.ProvenExplainedGapUs, zeroEvidenceGapUs, res, buckets)
		}
		if stats != nil && res.ProvenExplainedGapUs > 0 {
			stats.provenGapPositive++
		}

		base := in.targetNodeOff[res.TargetIdx]
		proofs := resp.DelayProofs[pOff : pOff+int(res.ProofCount)]
		pOff += int(res.ProofCount)
		if tgt.Missing&wire.DelayMissingRelease != 0 {
			if len(proofs) != 0 || res.ProvenExplainedGapUs != 0 {
				t.Fatalf("缺失放行资料(DelayMissingRelease)时不得签发容量证明: proofs=%+v res=%+v", proofs, res)
			}
			const resEvBits = wire.DelayEvidenceMachineBusy | wire.DelayEvidenceOperatorSaturated | wire.DelayEvidenceMachineDowntime
			if stats != nil && slices.ContainsFunc(buckets, func(bk wire.DelayBucketRow) bool {
				return bk.Phase == wire.DelayPhaseGap && bk.Evidence&resEvBits != 0
			}) {
				stats.missingReleaseWithRes++
			}
		}
		for _, p := range proofs {
			if p.NodeIdx >= tgt.NodeCount || p.StartUs >= p.EndUs {
				t.Fatalf("非法容量证明: %+v", p)
			}
			if p.Kind == wire.DelayProofInsufficientBeforeBarrier && p.BarrierMask == 0 {
				t.Fatalf("InsufficientBeforeBarrier 缺少真实硬障碍掩码: %+v", p)
			}
			gi := base + int(p.NodeIdx)
			node := req.DelayNodes[gi]
			segs := delayNodeSegs(&req, in, gi, node)
			firstPlanned := slices.IndexFunc(segs, func(s wire.DelayNodeSegmentInputRow) bool { return !s.IsActual })
			if firstPlanned < 0 {
				t.Fatalf("证明对应节点缺少计划分段: proof=%+v node=%+v", p, node)
			}
			pa := req.Arrangements[segs[firstPlanned].ArrangementIdx]
			opSubj := calendar.Subject{Kind: wire.CalSubjectOperator, Idx: pa.OperatorIdx}
			if cal.WorkingUsBetween(opSubj, node.Urgent, p.StartUs, p.EndUs) <= 0 {
				t.Fatalf("容量证明区间 [%d, %d) 不含有效班内工时: proof=%+v", p.StartUs, p.EndUs, p)
			}
			_, _, st := cal.ForwardBounded(opSubj, node.Urgent, p.StartUs, node.WorkUs, calendar.DayOf(p.EndUs), true, p.EndUs)
			wantKind := wire.DelayProofSufficientCapacity
			if st != calendar.ForwardOK {
				wantKind = wire.DelayProofInsufficientBeforeBarrier
			}
			if p.Kind != wantKind {
				t.Fatalf("容量证明类型与 ForwardBounded 不符: got=%d want=%d proof=%+v", p.Kind, wantKind, p)
			}
		}

		// 3) Top-3 直接用字面量 3 断言。
		focuses := resp.DelayFocuses[fOff : fOff+int(res.FocusCount)]
		fOff += int(res.FocusCount)
		if len(focuses) > 3 {
			t.Fatalf("FocusCount=%d > 3", len(focuses))
		}
		tg := in.targets[res.TargetIdx]
		repSupers, _ := buildRepChain(tg)
		if stats != nil && len(buckets) > 0 {
			hasActualGateAtStart := false
			for _, sIdx := range repSupers {
				sn := tg.nodes[sIdx]
				if sn.groupPlusOne > 0 {
					if sn.allActual && sn.span.startUs > anchor && sn.span.startUs <= v.FinishUs {
						for _, g := range superNodeGates(&req, in, base, sn) {
							if g.ReleaseUs == sn.span.startUs {
								hasActualGateAtStart = true
							}
						}
					}
					continue
				}
				gi := base + int(sn.repNode)
				node := req.DelayNodes[gi]
				if node.Role == wire.DelayRoleActual && node.SegCount >= 2 {
					stats.multiSegActual++
				}
				gates := filterNonPauseGates(req.DelayGates[in.nodeGateOff[gi]:in.nodeGateOff[gi+1]])
				for _, seg := range delayNodeSegs(&req, in, gi, node) {
					if !seg.IsActual {
						continue
					}
					segStart := req.Arrangements[seg.ArrangementIdx].StartUs
					if segStart > anchor && segStart <= v.FinishUs {
						for _, g := range gates {
							if g.ReleaseUs == segStart {
								hasActualGateAtStart = true
							}
						}
					}
				}
			}
			if hasActualGateAtStart {
				stats.actualGateBlocked++
			}
		}
		for _, f := range focuses {
			if tgt.NodeCount > 0 && f.NodeIdx >= tgt.NodeCount {
				t.Fatalf("Focus NodeIdx %d >= NodeCount %d", f.NodeIdx, tgt.NodeCount)
			}
			if int(f.ArrangementIdx) >= len(req.Arrangements) || !nodeOwnsArrIdx(req, in, base+int(f.NodeIdx), f.ArrangementIdx) {
				t.Fatalf("Focus ArrangementIdx=%d 不属于节点 %d: %+v", f.ArrangementIdx, f.NodeIdx, f)
			}
			if f.StartUs > f.AtUs {
				t.Fatalf("焦点区间倒置 StartUs=%d > AtUs=%d: %+v", f.StartUs, f.AtUs, f)
			}
			if f.MemberCount > 16 {
				t.Fatalf("Focus MemberCount=%d > 16", f.MemberCount)
			}
			members := resp.DelayFocusMembers[mOff : mOff+int(f.MemberCount)]
			mOff += int(f.MemberCount)

			// 按 focus.ArrangementIdx 指向的具体受检分段精确验证资源/停机/门控/工艺焦点。
			switch f.Kind {
			case wire.DelayFocusMachine:
				if f.StartUs >= f.AtUs || f.Evidence != wire.DelayEvidenceMachineBusy || f.CapLimit != 1 || f.ActiveCount == 0 || len(members) == 0 {
					t.Fatalf("设备占机焦点单原因字段不合法: %+v", f)
				}
				a := req.Arrangements[f.ArrangementIdx]
				if !a.HasMachine {
					t.Fatalf("设备占机焦点指向无设备分段 ArrangementIdx=%d: %+v", f.ArrangementIdx, f)
				}
				busy := bruteBusySpans(req.Arrangements, srcMembers, false, a.MachineIdx, 1, f.StartUs, f.AtUs, a.OpIdx)
				if len(busy) != 1 || busy[0].StartUs != f.StartUs || busy[0].EndUs != f.AtUs {
					t.Fatalf("设备占机焦点 [%d, %d) 未在分段 ArrangementIdx=%d 机台 %d 存在完整有效异工序占机: %+v",
						f.StartUs, f.AtUs, f.ArrangementIdx, a.MachineIdx, f)
				}
				for _, m := range members {
					if int(m.Index) >= len(req.Arrangements) {
						t.Fatalf("设备焦点成员 ArrangementIdx 越界: %+v", m)
					}
					ma := req.Arrangements[m.Index]
					if !ma.HasMachine || ma.MachineIdx != a.MachineIdx || ma.OpIdx == a.OpIdx || ma.EndUs <= f.StartUs || ma.StartUs >= f.AtUs {
						t.Fatalf("设备焦点成员 %d 不匹配分段机台 %d 或区间 [%d, %d): focus=%+v member=%+v",
							m.Index, a.MachineIdx, f.StartUs, f.AtUs, f, ma)
					}
				}
				if stats != nil {
					stats.machineFocus++
				}
			case wire.DelayFocusOperator:
				if f.StartUs >= f.AtUs || f.Evidence != wire.DelayEvidenceOperatorSaturated || f.CapLimit == 0 || f.ActiveCount < uint32(f.CapLimit) || len(members) == 0 {
					t.Fatalf("人员满载焦点单原因字段不合法: %+v", f)
				}
				a := req.Arrangements[f.ArrangementIdx]
				if !a.HasOperator {
					t.Fatalf("人员满载焦点指向无人员分段 ArrangementIdx=%d: %+v", f.ArrangementIdx, f)
				}
				sat := bruteBusySpans(req.Arrangements, srcMembers, true, a.OperatorIdx, f.CapLimit, f.StartUs, f.AtUs, a.OpIdx)
				if len(sat) != 1 || sat[0].StartUs != f.StartUs || sat[0].EndUs != f.AtUs {
					t.Fatalf("人员满载焦点 [%d, %d) 未在分段 ArrangementIdx=%d 人员 %d 存在完整有效饱和: %+v",
						f.StartUs, f.AtUs, f.ArrangementIdx, a.OperatorIdx, f)
				}
				for _, m := range members {
					if int(m.Index) >= len(req.Arrangements) {
						t.Fatalf("人员焦点成员 ArrangementIdx 越界: %+v", m)
					}
					ma := req.Arrangements[m.Index]
					if !ma.HasOperator || ma.OperatorIdx != a.OperatorIdx || ma.OpIdx == a.OpIdx || ma.EndUs <= f.StartUs || ma.StartUs >= f.AtUs {
						t.Fatalf("人员焦点成员 %d 不匹配分段人员 %d 或区间 [%d, %d): focus=%+v member=%+v",
							m.Index, a.OperatorIdx, f.StartUs, f.AtUs, f, ma)
					}
				}
				if stats != nil {
					stats.operatorFocus++
				}
			case wire.DelayFocusDowntime:
				if f.StartUs >= f.AtUs || f.Evidence != wire.DelayEvidenceMachineDowntime || len(members) != 0 {
					t.Fatalf("停机焦点单原因字段不合法: %+v", f)
				}
				a := req.Arrangements[f.ArrangementIdx]
				if !a.HasMachine || !bruteDowntimeCovers(req.Downtimes, a.MachineIdx, f.StartUs, f.AtUs) {
					t.Fatalf("停机焦点 [%d, %d) 未被分段 ArrangementIdx=%d 设备 %d 停机区间覆盖: %+v",
						f.StartUs, f.AtUs, f.ArrangementIdx, a.MachineIdx, f)
				}
				if stats != nil {
					stats.downtimeFocus++
				}
			case wire.DelayFocusGate:
				gateKind, okKind := evidenceToGateKind(f.Evidence)
				if f.StartUs >= f.AtUs || len(members) != 0 || bits.OnesCount16(f.Evidence) != 1 || !okKind {
					t.Fatalf("门控焦点单原因字段不合法: %+v", f)
				}
				gi := base + int(f.NodeIdx)
				node := req.DelayNodes[gi]
				gates := req.DelayGates[in.nodeGateOff[gi]:in.nodeGateOff[gi+1]]
				gapHi := min(req.Arrangements[f.ArrangementIdx].StartUs, v.FinishUs)
				isSuper := false
				for _, sn := range tg.nodes {
					if sn.groupPlusOne > 0 && sn.repNode == f.NodeIdx {
						isSuper = true
						if sn.allActual {
							t.Fatalf("全实绩合并外协超节点不得签发门控焦点: focus=%+v sn=%+v", f, sn)
						}
						gates = superNodeGates(&req, in, base, sn)
						gapHi = min(sn.span.startUs, v.FinishUs)
						break
					}
				}
				if !isSuper {
					segs := delayNodeSegs(&req, in, gi, node)
					hasPlannedSeg := slices.ContainsFunc(segs, func(s wire.DelayNodeSegmentInputRow) bool {
						return !s.IsActual && s.ArrangementIdx == f.ArrangementIdx
					})
					if !hasPlannedSeg {
						t.Fatalf("纯实绩节点/实绩分段不得签发门控焦点: focus=%+v node=%+v segs=%+v", f, node, segs)
					}
				}
				if f.AtUs > gapHi {
					t.Fatalf("门控焦点 AtUs=%d 超出分段 gapHi=%d: %+v", f.AtUs, gapHi, f)
				}
				matchedRaw := false
				for _, g := range gates {
					if g.Kind == gateKind && g.ReleaseUs == f.AtUs {
						matchedRaw = true
					}
					if g.Kind == gateKind && g.ReleaseUs > f.AtUs {
						t.Fatalf("门控焦点 AtUs=%d 不是同类最大原始 ReleaseUs=%d: %+v", f.AtUs, g.ReleaseUs, f)
					}
				}
				if !matchedRaw {
					t.Fatalf("门控焦点 AtUs=%d 不等于该节点有效门控列表中的任何原始 ReleaseUs: focus=%+v gates=%+v", f.AtUs, f, gates)
				}
				if stats != nil {
					stats.gateFocus++
				}
			case wire.DelayFocusProcess:
				if f.MemberCount != 1 || len(members) != 1 {
					t.Fatalf("工艺前驱焦点必须携带 1 个前驱成员: focus=%+v members=%+v", f, members)
				}
				if len(repSupers) < 2 {
					t.Fatalf("代表链不足 2 个超节点却签发 DelayFocusProcess: %+v", f)
				}
				sink := tg.nodes[repSupers[len(repSupers)-1]]
				pred := tg.nodes[repSupers[len(repSupers)-2]]
				if f.NodeIdx != sink.repNode || members[0].Index != pred.repNode ||
					f.StartUs != pred.span.startUs || f.AtUs != pred.span.endUs ||
					f.ArrangementIdx != req.DelayNodes[base+int(sink.repNode)].ArrangementIdx {
					t.Fatalf("工艺前驱焦点前驱/衔接时刻/ArrangementIdx 不符: focus=%+v pred=%+v sink=%+v", f, pred, sink)
				}
				if stats != nil {
					stats.processFocus++
				}
			case wire.DelayFocusFinish:
				if f.ArrangementIdx != req.DelayNodes[base+int(f.NodeIdx)].ArrangementIdx {
					t.Fatalf("完工焦点 ArrangementIdx 不匹配节点主安排: %+v", f)
				}
			}

			if f.Kind == wire.DelayFocusMachine || f.Kind == wire.DelayFocusOperator || f.Kind == wire.DelayFocusDowntime {
				gi := base + int(f.NodeIdx)
				node := req.DelayNodes[gi]
				a := req.Arrangements[f.ArrangementIdx]
				segs := delayNodeSegs(&req, in, gi, node)
				hasPositivePlannedSeg := slices.ContainsFunc(segs, func(s wire.DelayNodeSegmentInputRow) bool {
					return !s.IsActual && s.ArrangementIdx == f.ArrangementIdx
				})
				if tgt.Missing&wire.DelayMissingRelease != 0 || !delayRoleIsPlanned(node.Role) || !hasPositivePlannedSeg || a.EndUs <= a.StartUs ||
					(node.HasWork && node.WorkUs <= 0) || f.StartUs >= f.AtUs {
					t.Fatalf("资源阻断焦点违反因果准入不变量: focus=%+v node=%+v arr=%+v missing=%d", f, node, a, tgt.Missing)
				}
				for _, p := range proofs {
					if p.NodeIdx == f.NodeIdx && f.StartUs < p.EndUs && p.StartUs < f.AtUs {
						t.Fatalf("资源/停机焦点 [%d, %d) 与前置自由段证明 [%d, %d) 重叠/错位: focus=%+v proof=%+v",
							f.StartUs, f.AtUs, p.StartUs, p.EndUs, f, p)
					}
				}
			}
		}
	}
	if bOff != len(resp.DelayBuckets) || pOff != len(resp.DelayProofs) ||
		fOff != len(resp.DelayFocuses) || mOff != len(resp.DelayFocusMembers) {
		t.Fatalf("响应表计数之和与切片总长不一致")
	}
}

func TestDelayDiagnosisProperties(t *testing.T) {
	rng := rand.New(rand.NewPCG(20261220, 42))
	var diagnosedPlanned, verifiedBusy int
	var stats delayVerifyStats
	for iter := 0; iter < 3500; iter++ {
		req := genRandomDelayRequest(rng)
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("第 %d 轮合法随机请求被拒: %+v", iter, rej)
		}
		verifyDelayInvariants(t, req, resp, &stats)
		for _, res := range resp.DelayResults {
			if res.BucketCount > 0 {
				diagnosedPlanned++
			}
		}

		// 每 10 轮对两个 Source 的资源扫描与暴力对拍器逐点核对一次（覆盖 K=1..4、selfOp 排除与双源隔离）。
		if iter%10 == 0 && len(req.DelaySources) > 0 && len(req.Arrangements) > 0 {
			cal, _, ok := calendar.Admit(calendarTables(&req))
			if !ok {
				t.Fatalf("cal admit 失败")
			}
			in, _, ok := admitDelayDiagnosis(&req)
			if !ok {
				t.Fatalf("delay admit 失败")
			}
			allSources := make([]bool, len(req.DelaySources))
			for i := range allSources {
				allSources[i] = true
			}
			idx := buildDelayResIndex(&req, in, cal, allSources)
			selfOp := req.Arrangements[0].OpIdx
			lo, hi := hm(-12, 0), hm(60, 0)
			for si := uint32(0); si < uint32(len(req.DelaySources)); si++ {
				srcMembers := req.DelaySourceMembers[in.sourceMemberOff[si]:in.sourceMemberOff[si+1]]
				for o := uint32(0); o < req.OperatorCount; o++ {
					cap := cal.OperatorCapacity(o)
					got := idx.resource(si, true, o).busySpans(lo, hi, selfOp)
					want := bruteBusySpans(req.Arrangements, srcMembers, true, o, cap, lo, hi, selfOp)
					if !slices.Equal(got, want) {
						t.Fatalf("第 %d 轮 Source=%d 人员 %d (K=%d) 饱和区间与暴力对拍不符:\ngot =%+v\nwant=%+v", iter, si, o, cap, got, want)
					}
					verifiedBusy++
				}
				for m := uint32(0); m < req.MachineCount; m++ {
					got := idx.resource(si, false, m).busySpans(lo, hi, selfOp)
					want := bruteBusySpans(req.Arrangements, srcMembers, false, m, 1, lo, hi, selfOp)
					if !slices.Equal(got, want) {
						t.Fatalf("第 %d 轮 Source=%d 设备 %d 占机区间与暴力对拍不符:\ngot =%+v\nwant=%+v", iter, si, m, got, want)
					}
					if tl := idx.resource(si, false, m); tl != nil && len(tl.satRuns) > 0 {
						cutHi := tl.satRuns[len(tl.satRuns)-1].lo
						if lo < cutHi {
							gotCut := tl.busySpans(lo, cutHi, selfOp)
							wantCut := bruteBusySpans(req.Arrangements, srcMembers, false, m, 1, lo, cutHi, selfOp)
							if !slices.Equal(gotCut, wantCut) {
								t.Fatalf("第 %d 轮 Source=%d 设备 %d 边界截断 hi=%d 对拍不符:\ngot =%+v\nwant=%+v", iter, si, m, cutHi, gotCut, wantCut)
							}
						}
						cutLo := tl.satRuns[0].hi
						if cutLo < hi {
							gotCut := tl.busySpans(cutLo, hi, selfOp)
							wantCut := bruteBusySpans(req.Arrangements, srcMembers, false, m, 1, cutLo, hi, selfOp)
							if !slices.Equal(gotCut, wantCut) {
								t.Fatalf("第 %d 轮 Source=%d 设备 %d 边界截断 lo=%d 对拍不符:\ngot =%+v\nwant=%+v", iter, si, m, cutLo, gotCut, wantCut)
							}
						}
					}
					verifiedBusy++
				}
			}
		}
	}
	if diagnosedPlanned == 0 || verifiedBusy == 0 ||
		stats.machineFocus == 0 || stats.operatorFocus == 0 || stats.downtimeFocus == 0 ||
		stats.gateFocus == 0 || stats.processFocus == 0 || stats.provenGapPositive == 0 ||
		stats.missingReleaseWithRes == 0 || stats.actualGateBlocked == 0 || stats.completedActualOverdue == 0 ||
		stats.hasCalendarUnknown == 0 || stats.noCalendarUnknown == 0 || stats.multiSegActual == 0 {
		t.Fatalf("属性测试未命中完整有效样本: diagnosedPlanned=%d verifiedBusy=%d stats=%+v",
			diagnosedPlanned, verifiedBusy, stats)
	}

	// 正反对照：同机台/同人员同时段在 Source 0 满载而在 Source 1 空闲，且在另一时段反向成立，验证严格隔离。
	t.Run("双Source正反满载空闲隔离对照", func(t *testing.T) {
		req := delayCalRequest(testDay0-1, testDay0+2, calendar.FullEffBp, activeMachines(1), activeOperators(2))
		req.Arrangements = []wire.ArrangementInputRow{
			// 0: 目标工序 [12:00, 14:00) M0, O0(K=2)
			{StartUs: hm(12, 0), EndUs: hm(14, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			// 1, 2: Source 0 在 [08:00, 10:00) 占 M0 且 2 人满载 O0
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(8, 0), EndUs: hm(10, 0), OpIdx: 2, HasMachine: false, HasOperator: true, OperatorIdx: 0},
			// 3, 4: Source 1 在 [10:00, 12:00) 占 M0 且 2 人满载 O0
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 3, HasMachine: true, MachineIdx: 0, HasOperator: true, OperatorIdx: 0},
			{StartUs: hm(10, 0), EndUs: hm(12, 0), OpIdx: 4, HasMachine: false, HasOperator: true, OperatorIdx: 0},
		}
		req.DlvBatches = []wire.DlvBatchInputRow{
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(0, 0), FinishUs: hm(14, 0)},
			{Kind: wire.DlvBatchSettled, DueKind: wire.DlvDueSpecified, Completion: wire.DlvCompletionComplete, Source: wire.DlvSourcePlanned, HasFinish: true, DeadlineUs: hm(0, 0), FinishUs: hm(14, 0)},
		}
		req.DelaySources = []wire.DelaySourceInputRow{
			{AnchorUs: hm(0, 0), MemberCount: 2},
			{AnchorUs: hm(0, 0), MemberCount: 2},
		}
		req.DelaySourceMembers = []wire.DelaySourceMemberInputRow{
			{ArrangementIdx: 1}, {ArrangementIdx: 2},
			{ArrangementIdx: 3}, {ArrangementIdx: 4},
		}
		req.DelayTargets = []wire.DelayTargetInputRow{
			{DlvBatchIdx: 0, SourceIdx: 0, NodeCount: 1},
			{DlvBatchIdx: 1, SourceIdx: 1, NodeCount: 1},
		}
		req.DelayNodes = []wire.DelayNodeInputRow{
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
			{ArrangementIdx: 0, Role: wire.DelayRolePlanned},
		}
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("Run 失败: %+v", rej)
		}
		verifyDelayInvariants(t, req, resp, nil)
		r0, r1 := resp.DelayResults[0], resp.DelayResults[1]
		// Source 0：[08, 10) 满载、[10, 12) 空闲 -> 不紧接 12:00 开工，回退 Finish 焦点
		f0 := resp.DelayFocuses[:r0.FocusCount]
		if len(f0) != 1 || f0[0].Kind != wire.DelayFocusFinish {
			t.Fatalf("Source 0 在 [10,12) 空闲不应受 Source 1 污染，得到 %+v", f0)
		}
		// Source 1：[08, 10) 空闲、[10, 12) 满载紧接 12:00 -> 必产出 Machine + Operator 两条独立 Tier-1 焦点且成员仅来自 3/4
		f1 := resp.DelayFocuses[r0.FocusCount : r0.FocusCount+r1.FocusCount]
		if len(f1) != 2 || f1[0].Kind != wire.DelayFocusMachine || f1[1].Kind != wire.DelayFocusOperator ||
			f1[0].StartUs != hm(10, 0) || f1[0].AtUs != hm(12, 0) || f1[1].StartUs != hm(10, 0) || f1[1].AtUs != hm(12, 0) {
			t.Fatalf("Source 1 在 [10,12) 满载焦点不符: %+v", f1)
		}

		// 惰性源构建：仅启用 Source 1 时 Source 0 不建时间轴，Source 1 与全建结果一致。
		cal, _, ok := calendar.Admit(calendarTables(&req))
		if !ok {
			t.Fatalf("cal admit 失败")
		}
		in, _, ok := admitDelayDiagnosis(&req)
		if !ok {
			t.Fatalf("delay admit 失败")
		}
		partial := buildDelayResIndex(&req, in, cal, []bool{false, true})
		full := buildDelayResIndex(&req, in, cal, []bool{true, true})
		if partial.machines[0] != nil || partial.operators[0] != nil {
			t.Fatalf("未启用的 Source 0 不应建资源时间轴: machines=%v operators=%v", partial.machines[0], partial.operators[0])
		}
		gotM := partial.resource(1, false, 0).busySpans(hm(0, 0), hm(24, 0), 0)
		wantM := full.resource(1, false, 0).busySpans(hm(0, 0), hm(24, 0), 0)
		if !slices.Equal(gotM, wantM) {
			t.Fatalf("惰性建 Source 1 机台饱和段与全建不一致: got=%+v want=%+v", gotM, wantM)
		}
		gotO := partial.resource(1, true, 0).busySpans(hm(0, 0), hm(24, 0), 0)
		wantO := full.resource(1, true, 0).busySpans(hm(0, 0), hm(24, 0), 0)
		if !slices.Equal(gotO, wantO) {
			t.Fatalf("惰性建 Source 1 人员饱和段与全建不一致: got=%+v want=%+v", gotO, wantO)
		}

		// 单帧部分源跳过与全部非计划超期跳过：Source 0 按期时仅建 Source 1 仍得相同焦点；全按期时结果为空。
		req.DlvBatches[0].DeadlineUs = hm(24, 0)
		respPartial, rej, ok := Run(req)
		if !ok {
			t.Fatalf("部分按期 Run 失败: %+v", rej)
		}
		verifyDelayInvariants(t, req, respPartial, nil)
		if len(respPartial.DelayResults) != 1 || respPartial.DelayResults[0].TargetIdx != 1 || !slices.Equal(respPartial.DelayFocuses, f1) {
			t.Fatalf("仅 Source 1 超期时诊断结果不符: results=%+v focuses=%+v", respPartial.DelayResults, respPartial.DelayFocuses)
		}
		req.DlvBatches[1].DeadlineUs = hm(24, 0)
		respNone, rej, ok := Run(req)
		if !ok {
			t.Fatalf("全按期 Run 失败: %+v", rej)
		}
		if len(respNone.DelayResults) != 0 || len(respNone.DelayFocuses) != 0 {
			t.Fatalf("全按期时不应产出超期诊断结果: %+v", respNone.DelayResults)
		}
	})
}

func FuzzDelayDiagnosis(f *testing.F) {
	f.Add(uint64(1), uint64(2))
	f.Add(uint64(42), uint64(99))
	f.Add(uint64(2026), uint64(858))
	f.Fuzz(func(t *testing.T, s1, s2 uint64) {
		rng := rand.New(rand.NewPCG(s1, s2))
		req := genRandomDelayRequest(rng)
		resp, rej, ok := Run(req)
		if !ok {
			t.Fatalf("合法随机输入被拒: %+v", rej)
		}
		verifyDelayInvariants(t, req, resp, nil)
	})
}
