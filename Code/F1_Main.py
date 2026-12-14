import errno
import json
import math
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import A3_adjustXML as adj_xml
import argparse
import numpy as np
import pandas as pd

import B2_Regulation as regulation
import B1_Baseline as baseline
import B_Common as common
import C1_parse_OCHRE_data_final as c1
import C4_Performance_Score as c4
import C5_Normalized_Reg_Plt as c5

IDEAL_BATTERY_BENCHMARK = {
    "season": "Summer",
    "weekday": True,
    "regulation_start_time": "17:00",
    "regulation_duration_minutes": 120,
    "selected_device": "Battery",
    "device_parameters": {
        "physical": {
            "rated_power_kw": 10.5,
            "usable_energy_capacity_kwh": 3.0,
        },
        "controller": {
            "soc_operating_range_pct": 100,
            "response_time_s": 0,
            "control_interval_s": 60,
            "recovery_rate_kw": 10.0,
        },
    },
}


def ace_column(headers, pattern, label):
    matches = [
        index for index, header in enumerate(headers)
        if re.fullmatch(pattern, re.sub(r"[^a-z0-9]", "", str(header).casefold()))
    ]
    if len(matches) > 1:
        raise ValueError(f"ACE input has multiple recognizable {label} column headers.")
    return matches[0] if matches else None


def ace_data_columns(frame, *, workbook_sheet=False):
    if frame.empty:
        return None
    # CAISO's original monthly worksheets put a count above the timestamp/MW data.
    if workbook_sheet and str(frame.iat[0, 0]).strip().casefold() == "number of values:":
        if frame.shape[1] >= 2:
            return frame.iloc[1:, :2].set_axis(["timestamp", "ace"], axis=1).dropna(how="all")
        return None
    time_column = ace_column(
        frame.iloc[0],
        r"(?:measurement|sample)?(?:time|timestamps?|datetime|dateandtime|datetimestamp|intervalstart)"
        r"(?:utc|local|pst|pdt)?",
        "timestamp",
    )
    value_column = ace_column(
        frame.iloc[0],
        r"(?:caiso|normalized|raw|actual|avg|average)*(?:ace|areacontrolerror)"
        r"(?:(?:\d+(?:minute|min))?(?:avg|average)|value|signal|normalized|megawatts|mw|pu)*",
        "ACE",
    )
    if time_column is None or value_column is None:
        return None
    return frame.iloc[1:, [time_column, value_column]].set_axis(["timestamp", "ace"], axis=1).dropna(how="all")


def read_ace_data(path):
    suffix = Path(path).suffix.casefold()
    if suffix == ".csv":
        frame = pd.read_csv(path, header=None, dtype=str, encoding="utf-8-sig")
        frames = [ace_data_columns(frame)]
    elif suffix in {".xlsx", ".xlsm"}:
        with pd.ExcelFile(path, engine="openpyxl") as workbook:
            frames = [
                ace_data_columns(workbook.parse(sheet, header=None), workbook_sheet=True)
                for sheet in workbook.sheet_names
            ]
    else:
        raise ValueError("Select an ACE .csv, .xlsx, or .xlsm file.")
    tables = [frame for frame in frames if frame is not None and not frame.empty]
    if not tables:
        raise ValueError("ACE input requires timestamp and ACE column headers with data below them.")
    return pd.concat(tables, ignore_index=True)


def read_ace_signal(path, output_times, cadence, *, ace_start=None, scale="window"):
    """Resample a historical ACE segment and replay it on the simulation clock."""
    if scale not in ("window", "file"):
        raise ValueError("ACE scale must be window or file.")
    frame = read_ace_data(path)
    timestamps = frame["timestamp"].map(str).str.strip()
    date_and_time = (
        r"^(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}/\d{1,2}/(?:\d{2}|\d{4}))"
        r"[ T]\d{1,2}:\d{2}"
    )
    if not timestamps.str.contains(date_and_time, na=False).all():
        raise ValueError("ACE timestamps must contain a date and time, such as 2025-01-01 00:00:00.")
    times = pd.to_datetime(timestamps, errors="coerce", utc=True)
    # Older pandas releases can also interpret each format individually.
    invalid = times.isna()
    if invalid.any():
        times.loc[invalid] = timestamps.loc[invalid].map(
            lambda value: pd.to_datetime(value, errors="coerce", utc=True)
        )
    if times.isna().any():
        raise ValueError("ACE contains invalid timestamps.")
    values = pd.to_numeric(frame["ace"], errors="coerce").to_numpy(dtype=float)
    order = times.argsort(kind="stable").to_numpy()
    times = pd.DatetimeIndex(times.iloc[order])
    values = values[order]
    source_start = pd.to_datetime(ace_start, errors="coerce", utc=True) if ace_start else times[0]
    if pd.isna(source_start):
        raise ValueError("Enter the historical ACE start as YYYY-MM-DD HH:MM.")
    last_sample = source_start + (len(output_times) - 1) * cadence
    if source_start < times[0] or last_sample > times[-1]:
        raise ValueError(
            f"Requested ACE timestamps {source_start} through {last_sample} "
            f"fall outside the file's coverage ({times[0]} through {times[-1]})."
        )
    left = times.searchsorted(source_start)
    if times[left] != source_start:
        left = times.searchsorted(times[left - 1], side="left")
    final_interval_end = times.searchsorted(last_sample + cadence)
    final_interpolation_point = times[times.searchsorted(last_sample)]
    right = max(final_interval_end, times.searchsorted(final_interpolation_point, side="right"))
    intervals = np.diff(times.asi8)
    positive = intervals[intervals > 0]
    typical = np.median(positive) if positive.size else 0
    times = times[left:right]
    selected_values = values[left:right]
    if times.has_duplicates:
        raise ValueError("The selected ACE interval contains duplicate timestamps. Choose an unambiguous interval.")
    if not np.isfinite(selected_values).all():
        raise ValueError("The selected ACE interval must contain finite numeric ACE values.")

    gaps = np.diff(times.asi8)
    large = gaps > 3 * typical
    metadata = {"source_start": str(source_start), "large_gap_count": int(large.sum())}
    if large.any():
        i = int(gaps.argmax())
        print(f"OCHRE_NOTICE|ACE has {large.sum()} gap(s) longer than three times its usual "
              f"interval. Largest gap from {times[i]} to {times[i+1]}. "
              "Missing intervals will be interpolated. Check the source before using results.",
              flush=True)
    elapsed_seconds = (times - source_start).total_seconds().to_numpy()
    step_seconds = cadence.total_seconds()
    replay_seconds = np.arange(len(output_times)) * step_seconds
    # Interpolate from the actual timestamps. In intervals with multiple readings,
    # use their mean for the left-closed simulation interval.
    replay = np.interp(replay_seconds, elapsed_seconds, selected_values)
    bins = (elapsed_seconds // step_seconds).astype(int)
    in_window = (bins >= 0) & (bins < len(replay))
    counts = np.bincount(bins[in_window], minlength=len(replay))
    totals = np.bincount(bins[in_window], weights=selected_values[in_window], minlength=len(replay))
    dense = counts > 1
    replay[dense] = totals[dense] / counts[dense]

    file_peak = float(np.abs(values[np.isfinite(values)]).max())
    if file_peak > 1:
        peak = file_peak if scale == "file" else float(np.abs(replay).max())
        if peak > 0:
            replay /= peak
        metadata.update(units="MW", scale=scale, peak_mw=peak)
        scaling = f"MW input, {scale} peak absolute ACE of {peak:g} MW"
    else:
        metadata.update(units="per unit", scale="unchanged", peak_mw=None)
        scaling = "already normalized input, preserving its amplitude"
    print(f"Replaying {len(replay)} ACE samples from {path}, starting at {source_start}. "
          f"Using {scaling}.", flush=True)
    result = pd.Series(replay, index=output_times)
    result.attrs["ace"] = metadata
    return result


def control_period_warning(frequency_hz, config):
    interval = config["t_res"] * config.get("CONTROL_INTERVAL_STEPS", 1)
    period = (1 / 60) / frequency_hz
    if period <= 2 * interval + 1e-9:
        return (f"The {period:g}-minute period allows at most two commands per cycle "
                f"at the effective {interval:g}-minute control interval. Tracking may be poor. "
                f"Try a period longer than {2 * interval:g} minutes.")


@contextmanager
def prepared_inputs(prepared_root):
    """Clean up this run's inputs, then remove the shared parent if empty."""
    while True:
        prepared_root.mkdir(exist_ok=True)
        try:
            run_inputs = TemporaryDirectory(prefix="f1_", dir=prepared_root)
        except FileNotFoundError:
            # Another run may remove the empty parent between mkdir and creation.
            continue
        break

    try:
        with run_inputs as prepared_dir:
            yield prepared_dir
    finally:
        try:
            prepared_root.rmdir()
        except FileNotFoundError:
            pass
        except OSError as error:
            # Other runs or separately prepared inputs may still use this folder.
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST) and getattr(
                error, "winerror", None
            ) != 145:
                raise


def main(output_folder, parameters, show_plots=False, *, ideal_battery_benchmark=False):
    output_folder = Path(output_folder).expanduser()
    if not output_folder.is_absolute():
        output_folder = Path(__file__).resolve().parent.parent / output_folder
    output_folder = output_folder.resolve()

    if not output_folder.is_dir():
        raise ValueError(f"Output folder does not exist: {output_folder}")

    output_folder = str(output_folder)

    print("Beginning OCHRE regulation simulation")

    # duration = int(input("Simulation duration [days]: "))
    # season = input("Season [Spring/Summer/Fall/Winter]: ").strip().title()
    # season = "Winter"
    # Regulation window on day two; both full days are still simulated.
    # Use None for both settings to regulate throughout the full second day.
    # regulation_start_time = "17:00"       # 24-hour clock, HH:MM
    # regulation_duration_minutes = 120
    # weekday_text = input("Weekday? [yes/no]: ").strip().lower()
    # if weekday_text not in {"yes", "no"}:
    #     raise ValueError("Enter yes or no for weekday.")
    # weekday = weekday_text == "yes"
    # weekday = True


    # output_folder = input("Output folder: ").strip()

    # output_folder = "Results_HPWH_full_fleet_test_11_13"

    # device_parameters = {"HPWH": {
    #     "physical": {
    #         "rated_compressor_power_w": 450,
    #         "rated_resistance_element_power_w": 4500,
    #         "tank_volume_gal": 80,
    #         "rated_efficiency": {
    #             "type": "COP",   # Rated heat-pump coefficient of performance
    #             "value": 3.45,
    #         },
    #         "heating_capacity_btu_per_hr": None,
    #     },
    #     "controller": {
    #         "max_water_temperature_f": 150,
    #         "min_water_temperature_f": 95,
    #         "response_time_s": 30,
    #         "control_interval_s": 60,
    #     },
    # }}

    # selected_device = "HPWH"
    # selected_parameters = device_parameters[selected_device]


    season = parameters["season"]
    weekday = parameters["weekday"]
    regulation_start_time = parameters["regulation_start_time"]
    regulation_duration_minutes = parameters["regulation_duration_minutes"]
    selected_parameters = parameters["device_parameters"]
    selected_device = parameters["selected_device"]
    direction = parameters.get("regulation_direction", "both")
    if direction not in ("load_up", "load_down", "both"):
        raise ValueError("regulation_direction must be load_up, load_down, or both")
    home_count = parameters.get("home_count")
    if home_count is not None and (type(home_count) is not int or home_count <= 0):
        raise ValueError("home_count must be a positive integer")
    initialization_limit = parameters.get("home_initialization_limit")
    if initialization_limit is not None and (
        type(initialization_limit) is not int or home_count is None or initialization_limit < home_count
    ):
        raise ValueError("home_initialization_limit must be an integer at least as large as home_count")

    capacity_mode = "symmetric" if ideal_battery_benchmark and direction == "both" else "asymmetric"
    ace_file = parameters.get("ace_file") or parameters.get("ace_csv")
    is_sweep = not ace_file and "regulation_frequencies_hz" in parameters
    frequencies_hz = [] if ace_file else parameters.get("regulation_frequencies_hz", [1.0 / 3600.0])
    if not isinstance(frequencies_hz, list) or any(
        type(frequency) not in (int, float) or not math.isfinite(frequency) or frequency <= 0
        for frequency in frequencies_hz
    ):
        raise ValueError("regulation_frequencies_hz must be a list of positive frequencies in Hz.")

    results = {
        "output_folder": output_folder,
        "dispatched_capacity": None,
        "up_regulation_capacity_kw": None,
        "down_regulation_capacity_kw": None,
        "up_regulation_capacity_kw_per_device": None,
        "down_regulation_capacity_kw_per_device": None,
        "regulation_capacity_mode": capacity_mode,
        "regulation_direction": direction,
        "performance_score": None,
        "regulation_plot_path": None,
    }
    if is_sweep:
        results["frequency_sweep"] = []

    def notice(message):
        print(f"OCHRE_NOTICE|{message}", flush=True)

    if not ace_file and not frequencies_hz:
        notice("Simulation skipped. Enter at least one regulation period or select recorded ACE.")
        return results

    window_config = common.load_configuration(season, weekday, output_folder)
    window_config["REGULATION_START_TIME"] = regulation_start_time
    window_config["REGULATION_DURATION_MINUTES"] = regulation_duration_minutes
    cadence = pd.Timedelta(minutes=window_config["t_res"])
    start = pd.Timestamp(window_config["Start"])
    reporting_times = pd.date_range(
        start + pd.Timedelta(days=1),
        start + pd.Timedelta(days=window_config["Duration"]),
        freq=cadence, inclusive="left",
    )
    output_times = regulation.regulation_window(reporting_times, window_config)
    min_span = pd.Timedelta(minutes=c4.SCORING_WINDOW_MINUTES)
    can_score = output_times[-1] - output_times[0] >= min_span
    if not can_score:
        minimum_duration = (min_span + cadence) / pd.Timedelta(minutes=1)
        notice(f"Performance scoring requires a regulation duration of at least "
               f"{minimum_duration:g} minutes. This run can still produce plots.")

    max_frequency_hz = 0.5 / cadence.total_seconds()
    for frequency in frequencies_hz:
        if frequency >= max_frequency_hz:
            raise ValueError(
                f"Regulation period {(1 / 60) / frequency:g} minutes must be longer than "
                f"{2 * window_config['t_res']:g} minutes at the simulation time step."
            )

    signal_override = None
    if ace_file:
        signal_override = read_ace_signal(
            ace_file, output_times, cadence, ace_start=parameters.get("ace_start"),
            scale=parameters.get("ace_scale", "window"),
        )

    def report_overall(percent, stage):
        print(f"OCHRE_OVERALL|{percent}|{stage}", flush=True)

    # The baseline and all frequencies share this run's disposable input copy.
    project_dir = Path(__file__).resolve().parent.parent
    prepared_root = project_dir / "Combo Regulation All Input Files"
    if prepared_root.resolve() != prepared_root:
        raise ValueError(f"Generated input directory must be inside the project: {prepared_root}")
    with prepared_inputs(prepared_root) as prepared_dir:
        report_overall(0, "Preparing inputs")
        adj_xml.main(
            device_type=selected_device,
            parameters=selected_parameters,
            output_dir=prepared_dir,
        )

        baseline_config = baseline.config_loading(
            Season=season,
            Weekday=weekday,
            Output_Folder=output_folder,
            device_type=selected_device,
            device_parameters=selected_parameters,
            input_dir=prepared_dir,
        )

        regulation_config = regulation.config_loading(
            Season=season,
            Weekday=weekday,
            Output_Folder=output_folder,
            device_type=selected_device,
            device_parameters=selected_parameters,
            input_dir=prepared_dir,
            regulation_start_time=regulation_start_time,
            regulation_duration_minutes=regulation_duration_minutes,
        )

        for frequency in frequencies_hz:
            warning = control_period_warning(frequency, regulation_config)
            if warning:
                notice(warning)

        if home_count is not None:
            for config in (baseline_config, regulation_config):
                config["NUM_HOMES"] = home_count
                config["MIN_INITIALIZED_HOMES"] = home_count
        if initialization_limit is not None:
            baseline_config["NUM_HOMES"] = initialization_limit
            baseline_config["STOP_AT_MIN_INITIALIZED_HOMES"] = True

        report_overall(5, "Running baseline simulation")
        baseline_summary, run_id = baseline.main()
        # The calculator models one selected device per successfully simulated home.
        device_count = baseline_summary["homes_simulated"]
        results["output_folder"] = str(Path(baseline_summary["baseline_path"]).parent)
        if regulation_start_time is not None or selected_device == "ERWH":
            regulation_config["SIZE_CAPACITY_FOR_REGULATION_WINDOW"] = True
            capacity_data = pd.read_csv(baseline_summary["capacity_path"], parse_dates=["Time"])
            if selected_device == "ERWH":
                regulation_config["REGULATION_DIRECTION"] = direction
                signals = [signal_override] if ace_file else (
                    regulation.load_reg_sig(regulation_config, hz * 60, output_times[0]).loc[output_times]
                    for hz in frequencies_hz
                )
                regulation_config["ERWH_INSTANTANEOUS_KW"] = regulation.dispatch_capacities(
                    capacity_data, baseline_summary, regulation_config)
                regulation_config["ERWH_ENERGY_LIMITS_KW"] = regulation.erwh_energy_limits(
                    regulation_config, capacity_data, signals)
            up_cap, down_cap = regulation.dispatch_capacities(
                capacity_data, baseline_summary, regulation_config,
            )
            instantaneous = regulation_config.get("ERWH_INSTANTANEOUS_KW")
            if instantaneous is not None and instantaneous != (up_cap, down_cap):
                notice("ERWH storage estimate limits the fleet offer over this window. "
                       f"DEC {instantaneous[0]:.2f} to {up_cap:.2f} kW, "
                       f"INC {instantaneous[1]:.2f} to {down_cap:.2f} kW.")
        else:
            up_cap = baseline_summary["up_regulation_capacity_kw"]
            down_cap = baseline_summary["down_regulation_capacity_kw"]
        dispatch_up = up_cap if direction != "load_down" else 0.0
        dispatch_down = down_cap if direction != "load_up" else 0.0
        if direction == "both" and (dispatch_up == 0) != (dispatch_down == 0):
            unavailable = "load increase" if dispatch_up == 0 else "load reduction"
            notice(f"Both selected, but {unavailable} capacity is 0 kW at the configured "
                   "availability percentile. Only the available direction will be dispatched. "
                   "Try a different start time or duration for a bidirectional test.")
        if max(dispatch_up, dispatch_down) == 0:
            direction_label = {"load_down": "INC", "load_up": "DEC", "both": "Both"}[direction]
            notice(f"Baseline found 0 kW of reliable capacity for {direction_label}. "
                   "Controlled simulation skipped. Try another start time or duration.")
            if selected_device == "HPWH" and max(up_cap, down_cap) == 0:
                print("Check the HPWH ratings in Excel. Enter compressor and resistance "
                      "power in W and heating capacity in BTU/hr.")
            if selected_device == "Dryer" and down_cap == 0:
                print("Dryer INC needs enough running or deferrable cycles throughout "
                      "the selected window. Check 'Down Capacity (kW)' in capacity.csv "
                      "for available shed power by timestep.")
                if regulation_start_time is not None:
                    times = pd.DatetimeIndex(capacity_data["Time"])
                    window = regulation.regulation_window(times, regulation_config)
                    shed_kw = capacity_data.set_index("Time")["Down Capacity (kW)"]
                    available_steps = int(shed_kw.loc[window].gt(0).sum())
                    quantile = baseline_summary["capacity_availability_quantile"]
                    print(f"Dryer shed capacity was available in {available_steps} of "
                          f"{len(window)} timesteps in the selected window.")
                    alternatives = shed_kw.rolling(len(window)).quantile(quantile).dropna()
                    if not alternatives.empty and alternatives.max() > 0:
                        best_end = alternatives.idxmax()
                        step = pd.Timedelta(minutes=regulation_config["t_res"])
                        best_start = best_end - (len(window) - 1) * step
                        best_kw = alternatives.loc[best_end] / device_count
                        print(f"For the same duration, try {best_start:%H:%M}. "
                              f"This baseline estimates {best_kw:.3f} kW/device of "
                              "Dryer INC capacity in that window.")
            print(f"Baseline results: {baseline_summary['baseline_path']}")
            return {
                **results,
                "dispatched_capacity": 0.0,
                "up_regulation_capacity_kw": up_cap,
                "down_regulation_capacity_kw": down_cap,
                "up_regulation_capacity_kw_per_device": up_cap / device_count,
                "down_regulation_capacity_kw_per_device": down_cap / device_count,
            }

        regulation_config["REGULATION_DIRECTION"] = direction
        regulation_config["REGULATION_CAPACITY_MODE"] = capacity_mode
        regulation_config["REGULATION_CAPACITY_FRACTION"] = 1.0
        if ideal_battery_benchmark:
            regulation_config["FEEDBACK_GAIN"] = 1.0
            regulation_config["TRACKING_DEADBAND_KW"] = 0.0
        sweep_results = []
        run_frequencies = [None] if ace_file else frequencies_hz
        for index, frequency_hz in enumerate(run_frequencies):
            period_minutes = None if frequency_hz is None else (1 / 60) / frequency_hz
            def report_frequency_progress(percent, stage):
                label = "Recorded ACE" if frequency_hz is None else (
                    f"Period {index + 1}/{len(run_frequencies)}, {period_minutes:g} min"
                )
                print(
                    f"OCHRE_PERIOD|{index}|{len(run_frequencies)}|{percent}|{label}|{stage}",
                    flush=True,
                )

            report_frequency_progress(45, "Running regulation simulation")
            regulation_summary, _ = regulation.main(
                baseline_run_id=run_id,
                sine_freq=None if frequency_hz is None else frequency_hz * 60,
                signal_override=signal_override,
            )

            results_dir = Path(regulation_summary["controlled_path"]).parent
            report_frequency_progress(90, "Processing results")
            c1.main(results_dir)
            up_cap = regulation_summary["up_regulation_capacity_kw"]
            down_cap = regulation_summary["down_regulation_capacity_kw"]
            dispatch_up = up_cap if direction != "load_down" else 0.0
            dispatch_down = down_cap if direction != "load_up" else 0.0
            dispatched_capacity = max(dispatch_up, dispatch_down)
            mode = regulation_summary["regulation_capacity_mode"]
            print(f"Dispatched capacity ({direction}, {mode}): +{dispatch_up:.4f} / -{dispatch_down:.4f} kW")
            perf_score = None
            diagnostics = {}
            plot_path = None
            if dispatched_capacity > 0:
                report_frequency_progress(94, "Generating plot")
                response, plot_path = c5.main(
                    run_dir=results_dir,
                    no_show=not show_plots,
                    period_minutes=period_minutes if len(run_frequencies) > 1 else None,
                )
                if can_score:
                    score_label = "Recorded ACE" if period_minutes is None else f"{period_minutes:g}-minute period"
                    try:
                        if response["Target Delta (kW)"].abs().max() <= 1e-9:
                            raise c4.ScoreUnavailable("The selected window has no nonzero regulation target.")
                        report_frequency_progress(96, "Calculating performance score")
                        score = c4.main(run_dir=results_dir, diagnostics=diagnostics)
                        if not math.isfinite(score):
                            raise c4.ScoreUnavailable("The scoring calculation returned a nonfinite result.")
                        perf_score = float(score)
                    except ValueError as error:
                        notice(f"{score_label}: Performance score unavailable. {error}")
            else:
                notice("No reliable regulation capacity in either direction. Performance score is unavailable.")

            run_result = {
                "frequency_hz": frequency_hz,
                "period_minutes": period_minutes,
                "active_tracking_score": diagnostics.get("active_tracking_score"),
                "active_samples": diagnostics.get("active_samples"),
                "ace": signal_override.attrs["ace"] if ace_file else None,
                "run_directory": str(results_dir),
                "dispatched_capacity": dispatched_capacity,
                "up_regulation_capacity_kw": up_cap,
                "down_regulation_capacity_kw": down_cap,
                "up_regulation_capacity_kw_per_device": up_cap / device_count,
                "down_regulation_capacity_kw_per_device": down_cap / device_count,
                "regulation_capacity_mode": mode,
                "regulation_direction": direction,
                "performance_score": perf_score,
                "regulation_plot_path": str(plot_path) if plot_path is not None else None,
            }

            sweep_results.append(run_result)

        results.update(sweep_results[-1])
        if is_sweep:
            results["frequency_sweep"] = sweep_results
            summary_path = Path(results["output_folder"]) / "frequency_sweep.json"
            summary_path.write_text(json.dumps(sweep_results, indent=2, allow_nan=False), encoding="utf-8")
            results["frequency_sweep_path"] = str(summary_path)
            print(f"Frequency sweep results: {summary_path}")
        return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output-folder",
        required=True,
        help="Existing results folder; relative paths are resolved from OCHRE in Excel 111826",
    )
    parser.add_argument(
        "--show-plots", "--show_plots",
        action="store_true",
        help="Display the C5 normalized regulation plot (always saved to Ready_data).",
    )
    parameter_source = parser.add_mutually_exclusive_group(required=True)
    parameter_source.add_argument(
        "--params",
        help="JSON dictionary of parameters for the simulation"
    )
    parameter_source.add_argument(
        "--ideal-battery-benchmark",
        action="store_true",
        help="Run the ideal battery benchmark with a one-hour sine period.",
    )

    parser.add_argument(
        "--regulation-direction", choices=("load_up", "load_down", "both"),
        help="Select increased consumption, decreased consumption, or both (default: both).",
    )
    parser.add_argument("--results-file", type=Path, help="Write completed results as JSON")
    args = parser.parse_args()

    parameters = IDEAL_BATTERY_BENCHMARK if args.ideal_battery_benchmark else json.loads(args.params)
    if args.regulation_direction is not None:
        parameters = {**parameters, "regulation_direction": args.regulation_direction}
    results = main(
        args.output_folder,
        parameters,
        show_plots=args.show_plots,
        ideal_battery_benchmark=args.ideal_battery_benchmark,
    )
    if args.results_file:
        args.results_file.write_text(json.dumps(results, allow_nan=False), encoding="utf-8")

