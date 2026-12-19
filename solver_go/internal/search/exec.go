package search

import (
	"runtime"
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

// explorer 是一张卡上 improve 搜索的状态：卡内档案、已解码决策的去重表、各并发槽的解码缓冲、改进算子与阶段顺序、各方向状态、
// 代号（随机流的一维）、无改进早停阈值与最后一次被拒的解码。贪心只用档案与 last。
type explorer struct {
	ar       archive
	seen     map[string]bool
	pool     []decode.Workspace
	o        ops
	stages   []improveStage
	dirs     [dirCount]dirSearch
	gen      uint32
	patience uint32
	last     attempt
}

// dirSearch 是一个方向的搜索状态：配额与已用、当前解（阶段内经 accept 移动）、所在阶段与本次进入以来发出的解码数、连续无改进计数
// （本阶段内与跨阶段）、连续空跑的阶段次数，以及开始、结束、停于无改进、曾经改进四个标志。
type dirSearch struct {
	quota, used                      uint32
	cur                              entry
	stage                            int
	visit                            uint32
	idle, idleStage                  uint32
	dry                              int
	started, done, stagnated, gained bool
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

// gather 是一代候选的收集（只在协调 goroutine 里推进）：算子的确定性源逐条交出候选、随机源逐次尝试，每条经 ops.admit 按去重键在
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

// admit 认决策 d 在本卡上是否首次出现：已在 seen 里就计一次复用、返回假；否则登记并返回真，调用方随即把它物化收进 props。
func (o *ops) admit(g *gather, d *decode.Decision) bool {
	k := decisionKey(&o.card, d)
	if g.seen[k] {
		g.reused++
		return false
	}
	g.seen[k] = true
	return true
}

// offer 收一条已物化的候选（首次出现才进本代）。
func (o *ops) offer(g *gather, p proposal) {
	if o.admit(g, &p.dec) {
		g.props = append(g.props, p)
	}
}

// record 提交一次解码：编号记账；通过发布复核的进卡内档案，返回它是否让方向 d 严格改进；被拒的记为最后一次被拒。
func (x *explorer) record(s *solver, a attempt, d int) (entry, bool) {
	e := s.commit(a)
	if e.a.rejected {
		x.last = e.a
		return e, false
	}
	_, improved := x.ar.add(&e)
	return e, improved[d]
}

// construct 是配置的单趟构造（主方向的第一个解码）。
func (x *explorer) construct(s *solver, card *model.CardEnv, ws *decode.Workspace, base decode.Decision) entry {
	e, _ := x.record(s, attemptOn(card, ws, proposal{dec: base}, wire.SolveStageConstruct, s.targets[0]), 0)
	s.progress()
	return e
}

// improve 是一张卡上的 improve 搜索：先做配置构造，再一代一代地选方向、调算子收集候选、并发解码、按槽序提交，直到没有可走的方向。
// 三个方向按 quotas 分预算；辅方向在卡内档案有完整解之后才参与。本卡没有待排工序时任何决策都解码出同一份固定安排，只做构造就以搜
// 索穷尽结束。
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
	x.dirs[0].cur = x.construct(s, card, &x.pool[0], base)
	x.dirs[0].used = 1
	for {
		d, ok := x.pick()
		if !ok {
			break
		}
		s.generation(card, &x, d)
		s.progress()
	}
	for d := range dirCount {
		s.led.dirs[d].paused = x.dirs[d].paused(d)
	}
	s.stop = x.stopReason()
	return x
}

// generation 是方向 d 的一代：进入方向时取它的在任最优作当前解；算子按本代随机流收集至多 min(槽数, 剩余配额) 个新鲜候选，一个都
// 没有（本阶段在当前解上的确定性源已尽、随机尝试也全撞去重表）就让位给下一阶段；否则并发解码、按槽序提交，并对通过复核的候选
// 按槽序调 accept 决定当前解。
func (s *solver) generation(card *model.CardEnv, x *explorer, d int) {
	ds := &x.dirs[d]
	if !ds.started {
		ds.started = true
		x.enter(d)
	}
	stage, dir := x.stages[ds.stage], s.targets[d]
	r := newRng(stage.solveStage(), dir, x.gen)
	x.gen++
	t := temperature(ds.quota, ds.used)
	g := gather{seen: x.seen, n: ds.slots()}
	x.o.propose(stage, dir, &ds.cur.a, &r, &g)
	s.led.reused += g.reused
	if len(g.props) == 0 {
		x.yield(d)
		return
	}
	for _, a := range decodeAll(card, x.pool, g.props, stage.solveStage(), dir) {
		e, gain := x.record(s, a, d)
		ds.tally(gain)
		if !e.a.rejected && x.o.accept(stage, dir, e.scores[d], ds.cur.scores[d], &r, t) {
			ds.cur = e
		}
	}
	if ds.settle(x.patience) {
		x.yield(d)
	}
}

// temperature 是方向剩余配额占比的 Q32（1.0 = 1<<32），给算子的接受准则作退火温度。
func temperature(quota, used uint32) uint64 { return uint64(quota-used) << 32 / uint64(quota) }

// tally 记方向的一次解码：严格改进清零两个无改进计数，否则各加一。
func (ds *dirSearch) tally(gain bool) {
	ds.used++
	ds.visit++
	ds.idle++
	ds.idleStage++
	if gain {
		ds.idle, ds.idleStage, ds.gained = 0, 0, true
	}
}

// slots 是本方向下一代至多发出的解码数：一代的并发槽数与剩余配额取小。
func (ds *dirSearch) slots() int { return int(min(genSlots, ds.quota-ds.used)) }

// settle 在一代提交后判方向的去留：配额用完或连续 patience 次无改进就结束（后者记停于无改进）；本阶段连续 patience/2 次无改进
// 时返回真，让位给下一阶段。
func (ds *dirSearch) settle(patience uint32) bool {
	switch {
	case ds.used == ds.quota:
		ds.done = true
	case ds.idle >= patience:
		ds.done, ds.stagnated = true, true
	case ds.idleStage >= patience/2:
		return true
	}
	return false
}

// paused 是方向 d 结束时是否算停于无改进（PausedNoGain）：只对辅方向，停于连续无改进且从未改进过。
func (ds *dirSearch) paused(d int) bool { return d != 0 && ds.stagnated && !ds.gained }

// yield 让方向 d 进入下一阶段（循环）；连续一整轮阶段都没发出解码时方向结束。每次空让位之间当前解与各游标都不变，于是去重表把
// 有限的候选空间全部覆盖后，方向至多再空转一整轮阶段就结束。
func (x *explorer) yield(d int) {
	ds := &x.dirs[d]
	ds.dry++
	if ds.visit != 0 {
		ds.dry = 0
	}
	if ds.dry == len(x.stages) {
		ds.done = true
		return
	}
	ds.stage = (ds.stage + 1) % len(x.stages)
	x.enter(d)
}

// enter 是方向 d 进入一个阶段：计数清零，当前解取卡内档案里本方向的选中条目（档案为空时保留构造解）。
func (x *explorer) enter(d int) {
	ds := &x.dirs[d]
	ds.visit, ds.idleStage = 0, 0
	if e, ok := x.ar.selected(d); ok {
		ds.cur = e
	}
}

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

// stopReason 是搜索结束的原因：各方向配额都用完是预算用尽；否则有方向停于连续无改进是停滞；其余是搜索穷尽。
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
