"""Shared test helper for building WorkCalendarNormalizationContext with global default workday periods."""

from __future__ import annotations

import logging

from core.services.workbench.resource.calendar_admin import (
    WorkCalendarNormalizationContext,
    read_holiday_efficiency_value,
)
from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService

_LOGGER = logging.getLogger(__name__)


def work_calendar_normalization_context(conn) -> WorkCalendarNormalizationContext:
    """The context the calendar page builds: the stored holiday efficiency and the snapshot's decoded default periods."""
    return WorkCalendarNormalizationContext(
        read_holiday_efficiency_value(conn, _LOGGER),
        WorkbenchCalendarDefaultsService(conn).snapshot().facts,
    )
