package decode

import (
	"cmp"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

// dispatchKey 是 SGS 候选的完整派工键（越小越优）：(可行惩罚, [图优先秩], 零硬余量抢救, 规则主键, 换型, 优先级名次, 剩余时间, 批次名次, Seq,
// OpIdx)。规则主键：slack 是整数；cr 是精确分数 crNum/crDen（分母为正）；atc 是 (无交期在后, −V)，V 越大越优。
type dispatchKey struct {
	penalty    bool
	graphRank  uint32
	hardZero   bool
	slackKey   int64
	crNum      int64
	crDen      int64
	atcNoDue   bool
	atcV       num.S128
	changeover int32
	priority   wire.SolvePriority
	timeLeftUs int64
	batchRank  uint32
	seq        int64
	op         uint32
}

func (d *decoder) compareKeys(a, b *dispatchKey) int {
	if c := cmp.Or(compareBool(a.penalty, b.penalty), cmp.Compare(a.graphRank, b.graphRank), compareBool(!a.hardZero, !b.hardZero)); c != 0 {
		return c
	}
	var primary int
	switch d.dec.Rule {
	case wire.SolveRuleSlack:
		primary = cmp.Compare(a.slackKey, b.slackKey)
	case wire.SolveRuleCr:
		primary = num.MulSigned(a.crNum, num.U128{Lo: uint64(b.crDen)}).Cmp(num.MulSigned(b.crNum, num.U128{Lo: uint64(a.crDen)}))
	case wire.SolveRuleAtc:
		primary = cmp.Or(compareBool(a.atcNoDue, b.atcNoDue), b.atcV.Cmp(a.atcV))
	}
	return cmp.Or(primary, cmp.Compare(a.changeover, b.changeover), cmp.Compare(a.priority, b.priority),
		cmp.Compare(a.timeLeftUs, b.timeLeftUs), cmp.Compare(a.batchRank, b.batchRank), cmp.Compare(a.seq, b.seq),
		cmp.Compare(a.op, b.op))
}

// candidate 是一个打过分的 SGS 候选：外协行带它的窗口，自制行带安排估算。
type candidate struct {
	op       uint32
	key      dispatchKey
	internal estimate
	extStart int64
	extEnd   int64
}

// keyInput 是派键的现场量：余量与剩余时间按主体 subject 的日历从 [startUs, endUs) 两端量取；规则要工时尺度时，measured 取
// [startUs, endUs) 在 subject 日历上的许可工作时长，否则取 fixedUs（见 procScale）。
type keyInput struct {
	subject        model.ResourceID
	startUs, endUs int64
	fixedUs        int64
	measured       bool
	penalty        bool
	changeover     int32
}

// scoreCandidate 给 SGS 候选打分：
//   - 外协：窗口见 externalWindow，工时尺度取窗口长度，越界（boundViolation）记惩罚，按全局日历量取；
//   - 自制自动派工失败：开工与完工都取进度下界，工时尺度取必需工时，记惩罚、换型 0，按全局日历量取；
//   - 自制有配对：取估算槽位，工时尺度取已证槽位的许可工作时长（零长槽位与未证的阻塞槽位尺度为 0），没放下或越出窗口记惩罚，按
//     所选人员的日历量取。
func (d *decoder) scoreCandidate(op uint32) candidate {
	row := d.c.Request().SolveOps[op]
	m := d.borrowMemo(op)
	if row.External && m.hasKey {
		return candidate{op: op, key: m.lastKey, extStart: m.lastKeyIn.startUs, extEnd: m.lastKeyIn.endUs}
	}
	prevEndUs := d.prevEnd(op)
	c := candidate{op: op}
	in := keyInput{subject: model.NoResource}
	switch {
	case row.External:
		c.extStart, c.extEnd = d.externalWindow(op, prevEndUs)
		in.startUs, in.endUs, in.fixedUs = c.extStart, c.extEnd, c.extEnd-c.extStart
		_, in.penalty = d.boundViolation(op, in.startUs, in.endUs)
	default:
		c.internal = d.estimateInternal(op, prevEndUs, m)
		if !c.internal.found {
			in.startUs, in.endUs, in.fixedUs, in.penalty = prevEndUs, prevEndUs, row.WorkUs, true
			break
		}
		s := c.internal.slot
		in.subject, in.startUs, in.endUs, in.changeover = c.internal.pair.operator, s.StartUs, s.EndUs, c.internal.changeover
		in.measured = s.EndProven
		in.penalty = d.blockKindOf(op, s) != blockNone
	}
	if m.hasKey && m.lastKeyIn == in {
		c.key = m.lastKey
		return c
	}
	c.key = d.dispatchKey(op, in)
	m.hasKey, m.lastKeyIn, m.lastKey = true, in, c.key
	return c
}

// singleInternalPair 报告工序 op 是否仅有一对可选自制资源（钉选或单机单人候选）。
func (d *decoder) singleInternalPair(op uint32) bool {
	if d.c.Request().SolveOps[op].External {
		return false
	}
	if d.pinOf[op] >= 0 {
		return true
	}
	cands := d.c.Candidates(int(op))
	return len(cands) == 1 && len(cands[0].Operators) == 1
}

// dispatchKey 组装派工键：剩余时间（全部规则的破平项）与余量（slack 与有限交期的 atc 才用）按 dueSpan 量取，工时尺度（cr 与有限交期
// 的 atc 才用）按 procScale 量取。
func (d *decoder) dispatchKey(op uint32, in keyInput) dispatchKey {
	row := d.c.Request().SolveOps[op]
	batch := d.c.Request().SolveBatches[row.BatchIdx]
	urgent := d.c.RushBatch(row.BatchIdx)
	dueUs, dueKnown := d.c.SoftDueFinish(int(op))
	hardZero := false
	if lf, ok := d.c.LatestFinish(int(op)); ok {
		hardZero = !in.penalty && (in.endUs == lf ||
			in.endUs < lf && d.singleInternalPair(op) && d.dueSpan(in.subject, urgent, in.endUs, lf) == 0)
		dueUs, dueKnown = min(dueUs, lf), true
	}
	k := dispatchKey{
		penalty: in.penalty, hardZero: hardZero, changeover: in.changeover, priority: batch.Priority,
		timeLeftUs: d.dueSpan(in.subject, urgent, in.startUs, dueUs), batchRank: d.batchRank[row.BatchIdx], seq: row.Seq, op: op,
	}
	if d.ranked {
		k.graphRank = d.dec.GraphRanks[op]
	}
	w := PriorityWeight(batch.Priority)
	switch d.dec.Rule {
	case wire.SolveRuleSlack:
		// 余量非负时除以 w 的整数缩放 6/w，为负时乘 6w。
		slackUs := d.dueSpan(in.subject, urgent, in.endUs, dueUs)
		k.slackKey = max(slackUs, 0)*(6/w) + min(slackUs, 0)*(6*w)
	case wire.SolveRuleCr:
		// 剩余时间非负时是 left/(p·w)，为负时是 left·w/p = left·w²/(p·w)：统一到分母 p·w。
		left := k.timeLeftUs
		k.crNum, k.crDen = max(left, 0)+min(left, 0)*w*w, d.procScale(in, urgent)*w
	case wire.SolveRuleAtc:
		k.atcNoDue = !dueKnown
		if !k.atcNoDue {
			slackUs := d.dueSpan(in.subject, urgent, in.endUs, dueUs)
			kNum, kDen := uint64(d.dec.AtcKNum), uint64(d.dec.AtcKDen)
			logScore := num.MulSigned(num.Log2Q32(uint64(w), uint64(d.procScale(in, urgent))), num.Mul64(kNum, uint64(d.c.AvgProcUs())))
			decay := num.Mul64(uint64(max(slackUs, 0)), num.Log2EQ32).MulU64(kDen)
			k.atcV = logScore.Sub(decay.Signed())
		}
	}
	return k
}

// procScale 是派工规则的工时尺度：measured 时是 [startUs, endUs) 在主体日历上的许可工作时长，否则是 fixedUs；为 0 时按本卡平均
// 工时（工时恒非负）。
func (d *decoder) procScale(in keyInput, urgent bool) int64 {
	procUs := in.fixedUs
	if in.measured {
		procUs = d.c.WorkingUsBetween(in.subject, urgent, in.startUs, in.endUs)
	}
	if procUs == 0 {
		return d.c.AvgProcUs()
	}
	return procUs
}

// dueSpan 是从 fromUs 到截止时刻 dueUs 的有符号微秒：[CalFirstUs, WindowEndExclUs] 内按主体日历的许可工作时长量取，
// 低于 CalFirstUs 与高于 WindowEndExclUs 的部分按线性微秒拼接。
func (d *decoder) dueSpan(subject model.ResourceID, urgent bool, fromUs, dueUs int64) int64 {
	lo, h := d.calFirstUs, d.c.Request().WindowEndExclUs
	below := min(dueUs, lo) - lo
	above := max(dueUs, h) - max(fromUs, h)
	return below + above + d.c.WorkingUsBetween(subject, urgent, min(fromUs, h), min(max(dueUs, lo), h))
}

// externalWindow 是外协工序的窗口：含固定安排的合并外协组沿用注入的固定组块；可移动合并外协组与单道外协均按
// max(进度下界, 本卡放行下界) 推组周期或自身周期（可移动组的 ReleaseUs 与派工前驱已在 CardEnv 上按整组统一，不依赖先到成员定窗）。
func (d *decoder) externalWindow(op uint32, prevEndUs int64) (startUs, endUs int64) {
	req := d.c.Request()
	row := req.SolveOps[op]
	if row.HasExtGroup {
		if g := d.groups[row.ExtGroupIdx]; g.set {
			return g.startUs, g.endUs
		}
		startUs = max(prevEndUs, d.c.ReleaseUs(int(op)))
		return startUs, startUs + req.SolveExtGroups[row.ExtGroupIdx].TotalUs
	}
	startUs = max(prevEndUs, d.c.ReleaseUs(int(op)))
	return startUs, startUs + row.WorkUs
}

// failureOf 是自制估算的失败（found 时按槽位结局；!found 是自动派工失败）；failed 为假表示可以派工。
func (d *decoder) failureOf(op uint32, e estimate) (code wire.SolveFailCode, hasEstEnd bool, estEndUs int64, failed bool) {
	if !e.found {
		return e.failCode, e.hasEstEnd, e.estEndUs, true
	}
	s := e.slot
	switch s.Outcome {
	case slot.Placed:
		if code, violated := d.boundViolation(op, s.StartUs, s.EndUs); violated {
			return code, true, s.EndUs, true
		}
		return 0, false, 0, false
	case slot.DeadlineExceeded:
		return wire.SolveFailFixedSuccessorDeadline, s.EndProven, provenEnd(s), true
	case slot.CalendarExhausted:
		return wire.SolveFailCalendarNoWorkingTime, false, 0, true
	}
	return 0, false, 0, false
}
