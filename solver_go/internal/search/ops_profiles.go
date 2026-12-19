package search

import (
	"slices"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// ruleSpec 是一条 SGS 派工规则：ATC 带 k = kNum/kDen，其余规则 k 为 0（规范形）。
type ruleSpec struct {
	rule       wire.SolveDispatchRule
	kNum, kDen uint32
}

// rulePool 是多起点的 SGS 规则池：注册表规则 slack、cr、atc（默认 k = 2），再按离默认 k 的远近（同距取小）追加 ATC k 梯子
// 1、4、1/2、8、16（梯子 0.5、1、2、4、8、16 去掉默认 2）。
var rulePool = [...]ruleSpec{
	{rule: wire.SolveRuleSlack},
	{rule: wire.SolveRuleCr},
	configuredRule(wire.SolveRuleAtc),
	{rule: wire.SolveRuleAtc, kNum: 1, kDen: 1},
	{rule: wire.SolveRuleAtc, kNum: 4, kDen: 1},
	{rule: wire.SolveRuleAtc, kNum: 1, kDen: 2},
	{rule: wire.SolveRuleAtc, kNum: 8, kDen: 1},
	{rule: wire.SolveRuleAtc, kNum: 16, kDen: 1},
}

// sortStrategies 是排序策略的注册表次序。
var sortStrategies = [...]wire.SolveSortStrategy{
	wire.SolveSortPriority, wire.SolveSortDue, wire.SolveSortWeighted, wire.SolveSortFifo,
}

// configuredRule 是配置的 SGS 规则（ATC 取默认 k = 2/1）。
func configuredRule(r wire.SolveDispatchRule) ruleSpec {
	spec := ruleSpec{rule: r}
	if r == wire.SolveRuleAtc {
		spec.kNum, spec.kDen = 2, 1
	}
	return spec
}

// rulesFrom 是从规则 first 起的规则池：first 在前，其余按池序。
func rulesFrom(first ruleSpec) []ruleSpec {
	out := []ruleSpec{first}
	for _, r := range rulePool {
		if r != first {
			out = append(out, r)
		}
	}
	return out
}

// withRule 把决策 d 改成 SGS 规则 r（规范形：非 ATC 时 k 为 0）。
func withRule(d decode.Decision, r ruleSpec) decode.Decision {
	d.Rule, d.AtcKNum, d.AtcKDen = r.rule, r.kNum, r.kDen
	return d
}

// withSort 把决策 d 改成排序策略 s（规范形：只有加权策略带请求 req 的量化权重）。
func withSort(d decode.Decision, s wire.SolveSortStrategy, req *wire.SolveRequest) decode.Decision {
	d.Sort, d.PriorityWeight, d.DueWeight = s, 0, 0
	if s == wire.SolveSortWeighted {
		d.PriorityWeight, d.DueWeight = req.PriorityWeight, req.DueWeight
	}
	return d
}

// multiStarts 是多起点规格：按派工模式（配置在前）× 排序策略（配置在前，其余按注册表序；一个模式里批次次序与先前策略相同的策略跳
// 过）× 规则（SGS 是从配置规则起的规则池，批次序只有规范规则 SLACK）逐条展开。
func (o *ops) multiStarts() []decode.Decision {
	strategies := []wire.SolveSortStrategy{o.base.Sort}
	for _, s := range sortStrategies {
		if s != o.base.Sort {
			strategies = append(strategies, s)
		}
	}
	req := o.card.Request()
	var kept []wire.SolveSortStrategy
	var orders [][]uint32
	for _, s := range strategies {
		d := withSort(o.base, s, req)
		order := decode.BatchSequence(&o.card, &d)
		if !slices.ContainsFunc(orders, func(seen []uint32) bool { return slices.Equal(seen, order) }) {
			kept = append(kept, s)
			orders = append(orders, order)
		}
	}
	modes := []wire.SolveDispatchMode{o.base.Mode}
	if !o.card.PieceGraph() {
		modes = append(modes, otherMode(o.base.Mode))
	}
	var out []decode.Decision
	for _, m := range modes {
		rules := []ruleSpec{{rule: wire.SolveRuleSlack}}
		if m == wire.SolveDispatchSgs {
			rules = rulesFrom(o.rule)
		}
		for _, s := range kept {
			for _, r := range rules {
				d := withRule(withSort(o.base, s, req), r)
				d.Mode = m
				out = append(out, d)
			}
		}
	}
	return out
}

// profiles 是多起点的一代：规格表与方向无关，全卡共用游标 profileNext 逐条推进，收满本代或表尽为止。
func (o *ops) profiles(g *gather) {
	for !g.full() && o.profileNext < len(o.starts) {
		o.offer(g, proposal{dec: o.starts[o.profileNext]})
		o.profileNext++
	}
}
