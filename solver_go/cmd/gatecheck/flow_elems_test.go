package main

// elemPatch：下标、切片表达式与 range 经同一个元素位置读容器：数组、指向数组的指针、切片与 map 的下标，数组、指向数组的指针与
// 切片的切片表达式，range 切片、数组、指向数组的指针、map 的键与值和通道，装进去的类型都流进 use。map 的值不流进键，range 切片的
// 下标不带元素：只装在 map 值里的 notKey、只装在切片元素里的 notIndex 的 mark 报 T3；字符串的下标、切片与 range 没有元素位置。
var elemPatch = map[string]string{"cmd/aps-solver/main.go": solverMain("", flowMarker+`
type (
	ixArr    struct{}
	ixPtr    struct{}
	ixSlice  struct{}
	ixMap    struct{}
	slArr    struct{}
	slPtr    struct{}
	slSlice  struct{}
	rgSlice  struct{}
	rgArr    struct{}
	rgPtr    struct{}
	rgKey    struct{}
	rgVal    struct{}
	rgChan   struct{}
	notKey   struct{}
	notIndex struct{}
)

func (ixArr) mark() int    { return 1 }
func (ixPtr) mark() int    { return 2 }
func (ixSlice) mark() int  { return 3 }
func (ixMap) mark() int    { return 4 }
func (slArr) mark() int    { return 5 }
func (slPtr) mark() int    { return 6 }
func (slSlice) mark() int  { return 7 }
func (rgSlice) mark() int  { return 8 }
func (rgArr) mark() int    { return 9 }
func (rgPtr) mark() int    { return 10 }
func (rgKey) mark() int    { return 11 }
func (rgVal) mark() int    { return 12 }
func (rgChan) mark() int   { return 13 }
func (notKey) mark() int   { return 14 } // want T3
func (notIndex) mark() int { return 15 } // want T3
`, `	arr := [1]any{ixArr{}}
	n := use(arr[0])
	pa := &[1]any{ixPtr{}}
	n += use(pa[0])
	sl := []any{ixSlice{}}
	n += use(sl[0])
	mp := map[string]any{"a": ixMap{}}
	n += use(mp["a"])
	sa := [1]any{slArr{}}
	n += use(sa[:][0])
	sp := &[1]any{slPtr{}}
	n += use(sp[:][0])
	ss := []any{slSlice{}}
	n += use(ss[:1][0])
	for _, v := range []any{rgSlice{}} {
		n += use(v)
	}
	for _, v := range [1]any{rgArr{}} {
		n += use(v)
	}
	for _, v := range &[1]any{rgPtr{}} {
		n += use(v)
	}
	for k, v := range map[any]any{rgKey{}: rgVal{}} {
		n += use(k) + use(v)
	}
	ch := make(chan any, 1)
	ch <- rgChan{}
	close(ch)
	for v := range ch {
		n += use(v)
	}
	for k := range map[any]any{1: notKey{}} {
		n += use(k)
	}
	for i := range []any{notIndex{}} {
		n += use(i)
	}
	s := "ab"
	for _, r := range s[:1] {
		n += int(r) + int(s[0])
	}`, "n < 0")}
