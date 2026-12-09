"""
Reference drawings of a few real levels, to prove that a change leaves the drawn water unchanged.

    python -m tests.reference_levels record   # with the code to compare against (writes the JSON)
    python -m tests.reference_levels check    # with the changed code (same as test_reference_levels)

Per level it keeps the SHA-256 of the drawing's canonical JSON, one hash per layer field, the arrows
and the stats (a few KB; the drawings themselves are 2-14 MB and are not committed), and the stamp of
the data they were drawn from: with other data (a new DEM, other settings) the references no longer
apply and the check is skipped.

Levels are always drawn fresh: the in-memory and on-disk caches of the drawings are bypassed.
"""
import hashlib
import json
import os
import pathlib
import sys
import time

REFERENCE_FILE = pathlib.Path(__file__).with_name("reference_levels.json")

# Normal, high and low gauge levels (REM method; the low one is the most frequent low level of
# Nov-Dec 2026), and a flood scenario (sections method, its own arrows).
REFERENCE_KEYS = ("g100_110_120", "g340_250_260", "g10_50_40", "hq10")

# Environment variables that shape a drawing (the same rules as flood_grid._shapes_drawing, the
# drawing cache's stamp; kept here so that references can be recorded with older code too).
_ENV_PREFIXES = ("WATER_", "REM_", "SECTION_", "LOW_WATER_", "TERRAIN_")
_ENV_SUFFIXES = ("_METHOD",)
_ENV_NAMES = ("MANNING_N", "SLOPE_SMOOTHING_M", "CHANNEL_MARGIN", "FLOOD_HAZARD_DIR", "OSM_GPKG")


def _file_stamp(path) -> str:
    path = pathlib.Path(path)
    if not path.exists():
        return f"{path.name}:missing"
    stat = path.stat()
    return f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}"


def data_stamp() -> dict:
    """The data and settings the drawings depend on (no source files)."""
    # pylint: disable=import-outside-toplevel
    from eddie_water_level import rem, water_surface

    rem_json = rem.REM_CACHE_DIR / "rem.json"
    hazard = []
    for name in water_surface.SCENARIOS.values():
        folder = water_surface.FLOOD_HAZARD_DIR / name
        hazard += [_file_stamp(p) for p in sorted(folder.glob("*"))] if folder.is_dir() else [f"{name}:missing"]
    env = {k: v for k, v in sorted(os.environ.items())
           if (k.startswith(_ENV_PREFIXES) or k.endswith(_ENV_SUFFIXES) or k in _ENV_NAMES)
           and "CACHE" not in k and k != "TERRAIN_DATA_DIR"}
    return {
        "dem": _file_stamp(water_surface.TERRAIN_DEM),
        "geoid": _file_stamp(water_surface.TERRAIN_GEOID_GRID),
        "kilometrage": _file_stamp(water_surface.KILOMETRAGE_GPKG),
        "osm": _file_stamp(water_surface.OSM_GPKG),
        "hazard": hashlib.md5("|".join(hazard).encode()).hexdigest(),
        "rem": json.loads(rem_json.read_text())["stamp"] if rem_json.is_file() else None,
        "env": env,
    }


def draw_fresh(text: str) -> dict:
    """The drawing of a level key, computed now (no cache)."""
    # pylint: disable=import-outside-toplevel,protected-access
    from eddie_water_level import flood_grid, flood_sections, rem

    key = flood_grid.parse_key(text)
    if flood_grid.uses_rem(key):
        return rem._level.__wrapped__(key)["mesh"]
    if flood_grid.WATER_SURFACE_METHOD == "sections":
        return flood_sections._level.__wrapped__(key)["mesh"]
    return flood_grid._level.__wrapped__(key)["mesh"]


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def summary(mesh: dict) -> dict:
    """What is kept of a drawing: hashes (whole and per field), arrows and stats."""
    fields = {}
    for i, layer in enumerate(mesh.get("layers", [])):
        for name, value in layer.items():
            fields[f"layers[{i}].{name}"] = sha(value)
    for name, value in mesh.items():
        if name != "layers":
            fields[name] = sha(value)
    return {"sha256": sha(mesh), "fields": fields, "arrows": mesh.get("arrows"), "stats": mesh.get("stats")}


def differences(expected: dict, actual: dict) -> list:
    """The fields whose hashes differ (for a readable failure)."""
    names = sorted(set(expected["fields"]) | set(actual["fields"]))
    return [n for n in names if expected["fields"].get(n) != actual["fields"].get(n)]


def record(keys=REFERENCE_KEYS) -> dict:
    result = {"stamp": data_stamp(), "levels": {}}
    for text in keys:
        start = time.perf_counter()
        result["levels"][text] = summary(draw_fresh(text))
        print(f"{text}: {result['levels'][text]['sha256'][:16]} ({time.perf_counter() - start:.1f} s)", flush=True)
    return result


def main(argv) -> int:
    mode = argv[1] if len(argv) > 1 else "check"
    if mode == "record":
        result = record()
        REFERENCE_FILE.write_text(json.dumps(result, indent=1) + "\n")
        print(f"written {REFERENCE_FILE}")
        return 0
    reference = json.loads(REFERENCE_FILE.read_text())
    if reference["stamp"] != data_stamp():
        print("the data or settings differ from the references: not comparable")
        return 2
    failed = 0
    for text, expected in reference["levels"].items():
        actual = summary(draw_fresh(text))
        diff = differences(expected, actual)
        print(f"{text}: {'same' if not diff else 'DIFFERENT: ' + ', '.join(diff)}", flush=True)
        failed += bool(diff)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
