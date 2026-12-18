package main

import (
	"fmt"
	"regexp"
	"slices"
	"strings"
	"testing"
)

// fieldWriteSrc 是 Run 里只对局部变量 s 执行 stmt 的夹具：每个字段单独一行、以一个制表符缩进声明，名字在夹具里唯一，其余代码不读
// 任何字段。hop 隐式嵌入 *row；holder 的 cells 在泛型 put 的两种实例下分别是数组与数组指针。
func fieldWriteSrc(stmt string) string {
	return `package eval

type row struct {
	owed int64
}

type mid struct {
	cost int64
}

type hop struct {
	*row
}

type state struct {
	before mid
	via hop
	ptr *mid
	grid [2]mid
	slots [4]int64
	arr [4]int64
	ptrArr *[4]int64
	i int
}

type holder[A any] struct {
	cells A
}

func put[A [4]int64 | *[4]int64](h *holder[A], x int64) {
	h.cells[2] = x
}

// Run 汇总。
func Run(x int64) int64 {
	var s state
` + stmt + `
	return x
}
`
}

// declaredField 是夹具 src 里字段 name 的声明位置（与读取事实同一口径的 file:line:col）及其行号；嵌入字段的位置在类型名上。
func declaredField(t *testing.T, file, src, name string) (string, int) {
	t.Helper()
	decl := regexp.MustCompile(`^\t\*?` + name + `\b`)
	for i, line := range strings.Split(src, "\n") {
		if decl.MatchString(line) {
			return fmt.Sprintf("%s:%d:%d", file, i+1, strings.Index(line, name)+1), i + 1
		}
	}
	t.Fatalf("夹具里找不到字段 %s 的声明", name)
	return "", 0
}

// TestStoredProjectionWritesReadOnlyDerefPrefix：写进按值存储的子位置（经按值字段选择与数组下标的投影）时，途经的外层字段只被写入、
// 不算读取，别处也没有读取就报 T4；为途中指针解引用读出的字段（显式指针字段、隐式嵌入的 *row、数组指针）照常算读取。作下标的字段、
// 切片表达式、取地址处截断，截断处以内的字段照常读出。泛型 put 的 h.cells[2] 按各自实例判定：cells 是数组时只写，是数组指针时读出。
// 每个字段先证位置登记过字段事实，再分别核对读取事实与这一行的未读 T4。
func TestStoredProjectionWritesReadOnlyDerefPrefix(t *testing.T) {
	const file = "internal/eval/eval.go"
	for _, tc := range []struct {
		name, stmt   string
		read, unread []string
	}{
		{"对照：右值读取", "\tx += s.before.cost + s.via.owed", []string{"before", "cost", "via", "row", "owed"}, nil},
		{"按值字段的字段赋值", "\ts.before.cost = x", nil, []string{"before", "cost"}},
		{"自增", "\ts.before.cost++", nil, []string{"before", "cost"}},
		{"range 的键", "\tfor s.before.cost = range x {\n\t}", nil, []string{"before", "cost"}},
		{"赋给 _", "\t_ = s.before.cost", nil, []string{"before", "cost"}},
		{"数组字段的常量下标", "\ts.slots[2] = x", nil, []string{"slots"}},
		{"作下标的字段照常读出", "\ts.slots[s.i] = x", []string{"i"}, []string{"slots"}},
		{"数组元素的字段", "\ts.grid[1].cost = x", nil, []string{"grid", "cost"}},
		{"切片表达式截断", "\ts.arr[:][0] = x", []string{"arr"}, nil},
		{"数组指针字段", "\ts.ptrArr[0] = x", []string{"ptrArr"}, nil},
		{"取地址截断", "\t(&s.before).cost = x", []string{"before"}, []string{"cost"}},
		{"显式指针字段", "\ts.ptr.cost = x", []string{"ptr"}, []string{"cost"}},
		{"隐式嵌入指针", "\ts.via.owed = x", []string{"via", "row"}, []string{"owed"}},
		{"泛型实例：数组", "\t_ = s\n\tput(&holder[[4]int64]{}, x)", nil, []string{"cells"}},
		{"泛型实例：数组指针", "\t_ = s\n\tput(&holder[*[4]int64]{}, x)", []string{"cells"}, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			patch := evalPatch(fieldWriteSrc(tc.stmt))
			src := patch[file]
			ds, static := staticDiags(t, writeModule(t, cleanFixture, patch))
			if !static.typed {
				t.Fatalf("夹具类型检查失败：\n%v", ds)
			}
			check := func(name string, read bool) {
				key, line := declaredField(t, file, src, name)
				if _, ok := static.facts.fields[key]; !ok {
					t.Fatalf("字段 %s 的位置 %s 没有登记字段事实，登记的有 %v", name, key, sortedKeys(static.facts.fields))
				}
				unread := "internal/eval 字段 " + name + " 在可达生产代码中没有任何右值读取（只写或未用）"
				reported := slices.Contains(factsAt(ds, "T4", file, line), unread)
				if static.facts.readFields[key] != read || reported == read {
					t.Errorf("%s：字段 %s 期望读取=%v，实际读取=%v、报未读=%v", tc.stmt, name, read, static.facts.readFields[key], reported)
				}
			}
			for _, name := range tc.read {
				check(name, true)
			}
			for _, name := range tc.unread {
				check(name, false)
			}
		})
	}
}
