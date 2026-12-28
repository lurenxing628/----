package project

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

type delayResMember struct {
	startUs  int64
	endUs    int64
	arrIdx   uint32
	opIdx    uint32
	isActual bool
}

type delayOpSpan struct {
	opIdx uint32
	lo    int64
	hi    int64
}

type delaySatRun struct {
	lo    int64
	hi    int64
	count uint32
}

// delayResTimeline 是单个 (SourceIdx, ResourceKind, ResourceIdx) 的预索引：
// 合并同工序段后扫描出 count >= cap 的饱和候选段，并保留原始成员用于焦点按需查共占。
type delayResTimeline struct {
	cap     uint8
	opSpans []delayOpSpan // 按 (opIdx, lo) 升序，同 opIdx 两两不相交
	satRuns []delaySatRun // 升序、互不重叠，只保留 count >= cap 的段
	members []delayResMember
	starts  []int64
	maxEnd  []int64 // 懒建：首次焦点查共占时才建线段树
}

// delayResIndex 按确定性二维切片保存每个来源的机台与人员资源时间轴。
type delayResIndex struct {
	machines  [][]*delayResTimeline // [sourceIdx][machineIdx]
	operators [][]*delayResTimeline // [sourceIdx][operatorIdx]
}

func buildDelayResIndex(req *wire.ProjectRequest, in delayInput, cal calendar.Calendar, neededSources []bool) delayResIndex {
	nSrc := len(req.DelaySources)
	machines := make([][]*delayResTimeline, nSrc)
	operators := make([][]*delayResTimeline, nSrc)

	for si := 0; si < nSrc; si++ {
		if !neededSources[si] {
			continue
		}
		srcMembers := req.DelaySourceMembers[in.sourceMemberOff[si]:in.sourceMemberOff[si+1]]
		if len(srcMembers) == 0 {
			continue
		}
		mBuckets := make([][]delayResMember, req.MachineCount)
		oBuckets := make([][]delayResMember, req.OperatorCount)
		for _, m := range srcMembers {
			a := req.Arrangements[m.ArrangementIdx]
			if a.EndUs <= a.StartUs {
				continue
			}
			mem := delayResMember{
				startUs:  a.StartUs,
				endUs:    a.EndUs,
				arrIdx:   m.ArrangementIdx,
				opIdx:    a.OpIdx,
				isActual: m.IsActual,
			}
			if a.HasMachine {
				mBuckets[a.MachineIdx] = append(mBuckets[a.MachineIdx], mem)
			}
			if a.HasOperator {
				oBuckets[a.OperatorIdx] = append(oBuckets[a.OperatorIdx], mem)
			}
		}
		machines[si] = make([]*delayResTimeline, req.MachineCount)
		for mIdx, members := range mBuckets {
			if len(members) > 0 {
				machines[si][mIdx] = newDelayResTimeline(1, members)
			}
		}
		operators[si] = make([]*delayResTimeline, req.OperatorCount)
		for oIdx, members := range oBuckets {
			if len(members) == 0 {
				continue
			}
			cap := cal.OperatorCapacity(uint32(oIdx))
			if cap == 0 {
				continue
			}
			operators[si][oIdx] = newDelayResTimeline(cap, members)
		}
	}

	return delayResIndex{machines: machines, operators: operators}
}

func newDelayResTimeline(cap uint8, members []delayResMember) *delayResTimeline {
	slices.SortFunc(members, func(a, b delayResMember) int {
		return cmp.Or(cmp.Compare(a.startUs, b.startUs), cmp.Compare(a.endUs, b.endUs), cmp.Compare(a.arrIdx, b.arrIdx))
	})
	starts := make([]int64, len(members))
	byOp := make([]delayOpSpan, len(members))
	for i, m := range members {
		starts[i] = m.startUs
		byOp[i] = delayOpSpan{opIdx: m.opIdx, lo: m.startUs, hi: m.endUs}
	}
	slices.SortFunc(byOp, func(a, b delayOpSpan) int {
		return cmp.Or(cmp.Compare(a.opIdx, b.opIdx), cmp.Compare(a.lo, b.lo))
	})
	opSpans := make([]delayOpSpan, 0, len(byOp))
	var scratch []calendar.Span
	for i := 0; i < len(byOp); {
		op := byOp[i].opIdx
		scratch = scratch[:0]
		for ; i < len(byOp) && byOp[i].opIdx == op; i++ {
			scratch = append(scratch, calendar.Span{StartUs: byOp[i].lo, EndUs: byOp[i].hi})
		}
		for _, m := range occUnionOrdered(scratch) {
			opSpans = append(opSpans, delayOpSpan{opIdx: op, lo: m.StartUs, hi: m.EndUs})
		}
	}

	type sweepEvent struct {
		at    int64
		delta int32
	}
	events := make([]sweepEvent, 0, 2*len(opSpans))
	for _, s := range opSpans {
		events = append(events, sweepEvent{at: s.lo, delta: 1}, sweepEvent{at: s.hi, delta: -1})
	}
	slices.SortFunc(events, func(a, b sweepEvent) int { return cmp.Compare(a.at, b.at) })

	var satRuns []delaySatRun
	var active int32
	capThreshold := int32(cap)
	for i := 0; i < len(events); {
		at := events[i].at
		if i > 0 && at > events[i-1].at && active >= capThreshold {
			prevAt := events[i-1].at
			c := uint32(active)
			if last := len(satRuns) - 1; last >= 0 && satRuns[last].hi == prevAt && satRuns[last].count == c {
				satRuns[last].hi = at
			} else {
				satRuns = append(satRuns, delaySatRun{lo: prevAt, hi: at, count: c})
			}
		}
		for ; i < len(events) && events[i].at == at; i++ {
			active += events[i].delta
		}
	}

	return &delayResTimeline{
		cap:     cap,
		opSpans: opSpans,
		satRuns: satRuns,
		members: members,
		starts:  starts,
	}
}

// busySpans 返回 [lo, hi) 内排除 selfOp 后异工序活跃深度 >= cap 的所有互不重叠区间（升序、相接已合并）。
func (t *delayResTimeline) busySpans(lo, hi int64, selfOp uint32) []calendar.Span {
	if t == nil {
		return nil
	}
	i := sort.Search(len(t.satRuns), func(j int) bool { return t.satRuns[j].hi > lo })
	var out []calendar.Span
	var selfSpans []delayOpSpan
	selfLoaded := false
	for ; i < len(t.satRuns) && t.satRuns[i].lo < hi; i++ {
		r := t.satRuns[i]
		sLo, sHi := max(lo, r.lo), min(hi, r.hi)
		if r.count > uint32(t.cap) {
			out = appendMergedSpan(out, sLo, sHi)
			continue
		}
		if !selfLoaded {
			selfSpans = t.selfOpSpans(selfOp)
			selfLoaded = true
		}
		cur := sLo
		for _, self := range selfSpans {
			if self.lo >= sHi {
				break
			}
			if cur < self.lo {
				out = appendMergedSpan(out, cur, self.lo)
			}
			cur = max(cur, self.hi)
		}
		if cur < sHi {
			out = appendMergedSpan(out, cur, sHi)
		}
	}
	return out
}

func (t *delayResTimeline) selfOpSpans(selfOp uint32) []delayOpSpan {
	lo := sort.Search(len(t.opSpans), func(i int) bool { return t.opSpans[i].opIdx >= selfOp })
	if lo == len(t.opSpans) || t.opSpans[lo].opIdx != selfOp {
		return nil
	}
	hi := lo + 1
	for hi < len(t.opSpans) && t.opSpans[hi].opIdx == selfOp {
		hi++
	}
	return t.opSpans[lo:hi]
}

// membersAt 返回在 atUs^-（before=true：start < atUs <= end）或 atUs^+（before=false：start <= atUs < end）
// 时刻占资源的异工序代表 ArrangementIdx 列表（按 EndUs 降序、实绩优先、ArrIdx 升序，至多 maxDelayFocusMembers 条），
// 以及真实去重异工序总数 activeCount。
func (t *delayResTimeline) membersAt(atUs int64, before bool, selfOp uint32) (arrIdxs []uint32, activeCount uint32) {
	if t == nil || len(t.members) == 0 {
		return nil, 0
	}
	var limit int
	var minEnd int64
	if before {
		limit = countBelow(t.starts, atUs)
		minEnd = atUs
	} else {
		limit = countAtMost(t.starts, atUs)
		minEnd = atUs + 1
	}
	if limit == 0 {
		return nil, 0
	}
	if t.maxEnd == nil {
		t.maxEnd = make([]int64, 4*len(t.members))
		t.buildMaxEnd(1, 0, len(t.members))
	}
	hits := t.collectAt(1, 0, len(t.members), limit, minEnd, nil)
	if len(hits) == 0 {
		return nil, 0
	}
	matched := make([]delayResMember, 0, len(hits))
	for _, h := range hits {
		m := t.members[h]
		if m.opIdx != selfOp {
			matched = append(matched, m)
		}
	}
	if len(matched) == 0 {
		return nil, 0
	}
	// 按 (opIdx 升序, endUs 降序, isActual 降序, arrIdx 升序) 排好后每道异工序取首条代表。
	slices.SortFunc(matched, func(a, b delayResMember) int {
		return cmp.Or(
			cmp.Compare(a.opIdx, b.opIdx),
			cmp.Compare(b.endUs, a.endUs),
			cmp.Compare(boolRank(b.isActual), boolRank(a.isActual)),
			cmp.Compare(a.arrIdx, b.arrIdx),
		)
	})
	reps := matched[:0]
	for i, m := range matched {
		if i == 0 || m.opIdx != matched[i-1].opIdx {
			reps = append(reps, m)
		}
	}
	slices.SortFunc(reps, func(a, b delayResMember) int {
		return cmp.Or(
			cmp.Compare(b.endUs, a.endUs),
			cmp.Compare(boolRank(b.isActual), boolRank(a.isActual)),
			cmp.Compare(a.arrIdx, b.arrIdx),
		)
	})
	activeCount = uint32(len(reps))
	if len(reps) > maxDelayFocusMembers {
		reps = reps[:maxDelayFocusMembers]
	}
	arrIdxs = make([]uint32, len(reps))
	for i, r := range reps {
		arrIdxs[i] = r.arrIdx
	}
	return arrIdxs, activeCount
}

func (t *delayResTimeline) buildMaxEnd(node, l, r int) {
	if r-l == 1 {
		t.maxEnd[node] = t.members[l].endUs
		return
	}
	mid := (l + r) / 2
	t.buildMaxEnd(2*node, l, mid)
	t.buildMaxEnd(2*node+1, mid, r)
	t.maxEnd[node] = max(t.maxEnd[2*node], t.maxEnd[2*node+1])
}

func (t *delayResTimeline) collectAt(node, l, r, limit int, minEnd int64, out []int) []int {
	if l >= limit || t.maxEnd[node] < minEnd {
		return out
	}
	if r-l == 1 {
		return append(out, l)
	}
	mid := (l + r) / 2
	out = t.collectAt(2*node, l, mid, limit, minEnd, out)
	return t.collectAt(2*node+1, mid, r, limit, minEnd, out)
}

// clipOrderedSpans 从升序不交段集 spans 中二分定位并裁剪拷贝严格落入 [lo, hi) 的子段，绝不原地修改共享切片。
func clipOrderedSpans(spans []calendar.Span, lo, hi int64) []calendar.Span {
	i := sort.Search(len(spans), func(j int) bool { return spans[j].EndUs > lo })
	var out []calendar.Span
	for ; i < len(spans) && spans[i].StartUs < hi; i++ {
		s := spans[i]
		out = append(out, calendar.Span{StartUs: max(lo, s.StartUs), EndUs: min(hi, s.EndUs)})
	}
	return out
}

func (idx *delayResIndex) resource(sourceIdx uint32, isOp bool, resIdx uint32) *delayResTimeline {
	if isOp {
		row := idx.operators[sourceIdx]
		if len(row) == 0 {
			return nil
		}
		return row[resIdx]
	}
	row := idx.machines[sourceIdx]
	if len(row) == 0 {
		return nil
	}
	return row[resIdx]
}
