# Flex Load Regulation Calculator

An Excel calculator that estimates how much frequency regulation residential devices can provide and how closely they can follow a changing grid signal. The calculator uses [OCHRE](https://github.com/NREL/OCHRE) to simulate devices in Portland-area homes.

- **Loads** include heat pump water heaters (HPWH), electric resistance water heaters (ERWH), HVAC, EV chargers, clothes dryers, and home batteries. Each run tests one load type.
- **Regulation directions** are named from the generation side. INC means reducing consumption or increasing export. DEC means increasing consumption or reducing export. The workbook offers INC only for clothes dryers and EV chargers.
- **Regulation signals** include sine waves with user-selected periods and recorded Area Control Error (ACE) from a CSV or Excel file.

## Current status

The calculator is in internal beta for Windows desktop Excel. The workbook launcher currently targets **10 successfully initialized homes**, with up to 150 initialization attempts. These runs are useful for testing the workflow. Fleet capacity and tracking depend on the selected homes and simulation window.

Before external distribution, test a clean installation on a separate Windows computer, package a workbook with prior results cleared, and align the PDF guide with the current interface. Page 15 of the guide still mentions microhertz. Enter periods in **minutes** in the current workbook.

## Requirements

- Windows with desktop Microsoft Excel and permission to run the workbook's VBA macros.
- [Python 3.12.10](https://www.python.org/downloads/release/python-31210/) (64-bit Windows installer). The launcher checks for this exact version.
- A writable calculator folder and internet access for dependency setup. Setup creates `.venv` if needed and invokes pip each time it prepares the environment.

## Quick start

1. Clone this repository or choose **Download ZIP** from the **Code** menu on GitHub and extract the ZIP. Keep the extracted folder structure intact, including code, weather, metadata, and building inputs.
2. Open [ExcelRegulationCalculator-121126.xlsm](ExcelRegulationCalculator-121126.xlsm) in desktop Excel and enable macros if prompted.
3. On **Calculator**, select a **Type of Flex Load**. Use **Import Flex Load** to load a matching file from [Example Regulation XMLs](Example%20Regulation%20XMLs/), or enter the device values in the workbook. Fill in each input that has a variable name beside it.
4. Set the regulation direction, season, weekday or weekend, start time, and duration in hours. Use a whole number of minutes and at least 31 minutes to get a performance score. For example, enter 0.6 hours for 36 minutes. Shorter windows can produce plots.
5. Click **Run OCHRE**. Choose a signal as described below, then select an existing folder for the results. The first run creates `.venv` and installs the packages in `requirements.txt`. The monitor shows setup and simulation progress.

## Choosing a regulation signal

**Sine waves.** Before starting the run, enter at least one regulation period on the **Calculator** sheet. The period is the time for one full cycle in minutes. You can enter up to three periods and leave unused entries blank or set them to zero. Choose **No** when asked whether to use recorded ACE.

**Recorded ACE.** Choose **Yes** and select a `.csv`, `.xlsx`, or `.xlsm` file with date-and-time and numeric ACE columns. Use headers such as `Timestamp` and `ACE`. Enter the starting date and time as it appears in the file, or leave the prompt blank to start at the earliest timestamp. Make sure the file covers the full requested duration. Python aligns the data with the simulation time steps. If any ACE value falls outside âˆ’1 to +1, the calculator treats the data as MW and normalizes the selected segment by its peak absolute ACE. Otherwise it treats the values as already normalized.

For MW data, choose **Yes** in the scaling prompt to use the largest absolute value in the entire source file across multiple windows. **No** keeps the default window peak after resampling. The run's `regulation_manifest.json` records the scale, peak in MW, historical start, and gap count. The monitor flags gaps in the replay longer than three times the file's median positive sampling interval. Check the interpolated portion before relying on the score.

The sine wave starts at zero at the selected start time. INC starts with a load reduction. DEC and Both start with a load increase. Periods of two minutes or less are rejected at one-minute resolution. The monitor warns when there are at most two control opportunities per cycle, using the device interval rounded up to whole simulation steps. You can still run these tests.

## Understanding the results

The **Calculator** sheet shows estimated DEC and INC capacities in **kW per device**, a performance score, and a plot comparing the requested signal with the simulated response. The performance score combines delay, correlation, and precision. **Both** allows the simulated fleet to use different capacities in each direction.

**K39:K41** show the performance scores for the periods in **N39:N41** on the same rows. Skipped or unscored periods stay blank. **N31** shows the highest available performance score. Recorded ACE has no sine-period row. Its score appears in **N31** when available. The workbook shows a plot for each period with a plottable result.

The exported `C4_performance_summary.json` includes an **Active tracking score** when available. It uses samples with an absolute request above 0.000000001 kW and reports one minus the ratio of total absolute tracking error to total absolute requested power, floored at zero. Compare it with the plot and the overall score. The 0.75 threshold used in testing is a project benchmark.

The calculator writes time series, summaries, and plots to a run folder inside the results folder you selected. The workbook displays the run folder path when results are available. The results folder can be outside the calculator folder. Rerun after changing simulation inputs. Failed or canceled runs can leave the previous results visible.

## Repository contents

| Path | Contents |
|---|---|
| [ExcelRegulationCalculator-121126.xlsm](ExcelRegulationCalculator-121126.xlsm) | Excel inputs, VBA controls, calculations, and results |
| [Code/main_10home.py](Code/main_10home.py) | Excel launcher targeting 10 successfully initialized homes, with up to 150 attempts |
| [Code/main.py](Code/main.py) | Excel inputs and results, signal selection, and simulation launch |
| [Code/F1_Main.py](Code/F1_Main.py) | Baseline and regulation workflow, ACE input, and signal tests |
| [Code/Setup/](Code/Setup/) | Python environment setup and progress monitor |
| [Example Regulation XMLs/](Example%20Regulation%20XMLs/) | Device files you can import into Excel |
| [All Portland Input Files/](All%20Portland%20Input%20Files/) | Portland-area building inputs and schedules |
| [requirements.txt](requirements.txt) | Python dependencies, including OCHRE and xlwings |
| [HistoricalACE - CAISO/](HistoricalACE%20-%20CAISO/) | CAISO's 2025 ACE, in 1- and 10-minute intervals |
| [Technical_Flex_Load_Calculator_User_Guide_Regulation](Technical_Flex_Load_Calculator_User_Guide_Regulation.pdf) | User guide for the calculator |

## Troubleshooting

| Problem | What to check |
|---|---|
| Excel blocks the macros | Close Excel. If you trust the download, right-click the extracted workbook, open **Properties**, and select **Unblock** if Windows offers it. On a managed PC, follow your organization's macro policy. |
| Python is missing or the version check fails | Install Python 3.12.10 and verify that `py -3.12 --version` reports `Python 3.12.10`. |
| Package installation fails | Check your internet connection and rerun the calculator. The monitor output can help identify the dependency that failed. |
| A sine period gives unexpected results | Confirm that you entered the period in minutes and that it is longer than twice the simulation reporting interval. |
| Dryer INC capacity is 0 kW/device | Check the down-capacity column in the baseline `capacity.csv` during the selected window. It shows how much load the fleet could shed at each timestep. A small fleet can have too many idle minutes for the 10th-percentile capacity to be positive. Try a window with more dryer activity. |
| Recorded ACE fails to load | Check the headers, full dates and times, numeric values, and coverage for the requested duration. Remove duplicate timestamps in the selected interval. |

## Where to start as a contributor

After setup, run the Python regression tests from the repository root.

```powershell
.venv/Scripts/python.exe -B -m unittest discover -s Code -p 'test*.py'
```

For Excel input and output changes, start with the **Calculator** and **Python Values** sheets and the Excel read and write functions in [Code/main.py](Code/main.py). For simulation changes, start with [Code/F1_Main.py](Code/F1_Main.py), then see [Code/B1_Baseline.py](Code/B1_Baseline.py) for the baseline, [Code/B2_Regulation.py](Code/B2_Regulation.py) for device control, and [Code/C4_Performance_Score.py](Code/C4_Performance_Score.py) for scoring.

## Acknowledgements

Alex Wardwell developed the regulation calculator as part of the Portland State University Power Engineering Lab's flexible load project, funded by the Northwest Energy Efficiency Alliance (NEEA). The calculator uses OCHRE, developed at the National Renewable Energy Laboratory (NREL).

## Contributors
- Othman Murad - [flex_load_reserve_calculator](https://github.com/PortlandStatePowerLab/flex_load_reserve_calculator) and [othman_neea_flex_load_calculator_26](https://github.com/PortlandStatePowerLab/othman_neea_flex_load_calculator_26)
- Thomas Metzler - [thomas_neea_flex_load_26](https://github.com/PortlandStatePowerLab/thomas_neea_flex_load_26)
