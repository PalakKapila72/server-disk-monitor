# Server Disk Capacity Monitor

Zero-dependency Python 3 CLI that evaluates disk and inode capacity rules (`utilization_pct`, `daily_growth_gb`, `days_to_full`, `inode_divergence`) over daily snapshots.

## How to Run (No Dependencies Required)

```bash
python alerts.py sample_data/disk_usage.csv sample_data/rules.json
python -m unittest discover -s tests -v
```

*(Note: On Windows, if `python` points to the Microsoft Store alias, run with the direct Python 3 executable path.)*

## How the AI Assistant Was Used (Prompts in Brief)

1. **Build & Explain:** Shared the Wissen build brief and asked for a clean Python CLI, sample data, unit tests, and an explanation of all rule mechanics for my presentation.
2. **Local Execution Check:** Asked how to run and package the tool on Windows; caught that the Windows `python` Store alias failed while the direct Python 3.15 binary executed cleanly.
3. **Edge-Case Audit & Verification:** Reviewed rule boundaries, dirty-data scenarios, and documentation so the tool handles unseen company datasets safely.

## What Was Caught, Changed, and Why

- **Premature `days_to_full` alert:** Evaluating before `lookback_days` transitions exist would fire on `db-prod-01` by `2026-09-03` on small noisy windows. Fixed `eval_days_to_full` to wait for `lookback_days` transitions and divide net GB growth by elapsed calendar days across gaps.
- **Float precision drift:** Binary `float` computes `(57 / 100) * 100` as `56.99999999999999`, failing `>= 57`. Switched all capacity math in `alerts.py` to `decimal.Decimal`.
- **Dirty real-world CSV data:** Added `(host, date)` deduplication (keeping latest row + `stderr` warning), validation to skip bad rows (`total_gb <= 0`, bad dates, out-of-range inodes) without crashing, and streak resets on missing calendar days (`gap != 1`) in `eval_daily_growth_gb`.
- **Rule ID sorting:** Replaced lexicographical sorting (`"10"` before `"2"`) with `natural_rule_sort_key`.

## How I Verified It Works on Unseen Data

- **Unit & boundary tests (`tests/test_alerts.py`):** 13 tests passing (`Ran 13 tests ... OK`) covering exact hysteresis thresholds (`<` vs `<=`), streak resets on gaps/cleanup, zero/negative growth in `days_to_full`, Day-1 `inode_divergence` suppression, out-of-order/duplicate/malformed CSV rows, empty inputs, and multiple rules per host.
- **End-to-end sample check:** Verified `alerts.py sample_data/disk_usage.csv sample_data/rules.json` reproduces the brief's exact 4-alert output.
