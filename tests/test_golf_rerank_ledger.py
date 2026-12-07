from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore
from golf_tee_rank.dew_window_decay import DewWindowDecayService
from golf_tee_rank.fairway_utility_scorer import FairwayUtilityScorerService, TeeSlotCandidate
from golf_tee_rank.golf_rerank_ledger import GolfRerankLedgerService
from golf_tee_rank.green_open_reranker import GreenOpenRerankerService
from golf_tee_rank.par_tier_spread import ParTierSpreadService


def _build_positions(items: list[tuple[str, str]], now_ts: int = 1733382000):
    scorer = FairwayUtilityScorerService()
    dew = DewWindowDecayService()
    reranker = GreenOpenRerankerService()
    spread = ParTierSpreadService()
    slots = [
        TeeSlotCandidate.from_payload(
            {
                "tee_id": tid,
                "course_loop": "north_18",
                "tee_block": "morning_prime",
                "par_tier": tier,
                "tee_ts": now_ts + 3600 + i * 600,
                "open_spots": 4,
                "booking_cvr_prior": 0.35 - i * 0.02,
                "handicap_slope_fit": 0.85,
                "pace_of_play_score": 0.85,
                "green_fee_value": 0.80,
                "weather_comfort": 0.85,
                "cart_friction": 0.15,
            }
        )
        for i, (tid, tier) in enumerate(items)
    ]
    open_out = reranker.filter_and_rerank(dew.evaluate_tee_windows(scorer.score_tee_batch(slots), now_ts=now_ts, windows=[])).open_candidates
    return spread.spread_tiers(open_out).positions


class TestGolfRerankLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = TeeVaultStore(Path(self.tmp.name) / "ledger.db")
        self.ledger = GolfRerankLedgerService(self.vault)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_all_closed_or_empty_open_tees_guard_avoids_zero_division(self) -> None:
        # empty open positions must return NO_OPEN_TEES cleanly without 0/0 error
        metrics, _ = self.ledger.record_bucket_eval(
            sheet_id="sheet-all-closed",
            course_id="pebble_ridge_links",
            positions=[],
            closed_count=4,
            relevant_ids=["tee_1"],
            epoch_num=1,
            config_hash="h1",
        )
        self.assertEqual(metrics.bucket_status, "NO_OPEN_TEES")
        self.assertEqual(metrics.ndcg_at_k, 0.0)
        self.assertEqual(metrics.empty_bucket_count, 1)

    def test_empty_relevant_set_guard_returns_explicit_status(self) -> None:
        # empty relevant_ids returns EMPTY_RELEVANT_SET instead of crashing IDCG
        positions = _build_positions([("t1", "championship"), ("t2", "resort")])
        metrics, _ = self.ledger.record_bucket_eval(
            sheet_id="sheet-no-labels",
            course_id="pebble_ridge_links",
            positions=positions,
            closed_count=0,
            relevant_ids=[],
            epoch_num=1,
            config_hash="h1",
        )
        self.assertEqual(metrics.bucket_status, "EMPTY_RELEVANT_SET")
        self.assertEqual(metrics.ndcg_at_k, 0.0)
        self.assertEqual(metrics.empty_bucket_count, 1)

    def test_ideal_ranking_gives_ndcg_one_and_mrr_one(self) -> None:
        positions = _build_positions([("t1", "championship"), ("t2", "resort"), ("t3", "executive")])
        metrics, _ = self.ledger.record_bucket_eval(
            sheet_id="sheet-ideal",
            course_id="pebble_ridge_links",
            positions=positions,
            closed_count=0,
            relevant_ids=["t1", "t2"],
            epoch_num=1,
            config_hash="h1",
        )
        self.assertEqual(metrics.bucket_status, "OK")
        self.assertAlmostEqual(metrics.ndcg_at_k, 1.0, places=6)
        self.assertAlmostEqual(metrics.mrr, 1.0, places=6)

    def test_zero_relevant_hits_reports_zero_hits_status(self) -> None:
        positions = _build_positions([("t1", "championship"), ("t2", "resort")])
        metrics, _ = self.ledger.record_bucket_eval(
            sheet_id="sheet-miss",
            course_id="pebble_ridge_links",
            positions=positions,
            closed_count=0,
            relevant_ids=["t99"],
            epoch_num=1,
            config_hash="h1",
        )
        self.assertEqual(metrics.bucket_status, "ZERO_RELEVANT_HITS")
        self.assertEqual(metrics.ndcg_at_k, 0.0)
        self.assertEqual(metrics.mrr, 0.0)

    def test_tier_entropy_distinguishes_diverse_vs_uniform_tiers(self) -> None:
        diverse = _build_positions([("t1", "championship"), ("t2", "resort"), ("t3", "executive")])
        uniform = _build_positions([("t1", "championship"), ("t2", "championship"), ("t3", "championship")])
        m_div, _ = self.ledger.record_bucket_eval("d", "c", diverse, 0, ["t1"], 1, "h1", persist=False)
        m_uni, _ = self.ledger.record_bucket_eval("u", "c", uniform, 0, ["t1"], 1, "h1", persist=False)
        self.assertGreater(m_div.tier_entropy, m_uni.tier_entropy)
        self.assertEqual(m_uni.tier_entropy, 0.0)

    def test_ledger_entries_persist_to_sqlite_wal(self) -> None:
        positions = _build_positions([("t1", "championship"), ("t2", "resort")])
        _, seq = self.ledger.record_bucket_eval(
            sheet_id="sheet-wal",
            course_id="pebble_ridge_links",
            positions=positions,
            closed_count=1,
            relevant_ids=["t1"],
            epoch_num=4,
            config_hash="hash_ep4",
        )
        self.assertIsNotNone(seq)
        entries = self.ledger.recent_entries(limit=5)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].epoch_num, 4)
        self.assertEqual(entries[0].config_hash, "hash_ep4")


if __name__ == "__main__":
    unittest.main()
