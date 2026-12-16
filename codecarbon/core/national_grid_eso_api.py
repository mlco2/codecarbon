"""
Deprecated location, kept so existing imports keep working.

Use ``codecarbon.core.carbon_intensity.NationalGridESOProvider`` instead.

The functions below read this module's constants on every call, so code that
patches ``NATIONAL_GRID_ESO_COOLDOWN`` and the like here keeps working.
"""

import requests  # noqa: F401  (callers patch ``national_grid_eso_api.requests``)

from codecarbon.core.carbon_intensity.national_grid_eso import (  # noqa: F401
    NATIONAL_GRID_ESO_API_TIMEOUT,
    NATIONAL_GRID_ESO_CACHE_TTL,
    NATIONAL_GRID_ESO_COOLDOWN,
    NATIONAL_GRID_ESO_MAX_COOLDOWN,
    URL,
    NationalGridESOAPICooldownError,
    NationalGridESOAPIError,
    NationalGridESOProvider,
)
from codecarbon.core.units import Energy
from codecarbon.external.geography import GeoMetadata


def _provider() -> NationalGridESOProvider:
    provider = NationalGridESOProvider()
    provider.cache_ttl = NATIONAL_GRID_ESO_CACHE_TTL
    provider.cooldown = NATIONAL_GRID_ESO_COOLDOWN
    provider.max_cooldown = NATIONAL_GRID_ESO_MAX_COOLDOWN
    provider.timeout = NATIONAL_GRID_ESO_API_TIMEOUT
    return provider


def is_supported(geo: GeoMetadata) -> bool:
    return NationalGridESOProvider().is_supported(geo)


def clear_cache() -> None:
    NationalGridESOProvider.reset_cache()


def get_emissions(energy: Energy, geo: GeoMetadata) -> float:
    return _provider().get_emissions(energy, geo)
