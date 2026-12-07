from __future__ import annotations

import json
import math
import time

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore
from golf_tee_rank.golf_rerank_ledger.contracts import TeeBucketMetrics, TeeLedgerEntry
from golf_tee_rank.par_tier_spread.contracts import SpreadTeePosition


class TeeEvalMetricsEngine:
    """Bucketed NDCG/MRR/entropy evaluator with zero-open/empty-label guards and WAL ledger."""

    @staticmethod
    def tier_shannon_entropy(positions: list[SpreadTeePosition]) -> float:
        if not positions:
            return 0.0
        freq: dict[str, int] = {}
        for pos in positions:
            tier = pos.candidate.tee_eval.scored.slot.par_tier
            freq[tier] = freq.get(tier, 0) + 1
        n = len(positions)
        ent = 0.0
        for count in freq.values():
            p = count / n
            ent -= p * math.log2(p)
        return round(ent, 6)

    @staticmethod
    def score_ranking_bucket(
        ordered_ids: list[str],
        relevant_ids: set[str],
        top_k: int,
    ) -> tuple[float, float, str, int]:
        if not ordered_ids:
            return 0.0, 0.0, "NO_OPEN_TEES", 1
        if not relevant_ids:
            return 0.0, 0.0, "EMPTY_RELEVANT_SET", 1

        k_slice = ordered_ids[: max(1, top_k)]
        dcg = 0.0
        first_rank = 0
        for idx, tid in enumerate(k_slice):
            if tid in relevant_ids:
                dcg += 1.0 / math.log2(idx + 2)
                if first_rank == 0:
                    first_rank = idx + 1
        ideal_len = min(len(relevant_ids), len(k_slice))
        idcg = sum(1.0 / math.log2(i + 2) for i in range(ideal_len))
        if idcg <= 0.0:
            return 0.0, 0.0, "EMPTY_RELEVANT_SET", 1
        ndcg = round(dcg / idcg, 6)
        mrr = round(1.0 / first_rank, 6) if first_rank > 0 else 0.0
        status = "OK" if first_rank > 0 else "ZERO_RELEVANT_HITS"
        return ndcg, mrr, status, 0

    def evaluate_sheet(
        self,
        sheet_id: str,
        positions: list[SpreadTeePosition],
        closed_count: int,
        relevant_ids: set[str],
        epoch_num: int,
        config_hash: str,
        top_k: int = 8,
    ) -> TeeBucketMetrics:
        ordered_ids = [p.candidate.tee_eval.scored.slot.tee_id for p in positions]
        ood_count = sum(1 for p in positions if p.candidate.tee_eval.scored.ood_blocked)
        ndcg, mrr, status, empty_cnt = self.score_ranking_bucket(ordered_ids, relevant_ids, top_k=top_k)
        entropy = self.tier_shannon_entropy(positions)
        return TeeBucketMetrics(
            sheet_id=sheet_id,
            bucket_status=status,
            ndcg_at_k=ndcg,
            mrr=mrr,
            tier_entropy=entropy,
            open_count=len(positions),
            closed_count=closed_count,
            ood_blocked_count=ood_count,
            empty_bucket_count=empty_cnt,
            epoch_num=epoch_num,
            config_hash=config_hash,
            ordered_tee_ids=ordered_ids,
        )

    @staticmethod
    def insert_ledger(
        vault: TeeVaultStore,
        course_id: str,
        metrics: TeeBucketMetrics,
        now_ts: int | None = None,
    ) -> int:
        ts = int(time.time()) if now_ts is None else int(now_ts)
        summary = {
            "ndcg_at_k": metrics.ndcg_at_k,
            "mrr": metrics.mrr,
            "tier_entropy": metrics.tier_entropy,
            "open_count": metrics.open_count,
            "closed_count": metrics.closed_count,
            "ood_blocked_count": metrics.ood_blocked_count,
            "empty_bucket_count": metrics.empty_bucket_count,
        }
        conn = vault.open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                """
                INSERT INTO tee_rerank_ledger_rows (
                    sheet_id, course_id, epoch_num, config_hash,
                    bucket_status, summary_json, ordered_tees_json, recorded_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    metrics.sheet_id,
                    course_id,
                    metrics.epoch_num,
                    metrics.config_hash,
                    metrics.bucket_status,
                    json.dumps(summary, sort_keys=True),
                    json.dumps(metrics.ordered_tee_ids),
                    ts,
                ),
            )
            conn.execute("COMMIT;")
            return int(cur.lastrowid or 0)
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

    @staticmethod
    def query_ledger(vault: TeeVaultStore, limit: int = 20) -> list[TeeLedgerEntry]:
        conn = vault.open_conn()
        try:
            rows = conn.execute(
                """
                SELECT ledger_seq, sheet_id, course_id, epoch_num, config_hash,
                       bucket_status, summary_json, ordered_tees_json, recorded_ts
                FROM tee_rerank_ledger_rows
                ORDER BY ledger_seq DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        finally:
            conn.close()
        return [
            TeeLedgerEntry(
                ledger_seq=int(r["ledger_seq"]),
                sheet_id=str(r["sheet_id"]),
                course_id=str(r["course_id"]),
                epoch_num=int(r["epoch_num"]),
                config_hash=str(r["config_hash"]),
                bucket_status=str(r["bucket_status"]),
                summary=json.loads(r["summary_json"]),
                ordered_tees=json.loads(r["ordered_tees_json"]),
                recorded_ts=int(r["recorded_ts"]),
            )
            for r in rows
        ]
