# 常用检查

在仓库根目录按需运行。日常和完整门禁见[开发入口](../../开发文档/README.md#质量治理入口)，导入环、死代码和失效路径见[检查基线](../checkup/README.md)。

## 台账与只读审计

```bash
.venv/bin/python -m tools.quality_gate_scan --strict
.venv/bin/python scripts/sync_debt_ledger.py check
.venv/bin/python -m tools.scan_constant_arguments
```

严格扫描覆盖全部规则文件。台账检查覆盖启动链及台账登记的现存文件，两者按路径、符号和异常处理分支序号核对。常量参数扫描只提供清理线索，改动前查[实际调用关系](symbol-locator.md)。

## 工作台

```bash
.venv/bin/python scripts/workbench/build.py
.venv/bin/python -m pytest tests/workbench/test_ui_refinement_node_contracts.py -q
```

Node 契约测试通过 `scripts/workbench/compile.cjs` 调用固定版本的 esbuild。改动展示或交互时另用真实浏览器连接本机服务，实际点击并检查页面、控制台、HTTP 5xx 和外网请求。
