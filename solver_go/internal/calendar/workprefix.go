package calendar

import (
	"sort"

	"aps/solver_go/internal/num"
)

// workSeg 是工作轴上的一段：许可该优先级的有效班段 [startUs, endUs)，effBp 是它的效率万分比。一段班段属于一个策略日，长度不超过
// 24 小时。
type workSeg struct {
	startUs, endUs int64
	effBp          uint64
}

func (w workSeg) end() int64 { return w.endUs }

// workPrefix 是一个桶在一种优先级下的工作轴：segs 是许可该优先级的班段（升序、互不重叠）；prefix[i] 是 segs[:i] 的累计缩放工时
// Σ(endUs-startUs)×effBp（µs·万分比），raw[i] 是 segs[:i] 的累计未缩放工时 Σ(endUs-startUs)（µs）。两者恒有 len(segs)+1 项，
// 所以 prefix 为空的槽位就是尚未构建。
type workPrefix struct {
	segs   []workSeg
	prefix []num.U128
	raw    []int64
}

func newWorkPrefix(pieces []Piece, urgent bool) workPrefix {
	wp := workPrefix{prefix: []num.U128{{}}, raw: []int64{0}}
	for _, p := range pieces {
		if p.Permits(urgent) {
			n, length := len(wp.segs), p.EndUs-p.StartUs
			wp.segs = append(wp.segs, workSeg{startUs: p.StartUs, endUs: p.EndUs, effBp: uint64(p.EffBp)})
			wp.prefix = append(wp.prefix, wp.prefix[n].Add(num.Mul64(uint64(length), uint64(p.EffBp))))
			wp.raw = append(wp.raw, wp.raw[n]+length)
		}
	}
	return wp
}

// rawUntil 是工作轴在时刻 at 之前的未缩放累计工时：终点不晚于 at 的整段，加上跨过 at 的那段在 at 之前的部分。
func (wp workPrefix) rawUntil(at int64) int64 {
	i := firstEndAfter(wp.segs, at)
	if i == len(wp.segs) {
		return wp.raw[i]
	}
	return wp.raw[i] + max(at-wp.segs[i].startUs, 0)
}

// scaledUntil 是工作轴在时刻 at 之前的缩放累计工时（µs·万分比）：终点不晚于 at 的整段，加上跨过 at 的那段在 at 之前的部分按它的
// 效率折算。
func (wp workPrefix) scaledUntil(at int64) num.U128 {
	i := firstEndAfter(wp.segs, at)
	if i == len(wp.segs) {
		return wp.prefix[i]
	}
	seg := wp.segs[i]
	return wp.prefix[i].Add(num.Mul64(uint64(max(at-seg.startUs, 0)), seg.effBp))
}

// axis 取桶 b 在此优先级下的工作轴，首次使用时从桶的班段构建并存进共享槽位。
func (c *Calendar) axis(b *bucket, urgent bool) workPrefix {
	k := 0
	if urgent {
		k = 1
	}
	if len(b.prefixes[k].prefix) == 0 {
		b.prefixes[k] = newWorkPrefix(c.piecesOf(b), urgent)
	}
	return b.prefixes[k]
}

// ForwardStatus 是有界推进的结局。
type ForwardStatus uint8

const (
	ForwardOK                ForwardStatus = iota // 在视界内推出了开工与完工，且不晚于截止
	ForwardDeadlineExceeded                       // 真实班段使开工或完工越过截止
	ForwardCalendarExhausted                      // 直到视界末日仍没有足够的工作班段，也没有因真实班段越过截止
)

// SearchEndDay 是从 startUs 起单次推进的搜索视界末日：startUs 所在自然日起的 maxCalendarDates 个自然日。
func SearchEndDay(startUs int64) int32 { return DayOf(startUs) + maxCalendarDates - 1 }

// Forward 从 startUs 起在主体 s 的工作班段上推进 workUs 标准工时微秒，搜索视界到 SearchEndDay(startUs)、没有截止，口径同
// ForwardBounded；推不出时返回 false。
func (c *Calendar) Forward(s Subject, urgent bool, startUs, workUs int64) (slotStartUs, endUs int64, ok bool) {
	slotStartUs, endUs, status := c.ForwardBounded(s, urgent, startUs, workUs, SearchEndDay(startUs), false, 0)
	return slotStartUs, endUs, status == ForwardOK
}

// ForwardBounded 从 startUs 起在主体 s 的工作班段上推进 workUs 标准工时微秒，视界到自然日 maxDay 末（horizonEnd 是 maxDay 次日零
// 点），hasFinishBy 时 finishByUs 是闭截止。班段按主体所在的桶取（不看资源状态与停机，停用人员照常按班次与个人日历算），只用许可
// 该优先级的段，每段按自己的效率折算，终段向上取整到微秒。
//
// 起点早于首个可查询自然日 FirstDay+1 或不早于 horizonEnd、视界内没有终点晚于起点的班段时为 ForwardCalendarExhausted。开工 slot
// 是起点与首段起点之大者。零工时是点事件 (slot, slot)，slot 晚于截止为 ForwardDeadlineExceeded。正工时在视界内能完工时交出
// (slot, end)，完工晚于截止为 ForwardDeadlineExceeded。推不完时开工与完工为 0：视界内最后一段裁到 horizonEnd 的终点不早于截止为
// ForwardDeadlineExceeded（逐段推进途中必然触及截止），否则为 ForwardCalendarExhausted。
func (c *Calendar) ForwardBounded(
	s Subject, urgent bool, startUs, workUs int64, maxDay int32, hasFinishBy bool, finishByUs int64,
) (slotStartUs, endUs int64, status ForwardStatus) {
	horizonEnd := dayStart(maxDay + 1)
	if startUs < dayStart(c.firstDay+1) || startUs >= horizonEnd {
		return 0, 0, ForwardCalendarExhausted
	}
	wp := c.axis(c.bucketOf(s), urgent)
	segs := wp.segs
	i := firstEndAfter(segs, startUs)
	if i == len(segs) || segs[i].startUs >= horizonEnd {
		return 0, 0, ForwardCalendarExhausted
	}
	first := segs[i]
	slot := max(startUs, first.startUs)
	if workUs == 0 {
		if hasFinishBy && slot > finishByUs {
			return slot, slot, ForwardDeadlineExceeded
		}
		return slot, slot, ForwardOK
	}
	// 首段剩余有效产能足够时直接算终点；否则从下一段起先线性探查 8 段，未命中再对剩余后缀二分，落点段余量不超过一段容量，商落在 int64。
	need := num.Mul64(uint64(workUs), FullEffBp)
	rem := num.Mul64(uint64(first.endUs-slot), first.effBp)
	var end int64
	found := false
	if !rem.Less(need) {
		end, found = slot+int64(need.CeilDiv64(first.effBp)), true
	} else if target := wp.prefix[i+1].Add(need.Sub(rem)); !wp.prefix[len(segs)].Less(target) {
		tail := wp.prefix[i+2:]
		probe := min(8, len(tail))
		k, hit := 0, false
		for d, v := range tail[:probe] {
			if !v.Less(target) {
				k, hit = i+1+d, true
				break
			}
		}
		if !hit {
			k = i + 1 + probe + sort.Search(len(tail)-probe, func(d int) bool { return !tail[probe+d].Less(target) })
		}
		last := segs[k]
		end, found = last.startUs+int64(target.Sub(wp.prefix[k]).CeilDiv64(last.effBp)), true
	}
	if found && end <= horizonEnd {
		if hasFinishBy && end > finishByUs {
			return slot, end, ForwardDeadlineExceeded
		}
		return slot, end, ForwardOK
	}
	if hasFinishBy {
		j := sort.Search(len(segs), func(j int) bool { return segs[j].startUs >= horizonEnd }) - 1
		if min(segs[j].endUs, horizonEnd) >= finishByUs {
			return 0, 0, ForwardDeadlineExceeded
		}
	}
	return 0, 0, ForwardCalendarExhausted
}

// latestPointBefore 在工作轴上找不晚于 at 的最迟有效时刻（班段不含右端点）。
func (wp *workPrefix) latestPointBefore(at int64) (int64, bool) {
	i := sort.Search(len(wp.segs), func(i int) bool { return wp.segs[i].startUs > at }) - 1
	if i < 0 {
		return 0, false
	}
	return min(at, wp.segs[i].endUs-1), true
}

// startForSkip 按可跳过的缩放产能 skip 定位开工时刻（前缀恰等于 skip 时从下一段开工）。
func (wp *workPrefix) startForSkip(skip num.U128) int64 {
	i := sort.Search(len(wp.segs), func(i int) bool { return skip.Less(wp.prefix[i+1]) })
	seg := wp.segs[i]
	return seg.endUs - int64(wp.prefix[i+1].Sub(skip).CeilDiv64(seg.effBp))
}

// BackwardLatestStart 在 ForwardBounded 的视界和闭截止内，找不早于 lowerUs 的最迟可行开工。调用方保证 lowerUs 不早于
// FirstDay+1 零点。
func (c *Calendar) BackwardLatestStart(s Subject, urgent bool, lowerUs, finishByUs, workUs int64, maxDay int32) (int64, bool) {
	wp := c.axis(c.bucketOf(s), urgent)
	horizonEnd := dayStart(maxDay + 1)
	var start int64
	if workUs == 0 {
		// 点事件可落在截止上，班段和视界均不含右端点。
		var ok bool
		start, ok = wp.latestPointBefore(min(finishByUs, horizonEnd-1))
		if !ok {
			return 0, false
		}
	} else {
		total := wp.scaledUntil(min(finishByUs, horizonEnd))
		need := num.Mul64(uint64(workUs), FullEffBp)
		if total.Less(need) {
			return 0, false
		}
		start = wp.startForSkip(total.Sub(need))
	}
	if start < lowerUs {
		return 0, false
	}
	return start, true
}

// BackwardLatestStartDeficit 在 (lowerUs, horizonEnd] 内按工作轴逆推最迟开工；finishByUs 不在该区间内时按满效线性微秒回退，
// 区间产能不足时从 lowerUs 起向左扣除缺口工作微秒。调用方保证 lowerUs 不早于 FirstDay+1 零点。
func (c *Calendar) BackwardLatestStartDeficit(s Subject, urgent bool, lowerUs, finishByUs, workUs int64, maxDay int32) int64 {
	horizonEnd := dayStart(maxDay + 1)
	if finishByUs <= lowerUs || finishByUs > horizonEnd {
		return finishByUs - workUs
	}
	wp := c.axis(c.bucketOf(s), urgent)
	if workUs == 0 {
		if pt, ok := wp.latestPointBefore(min(finishByUs, horizonEnd-1)); ok {
			return max(lowerUs, pt)
		}
		return lowerUs
	}
	total := wp.scaledUntil(finishByUs)
	avail := total.Sub(wp.scaledUntil(lowerUs))
	need := num.Mul64(uint64(workUs), FullEffBp)
	if avail.Less(need) {
		return lowerUs - int64(need.Sub(avail).CeilDiv64(FullEffBp))
	}
	return wp.startForSkip(total.Sub(need))
}

// WorkingUsBetween 是主体 s 许可该优先级的有效班段落在 [startUs, endUs) 里的总长（µs，不按效率折算），endUs 早于 startUs 时是
// [endUs, startUs) 里总长的相反数，两端相等为 0。班段按主体所在的桶取，跨零点的班段按跨夜覆盖后的归属计入，不看资源状态与停机。调
// 用方保证两端都在可查询范围 [FirstDay+1 零点, LastDay+1 零点] 内。
func (c *Calendar) WorkingUsBetween(s Subject, urgent bool, startUs, endUs int64) int64 {
	wp := c.axis(c.bucketOf(s), urgent)
	return wp.rawUntil(endUs) - wp.rawUntil(startUs)
}

// EffectiveScaledBetween 是主体 s 许可该优先级的有效班段落在 [startUs, endUs) 里按各段效率折算的有效产能 Σ Δt × effBp
// （µs·万分比）：班段止于 LastDay+1 零点（视界最后一日跨出的尾段丢弃），[startUs, endUs) 越出它的部分产能为 0。口径同
// WorkingUsBetween（按桶取班段、不看资源状态与停机）。调用方保证 startUs ≤ endUs 且 startUs 不早于 FirstDay+1 零点。
func (c *Calendar) EffectiveScaledBetween(s Subject, urgent bool, startUs, endUs int64) num.U128 {
	wp := c.axis(c.bucketOf(s), urgent)
	return wp.scaledUntil(endUs).Sub(wp.scaledUntil(startUs))
}

// DayCursor 沿自然日逐日前进，交出主体所在桶许可任一优先级的有效班段，跨零点的班段按自然日切开。桶的班段在建游标时取用
// （首次取用才展开），游标只在已展开的班段上单调推进，不为未触达的日另建任何东西。
type DayCursor struct {
	pieces []Piece
	i      int
	day    int32
}

// Days 建一个从自然日 fromDay 开始的日游标：二分定位首个终点晚于 fromDay 零点的班段。
func (c *Calendar) Days(s Subject, fromDay int32) DayCursor {
	pieces := c.piecesOf(c.bucketOf(s))
	return DayCursor{pieces: pieces, i: firstEndAfter(pieces, dayStart(fromDay)), day: fromDay}
}

// Next 交出游标当前自然日裁到当日的许可班段（两类许可都关的段不在内），并前进到次日。
func (d *DayCursor) Next() []Piece {
	lo := dayStart(d.day)
	d.day++
	clipped, i := clipDay(d.pieces, d.i, lo, dayStart(d.day))
	d.i = i
	allowed := clipped[:0]
	for _, p := range clipped {
		if p.AllowNormal || p.AllowUrgent {
			allowed = append(allowed, p)
		}
	}
	return allowed
}
