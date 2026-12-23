"""Portfolio backtest on public 1-minute bars (Coinbase public candles).

Simulates the strategy.py logic the live bot runs: staged tranche entries
toward per-symbol targets, sliced exits, take-profit trim, trailing stop,
drawdown brake and gate pacing/chase, with a 10 bps per-side fee on every
tranche/slice notional. Steps every 1-minute bar across BTC/ETH/SOL.

This is a mechanics and sizing check on the actual race window, not a
promise of live performance: venue fills, spread and the remaining hours
will differ.

Usage:
  python3 backtest.py              # full race window to now, equity 100k
  python3 backtest.py --split2     # split 2 only, from 99,991.10 with the
                                   # live gate state (6 fills, 8 accepted
                                   # orders, 0 tagged with the new commit)
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import strategy as st

SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]


def fetch(pair: str, start: datetime, end: datetime) -> list:
    """Coinbase 1m candles [time, open, high, low, close], oldest first."""
    rows = {}
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(minutes=290), end)
        url = ("https://api.exchange.coinbase.com/products/" + pair
               + "/candles?granularity=60&start="
               + cur.strftime("%Y-%m-%dT%H:%M:%SZ") + "&end="
               + nxt.strftime("%Y-%m-%dT%H:%M:%SZ"))
        data = []
        for _ in range(4):
            r = subprocess.run(["curl", "-sS", "-m", "30", "-H",
                                "User-Agent: harborlight-backtest", url],
                               capture_output=True, text=True, timeout=60)
            try:
                data = json.loads(r.stdout)
                if isinstance(data, list) and data:
                    break
            except Exception:
                data = []
            time.sleep(2)
        for k in data:
            rows[int(k[0])] = [int(k[0]), float(k[3]), float(k[2]),
                               float(k[1]), float(k[4])]
        cur = nxt
        time.sleep(0.3)
    return [rows[t] for t in sorted(rows)]


def simulate(data: dict, start_ts: int, equity0: float,
             fills0: int, tagged0: int, total0: int) -> dict:
    series = {}
    for sym, rows in data.items():
        series[sym] = {r[0]: r for r in rows}
    times = sorted(set.intersection(*[set(series[s]) for s in SYMBOLS]))
    times = [t for t in times if t >= start_ts - 180 * 60]
    cash = equity0
    start_equity = equity0
    positions = {}   # sym -> dict(qty, entry, peak, entry_ts, tp_done, gate_ts)
    cooldown_until = {}
    fills, tagged, total = fills0, tagged0, total0
    orders = 0
    cycles = 0
    peak_equity = equity0
    max_dd = 0.0
    equity_at_split = None
    last_equity = equity0

    def price_at(sym, t):
        return series[sym][t][4]

    def equity_at(t):
        return cash + sum(p["qty"] * price_at(s, t)
                          for s, p in positions.items())

    def buy(sym, t, notional):
        nonlocal cash, fills, tagged, total, orders
        price = price_at(sym, t)
        fee = notional * st.FEE_PER_SIDE
        qty = (notional - fee) / price
        cash -= notional
        fills += 1
        tagged += 1
        total += 1
        orders += 1
        return qty, price

    def sell(sym, t, qty):
        nonlocal cash, fills, tagged, total, orders
        price = price_at(sym, t)
        notional = qty * price
        slices = max(1, min(20, int(math.ceil(notional / st.TRANCHE_USD))))
        cash += notional * (1.0 - st.FEE_PER_SIDE)
        fills += slices
        tagged += slices
        total += slices
        orders += slices
        return price

    for idx, t in enumerate(times):
        now = datetime.fromtimestamp(t, timezone.utc)
        if t < start_ts:
            continue
        equity = equity_at(t)
        last_equity = equity
        peak_equity = max(peak_equity, equity)
        max_dd = max(max_dd, 1.0 - equity / peak_equity)
        if equity_at_split is None and now >= st.SPLIT_AT:
            equity_at_split = equity
        signals, prices = {}, {}
        for sym in SYMBOLS:
            rows = [series[sym][tt] for tt in times[max(0, idx - 179):idx + 1]]
            closes = [r[4] for r in rows]
            signals[sym] = st.evaluate(closes, [r[2] for r in rows],
                                       [r[3] for r in rows])
            prices[sym] = closes[-1]
        mode = st.gate_mode(now, fills, tagged, total)
        shortfall = st.gate_shortfall(fills, tagged, total)
        gross = sum(p["qty"] * prices[s] for s, p in positions.items()) / equity

        for sym in list(positions):
            p = positions[sym]
            price = prices[sym]
            p["peak"] = max(p["peak"], price)
            ret = price / p["entry"] - 1.0
            age = (t - p["entry_ts"]) / 60.0
            reason = st.exit_reason(p["entry"], p["peak"], price, age,
                                    signals[sym], now, p["tp_done"])
            if not reason and p.get("gate_ts") and (
                    ret >= 0.0022 or (t - p["gate_ts"]) / 60.0 >= 12.0):
                reason = "gate exit"
            if reason:
                sell(sym, t, p["qty"])
                del positions[sym]
                cycles += 1
                if ret > 0:
                    cooldown = st.COOLDOWN_WIN_MIN
                elif "stop loss" in reason or "trend break" in reason:
                    cooldown = st.COOLDOWN_MIN
                else:
                    cooldown = 8
                cooldown_until[sym] = t + cooldown * 60
                continue
            if st.tp_trim_due(ret, p["tp_done"]):
                sell(sym, t, p["qty"] * 0.5)
                p["qty"] *= 0.5
                p["tp_done"] = True
        equity = equity_at(t)
        gross = sum(p["qty"] * prices[s] for s, p in positions.items()) / equity

        if st.entries_open(now, shortfall):
            brake = st.brake_multiplier(equity, start_equity)
            for sym in sorted(SYMBOLS, key=lambda s: -signals[s].score):
                sig = signals[sym]
                min_score = (st.ADD_MIN_SCORE if sym in positions
                             else st.OPEN_MIN_SCORE)
                if mode == "pace":
                    min_score = min(min_score, 0.25)
                if sig.score < min_score or brake <= 0:
                    continue
                if sym not in positions and t < cooldown_until.get(sym, 0):
                    continue
                cur_frac = (positions[sym]["qty"] * prices[sym] / equity
                            if sym in positions else 0.0)
                ret_vs = (prices[sym] / positions[sym]["entry"] - 1.0
                          if sym in positions else 0.0)
                target = st.target_frac(sig, equity, start_equity,
                                        max(0.0, gross - cur_frac), ret_vs)
                if mode == "pace" and sig.score >= 0.25 and target < 0.15:
                    target = min(0.15, st.GROSS_CAP - max(0.0, gross - cur_frac))
                if (sym in positions
                        and t - positions[sym].get("last_add", 0)
                        < st.ADD_CADENCE_MIN * 60):
                    continue
                size = st.tranche_notional(sig, equity, cur_frac, target,
                                           ret_vs, gate_chase=(mode == "chase"))
                if size <= 0 or size > cash:
                    continue
                qty, fill_price = buy(sym, t, size)
                if sym in positions:
                    p = positions[sym]
                    old = p["qty"] * p["entry"]
                    p["entry"] = (old + qty * fill_price) / (p["qty"] + qty)
                    p["qty"] += qty
                    p["peak"] = max(p["peak"], fill_price)
                    p["last_add"] = t
                else:
                    positions[sym] = {"qty": qty, "entry": fill_price,
                                      "peak": fill_price, "entry_ts": t,
                                      "tp_done": False, "gate_ts": 0,
                                      "last_add": t}
                gross += size / equity

        shortfall = st.gate_shortfall(fills, tagged, total)
        if mode == "chase" and shortfall > 0 and now < st.FLAT_BY:
            minutes_left = max(1.0, (st.FLAT_BY - now).total_seconds() / 60.0)
            per_tick = int(math.ceil(shortfall / max(1.0, minutes_left - 5.0)))
            for _chase in range(max(1, min(3, per_tick))):
                if st.gate_shortfall(fills, tagged, total) <= 0:
                    break
                acted = False
                for sym in list(positions):
                    p = positions[sym]
                    ret = prices[sym] / p["entry"] - 1.0
                    if ret > -0.002:
                        slice_qty = min(p["qty"],
                                        st.GATE_TRANCHE_USD / prices[sym])
                        sell(sym, t, slice_qty)
                        p["qty"] -= slice_qty
                        if p["qty"] * prices[sym] < 10:
                            del positions[sym]
                        acted = True
                        break
                if not acted and now < st.GATE_BUY_STOP:
                    sym = max(SYMBOLS, key=lambda s: signals[s].mom15)
                    if gross < st.GROSS_CAP and cash >= st.GATE_TRANCHE_USD:
                        qty, fill_price = buy(sym, t, st.GATE_TRANCHE_USD)
                        if sym in positions:
                            p = positions[sym]
                            old = p["qty"] * p["entry"]
                            p["entry"] = ((old + qty * fill_price)
                                          / (p["qty"] + qty))
                            p["qty"] += qty
                            p["gate_ts"] = t
                        else:
                            positions[sym] = {"qty": qty, "entry": fill_price,
                                              "peak": fill_price,
                                              "entry_ts": t,
                                              "tp_done": False, "gate_ts": t,
                                              "last_add": t}
                        gross += st.GATE_TRANCHE_USD / equity
                    else:
                        break
                elif not acted:
                    break

    final = last_equity
    split_returns = []
    if equity_at_split is not None and start_ts < int(st.SPLIT_AT.timestamp()):
        split_returns = [equity_at_split / equity0 - 1.0,
                         final / equity_at_split - 1.0]
    else:
        split_returns = [final / equity0 - 1.0]
    return {"start_equity": round(equity0, 2),
            "final_equity": round(final, 2),
            "profit": round(final - equity0, 2),
            "split_returns_pct": [round(r * 100, 4) for r in split_returns],
            "mppm_gamma10": round(st.mppm_gamma10(split_returns), 4),
            "max_dd_pct": round(max_dd * 100, 4),
            "orders": orders, "cycles": cycles,
            "fills": fills, "tagged": tagged, "total_accepted": total,
            "tagged_ratio": round(tagged / total, 4) if total else 0.0,
            "open_at_end": sorted(positions)}


if __name__ == "__main__":
    split2 = "--split2" in sys.argv
    end = datetime.now(timezone.utc)
    warm = st.RACE_START - timedelta(hours=2)
    data = {sym: fetch(sym, warm, end) for sym in SYMBOLS}
    if split2:
        result = simulate(data, int(st.SPLIT_AT.timestamp()), 99991.10,
                          fills0=6, tagged0=0, total0=8)
        result["mode"] = "split2-from-live-state"
    else:
        result = simulate(data, int(st.RACE_START.timestamp()), 100000.0,
                          fills0=0, tagged0=0, total0=0)
        result["mode"] = "full-race-window"
    print(json.dumps(result, indent=2))
