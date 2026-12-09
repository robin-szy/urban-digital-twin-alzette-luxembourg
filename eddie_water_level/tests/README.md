# eddie_water_level tests

Unit tests use small synthetic inputs. Tests marked `integration` draw real levels and need the twin's
terrain DEM and REM cache. The backend container has both, and pytest too, but only the plugin's
package folder is mounted there. So copy the tests in and run them from that copy (the code under
test is the mounted package, i.e. the working tree):

```sh
docker exec backend_digital_twin rm -rf /tmp/wl_tests
docker cp eddie_water_level/tests backend_digital_twin:/tmp/wl_tests/tests
docker exec -w /tmp/wl_tests backend_digital_twin /venv/bin/python -m pytest -q tests                 # all
docker exec -w /tmp/wl_tests backend_digital_twin /venv/bin/python -m pytest -q tests -m "not integration"
```

(From Git Bash, prefix `docker exec -w ...` with `MSYS_NO_PATHCONV=1`.)

## Reference levels

`reference_levels.json` holds the hashes of a few real drawings (`reference_levels.py`). They prove
that a change leaves the drawn water byte-identical. Record them **with the code to compare
against**, before changing it:

```sh
docker exec -w /tmp/wl_tests backend_digital_twin /venv/bin/python -m tests.reference_levels record
docker cp backend_digital_twin:/tmp/wl_tests/tests/reference_levels.json eddie_water_level/tests/
```

They hold the stamp of the data they were drawn from. With a new DEM or other water settings the
test is skipped: record the references again with the old code first.

## What the tests cover

- `test_arrow_offsets.py`: the arrows' terrain offsets in one lookup give exactly the values of one
  lookup per point (samples of 1–50 points, cell centres and edges, outside the grid, the real
  geoid grid), and the arrows of small synthetic levels equal those of the previous code.
- `test_node_values.py`: node values computed at the drawn nodes only are bit-identical to the
  whole-grid computation (small seeded grids with NaNs).
- `test_level_cache.py`: drawn levels saved to disk and reused, dropped when the data or a drawing
  setting changes (not when a source file changes), written atomically.
- `test_reference_levels.py` (integration): real levels drawn fresh equal `reference_levels.json`.
