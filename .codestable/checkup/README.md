# 检查基线

`*_baseline.json` 记录各扫描器已知的问题。处理新增告警先看源码和调用方，修复后按对应工具的说明收紧基线。`latest/` 下的索引可在本机重建。

在仓库根目录执行常用检查。

```bash
.venv/bin/python -m tools.scan_dead_path_literals --fail-on-new
.venv/bin/python -m tools.scan_dead_code_islands --mode quick --fail-on-new
.venv/bin/python -m tools.scan_import_cycles --all-scopes --fail-on-new-cycle
```

完整命令见[质量治理入口](../../开发文档/README.md#质量治理入口)。
