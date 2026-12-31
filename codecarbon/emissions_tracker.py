"""
Contains implementations of the Public facing API: EmissionsTracker,
OfflineEmissionsTracker, context manager and decorator @track_emissions
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import platform
import re
import sys
import threading
import time
import uuid
import warnings
from abc import ABC, abstractmethod
from datetime import datetime
from functools import wraps
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Union

import psutil

from codecarbon._version import __version__
from codecarbon.core.config import get_hierarchical_config, normalize_gpu_ids
from codecarbon.core.slurm import warn_on_multi_rank_double_counting
from codecarbon.core.telemetry import Telemetry
from codecarbon.core.telemetry.schemas import TelemetryLevel
from codecarbon.core.telemetry.settings import TelemetrySettings
from codecarbon.core.tracking_mode import TrackingMode
from codecarbon.core.units import Energy, Power, Time, Water
from codecarbon.core.util import count_cpus, count_physical_cpus, suppress
from codecarbon.external.hardware import CPU, GPU, AppleSiliconChip, Raspberry
from codecarbon.external.logger import logger, set_logger_format, set_logger_level
from codecarbon.external.ram import RAM
from codecarbon.external.scheduler import PeriodicScheduler
from codecarbon.external.task import Task
from codecarbon.input import DataSource
from codecarbon.lock import Lock
from codecarbon.output_methods.base_output import BaseOutput, OutputMethod
from codecarbon.output_methods.emissions_data import EmissionsData

if TYPE_CHECKING:
    from codecarbon.external.geography import CloudMetadata, GeoMetadata
    from codecarbon.output_methods.boamps import BoAmpsOutput
    from codecarbon.output_methods.logger import LoggerOutput

# /!\ Warning: current implementation prevents the user from setting any value to None
# from the script call
# Imagine:
#   1/ emissions_endpoint=localhost:8000 in ~/.codecarbon.config
#   2/ Inside the script, the user cannot disable emissions_endpoint with
#   EmissionsTracker(emissions_endpoint=None) since the config logic will use the one in
#   the config file.
#
# Alternative: EmissionsTracker(emissions_endpoint=False) would work
# TODO: document this
#
# To fix this, a complex move would be to have default values set to the sentinel:
# _sentinel = object()

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep
# The `@suppress(...)` decorator adds a `contextlib` frame to the stack.
_CONTEXTLIB_FILE = os.path.abspath(contextlib.__file__)


def _caller_stacklevel() -> int:
    """
    ``stacklevel`` of the first frame outside the codecarbon package, so a warning
    raised deep inside tracker initialization points at the user's code whatever
    the entry point (``EmissionsTracker``, ``OfflineEmissionsTracker``,
    ``@track_emissions``, ...).
    """
    frame = sys._getframe(1)  # the function calling warnings.warn()
    level = 1
    while frame is not None:
        filename = os.path.abspath(frame.f_code.co_filename)
        if not filename.startswith(_PACKAGE_DIR) and filename != _CONTEXTLIB_FILE:
            return level
        frame = frame.f_back
        level += 1
    return 2


# see: https://stackoverflow.com/questions/67202314/
#      python-distinguish-default-argument-and-argument-provided-with-default-value

_sentinel = object()


def _release_lock_on_error(init: Callable) -> Callable:
    """Release the run lock if ``__init__`` fails after acquiring it, so a
    failed construction does not block the next tracker."""

    @wraps(init)
    def wrapper(self, *args, **kwargs):
        try:
            init(self, *args, **kwargs)
        except Exception:
            if getattr(self, "_lock", None) is not None:
                try:
                    self._lock.release()
                except Exception as release_error:
                    # Keep the constructor error as the one the caller sees.
                    logger.warning(f"Could not release the lock: {release_error}")
            raise

    return wrapper


class BaseEmissionsTracker(ABC):
    """
    Primary abstraction with Emissions Tracking functionality.
    Has two abstract methods, `_get_geo_metadata` and `_get_cloud_metadata`
    that are implemented by two concrete classes: `OfflineCarbonTracker`
    and `CarbonTracker.`
    """

    _scheduler: Optional[PeriodicScheduler] = None
    _scheduler_monitor_power: Optional[PeriodicScheduler] = None

    def _set_from_conf(
        self, var, name, default=None, return_type=None, prevent_setter=False
    ):
        """
        Method to standardize private argument setting. Generic flow is:

        * If a value for the variable `var` with name `name` is provided in the
          __init__ constructor: set the the private attribute `self._{name}` to
          that value

        * If no value is provided for `var`, i.e. `var is _sentinel` is True then
          we try to assign a value to it:

            * If there is a value for `name` in the external configuration (config
              files or env variables), then we use it
            * Otherwise `self._{name}` is set to the `default` value

        Additionally, if `return_type` is provided and one of `float` `int` or `bool`,
        the value for `self._{name}` will be parsed to this type.

        Use `prevent_setter=True` for debugging purposes only.

        Args:
            var (Any): The variable's value to set as private attribute
            name (str): The variable's name such that `self._{name}` will be set
                to `var`
            default (Any, optional): The value to use for self._name if no value
                is provided in the constructor and no value is found in the external
                configuration.
                Defaults to None.
            return_type (Any, optional): A type to parse the value to. Defaults to None.
            prevent_setter (bool, optional): Whether to set the private attribute or
                simply return the value. For debugging. Defaults to False.

        Returns:
            [Any]: The value used for `self._{name}`
        """
        # Check the hierarchical configuration has been read parsed and set.
        assert hasattr(self, "_external_conf")
        assert isinstance(self._external_conf, dict)

        # Store final values in _conf
        if not hasattr(self, "_conf"):
            self._conf = {"codecarbon_version": __version__}

        value = _sentinel

        # a value for the keyword argument `name` is provided in the constructor:
        # use it
        if var is not _sentinel:
            value = var
        else:
            # no value provided in the constructor for `name`: check in the conf
            # (using the provided default value)
            value = self._external_conf.get(name, default)
            if value is not None and return_type is not None:
                if return_type is bool:
                    value = str(value).lower() == "true"
                else:
                    assert callable(return_type)
                    try:
                        value = return_type(value)
                    except (ValueError, TypeError):
                        logger.error(
                            f"CONFIG - Value for '{name}' must be of type '{return_type.__name__}'. Got '{value}' instead. It will be ignored."
                        )
                        value = None
        # Check conf
        if name == "output_dir":
            if not os.path.exists(value):
                raise OSError(f"Folder '{value}' doesn't exist !")
        if name == "gpu_ids":
            logger.debug(
                f"CUDA_VISIBLE_DEVICES: {os.environ.get('CUDA_VISIBLE_DEVICES')}"
            )
            logger.debug(
                f"ROCR_VISIBLE_DEVICES: {os.environ.get('ROCR_VISIBLE_DEVICES')}"
            )
            if value is None and os.environ.get("CUDA_VISIBLE_DEVICES"):
                value = os.environ.get("CUDA_VISIBLE_DEVICES")
            elif value is None and os.environ.get("ROCR_VISIBLE_DEVICES"):
                value = os.environ.get("ROCR_VISIBLE_DEVICES")
            value = normalize_gpu_ids(value)
        # store final value
        self._conf[name] = value
        # set `self._{name}` to `value`
        if not prevent_setter:
            setattr(self, f"_{name}", value)
        # return final value (why not?)
        return value

    def _configure_multiple_runs(self, allow_multiple_runs) -> bool:
        self._set_from_conf(allow_multiple_runs, "allow_multiple_runs", True, bool)
        if self._allow_multiple_runs:
            logger.warning(
                "Multiple instances of codecarbon are allowed to run at the same time."
            )
            return False

        try:
            self._lock = Lock()
            self._lock.acquire()
        except FileExistsError:
            logger.error(
                f"Error: Another instance of codecarbon is probably running as we find `{self._lock.lockfile_path}`. Turn off the other instance to be able to run this one or use `allow_multiple_runs` or delete the file. Exiting."
            )
            self._another_instance_already_running = True
            return True

        return False

    def _configure_electricitymaps_token(
        self, electricitymaps_api_token, co2_signal_api_token
    ) -> None:
        if co2_signal_api_token is not _sentinel:
            logger.warning(
                "Parameter 'co2_signal_api_token' is deprecated and will be removed in a future version. "
                "Please use 'electricitymaps_api_token' instead."
            )
            if electricitymaps_api_token is _sentinel:
                electricitymaps_api_token = co2_signal_api_token

        self._set_from_conf(electricitymaps_api_token, "electricitymaps_api_token")

        if self._electricitymaps_api_token is not None:
            return

        self._set_from_conf(_sentinel, "co2_signal_api_token", prevent_setter=True)
        old_token = self._external_conf.get("co2_signal_api_token")
        if old_token:
            logger.warning(
                "Configuration parameter 'co2_signal_api_token' is deprecated. "
                "Please update your config to use 'electricitymaps_api_token' instead."
            )
            self._electricitymaps_api_token = old_token
            self._conf["electricitymaps_api_token"] = old_token

    def _resolve_output_methods(
        self,
        output_methods,
        save_to_file,
        save_to_api,
        save_to_logger,
        save_to_prometheus,
        save_to_logfire,
    ) -> None:
        save_to_flags = {
            "save_to_file": save_to_file,
            "save_to_api": save_to_api,
            "save_to_logger": save_to_logger,
            "save_to_prometheus": save_to_prometheus,
            "save_to_logfire": save_to_logfire,
        }
        if any(value is not _sentinel for value in save_to_flags.values()):
            warnings.warn(
                "The save_to_* parameters are deprecated and will be removed in a "
                "future version. Use output_methods=[OutputMethod.CSV, ...] instead.",
                # FutureWarning, not DeprecationWarning: this one is aimed at
                # end users, and the default filter hides DeprecationWarning
                # unless it comes from __main__.
                FutureWarning,
                stacklevel=_caller_stacklevel(),
            )

        self._set_from_conf(output_methods, "output_methods")
        if isinstance(self._output_methods, str):
            self._output_methods = [
                OutputMethod(method.strip())
                for method in self._output_methods.split(",")
                if method.strip()
            ]

        if self._output_methods is not None and self._output_methods is not _sentinel:
            self._save_to_file = OutputMethod.CSV in self._output_methods
            self._save_to_api = OutputMethod.API in self._output_methods
            self._save_to_logger = OutputMethod.LOGGER in self._output_methods
            self._save_to_prometheus = OutputMethod.PROMETHEUS in self._output_methods
            self._save_to_logfire = OutputMethod.LOGFIRE in self._output_methods
            self._conf["save_to_file"] = self._save_to_file
            self._conf["save_to_api"] = self._save_to_api
            self._conf["save_to_logger"] = self._save_to_logger
            self._conf["save_to_prometheus"] = self._save_to_prometheus
            self._conf["save_to_logfire"] = self._save_to_logfire
            return

        self._set_from_conf(save_to_api, "save_to_api", False, bool)
        self._set_from_conf(save_to_file, "save_to_file", True, bool)
        self._set_from_conf(save_to_logger, "save_to_logger", False, bool)
        self._set_from_conf(save_to_prometheus, "save_to_prometheus", False, bool)
        self._set_from_conf(save_to_logfire, "save_to_logfire", False, bool)

        self._output_methods = []
        if self._save_to_file:
            self._output_methods.append(OutputMethod.CSV)
        if self._save_to_api:
            self._output_methods.append(OutputMethod.API)
        if self._save_to_logger:
            self._output_methods.append(OutputMethod.LOGGER)
        if self._save_to_prometheus:
            self._output_methods.append(OutputMethod.PROMETHEUS)
        if self._save_to_logfire:
            self._output_methods.append(OutputMethod.LOGFIRE)

    def _initialize_runtime_state(self) -> None:
        self._api_output = None
        self.run_id = uuid.uuid4()
        self._start_time: Optional[float] = None
        self._last_measured_time: float = time.perf_counter()
        self._total_energy: Energy = Energy.from_energy(kWh=0)
        self._total_emissions: float = 0.0
        self._last_energy_covered: Energy = Energy.from_energy(kWh=0)
        self._total_water: Water = Water.from_litres(litres=0)
        self._cpu_utilization_history: List[float] = []
        self._gpu_utilization_history: List[float] = []
        self._ram_utilization_history: List[float] = []
        self._ram_used_history: List[float] = []
        # The monitor thread appends while the measurement thread clears/averages
        self._utilization_history_lock = threading.Lock()
        # A scheduled measurement still running when stop() gave up joining it
        # must not overlap the final one
        self._measurement_lock = threading.RLock()
        self._total_cpu_energy: Energy = Energy.from_energy(kWh=0)
        self._total_gpu_energy: Energy = Energy.from_energy(kWh=0)
        self._total_ram_energy: Energy = Energy.from_energy(kWh=0)
        self._cpu_power: Power = Power.from_watts(watts=0)
        self._gpu_power: Power = Power.from_watts(watts=0)
        self._ram_power: Power = Power.from_watts(watts=0)
        self._cpu_power_sum: float = 0.0
        self._gpu_power_sum: float = 0.0
        self._ram_power_sum: float = 0.0
        self._power_measurement_count: int = 0
        self._measure_occurrence: int = 0
        self._cloud = None
        self._previous_emissions = None
        self._geo = None
        self._task_start_measurement_values = {}
        self._task_stop_measurement_values = {}
        self._tasks: Dict[str, Task] = {}
        self._active_task: Optional[str] = None
        # Name given to start_task, which differs from _active_task when reused
        self._active_task_alias: Optional[str] = None
        self._active_task_emissions_at_start: Optional[EmissionsData] = None
        self._scheduler_paused_by_task = False
        self._hardware = []
        self._hardware_initialized = False

    def _ensure_hardware_ready(self) -> None:
        if self._hardware_initialized:
            return
        self._populate_system_metadata()
        self._initialize_hardware_tracking()
        self._hardware_initialized = True
        self._log_tracker_metadata()

    def _populate_system_metadata(self) -> None:
        self._conf["os"] = platform.platform()
        self._conf["python_version"] = platform.python_version()
        self._conf["cpu_count"] = count_cpus()
        self._conf["cpu_physical_count"] = count_physical_cpus()

    def _initialize_hardware_tracking(self) -> None:
        from codecarbon.core.resource_tracker import ResourceTracker

        resource_tracker = ResourceTracker(self)
        resource_tracker.set_CPU_GPU_ram_tracking()
        self._conf["hardware"] = [item.description() for item in self._hardware]

    def _log_tracker_metadata(self) -> None:
        logger.info(">>> Tracker's metadata:")
        logger.info(f"  Platform system: {self._conf.get('os')}")
        logger.info(f"  Python version: {self._conf.get('python_version')}")
        logger.info(f"  CodeCarbon version: {self._conf.get('codecarbon_version')}")

        hardware_info = self.get_detected_hardware()
        logger.info(f"  Available RAM : {hardware_info['ram_total_size']:.3f} GB")
        logger.info(
            f"  CPU count: {hardware_info['cpu_count']} thread(s) in {hardware_info['cpu_physical_count']} physical CPU(s)"
        )
        logger.info(f"  CPU model: {hardware_info['cpu_model']}")
        logger.info(f"  GPU count: {hardware_info['gpu_count']}")
        if self._gpu_ids:
            logger.info(
                f"  GPU model: {hardware_info['gpu_model']} BUT only tracking these GPU ids : {hardware_info['gpu_ids']}"
            )
            return

        logger.info(f"  GPU model: {hardware_info['gpu_model']}")

    def _initialize_scheduler_state(self) -> None:
        self._scheduler = PeriodicScheduler(
            function=self._measure_power_and_energy,
            interval=self._measure_power_secs,
        )
        self._scheduler_monitor_power = PeriodicScheduler(
            function=self._monitor_power,
            interval=1,
        )

    def _initialize_emissions_context(self) -> None:
        self._data_source = DataSource()
        self._geo = None
        self._emissions = None

    def _ensure_cloud_conf(self) -> None:
        if self._conf.get("_cloud_conf_initialized"):
            return
        cloud = self._get_cloud_metadata()
        self._conf["region"] = cloud.region
        self._conf["provider"] = cloud.provider
        self._conf["_cloud_conf_initialized"] = True

    def _ensure_emissions_engine(self) -> None:
        if self._emissions is not None:
            return
        from codecarbon.core.carbon_intensity import build_providers
        from codecarbon.core.emissions import Emissions

        self._emissions = Emissions(
            self._data_source,
            force_carbon_intensity_g_co2e_kwh=self.force_carbon_intensity_g_co2e_kwh,
            providers=build_providers(self._conf),
        )

    def _ensure_geo_metadata(self) -> None:
        """Load geo metadata on first use to avoid blocking tracker construction."""
        if self._geo is not None:
            return
        self._geo = self._get_geo_metadata()
        cloud: CloudMetadata = self._get_cloud_metadata()
        if cloud.is_on_private_infra:
            self._conf["longitude"] = self._geo.longitude
            self._conf["latitude"] = self._geo.latitude

    @_release_lock_on_error
    def __init__(
        self,
        project_name: Optional[str] = _sentinel,
        measure_power_secs: Optional[float] = _sentinel,
        api_call_interval: Optional[int] = _sentinel,
        api_endpoint: Optional[str] = _sentinel,
        api_key: Optional[str] = _sentinel,
        output_dir: Optional[str] = _sentinel,
        output_file: Optional[str] = _sentinel,
        output_methods: Optional[List[OutputMethod]] = _sentinel,
        save_to_file: Optional[bool] = _sentinel,
        save_to_api: Optional[bool] = _sentinel,
        save_to_logger: Optional[bool] = _sentinel,
        logging_logger: Optional[LoggerOutput] = _sentinel,
        save_to_prometheus: Optional[bool] = _sentinel,
        save_to_logfire: Optional[bool] = _sentinel,
        prometheus_url: Optional[str] = _sentinel,
        output_handlers: Optional[List[BaseOutput]] = _sentinel,
        gpu_ids: Optional[List] = _sentinel,
        emissions_endpoint: Optional[str] = _sentinel,
        experiment_id: Optional[str] = _sentinel,
        experiment_name: Optional[str] = _sentinel,
        electricitymaps_api_token: Optional[str] = _sentinel,
        co2_signal_api_token: Optional[
            str
        ] = _sentinel,  # Deprecated, use electricitymaps_api_token
        tracking_mode: Optional[str] = _sentinel,
        log_level: Optional[Union[int, str]] = _sentinel,
        on_csv_write: Optional[str] = _sentinel,
        live_output_file: Optional[str] = _sentinel,
        logger_preamble: Optional[str] = _sentinel,
        force_cpu_power: Optional[int] = _sentinel,
        force_ram_power: Optional[int] = _sentinel,
        pue: Optional[float] = _sentinel,
        wue: Optional[float] = _sentinel,
        force_carbon_intensity_g_co2e_kwh: Optional[float] = _sentinel,
        force_mode_cpu_load: Optional[bool] = _sentinel,
        force_mode_constant: Optional[bool] = _sentinel,
        allow_multiple_runs: Optional[bool] = _sentinel,
        rapl_include_dram: Optional[bool] = _sentinel,
        rapl_prefer_psys: Optional[bool] = _sentinel,
        metadata: Optional[Union[dict, str]] = _sentinel,
        telemetry_level: Optional[str] = _sentinel,
        use_national_grid_eso_api: Optional[bool] = _sentinel,
    ):
        """
        :param project_name: Project name for current experiment run, default name
                             is "codecarbon".
        :param measure_power_secs: Interval (in seconds) to measure hardware power
                                   usage, defaults to 15.
        :param api_call_interval: Number of measurements between API calls (default: 8).
                            -1: call API only on flush() and at the end.
                            1: at every measure.
                            2: every 2 measures, and so on.
        :param api_endpoint: Optional URL of Code Carbon API endpoint for sending
                             emissions data.
        :param api_key: API key for Code Carbon API (mandatory!).
        :param output_dir: Directory path to which the experiment details are logged,
                           defaults to current directory.
        :param output_file: Name of the output CSV file, defaults to `emissions.csv`.
        :param output_methods: List of :class:`OutputMethod` enum values specifying where
                               to send emissions data. Example::

                                   EmissionsTracker(output_methods=[OutputMethod.CSV, OutputMethod.API])

                               Available values: ``CSV``, ``API``, ``LOGGER``,
                               ``PROMETHEUS``, ``LOGFIRE``, ``BOAMPS``, ``SCI``.
                               When provided, the individual ``save_to_*`` flags are
                               ignored. Defaults to ``[OutputMethod.CSV]``.
                               Can also be set in config as a comma-separated string:
                               ``output_methods=csv,api``.
                               (HTTP output is enabled separately via
                               ``emissions_endpoint``.)
        :param save_to_file: [DEPRECATED] Use ``output_methods`` instead.
                             Indicates if the emission artifacts should be logged to a
                             file, defaults to True.
        :param save_to_api: [DEPRECATED] Use ``output_methods`` instead.
                            Indicates if the emission artifacts should be sent to the
                            CodeCarbon API, defaults to False.
        :param save_to_logger: [DEPRECATED] Use ``output_methods`` instead.
                            Indicates if the emission artifacts should be written
                            to a dedicated logger, defaults to False.
        :param logging_logger: LoggerOutput object encapsulating a logging.logger
                            or a Google Cloud logger.
        :param save_to_prometheus: [DEPRECATED] Use ``output_methods`` instead.
                            Indicates if the emission artifacts should be
                            pushed to prometheus, defaults to False.
        :param save_to_logfire: [DEPRECATED] Use ``output_methods`` instead.
                            Indicates if the emission artifacts should be written
                            to a logfire observability platform, defaults to False.
        :param prometheus_url: url of the prometheus server, defaults to `localhost:9091`.
        :param output_handlers: List of custom output handlers to use. Defaults to [].
        :param gpu_ids: Comma-separated list of GPU ids to track, defaults to None.
                            Can be integer indexes of GPUs on the system, or prefixes to match
                            against GPU identifiers. See NVIDIA docs on CUDA environment variables.
        :param emissions_endpoint: Optional URL of http endpoint for sending emissions
                                   data.
        :param experiment_id: Id of the experiment.
        :param experiment_name: Label of the experiment
        :param electricitymaps_api_token: API token for electricitymaps.com (formerly co2signal.com)
        :param co2_signal_api_token: [DEPRECATED] Use electricitymaps_api_token instead.
                                     Old parameter name for backward compatibility.
        :param tracking_mode: One of "machine", "process" or "container" (beta),
                              to measure the power consumption of the entire machine
                              or to try and isolate the tracked process.
                              "container" currently behaves like "machine".
                              Defaults to "machine".
        :param log_level: Global codecarbon log level. Accepts one of:
                            {"debug", "info", "warning", "error", "critical"}.
                          Defaults to "info".
        :param on_csv_write: When calling tracker.flush() manually: "update" to overwrite
                             the existing run_id row, or "append" to add a new row to the
                             CSV file. Defaults to "append".
        :param live_output_file: Optional CSV filename for interval measurement export.
                             When set, CodeCarbon appends a row on the same cadence as
                             API/Prometheus (``api_call_interval * measure_power_secs``).
                             Use ``"auto"`` (or an empty string) to name the file
                             ``emissions_<run_id>.csv``. Defaults to None (disabled).
        :param logger_preamble: String to systematically include in the logger.
                                messages. Defaults to "".
        :param force_cpu_power: Force the CPU max power consumption in watts. Use this if you
                                know the TDP of your machine.
        :param force_ram_power: Force the RAM power consumption in watts. Use this if you know
                                the power consumption of your RAM. Estimate with
                                `sudo lshw -C memory -short | grep DIMM` to get RAM slots,
                                then RAM power (W) = Number of RAM Slots × 5 Watts.
        :param pue: PUE (Power Usage Effectiveness) of the data center where the
                    experiment is being run. It multiplies both the reported power
                    and the reported energy, including forced values: with
                    `force_cpu_power=100` and `pue=1.5` the CPU is reported at 150 W.
        :param wue: WUE (Water Usage Effectiveness) of the data center. Units of L/kWh:
                    litres of water consumed per kilowatt-hour of electricity consumed.
        :param force_carbon_intensity_g_co2e_kwh: Override grid carbon intensity
                                                  in gCO2e/kWh for emissions calculations.
        :param force_mode_cpu_load: Force the addition of a CPU in MODE_CPU_LOAD
        :param force_mode_constant: Estimate CPU power as a constant fraction of the CPU TDP
                                    (or of `force_cpu_power`), skipping RAPL, Power Gadget,
                                    powermetrics and CPU load tracking. Takes precedence over
                                    `force_mode_cpu_load`. Defaults to False.
        :param allow_multiple_runs: Allow multiple CodeCarbon instances on the same machine.
                                    Defaults to True since v3 (was False in v2).
        :param rapl_include_dram: Include DRAM (memory) power in the counter-based CPU
                                  measurements, defaults to False. When True, measures
                                  CPU package + DRAM. Applies to the Linux RAPL interface
                                  and to the Windows Energy Meter Interface, on systems
                                  exposing separate DRAM domains/channels.
        :param rapl_prefer_psys: Prefer psys (platform) RAPL domain over package domains on
                                 Linux, defaults to False. When True, uses total platform power
                                 (CPU + chipset + PCIe). When False, uses package domains which
                                 are more reliable. Note: psys can report higher values than
                                 CPU TDP and may be unreliable on older systems.
        :param metadata: Free-form metadata bag to enrich outputs. Either a dict or a
                         path to a JSON file containing a dict. Individual output methods
                         read their own section from it. When ``OutputMethod.BOAMPS`` is
                         used, the ``boamps`` key (or, for backward compatibility, the whole
                         dict) is read following the BoAmps schema structure (with ``task``,
                         ``header``, ``quality``, ``infrastructure``, ``environment``
                         sections) to fill the required BoAmps fields (taskStage, taskFamily,
                         algorithms, dataset) that cannot be auto-detected by CodeCarbon.
                         Can also be set in config as a path to a JSON file:
                         ``metadata=metadata.json``.
        :param telemetry_level: Telemetry tier (``disabled`` or ``minimal``).
                                Overrides config file and ``CODECARBON_TELEMETRY_LEVEL`` when set.
                                Defaults to ``minimal``.
        :param use_national_grid_eso_api: Opt-in: when True and the detected location is
                                 Great Britain, fetch live carbon intensity from the UK
                                 National Grid ESO Carbon Intensity API
                                 (https://carbonintensity.org.uk/, Open Government Licence
                                 v3.0) instead of CodeCarbon's static country-average data.
                                 This makes a network call (4 s timeout, value cached
                                 for 5 minutes per process, back-off after a failure)
                                 and reports a Great-Britain-wide figure, not a
                                 regional one. Defaults to False.
        """

        self._external_conf = get_hierarchical_config()
        # Resolve the tier from the constructor kwarg first so that
        # ``EmissionsTracker(telemetry_level="disabled")`` really wins.
        # Offline mode is chosen for no-network runs, so it must never call
        # out, including for telemetry, regardless of config/env/kwarg.
        if isinstance(self, OfflineEmissionsTracker):
            telemetry_settings = TelemetrySettings.resolve(
                external_conf={}, override=TelemetryLevel.disabled
            )
        else:
            telemetry_settings = TelemetrySettings.resolve(
                external_conf=self._external_conf,
                override=None if telemetry_level is _sentinel else telemetry_level,
            )
        self._telemetry = Telemetry(telemetry_settings)
        self._set_from_conf(
            force_carbon_intensity_g_co2e_kwh,
            "force_carbon_intensity_g_co2e_kwh",
            None,
            float,
        )
        parsed_intensity = None
        if self._force_carbon_intensity_g_co2e_kwh is not None:
            try:
                value = float(self._force_carbon_intensity_g_co2e_kwh)
                if value >= 0:
                    parsed_intensity = value
                else:
                    logger.warning(
                        f"Invalid value for force_carbon_intensity_g_co2e_kwh: '{self._force_carbon_intensity_g_co2e_kwh}'. "
                        "It must be a non-negative number. Using default calculation methods."
                    )
            except (ValueError, TypeError):
                logger.warning(
                    f"Invalid value for force_carbon_intensity_g_co2e_kwh: '{self._force_carbon_intensity_g_co2e_kwh}'. "
                    "It must be a numeric value. Using default calculation methods."
                )
        self._force_carbon_intensity_g_co2e_kwh = parsed_intensity
        self._conf["force_carbon_intensity_g_co2e_kwh"] = parsed_intensity
        self.force_carbon_intensity_g_co2e_kwh = parsed_intensity
        if self._configure_multiple_runs(allow_multiple_runs):
            return

        self._set_from_conf(api_call_interval, "api_call_interval", 8, int)
        self._set_from_conf(api_endpoint, "api_endpoint", "https://api.codecarbon.io")
        self._set_from_conf(api_key, "api_key", "api_key")
        self._configure_electricitymaps_token(
            electricitymaps_api_token, co2_signal_api_token
        )

        self._set_from_conf(emissions_endpoint, "emissions_endpoint")
        self._set_from_conf(experiment_name, "experiment_name", "base")
        self._set_from_conf(gpu_ids, "gpu_ids")
        self._set_from_conf(log_level, "log_level", "info")
        self._set_from_conf(measure_power_secs, "measure_power_secs", 15, float)
        self._set_from_conf(output_dir, "output_dir", ".")
        self._set_from_conf(output_file, "output_file", "emissions.csv")
        self._set_from_conf(project_name, "project_name", "codecarbon")
        self._resolve_output_methods(
            output_methods,
            save_to_file,
            save_to_api,
            save_to_logger,
            save_to_prometheus,
            save_to_logfire,
        )

        self._set_from_conf(logging_logger, "logging_logger")
        self._set_from_conf(prometheus_url, "prometheus_url", "localhost:9091")
        self._set_from_conf(output_handlers, "output_handlers", [])
        self._set_from_conf(tracking_mode, "tracking_mode", TrackingMode.MACHINE.value)
        self._set_from_conf(on_csv_write, "on_csv_write", "append")
        self._set_from_conf(live_output_file, "live_output_file", None)
        self._set_from_conf(metadata, "metadata")
        self._set_from_conf(logger_preamble, "logger_preamble", "")
        self._set_from_conf(force_cpu_power, "force_cpu_power", None, float)
        self._set_from_conf(force_ram_power, "force_ram_power", None, float)
        self._set_from_conf(
            use_national_grid_eso_api, "use_national_grid_eso_api", False, bool
        )
        self._set_from_conf(pue, "pue", 1.0, float)
        self._set_from_conf(wue, "wue", 0, float)
        self._set_from_conf(force_mode_cpu_load, "force_mode_cpu_load", False, bool)
        self._set_from_conf(rapl_include_dram, "rapl_include_dram", False, bool)
        self._set_from_conf(rapl_prefer_psys, "rapl_prefer_psys", False, bool)
        self._set_from_conf(force_mode_constant, "force_mode_constant", False, bool)
        self._set_from_conf(
            experiment_id, "experiment_id", "5b0fa12a-3dd7-45bb-9766-cc326314d9f1"
        )

        if self.force_carbon_intensity_g_co2e_kwh is not None:
            logger.info(
                f"Using forced carbon intensity: {self.force_carbon_intensity_g_co2e_kwh} gCO2e/kWh."
            )

        if self._tracking_mode not in {mode.value for mode in TrackingMode}:
            valid = ", ".join(repr(mode.value) for mode in TrackingMode)
            raise ValueError(
                f"tracking_mode must be one of {valid}, got {self._tracking_mode!r}"
            )
        # Store the plain string, also when a TrackingMode member was passed:
        # formatting a member gives "TrackingMode.CONTAINER" on Python 3.11+.
        self._tracking_mode = TrackingMode(self._tracking_mode).value
        self._conf["tracking_mode"] = self._tracking_mode
        set_logger_level(self._log_level)
        set_logger_format(self._logger_preamble)
        warn_on_multi_rank_double_counting(self._tracking_mode)
        self._initialize_runtime_state()
        self._initialize_scheduler_state()
        self._initialize_emissions_context()
        self._telemetry.notice_once_if_implicit()
        self._init_output_methods(api_key=self._api_key)

    @suppress(Exception)
    def _send_telemetry_at_stop(self, emissions_data: EmissionsData) -> None:
        self._telemetry.send_at_stop(self, emissions_data)

    def _init_output_methods(self, *, api_key: str = None):
        """
        Prepare the different output methods based on ``self._output_methods``.
        """
        methods = set(self._output_methods) if self._output_methods else set()

        if (
            not methods
            and not self._emissions_endpoint
            and self._live_output_file is None
        ):
            return

        from codecarbon.output_methods.file import FileOutput
        from codecarbon.output_methods.http import CodeCarbonAPIOutput, HTTPOutput
        from codecarbon.output_methods.metrics.logfire import LogfireOutput
        from codecarbon.output_methods.metrics.prometheus import PrometheusOutput

        methods = set(self._output_methods) if self._output_methods else set()
        csv_file_handler = None

        if OutputMethod.CSV in methods:
            csv_file_handler = FileOutput(
                self._output_file,
                self._output_dir,
                self._on_csv_write,
            )
            self._output_handlers.append(csv_file_handler)

        if OutputMethod.LOGGER in methods:
            if self._logging_logger is None:
                logger.warning(
                    "OutputMethod.LOGGER was requested but no `logging_logger`"
                    " was provided, so the logger output is skipped. Pass"
                    " `logging_logger=LoggerOutput(...)` to EmissionsTracker"
                    " to enable it."
                )
            else:
                self._output_handlers.append(self._logging_logger)

        if self._emissions_endpoint:
            self._output_handlers.append(HTTPOutput(self._emissions_endpoint))

        if OutputMethod.API in methods:
            cc_api__out = CodeCarbonAPIOutput(
                endpoint_url=self._api_endpoint,
                experiment_id=self._experiment_id,
                api_key=api_key,
                conf=self._conf,
                # _adopt_api_run() creates the run before each record.
                create_run_on_emit=False,
            )
            self._api_output = cc_api__out
            self._output_handlers.append(cc_api__out)

        if OutputMethod.PROMETHEUS in methods:
            self._output_handlers.append(
                PrometheusOutput(
                    self._prometheus_url,
                    job_name=re.sub(
                        r"[^a-zA-Z0-9_-]",
                        "_",
                        f"{self._project_name}_{self._experiment_name}",
                    ),
                )
            )

        if OutputMethod.LOGFIRE in methods:
            self._output_handlers.append(LogfireOutput())

        if OutputMethod.BOAMPS in methods:
            self._output_handlers.append(self._build_boamps_output())

        if OutputMethod.SCI in methods:
            self._output_handlers.append(self._build_sci_output())

        self._init_interval_csv_output(csv_file_handler)

    def _resolve_metadata(self) -> Optional[dict]:
        """
        Resolve the generic ``metadata`` (a dict or a path to a JSON file) to a
        dict, or None when it is absent or unreadable.
        """
        metadata = getattr(self, "_metadata", None)

        if isinstance(metadata, str) and metadata:
            try:
                with open(metadata) as f:
                    metadata = json.load(f)
            except FileNotFoundError:
                logger.error(f"Metadata file not found: {metadata}")
                metadata = None
            except json.JSONDecodeError as e:
                logger.error(f"Invalid JSON in metadata file '{metadata}': {e}")
                metadata = None

        return metadata if isinstance(metadata, dict) else None

    def _build_sci_output(self):
        """
        Build a SCIOutput, enriched with the ``sci`` section of the generic
        ``metadata`` when available.
        """
        from codecarbon.output_methods.sci import SCIOutput

        metadata = self._resolve_metadata()
        sci_context = metadata.get("sci") if metadata else None
        if sci_context:
            try:
                return SCIOutput.from_dict(sci_context, output_dir=self._output_dir)
            except (TypeError, ValueError) as e:
                logger.error(
                    f"Invalid 'sci' section in metadata: {e}. "
                    "Writing an SCI report without the declarations."
                )
        return SCIOutput(output_dir=self._output_dir)

    def _build_boamps_output(self) -> BoAmpsOutput:
        """
        Build a BoAmpsOutput, enriched with user-provided metadata when available.

        The generic ``metadata`` (a dict or a path to a JSON file) is resolved to a
        dict, then the BoAmps section is read from its ``boamps`` key. For backward
        compatibility, if there is no ``boamps`` key the whole dict is used as the
        BoAmps context. Falls back to a bare BoAmpsOutput when no metadata is provided.
        """
        metadata = self._resolve_metadata()

        from codecarbon.output_methods.boamps import BoAmpsOutput

        if isinstance(metadata, dict):
            boamps_context = metadata.get("boamps", metadata)
            if isinstance(boamps_context, dict) and boamps_context:
                return BoAmpsOutput.from_dict(
                    boamps_context, output_dir=self._output_dir
                )

        return BoAmpsOutput(output_dir=self._output_dir)

    def _resolve_live_output_file(self) -> Optional[str]:
        """Return the interval CSV filename, or None when interval export is disabled."""
        from codecarbon.output_methods.file import IntervalFileOutput

        if self._live_output_file is None:
            return None
        if self._live_output_file_is_auto():
            return IntervalFileOutput.run_file_name(self.run_id)
        return self._live_output_file.strip()

    def _live_output_file_is_auto(self) -> bool:
        """``"auto"`` or ``""``: name the interval CSV after the run_id."""
        name = (
            self._live_output_file.strip()
            if isinstance(self._live_output_file, str)
            else ""
        )
        return name in ("", "auto")

    def _init_interval_csv_output(self, csv_file_handler) -> None:
        """
        Opt-in interval CSV export (#467): write measurement rows on the same
        cadence as API/Prometheus live outputs.
        """
        from codecarbon.output_methods.file import IntervalFileOutput

        interval_file_name = self._resolve_live_output_file()
        if interval_file_name is None:
            return
        if self._api_call_interval == -1:
            logger.warning(
                "live_output_file is set but api_call_interval=-1 disables live"
                " outputs: %s will only get a row at flush() and stop().",
                interval_file_name,
            )

        # Compare paths, not spellings: "./emissions.csv" is the primary file too.
        if csv_file_handler is not None and os.path.abspath(
            csv_file_handler.save_file_path
        ) == os.path.abspath(os.path.join(self._output_dir, interval_file_name)):
            csv_file_handler.enable_live_out = True
            logger.info(
                "Interval CSV export enabled on %s "
                "(every api_call_interval * measure_power_secs)",
                interval_file_name,
            )
            return

        self._output_handlers.append(
            IntervalFileOutput(
                interval_file_name,
                self._output_dir,
                name_after_run_id=self._live_output_file_is_auto(),
            )
        )
        logger.info(
            "Interval CSV export enabled: %s "
            "(every api_call_interval * measure_power_secs)",
            interval_file_name,
        )

    def get_detected_hardware(self) -> Dict[str, Any]:
        """
        Get the detected hardware.
        :return: A dictionary containing hardware data.
        """
        self._ensure_hardware_ready()
        hardware_info = {
            "ram_total_size": self._conf.get("ram_total_size"),
            "cpu_count": self._conf.get("cpu_count"),
            "cpu_physical_count": self._conf.get("cpu_physical_count"),
            "cpu_model": self._conf.get("cpu_model"),
            "gpu_count": self._conf.get("gpu_count"),
            "gpu_model": self._conf.get("gpu_model"),
            "gpu_ids": self._conf.get("gpu_ids"),
        }
        return hardware_info

    def service_shutdown(self, signum, frame):
        """
        Signal handler that stops the tracker on SIGTERM/SIGINT, for use when
        CodeCarbon runs as a long-lived service. Register it with:

        ```py
        import signal

        tracker = EmissionsTracker()
        signal.signal(signal.SIGTERM, tracker.service_shutdown)
        signal.signal(signal.SIGINT, tracker.service_shutdown)
        ```

        :param signum: Signal number, passed by `signal.signal`
        :param frame: Current stack frame, passed by `signal.signal`
        :return: None
        """
        logger.warning("service_shutdown - Caught signal %d" % signum)
        self.stop()

    @suppress(Exception)
    def start(self) -> None:
        """
        Starts tracking the experiment.
        Currently, Nvidia GPUs are supported.
        :return: None
        """
        # if another instance of codecarbon is already running, stop here
        if (
            hasattr(self, "_another_instance_already_running")
            and self._another_instance_already_running
        ):
            logger.warning(
                "Another instance of codecarbon is already running. Exiting."
            )
            return
        if self._start_time is not None:
            logger.warning("Already started tracking")
            return

        self._ensure_hardware_ready()
        self._adopt_api_run()

        self._last_measured_time = self._start_time = time.perf_counter()

        self._clear_utilization_history()

        # Read initial energy for hardware
        for hardware in self._hardware:
            hardware.start()

        self._scheduler.start()
        # Always started: it also samples power for hardware without an
        # energy counter, needed even when nothing is written out.
        self._scheduler_monitor_power.start()
        self._measure_power_and_energy()

    def start_task(self, task_name=None) -> None:
        """
        Start tracking a dedicated execution task.
        :param task_name: Name of the task to be isolated.
        :return: None
        """
        # if another instance of codecarbon is already running, stop here
        if (
            hasattr(self, "_another_instance_already_running")
            and self._another_instance_already_running
        ):
            logger.warning(
                "Another instance of codecarbon is already running. Exiting."
            )
            return
        try:
            self._ensure_emissions_engine()
        except Exception:
            logger.error("Tracker not initialized. Please check the logs.")
            return

        self._ensure_hardware_ready()

        # Stop scheduler as we do not want it to interfere with the task measurement
        if self._scheduler:
            # Only resume it in stop_task if it was actually running, i.e. the tracker
            # was started with start(). Pure start_task/stop_task usage must not leave
            # a periodic measurement running behind. The flag is sticky: a second
            # start_task call sees an already stopped scheduler and must not clear it.
            self._scheduler_paused_by_task = (
                self._scheduler_paused_by_task or not self._scheduler._stopped
            )
            self._scheduler.stop()

        # Task background thread for measuring power
        self._scheduler_monitor_power.start()

        if self._active_task:
            logger.warning("A task is already under measure")
            return
        if not task_name:
            task_name = uuid.uuid4().__str__()
        requested_name = task_name
        if task_name in self._tasks.keys():
            task_name += "_" + uuid.uuid4().__str__()
        # start_task() can be used without start(): create the API run here too.
        # A previous start() or start_task() already wrote records, so a switch
        # of run_id is late.
        self._adopt_api_run(late=self._start_time is not None)
        self._last_measured_time = self._start_time = time.perf_counter()

        self._clear_utilization_history()

        # Read initial energy for hardware
        for hardware in self._hardware:
            hardware.start()
        # The API run was just tried above: do not try again.
        prepared_data_for_task_start = self._prepare_emissions_data(adopt_api_run=False)
        self._active_task_emissions_at_start = dataclasses.replace(
            prepared_data_for_task_start
        )
        # The existing call to _compute_emissions_delta uses the result of _prepare_emissions_data.
        # Let's make sure it uses the same one we captured.
        self._compute_emissions_delta(prepared_data_for_task_start)

        self._tasks.update(
            {
                task_name: Task(
                    task_name=task_name,
                )
            }
        )
        self._active_task = task_name
        self._active_task_alias = requested_name

    def _resume_scheduler_if_paused_by_task(self) -> None:
        """
        Restart the periodic scheduler if, and only if, start_task paused a running
        one. No-op for pure start_task/stop_task usage, and when called from stop()
        where the scheduler has already been released.
        The 1s monitoring scheduler, stopped by stop_task, is restarted with it.
        """
        if self._scheduler is not None and self._scheduler_paused_by_task:
            self._scheduler_paused_by_task = False
            self._scheduler.start()
            if self._scheduler_monitor_power is not None:
                self._scheduler_monitor_power.start()

    def stop_task(self, task_name: str = None) -> EmissionsData:
        """
        Stop tracking a dedicated execution task. Delta energy is computed by task, to isolate its contribution to total
        emissions.
        :return: EmissionData for an execution task
        """
        if self._active_task is None:
            logger.warning("stop_task : No active task to stop.")
            # Still resume, so an ignored call does not leave the periodic
            # scheduler paused for the rest of the run.
            self._resume_scheduler_if_paused_by_task()
            return None
        if task_name and task_name not in (self._active_task, self._active_task_alias):
            logger.warning(f"stop_task : Task '{task_name}' is not running, ignoring.")
            self._resume_scheduler_if_paused_by_task()
            return None
        task_name = self._active_task

        if self._scheduler_monitor_power:
            self._scheduler_monitor_power.stop()
        self._measure_power_and_energy()
        # No API run creation here: this record is not sent anywhere, and a
        # blocking HTTP call would be counted in the task duration.
        emissions_data = self._prepare_emissions_data(
            adopt_api_run=False
        )  # This is emissions_data_at_stop

        if self._active_task_emissions_at_start is None:
            logger.error(
                f"Task {task_name}: _active_task_emissions_at_start was None. "
                "This indicates an issue, possibly start_task was not called or was corrupted. "
                "Reporting zero delta for this task to avoid errors."
            )
            emissions_data_delta = dataclasses.replace(emissions_data)
            # Zero out energy fields for the delta
            emissions_data_delta.emissions = 0.0
            emissions_data_delta.emissions_rate = 0.0
            emissions_data_delta.cpu_energy = 0.0
            emissions_data_delta.gpu_energy = 0.0
            emissions_data_delta.ram_energy = 0.0
            emissions_data_delta.energy_consumed = 0.0
        else:
            emissions_data_delta = dataclasses.replace(emissions_data)
            emissions_data_delta.compute_delta_emission(
                self._active_task_emissions_at_start
            )

        # Update global _previous_emissions state using the current totals at task stop.
        self._compute_emissions_delta(emissions_data)

        task_duration = Time.from_seconds(
            time.perf_counter() - self._tasks[task_name].start_time
        )

        # task_emission_data is the final delta object to be returned and stored
        task_emission_data = emissions_data_delta
        task_emission_data.duration = (
            task_duration.seconds
        )  # Set the correct duration for the task

        self._tasks[task_name].emissions_data = task_emission_data
        self._tasks[task_name].is_active = False
        self._active_task = None
        self._active_task_alias = None
        self._active_task_emissions_at_start = None  # Clear task-specific start data

        self._resume_scheduler_if_paused_by_task()

        return task_emission_data

    @suppress(Exception)
    def flush(self) -> Optional[float]:
        """
        Write the emissions to disk or call the API depending on the configuration,
        but keep running the experiment.
        :return: CO2 emissions in kgs
        """
        # if another instance of codecarbon is already running, Nothing to do here
        if (
            hasattr(self, "_another_instance_already_running")
            and self._another_instance_already_running
        ):
            logger.warning(
                "Another instance of codecarbon is already running. Exiting."
            )
            return
        if self._start_time is None:
            logger.error("You first need to start the tracker.")
            return None

        # Run to calculate the power used from last
        # scheduled measurement to shutdown
        self._measure_power_and_energy_if_stale()

        emissions_data = self._prepare_emissions_data()
        emissions_data_delta = self._compute_emissions_delta(emissions_data)

        self._persist_data(
            total_emissions=emissions_data,
            delta_emissions=emissions_data_delta,
            experiment_name=self._experiment_name,
        )

        return emissions_data.emissions

    @suppress(Exception)
    def stop(self) -> Optional[float]:
        """
        Stops tracking the experiment
        :return: CO2 emissions in kgs
        """

        # if another instance of codecarbon is already running, Nothing to do here
        if (
            hasattr(self, "_another_instance_already_running")
            and self._another_instance_already_running
        ):
            logger.warning(
                "Another instance of codecarbon is already running. Exiting."
            )
            return
        if self._start_time is None:
            logger.warning("Tracker already stopped or never started.")
            return getattr(self, "final_emissions", None)

        if not self._allow_multiple_runs:
            self._lock.release()

        if self._scheduler:
            self._scheduler.stop()
            self._scheduler = None
        if self._scheduler_monitor_power:
            self._scheduler_monitor_power.stop()
            self._scheduler_monitor_power = None
        else:
            logger.warning("Tracker already stopped !")
        for task_name in self._tasks:
            if self._tasks[task_name].is_active:
                self.stop_task(task_name=task_name)
        # Run to calculate the power used from last
        # scheduled measurement to shutdown
        # or if scheduler interval was longer than the run
        self._measure_power_and_energy_if_stale()

        emissions_data = self._prepare_emissions_data()
        emissions_data_delta = self._compute_emissions_delta(emissions_data)
        self._send_telemetry_at_stop(emissions_data)

        self._persist_data(
            total_emissions=emissions_data,
            delta_emissions=emissions_data_delta,
            experiment_name=self._experiment_name,
        )

        self.final_emissions_data = emissions_data
        self.final_emissions = emissions_data.emissions

        for handler in self._output_handlers:
            handler.exit()

        self._start_time = None

        return emissions_data.emissions

    def _persist_data(
        self,
        total_emissions: EmissionsData,
        delta_emissions: EmissionsData,
        experiment_name=None,
    ):
        task_emissions_data = []
        for task in self._tasks:
            task_emissions_data.append(self._tasks[task].out())

        for handler in self._output_handlers:
            handler.out(total_emissions, delta_emissions)
            if len(task_emissions_data) > 0:
                handler.task_out(task_emissions_data, experiment_name)

    def _update_emissions(self) -> None:
        """
        Compute emissions for the energy consumed since the last update
        and add them to the total emissions.
        """
        self._ensure_geo_metadata()
        self._ensure_emissions_engine()
        delta_energy = self._total_energy - self._last_energy_covered
        if delta_energy.kWh > 0:
            cloud: CloudMetadata = self._get_cloud_metadata()
            if cloud.is_on_private_infra:
                delta_emissions = self._emissions.get_private_infra_emissions(
                    delta_energy, self._geo
                )
            else:
                delta_emissions = self._emissions.get_cloud_emissions(
                    delta_energy, cloud, self._geo
                )
            self._total_emissions += delta_emissions
            self._last_energy_covered = self._total_energy

    def _adopt_api_run(self, late: bool = False) -> None:
        """
        Create the API run if it does not exist yet (blocking HTTP call), then
        use its id as run_id, so every output shares it.
        :param late: records may already carry the local run_id, so warn when
            it switches, and stay quiet on failure to avoid repeating the error.
        """
        if self._api_output is None:
            return
        try:
            self._api_output._ensure_api_run()
        except Exception:
            # The API client already logs the failure itself.
            if not late:
                logger.warning(
                    f"Could not create the API run, using local run_id {self.run_id}"
                )
            return
        api_run_id = self._api_output.run_id
        if api_run_id and api_run_id != self.run_id:
            if late:
                logger.warning(
                    f"API run created late: switching run_id from {self.run_id} to"
                    f" {api_run_id}. Earlier local records used {self.run_id}."
                )
            self.run_id = api_run_id

    def _prepare_emissions_data(self, adopt_api_run: bool = True) -> EmissionsData:
        """
        Prepare the emissions data to be sent to the API or written to a file.
        :param adopt_api_run: try to create the API run first, if it is missing.
        :return: EmissionsData object with the total emissions data.
        """
        if adopt_api_run:
            # Before building the record, so the record written when the API
            # comes back already carries the API run id.
            self._adopt_api_run(late=True)
        self._update_emissions()
        self._ensure_cloud_conf()
        cloud = self._get_cloud_metadata()
        duration: Time = Time.from_seconds(time.perf_counter() - self._start_time)

        emissions = self._total_emissions
        if cloud.is_on_private_infra:
            country_name = self._geo.country_name
            country_iso_code = self._geo.country_iso_code
            region = self._geo.region
            on_cloud = "N"
            cloud_provider = ""
            cloud_region = ""
        else:
            # Try to get cloud region metadata, fall back to geo metadata if not found
            try:
                country_name = self._emissions.get_cloud_country_name(cloud)
            except ValueError:
                logger.debug(
                    f"Cloud region {cloud.region} not found in cloud data, "
                    "using geo metadata for country name"
                )
                country_name = self._geo.country_name

            try:
                country_iso_code = self._emissions.get_cloud_country_iso_code(cloud)
            except ValueError:
                logger.debug(
                    f"Cloud region {cloud.region} not found in cloud data, "
                    "using geo metadata for country ISO code"
                )
                country_iso_code = self._geo.country_iso_code

            try:
                region = self._emissions.get_cloud_geo_region(cloud)
            except ValueError:
                logger.debug(
                    f"Cloud region {cloud.region} not found in cloud data, "
                    "using geo metadata for region"
                )
                region = self._geo.region

            on_cloud = "Y"
            cloud_provider = cloud.provider
            cloud_region = cloud.region

        # Calculate average power values across all measurements
        avg_cpu_power = (
            self._cpu_power_sum / self._power_measurement_count
            if self._power_measurement_count > 0
            else self._cpu_power.W
        )
        avg_gpu_power = (
            self._gpu_power_sum / self._power_measurement_count
            if self._power_measurement_count > 0
            else self._gpu_power.W
        )
        avg_ram_power = (
            self._ram_power_sum / self._power_measurement_count
            if self._power_measurement_count > 0
            else self._ram_power.W
        )

        total_emissions = EmissionsData(
            timestamp=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            project_name=self._project_name,
            run_id=str(self.run_id),
            experiment_id=str(self._experiment_id),
            duration=duration.seconds,
            emissions=emissions,  # kg
            emissions_rate=emissions / duration.seconds,  # kg/s
            cpu_utilization_percent=(
                self._mean_utilization(self._cpu_utilization_history)
            ),
            gpu_utilization_percent=(
                self._mean_utilization(self._gpu_utilization_history)
            ),
            ram_utilization_percent=(
                self._mean_utilization(self._ram_utilization_history)
            ),
            ram_used_gb=(self._mean_utilization(self._ram_used_history)),
            cpu_power=avg_cpu_power,
            gpu_power=avg_gpu_power,
            ram_power=avg_ram_power,
            cpu_energy=self._total_cpu_energy.kWh,
            gpu_energy=self._total_gpu_energy.kWh,
            ram_energy=self._total_ram_energy.kWh,
            energy_consumed=self._total_energy.kWh,
            water_consumed=self._total_water.litres,
            country_name=country_name,
            country_iso_code=country_iso_code,
            region=region,
            on_cloud=on_cloud,
            cloud_provider=cloud_provider,
            cloud_region=cloud_region,
            os=self._conf.get("os"),
            python_version=self._conf.get("python_version"),
            codecarbon_version=self._conf.get("codecarbon_version"),
            gpu_count=self._conf.get("gpu_count", 0),
            gpu_model=self._conf.get("gpu_model", ""),
            cpu_count=self._conf.get("cpu_count"),
            cpu_model=self._conf.get("cpu_model"),
            longitude=self._conf.get("longitude"),
            latitude=self._conf.get("latitude"),
            ram_total_size=self._conf.get("ram_total_size"),
            tracking_mode=self._conf.get("tracking_mode"),
            pue=self._pue,
            wue=self._wue,
        )
        logger.debug(total_emissions)
        return total_emissions

    def _compute_emissions_delta(self, total_emissions: EmissionsData) -> EmissionsData:
        """
        Compute the delta emissions since the last call to this method.
        :param total_emissions: The total emissions data to compute the delta from.
        :return: EmissionsData with the delta emissions.
        """
        if self._previous_emissions is None:
            self._previous_emissions = total_emissions
            delta_emissions: EmissionsData = total_emissions
        else:
            # Create a copy
            delta_emissions = dataclasses.replace(total_emissions)
            # Compute emissions rate from delta
            delta_emissions.compute_delta_emission(self._previous_emissions)
            # TODO : find a way to store _previous_emissions only when
            # TODO : the API call succeeded
            self._previous_emissions = total_emissions
        return delta_emissions

    @abstractmethod
    def _get_geo_metadata(self) -> GeoMetadata:
        """
        :return: Metadata containing geographical info
        """

    @abstractmethod
    def _get_cloud_metadata(self) -> CloudMetadata:
        """
        :return: Metadata containing cloud info
        """

    def _clear_utilization_history(self) -> None:
        with self._utilization_history_lock:
            self._cpu_utilization_history.clear()
            self._ram_utilization_history.clear()
            self._ram_used_history.clear()
            self._gpu_utilization_history.clear()

    def _mean_utilization(self, history: List[float]) -> float:
        with self._utilization_history_lock:
            return sum(history) / len(history) if history else 0

    def _monitor_power(self) -> None:
        """
        Monitor the power consumption of the hardware.
        We do this for hardware that does not support energy monitoring.
        So we could average the power consumption.
        This method is called every 1 second. Even if we are in Task mode.
        """
        for hardware in self._hardware:
            if isinstance(hardware, (CPU, GPU)):
                hardware.monitor_power()

        # Collect CPU and RAM utilization metrics
        cpu_utilization = psutil.cpu_percent()
        ram_utilization = psutil.virtual_memory().percent
        ram_used = psutil.virtual_memory().used / (1024**3)

        # Collect GPU utilization metrics (lightweight path — skips
        # heavyweight calls like process lists, memory, temperature).
        gpu_utilizations = []
        for hardware in self._hardware:
            if isinstance(hardware, GPU):
                gpu_ids_to_monitor = hardware.gpu_ids
                for gpu_detail in hardware.devices.get_gpu_utilization_list():
                    resolved_gpu_index = gpu_detail.get("gpu_index")
                    if (
                        resolved_gpu_index is not None
                        and resolved_gpu_index in gpu_ids_to_monitor
                        and "gpu_utilization" in gpu_detail
                    ):
                        gpu_utilizations.append(gpu_detail["gpu_utilization"])

        with self._utilization_history_lock:
            self._cpu_utilization_history.append(cpu_utilization)
            self._ram_utilization_history.append(ram_utilization)
            self._ram_used_history.append(ram_used)
            self._gpu_utilization_history.extend(gpu_utilizations)

    def _do_measurements(self) -> None:
        for hardware in self._hardware:
            h_time = time.perf_counter()
            # Compute last_duration again for more accuracy
            last_duration = time.perf_counter() - self._last_measured_time
            (
                power,
                energy,
            ) = hardware.measure_power_and_energy(last_duration=last_duration)
            # Apply the PUE of the datacenter
            power *= self._pue
            energy *= self._pue
            water = Water.from_litres(litres=self._wue * energy.kWh)
            self._total_energy += energy
            self._total_water += water
            if isinstance(hardware, CPU):
                self._total_cpu_energy += energy
                self._cpu_power = power
                # Accumulate for running average
                self._cpu_power_sum += power.W
                logger.info(
                    f"Delta energy consumed for CPU with {hardware._mode} : {energy.kWh:.6f} kWh"
                    + f", power : {self._cpu_power.W} W"
                )
                logger.info(
                    f"Energy consumed for All CPU : {self._total_cpu_energy.kWh:.6f} kWh"
                )
            elif isinstance(hardware, GPU):
                self._total_gpu_energy += energy
                self._gpu_power = power
                # Accumulate for running average
                self._gpu_power_sum += power.W
                logger.info(
                    f"Energy consumed for all GPUs : {self._total_gpu_energy.kWh:.6f} kWh"
                    + f". Total GPU Power : {self._gpu_power.W} W"
                )

            elif isinstance(hardware, RAM):
                self._total_ram_energy += energy
                self._ram_power = power
                # Accumulate for running average
                self._ram_power_sum += power.W
                logger.info(
                    f"Energy consumed for RAM : {self._total_ram_energy.kWh:.6f} kWh"
                    + f". RAM Power : {self._ram_power.W} W"
                )
            elif isinstance(hardware, Raspberry):
                if hardware.chip_part == "CPU":
                    self._total_cpu_energy += energy
                    self._cpu_power = power
                    self._cpu_power_sum += power.W
                    logger.info(
                        f"Energy consumed for all CPUs : {self._total_cpu_energy.kWh:.6f} kWh"
                        + f". Total CPU Power : {self._cpu_power.W} W"
                    )
                elif hardware.chip_part == "RAM":
                    self._total_ram_energy += energy
                    self._ram_power = power
                    self._ram_power_sum += power.W
                    logger.info(
                        f"Energy consumed for RAMs : {self._total_ram_energy.kWh:.6f} kWh"
                        + f". Total RAM Power : {self._ram_power.W} W"
                    )
            elif isinstance(hardware, AppleSiliconChip):
                if hardware.chip_part == "CPU":
                    self._total_cpu_energy += energy
                    self._cpu_power = power
                    # Accumulate for running average
                    self._cpu_power_sum += power.W
                    logger.info(
                        f"Energy consumed for all CPUs : {self._total_cpu_energy.kWh:.6f} kWh"
                        + f". Total CPU Power : {self._cpu_power.W} W"
                    )
                elif hardware.chip_part == "GPU":
                    self._total_gpu_energy += energy
                    self._gpu_power = power
                    # Accumulate for running average
                    self._gpu_power_sum += power.W
                    logger.info(
                        f"Energy consumed for all AppleSilicon GPUs : {self._total_gpu_energy.kWh:.6f} kWh"
                        + f". Total GPU Power : {self._gpu_power.W} W"
                    )
            else:
                logger.error(f"Unknown hardware type: {hardware} ({type(hardware)})")
            h_time = time.perf_counter() - h_time
            logger.debug(
                f"Done measure for {hardware.__class__.__name__} - measurement time: {h_time:,.4f} s - last call {last_duration:,.2f} s"
            )
        # Increment measurement count for power averaging
        self._power_measurement_count += 1
        logger.info(
            f"{self._total_energy.kWh:.6f} kWh of electricity and {self._total_water.litres:.6f} L of water were used since the beginning."
        )

    def _measure_power_and_energy_if_stale(self, min_interval_s: float = 0.05) -> None:
        """Measure only if the last sample is older than ``min_interval_s``."""
        with self._measurement_lock:
            if time.perf_counter() - self._last_measured_time >= min_interval_s:
                self._measure_power_and_energy()

    def _measure_power_and_energy(self) -> None:
        """
        A function that is periodically run by the `BackgroundScheduler`
        every `self._measure_power_secs` seconds.
        :return: None
        """
        with self._measurement_lock:
            self._measure_power_and_energy_locked()

    def _measure_power_and_energy_locked(self) -> None:
        try:
            last_duration = time.perf_counter() - self._last_measured_time
        except AttributeError as e:
            logger.debug(
                f"You need to start the tracker first before measuring. Or maybe you do multiple run at the same time ? Error: {e}"
            )
            raise e

        warning_duration = self._measure_power_secs * 3
        if (
            last_duration > warning_duration
            and self._scheduler
            and not self._scheduler._stopped
        ):
            warn_msg = (
                "Background scheduler didn't run for a long period"
                + " (%ds), results might be inaccurate"
            )
            logger.warning(warn_msg, last_duration)

        self._do_measurements()
        self._last_measured_time = time.perf_counter()
        self._measure_occurrence += 1
        # Special case: metrics and api calls are sent every `api_call_interval` measures
        if (
            self._api_call_interval != -1
            and len(self._output_handlers) > 0
            and self._measure_occurrence >= self._api_call_interval
        ):
            emissions = self._prepare_emissions_data()
            emissions_delta = self._compute_emissions_delta(emissions)
            logger.info(
                f"{emissions_delta.emissions_rate * 1000:.6f} g.CO2eq/s mean an estimation of "
                + f"{emissions_delta.emissions_rate * 3600 * 24 * 365:,} kg.CO2eq/year"
            )
            for handler in self._output_handlers:
                handler.live_out(emissions, emissions_delta)
            self._measure_occurrence = 0
        logger.debug(f"last_duration={last_duration}\n------------------------")

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_value, tb) -> None:
        self.stop()


class OfflineEmissionsTracker(BaseEmissionsTracker):
    """
    Offline implementation of the `EmissionsTracker`
    In addition to the standard arguments, the following are required.
    """

    _country_iso_code = None
    _country_name, _region, country_2letter_iso_code = None, None, None

    def __init__(
        self,
        *args,
        country_iso_code: Optional[str] = _sentinel,
        region: Optional[str] = _sentinel,
        cloud_provider: Optional[str] = _sentinel,
        cloud_region: Optional[str] = _sentinel,
        country_2letter_iso_code: Optional[str] = _sentinel,
        **kwargs,
    ):
        """
        :param country_iso_code: 3-letter ISO code of the country where the experiment
                                 is being run. See global_energy_mix.json for available
                                 countries.
        :param region: Optional Province/State/City where the infrastructure is hosted.
                       Supported for US States and Canada (e.g. California, New York).
        :param cloud_provider: The cloud provider specified for estimating emissions
                               intensity, defaults to None.
                               See https://github.com/mlco2/codecarbon/
                                        blob/master/codecarbon/data/cloud/impact.csv
                               for a list of cloud providers
        :param cloud_region: The region of the cloud data center, defaults to None.
                             See https://github.com/mlco2/codecarbon/
                                        blob/master/codecarbon/data/cloud/impact.csv
                             for a list of cloud regions.
        :param country_2letter_iso_code: For use with the Electricity Maps emissions API.
                                         See http://api.electricitymap.org/v3/zones for
                                         a list of codes and their corresponding
                                         locations.
        """
        self._external_conf = get_hierarchical_config()
        self._set_from_conf(cloud_provider, "cloud_provider")
        self._set_from_conf(cloud_region, "cloud_region")
        self._set_from_conf(country_2letter_iso_code, "country_2letter_iso_code")
        self._set_from_conf(country_iso_code, "country_iso_code")
        self._set_from_conf(region, "region")

        logger.info("offline tracker init")

        if self._region is not None:
            if not isinstance(self._region, str):
                raise TypeError(f"region must be a string, got {self._region!r}")
            self._region: str = self._region.lower()

        # Cloud emissions data (impact.csv) stores providers and regions in
        # lower case, and the lookups are exact matches.
        for name in ("cloud_provider", "cloud_region"):
            value = getattr(self, f"_{name}")
            if value is not None:
                if not isinstance(value, str):
                    raise TypeError(f"{name} must be a string, got {value!r}")
                setattr(self, f"_{name}", value.lower())

        if self._cloud_provider:
            if self._cloud_region is None:
                logger.error(
                    "Cloud Region must be provided " + " if cloud provider is set"
                )

        if self._country_2letter_iso_code:
            if not isinstance(self._country_2letter_iso_code, str):
                raise TypeError(
                    "country_2letter_iso_code must be a string, "
                    f"got {self._country_2letter_iso_code!r}"
                )
            self._country_2letter_iso_code: str = self._country_2letter_iso_code.upper()

        if self._country_iso_code is not None:
            if not isinstance(self._country_iso_code, str):
                raise TypeError(
                    "country_iso_code must be a string, "
                    f"got {self._country_iso_code!r}"
                )
            self._country_iso_code: str = self._country_iso_code.upper()

        super().__init__(*args, **kwargs)

    def _resolve_offline_country_name(self) -> None:
        if self._country_name is not None or not self._country_iso_code:
            return
        try:
            self._country_name = DataSource().get_global_energy_mix_data()[
                self._country_iso_code
            ]["country_name"]
        except KeyError as e:
            logger.error(
                "Does not support country" + f" with ISO code {self._country_iso_code} "
                f"Exception occurred {e}"
            )

    def _validate_offline_cloud_provider(self) -> None:
        if not self._cloud_provider:
            return
        df = DataSource().get_cloud_emissions_data()
        if (
            len(
                df.loc[
                    (df["provider"] == self._cloud_provider)
                    & (df["region"] == self._cloud_region)
                ]
            )
            == 0
        ):
            logger.error(
                "Cloud Provider/Region "
                f"{self._cloud_provider} {self._cloud_region} "
                "not found in cloud emissions data."
            )

    def _get_geo_metadata(self) -> GeoMetadata:
        from codecarbon.external.geography import GeoMetadata

        self._resolve_offline_country_name()
        return GeoMetadata(
            country_iso_code=self._country_iso_code,
            country_name=self._country_name,
            region=self._region,
            country_2letter_iso_code=self._country_2letter_iso_code,
        )

    def _get_cloud_metadata(self) -> CloudMetadata:
        from codecarbon.external.geography import CloudMetadata

        self._validate_offline_cloud_provider()
        if self._cloud is None:
            self._cloud = CloudMetadata(
                provider=self._cloud_provider, region=self._cloud_region
            )
        return self._cloud


class EmissionsTracker(BaseEmissionsTracker):
    """
    An online emissions tracker that auto infers geographical location,
    using the `geojs` API
    """

    def _get_geo_metadata(self) -> GeoMetadata:
        from codecarbon.external.geography import GeoMetadata

        return GeoMetadata.from_geo_js(self._data_source.geo_js_url)

    def _get_cloud_metadata(self) -> CloudMetadata:
        from codecarbon.external.geography import CloudMetadata

        if self._cloud is None:
            self._cloud = CloudMetadata.from_utils()
        return self._cloud


class TaskEmissionsTracker:
    """
    Track emissions for a specific task
    This is the context manager for tracking emissions for a specific task.
    For example:
    ```py
    with TaskEmissionsTracker(task_name="Grid search", tracker=tracker):
        grid = GridSearchCV(estimator=model, param_grid=param_grid)
    ```
    """

    def __init__(self, task_name, tracker: EmissionsTracker = None):
        self.is_default_tracker = False
        if tracker:
            self.tracker = tracker
        else:
            self.tracker = EmissionsTracker()
            self.is_default_tracker = True
        self.task_name = task_name

    def __enter__(self):
        self.tracker.start_task(self.task_name)
        return self

    def __exit__(self, exc_type, exc_value, tb) -> None:
        self.tracker.stop_task()
        if self.is_default_tracker:
            self.tracker.stop()


def track_emissions(
    fn: Callable = None,
    project_name: Optional[str] = _sentinel,
    measure_power_secs: Optional[int] = _sentinel,
    api_call_interval: int = _sentinel,
    api_endpoint: Optional[str] = _sentinel,
    api_key: Optional[str] = _sentinel,
    output_dir: Optional[str] = _sentinel,
    output_file: Optional[str] = _sentinel,
    output_methods: Optional[List[OutputMethod]] = _sentinel,
    save_to_file: Optional[bool] = _sentinel,
    save_to_api: Optional[bool] = _sentinel,
    save_to_logger: Optional[bool] = _sentinel,
    logging_logger: Optional[LoggerOutput] = _sentinel,
    save_to_prometheus: Optional[bool] = _sentinel,
    save_to_logfire: Optional[bool] = _sentinel,
    prometheus_url: Optional[str] = _sentinel,
    output_handlers: Optional[List[BaseOutput]] = _sentinel,
    gpu_ids: Optional[List] = _sentinel,
    emissions_endpoint: Optional[str] = _sentinel,
    experiment_id: Optional[str] = _sentinel,
    experiment_name: Optional[str] = _sentinel,
    electricitymaps_api_token: Optional[str] = _sentinel,
    co2_signal_api_token: Optional[
        str
    ] = _sentinel,  # Deprecated, use electricitymaps_api_token
    tracking_mode: Optional[str] = _sentinel,
    log_level: Optional[Union[int, str]] = _sentinel,
    on_csv_write: Optional[str] = _sentinel,
    live_output_file: Optional[str] = _sentinel,
    logger_preamble: Optional[str] = _sentinel,
    offline: Optional[bool] = _sentinel,
    country_iso_code: Optional[str] = _sentinel,
    region: Optional[str] = _sentinel,
    cloud_provider: Optional[str] = _sentinel,
    cloud_region: Optional[str] = _sentinel,
    country_2letter_iso_code: Optional[str] = _sentinel,
    force_cpu_power: Optional[int] = _sentinel,
    force_ram_power: Optional[int] = _sentinel,
    pue: Optional[float] = _sentinel,
    wue: Optional[float] = _sentinel,
    force_carbon_intensity_g_co2e_kwh: Optional[float] = _sentinel,
    force_mode_cpu_load: Optional[bool] = _sentinel,
    force_mode_constant: Optional[bool] = _sentinel,
    allow_multiple_runs: Optional[bool] = _sentinel,
    rapl_include_dram: Optional[bool] = _sentinel,
    rapl_prefer_psys: Optional[bool] = _sentinel,
    telemetry_level: Optional[str] = _sentinel,
    metadata: Optional[Union[dict, str]] = _sentinel,
    use_national_grid_eso_api: Optional[bool] = _sentinel,
):
    """
    Decorator that supports both `EmissionsTracker` and `OfflineEmissionsTracker`
    :param fn: Function to be decorated
    :param project_name: Project name for current experiment run,
                         default name is "codecarbon".
    :param measure_power_secs: Interval (in seconds) to measure hardware power usage,
                               defaults to 15.
    :param api_call_interval: Number of measurements between API calls (default: 8).
                              -1: call API only on flush() and at the end.
                              1: at every measure.
                              2: every 2 measures, and so on.
    :param api_endpoint: Optional URL of Code Carbon API endpoint for sending
                         emissions data.
    :param api_key: API key for Code Carbon API (mandatory!).
    :param output_dir: Directory path to which the experiment details are logged,
                       defaults to current directory.
    :param output_file: Name of output CSV file, defaults to `emissions.csv`
    :param output_methods: List of OutputMethod enum values. See BaseEmissionsTracker.
    :param save_to_file: [DEPRECATED] Use output_methods instead.
    :param save_to_api: [DEPRECATED] Use output_methods instead.
    :param save_to_logger: [DEPRECATED] Use output_methods instead.
    :param logging_logger: LoggerOutput object encapsulating a logging.logger
                        or a Google Cloud logger.
    :param save_to_prometheus: [DEPRECATED] Use output_methods instead.
    :param save_to_logfire: [DEPRECATED] Use output_methods instead.
    :param prometheus_url: url of the prometheus server, defaults to `localhost:9091`.
    :param output_handlers: List of output handlers to use.
    :param gpu_ids: User-specified known gpu ids to track.
                    Defaults to None, which means that all available gpus will be tracked.
                    It needs to be a list of integers or a comma-separated string.
                    Valid examples: [1, 3, 4] or "1,2".
    :param emissions_endpoint: Optional URL of http endpoint for sending emissions
                               data.
    :param experiment_id: Id of the experiment.
    :param experiment_name: Label of the experiment
    :param electricitymaps_api_token: API token for electricitymaps.com (formerly co2signal.com)
    :param co2_signal_api_token: [DEPRECATED] Use electricitymaps_api_token instead.
                                 Old parameter name for backward compatibility.
    :param tracking_mode: One of "machine", "process" or "container" (beta),
                          to measure the power consumption of the entire machine
                          or to try and isolate the tracked process.
                          "container" currently behaves like "machine".
                          Defaults to "machine".
    :param log_level: Global codecarbon log level. Accepts one of:
                      {"debug", "info", "warning", "error", "critical"}.
                      Defaults to "info".
    :param on_csv_write: When calling tracker.flush() manually: "update" to overwrite the
                         existing run_id row, or "append" to add a new row. Defaults to "append".
    :param live_output_file: Optional CSV filename for interval measurement export. See
                         EmissionsTracker. Defaults to None (disabled).
    :param logger_preamble: String to systematically include in the logger.
                            messages. Defaults to "".
    :param allow_multiple_runs: Allow multiple CodeCarbon instances on the same machine.
                                Defaults to True since v3 (was False in v2).
    :param offline: Run the tracker in offline mode, defaults to False.
    :param country_iso_code: 3-letter ISO code of the country where the experiment is
                             being run. Required if offline=True. See global_energy_mix.json.
    :param region: Optional Province/State/City where the infrastructure is hosted.
                   Supported for US States and Canada (e.g. California, New York).
    :param cloud_provider: The cloud provider specified for estimating emissions
                           intensity, defaults to None.
                           See https://github.com/mlco2/codecarbon/
                                            blob/master/codecarbon/data/cloud/impact.csv
                           for a list of cloud providers.
    :param cloud_region: The region of the cloud data center, defaults to None.
                         See https://github.com/mlco2/codecarbon/
                                            blob/master/codecarbon/data/cloud/impact.csv
                         for a list of cloud regions.
    :param country_2letter_iso_code: For use with the Electricity Maps emissions API.
                                     See http://api.electricitymap.org/v3/zones for
                                     a list of codes and their corresponding
                                     locations.
    :param force_cpu_power: Force the CPU max power consumption in watts. Use if you know
                            the TDP of your machine.
    :param force_ram_power: Force the RAM power consumption in watts. Estimate with
                            `sudo lshw -C memory -short | grep DIMM` for RAM slots,
                            then RAM power (W) = Number of RAM Slots × 5 Watts.
    :param pue: PUE (Power Usage Effectiveness) of the data center. It multiplies both
                the reported power and the reported energy, including forced values:
                with `force_cpu_power=100` and `pue=1.5` the CPU is reported at 150 W.
    :param wue: WUE (Water Usage Effectiveness) of the data center. Units of L/kWh:
                litres of water consumed per kilowatt-hour of electricity consumed.
    :param force_carbon_intensity_g_co2e_kwh: Override grid carbon intensity
                         in gCO2e/kWh for emissions calculations.
    :param force_mode_cpu_load: Force the addition of a CPU in MODE_CPU_LOAD.
    :param force_mode_constant: Estimate CPU power as a constant fraction of the CPU
                                TDP (or of `force_cpu_power`), skipping RAPL, Power
                                Gadget, powermetrics and CPU load tracking. Takes
                                precedence over `force_mode_cpu_load`. Defaults to False.
    :param rapl_include_dram: Include DRAM in the counter-based CPU measurements
                              (Linux RAPL and Windows EMI, default: False).
                              When True, measures CPU package + DRAM.
    :param rapl_prefer_psys: Prefer psys over package domains for RAPL on Linux
                             (default: False). When True, uses total platform power.
    :param telemetry_level: Telemetry tier (``disabled`` or ``minimal``).
    :param metadata: Free-form metadata bag to enrich outputs. Either a dict or a path
                     to a JSON file containing a dict. See `EmissionsTracker`.
    :param use_national_grid_eso_api: Opt-in: when True and the detected location
                             is Great Britain, fetch live carbon intensity from the
                             UK National Grid ESO Carbon Intensity API instead of
                             CodeCarbon's static country-average data. Defaults to
                             False.

    :return: The decorated function
    """

    def _decorate(fn: Callable):
        @wraps(fn)
        def wrapped_fn(*args, **kwargs):
            fn_result = None

            # Handle backward compatibility for co2_signal_api_token
            _electricitymaps_token = electricitymaps_api_token
            if co2_signal_api_token is not _sentinel:
                logger.warning(
                    "Parameter 'co2_signal_api_token' is deprecated and will be removed in a future version. "
                    "Please use 'electricitymaps_api_token' instead."
                )
                if electricitymaps_api_token is _sentinel:
                    _electricitymaps_token = co2_signal_api_token

            try:
                if offline and offline is not _sentinel:
                    if (country_iso_code is None or country_iso_code is _sentinel) and (
                        cloud_provider is None or cloud_provider is _sentinel
                    ):
                        raise ValueError(
                            "Needs ISO Code of the Country for Offline mode"
                        )
                    tracker = OfflineEmissionsTracker(
                        project_name=project_name,
                        measure_power_secs=measure_power_secs,
                        output_dir=output_dir,
                        output_file=output_file,
                        output_methods=output_methods,
                        save_to_file=save_to_file,
                        save_to_logger=save_to_logger,
                        logging_logger=logging_logger,
                        save_to_prometheus=save_to_prometheus,
                        save_to_logfire=save_to_logfire,
                        prometheus_url=prometheus_url,
                        output_handlers=output_handlers,
                        gpu_ids=gpu_ids,
                        electricitymaps_api_token=_electricitymaps_token,
                        tracking_mode=tracking_mode,
                        log_level=log_level,
                        on_csv_write=on_csv_write,
                        live_output_file=live_output_file,
                        logger_preamble=logger_preamble,
                        country_iso_code=country_iso_code,
                        region=region,
                        cloud_provider=cloud_provider,
                        cloud_region=cloud_region,
                        country_2letter_iso_code=country_2letter_iso_code,
                        force_cpu_power=force_cpu_power,
                        force_ram_power=force_ram_power,
                        pue=pue,
                        wue=wue,
                        force_carbon_intensity_g_co2e_kwh=force_carbon_intensity_g_co2e_kwh,
                        force_mode_cpu_load=force_mode_cpu_load,
                        force_mode_constant=force_mode_constant,
                        allow_multiple_runs=allow_multiple_runs,
                        rapl_include_dram=rapl_include_dram,
                        rapl_prefer_psys=rapl_prefer_psys,
                        telemetry_level=telemetry_level,
                        metadata=metadata,
                        use_national_grid_eso_api=use_national_grid_eso_api,
                    )
                else:
                    tracker = EmissionsTracker(
                        project_name=project_name,
                        measure_power_secs=measure_power_secs,
                        api_call_interval=api_call_interval,
                        api_endpoint=api_endpoint,
                        api_key=api_key,
                        output_dir=output_dir,
                        output_file=output_file,
                        output_methods=output_methods,
                        save_to_file=save_to_file,
                        save_to_api=save_to_api,
                        save_to_logger=save_to_logger,
                        logging_logger=logging_logger,
                        save_to_prometheus=save_to_prometheus,
                        save_to_logfire=save_to_logfire,
                        prometheus_url=prometheus_url,
                        output_handlers=output_handlers,
                        gpu_ids=gpu_ids,
                        emissions_endpoint=emissions_endpoint,
                        experiment_id=experiment_id,
                        experiment_name=experiment_name,
                        electricitymaps_api_token=_electricitymaps_token,
                        tracking_mode=tracking_mode,
                        log_level=log_level,
                        on_csv_write=on_csv_write,
                        live_output_file=live_output_file,
                        logger_preamble=logger_preamble,
                        force_cpu_power=force_cpu_power,
                        force_ram_power=force_ram_power,
                        pue=pue,
                        wue=wue,
                        force_carbon_intensity_g_co2e_kwh=force_carbon_intensity_g_co2e_kwh,
                        force_mode_cpu_load=force_mode_cpu_load,
                        force_mode_constant=force_mode_constant,
                        allow_multiple_runs=allow_multiple_runs,
                        rapl_include_dram=rapl_include_dram,
                        rapl_prefer_psys=rapl_prefer_psys,
                        telemetry_level=telemetry_level,
                        metadata=metadata,
                        use_national_grid_eso_api=use_national_grid_eso_api,
                    )
            except Exception:
                logger.error(
                    "Tracker not initialized, running the function untracked. "
                    "Please check the logs.",
                    exc_info=True,
                )
                tracker = None
            # Called outside the except block so the construction error is not
            # chained to exceptions raised by fn.
            if tracker is None:
                return fn(*args, **kwargs)
            tracker.start()
            try:
                fn_result = fn(*args, **kwargs)
            finally:
                logger.info(
                    "\nGraceful stopping: collecting and writing information.\n"
                    + "Please wait a few seconds..."
                )
                tracker.stop()
                logger.info("Done!\n")
            return fn_result

        return wrapped_fn

    if fn:
        return _decorate(fn)
    return _decorate


def track_task_emissions(
    fn: Callable = None, tracker: BaseEmissionsTracker = None, task_name: str = ""
):
    """
    Decorator to track emissions specific to a task. With a tracker as input, it will add task emissions to global emissions.
    :param tracker: global tracker used in the current execution. If none is provided, instanciates an emission
    tracker which will read default parameter from config to enable tracking
    :param task_name: Task to be tracked. If none is provided, an id will be used.
    :return: The decorated function
    """

    if not tracker:
        is_tracker_default = True
        tracker = EmissionsTracker()
    else:
        is_tracker_default = False

    def _decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(fn)
        def wrapped_fn(*args, **kwargs):
            fn_result = None
            tracker.start_task(task_name=task_name)
            try:
                fn_result = fn(*args, **kwargs)
            finally:
                logger.info(
                    "\nGraceful stopping task measurement: collecting and writing information.\n"
                    + "Please Allow for a few seconds..."
                )
                tracker.stop_task()
                if is_tracker_default:
                    tracker.stop()
                logger.info("Done!\n")
            return fn_result

        return wrapped_fn

    if fn:
        return _decorate(fn)
    return _decorate
