from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class TeeBucketMetrics:
    sheet_id: str
    bucket_status: str
    ndcg_at_k: float
    mrr: float
    tier_entropy: float
    open_count: int
    closed_count: int
    ood_blocked_count: int
    empty_bucket_count: int
    epoch_num: int
    config_hash: str
    ordered_tee_ids: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TeeLedgerEntry:
    ledger_seq: int
    sheet_id: str
    course_id: str
    epoch_num: int
    config_hash: str
    bucket_status: str
    summary: dict[str, object]
    ordered_tees: list[str]
    recorded_ts: int
