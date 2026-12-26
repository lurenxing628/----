package preflight

import (
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// chainInput 是链路推进内核的一次输入：各行状态与问题位、固定完工（有固定完工的是固定行，不参与排）、固定放行与固定后道上界。
// 两种模式都提供等长的固定放行与固定后道切片。
type chainInput struct {
	states       []rowState
	fixedFinish  []instant
	fixedRelease []instant
	fixedSucc    []model.MaybeEndpoint
}

// deadlineFailure 是一行实际越过固定后道截止时的首犯记录（不含下游级联隔离，DiagnoseSkipped 不填）。
type deadlineFailure struct {
	failed  bool
	lowerUs int64
	succRow int
}

// chainResult 是链路推进的结论：可排自制行的配对查询、按发现先后的硬因（只在 DiagnoseSkipped 收集）、有无固定后道冲突与无班段
// 不可证；Evaluate 另有每行首犯截止失败（DiagnoseSkipped 不算，deadlines 为 nil）；开启产能概览时另记健康行、最长外协链、
// 外协与全部健康行的最晚完工日（关闭概览或 DiagnoseSkipped 时不累计，healthy 为 nil）。
type chainResult struct {
	healthy      []bool
	deadlines    []deadlineFailure
	combo        []model.Combo
	hard         []wire.PfHardReasonRow
	conflict     bool
	unprovable   bool
	maxExtUs     int64
	extMinEnd    day
	serialMinEnd day
}

// kernel 是 Evaluate 链路推进与 DiagnoseSkipped 共用的推进内核：第一遍沿超节点（全部工序行按处置行序参与收缩，model.Supernodes）
// 拓扑定静态可排，第二遍传播最早完工下界并按日历与固定后道上界推进；冲突与不可证只隔离在受影响的链上。帧与环境按值持有（切片头
// 与配对池、日历的惰性缓存同原件共用）。extChain 是各行经外部前道的最长外协链，仅在 withCapacity 时分配与累计。
type kernel struct {
	f            frame
	env          model.PreflightEnv
	in           chainInput
	diagnose     bool
	withCapacity bool
	maxDay       int32
	allowed      uint8
	planned      []bool
	conflict     []bool
	unprovable   []bool
	earliest     []instant
	extChain     []int64
	res          chainResult
}

const (
	windowBits   = wire.PfIssueWindowSkip | wire.PfIssuePredecessorExcluded
	resourceBits = wire.PfIssueMachineMissing | wire.PfIssueOperatorMissing | wire.PfIssueOperatorSkillMissing |
		wire.PfIssueMachineAuthorizationMissing
)

// runChain 推进一帧链路；diagnose 时（DiagnoseSkipped）按发现先后收集硬因；withCapacity 为真时才累计仅供产能概览消费的健康行、
// 外协链与最晚完工日。
func (f *frame) runChain(env *model.PreflightEnv, in chainInput, diagnose, withCapacity bool) chainResult {
	n := len(f.ops)
	rows := make([]model.SupernodeRow, n)
	for row, c := range f.chain {
		st := in.states[row].status
		g := f.group(row)
		g.Has = g.Has && c.External && !in.fixedFinish[row].set && st != wire.PfProtected && st != wire.PfBlocked
		rows[row] = model.SupernodeRow{Row: row, Rank: f.ops[row].RefRank, Merge: g}
	}
	k := kernel{
		f: *f, env: *env, in: in, diagnose: diagnose, withCapacity: withCapacity, maxDay: calendar.SearchEndDay(f.startUs),
		allowed: windowBits, planned: make([]bool, n), conflict: make([]bool, n), unprovable: make([]bool, n), earliest: make([]instant, n),
		res: chainResult{combo: make([]model.Combo, n)},
	}
	if !diagnose {
		k.res.deadlines = make([]deadlineFailure, n)
	}
	if withCapacity {
		k.extChain, k.res.healthy = make([]int64, n), make([]bool, n)
	}
	if f.autoAssign {
		k.allowed |= resourceBits
	}
	nodes := model.Supernodes(rows, f.preds)
	for _, nd := range nodes {
		k.plan(nd)
	}
	for _, nd := range nodes {
		if nd.Group {
			k.advanceGroup(nd)
		} else {
			k.advanceOp(nd.Members[0], nd.Outside)
		}
	}
	return k.res
}

// plan 是第一遍：外部前道都已定型（已排或有固定完工）的节点才判可排；组节点要全体成员可排（遇到首个不可排成员即止）。
func (k *kernel) plan(nd model.Supernode) {
	if slices.ContainsFunc(nd.Outside, func(p int) bool { return !k.planned[p] && !k.in.fixedFinish[p].set }) {
		return
	}
	if nd.Group {
		if slices.ContainsFunc(nd.Members, func(m int) bool { _, ok := k.eligible(m); return !ok }) {
			return
		}
		for _, m := range nd.Members {
			k.planned[m] = true
		}
		return
	}
	row := nd.Members[0]
	if combo, ok := k.eligible(row); ok {
		k.planned[row], k.res.combo[row] = true, combo
	}
}

// eligible 是一行自身可排：固定行、受保护与阻断不可排；跳过行只允许窗口跳过与前道排除（自动派工时再允许四个资源缺失位）；外协
// 直接可排；自制看有效预设资源未证与配对池，不可排时记硬因。
func (k *kernel) eligible(row int) (model.Combo, bool) {
	if k.in.fixedFinish[row].set {
		return model.Combo{}, false
	}
	st := k.in.states[row]
	switch st.status {
	case wire.PfProtected, wire.PfBlocked:
		return model.Combo{}, false
	case wire.PfSkipped:
		if st.bits&windowBits == 0 || st.bits&^k.allowed != 0 {
			return model.Combo{}, false
		}
	case wire.PfEligible, wire.PfAutoAssignRequired:
	}
	if k.f.chain[row].External {
		return model.Combo{}, true
	}
	combo := k.env.ChainCombo(row, st.bits)
	if k.env.Unproven(combo.Machine) || k.env.Unproven(combo.Operator) {
		k.hard(row, wire.PfHardIntervalUnknown)
		return model.Combo{}, false
	}
	switch k.env.Pool(combo).Diag {
	case model.PoolMatched:
		return combo, true
	case model.PoolOutsideExhausted:
		k.hard(row, wire.PfHardIntervalUnknown)
	case model.PoolMissingMachines:
		k.hard(row, wire.PfHardMissingMachinePool)
	case model.PoolNoOperatorCombination:
		k.hard(row, wire.PfHardNoOperatorCombination)
	}
	return model.Combo{}, false
}

func (k *kernel) hard(row int, reason wire.PfHardReason) {
	if k.diagnose {
		k.res.hard = append(k.res.hard, wire.PfHardReasonRow{RowIdx: uint32(row), Reason: reason})
	}
}

// isolated 报告外部前道已冲突（先看）或不可证，并把本节点成员归入同一类；结论里的有无标记已由那道前道置上。
func (k *kernel) isolated(members, outside []int) bool {
	for _, mark := range [2][]bool{k.conflict, k.unprovable} {
		if slices.ContainsFunc(outside, func(p int) bool { return mark[p] }) {
			for _, m := range members {
				mark[m] = true
			}
			return true
		}
	}
	return false
}

// fromPreds 把外部前道的最早完工并进下界 lowerUs。
func (k *kernel) fromPreds(lowerUs int64, outside []int) int64 {
	for _, p := range outside {
		if e := k.earliest[p]; e.set {
			lowerUs = max(lowerUs, e.us)
		}
	}
	return lowerUs
}

// predExt 是外部前道的最长外协链（只在产能概览里算）。
func (k *kernel) predExt(outside []int) int64 {
	var ext int64
	for _, p := range outside {
		ext = max(ext, k.extChain[p])
	}
	return ext
}

// advanceGroup 推进一个合并外协组：周期取首个成员，下界取各成员放行与外部前道完工的最晚，上界取各成员固定后道的最早。
func (k *kernel) advanceGroup(nd model.Supernode) {
	if !k.planned[nd.Members[0]] || k.isolated(nd.Members, nd.Outside) {
		return
	}
	lower := k.f.chain[nd.Members[0]].ReleaseUs
	var finishBy model.MaybeEndpoint
	for _, m := range nd.Members {
		lower = max(lower, k.f.chain[m].ReleaseUs)
		if r := k.in.fixedRelease[m]; r.set {
			lower = max(lower, r.us)
		}
		if s := k.in.fixedSucc[m]; s.OK && (!finishBy.OK || model.EarlierStart(s.E, finishBy.E)) {
			finishBy = s
		}
	}
	lower = k.fromPreds(lower, nd.Outside)
	finish := lower + k.f.chain[nd.Members[0]].ExtCycleUs
	if finishBy.OK && finish > finishBy.E.At {
		for _, m := range nd.Members {
			k.fail(m, lower, finishBy.E.Row)
		}
		return
	}
	k.settle(nd.Members, nd.Outside, finish)
}

// advanceOp 推进单道工序：有固定完工的直接定型；未排的不推进；外协按周期、自制按候选人员日历求最早完工。
func (k *kernel) advanceOp(row int, outside []int) {
	if fixed := k.in.fixedFinish[row]; fixed.set {
		k.earliest[row] = fixed
		if k.withCapacity {
			k.extChain[row] = k.predExt(outside)
		}
		return
	}
	if !k.planned[row] || k.isolated([]int{row}, outside) {
		return
	}
	c := k.f.chain[row]
	lower := c.ReleaseUs
	if r := k.in.fixedRelease[row]; r.set {
		lower = max(lower, r.us)
	}
	lower = k.fromPreds(lower, outside)
	finishBy := k.in.fixedSucc[row]
	if c.External {
		finish := lower + c.ExtCycleUs
		if finishBy.OK && finish > finishBy.E.At {
			k.fail(row, lower, finishBy.E.Row)
			return
		}
		k.settle([]int{row}, outside, finish)
		return
	}
	end, status := k.earliestInternal(row, lower, finishBy)
	switch status {
	case calendar.ForwardOK:
		k.settle([]int{row}, outside, end)
	case calendar.ForwardDeadlineExceeded:
		k.fail(row, lower, finishBy.E.Row)
	case calendar.ForwardCalendarExhausted:
		k.unprovable[row], k.res.unprovable = true, true
		k.hard(row, wire.PfHardCalendarNoWorkingTime)
	}
}

// earliestInternal 是自制行在候选人员里的最早完工：任一候选在视界与上界内推完即取最小完工；都推不完而有候选越过上界是固定后道
// 冲突；否则视界内无足够班段。
func (k *kernel) earliestInternal(row int, lowerUs int64, finishBy model.MaybeEndpoint) (int64, calendar.ForwardStatus) {
	c := k.f.chain[row]
	status := calendar.ForwardCalendarExhausted
	var best int64
	for _, operator := range k.env.Pool(k.res.combo[row]).Candidates {
		_, end, st := k.env.ForwardBounded(operator, c.Urgent, lowerUs, c.SlotWorkUs, k.maxDay, finishBy.OK, finishBy.E.At)
		switch st {
		case calendar.ForwardOK:
			if status != calendar.ForwardOK {
				best, status = end, calendar.ForwardOK
			}
			best = min(best, end)
		case calendar.ForwardDeadlineExceeded:
			if status == calendar.ForwardCalendarExhausted {
				status = calendar.ForwardDeadlineExceeded
			}
		case calendar.ForwardCalendarExhausted:
		}
	}
	return best, status
}

// fail 把一行归入固定后道冲突并记硬因（DiagnoseSkipped）或首犯截止失败（Evaluate）。
func (k *kernel) fail(row int, lowerUs int64, succRow int) {
	k.conflict[row], k.res.conflict = true, true
	if k.diagnose {
		k.hard(row, wire.PfHardFixedSuccessorDeadline)
		return
	}
	k.res.deadlines[row] = deadlineFailure{failed: true, lowerUs: lowerUs, succRow: succRow}
}

// settle 定型一个健康节点（单道工序或合并外协组，外协与否、周期与工时看首个成员）：成员最早完工 finishUs 供后道取下界。产能概览
// 另记成员健康与外协链长（外部前道的最长外协链，外协再加周期）；完工日按完工前一微秒计（自制零工时按完工时刻）并入全部健康行的
// 最晚完工日，外协还并入外协最晚完工日并更新最长外协链。
func (k *kernel) settle(members, outside []int, finishUs int64) {
	for _, m := range members {
		k.earliest[m] = instant{set: true, us: finishUs}
	}
	if !k.withCapacity {
		return
	}
	c := k.f.chain[members[0]]
	chainUs, endUs := k.predExt(outside), finishUs
	if c.External || c.SlotWorkUs > 0 {
		endUs--
	}
	d := calendar.DayOf(endUs)
	k.res.serialMinEnd = k.res.serialMinEnd.later(d)
	if c.External {
		chainUs += c.ExtCycleUs
		k.res.maxExtUs = max(k.res.maxExtUs, chainUs)
		k.res.extMinEnd = k.res.extMinEnd.later(d)
	}
	for _, m := range members {
		k.res.healthy[m], k.extChain[m] = true, chainUs
	}
}

// diagnose 是 DiagnoseSkipped：宿主给的状态与问题位，固定完工是种子完工（有种子的行是固定行），固定放行与上界取自固定窗。
func (f *frame) diagnose(env *model.PreflightEnv) []wire.PfHardReasonRow {
	n := len(f.ops)
	in := chainInput{
		states: make([]rowState, n), fixedFinish: make([]instant, n), fixedRelease: make([]instant, n),
		fixedSucc: make([]model.MaybeEndpoint, n),
	}
	for row, c := range f.chain {
		x := f.fixed[row]
		in.states[row] = rowState{status: c.Status, bits: c.IssueBits}
		in.fixedFinish[row] = instant{set: x.Seeded, us: x.SeedEndUs}
		in.fixedRelease[row] = instant{set: x.HasRelease, us: x.ReleaseUs}
		in.fixedSucc[row] = model.MaybeEndpoint{OK: x.HasFinishBy, E: model.Endpoint{At: x.FinishByUs}}
	}
	return f.runChain(env, in, true, false).hard
}
