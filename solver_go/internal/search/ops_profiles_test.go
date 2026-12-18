package search

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/wire"
)

// TestRulesFrom：从规则 first 起的规则池——first 在前，其余按池序（ATC k 梯子按离默认 2 的远近）；池外的规则也放在最前。
func TestRulesFrom(t *testing.T) {
	atc := func(n, d uint32) ruleSpec { return ruleSpec{rule: wire.SolveRuleAtc, kNum: n, kDen: d} }
	slack, cr := ruleSpec{rule: wire.SolveRuleSlack}, ruleSpec{rule: wire.SolveRuleCr}
	cases := []struct {
		first ruleSpec
		want  []ruleSpec
	}{
		{slack, []ruleSpec{slack, cr, atc(2, 1), atc(1, 1), atc(4, 1), atc(1, 2), atc(8, 1), atc(16, 1)}},
		{atc(4, 1), []ruleSpec{atc(4, 1), slack, cr, atc(2, 1), atc(1, 1), atc(1, 2), atc(8, 1), atc(16, 1)}},
	}
	for _, c := range cases {
		if got := rulesFrom(c.first); !slices.Equal(got, c.want) {
			t.Errorf("rulesFrom(%+v) = %+v，应为 %+v", c.first, got, c.want)
		}
	}
}

// TestMultiStarts：多起点按 模式（配置在前）× 排序策略（配置在前；与先前策略批次次序相同的跳过）× 规则（SGS 是从配置规则起的规则池、
// 批次序只有 SLACK）展开，只有加权策略带请求权重。流水车间（次序：优先级 3 1 0 2 4 5、交期 0..5）：
//   - 默认配置（SGS、优先级）：加权（权重 0，全部同分按批次号）与 FIFO（没有创建时刻）都排出 0..5、与交期相同而跳过；
//   - 批次序、FIFO、ATC，创建时刻倒序：FIFO 是 5..0，加权（1/160）是 0..5 与交期相同而跳过；
//   - 加权（4/160）：批次 0、1、3 同分按批次号，次序 0 1 3 2 4 5 与优先级、交期都不同而保留，FIFO 与交期相同而跳过。
//
// 分件车间只有 SGS。
func TestMultiStarts(t *testing.T) {
	pool := "slack,cr,atc2/1,atc1/1,atc4/1,atc1/2,atc8/1,atc16/1"
	atcFirst := "atc2/1,slack,cr,atc1/1,atc4/1,atc1/2,atc8/1,atc16/1"
	fifo := fxFlowShop()
	fifo.DispatchMode, fifo.SortStrategy, fifo.DispatchRule = wire.SolveDispatchBatchOrder, wire.SolveSortFifo, wire.SolveRuleAtc
	fifo.PriorityWeight, fifo.DueWeight = 1, 160
	for b := range fifo.SolveBatches {
		fifo.SolveBatches[b].HasCreatedAt, fifo.SolveBatches[b].CreatedAtUs = true, int64(100-b)
	}
	weighted := fxFlowShop()
	weighted.SortStrategy, weighted.PriorityWeight, weighted.DueWeight = wire.SolveSortWeighted, 4, 160
	for _, c := range []struct {
		name string
		req  wire.SolveRequest
		want string
	}{
		{"默认配置", fxFlowShop(), "mode=2 sort=1 w=0/0 rules=" + pool + "\nmode=2 sort=2 w=0/0 rules=" + pool +
			"\nmode=1 sort=1 w=0/0 rules=slack\nmode=1 sort=2 w=0/0 rules=slack\n"},
		{"批次序 FIFO", fifo, "mode=1 sort=4 w=0/0 rules=slack\nmode=1 sort=1 w=0/0 rules=slack\nmode=1 sort=2 w=0/0 rules=slack\n" +
			"mode=2 sort=4 w=0/0 rules=" + atcFirst + "\nmode=2 sort=1 w=0/0 rules=" + atcFirst + "\nmode=2 sort=2 w=0/0 rules=" + atcFirst + "\n"},
		{"加权", weighted, "mode=2 sort=3 w=4/160 rules=" + pool + "\nmode=2 sort=1 w=0/0 rules=" + pool + "\nmode=2 sort=2 w=0/0 rules=" + pool +
			"\nmode=1 sort=3 w=4/160 rules=slack\nmode=1 sort=1 w=0/0 rules=slack\nmode=1 sort=2 w=0/0 rules=slack\n"},
	} {
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		if got := renderStarts(o.starts); got != c.want {
			t.Errorf("%s的多起点：\n%s应为：\n%s", c.name, got, c.want)
		}
	}
	piece := fxPieceShop()
	card := fxCard(t, &piece)
	o := newOps(&card, fxConfigured(&card))
	if len(o.starts) == 0 || slices.ContainsFunc(o.starts, func(d decode.Decision) bool { return d.Mode != wire.SolveDispatchSgs }) {
		t.Fatalf("分件车间的多起点应只有 SGS：\n%s", renderStarts(o.starts))
	}
}

// TestMultiStartsSkipEmptySlotOrders：批次次序只排可移动批次。只差空批位置的混合卡上四种策略都排出 0 2，多起点只留配置的优先级
// 策略；交期策略的决策与它同去重键（同决策）。
func TestMultiStartsSkipEmptySlotOrders(t *testing.T) {
	req := fxEmptySlotShop()
	card := fxCard(t, &req)
	o := newOps(&card, fxConfigured(&card))
	if got, want := renderStarts(o.starts), "mode=2 sort=1 w=0/0 rules=slack,cr,atc2/1,atc1/1,atc4/1,atc1/2,atc8/1,atc16/1\nmode=1 sort=1 w=0/0 rules=slack\n"; got != want {
		t.Errorf("只差空批位置的策略应按同次序跳过：\n%s应为：\n%s", got, want)
	}
	due := withSort(o.base, wire.SolveSortDue, card.Request())
	if order := decode.BatchSequence(&card, &due); !slices.Equal(order, []uint32{0, 2}) || decisionKey(&card, &due) != decisionKey(&card, &o.base) {
		t.Errorf("交期策略的次序 %v 应为 [0 2]，且与优先级策略同去重键", order)
	}
}

// sameDecision 是两个决策逐字段相同。
func sameDecision(a, b decode.Decision) bool {
	return a.Mode == b.Mode && a.Sort == b.Sort && a.Rule == b.Rule && a.AtcKNum == b.AtcKNum && a.AtcKDen == b.AtcKDen &&
		a.PriorityWeight == b.PriorityWeight && a.DueWeight == b.DueWeight && slices.Equal(a.BatchOrder, b.BatchOrder) &&
		slices.Equal(a.GraphRanks, b.GraphRanks) && slices.Equal(a.Pins, b.Pins)
}

// renderStarts 把多起点规格铺成文本：同一 (派工方式, 排序策略, 权重) 的连续规格合成一行，列出规则与 k。
func renderStarts(ds []decode.Decision) string {
	var b strings.Builder
	for i, d := range ds {
		head := fmt.Sprintf("mode=%d sort=%d w=%d/%d rules=", d.Mode, d.Sort, d.PriorityWeight, d.DueWeight)
		if i == 0 || head != fmt.Sprintf("mode=%d sort=%d w=%d/%d rules=", ds[i-1].Mode, ds[i-1].Sort, ds[i-1].PriorityWeight, ds[i-1].DueWeight) {
			if i > 0 {
				b.WriteString("\n")
			}
			b.WriteString(head)
		} else {
			b.WriteString(",")
		}
		switch d.Rule {
		case wire.SolveRuleSlack:
			b.WriteString("slack")
		case wire.SolveRuleCr:
			b.WriteString("cr")
		case wire.SolveRuleAtc:
			fmt.Fprintf(&b, "atc%d/%d", d.AtcKNum, d.AtcKDen)
		}
	}
	b.WriteString("\n")
	return b.String()
}
