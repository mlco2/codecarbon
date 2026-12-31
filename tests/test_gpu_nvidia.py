# -*- coding: utf-8 -*-

# Copyright (C) 2020 [COMET-ML]
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of this
# software and associated documentation files (the "Software"), to deal in the Software
# without restriction, including without limitation the rights to use, copy, modify,
# merge, publish, distribute, sublicense, and/or sell copies of the Software, and to
# permit persons to whom the Software is furnished to do so, subject to the following
# conditions:
#
# The above copyright notice and this permission notice shall be included in all copies or
# substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
# INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR
# PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
# LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT
# OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
# OTHER DEALINGS IN THE SOFTWARE.

import os.path
import sys
from copy import copy, deepcopy
from unittest import TestCase, mock

import pynvml as real_pynvml
import pytest

tc = TestCase()


# Modules re-imported against the fake pynvml for each test.
FAKE_BOUND_MODULES = (
    "pynvml",
    "codecarbon.core.gpu",
    "codecarbon.core.gpu_amd",
    "codecarbon.core.gpu_nvidia",
    "codecarbon.core.gpu_device",
    "codecarbon.external.hardware",
)


class IsolatedGPUModules:
    """
    Import the GPU modules against the fake pynvml, then restore the real ones.

    Leaving the re-imported modules behind makes later test files see other
    GPU/CPU classes than the ones codecarbon.emissions_tracker holds, which
    breaks isinstance checks and mock.patch targets there.
    """

    def _isolate_gpu_modules(self):
        self.old_sys_path = copy(sys.path)
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "fake_modules"))
        self.old_module_names = set(sys.modules)
        self.old_modules = {
            name: sys.modules.pop(name)
            for name in FAKE_BOUND_MODULES
            if name in sys.modules
        }
        self.old_parent_attrs = {}
        for name in FAKE_BOUND_MODULES:
            parent, _, attr = name.rpartition(".")
            if parent in sys.modules and hasattr(sys.modules[parent], attr):
                self.old_parent_attrs[name] = getattr(sys.modules[parent], attr)
                delattr(sys.modules[parent], attr)

    def _restore_gpu_modules(self):
        sys.path = self.old_sys_path
        for name in set(sys.modules) - self.old_module_names:
            if name.startswith("codecarbon") or name in FAKE_BOUND_MODULES:
                del sys.modules[name]
        for name in FAKE_BOUND_MODULES:
            sys.modules.pop(name, None)
            parent, _, attr = name.rpartition(".")
            if parent in sys.modules and hasattr(sys.modules[parent], attr):
                delattr(sys.modules[parent], attr)
        sys.modules.update(self.old_modules)
        for name, module in self.old_parent_attrs.items():
            parent, _, attr = name.rpartition(".")
            setattr(sys.modules[parent], attr, module)


class FakeGPUEnv(IsolatedGPUModules):
    def setup_method(self):
        self._isolate_gpu_modules()

        # Setup the state, strings are returned as bytes
        self.DETAILS = {
            "handle_0": {
                "name": b"GeForce GTX 1080",
                "uuid": b"uuid-1",
                "memory": real_pynvml.c_nvmlMemory_t(1024, 100, 924),
                "temperature": 75,
                "power_usage": 26000,
                "total_energy_consumption": 1000,
                "power_limit": 149000,
                "utilization_rate": real_pynvml.c_nvmlUtilization_t(96, 0),
                "compute_mode": 0,
                "compute_processes": [
                    real_pynvml.c_nvmlProcessInfo_t(16, 1024 * 1024),
                    real_pynvml.c_nvmlProcessInfo_t(32, 2 * 1024 * 1024),
                ],
                "graphics_processes": [],
            },
            "handle_1": {
                "name": b"GeForce GTX 1080",
                "uuid": b"uuid-2",
                "memory": real_pynvml.c_nvmlMemory_t(1024, 200, 824),
                "temperature": 79,
                "power_usage": 29000,
                "total_energy_consumption": 800,
                "power_limit": 149000,
                "utilization_rate": real_pynvml.c_nvmlUtilization_t(0, 100),
                "compute_mode": 2,
                "compute_processes": [],
                "graphics_processes": [
                    real_pynvml.c_nvmlProcessInfo_t(8, 1024 * 1024 * 1024),
                    real_pynvml.c_nvmlProcessInfo_t(64, 2 * 1024 * 1024 * 1024),
                ],
            },
        }
        self.expected = [
            {
                "name": "GeForce GTX 1080",
                "uuid": "uuid-1",
                "gpu_index": 0,
                "total_memory": 1024,
                "free_memory": 100,
                "used_memory": 924,
                "temperature": 75,
                "power_usage": 26,
                "power_limit": 149,
                "total_energy_consumption": 1000,
                "gpu_utilization": 96,
                "compute_mode": 0,
                "compute_processes": [
                    {"pid": 16, "used_memory": 1024 * 1024},
                    {"pid": 32, "used_memory": 2 * 1024 * 1024},
                ],
                "graphics_processes": [],
            },
            {
                "name": "GeForce GTX 1080",
                "uuid": "uuid-2",
                "gpu_index": 1,
                "total_memory": 1024,
                "free_memory": 200,
                "used_memory": 824,
                "temperature": 79,
                "power_usage": 29,
                "power_limit": 149,
                "total_energy_consumption": 800,
                "gpu_utilization": 0,
                "compute_mode": 2,
                "compute_processes": [],
                "graphics_processes": [
                    {"pid": 8, "used_memory": 1024 * 1024 * 1024},
                    {"pid": 64, "used_memory": 2 * 1024 * 1024 * 1024},
                ],
            },
        ]
        import pynvml

        pynvml.DETAILS = self.DETAILS
        pynvml.INIT_MOCK.reset_mock()

    def teardown_method(self):
        self._restore_gpu_modules()


class TestGpu(FakeGPUEnv):
    def test_is_gpu_details_available(self):
        from codecarbon.core.gpu import is_gpu_details_available

        assert is_gpu_details_available() is True

    def test_static_gpu_info(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()
        expected = [
            {
                "name": "GeForce GTX 1080",
                "uuid": "uuid-1",
                "total_memory": 1024,
                "power_limit": 149,
                "gpu_index": 0,
            },
            {
                "name": "GeForce GTX 1080",
                "uuid": "uuid-2",
                "total_memory": 1024,
                "power_limit": 149,
                "gpu_index": 1,
            },
        ]

        assert alldevices.get_gpu_static_info() == expected

    def test_gpu_details(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()

        assert alldevices.get_gpu_details() == self.expected

    def test_gpu_utilization_list(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()
        result = alldevices.get_gpu_utilization_list()

        assert len(result) == 2
        assert result[0] == {"gpu_index": 0, "gpu_utilization": 96}
        assert result[1] == {"gpu_index": 1, "gpu_utilization": 0}

    def test_gpu_utilization_lightweight(self):
        from codecarbon.core.gpu_device import GPUDevice
        from codecarbon.core.gpu_nvidia import NvidiaGPUDevice

        device: GPUDevice = NvidiaGPUDevice(handle="handle_0", gpu_index=0)
        result = device.get_gpu_utilization_lightweight()

        assert result == {"gpu_index": 0, "gpu_utilization": 96}

    def test_gpu_utilization_list_empty_on_exception(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices

        def raise_exception(handle):
            raise pynvml.NVMLError("Simulated NVML error")

        original = pynvml.nvmlDeviceGetUtilizationRates
        try:
            pynvml.nvmlDeviceGetUtilizationRates = raise_exception
            alldevices = AllGPUDevices()
            assert alldevices.get_gpu_utilization_list() == []
        finally:
            pynvml.nvmlDeviceGetUtilizationRates = original

    def test_gpu_no_power_limit(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices

        def raiseException(handle):
            raise Exception("Some bad exception")

        original_limit = pynvml.nvmlDeviceGetEnforcedPowerLimit
        try:
            pynvml.nvmlDeviceGetEnforcedPowerLimit = raiseException
            alldevices = AllGPUDevices()

            expected_power_limit = deepcopy(self.expected)
            expected_power_limit[0]["power_limit"] = None
            expected_power_limit[1]["power_limit"] = None

            assert alldevices.get_gpu_details() == expected_power_limit
        finally:
            pynvml.nvmlDeviceGetEnforcedPowerLimit = original_limit

    def test_gpu_not_ready(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices

        def raise_exception(handle):
            raise pynvml.NVMLError("System is not in ready state")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()

            expected = deepcopy(self.expected)
            expected[0]["total_energy_consumption"] = None
            expected[1]["total_energy_consumption"] = None

            assert alldevices.get_gpu_details() == expected
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_without_energy_counter_falls_back_to_power(self):
        """
        GPUs without a total energy consumption counter must integrate their
        instantaneous power usage instead of reporting a zero delta.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()

            devices_info = alldevices.get_delta(Time.from_seconds(3600))

            # power_usage in the fake module is in milliwatts: 26000 and 29000
            assert devices_info[0]["power_usage"].W == pytest.approx(26)
            assert devices_info[1]["power_usage"].W == pytest.approx(29)
            assert devices_info[0]["delta_energy_consumption"].kWh == pytest.approx(
                0.026
            )
            assert devices_info[1]["delta_energy_consumption"].kWh == pytest.approx(
                0.029
            )
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_energy_counter_recovery_does_not_double_count(self):
        """
        A device whose counter is intermittently unavailable must not report the
        fallback window a second time when the counter comes back.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()  # baseline read: 1000 mJ

            def raise_exception(handle):
                raise pynvml.NVMLError("Not Supported")

            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            fallback = alldevices.get_delta(Time.from_seconds(3600))
            assert fallback[0]["delta_energy_consumption"].kWh == pytest.approx(0.026)

            # Counter comes back, having advanced by the 0.026 kWh we just
            # reported and nothing more: that energy was already reported by
            # the fallback, so the recovered interval adds nothing.
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            self.DETAILS["handle_0"]["total_energy_consumption"] = 1000 + 93_600_000
            self.DETAILS["handle_0"]["power_usage"] = 10000

            recovered = alldevices.get_delta(Time.from_seconds(3600))
            assert recovered[0]["delta_energy_consumption"].kWh == pytest.approx(
                0.0, abs=1e-6
            )

            # Subsequent samples use the counter again, from the new baseline.
            self.DETAILS["handle_0"]["total_energy_consumption"] = (
                1000 + 93_600_000 + 36_000_000
            )
            after = alldevices.get_delta(Time.from_seconds(3600))
            assert after[0]["delta_energy_consumption"].kWh == pytest.approx(0.010)
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_counter_recovery_corrects_fallback_over_estimate(self):
        """
        When the fallback reported more than the counter measured over the
        outage, the excess is deducted from the following intervals.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()  # baseline read: 1000 mJ
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            fallback = alldevices.get_delta(Time.from_seconds(3600))
            assert fallback[0]["delta_energy_consumption"].kWh == pytest.approx(0.026)

            # Only 0.016 kWh were really consumed: 0.010 kWh over-reported.
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            self.DETAILS["handle_0"]["total_energy_consumption"] = 1000 + 57_600_000
            recovered = alldevices.get_delta(Time.from_seconds(3600))
            assert recovered[0]["delta_energy_consumption"].kWh == 0

            # 0.030 kWh consumed next, minus the 0.010 kWh already reported.
            self.DETAILS["handle_0"]["total_energy_consumption"] = (
                1000 + 57_600_000 + 108_000_000
            )
            after = alldevices.get_delta(Time.from_seconds(3600))
            assert after[0]["delta_energy_consumption"].kWh == pytest.approx(
                0.020, rel=1e-5
            )
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_counter_recovery_uses_counter_for_the_recovered_interval(self):
        """
        After a single missed counter read, the next interval must use the
        counter again rather than a power sample.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()  # baseline read: 1000 mJ

            def raise_exception(handle):
                raise pynvml.NVMLError("Not Supported")

            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            fallback = alldevices.get_delta(Time.from_seconds(3600))
            assert fallback[0]["delta_energy_consumption"].kWh == pytest.approx(0.026)

            # Over both hours the counter advanced by 0.026 + 0.050 kWh while
            # the power reading still says 26 W.
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            self.DETAILS["handle_0"]["total_energy_consumption"] = (
                1000 + 93_600_000 + 180_000_000
            )
            recovered = alldevices.get_delta(Time.from_seconds(3600))
            assert recovered[0]["delta_energy_consumption"].kWh == pytest.approx(
                0.050, rel=1e-5
            )
            # Power is averaged over both hours covered by the counter delta.
            assert recovered[0]["power_usage"].W == pytest.approx(38, rel=1e-5)
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_counter_recovery_does_not_spike_power(self):
        """
        When the counter comes back after a long outage, the power must be
        averaged over the outage instead of the last short interval.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        original_power = pynvml.nvmlDeviceGetPowerUsage
        try:
            alldevices = AllGPUDevices()  # baseline read: 1000 mJ
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            pynvml.nvmlDeviceGetPowerUsage = raise_exception
            for _ in range(40):
                alldevices.get_delta(Time.from_seconds(15))

            # 200 W drawn over the 600 s outage and the 15 s recovered interval.
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            pynvml.nvmlDeviceGetPowerUsage = original_power
            self.DETAILS["handle_0"]["total_energy_consumption"] = 1000 + 200 * 615_000
            recovered = alldevices.get_delta(Time.from_seconds(15))
            assert recovered[0]["power_usage"].W == pytest.approx(200, rel=1e-5)
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            pynvml.nvmlDeviceGetPowerUsage = original_power

    def test_gpu_fallback_averages_sampled_power(self):
        """
        Power samples taken by the 1s monitoring loop are averaged over the
        interval instead of using a single reading at its end.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()

            for milli_watts in (300000, 300000, 300000, 100000):
                self.DETAILS["handle_0"]["power_usage"] = milli_watts
                alldevices.sample_power()
            self.DETAILS["handle_0"]["power_usage"] = 50000

            devices_info = alldevices.get_delta(Time.from_seconds(3600))
            assert devices_info[0]["power_usage"].W == pytest.approx(250)
            assert devices_info[0]["delta_energy_consumption"].kWh == pytest.approx(
                0.250
            )

            # Samples are consumed: the next interval starts afresh.
            devices_info = alldevices.get_delta(Time.from_seconds(3600))
            assert devices_info[0]["power_usage"].W == pytest.approx(50)
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_with_counter_does_not_sample_power(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()
        alldevices.sample_power()
        assert alldevices.devices[0]._power_samples == []

    def test_gpu_sample_taken_during_counter_recovery_is_dropped(self):
        """
        A power sample read by the monitoring thread while the counter comes
        back must not leak into a later fallback interval.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices.get_delta(Time.from_seconds(15))
            device = alldevices.devices[0]

            def recover_while_reading_power():
                pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
                device.delta(Time.from_seconds(15))
                return 999.0

            with mock.patch.object(
                device, "_read_power_watts", side_effect=recover_while_reading_power
            ):
                device.sample_power()
            assert device._power_samples == []
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_sample_power_only_reads_tracked_gpus(self):
        import pynvml

        from codecarbon.external.hardware import GPU

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            gpu = GPU.from_utils(gpu_ids=[1])
            gpu.monitor_power()
            assert gpu.devices.devices[0]._power_samples == []
            assert len(gpu.devices.devices[1]._power_samples) == 1
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_sample_power_failure_does_not_raise(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()
        with mock.patch.object(
            alldevices.devices[0], "sample_power", side_effect=RuntimeError
        ):
            alldevices.sample_power()

    def test_gpu_counter_appearing_after_start_sets_a_baseline(self):
        """
        A counter that was unavailable at start has no baseline: its first
        reading must not be billed as energy, power is used for that interval.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

            self.DETAILS["handle_0"]["total_energy_consumption"] = 500_000_000
            first = alldevices.get_delta(Time.from_seconds(3600))
            assert first[0]["delta_energy_consumption"].kWh == pytest.approx(0.026)

            # The counter is used from the baseline set by the first reading.
            self.DETAILS["handle_0"]["total_energy_consumption"] = (
                500_000_000 + 36_000_000
            )
            after = alldevices.get_delta(Time.from_seconds(3600))
            assert after[0]["delta_energy_consumption"].kWh == pytest.approx(0.010)
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_counter_going_backwards_falls_back_to_power(self):
        """
        A counter reset (e.g. driver reload) must not produce negative energy.
        """
        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        self.DETAILS["handle_0"]["total_energy_consumption"] = 500_000_000
        alldevices = AllGPUDevices()

        self.DETAILS["handle_0"]["total_energy_consumption"] = 1000
        reset = alldevices.get_delta(Time.from_seconds(3600))
        assert reset[0]["delta_energy_consumption"].kWh == pytest.approx(0.026)
        assert reset[0]["power_usage"].W == pytest.approx(26)

        # The counter is used again from the new baseline.
        self.DETAILS["handle_0"]["total_energy_consumption"] = 1000 + 36_000_000
        after = alldevices.get_delta(Time.from_seconds(3600))
        assert after[0]["delta_energy_consumption"].kWh == pytest.approx(0.010)

    def test_gpu_counter_failure_warning_gives_the_cause(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Insufficient Permissions")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            with mock.patch("codecarbon.core.gpu_device.logger.warning") as warning:
                alldevices.get_delta(Time.from_seconds(15))
            messages = [call.args[0] for call in warning.call_args_list]
            assert any(
                "counter of GPU 0" in m and "Insufficient Permissions" in m
                for m in messages
            )
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_power_failure_warns_once(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        original_power = pynvml.nvmlDeviceGetPowerUsage
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetPowerUsage = raise_exception

            with mock.patch("codecarbon.core.gpu_device.logger.warning") as warning:
                for _ in range(3):
                    alldevices.sample_power()
                    alldevices.get_delta(Time.from_seconds(15))
            messages = [call.args[0] for call in warning.call_args_list]
            power_warnings = [m for m in messages if "power usage of GPU 0" in m]
            assert len(power_warnings) == 1
            assert alldevices.devices[0]._power_samples == []
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            pynvml.nvmlDeviceGetPowerUsage = original_power

    def test_gpu_reporting_zero_power_without_counter_warns(self):
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            self.DETAILS["handle_0"]["power_usage"] = 0
            alldevices = AllGPUDevices()

            with mock.patch("codecarbon.core.gpu_device.logger.warning") as warning:
                alldevices.get_delta(Time.from_seconds(15))
                alldevices.get_delta(Time.from_seconds(15))
            messages = [call.args[0] for call in warning.call_args_list]
            assert len([m for m in messages if "GPU 0 reports 0 W" in m]) == 1
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_without_power_usage_reports_zero_instead_of_raising(self):
        """
        When neither the energy counter nor the power reading is available, the
        device must report 0 W rather than propagate the NVML error.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        original_power = pynvml.nvmlDeviceGetPowerUsage
        try:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetPowerUsage = raise_exception

            devices_info = alldevices.get_delta(Time.from_seconds(3600))

            assert devices_info[0]["power_usage"].W == 0
            assert devices_info[0]["delta_energy_consumption"].kWh == 0
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy
            pynvml.nvmlDeviceGetPowerUsage = original_power

    def test_start_rebaselines_the_energy_counter(self):
        """
        Restarting a measurement must not bill the energy consumed before the
        restart to the next delta.
        """
        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        alldevices = AllGPUDevices()  # baseline read: 1000 mJ

        # Energy burnt outside of any measurement window.
        self.DETAILS["handle_0"]["total_energy_consumption"] = 1000 + 93_600_000
        alldevices.start()

        self.DETAILS["handle_0"]["total_energy_consumption"] = (
            1000 + 93_600_000 + 36_000_000
        )
        devices_info = alldevices.get_delta(Time.from_seconds(3600))

        assert devices_info[0]["delta_energy_consumption"].kWh == pytest.approx(0.010)

    def test_start_with_transient_counter_failure_samples_power(self):
        """
        A counter read failing during start() switches to the power fallback
        right away, and is not reported as a device without counter.
        """
        import pynvml

        from codecarbon.core.gpu import AllGPUDevices
        from codecarbon.core.units import Time

        def raise_exception(handle):
            raise pynvml.NVMLError("Not Supported")

        original_energy = pynvml.nvmlDeviceGetTotalEnergyConsumption
        try:
            alldevices = AllGPUDevices()
            pynvml.nvmlDeviceGetTotalEnergyConsumption = raise_exception
            with mock.patch("codecarbon.core.gpu_device.logger.warning") as warning:
                alldevices.start()
                self.DETAILS["handle_0"]["power_usage"] = 100000
                alldevices.sample_power()
                devices_info = alldevices.get_delta(Time.from_seconds(3600))

            assert devices_info[0]["power_usage"].W == pytest.approx(100)
            messages = [call.args[0] for call in warning.call_args_list]
            assert not [m for m in messages if "does not provide" in m]
            assert len([m for m in messages if "counter of GPU 0" in m]) == 1
        finally:
            pynvml.nvmlDeviceGetTotalEnergyConsumption = original_energy

    def test_gpu_metadata_total_power(self):
        """
        Get the total power of all GPUs
        """
        # Prepare
        from codecarbon.core.units import Energy, Power, Time
        from codecarbon.external.hardware import GPU

        energy_consumption = {
            "handle_0": [100_701, 180_001, 190_001],
            "handle_1": [149_702, 180_002, 200_002],
        }

        def mock_nvmlDeviceGetTotalEnergyConsumption(handle):
            return energy_consumption[handle].pop(0)

        gpu1_energy2 = Energy.from_millijoules(energy_consumption["handle_0"][1])
        gpu1_energy3 = Energy.from_millijoules(energy_consumption["handle_0"][2])
        gpu2_energy2 = Energy.from_millijoules(energy_consumption["handle_1"][1])
        gpu2_energy3 = Energy.from_millijoules(energy_consumption["handle_1"][2])

        gpu2_power2 = Power.from_energies_and_delay(gpu1_energy2, gpu1_energy3, Time(5))
        gpu1_power2 = Power.from_energies_and_delay(gpu2_energy2, gpu2_energy3, Time(5))
        expected_power = gpu1_power2 + gpu2_power2

        with mock.patch(
            "pynvml.nvmlDeviceGetTotalEnergyConsumption",
            side_effect=mock_nvmlDeviceGetTotalEnergyConsumption,
        ):
            gpu = GPU.from_utils()
            gpu.measure_power_and_energy(5)

        assert expected_power.kW == gpu.total_power().kW

    def test_gpu_metadata_one_gpu_power(self):
        """
        Get the power of just one GPU even if there are more than 1
        """
        # Prepare
        from codecarbon.core.units import Energy, Power, Time
        from codecarbon.external.hardware import GPU

        energy_consumption_mock = {
            "handle_0": [100_701, 180_001, 190_001],
            "handle_1": [149_702, 180_002, 200_002],
        }
        energy_consumption = deepcopy(energy_consumption_mock)

        def mock_nvmlDeviceGetTotalEnergyConsumption(handle):
            return energy_consumption_mock[handle].pop(0)

        with mock.patch(
            "pynvml.nvmlDeviceGetTotalEnergyConsumption",
            side_effect=mock_nvmlDeviceGetTotalEnergyConsumption,
        ):
            gpu = GPU.from_utils()
            gpu.measure_power_and_energy(5, gpu_ids=[1])
        print(energy_consumption)
        gpu2_energy1 = Energy.from_millijoules(energy_consumption["handle_1"][1])
        gpu2_energy2 = Energy.from_millijoules(energy_consumption["handle_1"][2])
        gpu2_power = Power.from_energies_and_delay(gpu2_energy1, gpu2_energy2, Time(5))
        expected_power = gpu2_power

        assert expected_power.kW == gpu.total_power().kW

    @mock.patch.dict(
        os.environ,
        {
            "CUDA_VISIBLE_DEVICES": "1",
        },
    )
    def test_gpu_metadata_one_gpu_power_CUDA_VISIBLE_DEVICES(self):
        """
        Get the power of just one GPU even if there are more than 1
        """
        # Prepare
        # (Note: This imports should be inside the test, not on top of the file, otherwise the mock does not work)
        from codecarbon.core.units import Energy, Power, Time
        from codecarbon.external.hardware import GPU

        energy_consumption_mock = {
            "handle_0": [100_000, 100_001, 100_002],
            "handle_1": [149_702, 180_002, 200_002],
        }
        energy_consumption = deepcopy(energy_consumption_mock)

        def mock_nvmlDeviceGetTotalEnergyConsumption(handle):
            # print("mock_nvmlDeviceGetTotalEnergyConsumption", handle, energy_consumption_mock[handle])
            return energy_consumption_mock[handle].pop(0)

        # Call
        with mock.patch(
            "pynvml.nvmlDeviceGetTotalEnergyConsumption",
            side_effect=mock_nvmlDeviceGetTotalEnergyConsumption,  # Mock the energy consumption
        ):
            gpu = GPU.from_utils(gpu_ids=[int(os.environ["CUDA_VISIBLE_DEVICES"])])
            # Despite the fact that there are 2 GPUs, only one is being used
            assert gpu.gpu_ids == [1]
            gpu.measure_power_and_energy(5)

        # Assert
        # ((200_002 - 180_002) * 10 ** (-3)) * 2.77778e-7 * 3_600 /5 = 0.0040000031999999994 kW
        gpu2_energy1 = Energy.from_millijoules(energy_consumption["handle_1"][1])
        gpu2_energy2 = Energy.from_millijoules(energy_consumption["handle_1"][2])
        gpu2_power = Power.from_energies_and_delay(gpu2_energy1, gpu2_energy2, Time(5))
        expected_power = gpu2_power
        tc.assertAlmostEqual(expected_power.kW, gpu.total_power().kW)

    def test_get_gpu_ids(self):
        """
        Check parsing of gpu_ids in various forms.
        """
        # Prepare
        from codecarbon.external.hardware import GPU

        for test_ids, expected_ids in [
            ([0, 1], [0, 1]),
            ([0, 1, 2], [0, 1]),
            ([2], []),
            (["0", "1"], [0, 1]),
            # Only two GPUS in the system, so ignore the third (index 2)
            (["0", "1", "2"], [0, 1]),
            (["2"], []),
            # Check UUID-to-index mapping
            (["uuid-1"], [0]),
            (["uuid-1", "uuid-2"], [0, 1]),
            (["uuid-3"], []),
            # Check UUID-to-index mapping when we need to strip the prefix
            (["MIG-uuid-1"], [0]),
            (["MIG-uuid-3"], []),
        ]:
            gpu = GPU(test_ids)
            result = gpu._get_gpu_ids()
            assert result == expected_ids

    def test_get_gpu_ids_nvidia_uuid(self):
        """
        NVML reports UUIDs as "GPU-<uuid>", which is also how CUDA_VISIBLE_DEVICES
        names a GPU: only a leading "MIG-" is stripped, not the "G" of "GPU-".
        """
        from codecarbon.external.hardware import GPU

        self.DETAILS["handle_0"]["uuid"] = b"GPU-4e817856-1fb8-192a-7ab7-0e0e4476c184"
        self.DETAILS["handle_1"]["uuid"] = b"GPU-a9f2c3d1-0b7e-4c55-9e21-6d3f8b1a2c47"

        for test_ids, expected_ids in [
            (["GPU-4e817856-1fb8-192a-7ab7-0e0e4476c184"], [0]),
            (["GPU-a9f2c3d1"], [1]),
        ]:
            gpu = GPU(test_ids)
            assert gpu._get_gpu_ids() == expected_ids


class TestGpuNotAvailable(IsolatedGPUModules):
    def setup_method(self):
        self._isolate_gpu_modules()
        import pynvml

        pynvml.INIT_MOCK.side_effect = pynvml.NVMLError("NVML Shared Library Not Found")

    def teardown_method(self):
        import pynvml

        pynvml.INIT_MOCK.reset_mock()
        self._restore_gpu_modules()

    def test_is_gpu_details_not_available(self):
        from codecarbon.core.gpu import is_gpu_details_available

        assert is_gpu_details_available() is False

    def test_gpu_details_not_available(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()

        assert alldevices.get_gpu_details() == []

    def test_static_gpu_info_not_available(self):
        from codecarbon.core.gpu import AllGPUDevices

        alldevices = AllGPUDevices()

        assert alldevices.get_gpu_static_info() == []
