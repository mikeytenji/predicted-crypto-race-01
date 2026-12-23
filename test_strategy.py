"""Unit tests for the Harborlight rescue strategy logic (stdlib unittest)."""

import unittest
from datetime import datetime, timezone

import strategy as st


def series(start: float, step: float, n: int = 180) -> list[float]:
    return [start * (1.0 + step) ** i for i in range(n)]


def bars(closes: list[float]):
    highs = [c * 1.0004 for c in closes]
    lows = [c * 0.9996 for c in closes]
    return closes, highs, lows


def dip_series() -> list[float]:
    # Noisy slide, then a stabilising lift off the low (mixed bars so RSI
    # stays washed out instead of pinning at 100 like a straight line).
    closes = [100.0]
    for i in range(143):
        closes.append(closes[-1] * (1.0003 if i % 2 else 0.9998))
    for i in range(22):
        closes.append(closes[-1] * (0.9980 if i % 3 else 1.0003))
    # Final washout bars, then an early lift: RSI is still washed out
    # because the 14-bar window still holds the slide.
    for f in (0.9986, 0.9989, 0.9984, 0.9992, 0.9987, 0.9995,
              1.0010, 0.9995, 1.0012, 0.9998, 1.0010, 0.9996,
              1.0009, 1.0000):
        closes.append(closes[-1] * f)
    return closes


class SignalTests(unittest.TestCase):
    def test_steady_uptrend_is_momentum(self):
        closes = [100.0]
        for i in range(179):
            closes.append(closes[-1] * (1.00045 if i % 3 else 0.9996))
        closes, highs, lows = bars(closes)
        sig = st.evaluate(closes, highs, lows)
        self.assertEqual(sig.kind, "momentum")
        self.assertGreater(sig.score, 0.3)

    def test_flat_market_no_trade(self):
        closes, highs, lows = bars([100.0] * 180)
        self.assertEqual(st.evaluate(closes, highs, lows).score, 0.0)

    def test_freefall_no_long(self):
        closes, highs, lows = bars(series(100.0, -0.0006))
        self.assertEqual(st.evaluate(closes, highs, lows).score, 0.0)

    def test_blowoff_not_chased(self):
        closes, highs, lows = bars(series(100.0, 0.0012))
        self.assertNotEqual(st.evaluate(closes, highs, lows).kind, "momentum")

    def test_dip_reversal_detected(self):
        closes, highs, lows = bars(dip_series())
        sig = st.evaluate(closes, highs, lows)
        self.assertIn(sig.kind, ("dip", "recovery"))
        self.assertGreater(sig.score, 0.25)

    def test_insufficient_history(self):
        self.assertEqual(st.evaluate([100.0] * 50, [], []).score, 0.0)


class SizingTests(unittest.TestCase):
    def _sig(self, score=0.8, kind="momentum"):
        return st.Signal(score, kind, "t", 101.0, 100.0, 55.0,
                         0.002, 0.004, 0.01, 0.001)

    def test_momentum_target_paid_zone(self):
        # Unconfirmed momentum starts modest; confirmed reaches paid zone.
        start = st.target_frac(self._sig(), 100000.0, 100000.0, 0.0, 0.0)
        self.assertLess(start, 0.25)
        target = st.target_frac(self._sig(), 100000.0, 100000.0, 0.0, 0.004)
        self.assertGreaterEqual(target, 0.40)
        self.assertLessEqual(target, st.PER_SYMBOL_CAP)

    def test_gross_cap_binds(self):
        target = st.target_frac(self._sig(), 100000.0, 100000.0, 0.80, 0.004)
        self.assertAlmostEqual(target, 0.12, places=6)

    def test_dip_starts_small_expands_on_confirmation(self):
        small = st.target_frac(self._sig(0.8, "dip"), 100000.0, 100000.0,
                               0.0, 0.0)
        big = st.target_frac(self._sig(0.8, "dip"), 100000.0, 100000.0,
                             0.0, 0.004)
        self.assertLess(small, 0.21)
        self.assertGreater(big, 0.33)

    def test_brake_steps(self):
        self.assertEqual(st.brake_multiplier(100000.0, 100000.0), 1.0)
        self.assertEqual(st.brake_multiplier(99650.0, 100000.0), 0.65)
        self.assertEqual(st.brake_multiplier(99400.0, 100000.0), 0.40)
        self.assertEqual(st.brake_multiplier(99150.0, 100000.0), 0.0)
        halted = st.target_frac(self._sig(), 99150.0, 100000.0, 0.0, 0.0)
        self.assertEqual(halted, 0.0)

    def test_tranche_sizes(self):
        strong = st.tranche_notional(self._sig(0.8), 100000.0, 0.0, 0.45, 0.0)
        self.assertEqual(strong, st.TRANCHE_FIRST_STRONG)
        add = st.tranche_notional(self._sig(0.8), 100000.0, 0.10, 0.45, 0.001)
        self.assertEqual(add, st.TRANCHE_USD)
        done = st.tranche_notional(self._sig(0.8), 100000.0, 0.45, 0.45, 0.001)
        self.assertEqual(done, 0.0)

    def test_no_pyramid_into_bleeding_position(self):
        size = st.tranche_notional(self._sig(0.8), 100000.0, 0.20, 0.45,
                                   -0.004)
        self.assertEqual(size, 0.0)


class ExitTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 23, 8, 0, tzinfo=timezone.utc)
        self.sig = st.Signal(0.5, "momentum", "t", 101.0, 100.0, 55.0,
                             0.002, 0.004, 0.01, 0.001)

    def test_hard_take_profit(self):
        self.assertIn("hard take profit",
                      st.exit_reason(100.0, 102.5, 102.5, 30,
                                     self.sig, self.now))

    def test_tp_trim_once(self):
        self.assertTrue(st.tp_trim_due(0.0145, False))
        self.assertFalse(st.tp_trim_due(0.0145, True))
        self.assertFalse(st.tp_trim_due(0.0100, False))

    def test_stop_loss(self):
        self.assertIn("stop loss",
                      st.exit_reason(100.0, 100.2, 99.4, 30,
                                     self.sig, self.now))

    def test_trailing_stop(self):
        reason = st.exit_reason(100.0, 100.9, 100.45, 60, self.sig, self.now)
        self.assertIn("trailing", reason)

    def test_breakeven_lock(self):
        reason = st.exit_reason(100.0, 100.65, 100.05, 60, self.sig, self.now)
        self.assertIn("breakeven", reason)

    def test_hold_inside_band(self):
        self.assertIsNone(
            st.exit_reason(100.0, 100.3, 100.2, 30, self.sig, self.now))

    def test_flat_before_deadline(self):
        late = datetime(2026, 12, 23, 11, 25, tzinfo=timezone.utc)
        self.assertIn("flat",
                      st.exit_reason(100.0, 100.2, 100.1, 30, self.sig, late))

    def test_entries_stop_and_gate_exception(self):
        late = datetime(2026, 12, 23, 10, 45, tzinfo=timezone.utc)
        self.assertFalse(st.entries_open(late, 0))
        self.assertTrue(st.entries_open(late, 5))
        flat = datetime(2026, 12, 23, 11, 25, tzinfo=timezone.utc)
        self.assertFalse(st.entries_open(flat, 5))


class GateTests(unittest.TestCase):
    def test_tagged_needed_from_live_state(self):
        # 8 old accepted, 0 with the new commit: 85% target needs 46.
        self.assertEqual(st.tagged_orders_needed(0, 8), 46)
        self.assertEqual(st.tagged_orders_needed(40, 48), 6)
        self.assertEqual(st.tagged_orders_needed(46, 54), 0)

    def test_shortfall_covers_fills(self):
        self.assertEqual(st.gate_shortfall(6, 46, 54), 8)
        self.assertEqual(st.gate_shortfall(14, 46, 54), 0)

    def test_gate_modes(self):
        pace_at = datetime(2026, 12, 23, 9, 30, tzinfo=timezone.utc)
        self.assertEqual(st.gate_mode(pace_at, 6, 10, 18), "pace")
        chase_at = datetime(2026, 12, 23, 10, 45, tzinfo=timezone.utc)
        self.assertEqual(st.gate_mode(chase_at, 6, 10, 18), "chase")
        self.assertIsNone(st.gate_mode(chase_at, 20, 50, 58))
        early = datetime(2026, 12, 23, 6, 30, tzinfo=timezone.utc)
        self.assertIsNone(st.gate_mode(early, 6, 0, 8))


class MppmTests(unittest.TestCase):
    def test_cash_par_is_zero(self):
        self.assertAlmostEqual(st.mppm_gamma10([0.0, 0.0]), 0.0, places=9)

    def test_steady_beats_lottery(self):
        steady = st.mppm_gamma10([0.004, 0.004])
        lottery = st.mppm_gamma10([0.020, -0.011])
        self.assertGreater(steady, lottery)

    def test_loss_split_punished(self):
        self.assertLess(st.mppm_gamma10([0.004, -0.004]), 0.0)

    def test_ruin_floor(self):
        self.assertEqual(st.mppm_gamma10([-1.0, 0.0]), -100.0)


if __name__ == "__main__":
    unittest.main()
