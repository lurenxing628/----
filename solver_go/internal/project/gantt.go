package project

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 甘特关键链（模式 2）。每条任务带一段区间、一个永久身份名次 SortRank、在图内的工艺前驱，以及按时间先后排好的资源段；
// 段上的设备与人员是紧凑下标，HasMachine/HasOperator 为假表示该段不占这类资源。
//
// 先按工艺前驱定出拓扑序：入度归零的任务按 (StartUs, EndUs, SortRank) 最小者先出，出队序号是任务的拓扑序号，
// 时刻并列时用它破平。再为每条任务收集控制前驱候选：工艺前驱（在本任务开始前结束，或与本任务起止都相同的合并外协组）、
// 设备前驱与人员前驱（同一资源上本段开始前已释放的别的任务里最晚释放的那段）。最后从 (EndUs, 拓扑序号) 最大的任务出发，
// 每步取 (EndUs, 拓扑序号, 收集先后) 最大的可用候选逆序回溯。多段任务的边带 0 基段号；一个任务可以经不同的段被重访，
// 链上的任务按正向首次出现去重，边全部保留。每条任务的候选只在回溯首次走到它时收集、排序一次，按所接的段分桶建最大值
// 线段树；每条候选至多出桶一次，多段交替重入也不重复扫描。

// runGantt 准入并定出拓扑序后求关键链；没有任务时返回空表。
func runGantt(req wire.ProjectRequest) (wire.ProjectResponse, wire.AdmissionRejection, bool) {
	order, opCaps, rejection, ok := admitAndOrderGantt(req)
	if !ok {
		return wire.ProjectResponse{}, rejection, false
	}
	if len(req.GanttTasks) == 0 {
		return wire.ProjectResponse{}, wire.AdmissionRejection{}, true
	}
	return projectGantt(req, order, opCaps), wire.AdmissionRejection{}, true
}

// admitAndOrderGantt 一趟核对甘特请求的整张表，通过后交出拓扑序号与静态人员容量目录。不属本位的字段必须为空；
// 静态人员目录与 OperatorCount 等长且过 calendar.AdmitOperators 核对；任务的前驱与段按任务顺序首尾相接、恰好铺满两张表；
// SortRank 是 0..N-1 的一个排列；前驱下标、段上的资源下标都在范围内，段是正时长，不占资源的段下标为 0。
// 下游直接按下标切片与索引，不再重复校验。
func admitAndOrderGantt(req wire.ProjectRequest) ([]uint32, []uint8, wire.AdmissionRejection, bool) {
	switch {
	case req.Mode != wire.ProjectModeGanttCriticalChain:
		return nil, nil, wire.AdmissionRejection{Code: wire.RejectInvalidMode}, false
	case !unclaimedInputsEmpty(&req):
		return nil, nil, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	opCaps, rejection, ok := calendar.AdmitOperators(req.CalOperators, req.OperatorCount)
	if !ok {
		return nil, nil, rejection, false
	}
	n := uint32(len(req.GanttTasks))
	seenRank := make([]bool, n)
	var nextPred, nextSeg uint32
	for i, t := range req.GanttTasks {
		if t.EndUs < t.StartUs || t.SortRank >= n || seenRank[t.SortRank] ||
			t.PredOffset != nextPred || uint64(t.PredOffset)+uint64(t.PredCount) > uint64(len(req.GanttPredecessors)) ||
			t.SegOffset != nextSeg || uint64(t.SegOffset)+uint64(t.SegCount) > uint64(len(req.GanttSegments)) {
			return nil, nil, wire.AdmissionRejection{Code: wire.RejectInvalidGanttTask, SubjectIdx: uint32(i)}, false
		}
		seenRank[t.SortRank] = true
		nextPred += t.PredCount
		nextSeg += t.SegCount
	}
	if nextPred != uint32(len(req.GanttPredecessors)) || nextSeg != uint32(len(req.GanttSegments)) {
		return nil, nil, wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	for j, p := range req.GanttPredecessors {
		if p.PredTaskIdx >= n {
			return nil, nil, wire.AdmissionRejection{Code: wire.RejectInvalidGanttPredecessor, SubjectIdx: uint32(j)}, false
		}
	}
	for k, s := range req.GanttSegments {
		if s.EndUs <= s.StartUs || invalidSlot(s.HasMachine, s.MachineIdx, req.MachineCount) ||
			invalidSlot(s.HasOperator, s.OperatorIdx, req.OperatorCount) {
			return nil, nil, wire.AdmissionRejection{Code: wire.RejectInvalidGanttSegment, SubjectIdx: uint32(k)}, false
		}
	}
	order, rejection, ok := topologicalOrder(req)
	if !ok {
		return nil, nil, rejection, false
	}
	return order, opCaps, wire.AdmissionRejection{}, true
}

// invalidSlot 判断段上一类资源的下标是否不合格：不占资源时下标必须为 0，占资源时必须小于该类资源数。
func invalidSlot(has bool, idx, count uint32) bool {
	return (!has && idx != 0) || (has && idx >= count)
}

// topologicalOrder 用 Kahn 算法定出拓扑序，order[i] 是任务 i 的出队序号。有任务始终没出队说明工艺前驱成环（含自环），
// 拒绝码的下标是剩余入度不为 0 的最小任务下标。
func topologicalOrder(req wire.ProjectRequest) ([]uint32, wire.AdmissionRejection, bool) {
	tasks := req.GanttTasks
	following := make([][]uint32, len(tasks))
	waiting := make([]uint32, len(tasks))
	ready := readyQueue{tasks: tasks}
	for i, t := range tasks {
		waiting[i] = t.PredCount
		for _, p := range req.GanttPredecessors[t.PredOffset : t.PredOffset+t.PredCount] {
			following[p.PredTaskIdx] = append(following[p.PredTaskIdx], uint32(i))
		}
		if t.PredCount == 0 {
			ready.push(uint32(i))
		}
	}
	order := make([]uint32, len(tasks))
	var popped uint32
	for len(ready.items) != 0 {
		i := ready.pop()
		order[i] = popped
		popped++
		for _, c := range following[i] {
			waiting[c]--
			if waiting[c] == 0 {
				ready.push(c)
			}
		}
	}
	if int(popped) != len(tasks) {
		first := slices.IndexFunc(waiting, func(w uint32) bool { return w != 0 })
		return nil, wire.AdmissionRejection{Code: wire.RejectCyclicGanttDependencies, SubjectIdx: uint32(first)}, false
	}
	return order, wire.AdmissionRejection{}, true
}

// readyQueue 是入度归零任务的二叉最小堆，键为 (StartUs, EndUs, SortRank)；SortRank 两两不同，键是全序。
type readyQueue struct {
	tasks []wire.GanttTaskInputRow
	items []uint32
}

// less 比较两条任务的键；cmp.Compare 只返回 -1、0、1。
func (q *readyQueue) less(a, b uint32) bool {
	x, y := q.tasks[a], q.tasks[b]
	return cmp.Or(cmp.Compare(x.StartUs, y.StartUs), cmp.Compare(x.EndUs, y.EndUs), cmp.Compare(x.SortRank, y.SortRank)) == -1
}

func (q *readyQueue) push(task uint32) {
	q.items = append(q.items, task)
	for i := len(q.items) - 1; i != 0; {
		parent := (i - 1) / 2
		if !q.less(q.items[i], q.items[parent]) {
			return
		}
		q.items[i], q.items[parent] = q.items[parent], q.items[i]
		i = parent
	}
}

func (q *readyQueue) pop() uint32 {
	top := q.items[0]
	last := len(q.items) - 1
	q.items[0] = q.items[last]
	q.items = q.items[:last]
	for i := 0; ; {
		child := 2*i + 1
		if child >= last {
			return top
		}
		if right := child + 1; right < last && q.less(q.items[right], q.items[child]) {
			child = right
		}
		if !q.less(q.items[child], q.items[i]) {
			return top
		}
		q.items[i], q.items[child] = q.items[child], q.items[i]
		i = child
	}
}

// resourceSeg 是某台设备或某位人员上的一段占用；local 是它在所属任务里的 0 基段号，multi 表示所属任务不止一段。
type resourceSeg struct {
	startUs, endUs int64
	order          uint32
	task           uint32
	local          uint32
	multi          bool
}

// control 是一条控制前驱候选：前驱的释放时刻、前驱的拓扑序号，以及选中后输出的那条边。
type control struct {
	endUs int64
	order uint32
	edge  wire.GanttCriticalEdgeRow
}

// visit 是回溯走到的状态：任务，以及是否经它的某一段到达（多段任务被资源边接上时为真）。
type visit struct {
	task   uint32
	hasSeg bool
	seg    uint32
}

// projectGantt 按资源分桶求设备与人员前驱，再从汇点逆序回溯出关键链。
func projectGantt(req wire.ProjectRequest, order []uint32, opCaps []uint8) wire.ProjectResponse {
	tasks := req.GanttTasks
	machines := make([][]resourceSeg, req.MachineCount)
	operators := make([][]resourceSeg, req.OperatorCount)
	for i, t := range tasks {
		for local, s := range req.GanttSegments[t.SegOffset : t.SegOffset+t.SegCount] {
			seg := resourceSeg{startUs: s.StartUs, endUs: s.EndUs, order: order[i], task: uint32(i), local: uint32(local), multi: t.SegCount > 1}
			if s.HasMachine {
				machines[s.MachineIdx] = append(machines[s.MachineIdx], seg)
			}
			if s.HasOperator {
				operators[s.OperatorIdx] = append(operators[s.OperatorIdx], seg)
			}
		}
	}
	resourcePrev := make([][]control, len(tasks))
	appendResourcePrev(resourcePrev, machines, nil, wire.GanttEdgeMachine)
	appendResourcePrev(resourcePrev, operators, opCaps, wire.GanttEdgeOperator)

	var chainRev []uint32
	var edgesRev []wire.GanttCriticalEdgeRow
	visited := map[visit]bool{}
	controls := make([]taskControls, len(tasks))
	for cur := (visit{task: sinkTask(tasks, order)}); ; {
		chainRev = append(chainRev, cur.task)
		visited[cur] = true
		c := &controls[cur.task]
		if c.best == nil {
			*c = newTaskControls(req, order, resourcePrev, cur.task)
		}
		edge, ok := c.pick(cur, visited)
		if !ok {
			break
		}
		edgesRev = append(edgesRev, edge)
		cur = visit{task: edge.FromTaskIdx, hasSeg: edge.HasFromSegment, seg: edge.FromSegment}
	}

	var resp wire.ProjectResponse
	onChain := make([]bool, len(tasks))
	for i := len(chainRev) - 1; i >= 0; i-- {
		if task := chainRev[i]; !onChain[task] {
			onChain[task] = true
			resp.GanttCriticalTasks = append(resp.GanttCriticalTasks, wire.GanttCriticalTaskRow{TaskIdx: task})
		}
	}
	slices.Reverse(edgesRev)
	resp.GanttCriticalEdges = edgesRev
	return resp
}

// ganttCandidate 是已释放且满足饱和解除条件的前驱段及其禁止任务集（长度 1..K）：
// 仅当目标段所属任务不在 forbid[:forbidN] 中时，seg 才满足“排除目标任务自身后并发活跃深度 >= K”的饱和解除条件。
type ganttCandidate struct {
	seg     resourceSeg
	forbid  [calendar.MaxOperatorMachines]uint32
	forbidN uint8
}

func (c *ganttCandidate) forbids(task uint32) bool {
	for i := range c.forbidN {
		if c.forbid[i] == task {
			return true
		}
	}
	return false
}

// pushGanttCandidate 把更晚的合格候选 next 放到降序候选池首部，并裁掉被更晚候选完全遮蔽的旧项：
// 设 blocked 为前面全部候选都禁止的任务集（初值为 next.forbid，至多 K 个）；仅保留能严格缩小 blocked 的旧项，
// blocked 归空即止，因此池长恒不超过 K+1（K=1 时即为最晚段与异任务最晚段两项）。
func pushGanttCandidate(pool []ganttCandidate, next ganttCandidate) []ganttCandidate {
	blocked := next.forbid
	blockedN := next.forbidN
	out := [calendar.MaxOperatorMachines + 1]ganttCandidate{next}
	outN := 1
	for i := range pool {
		if blockedN == 0 {
			break
		}
		var remain [calendar.MaxOperatorMachines]uint32
		var remainN uint8
		for j := range blockedN {
			if pool[i].forbids(blocked[j]) {
				remain[remainN] = blocked[j]
				remainN++
			}
		}
		if remainN < blockedN {
			out[outN] = pool[i]
			outN++
			blocked, blockedN = remain, remainN
		}
	}
	return append(pool[:0], out[:outN]...)
}

// ganttActiveSet 按确定性切片维护当前在 t⁻ 时刻活跃的不同任务及其段数，供 K > 1 饱和判定使用（绝不遍历 map）。
type ganttActiveSet struct {
	tasks  []uint32
	counts []int
	pos    map[uint32]int
}

func (a *ganttActiveSet) add(task uint32) {
	if p, ok := a.pos[task]; ok {
		a.counts[p]++
		return
	}
	a.pos[task] = len(a.tasks)
	a.tasks = append(a.tasks, task)
	a.counts = append(a.counts, 1)
}

func (a *ganttActiveSet) remove(task uint32) {
	p := a.pos[task]
	if a.counts[p] > 1 {
		a.counts[p]--
		return
	}
	last := len(a.tasks) - 1
	moved := a.tasks[last]
	a.tasks[p] = moved
	a.counts[p] = a.counts[last]
	a.pos[moved] = p
	a.tasks = a.tasks[:last]
	a.counts = a.counts[:last]
	delete(a.pos, task)
}

// appendResourcePrev 为一类资源的每个桶里的每一段找资源前驱，追加到所属任务的候选表里：同一资源上、在本段开始时或之前
// 已释放、属于别的任务且在前驱段结束瞬间（排除本任务自身）并发活跃不同任务数达 >= cap 的段中 (EndUs, 拓扑序号, 段号)
// 最大的那段。设备恒 cap=1（caps 为 nil）；人员取静态目录容量，Missing（cap=0）不生成未证饱和边。
//
// 各桶按资源下标升序处理，桶内按 (StartUs, EndUs, 拓扑序号, 段号) 升序处理，候选表里的先后即由此而来。
// 段都是正时长：本段终点晚于起点，released 不会越过 byEnd 末尾；对已释放段 t = fin.endUs <= cur.startUs，
// 故 entered 必停在当前段下标之前、exited 必停在 released 之前，均不会越界。
func appendResourcePrev(prev [][]control, buckets [][]resourceSeg, caps []uint8, kind wire.GanttEdgeKind) {
	for idx, byStart := range buckets {
		cap := uint8(1)
		if caps != nil {
			cap = caps[idx]
		}
		if cap == 0 {
			continue
		}
		slices.SortFunc(byStart, func(a, b resourceSeg) int {
			return cmp.Or(cmp.Compare(a.startUs, b.startUs), cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.order, b.order), cmp.Compare(a.local, b.local))
		})
		byEnd := slices.Clone(byStart)
		slices.SortFunc(byEnd, func(a, b resourceSeg) int {
			return cmp.Or(cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.order, b.order), cmp.Compare(a.local, b.local))
		})
		pool := make([]ganttCandidate, 0, int(cap)+1)
		var active ganttActiveSet
		if cap > 1 {
			active.pos = map[uint32]int{}
		}
		released, entered, exited := 0, 0, 0
		for _, cur := range byStart {
			for ; byEnd[released].endUs <= cur.startUs; released++ {
				fin := byEnd[released]
				cand := ganttCandidate{seg: fin, forbid: [calendar.MaxOperatorMachines]uint32{fin.task}, forbidN: 1}
				if cap > 1 {
					t := fin.endUs
					for ; byStart[entered].startUs < t; entered++ {
						active.add(byStart[entered].task)
					}
					for ; byEnd[exited].endUs < t; exited++ {
						active.remove(byEnd[exited].task)
					}
					if len(active.tasks) < int(cap) {
						continue
					}
					if len(active.tasks) == int(cap) {
						copy(cand.forbid[:], active.tasks)
						cand.forbidN = uint8(len(active.tasks))
					}
				}
				pool = pushGanttCandidate(pool, cand)
			}
			for i := range pool {
				if !pool[i].forbids(cur.task) {
					prev[cur.task] = append(prev[cur.task], resourceControl(pool[i].seg, cur, kind))
					break
				}
			}
		}
	}
}

// resourceControl 是段 fin 释放后接上段 cur 的资源边候选；单段任务一侧不带段号。
func resourceControl(fin, cur resourceSeg, kind wire.GanttEdgeKind) control {
	return control{endUs: fin.endUs, order: fin.order, edge: wire.GanttCriticalEdgeRow{
		FromTaskIdx: fin.task, ToTaskIdx: cur.task, EdgeKind: kind,
		HasFromSegment: fin.multi, FromSegment: fin.local,
		HasToSegment: cur.multi, ToSegment: cur.local,
	}}
}

// taskControls 是一条任务的控制前驱候选。cands 按 (EndUs, 拓扑序号, 收集先后) 升序，下标越大越优先；候选按它接在
// 本任务的第几段分桶，不带段号的边 ToSegment 为 0、落在 0 号桶，任何段上界下都可用。below[i] 是与第 i 条同桶的下一条
// 更低优先的候选，没有为 -1。best 是各桶尾下标的最大值线段树：best[1] 为根，结点 v 的孩子是 2v 与 2v+1，叶子在后一半，
// 空桶为 -1。
type taskControls struct {
	cands []control
	below []int
	best  []int
}

// newTaskControls 收集任务的控制前驱候选：工艺前驱（按前驱表顺序）、设备前驱、人员前驱，按 (EndUs, 拓扑序号) 稳定升序排，
// 再分桶建树。叶子数取大于段数的最小 2 的幂，于是 0 号到末段号的桶都有叶子；单段任务的段号恒为 0。
func newTaskControls(req wire.ProjectRequest, order []uint32, resourcePrev [][]control, task uint32) taskControls {
	t := req.GanttTasks[task]
	var cands []control
	for _, p := range req.GanttPredecessors[t.PredOffset : t.PredOffset+t.PredCount] {
		pt := req.GanttTasks[p.PredTaskIdx]
		// 合并外协组的各道工序起止都相同，组内的工艺前驱照样可以控制后道。
		if pt.EndUs <= t.StartUs || (pt.StartUs == t.StartUs && pt.EndUs == t.EndUs) {
			cands = append(cands, control{endUs: pt.EndUs, order: order[p.PredTaskIdx], edge: wire.GanttCriticalEdgeRow{
				FromTaskIdx: p.PredTaskIdx, ToTaskIdx: task, EdgeKind: wire.GanttEdgeProcess,
			}})
		}
	}
	cands = append(cands, resourcePrev[task]...)
	slices.SortStableFunc(cands, func(a, b control) int {
		return cmp.Or(cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.order, b.order))
	})
	size := 1
	for s := t.SegCount; s != 0; s /= 2 {
		size *= 2
	}
	c := taskControls{cands: cands, below: make([]int, len(cands)), best: make([]int, 2*size)}
	for v := range c.best {
		c.best[v] = -1
	}
	for i, cand := range cands {
		leaf := c.leaf(cand.edge.ToSegment)
		c.below[i], c.best[leaf] = c.best[leaf], i
	}
	for v := size - 1; v != 0; v-- {
		c.best[v] = max(c.best[2*v], c.best[2*v+1])
	}
	return c
}

// leaf 是 b 号桶的叶子结点。
func (c *taskControls) leaf(b uint32) int {
	return len(c.best)/2 + int(b)
}

// pick 取可用候选里下标最大的一条：经第 cur.seg 段到达时只看 0 号到 cur.seg 号桶，否则看全部桶。查到的桶尾候选一律出桶：
// 前驱状态已访问的以后也不可用，选中那条的前驱状态随即被访问。
func (c *taskControls) pick(cur visit, visited map[visit]bool) (wire.GanttCriticalEdgeRow, bool) {
	top := 1
	if cur.hasSeg {
		top = c.leaf(cur.seg)
	}
	for {
		i := c.prefixMax(top)
		if i < 0 {
			return wire.GanttCriticalEdgeRow{}, false
		}
		e := c.cands[i].edge
		c.pop(i)
		if !visited[visit{task: e.FromTaskIdx, hasSeg: e.HasFromSegment, seg: e.FromSegment}] {
			return e, true
		}
	}
}

// prefixMax 是结点 v 所管的桶及其左侧全部桶里最大的桶尾下标：从 v 向根走，凡是右孩子就并上它的左兄弟。
func (c *taskControls) prefixMax(v int) int {
	best := c.best[v]
	for ; v != 1; v /= 2 {
		if v%2 == 1 {
			best = max(best, c.best[v-1])
		}
	}
	return best
}

// pop 把第 i 条候选从它的桶尾移走，再沿叶子向根更新最大值。
func (c *taskControls) pop(i int) {
	v := c.leaf(c.cands[i].edge.ToSegment)
	c.best[v] = c.below[i]
	for v /= 2; v != 0; v /= 2 {
		c.best[v] = max(c.best[2*v], c.best[2*v+1])
	}
}

// sinkTask 是 (EndUs, 拓扑序号) 最大的任务；拓扑序号两两不同，最大者唯一。
func sinkTask(tasks []wire.GanttTaskInputRow, order []uint32) uint32 {
	sink := uint32(0)
	for i, t := range tasks {
		if cmp.Or(cmp.Compare(t.EndUs, tasks[sink].EndUs), cmp.Compare(order[i], order[sink])) == 1 {
			sink = uint32(i)
		}
	}
	return sink
}
