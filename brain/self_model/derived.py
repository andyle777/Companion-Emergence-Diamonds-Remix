"""Unnamed pressure — the body's residual signal with no emotion channel to land on.

The emotion engine's short and long averages and its shift rule decide which channels diverge (`gap.gap_from_read`).
This module holds the one remaining derived number of the self-model: `compute_unnamed_pressure`, the body's
extreme low-arousal signal when no low-arousal channel is strong enough to explain it.

When the body is in an extreme low-arousal state (energy <= 1) and no low-arousal
channel in the engine's read reaches the strength that could explain the low energy (so the body signal has
nowhere to map), the residual is reported as unnamed_pressure. Otherwise unnamed_pressure == 0.0 (ordinary
states are exactly 0).

This module is pure compute. No I/O, no LLM, no side effects.
"""

from __future__ import annotations

# ── unnamed_pressure / body constants ───────────────────────────────────────

# Scale of the residual body signal reported as unnamed_pressure.
_BODY_NUDGE_AMOUNT: float = 0.4

# Extreme body-state floor for unnamed_pressure to fire (must be extreme —
# conservative, so ordinary states report exactly 0).
_UNNAMED_ENERGY_CEIL: int = 1        # energy <= this

# Low-arousal channels the extreme body signal would map onto (registered-only
# filtering applied at runtime).
_LOW_AROUSAL_CHANNELS: frozenset[str] = frozenset(
    {"grief", "loneliness", "rest_need", "comfort_seeking"}
)

# Strength (on the engine's 0-10 short-average scale) at which a low-arousal
# channel is strong enough to explain the extreme low energy, so the residual
# is named rather than unnamed (#852). Mere presence at any strength used to
# suppress the pressure, and a low-arousal channel is present at some trace
# level almost always — so the pressure effectively never fired. The floor
# matches the engine's own FEELS_HIGH_FLOOR notion: below it a feeling is
# not registering at a level that explains anything.
_LOW_AROUSAL_EXPLAINS_AT: float = 1.0


def compute_unnamed_pressure(
    channels: dict[str, float],
    *,
    body_energy: float,
) -> float:
    """Residual body signal with no channel home (conservative floor).

    Fires only when the body is in an extreme low-arousal state AND no low-arousal
    channel in `channels` (the engine's short averages) is strong enough to explain it
    (>= _LOW_AROUSAL_EXPLAINS_AT), so the body signal maps nowhere.
    Otherwise 0.0. `body_energy` is the unrounded saved level, so the energy half of "extreme" is on only at the
    floor, 1.0.
    """
    if body_energy > _UNNAMED_ENERGY_CEIL:
        return 0.0
    # A trace of a low-arousal channel does not explain the low energy; only a
    # channel at explaining strength suppresses the residual (#852).
    low_arousal_explains = any(channels.get(ch, 0.0) >= _LOW_AROUSAL_EXPLAINS_AT for ch in _LOW_AROUSAL_CHANNELS)
    if low_arousal_explains:
        return 0.0
    energy_deficit = max(0, _UNNAMED_ENERGY_CEIL - body_energy + 1)
    return float(_BODY_NUDGE_AMOUNT * energy_deficit)
