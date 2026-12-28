package preflight

import (
	"reflect"
	"slices"
	"testing"

	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

func expectRejected(t *testing.T, w *world, want wire.AdmissionRejection) {
	t.Helper()
	if _, rejection, ok := Run(w.req); ok || rejection != want {
		t.Fatalf("准入 %v %+v，期望拒绝 %+v", ok, rejection, want)
	}
}

// TestRunAdmission：先过 model 准入（越界的模式表；不算产能却带排产止日），再核本包的约定：要算产能时排产止日不早于起日。
func TestRunAdmission(t *testing.T) {
	w := newWorld(wire.PreflightModeDiagnoseSkipped, 1, 1)
	w.op()
	w.req.PfSeeds = []wire.PfSeedRow{{}}
	expectRejected(t, w, wire.AdmissionRejection{Code: wire.RejectInvalidMode})

	w = capacityWorld(1, 1)
	w.op()
	w.req.WindowEndExclUs = midnight(monday)
	expectRejected(t, w, wire.AdmissionRejection{Code: wire.RejectInvalidWindow})
	w.req.EvaluateCapacity = false
	expectRejected(t, w, wire.AdmissionRejection{Code: wire.RejectInvalidMode})
	w.req.WindowEndExclUs = 0
	run(t, w)
	w.req.EvaluateCapacity, w.req.WindowEndExclUs = true, midnight(monday+1)
	if resp := run(t, w); !resp.CapSufficient {
		t.Fatalf("一日窗口的空需求应充足：%+v", overview(resp))
	}
	// 3660 日统一日期预算的排他上界（末日次日零点）应放行，再多一天拒绝。
	w.req.WindowEndExclUs = midnight(monday + probeDays)
	if resp := run(t, w); !resp.CapSufficient {
		t.Fatalf("最大合法窗口（3660 自然日）应放行且充足：%+v", overview(resp))
	}
	w.req.WindowEndExclUs = midnight(monday + probeDays + 1)
	expectRejected(t, w, wire.AdmissionRejection{Code: wire.RejectInvalidWindow})
}

// TestWideArithmetic：num.U128 之积 mul128 对照 32 位分段的独立参照；压力比较精确到交叉相乘（积越过 2^128 仍精确），供给为 0
// 是 +∞。
func TestWideArithmetic(t *testing.T) {
	top := ^uint64(0)
	values := []num.U128{{}, {Lo: 1}, {Lo: top}, {Hi: 1}, {Hi: 1, Lo: top}, {Hi: top, Lo: top}, {Hi: 0x1234_5678_9abc_def0, Lo: 0x0fed_cba9_8765_4321}, {Hi: 3, Lo: 1 << 63}}
	for _, x := range values {
		for _, y := range values {
			if got, want := mul128(x, y), refMul(x, y); got != want {
				t.Fatalf("%x × %x = %x，参照 %x", x, y, got, want)
			}
		}
	}
	large := num.U128{Hi: 1 << 36}
	one := num.U128{Lo: 1}
	cases := []struct {
		name    string
		p, q    pressure
		greater bool
	}{
		{"1/3 大于 1/4", pressure{one, num.U128{Lo: 3}}, pressure{one, num.U128{Lo: 4}}, true},
		{"1/4 不大于 1/3", pressure{one, num.U128{Lo: 4}}, pressure{one, num.U128{Lo: 3}}, false},
		{"2/6 等于 1/3", pressure{num.U128{Lo: 2}, num.U128{Lo: 6}}, pressure{one, num.U128{Lo: 3}}, false},
		{"积超过 2^128 仍精确", pressure{large.Add(one), large}, pressure{large, large}, true},
		{"积超过 2^128 的相等", pressure{large, large}, pressure{one, one}, false},
		{"+∞ 大于有限", pressure{one, num.U128{}}, pressure{large, one}, true},
		{"有限不大于 +∞", pressure{large, one}, pressure{one, num.U128{}}, false},
		{"+∞ 不大于 +∞", pressure{one, num.U128{}}, pressure{large, num.U128{}}, false},
	}
	for _, c := range cases {
		if got := c.p.greater(c.q); got != c.greater {
			t.Errorf("%s：得 %v", c.name, got)
		}
	}
}

// refMul 是按 32 位分段的 128×128 位乘法，低位在前给出 256 位积。
func refMul(x, y num.U128) u256 {
	split := func(v num.U128) [4]uint64 {
		return [4]uint64{v.Lo & 0xffff_ffff, v.Lo >> 32, v.Hi & 0xffff_ffff, v.Hi >> 32}
	}
	a, b := split(x), split(y)
	var limbs [9]uint64
	for i := range a {
		for j := range b {
			limbs[i+j] += a[i] * b[j] & 0xffff_ffff
			limbs[i+j+1] += a[i] * b[j] >> 32
		}
	}
	for k := 0; k < 8; k++ {
		limbs[k+1] += limbs[k] >> 32
		limbs[k] &= 0xffff_ffff
	}
	return u256{limbs[0] | limbs[1]<<32, limbs[2] | limbs[3]<<32, limbs[4] | limbs[5]<<32, limbs[6] | limbs[7]<<32}
}

// TestEvaluateSkipsChainWithoutFixedSuccessorAndKeepsPausedSuccessor：
// 1. 不算产能概览且无固定后道时，空日历帧直接跳过 runChain，与完整日历帧结果完全一致；
// 2. 不算产能概览但存在带首开的暂停后道（PfLedgerPaused + HasFirstStart=true）时，仍触发 runChain 报出 PausedWarnings。
func TestEvaluateSkipsChainWithoutFixedSuccessorAndKeepsPausedSuccessor(t *testing.T) {
	full := newWorld(wire.PreflightModeEvaluate, 1, 1)
	r0 := full.op()
	r1 := full.op(r0)
	full.internal(r0, hourUs, 0, 0)
	full.internal(r1, hourUs, 0, 0)
	want := run(t, full)

	emptyCal := newWorld(wire.PreflightModeEvaluate, 1, 1)
	r0 = emptyCal.op()
	r1 = emptyCal.op(r0)
	emptyCal.internal(r0, hourUs, 0, 0)
	emptyCal.internal(r1, hourUs, 0, 0)
	emptyCal.req.CalFirstDay, emptyCal.req.CalLastDay = 0, 0
	emptyCal.req.CalPeriodSets, emptyCal.req.CalPeriods = []wire.CalPeriodSetRow{{Count: 0}}, nil
	got := run(t, emptyCal)
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("无固定后道时跳过链路推进与带日历结果不一致:\ngot =%+v\nwant=%+v", got, want)
	}

	// 带首开的暂停后道：即使 EvaluateCapacity=false，fixed.successor 仍非空，必须推进链路并产出 PausedWarnings。
	paused := newWorld(wire.PreflightModeEvaluate, 1, 1)
	p0 := paused.op()
	p1 := paused.op(p0)
	paused.internal(p0, 2*hourUs, 0, 0)
	paused.internal(p1, hourUs, -1, -1)
	paused.pause(p1, at(monday, 9))
	resp := run(t, paused)
	wantWarn := []wire.PfPausedWarningRow{{
		RowIdx: uint32(p0), LowerUs: at(monday, 0), SuccRowIdx: uint32(p1), SuccStartUs: at(monday, 9),
	}}
	if !slices.Equal(resp.PausedWarnings, wantWarn) || len(resp.WindowBlocks) != 0 {
		t.Fatalf("暂停后道在 EvaluateCapacity=false 下应触发链路推进产出暂停告警，got warn=%+v blocks=%+v",
			resp.PausedWarnings, resp.WindowBlocks)
	}
}
