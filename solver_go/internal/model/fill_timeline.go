package model

import (
	"cmp"
	"slices"
	"sort"

	"aps/solver_go/internal/calendar"
)

// capPlaced 是一段正长资源占用 [startUs, endUs) 落在一种资源上。
type capPlaced struct {
	resource       ResourceID
	startUs, endUs int64
}

type depthEvent struct {
	at    int64
	delta int32
}

// depthPoint 是单资源并发深度剖面的分段点：depth 在 [pts[i].at, pts[i+1].at) 上恒定，末点 depth 为 0。
type depthPoint struct {
	at    int64
	depth int32
}

// capProfile 是单资源的分段常值并发深度剖面，供 S3 硬底复核与 S5 集合容量增量写入共用。
type capProfile struct {
	pts []depthPoint
}

// buildCapProfiles 按资源把 placed 构造成分段常值并发深度剖面。
func buildCapProfiles(resources int, placed []capPlaced) []capProfile {
	profiles := make([]capProfile, resources)
	if len(placed) == 0 {
		return profiles
	}
	slices.SortFunc(placed, func(a, b capPlaced) int {
		return cmp.Compare(a.resource, b.resource)
	})
	var events []depthEvent
	for lo := 0; lo < len(placed); {
		r := placed[lo].resource
		hi := lo + 1
		for hi < len(placed) && placed[hi].resource == r {
			hi++
		}
		events = events[:0]
		for _, p := range placed[lo:hi] {
			events = append(events, depthEvent{at: p.startUs, delta: 1}, depthEvent{at: p.endUs, delta: -1})
		}
		slices.SortFunc(events, func(a, b depthEvent) int {
			return cmp.Compare(a.at, b.at)
		})
		pts := make([]depthPoint, 0, len(events))
		var cur int32
		for i := 0; i < len(events); {
			t := events[i].at
			for i < len(events) && events[i].at == t {
				cur += events[i].delta
				i++
			}
			pts = append(pts, depthPoint{at: t, depth: cur})
		}
		profiles[r] = capProfile{pts: pts}
		lo = hi
	}
	return profiles
}

// firstFull 查正长区间 [startUs, endUs) 内首个并发深度 >= cap 的连续满载小段（裁到 [startUs, endUs)）。
func (p *capProfile) firstFull(startUs, endUs int64, cap int32) (calendar.Span, bool) {
	n := len(p.pts)
	if n < 2 {
		return calendar.Span{}, false
	}
	i := sort.Search(n-1, func(k int) bool { return p.pts[k+1].at > startUs })
	for ; i < n-1 && p.pts[i].at < endUs; i++ {
		if p.pts[i].depth < cap {
			continue
		}
		lo := max(startUs, p.pts[i].at)
		hi := min(endUs, p.pts[i+1].at)
		for j := i + 1; j < n-1 && p.pts[j].at < endUs && p.pts[j].depth >= cap; j++ {
			hi = min(endUs, p.pts[j+1].at)
		}
		return calendar.Span{StartUs: lo, EndUs: hi}, true
	}
	return calendar.Span{}, false
}

func (p *capProfile) ensurePoint(at int64) int {
	i := sort.Search(len(p.pts), func(k int) bool { return p.pts[k].at >= at })
	if i < len(p.pts) && p.pts[i].at == at {
		return i
	}
	var depth int32
	if i > 0 {
		depth = p.pts[i-1].depth
	}
	p.pts = slices.Insert(p.pts, i, depthPoint{at: at, depth: depth})
	return i
}

// add 把正长区间 [startUs, endUs) 写入深度剖面。
func (p *capProfile) add(startUs, endUs int64) {
	lo := p.ensurePoint(startUs)
	hi := p.ensurePoint(endUs)
	for i := lo; i < hi; i++ {
		p.pts[i].depth++
	}
}

// saturatedSpans 是按资源分组的纯历史满载段（深度 >= K）：同资源内按起点升序，结束事件先于同刻开始事件处理以保持首尾相接段各自独立。
type saturatedSpans struct {
	lo    []uint32
	spans []calendar.Span
}

// buildSaturatedSpans 把各资源的纯历史实占按并发深度 >= capOf(r) 抽出满载段列表（cap == 0 时容量未知，不产出满载段）。
func buildSaturatedSpans(resources int, placed []capPlaced, capOf func(ResourceID) uint8) saturatedSpans {
	s := saturatedSpans{lo: make([]uint32, resources+1)}
	if len(placed) == 0 {
		return s
	}
	slices.SortFunc(placed, func(a, b capPlaced) int {
		return cmp.Compare(a.resource, b.resource)
	})
	var events []depthEvent
	prevRes := ResourceID(0)
	for lo := 0; lo < len(placed); {
		r := placed[lo].resource
		for ; prevRes < r; prevRes++ {
			s.lo[prevRes+1] = uint32(len(s.spans))
		}
		hi := lo + 1
		for hi < len(placed) && placed[hi].resource == r {
			hi++
		}
		cap := int32(capOf(r))
		if cap == 0 {
			s.lo[r+1] = uint32(len(s.spans))
			prevRes = r + 1
			lo = hi
			continue
		}
		events = events[:0]
		for _, p := range placed[lo:hi] {
			events = append(events, depthEvent{at: p.startUs, delta: 1}, depthEvent{at: p.endUs, delta: -1})
		}
		// 结束 (-1) 排在同刻开始 (+1) 之前，保持首尾相接满载段各自独立。
		slices.SortFunc(events, func(a, b depthEvent) int {
			return cmp.Or(cmp.Compare(a.at, b.at), cmp.Compare(a.delta, b.delta))
		})
		var cur int32
		open := false
		var satStart int64
		for i := 0; i < len(events); {
			t := events[i].at
			for i < len(events) && events[i].at == t && events[i].delta == -1 {
				cur += events[i].delta
				i++
			}
			if open && cur < cap {
				if satStart < t {
					s.spans = append(s.spans, calendar.Span{StartUs: satStart, EndUs: t})
				}
				open = false
			}
			for i < len(events) && events[i].at == t {
				cur += events[i].delta
				i++
			}
			if !open && cur >= cap {
				satStart, open = t, true
			}
		}
		s.lo[r+1] = uint32(len(s.spans))
		prevRes = r + 1
		lo = hi
	}
	for ; int(prevRes) < resources; prevRes++ {
		s.lo[prevRes+1] = uint32(len(s.spans))
	}
	return s
}

// firstHit 返回资源 r 上与正长区间 [startUs, endUs) 严格相交的首个满载段。
func (s *saturatedSpans) firstHit(r ResourceID, startUs, endUs int64) (calendar.Span, bool) {
	lo, hi := int(s.lo[r]), int(s.lo[r+1])
	k := sort.Search(hi-lo, func(j int) bool { return s.spans[lo+j].EndUs > startUs })
	if k < hi-lo && s.spans[lo+k].StartUs < endUs {
		return s.spans[lo+k], true
	}
	return calendar.Span{}, false
}
