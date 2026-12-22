"""Harborlight steady crypto strategy: pure signal, sizing and exit logic.

Design target is annualized MPPM with gamma=10 over two 12-hour UTC splits.
That objective punishes variance roughly (gamma/2) * sigma^2 and punishes a
losing split convexly, so this module deliberately prefers:
  * small positions (about 2-3.5% of equity per symbol, 9% gross cap),
  * long-only spot-style exposure (no leverage, no liquidation path),
  * entries only when multi-horizon momentum clears a fee-aware hurdle,
  * asymmetric exits (take profit wider than stop loss, trailing lock-in),
  * flat book around the UTC split and before the deadline, so a gain made
    in one split is not handed back as variance in the next.

Everything here is pure and unit-testable: no network, no clock reads except
through the explicit ``now`` argument, no hidden state.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

# --- race clock (UTC) -------------------------------------------------------
RACE_START = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
SPLIT_AT = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
RACE_END = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)

# --- risk constants ---------------------------------------------------------
BASE_FRAC = 0.025          # base position size, fraction of equity
MIN_FRAC = 0.012           # smallest position worth the fees
MAX_FRAC = 0.035           # per-symbol cap
GROSS_CAP = 0.09           # total long exposure cap across symbols
FEE_PER_SIDE = 0.0010      # assumed 10 bps per side; hurdle uses round trip
TAKE_PROFIT = 0.0090       # +0.90% locks in a win well above round-trip fees
STOP_LOSS = 0.0055         # -0.55% cuts a loser before it dents a split
TRAIL_ARM = 0.0060         # trailing stop arms after +0.60%
TRAIL_GAP = 0.0035         # ... and exits 0.35% below the peak
MAX_HOLD_MIN = 240         # 4h time stop: stale momentum is not an edge
COOLDOWN_MIN = 15          # per-symbol pause after an exit
DRAWDOWN_HALVE = 0.005     # equity -0.5% from start: halve new sizes
DRAWDOWN_HALT = 0.010      # equity -1.0% from start: no new entries at all


@dataclass
class Signal:
    score: float        # 0..1 strength of the long setup
    kind: str           # "momentum", "dip", or "none"
    reason: str
    ema_fast: float
    ema_slow: float
    rsi: float
    mom30: float        # 30-bar return
    mom90: float        # 90-bar return
    atr_pct: float      # average true range as fraction of price


def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        else:
            losses -= delta
    if losses == 0.0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def atr_pct(highs: list[float], lows: list[float], closes: list[float],
            period: int = 14) -> float:
    n = min(len(highs), len(lows), len(closes))
    if n <= period or closes[-1] <= 0:
        return 0.0
    ranges = []
    for i in range(n - period, n):
        tr = max(highs[i] - lows[i],
                 abs(highs[i] - closes[i - 1]),
                 abs(lows[i] - closes[i - 1]))
        ranges.append(tr)
    return (sum(ranges) / len(ranges)) / closes[-1]


def evaluate(closes: list[float], highs: list[float],
             lows: list[float]) -> Signal:
    """Score a long setup from 1-minute bars (oldest first)."""
    if len(closes) < 100 or closes[-1] <= 0:
        return Signal(0.0, "none", "insufficient history", 0.0, 0.0, 50.0,
                      0.0, 0.0, 0.0)
    price = closes[-1]
    fast = ema(closes[-60:], 12)
    slow = ema(closes[-120:], 36)
    r = rsi(closes)
    mom30 = price / closes[-31] - 1.0
    mom90 = price / closes[-91] - 1.0
    atr = atr_pct(highs, lows, closes)
    hurdle = 2.0 * FEE_PER_SIDE  # round-trip fees the move must clear

    # Momentum setup: trend up on both horizons, not yet overextended.
    if (fast > slow and price > slow and hurdle < mom30 < 0.010
            and price / fast - 1.0 < 0.0035
            and mom90 > 0.0 and 48.0 <= r <= 72.0 and atr < 0.0025):
        trend = min(1.0, (fast / slow - 1.0) / 0.004)
        thrust = min(1.0, mom30 / 0.008)
        calm = 1.0 - min(1.0, atr / 0.0025)
        score = 0.45 * trend + 0.35 * thrust + 0.20 * calm
        return Signal(round(score, 4), "momentum",
                      "ema12>ema36 mom30=%.4f rsi=%.1f atr=%.4f"
                      % (mom30, r, atr),
                      fast, slow, r, mom30, mom90, atr)

    # Dip setup: orderly pullback inside a still-rising slow trend, with the
    # fast average already turning back up. Half size is applied by sizing.
    dip_depth = price / slow - 1.0
    fast_prev = ema(closes[-61:-1], 12)
    if (-0.012 < dip_depth < -0.004 and mom90 > 0.0 and r < 42.0
            and fast > fast_prev and atr < 0.0025):
        score = 0.35 + min(0.3, abs(dip_depth) / 0.012 * 0.3)
        return Signal(round(score, 4), "dip",
                      "dip depth=%.4f rsi=%.1f mom90=%.4f"
                      % (dip_depth, r, mom90),
                      fast, slow, r, mom30, mom90, atr)

    return Signal(0.0, "none",
                  "no setup mom30=%.4f mom90=%.4f rsi=%.1f atr=%.4f"
                  % (mom30, mom90, r, atr),
                  fast, slow, r, mom30, mom90, atr)


def position_frac(signal: Signal, equity: float, start_equity: float,
                  gross_open_frac: float) -> float:
    """Equity fraction to allocate, honouring caps and the drawdown guard."""
    if signal.score <= 0.0 or equity <= 0.0:
        return 0.0
    if start_equity > 0 and equity < start_equity * (1.0 - DRAWDOWN_HALT):
        return 0.0
    frac = BASE_FRAC * (0.7 + 0.7 * signal.score)
    if signal.kind == "dip":
        frac *= 0.55
    if start_equity > 0 and equity < start_equity * (1.0 - DRAWDOWN_HALVE):
        frac *= 0.5
    frac = min(frac, MAX_FRAC)
    room = GROSS_CAP - gross_open_frac
    frac = min(frac, room)
    if frac < MIN_FRAC:
        return 0.0
    return round(frac, 6)


def flat_window(now: datetime) -> str | None:
    """Return why the book must be flat at ``now``, or None to trade."""
    if now >= RACE_END - timedelta(minutes=40):
        return "deadline lock-in"
    if SPLIT_AT - timedelta(minutes=15) <= now < SPLIT_AT + timedelta(minutes=15):
        return "utc split"
    return None


def entries_open(now: datetime, fills_so_far: int) -> bool:
    """New entries allowed? Near the deadline only to reach the fill gate."""
    if now < RACE_START or now >= RACE_END:
        return False
    if flat_window(now):
        return False
    if now >= RACE_END - timedelta(minutes=90) and fills_so_far >= 14:
        return False
    return True


def exit_reason(entry_price: float, peak_price: float, price: float,
                age_min: float, signal: Signal, now: datetime) -> str | None:
    """Decide whether an open long should be closed, and why."""
    if entry_price <= 0 or price <= 0:
        return None
    if flat_window(now):
        return "flat: " + str(flat_window(now))
    ret = price / entry_price - 1.0
    peak_ret = peak_price / entry_price - 1.0 if peak_price > 0 else ret
    if ret >= TAKE_PROFIT:
        return "take profit %.4f" % ret
    if ret <= -STOP_LOSS:
        return "stop loss %.4f" % ret
    if peak_ret >= TRAIL_ARM and price <= peak_price * (1.0 - TRAIL_GAP):
        return "trailing stop peak=%.4f ret=%.4f" % (peak_ret, ret)
    if age_min >= MAX_HOLD_MIN:
        return "time stop %.0fmin ret=%.4f" % (age_min, ret)
    # Trend clearly broken: fast average below slow with negative thrust.
    if (age_min >= 20 and signal.ema_fast > 0
            and signal.ema_fast < signal.ema_slow and signal.mom30 < -0.002):
        return "trend break ret=%.4f" % ret
    return None


def mppm_gamma10(split_returns: list[float]) -> float:
    """Annualized MPPM(gamma=10) for the given split returns (rf=0)."""
    if not split_returns:
        return 0.0
    gamma = 10.0
    total = 0.0
    for r in split_returns:
        if 1.0 + r <= 0.0:
            return -100.0
        total += (1.0 + r) ** (1.0 - gamma)
    mean_g = total / len(split_returns)
    return (365.0 / (1.0 - gamma)) * math.log(mean_g)
