#!/usr/bin/env python3
"""
CLI for quota status and forecasting.

Usage:
    aiswarm-quota sample          # Sample providers (saves to history DB)
    aiswarm-quota status          # Show current quota status
    aiswarm-quota forecast        # Show EMA-based exhaustion forecast
    aiswarm-quota watch           # Continuously monitor quotas
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

# Add swarm to path
SWARM_DIR = Path(__file__).parent
if str(SWARM_DIR) not in sys.path:
    sys.path.insert(0, str(SWARM_DIR))

from usage.quota_tracker import (
    DEFAULT_DB_PATH, DEFAULT_PROVIDERS, parse_providers,
    sample_all_providers, format_forecast_report,
    init_quota_db
)
from common import QUOTA_DB, get_cached_provider_usage
import quota_surplus


def cmd_sample(providers: list[str], db_path: Path) -> None:
    """Sample providers and record to history DB."""
    print(f"Sampling quota status ({', '.join(providers)}) -> {db_path}...")
    forecasts = sample_all_providers(force_refresh=True, providers=providers, db_path=db_path)
    if not forecasts:
        print("No quota data available.")
        return
    print(f"Sampled {sum(len(f) for f in forecasts.values())} quota windows.")


def cmd_status(providers: list[str]) -> None:
    """Show current quota status."""
    print("\n╭─ Current Quota Status ─────────────────────────────────")

    for provider in providers:
        data = get_cached_provider_usage(provider, force=False)
        limits = data.get("limits", [])
        if not limits:
            continue

        print(f"\n  {provider.upper()}")
        for limit in sorted(limits, key=lambda l: l.get("label")):
            label = limit.get("label", "?")
            pct = limit.get("pct", 0)
            reset = limit.get("reset", "")
            reset_ts = limit.get("reset_ts", 0)

            if reset_ts > int(time.time()):
                dt = datetime.fromtimestamp(reset_ts)
                if dt.date() == datetime.now().date():
                    reset_display = dt.strftime("%H:%M")
                else:
                    reset_display = dt.strftime("%Y-%m-%d %H:%M")
            else:
                reset_display = reset or "unknown"

            status = "🔴" if pct < 10 else "🟡" if pct < 30 else "🟢"
            print(f"    {status} {label:30} {pct:5.1f}% remaining  Resets: {reset_display}")

        surplus_items = quota_surplus.surplus_for(
            provider, limits, quota_surplus.read_rows(QUOTA_DB, provider), quota_surplus.knobs_from_config()
        )
        for sline in quota_surplus.format_inline(surplus_items):
            print(f"    ↳ {sline}")

    print("\n  Tip: run `aiswarm quota surplus` for full burnable-quota breakdown.")
    print("╰───────────────────────────────────────────────────────────")


def cmd_forecast(providers: list[str], db_path: Path) -> None:
    """Show EMA-based exhaustion forecast."""
    print("\nRunning quota forecast...")
    init_quota_db(db_path=db_path)
    forecasts = sample_all_providers(force_refresh=False, providers=providers, db_path=db_path)

    if not forecasts:
        print("No historical quota data yet. Run 'sample' first.")
        return

    report = format_forecast_report(forecasts)
    print(report)


def cmd_list(
    providers: list[str],
    db_path: Path,
    limit: int = 50,
    hours: float | None = None,
    as_json: bool = False,
    as_csv: bool = False,
) -> None:
    """Dump recorded quota history from SQLite."""
    if not db_path.exists():
        print(f"No history DB at {db_path}. Run 'aiswarm-quota sample' first.", file=sys.stderr)
        return

    clauses: list[str] = []
    params: list[object] = []
    if providers:
        placeholders = ",".join("?" for _ in providers)
        clauses.append(f"provider IN ({placeholders})")
        params.extend(providers)
    if hours is not None:
        clauses.append("sampled_at >= ?")
        params.append(int(time.time() - hours * 3600))

    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT sampled_at, provider, quota_label, pct_remaining, reset_iso "
        f"FROM quota_samples {where} ORDER BY sampled_at DESC, provider, quota_label"
    )
    if limit > 0:
        sql += " LIMIT ?"
        params.append(limit)

    with sqlite3.connect(str(db_path)) as conn:
        rows = list(reversed(conn.execute(sql, params).fetchall()))

    if as_json:
        for ts, prov, label, pct, reset_iso in rows:
            print(json.dumps({
                "sampled_at": ts,
                "sampled_at_iso": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
                "provider": prov,
                "quota_label": label,
                "pct_remaining": pct,
                "reset_iso": reset_iso or "",
            }))
        return

    if as_csv:
        writer = csv.writer(sys.stdout)
        writer.writerow(["sampled_at", "sampled_at_iso", "provider", "quota_label", "pct_remaining", "reset_iso"])
        for ts, prov, label, pct, reset_iso in rows:
            writer.writerow([ts, datetime.fromtimestamp(ts).isoformat(timespec="seconds"), prov, label, pct, reset_iso or ""])
        return

    if not rows:
        print("No matching quota samples.")
        return

    print(f"{'TIME':19}  {'PROVIDER':8}  {'QUOTA':24}  {'REM%':6}  RESET")
    for ts, prov, label, pct, reset_iso in rows:
        ts_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{ts_str:19}  {prov:8}  {label:24}  {pct:5.1f}%  {reset_iso or ''}")


def cmd_watch(providers: list[str], db_path: Path, interval: int = 300) -> None:
    """Continuously monitor quotas."""
    print(f"Watching quotas ({', '.join(providers)}) every {interval}s -> {db_path} (Ctrl+C to exit)...\n")
    try:
        while True:
            cmd_status(providers)
            print(f"\nNext sample in {interval}s...")
            time.sleep(interval)
            cmd_sample(providers, db_path)
    except KeyboardInterrupt:
        print("\n\nQuota watch stopped.")
        sys.exit(0)


def main() -> None:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--providers",
        default=None,
        help=f"Comma-separated providers to poll (default: {','.join(DEFAULT_PROVIDERS)})",
    )
    common.add_argument(
        "--db",
        type=Path,
        default=None,
        help=f"History SQLite DB path (default: $AISWARM_QUOTA_DB or {DEFAULT_DB_PATH})",
    )

    parser = argparse.ArgumentParser(
        description="Quota status and forecasting CLI",
        parents=[common],
    )
    subparsers = parser.add_subparsers(dest="cmd", help="Command to run")

    subparsers.add_parser("sample", parents=[common], help="Sample providers and record to history")
    subparsers.add_parser("status", parents=[common], help="Show current quota status")
    subparsers.add_parser("forecast", parents=[common], help="Show EMA-based exhaustion forecast")

    list_parser = subparsers.add_parser(
        "list",
        aliases=["cat"],
        parents=[common],
        help="List recorded quota samples from the history DB",
    )
    list_parser.add_argument(
        "-n", "--limit", type=int, default=50,
        help="Max rows to show (0 for all, default: 50)",
    )
    list_parser.add_argument(
        "--hours", type=float, default=None,
        help="Only show samples from the last N hours",
    )
    list_parser.add_argument("--json", action="store_true", help="Output JSONL")
    list_parser.add_argument("--csv", action="store_true", help="Output CSV")

    watch_parser = subparsers.add_parser(
        "watch",
        parents=[common],
        help="Continuously monitor quotas"
    )
    watch_parser.add_argument(
        "--interval", type=int, default=300,
        help="Sample interval in seconds (default: 300)"
    )

    args = parser.parse_args()
    providers = parse_providers(args.providers)
    db_path = args.db.expanduser() if args.db is not None else DEFAULT_DB_PATH

    if args.cmd == "sample":
        cmd_sample(providers, db_path)
    elif args.cmd == "status":
        cmd_status(providers)
    elif args.cmd == "forecast":
        cmd_forecast(providers, db_path)
    elif args.cmd in ("list", "cat"):
        cmd_list(providers, db_path, limit=args.limit, hours=args.hours, as_json=args.json, as_csv=args.csv)
    elif args.cmd == "watch":
        cmd_watch(providers, db_path, args.interval)
    else:
        cmd_status(providers)


if __name__ == "__main__":
    main()
