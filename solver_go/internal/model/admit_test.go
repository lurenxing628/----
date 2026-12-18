package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

func TestAdmitEvalAcceptsEveryModeFrame(t *testing.T) {
	frames := []struct {
		name string
		req  wire.EvalRequest
	}{
		{"ValidateOnly", validateFrame()},
		{"RebaseReplay", replayFrame()},
		{"CascadeDrag", cascadeFrame()},
		{"空表", calendarFrame(wire.EvalModeCascadeDrag, nil, nil)},
	}
	for _, f := range frames {
		t.Run(f.name, func(t *testing.T) {
			if _, rejection, ok := AdmitEval(f.req); !ok {
				t.Fatalf("合法请求被拒：%+v", rejection)
			}
		})
	}
}

// validateOnlyTables 逐张给出只属 ValidateOnly 的表在其他模式下塞进一行的写法。
var validateOnlyTables = []struct {
	name string
	fill func(req *wire.EvalRequest)
}{
	{"Downtimes", func(req *wire.EvalRequest) {
		req.Downtimes = []wire.DowntimeInputRow{{StartUs: at(monday, 9), EndUs: at(monday, 10)}}
	}},
	{"QualMachineTypes", func(req *wire.EvalRequest) { req.QualMachineTypes = []wire.RcMachineTypeInputRow{{}} }},
	{"QualAuthorizations", func(req *wire.EvalRequest) { req.QualAuthorizations = []wire.RcAuthorizationInputRow{{}} }},
	{"QualOperators", func(req *wire.EvalRequest) { req.QualOperators = make([]wire.RcOperatorInputRow, req.OperatorCount) }},
	{"QualSkills", func(req *wire.EvalRequest) { req.QualSkills = []wire.RcSkillInputRow{{}} }},
	{"QualQueries", func(req *wire.EvalRequest) { req.QualQueries = []wire.EvalQualQueryRow{{Kind: wire.QualExternal}} }},
	{"DurQueries", func(req *wire.EvalRequest) {
		req.DurQueries = []wire.EvalDurQueryRow{{Subject: wire.DurSubjectExternal}}
	}},
	{"DowntimeQueries", func(req *wire.EvalRequest) {
		req.DowntimeQueries = []wire.EvalDowntimeQueryRow{{StartUs: 1, EndUs: 2}}
	}},
}

func TestAdmitEvalRejectsValidateOnlyTablesInOtherModes(t *testing.T) {
	for _, base := range []struct {
		name string
		req  func() wire.EvalRequest
	}{{"RebaseReplay", replayFrame}, {"CascadeDrag", cascadeFrame}} {
		for _, table := range validateOnlyTables {
			t.Run(base.name+"/"+table.name, func(t *testing.T) {
				req := base.req()
				table.fill(&req)
				expectRejection(t, req, wire.RejectInvalidMode, 0)
			})
		}
	}
}

func TestAdmitEvalRequiresOneQualOperatorRowPerOperator(t *testing.T) {
	short := validateFrame()
	short.QualOperators = short.QualOperators[:catalogP-1]
	expectRejection(t, short, wire.RejectInvalidEvalQualOperators, 0)
	long := validateFrame()
	long.QualOperators = append(long.QualOperators, wire.RcOperatorInputRow{})
	expectRejection(t, long, wire.RejectInvalidEvalQualOperators, 0)
}

func TestAdmitEvalPassesCalendarRejection(t *testing.T) {
	req := validateFrame()
	req.Downtimes[1].MachineIdx = catalogM
	expectRejection(t, req, wire.RejectInvalidDowntimeRow, 1)
}

// 每条用例从合法帧出发只改坏第 1 行（第 0 行保持合法），拒绝码与 SubjectIdx 都要对上。
func TestAdmitEvalRejectsRows(t *testing.T) {
	cases := []struct {
		name  string
		frame func() wire.EvalRequest
		spoil func(req *wire.EvalRequest)
		code  wire.RejectCode
	}{
		{"机台工种机台越界", validateFrame, func(r *wire.EvalRequest) { r.QualMachineTypes[1].MachineIdx = catalogM }, wire.RejectInvalidRcMachineType},
		{"机台工种重复", validateFrame, func(r *wire.EvalRequest) { r.QualMachineTypes[1] = r.QualMachineTypes[0] }, wire.RejectInvalidRcMachineType},
		{"机台工种逆序", validateFrame, func(r *wire.EvalRequest) {
			r.QualMachineTypes[1] = wire.RcMachineTypeInputRow{MachineIdx: 0, WorkTypeIdx: 4}
		}, wire.RejectInvalidRcMachineType},
		{"授权人员越界", validateFrame, func(r *wire.EvalRequest) { r.QualAuthorizations[1].OperatorIdx = catalogP }, wire.RejectInvalidRcAuthorization},
		{"授权机台越界", validateFrame, func(r *wire.EvalRequest) { r.QualAuthorizations[1].MachineIdx = catalogM }, wire.RejectInvalidRcAuthorization},
		{"授权重复", validateFrame, func(r *wire.EvalRequest) { r.QualAuthorizations[1] = r.QualAuthorizations[0] }, wire.RejectInvalidRcAuthorization},
		{"授权逆序", validateFrame, func(r *wire.EvalRequest) {
			r.QualAuthorizations[1] = wire.RcAuthorizationInputRow{OperatorIdx: 0, MachineIdx: 0}
		}, wire.RejectInvalidRcAuthorization},
		{"技能人员越界", validateFrame, func(r *wire.EvalRequest) { r.QualSkills[1].OperatorIdx = catalogP }, wire.RejectInvalidRcSkill},
		{"技能重复", validateFrame, func(r *wire.EvalRequest) { r.QualSkills[1] = r.QualSkills[0] }, wire.RejectInvalidRcSkill},
		{"技能逆序", validateFrame, func(r *wire.EvalRequest) {
			r.QualSkills[1] = wire.RcSkillInputRow{OperatorIdx: 0, WorkTypeIdx: 4}
		}, wire.RejectInvalidRcSkill},
		{"资质查询机台越界", validateFrame, func(r *wire.EvalRequest) {
			r.QualQueries[1] = wire.EvalQualQueryRow{HasMachine: true, MachineIdx: catalogM}
		}, wire.RejectInvalidEvalQualQuery},
		{"资质查询无机台却带下标", validateFrame, func(r *wire.EvalRequest) { r.QualQueries[1].MachineIdx = 1 }, wire.RejectInvalidEvalQualQuery},
		{"资质查询人员越界", validateFrame, func(r *wire.EvalRequest) {
			r.QualQueries[1] = wire.EvalQualQueryRow{HasOperator: true, OperatorIdx: catalogP}
		}, wire.RejectInvalidEvalQualQuery},
		{"资质查询无人员却带下标", validateFrame, func(r *wire.EvalRequest) { r.QualQueries[1].OperatorIdx = 1 }, wire.RejectInvalidEvalQualQuery},
		{"资质查询无工种却带下标", validateFrame, func(r *wire.EvalRequest) { r.QualQueries[1].WorkTypeIdx = 1 }, wire.RejectInvalidEvalQualQuery},
		{"外协工时带人员", validateFrame, func(r *wire.EvalRequest) {
			r.DurQueries[1] = wire.EvalDurQueryRow{Subject: wire.DurSubjectExternal, OperatorIdx: 1}
		}, wire.RejectInvalidEvalDurQuery},
		{"全局工时带人员", validateFrame, func(r *wire.EvalRequest) {
			r.DurQueries[1] = wire.EvalDurQueryRow{Subject: wire.DurSubjectGlobal, OperatorIdx: 1}
		}, wire.RejectInvalidEvalDurQuery},
		{"自制工时人员越界", validateFrame, func(r *wire.EvalRequest) { r.DurQueries[1].OperatorIdx = catalogP }, wire.RejectInvalidEvalDurQuery},
		{"停机查询机台越界", validateFrame, func(r *wire.EvalRequest) { r.DowntimeQueries[1].MachineIdx = catalogM }, wire.RejectInvalidEvalDowntimeQuery},
		{"停机查询零长", validateFrame, func(r *wire.EvalRequest) { r.DowntimeQueries[1].EndUs = r.DowntimeQueries[1].StartUs }, wire.RejectInvalidEvalDowntimeQuery},
		{"停机查询倒置", validateFrame, func(r *wire.EvalRequest) { r.DowntimeQueries[1].EndUs = 0 }, wire.RejectInvalidEvalDowntimeQuery},
		{"占用段机台越界", validateFrame, func(r *wire.EvalRequest) {
			r.OccIntervals[1] = wire.EvalOccIntervalRow{HasMachine: true, MachineIdx: catalogM}
		}, wire.RejectInvalidEvalOccInterval},
		{"占用段无机台却带下标", validateFrame, func(r *wire.EvalRequest) { r.OccIntervals[1].MachineIdx = 1 }, wire.RejectInvalidEvalOccInterval},
		{"占用段人员越界", validateFrame, func(r *wire.EvalRequest) {
			r.OccIntervals[1] = wire.EvalOccIntervalRow{HasOperator: true, OperatorIdx: catalogP}
		}, wire.RejectInvalidEvalOccInterval},
		{"占用段无人员却带下标", validateFrame, func(r *wire.EvalRequest) { r.OccIntervals[1].OperatorIdx = 1 }, wire.RejectInvalidEvalOccInterval},
		{"持有者两种资源", validateFrame, func(r *wire.EvalRequest) {
			r.OccHolders[1] = wire.EvalOccHolderRow{HasMachine: true, HasOperator: true}
		}, wire.RejectInvalidEvalOccHolder},
		{"持有者没有资源", validateFrame, func(r *wire.EvalRequest) { r.OccHolders[1] = wire.EvalOccHolderRow{} }, wire.RejectInvalidEvalOccHolder},
		{"持有者机台越界", validateFrame, func(r *wire.EvalRequest) {
			r.OccHolders[1] = wire.EvalOccHolderRow{HasMachine: true, MachineIdx: catalogM}
		}, wire.RejectInvalidEvalOccHolder},
		{"持有者人员越界", validateFrame, func(r *wire.EvalRequest) { r.OccHolders[1].OperatorIdx = catalogP }, wire.RejectInvalidEvalOccHolder},
		{"持有者机台却带人员下标", validateFrame, func(r *wire.EvalRequest) {
			r.OccHolders[1] = wire.EvalOccHolderRow{HasMachine: true, OperatorIdx: 1}
		}, wire.RejectInvalidEvalOccHolder},
		{"释放核对机台越界", validateFrame, func(r *wire.EvalRequest) {
			r.OccChecks[1] = wire.EvalOccCheckRow{HasMachine: true, MachineIdx: catalogM}
		}, wire.RejectInvalidEvalOccCheck},
		{"释放核对人员越界", validateFrame, func(r *wire.EvalRequest) { r.OccChecks[1].OperatorIdx = catalogP }, wire.RejectInvalidEvalOccCheck},
		{"采用段人员越界", validateFrame, func(r *wire.EvalRequest) {
			r.AdoptSegments[1] = wire.EvalAdoptSegmentRow{HasOperator: true, OperatorIdx: catalogP}
		}, wire.RejectInvalidEvalAdoptSegment},
		{"采用段机台越界", validateFrame, func(r *wire.EvalRequest) { r.AdoptSegments[1].MachineIdx = catalogM }, wire.RejectInvalidEvalAdoptSegment},
		{"采用段无人员却带下标", validateFrame, func(r *wire.EvalRequest) { r.AdoptSegments[1].OperatorIdx = 1 }, wire.RejectInvalidEvalAdoptSegment},
		{"外协调整带人员", replayFrame, func(r *wire.EvalRequest) { r.Adjustments[1] = wire.EvalAdjustmentRow{External: true, OperatorIdx: 1} }, wire.RejectInvalidEvalAdjustment},
		{"自制调整人员越界", replayFrame, func(r *wire.EvalRequest) { r.Adjustments[1].OperatorIdx = catalogP }, wire.RejectInvalidEvalAdjustment},
		{"被拒顺延行带人员", cascadeFrame, func(r *wire.EvalRequest) { r.CascadeRows[1] = wire.EvalCascadeRow{Blocked: true, OperatorIdx: 1} }, wire.RejectInvalidEvalCascadeRow},
		{"外协顺延行带人员", cascadeFrame, func(r *wire.EvalRequest) { r.CascadeRows[1].OperatorIdx = 1 }, wire.RejectInvalidEvalCascadeRow},
		{"自制顺延行人员越界", cascadeFrame, func(r *wire.EvalRequest) {
			r.CascadeRows[1] = wire.EvalCascadeRow{OperatorIdx: catalogP}
		}, wire.RejectInvalidEvalCascadeRow},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			req := c.frame()
			c.spoil(&req)
			expectRejection(t, req, c.code, 1)
		})
	}
}

func expectRejection(t *testing.T, req wire.EvalRequest, code wire.RejectCode, idx uint32) {
	t.Helper()
	_, rejection, ok := AdmitEval(req)
	if ok {
		t.Fatalf("应拒绝 %v（行 %d），却通过了", code, idx)
	}
	if want := (wire.AdmissionRejection{Code: code, SubjectIdx: idx}); rejection != want {
		t.Fatalf("拒绝 %+v，期望 %+v", rejection, want)
	}
}
