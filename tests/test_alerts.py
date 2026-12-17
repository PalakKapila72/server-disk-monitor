"""Tests for the Server Disk Capacity Monitor CLI and rule engine."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path

import alerts


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def snap(
    date_str: str,
    used_gb: str | int | float,
    total_gb: str | int | float = 1000,
    inode_pct: str | int | float = 50,
    host: str = "srv-01",
) -> alerts.Snapshot:
    return alerts.Snapshot(
        date=dt.date.fromisoformat(date_str),
        host=host,
        used_gb=Decimal(str(used_gb)),
        total_gb=Decimal(str(total_gb)),
        inode_pct=Decimal(str(inode_pct)),
    )


class TestUtilizationPctRule(unittest.TestCase):
    def test_exact_threshold_avoids_float_precision_bug(self) -> None:
        # In IEEE-754 float, (57 / 100) * 100 == 56.99999999999999 < 57.
        rule = {
            "id": "u1",
            "host": "srv-01",
            "type": "utilization_pct",
            "threshold_pct": 57,
            "hysteresis_pct": 3,
        }
        fired = alerts.eval_utilization_pct(rule, [snap("2026-09-01", 57, total_gb=100)])
        self.assertEqual([a.date.isoformat() for a in fired], ["2026-09-01"])

    def test_hysteresis_requires_strictly_below_to_rearm(self) -> None:
        rule = {
            "id": "1",
            "host": "srv-01",
            "type": "utilization_pct",
            "threshold_pct": 85,
            "hysteresis_pct": 3,  # re-arms strictly below 82%
        }
        series = [
            snap("2026-09-01", 850),  # 85.0% -> fires
            snap("2026-09-02", 900),  # 90.0% -> latched, silent
            snap("2026-09-03", 820),  # 82.0% == 85 - 3 -> NOT strictly below, stays latched
            snap("2026-09-04", 860),  # 86.0% -> still latched, must NOT re-fire
            snap("2026-09-05", 819),  # 81.9% < 82% -> re-arms
            snap("2026-09-06", 850),  # 85.0% -> fires again
        ]
        fired = alerts.eval_utilization_pct(rule, series)
        self.assertEqual(
            [a.date.isoformat() for a in fired], ["2026-09-01", "2026-09-06"]
        )


class TestDailyGrowthGbRule(unittest.TestCase):
    def test_fires_once_per_streak_and_rearms_after_reset(self) -> None:
        rule = {
            "id": "2",
            "host": "srv-01",
            "type": "daily_growth_gb",
            "min_delta_gb": 40,
            "streak_days": 2,
        }
        series = [
            snap("2026-09-01", 100),
            snap("2026-09-02", 140),  # +40 (streak=1)
            snap("2026-09-03", 185),  # +45 (streak=2 -> FIRES)
            snap("2026-09-04", 240),  # +55 (streak=3, already active -> silent)
            snap("2026-09-05", 250),  # +10 (resets streak)
            snap("2026-09-06", 290),  # +40 (streak=1)
            snap("2026-09-07", 335),  # +45 (streak=2 -> FIRES again)
        ]
        fired = alerts.eval_daily_growth_gb(rule, series)
        self.assertEqual(
            [a.date.isoformat() for a in fired], ["2026-09-03", "2026-09-07"]
        )

    def test_missing_calendar_day_breaks_consecutive_streak(self) -> None:
        rule = {
            "id": "2",
            "host": "srv-01",
            "type": "daily_growth_gb",
            "min_delta_gb": 40,
            "streak_days": 2,
        }
        series = [
            snap("2026-09-01", 100),
            snap("2026-09-02", 145),  # +45 (streak=1)
            # 2026-09-03 missing; +80 over 2 days is not a verified consecutive day
            snap("2026-09-04", 225),
            snap("2026-09-05", 270),  # +45 (streak=1 after reset)
            snap("2026-09-06", 315),  # +45 (streak=2 -> FIRES)
        ]
        fired = alerts.eval_daily_growth_gb(rule, series)
        self.assertEqual([a.date.isoformat() for a in fired], ["2026-09-06"])


class TestDaysToFullRule(unittest.TestCase):
    def test_waits_for_full_lookback_window_and_fires_on_first_day(self) -> None:
        rule = {
            "id": "3",
            "host": "srv-01",
            "type": "days_to_full",
            "lookback_days": 4,
            "max_days_left": 5,
        }
        series = [
            snap("2026-09-01", 740),
            snap("2026-09-02", 790),  # +50 (1 transition)
            snap("2026-09-03", 865),  # +75 (only 2 transitions; must wait for 4)
            snap("2026-09-04", 830),  # -35 (3 transitions)
            snap("2026-09-05", 840),  # +10 (4 transitions: avg=25/d, rem=160 -> 6.4d)
            snap("2026-09-06", 890),  # +50 (avg=25/d, rem=110 -> 4.4d <= 5 -> FIRES)
            snap("2026-09-07", 925),  # +35 (avg=15/d, rem=75 -> 5.0d <= 5 -> silent)
        ]
        fired = alerts.eval_days_to_full(rule, series)
        self.assertEqual([a.date.isoformat() for a in fired], ["2026-09-06"])

    def test_ignores_zero_or_negative_growth_and_rearms_after_cleanup(self) -> None:
        rule = {
            "id": "3",
            "host": "srv-01",
            "type": "days_to_full",
            "lookback_days": 2,
            "max_days_left": 3,
        }
        series = [
            snap("2026-09-01", 900),
            snap("2026-09-02", 900),  # +0
            snap("2026-09-03", 900),  # avg=0 -> must NOT divide by zero or fire
            snap("2026-09-04", 850),  # avg=-25 -> negative growth, silent
            snap("2026-09-05", 900),  # avg=0 -> silent
            snap("2026-09-06", 940),  # avg=+45/d, rem=60 -> 1.33d <= 3 -> FIRES
            snap("2026-09-07", 700),  # cleanup -> rem=300, avg<0 -> resets active
            snap("2026-09-08", 800),  # avg=-70 -> silent
            snap("2026-09-09", 950),  # avg=+125/d, rem=50 -> 0.4d <= 3 -> FIRES again
        ]
        fired = alerts.eval_days_to_full(rule, series)
        self.assertEqual(
            [a.date.isoformat() for a in fired], ["2026-09-06", "2026-09-09"]
        )

    def test_date_gap_uses_elapsed_calendar_days_in_lookback(self) -> None:
        rule = {
            "id": "3",
            "host": "srv-01",
            "type": "days_to_full",
            "lookback_days": 2,
            "max_days_left": 5,
        }
        # 2 transitions spanning 4 calendar days: +40GB / 4d = 10GB/day (not 20GB/day).
        # Remaining = 60GB -> 6.0d > 5d, so it should NOT fire.
        series = [
            snap("2026-09-01", 900),
            snap("2026-09-03", 920),  # 2-day gap
            snap("2026-09-05", 940),  # 2-day gap
        ]
        fired = alerts.eval_days_to_full(rule, series)
        self.assertEqual(fired, [])


class TestInodeDivergenceRule(unittest.TestCase):
    def test_does_not_fire_on_first_day_without_prior_below_day(self) -> None:
        rule = {
            "id": "4",
            "host": "srv-01",
            "type": "inode_divergence",
            "min_gap_pct": 25,
        }
        series = [
            snap("2026-09-01", 200, inode_pct=60),  # gap 40% >= 25% on day 1 -> silent
            snap("2026-09-02", 200, inode_pct=40),  # gap 20% < 25%
            snap("2026-09-03", 200, inode_pct=45),  # gap 25% >= 25% -> FIRES
            snap("2026-09-04", 200, inode_pct=55),  # still >= 25% -> silent
        ]
        fired = alerts.eval_inode_divergence(rule, series)
        self.assertEqual([a.date.isoformat() for a in fired], ["2026-09-03"])


class TestRealDataAndCLI(unittest.TestCase):
    def test_out_of_order_duplicates_and_malformed_rows(self) -> None:
        csv_content = "\n".join(
            [
                "date,host,used_gb,total_gb,inode_pct",
                "2026-09-03,srv-01,865,1000,66.5",  # out of order
                "2026-09-01,srv-01,740,1000,62.0",
                "2026-09-02,srv-01,790,1000,64.0",
                "2026-09-02,srv-01,800,1000,64.0",  # duplicate date keeps latest (800)
                "bad-date,srv-01,810,1000,64.0",    # invalid date -> skipped
                "2026-09-04,srv-01,900,0,65.0",     # zero total_gb -> skipped
                "2026-09-05,srv-01,-10,1000,65.0",  # negative used_gb -> skipped
                "2026-09-06,srv-01,900,1000,120.0", # invalid inode_pct -> skipped
            ]
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_path = Path(tmpdir) / "usage.csv"
            csv_path.write_text(csv_content, encoding="utf-8")
            err = io.StringIO()
            by_host = alerts.load_snapshots(csv_path, stderr=err)

        self.assertIn("srv-01", by_host)
        snaps = by_host["srv-01"]
        self.assertEqual(
            [(s.date.isoformat(), s.used_gb) for s in snaps],
            [
                ("2026-09-01", Decimal("740")),
                ("2026-09-02", Decimal("800")),
                ("2026-09-03", Decimal("865")),
            ],
        )
        self.assertIn("duplicate snapshot", err.getvalue())
        self.assertIn("skipping invalid CSV row", err.getvalue())

    def test_multiple_rules_same_host_and_natural_id_sorting(self) -> None:
        by_host = {
            "srv-01": [
                snap("2026-09-01", 800, total_gb=1000, inode_pct=50),
                snap("2026-09-02", 900, total_gb=1000, inode_pct=50),
            ]
        }
        rules = [
            {
                "id": "10",
                "host": "srv-01",
                "type": "utilization_pct",
                "threshold_pct": 85,
                "hysteresis_pct": 3,
            },
            {
                "id": "2",
                "host": "srv-01",
                "type": "utilization_pct",
                "threshold_pct": 80,
                "hysteresis_pct": 3,
            },
        ]
        fired = alerts.evaluate_all(by_host, rules)
        self.assertEqual(
            [(a.date.isoformat(), a.rule_id) for a in fired],
            [("2026-09-01", "2"), ("2026-09-02", "10")],
        )

        # Both firing on the exact same day sort "2" before "10".
        same_day = alerts.evaluate_all(
            {"srv-01": [snap("2026-09-01", 900)]}, rules
        )
        self.assertEqual([a.rule_id for a in same_day], ["2", "10"])

    def test_empty_csv_and_unmatched_host_output_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            csv_path = tmp / "empty.csv"
            rules_path = tmp / "rules.json"
            csv_path.write_text("date,host,used_gb,total_gb,inode_pct\n", encoding="utf-8")
            rules_path.write_text(
                json.dumps(
                    [
                        {
                            "id": "1",
                            "host": "missing-host",
                            "type": "utilization_pct",
                            "threshold_pct": 85,
                            "hysteresis_pct": 3,
                        }
                    ]
                ),
                encoding="utf-8",
            )
            out = io.StringIO()
            with redirect_stdout(out):
                rc = alerts.main([str(csv_path), str(rules_path)])
            self.assertEqual(rc, 0)
            self.assertEqual(out.getvalue(), "")

    def test_cli_end_to_end_matches_sample_output(self) -> None:
        csv_path = PROJECT_ROOT / "sample_data" / "disk_usage.csv"
        rules_path = PROJECT_ROOT / "sample_data" / "rules.json"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = alerts.main([str(csv_path), str(rules_path)])

        self.assertEqual(rc, 0)
        lines = out.getvalue().strip().splitlines()
        self.assertEqual(
            lines,
            [
                "2026-09-03  1  db-prod-01  utilization_pct >= 85%",
                "2026-09-05  2  app-node-02  daily_growth_gb >= 40GB (2d)",
                "2026-09-06  3  db-prod-01  days_to_full <= 5d (4d)",
                "2026-09-08  4  app-node-02  inode_divergence >= 25%",
            ],
        )

    def test_invalid_rule_type_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            csv_path = tmp / "usage.csv"
            rules_path = tmp / "rules.json"
            csv_path.write_text("date,host,used_gb,total_gb,inode_pct\n", encoding="utf-8")
            rules_path.write_text(
                json.dumps([{"id": "1", "host": "h1", "type": "unknown_rule"}]),
                encoding="utf-8",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                rc = alerts.main([str(csv_path), str(rules_path)])
            self.assertEqual(rc, 1)
            self.assertIn("unsupported type", err.getvalue())


if __name__ == "__main__":
    unittest.main()
