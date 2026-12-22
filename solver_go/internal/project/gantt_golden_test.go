package project

import (
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 甘特黄金表锁定关键链的典型业务口径与全部甘特准入拒绝码。期望写成 renderGantt/ganttOutcome 的逐行文本；
// 每个合法用例同时与暴力对拍器比对、核对结构不变量。

func on(start, end int64, machine, operator string) gseg {
	return gseg{start: start, end: end, machine: machine, operator: operator}
}

// gt 是一条单段或点事件任务：正时长时占一段 [start,end) 的设备与人员（可以都为空），点事件不占资源。
func gt(name string, start, end int64, machine, operator string, preds ...string) gtask {
	t := gtask{name: name, start: start, end: end, preds: preds}
	if start < end {
		t.segs = []gseg{on(start, end, machine, operator)}
	}
	return t
}

// multi 是一条按 segs 分段占用资源的任务。
func multi(name string, start, end int64, segs []gseg, preds ...string) gtask {
	return gtask{name: name, start: start, end: end, segs: segs, preds: preds}
}

func TestGanttGoldenChains(t *testing.T) {
	cases := []struct {
		name  string
		tasks []gtask
		ops   map[string]wire.CalOperatorRow
		want  string
	}{
		{"空图没有链", nil, nil, `chain:`},
		{
			"显式分件汇合走较晚的分支，首、中、末点阶段都留在链上",
			[]gtask{
				gt("start", hm(8, 0), hm(8, 0), "", ""), gt("fast", hm(8, 0), hm(9, 0), "", "", "start"),
				gt("slow", hm(8, 0), hm(10, 0), "", "", "start"), gt("join", hm(10, 0), hm(10, 0), "", "", "fast", "slow"),
				gt("finish", hm(10, 0), hm(10, 0), "", "", "join"),
			},
			nil,
			`
chain: start slow join finish
start -> slow process
slow -> join process
join -> finish process`,
		},
		{
			"工艺前驱早已结束时，同设备上晚释放的任务控制后道",
			[]gtask{gt("process", hm(8, 0), hm(9, 0), "", ""), gt("resource", hm(8, 0), hm(10, 0), "R", ""), gt("target", hm(10, 0), hm(11, 0), "R", "", "process")},
			nil,
			`
chain: resource target
resource -> target machine`,
		},
		{
			"工艺前驱早已结束时，同一人员上晚释放的任务控制后道",
			[]gtask{gt("process", hm(8, 0), hm(9, 0), "", ""), gt("resource", hm(8, 0), hm(10, 0), "", "R"), gt("target", hm(10, 0), hm(11, 0), "", "R", "process")},
			nil,
			`
chain: resource target
resource -> target operator`,
		},
	}
	for _, c := range cases {
		req, names := ganttRequestWithOps(c.tasks, c.ops)
		resp, rejection, ok := Run(req)
		if !ok {
			t.Errorf("%s: 合法请求被拒绝 %s subject=%d", c.name, rejectNames[rejection.Code], rejection.SubjectIdx)
			continue
		}
		if got, want := strings.TrimSpace(renderGantt(resp, names)), strings.TrimSpace(c.want); got != want {
			t.Errorf("%s\n得到:\n%s\n期望:\n%s", c.name, got, want)
			continue
		}
		order, _, _ := bruteOrder(req)
		var st ganttStats
		if want := expectGantt(req, order, &st); !sameResponse(resp, want) {
			t.Errorf("%s: 与暴力对拍不一致\n对拍:\n%s", c.name, renderGantt(want, names))
		}
		checkGanttInvariants(t, c.name, req, order, resp)
	}
}

func TestGanttGoldenRejections(t *testing.T) {
	// 基准请求：a、b 各两段，c 以 a、b 为工艺前驱，d 以 c 为工艺前驱；两台设备、两位人员都用到。
	base := []gtask{
		multi("a", hm(8, 0), hm(10, 0), []gseg{on(hm(8, 0), hm(9, 0), "M1", "O1"), on(hm(9, 0), hm(10, 0), "M2", "")}),
		multi("b", hm(8, 0), hm(9, 0), []gseg{on(hm(8, 0), hm(8, 30), "", "O2"), on(hm(8, 30), hm(9, 0), "M1", "O2")}),
		gt("c", hm(10, 0), hm(11, 0), "M2", "O1", "a", "b"),
		gt("d", hm(11, 0), hm(11, 0), "", "", "c"),
	}
	with := func(mutate func(*wire.ProjectRequest)) wire.ProjectRequest {
		req, _ := ganttRequest(base)
		mutate(&req)
		return req
	}
	cases := []struct {
		name string
		req  wire.ProjectRequest
		want string
	}{
		{"基准请求可以通过", with(func(*wire.ProjectRequest) {}), `
chain: a c d
a -> c machine from=1
c -> d process`},
		{"甘特输出位配停机模式", with(func(r *wire.ProjectRequest) { r.Mode = wire.ProjectModeTaskIntersectionScan }), "reject invalid_mode subject=0"},
		{"模式与停机字段都错时先报模式", with(func(r *wire.ProjectRequest) { r.Mode, r.NeedHitDetails = wire.ProjectModeMachineWindowSummary, true }), "reject invalid_mode subject=0"},
		{"带命中明细开关", with(func(r *wire.ProjectRequest) { r.NeedHitDetails = true }), "reject malformed_body subject=0"},
		{"带相交上限", with(func(r *wire.ProjectRequest) { r.MaxIntersections = 1 }), "reject malformed_body subject=0"},
		{"带窗口起点", with(func(r *wire.ProjectRequest) { r.WindowStartUs = hm(8, 0) }), "reject malformed_body subject=0"},
		{"带窗口终点", with(func(r *wire.ProjectRequest) { r.WindowEndExclUs = hm(9, 0) }), "reject malformed_body subject=0"},
		{"带停机行", with(func(r *wire.ProjectRequest) {
			r.Downtimes = []wire.DowntimeInputRow{downtime(0, hm(8, 0), hm(9, 0), 1)}
		}), "reject malformed_body subject=0"},
		{"带停机投影任务行", with(func(r *wire.ProjectRequest) { r.Tasks = []wire.TaskInputRow{task(0, hm(8, 0), hm(9, 0))} }), "reject malformed_body subject=0"},
		{"停机字段与任务行都错时先报停机字段", with(func(r *wire.ProjectRequest) {
			r.MaxIntersections = 3
			r.GanttTasks[0].EndUs = r.GanttTasks[0].StartUs - 1
		}), "reject malformed_body subject=0"},
		{"静态人员目录长度不符", with(func(r *wire.ProjectRequest) { r.CalOperators = r.CalOperators[:1] }), "reject malformed_body subject=0"},
		{"静态人员目录在岗人员容量为 0", with(func(r *wire.ProjectRequest) { r.CalOperators[1].MaxMachines = 0 }), "reject invalid_calendar_operator subject=1"},
		{"静态人员目录在岗人员容量越界", with(func(r *wire.ProjectRequest) { r.CalOperators[0].MaxMachines = 17 }), "reject invalid_calendar_operator subject=0"},
		{"静态人员目录缺失人员带正容量", with(func(r *wire.ProjectRequest) {
			r.CalOperators[1] = wire.CalOperatorRow{State: wire.CalResourceMissing, MaxMachines: 1}
		}), "reject invalid_calendar_operator subject=1"},
		{"静态人员目录绑班次被拒绝", with(func(r *wire.ProjectRequest) { r.CalOperators[0].Shift = wire.CalShiftInvalid }), "reject invalid_calendar_operator subject=0"},
		{"任务终点早于起点", with(func(r *wire.ProjectRequest) { r.GanttTasks[2].EndUs = r.GanttTasks[2].StartUs - 1 }), "reject invalid_gantt_task subject=2"},
		{"身份名次等于任务数", with(func(r *wire.ProjectRequest) { r.GanttTasks[1].SortRank = 4 }), "reject invalid_gantt_task subject=1"},
		{"身份名次重复时报后出现的那条", with(func(r *wire.ProjectRequest) { r.GanttTasks[3].SortRank = r.GanttTasks[1].SortRank }), "reject invalid_gantt_task subject=3"},
		{"前驱偏移没接上上一条", with(func(r *wire.ProjectRequest) { r.GanttTasks[3].PredOffset-- }), "reject invalid_gantt_task subject=3"},
		{"前驱条数越过前驱表", with(func(r *wire.ProjectRequest) { r.GanttTasks[3].PredCount++ }), "reject invalid_gantt_task subject=3"},
		{"段偏移没接上上一条", with(func(r *wire.ProjectRequest) { r.GanttTasks[1].SegOffset-- }), "reject invalid_gantt_task subject=1"},
		{"段条数越过段表", with(func(r *wire.ProjectRequest) { r.GanttTasks[3].SegCount = 1 }), "reject invalid_gantt_task subject=3"},
		{"前驱表末尾多出不属于任何任务的行", with(func(r *wire.ProjectRequest) {
			r.GanttPredecessors = append(r.GanttPredecessors, wire.GanttPredecessorInputRow{PredTaskIdx: 0})
		}), "reject malformed_body subject=0"},
		{"段表末尾多出不属于任何任务的行", with(func(r *wire.ProjectRequest) {
			r.GanttSegments = append(r.GanttSegments, wire.GanttSegmentInputRow{StartUs: hm(8, 0), EndUs: hm(9, 0)})
		}), "reject malformed_body subject=0"},
		{"任务与前驱都错时先报任务", with(func(r *wire.ProjectRequest) {
			r.GanttPredecessors[0].PredTaskIdx = 9
			r.GanttTasks[3].SortRank = 9
		}), "reject invalid_gantt_task subject=3"},
		{"前驱下标等于任务数", with(func(r *wire.ProjectRequest) { r.GanttPredecessors[1].PredTaskIdx = 4 }), "reject invalid_gantt_predecessor subject=1"},
		{"前驱与段都错时先报前驱", with(func(r *wire.ProjectRequest) {
			r.GanttPredecessors[2].PredTaskIdx = 7
			r.GanttSegments[0].EndUs = r.GanttSegments[0].StartUs
		}), "reject invalid_gantt_predecessor subject=2"},
		{"段零时长", with(func(r *wire.ProjectRequest) { r.GanttSegments[2].EndUs = r.GanttSegments[2].StartUs }), "reject invalid_gantt_segment subject=2"},
		{"段终点早于起点", with(func(r *wire.ProjectRequest) { r.GanttSegments[1].EndUs = r.GanttSegments[1].StartUs - 1 }), "reject invalid_gantt_segment subject=1"},
		{"段不占设备却带设备下标", with(func(r *wire.ProjectRequest) { r.GanttSegments[2].MachineIdx = 1 }), "reject invalid_gantt_segment subject=2"},
		{"段设备下标等于设备数", with(func(r *wire.ProjectRequest) { r.GanttSegments[4].MachineIdx = 2 }), "reject invalid_gantt_segment subject=4"},
		{"段不占人员却带人员下标", with(func(r *wire.ProjectRequest) { r.GanttSegments[1].OperatorIdx = 1 }), "reject invalid_gantt_segment subject=1"},
		{"段人员下标等于人员数", with(func(r *wire.ProjectRequest) { r.GanttSegments[3].OperatorIdx = 2 }), "reject invalid_gantt_segment subject=3"},
		{"段与成环都错时先报段", with(func(r *wire.ProjectRequest) {
			r.GanttPredecessors[2].PredTaskIdx = 3
			r.GanttSegments[0].MachineIdx = 5
		}), "reject invalid_gantt_segment subject=0"},
		{"自环", with(func(r *wire.ProjectRequest) { r.GanttPredecessors[2].PredTaskIdx = 3 }), "reject cyclic_gantt_dependencies subject=3"},
		{"多节点环报剩余入度不为 0 的最小任务下标，下游任务一并困在环后", with(func(r *wire.ProjectRequest) {
			r.GanttPredecessors[1].PredTaskIdx = 3 // c 的第二个前驱改成 d：c 等 d、d 等 c，a、b 照常出队
		}), "reject cyclic_gantt_dependencies subject=2"},
		{"环在下标 0 上", with(func(r *wire.ProjectRequest) {
			r.GanttTasks = []wire.GanttTaskInputRow{
				{StartUs: hm(8, 0), EndUs: hm(9, 0), SortRank: 1, PredOffset: 0, PredCount: 1},
				{StartUs: hm(9, 0), EndUs: hm(10, 0), SortRank: 0, PredOffset: 1, PredCount: 1},
			}
			r.GanttPredecessors = []wire.GanttPredecessorInputRow{{PredTaskIdx: 1}, {PredTaskIdx: 0}}
			r.GanttSegments, r.MachineCount, r.OperatorCount, r.CalOperators = nil, 0, 0, nil
		}), "reject cyclic_gantt_dependencies subject=0"},
	}
	for _, c := range cases {
		names := []string{"a", "b", "c", "d"}
		if got, want := strings.TrimSpace(ganttOutcome(c.req, names)), strings.TrimSpace(c.want); got != want {
			t.Errorf("准入：%s\n得到:\n%s\n期望:\n%s", c.name, got, want)
		}
	}
}

