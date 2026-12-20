package search

import (
	"runtime"
	"slices"
	"sync"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// proposal 是改进算子给出的一个候选决策：hasProfile/profile 是产出它的工艺图就绪档案（只作来源元数据，不进去重键）。
type proposal struct {
	dec        decode.Decision
	hasProfile bool
	profile    uint16
}

// explorer 是一张卡上 improve 搜索的状态：卡内档案、初始构造解（档案为空时的父解）、已解码决策去重表、各并发槽解码缓冲、
// 改进算子与阶段顺序、各方向状态、档案停滞阈值与最后一次被拒解码。贪心只用档案与 last。
type explorer struct {
	ar       archive
	base     entry
	seen     map[string]bool
	pool     []decode.Workspace
	o        ops
	stages   []improveStage
	dirs     [dirCount]dirSearch
	patience uint32
	last     attempt
}

// dirSearch 是一个方向的搜索状态：配额与已用、所在阶段、连续未换解计数（本阶段内与跨阶段）、连续空跑次数、迭代贪心独立代号
// （igGen > 0 即已访迭代贪心）与持久退火轨迹（igCur / igAnchorSeq / igIdleSince），以及结束、停滞、曾经严格改进三个标志。
type dirSearch struct {
	quota, used             uint32
	stage                   int
	idle, idleStage         uint32
	dry                     int
	igGen                   uint32
	igCur                   entry
	igAnchorSeq             uint32
	igIdleSince             uint32
	done, stagnated, gained bool
}

// workspaces 给卡 card 建并发解码槽：槽数取 GOMAXPROCS（不超过一代的槽数）。槽只是可复用缓冲，解码结果只由 (卡, 决策) 决定。
func workspaces(card *model.CardEnv) []decode.Workspace {
	pool := make([]decode.Workspace, min(runtime.GOMAXPROCS(0), genSlots))
	for k := range pool {
		pool[k] = decode.NewWorkspace(card)
	}
	return pool
}

// decodeAll 并发解码一代候选：w 个工作协程各占一槽从 jobs 动态领取下标，结果按候选下标落位，与槽数和调度无关。
func decodeAll(card *model.CardEnv, pool []decode.Workspace, props []proposal, stage wire.SolveStage, dir wire.SolveObjective) []attempt {
	out := make([]attempt, len(props))
	jobs := make(chan int, len(props))
	for i := range len(props) {
		jobs <- i
	}
	close(jobs)
	w := min(len(pool), len(props))
	var wg sync.WaitGroup
	for k := range w {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range jobs {
				out[i] = attemptOn(card, &pool[k], props[i], stage, dir)
			}
		}()
	}
	wg.Wait()
	return out
}

// decisionKey 是决策 d 在卡 card 上的去重键：逐项编码解码读取的输入。排序策略、权重与批次覆盖只经 decode.BatchSequence 进入解码，
// 键里只放它给出的批次次序，于是显式覆盖与按策略排出同一次序的决策同键。批次序决策的规则、k 与图优先秩由各产出方规范成
// SLACK、0、nil，照常进键。
func decisionKey(card *model.CardEnv, d *decode.Decision) string {
	b := []byte{byte(d.Mode), byte(d.Rule)}
	b = appendU32(b, d.AtcKNum)
	b = appendU32(b, d.AtcKDen)
	b = appendList(b, decode.BatchSequence(card, d))
	b = appendList(b, d.GraphRanks)
	b = appendU32(b, uint32(len(d.Pins)))
	for _, p := range d.Pins {
		b = appendU32(b, p.Op)
		b = appendU32(b, uint32(p.Machine))
		b = appendU32(b, uint32(p.Operator))
	}
	return string(b)
}

// appendList 写一段带长度前缀的 uint32 序列。
func appendList(b []byte, xs []uint32) []byte {
	b = appendU32(b, uint32(len(xs)))
	for _, x := range xs {
		b = appendU32(b, x)
	}
	return b
}

// gather 是一代候选的收集（只在协调 goroutine 里推进）：算子的确定性源逐条交出候选、随机源逐次尝试，每条经 ops.offer 按去重键在
// 全卡去重表 seen 里认同一决策——已有的计一次同决策复用（reused，不耗预算），首次出现的登记进 seen 并收进 props，至多 n 条。源的
// 游标不论候选是否新鲜都推进，所以一页撞满 seen 不会让后面未见的候选被跳过。
type gather struct {
	seen   map[string]bool
	n      int
	props  []proposal
	reused uint32
}

// full 是本代已收满 n 条新鲜候选。
func (g *gather) full() bool { return len(g.props) == g.n }

// offer 收一条已物化的候选：已在全卡去重表 seen 里就计一次复用，首次出现才登记并收进本代。
func (o *ops) offer(g *gather, p proposal) {
	k := decisionKey(&o.card, &p.dec)
	if g.seen[k] {
		g.reused++
		return
	}
	g.seen[k] = true
	g.props = append(g.props, p)
}

// record 提交一次解码，返回方向 d 的卡内档案是否换解、是否同范围严格改进。
func (x *explorer) record(s *solver, a attempt, d int) (entry, bool, bool) {
	e := s.commit(a)
	if e.a.rejected {
		x.last = e.a
		return e, false, false
	}
	changed, improved := x.ar.add(&e)
	return e, changed[d], improved[d]
}

// construct 是配置的单趟构造（主方向的第一个解码）。
func (x *explorer) construct(s *solver, card *model.CardEnv, ws *decode.Workspace, base decode.Decision) entry {
	e, _, _ := x.record(s, attemptOn(card, ws, proposal{dec: base}, wire.SolveStageConstruct, s.targets[0]), 0)
	s.progress()
	return e
}

// firstVisitReserve 是一方向在首次访问迭代贪心前，为下游未访阶段预留的解码槽数：
// Profiles 有图留 16（4 GraphReady + 4 Repair + 8 IG）、无图留 12（4 Repair + 8 IG）；
// GraphReady 留 12；Repair 留 8；IteratedGreedy 留 0。
func firstVisitReserve(stage improveStage, hasGraph, igVisited bool) uint32 {
	if igVisited {
		return 0
	}
	var resv uint32
	switch stage {
	case improveProfiles:
		if hasGraph {
			resv = 16
		} else {
			resv = 12
		}
	case improveGraphReady:
		resv = 12
	case improveRepair:
		resv = 8
	case improveIteratedGreedy:
		resv = 0
	}
	return resv
}

// advanceStage 推进方向 ds 到下一阶段并清零本阶段连续未换解计数：
// Profiles → 下标 +1（有图进 GraphReady，无图进 Repair）；GraphReady → Repair；Repair ↔ IteratedGreedy。
func (ds *dirSearch) advanceStage(stage improveStage, repIdx, igIdx int) {
	ds.idleStage = 0
	switch stage {
	case improveProfiles:
		ds.stage++
	case improveGraphReady:
		ds.stage = repIdx
	case improveRepair:
		ds.stage = igIdx
	case improveIteratedGreedy:
		ds.stage = repIdx
	}
}

// improve 是一张卡上的四阶段 improve 搜索（Profiles → [GraphReady] → Repair ↔ IteratedGreedy）：先做配置构造，再一代一代地选方向、
// 按首访预留算本代槽数、收集候选、并发解码、按槽序提交，直到没有可走的方向。本卡没有待排工序时只做构造就以搜索穷尽结束。
func (s *solver) improve(card *model.CardEnv, base decode.Decision) explorer {
	dp := depthOf(s.frame.Request().SearchDepthTier)
	q := quotas(dp.budget)
	for d := range dirCount {
		s.led.dirs[d].allotted += q[d]
	}
	if !card.HasPending() {
		var x explorer
		ws := decode.NewWorkspace(card)
		x.construct(s, card, &ws, base)
		s.stop = wire.SolveStopSearchExhausted
		return x
	}
	x := explorer{seen: map[string]bool{decisionKey(card, &base): true}, pool: workspaces(card), o: newOps(card, base), patience: dp.patience}
	x.stages = x.o.stages()
	for d := range dirCount {
		x.dirs[d].quota = q[d]
	}
	x.base = x.construct(s, card, &x.pool[0], base)
	x.dirs[0].used = 1
	for {
		d, ok := x.pick()
		if !ok {
			break
		}
		s.generation(card, &x, d)
	}
	for d := range dirCount {
		s.led.dirs[d].paused = x.dirs[d].paused(d)
	}
	s.stop = x.stopReason()
	return x
}

// generation 是方向 d 的一代：若剩余配额不超过首访预留线则直接推进到下一阶段；否则收集至多 min(genSlots, rem-resv) 个新鲜候选，
// 进迭代贪心前即递增 igGen（igGen > 0 唯一表示已访迭代贪心），空批仅更新 dry，非空批清零 dry 并提交解码与本方向未换解/严格改进统计
// （跨方向换解只刷新档案，不污染本方向 idle/gained/PausedNoGain）；两条路径汇合后统一判定配额耗尽、停滞（igGen > 0 && idle >= patience）
// 与循环双空批（dry >= 2），未结束再推进阶段。
func (s *solver) generation(card *model.CardEnv, x *explorer, d int) {
	ds := &x.dirs[d]
	hasGraph := len(x.o.graph.ranks) > 0
	repIdx := slices.Index(x.stages, improveRepair)
	igIdx := slices.Index(x.stages, improveIteratedGreedy)
	stage, dir := x.stages[ds.stage], s.targets[d]

	rem := ds.quota - ds.used
	resv := firstVisitReserve(stage, hasGraph, ds.igGen > 0)
	if rem <= resv {
		ds.advanceStage(stage, repIdx, igIdx)
		return
	}
	slots := int(min(genSlots, rem-resv))

	parent := x.base
	if e, ok := x.ar.selected(d); ok {
		if stage == improveIteratedGreedy {
			// igAnchorSeq 初值为 0，与任意已提交解的 seq >= 1 不等，首次进入自然锚定。
			if e.a.seq != ds.igAnchorSeq || ds.igIdleSince >= x.patience/2 {
				ds.igCur = e
				ds.igAnchorSeq = e.a.seq
				ds.igIdleSince = 0
			}
			parent = ds.igCur
		} else {
			parent = e
		}
	}

	stCode := stage.solveStage()
	var rProp, rAcc rng
	if stage == improveIteratedGreedy {
		rProp, rAcc = igRngs(dir, ds.igGen)
		ds.igGen++
	}

	t := temperature(ds.quota, ds.used)
	g := gather{seen: x.seen, n: slots}
	x.o.propose(stage, dir, &parent.a, &rProp, &g)
	s.led.reused += g.reused

	empty := len(g.props) == 0
	if empty {
		if stage == improveRepair || stage == improveIteratedGreedy {
			ds.dry++
		}
	} else {
		ds.dry = 0
		curIG := parent
		for _, a := range decodeAll(card, x.pool, g.props, stCode, dir) {
			e, changed, gain := x.record(s, a, d)
			ds.tally(changed, gain)
			if stage == improveIteratedGreedy {
				if changed {
					curIG = e
					ds.igAnchorSeq = e.a.seq
					ds.igIdleSince = 0
				} else {
					ds.igIdleSince++
					if !e.a.rejected && x.o.anneal(dir, e.scores[d], curIG.scores[d], &rAcc, t) {
						curIG = e
					}
				}
			}
		}
		if stage == improveIteratedGreedy {
			ds.igCur = curIG
		}
		s.progress()
	}

	if ds.used == ds.quota {
		ds.done = true
		return
	}
	if ds.igGen > 0 && ds.idle >= x.patience {
		ds.done, ds.stagnated = true, true
		return
	}
	if ds.dry >= 2 {
		ds.done = true
		return
	}
	if empty {
		ds.advanceStage(stage, repIdx, igIdx)
		return
	}

	switch stage {
	case improveProfiles, improveGraphReady:
		if ds.idleStage >= x.patience/2 {
			ds.advanceStage(stage, repIdx, igIdx)
		}
	case improveRepair:
		ds.advanceStage(stage, repIdx, igIdx)
	case improveIteratedGreedy:
		arBest, hasAr := x.ar.selected(d)
		if hasAr && x.o.repairHasPending(dir, arBest.a.seq) || ds.idleStage >= x.patience/2 {
			ds.advanceStage(stage, repIdx, igIdx)
		}
	}
}

// temperature 是方向剩余配额占比的 Q32（1.0 = 1<<32），给算子的接受准则作退火温度。
func temperature(quota, used uint32) uint64 { return uint64(quota-used) << 32 / uint64(quota) }

// tally 记方向的一次解码。覆盖升层也刷新耐心，只有同范围严格改进才记入 gained。
func (ds *dirSearch) tally(prog, gain bool) {
	ds.used++
	if prog {
		ds.idle, ds.idleStage = 0, 0
		ds.gained = ds.gained || gain
	} else {
		ds.idle++
		ds.idleStage++
	}
}

// paused 是方向 d 结束时是否算停于无改进（PausedNoGain）：只对辅方向，停于连续未换解（达档案停滞阈值）且从未严格改进过。
func (ds *dirSearch) paused(d int) bool { return d != 0 && ds.stagnated && !ds.gained }

// pick 选下一代的方向：未结束、且（主方向，或卡内档案已有完整解）的方向里，已用/配额最小者，平局取目标序在前者。
func (x *explorer) pick() (int, bool) {
	best, found := 0, false
	for d := range dirCount {
		ds := &x.dirs[d]
		if ds.done || d != 0 && !(x.ar.ok && x.ar.best[0].a.out.Scope.IsComplete) {
			continue
		}
		if !found || ds.used*x.dirs[best].quota < x.dirs[best].used*ds.quota {
			best, found = d, true
		}
	}
	return best, found
}

// stopReason 是搜索结束的原因：各方向配额都用完是预算用尽；否则有方向停于连续未换解（达档案停滞阈值）是停滞；其余是搜索穷尽。
func (x *explorer) stopReason() wire.SolveStopReason {
	spent, stagnated := true, false
	for d := range dirCount {
		spent = spent && x.dirs[d].used == x.dirs[d].quota
		stagnated = stagnated || x.dirs[d].stagnated
	}
	switch {
	case spent:
		return wire.SolveStopBudgetExhausted
	case stagnated:
		return wire.SolveStopStagnated
	}
	return wire.SolveStopSearchExhausted
}
