"""Unit tests for the Harborlight strategy logic (stdlib unittest)."""

import unittest
from datetime import datetime, timezone

import strategy as st


def series(start: float, step: float, n: int = 180) -> list[float]:
    return [start * (1.0 + step) ** i for i in range(n)]


def bars(closes: list[float]):
    highs = [c * 1.0004 for c in closes]
    lows = [c * 0.9996 for c in closes]
    return closes, highs, lows


class SignalTests(unittest.TestCase):
    def test_steady_uptrend_is_momentum(self):
        # Noisy uptrend: +0.045% up bars, -0.04% down bars, net rising.
        closes = [100.0]
        for i in range(179):
            closes.append(closes[-1] * (1.00045 if i % 3 else 0.9996))
        closes, highs, lows = bars(closes)
        sig = st.evaluate(closes, highs, lows)
        self.assertEqual(sig.kind, "momentum")
        self.assertGreater(sig.score, 0.3)

    def test_flat_market_no_trade(self):
        closes, highs, lows = bars([100.0] * 180)
        sig = st.evaluate(closes, highs, lows)
        self.assertEqual(sig.score, 0.0)

    def test_downtrend_no_long(self):
        closes, highs, lows = bars(series(100.0, -0.0004))
        sig = st.evaluate(closes, highs, lows)
        self.assertEqual(sig.score, 0.0)

    def test_blowoff_not_chased(self):
        closes, highs, lows = bars(series(100.0, 0.0012))
        sig = st.evaluate(closes, highs, lows)
        self.assertNotEqual(sig.kind, "momentum")


class SizingTests(unittest.TestCase):
    def _sig(self, score=0.8, kind="momentum"):
        return st.Signal(score, kind, "t", 1.0, 1.0, 55.0, 0.004, 0.01, 0.001)

    def test_base_size_in_band(self):
        frac = st.position_frac(self._sig(), 100000.0, 100000.0, 0.0)
        self.assertGreaterEqual(frac, 0.02)
        self.assertLessEqual(frac, st.MAX_FRAC)

    def test_gross_cap_blocks(self):
        frac = st.position_frac(self._sig(), 100000.0, 100000.0, 0.085)
        self.assertEqual(frac, 0.0)

    def test_drawdown_halt(self):
        frac = st.position_frac(self._sig(), 98900.0, 100000.0, 0.0)
        self.assertEqual(frac, 0.0)

    def test_dip_is_smaller(self):
        mom = st.position_frac(self._sig(0.5, "momentum"), 100000.0, 100000.0, 0.0)
        dip = st.position_frac(self._sig(0.5, "dip"), 100000.0, 100000.0, 0.0)
        self.assertLess(dip, mom)


class ExitTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
        self.sig = st.Signal(0.5, "momentum", "t", 101.0, 100.0, 55.0,
                             0.004, 0.01, 0.001)

    def test_take_profit(self):
        self.assertIn("take profit",
                      st.exit_reason(100.0, 101.0, 100.95, 30, self.sig, self.now))

    def test_stop_loss(self):
        self.assertIn("stop loss",
                      st.exit_reason(100.0, 100.2, 99.4, 30, self.sig, self.now))

    def test_trailing_stop(self):
        reason = st.exit_reason(100.0, 100.8, 100.4, 60, self.sig, self.now)
        self.assertIn("trailing", reason)

    def test_hold_inside_band(self):
        self.assertIsNone(
            st.exit_reason(100.0, 100.3, 100.2, 30, self.sig, self.now))

    def test_flat_at_split(self):
        split = datetime(2026, 12, 22, 23, 50, tzinfo=timezone.utc)
        self.assertIn("flat",
                      st.exit_reason(100.0, 100.2, 100.1, 30, self.sig, split))

    def test_flat_before_deadline(self):
        late = datetime(2026, 12, 23, 11, 30, tzinfo=timezone.utc)
        self.assertIn("flat",
                      st.exit_reason(100.0, 100.2, 100.1, 30, self.sig, late))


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
