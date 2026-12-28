package search

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// 有底盘端到端测试：经真实准入、卡派生、底盘保留与可行性、解码与发布复核跑 Run，读三张策略卡。
// 请求底座用 scenarioRequest（search_test.go），时刻写成距 09-09 00:00 的 小时:分钟。

// renderChassis 把有底盘响应渲染成可读文本：推荐与过程标量、A 卡底盘可行性问题（S0 的保留原安排问题与 S1～S5 的底盘问题）、三张卡
// 的卡头要点（复用来源、切点结论、共享方案下标、保留底盘、未达标急单批次、拒绝行）与有效卡的安排、方向赢家。
func renderChassis(resp *wire.SolveResponse) string {
	var b strings.Builder
	fmt.Fprintf(&b, "selected=%t:%d budget=%d consumed=%d stop=%d\n", resp.HasSelectedCard, resp.SelectedCardIdx,
		resp.ProcBudgetDecodes, resp.ProcConsumedDecodes, resp.ProcStopReason)
	hours := func(us int64) string {
		return fmt.Sprintf("%d:%02d", (us-dayBase)/hourUs, (us-dayBase)%hourUs/minuteUs)
	}
	for _, is := range resp.HeldIssues {
		fmt.Fprintf(&b, "held fill=%d code=%d gaps=%d related=%d\n", is.HeldIdx, is.Code, is.Gaps, is.RelatedOpIdx)
	}
	for _, is := range resp.SolveFillIssues {
		fmt.Fprintf(&b, "issue fill=%d code=%d operator=%t resource=%d %s-%s\n", is.FillIdx, is.Code, is.IsOperator, is.ResourceIdx,
			hours(is.AtUs), hours(is.UntilUs))
	}
	planFills := make([][]wire.SolveCardFillRow, len(resp.SolvePlans))
	planResults := make([][]wire.SolveResultRow, len(resp.SolvePlans))
	fills, results := resp.SolveCardFills, resp.SolveResults
	for i, p := range resp.SolvePlans {
		planFills[i], fills = fills[:p.FillCount], fills[p.FillCount:]
		planResults[i], results = results[:p.ResultCount], results[p.ResultCount:]
	}
	rush, rejections := resp.SolveCardRushBatches, resp.SolveCardRejections
	for _, c := range resp.SolveCards {
		fmt.Fprintf(&b, "card %d pub=%d", c.Role, c.PubStatus)
		if c.HasReusedFrom {
			fmt.Fprintf(&b, " reused=%d", c.ReusedFrom)
		}
		fmt.Fprintf(&b, " cut=%d", c.CutStatus)
		if c.HasPlan {
			p := &resp.SolvePlans[c.PlanIdx]
			fmt.Fprintf(&b, " plan=%d seq=%d stage=%d sort=%d kind=%d failed=%d overdue=%d tardH=%d spanH=%d co=%d "+
				"preExcl=%d fills=", c.PlanIdx, p.FirstFoundSeq, p.OriginStage, p.SortStrategy, p.CompletionKind,
				p.FailedOps, p.OverdueCount, p.TotalTardinessLo/uint64(hourUs), p.MakespanUs/hourUs, p.ChangeoverCount,
				p.PreExcludedCount)
			for _, f := range planFills[c.PlanIdx] {
				fmt.Fprintf(&b, "%d,", f.FillIdx)
			}
		}
		b.WriteString(" rush=")
		for _, r := range rush[:c.RushCount] {
			fmt.Fprintf(&b, "%d", r.BatchIdx)
			if r.Unknown {
				b.WriteString("?")
			}
			b.WriteString(",")
		}
		rush = rush[c.RushCount:]
		b.WriteString("\n")
		if c.HasPlan {
			for _, r := range planResults[c.PlanIdx] {
				fmt.Fprintf(&b, "  op %d m%d/o%d %s-%s\n", r.OpIdx, r.MachineIdx, r.OperatorIdx, hours(r.StartUs), hours(r.EndUs))
			}
		}
		if c.HasRejection {
			rej := rejections[0]
			rejections = rejections[1:]
			fmt.Fprintf(&b, "  rejection code=%d op=%d failures=%d preExcl=%d\n", rej.Code, rej.OpIdx, rej.FailureCount, rej.PreExcludedCount)
		}
	}
	for _, d := range resp.ProcDirections {
		fmt.Fprintf(&b, "dir obj=%d win=%t:%d:%d\n", d.Objective, d.HasWinner, d.WinnerCardIdx, d.WinnerReason)
	}
	return b.String()
}

// chassisCase 是一个有底盘端到端样例：req 是请求，want 是 renderChassis 的期望文本。
type chassisCase struct {
	name string
	req  wire.SolveRequest
	want string
}

// chassisCases 是有底盘端到端样例集（贪心、快速档、主目标最少超期、SGS + SLACK、自动派工，配置排序为优先级；机台 0 只做工种 0、
// 机台 2 只做工种 1、机台 1 两种都做，人员都能上各机台；每日 08:00-17:00）。
func chassisCases() []chassisCase {
	normal, critical := wire.SolvePriorityNormal, wire.SolvePriorityCritical
	var cases []chassisCase
	add := func(name string, req wire.SolveRequest, want string) {
		cases = append(cases, chassisCase{name, req, strings.TrimPrefix(want, "\n")})
	}

	// 无急单、底盘原安排可行：A 卡保留全部底盘只插入新批次 2；B 卡没有急单直接复用 A（切点结论 2）；C 卡在硬底卡上重排与 B 同分，
	// 不严格更优，复用 B。预算 = A 1 + B 1 + 松弛 1 + 贪心搜索 1；实耗 A 与 C 两次。
	add("无急单复用", noRushRequest(), `
selected=true:1 budget=4 consumed=2 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=26 co=0 preExcl=0 fills=0,1,2,3, rush=
  op 4 m0/o2 11:00-16:00
  op 5 m1/o0 16:00-34:00
card 2 pub=0 reused=1 cut=2 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=26 co=0 preExcl=0 fills=0,1,2,3, rush=
  op 4 m0/o2 11:00-16:00
  op 5 m1/o0 16:00-34:00
card 3 pub=0 reused=2 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=26 co=0 preExcl=0 fills=0,1,2,3, rush=
  op 4 m0/o2 11:00-16:00
  op 5 m1/o0 16:00-34:00
dir obj=1 win=true:0:0
dir obj=2 win=true:0:0
dir obj=4 win=true:0:0
`)

	// 无急单、底盘原安排晚于交期：A 卡保留它而逾期，B 复用 A；C 卡在硬底卡上把它排回 09-09 按期，严格更优，独立出卡（构造阶段、
	// 第 2 次解码）。推荐仍是 B（B→C→A 第一张有效卡），三个方向的赢家都是 C。
	add("无急单C独立", chassisRequest([]chassisBatch{{normal, 0, true, []chassisOp{{0, 2}}}}, chassisFill(0, 0, 0, 32, 34)), `
selected=true:1 budget=4 consumed=2 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=10 spanH=2 co=0 preExcl=0 fills=0, rush=
card 2 pub=0 reused=1 cut=2 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=10 spanH=2 co=0 preExcl=0 fills=0, rush=
card 3 pub=0 cut=0 plan=1 seq=2 stage=1 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=2 co=0 preExcl=0 fills= rush=
  op 0 m0/o0 8:00-10:00
dir obj=1 win=true:2:0
dir obj=2 win=true:2:0
dir obj=4 win=true:2:0
`)

	// 底盘原安排不可行：候选 0（工序 0，工种 0）原在只做工种 1 的机台 2 上（保留原安排问题：资源不合格，问题码 3、缺设备位）。A 卡
	// 不可用（不解码、无拒绝行、不带保留底盘）；B 保留集释放候选 0 及其后继工序 1 的候选 2，只留候选 1，没有急单时按优先级排序重算
	// 一次（切点结论 5）；C 卡在硬底卡上连候选 1 一起重排，少一次换型，严格更优，独立出卡。
	add("底盘不可行", chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{0, 2}, {0, 2}}}, {normal, 3, true, []chassisOp{{1, 2}}}, {normal, 3, false, []chassisOp{{0, 1}}},
	}, chassisFill(0, 2, 2, 8, 10), chassisFill(2, 1, 1, 8, 10), chassisFill(1, 0, 0, 10, 12)), `
selected=true:1 budget=4 consumed=2 stop=1
held fill=0 code=3 gaps=1 related=0
card 1 pub=1 cut=0 rush=
card 2 pub=0 cut=5 plan=0 seq=1 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=4 co=1 preExcl=0 fills=1, rush=
  op 0 m0/o0 8:00-10:00
  op 1 m0/o2 10:00-12:00
  op 3 m1/o1 10:00-11:00
card 3 pub=0 cut=0 plan=1 seq=2 stage=1 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=4 co=0 preExcl=0 fills= rush=
  op 0 m0/o0 8:00-10:00
  op 1 m1/o1 10:00-12:00
  op 2 m2/o2 8:00-10:00
  op 3 m1/o1 8:00-9:00
dir obj=1 win=true:2:0
dir obj=2 win=true:2:0
dir obj=4 win=true:2:0
`)

	// 底盘原安排压上执行实占：同“无急单复用”，另有范围外工序 900 在机台 1 上 09:00–10:00 已完工，候选 2（工序 1，机台 1 的
	// 09:00–13:00）只有 S1 执行实占重叠、没有保留原安排问题，A 卡照样不可用。
	overlap := noRushRequest()
	overlap.SolveOutside = []wire.SolveOutsideRow{{
		OpID: 900, MachineIdx: 1, OperatorIdx: 0, StartUs: dayBase + 9*hourUs, EndUs: dayBase + 10*hourUs,
	}}
	add("底盘执行实占重叠", overlap, `
selected=true:1 budget=4 consumed=2 stop=1
issue fill=2 code=1 operator=false resource=1 9:00-10:00
card 1 pub=1 cut=0 rush=
card 2 pub=0 cut=5 plan=0 seq=1 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=26 co=0 preExcl=0 fills=0,1,3, rush=
  op 1 m0/o1 9:00-13:00
  op 4 m1/o2 11:00-16:00
  op 5 m0/o0 16:00-34:00
card 3 pub=0 reused=2 cut=0 plan=0 seq=1 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=26 co=0 preExcl=0 fills=0,1,3, rush=
  op 1 m0/o1 9:00-13:00
  op 4 m1/o2 11:00-16:00
  op 5 m0/o0 16:00-34:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 两类问题同在：在上一例上再停用机台 0，候选 0（工序 0 原在机台 0 的 08:00–09:00）的原设备已不可用（S0 资源不合格、缺设备位），
	// S0 问题进保留原安排问题表、S1 问题进底盘问题表；工种 0 的工序此后只能上机台 1。
	both := noRushRequest()
	both.SolveOutside = overlap.SolveOutside
	both.CalMachines[0].State = wire.CalResourceInactive
	add("底盘两类问题", both, `
selected=true:1 budget=4 consumed=2 stop=1
held fill=0 code=3 gaps=1 related=0
issue fill=2 code=1 operator=false resource=1 9:00-10:00
card 1 pub=1 cut=0 rush=
card 2 pub=0 cut=5 plan=0 seq=1 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=29 co=0 preExcl=0 fills=1,3, rush=
  op 0 m1/o1 8:00-9:00
  op 1 m1/o1 10:00-14:00
  op 4 m1/o0 14:00-34:00
  op 5 m1/o2 34:00-37:00
card 3 pub=0 reused=2 cut=0 plan=0 seq=1 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=29 co=0 preExcl=0 fills=1,3, rush=
  op 0 m1/o1 8:00-9:00
  op 1 m1/o1 10:00-14:00
  op 4 m1/o0 14:00-34:00
  op 5 m1/o2 34:00-37:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 急单已由 A 卡按期：急单批次 0 的底盘原安排按期，B 复用 A（切点结论 3）、没有未达标急单；预算里 B 卡按 16 个切点计。
	add("急单A按期", chassisRequest([]chassisBatch{
		{critical, 3, true, []chassisOp{{0, 2}}}, {normal, 3, false, []chassisOp{{0, 1}}},
	}, chassisFill(0, 0, 0, 8, 10)), `
selected=true:1 budget=19 consumed=2 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=2 co=0 preExcl=0 fills=0, rush=
  op 1 m1/o1 8:00-9:00
card 2 pub=0 reused=1 cut=3 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=2 co=0 preExcl=0 fills=0, rush=
  op 1 m1/o1 8:00-9:00
card 3 pub=0 reused=2 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=2 co=0 preExcl=0 fills=0, rush=
  op 1 m1/o1 8:00-9:00
dir obj=1 win=true:0:0
dir obj=2 win=true:0:0
dir obj=4 win=true:0:0
`)

	// 急单挤不进：底盘批次 0、1 占满机台 0、1 的 09-09 上午与下午，急单批次 2（工种 0、交期 09-09）在 A 卡里逾期。争用开工时刻
	// 12:00、08:00：全保留即 A 卡（同为优先级排序，不重算），释放 12:00 起的候选仍逾期，全释放才按期，即 B 卡（切点结论 7）；C 复用 B。
	add("急单切点", chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{0, 4}, {0, 4}}}, {normal, 3, true, []chassisOp{{0, 4}, {0, 4}}},
		{critical, 0, false, []chassisOp{{0, 3}, {0, 3}}},
	}, chassisFill(0, 0, 0, 8, 12), chassisFill(2, 1, 1, 8, 12), chassisFill(1, 0, 0, 12, 16), chassisFill(3, 1, 1, 12, 16)), `
selected=true:1 budget=19 consumed=4 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=13 spanH=29 co=0 preExcl=0 fills=0,1,2,3, rush=
  op 4 m0/o2 16:00-34:00
  op 5 m1/o1 34:00-37:00
card 2 pub=0 cut=7 plan=1 seq=3 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=29 co=0 preExcl=0 fills= rush=
  op 4 m0/o0 8:00-11:00
  op 5 m1/o1 11:00-14:00
  op 0 m0/o2 11:00-15:00
  op 2 m1/o1 14:00-33:00
  op 3 m0/o0 33:00-37:00
  op 1 m1/o2 33:00-37:00
card 3 pub=0 reused=2 cut=0 plan=1 seq=3 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=29 co=0 preExcl=0 fills= rush=
  op 4 m0/o0 8:00-11:00
  op 5 m1/o1 11:00-14:00
  op 0 m0/o2 11:00-15:00
  op 2 m1/o1 14:00-33:00
  op 3 m0/o0 33:00-37:00
  op 1 m1/o2 33:00-37:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 急单怎么放都逾期（12 小时工时、交期 09-09）：A、释放 12:00 起、全释放三者都逾期；按键取已知拖期最少者里挪动最少的“释放 12:00
	// 起”（只挪候选 1），切点结论 4，未达标急单批次 1。
	add("急单全不达标", chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{0, 4}, {0, 4}}}, {critical, 0, false, []chassisOp{{0, 6}, {0, 6}}},
	}, chassisFill(0, 0, 0, 8, 12), chassisFill(1, 1, 1, 12, 16)), `
selected=true:1 budget=19 consumed=4 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=15 spanH=31 co=0 preExcl=0 fills=0,1, rush=
  op 2 m0/o2 12:00-33:00
  op 3 m1/o1 33:00-39:00
card 2 pub=0 cut=4 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=1,
  op 2 m1/o1 8:00-14:00
  op 3 m0/o2 14:00-35:00
  op 1 m1/o0 14:00-33:00
card 3 pub=0 reused=2 cut=0 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=
  op 2 m1/o1 8:00-14:00
  op 3 m0/o2 14:00-35:00
  op 1 m1/o0 14:00-33:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 急单与底盘不争用（人员 0 只授权机台 0，急单工种 1 只能上机台 1、2）且怎么放都逾期：切点只有全保留（即 A 卡）与全释放两个；
	// 全释放与 A 同键（底盘候选原样排回、不算挪动），平局取先试算的 A，B 复用 A 而切点结论是 4。
	notCompeting := chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{0, 2}}}, {critical, 0, false, []chassisOp{{1, 6}, {1, 6}}},
	}, chassisFill(0, 0, 0, 8, 10))
	notCompeting.SolveAuthorizations = slices.DeleteFunc(notCompeting.SolveAuthorizations, func(a wire.SolveAuthorizationRow) bool {
		return a.OperatorIdx == 0 && a.MachineIdx != 0
	})
	add("急单不争用", notCompeting, `
selected=true:1 budget=19 consumed=3 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=
  op 1 m1/o1 8:00-14:00
  op 2 m2/o2 14:00-35:00
card 2 pub=0 reused=1 cut=4 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=1,
  op 1 m1/o1 8:00-14:00
  op 2 m2/o2 14:00-35:00
card 3 pub=0 reused=2 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=
  op 1 m1/o1 8:00-14:00
  op 2 m2/o2 14:00-35:00
dir obj=1 win=true:0:0
dir obj=2 win=true:0:0
dir obj=4 win=true:0:0
`)

	// 全局 10:00 切点释放 1、2 后急单按期。定向只释放 1，少挪一道，C 卡仍能缩短跨度。
	cut := chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{1, 2}}}, {normal, 3, true, []chassisOp{{0, 4}}}, {normal, 3, true, []chassisOp{{0, 4}}},
		{critical, 0, false, []chassisOp{{0, 7}}},
	}, chassisFill(0, 2, 2, 8, 10), chassisFill(1, 0, 0, 10, 14), chassisFill(2, 1, 1, 10, 14))
	cut.SolveAuthorizations = slices.DeleteFunc(cut.SolveAuthorizations, func(a wire.SolveAuthorizationRow) bool {
		return a.OperatorIdx != a.MachineIdx
	})
	add("切点保留早开工候选", cut, `
selected=true:1 budget=19 consumed=4 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=12 spanH=28 co=0 preExcl=0 fills=0,1,2, rush=
  op 3 m0/o0 14:00-36:00
card 2 pub=0 cut=7 plan=1 seq=3 stage=3 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=25 co=0 preExcl=0 fills=0,2, rush=
  op 3 m0/o0 8:00-15:00
  op 1 m1/o1 14:00-33:00
card 3 pub=0 cut=0 plan=2 seq=4 stage=1 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=8 co=0 preExcl=0 fills= rush=
  op 3 m0/o0 8:00-15:00
  op 1 m1/o1 8:00-12:00
  op 2 m1/o1 12:00-16:00
  op 0 m2/o2 8:00-10:00
dir obj=1 win=true:2:0
dir obj=2 win=true:2:0
dir obj=4 win=true:2:0
`)

	// 受挤老批次松弛：底盘批次 0（交期 09-09、底盘版本 12:00 完工）与急单批次 1 都预设机台 0。A 卡急单逾期；全释放后急单按期但批次 0
	// 被挤到 16:00 以后逾期，它在底盘版本里本来按期，是受挤批次；清掉它的预设再证得到机台 1 的新配对，按优先级排序解码后两批都按期、
	// 老批次逾期减轻，取代 B 卡（松弛阶段、切点结论 6）；C 在硬底卡上（不松弛）不更优，复用 B。
	add("松弛", squeezedRequest(true), `
selected=true:1 budget=19 consumed=4 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=
  op 1 m0/o1 12:00-35:00
card 2 pub=0 cut=6 plan=1 seq=3 stage=4 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=8 co=0 preExcl=0 fills= rush=
  op 1 m0/o0 8:00-16:00
  op 0 m1/o1 8:00-12:00
card 3 pub=0 reused=2 cut=0 plan=1 seq=3 stage=4 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=8 co=0 preExcl=0 fills= rush=
  op 1 m0/o0 8:00-16:00
  op 0 m1/o1 8:00-12:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 受挤批次没有可清的预设：批次 0 的工种 2 只有机台 0 能做，松弛它不带来新配对，不解码（实耗少 1），B 卡停在全释放（切点结论 7）。
	noGain := chassisRequest([]chassisBatch{
		{normal, 0, true, []chassisOp{{2, 4}}}, {critical, 0, false, []chassisOp{{0, 8}}},
	}, chassisFill(0, 0, 0, 8, 12))
	withResources(&noGain, [][]uint32{{0, 2}, {0, 1}, {1}}, 3,
		[][2]uint32{{0, 0}, {0, 1}, {0, 2}, {1, 0}, {1, 1}, {1, 2}, {2, 0}, {2, 1}, {2, 2}})
	noGain.SolveBatches[0].HasBaselineFinish, noGain.SolveBatches[0].BaselineFinishUs = true, dayBase+12*hourUs
	noGain.SolveOps[1].HasMachine = true
	add("松弛无新增配对", noGain, `
selected=true:1 budget=19 consumed=3 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=1 preExcl=0 fills=0, rush=
  op 1 m0/o1 12:00-35:00
card 2 pub=0 cut=7 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=1 preExcl=0 fills= rush=
  op 1 m0/o0 8:00-16:00
  op 0 m0/o1 16:00-35:00
card 3 pub=0 reused=2 cut=0 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=1 preExcl=0 fills= rush=
  op 1 m0/o0 8:00-16:00
  op 0 m0/o1 16:00-35:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 同一样例不自动派工：不试松弛（预算少 1），B 卡停在全释放（切点结论 7），批次 0 逾期。
	add("松弛不自动派工", squeezedRequest(false), `
selected=true:1 budget=18 consumed=3 stop=1
card 1 pub=0 cut=0 plan=0 seq=1 stage=2 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills=0, rush=
  op 1 m0/o1 12:00-35:00
card 2 pub=0 cut=7 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills= rush=
  op 1 m0/o1 8:00-16:00
  op 0 m0/o0 16:00-35:00
card 3 pub=0 reused=2 cut=0 plan=1 seq=2 stage=3 sort=1 kind=1 failed=0 overdue=1 tardH=11 spanH=27 co=0 preExcl=0 fills= rush=
  op 1 m0/o1 8:00-16:00
  op 0 m0/o0 16:00-35:00
dir obj=1 win=true:1:0
dir obj=2 win=true:1:0
dir obj=4 win=true:1:0
`)

	// 保留底盘的前道悬空：工序 1 的底盘原安排 09-09 08:00 开工，前道工序 0 无从在它之前完工（求解前隔离）。A 卡被发布复核拒绝
	// （PredBlockedByFixed，带失败与预隔离；被拒卡没有底盘，不带保留底盘）；B 保留集与 A 相同，按优先级排序重算仍被拒（切点结论 1）；
	// C 卡在硬底卡上排出两道，独立出卡并被推荐。
	add("前道悬空", chassisRequest([]chassisBatch{
		{normal, 3, true, []chassisOp{{0, 1}, {0, 1}}},
	}, chassisFill(1, 0, 0, 8, 9)), `
selected=true:2 budget=4 consumed=3 stop=1
card 1 pub=1 cut=0 rush=
  rejection code=3 op=0 failures=0 preExcl=1
card 2 pub=1 cut=1 rush=
  rejection code=3 op=0 failures=0 preExcl=1
card 3 pub=0 cut=0 plan=0 seq=3 stage=1 sort=1 kind=1 failed=0 overdue=0 tardH=0 spanH=2 co=0 preExcl=0 fills= rush=
  op 0 m0/o0 8:00-9:00
  op 1 m1/o1 9:00-10:00
dir obj=1 win=true:2:0
dir obj=2 win=true:2:0
dir obj=4 win=true:2:0
`)

	// 三张卡都被拒：唯一一道自制工序工时为 0 却不是点事件候选，每次解码都被 PointDurationNonzero 拒绝；没有推荐卡，方向没有赢家。
	add("全拒", chassisRequest([]chassisBatch{{normal, 3, true, []chassisOp{{0, 0}}}}), `
selected=false:0 budget=4 consumed=3 stop=1
card 1 pub=1 cut=0 rush=
  rejection code=2 op=0 failures=0 preExcl=0
card 2 pub=1 cut=1 rush=
  rejection code=2 op=0 failures=0 preExcl=0
card 3 pub=1 cut=0 rush=
  rejection code=2 op=0 failures=0 preExcl=0
dir obj=1 win=false:0:1
dir obj=2 win=false:0:1
dir obj=4 win=false:0:1
`)

	// 求解前空方案：在用底盘批次的工序都待料未排，硬底卡没有待排与固定安排、也没有底盘候选。不解码（预算 0），A、B 不可用，C 卡带
	// EmptyPlan 拒绝行。
	empty := chassisRequest([]chassisBatch{{normal, 3, true, []chassisOp{{0, 0}}}})
	empty.SolveOps[0].Role = wire.SolveOpInactive
	add("空方案", empty, `
selected=false:0 budget=0 consumed=0 stop=1
card 1 pub=1 cut=0 rush=
card 2 pub=1 cut=1 rush=
card 3 pub=1 cut=0 rush=
  rejection code=1 op=0 failures=0 preExcl=0
dir obj=1 win=false:0:1
dir obj=2 win=false:0:1
dir obj=4 win=false:0:1
`)

	// 硬底卡的待排全被隔离（物料到齐日在搜索视界之外）但 A 卡保留集非空：不是求解前空方案。A 卡底盘原安排早于物料到齐（问题码 5）
	// 不可用；B 全释放后在硬底卡上解码，没有任何安排而被 EmptyPlan 拒绝；C 同样被拒。
	late := chassisRequest([]chassisBatch{{normal, 3, true, []chassisOp{{0, 1}}}}, chassisFill(0, 0, 0, 8, 9))
	late.SolveOps[0].HasMaterialDay, late.SolveOps[0].MaterialDay = true, day0+4000
	add("硬底全隔离", late, `
selected=false:0 budget=4 consumed=2 stop=1
held fill=0 code=5 gaps=0 related=0
card 1 pub=1 cut=0 rush=
card 2 pub=1 cut=1 rush=
  rejection code=1 op=0 failures=0 preExcl=1
card 3 pub=1 cut=0 rush=
  rejection code=1 op=0 failures=0 preExcl=1
dir obj=1 win=false:0:1
dir obj=2 win=false:0:1
dir obj=4 win=false:0:1
`)
	return cases
}

// noRushRequest 是“无急单复用”样例的请求：底盘批次 0、1 的四道工序都有原安排，新批次 2 待插入，没有急单。
func noRushRequest() wire.SolveRequest {
	normal := wire.SolvePriorityNormal
	return chassisRequest([]chassisBatch{
		{normal, 0, true, []chassisOp{{0, 1}, {0, 4}}}, {normal, 1, true, []chassisOp{{1, 3}, {1, 1}}},
		{normal, 2, false, []chassisOp{{0, 5}, {0, 3}}},
	}, chassisFill(0, 0, 0, 8, 9), chassisFill(2, 2, 2, 8, 11), chassisFill(1, 1, 1, 9, 13), chassisFill(3, 2, 0, 11, 12))
}

// squeezedRequest 是受挤老批次松弛样例：底盘批次 0（4 小时、交期 09-09、底盘版本 12:00 完工、候选在机台 0 的 08:00-12:00）与急单
// 批次 1（8 小时、交期 09-09）都预设机台 0；不自动派工时再分别预设人员 0、1。
func squeezedRequest(auto bool) wire.SolveRequest {
	req := chassisRequest([]chassisBatch{
		{wire.SolvePriorityNormal, 0, true, []chassisOp{{0, 4}}}, {wire.SolvePriorityCritical, 0, false, []chassisOp{{0, 8}}},
	}, chassisFill(0, 0, 0, 8, 12))
	req.AutoAssign = auto
	req.SolveBatches[0].HasBaselineFinish, req.SolveBatches[0].BaselineFinishUs = true, dayBase+12*hourUs
	for i := range req.SolveOps {
		op := &req.SolveOps[i]
		op.HasMachine, op.MachineIdx = true, 0
		op.HasOperator, op.OperatorIdx = !auto, uint32(i)
		if auto {
			op.OperatorIdx = 0
		}
	}
	return req
}

// TestChassisCardsGolden 是有底盘三张策略卡的端到端黄金样例，并对每个样例核出卡不变量（checkChassisInvariants）。
func TestChassisCardsGolden(t *testing.T) {
	for _, c := range chassisCases() {
		resp, _ := solveRun(t, c.req)
		if got := renderChassis(&resp); got != c.want {
			t.Errorf("%s:\n%s\n期望:\n%s", c.name, got, c.want)
		}
		checkChassisInvariants(t, c.name, &resp)
	}
}

// checkChassisInvariants 核有底盘响应的结构不变量（[TestChassisCardsGolden] 对每个样例调用）：恰 A、B、C 三张卡；推荐是 B、C、A
// 中第一张有效卡，A 卡有效时 B 卡也有效；切点结论只在 B 卡上且 B 卡总有；SolvePlans 按唯一解码去重且 ScopeIdx 指向合法 ProcScopes；
// 复用卡与来源卡共享同一 PlanIdx；拒绝行只在被拒卡上，被拒卡不占 SolvePlans 且无未达标急单（见 rejectedBare）；各流表先按 SolvePlans
// 序铺满、再按 SolveCardRejections 序铺满且零剩余；实耗不超过预算。
func checkChassisInvariants(t testing.TB, name string, resp *wire.SolveResponse) {
	t.Helper()
	cards := resp.SolveCards
	if len(cards) != 3 || cards[0].Role != wire.SolveCardInsertOnly || cards[1].Role != wire.SolveCardRushMinimalShift ||
		cards[2].Role != wire.SolveCardGlobalReoptimize {
		t.Fatalf("%s：卡表不是 A、B、C", name)
	}
	wantSel, wantHas := uint32(0), false
	for _, k := range []uint32{1, 2, 0} {
		if cards[k].PubStatus == wire.SolvePubValid {
			wantSel, wantHas = k, true
			break
		}
	}
	if resp.HasSelectedCard != wantHas || resp.SelectedCardIdx != wantSel {
		t.Errorf("%s：推荐 %t:%d，期望 %t:%d", name, resp.HasSelectedCard, resp.SelectedCardIdx, wantHas, wantSel)
	}
	if cards[0].PubStatus == wire.SolvePubValid && cards[1].PubStatus != wire.SolvePubValid {
		t.Errorf("%s：A 卡有效而 B 卡被拒", name)
	}
	fills, results := resp.SolveCardFills, resp.SolveResults
	failures, preExcl := resp.SolveFailures, resp.SolveCardPreExclusions
	rush, rejections := resp.SolveCardRushBatches, resp.SolveCardRejections
	seenSeq := make([]uint32, 0, len(resp.SolvePlans))
	planRefs := make([]int, len(resp.SolvePlans))
	for i, p := range resp.SolvePlans {
		if p.FirstFoundSeq == 0 || slices.Contains(seenSeq, p.FirstFoundSeq) {
			t.Errorf("%s：方案 %d 的首次发现序号 %d 未去重或为 0", name, i, p.FirstFoundSeq)
		}
		seenSeq = append(seenSeq, p.FirstFoundSeq)
		if int(p.ScopeIdx) >= len(resp.ProcScopes) {
			t.Errorf("%s：方案 %d 的 ScopeIdx=%d 越过 ProcScopes(%d)", name, i, p.ScopeIdx, len(resp.ProcScopes))
		} else if sc := resp.ProcScopes[p.ScopeIdx]; sc.ObjectiveScope != p.CompletionKind {
			t.Errorf("%s：方案 %d 的 ScopeIdx=%d 完成口径 %d 与方案 %d 不符", name, i, p.ScopeIdx, sc.ObjectiveScope, p.CompletionKind)
		}
		if int(p.FillCount) > len(fills) || int(p.ResultCount) > len(results) ||
			int(p.FailureCount) > len(failures) || int(p.PreExcludedCount) > len(preExcl) {
			t.Fatalf("%s：方案 %d 子表计数越界", name, i)
		}
		fills = fills[p.FillCount:]
		results = results[p.ResultCount:]
		failures = failures[p.FailureCount:]
		preExcl = preExcl[p.PreExcludedCount:]
	}
	for k, c := range cards {
		if (c.CutStatus != wire.SolveCutNone) != (k == 1) || c.RushCount > 0 && k != 1 {
			t.Errorf("%s：卡 %d 的切点结论 %d、未达标急单 %d", name, k, c.CutStatus, c.RushCount)
		}
		if int(c.RushCount) > len(rush) {
			t.Fatalf("%s：卡 %d 未达标急单计数越界", name, k)
		}
		rush = rush[c.RushCount:]
		if c.PubStatus == wire.SolvePubValid {
			if !c.HasPlan || c.HasRejection || int(c.PlanIdx) >= len(resp.SolvePlans) {
				t.Errorf("%s：有效卡 %d 方案引用非法（hasPlan=%t planIdx=%d hasRej=%t plans=%d）", name, k, c.HasPlan, c.PlanIdx,
					c.HasRejection, len(resp.SolvePlans))
			} else {
				planRefs[c.PlanIdx]++
			}
		} else {
			if !rejectedBare(&c) {
				t.Errorf("%s：被拒卡 %d 不应有方案或未达标急单：%+v", name, k, c)
			}
			if c.HasRejection {
				if len(rejections) == 0 {
					t.Fatalf("%s：卡 %d 缺少拒绝行", name, k)
				}
				rej := rejections[0]
				rejections = rejections[1:]
				if int(rej.FailureCount) > len(failures) || int(rej.PreExcludedCount) > len(preExcl) {
					t.Fatalf("%s：被拒卡 %d 诊断流越界", name, k)
				}
				failures = failures[rej.FailureCount:]
				preExcl = preExcl[rej.PreExcludedCount:]
			}
		}
		if c.HasReusedFrom {
			src := int(c.ReusedFrom) - 1
			if src < 0 || src >= k || !cards[src].HasPlan || !c.HasPlan || cards[src].PlanIdx != c.PlanIdx {
				t.Errorf("%s：卡 %d 复用卡 %d 未共享同一 PlanIdx（src=%+v dst=%+v）", name, k, src, cards[src], c)
			}
		}
	}
	if slices.Contains(planRefs, 0) {
		t.Errorf("%s：存在未被任何有效卡引用的孤立方案：%v", name, planRefs)
	}
	if len(fills) != 0 || len(results) != 0 || len(failures) != 0 || len(preExcl) != 0 || len(rush) != 0 || len(rejections) != 0 {
		t.Errorf("%s：流表未耗尽：fills=%d results=%d failures=%d preExcl=%d rush=%d rejections=%d", name,
			len(fills), len(results), len(failures), len(preExcl), len(rush), len(rejections))
	}
	if resp.ProcConsumedDecodes > resp.ProcBudgetDecodes {
		t.Errorf("%s：实耗 %d 超过预算 %d", name, resp.ProcConsumedDecodes, resp.ProcBudgetDecodes)
	}
}

// rejectedBare 是被拒卡的零方案契约：没有有效方案、PlanIdx 为 0 且无未达标急单。
func rejectedBare(r *wire.SolveCardRow) bool {
	return !r.HasPlan && r.PlanIdx == 0 && r.RushCount == 0
}

// cardFacts 是方案行的 7 项资源事实。
type cardFacts struct {
	makespanInternalUs, machineBusyUs, operatorBusyUs, operatorEffectiveBusyUs int64
	machines, operators, operatorUsedCapacity                                  uint32
}

func factsOf(r *wire.SolvePlanRow) cardFacts {
	return cardFacts{
		makespanInternalUs:      r.MakespanInternalUs,
		machineBusyUs:           r.MachineBusyUsTotal,
		operatorBusyUs:          r.OperatorBusyUsTotal,
		operatorEffectiveBusyUs: r.OperatorEffectiveBusyUsTotal,
		machines:                r.MachineUsedCount,
		operators:               r.OperatorUsedCount,
		operatorUsedCapacity:    r.OperatorUsedCapacityTotal,
	}
}

// TestResourceFactsOnFinalCards：每条唯一有效方案的资源事实都是在它最终安排（产出卡的保留集与本方案结果行）上重算的事实，落选切点与
// 被松弛取代的 B 卡解码不留痕；复用卡与来源卡共享同一 PlanIdx；被拒卡不占 SolvePlans（rejectedBare）。有底盘样例全集与无底盘的业
// 务代表卡（含一次解码都被拒的）都核，且确有非零事实、复用去重与被拒卡。
func TestResourceFactsOnFinalCards(t *testing.T) {
	reqs := []wire.SolveRequest{partialShop()}
	for _, c := range chassisCases() {
		reqs = append(reqs, c.req)
	}
	improve := scenarioRequest(8, 3)
	improve.AlgoMode = wire.SolveAlgoImprove
	allRejected := scenarioRequest(1, 1)
	allRejected.SolveOps[0].WorkUs = 0
	reqs = append(reqs, improve, allRejected)
	checked, nonzero, reused, rejected, deduped := 0, 0, 0, 0, 0
	for i := range reqs {
		resp, _ := solveRun(t, reqs[i])
		frame, _, ok := model.AdmitFrame(&reqs[i])
		if !ok {
			t.Fatalf("请求 %d 被准入拒绝", i)
		}
		results, fills := resp.SolveResults, resp.SolveCardFills
		for pIdx := range resp.SolvePlans {
			plan := &resp.SolvePlans[pIdx]
			own, kept := results[:plan.ResultCount], fills[:plan.FillCount]
			results, fills = results[plan.ResultCount:], fills[plan.FillCount:]
			var spec model.CardSpec
			for _, f := range kept {
				spec.Fills = append(spec.Fills, f.FillIdx)
			}
			card := frame.Card(spec)
			var want wire.SolvePlanRow
			facts := card.ResourceFacts(own)
			facts.Fill(&want)
			if factsOf(plan) != factsOf(&want) {
				t.Errorf("请求 %d 方案 %d：资源事实 %+v，按最终安排重算 %+v", i, pIdx, factsOf(plan), factsOf(&want))
			}
			checked++
			if factsOf(plan) != (cardFacts{}) {
				nonzero++
			}
		}
		if len(results) != 0 || len(fills) != 0 {
			t.Fatalf("请求 %d：按方案计数取完后仍有剩余 results=%d fills=%d", i, len(results), len(fills))
		}
		validCards := 0
		for k := range resp.SolveCards {
			row := &resp.SolveCards[k]
			if row.PubStatus == wire.SolvePubRejected {
				rejected++
				if !rejectedBare(row) {
					t.Errorf("请求 %d 卡 %d：被拒卡违反零方案契约：%+v", i, k, *row)
				}
				continue
			}
			validCards++
			if !row.HasPlan || int(row.PlanIdx) >= len(resp.SolvePlans) {
				t.Fatalf("请求 %d 卡 %d：有效卡缺少合法方案引用：%+v", i, k, *row)
			}
			if row.HasReusedFrom {
				reused++
				if src := &resp.SolveCards[row.ReusedFrom-1]; !src.HasPlan || src.PlanIdx != row.PlanIdx {
					t.Errorf("请求 %d 卡 %d：复用卡 PlanIdx=%d 与来源卡 %+v 不同", i, k, row.PlanIdx, *src)
				}
			}
		}
		if len(resp.SolvePlans) < validCards {
			deduped++
		}
	}
	if checked == 0 || nonzero == 0 || reused == 0 || rejected == 0 || deduped == 0 {
		t.Fatalf("核了 %d 条有效方案（非零 %d、复用 %d、去重帧 %d）与 %d 张被拒卡，样例应覆盖全部形态", checked, nonzero,
			reused, deduped, rejected)
	}
}

// cardDiagnosticStreams 按协议流顺序切出每张卡的失败行与预隔离行：先按 SolvePlans 序铺满，再按 SolveCardRejections 序铺满，
// 不可用卡不消费诊断流；切完后两条流与拒绝行表必须零剩余。
func cardDiagnosticStreams(t *testing.T, resp *wire.SolveResponse) ([][]wire.SolveFailureRow, [][]wire.SolveCardPreExclusionRow) {
	t.Helper()
	failures, preExcl, rejections := resp.SolveFailures, resp.SolveCardPreExclusions, resp.SolveCardRejections
	planFail := make([][]wire.SolveFailureRow, len(resp.SolvePlans))
	planPre := make([][]wire.SolveCardPreExclusionRow, len(resp.SolvePlans))
	for i, p := range resp.SolvePlans {
		if int(p.FailureCount) > len(failures) || int(p.PreExcludedCount) > len(preExcl) {
			t.Fatalf("方案 %d 诊断流越界：fail=%d/%d pre=%d/%d", i, p.FailureCount, len(failures), p.PreExcludedCount, len(preExcl))
		}
		planFail[i], failures = failures[:p.FailureCount], failures[p.FailureCount:]
		planPre[i], preExcl = preExcl[:p.PreExcludedCount], preExcl[p.PreExcludedCount:]
	}
	cardFail := make([][]wire.SolveFailureRow, len(resp.SolveCards))
	cardPre := make([][]wire.SolveCardPreExclusionRow, len(resp.SolveCards))
	for k, c := range resp.SolveCards {
		if c.HasPlan {
			cardFail[k], cardPre[k] = planFail[c.PlanIdx], planPre[c.PlanIdx]
			continue
		}
		if !c.HasRejection {
			continue
		}
		if len(rejections) == 0 {
			t.Fatalf("卡 %d 缺少拒绝行", k)
		}
		rej := rejections[0]
		rejections = rejections[1:]
		if int(rej.FailureCount) > len(failures) || int(rej.PreExcludedCount) > len(preExcl) {
			t.Fatalf("被拒卡 %d 诊断流越界：fail=%d/%d pre=%d/%d", k, rej.FailureCount, len(failures), rej.PreExcludedCount, len(preExcl))
		}
		cardFail[k], failures = failures[:rej.FailureCount], failures[rej.FailureCount:]
		cardPre[k], preExcl = preExcl[:rej.PreExcludedCount], preExcl[rej.PreExcludedCount:]
	}
	if len(failures) != 0 || len(preExcl) != 0 || len(rejections) != 0 {
		t.Fatalf("诊断流未耗尽：failures=%d preExcl=%d rejections=%d", len(failures), len(preExcl), len(rejections))
	}
	return cardFail, cardPre
}

// TestChassisDiagnosticStreamsGolden 锁死 respond.go 的双诊断流顺序（SolveFailures 与 SolveCardPreExclusions 先按 SolvePlans 序铺满、
// 再按 SolveCardRejections 序铺满，不可用卡恒 0）：分别用混合「不可用卡 + 被拒卡 + 有效卡」与「双被拒卡 + 有效卡」校验逐卡工序下标、
// 原因码、截止时刻与隔离根（op3/40 → op2/30），任一条诊断流被改为前插都会立即击红。
func TestChassisDiagnosticStreamsGolden(t *testing.T) {
	normal := wire.SolvePriorityNormal

	t.Run("失败流逐卡身份", func(t *testing.T) {
		req := chassisRequest([]chassisBatch{
			{normal, 1, true, []chassisOp{{0, 1}, {0, 1}}},
			{normal, 0, true, []chassisOp{{0, 2}}},
			{normal, 2, false, []chassisOp{{0, 8}}},
		}, chassisFill(2, 1, 1, 8, 10), chassisFill(1, 0, 0, 10, 11))
		withResources(&req, [][]uint32{{0}, {1}}, 2, [][2]uint32{{0, 0}, {1, 1}})
		req.DispatchMode = wire.SolveDispatchBatchOrder
		req.WindowEndExclUs = dayBase + 17*hourUs

		if req.SolveOps[0].OpID != 10 || req.SolveOps[3].OpID != 40 {
			t.Fatalf("期望工序 0/3 的永久编号为 10/40，得 %d/%d", req.SolveOps[0].OpID, req.SolveOps[3].OpID)
		}
		resp, _ := solveRun(t, req)
		checkChassisInvariants(t, "失败流逐卡身份", &resp)
		if resp.SolveCards[0].PubStatus != wire.SolvePubRejected || resp.SolveCards[0].HasRejection ||
			resp.SolveCards[1].PubStatus != wire.SolvePubRejected || !resp.SolveCards[1].HasRejection ||
			resp.SolveCards[2].PubStatus != wire.SolvePubValid || !resp.SolveCards[2].HasPlan ||
			len(resp.SolvePlans) != 1 || len(resp.SolveCardRejections) != 1 ||
			resp.SolveCardRejections[0].Code != wire.SolveRejectPredBlockedByFixed {
			t.Fatalf("期望 A 不可用、B 固定后道受阻被拒、C 有效：cards=%+v rejections=%+v", resp.SolveCards, resp.SolveCardRejections)
		}

		cardFail, cardPre := cardDiagnosticStreams(t, &resp)
		wantFail := [][]wire.SolveFailureRow{
			nil,
			{
				{OpIdx: 0, Code: wire.SolveFailFixedSuccessorDeadline},
				{OpIdx: 3, Code: wire.SolveFailAutoAssignWindowBlocked},
			},
			{
				{OpIdx: 3, Code: wire.SolveFailAutoAssignWindowBlocked},
			},
		}
		for k := range wantFail {
			if !slices.Equal(cardFail[k], wantFail[k]) {
				t.Errorf("卡 %d 失败流 = %+v，期望 %+v", k, cardFail[k], wantFail[k])
			}
			if len(cardPre[k]) != 0 {
				t.Errorf("卡 %d 不应有预隔离，得 %+v", k, cardPre[k])
			}
		}
	})

	t.Run("预隔离流逐卡身份", func(t *testing.T) {
		req := chassisRequest([]chassisBatch{
			{normal, 3, true, []chassisOp{{0, 1}, {0, 1}}},
			{normal, 3, false, []chassisOp{{0, 1}, {0, 1}}},
		}, chassisFill(1, 0, 0, 8, 9))
		withResources(&req, [][]uint32{{0}}, 2, [][2]uint32{{0, 0}, {0, 1}})
		req.SolveOps[2].HasOperator, req.SolveOps[2].OperatorIdx = true, 1
		for d := req.CalFirstDay; d <= req.CalLastDay; d++ {
			req.CalPersonalDays = append(req.CalPersonalDays, wire.CalPersonalDayRow{
				OperatorIdx: 1, Day: d, Holiday: true, EffBp: model.FullEffBp,
			})
		}

		if req.SolveOps[0].OpID != 10 || req.SolveOps[2].OpID != 30 || req.SolveOps[3].OpID != 40 {
			t.Fatalf("期望工序 0/2/3 的永久编号为 10/30/40，得 %d/%d/%d",
				req.SolveOps[0].OpID, req.SolveOps[2].OpID, req.SolveOps[3].OpID)
		}
		resp, _ := solveRun(t, req)
		checkChassisInvariants(t, "预隔离流逐卡身份", &resp)
		if resp.SolveCards[0].PubStatus != wire.SolvePubRejected || !resp.SolveCards[0].HasRejection ||
			resp.SolveCards[1].PubStatus != wire.SolvePubRejected || !resp.SolveCards[1].HasRejection ||
			resp.SolveCards[2].PubStatus != wire.SolvePubValid || !resp.SolveCards[2].HasPlan ||
			len(resp.SolvePlans) != 1 || len(resp.SolveCardRejections) != 2 ||
			resp.SolveCardRejections[0].Code != wire.SolveRejectPredBlockedByFixed ||
			resp.SolveCardRejections[1].Code != wire.SolveRejectPredBlockedByFixed {
			t.Fatalf("期望 A/B 固定后道受阻被拒、C 有效：cards=%+v rejections=%+v", resp.SolveCards, resp.SolveCardRejections)
		}

		cardFail, cardPre := cardDiagnosticStreams(t, &resp)
		wantBlocked := []wire.SolveCardPreExclusionRow{
			{
				OpIdx: 0, Code: wire.SolvePreExcludeFixedSuccessorDeadline,
				HasEstimatedEnd: true, EstimatedEndUs: dayBase + 9*hourUs,
				HasDeadline: true, DeadlineUs: dayBase + 8*hourUs,
			},
			{OpIdx: 2, Code: wire.SolvePreExcludeCalendarNoWorkingTime},
			{OpIdx: 3, Code: wire.SolvePreExcludePredecessorExcluded, HasRootOp: true, RootOpIdx: 2},
		}
		wantValid := []wire.SolveCardPreExclusionRow{
			{OpIdx: 2, Code: wire.SolvePreExcludeCalendarNoWorkingTime},
			{OpIdx: 3, Code: wire.SolvePreExcludePredecessorExcluded, HasRootOp: true, RootOpIdx: 2},
		}
		wantPre := [][]wire.SolveCardPreExclusionRow{wantBlocked, wantBlocked, wantValid}
		for k := range wantPre {
			if !slices.Equal(cardPre[k], wantPre[k]) {
				t.Errorf("卡 %d 预隔离流 = %+v，期望 %+v", k, cardPre[k], wantPre[k])
			}
			if len(cardFail[k]) != 0 {
				t.Errorf("卡 %d 不应有失败流，得 %+v", k, cardFail[k])
			}
		}
	})
}
