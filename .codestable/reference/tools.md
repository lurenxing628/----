# 常用检查

在仓库根目录按需运行。日常和完整门禁见[开发入口](../../开发文档/README.md#质量治理入口)，导入环、死代码和失效路径见[检查基线](../checkup/README.md)。

## 台账与只读审计

```bash
.venv/bin/python -m tools.quality_gate_scan --strict
.venv/bin/python scripts/sync_debt_ledger.py check
.venv/bin/python -m tools.scan_constant_arguments
```

静默回退检查在严格扫描和台账检查中都覆盖全部规则文件，按路径、符号和异常处理分支序号核对。台账检查还会扫描登记在规则范围外的现存文件。常量参数扫描只提供清理线索，改动前查[实际调用关系](symbol-locator.md)。

## 工作台

```bash
.venv/bin/python scripts/workbench/build.py
.venv/bin/python -m tools.generate_workbench_terms_js --check
.venv/bin/python -m pytest tests/workbench/test_pure_js_contracts.py -q
```

Node 直接加载工作台的 JavaScript 模块，核对算法、词表和导出字段。改动展示或交互时另用真实浏览器连接本机服务，实际点击并检查页面、控制台、HTTP 5xx 和外网请求。
