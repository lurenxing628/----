package search

import (
	"fmt"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/decode"
	"aps/solver_go/internal/num"
	"aps/solver_go/internal/wire"
)

// TestScoreOfFollowsObjectiveSpecs：四个主目标的方向序与评分指标序逐项对照宿主 core/models/objective.py，未安排工序数在最前；分量
// 未知时只有未安排工序数。解码结论是一份不完整、分量已知的指标（特急批次拖期 3 小时，加权拖期按特急权重 3 倍），各项取值互不相
// 同，指标位置错一个就对不上。
func TestScoreOfFollowsObjectiveSpecs(t *testing.T) {
	h := func(x uint64) num.U128 { return num.U128{Lo: x * uint64(hourUs)} }
	u := func(v uint64) num.U128 { return num.U128{Lo: v} }
	out := decode.Outcome{
		Scope: decode.Scope{ScheduledOps: []uint32{0, 1, 2}, CompleteBatches: []uint32{0}, ComponentsKnown: true},
		Metrics: decode.Metrics{
			CompletionKind: wire.SolvePartialKnown, FailedOps: 4, OverdueCount: 1, TotalTardiness: h(3), WeightedTardiness: h(9),
			MakespanUs: 26 * hourUs, ChangeoverCount: 2,
		},
	}
	cases := []struct {
		obj     wire.SolveObjective
		targets [dirCount]wire.SolveObjective
		want    []num.U128
	}{
		{wire.SolveObjMinOverdue, [dirCount]wire.SolveObjective{wire.SolveObjMinOverdue, wire.SolveObjMinTardiness, wire.SolveObjMinChangeover},
			[]num.U128{u(4), u(1), h(9), h(3), h(26), u(2)}},
		{wire.SolveObjMinTardiness, [dirCount]wire.SolveObjective{wire.SolveObjMinTardiness, wire.SolveObjMinOverdue, wire.SolveObjMinChangeover},
			[]num.U128{u(4), h(3), u(1), h(9), h(26), u(2)}},
		{wire.SolveObjMinWeightedTardiness,
			[dirCount]wire.SolveObjective{wire.SolveObjMinWeightedTardiness, wire.SolveObjMinOverdue, wire.SolveObjMinChangeover},
			[]num.U128{u(4), h(9), h(3), h(26), u(2)}},
		{wire.SolveObjMinChangeover, [dirCount]wire.SolveObjective{wire.SolveObjMinChangeover, wire.SolveObjMinOverdue, wire.SolveObjMinTardiness},
			[]num.U128{u(4), u(2), u(1), h(3), h(9), h(26)}},
	}
	unknown := out
	unknown.Scope.ComponentsKnown, unknown.Metrics.CompletionKind = false, wire.SolvePartialUnknown
	for _, c := range cases {
		if got := wire.ObjectiveSpecOf(c.obj).Targets; got != c.targets {
			t.Fatalf("目标 %d 的方向序 %v，期望 %v", c.obj, got, c.targets)
		}
		sc := scoreOf(&out, c.obj)
		if !slices.Equal(sc.v[:sc.n], c.want) || slices.ContainsFunc(sc.v[sc.n:], func(v num.U128) bool { return !v.IsZero() }) {
			t.Fatalf("目标 %d 的评分 %v（n=%d），期望 %v", c.obj, sc.v, sc.n, c.want)
		}
		if us := scoreOf(&unknown, c.obj); us != (score{n: 1, v: [6]num.U128{u(4)}}) {
			t.Fatalf("目标 %d 分量未知的评分 %v（n=%d），应只有未安排工序数", c.obj, us.v, us.n)
		}
	}
}

// TestScoreLessIsLexicographic：同一方向的评分按分量字典序比较，高位相等才看低位，前一分量更小即胜，全等不算更小；分量未知的评分
// 只比未安排工序数。
func TestScoreLessIsLexicographic(t *testing.T) {
	mk := func(vs ...uint64) score {
		s := score{n: uint8(len(vs))}
		for k, v := range vs {
			s.v[k] = num.U128{Lo: v}
		}
		return s
	}
	cases := []struct {
		a, b score
		want bool
	}{
		{mk(1, 5), mk(1, 5), false},
		{mk(1, 5), mk(2, 0), true},
		{mk(2, 0), mk(1, 5), false},
		{mk(1, 4), mk(1, 5), true},
		{mk(1, 6), mk(1, 5), false},
		{mk(1, 2, 3), mk(1, 2, 4), true},
		{mk(1, 2, 4), mk(1, 2, 3), false},
		{mk(3), mk(4), true},
		{mk(4), mk(4), false},
	}
	for k, c := range cases {
		if got := c.a.less(c.b); got != c.want {
			t.Fatalf("第 %d 例 less=%t，期望 %t", k, got, c.want)
		}
	}
}

// TestProgressFramesThrottle：每满 ⌈总预算/128⌉ 次解码写一帧，CompletedDecodes 单调、不超过总预算，阶段取最近一次提交（被拒的解码
// 照样计数）。
func TestProgressFramesThrottle(t *testing.T) {
	for _, c := range []struct{ total, want uint32 }{{1, 1}, {127, 1}, {128, 1}, {129, 2}, {256, 2}, {257, 3}, {1168, 10}} {
		if got := progressStep(c.total); got != c.want {
			t.Fatalf("总预算 %d 的进度步长 %d，期望 %d", c.total, got, c.want)
		}
	}
	var frames []wire.SolveProgress
	s, r := chassisSolver(t, rejectingShop())
	s.total, s.emit = 300, func(p wire.SolveProgress) { frames = append(frames, p) }
	for k := range 10 {
		stage := wire.SolveStageProfiles
		if k == 8 {
			stage = wire.SolveStageIteratedGreedy
		}
		if e := commitOn(&s, &r, stage, wire.SolveObjMinOverdue, orderDecision(3, 2, 5, 4, 1, 0)); !e.a.rejected {
			t.Fatalf("rejectingShop 的次序 [3 2 5 4 1 0] 应被拒")
		}
		s.progress()
	}
	want := []wire.SolveProgress{
		{CompletedDecodes: 3, TotalBudgetDecodes: 300, Stage: wire.SolveStageProfiles},
		{CompletedDecodes: 6, TotalBudgetDecodes: 300, Stage: wire.SolveStageProfiles},
		{CompletedDecodes: 9, TotalBudgetDecodes: 300, Stage: wire.SolveStageIteratedGreedy},
	}
	if !slices.Equal(frames, want) {
		t.Fatalf("进度帧 %+v，期望 %+v", frames, want)
	}
	s.progress()
	if len(frames) != 3 {
		t.Fatalf("没有新解码也写了进度帧: %+v", frames)
	}
}

// renderProcess 把过程表渲染成可读文本：方向行、阶段行、过程点（序号 阶段 来源方向 标志 范围下标 评分分量，整小时的时长与拖期写成
// 小时）与评分范围。
func renderProcess(resp *wire.SolveResponse) string {
	var b strings.Builder
	stages, points, scores := resp.ProcStages, resp.ProcPoints, resp.ProcPointScores
	for _, d := range resp.ProcDirections {
		fmt.Fprintf(&b, "dir obj=%d status=%d allot=%d used=%d imp=%t:%d..%d win=%t:%d:%d events=%d\n", d.Objective, d.Status,
			d.AllottedDecodes, d.ConsumedDecodes, d.HasImprovement, d.FirstImprovementSeq, d.LastImprovementSeq, d.HasWinner,
			d.WinnerCardIdx, d.WinnerReason, d.EventTotalCount)
		for _, st := range stages[:d.StageCount] {
			fmt.Fprintf(&b, "  stage %d seq=%d..%d n=%d imp=%d\n", st.Stage, st.FirstSeq, st.LastSeq, st.Decodes, st.Improvements)
		}
		stages = stages[d.StageCount:]
		for _, p := range points[:d.PointCount] {
			var vs []string
			for _, v := range scores[:p.ScoreCount] {
				vs = append(vs, fmt.Sprintf("%d", v.Lo))
				if v.Lo != 0 && v.Lo%uint64(hourUs) == 0 {
					vs[len(vs)-1] = fmt.Sprintf("%dh", v.Lo/uint64(hourUs))
				}
			}
			scores = scores[p.ScoreCount:]
			fmt.Fprintf(&b, "  point %d stage=%d from=%d flags=%d scope=%d [%s]\n", p.Seq, p.Stage, p.OriginObjective, p.Flags,
				p.ScopeIdx, strings.Join(vs, " "))
		}
		points = points[d.PointCount:]
	}
	ops, batches := resp.ProcScopeOps, resp.ProcScopeBatches
	for k, sc := range resp.ProcScopes {
		var opIdx, batchIdx []uint32
		for _, r := range ops[:sc.OpCount] {
			opIdx = append(opIdx, r.OpIdx)
		}
		for _, r := range batches[:sc.BatchCount] {
			batchIdx = append(batchIdx, r.BatchIdx)
		}
		fmt.Fprintf(&b, "scope %d kind=%d known=%t complete=%t ops=%v batches=%v\n", k, sc.ObjectiveScope, sc.ComponentsKnown,
			sc.IsComplete, opIdx, batchIdx)
		ops, batches = ops[sc.OpCount:], batches[sc.BatchCount:]
	}
	return b.String()
}

// allotFast 按快速档配额给三个方向记分到的解码数（improve 的口径）。
func allotFast(s *solver) {
	for d, q := range quotas(depthOf(wire.SolveDepthFast).budget) {
		s.led.dirs[d].allotted += q
	}
}

// TestProcessGolden：processShop 一帧里的 9 次真实解码（主目标最少超期，方向序 超期/拖期/换型；样例车间见 shops_test.go）。辅方向在
// 卡内档案有完整解之后才参与（explorer.pick），所以首个完整解之前都是主方向的解码：
//
//	1 构造   主   配置构造，被发布复核拒绝
//	2 多起点 主   [3 4 5 0 1 2]：6 道 4 批
//	3 多起点 主   [1 0 3 2 4 5]：7 道 5 批，覆盖更大，三个方向都换成它但不算改进
//	4 多起点 主   [3 5 0 1 2 4]：同一范围拖期更少（超期、拖期两方向严格改进，换型更差）
//	5 修补   主   [2 5 0 1 3 4]：同为 7 道 5 批的另一范围，后到不收
//	6 修补   主   [0 1 5 2 3 4]：首个完整解
//	7 IG     换型 [0 1 3 2 4 5]：已有完整解，不完整解不收
//	8 修补   主   [0 2 3 1 4 5]：完整、不超期（超期、拖期两方向严格改进，换型更差）
//	9 修补   主   [0 2 3 1 5 4]：同分不替换
//
// 过程点是各方向在任最优的变化点（跨方向共享、只收通过复核的解码），首个有效/首个完整各标一次，严格改进只在同一评分范围内；阶段行
// 只计本方向自己的解码；两张卡是档案的选中条目（超期、拖期方向选 8，换型方向选 6），方向赢家按 directionWinners，有赢家的方向补
// 最终点（序号取全程解码数）；评分范围按首次被引用编号。标志位：1 首个有效、2 首个完整、4 严格改进、8 最终。
func TestProcessGolden(t *testing.T) {
	s, r := chassisSolver(t, processShop())
	var frames []wire.SolveProgress
	s.emit = func(p wire.SolveProgress) { frames = append(frames, p) }
	allotFast(&s)
	main, chg := wire.SolveObjMinOverdue, wire.SolveObjMinChangeover
	steps := []struct {
		stage wire.SolveStage
		dir   wire.SolveObjective
		dec   decode.Decision
	}{
		{wire.SolveStageConstruct, main, s.configured(wire.SolveSortPriority)},
		{wire.SolveStageProfiles, main, orderDecision(3, 4, 5, 0, 1, 2)},
		{wire.SolveStageProfiles, main, orderDecision(1, 0, 3, 2, 4, 5)},
		{wire.SolveStageProfiles, main, orderDecision(3, 5, 0, 1, 2, 4)},
		{wire.SolveStageRepair, main, orderDecision(2, 5, 0, 1, 3, 4)},
		{wire.SolveStageRepair, main, orderDecision(0, 1, 5, 2, 3, 4)},
		{wire.SolveStageIteratedGreedy, chg, orderDecision(0, 1, 3, 2, 4, 5)},
		{wire.SolveStageRepair, main, orderDecision(0, 2, 3, 1, 4, 5)},
		{wire.SolveStageRepair, main, orderDecision(0, 2, 3, 1, 5, 4)},
	}
	var found []entry
	for _, st := range steps {
		found = append(found, commitOn(&s, &r, st.stage, st.dir, st.dec))
	}
	if !found[0].a.rejected || s.led.consumed != 9 || !s.led.hasFirstComplete || s.led.firstComplete != 6 {
		t.Fatalf("账本计数不对: 构造被拒 %t consumed=%d firstComplete=%t:%d", found[0].a.rejected, s.led.consumed,
			s.led.hasFirstComplete, s.led.firstComplete)
	}
	cards := []cardOut{{status: wire.SolvePubValid, found: found[7]}, {status: wire.SolvePubValid, found: found[5]}}
	var resp wire.SolveResponse
	scopes := scopeTable{index: map[string]uint32{}}
	s.process(&resp, cards, directionWinners(cards), &scopes)
	want := `dir obj=1 status=1 allot=61 used=8 imp=true:4..8 win=true:0:0 events=6
  stage 1 seq=1..1 n=1 imp=0
  stage 5 seq=2..4 n=3 imp=1
  stage 7 seq=5..9 n=4 imp=1
  point 2 stage=5 from=1 flags=1 scope=0 [2 1 14h 14h 30h 1]
  point 3 stage=5 from=1 flags=0 scope=1 [1 1 12h 12h 28h 0]
  point 4 stage=5 from=1 flags=4 scope=1 [1 1 10h 10h 30h 1]
  point 6 stage=7 from=1 flags=2 scope=2 [0 1 10h 10h 33h 1]
  point 8 stage=7 from=1 flags=4 scope=2 [0 0 0 0 33h 2]
  point 9 stage=7 from=1 flags=8 scope=2 [0 0 0 0 33h 2]
dir obj=2 status=3 allot=20 used=0 imp=true:4..8 win=true:0:0 events=6
  point 2 stage=5 from=1 flags=1 scope=0 [2 14h 1 14h 30h 1]
  point 3 stage=5 from=1 flags=0 scope=1 [1 12h 1 12h 28h 0]
  point 4 stage=5 from=1 flags=4 scope=1 [1 10h 1 10h 30h 1]
  point 6 stage=7 from=1 flags=2 scope=2 [0 10h 1 10h 33h 1]
  point 8 stage=7 from=1 flags=4 scope=2 [0 0 0 0 33h 2]
  point 9 stage=7 from=1 flags=8 scope=2 [0 0 0 0 33h 2]
dir obj=4 status=1 allot=20 used=1 imp=false:0..0 win=true:1:0 events=4
  stage 9 seq=7..7 n=1 imp=0
  point 2 stage=5 from=1 flags=1 scope=0 [2 1 1 14h 14h 30h]
  point 3 stage=5 from=1 flags=0 scope=1 [1 0 1 12h 12h 28h]
  point 6 stage=7 from=1 flags=2 scope=2 [0 1 1 10h 10h 33h]
  point 9 stage=7 from=1 flags=8 scope=2 [0 1 1 10h 10h 33h]
scope 0 kind=2 known=true complete=false ops=[0 3 4 5 6 7] batches=[0 3 4 5]
scope 1 kind=2 known=true complete=false ops=[0 1 3 4 5 6 7] batches=[0 1 3 4 5]
scope 2 kind=1 known=true complete=true ops=[0 1 2 3 4 5 6 7] batches=[0 1 2 3 4 5]
`
	if got := renderProcess(&resp); got != want {
		t.Fatalf("过程表:\n%s\n期望:\n%s", got, want)
	}
	if len(frames) != 0 {
		t.Fatalf("commit 不该自己写进度帧: %+v", frames)
	}
}

// TestProcessUnknownComponentsWithoutWinner：unknownShop 一帧里解码都分量未知（主目标最少拖期，方向序 拖期/超期/换型）：过程点
// 只铺未安排工序数、不标首个有效；同一范围不比较，覆盖更大才换；没有可比的评分分量，三个方向都没有赢家、不补最终点、原因照写，
// 首末改进序号为空。卡内档案等不到完整解，辅方向不参与，都是 NotApplicable；解码都出自主方向。
//
//	1 多起点 主   [0 1 2 3 4]：工序 0-3 6 / 批 0 1 4（5 道、3 批），未安排 2
//	2 多起点 主   [0 2 1 3 4]：同为 5 道 3 批的另一范围，后到不收（首个阶段行再次计数）
//	3 修补   主   [3 1 0 2 4]：工序 1-6 / 批 1-4（6 道、4 批），未安排 1
//	4 IG     主   [3 1 0 4 2]：同一范围，分量未知不比较
func TestProcessUnknownComponentsWithoutWinner(t *testing.T) {
	req := unknownShop()
	req.Objective = wire.SolveObjMinTardiness
	s, r := chassisSolver(t, req)
	allotFast(&s)
	main := wire.SolveObjMinTardiness
	commitOn(&s, &r, wire.SolveStageProfiles, main, orderDecision(0, 1, 2, 3, 4))
	commitOn(&s, &r, wire.SolveStageProfiles, main, orderDecision(0, 2, 1, 3, 4))
	wider := commitOn(&s, &r, wire.SolveStageRepair, main, orderDecision(3, 1, 0, 2, 4))
	commitOn(&s, &r, wire.SolveStageIteratedGreedy, main, orderDecision(3, 1, 0, 4, 2))
	cards := []cardOut{{status: wire.SolvePubValid, found: wider}}
	var resp wire.SolveResponse
	scopes := scopeTable{index: map[string]uint32{}}
	s.process(&resp, cards, directionWinners(cards), &scopes)
	want := `dir obj=2 status=1 allot=61 used=4 imp=false:0..0 win=false:0:1 events=2
  stage 5 seq=1..2 n=2 imp=0
  stage 7 seq=3..3 n=1 imp=0
  stage 9 seq=4..4 n=1 imp=0
  point 1 stage=5 from=2 flags=0 scope=0 [2]
  point 3 stage=7 from=2 flags=0 scope=1 [1]
dir obj=1 status=3 allot=20 used=0 imp=false:0..0 win=false:0:1 events=2
  point 1 stage=5 from=2 flags=0 scope=0 [2]
  point 3 stage=7 from=2 flags=0 scope=1 [1]
dir obj=4 status=3 allot=20 used=0 imp=false:0..0 win=false:0:1 events=2
  point 1 stage=5 from=2 flags=0 scope=0 [2]
  point 3 stage=7 from=2 flags=0 scope=1 [1]
scope 0 kind=3 known=false complete=false ops=[0 1 2 3 6] batches=[0 1 4]
scope 1 kind=3 known=false complete=false ops=[1 2 3 4 5 6] batches=[1 2 3 4]
`
	if got := renderProcess(&resp); got != want {
		t.Fatalf("过程表:\n%s\n期望:\n%s", got, want)
	}
}

// TestProcessPausedAuxDirection：辅方向停于无改进的真实场景。8 批单工种无超期车间（7! 以上排列空间，首解即 0 超期 0 拖期 0 换型，
// 后续解码无法再改优）：标准档 improve 辅方向配额 84 不少于早停阈值 64，主方向连续 64 次无改进但 d==0 仍为 Searched，两个辅方向在
// 首访 IG 后连续 64 次无改进且从未改进、配额未用完，均为 PausedNoGain，停止原因是停滞。
func TestProcessPausedAuxDirection(t *testing.T) {
	normal := wire.SolvePriorityNormal
	req := chassisRequest([]chassisBatch{
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
		{normal, 5, false, []chassisOp{{0, 2}}}, {normal, 5, false, []chassisOp{{0, 2}}},
	})
	withResources(&req, [][]uint32{{0}}, 1, [][2]uint32{{0, 0}})
	req.WindowEndExclUs = dayBase + 5*dayUs
	req.AlgoMode, req.SearchDepthTier = wire.SolveAlgoImprove, wire.SolveDepthStandard
	resp, _ := solveRun(t, req)
	dp := depthOf(wire.SolveDepthStandard)
	q := quotas(dp.budget)
	if q[2] < dp.patience || resp.ProcStopReason != wire.SolveStopStagnated || len(resp.ProcDirections) != dirCount {
		t.Fatalf("辅方向配额 %d、早停阈值 %d，停止原因 %d，方向行 %d 行", q[2], dp.patience, resp.ProcStopReason, len(resp.ProcDirections))
	}
	want := [dirCount]wire.SolveDirStatus{wire.SolveDirSearched, wire.SolveDirPausedNoGain, wire.SolveDirPausedNoGain}
	for d, row := range resp.ProcDirections {
		if row.Status != want[d] || row.AllottedDecodes != q[d] {
			t.Fatalf("方向 %d：%+v，期望状态 %d、配额 %d", d, row, want[d], q[d])
		}
	}
	for _, d := range []int{1, 2} {
		if paused := resp.ProcDirections[d]; paused.ConsumedDecodes < dp.patience || paused.ConsumedDecodes >= paused.AllottedDecodes {
			t.Fatalf("停于无改进的辅方向 %d 用了 %d 次，应不少于早停阈值 %d 且少于配额 %d", d, paused.ConsumedDecodes, dp.patience,
				paused.AllottedDecodes)
		}
	}
}

// TestSamplePointsKeepsMilestonesAndBucketEnds：不超过 200 个点全留；超出时按序号等宽分桶，每桶留最后一个非里程碑点，首个有效、
// 首个完整与最终点总是保留（严格改进不是里程碑）。
func TestSamplePointsKeepsMilestonesAndBucketEnds(t *testing.T) {
	mkPoints := func(n int, flagged map[int]uint8) []point {
		ps := make([]point, n)
		for i := range ps {
			ps[i] = point{seq: uint32(i + 1), flags: flagged[i]}
		}
		return ps
	}
	seqs := func(ps []point) []uint32 {
		var out []uint32
		for _, p := range ps {
			out = append(out, p.seq)
		}
		return out
	}
	few := mkPoints(200, nil)
	if got := samplePoints(few, 200); len(got) != 200 {
		t.Fatalf("恰 200 个点应全留，留了 %d 个", len(got))
	}
	many := mkPoints(400, nil)
	want := []uint32{1}
	for b := uint32(1); b <= 198; b++ {
		want = append(want, 2*b+1)
	}
	want = append(want, 400)
	if got := seqs(samplePoints(many, 400)); !slices.Equal(got, want) {
		t.Fatalf("400 个点的保留序号 %v，期望 %v", got, want)
	}
	// 序号 1、3、400 是里程碑，余下 197 个桶：桶 b 收 ⌊197·s/400⌋ = b 的序号 s（序号 400 并入末桶 196），桶末是 ⌊(400(b+1)−1)/197⌋，
	// 即桶 0 留 2、末桶留 399。
	marked := mkPoints(400, map[int]uint8{
		0: wire.ProcPointFirstValid, 1: wire.ProcPointStrictImprovement, 2: wire.ProcPointFirstComplete,
		399: wire.ProcPointFinal,
	})
	want = []uint32{1, 2, 3}
	for b := 1; b < 196; b++ {
		want = append(want, uint32((400*(b+1)-1)/197))
	}
	want = append(want, 399, 400)
	if got := seqs(samplePoints(marked, 400)); !slices.Equal(got, want) {
		t.Fatalf("带里程碑的保留序号 %v，期望 %v", got, want)
	}
}
