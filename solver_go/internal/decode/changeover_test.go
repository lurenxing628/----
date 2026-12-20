package decode

import (
	"cmp"
	"slices"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/slot"
	"aps/solver_go/internal/wire"
)

func TestTypeTransition(t *testing.T) {
	for _, c := range []struct {
		prevType, nextType int64
		want               int32
	}{
		{0, 1, 1},
		{1, 0, 1},
		{0, 0, 0},
		{-1, 0, 0},
		{0, -1, 0},
		{-1, -1, 0},
	} {
		if got := typeTransition(c.prevType, c.nextType); got != c.want {
			t.Fatalf("typeTransition%v = %d", c, got)
		}
	}
}

// entry 构造一段工种邻接表行（归属工序由 recordMachine 写）。
func entry(startUs, endUs, opID, workType int64) typeEntry {
	return typeEntry{startUs: startUs, endUs: endUs, opID: opID, workType: workType}
}

// TestInsertionPenalty：插入点两侧的新切换减去原相邻切换；未知工种（-1）的邻居不算。
func TestInsertionPenalty(t *testing.T) {
	d := decoder{done: []bool{true}, machineTypes: [][]typeEntry{{entry(0, 10, 2, 0), entry(20, 30, 4, 1), entry(40, 50, 6, -1)}}}
	for _, c := range []struct {
		row  typeEntry
		want int32
	}{
		{entry(10, 20, 9, 0), 0},  // 0 | 0 | 1：新增 0→0、0→1，原有 0→1
		{entry(10, 20, 11, 2), 1}, // 0 | 2 | 1
		{entry(-10, 0, 13, 1), 1}, // 最前：1→0
		{entry(-10, 0, 15, 0), 0}, // 最前：0→0
		{entry(30, 40, 17, 0), 1}, // 1 | 0 | 未知
		{entry(60, 70, 19, 1), 0}, // 最后：前段未知
	} {
		if got, pending := d.insertionPenalty(0, c.row.startUs, c.row.endUs, c.row.opID, c.row.workType); got != c.want || pending != -1 {
			t.Fatalf("insertionPenalty(%+v) = (%d,%d)，应为 (%d,-1)", c.row, got, pending, c.want)
		}
	}
	d.machineTypes[0] = nil
	check := func(want, owner int32) {
		t.Helper()
		if got, pending := d.insertionPenalty(0, 0, 1, 1, 0); got != want || pending != owner {
			t.Fatalf("换型增量和待激活右邻 (%d,%d)，应为 (%d,%d)", got, pending, want, owner)
		}
	}
	check(0, -1)
	d.recordMachine(0, 4, 5, 3, 1, -1)
	check(0, -1)
	d.done[0] = false
	d.recordMachine(0, 2, 3, 2, 1, 0)
	check(0, 0)
	d.done[0] = true
	check(1, -1)
}

// changeoverRef 是最终换型统计的朴素口径：段按录入顺序列出，并入与已有段键都不同的背景后按 (起, 止, OpID) 稳定排序；进入结果段的
// 已知工种切换各记一次。
func changeoverRef(rows []typeEntry, result []bool, bg []wire.SolveChangeoverBgRow) uint32 {
	type seg struct {
		e      typeEntry
		result bool
	}
	byKey := func(a, b seg) int {
		return cmp.Or(cmp.Compare(a.e.startUs, b.e.startUs), cmp.Compare(a.e.endUs, b.e.endUs), cmp.Compare(a.e.opID, b.e.opID))
	}
	var segs []seg
	for k, e := range rows {
		segs = append(segs, seg{e, result[k]})
	}
	existing := len(segs)
	for _, b := range bg {
		s := seg{e: entry(b.StartUs, b.EndUs, b.OpID, workType(b.HasWorkType, b.WorkTypeIdx))}
		if !slices.ContainsFunc(segs[:existing], func(x seg) bool { return byKey(x, s) == 0 }) {
			segs = append(segs, s)
		}
	}
	slices.SortStableFunc(segs, byKey)
	total := uint32(0)
	for k := 1; k < len(segs); k++ {
		if segs[k].result && typeTransition(segs[k-1].e.workType, segs[k].e.workType) == 1 {
			total++
		}
	}
	return total
}

// TestCountChangeoversMatchesReference：随机录入（键在小格上大量重合；每趟 OpID 1..3 各定一个工种与归属，归属工序或已完成、或未
// 完成、或没有）与同口径的随机背景，统一邻接表逐台等于朴素口径；同键段、背景去重与插入、非结果段都要充分出现。
func TestCountChangeoversMatchesReference(t *testing.T) {
	req := world{machines: 2}.request()
	r := splitMix{state: 41}
	var hits struct{ sameKey, deduped, inserted, nonResult, counted int }
	for range 1000 {
		var typeOf [4]int64
		var ownerOf [4]int32
		for id := 1; id <= 3; id++ {
			typeOf[id], ownerOf[id] = int64(r.below(4))-1, int32(id-1)
			if r.chance(4) {
				ownerOf[id] = -1
			}
		}
		req.SolveChangeoverBg = nil
		for range r.below(5) {
			start, id := int64(r.below(4)), 1+r.below(3)
			b := wire.SolveChangeoverBgRow{MachineIdx: uint32(r.below(2)), OpID: int64(id), StartUs: start, EndUs: start + int64(1+r.below(2))}
			if typeOf[id] >= 0 {
				b.HasWorkType, b.WorkTypeIdx = true, uint32(typeOf[id])
			}
			req.SolveChangeoverBg = append(req.SolveChangeoverBg, b)
		}
		card := cardOf(t, &req)
		d := decoder{c: card, machineTypes: make([][]typeEntry, card.ResourceCount()), done: make([]bool, 3)}
		d.injectChangeoverBg()
		for k := range d.done {
			d.done[k] = r.chance(2)
		}
		rows := make([][]typeEntry, 2)
		results := make([][]bool, 2)
		for range r.below(10) {
			m, start, id := r.below(2), int64(r.below(4)), 1+r.below(3)
			e := entry(start, start+int64(1+r.below(2)), int64(id), typeOf[id])
			owner := ownerOf[id]
			d.recordMachine(model.ResourceID(m), e.startUs, e.endUs, e.opID, e.workType, owner)
			rows[m] = append(rows[m], e)
			results[m] = append(results[m], owner >= 0 && d.done[owner])
			if owner < 0 || !d.done[owner] {
				hits.nonResult++
			}
		}
		want := uint32(0)
		for m := range 2 {
			bg := card.ChangeoverBg(model.ResourceID(m))
			want += changeoverRef(rows[m], results[m], bg)
			for _, b := range bg {
				if slices.ContainsFunc(rows[m], func(e typeEntry) bool {
					return compareSpan(e, b.StartUs, b.EndUs, b.OpID) == 0
				}) {
					hits.deduped++
				} else {
					hits.inserted++
				}
			}
			for k, e := range rows[m] {
				if slices.ContainsFunc(rows[m][:k], func(x typeEntry) bool { return compareSpan(x, e.startUs, e.endUs, e.opID) == 0 }) {
					hits.sameKey++
				}
			}
		}
		if got := d.countChangeovers(); got != want {
			t.Fatalf("换型 %d，朴素口径 %d：录入 %+v，结果段 %v，背景 %+v", got, want, rows, results, req.SolveChangeoverBg)
		}
		hits.counted += int(want)
	}
	t.Logf("覆盖 %+v", hits)
	if hits.sameKey < 100 || hits.deduped < 50 || hits.inserted < 100 || hits.nonResult < 200 || hits.counted < 200 {
		t.Fatalf("覆盖不足：%+v", hits)
	}
}

// TestCountChangeovers：可读例子。机台 0 的段乱序录入；只有进入结果段的切换计数；背景与已有段键相同则去重，否则插入。
func TestCountChangeovers(t *testing.T) {
	req := world{machines: 2}.request()
	req.SolveChangeoverBg = []wire.SolveChangeoverBgRow{
		{MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 1, OpID: 3, StartUs: 20, EndUs: 30},
		{MachineIdx: 1, HasWorkType: true, WorkTypeIdx: 1, OpID: 8, StartUs: 1, EndUs: 2},
	}
	run := func(machine0, machine1 []typeEntry, resultOwner []bool) uint32 {
		card := cardOf(t, &req)
		d := decoder{c: card, machineTypes: make([][]typeEntry, card.ResourceCount()), done: resultOwner}
		d.injectChangeoverBg()
		for m, rows := range [][]typeEntry{machine0, machine1} {
			for _, e := range rows {
				d.recordMachine(model.ResourceID(m), e.startUs, e.endUs, e.opID, e.workType, e.owner)
			}
		}
		return d.countChangeovers()
	}
	owned := func(e typeEntry, owner int32) typeEntry {
		e.owner = owner
		return e
	}
	// 工序 0、2、3 已完成（结果段），工序 1 未完成；归属 -1 是没有命中的范围外占用。
	done := []bool{true, false, true, true}
	machine0 := []typeEntry{
		owned(entry(30, 40, 4, 0), 3), owned(entry(0, 10, 1, 0), -1), owned(entry(20, 30, 3, 1), 2), owned(entry(10, 20, 2, 1), 0),
	}
	if got := run(machine0, nil, done); got != 2 {
		t.Fatalf("机台 0 换型 %d，应为 2（1→2 与 3→4）", got)
	}
	// 背景 (OpID 9, 5..10) 插在 1 与 2 之间：1→9 不是结果段，9→2 同工种，换型只剩 3→4。
	req.SolveChangeoverBg = append(req.SolveChangeoverBg, wire.SolveChangeoverBgRow{
		MachineIdx: 0, HasWorkType: true, WorkTypeIdx: 1, OpID: 9, StartUs: 5, EndUs: 10,
	})
	if got := run(machine0, nil, done); got != 1 {
		t.Fatalf("加背景后换型 %d，应为 1", got)
	}
	// 归属未完成工序的段不是结果段。
	if got := run([]typeEntry{owned(entry(0, 1, 1, 0), 0), owned(entry(1, 2, 2, 1), 1)}, nil, done); got != 0 {
		t.Fatalf("未完成工序的段换型 %d，应为 0", got)
	}
	// 机台 1 只有背景：没有结果段，不计数；有结果段时与背景之间的切换计数。
	if got := run(nil, []typeEntry{owned(entry(2, 3, 5, 0), 0)}, done); got != 1 {
		t.Fatalf("机台 1 换型 %d，应为 1", got)
	}
	if got := run(nil, []typeEntry{owned(entry(0, 1, 5, 0), 0)}, done); got != 0 {
		t.Fatalf("结果段在背景之前时换型 %d，应为 0", got)
	}
}

// TestPreferBlock：自动派工的阻塞归因与放置顺序无关：越出窗口一旦出现就定下；越截止优先已证、已证里取完工最早；未证越截止也压过
// 日历耗尽；日历耗尽只在还没有归因时记。
func TestPreferBlock(t *testing.T) {
	unproven := slot.Slot{Outcome: slot.DeadlineExceeded}
	proven := func(end int64) slot.Slot {
		return slot.Slot{Outcome: slot.DeadlineExceeded, EndProven: true, EndUs: end}
	}
	calendarSlot := slot.Slot{Outcome: slot.CalendarExhausted}
	window := slot.Slot{Outcome: slot.Placed, EndProven: true, EndUs: 99}
	type step struct {
		s    slot.Slot
		kind blockKind
	}
	for _, c := range []struct {
		name      string
		steps     []step
		wantKind  blockKind
		wantProof bool
		wantEnd   int64
	}{
		{"只有未证越截止", []step{{unproven, blockDeadline}}, blockDeadline, false, 0},
		{"已证后来了未证", []step{{proven(10), blockDeadline}, {unproven, blockDeadline}}, blockDeadline, true, 10},
		{"未证后来了已证", []step{{unproven, blockDeadline}, {proven(12), blockDeadline}}, blockDeadline, true, 12},
		{"两个已证取早", []step{{proven(12), blockDeadline}, {proven(10), blockDeadline}, {proven(11), blockDeadline}}, blockDeadline, true, 10},
		{"日历耗尽后越截止", []step{{calendarSlot, blockCalendar}, {unproven, blockDeadline}}, blockDeadline, false, 0},
		{"越截止后日历耗尽", []step{{proven(10), blockDeadline}, {calendarSlot, blockCalendar}}, blockDeadline, true, 10},
		{"只有日历耗尽", []step{{calendarSlot, blockCalendar}, {calendarSlot, blockCalendar}}, blockCalendar, false, 0},
		{"越截止后越出窗口", []step{{proven(10), blockDeadline}, {window, blockWindow}, {proven(5), blockDeadline}}, blockWindow, true, 99},
		{"越出窗口后日历耗尽", []step{{window, blockWindow}, {calendarSlot, blockCalendar}}, blockWindow, true, 99},
	} {
		var cur slot.Slot
		kind := blockNone
		for _, st := range c.steps {
			cur, kind = preferBlock(cur, kind, st.s, st.kind)
		}
		if kind != c.wantKind || cur.EndProven != c.wantProof || provenEnd(cur) != c.wantEnd {
			t.Fatalf("%s：归因 %d %+v，应为 %d 已证=%v 完工=%d", c.name, kind, cur, c.wantKind, c.wantProof, c.wantEnd)
		}
	}
}

// 暂停工序在机 1 续排，机 0 的时间线不变，但进入它在机 0 上的历史段开始计费。
func TestMemoPendingRightActivation(t *testing.T) {
	req := world{machines: 2, operators: 2, types: [][2]uint32{{0, 0}, {0, 1}, {1, 1}},
		auths: [][3]int32{{0, 0, 0}, {1, 1, 0}}}.request()
	req.AutoAssign = true
	req.SolveBatches = []wire.SolveBatchRow{batch(wire.SolvePriorityNormal, monday+3), batch(wire.SolvePriorityCritical, monday)}
	req.SolveOutside = []wire.SolveOutsideRow{{OpID: 20, HasWorkType: true, WorkTypeIdx: 1, StartUs: at(monday, 10), EndUs: at(monday, 11)}}
	req.SolveOps = []wire.SolveOpRow{internalOp(0, 10, 1, 0, hourUs), released(fixed(internalOp(1, 20, 1, 1, hourUs), 1, 1), at(monday, 11))}
	finalize(&req, nil)
	card := cardOf(t, &req)
	dec := configured(&req)
	d := newDecoder(&card)
	for _, pins := range [][]Pin{nil, {{Op: 0, Machine: 0, Operator: 2}}} {
		dec.Pins = pins
		d.reset(&card, &dec)
		d.inject()
		d.initReady()
		first := d.pickCandidate()
		m := &d.activeOps[d.memoOf[0]-1]
		if first.op != 1 || !d.canReuseEstimate(m) || m.est.changeover != 0 {
			t.Fatalf("钉选 %v：首轮应先续排工序 1，工序 0 可复用且换型为零", pins)
		}
		d.dispatch(first)
		if d.canReuseEstimate(m) {
			t.Fatalf("钉选 %v：历史段已激活，旧换型不能复用", pins)
		}
		second := d.pickCandidate()
		d.dispatch(second)
		if second.internal.changeover != 1 || d.countChangeovers() != 1 {
			t.Fatalf("钉选 %v：右邻激活后派工及终评应各计一次换型，实际 %+v，换型 %d", pins, second, d.countChangeovers())
		}
	}
}
