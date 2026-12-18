"""运行档案的宿主键表：候选业务字段、来源字段与共同优化过程版本。

排产写候选工件与保存的优化过程、工作台读它们都按这里的键表与版本，各自不另写一份。
"""

# 保存的共同优化过程（排产计算由 ``CMD_SOLVE`` 过程表一步组装）的版本；读取边界只认这一版。
UNIFIED_PROCESS_VERSION = "unified-optimization-process-v2"

# 统一搜索的每张候选都记录的业务事实：候选工件与公开候选卡都带这几项。``first_found_seq`` 是 Go 卡头的首次发现解码序号。
BUSINESS_FIELDS = ("representative_objectives", "evaluations", "origin", "first_found_seq")
# 候选来源（Go 卡头）：搜索目标、阶段、排序策略、派工方式与派工规则令牌（批次序派工为 ``None``）。
ORIGIN_FIELDS = ("search_objective", "phase", "strategy", "dispatch_mode", "dispatch_rule")
