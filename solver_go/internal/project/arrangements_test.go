package project

import (
	"fmt"
	"testing"

	"aps/solver_go/internal/wire"
)

// occAdmitCase 是一条准入用例：在基准帧上改一处，期望 "ok" 或 "拒绝码@行下标"。
type occAdmitCase struct {
	name   string
	mutate func(f *occTestFrame)
	want   string
}

func (f *occTestFrame) verdict() string {
	_, rejection, ok := Run(f.req)
	if ok {
		return "ok"
	}
	return fmt.Sprintf("%s@%d", rejectNames[rejection.Code], rejection.SubjectIdx)
}

func runOccAdmitCases(t *testing.T, base func() *occTestFrame, cases []occAdmitCase) {
	t.Helper()
	if got := base().verdict(); got != "ok" {
		t.Fatalf("基准帧被拒绝 %s", got)
	}
	for _, c := range cases {
		f := base()
		c.mutate(f)
		if got := f.verdict(); got != c.want {
			t.Errorf("%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}

// 安排表基准：日历未读，两台机一个人，第 1 条安排是点事件，第 2 条有机有人。
func arrangementFrame() *occTestFrame {
	f := occUnreadFrame(wire.BitRowConstraints, 2, 1)
	f.window(occAt(0, 0), occAt(1, 0))
	f.arrangement(occAt(0, 100), occAt(0, 100), 0, rcNone, rcNone)
	f.arrangement(occAt(0, 100), occAt(0, 200), 1, 1, 0)
	return f
}

// TestArrangementAdmissionBoundaries 安排表准入的成对边界：不倒置、工序下标在安排数内、资源下标在计数内、无资源时下标为 0。
func TestArrangementAdmissionBoundaries(t *testing.T) {
	runOccAdmitCases(t, arrangementFrame, []occAdmitCase{
		{"倒置", func(f *occTestFrame) { f.req.Arrangements[1].EndUs = occAt(0, 100) - 1 }, "invalid_arrangement@1"},
		{"零长", func(f *occTestFrame) { f.req.Arrangements[1].EndUs = occAt(0, 100) }, "ok"},
		{"工序下标等于安排数", func(f *occTestFrame) { f.req.Arrangements[0].OpIdx = 2 }, "invalid_arrangement@0"},
		{"工序下标为安排数减一", func(f *occTestFrame) { f.req.Arrangements[0].OpIdx = 1 }, "ok"},
		{"机台下标等于计数", func(f *occTestFrame) { f.req.Arrangements[1].MachineIdx = 2 }, "invalid_arrangement@1"},
		{"人员下标等于计数", func(f *occTestFrame) { f.req.Arrangements[1].OperatorIdx = 1 }, "invalid_arrangement@1"},
		{"无机台而下标非 0", func(f *occTestFrame) { f.req.Arrangements[0].MachineIdx = 1 }, "invalid_arrangement@0"},
		{"无人员而下标非 0", func(f *occTestFrame) { f.req.Arrangements[0].OperatorIdx = 1 }, "invalid_arrangement@0"},
		{"占用位同样准入安排表", func(f *occTestFrame) {
			f.req.OutputMask = wire.BitPlanOccupancy
			f.req.Arrangements[1].EndUs = occAt(0, 100) - 1
		}, "invalid_arrangement@1"},
	})
}
