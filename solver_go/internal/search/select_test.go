package search

import "testing"

// archiveStep 是档案收的一次真实解码与收下后的期望：changed/improved 是 add 的结论，selected 是各方向（目标序）选中的解码（按步骤名）。
type archiveStep struct {
	name     string
	dc       decodedCard
	changed  [dirCount]bool
	improved [dirCount]bool
	selected [dirCount]string
}

// runArchive 逐步把 steps 的解码收进一个空档案，核对每一步的变化、严格改进与各方向选中条目。
func runArchive(t *testing.T, scenario string, steps []archiveStep) {
	t.Helper()
	var ar archive
	if _, ok := ar.selected(0); ok {
		t.Fatalf("%s：空档案不应有选中条目", scenario)
	}
	seqOf := map[string]uint32{}
	for _, st := range steps {
		seqOf[st.name] = st.dc.found.a.seq
		changed, improved := ar.add(&st.dc.found)
		var sel, want [dirCount]uint32
		for d := range dirCount {
			got, ok := ar.selected(d)
			if !ok {
				t.Fatalf("%s/%s：方向 %d 没有选中条目", scenario, st.name, d)
			}
			sel[d], want[d] = got.a.seq, seqOf[st.selected[d]]
		}
		if changed != st.changed || improved != st.improved || sel != want {
			t.Fatalf("%s/%s：变化 %v 改进 %v 选中 %v，期望 %v %v %v（%v）", scenario, st.name, changed, improved, sel, st.changed,
				st.improved, want, st.selected)
		}
	}
}

// TestArchiveSelectionByScope：档案按评分范围选择，逐步收真实解码（样例车间见 shops_test.go，主目标最少超期，方向超期/拖期/换
// 型）。没有完整解时选覆盖最大的不完整范围（工序数优先、再完整批次数，同大先到者留）；同一范围内分量已知者按本方向评分取最优，同
// 分不替换；完整解压过一切不完整解，之后不完整解不再看；本帧分量未知时同一范围不比较，取覆盖最大范围的首个解码。
func TestArchiveSelectionByScope(t *testing.T) {
	all, none := [dirCount]bool{true, true, true}, [dirCount]bool{}
	same := func(name string) [dirCount]string { return [dirCount]string{name, name, name} }

	s, r := chassisSolver(t, partialShop())
	runArchive(t, "不完整范围", []archiveStep{
		{"4 道 3 批", decodeOrder(&s, &r, 2, 0, 3, 1, 4), all, none, same("4 道 3 批")},
		{"4 道 4 批：完整批次更多更宽", decodeOrder(&s, &r, 4, 2, 0, 3, 1), all, none, same("4 道 4 批：完整批次更多更宽")},
		{"5 道 3 批：工序更多更宽", decodeOrder(&s, &r, 4, 2, 1, 3, 0), all, none, same("5 道 3 批：工序更多更宽")},
		{"4 道 4 批再来：工序更少不更宽", decodeOrder(&s, &r, 2, 0, 4, 3, 1), none, none, same("5 道 3 批：工序更多更宽")},
		{"5 道 3 批另一范围：后到不选", decodeOrder(&s, &r, 4, 1, 0, 3, 2), none, none, same("5 道 3 批：工序更多更宽")},
		{"同范围跨度更短：三方向都改进", decodeOrder(&s, &r, 2, 1, 4, 3, 0), all, all, same("同范围跨度更短：三方向都改进")},
		{"同范围同分不替换", decodeOrder(&s, &r, 4, 1, 2, 3, 0), none, none, same("同范围跨度更短：三方向都改进")},
		{"同范围更差", decodeOrder(&s, &r, 2, 4, 1, 3, 0), none, none, same("同范围跨度更短：三方向都改进")},
		{"6 道 4 批：更宽不算改进", decodeOrder(&s, &r, 4, 3, 1, 2, 0), all, none, same("6 道 4 批：更宽不算改进")},
	})

	sc, rc := chassisSolver(t, completableShop())
	runArchive(t, "完整解", []archiveStep{
		{"不完整", decodeOrder(&sc, &rc, 3, 2, 4, 1, 0), all, none, same("不完整")},
		{"完整：超期 1", decodeOrder(&sc, &rc, 2, 1, 0, 4, 3), all, none, same("完整：超期 1")},
		{"之后的不完整不看", decodeOrder(&sc, &rc, 3, 2, 1, 4, 0), none, none, same("完整：超期 1")},
		{"超期与拖期更好、换型更差", decodeOrder(&sc, &rc, 2, 0, 3, 1, 4), [dirCount]bool{true, true, false},
			[dirCount]bool{true, true, false}, [dirCount]string{"超期与拖期更好、换型更差", "超期与拖期更好、换型更差", "完整：超期 1"}},
		{"只换型方向更好", decodeOrder(&sc, &rc, 2, 0, 4, 1, 3), [dirCount]bool{false, false, true},
			[dirCount]bool{false, false, true}, [dirCount]string{"超期与拖期更好、换型更差", "超期与拖期更好、换型更差", "只换型方向更好"}},
		{"完整同分不替换", decodeOrder(&sc, &rc, 0, 2, 3, 1, 4), none, none,
			[dirCount]string{"超期与拖期更好、换型更差", "超期与拖期更好、换型更差", "只换型方向更好"}},
	})

	su, ru := chassisSolver(t, unknownShop())
	runArchive(t, "分量未知", []archiveStep{
		{"首个", decodeOrder(&su, &ru, 2, 0, 3, 1, 4), all, none, same("首个")},
		{"同范围不竞争", decodeOrder(&su, &ru, 0, 2, 3, 1, 4), none, none, same("首个")},
		{"更宽", decodeOrder(&su, &ru, 4, 2, 1, 3, 0), all, none, same("更宽")},
		{"同范围跨度更短也不看", decodeOrder(&su, &ru, 2, 1, 4, 3, 0), none, none, same("更宽")},
	})
}
