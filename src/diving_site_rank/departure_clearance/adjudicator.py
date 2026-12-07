"""Pure delivery adjudication: decide what this trip can still deliver."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import (
    DECISION_FULL_DELIVERY,
    DECISION_NO_DELIVERY,
    DECISION_PARTIAL_DELIVERY,
    HeldItem,
)


def adjudicate_delivery(
    *,
    deliverable_slate: list[dict[str, Any]],
    held_items: Sequence[HeldItem],
    changes_applied: bool,
) -> str:
    """Classify the trip-level delivery decision from per-item outcomes.

    The system never ships the stale remainder of an old slate: ``deliverable_slate``
    is always re-ranked and re-quota'd under the pinned current policy version, and
    ``held_items`` carries per-site reason codes for everything left behind.
    """
    if not deliverable_slate:
        return DECISION_NO_DELIVERY
    if held_items or changes_applied:
        return DECISION_PARTIAL_DELIVERY
    return DECISION_FULL_DELIVERY


def build_leader_note(
    *,
    decision: str,
    deliverable_count: int,
    held_count: int,
    policy_version_changed: bool,
    tech_auth_status: str,
) -> str:
    """Compose the one-line hand-off summary shown to the dive leader."""
    parts = [
        f"decision={decision}",
        f"deliverable={deliverable_count}",
        f"held={held_count}",
    ]
    if policy_version_changed:
        parts.append("revalidated_under_new_policy_version")
    if tech_auth_status == "REVOKED":
        parts.append("tech_exemption_revoked_reverse_profile_enforced")
    return "; ".join(parts)
