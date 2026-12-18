package model

import (
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// PreflightEnv 是通过准入的预检环境：目录之外是各表已核过机人下标的行、范围外未证占用的资源集合、按配对查询缓存的配对池，
// 以及配对池扫描用的索引。配对池缓存是 map、索引里是切片与 map，按值复制的副本共用同一份。
type PreflightEnv struct {
	catalog
	chain    []wire.PfChainRow
	seeds    []wire.PfSeedRow
	ledger   []wire.PfLedgerRow
	frozen   []wire.PfFrozenSegRow
	outside  []wire.PfOutsideRow
	unproven []bool // 按 ResourceID：范围外有起止不完整的历史报工；没有未证资源时为空
	pools    map[Combo]Pool
	poolIdx  poolIndex
}

// poolIndex 是准入时按目录建好的配对池索引：authByMachine 按设备下标列出有授权的人员下标（升序），activeWorkTypes 是有在用设备
// 能做的工种，二者建好后只读；seenBucket 按日历桶标记本次扫描已收过候选，扫描结束复位为全假，副本共用同一底层数组。
type poolIndex struct {
	authByMachine   [][]uint32
	activeWorkTypes map[uint32]struct{}
	seenBucket      []bool
}

// Combo 是一次配对池查询：工种（HasWorkType 为假时没有工种）与有效预设设备、人员（NoResource 由池自动配）。
type Combo struct {
	HasWorkType bool
	WorkType    uint32
	Machine     ResourceID
	Operator    ResourceID
}

// Edge 是一条合格人机边：设备在用且能做该工种、人员在用、有人机授权、人员有该工种资格（未声明技能视为合格）。
type Edge struct{ Machine, Operator ResourceID }

// PoolDiag 是配对池的静态诊断。
type PoolDiag uint8

const (
	PoolMatched               PoolDiag = iota // 有合格人机边
	PoolOutsideExhausted                      // 排除未证资源前有边、排除后没有
	PoolMissingMachines                       // 没有预设设备，且没有在用设备能做该工种
	PoolNoOperatorCombination                 // 其余无边的情形
)

// Pool 是一次配对查询的结果：Edges 是排除未证资源后的合格人机边（按人员、设备升序）；Candidates 是这些边上的人员按日历桶去重后的
// 代表（每桶取下标最小的一名，同桶班段相同、按日历推算结果相同），升序；没有边时 Diag 给出缺口。
type Pool struct {
	Edges      []Edge
	Candidates []ResourceID
	Diag       PoolDiag
}

// AdmitPreflight 一次核对 CMD_PREFLIGHT 请求的结构与 model 名下的全部表：先核模式外的表为空、模式外的标量为零（RejectInvalidMode），
// 再核对齐与铺满的计数（RejectMalformedBody），再准入目录（日历上下文含停机行，三张资质对表），最后逐表核对行（RejectInvalidPf* 与
// 出错行下标）。通过后交出 PreflightEnv，下游只经它取资源、资质、日历与配对池。
func AdmitPreflight(req wire.PreflightRequest) (PreflightEnv, wire.AdmissionRejection, bool) {
	if !preflightTablesFitMode(&req) {
		return PreflightEnv{}, wire.AdmissionRejection{Code: wire.RejectInvalidMode}, false
	}
	if !preflightCountsFit(&req) {
		return PreflightEnv{}, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	cal, rejection, ok := calendar.AdmitEval(calendar.Tables{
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
		return PreflightEnv{}, rejection, false
	}
	cat, rejection, ok := admitCatalog(cal, req.MachineCount, req.OperatorCount,
		req.QualMachineTypes, req.QualAuthorizations, req.QualOperators, req.QualSkills)
	if !ok {
		return PreflightEnv{}, rejection, false
	}
	if rejection, ok := admitPreflightRows(&req); !ok {
		return PreflightEnv{}, rejection, false
	}
	unproven, rejection, ok := admitUnproven(&req)
	if !ok {
		return PreflightEnv{}, rejection, false
	}
	return PreflightEnv{
		catalog: cat, chain: req.PfChain, seeds: req.PfSeeds, ledger: req.PfLedger, frozen: req.PfFrozenSegs,
		outside: req.PfOutside, unproven: unproven, pools: map[Combo]Pool{}, poolIdx: newPoolIndex(&cat),
	}, wire.AdmissionRejection{}, true
}

// newPoolIndex 按授权表（人员、设备升序）与设备工种表建配对池索引。
func newPoolIndex(cat *catalog) poolIndex {
	idx := poolIndex{
		authByMachine:   make([][]uint32, cat.machineCount),
		activeWorkTypes: map[uint32]struct{}{},
		seenBucket:      make([]bool, cat.cal.BucketCount()),
	}
	for _, a := range cat.authorizations {
		idx.authByMachine[a.MachineIdx] = append(idx.authByMachine[a.MachineIdx], a.OperatorIdx)
	}
	for _, r := range cat.machineTypes {
		if cat.machineState(r.MachineIdx) == wire.CalResourceActive {
			idx.activeWorkTypes[r.WorkTypeIdx] = struct{}{}
		}
	}
	return idx
}

// preflightTablesFitMode：执行处置、历史段、范围外占用、周期、种子、停机、资源准入与产能概览只属 Evaluate，固定窗只属
// DiagnoseSkipped；排产止日只属要算产能概览的帧。
func preflightTablesFitMode(req *wire.PreflightRequest) bool {
	diagnose := req.Mode == wire.PreflightModeDiagnoseSkipped
	evaluateOnlyEmpty := len(req.PfLedger) == 0 && len(req.PfFrozenSegs) == 0 && len(req.PfOutside) == 0 &&
		!req.ResourceAdmission && !req.EvaluateCapacity && len(req.PfCycles) == 0 && len(req.PfSeeds) == 0 &&
		len(req.Downtimes) == 0
	return (!diagnose || evaluateOnlyEmpty) && (diagnose || len(req.PfFixed) == 0) &&
		(req.EvaluateCapacity || req.WindowEndExclUs == 0)
}

// preflightCountsFit：链路表与工序表逐行对齐，DiagnoseSkipped 的固定窗表也逐行对齐；前道与历史段按各行计数首尾相接铺满；人员
// 资质行为空或恰好每人一行，且有自制链路行或自制种子时不能为空。
func preflightCountsFit(req *wire.PreflightRequest) bool {
	n := len(req.PfOps)
	if len(req.PfChain) != n || req.Mode == wire.PreflightModeDiagnoseSkipped && len(req.PfFixed) != n {
		return false
	}
	preds, segs := 0, 0
	for _, op := range req.PfOps {
		preds += int(op.PredCount)
	}
	for _, l := range req.PfLedger {
		segs += int(l.SegCount)
	}
	if preds != len(req.PfPreds) || segs != len(req.PfFrozenSegs) {
		return false
	}
	switch len(req.QualOperators) {
	case int(req.OperatorCount):
		return true
	case 0:
		return !slices.ContainsFunc(req.PfChain, func(c wire.PfChainRow) bool { return !c.External }) &&
			!slices.ContainsFunc(req.PfSeeds, func(s wire.PfSeedRow) bool { return !s.External })
	}
	return false
}

// admitPreflightRows 逐表核对行：工序的两个名次各是排列、无组时组号为 0；前道指向工序表且名次在前；链路行的机人用 slotOK 口径、
// 无工种时工种号为 0；处置按工序主键严格升序，续占恰带实际设备与人员且尾段为正长，其余不带；历史段与范围外占用的机人在目录内；
// 周期按工序严格升序；种子的工序互不相同、是否外协与它的链路行相同，安排形态按是否外协核（arrangementOK），无工种时工种号为 0。
func admitPreflightRows(req *wire.PreflightRequest) (wire.AdmissionRejection, bool) {
	ops := req.PfOps
	n := uint32(len(ops))
	m, p := req.MachineCount, req.OperatorCount
	refSeen, orderSeen := make([]bool, n), make([]bool, n)
	for i, op := range ops {
		if op.RefRank >= n || op.OrderRank >= n || refSeen[op.RefRank] || orderSeen[op.OrderRank] ||
			!canonical(op.HasGroup, op.GroupIdx) {
			return reject(wire.RejectInvalidPfOp, i)
		}
		refSeen[op.RefRank], orderSeen[op.OrderRank] = true, true
	}
	first := 0
	for _, op := range ops {
		for j := first; j < first+int(op.PredCount); j++ {
			if pred := req.PfPreds[j].Idx; pred >= n || ops[pred].OrderRank >= op.OrderRank {
				return reject(wire.RejectInvalidPfPred, j)
			}
		}
		first += int(op.PredCount)
	}
	for i, c := range req.PfChain {
		if !slotOK(c.HasMachine, c.MachineIdx, m) || !slotOK(c.HasOperator, c.OperatorIdx, p) ||
			!canonical(c.HasWorkType, c.WorkTypeIdx) {
			return reject(wire.RejectInvalidPfChain, i)
		}
	}
	for i, l := range req.PfLedger {
		continuation := l.Kind == wire.PfLedgerContinuation
		if l.OpIdx >= n || i > 0 && ops[req.PfLedger[i-1].OpIdx].OpID >= ops[l.OpIdx].OpID ||
			l.HasMachine != continuation || l.HasOperator != continuation || continuation && l.StartUs >= l.EndUs ||
			!slotOK(l.HasMachine, l.MachineIdx, m) || !slotOK(l.HasOperator, l.OperatorIdx, p) {
			return reject(wire.RejectInvalidPfLedger, i)
		}
	}
	for i, s := range req.PfFrozenSegs {
		if s.MachineIdx >= m || s.OperatorIdx >= p {
			return reject(wire.RejectInvalidPfFrozenSegment, i)
		}
	}
	for i, c := range req.PfCycles {
		if c.OpIdx >= n || i > 0 && req.PfCycles[i-1].OpIdx >= c.OpIdx {
			return reject(wire.RejectInvalidPfCycle, i)
		}
	}
	seeded := make([]bool, n)
	for i, s := range req.PfSeeds {
		if s.OpIdx >= n || seeded[s.OpIdx] || s.External != req.PfChain[s.OpIdx].External ||
			!arrangementOK(s.External, s.StartUs, s.EndUs, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx, m, p) ||
			!canonical(s.HasWorkType, s.WorkTypeIdx) {
			return reject(wire.RejectInvalidPfSeed, i)
		}
		seeded[s.OpIdx] = true
	}
	for i, o := range req.PfOutside {
		if o.MachineIdx >= m || o.OperatorIdx >= p {
			return reject(wire.RejectInvalidPfOutside, i)
		}
	}
	return wire.AdmissionRejection{}, true
}

// canonical：可缺的值（身份号、日、时刻）缺省时为 0，每个请求只有一种规范编码；有值时的范围由调用方按业务核。
func canonical[T ~int32 | ~int64 | ~uint32](has bool, v T) bool { return has || v == 0 }

// admitUnproven 核对未证设备、人员各按下标严格升序且在目录内（出错时下标是在各自表里的行号），交出按 ResourceID 的未证位；两张表
// 都为空时不建位表。
func admitUnproven(req *wire.PreflightRequest) ([]bool, wire.AdmissionRejection, bool) {
	if len(req.PfUnprovenMachines) == 0 && len(req.PfUnprovenOperators) == 0 {
		return nil, wire.AdmissionRejection{}, true
	}
	m := req.MachineCount
	unproven := make([]bool, m+req.OperatorCount)
	for i, r := range req.PfUnprovenMachines {
		if r.MachineIdx >= m || i > 0 && req.PfUnprovenMachines[i-1].MachineIdx >= r.MachineIdx {
			rejection, ok := reject(wire.RejectInvalidPfUnproven, i)
			return nil, rejection, ok
		}
		unproven[r.MachineIdx] = true
	}
	for i, r := range req.PfUnprovenOperators {
		if r.OperatorIdx >= req.OperatorCount || i > 0 && req.PfUnprovenOperators[i-1].OperatorIdx >= r.OperatorIdx {
			rejection, ok := reject(wire.RejectInvalidPfUnproven, i)
			return nil, rejection, ok
		}
		unproven[m+r.OperatorIdx] = true
	}
	return unproven, wire.AdmissionRejection{}, true
}

// Verdicts 是 model 名下的响应种子：续占尾段停机，其余字段为零值。
func (e *PreflightEnv) Verdicts() wire.PreflightResponse {
	return wire.PreflightResponse{TailDowntimes: e.tailDowntimes()}
}

// tailDowntimes 按工序主键升序（处置表的顺序）列出每个续占尾段与实际设备停机并集严格相交的首段。
func (e *PreflightEnv) tailDowntimes() []wire.PfTailDowntimeRow {
	var out []wire.PfTailDowntimeRow
	for _, l := range e.ledger {
		if l.Kind != wire.PfLedgerContinuation {
			continue
		}
		if span, hit := e.DowntimeHit(ResourceID(l.MachineIdx), l.StartUs, l.EndUs); hit {
			out = append(out, wire.PfTailDowntimeRow{RowIdx: l.OpIdx, StartUs: span.StartUs, EndUs: span.EndUs})
		}
	}
	return out
}

// Unproven 报告资源在范围外未证占用集合里；NoResource 不在，没有未证资源时都不在。
func (e *PreflightEnv) Unproven(r ResourceID) bool {
	return r != NoResource && len(e.unproven) > 0 && e.unproven[r]
}

// ChainCombo 是链路行 i 的配对查询：工序资料的工种，与按问题位 issueBits 归约后的有效预设资源：有设备缺失位时去掉预设设备；有人员
// 缺失、技能缺失或授权缺失位时去掉预设人员。授权缺失只在预设设备有效且预设人员在用时才记，此时两侧都还在。
func (e *PreflightEnv) ChainCombo(i int, issueBits uint8) Combo {
	c := e.chain[i]
	machine := machineID(c.HasMachine, c.MachineIdx)
	operator := e.optionalOperator(c.HasOperator, c.OperatorIdx)
	if issueBits&wire.PfIssueMachineMissing != 0 {
		machine = NoResource
	}
	if issueBits&(wire.PfIssueOperatorMissing|wire.PfIssueOperatorSkillMissing|wire.PfIssueMachineAuthorizationMissing) != 0 {
		operator = NoResource
	}
	return Combo{HasWorkType: c.HasWorkType, WorkType: c.WorkTypeIdx, Machine: machine, Operator: operator}
}

// SeedResources 是种子 i 原安排的设备与人员：自制种子恒有（准入 arrangementOK），外协种子两侧都是 NoResource。
func (e *PreflightEnv) SeedResources(i int) (machine, operator ResourceID) {
	s := e.seeds[i]
	return machineID(s.HasMachine, s.MachineIdx), e.optionalOperator(s.HasOperator, s.OperatorIdx)
}

// SeedQualGaps 是种子 i 原安排设备人员按工序现在的工种核出的计划资质问题位集（见 plannedGaps）；工序现在是外协（不核计划资质）
// 时为 0。
func (e *PreflightEnv) SeedQualGaps(i int) uint8 {
	s := e.seeds[i]
	if s.External {
		return 0
	}
	return e.plannedGaps(s.HasWorkType, s.WorkTypeIdx, s.HasMachine, s.MachineIdx, s.HasOperator, s.OperatorIdx)
}

// LedgerResources 是处置 i 的实际设备与人员（只有续占带，其余为 NoResource）。
func (e *PreflightEnv) LedgerResources(i int) (machine, operator ResourceID) {
	l := e.ledger[i]
	return machineID(l.HasMachine, l.MachineIdx), e.optionalOperator(l.HasOperator, l.OperatorIdx)
}

// FrozenSegResources 是历史段 j 的设备与人员。
func (e *PreflightEnv) FrozenSegResources(j int) (machine, operator ResourceID) {
	s := e.frozen[j]
	return ResourceID(s.MachineIdx), e.operatorID(s.OperatorIdx)
}

// OutsideResources 是范围外占用 j 的设备与人员。
func (e *PreflightEnv) OutsideResources(j int) (machine, operator ResourceID) {
	o := e.outside[j]
	return ResourceID(o.MachineIdx), e.operatorID(o.OperatorIdx)
}

// Pool 是排除范围外未证资源后的配对池，按查询缓存：有工种时按 scanPool 一遍扫描收集入池边与候选；没有入池边时，有合格边是被
// 范围外占用耗尽；否则没有预设设备且没有在用设备能做该工种（没有工种时没有设备做得了）是缺设备池；其余是无人机组合。
func (e *PreflightEnv) Pool(c Combo) Pool {
	if p, ok := e.pools[c]; ok {
		return p
	}
	var p Pool
	qualified, typeHasMachine := false, false
	if c.HasWorkType {
		p, qualified, typeHasMachine = e.scanPool(c)
	}
	if len(p.Edges) == 0 {
		switch {
		case qualified:
			p.Diag = PoolOutsideExhausted
		case c.Machine == NoResource && !typeHasMachine:
			p.Diag = PoolMissingMachines
		default:
			p.Diag = PoolNoOperatorCombination
		}
	}
	e.pools[c] = p
	return p
}

// scanPool 扫一遍与查询相符的授权：两侧都预设时只核这一对；只预设人员时取该人员的授权；只预设设备时取该设备的授权；都没预设取
// 全部授权，边于是按授权表的顺序（人员、设备升序）。设备在用且能做该工种、人员在用且有该工种资格的授权是合格边（qualified 报告
// 有无）；机人都不在未证集合里的合格边入池，入池边上的人员按日历桶各收第一名为候选。typeHasMachine 报告有在用设备能做该工种。
func (e *PreflightEnv) scanPool(c Combo) (p Pool, qualified, typeHasMachine bool) {
	idx := &e.poolIdx
	consider := func(machine, operator uint32) {
		if !e.qualifiedPair(machine, operator, c.WorkType) {
			return
		}
		qualified = true
		m, o := ResourceID(machine), e.operatorID(operator)
		if e.Unproven(m) || e.Unproven(o) {
			return
		}
		p.Edges = append(p.Edges, Edge{Machine: m, Operator: o})
		if b := e.OperatorBucket(o); !idx.seenBucket[b] {
			idx.seenBucket[b] = true
			p.Candidates = append(p.Candidates, o)
		}
	}
	switch {
	case c.Machine != NoResource && c.Operator != NoResource:
		if operator := uint32(c.Operator) - e.machineCount; e.authorized(operator, uint32(c.Machine)) {
			consider(uint32(c.Machine), operator)
		}
	case c.Operator != NoResource:
		operator, auths := uint32(c.Operator)-e.machineCount, e.authorizations
		lo, _ := slices.BinarySearchFunc(auths, wire.RcAuthorizationInputRow{OperatorIdx: operator}, compareAuthorization)
		hi, _ := slices.BinarySearchFunc(auths, wire.RcAuthorizationInputRow{OperatorIdx: operator + 1}, compareAuthorization)
		for _, a := range auths[lo:hi] {
			consider(a.MachineIdx, operator)
		}
	case c.Machine != NoResource:
		for _, operator := range idx.authByMachine[c.Machine] {
			consider(uint32(c.Machine), operator)
		}
	default:
		for _, a := range e.authorizations {
			consider(a.MachineIdx, a.OperatorIdx)
		}
	}
	for _, o := range p.Candidates {
		idx.seenBucket[e.OperatorBucket(o)] = false
	}
	_, typeHasMachine = idx.activeWorkTypes[c.WorkType]
	return p, qualified, typeHasMachine
}
