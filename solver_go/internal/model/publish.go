package model

import "aps/solver_go/internal/wire"

// CheckPublication 是本卡一组结果（SolveResultRow，按派工顺序）的三项结果相关发布复核，普通与分件模式同一口径，按下列先后：
//   - PointDurationNonzero：首个排成零时长、却不是零工时自制工序（PointEligible 为假）的结果行；
//   - EmptyPlan：硬底种子、本卡保留底盘与结果三者都空；
//   - PredBlockedByFixed：按处置行序（未裁剪拓扑序 TopoOrder，即 OrderRank 的 (批次, 序号, OpID)）首个前道悬空的固定安排（硬底种
//     子或保留底盘），取它按宿主前道序首个未排入的前道；拒绝行带该前道沿未裁剪工艺图可达的最早异组固定后继（本卡固定时窗
//     windows）。
//
// 新排结果的前道都在它之前排入（解码按前道放行、前道失败连带跳过），所以只有固定安排会悬空；被堵的前道是本卡待排工序（已过
// 分类的固定安排不会有被跳过的前道），且经该固定安排可达异组固定后继。被拒时交出拒绝行与 true。
func (c *CardEnv) CheckPublication(results []wire.SolveResultRow) (wire.SolveCardRejectionRow, bool) {
	ops := c.Request().SolveOps
	for _, r := range results {
		if r.StartUs == r.EndUs && !ops[r.OpIdx].PointEligible {
			return wire.SolveCardRejectionRow{Code: wire.SolveRejectPointDurationNonzero, OpIdx: r.OpIdx}, true
		}
	}
	if len(c.Seeds()) == 0 {
		if len(results) == 0 {
			return wire.SolveCardRejectionRow{Code: wire.SolveRejectEmptyPlan}, true
		}
		return wire.SolveCardRejectionRow{}, false
	}
	placed := make([]bool, len(ops))
	for _, r := range results {
		placed[r.OpIdx] = true
	}
	for i := range placed {
		placed[i] = placed[i] || c.IsSeed(i)
	}
	for _, i := range c.TopoOrder() {
		if !c.IsSeed(i) {
			continue
		}
		for _, p := range c.Preds(i) {
			if placed[p] {
				continue
			}
			w := c.windows.rows[p]
			var succIdx uint32
			var succStartUs int64
			var succBasis wire.FixedBasis
			if w.succ >= 0 {
				succIdx, succStartUs, succBasis = uint32(w.succ), w.succStartUs, w.succBasis
			} else {
				fixed := c.windows.seedStarts[i]
				succIdx, succStartUs, succBasis = uint32(i), fixed.startUs, fixed.basis
			}
			return wire.SolveCardRejectionRow{
				Code: wire.SolveRejectPredBlockedByFixed, OpIdx: p,
				SuccOpIdx: succIdx, SuccStartUs: succStartUs, SuccBasis: succBasis,
			}, true
		}
	}
	return wire.SolveCardRejectionRow{}, false
}
