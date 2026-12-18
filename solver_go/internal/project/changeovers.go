package project

import (
	"cmp"
	"math"
	"slices"

	"aps/solver_go/internal/wire"
)

// 换型（BitChangeovers）。一个来源是一侧完整的设备占用：每条安排是一台设备上的一段正时长自制占用（无设备时只知时刻）。
// 每台设备的安排按 (起点, 终点, 来源内排序名次) 排成窗口无关的序列；机内相邻两段工序不同、工种都已知且不同，即一次已知切换。
// 同一设备、工序与起止的安排是同一个物理占用（预约段与其后记录在同一时段的报工段），冲突只在物理占用之间算一次。
//
// 一次扫描取一个来源、一个半开窗口（或整条序列）与一组范围工序：起点落在窗口内、工序在范围内的机上安排是成员；成员与它的
// 机内直接前驱（不论在不在窗口或范围内），连同起点早于窗口终点的无设备安排，是这次扫描要读的证据。证据缺设备或缺工种、
// 或卷入同机不同工序的重叠时，切换数未知；无设备安排可能排在任何成员之前，于是有它时不出任何切换。

// chgSource 是一个来源的窗口无关序列，安排下标都是来源内下标。
type chgSource struct {
	rows     []wire.ChgArrangementRow
	machines []chgMachine // 有安排的设备，按各自首条安排的输入序
	unplaced []uint32     // 无设备安排，按输入序
	// group[i] 是与安排 i 同一物理占用的首个输入下标，即该物理占用的组代表；以下三张表都按组代表下标记。
	group      []uint32
	conflicted []bool // 该物理占用是某条冲突的一端
	rowActual  []bool // 该物理占用含保存行持有的报工实占段
	background []bool // 该物理占用含没有保存行持有的历史实占段
	changed    []bool // changed[i]：安排 i 与它的机内直接前驱是一次已知切换
	// 扫描戳记：relevant[i] 等于当次扫描号表示安排 i 是这次要读的证据，evidence[g] 表示物理占用 g 已被这次扫描咨询。
	relevant []uint32
	evidence []uint32
}

// chgMachine 是一台设备的序列：seq 是安排下标，starts 是对应起点；conflicts 是本机物理证人之间的重叠，按序列中的发现序。
type chgMachine struct {
	seq       []uint32
	starts    []int64
	conflicts []wire.ChgConflictRow
}

// admitChangeovers 一趟核对换型的全部输入表：来源与扫描的计数之和恰好铺满安排表与范围工序表；每条安排正时长、工序与设备
// 下标合格、缺工种时工种下标为 0、种类合法，来源内排序名次是 0..n-1 的排列；每次扫描的来源存在、窗口下标合格，范围工序
// 下标合格且严格升序。通过后下游直接按前缀和切片与索引。
func admitChangeovers(req *wire.ProjectRequest) (wire.AdmissionRejection, bool) {
	arrangements, scopes := 0, 0
	for _, s := range req.ChgSources {
		arrangements += int(s.ArrangementCount)
	}
	for _, s := range req.ChgScans {
		scopes += int(s.ScopeCount)
	}
	if arrangements != len(req.ChgArrangements) || scopes != len(req.ChgScopeOperations) {
		return wire.AdmissionRejection{Code: wire.RejectMalformedBody}, false
	}
	offset := 0
	for _, s := range req.ChgSources {
		rows := req.ChgArrangements[offset : offset+int(s.ArrangementCount)]
		ranked := make([]bool, len(rows))
		for i, r := range rows {
			if r.EndUs <= r.StartUs || r.OperationIdx >= req.ChgOperationCount ||
				invalidSlot(r.HasMachine, r.MachineIdx, req.MachineCount) || (!r.HasType && r.TypeIdx != 0) ||
				r.Kind > wire.ChgArrangementBackground || int(r.SortRank) >= len(rows) || ranked[r.SortRank] {
				return wire.AdmissionRejection{Code: wire.RejectInvalidChgArrangement, SubjectIdx: uint32(offset + i)}, false
			}
			ranked[r.SortRank] = true
		}
		offset += len(rows)
	}
	scope := 0
	for i, s := range req.ChgScans {
		if s.SourceIdx >= uint32(len(req.ChgSources)) || invalidSlot(s.HasWindow, s.WindowIdx, uint32(len(req.Windows))) {
			return wire.AdmissionRejection{Code: wire.RejectInvalidChgScan, SubjectIdx: uint32(i)}, false
		}
		ops := req.ChgScopeOperations[scope : scope+int(s.ScopeCount)]
		for j, op := range ops {
			if op.OperationIdx >= req.ChgOperationCount || (j > 0 && op.OperationIdx <= ops[j-1].OperationIdx) {
				return wire.AdmissionRejection{Code: wire.RejectInvalidChgScopeOperation, SubjectIdx: uint32(scope + j)}, false
			}
		}
		scope += len(ops)
	}
	return wire.AdmissionRejection{}, true
}

// projectChangeovers 为每个来源建一次窗口无关的序列，再按扫描顺序逐次扫描，把结果首尾相接追加进 resp 的 Chg* 表。
// 不带窗口的扫描读整条序列：半开窗口取 (MinInt64, MaxInt64)，准入保证每条安排的起点都小于 MaxInt64。
func projectChangeovers(req *wire.ProjectRequest, resp *wire.ProjectResponse) {
	sources := make([]chgSource, len(req.ChgSources))
	offset := 0
	for k, s := range req.ChgSources {
		sources[k] = newChgSource(req.ChgArrangements[offset : offset+int(s.ArrangementCount)])
		offset += int(s.ArrangementCount)
	}
	sc := chgScanner{
		scope:   make([]uint32, req.ChgOperationCount),
		covered: make([]uint32, req.ChgOperationCount),
		unknown: make([]uint32, req.ChgOperationCount),
	}
	scope := 0
	for i, s := range req.ChgScans {
		window := wire.WindowInputRow{StartUs: math.MinInt64, EndExclUs: math.MaxInt64}
		if s.HasWindow {
			window = req.Windows[s.WindowIdx]
		}
		ops := req.ChgScopeOperations[scope : scope+int(s.ScopeCount)]
		scope += len(ops)
		sc.scan(&sources[s.SourceIdx], ops, window, uint32(i)+1, resp)
	}
}

// newChgSource 按输入序分出设备与无设备安排、物理占用的组代表与实绩种类，再把每台设备的安排排成序列，标出已知切换与冲突。
func newChgSource(rows []wire.ChgArrangementRow) chgSource {
	n := len(rows)
	src := chgSource{
		rows: rows, group: make([]uint32, n), conflicted: make([]bool, n), rowActual: make([]bool, n),
		background: make([]bool, n), changed: make([]bool, n), relevant: make([]uint32, n), evidence: make([]uint32, n),
	}
	bucket := map[uint32]int{}
	first := map[[4]int64]uint32{}
	for i, r := range rows {
		idx := uint32(i)
		machine := int64(-1)
		if r.HasMachine {
			machine = int64(r.MachineIdx)
			k, ok := bucket[r.MachineIdx]
			if !ok {
				k = len(src.machines)
				bucket[r.MachineIdx] = k
				src.machines = append(src.machines, chgMachine{})
			}
			src.machines[k].seq = append(src.machines[k].seq, idx)
		} else {
			src.unplaced = append(src.unplaced, idx)
		}
		occupancy := [4]int64{machine, int64(r.OperationIdx), r.StartUs, r.EndUs}
		g, ok := first[occupancy]
		if !ok {
			g = idx
			first[occupancy] = g
		}
		src.group[i] = g
		switch r.Kind {
		case wire.ChgArrangementReservation:
		case wire.ChgArrangementRowActual:
			src.rowActual[g] = true
		case wire.ChgArrangementBackground:
			src.background[g] = true
		}
	}
	witnessed := make([]bool, n)
	for k := range src.machines {
		m := &src.machines[k]
		slices.SortFunc(m.seq, func(a, b uint32) int {
			x, y := rows[a], rows[b]
			return cmp.Or(cmp.Compare(x.StartUs, y.StartUs), cmp.Compare(x.EndUs, y.EndUs), cmp.Compare(x.SortRank, y.SortRank))
		})
		m.starts = make([]int64, len(m.seq))
		for p, i := range m.seq {
			m.starts[p] = rows[i].StartUs
			if p > 0 {
				prev, cur := rows[m.seq[p-1]], rows[i]
				src.changed[i] = prev.HasType && cur.HasType && prev.OperationIdx != cur.OperationIdx && prev.TypeIdx != cur.TypeIdx
			}
		}
		m.conflicts = src.machineConflicts(m.seq, witnessed)
		for _, c := range m.conflicts {
			src.conflicted[src.group[c.PreviousIdx]] = true
			src.conflicted[src.group[c.CurrentIdx]] = true
		}
	}
	return src
}

// machineConflicts 按序列序扫描一台设备：每个物理占用只由它在序列中的首个安排（证人）参与。leaders 至多记两个工序互不相同、
// 终点最晚的证人（终点降序，同终点先到者在前）。新证人与工序不同的首个 leader 重叠（对方终点晚于它的起点）就记一条冲突；
// 同工序的 leader 终点比它晚时 leaders 不变，否则把它与其余工序的 leaders 重排后取前两个。leaders 的终点只增不减，
// 两个槽位足以找出终点最晚的其他工序，扫描在排序后保持线性。
func (src *chgSource) machineConflicts(seq []uint32, witnessed []bool) []wire.ChgConflictRow {
	var found []wire.ChgConflictRow
	leaders := make([]uint32, 0, 2)
	others := make([]uint32, 0, 3)
	for _, i := range seq {
		g := src.group[i]
		if witnessed[g] {
			continue
		}
		witnessed[g] = true
		r := src.rows[i]
		others = others[:0]
		sameOp, sameEnd := false, int64(0)
		for _, l := range leaders {
			if src.rows[l].OperationIdx != r.OperationIdx {
				others = append(others, l)
			} else {
				sameOp, sameEnd = true, src.rows[l].EndUs
			}
		}
		if len(others) > 0 && src.rows[others[0]].EndUs > r.StartUs {
			found = append(found, wire.ChgConflictRow{PreviousIdx: others[0], CurrentIdx: i})
		}
		if !sameOp || sameEnd <= r.EndUs {
			others = append(others, i)
			slices.SortStableFunc(others, func(a, b uint32) int { return cmp.Compare(src.rows[b].EndUs, src.rows[a].EndUs) })
			leaders = append(leaders[:0], others[:min(2, len(others))]...)
		}
	}
	return found
}

// affected 判断要读的安排 i 是否让切换数未知：缺设备、缺工种，或它的物理占用卷入冲突。
func (src *chgSource) affected(i uint32) bool {
	r := src.rows[i]
	return !r.HasMachine || !r.HasType || src.conflicted[src.group[i]]
}
