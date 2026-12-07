"""End-to-end orchestration pipeline connecting all eight diving ranking subpackages."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .boat_fatigue_damper import (
    BoatFatigueDamperService,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)
from .core import MarineSQLiteStore, ReadWriteLock
from .core.marine_store import utc_now_iso
from .departure_clearance import (
    HOLD_CERT_OR_RULE_BLOCKED,
    HOLD_OOD_REJECTED,
    HOLD_QUOTA_EXCLUDED,
    HOLD_REVERSE_PROFILE,
    HOLD_SITE_REMOVED,
    HOLD_TECH_AUTH_REVOKED,
    TECH_AUTH_REVOKED,
    CompositeHazardPolicy,
    DepartureChange,
    DepartureClearanceService,
    DepartureManifest,
    HeldItem,
)
from .depth_quota_allocator import (
    DepthQuotaAllocatorService,
    QuotaCandidate,
    classify_depth_band,
)
from .dive_cert_scorer import (
    CertBatchScore,
    CertSafetyRule,
    DiveCertScorerService,
    DiveQueryBatchItem,
    ScoredDiveCandidate,
    candidate_from_dict,
)
from .dive_policy_versioner import DivePolicyVersionerService, PolicyUpdateRequest
from .diving_rerank_journal import DivingRerankJournalService
from .reef_wreck_diversifier import ReefWreckDiversifierService, TerrainCandidate
from .slacktide_vis_decay import SlacktideVisDecayService, TideDecayRequest, tide_window_from_dict


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_policy_file(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load default diving rank policy JSON from explicit path, env, or package root."""
    candidates: list[Path] = []
    if config_path is not None and str(config_path).strip():
        candidates.append(Path(config_path))
    env_cfg = os.environ.get("DIVING_RANK_CONFIG", "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    candidates.append(_project_root() / "configs" / "diving_rank_policy.json")
    candidates.append(Path("/app/configs/diving_rank_policy.json"))

    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise FileNotFoundError("Could not locate diving_rank_policy.json")


@dataclass(frozen=True)
class PipelineExecutionResult:
    """Structured end-to-end rerank output across all eight diving subpackages."""

    run_id: str
    edition_id: str
    config_hash: str
    version_seq: int
    query_id: str
    diver_cert: str
    schedule_id: str
    tech_auth_status: str
    ood_query_rejected: bool
    ood_query_reasons: tuple[str, ...]
    ood_site_rejections: list[dict[str, Any]]
    composite_blocked: list[dict[str, Any]]
    quota_plan: dict[str, int]
    slot_conserved: bool
    final_slate: list[dict[str, Any]]
    quality: dict[str, Any]
    journal_entry_id: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize execution result to JSON-friendly dictionary."""
        return asdict(self)


@dataclass(frozen=True)
class _RankInputs:
    """Parsed and authorization-resolved inputs for one scheduling decision."""

    run_id: str
    query_id: str
    diver_cert: str
    target_depth_m: float
    dive_minute: int
    top_k: int
    schedule_id: str
    tech_auth_status: str
    candidates: tuple[Any, ...]
    valid_mask: tuple[bool, ...]
    fatigue_state: DiverFatigueState


@dataclass(frozen=True)
class _RankStageOutput:
    """Intermediate and final artifacts of the chained ranking stages."""

    cert_score: CertBatchScore
    ood_rejections: list[dict[str, Any]]
    composite_blocked: list[dict[str, Any]]
    cert_by_id: dict[str, ScoredDiveCandidate]
    tide_results: dict[str, Any]
    damped: dict[str, Any]
    quota_sel: Any
    diversified: Any
    final_slate: list[dict[str, Any]]


class DivingRankPipeline:
    """Coordinates cert scoring, hazard gates, tide decay, quotas, fatigue, MMR, policy, and journal."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self.base_policy = load_policy_file(config_path)
        self.store = MarineSQLiteStore(state_dir=state_dir)
        # Serializes scheduling decisions (read side) against policy publishes and
        # tech-authorization mutations (write side) so one run never mixes versions.
        self._policy_lock = ReadWriteLock()

        rules = [
            CertSafetyRule(
                rule_id=str(r["rule_id"]),
                priority=int(r["priority"]),
                condition=str(r["condition"]),
                action=str(r["action"]),
                penalty=float(r.get("penalty", 0.0)),
            )
            for r in self.base_policy.get("safety_rules", [])
        ]
        self.cert_service = DiveCertScorerService(
            temperature=float(self.base_policy.get("temperature", 1.15)),
            energy_ood_cutoff=float(self.base_policy.get("energy_ood_cutoff", 8.5)),
            cert_depth_caps=self.base_policy.get("cert_depth_caps_m"),
            safety_rules=rules or None,
        )
        windows = [tide_window_from_dict(w) for w in self.base_policy.get("tide_windows", [])]
        self.tide_service = SlacktideVisDecayService(windows=windows)
        self.diversifier_service = ReefWreckDiversifierService(
            mmr_lambda=float(self.base_policy.get("mmr_lambda", 0.68)),
            window_size=int(self.base_policy.get("terrain_window_size", 3)),
            max_consecutive_same_terrain=int(self.base_policy.get("max_consecutive_same_terrain", 2)),
        )
        self.quota_service = DepthQuotaAllocatorService(
            depth_band_weights=self.base_policy.get("depth_band_weights"),
        )
        fp = self.base_policy.get("fatigue_policy", {})
        self.fatigue_service = BoatFatigueDamperService(
            FatiguePolicy(
                min_surface_interval_min=int(fp.get("min_surface_interval_min", 45)),
                reverse_profile_tolerance_m=float(fp.get("reverse_profile_tolerance_m", 2.0)),
                transit_decay_per_hour=float(fp.get("transit_decay_per_hour", 0.12)),
                nitrogen_decay_per_dive=float(fp.get("nitrogen_decay_per_dive", 0.14)),
            )
        )
        self.journal_service = DivingRerankJournalService(store=self.store)
        self.clearance_service = DepartureClearanceService()
        self.policy_service = DivePolicyVersionerService(
            store=self.store,
            base_policy=self.base_policy,
            tide_service=self.tide_service,
            diversifier_service=self.diversifier_service,
            quota_service=self.quota_service,
            journal_service=self.journal_service,
        )

    # ------------------------------------------------------------------
    # Shared scheduling stages
    # ------------------------------------------------------------------

    def _prepare_rank_inputs(self, payload: dict[str, Any], *, default_run_id: str | None = None) -> _RankInputs:
        """Parse the payload and resolve the effective tech-schedule exemption."""
        run_id = str(payload.get("run_id") or default_run_id or f"run_{uuid.uuid4().hex[:10]}")
        query_id = str(payload.get("query_id", "query_default"))
        diver_cert = str(payload.get("diver_cert", "AOW")).upper()
        target_depth_m = float(payload.get("target_depth_m", 24.0))
        dive_minute = int(payload.get("dive_minute_of_day", 450))
        top_k = int(payload.get("top_k", self.base_policy.get("default_total_slots", 8)))
        schedule_id = str(payload.get("schedule_id") or run_id)

        raw_candidates = payload.get("candidates", [])
        candidates = tuple(candidate_from_dict(item) for item in raw_candidates)
        valid_mask = tuple(bool(item.get("valid", True)) for item in raw_candidates)

        fatigue_raw = payload.get("fatigue_state", {})
        requested_tech = bool(fatigue_raw.get("is_tech_schedule", diver_cert == "TECH"))
        # A revoked tech authorization can no longer exempt reverse-profile interception.
        tech_exempt, tech_auth_status = self.clearance_service.auth_ledger.effective_exemption(
            schedule_id, requested_tech
        )
        fatigue_state = DiverFatigueState(
            prior_dives_count=int(fatigue_raw.get("prior_dives_count", 0)),
            prior_max_depth_m=float(fatigue_raw.get("prior_max_depth_m", 0.0)),
            surface_interval_min=int(fatigue_raw.get("surface_interval_min", 90)),
            cumulative_boat_minutes=float(fatigue_raw.get("cumulative_boat_minutes", 0.0)),
            is_tech_schedule=tech_exempt,
        )
        return _RankInputs(
            run_id=run_id,
            query_id=query_id,
            diver_cert=diver_cert,
            target_depth_m=target_depth_m,
            dive_minute=dive_minute,
            top_k=top_k,
            schedule_id=schedule_id,
            tech_auth_status=tech_auth_status,
            candidates=candidates,
            valid_mask=valid_mask,
            fatigue_state=fatigue_state,
        )

    def _execute_rank_stages(self, inputs: _RankInputs, hazard_policy: CompositeHazardPolicy) -> _RankStageOutput:
        """Chain cert scoring, composite hazard gate, tide, fatigue, quota, and MMR stages."""
        batch_item = DiveQueryBatchItem(
            query_id=inputs.query_id,
            diver_cert=inputs.diver_cert,
            target_depth_m=inputs.target_depth_m,
            candidates=inputs.candidates,
            valid_mask=inputs.valid_mask,
        )
        cert_score = self.cert_service.score_batch([batch_item])[0]

        ood_rejections = [
            {"site_id": row.site_id, "reasons": list(row.ood_reasons)}
            for row in cert_score.candidates
            if row.ood_rejected
        ]
        cand_by_id = {c.site_id: c for c in inputs.candidates}
        cert_by_id = {r.site_id: r for r in cert_score.candidates}

        eligible_ids = [r.site_id for r in cert_score.candidates if r.eligible]

        # Composite hazard gate: cave + strong current stacked beyond the versioned
        # limit is intercepted even though each single factor would pass alone.
        composite_blocked: list[dict[str, Any]] = []
        hazard_blocked_ids: set[str] = set()
        for sid in eligible_ids:
            reason = self.clearance_service.check_candidate(
                terrain=cand_by_id[sid].terrain,
                current_knots=cand_by_id[sid].current_knots,
                hazard_policy=hazard_policy,
            )
            if reason is not None:
                hazard_blocked_ids.add(sid)
                composite_blocked.append({"site_id": sid, "reasons": [reason]})
        deliverable_ids = [sid for sid in eligible_ids if sid not in hazard_blocked_ids]

        tide_requests = [
            TideDecayRequest(
                site_id=sid,
                dive_minute_of_day=inputs.dive_minute,
                base_visibility_m=cand_by_id[sid].visibility_m,
                current_knots=cand_by_id[sid].current_knots,
                terrain=cand_by_id[sid].terrain,
            )
            for sid in deliverable_ids
        ]
        tide_results = {res.site_id: res for res in self.tide_service.evaluate_batch(tide_requests)}

        seq_candidates = [
            DiveSequenceCandidate(
                site_id=sid,
                max_depth_m=cand_by_id[sid].max_depth_m,
                boat_minutes=cand_by_id[sid].boat_minutes,
                current_knots=cand_by_id[sid].current_knots,
                base_utility=cert_by_id[sid].cert_utility * tide_results[sid].tide_multiplier,
            )
            for sid in deliverable_ids
        ]
        damped = {item.site_id: item for item in self.fatigue_service.dampen_candidates(seq_candidates, inputs.fatigue_state)}

        quota_candidates = [
            QuotaCandidate(
                site_id=sid,
                depth_band=classify_depth_band(cand_by_id[sid].max_depth_m),
                terrain=cand_by_id[sid].terrain,
                score=damped[sid].adjusted_utility,
            )
            for sid in deliverable_ids
            if not damped[sid].reverse_profile_blocked
        ]
        slot_budget = min(inputs.top_k, max(0, len(quota_candidates))) if quota_candidates else 0
        quota_sel = self.quota_service.allocate_and_select(quota_candidates, total_slots=slot_budget)

        # Diversify over quota-permitted pool (or all non-reverse-blocked eligible sites if pool smaller).
        pool_ids = list(quota_sel.selected_site_ids) if quota_sel.selected_site_ids else [qc.site_id for qc in quota_candidates]
        terrain_inputs = [
            TerrainCandidate(
                site_id=sid,
                terrain=cand_by_id[sid].terrain,
                max_depth_m=cand_by_id[sid].max_depth_m,
                current_knots=cand_by_id[sid].current_knots,
                effective_visibility_m=tide_results[sid].effective_visibility_m,
                relevance_score=damped[sid].adjusted_utility,
                ground_truth_grade=cand_by_id[sid].relevance_label,
            )
            for sid in pool_ids
        ]
        diversified = self.diversifier_service.diversify(terrain_inputs, top_k=inputs.top_k)

        final_slate: list[dict[str, Any]] = []
        for slot in diversified.ranked_slots:
            sid = slot.site_id
            final_slate.append(
                {
                    "rank": slot.rank,
                    "site_id": sid,
                    "terrain": slot.terrain,
                    "depth_band": classify_depth_band(cand_by_id[sid].max_depth_m),
                    "max_depth_m": cand_by_id[sid].max_depth_m,
                    "matched_tide_window": tide_results[sid].matched_window_id,
                    "tide_phase": tide_results[sid].phase_label,
                    "effective_visibility_m": tide_results[sid].effective_visibility_m,
                    "fatigue_multiplier": damped[sid].fatigue_multiplier,
                    "mmr_score": slot.mmr_score,
                    "window_penalty": slot.window_penalty,
                }
            )
        return _RankStageOutput(
            cert_score=cert_score,
            ood_rejections=ood_rejections,
            composite_blocked=composite_blocked,
            cert_by_id=cert_by_id,
            tide_results=tide_results,
            damped=damped,
            quota_sel=quota_sel,
            diversified=diversified,
            final_slate=final_slate,
        )

    # ------------------------------------------------------------------
    # Public scheduling entry points (read side of the policy lock)
    # ------------------------------------------------------------------

    def run_rerank(self, payload: dict[str, Any]) -> PipelineExecutionResult:
        """Execute full ranking + tide decay + quota allocation + fatigue damping + MMR.

        The active policy version is pinned up front and every pass/block judgment
        inside this run is derived from that same pinned version.
        """
        with self._policy_lock.read():
            edition_id, config_hash, version_seq = self.policy_service.active_stamp
            policy_snapshot = self.policy_service.active_policy()
            inputs = self._prepare_rank_inputs(payload)
            hazard_policy = self.clearance_service.hazard_policy_from(policy_snapshot)
            stage = self._execute_rank_stages(inputs, hazard_policy)

            quality_dict = asdict(stage.diversified.quality)
            entry_id = self.journal_service.record_rerank_run(
                run_id=inputs.run_id,
                edition_id=edition_id,
                config_hash=config_hash,
                ndcg_at_k=stage.diversified.quality.ndcg_at_k,
                ild_score=stage.diversified.quality.ild_score,
                ood_rejected=len(stage.ood_rejections) + (1 if stage.cert_score.ood_query_rejected else 0),
                slot_conserved=stage.quota_sel.plan.conserved,
                payload={
                    "query_id": inputs.query_id,
                    "diver_cert": inputs.diver_cert,
                    "schedule_id": inputs.schedule_id,
                    "tech_auth_status": inputs.tech_auth_status,
                    "version_seq": version_seq,
                    "final_site_ids": [s["site_id"] for s in stage.final_slate],
                    "quota_plan": stage.quota_sel.plan.allocated_slots,
                    "ood_rejections": stage.ood_rejections,
                    "composite_blocked": stage.composite_blocked,
                    "quality": quality_dict,
                },
            )
            return PipelineExecutionResult(
                run_id=inputs.run_id,
                edition_id=edition_id,
                config_hash=config_hash,
                version_seq=version_seq,
                query_id=inputs.query_id,
                diver_cert=inputs.diver_cert,
                schedule_id=inputs.schedule_id,
                tech_auth_status=inputs.tech_auth_status,
                ood_query_rejected=stage.cert_score.ood_query_rejected,
                ood_query_reasons=stage.cert_score.ood_query_reasons,
                ood_site_rejections=stage.ood_rejections,
                composite_blocked=stage.composite_blocked,
                quota_plan=stage.quota_sel.plan.allocated_slots,
                slot_conserved=stage.quota_sel.plan.conserved,
                final_slate=stage.final_slate,
                quality=quality_dict,
                journal_entry_id=entry_id,
            )

    def build_departure_manifest(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Seal the pre-departure deliverable list for the dive leader.

        Last-minute changes are applied on top of the refreshed candidate set and
        every survivor is re-validated under the pinned current policy version, so
        the delivered slate carries freshly computed ordering and freshly conserved
        quotas instead of the stale remainder of the baseline run.
        """
        with self._policy_lock.read():
            edition_id, config_hash, version_seq = self.policy_service.active_stamp
            policy_snapshot = self.policy_service.active_policy()

            trip_id = str(payload.get("trip_id") or f"trip_{uuid.uuid4().hex[:10]}")
            base_run_id = payload.get("base_run_id")
            base_run_id = str(base_run_id) if base_run_id else None
            rerank_payload = dict(payload.get("rerank") or {})
            changes = DepartureChange(
                removed_site_ids=tuple(str(s) for s in (payload.get("changes") or {}).get("removed_site_ids", ())),
                candidate_updates={
                    str(k): dict(v) for k, v in ((payload.get("changes") or {}).get("candidate_updates") or {}).items()
                },
                fatigue_state_override=dict((payload.get("changes") or {}).get("fatigue_state_override") or {}),
                tech_authorization_revoked=bool((payload.get("changes") or {}).get("tech_authorization_revoked", False)),
                tech_authorization_granted=bool((payload.get("changes") or {}).get("tech_authorization_granted", False)),
                note=str((payload.get("changes") or {}).get("note", "")),
            )

            schedule_id = str(rerank_payload.get("schedule_id") or rerank_payload.get("run_id") or trip_id)
            if changes.tech_authorization_revoked:
                self._record_tech_auth_locked("REVOKE", schedule_id, changes.note or "last_minute_revocation")
            elif changes.tech_authorization_granted:
                self._record_tech_auth_locked("GRANT", schedule_id, changes.note or "last_minute_grant")

            removed = set(changes.removed_site_ids)
            merged_candidates: list[dict[str, Any]] = []
            for raw in rerank_payload.get("candidates", []):
                sid = str(raw.get("site_id"))
                if sid in removed:
                    continue
                merged_candidates.append({**raw, **changes.candidate_updates.get(sid, {})})
            effective_payload = {
                **rerank_payload,
                "candidates": merged_candidates,
                "fatigue_state": {
                    **dict(rerank_payload.get("fatigue_state", {})),
                    **changes.fatigue_state_override,
                },
            }

            inputs = self._prepare_rank_inputs(effective_payload, default_run_id=f"manifest_{trip_id}")
            hazard_policy = self.clearance_service.hazard_policy_from(policy_snapshot)
            stage = self._execute_rank_stages(inputs, hazard_policy)

            baseline_site_ids: list[str] = []
            baseline_edition_id: str | None = None
            baseline_config_hash: str | None = None
            if base_run_id:
                entries = self.journal_service.list_entries(run_id=base_run_id, event_type="RERANK_RUN", limit=1)
                if entries:
                    baseline_site_ids = [str(s) for s in entries[0]["payload"].get("final_site_ids", [])]
                    baseline_edition_id = str(entries[0]["edition_id"])
                    baseline_config_hash = str(entries[0]["config_hash"])

            baseline_set = set(baseline_site_ids)
            deliverable_slate: list[dict[str, Any]] = []
            for row in stage.final_slate:
                deliverable_slate.append(
                    {
                        **row,
                        "in_baseline_slate": (row["site_id"] in baseline_set) if base_run_id else None,
                    }
                )

            held_items = self._collect_held_items(
                baseline_site_ids=baseline_site_ids,
                inputs=inputs,
                stage=stage,
                removed=removed,
                delivered_ids={row["site_id"] for row in deliverable_slate},
            )

            changes_applied = bool(
                removed
                or changes.candidate_updates
                or changes.fatigue_state_override
                or changes.tech_authorization_revoked
                or changes.tech_authorization_granted
            )
            decision = self.clearance_service.adjudicate(
                deliverable_slate=deliverable_slate,
                held_items=held_items,
                changes_applied=changes_applied,
            )
            policy_version_changed = baseline_config_hash is not None and baseline_config_hash != config_hash
            leader_note = self.clearance_service.leader_note(
                decision=decision,
                deliverable_count=len(deliverable_slate),
                held_count=len(held_items),
                policy_version_changed=policy_version_changed,
                tech_auth_status=inputs.tech_auth_status,
            )

            manifest_id = f"manifest_{uuid.uuid4().hex[:10]}"
            sealed_at = utc_now_iso()
            journal_payload = {
                "manifest_id": manifest_id,
                "trip_id": trip_id,
                "base_run_id": base_run_id,
                "decision": decision,
                "version_seq": version_seq,
                "baseline_edition_id": baseline_edition_id,
                "baseline_config_hash": baseline_config_hash,
                "policy_version_changed": policy_version_changed,
                "schedule_id": schedule_id,
                "tech_auth_status": inputs.tech_auth_status,
                "changes": {
                    "removed_site_ids": list(changes.removed_site_ids),
                    "candidate_updates": changes.candidate_updates,
                    "fatigue_state_override": changes.fatigue_state_override,
                    "tech_authorization_revoked": changes.tech_authorization_revoked,
                    "tech_authorization_granted": changes.tech_authorization_granted,
                    "note": changes.note,
                },
                "deliverable_site_ids": [row["site_id"] for row in deliverable_slate],
                "held_items": [
                    {"site_id": h.site_id, "reason_codes": list(h.reason_codes), "detail": h.detail}
                    for h in held_items
                ],
                "quota_plan": stage.quota_sel.plan.allocated_slots,
                "composite_blocked": stage.composite_blocked,
                "sealed_at": sealed_at,
            }
            entry_id = self.journal_service.record_departure_manifest(
                run_id=inputs.run_id,
                edition_id=edition_id,
                config_hash=config_hash,
                slot_conserved=stage.quota_sel.plan.conserved,
                payload=journal_payload,
            )
            manifest = DepartureManifest(
                manifest_id=manifest_id,
                trip_id=trip_id,
                base_run_id=base_run_id,
                decision=decision,
                edition_id=edition_id,
                config_hash=config_hash,
                version_seq=version_seq,
                baseline_edition_id=baseline_edition_id,
                baseline_config_hash=baseline_config_hash,
                policy_version_changed=policy_version_changed,
                schedule_id=schedule_id,
                tech_auth_status=inputs.tech_auth_status,
                deliverable_slate=deliverable_slate,
                held_items=held_items,
                quota_plan=stage.quota_sel.plan.allocated_slots,
                slot_conserved=stage.quota_sel.plan.conserved,
                ordering_regenerated=True,
                quota_reallocated=True,
                sealed_at=sealed_at,
                journal_entry_id=entry_id,
                leader_note=leader_note,
            )
            return manifest.to_dict()

    def _collect_held_items(
        self,
        *,
        baseline_site_ids: list[str],
        inputs: _RankInputs,
        stage: _RankStageOutput,
        removed: set[str],
        delivered_ids: set[str],
    ) -> list[HeldItem]:
        """Attribute every undelivered baseline/candidate site to explicit hold reasons."""
        ood_by_id = {r["site_id"]: list(r["reasons"]) for r in stage.ood_rejections}
        composite_by_id = {r["site_id"]: list(r["reasons"]) for r in stage.composite_blocked}
        candidate_ids = {c.site_id for c in inputs.candidates}
        universe = list(dict.fromkeys([*baseline_site_ids, *[c.site_id for c in inputs.candidates]]))

        held: list[HeldItem] = []
        for sid in universe:
            if sid in delivered_ids:
                continue
            reasons: list[str] = []
            details: list[str] = []
            if sid in removed or sid not in candidate_ids:
                reasons.append(HOLD_SITE_REMOVED)
                details.append("removed by last-minute change" if sid in removed else "absent from refreshed candidate set")
            if sid in ood_by_id:
                reasons.append(HOLD_OOD_REJECTED)
                details.extend(ood_by_id[sid])
            if sid in composite_by_id:
                reasons.extend(composite_by_id[sid])
                details.append("cave and strong current stacked beyond safe limit")
            cert_row = stage.cert_by_id.get(sid)
            if cert_row is not None and not cert_row.eligible and not cert_row.ood_rejected:
                reasons.append(HOLD_CERT_OR_RULE_BLOCKED)
                details.append(f"winning_rule={cert_row.winning_rule_id}:{cert_row.winning_action}")
            damped_row = stage.damped.get(sid)
            if damped_row is not None and damped_row.reverse_profile_blocked:
                reasons.append(HOLD_REVERSE_PROFILE)
                if inputs.tech_auth_status == TECH_AUTH_REVOKED:
                    reasons.append(HOLD_TECH_AUTH_REVOKED)
                    details.append("tech authorization revoked; reverse-profile exemption no longer applies")
            if not reasons:
                reasons.append(HOLD_QUOTA_EXCLUDED)
                details.append("passed all gates but cut by re-allocated quota or rerank budget")
            held.append(
                HeldItem(
                    site_id=sid,
                    reason_codes=tuple(dict.fromkeys(reasons)),
                    detail="; ".join(details),
                )
            )
        return held

    # ------------------------------------------------------------------
    # Safety-state mutations (write side of the policy lock)
    # ------------------------------------------------------------------

    def _record_tech_auth_locked(self, action: str, schedule_id: str, reason: str) -> int:
        """Mutate the tech-auth ledger and journal it; caller must hold the policy lock."""
        ledger = self.clearance_service.auth_ledger
        record = ledger.revoke(schedule_id, reason=reason) if action == "REVOKE" else ledger.grant(schedule_id, reason=reason)
        edition_id, config_hash, _ = self.policy_service.active_stamp
        return self.journal_service.record_tech_auth_event(
            run_id=f"techauth_{uuid.uuid4().hex[:10]}",
            edition_id=edition_id,
            config_hash=config_hash,
            action=action,
            payload={
                "schedule_id": record.schedule_id,
                "state": record.state,
                "reason": record.reason,
                "updated_at": record.updated_at,
            },
        )

    def grant_tech_authorization(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Grant or restore the tech-schedule reverse-profile exemption."""
        schedule_id = str(payload["schedule_id"])
        reason = str(payload.get("reason", "api_grant"))
        with self._policy_lock.write():
            entry_id = self._record_tech_auth_locked("GRANT", schedule_id, reason)
            edition_id, config_hash, version_seq = self.policy_service.active_stamp
        return {
            "schedule_id": schedule_id,
            "state": "ACTIVE",
            "edition_id": edition_id,
            "config_hash": config_hash,
            "version_seq": version_seq,
            "journal_entry_id": entry_id,
        }

    def revoke_tech_authorization(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Revoke the tech-schedule exemption; reverse-profile interception applies again."""
        schedule_id = str(payload["schedule_id"])
        reason = str(payload.get("reason", "api_revoke"))
        with self._policy_lock.write():
            entry_id = self._record_tech_auth_locked("REVOKE", schedule_id, reason)
            edition_id, config_hash, version_seq = self.policy_service.active_stamp
        return {
            "schedule_id": schedule_id,
            "state": "REVOKED",
            "edition_id": edition_id,
            "config_hash": config_hash,
            "version_seq": version_seq,
            "journal_entry_id": entry_id,
        }

    def apply_policy_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish a policy edition update and propagate invalidation to downstream caches.

        Takes the exclusive write side of the policy lock, so a publish can never
        interleave with an in-flight scheduling decision.
        """
        req = PolicyUpdateRequest(
            edition_id=str(payload["edition_id"]),
            tide_windows=tuple(payload.get("tide_windows", ())),
            depth_band_weights=dict(payload.get("depth_band_weights", {})),
            mmr_lambda=payload.get("mmr_lambda"),
            terrain_window_size=payload.get("terrain_window_size"),
            max_consecutive_same_terrain=payload.get("max_consecutive_same_terrain"),
            composite_hazard_policy=payload.get("composite_hazard_policy"),
            reason=str(payload.get("reason", "api_policy_update")),
        )
        with self._policy_lock.write():
            report = self.policy_service.apply_update(req)
        return {
            "edition_id": report.edition_id,
            "config_hash": report.config_hash,
            "version_seq": report.version_seq,
            "evicted_counts": report.evicted_counts,
            "journal_entry_id": report.journal_entry_id,
        }

    def run_sample_file(self, sample_filename: str) -> dict[str, Any]:
        """Load a sample JSON dataset from sample_data/ and execute queries inside it."""
        sample_path = _project_root() / "sample_data" / sample_filename
        if not sample_path.is_file():
            sample_path = Path("/app/sample_data") / sample_filename
        data = json.loads(sample_path.read_text(encoding="utf-8"))

        if "queries" in data:
            outputs = [self.run_rerank(q).to_dict() for q in data["queries"]]
            return {
                "dataset": sample_filename,
                "query_count": len(outputs),
                "results": outputs,
                "journal_summary": asdict(self.journal_service.summarize()),
            }
        result = self.run_rerank(data).to_dict()
        return {
            "dataset": sample_filename,
            "query_count": 1,
            "results": [result],
            "journal_summary": asdict(self.journal_service.summarize()),
        }
