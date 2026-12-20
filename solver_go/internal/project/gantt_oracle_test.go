package project

import (
	"cmp"
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 本文件是甘特关键链测试共用的请求构造、可读渲染与按定义暴力计算的对拍器。对拍器逐轮线性找键最小的就绪任务定拓扑序，
// 逐段扫描同一资源上的全部段找资源前驱，候选按显式的 (EndUs, 拓扑序号, 收集序号) 排序，不复用被测实现的堆、
// 有序扫描、稳定排序或访问表。

// gtask 是一条可读的甘特任务：名字、永久身份（缺省用名字）、区间、工艺前驱名与资源段。
type gtask struct {
	name       string
	ident      string
	start, end int64
	preds      []string
	segs       []gseg
}

// gseg 是一段资源占用；设备或人员为空串表示这一段不占该类资源。
type gseg struct {
	start, end        int64
	machine, operator string
}

// ganttRequest 按宿主 gantt_graph._critical_chain 的组帧口径把任务表组成甘特请求：SortRank 按 (永久身份, 名字) 排名，设备与人员按
// 任务、段的先后首次出现编号，资源名按原值区分。人员默认在岗且 MaxMachines=1；返回请求与按下标的任务名。
func ganttRequest(tasks []gtask) (wire.ProjectRequest, []string) {
	return ganttRequestWithOps(tasks, nil)
}

// ganttRequestWithOps 同 ganttRequest，额外允许按人员名覆盖静态目录行（用于测试 K>1 或 Missing 人员）。
func ganttRequestWithOps(tasks []gtask, opRows map[string]wire.CalOperatorRow) (wire.ProjectRequest, []string) {
	req := wire.ProjectRequest{OutputMask: wire.BitGanttGraph, Mode: wire.ProjectModeGanttCriticalChain}
	names := make([]string, len(tasks))
	index := map[string]uint32{}
	for i, t := range tasks {
		names[i] = t.name
		index[t.name] = uint32(i)
	}
	ranked := make([]int, len(tasks))
	for i := range ranked {
		ranked[i] = i
	}
	identity := func(t gtask) string {
		if t.ident != "" {
			return t.ident
		}
		return t.name
	}
	slices.SortFunc(ranked, func(a, b int) int {
		return cmp.Or(cmp.Compare(identity(tasks[a]), identity(tasks[b])), cmp.Compare(tasks[a].name, tasks[b].name))
	})
	ranks := make([]uint32, len(tasks))
	for rank, i := range ranked {
		ranks[i] = uint32(rank)
	}
	machines, operators := map[string]uint32{}, map[string]uint32{}
	var opNames []string
	slot := func(ids map[string]uint32, name string, record *[]string) (bool, uint32) {
		if name == "" {
			return false, 0
		}
		if _, ok := ids[name]; !ok {
			ids[name] = uint32(len(ids))
			if record != nil {
				*record = append(*record, name)
			}
		}
		return true, ids[name]
	}
	for i, t := range tasks {
		req.GanttTasks = append(req.GanttTasks, wire.GanttTaskInputRow{
			StartUs: t.start, EndUs: t.end, SortRank: ranks[i],
			PredOffset: uint32(len(req.GanttPredecessors)), PredCount: uint32(len(t.preds)),
			SegOffset: uint32(len(req.GanttSegments)), SegCount: uint32(len(t.segs)),
		})
		for _, p := range t.preds {
			req.GanttPredecessors = append(req.GanttPredecessors, wire.GanttPredecessorInputRow{PredTaskIdx: index[p]})
		}
		for _, s := range t.segs {
			row := wire.GanttSegmentInputRow{StartUs: s.start, EndUs: s.end}
			row.HasMachine, row.MachineIdx = slot(machines, s.machine, nil)
			row.HasOperator, row.OperatorIdx = slot(operators, s.operator, &opNames)
			req.GanttSegments = append(req.GanttSegments, row)
		}
	}
	req.MachineCount, req.OperatorCount = uint32(len(machines)), uint32(len(operators))
	if len(opNames) > 0 {
		req.CalOperators = make([]wire.CalOperatorRow, len(opNames))
		for i, name := range opNames {
			if row, ok := opRows[name]; ok {
				req.CalOperators[i] = row
			} else {
				req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: 1}
			}
		}
	}
	return req, names
}

var edgeKindNames = [...]string{
	wire.GanttEdgeProcess:  "process",
	wire.GanttEdgeMachine:  "machine",
	wire.GanttEdgeOperator: "operator",
}

// renderGantt 把关键链写成可读文本：第一行是链上任务，之后每条边一行，带段号时写 from=/to=。
func renderGantt(resp wire.ProjectResponse, names []string) string {
	var b strings.Builder
	b.WriteString("chain:")
	for _, row := range resp.GanttCriticalTasks {
		b.WriteString(" " + names[row.TaskIdx])
	}
	b.WriteString("\n")
	for _, e := range resp.GanttCriticalEdges {
		fmt.Fprintf(&b, "%s -> %s %s", names[e.FromTaskIdx], names[e.ToTaskIdx], edgeKindNames[e.EdgeKind])
		if e.HasFromSegment {
			fmt.Fprintf(&b, " from=%d", e.FromSegment)
		}
		if e.HasToSegment {
			fmt.Fprintf(&b, " to=%d", e.ToSegment)
		}
		b.WriteString("\n")
	}
	if len(resp.MachineImpacts)+len(resp.TaskOverlaps)+len(resp.TaskHits) != 0 || resp.LimitExceeded || resp.OverlappedTaskCount != 0 {
		b.WriteString("unexpected downtime tables\n")
	}
	return b.String()
}

// ganttOutcome 是 Run 的可读结果：拒绝时写拒绝码与出错行下标。
func ganttOutcome(req wire.ProjectRequest, names []string) string {
	resp, rejection, ok := Run(req)
	if !ok {
		return fmt.Sprintf("reject %s subject=%d\n", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	return renderGantt(resp, names)
}

// ganttStats 是对拍器在算的同时记下的形态计数，供属性测试证明没有空跑。
type ganttStats struct {
	selfLatestFallback     int // 同资源最晚释放的是本任务自己的前段，改取别的任务里最晚释放的
	tiedCandidates         int // 候选表里 (EndUs, 拓扑序号) 并列、要靠收集先后定次序
	visitedSkips           int // 回溯跳过已访问状态的候选
	segmentSkips           int // 回溯跳过接在当前段之后一段上的候选
	sameSpanProcess        int // 与本任务起止都相同的工艺前驱成为候选
	rawChain               int // 去重前的链长
	missingOperatorSkips   int // Missing (K=0) 人员跳过不生成人员边
	underCapSkips          int // K>1 人员在 fin.endUs 未达饱和深度而跳过
	multiCapWitness        int // K>1 人员达饱和深度成为真实前驱候选
	selfExcludedDepthSkips int // K>1 人员含本任务达 K、排除本任务后不足 K 而跳过
}

// oracleCand 是对拍器的一条候选；段号为 -1 表示该端不带段号。
type oracleCand struct {
	end        int64
	order, seq int
	from, to   int
	kind       wire.GanttEdgeKind
	hasFrom    bool
	fromSeg    int
	hasTo      bool
	toSeg      int
}

type oracleState struct {
	task, seg int // seg 为 -1 表示不经某一段到达
}

// bruteOrder 逐轮在“前驱都已出队”的任务里线性找 (StartUs, EndUs, SortRank) 最小者，order[i] 是任务 i 的出队序号；
// 对拍器与不变量核对共用这一份。有任务出不了队时返回 false 与最小的未出队任务下标。
func bruteOrder(req wire.ProjectRequest) ([]int, int, bool) {
	tasks := req.GanttTasks
	order := make([]int, len(tasks))
	done := make([]bool, len(tasks))
	key := func(i int) []int64 {
		return []int64{tasks[i].StartUs, tasks[i].EndUs, int64(tasks[i].SortRank)}
	}
	for k := range tasks {
		best := -1
		for i, t := range tasks {
			if done[i] {
				continue
			}
			ready := true
			for _, p := range req.GanttPredecessors[t.PredOffset : t.PredOffset+t.PredCount] {
				ready = ready && done[p.PredTaskIdx]
			}
			if ready && (best < 0 || slices.Compare(key(i), key(best)) < 0) {
				best = i
			}
		}
		if best < 0 {
			return nil, slices.Index(done, false), false
		}
		done[best] = true
		order[best] = k
	}
	return order, 0, true
}

// oracleSeg 是对拍器视角的一段：所属任务、0 基段号与两类资源下标（-1 表示不占）。
type oracleSeg struct {
	task, local       int
	start, end        int64
	machine, operator int
}

func oracleSegments(req wire.ProjectRequest) []oracleSeg {
	var out []oracleSeg
	for i, t := range req.GanttTasks {
		for local, s := range req.GanttSegments[t.SegOffset : t.SegOffset+t.SegCount] {
			seg := oracleSeg{task: i, local: local, start: s.StartUs, end: s.EndUs, machine: -1, operator: -1}
			if s.HasMachine {
				seg.machine = int(s.MachineIdx)
			}
			if s.HasOperator {
				seg.operator = int(s.OperatorIdx)
			}
			out = append(out, seg)
		}
	}
	return out
}

// expectGantt 是无环甘特请求的关键链对拍器，order 是 bruteOrder 给出的拓扑序。
func expectGantt(req wire.ProjectRequest, order []int, st *ganttStats) wire.ProjectResponse {
	tasks := req.GanttTasks
	if len(tasks) == 0 {
		return wire.ProjectResponse{}
	}
	segs := oracleSegments(req)
	resourceOf := func(s oracleSeg, kind wire.GanttEdgeKind) int {
		if kind == wire.GanttEdgeMachine {
			return s.machine
		}
		return s.operator
	}
	later := func(a, b oracleSeg) bool { // a 按 (EndUs, 拓扑序号, 段号) 晚于 b
		return slices.Compare([]int64{a.end, int64(order[a.task]), int64(a.local)}, []int64{b.end, int64(order[b.task]), int64(b.local)}) > 0
	}
	candidates := func(task int) []oracleCand {
		t := tasks[task]
		var cands []oracleCand
		for _, p := range req.GanttPredecessors[t.PredOffset : t.PredOffset+t.PredCount] {
			pt := tasks[p.PredTaskIdx]
			sameSpan := pt.StartUs == t.StartUs && pt.EndUs == t.EndUs
			if pt.EndUs <= t.StartUs || sameSpan {
				if sameSpan && pt.EndUs > t.StartUs {
					st.sameSpanProcess++
				}
				cands = append(cands, oracleCand{end: pt.EndUs, order: order[p.PredTaskIdx], from: int(p.PredTaskIdx), to: task, kind: wire.GanttEdgeProcess, fromSeg: -1, toSeg: -1})
			}
		}
		multi := func(i int) bool { return tasks[i].SegCount > 1 }
		activeTasksAt := func(r int, t int64, excludeTask int) (int, bool) {
			seen := map[int]bool{}
			hasExcluded := false
			for _, s := range segs {
				if s.operator != r || s.start >= t || s.end < t {
					continue
				}
				if s.task == excludeTask {
					hasExcluded = true
					continue
				}
				seen[s.task] = true
			}
			return len(seen), hasExcluded
		}
		for _, kind := range []wire.GanttEdgeKind{wire.GanttEdgeMachine, wire.GanttEdgeOperator} {
			count := int(req.MachineCount)
			if kind == wire.GanttEdgeOperator {
				count = int(req.OperatorCount)
			}
			for r := 0; r < count; r++ {
				cap := 1
				if kind == wire.GanttEdgeOperator {
					cap = int(req.CalOperators[r].MaxMachines)
				}
				var mine []oracleSeg
				for _, s := range segs {
					if s.task == task && resourceOf(s, kind) == r {
						mine = append(mine, s)
					}
				}
				if cap == 0 {
					if len(mine) > 0 {
						st.missingOperatorSkips++
					}
					continue
				}
				slices.SortFunc(mine, func(a, b oracleSeg) int {
					return slices.Compare([]int64{a.start, a.end, int64(a.local)}, []int64{b.start, b.end, int64(b.local)})
				})
				for _, cur := range mine {
					var best, overall oracleSeg
					hasBest, hasOverall := false, false
					for _, s := range segs {
						if resourceOf(s, kind) != r || s.end > cur.start {
							continue
						}
						if kind == wire.GanttEdgeOperator && cap > 1 {
							if s.task == task {
								continue
							}
							depth, hasSelf := activeTasksAt(r, s.end, task)
							if depth < cap {
								st.underCapSkips++
								if hasSelf && depth+1 == cap {
									st.selfExcludedDepthSkips++
								}
								continue
							}
							st.multiCapWitness++
							if !hasBest || later(s, best) {
								best, hasBest = s, true
							}
							continue
						}
						if !hasOverall || later(s, overall) {
							overall, hasOverall = s, true
						}
						if s.task != task && (!hasBest || later(s, best)) {
							best, hasBest = s, true
						}
					}
					if !hasBest {
						continue
					}
					if hasOverall && overall.task == task {
						st.selfLatestFallback++
					}
					c := oracleCand{end: best.end, order: order[best.task], from: best.task, to: task, kind: kind, fromSeg: -1, toSeg: -1}
					if multi(best.task) {
						c.hasFrom, c.fromSeg = true, best.local
					}
					if multi(task) {
						c.hasTo, c.toSeg = true, cur.local
					}
					cands = append(cands, c)
				}
			}
		}
		for i := range cands {
			cands[i].seq = i
		}
		slices.SortFunc(cands, func(a, b oracleCand) int {
			return slices.Compare([]int64{a.end, int64(a.order), int64(a.seq)}, []int64{b.end, int64(b.order), int64(b.seq)})
		})
		for i := 1; i < len(cands); i++ {
			if cands[i].end == cands[i-1].end && cands[i].order == cands[i-1].order {
				st.tiedCandidates++
			}
		}
		return cands
	}

	sink := 0
	for i := range tasks {
		if slices.Compare([]int64{tasks[i].EndUs, int64(order[i])}, []int64{tasks[sink].EndUs, int64(order[sink])}) > 0 {
			sink = i
		}
	}
	var visited []oracleState
	var chainRev []int
	var edgesRev []wire.GanttCriticalEdgeRow
	cur := oracleState{task: sink, seg: -1}
	for {
		chainRev = append(chainRev, cur.task)
		visited = append(visited, cur)
		cands := candidates(cur.task)
		picked := -1
		for i := len(cands) - 1; i >= 0 && picked < 0; i-- {
			c := cands[i]
			switch {
			case slices.Contains(visited, oracleState{task: c.from, seg: c.fromSeg}):
				st.visitedSkips++
			case cur.seg >= 0 && c.hasTo && c.toSeg > cur.seg:
				st.segmentSkips++
			default:
				picked = i
			}
		}
		if picked < 0 {
			break
		}
		c := cands[picked]
		edgesRev = append(edgesRev, wire.GanttCriticalEdgeRow{
			FromTaskIdx: uint32(c.from), ToTaskIdx: uint32(c.to), EdgeKind: c.kind,
			HasFromSegment: c.hasFrom, FromSegment: uint32(max(c.fromSeg, 0)),
			HasToSegment: c.hasTo, ToSegment: uint32(max(c.toSeg, 0)),
		})
		cur = oracleState{task: c.from, seg: c.fromSeg}
	}
	st.rawChain = len(chainRev)
	var resp wire.ProjectResponse
	var seen []int
	for i := len(chainRev) - 1; i >= 0; i-- {
		if !slices.Contains(seen, chainRev[i]) {
			seen = append(seen, chainRev[i])
			resp.GanttCriticalTasks = append(resp.GanttCriticalTasks, wire.GanttCriticalTaskRow{TaskIdx: uint32(chainRev[i])})
		}
	}
	for i := len(edgesRev) - 1; i >= 0; i-- {
		resp.GanttCriticalEdges = append(resp.GanttCriticalEdges, edgesRev[i])
	}
	return resp
}

// checkGanttInvariants 核对关键链的结构与因果不变量，不看对拍器：边首尾相接、终点是 (EndUs, 拓扑序号) 最晚的任务；
// 工艺边来自前驱表且前驱在本任务开始前结束或与它起止相同；资源边两端的段同占一台设备或一位人员、前段在后段开始时
// 或之前释放，段号标记与任务段数一致；多段任务经第 k 段到达后，接到它身上的上一条边不落在第 k 段之后；
// 链上任务是边的端点按正向首次出现去重。order 是 bruteOrder 给出的拓扑序。
func checkGanttInvariants(t *testing.T, label string, req wire.ProjectRequest, order []int, resp wire.ProjectResponse) {
	t.Helper()
	tasks := req.GanttTasks
	if len(tasks) == 0 {
		if len(resp.GanttCriticalTasks)+len(resp.GanttCriticalEdges) != 0 {
			t.Fatalf("%s: 空图回了 %d 个链上任务、%d 条边", label, len(resp.GanttCriticalTasks), len(resp.GanttCriticalEdges))
		}
		return
	}
	sink := uint32(0)
	for i := range tasks {
		if tasks[i].EndUs > tasks[sink].EndUs || (tasks[i].EndUs == tasks[sink].EndUs && order[i] > order[int(sink)]) {
			sink = uint32(i)
		}
	}
	edges := resp.GanttCriticalEdges
	walk := []uint32{sink}
	if len(edges) > 0 {
		walk = []uint32{edges[0].FromTaskIdx}
		if edges[len(edges)-1].ToTaskIdx != sink {
			t.Fatalf("%s: 最后一条边接到任务 %d，汇点是 %d", label, edges[len(edges)-1].ToTaskIdx, sink)
		}
	}
	for k, e := range edges {
		walk = append(walk, e.ToTaskIdx)
		if k+1 < len(edges) && edges[k+1].FromTaskIdx != e.ToTaskIdx {
			t.Fatalf("%s: 第 %d 条边终点 %d 与下一条边起点 %d 不接", label, k, e.ToTaskIdx, edges[k+1].FromTaskIdx)
		}
		if k+1 < len(edges) && edges[k+1].HasFromSegment && e.HasToSegment && e.ToSegment > edges[k+1].FromSegment {
			t.Fatalf("%s: 第 %d 条边接在第 %d 段，晚于离开时的第 %d 段", label, k, e.ToSegment, edges[k+1].FromSegment)
		}
		from, to := tasks[e.FromTaskIdx], tasks[e.ToTaskIdx]
		if e.EdgeKind == wire.GanttEdgeProcess {
			listed := slices.Contains(req.GanttPredecessors[to.PredOffset:to.PredOffset+to.PredCount], wire.GanttPredecessorInputRow{PredTaskIdx: e.FromTaskIdx})
			eligible := from.EndUs <= to.StartUs || (from.StartUs == to.StartUs && from.EndUs == to.EndUs)
			if !listed || !eligible || e.HasFromSegment || e.HasToSegment {
				t.Fatalf("%s: 工艺边 %d->%d 前驱表内=%t 时序合格=%t 带段号=%t/%t", label, e.FromTaskIdx, e.ToTaskIdx, listed, eligible, e.HasFromSegment, e.HasToSegment)
			}
			continue
		}
		if e.HasFromSegment != (from.SegCount > 1) || e.HasToSegment != (to.SegCount > 1) || e.FromSegment >= from.SegCount || e.ToSegment >= to.SegCount {
			t.Fatalf("%s: 资源边 %d->%d 段号标记与段数不符", label, e.FromTaskIdx, e.ToTaskIdx)
		}
		fs, ts := req.GanttSegments[from.SegOffset+e.FromSegment], req.GanttSegments[to.SegOffset+e.ToSegment]
		shared := fs.HasMachine && ts.HasMachine && fs.MachineIdx == ts.MachineIdx
		if e.EdgeKind == wire.GanttEdgeOperator {
			shared = fs.HasOperator && ts.HasOperator && fs.OperatorIdx == ts.OperatorIdx
		}
		if !shared || fs.EndUs > ts.StartUs || e.FromTaskIdx == e.ToTaskIdx {
			t.Fatalf("%s: 资源边 %d->%d 同占资源=%t 前段释放 %d 晚于后段开始 %d", label, e.FromTaskIdx, e.ToTaskIdx, shared, fs.EndUs, ts.StartUs)
		}
		if e.EdgeKind == wire.GanttEdgeOperator {
			cap := int(req.CalOperators[fs.OperatorIdx].MaxMachines)
			if cap == 0 {
				t.Fatalf("%s: 人员边 %d->%d 落在缺失人员 %d (cap=0) 上", label, e.FromTaskIdx, e.ToTaskIdx, fs.OperatorIdx)
			}
			active := map[uint32]bool{}
			for ti, tk := range tasks {
				if uint32(ti) == e.ToTaskIdx {
					continue
				}
				for _, seg := range req.GanttSegments[tk.SegOffset : tk.SegOffset+tk.SegCount] {
					if seg.HasOperator && seg.OperatorIdx == fs.OperatorIdx && seg.StartUs < fs.EndUs && seg.EndUs >= fs.EndUs {
						active[uint32(ti)] = true
					}
				}
			}
			if len(active) < cap {
				t.Fatalf("%s: 人员边 %d->%d 释放时刻 %d 排除目标任务后活跃深度 %d < 容量 %d", label, e.FromTaskIdx, e.ToTaskIdx, fs.EndUs, len(active), cap)
			}
		}
	}
	var want []wire.GanttCriticalTaskRow
	for _, task := range walk {
		if row := (wire.GanttCriticalTaskRow{TaskIdx: task}); !slices.Contains(want, row) {
			want = append(want, row)
		}
	}
	if !slices.Equal(resp.GanttCriticalTasks, want) {
		t.Fatalf("%s: 链上任务 %v 不是边端点正向首次出现去重 %v", label, resp.GanttCriticalTasks, want)
	}
}
