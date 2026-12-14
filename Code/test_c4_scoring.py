"""Regression tests for the calculator's C4 research score."""
import json
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

import C4_Performance_Score as c4


class ScoringTests(unittest.TestCase):
    def score(self, request, response):
        with tempfile.TemporaryDirectory() as folder, warnings.catch_warnings():
            warnings.simplefilter("error", RuntimeWarning)
            root = Path(folder)
            pd.DataFrame({
                "Time": pd.date_range("2018-01-01 17:45", periods=len(request), freq="min"),
                "reg_sig": request, "target_delta_kw": request,
                "Actual Delta (kW)": response,
                "Up Capacity (kW)": 1, "Down Capacity (kW)": 1,
            }).to_csv(root / "regulation_tracking.csv", index=False)
            with patch.object(c4, "resolve_run", return_value=root):
                score = c4.main(root)
            ready = root / "Ready_data"
            summary = json.loads((ready / "C4_performance_summary.json").read_text())
            self.assertEqual(summary["performance_score"], score)
            return summary

    def test_constant_levels(self):
        for level in (-0.5, 0.5):
            request = np.full(60, level)
            missed = self.score(request, np.zeros(60))
            self.assertLess(missed["performance_score"], 0.75)
            self.assertEqual(missed["correlation_score"], 0)
            self.assertIsNone(missed["zero_lag_correlation"])
            self.assertEqual(self.score(request, request)["performance_score"], 1)

    def test_partial_hours(self):
        for n in (61, 75, 76):
            x = np.sin(np.arange(n) * np.pi / 10)
            y = x.copy()
            y[60:] *= -1
            if n == 61:
                y[-1] = 1
            result = self.score(x, y)
            self.assertEqual(result["hours_scored"], 2)
            self.assertAlmostEqual(result["precision_score"], 1 - np.mean(abs(x-y)))
            self.assertLess(result["performance_score"], 1)

    def test_common_overlap(self):
        x = pd.Series(np.sin(np.arange(70) * np.pi / 5),
                      index=pd.date_range("2018-01-01", periods=70, freq="min"))
        y = x.shift(2, fill_value=0)
        for n in (31, 32, 33, 61):
            row = c4.pjm_delay_corr(x, y, x.index[n-1], 1)
            self.assertEqual(row["delay_min"], 2)
            self.assertAlmostEqual(row["corr_score"], 1)
        self.assertAlmostEqual(self.score(x, y)["zero_lag_correlation"], x.corr(y))

    def test_flat_response_after_idle(self):
        result = self.score(np.r_[np.zeros(20), np.ones(11)], np.zeros(31))
        self.assertIsNone(result["zero_lag_correlation"])
        self.assertEqual(result["correlation_score"], 0)

    def test_minimum_duration(self):
        x = np.sin(np.arange(31))
        with self.assertRaises(c4.ScoreUnavailable):
            self.score(x[:-1], x[:-1])
        self.assertAlmostEqual(self.score(x, x)["performance_score"], 1)


if __name__ == "__main__":
    unittest.main()
