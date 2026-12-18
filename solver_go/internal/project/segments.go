package project

import (
	"sort"

	"aps/solver_go/internal/wire"
)

// segments 是按起点升序、两两不重叠（可以首尾相接）的正长区间；pref[i] 是前 i 段的总长。
type segments struct {
	starts []int64
	ends   []int64
	pref   []int64
}

func newSegments(starts, ends []int64) segments {
	pref := []int64{0}
	var total int64
	for i, s := range starts {
		total += ends[i] - s
		pref = append(pref, total)
	}
	return segments{starts: starts, ends: ends, pref: pref}
}

func (s segments) total() int64 {
	return s.pref[len(s.ends)]
}

// overlap 返回 [ts,te) 与各段重叠的总时长和相交段数：两次二分定位相交段，用前缀和取总长，
// 再扣掉首段在 ts 之前、末段在 te 之后伸出的部分，不逐段扫描。
func (s segments) overlap(ts, te int64) (int64, int) {
	lo := countAtMost(s.ends, ts)  // 首个终点晚于 ts 的段
	hi := countBelow(s.starts, te) // 首个起点不早于 te 的段
	if lo < hi {
		return s.pref[hi] - s.pref[lo] - max(ts-s.starts[lo], 0) - max(s.ends[hi-1]-te, 0), hi - lo
	}
	return 0, 0
}

// mergeOverlapping 把按起点有序的停机合成不重叠的段：后一条起点早于当前段终点才并入；
// 首尾相接的两条保持两段，报表按段计相交对数。
func mergeOverlapping(dts []wire.DowntimeInputRow, rows []uint32) ([]int64, []int64) {
	var starts, ends []int64
	for _, r := range rows {
		d := dts[r]
		if last := len(ends) - 1; last >= 0 && d.StartUs < ends[last] {
			ends[last] = max(ends[last], d.EndUs)
			continue
		}
		starts = append(starts, d.StartUs)
		ends = append(ends, d.EndUs)
	}
	return starts, ends
}

// countAtMost 返回升序 xs 中不大于 v 的个数。
func countAtMost(xs []int64, v int64) int {
	return sort.Search(len(xs), func(i int) bool { return xs[i] > v })
}

// countBelow 返回升序 xs 中小于 v 的个数。
func countBelow(xs []int64, v int64) int {
	return sort.Search(len(xs), func(i int) bool { return xs[i] >= v })
}
