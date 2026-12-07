"""Public contracts for pre-departure clearance, composite hazards, and delivery adjudication."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# Composite hazard interception reason codes.
COMPOSITE_CAVE_STRONG_CURRENT = "COMPOSITE_CAVE_STRONG_CURRENT"

# Tech-schedule authorization states.
TECH_AUTH_ACTIVE = "ACTIVE"
TECH_AUTH_REVOKED = "REVOKED"
TECH_AUTH_UNTRACKED = "UNTRACKED"
TECH_AUTH_NOT_REQUESTED = "NOT_REQUESTED"

# Departure manifest delivery decisions.
DECISION_FULL_DELIVERY = "FULL_DELIVERY"
DECISION_PARTIAL_DELIVERY = "PARTIAL_DELIVERY"
DECISION_NO_DELIVERY = "NO_DELIVERY"

# Per-item hold reason codes surfaced to the dive leader.
HOLD_SITE_REMOVED = "SITE_REMOVED_BY_LAST_MINUTE_CHANGE"
HOLD_CERT_OR_RULE_BLOCKED = "CERT_OR_RULE_BLOCKED"
HOLD_REVERSE_PROFILE = "REVERSE_PROFILE_EXCEEDS_PRIOR_DEPTH"
HOLD_TECH_AUTH_REVOKED = "TECH_AUTH_REVOKED"
HOLD_QUOTA_EXCLUDED = "QUOTA_EXCLUDED_UNDER_REALLOCATION"
HOLD_OOD_REJECTED = "OOD_REJECTED"


@dataclass(frozen=True)
class CompositeHazardPolicy:
    """Versioned composite-hazard limits: single factors pass, stacked factors block.

    A cave/cenote overhead environment alone is passable, and a strong current
    alone is passable; stacked together beyond ``strong_current_knots`` the
    combination exceeds the safe envelope and must be intercepted.
    """

    enabled: bool = True
    cave_terrains: tuple[str, ...] = ("cave_cenote",)
    strong_current_knots: float = 2.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "CompositeHazardPolicy":
        """Build the policy from a versioned policy dictionary section."""
        data = dict(raw or {})
        terrains = data.get("cave_terrains") or ["cave_cenote"]
        return cls(
            enabled=bool(data.get("enabled", True)),
            cave_terrains=tuple(str(t) for t in terrains),
            strong_current_knots=float(data.get("strong_current_knots", 2.0)),
        )


@dataclass(frozen=True)
class TechAuthRecord:
    """One tech-schedule authorization ledger entry."""

    schedule_id: str
    state: str  # TECH_AUTH_ACTIVE | TECH_AUTH_REVOKED
    reason: str
    updated_at: str


@dataclass(frozen=True)
class DepartureChange:
    """Last-minute changes applied on top of a previously approved slate."""

    removed_site_ids: tuple[str, ...] = ()
    candidate_updates: dict[str, dict[str, Any]] = field(default_factory=dict)
    fatigue_state_override: dict[str, Any] = field(default_factory=dict)
    tech_authorization_revoked: bool = False
    tech_authorization_granted: bool = False
    note: str = ""


@dataclass(frozen=True)
class HeldItem:
    """A baseline or candidate site the system decided not to deliver this trip."""

    site_id: str
    reason_codes: tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class DepartureManifest:
    """Sealed pre-departure deliverable list handed to the dive leader."""

    manifest_id: str
    trip_id: str
    base_run_id: str | None
    decision: str
    edition_id: str
    config_hash: str
    version_seq: int
    baseline_edition_id: str | None
    baseline_config_hash: str | None
    policy_version_changed: bool
    schedule_id: str
    tech_auth_status: str
    deliverable_slate: list[dict[str, Any]]
    held_items: list[HeldItem]
    quota_plan: dict[str, int]
    slot_conserved: bool
    ordering_regenerated: bool
    quota_reallocated: bool
    sealed_at: str
    journal_entry_id: int
    leader_note: str

    @property
    def deliverable_count(self) -> int:
        """Number of sites cleared for delivery on this trip."""
        return len(self.deliverable_slate)

    @property
    def held_count(self) -> int:
        """Number of sites held back from this trip."""
        return len(self.held_items)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the manifest to a JSON-friendly dictionary."""
        return {
            "manifest_id": self.manifest_id,
            "trip_id": self.trip_id,
            "base_run_id": self.base_run_id,
            "decision": self.decision,
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "version_seq": self.version_seq,
            "baseline_edition_id": self.baseline_edition_id,
            "baseline_config_hash": self.baseline_config_hash,
            "policy_version_changed": self.policy_version_changed,
            "schedule_id": self.schedule_id,
            "tech_auth_status": self.tech_auth_status,
            "deliverable_slate": list(self.deliverable_slate),
            "held_items": [
                {"site_id": h.site_id, "reason_codes": list(h.reason_codes), "detail": h.detail}
                for h in self.held_items
            ],
            "deliverable_count": self.deliverable_count,
            "held_count": self.held_count,
            "quota_plan": dict(self.quota_plan),
            "slot_conserved": self.slot_conserved,
            "ordering_regenerated": self.ordering_regenerated,
            "quota_reallocated": self.quota_reallocated,
            "sealed_at": self.sealed_at,
            "journal_entry_id": self.journal_entry_id,
            "leader_note": self.leader_note,
        }
