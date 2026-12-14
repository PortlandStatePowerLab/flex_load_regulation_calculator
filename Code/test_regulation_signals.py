"""Regression tests for synthetic signals, ACE replay, and calculator output."""
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import MagicMock, patch
import unittest

import numpy as np
import pandas as pd

import B2_Regulation as b2
import C4_Performance_Score as c4
import F1_Main as f1
import main


class SignalTests(unittest.TestCase):
    def replay(self, minutes, values, count, scale="window"):
        data = pd.DataFrame({
            "timestamp": pd.Timestamp("2025-01-01") + pd.to_timedelta(minutes, unit="min"),
            "ace": values,
        })
        grid = pd.date_range("2018-01-01 17:03", periods=count, freq="min")
        with patch.object(f1, "read_ace_data", return_value=data), redirect_stdout(StringIO()) as log:
            result = f1.read_ace_signal("test.csv", grid, pd.Timedelta(minutes=1), scale=scale)
        self.assertTrue(result.index.equals(grid))
        return result, log.getvalue()

    def test_common_scale(self):
        args = ([0, 1, 2], [-5, 10, 20])
        small, _ = self.replay(*args, 2, "file")
        full, _ = self.replay(*args, 3, "file")
        local, _ = self.replay(*args, 2)
        np.testing.assert_allclose(small, full.iloc[:2])
        np.testing.assert_allclose(local, [-.5, 1])
        self.assertEqual(small.attrs["ace"]["peak_mw"], 20)
        self.assertEqual(local.attrs["ace"]["peak_mw"], 10)

    def test_gap_warning_and_coarse_input(self):
        args = ([0, 1, 2, 10, 11], [0, .2, .4, .8, 1])
        result, log = self.replay(*args, 11, "file")
        self.assertIn("OCHRE_NOTICE", log)
        self.assertAlmostEqual(result.iloc[6], .6)
        self.assertNotIn("OCHRE_NOTICE", self.replay(*args, 3)[1])
        coarse, log = self.replay([0, 10, 20], [0, .5, 1], 21)
        self.assertNotIn("OCHRE_NOTICE", log)
        self.assertAlmostEqual(coarse.iloc[5], .25)

    def test_phase_and_inc(self):
        config = dict(Start="2018-01-01", Duration=2, t_res=1)
        for start in ("2018-01-02 17:03", "2018-01-02 18:19"):
            for mode, sign in [("both", 1), ("load_down", -1), ("load_up", 1)]:
                config["REGULATION_DIRECTION"] = mode
                wave = b2.load_reg_sig(config, 1/13, pd.Timestamp(start))
                self.assertEqual(wave.index[0], pd.Timestamp(start))
                self.assertEqual(wave.iloc[0], 0)
                self.assertAlmostEqual(wave.iloc[1], sign * np.sin(2*np.pi/13))

    def test_control_interval(self):
        config = dict(t_res=1, CONTROL_INTERVAL_STEPS=5)
        self.assertTrue(f1.control_period_warning(1/600, config))
        self.assertIsNone(f1.control_period_warning(1/660, config))

    def test_idle_samples(self):
        x = pd.Series([0., 0., -1., -.5])
        self.assertEqual(c4.active_tracking(x, x*0)["active_tracking_score"], 0)
        self.assertEqual(c4.active_tracking(x, x)["active_tracking_score"], 1)
        self.assertIsNone(c4.active_tracking(x*0, x)["active_tracking_score"])

    def test_excel_period_scores(self):
        sheet = MagicMock()
        cells = {}
        sheet.range.side_effect = lambda address: cells.setdefault(address, MagicMock())
        for periods, scores, expected in [
            ([30, 15, 5], [.72, .91, .8], [.72, .91, .8]),
            ([30, None, 5], [.8, .7], [.8, None, .7]),
            ([0, 15, 5], [None, 0], [None, None, 0]),
            ([None, 0, None], [], [None, None, None]),
        ]:
            for i, minutes in enumerate(periods, 17):
                sheet.range(f"C{i}").value = minutes
                sheet.range(f"B{i}").value = f"Reg Period {i-16}"
            slots = []
            main.read_regulation_frequencies(sheet, slots=slots)
            runs = [dict(performance_score=s, regulation_plot_path=None) for s in scores]
            main.write_Excel(sheet, dict(frequency_sweep=runs, output_folder="test",
                up_regulation_capacity_kw_per_device=1, down_regulation_capacity_kw_per_device=1),
                period_slots=slots)
            self.assertEqual(sheet.range("K39:K41").value, [[s] for s in expected])
            self.assertEqual(sheet.range("N31").value, max((s for s in scores if s is not None), default=None))

    def test_excel_labels(self):
        rows = main.period_rows([dict(period_minutes=20, performance_score=.75),
                                 dict(period_minutes=None, performance_score=None)])
        self.assertEqual(rows[0][:2], ["20 min - Pass", .75])
        self.assertEqual(rows[1][:2], ["Recorded ACE", "Unavailable"])


if __name__ == "__main__":
    unittest.main()
