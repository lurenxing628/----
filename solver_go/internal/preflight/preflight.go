// Package preflight 计算 CMD_PREFLIGHT 的两种模式：
//
// Evaluate：排产检查单帧，依次做保留种子逐行复核（seeds.go）、资源准入与前道排除传播（admission.go）、续占尾段与资源重叠扫描线
// （scan.go）、固定前后道（precedence.go）与有界名义产能概览（capacity.go）。
// DiagnoseSkipped：窗口跳过工序的扩窗硬因，与产能概览共用同一条链路推进内核（chain.go）。
//
// 机台、人员、资质、停机、日历与配对池一律经 internal/model 准入后消费；本包只读与资源身份无关的字段。保留原安排的判定链
// （model.HeldProblem）与固定端点沿工艺图的传播（model.Reachable）也在 internal/model，与 CMD_SOLVE 共用。时间是整数微秒、半开区间
// [StartUs, EndUs)，日是纪元日。
package preflight

import (
	"slices"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

const dayUs = 86_400_000_000

// Run 先由 model 准入资源、资质与日历，再核对本包名下的字段，最后按模式计算。准入不过时第三个返回值为 false，拒绝码与
// 出错行下标在第二个返回值里。
func Run(req wire.PreflightRequest) (wire.PreflightResponse, wire.AdmissionRejection, bool) {
	env, rejection, ok := model.AdmitPreflight(req)
	if !ok {
		return wire.PreflightResponse{}, rejection, false
	}
	if rejection, ok := admit(&req); !ok {
		return wire.PreflightResponse{}, rejection, false
	}
	f := newFrame(&req)
	resp := env.Verdicts()
	switch req.Mode {
	case wire.PreflightModeEvaluate:
		f.evaluate(&env, &req, &resp)
	case wire.PreflightModeDiagnoseSkipped:
		resp.HardReasons = f.diagnose(&env)
	}
	return resp, wire.AdmissionRejection{}, true
}

// admit 核对 model 之外的约定：要算产能概览时排产止日须晚于排产起点且不超过统一日期预算末日次日零点。
func admit(req *wire.PreflightRequest) (wire.AdmissionRejection, bool) {
	if req.EvaluateCapacity {
		maxEndExcl := midnight(calendar.SearchEndDay(req.WindowStartUs) + 1)
		if req.WindowEndExclUs <= req.WindowStartUs || req.WindowEndExclUs > maxEndExcl {
			return wire.AdmissionRejection{Code: wire.RejectInvalidWindow}, false
		}
	}
	return wire.AdmissionRejection{}, true
}

// frame 是一帧准入后的预检输入：各表按下标直接索引，工序图按 OrderRank 定序，处置、周期与种子各按工序行建好下标（没有为 -1）。
// 各索引只在读它的模式里建（见 newFrame），其余模式为 nil。
type frame struct {
	ops        []wire.PfOpRow
	preds      [][]int // 各行直接前道，按宿主前道列表顺序
	succs      [][]int // 各行直接后道，按 OrderRank 升序
	order      []int   // 按 OrderRank 升序的行，即拓扑序
	reverse    []int   // order 的逆序
	chain      []wire.PfChainRow
	ledger     []wire.PfLedgerRow
	frozen     []wire.PfFrozenSegRow
	cycles     []wire.PfCycleRow
	seeds      []wire.PfSeedRow
	outside    []wire.PfOutsideRow
	fixed      []wire.PfFixedRow
	ledgerOf   []int
	cycleOf    []int
	seedOf     []int
	startUs    int64
	endExclUs  int64
	autoAssign bool
}

// newFrame 按模式建索引：两模式都建前道（DiagnoseSkipped 的超节点只扫工序与前道）；Evaluate 另要拓扑序、后道、逆拓扑序与
// 处置、周期、种子下标。
func newFrame(req *wire.PreflightRequest) frame {
	n := len(req.PfOps)
	f := frame{
		ops: req.PfOps, preds: make([][]int, n),
		chain: req.PfChain, ledger: req.PfLedger, frozen: req.PfFrozenSegs, cycles: req.PfCycles,
		seeds: req.PfSeeds, outside: req.PfOutside, fixed: req.PfFixed,
		startUs: req.WindowStartUs, endExclUs: req.WindowEndExclUs, autoAssign: req.AutoAssign,
	}
	first := 0
	for row, op := range req.PfOps {
		for _, p := range req.PfPreds[first : first+int(op.PredCount)] {
			f.preds[row] = append(f.preds[row], int(p.Idx))
		}
		first += int(op.PredCount)
	}
	if req.Mode == wire.PreflightModeDiagnoseSkipped {
		return f
	}
	f.order, f.succs = make([]int, n), make([][]int, n)
	f.cycleOf, f.ledgerOf, f.seedOf = unindexed(n), unindexed(n), unindexed(n)
	for row, op := range req.PfOps {
		f.order[op.OrderRank] = row
	}
	for i, c := range req.PfCycles {
		f.cycleOf[c.OpIdx] = i
	}
	for _, row := range f.order {
		for _, p := range f.preds[row] {
			f.succs[p] = append(f.succs[p], row)
		}
	}
	f.reverse = slices.Clone(f.order)
	slices.Reverse(f.reverse)
	for i, l := range req.PfLedger {
		f.ledgerOf[l.OpIdx] = i
	}
	for i, s := range req.PfSeeds {
		f.seedOf[s.OpIdx] = i
	}
	return f
}

func unindexed(n int) []int {
	out := make([]int, n)
	for i := range out {
		out[i] = -1
	}
	return out
}

func midnight(day int32) int64 { return int64(day) * dayUs }

func (f *frame) group(row int) model.GroupRef {
	op := f.ops[row]
	return model.GroupRef{Has: op.HasGroup, Idx: op.GroupIdx}
}

// rowState 是一行在 Evaluate 里逐步推进的终态：状态与问题位（PfIssue*）从宿主分类开始，资源准入、前道排除传播与固定后道倒置
// 会改写它们；held 是保留标记（不在合并外协周期里的保留种子行），被准入阻断或传播跳过时去掉。
type rowState struct {
	status wire.PfStatus
	bits   uint8
	held   bool
}

func (f *frame) initialStates() []rowState {
	states := make([]rowState, len(f.chain))
	for row, c := range f.chain {
		states[row] = rowState{status: c.Status, bits: c.IssueBits, held: f.seedOf[row] >= 0 && f.cycleOf[row] < 0}
	}
	return states
}

// evaluate 按包说明的顺序算完一帧排产检查：资源准入恒执行，固定前后道后仅在要算产能概览或存在固定后道时推进链路
// （用于待排前道赶不上固定后道阻断/暂停提醒，以及宿主要求时的有界名义产能概览）。
func (f *frame) evaluate(env *model.PreflightEnv, req *wire.PreflightRequest, resp *wire.PreflightResponse) {
	states := f.initialStates()
	resp.SeedIssues = f.excludedSeeds(states, f.seedIssues(env))
	resp.AdmitIssues = f.admitResources(env, states)
	resp.ScanConflicts = f.scan(env, states)
	fixed := f.precedence(states, resp)
	resp.RowStates = make([]wire.PfRowStateRow, len(states))
	for row, st := range states {
		resp.RowStates[row] = wire.PfRowStateRow{Status: st.status, Held: st.held}
	}
	if req.EvaluateCapacity || slices.ContainsFunc(fixed.successor, func(e model.MaybeEndpoint) bool { return e.OK }) {
		res := f.runChain(env, chainInput{
			states:       states,
			fixedFinish:  fixed.finish,
			fixedRelease: fixed.release,
			fixedSucc:    fixed.successor,
		}, false, req.EvaluateCapacity)
		f.reportDeadlineFailures(states, fixed, res.deadlines, resp)
		if req.EvaluateCapacity {
			f.capacity(env, res, resp)
		}
	}
}

// instant 是可缺的时刻：set 为假表示没有。
type instant struct {
	set bool
	us  int64
}

// day 是可缺的纪元日。
type day struct {
	set bool
	d   int32
}

// later 把 d 并进可缺的最晚日。
func (x day) later(d int32) day {
	if x.set {
		d = max(d, x.d)
	}
	return day{set: true, d: d}
}
