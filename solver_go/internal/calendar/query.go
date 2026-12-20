package calendar

import (
	"slices"
	"sort"

	"aps/solver_go/internal/wire"
)

// Unread 报告日历原料未读：此时全部主体日未知，Day、Owned、Owner 不可调用。
func (c Calendar) Unread() bool { return c.unread }

// ValidSubject 判断查询行给出的主体在本请求的目录里：全局的下标为 0，机台与人员的下标在各自计数内。
func (c Calendar) ValidSubject(kind wire.CalSubjectKind, idx uint32) bool {
	switch kind {
	case wire.CalSubjectGlobal:
		return idx == 0
	case wire.CalSubjectMachine:
		return idx < uint32(len(c.machines))
	case wire.CalSubjectOperator:
		return idx < uint32(len(c.operators))
	}
	return false
}

// Covers 判断窗口 [startUs, endExclUs)（调用方已保证 startUs <= endExclUs）落在可查询自然日 FirstDay+1..LastDay 内；
// 点窗口不能落在视界末日之后的零点。
func (c Calendar) Covers(startUs, endExclUs int64) bool {
	limit := dayStart(c.lastDay + 1)
	return dayStart(c.firstDay+1) <= startUs && startUs < limit && endExclUs <= limit
}

// State 是主体的资源状态；全局主体恒在场。
func (c Calendar) State(s Subject) wire.CalResourceState {
	var state wire.CalResourceState
	switch s.Kind {
	case wire.CalSubjectGlobal:
		state = wire.CalResourceActive
	case wire.CalSubjectMachine:
		state = c.machines[s.Idx]
	case wire.CalSubjectOperator:
		state = c.operators[s.Idx].state
	}
	return state
}

// OperatorCapacity 是人员 idx（< OperatorCount）的最大同时看机数：在岗/停用为 1..16，缺失为 0。
func (c Calendar) OperatorCapacity(idx uint32) uint8 { return c.operators[idx].maxMachines }

// Bucket 是主体所在的桶：人员按其桶，全局与机台共用全局桶。同桶主体的班段与工作轴相同，按日历推算的结果也相同。
func (c Calendar) Bucket(s Subject) int {
	if s.Kind == wire.CalSubjectOperator {
		return c.operators[s.Idx].bucket
	}
	return globalBucket
}

// BucketCount 是桶数，即 Bucket 的取值上界。
func (c Calendar) BucketCount() int { return len(c.buckets) }

// bucketOf 是主体所在桶在共享底层数组里的槽位。
func (c *Calendar) bucketOf(s Subject) *bucket { return &c.buckets[c.Bucket(s)] }

func (c Calendar) downtimesOf(s Subject) []Span {
	if s.Kind == wire.CalSubjectMachine {
		return c.downtimes[s.Idx]
	}
	return nil
}

// Day 是策略日 day（FirstDay <= day <= LastDay）的日期键配置；机台取全局日，不看资源状态。
func (c Calendar) Day(s Subject, day int32) DayPolicy {
	policy := c.rec(c.bucketOf(s), day).policy
	policy.Windows = c.windows(policy, day)
	return policy
}

// Owned 是归属策略日 day（FirstDay <= day < LastDay）的有效班段总长：零点前的部分全部计入，跨过次日零点的尾段扣掉被次日窗口覆盖的部分。
// 不看资源状态与停机。
func (c Calendar) Owned(s Subject, day int32) int64 {
	pieces := c.piecesOf(c.bucketOf(s))
	i, _ := slices.BinarySearchFunc(pieces, dayStart(day), pieceStart)
	j, _ := slices.BinarySearchFunc(pieces, dayStart(day+2), pieceStart)
	var owned int64
	for _, p := range pieces[i:j] {
		if p.PolicyDay == day {
			owned += p.EndUs - p.StartUs
		}
	}
	return owned
}

// Owner 是排产口径下时刻 at 的主人班段：at 落在主体的某个有效班段 [StartUs, EndUs) 内（含前一日跨入的尾段，两类许可都关的段也算）。
// 不看资源状态与停机；at 所在自然日须在 FirstDay+1..LastDay 内。
func (c Calendar) Owner(s Subject, atUs int64) (Piece, bool) {
	return ownerAt(c.piecesOf(c.bucketOf(s)), atUs)
}

// Allows 是投影口径的时刻许可：at 的主人在已按资源状态门控、已扣停机的班段里，且该段许可此优先级。
func (p Projection) Allows(urgent bool, atUs int64) bool {
	owner, ok := ownerAt(p.Pieces, atUs)
	return ok && owner.Permits(urgent)
}

func ownerAt(pieces []Piece, at int64) (Piece, bool) {
	i := firstEndAfter(pieces, at)
	if i < len(pieces) && pieces[i].StartUs <= at {
		return pieces[i], true
	}
	return Piece{}, false
}

// Permits 报告班段许可此优先级。
func (p Piece) Permits(urgent bool) bool {
	if urgent {
		return p.AllowUrgent
	}
	return p.AllowNormal
}

// KnownCovers 报告正长区间 [lo, hi) 整段落在可证覆盖 K 里。K 已相接合并，于是当且仅当某一段单独包住它；能包住它的只可能是
// 首个终点不早于 hi 的段，再看该段起点不晚于 lo。
func (p Projection) KnownCovers(lo, hi int64) bool {
	k := p.Known
	i := sort.Search(len(k), func(i int) bool { return k[i].EndUs >= hi })
	return i < len(k) && k[i].StartUs <= lo
}

// KnownMeets 报告正长区间 [lo, hi) 与可证覆盖 K 有正长交集（点窗口的投影只接点查询）；点区间报告该时刻落在 K 内
// （点窗口的零长已知日覆盖它自己）。
func (p Projection) KnownMeets(lo, hi int64) bool {
	k := p.Known
	if lo < hi {
		i := sort.Search(len(k), func(i int) bool { return k[i].EndUs > lo })
		return i < len(k) && k[i].StartUs < hi
	}
	i := sort.Search(len(k), func(i int) bool { return k[i].EndUs > lo || k[i] == Span{StartUs: lo, EndUs: lo} })
	return i < len(k) && k[i].StartUs <= lo
}

// Project 把窗口 [startUs, endExclUs)（已经 Covers 核对，或日历未读）切成自然日逐日投影。主体不在场（日历未读或资源缺失）时
// 全部日未知、没有班段与覆盖。在场时班段裁到当日，机台再扣停机并集，停用资源保留停机、班段为空；已知日整段并入可证覆盖，
// Invalid 日只并入前一日跨入的尾段（门控之前）；六项容量只在已知日给出，DowntimeAvailableUs 是停机扣掉的可用量。
// 班段与停机各在窗口起点二分一次定位游标，此后随自然日单调推进（跨午夜的段留给次日）；点窗口的零长日恒已知、没有班段与停机，
// 不展开主体的桶。
func (c Calendar) Project(s Subject, startUs, endExclUs int64) Projection {
	var p Projection
	state := c.State(s)
	present := !c.unread && state != wire.CalResourceMissing
	var b *bucket
	var pieces []Piece
	var downtimes []Span
	if present && startUs < endExclUs {
		b = c.bucketOf(s)
		pieces = c.piecesOf(b)
		downtimes = c.downtimesOf(s)
	}
	pi, di := firstEndAfter(pieces, startUs), firstEndAfter(downtimes, startUs)
	first := DayOf(startUs)
	last := max(first, DayOf(endExclUs-1))
	for day := first; day <= last; day++ {
		lo, hi := max(startUs, dayStart(day)), min(endExclUs, dayStart(day+1))
		nd := NaturalDay{Day: day, StartUs: lo, EndUs: hi}
		if present {
			var base []Piece
			var dts []Span
			base, pi = clipDay(pieces, pi, lo, hi)
			dts, di = clipDay(downtimes, di, lo, hi)
			remaining := base
			var kept Capacity
			if len(dts) != 0 {
				remaining = subtract(base, dts)
				kept = capacityOf(remaining)
				nd.DowntimeAvailableUs = capacityOf(base).AvailableUs - kept.AvailableUs
			}
			nd.Known = lo == hi || !b.invalidAt(day-c.firstDay)
			if nd.Known {
				p.Known = appendKnown(p.Known, lo, hi)
			} else {
				for _, q := range base {
					p.Known = appendKnown(p.Known, q.StartUs, q.EndUs)
				}
			}
			nd.DowntimeCount = uint32(len(dts))
			nd.DowntimeScopeUs = spanTotal(dts)
			p.Downtimes = append(p.Downtimes, dts...)
			if state == wire.CalResourceActive {
				nd.PieceCount = uint32(len(remaining))
				p.Pieces = append(p.Pieces, remaining...)
				if nd.Known {
					if len(dts) == 0 {
						kept = capacityOf(base)
					}
					nd.Capacity = kept
				}
			}
		}
		p.Days = append(p.Days, nd)
	}
	return p
}

// appendKnown 把 [lo, hi) 接到可证覆盖末尾：与末段首尾相接就并入末段。各段按时间先后到来、互不重叠，点窗口的零长段原样保留。
func appendKnown(known []Span, lo, hi int64) []Span {
	if n := len(known); n > 0 && known[n-1].EndUs == lo {
		known[n-1].EndUs = hi
		return known
	}
	return append(known, Span{StartUs: lo, EndUs: hi})
}

// subtract 从有序不重叠的班段里扣掉有序不重叠的停机。
func subtract(pieces []Piece, downtimes []Span) []Piece {
	var out []Piece
	for _, q := range pieces {
		cursor := q.StartUs
		for _, d := range downtimes {
			out = appendPiece(out, q, cursor, min(q.EndUs, d.StartUs))
			cursor = max(cursor, d.EndUs)
		}
		out = appendPiece(out, q, cursor, q.EndUs)
	}
	return out
}

func capacityOf(pieces []Piece) Capacity {
	var c Capacity
	for _, p := range pieces {
		dur := p.EndUs - p.StartUs
		scaled := dur * int64(p.EffBp)
		if p.AllowNormal || p.AllowUrgent {
			c.AvailableUs += dur
			c.EffectiveScaled += scaled
		}
		if p.AllowNormal {
			c.NormalAvailableUs += dur
			c.NormalEffectiveScaled += scaled
		}
		if p.AllowUrgent {
			c.UrgentAvailableUs += dur
			c.UrgentEffectiveScaled += scaled
		}
	}
	return c
}

func spanTotal(spans []Span) int64 {
	var total int64
	for _, s := range spans {
		total += s.EndUs - s.StartUs
	}
	return total
}
