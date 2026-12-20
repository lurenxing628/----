package eval

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

const (
	minuteUs = int64(60_000_000)
	hourUs   = 60 * minuteUs
	dayUs    = 24 * hourUs
	wed      = int32(20705) // 2026-09-09，星期三
)

// at 是纪元日 day 当天 h:m 的本地微秒。
func at(day int32, h, m int64) int64 { return int64(day)*dayUs + h*hourUs + m*minuteUs }

func hm(h, m int64) int64 { return at(wed, h, m) }

// frame 是一帧最小评估请求：日历视界 09-08 至 09-28，周一至周五 08:00-17:00、周末休息，机台与人员全部在用。
func frame(mode wire.EvalMode, machines, operators int) wire.EvalRequest {
	req := wire.EvalRequest{
		Mode: mode, MachineCount: uint32(machines), OperatorCount: uint32(operators),
		CalFirstDay: wed - 1, CalLastDay: wed + 19,
		CalPeriodSets:      []wire.CalPeriodSetRow{{Count: 1}},
		CalPeriods:         []wire.CalPeriodRow{{LowMin: 480, HighMin: 1020}},
		CalMachines:        make([]wire.CalMachineRow, machines),
		CalOperators:       make([]wire.CalOperatorRow, operators),
		MaxOccupancyIssues: 50000,
	}
	for i := range req.CalMachines {
		req.CalMachines[i].State = wire.CalResourceActive
	}
	for i := range req.CalOperators {
		req.CalOperators[i].State = wire.CalResourceActive
		req.CalOperators[i].MaxMachines = 1
	}
	if mode == wire.EvalModeValidateOnly {
		req.QualOperators = make([]wire.RcOperatorInputRow, operators)
	}
	return req
}

func run(t *testing.T, req wire.EvalRequest) wire.EvalResponse {
	t.Helper()
	resp, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("合法请求被拒绝: code=%d subject=%d", rejection.Code, rejection.SubjectIdx)
	}
	return resp
}

func requireRejected(t *testing.T, req wire.EvalRequest, code wire.RejectCode, subject uint32) {
	t.Helper()
	_, rejection, ok := Run(req)
	if ok || rejection.Code != code || rejection.SubjectIdx != subject {
		t.Fatalf("准入结果 ok=%t code=%d subject=%d，期望拒绝 code=%d subject=%d",
			ok, rejection.Code, rejection.SubjectIdx, code, subject)
	}
}

func requireEqual[T comparable](t *testing.T, what string, got, want []T) {
	t.Helper()
	if !slices.Equal(got, want) {
		t.Fatalf("%s\n得到 %+v\n期望 %+v", what, got, want)
	}
}
