package project

import (
	"fmt"
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// randomGantt 在 dayBase 起几十微秒的小范围里按排产安排的形态造一张甘特请求：1～12 条任务，沿一个随机拓扑排列拆成若干线性
// 工艺链（每条任务至多一个直接工艺前驱与一个直接工艺后继）。五分之一的有前驱任务是合并外协组的后道：不占资源，起止与前驱相同。其余任务有 0～3 段资源
// 占用，同一任务的段按先后排、首尾相接或留空档，段上设备与人员各有五分之一不占，不同任务的段在同一资源上照常重叠；
// 有段的任务区间取执行种子的首段起点到末段终点、续作或暂停余量的末段，或末段终点上的零时长余量，没有段的是点事件或
// 正时长外协任务。cyclic 为真时再让两条任务互为前驱（或一条任务以自己为前驱），使前驱关系成环。
func randomGantt(r *splitMix, cyclic bool) wire.ProjectRequest {
	const width = 12
	n := 1 + r.intn(12)
	req := wire.ProjectRequest{
		OutputMask: wire.BitGanttGraph, Mode: wire.ProjectModeGanttCriticalChain,
		MachineCount: uint32(1 + r.intn(3)), OperatorCount: uint32(1 + r.intn(3)),
	}
	req.CalOperators = make([]wire.CalOperatorRow, req.OperatorCount)
	for i := range req.CalOperators {
		switch r.intn(8) {
		case 0:
			req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceMissing, MaxMachines: 0}
		case 1, 2, 3:
			req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: 1}
		case 4, 5:
			req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: 2}
		case 6:
			req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceInactive, MaxMachines: 3}
		default:
			req.CalOperators[i] = wire.CalOperatorRow{State: wire.CalResourceActive, MaxMachines: uint8(4 + r.intn(13))}
		}
	}
	perm, ranks := make([]int, n), make([]int, n)
	for i := range n {
		j := r.intn(i + 1)
		perm[i], perm[j] = perm[j], i
		k := r.intn(i + 1)
		ranks[i], ranks[k] = ranks[k], i
	}
	preds := make([][]uint32, n)
	var tails []int
	for _, task := range perm {
		if len(tails) == 0 || r.intn(3) == 0 {
			tails = append(tails, task)
			continue
		}
		ci := r.intn(len(tails))
		preds[task] = []uint32{uint32(tails[ci])}
		tails[ci] = task
	}
	intervals := make([][2]int64, n)
	segs := make([][]wire.GanttSegmentInputRow, n)
	for _, task := range perm {
		if len(preds[task]) > 0 && r.intn(5) == 0 {
			intervals[task] = intervals[preds[task][0]]
			continue
		}
		cursor := dayBase + int64(r.intn(width))
		for k, count := 0, r.intn(4); k < count; k++ {
			if k > 0 {
				cursor += int64(r.intn(3))
			}
			end := cursor + 1 + int64(r.intn(3))
			s := wire.GanttSegmentInputRow{StartUs: cursor, EndUs: end}
			if r.intn(5) != 0 {
				s.HasMachine, s.MachineIdx = true, uint32(r.intn(int(req.MachineCount)))
			}
			if r.intn(5) != 0 {
				s.HasOperator, s.OperatorIdx = true, uint32(r.intn(int(req.OperatorCount)))
			}
			segs[task] = append(segs[task], s)
			cursor = end
		}
		if len(segs[task]) == 0 {
			intervals[task] = [2]int64{cursor, cursor + int64(r.intn(4))}
			continue
		}
		first, last := segs[task][0], segs[task][len(segs[task])-1]
		switch r.intn(3) {
		case 0:
			intervals[task] = [2]int64{first.StartUs, last.EndUs}
		case 1:
			intervals[task] = [2]int64{last.StartUs, last.EndUs}
		default:
			intervals[task] = [2]int64{last.EndUs, last.EndUs}
		}
	}
	if cyclic { // 拓扑序第 k 个任务与它后面（或它自己）的一个任务互为前驱
		k := r.intn(n)
		later := perm[k+r.intn(n-k)]
		preds[later] = append(preds[later], uint32(perm[k]))
		if later != perm[k] {
			preds[perm[k]] = append(preds[perm[k]], uint32(later))
		}
	}
	for i := range n {
		req.GanttTasks = append(req.GanttTasks, wire.GanttTaskInputRow{
			StartUs: intervals[i][0], EndUs: intervals[i][1], SortRank: uint32(ranks[i]),
			PredOffset: uint32(len(req.GanttPredecessors)), PredCount: uint32(len(preds[i])),
			SegOffset: uint32(len(req.GanttSegments)), SegCount: uint32(len(segs[i])),
		})
		for _, p := range preds[i] {
			req.GanttPredecessors = append(req.GanttPredecessors, wire.GanttPredecessorInputRow{PredTaskIdx: p})
		}
		req.GanttSegments = append(req.GanttSegments, segs[i]...)
	}
	return req
}

// observeGantt 按请求数据与对拍器的计数统计形态，不看被测实现。
func (c *coverage) observeGantt(req wire.ProjectRequest, want wire.ProjectResponse, st ganttStats) {
	kinds := map[wire.GanttEdgeKind]bool{}
	from, to := false, false
	for _, e := range want.GanttCriticalEdges {
		kinds[e.EdgeKind] = true
		from = from || e.HasFromSegment
		to = to || e.HasToSegment
	}
	point, bare, sinkTie := false, false, false
	latest, latestCount := int64(0), 0
	for i, t := range req.GanttTasks {
		point = point || t.StartUs == t.EndUs
		bare = bare || (t.SegCount == 0 && t.StartUs < t.EndUs)
		if i == 0 || t.EndUs > latest {
			latest, latestCount = t.EndUs, 0
		}
		if t.EndUs == latest {
			latestCount++
		}
	}
	sinkTie = latestCount > 1
	c.add("有边的链", len(want.GanttCriticalEdges) > 0)
	c.add("工艺边", kinds[wire.GanttEdgeProcess])
	c.add("设备边", kinds[wire.GanttEdgeMachine])
	c.add("人员边", kinds[wire.GanttEdgeOperator])
	c.add("边带前段段号", from)
	c.add("边带后段段号", to)
	c.add("同一任务经不同段重入", st.rawChain > len(want.GanttCriticalTasks))
	c.add("最晚释放的是自己的前段", st.selfLatestFallback > 0)
	c.add("候选并列靠收集先后", st.tiedCandidates > 0)
	c.add("回溯跳过已访问状态", st.visitedSkips > 0)
	c.add("回溯跳过更晚一段的候选", st.segmentSkips > 0)
	c.add("同起止的工艺前驱", st.sameSpanProcess > 0)
	c.add("点事件任务", point)
	c.add("不占资源的正时长任务", bare)
	c.add("汇点时刻并列", sinkTie)
	c.add("缺失人员跳过", st.missingOperatorSkips > 0)
	c.add("K>1 未饱和跳过", st.underCapSkips > 0)
	c.add("K>1 饱和解除见证", st.multiCapWitness > 0)
	c.add("K>1 排除自身不足饱和", st.selfExcludedDepthSkips > 0)
}

// TestGanttMatchesBruteForce 用固定种子造 2,000 组无环与 400 组成环的随机甘特请求：无环的与暴力对拍器逐表比对并核对
// 结构不变量，成环的核对拒绝码与出错任务下标。
func TestGanttMatchesBruteForce(t *testing.T) {
	r := splitMix{state: 20261213}
	cov := newCoverage("成环拒绝", "自环", "成环拒绝的出错任务不在下标 0", "有边的链", "工艺边", "设备边", "人员边", "边带前段段号",
		"边带后段段号", "同一任务经不同段重入", "最晚释放的是自己的前段", "候选并列靠收集先后", "回溯跳过已访问状态",
		"回溯跳过更晚一段的候选", "同起止的工艺前驱", "点事件任务", "不占资源的正时长任务", "汇点时刻并列",
		"缺失人员跳过", "K>1 未饱和跳过", "K>1 饱和解除见证", "K>1 排除自身不足饱和")
	for i := 0; i < 2400; i++ {
		cyclic := i%6 == 5
		req := randomGantt(&r, cyclic)
		label := fmt.Sprintf("用例 %d", i)
		order, subject, acyclic := bruteOrder(req)
		got, rejection, ok := Run(req)
		selfLoop := false
		for k, task := range req.GanttTasks {
			selfLoop = selfLoop || slices.Contains(req.GanttPredecessors[task.PredOffset:task.PredOffset+task.PredCount], wire.GanttPredecessorInputRow{PredTaskIdx: uint32(k)})
		}
		cov.add("成环拒绝", !acyclic)
		cov.add("自环", selfLoop)
		cov.add("成环拒绝的出错任务不在下标 0", !acyclic && subject > 0)
		if acyclic == cyclic {
			t.Fatalf("%s: 生成器成环=%t，对拍器判定无环=%t", label, cyclic, acyclic)
		}
		if !acyclic {
			if ok || rejection.Code != wire.RejectCyclicGanttDependencies || rejection.SubjectIdx != uint32(subject) {
				t.Fatalf("%s: 成环请求 ok=%t 拒绝码=%d 下标=%d，期望 cyclic_gantt_dependencies 下标=%d", label, ok, rejection.Code, rejection.SubjectIdx, subject)
			}
			continue
		}
		if !ok {
			t.Fatalf("%s: 合法请求被拒绝 %s subject=%d", label, rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		var st ganttStats
		want := expectGantt(req, order, &st)
		if !sameResponse(got, want) {
			names := make([]string, len(req.GanttTasks))
			for k := range names {
				names[k] = fmt.Sprintf("t%d", k)
			}
			t.Fatalf("%s: 与暴力对拍不一致\n得到:\n%s期望:\n%s", label, renderGantt(got, names), renderGantt(want, names))
		}
		checkGanttInvariants(t, label, req, order, got)
		cov.observeGantt(req, want, st)
	}
	cov.requireAll(t)
}
