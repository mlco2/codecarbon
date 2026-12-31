import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

from codecarbon.core.emissions import Emissions
from codecarbon.emissions_tracker import (
    EmissionsTracker,
    OfflineEmissionsTracker,
    track_emissions,
)
from codecarbon.input import DataSource
from tests.testutils import get_custom_mock_open, get_test_data_source


def heavy_computation(run_time_secs: float = 3):
    end_time: float = (
        time.perf_counter() + run_time_secs
    )  # Run for `run_time_secs` seconds
    while time.perf_counter() < end_time:
        pass


disabled_conf = "[codecarbon]\ntelemetry_level = disabled\n"


class TestOfflineEmissionsTracker(unittest.TestCase):
    def setUp(self) -> None:
        self.data_source = get_test_data_source()
        self.project_name = "project_foo"
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.emissions_file_path = self.temp_path / "emissions.csv"
        # builtins.open is patched not to open ~/.codecarbon.config nor
        # ./.codecarbon.config so that the user's local configuration does not
        # alter tests
        patcher = mock.patch(
            "builtins.open",
            new_callable=get_custom_mock_open(disabled_conf, disabled_conf),
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_offline_tracker(self):
        tracker = OfflineEmissionsTracker(output_file=self.emissions_file_path)
        tracker.start()
        heavy_computation(run_time_secs=2)
        tracker.stop()

        emissions_df = pd.read_csv(self.emissions_file_path)

        self.assertGreater(emissions_df["emissions"].values[0], 0.0)
        # Check NaN values
        self.assertNotEqual(
            emissions_df["country_name"].values[0],
            emissions_df["country_name"].values[0],
        )
        self.assertNotEqual(
            emissions_df["country_iso_code"].values[0],
            emissions_df["country_iso_code"].values[0],
        )

    def test_offline_tracker_task(self):
        tracker = OfflineEmissionsTracker()
        tracker.start_task()
        heavy_computation(run_time_secs=2)
        task_emission_data = tracker.stop_task()

        self.assertGreater(task_emission_data.emissions, 0.0)
        self.assertEqual(task_emission_data.country_name, None)

    def test_offline_tracker_raises_on_invalid_output_dir(self):
        # Configuration errors must not be swallowed by the constructor,
        # otherwise the user gets a half-built tracker that silently does
        # nothing. Same semantics as the online EmissionsTracker.
        with self.assertRaises(OSError):
            OfflineEmissionsTracker(
                country_iso_code="FRA",
                output_dir=str(self.temp_path / "does_not_exist"),
            )
        with self.assertRaises(OSError):
            EmissionsTracker(output_dir=str(self.temp_path / "does_not_exist"))

    def test_offline_tracker_raises_on_invalid_region(self):
        # A second, offline-specific constructor path: the region check runs
        # before `super().__init__`, so it also has to reach the caller.
        with self.assertRaises(TypeError):
            OfflineEmissionsTracker(country_iso_code="FRA", region=123)

    def test_offline_tracker_lowercases_valid_region(self):
        # The isinstance check must not reject the normal, valid case.
        tracker = OfflineEmissionsTracker(
            country_iso_code="FRA", region="Ile-de-France", save_to_file=False
        )
        self.assertEqual(tracker._region, "ile-de-france")

    def test_offline_tracker_raises_on_invalid_country_2letter_iso_code(self):
        with self.assertRaises(TypeError):
            OfflineEmissionsTracker(country_iso_code="FRA", country_2letter_iso_code=42)

    def test_offline_tracker_uppercases_valid_country_2letter_iso_code(self):
        tracker = OfflineEmissionsTracker(
            country_iso_code="FRA", country_2letter_iso_code="fr", save_to_file=False
        )
        self.assertEqual(tracker._country_2letter_iso_code, "FR")

    def test_offline_tracker_resolves_country_name_of_lowercase_iso_code(self):
        tracker = OfflineEmissionsTracker(country_iso_code="fra", output_methods=[])
        with self.assertNoLogs("codecarbon", level="ERROR"):
            self.assertEqual(tracker._get_geo_metadata().country_name, "France")

    def test_offline_tracker_raises_on_invalid_country_iso_code(self):
        with self.assertRaises(TypeError):
            OfflineEmissionsTracker(country_iso_code=250)

    def test_offline_tracker_lowercases_cloud_provider_and_region(self):
        tracker = OfflineEmissionsTracker(
            country_iso_code="USA",
            cloud_provider="GCP",
            cloud_region="US-CENTRAL1",
            output_methods=[],
        )
        self.assertEqual(tracker._cloud_provider, "gcp")
        self.assertEqual(tracker._cloud_region, "us-central1")
        with self.assertNoLogs("codecarbon", level="ERROR"):
            cloud = tracker._get_cloud_metadata()
        emissions = Emissions(DataSource())
        self.assertEqual(emissions.get_cloud_country_iso_code(cloud), "USA")

    def test_offline_tracker_raises_on_invalid_cloud_region(self):
        with self.assertRaises(TypeError):
            OfflineEmissionsTracker(
                country_iso_code="USA", cloud_provider="gcp", cloud_region=42
            )

    def test_track_emissions_runs_function_when_tracker_construction_fails(self):
        # The decorator must never stop the user's function from running,
        # even though direct construction raises.
        @track_emissions(
            offline=True,
            country_iso_code="FRA",
            output_dir=str(self.temp_path / "does_not_exist"),
        )
        def fn():
            return 42

        with self.assertLogs("codecarbon", level="ERROR"):
            self.assertEqual(fn(), 42)

    def test_track_emissions_runs_function_when_offline_country_is_missing(self):
        # A missing country is a construction error too: the decorator logs it
        # and runs the function untracked instead of raising.
        @track_emissions(offline=True, output_dir=str(self.temp_path))
        def fn():
            return 42

        with self.assertLogs("codecarbon", level="ERROR") as logs:
            self.assertEqual(fn(), 42)
        self.assertIn("Needs ISO Code", "\n".join(logs.output))

    def test_untracked_function_errors_are_not_chained_to_construction_error(self):
        # The construction error is only logged: it must not become the
        # __context__ of the user's own exception or show in sys.exc_info().
        seen = {}

        @track_emissions(
            offline=True,
            country_iso_code="FRA",
            output_dir=str(self.temp_path / "does_not_exist"),
        )
        def fn():
            seen["exc_info"] = sys.exc_info()
            raise KeyError("user error")

        with self.assertLogs("codecarbon", level="ERROR"):
            with self.assertRaises(KeyError) as raised:
                fn()
        self.assertIsNone(raised.exception.__context__)
        self.assertEqual(seen["exc_info"], (None, None, None))

    def test_resolve_offline_country_name_logs_on_invalid_iso(self):
        tracker = OfflineEmissionsTracker(
            country_iso_code="INVALID",
            save_to_file=False,
        )
        with self.assertLogs("codecarbon", level="ERROR") as logs:
            tracker._resolve_offline_country_name()
        self.assertTrue(
            any("Does not support country" in message for message in logs.output)
        )
