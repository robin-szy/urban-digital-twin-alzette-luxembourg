"""
Fix 3: drawn levels are saved to disk and reused; saved levels are dropped only when an input of
the drawing changes (not when a source file is edited). The drawing itself is replaced by a stub.
"""
import gzip
import json
import os

import pytest

from eddie_water_level import flood_grid, water_surface
# Imported before the fixture patches water_surface.TERRAIN_DEM: rem binds TERRAIN_DEM when first
# imported, and the stamp imports rem, so a first import inside a test would keep the fake DEM.
from eddie_water_level import rem  # noqa: F401  pylint: disable=unused-import,wrong-import-order


@pytest.fixture
def cache(tmp_path, monkeypatch):
    """A disk cache in tmp_path, a stubbed drawing that counts its calls, and a fake DEM."""
    dem = tmp_path / "dem.tif"
    dem.write_bytes(b"dem v1")
    monkeypatch.setattr(water_surface, "TERRAIN_DEM", dem)
    monkeypatch.setattr(flood_grid, "LEVEL_MESH_CACHE_DIR", str(tmp_path / "cache"))
    drawn = []

    def draw(key):
        drawn.append(key)
        return {"key": flood_grid.key_text(key), "layers": [{"height": "AAAA"}], "arrows": [[], [], []], "stats": {"n": len(drawn)}}

    monkeypatch.setattr(flood_grid, "_draw_level_mesh", draw)
    _clear()
    yield {"root": tmp_path / "cache", "drawn": drawn, "dem": dem}
    _clear()


def _clear():
    flood_grid._level_mesh_stamp.cache_clear()  # pylint: disable=protected-access
    flood_grid._level_mesh_dir.cache_clear()  # pylint: disable=protected-access
    flood_grid._level_mesh_cached.cache_clear()  # pylint: disable=protected-access


def _restart():
    """What a backend restart forgets: the in-memory levels (the stamp is computed again too)."""
    _clear()


KEY = (100, 110, 120)


def test_saved_and_reused_after_restart(cache):
    first = flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY]
    files = list(cache["root"].glob("*/g100_110_120.json.gz"))
    assert len(files) == 1
    with gzip.open(files[0], "rt") as handle:
        assert json.load(handle) == first
    _restart()
    again = flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY], "served from disk, not drawn again"
    assert again == first


def test_memory_before_disk(cache):
    flood_grid.level_mesh(KEY)
    for path in cache["root"].glob("*/*.json.gz"):
        path.unlink()
    flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY], "the second call is served from memory"


def test_scenario_keys(cache):
    flood_grid.level_mesh("hq100")
    _restart()
    assert flood_grid.level_mesh("hq100")["key"] == "hq100"
    assert cache["drawn"] == ["hq100"]
    assert list(cache["root"].glob("*/hq100.json.gz"))


def test_new_dem_drops_saved_levels(cache):
    flood_grid.level_mesh(KEY)
    old = [p.parent for p in cache["root"].glob("*/*.json.gz")]
    cache["dem"].write_bytes(b"dem version 2")  # other size and modification time
    _restart()
    flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY, KEY], "not served from the previous DEM's levels"
    assert not old[0].exists(), "the previous DEM's levels are deleted"
    assert len(list(cache["root"].iterdir())) == 1


def test_water_setting_changes_the_stamp(cache, monkeypatch):
    before = flood_grid._level_mesh_stamp()  # pylint: disable=protected-access
    for name, value in (("WATER_MESH_M", "1"), ("LIVE_WATER_METHOD", "grid"), ("REM_MIN_RISE_M", "0.2"),
                        ("MANNING_N", "0.04"), ("TERRAIN_HEIGHT_OFFSET", "1.5"), ("SECTION_CORRIDOR_M", "600"),
                        ("SECTION_MESH_M", "5"), ("LOW_WATER_LIFT", "0.1"), ("SLOPE_SMOOTHING_M", "200"),
                        ("CHANNEL_MARGIN", "0.1")):
        original = os.environ.get(name)
        monkeypatch.setenv(name, value)
        flood_grid._level_mesh_stamp.cache_clear()  # pylint: disable=protected-access
        assert flood_grid._level_mesh_stamp() != before, name  # pylint: disable=protected-access
        if original is None:
            monkeypatch.delenv(name)
        else:
            monkeypatch.setenv(name, original)
        flood_grid._level_mesh_stamp.cache_clear()  # pylint: disable=protected-access
        assert flood_grid._level_mesh_stamp() == before, name  # pylint: disable=protected-access


def test_cache_settings_do_not_change_the_stamp(cache, monkeypatch):
    before = flood_grid._level_mesh_stamp()  # pylint: disable=protected-access
    for name in ("WATER_LEVEL_MESH_CACHE_DIR", "WATER_EXTENT_CACHE_DIR", "WATER_LEVEL_CACHE", "TERRAIN_DATA_DIR", "BUILDING_HEIGHT_M"):
        monkeypatch.setenv(name, "/somewhere/else")
    flood_grid._level_mesh_stamp.cache_clear()  # pylint: disable=protected-access
    assert flood_grid._level_mesh_stamp() == before  # pylint: disable=protected-access


def test_version_changes_the_stamp(cache, monkeypatch):
    before = flood_grid._level_mesh_stamp()  # pylint: disable=protected-access
    monkeypatch.setattr(flood_grid, "LEVEL_MESH_VERSION", flood_grid.LEVEL_MESH_VERSION + 1)
    flood_grid._level_mesh_stamp.cache_clear()  # pylint: disable=protected-access
    assert flood_grid._level_mesh_stamp() != before  # pylint: disable=protected-access


def test_source_files_are_not_inputs(cache):
    """Editing a Python file of the plugin does not drop the saved levels: no source file is an input."""
    inputs = flood_grid._level_mesh_inputs()  # pylint: disable=protected-access
    assert inputs["files"], "the data files are inputs"
    assert not [p for p in inputs["files"] if str(p).endswith(".py")]
    assert "__file__" not in json.dumps(inputs, default=str)


def test_temporary_file_never_served(cache):
    stamp_dir = flood_grid._level_mesh_dir()  # pylint: disable=protected-access
    partial = stamp_dir / ".g100_110_120.json.gz.tmp-12345"
    partial.write_bytes(b"half a level")
    mesh = flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY]
    assert mesh["key"] == "g100_110_120"


def test_stale_temporary_files_removed(cache):
    stamp_dir = flood_grid._level_mesh_dir()  # pylint: disable=protected-access
    stale = stamp_dir / ".g1_2_3.json.gz.tmp-999"
    stale.write_bytes(b"x")
    _restart()
    flood_grid._level_mesh_dir()  # pylint: disable=protected-access
    assert not stale.exists()


def test_corrupt_file_is_drawn_again(cache):
    flood_grid.level_mesh(KEY)
    (path,) = cache["root"].glob("*/g100_110_120.json.gz")
    path.write_bytes(b"not gzip")
    _restart()
    assert flood_grid.level_mesh(KEY)["key"] == "g100_110_120"
    assert cache["drawn"] == [KEY, KEY]
    with gzip.open(path, "rt") as handle:
        assert json.load(handle)["key"] == "g100_110_120"


def test_write_is_atomic(cache, monkeypatch):
    """A failure while writing leaves no level file (and no exception for the request)."""
    def failing_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", failing_replace)
    assert flood_grid.level_mesh(KEY)["key"] == "g100_110_120"
    assert not list(cache["root"].glob("*/*.json.gz"))
    assert not list(cache["root"].glob("*/.*.tmp-*"))


def test_empty_setting_disables_the_disk_cache(cache, monkeypatch):
    monkeypatch.setattr(flood_grid, "LEVEL_MESH_CACHE_DIR", "")
    _restart()
    flood_grid.level_mesh(KEY)
    _restart()
    flood_grid.level_mesh(KEY)
    assert cache["drawn"] == [KEY, KEY]
    assert not cache["root"].exists()
