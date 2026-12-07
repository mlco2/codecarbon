"""
Deprecated location, kept so existing imports keep working.

Use ``codecarbon.core.carbon_intensity.ElectricityMapsProvider`` instead.

The functions below read this module's constants on every call, so code that
patches ``ELECTRICITYMAPS_CACHE_TTL`` and the like here keeps working.
"""

import requests  # noqa: F401  (callers patch ``electricitymaps_api.requests``)

from codecarbon.core.carbon_intensity.electricitymaps import (  # noqa: F401
    ELECTRICITYMAPS_API_TIMEOUT,
    ELECTRICITYMAPS_CACHE_TTL,
    ELECTRICITYMAPS_COOLDOWN,
    ELECTRICITYMAPS_MAX_COOLDOWN,
    URL,
    ElectricityMapsAPICooldownError,
    ElectricityMapsAPIError,
    ElectricityMapsProvider,
)
from codecarbon.core.units import Energy
from codecarbon.external.geography import GeoMetadata


def _provider(electricitymaps_api_token: str) -> ElectricityMapsProvider:
    provider = ElectricityMapsProvider(electricitymaps_api_token)
    provider.cache_ttl = ELECTRICITYMAPS_CACHE_TTL
    provider.cooldown = ELECTRICITYMAPS_COOLDOWN
    provider.max_cooldown = ELECTRICITYMAPS_MAX_COOLDOWN
    provider.timeout = ELECTRICITYMAPS_API_TIMEOUT
    return provider


def reset_cache() -> None:
    ElectricityMapsProvider.reset_cache()


def get_carbon_intensity(
    geo: GeoMetadata, electricitymaps_api_token: str = ""
) -> float:
    return _provider(electricitymaps_api_token).get_carbon_intensity(geo)


def get_emissions(
    energy: Energy, geo: GeoMetadata, electricitymaps_api_token: str = ""
) -> float:
    return _provider(electricitymaps_api_token).get_emissions(energy, geo)
