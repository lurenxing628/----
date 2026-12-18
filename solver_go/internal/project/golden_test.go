package project

import (
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 黄金表锁定报表与值班台的典型业务口径和全部准入拒绝码。期望写成 render/outcome 的逐行文本。

type goldenCase struct {
	name string
	req  wire.ProjectRequest
	want string
}

func TestGoldenOutcomes(t *testing.T) {
	// 值班台样例：机台 0 上三条停机，RowID 次序与起点次序相反；任务含无机台、点事件、跨三条与只碰一条。
	dutyDowntimes := []wire.DowntimeInputRow{
		downtime(0, hm(8, 0), hm(12, 0), 30),
		downtime(0, hm(9, 0), hm(10, 0), 10),
		downtime(0, hm(11, 0), hm(13, 0), 20),
	}
	dutyTasks := []wire.TaskInputRow{
		freeTask(hm(8, 0), hm(12, 0)),
		task(0, hm(9, 30), hm(9, 30)),
		task(0, hm(9, 30), hm(11, 30)),
		task(0, hm(12, 30), hm(14, 0)),
	}
	cases := []goldenCase{
		{
			name: "报表：首尾相接的两条停机保持两段各计相交对数，严格重叠的两条合并不双计",
			req: summaryRequest(3, hm(7, 0), hm(12, 0),
				[]wire.DowntimeInputRow{
					downtime(0, hm(8, 0), hm(9, 0), 1), downtime(0, hm(9, 0), hm(10, 0), 2),
					downtime(1, hm(8, 0), hm(10, 0), 3), downtime(1, hm(9, 0), hm(11, 0), 4),
					downtime(2, hm(8, 0), hm(9, 0), 5),
				},
				[]wire.TaskInputRow{
					task(0, hm(7, 0), hm(8, 0)), task(0, hm(8, 0), hm(10, 0)), task(0, hm(8, 30), hm(9, 30)),
					task(0, hm(10, 0), hm(11, 0)), task(1, hm(8, 30), hm(9, 30)),
				}),
			want: `
overlapped=0 tables=3/0/0
machine 0 raw=2 merged=2h overlap=3h pairs=4
machine 1 raw=2 merged=3h overlap=1h pairs=1
machine 2 raw=1 merged=1h overlap=0 pairs=0`,
		},
		{
			name: "报表：跨窗口起点的停机与任务都只计窗口内的部分",
			req: summaryRequest(1, hm(0, 0), hm(24, 0),
				[]wire.DowntimeInputRow{downtime(0, hm(-4, 0), hm(4, 0), 1)},
				[]wire.TaskInputRow{task(0, hm(-2, 0), hm(2, 0))}),
			want: `
overlapped=0 tables=1/0/0
machine 0 raw=1 merged=4h overlap=2h pairs=1`,
		},
		{
			name: "报表：只输出有停机的机台；只有任务没有停机的机台不出行",
			req: summaryRequest(3, hm(0, 0), hm(24, 0),
				[]wire.DowntimeInputRow{downtime(2, hm(8, 0), hm(9, 0), 1)},
				[]wire.TaskInputRow{task(0, hm(8, 0), hm(9, 0)), task(2, hm(8, 30), hm(12, 0))}),
			want: `
overlapped=0 tables=1/0/0
machine 2 raw=1 merged=1h overlap=30m pairs=1`,
		},
		{
			name: "值班台明细：设计样例，首尾相接两条停机各自命中、并集时长不重复",
			req: scanRequest(1, true, 5000,
				[]wire.DowntimeInputRow{downtime(0, hm(8, 0), hm(9, 0), 11), downtime(0, hm(9, 0), hm(10, 0), 12)},
				[]wire.TaskInputRow{task(0, hm(8, 30), hm(9, 30))}),
			want: `
overlapped=1 tables=0/1/2
task 0 union=1h hits=0+2
  downtime 0 08:30-09:00
  downtime 1 09:00-09:30`,
		},
		{
			name: "值班台明细：命中按 RowID 升序；无机台任务与点事件逐条占一行、不命中",
			req:  scanRequest(1, true, 5000, dutyDowntimes, dutyTasks),
			want: `
overlapped=2 tables=0/4/4
task 0 union=0 hits=0+0
task 1 union=0 hits=0+0
task 2 union=2h hits=0+3
  downtime 1 09:30-10:00
  downtime 2 11:00-11:30
  downtime 0 09:30-11:30
task 3 union=30m hits=3+1
  downtime 2 12:30-13:00`,
		},
		{
			name: "值班台计数：不回任何明细表，只回重叠任务数",
			req:  scanRequest(1, false, 5000, dutyDowntimes, dutyTasks),
			want: `
overlapped=2 tables=0/0/0`,
		},
		{
			name: "值班台：累计命中恰等于上限不短路",
			req:  scanRequest(1, true, 4, dutyDowntimes, dutyTasks),
			want: `
overlapped=2 tables=0/4/4
task 0 union=0 hits=0+0
task 1 union=0 hits=0+0
task 2 union=2h hits=0+3
  downtime 1 09:30-10:00
  downtime 2 11:00-11:30
  downtime 0 09:30-11:30
task 3 union=30m hits=3+1
  downtime 2 12:30-13:00`,
		},
		{
			name: "值班台明细：累计命中超过上限一条即短路，全部表清空",
			req:  scanRequest(1, true, 3, dutyDowntimes, dutyTasks),
			want: `
limit_exceeded
overlapped=0 tables=0/0/0`,
		},
		{
			name: "值班台计数：超限同样短路",
			req:  scanRequest(1, false, 3, dutyDowntimes, dutyTasks),
			want: `
limit_exceeded
overlapped=0 tables=0/0/0`,
		},
		{
			name: "值班台：任务在停机终点开始、在停机起点结束、点事件落在停机起点，都不相交；窗口字段不读",
			req: func() wire.ProjectRequest {
				req := scanRequest(1, true, 5000,
					[]wire.DowntimeInputRow{downtime(0, hm(8, 0), hm(9, 0), 1)},
					[]wire.TaskInputRow{task(0, hm(9, 0), hm(10, 0)), task(0, hm(7, 0), hm(8, 0)), task(0, hm(8, 0), hm(8, 0))})
				req.WindowStartUs, req.WindowEndExclUs = hm(9, 0), hm(1, 0)
				return req
			}(),
			want: `
overlapped=0 tables=0/3/0
task 0 union=0 hits=0+0
task 1 union=0 hits=0+0
task 2 union=0 hits=0+0`,
		},
	}
	validDowntimes := []wire.DowntimeInputRow{downtime(0, hm(8, 0), hm(9, 0), 1), downtime(1, hm(8, 0), hm(9, 0), 2), downtime(1, hm(9, 0), hm(10, 0), 3)}
	summaryWith := func(mutate func(*wire.ProjectRequest)) wire.ProjectRequest {
		req := summaryRequest(2, hm(0, 0), hm(24, 0), slices.Clone(validDowntimes), []wire.TaskInputRow{task(0, hm(8, 0), hm(9, 0)), task(1, hm(8, 0), hm(9, 0))})
		mutate(&req)
		return req
	}
	scanWith := func(mutate func(*wire.ProjectRequest)) wire.ProjectRequest {
		req := scanRequest(2, true, 5000, slices.Clone(validDowntimes), []wire.TaskInputRow{task(0, hm(8, 0), hm(9, 0)), task(1, hm(8, 0), hm(9, 0))})
		mutate(&req)
		return req
	}
	rejections := []goldenCase{
		{"输出位为 0", summaryWith(func(r *wire.ProjectRequest) { r.OutputMask = 0 }), "reject invalid_output_mask subject=0"},
		{"输出位多出未知位", scanWith(func(r *wire.ProjectRequest) { r.OutputMask = 3 }), "reject invalid_output_mask subject=0"},
		{"输出位与模式都错时先报输出位", summaryWith(func(r *wire.ProjectRequest) { r.OutputMask, r.Mode = 256, 9 }), "reject invalid_output_mask subject=0"},
		{"甘特输出位配未知模式", summaryWith(func(r *wire.ProjectRequest) { r.OutputMask, r.Mode = wire.BitGanttGraph, 9 }), "reject invalid_mode subject=0"},
		{"未知模式", summaryWith(func(r *wire.ProjectRequest) { r.Mode = 2 }), "reject invalid_mode subject=0"},
		{"模式与甘特字段都错时先报模式", scanWith(func(r *wire.ProjectRequest) { r.Mode, r.OperatorCount = 9, 1 }), "reject invalid_mode subject=0"},
		{"停机投影带人员数", scanWith(func(r *wire.ProjectRequest) { r.OperatorCount = 1 }), "reject malformed_body subject=0"},
		{"停机投影带甘特任务", summaryWith(func(r *wire.ProjectRequest) { r.GanttTasks = make([]wire.GanttTaskInputRow, 1) }), "reject malformed_body subject=0"},
		{"停机投影带甘特前驱", scanWith(func(r *wire.ProjectRequest) { r.GanttPredecessors = make([]wire.GanttPredecessorInputRow, 1) }), "reject malformed_body subject=0"},
		{"停机投影带甘特资源段", summaryWith(func(r *wire.ProjectRequest) { r.GanttSegments = make([]wire.GanttSegmentInputRow, 1) }), "reject malformed_body subject=0"},
		{"甘特字段与窗口都错时先报甘特字段", summaryWith(func(r *wire.ProjectRequest) {
			r.OperatorCount = 2
			r.WindowEndExclUs = r.WindowStartUs
		}), "reject malformed_body subject=0"},
		{"报表窗口终点等于起点", summaryWith(func(r *wire.ProjectRequest) { r.WindowEndExclUs = r.WindowStartUs }), "reject invalid_window subject=0"},
		{"报表窗口终点早于起点", summaryWith(func(r *wire.ProjectRequest) { r.WindowEndExclUs = r.WindowStartUs - 1 }), "reject invalid_window subject=0"},
		{"停机机台下标等于机台数", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[1].MachineIdx = 2 }), "reject invalid_downtime_row subject=1"},
		{"停机零时长", scanWith(func(r *wire.ProjectRequest) { r.Downtimes[2].EndUs = r.Downtimes[2].StartUs }), "reject invalid_downtime_row subject=2"},
		{"停机终点早于起点", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[0].EndUs = r.Downtimes[0].StartUs - 1 }), "reject invalid_downtime_row subject=0"},
		{"报表停机恰在窗口起点结束（贴左外沿）", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[1] = downtime(1, hm(-2, 0), hm(0, 0), 2) }), "reject invalid_downtime_row subject=1"},
		{"报表停机恰在窗口终点开始（贴右外沿）", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[2] = downtime(1, hm(24, 0), hm(26, 0), 3) }), "reject invalid_downtime_row subject=2"},
		{"报表停机整条落在窗口之前", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[0] = downtime(0, hm(-5, 0), hm(-3, 0), 1) }), "reject invalid_downtime_row subject=0"},
		{"报表停机恰好铺满窗口可以通过", summaryWith(func(r *wire.ProjectRequest) { r.Downtimes[0] = downtime(0, hm(0, 0), hm(24, 0), 1) }), `
overlapped=0 tables=2/0/0
machine 0 raw=1 merged=24h overlap=1h pairs=1
machine 1 raw=2 merged=2h overlap=1h pairs=1`},
		{"值班台停机不必与窗口相交", scanWith(func(r *wire.ProjectRequest) { r.WindowStartUs, r.WindowEndExclUs = hm(20, 0), hm(24, 0) }), `
overlapped=2 tables=0/2/2
task 0 union=1h hits=0+1
  downtime 0 08:00-09:00
task 1 union=1h hits=1+1
  downtime 1 08:00-09:00`},
		{"停机与任务都错时先报停机", scanWith(func(r *wire.ProjectRequest) {
			r.Downtimes[2].MachineIdx = 7
			r.Tasks[0].EndUs = r.Tasks[0].StartUs - 1
		}), "reject invalid_downtime_row subject=2"},
		{"报表任务没有机台", summaryWith(func(r *wire.ProjectRequest) { r.Tasks[1].HasMachine = false }), "reject invalid_task_row subject=1"},
		{"报表任务是点事件", summaryWith(func(r *wire.ProjectRequest) { r.Tasks[0].EndUs = r.Tasks[0].StartUs }), "reject invalid_task_row subject=0"},
		{"报表任务机台下标等于机台数", summaryWith(func(r *wire.ProjectRequest) { r.Tasks[1].MachineIdx = 2 }), "reject invalid_task_row subject=1"},
		{"值班台任务终点早于起点", scanWith(func(r *wire.ProjectRequest) { r.Tasks[1].EndUs = r.Tasks[1].StartUs - 1 }), "reject invalid_task_row subject=1"},
		{"值班台有机台任务机台下标等于机台数", scanWith(func(r *wire.ProjectRequest) { r.Tasks[0].MachineIdx = 2 }), "reject invalid_task_row subject=0"},
		{"值班台点事件可以通过", scanWith(func(r *wire.ProjectRequest) { r.Tasks[1].EndUs = r.Tasks[1].StartUs }), `
overlapped=1 tables=0/2/1
task 0 union=1h hits=0+1
  downtime 0 08:00-09:00
task 1 union=0 hits=1+0`},
		{"值班台无机台任务不看机台下标，窗口倒置也不看", scanWith(func(r *wire.ProjectRequest) {
			r.Tasks[0] = freeTask(hm(8, 0), hm(9, 0))
			r.Tasks[0].MachineIdx = 99
			r.WindowEndExclUs = r.WindowStartUs - 1
		}), `
overlapped=1 tables=0/2/1
task 0 union=0 hits=0+0
task 1 union=1h hits=0+1
  downtime 1 08:00-09:00`},
	}
	for _, c := range rejections {
		cases = append(cases, goldenCase{"准入：" + c.name, c.req, c.want})
	}
	for _, c := range cases {
		got := strings.TrimSpace(outcome(c.req))
		if want := strings.TrimSpace(c.want); got != want {
			t.Errorf("%s\n得到:\n%s\n期望:\n%s", c.name, got, want)
		}
	}
}
