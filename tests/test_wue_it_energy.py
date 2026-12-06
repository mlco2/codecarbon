"""WUE is defined per kWh of IT equipment energy, so water must not be scaled by PUE."""

import time
import unittest
from unittest.mock import MagicMock

from codecarbon.core.units import Energy, Power, Water
from codecarbon.emissions_tracker import EmissionsTracker


def _measure_once(pue: float, wue: float, it_kwh: float):
    tracker = EmissionsTracker.__new__(EmissionsTracker)
    hardware = MagicMock()
    hardware.measure_power_and_energy.return_value = (
        Power.from_watts(100),
        Energy.from_energy(kWh=it_kwh),
    )
    tracker._hardware = [hardware]
    tracker._last_measured_time = time.perf_counter()
    tracker._pue = pue
    tracker._wue = wue
    tracker._total_energy = Energy.from_energy(kWh=0)
    tracker._total_water = Water.from_litres(litres=0)
    tracker._power_measurement_count = 0
    tracker._do_measurements()
    return tracker


class TestWueUsesItEnergy(unittest.TestCase):
    def test_water_uses_it_energy_not_facility_energy(self):
        tracker = _measure_once(pue=1.5, wue=0.5, it_kwh=2.0)
        # Facility energy still includes PUE.
        self.assertAlmostEqual(tracker._total_energy.kWh, 3.0)
        # Water = WUE x IT energy = 0.5 x 2.0, not 0.5 x 3.0.
        self.assertAlmostEqual(tracker._total_water.litres, 1.0)

    def test_pue_of_one_is_unchanged(self):
        tracker = _measure_once(pue=1.0, wue=0.5, it_kwh=2.0)
        self.assertAlmostEqual(tracker._total_water.litres, 1.0)


if __name__ == "__main__":
    unittest.main()
