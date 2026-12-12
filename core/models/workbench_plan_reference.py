"""Private permanent-reference lookup contracts; never confer write permission."""

from __future__ import annotations


class WorkbenchPlanReferenceError(ValueError):
    """The plan ref names no ``ScheduleHistory`` row; its message is the one a plan read shows for it."""
