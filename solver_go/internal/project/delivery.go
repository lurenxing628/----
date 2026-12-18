package project

// 交期判定（BitDeliveryVerdict）：每个批次先定出整批交付事实 dlvFact——Coverage 行由逐道工序按整批规则判出，Settled 行
// 由宿主直接给出（已保存的交付行、无基线批次、超期报表底稿）——再按排他截止判准时或超期。汇总、前后对比与超期报表
// 只读这些事实与结论；晚到只有 lateness 一条规则：完工时刻不早于截止即超期，拖期是两者之差，恰在截止时刻完工拖期为 0。

import "aps/solver_go/internal/wire"

// dlvFact 是一个批次的整批交付事实；hasFinish/finish 是已安排任务的最晚完工，整批未齐时也照给（部分完工）。
type dlvFact struct {
	due       wire.DlvDueKind
	deadline  int64
	state     wire.DlvCompletion
	source    wire.DlvSource
	hasFinish bool
	finish    int64
}

// whole 是整批完工时刻成立：整批已齐且有完工时刻。
func (f dlvFact) whole() bool { return f.state == wire.DlvCompletionComplete && f.hasFinish }

// dlvVerdict 是一个批次的判定；risk 为准时或超期时 delay 与 slack 才有意义，其余为 0。
type dlvVerdict struct {
	risk  wire.DlvRisk
	delay int64
	slack int64
}

// known 是批次有明确交期且整批完工时刻成立，即判出了准时或超期。
func (v dlvVerdict) known() bool {
	return v.risk == wire.DlvRiskOnTime || v.risk == wire.DlvRiskOverdue
}

// dlvTally 是 Coverage 行的工序计数与未齐原因位：结案工序不计入；有任务的计入已安排；其余未安排的按待料与否分开。
type dlvTally struct {
	reasons   uint8
	scheduled uint32
	deferred  uint32
	ordinary  uint32
}

// admitDelivery 核对交期表：枚举不越界、非明确交期不带截止、两种行各自不带对方的字段、明细表与分组计数首尾相接、
// 各下标在批次表内。通过后计算按前缀和切片、按下标直接索引。
func admitDelivery(req *wire.ProjectRequest) (wire.AdmissionRejection, bool) {
	var ops uint64
	for i, b := range req.DlvBatches {
		if !admittedDeliveryBatch(b) {
			return wire.AdmissionRejection{Code: wire.RejectInvalidDeliveryBatch, SubjectIdx: uint32(i)}, false
		}
		ops += uint64(b.OpCount)
	}
	var members uint64
	for _, g := range req.DlvSummaryGroups {
		members += uint64(g.MemberCount)
	}
	if ops != uint64(len(req.DlvOperations)) || members != uint64(len(req.DlvSummaryMembers)) {
		return wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	for i, op := range req.DlvOperations {
		if !op.HasTask && op.FinishUs != 0 {
			return wire.AdmissionRejection{Code: wire.RejectInvalidDeliveryOperation, SubjectIdx: uint32(i)}, false
		}
	}
	batches := uint32(len(req.DlvBatches))
	for i, m := range req.DlvSummaryMembers {
		if m.BatchIdx >= batches {
			return wire.AdmissionRejection{Code: wire.RejectInvalidDeliveryMember, SubjectIdx: uint32(i)}, false
		}
	}
	for i, p := range req.DlvPairs {
		if p.BeforeIdx >= batches || p.AfterIdx >= batches {
			return wire.AdmissionRejection{Code: wire.RejectInvalidDeliveryPair, SubjectIdx: uint32(i)}, false
		}
	}
	for i, m := range req.DlvOverdueMembers {
		if m.BatchIdx >= batches {
			return wire.AdmissionRejection{Code: wire.RejectInvalidOverdueMember, SubjectIdx: uint32(i)}, false
		}
	}
	return wire.AdmissionRejection{}, true
}

// admittedDeliveryBatch 是一行批次的规范编码：Coverage 行的整批事实字段为零值，Settled 行没有工序明细与覆盖标记，
// 没有完工时刻时完工字段为 0。
func admittedDeliveryBatch(b wire.DlvBatchInputRow) bool {
	if b.DueKind > wire.DlvDueInvalid || (b.DueKind != wire.DlvDueSpecified && b.DeadlineUs != 0) {
		return false
	}
	switch b.Kind {
	case wire.DlvBatchCoverage:
		return b.Completion == 0 && b.Source == 0 && !b.HasFinish && b.FinishUs == 0
	case wire.DlvBatchSettled:
		return b.Completion <= wire.DlvCompletionUnknown && b.Source <= wire.DlvSourceClosedOutActual &&
			b.OpCount == 0 && !b.Uncertain && !b.SavedIncomplete && (b.HasFinish || b.FinishUs == 0)
	}
	return false
}

// projectDelivery 逐批定出事实与判定，再按组汇总、按对比较、列出超期报表；判定行与批次表一一对应。
func projectDelivery(req *wire.ProjectRequest, resp *wire.ProjectResponse) {
	facts := make([]dlvFact, len(req.DlvBatches))
	verdicts := make([]dlvVerdict, len(req.DlvBatches))
	resp.DlvVerdicts = make([]wire.DlvVerdictRow, len(req.DlvBatches))
	ops := req.DlvOperations
	for i, b := range req.DlvBatches {
		var tally dlvTally
		if b.Kind == wire.DlvBatchCoverage {
			facts[i], tally = coverBatch(b, ops[:b.OpCount])
			ops = ops[b.OpCount:]
		} else {
			facts[i] = dlvFact{due: b.DueKind, deadline: b.DeadlineUs, state: b.Completion, source: b.Source,
				hasFinish: b.HasFinish, finish: b.FinishUs}
		}
		f, v := facts[i], judgeBatch(facts[i])
		verdicts[i] = v
		resp.DlvVerdicts[i] = wire.DlvVerdictRow{
			Completion: f.state, Source: f.source, Risk: v.risk, Reasons: tally.reasons,
			HasFinish: f.hasFinish, FinishUs: f.finish, DelayUs: v.delay, SlackUs: v.slack,
			ScheduledCount: tally.scheduled, UnscheduledCount: tally.deferred + tally.ordinary,
			DeferredCount: tally.deferred, OrdinaryUnscheduledCount: tally.ordinary,
		}
	}
	members := req.DlvSummaryMembers
	resp.DlvSummaries = make([]wire.DlvSummaryRow, len(req.DlvSummaryGroups))
	for g, group := range req.DlvSummaryGroups {
		resp.DlvSummaries[g] = summarizeDelivery(members[:group.MemberCount], facts, verdicts)
		members = members[group.MemberCount:]
	}
	resp.DlvPairDeltas = make([]wire.DlvPairDeltaRow, len(req.DlvPairs))
	for i, p := range req.DlvPairs {
		resp.DlvPairDeltas[i] = compareDelivery(facts[p.BeforeIdx], facts[p.AfterIdx], verdicts[p.BeforeIdx], verdicts[p.AfterIdx])
	}
	resp.DlvOverdueItems = overdueItems(req.DlvOverdueMembers, facts, verdicts, req.DlvAsOfUs)
}

// coverBatch 按整批规则判一行 Coverage：
//   - 已齐：没有阻止声明完成的原因（Uncertain）、没有未安排工序、保存的方案不是不完整的；
//   - 只缺待料（未安排的全是待料工序）且没有 Uncertain：待料，保存的方案不完整也不另记原因；
//   - 有普通未安排工序或保存的方案不完整：未齐；其余（只有 Uncertain）：未知。
//
// 完工时刻取全部已安排任务（含结案工序上的任务）的最晚完工；有 Uncertain 时不给完工时刻，来源按计划。否则全部工序
// 结案即按结案实绩交付（没有工序时同样成立），全部工序结案或有实绩即按完工实绩交付。
func coverBatch(b wire.DlvBatchInputRow, ops []wire.DlvOperationInputRow) (dlvFact, dlvTally) {
	var tally dlvTally
	allClosed, allSettled := true, true
	hasFinish, finish := false, int64(0)
	for _, op := range ops {
		if op.HasTask {
			if hasFinish {
				finish = max(finish, op.FinishUs)
			} else {
				finish = op.FinishUs
			}
			hasFinish = true
		}
		switch {
		case op.ClosedOut:
		case op.HasTask:
			tally.scheduled++
		case op.Deferred:
			tally.deferred++
		default:
			tally.ordinary++
		}
		allClosed = allClosed && op.ClosedOut
		allSettled = allSettled && (op.ClosedOut || op.Actual)
	}
	deferredOnly := tally.deferred > 0 && tally.ordinary == 0
	if tally.ordinary > 0 {
		tally.reasons |= wire.DlvReasonOperationsUnscheduled
	}
	if tally.deferred > 0 {
		tally.reasons |= wire.DlvReasonMaterialDeferred
	}
	if b.SavedIncomplete && !deferredOnly {
		tally.reasons |= wire.DlvReasonSavedPlanIncomplete
	}
	f := dlvFact{due: b.DueKind, deadline: b.DeadlineUs, source: wire.DlvSourcePlanned}
	switch {
	case !b.Uncertain && tally.reasons == 0:
		f.state = wire.DlvCompletionComplete
	case deferredOnly && !b.Uncertain:
		f.state = wire.DlvCompletionDeferred
	case tally.ordinary > 0 || b.SavedIncomplete:
		f.state = wire.DlvCompletionIncomplete
	default:
		f.state = wire.DlvCompletionUnknown
	}
	if b.Uncertain {
		return f, tally
	}
	f.hasFinish, f.finish = hasFinish, finish
	switch {
	case allClosed:
		f.source = wire.DlvSourceClosedOutActual
	case allSettled:
		f.source = wire.DlvSourceCompletedActual
	}
	return f, tally
}

// lateness 是唯一的晚到规则：时刻 at 不早于排他截止 deadline 即晚到，晚到量是两者之差。
func lateness(at, deadline int64) (bool, int64) {
	if at < deadline {
		return false, 0
	}
	return true, at - deadline
}

// judgeBatch：未指定交期不适用；交期写法异常或整批完工时刻不成立为未知；其余按完工时刻判准时或超期，
// 余量是截止减完工（超期时为负或 0）。
func judgeBatch(f dlvFact) dlvVerdict {
	if f.due == wire.DlvDueUnspecified {
		return dlvVerdict{risk: wire.DlvRiskNotApplicable}
	}
	if f.due != wire.DlvDueSpecified || !f.whole() {
		return dlvVerdict{risk: wire.DlvRiskUnknown}
	}
	v := dlvVerdict{risk: wire.DlvRiskOnTime, slack: f.deadline - f.finish}
	if late, delay := lateness(f.finish, f.deadline); late {
		v.risk, v.delay = wire.DlvRiskOverdue, delay
	}
	return v
}

// summarizeDelivery 汇总一组批次：明确交期的进评估，交期写法异常的也进评估但永远未知，未指定交期的不进评估；
// 评估全部判出为完整，部分判出为部分，一个都没判出为不可用，没有可评估的为不适用。按结案实绩交付的批次不计入已齐。
func summarizeDelivery(members []wire.DlvBatchRefRow, facts []dlvFact, verdicts []dlvVerdict) wire.DlvSummaryRow {
	var s wire.DlvSummaryRow
	for _, m := range members {
		f, v := facts[m.BatchIdx], verdicts[m.BatchIdx]
		switch f.due {
		case wire.DlvDueSpecified:
			s.EligibleCount++
		case wire.DlvDueUnspecified:
			s.ExcludedCount++
		case wire.DlvDueInvalid:
			s.InvalidCount++
		}
		if v.known() {
			s.KnownCount++
			s.TardinessUs += v.delay
			if v.risk == wire.DlvRiskOverdue {
				s.KnownOverdueCount++
			}
		}
		switch {
		case f.source == wire.DlvSourceClosedOutActual:
			s.ClosedOutCount++
		case f.state == wire.DlvCompletionComplete:
			s.CompleteCount++
		}
		if f.source == wire.DlvSourceCompletedActual {
			s.CompletedActualCount++
		}
		if f.state == wire.DlvCompletionDeferred {
			s.DeferredCount++
		}
	}
	s.EvaluationCount = s.EligibleCount + s.InvalidCount
	s.UnknownCount = s.EvaluationCount - s.KnownCount
	s.KnownOnTimeCount = s.KnownCount - s.KnownOverdueCount
	s.IncompleteCount = uint32(len(members)) - s.CompleteCount - s.ClosedOutCount
	switch {
	case s.EvaluationCount == 0:
		s.State = wire.DlvSummaryNotApplicable
	case s.UnknownCount == 0:
		s.State = wire.DlvSummaryComplete
	case s.KnownCount > 0:
		s.State = wire.DlvSummaryPartial
	default:
		s.State = wire.DlvSummaryUnavailable
	}
	return s
}

// compareDelivery 比较一个批次的前后两侧。两侧交付来源不同，或同为实绩来源却整批完工时刻或拖期变了，视为不可比。
// 可比时完工与拖期变化只在两侧都有时给出；变化种类依次是提前/推后、新增/解除超期、整批由未齐变齐/由齐变未齐，
// 都没有时完工变化缺失或任一侧交期写法异常记为未知，否则记为不变。
func compareDelivery(b, a dlvFact, bv, av dlvVerdict) wire.DlvPairDeltaRow {
	sameFinish := b.whole() == a.whole() && (!b.whole() || b.finish == a.finish)
	sameDelay := bv.known() == av.known() && bv.delay == av.delay
	if b.source != a.source || (b.source != wire.DlvSourcePlanned && !(sameFinish && sameDelay)) {
		return wire.DlvPairDeltaRow{ChangeKinds: wire.DlvChangeUnknown}
	}
	d := wire.DlvPairDeltaRow{Comparable: true}
	if b.whole() && a.whole() {
		d.HasFinishDelta, d.FinishDeltaUs = true, a.finish-b.finish
		switch {
		case d.FinishDeltaUs < 0:
			d.ChangeKinds |= wire.DlvChangeEarlier
		case d.FinishDeltaUs > 0:
			d.ChangeKinds |= wire.DlvChangeLater
		}
	}
	if bv.known() && av.known() {
		d.HasDelayDelta, d.DelayDeltaUs = true, av.delay-bv.delay
		beforeLate, afterLate := bv.risk == wire.DlvRiskOverdue, av.risk == wire.DlvRiskOverdue
		switch {
		case afterLate && !beforeLate:
			d.ChangeKinds |= wire.DlvChangeNewOverdue
		case beforeLate && !afterLate:
			d.ChangeKinds |= wire.DlvChangeRelievedOverdue
		}
	}
	if b.state != wire.DlvCompletionUnknown && a.state != wire.DlvCompletionUnknown {
		beforeDone, afterDone := b.state == wire.DlvCompletionComplete, a.state == wire.DlvCompletionComplete
		switch {
		case afterDone && !beforeDone:
			d.ChangeKinds |= wire.DlvChangeCompletionImproved
		case beforeDone && !afterDone:
			d.ChangeKinds |= wire.DlvChangeCompletionWorsened
		}
	}
	if d.ChangeKinds == 0 {
		if !d.HasFinishDelta || b.due == wire.DlvDueInvalid || a.due == wire.DlvDueInvalid {
			d.ChangeKinds = wire.DlvChangeUnknown
		} else {
			d.ChangeKinds = wire.DlvChangeUnchanged
		}
	}
	return d
}

// overdueItems 是超期报表：依次是整批完工超期的批次（按实绩交付的记实际超期，按计划的记预计超期，拖期止于完工）、
// 交期写法异常的批次、整批完工不成立而查询时刻已过截止的批次（拖期算到查询时刻），各类内保持成员次序。
func overdueItems(members []wire.DlvBatchRefRow, facts []dlvFact, verdicts []dlvVerdict, asOfUs int64) []wire.DlvOverdueItemRow {
	var finished, invalid, unscheduled []wire.DlvOverdueItemRow
	for _, m := range members {
		f, v := facts[m.BatchIdx], verdicts[m.BatchIdx]
		switch {
		case f.due == wire.DlvDueInvalid:
			invalid = append(invalid, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: wire.DlvOverdueInvalidDue})
		case f.whole():
			if v.risk == wire.DlvRiskOverdue {
				bucket := wire.DlvOverdueActual
				if f.source == wire.DlvSourcePlanned {
					bucket = wire.DlvOverduePlanned
				}
				finished = append(finished, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: bucket, DelayUs: v.delay})
			}
		case f.due == wire.DlvDueSpecified:
			if late, delay := lateness(asOfUs, f.deadline); late {
				unscheduled = append(unscheduled, wire.DlvOverdueItemRow{BatchIdx: m.BatchIdx, Bucket: wire.DlvOverdueUnscheduled, DelayUs: delay})
			}
		}
	}
	return append(append(finished, invalid...), unscheduled...)
}
