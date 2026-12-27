"""The one shared clamp, with a defined NaN rule (#495).

Every private ``_clamp`` in the brain used to be ``max(lo, min(hi, x))``,
which returns ``hi`` for NaN (NaN comparisons are all false, so ``min``
keeps it and ``max`` then keeps ``hi``) — except ``clamp_importance``,
whose operand order returns 0.0. A NaN therefore silently became the
maximum at five sites and zero at the sixth.

The shared rule: NaN is treated as missing and reads as ``lo`` (the same
answer ``clamp_importance`` always gave), never as ``hi``. Finite values
clamp exactly as before; infinities clamp to the nearer bound.
"""

from __future__ import annotations

import math


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    """Clamp ``x`` into [lo, hi]; NaN reads as ``lo``."""
    if math.isnan(x):
        return lo
    return max(lo, min(hi, x))
