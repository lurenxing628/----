"""在线读快照给台账注入的当前正式计划：每个 ``LivePreflightFacts.open`` 打开的在线事实，与每次
``ExecutionLedgerReadScope.bind_current_plan`` 给台账作用域注入的计划都记下来，好断言“每个在线读快照的台账恰好注入一次、
注入的就是现场正式头”。
"""

from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from core.services.execution.ledger_reader import ExecutionLedgerReadScope
from core.services.workbench.run.preflight_facts import LivePreflightFacts


class LedgerPlanBinds:
    """一段操作里每次台账注入（作用域与注入的计划）与 ``LivePreflightFacts.open`` 打开的每份在线事实。"""

    def __init__(self) -> None:
        self.binds: List[Dict[str, Any]] = []
        self.live_facts: List[LivePreflightFacts] = []

    def live_snapshots(self) -> List[List[Optional[Tuple[str, int]]]]:
        """每个在线读快照（按打开先后）的台账收到的每次注入：注入的当前正式计划的 ``(plan_ref, version)``，没有正式计划时为
        None。"""
        return [
            [None if item["plan"] is None else (item["plan"]["plan_ref"], item["plan"]["version"])
             for item in self.binds if item["scope"] is facts.ledger]
            for facts in self.live_facts
        ]


@contextmanager
def ledger_plan_binds(monkeypatch) -> Iterator[LedgerPlanBinds]:
    """在 ``with`` 期间记录全部台账注入与每个 ``LivePreflightFacts.open`` 的事实；退出时两处补丁一并卸载。"""
    recorded = LedgerPlanBinds()
    original_bind = ExecutionLedgerReadScope.bind_current_plan
    original_open = LivePreflightFacts.open.__func__

    def bind_current_plan(scope, plan):
        recorded.binds.append({"scope": scope, "plan": plan})
        return original_bind(scope, plan)

    @contextmanager
    def open_live(cls, conn, **kwargs):
        with original_open(cls, conn, **kwargs) as facts:
            recorded.live_facts.append(facts)
            yield facts

    with monkeypatch.context() as patch:
        patch.setattr(ExecutionLedgerReadScope, "bind_current_plan", bind_current_plan)
        patch.setattr(LivePreflightFacts, "open", classmethod(open_live))
        yield recorded
