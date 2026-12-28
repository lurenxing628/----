// Command wiregen 是 Python 宿主与 aps-solver 之间二进制帧协议的唯一事实源。
//
// 协议表只在本文件定义一次，生成五份产物：
//   - internal/wire/wire_gen.go：aps-solver 用的请求解码与响应编码；
//   - cmd/aps-solver/wire_mirror_gen_test.go：进程测试用的请求编码与响应解码；
//   - ../core/infrastructure/wire_codec.py：Python 宿主用的请求编码与响应解码；
//   - ../core/models/wire_objectives_gen.py：Python 领域层用的优化目标探索序与指标序常量；
//   - cmd/gatecheck/wire_resources_gen.go：gatecheck T1 监管的请求方向资源/日历/班次/停机/资质字段清单。
//
// 在 solver_go 目录运行 `go run ./cmd/wiregen` 重写生成物，`go run ./cmd/wiregen --check` 只核对、不一致即非零退出。
package main

import (
	"bytes"
	"flag"
	"fmt"
	"go/format"
	"hash/fnv"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"unicode"
)

type kind int

const (
	kindU8 kind = iota
	kindU16
	kindU32
	kindI32
	kindI64
	kindU64
	kindBool
	kindPad3
	kindList
)

var kindTags = map[kind]string{
	kindU8: "u8", kindU16: "u16", kindU32: "u32", kindI32: "i32", kindI64: "i64", kindU64: "u64", kindBool: "bool", kindPad3: "pad3",
	kindList: "list",
}

var kindSizes = map[kind]int{kindU8: 1, kindU16: 2, kindU32: 4, kindI32: 4, kindI64: 8, kindU64: 8, kindBool: 1, kindPad3: 3}

var kindPyFormats = map[kind]string{
	kindU8: "B", kindU16: "H", kindU32: "I", kindI32: "i", kindI64: "q", kindU64: "Q", kindBool: "?", kindPad3: "3x",
}

var kindGoTypes = map[kind]string{
	kindU8: "uint8", kindU16: "uint16", kindU32: "uint32", kindI32: "int32", kindI64: "int64", kindU64: "uint64", kindBool: "bool",
}

var kindPyTypes = map[kind]string{
	kindU8: "int", kindU16: "int", kindU32: "int", kindI32: "int", kindI64: "int", kindU64: "int", kindBool: "bool",
}

type field struct {
	name     string   // Go 导出名；Python 名按蛇形转换
	kind     kind     // 线上编码
	named    string   // 具名枚举类型（只用于 u8），空串表示内建整数
	row      *message // kindList 的行表
	resource bool     // 请求方向受 gatecheck T1 监管的资源/日历/班次/停机/资质字段（不进协议摘要）
}

type message struct {
	name              string
	fields            []field
	allResourceFields bool // 请求方向全字段受 gatecheck T1 监管的输入行（不进协议摘要）
}

type enumValue struct {
	goName string
	pyName string
	value  int
}

type enumDef struct {
	goType string
	values []enumValue
}

type constDef struct {
	goName string
	pyName string
	goType string
	value  uint64
}

// direction 记录一张消息表由哪一侧编码：Python 编码的表在 Go 侧解码，反之亦然。
type direction int

const (
	pythonEncodes direction = iota
	goEncodes
)

type topMessage struct {
	msg *message
	dir direction
}

// command 是一条宿主命令：命令号与它的请求、响应表；request 为 nil 的命令不带请求体。progress 非 nil 的命令在终帧前可写任意多帧
// FrameSolveProgress，确定性体是 progress 表、观测体为空。
type command struct {
	value    enumValue
	request  *message
	response *message
	progress *message
}

const (
	requestHeaderSize  = 20
	responseHeaderSize = 24
	maxBodyBytes       = 64 * 1024 * 1024
)

// enums 的第一项 CommandID 由 commands 清单生成，命令号与它绑定的消息表只在 commands 里写一次。
var enums = append([]enumDef{commandEnum()}, []enumDef{
	{goType: "FrameKind", values: []enumValue{
		{"FrameOK", "FRAME_OK", 0},
		{"FrameAdmissionRejected", "FRAME_ADMISSION_REJECTED", 1},
		{"FrameSolveProgress", "FRAME_SOLVE_PROGRESS", 2},
	}},
	{goType: "RejectCode", values: []enumValue{
		{"RejectMalformedBody", "REJECT_MALFORMED_BODY", 1},
		{"RejectInvalidOutputMask", "REJECT_INVALID_OUTPUT_MASK", 2},
		{"RejectInvalidMode", "REJECT_INVALID_MODE", 3},
		{"RejectInvalidWindow", "REJECT_INVALID_WINDOW", 4},
		{"RejectInvalidDowntimeRow", "REJECT_INVALID_DOWNTIME_ROW", 5},
		{"RejectInvalidTaskRow", "REJECT_INVALID_TASK_ROW", 6},
		{"RejectInvalidGanttTask", "REJECT_INVALID_GANTT_TASK", 7},
		{"RejectInvalidGanttPredecessor", "REJECT_INVALID_GANTT_PREDECESSOR", 8},
		{"RejectInvalidGanttSegment", "REJECT_INVALID_GANTT_SEGMENT", 9},
		{"RejectCyclicGanttDependencies", "REJECT_CYCLIC_GANTT_DEPENDENCIES", 10},
		{"RejectInvalidCalendarHorizon", "REJECT_INVALID_CALENDAR_HORIZON", 11},
		{"RejectInvalidPeriodSet", "REJECT_INVALID_PERIOD_SET", 12},
		{"RejectInvalidCalendarDay", "REJECT_INVALID_CALENDAR_DAY", 13},
		{"RejectInvalidPersonalDay", "REJECT_INVALID_PERSONAL_DAY", 14},
		{"RejectInvalidShiftProfile", "REJECT_INVALID_SHIFT_PROFILE", 15},
		{"RejectInvalidShiftDay", "REJECT_INVALID_SHIFT_DAY", 16},
		{"RejectInvalidCalendarMachine", "REJECT_INVALID_CALENDAR_MACHINE", 17},
		{"RejectInvalidCalendarOperator", "REJECT_INVALID_CALENDAR_OPERATOR", 18},
		{"RejectInvalidCalDayPolicyQuery", "REJECT_INVALID_CAL_DAY_POLICY_QUERY", 19},
		{"RejectInvalidCalDayProjectionQuery", "REJECT_INVALID_CAL_DAY_PROJECTION_QUERY", 20},
		{"RejectInvalidArrangement", "REJECT_INVALID_ARRANGEMENT", 21},
		{"RejectInvalidRcWindow", "REJECT_INVALID_RC_WINDOW", 22},
		{"RejectInvalidRcRow", "REJECT_INVALID_RC_ROW", 23},
		{"RejectInvalidRcMachineType", "REJECT_INVALID_RC_MACHINE_TYPE", 24},
		{"RejectInvalidRcAuthorization", "REJECT_INVALID_RC_AUTHORIZATION", 25},
		{"RejectInvalidRcSkill", "REJECT_INVALID_RC_SKILL", 26},
		{"RejectInvalidOccSource", "REJECT_INVALID_OCC_SOURCE", 27},
		{"RejectInvalidOccRow", "REJECT_INVALID_OCC_ROW", 28},
		{"RejectInvalidOccSubject", "REJECT_INVALID_OCC_SUBJECT", 29},
		{"RejectInvalidOccQuery", "REJECT_INVALID_OCC_QUERY", 30},
		{"RejectInvalidChgArrangement", "REJECT_INVALID_CHG_ARRANGEMENT", 31},
		{"RejectInvalidChgScan", "REJECT_INVALID_CHG_SCAN", 32},
		{"RejectInvalidChgScopeOperation", "REJECT_INVALID_CHG_SCOPE_OPERATION", 33},
		{"RejectInvalidDeliveryBatch", "REJECT_INVALID_DELIVERY_BATCH", 34},
		{"RejectInvalidDeliveryOperation", "REJECT_INVALID_DELIVERY_OPERATION", 35},
		{"RejectInvalidDeliveryMember", "REJECT_INVALID_DELIVERY_MEMBER", 36},
		{"RejectInvalidDeliveryPair", "REJECT_INVALID_DELIVERY_PAIR", 37},
		{"RejectInvalidOverdueMember", "REJECT_INVALID_OVERDUE_MEMBER", 38},
		{"RejectInvalidEvalQualQuery", "REJECT_INVALID_EVAL_QUAL_QUERY", 39},
		{"RejectInvalidEvalQualOperators", "REJECT_INVALID_EVAL_QUAL_OPERATORS", 40},
		{"RejectInvalidEvalDurQuery", "REJECT_INVALID_EVAL_DUR_QUERY", 41},
		{"RejectInvalidEvalDowntimeQuery", "REJECT_INVALID_EVAL_DOWNTIME_QUERY", 42},
		{"RejectInvalidEvalPredEdge", "REJECT_INVALID_EVAL_PRED_EDGE", 43},
		{"RejectInvalidEvalSplitGroup", "REJECT_INVALID_EVAL_SPLIT_GROUP", 44},
		{"RejectInvalidEvalOccInterval", "REJECT_INVALID_EVAL_OCC_INTERVAL", 45},
		{"RejectInvalidEvalOccHolder", "REJECT_INVALID_EVAL_OCC_HOLDER", 46},
		{"RejectInvalidEvalOccCheck", "REJECT_INVALID_EVAL_OCC_CHECK", 47},
		{"RejectInvalidEvalAdoptSegment", "REJECT_INVALID_EVAL_ADOPT_SEGMENT", 48},
		{"RejectInvalidEvalAdjustment", "REJECT_INVALID_EVAL_ADJUSTMENT", 49},
		{"RejectInvalidEvalCascadeRow", "REJECT_INVALID_EVAL_CASCADE_ROW", 50},
		{"RejectInvalidEvalCascadeOp", "REJECT_INVALID_EVAL_CASCADE_OP", 51},
		{"RejectInvalidEvalCascadePred", "REJECT_INVALID_EVAL_CASCADE_PRED", 52},
		{"RejectInvalidPfOp", "REJECT_INVALID_PF_OP", 53},
		{"RejectInvalidPfPred", "REJECT_INVALID_PF_PRED", 54},
		{"RejectInvalidPfChain", "REJECT_INVALID_PF_CHAIN", 55},
		{"RejectInvalidPfLedger", "REJECT_INVALID_PF_LEDGER", 56},
		{"RejectInvalidPfFrozenSegment", "REJECT_INVALID_PF_FROZEN_SEGMENT", 57},
		{"RejectInvalidPfCycle", "REJECT_INVALID_PF_CYCLE", 58},
		{"RejectInvalidPfSeed", "REJECT_INVALID_PF_SEED", 59},
		{"RejectInvalidPfOutside", "REJECT_INVALID_PF_OUTSIDE", 60},
		{"RejectInvalidPfUnproven", "REJECT_INVALID_PF_UNPROVEN", 61},
		{"RejectInvalidSolveBatch", "REJECT_INVALID_SOLVE_BATCH", 62},
		{"RejectInvalidSolveOp", "REJECT_INVALID_SOLVE_OP", 63},
		{"RejectInvalidSolvePred", "REJECT_INVALID_SOLVE_PRED", 64},
		{"RejectInvalidSolveExtGroup", "REJECT_INVALID_SOLVE_EXT_GROUP", 65},
		{"RejectInvalidSolveSeed", "REJECT_INVALID_SOLVE_SEED", 66},
		{"RejectInvalidSolveSeedSeg", "REJECT_INVALID_SOLVE_SEED_SEG", 67},
		{"RejectInvalidSolveOutside", "REJECT_INVALID_SOLVE_OUTSIDE", 68},
		{"RejectInvalidSolveChangeoverBg", "REJECT_INVALID_SOLVE_CHANGEOVER_BG", 69},
		{"RejectSolveResourceUnavailable", "REJECT_SOLVE_RESOURCE_UNAVAILABLE", 70},
		{"RejectInvalidSolveFill", "REJECT_INVALID_SOLVE_FILL", 71},
		{"RejectInvalidSolveUnproven", "REJECT_INVALID_SOLVE_UNPROVEN", 72},
		{"RejectInvalidSolveAuthorization", "REJECT_INVALID_SOLVE_AUTHORIZATION", 73},
		{"RejectInvalidDelaySourceMember", "REJECT_INVALID_DELAY_SOURCE_MEMBER", 74},
		{"RejectInvalidDelayTarget", "REJECT_INVALID_DELAY_TARGET", 75},
		{"RejectInvalidDelayNode", "REJECT_INVALID_DELAY_NODE", 76},
		{"RejectInvalidDelayNodeSegment", "REJECT_INVALID_DELAY_NODE_SEGMENT", 77},
		{"RejectInvalidDelayPredecessor", "REJECT_INVALID_DELAY_PREDECESSOR", 78},
		{"RejectInvalidDelayGate", "REJECT_INVALID_DELAY_GATE", 79},
		{"RejectCyclicDelayDependencies", "REJECT_CYCLIC_DELAY_DEPENDENCIES", 80},
	}},
	{goType: "ProjectMode", values: []enumValue{
		{"ProjectModeMachineWindowSummary", "PROJECT_MODE_MACHINE_WINDOW_SUMMARY", 0},
		{"ProjectModeTaskIntersectionScan", "PROJECT_MODE_TASK_INTERSECTION_SCAN", 1},
		{"ProjectModeGanttCriticalChain", "PROJECT_MODE_GANTT_CRITICAL_CHAIN", 2},
	}},
	{goType: "GanttEdgeKind", values: []enumValue{
		{"GanttEdgeProcess", "GANTT_EDGE_PROCESS", 0},
		{"GanttEdgeMachine", "GANTT_EDGE_MACHINE", 1},
		{"GanttEdgeOperator", "GANTT_EDGE_OPERATOR", 2},
	}},
	{goType: "CalDayType", values: []enumValue{
		{"CalTypeWorkday", "CAL_TYPE_WORKDAY", 0},
		{"CalTypeHoliday", "CAL_TYPE_HOLIDAY", 1},
		{"CalTypeWeekend", "CAL_TYPE_WEEKEND", 2},
	}},
	{goType: "CalDayState", values: []enumValue{
		{"CalStateWorking", "CAL_STATE_WORKING", 0},
		{"CalStateRest", "CAL_STATE_REST", 1},
		{"CalStateInvalid", "CAL_STATE_INVALID", 2},
	}},
	{goType: "CalProvenance", values: []enumValue{
		{"CalProvWorkCalendar", "CAL_PROV_WORK_CALENDAR", 0},
		{"CalProvDomainDefault", "CAL_PROV_DOMAIN_DEFAULT", 1},
		{"CalProvWorkCalendarShift", "CAL_PROV_WORK_CALENDAR_SHIFT", 2},
		{"CalProvDomainDefaultShift", "CAL_PROV_DOMAIN_DEFAULT_SHIFT", 3},
		{"CalProvPersonal", "CAL_PROV_PERSONAL", 4},
	}},
	{goType: "CalResourceState", values: []enumValue{
		{"CalResourceMissing", "CAL_RESOURCE_MISSING", 0},
		{"CalResourceActive", "CAL_RESOURCE_ACTIVE", 1},
		{"CalResourceInactive", "CAL_RESOURCE_INACTIVE", 2},
	}},
	{goType: "CalShiftBinding", values: []enumValue{
		{"CalShiftNone", "CAL_SHIFT_NONE", 0},
		{"CalShiftProfile", "CAL_SHIFT_PROFILE", 1},
		{"CalShiftInvalid", "CAL_SHIFT_INVALID", 2},
	}},
	{goType: "CalSubjectKind", values: []enumValue{
		{"CalSubjectGlobal", "CAL_SUBJECT_GLOBAL", 0},
		{"CalSubjectMachine", "CAL_SUBJECT_MACHINE", 1},
		{"CalSubjectOperator", "CAL_SUBJECT_OPERATOR", 2},
	}},
	{goType: "RcIssue", values: []enumValue{
		{"RcIssueCalendarUnavailable", "RC_ISSUE_CALENDAR_UNAVAILABLE", 1},
		{"RcIssueMachineDowntime", "RC_ISSUE_MACHINE_DOWNTIME", 2},
		{"RcIssueNotAuthorized", "RC_ISSUE_NOT_AUTHORIZED", 3},
		{"RcIssueNotQualified", "RC_ISSUE_NOT_QUALIFIED", 4},
		{"RcIssueOutsideCalendar", "RC_ISSUE_OUTSIDE_CALENDAR", 5},
		{"RcIssueResourceInactive", "RC_ISSUE_RESOURCE_INACTIVE", 6},
		{"RcIssueResourceMissing", "RC_ISSUE_RESOURCE_MISSING", 7},
		{"RcIssueWorkTypeMismatch", "RC_ISSUE_WORK_TYPE_MISMATCH", 8},
		{"RcIssueWorkTypeUnknown", "RC_ISSUE_WORK_TYPE_UNKNOWN", 9},
	}},
	{goType: "OccGrain", values: []enumValue{
		{"OccGrainWindow", "OCC_GRAIN_WINDOW", 0},
		{"OccGrainShift", "OCC_GRAIN_SHIFT", 1},
	}},
	{goType: "OccPlaceholder", values: []enumValue{
		{"OccPeriodWork", "OCC_PERIOD_WORK", 0},
		{"OccPeriodRest", "OCC_PERIOD_REST", 1},
		{"OccPeriodUnknown", "OCC_PERIOD_UNKNOWN", 2},
	}},
	{goType: "OccSpanKind", values: []enumValue{
		{"OccSpanCalendar", "OCC_SPAN_CALENDAR", 0},
		{"OccSpanReservation", "OCC_SPAN_RESERVATION", 1},
	}},
	{goType: "ChgArrangementKind", values: []enumValue{
		{"ChgArrangementReservation", "CHG_ARRANGEMENT_RESERVATION", 0},
		{"ChgArrangementRowActual", "CHG_ARRANGEMENT_ROW_ACTUAL", 1},
		{"ChgArrangementBackground", "CHG_ARRANGEMENT_BACKGROUND", 2},
	}},
	{goType: "ChgScanState", values: []enumValue{
		{"ChgScanComplete", "CHG_SCAN_COMPLETE", 0},
		{"ChgScanPartial", "CHG_SCAN_PARTIAL", 1},
		{"ChgScanUnavailable", "CHG_SCAN_UNAVAILABLE", 2},
	}},
	{goType: "ChgConflictState", values: []enumValue{
		{"ChgConflictExcluded", "CHG_CONFLICT_EXCLUDED", 0},
		{"ChgConflictConfirmed", "CHG_CONFLICT_CONFIRMED", 1},
		{"ChgConflictUnknown", "CHG_CONFLICT_UNKNOWN", 2},
	}},
	{goType: "DlvBatchKind", values: []enumValue{
		{"DlvBatchCoverage", "DLV_BATCH_COVERAGE", 0},
		{"DlvBatchSettled", "DLV_BATCH_SETTLED", 1},
	}},
	{goType: "DlvDueKind", values: []enumValue{
		{"DlvDueSpecified", "DLV_DUE_SPECIFIED", 0},
		{"DlvDueUnspecified", "DLV_DUE_UNSPECIFIED", 1},
		{"DlvDueInvalid", "DLV_DUE_INVALID", 2},
	}},
	{goType: "DlvCompletion", values: []enumValue{
		{"DlvCompletionComplete", "DLV_COMPLETION_COMPLETE", 0},
		{"DlvCompletionDeferred", "DLV_COMPLETION_DEFERRED", 1},
		{"DlvCompletionIncomplete", "DLV_COMPLETION_INCOMPLETE", 2},
		{"DlvCompletionUnknown", "DLV_COMPLETION_UNKNOWN", 3},
	}},
	{goType: "DlvSource", values: []enumValue{
		{"DlvSourcePlanned", "DLV_SOURCE_PLANNED", 0},
		{"DlvSourceCompletedActual", "DLV_SOURCE_COMPLETED_ACTUAL", 1},
		{"DlvSourceClosedOutActual", "DLV_SOURCE_CLOSED_OUT_ACTUAL", 2},
	}},
	{goType: "DlvRisk", values: []enumValue{
		{"DlvRiskOnTime", "DLV_RISK_ON_TIME", 0},
		{"DlvRiskOverdue", "DLV_RISK_OVERDUE", 1},
		{"DlvRiskUnknown", "DLV_RISK_UNKNOWN", 2},
		{"DlvRiskNotApplicable", "DLV_RISK_NOT_APPLICABLE", 3},
	}},
	{goType: "DlvSummaryState", values: []enumValue{
		{"DlvSummaryNotApplicable", "DLV_SUMMARY_NOT_APPLICABLE", 0},
		{"DlvSummaryComplete", "DLV_SUMMARY_COMPLETE", 1},
		{"DlvSummaryPartial", "DLV_SUMMARY_PARTIAL", 2},
		{"DlvSummaryUnavailable", "DLV_SUMMARY_UNAVAILABLE", 3},
	}},
	{goType: "DlvOverdueBucket", values: []enumValue{
		{"DlvOverdueActual", "DLV_OVERDUE_ACTUAL", 0},
		{"DlvOverduePlanned", "DLV_OVERDUE_PLANNED", 1},
		{"DlvOverdueInvalidDue", "DLV_OVERDUE_INVALID_DUE", 2},
		{"DlvOverdueUnscheduled", "DLV_OVERDUE_UNSCHEDULED", 3},
	}},
	{goType: "DelayRole", values: []enumValue{
		{"DelayRolePlanned", "DELAY_ROLE_PLANNED", 0},
		{"DelayRoleRetained", "DELAY_ROLE_RETAINED", 1},
		{"DelayRolePaused", "DELAY_ROLE_PAUSED", 2},
		{"DelayRoleContinuation", "DELAY_ROLE_CONTINUATION", 3},
		{"DelayRoleActual", "DELAY_ROLE_ACTUAL", 4},
		{"DelayRoleExternal", "DELAY_ROLE_EXTERNAL", 5},
		{"DelayRoleExternalFixed", "DELAY_ROLE_EXTERNAL_FIXED", 6},
		{"DelayRoleWipUnproven", "DELAY_ROLE_WIP_UNPROVEN", 7},
		{"DelayRoleExternalActual", "DELAY_ROLE_EXTERNAL_ACTUAL", 8},
	}},
	{goType: "DelayGateKind", values: []enumValue{
		{"DelayGateReady", "DELAY_GATE_READY", 0},
		{"DelayGateMaterial", "DELAY_GATE_MATERIAL", 1},
		{"DelayGatePause", "DELAY_GATE_PAUSE", 2},
		{"DelayGateFixed", "DELAY_GATE_FIXED", 3},
	}},
	{goType: "DelayPhase", values: []enumValue{
		{"DelayPhaseGap", "DELAY_PHASE_GAP", 0},
		{"DelayPhasePlannedWorking", "DELAY_PHASE_PLANNED_WORKING", 1},
		{"DelayPhasePlannedNonWorking", "DELAY_PHASE_PLANNED_NON_WORKING", 2},
		{"DelayPhasePlannedCalendarUnknown", "DELAY_PHASE_PLANNED_CALENDAR_UNKNOWN", 3},
		{"DelayPhaseActualOccupied", "DELAY_PHASE_ACTUAL_OCCUPIED", 4},
		{"DelayPhaseContinuation", "DELAY_PHASE_CONTINUATION", 5},
		{"DelayPhaseExternalCycle", "DELAY_PHASE_EXTERNAL_CYCLE", 6},
		{"DelayPhaseUnresolved", "DELAY_PHASE_UNRESOLVED", 7},
	}},
	{goType: "DelayProofKind", values: []enumValue{
		{"DelayProofInsufficientBeforeBarrier", "DELAY_PROOF_INSUFFICIENT_BEFORE_BARRIER", 0},
		{"DelayProofSufficientCapacity", "DELAY_PROOF_SUFFICIENT_CAPACITY", 1},
	}},
	{goType: "DelayFocusKind", values: []enumValue{
		{"DelayFocusFinish", "DELAY_FOCUS_FINISH", 0},
		{"DelayFocusProcess", "DELAY_FOCUS_PROCESS", 1},
		{"DelayFocusMachine", "DELAY_FOCUS_MACHINE", 2},
		{"DelayFocusOperator", "DELAY_FOCUS_OPERATOR", 3},
		{"DelayFocusDowntime", "DELAY_FOCUS_DOWNTIME", 4},
		{"DelayFocusGate", "DELAY_FOCUS_GATE", 5},
		{"DelayFocusIntegrity", "DELAY_FOCUS_INTEGRITY", 6},
	}},
	{goType: "EvalMode", values: []enumValue{
		{"EvalModeCascadeDrag", "EVAL_MODE_CASCADE_DRAG", 1},
		{"EvalModeRebaseReplay", "EVAL_MODE_REBASE_REPLAY", 2},
		{"EvalModeValidateOnly", "EVAL_MODE_VALIDATE_ONLY", 3},
	}},
	{goType: "QualKind", values: []enumValue{
		{"QualPlanned", "QUAL_PLANNED", 0},
		{"QualProtected", "QUAL_PROTECTED", 1},
		{"QualExternal", "QUAL_EXTERNAL", 2},
	}},
	{goType: "DurSubject", values: []enumValue{
		{"DurSubjectExternal", "DUR_SUBJECT_EXTERNAL", 0},
		{"DurSubjectGlobal", "DUR_SUBJECT_GLOBAL", 1},
		{"DurSubjectOperator", "DUR_SUBJECT_OPERATOR", 2},
	}},
	{goType: "PredPresence", values: []enumValue{
		{"PredPresent", "PRED_PRESENT", 0},
		{"PredInactive", "PRED_INACTIVE", 1},
		{"PredMissing", "PRED_MISSING", 2},
	}},
	{goType: "OccRole", values: []enumValue{
		{"OccRoleTrialPlanned", "OCC_ROLE_TRIAL_PLANNED", 0},
		{"OccRoleTrialActual", "OCC_ROLE_TRIAL_ACTUAL", 1},
		{"OccRoleOutsidePlanned", "OCC_ROLE_OUTSIDE_PLANNED", 2},
		{"OccRoleOutsideActual", "OCC_ROLE_OUTSIDE_ACTUAL", 3},
		{"OccRoleActual", "OCC_ROLE_ACTUAL", 4},
	}},
	{goType: "OccHold", values: []enumValue{
		{"OccHoldRelease", "OCC_HOLD_RELEASE", 0},
		{"OccHoldInterval", "OCC_HOLD_INTERVAL", 1},
	}},
	{goType: "ViolationCode", values: []enumValue{
		{"ViolationMachineMissing", "VIOLATION_MACHINE_MISSING", 0},
		{"ViolationOperatorMissing", "VIOLATION_OPERATOR_MISSING", 1},
		{"ViolationOperatorSkillMissing", "VIOLATION_OPERATOR_SKILL_MISSING", 2},
		{"ViolationMachineAuthorizationMissing", "VIOLATION_MACHINE_AUTHORIZATION_MISSING", 3},
		{"ViolationMachineIdentityMissing", "VIOLATION_MACHINE_IDENTITY_MISSING", 4},
		{"ViolationOperatorIdentityMissing", "VIOLATION_OPERATOR_IDENTITY_MISSING", 5},
		{"ViolationExternalInternalResource", "VIOLATION_EXTERNAL_INTERNAL_RESOURCE", 6},
		{"ViolationPredecessorMissing", "VIOLATION_PREDECESSOR_MISSING", 7},
		{"ViolationPredecessorInactive", "VIOLATION_PREDECESSOR_INACTIVE", 8},
		{"ViolationPrecedence", "VIOLATION_PRECEDENCE", 9},
		{"ViolationExternalGroupSplit", "VIOLATION_EXTERNAL_GROUP_SPLIT", 10},
		{"ViolationMachineOverlap", "VIOLATION_MACHINE_OVERLAP", 11},
		{"ViolationOperatorOverlap", "VIOLATION_OPERATOR_OVERLAP", 12},
		{"ViolationExecutionResourceOverlap", "VIOLATION_EXECUTION_RESOURCE_OVERLAP", 13},
		{"ViolationExecutionReleaseUnknown", "VIOLATION_EXECUTION_RELEASE_UNKNOWN", 14},
		{"ViolationExecutionIntervalUnknown", "VIOLATION_EXECUTION_INTERVAL_UNKNOWN", 15},
		{"ViolationExecutionResourceUnknown", "VIOLATION_EXECUTION_RESOURCE_UNKNOWN", 16},
	}},
	{goType: "DurationVerdict", values: []enumValue{
		{"DurMatches", "DUR_MATCHES", 0},
		{"DurConflict", "DUR_CONFLICT", 1},
		{"DurUnproven", "DUR_UNPROVEN", 2},
	}},
	{goType: "AdjustOutcome", values: []enumValue{
		{"AdjustApplied", "ADJUST_APPLIED", 0},
		{"AdjustCalendarUnproven", "ADJUST_CALENDAR_UNPROVEN", 1},
		{"AdjustPointCalendarConflict", "ADJUST_POINT_CALENDAR_CONFLICT", 2},
	}},
	{goType: "CascadeBlock", values: []enumValue{
		{"CascadeBlockRowRejected", "CASCADE_BLOCK_ROW_REJECTED", 0},
		{"CascadeBlockCalendarUnproven", "CASCADE_BLOCK_CALENDAR_UNPROVEN", 1},
		{"CascadeBlockUnarrangedStarted", "CASCADE_BLOCK_UNARRANGED_STARTED", 2},
		{"CascadeBlockRowStarted", "CASCADE_BLOCK_ROW_STARTED", 3},
	}},
	{goType: "PreflightMode", values: []enumValue{
		{"PreflightModeEvaluate", "PREFLIGHT_MODE_EVALUATE", 1},
		{"PreflightModeDiagnoseSkipped", "PREFLIGHT_MODE_DIAGNOSE_SKIPPED", 2},
	}},
	{goType: "PfStatus", values: []enumValue{
		{"PfEligible", "PF_ELIGIBLE", 0},
		{"PfAutoAssignRequired", "PF_AUTO_ASSIGN_REQUIRED", 1},
		{"PfSkipped", "PF_SKIPPED", 2},
		{"PfBlocked", "PF_BLOCKED", 3},
		{"PfProtected", "PF_PROTECTED", 4},
	}},
	{goType: "PfSeedSource", values: []enumValue{
		{"PfSeedBatchPinned", "PF_SEED_BATCH_PINNED", 0},
		{"PfSeedFreezeWindow", "PF_SEED_FREEZE_WINDOW", 1},
	}},
	{goType: "PfLedgerKind", values: []enumValue{
		{"PfLedgerUnresolved", "PF_LEDGER_UNRESOLVED", 0},
		{"PfLedgerCompleted", "PF_LEDGER_COMPLETED", 1},
		{"PfLedgerConfirmedUnresolved", "PF_LEDGER_CONFIRMED_UNRESOLVED", 2},
		{"PfLedgerContinuation", "PF_LEDGER_CONTINUATION", 3},
		{"PfLedgerPaused", "PF_LEDGER_PAUSED", 4},
	}},
	{goType: "PfAdmitKind", values: []enumValue{
		{"PfAdmitIntervalUnknown", "PF_ADMIT_INTERVAL_UNKNOWN", 0},
		{"PfAdmitMissingMachinePool", "PF_ADMIT_MISSING_MACHINE_POOL", 1},
		{"PfAdmitNoOperatorCombination", "PF_ADMIT_NO_OPERATOR_COMBINATION", 2},
		{"PfAdmitPredecessorExcluded", "PF_ADMIT_PREDECESSOR_EXCLUDED", 3},
	}},
	{goType: "PfSeedCode", values: []enumValue{
		{"PfSeedCycleConflict", "PF_SEED_CYCLE_CONFLICT", 0},
		{"PfSeedBeforeRunStart", "PF_SEED_BEFORE_RUN_START", 1},
		{"PfSeedPredecessorFinish", "PF_SEED_PREDECESSOR_FINISH", 2},
		{"PfSeedResourceInvalid", "PF_SEED_RESOURCE_INVALID", 3},
		{"PfSeedBeforeReadyDate", "PF_SEED_BEFORE_READY_DATE", 4},
		{"PfSeedMaterialLate", "PF_SEED_MATERIAL_LATE", 5},
		{"PfSeedDowntimeConflict", "PF_SEED_DOWNTIME_CONFLICT", 6},
		{"PfSeedPointConflict", "PF_SEED_POINT_CONFLICT", 7},
		{"PfSeedCalendarUnproven", "PF_SEED_CALENDAR_UNPROVEN", 8},
		{"PfSeedCalendarConflict", "PF_SEED_CALENDAR_CONFLICT", 9},
		{"PfSeedOperationExcluded", "PF_SEED_OPERATION_EXCLUDED", 10},
	}},
	{goType: "FixedBasis", values: []enumValue{
		{"FixedBasisActual", "FIXED_BASIS_ACTUAL", 0},
		{"FixedBasisPaused", "FIXED_BASIS_PAUSED", 1},
		{"FixedBasisMergedExternalGroup", "FIXED_BASIS_MERGED_EXTERNAL_GROUP", 2},
		{"FixedBasisBatchPinned", "FIXED_BASIS_BATCH_PINNED", 3},
		{"FixedBasisHoldWindow", "FIXED_BASIS_HOLD_WINDOW", 4},
		{"FixedBasisBaselineFill", "FIXED_BASIS_BASELINE_FILL", 5},
	}},
	{goType: "PfFinishBasis", values: []enumValue{
		{"PfFinishCompleted", "PF_FINISH_COMPLETED", 0},
		{"PfFinishContinuation", "PF_FINISH_CONTINUATION", 1},
		{"PfFinishMergedExternal", "PF_FINISH_MERGED_EXTERNAL", 2},
		{"PfFinishBatchPinned", "PF_FINISH_BATCH_PINNED", 3},
		{"PfFinishHoldWindow", "PF_FINISH_HOLD_WINDOW", 4},
	}},
	{goType: "PfHardReason", values: []enumValue{
		{"PfHardIntervalUnknown", "PF_HARD_INTERVAL_UNKNOWN", 0},
		{"PfHardMissingMachinePool", "PF_HARD_MISSING_MACHINE_POOL", 1},
		{"PfHardNoOperatorCombination", "PF_HARD_NO_OPERATOR_COMBINATION", 2},
		{"PfHardFixedSuccessorDeadline", "PF_HARD_FIXED_SUCCESSOR_DEADLINE", 3},
		{"PfHardCalendarNoWorkingTime", "PF_HARD_CALENDAR_NO_WORKING_TIME", 4},
	}},
	{goType: "SolveDispatchMode", values: []enumValue{
		{"SolveDispatchBatchOrder", "SOLVE_DISPATCH_BATCH_ORDER", 1},
		{"SolveDispatchSgs", "SOLVE_DISPATCH_SGS", 2},
	}},
	{goType: "SolveSortStrategy", values: []enumValue{
		{"SolveSortPriority", "SOLVE_SORT_PRIORITY", 1},
		{"SolveSortDue", "SOLVE_SORT_DUE", 2},
		{"SolveSortWeighted", "SOLVE_SORT_WEIGHTED", 3},
		{"SolveSortFifo", "SOLVE_SORT_FIFO", 4},
	}},
	{goType: "SolveDispatchRule", values: []enumValue{
		{"SolveRuleSlack", "SOLVE_RULE_SLACK", 1},
		{"SolveRuleCr", "SOLVE_RULE_CR", 2},
		{"SolveRuleAtc", "SOLVE_RULE_ATC", 3},
	}},
	// 取值即优先级名次：越小越优先。
	{goType: "SolvePriority", values: []enumValue{
		{"SolvePriorityCritical", "SOLVE_PRIORITY_CRITICAL", 0},
		{"SolvePriorityUrgent", "SOLVE_PRIORITY_URGENT", 1},
		{"SolvePriorityNormal", "SOLVE_PRIORITY_NORMAL", 2},
	}},
	{goType: "SolveCompletionKind", values: []enumValue{
		{"SolveComplete", "SOLVE_COMPLETE", 1},
		{"SolvePartialKnown", "SOLVE_PARTIAL_KNOWN", 2},
		{"SolvePartialUnknown", "SOLVE_PARTIAL_UNKNOWN", 3},
	}},
	{goType: "SolveFailCode", values: []enumValue{
		{"SolveFailScheduleWindowExceeded", "SOLVE_FAIL_SCHEDULE_WINDOW_EXCEEDED", 1},
		{"SolveFailFixedSuccessorDeadline", "SOLVE_FAIL_FIXED_SUCCESSOR_DEADLINE", 2},
		{"SolveFailCalendarNoWorkingTime", "SOLVE_FAIL_CALENDAR_NO_WORKING_TIME", 3},
		{"SolveFailAutoAssignWindowBlocked", "SOLVE_FAIL_AUTO_ASSIGN_WINDOW_BLOCKED", 4},
		{"SolveFailSkippedAfterBatchFailure", "SOLVE_FAIL_SKIPPED_AFTER_BATCH_FAILURE", 5},
		{"SolveFailGraphBlockedAfterFailure", "SOLVE_FAIL_GRAPH_BLOCKED_AFTER_FAILURE", 6},
		{"SolveFailGraphFixedSuccessorOrderConflict", "SOLVE_FAIL_GRAPH_FIXED_SUCCESSOR_ORDER_CONFLICT", 7},
	}},
	{goType: "SolveAlgoMode", values: []enumValue{
		{"SolveAlgoGreedy", "SOLVE_ALGO_GREEDY", 1},
		{"SolveAlgoImprove", "SOLVE_ALGO_IMPROVE", 2},
	}},
	{goType: "SolveDepthTier", values: []enumValue{
		{"SolveDepthFast", "SOLVE_DEPTH_FAST", 1},
		{"SolveDepthStandard", "SOLVE_DEPTH_STANDARD", 2},
		{"SolveDepthDeep", "SOLVE_DEPTH_DEEP", 3},
	}},
	{goType: "SolveObjective", values: []enumValue{
		{"SolveObjMinOverdue", "SOLVE_OBJ_MIN_OVERDUE", 1},
		{"SolveObjMinTardiness", "SOLVE_OBJ_MIN_TARDINESS", 2},
		{"SolveObjMinWeightedTardiness", "SOLVE_OBJ_MIN_WEIGHTED_TARDINESS", 3},
		{"SolveObjMinChangeover", "SOLVE_OBJ_MIN_CHANGEOVER", 4},
	}},
	{goType: "SolveMetric", values: []enumValue{
		{"SolveMetricOverdue", "SOLVE_METRIC_OVERDUE", 0},
		{"SolveMetricTotalTardiness", "SOLVE_METRIC_TOTAL_TARDINESS", 1},
		{"SolveMetricWeightedTardiness", "SOLVE_METRIC_WEIGHTED_TARDINESS", 2},
		{"SolveMetricMakespan", "SOLVE_METRIC_MAKESPAN", 3},
		{"SolveMetricChangeover", "SOLVE_METRIC_CHANGEOVER", 4},
	}},
	{goType: "SolveOpRole", values: []enumValue{
		{"SolveOpInactive", "SOLVE_OP_INACTIVE", 0},
		{"SolveOpPending", "SOLVE_OP_PENDING", 1},
		{"SolveOpHardSeed", "SOLVE_OP_HARD_SEED", 2},
	}},
	{goType: "SolveSeedKind", values: []enumValue{
		{"SolveSeedCompleted", "SOLVE_SEED_COMPLETED", 1},
		{"SolveSeedContinuation", "SOLVE_SEED_CONTINUATION", 2},
		{"SolveSeedGroupDerived", "SOLVE_SEED_GROUP_DERIVED", 3},
		{"SolveSeedPinned", "SOLVE_SEED_PINNED", 4},
		{"SolveSeedHoldWindow", "SOLVE_SEED_HOLD_WINDOW", 5},
	}},
	{goType: "SolveSkillLevel", values: []enumValue{
		{"SolveSkillExpert", "SOLVE_SKILL_EXPERT", 0},
		{"SolveSkillNormal", "SOLVE_SKILL_NORMAL", 1},
		{"SolveSkillBeginner", "SOLVE_SKILL_BEGINNER", 2},
	}},
	// 搜索阶段：Construct 是配置的单趟构造；InsertOnly、Cutpoints、Relax 是 A 卡、B 卡切点与 B 卡松弛；其余是改进搜索算子。
	{goType: "SolveStage", values: []enumValue{
		{"SolveStageConstruct", "SOLVE_STAGE_CONSTRUCT", 1},
		{"SolveStageInsertOnly", "SOLVE_STAGE_INSERT_ONLY", 2},
		{"SolveStageCutpoints", "SOLVE_STAGE_CUTPOINTS", 3},
		{"SolveStageRelax", "SOLVE_STAGE_RELAX", 4},
		{"SolveStageProfiles", "SOLVE_STAGE_PROFILES", 5},
		{"SolveStageGraphReady", "SOLVE_STAGE_GRAPH_READY", 6},
		{"SolveStageRepair", "SOLVE_STAGE_REPAIR", 7},
		{"SolveStageVns", "SOLVE_STAGE_VNS", 8},
		{"SolveStageIteratedGreedy", "SOLVE_STAGE_ITERATED_GREEDY", 9},
	}},
	{goType: "SolveCardRole", values: []enumValue{
		{"SolveCardBusinessRepresentative", "SOLVE_CARD_BUSINESS_REPRESENTATIVE", 0},
		{"SolveCardInsertOnly", "SOLVE_CARD_INSERT_ONLY", 1},
		{"SolveCardRushMinimalShift", "SOLVE_CARD_RUSH_MINIMAL_SHIFT", 2},
		{"SolveCardGlobalReoptimize", "SOLVE_CARD_GLOBAL_REOPTIMIZE", 3},
	}},
	{goType: "SolvePubStatus", values: []enumValue{
		{"SolvePubValid", "SOLVE_PUB_VALID", 0},
		{"SolvePubRejected", "SOLVE_PUB_REJECTED", 1},
	}},
	// B 卡切点结论；SolveCutNone 是非 B 卡。
	{goType: "SolveCutStatus", values: []enumValue{
		{"SolveCutNone", "SOLVE_CUT_NONE", 0},
		{"SolveCutUnavailable", "SOLVE_CUT_UNAVAILABLE", 1},
		{"SolveCutNoRushReusedInsertOnly", "SOLVE_CUT_NO_RUSH_REUSED_INSERT_ONLY", 2},
		{"SolveCutReusedInsertOnly", "SOLVE_CUT_REUSED_INSERT_ONLY", 3},
		{"SolveCutAllReleasedUnmet", "SOLVE_CUT_ALL_RELEASED_UNMET", 4},
		{"SolveCutNoRushRecomputed", "SOLVE_CUT_NO_RUSH_RECOMPUTED", 5},
		{"SolveCutRelaxedFeasible", "SOLVE_CUT_RELAXED_FEASIBLE", 6},
		{"SolveCutLatestFeasible", "SOLVE_CUT_LATEST_FEASIBLE", 7},
	}},
	{goType: "SolveRejectCode", values: []enumValue{
		{"SolveRejectEmptyPlan", "SOLVE_REJECT_EMPTY_PLAN", 1},
		{"SolveRejectPointDurationNonzero", "SOLVE_REJECT_POINT_DURATION_NONZERO", 2},
		{"SolveRejectPredBlockedByFixed", "SOLVE_REJECT_PRED_BLOCKED_BY_FIXED", 3},
	}},
	// A 卡底盘原安排可行性问题的 S1～S5（S0 种子判定链的问题走 HeldIssues，码是 PfSeedCode）。
	{goType: "SolveFillIssueCode", values: []enumValue{
		{"SolveFillExecutionOverlap", "SOLVE_FILL_EXECUTION_OVERLAP", 1},
		{"SolveFillResourceIntervalUnknown", "SOLVE_FILL_RESOURCE_INTERVAL_UNKNOWN", 2},
		{"SolveFillHardSeedOverlap", "SOLVE_FILL_HARD_SEED_OVERLAP", 3},
		{"SolveFillPredecessorOrder", "SOLVE_FILL_PREDECESSOR_ORDER", 4},
		{"SolveFillCapacityExceeded", "SOLVE_FILL_CAPACITY_EXCEEDED", 5},
	}},
	{goType: "SolvePreExcludeCode", values: []enumValue{
		{"SolvePreExcludeCalendarNoWorkingTime", "SOLVE_PRE_EXCLUDE_CALENDAR_NO_WORKING_TIME", 1},
		{"SolvePreExcludeFixedSuccessorDeadline", "SOLVE_PRE_EXCLUDE_FIXED_SUCCESSOR_DEADLINE", 2},
		{"SolvePreExcludePredecessorExcluded", "SOLVE_PRE_EXCLUDE_PREDECESSOR_EXCLUDED", 3},
	}},
	{goType: "SolveStopReason", values: []enumValue{
		{"SolveStopGreedySingleConstruction", "SOLVE_STOP_GREEDY_SINGLE_CONSTRUCTION", 1},
		{"SolveStopBudgetExhausted", "SOLVE_STOP_BUDGET_EXHAUSTED", 2},
		{"SolveStopStagnated", "SOLVE_STOP_STAGNATED", 3},
		{"SolveStopSearchExhausted", "SOLVE_STOP_SEARCH_EXHAUSTED", 4},
	}},
	{goType: "SolveDirStatus", values: []enumValue{
		{"SolveDirSearched", "SOLVE_DIR_SEARCHED", 1},
		{"SolveDirPausedNoGain", "SOLVE_DIR_PAUSED_NO_GAIN", 2},
		{"SolveDirNotApplicable", "SOLVE_DIR_NOT_APPLICABLE", 3},
	}},
	// 方向赢家原因：SolveWinnerChosen 是有赢家。
	{goType: "SolveWinnerReason", values: []enumValue{
		{"SolveWinnerChosen", "SOLVE_WINNER_CHOSEN", 0},
		{"SolveWinnerScoreComponentsUnavailable", "SOLVE_WINNER_SCORE_COMPONENTS_UNAVAILABLE", 1},
		{"SolveWinnerPartialScopesIncomparable", "SOLVE_WINNER_PARTIAL_SCOPES_INCOMPARABLE", 2},
	}},
}...)

var plainConsts = []constDef{
	{"BitDowntimeOverlap", "BIT_DOWNTIME_OVERLAP", "uint16", 1},
	{"BitGanttGraph", "BIT_GANTT_GRAPH", "uint16", 2},
	{"BitCalendarDays", "BIT_CALENDAR_DAYS", "uint16", 4},
	{"BitRowConstraints", "BIT_ROW_CONSTRAINTS", "uint16", 8},
	{"BitPlanOccupancy", "BIT_PLAN_OCCUPANCY", "uint16", 16},
	{"BitChangeovers", "BIT_CHANGEOVERS", "uint16", 64},
	{"BitDeliveryVerdict", "BIT_DELIVERY_VERDICT", "uint16", 128},
	{"BitDelayDiagnosis", "BIT_DELAY_DIAGNOSIS", "uint16", 256},
	// 超期诊断并列原因位（DelayBucketRow.Evidence / DelayProofRow.BarrierMask / DelayFocusRow.Evidence）。
	{"DelayEvidenceGateReady", "DELAY_EVIDENCE_GATE_READY", "uint16", 1},
	{"DelayEvidenceGateMaterial", "DELAY_EVIDENCE_GATE_MATERIAL", "uint16", 2},
	{"DelayEvidenceGatePause", "DELAY_EVIDENCE_GATE_PAUSE", "uint16", 4},
	{"DelayEvidenceGateFixed", "DELAY_EVIDENCE_GATE_FIXED", "uint16", 8},
	{"DelayEvidenceNonWorking", "DELAY_EVIDENCE_NON_WORKING", "uint16", 16},
	{"DelayEvidenceMachineBusy", "DELAY_EVIDENCE_MACHINE_BUSY", "uint16", 32},
	{"DelayEvidenceOperatorSaturated", "DELAY_EVIDENCE_OPERATOR_SATURATED", "uint16", 64},
	{"DelayEvidenceMachineDowntime", "DELAY_EVIDENCE_MACHINE_DOWNTIME", "uint16", 128},
	{"DelayEvidenceResourceInactive", "DELAY_EVIDENCE_RESOURCE_INACTIVE", "uint16", 256},
	{"DelayEvidenceCalendarUnknown", "DELAY_EVIDENCE_CALENDAR_UNKNOWN", "uint16", 512},
	{"DelayEvidenceOccupancyUnknown", "DELAY_EVIDENCE_OCCUPANCY_UNKNOWN", "uint16", 1024},
	{"DelayEvidenceGateUnknown", "DELAY_EVIDENCE_GATE_UNKNOWN", "uint16", 2048},
	{"DelayEvidenceResourceMissing", "DELAY_EVIDENCE_RESOURCE_MISSING", "uint16", 4096},
	// 超期诊断缺失域位（DelayTargetInputRow.Missing / DelayResultRow.Missing）。
	{"DelayMissingTopology", "DELAY_MISSING_TOPOLOGY", "uint16", 1},
	{"DelayMissingCalendar", "DELAY_MISSING_CALENDAR", "uint16", 2},
	{"DelayMissingDowntime", "DELAY_MISSING_DOWNTIME", "uint16", 4},
	{"DelayMissingCapacity", "DELAY_MISSING_CAPACITY", "uint16", 8},
	{"DelayMissingOccupancy", "DELAY_MISSING_OCCUPANCY", "uint16", 16},
	{"DelayMissingRelease", "DELAY_MISSING_RELEASE", "uint16", 32},
	{"DelayMissingEffort", "DELAY_MISSING_EFFORT", "uint16", 64},
	{"DelayMissingExecution", "DELAY_MISSING_EXECUTION", "uint16", 128},
	// 交期未齐原因位（DlvVerdictRow.Reasons）。
	{"DlvReasonOperationsUnscheduled", "DLV_REASON_OPERATIONS_UNSCHEDULED", "uint8", 1},
	{"DlvReasonMaterialDeferred", "DLV_REASON_MATERIAL_DEFERRED", "uint8", 2},
	{"DlvReasonSavedPlanIncomplete", "DLV_REASON_SAVED_PLAN_INCOMPLETE", "uint8", 4},
	// 交期变化种类位（DlvPairDeltaRow.ChangeKinds），从低位到高位即公开列表的先后。
	{"DlvChangeEarlier", "DLV_CHANGE_EARLIER", "uint8", 1},
	{"DlvChangeLater", "DLV_CHANGE_LATER", "uint8", 2},
	{"DlvChangeNewOverdue", "DLV_CHANGE_NEW_OVERDUE", "uint8", 4},
	{"DlvChangeRelievedOverdue", "DLV_CHANGE_RELIEVED_OVERDUE", "uint8", 8},
	{"DlvChangeCompletionImproved", "DLV_CHANGE_COMPLETION_IMPROVED", "uint8", 16},
	{"DlvChangeCompletionWorsened", "DLV_CHANGE_COMPLETION_WORSENED", "uint8", 32},
	{"DlvChangeUnchanged", "DLV_CHANGE_UNCHANGED", "uint8", 64},
	{"DlvChangeUnknown", "DLV_CHANGE_UNKNOWN", "uint8", 128},
	// 预检链路行的问题位（PfChainRow.IssueBits）：本行问题码集合按这七类归约。
	{"PfIssueWindowSkip", "PF_ISSUE_WINDOW_SKIP", "uint8", 1},
	{"PfIssuePredecessorExcluded", "PF_ISSUE_PREDECESSOR_EXCLUDED", "uint8", 2},
	{"PfIssueMachineMissing", "PF_ISSUE_MACHINE_MISSING", "uint8", 4},
	{"PfIssueOperatorMissing", "PF_ISSUE_OPERATOR_MISSING", "uint8", 8},
	{"PfIssueOperatorSkillMissing", "PF_ISSUE_OPERATOR_SKILL_MISSING", "uint8", 16},
	{"PfIssueMachineAuthorizationMissing", "PF_ISSUE_MACHINE_AUTHORIZATION_MISSING", "uint8", 32},
	{"PfIssueOther", "PF_ISSUE_OTHER", "uint8", 64},
	// 统一过程 v2 过程点标志位（ProcPointRow.Flags）。
	{"ProcPointFirstValid", "PROC_POINT_FIRST_VALID", "uint8", 1},
	{"ProcPointFirstComplete", "PROC_POINT_FIRST_COMPLETE", "uint8", 2},
	{"ProcPointStrictImprovement", "PROC_POINT_STRICT_IMPROVEMENT", "uint8", 4},
	{"ProcPointFinal", "PROC_POINT_FINAL", "uint8", 8},
}

var downtimeInputRow = &message{name: "DowntimeInputRow", allResourceFields: true, fields: []field{
	{name: "MachineIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "RowID", kind: kindI64},
}}

var taskInputRow = &message{name: "TaskInputRow", fields: []field{
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

var machineDowntimeImpactRow = &message{name: "MachineDowntimeImpactRow", fields: []field{
	{name: "MachineIdx", kind: kindU32},
	{name: "RawCount", kind: kindU32},
	{name: "MergedWindowUs", kind: kindI64},
	{name: "OverlapUs", kind: kindI64},
	{name: "OverlapPairCount", kind: kindU32},
}}

var taskDowntimeOverlapRow = &message{name: "TaskDowntimeOverlapRow", fields: []field{
	{name: "UnionOverlapUs", kind: kindI64},
	{name: "HitOffset", kind: kindU32},
	{name: "HitCount", kind: kindU32},
}}

var taskDowntimeHitRow = &message{name: "TaskDowntimeHitRow", fields: []field{
	{name: "DowntimeIdx", kind: kindU32},
	{name: "OverlapStartUs", kind: kindI64},
	{name: "OverlapEndUs", kind: kindI64},
}}

// 甘特关键链的输入：任务按下标编号，前驱与资源占用段各成一张扁平表，任务行以 Offset/Count 指向自己的那一段。
// SortRank 是宿主按永久工序身份排定的 0..N-1 排列序号，起止时刻相同的任务按它定先后；资源以 0 基下标表示。
var ganttTaskInputRow = &message{name: "GanttTaskInputRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "SortRank", kind: kindU32},
	{name: "PredOffset", kind: kindU32},
	{name: "PredCount", kind: kindU32},
	{name: "SegOffset", kind: kindU32},
	{name: "SegCount", kind: kindU32},
}}

var ganttPredecessorInputRow = &message{name: "GanttPredecessorInputRow", fields: []field{
	{name: "PredTaskIdx", kind: kindU32},
}}

var ganttSegmentInputRow = &message{name: "GanttSegmentInputRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

var ganttCriticalTaskRow = &message{name: "GanttCriticalTaskRow", fields: []field{
	{name: "TaskIdx", kind: kindU32},
}}

var ganttCriticalEdgeRow = &message{name: "GanttCriticalEdgeRow", fields: []field{
	{name: "FromTaskIdx", kind: kindU32},
	{name: "ToTaskIdx", kind: kindU32},
	{name: "EdgeKind", kind: kindU8, named: "GanttEdgeKind"},
	{name: "HasFromSegment", kind: kindBool},
	{name: "FromSegment", kind: kindU32},
	{name: "HasToSegment", kind: kindBool},
	{name: "ToSegment", kind: kindU32},
}}

// ---- 组合输出位（BitCalendarDays 起）。分组一律只给计数：组行按顺序首尾相接铺满明细表，Σ 计数 == 明细表长。

// 日历上下文：一帧一份。时段集每集 Count 段铺满 CalPeriods；分钟偏移相对策略日零点，跨零点的段 HighMin > 1440。
var calPeriodSetRow = &message{name: "CalPeriodSetRow", allResourceFields: true, fields: []field{
	{name: "Count", kind: kindU32},
}}

var calPeriodRow = &message{name: "CalPeriodRow", allResourceFields: true, fields: []field{
	{name: "LowMin", kind: kindU16},
	{name: "HighMin", kind: kindU16},
}}

// 全局日历行按 Day 严格升序，只含视界内的日。
var calGlobalDayRow = &message{name: "CalGlobalDayRow", allResourceFields: true, fields: []field{
	{name: "Day", kind: kindI32},
	{name: "Holiday", kind: kindBool},
	{name: "AllowNormal", kind: kindBool},
	{name: "AllowUrgent", kind: kindBool},
	{name: "EffBp", kind: kindU16},
	{name: "PeriodSet", kind: kindU32},
}}

// 个人日历行按 (OperatorIdx, Day) 严格升序，只含视界内的日。
var calPersonalDayRow = &message{name: "CalPersonalDayRow", allResourceFields: true, fields: []field{
	{name: "OperatorIdx", kind: kindU32},
	{name: "Day", kind: kindI32},
	{name: "Holiday", kind: kindBool},
	{name: "AllowNormal", kind: kindBool},
	{name: "AllowUrgent", kind: kindBool},
	{name: "EffBp", kind: kindU16},
	{name: "PeriodSet", kind: kindU32},
}}

// 合法完整的启用班次档：轮换日按档顺序、day_offset 0..CycleDays-1 铺满 CalShiftDays。
var calShiftProfileRow = &message{name: "CalShiftProfileRow", allResourceFields: true, fields: []field{
	{name: "AnchorDay", kind: kindI32},
	{name: "CycleDays", kind: kindU32},
}}

var calShiftDayRow = &message{name: "CalShiftDayRow", allResourceFields: true, fields: []field{
	{name: "PeriodSet", kind: kindU32},
}}

// 机台状态，日历已读时恰好 MachineCount 行。
var calMachineRow = &message{name: "CalMachineRow", allResourceFields: true, fields: []field{
	{name: "State", kind: kindU8, named: "CalResourceState"},
}}

// 人员状态、班次绑定与最大同时看机数，日历已读或携带静态目录时恰好 OperatorCount 行；Shift 不是 CalShiftProfile 时 ShiftProfileIdx 为 0；
// 在岗/停用人员 MaxMachines ∈ [1, 16]，Missing 人员 MaxMachines == 0。
var calOperatorRow = &message{name: "CalOperatorRow", allResourceFields: true, fields: []field{
	{name: "State", kind: kindU8, named: "CalResourceState"},
	{name: "Shift", kind: kindU8, named: "CalShiftBinding"},
	{name: "ShiftProfileIdx", kind: kindU32},
	{name: "MaxMachines", kind: kindU8},
}}

// 共享查询窗口 [StartUs, EndExclUs)；点窗口 StartUs == EndExclUs。
var windowInputRow = &message{name: "WindowInputRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndExclUs", kind: kindI64},
}}

// 共享安排行（行约束与占用共用）：一条落在资源上的完整未裁剪时段，StartUs == EndUs 是点事件；OpIdx 是宿主给的工序稠密秩。
var arrangementInputRow = &message{name: "ArrangementInputRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "OpIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 日历日：配置口径查询主体在策略日 [FirstDay, FirstDay+DayCount) 逐日求策略。
var calDayPolicyQueryRow = &message{name: "CalDayPolicyQueryRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "CalSubjectKind", resource: true},
	{name: "Idx", kind: kindU32, resource: true},
	{name: "FirstDay", kind: kindI32},
	{name: "DayCount", kind: kindU32},
}}

// 日历日：投影口径查询主体在 Windows[WindowIdx] 上逐自然日投影。
var calDayProjectionQueryRow = &message{name: "CalDayProjectionQueryRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "CalSubjectKind", resource: true},
	{name: "Idx", kind: kindU32, resource: true},
	{name: "WindowIdx", kind: kindU32},
}}

// 行约束：每行引用一条安排。
var rcRowInputRow = &message{name: "RcRowInputRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "PriorityUrgent", kind: kindBool},
	{name: "WipContinuation", kind: kindBool},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
}}

var rcWorkTypeInputRow = &message{name: "RcWorkTypeInputRow", allResourceFields: true, fields: []field{
	{name: "InternalAllowed", kind: kindBool},
}}

// 日历已读时恰好 MachineCount 行。
var rcMachineInputRow = &message{name: "RcMachineInputRow", allResourceFields: true, fields: []field{
	{name: "HasCapability", kind: kindBool},
}}

// (MachineIdx, WorkTypeIdx) 严格升序。
var rcMachineTypeInputRow = &message{name: "RcMachineTypeInputRow", allResourceFields: true, fields: []field{
	{name: "MachineIdx", kind: kindU32},
	{name: "WorkTypeIdx", kind: kindU32},
}}

// (OperatorIdx, MachineIdx) 严格升序。
var rcAuthorizationInputRow = &message{name: "RcAuthorizationInputRow", allResourceFields: true, fields: []field{
	{name: "OperatorIdx", kind: kindU32},
	{name: "MachineIdx", kind: kindU32},
}}

// 日历已读时恰好 OperatorCount 行。
var rcOperatorInputRow = &message{name: "RcOperatorInputRow", allResourceFields: true, fields: []field{
	{name: "SkillsDeclared", kind: kindBool},
}}

// (OperatorIdx, WorkTypeIdx) 严格升序。
var rcSkillInputRow = &message{name: "RcSkillInputRow", allResourceFields: true, fields: []field{
	{name: "OperatorIdx", kind: kindU32},
	{name: "WorkTypeIdx", kind: kindU32},
}}

// 只出 OperationCount > 0 的码，按 Code 升序。
var rcIssueCountRow = &message{name: "RcIssueCountRow", fields: []field{
	{name: "Code", kind: kindU8, named: "RcIssue"},
	{name: "OperationCount", kind: kindU32},
}}

// 占用来源：一个窗口上的一批安排；CrossWindow 表示零容量预约判定按完整未裁剪区间跨窗外扩。
var occSourceInputRow = &message{name: "OccSourceInputRow", fields: []field{
	{name: "WindowIdx", kind: kindU32},
	{name: "CrossWindow", kind: kindBool},
}}

var occRowInputRow = &message{name: "OccRowInputRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "SourceIdx", kind: kindU32},
	{name: "IsActual", kind: kindBool},
	{name: "RowRank", kind: kindU32},
	{name: "SegmentOrder", kind: kindU32},
}}

// (SourceIdx, IsOperator, ResourceIdx) 唯一。
var occSubjectInputRow = &message{name: "OccSubjectInputRow", fields: []field{
	{name: "SourceIdx", kind: kindU32},
	{name: "IsOperator", kind: kindBool, resource: true},
	{name: "ResourceIdx", kind: kindU32, resource: true},
	{name: "NeedSegments", kind: kindBool},
	{name: "NeedConflictSegments", kind: kindBool},
	{name: "NeedDayCells", kind: kindBool},
}}

// 窗口粒度出一个单元格；班次粒度只回桶边界，不出单元格，Whole 与 NeedDetails 为假。
var occQueryInputRow = &message{name: "OccQueryInputRow", fields: []field{
	{name: "SubjectIdx", kind: kindU32},
	{name: "Grain", kind: kindU8, named: "OccGrain"},
	{name: "LowUs", kind: kindI64},
	{name: "HighUs", kind: kindI64},
	{name: "Whole", kind: kindBool},
	{name: "NeedDetails", kind: kindBool},
}}

// 换型来源：一侧完整的设备占用序列，ArrangementCount 条铺满 ChgArrangements。
var chgSourceRow = &message{name: "ChgSourceRow", fields: []field{
	{name: "ArrangementCount", kind: kindU32},
}}

var chgArrangementRow = &message{name: "ChgArrangementRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "SortRank", kind: kindU32},
	{name: "OperationIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasType", kind: kindBool},
	{name: "TypeIdx", kind: kindU32},
	{name: "Kind", kind: kindU8, named: "ChgArrangementKind"},
}}

// 换型扫描：某来源在某窗口（或整条序列）下以 ScopeCount 道工序为成员范围，铺满 ChgScopeOperations。
var chgScanRow = &message{name: "ChgScanRow", fields: []field{
	{name: "SourceIdx", kind: kindU32},
	{name: "HasWindow", kind: kindBool},
	{name: "WindowIdx", kind: kindU32},
	{name: "ScopeCount", kind: kindU32},
}}

var chgScopeOperationRow = &message{name: "ChgScopeOperationRow", fields: []field{
	{name: "OperationIdx", kind: kindU32},
}}

// 交期批次：Coverage 由 Go 依 OpCount 道工序判覆盖，Settled 由宿主给定整批事实。
var dlvBatchInputRow = &message{name: "DlvBatchInputRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "DlvBatchKind"},
	{name: "DueKind", kind: kindU8, named: "DlvDueKind"},
	{name: "Uncertain", kind: kindBool},
	{name: "SavedIncomplete", kind: kindBool},
	{name: "Completion", kind: kindU8, named: "DlvCompletion"},
	{name: "Source", kind: kindU8, named: "DlvSource"},
	{name: "HasFinish", kind: kindBool},
	{name: "DeadlineUs", kind: kindI64},
	{name: "FinishUs", kind: kindI64},
	{name: "OpCount", kind: kindU32},
}}

var dlvOperationInputRow = &message{name: "DlvOperationInputRow", fields: []field{
	{name: "HasTask", kind: kindBool},
	{name: "ClosedOut", kind: kindBool},
	{name: "Deferred", kind: kindBool},
	{name: "Actual", kind: kindBool},
	{name: "FinishUs", kind: kindI64},
}}

var dlvSummaryGroupRow = &message{name: "DlvSummaryGroupRow", fields: []field{
	{name: "MemberCount", kind: kindU32},
}}

var dlvBatchRefRow = &message{name: "DlvBatchRefRow", fields: []field{
	{name: "BatchIdx", kind: kindU32},
}}

var dlvPairRow = &message{name: "DlvPairRow", fields: []field{
	{name: "BeforeIdx", kind: kindU32},
	{name: "AfterIdx", kind: kindU32},
}}

// 超期诊断来源：一个待解释排产来源的观察起点与资源成员数，铺满 DelaySourceMembers。
var delaySourceInputRow = &message{name: "DelaySourceInputRow", fields: []field{
	{name: "AnchorUs", kind: kindI64},
	{name: "MemberCount", kind: kindU32},
}}

var delaySourceMemberInputRow = &message{name: "DelaySourceMemberInputRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "IsActual", kind: kindBool},
}}

// 超期诊断目标批次：引用 DlvBatches 与 DelaySources，NodeCount 道工序铺满 DelayNodes。
var delayTargetInputRow = &message{name: "DelayTargetInputRow", fields: []field{
	{name: "DlvBatchIdx", kind: kindU32},
	{name: "SourceIdx", kind: kindU32},
	{name: "NodeCount", kind: kindU32},
	{name: "Missing", kind: kindU16},
}}

var delayNodeInputRow = &message{name: "DelayNodeInputRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "PredCount", kind: kindU32},
	{name: "GateCount", kind: kindU32},
	{name: "GroupPlusOne", kind: kindU32},
	{name: "Role", kind: kindU8, named: "DelayRole"},
	{name: "Urgent", kind: kindBool},
	{name: "HasWork", kind: kindBool},
	{name: "WorkUs", kind: kindI64},
	{name: "HasFirstStart", kind: kindBool},
	{name: "FirstStartUs", kind: kindI64},
	{name: "SegCount", kind: kindU32},
}}

var delayNodeSegmentInputRow = &message{name: "DelayNodeSegmentInputRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "IsActual", kind: kindBool},
}}

var delayPredecessorInputRow = &message{name: "DelayPredecessorInputRow", fields: []field{
	{name: "PredNodeIdx", kind: kindU32},
}}

var delayGateInputRow = &message{name: "DelayGateInputRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "DelayGateKind"},
	{name: "ReleaseUs", kind: kindI64},
}}

// 日历日输出：配置口径逐日一行（查询顺序 × 日升序），WindowCount 段铺满 CalDayPolicyWindows；Invalid 日其余列为零值。
var calDayPolicyRow = &message{name: "CalDayPolicyRow", fields: []field{
	{name: "State", kind: kindU8, named: "CalDayState"},
	{name: "DayType", kind: kindU8, named: "CalDayType"},
	{name: "EffBp", kind: kindU16},
	{name: "AllowNormal", kind: kindBool},
	{name: "AllowUrgent", kind: kindBool},
	{name: "HasPeriodSet", kind: kindBool},
	{name: "PeriodSet", kind: kindU32},
	{name: "WindowCount", kind: kindU32},
}}

// CalDayPolicyWindows 与 CalDayDowntimes 共用。
var calDaySpanRow = &message{name: "CalDaySpanRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 仅 CalDayNeedOwned 时输出，与 CalDayPolicies 逐行对齐。
var calDayOwnedRow = &message{name: "CalDayOwnedRow", fields: []field{
	{name: "OwnedUs", kind: kindI64},
}}

// 投影口径逐自然日一行（查询顺序 × 自然日升序）。PieceCount/DowntimeCount 恒为真实段数；
// CalDayPieces/CalDayDowntimes 只在 CalDayNeedPieces 时输出，此时两表长分别等于各计数之和。
var calDayNaturalDayRow = &message{name: "CalDayNaturalDayRow", fields: []field{
	{name: "Known", kind: kindBool},
	{name: "PieceCount", kind: kindU32},
	{name: "DowntimeCount", kind: kindU32},
	{name: "AvailableUs", kind: kindI64},
	{name: "EffectiveScaled", kind: kindI64},
	{name: "NormalAvailableUs", kind: kindI64},
	{name: "NormalEffectiveScaled", kind: kindI64},
	{name: "UrgentAvailableUs", kind: kindI64},
	{name: "UrgentEffectiveScaled", kind: kindI64},
	{name: "DowntimeScopeUs", kind: kindI64},
}}

var calDayPieceRow = &message{name: "CalDayPieceRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "PolicyDay", kind: kindI32},
	{name: "EffBp", kind: kindU16},
	{name: "AllowNormal", kind: kindBool},
	{name: "AllowUrgent", kind: kindBool},
	{name: "Provenance", kind: kindU8, named: "CalProvenance"},
}}

// 占用测度（µs）与计数，单元格与日格共用；HasKnownCoverage 为真当且仅当区间与已证覆盖 K 有正长交集（点区间则是该时刻落在 K 内）。
var occMeasureFields = []field{
	{name: "SpanOccupiedUs", kind: kindI64},
	{name: "SpanSummedUs", kind: kindI64},
	{name: "CapUs", kind: kindI64},
	{name: "OccupiedUs", kind: kindI64},
	{name: "LoadUs", kind: kindI64},
	{name: "SpanExcessUs", kind: kindI64},
	{name: "ConflictOverlapSpanUs", kind: kindI64},
	{name: "AvailExcessUs", kind: kindI64},
	{name: "ConflictAvailOverlapUs", kind: kindI64},
	{name: "KnownSpanUs", kind: kindI64},
	{name: "ActualUs", kind: kindI64},
	{name: "ActualOutsideUs", kind: kindI64},
	{name: "ActualUnknownUs", kind: kindI64},
	{name: "ZeroCapTrueUs", kind: kindI64},
	{name: "ZeroCapUnknownUs", kind: kindI64},
	{name: "TaskCount", kind: kindU32},
	{name: "OperationCount", kind: kindU32},
	{name: "HasKnownCoverage", kind: kindBool},
}

// 单元格：DetailCount 行铺满 OccDetails，SpanCount 行铺满 OccSpans（按单元格顺序）。
var occCellRow = &message{name: "OccCellRow", fields: append(append([]field{}, occMeasureFields...),
	field{name: "DetailCount", kind: kindU32},
	field{name: "SpanCount", kind: kindU32},
)}

// 主体日格：来源窗口第 k 个自然日片段一行。
var occDayCellRow = &message{name: "OccDayCellRow", fields: occMeasureFields}

// 与 OccSubjects 逐行对齐；三个计数分别铺满 OccDayCells、OccSegments、OccConflictSegments（按主体顺序）。
var occSubjectRow = &message{name: "OccSubjectRow", fields: []field{
	{name: "DayCellCount", kind: kindU32},
	{name: "SegmentCount", kind: kindU32},
	{name: "ConflictSegmentCount", kind: kindU32},
}}

// 与 OccQueries 逐行对齐：窗口粒度 BucketCount 为 0、按查询顺序在 OccCells 里占一行；班次粒度 BucketCount 行铺满 OccBuckets、不占 OccCells。
var occQueryRow = &message{name: "OccQueryRow", fields: []field{
	{name: "BucketCount", kind: kindU32},
}}

// 班次粒度的全部桶边界，按 (StartUs, EndUs)。
var occBucketRow = &message{name: "OccBucketRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "GroupDay", kind: kindI32},
	{name: "Placeholder", kind: kindU8, named: "OccPlaceholder"},
}}

var occDetailRow = &message{name: "OccDetailRow", fields: []field{
	{name: "OccRowIdx", kind: kindU32},
	{name: "SpanStartUs", kind: kindI64},
	{name: "SpanEndUs", kind: kindI64},
	{name: "InsideUs", kind: kindI64},
}}

// 冲突段：OpCount 行铺满 OccSpanOps（OpIdx 升序），RowCount 行铺满 OccSpanRowRanks（升序去重）。
var occSpanRow = &message{name: "OccSpanRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "OccSpanKind"},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "OpCount", kind: kindU32},
	{name: "RowCount", kind: kindU32},
}}

// OccSpanOps 与 OccConflictSegmentOps 共用。
var occOpRow = &message{name: "OccOpRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
}}

var occRowRankRow = &message{name: "OccRowRankRow", fields: []field{
	{name: "RowRank", kind: kindU32},
}}

// 扫描段：Layers 是该段上的并发工序层数。
var occSegmentRow = &message{name: "OccSegmentRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "Layers", kind: kindU32},
}}

// 冲突子段：OpCount 行铺满 OccConflictSegmentOps（OpIdx 升序）。
var occConflictSegmentRow = &message{name: "OccConflictSegmentRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "Layers", kind: kindU32},
	{name: "OpCount", kind: kindU32},
}}

// 与 ChgScans 逐行对齐；各计数按扫描顺序铺满对应输出表，安排下标都是来源内 0 基下标。
var chgScanResultRow = &message{name: "ChgScanResultRow", fields: []field{
	{name: "State", kind: kindU8, named: "ChgScanState"},
	{name: "ConflictState", kind: kindU8, named: "ChgConflictState"},
	{name: "ConsultedRowActuals", kind: kindBool},
	{name: "ConsultedBackground", kind: kindBool},
	{name: "ChangedMachineCount", kind: kindU32},
	{name: "UnknownCount", kind: kindU32},
	{name: "CoveredCount", kind: kindU32},
	{name: "EventCount", kind: kindU32},
	{name: "GapCount", kind: kindU32},
	{name: "ConflictCount", kind: kindU32},
	{name: "ConsultedCount", kind: kindU32},
}}

var chgCoveredRow = &message{name: "ChgCoveredRow", fields: []field{
	{name: "OperationIdx", kind: kindU32},
}}

var chgEventRow = &message{name: "ChgEventRow", fields: []field{
	{name: "PreviousIdx", kind: kindU32},
	{name: "CurrentIdx", kind: kindU32},
	{name: "Sequence", kind: kindU32},
	{name: "Conflict", kind: kindBool},
}}

var chgGapRow = &message{name: "ChgGapRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
	{name: "MissingMachine", kind: kindBool},
	{name: "MissingType", kind: kindBool},
}}

var chgConflictRow = &message{name: "ChgConflictRow", fields: []field{
	{name: "PreviousIdx", kind: kindU32},
	{name: "CurrentIdx", kind: kindU32},
}}

var chgConsultedRow = &message{name: "ChgConsultedRow", fields: []field{
	{name: "ArrangementIdx", kind: kindU32},
}}

// 与 DlvBatches 逐行对齐。
var dlvVerdictRow = &message{name: "DlvVerdictRow", fields: []field{
	{name: "Completion", kind: kindU8, named: "DlvCompletion"},
	{name: "Source", kind: kindU8, named: "DlvSource"},
	{name: "Risk", kind: kindU8, named: "DlvRisk"},
	{name: "Reasons", kind: kindU8},
	{name: "HasFinish", kind: kindBool},
	{name: "FinishUs", kind: kindI64},
	{name: "DelayUs", kind: kindI64},
	{name: "SlackUs", kind: kindI64},
	{name: "ScheduledCount", kind: kindU32},
	{name: "UnscheduledCount", kind: kindU32},
	{name: "DeferredCount", kind: kindU32},
	{name: "OrdinaryUnscheduledCount", kind: kindU32},
}}

// 与 DlvSummaryGroups 逐行对齐。
var dlvSummaryRow = &message{name: "DlvSummaryRow", fields: []field{
	{name: "State", kind: kindU8, named: "DlvSummaryState"},
	{name: "EligibleCount", kind: kindU32},
	{name: "ExcludedCount", kind: kindU32},
	{name: "InvalidCount", kind: kindU32},
	{name: "EvaluationCount", kind: kindU32},
	{name: "KnownCount", kind: kindU32},
	{name: "UnknownCount", kind: kindU32},
	{name: "KnownOverdueCount", kind: kindU32},
	{name: "KnownOnTimeCount", kind: kindU32},
	{name: "TardinessUs", kind: kindI64},
	{name: "CompleteCount", kind: kindU32},
	{name: "IncompleteCount", kind: kindU32},
	{name: "ClosedOutCount", kind: kindU32},
	{name: "CompletedActualCount", kind: kindU32},
	{name: "DeferredCount", kind: kindU32},
}}

// 与 DlvPairs 逐行对齐。
var dlvPairDeltaRow = &message{name: "DlvPairDeltaRow", fields: []field{
	{name: "Comparable", kind: kindBool},
	{name: "ChangeKinds", kind: kindU8},
	{name: "HasFinishDelta", kind: kindBool},
	{name: "FinishDeltaUs", kind: kindI64},
	{name: "HasDelayDelta", kind: kindBool},
	{name: "DelayDeltaUs", kind: kindI64},
}}

// 只含上榜项，按报表顺序。
var dlvOverdueItemRow = &message{name: "DlvOverdueItemRow", fields: []field{
	{name: "BatchIdx", kind: kindU32},
	{name: "Bucket", kind: kindU8, named: "DlvOverdueBucket"},
	{name: "DelayUs", kind: kindI64},
}}

// 超期诊断结果：与有诊断输出的 DelayTargets 对应，各计数铺满对应输出明细表。
var delayResultRow = &message{name: "DelayResultRow", fields: []field{
	{name: "TargetIdx", kind: kindU32},
	{name: "DelayBeforeUs", kind: kindI64},
	{name: "DelayWithinUs", kind: kindI64},
	{name: "PreAnchorFinished", kind: kindBool},
	{name: "TiedPathCount", kind: kindU32},
	{name: "BucketCount", kind: kindU32},
	{name: "ProofCount", kind: kindU32},
	{name: "FocusCount", kind: kindU32},
	{name: "Missing", kind: kindU16},
	{name: "ProvenExplainedGapUs", kind: kindI64},
	{name: "HasCalendarUnknown", kind: kindBool},
	{name: "FirstCalendarUnknownUs", kind: kindI64},
}}

var delayBucketRow = &message{name: "DelayBucketRow", fields: []field{
	{name: "Phase", kind: kindU8, named: "DelayPhase"},
	{name: "Evidence", kind: kindU16},
	{name: "DurationUs", kind: kindI64},
}}

var delayProofRow = &message{name: "DelayProofRow", fields: []field{
	{name: "NodeIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "Kind", kind: kindU8, named: "DelayProofKind"},
	{name: "BarrierMask", kind: kindU16},
}}

var delayFocusRow = &message{name: "DelayFocusRow", fields: []field{
	{name: "NodeIdx", kind: kindU32},
	{name: "Kind", kind: kindU8, named: "DelayFocusKind"},
	{name: "StartUs", kind: kindI64},
	{name: "AtUs", kind: kindI64},
	{name: "Evidence", kind: kindU16},
	{name: "ActiveCount", kind: kindU32},
	{name: "CapLimit", kind: kindU8},
	{name: "MemberCount", kind: kindU32},
	{name: "ArrangementIdx", kind: kindU32},
}}

var delayFocusMemberRow = &message{name: "DelayFocusMemberRow", fields: []field{
	{name: "Index", kind: kindU32},
}}

var projectRequest = &message{name: "ProjectRequest", fields: []field{
	{name: "OutputMask", kind: kindU16},
	{name: "Mode", kind: kindU8, named: "ProjectMode"},
	{name: "MaxIntersections", kind: kindU32},
	{name: "MachineCount", kind: kindU32, resource: true},
	{name: "OperatorCount", kind: kindU32, resource: true},
	{name: "WindowStartUs", kind: kindI64},
	{name: "WindowEndExclUs", kind: kindI64},
	{name: "Downtimes", kind: kindList, row: downtimeInputRow, resource: true},
	{name: "Tasks", kind: kindList, row: taskInputRow},
	{name: "GanttTasks", kind: kindList, row: ganttTaskInputRow},
	{name: "GanttPredecessors", kind: kindList, row: ganttPredecessorInputRow},
	{name: "GanttSegments", kind: kindList, row: ganttSegmentInputRow},
	{name: "CalUnread", kind: kindBool},
	{name: "CalDayNeedPieces", kind: kindBool},
	{name: "CalDayNeedOwned", kind: kindBool},
	{name: "CalFirstDay", kind: kindI32, resource: true},
	{name: "CalLastDay", kind: kindI32, resource: true},
	{name: "CalDefaultPeriodSet", kind: kindU32, resource: true},
	{name: "RcWindowIdx", kind: kindU32},
	{name: "RcEndIncludesPoint", kind: kindBool},
	{name: "ChgOperationCount", kind: kindU32},
	{name: "DlvAsOfUs", kind: kindI64},
	{name: "CalPeriodSets", kind: kindList, row: calPeriodSetRow, resource: true},
	{name: "CalPeriods", kind: kindList, row: calPeriodRow, resource: true},
	{name: "CalGlobalDays", kind: kindList, row: calGlobalDayRow, resource: true},
	{name: "CalPersonalDays", kind: kindList, row: calPersonalDayRow, resource: true},
	{name: "CalShiftProfiles", kind: kindList, row: calShiftProfileRow, resource: true},
	{name: "CalShiftDays", kind: kindList, row: calShiftDayRow, resource: true},
	{name: "CalMachines", kind: kindList, row: calMachineRow, resource: true},
	{name: "CalOperators", kind: kindList, row: calOperatorRow, resource: true},
	{name: "Windows", kind: kindList, row: windowInputRow},
	{name: "Arrangements", kind: kindList, row: arrangementInputRow},
	{name: "CalDayPolicyQueries", kind: kindList, row: calDayPolicyQueryRow, resource: true},
	{name: "CalDayProjectionQueries", kind: kindList, row: calDayProjectionQueryRow, resource: true},
	{name: "RcRows", kind: kindList, row: rcRowInputRow},
	{name: "RcWorkTypes", kind: kindList, row: rcWorkTypeInputRow, resource: true},
	{name: "RcMachines", kind: kindList, row: rcMachineInputRow, resource: true},
	{name: "RcMachineTypes", kind: kindList, row: rcMachineTypeInputRow, resource: true},
	{name: "RcAuthorizations", kind: kindList, row: rcAuthorizationInputRow, resource: true},
	{name: "RcOperators", kind: kindList, row: rcOperatorInputRow, resource: true},
	{name: "RcSkills", kind: kindList, row: rcSkillInputRow, resource: true},
	{name: "OccSources", kind: kindList, row: occSourceInputRow},
	{name: "OccRows", kind: kindList, row: occRowInputRow},
	{name: "OccSubjects", kind: kindList, row: occSubjectInputRow, resource: true},
	{name: "OccQueries", kind: kindList, row: occQueryInputRow},
	{name: "ChgSources", kind: kindList, row: chgSourceRow},
	{name: "ChgArrangements", kind: kindList, row: chgArrangementRow},
	{name: "ChgScans", kind: kindList, row: chgScanRow},
	{name: "ChgScopeOperations", kind: kindList, row: chgScopeOperationRow},
	{name: "DlvBatches", kind: kindList, row: dlvBatchInputRow},
	{name: "DlvOperations", kind: kindList, row: dlvOperationInputRow},
	{name: "DlvSummaryGroups", kind: kindList, row: dlvSummaryGroupRow},
	{name: "DlvSummaryMembers", kind: kindList, row: dlvBatchRefRow},
	{name: "DlvPairs", kind: kindList, row: dlvPairRow},
	{name: "DlvOverdueMembers", kind: kindList, row: dlvBatchRefRow},
	{name: "DelaySources", kind: kindList, row: delaySourceInputRow},
	{name: "DelaySourceMembers", kind: kindList, row: delaySourceMemberInputRow},
	{name: "DelayTargets", kind: kindList, row: delayTargetInputRow},
	{name: "DelayNodes", kind: kindList, row: delayNodeInputRow},
	{name: "DelayNodeSegments", kind: kindList, row: delayNodeSegmentInputRow},
	{name: "DelayPredecessors", kind: kindList, row: delayPredecessorInputRow},
	{name: "DelayGates", kind: kindList, row: delayGateInputRow},
}}

var projectResponse = &message{name: "ProjectResponse", fields: []field{
	{name: "LimitExceeded", kind: kindBool},
	{name: "MachineImpacts", kind: kindList, row: machineDowntimeImpactRow},
	{name: "TaskOverlaps", kind: kindList, row: taskDowntimeOverlapRow},
	{name: "TaskHits", kind: kindList, row: taskDowntimeHitRow},
	{name: "GanttCriticalTasks", kind: kindList, row: ganttCriticalTaskRow},
	{name: "GanttCriticalEdges", kind: kindList, row: ganttCriticalEdgeRow},
	{name: "CalDayPolicies", kind: kindList, row: calDayPolicyRow},
	{name: "CalDayPolicyWindows", kind: kindList, row: calDaySpanRow},
	{name: "CalDayOwned", kind: kindList, row: calDayOwnedRow},
	{name: "CalDayNaturalDays", kind: kindList, row: calDayNaturalDayRow},
	{name: "CalDayPieces", kind: kindList, row: calDayPieceRow},
	{name: "CalDayDowntimes", kind: kindList, row: calDaySpanRow},
	{name: "RcIssueCounts", kind: kindList, row: rcIssueCountRow},
	{name: "OccSubjectFacts", kind: kindList, row: occSubjectRow},
	{name: "OccQueryFacts", kind: kindList, row: occQueryRow},
	{name: "OccBuckets", kind: kindList, row: occBucketRow},
	{name: "OccCells", kind: kindList, row: occCellRow},
	{name: "OccDayCells", kind: kindList, row: occDayCellRow},
	{name: "OccDetails", kind: kindList, row: occDetailRow},
	{name: "OccSpans", kind: kindList, row: occSpanRow},
	{name: "OccSpanOps", kind: kindList, row: occOpRow},
	{name: "OccSpanRowRanks", kind: kindList, row: occRowRankRow},
	{name: "OccSegments", kind: kindList, row: occSegmentRow},
	{name: "OccConflictSegments", kind: kindList, row: occConflictSegmentRow},
	{name: "OccConflictSegmentOps", kind: kindList, row: occOpRow},
	{name: "ChgScanResults", kind: kindList, row: chgScanResultRow},
	{name: "ChgCovered", kind: kindList, row: chgCoveredRow},
	{name: "ChgEvents", kind: kindList, row: chgEventRow},
	{name: "ChgGaps", kind: kindList, row: chgGapRow},
	{name: "ChgConflicts", kind: kindList, row: chgConflictRow},
	{name: "ChgConsulted", kind: kindList, row: chgConsultedRow},
	{name: "DlvVerdicts", kind: kindList, row: dlvVerdictRow},
	{name: "DlvSummaries", kind: kindList, row: dlvSummaryRow},
	{name: "DlvPairDeltas", kind: kindList, row: dlvPairDeltaRow},
	{name: "DlvOverdueItems", kind: kindList, row: dlvOverdueItemRow},
	{name: "DelayResults", kind: kindList, row: delayResultRow},
	{name: "DelayBuckets", kind: kindList, row: delayBucketRow},
	{name: "DelayProofs", kind: kindList, row: delayProofRow},
	{name: "DelayFocuses", kind: kindList, row: delayFocusRow},
	{name: "DelayFocusMembers", kind: kindList, row: delayFocusMemberRow},
}}

// ---- CMD_EVALUATE：一帧一种 EvalMode，只带本模式的表，其余表一律为空。机台、人员索引都指向本帧目录
// （机台 [0, MachineCount)、人员 [0, OperatorCount)），只由 internal/model 准入并翻译成 ResourceID。

// 资质查询：QualPlanned 核设备与人员资格四项，QualProtected 核受保护行的原设备、人员身份，QualExternal 核外协是否占内部
// 资源。无工种、无设备、无人员时对应索引为 0。
var evalQualQueryRow = &message{name: "EvalQualQueryRow", allResourceFields: true, fields: []field{
	{name: "Kind", kind: kindU8, named: "QualKind"},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool},
	{name: "MachineIdx", kind: kindU32},
	{name: "HasOperator", kind: kindBool},
	{name: "OperatorIdx", kind: kindU32},
}}

// 工时判定：DurSubjectOperator 从 StartUs 按 OperatorIdx 人员日历推 WorkUs 有效工时（0 是点事件）；DurSubjectGlobal 是
// 永久人员已删除的自制工序，按全局工作日历推；DurSubjectExternal 是外协，按自然时长 WorkUs。后两者 OperatorIdx 为 0。
var evalDurQueryRow = &message{name: "EvalDurQueryRow", fields: []field{
	{name: "Subject", kind: kindU8, named: "DurSubject", resource: true},
	{name: "Urgent", kind: kindBool},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "WorkUs", kind: kindI64},
}}

// 停机查询：正时长占机区间 [StartUs, EndUs) 是否与该设备停机重叠。
var evalDowntimeQueryRow = &message{name: "EvalDowntimeQueryRow", allResourceFields: true, fields: []field{
	{name: "MachineIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 下界查询：StartUs 早于 BoundUs 即违反。
var evalBoundQueryRow = &message{name: "EvalBoundQueryRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "BoundUs", kind: kindI64},
}}

// 直接前序边：前 PredRowEdgeCount 条的目标是草稿行，其后是已实际开工的无槽工序；TargetStartUs 是目标的拓扑起点或实际
// 开工，HasBound 时 BoundFinishUs 是该前序对目标组的完工下界。
var evalPredEdgeRow = &message{name: "EvalPredEdgeRow", fields: []field{
	{name: "TargetStartUs", kind: kindI64},
	{name: "Presence", kind: kindU8, named: "PredPresence"},
	{name: "HasBound", kind: kindBool},
	{name: "BoundFinishUs", kind: kindI64},
}}

// 计数行：每组 Count 行按顺序首尾相接铺满对应明细表。
var evalCountRow = &message{name: "EvalCountRow", fields: []field{
	{name: "Count", kind: kindU32},
}}

var evalSpanRow = &message{name: "EvalSpanRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 试调占用段：试调角色的 TaskIdx 是试调行号，其余角色为 0；设备、人员各自可缺，缺的一侧不占。
var evalOccIntervalRow = &message{name: "EvalOccIntervalRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "OperationIdx", kind: kindU32},
	{name: "Role", kind: kindU8, named: "OccRole"},
	{name: "TaskIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 资源持有者：工序 OperationIdx 在恰好一种资源（设备或人员）上释放未知或实际占用时间不完整。
var evalOccHolderRow = &message{name: "EvalOccHolderRow", fields: []field{
	{name: "Kind", kind: kindU8, named: "OccHold"},
	{name: "OperationIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 释放核对：一条自制试调行当前侧要用的、仍在现场的设备与人员。
var evalOccCheckRow = &message{name: "EvalOccCheckRow", fields: []field{
	{name: "TaskIdx", kind: kindU32},
	{name: "OperationIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 采用占用段：候选计划段（IsHistory 为 false）与历史实占段，落在各自的设备、人员时间轴上。
var evalAdoptSegmentRow = &message{name: "EvalAdoptSegmentRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "IsHistory", kind: kindBool},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 调整：按请求开工 StartUs 估一条安排、不提前开工；外协 WorkUs 是周期（OperatorIdx 为 0），自制 WorkUs 为 0 是点事件。
var evalAdjustmentRow = &message{name: "EvalAdjustmentRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "External", kind: kindBool},
	{name: "Urgent", kind: kindBool},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "WorkUs", kind: kindI64},
}}

// 顺延行：拖动行所在批次的全部有效行（含拖动行，按草稿行序）。拖动行只读 OpIdx 与当前区间，估时取 Adjustments[0]；
// 其余行的 Blocked 表示宿主准入（保护、资源、工时）已拒绝它。
var evalCascadeRow = &message{name: "EvalCascadeRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "CurStartUs", kind: kindI64},
	{name: "CurEndUs", kind: kindI64},
	{name: "FinishUs", kind: kindI64},
	{name: "SettledStartUs", kind: kindI64},
	{name: "Protected", kind: kindBool},
	{name: "Blocked", kind: kindBool},
	{name: "External", kind: kindBool},
	{name: "Urgent", kind: kindBool},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "WorkUs", kind: kindI64},
	{name: "HasPause", kind: kindBool},
	{name: "PauseReleaseUs", kind: kindI64},
}}

// 顺延工序：批次前序图的全部工序（按图序），每道 PredCount 条直接前序（CascadeOps 下标）铺满 CascadePreds；HasStarted 时
// StartedAtUs 是该工序的首次实际开工。
var evalCascadeOpRow = &message{name: "EvalCascadeOpRow", fields: []field{
	{name: "HasGroup", kind: kindBool},
	{name: "GroupIdx", kind: kindU32},
	{name: "PredCount", kind: kindU32},
	{name: "HasOutsideEnd", kind: kindBool},
	{name: "OutsideEndUs", kind: kindI64},
	{name: "HasStarted", kind: kindBool},
	{name: "StartedAtUs", kind: kindI64},
}}

var evalIndexRow = &message{name: "EvalIndexRow", fields: []field{
	{name: "Idx", kind: kindU32},
}}

var evalQualViolationRow = &message{name: "EvalQualViolationRow", fields: []field{
	{name: "QueryIdx", kind: kindU32},
	{name: "Code", kind: kindU8, named: "ViolationCode"},
}}

var evalDurVerdictRow = &message{name: "EvalDurVerdictRow", fields: []field{
	{name: "Verdict", kind: kindU8, named: "DurationVerdict"},
}}

// 前序问题：Idx 是 PredEdges 下标；ViolationExternalGroupSplit 的 Idx 是 SplitMembers 下标（与组内前一名成员不同周期）。
var evalPredIssueRow = &message{name: "EvalPredIssueRow", fields: []field{
	{name: "Code", kind: kindU8, named: "ViolationCode"},
	{name: "Idx", kind: kindU32},
}}

var evalOccIssueRow = &message{name: "EvalOccIssueRow", fields: []field{
	{name: "Code", kind: kindU8, named: "ViolationCode"},
	{name: "HasTask", kind: kindBool},
	{name: "TaskIdx", kind: kindU32},
	{name: "HasRelated", kind: kindBool},
	{name: "RelatedTaskIdx", kind: kindU32},
}}

// 调整结果：AdjustApplied 时安排区间是 [请求 StartUs, EndUs)，估算区间是 [EstStartUs, EndUs)；其余结果两列为 0。
var evalAdjustResultRow = &message{name: "EvalAdjustResultRow", fields: []field{
	{name: "Outcome", kind: kindU8, named: "AdjustOutcome"},
	{name: "EstStartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 顺延套用：按套用先后列出被顺延重估的行与它的新区间，每行都是一处改动。
var evalCascadeAppliedRow = &message{name: "EvalCascadeAppliedRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

var evalRequest = &message{name: "EvalRequest", fields: []field{
	{name: "Mode", kind: kindU8, named: "EvalMode"},
	{name: "MachineCount", kind: kindU32, resource: true},
	{name: "OperatorCount", kind: kindU32, resource: true},
	{name: "CalFirstDay", kind: kindI32, resource: true},
	{name: "CalLastDay", kind: kindI32, resource: true},
	{name: "CalDefaultPeriodSet", kind: kindU32, resource: true},
	{name: "MaxOccupancyIssues", kind: kindU32},
	{name: "OccResourceUnknown", kind: kindBool},
	{name: "PredRowEdgeCount", kind: kindU32},
	{name: "CascadePrimaryRow", kind: kindU32},
	// CascadePrimaryUnchanged：拖动行所选设备与人员的永久身份没换（只变工时依据不算换）；新区间又等于当前区间时不顺延。
	{name: "CascadePrimaryUnchanged", kind: kindBool},
	{name: "CalPeriodSets", kind: kindList, row: calPeriodSetRow, resource: true},
	{name: "CalPeriods", kind: kindList, row: calPeriodRow, resource: true},
	{name: "CalGlobalDays", kind: kindList, row: calGlobalDayRow, resource: true},
	{name: "CalPersonalDays", kind: kindList, row: calPersonalDayRow, resource: true},
	{name: "CalShiftProfiles", kind: kindList, row: calShiftProfileRow, resource: true},
	{name: "CalShiftDays", kind: kindList, row: calShiftDayRow, resource: true},
	{name: "CalMachines", kind: kindList, row: calMachineRow, resource: true},
	{name: "CalOperators", kind: kindList, row: calOperatorRow, resource: true},
	{name: "Downtimes", kind: kindList, row: downtimeInputRow, resource: true},
	{name: "QualMachineTypes", kind: kindList, row: rcMachineTypeInputRow, resource: true},
	{name: "QualAuthorizations", kind: kindList, row: rcAuthorizationInputRow, resource: true},
	{name: "QualOperators", kind: kindList, row: rcOperatorInputRow, resource: true},
	{name: "QualSkills", kind: kindList, row: rcSkillInputRow, resource: true},
	{name: "QualQueries", kind: kindList, row: evalQualQueryRow, resource: true},
	{name: "DurQueries", kind: kindList, row: evalDurQueryRow, resource: true},
	{name: "DowntimeQueries", kind: kindList, row: evalDowntimeQueryRow, resource: true},
	{name: "BoundQueries", kind: kindList, row: evalBoundQueryRow},
	{name: "PredEdges", kind: kindList, row: evalPredEdgeRow},
	{name: "SplitGroups", kind: kindList, row: evalCountRow},
	{name: "SplitMembers", kind: kindList, row: evalSpanRow},
	{name: "OccIntervals", kind: kindList, row: evalOccIntervalRow},
	{name: "OccHolders", kind: kindList, row: evalOccHolderRow},
	{name: "OccChecks", kind: kindList, row: evalOccCheckRow},
	{name: "AdoptSegments", kind: kindList, row: evalAdoptSegmentRow},
	{name: "Adjustments", kind: kindList, row: evalAdjustmentRow},
	{name: "CascadeRows", kind: kindList, row: evalCascadeRow},
	{name: "CascadeOps", kind: kindList, row: evalCascadeOpRow},
	{name: "CascadePreds", kind: kindList, row: evalIndexRow},
}}

var evalResponse = &message{name: "EvalResponse", fields: []field{
	{name: "OccLimitExceeded", kind: kindBool},
	{name: "AdoptOverlap", kind: kindBool},
	{name: "CascadeBlocked", kind: kindBool},
	{name: "CascadeBlockKind", kind: kindU8, named: "CascadeBlock"},
	{name: "CascadeBlockIdx", kind: kindU32},
	{name: "QualViolations", kind: kindList, row: evalQualViolationRow},
	{name: "DurVerdicts", kind: kindList, row: evalDurVerdictRow},
	{name: "DowntimeHits", kind: kindList, row: evalIndexRow},
	{name: "BoundViolations", kind: kindList, row: evalIndexRow},
	{name: "PredIssues", kind: kindList, row: evalPredIssueRow},
	{name: "OccIssues", kind: kindList, row: evalOccIssueRow},
	{name: "AdjustResults", kind: kindList, row: evalAdjustResultRow},
	{name: "CascadeApplied", kind: kindList, row: evalCascadeAppliedRow},
}}

// ---- CMD_PREFLIGHT：一帧一种 PreflightMode，只带本模式的表，其余表一律为空。机台、人员下标指向本帧目录（机台 [0,
// MachineCount)、人员 [0, OperatorCount)，各按永久键升序），工种下标指向本帧工种目录（按永久键升序）；机人、资质、停机字段只由
// internal/model 准入并翻译成 ResourceID。时间是整数微秒（本地无时区时刻按纪元微秒），日是纪元日。
//
// 工序表 PfOps 是两模式共用的对齐工序清单：Evaluate 是排产检查的全部任务行（按任务行顺序），DiagnoseSkipped 是目标批次的全部
// 处置行（按处置行顺序）。PfChain 与 PfFixed 存在时与 PfOps 逐行对齐。

var pfIndexRow = &message{name: "PfIndexRow", fields: []field{
	{name: "Idx", kind: kindU32},
}}

// 工序：OpID 是工序主键；RefRank 是工序永久编号（字符串）在本表里的升序名次，OrderRank 是 (批次号, 工序号, OpID) 的升序名次，
// 两者各是 0..n-1 的排列；PredCount 条直接前道（PfOps 下标，按宿主前道列表顺序）铺满 PfPreds，每条前道的 OrderRank 小于本行；
// HasGroup 时 GroupIdx 是本行所在合并外协组（同组同值）。
var pfOpRow = &message{name: "PfOpRow", fields: []field{
	{name: "OpID", kind: kindI64},
	{name: "Seq", kind: kindI64},
	{name: "RefRank", kind: kindU32},
	{name: "OrderRank", kind: kindU32},
	{name: "HasGroup", kind: kindBool},
	{name: "GroupIdx", kind: kindU32},
	{name: "PredCount", kind: kindU32},
}}

// 链路行（Evaluate、DiagnoseSkipped）：Status 与 IssueBits 是宿主分类后的输入状态与问题位（PfIssue*）；External 是本序外协；
// Urgent 是急件批次；Mandatory 是受保护且必出的种子行（续占、合并外协组实际周期、或已完工且数据有效）；工种与预设设备、人员
// 取工序资料；SlotWorkUs 是本序这次的自制占槽标准工时（不占槽为 0）；ReleaseUs 是自身放行（排产起点、齐套日零点、物料到齐日
// 零点与暂停放行取最晚）；ExtCycleUs 是外协周期（没有为 0）；HasReadyDay/HasMaterialDay 只在核齐套时给出有效齐套日与物料到齐日。
var pfChainRow = &message{name: "PfChainRow", fields: []field{
	{name: "Status", kind: kindU8, named: "PfStatus"},
	{name: "IssueBits", kind: kindU8},
	{name: "External", kind: kindBool},
	{name: "Urgent", kind: kindBool},
	{name: "Mandatory", kind: kindBool},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "SlotWorkUs", kind: kindI64},
	{name: "ReleaseUs", kind: kindI64},
	{name: "ExtCycleUs", kind: kindI64},
	{name: "HasReadyDay", kind: kindBool},
	{name: "ReadyDay", kind: kindI32},
	{name: "HasMaterialDay", kind: kindBool},
	{name: "MaterialDay", kind: kindI32},
}}

// 执行处置（Evaluate）：每道已有报工的工序一行，按工序主键（PfOps[OpIdx].OpID）严格升序。已完工 [StartUs, EndUs) 是实际
// 开完工，续占是 [尾段起点, 预计完工)；台账已确认完工而重排处置未证（PfLedgerConfirmedUnresolved）时 EndUs 是确认完工、StartUs
// 为 0，只给保留种子前道完工下界、不作固定端点；暂停与其余未定为 0。HasFirstStart 时 FirstStartUs 是首次实际开工；续占恰好带
// 实际设备与人员，其余没有；SegCount 段历史正时长段按顺序铺满 PfFrozenSegs。
var pfLedgerRow = &message{name: "PfLedgerRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "Kind", kind: kindU8, named: "PfLedgerKind"},
	{name: "HasFirstStart", kind: kindBool},
	{name: "FirstStartUs", kind: kindI64},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "SegCount", kind: kindU32},
}}

var pfFrozenSegRow = &message{name: "PfFrozenSegRow", fields: []field{
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 合并外协组按实际周期推导的未报工成员（Evaluate），按 OpIdx 严格升序。
var pfCycleRow = &message{name: "PfCycleRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 保留种子（Evaluate），按宿主种子顺序，OpIdx 互不相同：[StartUs, EndUs) 与设备、人员是原安排；External 是工序现在为外协（保留
// 安排的来源恒取自工序现在的来源，与本序链路行一致），否则为自制、要核计划资质；自制种子有目录内的设备与人员、起止不倒置，外协
// 种子没有资源、为正长；工种取工序现在的工种；FieldGaps 是工序资料有缺口；MaterialBlocked
// 是齐套检查有阶段问题，HasMaterialDay 时 MaterialDay 是本序物料到齐日，HasReadyDay 时 ReadyDay 是核齐套时的有效齐套日；Urgent 是
// 急件批次；WorkUs 是自制原安排的目标数量标准工时（0 是零工时点事件），外协原安排为 0（外协只核起日、前道、资料、物料与齐套）。
var pfSeedRow = &message{name: "PfSeedRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "Source", kind: kindU8, named: "PfSeedSource"},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "External", kind: kindBool},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "FieldGaps", kind: kindBool},
	{name: "MaterialBlocked", kind: kindBool},
	{name: "HasMaterialDay", kind: kindBool},
	{name: "MaterialDay", kind: kindI32},
	{name: "HasReadyDay", kind: kindBool},
	{name: "ReadyDay", kind: kindI32},
	{name: "Urgent", kind: kindBool},
	{name: "WorkUs", kind: kindI64},
}}

// 范围外实际占用（Evaluate）：所选范围外工序在一台设备与一名人员上的实际正时长段。
var pfOutsideRow = &message{name: "PfOutsideRow", fields: []field{
	{name: "OpID", kind: kindI64},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 范围外未证占用区间的设备、人员（Evaluate、DiagnoseSkipped），各按下标严格升序。
var pfUnprovenMachineRow = &message{name: "PfUnprovenMachineRow", fields: []field{
	{name: "MachineIdx", kind: kindU32, resource: true},
}}

var pfUnprovenOperatorRow = &message{name: "PfUnprovenOperatorRow", fields: []field{
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 跳过诊断的固定窗（DiagnoseSkipped，与 PfOps 对齐）：Seeded 时本行是保留种子、SeedEndUs 是它的原安排完工；HasRelease 时
// ReleaseUs 是可达固定前道的异组最晚完工；HasFinishBy 时 FinishByUs 是可达固定后道的异组最早首开。
var pfFixedRow = &message{name: "PfFixedRow", fields: []field{
	{name: "Seeded", kind: kindBool},
	{name: "SeedEndUs", kind: kindI64},
	{name: "HasRelease", kind: kindBool},
	{name: "ReleaseUs", kind: kindI64},
	{name: "HasFinishBy", kind: kindBool},
	{name: "FinishByUs", kind: kindI64},
}}

// 终态（Evaluate，与 PfOps 对齐）：资源准入与前道排除传播后的状态；Held 是本行保留标记仍在（非合并外协推导成员的保留种子、
// 且未被准入阻断或传播跳过）。
var pfRowStateRow = &message{name: "PfRowStateRow", fields: []field{
	{name: "Status", kind: kindU8, named: "PfStatus"},
	{name: "Held", kind: kindBool},
}}

// 准入问题（Evaluate）：先按任务行顺序列资源准入阻断（含受保护续占行的未证占用），再按传播顺序列前道排除；RelatedIdx 只在
// PfAdmitPredecessorExcluded 时是触发它的前道（PfOps 下标），其余为 0。
var pfAdmitIssueRow = &message{name: "PfAdmitIssueRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "Kind", kind: kindU8, named: "PfAdmitKind"},
	{name: "RelatedIdx", kind: kindU32},
}}

// 保留原安排问题（S0，CMD_PREFLIGHT 与 CMD_SOLVE 共用）：一条保留原安排按 model.HeldProblem 判出的首个问题。HeldIdx 与
// RelatedOpIdx 在 CMD_PREFLIGHT 里是 PfSeeds 与 PfOps 下标，在 CMD_SOLVE 里是 SolveFills 与 SolveOps 下标。PfSeedPredecessorFinish
// 的 RelatedOpIdx 是那道前道、AtUs 是它的完工、PredBasis 是完工依据（确认完工、在制续占预计完工或合并外协组实际周期）；
// PfSeedResourceInvalid 的 Gaps 按位 (1 << ViolationCode) 记计划资质问题；PfSeedDowntimeConflict 的 [AtUs, UntilUs) 是相交的首段
// 合并停机；PfSeedPointConflict 的 AtUs 是最早可开工时刻；其余列为 0。
var heldIssueRow = &message{name: "HeldIssueRow", fields: []field{
	{name: "HeldIdx", kind: kindU32},
	{name: "Code", kind: kindU8, named: "PfSeedCode"},
	{name: "Gaps", kind: kindU8},
	{name: "RelatedOpIdx", kind: kindU32},
	{name: "AtUs", kind: kindI64},
	{name: "UntilUs", kind: kindI64},
	{name: "PredBasis", kind: kindU8, named: "PfFinishBasis"},
}}

// 续占尾段停机（Evaluate，model 名下）：按工序主键升序，正时长尾段与该设备停机并集相交的首段 [StartUs, EndUs)。
var pfTailDowntimeRow = &message{name: "PfTailDowntimeRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 资源重叠归责（Evaluate）：按资源（ResourceID 升序）与扫描先后列出；BlamedIdx 是被归责的计划段工序（PfOps 下标）；对照段是
// 历史实占时 OtherIdx 为 0，否则是对照的计划段工序；ResourceIdx 是冲突所在资源的 ResourceID。
var pfScanConflictRow = &message{name: "PfScanConflictRow", fields: []field{
	{name: "BlamedIdx", kind: kindU32},
	{name: "OtherIsHistory", kind: kindBool},
	{name: "OtherIdx", kind: kindU32},
	{name: "OtherStartUs", kind: kindI64},
	{name: "OtherEndUs", kind: kindI64},
	{name: "ResourceIdx", kind: kindU32},
}}

// 必出种子前道被跳过（Evaluate，按 (批次号, 工序号, OpID) 顺序）：SeedRowIdx 是最近的下游必出种子行与它的固定依据。
var pfMandatorySkipRow = &message{name: "PfMandatorySkipRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "SeedRowIdx", kind: kindU32},
	{name: "SeedBasis", kind: kindU8, named: "FixedBasis"},
}}

// 固定后道倒置（Evaluate，按 (批次号, 工序号, OpID) 顺序）：已开工行 RowIdx 的首开 StartUs 早于可达异组固定前道的完工；StartBasis
// 是首开依据（实际执行、暂停工序或合并外协组同组报工）。
var pfOrderViolationRow = &message{name: "PfOrderViolationRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "StartBasis", kind: kindU8, named: "FixedBasis"},
	{name: "PredRowIdx", kind: kindU32},
	{name: "PredFinishUs", kind: kindI64},
	{name: "PredBasis", kind: kindU8, named: "PfFinishBasis"},
}}

// 待排前道赶不上固定后道（Evaluate，按 (批次号, 工序号, OpID) 顺序）：LowerUs 是本行最早开工下界，SuccRowIdx 是可达异组最早
// 固定后道；SuccBasis 为 FixedBasisPaused（后道为暂停工序）时 SeedRowIdx 是另一道下游必出种子，否则 SeedRowIdx 与 SeedBasis 为 0。
var pfWindowBlockRow = &message{name: "PfWindowBlockRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "LowerUs", kind: kindI64},
	{name: "SuccRowIdx", kind: kindU32},
	{name: "SuccStartUs", kind: kindI64},
	{name: "SuccBasis", kind: kindU8, named: "FixedBasis"},
	{name: "SeedRowIdx", kind: kindU32},
	{name: "SeedBasis", kind: kindU8, named: "FixedBasis"},
}}

// 暂停后道部分结果提醒（Evaluate，顺序同上）。
var pfPausedWarningRow = &message{name: "PfPausedWarningRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "LowerUs", kind: kindI64},
	{name: "SuccRowIdx", kind: kindU32},
	{name: "SuccStartUs", kind: kindI64},
}}

// 跳过工序扩窗硬因（DiagnoseSkipped，按发现先后，每行至多一条）。
var pfHardReasonRow = &message{name: "PfHardReasonRow", fields: []field{
	{name: "RowIdx", kind: kindU32},
	{name: "Reason", kind: kindU8, named: "PfHardReason"},
}}

// 请求标量：WindowStartUs 是排产起点；WindowEndExclUs 是排产止日次日零点，只在 EvaluateCapacity 时非 0；AutoAssign 是缺资源
// 按自动派工（Evaluate、DiagnoseSkipped）；EvaluateCapacity 是要算有界名义产能概览（Evaluate）。
var preflightRequest = &message{name: "PreflightRequest", fields: []field{
	{name: "Mode", kind: kindU8, named: "PreflightMode"},
	{name: "MachineCount", kind: kindU32, resource: true},
	{name: "OperatorCount", kind: kindU32, resource: true},
	{name: "CalFirstDay", kind: kindI32, resource: true},
	{name: "CalLastDay", kind: kindI32, resource: true},
	{name: "CalDefaultPeriodSet", kind: kindU32, resource: true},
	{name: "WindowStartUs", kind: kindI64},
	{name: "WindowEndExclUs", kind: kindI64},
	{name: "AutoAssign", kind: kindBool},
	{name: "EvaluateCapacity", kind: kindBool},
	{name: "CalPeriodSets", kind: kindList, row: calPeriodSetRow, resource: true},
	{name: "CalPeriods", kind: kindList, row: calPeriodRow, resource: true},
	{name: "CalGlobalDays", kind: kindList, row: calGlobalDayRow, resource: true},
	{name: "CalPersonalDays", kind: kindList, row: calPersonalDayRow, resource: true},
	{name: "CalShiftProfiles", kind: kindList, row: calShiftProfileRow, resource: true},
	{name: "CalShiftDays", kind: kindList, row: calShiftDayRow, resource: true},
	{name: "CalMachines", kind: kindList, row: calMachineRow, resource: true},
	{name: "CalOperators", kind: kindList, row: calOperatorRow, resource: true},
	{name: "Downtimes", kind: kindList, row: downtimeInputRow, resource: true},
	{name: "QualMachineTypes", kind: kindList, row: rcMachineTypeInputRow, resource: true},
	{name: "QualAuthorizations", kind: kindList, row: rcAuthorizationInputRow, resource: true},
	{name: "QualOperators", kind: kindList, row: rcOperatorInputRow, resource: true},
	{name: "QualSkills", kind: kindList, row: rcSkillInputRow, resource: true},
	{name: "PfOps", kind: kindList, row: pfOpRow},
	{name: "PfPreds", kind: kindList, row: pfIndexRow},
	{name: "PfChain", kind: kindList, row: pfChainRow},
	{name: "PfLedger", kind: kindList, row: pfLedgerRow},
	{name: "PfFrozenSegs", kind: kindList, row: pfFrozenSegRow},
	{name: "PfCycles", kind: kindList, row: pfCycleRow},
	{name: "PfSeeds", kind: kindList, row: pfSeedRow},
	{name: "PfOutside", kind: kindList, row: pfOutsideRow},
	{name: "PfUnprovenMachines", kind: kindList, row: pfUnprovenMachineRow, resource: true},
	{name: "PfUnprovenOperators", kind: kindList, row: pfUnprovenOperatorRow, resource: true},
	{name: "PfFixed", kind: kindList, row: pfFixedRow},
}}

// 响应标量是有界名义产能概览（只在 EvaluateCapacity 时有意义，否则为零值）：CapDemandUs 是健康可扩窗链的待排自制标准工时
// 总和；名义供给（标准工时微秒 × 效率万分比）是 CapSupplyHi·2^64 + CapSupplyLo；CapMaxExtUs 是最长外协链；各 Has 位给出最晚
// 已知齐套/到料日、瓶颈工种（工种下标）、推荐止日与串行最早完工日；其余位是充足判定的各分项。
var preflightResponse = &message{name: "PreflightResponse", fields: []field{
	{name: "CapSufficient", kind: kindBool},
	{name: "CapDemandUs", kind: kindU64},
	{name: "CapSupplyHi", kind: kindU64},
	{name: "CapSupplyLo", kind: kindU64},
	{name: "CapMaxExtUs", kind: kindI64},
	{name: "CapHasLatestReady", kind: kindBool},
	{name: "CapLatestReadyDay", kind: kindI32},
	{name: "CapHasBottleneck", kind: kindBool},
	{name: "CapBottleneckWorkType", kind: kindU32},
	{name: "CapHasRecommended", kind: kindBool},
	{name: "CapRecommendedDay", kind: kindI32},
	{name: "CapHasSerialMinEnd", kind: kindBool},
	{name: "CapSerialMinEndDay", kind: kindI32},
	{name: "CapFixedConflict", kind: kindBool},
	{name: "CapUnprovable", kind: kindBool},
	{name: "CapCapacityShort", kind: kindBool},
	{name: "CapExtShort", kind: kindBool},
	{name: "CapReadyShort", kind: kindBool},
	{name: "CapSerialShort", kind: kindBool},
	{name: "RowStates", kind: kindList, row: pfRowStateRow},
	{name: "AdmitIssues", kind: kindList, row: pfAdmitIssueRow},
	{name: "SeedIssues", kind: kindList, row: heldIssueRow},
	{name: "TailDowntimes", kind: kindList, row: pfTailDowntimeRow},
	{name: "ScanConflicts", kind: kindList, row: pfScanConflictRow},
	{name: "MandatorySkips", kind: kindList, row: pfMandatorySkipRow},
	{name: "OrderViolations", kind: kindList, row: pfOrderViolationRow},
	{name: "WindowBlocks", kind: kindList, row: pfWindowBlockRow},
	{name: "PausedWarnings", kind: kindList, row: pfPausedWarningRow},
	{name: "HardReasons", kind: kindList, row: pfHardReasonRow},
}}

// ---- CMD_SOLVE：一帧一次完整排产求解——冻结事实闭包准入成 Frame，派生策略卡或业务代表卡（Card），在卡内按逻辑解码预算做确定性
// 多核批搜索（Decision），逐卡发布复核并输出多卡结果与统一过程 v2。求解中按搜索进度写 FrameSolveProgress 帧（只带 SolveProgress，
// 观测体为空），最后写一帧 FrameOK 或 FrameAdmissionRejected 终帧。机台 [0, MachineCount)、人员 [0, OperatorCount) 各按永久键
// 升序，工种下标指向本帧工种目录（按永久键升序，只是身份）；机人、资质、停机字段只由 internal/model 准入并翻译成 ResourceID。时间是
// 整数微秒（本地无时区时刻按纪元微秒），日是纪元日。日历上下文须覆盖派工评分与日历可达证明要查的全部工作时段（含早于窗口的历史交期）。

// 授权：(MachineIdx, OperatorIdx) 严格升序。授权秩 = (IsPrimary ? 0 : 1) × 10 + SkillLevel，越小越优先。
var solveAuthorizationRow = &message{name: "SolveAuthorizationRow", allResourceFields: true, fields: []field{
	{name: "MachineIdx", kind: kindU32},
	{name: "OperatorIdx", kind: kindU32},
	{name: "IsPrimary", kind: kindBool},
	{name: "SkillLevel", kind: kindU8, named: "SolveSkillLevel"},
}}

// 批次：本次运行的活跃批次（已剔除整批结案批次），按批次号（字符串）升序，下标即平局时的批次号次序。HasDueDay 时 DueDay 是交期日
// （9999-12-31 即 2932896 照样带上：交期优先策略把它排在无交期之前，派工与拖期评估把它与无交期同视）；HasCreatedAt 时 CreatedAtUs
// 是创建时刻；BaseUs 是批次进度起点 max(WindowStartUs, 齐套门槛开启时的齐套日零点)。InChassis 是本批在在用底盘里；
// HasBaselineFinish 时 BaselineFinishUs 是本批在底盘版本里（不含延后行）的最晚完工，供急单交付判定。
var solveBatchRow = &message{name: "SolveBatchRow", fields: []field{
	{name: "Priority", kind: kindU8, named: "SolvePriority"},
	{name: "HasDueDay", kind: kindBool},
	{name: "DueDay", kind: kindI32},
	{name: "HasCreatedAt", kind: kindBool},
	{name: "CreatedAtUs", kind: kindI64},
	{name: "BaseUs", kind: kindI64},
	{name: "InChassis", kind: kindBool},
	{name: "HasBaselineFinish", kind: kindBool},
	{name: "BaselineFinishUs", kind: kindI64},
}}

// 工序：活跃批次的全部处置工序，按 OpID 严格升序，下标即 OpIdx（前道、种子、底盘候选、结果、失败、预隔离与过程共用）。
// RefRank 是工序公开编号（operation_ref）字典序名次，OrderRank 是 (批次号, 工序序号, OpID) 名次，两者都是 [0, 工序数) 的排列。
// Role：Inactive 是活跃批次内待料或跳过的工序（只进未裁剪工艺关系与急单完整度，不进解码目标）；Pending 是本次待排工序；HardSeed
// 是硬底种子工序（安排在 SolveSeeds）。PointEligible 是自制工序按原目标数量的准备与单件工时都为 0。工种、外协与合并外协组是
// 全部行共有的身份：HasExtGroup 时 ExtGroupIdx 是本行所在合并外协组（只给外协行）。
// HasMachine/HasOperator 是活动自制行（Pending、HardSeed）宿主已按资源缺口单边清空后的有效预设，外协行与 Inactive 行没有预设。
// WorkUs 是活动自制行的必需标准工时（暂停工序是剩余工时，0 是零工时点事件）或活动单道外协周期（≥ 1）；合并外协组成员（周期读
// SolveExtGroups）与 Inactive 行恒为 0。HasMaterialDay 时 MaterialDay 是物料到齐日；HasExecRelease 时 ExecReleaseUs 是暂停工序的
// 执行放行；HasFirstStart 时 FirstStartUs 是执行首次实开。每行 PredCount 条直接前道（OpIdx，按宿主前道列表原序）铺满 SolvePreds。
var solveOpRow = &message{name: "SolveOpRow", fields: []field{
	{name: "BatchIdx", kind: kindU32},
	{name: "OpID", kind: kindI64},
	{name: "Seq", kind: kindI64},
	{name: "RefRank", kind: kindU32},
	{name: "OrderRank", kind: kindU32},
	{name: "Role", kind: kindU8, named: "SolveOpRole"},
	{name: "External", kind: kindBool},
	{name: "PointEligible", kind: kindBool},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "HasExtGroup", kind: kindBool},
	{name: "ExtGroupIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "WorkUs", kind: kindI64},
	{name: "HasMaterialDay", kind: kindBool},
	{name: "MaterialDay", kind: kindI32},
	{name: "HasExecRelease", kind: kindBool},
	{name: "ExecReleaseUs", kind: kindI64},
	{name: "HasFirstStart", kind: kindBool},
	{name: "FirstStartUs", kind: kindI64},
	{name: "PredCount", kind: kindU32},
}}

var solvePredRow = &message{name: "SolvePredRow", fields: []field{
	{name: "PredOpIdx", kind: kindU32},
}}

// 合并外协组：TotalUs 是整组周期。
var solveExtGroupRow = &message{name: "SolveExtGroupRow", fields: []field{
	{name: "TotalUs", kind: kindI64},
}}

// 硬底种子：按宿主种子顺序，OpIdx 指向 HardSeed 行且互不相同，[StartUs, EndUs) 是最终生效安排，Kind 是最终生效依据（同组实绩派生的
// 未报工成员恒为 GroupDerived，只给合并外协组成员）。自制种子恒有设备、人员；零长自制种子是已证点事件，不占时间线、不计忙时与工种
// 邻接。分段（SegCount 段正长实际占用，顺序铺满 SolveSeedSegs）按依据唯一编码：正长自制的 Completed 至少一段、各段都是已闭合历史
// 实占；Continuation 恒是正长自制、至少一段，末段是未来续占尾段（就是种子自身的设备、人员与起止），其余是已闭合历史实占；正长自制
// 的 Pinned 与 HoldWindow 没有分段、整段占用原设备人员；外协种子（含 GroupDerived）与零长自制种子没有分段。外协种子没有资源。
var solveSeedRow = &message{name: "SolveSeedRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "Kind", kind: kindU8, named: "SolveSeedKind"},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "SegCount", kind: kindU32},
}}

var solveSeedSegRow = &message{name: "SolveSeedSegRow", fields: []field{
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 底盘可释放原安排候选：有在用底盘时按 (StartUs, OpIdx) 升序，OpIdx 指向 Pending 行且互不相同，[StartUs, EndUs) 与设备、人员取
// 底盘版本里的原安排，形态同硬底种子：工序现为自制时有目录内的设备与人员、起止不倒置，现为外协时没有资源、为正长；合并外协组成员
// 的起止与同组硬底种子、同组其余候选相同。下标即 FillIdx。
var solveFillRow = &message{name: "SolveFillRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
	{name: "HasMachine", kind: kindBool, resource: true},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasOperator", kind: kindBool, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
}}

// 可用时刻不明的本厂资源：(IsOperator, ResourceIdx) 严格升序。
var solveUnprovenRow = &message{name: "SolveUnprovenRow", allResourceFields: true, fields: []field{
	{name: "IsOperator", kind: kindBool},
	{name: "ResourceIdx", kind: kindU32},
}}

// 范围外占用（按宿主顺序）：范围外已完工实际与暂停工序的历史段，都有设备、人员且为正长，占设备、人员时间线并记工种邻接，不推进
// 批次进度、不出结果行；OpID 命中本次工序行的是暂停工序的历史段。
var solveOutsideRow = &message{name: "SolveOutsideRow", fields: []field{
	{name: "OpID", kind: kindI64},
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "OperatorIdx", kind: kindU32, resource: true},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 纯换型背景：窗前已结案实绩，只作最终换型统计的左邻背景，不进时间线、不计忙时。
var solveChangeoverBgRow = &message{name: "SolveChangeoverBgRow", fields: []field{
	{name: "MachineIdx", kind: kindU32, resource: true},
	{name: "HasWorkType", kind: kindBool},
	{name: "WorkTypeIdx", kind: kindU32},
	{name: "OpID", kind: kindI64},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 请求标量：AlgoMode 与 SearchDepthTier 定搜索深度（贪心只做配置的单趟构造）；Objective 是主目标，搜索方向按主目标的目标序展开；
// GraphSearchEnabled 表达配置启用工艺图搜索。DispatchMode/SortStrategy/DispatchRule 是配置的
// 构造方式；PriorityWeight/DueWeight 是宿主把加权策略权重严格保序量化成的 (T, 160)（DueWeight 为 0 时 PriorityWeight ∈ {0, 1}），
// 每次都下发供搜索探索加权策略；AutoAssign 是缺资源按自动派工。WindowStartUs 是排产起点，WindowEndExclUs 是排产止日次日零点。
var solveRequest = &message{name: "SolveRequest", fields: []field{
	{name: "AlgoMode", kind: kindU8, named: "SolveAlgoMode"},
	{name: "SearchDepthTier", kind: kindU8, named: "SolveDepthTier"},
	{name: "Objective", kind: kindU8, named: "SolveObjective"},
	{name: "DispatchMode", kind: kindU8, named: "SolveDispatchMode"},
	{name: "SortStrategy", kind: kindU8, named: "SolveSortStrategy"},
	{name: "DispatchRule", kind: kindU8, named: "SolveDispatchRule"},
	{name: "GraphSearchEnabled", kind: kindBool},
	{name: "AutoAssign", kind: kindBool},
	{name: "PriorityWeight", kind: kindU16},
	{name: "DueWeight", kind: kindU16},
	{name: "MachineCount", kind: kindU32, resource: true},
	{name: "OperatorCount", kind: kindU32, resource: true},
	{name: "CalFirstDay", kind: kindI32, resource: true},
	{name: "CalLastDay", kind: kindI32, resource: true},
	{name: "CalDefaultPeriodSet", kind: kindU32, resource: true},
	{name: "WindowStartUs", kind: kindI64},
	{name: "WindowEndExclUs", kind: kindI64},
	{name: "CalPeriodSets", kind: kindList, row: calPeriodSetRow, resource: true},
	{name: "CalPeriods", kind: kindList, row: calPeriodRow, resource: true},
	{name: "CalGlobalDays", kind: kindList, row: calGlobalDayRow, resource: true},
	{name: "CalPersonalDays", kind: kindList, row: calPersonalDayRow, resource: true},
	{name: "CalShiftProfiles", kind: kindList, row: calShiftProfileRow, resource: true},
	{name: "CalShiftDays", kind: kindList, row: calShiftDayRow, resource: true},
	{name: "CalMachines", kind: kindList, row: calMachineRow, resource: true},
	{name: "CalOperators", kind: kindList, row: calOperatorRow, resource: true},
	{name: "Downtimes", kind: kindList, row: downtimeInputRow, resource: true},
	{name: "QualMachineTypes", kind: kindList, row: rcMachineTypeInputRow, resource: true},
	{name: "SolveAuthorizations", kind: kindList, row: solveAuthorizationRow, resource: true},
	{name: "QualOperators", kind: kindList, row: rcOperatorInputRow, resource: true},
	{name: "QualSkills", kind: kindList, row: rcSkillInputRow, resource: true},
	{name: "SolveBatches", kind: kindList, row: solveBatchRow},
	{name: "SolveOps", kind: kindList, row: solveOpRow},
	{name: "SolvePreds", kind: kindList, row: solvePredRow},
	{name: "SolveExtGroups", kind: kindList, row: solveExtGroupRow},
	{name: "SolveSeeds", kind: kindList, row: solveSeedRow},
	{name: "SolveSeedSegs", kind: kindList, row: solveSeedSegRow},
	{name: "SolveFills", kind: kindList, row: solveFillRow},
	{name: "SolveUnproven", kind: kindList, row: solveUnprovenRow, resource: true},
	{name: "SolveOutside", kind: kindList, row: solveOutsideRow},
	{name: "SolveChangeoverBg", kind: kindList, row: solveChangeoverBgRow},
}}

// A 卡底盘原安排可行性问题 S1～S5（S0 在 HeldIssues）：S1 按工序编号序、S2～S4 按同一遍原安排顺序、S5 按原安排顺序，每条候选在
// S0～S5 里至多一条（先命中者）。IsOperator/ResourceIdx 与 [AtUs, UntilUs) 只在执行实占重叠与集合超容时是命中的资源与首个满载段，其余为 0。
var solveFillIssueRow = &message{name: "SolveFillIssueRow", fields: []field{
	{name: "FillIdx", kind: kindU32},
	{name: "Code", kind: kindU8, named: "SolveFillIssueCode"},
	{name: "IsOperator", kind: kindBool},
	{name: "ResourceIdx", kind: kindU32},
	{name: "AtUs", kind: kindI64},
	{name: "UntilUs", kind: kindI64},
}}

// 有效方案：按唯一有效安排去重，下标即 PlanIdx，复用卡共享同一方案。各方案子表按方案顺序连续铺满（FillCount 条 SolveCardFills、
// ResultCount 条 SolveResults；SolveFailures 与 SolveCardPreExclusions 先按全部 SolvePlans 顺序铺满，再按全部 SolveCardRejections
// 顺序铺满）。FirstFoundSeq 是产出本方案的那一次解码序号（从 1 起）；来源元数据是那一次解码的决策；ScopeIdx 指向共享的 ProcScopes
// 评分范围；指标与 7 项内部资源事实口径同单趟评估与卡级资源统计。
var solvePlanRow = &message{name: "SolvePlanRow", fields: []field{
	{name: "FirstFoundSeq", kind: kindU32},
	{name: "OriginStage", kind: kindU8, named: "SolveStage"},
	{name: "OriginObjective", kind: kindU8, named: "SolveObjective"},
	{name: "DispatchMode", kind: kindU8, named: "SolveDispatchMode"},
	{name: "SortStrategy", kind: kindU8, named: "SolveSortStrategy"},
	{name: "DispatchRule", kind: kindU8, named: "SolveDispatchRule"},
	{name: "AtcKNum", kind: kindU32},
	{name: "AtcKDen", kind: kindU32},
	{name: "CompletionKind", kind: kindU8, named: "SolveCompletionKind"},
	{name: "ScopeIdx", kind: kindU32},
	{name: "FailedOps", kind: kindU32},
	{name: "OverdueCount", kind: kindU32},
	{name: "TotalTardinessHi", kind: kindU64},
	{name: "TotalTardinessLo", kind: kindU64},
	{name: "WeightedTardinessHi", kind: kindU64},
	{name: "WeightedTardinessLo", kind: kindU64},
	{name: "MakespanUs", kind: kindI64},
	{name: "ChangeoverCount", kind: kindU32},
	{name: "MakespanInternalUs", kind: kindI64},
	{name: "MachineUsedCount", kind: kindU32},
	{name: "OperatorUsedCount", kind: kindU32},
	{name: "OperatorUsedCapacityTotal", kind: kindU32},
	{name: "MachineBusyUsTotal", kind: kindI64},
	{name: "OperatorBusyUsTotal", kind: kindI64},
	{name: "OperatorEffectiveBusyUsTotal", kind: kindI64},
	{name: "FillCount", kind: kindU32},
	{name: "ResultCount", kind: kindU32},
	{name: "FailureCount", kind: kindU32},
	{name: "PreExcludedCount", kind: kindU32},
}}

// 卡头：按卡序（有底盘时 A、B、C；无底盘时各业务代表）。HasPlan 为真时 PlanIdx 指向 SolvePlans 中的共享有效方案（Valid 卡）；
// HasReusedFrom 时本卡直接复用卡 ReusedFrom 的安排；CutStatus 只在 RushMinimalShift 卡非 SolveCutNone；RushCount 条
// SolveCardRushBatches 按卡序连续铺满（B 卡可复用 A 方案同时携带专属未达急单）。HasRejection 为真时按卡序在 SolveCardRejections 中
// 对应 1 条拒绝行（其 FailureCount/PreExcludedCount 承接被拒卡诊断）；HasPlan=false 且 HasRejection=false 是不可用卡（恒 0 诊断）。
var solveCardRow = &message{name: "SolveCardRow", fields: []field{
	{name: "Role", kind: kindU8, named: "SolveCardRole"},
	{name: "PubStatus", kind: kindU8, named: "SolvePubStatus"},
	{name: "HasPlan", kind: kindBool},
	{name: "PlanIdx", kind: kindU32},
	{name: "HasReusedFrom", kind: kindBool},
	{name: "ReusedFrom", kind: kindU8, named: "SolveCardRole"},
	{name: "CutStatus", kind: kindU8, named: "SolveCutStatus"},
	{name: "RushCount", kind: kindU32},
	{name: "HasRejection", kind: kindBool},
}}

// 卡保留的底盘原安排：相对硬底新增的底盘保留凭据，按 FillIdx 升序。
var solveCardFillRow = &message{name: "SolveCardFillRow", fields: []field{
	{name: "FillIdx", kind: kindU32},
}}

// 急单交付未达标批次（只在 RushMinimalShift 卡）：按 BatchIdx 升序；Unknown 是本批交付无从判定（含待料未排工序）。
var solveCardRushBatchRow = &message{name: "SolveCardRushBatchRow", fields: []field{
	{name: "BatchIdx", kind: kindU32},
	{name: "Unknown", kind: kindBool},
}}

// 结果：按派工顺序只列本卡新排出的待排工序（不回传种子与底盘保留）；自制行带所用设备、人员，外协行没有。
var solveResultRow = &message{name: "SolveResultRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "HasMachine", kind: kindBool},
	{name: "MachineIdx", kind: kindU32},
	{name: "HasOperator", kind: kindBool},
	{name: "OperatorIdx", kind: kindU32},
	{name: "StartUs", kind: kindI64},
	{name: "EndUs", kind: kindI64},
}}

// 失败：按记账顺序。HasEstimatedEnd 时 EstimatedEndUs 是已证的估算完工；HasSourceOp 时 SourceOpIdx 是触发本条连带失败的失败工序。
var solveFailureRow = &message{name: "SolveFailureRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "Code", kind: kindU8, named: "SolveFailCode"},
	{name: "HasEstimatedEnd", kind: kindBool},
	{name: "EstimatedEndUs", kind: kindI64},
	{name: "HasSourceOp", kind: kindBool},
	{name: "SourceOpIdx", kind: kindU32},
}}

// 求解前日历可达证明隔离的工序：按证明的拓扑推进顺序。HasDeadline 时 DeadlineUs 是可达固定后道的闭截止；HasEstimatedEnd 时
// EstimatedEndUs 是按截止推进的估算完工；HasRootOp 时 RootOpIdx 是首个被隔离的前道。
var solveCardPreExclusionRow = &message{name: "SolveCardPreExclusionRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
	{name: "Code", kind: kindU8, named: "SolvePreExcludeCode"},
	{name: "HasEstimatedEnd", kind: kindBool},
	{name: "EstimatedEndUs", kind: kindI64},
	{name: "HasDeadline", kind: kindBool},
	{name: "DeadlineUs", kind: kindI64},
	{name: "HasRootOp", kind: kindBool},
	{name: "RootOpIdx", kind: kindU32},
}}

// 发布拒绝：PointDurationNonzero 时 OpIdx 是排成零时长点却有原定额的工序；PredBlockedByFixed 时 OpIdx 是未排入的待排前道，
// SuccOpIdx 是它可达的固定后继，SuccStartUs 与 SuccBasis 是该后继的有效开工与依据；EmptyPlan 时其余字段为 0。FailureCount 与
// PreExcludedCount 承接本被拒卡的诊断计数（紧接全部 SolvePlans 之后顺序铺满 SolveFailures 与 SolveCardPreExclusions）。
var solveCardRejectionRow = &message{name: "SolveCardRejectionRow", fields: []field{
	{name: "Code", kind: kindU8, named: "SolveRejectCode"},
	{name: "OpIdx", kind: kindU32},
	{name: "SuccOpIdx", kind: kindU32},
	{name: "SuccStartUs", kind: kindI64},
	{name: "SuccBasis", kind: kindU8, named: "FixedBasis"},
	{name: "FailureCount", kind: kindU32},
	{name: "PreExcludedCount", kind: kindU32},
}}

// 搜索方向：与主目标的目标序一致。AllottedDecodes/ConsumedDecodes 是本方向分到与实际用掉的逻辑解码数；HasImprovement 时
// FirstImprovementSeq/LastImprovementSeq 是本方向首末次严格改进的解码序号；HasWinner 时 WinnerCardIdx 是本方向赢家卡，否则
// WinnerReason 说明没有赢家的原因。StageCount 条 ProcStages、PointCount 条 ProcPoints 按方向顺序连续铺满。
var procDirectionRow = &message{name: "ProcDirectionRow", fields: []field{
	{name: "Objective", kind: kindU8, named: "SolveObjective"},
	{name: "Status", kind: kindU8, named: "SolveDirStatus"},
	{name: "AllottedDecodes", kind: kindU32},
	{name: "ConsumedDecodes", kind: kindU32},
	{name: "HasImprovement", kind: kindBool},
	{name: "FirstImprovementSeq", kind: kindU32},
	{name: "LastImprovementSeq", kind: kindU32},
	{name: "HasWinner", kind: kindBool},
	{name: "WinnerCardIdx", kind: kindU32},
	{name: "WinnerReason", kind: kindU8, named: "SolveWinnerReason"},
	{name: "EventTotalCount", kind: kindU32},
	{name: "StageCount", kind: kindU32},
	{name: "PointCount", kind: kindU32},
}}

// 方向内各搜索阶段：按阶段首次出现顺序；[FirstSeq, LastSeq] 是本阶段解码序号范围，Decodes 是解码数，Improvements 是严格改进数。
var procStageRow = &message{name: "ProcStageRow", fields: []field{
	{name: "Stage", kind: kindU8, named: "SolveStage"},
	{name: "FirstSeq", kind: kindU32},
	{name: "LastSeq", kind: kindU32},
	{name: "Decodes", kind: kindU32},
	{name: "Improvements", kind: kindU32},
}}

// 评分范围：按首次被方案或过程点引用的顺序，下标即 ScopeIdx。OpCount 条 ProcScopeOps、BatchCount 条 ProcScopeBatches 按范围顺序连续铺满
// （工序与批次各升序）。
var procScopeRow = &message{name: "ProcScopeRow", fields: []field{
	{name: "ObjectiveScope", kind: kindU8, named: "SolveCompletionKind"},
	{name: "ComponentsKnown", kind: kindBool},
	{name: "IsComplete", kind: kindBool},
	{name: "OpCount", kind: kindU32},
	{name: "BatchCount", kind: kindU32},
}}

var procScopeOpRow = &message{name: "ProcScopeOpRow", fields: []field{
	{name: "OpIdx", kind: kindU32},
}}

var procScopeBatchRow = &message{name: "ProcScopeBatchRow", fields: []field{
	{name: "BatchIdx", kind: kindU32},
}}

// 过程点：方向内按解码序号升序的在任最优变化点。Flags 是位集（ProcPointFirstValid / ProcPointFirstComplete /
// ProcPointStrictImprovement / ProcPointFinal）；ScoreCount 条 ProcPointScores 按点顺序连续铺满，是本方向评分分量（未安排工序数
// 在前，再按主目标指标序）的精确整数，时长类分量是微秒，各是 Hi·2^64 + Lo；评分分量未知的点只有未安排工序数一条（ScoreCount = 1）。
var procPointRow = &message{name: "ProcPointRow", fields: []field{
	{name: "Seq", kind: kindU32},
	{name: "Stage", kind: kindU8, named: "SolveStage"},
	{name: "OriginObjective", kind: kindU8, named: "SolveObjective"},
	{name: "ScopeIdx", kind: kindU32},
	{name: "Flags", kind: kindU8},
	{name: "ScoreCount", kind: kindU8},
}}

var procPointScoreRow = &message{name: "ProcPointScoreRow", fields: []field{
	{name: "Hi", kind: kindU64},
	{name: "Lo", kind: kindU64},
}}

// 响应标量：HasSelectedCard 时 SelectedCardIdx 是推荐卡（有底盘按 B→C→A，无底盘是主目标代表）；统一过程 v2 的逻辑预算
// ProcBudgetDecodes、实际解码 ProcConsumedDecodes、同决策复用 ProcReusedDecodes 与停止原因；ProcHasFirstComplete 时
// ProcFirstCompleteSeq 是首个完整解的解码序号。
var solveResponse = &message{name: "SolveResponse", fields: []field{
	{name: "HasSelectedCard", kind: kindBool},
	{name: "SelectedCardIdx", kind: kindU32},
	{name: "ProcBudgetDecodes", kind: kindU32},
	{name: "ProcConsumedDecodes", kind: kindU32},
	{name: "ProcReusedDecodes", kind: kindU32},
	{name: "ProcStopReason", kind: kindU8, named: "SolveStopReason"},
	{name: "ProcHasFirstComplete", kind: kindBool},
	{name: "ProcFirstCompleteSeq", kind: kindU32},
	{name: "HeldIssues", kind: kindList, row: heldIssueRow},
	{name: "SolveFillIssues", kind: kindList, row: solveFillIssueRow},
	{name: "SolvePlans", kind: kindList, row: solvePlanRow},
	{name: "SolveCards", kind: kindList, row: solveCardRow},
	{name: "SolveCardFills", kind: kindList, row: solveCardFillRow},
	{name: "SolveCardRushBatches", kind: kindList, row: solveCardRushBatchRow},
	{name: "SolveResults", kind: kindList, row: solveResultRow},
	{name: "SolveFailures", kind: kindList, row: solveFailureRow},
	{name: "SolveCardPreExclusions", kind: kindList, row: solveCardPreExclusionRow},
	{name: "SolveCardRejections", kind: kindList, row: solveCardRejectionRow},
	{name: "ProcDirections", kind: kindList, row: procDirectionRow},
	{name: "ProcStages", kind: kindList, row: procStageRow},
	{name: "ProcScopes", kind: kindList, row: procScopeRow},
	{name: "ProcScopeOps", kind: kindList, row: procScopeOpRow},
	{name: "ProcScopeBatches", kind: kindList, row: procScopeBatchRow},
	{name: "ProcPoints", kind: kindList, row: procPointRow},
	{name: "ProcPointScores", kind: kindList, row: procPointScoreRow},
}}

// 求解进度：只由 FrameSolveProgress 帧携带。CompletedDecodes 是已完成的逻辑解码数，单调不减且不超过 TotalBudgetDecodes。
var solveProgress = &message{name: "SolveProgress", fields: []field{
	{name: "CompletedDecodes", kind: kindU32},
	{name: "TotalBudgetDecodes", kind: kindU32},
	{name: "Stage", kind: kindU8, named: "SolveStage"},
	{name: "Pad", kind: kindPad3},
}}

type objectiveSpecDef struct {
	goName  string
	pyKey   string
	targets [3]string // SolveObjective Go 常量名
	metrics []string  // SolveMetric Go 常量名
}

var objectivePyKeys = map[string]string{
	"SolveObjMinOverdue":           "min_overdue",
	"SolveObjMinTardiness":         "min_tardiness",
	"SolveObjMinWeightedTardiness": "min_weighted_tardiness",
	"SolveObjMinChangeover":        "min_changeover",
}

var metricPyKeys = map[string]string{
	"SolveMetricOverdue":           "overdue_count",
	"SolveMetricTotalTardiness":    "total_tardiness_hours",
	"SolveMetricWeightedTardiness": "weighted_tardiness_hours",
	"SolveMetricMakespan":          "makespan_hours",
	"SolveMetricChangeover":        "changeover_count",
}

// solveObjectiveSpecs 是 4 个优化目标的探索方向序与评分指标序的唯一事实源，同时生成 Go wire.ObjectiveSpecOf 与 Python
// core/models/wire_objectives_gen.py 的 SOLVE_OBJECTIVE_{TARGETS,METRICS}，并纳入协议指纹。
var solveObjectiveSpecs = []objectiveSpecDef{
	{
		goName:  "SolveObjMinOverdue",
		pyKey:   "min_overdue",
		targets: [3]string{"SolveObjMinOverdue", "SolveObjMinTardiness", "SolveObjMinChangeover"},
		metrics: []string{"SolveMetricOverdue", "SolveMetricWeightedTardiness", "SolveMetricTotalTardiness", "SolveMetricMakespan", "SolveMetricChangeover"},
	},
	{
		goName:  "SolveObjMinTardiness",
		pyKey:   "min_tardiness",
		targets: [3]string{"SolveObjMinTardiness", "SolveObjMinOverdue", "SolveObjMinChangeover"},
		metrics: []string{"SolveMetricTotalTardiness", "SolveMetricOverdue", "SolveMetricWeightedTardiness", "SolveMetricMakespan", "SolveMetricChangeover"},
	},
	{
		goName:  "SolveObjMinWeightedTardiness",
		pyKey:   "min_weighted_tardiness",
		targets: [3]string{"SolveObjMinWeightedTardiness", "SolveObjMinOverdue", "SolveObjMinChangeover"},
		metrics: []string{"SolveMetricWeightedTardiness", "SolveMetricTotalTardiness", "SolveMetricMakespan", "SolveMetricChangeover"},
	},
	{
		goName:  "SolveObjMinChangeover",
		pyKey:   "min_changeover",
		targets: [3]string{"SolveObjMinChangeover", "SolveObjMinOverdue", "SolveObjMinTardiness"},
		metrics: []string{"SolveMetricChangeover", "SolveMetricOverdue", "SolveMetricTotalTardiness", "SolveMetricWeightedTardiness", "SolveMetricMakespan"},
	},
}

// commands 是宿主命令的唯一清单：命令号枚举、帧头命令准入与每条命令的请求、响应表都从这里生成。
var commands = []command{
	{value: enumValue{"CommandShutdown", "CMD_SHUTDOWN", 0}},
	{value: enumValue{"CommandPreflight", "CMD_PREFLIGHT", 1}, request: preflightRequest, response: preflightResponse},
	{value: enumValue{"CommandSolve", "CMD_SOLVE", 2}, request: solveRequest, response: solveResponse, progress: solveProgress},
	{value: enumValue{"CommandEvaluate", "CMD_EVALUATE", 3}, request: evalRequest, response: evalResponse},
	{value: enumValue{"CommandProject", "CMD_PROJECT", 4}, request: projectRequest, response: projectResponse},
}

func commandEnum() enumDef {
	def := enumDef{goType: "CommandID"}
	for _, c := range commands {
		def.values = append(def.values, c.value)
	}
	return def
}

// topMessages 是全部顶层消息：各命令的请求（Python 编码）与响应（Go 编码），以及所有命令共用的拒绝体与观测体。
var topMessages = commandMessages()

func commandMessages() []topMessage {
	var out []topMessage
	for _, c := range commands {
		if c.request != nil {
			out = append(out, topMessage{msg: c.request, dir: pythonEncodes}, topMessage{msg: c.response, dir: goEncodes})
		}
		if c.progress != nil {
			out = append(out, topMessage{msg: c.progress, dir: goEncodes})
		}
	}
	return append(out,
		topMessage{dir: goEncodes, msg: &message{name: "AdmissionRejection", fields: []field{
			{name: "Code", kind: kindU8, named: "RejectCode"},
			{name: "Pad", kind: kindPad3},
			{name: "SubjectIdx", kind: kindU32},
		}}},
		topMessage{dir: goEncodes, msg: &message{name: "CommandObservation", fields: []field{
			{name: "ElapsedUs", kind: kindI64},
		}}},
	)
}

// segment 是消息里一段连续的定长标量，或一张变长行表。
type segment struct {
	scalars []field
	list    *field
}

func segmentsOf(m *message) []segment {
	var out []segment
	for i := range m.fields {
		f := m.fields[i]
		if f.kind == kindList {
			out = append(out, segment{list: &m.fields[i]})
			continue
		}
		if len(out) == 0 || out[len(out)-1].list != nil {
			out = append(out, segment{})
		}
		out[len(out)-1].scalars = append(out[len(out)-1].scalars, f)
	}
	return out
}

func scalarSize(fields []field) int {
	n := 0
	for _, f := range fields {
		n += kindSizes[f.kind]
	}
	return n
}

func hasList(m *message) bool {
	for _, f := range m.fields {
		if f.kind == kindList {
			return true
		}
	}
	return false
}

func usesBool(m *message) bool {
	for _, f := range m.fields {
		if f.kind == kindBool || (f.kind == kindList && usesBool(f.row)) {
			return true
		}
	}
	return false
}

func snake(name string) string {
	runes := []rune(name)
	var b strings.Builder
	for i, r := range runes {
		if unicode.IsUpper(r) && i > 0 {
			prev := runes[i-1]
			nextLower := i+1 < len(runes) && unicode.IsLower(runes[i+1])
			if unicode.IsLower(prev) || unicode.IsDigit(prev) || (unicode.IsUpper(prev) && nextLower) {
				b.WriteByte('_')
			}
		}
		b.WriteRune(unicode.ToLower(r))
	}
	return b.String()
}

func upperSnake(name string) string {
	return strings.ToUpper(snake(name))
}

func lowerFirst(name string) string {
	runes := []rune(name)
	runes[0] = unicode.ToLower(runes[0])
	return string(runes)
}

// canonicalSchema 把帧头布局、常量、枚举和全部消息表写成确定的文本；它的 FNV-1a 64 位摘要就是协议指纹。
func canonicalSchema() string {
	var b strings.Builder
	fmt.Fprintf(&b, "request_header %d magic:u64 command:u8 flags:u8 reserved:u16 seq:u32 body_len:u32\n", requestHeaderSize)
	fmt.Fprintf(&b, "response_header %d magic:u64 frame_kind:u8 command:u8 reserved:u16 seq:u32 det_len:u32 obs_len:u32\n", responseHeaderSize)
	fmt.Fprintf(&b, "max_body_bytes %d\n", maxBodyBytes)
	for _, e := range enums {
		fmt.Fprintf(&b, "enum %s u8\n", e.goType)
		for _, v := range e.values {
			fmt.Fprintf(&b, " %s=%d\n", v.goName, v.value)
		}
	}
	for _, c := range commands {
		request, response := "-", "-"
		if c.request != nil {
			request, response = c.request.name, c.response.name
		}
		progress := "-"
		if c.progress != nil {
			progress = c.progress.name
		}
		fmt.Fprintf(&b, "command %s request %s response %s progress %s\n", c.value.goName, request, response, progress)
	}
	for _, c := range plainConsts {
		fmt.Fprintf(&b, "const %s %s=%d\n", c.goName, c.goType, c.value)
	}
	for _, spec := range solveObjectiveSpecs {
		fmt.Fprintf(&b, "objective_spec %s %s targets=%s metrics=%s\n",
			spec.goName, spec.pyKey, strings.Join(spec.targets[:], ","), strings.Join(spec.metrics, ","))
	}
	seen := map[string]bool{}
	var writeMessage func(m *message)
	writeMessage = func(m *message) {
		if seen[m.name] {
			return
		}
		seen[m.name] = true
		for _, f := range m.fields {
			if f.kind == kindList {
				writeMessage(f.row)
			}
		}
		fmt.Fprintf(&b, "message %s\n", m.name)
		for _, f := range m.fields {
			switch {
			case f.kind == kindList:
				fmt.Fprintf(&b, " %s list<%s>\n", f.name, f.row.name)
			case f.named != "":
				fmt.Fprintf(&b, " %s %s:%s\n", f.name, kindTags[f.kind], f.named)
			default:
				fmt.Fprintf(&b, " %s %s\n", f.name, kindTags[f.kind])
			}
		}
	}
	for _, t := range topMessages {
		fmt.Fprintf(&b, "direction %s %d\n", t.msg.name, t.dir)
		writeMessage(t.msg)
	}
	return b.String()
}

func schemaHash() uint64 {
	h := fnv.New64a()
	h.Write([]byte(canonicalSchema()))
	return h.Sum64()
}

// ---------------------------------------------------------------- Go 生成

type goEmitter struct {
	b         bytes.Buffer
	qualifier string // 类型前缀："" 表示 wire 包内，"wire." 表示镜像测试
	prefix    string // 函数名前缀：镜像测试里用 mirror
}

func (g *goEmitter) p(format string, args ...any) {
	fmt.Fprintf(&g.b, format, args...)
	g.b.WriteByte('\n')
}

func (g *goEmitter) typeName(name string) string {
	return g.qualifier + name
}

// fn 给内部辅助函数起名：wire 包内保持小写，镜像测试里加 mirror 前缀。
func (g *goEmitter) fn(name string) string {
	if g.prefix == "" {
		return name
	}
	return g.prefix + strings.ToUpper(name[:1]) + name[1:]
}

// api 给编解码入口起名：wire 包内导出给 aps-solver，镜像测试里加 mirror 前缀。
func (g *goEmitter) api(name string) string {
	return g.fn(strings.ToUpper(name[:1]) + name[1:])
}

func goFieldType(f field) string {
	switch {
	case f.kind == kindList:
		return "[]" + f.row.name
	case f.named != "":
		return f.named
	default:
		return kindGoTypes[f.kind]
	}
}

func rowSizeConst(m *message) string {
	return lowerFirst(m.name) + "Size"
}

// readScalar 返回从 src[off:] 读出字段值的 Go 表达式（bool 另行校验取值）。
func (g *goEmitter) readScalar(f field, src string, off int) string {
	var raw string
	switch f.kind {
	case kindU8:
		raw = fmt.Sprintf("%s[%d]", src, off)
	case kindU16:
		raw = fmt.Sprintf("binary.LittleEndian.Uint16(%s[%d:])", src, off)
	case kindU32:
		raw = fmt.Sprintf("binary.LittleEndian.Uint32(%s[%d:])", src, off)
	case kindI32:
		raw = fmt.Sprintf("int32(binary.LittleEndian.Uint32(%s[%d:]))", src, off)
	case kindI64:
		raw = fmt.Sprintf("int64(binary.LittleEndian.Uint64(%s[%d:]))", src, off)
	case kindU64:
		raw = fmt.Sprintf("binary.LittleEndian.Uint64(%s[%d:])", src, off)
	case kindBool:
		return fmt.Sprintf("%s[%d] == 1", src, off)
	}
	if f.named != "" {
		return g.typeName(f.named) + "(" + raw + ")"
	}
	return raw
}

func (g *goEmitter) boolChecks(fields []field, src string) {
	off := 0
	for _, f := range fields {
		if f.kind == kindBool {
			g.p("if %s[%d] > 1 {", src, off)
			g.p("return m, false")
			g.p("}")
		}
		off += kindSizes[f.kind]
	}
}

// enumRange 返回具名枚举的最小、最大值常量；协议表只允许 u8 上取互不重复的连续值的枚举，生成器据此在解码时内联值域检查。
func enumRange(name string) (low enumValue, high enumValue) {
	for _, e := range enums {
		if e.goType != name {
			continue
		}
		if len(e.values) == 0 {
			panic("wiregen: 枚举 " + name + " 没有取值")
		}
		var seen [256]bool
		low, high = e.values[0], e.values[0]
		for _, v := range e.values {
			if v.value < 0 || v.value > 255 || seen[v.value] {
				panic("wiregen: 枚举 " + name + " 的取值必须是互不重复的 u8")
			}
			seen[v.value] = true
			if v.value < low.value {
				low = v
			}
			if v.value > high.value {
				high = v
			}
		}
		if high.value-low.value+1 != len(e.values) {
			panic("wiregen: 枚举 " + name + " 的取值不连续，解码期值域检查只支持连续取值")
		}
		return low, high
	}
	panic("wiregen: 未定义的枚举 " + name)
}

// enumChecks 在解码时拒绝越界的具名枚举字节。
func (g *goEmitter) enumChecks(fields []field, src string) {
	off := 0
	for _, f := range fields {
		if f.named != "" {
			if f.kind != kindU8 {
				panic("wiregen: 具名枚举字段 " + f.name + " 必须是 u8")
			}
			low, high := enumRange(f.named)
			cond := fmt.Sprintf("%s[%d] > byte(%s)", src, off, g.typeName(high.goName))
			if low.value != 0 {
				cond = fmt.Sprintf("%s[%d] < byte(%s) || %s", src, off, g.typeName(low.goName), cond)
			}
			g.p("if %s {", cond)
			g.p("return m, false")
			g.p("}")
		}
		off += kindSizes[f.kind]
	}
}

func (g *goEmitter) emitDecode(m *message) {
	g.p("func %s(b []byte) (%s, bool) {", g.api("decode"+m.name), g.typeName(m.name))
	g.p("var m %s", g.typeName(m.name))
	if hasList(m) {
		g.p("var n int")
		g.p("var ok bool")
	}
	for _, seg := range segmentsOf(m) {
		if seg.list == nil {
			size := scalarSize(seg.scalars)
			g.p("if len(b) < %d {", size)
			g.p("return m, false")
			g.p("}")
			g.boolChecks(seg.scalars, "b")
			g.enumChecks(seg.scalars, "b")
			off := 0
			for _, f := range seg.scalars {
				if f.kind != kindPad3 {
					g.p("m.%s = %s", f.name, g.readScalar(f, "b", off))
				}
				off += kindSizes[f.kind]
			}
			g.p("b = b[%d:]", size)
			continue
		}
		f := *seg.list
		sizeName := rowSizeConst(f.row)
		g.p("n, b, ok = %s(b, %s)", g.fn("listRows"), sizeName)
		g.p("if !ok {")
		g.p("return m, false")
		g.p("}")
		g.p("m.%s = make([]%s, n)", f.name, g.typeName(f.row.name))
		g.p("for i := range m.%s {", f.name)
		g.p("row := b[i*%s:]", sizeName)
		g.boolChecks(f.row.fields, "row")
		g.enumChecks(f.row.fields, "row")
		g.p("m.%s[i] = %s{", f.name, g.typeName(f.row.name))
		off := 0
		for _, rf := range f.row.fields {
			if rf.kind != kindPad3 {
				g.p("%s: %s,", rf.name, g.readScalar(rf, "row", off))
			}
			off += kindSizes[rf.kind]
		}
		g.p("}")
		g.p("}")
		g.p("b = b[n*%s:]", sizeName)
	}
	g.p("return m, len(b) == 0")
	g.p("}")
	g.p("")
}

func (g *goEmitter) appendScalar(f field, src string) {
	value := src + "." + f.name
	switch f.kind {
	case kindU8:
		g.p("b = append(b, byte(%s))", value)
	case kindU16:
		g.p("b = binary.LittleEndian.AppendUint16(b, %s)", value)
	case kindU32:
		g.p("b = binary.LittleEndian.AppendUint32(b, %s)", value)
	case kindI32:
		g.p("b = binary.LittleEndian.AppendUint32(b, uint32(%s))", value)
	case kindI64:
		g.p("b = binary.LittleEndian.AppendUint64(b, uint64(%s))", value)
	case kindU64:
		g.p("b = binary.LittleEndian.AppendUint64(b, %s)", value)
	case kindBool:
		g.p("b = %s(b, %s)", g.fn("appendBool"), value)
	case kindPad3:
		g.p("b = append(b, 0, 0, 0)")
	}
}

func (g *goEmitter) emitEncode(m *message) {
	g.p("func %s(m %s) []byte {", g.api("encode"+m.name), g.typeName(m.name))
	capacity := []string{}
	for _, seg := range segmentsOf(m) {
		if seg.list == nil {
			capacity = append(capacity, fmt.Sprint(scalarSize(seg.scalars)))
			continue
		}
		capacity = append(capacity, fmt.Sprintf("4+len(m.%s)*%s", seg.list.name, rowSizeConst(seg.list.row)))
	}
	g.p("b := make([]byte, 0, %s)", strings.Join(capacity, "+"))
	for _, seg := range segmentsOf(m) {
		if seg.list == nil {
			for _, f := range seg.scalars {
				g.appendScalar(f, "m")
			}
			continue
		}
		f := *seg.list
		g.p("b = binary.LittleEndian.AppendUint32(b, uint32(len(m.%s)))", f.name)
		g.p("for _, row := range m.%s {", f.name)
		for _, rf := range f.row.fields {
			g.appendScalar(rf, "row")
		}
		g.p("}")
	}
	g.p("return b")
	g.p("}")
	g.p("")
}

func (g *goEmitter) emitListRows() {
	g.p("// %s 读出表行数，并确认剩下的字节容得下这么多行。", g.fn("listRows"))
	g.p("func %s(b []byte, rowSize int) (int, []byte, bool) {", g.fn("listRows"))
	g.p("if len(b) < 4 {")
	g.p("return 0, b, false")
	g.p("}")
	g.p("n := binary.LittleEndian.Uint32(b)")
	g.p("b = b[4:]")
	g.p("if uint64(n)*uint64(rowSize) > uint64(len(b)) {")
	g.p("return 0, b, false")
	g.p("}")
	g.p("return int(n), b, true")
	g.p("}")
	g.p("")
}

func (g *goEmitter) emitAppendBool() {
	g.p("func %s(b []byte, v bool) []byte {", g.fn("appendBool"))
	g.p("if v {")
	g.p("return append(b, 1)")
	g.p("}")
	g.p("return append(b, 0)")
	g.p("}")
	g.p("")
}

// collectRows 从全部顶层消息收集被引用的行表（先见先列）。行表只能由定长标量组成：编解码把行逐字段内联展开，
// 行里再嵌表是协议表写错了。
func collectRows() []*message {
	var rows []*message
	seen := map[string]bool{}
	for _, t := range topMessages {
		for _, f := range t.msg.fields {
			if f.kind != kindList || seen[f.row.name] {
				continue
			}
			seen[f.row.name] = true
			for _, rf := range f.row.fields {
				if rf.kind == kindList {
					panic("wiregen: 行表 " + f.row.name + " 不能再嵌套表 " + rf.name)
				}
			}
			rows = append(rows, f.row)
		}
	}
	return rows
}

func (g *goEmitter) emitStruct(m *message) {
	g.p("type %s struct {", m.name)
	for _, f := range m.fields {
		if f.kind != kindPad3 {
			g.p("%s %s", f.name, goFieldType(f))
		}
	}
	g.p("}")
	g.p("")
}

const generatedNotice = "// Code generated by solver_go/cmd/wiregen. DO NOT EDIT."

func generateWireGo(hash uint64, rows []*message) ([]byte, error) {
	g := &goEmitter{}
	g.p(generatedNotice)
	g.p("")
	g.p("// Package wire 是 aps-solver 一侧的二进制帧编解码：解码 Python 发来的请求，编码回给 Python 的响应。")
	g.p("package wire")
	g.p("")
	g.p(`import "encoding/binary"`)
	g.p("")
	g.p("// SchemaHash 是协议表的 FNV-1a 64 位指纹，请求帧头与响应帧头都以它开头。")
	g.p("const SchemaHash uint64 = 0x%016x", hash)
	g.p("")
	g.p("const (")
	g.p("RequestHeaderSize = %d", requestHeaderSize)
	g.p("ResponseHeaderSize = %d", responseHeaderSize)
	g.p("MaxBodyBytes = %d", maxBodyBytes)
	g.p(")")
	g.p("")
	for _, e := range enums {
		g.p("type %s uint8", e.goType)
		g.p("")
		g.p("const (")
		for _, v := range e.values {
			g.p("%s %s = %d", v.goName, e.goType, v.value)
		}
		g.p(")")
		g.p("")
	}
	for _, c := range plainConsts {
		g.p("const %s %s = %d", c.goName, c.goType, c.value)
		g.p("")
	}
	g.p("// SolveObjectiveSpec 是一个优化目标的规格：Targets 是它作主目标时的搜索方向（目标序），Metrics 是它作方向时的评分指标序。")
	g.p("type SolveObjectiveSpec struct {")
	g.p("Targets [3]SolveObjective")
	g.p("Metrics []SolveMetric")
	g.p("}")
	g.p("")
	g.p("// ObjectiveSpecOf 是优化目标规格的唯一常量表，与 Python core/models/wire_objectives_gen.py 同源。")
	g.p("func ObjectiveSpecOf(obj SolveObjective) SolveObjectiveSpec {")
	g.p("var s SolveObjectiveSpec")
	g.p("switch obj {")
	for _, spec := range solveObjectiveSpecs {
		g.p("case %s:", spec.goName)
		g.p("s = SolveObjectiveSpec{")
		g.p("Targets: [3]SolveObjective{%s},", strings.Join(spec.targets[:], ", "))
		g.p("Metrics: []SolveMetric{%s},", strings.Join(spec.metrics, ", "))
		g.p("}")
	}
	g.p("}")
	g.p("return s")
	g.p("}")
	g.p("")
	g.p("const (")
	for _, r := range rows {
		g.p("%s = %d", rowSizeConst(r), scalarSize(r.fields))
	}
	g.p(")")
	g.p("")
	for _, r := range rows {
		g.emitStruct(r)
	}
	for _, t := range topMessages {
		g.emitStruct(t.msg)
	}
	g.p("// RequestHeader 是通过帧头校验的请求帧头。")
	g.p("type RequestHeader struct {")
	g.p("Command CommandID")
	g.p("RequestSeq uint32")
	g.p("BodyLen uint32")
	g.p("}")
	g.p("")
	g.p("// ParseRequestHeader 核对协议指纹、标志位、保留位、命令号和体长；不合格返回 false，调用方按帧损坏处理。")
	g.p("func ParseRequestHeader(b *[RequestHeaderSize]byte) (RequestHeader, bool) {")
	g.p("h := RequestHeader{")
	g.p("Command: CommandID(b[8]),")
	g.p("RequestSeq: binary.LittleEndian.Uint32(b[12:]),")
	g.p("BodyLen: binary.LittleEndian.Uint32(b[16:]),")
	g.p("}")
	known := []string{}
	for _, c := range commands {
		if c.request == nil {
			known = append(known, fmt.Sprintf("(h.Command == %s && h.BodyLen == 0)", c.value.goName))
		} else {
			known = append(known, "h.Command == "+c.value.goName)
		}
	}
	g.p("known := %s", strings.Join(known, " || "))
	g.p("return h, binary.LittleEndian.Uint64(b[0:]) == SchemaHash && b[9] == 0 && binary.LittleEndian.Uint16(b[10:]) == 0 && known && h.BodyLen <= MaxBodyBytes")
	g.p("}")
	g.p("")
	g.p("// EncodeResponseFrame 拼出完整响应帧：24 字节帧头、确定性结果体、观测体。")
	g.p("func EncodeResponseFrame(kind FrameKind, command CommandID, seq uint32, det []byte, obs []byte) []byte {")
	g.p("b := make([]byte, 0, ResponseHeaderSize+len(det)+len(obs))")
	g.p("b = binary.LittleEndian.AppendUint64(b, SchemaHash)")
	g.p("b = append(b, byte(kind), byte(command), 0, 0)")
	g.p("b = binary.LittleEndian.AppendUint32(b, seq)")
	g.p("b = binary.LittleEndian.AppendUint32(b, uint32(len(det)))")
	g.p("b = binary.LittleEndian.AppendUint32(b, uint32(len(obs)))")
	g.p("b = append(b, det...)")
	g.p("return append(b, obs...)")
	g.p("}")
	g.p("")
	needList, needBool := false, false
	for _, t := range topMessages {
		if t.dir == pythonEncodes {
			g.emitDecode(t.msg)
			needList = needList || hasList(t.msg)
		} else {
			g.emitEncode(t.msg)
			needBool = needBool || usesBool(t.msg)
		}
	}
	if needList {
		g.emitListRows()
	}
	if needBool {
		g.emitAppendBool()
	}
	return format.Source(g.b.Bytes())
}

func generateMirrorGo(rows []*message) ([]byte, error) {
	g := &goEmitter{qualifier: "wire.", prefix: "mirror"}
	g.p(generatedNotice)
	g.p("")
	g.p("package main")
	g.p("")
	g.p("import (")
	g.p(`"encoding/binary"`)
	g.p("")
	g.p(`"aps/solver_go/internal/wire"`)
	g.p(")")
	g.p("")
	g.p("// 进程测试扮演 Python 宿主：编码请求、解码响应，与 Python 生成物 core/infrastructure/wire_codec.py 同出一张协议表。")
	g.p("")
	g.p("type mirrorResponseHeader struct {")
	g.p("Kind wire.FrameKind")
	g.p("Command wire.CommandID")
	g.p("Seq uint32")
	g.p("DetLen uint32")
	g.p("ObsLen uint32")
	g.p("}")
	g.p("")
	g.p("func mirrorEncodeRequestHeader(command wire.CommandID, seq uint32, bodyLen uint32) []byte {")
	g.p("b := make([]byte, 0, wire.RequestHeaderSize)")
	g.p("b = binary.LittleEndian.AppendUint64(b, wire.SchemaHash)")
	g.p("b = append(b, byte(command), 0, 0, 0)")
	g.p("b = binary.LittleEndian.AppendUint32(b, seq)")
	g.p("return binary.LittleEndian.AppendUint32(b, bodyLen)")
	g.p("}")
	g.p("")
	g.p("func mirrorParseResponseHeader(b []byte) (mirrorResponseHeader, bool) {")
	g.p("if len(b) != wire.ResponseHeaderSize {")
	g.p("return mirrorResponseHeader{}, false")
	g.p("}")
	g.p("h := mirrorResponseHeader{")
	g.p("Kind: wire.FrameKind(b[8]),")
	g.p("Command: wire.CommandID(b[9]),")
	g.p("Seq: binary.LittleEndian.Uint32(b[12:]),")
	g.p("DetLen: binary.LittleEndian.Uint32(b[16:]),")
	g.p("ObsLen: binary.LittleEndian.Uint32(b[20:]),")
	g.p("}")
	g.p("return h, binary.LittleEndian.Uint64(b[0:]) == wire.SchemaHash && binary.LittleEndian.Uint16(b[10:]) == 0")
	g.p("}")
	g.p("")
	needList, needBool := false, false
	for _, t := range topMessages {
		if t.dir == pythonEncodes {
			g.emitEncode(t.msg)
			needBool = needBool || usesBool(t.msg)
		} else {
			g.emitDecode(t.msg)
			needList = needList || hasList(t.msg)
		}
	}
	g.p("const (")
	for _, r := range rows {
		g.p("%s = %d", rowSizeConst(r), scalarSize(r.fields))
	}
	g.p(")")
	g.p("")
	if needList {
		g.emitListRows()
	}
	if needBool {
		g.emitAppendBool()
	}
	return format.Source(g.b.Bytes())
}

// ---------------------------------------------------------------- Python 生成

type pyEmitter struct {
	b bytes.Buffer
}

func (e *pyEmitter) p(format string, args ...any) {
	fmt.Fprintf(&e.b, format, args...)
	e.b.WriteByte('\n')
}

func pyStructName(name string) string {
	return "_" + upperSnake(name)
}

func pyFormat(fields []field) string {
	var b strings.Builder
	b.WriteByte('<')
	for _, f := range fields {
		b.WriteString(kindPyFormats[f.kind])
	}
	return b.String()
}

func pyFieldType(f field, dir direction) string {
	if f.kind == kindList {
		if dir == pythonEncodes {
			return "Sequence[" + f.row.name + "]"
		}
		return "List[" + f.row.name + "]"
	}
	return kindPyTypes[f.kind]
}

func valueFields(fields []field) []field {
	var out []field
	for _, f := range fields {
		if f.kind != kindPad3 {
			out = append(out, f)
		}
	}
	return out
}

// namedTuple 生成 Go 编码的顶层消息与行表的 NamedTuple，字段取解码出的类型：表字段是 List，其余是标量。
// 行表只含定长标量（collectRows 保证），所以同时出现在请求里的行表也用这一份。
func (e *pyEmitter) namedTuple(m *message) {
	e.p("")
	e.p("")
	e.p("class %s(NamedTuple):", m.name)
	for _, f := range valueFields(m.fields) {
		e.p("    %s: %s", snake(f.name), pyFieldType(f, goEncodes))
	}
}

// enumChecks 在解码后拒绝越界的具名枚举值；values 是取出该字段全部取值的 Python 表达式。
func (e *pyEmitter) enumChecks(fields []field, values func(name string) string) {
	for _, f := range valueFields(fields) {
		if f.named != "" {
			low, high := enumRange(f.named)
			e.p("    _check_enum(%s, %s, %s)", values(snake(f.name)), low.pyName, high.pyName)
		}
	}
}

// requestTuple 生成 Python 编码的顶层消息：未置位的输出位，其专属字段一律为空，所以字段都以空值为默认，调用方只写
// 自己那几位用到的字段。没有合法零值的具名枚举（如评估模式）没有空值，调用方必填，只能排在消息开头。
func (e *pyEmitter) requestTuple(m *message) {
	e.p("")
	e.p("")
	e.p("class %s(NamedTuple):", m.name)
	defaulted := false
	for _, f := range valueFields(m.fields) {
		if f.named != "" {
			if low, _ := enumRange(f.named); low.value != 0 {
				if defaulted {
					panic("wiregen: " + m.name + " 的枚举字段 " + f.name + " 没有合法零值，必须排在带默认值的字段之前")
				}
				e.p("    %s: %s", snake(f.name), pyFieldType(f, pythonEncodes))
				continue
			}
		}
		defaulted = true
		empty := "0"
		switch f.kind {
		case kindList:
			empty = "()"
		case kindBool:
			empty = "False"
		}
		e.p("    %s: %s = %s", snake(f.name), pyFieldType(f, pythonEncodes), empty)
	}
}

func (e *pyEmitter) encodeFunction(m *message) {
	e.p("")
	e.p("")
	e.p("def encode_%s(message: %s) -> bytes:", snake(m.name), m.name)
	segs := segmentsOf(m)
	for i, seg := range segs {
		var line string
		if seg.list == nil {
			names := []string{}
			for _, f := range valueFields(seg.scalars) {
				names = append(names, "message."+snake(f.name))
			}
			line = fmt.Sprintf("%s.pack(%s)", pyStructName(fmt.Sprintf("%s_head_%d", m.name, i)), strings.Join(names, ", "))
			if i == 0 {
				e.p("    parts = [%s]", line)
			} else {
				e.p("    parts.append(%s)", line)
			}
			continue
		}
		f := *seg.list
		attr := "message." + snake(f.name)
		if i == 0 {
			e.p("    parts = [_LIST_COUNT.pack(len(%s))]", attr)
		} else {
			e.p("    parts.append(_LIST_COUNT.pack(len(%s)))", attr)
		}
		e.p("    parts.extend(%s.pack(*row) for row in %s)", pyStructName(f.row.name), attr)
	}
	e.p("    return b\"\".join(parts)")
}

func (e *pyEmitter) decodeFunction(m *message) {
	e.p("")
	e.p("")
	e.p("def decode_%s(buf: bytes) -> %s:", snake(m.name), m.name)
	e.p("    reader = _Reader(buf)")
	segs := segmentsOf(m)
	values := []string{}
	for i, seg := range segs {
		if seg.list == nil {
			names := []string{}
			for _, f := range valueFields(seg.scalars) {
				names = append(names, snake(f.name))
			}
			target := strings.Join(names, ", ")
			if len(names) == 1 {
				target = "(" + names[0] + ",)"
			}
			e.p("    %s = reader.fixed(%s)", target, pyStructName(fmt.Sprintf("%s_head_%d", m.name, i)))
			e.enumChecks(seg.scalars, func(name string) string { return "(" + name + ",)" })
			values = append(values, names...)
			continue
		}
		f := *seg.list
		name := snake(f.name)
		e.p("    %s = [%s._make(values) for values in reader.rows(%s)]", name, f.row.name, pyStructName(f.row.name))
		e.enumChecks(f.row.fields, func(field string) string { return "(row." + field + " for row in " + name + ")" })
		values = append(values, name)
	}
	e.p("    reader.finish()")
	e.p("    return %s(%s)", m.name, strings.Join(values, ", "))
}

func generatePython(hash uint64, rows []*message) []byte {
	e := &pyEmitter{}
	e.p(`"""Python 宿主一侧的 aps-solver 二进制帧编解码：编码请求、解码响应。`)
	e.p("")
	e.p("由 solver_go/cmd/wiregen 按唯一一张协议表生成，不要手改；改协议改 wiregen 的协议表，在 solver_go 目录运行")
	e.p("``go run ./cmd/wiregen`` 重新生成，``go run ./cmd/wiregen --check`` 核对生成物与协议表一致。")
	e.p(`"""`)
	e.p("")
	e.p("from __future__ import annotations")
	e.p("")
	e.p("import struct")
	e.p("from typing import Any, Iterable, Iterator, List, NamedTuple, Sequence, Tuple")
	e.p("")
	e.p("WIRE_SCHEMA_HASH = 0x%016x", hash)
	e.p("REQUEST_HEADER_SIZE = %d", requestHeaderSize)
	e.p("RESPONSE_HEADER_SIZE = %d", responseHeaderSize)
	e.p("MAX_WIRE_BODY_BYTES = %d", maxBodyBytes)
	for _, en := range enums {
		e.p("")
		for _, v := range en.values {
			e.p("%s = %d", v.pyName, v.value)
		}
	}
	e.p("")
	for _, c := range plainConsts {
		e.p("%s = %d", c.pyName, c.value)
	}
	e.p("")
	e.p(`_REQUEST_HEADER = struct.Struct("<QBBHII")`)
	e.p(`_RESPONSE_HEADER = struct.Struct("<QBBHIII")`)
	e.p(`_LIST_COUNT = struct.Struct("<I")`)
	for _, t := range topMessages {
		for i, seg := range segmentsOf(t.msg) {
			if seg.list == nil {
				e.p(`%s = struct.Struct("%s")`, pyStructName(fmt.Sprintf("%s_head_%d", t.msg.name, i)), pyFormat(seg.scalars))
			}
		}
	}
	for _, r := range rows {
		e.p(`%s = struct.Struct("%s")`, pyStructName(r.name), pyFormat(r.fields))
	}
	e.p("")
	e.p("")
	e.p("class WireFormatError(ValueError):")
	e.p(`    """内核响应字节与协议表不符。"""`)
	e.p("")
	e.p("")
	e.p("class ResponseHeader(NamedTuple):")
	e.p("    frame_kind: int")
	e.p("    command_id: int")
	e.p("    request_seq: int")
	e.p("    det_len: int")
	e.p("    obs_len: int")
	e.messageClasses(rows)
	e.p("")
	e.p("")
	e.p("class _Reader:")
	e.p("    def __init__(self, buf: bytes) -> None:")
	e.p("        self._buf = memoryview(buf)")
	e.p("        self._offset = 0")
	e.p("")
	e.p("    def _take(self, size: int) -> memoryview:")
	e.p("        start = self._offset")
	e.p("        end = start + size")
	e.p("        if end > len(self._buf):")
	e.p(`            raise WireFormatError("内核响应字节不足")`)
	e.p("        self._offset = end")
	e.p("        return self._buf[start:end]")
	e.p("")
	e.p("    def fixed(self, layout: struct.Struct) -> Tuple[Any, ...]:")
	e.p("        return layout.unpack(self._take(layout.size))")
	e.p("")
	e.p("    def rows(self, layout: struct.Struct) -> Iterator[Tuple[Any, ...]]:")
	e.p("        (count,) = self.fixed(_LIST_COUNT)")
	e.p("        return layout.iter_unpack(self._take(count * layout.size))")
	e.p("")
	e.p("    def finish(self) -> None:")
	e.p("        if self._offset != len(self._buf):")
	e.p(`            raise WireFormatError("内核响应带有多余字节")`)
	e.p("")
	e.p("")
	e.p("def _check_enum(values: Iterable[int], low: int, high: int) -> None:")
	e.p("    for value in values:")
	e.p("        if not low <= value <= high:")
	e.p(`            raise WireFormatError("内核响应的枚举值越界")`)
	e.p("")
	e.p("")
	e.p("def encode_request_header(command_id: int, request_seq: int, body_len: int) -> bytes:")
	e.p("    return _REQUEST_HEADER.pack(WIRE_SCHEMA_HASH, command_id, 0, 0, request_seq, body_len)")
	e.p("")
	e.p("")
	e.p("def decode_response_header(buf: bytes) -> ResponseHeader:")
	e.p("    schema_hash, frame_kind, command_id, reserved, request_seq, det_len, obs_len = _RESPONSE_HEADER.unpack(buf)")
	e.p("    if schema_hash != WIRE_SCHEMA_HASH or reserved != 0:")
	e.p(`        raise WireFormatError("内核响应帧头与协议表不符")`)
	e.p("    if frame_kind in (FRAME_OK, FRAME_ADMISSION_REJECTED):")
	e.p("        if obs_len != _COMMAND_OBSERVATION_HEAD_0.size:")
	e.p(`            raise WireFormatError("内核响应帧头与协议表不符")`)
	e.p("    elif frame_kind == FRAME_SOLVE_PROGRESS:")
	e.p("        if obs_len != 0:")
	e.p(`            raise WireFormatError("内核响应帧头与协议表不符")`)
	e.p("    else:")
	e.p(`        raise WireFormatError("内核响应帧头与协议表不符")`)
	e.p("    return ResponseHeader(frame_kind, command_id, request_seq, det_len, obs_len)")
	e.codecFunctions()
	return e.b.Bytes()
}

func generatePythonObjectives() []byte {
	e := &pyEmitter{}
	e.p(`"""排产优化目标探索方向与评分指标顺序常量（与 Go internal/wire.ObjectiveSpecOf 同源）。`)
	e.p("")
	e.p("由 solver_go/cmd/wiregen 按唯一一张协议表生成，不要手改；改目标规格改 wiregen，在 solver_go 目录运行")
	e.p("``go run ./cmd/wiregen`` 重新生成，``go run ./cmd/wiregen --check`` 核对生成物与协议表一致。")
	e.p(`"""`)
	e.p("")
	e.p("from __future__ import annotations")
	e.p("")
	e.p("from types import MappingProxyType")
	e.p("from typing import Mapping, Tuple")
	e.p("")
	e.p("SOLVE_OBJECTIVE_TARGETS: Mapping[str, Tuple[str, ...]] = MappingProxyType(")
	e.p("    {")
	for _, spec := range solveObjectiveSpecs {
		items := make([]string, len(spec.targets))
		for i, t := range spec.targets {
			items[i] = fmt.Sprintf("%q", objectivePyKeys[t])
		}
		e.p("        %q: (%s),", spec.pyKey, strings.Join(items, ", "))
	}
	e.p("    }")
	e.p(")")
	e.p("")
	e.p("SOLVE_OBJECTIVE_METRICS: Mapping[str, Tuple[str, ...]] = MappingProxyType(")
	e.p("    {")
	for _, spec := range solveObjectiveSpecs {
		items := make([]string, len(spec.metrics))
		for i, m := range spec.metrics {
			items[i] = fmt.Sprintf("%q", metricPyKeys[m])
		}
		line := fmt.Sprintf("        %q: (%s),", spec.pyKey, strings.Join(items, ", "))
		if len(line) <= 120 {
			e.p("%s", line)
		} else {
			e.p("        %q: (", spec.pyKey)
			for _, item := range items {
				e.p("            %s,", item)
			}
			e.p("        ),")
		}
	}
	e.p("    }")
	e.p(")")
	e.p("")
	e.p(`__all__ = ["SOLVE_OBJECTIVE_METRICS", "SOLVE_OBJECTIVE_TARGETS"]`)
	return e.b.Bytes()
}

func (e *pyEmitter) messageClasses(rows []*message) {
	for _, r := range rows {
		e.namedTuple(r)
	}
	for _, t := range topMessages {
		if t.dir == pythonEncodes {
			e.requestTuple(t.msg)
		} else {
			e.namedTuple(t.msg)
		}
	}
}

func (e *pyEmitter) codecFunctions() {
	for _, t := range topMessages {
		if t.dir == pythonEncodes {
			e.encodeFunction(t.msg)
		} else {
			e.decodeFunction(t.msg)
		}
	}
}

// collectRequestResourceFields 只从请求方向（pythonEncodes）的消息及其行表收集受 gatecheck T1 监管的字段，
// 键形如 "StructName.FieldName"，按字典序去重排序。
func collectRequestResourceFields() []string {
	var out []string
	seenMsg := map[string]bool{}
	var visit func(m *message)
	visit = func(m *message) {
		if seenMsg[m.name] {
			return
		}
		seenMsg[m.name] = true
		for _, f := range m.fields {
			if f.kind == kindPad3 {
				continue
			}
			if m.allResourceFields || f.resource {
				out = append(out, m.name+"."+f.name)
			}
			if f.kind == kindList {
				visit(f.row)
			}
		}
	}
	for _, t := range topMessages {
		if t.dir == pythonEncodes {
			visit(t.msg)
		}
	}
	slices.Sort(out)
	return out
}

func generateGatecheckWireResources() ([]byte, error) {
	g := &goEmitter{}
	g.p(generatedNotice)
	g.p("")
	g.p("package main")
	g.p("")
	g.p("// wireResourceFieldSpecs 是 internal/wire 请求方向受 T1 监管的资源、日历、班次、停机与资质字段清单（键为 StructName.FieldName）。")
	g.p("var wireResourceFieldSpecs = map[string]bool{")
	for _, key := range collectRequestResourceFields() {
		g.p("%q: true,", key)
	}
	g.p("}")
	return format.Source(g.b.Bytes())
}

// ---------------------------------------------------------------- 入口

// output 是一份生成物：路径与它应有的内容。
type output struct {
	path    string
	content []byte
}

func outputs(moduleRoot string, hash uint64) ([]output, error) {
	rows := collectRows()
	wireGo, err := generateWireGo(hash, rows)
	if err != nil {
		return nil, fmt.Errorf("format wire_gen.go: %w", err)
	}
	mirrorGo, err := generateMirrorGo(rows)
	if err != nil {
		return nil, fmt.Errorf("format wire_mirror_gen_test.go: %w", err)
	}
	gatecheckResourcesGo, err := generateGatecheckWireResources()
	if err != nil {
		return nil, fmt.Errorf("format wire_resources_gen.go: %w", err)
	}
	return []output{
		{filepath.Join(moduleRoot, "internal", "wire", "wire_gen.go"), wireGo},
		{filepath.Join(moduleRoot, "cmd", "aps-solver", "wire_mirror_gen_test.go"), mirrorGo},
		{filepath.Join(moduleRoot, "..", "core", "infrastructure", "wire_codec.py"), generatePython(hash, rows)},
		{filepath.Join(moduleRoot, "..", "core", "models", "wire_objectives_gen.py"), generatePythonObjectives()},
		{filepath.Join(moduleRoot, "cmd", "gatecheck", "wire_resources_gen.go"), gatecheckResourcesGo},
	}, nil
}

func main() {
	check := flag.Bool("check", false, "只核对生成物与协议表是否一致，不写文件")
	flag.Parse()
	moduleRoot, err := os.Getwd()
	if err != nil {
		fmt.Fprintln(os.Stderr, "wiregen:", err)
		os.Exit(2)
	}
	if _, err := os.Stat(filepath.Join(moduleRoot, "go.mod")); err != nil {
		fmt.Fprintln(os.Stderr, "wiregen: 请在 solver_go 目录运行（找不到 go.mod）")
		os.Exit(2)
	}
	hash := schemaHash()
	files, err := outputs(moduleRoot, hash)
	if err != nil {
		fmt.Fprintln(os.Stderr, "wiregen:", err)
		os.Exit(2)
	}
	stale := 0
	for _, f := range files {
		if *check {
			if !upToDate(f) {
				fmt.Fprintf(os.Stderr, "wiregen --check: %s 与协议表不一致，请在 solver_go 目录运行 go run ./cmd/wiregen 重新生成\n", f.path)
				stale++
			}
			continue
		}
		if err := write(f); err != nil {
			fmt.Fprintln(os.Stderr, "wiregen:", err)
			os.Exit(2)
		}
	}
	if stale > 0 {
		os.Exit(1)
	}
	fmt.Printf("wiregen: schema hash 0x%016x, %d files %s\n", hash, len(files), map[bool]string{true: "checked", false: "written"}[*check])
}

// upToDate 核对一份生成物：内容逐字节相同。
func upToDate(f output) bool {
	current, err := os.ReadFile(f.path)
	return err == nil && bytes.Equal(current, f.content)
}

// write 写出一份生成物。
func write(f output) error {
	return os.WriteFile(f.path, f.content, 0o644)
}
