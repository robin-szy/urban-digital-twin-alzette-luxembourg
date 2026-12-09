"""
Shared fixtures of the eddie_water_level tests.

Unit tests use small synthetic inputs and need no twin data. Tests marked `integration` draw real
levels and need the twin's terrain DEM and REM cache (run them in the backend container, see
README.md); they are skipped when those are missing.
"""
import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "integration: needs the twin's terrain DEM and REM cache (backend container)")


@pytest.fixture(scope="session")
def twin_data():
    """Skip unless the terrain DEM and a valid REM cache are there."""
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import rem
    from eddie_water_level.water_surface import TERRAIN_DEM

    if not TERRAIN_DEM.is_file():
        pytest.skip(f"Terrain DEM not found: {TERRAIN_DEM}")
    if not rem._cache_valid():  # pylint: disable=protected-access
        pytest.skip("The REM cache is missing or not built from the current DEM")
    return True
