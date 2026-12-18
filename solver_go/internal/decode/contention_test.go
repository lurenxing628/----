package decode

import (
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// contentionRequest 是 n 批争用同一台设备、同一名人员的 SGS 请求：每批一道 1h 自制工序（auto 时只给工种、自动派工，否则双固定），
// 全部同一放行时刻、同为普通优先级；交期按批次在两周里错开，派工规则 rule。日历周一到周五 08:00–16:00，窗口足够排完。
func contentionRequest(n int, auto bool, rule wire.SolveDispatchRule) wire.SolveRequest {
	w := world{machines: 1, operators: 1, types: [][2]uint32{{0, 0}}, auths: [][3]int32{{0, 0, 1}}}
	req := w.request()
	days := int32(n/8*7/5 + 8)
	req.CalLastDay, req.WindowEndExclUs = monday+days, at(monday+days, 0)
	req.AutoAssign, req.DispatchRule = auto, rule
	for i := range n {
		req.SolveBatches = append(req.SolveBatches, batch(wire.SolvePriorityNormal, monday+int32(i%14)))
		op := internalOp(uint32(i), int64(10*(i+1)), 1, 0, hourUs)
		if !auto {
			op = fixed(op, 0, 0)
		}
		req.SolveOps = append(req.SolveOps, op)
	}
	finalize(&req, nil)
	return req
}

// TestContentionSchedulesBackToBack：争用同一对机人的 n 批全部排出且首尾相接（每个工作日 08:00–16:00 排满 8 道）。
func TestContentionSchedulesBackToBack(t *testing.T) {
	for _, c := range []struct {
		auto bool
		rule wire.SolveDispatchRule
	}{{false, wire.SolveRuleSlack}, {true, wire.SolveRuleCr}, {true, wire.SolveRuleAtc}} {
		req := contentionRequest(120, c.auto, c.rule)
		card := cardOf(t, &req)
		out := decodeOnce(&card, configured(&req))
		if len(out.Results) != 120 || out.Metrics.FailedOps != 0 {
			t.Fatalf("自动派工=%v 规则=%d：排出 %d 道、失败 %d 道", c.auto, c.rule, len(out.Results), out.Metrics.FailedOps)
		}
		for k, row := range out.Results {
			workday := int32(k / 8)
			day, slotInDay := workday/5*7+workday%5, int64(k%8)
			if row.StartUs != at(monday+day, 8+slotInDay) || row.EndUs != row.StartUs+hourUs {
				t.Fatalf("自动派工=%v 规则=%d：第 %d 道 [%d, %d) 不首尾相接，应从 %d 开工", c.auto, c.rule, k, row.StartUs, row.EndUs,
					at(monday+day, 8+slotInDay))
			}
		}
	}
}

// BenchmarkContention300 是 300 批争用同一对机人的单趟 SGS 解码（双固定、slack），一个 Workspace 反复复用。
func BenchmarkContention300(b *testing.B) {
	req := contentionRequest(300, false, wire.SolveRuleSlack)
	frame, _, ok := model.AdmitFrame(&req)
	if !ok {
		b.Fatal("请求被拒")
	}
	card := frame.Card(model.CardSpec{})
	dec := configured(&req)
	ws := NewWorkspace(&card)
	for b.Loop() {
		Decode(&card, &dec, &ws)
	}
}
