package preflight

import (
	"cmp"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// fixedEnds 是固定前后道交给产能概览的端点：各行自身的固定完工，与可达异组固定后道的最早首开。
type fixedEnds struct {
	finish    []instant
	successor []instant
}

// fixedEnd 是一行的固定端点：首开时刻与依据、可缺的完工时刻与依据、是否已实际开工。
type fixedEnd struct {
	ok          bool
	startUs     int64
	startBasis  wire.FixedBasis
	hasFinish   bool
	finishUs    int64
	finishBasis wire.PfFinishBasis
	started     bool
}

// seedRef 是必出种子：受保护且必出的行或仍保留的种子行；skipped 是保留种子行终态被跳过。按 (skipped, 工序序号, 名次) 取最小。
type seedRef struct {
	ok      bool
	skipped bool
	seq     int64
	rank    uint32
	row     int
	basis   wire.FixedBasis
}

func (a seedRef) less(b seedRef) bool {
	return cmp.Or(compareFlag(a.skipped, b.skipped), cmp.Compare(a.seq, b.seq), cmp.Compare(a.rank, b.rank)) == -1
}

// seedBases 是保留种子的首开与完工依据：钉死批次，或不重排时段（准入保证 Evaluate 的种子只有这两类）。
func seedBases(source wire.PfSeedSource) (wire.FixedBasis, wire.PfFinishBasis) {
	if source == wire.PfSeedBatchPinned {
		return wire.FixedBasisBatchPinned, wire.PfFinishBatchPinned
	}
	return wire.FixedBasisHoldWindow, wire.PfFinishHoldWindow
}

// precedence 是固定前后道（以资源准入后的终态为准）：必出种子前道被跳过、已开工
// 行早于可达异组固定前道完工（并给该行加“其他”问题位）、待排前道赶不上可达异组固定后道首开。wantEnds 时（要算产能概览）交出
// 各行的固定端点，否则交出零值。
func (f *frame) precedence(states []rowState, resp *wire.PreflightResponse, wantEnds bool) fixedEnds {
	n := len(states)
	ancestors := f.mandatoryAncestors(states)
	ends := make([]fixedEnd, n)
	starts, finishes := make([]model.MaybeEndpoint, n), make([]model.MaybeEndpoint, n)
	var fixed fixedEnds
	if wantEnds {
		fixed = fixedEnds{finish: make([]instant, n), successor: make([]instant, n)}
	}
	for row := range ends {
		e := f.fixedEnd(row, states[row])
		if !e.ok {
			continue
		}
		ends[row] = e
		op := f.ops[row]
		pt := model.Endpoint{At: e.startUs, Seq: op.Seq, Rank: op.RefRank, Row: row, Group: f.group(row)}
		starts[row] = model.MaybeEndpoint{OK: true, E: pt}
		if e.hasFinish {
			pt.At = e.finishUs
			finishes[row] = model.MaybeEndpoint{OK: true, E: pt}
			if wantEnds {
				fixed.finish[row] = instant{set: true, us: e.finishUs}
			}
		}
	}
	reachFinish := model.Reachable(f.order, f.preds, finishes, model.LaterFinish)
	for _, row := range f.order {
		st, a := states[row], ancestors[row]
		if st.status == wire.PfSkipped && !st.held && st.bits&^wire.PfIssuePredecessorExcluded != 0 && a.ok && !a.skipped {
			resp.MandatorySkips = append(resp.MandatorySkips, wire.PfMandatorySkipRow{
				RowIdx: uint32(row), SeedRowIdx: uint32(a.row), SeedBasis: a.basis,
			})
		}
	}
	for _, row := range f.order {
		e := ends[row]
		pred, ok := reachFinish[row].Other(f.group(row))
		if e.started && ok && pred.At > e.startUs {
			resp.OrderViolations = append(resp.OrderViolations, wire.PfOrderViolationRow{
				RowIdx: uint32(row), StartUs: e.startUs, StartBasis: e.startBasis, PredRowIdx: uint32(pred.Row),
				PredFinishUs: pred.At, PredBasis: ends[pred.Row].finishBasis,
			})
			states[row].bits |= wire.PfIssueOther
		}
	}
	reachStart := model.Reachable(f.reverse, f.succs, starts, model.EarlierStart)
	for _, row := range f.order {
		succ, ok := reachStart[row].Other(f.group(row))
		if !ok {
			continue
		}
		if wantEnds {
			fixed.successor[row] = instant{set: true, us: succ.At}
		}
		st := states[row]
		if st.held || st.status != wire.PfEligible && st.status != wire.PfAutoAssignRequired {
			continue
		}
		lower := f.chain[row].ReleaseUs
		if pred, ok := reachFinish[row].Other(f.group(row)); ok {
			lower = max(lower, pred.At)
		}
		if f.beatsSuccessor(row, lower, succ.At) {
			continue
		}
		basis := ends[succ.Row].startBasis
		if a := ancestors[row]; a.ok && !a.skipped {
			block := wire.PfWindowBlockRow{
				RowIdx: uint32(row), LowerUs: lower, SuccRowIdx: uint32(succ.Row), SuccStartUs: succ.At, SuccBasis: basis,
			}
			if basis == wire.FixedBasisPaused {
				block.SeedRowIdx, block.SeedBasis = uint32(a.row), a.basis
			}
			resp.WindowBlocks = append(resp.WindowBlocks, block)
		} else if basis == wire.FixedBasisPaused {
			resp.PausedWarnings = append(resp.PausedWarnings, wire.PfPausedWarningRow{
				RowIdx: uint32(row), LowerUs: lower, SuccRowIdx: uint32(succ.Row), SuccStartUs: succ.At,
			})
		}
	}
	return fixed
}

// beatsSuccessor 报告待排行从 lowerUs 起能在后道首开 succUs 前完工：外协按周期；自制正工时要严格早于首开，零工时可以同刻。
func (f *frame) beatsSuccessor(row int, lowerUs, succUs int64) bool {
	c := f.chain[row]
	switch {
	case c.External:
		return lowerUs+c.ExtCycleUs <= succUs
	case c.SlotWorkUs > 0:
		return lowerUs < succUs
	}
	return lowerUs <= succUs
}

// mandatoryAncestors 按拓扑逆序把必出种子传给全部前道，每行留最小者。受保护必出行的依据是合并外协组实际周期或实际执行；保留种子
// 行的依据是种子来源。
func (f *frame) mandatoryAncestors(states []rowState) []seedRef {
	own := make([]seedRef, len(states))
	for row, c := range f.chain {
		op := f.ops[row]
		ref := seedRef{ok: true, seq: op.Seq, rank: op.RefRank, row: row, basis: wire.FixedBasisActual}
		switch {
		case c.Mandatory:
			if f.cycleOf[row] >= 0 {
				ref.basis = wire.FixedBasisMergedExternalGroup
			}
			own[row] = ref
		case states[row].held:
			ref.skipped = states[row].status == wire.PfSkipped
			ref.basis, _ = seedBases(f.seeds[f.seedOf[row]].Source)
			own[row] = ref
		}
	}
	ancestors := make([]seedRef, len(states))
	for _, row := range f.reverse {
		passed := ancestors[row]
		if own[row].ok && (!passed.ok || own[row].less(passed)) {
			passed = own[row]
		}
		if !passed.ok {
			continue
		}
		for _, p := range f.preds[row] {
			if !ancestors[p].ok || passed.less(ancestors[p]) {
				ancestors[p] = passed
			}
		}
	}
	return ancestors
}

// fixedEnd 是一行的固定端点，判定是 if/elif 链：有处置时只看处置（已完工、续占、有首开的暂停；重排处置未证的不作固定端点）；
// 否则看合并外协周期；否则看仍保留的种子。完工依据只供已开工后道倒置说明前道为什么至那时才完工：报工写入口对全部传递前后道
// 拦截实际完工晚于实际开工，合并外协周期止点又是同组已报成员的确认完工，已完工与周期行作前道不会倒置，只有续占与保留种子带依据。
func (f *frame) fixedEnd(row int, st rowState) fixedEnd {
	if l := f.ledgerOf[row]; l >= 0 {
		lg := f.ledger[l]
		start := lg.StartUs
		if lg.HasFirstStart {
			start = lg.FirstStartUs
		}
		end := fixedEnd{ok: true, startUs: start, startBasis: wire.FixedBasisActual, hasFinish: true, finishUs: lg.EndUs, started: true}
		switch lg.Kind {
		case wire.PfLedgerCompleted:
			return end
		case wire.PfLedgerContinuation:
			end.finishBasis = wire.PfFinishContinuation
			return end
		case wire.PfLedgerPaused:
			return fixedEnd{ok: lg.HasFirstStart, startUs: start, startBasis: wire.FixedBasisPaused, started: true}
		case wire.PfLedgerUnresolved, wire.PfLedgerConfirmedUnresolved:
		}
		return fixedEnd{}
	}
	if c := f.cycleOf[row]; c >= 0 {
		cycle := f.cycles[c]
		return fixedEnd{
			ok: true, startUs: cycle.StartUs, startBasis: wire.FixedBasisMergedExternalGroup, hasFinish: true,
			finishUs: cycle.EndUs, started: true,
		}
	}
	if !st.held {
		return fixedEnd{}
	}
	seed := f.seeds[f.seedOf[row]]
	startBasis, finishBasis := seedBases(seed.Source)
	return fixedEnd{
		ok: true, startUs: seed.StartUs, startBasis: startBasis, hasFinish: true, finishUs: seed.EndUs,
		finishBasis: finishBasis,
	}
}
