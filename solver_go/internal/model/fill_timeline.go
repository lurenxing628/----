package model

import (
	"cmp"
	"slices"
	"sort"
)

// fillSeg 是一段正长资源占用 [startUs, endUs) 与占用它的工序永久编号 opID（只用于同起止时的先后）。
type fillSeg struct {
	startUs, endUs, opID int64
}

// fillTimelines 是按资源（ResourceID）分组的占用段：资源 r 的段是 segs[lo[r]:lo[r+1]]，按 (startUs, endUs, opID) 升序；
// latest[j] 是同资源 segs[lo[r]:j+1] 里完工最晚的段的下标（同完工取先到者）。A 卡复核 S1（执行实占）与 S3（硬底占用）共用。
type fillTimelines struct {
	lo     []uint32
	segs   []fillSeg
	latest []uint32
}

// fillPlaced 是一段占用落在一种资源上。
type fillPlaced struct {
	resource ResourceID
	seg      fillSeg
}

// fillTimelinesOf 把各段按资源建成时间线；resources 是资源总数 M+P。
func fillTimelinesOf(resources int, placed []fillPlaced) fillTimelines {
	slices.SortFunc(placed, func(a, b fillPlaced) int {
		return cmp.Or(cmp.Compare(a.resource, b.resource), fillCompare(a.seg, b.seg.startUs, b.seg.endUs, b.seg.opID))
	})
	t := fillTimelines{lo: make([]uint32, resources+1), segs: make([]fillSeg, len(placed)), latest: make([]uint32, len(placed))}
	for j, p := range placed {
		t.segs[j] = p.seg
		t.lo[p.resource+1]++
	}
	for r := range resources {
		t.lo[r+1] += t.lo[r]
	}
	for r := range resources {
		for j := t.lo[r]; j < t.lo[r+1]; j++ {
			t.latest[j] = j
			if j > t.lo[r] && t.segs[t.latest[j-1]].endUs >= t.segs[j].endUs {
				t.latest[j] = t.latest[j-1]
			}
		}
	}
	return t
}

// fillCompare 是段 a 与 (startUs, endUs, opID) 的字典序比较。
func fillCompare(a fillSeg, startUs, endUs, opID int64) int {
	return cmp.Or(cmp.Compare(a.startUs, startUs), cmp.Compare(a.endUs, endUs), cmp.Compare(a.opID, opID))
}

// historyHit 是正长计划段 [startUs, endUs)（工序 opID）在资源 r 上撞到的首个执行实占段，按扫描线口径（计划段与实占段按 (起, 止,
// 工序) 合排，计划段排在同键实占段之前）：排在计划段之前的实占段里完工最晚者（同完工取先到者）晚于计划开工就是它，否则是排在计划
// 段之后的首个实占段、其开工早于计划完工时是它。计划段与实占段从不属于同一道工序（底盘候选是未报工的待排工序）。
func (t *fillTimelines) historyHit(r ResourceID, startUs, endUs, opID int64) (fillSeg, bool) {
	lo, hi := int(t.lo[r]), int(t.lo[r+1])
	pos := lo + sort.Search(hi-lo, func(j int) bool { return fillCompare(t.segs[lo+j], startUs, endUs, opID) == 1 })
	if pos > lo {
		if s := t.segs[t.latest[pos-1]]; s.endUs > startUs {
			return s, true
		}
	}
	if pos < hi && t.segs[pos].startUs < endUs {
		return t.segs[pos], true
	}
	return fillSeg{}, false
}

// overlaps 是资源 r 上有段与正长区间 [startUs, endUs) 严格相交（首尾相接不算），即开工早于 endUs 的段里最晚完工晚于 startUs。
func (t *fillTimelines) overlaps(r ResourceID, startUs, endUs int64) bool {
	lo, hi := int(t.lo[r]), int(t.lo[r+1])
	n := sort.Search(hi-lo, func(j int) bool { return t.segs[lo+j].startUs >= endUs })
	return n > 0 && t.segs[t.latest[lo+n-1]].endUs > startUs
}
