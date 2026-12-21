# 查找函数和调用关系

在仓库根目录用宿主 Python 查本次改动涉及的符号。`whereis` 找定义，`callers` 查谁在调用，`callees` 查它调用了谁。

```bash
python3 -m tools.symbol_locator whereis compute_candidate_run
python3 -m tools.symbol_locator callers compute_candidate_run --deep
python3 -m tools.symbol_locator callees compute_candidate_run
```

同名符号用 `--at FILE:LINE` 指定源码位置。`--deep` 使用 SCIP 索引，可用 `python3 -m tools.symbol_locator build-index` 更新。查询默认检查静态调用图，源码变化或指定 `--rebuild` 时会重建。严格只读时直接查已有索引和源码。

区分已确定、同名歧义和动态引用。跨层契约还要查前端、测试、二进制协议、JSON 键和 SQL 列，并实际运行对应入口。
