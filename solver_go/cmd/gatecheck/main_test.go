package main

import (
	"bytes"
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
