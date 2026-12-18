package project

import (
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// 换型黄金表：工作台换型的典型业务口径（逐条对应 tests/workbench/test_changeover_projection.py 的场景）、
// 对拍器不覆盖的并列形态，以及每个拒绝码的成对边界。期望写成 chgRender 的逐行文本；工种 1/2/3 即 T1/T2/T3。

func TestChgGoldenScans(t *testing.T) {
	day := chgWindow(hm(0, 0), hm(24, 0))
	cases := []goldenCase{
		{
			// 工序 0/1/2：同工种 T1 前后两道不算切换，T1→T2 算一次。
			name: "已知切换只看工种身份且工序不同",
			req: chgRequest(1, 3, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(8, 0), hm(9, 0), chgRes),
				chgArr(0, 1, 1, hm(9, 0), hm(10, 0), chgRes),
				chgArr(0, 2, 2, hm(10, 0), hm(11, 0), chgRes),
			)}, chgScanSpec{0, 0, []uint32{0, 1, 2}}),
			want: `
scan 0 complete conflict=excluded events=1 machines=1 unknown=0
  covered 0 1 2
  event 1->2 seq=2
  consulted 0 1 2`,
		},
		{
			// before(0) 07-08、inside(1) 08-09、right(2) 10-11；窗口 08-10 范围 {1,2}：恰在窗口起点结束的前驱只作证据。
			// 第二次扫描 09-10 全范围：没有成员。
			name: "窗口按后段起点取成员并保留整序前驱",
			req: chgRequest(1, 3, []wire.WindowInputRow{chgWindow(hm(8, 0), hm(10, 0)), chgWindow(hm(9, 0), hm(10, 0))},
				[][]wire.ChgArrangementRow{chgInOrder(
					chgArr(0, 0, 1, hm(7, 0), hm(8, 0), chgRes),
					chgArr(0, 1, 2, hm(8, 0), hm(9, 0), chgRes),
					chgArr(0, 2, 1, hm(10, 0), hm(11, 0), chgRes),
				)}, chgScanSpec{0, 0, []uint32{1, 2}}, chgScanSpec{0, 1, []uint32{0, 1, 2}}),
			want: `
scan 0 complete conflict=excluded events=1 machines=1 unknown=0
  covered 1
  event 0->1 seq=1
  consulted 0 1
scan 1 complete conflict=excluded events=0 machines=0 unknown=0`,
		},
		{
			// w/x/y/z(0..3) 交替 T1/T2；第二个来源把 y 挪到窗口后：只少了 y 这名成员与它带来的两次切换。
			name: "移出窗口只改它自己的成员",
			req: chgRequest(1, 4, []wire.WindowInputRow{chgWindow(hm(8, 0), hm(10, 0))}, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 0), hm(8, 30), chgRes),
					chgArr(0, 1, 2, hm(8, 30), hm(9, 0), chgRes),
					chgArr(0, 2, 1, hm(9, 0), hm(9, 30), chgRes),
					chgArr(0, 3, 2, hm(9, 30), hm(10, 0), chgRes),
				),
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 0), hm(8, 30), chgRes),
					chgArr(0, 1, 2, hm(8, 30), hm(9, 0), chgRes),
					chgArr(0, 2, 1, hm(10, 30), hm(11, 0), chgRes),
					chgArr(0, 3, 2, hm(9, 30), hm(10, 0), chgRes),
				),
			}, chgScanSpec{0, 0, []uint32{0, 1, 2, 3}}, chgScanSpec{1, 0, []uint32{0, 1, 2, 3}}),
			want: `
scan 0 complete conflict=excluded events=3 machines=1 unknown=0
  covered 0 1 2 3
  event 0->1 seq=1
  event 1->2 seq=2
  event 2->3 seq=3
  consulted 0 1 2 3
scan 1 complete conflict=excluded events=1 machines=1 unknown=0
  covered 0 1 3
  event 0->1 seq=1
  consulted 0 1 3`,
		},
		{
			// unplaced(0) 06-07 无设备、later(1) 12-13；窗口 08-10 范围 {1}：阻断一个空窗口，未知工作取阻断安排自己的工序。
			name: "无设备安排阻断空窗口",
			req: chgRequest(1, 2, []wire.WindowInputRow{chgWindow(hm(8, 0), hm(10, 0))}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(chgNoMachine, 0, 1, hm(6, 0), hm(7, 0), chgRes),
				chgArr(0, 1, 2, hm(12, 0), hm(13, 0), chgRes),
			)}, chgScanSpec{0, 0, []uint32{1}}),
			want: `
scan 0 partial conflict=unknown events=0 machines=0 unknown=1
  gap 0 machine
  consulted 0`,
		},
		{
			// a(0) 两段首尾相接的报工 08-09:30、09:30-11，b(1) 11-12：同工序不自冲突；第二个来源把 b 提前到 10:30 与 a 的后段重叠。
			name: "同工序背靠背报工不自冲突，与其他工序重叠才冲突",
			req: chgRequest(1, 2, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 0), hm(9, 30), chgAct),
					chgArr(0, 0, 1, hm(9, 30), hm(11, 0), chgAct),
					chgArr(0, 1, 2, hm(11, 0), hm(12, 0), chgRes),
				),
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 0), hm(9, 30), chgAct),
					chgArr(0, 0, 1, hm(9, 30), hm(11, 0), chgAct),
					chgArr(0, 1, 2, hm(10, 30), hm(12, 0), chgRes),
				),
			}, chgScanSpec{0, 0, []uint32{0, 1}}, chgScanSpec{1, 0, []uint32{0, 1}}),
			want: `
scan 0 complete conflict=excluded events=1 machines=1 unknown=0 row_actuals
  covered 0 1
  event 1->2 seq=2
  consulted 0 1 2
scan 1 partial conflict=confirmed events=1 machines=1 unknown=2 row_actuals
  covered 0 1
  event 1->2 seq=2 conflict
  conflict 1->2
  consulted 0 1 2`,
		},
		{
			// other(0) 10-13；held(1) 的预约 11-14 与其后在同一时段记录的报工是同一个物理占用：只算一条冲突，咨询两个物理占用。
			name: "预约与其报工共用一个物理证人",
			req: chgRequest(1, 2, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(10, 0), hm(13, 0), chgRes),
				chgArr(0, 1, 2, hm(11, 0), hm(14, 0), chgRes),
				chgArr(0, 1, 2, hm(11, 0), hm(14, 0), chgAct),
			)}, chgScanSpec{0, 0, []uint32{0, 1}}),
			want: `
scan 0 partial conflict=confirmed events=1 machines=1 unknown=2 row_actuals
  covered 0 1
  event 0->1 seq=1 conflict
  conflict 0->1
  consulted 0 1`,
		},
		{
			// plan(0) 08:30-16 覆盖同工种 done(1) 的两段报工 09-10、14-15：两条冲突各自命名，同工种不出事件；
			// 第二个来源撤掉上午那段，剩下的一段仍是一条冲突。
			name: "同工种覆盖两段报工是两条冲突",
			req: chgRequest(1, 2, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 30), hm(16, 0), chgRes),
					chgArr(0, 1, 1, hm(9, 0), hm(10, 0), chgAct),
					chgArr(0, 1, 1, hm(14, 0), hm(15, 0), chgAct),
				),
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 30), hm(16, 0), chgRes),
					chgArr(0, 1, 1, hm(14, 0), hm(15, 0), chgAct),
				),
			}, chgScanSpec{0, 0, []uint32{0, 1}}, chgScanSpec{1, 0, []uint32{0, 1}}),
			want: `
scan 0 partial conflict=confirmed events=0 machines=0 unknown=2 row_actuals
  covered 0 1
  conflict 0->1
  conflict 0->2
  consulted 0 1 2
scan 1 partial conflict=confirmed events=0 machines=0 unknown=2 row_actuals
  covered 0 1
  conflict 0->1
  consulted 0 1`,
		},
		{
			// pre(0) 07-08:30 与 in_m1(1) 08-09 在设备 0 上重叠，in_m2(2) 08-09 在设备 1：窗外冲突的前驱只让 in_m1 未知。
			// 第二个来源 x(0) 06-09、y(1) 07-08、z(2) 09:30-10，窗口 09-10 范围 {2}：计入冲突的远端 x 也被咨询。
			name: "窗外冲突前驱不牵连另一台设备的成员，计入冲突的远端被咨询",
			req: chgRequest(2, 3, []wire.WindowInputRow{chgWindow(hm(8, 0), hm(10, 0)), chgWindow(hm(9, 0), hm(10, 0))},
				[][]wire.ChgArrangementRow{
					chgInOrder(
						chgArr(0, 0, 1, hm(7, 0), hm(8, 30), chgRes),
						chgArr(0, 1, 2, hm(8, 0), hm(9, 0), chgRes),
						chgArr(1, 2, 1, hm(8, 0), hm(9, 0), chgRes),
					),
					chgInOrder(
						chgArr(0, 0, 1, hm(6, 0), hm(9, 0), chgRes),
						chgArr(0, 1, 2, hm(7, 0), hm(8, 0), chgRes),
						chgArr(0, 2, 1, hm(9, 30), hm(10, 0), chgRes),
					),
				}, chgScanSpec{0, 0, []uint32{0, 1, 2}}, chgScanSpec{1, 1, []uint32{2}}),
			want: `
scan 0 partial conflict=confirmed events=1 machines=1 unknown=1
  covered 1 2
  event 0->1 seq=1 conflict
  conflict 0->1
  consulted 0 1 2
scan 1 partial conflict=confirmed events=1 machines=1 unknown=1
  covered 2
  event 1->2 seq=2 conflict
  conflict 0->1
  consulted 0 1 2`,
		},
		{
			// a(0) T1、missing(1) 缺工种、c(2) T2：缺工种是屏障，自己与下一道都未知；空来源是已知的 0 次。
			name: "缺工种是屏障，空来源是已知零次",
			req: chgRequest(1, 3, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, 1, hm(8, 0), hm(9, 0), chgRes),
					chgArr(0, 1, chgNoType, hm(9, 0), hm(10, 0), chgRes),
					chgArr(0, 2, 2, hm(10, 0), hm(11, 0), chgRes),
				),
				nil,
			}, chgScanSpec{0, 0, []uint32{0, 1, 2}}, chgScanSpec{1, 0, nil}),
			want: `
scan 0 partial conflict=excluded events=0 machines=0 unknown=2
  covered 0 1 2
  gap 1 type
  consulted 0 1 2
scan 1 complete conflict=excluded events=0 machines=0 unknown=0`,
		},
		{
			// n(0) 06-07；a(1) 与 b(2) 各三段报工互相重叠：三条冲突，未知工作按永久工序数是 2。
			name: "未知工作按永久工序计而不是按冲突段计",
			req: chgRequest(1, 3, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(6, 0), hm(7, 0), chgRes),
				chgArr(0, 1, 2, hm(8, 0), hm(9, 0), chgAct),
				chgArr(0, 1, 2, hm(9, 30), hm(10, 30), chgAct),
				chgArr(0, 1, 2, hm(11, 0), hm(12, 0), chgAct),
				chgArr(0, 2, 3, hm(8, 30), hm(9, 15), chgAct),
				chgArr(0, 2, 3, hm(10, 0), hm(10, 45), chgAct),
				chgArr(0, 2, 3, hm(11, 30), hm(12, 30), chgAct),
			)}, chgScanSpec{0, 0, []uint32{0, 1, 2}}),
			want: `
scan 0 partial conflict=confirmed events=6 machines=1 unknown=2 row_actuals
  covered 0 1 2
  event 0->1 seq=1 conflict
  event 1->4 seq=2 conflict
  event 4->2 seq=3 conflict
  event 2->5 seq=4 conflict
  event 5->3 seq=5 conflict
  event 3->6 seq=6 conflict
  conflict 1->4
  conflict 2->5
  conflict 3->6
  consulted 0 1 2 3 4 5 6`,
		},
		{
			// r(0) T1、p(1) 缺工种、s(2) T2，范围 {0,2}：范围外受影响的前驱让范围内的后继未知，自己不算成员。
			name: "范围外受影响的前驱让后继未知",
			req: chgRequest(1, 3, []wire.WindowInputRow{day}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(7, 0), hm(8, 0), chgRes),
				chgArr(0, 1, chgNoType, hm(8, 0), hm(9, 0), chgRes),
				chgArr(0, 2, 2, hm(9, 0), hm(10, 0), chgRes),
			)}, chgScanSpec{0, 0, []uint32{0, 2}}),
			want: `
scan 0 partial conflict=excluded events=0 machines=0 unknown=1
  covered 0 2
  gap 1 type
  consulted 0 1 2`,
		},
		{
			// 历史背景 done(5) 05-06 在 a(0) 前；c(2) 两段报工；d(3) 缺工种；unplaced(6) 12-13 无设备；范围不含 e(4)。
			// 同一来源跨六个窗口各扫一次，范围是保存行的工序（不含历史背景的工序 5）：无设备安排只阻断终点晚于 12:00 的窗口；
			// 窗口 06-07 的成员 a 的前驱是历史背景。
			name: "一个来源跨六个窗口",
			req: chgRequest(1, 7, []wire.WindowInputRow{
				chgWindow(hm(0, 0), hm(23, 0)), chgWindow(hm(6, 0), hm(7, 0)), chgWindow(hm(7, 0), hm(10, 0)),
				chgWindow(hm(9, 30), hm(10, 30)), chgWindow(hm(11, 0), hm(12, 0)), chgWindow(hm(12, 0), hm(14, 0)),
			}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(6, 0), hm(7, 0), chgRes),
				chgArr(0, 1, 2, hm(8, 0), hm(9, 0), chgRes),
				chgArr(0, 2, 1, hm(9, 0), hm(10, 0), chgAct),
				chgArr(0, 2, 1, hm(10, 15), hm(11, 0), chgAct),
				chgArr(0, 3, chgNoType, hm(11, 0), hm(11, 30), chgRes),
				chgArr(0, 4, 2, hm(11, 30), hm(12, 30), chgRes),
				chgArr(chgNoMachine, 6, 1, hm(12, 0), hm(13, 0), chgRes),
				chgArr(0, 5, 3, hm(5, 0), hm(6, 0), chgBg),
			)}, chgScanSpec{0, 0, []uint32{0, 1, 2, 3, 6}}, chgScanSpec{0, 1, []uint32{0, 1, 2, 3, 6}},
				chgScanSpec{0, 2, []uint32{0, 1, 2, 3, 6}}, chgScanSpec{0, 3, []uint32{0, 1, 2, 3, 6}},
				chgScanSpec{0, 4, []uint32{0, 1, 2, 3, 6}}, chgScanSpec{0, 5, []uint32{0, 1, 2, 3, 6}}),
			want: `
scan 0 partial conflict=unknown events=0 machines=0 unknown=5 row_actuals background
  covered 0 1 2 3 6
  gap 4 type
  gap 6 machine
  consulted 0 1 2 3 4 6 7
scan 1 complete conflict=excluded events=1 machines=1 unknown=0 background
  covered 0
  event 7->0 seq=1
  consulted 0 7
scan 2 complete conflict=excluded events=2 machines=1 unknown=0 row_actuals
  covered 1 2
  event 0->1 seq=2
  event 1->2 seq=3
  consulted 0 1 2
scan 3 complete conflict=excluded events=0 machines=0 unknown=0 row_actuals
  covered 2
  consulted 2 3
scan 4 partial conflict=excluded events=0 machines=0 unknown=1 row_actuals
  covered 3
  gap 4 type
  consulted 3 4
scan 5 partial conflict=unknown events=0 machines=0 unknown=1
  covered 6
  gap 6 machine
  consulted 6`,
		},
	}
	for _, c := range cases {
		if got := chgOutcome(c.req); strings.TrimSpace(got) != strings.TrimSpace(c.want) {
			t.Errorf("%s:\n得到:\n%s\n期望:\n%s", c.name, got, strings.TrimSpace(c.want))
		}
	}
}

// TestChgGoldenEdges 钉死对拍器不覆盖的并列形态与窗口端点：路径相关的同终点冲突对端、同起止由排序名次定序、
// 同工序同终点的 leader 更替、窗口两端 ±1µs、整条序列、只有无设备安排、缺口去重与发生切换的设备数。
func TestChgGoldenEdges(t *testing.T) {
	w0, w1 := hm(8, 0), hm(10, 0)
	cases := []goldenCase{
		{
			// A(0) 0-10、X(1) 1-10、B(2) 2-10、A'(0) 3-10、X'(1) 9-12（分钟）：B 曾被挤出 leaders，A' 以同终点重入，
			// 于是 X' 的对端是 A'（下标 3）而不是更早的 B。
			name: "三道以上工序同终点时冲突对端随扫描路径而定",
			req: chgRequest(1, 3, nil, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(8, 0), hm(8, 10), chgRes),
				chgArr(0, 1, 2, hm(8, 1), hm(8, 10), chgRes),
				chgArr(0, 2, 3, hm(8, 2), hm(8, 10), chgRes),
				chgArr(0, 0, 1, hm(8, 3), hm(8, 10), chgRes),
				chgArr(0, 1, 2, hm(8, 9), hm(8, 12), chgRes),
			)}, chgScanSpec{0, -1, []uint32{0, 1, 2}}),
			want: `
scan 0 partial conflict=confirmed events=4 machines=1 unknown=3
  covered 0 1 2
  event 0->1 seq=1 conflict
  event 1->2 seq=2 conflict
  event 2->3 seq=3 conflict
  event 3->4 seq=4 conflict
  conflict 0->1
  conflict 0->2
  conflict 1->3
  conflict 3->4
  consulted 0 1 2 3 4`,
		},
		{
			// Z(2) 07-08 之后 P(0) 与 Q(1) 同为 08-09：输入序 P 在前，排序名次让 Q 先。
			name: "同起止的安排按来源内排序名次定序",
			req: chgRequest(1, 3, nil, [][]wire.ChgArrangementRow{{
				{StartUs: hm(8, 0), EndUs: hm(9, 0), SortRank: 2, OperationIdx: 0, HasMachine: true, HasType: true, TypeIdx: 1},
				{StartUs: hm(8, 0), EndUs: hm(9, 0), SortRank: 1, OperationIdx: 1, HasMachine: true, HasType: true, TypeIdx: 2},
				{StartUs: hm(7, 0), EndUs: hm(8, 0), SortRank: 0, OperationIdx: 2, HasMachine: true, HasType: true, TypeIdx: 1},
			}}, chgScanSpec{0, -1, []uint32{0, 1, 2}}),
			want: `
scan 0 partial conflict=confirmed events=2 machines=1 unknown=2
  covered 0 1 2
  event 2->1 seq=1 conflict
  event 1->0 seq=2 conflict
  conflict 1->0
  consulted 0 1 2`,
		},
		{
			// X1(0) 0-10 与 X2(0) 5-10 同工序同终点，Y(1) 8-12：后到的 X2 接替 leader，冲突对端是 X2。
			name: "同工序同终点时后到者接替冲突对端",
			req: chgRequest(1, 2, nil, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(8, 0), hm(8, 10), chgRes),
				chgArr(0, 0, 1, hm(8, 5), hm(8, 10), chgRes),
				chgArr(0, 1, 2, hm(8, 8), hm(8, 12), chgRes),
			)}, chgScanSpec{0, -1, []uint32{0, 1}}),
			want: `
scan 0 partial conflict=confirmed events=1 machines=1 unknown=2
  covered 0 1
  event 1->2 seq=2 conflict
  conflict 1->2
  consulted 0 1 2`,
		},
		{
			// 窗口 [08:00, 10:00)：起点恰在窗口起点的 b(1) 与早 1µs 结束于窗口终点前的 c(2) 是成员，起点恰在终点的 d(3) 不是；
			// 来源 0 的无设备 u(4) 起点恰在终点不阻断；来源 1 的无设备 u(4) 早 1µs 阻断且计入成员工序，v(5) 早于窗口起点 1µs 阻断但不计入。
			name: "窗口两端的成员与无设备阻断按半开区间取",
			req: chgRequest(1, 6, []wire.WindowInputRow{chgWindow(w0, w1)}, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, 1, w0-hourUs, w0, chgRes),
					chgArr(0, 1, 2, w0, w0+hourUs, chgRes),
					chgArr(0, 2, 1, w1-1, w1+hourUs, chgRes),
					chgArr(0, 3, 2, w1+hourUs, w1+2*hourUs, chgRes),
					chgArr(chgNoMachine, 4, 1, w1, w1+hourUs, chgRes),
				),
				chgInOrder(
					chgArr(0, 0, 1, w0-hourUs, w0, chgRes),
					chgArr(0, 1, 2, w0, w0+hourUs, chgRes),
					chgArr(chgNoMachine, 4, 1, w1-1, w1+hourUs, chgRes),
					chgArr(chgNoMachine, 5, 1, w0-1, w0+hourUs, chgRes),
				),
			}, chgScanSpec{0, 0, []uint32{0, 1, 2, 3, 4, 5}}, chgScanSpec{1, 0, []uint32{0, 1, 2, 3, 4, 5}}),
			want: `
scan 0 complete conflict=excluded events=2 machines=1 unknown=0
  covered 1 2
  event 0->1 seq=1
  event 1->2 seq=2
  consulted 0 1 2
scan 1 partial conflict=unknown events=0 machines=0 unknown=2
  covered 1 4
  gap 2 machine
  gap 3 machine
  consulted 0 1 2 3`,
		},
		{
			// 整条序列读到窗口之外的安排；同一来源在全天窗口里只读当天。
			name: "不带窗口的扫描读整条序列",
			req: chgRequest(1, 3, []wire.WindowInputRow{chgWindow(hm(0, 0), hm(24, 0))}, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(0, 0, 1, hm(-30, 0), hm(-29, 0), chgRes),
				chgArr(0, 1, 2, hm(8, 0), hm(9, 0), chgRes),
				chgArr(0, 2, 1, hm(50, 0), hm(51, 0), chgRes),
			)}, chgScanSpec{0, -1, []uint32{0, 1, 2}}, chgScanSpec{0, 0, []uint32{0, 1, 2}}),
			want: `
scan 0 complete conflict=excluded events=2 machines=1 unknown=0
  covered 0 1 2
  event 0->1 seq=1
  event 1->2 seq=2
  consulted 0 1 2
scan 1 complete conflict=excluded events=1 machines=1 unknown=0
  covered 1
  event 0->1 seq=1
  consulted 0 1`,
		},
		{
			name: "只有无设备安排的来源不可用",
			req: chgRequest(1, 1, nil, [][]wire.ChgArrangementRow{chgInOrder(
				chgArr(chgNoMachine, 0, 1, hm(8, 0), hm(9, 0), chgRes),
			)}, chgScanSpec{0, -1, []uint32{0}}),
			want: `
scan 0 unavailable conflict=unknown events=0 machines=0 unknown=1
  covered 0
  gap 0 machine
  consulted 0`,
		},
		{
			// 工序 0 在设备 0 上两段都缺工种只出一条缺口；它的无设备安排是另一条。设备 1 有成员但没有切换。
			name: "缺口按设备与工序去重，发生切换的设备只数有事件的",
			req: chgRequest(2, 4, nil, [][]wire.ChgArrangementRow{
				chgInOrder(
					chgArr(0, 0, chgNoType, hm(8, 0), hm(9, 0), chgRes),
					chgArr(0, 0, chgNoType, hm(9, 0), hm(10, 0), chgRes),
					chgArr(chgNoMachine, 0, chgNoType, hm(11, 0), hm(12, 0), chgRes),
				),
				chgInOrder(
					chgArr(0, 1, 1, hm(8, 0), hm(9, 0), chgRes),
					chgArr(0, 2, 2, hm(9, 0), hm(10, 0), chgRes),
					chgArr(1, 3, 1, hm(8, 0), hm(9, 0), chgRes),
					chgArr(1, 3, 1, hm(9, 0), hm(10, 0), chgRes),
				),
			}, chgScanSpec{0, -1, []uint32{0}}, chgScanSpec{1, -1, []uint32{1, 2, 3}}),
			want: `
scan 0 partial conflict=unknown events=0 machines=0 unknown=1
  covered 0
  gap 0 type
  gap 2 machine type
  consulted 0 1 2
scan 1 complete conflict=excluded events=1 machines=1 unknown=0
  covered 1 2 3
  event 0->1 seq=1
  consulted 0 1 2 3`,
		},
	}
	for _, c := range cases {
		if got := chgOutcome(c.req); strings.TrimSpace(got) != strings.TrimSpace(c.want) {
			t.Errorf("%s:\n得到:\n%s\n期望:\n%s", c.name, got, strings.TrimSpace(c.want))
		}
	}
}

// TestChgAdmissionPairs 每个拒绝码一对用例：恰好越界的被拒，退回一步的放行；出错行下标是全表下标。
func TestChgAdmissionPairs(t *testing.T) {
	base := func() wire.ProjectRequest {
		return chgRequest(2, 3, []wire.WindowInputRow{chgWindow(hm(8, 0), hm(10, 0))}, [][]wire.ChgArrangementRow{
			chgInOrder(chgArr(0, 0, 1, hm(8, 0), hm(9, 0), chgRes)),
			chgInOrder(
				chgArr(1, 1, 2, hm(8, 0), hm(9, 0), chgAct),
				chgArr(chgNoMachine, 2, chgNoType, hm(9, 0), hm(10, 0), chgBg),
			),
		}, chgScanSpec{0, 0, []uint32{0}}, chgScanSpec{1, -1, []uint32{0, 1, 2}})
	}
	cases := []struct {
		name string
		edit func(*wire.ProjectRequest)
		want string
	}{
		{"基准放行", func(r *wire.ProjectRequest) {}, "ok"},
		{"来源计数之和多一条", func(r *wire.ProjectRequest) { r.ChgSources[1].ArrangementCount = 3 }, "reject malformed_body subject=0"},
		{"来源计数之和少一条", func(r *wire.ProjectRequest) { r.ChgSources[1].ArrangementCount = 1 }, "reject malformed_body subject=0"},
		{"范围计数之和多一条", func(r *wire.ProjectRequest) { r.ChgScans[1].ScopeCount = 4 }, "reject malformed_body subject=0"},
		{"范围计数之和少一条", func(r *wire.ProjectRequest) { r.ChgScans[1].ScopeCount = 2 }, "reject malformed_body subject=0"},
		{"安排零时长", func(r *wire.ProjectRequest) { r.ChgArrangements[2].EndUs = r.ChgArrangements[2].StartUs }, "reject invalid_chg_arrangement subject=2"},
		{"安排 1µs", func(r *wire.ProjectRequest) { r.ChgArrangements[2].EndUs = r.ChgArrangements[2].StartUs + 1 }, "ok"},
		{"工序下标等于目录长度", func(r *wire.ProjectRequest) { r.ChgArrangements[2].OperationIdx = 3 }, "reject invalid_chg_arrangement subject=2"},
		{"设备下标等于设备数", func(r *wire.ProjectRequest) { r.ChgArrangements[1].MachineIdx = 2 }, "reject invalid_chg_arrangement subject=1"},
		{"无设备却带设备下标", func(r *wire.ProjectRequest) { r.ChgArrangements[2].MachineIdx = 1 }, "reject invalid_chg_arrangement subject=2"},
		{"缺工种却带工种下标", func(r *wire.ProjectRequest) { r.ChgArrangements[2].TypeIdx = 1 }, "reject invalid_chg_arrangement subject=2"},
		{"工种下标只比相等不设上界", func(r *wire.ProjectRequest) { r.ChgArrangements[1].TypeIdx = 1 << 30 }, "ok"},
		{"未知安排种类", func(r *wire.ProjectRequest) { r.ChgArrangements[2].Kind = chgBg + 1 }, "reject invalid_chg_arrangement subject=2"},
		{"排序名次等于来源条数", func(r *wire.ProjectRequest) { r.ChgArrangements[2].SortRank = 2 }, "reject invalid_chg_arrangement subject=2"},
		{"排序名次重复", func(r *wire.ProjectRequest) { r.ChgArrangements[2].SortRank = 0 }, "reject invalid_chg_arrangement subject=2"},
		{"排序名次互换", func(r *wire.ProjectRequest) {
			r.ChgArrangements[1].SortRank, r.ChgArrangements[2].SortRank = 1, 0
		}, "ok"},
		{"扫描来源等于来源数", func(r *wire.ProjectRequest) { r.ChgScans[1].SourceIdx = 2 }, "reject invalid_chg_scan subject=1"},
		{"不带窗口却带窗口下标", func(r *wire.ProjectRequest) { r.ChgScans[1].WindowIdx = 1 }, "reject invalid_chg_scan subject=1"},
		{"窗口下标等于窗口数", func(r *wire.ProjectRequest) { r.ChgScans[1].HasWindow, r.ChgScans[1].WindowIdx = true, 1 }, "reject invalid_chg_scan subject=1"},
		{"窗口下标在表内", func(r *wire.ProjectRequest) { r.ChgScans[1].HasWindow = true }, "ok"},
		{"范围工序等于目录长度", func(r *wire.ProjectRequest) { r.ChgScopeOperations[3].OperationIdx = 3 }, "reject invalid_chg_scope_operation subject=3"},
		{"范围工序重复", func(r *wire.ProjectRequest) { r.ChgScopeOperations[2].OperationIdx = 0 }, "reject invalid_chg_scope_operation subject=2"},
		{"范围工序降序", func(r *wire.ProjectRequest) {
			r.ChgScopeOperations[2].OperationIdx, r.ChgScopeOperations[3].OperationIdx = 2, 1
		}, "reject invalid_chg_scope_operation subject=3"},
		{"不同扫描的范围各自升序", func(r *wire.ProjectRequest) { r.ChgScopeOperations[0].OperationIdx = 2 }, "ok"},
	}
	for _, c := range cases {
		req := base()
		c.edit(&req)
		got := strings.TrimSpace(chgOutcome(req))
		if c.want == "ok" {
			if strings.HasPrefix(got, "reject") {
				t.Errorf("%s: 应放行，得到 %s", c.name, got)
			}
			continue
		}
		if got != c.want {
			t.Errorf("%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}
