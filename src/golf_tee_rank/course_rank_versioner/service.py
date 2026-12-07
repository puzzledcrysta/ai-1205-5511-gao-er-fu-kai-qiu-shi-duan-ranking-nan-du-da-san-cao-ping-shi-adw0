from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore, load_json_dict
from golf_tee_rank.course_rank_versioner.contracts import CourseEpochSpec, EpochRecordMeta
from golf_tee_rank.course_rank_versioner.epoch_registry import CourseEpochRegistry


class CourseRankVersionerService:
    """Public service managing course ranking epochs and downstream cache invalidation hooks."""

    def __init__(self, vault: TeeVaultStore, snapshot_file: Path | str) -> None:
        self._registry = CourseEpochRegistry(vault=vault, snapshot_file=snapshot_file)
        self._cache_hooks: list[Callable[[str], None]] = []

    def attach_invalidation_hook(self, hook: Callable[[str], None]) -> None:
        self._cache_hooks.append(hook)

    def _broadcast_invalidation(self, config_hash: str) -> None:
        for hook in self._cache_hooks:
            hook(config_hash)

    def seed_from_json(self, config_path: Path | str) -> CourseEpochSpec:
        raw = load_json_dict(config_path)
        spec = self._registry.ensure_seeded(raw, author_tag="defaults_json")
        self._broadcast_invalidation(spec.config_hash)
        return spec

    def seed_from_dict(self, raw_defaults: dict[str, Any]) -> CourseEpochSpec:
        spec = self._registry.ensure_seeded(raw_defaults, author_tag="inline_dict")
        self._broadcast_invalidation(spec.config_hash)
        return spec

    def rollout_epoch(
        self,
        course_id: str,
        patch: dict[str, Any],
        expected_epoch: int,
        author_tag: str = "rollout",
        now_ts: int | None = None,
    ) -> CourseEpochSpec:
        spec = self._registry.commit_epoch(
            course_id=course_id,
            patch=patch,
            expected_epoch=expected_epoch,
            author_tag=author_tag,
            now_ts=now_ts,
        )
        self._broadcast_invalidation(spec.config_hash)
        return spec

    def revert_epoch(
        self,
        course_id: str,
        target_epoch: int,
        expected_active_epoch: int,
    ) -> CourseEpochSpec:
        spec = self._registry.switch_active_epoch(
            course_id=course_id,
            target_epoch=target_epoch,
            expected_active_epoch=expected_active_epoch,
        )
        self._broadcast_invalidation(spec.config_hash)
        return spec

    def active_epoch(self, course_id: str = "pebble_ridge_links") -> CourseEpochSpec:
        return self._registry.read_active_epoch(course_id)

    def epoch_history(self, course_id: str = "pebble_ridge_links") -> list[EpochRecordMeta]:
        return self._registry.list_epochs(course_id)
