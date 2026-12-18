package model

import (
	"cmp"
	"slices"

	"aps/solver_go/internal/wire"
)

// buildGraph 建未裁剪工艺图：前道按宿主原序切成逐行视图（同一底层数组），后道按 OpIdx 升序，准入交出的拓扑序配上它的逆序与按批
// 切分；同时建各合并外协组的成员表（OpIdx 升序）。
func (f *Frame) buildGraph() {
	ops := f.req.SolveOps
	n := len(ops)
	items := make([]uint32, len(f.req.SolvePreds))
	for j, r := range f.req.SolvePreds {
		items[j] = r.PredOpIdx
	}
	f.preds = make([][]uint32, n)
	succCount := make([]uint32, n)
	lo := 0
	for i, op := range ops {
		f.preds[i] = items[lo : lo+int(op.PredCount)]
		lo += int(op.PredCount)
		for _, p := range f.preds[i] {
			succCount[p]++
		}
	}
	succItems := make([]uint32, len(items))
	f.succs = make([][]uint32, n)
	lo = 0
	for i, c := range succCount {
		f.succs[i] = succItems[lo : lo : int(c)+lo]
		lo += int(c)
	}
	for i := range n {
		for _, p := range f.preds[i] {
			f.succs[p] = append(f.succs[p], uint32(i))
		}
	}
	f.revTopo = make([]int, n)
	for k, i := range f.topo {
		f.revTopo[n-1-k] = i
	}
	nb := len(f.req.SolveBatches)
	f.batchLo = make([]uint32, nb+1)
	for _, op := range ops {
		f.batchLo[op.BatchIdx+1]++
	}
	for b := range nb {
		f.batchLo[b+1] += f.batchLo[b]
	}
	groupCount := make([]uint32, len(f.req.SolveExtGroups)+1)
	for _, op := range ops {
		if op.HasExtGroup {
			groupCount[op.ExtGroupIdx+1]++
		}
	}
	for g := range len(f.req.SolveExtGroups) {
		groupCount[g+1] += groupCount[g]
	}
	f.groupLo = groupCount
	f.groupRows = make([]uint32, groupCount[len(groupCount)-1])
	fill := slices.Clone(groupCount[:len(groupCount)-1])
	for i, op := range ops {
		if op.HasExtGroup {
			f.groupRows[fill[op.ExtGroupIdx]] = uint32(i)
			fill[op.ExtGroupIdx]++
		}
	}
}

// buildSeeds 建工序行到硬底种子与底盘候选的下标，硬底种子的固定安排（宿主序），以及按种子顺序的占用表（分段按种子顺序铺满
// SolveSeedSegs，准入按依据唯一编码）：Completed 与 Continuation 取各段（正长自制恒有分段，外协与零长自制没有）；正长自制的 Pinned
// 与 HoldWindow 整段占原设备、人员；GroupDerived 是外协、不占。历史实占是占用的前缀：Completed 全部、Continuation 除末段外全部，
// 其余没有。
func (f *Frame) buildSeeds() {
	n := len(f.req.SolveOps)
	f.seedOf, f.fillOf = make([]int32, n), make([]int32, n)
	for i := range n {
		f.seedOf[i], f.fillOf[i] = -1, -1
	}
	for k, fl := range f.req.SolveFills {
		f.fillOf[fl.OpIdx] = int32(k)
	}
	seeds := f.req.SolveSeeds
	f.hardSeeds = make([]CardSeed, len(seeds))
	f.seedOccLo = make([]uint32, len(seeds)+1)
	f.seedHistHi = make([]uint32, len(seeds))
	seg := 0
	for s, seed := range seeds {
		f.seedOf[seed.OpIdx] = int32(s)
		f.hardSeeds[s] = CardSeed{OpIdx: seed.OpIdx, StartUs: seed.StartUs, EndUs: seed.EndUs}
		segs := f.req.SolveSeedSegs[seg : seg+int(seed.SegCount)]
		seg += int(seed.SegCount)
		lo, history := len(f.seedOccs), 0
		switch seed.Kind {
		case wire.SolveSeedCompleted, wire.SolveSeedContinuation:
			for _, g := range segs {
				f.seedOccs = append(f.seedOccs, Occupancy{
					Machine: ResourceID(g.MachineIdx), Operator: f.operatorID(g.OperatorIdx), StartUs: g.StartUs, EndUs: g.EndUs,
				})
			}
			history = len(segs)
			if seed.Kind == wire.SolveSeedContinuation {
				history-- // 末段是未来续占尾段
			}
		case wire.SolveSeedPinned, wire.SolveSeedHoldWindow:
			if !f.req.SolveOps[seed.OpIdx].External && seed.StartUs < seed.EndUs {
				f.seedOccs = append(f.seedOccs, Occupancy{
					Machine: ResourceID(seed.MachineIdx), Operator: f.operatorID(seed.OperatorIdx), StartUs: seed.StartUs, EndUs: seed.EndUs,
				})
			}
		case wire.SolveSeedGroupDerived:
		}
		f.seedOccLo[s+1] = uint32(len(f.seedOccs))
		f.seedHistHi[s] = uint32(lo + history)
	}
}

// buildOutsideOwners 按 OpID 在工序表（OpID 严格升序）里二分一次每条范围外占用所属的工序行。
func (f *Frame) buildOutsideOwners() {
	ops := f.req.SolveOps
	f.outsideOwner = make([]int32, len(f.req.SolveOutside))
	for j, o := range f.req.SolveOutside {
		f.outsideOwner[j] = -1
		if k, found := slices.BinarySearchFunc(ops, o.OpID, func(row wire.SolveOpRow, id int64) int {
			return cmp.Compare(row.OpID, id)
		}); found {
			f.outsideOwner[j] = int32(k)
		}
	}
}

// buildChangeoverBg 按设备分桶纯换型背景，桶内按 (StartUs, EndUs, OpID) 升序。
func (f *Frame) buildChangeoverBg() {
	m := f.machineCount
	f.bgLo = make([]uint32, m+1)
	for _, b := range f.req.SolveChangeoverBg {
		f.bgLo[b.MachineIdx+1]++
	}
	for k := range m {
		f.bgLo[k+1] += f.bgLo[k]
	}
	f.bgRows = make([]wire.SolveChangeoverBgRow, len(f.req.SolveChangeoverBg))
	fill := slices.Clone(f.bgLo[:m])
	for _, b := range f.req.SolveChangeoverBg {
		f.bgRows[fill[b.MachineIdx]] = b
		fill[b.MachineIdx]++
	}
	for k := range m {
		slices.SortFunc(f.bgRows[f.bgLo[k]:f.bgLo[k+1]], func(a, b wire.SolveChangeoverBgRow) int {
			return cmp.Or(cmp.Compare(a.StartUs, b.StartUs), cmp.Compare(a.EndUs, b.EndUs), cmp.Compare(a.OpID, b.OpID))
		})
	}
}
