"""Tiered (block) tariff, using Decimal for money."""
from __future__ import annotations

from decimal import Decimal
from typing import List, Optional


class Tariff:
    def __init__(self, tiers: List[list]):
        self.tiers = [(None if u is None else Decimal(str(u)), Decimal(str(p))) for u, p in tiers]

    def cost(self, used_before_l: float, litres: float) -> Decimal:
        """Cost of `litres` consumed after `used_before_l` litres already used this cycle.
        Prices are per cubic metre (1000 L); a purchase can straddle tier boundaries."""
        remaining = Decimal(str(litres))
        pos = Decimal(str(used_before_l))
        total = Decimal(0)
        for upto, price in self.tiers:
            if remaining <= 0:
                break
            if upto is not None and pos >= upto:
                continue
            room = remaining if upto is None else min(remaining, upto - pos)
            total += room * price / 1000
            pos += room
            remaining -= room
        return total
