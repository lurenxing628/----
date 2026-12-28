package preflight

import (
	"slices"
	"testing"

	"aps/solver_go/internal/wire"
)

// pause 给行 row 追加一条暂停处置（首开 firstUs，暂停前的报工历史段 segs）：暂停的是已报工的自制工序，宿主按可变分类给它状态，这里
// 沿用默认的自动派工。宿主按暂停余段的放行时刻（暂停时刻与最后报工止点里较晚的）抬高自身放行，它不早于首开，所以自身放行至少抬到
// 首开。
func (w *world) pause(row int, firstUs int64, segs ...wire.PfFrozenSegRow) {
	w.ledger(row, wire.PfLedgerPaused, 0, 0, 0, 0, segs...)
	l := &w.req.PfLedger[len(w.req.PfLedger)-1]
	l.HasFirstStart, l.FirstStartUs = true, firstUs
	c := &w.req.PfChain[row]
	c.ReleaseUs = max(c.ReleaseUs, firstUs)
}

// pausedRemainder 让自制行 row 成为暂停后待排的余段：firstUs 首开、已报工后暂停，宿主按暂停余段的放行时刻 releaseUs（暂停时刻与
// 最后报工止点里较晚的，不早于首开）抬高自身放行，自身放行于是取自身下界（排产起点、齐套与到料零点）与它之大者。它是自制待排行
// 非零点放行的来源（另一来源是可达固定前道的完工，由内核并入下界）；已报工的工序没有保留种子。
func (w *world) pausedRemainder(row int, firstUs, releaseUs int64, segs ...wire.PfFrozenSegRow) {
	w.pause(row, firstUs, segs...)
	c := &w.req.PfChain[row]
	c.ReleaseUs = max(c.ReleaseUs, releaseUs)
}

// lateRemainder 让行 row 成为周一 07:00 首开后暂停的自动派工余段（占槽 1h），余段 09:00 才放行。
func lateRemainder(w *world, row int) {
	w.internal(row, hourUs, -1, -1)
	w.pausedRemainder(row, at(monday, 7), at(monday, 9))
}

// pausedWorld：线性链待排行 r0 → 暂停行 r1（周一 08:00 首开、余段 08:00 放行、占槽 1h）→ 本序物料越窗跳过行 r3 → r2。
// pending 在 r1 的暂停处置之前写好 r0（处置按行号升序追加）。
func pausedWorld(pending func(w *world, row int)) (*world, [4]int) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	var r [4]int
	r[0] = w.op()
	r[1] = w.op(r[0])
	r[3] = w.op(r[1])
	r[2] = w.op(r[3])
	pending(w, r[0])
	w.internal(r[1], hourUs, -1, -1)
	w.pause(r[1], at(monday, 8))
	w.materialAfterWindow(r[3], afterWindow)
	return w, r
}

// TestMergedGroupMandatorySeedBehindPausedSuccessor 锁定 D-P3-01 的双重身份：下游合并外协组有实际周期、是必出种子时，被暂停中间后道
// 卡住的待排前道（09:00 才放行的暂停余段）硬阻断且带上该种子（依据是合并外协组），跳过的前道也以合并外协组为依据报必出种子前道
// 被跳过。
func TestMergedGroupMandatorySeedBehindPausedSuccessor(t *testing.T) {
	w, r := pausedWorld(lateRemainder)
	w.external(r[2], 24*hourUs)
	w.group(r[2], 5)
	w.mandatory(r[2])
	w.cycle(r[2], at(monday, 12), at(monday+1, 12))
	resp := run(t, w)
	wantBlocks := []wire.PfWindowBlockRow{{
		RowIdx: uint32(r[0]), LowerUs: at(monday, 9), SuccRowIdx: uint32(r[1]), SuccStartUs: at(monday, 8), SuccBasis: wire.FixedBasisPaused,
		SeedRowIdx: uint32(r[2]), SeedBasis: wire.FixedBasisMergedExternalGroup,
	}}
	if !slices.Equal(resp.WindowBlocks, wantBlocks) || len(resp.PausedWarnings) != 0 {
		t.Fatalf("窗口阻断 %+v 暂停告警 %+v", resp.WindowBlocks, resp.PausedWarnings)
	}
	wantSkips := []wire.PfMandatorySkipRow{{RowIdx: uint32(r[3]), SeedRowIdx: uint32(r[2]), SeedBasis: wire.FixedBasisMergedExternalGroup}}
	if !slices.Equal(resp.MandatorySkips, wantSkips) {
		t.Fatalf("必出种子前道被跳过 %+v，期望 %+v", resp.MandatorySkips, wantSkips)
	}
}

// TestPausedSuccessorWithoutMandatorySeedWarns：没有必出种子祖先时，赶不上暂停后道首开只发部分结果告警；受保护必出的续占依据是实际执行。
// 续占 r2 10:00 首开、尾段 11:00–12:00，08:00 放行的暂停余段 r1 赶得上它。
func TestPausedSuccessorWithoutMandatorySeedWarns(t *testing.T) {
	w, r := pausedWorld(lateRemainder)
	resp := run(t, w)
	want := []wire.PfPausedWarningRow{{RowIdx: uint32(r[0]), LowerUs: at(monday, 9), SuccRowIdx: uint32(r[1]), SuccStartUs: at(monday, 8)}}
	if !slices.Equal(resp.PausedWarnings, want) || len(resp.WindowBlocks) != 0 || len(resp.MandatorySkips) != 0 {
		t.Fatalf("暂停告警 %+v 窗口阻断 %+v 必出跳过 %+v", resp.PausedWarnings, resp.WindowBlocks, resp.MandatorySkips)
	}
	w.internal(r[2], hourUs, 0, 0)
	w.mandatory(r[2])
	w.ledger(r[2], wire.PfLedgerContinuation, at(monday, 11), at(monday, 12), 0, 0,
		wire.PfFrozenSegRow{StartUs: at(monday, 10), EndUs: at(monday, 11)})
	resp = run(t, w)
	if want := []wire.PfMandatorySkipRow{{RowIdx: uint32(r[3]), SeedRowIdx: uint32(r[2]), SeedBasis: wire.FixedBasisActual}}; !slices.Equal(resp.MandatorySkips, want) {
		t.Fatalf("必出跳过 %+v", resp.MandatorySkips)
	}
	wantBlocks := []wire.PfWindowBlockRow{{
		RowIdx: uint32(r[0]), LowerUs: at(monday, 9), SuccRowIdx: uint32(r[1]), SuccStartUs: at(monday, 8), SuccBasis: wire.FixedBasisPaused,
		SeedRowIdx: uint32(r[2]), SeedBasis: wire.FixedBasisActual,
	}}
	if !slices.Equal(resp.WindowBlocks, wantBlocks) || len(resp.PausedWarnings) != 0 {
		t.Fatalf("窗口阻断 %+v 暂停告警 %+v", resp.WindowBlocks, resp.PausedWarnings)
	}
}

// TestPendingSuccessorBoundaries：待排前道能否在后道首开（周一 08:00，班表 08:00–16:00）前按真实日历与工时完工的边界，以及
// 整链推进（两道连续 1h 自制赶不上 09:00 已开工/暂停后道，关闭概览仍生效）、零工时点早于首班（07:00 首开）与同刻固定后继按 OpID
// 较小者胜出。
func TestPendingSuccessorBoundaries(t *testing.T) {
	outsourced := func(cycleUs int64) func(*world, int, int64) {
		return func(w *world, row int, releaseUs int64) {
			w.external(row, cycleUs)
			w.req.PfChain[row].ReleaseUs = releaseUs
		}
	}
	remainder := func(workUs int64, machine, operator int) func(*world, int, int64) {
		return func(w *world, row int, releaseUs int64) {
			w.internal(row, workUs, machine, operator)
			w.pausedRemainder(row, at(monday, 7), releaseUs)
		}
	}
	cases := []struct {
		name    string
		release int64
		prepare func(w *world, row int, releaseUs int64)
		warn    bool
	}{
		{"外协恰好赶上", at(monday, 0), outsourced(8 * hourUs), false},
		{"外协晚 1µs", at(monday, 0), outsourced(8*hourUs + 1), true},
		{"零工时同刻", at(monday, 8), remainder(0, -1, -1), false},
		{"零工时晚 1µs", at(monday, 8) + 1, remainder(0, -1, -1), true},
		{"正工时早 1µs 放行但班表推进后赶不上", at(monday, 8) - 1, remainder(hourUs, -1, -1), true},
		{"正工时同刻放行", at(monday, 8), remainder(hourUs, -1, -1), true},
		{"预设齐全的待排行同样核", at(monday, 8), remainder(hourUs, 0, 0), true},
		{"已跳过的行不核", midnight(afterWindow), func(w *world, row int, _ int64) {
			w.internal(row, hourUs, -1, -1)
			w.materialAfterWindow(row, afterWindow)
		}, false},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			w, r := pausedWorld(func(w *world, row int) { c.prepare(w, row, c.release) })
			var want []wire.PfPausedWarningRow
			if c.warn {
				want = []wire.PfPausedWarningRow{{RowIdx: uint32(r[0]), LowerUs: c.release, SuccRowIdx: uint32(r[1]), SuccStartUs: at(monday, 8)}}
			}
			if got := run(t, w).PausedWarnings; !slices.Equal(got, want) {
				t.Fatalf("暂停告警 %+v，期望 %+v", got, want)
			}
		})
	}
	// 两道连续 1h 自制（班表 08:00–16:00，最早 10:00 完工）→ 第三道 09:00 已开工（必出阻断）或暂停（仅暂停提醒），关闭概览仍生效。
	t.Run("整链推进赶不上固定后道与零工时首班边界", func(t *testing.T) {
		for _, mandatorySucc := range []bool{true, false} {
			w := newWorld(wire.PreflightModeEvaluate, 1, 1)
			a := w.op()
			b := w.op(a)
			c := w.op(b)
			w.internal(a, hourUs, -1, -1)
			w.internal(b, hourUs, -1, -1)
			w.internal(c, hourUs, 0, 0)
			if mandatorySucc {
				w.mandatory(c)
				w.ledger(c, wire.PfLedgerCompleted, at(monday, 9), at(monday, 10), 0, 0)
			} else {
				w.pause(c, at(monday, 9))
			}
			resp := run(t, w)
			if mandatorySucc {
				want := []wire.PfWindowBlockRow{{
					RowIdx: uint32(b), LowerUs: at(monday, 9), SuccRowIdx: uint32(c), SuccStartUs: at(monday, 9), SuccBasis: wire.FixedBasisActual,
				}}
				if !slices.Equal(resp.WindowBlocks, want) || len(resp.PausedWarnings) != 0 {
					t.Fatalf("必出后道整链阻断 %+v，告警 %+v", resp.WindowBlocks, resp.PausedWarnings)
				}
			} else {
				want := []wire.PfPausedWarningRow{{
					RowIdx: uint32(b), LowerUs: at(monday, 9), SuccRowIdx: uint32(c), SuccStartUs: at(monday, 9),
				}}
				if !slices.Equal(resp.PausedWarnings, want) || len(resp.WindowBlocks) != 0 {
					t.Fatalf("暂停后道整链提醒 %+v，阻断 %+v", resp.PausedWarnings, resp.WindowBlocks)
				}
			}
		}
		// 零工时点：班表 08:00 开始，后道 07:00 已开工 -> 首个合法班段 08:00 > 07:00，报阻断。
		w := newWorld(wire.PreflightModeEvaluate, 1, 1)
		pt := w.op()
		done := w.op(pt)
		w.internal(pt, 0, -1, -1)
		w.internal(done, hourUs, 0, 0)
		w.mandatory(done)
		w.ledger(done, wire.PfLedgerCompleted, at(monday, 7), at(monday, 8), 0, 0)
		want := []wire.PfWindowBlockRow{{
			RowIdx: uint32(pt), LowerUs: at(monday, 0), SuccRowIdx: uint32(done), SuccStartUs: at(monday, 7), SuccBasis: wire.FixedBasisActual,
		}}
		if got := run(t, w).WindowBlocks; !slices.Equal(got, want) {
			t.Fatalf("零工时点越过首班前已开工后道：%v，期望 %v", got, want)
		}
		// 同刻两个固定后继（线性链 pre → 同组合并外协成员 s40(序号 2, OpID 40) → s30(序号 3, OpID 30)，两者固定首开同为 09:00）：
		// 统一按实际 OpID 较小者（工序 30）归因。
		w = newWorld(wire.PreflightModeEvaluate, 1, 1)
		pre := w.op()
		s40 := w.op(pre)
		s30 := w.op(s40)
		w.req.PfOps[s40].OpID, w.req.PfOps[s40].Seq = 40, 2
		w.req.PfOps[s30].OpID, w.req.PfOps[s30].Seq = 30, 3
		w.internal(pre, 2*hourUs, -1, -1)
		for _, row := range []int{s40, s30} {
			w.external(row, hourUs)
			w.group(row, 1)
			w.mandatory(row)
		}
		w.cycle(s40, at(monday, 9), at(monday, 10))
		w.ledger(s30, wire.PfLedgerCompleted, at(monday, 9), at(monday, 10), 0, 0)
		resp := run(t, w)
		if len(resp.WindowBlocks) != 1 || resp.WindowBlocks[0].SuccRowIdx != uint32(s30) {
			t.Fatalf("同刻固定后继应取较小 OpID（行 %d）：%+v", s30, resp.WindowBlocks)
		}
	})
}

// TestPendingLowerIncludesFixedPredecessor：待排行的下界并入可达固定前道的最晚完工：自身从排产起点零点放行、前道 09:00 才完工时取
// 前道完工；自身是暂停余段、余段放行晚于前道完工时取自身放行；台账已确认完工而重排处置未证的前道不是固定端点，不抬下界；前道是
// 合并外协组按实际周期推导的未报工成员时，组周期止点同样抬下界。
func TestPendingLowerIncludesFixedPredecessor(t *testing.T) {
	// build 是前道 done（处置由 finish 追加）→ 待排行 pending → 暂停行 paused（09:00 首开）的一帧；prepare 在 paused 的暂停处置
	// 之前改写 pending（处置按行号升序追加）。completed 是 07:00 开工、endUs 完工的已完工前道。
	build := func(finish func(w *world, done int), prepare func(w *world, row int)) (*world, int, int) {
		w := newWorld(wire.PreflightModeEvaluate, 1, 1)
		done := w.op()
		pending := w.op(done)
		paused := w.op(pending)
		w.internal(done, hourUs, 0, 0)
		finish(w, done)
		w.internal(pending, hourUs, -1, -1)
		prepare(w, pending)
		w.pause(paused, at(monday, 9))
		return w, pending, paused
	}
	completed := func(endUs int64) func(*world, int) {
		return func(w *world, done int) {
			w.mandatory(done)
			w.ledger(done, wire.PfLedgerCompleted, at(monday, 7), endUs, 0, 0)
		}
	}
	w, pending, paused := build(completed(at(monday, 9)), func(*world, int) {})
	want := []wire.PfPausedWarningRow{{RowIdx: uint32(pending), LowerUs: at(monday, 9), SuccRowIdx: uint32(paused), SuccStartUs: at(monday, 9)}}
	if got := run(t, w).PausedWarnings; !slices.Equal(got, want) {
		t.Fatalf("暂停告警 %+v，期望 %+v", got, want)
	}
	// 前道 08:00 完工；待排行 08:30 首开后暂停，余段 09:15 放行。
	w, pending, paused = build(completed(at(monday, 8)), func(w *world, row int) {
		w.pausedRemainder(row, at(monday, 8)+30*minuteUs, at(monday, 9)+15*minuteUs)
	})
	want = []wire.PfPausedWarningRow{{RowIdx: uint32(pending), LowerUs: at(monday, 9) + 15*minuteUs, SuccRowIdx: uint32(paused), SuccStartUs: at(monday, 9)}}
	if resp := run(t, w); !slices.Equal(resp.PausedWarnings, want) || len(resp.OrderViolations) != 0 {
		t.Fatalf("自身放行晚于前道完工：%+v，期望 %+v；倒置 %+v", resp.PausedWarnings, want, resp.OrderViolations)
	}
	// 同第一帧，但前道正工时却在 09:00 同刻完工报工、重排处置未证：台账完工有效，受保护必出，只带 09:00 的确认完工（首开即这一刻），
	// 不作固定端点；待排行从零点放行赶得上暂停后道。
	w, _, _ = build(func(w *world, done int) {
		w.unresolved(done, wire.PfLedgerConfirmedUnresolved, at(monday, 9), at(monday, 9))
	}, func(*world, int) {})
	if resp := run(t, w); resp.PausedWarnings != nil || resp.WindowBlocks != nil || resp.OrderViolations != nil {
		t.Fatalf("处置未证的确认完工不抬下界：%+v %+v %+v", resp.PausedWarnings, resp.WindowBlocks, resp.OrderViolations)
	}
	// 前道是受保护必出的合并外协组派生成员，组实际周期 07:00–09:00：待排行从零点放行也要等到 09:00，赶不上 09:00 首开的暂停后道。
	w = newWorld(wire.PreflightModeEvaluate, 1, 1)
	member := w.op()
	pending = w.op(member)
	paused = w.op(pending)
	w.external(member, 2*hourUs)
	w.group(member, 0)
	w.mandatory(member)
	w.cycle(member, at(monday, 7), at(monday, 9))
	w.internal(pending, hourUs, -1, -1)
	w.pause(paused, at(monday, 9))
	want = []wire.PfPausedWarningRow{{RowIdx: uint32(pending), LowerUs: at(monday, 9), SuccRowIdx: uint32(paused), SuccStartUs: at(monday, 9)}}
	if resp := run(t, w); !slices.Equal(resp.PausedWarnings, want) || len(resp.OrderViolations) != 0 {
		t.Fatalf("合并外协周期止点抬下界：%+v，期望 %+v；倒置 %+v", resp.PausedWarnings, want, resp.OrderViolations)
	}
}

// TestFixedEndpointChain：有处置就只看处置（处置未定、或台账已确认完工而重排处置未证的工序有首开也没有端点）；没有处置才看周期，
// 再看仍保留的种子。
func TestFixedEndpointChain(t *testing.T) {
	// pendingBefore 是待排行 pending（周一 07:00 首开后暂停的余段、09:00 放行、占槽 1h）→ 后道 succ 的一帧。
	pendingBefore := func() (*world, int, int) {
		w := newWorld(wire.PreflightModeEvaluate, 1, 1)
		pending := w.op()
		succ := w.op(pending)
		lateRemainder(w, pending)
		return w, pending, succ
	}
	// mergedMember 让 succ 成为合并外协组的受保护必出成员、带周一 08:00–09:00 的组实际周期。
	mergedMember := func(w *world, succ int) {
		w.external(succ, hourUs)
		w.group(succ, 3)
		w.mandatory(succ)
		w.cycle(succ, at(monday, 8), at(monday, 9))
	}
	// succ 是重排处置未证的自制工序：在制已过预计完工（周一 08:00 首开，宿主不编起止，受保护不必出），或正工时却在 09:00 同刻完工
	// 报工（首开与确认完工都是 09:00，受保护必出）。分别以两条独立线性链验证：前道为保留种子 seeded（周一 09:00–10:00）时，若算作
	// 已开工端点则首开早于保留完工即报倒置；前道为待排行 pending（同 pendingBefore）时，若算作必出端点则 pending 赶不上首开即报阻断。
	for _, c := range []struct {
		kind           wire.PfLedgerKind
		firstUs, endUs int64
	}{
		{wire.PfLedgerUnresolved, at(monday, 8), 0},
		{wire.PfLedgerConfirmedUnresolved, at(monday, 9), at(monday, 9)},
	} {
		w := newWorld(wire.PreflightModeEvaluate, 1, 1)
		seeded := w.op()
		succ := w.op(seeded)
		w.internal(seeded, hourUs, 0, 0)
		w.seed(seeded, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 0, 0)
		w.unresolved(succ, c.kind, c.firstUs, c.endUs)
		if resp := run(t, w); resp.WindowBlocks != nil || resp.PausedWarnings != nil || resp.OrderViolations != nil {
			t.Fatalf("处置 %v（前道保留种子）没有端点：%+v %+v %+v", c.kind, resp.WindowBlocks, resp.PausedWarnings, resp.OrderViolations)
		}
		w, _, succ = pendingBefore()
		w.unresolved(succ, c.kind, c.firstUs, c.endUs)
		if resp := run(t, w); resp.WindowBlocks != nil || resp.PausedWarnings != nil || resp.OrderViolations != nil {
			t.Fatalf("处置 %v（前道待排）没有端点：%+v %+v %+v", c.kind, resp.WindowBlocks, resp.PausedWarnings, resp.OrderViolations)
		}
	}
	// 没有处置时看合并外协周期：受保护必出的周期行作后道，依据是合并外协组；周期行带的种子不算保留。
	w, pending, succ := pendingBefore()
	mergedMember(w, succ)
	w.derivedSeed(succ, wire.PfSeedBatchPinned, at(monday, 8), at(monday, 9))
	want := []wire.PfWindowBlockRow{{
		RowIdx: uint32(pending), LowerUs: at(monday, 9), SuccRowIdx: uint32(succ), SuccStartUs: at(monday, 8),
		SuccBasis: wire.FixedBasisMergedExternalGroup,
	}}
	resp := run(t, w)
	if !slices.Equal(resp.WindowBlocks, want) || resp.RowStates[succ] != (wire.PfRowStateRow{Status: wire.PfProtected}) {
		t.Fatalf("合并外协周期作后道：%+v，行终态 %+v", resp.WindowBlocks, resp.RowStates)
	}
	// 既没有处置也没有周期时看仍保留的种子，依据随种子来源。
	w, pending, succ = pendingBefore()
	w.internal(succ, hourUs, 0, 0)
	w.seed(succ, wire.PfSeedBatchPinned, at(monday, 8), at(monday, 9), hourUs, 0, 0)
	want[0].SuccBasis = wire.FixedBasisBatchPinned
	if got := run(t, w).WindowBlocks; !slices.Equal(got, want) {
		t.Fatalf("保留种子作后道：%+v，期望 %+v", got, want)
	}
	w.req.PfSeeds[0].Source = wire.PfSeedFreezeWindow
	want[0].SuccBasis = wire.FixedBasisHoldWindow
	if got := run(t, w).WindowBlocks; !slices.Equal(got, want) {
		t.Fatalf("不重排时段种子作后道：%+v，期望 %+v", got, want)
	}
}

// TestOrderViolations：已开工行早于可达异组固定前道的最晚完工即倒置（依据取前道的完工依据，首开依据取本行的实际执行或暂停）；恰在
// 前道完工时开工不算。a 周一 08:00–09:00 已完工 → b 09:00 首开、报到 09:30 后续占到 11:00 → c 暂停；c 在 b 的预计完工前首开即倒置。
// 帧里有续占，宿主把各处置的报工段都编进来。
func TestOrderViolations(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	a := w.op()
	b := w.op(a)
	c := w.op(b)
	for _, row := range []int{a, b} {
		w.internal(row, hourUs, 0, 0)
		w.mandatory(row)
	}
	w.ledger(a, wire.PfLedgerCompleted, at(monday, 8), at(monday, 9), 0, 0,
		wire.PfFrozenSegRow{StartUs: at(monday, 8), EndUs: at(monday, 9)})
	w.ledger(b, wire.PfLedgerContinuation, at(monday, 9)+30*minuteUs, at(monday, 11), 0, 0,
		wire.PfFrozenSegRow{StartUs: at(monday, 9), EndUs: at(monday, 9) + 30*minuteUs})
	w.pause(c, at(monday, 11))
	if got := run(t, w).OrderViolations; len(got) != 0 {
		t.Fatalf("恰在前道完工时开工不算倒置：%+v", got)
	}
	w.req.PfLedger[2].FirstStartUs = at(monday, 11) - 1
	want := []wire.PfOrderViolationRow{{
		RowIdx: uint32(c), StartUs: at(monday, 11) - 1, StartBasis: wire.FixedBasisPaused, PredRowIdx: uint32(b), PredFinishUs: at(monday, 11),
		PredBasis: wire.PfFinishContinuation,
	}}
	if got := run(t, w).OrderViolations; !slices.Equal(got, want) {
		t.Fatalf("倒置 %+v，期望 %+v", got, want)
	}
}

// TestOrderViolationStartBasis 是同组报工倒置的黄金帧（A-01）：第 5 道自制工序的不重排时段安排周一 08:00–09:00 尚未报工；后道第 10、
// 20 道是同一合并外协组，只有第 20 道登记报工、实际 08:00 开工并完工，第 10 道是未报工派生成员、由组实际周期承载。两道都早于第 5 道
// 的保留完工、各报一条倒置：第 20 道的首开依据是实际执行；第 10 道自己没有开工，首开依据是合并外协组同组报工。组员共用一个实际
// 周期，第 20 道早于组内前道第 10 道的周期止点不算倒置。
func TestOrderViolationStartBasis(t *testing.T) {
	w := newWorld(wire.PreflightModeEvaluate, 1, 1)
	s5 := w.op()
	g10 := w.op(s5)
	g20 := w.op(g10)
	for row, seq := range []int64{5, 10, 20} {
		w.req.PfOps[row].Seq = seq
	}
	w.internal(s5, hourUs, 0, 0)
	w.seed(s5, wire.PfSeedFreezeWindow, at(monday, 8), at(monday, 9), hourUs, 0, 0)
	groupEnd := at(monday+1, 8)
	for _, row := range []int{g10, g20} {
		w.external(row, 24*hourUs)
		w.group(row, 0)
		w.mandatory(row)
	}
	w.ledger(g20, wire.PfLedgerCompleted, at(monday, 8), groupEnd, 0, 0)
	w.cycle(g10, at(monday, 8), groupEnd)
	resp := run(t, w)
	want := []wire.PfOrderViolationRow{
		{RowIdx: uint32(g10), StartUs: at(monday, 8), StartBasis: wire.FixedBasisMergedExternalGroup, PredRowIdx: uint32(s5), PredFinishUs: at(monday, 9), PredBasis: wire.PfFinishHoldWindow},
		{RowIdx: uint32(g20), StartUs: at(monday, 8), StartBasis: wire.FixedBasisActual, PredRowIdx: uint32(s5), PredFinishUs: at(monday, 9), PredBasis: wire.PfFinishHoldWindow},
	}
	if !slices.Equal(resp.OrderViolations, want) {
		t.Fatalf("倒置\n%+v\n期望\n%+v", resp.OrderViolations, want)
	}
	if len(resp.SeedIssues) != 0 || resp.RowStates[s5] != (wire.PfRowStateRow{Status: wire.PfEligible, Held: true}) {
		t.Fatalf("第 5 道的保留安排本身成立：%+v %+v", resp.SeedIssues, resp.RowStates[s5])
	}
}

// TestMandatoryAncestorPropagation：必出种子向全部前道传最小的 (被跳过, 序号, 名次)：未被跳过的远端种子压过被跳过的近端种子；
// 保留种子行自己不报；问题位只有前道排除的跳过行不报。两道越窗跳过都是本序物料越窗（种子随之记物料被拦），越窗跳过行的后道按宿主
// 前道排除口径都带前道排除位。远端受保护行在制已过预计完工、处置未定时不必出，只剩被跳过的保留种子，不报。
func TestMandatoryAncestorPropagation(t *testing.T) {
	// build 是线性串链 skipped → heldSkipped → onlyExcluded → last 的一帧，protect 把自制行 last 改成受保护行。
	build := func(protect func(w *world, row int)) (*world, int, int) {
		w := newWorld(wire.PreflightModeEvaluate, 1, 1)
		skipped := w.op()
		heldSkipped := w.op(skipped)
		onlyExcluded := w.op(heldSkipped)
		last := w.op(onlyExcluded)
		w.materialAfterWindow(skipped, afterWindow)
		w.materialAfterWindow(heldSkipped, afterWindow)
		w.req.PfChain[heldSkipped].IssueBits |= wire.PfIssuePredecessorExcluded
		held := w.seed(heldSkipped, wire.PfSeedFreezeWindow, at(monday, 9), at(monday, 10), hourUs, 0, 0)
		w.req.PfSeeds[held].MaterialBlocked = true
		w.internal(onlyExcluded, hourUs, 0, 0)
		w.status(onlyExcluded, wire.PfSkipped, wire.PfIssuePredecessorExcluded)
		w.internal(last, hourUs, 0, 0)
		protect(w, last)
		return w, skipped, last
	}
	w, skipped, mandatory := build(func(w *world, row int) {
		w.mandatory(row)
		w.ledger(row, wire.PfLedgerCompleted, at(monday, 11), at(monday, 12), 0, 0)
	})
	want := []wire.PfMandatorySkipRow{{RowIdx: uint32(skipped), SeedRowIdx: uint32(mandatory), SeedBasis: wire.FixedBasisActual}}
	if got := run(t, w).MandatorySkips; !slices.Equal(got, want) {
		t.Fatalf("必出跳过 %+v，期望 %+v", got, want)
	}
	w, _, _ = build(func(w *world, row int) { w.unresolved(row, wire.PfLedgerUnresolved, at(monday, 11), 0) })
	if got := run(t, w).MandatorySkips; len(got) != 0 {
		t.Fatalf("只剩被跳过的保留种子时不报：%+v", got)
	}
}
