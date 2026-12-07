from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from golf_tee_rank import GolfTeeCoordinator, locate_defaults_json, locate_samples_folder
from golf_tee_rank.core.tee_sqlite_vault import GolfTeeFault, load_json_dict


class TeeCliFormatter:
    @staticmethod
    def write_json(data: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _build_coordinator(db_opt: str | None, snap_opt: str | None, cfg_opt: str | None) -> tuple[GolfTeeCoordinator, tempfile.TemporaryDirectory[str] | None]:
    if db_opt:
        db_file = Path(db_opt)
        snap_file = Path(snap_opt) if snap_opt else db_file.with_suffix(".epoch.json")
        return GolfTeeCoordinator(db_file, snap_file, cfg_opt), None
    tmp = tempfile.TemporaryDirectory(prefix="golf_tee_rank_")
    root = Path(tmp.name)
    coord = GolfTeeCoordinator(
        sqlite_path=root / "golf_tee.db",
        snapshot_path=root / "course_epoch_snapshot.json",
        defaults_path=cfg_opt or locate_defaults_json(),
    )
    return coord, tmp


def _run_booking_demo(coord: GolfTeeCoordinator) -> dict[str, Any]:
    """在同一个协调器上演示订场确认 -> 四人组留位裁定 -> 实际余位重排 -> 霜冻改派。"""
    # 前两次 run_fixture 已把样表基线余位同步进订场账本。
    confirm = coord.confirm_booking(
        {
            "booking_id": "demo-booking-tee02",
            "tee_id": "tee_02",
            "party_size": 3,
            "customer_ref": "demo_foursome_incomplete",
        }
    )
    hold = coord.adjudicate_group_hold(
        {
            "group_id": "demo-four-group",
            "party_size": 4,
            "now_ts": 1733382000,
            "options": [
                {"tee_id": "tee_09", "tee_ts": 1733387400, "remaining_spots": 2},
                {"tee_id": "tee_06", "tee_ts": 1733405400, "remaining_spots": 3},
            ],
            "alternative_tee_ids": [],
        }
    )
    rerank_after_booking = coord.run_fixture("tee_sheet_pool.json")
    closed_map = {item["tee_id"]: item for item in rerank_after_booking["closed_tees"]}

    frost = coord.disrupt_frost(
        {
            "frost_event_id": "demo-frost-event-001",
            "now_ts": 1733390000,
            "affected_tee_ids": ["tee_02"],
            "reassignments": [{"booking_id": "demo-booking-tee02", "target_tee_id": "tee_07"}],
        }
    )
    trail = coord.booking_trail("demo-booking-tee02")
    return {
        "confirmation": confirm.to_dict(),
        "group_hold": {
            "selected_tee_ids": hold.to_dict()["selected_tee_ids"],
            "decisions": [d.to_dict() for d in hold.adjudication.decisions],
            "holds": [h.to_dict() for h in hold.holds],
        },
        "rerank_after_booking": {
            "tee_02_closed": closed_map.get("tee_02"),
            "tee_09_closed": closed_map.get("tee_09"),
            "availability": rerank_after_booking["availability"],
        },
        "frost_disruption": frost.to_dict(),
        "booking_trail_event_types": [e.event_type for e in trail],
    }


def _run_demo(coord: GolfTeeCoordinator) -> dict[str, Any]:
    epoch1 = coord.run_fixture("tee_sheet_pool.json")
    cal_data = load_json_dict(locate_samples_folder() / "booking_calibration.json")
    cal_summary = coord.utility_scorer.calibrate_booking_logits(cal_data["observations"])
    updated_spec = coord.versioner.rollout_epoch(
        course_id="pebble_ridge_links",
        patch={
            "softmax_temperature": cal_summary.fitted_temperature,
            "par_spread": {"window_len": 4, "max_same_tier": 1, "tier_penalty": 0.40},
        },
        expected_epoch=1,
        author_tag="cli_demo",
    )
    epoch2 = coord.run_fixture("tee_sheet_pool.json")
    booking_demo = _run_booking_demo(coord)
    return {
        "mode": "demo",
        "wal_mode": coord.vault.query_journal_mode(),
        "calibration_summary": asdict(cal_summary),
        "epoch1_result": epoch1,
        "epoch2_hash": updated_spec.config_hash,
        "epoch2_result": epoch2,
        "booking_demo": booking_demo,
    }


def _run_degraded(coord: GolfTeeCoordinator) -> dict[str, Any]:
    degraded_sheet = coord.run_fixture("degraded_tee_sheet.json")
    all_closed = coord.rerank_tee_sheet(
        {
            "sheet_id": "sheet-all-closed",
            "now_ts": 1733382000,
            "sheet_slots": 4,
            "relevant_tee_ids": ["tee_x"],
            "maintenance_windows": [{"label": "full_course_closed", "start_ts": 1733380000, "end_ts": 1733500000}],
            "tee_slots": [
                {
                    "tee_id": "tee_x",
                    "course_loop": "north_18",
                    "tee_block": "morning_prime",
                    "par_tier": "championship",
                    "tee_ts": 1733390000,
                    "open_spots": 4,
                    "booking_cvr_prior": 0.30,
                    "handicap_slope_fit": 0.85,
                    "pace_of_play_score": 0.85,
                    "green_fee_value": 0.80,
                    "weather_comfort": 0.85,
                    "cart_friction": 0.15,
                }
            ],
        }
    )
    return {
        "mode": "degraded",
        "degraded_sheet_result": degraded_sheet,
        "all_closed_bucket_result": all_closed,
    }


def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="golf-tee-rank", description="Golf tee-time ranking CLI")
    parser.add_argument("--db", default=None)
    parser.add_argument("--snapshot", default=None)
    parser.add_argument("--defaults", default=None)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("demo")
    sub.add_parser("degraded")

    rerank_p = sub.add_parser("rerank-tees")
    rerank_p.add_argument("--sheet-file", required=True)
    rerank_p.add_argument("--course-id", default="pebble_ridge_links")

    rollout_p = sub.add_parser("rollout-version")
    rollout_p.add_argument("--patch-file", required=True)
    rollout_p.add_argument("--course-id", default="pebble_ridge_links")
    rollout_p.add_argument("--expected-epoch", type=int, required=True)

    ledger_p = sub.add_parser("ledger-summary")
    ledger_p.add_argument("--course-id", default="pebble_ridge_links")
    ledger_p.add_argument("--limit", type=int, default=10)

    confirm_p = sub.add_parser("booking-confirm")
    confirm_p.add_argument("--request-file", required=True)

    hold_p = sub.add_parser("group-hold")
    hold_p.add_argument("--request-file", required=True)

    frost_p = sub.add_parser("frost-disrupt")
    frost_p.add_argument("--request-file", required=True)

    booking_ledger_p = sub.add_parser("booking-ledger")
    booking_ledger_p.add_argument("--limit", type=int, default=50)
    return parser.parse_args(argv)


def entrypoint(argv: list[str] | None = None) -> int:
    args = parse_cli_args(argv)
    coord, tmp = _build_coordinator(args.db, args.snapshot, args.defaults)
    try:
        if args.action == "demo":
            TeeCliFormatter.write_json(_run_demo(coord))
        elif args.action == "degraded":
            TeeCliFormatter.write_json(_run_degraded(coord))
        elif args.action == "rerank-tees":
            payload = load_json_dict(args.sheet_file)
            TeeCliFormatter.write_json(coord.rerank_tee_sheet(payload, course_id=args.course_id))
        elif args.action == "rollout-version":
            patch = load_json_dict(args.patch_file)
            spec = coord.versioner.rollout_epoch(args.course_id, patch, expected_epoch=args.expected_epoch)
            TeeCliFormatter.write_json({"course_id": spec.course_id, "epoch_num": spec.epoch_num, "config_hash": spec.config_hash})
        elif args.action == "ledger-summary":
            TeeCliFormatter.write_json(
                {
                    "epochs": [asdict(e) for e in coord.versioner.epoch_history(args.course_id)],
                    "entries": [asdict(x) for x in coord.ledger.recent_entries(limit=args.limit)],
                }
            )
        elif args.action == "booking-confirm":
            request = load_json_dict(args.request_file)
            receipt = coord.confirm_booking(request)
            TeeCliFormatter.write_json(receipt.to_dict())
        elif args.action == "group-hold":
            request = load_json_dict(args.request_file)
            result = coord.adjudicate_group_hold(request)
            TeeCliFormatter.write_json(result.to_dict())
        elif args.action == "frost-disrupt":
            request = load_json_dict(args.request_file)
            result = coord.disrupt_frost(request)
            TeeCliFormatter.write_json(result.to_dict())
        elif args.action == "booking-ledger":
            TeeCliFormatter.write_json(
                {"events": [e.to_dict() for e in coord.booking_ledger(limit=args.limit)]}
            )
        return 0
    except GolfTeeFault as err:
        TeeCliFormatter.write_json({"error": type(err).__name__, "message": str(err)})
        return 2
    finally:
        if tmp is not None:
            tmp.cleanup()


if __name__ == "__main__":
    sys.exit(entrypoint())
