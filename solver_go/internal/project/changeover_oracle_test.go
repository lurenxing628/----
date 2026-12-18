package project

import (
	"cmp"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 换型测试共用的请求构造、可读渲染与按定义暴力计算的对拍器。对拍器逐对比较定出机内位置、物理占用与冲突对端，
// 逐条筛窗口成员，不复用被测实现的分桶排序、两槽 leaders、戳记表与二分。

const (
	chgNoMachine = -1
	chgNoType    = -1
	chgRes       = wire.ChgArrangementReservation
	chgAct       = wire.ChgArrangementRowActual
	chgBg        = wire.ChgArrangementBackground
)

// chgArr 是一条安排：设备下标（chgNoMachine 为无设备）、工序、工种（chgNoType 为缺工种）、起止与种类；排序名次由 chgInOrder 或 ranks 给出。
func chgArr(machine, op, typ int, start, end int64, kind wire.ChgArrangementKind) wire.ChgArrangementRow {
	r := wire.ChgArrangementRow{StartUs: start, EndUs: end, OperationIdx: uint32(op), Kind: kind}
	if machine != chgNoMachine {
		r.HasMachine, r.MachineIdx = true, uint32(machine)
	}
	if typ != chgNoType {
		r.HasType, r.TypeIdx = true, uint32(typ)
	}
	return r
}

// chgInOrder 让来源内排序名次等于输入序。
func chgInOrder(rows ...wire.ChgArrangementRow) []wire.ChgArrangementRow {
	for i := range rows {
		rows[i].SortRank = uint32(i)
	}
	return rows
}

// chgScanSpec 是一次扫描：来源下标、Windows 下标（-1 为整条序列）与范围工序。
type chgScanSpec struct {
	source uint32
	window int
	scope  []uint32
}

func chgRequest(machines, operations uint32, windows []wire.WindowInputRow, sources [][]wire.ChgArrangementRow, scans ...chgScanSpec) wire.ProjectRequest {
	req := wire.ProjectRequest{OutputMask: wire.BitChangeovers, MachineCount: machines, ChgOperationCount: operations, Windows: windows}
	for _, rows := range sources {
		req.ChgSources = append(req.ChgSources, wire.ChgSourceRow{ArrangementCount: uint32(len(rows))})
		req.ChgArrangements = append(req.ChgArrangements, rows...)
	}
	for _, s := range scans {
		row := wire.ChgScanRow{SourceIdx: s.source, ScopeCount: uint32(len(s.scope))}
		if s.window >= 0 {
			row.HasWindow, row.WindowIdx = true, uint32(s.window)
		}
		req.ChgScans = append(req.ChgScans, row)
		for _, op := range s.scope {
			req.ChgScopeOperations = append(req.ChgScopeOperations, wire.ChgScopeOperationRow{OperationIdx: op})
		}
	}
	return req
}

func chgWindow(start, end int64) wire.WindowInputRow {
	return wire.WindowInputRow{StartUs: start, EndExclUs: end}
}

var (
	chgStateNames    = [...]string{wire.ChgScanComplete: "complete", wire.ChgScanPartial: "partial", wire.ChgScanUnavailable: "unavailable"}
	chgConflictNames = [...]string{wire.ChgConflictExcluded: "excluded", wire.ChgConflictConfirmed: "confirmed", wire.ChgConflictUnknown: "unknown"}
)

// chgRender 把换型响应逐次扫描写成可读文本，各明细表按结果行的计数切片；切完还有剩余或不够切都写出来。
func chgRender(resp wire.ProjectResponse) string {
	var b strings.Builder
	covered, events, gaps, conflicts, consulted := resp.ChgCovered, resp.ChgEvents, resp.ChgGaps, resp.ChgConflicts, resp.ChgConsulted
	short := false
	cut := func(n uint32, have int) int {
		if int(n) > have {
			short = true
			return have
		}
		return int(n)
	}
	for i, r := range resp.ChgScanResults {
		fmt.Fprintf(&b, "scan %d %s conflict=%s events=%d machines=%d unknown=%d", i, chgStateNames[r.State],
			chgConflictNames[r.ConflictState], r.EventCount, r.ChangedMachineCount, r.UnknownCount)
		if r.ConsultedRowActuals {
			b.WriteString(" row_actuals")
		}
		if r.ConsultedBackground {
			b.WriteString(" background")
		}
		b.WriteString("\n")
		n := cut(r.CoveredCount, len(covered))
		if n > 0 {
			b.WriteString("  covered")
			for _, c := range covered[:n] {
				fmt.Fprintf(&b, " %d", c.OperationIdx)
			}
			b.WriteString("\n")
		}
		covered = covered[n:]
		n = cut(r.EventCount, len(events))
		for _, e := range events[:n] {
			fmt.Fprintf(&b, "  event %d->%d seq=%d", e.PreviousIdx, e.CurrentIdx, e.Sequence)
			if e.Conflict {
				b.WriteString(" conflict")
			}
			b.WriteString("\n")
		}
		events = events[n:]
		n = cut(r.GapCount, len(gaps))
		for _, g := range gaps[:n] {
			fmt.Fprintf(&b, "  gap %d", g.ArrangementIdx)
			if g.MissingMachine {
				b.WriteString(" machine")
			}
			if g.MissingType {
				b.WriteString(" type")
			}
			b.WriteString("\n")
		}
		gaps = gaps[n:]
		n = cut(r.ConflictCount, len(conflicts))
		for _, c := range conflicts[:n] {
			fmt.Fprintf(&b, "  conflict %d->%d\n", c.PreviousIdx, c.CurrentIdx)
		}
		conflicts = conflicts[n:]
		n = cut(r.ConsultedCount, len(consulted))
		if n > 0 {
			b.WriteString("  consulted")
			for _, c := range consulted[:n] {
				fmt.Fprintf(&b, " %d", c.ArrangementIdx)
			}
			b.WriteString("\n")
		}
		consulted = consulted[n:]
	}
	if short || len(covered)+len(events)+len(gaps)+len(conflicts)+len(consulted) != 0 {
		b.WriteString("tables do not match the counts\n")
	}
	return b.String()
}

// chgOutcome 是换型帧的可读结果：拒绝时写拒绝码与出错行下标。
func chgOutcome(req wire.ProjectRequest) string {
	resp, rejection, ok := Run(req)
	if !ok {
		return fmt.Sprintf("reject %s subject=%d\n", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	return chgRender(resp)
}

// chgSame 逐表比较两份响应的换型部分。
func chgSame(a, b wire.ProjectResponse) bool {
	return slices.Equal(a.ChgScanResults, b.ChgScanResults) && slices.Equal(a.ChgCovered, b.ChgCovered) &&
		slices.Equal(a.ChgEvents, b.ChgEvents) && slices.Equal(a.ChgGaps, b.ChgGaps) &&
		slices.Equal(a.ChgConflicts, b.ChgConflicts) && slices.Equal(a.ChgConsulted, b.ChgConsulted)
}

// chgRequireOracle 运行请求并与对拍器逐表比对。
func chgRequireOracle(t *testing.T, label string, req wire.ProjectRequest) wire.ProjectResponse {
	t.Helper()
	got, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("%s: 合法请求被拒绝 %s subject=%d", label, rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	if want := chgExpect(req); !chgSame(got, want) {
		t.Fatalf("%s: 与暴力对拍不一致\n得到:\n%s期望:\n%s", label, chgRender(got), chgRender(want))
	}
	return got
}

// chgOracleSource 是对拍器眼里的一个来源：每条安排的机内位置、物理占用代表与证人、冲突两端与已知切换，都逐对比较得出。
type chgOracleSource struct {
	rows       []wire.ChgArrangementRow
	pos        []int  // 机内位置；无设备为 -1
	rep        []int  // 物理占用的最小输入下标
	witness    []bool // 是否是本物理占用机内位置最小的一条
	machineOf  []int  // 设备首次出现的次序；无设备为 -1
	conflicts  [][2]int
	conflicted map[int]bool // 按物理占用代表
}

func chgBefore(a, b wire.ChgArrangementRow) bool {
	return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.EndUs, b.EndUs), cmp.Compare(a.SortRank, b.SortRank)) < 0
}

func chgSameOccupancy(a, b wire.ChgArrangementRow) bool {
	return a.HasMachine == b.HasMachine && a.MachineIdx == b.MachineIdx && a.OperationIdx == b.OperationIdx &&
		a.StartUs == b.StartUs && a.EndUs == b.EndUs
}

func chgNewOracleSource(rows []wire.ChgArrangementRow) chgOracleSource {
	n := len(rows)
	s := chgOracleSource{rows: rows, pos: make([]int, n), rep: make([]int, n), witness: make([]bool, n),
		machineOf: make([]int, n), conflicted: map[int]bool{}}
	var seenMachines []uint32
	for i, r := range rows {
		s.pos[i], s.machineOf[i] = -1, -1
		if r.HasMachine {
			s.pos[i] = 0
			for _, o := range rows {
				if o.HasMachine && o.MachineIdx == r.MachineIdx && chgBefore(o, r) {
					s.pos[i]++
				}
			}
			if !slices.Contains(seenMachines, r.MachineIdx) {
				seenMachines = append(seenMachines, r.MachineIdx)
			}
			s.machineOf[i] = slices.Index(seenMachines, r.MachineIdx)
		}
		s.rep[i] = i
		for j := i - 1; j >= 0; j-- {
			if chgSameOccupancy(rows[j], r) {
				s.rep[i] = j
			}
		}
	}
	for i, r := range rows {
		s.witness[i] = r.HasMachine
		for j := range rows {
			if r.HasMachine && s.rep[j] == s.rep[i] && s.pos[j] < s.pos[i] {
				s.witness[i] = false
			}
		}
	}
	// 冲突：每个证人对比机内位置在前、工序不同的证人，取终点最晚者（同终点取位置最后者），终点晚于它的起点即重叠。
	// 生成器保证同机不同工序的物理占用终点互不相同。
	for _, order := range s.machineOrders() {
		for _, i := range order {
			if !s.witness[i] {
				continue
			}
			best := -1
			for _, j := range order {
				if j == i || !s.witness[j] || s.pos[j] > s.pos[i] || rows[j].OperationIdx == rows[i].OperationIdx {
					continue
				}
				if best < 0 || rows[j].EndUs > rows[best].EndUs || (rows[j].EndUs == rows[best].EndUs && s.pos[j] > s.pos[best]) {
					best = j
				}
			}
			if best >= 0 && rows[best].EndUs > rows[i].StartUs {
				s.conflicts = append(s.conflicts, [2]int{best, i})
				s.conflicted[s.rep[best]], s.conflicted[s.rep[i]] = true, true
			}
		}
	}
	return s
}

// machineOrders 按设备首次出现的次序给出每台设备的安排，机内按位置。
func (s chgOracleSource) machineOrders() [][]int {
	var out [][]int
	for i := range s.rows {
		if s.machineOf[i] < 0 {
			continue
		}
		for len(out) <= s.machineOf[i] {
			out = append(out, nil)
		}
		out[s.machineOf[i]] = append(out[s.machineOf[i]], i)
	}
	for _, order := range out {
		slices.SortFunc(order, func(a, b int) int { return cmp.Compare(s.pos[a], s.pos[b]) })
	}
	return out
}

func (s chgOracleSource) gap(i int) bool { return !s.rows[i].HasMachine || !s.rows[i].HasType }

func (s chgOracleSource) affected(i int) bool { return s.gap(i) || s.conflicted[s.rep[i]] }

func (s chgOracleSource) changedAt(order []int, p int) bool {
	a, b := s.rows[order[p-1]], s.rows[order[p]]
	return a.HasType && b.HasType && a.OperationIdx != b.OperationIdx && a.TypeIdx != b.TypeIdx
}

// chgExpect 按定义逐次扫描。
func chgExpect(req wire.ProjectRequest) wire.ProjectResponse {
	var resp wire.ProjectResponse
	var sources []chgOracleSource
	offset := 0
	for _, src := range req.ChgSources {
		sources = append(sources, chgNewOracleSource(req.ChgArrangements[offset:offset+int(src.ArrangementCount)]))
		offset += int(src.ArrangementCount)
	}
	scopeAt := 0
	for _, scan := range req.ChgScans {
		scope := map[uint32]bool{}
		for _, op := range req.ChgScopeOperations[scopeAt : scopeAt+int(scan.ScopeCount)] {
			scope[op.OperationIdx] = true
		}
		scopeAt += int(scan.ScopeCount)
		inWindow := func(start int64) bool { return true }
		beforeEnd := func(start int64) bool { return true }
		if scan.HasWindow {
			w := req.Windows[scan.WindowIdx]
			inWindow = func(start int64) bool { return w.StartUs <= start && start < w.EndExclUs }
			beforeEnd = func(start int64) bool { return start < w.EndExclUs }
		}
		chgAppendOracleScan(&resp, sources[scan.SourceIdx], scope, inWindow, beforeEnd)
	}
	return resp
}

func chgAppendOracleScan(resp *wire.ProjectResponse, s chgOracleSource, scope map[uint32]bool, inWindow, beforeEnd func(int64) bool) {
	rows := s.rows
	relevant := map[int]bool{}
	covered := map[uint32]bool{}
	unknown := map[uint32]bool{}
	blocked := false
	for i, r := range rows {
		if !r.HasMachine && beforeEnd(r.StartUs) {
			blocked = true
			relevant[i] = true
			if scope[r.OperationIdx] && inWindow(r.StartUs) {
				covered[r.OperationIdx] = true
			}
		}
	}
	var events []wire.ChgEventRow
	machinesWithEvents := map[uint32]bool{}
	for _, order := range s.machineOrders() {
		for p, i := range order {
			r := rows[i]
			if !inWindow(r.StartUs) || !scope[r.OperationIdx] {
				continue
			}
			relevant[i], covered[r.OperationIdx] = true, true
			if p > 0 {
				relevant[order[p-1]] = true
			}
			switch {
			case blocked:
				unknown[r.OperationIdx] = true
			case p > 0:
				if s.affected(order[p-1]) {
					unknown[r.OperationIdx] = true
				}
				if s.changedAt(order, p) {
					prev := order[p-1]
					events = append(events, wire.ChgEventRow{PreviousIdx: uint32(prev), CurrentIdx: uint32(i), Sequence: uint32(p),
						Conflict: s.conflicted[s.rep[prev]] || s.conflicted[s.rep[i]]})
					machinesWithEvents[r.MachineIdx] = true
				}
			}
		}
	}
	slices.SortFunc(events, func(a, b wire.ChgEventRow) int {
		x, y := rows[a.CurrentIdx], rows[b.CurrentIdx]
		return cmp.Or(cmp.Compare(x.StartUs, y.StartUs), cmp.Compare(x.MachineIdx, y.MachineIdx), cmp.Compare(a.Sequence, b.Sequence))
	})
	relevantReps := map[int]bool{}
	for i := range rows {
		if relevant[i] {
			relevantReps[s.rep[i]] = true
		}
	}
	var scoped []wire.ChgConflictRow
	consultedReps := map[int]bool{}
	for rep := range relevantReps {
		consultedReps[rep] = true
	}
	for _, c := range s.conflicts {
		if relevantReps[s.rep[c[0]]] || relevantReps[s.rep[c[1]]] {
			scoped = append(scoped, wire.ChgConflictRow{PreviousIdx: uint32(c[0]), CurrentIdx: uint32(c[1])})
			consultedReps[s.rep[c[0]]], consultedReps[s.rep[c[1]]] = true, true
		}
	}
	incomplete := false
	var gaps []wire.ChgGapRow
	for i, r := range rows {
		if !relevant[i] || !s.affected(i) {
			continue
		}
		incomplete = true
		if covered[r.OperationIdx] {
			unknown[r.OperationIdx] = true
		}
		duplicate := false
		for j := range i {
			if relevant[j] && s.gap(j) && rows[j].OperationIdx == r.OperationIdx && rows[j].HasMachine == r.HasMachine &&
				rows[j].MachineIdx == r.MachineIdx {
				duplicate = true
			}
		}
		if s.gap(i) && !duplicate {
			gaps = append(gaps, wire.ChgGapRow{ArrangementIdx: uint32(i), MissingMachine: !r.HasMachine, MissingType: !r.HasType})
		}
	}
	if incomplete && len(unknown) == 0 {
		for i, r := range rows {
			if relevant[i] && s.affected(i) {
				unknown[r.OperationIdx] = true
			}
		}
	}
	result := wire.ChgScanResultRow{
		ChangedMachineCount: uint32(len(machinesWithEvents)), UnknownCount: uint32(len(unknown)),
		CoveredCount: uint32(len(covered)), EventCount: uint32(len(events)), GapCount: uint32(len(gaps)),
		ConflictCount: uint32(len(scoped)), ConsultedCount: uint32(len(consultedReps)),
	}
	placed := slices.ContainsFunc(rows, func(r wire.ChgArrangementRow) bool { return r.HasMachine })
	if incomplete {
		result.State = wire.ChgScanUnavailable
		if placed {
			result.State = wire.ChgScanPartial
		}
	}
	if len(scoped) > 0 {
		result.ConflictState = wire.ChgConflictConfirmed
	} else if blocked {
		result.ConflictState = wire.ChgConflictUnknown
	}
	for i, r := range rows {
		if consultedReps[s.rep[i]] {
			result.ConsultedRowActuals = result.ConsultedRowActuals || r.Kind == chgAct
			result.ConsultedBackground = result.ConsultedBackground || r.Kind == chgBg
		}
	}
	resp.ChgScanResults = append(resp.ChgScanResults, result)
	for _, op := range slices.Sorted(maps.Keys(covered)) {
		resp.ChgCovered = append(resp.ChgCovered, wire.ChgCoveredRow{OperationIdx: op})
	}
	resp.ChgEvents = append(resp.ChgEvents, events...)
	resp.ChgGaps = append(resp.ChgGaps, gaps...)
	resp.ChgConflicts = append(resp.ChgConflicts, scoped...)
	for i := range rows {
		if consultedReps[i] {
			resp.ChgConsulted = append(resp.ChgConsulted, wire.ChgConsultedRow{ArrangementIdx: uint32(i)})
		}
	}
}
