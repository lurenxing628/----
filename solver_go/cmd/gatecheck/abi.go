package main

import (
	"debug/pe"
	"fmt"
	"strings"
)

// win7SystemDLLs 是 Win7 SP1/RTM 自带、aps-solver 允许静态导入的系统 DLL。
var win7SystemDLLs = map[string]bool{
	"kernel32.dll": true, "ws2_32.dll": true, "advapi32.dll": true, "ntdll.dll": true, "winmm.dll": true, "user32.dll": true,
}

// win8OnlyAPIs 是 Win8 及以后才有的系统函数；出现在导入表里 Win7 加载即失败。
var win8OnlyAPIs = []string{
	"GetSystemTimePreciseAsFileTime", "WaitOnAddress", "WakeByAddressSingle", "WakeByAddressAll",
	"ProcessPrng", "BCryptPrimitives", "CreateFile2", "VirtualAlloc2", "GetOverlappedResultEx",
}

// checkPE 用 debug/pe 核对 Win7 x64 控制台程序的 ABI：机器类型、OS/子系统版本不高于 6.1、
// 子系统为控制台、导入库都在 Win7 系统 DLL 白名单内、导入符号不含 Win8+ API。
func checkPE(exe string) ([]diag, string, error) {
	f, err := pe.Open(exe)
	if err != nil {
		return nil, "", err
	}
	defer f.Close()
	at := place{file: "cmd/aps-solver", line: 1, col: 1}
	abi := func(fact string) diag {
		return at.diag("ABI", fact, "回到 Win7 兼容版 Go 工具链与 GOOS=windows GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0 交付参数",
			"禁止改 PE 头字段、延迟加载或换文件名绕过 Win7 加载检查")
	}
	var out []diag
	if f.FileHeader.Machine != pe.IMAGE_FILE_MACHINE_AMD64 {
		out = append(out, abi(fmt.Sprintf("PE Machine 为 %#x，不是 AMD64(0x8664)", f.FileHeader.Machine)))
	}
	oh, ok := f.OptionalHeader.(*pe.OptionalHeader64)
	if !ok {
		out = append(out, abi("缺少 PE32+ 可选头"))
		return out, "ABI：缺少 PE32+ 可选头", nil
	}
	if !versionAtMost61(oh.MajorOperatingSystemVersion, oh.MinorOperatingSystemVersion) {
		out = append(out, abi(fmt.Sprintf("OperatingSystemVersion 为 %d.%d，高于 Win7 的 6.1",
			oh.MajorOperatingSystemVersion, oh.MinorOperatingSystemVersion)))
	}
	if !versionAtMost61(oh.MajorSubsystemVersion, oh.MinorSubsystemVersion) {
		out = append(out, abi(fmt.Sprintf("SubsystemVersion 为 %d.%d，高于 Win7 的 6.1",
			oh.MajorSubsystemVersion, oh.MinorSubsystemVersion)))
	}
	if oh.Subsystem != pe.IMAGE_SUBSYSTEM_WINDOWS_CUI {
		out = append(out, abi(fmt.Sprintf("Subsystem 为 %d，不是控制台程序(3)", oh.Subsystem)))
	}
	symbols, err := f.ImportedSymbols()
	if err != nil {
		return nil, "", err
	}
	// debug/pe 的 ImportedLibraries 对 PE 恒为空，导入库从 `函数:库` 形式的导入符号里取。
	libs := map[string]bool{}
	for _, sym := range symbols {
		name, lib, _ := strings.Cut(sym, ":")
		libs[strings.ToLower(lib)] = true
		for _, banned := range win8OnlyAPIs {
			if strings.EqualFold(name, banned) {
				out = append(out, abi("导入 Win8+ 系统函数 "+sym))
			}
		}
	}
	if len(libs) == 0 {
		out = append(out, abi("导入表为空，ABI 白名单核对没有命中任何导入库"))
	}
	names := sortedKeys(libs)
	for _, lib := range names {
		if !win7SystemDLLs[lib] {
			out = append(out, abi("导入 Win7 系统 DLL 白名单之外的库 "+lib))
		}
	}
	summary := fmt.Sprintf("ABI：Machine=%#x OS=%d.%d Subsystem=%d.%d/%d，导入库 %v，导入符号 %d 个",
		f.FileHeader.Machine, oh.MajorOperatingSystemVersion, oh.MinorOperatingSystemVersion,
		oh.MajorSubsystemVersion, oh.MinorSubsystemVersion, oh.Subsystem, names, len(symbols))
	return out, summary, nil
}

func versionAtMost61(major, minor uint16) bool {
	return major < 6 || (major == 6 && minor <= 1)
}
