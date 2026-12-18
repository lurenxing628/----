"""Streamed measuring and folding of many resources' cells within the occupancy budget.

``measure_streamed`` is the one way a batch reader (the dashboard capture, the default decision cohorts, the decision
and history windows and periods, the decision pressure filters, the trial capacity, the candidate metrics) measures
many reads and folds each into its compact facts: batch by batch, each batch reading at most its read scope's budget
(``OccupancyBudget.limit``) of cells, measured and folded before the next one is measured. Measured cells stay on their
indexes for later reads while the scope's cells fit its budget; a batch whose new cells would not fit first releases
every cell it does not read (``prepare_batch_measures``), so at most one budget is ever resident and the last batch
stays. A batch names the cells it reads once, as it is cut, and measures from them.
"""

from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple, TypeVar

from .resource_frames import Need, ReadCells, read_cells
from .resource_projection import MeasureRequest, OccupancyBudget, ResourceTaskIndex, prepare_batch_measures

_V = TypeVar("_V")
_F = TypeVar("_F")


def measure_streamed(requests: Iterable[Tuple[ResourceTaskIndex, Mapping[str, Any], Sequence[Need], _V]],
                     fold: Callable[[ResourceTaskIndex, Mapping[str, Any], _V], _F]) -> List[_F]:
    """Measure ``requests`` ``(index, resource, needs, value)`` batch by batch, folding each in order by
    ``fold(index, resource, value)`` once its batch is measured. Returns the folds in request order."""
    folds: List[_F] = []
    batch: List[Tuple[ResourceTaskIndex, Mapping[str, Any], Sequence[Need], _V]] = []
    wanted: Dict[Tuple[int, str, str], MeasureRequest] = {}
    rooms: Dict[int, Tuple[OccupancyBudget, ReadCells]] = {}
    for request in requests:
        index, resource, needs, _value = request
        key = resource["kind"], resource["ref"]
        cells, days = read_cells(index.bounds, needs)
        room = rooms.get(id(index.budget))
        if room is not None and room[1].size + room[1].growth(index, key, cells) > index.budget.limit:
            folds.extend(_fold_batch(batch, wanted, rooms, fold))
            batch, wanted, rooms, room = [], {}, {}, None
        if room is None:
            room = rooms[id(index.budget)] = (index.budget, ReadCells())
        room[1].add(index, key, cells, days)
        wanted.setdefault((id(index), *key), (index, resource, []))[2].extend(needs)
        batch.append(request)
    folds.extend(_fold_batch(batch, wanted, rooms, fold))
    return folds


def _fold_batch(batch, wanted, rooms, fold):
    """Measure one batch from the cells it reads (``prepare_batch_measures`` keeps them all) and fold it."""
    prepare_batch_measures(wanted, rooms)
    return [fold(index, resource, value) for index, resource, _needs, value in batch]
