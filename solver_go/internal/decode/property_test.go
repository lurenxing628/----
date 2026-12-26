package decode

import (
	"cmp"
	"fmt"
	"reflect"
	"slices"
	"sync"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// splitMix 是测试用的确定性随机源。
type splitMix struct{ state uint64 }

func (r *splitMix) next() uint64 {
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

func (r *splitMix) below(n int) int { return int(r.next() % uint64(n)) }

func (r *splitMix) chance(k int) bool { return r.below(k) == 0 }

func (r *splitMix) perm(n int) []uint32 {
	out := make([]uint32, n)
	for i := range out {
		out[i] = uint32(i)
	}
	for i := n - 1; i > 0; i-- {
		j := r.below(i + 1)
		out[i], out[j] = out[j], out[i]
	}
	return out
}

// gridUs 是随机请求的时间格。
const gridUs = 30 * minuteUs

// authRanks 是协议授权秩的全部取值 (IsPrimary ? 0 : 1) × 10 + 技能等级。
var authRanks = [...]int32{0, 1, 2, 10, 11, 12}

// randomRequest 按构造生成一帧宿主可达的合法请求：设备都能做全部工种、人员在全部设备上都有授权（秩随机），于是每道待排自制工序都有
// 候选；随机的是派工模式与规则、批次策略、是否启用工艺图搜索、工序种类（自制双固定/部分预设/自动派工、外协单道/合并组、各依据的硬底
// 种子、跳过）、分件、工时、物料到齐、执行放行与执行首次实开、前道（hostRoutePreds：按宿主共同工序、完整分件阶段与汇合前沿生成）、停机、范围外占用、换型背景与
// 底盘候选（在用底盘批次里的待排行）。跨表口径同宿主编帧：窗口止点与齐套下界是整日零点，批次进度起点是排产起点或更晚的齐套日零点；
// 分件身份是 (批次, 分件)，批间不共用分件下标；同批各阶段工序号严格递增，每阶段为单道共同工序或完整两件分件工序；只有待排自制行有暂停放行；范围外占用只沿用自制
// 工序的 OpID；钉死与不重排时段只出自在用底盘批次；合并外协组的实绩按组定型（extGroups）。
func randomRequest(r *splitMix) wire.SolveRequest {
	m, p, types := 1+r.below(3), 1+r.below(3), 1+r.below(3)
	w := world{machines: m, operators: p}
	for mi := range m {
		for ti := range types {
			w.types = append(w.types, [2]uint32{uint32(mi), uint32(ti)})
		}
		for oi := range p {
			w.auths = append(w.auths, [3]int32{int32(oi), int32(mi), authRanks[r.below(len(authRanks))]})
		}
	}
	req := w.request()
	req.WindowEndExclUs = at(monday+1+int32(r.below(4)), 0)
	req.AutoAssign, req.GraphSearchEnabled = r.chance(2), r.chance(2)
	if r.chance(3) {
		req.DispatchMode = wire.SolveDispatchBatchOrder
	}
	req.DispatchRule = [...]wire.SolveDispatchRule{wire.SolveRuleSlack, wire.SolveRuleCr, wire.SolveRuleAtc}[r.below(3)]
	req.SortStrategy = [...]wire.SolveSortStrategy{wire.SolveSortPriority, wire.SolveSortDue, wire.SolveSortWeighted, wire.SolveSortFifo}[r.below(4)]
	if r.chance(2) {
		req.PriorityWeight, req.DueWeight = uint16(r.below(402)), 160
	} else {
		req.PriorityWeight = uint16(r.below(2))
	}
	nb := 1 + r.below(4)
	for range nb {
		b := wire.SolveBatchRow{Priority: wire.SolvePriority(r.below(3)), BaseUs: req.WindowStartUs, InChassis: r.chance(2)}
		if r.chance(4) {
			b.BaseUs = at(monday+1+int32(r.below(2)), 0)
		}
		if !r.chance(4) {
			b.HasDueDay, b.DueDay = true, monday-1+int32(r.below(7))
		}
		if r.chance(2) {
			b.HasCreatedAt, b.CreatedAtUs = true, int64(r.below(5))
		}
		req.SolveBatches = append(req.SolveBatches, b)
	}
	nGroups := r.below(3)
	for range nGroups {
		req.SolveExtGroups = append(req.SolveExtGroups, wire.SolveExtGroupRow{TotalUs: gridUs * int64(1+r.below(48))})
	}
	groups := extGroups(make([]extGroup, nGroups))
	pieceBatch := make([]bool, nb)
	if r.chance(2) {
		anyPiece := false
		for b := range nb {
			if r.chance(2) {
				pieceBatch[b], anyPiece = true, true
			}
		}
		if !anyPiece {
			pieceBatch[0] = true
		}
	}
	seqs := make([]int64, nb)
	lastCommonGroup := make([]int, nb)
	lastPieceGroup := make([][2]int, nb)
	for b := range nb {
		lastCommonGroup[b] = -1
		lastPieceGroup[b] = [2]int{-1, -1}
	}
	appendOp := func(b uint32, seq int64, hasPiece bool, pieceIdx uint32, prevGroup int) int {
		i := len(req.SolveOps)
		op := wire.SolveOpRow{
			BatchIdx: b, OpID: int64(10 * (i + 1)), Seq: seq, Role: wire.SolveOpPending,
			HasPiece: hasPiece, PieceIdx: pieceIdx,
		}
		if r.chance(6) {
			op.HasMaterialDay, op.MaterialDay = true, monday+int32(r.below(3))
		}
		switch kind := r.below(10); {
		case prevGroup >= 0 && nGroups > 0 && r.chance(2):
			op = groups.member(r, &req, op, i, prevGroup)
		case kind < 5:
			op.HasWorkType, op.WorkTypeIdx = true, uint32(r.below(types))
			op.WorkUs = gridUs * int64(r.below(12))
			fixedBoth := !req.AutoAssign || r.chance(3)
			if fixedBoth || r.chance(3) {
				op.HasMachine, op.MachineIdx = true, uint32(r.below(m))
			}
			if fixedBoth || r.chance(3) {
				op.HasOperator, op.OperatorIdx = true, uint32(r.below(p))
			}
		case kind < 6:
			op.External, op.WorkUs = true, gridUs*int64(1+r.below(48))
		case kind < 8 && nGroups > 0:
			op = groups.member(r, &req, op, i, prevGroup)
		default:
			op = seedRow(r, &req, op, i, types)
		}
		if op.Role == wire.SolveOpPending && r.chance(10) {
			op = inactiveOp(op)
		}
		req.SolveOps = append(req.SolveOps, op)
		if op.HasExtGroup && op.Role != wire.SolveOpInactive {
			return int(op.ExtGroupIdx)
		}
		return -1
	}
	nStages := 3 + r.below(9)
	for range nStages {
		b := uint32(r.below(nb))
		seqs[b] += 1 + int64(r.below(2))
		if pieceBatch[b] && r.chance(2) {
			lastCommonGroup[b] = -1
			for k := range uint32(2) {
				lastPieceGroup[b][k] = appendOp(b, seqs[b], true, 2*b+k, lastPieceGroup[b][k])
			}
		} else {
			lastPieceGroup[b] = [2]int{-1, -1}
			lastCommonGroup[b] = appendOp(b, seqs[b], false, 0, lastCommonGroup[b])
		}
	}
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		if op.Role == wire.SolveOpPending && !op.External && r.chance(4) {
			op.HasExecRelease, op.ExecReleaseUs = true, at(monday, 8)+gridUs*int64(r.below(48))
		}
		if op.Role != wire.SolveOpHardSeed && r.chance(12) {
			op.HasFirstStart, op.FirstStartUs = true, at(monday, 8)+gridUs*int64(r.below(96))
		}
	}
	finalize(&req, nil)
	finalize(&req, hostRoutePreds(&req))
	for range r.below(3) {
		start := at(monday, 8) + gridUs*int64(r.below(80))
		req.Downtimes = append(req.Downtimes, wire.DowntimeInputRow{MachineIdx: uint32(r.below(m)), StartUs: start,
			EndUs: start + gridUs*int64(1+r.below(8))})
	}
	slices.SortFunc(req.Downtimes, func(a, b wire.DowntimeInputRow) int {
		return cmp.Or(cmp.Compare(a.MachineIdx, b.MachineIdx), cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.EndUs, b.EndUs))
	})
	for k := range req.Downtimes {
		req.Downtimes[k].RowID = int64(k + 1)
	}
	randomOutside(r, &req, types)
	randomFills(r, &req)
	for o := range req.CalOperators {
		req.CalOperators[o].MaxMachines = uint8(1 + r.below(4))
	}
	return req
}

// extGroups 是随机请求的合并外协组（按组下标）。
type extGroups []extGroup

// extGroup 是一个合并外协组：组身份同宿主含批次与分件，并在同 (批次, 分件) 内连续成段；同时按组定下整组实绩形态与固定安排组块
// [startUs, endUs)：kind 为 0 时全组待排（可移动组）；非 0 时全组同窗固定（Completed 首个报工其余 GroupDerived；钉死或不重排整组保留）。
type extGroup struct {
	set, hasPiece  bool
	batch, piece   uint32
	kind           wire.SolveSeedKind
	startUs, endUs int64
	members        int
}

// member 把外协工序 op（第 i 行）放入合并外协组：仅当紧邻前道同属该组（连续成段）或该组尚未建组时入组，否则改作单道外协；
// 入组后按整组形态做成全待排可移动组或全固定种子组（匹配宿主连续合并与整组冻结/派生语义）。
func (gs extGroups) member(r *splitMix, req *wire.SolveRequest, op wire.SolveOpRow, i, prevGroup int) wire.SolveOpRow {
	op.External = true
	g := r.below(len(gs))
	if prevGroup >= 0 && !r.chance(4) {
		g = prevGroup
	}
	e := &gs[g]
	if !e.set {
		*e = extGroup{set: true, hasPiece: op.HasPiece, batch: op.BatchIdx, piece: op.PieceIdx}
		e.startUs = at(monday, 8) + gridUs*int64(r.below(48))
		e.endUs = e.startUs + gridUs*int64(1+r.below(8))
		switch {
		case r.chance(3):
			e.kind = wire.SolveSeedCompleted
		case req.SolveBatches[op.BatchIdx].InChassis && r.chance(2):
			e.kind = [...]wire.SolveSeedKind{wire.SolveSeedPinned, wire.SolveSeedHoldWindow}[r.below(2)]
		}
	} else if g != prevGroup || e.batch != op.BatchIdx || e.hasPiece != op.HasPiece || e.piece != op.PieceIdx {
		op.WorkUs = gridUs * int64(1+r.below(48))
		return op
	}
	op.HasExtGroup, op.ExtGroupIdx = true, uint32(g)
	e.members++
	kind := e.kind
	switch {
	case kind == 0:
		return op
	case kind == wire.SolveSeedCompleted && e.members > 1:
		kind = wire.SolveSeedGroupDerived
	case kind == wire.SolveSeedCompleted:
		op.HasFirstStart, op.FirstStartUs = true, e.startUs
	}
	op.Role = wire.SolveOpHardSeed
	req.SolveSeeds = append(req.SolveSeeds, wire.SolveSeedRow{OpIdx: uint32(i), Kind: kind, StartUs: e.startUs, EndUs: e.endUs})
	return op
}

// hostRoutePreds 按宿主 piece_scope 口径由同批阶段前沿直接生成前道：每阶段为单道共同工序或完整分件阶段，
// 共同工序汇合全部活跃分件前沿，分件工序各自衔接同件前沿或上一共同工序；天然满足同批严格增序与合并外协组收缩无环。
func hostRoutePreds(req *wire.SolveRequest) map[uint32][]uint32 {
	ops := req.SolveOps
	byRank := make([]uint32, len(ops))
	for i, op := range ops {
		byRank[op.OrderRank] = uint32(i)
	}
	preds := map[uint32][]uint32{}
	for lo := 0; lo < len(byRank); {
		b := ops[byRank[lo]].BatchIdx
		hi := lo + 1
		for hi < len(byRank) && ops[byRank[hi]].BatchIdx == b {
			hi++
		}
		joined := -1
		var byPiece map[uint32]uint32
		for sLo := lo; sLo < hi; {
			seq := ops[byRank[sLo]].Seq
			sHi := sLo + 1
			for sHi < hi && ops[byRank[sHi]].Seq == seq {
				sHi++
			}
			if !ops[byRank[sLo]].HasPiece {
				i := byRank[sLo]
				if len(byPiece) > 0 {
					ps := make([]uint32, 0, len(byPiece))
					for _, prev := range byPiece {
						ps = append(ps, prev)
					}
					slices.Sort(ps)
					preds[i] = ps
				} else if joined >= 0 {
					preds[i] = []uint32{uint32(joined)}
				}
				joined, byPiece = int(i), nil
			} else {
				nextPiece := make(map[uint32]uint32, sHi-sLo)
				for _, i := range byRank[sLo:sHi] {
					p := ops[i].PieceIdx
					if prev, ok := byPiece[p]; ok {
						preds[i] = []uint32{prev}
					} else if joined >= 0 {
						preds[i] = []uint32{uint32(joined)}
					}
					nextPiece[p] = i
				}
				joined, byPiece = -1, nextPiece
			}
			sLo = sHi
		}
		lo = hi
	}
	return preds
}

// seedRow 把第 i 行做成单道硬底种子（合并外协组成员的种子由 extGroups 按组定型）：自制种子带设备、人员，外协种子是正长区间；依据随机，
// 钉死与不重排时段只给在用底盘批次（正长自制的已完工带一段或两段实际分段，续占的末段是种子自身，零长与外协没有分段；执行实绩种子带
// 执行首次实开）。
func seedRow(r *splitMix, req *wire.SolveRequest, op wire.SolveOpRow, i int, types int) wire.SolveOpRow {
	op.Role = wire.SolveOpHardSeed
	start := at(monday, 8) + gridUs*int64(r.below(48))
	seed := wire.SolveSeedRow{OpIdx: uint32(i), StartUs: start, EndUs: start + gridUs*int64(r.below(8))}
	kinds := []wire.SolveSeedKind{wire.SolveSeedCompleted}
	if req.SolveBatches[op.BatchIdx].InChassis {
		kinds = append(kinds, wire.SolveSeedPinned, wire.SolveSeedHoldWindow)
	}
	if r.chance(2) {
		op.HasWorkType, op.WorkTypeIdx = true, uint32(r.below(types))
		seed.HasMachine, seed.MachineIdx = true, uint32(r.below(int(req.MachineCount)))
		seed.HasOperator, seed.OperatorIdx = true, uint32(r.below(int(req.OperatorCount)))
		if seed.EndUs > seed.StartUs {
			kinds = append(kinds, wire.SolveSeedContinuation)
		}
		seed.Kind = kinds[r.below(len(kinds))]
		self := wire.SolveSeedSegRow{MachineIdx: seed.MachineIdx, OperatorIdx: seed.OperatorIdx, StartUs: seed.StartUs, EndUs: seed.EndUs}
		switch {
		case seed.Kind == wire.SolveSeedContinuation:
			history := wire.SolveSeedSegRow{MachineIdx: uint32(r.below(int(req.MachineCount))),
				OperatorIdx: uint32(r.below(int(req.OperatorCount))), StartUs: seed.StartUs - gridUs*int64(1+r.below(4))}
			history.EndUs = history.StartUs + gridUs
			if r.chance(2) {
				seed.SegCount = 2
				req.SolveSeedSegs = append(req.SolveSeedSegs, history, self)
			} else {
				seed.SegCount = 1
				req.SolveSeedSegs = append(req.SolveSeedSegs, self)
			}
		case seed.Kind == wire.SolveSeedCompleted && seed.EndUs-seed.StartUs >= 2*gridUs && r.chance(2):
			// 两段实际分段：前段在原机人上，后段可换机人。
			mid := seed.StartUs + gridUs*int64(1+r.below(int((seed.EndUs-seed.StartUs)/gridUs-1)))
			seed.SegCount = 2
			req.SolveSeedSegs = append(req.SolveSeedSegs,
				wire.SolveSeedSegRow{MachineIdx: seed.MachineIdx, OperatorIdx: seed.OperatorIdx, StartUs: seed.StartUs, EndUs: mid},
				wire.SolveSeedSegRow{MachineIdx: uint32(r.below(int(req.MachineCount))), OperatorIdx: uint32(r.below(int(req.OperatorCount))),
					StartUs: mid, EndUs: seed.EndUs})
		case seed.Kind == wire.SolveSeedCompleted && seed.EndUs > seed.StartUs:
			seed.SegCount = 1
			req.SolveSeedSegs = append(req.SolveSeedSegs, self)
		}
	} else {
		op.External, op.WorkUs = true, gridUs*int64(1+r.below(8))
		seed.EndUs = start + op.WorkUs
		seed.Kind = kinds[r.below(len(kinds))]
	}
	if seed.Kind == wire.SolveSeedCompleted || seed.Kind == wire.SolveSeedContinuation {
		// 执行实绩种子有执行首次实开：最早一段实际分段的开工，没有分段时是种子自身的开工。
		op.HasFirstStart, op.FirstStartUs = true, seed.StartUs
		if seed.SegCount > 0 {
			op.FirstStartUs = req.SolveSeedSegs[len(req.SolveSeedSegs)-int(seed.SegCount)].StartUs
		}
	}
	req.SolveSeeds = append(req.SolveSeeds, seed)
	return op
}

// randomOutside 生成范围外占用与纯换型背景。范围外占用的 OpID 命中自制工序行时沿用该行的工种；外部 OpID（范围外占用 1000..1004、
// 换型背景 2000..2004）各定一个工种，同一 OpID 的行工种一致。
func randomOutside(r *splitMix, req *wire.SolveRequest, types int) {
	var internal []int
	for i, op := range req.SolveOps {
		if !op.External {
			internal = append(internal, i)
		}
	}
	var outsideTypes, bgTypes [5]uint32
	var outsideTyped [5]bool
	for k := range outsideTypes {
		outsideTypes[k], bgTypes[k], outsideTyped[k] = uint32(r.below(types)), uint32(r.below(types)), r.chance(2)
	}
	for range r.below(3) {
		start := at(monday, 8) + gridUs*int64(r.below(80))
		k := r.below(5)
		o := wire.SolveOutsideRow{OpID: int64(1000 + k), MachineIdx: uint32(r.below(int(req.MachineCount))),
			OperatorIdx: uint32(r.below(int(req.OperatorCount))), StartUs: start, EndUs: start + gridUs*int64(1+r.below(6))}
		if outsideTyped[k] {
			o.HasWorkType, o.WorkTypeIdx = true, outsideTypes[k]
		}
		if r.chance(3) && len(internal) > 0 {
			hit := req.SolveOps[internal[r.below(len(internal))]]
			o.OpID, o.HasWorkType, o.WorkTypeIdx = hit.OpID, hit.HasWorkType, hit.WorkTypeIdx
		}
		req.SolveOutside = append(req.SolveOutside, o)
	}
	for range r.below(3) {
		start := at(monday, 8) + gridUs*int64(r.below(80))
		k := r.below(5)
		req.SolveChangeoverBg = append(req.SolveChangeoverBg, wire.SolveChangeoverBgRow{MachineIdx: uint32(r.below(int(req.MachineCount))),
			HasWorkType: true, WorkTypeIdx: bgTypes[k], OpID: int64(2000 + k), StartUs: start,
			EndUs: start + gridUs*int64(1+r.below(4))})
	}
}

// randomFills 给在用底盘批次里的待排行（合并外协组成员与暂停行除外，暂停行同宿主 select_baseline_fill_op_ids）随机生成底盘原安排：
// 原安排出自上一版求解，落在批次进度起点所在日或次日的 08:00–16:00 班内（自制在班内做完），自制带设备与人员，外协按工时；按
// (StartUs, OpIdx) 升序。
func randomFills(r *splitMix, req *wire.SolveRequest) {
	for i, op := range req.SolveOps {
		b := &req.SolveBatches[op.BatchIdx]
		if op.Role != wire.SolveOpPending || op.HasExtGroup || op.HasExecRelease || !b.InChassis || !r.chance(2) {
			continue
		}
		slots := int64(16)
		if !op.External {
			slots -= op.WorkUs / gridUs
		}
		start := at(int32(b.BaseUs/dayUs)+int32(r.below(2)), 8) + gridUs*int64(r.below(int(slots)+1))
		fl := wire.SolveFillRow{OpIdx: uint32(i), StartUs: start, EndUs: start + op.WorkUs}
		if !op.External {
			fl.HasMachine, fl.MachineIdx = true, uint32(r.below(int(req.MachineCount)))
			fl.HasOperator, fl.OperatorIdx = true, uint32(r.below(int(req.OperatorCount)))
		}
		req.SolveFills = append(req.SolveFills, fl)
	}
	slices.SortFunc(req.SolveFills, func(a, b wire.SolveFillRow) int {
		return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.OpIdx, b.OpIdx))
	})
}

// pendingRows 按工序行标出本卡待排（CardEnv.Pending）。
func pendingRows(c *model.CardEnv) []bool {
	pending := make([]bool, c.OpCount())
	for _, op := range c.Pending() {
		pending[op] = true
	}
	return pending
}

// cardCase 是一张随机卡的构造：在 Frame 上按 spec 派生，relax 非 nil 时再松弛这些工序。
type cardCase struct {
	spec  model.CardSpec
	relax []uint32
}

// build 在 frame 上按构造派生这张卡。
func (k cardCase) build(frame *model.Frame) model.CardEnv {
	c := frame.Card(k.spec)
	if k.relax != nil {
		c = c.Relax(k.relax)
	}
	return c
}

// randomCards 是一帧上的几张卡：硬底卡；有原安排可行的底盘候选时，保留可行集的卡（全部候选释放个体不可行候选 FillIssues 的闭包，
// 满足 CardSpec 的前置契约）与它在随机切点上的卡（释放原开工不早于某个可行候选原开工的候选及其闭包，口径同 B 卡切点，非空才建）；
// AutoAssign 时一张松弛了几道双预设工序的卡。
func randomCards(r *splitMix, frame *model.Frame) []cardCase {
	cases := []cardCase{{}}
	req := frame.Request()
	all := make([]uint32, len(req.SolveFills))
	for k := range all {
		all[k] = uint32(k)
	}
	if feasible := frame.AssessFills(all).Retained; len(feasible) > 0 {
		cases = append(cases, cardCase{spec: model.CardSpec{Fills: feasible}})
		cut := req.SolveFills[feasible[r.below(len(feasible))]].StartUs
		var roots []uint32
		for _, k := range feasible {
			if req.SolveFills[k].StartUs >= cut {
				roots = append(roots, k)
			}
		}
		if kept := frame.ReleaseFills(feasible, roots); len(kept) > 0 {
			cases = append(cases, cardCase{spec: model.CardSpec{Fills: kept}})
		}
	}
	if req.AutoAssign {
		hard := frame.Card(model.CardSpec{})
		var relax []uint32
		for _, op := range hard.Pending() {
			if machine, operator := hard.OpResources(int(op)); machine != model.NoResource && operator != model.NoResource && r.chance(2) {
				relax = append(relax, op)
			}
		}
		if len(relax) > 0 {
			cases = append(cases, cardCase{relax: relax})
		}
	}
	return cases
}

// randomDecision 是卡 c 上的一次随机决策：按卡的有效派工模式规范化的配置构造（活动分件图强制 SGS；批次序取 SLACK、k 为 0、不带图
// 优先秩），SGS + ATC 的 k 随机；可带显式批次序（本卡可移动批次的随机排列）；可按工艺图就绪派工的卡上 SGS 可带图优先秩；AutoAssign
// 时可把没有双侧预设的待排自制工序钉在它的一条候选配对上。
func randomDecision(r *splitMix, c *model.CardEnv) Decision {
	req := c.Request()
	mode := req.DispatchMode
	if c.PieceGraph() {
		mode = wire.SolveDispatchSgs
	}
	d := decisionFor(req, mode)
	if d.Rule == wire.SolveRuleAtc {
		d.AtcKNum, d.AtcKDen = uint32(1+r.below(5)), uint32(1+r.below(3))
	}
	if r.chance(4) {
		movable := c.MovableBatches()
		d.BatchOrder = make([]uint32, len(movable))
		for i, k := range r.perm(len(movable)) {
			d.BatchOrder[i] = movable[k]
		}
	}
	if d.Mode == wire.SolveDispatchSgs && c.GraphMode() && r.chance(2) {
		d.GraphRanks = make([]uint32, c.OpCount())
		for i := range d.GraphRanks {
			d.GraphRanks[i] = uint32(r.below(3))
		}
	}
	if req.AutoAssign && r.chance(2) {
		pending := pendingRows(c)
		for i := range c.OpCount() {
			if !pending[i] || req.SolveOps[i].External || !r.chance(2) {
				continue
			}
			if machine, operator := c.OpResources(i); machine != model.NoResource && operator != model.NoResource {
				continue
			}
			cands := c.Candidates(i)
			mc := cands[r.below(len(cands))]
			d.Pins = append(d.Pins, Pin{Op: uint32(i), Machine: mc.Machine, Operator: mc.Operators[r.below(len(mc.Operators))].Operator})
		}
	}
	return d
}

// checkOutcome 核一趟解码的性质：每道本卡待排工序恰好出结果或记一条本身的失败，其余工序都不出现；自制结果的配对是钉选的那一对、
// 双预设或候选之一，按所选人员的日历恰好推完工时，不早于放行下界；外协结果不占资源，单道外协与建组块的合并外协组首个成员（组里没有
// 本卡固定安排、按派工顺序先到）不早于放行下界、恰好推完自身周期或组周期；全部结果不越窗口与固定后道闭截止；正长自制结果在设备与
// 人员上互不重叠，也不碰固定安排占用、正长范围外占用与停机；图就绪派工时结果不早于全部派工前道完工，否则不早于批次进度（沿用组块的
// 合并外协组成员只要求前道已排出）；顺序冲突明细都指向固定安排；指标与评分范围按明细独立重算一致。
func checkOutcome(t *testing.T, req *wire.SolveRequest, c *model.CardEnv, dec *Decision, out Outcome) {
	t.Helper()
	ops := req.SolveOps
	n, nb := len(ops), len(req.SolveBatches)
	fail := func(format string, args ...any) {
		t.Helper()
		t.Fatalf("请求 %+v\n决策 %+v\n结果 %+v\n%s", *req, *dec, out, fmt.Sprintf(format, args...))
	}
	graph := dec.Mode == wire.SolveDispatchSgs && (c.PieceGraph() || dec.GraphRanks != nil)
	pending := pendingRows(c)
	pin := make([]int, n)
	for i := range pin {
		pin[i] = -1
	}
	for k, p := range dec.Pins {
		pin[p.Op] = k
	}
	done, endOf := make([]bool, n), make([]int64, n)
	type busy struct {
		resource       model.ResourceID
		startUs, endUs int64
		what           string
	}
	var occupied []busy
	addBusy := func(machine, operator model.ResourceID, startUs, endUs int64, what string) {
		for _, r := range [...]model.ResourceID{machine, operator} {
			if r != model.NoResource && startUs < endUs {
				occupied = append(occupied, busy{r, startUs, endUs, what})
			}
		}
	}
	for s, seed := range c.Seeds() {
		done[seed.OpIdx], endOf[seed.OpIdx] = true, seed.EndUs
		for _, o := range c.CardSeedOccupancies(s) {
			addBusy(o.Machine, o.Operator, o.StartUs, o.EndUs, "固定安排")
		}
	}
	for j := range req.SolveOutside {
		machine, operator := c.OutsideResources(j)
		addBusy(machine, operator, req.SolveOutside[j].StartUs, req.SolveOutside[j].EndUs, "范围外")
	}
	for _, d := range req.Downtimes {
		addBusy(model.ResourceID(d.MachineIdx), model.NoResource, d.StartUs, d.EndUs, "停机")
	}
	progress := make([]int64, nb)
	for b, batch := range req.SolveBatches {
		progress[b] = batch.BaseUs
	}
	nextIdx := make([]int, nb)
	settled := make([]int, n)
	for _, r := range out.Results {
		i := int(r.OpIdx)
		op := ops[i]
		if !pending[i] {
			fail("非待排工序 %d 出现在结果里", i)
		}
		settled[i]++
		finishBy, bounded := c.FinishBy(i)
		if r.StartUs > r.EndUs || r.EndUs > req.WindowEndExclUs || r.StartUs >= req.WindowEndExclUs || bounded && r.EndUs > finishBy {
			fail("结果 %+v 越界", r)
		}
		if graph {
			for _, p := range c.DispatchPreds(i) {
				if !done[p] || endOf[p] > r.StartUs {
					fail("结果 %+v 早于派工前道 %d", r, p)
				}
			}
		} else {
			if r.StartUs < progress[op.BatchIdx] {
				fail("结果 %+v 早于批次进度 %d", r, progress[op.BatchIdx])
			}
			pendingBatch := c.PendingOps(op.BatchIdx)
			next := nextIdx[op.BatchIdx] + 1
			nextIdx[op.BatchIdx] = next
			sameMovableGroup := op.HasExtGroup && c.IsMovableExtGroup(op.ExtGroupIdx) &&
				next < len(pendingBatch) && ops[pendingBatch[next]].HasExtGroup &&
				ops[pendingBatch[next]].ExtGroupIdx == op.ExtGroupIdx
			if !sameMovableGroup {
				progress[op.BatchIdx] = max(progress[op.BatchIdx], r.EndUs)
			}
		}
		done[i], endOf[i] = true, r.EndUs
		machine, operator := c.ResultResources(r)
		if op.External {
			workUs := op.WorkUs
			if op.HasExtGroup {
				workUs = req.SolveExtGroups[op.ExtGroupIdx].TotalUs
			}
			if machine != model.NoResource || operator != model.NoResource ||
				r.EndUs-r.StartUs != workUs || r.StartUs < c.ReleaseUs(i) {
				fail("外协结果 %+v", r)
			}
			continue
		}
		presetMachine, presetOperator := c.OpResources(i)
		switch {
		case machine == model.NoResource || operator == model.NoResource:
			fail("自制结果缺资源 %+v", r)
		case pin[i] >= 0:
			if p := dec.Pins[pin[i]]; machine != p.Machine || operator != p.Operator {
				fail("钉选工序的结果 %+v 不在钉定的配对上", r)
			}
		case presetMachine != model.NoResource && presetOperator != model.NoResource:
			if machine != presetMachine || operator != presetOperator {
				fail("双预设工序的结果 %+v 不在预设上", r)
			}
		case !slices.ContainsFunc(c.Candidates(i), func(mc model.MachineCandidate) bool {
			return mc.Machine == machine && slices.ContainsFunc(mc.Operators, func(o model.RankedOperator) bool { return o.Operator == operator })
		}):
			fail("结果 %+v 的配对不是候选", r)
		}
		urgent := req.SolveBatches[op.BatchIdx].Priority != wire.SolvePriorityNormal
		if r.StartUs < c.ReleaseUs(i) || c.DurationVerdict(operator, urgent, r.StartUs, r.EndUs, op.WorkUs) != wire.DurMatches {
			fail("结果 %+v 不是从放行下界后按日历推 %d 工时", r, op.WorkUs)
		}
		if r.StartUs < r.EndUs {
			for _, b := range occupied {
				if b.resource == machine && b.startUs < r.EndUs && r.StartUs < b.endUs {
					fail("结果 %+v 与机台%s %+v 重叠", r, b.what, b)
				}
			}
			type ev struct {
				at    int64
				delta int
			}
			var evs []ev
			for _, b := range occupied {
				if b.resource == operator && b.startUs < r.EndUs && r.StartUs < b.endUs {
					evs = append(evs, ev{max(b.startUs, r.StartUs), 1}, ev{min(b.endUs, r.EndUs), -1})
				}
			}
			slices.SortFunc(evs, func(a, b ev) int { return cmp.Compare(a.at, b.at) })
			cur, cap := 0, int(c.Capacity(operator))
			for idx := 0; idx < len(evs); {
				t0 := evs[idx].at
				for idx < len(evs) && evs[idx].at == t0 {
					cur += evs[idx].delta
					idx++
				}
				if idx < len(evs) && cur >= cap {
					fail("结果 %+v 在人员 %d（K=%d）上超容：并发 %d", r, operator, cap, cur+1)
				}
			}
		}
		addBusy(machine, operator, r.StartUs, r.EndUs, "结果")
	}
	evidence := make([]bool, nb)
	failed, conflicts := uint32(len(c.PreExclusions())), uint32(0)
	for _, p := range c.PreExclusions() {
		evidence[ops[p.OpIdx].BatchIdx] = true
	}
	for _, f := range out.Failures {
		evidence[ops[f.OpIdx].BatchIdx] = true
		if f.Code == wire.SolveFailGraphFixedSuccessorOrderConflict {
			conflicts += f.ConflictCount
			continue
		}
		if !pending[f.OpIdx] {
			fail("非待排工序 %d 记了失败", f.OpIdx)
		}
		settled[f.OpIdx]++
		failed++
	}
	for _, x := range out.Conflicts {
		if !c.IsSeed(int(x.FixedOpIdx)) {
			fail("顺序冲突明细 %+v 不是固定安排", x)
		}
	}
	for i := range ops {
		if pending[i] && settled[i] != 1 {
			fail("待排工序 %d 的结果与失败共 %d 条", i, settled[i])
		}
	}
	if conflicts != uint32(len(out.Conflicts)) {
		fail("冲突计数 %d，明细 %d 条", conflicts, len(out.Conflicts))
	}
	checkMetrics(t, req, c, out, done, evidence, failed, fail)
}

// checkMetrics 按明细独立重算指标与评分范围：批次完工当且仅当有期望工序（本卡解码目标与固定安排）且没有失败证据（每道待排工序都
// 已核过恰有一条结果或失败）；批次完工取其固定安排与结果的最晚完工。
func checkMetrics(t *testing.T, req *wire.SolveRequest, c *model.CardEnv, out Outcome, done, evidence []bool, failed uint32,
	fail func(format string, args ...any)) {
	t.Helper()
	ops := req.SolveOps
	nb := len(req.SolveBatches)
	expected, scheduled := make([]int, nb), make([]int, nb)
	finish := make([]int64, nb)
	var minStart, maxEnd int64
	seen := false
	observe := func(op uint32, startUs, endUs int64) {
		b := ops[op].BatchIdx
		if scheduled[b] == 0 || endUs > finish[b] {
			finish[b] = endUs
		}
		scheduled[b]++
		if !seen || startUs < minStart {
			minStart = startUs
		}
		if !seen || endUs > maxEnd {
			maxEnd = endUs
		}
		seen = true
	}
	for b := range nb {
		expected[b] = len(c.Expected(uint32(b)))
	}
	for _, s := range c.Seeds() {
		expected[ops[s.OpIdx].BatchIdx]++
		observe(s.OpIdx, s.StartUs, s.EndUs)
	}
	for _, r := range out.Results {
		observe(r.OpIdx, r.StartUs, r.EndUs)
	}
	weight := map[wire.SolvePriority]uint64{wire.SolvePriorityCritical: 3, wire.SolvePriorityUrgent: 2, wire.SolvePriorityNormal: 1}
	want := Metrics{FailedOps: failed, MakespanUs: maxEnd - minStart, ChangeoverCount: changeoversFromDetails(c, out.Results, done)}
	var complete []uint32
	explained := true
	for b, batch := range req.SolveBatches {
		if scheduled[b] == 0 {
			want.UnscheduledBatches++
		}
		if expected[b] == 0 || evidence[b] {
			explained = explained && evidence[b]
			continue
		}
		complete = append(complete, uint32(b))
		if dueExcl, known := model.DueExclusive(batch.HasDueDay, batch.DueDay); known && finish[b] >= dueExcl {
			late := uint64(finish[b] - dueExcl)
			want.OverdueCount++
			want.TotalTardiness = want.TotalTardiness.Add(num.U128{Lo: late})
			want.WeightedTardiness = want.WeightedTardiness.Add(num.U128{Lo: late * weight[batch.Priority]})
		}
	}
	want.CompletedBatches = uint32(len(complete))
	switch {
	case len(complete) == nb:
		want.CompletionKind = wire.SolveComplete
	case explained:
		want.CompletionKind = wire.SolvePartialKnown
	default:
		want.CompletionKind = wire.SolvePartialUnknown
	}
	if out.Metrics != want {
		fail("指标 %+v，按明细重算 %+v", out.Metrics, want)
	}
	var ops2 []uint32
	for i, ok := range done {
		if ok {
			ops2 = append(ops2, uint32(i))
		}
	}
	scope := Scope{ScheduledOps: ops2, CompleteBatches: complete, ComponentsKnown: want.CompletionKind != wire.SolvePartialUnknown,
		IsComplete: want.CompletionKind == wire.SolveComplete}
	if !reflect.DeepEqual(out.Scope, scope) {
		fail("评分范围 %+v，按明细重算 %+v", out.Scope, scope)
	}
}

// changeoversFromDetails 按明细独立重算换型数（朴素口径 changeoverRef）：各设备上的段是全部范围外占用（OpID 命中的工序已排出时
// 是结果段）、本卡固定安排的占用分段与本趟正长自制结果（都是结果段），再并入请求里该设备的纯换型背景。done 是已排出的工序（固定
// 安排与本趟结果）。
func changeoversFromDetails(c *model.CardEnv, results []wire.SolveResultRow, done []bool) uint32 {
	req := c.Request()
	ops := req.SolveOps
	nm := int(req.MachineCount)
	rows, isResult := make([][]typeEntry, nm), make([][]bool, nm)
	add := func(machine model.ResourceID, startUs, endUs, opID, typ int64, result bool) {
		rows[machine] = append(rows[machine], entry(startUs, endUs, opID, typ))
		isResult[machine] = append(isResult[machine], result)
	}
	for j, o := range req.SolveOutside {
		owner := c.OutsideOwner(j)
		add(model.ResourceID(o.MachineIdx), o.StartUs, o.EndUs, o.OpID, workType(o.HasWorkType, o.WorkTypeIdx), owner >= 0 && done[owner])
	}
	for s, seed := range c.Seeds() {
		op := ops[seed.OpIdx]
		for _, occ := range c.CardSeedOccupancies(s) {
			add(occ.Machine, occ.StartUs, occ.EndUs, op.OpID, workType(op.HasWorkType, op.WorkTypeIdx), true)
		}
	}
	for _, r := range results {
		if op := ops[r.OpIdx]; !op.External && r.StartUs < r.EndUs {
			add(model.ResourceID(r.MachineIdx), r.StartUs, r.EndUs, op.OpID, workType(op.HasWorkType, op.WorkTypeIdx), true)
		}
	}
	bg := make([][]wire.SolveChangeoverBgRow, nm)
	for _, b := range req.SolveChangeoverBg {
		bg[b.MachineIdx] = append(bg[b.MachineIdx], b)
	}
	total := uint32(0)
	for m := range nm {
		total += changeoverRef(rows[m], isResult[m], bg[m])
	}
	return total
}

// propertyCoverage 是性质测试的覆盖面计数。
type propertyCoverage struct {
	batchOrder, linearSgs, pieceGraph, rankedGraph, autoFilled, pinned, failures, graphBlocked, preExcluded int
	segmentedSeeds, sharedGroups, fillCards, relaxedCards, internalResults, changeovers                     int
}

// TestDecodeProperties：固定种子的随机请求在每张卡上按几次随机决策逐趟核解码性质，并核同一 (卡, 决策) 两次解码完全相同、宿主前道
// 顺序打乱后结果不变。覆盖面计数保证批次序、线性 SGS、分件图与带秩图四种派工路径、自动派工选槽与钉选直放（分开计）的合格结果、
// 图阻塞、求解前隔离、种子分段、多成员同窗的合并外协组、保留底盘卡、松弛卡与非零换型都真正出现过。
func TestDecodeProperties(t *testing.T) {
	r := splitMix{state: 20261216}
	var cov propertyCoverage
	for range 600 {
		req := randomRequest(&r)
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("随机请求被拒 %+v：%+v", rejection, req)
		}
		shuffledReq := reversedPreds(req)
		shuffled, _, _ := model.AdmitFrame(&shuffledReq)
		for _, s := range req.SolveSeeds {
			if s.SegCount > 0 {
				cov.segmentedSeeds++
			}
		}
		for _, cc := range randomCards(&r, &frame) {
			card := cc.build(&frame)
			switch {
			case len(cc.spec.Fills) > 0:
				cov.fillCards++
			case cc.relax != nil:
				cov.relaxedCards++
			}
			if len(card.PreExclusions()) > 0 {
				cov.preExcluded++
			}
			ws := NewWorkspace(&card)
			for range 3 {
				dec := randomDecision(&r, &card)
				out := Decode(&card, &dec, &ws)
				checkOutcome(t, &req, &card, &dec, out)
				if again := decodeOnce(&card, dec); !reflect.DeepEqual(out, again) {
					t.Fatalf("同一 (卡, 决策) 两次解码不同：%+v\n决策 %+v", req, dec)
				}
				other := cc.build(&shuffled)
				if got := decodeOnce(&other, dec); !reflect.DeepEqual(out, got) {
					t.Fatalf("前道顺序改变了结果：%+v\n决策 %+v", req, dec)
				}
				cov.observe(&req, &card, &dec, out)
			}
		}
	}
	t.Logf("覆盖 %+v", cov)
	if cov.batchOrder < 200 || cov.linearSgs < 200 || cov.pieceGraph < 100 || cov.rankedGraph < 50 || cov.autoFilled < 300 ||
		cov.pinned < 100 || cov.failures < 200 || cov.graphBlocked < 10 || cov.preExcluded < 30 || cov.segmentedSeeds < 30 ||
		cov.sharedGroups < 50 || cov.fillCards < 50 || cov.relaxedCards < 50 || cov.internalResults < 1000 || cov.changeovers < 300 {
		t.Fatalf("覆盖不足：%+v", cov)
	}
}

// observe 记一趟解码的覆盖面。
func (cov *propertyCoverage) observe(req *wire.SolveRequest, c *model.CardEnv, dec *Decision, out Outcome) {
	switch {
	case dec.Mode == wire.SolveDispatchBatchOrder:
		cov.batchOrder++
	case dec.GraphRanks != nil:
		cov.rankedGraph++
	case c.PieceGraph():
		cov.pieceGraph++
	default:
		cov.linearSgs++
	}
	if len(out.Failures) > 0 {
		cov.failures++
	}
	if out.Metrics.ChangeoverCount > 0 {
		cov.changeovers++
	}
	if slices.ContainsFunc(out.Failures, func(f wire.SolveFailureRow) bool { return f.Code == wire.SolveFailGraphBlockedAfterFailure }) {
		cov.graphBlocked++
	}
	for _, row := range out.Results {
		if !row.HasMachine {
			continue
		}
		cov.internalResults++
		machine, operator := c.OpResources(int(row.OpIdx))
		switch {
		case slices.ContainsFunc(dec.Pins, func(p Pin) bool { return p.Op == row.OpIdx }):
			cov.pinned++
		case machine == model.NoResource || operator == model.NoResource:
			cov.autoFilled++
		}
	}
	cov.sharedGroups += sharedGroupWindows(req, c, out)
}

// reversedPreds 是把每道工序的宿主前道顺序倒过来的同一请求。
func reversedPreds(req wire.SolveRequest) wire.SolveRequest {
	req.SolvePreds = slices.Clone(req.SolvePreds)
	lo := 0
	for _, op := range req.SolveOps {
		slices.Reverse(req.SolvePreds[lo : lo+int(op.PredCount)])
		lo += int(op.PredCount)
	}
	return req
}

// sharedGroupWindows 核合并外协组排出的全部成员（本卡固定安排与本趟结果）同窗，覆盖计数只认至少两名成员新排出的可移动合并外协组。
func sharedGroupWindows(req *wire.SolveRequest, c *model.CardEnv, out Outcome) int {
	type window struct {
		members        int
		startUs, endUs int64
		same           bool
	}
	groups := make([]window, len(req.SolveExtGroups))
	add := func(op uint32, startUs, endUs int64) {
		row := req.SolveOps[op]
		if !row.HasExtGroup {
			return
		}
		g := &groups[row.ExtGroupIdx]
		if g.members == 0 {
			g.startUs, g.endUs, g.same = startUs, endUs, true
		}
		g.members++
		g.same = g.same && g.startUs == startUs && g.endUs == endUs
	}
	for _, s := range c.Seeds() {
		add(s.OpIdx, s.StartUs, s.EndUs)
	}
	for _, r := range out.Results {
		add(r.OpIdx, r.StartUs, r.EndUs)
	}
	shared := 0
	for k, g := range groups {
		if !g.same && g.members > 0 {
			panic(fmt.Sprintf("请求 %+v\n结果 %+v\n合并外协组 %d 的成员不同窗", *req, out, k))
		}
		if g.members >= 2 && c.IsMovableExtGroup(uint32(k)) {
			shared++
		}
	}
	return shared
}

// TestWorkspaceReuseIsStateless：同一 Workspace 在一帧的几张卡上交替解码不同决策，每趟结果与新建 Workspace 的解码完全相同（复位
// 不留上一趟的状态）。
func TestWorkspaceReuseIsStateless(t *testing.T) {
	r := splitMix{state: 314159}
	type trial struct {
		card *model.CardEnv
		dec  Decision
		want Outcome
	}
	for range 300 {
		req := randomRequest(&r)
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("随机请求被拒 %+v：%+v", rejection, req)
		}
		var cards []model.CardEnv
		for _, cc := range randomCards(&r, &frame) {
			cards = append(cards, cc.build(&frame))
		}
		var trials []trial
		for k := range cards {
			for range 2 {
				dec := randomDecision(&r, &cards[k])
				trials = append(trials, trial{card: &cards[k], dec: dec, want: decodeOnce(&cards[k], dec)})
			}
		}
		ws := NewWorkspace(&cards[0])
		for range 3 {
			for _, k := range r.perm(len(trials)) {
				tr := &trials[k]
				if got := Decode(tr.card, &tr.dec, &ws); !reflect.DeepEqual(got, tr.want) {
					t.Fatalf("复用 Workspace 的解码与新建的不同：%+v\n决策 %+v\n复用 %+v\n新建 %+v", req, tr.dec, got, tr.want)
				}
			}
		}
	}
}

// TestConcurrentDecodeSharesCard：同一张卡由多个 goroutine 各用自己的 Workspace 并发解码，每趟结果与串行解码完全相同（配合 -race）。
func TestConcurrentDecodeSharesCard(t *testing.T) {
	r := splitMix{state: 99}
	for range 20 {
		req := randomRequest(&r)
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("随机请求被拒 %+v", rejection)
		}
		card := frame.Card(model.CardSpec{})
		decs := make([]Decision, 4)
		wants := make([]Outcome, len(decs))
		for k := range decs {
			decs[k] = randomDecision(&r, &card)
			wants[k] = decodeOnce(&card, decs[k])
		}
		var wg sync.WaitGroup
		got := make([][]Outcome, 8)
		for g := range got {
			wg.Add(1)
			go func() {
				defer wg.Done()
				ws := NewWorkspace(&card)
				for k := range decs {
					got[g] = append(got[g], Decode(&card, &decs[k], &ws))
				}
			}()
		}
		wg.Wait()
		for g := range got {
			if !reflect.DeepEqual(got[g], wants) {
				t.Fatalf("goroutine %d 的结果与串行解码不同", g)
			}
		}
	}
}

// TestPickCandidateIsGlobalMinimum：逐轮核 SGS 选中的候选就是全部候选里派键最小者（有图优先秩时按秩分层只评到首个有不受罚候选的
// 层）；首秩层全部受罚、改派更大秩层的可行候选的轮次要充分出现。
func TestPickCandidateIsGlobalMinimum(t *testing.T) {
	r := splitMix{state: 271828}
	rounds, ranked, fallbacks := 0, 0, 0
	for range 1500 {
		req := randomRequest(&r)
		if req.DispatchMode != wire.SolveDispatchSgs {
			continue
		}
		frame, rejection, ok := model.AdmitFrame(&req)
		if !ok {
			t.Fatalf("随机请求被拒 %+v", rejection)
		}
		card := frame.Card(model.CardSpec{})
		dec := randomDecision(&r, &card)
		d := newDecoder(&card)
		d.reset(&card, &dec)
		d.inject()
		d.initReady()
		for len(d.ready) > 0 {
			got := d.pickCandidate()
			var best candidate
			found := false
			minRank := ^uint32(0)
			for _, op := range d.ready {
				c := d.scoreCandidate(op)
				if !found || d.compareKeys(&c.key, &best.key) == -1 {
					best, found = c, true
				}
				minRank = min(minRank, c.key.graphRank)
			}
			if d.compareKeys(&got.key, &best.key) != 0 {
				t.Fatalf("请求 %+v\n选中 %+v，全局最优 %+v", req, got.key, best.key)
			}
			rounds++
			if d.ranked {
				ranked++
				if !got.key.penalty && got.key.graphRank > minRank {
					fallbacks++
				}
			}
			d.dispatch(got)
		}
	}
	t.Logf("轮次 %d，带图优先秩 %d，首秩层全罚改派 %d", rounds, ranked, fallbacks)
	if rounds < 2000 || ranked < 300 || fallbacks < 20 {
		t.Fatalf("覆盖不足：轮次 %d，带图优先秩 %d，首秩层全罚改派 %d", rounds, ranked, fallbacks)
	}
}
