from __future__ import annotations

from datetime import datetime, timedelta, timezone
import unittest

from smart_home_mcp.analysis import summarize_power


START = datetime(2026, 12, 4, 8, 30, tzinfo=timezone.utc)
END = START + timedelta(minutes=20)


def point(minutes: float, state: str, **kwargs: object) -> dict:
    return {"state": state, "last_updated": (START + timedelta(minutes=minutes)).isoformat(), **kwargs}


class PowerAnalysisTests(unittest.TestCase):
    def test_energy_is_time_weighted_not_sample_average(self) -> None:
        result = summarize_power([point(0, "1500"), point(10, "0"), point(11, "0")], START, END, "W")
        self.assertEqual(result["estimated_energy_wh"], 250)
        self.assertEqual(result["time_weighted_mean_w"], 750)
        self.assertEqual(result["known_duration_seconds"], 1200)
        self.assertEqual(result["observed_peak_w"], 1500)
        self.assertEqual(result["above_threshold_seconds"], 600)
        self.assertEqual(result["threshold_episode_count"], 1)
        self.assertTrue(result["threshold_episodes"][0]["left_censored"])
        self.assertFalse(result["threshold_episodes"][0]["right_censored"])

    def test_unknown_and_unavailable_create_gaps_not_zero(self) -> None:
        result = summarize_power([point(0, "1200"), point(5, "unknown"), point(10, "unavailable"),
                                  point(15, "600")], START, END, "W")
        self.assertEqual(result["known_duration_seconds"], 600)
        self.assertEqual(result["unknown_duration_seconds"], 600)
        self.assertEqual(result["coverage_ratio"], 0.5)
        self.assertEqual(result["estimated_energy_wh"], 150)
        self.assertEqual(result["time_weighted_mean_w"], 900)
        self.assertEqual(result["missing_sample_count"], 2)
        self.assertEqual(result["threshold_episode_count"], 2)
        self.assertTrue(result["threshold_episodes"][0]["right_censored"])
        self.assertTrue(result["threshold_episodes"][1]["left_censored"])

    def test_missing_initial_state_does_not_backfill(self) -> None:
        result = summarize_power([point(10, "1200")], START, END, "W")
        self.assertFalse(result["has_initial_state"])
        self.assertEqual(result["estimated_energy_wh"], 200)
        self.assertEqual(result["coverage_ratio"], 0.5)
        self.assertEqual(result["observed_min_w"], 1200)
        self.assertTrue(result["threshold_episodes"][0]["left_censored"])

    def test_initial_anchor_before_window_is_clipped_and_later_values_excluded(self) -> None:
        result = summarize_power([point(-10, "1000"), point(10, "0"), point(25, "9999")], START, END, "W")
        self.assertAlmostEqual(result["estimated_energy_wh"], 1000 / 6)
        self.assertEqual(result["observed_peak_w"], 1000)
        self.assertEqual(result["numeric_sample_count"], 2)
        self.assertTrue(result["threshold_episodes"][0]["left_censored"])
        self.assertEqual(result["coverage_basis"], "recorded_state_continuity_not_sensor_polling")
        self.assertEqual(result["maximum_hold_seconds"], 600)

    def test_newest_anchor_wins_and_unknown_anchor_is_not_numeric(self) -> None:
        result = summarize_power([point(-10, "1000"), point(-1, "unknown"), point(10, "0")], START, END, "W")
        self.assertTrue(result["has_initial_state"])
        self.assertEqual(result["coverage_ratio"], 0.5)
        self.assertEqual(result["estimated_energy_wh"], 0)
        self.assertEqual(result["above_threshold_seconds"], 0)

    def test_empty_and_all_unknown_do_not_claim_zero_power(self) -> None:
        for samples in ([], [point(0, "unavailable"), point(1, "unknown")]):
            with self.subTest(samples=samples):
                result = summarize_power(samples, START, END, "W")
                self.assertIsNone(result["estimated_energy_wh"])
                self.assertIsNone(result["time_weighted_mean_w"])
                self.assertIsNone(result["observed_peak_w"])
                self.assertEqual(result["coverage_ratio"], 0)

    def test_nonfinite_values_are_missing_not_extrema(self) -> None:
        result = summarize_power([point(0, "NaN"), point(5, "inf"), point(10, "-Infinity"),
                                  point(15, "100")], START, END, "W")
        self.assertEqual(result["missing_sample_count"], 3)
        self.assertEqual(result["coverage_ratio"], 0.25)
        self.assertEqual(result["observed_peak_w"], 100)
        self.assertAlmostEqual(result["estimated_energy_wh"], 100 / 12)

    def test_sorting_and_duplicate_timestamp_resolution_are_explicit(self) -> None:
        result = summarize_power([point(10, "600"), point(0, "1200"), point(10, "0")], START, END, "W")
        self.assertEqual(result["duplicate_timestamp_count"], 1)
        self.assertEqual(result["estimated_energy_wh"], 200)
        self.assertTrue(any("Duplicate" in value for value in result["warnings"]))

    def test_kw_conversion_and_explicit_historical_units(self) -> None:
        result = summarize_power([point(0, "1.5")], START, END, "kW")
        self.assertEqual(result["estimated_energy_wh"], 500)
        self.assertEqual(result["observed_peak_w"], 1500)
        result = summarize_power([point(0, "1.5", attributes={"unit_of_measurement": "kW"}),
                                  point(10, "500", attributes={"unit_of_measurement": "W"})], START, END, "W")
        self.assertAlmostEqual(result["estimated_energy_wh"], 1000 / 3)

    def test_missing_or_unrecognized_unit_is_not_assumed(self) -> None:
        for unit in ("", "watts", "V", None):
            with self.subTest(unit=unit):
                with self.assertRaises(ValueError):
                    summarize_power([point(0, "1000")], START, END, unit)

    def test_threshold_episodes_merge_high_samples_and_track_real_edges(self) -> None:
        result = summarize_power([point(0, "0"), point(1, "1000"), point(2, "1200"), point(3, "0"),
                                  point(4, "1200"), point(5, "0")], START, END, "W")
        self.assertEqual(result["threshold_episode_count"], 2)
        self.assertEqual(result["threshold_episodes"][0]["duration_seconds"], 120)
        self.assertEqual(result["above_threshold_seconds"], 180)
        for episode in result["threshold_episodes"]:
            self.assertFalse(episode["left_censored"])
            self.assertFalse(episode["right_censored"])

    def test_window_end_is_censored_unless_boundary_reading_confirms_low(self) -> None:
        open_ended = summarize_power([point(0, "0"), point(5, "1500")], START, END, "W")
        self.assertTrue(open_ended["threshold_episodes"][0]["right_censored"])
        closed = summarize_power([point(0, "0"), point(5, "1500"), point(20, "0")], START, END, "W")
        self.assertFalse(closed["threshold_episodes"][0]["right_censored"])
        self.assertEqual(open_ended["estimated_energy_wh"], closed["estimated_energy_wh"])

    def test_timezone_offsets_preserve_elapsed_time(self) -> None:
        moscow = timezone(timedelta(hours=3))
        result = summarize_power([{"state": "1200", "last_changed": "2026-12-04T11:30:00+03:00"}],
                                 START.astimezone(moscow), END.astimezone(moscow), "W")
        self.assertEqual(result["estimated_energy_wh"], 400)
        self.assertEqual(result["start"], START.isoformat())

    def test_unsafe_input_is_rejected_instead_of_joining_across_unlocated_gap(self) -> None:
        for bad in ([point(0, "1000"), {"state": "unknown"}],
                    [point(0, "1000"), {"state": "unknown", "last_updated": "not-a-date"}],
                    [{"state": "1000", "last_updated": "2026-12-04T08:30:00"}]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    summarize_power(bad, START, END, "W")
        with self.assertRaises(ValueError):
            summarize_power([point(0, "1000")], START, END, "W", truncated=True)
        with self.assertRaises(ValueError):
            summarize_power([], START.replace(tzinfo=None), END, "W")
        with self.assertRaises(ValueError):
            summarize_power([], END, START, "W")
        for threshold in (float("nan"), float("inf"), -1, True):
            with self.assertRaises(ValueError):
                summarize_power([], START, END, "W", threshold)
        with self.assertRaises(ValueError):
            summarize_power([point(0, "1e308")], START, END, "W")

    def test_long_episode_list_is_explicitly_truncated_but_totals_are_complete(self) -> None:
        samples = [point(i / 10, "1200" if i % 2 else "0") for i in range(220)]
        end = START + timedelta(minutes=22)
        result = summarize_power(samples, START, end, "W")
        self.assertEqual(result["threshold_episode_count"], 110)
        self.assertEqual(len(result["threshold_episodes"]), 100)
        self.assertTrue(result["episodes_truncated"])
        self.assertEqual(result["above_threshold_seconds"], 660)
        self.assertEqual(result["mechanical_diagnosis"], "not_determined_from_electrical_data")


if __name__ == "__main__":
    unittest.main()
