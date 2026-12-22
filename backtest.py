"""Offline sanity backtest on public 1-minute bars (Coinbase public candles).

Simulates the exact signal/sizing/exit functions from strategy.py with a
10 bps per-side fee assumption, stepping every 5 bars. This is a mechanics
check (fills, drawdown, fee drag), not a promise of live performance.

Usage: python3 backtest.py [BTC-USD ETH-USD SOL-USD]
"""

from __future__ import annotations

import json
import subprocess
import sys

import strategy as st
from datetime import datetime, timedelta, timezone


def fetch(pair: str) -> list:
    # Coinbase candles: [time, low, high, open, close, volume], newest first,
    # up to 300 one-minute bars per call. Returned oldest first as
    # [time, open, high, low, close] rows for the simulator below.
    url = ("https://api.exchange.coinbase.com/products/" + pair
           + "/candles?granularity=60")
    r = subprocess.run(["curl", "-sS", "-m", "30", "-H",
                        "User-Agent: harborlight-backtest", url],
                       capture_output=True, text=True, timeout=60)
    rows = json.loads(r.stdout)
    return [[k[0], k[3], k[2], k[1], k[4]] for k in reversed(rows)]


def simulate(pair: str) -> dict:
    rows = fetch(pair)
    closes = [float(k[4]) for k in rows]
    highs = [float(k[2]) for k in rows]
    lows = [float(k[3]) for k in rows]
    equity = 100000.0
    start = equity
    peak = equity
    max_dd = 0.0
    pos = None  # (entry_price, peak_price, entry_index)
    trades = 0
    wins = 0
    # A neutral clock far from split/deadline so flat windows never trigger.
    clock = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
    for i in range(150, len(closes), 5):
        window_c = closes[i - 179:i + 1] if i >= 179 else closes[:i + 1]
        window_h = highs[i - 179:i + 1] if i >= 179 else highs[:i + 1]
        window_l = lows[i - 179:i + 1] if i >= 179 else lows[:i + 1]
        sig = st.evaluate(window_c, window_h, window_l)
        price = closes[i]
        if pos is not None:
            entry, pk, since = pos
            pk = max(pk, price)
            reason = st.exit_reason(entry, pk, price, float(i - since),
                                    sig, clock)
            if reason:
                frac = pos_frac
                ret = price / entry - 1.0 - 2.0 * st.FEE_PER_SIDE
                equity *= 1.0 + frac * ret
                trades += 1
                if ret > 0:
                    wins += 1
                pos = None
            else:
                pos = (entry, pk, since)
        if pos is None and sig.score > 0:
            frac = st.position_frac(sig, equity, start, 0.0)
            if frac > 0:
                pos_frac = frac
                pos = (price, price, i)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1.0 - equity / peak)
    return {"pair": pair, "bars": len(closes), "trades": trades,
            "wins": wins, "return_pct": round((equity / start - 1.0) * 100, 4),
            "max_dd_pct": round(max_dd * 100, 4),
            "open_at_end": pos is not None}


if __name__ == "__main__":
    pairs = sys.argv[1:] or ["BTC-USD", "ETH-USD", "SOL-USD"]
    for pair in pairs:
        print(json.dumps(simulate(pair)))
