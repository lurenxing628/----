package decode

import (
	"cmp"

	"aps/solver_go/internal/model"
)

// demandWindow 是资源需求提示看的链数上限。
const demandWindow = 64

// chainState 是一条资源需求链的进度：head 是首个仍有效的成员位置；dead 表示所在批次已阻塞、整链作废。
type chainState struct {
	members []uint32
	head    int
	dead    bool
}

// demandState 是一趟解码的资源需求提示：链只在自动派工时存在（否则没有链、没有有效声明，各方法直接返回），按批次名次、批内按首成
// 员 (Seq, OpIdx) 排好；alive 标记仍有效的声明。窗口是前 64 条活链：链只会作废或耗尽、不会复活，所以 window 按链序保存在窗的链，
// 有声明失效后惰性刷新——原地压掉不再活的链，再从单调游标 next 往后补满；heads 是窗口链首、isHead 标记它们。totals 缓存当前窗口下
// 各配对挡住的链首数，窗口刷新时清空。
type demandState struct {
	chains  []chainState
	chainOf []int32 // 工序 → 所在链（只对有声明的工序有意义）
	alive   []bool  // 声明仍有效：有声明、未完成、所在批次未阻塞（SGS 首现失败后不再读取，见 blockBatch）
	batchLo []int   // 批次 → 其链在 chains 里的区间 [batchLo, batchHi)
	batchHi []int
	stale   bool
	window  []int // 在窗的链下标，按链序
	next    int   // 尚未进过窗口的首条链
	heads   []uint32
	isHead  []bool
	totals  map[resourcePair]int
}

func newDemandState(n, nb int) demandState {
	return demandState{
		chainOf: make([]int32, n), alive: make([]bool, n), batchLo: make([]int, nb), batchHi: make([]int, nb),
		isHead: make([]bool, n), totals: map[resourcePair]int{},
	}
}

// reset 为卡 c 的一趟重建链：自动派工时按批次名次 batchOrder 取各批的资源需求链，其余情形没有链。
func (s *demandState) reset(c *model.CardEnv, batchOrder []uint32, autoAssign bool) {
	s.chains = s.chains[:0]
	clear(s.alive)
	clear(s.isHead)
	clear(s.batchLo)
	clear(s.batchHi)
	s.window, s.heads, s.next, s.stale = s.window[:0], s.heads[:0], 0, true
	clear(s.totals)
	if !autoAssign {
		return
	}
	for _, batch := range batchOrder {
		s.batchLo[batch] = len(s.chains)
		for _, ch := range c.DemandChains(batch) {
			for _, m := range ch.Members {
				s.chainOf[m], s.alive[m] = int32(len(s.chains)), true
			}
			s.chains = append(s.chains, chainState{members: ch.Members})
		}
		s.batchHi[batch] = len(s.chains)
	}
}

// complete 让排入成功的工序仍有效的声明失效，并弹掉它所在链首的失效成员。
func (s *demandState) complete(op uint32) {
	if !s.alive[op] {
		return
	}
	s.alive[op], s.stale = false, true
	c := &s.chains[s.chainOf[op]]
	for c.head < len(c.members) && !s.alive[c.members[c.head]] {
		c.head++
	}
}

// blockBatch 作废批次的全部链及其声明。只有批次序的失败需要它：SGS 首现失败时就绪候选已全员没有可行槽位，失败又不释放资源，此后
// 不再有排入与配对破平，需求不再读取。
func (s *demandState) blockBatch(batch uint32) {
	for k := s.batchLo[batch]; k < s.batchHi[batch]; k++ {
		c := &s.chains[k]
		c.dead = true
		for _, m := range c.members {
			s.stale = s.stale || s.alive[m]
			s.alive[m] = false
		}
	}
}

func (s *demandState) live(k int) bool {
	c := s.chains[k]
	return !c.dead && c.head < len(c.members)
}

// refresh 在有声明失效后重算窗口：前 64 条活链（未作废且还有成员）与它们的链首。
func (s *demandState) refresh() {
	if !s.stale {
		return
	}
	kept := s.window[:0]
	for _, k := range s.window {
		if s.live(k) {
			kept = append(kept, k)
		}
	}
	s.window = kept
	for ; len(s.window) < demandWindow && s.next < len(s.chains); s.next++ {
		if s.live(s.next) {
			s.window = append(s.window, s.next)
		}
	}
	for _, h := range s.heads {
		s.isHead[h] = false
	}
	s.heads = s.heads[:0]
	for _, k := range s.window {
		c := s.chains[k]
		h := c.members[c.head]
		s.heads = append(s.heads, h)
		s.isHead[h] = true
	}
	clear(s.totals)
	s.stale = false
}

// demandScore 是配对挡住的窗口链首数：窗口里全部候选配对都被它挡住的链首各记一，当前工序自己不算。
func (d *decoder) demandScore(current uint32, pair resourcePair) int {
	s := &d.demand
	total, cached := s.totals[pair]
	if !cached {
		for _, h := range s.heads {
			if d.blocksAllPairs(h, pair.machine, pair.operator) {
				total++
			}
		}
		s.totals[pair] = total
	}
	if s.isHead[current] && d.blocksAllPairs(current, pair.machine, pair.operator) {
		total--
	}
	return total
}

// demandCompare 比较前两项（完工、换型）相同的候选配对 a、b 的资源需求（三向，挡住链首少者在前）：当前工序没有有效声明时为 0，
// 交回元组比较。派工中的工序声明有效当且仅当它有声明（它未完成，所在批次也未阻塞）。
func (d *decoder) demandCompare(current uint32, a, b resourcePair) int {
	if !d.demand.alive[current] {
		return 0
	}
	d.demand.refresh()
	return cmp.Compare(d.demandScore(current, a), d.demandScore(current, b))
}
