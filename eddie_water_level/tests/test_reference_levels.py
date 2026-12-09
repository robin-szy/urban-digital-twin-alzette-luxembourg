"""The drawings of the reference levels are unchanged (see reference_levels.py)."""
import json

import pytest

from tests import reference_levels as ref

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def reference(twin_data):  # pylint: disable=unused-argument
    if not ref.REFERENCE_FILE.is_file():
        pytest.skip("No reference_levels.json: record it first with the code to compare against")
    data = json.loads(ref.REFERENCE_FILE.read_text())
    if data["stamp"] != ref.data_stamp():
        pytest.skip("The data or settings differ from those of reference_levels.json: re-record the references")
    return data


@pytest.mark.parametrize("text", ref.REFERENCE_KEYS)
def test_drawing_unchanged(reference, text, monkeypatch):
    # Drawn fresh: a saved (disk) or remembered level would hide a change of the drawing.
    from eddie_water_level import flood_grid  # pylint: disable=import-outside-toplevel

    def no_cache(key):
        raise AssertionError(f"the reference check must not read a saved level ({key})")

    monkeypatch.setattr(flood_grid, "level_mesh", no_cache)
    monkeypatch.setattr(flood_grid, "_level_mesh_cached", no_cache)
    expected = reference["levels"][text]
    actual = ref.summary(ref.draw_fresh(text))
    assert ref.differences(expected, actual) == [], f"{text}: fields differ"
    assert actual["arrows"] == expected["arrows"]
    assert actual["sha256"] == expected["sha256"]
