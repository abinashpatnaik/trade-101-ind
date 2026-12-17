#!/usr/bin/env python3
"""
Live-month replay reproduction check (Phase 1 chunk 3 gate).

Replays one calendar month of US 5m bars for every symbol the live bot
actually traded that month, through agents.backtest_sim.replay (live
DecisionEngine + shared exit_logic + Phase 0 gates), and compares the
simulated exit-reason mix against the live mix from the trades table.

This is an ANALYSIS script, not a unit test: it needs real bars.
Locally (no Alpaca keys / no bar cache) it will report exactly what is
missing instead of fabricating a comparison. On the server, where the
trainer/vetting containers have APCA keys and the research bar cache:

    TRADING_MARKET=US python scripts/replay_live_month.py \
        --trades-csv /path/to/trading_US/trades.csv --month 2026-11

Offline alternative: --bars-dir DIR with one <SYMBOL>.csv per symbol
(Datetime,Open,High,Low,Close,Volume; tz-aware or America/New_York).

Caveats, stated plainly: the sim re-decides entries with TODAY's model
and thresholds, not the ones live that month, and single-symbol replay
has no cross-symbol daily-cap contention. The check is therefore about
exit-mix SHAPE (trailing vs stop vs EOD proportions), not exact trade
reproduction. Tolerance: each major reason's share within 15pp of live.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pandas as pd


def live_mix(trades_csv: str, month: str) -> tuple[Counter, list[str]]:
    df = pd.read_csv(trades_csv)
    df = df[df["date"].astype(str).str.startswith(month)]
    sells = df[df["action"].astype(str).str.upper() == "SELL"]
    mix = Counter(sells["exit_reason"].fillna("UNKNOWN").astype(str))
    symbols = sorted(df["symbol"].dropna().unique().tolist())
    return mix, symbols


def load_bars(symbol: str, month: str, bars_dir: str | None):
    start = datetime.strptime(month + "-01", "%Y-%m-%d")
    end = (start + timedelta(days=32)).replace(day=1)
    if bars_dir:
        path = os.path.join(bars_dir, f"{symbol}.csv")
        if not os.path.exists(path):
            return None, f"no bars file {path}"
        df = pd.read_csv(path, index_col=0, parse_dates=True)
        if df.index.tz is None:
            df.index = df.index.tz_localize("America/New_York")
        # Warmup: keep 2 sessions before the month for indicators.
        return df[(df.index >= pd.Timestamp(start, tz="America/New_York")
                   - pd.Timedelta(days=4))
                  & (df.index < pd.Timestamp(end, tz="America/New_York"))], None
    try:
        from research.data import BarSource
        src = BarSource("US")
        df = src.bars_5m(symbol, start - timedelta(days=4), end)
    except Exception as exc:  # missing keys, network, cache miss
        return None, f"BarSource failed for {symbol}: {exc}"
    if df is None or df.empty:
        return None, f"no bars returned for {symbol} (keys/cache?)"
    return df, None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--trades-csv", required=True)
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--bars-dir", default=None)
    ap.add_argument("--account-value", type=float, default=100.0)
    args = ap.parse_args()

    if os.getenv("TRADING_MARKET", "IN").upper() != "US":
        print("Set TRADING_MARKET=US so config/decision gates match live US.")
        return 2

    mix, symbols = live_mix(args.trades_csv, args.month)
    total_live = sum(mix.values())
    print(f"Live {args.month}: {total_live} sells across {len(symbols)} symbols")
    for reason, n in mix.most_common():
        print(f"  {reason:18s} {n:4d}  {n / total_live:6.1%}" if total_live
              else f"  {reason:18s} {n:4d}")
    if not symbols:
        print("No live trades that month — nothing to reproduce.")
        return 2

    from agents.backtest_sim import SimParams, replay
    from ai_validator import AIValidator
    from decision_engine import DecisionEngine
    from trend_engine import TrendEngine

    de, te, ai = DecisionEngine(), TrendEngine(), AIValidator()
    if ai.model_day is None:
        print("ML day model not loaded — replay would fail closed / test "
              "the wrong system. Run where data/ml_validator_model_US_day.pkl "
              "exists (server).")
        return 2
    params = SimParams(account_value=args.account_value)

    sim_mix: Counter = Counter()
    missing = []
    for symbol in symbols:
        bars, err = load_bars(symbol, args.month, args.bars_dir)
        if err:
            missing.append(err)
            continue
        result = replay(symbol, bars, de, te, params, ai)
        if result.error:
            missing.append(f"{symbol}: replay error {result.error}")
            continue
        sim_mix.update(result.exit_reason_counts)
        print(f"  {symbol}: {result.n_trades} sim trades "
              f"{dict(result.exit_reason_counts)}")

    if missing:
        print("\nMissing inputs (comparison incomplete):")
        for m in missing:
            print(f"  - {m}")
    total_sim = sum(sim_mix.values())
    if not total_sim:
        print("\nNo simulated trades — cannot compare mixes. "
              "Bars/model above are what's missing.")
        return 2

    print(f"\nSimulated: {total_sim} trades")
    ok = True
    for reason in sorted(set(mix) | set(sim_mix)):
        live_share = mix.get(reason, 0) / total_live if total_live else 0.0
        sim_share = sim_mix.get(reason, 0) / total_sim
        flag = ""
        if live_share >= 0.10 and abs(sim_share - live_share) > 0.15:
            flag = "  <-- outside 15pp tolerance"
            ok = False
        print(f"  {reason:18s} live {live_share:6.1%}  sim {sim_share:6.1%}{flag}")
    print("\nVERDICT:", "within tolerance" if ok else "OUTSIDE tolerance")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
