"""Python 宿主一侧的 aps-solver 二进制帧编解码：编码请求、解码响应。

由 solver_go/cmd/wiregen 按唯一一张协议表生成，不要手改；改协议改 wiregen 的协议表，在 solver_go 目录运行
``go run ./cmd/wiregen`` 重新生成，``go run ./cmd/wiregen --check`` 核对生成物与协议表一致。
"""

from __future__ import annotations

import struct
from typing import Any, Iterable, Iterator, List, NamedTuple, Sequence, Tuple

WIRE_SCHEMA_HASH = 0x87bc9fc3c07da84a
REQUEST_HEADER_SIZE = 20
RESPONSE_HEADER_SIZE = 24
MAX_WIRE_BODY_BYTES = 67108864

CMD_SHUTDOWN = 0
CMD_PREFLIGHT = 1
CMD_SOLVE = 2
CMD_EVALUATE = 3
CMD_PROJECT = 4

FRAME_OK = 0
FRAME_ADMISSION_REJECTED = 1
FRAME_SOLVE_PROGRESS = 2

REJECT_MALFORMED_BODY = 1
REJECT_INVALID_OUTPUT_MASK = 2
REJECT_INVALID_MODE = 3
REJECT_INVALID_WINDOW = 4
REJECT_INVALID_DOWNTIME_ROW = 5
REJECT_INVALID_TASK_ROW = 6
REJECT_INVALID_GANTT_TASK = 7
REJECT_INVALID_GANTT_PREDECESSOR = 8
REJECT_INVALID_GANTT_SEGMENT = 9
REJECT_CYCLIC_GANTT_DEPENDENCIES = 10
REJECT_INVALID_CALENDAR_HORIZON = 11
REJECT_INVALID_PERIOD_SET = 12
REJECT_INVALID_CALENDAR_DAY = 13
REJECT_INVALID_PERSONAL_DAY = 14
REJECT_INVALID_SHIFT_PROFILE = 15
REJECT_INVALID_SHIFT_DAY = 16
REJECT_INVALID_CALENDAR_MACHINE = 17
REJECT_INVALID_CALENDAR_OPERATOR = 18
REJECT_INVALID_CAL_DAY_POLICY_QUERY = 19
REJECT_INVALID_CAL_DAY_PROJECTION_QUERY = 20
REJECT_INVALID_ARRANGEMENT = 21
REJECT_INVALID_RC_WINDOW = 22
REJECT_INVALID_RC_ROW = 23
REJECT_INVALID_RC_MACHINE_TYPE = 24
REJECT_INVALID_RC_AUTHORIZATION = 25
REJECT_INVALID_RC_SKILL = 26
REJECT_INVALID_OCC_SOURCE = 27
REJECT_INVALID_OCC_ROW = 28
REJECT_INVALID_OCC_SUBJECT = 29
REJECT_INVALID_OCC_QUERY = 30
REJECT_INVALID_CHG_ARRANGEMENT = 31
REJECT_INVALID_CHG_SCAN = 32
REJECT_INVALID_CHG_SCOPE_OPERATION = 33
REJECT_INVALID_DELIVERY_BATCH = 34
REJECT_INVALID_DELIVERY_OPERATION = 35
REJECT_INVALID_DELIVERY_MEMBER = 36
REJECT_INVALID_DELIVERY_PAIR = 37
REJECT_INVALID_OVERDUE_MEMBER = 38
REJECT_INVALID_EVAL_QUAL_QUERY = 39
REJECT_INVALID_EVAL_QUAL_OPERATORS = 40
REJECT_INVALID_EVAL_DUR_QUERY = 41
REJECT_INVALID_EVAL_DOWNTIME_QUERY = 42
REJECT_INVALID_EVAL_PRED_EDGE = 43
REJECT_INVALID_EVAL_SPLIT_GROUP = 44
REJECT_INVALID_EVAL_OCC_INTERVAL = 45
REJECT_INVALID_EVAL_OCC_HOLDER = 46
REJECT_INVALID_EVAL_OCC_CHECK = 47
REJECT_INVALID_EVAL_ADOPT_SEGMENT = 48
REJECT_INVALID_EVAL_ADJUSTMENT = 49
REJECT_INVALID_EVAL_CASCADE_ROW = 50
REJECT_INVALID_EVAL_CASCADE_OP = 51
REJECT_INVALID_EVAL_CASCADE_PRED = 52
REJECT_INVALID_PF_OP = 53
REJECT_INVALID_PF_PRED = 54
REJECT_INVALID_PF_CHAIN = 55
REJECT_INVALID_PF_LEDGER = 56
REJECT_INVALID_PF_FROZEN_SEGMENT = 57
REJECT_INVALID_PF_CYCLE = 58
REJECT_INVALID_PF_SEED = 59
REJECT_INVALID_PF_OUTSIDE = 60
REJECT_INVALID_PF_UNPROVEN = 61
REJECT_INVALID_SOLVE_BATCH = 62
REJECT_INVALID_SOLVE_OP = 63
REJECT_INVALID_SOLVE_PRED = 64
REJECT_INVALID_SOLVE_EXT_GROUP = 65
REJECT_INVALID_SOLVE_SEED = 66
REJECT_INVALID_SOLVE_SEED_SEG = 67
REJECT_INVALID_SOLVE_OUTSIDE = 68
REJECT_INVALID_SOLVE_CHANGEOVER_BG = 69
REJECT_SOLVE_RESOURCE_UNAVAILABLE = 70
REJECT_INVALID_SOLVE_FILL = 71
REJECT_INVALID_SOLVE_UNPROVEN = 72
REJECT_INVALID_SOLVE_AUTHORIZATION = 73
REJECT_INVALID_DELAY_SOURCE_MEMBER = 74
REJECT_INVALID_DELAY_TARGET = 75
REJECT_INVALID_DELAY_NODE = 76
REJECT_INVALID_DELAY_NODE_SEGMENT = 77
REJECT_INVALID_DELAY_PREDECESSOR = 78
REJECT_INVALID_DELAY_GATE = 79
REJECT_CYCLIC_DELAY_DEPENDENCIES = 80

PROJECT_MODE_MACHINE_WINDOW_SUMMARY = 0
PROJECT_MODE_TASK_INTERSECTION_SCAN = 1
PROJECT_MODE_GANTT_CRITICAL_CHAIN = 2

GANTT_EDGE_PROCESS = 0
GANTT_EDGE_MACHINE = 1
GANTT_EDGE_OPERATOR = 2

CAL_TYPE_WORKDAY = 0
CAL_TYPE_HOLIDAY = 1
CAL_TYPE_WEEKEND = 2

CAL_STATE_WORKING = 0
CAL_STATE_REST = 1
CAL_STATE_INVALID = 2

CAL_PROV_WORK_CALENDAR = 0
CAL_PROV_DOMAIN_DEFAULT = 1
CAL_PROV_WORK_CALENDAR_SHIFT = 2
CAL_PROV_DOMAIN_DEFAULT_SHIFT = 3
CAL_PROV_PERSONAL = 4

CAL_RESOURCE_MISSING = 0
CAL_RESOURCE_ACTIVE = 1
CAL_RESOURCE_INACTIVE = 2

CAL_SHIFT_NONE = 0
CAL_SHIFT_PROFILE = 1
CAL_SHIFT_INVALID = 2

CAL_SUBJECT_GLOBAL = 0
CAL_SUBJECT_MACHINE = 1
CAL_SUBJECT_OPERATOR = 2

RC_ISSUE_CALENDAR_UNAVAILABLE = 1
RC_ISSUE_MACHINE_DOWNTIME = 2
RC_ISSUE_NOT_AUTHORIZED = 3
RC_ISSUE_NOT_QUALIFIED = 4
RC_ISSUE_OUTSIDE_CALENDAR = 5
RC_ISSUE_RESOURCE_INACTIVE = 6
RC_ISSUE_RESOURCE_MISSING = 7
RC_ISSUE_WORK_TYPE_MISMATCH = 8
RC_ISSUE_WORK_TYPE_UNKNOWN = 9

OCC_GRAIN_WINDOW = 0
OCC_GRAIN_SHIFT = 1

OCC_PERIOD_WORK = 0
OCC_PERIOD_REST = 1
OCC_PERIOD_UNKNOWN = 2

OCC_SPAN_CALENDAR = 0
OCC_SPAN_RESERVATION = 1

CHG_ARRANGEMENT_RESERVATION = 0
CHG_ARRANGEMENT_ROW_ACTUAL = 1
CHG_ARRANGEMENT_BACKGROUND = 2

CHG_SCAN_COMPLETE = 0
CHG_SCAN_PARTIAL = 1
CHG_SCAN_UNAVAILABLE = 2

CHG_CONFLICT_EXCLUDED = 0
CHG_CONFLICT_CONFIRMED = 1
CHG_CONFLICT_UNKNOWN = 2

DLV_BATCH_COVERAGE = 0
DLV_BATCH_SETTLED = 1

DLV_DUE_SPECIFIED = 0
DLV_DUE_UNSPECIFIED = 1
DLV_DUE_INVALID = 2

DLV_COMPLETION_COMPLETE = 0
DLV_COMPLETION_DEFERRED = 1
DLV_COMPLETION_INCOMPLETE = 2
DLV_COMPLETION_UNKNOWN = 3

DLV_SOURCE_PLANNED = 0
DLV_SOURCE_COMPLETED_ACTUAL = 1
DLV_SOURCE_CLOSED_OUT_ACTUAL = 2

DLV_RISK_ON_TIME = 0
DLV_RISK_OVERDUE = 1
DLV_RISK_UNKNOWN = 2
DLV_RISK_NOT_APPLICABLE = 3

DLV_SUMMARY_NOT_APPLICABLE = 0
DLV_SUMMARY_COMPLETE = 1
DLV_SUMMARY_PARTIAL = 2
DLV_SUMMARY_UNAVAILABLE = 3

DLV_OVERDUE_ACTUAL = 0
DLV_OVERDUE_PLANNED = 1
DLV_OVERDUE_INVALID_DUE = 2
DLV_OVERDUE_UNSCHEDULED = 3

DELAY_ROLE_PLANNED = 0
DELAY_ROLE_RETAINED = 1
DELAY_ROLE_PAUSED = 2
DELAY_ROLE_CONTINUATION = 3
DELAY_ROLE_ACTUAL = 4
DELAY_ROLE_EXTERNAL = 5
DELAY_ROLE_EXTERNAL_FIXED = 6
DELAY_ROLE_WIP_UNPROVEN = 7
DELAY_ROLE_EXTERNAL_ACTUAL = 8

DELAY_GATE_READY = 0
DELAY_GATE_MATERIAL = 1
DELAY_GATE_PAUSE = 2
DELAY_GATE_FIXED = 3

DELAY_PHASE_GAP = 0
DELAY_PHASE_PLANNED_WORKING = 1
DELAY_PHASE_PLANNED_NON_WORKING = 2
DELAY_PHASE_PLANNED_CALENDAR_UNKNOWN = 3
DELAY_PHASE_ACTUAL_OCCUPIED = 4
DELAY_PHASE_CONTINUATION = 5
DELAY_PHASE_EXTERNAL_CYCLE = 6
DELAY_PHASE_UNRESOLVED = 7

DELAY_PROOF_INSUFFICIENT_BEFORE_BARRIER = 0
DELAY_PROOF_SUFFICIENT_CAPACITY = 1

DELAY_FOCUS_FINISH = 0
DELAY_FOCUS_PROCESS = 1
DELAY_FOCUS_MACHINE = 2
DELAY_FOCUS_OPERATOR = 3
DELAY_FOCUS_DOWNTIME = 4
DELAY_FOCUS_GATE = 5
DELAY_FOCUS_INTEGRITY = 6

EVAL_MODE_CASCADE_DRAG = 1
EVAL_MODE_REBASE_REPLAY = 2
EVAL_MODE_VALIDATE_ONLY = 3

QUAL_PLANNED = 0
QUAL_PROTECTED = 1
QUAL_EXTERNAL = 2

DUR_SUBJECT_EXTERNAL = 0
DUR_SUBJECT_GLOBAL = 1
DUR_SUBJECT_OPERATOR = 2

PRED_PRESENT = 0
PRED_INACTIVE = 1
PRED_MISSING = 2

OCC_ROLE_TRIAL_PLANNED = 0
OCC_ROLE_TRIAL_ACTUAL = 1
OCC_ROLE_OUTSIDE_PLANNED = 2
OCC_ROLE_OUTSIDE_ACTUAL = 3
OCC_ROLE_ACTUAL = 4

OCC_HOLD_RELEASE = 0
OCC_HOLD_INTERVAL = 1

VIOLATION_MACHINE_MISSING = 0
VIOLATION_OPERATOR_MISSING = 1
VIOLATION_OPERATOR_SKILL_MISSING = 2
VIOLATION_MACHINE_AUTHORIZATION_MISSING = 3
VIOLATION_MACHINE_IDENTITY_MISSING = 4
VIOLATION_OPERATOR_IDENTITY_MISSING = 5
VIOLATION_EXTERNAL_INTERNAL_RESOURCE = 6
VIOLATION_PREDECESSOR_MISSING = 7
VIOLATION_PREDECESSOR_INACTIVE = 8
VIOLATION_PRECEDENCE = 9
VIOLATION_EXTERNAL_GROUP_SPLIT = 10
VIOLATION_MACHINE_OVERLAP = 11
VIOLATION_OPERATOR_OVERLAP = 12
VIOLATION_EXECUTION_RESOURCE_OVERLAP = 13
VIOLATION_EXECUTION_RELEASE_UNKNOWN = 14
VIOLATION_EXECUTION_INTERVAL_UNKNOWN = 15
VIOLATION_EXECUTION_RESOURCE_UNKNOWN = 16

DUR_MATCHES = 0
DUR_CONFLICT = 1
DUR_UNPROVEN = 2

ADJUST_APPLIED = 0
ADJUST_CALENDAR_UNPROVEN = 1
ADJUST_POINT_CALENDAR_CONFLICT = 2

CASCADE_BLOCK_ROW_REJECTED = 0
CASCADE_BLOCK_CALENDAR_UNPROVEN = 1
CASCADE_BLOCK_UNARRANGED_STARTED = 2
CASCADE_BLOCK_ROW_STARTED = 3

PREFLIGHT_MODE_EVALUATE = 1
PREFLIGHT_MODE_DIAGNOSE_SKIPPED = 2

PF_ELIGIBLE = 0
PF_AUTO_ASSIGN_REQUIRED = 1
PF_SKIPPED = 2
PF_BLOCKED = 3
PF_PROTECTED = 4

PF_SEED_BATCH_PINNED = 0
PF_SEED_FREEZE_WINDOW = 1

PF_LEDGER_UNRESOLVED = 0
PF_LEDGER_COMPLETED = 1
PF_LEDGER_CONFIRMED_UNRESOLVED = 2
PF_LEDGER_CONTINUATION = 3
PF_LEDGER_PAUSED = 4

PF_ADMIT_INTERVAL_UNKNOWN = 0
PF_ADMIT_MISSING_MACHINE_POOL = 1
PF_ADMIT_NO_OPERATOR_COMBINATION = 2
PF_ADMIT_PREDECESSOR_EXCLUDED = 3

PF_SEED_CYCLE_CONFLICT = 0
PF_SEED_BEFORE_RUN_START = 1
PF_SEED_PREDECESSOR_FINISH = 2
PF_SEED_RESOURCE_INVALID = 3
PF_SEED_BEFORE_READY_DATE = 4
PF_SEED_MATERIAL_LATE = 5
PF_SEED_DOWNTIME_CONFLICT = 6
PF_SEED_POINT_CONFLICT = 7
PF_SEED_CALENDAR_UNPROVEN = 8
PF_SEED_CALENDAR_CONFLICT = 9
PF_SEED_OPERATION_EXCLUDED = 10

FIXED_BASIS_ACTUAL = 0
FIXED_BASIS_PAUSED = 1
FIXED_BASIS_MERGED_EXTERNAL_GROUP = 2
FIXED_BASIS_BATCH_PINNED = 3
FIXED_BASIS_HOLD_WINDOW = 4
FIXED_BASIS_BASELINE_FILL = 5

PF_FINISH_COMPLETED = 0
PF_FINISH_CONTINUATION = 1
PF_FINISH_MERGED_EXTERNAL = 2
PF_FINISH_BATCH_PINNED = 3
PF_FINISH_HOLD_WINDOW = 4

PF_HARD_INTERVAL_UNKNOWN = 0
PF_HARD_MISSING_MACHINE_POOL = 1
PF_HARD_NO_OPERATOR_COMBINATION = 2
PF_HARD_FIXED_SUCCESSOR_DEADLINE = 3
PF_HARD_CALENDAR_NO_WORKING_TIME = 4

SOLVE_DISPATCH_BATCH_ORDER = 1
SOLVE_DISPATCH_SGS = 2

SOLVE_SORT_PRIORITY = 1
SOLVE_SORT_DUE = 2
SOLVE_SORT_WEIGHTED = 3
SOLVE_SORT_FIFO = 4

SOLVE_RULE_SLACK = 1
SOLVE_RULE_CR = 2
SOLVE_RULE_ATC = 3

SOLVE_PRIORITY_CRITICAL = 0
SOLVE_PRIORITY_URGENT = 1
SOLVE_PRIORITY_NORMAL = 2

SOLVE_COMPLETE = 1
SOLVE_PARTIAL_KNOWN = 2
SOLVE_PARTIAL_UNKNOWN = 3

SOLVE_FAIL_SCHEDULE_WINDOW_EXCEEDED = 1
SOLVE_FAIL_FIXED_SUCCESSOR_DEADLINE = 2
SOLVE_FAIL_CALENDAR_NO_WORKING_TIME = 3
SOLVE_FAIL_AUTO_ASSIGN_WINDOW_BLOCKED = 4
SOLVE_FAIL_SKIPPED_AFTER_BATCH_FAILURE = 5
SOLVE_FAIL_GRAPH_BLOCKED_AFTER_FAILURE = 6
SOLVE_FAIL_GRAPH_FIXED_SUCCESSOR_ORDER_CONFLICT = 7

SOLVE_ALGO_GREEDY = 1
SOLVE_ALGO_IMPROVE = 2

SOLVE_DEPTH_FAST = 1
SOLVE_DEPTH_STANDARD = 2
SOLVE_DEPTH_DEEP = 3

SOLVE_OBJ_MIN_OVERDUE = 1
SOLVE_OBJ_MIN_TARDINESS = 2
SOLVE_OBJ_MIN_WEIGHTED_TARDINESS = 3
SOLVE_OBJ_MIN_CHANGEOVER = 4

SOLVE_OP_INACTIVE = 0
SOLVE_OP_PENDING = 1
SOLVE_OP_HARD_SEED = 2

SOLVE_SEED_COMPLETED = 1
SOLVE_SEED_CONTINUATION = 2
SOLVE_SEED_GROUP_DERIVED = 3
SOLVE_SEED_PINNED = 4
SOLVE_SEED_HOLD_WINDOW = 5

SOLVE_SKILL_EXPERT = 0
SOLVE_SKILL_NORMAL = 1
SOLVE_SKILL_BEGINNER = 2

SOLVE_STAGE_CONSTRUCT = 1
SOLVE_STAGE_INSERT_ONLY = 2
SOLVE_STAGE_CUTPOINTS = 3
SOLVE_STAGE_RELAX = 4
SOLVE_STAGE_PROFILES = 5
SOLVE_STAGE_GRAPH_READY = 6
SOLVE_STAGE_REPAIR = 7
SOLVE_STAGE_VNS = 8
SOLVE_STAGE_ITERATED_GREEDY = 9

SOLVE_CARD_BUSINESS_REPRESENTATIVE = 0
SOLVE_CARD_INSERT_ONLY = 1
SOLVE_CARD_RUSH_MINIMAL_SHIFT = 2
SOLVE_CARD_GLOBAL_REOPTIMIZE = 3

SOLVE_PUB_VALID = 0
SOLVE_PUB_REJECTED = 1

SOLVE_CUT_NONE = 0
SOLVE_CUT_UNAVAILABLE = 1
SOLVE_CUT_NO_RUSH_REUSED_INSERT_ONLY = 2
SOLVE_CUT_REUSED_INSERT_ONLY = 3
SOLVE_CUT_ALL_RELEASED_UNMET = 4
SOLVE_CUT_NO_RUSH_RECOMPUTED = 5
SOLVE_CUT_RELAXED_FEASIBLE = 6
SOLVE_CUT_LATEST_FEASIBLE = 7

SOLVE_REJECT_EMPTY_PLAN = 1
SOLVE_REJECT_POINT_DURATION_NONZERO = 2
SOLVE_REJECT_PRED_BLOCKED_BY_FIXED = 3

SOLVE_FILL_EXECUTION_OVERLAP = 1
SOLVE_FILL_RESOURCE_INTERVAL_UNKNOWN = 2
SOLVE_FILL_HARD_SEED_OVERLAP = 3
SOLVE_FILL_PREDECESSOR_ORDER = 4
SOLVE_FILL_CAPACITY_EXCEEDED = 5

SOLVE_PRE_EXCLUDE_CALENDAR_NO_WORKING_TIME = 1
SOLVE_PRE_EXCLUDE_FIXED_SUCCESSOR_DEADLINE = 2
SOLVE_PRE_EXCLUDE_PREDECESSOR_EXCLUDED = 3

SOLVE_STOP_GREEDY_SINGLE_CONSTRUCTION = 1
SOLVE_STOP_BUDGET_EXHAUSTED = 2
SOLVE_STOP_STAGNATED = 3
SOLVE_STOP_SEARCH_EXHAUSTED = 4

SOLVE_DIR_SEARCHED = 1
SOLVE_DIR_PAUSED_NO_GAIN = 2
SOLVE_DIR_NOT_APPLICABLE = 3

SOLVE_WINNER_CHOSEN = 0
SOLVE_WINNER_SCORE_COMPONENTS_UNAVAILABLE = 1
SOLVE_WINNER_PARTIAL_SCOPES_INCOMPARABLE = 2

BIT_DOWNTIME_OVERLAP = 1
BIT_GANTT_GRAPH = 2
BIT_CALENDAR_DAYS = 4
BIT_ROW_CONSTRAINTS = 8
BIT_PLAN_OCCUPANCY = 16
BIT_CHANGEOVERS = 64
BIT_DELIVERY_VERDICT = 128
BIT_DELAY_DIAGNOSIS = 256
DELAY_EVIDENCE_GATE_READY = 1
DELAY_EVIDENCE_GATE_MATERIAL = 2
DELAY_EVIDENCE_GATE_PAUSE = 4
DELAY_EVIDENCE_GATE_FIXED = 8
DELAY_EVIDENCE_NON_WORKING = 16
DELAY_EVIDENCE_MACHINE_BUSY = 32
DELAY_EVIDENCE_OPERATOR_SATURATED = 64
DELAY_EVIDENCE_MACHINE_DOWNTIME = 128
DELAY_EVIDENCE_RESOURCE_INACTIVE = 256
DELAY_EVIDENCE_CALENDAR_UNKNOWN = 512
DELAY_EVIDENCE_OCCUPANCY_UNKNOWN = 1024
DELAY_EVIDENCE_GATE_UNKNOWN = 2048
DELAY_EVIDENCE_RESOURCE_MISSING = 4096
DELAY_MISSING_TOPOLOGY = 1
DELAY_MISSING_CALENDAR = 2
DELAY_MISSING_DOWNTIME = 4
DELAY_MISSING_CAPACITY = 8
DELAY_MISSING_OCCUPANCY = 16
DELAY_MISSING_RELEASE = 32
DELAY_MISSING_EFFORT = 64
DELAY_MISSING_EXECUTION = 128
DLV_REASON_OPERATIONS_UNSCHEDULED = 1
DLV_REASON_MATERIAL_DEFERRED = 2
DLV_REASON_SAVED_PLAN_INCOMPLETE = 4
DLV_CHANGE_EARLIER = 1
DLV_CHANGE_LATER = 2
DLV_CHANGE_NEW_OVERDUE = 4
DLV_CHANGE_RELIEVED_OVERDUE = 8
DLV_CHANGE_COMPLETION_IMPROVED = 16
DLV_CHANGE_COMPLETION_WORSENED = 32
DLV_CHANGE_UNCHANGED = 64
DLV_CHANGE_UNKNOWN = 128
PF_ISSUE_WINDOW_SKIP = 1
PF_ISSUE_PREDECESSOR_EXCLUDED = 2
PF_ISSUE_MACHINE_MISSING = 4
PF_ISSUE_OPERATOR_MISSING = 8
PF_ISSUE_OPERATOR_SKILL_MISSING = 16
PF_ISSUE_MACHINE_AUTHORIZATION_MISSING = 32
PF_ISSUE_OTHER = 64
PROC_POINT_FIRST_VALID = 1
PROC_POINT_FIRST_COMPLETE = 2
PROC_POINT_STRICT_IMPROVEMENT = 4
PROC_POINT_FINAL = 8

_REQUEST_HEADER = struct.Struct("<QBBHII")
_RESPONSE_HEADER = struct.Struct("<QBBHIII")
_LIST_COUNT = struct.Struct("<I")
_PREFLIGHT_REQUEST_HEAD_0 = struct.Struct("<BIIiiIqq??")
_PREFLIGHT_RESPONSE_HEAD_0 = struct.Struct("<?QQQq?i?I?i?i??????")
_SOLVE_REQUEST_HEAD_0 = struct.Struct("<BBBBBB??HHIIiiIqq")
_SOLVE_RESPONSE_HEAD_0 = struct.Struct("<?IIIIB?I")
_SOLVE_PROGRESS_HEAD_0 = struct.Struct("<IIB3x")
_EVAL_REQUEST_HEAD_0 = struct.Struct("<BIIiiII?II?")
_EVAL_RESPONSE_HEAD_0 = struct.Struct("<???BI")
_PROJECT_REQUEST_HEAD_0 = struct.Struct("<HB?IIIqq")
_PROJECT_REQUEST_HEAD_6 = struct.Struct("<???iiII?Iq")
_PROJECT_RESPONSE_HEAD_0 = struct.Struct("<?I")
_ADMISSION_REJECTION_HEAD_0 = struct.Struct("<B3xI")
_COMMAND_OBSERVATION_HEAD_0 = struct.Struct("<q")
_CAL_PERIOD_SET_ROW = struct.Struct("<I")
_CAL_PERIOD_ROW = struct.Struct("<HH")
_CAL_GLOBAL_DAY_ROW = struct.Struct("<i???HI")
_CAL_PERSONAL_DAY_ROW = struct.Struct("<Ii???HI")
_CAL_SHIFT_PROFILE_ROW = struct.Struct("<iI")
_CAL_SHIFT_DAY_ROW = struct.Struct("<I")
_CAL_MACHINE_ROW = struct.Struct("<B")
_CAL_OPERATOR_ROW = struct.Struct("<BBIB")
_DOWNTIME_INPUT_ROW = struct.Struct("<Iqqq")
_RC_MACHINE_TYPE_INPUT_ROW = struct.Struct("<II")
_RC_AUTHORIZATION_INPUT_ROW = struct.Struct("<II")
_RC_OPERATOR_INPUT_ROW = struct.Struct("<?")
_RC_SKILL_INPUT_ROW = struct.Struct("<II")
_PF_OP_ROW = struct.Struct("<qqII?II")
_PF_INDEX_ROW = struct.Struct("<I")
_PF_CHAIN_ROW = struct.Struct("<BB????I?I?Iqqq?i?i")
_PF_LEDGER_ROW = struct.Struct("<IB?qqq?I?II")
_PF_FROZEN_SEG_ROW = struct.Struct("<qqII")
_PF_CYCLE_ROW = struct.Struct("<Iqq")
_PF_SEED_ROW = struct.Struct("<IBqq??I?I?I???i?i?q")
_PF_OUTSIDE_ROW = struct.Struct("<qqqII")
_PF_UNPROVEN_MACHINE_ROW = struct.Struct("<I")
_PF_UNPROVEN_OPERATOR_ROW = struct.Struct("<I")
_PF_FIXED_ROW = struct.Struct("<?q?q?q")
_PF_ROW_STATE_ROW = struct.Struct("<B?")
_PF_ADMIT_ISSUE_ROW = struct.Struct("<IBI")
_HELD_ISSUE_ROW = struct.Struct("<IBBIqqB")
_PF_TAIL_DOWNTIME_ROW = struct.Struct("<Iqq")
_PF_SCAN_CONFLICT_ROW = struct.Struct("<I?IqqI")
_PF_MANDATORY_SKIP_ROW = struct.Struct("<IIB")
_PF_ORDER_VIOLATION_ROW = struct.Struct("<IqBIqB")
_PF_WINDOW_BLOCK_ROW = struct.Struct("<IqIqBIB")
_PF_PAUSED_WARNING_ROW = struct.Struct("<IqIq")
_PF_HARD_REASON_ROW = struct.Struct("<IB")
_SOLVE_AUTHORIZATION_ROW = struct.Struct("<II?B")
_SOLVE_BATCH_ROW = struct.Struct("<B?i?qq??q")
_SOLVE_OP_ROW = struct.Struct("<IqqIIB???I?I?I?I?Iq?i?q?qI")
_SOLVE_PRED_ROW = struct.Struct("<I")
_SOLVE_EXT_GROUP_ROW = struct.Struct("<q")
_SOLVE_SEED_ROW = struct.Struct("<IB?I?IqqI")
_SOLVE_SEED_SEG_ROW = struct.Struct("<IIqq")
_SOLVE_FILL_ROW = struct.Struct("<Iqq?I?I")
_SOLVE_UNPROVEN_ROW = struct.Struct("<?I")
_SOLVE_OUTSIDE_ROW = struct.Struct("<qII?Iqq")
_SOLVE_CHANGEOVER_BG_ROW = struct.Struct("<I?Iqqq")
_SOLVE_FILL_ISSUE_ROW = struct.Struct("<IB?Iqq")
_SOLVE_CARD_ROW = struct.Struct("<BB?BB?IBBBBBII?HBIIQQQQqIIIqIIIqqqIIIII?")
_SOLVE_CARD_FILL_ROW = struct.Struct("<I")
_SOLVE_CARD_RUSH_BATCH_ROW = struct.Struct("<I?")
_SOLVE_RESULT_ROW = struct.Struct("<I?I?Iqq")
_SOLVE_FAILURE_ROW = struct.Struct("<IB?q?II")
_SOLVE_FAILURE_CONFLICT_ROW = struct.Struct("<I")
_SOLVE_CARD_PRE_EXCLUSION_ROW = struct.Struct("<IB?q?q?I")
_SOLVE_CARD_REJECTION_ROW = struct.Struct("<BIIqB")
_PROC_DIRECTION_ROW = struct.Struct("<BBII?II?IBIII")
_PROC_STAGE_ROW = struct.Struct("<BIIII")
_PROC_SCOPE_ROW = struct.Struct("<B??II")
_PROC_SCOPE_OP_ROW = struct.Struct("<I")
_PROC_SCOPE_BATCH_ROW = struct.Struct("<I")
_PROC_POINT_ROW = struct.Struct("<IBBIBB")
_PROC_POINT_SCORE_ROW = struct.Struct("<QQ")
_EVAL_QUAL_QUERY_ROW = struct.Struct("<B?I?I?I")
_EVAL_DUR_QUERY_ROW = struct.Struct("<B?Iqqq")
_EVAL_DOWNTIME_QUERY_ROW = struct.Struct("<Iqq")
_EVAL_BOUND_QUERY_ROW = struct.Struct("<qq")
_EVAL_PRED_EDGE_ROW = struct.Struct("<qB?q")
_EVAL_COUNT_ROW = struct.Struct("<I")
_EVAL_SPAN_ROW = struct.Struct("<qq")
_EVAL_OCC_INTERVAL_ROW = struct.Struct("<qqIBI?I?I")
_EVAL_OCC_HOLDER_ROW = struct.Struct("<BI?I?I")
_EVAL_OCC_CHECK_ROW = struct.Struct("<II?I?I")
_EVAL_ADOPT_SEGMENT_ROW = struct.Struct("<qq??I?I")
_EVAL_ADJUSTMENT_ROW = struct.Struct("<q??Iq")
_EVAL_CASCADE_ROW = struct.Struct("<Iqqqq????Iq?q")
_EVAL_CASCADE_OP_ROW = struct.Struct("<?II?q?q")
_EVAL_INDEX_ROW = struct.Struct("<I")
_EVAL_QUAL_VIOLATION_ROW = struct.Struct("<IB")
_EVAL_DUR_VERDICT_ROW = struct.Struct("<B")
_EVAL_PRED_ISSUE_ROW = struct.Struct("<BI")
_EVAL_OCC_ISSUE_ROW = struct.Struct("<B?I?I")
_EVAL_ADJUST_RESULT_ROW = struct.Struct("<Bqq")
_EVAL_CASCADE_APPLIED_ROW = struct.Struct("<Iqq")
_TASK_INPUT_ROW = struct.Struct("<?Iqq")
_GANTT_TASK_INPUT_ROW = struct.Struct("<qqIIIII")
_GANTT_PREDECESSOR_INPUT_ROW = struct.Struct("<I")
_GANTT_SEGMENT_INPUT_ROW = struct.Struct("<qq?I?I")
_WINDOW_INPUT_ROW = struct.Struct("<qq")
_ARRANGEMENT_INPUT_ROW = struct.Struct("<qqI?I?I")
_CAL_DAY_POLICY_QUERY_ROW = struct.Struct("<BIiI")
_CAL_DAY_PROJECTION_QUERY_ROW = struct.Struct("<BII")
_RC_ROW_INPUT_ROW = struct.Struct("<I???I")
_RC_WORK_TYPE_INPUT_ROW = struct.Struct("<?")
_RC_MACHINE_INPUT_ROW = struct.Struct("<?")
_OCC_SOURCE_INPUT_ROW = struct.Struct("<I?")
_OCC_ROW_INPUT_ROW = struct.Struct("<II?II")
_OCC_SUBJECT_INPUT_ROW = struct.Struct("<I?I???")
_OCC_QUERY_INPUT_ROW = struct.Struct("<IBqq??")
_CHG_SOURCE_ROW = struct.Struct("<I")
_CHG_ARRANGEMENT_ROW = struct.Struct("<qqII?I?IB")
_CHG_SCAN_ROW = struct.Struct("<I?II")
_CHG_SCOPE_OPERATION_ROW = struct.Struct("<I")
_DLV_BATCH_INPUT_ROW = struct.Struct("<BB??BB?qqI")
_DLV_OPERATION_INPUT_ROW = struct.Struct("<????q")
_DLV_SUMMARY_GROUP_ROW = struct.Struct("<I")
_DLV_BATCH_REF_ROW = struct.Struct("<I")
_DLV_PAIR_ROW = struct.Struct("<II")
_DELAY_SOURCE_INPUT_ROW = struct.Struct("<qI")
_DELAY_SOURCE_MEMBER_INPUT_ROW = struct.Struct("<I?")
_DELAY_TARGET_INPUT_ROW = struct.Struct("<IIIH")
_DELAY_NODE_INPUT_ROW = struct.Struct("<IIIIB??q?qI")
_DELAY_NODE_SEGMENT_INPUT_ROW = struct.Struct("<I?")
_DELAY_PREDECESSOR_INPUT_ROW = struct.Struct("<I")
_DELAY_GATE_INPUT_ROW = struct.Struct("<Bq")
_MACHINE_DOWNTIME_IMPACT_ROW = struct.Struct("<IIqqI")
_TASK_DOWNTIME_OVERLAP_ROW = struct.Struct("<qII")
_TASK_DOWNTIME_HIT_ROW = struct.Struct("<Iqq")
_GANTT_CRITICAL_TASK_ROW = struct.Struct("<I")
_GANTT_CRITICAL_EDGE_ROW = struct.Struct("<IIB?I?I")
_CAL_DAY_POLICY_ROW = struct.Struct("<BBH???II")
_CAL_DAY_SPAN_ROW = struct.Struct("<qq")
_CAL_DAY_OWNED_ROW = struct.Struct("<q")
_CAL_DAY_NATURAL_DAY_ROW = struct.Struct("<?IIqqqqqqq")
_CAL_DAY_PIECE_ROW = struct.Struct("<qqiH??B")
_RC_ISSUE_COUNT_ROW = struct.Struct("<BI")
_OCC_SUBJECT_ROW = struct.Struct("<III")
_OCC_QUERY_ROW = struct.Struct("<I")
_OCC_BUCKET_ROW = struct.Struct("<qqiB")
_OCC_CELL_ROW = struct.Struct("<qqqqqqqqqqqqqqqII?II")
_OCC_DAY_CELL_ROW = struct.Struct("<qqqqqqqqqqqqqqqII?")
_OCC_DETAIL_ROW = struct.Struct("<Iqqq")
_OCC_SPAN_ROW = struct.Struct("<BqqII")
_OCC_OP_ROW = struct.Struct("<I")
_OCC_ROW_RANK_ROW = struct.Struct("<I")
_OCC_SEGMENT_ROW = struct.Struct("<qqI")
_OCC_CONFLICT_SEGMENT_ROW = struct.Struct("<qqII")
_CHG_SCAN_RESULT_ROW = struct.Struct("<BB??IIIIIII")
_CHG_COVERED_ROW = struct.Struct("<I")
_CHG_EVENT_ROW = struct.Struct("<III?")
_CHG_GAP_ROW = struct.Struct("<I??")
_CHG_CONFLICT_ROW = struct.Struct("<II")
_CHG_CONSULTED_ROW = struct.Struct("<I")
_DLV_VERDICT_ROW = struct.Struct("<BBBB?qqqIIII")
_DLV_SUMMARY_ROW = struct.Struct("<BIIIIIIIIqIIIII")
_DLV_PAIR_DELTA_ROW = struct.Struct("<?B?q?q")
_DLV_OVERDUE_ITEM_ROW = struct.Struct("<IBq")
_DELAY_RESULT_ROW = struct.Struct("<Iqq?IIIIHq?q")
_DELAY_BUCKET_ROW = struct.Struct("<BHq")
_DELAY_PROOF_ROW = struct.Struct("<IqqBH")
_DELAY_FOCUS_ROW = struct.Struct("<IBqqHIBII")
_DELAY_FOCUS_MEMBER_ROW = struct.Struct("<I")


class WireFormatError(ValueError):
    """内核响应字节与协议表不符。"""


class ResponseHeader(NamedTuple):
    frame_kind: int
    command_id: int
    request_seq: int
    det_len: int
    obs_len: int


class CalPeriodSetRow(NamedTuple):
    count: int


class CalPeriodRow(NamedTuple):
    low_min: int
    high_min: int


class CalGlobalDayRow(NamedTuple):
    day: int
    holiday: bool
    allow_normal: bool
    allow_urgent: bool
    eff_bp: int
    period_set: int


class CalPersonalDayRow(NamedTuple):
    operator_idx: int
    day: int
    holiday: bool
    allow_normal: bool
    allow_urgent: bool
    eff_bp: int
    period_set: int


class CalShiftProfileRow(NamedTuple):
    anchor_day: int
    cycle_days: int


class CalShiftDayRow(NamedTuple):
    period_set: int


class CalMachineRow(NamedTuple):
    state: int


class CalOperatorRow(NamedTuple):
    state: int
    shift: int
    shift_profile_idx: int
    max_machines: int


class DowntimeInputRow(NamedTuple):
    machine_idx: int
    start_us: int
    end_us: int
    row_id: int


class RcMachineTypeInputRow(NamedTuple):
    machine_idx: int
    work_type_idx: int


class RcAuthorizationInputRow(NamedTuple):
    operator_idx: int
    machine_idx: int


class RcOperatorInputRow(NamedTuple):
    skills_declared: bool


class RcSkillInputRow(NamedTuple):
    operator_idx: int
    work_type_idx: int


class PfOpRow(NamedTuple):
    op_id: int
    seq: int
    ref_rank: int
    order_rank: int
    has_group: bool
    group_idx: int
    pred_count: int


class PfIndexRow(NamedTuple):
    idx: int


class PfChainRow(NamedTuple):
    status: int
    issue_bits: int
    external: bool
    urgent: bool
    mandatory: bool
    has_work_type: bool
    work_type_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    slot_work_us: int
    release_us: int
    ext_cycle_us: int
    has_ready_day: bool
    ready_day: int
    has_material_day: bool
    material_day: int


class PfLedgerRow(NamedTuple):
    op_idx: int
    kind: int
    has_first_start: bool
    first_start_us: int
    start_us: int
    end_us: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    seg_count: int


class PfFrozenSegRow(NamedTuple):
    start_us: int
    end_us: int
    machine_idx: int
    operator_idx: int


class PfCycleRow(NamedTuple):
    op_idx: int
    start_us: int
    end_us: int


class PfSeedRow(NamedTuple):
    op_idx: int
    source: int
    start_us: int
    end_us: int
    external: bool
    has_work_type: bool
    work_type_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    field_gaps: bool
    material_blocked: bool
    has_material_day: bool
    material_day: int
    has_ready_day: bool
    ready_day: int
    urgent: bool
    work_us: int


class PfOutsideRow(NamedTuple):
    op_id: int
    start_us: int
    end_us: int
    machine_idx: int
    operator_idx: int


class PfUnprovenMachineRow(NamedTuple):
    machine_idx: int


class PfUnprovenOperatorRow(NamedTuple):
    operator_idx: int


class PfFixedRow(NamedTuple):
    seeded: bool
    seed_end_us: int
    has_release: bool
    release_us: int
    has_finish_by: bool
    finish_by_us: int


class PfRowStateRow(NamedTuple):
    status: int
    held: bool


class PfAdmitIssueRow(NamedTuple):
    row_idx: int
    kind: int
    related_idx: int


class HeldIssueRow(NamedTuple):
    held_idx: int
    code: int
    gaps: int
    related_op_idx: int
    at_us: int
    until_us: int
    pred_basis: int


class PfTailDowntimeRow(NamedTuple):
    row_idx: int
    start_us: int
    end_us: int


class PfScanConflictRow(NamedTuple):
    blamed_idx: int
    other_is_history: bool
    other_idx: int
    other_start_us: int
    other_end_us: int
    resource_idx: int


class PfMandatorySkipRow(NamedTuple):
    row_idx: int
    seed_row_idx: int
    seed_basis: int


class PfOrderViolationRow(NamedTuple):
    row_idx: int
    start_us: int
    start_basis: int
    pred_row_idx: int
    pred_finish_us: int
    pred_basis: int


class PfWindowBlockRow(NamedTuple):
    row_idx: int
    lower_us: int
    succ_row_idx: int
    succ_start_us: int
    succ_basis: int
    seed_row_idx: int
    seed_basis: int


class PfPausedWarningRow(NamedTuple):
    row_idx: int
    lower_us: int
    succ_row_idx: int
    succ_start_us: int


class PfHardReasonRow(NamedTuple):
    row_idx: int
    reason: int


class SolveAuthorizationRow(NamedTuple):
    machine_idx: int
    operator_idx: int
    is_primary: bool
    skill_level: int


class SolveBatchRow(NamedTuple):
    priority: int
    has_due_day: bool
    due_day: int
    has_created_at: bool
    created_at_us: int
    base_us: int
    in_chassis: bool
    has_baseline_finish: bool
    baseline_finish_us: int


class SolveOpRow(NamedTuple):
    batch_idx: int
    op_id: int
    seq: int
    ref_rank: int
    order_rank: int
    role: int
    external: bool
    point_eligible: bool
    has_work_type: bool
    work_type_idx: int
    has_ext_group: bool
    ext_group_idx: int
    has_piece: bool
    piece_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    work_us: int
    has_material_day: bool
    material_day: int
    has_exec_release: bool
    exec_release_us: int
    has_first_start: bool
    first_start_us: int
    pred_count: int


class SolvePredRow(NamedTuple):
    pred_op_idx: int


class SolveExtGroupRow(NamedTuple):
    total_us: int


class SolveSeedRow(NamedTuple):
    op_idx: int
    kind: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    start_us: int
    end_us: int
    seg_count: int


class SolveSeedSegRow(NamedTuple):
    machine_idx: int
    operator_idx: int
    start_us: int
    end_us: int


class SolveFillRow(NamedTuple):
    op_idx: int
    start_us: int
    end_us: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class SolveUnprovenRow(NamedTuple):
    is_operator: bool
    resource_idx: int


class SolveOutsideRow(NamedTuple):
    op_id: int
    machine_idx: int
    operator_idx: int
    has_work_type: bool
    work_type_idx: int
    start_us: int
    end_us: int


class SolveChangeoverBgRow(NamedTuple):
    machine_idx: int
    has_work_type: bool
    work_type_idx: int
    op_id: int
    start_us: int
    end_us: int


class SolveFillIssueRow(NamedTuple):
    fill_idx: int
    code: int
    is_operator: bool
    resource_idx: int
    at_us: int
    until_us: int


class SolveCardRow(NamedTuple):
    role: int
    pub_status: int
    has_reused_from: bool
    reused_from: int
    cut_status: int
    relaxed: bool
    first_found_seq: int
    origin_stage: int
    origin_objective: int
    dispatch_mode: int
    sort_strategy: int
    dispatch_rule: int
    atc_k_num: int
    atc_k_den: int
    has_profile: bool
    profile_idx: int
    completion_kind: int
    failed_ops: int
    overdue_count: int
    total_tardiness_hi: int
    total_tardiness_lo: int
    weighted_tardiness_hi: int
    weighted_tardiness_lo: int
    makespan_us: int
    changeover_count: int
    completed_batches: int
    unscheduled_batches: int
    makespan_internal_us: int
    machine_used_count: int
    operator_used_count: int
    operator_used_capacity_total: int
    machine_busy_us_total: int
    operator_busy_us_total: int
    operator_effective_busy_us_total: int
    fill_count: int
    rush_count: int
    result_count: int
    failure_count: int
    pre_excluded_count: int
    has_rejection: bool


class SolveCardFillRow(NamedTuple):
    fill_idx: int


class SolveCardRushBatchRow(NamedTuple):
    batch_idx: int
    unknown: bool


class SolveResultRow(NamedTuple):
    op_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int
    start_us: int
    end_us: int


class SolveFailureRow(NamedTuple):
    op_idx: int
    code: int
    has_estimated_end: bool
    estimated_end_us: int
    has_source_op: bool
    source_op_idx: int
    conflict_count: int


class SolveFailureConflictRow(NamedTuple):
    fixed_op_idx: int


class SolveCardPreExclusionRow(NamedTuple):
    op_idx: int
    code: int
    has_estimated_end: bool
    estimated_end_us: int
    has_deadline: bool
    deadline_us: int
    has_root_op: bool
    root_op_idx: int


class SolveCardRejectionRow(NamedTuple):
    code: int
    op_idx: int
    succ_op_idx: int
    succ_start_us: int
    succ_basis: int


class ProcDirectionRow(NamedTuple):
    objective: int
    status: int
    allotted_decodes: int
    consumed_decodes: int
    has_improvement: bool
    first_improvement_seq: int
    last_improvement_seq: int
    has_winner: bool
    winner_card_idx: int
    winner_reason: int
    event_total_count: int
    stage_count: int
    point_count: int


class ProcStageRow(NamedTuple):
    stage: int
    first_seq: int
    last_seq: int
    decodes: int
    improvements: int


class ProcScopeRow(NamedTuple):
    objective_scope: int
    components_known: bool
    is_complete: bool
    op_count: int
    batch_count: int


class ProcScopeOpRow(NamedTuple):
    op_idx: int


class ProcScopeBatchRow(NamedTuple):
    batch_idx: int


class ProcPointRow(NamedTuple):
    seq: int
    stage: int
    origin_objective: int
    scope_idx: int
    flags: int
    score_count: int


class ProcPointScoreRow(NamedTuple):
    hi: int
    lo: int


class EvalQualQueryRow(NamedTuple):
    kind: int
    has_work_type: bool
    work_type_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class EvalDurQueryRow(NamedTuple):
    subject: int
    urgent: bool
    operator_idx: int
    start_us: int
    end_us: int
    work_us: int


class EvalDowntimeQueryRow(NamedTuple):
    machine_idx: int
    start_us: int
    end_us: int


class EvalBoundQueryRow(NamedTuple):
    start_us: int
    bound_us: int


class EvalPredEdgeRow(NamedTuple):
    target_start_us: int
    presence: int
    has_bound: bool
    bound_finish_us: int


class EvalCountRow(NamedTuple):
    count: int


class EvalSpanRow(NamedTuple):
    start_us: int
    end_us: int


class EvalOccIntervalRow(NamedTuple):
    start_us: int
    end_us: int
    operation_idx: int
    role: int
    task_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class EvalOccHolderRow(NamedTuple):
    kind: int
    operation_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class EvalOccCheckRow(NamedTuple):
    task_idx: int
    operation_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class EvalAdoptSegmentRow(NamedTuple):
    start_us: int
    end_us: int
    is_history: bool
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class EvalAdjustmentRow(NamedTuple):
    start_us: int
    external: bool
    urgent: bool
    operator_idx: int
    work_us: int


class EvalCascadeRow(NamedTuple):
    op_idx: int
    cur_start_us: int
    cur_end_us: int
    finish_us: int
    settled_start_us: int
    protected: bool
    blocked: bool
    external: bool
    urgent: bool
    operator_idx: int
    work_us: int
    has_pause: bool
    pause_release_us: int


class EvalCascadeOpRow(NamedTuple):
    has_group: bool
    group_idx: int
    pred_count: int
    has_outside_end: bool
    outside_end_us: int
    has_started: bool
    started_at_us: int


class EvalIndexRow(NamedTuple):
    idx: int


class EvalQualViolationRow(NamedTuple):
    query_idx: int
    code: int


class EvalDurVerdictRow(NamedTuple):
    verdict: int


class EvalPredIssueRow(NamedTuple):
    code: int
    idx: int


class EvalOccIssueRow(NamedTuple):
    code: int
    has_task: bool
    task_idx: int
    has_related: bool
    related_task_idx: int


class EvalAdjustResultRow(NamedTuple):
    outcome: int
    est_start_us: int
    end_us: int


class EvalCascadeAppliedRow(NamedTuple):
    row_idx: int
    start_us: int
    end_us: int


class TaskInputRow(NamedTuple):
    has_machine: bool
    machine_idx: int
    start_us: int
    end_us: int


class GanttTaskInputRow(NamedTuple):
    start_us: int
    end_us: int
    sort_rank: int
    pred_offset: int
    pred_count: int
    seg_offset: int
    seg_count: int


class GanttPredecessorInputRow(NamedTuple):
    pred_task_idx: int


class GanttSegmentInputRow(NamedTuple):
    start_us: int
    end_us: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class WindowInputRow(NamedTuple):
    start_us: int
    end_excl_us: int


class ArrangementInputRow(NamedTuple):
    start_us: int
    end_us: int
    op_idx: int
    has_machine: bool
    machine_idx: int
    has_operator: bool
    operator_idx: int


class CalDayPolicyQueryRow(NamedTuple):
    kind: int
    idx: int
    first_day: int
    day_count: int


class CalDayProjectionQueryRow(NamedTuple):
    kind: int
    idx: int
    window_idx: int


class RcRowInputRow(NamedTuple):
    arrangement_idx: int
    priority_urgent: bool
    wip_continuation: bool
    has_work_type: bool
    work_type_idx: int


class RcWorkTypeInputRow(NamedTuple):
    internal_allowed: bool


class RcMachineInputRow(NamedTuple):
    has_capability: bool


class OccSourceInputRow(NamedTuple):
    window_idx: int
    cross_window: bool


class OccRowInputRow(NamedTuple):
    arrangement_idx: int
    source_idx: int
    is_actual: bool
    row_rank: int
    segment_order: int


class OccSubjectInputRow(NamedTuple):
    source_idx: int
    is_operator: bool
    resource_idx: int
    need_segments: bool
    need_conflict_segments: bool
    need_day_cells: bool


class OccQueryInputRow(NamedTuple):
    subject_idx: int
    grain: int
    low_us: int
    high_us: int
    whole: bool
    need_details: bool


class ChgSourceRow(NamedTuple):
    arrangement_count: int


class ChgArrangementRow(NamedTuple):
    start_us: int
    end_us: int
    sort_rank: int
    operation_idx: int
    has_machine: bool
    machine_idx: int
    has_type: bool
    type_idx: int
    kind: int


class ChgScanRow(NamedTuple):
    source_idx: int
    has_window: bool
    window_idx: int
    scope_count: int


class ChgScopeOperationRow(NamedTuple):
    operation_idx: int


class DlvBatchInputRow(NamedTuple):
    kind: int
    due_kind: int
    uncertain: bool
    saved_incomplete: bool
    completion: int
    source: int
    has_finish: bool
    deadline_us: int
    finish_us: int
    op_count: int


class DlvOperationInputRow(NamedTuple):
    has_task: bool
    closed_out: bool
    deferred: bool
    actual: bool
    finish_us: int


class DlvSummaryGroupRow(NamedTuple):
    member_count: int


class DlvBatchRefRow(NamedTuple):
    batch_idx: int


class DlvPairRow(NamedTuple):
    before_idx: int
    after_idx: int


class DelaySourceInputRow(NamedTuple):
    anchor_us: int
    member_count: int


class DelaySourceMemberInputRow(NamedTuple):
    arrangement_idx: int
    is_actual: bool


class DelayTargetInputRow(NamedTuple):
    dlv_batch_idx: int
    source_idx: int
    node_count: int
    missing: int


class DelayNodeInputRow(NamedTuple):
    arrangement_idx: int
    pred_count: int
    gate_count: int
    group_plus_one: int
    role: int
    urgent: bool
    has_work: bool
    work_us: int
    has_first_start: bool
    first_start_us: int
    seg_count: int


class DelayNodeSegmentInputRow(NamedTuple):
    arrangement_idx: int
    is_actual: bool


class DelayPredecessorInputRow(NamedTuple):
    pred_node_idx: int


class DelayGateInputRow(NamedTuple):
    kind: int
    release_us: int


class MachineDowntimeImpactRow(NamedTuple):
    machine_idx: int
    raw_count: int
    merged_window_us: int
    overlap_us: int
    overlap_pair_count: int


class TaskDowntimeOverlapRow(NamedTuple):
    union_overlap_us: int
    hit_offset: int
    hit_count: int


class TaskDowntimeHitRow(NamedTuple):
    downtime_idx: int
    overlap_start_us: int
    overlap_end_us: int


class GanttCriticalTaskRow(NamedTuple):
    task_idx: int


class GanttCriticalEdgeRow(NamedTuple):
    from_task_idx: int
    to_task_idx: int
    edge_kind: int
    has_from_segment: bool
    from_segment: int
    has_to_segment: bool
    to_segment: int


class CalDayPolicyRow(NamedTuple):
    state: int
    day_type: int
    eff_bp: int
    allow_normal: bool
    allow_urgent: bool
    has_period_set: bool
    period_set: int
    window_count: int


class CalDaySpanRow(NamedTuple):
    start_us: int
    end_us: int


class CalDayOwnedRow(NamedTuple):
    owned_us: int


class CalDayNaturalDayRow(NamedTuple):
    known: bool
    piece_count: int
    downtime_count: int
    available_us: int
    effective_scaled: int
    normal_available_us: int
    normal_effective_scaled: int
    urgent_available_us: int
    urgent_effective_scaled: int
    downtime_scope_us: int


class CalDayPieceRow(NamedTuple):
    start_us: int
    end_us: int
    policy_day: int
    eff_bp: int
    allow_normal: bool
    allow_urgent: bool
    provenance: int


class RcIssueCountRow(NamedTuple):
    code: int
    operation_count: int


class OccSubjectRow(NamedTuple):
    day_cell_count: int
    segment_count: int
    conflict_segment_count: int


class OccQueryRow(NamedTuple):
    bucket_count: int


class OccBucketRow(NamedTuple):
    start_us: int
    end_us: int
    group_day: int
    placeholder: int


class OccCellRow(NamedTuple):
    span_occupied_us: int
    span_summed_us: int
    cap_us: int
    occupied_us: int
    load_us: int
    span_excess_us: int
    conflict_overlap_span_us: int
    avail_excess_us: int
    conflict_avail_overlap_us: int
    known_span_us: int
    actual_us: int
    actual_outside_us: int
    actual_unknown_us: int
    zero_cap_true_us: int
    zero_cap_unknown_us: int
    task_count: int
    operation_count: int
    has_known_coverage: bool
    detail_count: int
    span_count: int


class OccDayCellRow(NamedTuple):
    span_occupied_us: int
    span_summed_us: int
    cap_us: int
    occupied_us: int
    load_us: int
    span_excess_us: int
    conflict_overlap_span_us: int
    avail_excess_us: int
    conflict_avail_overlap_us: int
    known_span_us: int
    actual_us: int
    actual_outside_us: int
    actual_unknown_us: int
    zero_cap_true_us: int
    zero_cap_unknown_us: int
    task_count: int
    operation_count: int
    has_known_coverage: bool


class OccDetailRow(NamedTuple):
    occ_row_idx: int
    span_start_us: int
    span_end_us: int
    inside_us: int


class OccSpanRow(NamedTuple):
    kind: int
    start_us: int
    end_us: int
    op_count: int
    row_count: int


class OccOpRow(NamedTuple):
    op_idx: int


class OccRowRankRow(NamedTuple):
    row_rank: int


class OccSegmentRow(NamedTuple):
    start_us: int
    end_us: int
    layers: int


class OccConflictSegmentRow(NamedTuple):
    start_us: int
    end_us: int
    layers: int
    op_count: int


class ChgScanResultRow(NamedTuple):
    state: int
    conflict_state: int
    consulted_row_actuals: bool
    consulted_background: bool
    changed_machine_count: int
    unknown_count: int
    covered_count: int
    event_count: int
    gap_count: int
    conflict_count: int
    consulted_count: int


class ChgCoveredRow(NamedTuple):
    operation_idx: int


class ChgEventRow(NamedTuple):
    previous_idx: int
    current_idx: int
    sequence: int
    conflict: bool


class ChgGapRow(NamedTuple):
    arrangement_idx: int
    missing_machine: bool
    missing_type: bool


class ChgConflictRow(NamedTuple):
    previous_idx: int
    current_idx: int


class ChgConsultedRow(NamedTuple):
    arrangement_idx: int


class DlvVerdictRow(NamedTuple):
    completion: int
    source: int
    risk: int
    reasons: int
    has_finish: bool
    finish_us: int
    delay_us: int
    slack_us: int
    scheduled_count: int
    unscheduled_count: int
    deferred_count: int
    ordinary_unscheduled_count: int


class DlvSummaryRow(NamedTuple):
    state: int
    eligible_count: int
    excluded_count: int
    invalid_count: int
    evaluation_count: int
    known_count: int
    unknown_count: int
    known_overdue_count: int
    known_on_time_count: int
    tardiness_us: int
    complete_count: int
    incomplete_count: int
    closed_out_count: int
    completed_actual_count: int
    deferred_count: int


class DlvPairDeltaRow(NamedTuple):
    comparable: bool
    change_kinds: int
    has_finish_delta: bool
    finish_delta_us: int
    has_delay_delta: bool
    delay_delta_us: int


class DlvOverdueItemRow(NamedTuple):
    batch_idx: int
    bucket: int
    delay_us: int


class DelayResultRow(NamedTuple):
    target_idx: int
    delay_before_us: int
    delay_within_us: int
    pre_anchor_finished: bool
    tied_path_count: int
    bucket_count: int
    proof_count: int
    focus_count: int
    missing: int
    proven_explained_gap_us: int
    has_calendar_unknown: bool
    first_calendar_unknown_us: int


class DelayBucketRow(NamedTuple):
    phase: int
    evidence: int
    duration_us: int


class DelayProofRow(NamedTuple):
    node_idx: int
    start_us: int
    end_us: int
    kind: int
    barrier_mask: int


class DelayFocusRow(NamedTuple):
    node_idx: int
    kind: int
    start_us: int
    at_us: int
    evidence: int
    active_count: int
    cap_limit: int
    member_count: int
    arrangement_idx: int


class DelayFocusMemberRow(NamedTuple):
    index: int


class PreflightRequest(NamedTuple):
    mode: int
    machine_count: int = 0
    operator_count: int = 0
    cal_first_day: int = 0
    cal_last_day: int = 0
    cal_default_period_set: int = 0
    window_start_us: int = 0
    window_end_excl_us: int = 0
    auto_assign: bool = False
    evaluate_capacity: bool = False
    cal_period_sets: Sequence[CalPeriodSetRow] = ()
    cal_periods: Sequence[CalPeriodRow] = ()
    cal_global_days: Sequence[CalGlobalDayRow] = ()
    cal_personal_days: Sequence[CalPersonalDayRow] = ()
    cal_shift_profiles: Sequence[CalShiftProfileRow] = ()
    cal_shift_days: Sequence[CalShiftDayRow] = ()
    cal_machines: Sequence[CalMachineRow] = ()
    cal_operators: Sequence[CalOperatorRow] = ()
    downtimes: Sequence[DowntimeInputRow] = ()
    qual_machine_types: Sequence[RcMachineTypeInputRow] = ()
    qual_authorizations: Sequence[RcAuthorizationInputRow] = ()
    qual_operators: Sequence[RcOperatorInputRow] = ()
    qual_skills: Sequence[RcSkillInputRow] = ()
    pf_ops: Sequence[PfOpRow] = ()
    pf_preds: Sequence[PfIndexRow] = ()
    pf_chain: Sequence[PfChainRow] = ()
    pf_ledger: Sequence[PfLedgerRow] = ()
    pf_frozen_segs: Sequence[PfFrozenSegRow] = ()
    pf_cycles: Sequence[PfCycleRow] = ()
    pf_seeds: Sequence[PfSeedRow] = ()
    pf_outside: Sequence[PfOutsideRow] = ()
    pf_unproven_machines: Sequence[PfUnprovenMachineRow] = ()
    pf_unproven_operators: Sequence[PfUnprovenOperatorRow] = ()
    pf_fixed: Sequence[PfFixedRow] = ()


class PreflightResponse(NamedTuple):
    cap_sufficient: bool
    cap_demand_us: int
    cap_supply_hi: int
    cap_supply_lo: int
    cap_max_ext_us: int
    cap_has_latest_ready: bool
    cap_latest_ready_day: int
    cap_has_bottleneck: bool
    cap_bottleneck_work_type: int
    cap_has_recommended: bool
    cap_recommended_day: int
    cap_has_serial_min_end: bool
    cap_serial_min_end_day: int
    cap_fixed_conflict: bool
    cap_unprovable: bool
    cap_capacity_short: bool
    cap_ext_short: bool
    cap_ready_short: bool
    cap_serial_short: bool
    row_states: List[PfRowStateRow]
    admit_issues: List[PfAdmitIssueRow]
    seed_issues: List[HeldIssueRow]
    tail_downtimes: List[PfTailDowntimeRow]
    scan_conflicts: List[PfScanConflictRow]
    mandatory_skips: List[PfMandatorySkipRow]
    order_violations: List[PfOrderViolationRow]
    window_blocks: List[PfWindowBlockRow]
    paused_warnings: List[PfPausedWarningRow]
    hard_reasons: List[PfHardReasonRow]


class SolveRequest(NamedTuple):
    algo_mode: int
    search_depth_tier: int
    objective: int
    dispatch_mode: int
    sort_strategy: int
    dispatch_rule: int
    graph_search_enabled: bool = False
    auto_assign: bool = False
    priority_weight: int = 0
    due_weight: int = 0
    machine_count: int = 0
    operator_count: int = 0
    cal_first_day: int = 0
    cal_last_day: int = 0
    cal_default_period_set: int = 0
    window_start_us: int = 0
    window_end_excl_us: int = 0
    cal_period_sets: Sequence[CalPeriodSetRow] = ()
    cal_periods: Sequence[CalPeriodRow] = ()
    cal_global_days: Sequence[CalGlobalDayRow] = ()
    cal_personal_days: Sequence[CalPersonalDayRow] = ()
    cal_shift_profiles: Sequence[CalShiftProfileRow] = ()
    cal_shift_days: Sequence[CalShiftDayRow] = ()
    cal_machines: Sequence[CalMachineRow] = ()
    cal_operators: Sequence[CalOperatorRow] = ()
    downtimes: Sequence[DowntimeInputRow] = ()
    qual_machine_types: Sequence[RcMachineTypeInputRow] = ()
    solve_authorizations: Sequence[SolveAuthorizationRow] = ()
    qual_operators: Sequence[RcOperatorInputRow] = ()
    qual_skills: Sequence[RcSkillInputRow] = ()
    solve_batches: Sequence[SolveBatchRow] = ()
    solve_ops: Sequence[SolveOpRow] = ()
    solve_preds: Sequence[SolvePredRow] = ()
    solve_ext_groups: Sequence[SolveExtGroupRow] = ()
    solve_seeds: Sequence[SolveSeedRow] = ()
    solve_seed_segs: Sequence[SolveSeedSegRow] = ()
    solve_fills: Sequence[SolveFillRow] = ()
    solve_unproven: Sequence[SolveUnprovenRow] = ()
    solve_outside: Sequence[SolveOutsideRow] = ()
    solve_changeover_bg: Sequence[SolveChangeoverBgRow] = ()


class SolveResponse(NamedTuple):
    has_selected_card: bool
    selected_card_idx: int
    proc_budget_decodes: int
    proc_consumed_decodes: int
    proc_reused_decodes: int
    proc_stop_reason: int
    proc_has_first_complete: bool
    proc_first_complete_seq: int
    held_issues: List[HeldIssueRow]
    solve_fill_issues: List[SolveFillIssueRow]
    solve_cards: List[SolveCardRow]
    solve_card_fills: List[SolveCardFillRow]
    solve_card_rush_batches: List[SolveCardRushBatchRow]
    solve_results: List[SolveResultRow]
    solve_failures: List[SolveFailureRow]
    solve_failure_conflicts: List[SolveFailureConflictRow]
    solve_card_pre_exclusions: List[SolveCardPreExclusionRow]
    solve_card_rejections: List[SolveCardRejectionRow]
    proc_directions: List[ProcDirectionRow]
    proc_stages: List[ProcStageRow]
    proc_scopes: List[ProcScopeRow]
    proc_scope_ops: List[ProcScopeOpRow]
    proc_scope_batches: List[ProcScopeBatchRow]
    proc_points: List[ProcPointRow]
    proc_point_scores: List[ProcPointScoreRow]


class SolveProgress(NamedTuple):
    completed_decodes: int
    total_budget_decodes: int
    stage: int


class EvalRequest(NamedTuple):
    mode: int
    machine_count: int = 0
    operator_count: int = 0
    cal_first_day: int = 0
    cal_last_day: int = 0
    cal_default_period_set: int = 0
    max_occupancy_issues: int = 0
    occ_resource_unknown: bool = False
    pred_row_edge_count: int = 0
    cascade_primary_row: int = 0
    cascade_primary_unchanged: bool = False
    cal_period_sets: Sequence[CalPeriodSetRow] = ()
    cal_periods: Sequence[CalPeriodRow] = ()
    cal_global_days: Sequence[CalGlobalDayRow] = ()
    cal_personal_days: Sequence[CalPersonalDayRow] = ()
    cal_shift_profiles: Sequence[CalShiftProfileRow] = ()
    cal_shift_days: Sequence[CalShiftDayRow] = ()
    cal_machines: Sequence[CalMachineRow] = ()
    cal_operators: Sequence[CalOperatorRow] = ()
    downtimes: Sequence[DowntimeInputRow] = ()
    qual_machine_types: Sequence[RcMachineTypeInputRow] = ()
    qual_authorizations: Sequence[RcAuthorizationInputRow] = ()
    qual_operators: Sequence[RcOperatorInputRow] = ()
    qual_skills: Sequence[RcSkillInputRow] = ()
    qual_queries: Sequence[EvalQualQueryRow] = ()
    dur_queries: Sequence[EvalDurQueryRow] = ()
    downtime_queries: Sequence[EvalDowntimeQueryRow] = ()
    bound_queries: Sequence[EvalBoundQueryRow] = ()
    pred_edges: Sequence[EvalPredEdgeRow] = ()
    split_groups: Sequence[EvalCountRow] = ()
    split_members: Sequence[EvalSpanRow] = ()
    occ_intervals: Sequence[EvalOccIntervalRow] = ()
    occ_holders: Sequence[EvalOccHolderRow] = ()
    occ_checks: Sequence[EvalOccCheckRow] = ()
    adopt_segments: Sequence[EvalAdoptSegmentRow] = ()
    adjustments: Sequence[EvalAdjustmentRow] = ()
    cascade_rows: Sequence[EvalCascadeRow] = ()
    cascade_ops: Sequence[EvalCascadeOpRow] = ()
    cascade_preds: Sequence[EvalIndexRow] = ()


class EvalResponse(NamedTuple):
    occ_limit_exceeded: bool
    adopt_overlap: bool
    cascade_blocked: bool
    cascade_block_kind: int
    cascade_block_idx: int
    qual_violations: List[EvalQualViolationRow]
    dur_verdicts: List[EvalDurVerdictRow]
    downtime_hits: List[EvalIndexRow]
    bound_violations: List[EvalIndexRow]
    pred_issues: List[EvalPredIssueRow]
    occ_issues: List[EvalOccIssueRow]
    adjust_results: List[EvalAdjustResultRow]
    cascade_applied: List[EvalCascadeAppliedRow]


class ProjectRequest(NamedTuple):
    output_mask: int = 0
    mode: int = 0
    need_hit_details: bool = False
    max_intersections: int = 0
    machine_count: int = 0
    operator_count: int = 0
    window_start_us: int = 0
    window_end_excl_us: int = 0
    downtimes: Sequence[DowntimeInputRow] = ()
    tasks: Sequence[TaskInputRow] = ()
    gantt_tasks: Sequence[GanttTaskInputRow] = ()
    gantt_predecessors: Sequence[GanttPredecessorInputRow] = ()
    gantt_segments: Sequence[GanttSegmentInputRow] = ()
    cal_unread: bool = False
    cal_day_need_pieces: bool = False
    cal_day_need_owned: bool = False
    cal_first_day: int = 0
    cal_last_day: int = 0
    cal_default_period_set: int = 0
    rc_window_idx: int = 0
    rc_end_includes_point: bool = False
    chg_operation_count: int = 0
    dlv_as_of_us: int = 0
    cal_period_sets: Sequence[CalPeriodSetRow] = ()
    cal_periods: Sequence[CalPeriodRow] = ()
    cal_global_days: Sequence[CalGlobalDayRow] = ()
    cal_personal_days: Sequence[CalPersonalDayRow] = ()
    cal_shift_profiles: Sequence[CalShiftProfileRow] = ()
    cal_shift_days: Sequence[CalShiftDayRow] = ()
    cal_machines: Sequence[CalMachineRow] = ()
    cal_operators: Sequence[CalOperatorRow] = ()
    windows: Sequence[WindowInputRow] = ()
    arrangements: Sequence[ArrangementInputRow] = ()
    cal_day_policy_queries: Sequence[CalDayPolicyQueryRow] = ()
    cal_day_projection_queries: Sequence[CalDayProjectionQueryRow] = ()
    rc_rows: Sequence[RcRowInputRow] = ()
    rc_work_types: Sequence[RcWorkTypeInputRow] = ()
    rc_machines: Sequence[RcMachineInputRow] = ()
    rc_machine_types: Sequence[RcMachineTypeInputRow] = ()
    rc_authorizations: Sequence[RcAuthorizationInputRow] = ()
    rc_operators: Sequence[RcOperatorInputRow] = ()
    rc_skills: Sequence[RcSkillInputRow] = ()
    occ_sources: Sequence[OccSourceInputRow] = ()
    occ_rows: Sequence[OccRowInputRow] = ()
    occ_subjects: Sequence[OccSubjectInputRow] = ()
    occ_queries: Sequence[OccQueryInputRow] = ()
    chg_sources: Sequence[ChgSourceRow] = ()
    chg_arrangements: Sequence[ChgArrangementRow] = ()
    chg_scans: Sequence[ChgScanRow] = ()
    chg_scope_operations: Sequence[ChgScopeOperationRow] = ()
    dlv_batches: Sequence[DlvBatchInputRow] = ()
    dlv_operations: Sequence[DlvOperationInputRow] = ()
    dlv_summary_groups: Sequence[DlvSummaryGroupRow] = ()
    dlv_summary_members: Sequence[DlvBatchRefRow] = ()
    dlv_pairs: Sequence[DlvPairRow] = ()
    dlv_overdue_members: Sequence[DlvBatchRefRow] = ()
    delay_sources: Sequence[DelaySourceInputRow] = ()
    delay_source_members: Sequence[DelaySourceMemberInputRow] = ()
    delay_targets: Sequence[DelayTargetInputRow] = ()
    delay_nodes: Sequence[DelayNodeInputRow] = ()
    delay_node_segments: Sequence[DelayNodeSegmentInputRow] = ()
    delay_predecessors: Sequence[DelayPredecessorInputRow] = ()
    delay_gates: Sequence[DelayGateInputRow] = ()


class ProjectResponse(NamedTuple):
    limit_exceeded: bool
    overlapped_task_count: int
    machine_impacts: List[MachineDowntimeImpactRow]
    task_overlaps: List[TaskDowntimeOverlapRow]
    task_hits: List[TaskDowntimeHitRow]
    gantt_critical_tasks: List[GanttCriticalTaskRow]
    gantt_critical_edges: List[GanttCriticalEdgeRow]
    cal_day_policies: List[CalDayPolicyRow]
    cal_day_policy_windows: List[CalDaySpanRow]
    cal_day_owned: List[CalDayOwnedRow]
    cal_day_natural_days: List[CalDayNaturalDayRow]
    cal_day_pieces: List[CalDayPieceRow]
    cal_day_downtimes: List[CalDaySpanRow]
    rc_issue_counts: List[RcIssueCountRow]
    occ_subject_facts: List[OccSubjectRow]
    occ_query_facts: List[OccQueryRow]
    occ_buckets: List[OccBucketRow]
    occ_cells: List[OccCellRow]
    occ_day_cells: List[OccDayCellRow]
    occ_details: List[OccDetailRow]
    occ_spans: List[OccSpanRow]
    occ_span_ops: List[OccOpRow]
    occ_span_row_ranks: List[OccRowRankRow]
    occ_segments: List[OccSegmentRow]
    occ_conflict_segments: List[OccConflictSegmentRow]
    occ_conflict_segment_ops: List[OccOpRow]
    chg_scan_results: List[ChgScanResultRow]
    chg_covered: List[ChgCoveredRow]
    chg_events: List[ChgEventRow]
    chg_gaps: List[ChgGapRow]
    chg_conflicts: List[ChgConflictRow]
    chg_consulted: List[ChgConsultedRow]
    dlv_verdicts: List[DlvVerdictRow]
    dlv_summaries: List[DlvSummaryRow]
    dlv_pair_deltas: List[DlvPairDeltaRow]
    dlv_overdue_items: List[DlvOverdueItemRow]
    delay_results: List[DelayResultRow]
    delay_buckets: List[DelayBucketRow]
    delay_proofs: List[DelayProofRow]
    delay_focuses: List[DelayFocusRow]
    delay_focus_members: List[DelayFocusMemberRow]


class AdmissionRejection(NamedTuple):
    code: int
    subject_idx: int


class CommandObservation(NamedTuple):
    elapsed_us: int


class _Reader:
    def __init__(self, buf: bytes) -> None:
        self._buf = memoryview(buf)
        self._offset = 0

    def _take(self, size: int) -> memoryview:
        start = self._offset
        end = start + size
        if end > len(self._buf):
            raise WireFormatError("内核响应字节不足")
        self._offset = end
        return self._buf[start:end]

    def fixed(self, layout: struct.Struct) -> Tuple[Any, ...]:
        return layout.unpack(self._take(layout.size))

    def rows(self, layout: struct.Struct) -> Iterator[Tuple[Any, ...]]:
        (count,) = self.fixed(_LIST_COUNT)
        return layout.iter_unpack(self._take(count * layout.size))

    def finish(self) -> None:
        if self._offset != len(self._buf):
            raise WireFormatError("内核响应带有多余字节")


def _check_enum(values: Iterable[int], low: int, high: int) -> None:
    for value in values:
        if not low <= value <= high:
            raise WireFormatError("内核响应的枚举值越界")


def encode_request_header(command_id: int, request_seq: int, body_len: int) -> bytes:
    return _REQUEST_HEADER.pack(WIRE_SCHEMA_HASH, command_id, 0, 0, request_seq, body_len)


def decode_response_header(buf: bytes) -> ResponseHeader:
    schema_hash, frame_kind, command_id, reserved, request_seq, det_len, obs_len = _RESPONSE_HEADER.unpack(buf)
    if schema_hash != WIRE_SCHEMA_HASH or reserved != 0:
        raise WireFormatError("内核响应帧头与协议表不符")
    if frame_kind in (FRAME_OK, FRAME_ADMISSION_REJECTED):
        if obs_len != _COMMAND_OBSERVATION_HEAD_0.size:
            raise WireFormatError("内核响应帧头与协议表不符")
    elif frame_kind == FRAME_SOLVE_PROGRESS:
        if obs_len != 0:
            raise WireFormatError("内核响应帧头与协议表不符")
    else:
        raise WireFormatError("内核响应帧头与协议表不符")
    return ResponseHeader(frame_kind, command_id, request_seq, det_len, obs_len)


def encode_preflight_request(message: PreflightRequest) -> bytes:
    parts = [_PREFLIGHT_REQUEST_HEAD_0.pack(message.mode, message.machine_count, message.operator_count, message.cal_first_day, message.cal_last_day, message.cal_default_period_set, message.window_start_us, message.window_end_excl_us, message.auto_assign, message.evaluate_capacity)]
    parts.append(_LIST_COUNT.pack(len(message.cal_period_sets)))
    parts.extend(_CAL_PERIOD_SET_ROW.pack(*row) for row in message.cal_period_sets)
    parts.append(_LIST_COUNT.pack(len(message.cal_periods)))
    parts.extend(_CAL_PERIOD_ROW.pack(*row) for row in message.cal_periods)
    parts.append(_LIST_COUNT.pack(len(message.cal_global_days)))
    parts.extend(_CAL_GLOBAL_DAY_ROW.pack(*row) for row in message.cal_global_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_personal_days)))
    parts.extend(_CAL_PERSONAL_DAY_ROW.pack(*row) for row in message.cal_personal_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_profiles)))
    parts.extend(_CAL_SHIFT_PROFILE_ROW.pack(*row) for row in message.cal_shift_profiles)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_days)))
    parts.extend(_CAL_SHIFT_DAY_ROW.pack(*row) for row in message.cal_shift_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_machines)))
    parts.extend(_CAL_MACHINE_ROW.pack(*row) for row in message.cal_machines)
    parts.append(_LIST_COUNT.pack(len(message.cal_operators)))
    parts.extend(_CAL_OPERATOR_ROW.pack(*row) for row in message.cal_operators)
    parts.append(_LIST_COUNT.pack(len(message.downtimes)))
    parts.extend(_DOWNTIME_INPUT_ROW.pack(*row) for row in message.downtimes)
    parts.append(_LIST_COUNT.pack(len(message.qual_machine_types)))
    parts.extend(_RC_MACHINE_TYPE_INPUT_ROW.pack(*row) for row in message.qual_machine_types)
    parts.append(_LIST_COUNT.pack(len(message.qual_authorizations)))
    parts.extend(_RC_AUTHORIZATION_INPUT_ROW.pack(*row) for row in message.qual_authorizations)
    parts.append(_LIST_COUNT.pack(len(message.qual_operators)))
    parts.extend(_RC_OPERATOR_INPUT_ROW.pack(*row) for row in message.qual_operators)
    parts.append(_LIST_COUNT.pack(len(message.qual_skills)))
    parts.extend(_RC_SKILL_INPUT_ROW.pack(*row) for row in message.qual_skills)
    parts.append(_LIST_COUNT.pack(len(message.pf_ops)))
    parts.extend(_PF_OP_ROW.pack(*row) for row in message.pf_ops)
    parts.append(_LIST_COUNT.pack(len(message.pf_preds)))
    parts.extend(_PF_INDEX_ROW.pack(*row) for row in message.pf_preds)
    parts.append(_LIST_COUNT.pack(len(message.pf_chain)))
    parts.extend(_PF_CHAIN_ROW.pack(*row) for row in message.pf_chain)
    parts.append(_LIST_COUNT.pack(len(message.pf_ledger)))
    parts.extend(_PF_LEDGER_ROW.pack(*row) for row in message.pf_ledger)
    parts.append(_LIST_COUNT.pack(len(message.pf_frozen_segs)))
    parts.extend(_PF_FROZEN_SEG_ROW.pack(*row) for row in message.pf_frozen_segs)
    parts.append(_LIST_COUNT.pack(len(message.pf_cycles)))
    parts.extend(_PF_CYCLE_ROW.pack(*row) for row in message.pf_cycles)
    parts.append(_LIST_COUNT.pack(len(message.pf_seeds)))
    parts.extend(_PF_SEED_ROW.pack(*row) for row in message.pf_seeds)
    parts.append(_LIST_COUNT.pack(len(message.pf_outside)))
    parts.extend(_PF_OUTSIDE_ROW.pack(*row) for row in message.pf_outside)
    parts.append(_LIST_COUNT.pack(len(message.pf_unproven_machines)))
    parts.extend(_PF_UNPROVEN_MACHINE_ROW.pack(*row) for row in message.pf_unproven_machines)
    parts.append(_LIST_COUNT.pack(len(message.pf_unproven_operators)))
    parts.extend(_PF_UNPROVEN_OPERATOR_ROW.pack(*row) for row in message.pf_unproven_operators)
    parts.append(_LIST_COUNT.pack(len(message.pf_fixed)))
    parts.extend(_PF_FIXED_ROW.pack(*row) for row in message.pf_fixed)
    return b"".join(parts)


def decode_preflight_response(buf: bytes) -> PreflightResponse:
    reader = _Reader(buf)
    cap_sufficient, cap_demand_us, cap_supply_hi, cap_supply_lo, cap_max_ext_us, cap_has_latest_ready, cap_latest_ready_day, cap_has_bottleneck, cap_bottleneck_work_type, cap_has_recommended, cap_recommended_day, cap_has_serial_min_end, cap_serial_min_end_day, cap_fixed_conflict, cap_unprovable, cap_capacity_short, cap_ext_short, cap_ready_short, cap_serial_short = reader.fixed(_PREFLIGHT_RESPONSE_HEAD_0)
    row_states = [PfRowStateRow._make(values) for values in reader.rows(_PF_ROW_STATE_ROW)]
    _check_enum((row.status for row in row_states), PF_ELIGIBLE, PF_PROTECTED)
    admit_issues = [PfAdmitIssueRow._make(values) for values in reader.rows(_PF_ADMIT_ISSUE_ROW)]
    _check_enum((row.kind for row in admit_issues), PF_ADMIT_INTERVAL_UNKNOWN, PF_ADMIT_PREDECESSOR_EXCLUDED)
    seed_issues = [HeldIssueRow._make(values) for values in reader.rows(_HELD_ISSUE_ROW)]
    _check_enum((row.code for row in seed_issues), PF_SEED_CYCLE_CONFLICT, PF_SEED_OPERATION_EXCLUDED)
    _check_enum((row.pred_basis for row in seed_issues), PF_FINISH_COMPLETED, PF_FINISH_HOLD_WINDOW)
    tail_downtimes = [PfTailDowntimeRow._make(values) for values in reader.rows(_PF_TAIL_DOWNTIME_ROW)]
    scan_conflicts = [PfScanConflictRow._make(values) for values in reader.rows(_PF_SCAN_CONFLICT_ROW)]
    mandatory_skips = [PfMandatorySkipRow._make(values) for values in reader.rows(_PF_MANDATORY_SKIP_ROW)]
    _check_enum((row.seed_basis for row in mandatory_skips), FIXED_BASIS_ACTUAL, FIXED_BASIS_BASELINE_FILL)
    order_violations = [PfOrderViolationRow._make(values) for values in reader.rows(_PF_ORDER_VIOLATION_ROW)]
    _check_enum((row.start_basis for row in order_violations), FIXED_BASIS_ACTUAL, FIXED_BASIS_BASELINE_FILL)
    _check_enum((row.pred_basis for row in order_violations), PF_FINISH_COMPLETED, PF_FINISH_HOLD_WINDOW)
    window_blocks = [PfWindowBlockRow._make(values) for values in reader.rows(_PF_WINDOW_BLOCK_ROW)]
    _check_enum((row.succ_basis for row in window_blocks), FIXED_BASIS_ACTUAL, FIXED_BASIS_BASELINE_FILL)
    _check_enum((row.seed_basis for row in window_blocks), FIXED_BASIS_ACTUAL, FIXED_BASIS_BASELINE_FILL)
    paused_warnings = [PfPausedWarningRow._make(values) for values in reader.rows(_PF_PAUSED_WARNING_ROW)]
    hard_reasons = [PfHardReasonRow._make(values) for values in reader.rows(_PF_HARD_REASON_ROW)]
    _check_enum((row.reason for row in hard_reasons), PF_HARD_INTERVAL_UNKNOWN, PF_HARD_CALENDAR_NO_WORKING_TIME)
    reader.finish()
    return PreflightResponse(cap_sufficient, cap_demand_us, cap_supply_hi, cap_supply_lo, cap_max_ext_us, cap_has_latest_ready, cap_latest_ready_day, cap_has_bottleneck, cap_bottleneck_work_type, cap_has_recommended, cap_recommended_day, cap_has_serial_min_end, cap_serial_min_end_day, cap_fixed_conflict, cap_unprovable, cap_capacity_short, cap_ext_short, cap_ready_short, cap_serial_short, row_states, admit_issues, seed_issues, tail_downtimes, scan_conflicts, mandatory_skips, order_violations, window_blocks, paused_warnings, hard_reasons)


def encode_solve_request(message: SolveRequest) -> bytes:
    parts = [_SOLVE_REQUEST_HEAD_0.pack(message.algo_mode, message.search_depth_tier, message.objective, message.dispatch_mode, message.sort_strategy, message.dispatch_rule, message.graph_search_enabled, message.auto_assign, message.priority_weight, message.due_weight, message.machine_count, message.operator_count, message.cal_first_day, message.cal_last_day, message.cal_default_period_set, message.window_start_us, message.window_end_excl_us)]
    parts.append(_LIST_COUNT.pack(len(message.cal_period_sets)))
    parts.extend(_CAL_PERIOD_SET_ROW.pack(*row) for row in message.cal_period_sets)
    parts.append(_LIST_COUNT.pack(len(message.cal_periods)))
    parts.extend(_CAL_PERIOD_ROW.pack(*row) for row in message.cal_periods)
    parts.append(_LIST_COUNT.pack(len(message.cal_global_days)))
    parts.extend(_CAL_GLOBAL_DAY_ROW.pack(*row) for row in message.cal_global_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_personal_days)))
    parts.extend(_CAL_PERSONAL_DAY_ROW.pack(*row) for row in message.cal_personal_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_profiles)))
    parts.extend(_CAL_SHIFT_PROFILE_ROW.pack(*row) for row in message.cal_shift_profiles)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_days)))
    parts.extend(_CAL_SHIFT_DAY_ROW.pack(*row) for row in message.cal_shift_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_machines)))
    parts.extend(_CAL_MACHINE_ROW.pack(*row) for row in message.cal_machines)
    parts.append(_LIST_COUNT.pack(len(message.cal_operators)))
    parts.extend(_CAL_OPERATOR_ROW.pack(*row) for row in message.cal_operators)
    parts.append(_LIST_COUNT.pack(len(message.downtimes)))
    parts.extend(_DOWNTIME_INPUT_ROW.pack(*row) for row in message.downtimes)
    parts.append(_LIST_COUNT.pack(len(message.qual_machine_types)))
    parts.extend(_RC_MACHINE_TYPE_INPUT_ROW.pack(*row) for row in message.qual_machine_types)
    parts.append(_LIST_COUNT.pack(len(message.solve_authorizations)))
    parts.extend(_SOLVE_AUTHORIZATION_ROW.pack(*row) for row in message.solve_authorizations)
    parts.append(_LIST_COUNT.pack(len(message.qual_operators)))
    parts.extend(_RC_OPERATOR_INPUT_ROW.pack(*row) for row in message.qual_operators)
    parts.append(_LIST_COUNT.pack(len(message.qual_skills)))
    parts.extend(_RC_SKILL_INPUT_ROW.pack(*row) for row in message.qual_skills)
    parts.append(_LIST_COUNT.pack(len(message.solve_batches)))
    parts.extend(_SOLVE_BATCH_ROW.pack(*row) for row in message.solve_batches)
    parts.append(_LIST_COUNT.pack(len(message.solve_ops)))
    parts.extend(_SOLVE_OP_ROW.pack(*row) for row in message.solve_ops)
    parts.append(_LIST_COUNT.pack(len(message.solve_preds)))
    parts.extend(_SOLVE_PRED_ROW.pack(*row) for row in message.solve_preds)
    parts.append(_LIST_COUNT.pack(len(message.solve_ext_groups)))
    parts.extend(_SOLVE_EXT_GROUP_ROW.pack(*row) for row in message.solve_ext_groups)
    parts.append(_LIST_COUNT.pack(len(message.solve_seeds)))
    parts.extend(_SOLVE_SEED_ROW.pack(*row) for row in message.solve_seeds)
    parts.append(_LIST_COUNT.pack(len(message.solve_seed_segs)))
    parts.extend(_SOLVE_SEED_SEG_ROW.pack(*row) for row in message.solve_seed_segs)
    parts.append(_LIST_COUNT.pack(len(message.solve_fills)))
    parts.extend(_SOLVE_FILL_ROW.pack(*row) for row in message.solve_fills)
    parts.append(_LIST_COUNT.pack(len(message.solve_unproven)))
    parts.extend(_SOLVE_UNPROVEN_ROW.pack(*row) for row in message.solve_unproven)
    parts.append(_LIST_COUNT.pack(len(message.solve_outside)))
    parts.extend(_SOLVE_OUTSIDE_ROW.pack(*row) for row in message.solve_outside)
    parts.append(_LIST_COUNT.pack(len(message.solve_changeover_bg)))
    parts.extend(_SOLVE_CHANGEOVER_BG_ROW.pack(*row) for row in message.solve_changeover_bg)
    return b"".join(parts)


def decode_solve_response(buf: bytes) -> SolveResponse:
    reader = _Reader(buf)
    has_selected_card, selected_card_idx, proc_budget_decodes, proc_consumed_decodes, proc_reused_decodes, proc_stop_reason, proc_has_first_complete, proc_first_complete_seq = reader.fixed(_SOLVE_RESPONSE_HEAD_0)
    _check_enum((proc_stop_reason,), SOLVE_STOP_GREEDY_SINGLE_CONSTRUCTION, SOLVE_STOP_SEARCH_EXHAUSTED)
    held_issues = [HeldIssueRow._make(values) for values in reader.rows(_HELD_ISSUE_ROW)]
    _check_enum((row.code for row in held_issues), PF_SEED_CYCLE_CONFLICT, PF_SEED_OPERATION_EXCLUDED)
    _check_enum((row.pred_basis for row in held_issues), PF_FINISH_COMPLETED, PF_FINISH_HOLD_WINDOW)
    solve_fill_issues = [SolveFillIssueRow._make(values) for values in reader.rows(_SOLVE_FILL_ISSUE_ROW)]
    _check_enum((row.code for row in solve_fill_issues), SOLVE_FILL_EXECUTION_OVERLAP, SOLVE_FILL_CAPACITY_EXCEEDED)
    solve_cards = [SolveCardRow._make(values) for values in reader.rows(_SOLVE_CARD_ROW)]
    _check_enum((row.role for row in solve_cards), SOLVE_CARD_BUSINESS_REPRESENTATIVE, SOLVE_CARD_GLOBAL_REOPTIMIZE)
    _check_enum((row.pub_status for row in solve_cards), SOLVE_PUB_VALID, SOLVE_PUB_REJECTED)
    _check_enum((row.reused_from for row in solve_cards), SOLVE_CARD_BUSINESS_REPRESENTATIVE, SOLVE_CARD_GLOBAL_REOPTIMIZE)
    _check_enum((row.cut_status for row in solve_cards), SOLVE_CUT_NONE, SOLVE_CUT_LATEST_FEASIBLE)
    _check_enum((row.origin_stage for row in solve_cards), SOLVE_STAGE_CONSTRUCT, SOLVE_STAGE_ITERATED_GREEDY)
    _check_enum((row.origin_objective for row in solve_cards), SOLVE_OBJ_MIN_OVERDUE, SOLVE_OBJ_MIN_CHANGEOVER)
    _check_enum((row.dispatch_mode for row in solve_cards), SOLVE_DISPATCH_BATCH_ORDER, SOLVE_DISPATCH_SGS)
    _check_enum((row.sort_strategy for row in solve_cards), SOLVE_SORT_PRIORITY, SOLVE_SORT_FIFO)
    _check_enum((row.dispatch_rule for row in solve_cards), SOLVE_RULE_SLACK, SOLVE_RULE_ATC)
    _check_enum((row.completion_kind for row in solve_cards), SOLVE_COMPLETE, SOLVE_PARTIAL_UNKNOWN)
    solve_card_fills = [SolveCardFillRow._make(values) for values in reader.rows(_SOLVE_CARD_FILL_ROW)]
    solve_card_rush_batches = [SolveCardRushBatchRow._make(values) for values in reader.rows(_SOLVE_CARD_RUSH_BATCH_ROW)]
    solve_results = [SolveResultRow._make(values) for values in reader.rows(_SOLVE_RESULT_ROW)]
    solve_failures = [SolveFailureRow._make(values) for values in reader.rows(_SOLVE_FAILURE_ROW)]
    _check_enum((row.code for row in solve_failures), SOLVE_FAIL_SCHEDULE_WINDOW_EXCEEDED, SOLVE_FAIL_GRAPH_FIXED_SUCCESSOR_ORDER_CONFLICT)
    solve_failure_conflicts = [SolveFailureConflictRow._make(values) for values in reader.rows(_SOLVE_FAILURE_CONFLICT_ROW)]
    solve_card_pre_exclusions = [SolveCardPreExclusionRow._make(values) for values in reader.rows(_SOLVE_CARD_PRE_EXCLUSION_ROW)]
    _check_enum((row.code for row in solve_card_pre_exclusions), SOLVE_PRE_EXCLUDE_CALENDAR_NO_WORKING_TIME, SOLVE_PRE_EXCLUDE_PREDECESSOR_EXCLUDED)
    solve_card_rejections = [SolveCardRejectionRow._make(values) for values in reader.rows(_SOLVE_CARD_REJECTION_ROW)]
    _check_enum((row.code for row in solve_card_rejections), SOLVE_REJECT_EMPTY_PLAN, SOLVE_REJECT_PRED_BLOCKED_BY_FIXED)
    _check_enum((row.succ_basis for row in solve_card_rejections), FIXED_BASIS_ACTUAL, FIXED_BASIS_BASELINE_FILL)
    proc_directions = [ProcDirectionRow._make(values) for values in reader.rows(_PROC_DIRECTION_ROW)]
    _check_enum((row.objective for row in proc_directions), SOLVE_OBJ_MIN_OVERDUE, SOLVE_OBJ_MIN_CHANGEOVER)
    _check_enum((row.status for row in proc_directions), SOLVE_DIR_SEARCHED, SOLVE_DIR_NOT_APPLICABLE)
    _check_enum((row.winner_reason for row in proc_directions), SOLVE_WINNER_CHOSEN, SOLVE_WINNER_PARTIAL_SCOPES_INCOMPARABLE)
    proc_stages = [ProcStageRow._make(values) for values in reader.rows(_PROC_STAGE_ROW)]
    _check_enum((row.stage for row in proc_stages), SOLVE_STAGE_CONSTRUCT, SOLVE_STAGE_ITERATED_GREEDY)
    proc_scopes = [ProcScopeRow._make(values) for values in reader.rows(_PROC_SCOPE_ROW)]
    _check_enum((row.objective_scope for row in proc_scopes), SOLVE_COMPLETE, SOLVE_PARTIAL_UNKNOWN)
    proc_scope_ops = [ProcScopeOpRow._make(values) for values in reader.rows(_PROC_SCOPE_OP_ROW)]
    proc_scope_batches = [ProcScopeBatchRow._make(values) for values in reader.rows(_PROC_SCOPE_BATCH_ROW)]
    proc_points = [ProcPointRow._make(values) for values in reader.rows(_PROC_POINT_ROW)]
    _check_enum((row.stage for row in proc_points), SOLVE_STAGE_CONSTRUCT, SOLVE_STAGE_ITERATED_GREEDY)
    _check_enum((row.origin_objective for row in proc_points), SOLVE_OBJ_MIN_OVERDUE, SOLVE_OBJ_MIN_CHANGEOVER)
    proc_point_scores = [ProcPointScoreRow._make(values) for values in reader.rows(_PROC_POINT_SCORE_ROW)]
    reader.finish()
    return SolveResponse(has_selected_card, selected_card_idx, proc_budget_decodes, proc_consumed_decodes, proc_reused_decodes, proc_stop_reason, proc_has_first_complete, proc_first_complete_seq, held_issues, solve_fill_issues, solve_cards, solve_card_fills, solve_card_rush_batches, solve_results, solve_failures, solve_failure_conflicts, solve_card_pre_exclusions, solve_card_rejections, proc_directions, proc_stages, proc_scopes, proc_scope_ops, proc_scope_batches, proc_points, proc_point_scores)


def decode_solve_progress(buf: bytes) -> SolveProgress:
    reader = _Reader(buf)
    completed_decodes, total_budget_decodes, stage = reader.fixed(_SOLVE_PROGRESS_HEAD_0)
    _check_enum((stage,), SOLVE_STAGE_CONSTRUCT, SOLVE_STAGE_ITERATED_GREEDY)
    reader.finish()
    return SolveProgress(completed_decodes, total_budget_decodes, stage)


def encode_eval_request(message: EvalRequest) -> bytes:
    parts = [_EVAL_REQUEST_HEAD_0.pack(message.mode, message.machine_count, message.operator_count, message.cal_first_day, message.cal_last_day, message.cal_default_period_set, message.max_occupancy_issues, message.occ_resource_unknown, message.pred_row_edge_count, message.cascade_primary_row, message.cascade_primary_unchanged)]
    parts.append(_LIST_COUNT.pack(len(message.cal_period_sets)))
    parts.extend(_CAL_PERIOD_SET_ROW.pack(*row) for row in message.cal_period_sets)
    parts.append(_LIST_COUNT.pack(len(message.cal_periods)))
    parts.extend(_CAL_PERIOD_ROW.pack(*row) for row in message.cal_periods)
    parts.append(_LIST_COUNT.pack(len(message.cal_global_days)))
    parts.extend(_CAL_GLOBAL_DAY_ROW.pack(*row) for row in message.cal_global_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_personal_days)))
    parts.extend(_CAL_PERSONAL_DAY_ROW.pack(*row) for row in message.cal_personal_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_profiles)))
    parts.extend(_CAL_SHIFT_PROFILE_ROW.pack(*row) for row in message.cal_shift_profiles)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_days)))
    parts.extend(_CAL_SHIFT_DAY_ROW.pack(*row) for row in message.cal_shift_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_machines)))
    parts.extend(_CAL_MACHINE_ROW.pack(*row) for row in message.cal_machines)
    parts.append(_LIST_COUNT.pack(len(message.cal_operators)))
    parts.extend(_CAL_OPERATOR_ROW.pack(*row) for row in message.cal_operators)
    parts.append(_LIST_COUNT.pack(len(message.downtimes)))
    parts.extend(_DOWNTIME_INPUT_ROW.pack(*row) for row in message.downtimes)
    parts.append(_LIST_COUNT.pack(len(message.qual_machine_types)))
    parts.extend(_RC_MACHINE_TYPE_INPUT_ROW.pack(*row) for row in message.qual_machine_types)
    parts.append(_LIST_COUNT.pack(len(message.qual_authorizations)))
    parts.extend(_RC_AUTHORIZATION_INPUT_ROW.pack(*row) for row in message.qual_authorizations)
    parts.append(_LIST_COUNT.pack(len(message.qual_operators)))
    parts.extend(_RC_OPERATOR_INPUT_ROW.pack(*row) for row in message.qual_operators)
    parts.append(_LIST_COUNT.pack(len(message.qual_skills)))
    parts.extend(_RC_SKILL_INPUT_ROW.pack(*row) for row in message.qual_skills)
    parts.append(_LIST_COUNT.pack(len(message.qual_queries)))
    parts.extend(_EVAL_QUAL_QUERY_ROW.pack(*row) for row in message.qual_queries)
    parts.append(_LIST_COUNT.pack(len(message.dur_queries)))
    parts.extend(_EVAL_DUR_QUERY_ROW.pack(*row) for row in message.dur_queries)
    parts.append(_LIST_COUNT.pack(len(message.downtime_queries)))
    parts.extend(_EVAL_DOWNTIME_QUERY_ROW.pack(*row) for row in message.downtime_queries)
    parts.append(_LIST_COUNT.pack(len(message.bound_queries)))
    parts.extend(_EVAL_BOUND_QUERY_ROW.pack(*row) for row in message.bound_queries)
    parts.append(_LIST_COUNT.pack(len(message.pred_edges)))
    parts.extend(_EVAL_PRED_EDGE_ROW.pack(*row) for row in message.pred_edges)
    parts.append(_LIST_COUNT.pack(len(message.split_groups)))
    parts.extend(_EVAL_COUNT_ROW.pack(*row) for row in message.split_groups)
    parts.append(_LIST_COUNT.pack(len(message.split_members)))
    parts.extend(_EVAL_SPAN_ROW.pack(*row) for row in message.split_members)
    parts.append(_LIST_COUNT.pack(len(message.occ_intervals)))
    parts.extend(_EVAL_OCC_INTERVAL_ROW.pack(*row) for row in message.occ_intervals)
    parts.append(_LIST_COUNT.pack(len(message.occ_holders)))
    parts.extend(_EVAL_OCC_HOLDER_ROW.pack(*row) for row in message.occ_holders)
    parts.append(_LIST_COUNT.pack(len(message.occ_checks)))
    parts.extend(_EVAL_OCC_CHECK_ROW.pack(*row) for row in message.occ_checks)
    parts.append(_LIST_COUNT.pack(len(message.adopt_segments)))
    parts.extend(_EVAL_ADOPT_SEGMENT_ROW.pack(*row) for row in message.adopt_segments)
    parts.append(_LIST_COUNT.pack(len(message.adjustments)))
    parts.extend(_EVAL_ADJUSTMENT_ROW.pack(*row) for row in message.adjustments)
    parts.append(_LIST_COUNT.pack(len(message.cascade_rows)))
    parts.extend(_EVAL_CASCADE_ROW.pack(*row) for row in message.cascade_rows)
    parts.append(_LIST_COUNT.pack(len(message.cascade_ops)))
    parts.extend(_EVAL_CASCADE_OP_ROW.pack(*row) for row in message.cascade_ops)
    parts.append(_LIST_COUNT.pack(len(message.cascade_preds)))
    parts.extend(_EVAL_INDEX_ROW.pack(*row) for row in message.cascade_preds)
    return b"".join(parts)


def decode_eval_response(buf: bytes) -> EvalResponse:
    reader = _Reader(buf)
    occ_limit_exceeded, adopt_overlap, cascade_blocked, cascade_block_kind, cascade_block_idx = reader.fixed(_EVAL_RESPONSE_HEAD_0)
    _check_enum((cascade_block_kind,), CASCADE_BLOCK_ROW_REJECTED, CASCADE_BLOCK_ROW_STARTED)
    qual_violations = [EvalQualViolationRow._make(values) for values in reader.rows(_EVAL_QUAL_VIOLATION_ROW)]
    _check_enum((row.code for row in qual_violations), VIOLATION_MACHINE_MISSING, VIOLATION_EXECUTION_RESOURCE_UNKNOWN)
    dur_verdicts = [EvalDurVerdictRow._make(values) for values in reader.rows(_EVAL_DUR_VERDICT_ROW)]
    _check_enum((row.verdict for row in dur_verdicts), DUR_MATCHES, DUR_UNPROVEN)
    downtime_hits = [EvalIndexRow._make(values) for values in reader.rows(_EVAL_INDEX_ROW)]
    bound_violations = [EvalIndexRow._make(values) for values in reader.rows(_EVAL_INDEX_ROW)]
    pred_issues = [EvalPredIssueRow._make(values) for values in reader.rows(_EVAL_PRED_ISSUE_ROW)]
    _check_enum((row.code for row in pred_issues), VIOLATION_MACHINE_MISSING, VIOLATION_EXECUTION_RESOURCE_UNKNOWN)
    occ_issues = [EvalOccIssueRow._make(values) for values in reader.rows(_EVAL_OCC_ISSUE_ROW)]
    _check_enum((row.code for row in occ_issues), VIOLATION_MACHINE_MISSING, VIOLATION_EXECUTION_RESOURCE_UNKNOWN)
    adjust_results = [EvalAdjustResultRow._make(values) for values in reader.rows(_EVAL_ADJUST_RESULT_ROW)]
    _check_enum((row.outcome for row in adjust_results), ADJUST_APPLIED, ADJUST_POINT_CALENDAR_CONFLICT)
    cascade_applied = [EvalCascadeAppliedRow._make(values) for values in reader.rows(_EVAL_CASCADE_APPLIED_ROW)]
    reader.finish()
    return EvalResponse(occ_limit_exceeded, adopt_overlap, cascade_blocked, cascade_block_kind, cascade_block_idx, qual_violations, dur_verdicts, downtime_hits, bound_violations, pred_issues, occ_issues, adjust_results, cascade_applied)


def encode_project_request(message: ProjectRequest) -> bytes:
    parts = [_PROJECT_REQUEST_HEAD_0.pack(message.output_mask, message.mode, message.need_hit_details, message.max_intersections, message.machine_count, message.operator_count, message.window_start_us, message.window_end_excl_us)]
    parts.append(_LIST_COUNT.pack(len(message.downtimes)))
    parts.extend(_DOWNTIME_INPUT_ROW.pack(*row) for row in message.downtimes)
    parts.append(_LIST_COUNT.pack(len(message.tasks)))
    parts.extend(_TASK_INPUT_ROW.pack(*row) for row in message.tasks)
    parts.append(_LIST_COUNT.pack(len(message.gantt_tasks)))
    parts.extend(_GANTT_TASK_INPUT_ROW.pack(*row) for row in message.gantt_tasks)
    parts.append(_LIST_COUNT.pack(len(message.gantt_predecessors)))
    parts.extend(_GANTT_PREDECESSOR_INPUT_ROW.pack(*row) for row in message.gantt_predecessors)
    parts.append(_LIST_COUNT.pack(len(message.gantt_segments)))
    parts.extend(_GANTT_SEGMENT_INPUT_ROW.pack(*row) for row in message.gantt_segments)
    parts.append(_PROJECT_REQUEST_HEAD_6.pack(message.cal_unread, message.cal_day_need_pieces, message.cal_day_need_owned, message.cal_first_day, message.cal_last_day, message.cal_default_period_set, message.rc_window_idx, message.rc_end_includes_point, message.chg_operation_count, message.dlv_as_of_us))
    parts.append(_LIST_COUNT.pack(len(message.cal_period_sets)))
    parts.extend(_CAL_PERIOD_SET_ROW.pack(*row) for row in message.cal_period_sets)
    parts.append(_LIST_COUNT.pack(len(message.cal_periods)))
    parts.extend(_CAL_PERIOD_ROW.pack(*row) for row in message.cal_periods)
    parts.append(_LIST_COUNT.pack(len(message.cal_global_days)))
    parts.extend(_CAL_GLOBAL_DAY_ROW.pack(*row) for row in message.cal_global_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_personal_days)))
    parts.extend(_CAL_PERSONAL_DAY_ROW.pack(*row) for row in message.cal_personal_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_profiles)))
    parts.extend(_CAL_SHIFT_PROFILE_ROW.pack(*row) for row in message.cal_shift_profiles)
    parts.append(_LIST_COUNT.pack(len(message.cal_shift_days)))
    parts.extend(_CAL_SHIFT_DAY_ROW.pack(*row) for row in message.cal_shift_days)
    parts.append(_LIST_COUNT.pack(len(message.cal_machines)))
    parts.extend(_CAL_MACHINE_ROW.pack(*row) for row in message.cal_machines)
    parts.append(_LIST_COUNT.pack(len(message.cal_operators)))
    parts.extend(_CAL_OPERATOR_ROW.pack(*row) for row in message.cal_operators)
    parts.append(_LIST_COUNT.pack(len(message.windows)))
    parts.extend(_WINDOW_INPUT_ROW.pack(*row) for row in message.windows)
    parts.append(_LIST_COUNT.pack(len(message.arrangements)))
    parts.extend(_ARRANGEMENT_INPUT_ROW.pack(*row) for row in message.arrangements)
    parts.append(_LIST_COUNT.pack(len(message.cal_day_policy_queries)))
    parts.extend(_CAL_DAY_POLICY_QUERY_ROW.pack(*row) for row in message.cal_day_policy_queries)
    parts.append(_LIST_COUNT.pack(len(message.cal_day_projection_queries)))
    parts.extend(_CAL_DAY_PROJECTION_QUERY_ROW.pack(*row) for row in message.cal_day_projection_queries)
    parts.append(_LIST_COUNT.pack(len(message.rc_rows)))
    parts.extend(_RC_ROW_INPUT_ROW.pack(*row) for row in message.rc_rows)
    parts.append(_LIST_COUNT.pack(len(message.rc_work_types)))
    parts.extend(_RC_WORK_TYPE_INPUT_ROW.pack(*row) for row in message.rc_work_types)
    parts.append(_LIST_COUNT.pack(len(message.rc_machines)))
    parts.extend(_RC_MACHINE_INPUT_ROW.pack(*row) for row in message.rc_machines)
    parts.append(_LIST_COUNT.pack(len(message.rc_machine_types)))
    parts.extend(_RC_MACHINE_TYPE_INPUT_ROW.pack(*row) for row in message.rc_machine_types)
    parts.append(_LIST_COUNT.pack(len(message.rc_authorizations)))
    parts.extend(_RC_AUTHORIZATION_INPUT_ROW.pack(*row) for row in message.rc_authorizations)
    parts.append(_LIST_COUNT.pack(len(message.rc_operators)))
    parts.extend(_RC_OPERATOR_INPUT_ROW.pack(*row) for row in message.rc_operators)
    parts.append(_LIST_COUNT.pack(len(message.rc_skills)))
    parts.extend(_RC_SKILL_INPUT_ROW.pack(*row) for row in message.rc_skills)
    parts.append(_LIST_COUNT.pack(len(message.occ_sources)))
    parts.extend(_OCC_SOURCE_INPUT_ROW.pack(*row) for row in message.occ_sources)
    parts.append(_LIST_COUNT.pack(len(message.occ_rows)))
    parts.extend(_OCC_ROW_INPUT_ROW.pack(*row) for row in message.occ_rows)
    parts.append(_LIST_COUNT.pack(len(message.occ_subjects)))
    parts.extend(_OCC_SUBJECT_INPUT_ROW.pack(*row) for row in message.occ_subjects)
    parts.append(_LIST_COUNT.pack(len(message.occ_queries)))
    parts.extend(_OCC_QUERY_INPUT_ROW.pack(*row) for row in message.occ_queries)
    parts.append(_LIST_COUNT.pack(len(message.chg_sources)))
    parts.extend(_CHG_SOURCE_ROW.pack(*row) for row in message.chg_sources)
    parts.append(_LIST_COUNT.pack(len(message.chg_arrangements)))
    parts.extend(_CHG_ARRANGEMENT_ROW.pack(*row) for row in message.chg_arrangements)
    parts.append(_LIST_COUNT.pack(len(message.chg_scans)))
    parts.extend(_CHG_SCAN_ROW.pack(*row) for row in message.chg_scans)
    parts.append(_LIST_COUNT.pack(len(message.chg_scope_operations)))
    parts.extend(_CHG_SCOPE_OPERATION_ROW.pack(*row) for row in message.chg_scope_operations)
    parts.append(_LIST_COUNT.pack(len(message.dlv_batches)))
    parts.extend(_DLV_BATCH_INPUT_ROW.pack(*row) for row in message.dlv_batches)
    parts.append(_LIST_COUNT.pack(len(message.dlv_operations)))
    parts.extend(_DLV_OPERATION_INPUT_ROW.pack(*row) for row in message.dlv_operations)
    parts.append(_LIST_COUNT.pack(len(message.dlv_summary_groups)))
    parts.extend(_DLV_SUMMARY_GROUP_ROW.pack(*row) for row in message.dlv_summary_groups)
    parts.append(_LIST_COUNT.pack(len(message.dlv_summary_members)))
    parts.extend(_DLV_BATCH_REF_ROW.pack(*row) for row in message.dlv_summary_members)
    parts.append(_LIST_COUNT.pack(len(message.dlv_pairs)))
    parts.extend(_DLV_PAIR_ROW.pack(*row) for row in message.dlv_pairs)
    parts.append(_LIST_COUNT.pack(len(message.dlv_overdue_members)))
    parts.extend(_DLV_BATCH_REF_ROW.pack(*row) for row in message.dlv_overdue_members)
    parts.append(_LIST_COUNT.pack(len(message.delay_sources)))
    parts.extend(_DELAY_SOURCE_INPUT_ROW.pack(*row) for row in message.delay_sources)
    parts.append(_LIST_COUNT.pack(len(message.delay_source_members)))
    parts.extend(_DELAY_SOURCE_MEMBER_INPUT_ROW.pack(*row) for row in message.delay_source_members)
    parts.append(_LIST_COUNT.pack(len(message.delay_targets)))
    parts.extend(_DELAY_TARGET_INPUT_ROW.pack(*row) for row in message.delay_targets)
    parts.append(_LIST_COUNT.pack(len(message.delay_nodes)))
    parts.extend(_DELAY_NODE_INPUT_ROW.pack(*row) for row in message.delay_nodes)
    parts.append(_LIST_COUNT.pack(len(message.delay_node_segments)))
    parts.extend(_DELAY_NODE_SEGMENT_INPUT_ROW.pack(*row) for row in message.delay_node_segments)
    parts.append(_LIST_COUNT.pack(len(message.delay_predecessors)))
    parts.extend(_DELAY_PREDECESSOR_INPUT_ROW.pack(*row) for row in message.delay_predecessors)
    parts.append(_LIST_COUNT.pack(len(message.delay_gates)))
    parts.extend(_DELAY_GATE_INPUT_ROW.pack(*row) for row in message.delay_gates)
    return b"".join(parts)


def decode_project_response(buf: bytes) -> ProjectResponse:
    reader = _Reader(buf)
    limit_exceeded, overlapped_task_count = reader.fixed(_PROJECT_RESPONSE_HEAD_0)
    machine_impacts = [MachineDowntimeImpactRow._make(values) for values in reader.rows(_MACHINE_DOWNTIME_IMPACT_ROW)]
    task_overlaps = [TaskDowntimeOverlapRow._make(values) for values in reader.rows(_TASK_DOWNTIME_OVERLAP_ROW)]
    task_hits = [TaskDowntimeHitRow._make(values) for values in reader.rows(_TASK_DOWNTIME_HIT_ROW)]
    gantt_critical_tasks = [GanttCriticalTaskRow._make(values) for values in reader.rows(_GANTT_CRITICAL_TASK_ROW)]
    gantt_critical_edges = [GanttCriticalEdgeRow._make(values) for values in reader.rows(_GANTT_CRITICAL_EDGE_ROW)]
    _check_enum((row.edge_kind for row in gantt_critical_edges), GANTT_EDGE_PROCESS, GANTT_EDGE_OPERATOR)
    cal_day_policies = [CalDayPolicyRow._make(values) for values in reader.rows(_CAL_DAY_POLICY_ROW)]
    _check_enum((row.state for row in cal_day_policies), CAL_STATE_WORKING, CAL_STATE_INVALID)
    _check_enum((row.day_type for row in cal_day_policies), CAL_TYPE_WORKDAY, CAL_TYPE_WEEKEND)
    cal_day_policy_windows = [CalDaySpanRow._make(values) for values in reader.rows(_CAL_DAY_SPAN_ROW)]
    cal_day_owned = [CalDayOwnedRow._make(values) for values in reader.rows(_CAL_DAY_OWNED_ROW)]
    cal_day_natural_days = [CalDayNaturalDayRow._make(values) for values in reader.rows(_CAL_DAY_NATURAL_DAY_ROW)]
    cal_day_pieces = [CalDayPieceRow._make(values) for values in reader.rows(_CAL_DAY_PIECE_ROW)]
    _check_enum((row.provenance for row in cal_day_pieces), CAL_PROV_WORK_CALENDAR, CAL_PROV_PERSONAL)
    cal_day_downtimes = [CalDaySpanRow._make(values) for values in reader.rows(_CAL_DAY_SPAN_ROW)]
    rc_issue_counts = [RcIssueCountRow._make(values) for values in reader.rows(_RC_ISSUE_COUNT_ROW)]
    _check_enum((row.code for row in rc_issue_counts), RC_ISSUE_CALENDAR_UNAVAILABLE, RC_ISSUE_WORK_TYPE_UNKNOWN)
    occ_subject_facts = [OccSubjectRow._make(values) for values in reader.rows(_OCC_SUBJECT_ROW)]
    occ_query_facts = [OccQueryRow._make(values) for values in reader.rows(_OCC_QUERY_ROW)]
    occ_buckets = [OccBucketRow._make(values) for values in reader.rows(_OCC_BUCKET_ROW)]
    _check_enum((row.placeholder for row in occ_buckets), OCC_PERIOD_WORK, OCC_PERIOD_UNKNOWN)
    occ_cells = [OccCellRow._make(values) for values in reader.rows(_OCC_CELL_ROW)]
    occ_day_cells = [OccDayCellRow._make(values) for values in reader.rows(_OCC_DAY_CELL_ROW)]
    occ_details = [OccDetailRow._make(values) for values in reader.rows(_OCC_DETAIL_ROW)]
    occ_spans = [OccSpanRow._make(values) for values in reader.rows(_OCC_SPAN_ROW)]
    _check_enum((row.kind for row in occ_spans), OCC_SPAN_CALENDAR, OCC_SPAN_RESERVATION)
    occ_span_ops = [OccOpRow._make(values) for values in reader.rows(_OCC_OP_ROW)]
    occ_span_row_ranks = [OccRowRankRow._make(values) for values in reader.rows(_OCC_ROW_RANK_ROW)]
    occ_segments = [OccSegmentRow._make(values) for values in reader.rows(_OCC_SEGMENT_ROW)]
    occ_conflict_segments = [OccConflictSegmentRow._make(values) for values in reader.rows(_OCC_CONFLICT_SEGMENT_ROW)]
    occ_conflict_segment_ops = [OccOpRow._make(values) for values in reader.rows(_OCC_OP_ROW)]
    chg_scan_results = [ChgScanResultRow._make(values) for values in reader.rows(_CHG_SCAN_RESULT_ROW)]
    _check_enum((row.state for row in chg_scan_results), CHG_SCAN_COMPLETE, CHG_SCAN_UNAVAILABLE)
    _check_enum((row.conflict_state for row in chg_scan_results), CHG_CONFLICT_EXCLUDED, CHG_CONFLICT_UNKNOWN)
    chg_covered = [ChgCoveredRow._make(values) for values in reader.rows(_CHG_COVERED_ROW)]
    chg_events = [ChgEventRow._make(values) for values in reader.rows(_CHG_EVENT_ROW)]
    chg_gaps = [ChgGapRow._make(values) for values in reader.rows(_CHG_GAP_ROW)]
    chg_conflicts = [ChgConflictRow._make(values) for values in reader.rows(_CHG_CONFLICT_ROW)]
    chg_consulted = [ChgConsultedRow._make(values) for values in reader.rows(_CHG_CONSULTED_ROW)]
    dlv_verdicts = [DlvVerdictRow._make(values) for values in reader.rows(_DLV_VERDICT_ROW)]
    _check_enum((row.completion for row in dlv_verdicts), DLV_COMPLETION_COMPLETE, DLV_COMPLETION_UNKNOWN)
    _check_enum((row.source for row in dlv_verdicts), DLV_SOURCE_PLANNED, DLV_SOURCE_CLOSED_OUT_ACTUAL)
    _check_enum((row.risk for row in dlv_verdicts), DLV_RISK_ON_TIME, DLV_RISK_NOT_APPLICABLE)
    dlv_summaries = [DlvSummaryRow._make(values) for values in reader.rows(_DLV_SUMMARY_ROW)]
    _check_enum((row.state for row in dlv_summaries), DLV_SUMMARY_NOT_APPLICABLE, DLV_SUMMARY_UNAVAILABLE)
    dlv_pair_deltas = [DlvPairDeltaRow._make(values) for values in reader.rows(_DLV_PAIR_DELTA_ROW)]
    dlv_overdue_items = [DlvOverdueItemRow._make(values) for values in reader.rows(_DLV_OVERDUE_ITEM_ROW)]
    _check_enum((row.bucket for row in dlv_overdue_items), DLV_OVERDUE_ACTUAL, DLV_OVERDUE_UNSCHEDULED)
    delay_results = [DelayResultRow._make(values) for values in reader.rows(_DELAY_RESULT_ROW)]
    delay_buckets = [DelayBucketRow._make(values) for values in reader.rows(_DELAY_BUCKET_ROW)]
    _check_enum((row.phase for row in delay_buckets), DELAY_PHASE_GAP, DELAY_PHASE_UNRESOLVED)
    delay_proofs = [DelayProofRow._make(values) for values in reader.rows(_DELAY_PROOF_ROW)]
    _check_enum((row.kind for row in delay_proofs), DELAY_PROOF_INSUFFICIENT_BEFORE_BARRIER, DELAY_PROOF_SUFFICIENT_CAPACITY)
    delay_focuses = [DelayFocusRow._make(values) for values in reader.rows(_DELAY_FOCUS_ROW)]
    _check_enum((row.kind for row in delay_focuses), DELAY_FOCUS_FINISH, DELAY_FOCUS_INTEGRITY)
    delay_focus_members = [DelayFocusMemberRow._make(values) for values in reader.rows(_DELAY_FOCUS_MEMBER_ROW)]
    reader.finish()
    return ProjectResponse(limit_exceeded, overlapped_task_count, machine_impacts, task_overlaps, task_hits, gantt_critical_tasks, gantt_critical_edges, cal_day_policies, cal_day_policy_windows, cal_day_owned, cal_day_natural_days, cal_day_pieces, cal_day_downtimes, rc_issue_counts, occ_subject_facts, occ_query_facts, occ_buckets, occ_cells, occ_day_cells, occ_details, occ_spans, occ_span_ops, occ_span_row_ranks, occ_segments, occ_conflict_segments, occ_conflict_segment_ops, chg_scan_results, chg_covered, chg_events, chg_gaps, chg_conflicts, chg_consulted, dlv_verdicts, dlv_summaries, dlv_pair_deltas, dlv_overdue_items, delay_results, delay_buckets, delay_proofs, delay_focuses, delay_focus_members)


def decode_admission_rejection(buf: bytes) -> AdmissionRejection:
    reader = _Reader(buf)
    code, subject_idx = reader.fixed(_ADMISSION_REJECTION_HEAD_0)
    _check_enum((code,), REJECT_MALFORMED_BODY, REJECT_CYCLIC_DELAY_DEPENDENCIES)
    reader.finish()
    return AdmissionRejection(code, subject_idx)


def decode_command_observation(buf: bytes) -> CommandObservation:
    reader = _Reader(buf)
    (elapsed_us,) = reader.fixed(_COMMAND_OBSERVATION_HEAD_0)
    reader.finish()
    return CommandObservation(elapsed_us)
