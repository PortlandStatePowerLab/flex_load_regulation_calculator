"""
Author: Alex Wardwell
Created: 8/17/26

Calculates performance score describing how well a flex load can follow a regulation signal.
Adapted from HPWH_C4.py; uses a PJM-style score with a 30-minute lookback
and a common comparison interval for candidate delays. This is a research metric, not official PJM market scoring.
Reads B2 regulation_tracking.csv; writes summaries under the run's Ready_data.
Run directly for the latest completed pair or pass --run-dir / --run-id.

@modified by: 
@modified date: 
"""

from pathlib import Path
import json

import sys
from tqdm import tqdm

try:
    from .C3_Normalized_Regulation import resolve_run, load_tracking
except ImportError:
    from C3_Normalized_Regulation import resolve_run, load_tracking
import numpy as np
import pandas as pd
import argparse


# ---------------------------------------------------------------------------
# SCORING SETTINGS
# ---------------------------------------------------------------------------

SCORING_WINDOW_MINUTES = 5.0 * 6.0
MAX_TIMESTEP_MINUTES = 1.0



class ScoreUnavailable(ValueError):
    """The run produced tracking data without enough information to score it."""


# ---------------------------------------------------------------------------
# PATHS
# ---------------------------------------------------------------------------

RUN_DIR = None  # Default: latest completed B1/B2 pair.


def load_vpp_data(path):
    """Load and prepare the B2 VPP state log."""
    df = load_tracking(path)

    required = {
        "Time",
        "Up Regulation Capacity (kW)",
        "Down Regulation Capacity (kW)",
        "Target Delta (kW)",
        "Actual Fleet Delta (kW)",
    }

    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"VPP log is missing required columns: {sorted(missing)}"

        )

    df["Time"] = pd.to_datetime(df["Time"], errors="coerce")
    numeric_columns = [
        "Up Regulation Capacity (kW)",
        "Down Regulation Capacity (kW)",
        "Target Delta (kW)",
        "Actual Fleet Delta (kW)",
    ]
    df[numeric_columns] = df[numeric_columns].apply(pd.to_numeric, errors="coerce")

    invalid_rows = df[["Time", *numeric_columns]].isna().any(axis=1)
    if invalid_rows.any():
        raise ValueError(
            f"VPP log contains {int(invalid_rows.sum())} row(s) with an invalid "
            "timestamp or required numeric value."
        )

    if df.empty:
        raise ValueError("VPP log contains no scoreable rows.")

    df = df.sort_values("Time")
    duplicate_times = df["Time"].duplicated(keep=False)
    if duplicate_times.any():
        raise ValueError(
            f"VPP log contains {int(duplicate_times.sum())} row(s) with duplicate timestamps."
        )

    capacity_columns = [
        "Up Regulation Capacity (kW)",
        "Down Regulation Capacity (kW)",
    ]
    if (df[capacity_columns] < 0).any().any():
        raise ValueError("Up and down regulation capacities must be nonnegative.")
    if not (df[capacity_columns] > 0).any().any():
        raise ValueError("VPP log has no positive regulation capacity in either direction.")

    # Infer the actual simulation timestep from timestamps.
    diffs_seconds = df["Time"].diff().dt.total_seconds().dropna()
    if diffs_seconds.empty:
        raise ValueError("VPP log must contain at least two timestamps.")

    timestep_seconds = float(diffs_seconds.median())
    if not np.isfinite(timestep_seconds) or timestep_seconds <= 0:
        raise ValueError("Could not infer a positive VPP log timestep.")

    if not np.allclose(diffs_seconds, timestep_seconds, rtol=0.0, atol=1e-6):
        raise ValueError(
            "VPP log timestamps are not regularly spaced. Delay scoring requires "
            "a complete, regular time series."
        )

    timestep_minutes = timestep_seconds / 60.0
    if timestep_minutes > MAX_TIMESTEP_MINUTES + 1e-9:
        raise ValueError(
            f"VPP log timestep is {timestep_minutes:g} minutes. C4 requires "
            f"{MAX_TIMESTEP_MINUTES:g}-minute resolution or finer."
        )

    window_steps = SCORING_WINDOW_MINUTES / timestep_minutes
    if not np.isclose(window_steps, round(window_steps), rtol=0.0, atol=1e-9):
        raise ValueError(
            f"The {timestep_minutes:g}-minute timestep does not divide evenly into "
            f"the {SCORING_WINDOW_MINUTES:g}-minute scoring window."
        )

    duration_minutes = (df["Time"].iloc[-1] - df["Time"].iloc[0]).total_seconds() / 60.0
    if duration_minutes < SCORING_WINDOW_MINUTES:
        raise ScoreUnavailable(
            f"VPP log spans only {duration_minutes:g} minutes. At least "
            f"{SCORING_WINDOW_MINUTES:g} contiguous minutes between the first and last "
            "samples are required for scoring."
        )

    return df, float(timestep_minutes)


def _tracking_correlation(request, response):
    """Use relative level agreement when Pearson correlation is undefined."""
    peak = np.max(np.abs(request))
    if np.std(request) <= max(1e-9, peak * 1e-6):
        error = np.mean(np.abs(request - response))
        if peak <= 1e-9:
            return float(error <= 1e-9)
        return float(np.clip(1 - error / peak, 0, 1))
    if np.std(response) <= 1e-12:
        return 0.0
    return float(np.corrcoef(request, response)[0, 1])


def pjm_delay_corr(target, actual, timestamp, t_res):
    """Compare lags on identical response timestamps on C4's validated regular grid."""
    steps = int(round(SCORING_WINDOW_MINUTES / t_res))
    end = target.index.searchsorted(pd.Timestamp(timestamp), side="right")
    if end <= steps:
        return dict.fromkeys(("delay_min", "corr_score", "delay_score", "selection_score"), np.nan)

    # Reserve at least half a window for comparison during startup. As history
    # grows, expand both the lag search and overlap to a full window each.
    max_lag = min(steps, (end - 1) // 2)
    start = max(max_lag, end - steps - 1)
    request = target.to_numpy(dtype=float)
    response = actual.reindex(target.index[start:end]).to_numpy(dtype=float)
    # A flat response has no timing information. Searching earlier idle
    # requests could otherwise award full correlation for missing a step.
    if np.std(response) <= 1e-12:
        max_lag = 0
    best = None
    for lag in range(max_lag + 1):
        corr = _tracking_correlation(request[start-lag:end-lag], response)
        # Choose the earliest peak for periodic signals. Apply the delay penalty
        # only after estimating lag so it cannot bias the estimate toward zero.
        if np.isfinite(corr) and (best is None or corr > best["corr_score"] + 1e-12):
            best = {"delay_min": lag * t_res, "corr_score": corr,
                    "delay_score": 1 - lag / steps, "selection_score": corr}
    if best is None:
        raise ScoreUnavailable("No finite correlation for the comparison interval.")
    return best


def pjm_precision(target, actual, up_reg_cap_kw, dwn_reg_cap_kw):
    """Calculate direction-aware precision for the asymmetric Combo fleet.

    Research convention for a zero-capacity direction: matching the target
    incurs zero error; any mismatch above 1e-9 kW incurs full error. Keep these
    samples in the average rather than dropping unavailable-direction errors.
    """
    pair = pd.concat(
        [
            target.rename("target"),
            actual.rename("actual"),
            up_reg_cap_kw.rename("up_capacity"),
            dwn_reg_cap_kw.rename("down_capacity"),
        ],
        axis=1,
    ).dropna()

    if pair.empty:
        return np.nan

    # Positive target means increased fleet consumption in B2. At a zero target, use
    # the direction of any unintended response so that it is penalized against
    # the capacity on the side where it occurred.
    capacity = np.where(
        pair["target"] > 0,
        pair["up_capacity"],
        np.where(
            pair["target"] < 0,
            pair["down_capacity"],
            np.where(pair["actual"] >= 0, pair["up_capacity"], pair["down_capacity"]),
        ),
    )

    if not np.isfinite(capacity).all() or (capacity < 0).any():
        return np.nan

    absolute_error = (pair["target"] - pair["actual"]).abs().to_numpy()
    normalized_error = np.where(absolute_error <= 1e-9, 0.0, 1.0)
    np.divide(absolute_error, capacity, out=normalized_error, where=capacity > 0)
    return float(np.clip(1.0 - normalized_error.mean(), 0.0, 1.0))


def active_tracking(target, actual):
    """Measure error relative to requested magnitude, excluding idle samples."""
    active = target.abs() > 1e-9
    requested = target[active]
    error = (requested - actual[active]).abs()
    return {
        "active_samples": int(active.sum()),
        "active_tracking_score": (
            float(np.clip(1 - error.sum() / requested.abs().sum(), 0, 1))
            if active.any() else None
        ),
    }


def main(run_dir=None, run_id=None, *, diagnostics=None):
    run_dir = resolve_run(RUN_DIR if run_dir is None and run_id is None else run_dir, run_id)
    vpp_path = run_dir / "regulation_tracking.csv"
    df, t_res = load_vpp_data(vpp_path)

    delay_corr = []
    indexed = df.set_index("Time")
    target = indexed["Target Delta (kW)"]
    actual = indexed["Actual Fleet Delta (kW)"]
    with tqdm(
        target.index,
        total=len(target),
        desc="C4 calculating delay and correlation",
        unit="sample",
        file=sys.__stderr__,
        dynamic_ncols=True,
        bar_format=(
            "{desc}: {percentage:3.0f}%|{bar}| "
            "{n_fmt}/{total_fmt} "
            "[Elapsed: {elapsed} | ETR: {remaining}]"
        ),
    ) as progress:
        for timestamp in progress:
            delay_corr.append(
                pjm_delay_corr(target, actual, timestamp, t_res)
            )

    delay_corr_df = pd.DataFrame(delay_corr, index=target.index)
    hourly_rows = []

    # Anchor reporting blocks to the regulation start. An otherwise identical
    # run should not lose its score just because it crosses a clock hour.
    hourly = pd.Grouper(freq="h", origin=indexed.index[0])
    for hour, hour_data in indexed.groupby(hourly):
        if hour_data.empty:
            continue

        hour_delay_corr = delay_corr_df.loc[hour_data.index]
        avg_corr = hour_delay_corr["corr_score"].mean()
        avg_delay = hour_delay_corr["delay_score"].mean()
        precision = pjm_precision(
            hour_data["Target Delta (kW)"],
            hour_data["Actual Fleet Delta (kW)"],
            hour_data["Up Regulation Capacity (kW)"],
            hour_data["Down Regulation Capacity (kW)"],
        )

        components = np.array([avg_corr, avg_delay, precision], dtype=float)
        if np.isfinite(components).all():
            hourly_rows.append({"Time": hour, "Correlation": avg_corr,
                                "Delay": avg_delay, "Precision": precision,
                                "Performance": float(components.mean())})

    if not hourly_rows:
        raise ScoreUnavailable(
            "VPP log did not contain an hour with enough valid data to calculate all "
            "three performance components."
        )

    # Uniform sampling gives each minute equal weight. Compute precision once
    # across the run so clipping hourly errors cannot change the overall score.
    mean_components = np.array([
        delay_corr_df["corr_score"].mean(),
        delay_corr_df["delay_score"].mean(),
        pjm_precision(target, actual, indexed["Up Regulation Capacity (kW)"],
                      indexed["Down Regulation Capacity (kW)"]),
    ])
    straight_corr = target.corr(actual) if target.nunique() > 1 and actual.nunique() > 1 else None
    print(
        "PJM-style components: "
        f"correlation={mean_components[0]:.6f}, "
        f"delay={mean_components[1]:.6f}, "
        f"precision={mean_components[2]:.6f}",
        f"correlation (straight)={straight_corr if straight_corr is not None else 'unavailable'}",
        flush=True,
    )

    score = float(mean_components.mean())
    output_dir = run_dir / "Ready_data"
    output_dir.mkdir(exist_ok=True)
    delay_corr_df.rename_axis("Time").to_csv(output_dir / "C4_delay_correlation.csv")
    pd.DataFrame(hourly_rows).to_csv(output_dir / "C4_hourly_scores.csv", index=False)
    summary = {
        **active_tracking(target, actual),
        "run_id": run_dir.name, "performance_score": score,
        "correlation_score": float(mean_components[0]),
        "delay_score": float(mean_components[1]),
        "precision_score": float(mean_components[2]),
        "zero_lag_correlation": straight_corr,
        "scoring_window_minutes": SCORING_WINDOW_MINUTES,
        "zero_capacity_precision_policy": "zero error if matched within 1e-9 kW; full error otherwise",
        "timestep_minutes": t_res, "hours_scored": len(hourly_rows),
        "method": "PJM-style; sample-weighted C4 with common-overlap peak correlation, not official market scoring",
    }
    (output_dir / "C4_performance_summary.json").write_text(
        json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    if diagnostics is not None:
        diagnostics.update(summary)
    print(f"Performance results saved to: {output_dir}")
    return score

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--run-dir", type=Path)
    group.add_argument("--run-id", help="Folder name under Combo/Results")
    args = parser.parse_args()
    score = main(args.run_dir, args.run_id)
    print(f"PJM-style performance score: {score:.6f}")
