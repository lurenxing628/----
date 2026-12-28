package main

import (
	"bytes"
	"encoding/binary"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

// TestRunResolvesRelativeGoPath：在模块根运行门禁、-go 写成相对路径 ../sdk/go（sdk 是指向工具链 bin 目录的符号链接，与模块根同级）
// 时，入口先按当前工作目录解析出绝对路径：在金丝雀临时副本里启动的 go 子进程照样找得到它，干净夹具全程通过。
func TestRunResolvesRelativeGoPath(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("Windows 上创建符号链接需要额外权限")
	}
	module := writeModule(t, cleanFixture, nil)
	goBin := goBinary(t)
	if err := os.Symlink(filepath.Dir(goBin), filepath.Join(filepath.Dir(module), "sdk")); err != nil {
		t.Fatal(err)
	}
	rel := filepath.Join("..", "sdk", filepath.Base(goBin))
	t.Chdir(module)
	var stdout, stderr bytes.Buffer
	if code := run([]string{"-go", rel}, &stdout, &stderr); code != 0 || !strings.Contains(stdout.String(), "[gatecheck] 通过") {
		t.Fatalf("-go %s 应在干净夹具上通过，退出码 %d\nstdout:\n%s\nstderr:\n%s", rel, code, stdout.String(), stderr.String())
	}
}

func TestRunCheckPEFlag(t *testing.T) {
	exe := buildWindowsExe(t)
	var stdout, stderr bytes.Buffer
	if code := run([]string{"-check-pe", exe}, &stdout, &stderr); code != 0 ||
		!strings.Contains(stdout.String(), "ABI：") || !strings.Contains(stdout.String(), "[gatecheck] 通过") {
		t.Fatalf("-check-pe 合法 Win7 exe 应返回 0，得到 %d\nstdout:\n%s\nstderr:\n%s", code, stdout.String(), stderr.String())
	}
	bad, err := os.ReadFile(exe)
	if err != nil {
		t.Fatal(err)
	}
	opt := int(binary.LittleEndian.Uint32(bad[0x3c:])) + 24
	binary.LittleEndian.PutUint16(bad[opt+40:], 10)
	binary.LittleEndian.PutUint16(bad[opt+42:], 0)
	badExe := filepath.Join(t.TempDir(), "bad.exe")
	if err := os.WriteFile(badExe, bad, 0o644); err != nil {
		t.Fatal(err)
	}
	stdout.Reset()
	stderr.Reset()
	if code := run([]string{"-check-pe", badExe}, &stdout, &stderr); code != 1 || !strings.Contains(stdout.String(), "[ABI]") {
		t.Fatalf("-check-pe 坏 OS 版本应返回 1 并报 [ABI]，得到 %d\nstdout:\n%s\nstderr:\n%s", code, stdout.String(), stderr.String())
	}
	for _, args := range [][]string{
		{"-check-pe", exe, "-go", "go"},
		{"-check-pe", exe, "-mutate"},
		{"-check-pe", filepath.Join(t.TempDir(), "missing.exe")},
	} {
		stdout.Reset()
		stderr.Reset()
		if code := run(args, &stdout, &stderr); code != 2 || stderr.Len() == 0 {
			t.Fatalf("%v 应返回 2 并输出 stderr，得到 %d\nstderr:\n%s", args, code, stderr.String())
		}
	}
}
