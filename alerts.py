#!/usr/bin/env python3
"""Server Disk Capacity Monitor CLI.

Reads daily disk and inode usage snapshots from a CSV file, evaluates
capacity exhaustion rules from a JSON configuration file, and prints
alerts ordered by date then rule ID.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, TextIO


REQUIRED_CSV_COLUMNS = ("date", "host", "used_gb", "total_gb", "inode_pct")


@dataclass(frozen=True)
class Snapshot:
    """One validated daily disk/inode usage snapshot for a host."""

    date: dt.date
    host: str
    used_gb: Decimal
    total_gb: Decimal
    inode_pct: Decimal

    @property
    def disk_util_pct(self) -> Decimal:
        return (self.used_gb * Decimal("100")) / self.total_gb

    @property
    def remaining_gb(self) -> Decimal:
        return self.total_gb - self.used_gb


@dataclass(frozen=True)
class Alert:
    """A single fired rule alert."""

    date: dt.date
    rule_id: str
    host: str
    message: str

    def format_line(self) -> str:
        return f"{self.date.isoformat()}  {self.rule_id}  {self.host}  {self.message}"


def format_number(value: Decimal) -> str:
    """Format a Decimal without scientific notation or redundant trailing zeros."""
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def parse_decimal(raw: Any, field_name: str) -> Decimal:
    """Parse a finite Decimal from JSON or CSV input."""
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid numeric value for '{field_name}': {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite numeric value for '{field_name}': {raw!r}")
    return value


def parse_positive_int(raw: Any, field_name: str) -> int:
    """Parse an integer >= 1 without silently truncating floats or booleans."""
    if isinstance(raw, bool):
        raise ValueError(f"'{field_name}' must be an integer >= 1, got {raw!r}")
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        value = int(raw.strip())
    else:
        raise ValueError(f"'{field_name}' must be an integer >= 1, got {raw!r}")
    if value < 1:
        raise ValueError(f"'{field_name}' must be >= 1, got {value}")
    return value


def natural_rule_sort_key(rule_id: str) -> tuple[int, int | str]:
    """Sort numeric rule IDs numerically ('2' before '10'), then lexicographically."""
    if rule_id.isdigit():
        return (0, int(rule_id))
    return (1, rule_id)


def load_snapshots(
    csv_path: Path, stderr: TextIO = sys.stderr
) -> dict[str, list[Snapshot]]:
    """Load and validate snapshots grouped by host, sorted chronologically.

    Malformed rows and duplicate (date, host) rows are warned to stderr rather
    than crashing on a single noisy telemetry row; duplicate keys keep the
    latest row in file order.
    """
    if not csv_path.is_file():
        raise FileNotFoundError(f"Disk usage file not found: {csv_path}")

    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return {}

        # Normalize header whitespace while mapping original names.
        cleaned_fields = [name.strip() for name in reader.fieldnames if name is not None]
        missing = [col for col in REQUIRED_CSV_COLUMNS if col not in cleaned_fields]
        if missing:
            raise ValueError(
                f"CSV missing required column(s): {', '.join(missing)}"
            )

        deduped: dict[tuple[str, dt.date], Snapshot] = {}
        for line_num, raw_row in enumerate(reader, start=2):
            row = {
                (k.strip() if k is not None else ""): (v.strip() if v is not None else "")
                for k, v in raw_row.items()
            }
            if None in raw_row or any(col not in row for col in REQUIRED_CSV_COLUMNS):
                print(
                    f"Warning: skipping malformed CSV row at line {line_num}",
                    file=stderr,
                )
                continue

            if all(row[col] == "" for col in REQUIRED_CSV_COLUMNS):
                continue

            try:
                snap_date = dt.date.fromisoformat(row["date"])
                host = row["host"]
                if not host:
                    raise ValueError("Empty host")
                used_gb = parse_decimal(row["used_gb"], "used_gb")
                total_gb = parse_decimal(row["total_gb"], "total_gb")
                inode_pct = parse_decimal(row["inode_pct"], "inode_pct")

                if total_gb <= 0:
                    raise ValueError("total_gb must be > 0")
                if used_gb < 0:
                    raise ValueError("used_gb must be >= 0")
                if inode_pct < 0 or inode_pct > 100:
                    raise ValueError("inode_pct must be between 0 and 100")
            except ValueError as exc:
                print(
                    f"Warning: skipping invalid CSV row at line {line_num}: {exc}",
                    file=stderr,
                )
                continue

            key = (host, snap_date)
            if key in deduped:
                print(
                    f"Warning: duplicate snapshot for {host} on {snap_date.isoformat()} "
                    f"at line {line_num}; keeping latest row",
                    file=stderr,
                )
            deduped[key] = Snapshot(
                date=snap_date,
                host=host,
                used_gb=used_gb,
                total_gb=total_gb,
                inode_pct=inode_pct,
            )

    by_host: dict[str, list[Snapshot]] = {}
    for snap in deduped.values():
        by_host.setdefault(snap.host, []).append(snap)
    for snapshots in by_host.values():
        snapshots.sort(key=lambda s: s.date)
    return by_host


def load_rules(rules_path: Path) -> list[dict[str, Any]]:
    """Load and validate rule definitions from JSON."""
    if not rules_path.is_file():
        raise FileNotFoundError(f"Rules file not found: {rules_path}")

    with rules_path.open("r", encoding="utf-8-sig") as handle:
        data = json.load(handle)

    if not isinstance(data, list):
        raise ValueError("Rules file must contain a JSON array of rule objects")

    validated: list[dict[str, Any]] = []
    for idx, rule in enumerate(data):
        if not isinstance(rule, dict):
            raise ValueError(f"Rule at index {idx} must be a JSON object")
        for req in ("id", "host", "type"):
            if req not in rule or str(rule[req]).strip() == "":
                raise ValueError(f"Rule at index {idx} missing required field '{req}'")
        rule_type = rule["type"]
        if rule_type not in RULE_EVALUATORS:
            raise ValueError(
                f"Rule '{rule['id']}' has unsupported type '{rule_type}'"
            )
        normalized = dict(rule)
        normalized["id"] = str(rule["id"]).strip()
        normalized["host"] = str(rule["host"]).strip()
        validated.append(normalized)
    return validated


def eval_utilization_pct(
    rule: dict[str, Any], snapshots: list[Snapshot]
) -> list[Alert]:
    """Evaluate threshold with hysteresis latch."""
    threshold = parse_decimal(rule["threshold_pct"], "threshold_pct")
    hysteresis = parse_decimal(rule["hysteresis_pct"], "hysteresis_pct")
    if hysteresis < 0:
        raise ValueError(f"Rule '{rule['id']}': hysteresis_pct must be >= 0")

    rearm_below = threshold - hysteresis
    armed = True
    alerts: list[Alert] = []
    msg = f"utilization_pct >= {format_number(threshold)}%"

    for snap in snapshots:
        util = snap.disk_util_pct
        if armed and util >= threshold:
            alerts.append(Alert(snap.date, rule["id"], snap.host, msg))
            armed = False
        elif not armed and util < rearm_below:
            armed = True

    return alerts


def eval_daily_growth_gb(
    rule: dict[str, Any], snapshots: list[Snapshot]
) -> list[Alert]:
    """Evaluate consecutive daily GB growth streaks; date gaps break the streak."""
    min_delta = parse_decimal(rule["min_delta_gb"], "min_delta_gb")
    streak_days = parse_positive_int(rule["streak_days"], "streak_days")

    streak = 0
    streak_active = False
    alerts: list[Alert] = []
    msg = f"daily_growth_gb >= {format_number(min_delta)}GB ({streak_days}d)"

    for prev, curr in zip(snapshots, snapshots[1:]):
        gap_days = (curr.date - prev.date).days
        if gap_days != 1:
            # Missing day means we cannot verify consecutive 1-day growth.
            streak = 0
            streak_active = False
            continue

        daily_delta = curr.used_gb - prev.used_gb
        if daily_delta >= min_delta:
            streak += 1
            if streak >= streak_days and not streak_active:
                alerts.append(Alert(curr.date, rule["id"], curr.host, msg))
                streak_active = True
        else:
            streak = 0
            streak_active = False

    return alerts


def eval_days_to_full(
    rule: dict[str, Any], snapshots: list[Snapshot]
) -> list[Alert]:
    """Evaluate estimated days-to-full over the last lookback_days transitions."""
    lookback = parse_positive_int(rule["lookback_days"], "lookback_days")
    max_days_left = parse_decimal(rule["max_days_left"], "max_days_left")

    active = False
    alerts: list[Alert] = []
    msg = f"days_to_full <= {format_number(max_days_left)}d ({lookback}d)"

    # Wait until at least `lookback` transitions exist so short-window noise
    # does not trigger premature alerts before the lookback window is populated.
    for idx in range(lookback, len(snapshots)):
        window_start = snapshots[idx - lookback]
        curr = snapshots[idx]
        elapsed_days = (curr.date - window_start.date).days
        avg_daily_growth = (curr.used_gb - window_start.used_gb) / Decimal(elapsed_days)

        if avg_daily_growth > 0:
            days_left = curr.remaining_gb / avg_daily_growth
            condition_met = days_left <= max_days_left
        else:
            condition_met = False

        if condition_met and not active:
            alerts.append(Alert(curr.date, rule["id"], curr.host, msg))
            active = True
        elif not condition_met:
            active = False

    return alerts


def eval_inode_divergence(
    rule: dict[str, Any], snapshots: list[Snapshot]
) -> list[Alert]:
    """Evaluate crossing into inode/disk utilization divergence."""
    min_gap = parse_decimal(rule["min_gap_pct"], "min_gap_pct")

    prev_below = False
    alerts: list[Alert] = []
    msg = f"inode_divergence >= {format_number(min_gap)}%"

    for snap in snapshots:
        gap = snap.inode_pct - snap.disk_util_pct
        if prev_below and gap >= min_gap:
            alerts.append(Alert(snap.date, rule["id"], snap.host, msg))
        prev_below = gap < min_gap

    return alerts


RULE_EVALUATORS: dict[str, Callable[[dict[str, Any], list[Snapshot]], list[Alert]]] = {
    "utilization_pct": eval_utilization_pct,
    "daily_growth_gb": eval_daily_growth_gb,
    "days_to_full": eval_days_to_full,
    "inode_divergence": eval_inode_divergence,
}


def evaluate_all(
    snapshots_by_host: dict[str, list[Snapshot]], rules: list[dict[str, Any]]
) -> list[Alert]:
    """Evaluate every rule against its host's snapshots and sort output."""
    alerts: list[Alert] = []
    for rule in rules:
        host_snapshots = snapshots_by_host.get(rule["host"], [])
        if not host_snapshots:
            continue
        evaluator = RULE_EVALUATORS[rule["type"]]
        try:
            alerts.extend(evaluator(rule, host_snapshots))
        except KeyError as exc:
            raise ValueError(
                f"Rule '{rule['id']}' missing required parameter {exc}"
            ) from exc

    alerts.sort(key=lambda a: (a.date, natural_rule_sort_key(a.rule_id)))
    return alerts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Evaluate server disk and inode capacity rules on daily snapshots."
    )
    parser.add_argument("disk_usage_csv", type=Path, help="Path to daily usage CSV")
    parser.add_argument("rules_json", type=Path, help="Path to rules JSON array")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        snapshots_by_host = load_snapshots(args.disk_usage_csv)
        rules = load_rules(args.rules_json)
        alerts = evaluate_all(snapshots_by_host, rules)
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for alert in alerts:
        print(alert.format_line())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
