from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from golf_tee_rank.core.tee_sqlite_vault import (
    CorruptTeeSlotFault,
    TeeVaultStore,
    VersionConflictFault,
)
from golf_tee_rank.course_rank_versioner import CourseRankVersionerService


def _default_spec() -> dict[str, object]:
    return {
        "course_id": "pebble_ridge_links",
        "utility_weights": {"booking_cvr_prior": 1.4, "handicap_slope_fit": 0.85},
        "softmax_temperature": 1.3,
        "ood_radius_limit": 4.5,
        "confidence_floor": 0.12,
        "dew_decay": {"prime_hour_start": 7, "prime_hour_end": 11, "decay_half_life_min": 180.0, "prime_lift": 0.35},
        "green_rules": {"rule_weights": {"maintenance_blackout": 120, "frost_delay_hold": 95}},
        "par_spread": {"window_len": 3, "max_same_tier": 1, "tier_penalty": 0.28},
        "tee_quotas": {"sheet_slots": 9, "block_ratios": {"morning_prime": 0.5, "midday_flow": 0.5}},
    }


class TestCourseRankVersioner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault = TeeVaultStore(root / "golf.db")
        self.snapshot_file = root / "epoch_snapshot.json"
        self.versioner = CourseRankVersionerService(self.vault, self.snapshot_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_journal_mode_and_atomic_snapshot_persistence(self) -> None:
        self.assertEqual(self.vault.query_journal_mode(), "wal")
        spec = self.versioner.seed_from_dict(_default_spec())
        self.assertEqual(spec.epoch_num, 1)
        disk = json.loads(self.snapshot_file.read_text(encoding="utf-8"))
        self.assertEqual(disk["config_hash"], spec.config_hash)

    def test_stale_expected_epoch_raises_version_conflict_fault(self) -> None:
        self.versioner.seed_from_dict(_default_spec())
        self.versioner.rollout_epoch("pebble_ridge_links", {"softmax_temperature": 1.5}, expected_epoch=1)
        with self.assertRaises(VersionConflictFault):
            self.versioner.rollout_epoch("pebble_ridge_links", {"softmax_temperature": 1.7}, expected_epoch=1)

    def test_rollout_and_revert_broadcast_config_hash_invalidation(self) -> None:
        # every rollout or revert computes a fresh SHA-256 config_hash and triggers cache invalidation hooks
        seen_hashes: list[str] = []
        self.versioner.attach_invalidation_hook(seen_hashes.append)
        e1 = self.versioner.seed_from_dict(_default_spec())
        e2 = self.versioner.rollout_epoch("pebble_ridge_links", {"softmax_temperature": 1.65}, expected_epoch=1)
        self.assertNotEqual(e1.config_hash, e2.config_hash)
        reverted = self.versioner.revert_epoch("pebble_ridge_links", target_epoch=1, expected_active_epoch=2)
        self.assertEqual(reverted.epoch_num, 1)
        self.assertEqual(reverted.config_hash, e1.config_hash)
        self.assertEqual(seen_hashes, [e1.config_hash, e2.config_hash, e1.config_hash])

    def test_invalid_temperature_or_empty_weights_rejected(self) -> None:
        self.versioner.seed_from_dict(_default_spec())
        with self.assertRaises(CorruptTeeSlotFault):
            self.versioner.rollout_epoch("pebble_ridge_links", {"softmax_temperature": 0.0}, expected_epoch=1)
        with self.assertRaises(CorruptTeeSlotFault):
            self.versioner.rollout_epoch("pebble_ridge_links", {"utility_weights": {}}, expected_epoch=1)

    def test_epoch_history_marks_single_active_epoch(self) -> None:
        self.versioner.seed_from_dict(_default_spec())
        self.versioner.rollout_epoch("pebble_ridge_links", {"softmax_temperature": 1.8}, expected_epoch=1)
        hist = self.versioner.epoch_history("pebble_ridge_links")
        self.assertEqual([h.epoch_num for h in hist], [1, 2])
        self.assertFalse(hist[0].active)
        self.assertTrue(hist[1].active)

    def test_restarted_versioner_retains_latest_epoch_from_sqlite(self) -> None:
        self.versioner.seed_from_dict(_default_spec())
        e2 = self.versioner.rollout_epoch("pebble_ridge_links", {"ood_radius_limit": 5.5}, expected_epoch=1)
        restarted = CourseRankVersionerService(self.vault, self.snapshot_file)
        loaded = restarted.seed_from_dict(_default_spec())
        self.assertEqual(loaded.epoch_num, 2)
        self.assertEqual(loaded.config_hash, e2.config_hash)


if __name__ == "__main__":
    unittest.main()
