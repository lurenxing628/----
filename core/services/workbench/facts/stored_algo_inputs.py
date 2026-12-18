"""Stored BatchOperations rows as the complete model the scheduler's checks consume.

Workbench checks (trial estimates, held-arrangement timing, fixed qualifications, freeze/execution guards,
split scopes) recompute with the scheduler's own functions over rows they already read. Nothing is validated here,
so every existing rejection keeps its own place and wording.
"""

from dataclasses import fields

from core.models.batch_operation import BatchOperation


def stored_batch_operation(row):
    """A BatchOperations row as the batch operation model the freeze, execution, split and effort checks take."""
    return BatchOperation(**{item.name: row[item.name] for item in fields(BatchOperation)})
