from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from golf_tee_rank.core.tee_sqlite_vault import (
    CorruptTeeSlotFault,
    TeeVaultStore,
    VersionConflictFault,
    sha256_canonical,
    write_json_atomic,
)
from golf_tee_rank.course_rank_versioner.contracts import (
    CourseEpochSpec,
    DewDecayParams,
    EpochRecordMeta,
    GreenRuleParams,
    ParSpreadParams,
    TeeQuotaParams,
)


class CourseEpochRegistry:
    """Optimistic-locked SQLite WAL epoch registry for golf tee ranking rules."""

    def __init__(self, vault: TeeVaultStore, snapshot_file: Path | str) -> None:
        self.vault = vault
        self.snapshot_file = Path(snapshot_file)

    @staticmethod
    def validate_and_normalize(raw: dict[str, Any], course_id: str, epoch_num: int) -> dict[str, Any]:
        weights_obj = raw.get("utility_weights")
        if not isinstance(weights_obj, dict) or not weights_obj:
            raise CorruptTeeSlotFault("utility_weights must be a non-empty dictionary")
        temp = float(raw.get("softmax_temperature", 1.3))
        if temp <= 0.0:
            raise CorruptTeeSlotFault("softmax_temperature must be > 0")
        radius_limit = float(raw.get("ood_radius_limit", 4.5))
        if radius_limit <= 0.0:
            raise CorruptTeeSlotFault("ood_radius_limit must be > 0")
        return {
            "course_id": course_id,
            "epoch_num": epoch_num,
            "utility_weights": {str(k): float(v) for k, v in sorted(weights_obj.items())},
            "softmax_temperature": temp,
            "ood_radius_limit": radius_limit,
            "confidence_floor": min(0.95, max(0.01, float(raw.get("confidence_floor", 0.12)))),
            "dew_decay": DewDecayParams.parse(dict(raw.get("dew_decay", {}))).as_dict(),
            "green_rules": GreenRuleParams.parse(dict(raw.get("green_rules", {}))).as_dict(),
            "par_spread": ParSpreadParams.parse(dict(raw.get("par_spread", {}))).as_dict(),
            "tee_quotas": TeeQuotaParams.parse(dict(raw.get("tee_quotas", {}))).as_dict(),
        }

    @staticmethod
    def hydrate_spec(doc: dict[str, Any], config_hash: str) -> CourseEpochSpec:
        return CourseEpochSpec(
            course_id=str(doc["course_id"]),
            epoch_num=int(doc["epoch_num"]),
            config_hash=config_hash,
            utility_weights={str(k): float(v) for k, v in doc["utility_weights"].items()},
            softmax_temperature=float(doc["softmax_temperature"]),
            ood_radius_limit=float(doc["ood_radius_limit"]),
            confidence_floor=float(doc["confidence_floor"]),
            dew_decay=DewDecayParams.parse(doc["dew_decay"]),
            green_rules=GreenRuleParams.parse(doc["green_rules"]),
            par_spread=ParSpreadParams.parse(doc["par_spread"]),
            tee_quotas=TeeQuotaParams.parse(doc["tee_quotas"]),
        )

    def ensure_seeded(self, defaults: dict[str, Any], author_tag: str = "seed_boot") -> CourseEpochSpec:
        cid = str(defaults.get("course_id", "pebble_ridge_links"))
        conn = self.vault.open_conn()
        try:
            row = conn.execute(
                "SELECT spec_json, config_hash FROM tee_config_epochs WHERE course_id = ? AND active_flag = 1",
                (cid,),
            ).fetchone()
            if row is not None:
                return self.hydrate_spec(json.loads(row["spec_json"]), str(row["config_hash"]))
        finally:
            conn.close()
        return self.commit_epoch(cid, defaults, expected_epoch=0, author_tag=author_tag)

    def commit_epoch(
        self,
        course_id: str,
        patch: dict[str, Any],
        expected_epoch: int,
        author_tag: str = "ops_rollout",
        now_ts: int | None = None,
    ) -> CourseEpochSpec:
        ts_val = int(time.time()) if now_ts is None else int(now_ts)
        conn = self.vault.open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            latest = conn.execute(
                "SELECT epoch_num, spec_json FROM tee_config_epochs WHERE course_id = ? ORDER BY epoch_num DESC LIMIT 1",
                (course_id,),
            ).fetchone()
            cur_epoch = int(latest["epoch_num"]) if latest is not None else 0
            if cur_epoch != expected_epoch:
                raise VersionConflictFault(
                    f"Optimistic epoch lock failed for {course_id}: expected {expected_epoch}, actual {cur_epoch}"
                )
            base = json.loads(latest["spec_json"]) if latest is not None else {}
            combined = dict(base)
            combined.update(patch)
            next_epoch = cur_epoch + 1
            norm_doc = self.validate_and_normalize(combined, course_id=course_id, epoch_num=next_epoch)
            cfg_hash = sha256_canonical(norm_doc)
            conn.execute("UPDATE tee_config_epochs SET active_flag = 0 WHERE course_id = ?", (course_id,))
            conn.execute(
                """
                INSERT INTO tee_config_epochs (
                    course_id, epoch_num, config_hash, spec_json, author_tag, active_flag, recorded_ts
                ) VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (course_id, next_epoch, cfg_hash, json.dumps(norm_doc, sort_keys=True), author_tag, ts_val),
            )
            conn.execute("COMMIT;")
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        spec = self.hydrate_spec(norm_doc, cfg_hash)
        write_json_atomic(self.snapshot_file, {"config_hash": cfg_hash, **spec.serialize()})
        return spec

    def switch_active_epoch(self, course_id: str, target_epoch: int, expected_active_epoch: int) -> CourseEpochSpec:
        conn = self.vault.open_conn()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                "SELECT epoch_num FROM tee_config_epochs WHERE course_id = ? AND active_flag = 1",
                (course_id,),
            ).fetchone()
            cur_num = int(cur["epoch_num"]) if cur is not None else 0
            if cur_num != expected_active_epoch:
                raise VersionConflictFault(
                    f"Active epoch mismatch: expected {expected_active_epoch}, found {cur_num}"
                )
            tgt = conn.execute(
                "SELECT spec_json, config_hash FROM tee_config_epochs WHERE course_id = ? AND epoch_num = ?",
                (course_id, target_epoch),
            ).fetchone()
            if tgt is None:
                raise CorruptTeeSlotFault(f"Target epoch {target_epoch} not found for {course_id}")
            conn.execute("UPDATE tee_config_epochs SET active_flag = 0 WHERE course_id = ?", (course_id,))
            conn.execute(
                "UPDATE tee_config_epochs SET active_flag = 1 WHERE course_id = ? AND epoch_num = ?",
                (course_id, target_epoch),
            )
            conn.execute("COMMIT;")
            doc = json.loads(tgt["spec_json"])
            cfg_hash = str(tgt["config_hash"])
        except Exception:
            conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        spec = self.hydrate_spec(doc, cfg_hash)
        write_json_atomic(self.snapshot_file, {"config_hash": cfg_hash, **spec.serialize()})
        return spec

    def read_active_epoch(self, course_id: str) -> CourseEpochSpec:
        conn = self.vault.open_conn()
        try:
            row = conn.execute(
                "SELECT spec_json, config_hash FROM tee_config_epochs WHERE course_id = ? AND active_flag = 1",
                (course_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise CorruptTeeSlotFault(f"No active epoch for {course_id}")
        return self.hydrate_spec(json.loads(row["spec_json"]), str(row["config_hash"]))

    def list_epochs(self, course_id: str) -> list[EpochRecordMeta]:
        conn = self.vault.open_conn()
        try:
            rows = conn.execute(
                """
                SELECT course_id, epoch_num, config_hash, author_tag, active_flag, recorded_ts
                FROM tee_config_epochs
                WHERE course_id = ?
                ORDER BY epoch_num ASC
                """,
                (course_id,),
            ).fetchall()
        finally:
            conn.close()
        return [
            EpochRecordMeta(
                course_id=str(r["course_id"]),
                epoch_num=int(r["epoch_num"]),
                config_hash=str(r["config_hash"]),
                author_tag=str(r["author_tag"]),
                active=bool(r["active_flag"]),
                recorded_ts=int(r["recorded_ts"]),
            )
            for r in rows
        ]
