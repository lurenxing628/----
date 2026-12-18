package project

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// rcAdmitFrame 是行约束准入基准：rcFrame 加一台缺失机台（m3）与一名缺失人员（o4），一行合格的计划行。
func rcAdmitFrame() *occTestFrame {
	f := rcFrame()
	f.req.MachineCount, f.req.OperatorCount = 4, 5
	f.req.CalMachines = append(f.req.CalMachines, wire.CalMachineRow{State: wire.CalResourceMissing})
	f.req.CalOperators = append(f.req.CalOperators, wire.CalOperatorRow{State: wire.CalResourceMissing})
	f.req.RcMachines = append(f.req.RcMachines, wire.RcMachineInputRow{})
	f.req.RcOperators = append(f.req.RcOperators, wire.RcOperatorInputRow{})
	f.rcRow(rcCase{lo: occAt(0, 480), hi: occAt(0, 540), machine: rcM0, operator: rcO0, workType: rcW0}, 0)
	return f
}

// TestRowConstraintsAdmissionBoundaries 行约束准入的成对边界。
func TestRowConstraintsAdmissionBoundaries(t *testing.T) {
	runOccAdmitCases(t, rcAdmitFrame, []occAdmitCase{
		{"窗口下标越界", func(f *occTestFrame) { f.req.RcWindowIdx = 1 }, "invalid_rc_window@0"},
		{"窗口下标在界内", func(f *occTestFrame) { f.req.RcWindowIdx = f.window(occAt(0, 0), occAt(1, 0)) }, "ok"},
		{"机台侧表少一行", func(f *occTestFrame) { f.req.RcMachines = f.req.RcMachines[:3] }, "malformed_body@0"},
		{"人员侧表少一行", func(f *occTestFrame) { f.req.RcOperators = f.req.RcOperators[:4] }, "malformed_body@0"},
		{"行的安排下标越界", func(f *occTestFrame) { f.req.RcRows[0].ArrangementIdx = 1 }, "invalid_rc_row@0"},
		{"工种下标等于工种数", func(f *occTestFrame) { f.req.RcRows[0].WorkTypeIdx = 3 }, "invalid_rc_row@0"},
		{"工种下标为工种数减一", func(f *occTestFrame) { f.req.RcRows[0].WorkTypeIdx = 2 }, "ok"},
		{"无工种而下标非 0", func(f *occTestFrame) { f.req.RcRows[0].HasWorkType = false; f.req.RcRows[0].WorkTypeIdx = 1 }, "invalid_rc_row@0"},
		{"无工种且下标为 0", func(f *occTestFrame) { f.req.RcRows[0].HasWorkType = false; f.req.RcRows[0].WorkTypeIdx = 0 }, "ok"},
		{"点事件恰在窗口首", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(0, 0), occAt(0, 0)
		}, "ok"},
		{"点事件在窗口首前", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(0, 0)-1, occAt(0, 0)-1
		}, "invalid_rc_row@0"},
		{"点事件在窗口末前一微秒", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0)-1, occAt(2, 0)-1
		}, "ok"},
		{"点事件恰在窗口末", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0), occAt(2, 0)
		}, "invalid_rc_row@0"},
		{"末端含点时点事件恰在窗口末", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0), occAt(2, 0)
		}, "ok"},
		{"末端含点时点事件越过窗口末", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0)+1, occAt(2, 0)+1
		}, "invalid_rc_row@0"},
		{"末端含点时正时长行起于窗口末", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0), occAt(2, 60)
		}, "invalid_rc_row@0"},
		{"末端不含点的窗口可止于视界末日次日零点", func(f *occTestFrame) { f.req.Windows[0].EndExclUs = occAt(6, 0) }, "ok"},
		{"末端含点的窗口止于视界末日次日零点", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Windows[0].EndExclUs = occAt(6, 0)
		}, "invalid_window@0"},
		{"末端含点的窗口止于视界末日最后一微秒", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Windows[0].EndExclUs = occAt(6, 0) - 1
		}, "ok"},
		{"行与窗口首相接", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(-1, 1000), occAt(0, 0)
		}, "invalid_rc_row@0"},
		{"行进窗口一微秒", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(-1, 1000), occAt(0, 0)+1
		}, "ok"},
		{"行起于窗口末", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0), occAt(2, 60)
		}, "invalid_rc_row@0"},
		{"行起于窗口末前一微秒", func(f *occTestFrame) {
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(2, 0)-1, occAt(2, 60)
		}, "ok"},
		{"机台缺失", func(f *occTestFrame) { f.req.Arrangements[0].MachineIdx = 3 }, "invalid_rc_row@0"},
		{"机台停用", func(f *occTestFrame) { f.req.Arrangements[0].MachineIdx = rcM1 }, "ok"},
		{"人员缺失", func(f *occTestFrame) { f.req.Arrangements[0].OperatorIdx = 4 }, "invalid_rc_row@0"},
		{"人员停用", func(f *occTestFrame) { f.req.Arrangements[0].OperatorIdx = rcO1 }, "ok"},
		{"无资源不看缺失", func(f *occTestFrame) {
			f.req.Arrangements[0].HasMachine, f.req.Arrangements[0].MachineIdx = false, 0
			f.req.Arrangements[0].HasOperator, f.req.Arrangements[0].OperatorIdx = false, 0
		}, "ok"},
		{"能力机台下标越界", func(f *occTestFrame) { f.req.RcMachineTypes[2].MachineIdx = 4 }, "invalid_rc_machine_type@2"},
		{"能力工种下标越界", func(f *occTestFrame) { f.req.RcMachineTypes[2].WorkTypeIdx = 3 }, "invalid_rc_machine_type@2"},
		{"能力工种为末位", func(f *occTestFrame) { f.req.RcMachineTypes[2].WorkTypeIdx = 2 }, "ok"},
		{"能力挂在无能力机台", func(f *occTestFrame) { f.req.RcMachineTypes[2].MachineIdx = rcM2 }, "invalid_rc_machine_type@2"},
		{"能力重复", func(f *occTestFrame) { f.req.RcMachineTypes[1].WorkTypeIdx = rcW0 }, "invalid_rc_machine_type@1"},
		{"能力降序", func(f *occTestFrame) {
			f.req.RcMachineTypes[0], f.req.RcMachineTypes[1] = f.req.RcMachineTypes[1], f.req.RcMachineTypes[0]
		}, "invalid_rc_machine_type@1"},
		{"授权人员下标越界", func(f *occTestFrame) { f.req.RcAuthorizations[4].OperatorIdx = 5 }, "invalid_rc_authorization@4"},
		{"授权人员为末位", func(f *occTestFrame) { f.req.RcAuthorizations[4].OperatorIdx = 4 }, "ok"},
		{"授权机台下标越界", func(f *occTestFrame) { f.req.RcAuthorizations[4].MachineIdx = 4 }, "invalid_rc_authorization@4"},
		{"授权机台为末位", func(f *occTestFrame) { f.req.RcAuthorizations[4].MachineIdx = 3 }, "ok"},
		{"授权重复", func(f *occTestFrame) { f.req.RcAuthorizations[1].MachineIdx = rcM0 }, "invalid_rc_authorization@1"},
		{"技能人员下标越界", func(f *occTestFrame) { f.req.RcSkills[1].OperatorIdx = 5 }, "invalid_rc_skill@1"},
		{"技能人员为末位", func(f *occTestFrame) { f.req.RcSkills[1].OperatorIdx = 4 }, "ok"},
		{"技能工种下标越界", func(f *occTestFrame) { f.req.RcSkills[1].WorkTypeIdx = 3 }, "invalid_rc_skill@1"},
		{"技能重复", func(f *occTestFrame) { f.req.RcSkills[1].WorkTypeIdx = rcW0 }, "invalid_rc_skill@1"},
	})
}

// TestRowConstraintsAdmissionUnread 日历未读时侧表一律为空，计划行只核安排与工种下标；末端含点也不核日历视界。
func TestRowConstraintsAdmissionUnread(t *testing.T) {
	base := func() *occTestFrame {
		f := occUnreadFrame(wire.BitRowConstraints, 1, 1)
		f.window(occAt(0, 0), occAt(1, 0))
		f.rcRow(rcCase{lo: occAt(0, 100), hi: occAt(0, 200), machine: 0, operator: 0, workType: rcNone}, 0)
		return f
	}
	runOccAdmitCases(t, base, []occAdmitCase{
		{"工种表非空", func(f *occTestFrame) { f.req.RcWorkTypes = []wire.RcWorkTypeInputRow{{}} }, "malformed_body@0"},
		{"机台侧表非空", func(f *occTestFrame) { f.req.RcMachines = []wire.RcMachineInputRow{{}} }, "malformed_body@0"},
		{"能力表非空", func(f *occTestFrame) { f.req.RcMachineTypes = []wire.RcMachineTypeInputRow{{}} }, "malformed_body@0"},
		{"授权表非空", func(f *occTestFrame) { f.req.RcAuthorizations = []wire.RcAuthorizationInputRow{{}} }, "malformed_body@0"},
		{"人员侧表非空", func(f *occTestFrame) { f.req.RcOperators = []wire.RcOperatorInputRow{{}} }, "malformed_body@0"},
		{"技能表非空", func(f *occTestFrame) { f.req.RcSkills = []wire.RcSkillInputRow{{}} }, "malformed_body@0"},
		{"有工种而工种表为空", func(f *occTestFrame) { f.req.RcRows[0].HasWorkType = true }, "invalid_rc_row@0"},
		{"末端含点不核日历视界", func(f *occTestFrame) {
			f.req.RcEndIncludesPoint = true
			f.req.Arrangements[0].StartUs, f.req.Arrangements[0].EndUs = occAt(1, 0), occAt(1, 0)
		}, "ok"},
		{"安排下标越界", func(f *occTestFrame) { f.req.RcRows[0].ArrangementIdx = 1 }, "invalid_rc_row@0"},
	})
}
