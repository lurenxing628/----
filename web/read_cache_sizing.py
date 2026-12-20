"""Exact Python object-graph resident byte accounting for ``WorkbenchReadCache``."""

from __future__ import annotations

import gc
import sys
from collections import deque
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from types import MappingProxyType
from typing import Any, Callable, Dict, List, Set, Tuple
from uuid import UUID

_EXACT_ATOMIC_TYPES = frozenset(
    {
        type(None),
        bool,
        int,
        float,
        complex,
        str,
        bytes,
        bytearray,
        date,
        datetime,
        time,
        timedelta,
        Decimal,
        Fraction,
        range,
        slice,
    }
)

_SUBCLASS_ATOMIC_TYPES = (
    Enum,
    UUID,
    str,
    int,
    float,
    bytes,
    bytearray,
    date,
    datetime,
    time,
    timedelta,
    Decimal,
    Fraction,
)

# Cached per-class traversal layout: (has_instance_dict, slot_member_descriptors).
_CLASS_LAYOUT_CACHE: Dict[type, Tuple[bool, Tuple[Any, ...]]] = {}


def _mangle_slot_name(owner: type, slot: str) -> str:
    if slot.startswith("__") and not slot.endswith("__"):
        prefix = owner.__name__.lstrip("_")
        if prefix:
            return f"_{prefix}{slot}"
    return slot


def _class_layout(cls: type) -> Tuple[bool, Tuple[Any, ...]]:
    cached = _CLASS_LAYOUT_CACHE.get(cls)
    if cached is not None:
        return cached
    has_dict = False
    descriptors: List[Any] = []
    seen_names: Set[str] = set()
    for base in cls.__mro__:
        if base is object:
            continue
        base_dict = base.__dict__
        if "__dict__" in base_dict:
            has_dict = True
        raw_slots = base_dict.get("__slots__")
        if raw_slots is None:
            continue
        slot_names = (raw_slots,) if isinstance(raw_slots, str) else tuple(raw_slots)
        for slot_name in slot_names:
            if slot_name == "__dict__":
                has_dict = True
                continue
            if slot_name == "__weakref__":
                continue
            mangled = _mangle_slot_name(base, slot_name)
            if mangled in seen_names:
                continue
            seen_names.add(mangled)
            descriptor = base_dict.get(mangled)
            if descriptor is not None:
                descriptors.append(descriptor)
    layout = (has_dict, tuple(descriptors))
    _CLASS_LAYOUT_CACHE[cls] = layout
    return layout


def _push_object_layout(obj: Any, cls: type, stack: List[Any], *, require_layout: bool) -> None:
    has_dict, descriptors = _class_layout(cls)
    if require_layout and not has_dict and not descriptors:
        raise TypeError(f"Unsupported unmeasurable cache object type: {cls.__name__}")
    if has_dict:
        stack.append(object.__getattribute__(obj, "__dict__"))
    for descriptor in descriptors:
        try:
            stack.append(descriptor.__get__(obj, cls))
        except AttributeError:
            continue


def resident_size_bytes(*roots: Any, limit: int) -> int:
    """Measure the real resident Python object-graph footprint of ``roots``, stopping once ``limit`` is exceeded."""
    getsizeof: Callable[[Any], int] = sys.getsizeof
    total = 0
    seen: Set[int] = set()
    stack: List[Any] = list(roots)

    while stack:
        obj = stack.pop()
        obj_id = id(obj)
        if obj_id in seen:
            continue
        seen.add(obj_id)

        cls = type(obj)
        if cls in _EXACT_ATOMIC_TYPES:
            total += getsizeof(obj)
        elif cls is tuple or cls is list:
            total += getsizeof(obj)
            stack.extend(obj)
        elif cls is dict:
            total += getsizeof(obj)
            for k, v in obj.items():
                stack.append(k)
                stack.append(v)
        elif cls is frozenset or cls is set:
            total += getsizeof(obj)
            stack.extend(obj)
        elif cls is MappingProxyType:
            total += getsizeof(obj)
            stack.extend(gc.get_referents(obj))
        elif isinstance(obj, tuple):
            total += getsizeof(obj)
            stack.extend(obj)
            _push_object_layout(obj, cls, stack, require_layout=False)
        elif isinstance(obj, dict):
            total += getsizeof(obj)
            for k, v in obj.items():
                stack.append(k)
                stack.append(v)
            _push_object_layout(obj, cls, stack, require_layout=False)
        elif isinstance(obj, (list, set, frozenset, deque)):
            total += getsizeof(obj)
            stack.extend(obj)
            _push_object_layout(obj, cls, stack, require_layout=False)
        elif isinstance(obj, memoryview):
            total += getsizeof(obj)
            if obj.obj is not None:
                stack.append(obj.obj)
        elif isinstance(obj, _SUBCLASS_ATOMIC_TYPES) or cls is object:
            total += getsizeof(obj)
        else:
            total += getsizeof(obj)
            _push_object_layout(obj, cls, stack, require_layout=True)

        if total > limit:
            return limit + 1

    return total
