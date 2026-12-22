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
