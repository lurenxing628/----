package slot

import "aps/solver_go/internal/model"

// memoState 是单配对槽位记忆的状态。
type memoState uint8

const (
	memoEmpty    memoState = iota // 尚未放置
	memoComplete                  // 持有最近一次完整放置结果与当时两侧段数
	memoPrunedLB                  // 上次因早停界放弃，持有合法开工下界 lbStartUs
)

// PairMemo 是单趟解码里单个 (工序, 配对) 的几何槽位记忆（零值可用，不跨 goroutine 共享）。一趟里时间线只增不减、该配对的 Probe
// 在工序停留在就绪集期间不变，于是：
//   - memoComplete 且两侧都没有新增段时，结果不变，直接按当前早停界判定是否剪掉（即使被更紧的界剪掉仍保持 memoComplete）；
//   - memoComplete（仅 Placed）且段数变化时，零工时点事件或原槽位 [S, E) 在两侧仍无冲突则刷新段数并复用；有冲突时无截止从 S 续算、
//     有截止从放行下界重算，结果覆写原状态；
//   - memoComplete（DeadlineExceeded / CalendarExhausted）且段数变化时一律从放行下界重算并覆写状态；
//   - memoPrunedLB 且当前界仍剪掉 lbStartUs 时直接放弃；界相等、放宽或撤销时从放行下界重算并覆写状态。
type PairMemo struct {
	state        memoState
	slot         Slot
	machineSegs  int
	operatorSegs int
	lbStartUs    int64
}

// Place 是同一 Probe 在早停界 bound 下的放置（口径见 PairMemo）。没有界时与从放行下界直接 Place 逐字段相同；有界时开工晚于界的放
// 下一律剪掉（pruned 为真，Slot 无意义），未剪掉的放下与直接放置相同，越截止与日历耗尽可能被剪掉，也可能照常交出。
func (m *PairMemo) Place(env *model.CardEnv, p Probe, bound Bound, machine, operator *Timeline) (s Slot, pruned bool) {
	machineSegs, operatorSegs := machine.Len(), operator.Len()
	from := p.ReleaseUs
	switch m.state {
	case memoEmpty:
	case memoComplete:
		if m.machineSegs == machineSegs && m.operatorSegs == operatorSegs {
			return m.slot, bound.prunes(m.slot.StartUs)
		}
		switch m.slot.Outcome {
		case Placed:
			hit := false
			if p.WorkUs > 0 {
				_, hit = shiftEnd(machine.steps, m.slot.StartUs, m.slot.EndUs)
				if !hit {
					_, hit = shiftEnd(operator.steps, m.slot.StartUs, m.slot.EndUs)
				}
			}
			if !hit {
				m.machineSegs, m.operatorSegs = machineSegs, operatorSegs
				return m.slot, bound.prunes(m.slot.StartUs)
			}
			if !p.HasFinishBy {
				from = m.slot.StartUs
			}
		case DeadlineExceeded, CalendarExhausted:
		}
	case memoPrunedLB:
		if bound.prunes(m.lbStartUs) {
			return Slot{}, true
		}
	}
	s, aborted, lb := Place(env, p, bound, from, machine, operator)
	if aborted {
		*m = PairMemo{state: memoPrunedLB, lbStartUs: lb}
		return Slot{}, true
	}
	*m = PairMemo{state: memoComplete, slot: s, machineSegs: machineSegs, operatorSegs: operatorSegs}
	return s, false
}
