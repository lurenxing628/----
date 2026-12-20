package search

import (
	"fmt"
	"math/rand/v2"
	"slices"
	"strings"
	"testing"

	"aps/solver_go/internal/wire"
)

// TestRankOfCountsTies：等价类秩是同值一类首末下标之和，按独立计数就是 2·(更小者个数) + (同值者个数) − 1；它与归一化秩
// ((index+end)/2)/(n−1) 只差一个正的常数倍，次序与并列相同。
func TestRankOfCountsTies(t *testing.T) {
	r := rand.New(rand.NewPCG(1, 2))
	for trial := range 500 {
		n := 1 + trial%31
		xs := make([]int64, n)
		for i := range xs {
			xs[i] = r.Int64N(int64(1 + trial%7))
		}
		got := rankOf(n, compareInt64s(xs))
		for i, x := range xs {
			lt, eq := 0, 0
			for _, y := range xs {
				lt += boolInt(y < x)
				eq += boolInt(y == x)
			}
			if want := uint32(2*lt + eq - 1); got[i] != want {
				t.Fatalf("第 %d 例：%v 的第 %d 个秩 %d，应为 %d", trial, xs, i, got[i], want)
			}
		}
	}
}

// TestJitterMatchesArbitraryPrecision：扰动与按任意精度整数独立算出的 mixed mod 10^6 逐值相同。
func TestJitterMatchesArbitraryPrecision(t *testing.T) {
	cases := []struct {
		id   int64
		seed uint64
		want int64
	}{
		{1, 0, 318361}, {10, 0, 283556}, {110, 1, 868994}, {123456789, 0, 153125}, {987654321012, 1, 42791}, {42, 7, 924175},
	}
	for _, c := range cases {
		if got := jitterOf(c.id, c.seed); got != c.want {
			t.Errorf("jitterOf(%d, %d) = %d，应为 %d", c.id, c.seed, got, c.want)
		}
	}
}

// TestProfileTable：全局档案表 33 个，0–8 是 v1 权重网格（2 倍权重）。
func TestProfileTable(t *testing.T) {
	if len(profileSpecs) != 33 {
		t.Fatalf("档案表 %d 个，应为 33 个", len(profileSpecs))
	}
	v1 := [9][4]int64{{4, 2, 2, 2}, {8, 2, 2, 1}, {2, 6, 2, 1}, {2, 2, 6, 1}, {2, 1, 2, 6}, {6, 1, 2, 4}, {1, 4, 4, 1}, {1, 2, 4, 4}, {}}
	for p, w := range v1 {
		if s := profileSpecs[p]; !s.v1 || s.w != w {
			t.Errorf("档案 %d 应为 v1 权重 %v：%+v", p, w, s)
		}
	}
}

// TestPools：四个方向池互不重复、都覆盖 v1 与两个视图的十个公式，方向偏好的公式在最前；超期与拖期方向没有加权、换型专属公式。
func TestPools(t *testing.T) {
	head := [...][2]uint16{
		wire.SolveObjMinOverdue: {20, 22}, wire.SolveObjMinTardiness: {21, 22},
		wire.SolveObjMinWeightedTardiness: {29, 30}, wire.SolveObjMinChangeover: {31, 32},
	}
	for dir := wire.SolveObjMinOverdue; dir <= wire.SolveObjMinChangeover; dir++ {
		first := head[dir]
		pool := poolOf(dir)
		if [2]uint16{pool[0], pool[1]} != first {
			t.Errorf("方向 %d 的池首 %v，应为 %v", dir, pool[:2], first)
		}
		seen := map[uint16]bool{}
		for _, p := range pool {
			if seen[p] || int(p) >= len(profileSpecs) {
				t.Errorf("方向 %d 的池 %v 有重复或越界的档案 %d", dir, pool, p)
			}
			seen[p] = true
		}
		for p := range uint16(29) {
			if !seen[p] {
				t.Errorf("方向 %d 的池缺档案 %d", dir, p)
			}
		}
		if want := 29 + 2*boolInt(first[0] >= 29); len(pool) != want {
			t.Errorf("方向 %d 的池 %d 个，应为 %d 个", dir, len(pool), want)
		}
	}
}

func boolInt(b bool) int {
	if b {
		return 1
	}
	return 0
}

// TestProfileRanksDense：档案表里的档案键逐项取特征秩（取负项反号；micro_perturbation 取种子扰动，其余公式取原扰动），键相同的工序
// 同秩，秩从 0 起连续；本卡待排之外的行为 0。v1 键是 (−加分, 关键路径位次)。
func TestProfileRanksDense(t *testing.T) {
	var f graphFeatures
	f.onPath = []int64{1, 0, 0, 1}
	f.impact = []int64{2, 0, 1, 0}
	f.down = []int64{3 * fxHour, fxHour, fxHour, 0}
	f.bott = []int64{0, 0, 5, 0}
	f.critRank = []int64{0, noCritRank, noCritRank, 1}
	f.jitter = []int64{9, 7, 7, 8}
	f.microJitter = []int64{1, 2, 3, 0}
	for v := range basisCount {
		for ft := range featureCount {
			f.ranks[v][ft] = []uint32{0, 0, 0, 0}
		}
	}
	f.ranks[basisSuccessor][featSacrifice] = []uint32{3, 0, 0, 3}
	f.ranks[basisSuccessor][featDuePressure] = []uint32{1, 1, 4, 1}
	f.ranks[basisBatch][featSacrifice] = []uint32{0, 3, 3, 0}
	rows := []uint32{1, 3, 4, 6}
	cases := []struct {
		name string
		spec profileSpec
		want []uint32
	}{
		// 档案 19（后继视图 micro_perturbation）键 (秩 sacrifice, −秩 due_pressure, 种子扰动, 秩 processing)：(3,−1,1,0) (0,−1,2,0)
		// (0,−4,3,0) (3,−1,0,0)。
		{"后继视图 micro", profileSpecs[19], []uint32{0, 3, 0, 1, 0, 0, 2, 0}},
		// 档案 10（整批视图 edd）键 (秩 due_deadline, 秩 sacrifice, 秩 processing, 扰动)：(0,0,0,9) (0,3,0,7) (0,3,0,7) (0,0,0,8)；
		// 取种子扰动就成了 (…,1) (…,2) (…,3) (…,0)，工序 3、4 不再同秩。
		{"整批视图 edd 取原扰动", profileSpecs[10], []uint32{0, 1, 0, 2, 2, 0, 0, 0}},
		// 档案 0（v1 balanced）加分（×1h）：4h+4h+6h+0 = 14h；0+0+2h+0 = 2h；0+2h+2h+10 = 4h+10；4h+0+0+0 = 4h。键 (−加分, 位次)。
		{"v1 balanced", profileSpecs[0], []uint32{0, 0, 0, 3, 1, 0, 2, 0}},
	}
	for _, c := range cases {
		if got := f.profileRanks(c.spec, rows, 8); !slices.Equal(got, c.want) {
			t.Errorf("%s：图优先秩 %v，应为 %v", c.name, got, c.want)
		}
	}
	if got, want := f.bonus([4]int64{4, 2, 2, 2}, 2), 4*fxHour+10; got != want {
		t.Errorf("加分 = %d，应为 %d", got, want)
	}
}

// renderProfileRanks 把全部档案在待排工序上的图优先秩铺成可读文本。
func renderProfileRanks(o *ops) string {
	var b strings.Builder
	for p, ranks := range o.graph.ranks {
		fmt.Fprintf(&b, "%2d:", p)
		for _, row := range o.pending {
			fmt.Fprintf(&b, " %d", ranks[row])
		}
		b.WriteByte('\n')
	}
	return b.String()
}

// TestGraphReadyRanksGolden：分件车间与剩余产能车间上全部 33 个档案的图优先秩（按待排工序列出）。黄金表锁住特征到秩的整条装配：
// 两个视图各用自己的剩余工作量与交期特征、视图无关的特征共用一份秩、v1 键与 v2 键、扰动种子。
func TestGraphReadyRanksGolden(t *testing.T) {
	for _, c := range []struct {
		name string
		req  wire.SolveRequest
		want string
	}{{"分件车间", fxPieceShop(), pieceRanksGolden}, {"剩余产能车间", fxCapShop(), capRanksGolden}} {
		c.req.Objective = wire.SolveObjMinWeightedTardiness
		card := fxCard(t, &c.req)
		o := newOps(&card, fxConfigured(&card))
		if got := renderProfileRanks(&o); got != c.want {
			t.Errorf("%s的档案秩：\n%s\n期望：\n%s", c.name, got, c.want)
		}
	}
}

const pieceRanksGolden = ` 0: 4 7 5 8 0 1 2 3 3 6 6 6
 1: 4 6 7 9 0 1 2 3 3 5 5 8
 2: 3 5 6 8 0 1 2 3 3 4 4 7
 3: 5 6 7 9 0 1 2 3 3 4 4 8
 4: 7 8 3 5 0 1 2 6 6 9 9 4
 5: 6 8 4 7 0 1 2 3 3 9 9 5
 6: 4 6 7 9 0 1 2 3 3 5 5 8
 7: 4 8 5 9 0 1 2 3 3 7 7 6
 8: 3 3 3 3 0 1 2 3 3 3 3 3
 9: 1 0 6 4 10 11 9 7 5 2 3 8
10: 3 4 5 6 1 2 0 10 9 7 8 11
11: 5 6 1 4 0 8 11 3 2 9 10 7
12: 9 6 5 4 1 0 2 8 7 10 11 3
13: 9 8 6 4 1 0 2 7 5 10 11 3
14: 9 8 6 4 2 3 1 7 5 10 11 0
15: 1 0 6 4 10 11 9 7 5 2 3 8
16: 1 0 5 4 10 11 9 7 6 2 3 8
17: 5 8 9 11 0 1 2 4 3 6 7 10
18: 6 5 2 1 7 8 11 4 3 9 10 0
19: 0 3 4 5 10 11 9 2 1 7 8 6
20: 5 6 3 4 1 2 0 8 7 10 11 9
21: 5 6 1 4 0 8 11 3 2 9 10 7
22: 3 5 6 4 0 1 2 8 7 10 11 9
23: 3 6 7 8 1 0 2 5 4 10 11 9
24: 3 6 7 8 1 2 0 5 4 10 11 9
25: 0 3 4 5 10 11 9 2 1 7 8 6
26: 4 3 1 0 10 11 9 8 7 5 6 2
27: 5 8 9 11 0 1 2 4 3 6 7 10
28: 0 5 4 6 1 8 11 3 2 9 10 7
29: 2 6 0 3 1 8 11 5 4 9 10 7
30: 1 4 5 8 0 2 3 7 6 10 11 9
31: 1 2 6 7 5 0 9 4 3 10 11 8
32: 8 9 4 5 3 7 0 11 10 1 2 6
`

const capRanksGolden = ` 0: 3 0 1 5 6 5 5 2 4
 1: 3 0 1 5 6 5 5 2 4
 2: 3 0 1 5 6 5 5 2 4
 3: 3 0 1 5 6 5 5 2 4
 4: 3 0 1 5 6 5 5 2 4
 5: 3 0 1 5 6 5 5 2 4
 6: 3 0 1 5 6 5 5 2 4
 7: 3 0 1 5 6 5 5 2 4
 8: 2 0 1 2 2 2 2 2 2
 9: 1 7 0 8 5 3 2 6 4
10: 1 4 3 8 5 6 0 2 7
11: 6 4 8 3 0 2 1 7 5
12: 2 0 4 8 6 5 3 1 7
13: 3 0 2 8 7 5 4 1 6
14: 3 0 2 8 7 5 4 1 6
15: 1 7 0 8 5 3 2 6 4
16: 4 7 5 8 0 2 1 6 3
17: 3 0 1 7 8 6 5 2 4
18: 2 1 6 8 7 4 3 0 5
19: 1 7 0 8 3 5 4 6 2
20: 0 4 3 8 5 6 1 2 7
21: 6 4 8 3 0 2 1 7 5
22: 4 0 5 8 6 2 1 3 7
23: 5 2 4 8 7 1 0 3 6
24: 5 2 4 8 7 1 0 3 6
25: 1 5 0 8 3 7 6 4 2
26: 2 7 3 8 0 5 4 6 1
27: 3 0 1 7 8 6 5 2 4
28: 2 1 4 8 5 7 6 0 3
29: 6 3 8 5 0 4 2 7 1
30: 5 0 2 8 7 3 1 4 6
31: 1 3 8 7 4 5 0 2 6
32: 2 4 0 8 5 6 1 3 7
`
