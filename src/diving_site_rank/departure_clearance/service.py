"""Public service facade for pre-departure clearance decisions."""

from __future__ import annotations

from typing import Any

from .adjudicator import adjudicate_delivery, build_leader_note
from .auth_ledger import TechAuthorizationLedger
from .contracts import CompositeHazardPolicy, HeldItem
from .hazard_gate import evaluate_composite_hazard


class DepartureClearanceService:
    """Owns the tech-authorization ledger and evaluates versioned hazard gates."""

    def __init__(self) -> None:
        self.auth_ledger = TechAuthorizationLedger()

    @staticmethod
    def hazard_policy_from(policy_snapshot: dict[str, Any]) -> CompositeHazardPolicy:
        """Extract the composite-hazard limits from a pinned policy snapshot."""
        return CompositeHazardPolicy.from_dict(policy_snapshot.get("composite_hazard_policy"))

    @staticmethod
    def check_candidate(
        *,
        terrain: str,
        current_knots: float,
        hazard_policy: CompositeHazardPolicy,
    ) -> str | None:
        """Return the composite-hazard reason code for one candidate, if blocked."""
        return evaluate_composite_hazard(
            terrain=terrain,
            current_knots=current_knots,
            policy=hazard_policy,
        )

    @staticmethod
    def adjudicate(
        *,
        deliverable_slate: list[dict[str, Any]],
        held_items: list[HeldItem],
        changes_applied: bool,
    ) -> str:
        """Classify FULL/PARTIAL/NO delivery for the trip."""
        return adjudicate_delivery(
            deliverable_slate=deliverable_slate,
            held_items=held_items,
            changes_applied=changes_applied,
        )

    @staticmethod
    def leader_note(**kwargs: Any) -> str:
        """Compose the dive-leader hand-off summary line."""
        return build_leader_note(**kwargs)
