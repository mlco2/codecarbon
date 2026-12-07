import errno
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

import pandas as pd
import requests
import responses

from codecarbon.core.carbon_intensity import ElectricityMapsProvider
from codecarbon.core.units import Energy, Power
from codecarbon.emissions_tracker import (
    EmissionsTracker,
    OfflineEmissionsTracker,
    _caller_stacklevel,
    track_emissions,
    track_task_emissions,
)
from codecarbon.external.geography import CloudMetadata
from codecarbon.output import BoAmpsOutput, CodeCarbonAPIOutput, OutputMethod
from codecarbon.output_methods.logger import LoggerOutput
from tests.fake_modules import pynvml as fake_pynvml
from tests.testdata import (
    GEO_METADATA_CANADA,
    TWO_GPU_DETAILS_RESPONSE,
    TWO_GPU_DETAILS_RESPONSE_HANDLES,
    TWO_GPU_UTILIZATION_RESPONSE,
)
from tests.testutils import get_custom_mock_open, get_test_data_source


def heavy_computation(run_time_secs: float = 3):
    end_time: float = (
        time.perf_counter() + run_time_secs
    )  # Run for `run_time_secs` seconds
    while time.perf_counter() < end_time:
        pass


empty_conf = "[codecarbon]"


if sys.platform == "darwin":
    mock_platform_cli_setup = mock.patch(
        "codecarbon.core.powermetrics.ApplePowermetrics._setup_cli"
    )
else:
    mock_platform_cli_setup = mock.patch(
        "codecarbon.core.cpu.IntelPowerGadget._setup_cli"
    )


@mock.patch("codecarbon.core.gpu_nvidia.pynvml", fake_pynvml)
@mock.patch("codecarbon.core.gpu.is_nvidia_system", return_value=True)
@mock.patch("codecarbon.core.gpu.is_gpu_details_available", return_value=True)
@mock.patch(
    "codecarbon.external.hardware.AllGPUDevices.get_gpu_utilization_list",
    return_value=TWO_GPU_UTILIZATION_RESPONSE,
)
@mock.patch(
    "codecarbon.external.hardware.AllGPUDevices.get_gpu_details",
    return_value=TWO_GPU_DETAILS_RESPONSE,
)
@mock.patch(
    "codecarbon.emissions_tracker.EmissionsTracker._get_cloud_metadata",
    return_value=CloudMetadata(provider=None, region=None),
)
@mock.patch("codecarbon.core.cpu.IntelPowerGadget._log_values")
@mock_platform_cli_setup
class TestCarbonTracker(unittest.TestCase):
    def setUp(self) -> None:
        fake_pynvml.DETAILS = TWO_GPU_DETAILS_RESPONSE_HANDLES
        self.data_source = get_test_data_source()
        self.project_name = "project_foo"
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.emissions_file_path = self.temp_path / "emissions.csv"
        # builtins.open is patched not to open ~/.codecarbon.config nor
        # ./.codecarbon.config so that the user's local configuration does not
        # alter tests
        patcher = mock.patch(
            "builtins.open", new_callable=get_custom_mock_open(empty_conf, empty_conf)
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def tearDown(self) -> None:
        fake_pynvml.INIT_MOCK.reset_mock()
        self.temp_dir.cleanup()

    @responses.activate
    def test_carbon_tracker_TWO_GPU_PRIVATE_INFRA_CANADA(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN
        responses.add(
            responses.GET,
            "https://get.geojs.io/v1/ip/geo.json",
            json=GEO_METADATA_CANADA,
            status=200,
        )
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)
        # WHEN
        tracker.start()
        heavy_computation(run_time_secs=5)
        emissions = tracker.stop()

        # THEN
        self.assertGreaterEqual(
            mocked_get_gpu_details.call_count, 1
        )  # called at least once for repr at init
        self.assertEqual(2, mocked_is_gpu_details_available.call_count)
        self.assertEqual(1, len(responses.calls))
        self.assertEqual(
            "https://get.geojs.io/v1/ip/geo.json", responses.calls[0].request.url
        )
        self.assertIsInstance(emissions, float)
        self.assertAlmostEqual(emissions, 6.262572537957655e-05, places=2)

    def test_monitor_power_collects_gpu_utilization_lightweight(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        mock_gpu = mock.MagicMock()
        from codecarbon.external.hardware import GPU

        mock_gpu.__class__ = GPU
        mock_gpu.gpu_ids = [0, 1]
        mock_gpu.devices = mock.MagicMock()
        mock_gpu.devices.get_gpu_utilization_list.return_value = [
            {"gpu_index": 0, "gpu_utilization": 10},
            {"gpu_index": 1, "gpu_utilization": 25},
        ]
        tracker._hardware = [mock_gpu]

        tracker._monitor_power()

        self.assertEqual([10, 25], tracker._gpu_utilization_history)

    def test_monitor_power_waits_while_utilization_history_is_read(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        """The monitor thread must not append while the measurement thread
        averages or clears the utilization history."""
        import threading

        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)
        tracker._hardware = []
        monitor = threading.Thread(target=tracker._monitor_power)

        with tracker._utilization_history_lock:
            monitor.start()
            monitor.join(0.2)
            self.assertTrue(monitor.is_alive())
            self.assertEqual([], tracker._cpu_utilization_history)
        monitor.join(5)

        self.assertFalse(monitor.is_alive())
        self.assertEqual(1, len(tracker._cpu_utilization_history))
        self.assertEqual(1, len(tracker._ram_used_history))

    def test_monitor_power_skips_gpu_when_index_is_none(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        mock_gpu = mock.MagicMock()
        from codecarbon.external.hardware import GPU

        mock_gpu.__class__ = GPU
        mock_gpu.gpu_ids = [0, 1]
        mock_gpu.devices = mock.MagicMock()
        mock_gpu.devices.get_gpu_utilization_list.return_value = [
            {"gpu_index": None, "gpu_utilization": 10},
            {"gpu_index": 1, "gpu_utilization": 25},
        ]
        tracker._hardware = [mock_gpu]

        tracker._monitor_power()

        self.assertEqual([25], tracker._gpu_utilization_history)

    def test_monitor_power_skips_gpu_not_in_monitored_ids(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        mock_gpu = mock.MagicMock()
        from codecarbon.external.hardware import GPU

        mock_gpu.__class__ = GPU
        mock_gpu.gpu_ids = [0]
        mock_gpu.devices = mock.MagicMock()
        mock_gpu.devices.get_gpu_utilization_list.return_value = [
            {"gpu_index": 0, "gpu_utilization": 10},
            {"gpu_index": 1, "gpu_utilization": 25},
            {"gpu_index": 2, "gpu_utilization": 50},
        ]
        tracker._hardware = [mock_gpu]

        tracker._monitor_power()

        self.assertEqual([10], tracker._gpu_utilization_history)

    def test_monitor_power_skips_gpu_when_utilization_key_missing(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        mock_gpu = mock.MagicMock()
        from codecarbon.external.hardware import GPU

        mock_gpu.__class__ = GPU
        mock_gpu.gpu_ids = [0, 1]
        mock_gpu.devices = mock.MagicMock()
        mock_gpu.devices.get_gpu_utilization_list.return_value = [
            {"gpu_index": 0, "gpu_utilization": 10},
            {"gpu_index": 1},
        ]
        tracker._hardware = [mock_gpu]

        tracker._monitor_power()

        self.assertEqual([10], tracker._gpu_utilization_history)

    def test_monitor_power_handles_empty_gpu_utilization_list(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        mock_gpu = mock.MagicMock()
        from codecarbon.external.hardware import GPU

        mock_gpu.__class__ = GPU
        mock_gpu.gpu_ids = [0, 1]
        mock_gpu.devices = mock.MagicMock()
        mock_gpu.devices.get_gpu_utilization_list.return_value = []
        tracker._hardware = [mock_gpu]

        tracker._monitor_power()

        self.assertEqual([], tracker._gpu_utilization_history)

    @mock.patch("codecarbon.external.geography.requests.get")
    def test_carbon_tracker_timeout(
        self,
        mocked_requests_get,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN

        # breakpoint()

        def raise_timeout_exception(*args, **kwargs):
            raise requests.exceptions.Timeout()

        mocked_requests_get.side_effect = raise_timeout_exception

        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        # WHEN
        tracker.start()
        heavy_computation(run_time_secs=2)
        emissions = tracker.stop()
        self.assertEqual(2, mocked_requests_get.call_count)
        self.assertIsInstance(emissions, float)
        self.assertAlmostEqual(1.1037980397280433e-05, emissions, places=2)

    def test_graceful_start_failure(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        def raise_exception(*args, **kwargs):
            raise Exception()

        mocked_scheduler = mock.MagicMock()
        mocked_scheduler.start = raise_exception
        tracker._scheduler = mocked_scheduler
        tracker.start()

    def test_graceful_stop_failure(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(measure_power_secs=1, save_to_file=False)

        def raise_exception(*args, **kwargs):
            raise Exception()

        tracker.start()
        heavy_computation(1)
        tracker._measure_power = raise_exception
        tracker.stop()

    def test_output_methods_boamps_adds_boamps_output_handler(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.BOAMPS],
        )

        self.assertTrue(
            any(
                isinstance(handler, BoAmpsOutput)
                for handler in tracker._output_handlers
            )
        )

    def test_output_methods_boamps_uses_metadata_boamps_section(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.BOAMPS],
            metadata={
                "boamps": {
                    "task": {
                        "taskStage": "training",
                        "taskFamily": "classification",
                        "algorithms": [{"algorithmType": "random_forest"}],
                        "dataset": [
                            {
                                "dataUsage": "input",
                                "dataType": "table",
                                "dataQuantity": 100,
                            }
                        ],
                    },
                    "quality": "high",
                },
                "other": {"owner": "ml-team"},
            },
        )

        boamps_handler = next(
            handler
            for handler in tracker._output_handlers
            if isinstance(handler, BoAmpsOutput)
        )
        self.assertEqual(boamps_handler._quality, "high")
        self.assertIsNotNone(boamps_handler._task)
        self.assertEqual(boamps_handler._task.task_stage, "training")
        self.assertEqual(boamps_handler._task.task_family, "classification")
        self.assertEqual(
            boamps_handler._task.algorithms[0].algorithm_type,
            "random_forest",
        )

    def test_output_methods_boamps_metadata_back_compat_without_boamps_key(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.BOAMPS],
            metadata={
                "task": {
                    "taskStage": "inference",
                    "taskFamily": "chatbot",
                },
                "quality": "medium",
            },
        )

        boamps_handler = next(
            handler
            for handler in tracker._output_handlers
            if isinstance(handler, BoAmpsOutput)
        )
        self.assertEqual(boamps_handler._quality, "medium")
        self.assertEqual(boamps_handler._task.task_stage, "inference")
        self.assertEqual(boamps_handler._task.task_family, "chatbot")

    def test_output_methods_boamps_reads_metadata_from_json_file(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        metadata_path = self.temp_path / "metadata.json"
        metadata_path.write_text(
            json.dumps(
                {
                    "boamps": {
                        "task": {
                            "taskStage": "training",
                            "taskFamily": "classification",
                        },
                        "quality": "high",
                    }
                }
            )
        )

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.BOAMPS],
            metadata=str(metadata_path),
        )

        boamps_handler = next(
            handler
            for handler in tracker._output_handlers
            if isinstance(handler, BoAmpsOutput)
        )
        self.assertEqual(boamps_handler._quality, "high")
        self.assertEqual(boamps_handler._task.task_stage, "training")

    def test_output_methods_boamps_falls_back_on_invalid_metadata_file(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        metadata_path = self.temp_path / "bad_metadata.json"
        metadata_path.write_text("{ invalid json")

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.BOAMPS],
            metadata=str(metadata_path),
        )

        boamps_handler = next(
            handler
            for handler in tracker._output_handlers
            if isinstance(handler, BoAmpsOutput)
        )
        self.assertIsNone(boamps_handler._task)
        self.assertIsNone(boamps_handler._quality)

    def test_run_id_with_api_output_is_never_none(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run"
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            api_output = next(
                handler
                for handler in tracker._output_handlers
                if isinstance(handler, CodeCarbonAPIOutput)
            )

            def create_run(experiment_id, **kwargs):
                api_output.api.run_id = "run-created"
                return "run-created"

            mock_create_run.side_effect = create_run

            self.assertIsNotNone(tracker.run_id)
            tracker.run_id = "caller-provided"
            self.assertEqual(tracker.run_id, "caller-provided")

            tracker.start()
            heavy_computation(1)
            tracker.stop()

        self.assertEqual(tracker.run_id, "run-created")
        # ...and it is what got persisted, instead of the string "None".
        emissions_df = pd.read_csv(self.emissions_file_path)
        self.assertEqual(emissions_df["run_id"].iloc[0], "run-created")

    def test_run_id_falls_back_to_uuid_when_api_run_creation_fails(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run",
                side_effect=Exception("API is down"),
            ),
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            local_run_id = tracker.run_id

            with self.assertLogs("codecarbon", level="WARNING") as logs:
                tracker.start()
            self.assertTrue(any("using local run_id" in line for line in logs.output))
            self.assertIsNotNone(tracker._start_time)

            heavy_computation(1)
            tracker.stop()

        self.assertEqual(tracker.run_id, local_run_id)
        emissions_df = pd.read_csv(self.emissions_file_path)
        self.assertEqual(emissions_df["run_id"].iloc[0], str(local_run_id))

    def test_run_id_syncs_when_api_recovers_after_start(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run"
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            api_output = tracker._api_output

            # API down at start(), back up at the first emission.
            def create_run(experiment_id, **kwargs):
                if mock_create_run.call_count == 1:
                    raise Exception("API is down")
                api_output.api.run_id = "run-created"
                return "run-created"

            mock_create_run.side_effect = create_run
            tracker.start()
            local_run_id = tracker.run_id
            self.assertNotEqual(local_run_id, "run-created")

            tracker.flush()
            self.assertEqual(api_output.run_id, "run-created")
            heavy_computation(1)
            tracker.stop()

        self.assertEqual(tracker.run_id, "run-created")
        emissions_df = pd.read_csv(self.emissions_file_path)
        # The flush() row that triggered the run creation carries it too.
        self.assertEqual(list(emissions_df["run_id"]), ["run-created"] * 2)

    def test_run_id_syncs_when_api_recovers_at_stop(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run"
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            api_output = tracker._api_output

            # API down at start(), back up only when stop() writes the record.
            def create_run(experiment_id, **kwargs):
                if mock_create_run.call_count == 1:
                    raise Exception("API is down")
                api_output.api.run_id = "run-created"
                return "run-created"

            mock_create_run.side_effect = create_run
            tracker.start()
            heavy_computation(1)
            with self.assertLogs("codecarbon", level="WARNING") as logs:
                tracker.stop()

        self.assertTrue(any("API run created late" in line for line in logs.output))
        self.assertEqual(tracker.run_id, "run-created")
        emissions_df = pd.read_csv(self.emissions_file_path)
        self.assertEqual(list(emissions_df["run_id"]), ["run-created"])

    def test_run_id_uses_api_run_in_task_mode(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # start_task()/stop_task() without start(): the task records and the
        # task file must carry the API run id, not a local one.
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run"
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            api_output = tracker._api_output

            def create_run(experiment_id, **kwargs):
                api_output.api.run_id = "run-created"
                return "run-created"

            mock_create_run.side_effect = create_run
            tracker.start_task("task-1")
            heavy_computation(1)
            task_data = tracker.stop_task()
            tracker.stop()

        self.assertEqual(task_data.run_id, "run-created")
        self.assertEqual(tracker.run_id, "run-created")
        self.assertTrue(Path(self.temp_path, "emissions_base_run-created.csv").exists())

    def test_task_mode_tries_api_run_creation_once_per_task(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # API down: each attempt is a blocking HTTP call (up to the timeout).
        # start_task() tries once, a start_task() refused because a task is
        # active does not try, and stop_task() does not try, so the attempt is
        # not counted in the task duration.
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run",
                side_effect=Exception("API is down"),
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            tracker.start_task("task-1")
            self.assertEqual(mock_create_run.call_count, 1)
            tracker.start_task("task-2")
            self.assertEqual(mock_create_run.call_count, 1)
            tracker.stop_task()
            self.assertEqual(mock_create_run.call_count, 1)

    def test_api_down_costs_one_run_creation_attempt_per_record(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # The tracker tries before building the record, so the API output must
        # not try again when it emits that record.
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run",
                side_effect=Exception("API is down"),
            ) as mock_create_run,
            mock.patch(
                "codecarbon.output_methods.http.ApiClient.add_emission"
            ) as mock_add_emission,
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV, OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
            )
            tracker.start()
            self.assertEqual(mock_create_run.call_count, 1)
            tracker.flush()
            self.assertEqual(mock_create_run.call_count, 2)
            tracker.stop()
            self.assertEqual(mock_create_run.call_count, 3)
        mock_add_emission.assert_not_called()

    def test_default_output_methods_is_csv(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
        )

        self.assertEqual(tracker._output_methods, [OutputMethod.CSV])

    def test_save_to_flags_map_to_output_methods_and_warn(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with self.assertWarns(FutureWarning):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                save_to_file=True,
                save_to_logger=True,
            )

        self.assertIn(OutputMethod.CSV, tracker._output_methods)
        self.assertIn(OutputMethod.LOGGER, tracker._output_methods)
        self.assertNotIn(OutputMethod.API, tracker._output_methods)
        self.assertTrue(tracker._save_to_file)
        self.assertTrue(tracker._save_to_logger)
        self.assertFalse(tracker._save_to_api)

    def test_output_methods_overrides_save_to_flags(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with self.assertWarns(FutureWarning):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.CSV],
                save_to_api=True,
            )

        self.assertEqual(tracker._output_methods, [OutputMethod.CSV])
        self.assertFalse(tracker._save_to_api)
        self.assertFalse(
            any(
                isinstance(handler, CodeCarbonAPIOutput)
                for handler in tracker._output_handlers
            )
        )

    def test_live_output_file_enables_interval_file_output(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.emissions_data import EmissionsData
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            live_output_file="interval_emissions.csv",
            api_call_interval=1,
            measure_power_secs=1,
            allow_multiple_runs=True,
        )

        live_handlers = [
            h
            for h in tracker._output_handlers
            if isinstance(h, FileOutput) and h.enable_live_out
        ]
        self.assertEqual(len(live_handlers), 1)
        self.assertEqual(live_handlers[0].output_file_name, "interval_emissions.csv")

        sample = EmissionsData(
            timestamp="2023-01-01T00:00:00",
            project_name="project_foo",
            run_id=str(tracker.run_id),
            experiment_id="test_experiment_id",
            duration=10,
            emissions=0.5,
            emissions_rate=0.05,
            cpu_power=20,
            gpu_power=30,
            ram_power=5,
            cpu_energy=200,
            gpu_energy=300,
            ram_energy=50,
            energy_consumed=550,
            water_consumed=0.1,
            country_name="Testland",
            country_iso_code="TS",
            region="Test Region",
            cloud_provider="N/A",
            cloud_region="N/A",
            os="TestOS",
            python_version="3.8",
            codecarbon_version="2.0",
            cpu_count=4,
            cpu_model="Test CPU",
            gpu_count=1,
            gpu_model="Test GPU",
            longitude=0,
            latitude=0,
            ram_total_size=16,
            tracking_mode="machine",
            on_cloud="N",
            pue=1.0,
            wue=0.0,
        )
        for handler in tracker._output_handlers:
            handler.live_out(sample, sample)
            handler.live_out(sample, sample)

        interval_path = self.temp_path / "interval_emissions.csv"
        self.assertTrue(interval_path.exists())
        df = pd.read_csv(interval_path)
        self.assertEqual(len(df), 2)

        # Default emissions.csv stays final-only (live_out is a no-op).
        self.assertFalse(self.emissions_file_path.exists())

    def test_live_output_file_auto_uses_run_id(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            live_output_file="auto",
            allow_multiple_runs=True,
        )

        expected = f"emissions_{tracker.run_id}.csv"
        live_handlers = [
            h
            for h in tracker._output_handlers
            if isinstance(h, FileOutput) and h.enable_live_out
        ]
        self.assertEqual(len(live_handlers), 1)
        self.assertEqual(live_handlers[0].output_file_name, expected)

    def test_live_output_file_same_as_output_file_enables_live_on_primary(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            output_file="emissions.csv",
            live_output_file="emissions.csv",
            allow_multiple_runs=True,
        )

        file_handlers = [
            h for h in tracker._output_handlers if isinstance(h, FileOutput)
        ]
        self.assertEqual(len(file_handlers), 1)
        self.assertTrue(file_handlers[0].enable_live_out)

    def test_live_output_file_empty_string_uses_run_id(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            live_output_file="",
            allow_multiple_runs=True,
        )

        expected = f"emissions_{tracker.run_id}.csv"
        live_handlers = [
            h
            for h in tracker._output_handlers
            if isinstance(h, FileOutput) and h.enable_live_out
        ]
        self.assertEqual(len(live_handlers), 1)
        self.assertEqual(live_handlers[0].output_file_name, expected)

    def test_live_output_file_default_keeps_csv_final_only(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            allow_multiple_runs=True,
        )

        file_handlers = [
            h for h in tracker._output_handlers if isinstance(h, FileOutput)
        ]
        self.assertEqual(len(file_handlers), 1)
        self.assertFalse(file_handlers[0].enable_live_out)

    def test_live_output_file_without_csv_method_still_enables_interval_file(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[],
            live_output_file="interval_only.csv",
            allow_multiple_runs=True,
        )

        live_handlers = [
            h
            for h in tracker._output_handlers
            if isinstance(h, FileOutput) and h.enable_live_out
        ]
        self.assertEqual(len(live_handlers), 1)
        self.assertEqual(live_handlers[0].output_file_name, "interval_only.csv")

    def test_live_output_file_auto_file_is_named_after_the_api_run_id(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # start() replaces the local run_id by the API run id, after the
        # output handlers were built: the "auto" file must follow it.
        with (
            mock.patch(
                "codecarbon.output_methods.http.ApiClient._create_run"
            ) as mock_create_run,
            mock.patch("codecarbon.output_methods.http.ApiClient.add_emission"),
        ):
            tracker = EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[OutputMethod.API],
                experiment_id="test-experiment-id",
                api_key="test-api-key",
                live_output_file="auto",
                allow_multiple_runs=True,
            )
            local_run_id = tracker.run_id
            api_output = tracker._api_output

            def create_run(experiment_id, **kwargs):
                api_output.api.run_id = "api-run-id"
                return "api-run-id"

            mock_create_run.side_effect = create_run

            tracker.start()
            tracker.flush()
            tracker.stop()

        self.assertFalse((self.temp_path / f"emissions_{local_run_id}.csv").exists())
        df = pd.read_csv(self.temp_path / "emissions_api-run-id.csv")
        self.assertEqual(len(df), 2)
        self.assertEqual(set(df["run_id"]), {"api-run-id"})

    def test_live_output_file_failed_write_does_not_stop_other_live_outputs(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        other_handler = mock.MagicMock()
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            live_output_file="emissions.csv",
            api_call_interval=1,
            allow_multiple_runs=True,
        )
        # The CSV handler comes first, as with output_methods=[CSV, API].
        tracker._output_handlers.append(other_handler)
        tracker.start()
        other_handler.live_out.reset_mock()
        with mock.patch.object(
            FileOutput, "out", side_effect=PermissionError("file locked")
        ):
            with self.assertLogs("codecarbon", level="ERROR") as logs:
                tracker._measure_power_and_energy()
        tracker._scheduler.stop()
        tracker._scheduler_monitor_power.stop()

        other_handler.live_out.assert_called_once()
        self.assertEqual(tracker._measure_occurrence, 0)
        self.assertIn("file locked", "\n".join(logs.output))

    def test_live_output_file_same_file_spelled_differently_is_one_handler(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        from codecarbon.output_methods.file import FileOutput

        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[OutputMethod.CSV],
            live_output_file="./emissions.csv",
            allow_multiple_runs=True,
        )

        file_handlers = [
            h for h in tracker._output_handlers if isinstance(h, FileOutput)
        ]
        self.assertEqual(len(file_handlers), 1)
        self.assertTrue(file_handlers[0].enable_live_out)

    def test_live_output_file_interval_file_does_not_write_task_files(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods=[],
            live_output_file="interval.csv",
            allow_multiple_runs=True,
        )
        tracker.start_task("my_task")
        tracker.stop_task()
        tracker.flush()

        self.assertEqual(
            sorted(p.name for p in self.temp_path.iterdir()), ["interval.csv"]
        )

    def test_live_output_file_warns_when_live_outputs_are_disabled(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with self.assertLogs("codecarbon", level="WARNING") as logs:
            EmissionsTracker(
                output_dir=self.temp_path,
                output_handlers=[],
                output_methods=[],
                live_output_file="interval.csv",
                api_call_interval=-1,
                allow_multiple_runs=True,
            )

        self.assertTrue(
            any("api_call_interval" in line for line in logs.output), logs.output
        )

    def test_output_methods_parsed_from_config_string(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            output_dir=self.temp_path,
            output_handlers=[],
            output_methods="csv,boamps",
        )

        self.assertEqual(
            tracker._output_methods,
            [OutputMethod.CSV, OutputMethod.BOAMPS],
        )
        boamps_handlers = [
            handler
            for handler in tracker._output_handlers
            if isinstance(handler, BoAmpsOutput)
        ]
        self.assertEqual(len(boamps_handlers), 1)
        self.assertEqual(str(boamps_handlers[0]._output_dir), str(self.temp_path))

    @responses.activate
    def test_decorator_ONLINE_NO_ARGS(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN
        responses.add(
            responses.GET,
            "https://get.geojs.io/v1/ip/geo.json",
            json=GEO_METADATA_CANADA,
            status=200,
        )

        # WHEN
        @track_emissions(project_name=self.project_name, output_dir=self.temp_path)
        def dummy_train_model():
            return 42

        dummy_train_model()

        # THEN
        self.verify_output_file(self.emissions_file_path, 2)

    @responses.activate
    def test_decorator_ONLINE_WITH_ARGS(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN
        responses.add(
            responses.GET,
            "https://get.geojs.io/v1/ip/geo.json",
            json=GEO_METADATA_CANADA,
            status=200,
        )

        # WHEN
        @track_emissions(project_name=self.project_name, output_dir=self.temp_path)
        def dummy_train_model():
            return 42

        dummy_train_model()

        # THEN
        self.verify_output_file(self.emissions_file_path, 2)

    def test_decorator_online_passes_output_methods(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        mocked_tracker = mock.Mock()

        with mock.patch(
            "codecarbon.emissions_tracker.EmissionsTracker",
            return_value=mocked_tracker,
        ) as mocked_tracker_cls:

            @track_emissions(output_methods=[OutputMethod.BOAMPS])
            def dummy_train_model():
                return 42

            self.assertEqual(dummy_train_model(), 42)

        self.assertEqual(
            mocked_tracker_cls.call_args.kwargs["output_methods"],
            [OutputMethod.BOAMPS],
        )
        mocked_tracker.start.assert_called_once()
        mocked_tracker.stop.assert_called_once()

    def test_decorator_OFFLINE_NO_COUNTRY(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # WHEN

        @track_emissions(offline=True)
        def dummy_train_model():
            return 42

        # THEN the missing country is logged and the function runs untracked
        with self.assertLogs("codecarbon", level="ERROR"):
            self.assertEqual(dummy_train_model(), 42)

    def test_decorator_OFFLINE_WITH_LOC_ARGS(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN

        @track_emissions(
            offline=True,
            country_iso_code="CAN",
            project_name=self.project_name,
            output_dir=self.temp_path,
            experiment_id="test",
        )
        def dummy_train_model():
            return 42

        dummy_train_model()
        self.verify_output_file(self.emissions_file_path, 2)

    def test_decorator_OFFLINE_WITH_CLOUD_ARGS(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN

        @track_emissions(
            offline=True,
            cloud_provider="gcp",
            cloud_region="us-central1",
            output_dir=self.temp_path,
            experiment_id="test",
        )
        def dummy_train_model():
            return 42

        dummy_train_model()
        self.verify_output_file(self.emissions_file_path, 2)

    def test_track_task_emissions_decorator(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = OfflineEmissionsTracker(
            country_iso_code="USA",
            measure_power_secs=1,
            output_dir=self.temp_path,
            experiment_id="test",
        )
        tracker.start()

        @track_task_emissions(tracker=tracker, task_name="training")
        def dummy_train_model():
            heavy_computation(run_time_secs=1)
            return 42

        # The decorator is transparent: same name, same return value.
        self.assertEqual("dummy_train_model", dummy_train_model.__name__)
        self.assertEqual(42, dummy_train_model())

        # ...and the task has been measured on the tracker we passed in.
        self.assertIn("training", tracker._tasks)
        self.assertGreater(tracker._tasks["training"].emissions_data.duration, 0)
        tracker.stop()

    def test_offline_tracker_country_name(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = OfflineEmissionsTracker(
            country_iso_code="USA",
            output_dir=self.temp_path,
            experiment_id="test",
        )
        tracker.start()
        heavy_computation(run_time_secs=2)
        tracker.stop()

        emissions_df = pd.read_csv(self.emissions_file_path)

        self.assertEqual("United States", emissions_df["country_name"].values[0])
        self.assertEqual("USA", emissions_df["country_iso_code"].values[0])

    def test_offline_tracker_invalid_headers(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = OfflineEmissionsTracker(
            country_iso_code="USA",
            output_dir=self.temp_path,
            experiment_id="test",
        )
        emissions = os.path.join(
            os.path.dirname(__file__), "test_data", "emissions_invalid_headers.csv"
        )
        shutil.copyfile(emissions, self.emissions_file_path)
        tracker.start()
        heavy_computation(run_time_secs=2)
        tracker.stop()

        emissions_df = pd.read_csv(self.emissions_file_path)
        emissions_backup_df = pd.read_csv(
            self.emissions_file_path.with_suffix(".csv.bak")
        )

        self.verify_output_file(self.emissions_file_path, 2)
        self.verify_output_file(self.emissions_file_path.with_suffix(".csv.bak"), 2)

        self.assertEqual("United States", emissions_df["country_name"].values[0])
        self.assertEqual("Morocco", emissions_backup_df["country_name"].values[0])

    def test_offline_tracker_valid_headers(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = OfflineEmissionsTracker(
            country_iso_code="USA",
            output_dir=self.temp_path,
            experiment_id="test",
        )
        emissions = os.path.join(
            os.path.dirname(__file__), "test_data", "emissions_valid_headers.csv"
        )
        shutil.copyfile(emissions, self.emissions_file_path)
        tracker.start()
        heavy_computation(run_time_secs=2)
        tracker.stop()

        emissions_df = pd.read_csv(self.emissions_file_path)

        self.verify_output_file(self.emissions_file_path, 3)

        print(emissions_df["cpu_power"].values[0])

        self.assertAlmostEqual(0.269999999999999, emissions_df["cpu_power"].values[0])
        self.assertEqual("Morocco", emissions_df["country_name"].values[0])
        self.assertEqual("United States", emissions_df["country_name"].values[1])

    def verify_output_file(self, file_path: str, num_lines: int) -> None:
        with open(file_path, "r") as f:
            lines = [line.rstrip() for line in f]
        assert len(lines) == num_lines

    @responses.activate
    def test_carbon_tracker_online_context_manager_TWO_GPU_PRIVATE_INFRA_CANADA(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN
        responses.add(
            responses.GET,
            "https://get.geojs.io/v1/ip/geo.json",
            json=GEO_METADATA_CANADA,
            status=200,
        )

        # WHEN
        with EmissionsTracker(measure_power_secs=1, save_to_file=False) as tracker:
            heavy_computation(run_time_secs=5)

        # THEN
        self.assertGreaterEqual(
            mocked_get_gpu_details.call_count, 1
        )  # called at least once for repr at init
        self.assertEqual(2, mocked_is_gpu_details_available.call_count)
        self.assertEqual(1, len(responses.calls))
        self.assertEqual(
            "https://get.geojs.io/v1/ip/geo.json", responses.calls[0].request.url
        )
        self.assertIsInstance(tracker.final_emissions, float)
        self.assertAlmostEqual(tracker.final_emissions, 6.262572537957655e-05, places=2)

    def test_start_task_returns_when_engine_initialization_fails(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(save_to_file=False)
        with (
            mock.patch.object(
                tracker,
                "_ensure_emissions_engine",
                side_effect=Exception("init failed"),
            ),
            self.assertLogs("codecarbon", level="ERROR") as logs,
        ):
            tracker.start_task("failed-task")

        self.assertTrue(
            any("Tracker not initialized" in message for message in logs.output)
        )

    def test_stop_task_resumes_scheduler_only_if_start_task_paused_it(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # Pure start_task/stop_task usage: no periodic scheduler must be left running.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start_task("task-only")
        tracker.stop_task()
        self.assertTrue(tracker._scheduler._stopped)
        tracker.stop()

        # start() then start_task/stop_task: the paused scheduler must be resumed.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start()
        tracker.start_task("task-in-run")
        self.assertTrue(tracker._scheduler._stopped)
        tracker.stop_task()
        self.assertFalse(tracker._scheduler._stopped)
        tracker.stop()

        # A second start_task on an already measuring tracker must not clear the
        # "paused by task" flag, otherwise the scheduler is never resumed.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start()
        tracker.start_task("first-task")
        tracker.start_task("ignored-second-task")
        self.assertTrue(tracker._scheduler._stopped)
        tracker.stop_task()
        self.assertFalse(tracker._scheduler._stopped)
        tracker.stop()

        # An unknown task name must not leave the scheduler paused either.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start()
        tracker.start_task("known-task")
        self.assertIsNone(tracker.stop_task("unknown-task"))
        self.assertFalse(tracker._scheduler._stopped)
        tracker.stop()

    def test_power_monitor_keeps_running_around_tasks(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # The 1s monitor samples power for hardware without an energy counter:
        # it must run even without output handlers, and survive a task.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start()
        self.assertFalse(tracker._scheduler_monitor_power._stopped)
        tracker.start_task("task-in-run")
        tracker.stop_task()
        self.assertFalse(tracker._scheduler_monitor_power._stopped)
        tracker.stop()

        # Pure start_task/stop_task usage leaves nothing running.
        tracker = EmissionsTracker(save_to_file=False)
        tracker.start_task("task-only")
        tracker.stop_task()
        self.assertTrue(tracker._scheduler_monitor_power._stopped)
        tracker.stop()

    @mock.patch("codecarbon.external.ram.RAM.measure_power_and_energy")
    @mock.patch("codecarbon.external.hardware.CPU.measure_power_and_energy")
    @mock.patch(
        "codecarbon.external.hardware.AppleSiliconChip.measure_power_and_energy",
        autospec=True,
    )
    def test_task_energy_with_live_update_interference(
        self,
        mock_apple_silicon_measure,
        mock_cpu_measure,  # Method decorator (innermost)
        mock_ram_measure,  # Method decorator (outermost)
        mock_cli_setup,  # Class decorator (innermost)
        mock_log_values,  # Class decorator
        mocked_env_cloud_details,  # Class decorator
        mocked_get_gpu_details,  # Class decorator
        mocked_get_gpu_utilization_list,  # Class decorator
        mocked_is_gpu_details_available,  # Class decorator
        mocked_is_nvidia_system,  # Class decorator (outermost relevant one)
    ):
        # --- Test Setup ---
        # Configure mocks to return specific, non-zero energy values
        cpu_energy_val_task = 0.0001
        ram_energy_val_task = 0.00005

        # On a Mac, AppleSiliconChip.measure_power_and_energy is called for both CPUs and GPU
        # so we need to check which it is before returning a value.
        # We chose to return 0 for a GPU to be consistent when testing on Intel.
        def apple_silicon_side_effect(hardware, *args, **kwargs):
            if hardware.chip_part == "CPU":
                return (
                    Power.from_watts(10),
                    Energy.from_energy(kWh=cpu_energy_val_task),
                )
            return (Power.from_watts(0), Energy.from_energy(kWh=0))

        mock_apple_silicon_measure.side_effect = apple_silicon_side_effect
        mock_cpu_measure.return_value = (
            Power.from_watts(10),
            Energy.from_energy(kWh=cpu_energy_val_task),
        )
        mock_ram_measure.return_value = (
            Power.from_watts(5),
            Energy.from_energy(kWh=ram_energy_val_task),
        )

        tracker = EmissionsTracker(
            project_name="TestLiveUpdateInterference",
            measure_power_secs=1,
            api_call_interval=1,  # Trigger live update on first opportunity
            output_handlers=[],  # Clear any default handlers like FileOutput
            save_to_file=False,  # Ensure no file is created by default
            save_to_api=False,
            # Config file is mocked by get_custom_mock_open in setUp
        )

        # --- Test Logic ---
        tracker.start_task("my_test_task")
        # Simulate some work or time passing if necessary, though energy is mocked.
        # time.sleep(0.1) # Not strictly needed due to mocking

        task_data = tracker.stop_task()
        # In stop_task:
        # 1. _measure_power_and_energy() is called MANUALLY.
        #    - mock_cpu_measure and mock_ram_measure are called.
        #    - _total_energies get cpu_energy_val_task and ram_energy_val_task added.
        #    - _measure_occurrence becomes 1.
        #    - Since api_call_interval is 1, live update path IS triggered if _measure_occurrence >= api_call_interval:
        #        - _prepare_emissions_data() called (gets totals including task energy).
        #        - _compute_emissions_delta() called. This updates _previous_emissions.
        # 2. Back in stop_task, after _measure_power_and_energy():
        #    - _prepare_emissions_data() called again (gets same totals).
        #    - The NEW logic computes delta using _active_task_emissions_at_start.
        #    - The global _previous_emissions is then updated again using current totals by another _compute_emissions_delta call.

        # --- Assertions ---
        self.assertIsNotNone(task_data, "Task data should not be None")

        self.assertGreater(task_data.cpu_energy, 0, "CPU energy should be non-zero")
        self.assertAlmostEqual(
            task_data.cpu_energy,
            cpu_energy_val_task,
            places=7,
            msg="CPU energy does not match expected task energy",
        )

        self.assertGreater(task_data.ram_energy, 0, "RAM energy should be non-zero")
        self.assertAlmostEqual(
            task_data.ram_energy,
            ram_energy_val_task,
            places=7,
            msg="RAM energy does not match expected task energy",
        )

        expected_total_energy = cpu_energy_val_task + ram_energy_val_task
        self.assertGreater(
            task_data.energy_consumed, 0, "Total energy consumed should be non-zero"
        )
        self.assertAlmostEqual(
            task_data.energy_consumed,
            expected_total_energy,
            places=7,
            msg="Total energy consumed does not match sum of components",
        )

        # Verify mocks were called as expected
        # They are called from within _measure_power_and_energy inside stop_task.
        # As noted above, mock_apple_silicon_measure is called twice on a Mac, once for CPU and once for GPU.
        assert (
            mock_cpu_measure.call_count == 1
            or mock_apple_silicon_measure.call_count == 2
        )
        mock_ram_measure.assert_called_once()

    @responses.activate
    def test_carbon_tracker_offline_context_manager(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        with OfflineEmissionsTracker(
            country_iso_code="USA", output_dir=self.temp_path
        ) as tracker:
            heavy_computation(run_time_secs=2)

        emissions_df = pd.read_csv(self.emissions_file_path)

        self.assertEqual("United States", emissions_df["country_name"].values[0])
        self.assertEqual("USA", emissions_df["country_iso_code"].values[0])
        self.assertIsInstance(tracker.final_emissions, float)

    @mock.patch("codecarbon.emissions_tracker.logger")
    def test_scheduler_warning_suppressed_when_stopped(
        self,
        mock_logger,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        """Test that scheduler warning is suppressed when scheduler is stopped."""
        with EmissionsTracker(
            output_dir=self.temp_path,
            measure_power_secs=1,  # Short interval for testing
        ) as tracker:
            # Stop the scheduler to simulate task mode or manual stopping
            tracker._scheduler.stop()

            # Artificially set last measured time to simulate long delay
            import time

            tracker._last_measured_time = time.perf_counter() - 10  # 10 seconds ago

            # Reset mock to clear any previous warning calls
            mock_logger.warning.reset_mock()

            # Call _measure_power_and_energy directly - this would normally trigger warning
            tracker._measure_power_and_energy()

            # Verify that if warning was called, it wasn't the scheduler warning
            if mock_logger.warning.called:
                for call in mock_logger.warning.call_args_list:
                    args, kwargs = call
                    if (
                        args
                        and "Background scheduler didn't run for a long period"
                        in str(args[0])
                    ):
                        self.fail(
                            "Scheduler warning was called when it should have been suppressed"
                        )

    @mock.patch("codecarbon.emissions_tracker.logger")
    def test_scheduler_warning_shown_when_running(
        self,
        mock_logger,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        """Test that scheduler warning is shown when scheduler is running but delayed."""
        with EmissionsTracker(
            output_dir=self.temp_path,
            measure_power_secs=1,  # Short interval for testing
        ) as tracker:
            # Ensure scheduler is running (default state)
            self.assertFalse(tracker._scheduler._stopped)

            # Artificially set last measured time to simulate long delay
            import time

            tracker._last_measured_time = time.perf_counter() - 10  # 10 seconds ago

            # Reset mock to clear any previous warning calls
            mock_logger.warning.reset_mock()

            # Call _measure_power_and_energy directly - this should trigger warning
            tracker._measure_power_and_energy()

            # Verify warning was logged since scheduler should be running
            scheduler_warning_found = False
            if mock_logger.warning.called:
                for call in mock_logger.warning.call_args_list:
                    args, kwargs = call
                    if (
                        args
                        and "Background scheduler didn't run for a long period"
                        in str(args[0])
                    ):
                        scheduler_warning_found = True
                        break

            self.assertTrue(
                scheduler_warning_found, "Expected scheduler warning was not found"
            )

    @mock.patch("codecarbon.emissions_tracker.logger")
    def test_logger_output_warns_and_skips_without_logging_logger(
        self,
        mock_logger,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(
            project_name=self.project_name,
            output_methods=["logger"],
        )

        self.assertNotIn(None, tracker._output_handlers)
        warnings = [str(c.args[0]) for c in mock_logger.warning.call_args_list]
        self.assertTrue(any("logging_logger" in w for w in warnings))

    def test_logger_output_succeeds_with_logging_logger(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        my_logger = logging.getLogger("test_logger_output")
        tracker = EmissionsTracker(
            project_name=self.project_name,
            output_methods=["logger"],
            logging_logger=LoggerOutput(my_logger),
        )
        self.assertIsNotNone(tracker)

    def test_get_detected_hardware(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        tracker = EmissionsTracker(save_to_file=False)
        hardware_info = tracker.get_detected_hardware()
        self.assertIsInstance(hardware_info, dict)
        self.assertIn("ram_total_size", hardware_info)
        self.assertIn("cpu_count", hardware_info)
        self.assertIn("cpu_physical_count", hardware_info)
        self.assertIn("cpu_model", hardware_info)
        self.assertIn("gpu_count", hardware_info)
        self.assertIn("gpu_model", hardware_info)
        self.assertIn("gpu_ids", hardware_info)

    @mock.patch("codecarbon.emissions_tracker.EmissionsTracker._get_geo_metadata")
    @mock.patch("codecarbon.emissions_tracker.EmissionsTracker._get_cloud_metadata")
    @mock.patch("codecarbon.core.carbon_intensity.electricitymaps.requests.get")
    @mock.patch("codecarbon.core.resource_tracker.ResourceTracker")
    @mock.patch(
        "codecarbon.emissions_tracker.BaseEmissionsTracker.get_detected_hardware"
    )
    @mock.patch("codecarbon.emissions_tracker.PeriodicScheduler")
    def test_cumulative_emissions_with_varying_intensity(
        self,
        mock_scheduler,
        mock_get_hw,
        mock_resource_tracker,
        mock_get,
        mock_cloud,
        mock_geo,
        mock_cli_setup,
        mock_log_values,
        mocked_get_cloud_metadata_class,
        mocked_get_gpu_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # Setup mocks
        ElectricityMapsProvider.reset_cache()
        self.addCleanup(ElectricityMapsProvider.reset_cache)
        mock_geo.return_value = mock.MagicMock(
            latitude=1.0,
            longitude=1.0,
            country_iso_code="USA",
            country_2letter_iso_code="US",
        )
        mock_cloud.return_value = mock.MagicMock(
            is_on_private_infra=True, provider="azure", region="eastus"
        )
        mock_get_hw.return_value = {
            "ram_total_size": 16.0,
            "cpu_count": 8,
            "cpu_physical_count": 4,
            "cpu_model": "Mock CPU",
            "gpu_count": 0,
            "gpu_model": "None",
            "gpu_ids": None,
        }

        # Mock Electricity Maps API responses with different intensities
        # 1st call: 100 g/kWh, 2nd call: 200 g/kWh, 3rd call: 300 g/kWh
        responses = [
            mock.MagicMock(status_code=200, json=lambda: {"carbonIntensity": 100}),
            mock.MagicMock(status_code=200, json=lambda: {"carbonIntensity": 200}),
            mock.MagicMock(status_code=200, json=lambda: {"carbonIntensity": 300}),
        ]
        mock_get.side_effect = responses

        tracker = EmissionsTracker(
            electricitymaps_api_token="test-token",
            save_to_file=False,
            measure_power_secs=1,
            allow_multiple_runs=True,
        )

        # Manually inject a mock hardware component
        mock_cpu = mock.MagicMock()
        from codecarbon.external.hardware import CPU

        mock_cpu.__class__ = CPU
        # Mock measure_power_and_energy: return 1kWh delta each time
        mock_cpu.measure_power_and_energy.return_value = (
            Power.from_watts(100),
            Energy.from_energy(kWh=1.0),
        )
        tracker._hardware = [mock_cpu]

        # Start tracking (includes an immediate first measurement)
        tracker.start()

        # total_energy = 1.0, intensity = 100 => emissions = 0.1 kg
        data1 = tracker._prepare_emissions_data()
        self.assertAlmostEqual(data1.emissions, 0.1)

        # Step 2: drop the cache so this tick sees a fresh intensity, as it
        # would once the TTL expires. This test is about cumulating deltas.
        ElectricityMapsProvider.reset_cache()
        tracker._measure_power_and_energy()
        # total_energy = 2.0, delta_energy = 1.0, intensity = 200 => delta_emissions = 0.2 kg
        # total_emissions = 0.3 kg
        data2 = tracker._prepare_emissions_data()
        self.assertAlmostEqual(data2.emissions, 0.3)

        # Step 3
        ElectricityMapsProvider.reset_cache()
        tracker._measure_power_and_energy()
        # total_energy = 3.0, delta_energy = 1.0, intensity = 300 => delta_emissions = 0.3 kg
        # total_emissions = 0.6 kg
        data3 = tracker._prepare_emissions_data()
        self.assertAlmostEqual(data3.emissions, 0.6)

        # Verification: If it wasn't cumulative, it would be 3.0 kWh * 300 g/kWh = 0.9 kg
        self.assertLess(data3.emissions, 0.8)

    @responses.activate
    def test_stop_attempts_run_creation_once_when_server_down(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN a server that always fails to create a run.
        responses.add(
            responses.POST,
            "http://test-api.com/runs",
            json={"message": "down"},
            status=503,
        )
        tracker = EmissionsTracker(
            measure_power_secs=1,
            save_to_file=False,
            output_methods=[OutputMethod.API],
            api_endpoint="http://test-api.com",
            experiment_id="11111111-1111-1111-1111-111111111111",
            api_key="fake-key",
        )

        # WHEN
        tracker.start()
        heavy_computation(run_time_secs=1)
        calls_before_stop = len(responses.calls)
        tracker.stop()

        # THEN stop() attempts run creation exactly once.
        run_calls = [
            c
            for c in responses.calls[calls_before_stop:]
            if c.request.url.endswith("/runs")
        ]
        self.assertEqual(1, len(run_calls))

    @responses.activate
    def test_stop_bypasses_run_creation_cooldown(
        self,
        mock_cli_setup,
        mock_log_values,
        mocked_get_gpu_details,
        mocked_env_cloud_details,
        mocked_get_gpu_utilization_list,
        mocked_is_gpu_details_available,
        mocked_is_nvidia_system,
    ):
        # GIVEN a server that is down at start(), then back before stop(),
        # so stop() runs inside the run-creation cooldown.
        responses.add(responses.POST, "http://test-api.com/runs", status=503)
        responses.add(
            responses.POST,
            "http://test-api.com/runs",
            json={"id": "run-created"},
            status=201,
        )
        responses.add(responses.POST, "http://test-api.com/emissions", status=201)
        tracker = EmissionsTracker(
            measure_power_secs=1,
            save_to_file=False,
            output_methods=[OutputMethod.API],
            api_endpoint="http://test-api.com",
            experiment_id="11111111-1111-1111-1111-111111111111",
            api_key="fake-key",
        )

        # WHEN
        tracker.start()
        heavy_computation(run_time_secs=1)
        tracker.stop()

        # THEN stop() retries the run creation and sends the final emission.
        urls = [c.request.url for c in responses.calls]
        self.assertEqual(2, sum(u.endswith("/runs") for u in urls))
        self.assertEqual(1, sum(u.endswith("/emissions") for u in urls))
        self.assertEqual("run-created", tracker.run_id)


def test_deprecation_warning_survives_the_default_filter():
    """The save_to_* deprecation is aimed at end users, so it must not be a
    DeprecationWarning: the default filter would silently drop it."""
    for tracker_cls, extra in (
        (EmissionsTracker, {}),
        (OfflineEmissionsTracker, {"country_iso_code": "FRA"}),
    ):
        with warnings.catch_warnings(record=True) as recorded:
            warnings.simplefilter("default")
            # What Python installs by default, and what hid this warning before.
            warnings.simplefilter("ignore", DeprecationWarning)
            tracker_cls(save_to_file=False, **extra)

        future = [w for w in recorded if issubclass(w.category, FutureWarning)]
        assert future, f"no FutureWarning raised by {tracker_cls.__name__}"
        # THEN the warning points at the caller, not at codecarbon internals.
        assert future[0].filename == __file__


def test_caller_stacklevel_falls_back_when_no_frame_is_outside_codecarbon():
    # Every frame looks like codecarbon code, so no caller can be found.
    with mock.patch("codecarbon.emissions_tracker._PACKAGE_DIR", ""):
        assert _caller_stacklevel() == 2


class TestConstructorFailureReleasesLock(unittest.TestCase):
    """A constructor failure with allow_multiple_runs=False must release the
    lock it acquired, so a subsequent tracker can still start."""

    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.lockfile_path = Path(self.temp_dir.name) / ".codecarbon.lock"
        patcher_lock = mock.patch("codecarbon.lock.LOCKFILE", str(self.lockfile_path))
        patcher_lock.start()
        self.addCleanup(patcher_lock.stop)

        patcher_conf = mock.patch(
            "builtins.open", new_callable=get_custom_mock_open(empty_conf, empty_conf)
        )
        patcher_conf.start()
        self.addCleanup(patcher_conf.stop)

    def test_constructor_failure_releases_lock(self):
        # A bogus tracking_mode makes __init__ raise after the lock is
        # acquired in _configure_multiple_runs().
        with self.assertRaises(ValueError):
            EmissionsTracker(
                tracking_mode="not-a-real-mode",
                allow_multiple_runs=False,
                save_to_file=False,
            )

        self.assertFalse(
            self.lockfile_path.exists(),
            "constructor failure must release the lock file",
        )

        # A second tracker can now start without hitting the lock.
        tracker = EmissionsTracker(
            allow_multiple_runs=False,
            save_to_file=False,
        )
        self.addCleanup(tracker._lock.release)
        self.assertTrue(self.lockfile_path.exists())

    def test_lock_release_error_does_not_hide_constructor_error(self):
        # If the lock file cannot be removed, the caller must still get the
        # constructor error, not the release error.
        with mock.patch(
            "codecarbon.lock.os.remove",
            side_effect=PermissionError(errno.EACCES, "cannot remove lock"),
        ):
            with self.assertRaises(ValueError):
                EmissionsTracker(
                    tracking_mode="not-a-real-mode",
                    allow_multiple_runs=False,
                    save_to_file=False,
                )
        self.lockfile_path.unlink(missing_ok=True)
