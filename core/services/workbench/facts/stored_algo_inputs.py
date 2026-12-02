"""Stored BatchOperations / Batches rows as the complete models the scheduler's checks consume.

Workbench checks (trial estimates, held-arrangement timing, fixed qualifications, freeze/execution guards,
split scopes) recompute with the scheduler's own functions over rows they already read; the algorithm operation
is the scheduler's own projection (``schedule_input_builder.algo_operation``) of these models. Nothing is
validated here, so every existing rejection keeps its own place and wording.
"""

from dataclasses import fields

from core.models.batch import Batch
from core.models.batch_operation import BatchOperation


def stored_batch_operation(row):
    """A BatchOperations row as the batch operation model the freeze, execution and split checks and the algorithm
    projection take."""
    return BatchOperation(**{item.name: row[item.name] for item in fields(BatchOperation)})


def stored_batch(row):
    """A Batches row as the batch model."""
    return Batch(**{item.name: row[item.name] for item in fields(Batch)})
