package main

import (
	"os"
	"strings"
	"testing"
)

// panicText 运行 f，返回它 panic 的文案；f 正常返回即判失败。
func panicText(t *testing.T, f func()) string {
	t.Helper()
	var recovered any
	func() {
		defer func() { recovered = recover() }()
		f()
	}()
	text, ok := recovered.(string)
	if !ok {
		t.Fatalf("期望以文案 panic，实际 recover 得到 %#v", recovered)
	}
	return text
}

// withEnums 在本测试期间把协议表的枚举换成 defs。
func withEnums(t *testing.T, defs ...enumDef) {
	t.Helper()
	saved := enums
	enums = defs
	t.Cleanup(func() { enums = saved })
}

func probeEnum(values ...int) enumDef {
	def := enumDef{goType: "Probe"}
	for _, v := range values {
		def.values = append(def.values, enumValue{goName: "Probe", pyName: "PROBE", value: v})
	}
	return def
}

// 重复编号与缺口同时出现时跨度恰好等于取值个数，只靠跨度判连续会漏判；乱序的合法枚举照常返回最小、最大值。
func TestEnumRangeRejectsDuplicateValuesThatHideAGap(t *testing.T) {
	withEnums(t, probeEnum(1, 1, 3))
	if text := panicText(t, func() { enumRange("Probe") }); !strings.Contains(text, "枚举 Probe 的取值必须是互不重复的 u8") {
		t.Fatalf("panic 文案 = %q", text)
	}
	withEnums(t, probeEnum(2, 1, 3))
	if low, high := enumRange("Probe"); low.value != 1 || high.value != 3 {
		t.Fatalf("enumRange = %d..%d，期望 1..3", low.value, high.value)
	}
}

// 没有合法零值的枚举字段不能给空值默认，排在带默认值的字段之后 Python 无法表达，生成期就拒绝。
func TestRequestTupleRejectsZerolessEnumAfterDefaults(t *testing.T) {
	withEnums(t, probeEnum(1, 2))
	m := &message{name: "ProbeRequest", fields: []field{
		{name: "Count", kind: kindU32},
		{name: "Mode", kind: kindU8, named: "Probe"},
	}}
	text := panicText(t, func() { (&pyEmitter{}).requestTuple(m) })
	if !strings.Contains(text, "ProbeRequest 的枚举字段 Mode 没有合法零值，必须排在带默认值的字段之前") {
		t.Fatalf("panic 文案 = %q", text)
	}
}

// 真实协议表：评估模式从 1 起编号，EvalRequest 首参必填；投影请求首参是普通整数、模式有零值，照旧以空值为默认。
func TestGeneratedRequestTuplesDefaultOnlyFieldsWithAZeroValue(t *testing.T) {
	py := string(generatePython(schemaHash(), collectRows()))
	for _, tc := range []struct {
		class  string
		fields []string
	}{
		{"EvalRequest", []string{"    mode: int", "    machine_count: int = 0"}},
		{"ProjectRequest", []string{"    output_mask: int = 0", "    mode: int = 0"}},
	} {
		head := "\nclass " + tc.class + "(NamedTuple):\n"
		i := strings.Index(py, head)
		if i < 0 {
			t.Fatalf("生成的 Python 缺少 %s", tc.class)
		}
		lines := strings.SplitN(py[i+len(head):], "\n", len(tc.fields)+1)
		for j, want := range tc.fields {
			if lines[j] != want {
				t.Fatalf("%s 第 %d 个字段 = %q，期望 %q", tc.class, j+1, lines[j], want)
			}
		}
	}
}

// 生成物逐字节核对：缺失或内容不同都判为不一致，写入后一致。
func TestCheckAndWriteCompareOutputsByteForByte(t *testing.T) {
	path := t.TempDir() + "/wire_codec.py"
	present := output{path: path, content: []byte("a = 1\n")}
	if upToDate(present) {
		t.Fatalf("缺失的应有生成物应判为不一致")
	}
	if err := write(present); err != nil || !upToDate(present) {
		t.Fatalf("写入后应一致：err=%v", err)
	}
	if err := os.WriteFile(path, []byte("a = 2\n"), 0o644); err != nil || upToDate(present) {
		t.Fatalf("内容不同应判为不一致：err=%v", err)
	}
}
