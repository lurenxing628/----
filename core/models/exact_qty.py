"""Exact non-negative rational material quantity: (micro + rem / den) / 10^6."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, ClassVar, Mapping, Optional, Tuple

from core.shared.strict_parse import JS_SAFE_INT_MAX

MICRO_SCALE = 1_000_000
MICRO_MAX = 1_000_000_000_000_000
DEN_MAX = JS_SAFE_INT_MAX


def _format_micro(micro: int) -> str:
    whole, frac = divmod(micro, MICRO_SCALE)
    if frac == 0:
        return str(whole)
    return f"{whole}.{frac:06d}".rstrip("0")


@dataclass(frozen=True)
class ExactQty:
    """Canonical non-negative rational quantity with exact integer cross-multiplication ordering."""

    ZERO: ClassVar[ExactQty]

    micro: int
    rem: int = 0
    den: int = 1

    @classmethod
    def from_row(cls, row: Mapping[str, Any], prefix: str) -> ExactQty:
        return cls(row[prefix + "micro"], row[prefix + "rem"], row[prefix + "den"])

    @property
    def frac(self) -> Fraction:
        return Fraction(self.micro * self.den + self.rem, self.den * MICRO_SCALE)

    @property
    def is_zero(self) -> bool:
        return self.micro == 0 and self.rem == 0

    @property
    def is_exact_fraction(self) -> bool:
        return self.rem > 0

    def as_tuple(self) -> Tuple[int, int, int]:
        return (self.micro, self.rem, self.den)

    def is_storable(self) -> bool:
        return 0 <= self.micro < MICRO_MAX and 1 <= self.den <= DEN_MAX

    def to_display_float(self) -> float:
        if self.rem == 0:
            return self.micro / MICRO_SCALE
        display_micro = self.micro + (1 if self.rem * 2 >= self.den else 0)
        return display_micro / MICRO_SCALE

    def fraction_text(self) -> Optional[str]:
        if self.rem == 0:
            return None
        f = self.frac
        return f"{f.numerator}/{f.denominator}"

    def format_display(self) -> str:
        if self.rem == 0:
            return _format_micro(self.micro)
        display_micro = self.micro + (1 if self.rem * 2 >= self.den else 0)
        if display_micro == 0:
            return "<0.000001"
        return f"≈ {_format_micro(display_micro)}"

    def scale_ratio(self, count: int, original: int) -> ExactQty:
        total_num = (self.micro * self.den + self.rem) * count
        total_den = self.den * original
        micro, rem = divmod(total_num, total_den)
        if rem == 0:
            return ExactQty(micro, 0, 1)
        g = math.gcd(rem, total_den)
        return ExactQty(micro, rem // g, total_den // g)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self.micro != other.micro:
            return self.micro < other.micro
        return self.rem * other.den < other.rem * self.den

    def __le__(self, other: object) -> bool:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self.micro != other.micro:
            return self.micro < other.micro
        return self.rem * other.den <= other.rem * self.den

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self.micro != other.micro:
            return self.micro > other.micro
        return self.rem * other.den > other.rem * self.den

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self.micro != other.micro:
            return self.micro > other.micro
        return self.rem * other.den >= other.rem * self.den

    def __add__(self, other: ExactQty) -> ExactQty:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self.rem == 0 and other.rem == 0:
            return ExactQty(self.micro + other.micro, 0, 1)
        if self.rem == 0:
            return ExactQty(self.micro + other.micro, other.rem, other.den)
        if other.rem == 0:
            return ExactQty(self.micro + other.micro, self.rem, self.den)
        g = math.gcd(self.den, other.den)
        den = (self.den // g) * other.den
        num = self.rem * (other.den // g) + other.rem * (self.den // g)
        carry, rem = divmod(num, den)
        micro = self.micro + other.micro + carry
        if rem == 0:
            return ExactQty(micro, 0, 1)
        rg = math.gcd(rem, den)
        return ExactQty(micro, rem // rg, den // rg)

    def __sub__(self, other: ExactQty) -> ExactQty:
        if not isinstance(other, ExactQty):
            return NotImplemented
        if self < other:
            raise ValueError("ExactQty subtraction underflow")
        if self.rem == 0 and other.rem == 0:
            return ExactQty(self.micro - other.micro, 0, 1)
        if other.rem == 0:
            return ExactQty(self.micro - other.micro, self.rem, self.den)
        if self.rem == 0:
            return ExactQty(self.micro - other.micro - 1, other.den - other.rem, other.den)
        g = math.gcd(self.den, other.den)
        den = (self.den // g) * other.den
        num = self.rem * (other.den // g) - other.rem * (self.den // g)
        borrow, rem = divmod(num, den)
        micro = self.micro - other.micro + borrow
        if rem == 0:
            return ExactQty(micro, 0, 1)
        rg = math.gcd(rem, den)
        return ExactQty(micro, rem // rg, den // rg)


ExactQty.ZERO = ExactQty(0, 0, 1)
