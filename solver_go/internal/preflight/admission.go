package preflight

import (
	"slices"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// admitResources 是资源准入：按工序表顺序核自制行，
// 受保护的续占只报实际资源未证、不改状态；待排行被未证资源或配对池阻断时改为阻断并去掉保留标记。随后按拓扑序只传播本帧新增的
// 失效（入帧前已阻断或跳过的行，宿主已向后道传播过）：直接前道里有本帧新增失效的行各记一条前道排除；原待排行改为跳过、去掉保留
// 标记并继续向后传播，原已跳过行只补记这几条、不再往后传；受保护与阻断的行不受影响。
func (f *frame) admitResources(env *model.PreflightEnv, states []rowState) []wire.PfAdmitIssueRow {
	var issues []wire.PfAdmitIssueRow
	newlyExcluded := make([]bool, len(states))
	for row, c := range f.chain {
		if c.External {
			continue
		}
		st := &states[row]
		switch st.status {
		case wire.PfProtected:
			if l := f.ledgerOf[row]; l >= 0 && f.ledger[l].Kind == wire.PfLedgerContinuation {
				if machine, operator := env.LedgerResources(l); env.Unproven(machine) || env.Unproven(operator) {
					issues = append(issues, wire.PfAdmitIssueRow{RowIdx: uint32(row), Kind: wire.PfAdmitIntervalUnknown})
				}
			}
			continue
		case wire.PfEligible, wire.PfAutoAssignRequired:
		case wire.PfSkipped, wire.PfBlocked:
			continue
		}
		if kind, found := f.admitBlocker(env, row, *st); found {
			st.status, st.held = wire.PfBlocked, false
			newlyExcluded[row] = true
			issues = append(issues, wire.PfAdmitIssueRow{RowIdx: uint32(row), Kind: kind})
		}
	}
	for _, row := range f.order {
		st := &states[row]
		if st.status == wire.PfProtected || st.status == wire.PfBlocked ||
			!slices.ContainsFunc(f.preds[row], func(p int) bool { return newlyExcluded[p] }) {
			continue
		}
		active := st.status == wire.PfEligible || st.status == wire.PfAutoAssignRequired
		st.status = wire.PfSkipped
		st.bits |= wire.PfIssuePredecessorExcluded
		for _, p := range f.preds[row] {
			if newlyExcluded[p] {
				issues = append(issues, wire.PfAdmitIssueRow{
					RowIdx: uint32(row), Kind: wire.PfAdmitPredecessorExcluded, RelatedIdx: uint32(p),
				})
			}
		}
		if active {
			newlyExcluded[row], st.held = true, false
		}
	}
	return issues
}

// admitBlocker 判一条待排自制行的资源阻断：有保留种子时只看种子原安排的资源；否则看有效预设资源，自动派工行再看配对池。
func (f *frame) admitBlocker(env *model.PreflightEnv, row int, st rowState) (wire.PfAdmitKind, bool) {
	if s := f.seedOf[row]; s >= 0 {
		machine, operator := env.SeedResources(s)
		return wire.PfAdmitIntervalUnknown, env.Unproven(machine) || env.Unproven(operator)
	}
	combo := env.ChainCombo(row, st.bits)
	if env.Unproven(combo.Machine) || env.Unproven(combo.Operator) {
		return wire.PfAdmitIntervalUnknown, true
	}
	if st.status != wire.PfAutoAssignRequired {
		return wire.PfAdmitIntervalUnknown, false
	}
	var kind wire.PfAdmitKind
	switch env.Pool(combo).Diag {
	case model.PoolMatched:
		return kind, false
	case model.PoolOutsideExhausted:
		kind = wire.PfAdmitIntervalUnknown
	case model.PoolMissingMachines:
		kind = wire.PfAdmitMissingMachinePool
	case model.PoolNoOperatorCombination:
		kind = wire.PfAdmitNoOperatorCombination
	}
	return kind, true
}
