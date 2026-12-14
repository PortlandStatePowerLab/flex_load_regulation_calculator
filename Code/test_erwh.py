"""Exercise the same thermostat settings used by the baseline and dispatch."""
import datetime as dt
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import pandas as pd
import B_Common as common
import B2_Regulation as regulation
from B_ControlSignals import determine_control


class ResistanceHeaterTests(unittest.TestCase):
    def settings(self, low, high, device="ERWH"):
        defaults = dict(WH_TdeadbandF=7, WH_Tcontrol_LOADdeadbandF=2,
                        WH_TbaselineC=common.f_to_c(130), t_res=1)
        controller = dict(min_water_temperature_f=low, max_water_temperature_f=high,
                          response_time_s=30, control_interval_s=120)
        return common.apply_device_parameters(
            defaults, device, {"controller": controller}, Path(__file__).resolve().parent
        )

    def test_control_bands(self):
        for low, high in [(120, 130), (118, 121), (105, 145)]:
            with self.subTest(low=low, high=high):
                settings = self.settings(low, high)
                bands = []
                for mode in ("S", "NORMAL", "LU"):
                    command = determine_control(
                        {"WH": mode}, {}, settings, dt.datetime(2018, 1, 18)
                    )["Water Heating"]
                    off = command["Setpoint"]
                    on = off - command["Deadband"]
                    self.assertLess(on, off)
                    bands.append((on, off))
                self.assertAlmostEqual(bands[0][0], common.f_to_c(low))
                self.assertAlmostEqual(bands[2][1], common.f_to_c(high))
                for shed, normal, load in zip(*bands):
                    self.assertLess(shed, normal)
                    self.assertLess(normal, load)
                self.assertEqual(settings["WH_TinitC"], bands[1][1])
                self.assertEqual(settings["CONTROL_INTERVAL_STEPS"], 2)
                self.assertEqual(settings["DEVICE_RESPONSE_TIME_S"], 30)

    def test_other_water_heaters_keep_their_settings(self):
        self.assertEqual(self.settings(120, 130, "HPWH")["WH_TbaselineC"],
                         common.f_to_c(130))

    def test_example_thermostat_triggers(self):
        settings = self.settings(120, 130)
        for mode, low, high in [("S", 120, 122), ("NORMAL", 122.5, 127.5), ("LU", 126, 130)]:
            command = determine_control(
                {"WH": mode}, {}, settings, dt.datetime(2018, 1, 18)
            )["Water Heating"]
            self.assertAlmostEqual(command["Setpoint"], common.f_to_c(high))
            self.assertAlmostEqual(command["Setpoint"] - command["Deadband"], common.f_to_c(low))

    def test_inverted_or_empty_range(self):
        for low in (130, 140):
            with self.assertRaisesRegex(ValueError, "below maximum"):
                self.settings(low, 130)

    @staticmethod
    def capacity(n):
        return pd.DataFrame({
            "Time": pd.date_range("2018-01-18", periods=n, freq="min"),
            "Up Capacity (kW)": 44., "Down Capacity (kW)": 0.,
            "ERWH charge (kWh thermal)": 10.,
            "ERWH accessible charge (kWh thermal)": 6.,
            "ERWH deferral (kWh thermal)": 3.,
        })

    @staticmethod
    def tank():
        return SimpleNamespace(
            model=SimpleNamespace(states=np.array([55., 50., 45.]),
                                  capacitances=np.array([36000., 72000., 108000.])),
            t_upper_idx=0, t_lower_idx=1, mode="Off", end_use="Water Heating",
            is_electric=True, electric_kw=0., capacity_rated=5500.,
            run_thermostat_control=lambda: "Lower On")

    def test_weighted_nodes_and_accessible_volume(self):
        cfg = self.settings(104, 140)  # 40 to 60 C
        wh = self.tank()
        # Node energies to the upper limit are 0.05, 0.20 and 0.45 kWh.
        np.testing.assert_allclose(common.erwh_reserve(wh, cfg), [.70, .50, .25])
        self.assertFalse(hasattr(wh, "setpoint_temp"))
        wh.run_thermostat_control = lambda: "Upper On"
        self.assertAlmostEqual(common.erwh_reserve(wh, cfg)[2], .05)
        wh.mode = "Lower On"
        self.assertEqual(common.erwh_reserve(wh, cfg)[2], 0.)
        wh.mode = "Off"
        wh.model.states[0] = 60.
        self.assertEqual(common.erwh_reserve(wh, cfg)[2], 0.)
        wh.model.states[0] = 40.
        self.assertEqual(common.erwh_reserve(wh, cfg)[1], 0.)

    def test_bad_nodes(self):
        wh = self.tank()
        for invalid in ([1, 2], [1, 0, 2], [1, 2, float("nan")]):
            wh.model.capacitances = invalid
            with self.assertRaises(ValueError):
                common.erwh_reserve(wh, self.settings(104, 140))

    def test_energy_limits_use_direction_and_most_demanding_period(self):
        config = self.settings(120, 130)
        data = self.capacity(60)
        signals = [[1] * 30 + [-0.25] * 30, [-1] * 15 + [0] * 45]
        limits = regulation.erwh_energy_limits(config, data, signals)
        np.testing.assert_allclose(limits, [12, 12])
        self.assertEqual(limits, regulation.erwh_energy_limits(config, data, reversed(signals)))
        self.assertIsNone(regulation.erwh_energy_limits(config, data, [[1] * 60])[1])
        config["SIZE_CAPACITY_FOR_REGULATION_WINDOW"] = True
        config["ERWH_ENERGY_LIMITS_KW"] = limits
        summary = {"capacity_availability_quantile": .1}
        self.assertEqual(regulation.dispatch_capacities(data, summary, config), (limits[0], 0))
        config["DEVICE_TYPE"] = "HPWH"
        self.assertEqual(regulation.dispatch_capacities(data, summary, config), (44, 0))

    def test_prefix_and_window(self):
        config = self.settings(120, 130)
        config.update(REGULATION_START_TIME="00:01", REGULATION_DURATION_MINUTES=4)
        data = self.capacity(5)
        data.loc[0, "ERWH accessible charge (kWh thermal)"] = 0.
        data.loc[2, "ERWH charge (kWh thermal)"] = .1
        signal = pd.Series([1, 1, -1, 1], index=data.Time.iloc[1:])
        # 0.1 kWh at minute two limits DEC despite the later recovery.
        np.testing.assert_allclose(regulation.erwh_energy_limits(config, data, [signal]), [3, 180])
        for bad in (signal.iloc[1:], [0, 1, float("nan"), 0]):
            with self.assertRaises(ValueError):
                regulation.erwh_energy_limits(config, data, [bad])
        with self.assertRaisesRegex(ValueError, "baseline"):
            regulation.erwh_energy_limits(config, data[["Time"]], [signal])

    def test_anticipate_cutoff_without_mutating_tank_or_queue(self):
        cfg = self.settings(104, 140)
        wh = self.tank()
        wh.mode = "Upper On"
        wh.electric_kw = 5.5
        state = {"active_mode": "LU", "pending": None}
        home = {"controlled": SimpleNamespace(equipment={"heater": wh}),
                "command_state": {"WH": state},
                "home_info": {"participating_end_uses": ["Water Heating"],
                              "response_delays_seconds": {"WH": 30}}}
        now = dt.datetime(2018, 1, 18)
        self.assertEqual(regulation._erwh_retirements([home], now, cfg), {1: 5.5})
        self.assertEqual(state, {"active_mode": "LU", "pending": None})
        self.assertEqual(wh.mode, "Upper On")
        self.assertTrue(home["erwh_retiring"])
        wh.mode = "Lower On"
        self.assertEqual(regulation._erwh_retirements([home], now, cfg), {})
        self.assertFalse(home["erwh_retiring"])
        state["pending"] = {"mode": "NORMAL"}
        wh.mode = "Upper On"
        self.assertEqual(regulation._erwh_retirements([home], now, cfg), {})

    def test_dispatch_replaces_expected_cutoff_only_once(self):
        cfg = self.settings(104, 140)
        cfg.update(FEEDBACK_GAIN=1., TRACKING_DEADBAND_KW=0.,
                   MAX_RESPONSE_CHANGE_KW_PER_INTERVAL=None)
        retiring, spare = self.tank(), self.tank()
        retiring.mode, retiring.electric_kw = "Upper On", 5.5
        homes = [
            {"controlled": SimpleNamespace(equipment={"heater": tank}),
             "command_state": {"WH": {"active_mode": mode, "pending": None}},
             "home_info": {"participating_end_uses": ["Water Heating"],
                           "response_delays_seconds": {"WH": 30}}}
            for tank, mode in [(retiring, "LU"), (spare, "NORMAL")]
        ]
        options = [{"index": 1, "home": homes[1], "device": "WH", "mode": "LU",
                    "delta_kw": 5.5, "count": 0}]
        with patch.object(regulation, "_dispatch_candidates", return_value=options):
            result = regulation.dispatch_regulation_signal(
                homes, 1., 5.5, 5.5, 0., cfg, dt.datetime(2018, 1, 18))
        self.assertEqual(result["target_delta_kw"], 5.5)
        self.assertEqual(result["ERWH forecast cutoff (kW)"], 5.5)
        self.assertEqual(homes[0]["device_modes"]["WH"], "NORMAL")
        self.assertEqual(homes[1]["device_modes"]["WH"], "LU")
        self.assertEqual(result["dispatched_units"], 1)
