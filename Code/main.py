import json
import tempfile
import argparse
from datetime import datetime, time
import math
from pathlib import Path
import subprocess
import sys


# params:
# season, reg start time, reg duration, weekday/weekend, selected device
# device parameters
def read_device_params(pyvals_sheet, selected_device):
    """Translate workbook parameter keys to the selected device's F1 schema."""
    physical_fields = {
        "HPWH": {
            "CompPwr": "rated_compressor_power_w",
            "ResistPwr": "rated_resistance_element_power_w",
            "TankVol": "tank_volume_gal",
            "HeatCap": "heating_capacity_btu_per_hr",
        },
        "ERWH": {
            "HeatElePwr": "heating_element_power_w",
            "TankVol": "tank_volume_gal",
            "HeatCap": "heating_capacity_btu_per_hr",
        },
        "HVAC": {
            "ElectPwr": "rated_electrical_power_w",
            "HeatCap": "heating_capacity_btu_per_hr",
            "CoolCap": "cooling_capacity_btu_per_hr",
            "BuildCap": "effective_building_thermal_capacity_kwh_per_f",
        },
        "EV": {
            "ChargePwr": "rated_charging_power_kw",
            "BattCap": "maximum_battery_capacity_kwh",
            "ChargeEffic": "charging_efficiency_pct",
        },
        "Dryer": {
            "RatedPwr": "rated_power_kw",
            "CycleEnergy": "cycle_energy_kwh",
            "TypCycDur": "typical_cycle_duration_min",
        },
        "Battery": {
            "RatedPwr": "rated_power_kw",
            "UsableEnergyCap": "usable_energy_capacity_kwh",
        },
    }
    controller_fields = {
        "HPWH": {"MaxWaterTemp": "max_water_temperature_f",
                 "MinWaterTemp": "min_water_temperature_f"},
        "ERWH": {"MaxCntrlWaterTemp": "max_water_temperature_f",
                 "MinCntrlWaterTemp": "min_water_temperature_f"},
        "HVAC": {"MinMod": "minimum_modulation_pct",
                 "MaxIndoorTemp": "max_indoor_temperature_f",
                 "MinIndoorTemp": "min_indoor_temperature_f"},
        "EV": {"BattFlex": "usable_battery_flexibility_pct"},
        "Dryer": {"MaxDefTime": "maximum_deferral_time_min"},
        "Battery": {
            "SoCOpRng": "soc_operating_range_pct",
            "MaxRespTime": "response_time_s",
            "RecoveryRate": "recovery_rate_kw",
            "CommInt": "control_interval_s",
        },
    }
    if selected_device not in physical_fields:
        raise ValueError(f"Unsupported device parameter mapping: {selected_device!r}")
    mapping = {
        key.casefold(): ("physical", field)
        for key, field in physical_fields[selected_device].items()
    }
    controller = {
        **controller_fields[selected_device],
        "RespTime": "response_time_s",
        "CntrlInt": "control_interval_s",
    }
    mapping.update({key.casefold(): ("controller", field)
                    for key, field in controller.items()})
    # Also accept schema field names for callers using an updated workbook.
    mapping.update({field.casefold(): (section, field)
                    for section, field in list(mapping.values())})
    result = {"physical": {}, "controller": {}}
    import math
    for row in range(7, 16):
        key = pyvals_sheet.range(f"B{row}").value
        cell = pyvals_sheet.range(f"C{row}")
        value = cell.value
        if value is None or (isinstance(value, str) and not value.strip()) or key == 0:
            continue
        normalized_key = str(key or "").strip().casefold()
        efficiency = selected_device == "HPWH" and normalized_key in {"copuef", "cop", "rated cop"}
        if not efficiency and normalized_key not in mapping and not normalized_key == 0:
            raise ValueError(
                f"Unknown {selected_device} parameter in 'Python Values'!B{row}: {key!r}"
            )
        try:
            if (selected_device == "Battery"
                    and mapping[normalized_key][1] == "soc_operating_range_pct"):
                if isinstance(value, str):
                    parts = value.replace("%", "").replace("–", "-").split("-")
                    if len(parts) == 2:
                        number = [float(endpoint) for endpoint in parts]
                    else:
                        number = float(parts[0]) if len(parts) == 1 else None
                elif isinstance(value, bool):
                    raise ValueError()
                else:
                    factor = 100 if "%" in str(getattr(cell, "number_format", "")) else 1
                    number = float(value) * factor
                endpoints = number if isinstance(number, list) else [number]
                if number is None or not all(math.isfinite(endpoint) for endpoint in endpoints):
                    raise ValueError()
            else:
                if isinstance(value, bool):
                    raise ValueError()
                percent_field = not efficiency and mapping[normalized_key][1].endswith("_pct")
                if percent_field and isinstance(value, str) and value.strip().endswith("%"):
                    number = float(value.strip()[:-1])
                else:
                    number = float(value)
                    if percent_field and not isinstance(value, str) and "%" in str(
                        getattr(cell, "number_format", "")
                    ):
                        number *= 100
                if not math.isfinite(number):
                    raise ValueError()
        except (TypeError, ValueError):
            raise ValueError(
                f"Invalid 'Python Values'!C{row} value for {key}: {value!r}."
            ) from None
        if efficiency:
            section, field = "physical", "rated_efficiency"
            number = {"type": "COP",
                      "value": number}
        else:
            section, field = mapping[normalized_key]
        if field in result[section]:
            raise ValueError(f"Duplicate {selected_device} parameter: {key!r}")
        result[section][field] = number
    return result


def read_regulation_start_time(value):
    """Convert an Excel clock value to the minute-aligned HH:MM used by B2."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        value = value.time()
    if isinstance(value, time) and value.second == value.microsecond == 0:
        return value.strftime("%H:%M")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < 1:
        minutes = round(value * 1440)
        if minutes < 1440 and math.isclose(value * 1440, minutes, rel_tol=0, abs_tol=1e-6):
            return f"{minutes // 60:02d}:{minutes % 60:02d}"
    if isinstance(value, str):
        for pattern in ("%H:%M", "%I:%M %p"):
            try:
                return datetime.strptime(value.strip(), pattern).strftime("%H:%M")
            except ValueError:
                pass
    raise ValueError("'Python Values'!C4 must contain a clock time on a whole minute, such as 17:00.")


class RegulationPeriodTooShort(ValueError):
    pass


def read_regulation_frequencies(pyvals_sheet, *, slots=None):
    """Read sine-wave periods in minutes and return frequencies in hertz."""
    frequencies = []
    for row in range(17, 20):
        address = f"C{row}"
        value = pyvals_sheet.range(address).value
        if value is None or (isinstance(value, str) and not value.strip()):
            continue

        label = str(pyvals_sheet.range(f"B{row}").value or "").strip().casefold()
        legacy_frequency = label == f"reg freq {row - 16}"
        units = "frequency in microHz" if legacy_frequency else "period in minutes"
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = math.nan
        if isinstance(value, bool) or not math.isfinite(number) or number < 0:
            raise ValueError(f"'Python Values'!{address} must contain a nonnegative {units}.")
        if number == 0:
            continue

        frequency = number / 1_000_000 if legacy_frequency else (1 / 60) / number
        if not math.isfinite(frequency) or frequency <= 0:
            raise ValueError(f"'Python Values'!{address} contains a {units} outside the supported range.")
        # F1 requires more than two samples per cycle at its one-minute time step.
        if frequency >= 0.5 / 60:
            period = (1 / 60) / frequency
            raise RegulationPeriodTooShort(
                f"Period {row - 16} is {period:g} minutes. "
                "Enter a period longer than 2 minutes, or leave it blank or enter 0 to skip it."
            )
        frequencies.append(frequency)
        if slots is not None:
            slots.append(row - 17)
    return frequencies


def read_Excel(pyvals_sheet, *, ace_file=None):
    season = str(pyvals_sheet.range("C2").value or "").strip().title()
    if season not in {"Spring", "Summer", "Fall", "Winter"}:
        raise ValueError("'Python Values'!C2 must contain Spring, Summer, Fall, or Winter.")
    day_type = pyvals_sheet.range("C3").value
    if isinstance(day_type, str):
        label = day_type.strip().casefold()
        day_type = {
            "weekday": True, "weekend": False,
            "true": True, "false": False, "yes": True, "no": False,
            "1": True, "0": False,
        }.get(label)
    if not isinstance(day_type, (bool, int, float)) or day_type not in (0, 1):
        raise ValueError("'Python Values'!C3 must contain Weekday or Weekend.")
    weekday = bool(day_type)
    regulation_start_time = read_regulation_start_time(pyvals_sheet.range("C4").value)
    regulation_duration_hours = pyvals_sheet.range("C5").value
    if (
        isinstance(regulation_duration_hours, bool)
        or not isinstance(regulation_duration_hours, (int, float))
        or not math.isfinite(regulation_duration_hours)
        or regulation_duration_hours <= 0
    ):
        raise ValueError("Calculator!N38 must contain a positive regulation duration in hours.")
    regulation_duration_minutes = regulation_duration_hours * 60
    device_label = pyvals_sheet.range("C6").value
    device_names = {
        "hpwh": "HPWH",
        "heat pump water heater": "HPWH",
        "heat pump water heaters": "HPWH",
        "erwh": "ERWH",
        "electric resistance water heater": "ERWH",
        "electric resistance water heaters": "ERWH",
        "hvac": "HVAC",
        "heating ventilation and air conditioning": "HVAC",
        "heating ventilation air conditioning": "HVAC",
        "ev": "EV",
        "ev charger": "EV",
        "electric vehicle": "EV",
        "electric vehicles": "EV",
        "electric vehicle charger": "EV",
        "dryer": "Dryer",
        "dryers": "Dryer",
        "clothes dryer": "Dryer",
        "clothes dryers": "Dryer",
        "battery": "Battery",
        "batteries": "Battery",
        "battery energy storage": "Battery",
        "battery energy storage system": "Battery",
    }
    # Normalize Excel labels while keeping the exact identifiers F1 expects.
    device_key = " ".join(
        str(device_label or "").casefold().replace("-", " ")
        .replace(",", " ").replace("&", " and ").split()
    )
    try:
        selected_device = device_names[device_key]
    except KeyError:
        raise ValueError(
            f"Unsupported flex load in 'Python Values'!C6: {device_label!r}. "
            "Choose Heat Pump Water Heater, Electric Resistance Water Heater, "
            "HVAC, Electric Vehicle, Dryer, or Battery."
        ) from None

    device_params = read_device_params(pyvals_sheet, selected_device)

    direction_value = pyvals_sheet.range("C16").value
    direction_key = "" if direction_value is None else str(direction_value).strip().casefold()
    # Excel uses generation directions. The simulator uses consumption directions.
    direction_names = {"inc": "load_down", "dec": "load_up", "both": "both", "": "both"}
    if direction_key not in direction_names:
        raise ValueError(
            f"'Python Values'!C16 must contain INC, DEC, or Both. Got {direction_value!r}."
        )

    params = {
        "season": season,
        "weekday": weekday,
        "regulation_start_time": regulation_start_time,
        "regulation_duration_minutes": regulation_duration_minutes,
        "regulation_direction": direction_names[direction_key],
        "selected_device": selected_device,
        "device_parameters": device_params
    }

    if ace_file is None:
        slots = []
        params["regulation_frequencies_hz"] = read_regulation_frequencies(pyvals_sheet, slots=slots)
        params["period_slots"] = slots

    return params



def period_rows(runs):
    rows = []
    for run in runs:
        if "period_minutes" not in run:
            continue
        period = run["period_minutes"]
        label = "Recorded ACE" if period is None else f"{period:g} min"
        score = run["performance_score"]
        if score is not None:
            label += " - Pass" if score >= 0.75 else " - Below 0.75"
        rows.append([label, score if score is not None else "Unavailable",
                     run.get("active_tracking_score")])
    return rows


def write_Excel(calc_sheet, results, *, period_slots=None):
    calc_sheet.range("M29:N30").value = [
        ["Regulation Capacity (DEC) (kW/device)", results["up_regulation_capacity_kw_per_device"]],
        ["Regulation Capacity (INC) (kW/device)", results["down_regulation_capacity_kw_per_device"]],
    ]
    calc_sheet.range("E16").value = results["output_folder"] #output folder
    runs = results.get("frequency_sweep", [results])
    scores = (run["performance_score"] for run in runs if run["performance_score"] is not None)
    calc_sheet.range("N31").value = max(scores, default=None)
    # Preserve skipped input positions and clear stale scores on every run.
    values = [[None], [None], [None]]
    if "frequency_sweep" in results:
        slots = range(3) if period_slots is None else period_slots
        for slot, run in zip(slots, runs):
            values[slot][0] = run["performance_score"]
    calc_sheet.range("K39:K41").value = values
    rows = period_rows(runs)
    # calc_sheet.range("M50:O53").clear_contents()
    # if rows:
    #     header = calc_sheet.range("M50:O50")
    #     header.value = [["Signal / result at 0.75", "Performance score", "Active"]]
    #     header.color = (30, 72, 92)
    #     header.font.color = (255, 255, 255)
    #     header.font.bold = True
    #     calc_sheet.range("M51").value = rows
    #     calc_sheet.range("N51:O53").number_format = "0.0000"

    plot_name = "OCHRE_Normalized_Regulation_Plot"
    plot_paths = [
        run["regulation_plot_path"]
        for run in runs
        if run["regulation_plot_path"] is not None
    ]
    picture_names = [
        plot_name if index == 1 else f"{plot_name}_{index}"
        for index in range(1, len(plot_paths) + 1)
    ]

    for picture in list(calc_sheet.pictures):
        name = picture.name
        if name == plot_name or name.startswith(f"{plot_name}_"):
            if name not in picture_names:
                picture.delete()

    anchor = calc_sheet.range("R2")
    top = anchor.top
    for name, path in zip(picture_names, plot_paths):
        picture = calc_sheet.pictures.add(
            path, name=name, update=True, left=anchor.left, top=top, width=504,
        )
        # xlwings preserves the old position on update.
        picture.left = anchor.left
        picture.top = top
        top += picture.height + 12


def choose_ace_file():
    """Return ACE command-line arguments, an empty list for sine, or None to cancel."""
    from tkinter import Tk, filedialog, messagebox, simpledialog

    dialog = Tk()
    dialog.withdraw()
    dialog.attributes("-topmost", True)
    try:
        use_ace = messagebox.askyesnocancel(
            "Regulation signal",
            "Use recorded ACE for this run?\n\n"
            "Yes: Browse for an ACE CSV or Excel workbook\n"
            "No: Use the Calculator's sine periods",
            default=messagebox.NO, parent=dialog,
        )
        if use_ace is not True:
            return [] if use_ace is False else None
        path = filedialog.askopenfilename(
            title="Select ACE signal file", parent=dialog,
            filetypes=[("ACE files", ("*.csv", "*.xlsx", "*.xlsm")), ("CSV files", "*.csv"),
                       ("Excel workbooks", ("*.xlsx", "*.xlsm"))],
        )
        if not path:
            return None
        start = simpledialog.askstring(
            "Historical ACE start",
            "Enter the start date and time as shown in the ACE file\n"
            "(e.g., 2025-07-15 17:00). Leave blank to start at the earliest timestamp.",
            parent=dialog,
        )
        if start is None:
            return None
        arguments = ["--ace-file", path]
        file_scale = messagebox.askyesnocancel(
            "ACE scaling for MW data",
            "Use the same scale across different time windows?\n\n"
            "Yes: Divide by the largest absolute ACE in the entire file.\n"
            "No: Divide by the peak in this replay window only.\n"
            "Per-unit data stays unchanged.",
            default=messagebox.NO, parent=dialog,
        )
        if file_scale is None:
            return None
        if file_scale:
            arguments.extend(["--ace-scale", "file"])
        if start.strip():
            arguments.extend(["--ace-start", start.strip()])
        return arguments
    finally:
        dialog.destroy()


def main(*, launcher_path=__file__, home_count=None, home_initialization_limit=None):
    from Setup import setup_env

    launcher_path = Path(launcher_path).resolve()
    parser = argparse.ArgumentParser(description="Prepare OCHRE and run F1 with a monitor")
    parser.add_argument("--workbook", help="Optional Excel workbook to read")
    parser.add_argument("--params", help="JSON simulation parameters when no workbook is supplied")
    parser.add_argument("--ace-file", "--ace-csv", type=lambda path: str(Path(path).resolve()),
                        help="Use recorded ACE from a CSV or Excel workbook")
    parser.add_argument("--ace-start", help="Historical start timestamp within the selected ACE file")
    parser.add_argument("--ace-scale", choices=("window", "file"))
    parser.add_argument(
        "--regulation-direction", choices=("load_up", "load_down", "both"),
        help="Override the workbook direction. Defaults to both when no direction is supplied.",
    )
    parser.add_argument("--output-folder", help="Existing results folder; prompts when omitted")
    parser.add_argument("--show-plots", "--show_plots", action="store_true")
    parser.add_argument("--inside-monitor", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--environment-ready", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    if not args.inside_monitor:
        signal_args = []
        if args.ace_file is None and (args.workbook or not args.params):
            signal_args = choose_ace_file()
            if signal_args is None:
                return
        monitor_script = Path(__file__).resolve().parent / "Setup" / "monitor.py"
        command = [
            sys.executable, "-u", str(monitor_script),
            "--py_exe", sys.executable, "--script", str(launcher_path),
            "--script-args", "--inside-monitor", *sys.argv[1:], *signal_args,
        ]
        subprocess.run(command, check=True, cwd=setup_env.PROJECT_FOLDER)
        return

    if not args.workbook and not args.params:
        from tkinter import Tk
        from tkinter.filedialog import askopenfilename
        dialog = Tk()
        dialog.withdraw()
        try:
            args.workbook = askopenfilename(
                title="Select OCHRE calculator workbook", parent=dialog,
                initialdir=setup_env.PROJECT_FOLDER,
                filetypes=[("Excel workbooks", "*.xlsm *.xlsx")],
            )
        finally:
            dialog.destroy()
        if not args.workbook:
            raise RuntimeError("No workbook selected; simulation cancelled.")

    if not args.environment_ready:
        python_venv = setup_env.prepare_environment()
        command = [str(python_venv), "-u", str(launcher_path),
                   "--environment-ready", "--inside-monitor"]
        if args.workbook:
            command.extend(["--workbook", str(Path(args.workbook).resolve())])
        if args.output_folder:
            command.extend(["--output-folder", args.output_folder])
        if args.params:
            command.extend(["--params", args.params])
        if args.ace_file:
            command.extend(["--ace-file", args.ace_file])
        if args.ace_start:
            command.extend(["--ace-start", args.ace_start])
        if args.ace_scale:
            command.extend(["--ace-scale", args.ace_scale])
        if args.regulation_direction is not None:
            command.extend(["--regulation-direction", args.regulation_direction])
        if args.show_plots:
            command.append("--show-plots")
        completed = subprocess.run(command, cwd=setup_env.PROJECT_FOLDER)
        if completed.returncode:
            raise SystemExit(completed.returncode)
        return

    params = json.loads(args.params) if args.params else None
    if args.workbook:
        import xlwings as xw
        wb = xw.Book(args.workbook)
        try:
            params = read_Excel(wb.sheets("Python Values"), ace_file=args.ace_file)
        except RegulationPeriodTooShort as exc:
            from tkinter import Tk, messagebox

            dialog = Tk()
            dialog.withdraw()
            dialog.attributes("-topmost", True)
            try:
                messagebox.showwarning("Regulation period too short", str(exc), parent=dialog)
            finally:
                dialog.destroy()
            raise SystemExit(3) from None

    results_folder = setup_env.resolve_results_folder(args.output_folder)
    if params is None:
        parser.error("Supply --workbook or --params for F1 simulation parameters.")
    if args.ace_file:
        params["ace_file"] = args.ace_file
    if args.ace_start:
        params["ace_start"] = args.ace_start
    if args.ace_scale:
        params["ace_scale"] = args.ace_scale
    if args.regulation_direction is not None:
        params["regulation_direction"] = args.regulation_direction
    if home_count is not None:
        params["home_count"] = home_count
    if home_initialization_limit is not None:
        params["home_initialization_limit"] = home_initialization_limit
    with tempfile.TemporaryDirectory(prefix="ochre_results_") as handoff:
        results_file = Path(handoff) / "results.json"
        setup_env.run_script(
            sys.executable, results_folder, show_plots=args.show_plots,
            params=json.dumps(params, default=str), results_file=results_file,
            monitored=False,
        )
        if not results_file.is_file():
            raise RuntimeError("F1 did not produce completed results; Excel was not updated.")
        results = json.loads(results_file.read_text(encoding="utf-8"))
    if args.workbook:
        write_Excel(wb.sheets("Calculator"), results, period_slots=params.get("period_slots"))
    print(json.dumps(results), flush=True)
    return results


if __name__ == "__main__":
    main()
