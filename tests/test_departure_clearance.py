"""Tests for pre-departure clearance: composite hazards, tech-auth revocation, version pinning."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from diving_site_rank.departure_clearance import (
    COMPOSITE_CAVE_STRONG_CURRENT,
    TECH_AUTH_REVOKED,
    CompositeHazardPolicy,
    TechAuthorizationLedger,
    evaluate_composite_hazard,
)
from diving_site_rank.pipeline import DivingRankPipeline
from diving_site_rank.server import create_server


def _site(site_id: str, terrain: str, depth: float, current: float, **overrides) -> dict:
    """Build one candidate payload with sane defaults."""
    base = {
        "site_id": site_id,
        "terrain": terrain,
        "max_depth_m": depth,
        "min_cert_tier": "AOW",
        "current_knots": current,
        "visibility_m": 22.0,
        "water_temp_c": 27.0,
        "coral_cover": 0.6,
        "wreck_grade": 0.0,
        "boat_minutes": 25.0,
        "base_logit": 3.0,
        "relevance_label": 2.0,
    }
    base.update(overrides)
    return base


def _rerank_payload(**overrides) -> dict:
    """Build a rerank payload exercising hazard, quota, and fatigue stages."""
    payload = {
        "run_id": "run_clearance_test",
        "schedule_id": "sched_clearance_test",
        "query_id": "q_clearance",
        "diver_cert": "TECH",
        "target_depth_m": 40.0,
        "dive_minute_of_day": 450,
        "top_k": 5,
        "fatigue_state": {
            "prior_dives_count": 1,
            "prior_max_depth_m": 30.0,
            "surface_interval_min": 80,
            "cumulative_boat_minutes": 30.0,
            "is_tech_schedule": True,
        },
        "candidates": [
            _site("site_wall_alpha", "wall", 26.0, 1.0),
            _site("site_cave_calm", "cave_cenote", 22.0, 1.0),
            _site("site_drift_swift", "drift", 24.0, 2.6),
            _site("site_cave_swift", "cave_cenote", 23.0, 2.6),
            _site("site_wreck_mid", "wreck", 28.0, 0.8),
        ],
    }
    payload.update(overrides)
    return payload


class TestCompositeHazardGate(unittest.TestCase):
    """Cave or strong current alone passes; stacked beyond the limit is intercepted."""

    def test_cave_alone_and_current_alone_pass(self) -> None:
        policy = CompositeHazardPolicy.from_dict({"strong_current_knots": 2.0})
        self.assertIsNone(evaluate_composite_hazard(terrain="cave_cenote", current_knots=1.9, policy=policy))
        self.assertIsNone(evaluate_composite_hazard(terrain="drift", current_knots=3.5, policy=policy))
        self.assertIsNone(evaluate_composite_hazard(terrain="wall", current_knots=0.5, policy=policy))

    def test_stacked_cave_and_strong_current_blocked(self) -> None:
        policy = CompositeHazardPolicy.from_dict({"strong_current_knots": 2.0})
        reason = evaluate_composite_hazard(terrain="cave_cenote", current_knots=2.0, policy=policy)
        self.assertEqual(reason, COMPOSITE_CAVE_STRONG_CURRENT)

    def test_disabled_policy_never_blocks(self) -> None:
        policy = CompositeHazardPolicy.from_dict({"enabled": False, "strong_current_knots": 0.1})
        self.assertIsNone(evaluate_composite_hazard(terrain="cave_cenote", current_knots=9.9, policy=policy))

    def test_pipeline_blocks_only_the_stacked_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            result = pipe.run_rerank(_rerank_payload())
            blocked_ids = {row["site_id"] for row in result.composite_blocked}
            self.assertEqual(blocked_ids, {"site_cave_swift"})
            delivered_ids = {row["site_id"] for row in result.final_slate}
            self.assertIn("site_cave_calm", delivered_ids)
            self.assertIn("site_drift_swift", delivered_ids)
            self.assertNotIn("site_cave_swift", delivered_ids)
            self.assertEqual(result.composite_blocked[0]["reasons"], [COMPOSITE_CAVE_STRONG_CURRENT])


class TestTechAuthorizationRevocation(unittest.TestCase):
    """A revoked tech authorization can no longer exempt reverse-profile interception."""

    def _deep_second_dive_payload(self) -> dict:
        return _rerank_payload(
            candidates=[
                _site("site_deep_wall", "wall", 45.0, 1.0, min_cert_tier="TECH"),
                _site("site_shallow_reef", "coral_reef", 15.0, 0.6, min_cert_tier="OW"),
            ]
        )

    def test_ledger_untracked_defaults_to_implicit_grant(self) -> None:
        ledger = TechAuthorizationLedger()
        exempt, status = ledger.effective_exemption("sched_x", True)
        self.assertTrue(exempt)
        self.assertEqual(status, "UNTRACKED")
        exempt_no, status_no = ledger.effective_exemption("sched_x", False)
        self.assertFalse(exempt_no)
        self.assertEqual(status_no, "NOT_REQUESTED")

    def test_ledger_revoke_blocks_exemption_until_regrant(self) -> None:
        ledger = TechAuthorizationLedger()
        ledger.revoke("sched_x", reason="weather")
        exempt, status = ledger.effective_exemption("sched_x", True)
        self.assertFalse(exempt)
        self.assertEqual(status, TECH_AUTH_REVOKED)
        ledger.grant("sched_x", reason="cleared")
        exempt_again, status_again = ledger.effective_exemption("sched_x", True)
        self.assertTrue(exempt_again)
        self.assertEqual(status_again, "ACTIVE")

    def test_revocation_mid_schedule_enforces_reverse_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            payload = self._deep_second_dive_payload()

            before = pipe.run_rerank(payload)
            self.assertEqual(before.tech_auth_status, "UNTRACKED")
            self.assertIn("site_deep_wall", {row["site_id"] for row in before.final_slate})

            pipe.revoke_tech_authorization({"schedule_id": "sched_clearance_test", "reason": "lost_tech_cover"})
            after = pipe.run_rerank(payload)
            self.assertEqual(after.tech_auth_status, "REVOKED")
            self.assertNotIn("site_deep_wall", {row["site_id"] for row in after.final_slate})
            self.assertIn("site_shallow_reef", {row["site_id"] for row in after.final_slate})

            pipe.grant_tech_authorization({"schedule_id": "sched_clearance_test", "reason": "cover_restored"})
            restored = pipe.run_rerank(payload)
            self.assertEqual(restored.tech_auth_status, "ACTIVE")
            self.assertIn("site_deep_wall", {row["site_id"] for row in restored.final_slate})

    def test_tech_auth_events_are_journaled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            pipe.revoke_tech_authorization({"schedule_id": "sched_audit", "reason": "r"})
            entries = pipe.journal_service.list_entries(event_type="TECH_AUTH_REVOKE")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["payload"]["schedule_id"], "sched_audit")


class TestPolicyVersionPinning(unittest.TestCase):
    """Concurrent scheduling and policy publishing never mix versions in one run."""

    def test_concurrent_rerank_and_publish_stay_version_consistent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            baseline_stamp = pipe.policy_service.active_stamp
            payload = _rerank_payload()
            updated_event = threading.Event()
            errors: list[BaseException] = []
            results: list[tuple[str, str, frozenset]] = []
            results_lock = threading.Lock()

            def worker() -> None:
                try:
                    while not updated_event.is_set():
                        res = pipe.run_rerank(payload)
                        with results_lock:
                            results.append(
                                (
                                    res.edition_id,
                                    res.config_hash,
                                    frozenset(row["site_id"] for row in res.composite_blocked),
                                )
                            )
                    for _ in range(3):
                        res = pipe.run_rerank(payload)
                        with results_lock:
                            results.append(
                                (
                                    res.edition_id,
                                    res.config_hash,
                                    frozenset(row["site_id"] for row in res.composite_blocked),
                                )
                            )
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            pipe.apply_policy_update(
                {
                    "edition_id": "2026.12.07-relaxed-hazard",
                    "composite_hazard_policy": {
                        "enabled": True,
                        "cave_terrains": ["cave_cenote"],
                        "strong_current_knots": 5.0,
                    },
                    "reason": "relax_composite_limit",
                }
            )
            updated_event.set()
            for t in threads:
                t.join(timeout=30)

            self.assertEqual(errors, [])
            self.assertGreater(len(results), 0)
            new_stamp = pipe.policy_service.active_stamp
            self.assertNotEqual(baseline_stamp[1], new_stamp[1])
            seen_stamps = set()
            for edition_id, config_hash, blocked_ids in results:
                seen_stamps.add((edition_id, config_hash))
                if config_hash == baseline_stamp[1]:
                    # Old version: cave + 2.6kn exceeds the 2.0kn limit -> intercepted.
                    self.assertEqual(blocked_ids, frozenset({"site_cave_swift"}))
                elif config_hash == new_stamp[1]:
                    # New version: 2.6kn is below the relaxed 5.0kn limit -> released.
                    self.assertEqual(blocked_ids, frozenset())
                else:
                    self.fail(f"run reported unknown policy stamp {(edition_id, config_hash)}")
            self.assertEqual(len(seen_stamps), 2)

    def test_result_stamp_matches_journal_stamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            res = pipe.run_rerank(_rerank_payload())
            entries = pipe.journal_service.list_entries(run_id=res.run_id, event_type="RERANK_RUN")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["edition_id"], res.edition_id)
            self.assertEqual(entries[0]["config_hash"], res.config_hash)
            self.assertGreaterEqual(res.version_seq, 1)


class TestDepartureManifest(unittest.TestCase):
    """Last-minute changes: the system decides what this trip can still deliver."""

    def _manifest_payload(self, baseline_run_id: str, changes: dict, rerank: dict | None = None) -> dict:
        return {
            "trip_id": "trip_manifest_test",
            "base_run_id": baseline_run_id,
            "rerank": rerank if rerank is not None else _rerank_payload(),
            "changes": changes,
        }

    def test_partial_delivery_with_fresh_order_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            baseline = pipe.run_rerank(_rerank_payload())
            baseline_ids = [row["site_id"] for row in baseline.final_slate]
            self.assertNotIn("site_cave_swift", baseline_ids)

            manifest = pipe.build_departure_manifest(
                self._manifest_payload(
                    baseline.run_id,
                    {
                        "removed_site_ids": ["site_wreck_mid"],
                        "candidate_updates": {"site_cave_calm": {"current_knots": 2.8}},
                        "note": "wreck closed; cave current picked up",
                    },
                )
            )
            self.assertEqual(manifest["decision"], "PARTIAL_DELIVERY")
            self.assertTrue(manifest["ordering_regenerated"])
            self.assertTrue(manifest["quota_reallocated"])
            self.assertTrue(manifest["slot_conserved"])

            held = {h["site_id"]: h["reason_codes"] for h in manifest["held_items"]}
            self.assertIn("SITE_REMOVED_BY_LAST_MINUTE_CHANGE", held["site_wreck_mid"])
            self.assertIn(COMPOSITE_CAVE_STRONG_CURRENT, held["site_cave_calm"])

            delivered_ids = [row["site_id"] for row in manifest["deliverable_slate"]]
            self.assertNotIn("site_wreck_mid", delivered_ids)
            self.assertNotIn("site_cave_calm", delivered_ids)
            self.assertGreater(len(delivered_ids), 0)
            ranks = sorted(row["rank"] for row in manifest["deliverable_slate"])
            self.assertEqual(ranks, list(range(1, len(ranks) + 1)))
            self.assertEqual(sum(manifest["quota_plan"].values()), len(delivered_ids))

    def test_no_changes_full_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            payload = _rerank_payload(
                candidates=[
                    _site("site_wall_alpha", "wall", 26.0, 1.0),
                    _site("site_wreck_mid", "wreck", 28.0, 0.8),
                ]
            )
            baseline = pipe.run_rerank(payload)
            manifest = pipe.build_departure_manifest(
                {
                    "trip_id": "trip_clean",
                    "base_run_id": baseline.run_id,
                    "rerank": payload,
                    "changes": {},
                }
            )
            self.assertEqual(manifest["decision"], "FULL_DELIVERY")
            self.assertEqual(manifest["held_count"], 0)
            self.assertEqual(
                [row["site_id"] for row in manifest["deliverable_slate"]],
                [row["site_id"] for row in baseline.final_slate],
            )

    def test_all_removed_means_no_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            payload = _rerank_payload()
            baseline = pipe.run_rerank(payload)
            all_ids = [c["site_id"] for c in payload["candidates"]]
            manifest = pipe.build_departure_manifest(
                self._manifest_payload(baseline.run_id, {"removed_site_ids": all_ids})
            )
            self.assertEqual(manifest["decision"], "NO_DELIVERY")
            self.assertEqual(manifest["deliverable_count"], 0)
            # Every site approved in the baseline slate is now held as removed.
            self.assertEqual(manifest["held_count"], len(baseline.final_slate))
            for held in manifest["held_items"]:
                self.assertIn("SITE_REMOVED_BY_LAST_MINUTE_CHANGE", held["reason_codes"])

    def test_manifest_tech_revocation_blocks_deep_holdovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            payload = _rerank_payload(
                candidates=[
                    _site("site_deep_wall", "wall", 45.0, 1.0, min_cert_tier="TECH"),
                    _site("site_shallow_reef", "coral_reef", 15.0, 0.6, min_cert_tier="OW"),
                ]
            )
            baseline = pipe.run_rerank(payload)
            self.assertIn("site_deep_wall", {row["site_id"] for row in baseline.final_slate})

            manifest = pipe.build_departure_manifest(
                self._manifest_payload(
                    baseline.run_id,
                    {"tech_authorization_revoked": True, "note": "tech cover withdrawn at the dock"},
                    rerank=payload,
                )
            )
            self.assertEqual(manifest["tech_auth_status"], "REVOKED")
            held = {h["site_id"]: h["reason_codes"] for h in manifest["held_items"]}
            self.assertIn("REVERSE_PROFILE_EXCEEDS_PRIOR_DEPTH", held["site_deep_wall"])
            self.assertIn("TECH_AUTH_REVOKED", held["site_deep_wall"])
            self.assertEqual(
                [row["site_id"] for row in manifest["deliverable_slate"]], ["site_shallow_reef"]
            )

    def test_manifest_after_policy_publish_revalidates_under_new_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            baseline = pipe.run_rerank(_rerank_payload())
            pipe.apply_policy_update(
                {
                    "edition_id": "2026.12.07-stricter-hazard",
                    "composite_hazard_policy": {
                        "enabled": True,
                        "cave_terrains": ["cave_cenote"],
                        "strong_current_knots": 0.5,
                    },
                    "reason": "storm_surge_precaution",
                }
            )
            manifest = pipe.build_departure_manifest(self._manifest_payload(baseline.run_id, {}))
            self.assertTrue(manifest["policy_version_changed"])
            self.assertEqual(manifest["baseline_edition_id"], baseline.edition_id)
            self.assertNotEqual(manifest["edition_id"], baseline.edition_id)
            held = {h["site_id"]: h["reason_codes"] for h in manifest["held_items"]}
            # Under the stricter 0.5kn limit every cave candidate is now stacked-risk.
            self.assertIn(COMPOSITE_CAVE_STRONG_CURRENT, held["site_cave_calm"])
            self.assertIn(COMPOSITE_CAVE_STRONG_CURRENT, held["site_cave_swift"])

    def test_manifest_is_journaled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            baseline = pipe.run_rerank(_rerank_payload())
            manifest = pipe.build_departure_manifest(self._manifest_payload(baseline.run_id, {}))
            entries = pipe.journal_service.list_entries(event_type="DEPARTURE_MANIFEST")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["entry_id"], manifest["journal_entry_id"])
            self.assertEqual(entries[0]["payload"]["manifest_id"], manifest["manifest_id"])
            self.assertEqual(entries[0]["config_hash"], manifest["config_hash"])


class TestDepartureManifestHttpApi(unittest.TestCase):
    """HTTP roundtrip for the departure manifest and tech-auth endpoints."""

    def test_manifest_and_tech_auth_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, state_dir=tmp)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                def post(path: str, payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"{base}{path}",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    return json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))

                baseline = post("/api/v1/diving/rerank", _rerank_payload())
                self.assertIn("site_cave_swift", {row["site_id"] for row in baseline["composite_blocked"]})

                revoke = post(
                    "/api/v1/diving/tech-auth/revoke",
                    {"schedule_id": "sched_clearance_test", "reason": "dock_call"},
                )
                self.assertEqual(revoke["state"], "REVOKED")

                manifest = post(
                    "/api/v1/diving/departure/manifest",
                    {
                        "trip_id": "trip_http",
                        "base_run_id": baseline["run_id"],
                        "rerank": _rerank_payload(),
                        "changes": {"removed_site_ids": ["site_wreck_mid"]},
                    },
                )
                self.assertEqual(manifest["decision"], "PARTIAL_DELIVERY")
                self.assertEqual(manifest["tech_auth_status"], "REVOKED")
                self.assertTrue(manifest["slot_conserved"])
                self.assertGreater(manifest["journal_entry_id"], 0)

                grant = post(
                    "/api/v1/diving/tech-auth/grant",
                    {"schedule_id": "sched_clearance_test", "reason": "cover_restored"},
                )
                self.assertEqual(grant["state"], "ACTIVE")
            finally:
                server.shutdown()
                server.server_close()


class TestDepartureManifestSampleCli(unittest.TestCase):
    """The shipped sample payload produces a partial delivery with all four hold causes."""

    def test_sample_departure_change_payload(self) -> None:
        sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "departure_change_payload.json"
        payload = json.loads(sample_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            baseline = pipe.run_rerank(payload["baseline"])
            self.assertEqual(len(baseline.final_slate), 5)
            manifest = pipe.build_departure_manifest(
                {
                    "trip_id": payload["trip_id"],
                    "base_run_id": baseline.run_id,
                    "rerank": payload["baseline"],
                    "changes": payload["changes"],
                }
            )
            self.assertEqual(manifest["decision"], "PARTIAL_DELIVERY")
            self.assertEqual(
                [row["site_id"] for row in manifest["deliverable_slate"]], ["site_old_cargo_wreck"]
            )
            held = {h["site_id"]: h["reason_codes"] for h in manifest["held_items"]}
            self.assertIn("TECH_AUTH_REVOKED", held["site_deep_tech_wall"])
            self.assertIn("SITE_REMOVED_BY_LAST_MINUTE_CHANGE", held["site_reef_garden_north"])
            self.assertIn(COMPOSITE_CAVE_STRONG_CURRENT, held["site_cavern_swift"])
            self.assertIn("REVERSE_PROFILE_EXCEEDS_PRIOR_DEPTH", held["site_blue_hole_rim"])


if __name__ == "__main__":
    unittest.main()
