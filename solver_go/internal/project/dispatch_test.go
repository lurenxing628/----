package project

import (
	"testing"

	"aps/solver_go/internal/wire"
)

// 分派骨架的准入：输出位组合规则、不属任何已置位的输入必须为零值、组合帧的窗口不倒置。各位自己的表级准入在各自的测试里。

func dispatchOutcome(req wire.ProjectRequest) string {
	_, rejection, ok := Run(req)
	if !ok {
		return rejectNames[rejection.Code]
	}
	return "ok"
}

func TestOutputMaskCombinations(t *testing.T) {
	cases := []struct {
		name string
		mask uint16
		want string
	}{
		{"已退役的利用率位", 32, "invalid_output_mask"},
		{"已退役的利用率位配日历日", wire.BitCalendarDays | 32, "invalid_output_mask"},
		{"旧位与新位混用", wire.BitDowntimeOverlap | wire.BitDeliveryVerdict, "invalid_output_mask"},
		{"甘特与新位混用", wire.BitGanttGraph | wire.BitChangeovers, "invalid_output_mask"},
		{"未知高位", wire.BitDeliveryVerdict | 512, "invalid_output_mask"},
		{"单独超期诊断缺交期位", wire.BitDelayDiagnosis, "invalid_output_mask"},
		{"超期诊断配换型缺交期位", wire.BitChangeovers | wire.BitDelayDiagnosis, "invalid_output_mask"},
		{"单独交期", wire.BitDeliveryVerdict, "ok"},
		{"单独换型", wire.BitChangeovers, "ok"},
		{"换型与交期", wire.BitChangeovers | wire.BitDeliveryVerdict, "ok"},
	}
	for _, c := range cases {
		if got := dispatchOutcome(wire.ProjectRequest{OutputMask: c.mask}); got != c.want {
			t.Errorf("%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}

func TestUnclaimedInputsMustBeEmpty(t *testing.T) {
	window := []wire.WindowInputRow{{StartUs: 0, EndExclUs: 1}}
	// 旧位帧（停机报表）里出现任一新位的输入。
	newInputs := []struct {
		name string
		set  func(*wire.ProjectRequest)
	}{
		{"日历未读标记", func(r *wire.ProjectRequest) { r.CalUnread = true }},
		{"日历视界起日", func(r *wire.ProjectRequest) { r.CalFirstDay = -1 }},
		{"日历视界止日", func(r *wire.ProjectRequest) { r.CalLastDay = 1 }},
		{"默认时段集", func(r *wire.ProjectRequest) { r.CalDefaultPeriodSet = 1 }},
		{"时段集", func(r *wire.ProjectRequest) { r.CalPeriodSets = make([]wire.CalPeriodSetRow, 1) }},
		{"时段", func(r *wire.ProjectRequest) { r.CalPeriods = make([]wire.CalPeriodRow, 1) }},
		{"全局日历行", func(r *wire.ProjectRequest) { r.CalGlobalDays = make([]wire.CalGlobalDayRow, 1) }},
		{"个人日历行", func(r *wire.ProjectRequest) { r.CalPersonalDays = make([]wire.CalPersonalDayRow, 1) }},
		{"班次档", func(r *wire.ProjectRequest) { r.CalShiftProfiles = make([]wire.CalShiftProfileRow, 1) }},
		{"轮换日", func(r *wire.ProjectRequest) { r.CalShiftDays = make([]wire.CalShiftDayRow, 1) }},
		{"日历机台", func(r *wire.ProjectRequest) { r.CalMachines = make([]wire.CalMachineRow, 1) }},
		{"日历人员", func(r *wire.ProjectRequest) { r.CalOperators = make([]wire.CalOperatorRow, 1) }},
		{"窗口", func(r *wire.ProjectRequest) { r.Windows = window }},
		{"安排", func(r *wire.ProjectRequest) { r.Arrangements = make([]wire.ArrangementInputRow, 1) }},
		{"日历日明细开关", func(r *wire.ProjectRequest) { r.CalDayNeedPieces = true }},
		{"日历日归属开关", func(r *wire.ProjectRequest) { r.CalDayNeedOwned = true }},
		{"日历日策略查询", func(r *wire.ProjectRequest) { r.CalDayPolicyQueries = make([]wire.CalDayPolicyQueryRow, 1) }},
		{"日历日投影查询", func(r *wire.ProjectRequest) { r.CalDayProjectionQueries = make([]wire.CalDayProjectionQueryRow, 1) }},
		{"行约束窗口", func(r *wire.ProjectRequest) { r.RcWindowIdx = 1 }},
		{"行约束窗口末端含点", func(r *wire.ProjectRequest) { r.RcEndIncludesPoint = true }},
		{"行约束行", func(r *wire.ProjectRequest) { r.RcRows = make([]wire.RcRowInputRow, 1) }},
		{"行约束工种", func(r *wire.ProjectRequest) { r.RcWorkTypes = make([]wire.RcWorkTypeInputRow, 1) }},
		{"行约束机台", func(r *wire.ProjectRequest) { r.RcMachines = make([]wire.RcMachineInputRow, 1) }},
		{"行约束机台工种", func(r *wire.ProjectRequest) { r.RcMachineTypes = make([]wire.RcMachineTypeInputRow, 1) }},
		{"行约束授权", func(r *wire.ProjectRequest) { r.RcAuthorizations = make([]wire.RcAuthorizationInputRow, 1) }},
		{"行约束人员", func(r *wire.ProjectRequest) { r.RcOperators = make([]wire.RcOperatorInputRow, 1) }},
		{"行约束技能", func(r *wire.ProjectRequest) { r.RcSkills = make([]wire.RcSkillInputRow, 1) }},
		{"占用来源", func(r *wire.ProjectRequest) { r.OccSources = make([]wire.OccSourceInputRow, 1) }},
		{"占用行", func(r *wire.ProjectRequest) { r.OccRows = make([]wire.OccRowInputRow, 1) }},
		{"占用主体", func(r *wire.ProjectRequest) { r.OccSubjects = make([]wire.OccSubjectInputRow, 1) }},
		{"占用查询", func(r *wire.ProjectRequest) { r.OccQueries = make([]wire.OccQueryInputRow, 1) }},
		{"换型工序数", func(r *wire.ProjectRequest) { r.ChgOperationCount = 1 }},
		{"换型来源", func(r *wire.ProjectRequest) { r.ChgSources = make([]wire.ChgSourceRow, 1) }},
		{"换型安排", func(r *wire.ProjectRequest) { r.ChgArrangements = make([]wire.ChgArrangementRow, 1) }},
		{"换型扫描", func(r *wire.ProjectRequest) { r.ChgScans = make([]wire.ChgScanRow, 1) }},
		{"换型范围工序", func(r *wire.ProjectRequest) { r.ChgScopeOperations = make([]wire.ChgScopeOperationRow, 1) }},
		{"交期查询时刻", func(r *wire.ProjectRequest) { r.DlvAsOfUs = 1 }},
		{"交期批次", func(r *wire.ProjectRequest) { r.DlvBatches = make([]wire.DlvBatchInputRow, 1) }},
		{"交期工序", func(r *wire.ProjectRequest) { r.DlvOperations = make([]wire.DlvOperationInputRow, 1) }},
		{"交期汇总组", func(r *wire.ProjectRequest) { r.DlvSummaryGroups = make([]wire.DlvSummaryGroupRow, 1) }},
		{"交期汇总成员", func(r *wire.ProjectRequest) { r.DlvSummaryMembers = make([]wire.DlvBatchRefRow, 1) }},
		{"交期配对", func(r *wire.ProjectRequest) { r.DlvPairs = make([]wire.DlvPairRow, 1) }},
		{"超期成员", func(r *wire.ProjectRequest) { r.DlvOverdueMembers = make([]wire.DlvBatchRefRow, 1) }},
		{"诊断来源", func(r *wire.ProjectRequest) { r.DelaySources = make([]wire.DelaySourceInputRow, 1) }},
		{"诊断来源成员", func(r *wire.ProjectRequest) { r.DelaySourceMembers = make([]wire.DelaySourceMemberInputRow, 1) }},
		{"诊断目标", func(r *wire.ProjectRequest) { r.DelayTargets = make([]wire.DelayTargetInputRow, 1) }},
		{"诊断节点", func(r *wire.ProjectRequest) { r.DelayNodes = make([]wire.DelayNodeInputRow, 1) }},
		{"诊断节点段", func(r *wire.ProjectRequest) { r.DelayNodeSegments = make([]wire.DelayNodeSegmentInputRow, 1) }},
		{"诊断前驱", func(r *wire.ProjectRequest) { r.DelayPredecessors = make([]wire.DelayPredecessorInputRow, 1) }},
		{"诊断门控", func(r *wire.ProjectRequest) { r.DelayGates = make([]wire.DelayGateInputRow, 1) }},
	}
	for _, c := range newInputs {
		req := summaryRequest(1, hm(0, 0), hm(24, 0), nil, nil)
		c.set(&req)
		if got := dispatchOutcome(req); got != "malformed_body" {
			t.Errorf("停机报表帧带%s: 得到 %s，期望 malformed_body", c.name, got)
		}
	}
	// 组合帧（只置交期）里出现旧位或别的新位的输入；同一字段在声明它的位下放行。
	combined := []struct {
		name string
		mask uint16
		set  func(*wire.ProjectRequest)
		want string
	}{
		{"模式", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.Mode = wire.ProjectModeTaskIntersectionScan }, "malformed_body"},
		{"命中明细开关", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.NeedHitDetails = true }, "malformed_body"},
		{"相交上限", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.MaxIntersections = 1 }, "malformed_body"},
		{"旧统计窗口起点", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.WindowStartUs = 1 }, "malformed_body"},
		{"旧统计窗口终点", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.WindowEndExclUs = 1 }, "malformed_body"},
		{"计划任务", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.Tasks = make([]wire.TaskInputRow, 1) }, "malformed_body"},
		{"停机", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.Downtimes = make([]wire.DowntimeInputRow, 1) }, "malformed_body"},
		{"甘特任务", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.GanttTasks = make([]wire.GanttTaskInputRow, 1) }, "malformed_body"},
		{"甘特前驱", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.GanttPredecessors = make([]wire.GanttPredecessorInputRow, 1) }, "malformed_body"},
		{"甘特资源段", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.GanttSegments = make([]wire.GanttSegmentInputRow, 1) }, "malformed_body"},
		{"机台数", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.MachineCount = 1 }, "malformed_body"},
		{"人员数", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.OperatorCount = 1 }, "malformed_body"},
		{"换型帧的机台数", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.MachineCount = 1 }, "ok"},
		{"换型帧的窗口", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.Windows = window }, "ok"},
		{"交期帧的查询时刻", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.DlvAsOfUs = 1 }, "ok"},
		{"交期帧带换型工序数", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) { r.ChgOperationCount = 1 }, "malformed_body"},
		{"换型帧带交期批次", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.DlvBatches = make([]wire.DlvBatchInputRow, 1) }, "malformed_body"},
		{"换型帧带日历未读标记", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.CalUnread = true }, "malformed_body"},
		{"换型帧带日历人员", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.CalOperators = make([]wire.CalOperatorRow, 1) }, "malformed_body"},
		{"换型帧带安排", wire.BitChangeovers, func(r *wire.ProjectRequest) { r.Arrangements = make([]wire.ArrangementInputRow, 1) }, "malformed_body"},
		{"甘特帧带静态人员目录", wire.BitGanttGraph, func(r *wire.ProjectRequest) {
			r.Mode = wire.ProjectModeGanttCriticalChain
			r.OperatorCount = 1
			r.CalOperators = []wire.CalOperatorRow{{State: wire.CalResourceActive, MaxMachines: 2}}
		}, "ok"},
		{"甘特帧带日历机台", wire.BitGanttGraph, func(r *wire.ProjectRequest) {
			r.Mode = wire.ProjectModeGanttCriticalChain
			r.CalMachines = make([]wire.CalMachineRow, 1)
		}, "malformed_body"},
		{"甘特帧带日历未读标记", wire.BitGanttGraph, func(r *wire.ProjectRequest) {
			r.Mode = wire.ProjectModeGanttCriticalChain
			r.CalUnread = true
		}, "malformed_body"},
		{"交期帧带诊断来源", wire.BitDeliveryVerdict, func(r *wire.ProjectRequest) {
			r.DelaySources = make([]wire.DelaySourceInputRow, 1)
		}, "malformed_body"},
		{"交期配诊断帧空窗放行", wire.BitDeliveryVerdict | wire.BitDelayDiagnosis, func(r *wire.ProjectRequest) {
			r.CalUnread = true
		}, "ok"},
		{"交期配诊断帧带窗口被拒", wire.BitDeliveryVerdict | wire.BitDelayDiagnosis, func(r *wire.ProjectRequest) {
			r.CalUnread = true
			r.Windows = window
		}, "malformed_body"},
	}
	for _, c := range combined {
		req := wire.ProjectRequest{OutputMask: c.mask}
		c.set(&req)
		if got := dispatchOutcome(req); got != c.want {
			t.Errorf("组合帧%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}

func TestCombinedWindowsMustNotInvert(t *testing.T) {
	req := wire.ProjectRequest{OutputMask: wire.BitChangeovers, Windows: []wire.WindowInputRow{
		{StartUs: hm(8, 0), EndExclUs: hm(8, 0)},
		{StartUs: hm(8, 0), EndExclUs: hm(8, 0) - 1},
	}}
	if _, rejection, ok := Run(req); ok || rejection.Code != wire.RejectInvalidWindow || rejection.SubjectIdx != 1 {
		t.Fatalf("倒置窗口应报 invalid_window subject=1，得到 ok=%v %s subject=%d", ok, rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	req.Windows = req.Windows[:1]
	if got := dispatchOutcome(req); got != "ok" {
		t.Fatalf("点窗口应放行，得到 %s", got)
	}
}
