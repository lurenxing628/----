package eval

import (
	"math/rand/v2"
	"slices"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

const none = -1

// seg 是一段占用：machine/operator 为 none 时不占该类资源；非试调角色的 task 写 0。
func seg(role wire.OccRole, op, task uint32, start, end int64, machine, operator int) wire.EvalOccIntervalRow {
	r := wire.EvalOccIntervalRow{StartUs: start, EndUs: end, OperationIdx: op, Role: role, TaskIdx: task}
	if machine != none {
		r.HasMachine, r.MachineIdx = true, uint32(machine)
	}
	if operator != none {
		r.HasOperator, r.OperatorIdx = true, uint32(operator)
	}
	return r
}

func taskIssue(code wire.ViolationCode, task uint32) wire.EvalOccIssueRow {
	return wire.EvalOccIssueRow{Code: code, HasTask: true, TaskIdx: task}
}

func pairIssue(code wire.ViolationCode, task, related uint32) wire.EvalOccIssueRow {
	return wire.EvalOccIssueRow{Code: code, HasTask: true, TaskIdx: task, HasRelated: true, RelatedTaskIdx: related}
}

func occFrame(machines, operators int, intervals ...wire.EvalOccIntervalRow) wire.EvalRequest {
	req := frame(wire.EvalModeValidateOnly, machines, operators)
	req.OccIntervals = intervals
	return req
}

func requireOcc(t *testing.T, req wire.EvalRequest, want []wire.EvalOccIssueRow) {
	t.Helper()
	resp := run(t, req)
	if resp.OccLimitExceeded {
		t.Fatalf("不应超过上限")
	}
	requireEqual(t, "占用问题", resp.OccIssues, want)
}

const (
	tp = wire.OccRoleTrialPlanned
	ta = wire.OccRoleTrialActual
	op = wire.OccRoleOutsidePlanned
	oa = wire.OccRoleOutsideActual
	ac = wire.OccRoleActual
)

var (
	machineOverlap  = wire.ViolationMachineOverlap
	operatorOverlap = wire.ViolationOperatorOverlap
	execOverlap     = wire.ViolationExecutionResourceOverlap
)

// TestOccupancyOrderSameOperationAndTouchingEdges：输入倒序也按 (开工, 完工) 扫；同工序的实绩段与预约互不配对；首尾相接不算
// 重叠；同一试调行（一条预约与两段实绩）对多段范围外占用只报一次。
func TestOccupancyOrderSameOperationAndTouchingEdges(t *testing.T) {
	h := func(x int64) int64 { return hm(8+x, 0) }
	intervals := []wire.EvalOccIntervalRow{
		seg(op, 10, 0, h(0), h(4), 0, none),
		seg(ta, 1, 7, h(0), h(1), 0, none),
		seg(ta, 1, 7, h(1), h(3), 0, none),
		seg(tp, 1, 7, h(1), h(4), 0, none),
		seg(op, 11, 0, h(2), h(5), 0, none),
		seg(tp, 2, 3, h(4), h(6), 0, none),
	}
	slices.Reverse(intervals)
	requireOcc(t, occFrame(1, 0, intervals...), []wire.EvalOccIssueRow{
		taskIssue(machineOverlap, 7), taskIssue(machineOverlap, 3),
	})
}

// TestOccupancyRoleMatrix：试调段与范围外占用、真实生产按两种到达先后配对的全部角色组合（配对规则的非试调一侧）。
func TestOccupancyRoleMatrix(t *testing.T) {
	cases := []struct {
		name        string
		trial, peer wire.OccRole
		want        []wire.ViolationCode
	}{
		{"试调预约撞范围外预约", tp, op, []wire.ViolationCode{machineOverlap}},
		{"试调预约撞范围外实绩", tp, oa, []wire.ViolationCode{machineOverlap, execOverlap}},
		{"试调预约撞其余真实生产", tp, ac, []wire.ViolationCode{execOverlap}},
		{"试调实绩撞范围外预约", ta, op, []wire.ViolationCode{machineOverlap}},
		{"试调实绩与范围外实绩不配对", ta, oa, nil},
		{"试调实绩与其余真实生产不配对", ta, ac, nil},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			var want []wire.EvalOccIssueRow
			for _, code := range c.want {
				want = append(want, taskIssue(code, 4))
			}
			trialFirst := occFrame(1, 0, seg(c.trial, 1, 4, hm(8, 0), hm(10, 0), 0, none), seg(c.peer, 2, 0, hm(9, 0), hm(11, 0), 0, none))
			requireOcc(t, trialFirst, want)
			peerFirst := occFrame(1, 0, seg(c.peer, 2, 0, hm(8, 0), hm(10, 0), 0, none), seg(c.trial, 1, 4, hm(9, 0), hm(11, 0), 0, none))
			requireOcc(t, peerFirst, want)
		})
	}
}

// TestOccupancyTrialPairs：两条试调行互撞是一对安排重叠，任务是后到的一方；一方是已完工实绩时另记计划那一方与真实生产重叠；
// 两条都是实绩不配对。同码的无序任务对只报首次的先后：试调行 9 先有一段实绩被行 5 的预约撞上，行 9 的预约随后又撞上行 5 的
// 预约，反向的同一对不再报；设备与人员各算一码。
func TestOccupancyTrialPairs(t *testing.T) {
	pairCase := func(first, second wire.OccRole) wire.EvalRequest {
		return occFrame(1, 0, seg(first, 1, 5, hm(8, 0), hm(10, 0), 0, none), seg(second, 2, 9, hm(9, 0), hm(11, 0), 0, none))
	}
	requireOcc(t, pairCase(tp, tp), []wire.EvalOccIssueRow{pairIssue(machineOverlap, 9, 5)})
	requireOcc(t, pairCase(ta, tp), []wire.EvalOccIssueRow{pairIssue(machineOverlap, 9, 5), taskIssue(execOverlap, 9)})
	requireOcc(t, pairCase(tp, ta), []wire.EvalOccIssueRow{pairIssue(machineOverlap, 9, 5), taskIssue(execOverlap, 5)})
	requireOcc(t, pairCase(ta, ta), nil)

	reversed := occFrame(1, 1,
		seg(ta, 2, 9, hm(8, 0), hm(9, 30), 0, 0),
		seg(tp, 1, 5, hm(9, 0), hm(11, 0), 0, 0),
		seg(tp, 2, 9, hm(10, 0), hm(12, 0), 0, 0),
	)
	requireOcc(t, reversed, []wire.EvalOccIssueRow{
		pairIssue(machineOverlap, 5, 9), taskIssue(execOverlap, 5), pairIssue(operatorOverlap, 5, 9),
	})
}

// TestOccupancyPairPagesAcrossBoundary：任务对位图跨页的边界。2049 道试调工序各带自己的任务号 0..2048（密号即任务号），
// 其中 2046 道铺在机台 2 上首尾相接、互不重叠；任务 0、2047、2048 在机台 0 与人员 0 上互撞：(0, 2047) 落在第一页末格，
// (0, 2048) 与 (2047, 2048) 落在下一列的首格；任务 2048 先有一段实绩被任务 0 的预约撞上，它的预约再撞任务 0 时反向的同一对
// 不再报；设备与人员两种码同页独立记。
func TestOccupancyPairPagesAcrossBoundary(t *testing.T) {
	const n = 2049
	intervals := []wire.EvalOccIntervalRow{
		seg(ta, n-1, n-1, hm(7, 0), hm(8, 30), 0, 0),
		seg(tp, 0, 0, hm(8, 0), hm(12, 0), 0, 0),
		seg(tp, n-2, n-2, hm(9, 0), hm(10, 0), 0, 0),
		seg(tp, n-1, n-1, hm(9, 30), hm(11, 0), 0, 0),
	}
	for k := range int64(n - 3) {
		intervals = append(intervals, seg(tp, uint32(k+1), uint32(k+1), hm(8, 0)+k*minuteUs, hm(8, 1)+k*minuteUs, 2, none))
	}
	req := occFrame(3, 1, intervals...)
	requireOcc(t, req, []wire.EvalOccIssueRow{
		pairIssue(machineOverlap, 0, n-1), taskIssue(execOverlap, 0), pairIssue(machineOverlap, n-2, 0),
		pairIssue(machineOverlap, n-1, n-2),
		pairIssue(operatorOverlap, 0, n-1), pairIssue(operatorOverlap, n-2, 0), pairIssue(operatorOverlap, n-1, n-2),
	})
	s := collectSink(t, req)
	if len(s.tasks) != n || s.pageCols != 2 || len(s.pages) != 3 {
		t.Fatalf("任务 %d 个、目录每行 %d 格、页 %d 张，want %d、2、3", len(s.tasks), s.pageCols, len(s.pages), n)
	}
}

// TestOccupancyPairDedupScalesLinearly：审查 A-02 的可达场景——第一条行用设备 0 与人员 1、先结束，长单用设备 1 与人员 1，
// K 条首尾相接的短单同样用设备 1 与人员 1，长单后移覆盖它们，于是人员桶先于设备桶扫描：问题恰是 K 条人员重叠、再 K 条设备
// 重叠，每条都是短单撞长单。两种码共用同一页，去重存储按问题线性增长：长单任务号最大时每条短单各占一页，最小时同一行的
// 短单按每 2048 个较大密号共用一页。
func TestOccupancyPairDedupScalesLinearly(t *testing.T) {
	for _, k := range []int{256, 1024, 4096} {
		for _, longLast := range []bool{true, false} {
			long, short := uint32(k+1), func(i int) uint32 { return uint32(1 + i) }
			if !longLast {
				long, short = 1, func(i int) uint32 { return uint32(2 + i) }
			}
			start := hm(9, 0)
			intervals := []wire.EvalOccIntervalRow{
				seg(tp, 0, 0, hm(8, 0), hm(8, 30), 0, 1),
				seg(tp, 1, long, hm(8, 45), start+int64(k)*minuteUs, 1, 1),
			}
			var want []wire.EvalOccIssueRow
			for i := range k {
				begin := start + int64(i)*minuteUs
				intervals = append(intervals, seg(tp, uint32(2+i), short(i), begin, begin+minuteUs, 1, 1))
				want = append(want, pairIssue(operatorOverlap, short(i), long))
			}
			for i := range k {
				want = append(want, pairIssue(machineOverlap, short(i), long))
			}
			req := occFrame(2, 2, intervals...)
			requireOcc(t, req, want)
			pages := k
			if !longLast {
				pages = (k+1)>>pairPageShift + 1
			}
			if s := collectSink(t, req); len(s.pages) != pages {
				t.Errorf("K=%d 长单在%s：分配 %d 页，want %d", k, map[bool]string{true: "末", false: "首"}[longLast], len(s.pages), pages)
			}
		}
	}
}

// TestOccupancyBucketOrder：桶按占用段行序首次触及的顺序扫，同一段先设备后人员，与资源编号先后无关。
func TestOccupancyBucketOrder(t *testing.T) {
	operatorFirst := occFrame(1, 1,
		seg(op, 20, 0, hm(8, 0), hm(10, 0), none, 0),
		seg(op, 21, 0, hm(8, 0), hm(10, 0), 0, none),
		seg(tp, 1, 6, hm(9, 0), hm(11, 0), 0, 0),
	)
	requireOcc(t, operatorFirst, []wire.EvalOccIssueRow{taskIssue(operatorOverlap, 6), taskIssue(machineOverlap, 6)})

	sameRow := occFrame(1, 1,
		seg(tp, 1, 6, hm(8, 0), hm(10, 0), 0, 0),
		seg(op, 20, 0, hm(9, 0), hm(11, 0), 0, 0),
	)
	requireOcc(t, sameRow, []wire.EvalOccIssueRow{taskIssue(machineOverlap, 6), taskIssue(operatorOverlap, 6)})
}

// TestOccupancyDualResourceOperation：一道自制试调工序的预约同时占机台 0 与人员 0，宿主对它的释放核对也同时核这两样。两个资源桶
// 各自配对：机台上撞范围外预约记设备重叠，人员上撞范围外实绩记人员重叠与真实生产重叠；释放核对先核设备上的释放未知、再核人员上的
// 占用时间不完整。持有者只在核对的资源上。
func TestOccupancyDualResourceOperation(t *testing.T) {
	req := occFrame(1, 1,
		seg(tp, 1, 5, hm(8, 0), hm(10, 0), 0, 0),
		seg(op, 2, 0, hm(9, 0), hm(11, 0), 0, none),
		seg(oa, 3, 0, hm(9, 0), hm(10, 0), none, 0),
	)
	req.OccHolders = []wire.EvalOccHolderRow{
		{Kind: wire.OccHoldRelease, OperationIdx: 20, HasMachine: true},
		{Kind: wire.OccHoldInterval, OperationIdx: 21, HasOperator: true},
	}
	req.OccChecks = []wire.EvalOccCheckRow{{TaskIdx: 5, OperationIdx: 1, HasMachine: true, HasOperator: true}}
	requireOcc(t, req, []wire.EvalOccIssueRow{
		taskIssue(machineOverlap, 5), taskIssue(operatorOverlap, 5), taskIssue(execOverlap, 5),
		taskIssue(wire.ViolationExecutionReleaseUnknown, 5), taskIssue(wire.ViolationExecutionIntervalUnknown, 5),
	})
}

// candidatePairs 按生产扫描的到达逻辑驱动 occPools（intervals 已按 (开工, 完工) 排好、同在一个资源桶），数出每次到达交出的
// 目标池长度之和，即配对循环实际比较的活动段次数。
func candidatePairs(intervals []wire.EvalOccIntervalRow) int {
	var pools occPools
	n := 0
	for k := range intervals {
		n += len(pools.arrive(intervals, k))
	}
	return n
}

// TestOccupancyNeverComparedPairs：历史实占彼此从不相遇——K 条同期真实生产与范围外实绩加 1 条与之重叠的试调预约，无论预约
// 先到还是后到都只比较 K 次，不做 K(K-1)/2 次历史互配；试调实绩只查预约，与历史实占比较 0 次。另有三条不出问题的配对：范围外
// 占用彼此重叠、真实生产在试调开工前已结束、同一道工序的历史实绩段与尾段。
func TestOccupancyNeverComparedPairs(t *testing.T) {
	const k = 80
	history := func(start, end int64) []wire.EvalOccIntervalRow {
		var out []wire.EvalOccIntervalRow
		for i := range k {
			role := ac
			if i%2 == 1 {
				role = oa
			}
			out = append(out, seg(role, uint32(100+i), 0, start, end, 0, none))
		}
		return out
	}
	trialLast := append(history(hm(8, 0), hm(12, 0)), seg(tp, 1, 4, hm(9, 0), hm(10, 0), 0, none))
	trialFirst := append([]wire.EvalOccIntervalRow{seg(tp, 1, 4, hm(8, 0), hm(12, 0), 0, none)}, history(hm(9, 0), hm(11, 0))...)
	actualTrial := append(history(hm(8, 0), hm(12, 0)), seg(ta, 1, 4, hm(9, 0), hm(10, 0), 0, none))
	for _, c := range []struct {
		name      string
		intervals []wire.EvalOccIntervalRow
		compared  int
		want      []wire.EvalOccIssueRow
	}{
		{"试调预约后到", trialLast, k, []wire.EvalOccIssueRow{taskIssue(execOverlap, 4), taskIssue(machineOverlap, 4)}},
		{"试调预约先到", trialFirst, k, []wire.EvalOccIssueRow{taskIssue(execOverlap, 4), taskIssue(machineOverlap, 4)}},
		{"试调实绩", actualTrial, 0, nil},
	} {
		if got := candidatePairs(c.intervals); got != c.compared {
			t.Errorf("%s：比较 %d 次，want %d", c.name, got, c.compared)
		}
		requireOcc(t, occFrame(1, 0, c.intervals...), c.want)
	}

	var outside []wire.EvalOccIntervalRow
	for i := range 20 {
		outside = append(outside, seg(op, uint32(100+i), 0, hm(8, 0), hm(12, 0), 0, none))
	}
	requireOcc(t, occFrame(1, 0, append(outside, seg(tp, 1, 0, hm(12, 0), hm(13, 0), 0, none))...), nil)

	var actual []wire.EvalOccIntervalRow
	for i := range 20 {
		actual = append(actual, seg(ac, uint32(100+i), 0, hm(8, 0), hm(9, 0), 0, none))
	}
	for i := range 20 {
		actual = append(actual, seg(tp, uint32(i), uint32(i), hm(9, int64(i)), hm(9, int64(i+1)), 0, none))
	}
	requireOcc(t, occFrame(1, 0, actual...), nil)

	requireOcc(t, occFrame(1, 0,
		seg(ta, 1, 2, hm(8, 0), hm(10, 0), 0, none),
		seg(tp, 1, 2, hm(9, 0), hm(11, 0), 0, none),
	), nil)
}

// TestOccupancyResourceUnknownFirstAndUnprovenLast：资源未知排最前，扫描结果居中，释放核对排最后；释放核对逐行先设备后人员、
// 每种资源先释放未知后占用时间不完整；唯一持有者是本工序自己不算，本工序只是多名持有者之一时照样算。
// 帧里只有持有者与核对行、没有占用段时照常核对；只有持有者没有核对行时报不出问题。
func TestOccupancyResourceUnknownFirstAndUnprovenLast(t *testing.T) {
	req := occFrame(3, 4,
		seg(tp, 1, 5, hm(8, 0), hm(10, 0), 0, none),
		seg(op, 2, 0, hm(9, 0), hm(11, 0), 0, none),
	)
	req.OccResourceUnknown = true
	release, interval := wire.OccHoldRelease, wire.OccHoldInterval
	onMachine := func(kind wire.OccHold, operation uint32, m uint32) wire.EvalOccHolderRow {
		return wire.EvalOccHolderRow{Kind: kind, OperationIdx: operation, HasMachine: true, MachineIdx: m}
	}
	onOperator := func(kind wire.OccHold, operation uint32, o uint32) wire.EvalOccHolderRow {
		return wire.EvalOccHolderRow{Kind: kind, OperationIdx: operation, HasOperator: true, OperatorIdx: o}
	}
	req.OccHolders = []wire.EvalOccHolderRow{
		onMachine(release, 20, 0),
		onOperator(interval, 21, 0), onOperator(interval, 22, 0),
		onOperator(release, 30, 1),
		onOperator(release, 40, 2), onOperator(release, 41, 2),
		onMachine(interval, 61, 2), onOperator(release, 62, 3),
	}
	check := func(task, operation uint32, m, o int) wire.EvalOccCheckRow {
		c := wire.EvalOccCheckRow{TaskIdx: task, OperationIdx: operation}
		if m != none {
			c.HasMachine, c.MachineIdx = true, uint32(m)
		}
		if o != none {
			c.HasOperator, c.OperatorIdx = true, uint32(o)
		}
		return c
	}
	req.OccChecks = []wire.EvalOccCheckRow{
		check(5, 1, 0, 0),
		check(6, 30, 1, 1),
		check(7, 40, 1, 2),
		check(8, 50, none, 0),
		check(9, 60, 2, 3),
	}
	ru, iu := wire.ViolationExecutionReleaseUnknown, wire.ViolationExecutionIntervalUnknown
	requireOcc(t, req, []wire.EvalOccIssueRow{
		{Code: wire.ViolationExecutionResourceUnknown},
		taskIssue(machineOverlap, 5),
		taskIssue(ru, 5), taskIssue(iu, 5),
		taskIssue(ru, 7),
		taskIssue(iu, 8),
		taskIssue(iu, 9), taskIssue(ru, 9),
	})

	checksOnly := occFrame(3, 4)
	checksOnly.OccHolders, checksOnly.OccChecks = req.OccHolders, req.OccChecks
	requireOcc(t, checksOnly, []wire.EvalOccIssueRow{
		taskIssue(ru, 5), taskIssue(iu, 5), taskIssue(ru, 7), taskIssue(iu, 8), taskIssue(iu, 9), taskIssue(ru, 9),
	})
	holdersOnly := occFrame(3, 4)
	holdersOnly.OccHolders = req.OccHolders
	requireOcc(t, holdersOnly, nil)
}

// runSink 准入后跑一遍占用收集，交出收集器与是否跑完全程。
func runSink(t *testing.T, req wire.EvalRequest) (*occSink, bool) {
	t.Helper()
	env, rejection, ok := model.AdmitEval(req)
	if !ok {
		t.Fatalf("合法请求被拒绝: code=%d subject=%d", rejection.Code, rejection.SubjectIdx)
	}
	s := newOccSink(&req)
	return s, s.collect(&env, &req)
}

// collectSink 是跑完全程的收集器。
func collectSink(t *testing.T, req wire.EvalRequest) *occSink {
	t.Helper()
	s, done := runSink(t, req)
	if !done {
		t.Fatalf("不应超过上限")
	}
	return s
}

// collectWithLimit 以上限 limit 跑一遍占用收集，交出停下时已产生的问题与是否跑完全程。
func collectWithLimit(t *testing.T, req wire.EvalRequest, limit uint32) ([]wire.EvalOccIssueRow, bool) {
	t.Helper()
	req.MaxOccupancyIssues = limit
	s, done := runSink(t, req)
	return s.issues, done
}

// TestOccupancyLimit：去重后的条数恰好等于上限时照常交出，超过上限即停并清空问题表；资源未知也计入条数。
// 上限为 L 时第 L+1 条问题一产生就停：已产生的恰是完整问题表的前 L+1 条，不产生第 L+2 条。逐个 L 覆盖了同一配对的两条
// 问题（安排重叠后的真实生产重叠，试调段与范围外实绩的两条）、同一到达段与多个活动段的配对、跨到下一个资源桶、
// 释放核对同一行的两种持有者与跨行。
func TestOccupancyLimit(t *testing.T) {
	req := occFrame(1, 1,
		seg(tp, 1, 5, hm(8, 0), hm(10, 0), 0, 0),
		seg(tp, 2, 6, hm(9, 0), hm(11, 0), 0, 0),
		seg(op, 3, 0, hm(9, 0), hm(11, 0), 0, none),
	)
	want := []wire.EvalOccIssueRow{
		pairIssue(machineOverlap, 6, 5), taskIssue(machineOverlap, 5), taskIssue(machineOverlap, 6), pairIssue(operatorOverlap, 6, 5),
	}
	req.MaxOccupancyIssues = 4
	requireOcc(t, req, want)
	req.MaxOccupancyIssues = 3
	if resp := run(t, req); !resp.OccLimitExceeded || resp.OccIssues != nil {
		t.Fatalf("超过上限: exceeded=%t issues=%v，期望超限且问题表为空", resp.OccLimitExceeded, resp.OccIssues)
	}
	unknown := occFrame(1, 1)
	unknown.OccResourceUnknown, unknown.MaxOccupancyIssues = true, 0
	if resp := run(t, unknown); !resp.OccLimitExceeded || resp.OccIssues != nil {
		t.Fatalf("资源未知超过上限 0: exceeded=%t issues=%v", resp.OccLimitExceeded, resp.OccIssues)
	}

	chain := occFrame(2, 1,
		seg(ta, 1, 1, hm(8, 0), hm(10, 0), 0, none),
		seg(tp, 2, 2, hm(9, 0), hm(11, 0), 0, 0),
		seg(tp, 3, 3, hm(9, 0), hm(11, 0), 0, none),
		seg(tp, 4, 4, hm(10, 0), hm(12, 0), 0, none),
		seg(op, 5, 0, hm(9, 0), hm(10, 0), none, 0),
		seg(tp, 8, 8, hm(13, 0), hm(15, 0), none, 0),
		seg(oa, 9, 0, hm(14, 0), hm(16, 0), none, 0),
	)
	chain.OccResourceUnknown = true
	chain.OccHolders = []wire.EvalOccHolderRow{
		{Kind: wire.OccHoldRelease, OperationIdx: 20, HasMachine: true, MachineIdx: 1},
		{Kind: wire.OccHoldInterval, OperationIdx: 21, HasMachine: true, MachineIdx: 1},
	}
	chain.OccChecks = []wire.EvalOccCheckRow{
		{TaskIdx: 10, OperationIdx: 30, HasMachine: true, MachineIdx: 1},
		{TaskIdx: 11, OperationIdx: 31, HasMachine: true, MachineIdx: 1},
	}
	ru, iu := wire.ViolationExecutionReleaseUnknown, wire.ViolationExecutionIntervalUnknown
	full := []wire.EvalOccIssueRow{
		{Code: wire.ViolationExecutionResourceUnknown},
		pairIssue(machineOverlap, 2, 1), taskIssue(execOverlap, 2),
		pairIssue(machineOverlap, 3, 1), taskIssue(execOverlap, 3), pairIssue(machineOverlap, 3, 2),
		pairIssue(machineOverlap, 4, 2), pairIssue(machineOverlap, 4, 3),
		taskIssue(operatorOverlap, 2), taskIssue(operatorOverlap, 8), taskIssue(execOverlap, 8),
		taskIssue(ru, 10), taskIssue(iu, 10), taskIssue(ru, 11), taskIssue(iu, 11),
	}
	chain.MaxOccupancyIssues = uint32(len(full))
	requireOcc(t, chain, full)
	for limit := range uint32(len(full)) {
		issues, done := collectWithLimit(t, chain, limit)
		if done || !slices.Equal(issues, full[:limit+1]) {
			t.Fatalf("上限 %d：跑完=%t，已产生 %+v\n期望停在前 %d 条 %+v", limit, done, issues, limit+1, full[:limit+1])
		}
	}
}

type oracleOccEntry struct {
	start, end int64
	op         uint32
	task       int64
	role       wire.OccRole
}

func isOracleActual(r wire.OccRole) bool {
	return r == ta || r == oa || r == ac
}

func isOracleTrial(r wire.OccRole) bool {
	return r == tp || r == ta
}

// oracleMultiCapBucket 是 K > 1 人员桶的独立网格参照：沿全部去重端点切成基本时间片，逐片按工序身份去重计算 P/H/R，
// 再按桶内原始行序对命中的试调段发单端人员重叠与执行资源重叠问题。
func oracleMultiCapBucket(raw []oracleOccEntry, cap int, add func(wire.ViolationCode, int64, int64)) {
	coords := make([]int64, 0, 2*len(raw))
	for _, e := range raw {
		coords = append(coords, e.start, e.end)
	}
	slices.Sort(coords)
	coords = slices.Compact(coords)
	overlapHit := make([]bool, len(coords)-1)
	execHit := make([]bool, len(coords)-1)
	for i := range len(coords) - 1 {
		tUs := coords[i]
		hasP := map[uint32]bool{}
		hasA := map[uint32]bool{}
		hasR := map[uint32]bool{}
		for _, e := range raw {
			if e.start <= tUs && tUs < e.end {
				if isOracleActual(e.role) {
					hasA[e.op] = true
				} else {
					hasP[e.op] = true
				}
				if e.role != ac {
					hasR[e.op] = true
				}
			}
		}
		pCnt := len(hasP)
		hCnt := 0
		for opID := range hasA {
			if !hasP[opID] {
				hCnt++
			}
		}
		if pCnt > 0 && pCnt+hCnt > cap {
			if len(hasR) >= 2 {
				overlapHit[i] = true
			}
			if hCnt > 0 {
				execHit[i] = true
			}
		}
	}
	for _, e := range raw {
		if e.task < 0 {
			continue
		}
		ov, ex := false, false
		for i := range len(coords) - 1 {
			if coords[i] >= e.start && coords[i+1] <= e.end {
				ov = ov || overlapHit[i]
				ex = ex || execHit[i]
			}
		}
		if ov {
			add(operatorOverlap, e.task, -1)
		}
		if e.role == tp && ex {
			add(execOverlap, e.task, -1)
		}
	}
}

// oracleOccupancy 是按占用核对规则逐条直写的参照实现：资源桶按首次触及的先后排、cap == 1 用角色池逐对比较、
// cap > 1 交由独立多机网格桶参照 oracleMultiCapBucket 判定、去重用 map。
func oracleOccupancy(req wire.EvalRequest) ([]wire.EvalOccIssueRow, bool) {
	type key struct {
		machine bool
		idx     uint32
	}
	var keys []key
	occupied := map[key][]oracleOccEntry{}
	put := func(k key, e oracleOccEntry) {
		if _, ok := occupied[k]; !ok {
			keys = append(keys, k)
		}
		occupied[k] = append(occupied[k], e)
	}
	for _, iv := range req.OccIntervals {
		e := oracleOccEntry{iv.StartUs, iv.EndUs, iv.OperationIdx, -1, iv.Role}
		if iv.Role == tp || iv.Role == ta {
			e.task = int64(iv.TaskIdx)
		}
		if iv.HasMachine {
			put(key{true, iv.MachineIdx}, e)
		}
		if iv.HasOperator {
			put(key{false, iv.OperatorIdx}, e)
		}
	}
	type dedupe struct {
		code      wire.ViolationCode
		lo, hi    int64
		unordered bool
	}
	found := map[dedupe]bool{}
	var out []wire.EvalOccIssueRow
	exceeded := false
	add := func(code wire.ViolationCode, task, related int64) {
		k := dedupe{code, task, related, task >= 0 && related >= 0}
		if k.unordered && k.lo > k.hi {
			k.lo, k.hi = k.hi, k.lo
		}
		if exceeded || found[k] {
			return
		}
		found[k] = true
		row := wire.EvalOccIssueRow{Code: code, HasTask: task >= 0, HasRelated: related >= 0}
		if task >= 0 {
			row.TaskIdx = uint32(task)
		}
		if related >= 0 {
			row.RelatedTaskIdx = uint32(related)
		}
		out = append(out, row)
		exceeded = len(out) > int(req.MaxOccupancyIssues)
	}
	if req.OccResourceUnknown {
		add(wire.ViolationExecutionResourceUnknown, -1, -1)
	}
	pairIssues := func(machine bool, task int64, role wire.OccRole, otherTask int64, otherRole wire.OccRole) {
		kind := operatorOverlap
		if machine {
			kind = machineOverlap
		}
		if otherTask < 0 {
			if otherRole != ac {
				add(kind, task, -1)
			}
			if otherRole == oa || otherRole == ac {
				add(execOverlap, task, -1)
			}
			return
		}
		add(kind, task, otherTask)
		if role == ta || otherRole == ta {
			if role == tp {
				add(execOverlap, task, -1)
			} else {
				add(execOverlap, otherTask, -1)
			}
		}
	}
	for _, k := range keys {
		cap := 1
		if !k.machine {
			cap = int(req.CalOperators[k.idx].MaxMachines)
		}
		raw := occupied[k]
		hasTrial, hasPlanned := false, false
		for _, e := range raw {
			hasTrial = hasTrial || e.task >= 0
			hasPlanned = hasPlanned || !isOracleActual(e.role)
		}
		if len(raw) <= 1 || !hasTrial || !hasPlanned {
			continue
		}
		if cap > 1 {
			oracleMultiCapBucket(raw, cap, add)
			continue
		}
		intervals := slices.Clone(raw)
		slices.SortStableFunc(intervals, func(a, b oracleOccEntry) int {
			if a.start != b.start {
				return compareInt(a.start, b.start)
			}
			return compareInt(a.end, b.end)
		})
		var active, planned, trial, trialPlanned []int
		drop := func(list []int, start int64) []int {
			var kept []int
			for _, j := range list {
				if intervals[j].end > start {
					kept = append(kept, j)
				}
			}
			return kept
		}
		for idx, e := range intervals {
			active, planned = drop(active, e.start), drop(planned, e.start)
			trial, trialPlanned = drop(trial, e.start), drop(trialPlanned, e.start)
			actual := isOracleActual(e.role)
			if e.task >= 0 {
				pool := active
				if actual {
					pool = planned
				}
				for _, j := range pool {
					if o := intervals[j]; o.op != e.op {
						pairIssues(k.machine, e.task, e.role, o.task, o.role)
					}
				}
				active, trial = append(active, idx), append(trial, idx)
				if !actual {
					planned, trialPlanned = append(planned, idx), append(trialPlanned, idx)
				}
			} else {
				pool := trial
				if actual {
					pool = trialPlanned
				}
				for _, j := range pool {
					if o := intervals[j]; o.op != e.op {
						pairIssues(k.machine, o.task, o.role, -1, e.role)
					}
				}
				active = append(active, idx)
				if !actual {
					planned = append(planned, idx)
				}
			}
		}
	}
	type holderKey struct {
		kind    wire.OccHold
		machine bool
		idx     uint32
	}
	holders := map[holderKey]map[uint32]bool{}
	for _, h := range req.OccHolders {
		k := holderKey{h.Kind, h.HasMachine, h.MachineIdx}
		if !h.HasMachine {
			k.idx = h.OperatorIdx
		}
		if holders[k] == nil {
			holders[k] = map[uint32]bool{}
		}
		holders[k][h.OperationIdx] = true
	}
	for _, c := range req.OccChecks {
		for _, side := range []struct {
			has     bool
			machine bool
			idx     uint32
		}{{c.HasMachine, true, c.MachineIdx}, {c.HasOperator, false, c.OperatorIdx}} {
			if !side.has {
				continue
			}
			for _, kc := range []struct {
				kind wire.OccHold
				code wire.ViolationCode
			}{{wire.OccHoldRelease, wire.ViolationExecutionReleaseUnknown}, {wire.OccHoldInterval, wire.ViolationExecutionIntervalUnknown}} {
				set := holders[holderKey{kc.kind, side.machine, side.idx}]
				if len(set) > 0 && (len(set) > 1 || !set[c.OperationIdx]) {
					add(kc.code, int64(c.TaskIdx), -1)
				}
			}
		}
	}
	if exceeded {
		return nil, true
	}
	return out, false
}

func compareInt(a, b int64) int {
	switch {
	case a < b:
		return -1
	case a > b:
		return 1
	}
	return 0
}

// randomOccFrame 在 2 台机、2 个人、小整数小时网格上随机铺占用段、持有者与释放核对，时刻多有相等以命中端点与稳定排序。
// 占用按宿主的工序身份生成：每道工序只有一种来源——试调行（带它自己独有的任务号，至多一条预约与若干段实绩）、范围外工序
// （至多一条预约与若干段实绩）或其余真实生产（若干段实绩）；持有者是任一道工序，同一资源上的同种持有者每道工序只有一行；
// 释放核对至多每条试调行一条、带该行的任务与工序，至少核一侧资源，且与宿主一样只留至少一侧资源上有持有者的行。
// 占用段与生产一致：正时长、至少占一侧资源。
func randomOccFrame(rng *rand.Rand) wire.EvalRequest {
	req := occFrame(2, 2)
	for o := range req.CalOperators {
		req.CalOperators[o].MaxMachines = []uint8{1, 1, 2, 3}[rng.IntN(4)]
	}
	sides := func() (machine, operator int) {
		machine, operator = rng.IntN(2), rng.IntN(2)
		switch rng.IntN(4) {
		case 0:
			machine = none
		case 1:
			operator = none
		}
		return machine, operator
	}
	occupy := func(role wire.OccRole, operation, task uint32) {
		start := hm(8+int64(rng.IntN(5)), 0)
		machine, operator := sides()
		req.OccIntervals = append(req.OccIntervals, seg(role, operation, task, start, start+int64(1+rng.IntN(3))*hourUs, machine, operator))
	}
	operations := rng.IntN(7)
	tasks := rng.Perm(8)
	for i := range operations {
		operation := uint32(i)
		switch rng.IntN(3) {
		case 0:
			task := uint32(tasks[i]) * 3
			for range rng.IntN(3) {
				occupy(ta, operation, task)
			}
			if rng.IntN(3) != 0 {
				occupy(tp, operation, task)
			}
			if rng.IntN(2) == 0 {
				machine, operator := sides()
				c := wire.EvalOccCheckRow{TaskIdx: task, OperationIdx: operation}
				if machine != none {
					c.HasMachine, c.MachineIdx = true, uint32(machine)
				}
				if operator != none {
					c.HasOperator, c.OperatorIdx = true, uint32(operator)
				}
				req.OccChecks = append(req.OccChecks, c)
			}
		case 1:
			for range rng.IntN(3) {
				occupy(oa, operation, 0)
			}
			if rng.IntN(2) == 0 {
				occupy(op, operation, 0)
			}
		case 2:
			for range 1 + rng.IntN(2) {
				occupy(ac, operation, 0)
			}
		}
	}
	for range rng.IntN(5) {
		h := wire.EvalOccHolderRow{Kind: wire.OccHold(rng.IntN(2)), OperationIdx: uint32(rng.IntN(operations + 1))}
		if rng.IntN(2) == 0 {
			h.HasMachine, h.MachineIdx = true, uint32(rng.IntN(2))
		} else {
			h.HasOperator, h.OperatorIdx = true, uint32(rng.IntN(2))
		}
		if !slices.Contains(req.OccHolders, h) {
			req.OccHolders = append(req.OccHolders, h)
		}
	}
	req.OccChecks = slices.DeleteFunc(req.OccChecks, func(c wire.EvalOccCheckRow) bool {
		return !slices.ContainsFunc(req.OccHolders, func(h wire.EvalOccHolderRow) bool {
			return h.HasMachine && c.HasMachine && h.MachineIdx == c.MachineIdx ||
				h.HasOperator && c.HasOperator && h.OperatorIdx == c.OperatorIdx
		})
	})
	req.OccResourceUnknown = rng.IntN(3) == 0
	req.MaxOccupancyIssues = uint32(rng.IntN(8))
	return req
}

// TestOccupancyMatchesOracle：随机帧上与参照实现逐条一致；先证明样本里既有出问题的帧、也有超限的帧。
func TestOccupancyMatchesOracle(t *testing.T) {
	rng := rand.New(rand.NewPCG(5, 1))
	withIssues, overLimit := 0, 0
	for i := range 4000 {
		req := randomOccFrame(rng)
		want, wantOver := oracleOccupancy(req)
		resp := run(t, req)
		if resp.OccLimitExceeded != wantOver || !slices.Equal(resp.OccIssues, want) {
			t.Fatalf("样本 %d 与参照不一致\n请求 %+v\n得到 over=%t %+v\n期望 over=%t %+v",
				i, req, resp.OccLimitExceeded, resp.OccIssues, wantOver, want)
		}
		if len(want) > 1 {
			withIssues++
		}
		if wantOver {
			overLimit++
		}
	}
	if withIssues < 200 || overLimit < 200 {
		t.Fatalf("样本覆盖不足: 多条问题 %d 帧，超限 %d 帧", withIssues, overLimit)
	}
}

// TestOccupancyMultiCapSingleEndedAndOracle：验证 K > 1 人员桶上的三类超容区间判定、单端输出（HasTask=true, HasRelated=false）、
// 纯历史豁免、同工序多段归并、上限熔断，以及与逐点离散网格 Oracle 在 K ∈ [2..4] 上的随机差分一致。
func TestOccupancyMultiCapSingleEndedAndOracle(t *testing.T) {
	opFrame := func(cap uint8, ivs ...wire.EvalOccIntervalRow) wire.EvalRequest {
		req := occFrame(0, 1, ivs...)
		req.CalOperators[0].MaxMachines = cap
		return req
	}
	// 1. 2 条 TrialPlanned 在 K=2 下合法无冲突。
	requireOcc(t, opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(tp, 2, 20, hm(9, 0), hm(11, 0), none, 0),
	), nil)
	// 2. 3 条 TrialPlanned 在 K=2 下全部命中单端 ViolationOperatorOverlap（HasRelated=false）。
	requireOcc(t, opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(tp, 2, 20, hm(8, 30), hm(10, 30), none, 0),
		seg(tp, 3, 30, hm(9, 0), hm(10, 0), none, 0),
	), []wire.EvalOccIssueRow{
		taskIssue(operatorOverlap, 10),
		taskIssue(operatorOverlap, 20),
		taskIssue(operatorOverlap, 30),
	})
	// 3. 1 TrialPlanned + 2 OccRoleActual（R=1 < 2，H=2 > 0）：仅报 ViolationExecutionResourceOverlap，不报 ViolationOperatorOverlap。
	requireOcc(t, opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(ac, 2, 0, hm(8, 0), hm(10, 0), none, 0),
		seg(ac, 3, 0, hm(8, 0), hm(10, 0), none, 0),
	), []wire.EvalOccIssueRow{
		taskIssue(execOverlap, 10),
	})
	// 4. 1 TrialPlanned + 1 OutsideActual + 1 OccRoleActual（R=2, H=2）：同时报 ViolationOperatorOverlap 与 ViolationExecutionResourceOverlap。
	requireOcc(t, opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(oa, 2, 0, hm(8, 0), hm(10, 0), none, 0),
		seg(ac, 3, 0, hm(8, 0), hm(10, 0), none, 0),
	), []wire.EvalOccIssueRow{
		taskIssue(operatorOverlap, 10),
		taskIssue(execOverlap, 10),
	})
	// 5. 1 TrialActual + 2 OutsidePlanned（R=3, H=1）：TrialActual 仅报 ViolationOperatorOverlap，不报 ViolationExecutionResourceOverlap。
	requireOcc(t, opFrame(2,
		seg(ta, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(op, 2, 0, hm(8, 0), hm(10, 0), none, 0),
		seg(op, 3, 0, hm(8, 0), hm(10, 0), none, 0),
	), []wire.EvalOccIssueRow{
		taskIssue(operatorOverlap, 10),
	})
	// 6. 3 条纯历史实占（P=0）：豁免无冲突。
	requireOcc(t, opFrame(2,
		seg(ta, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(oa, 2, 0, hm(8, 0), hm(10, 0), none, 0),
		seg(ac, 3, 0, hm(8, 0), hm(10, 0), none, 0),
	), nil)
	// 7. 同工序多段（含计划与历史重叠）按工序归并只计 1，且存在计划按计划计（不自造 H）：与另一工序合计 P=2 <= K=2 无冲突。
	requireOcc(t, opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(ta, 1, 10, hm(8, 30), hm(9, 30), none, 0),
		seg(tp, 2, 20, hm(8, 0), hm(10, 0), none, 0),
	), nil)
	// 8. 超上限立即熔断。
	limited := opFrame(2,
		seg(tp, 1, 10, hm(8, 0), hm(10, 0), none, 0),
		seg(tp, 2, 20, hm(8, 0), hm(10, 0), none, 0),
		seg(tp, 3, 30, hm(8, 0), hm(10, 0), none, 0),
	)
	limited.MaxOccupancyIssues = 2
	if resp := run(t, limited); !resp.OccLimitExceeded || len(resp.OccIssues) != 0 {
		t.Fatalf("超上限应熔断：over=%v issues=%+v", resp.OccLimitExceeded, resp.OccIssues)
	}

	// 9. 随机差分：在离散时间格上用朴素按点计数 Oracle 对账 K ∈ [2..4]；每道工序预先定死试调或非试调归属（对齐生产 active_refs 前置条件）。
	rng := rand.New(rand.NewPCG(91, 97))
	trialRoles := []wire.OccRole{tp, ta}
	otherRoles := []wire.OccRole{op, oa, ac}
	const horizon = 10
	nonEmpty := 0
	for i := range 1000 {
		cap := uint8(2 + rng.IntN(3))
		nSegs := 4 + rng.IntN(10)
		var isTrial [6]bool
		for o := range isTrial {
			isTrial[o] = rng.IntN(2) == 0
		}
		ivs := make([]wire.EvalOccIntervalRow, 0, nSegs)
		for range nSegs {
			opID := uint32(rng.IntN(len(isTrial)))
			var role wire.OccRole
			taskID := uint32(0)
			if isTrial[opID] {
				role = trialRoles[rng.IntN(len(trialRoles))]
				taskID = opID
			} else {
				role = otherRoles[rng.IntN(len(otherRoles))]
			}
			s := rng.IntN(horizon - 1)
			e := s + 1 + rng.IntN(min(6, horizon-s))
			ivs = append(ivs, seg(role, opID, taskID, hm(8, int64(s)), hm(8, int64(e)), none, 0))
		}
		req := opFrame(cap, ivs...)
		resp := run(t, req)
		raw := make([]oracleOccEntry, len(ivs))
		for j, iv := range ivs {
			task := int64(-1)
			if isOracleTrial(iv.Role) {
				task = int64(iv.TaskIdx)
			}
			raw[j] = oracleOccEntry{start: iv.StartUs, end: iv.EndUs, op: iv.OperationIdx, task: task, role: iv.Role}
		}
		var want []wire.EvalOccIssueRow
		seen := map[[2]uint32]bool{}
		oracleMultiCapBucket(raw, int(cap), func(code wire.ViolationCode, task, _ int64) {
			key := [2]uint32{uint32(code), uint32(task)}
			if !seen[key] {
				seen[key] = true
				want = append(want, taskIssue(code, uint32(task)))
			}
		})
		if resp.OccLimitExceeded || !slices.Equal(resp.OccIssues, want) {
			t.Fatalf("样本 %d (K=%d) 与网格 Oracle 不符：\n得到 %+v\n期望 %+v", i, cap, resp.OccIssues, want)
		}
		if len(want) > 0 {
			nonEmpty++
		}
	}
	if nonEmpty < 200 {
		t.Fatalf("K>1 随机差分有效命中不足：%d", nonEmpty)
	}
}

func TestMergeAndSubtractSpans(t *testing.T) {
	merged := mergeSpans([]calendar.Span{{StartUs: 20, EndUs: 30}, {StartUs: 10, EndUs: 20}, {StartUs: 40, EndUs: 50}})
	wantMerged := []calendar.Span{{StartUs: 10, EndUs: 30}, {StartUs: 40, EndUs: 50}}
	if !slices.Equal(merged, wantMerged) {
		t.Fatalf("mergeSpans 相接段应合并：got=%+v want=%+v", merged, wantMerged)
	}
	sub := subtractSpans(
		[]calendar.Span{{StartUs: 10, EndUs: 20}, {StartUs: 30, EndUs: 40}},
		[]calendar.Span{{StartUs: 10, EndUs: 14}, {StartUs: 16, EndUs: 20}, {StartUs: 32, EndUs: 35}},
	)
	wantSub := []calendar.Span{{StartUs: 14, EndUs: 16}, {StartUs: 30, EndUs: 32}, {StartUs: 35, EndUs: 40}}
	if !slices.Equal(sub, wantSub) {
		t.Fatalf("subtractSpans 差集不符：got=%+v want=%+v", sub, wantSub)
	}
}
