package project

import (
	"fmt"
	"math"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// splitMix 是 SplitMix64 确定性伪随机数：固定种子在任何平台上产生同一串数。
type splitMix struct{ state uint64 }

func (r *splitMix) next() uint64 {
	r.state += 0x9e3779b97f4a7c15
	z := r.state
	z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9
	z = (z ^ (z >> 27)) * 0x94d049bb133111eb
	return z ^ (z >> 31)
}

func (r *splitMix) intn(n int) int { return int(r.next() % uint64(n)) }

// scenario 是一组机台、停机、任务与统计窗口；模式 0 只取其中与窗口严格相交的停机和有机台的正时长任务。
type scenario struct {
	machines uint32
	dts      []wire.DowntimeInputRow
	tasks    []wire.TaskInputRow
	ws, we   int64
}

// unfilteredSummary 是带上全部停机的模式 0 请求，里面若有与窗口不相交的停机，准入应拒绝。
func (sc scenario) unfilteredSummary() wire.ProjectRequest {
	var tasks []wire.TaskInputRow
	for _, t := range sc.tasks {
		if t.HasMachine && t.StartUs < t.EndUs {
			tasks = append(tasks, t)
		}
	}
	return summaryRequest(sc.machines, sc.ws, sc.we, sc.dts, tasks)
}

func (sc scenario) summary() wire.ProjectRequest {
	req := sc.unfilteredSummary()
	req.Downtimes = nil
	for _, d := range sc.dts {
		if d.EndUs > sc.ws && d.StartUs < sc.we {
			req.Downtimes = append(req.Downtimes, d)
		}
	}
	return req
}

func (sc scenario) scan(details bool, limit uint32) wire.ProjectRequest {
	return scanRequest(sc.machines, details, limit, sc.dts, sc.tasks)
}

// randomScenario 在 dayBase 起 24µs 的小范围里造停机与任务，端点一半概率吸附到已有端点 ±1µs，
// 并按比例造首尾相接、嵌套、全包络停机，以及点事件与无机台任务。RowID 打乱，与起点次序无关。
func randomScenario(r *splitMix) scenario {
	const width = 24
	sc := scenario{machines: uint32(1 + r.intn(3))}
	var endpoints []int64
	pick := func() int64 {
		if len(endpoints) > 0 && r.intn(2) == 0 {
			return endpoints[r.intn(len(endpoints))] + int64(r.intn(3)) - 1
		}
		return dayBase + int64(r.intn(width+4)) - 2
	}
	n := r.intn(9)
	ids := make([]int64, n)
	for i := range ids {
		j := r.intn(i + 1)
		ids[i], ids[j] = ids[j], int64(100+i)
	}
	for i := 0; i < n; i++ {
		m := uint32(r.intn(int(sc.machines)))
		var s, e int64
		switch kind := r.intn(6); {
		case kind == 0 && i > 0: // 接在已有停机后面，首尾相接
			p := sc.dts[r.intn(i)]
			m, s = p.MachineIdx, p.EndUs
			e = s + 1 + int64(r.intn(4))
		case kind == 1 && i > 0: // 嵌在已有停机里面
			p := sc.dts[r.intn(i)]
			m, s = p.MachineIdx, p.StartUs+int64(r.intn(int(p.EndUs-p.StartUs)))
			e = s + 1 + int64(r.intn(int(p.EndUs-s)))
		case kind == 2: // 全包络长停机
			s, e = dayBase+int64(r.intn(3))-1, dayBase+width-int64(r.intn(3))
		default:
			s = pick()
			e = s + 1 + int64(r.intn(7))
		}
		sc.dts = append(sc.dts, downtime(m, s, e, ids[i]))
		endpoints = append(endpoints, s, e)
	}
	for j, nt := 0, r.intn(9); j < nt; j++ {
		s, e := pick(), pick()
		if r.intn(6) == 0 {
			e = s
		} else if e <= s {
			s, e = e, s+1
		}
		t := task(uint32(r.intn(int(sc.machines))), s, e)
		t.HasMachine = r.intn(8) != 0
		sc.tasks = append(sc.tasks, t)
	}
	sc.ws, sc.we = pick(), pick()
	if sc.we <= sc.ws {
		sc.ws, sc.we = sc.we, sc.ws+1
	}
	return sc
}

// verifyScenario 跑模式 0、模式 1 明细与计数，逐表对拍并核对不变量；模式 1 先不设上限核一遍，
// 给定的上限另有取值时再核一遍。返回不设上限时的全表命中条数。
func verifyScenario(t *testing.T, label string, sc scenario, limit uint32) int {
	t.Helper()
	sum := sc.summary()
	checkSummaryInvariants(t, label, sum, requireOracle(t, label+" 模式0", sum, expectSummary(sum)))
	raw := sc.unfilteredSummary()
	if idx, outside := firstOutsideWindow(raw); outside {
		_, rejection, ok := Run(raw)
		if ok || rejection.Code != wire.RejectInvalidDowntimeRow || rejection.SubjectIdx != idx {
			t.Fatalf("%s: 第 %d 条停机与窗口不相交，准入结果 ok=%t code=%d subject=%d", label, idx, ok, int(rejection.Code), rejection.SubjectIdx)
		}
	}
	unlimited := verifyScan(t, label, sc, math.MaxUint32)
	if limit != math.MaxUint32 {
		verifyScan(t, label, sc, limit)
	}
	return len(unlimited.TaskHits)
}

// verifyScan 在上限 limit 下跑模式 1 明细与计数并逐表对拍；两种子模式的计数与超限必须一致，没超限时核对明细不变量。
// 返回已与对拍器一致的明细结果。
func verifyScan(t *testing.T, label string, sc scenario, limit uint32) wire.ProjectResponse {
	t.Helper()
	detailedReq, countedReq := sc.scan(true, limit), sc.scan(false, limit)
	detailed := requireOracle(t, label+" 模式1明细", detailedReq, expectScan(detailedReq))
	counted := requireOracle(t, label+" 模式1计数", countedReq, expectScan(countedReq))
	if detailed.OverlappedTaskCount != counted.OverlappedTaskCount || detailed.LimitExceeded != counted.LimitExceeded {
		t.Fatalf("%s 上限 %d: 明细与计数口径不一致 overlapped %d/%d limit %t/%t", label, limit,
			detailed.OverlappedTaskCount, counted.OverlappedTaskCount, detailed.LimitExceeded, counted.LimitExceeded)
	}
	if !detailed.LimitExceeded {
		checkScanInvariants(t, label, detailedReq, detailed)
	}
	return detailed
}

func checkSummaryInvariants(t *testing.T, label string, req wire.ProjectRequest, resp wire.ProjectResponse) {
	t.Helper()
	for _, m := range resp.MachineImpacts {
		var bound int64
		tasks := 0
		for _, task := range req.Tasks {
			if task.MachineIdx == m.MachineIdx {
				bound += min(task.EndUs-task.StartUs, m.MergedWindowUs)
				tasks++
			}
		}
		// 同机任务之间可以互相重叠（旧报表口径即如此），所以总重叠时长只以逐任务上界之和封顶。
		if m.MergedWindowUs < 0 || m.MergedWindowUs > req.WindowEndExclUs-req.WindowStartUs ||
			m.OverlapUs < 0 || m.OverlapUs > bound || (tasks == 1 && m.OverlapUs > m.MergedWindowUs) {
			t.Fatalf("%s: 机台 %d merged=%d overlap=%d 越界", label, m.MachineIdx, m.MergedWindowUs, m.OverlapUs)
		}
	}
}

func checkScanInvariants(t *testing.T, label string, req wire.ProjectRequest, resp wire.ProjectResponse) {
	t.Helper()
	if len(resp.TaskOverlaps) != len(req.Tasks) {
		t.Fatalf("%s: 明细模式 %d 条任务回了 %d 行", label, len(req.Tasks), len(resp.TaskOverlaps))
	}
	offset := 0
	for i, o := range resp.TaskOverlaps {
		task := req.Tasks[i]
		if int(o.HitOffset) != offset || o.UnionOverlapUs < 0 || o.UnionOverlapUs > task.EndUs-task.StartUs ||
			(o.HitCount > 0) != (o.UnionOverlapUs > 0) {
			t.Fatalf("%s: 任务 %d 行 (%d,%d,%d) 不合不变量", label, i, o.UnionOverlapUs, o.HitOffset, o.HitCount)
		}
		hits := resp.TaskHits[offset : offset+int(o.HitCount)]
		for k, h := range hits {
			if !(task.StartUs <= h.OverlapStartUs && h.OverlapStartUs < h.OverlapEndUs && h.OverlapEndUs <= task.EndUs) ||
				(k > 0 && req.Downtimes[hits[k-1].DowntimeIdx].RowID >= req.Downtimes[h.DowntimeIdx].RowID) {
				t.Fatalf("%s: 任务 %d 第 %d 条命中区间或 RowID 次序不对", label, i, k)
			}
		}
		offset += int(o.HitCount)
	}
	if offset != len(resp.TaskHits) {
		t.Fatalf("%s: 命中表 %d 行，逐任务合计 %d 行", label, len(resp.TaskHits), offset)
	}
}

// coverage 统计随机用例命中的边界形态，证明属性测试没有空跑。各项按数据与对拍器判定，不看被测实现。全部形态在进入循环前
// 由 newCoverage 预登记为 0，add 只接受登记过的名字，于是 requireAll 不会漏掉一次也没调用到的形态。
type coverage struct {
	names  []string
	counts []int
}

func newCoverage(names ...string) *coverage {
	return &coverage{names: names, counts: make([]int, len(names))}
}

func (c *coverage) add(name string, hit bool) {
	i := slices.Index(c.names, name)
	if i < 0 {
		panic("边界形态“" + name + "”没有预登记")
	}
	if hit {
		c.counts[i]++
	}
}

// downtimeShapes 与 treeShapes 是停机投影随机用例的边界形态，由 observe 与 observeTrees 计数。
var (
	downtimeShapes = []string{
		"无停机", "单条停机的机台", "首尾相接不合并", "严格嵌套", "两层嵌套", "全包络长停机", "窗口左裁", "窗口右裁", "窗口双侧裁",
		"停机与窗口不相交即拒绝", "停机恰贴窗口外沿即拒绝", "任务在全部停机段之前", "任务在全部停机段之后", "点事件落在停机内部", "无机台任务",
	}
	treeShapes = []string{"查询点恰为节点中心", "节点中心处起点并列", "停机恰在节点中心结束"}
)

func (c *coverage) report() string {
	var b strings.Builder
	for i, name := range c.names {
		fmt.Fprintf(&b, "%s=%d ", name, c.counts[i])
	}
	return b.String()
}

func (c *coverage) observe(sc scenario) {
	c.add("无停机", len(sc.dts) == 0)
	single, touching, nested, twoLevels, envelope := false, false, false, false, false
	strictlyContains := func(a, b wire.DowntimeInputRow) bool {
		return a.MachineIdx == b.MachineIdx && a.StartUs < b.StartUs && b.EndUs < a.EndUs
	}
	for _, a := range sc.dts {
		spans := machineSpans(sc.dts, a.MachineIdx)
		single = single || len(spans) == 1
		inside := 0
		for _, b := range sc.dts {
			if b.MachineIdx != a.MachineIdx || a == b {
				continue
			}
			touching = touching || (a.EndUs == b.StartUs && !strictlyInside(spans, a.EndUs))
			nested = nested || strictlyContains(a, b)
			for _, inner := range sc.dts {
				twoLevels = twoLevels || (strictlyContains(a, b) && strictlyContains(b, inner))
			}
			if a.StartUs <= b.StartUs && b.EndUs <= a.EndUs {
				inside++
			}
		}
		envelope = envelope || inside >= 3
	}
	c.add("单条停机的机台", single)
	c.add("首尾相接不合并", touching)
	c.add("严格嵌套", nested)
	c.add("两层嵌套", twoLevels)
	c.add("全包络长停机", envelope)
	sum := sc.summary()
	clipLeft, clipRight, clipBoth := false, false, false
	for m := uint32(0); m < sc.machines; m++ {
		for _, comp := range strictComponents(machineSpans(sum.Downtimes, m)) {
			clipLeft = clipLeft || (comp.start < sc.ws && sc.ws < comp.end)
			clipRight = clipRight || (comp.start < sc.we && sc.we < comp.end)
			clipBoth = clipBoth || (comp.start < sc.ws && sc.we < comp.end)
		}
	}
	c.add("窗口左裁", clipLeft)
	c.add("窗口右裁", clipRight)
	c.add("窗口双侧裁", clipBoth)
	unfiltered := sc.unfilteredSummary()
	firstOut, outside := firstOutsideWindow(unfiltered)
	c.add("停机与窗口不相交即拒绝", outside)
	c.add("停机恰贴窗口外沿即拒绝", outside && (unfiltered.Downtimes[firstOut].EndUs == sc.ws || unfiltered.Downtimes[firstOut].StartUs == sc.we))
	before, after, point, free := false, false, false, false
	for _, task := range sum.Tasks {
		comps := clippedComponents(sum.Downtimes, task.MachineIdx, sc.ws, sc.we)
		if n := len(comps); n > 0 {
			before = before || task.EndUs <= comps[0].start
			after = after || task.StartUs >= comps[n-1].end
		}
	}
	for _, task := range sc.tasks {
		point = point || (task.HasMachine && task.StartUs == task.EndUs && strictlyInside(machineSpans(sc.dts, task.MachineIdx), task.StartUs))
		free = free || !task.HasMachine
	}
	c.add("任务在全部停机段之前", before)
	c.add("任务在全部停机段之后", after)
	c.add("点事件落在停机内部", point)
	c.add("无机台任务", free)
}

// observeTrees 对每台机建区间树并核对结构，统计查询点恰为节点中心、节点中心处起点并列、停机恰在中心结束的形态。
func (c *coverage) observeTrees(t *testing.T, sc scenario) {
	atCenter, sharedStart, endAtCenter := false, false, false
	for m, rows := range rowsByMachine(sc.dts, sc.machines) {
		tree := newIntervalTree(sc.dts, rows)
		checkTree(t, sc.dts, rows, tree)
		for _, n := range tree.nodes {
			sameStart := 0
			for _, r := range tree.byStart[n.lo:n.hi] {
				if sc.dts[r].StartUs == n.center {
					sameStart++
				}
			}
			sharedStart = sharedStart || sameStart >= 2
			for _, r := range rows {
				endAtCenter = endAtCenter || sc.dts[r].EndUs == n.center
			}
			for _, task := range sc.tasks {
				atCenter = atCenter || (task.HasMachine && int(task.MachineIdx) == m && task.StartUs == n.center &&
					task.StartUs < task.EndUs)
			}
		}
	}
	c.add("查询点恰为节点中心", atCenter)
	c.add("节点中心处起点并列", sharedStart)
	c.add("停机恰在节点中心结束", endAtCenter)
}

func (c *coverage) requireAll(t *testing.T) {
	t.Helper()
	for i, n := range c.counts {
		if n == 0 {
			t.Fatalf("边界形态“%s”一次也没命中，属性测试在空跑: %s", c.names[i], c.report())
		}
	}
	t.Logf("边界形态命中: %s", c.report())
}

// TestProjectMatchesBruteForce 用固定种子造 3,000 组用例，与暴力对拍器逐表比对；
// 模式 1 另把上限设在全表命中数 k-1、k、k+1 三档上核对短路。
func TestProjectMatchesBruteForce(t *testing.T) {
	r := splitMix{state: 20261212}
	cov := newCoverage(slices.Concat([]string{"上限 k-1 短路", "上限 k 不短路", "上限 k+1 不短路"}, downtimeShapes, treeShapes)...)
	for i := 0; i < 3000; i++ {
		sc := randomScenario(&r)
		label := fmt.Sprintf("用例 %d", i)
		k := verifyScenario(t, label, sc, math.MaxUint32)
		for _, step := range []struct {
			name  string
			limit int
		}{{"上限 k-1 短路", k - 1}, {"上限 k 不短路", k}, {"上限 k+1 不短路", k + 1}} {
			if step.limit < 0 {
				cov.add(step.name, false)
				continue
			}
			for _, details := range []bool{true, false} {
				got, _, ok := Run(sc.scan(details, uint32(step.limit)))
				if !ok || got.LimitExceeded != (step.limit < k) {
					t.Fatalf("%s: 命中 %d 条、上限 %d 时准入 ok=%t、LimitExceeded=%t", label, k, step.limit, ok, got.LimitExceeded)
				}
				cov.add(step.name, k > 0)
			}
		}
		cov.observe(sc)
		cov.observeTrees(t, sc)
	}
	cov.requireAll(t)
}

// fuzzScenario 把任意字节解成一组合法用例：先取几个锚点时刻（尺度为 1µs、1 分钟或 1 小时），
// 每个端点取某个锚点再 ±1µs，于是端点常常重合、相差 1µs 或首尾相接。
func fuzzScenario(data []byte) (scenario, uint32) {
	next := func() int64 {
		if len(data) == 0 {
			return 0
		}
		b := data[0]
		data = data[1:]
		return int64(b)
	}
	scale := []int64{1, minuteUs, hourUs}[next()%3]
	anchors := make([]int64, 2+next()%5)
	for i := range anchors {
		anchors[i] = dayBase + next()*scale
	}
	point := func() int64 {
		a := anchors[next()%int64(len(anchors))]
		return a + next()%3 - 1
	}
	sc := scenario{machines: uint32(1 + next()%3)}
	for i, nd := int64(0), next()%9; i < nd; i++ {
		s, e := point(), point()
		if e < s {
			s, e = e, s
		}
		if e == s {
			e++
		}
		sc.dts = append(sc.dts, downtime(uint32(next())%sc.machines, s, e, 1000-7*i))
	}
	for i, nt := int64(0), next()%9; i < nt; i++ {
		s, e := point(), point()
		if e < s {
			s, e = e, s
		}
		t := task(0, s, e)
		t.HasMachine = next()%8 != 0
		t.MachineIdx = uint32(next()) % sc.machines
		sc.tasks = append(sc.tasks, t)
	}
	sc.ws, sc.we = point(), point()
	if sc.we < sc.ws {
		sc.ws, sc.we = sc.we, sc.ws
	}
	if sc.we == sc.ws {
		sc.we++
	}
	return sc, uint32(next())
}

func FuzzDowntimeOverlap(f *testing.F) {
	seeds := [][]byte{
		{},
		// 1µs 尺度：首尾相接、严格重叠、点事件、窗口裁剪
		{0, 3, 0, 10, 20, 30, 40, 0, 3, 0, 1, 1, 1, 0, 1, 1, 2, 1, 0, 1, 0, 3, 1, 0, 2, 0, 2, 2, 1, 1, 0, 2, 1, 2, 1, 1, 0, 0, 1, 3, 1, 3},
		// 小时尺度、两台机、无机台任务、上限 1
		{2, 4, 0, 1, 2, 3, 4, 5, 1, 5, 0, 1, 2, 1, 1, 1, 0, 2, 2, 0, 3, 1, 4, 1, 1, 0, 1, 5, 1, 0, 4, 0, 1, 0, 2, 1, 4, 0, 1, 1, 7, 1, 1, 0, 1, 5, 1, 1},
		// 分钟尺度、全包络长停机 + 嵌套短停机
		{1, 3, 0, 60, 120, 180, 240, 0, 4, 0, 1, 4, 1, 0, 1, 1, 1, 0, 0, 1, 1, 2, 2, 0, 2, 1, 3, 2, 0, 3, 0, 1, 2, 2, 1, 0, 1, 1, 3, 1, 1, 0, 3, 0, 4, 1, 1, 0, 0, 1, 4, 1, 255},
		// 端点全部挤在同一锚点 ±1µs
		{0, 0, 7, 7, 2, 6, 0, 0, 0, 2, 0, 1, 0, 0, 0, 2, 0, 0, 1, 1, 0, 0, 2, 1, 0, 2, 1, 5, 0, 0, 0, 2, 1, 0, 0, 1, 0, 1, 1, 1, 0, 2, 0, 0, 0, 0, 0, 2, 2},
	}
	for _, s := range seeds {
		f.Add(s)
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		sc, limit := fuzzScenario(data)
		verifyScenario(t, "模糊用例", sc, limit)
		for _, rows := range rowsByMachine(sc.dts, sc.machines) {
			checkTree(t, sc.dts, rows, newIntervalTree(sc.dts, rows))
		}
	})
}
