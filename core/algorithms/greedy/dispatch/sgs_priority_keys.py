"""The ordered graph-key value shared by graph key producers and ready-set consumers."""
from typing import Dict, Tuple


class ValidatedGraphPriorityKeys(dict):
    """Fixed-width graph priority keys from an internal producer, paired with their static orders.

    ``order`` (ids sorted by key, then op_id) and ``preorder`` (that order grouped into equal-key
    classes) preserve every SGS comparison and never change after construction.
    """

    def __init__(self, keys: Dict[int, Tuple[float, ...]], *,
                 order: Tuple[int, ...], preorder: Tuple[Tuple[int, ...], ...]) -> None:
        super().__init__(keys)
        self.order = order
        self.preorder = preorder
