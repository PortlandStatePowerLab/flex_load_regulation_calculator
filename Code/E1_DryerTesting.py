"""Run a two-day OCHRE baseline and regulation test with electric dryers."""

import argparse
import json
import math
from pathlib import Path
from shutil import copy2
from tempfile import mkdtemp
from xml.etree import ElementTree as ET

import A3_adjustXML as prepare
import B1_Baseline as baseline
import B2_Regulation as regulation
import C1_parse_OCHRE_data_final as parse_results
import C4_Performance_Score as score
import C5_Normalized_Reg_Plt as plot


PROJECT = Path(__file__).resolve().parent.parent
MINIMUM_HOMES = 430
DRYER_PARAMETERS = {
    "physical": {
        "rated_power_kw": 5.6,
        "cycle_energy_kwh": 2.5,
        "typical_cycle_duration_min": 60,
    },
    "controller": {
        "maximum_deferral_time_min": 15,
        "response_time_s": 30,
        "control_interval_s": 60,
    },
}


def stage_homes(input_dir, prepared_dir, limit, minimum_homes):
    """Stage inputs with electric dryers, converting only the copied HPXML."""
    buildings = input_dir / "bldg"
    if not buildings.is_dir():
        buildings = input_dir
    prepared_dir.mkdir()
    dryer_config, _, _ = prepare.build_device_config("Dryer", DRYER_PARAMETERS)
    selected = 0
    converted = 0
    for home in sorted(buildings.iterdir()):
        xml_file = home / "home.xml"
        schedule = home / "in.schedules.csv"
        if not xml_file.is_file() or not schedule.is_file():
            continue
        destination = prepared_dir / home.name
        destination.mkdir()
        try:
            tree = ET.parse(xml_file)
            fuel_path = ".//{*}ClothesDryer/{*}FuelType"
            needs_conversion = tree.findtext(fuel_path) != "electricity"
            if needs_conversion:
                prepare.convert_dryer(tree.getroot(), dryer_config)
                if tree.findtext(fuel_path) != "electricity":
                    raise ValueError("Could not add an electric dryer to the HPXML")
                for _, (prefix, uri) in ET.iterparse(xml_file, events=["start-ns"]):
                    ET.register_namespace(prefix, uri)
                tree.write(destination / xml_file.name, encoding="utf-8", xml_declaration=True)
            else:
                copy2(xml_file, destination)
            copy2(schedule, destination)
        except (ET.ParseError, OSError, ValueError, KeyError) as exc:
            print(f"Skipping {home.name}: {exc}", flush=True)
            (destination / xml_file.name).unlink(missing_ok=True)
            (destination / schedule.name).unlink(missing_ok=True)
            continue
        selected += 1
        converted += int(needs_conversion)
        if selected == limit:
            break
    if selected < minimum_homes:
        raise ValueError(
            f"Need at least {minimum_homes} electric-dryer homes, staged {selected} from {buildings}"
        )
    return selected, converted


def run_test(input_dir, output_dir, homes, season, weekday, minimum_homes=MINIMUM_HOMES,
             capacity_quantile=None):
    if capacity_quantile is not None and (
        not math.isfinite(capacity_quantile) or not 0 <= capacity_quantile <= 1
    ):
        raise ValueError("capacity_quantile must be between 0 and 1")
    output_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(mkdtemp(prefix="dryer_test_", dir=output_dir))
    prepared = run_dir / "inputs"
    staged, converted = stage_homes(input_dir, prepared, homes, minimum_homes)
    print(f"Dryer test results: {run_dir}", flush=True)
    print(f"Staged {staged} electric-dryer homes, including {converted} conversions. "
          f"At least {minimum_homes} must initialize successfully.", flush=True)

    options = dict(
        Season=season,
        Weekday=weekday,
        Output_Folder=str(run_dir),
        device_type="Dryer",
        device_parameters=DRYER_PARAMETERS,
        input_dir=prepared,
    )
    baseline_config = baseline.config_loading(**options)
    regulation_config = regulation.config_loading(**options)
    for config in (baseline_config, regulation_config):
        config.update(NUM_HOMES=staged, MIN_INITIALIZED_HOMES=minimum_homes)
        if capacity_quantile is not None:
            config["RELIABLE_CAPACITY_QUANTILE"] = capacity_quantile
    regulation_config["REGULATION_CAPACITY_MODE"] = "asymmetric"
    # The capacity offer is a tracking target, while the dispatch budget must
    # accommodate a whole dryer action, including release from curtailment.
    regulation_config["MAX_RESPONSE_CHANGE_KW_PER_INTERVAL"] = (
        DRYER_PARAMETERS["physical"]["rated_power_kw"]
    )
    baseline_summary, baseline_id = baseline.main()
    print(f"Baseline initialized {baseline_summary['homes_simulated']} homes "
          f"and skipped {baseline_summary['homes_failed']} initialization failures.", flush=True)
    print(f"Fixed dryer shed capacity: {baseline_summary['down_regulation_capacity_kw']:.3f} kW "
          f"(baseline quantile {baseline_summary['capacity_availability_quantile']:g}).",
          flush=True)
    controlled_summary, controlled_dir = regulation.main(
        baseline_run_id=baseline_id, sine_freq=1 / 60
    )
    parse_results.main(controlled_dir)
    response, plot_path = plot.main(run_dir=controlled_dir, no_show=True)
    performance = None
    if response["Target Delta (kW)"].abs().max() > 1e-9:
        performance = score.main(run_dir=controlled_dir)
    else:
        print("No nonzero shed target. Try another date, more homes, or a higher "
              "--capacity-quantile for a dispatch exercise.")
    summary = {
        "dryer_parameters": DRYER_PARAMETERS,
        "staged_homes": staged,
        "converted_homes": converted,
        "minimum_initialized_homes": minimum_homes,
        "baseline": baseline_summary,
        "controlled": controlled_summary,
        "plot": str(plot_path),
        "performance_score": performance,
    }
    summary_path = run_dir / "dryer_test_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, allow_nan=False), encoding="utf-8")
    print(f"Dryer test summary: {summary_path}", flush=True)
    return summary_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--homes", type=int, metavar="LIMIT",
        help="Maximum homes to attempt (default: all eligible homes)",
    )
    parser.add_argument("--min-homes", type=int, default=MINIMUM_HOMES,
                        help=f"Minimum homes that must initialize (default: {MINIMUM_HOMES})")
    parser.add_argument(
        "--capacity-quantile", type=float,
        help="Baseline shed-capacity quantile for the fixed target (default: shared setting, "
             "use 1.0 to reproduce the peak-capacity test)",
    )
    parser.add_argument("--season", choices=("Spring", "Summer", "Fall", "Winter"), default="Winter")
    parser.add_argument("--weekend", action="store_true", help="Use a weekend reporting day")
    parser.add_argument("--input-dir", type=Path, default=PROJECT.parent / "Dryer All Portland Input Files")
    parser.add_argument("--output-dir", type=Path, default=PROJECT / "Results_DryerTesting")
    args = parser.parse_args()
    if args.min_homes < 1:
        parser.error("--min-homes must be at least 1")
    if args.homes is not None and args.homes < args.min_homes:
        parser.error("--homes must be at least --min-homes")
    if args.capacity_quantile is not None and not 0 <= args.capacity_quantile <= 1:
        parser.error("--capacity-quantile must be between 0 and 1")
    run_test(args.input_dir.resolve(), args.output_dir.resolve(), args.homes,
             args.season, not args.weekend, minimum_homes=args.min_homes,
             capacity_quantile=args.capacity_quantile)


if __name__ == "__main__":
    main()
