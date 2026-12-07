"""Composite hazard gate: stacked cave + strong-current interception."""

from __future__ import annotations

from .contracts import COMPOSITE_CAVE_STRONG_CURRENT, CompositeHazardPolicy


def evaluate_composite_hazard(
    *,
    terrain: str,
    current_knots: float,
    policy: CompositeHazardPolicy,
) -> str | None:
    """Return the composite-hazard reason code when stacked risks exceed the limit.

    Each single factor (overhead terrain, strong current) is passable on its own
    and handled by existing single-condition rules; only the stacked combination
    beyond the versioned limit is intercepted here.
    """
    if not policy.enabled:
        return None
    is_overhead = str(terrain) in policy.cave_terrains
    is_strong_current = float(current_knots) >= policy.strong_current_knots
    if is_overhead and is_strong_current:
        return COMPOSITE_CAVE_STRONG_CURRENT
    return None
