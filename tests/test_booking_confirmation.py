"""booking_confirmation 子系统测试。

覆盖任务要求的五组不变量：
1. 开球重排入口办好订场确认，实际余位参与难度打散与排序；
2. 四人组留位裁定结合“距开球时长”与“整组是否有别的时段”；
3. 并发确认不同订场，同一时段绝不超卖；
4. 同订场重试幂等，不重复确认 / 占位；
5. 突发霜冻后已确认订场退出原时段，账本可查原安排与当前去向。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from golf_tee_rank import GolfTeeCoordinator, locate_samples_folder
from golf_tee_rank.booking_confirmation import (
    BookingConfirmationService,
    GroupHoldArbiter,
    GroupHoldPolicy,
    GroupHoldRequest,
    SlotOversellFault,
)
from golf_tee_rank.booking_confirmation.contracts import GroupHoldOption
from golf_tee_rank.core.tee_sqlite_vault import TeeVaultStore, load_json_dict
from golf_tee_rank.server import build_http_server

NOW_TS = 1733382000  # 与 sample_data/tee_sheet_pool.json 的 now_ts 对齐


def make_service(root: Path, name: str = "booking.db") -> BookingConfirmationService:
    vault = TeeVaultStore(root / name)
    return BookingConfirmationService(vault)


class TestGroupHoldArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self.arbiter = GroupHoldArbiter()

    def decide(self, **overrides):
        option = GroupHoldOption(
            tee_id=overrides.get("tee_id", "tee_g"),
            tee_ts=overrides.get("tee_ts", NOW_TS + 2 * 3600),
            remaining_spots=overrides.get("remaining_spots", 2),
            arbiter_score=overrides.get("arbiter_score", 0.0),
        )
        return self.arbiter.decide_option(
            option,
            now_ts=overrides.get("now_ts", NOW_TS),
            party_size=overrides.get("party_size", 4),
            has_alternative=overrides.get("has_alternative", False),
            policy=overrides.get("policy"),
        )

    def test_full_remaining_confirms_whole_group_without_hold(self) -> None:
        d = self.decide(remaining_spots=4)
        self.assertEqual(d.action, "confirm_full")
        self.assertEqual(d.reason_code, "full_spots_available")
        self.assertEqual(d.hold_spots, 0)

    def test_deficient_slot_without_alternative_and_enough_lead_holds_all_spots(self) -> None:
        d = self.decide(remaining_spots=2, tee_ts=NOW_TS + 180 * 60)
        self.assertEqual(d.action, "hold")
        self.assertEqual(d.reason_code, "group_waiting_for_spots")
        self.assertEqual(d.hold_spots, 2)
        self.assertEqual(d.party_size - d.remaining_spots, 2)  # 还缺 2 个余位凑齐四人
        self.assertAlmostEqual(d.lead_minutes, 180.0)
        self.assertFalse(d.has_alternative)

    def test_existing_alternative_slot_releases_spots_to_singles(self) -> None:
        d = self.decide(remaining_spots=3, has_alternative=True)
        self.assertEqual(d.action, "release")
        self.assertEqual(d.reason_code, "alternative_slot_available")
        self.assertEqual(d.hold_spots, 0)

    def test_too_close_to_tee_releases_even_without_alternative(self) -> None:
        d = self.decide(remaining_spots=2, tee_ts=NOW_TS + 15 * 60)
        self.assertEqual(d.action, "release")
        self.assertEqual(d.reason_code, "tee_too_soon_to_gather")

    def test_past_tee_time_always_releases(self) -> None:
        d = self.decide(remaining_spots=4, tee_ts=NOW_TS - 60)
        self.assertEqual(d.action, "release")
        self.assertEqual(d.reason_code, "past_tee_time")

    def test_zero_remaining_is_not_holdable(self) -> None:
        d = self.decide(remaining_spots=0, tee_ts=NOW_TS + 3 * 3600)
        self.assertEqual(d.action, "release")
        self.assertEqual(d.reason_code, "no_remaining_spots")

    def test_lead_boundary_equal_min_threshold_still_holds(self) -> None:
        policy = GroupHoldPolicy(min_lead_minutes=60.0)
        d = self.decide(remaining_spots=1, tee_ts=NOW_TS + 60 * 60, policy=policy)
        self.assertEqual(d.action, "hold")

    def test_custom_policy_threshold_changes_decision(self) -> None:
        policy = GroupHoldPolicy(min_lead_minutes=120.0)
        d = self.decide(remaining_spots=2, tee_ts=NOW_TS + 90 * 60, policy=policy)
        self.assertEqual(d.action, "release")
        self.assertEqual(d.reason_code, "tee_too_soon_to_gather")

    def test_multi_option_selection_is_deterministic_and_order_independent(self) -> None:
        request_a = GroupHoldRequest.from_dict(
            {
                "group_id": "g1",
                "now_ts": NOW_TS,
                "party_size": 4,
                "options": [
                    {"tee_id": "late_big", "tee_ts": NOW_TS + 5 * 3600, "remaining_spots": 3},
                    {"tee_id": "early_small", "tee_ts": NOW_TS + 90 * 60, "remaining_spots": 1},
                    {"tee_id": "mid", "tee_ts": NOW_TS + 3 * 3600, "remaining_spots": 2},
                ],
            }
        )
        request_b = GroupHoldRequest.from_dict(
            {
                "group_id": "g1",
                "now_ts": NOW_TS,
                "party_size": 4,
                "options": list(reversed(request_a.options)),
            }
        )
        adj_a = self.arbiter.adjudicate(request_a)
        adj_b = self.arbiter.adjudicate(request_b)
        self.assertEqual(adj_a.selected_tee_ids, ("early_small",))
        self.assertEqual(adj_b.selected_tee_ids, ("early_small",))
        self.assertEqual(adj_a.summary["hold_count"], 1)
        # 未选中的 hold 候选被改写为 release 并记录选择原因。
        elsewhere = {d.tee_id: d for d in adj_a.decisions}["mid"]
        self.assertEqual(elsewhere.action, "release")
        self.assertEqual(elsewhere.reason_code, "group_hold_selected_other_slot")

    def test_arbiter_dict_entry_accepts_alias_fields(self) -> None:
        adj = self.arbiter.adjudicate_dict(
            {
                "group_id": "g-alias",
                "now": NOW_TS,
                "group_size": 4,
                "slots": [{"slot_id": "tee_alias", "tee_time": NOW_TS + 2 * 3600, "spots_left": 2}],
                "alternatives": ["tee_other"],
            }
        )
        self.assertEqual(adj.decisions[0].reason_code, "alternative_slot_available")


class TestBookingConfirmationService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.svc = make_service(self.root)
        self.svc.sync_inventory(
            [
                {"tee_id": "slot_a", "open_spots": 4, "tee_ts": NOW_TS + 2 * 3600},
                {"tee_id": "slot_b", "open_spots": 2, "tee_ts": NOW_TS + 3 * 3600},
                {"tee_id": "slot_frost", "open_spots": 4, "tee_ts": NOW_TS + 4 * 3600},
                {"tee_id": "slot_dest", "open_spots": 4, "tee_ts": NOW_TS + 6 * 3600},
                {"tee_id": "slot_safe", "open_spots": 4, "tee_ts": NOW_TS + 4 * 3600},
            ],
            now_ts=NOW_TS,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_confirm_consumes_spots_and_records_event(self) -> None:
        receipt = self.svc.confirm_booking(
            {"booking_id": "b1", "tee_id": "slot_a", "party_size": 2, "now_ts": NOW_TS}
        )
        self.assertEqual(receipt.status, "confirmed")
        self.assertFalse(receipt.replayed)
        self.assertEqual(receipt.remaining_spots_after, 2)
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_a")
        self.assertEqual((inv.baseline_spots, inv.booked_spots, inv.held_spots), (4, 2, 0))
        trail = self.svc.booking_trail("b1")
        self.assertEqual([e.event_type for e in trail], ["booking_confirmed"])
        self.assertEqual(trail[0].spots_delta, 2)

    def test_oversell_raises_and_leaves_ledger_consistent(self) -> None:
        self.svc.confirm_booking({"booking_id": "b1", "tee_id": "slot_b", "party_size": 2})
        with self.assertRaises(SlotOversellFault):
            self.svc.confirm_booking({"booking_id": "b2", "tee_id": "slot_b", "party_size": 1})
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv.booked_spots, 2)
        self.assertEqual(inv.remaining_spots, 0)
        # 失败的确认不得产生订场记录 / 确认事件。
        self.assertIsNone(self.svc.get_booking("b2"))
        self.assertEqual(self.svc.booking_trail("b2"), [])

    def test_same_booking_retry_is_idempotent(self) -> None:
        payload = {"booking_id": "b-idem", "tee_id": "slot_a", "party_size": 3, "customer_ref": "golfer-7"}
        first = self.svc.confirm_booking(payload)
        second = self.svc.confirm_booking(dict(payload))
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(second.booking_id, first.booking_id)
        self.assertEqual(second.confirmation_seq, first.confirmation_seq)
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_a")
        self.assertEqual(inv.booked_spots, 3)  # 只占位一次
        self.assertEqual(len(self.svc.booking_trail("b-idem")), 1)
        # 账本中只有一条订场记录。
        self.assertEqual(len([b for b in self.svc.list_bookings() if b.booking_id == "b-idem"]), 1)

    def test_idempotency_key_replay_even_with_different_booking_id(self) -> None:
        self.svc.confirm_booking(
            {"booking_id": "b-orig", "idempotency_key": "client-req-9", "tee_id": "slot_a", "party_size": 1}
        )
        replay = self.svc.confirm_booking(
            {"booking_id": "b-retry", "idempotency_key": "client-req-9", "tee_id": "slot_a", "party_size": 1}
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.booking_id, "b-orig")
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_a")
        self.assertEqual(inv.booked_spots, 1)

    def test_concurrent_distinct_bookings_never_oversell(self) -> None:
        # 新时段 baseline=8：16 个线程各确认 1 个不同订场，只有 8 个能成功。
        self.svc.sync_inventory([{"tee_id": "slot_conc", "open_spots": 8}], now_ts=NOW_TS)
        successes: list[str] = []
        failures: list[str] = []
        barrier = threading.Barrier(16)
        lock = threading.Lock()

        def worker(i: int) -> None:
            barrier.wait()
            try:
                self.svc.confirm_booking({"booking_id": f"conc-{i:02d}", "tee_id": "slot_conc", "party_size": 1})
                with lock:
                    successes.append(f"conc-{i:02d}")
            except SlotOversellFault:
                with lock:
                    failures.append(f"conc-{i:02d}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_conc")
        self.assertEqual(len(successes), 8)
        self.assertEqual(len(failures), 8)
        self.assertEqual(inv.booked_spots, 8)
        self.assertEqual(inv.held_spots, 0)
        self.assertEqual(inv.remaining_spots, 0)
        self.assertEqual(len(self.svc.list_bookings(course_id="pebble_ridge_links")), 8)

    def test_concurrent_same_booking_retry_occupies_once(self) -> None:
        self.svc.sync_inventory([{"tee_id": "slot_same", "open_spots": 4}], now_ts=NOW_TS)
        replayed_flags: list[bool] = []
        barrier = threading.Barrier(8)
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            receipt = self.svc.confirm_booking(
                {"booking_id": "same-b", "tee_id": "slot_same", "party_size": 2}
            )
            with lock:
                replayed_flags.append(receipt.replayed)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_same")
        self.assertEqual(inv.booked_spots, 2)
        self.assertEqual(sum(1 for flag in replayed_flags if not flag), 1)
        self.assertEqual(sum(1 for flag in replayed_flags if flag), 7)

    def test_group_hold_persists_and_retry_does_not_double_hold(self) -> None:
        payload = {
            "group_id": "group-four",
            "party_size": 4,
            "now_ts": NOW_TS,
            "options": [{"tee_id": "slot_b", "tee_ts": NOW_TS + 3 * 3600, "remaining_spots": 2}],
            "alternative_tee_ids": [],
        }
        result = self.svc.adjudicate_group_hold(payload)
        self.assertEqual(result.adjudication.selected_tee_ids, ("slot_b",))
        self.assertEqual(len(result.holds), 1)
        hold = result.holds[0]
        self.assertEqual(hold.status, "active")
        self.assertEqual(hold.hold_spots, 2)
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv.held_spots, 2)
        self.assertEqual(inv.remaining_spots, 0)

        # 同请求重试（携带相同 hold_id）：回放，不重复冻结。
        retry = self.svc.adjudicate_group_hold({**payload, "hold_id": hold.hold_id})
        self.assertTrue(retry.replayed)
        self.assertEqual(len(self.svc.list_holds(status="active")), 1)
        inv2 = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv2.held_spots, 2)
        events = self.svc.ledger_events(event_type="group_hold_created")
        self.assertEqual(len(events), 1)

    def test_group_hold_with_alternative_does_not_create_hold(self) -> None:
        result = self.svc.adjudicate_group_hold(
            {
                "group_id": "group-alt",
                "now_ts": NOW_TS,
                "options": [{"tee_id": "slot_b", "tee_ts": NOW_TS + 3 * 3600, "remaining_spots": 2}],
                "alternative_tee_ids": ["slot_dest"],
            }
        )
        self.assertEqual(result.adjudication.selected, ())
        self.assertEqual(result.holds, ())
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv.held_spots, 0)

    def test_release_hold_returns_spots_and_is_idempotent(self) -> None:
        result = self.svc.adjudicate_group_hold(
            {
                "group_id": "group-rel",
                "now_ts": NOW_TS,
                "options": [{"tee_id": "slot_b", "tee_ts": NOW_TS + 3 * 3600, "remaining_spots": 2}],
            }
        )
        hold_id = result.holds[0].hold_id
        released, replayed = self.svc.store.release_hold(hold_id=hold_id, now_ts=NOW_TS + 600)
        self.assertFalse(replayed)
        self.assertEqual(released.status, "released")
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv.held_spots, 0)
        self.assertEqual(inv.remaining_spots, 2)
        # 重复释放幂等。
        again, replayed2 = self.svc.store.release_hold(hold_id=hold_id, now_ts=NOW_TS + 700)
        self.assertTrue(replayed2)
        self.assertEqual(again.status, "released")
        inv2 = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv2.held_spots, 0)

    def test_expired_holds_are_reclaimed(self) -> None:
        self.svc.adjudicate_group_hold(
            {
                "group_id": "group-ttl",
                "now_ts": NOW_TS,
                "policy": {"hold_ttl_minutes": 30},
                "options": [{"tee_id": "slot_b", "tee_ts": NOW_TS + 3 * 3600, "remaining_spots": 2}],
            }
        )
        expired = self.svc.expire_holds(now_ts=NOW_TS + 31 * 60)
        self.assertEqual(len(expired), 1)
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_b")
        self.assertEqual(inv.held_spots, 0)

    def test_convert_hold_to_booking_migrates_held_to_booked_idempotently(self) -> None:
        # 4 个余位的时段已有 2 个确认订场，剩余 2 个被四人组留位冻结。
        self.svc.sync_inventory([{"tee_id": "slot_conv", "open_spots": 4}], now_ts=NOW_TS)
        self.svc.confirm_booking({"booking_id": "conv-pre", "tee_id": "slot_conv", "party_size": 2})
        hold_result = self.svc.adjudicate_group_hold(
            {
                "group_id": "group-conv",
                "now_ts": NOW_TS,
                "options": [{"tee_id": "slot_conv", "tee_ts": NOW_TS + 2 * 3600, "remaining_spots": 2}],
            }
        )
        hold_id = hold_result.holds[0].hold_id
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_conv")
        self.assertEqual((inv.booked_spots, inv.held_spots, inv.remaining_spots), (2, 2, 0))

        receipt = self.svc.convert_group_hold(hold_id, booking_id="conv-b1", party_size=2, now_ts=NOW_TS + 600)
        self.assertEqual(receipt.booking_id, "conv-b1")
        self.assertEqual(receipt.status, "confirmed")
        inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_conv")
        self.assertEqual((inv.booked_spots, inv.held_spots, inv.remaining_spots), (4, 0, 0))
        hold = self.svc.store.get_hold(hold_id)
        self.assertEqual(hold.status, "converted")
        trail_types = [e.event_type for e in self.svc.booking_trail("conv-b1")]
        self.assertIn("group_hold_converted", trail_types)
        self.assertIn("booking_confirmed", trail_types)

        # 重试转换：同一 booking_id 回放，库存不再变化。
        replay = self.svc.convert_group_hold(hold_id, booking_id="conv-b1", party_size=2, now_ts=NOW_TS + 700)
        self.assertTrue(replay.replayed)
        inv2 = self.svc.store.get_inventory("pebble_ridge_links", "slot_conv")
        self.assertEqual((inv2.booked_spots, inv2.held_spots), (4, 0))
        self.assertEqual(len(self.svc.booking_trail("conv-b1")), 2)

    def test_frost_disruption_exits_original_and_records_destination(self) -> None:
        self.svc.confirm_booking({"booking_id": "f-b1", "tee_id": "slot_frost", "party_size": 2})
        self.svc.confirm_booking({"booking_id": "f-b2", "tee_id": "slot_frost", "party_size": 1})
        self.svc.confirm_booking({"booking_id": "f-safe", "tee_id": "slot_safe", "party_size": 4})

        result = self.svc.disrupt_frost(
            {
                "frost_event_id": "frost-evt-001",
                "now_ts": NOW_TS + 3600,
                "affected_tee_ids": ["slot_frost"],
                "reassignments": [{"booking_id": "f-b1", "target_tee_id": "slot_dest"}],
            }
        )
        self.assertFalse(result.replayed)
        self.assertEqual(result.affected_count, 2)
        self.assertEqual(result.rebooked_count, 1)
        by_id = {d.booking_id: d for d in result.dispositions}

        moved = by_id["f-b1"]
        self.assertEqual(moved.original_tee_id, "slot_frost")
        self.assertEqual(moved.current_tee_id, "slot_dest")
        self.assertEqual(moved.status, "rebooked")
        self.assertEqual([e.event_type for e in moved.events],
                         ["booking_confirmed", "frost_booking_exit", "booking_rebooked"])
        self.assertEqual(moved.events[1].original_tee_id, "slot_frost")
        self.assertEqual(moved.events[2].destination_tee_id, "slot_dest")

        unassigned = by_id["f-b2"]
        self.assertEqual(unassigned.original_tee_id, "slot_frost")
        self.assertEqual(unassigned.current_tee_id, "")
        self.assertEqual(unassigned.status, "exited")
        self.assertEqual([e.event_type for e in unassigned.events],
                         ["booking_confirmed", "frost_booking_exit"])

        # 原时段占用全部释放；目标时段承接改派；无关时段不受影响。
        frost_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_frost")
        dest_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_dest")
        safe_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_safe")
        self.assertEqual(frost_inv.booked_spots, 0)
        self.assertEqual(frost_inv.remaining_spots, 4)
        self.assertEqual(dest_inv.booked_spots, 2)
        self.assertEqual(dest_inv.remaining_spots, 2)
        self.assertEqual(safe_inv.booked_spots, 4)

        # 订场记录本身同时保留原安排与当前去向。
        b1 = self.svc.get_booking("f-b1")
        self.assertEqual(b1.original_tee_id, "slot_frost")
        self.assertEqual(b1.current_tee_id, "slot_dest")
        self.assertEqual(b1.status, "rebooked")
        b2 = self.svc.get_booking("f-b2")
        self.assertEqual(b2.status, "exited")
        self.assertEqual(b2.current_tee_id, "")

        # 只读汇总视图可查到原安排与当前去向。
        origins = {row["booking_id"]: row for row in self.svc.booking_origins_and_destinations()}
        self.assertEqual(origins["f-b1"]["original_tee_id"], "slot_frost")
        self.assertEqual(origins["f-b1"]["current_destination"], "slot_dest")
        self.assertEqual(origins["f-b2"]["current_destination"], "unassigned")

    def test_frost_event_retry_is_idempotent(self) -> None:
        self.svc.confirm_booking({"booking_id": "f-b1", "tee_id": "slot_frost", "party_size": 2})
        payload = {
            "frost_event_id": "frost-retry-1",
            "affected_tee_ids": ["slot_frost"],
            "reassignments": [{"booking_id": "f-b1", "target_tee_id": "slot_dest"}],
        }
        first = self.svc.disrupt_frost(payload)
        second = self.svc.disrupt_frost(dict(payload))
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(second.affected_count, 1)
        frost_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_frost")
        dest_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_dest")
        self.assertEqual(frost_inv.booked_spots, 0)
        self.assertEqual(dest_inv.booked_spots, 2)  # 改派只发生一次
        exit_events = self.svc.ledger_events(event_type="frost_booking_exit", frost_event_id="frost-retry-1")
        self.assertEqual(len(exit_events), 1)
        rebook_events = self.svc.ledger_events(event_type="booking_rebooked", frost_event_id="frost-retry-1")
        self.assertEqual(len(rebook_events), 1)
        # 查询接口可重建同一事件。
        rebuilt = self.svc.get_frost_disruption("frost-retry-1")
        self.assertTrue(rebuilt.replayed)
        self.assertEqual(rebuilt.dispositions[0].current_tee_id, "slot_dest")

    def test_frost_rebooking_oversell_rolls_back_entire_event(self) -> None:
        # 目标时段只有 1 个余位，而改派需要 2 个。
        self.svc.sync_inventory([{"tee_id": "slot_tiny_dest", "open_spots": 1}], now_ts=NOW_TS)
        self.svc.confirm_booking({"booking_id": "f-big", "tee_id": "slot_frost", "party_size": 2})
        with self.assertRaises(SlotOversellFault):
            self.svc.disrupt_frost(
                {
                    "frost_event_id": "frost-rollback",
                    "affected_tee_ids": ["slot_frost"],
                    "reassignments": [{"booking_id": "f-big", "target_tee_id": "slot_tiny_dest"}],
                }
            )
        # 事务回滚：原订场仍是 confirmed，原时段占用未释放，也没有霜冻事件落账。
        booking = self.svc.get_booking("f-big")
        self.assertEqual(booking.status, "confirmed")
        frost_inv = self.svc.store.get_inventory("pebble_ridge_links", "slot_frost")
        self.assertEqual(frost_inv.booked_spots, 2)
        self.assertIsNone(self.svc.get_frost_disruption("frost-rollback"))
        self.assertEqual(self.svc.ledger_events(frost_event_id="frost-rollback"), [])


class TestRerankEntryBookingIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.coord = GolfTeeCoordinator(
            sqlite_path=self.root / "coord.db",
            snapshot_path=self.root / "coord_epoch.json",
        )
        self.sheet = load_json_dict(locate_samples_folder() / "tee_sheet_pool.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_confirmed_booking_makes_actual_remaining_drive_rerank(self) -> None:
        # tee_01 基线 4 余位，提前确认整组 4 人 -> 实际余位 0。
        receipt = self.coord.confirm_booking(
            {"booking_id": "int-b1", "tee_id": "tee_01", "party_size": 4}
        )
        self.assertEqual(receipt.remaining_spots_after, 0)
        out = self.coord.run_fixture("tee_sheet_pool.json")
        closed = {item["tee_id"]: item for item in out["closed_tees"]}
        self.assertIn("tee_01", closed)
        self.assertEqual(closed["tee_01"]["closed_reason"], "no_open_spots")
        self.assertEqual(closed["tee_01"]["remaining_spots"], 0)
        ranked_ids = {item["tee_id"] for item in out["ranked_tees"]}
        self.assertNotIn("tee_01", ranked_ids)
        # 排序结果携带实际余位字段。
        for item in out["ranked_tees"]:
            self.assertIn("remaining_spots", item)
        avail = {item["tee_id"]: item for item in out["availability"]}
        self.assertEqual(avail["tee_01"]["booked_spots"], 4)
        self.assertEqual(avail["tee_01"]["remaining_spots"], 0)
        # 未发生订场的时段余位与样表一致，原有 48 条行为不受影响。
        self.assertEqual(avail["tee_03"]["remaining_spots"], 4)

    def test_rerank_payload_processes_embedded_booking_and_group_hold(self) -> None:
        payload = json.loads(json.dumps(self.sheet))
        # tee_02 有 3 余位：随重排入口确认 3 个槽位 -> 占满。
        payload["bookings"] = [
            {"booking_id": "embed-b1", "tee_id": "tee_02", "party_size": 3}
        ]
        # 四人组留位：未显式给 options，入口用实际余位自动构造候选。
        payload["group_hold"] = {"group_id": "embed-group", "party_size": 4}
        out = self.coord.rerank_tee_sheet(payload)

        receipts = {r["booking_id"]: r for r in out["booking_confirmations"]}
        self.assertIn("embed-b1", receipts)
        self.assertFalse(receipts["embed-b1"]["replayed"])
        closed = {item["tee_id"]: item for item in out["closed_tees"]}
        self.assertEqual(closed["tee_02"]["closed_reason"], "no_open_spots")

        hold_results = out["group_hold_results"]
        self.assertEqual(len(hold_results), 1)
        selected = hold_results[0]["selected_tee_ids"]
        # 确定性选择：所有正余位 deficient 候选中开球最早的 tee_09（2 余位）。
        self.assertEqual(selected, ["tee_09"])
        self.assertIn("tee_09", closed)
        self.assertEqual(closed["tee_09"]["closed_reason"], "group_hold_reserved")
        self.assertEqual(closed["tee_09"]["hold_spots"], 2)
        avail = {item["tee_id"]: item for item in out["availability"]}
        self.assertEqual(avail["tee_09"]["held_spots"], 2)
        self.assertEqual(avail["tee_09"]["remaining_spots"], 0)

        # 幂等：同一 payload 再跑一次，嵌入订场全部回放、留位不重复冻结。
        out2 = self.coord.rerank_tee_sheet(json.loads(json.dumps(payload)))
        self.assertTrue(all(r["replayed"] for r in out2["booking_confirmations"]))
        holds = self.coord.booking.list_holds(status="active")
        self.assertEqual(len(holds), 1)
        self.assertEqual(self.coord.booking.store.get_inventory(
            "pebble_ridge_links", "tee_09").held_spots, 2)

    def test_plain_fixture_rerank_shape_unchanged_with_availability(self) -> None:
        out = self.coord.run_fixture("tee_sheet_pool.json")
        self.assertTrue(out["quota_conservation_ok"])
        self.assertEqual(out["bucket_metrics"]["bucket_status"], "OK")
        self.assertTrue(out["actual_remaining_applied"])
        self.assertEqual(len(out["availability"]), 9)
        self.assertEqual(out["booking_confirmations"], [])
        self.assertEqual(out["group_hold_results"], [])


class TestBookingHttpApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.srv = build_http_server(
            bind="127.0.0.1",
            port=0,
            db_path=self.root / "http_booking.db",
            snapshot_path=self.root / "http_booking_epoch.json",
        )
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def req(self, method: str, path: str, payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_routes_registered(self) -> None:
        code, routes = self.req("GET", "/routes")
        self.assertEqual(code, 200)
        paths = {r["path"] for r in routes["routes"]}
        for path in (
            "/api/v1/booking/confirm",
            "/api/v1/booking/group-hold",
            "/api/v1/booking/hold/release",
            "/api/v1/booking/hold/convert",
            "/api/v1/booking/frost-disruption",
            "/api/v1/booking/ledger",
            "/api/v1/booking/trail",
            "/api/v1/booking/inventory",
        ):
            self.assertIn(path, paths)

    def test_http_confirm_idempotent_group_hold_frost_and_trail(self) -> None:
        code, first = self.req(
            "POST",
            "/api/v1/booking/confirm",
            {"booking_id": "http-b1", "tee_id": "http-slot", "party_size": 2, "open_spots": 4},
        )
        self.assertEqual(code, 200, first)
        self.assertFalse(first["replayed"])
        self.assertEqual(first["remaining_spots_after"], 2)
        code, replay = self.req(
            "POST",
            "/api/v1/booking/confirm",
            {"booking_id": "http-b1", "tee_id": "http-slot", "party_size": 2, "open_spots": 4},
        )
        self.assertEqual(code, 200)
        self.assertTrue(replay["replayed"])

        code, hold = self.req(
            "POST",
            "/api/v1/booking/group-hold",
            {
                "group_id": "http-group",
                "party_size": 4,
                "now_ts": NOW_TS,
                "options": [{"tee_id": "http-hold-slot", "tee_ts": NOW_TS + 2 * 3600, "remaining_spots": 3}],
            },
        )
        self.assertEqual(code, 200, hold)
        self.assertEqual(hold["selected_tee_ids"], ["http-hold-slot"])

        code, frost = self.req(
            "POST",
            "/api/v1/booking/frost-disruption",
            {
                "frost_event_id": "http-frost-1",
                "affected_tee_ids": ["http-slot"],
                "reassignments": [{"booking_id": "http-b1", "target_tee_id": "http-dest"}],
                "tee_slots": [{"tee_id": "http-dest", "open_spots": 4, "tee_ts": NOW_TS + 5 * 3600}],
            },
        )
        self.assertEqual(code, 200, frost)
        self.assertEqual(frost["affected_count"], 1)
        self.assertEqual(frost["dispositions"][0]["current_tee_id"], "http-dest")

        code, trail = self.req("GET", "/api/v1/booking/trail?booking_id=http-b1")
        self.assertEqual(code, 200)
        types = [e["event_type"] for e in trail["trail"]]
        self.assertIn("booking_confirmed", types)
        self.assertIn("frost_booking_exit", types)
        self.assertIn("booking_rebooked", types)

        code, ledger = self.req("GET", "/api/v1/booking/ledger?limit=20")
        self.assertEqual(code, 200)
        self.assertGreaterEqual(len(ledger["events"]), 4)

        code, disruption = self.req("GET", "/api/v1/booking/disruption?frost_event_id=http-frost-1")
        self.assertEqual(code, 200)
        self.assertTrue(disruption["replayed"])

    def test_http_concurrent_confirms_same_slot_no_oversell(self) -> None:
        # 先登记基线 6 的时段，再并发 12 个不同订场各占 1。
        code, inv = self.req(
            "GET", "/api/v1/booking/inventory?course_id=pebble_ridge_links"
        )
        self.assertEqual(code, 200)
        # 通过一次带 open_spots 的确认让库存行以基线 6 建立（种子订场占 1）。
        seed_code, seed_body = self.req(
            "POST",
            "/api/v1/booking/confirm",
            {"booking_id": "http-conc-seed", "tee_id": "http-conc", "party_size": 1, "open_spots": 6},
        )
        self.assertEqual(seed_code, 200, seed_body)
        outcomes: list[int] = []
        outcomes_lock = threading.Lock()

        def worker(i: int) -> None:
            code, _body = self.req(
                "POST",
                "/api/v1/booking/confirm",
                {"booking_id": f"http-conc-{i:02d}", "tee_id": "http-conc", "party_size": 1},
            )
            with outcomes_lock:
                outcomes.append(code)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        ok = sum(1 for c in outcomes if c == 200)
        conflict = sum(1 for c in outcomes if c == 409)
        # 种子订场已占 1（party_size 被 max(1,...) 规整为 1），基线 6 -> 还可承接 5。
        self.assertEqual(ok, 5)
        self.assertEqual(conflict, 7)
        code, inv = self.req("GET", "/api/v1/booking/inventory")
        slot = next(item for item in inv["inventory"] if item["tee_id"] == "http-conc")
        self.assertEqual(slot["booked_spots"], 6)
        self.assertEqual(slot["remaining_spots"], 0)

    def test_http_oversell_returns_409(self) -> None:
        self.req(
            "POST",
            "/api/v1/booking/confirm",
            {"booking_id": "http-full", "tee_id": "http-tiny", "party_size": 4, "open_spots": 4},
        )
        code, body = self.req(
            "POST",
            "/api/v1/booking/confirm",
            {"booking_id": "http-extra", "tee_id": "http-tiny", "party_size": 1},
        )
        self.assertEqual(code, 409)
        self.assertEqual(body["error"], "slot_oversold")


class TestBookingCli(unittest.TestCase):
    def test_cli_booking_confirm_and_group_hold_emit_json(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "cli_booking.db"
            confirm_file = root / "confirm.json"
            confirm_file.write_text(
                json.dumps(
                    {"booking_id": "cli-b1", "tee_id": "cli-slot", "party_size": 2, "open_spots": 4}
                ),
                encoding="utf-8",
            )
            env = {"PYTHONPATH": str(repo_root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"}
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "golf_tee_rank.cli",
                    "--db",
                    str(db),
                    "booking-confirm",
                    "--request-file",
                    str(confirm_file),
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            doc = json.loads(proc.stdout)
            self.assertEqual(doc["booking_id"], "cli-b1")
            self.assertEqual(doc["status"], "confirmed")
            self.assertEqual(doc["remaining_spots_after"], 2)

            hold_file = root / "hold.json"
            hold_file.write_text(
                json.dumps(
                    {
                        "group_id": "cli-group",
                        "now_ts": NOW_TS,
                        "options": [
                            {"tee_id": "cli-hold", "tee_ts": NOW_TS + 2 * 3600, "remaining_spots": 3}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            proc2 = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "golf_tee_rank.cli",
                    "--db",
                    str(db),
                    "group-hold",
                    "--request-file",
                    str(hold_file),
                ],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            hold_doc = json.loads(proc2.stdout)
            self.assertEqual(hold_doc["selected_tee_ids"], ["cli-hold"])

            ledger_proc = subprocess.run(
                [sys.executable, "-m", "golf_tee_rank.cli", "--db", str(db), "booking-ledger"],
                cwd=str(repo_root),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            ledger_doc = json.loads(ledger_proc.stdout)
            event_types = {e["event_type"] for e in ledger_doc["events"]}
            self.assertIn("booking_confirmed", event_types)
            self.assertIn("group_hold_created", event_types)


if __name__ == "__main__":
    unittest.main()
