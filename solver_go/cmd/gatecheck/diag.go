package main

import (
	"fmt"
	"go/token"
	"path/filepath"
	"sort"
)

// diag 是一条处方式报错：规则号、模块根相对位置、事实、源头修法与禁止修法。
type diag struct {
	rule   string
	file   string
	line   int
	col    int
	fact   string
	fix    string
	forbid string
}

func (d diag) String() string {
	return fmt.Sprintf("[%s] %s:%d:%d | 事实: %s | 源头修法: %s | 禁止修法: %s",
		d.rule, d.file, d.line, d.col, d.fact, d.fix, d.forbid)
}

// sortDiags 按位置与规则排序并去掉两次类型检查各报一遍的同一条。
func sortDiags(ds []diag) []diag {
	seen := make(map[diag]bool, len(ds))
	out := make([]diag, 0, len(ds))
	for _, d := range ds {
		if !seen[d] {
			seen[d] = true
			out = append(out, d)
		}
	}
	sort.Slice(out, func(i, j int) bool {
		a, b := out[i], out[j]
		if a.file != b.file {
			return a.file < b.file
		}
		if a.line != b.line {
			return a.line < b.line
		}
		if a.col != b.col {
			return a.col < b.col
		}
		if a.rule != b.rule {
			return a.rule < b.rule
		}
		return a.fact < b.fact
	})
	return out
}

// place 是模块根相对的源码位置，也是跨两次类型检查合并事实的键。
type place struct {
	file string
	line int
	col  int
}

func (p place) String() string { return fmt.Sprintf("%s:%d:%d", p.file, p.line, p.col) }

func (p place) diag(rule, fact, fix, forbid string) diag {
	return diag{rule: rule, file: p.file, line: p.line, col: p.col, fact: fact, fix: fix, forbid: forbid}
}

// placeOf 把 fset 位置换成模块根相对路径（'/' 分隔）：取源文件的物理位置，不按 //line 指令改写，变异点按它定位源文件与偏移。
func placeOf(fset *token.FileSet, moduleDir string, pos token.Pos) place {
	p := fset.PositionFor(pos, false)
	return place{file: relPath(moduleDir, p.Filename), line: p.Line, col: p.Column}
}

// relPath 是 path 相对模块根 moduleDir 的路径（'/' 分隔）。两者都是同一口径的绝对物理路径：模块根在进入门禁处解析过符号链接
// （physicalPath），go list 给出的包目录与 WalkDir 遍历出的文件都在它下面，filepath.Rel 对两个绝对路径不会出错。
func relPath(moduleDir, path string) string {
	rel, _ := filepath.Rel(moduleDir, path)
	return filepath.ToSlash(rel)
}
