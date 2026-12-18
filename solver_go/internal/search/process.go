package search

import (
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// metric 是一项方向评分指标（同宿主 core/models/objective.py 的 metric_keys；时长与拖期是精确微秒，不折小时）。
type metric uint8

const (
	metricOverdue metric = iota
	metricTotalTardiness
	metricWeightedTardiness
	metricMakespan
	metricChangeover
)

// objectiveSpec 是一个目标的规格：targets 是它作主目标时的搜索方向（目标序），metrics 是它作方向时的评分指标序。
type objectiveSpec struct {
	targets [dirCount]wire.SolveObjective
	metrics []metric
}

// specOf 是目标规格的唯一常量表，与宿主 core/models/objective.py 的 OBJECTIVE_SPECS 同序。
func specOf(obj wire.SolveObjective) objectiveSpec {
	var s objectiveSpec
	switch obj {
	case wire.SolveObjMinOverdue:
		s = objectiveSpec{
			targets: [dirCount]wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinChangeover},
			metrics: []metric{metricOverdue, metricWeightedTardiness, metricTotalTardiness, metricMakespan, metricChangeover},
		}
	case wire.SolveObjMinTardiness:
		s = objectiveSpec{
			targets: [dirCount]wire.SolveObjective{wire.SolveObjMinTardiness, wire.SolveObjMinOverdue, wire.SolveObjMinChangeover},
			metrics: []metric{metricTotalTardiness, metricOverdue, metricWeightedTardiness, metricMakespan, metricChangeover},
		}
	case wire.SolveObjMinWeightedTardiness:
		s = objectiveSpec{
			targets: [dirCount]wire.SolveObjective{
				wire.SolveObjMinWeightedTardiness, wire.SolveObjMinOverdue, wire.SolveObjMinChangeover,
			},
			metrics: []metric{metricWeightedTardiness, metricTotalTardiness, metricMakespan, metricChangeover},
		}
	case wire.SolveObjMinChangeover:
		s = objectiveSpec{
			targets: [dirCount]wire.SolveObjective{wire.SolveObjMinChangeover, wire.SolveObjMinOverdue, wire.SolveObjMinTardiness},
			metrics: []metric{metricChangeover, metricOverdue, metricTotalTardiness, metricWeightedTardiness, metricMakespan},
		}
	}
	return s
}

// metricValue 是指标 m 在一趟解码指标上的精确值。
func metricValue(m metric, x *decode.Metrics) num.U128 {
	var v num.U128
	switch m {
	case metricOverdue:
		v = num.U128{Lo: uint64(x.OverdueCount)}
	case metricTotalTardiness:
		v = x.TotalTardiness
	case metricWeightedTardiness:
		v = x.WeightedTardiness
	case metricMakespan:
		v = num.U128{Lo: uint64(x.MakespanUs)}
	case metricChangeover:
		v = num.U128{Lo: uint64(x.ChangeoverCount)}
	}
	return v
}

// score 是一个方向的评分：v[:n] 是它的分量，v[0] 是未安排工序数，分量已知时其后按方向指标序；分量未知时只有未安排工序数。同帧里
// 分量是否已知恒定，同一方向的两份评分分量数相同。
type score struct {
	n uint8
	v [6]num.U128
}

// scoreOf 是解码 out 在方向 obj 上的评分，方向评分的唯一实现。
func scoreOf(out *decode.Outcome, obj wire.SolveObjective) score {
	sc := score{n: 1}
	sc.v[0] = num.U128{Lo: uint64(out.Metrics.FailedOps)}
	if !out.Scope.ComponentsKnown {
		return sc
	}
	metrics := specOf(obj).metrics
	sc.n += uint8(len(metrics))
	for k, m := range metrics {
		sc.v[k+1] = metricValue(m, &out.Metrics)
	}
	return sc
}

// less 是同一方向两份评分的分量字典序严格小于。
func (a score) less(b score) bool {
	return slices.CompareFunc(a.v[:a.n], b.v[:b.n], num.U128.Cmp) < 0
}

// entry 是一次已提交的解码与它在三个方向上的评分（目标序）。
type entry struct {
	a      attempt
	scores [dirCount]score
}

// maxProgressFrames 是一次求解进度帧的大致上限：每满 ⌈总预算/128⌉ 次解码写一帧。
const maxProgressFrames = 128

// progressStep 是相邻两帧进度之间至少完成的解码数。
func progressStep(total uint32) uint32 { return (total + maxProgressFrames - 1) / maxProgressFrames }

// ledger 是统一过程 v2 的账本：全程的解码与复用计数、首个完整解、跨卡在任最优（过程点据它生成），以及各方向（目标序）的账。
type ledger struct {
	consumed, reused uint32
	stage            wire.SolveStage
	hasFirstComplete bool
	firstComplete    uint32
	inForce          archive
	dirs             [dirCount]dirLedger
	emitted          uint32
}

// dirLedger 是一个方向的账：分到与用掉的解码数、本方向解码按阶段的行（首次出现序）、在任最优变化点；seenKnown/seenComplete
// 记首个有效与首个完整标志是否已用掉；paused 由搜索在结束时写（辅方向停于无改进且从未改进）。
type dirLedger struct {
	allotted, consumed      uint32
	stages                  []wire.ProcStageRow
	points                  []point
	seenKnown, seenComplete bool
	paused                  bool
}

// point 是一个过程点：在任最优变成解码 seq 的那一刻（最终点的 seq 是全程解码数）。
type point struct {
	seq    uint32
	stage  wire.SolveStage
	origin wire.SolveObjective
	flags  uint8
	kind   wire.SolveCompletionKind
	scope  decode.Scope
	sc     score
}

// dirIndex 是目标 obj 在目标序里的下标。
func (s *solver) dirIndex(obj wire.SolveObjective) int { return slices.Index(s.targets[:], obj) }

// commit 把一次解码编上序号记进账本：本方向按阶段计数；通过发布复核的解码进跨卡在任最优，凡让某方向在任最优变化的都成为该方向的过
// 程点（横轴是序号）。
func (s *solver) commit(a attempt) entry {
	l := &s.led
	l.consumed++
	a.seq = l.consumed
	l.stage = a.stage
	e := entry{a: a}
	for d, obj := range s.targets {
		e.scores[d] = scoreOf(&e.a.out, obj)
	}
	own := s.dirIndex(a.dir)
	l.dirs[own].consumed++
	row := l.dirs[own].count(a.stage, a.seq)
	if a.rejected {
		return e
	}
	if a.out.Scope.IsComplete && !l.hasFirstComplete {
		l.hasFirstComplete, l.firstComplete = true, a.seq
	}
	changed, improved := l.inForce.add(&e)
	for d := range dirCount {
		if changed[d] {
			l.dirs[d].mark(&e, d, improved[d])
		}
	}
	if improved[own] {
		row.Improvements++
	}
	return e
}

// count 记本方向一次 stage 阶段的解码，返回该阶段的行（首次出现时追加）。
func (dl *dirLedger) count(stage wire.SolveStage, seq uint32) *wire.ProcStageRow {
	k := slices.IndexFunc(dl.stages, func(r wire.ProcStageRow) bool { return r.Stage == stage })
	if k < 0 {
		k = len(dl.stages)
		dl.stages = append(dl.stages, wire.ProcStageRow{Stage: stage, FirstSeq: seq})
	}
	row := &dl.stages[k]
	row.LastSeq = seq
	row.Decodes++
	return row
}

// mark 记方向 d 的在任最优变成 e：首个分量已知、首个完整各只标一次；improved 是同评分范围内的严格改进。
func (dl *dirLedger) mark(e *entry, d int, improved bool) {
	scope := e.a.out.Scope
	var flags uint8
	if scope.ComponentsKnown && !dl.seenKnown {
		flags |= wire.ProcPointFirstValid
		dl.seenKnown = true
	}
	if scope.IsComplete && !dl.seenComplete {
		flags |= wire.ProcPointFirstComplete
		dl.seenComplete = true
	}
	if improved {
		flags |= wire.ProcPointStrictImprovement
	}
	dl.points = append(dl.points, point{
		seq: e.a.seq, stage: e.a.stage, origin: e.a.dir, flags: flags,
		kind: e.a.out.Metrics.CompletionKind, scope: scope, sc: e.scores[d],
	})
}

// status 是方向的搜索结论：停于无改进且从未改进的辅方向是 PausedNoGain，有本方向解码的是 Searched，其余（贪心的辅方向、
// 始终等不到完整解或没有可做的阶段）是 NotApplicable。
func (dl *dirLedger) status() wire.SolveDirStatus {
	switch {
	case dl.paused:
		return wire.SolveDirPausedNoGain
	case dl.consumed > 0:
		return wire.SolveDirSearched
	}
	return wire.SolveDirNotApplicable
}

// progress 在累计解码数比上一帧多出至少一步时同步写一帧进度（协调 goroutine 在每代提交后调用）。
func (s *solver) progress() {
	l := &s.led
	if l.consumed < l.emitted+progressStep(s.total) {
		return
	}
	l.emitted = l.consumed
	s.emit(wire.SolveProgress{CompletedDecodes: l.consumed, TotalBudgetDecodes: s.total, Stage: l.stage})
}

// pointBudget 与 mandatoryFlags 是方向过程点的保留口径（横轴是序号）：超出预算时保留里程碑点，其余点按序号等宽分桶、每桶留最后一
// 个。
const (
	pointBudget    = 200
	mandatoryFlags = wire.ProcPointFirstValid | wire.ProcPointFirstComplete | wire.ProcPointFinal
)

// samplePoints 是方向过程点 points（序号升序）在全程解码数 lastSeq 下保留的点。
func samplePoints(points []point, lastSeq uint32) []point {
	if len(points) <= pointBudget {
		return points
	}
	slots := pointBudget
	for _, p := range points {
		if p.flags&mandatoryFlags != 0 {
			slots--
		}
	}
	last := make([]int, slots)
	for i, p := range points {
		if p.flags&mandatoryFlags == 0 {
			last[bucketOf(p.seq, slots, lastSeq)] = i
		}
	}
	var kept []point
	for i, p := range points {
		if p.flags&mandatoryFlags != 0 || last[bucketOf(p.seq, slots, lastSeq)] == i {
			kept = append(kept, p)
		}
	}
	return kept
}

// bucketOf 是序号 seq 在 [0, lastSeq] 等分成 slots 桶时的桶号（末端并入最后一桶）。
func bucketOf(seq uint32, slots int, lastSeq uint32) int {
	return min(int(uint64(seq)*uint64(slots)/uint64(lastSeq)), slots-1)
}

// process 写统一过程 v2 的方向、阶段、评分范围与过程点表：有赢家的方向在末尾补最终点（赢家卡的来源解码，序号取全程解码数）。
func (s *solver) process(resp *wire.SolveResponse, cards []cardOut, winners [dirCount]winner) {
	scopes := scopeTable{index: map[string]uint32{}}
	for d, obj := range s.targets {
		dl := &s.led.dirs[d]
		w := winners[d]
		points := dl.points
		if w.has {
			f := &cards[w.card].found
			points = append(points, point{
				seq: s.led.consumed, stage: f.a.stage, origin: f.a.dir, flags: wire.ProcPointFinal,
				kind: f.a.out.Metrics.CompletionKind, scope: f.a.out.Scope, sc: f.scores[d],
			})
		}
		kept := samplePoints(points, s.led.consumed)
		row := wire.ProcDirectionRow{
			Objective: obj, Status: dl.status(), AllottedDecodes: dl.allotted, ConsumedDecodes: dl.consumed,
			HasWinner: w.has, WinnerCardIdx: w.card, WinnerReason: w.reason, EventTotalCount: uint32(len(points)),
			StageCount: uint32(len(dl.stages)), PointCount: uint32(len(kept)),
		}
		for _, p := range points {
			if p.flags&wire.ProcPointStrictImprovement == 0 {
				continue
			}
			if !row.HasImprovement {
				row.HasImprovement, row.FirstImprovementSeq = true, p.seq
			}
			row.LastImprovementSeq = p.seq
		}
		resp.ProcDirections = append(resp.ProcDirections, row)
		resp.ProcStages = append(resp.ProcStages, dl.stages...)
		for k := range kept {
			p := &kept[k]
			resp.ProcPoints = append(resp.ProcPoints, wire.ProcPointRow{
				Seq: p.seq, Stage: p.stage, OriginObjective: p.origin, ScopeIdx: scopes.ref(resp, p), Flags: p.flags,
				ScoreCount: p.sc.n,
			})
			for _, v := range p.sc.v[:p.sc.n] {
				resp.ProcPointScores = append(resp.ProcPointScores, wire.ProcPointScoreRow{Hi: v.Hi, Lo: v.Lo})
			}
		}
	}
}

// scopeTable 给过程点引用的评分范围编号：按首次被引用的顺序，同一范围只出一行。同帧里已排工序集合唯一决定完整批次集、完成口径、
// 分量已知与完整，去重键只编码它。
type scopeTable struct {
	index map[string]uint32
}

// ref 是过程点 p 的评分范围下标；首次引用时把范围行与它的工序、批次铺进 resp。
func (t *scopeTable) ref(resp *wire.SolveResponse, p *point) uint32 {
	sc := &p.scope
	var key []byte
	for _, op := range sc.ScheduledOps {
		key = appendU32(key, op)
	}
	if i, ok := t.index[string(key)]; ok {
		return i
	}
	i := uint32(len(resp.ProcScopes))
	t.index[string(key)] = i
	resp.ProcScopes = append(resp.ProcScopes, wire.ProcScopeRow{
		ObjectiveScope: p.kind, ComponentsKnown: sc.ComponentsKnown, IsComplete: sc.IsComplete,
		OpCount: uint32(len(sc.ScheduledOps)), BatchCount: uint32(len(sc.CompleteBatches)),
	})
	for _, op := range sc.ScheduledOps {
		resp.ProcScopeOps = append(resp.ProcScopeOps, wire.ProcScopeOpRow{OpIdx: op})
	}
	for _, b := range sc.CompleteBatches {
		resp.ProcScopeBatches = append(resp.ProcScopeBatches, wire.ProcScopeBatchRow{BatchIdx: b})
	}
	return i
}

// appendU32 是去重键的字节写法（小端），只在包内拼键用。
func appendU32(b []byte, v uint32) []byte {
	return append(b, byte(v), byte(v>>8), byte(v>>16), byte(v>>24))
}
