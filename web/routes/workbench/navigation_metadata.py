"""Workbench navigation metadata: view titles, sidebar groups and the controlled navigation declaration.

Route identities survive sidebar consolidation (``VIEW_ALIASES``). ``NAVIGATION_RULES`` is pure data sent to the
browser in the boot config and interpreted by ``WorkbenchNavigation`` for ``history.state``, in-app navigation and
the tab's sidebar memory.
"""

VIEW_TITLES = {
    "dashboard": "值班台",
    "process": "基础资料",
    "batches": "批次管理",
    "run": "执行排产",
    "analysis": "选择排产方案",
    "gantt": "计划甘特",
    "delay": "交付风险",
    "field": "现场记录",
    "fieldgantt": "现场实际甘特",
    "outsourcing": "外协收发",
    "review": "执行复盘",
    "reports": "报表中心",
    "calib": "工时定额校准",
    "basedata": "资料总览",
    "system": "系统管理",
    "trial": "试调排产方案",
}

NAV_GROUPS = (
    ("值班台", (("dashboard", "home"),)),
    ("数据准备", (("process", "database"), ("basedata", "grid"), ("batches", "box"))),
    ("排产", (("run", "play"), ("analysis", "chart"), ("trial", "square-pen"))),
    ("现场", (("field", "clipboard"), ("fieldgantt", "gantt"), ("outsourcing", "truck"))),
    ("统计分析", (("reports", "file"), ("calib", "scale"))),
    ("系统", (("system", "settings"),)),
)

VIEW_ALIASES = {"gantt": "analysis", "delay": "analysis", "review": "reports"}


def navigation_groups():
    """Create independent JSON rows, with labels from the public view titles."""
    return [
        {"title": title, "items": [{"id": view, "label": VIEW_TITLES[view], "icon": icon} for view, icon in items]}
        for title, items in NAV_GROUPS
    ]


# 受控导航声明。
# - restore：当前历史条目（F5、前进后退、页内返回）、侧栏记忆和 return_to.context 共用的可恢复状态表，按变体登记，见 _state。
#   return_to 是返回信封 {view, context?}：context 按目标页的 restore 规则递归准入；不带 context
#   表示回去恢复目标页自己记住的状态。取值的领域检查归各页读取方，这里只登记键和键之间的关系。
# 每个键有一种寿命：keep 是页面自己的筛选与查看偏好，pin 是用户在页内主动固定的版本，entry 是一次性的跨页钻取定位、
# 建单意图和返回链。当前历史条目完整保存三种；侧栏记忆（点左侧导航栏回到的状态）只留 sidebar 登记的 keep + pin 顶层键，
# 其余一律按 entry 不进侧栏记忆。只按顶层键过滤：页面不把 entry 的值嵌进 keep 键里。
_RETURN = "return_to"


def _state(fields, *, sidebar, name=None, when=None, required=(), requires=None, excludes=None, sidebar_requires=None):
    """One restorable state variant, always with every key so ``WorkbenchNavigation`` indexes it directly.

    ``when`` picks the variant: ``{"has": keys}`` holds when any key is present, ``{"is": {key: value}}`` when each
    key equals the value (a list value means one of); ``None`` is the fallback. ``fields`` are the allowed keys,
    ``required`` must be present, ``requires`` maps a key to keys that must come with it and ``excludes`` to keys
    that must not. ``name`` labels the variants a page routes on (plan centre and run page).
    ``sidebar`` lists the keep + pin keys the sidebar memory keeps; ``sidebar_requires`` maps one of them to keys the
    published state must also carry for it to be kept (a pinned version only stays with its pin mark).
    """
    return {
        "name": name,
        "when": when,
        "fields": list(fields),
        "required": list(required),
        "requires": requires or {},
        "excludes": excludes or {},
        "sidebar": list(sidebar),
        "sidebar_requires": sidebar_requires or {},
    }


# 候选结果、方案对比、候选甘特与受理时正式基准共用一份状态：地址定位键、页面记忆键和后端下钻目标里的键。
# selected_segment_index 是所选安排行里的实占段序号（多段实绩工序逐段定位），只能跟着 selected_row_ref 出现。
_CANDIDATE_FIELDS = (
    "run_ref",
    "candidate_ref",
    "reference_candidate_ref",
    "selected_candidate_ref",
    "comparison_mode",
    "range_start",
    "range_end",
    "batch_ref",
    "operation_ref",
    "selected_row_ref",
    "selected_segment_index",
    "candidate_tab",
    "comparison_tab",
    "reference_view",
    "plan_ref",
    "resource_view",
    "resource_kind",
    "resource_ref",
    "selected_batch_ref",
    "query",
    "sort",
    "order",
    "detail_queries",
    "detail_query",
    "drill_range_adjusted",
    "details_open",
    _RETURN,
)
# 侧栏回到所看的排产与候选、比较方式、范围、页签和明细条件；所选安排行（工序、实占段）、资源焦点、所选批次、
# 下钻调整过范围的提示和返回链都是 entry。
_CANDIDATE_SIDEBAR = (
    "run_ref",
    "candidate_ref",
    "reference_candidate_ref",
    "selected_candidate_ref",
    "comparison_mode",
    "range_start",
    "range_end",
    "batch_ref",
    "candidate_tab",
    "comparison_tab",
    "reference_view",
    "plan_ref",
    "resource_view",
    "query",
    "sort",
    "order",
    "detail_queries",
    "detail_query",
)
_CANDIDATE_REQUIRES = {"selected_segment_index": ["selected_row_ref"]}
_PLAN_CENTER = [
    _state(
        _CANDIDATE_FIELDS,
        name="candidate",
        when={"has": ["run_ref", "candidate_ref"]},
        requires=_CANDIDATE_REQUIRES,
        sidebar=_CANDIDATE_SIDEBAR,
    ),
    _state(
        ("source", "history_topic", "history_query", "decision_history_context", _RETURN),
        name="history",
        when={"is": {"source": "run_history"}},
        sidebar=("source", "history_topic", "history_query", "decision_history_context"),
    ),
    # selected_segment_index 是所选工序的实占段序号（多段实绩工序逐段定位），只跟着所选工序出现；resource_kind 与 resource_ref
    # 是负荷行跳转定位的资源类别与资源（多段实绩工序的第二台设备也能定位），两者成对、跟着所选工序出现；gantt_mode 是甘特分组轴；
    # follow_latest 为显式跟随最新正式计划意图（与 return_to 解耦，与固定 plan_ref 及版本专属工序定位互斥）。
    # plan_ref 只在同时带 plan_pinned（只能是 true：用户在计划目录里主动点选了这一版）时算 pin 进侧栏记忆；跨页带来的
    # plan_ref、所选工序、批次与资源定位是 entry，点侧栏回到跟随最新正式计划。
    _state(
        (
            "plan_ref",
            "plan_pinned",
            "follow_latest",
            "range_start",
            "range_end",
            "query",
            "selected_task_ref",
            "selected_task_side",
            "selected_segment_index",
            "selected_batch_ref",
            "projection_tab",
            "projection_page",
            "gantt_mode",
            "resource_kind",
            "resource_ref",
            "details_open",
            _RETURN,
        ),
        name="plan",
        requires={
            "plan_pinned": ["plan_ref"],
            "selected_task_side": ["selected_task_ref"],
            "selected_segment_index": ["selected_task_ref"],
            "resource_kind": ["resource_ref"],
            "resource_ref": ["selected_task_ref", "resource_kind"],
            "details_open": ["selected_task_ref"],
        },
        excludes={
            "selected_batch_ref": ["selected_task_ref"],
            "follow_latest": ["plan_ref", "plan_pinned", "selected_task_ref"],
        },
        sidebar=(
            "plan_ref",
            "plan_pinned",
            "follow_latest",
            "range_start",
            "range_end",
            "query",
            "projection_tab",
            "projection_page",
            "gantt_mode",
        ),
        sidebar_requires={"plan_ref": ["plan_pinned"]},
    ),
]
_REPORT = [
    _state(
        (
            "scope",
            "topic",
            "table",
            "selected",
            "selectedReport",
            "chartsOpen",
            "catalogOpen",
            "resourceView",
            "detailView",
            _RETURN,
        ),
        requires={"selectedReport": ["selected"]},
        sidebar=(
            "scope",
            "topic",
            "table",
            "selected",
            "selectedReport",
            "chartsOpen",
            "catalogOpen",
            "resourceView",
            "detailView",
        ),
    )
]
_PART_LOCATE = ("entity_ref", "stage", "template_operation_ref", "template_external_group_ref")
_DASHBOARD = ("scope", "tab", "item_ref", "history_page", "analysis_batch_ref", "comparison")
_CALIB = ("scope", "table", "selected", "sample_ref", "table_widths")
_SYSTEM = ("tab", "page_size", "records")

NAVIGATION_RULES = {
    "dashboard": {"restore": [_state(_DASHBOARD, sidebar=_DASHBOARD)]},
    # 资料页侧栏回到所看的类别和浏览位置（read_view）；单条资料定位、工艺阶段与模板定位、日历里打开的那一天都是跨页定位。
    "process": {
        "restore": [
            _state(
                ("source", "kind", "month", "date", _RETURN),
                when={"is": {"kind": "calendar"}},
                required=("source", "kind", "month"),
                sidebar=("source", "kind", "month"),
            ),
            _state(
                ("source", "kind", "read_view", _RETURN) + _PART_LOCATE,
                when={"is": {"kind": "part"}},
                required=("source", "kind"),
                requires={
                    "stage": ["entity_ref"],
                    "template_operation_ref": ["entity_ref"],
                    "template_external_group_ref": ["entity_ref"],
                },
                excludes={"read_view": list(_PART_LOCATE)},
                sidebar=("source", "kind", "read_view"),
            ),
            _state(
                ("source", "kind", "category", "entity_ref", "read_view", _RETURN),
                when={"is": {"kind": "op_type"}},
                required=("source", "kind", "category"),
                excludes={"read_view": ["entity_ref"]},
                sidebar=("source", "kind", "category", "read_view"),
            ),
            _state(
                ("source", "kind", "entity_ref", "read_view", _RETURN),
                when={"is": {"kind": ["material", "machine", "operator", "supplier"]}},
                required=("source", "kind"),
                excludes={"read_view": ["entity_ref"]},
                sidebar=("source", "kind", "read_view"),
            ),
            _state(("source",), sidebar=("source",)),
        ],
    },
    "basedata": {
        "restore": [
            _state(
                ("domain", "entity_ref", "read_view"),
                requires={"domain": ["entity_ref"], "entity_ref": ["domain"]},
                excludes={"read_view": ["domain", "entity_ref"]},
                sidebar=("read_view",),
            )
        ],
    },
    # create_part_ref：从工艺就绪的零件直接新增批次，批次页读到列表新增依据后用它预填新增窗一次；不与打开批次、恢复查看同时出现。
    # 侧栏只回到批次页自己发布的浏览位置（read_view）；打开批次、缺口焦点与批次集合、建单意图都是跨页带来的 entry。
    "batches": {
        "restore": [
            _state(
                ("entity_ref", "batch_ref", "focus", "batchIds", "read_view", "create_part_ref", _RETURN),
                excludes={
                    "read_view": ["entity_ref", "batch_ref", "focus", "batchIds"],
                    "create_part_ref": ["entity_ref", "batch_ref", "read_view"],
                },
                sidebar=("read_view",),
            )
        ],
    },
    # 排产检查侧栏回到页面自己的排产输入草稿；从批次带来的排产范围和单批定位是 entry。当次搜索深度（search_depth_tier）
    # 也是 entry：改期重排与明确的返回链带回这次草稿的档位，侧栏回来与全新进入只按长期偏好和运行配置的默认档位。
    "run": {
        "restore": [
            _state(
                _CANDIDATE_FIELDS,
                name="candidate",
                when={"has": ["run_ref"]},
                requires=_CANDIDATE_REQUIRES,
                sidebar=_CANDIDATE_SIDEBAR,
            ),
            _state(
                (
                    "batch_refs",
                    "start_date",
                    "end_date",
                    "ready_check",
                    "material_strategy",
                    "missing_resource_policy",
                    "completed_policy",
                    "hold_window",
                    "search_depth_tier",
                    "scope",
                    "entity_ref",
                    _RETURN,
                ),
                name="preflight",
                excludes={"scope": ["batch_refs", "entity_ref"], "entity_ref": ["batch_refs"]},
                sidebar=(
                    "batch_refs",
                    "start_date",
                    "end_date",
                    "ready_check",
                    "material_strategy",
                    "missing_resource_policy",
                    "completed_policy",
                    "hold_window",
                ),
            ),
        ],
    },
    "analysis": {"restore": _PLAN_CENTER},
    "gantt": {"restore": _PLAN_CENTER},
    "delay": {"restore": _PLAN_CENTER},
    # 现场记录的 plan_ref 只在同时带 plan_pinned（只能是 true：用户在页内主动固定了这一版）时算 pin 进侧栏记忆；跨页钻取带来的
    # plan_ref、任务、工序、报工定位和返回链都是 entry，点侧栏回到跟随最新正式计划。
    "field": {
        "restore": [
            _state(
                ("plan_ref", "plan_pinned", "scope", "table", "task_ref", "operation_ref", "report_ref", _RETURN),
                requires={"plan_pinned": ["plan_ref"]},
                sidebar=("plan_ref", "plan_pinned", "scope", "table"),
                sidebar_requires={"plan_ref": ["plan_pinned"]},
            )
        ],
    },
    # 现场实际甘特没有页内固定版本的操作：所看的计划版本、所选工序与报工都是跨页带来或在这一版里点选的 entry，
    # 侧栏回到查看范围与查看状态。
    "fieldgantt": {
        "restore": [
            _state(
                ("plan_ref", "task_ref", "operation_ref", "report_ref", "scope", "actual_view", _RETURN),
                sidebar=("scope", "actual_view"),
            )
        ],
    },
    # 外协收发：带 outsourcing_ref 定位到那条登记，带成对 batch_ref + operation_ref 预选未登记工序打开新增登记，不带时打开登记列表；从值班台条目进入时带 return_to 回到原条目。
    # 这些都是跨页带来的 entry，侧栏总是回到登记列表。
    "outsourcing": {
        "restore": [
            _state(
                ("outsourcing_ref", "batch_ref", "operation_ref", _RETURN),
                requires={"batch_ref": ["operation_ref"], "operation_ref": ["batch_ref"]},
                excludes={"outsourcing_ref": ["batch_ref", "operation_ref"]},
                sidebar=(),
            )
        ],
    },
    "review": {"restore": _REPORT},
    "reports": {"restore": _REPORT},
    "calib": {"restore": [_state(_CALIB, sidebar=_CALIB)]},
    "system": {"restore": [_state(_SYSTEM, sidebar=_SYSTEM)]},
    # 试调侧栏回到所看的草稿、方案或新建来源；从计划甘特带来的原任务定位、已取消新增态、详情开合和返回链是 entry。
    "trial": {
        "restore": [
            _state(
                (
                    "kind",
                    "draft_ref",
                    "scenario_ref",
                    "base",
                    "scope",
                    "task_origin",
                    "create_dismissed",
                    "details_open",
                    _RETURN,
                ),
                requires={"scope": ["base"], "create_dismissed": ["base"]},
                excludes={
                    "draft_ref": ["scenario_ref", "base"],
                    "scenario_ref": ["base", "task_origin"],
                    "details_open": ["base"],
                },
                sidebar=("kind", "draft_ref", "scenario_ref", "base", "scope"),
            )
        ],
    },
}
