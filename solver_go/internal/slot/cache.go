package slot

import "aps/solver_go/internal/model"

// Cache 是单趟解码的几何槽位缓存：按放置输入 Probe 记最近一次完整（没有被早停界截断）的放置结果与当时两侧时间线的段数。一趟里
// 时间线只增不减，人员日历、停机与窗口不变，于是：
//   - 两侧都没有新增段时结果不变；
//   - 原结局是放下、原槽位 [S, E) 在两侧时间线上仍无冲突时结果不变：不晚于 S 的尝试完工都不晚于 E、不越截止，更早的起点加了约束仍
//     不可行，放置仍停在 [S, E)；
//   - 原槽位有了冲突、没有截止时从 S 续算：没有截止就没有中途终止，续算与重算收敛到同一个最早可行槽位；有截止时结局取决于轨迹上
//     首次越截止的那次尝试，从放行下界重算；
//   - 原结局不是放下时从放行下界重算。
//
// 早停界不进缓存键：命中时按界判定是否剪掉缓存的槽位，被界截断的放置不写入。Cache 只服务一趟解码（换趟前 Reset），不跨 goroutine
// 共享。
type Cache struct{ entries map[Probe]cacheEntry }

type cacheEntry struct {
	slot         Slot
	machineSegs  int
	operatorSegs int
}

// NewCache 建一份空缓存。
func NewCache() Cache { return Cache{entries: map[Probe]cacheEntry{}} }

// Reset 清空缓存，供同一解码槽的下一趟复用：缓存的有效性绑定一趟里只增不减的时间线，换趟必须与时间线一起清空。
func (c *Cache) Reset() { clear(c.entries) }

// Place 是 Probe 在早停界 bound 下的放置（口径见 Cache）。没有界时与从放行下界直接 Place 逐字段相同；有界时开工晚于界的放下一律
// 剪掉（pruned 为真，Slot 无意义），未剪掉的放下与直接放置相同，越截止与日历耗尽可能被剪掉，也可能照常交出。
func (c *Cache) Place(env *model.CardEnv, p Probe, bound Bound, machine, operator *Timeline) (s Slot, pruned bool) {
	machineSegs, operatorSegs := len(machine.segs), len(operator.segs)
	from := p.ReleaseUs
	if e, ok := c.entries[p]; ok {
		if e.machineSegs == machineSegs && e.operatorSegs == operatorSegs {
			return e.slot, bound.prunes(e.slot.StartUs)
		}
		switch e.slot.Outcome {
		case Placed:
			_, machineHit := machine.shiftEnd(e.slot.StartUs, e.slot.EndUs)
			_, operatorHit := operator.shiftEnd(e.slot.StartUs, e.slot.EndUs)
			if !machineHit && !operatorHit {
				c.entries[p] = cacheEntry{slot: e.slot, machineSegs: machineSegs, operatorSegs: operatorSegs}
				return e.slot, bound.prunes(e.slot.StartUs)
			}
			if !p.HasFinishBy {
				from = e.slot.StartUs
			}
		case DeadlineExceeded, CalendarExhausted:
		}
	}
	s, aborted := Place(env, p, bound, from, machine, operator)
	if !aborted {
		c.entries[p] = cacheEntry{slot: s, machineSegs: machineSegs, operatorSegs: operatorSegs}
	}
	return s, aborted
}
