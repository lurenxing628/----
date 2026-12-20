package decode

import (
	"cmp"
	"math/bits"
	"slices"

	"aps/solver_go/internal/model"
)

const demandWindow = 64

type chainState struct {
	members []uint32
	head    int // 首个有效成员，耗尽或整批作废时等于 len(members)
}

type pairMaskEntry struct {
	pair resourcePair
	mask uint64
}

func comparePairMask(a, b pairMaskEntry) int {
	return cmp.Or(cmp.Compare(a.pair.machine, b.pair.machine), cmp.Compare(a.pair.operator, b.pair.operator))
}

// 需求窗口只取前 64 条活链，按批次名次、批内首成员 (Seq, OpIdx) 排序。链只会耗尽或作废，
// 每次从 next 补满窗口，再把第 i 条链首映射到第 i 位。
type demandState struct {
	chains  []chainState
	chainOf []int32
	alive   []bool
	batchLo []int // 批次 → 其链在 chains 里的区间 [batchLo, batchHi)
	batchHi []int
	stale   bool
	window  []int
	next    int

	headBit   []uint64        // 按工序，窗内链首各占一位
	resMask   []uint64        // 按 ResourceID，单侧即挡住的链首（机台与人员 ID 不相交）
	pairMasks []pairMaskEntry // 按 (设备, 人员) 升序合并的精确配对
}

func newDemandState(n, nb, nr int) demandState {
	return demandState{
		chainOf: make([]int32, n), alive: make([]bool, n), batchLo: make([]int, nb), batchHi: make([]int, nb),
		headBit: make([]uint64, n), resMask: make([]uint64, nr),
		pairMasks: make([]pairMaskEntry, 0, 2*demandWindow), window: make([]int, 0, demandWindow),
	}
}

func (s *demandState) reset(c *model.CardEnv, batchOrder []uint32) {
	s.chains = s.chains[:0]
	clear(s.alive)
	clear(s.headBit)
	s.window, s.next, s.stale = s.window[:0], 0, true
	if !c.Request().AutoAssign {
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

func (s *demandState) complete(op uint32) {
	if !s.alive[op] {
		return
	}
	s.alive[op], s.headBit[op], s.stale = false, 0, true
	c := &s.chains[s.chainOf[op]]
	for c.head < len(c.members) && !s.alive[c.members[c.head]] {
		c.head++
	}
}

// 批次序派工失败时作废同批剩余声明。SGS 首次失败后没有可行槽位，不再比较配对。
func (s *demandState) blockBatch(batch uint32) {
	for k := s.batchLo[batch]; k < s.batchHi[batch]; k++ {
		c := &s.chains[k]
		for _, m := range c.members[c.head:] {
			s.alive[m], s.headBit[m], s.stale = false, 0, true
		}
		c.head = len(c.members)
	}
}

func (s *demandState) live(k int) bool {
	c := s.chains[k]
	return c.head < len(c.members)
}

func (d *decoder) refreshDemand() {
	s := &d.demand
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

	clear(s.resMask)
	s.pairMasks = s.pairMasks[:0]
	exact := func(m, o model.ResourceID, bit uint64) {
		s.pairMasks = append(s.pairMasks, pairMaskEntry{pair: resourcePair{m, o}, mask: bit})
	}
	for i, k := range s.window {
		c := s.chains[k]
		h, bit := c.members[c.head], uint64(1)<<i
		s.headBit[h] = bit
		if pin := d.pinOf[h]; pin >= 0 {
			p := d.dec.Pins[pin]
			s.resMask[p.Machine] |= bit
			if d.c.Capacity(p.Operator) == 1 {
				s.resMask[p.Operator] |= bit
			}
		} else {
			d.c.AddDemandMask(h, bit, s.resMask, exact)
		}
	}
	slices.SortFunc(s.pairMasks, comparePairMask)
	merged := s.pairMasks[:0]
	for _, e := range s.pairMasks {
		if n := len(merged); n > 0 && merged[n-1].pair == e.pair {
			merged[n-1].mask |= e.mask
		} else {
			merged = append(merged, e)
		}
	}
	s.pairMasks, s.stale = merged, false
}

// demandScore 是配对挡住的窗口链首数，当前工序自己不算。
func (d *decoder) demandScore(current uint32, pair resourcePair) int {
	s := &d.demand
	mask := s.resMask[pair.machine] | s.resMask[pair.operator]
	if i, ok := slices.BinarySearchFunc(s.pairMasks, pairMaskEntry{pair: pair}, comparePairMask); ok {
		mask |= s.pairMasks[i].mask
	}
	return bits.OnesCount64(mask &^ s.headBit[current])
}

// demandCompare 仅在当前工序有声明时，用挡住的链首数给同完工、同换型的候选破平。
func (d *decoder) demandCompare(current uint32, a, b resourcePair) int {
	if !d.demand.alive[current] {
		return 0
	}
	d.refreshDemand()
	return cmp.Compare(d.demandScore(current, a), d.demandScore(current, b))
}
