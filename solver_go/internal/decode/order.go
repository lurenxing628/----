package decode

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 批次策略的优先级分：critical 100、urgent 60、normal 20。
var priorityScore = [...]uint32{wire.SolvePriorityCritical: 100, wire.SolvePriorityUrgent: 60, wire.SolvePriorityNormal: 20}

// PriorityWeight 是优先级的整数权重：critical 3、urgent 2、normal 1。
func PriorityWeight(p wire.SolvePriority) int64 { return 3 - int64(p) }

// rankBatches 定本趟批次次序 batchOrder（BatchSequence）与它的逆映射 batchRank（批次 → 名次，SGS 派键用）。
func (d *decoder) rankBatches() {
	d.batchOrder = BatchSequence(&d.c, &d.dec)
	for k, b := range d.batchOrder {
		d.batchRank[b] = uint32(k)
	}
}

// BatchSequence 是决策 d 在卡 c 上解码用的批次次序（解码器排批次的唯一实现），只排本卡可移动批次（c.MovableBatches()；没有待排工
// 序的批次不参与派工，次序与它们无关）：d.BatchOrder 非 nil 时就是它本身；否则把可移动批次按 d.Sort 排（平局一律按批次下标，即批
// 次号次序）：
//   - Priority：(优先级名次, 交期（无交期按 9999-12-31）)；
//   - Due：(无交期在后, 交期, 优先级名次)；
//   - Weighted：权重分降序，分 = 优先级权重×优先级分 + 交期权重×交期分，交期分 = 100 − min(max(交期 − 排产起日, 0), 100)，无交期 0；
//   - Fifo：(无创建时刻在后, 创建时刻)。
//
// 结果只读：d.BatchOrder 非 nil 时与它共享底层数组。
func BatchSequence(c *model.CardEnv, d *Decision) []uint32 {
	if d.BatchOrder != nil {
		return d.BatchOrder
	}
	req := c.Request()
	batches := req.SolveBatches
	ids := slices.Clone(c.MovableBatches())
	dueKey := func(b wire.SolveBatchRow) int32 {
		if b.HasDueDay {
			return b.DueDay
		}
		return model.NoDueDay
	}
	baseDay := calendar.DayOf(req.WindowStartUs)
	weighted := func(b wire.SolveBatchRow) uint32 {
		dueScore := uint32(0)
		if b.HasDueDay {
			dueScore = uint32(100 - min(max(int64(b.DueDay)-int64(baseDay), 0), 100))
		}
		return uint32(d.PriorityWeight)*priorityScore[b.Priority] + uint32(d.DueWeight)*dueScore
	}
	slices.SortFunc(ids, func(x, y uint32) int {
		a, b := batches[x], batches[y]
		var c int
		switch d.Sort {
		case wire.SolveSortPriority:
			c = cmp.Or(cmp.Compare(a.Priority, b.Priority), cmp.Compare(dueKey(a), dueKey(b)))
		case wire.SolveSortDue:
			c = cmp.Or(compareBool(!a.HasDueDay, !b.HasDueDay), cmp.Compare(dueKey(a), dueKey(b)), cmp.Compare(a.Priority, b.Priority))
		case wire.SolveSortWeighted:
			c = cmp.Compare(weighted(b), weighted(a))
		case wire.SolveSortFifo:
			c = cmp.Or(compareBool(!a.HasCreatedAt, !b.HasCreatedAt), cmp.Compare(a.CreatedAtUs, b.CreatedAtUs))
		}
		return cmp.Or(c, cmp.Compare(x, y))
	})
	return ids
}

// compareBool 把 false 排在 true 之前。
func compareBool(a, b bool) int {
	switch {
	case a == b:
		return 0
	case a:
		return 1
	}
	return -1
}
