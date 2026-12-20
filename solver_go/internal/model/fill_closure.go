package model

import "aps/solver_go/internal/wire"

// 本文件是底盘保留集的唯一闭包实现。闭包沿准入的未裁剪工艺图（Frame.Succs）只向直接后道传播，不向前道传播；合并外协组
// （Frame.Group）任一成员被释放时整组成员一起释放。A 卡保留集取 InsertOnlyFills，S0～S5 复核由 AssessFills.Retained 交出安全保留集，
// B 卡切点释放闭包取 ReleaseFills。

// InsertOnlyFills 是 A 卡保留集（FillIdx 升序）：全部底盘候选减去从暂停工序（SolveOps.HasExecRelease）出发的释放闭包。闭包遇执行
// 锚点（确认完工、在制续占与合并外协组实绩派生成员，见 fillAnchor）截断。
func (f *Frame) InsertOnlyFills() []uint32 {
	req := f.Request()
	stop := make([]bool, f.OpCount())
	var roots []int
	for i, op := range req.SolveOps {
		if op.HasExecRelease {
			roots = append(roots, i)
		}
		if s, seeded := f.SeedOf(i); seeded {
			stop[i] = fillAnchor(req.SolveSeeds[s].Kind)
		}
	}
	all := make([]uint32, len(req.SolveFills))
	for k := range all {
		all[k] = uint32(k)
	}
	return f.fillRemaining(all, f.fillReleased(roots, stop))
}

// ReleaseFills 是安全保留集 retained（消费 AssessFills.Retained，FillIdx 升序）释放其中的 roots（FillIdx）沿直接后道与合并外协组
// 闭包后的剩余（FillIdx 升序）；不截断（供 B 卡切点释放开工不早于切点的候选）。
func (f *Frame) ReleaseFills(retained, roots []uint32) []uint32 {
	fills := f.Request().SolveFills
	start := make([]int, len(roots))
	for j, k := range roots {
		start[j] = int(fills[k].OpIdx)
	}
	return f.fillRemaining(retained, f.fillReleased(start, nil))
}

// fillAnchor 是硬底种子依据是否截断释放闭包：确认完工、在制续占与合并外协组实绩派生成员是执行锚点；钉死与不重排时段不截断（闭包
// 可穿过它们到达更下游的底盘候选）。
func fillAnchor(kind wire.SolveSeedKind) bool {
	switch kind {
	case wire.SolveSeedCompleted, wire.SolveSeedContinuation, wire.SolveSeedGroupDerived:
		return true
	case wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
	}
	return false
}

// fillReleased 是从工序行 roots 出发的释放闭包（按工序行）：可穿过非底盘行；stop（按工序行，nil 为不截断）里的行截断传播，起点本
// 身照样释放；被释放行所在合并外协组的成员一起释放，每组只展开一次，整趟 O(V+E)。roots 是调用方的临时表，用作工作栈。截断只看单
// 行：执行锚点所在组的成员全是锚点（组有实绩时未报工成员都是组派生成员，续占是自制、没有组），逐行截断即整组截断。
func (f *Frame) fillReleased(roots []int, stop []bool) []bool {
	released := make([]bool, f.OpCount())
	expanded := make([]bool, len(f.req.SolveExtGroups))
	f.propagateRelease(released, expanded, roots, stop)
	return released
}

// propagateRelease 把 roots 及其释放闭包增量并入 released（expanded 跨多轮复用以保整趟 O(V+E)）。
func (f *Frame) propagateRelease(released, expanded []bool, roots []int, stop []bool) {
	queue := roots[:0]
	for _, r := range roots {
		if !released[r] {
			released[r] = true
			queue = append(queue, r)
		}
	}
	release := func(i uint32) {
		if !released[i] && (stop == nil || !stop[i]) {
			released[i] = true
			queue = append(queue, int(i))
		}
	}
	for len(queue) > 0 {
		op := queue[len(queue)-1]
		queue = queue[:len(queue)-1]
		for _, s := range f.Succs(op) {
			release(s)
		}
		if g := f.Group(op); g.Has && !expanded[g.Idx] {
			expanded[g.Idx] = true
			for _, m := range f.GroupMembers(g.Idx) {
				release(m)
			}
		}
	}
}

// fillRemaining 是保留集 retained 里所在工序行未被释放的候选，保持原序。
func (f *Frame) fillRemaining(retained []uint32, released []bool) []uint32 {
	fills := f.Request().SolveFills
	out := make([]uint32, 0, len(retained))
	for _, k := range retained {
		if !released[fills[k].OpIdx] {
			out = append(out, k)
		}
	}
	return out
}
