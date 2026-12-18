package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// Weighted 批次策略的权重量化：宿主把两项权重严格保序量化成 (T, 160)（T ≤ 401），交期权重为 0 时优先级权重 ∈ {0, 1}。
const (
	weightedDueWeight         = 160
	weightedMaxPriorityWeight = 401
)

// AdmitFrame 是 CMD_SOLVE 的唯一准入：先核标量（RejectInvalidMode），再核计数铺满（RejectMalformedBody），再准入日历
// （calendar.AdmitSolve：视界上限 40180 日）、授权表（RejectInvalidSolveAuthorization）与目录，再核排产窗口落在日历可查询范围内
// （RejectInvalidWindow），再逐表核对行（RejectInvalidSolve* 与出错行下标），再核静态资源（RejectSolveResourceUnavailable 与工序
// 下标），最后建其余只读索引与硬底固定端点。
//
// 派工评分要量取的工作时长两端都在日历可查询范围内：窗口两端、有限交期的排他时刻（早于窗口止点时）与有待排成员的合并外协组的种子
// 块起点都核过，其余量取点不早于窗口起点、不晚于窗口止点（超出止点的部分按自然时长计）。
//
// 硬底种子与底盘候选的安排形态由准入定型（arrangementOK）：自制安排恒有目录内的设备与人员、起止不倒置，外协安排没有资源、为正长；
// 同一合并外协组的硬底种子与底盘候选起止全部相同（groupSpan）。下游按这两条直接取资源与组周期。
func AdmitFrame(req *wire.SolveRequest) (Frame, wire.AdmissionRejection, bool) {
	if !solveWeightsFit(req) {
		return Frame{}, wire.AdmissionRejection{Code: wire.RejectInvalidMode}, false
	}
	if !solveCountsFit(req) {
		return Frame{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	cal, rejection, ok := calendar.AdmitSolve(calendar.Tables{
		FirstDay:         req.CalFirstDay,
		LastDay:          req.CalLastDay,
		DefaultPeriodSet: req.CalDefaultPeriodSet,
		MachineCount:     req.MachineCount,
		OperatorCount:    req.OperatorCount,
		PeriodSets:       req.CalPeriodSets,
		Periods:          req.CalPeriods,
		GlobalDays:       req.CalGlobalDays,
		PersonalDays:     req.CalPersonalDays,
		ShiftProfiles:    req.CalShiftProfiles,
		ShiftDays:        req.CalShiftDays,
		Machines:         req.CalMachines,
		Operators:        req.CalOperators,
		Downtimes:        req.Downtimes,
	})
	if !ok {
		return Frame{}, rejection, false
	}
	auths, authRow, rejection, ok := admitSolveAuthorizations(req)
	if !ok {
		return Frame{}, rejection, false
	}
	cat, rejection, ok := admitCatalog(cal, req.MachineCount, req.OperatorCount,
		req.QualMachineTypes, auths, req.QualOperators, req.QualSkills)
	if !ok {
		return Frame{}, rejection, false
	}
	if req.WindowStartUs >= req.WindowEndExclUs || !cal.Covers(req.WindowStartUs, req.WindowEndExclUs) {
		return Frame{}, wire.AdmissionRejection{Code: wire.RejectInvalidWindow}, false
	}
	// 可查询范围的起点即日历首个可查询零点；Covers 已保证窗口在其后。
	queryStartUs := int64(req.CalFirstDay+1) * DayUs
	topo, rejection, ok := admitSolveRows(req, queryStartUs)
	if !ok {
		return Frame{}, rejection, false
	}
	unproven, rejection, ok := admitSolveUnproven(req)
	if !ok {
		return Frame{}, rejection, false
	}
	f := Frame{catalog: cat, req: *req, authRow: authRow, unproven: unproven, topo: topo}
	if rejection, ok := f.buildCandidates(); !ok {
		return Frame{}, rejection, false
	}
	if f.req.AutoAssign {
		f.buildHardResourcePool()
	}
	f.buildGraph()
	f.buildSeeds()
	f.buildOutsideOwners()
	f.buildChangeoverBg()
	f.strategyCards = slices.ContainsFunc(req.SolveBatches, func(b wire.SolveBatchRow) bool { return b.InChassis })
	f.pieceGraph = slices.ContainsFunc(req.SolveOps, func(op wire.SolveOpRow) bool {
		return op.Role != wire.SolveOpInactive && op.HasPiece
	})
	f.hard = f.boundWindows(nil)
	return f, wire.AdmissionRejection{}, true
}

// solveWeightsFit 核加权策略权重的量化契约：每帧都下发 (T ≤ 401, 160) 或 ({0, 1}, 0)，与配置的批次策略无关（搜索会探索加权策略）。
func solveWeightsFit(req *wire.SolveRequest) bool {
	return req.DueWeight == weightedDueWeight && req.PriorityWeight <= weightedMaxPriorityWeight ||
		req.DueWeight == 0 && req.PriorityWeight <= 1
}

// solveCountsFit：前道与种子分段按各行计数首尾相接铺满；人员资质行恰好每人一行（CMD_SOLVE 总读日历，协议 RcOperatorInputRow）。
func solveCountsFit(req *wire.SolveRequest) bool {
	preds, segs := 0, 0
	for _, op := range req.SolveOps {
		preds += int(op.PredCount)
	}
	for _, s := range req.SolveSeeds {
		segs += int(s.SegCount)
	}
	return preds == len(req.SolvePreds) && segs == len(req.SolveSeedSegs) && len(req.QualOperators) == int(req.OperatorCount)
}

// pendingInternal 是本次待排的自制工序（静态候选、预设与资源准入只对它们）。
func pendingInternal(op *wire.SolveOpRow) bool { return op.Role == wire.SolveOpPending && !op.External }

// admitSolveAuthorizations 核授权表 (MachineIdx, OperatorIdx) 严格升序且机人在目录内（RejectInvalidSolveAuthorization 与行号），
// 交出目录要的（人员，设备）升序授权对表与它每行对应的 SolveAuthorizations 行（按人员稳定分桶，桶内设备仍升序）。
func admitSolveAuthorizations(req *wire.SolveRequest) ([]wire.RcAuthorizationInputRow, []uint32, wire.AdmissionRejection, bool) {
	rows := req.SolveAuthorizations
	m, p := req.MachineCount, req.OperatorCount
	lo := make([]uint32, p+1)
	for i, a := range rows {
		if a.MachineIdx >= m || a.OperatorIdx >= p || i > 0 && compareSolveAuthorization(rows[i-1], a) >= 0 {
			rejection, ok := reject(wire.RejectInvalidSolveAuthorization, i)
			return nil, nil, rejection, ok
		}
		lo[a.OperatorIdx+1]++
	}
	for o := range p {
		lo[o+1] += lo[o]
	}
	auths := make([]wire.RcAuthorizationInputRow, len(rows))
	authRow := make([]uint32, len(rows))
	for k, a := range rows {
		at := lo[a.OperatorIdx]
		auths[at] = wire.RcAuthorizationInputRow{OperatorIdx: a.OperatorIdx, MachineIdx: a.MachineIdx}
		authRow[at] = uint32(k)
		lo[a.OperatorIdx]++
	}
	return auths, authRow, wire.AdmissionRejection{}, true
}

func compareSolveAuthorization(a, b wire.SolveAuthorizationRow) int {
	return cmp.Or(cmp.Compare(a.MachineIdx, b.MachineIdx), cmp.Compare(a.OperatorIdx, b.OperatorIdx))
}

// authRank 是授权秩 (IsPrimary ? 0 : 1) × 10 + 技能等级。
func authRank(a wire.SolveAuthorizationRow) int32 {
	rank := int32(a.SkillLevel)
	if !a.IsPrimary {
		rank += 10
	}
	return rank
}

// admitSolveRows 逐表核对行（各表的口径见对应函数），交出工序表核出的拓扑序。queryStartUs 是日历首个可查询零点。硬底种子与底盘
// 候选共用一张按合并外协组的起止登记表：组里先到的那条登记组周期，其后同组的种子与候选都要与它相同。
func admitSolveRows(req *wire.SolveRequest, queryStartUs int64) ([]int, wire.AdmissionRejection, bool) {
	if rejection, ok := admitSolveBatches(req); !ok {
		return nil, rejection, false
	}
	topo, rejection, ok := admitSolveOps(req)
	if !ok {
		return nil, rejection, false
	}
	if rejection, ok := admitSolvePreds(req); !ok {
		return nil, rejection, false
	}
	spans := make([]groupSpan, len(req.SolveExtGroups))
	if rejection, ok := admitSolveSeeds(req, queryStartUs, spans); !ok {
		return nil, rejection, false
	}
	if rejection, ok := admitSolveFills(req, spans); !ok {
		return nil, rejection, false
	}
	rejection, ok = admitSolveOutside(req)
	return topo, rejection, ok
}

// admitSolveBatches：交期、创建时刻与底盘版本完工缺省时为 0；有限交期的排他时刻不早于日历首个可查询零点（它早于窗口止点时要量取
// 工作时长）；批次进度起点不早于窗口起点；有底盘版本完工的批次在在用底盘里。合并外协组周期 1..3_153_600_000_000_000 µs。
func admitSolveBatches(req *wire.SolveRequest) (wire.AdmissionRejection, bool) {
	for i, b := range req.SolveBatches {
		// 有限交期 D 的排他时刻 (D+1) 日零点不早于可查询起点 (CalFirstDay+1) 日零点，即 D 不早于 CalFirstDay；按日比较不必先换算微秒。
		_, known := DueExclusive(b.HasDueDay, b.DueDay)
		if !canonical(b.HasDueDay, b.DueDay) || known && b.DueDay < req.CalFirstDay ||
			!canonical(b.HasCreatedAt, b.CreatedAtUs) || b.BaseUs < req.WindowStartUs ||
			!canonical(b.HasBaselineFinish, b.BaselineFinishUs) || b.HasBaselineFinish && !b.InChassis {
			return reject(wire.RejectInvalidSolveBatch, i)
		}
	}
	for i, g := range req.SolveExtGroups {
		if g.TotalUs < 1 || g.TotalUs > maxExternalWorkUs {
			return reject(wire.RejectInvalidSolveExtGroup, i)
		}
	}
	return wire.AdmissionRejection{}, true
}

// admitSolveOps：OpID 为正且严格升序；批次下标在表内；RefRank、OrderRank 各是 [0, 工序数) 的排列，OrderRank 恰是 (BatchIdx, Seq,
// OpIdx) 升序的名次（按 OrderRank 排开的相邻两行逆序时以右侧的工序行拒绝）；工种、分件、物料到齐日、执行放行与执行首次实开缺省时
// 为 0；合并外协组下标在组表内。交出按 OrderRank 排开的工序行，即未裁剪图的拓扑序。工时、预设与工艺身份各按角色只有一种编码：
//   - 工时：非活动行（Inactive）与合并外协组成员为 0（组周期读组表），活动单道外协 1..3_153_600_000_000_000 µs，活动自制
//     0..900_000_000_000_000 µs；
//   - 预设：非活动行与外协行没有设备人员，活动自制行的预设机人在目录内；
//   - 工艺身份：合并外协组只给外协行，外协行不是点事件候选（自制非活动行照实保留原定额算出的 PointEligible）。
func admitSolveOps(req *wire.SolveRequest) ([]int, wire.AdmissionRejection, bool) {
	ops := req.SolveOps
	n := uint32(len(ops))
	nBatches, nGroups := uint32(len(req.SolveBatches)), uint32(len(req.SolveExtGroups))
	refSeen := make([]bool, n)
	topo := make([]int, n) // 逐行核对时 topo[OrderRank] 是工序行 + 1（0 是名次未占）
	for i, op := range ops {
		identityOK := op.OpID >= 1 && (i == 0 || ops[i-1].OpID < op.OpID) && op.BatchIdx < nBatches &&
			op.RefRank < n && !refSeen[op.RefRank] && op.OrderRank < n && topo[op.OrderRank] == 0 &&
			canonical(op.HasWorkType, op.WorkTypeIdx) && canonical(op.HasPiece, op.PieceIdx) &&
			slotOK(op.HasExtGroup, op.ExtGroupIdx, nGroups) && canonical(op.HasMaterialDay, op.MaterialDay) &&
			canonical(op.HasExecRelease, op.ExecReleaseUs) && canonical(op.HasFirstStart, op.FirstStartUs)
		inactive := op.Role == wire.SolveOpInactive
		var workOK, presetOK bool
		switch {
		case inactive || op.HasExtGroup:
			workOK = op.WorkUs == 0
		case op.External:
			workOK = op.WorkUs >= 1 && op.WorkUs <= maxExternalWorkUs
		default:
			workOK = op.WorkUs >= 0 && op.WorkUs <= maxInternalWorkUs
		}
		if inactive || op.External {
			presetOK = !op.HasMachine && op.MachineIdx == 0 && !op.HasOperator && op.OperatorIdx == 0
		} else {
			presetOK = slotOK(op.HasMachine, op.MachineIdx, req.MachineCount) &&
				slotOK(op.HasOperator, op.OperatorIdx, req.OperatorCount)
		}
		craftOK := (!op.HasExtGroup || op.External) && (!op.External || !op.PointEligible)
		if !identityOK || !workOK || !presetOK || !craftOK {
			rejection, ok := reject(wire.RejectInvalidSolveOp, i)
			return nil, rejection, ok
		}
		refSeen[op.RefRank], topo[op.OrderRank] = true, i+1
	}
	for k := range topo {
		topo[k]--
		if k > 0 && compareOrder(ops, topo[k-1], topo[k]) != -1 {
			rejection, ok := reject(wire.RejectInvalidSolveOp, topo[k])
			return nil, rejection, ok
		}
	}
	return topo, wire.AdmissionRejection{}, true
}

// compareOrder 按 (BatchIdx, Seq, OpIdx) 比较工序行 i 与 j（即宿主按 RetentionTopology.order 组 OrderRank 的 (批次, 序号, OpID)
// 序：批次表按批次号升序、工序表按 OpID 升序）。
func compareOrder(ops []wire.SolveOpRow, i, j int) int {
	return cmp.Or(cmp.Compare(ops[i].BatchIdx, ops[j].BatchIdx), cmp.Compare(ops[i].Seq, ops[j].Seq), cmp.Compare(i, j))
}

// admitSolvePreds：前道指向工序表、OrderRank 严格小于本行（于是不指向自己、整张未裁剪图无环，(BatchIdx, Seq, OpIdx) 序即拓扑序；
// 口径同 CMD_PREFLIGHT 与宿主 RetentionTopology.order）、同一工序内不重复（RejectInvalidSolvePred 与前道行下标）。
func admitSolvePreds(req *wire.SolveRequest) (wire.AdmissionRejection, bool) {
	ops := req.SolveOps
	n := uint32(len(ops))
	mark := make([]int, n) // mark[p] == i+1：p 已是工序 i 的前道
	first := 0
	for i, op := range ops {
		for j := first; j < first+int(op.PredCount); j++ {
			p := req.SolvePreds[j].PredOpIdx
			if p >= n || ops[p].OrderRank >= op.OrderRank || mark[p] == i+1 {
				return reject(wire.RejectInvalidSolvePred, j)
			}
			mark[p] = i + 1
		}
		first += int(op.PredCount)
	}
	return wire.AdmissionRejection{}, true
}

// arrangementOK 是硬底种子、底盘候选与预检保留种子共用的安排形态：外协安排没有设备与人员（下标为 0）、为正长；自制安排有目录内的
// 设备与人员（machineCount 台设备、operatorCount 名人员）、起止不倒置（零长是点事件）。
func arrangementOK(
	external bool, startUs, endUs int64,
	hasMachine bool, machineIdx uint32,
	hasOperator bool, operatorIdx, machineCount, operatorCount uint32,
) bool {
	if external {
		return !hasMachine && machineIdx == 0 && !hasOperator && operatorIdx == 0 && startUs < endUs
	}
	return hasMachine && machineIdx < machineCount && hasOperator && operatorIdx < operatorCount && startUs <= endUs
}

// groupSpan 是准入时一个合并外协组已登记的起止：组里先到的硬底种子或底盘候选登记，其后同组的都要与它相同。
type groupSpan struct {
	present        bool
	startUs, endUs int64
}

// admit 登记或核对组里一条安排的起止 [startUs, endUs)：未登记时登记并放行，已登记时只放行与登记相同的起止。
func (s *groupSpan) admit(startUs, endUs int64) bool {
	if !s.present {
		*s = groupSpan{present: true, startUs: startUs, endUs: endUs}
		return true
	}
	return s.startUs == startUs && s.endUs == endUs
}

// admitSolveSeeds：种子与 HardSeed 行一一对应（种子指向 HardSeed 行且互不相同；没有种子的 HardSeed 行以 RejectInvalidSolveOp 拒
// 绝）；Completed 与 Continuation 种子的工序有执行首次实开（完工处置与续占都有实际时段）。安排形态按工序现在是否外协核
// （arrangementOK）。分段按依据唯一编码（seedSegmentsOK）；GroupDerived 只给合并外协组成员。合并外协组成员的种子起止登记进
// spans，同组种子起止相同；组里还有待排成员时组块起点不早于日历首个可查询零点（待排成员按组块量取工作时长）。分段的机人在目录内、
// 为正长。
func admitSolveSeeds(req *wire.SolveRequest, queryStartUs int64, spans []groupSpan) (wire.AdmissionRejection, bool) {
	ops := req.SolveOps
	n := uint32(len(ops))
	seeded := make([]bool, n)
	groupPending := make([]bool, len(req.SolveExtGroups))
	for _, op := range ops {
		if op.HasExtGroup && op.Role == wire.SolveOpPending {
			groupPending[op.ExtGroupIdx] = true
		}
	}
	m, p := req.MachineCount, req.OperatorCount
	first := 0
	for i, s := range req.SolveSeeds {
		segs := req.SolveSeedSegs[first : first+int(s.SegCount)]
		first += int(s.SegCount)
		ok := s.OpIdx < n && ops[s.OpIdx].Role == wire.SolveOpHardSeed && !seeded[s.OpIdx]
		if ok {
			op := &ops[s.OpIdx]
			ok = arrangementOK(op.External, s.StartUs, s.EndUs, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx, m, p) &&
				seedSegmentsOK(&s, segs, !op.External && s.StartUs < s.EndUs) && seedStartOK(&s, op) &&
				(s.Kind != wire.SolveSeedGroupDerived || op.HasExtGroup)
			if g := op.ExtGroupIdx; ok && op.HasExtGroup {
				ok = spans[g].admit(s.StartUs, s.EndUs) && (!groupPending[g] || s.StartUs >= queryStartUs)
			}
		}
		if !ok {
			return reject(wire.RejectInvalidSolveSeed, i)
		}
		seeded[s.OpIdx] = true
	}
	for i, op := range ops {
		if op.Role == wire.SolveOpHardSeed && !seeded[i] {
			return reject(wire.RejectInvalidSolveOp, i)
		}
	}
	for i, s := range req.SolveSeedSegs {
		if s.MachineIdx >= m || s.OperatorIdx >= p || s.StartUs >= s.EndUs {
			return reject(wire.RejectInvalidSolveSeedSeg, i)
		}
	}
	return wire.AdmissionRejection{}, true
}

// seedSegmentsOK 核种子分段的唯一编码，occupies 是种子正长自制：正长自制的 Completed 至少一段、都是已闭合历史实占；Continuation
// 恒是正长自制、至少一段，末段（未来续占尾段）就是种子自身的设备、人员与起止，其余是已闭合历史实占；正长自制的 Pinned 与
// HoldWindow 按种子整段占用、没有分段；外协种子（含 GroupDerived）与零长自制种子没有分段。
func seedSegmentsOK(s *wire.SolveSeedRow, segs []wire.SolveSeedSegRow, occupies bool) bool {
	ok := false
	switch s.Kind {
	case wire.SolveSeedCompleted:
		ok = occupies == (len(segs) > 0)
	case wire.SolveSeedContinuation:
		if k := len(segs); occupies && k > 0 {
			t := &segs[k-1]
			ok = t.MachineIdx == s.MachineIdx && t.OperatorIdx == s.OperatorIdx && t.StartUs == s.StartUs && t.EndUs == s.EndUs
		}
	case wire.SolveSeedGroupDerived, wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
		ok = len(segs) == 0
	}
	return ok
}

// seedStartOK：执行实绩（Completed、Continuation）种子的工序有执行首次实开，其余依据不要求。
func seedStartOK(s *wire.SolveSeedRow, op *wire.SolveOpRow) bool {
	ok := true
	switch s.Kind {
	case wire.SolveSeedCompleted, wire.SolveSeedContinuation:
		ok = op.HasFirstStart
	case wire.SolveSeedGroupDerived, wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
	}
	return ok
}

// admitSolveFills：底盘候选按 (StartUs, OpIdx) 严格升序，OpIdx 指向 Pending 行且互不相同，该行的批次在在用底盘里；底盘版本原安排
// 的形态按工序现在是否外协核（arrangementOK）；合并外协组成员的候选起止与 spans 里同组已登记的硬底种子或先前候选相同，组里没有
// 登记时由它登记（RejectInvalidSolveFill 与行号）。
func admitSolveFills(req *wire.SolveRequest, spans []groupSpan) (wire.AdmissionRejection, bool) {
	ops := req.SolveOps
	n := uint32(len(ops))
	seen := make([]bool, n)
	for i, fl := range req.SolveFills {
		ok := fl.OpIdx < n && ops[fl.OpIdx].Role == wire.SolveOpPending && !seen[fl.OpIdx] &&
			(i == 0 || compareFill(&req.SolveFills[i-1], &fl) == -1) &&
			req.SolveBatches[ops[fl.OpIdx].BatchIdx].InChassis
		if ok {
			op := &ops[fl.OpIdx]
			ok = arrangementOK(op.External, fl.StartUs, fl.EndUs, fl.HasMachine, fl.MachineIdx, fl.HasOperator, fl.OperatorIdx,
				req.MachineCount, req.OperatorCount) &&
				(!op.HasExtGroup || spans[op.ExtGroupIdx].admit(fl.StartUs, fl.EndUs))
		}
		if !ok {
			return reject(wire.RejectInvalidSolveFill, i)
		}
		seen[fl.OpIdx] = true
	}
	return wire.AdmissionRejection{}, true
}

func compareFill(a, b *wire.SolveFillRow) int {
	return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.OpIdx, b.OpIdx))
}

// admitSolveOutside：范围外占用的 OpID 为正、机人在目录内、工种缺省时为 0、为正长区间；纯换型背景的 OpID 为正、设备在目录内、工种
// 缺省时为 0、为正长区间。
func admitSolveOutside(req *wire.SolveRequest) (wire.AdmissionRejection, bool) {
	m, p := req.MachineCount, req.OperatorCount
	for i, o := range req.SolveOutside {
		if o.OpID < 1 || o.MachineIdx >= m || o.OperatorIdx >= p || !canonical(o.HasWorkType, o.WorkTypeIdx) ||
			o.StartUs >= o.EndUs {
			return reject(wire.RejectInvalidSolveOutside, i)
		}
	}
	for i, b := range req.SolveChangeoverBg {
		if b.OpID < 1 || b.MachineIdx >= m || !canonical(b.HasWorkType, b.WorkTypeIdx) || b.StartUs >= b.EndUs {
			return reject(wire.RejectInvalidSolveChangeoverBg, i)
		}
	}
	return wire.AdmissionRejection{}, true
}

// admitSolveUnproven 核可用时刻不明的资源按 (IsOperator, ResourceIdx) 严格升序且在目录内（RejectInvalidSolveUnproven 与行号），
// 交出按 ResourceID 的未证位。
func admitSolveUnproven(req *wire.SolveRequest) ([]bool, wire.AdmissionRejection, bool) {
	rows := req.SolveUnproven
	m := req.MachineCount
	unproven := make([]bool, m+req.OperatorCount)
	for i, r := range rows {
		limit, id := m, r.ResourceIdx
		if r.IsOperator {
			limit, id = req.OperatorCount, m+r.ResourceIdx
		}
		if r.ResourceIdx >= limit || i > 0 && !unprovenBefore(rows[i-1], r) {
			rejection, ok := reject(wire.RejectInvalidSolveUnproven, i)
			return nil, rejection, ok
		}
		unproven[id] = true
	}
	return unproven, wire.AdmissionRejection{}, true
}

// unprovenBefore 是 (IsOperator, ResourceIdx) 严格更小：设备在人员之前，同类按下标。
func unprovenBefore(a, b wire.SolveUnprovenRow) bool {
	if a.IsOperator == b.IsOperator {
		return a.ResourceIdx < b.ResourceIdx
	}
	return b.IsOperator
}
